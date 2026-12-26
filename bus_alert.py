#!/usr/bin/env python3
"""Phone alert when a PMPML bus passes a stop. Data: https://maps.reclaim.city/pmpml/

1. Install the "ntfy" app and subscribe to the same TOPIC as below.
2. python3 bus_alert.py   (needs only Python 3.8+; stop with Ctrl+C)
"""
import csv, io, json, math, os, time, urllib.request, zipfile

ROUTE = "163"
STOP = "zephyr"               # part of the stop name
TOWARDS = ""                  # part of the destination name; "" = both directions
TOPIC = os.environ.get("NTFY_TOPIC", "harshit-bus-CHANGE-ME-8472")  # secret in GitHub
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "0"))  # 0 = run forever
POLL_SECONDS = 15

BASE = "https://maps.reclaim.city"


def get(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "bus-alert", **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def load_paths():
    """Each distinct stop sequence of ROUTE that serves STOP."""
    z = zipfile.ZipFile(io.BytesIO(get(BASE + "/gtfs/pune.zip")))
    rows = lambda n: csv.DictReader(io.TextIOWrapper(z.open(n), "utf-8-sig"))
    routes = {r["route_id"] for r in rows("routes.txt") if r["route_short_name"].strip() == ROUTE}
    trips = {t["trip_id"] for t in rows("trips.txt") if t["route_id"] in routes}
    stops = {s["stop_id"]: (s["stop_name"], float(s["stop_lat"]), float(s["stop_lon"]))
             for s in rows("stops.txt")}
    seqs = {}
    for st in rows("stop_times.txt"):
        if st["trip_id"] in trips:
            seqs.setdefault(st["trip_id"], []).append((int(st["stop_sequence"]), st["stop_id"]))
    paths = []
    for ids in {tuple(i for _, i in sorted(s)) for s in seqs.values()}:
        pts = [stops[i] for i in ids]
        along = [0.0]
        for a, b in zip(pts, pts[1:]):
            along.append(along[-1] + math.dist(xy(a[1], a[2]), xy(b[1], b[2])))
        for i, p in enumerate(pts):
            if STOP.lower() in p[0].lower() and TOWARDS.lower() in pts[-1][0].lower():
                paths.append({"pts": pts, "along": along, "target": along[i],
                              "stop": p[0], "to": pts[-1][0]})
    return paths, routes


def xy(lat, lon):
    """Metres on a flat grid; accurate enough within one city."""
    return lon * 111320 * math.cos(math.radians(18.52)), lat * 110540


def progress(path, lat, lon):
    """(metres off the route, metres travelled along it)."""
    px, py = xy(lat, lon)
    best = (float("inf"), 0.0)
    for i in range(len(path["pts"]) - 1):
        ax, ay = xy(*path["pts"][i][1:])
        bx, by = xy(*path["pts"][i + 1][1:])
        dx, dy = bx - ax, by - ay
        t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy or 1)))
        off = math.hypot(px - ax - t * dx, py - ay - t * dy)
        if off < best[0]:
            a, b = path["along"][i], path["along"][i + 1]
            best = (off, a + t * (b - a))
    return best


SEEN = []
RAW = []
API = "https://api.reclaim.city/transit/v1/buses?system=pune&route=" + ROUTE + "&limit=100"
REG = ("reg", "registration", "bus", "vehicle", "vehicle_id", "fleet", "id")
LAT = ("lat", "latitude")
LON = ("lon", "lng", "longitude")
AGE = ("fix_age_s", "fix_age_sec", "fix_age", "age_s", "age_sec", "age")


def pick(d, names, types):
    for n in names:
        if isinstance(d.get(n), types) and not isinstance(d.get(n), bool):
            return d[n]
    return None


def extract(o, parent=None, out=None):
    """Find every bus-like object (has a latitude and longitude) anywhere in the answer."""
    out = {} if out is None else out
    if isinstance(o, dict):
        lat, lon = pick(o, LAT, (int, float)), pick(o, LON, (int, float))
        if lat is not None and lon is not None:
            reg = pick(o, REG, (str, int)) or (pick(parent, REG, (str, int)) if parent else None)
            age = pick(o, AGE, (int, float))
            if age is None and parent:
                age = pick(parent, AGE, (int, float))
            if reg is not None:
                out[str(reg)] = (str(reg), lat, lon, age)
        for v in o.values():
            extract(v, o, out)
    elif isinstance(o, list):
        for v in o:
            extract(v, parent, out)
    return list(out.values()) if parent is None else out


def check(paths, buses, before, now):
    """Return alerts for buses that were short of the stop and are now past it."""
    alerts = []
    for reg, lat, lon, age in buses:
        RAW.append(f"{reg} at {lat:.4f},{lon:.4f} fix {age}s old")
        if age is not None and age > 180:
            continue
        for n, path in enumerate(paths):
            off, done = progress(path, lat, lon)
            if off > 250:
                continue
            gap = done - path["target"]          # negative = not there yet
            SEEN.append(f"{reg} {int(gap)}m from {path['stop']} towards {path['to']} (negative = not reached)")
            key = (reg, n)
            if -2000 < gap < 0:
                before[key] = now
            elif 30 < gap < 2000 and now - before.get(key, 0) < 600:
                del before[key]
                alerts.append(f"Bus {ROUTE} ({reg}) just passed {path['stop']}, towards {path['to']}")
    return alerts


RT = BASE + "/pune/rt/vehicle_positions.json"


def from_feed(data, route_ids, now):
    """Buses of our route from the GTFS-realtime JSON feed."""
    out = []
    for e in data.get("entity", []):
        v = e.get("vehicle") or {}
        if str((v.get("trip") or {}).get("routeId")) not in route_ids:
            continue
        p = v.get("position") or {}
        if "latitude" not in p or "longitude" not in p:
            continue
        reg = (v.get("vehicle") or {}).get("id") or e.get("id")
        ts = v.get("timestamp")
        out.append((str(reg), float(p["latitude"]), float(p["longitude"]), now - int(ts) if ts else None))
    return out


def fetch_buses(route_ids):
    """Map feed first; the reclaim.city API if that fails."""
    try:
        return from_feed(json.loads(get(RT)), route_ids, time.time()), "map feed"
    except Exception as e:
        print("Map feed failed:", e)
    return extract(json.loads(get(API))), "API"


def main():
    paths, route_ids = load_paths()
    if not paths:
        raise SystemExit(f"No route {ROUTE} stop matching '{STOP}' in the timetable. Check ROUTE/STOP/TOWARDS.")
    for p in paths:
        print(f"Watching {p['stop']} (towards {p['to']})")
    before = {}
    end = time.time() + RUN_SECONDS if RUN_SECONDS else None
    n = 0
    if not os.environ.get("NTFY_TOPIC"):
        print("WARNING: NTFY_TOPIC secret is empty or missing; using the default topic")
    while end is None or time.time() < end:
        try:
            SEEN.clear(); RAW.clear()
            buses, source = fetch_buses(route_ids)
            if n == 0:
                print("Data source:", source)
            for msg in check(paths, buses, before, time.time()):
                print(time.strftime("%H:%M:%S"), msg)
                get(f"https://ntfy.sh/{TOPIC}", msg.encode(), {"Title": "Bus passed", "Priority": "high"})
            n += 1
            if n % 4 == 1:
                print(time.strftime("%H:%M:%S"), f"route {ROUTE} buses in feed: {len(RAW)}; on a watched path: {len(SEEN)}")
                for line in (SEEN or RAW)[:6]:
                    print("   ", line)
        except Exception as e:
            print("Retrying after error:", e)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
