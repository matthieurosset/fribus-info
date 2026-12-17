"""GTFS (Swiss feed) -> compact SQLite timetable for FriBus Info.

Usage:
  python pipeline/build_timetable.py --gtfs A.zip [--gtfs B.zip] \
      --lines pipeline/lines.json --out timetable.db --version-out version.json
"""
import argparse
import csv
import datetime
import hashlib
import io
import json
import os
import sqlite3
import sys
import zipfile

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE stop(id INTEGER PRIMARY KEY,
  name TEXT NOT NULL, commune TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL);
CREATE TABLE line(id INTEGER PRIMARY KEY, label TEXT NOT NULL,
  bg INTEGER NOT NULL, fg INTEGER NOT NULL, bordered INTEGER NOT NULL, sort INTEGER NOT NULL);
CREATE TABLE service(id INTEGER PRIMARY KEY, start INTEGER NOT NULL, "end" INTEGER NOT NULL, days INTEGER NOT NULL);
CREATE TABLE service_exception(service_id INTEGER NOT NULL, date INTEGER NOT NULL, type INTEGER NOT NULL);
CREATE TABLE trip(id INTEGER PRIMARY KEY, line_id INTEGER NOT NULL, service_id INTEGER NOT NULL,
  headsign TEXT NOT NULL, headsign_commune TEXT NOT NULL);
CREATE TABLE stop_time(trip_id INTEGER NOT NULL, seq INTEGER NOT NULL, stop_id INTEGER NOT NULL,
  dep INTEGER NOT NULL);
CREATE TABLE stop_line(stop_id INTEGER NOT NULL, line_id INTEGER NOT NULL, PRIMARY KEY(stop_id, line_id));
"""
INDEXES = """
CREATE INDEX st_stop ON stop_time(stop_id, dep);
CREATE INDEX st_trip ON stop_time(trip_id, seq);
CREATE INDEX se_svc ON service_exception(service_id, date);
"""
DAY_COLUMNS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
BATCH = 50000


def split_name(full):
    """'Fribourg, Tilleul/Cathedrale' -> ('Tilleul/Cathedrale', 'Fribourg').
    Split on the first comma, trim both sides; no comma -> (full, full)."""
    if "," not in full:
        return full, full
    commune, name = full.split(",", 1)
    return name.strip(), commune.strip()


def parse_time(s):
    h, m, sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def _rows(zf, name):
    """Stream a GTFS file as dicts (header-keyed)."""
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, "utf-8-sig", newline=""))


def _color(s):
    return int(s.lstrip("#"), 16)


def _resolve_stops(zf):
    """stop_id -> (didok, name, lat, lon), platforms collapsed on their parent station."""
    rows = {r["stop_id"]: r for r in _rows(zf, "stops.txt")}
    didok_of = {}
    for sid, r in rows.items():
        if r.get("didok"):
            didok_of.setdefault(r.get("parent_station") or sid, r["didok"])
    out = {}
    for sid, r in rows.items():
        key = r.get("parent_station") or sid
        if key not in didok_of:
            continue
        ref = rows.get(key, r)
        out[sid] = (int(didok_of[key]), ref["stop_name"], float(ref["stop_lat"]), float(ref["stop_lon"]))
    return out


def today_zurich():
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo("Europe/Zurich")).date()
    except Exception:  # no tz database available
        return datetime.date.today()


def _is_active(cal, exceptions, lo, hi=None):
    """True if the service runs on at least one date in [lo, hi] (dates; hi None = no upper bound)."""
    c = int(lo.strftime("%Y%m%d"))
    h = int(hi.strftime("%Y%m%d")) if hi else None
    removed = {d for d, t in exceptions if t == 2}
    if any(t == 1 and d >= c and (h is None or d <= h) for d, t in exceptions):
        return True
    if cal:
        start, end, days = cal
        d = max(datetime.datetime.strptime(str(start), "%Y%m%d").date(), lo)
        last = datetime.datetime.strptime(str(end), "%Y%m%d").date()
        if hi and hi < last:
            last = hi
        while d <= last:
            if days >> d.weekday() & 1 and int(d.strftime("%Y%m%d")) not in removed:
                return True
            d += datetime.timedelta(days=1)
    return False


def _ymd(i):
    return datetime.datetime.strptime(str(i), "%Y%m%d").date()


def _feed_start(path, agencies, line_by_gtfs):
    """First date (date) served by the kept lines in a feed, None if it serves none."""
    with zipfile.ZipFile(path) as zf:
        routes = {r["route_id"] for r in _rows(zf, "routes.txt")
                  if r["agency_id"] in agencies and r["route_short_name"] in line_by_gtfs}
        wanted = {r["service_id"] for r in _rows(zf, "trips.txt") if r["route_id"] in routes}
        dates = [int(r["start_date"]) for r in _rows(zf, "calendar.txt") if r["service_id"] in wanted]
        dates += [int(r["date"]) for r in _rows(zf, "calendar_dates.txt")
                  if r["service_id"] in wanted and r["exception_type"] == "1"]
    return _ymd(min(dates)) if dates else None


def _clip(cal, exc, until):
    """Calendar and exceptions of a service cut after `until` (date; None = no cut)."""
    if until is None:
        return cal, exc
    u = int(until.strftime("%Y%m%d"))
    if cal:
        start, end, days = cal
        cal = (start, min(end, u), days)
    return cal, [(d, t) for d, t in exc if d <= u]


def build(gtfs_paths, lines_cfg, out_path, build_date=None):
    """build_date: 'YYYYMMDD' (default: today in Europe/Zurich). Trips whose service has no
    active date on or after build_date - 1 day are dropped.

    Feeds are given oldest first. A feed often runs a few days past the start of the next one
    (the current-year file goes on after the December timetable change): from the first date
    of a later feed, that later feed alone is used, so no trip is listed twice."""
    day = (datetime.datetime.strptime(build_date, "%Y%m%d").date() if build_date
           else today_zurich())
    cutoff = day - datetime.timedelta(days=1)
    agencies = set(lines_cfg["agencies"])
    line_by_gtfs = {l["gtfs"]: i for i, l in enumerate(lines_cfg["lines"])}

    if os.path.exists(out_path):
        os.remove(out_path)
    db = sqlite3.connect(out_path)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.executescript(SCHEMA)

    stops = {}            # didok -> (full name, lat, lon); later feeds win
    used_lines = set()    # config indexes
    stop_lines = set()    # (didok, config index)
    next_trip = next_service = 1
    starts, ends = [], []

    # last date each feed may serve: the day before the first date of any later feed
    feed_starts = [_feed_start(p, agencies, line_by_gtfs) for p in gtfs_paths]
    untils = []
    for i in range(len(gtfs_paths)):
        later = [s for s in feed_starts[i + 1:] if s is not None]
        untils.append(min(later) - datetime.timedelta(days=1) if later else None)

    with db:
        for path, until in zip(gtfs_paths, untils):
            # ids are remapped per feed: service_map / trip_map are local to each feed
            with zipfile.ZipFile(path) as zf:
                stop_map = _resolve_stops(zf)

                route_line = {}
                for r in _rows(zf, "routes.txt"):
                    if r["agency_id"] in agencies and r["route_short_name"] in line_by_gtfs:
                        route_line[r["route_id"]] = line_by_gtfs[r["route_short_name"]]

                # 1. trips of kept routes (gtfs ids, still unfiltered)
                cand = []
                for r in _rows(zf, "trips.txt"):
                    line = route_line.get(r["route_id"])
                    if line is not None:
                        cand.append((r["trip_id"], line, r["service_id"], r["trip_headsign"]))
                wanted = {c[2] for c in cand}

                # 2. calendars of those services, then which are still running
                cal = {}
                for r in _rows(zf, "calendar.txt"):
                    if r["service_id"] in wanted:
                        days = sum(1 << i for i, c in enumerate(DAY_COLUMNS) if r[c] == "1")
                        cal[r["service_id"]] = (int(r["start_date"]), int(r["end_date"]), days)
                exc = {}
                for r in _rows(zf, "calendar_dates.txt"):
                    if r["service_id"] in wanted:
                        exc.setdefault(r["service_id"], []).append(
                            (int(r["date"]), int(r["exception_type"])))
                # dates taken over by a later feed are removed here
                for g in wanted:
                    c, e = _clip(cal.get(g), exc.get(g, []), until)
                    if c:
                        cal[g] = c
                    if g in exc:
                        exc[g] = e
                live = {g for g in wanted if _is_active(cal.get(g), exc.get(g, []), cutoff)}
                # services running in the near window: only those feed the stop -> line badges
                near = {g for g in live
                        if _is_active(cal.get(g), exc.get(g, []), cutoff, day + datetime.timedelta(days=14))}

                # 3. keep trips of live services
                trip_map = {}      # gtfs trip_id -> (int id, line index)
                kept = []
                for gid, line, sgid, headsign in cand:
                    if sgid in live:
                        trip_map[gid] = (next_trip, line)
                        kept.append((next_trip, line, sgid, headsign))
                        next_trip += 1

                # frequencies.txt: headway-based trips are expanded into individual trips
                freq = {}
                if "frequencies.txt" in zf.namelist():
                    for r in _rows(zf, "frequencies.txt"):
                        if r["trip_id"] in trip_map:
                            freq.setdefault(r["trip_id"], []).append(
                                (parse_time(r["start_time"]), parse_time(r["end_time"]),
                                 int(r["headway_secs"])))
                sg_of = {k[0]: k[2] for k in kept}
                templates = {}     # gtfs trip_id -> [(seq, stop tuple, time)]

                # stop_times: streamed, never held in memory
                with zf.open("stop_times.txt") as raw:
                    reader = csv.reader(io.TextIOWrapper(raw, "utf-8-sig", newline=""))
                    head = next(reader)
                    i_trip, i_stop, i_seq = head.index("trip_id"), head.index("stop_id"), head.index("stop_sequence")
                    i_dep, i_arr = head.index("departure_time"), head.index("arrival_time")
                    batch = []
                    with_times = set()
                    for row in reader:
                        t = trip_map.get(row[i_trip])
                        if t is None:
                            continue
                        stop = stop_map.get(row[i_stop])
                        time = row[i_dep] or row[i_arr]
                        if stop is None or not time:
                            continue
                        didok = stop[0]
                        if row[i_trip] in freq:
                            templates.setdefault(row[i_trip], []).append(
                                (int(row[i_seq]), stop, parse_time(time)))
                            continue
                        stops[didok] = stop[1:]
                        with_times.add(t[0])
                        used_lines.add(t[1])
                        if sg_of[t[0]] in near:
                            stop_lines.add((didok, t[1]))
                        batch.append((t[0], int(row[i_seq]), didok, parse_time(time)))
                        if len(batch) >= BATCH:
                            db.executemany("INSERT INTO stop_time VALUES(?,?,?,?)", batch)
                            batch = []
                    # expand each template trip into one trip per departure
                    kept_by_id = {k[0]: k for k in kept}
                    for gid, rows in templates.items():
                        rows.sort(key=lambda r: r[0])
                        first = rows[0][2]
                        tid0, line = trip_map[gid]
                        _, _, sgid, headsign = kept_by_id[tid0]
                        for start, end, headway in freq[gid]:
                            if headway <= 0:
                                continue
                            for t0 in range(start, end, headway):
                                tid = next_trip
                                next_trip += 1
                                kept.append((tid, line, sgid, headsign))
                                sg_of[tid] = sgid
                                with_times.add(tid)
                                used_lines.add(line)
                                for seq, stop, tsec in rows:
                                    stops[stop[0]] = stop[1:]
                                    if sgid in near:
                                        stop_lines.add((stop[0], line))
                                    batch.append((tid, seq, stop[0], tsec + t0 - first))
                                    if len(batch) >= BATCH:
                                        db.executemany("INSERT INTO stop_time VALUES(?,?,?,?)", batch)
                                        batch = []
                    db.executemany("INSERT INTO stop_time VALUES(?,?,?,?)", batch)

                # 5. trips that kept stop_times, with the services they use
                service_map = {}
                for tid, line, sgid, headsign in kept:
                    if tid not in with_times:
                        continue
                    sid = service_map.get(sgid)
                    if sid is None:
                        sid = service_map[sgid] = next_service
                        next_service += 1
                        if sgid in cal:
                            start, end, days = cal[sgid]
                        else:  # defined by calendar_dates only
                            dates = [d for d, _ in exc[sgid]]
                            start, end, days = min(dates), max(dates), 0
                        db.execute("INSERT INTO service VALUES(?,?,?,?)", (sid, start, end, days))
                        starts.append(start)
                        ends.append(end)
                        db.executemany("INSERT INTO service_exception VALUES(?,?,?)",
                                       [(sid, d, t) for d, t in exc.get(sgid, [])])
                    name, commune = split_name(headsign)
                    db.execute("INSERT INTO trip VALUES(?,?,?,?,?)", (tid, line + 1, sid, name, commune))

        for didok, (full, lat, lon) in stops.items():
            name, commune = split_name(full)
            db.execute("INSERT INTO stop VALUES(?,?,?,?,?)", (didok, name, commune, lat, lon))
        for idx in sorted(used_lines):
            l = lines_cfg["lines"][idx]
            db.execute("INSERT INTO line VALUES(?,?,?,?,?,?)",
                       (idx + 1, l["label"], _color(l["bg"]), _color(l["fg"]), int(l["bordered"]), idx))
        db.executemany("INSERT INTO stop_line VALUES(?,?)", [(s, l + 1) for s, l in sorted(stop_lines)])

        version = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M")
        valid_from, valid_to = str(min(starts)), str(max(ends))
        n_trips = db.execute("SELECT count(*) FROM trip").fetchone()[0]
        db.executemany("INSERT INTO meta VALUES(?,?)",
                       [("version", version), ("valid_from", valid_from), ("valid_to", valid_to)])
        db.executescript(INDEXES)
    db.execute("VACUUM")
    db.close()
    return {"version": version, "valid_from": valid_from, "valid_to": valid_to,
            "stops": len(stops), "trips": n_trips, "bytes": os.path.getsize(out_path)}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gtfs", action="append", required=True, help="GTFS zip (repeat for a second feed)")
    p.add_argument("--lines", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--version-out", required=True)
    p.add_argument("--build-date", help="YYYYMMDD, default today (Europe/Zurich)")
    args = p.parse_args(argv)
    with open(args.lines, encoding="utf-8") as f:
        cfg = json.load(f)
    info = build(args.gtfs, cfg, args.out, args.build_date)
    with open(args.out, "rb") as f:
        info["sha256"] = hashlib.sha256(f.read()).hexdigest()
    with open(args.version_out, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=1)
    print(json.dumps(info))


if __name__ == "__main__":
    sys.exit(main())
