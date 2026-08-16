#!/usr/bin/env python3
"""Build site/data.json for the Bloom Atlas page from a shared Google Photos album.

Metadata only — no images are downloaded or re-encoded. The page hotlinks each
photo straight from lh3.googleusercontent.com; this script just discovers the
photo list, reads each original's GPS fix and date from its EXIF header (via a
range request for the first 128 KB), clusters the stops, names them, and
projects them onto the US map. Requires python3 + Pillow (pip install pillow).

Usage: python3 build_data.py [output-path]   (default: site/data.json)
"""
import datetime, io, json, math, os, re, sys, time, urllib.request

ALBUM_URL = "https://photos.app.goo.gl/Huo45z7YZ9tgUHhD7"
STATES_URL = "https://cdn.jsdelivr.net/npm/us-atlas@3/states-10m.json"
OUT_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join("site", "data.json")
UA = "bloom-atlas-builder/2.0"

# Curated names for known stops (matched within 30 km); new stops are
# reverse-geocoded via Nominatim automatically.
SEED_NAMES = [
    (28.441, -81.463, "Orlando, Florida"),
    (38.840, -90.761, "St. Louis area, Missouri"),
    (38.707, -90.432, "St. Louis area, Missouri"),
    (41.066, -111.903, "Davis County, Utah"),
    (38.030, -91.513, "Crawford County, Missouri"),
    (36.642, -93.247, "Branson, Missouri"),
    (46.734, -116.993, "Moscow, Idaho"),
]

try:
    from PIL import Image
except ImportError:
    sys.exit("Pillow is required: pip install pillow")


def fetch(url, rng=None, tries=3):
    for a in range(tries):
        try:
            h = {"User-Agent": UA}
            if rng:
                h["Range"] = "bytes=" + rng
            req = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(req, timeout=90).read()
        except Exception:
            if a == tries - 1:
                raise
            time.sleep(2 * (a + 1))


def album_photos():
    """[(photo_id, base_url, width, height)] scraped from the shared-album page."""
    html = fetch(ALBUM_URL).decode("utf-8", "replace")
    for blob in re.findall(r"AF_initDataCallback\((\{.*?\})\);", html, re.S):
        m = re.search(r"data:(\[.*\]), sideChannel", blob, re.S)
        if not m:
            continue
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
            items = [e for e in data[1]
                     if isinstance(e, list) and len(e) > 1 and isinstance(e[1], list)
                     and e[1] and isinstance(e[1][0], str)
                     and e[1][0].startswith("https://lh3.googleusercontent.com/")]
            if items:
                out = []
                for e in items:
                    w = e[1][1] if len(e[1]) > 2 and isinstance(e[1][1], int) else None
                    h = e[1][2] if len(e[1]) > 2 and isinstance(e[1][2], int) else None
                    out.append((e[0], e[1][0], w, h))
                return out
    raise RuntimeError("could not find the photo list in the album page — "
                       "the album may be private or Google changed the format")


def to_deg(v, ref):
    d = float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
    return -d if ref in ("S", "W") else d


def photo_meta(url):
    """(lat, lon, 'YYYY:MM:DD HH:MM:SS' or '') from the original's first 128 KB."""
    lat = lon = None
    date = ""
    try:
        head = fetch(url + "=d", rng="0-131071")
        ex = Image.open(io.BytesIO(head))._getexif() or {}
        date = ex.get(36867) or ex.get(306) or ""
        gps = ex.get(34853) or {}
        if 2 in gps and 4 in gps:
            lat = to_deg(gps[2], gps.get(1, "N"))
            lon = to_deg(gps[4], gps.get(3, "W"))
    except Exception:
        pass
    return lat, lon, date


def hav_km(la1, lo1, la2, lo2):
    la1, lo1, la2, lo2 = map(math.radians, (la1, lo1, la2, lo2))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def place_name(lat, lon):
    for sl, so, name in SEED_NAMES:
        if hav_km(lat, lon, sl, so) < 30:
            return name
    try:
        d = json.loads(fetch("https://nominatim.openstreetmap.org/reverse"
                             f"?lat={lat:.5f}&lon={lon:.5f}&format=json&zoom=10").decode())
        time.sleep(1.1)  # Nominatim rate limit
        a = d.get("address", {})
        city = a.get("city") or a.get("town") or a.get("village") or a.get("county")
        state = a.get("state") or a.get("country")
        if city and state:
            return f"{city}, {state}"
    except Exception:
        pass
    return f"{lat:.2f}°, {lon:.2f}°"


def build_map():
    """Decode the states TopoJSON; return (svg_path_string, screen(lon, lat)->(x, y))."""
    topo = json.loads(fetch(STATES_URL).decode())
    sx, sy = topo["transform"]["scale"]
    tx0, ty0 = topo["transform"]["translate"]

    def decode_arc(arc):
        x = y = 0
        pts = []
        for dx, dy in arc:
            x += dx; y += dy
            pts.append((x * sx + tx0, y * sy + ty0))
        return pts

    arcs = [decode_arc(a) for a in topo["arcs"]]

    def ring_coords(idxs):
        pts = []
        for i in idxs:
            a = arcs[i] if i >= 0 else arcs[~i][::-1]
            pts.extend(a if not pts else a[1:])
        return pts

    # Albers equal-area conic, parallels 29.5/45.5, central meridian 96W
    p1, p2 = math.radians(29.5), math.radians(45.5)
    n = (math.sin(p1) + math.sin(p2)) / 2
    C = 1 + math.sin(p1) * (2 * n - math.sin(p1))
    r0 = math.sqrt(C) / n

    def proj(lon, lat):
        lam, phi = math.radians(lon + 96), math.radians(lat)
        r = math.sqrt(max(C - 2 * n * math.sin(phi), 0)) / n
        return (r * math.sin(lam * n), r0 - r * math.cos(lam * n))

    SKIP = {"02", "15", "72", "78", "60", "66", "69"}  # AK, HI, territories
    rings_by_state = []
    allx, ally = [], []
    for g in topo["objects"]["states"]["geometries"]:
        if g["id"] in SKIP:
            continue
        polys = g["arcs"] if g["type"] == "MultiPolygon" else [g["arcs"]]
        for poly in polys:
            for ring in poly:
                pts = [proj(lo, la) for lo, la in ring_coords(ring)]
                rings_by_state.append(pts)
                allx += [p[0] for p in pts]
                ally += [p[1] for p in pts]

    W, H, PAD = 975, 610, 8
    minx, maxx, miny, maxy = min(allx), max(allx), min(ally), max(ally)
    k = min((W - 2 * PAD) / (maxx - minx), (H - 2 * PAD) / (maxy - miny))
    ox = (W - k * (maxx - minx)) / 2
    oy = (H - k * (maxy - miny)) / 2

    def screen(lon, lat):
        p = proj(lon, lat)
        return (round(ox + k * (p[0] - minx), 1), round(oy + k * (maxy - p[1]), 1))

    d = []
    for pts in rings_by_state:
        spts = [(ox + k * (p[0] - minx), oy + k * (maxy - p[1])) for p in pts]
        d.append("M" + "L".join(f"{x:.1f},{y:.1f}" for x, y in spts) + "Z")
    return "".join(d), screen


MONTHS = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def fmt_date(d):
    if not d:
        return "", None
    try:
        p = d.split(" ")[0].split(":")
        return f"{MONTHS[int(p[1])]} {int(p[2])}", int(p[0])
    except Exception:
        return "", None


def main():
    raw = album_photos()
    print(f"album photos: {len(raw)}")

    metas = []
    for i, (pid, url, w, h) in enumerate(raw):
        lat, lon, date = photo_meta(url)
        metas.append({"url": url, "w": w, "h": h, "lat": lat, "lon": lon, "date": date})
        if (i + 1) % 25 == 0:
            print(f"  exif {i + 1}/{len(raw)}")
    n_gps = sum(1 for m in metas if m["lat"] is not None)
    print(f"with GPS: {n_gps}/{len(metas)}")

    # cluster GPS'd photos (40 km), oldest first
    clusters = []
    for m in sorted((m for m in metas if m["lat"] is not None), key=lambda r: r["date"]):
        for c in clusters:
            if hav_km(m["lat"], m["lon"], c["lat"], c["lon"]) < 40:
                c["members"].append(m)
                k = len(c["members"])
                c["lat"] += (m["lat"] - c["lat"]) / k
                c["lon"] += (m["lon"] - c["lon"]) / k
                break
        else:
            clusters.append({"lat": m["lat"], "lon": m["lon"], "members": [m]})

    state_path, screen = build_map()
    for c in clusters:
        c["x"], c["y"] = screen(c["lon"], c["lat"])

    # merge clusters that would collide on screen
    merged = []
    for c in sorted(clusters, key=lambda c: -len(c["members"])):
        for g in merged:
            if math.hypot(c["x"] - g["x"], c["y"] - g["y"]) < 14:
                g["members"] += c["members"]
                break
        else:
            merged.append(c)
    for g in merged:
        k = len(g["members"])
        g["lat"] = sum(m["lat"] for m in g["members"]) / k
        g["lon"] = sum(m["lon"] for m in g["members"]) / k
        g["x"], g["y"] = screen(g["lon"], g["lat"])
        g["name"] = place_name(g["lat"], g["lon"])
        g["members"].sort(key=lambda m: m["date"])
    merged.sort(key=lambda g: g["members"][0]["date"])

    unknown = [m for m in metas if m["lat"] is None]
    if unknown:
        merged.append({"name": "Location unknown", "x": None, "y": None,
                       "members": sorted(unknown, key=lambda m: m["date"])})

    places, photos, years = [], [], set()
    for g in merged:
        first = last = ""
        for m in g["members"]:
            ds, yr = fmt_date(m["date"])
            if yr:
                years.add(yr)
            photos.append({"u": m["url"], "p": len(places), "date": ds, "y": yr,
                           "w": m["w"], "h": m["h"]})
            last = ds or last
            first = first or ds
        places.append({"name": g["name"], "x": g["x"], "y": g["y"],
                       "n": len(g["members"]),
                       "dates": (first + " – " + last) if first != last else first})

    if years:
        lo, hi = min(years), max(years)
        yrs = str(lo) if lo == hi else f"{lo}–{hi}"
        def key(p):
            return (p["y"], MONTHS.index(p["date"].split()[0]), int(p["date"].split()[1]))
        dated = [p for p in photos if p["date"]]
        firstd, lastd = min(dated, key=key), max(dated, key=key)
        if lo == hi:
            daterange = f"{firstd['date']} – {lastd['date']}"
        else:
            daterange = f"{firstd['date']}, {firstd['y']} – {lastd['date']}, {lastd['y']}"
    else:
        yrs, daterange = "", ""

    data = {
        "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "years": yrs,
        "daterange": daterange,
        "statepath": state_path,
        "places": places,
        "photos": photos,
    }
    os.makedirs(os.path.dirname(OUT_PATH) or ".", exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
    print(f"WROTE {OUT_PATH} ({os.path.getsize(OUT_PATH) / 1e3:.0f} KB)")
    n_mapped = sum(1 for p in places if p["x"] is not None)
    print(f"SUMMARY photos={len(photos)} places={n_mapped} range={daterange}")


if __name__ == "__main__":
    main()
