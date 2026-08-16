#!/usr/bin/env python3
"""Build the Bloom Atlas page (index.html) from a shared Google Photos album.

Self-contained: fetches the album, reads each photo's GPS fix from EXIF,
draws a US map (Albers projection), and writes index.html into the current
working directory. Requires python3 + Pillow (pip install pillow).
"""
import base64, io, json, math, os, re, sys, time, urllib.request

ALBUM_URL = "https://photos.app.goo.gl/Huo45z7YZ9tgUHhD7"
STATES_URL = "https://cdn.jsdelivr.net/npm/us-atlas@3/states-10m.json"
OUT_PATH = os.path.join(os.getcwd(), "index.html")
UA = "bloom-atlas-builder/1.0"
DATA_BUDGET = 11_000_000  # bytes of base64 image data (page limit is 16 MB total)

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
    from PIL import Image, ImageOps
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
    """[(photo_id, base_url)] scraped from the shared-album page."""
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
                return [(e[0], e[1][0]) for e in items]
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
    """Decode the states TopoJSON; return (svg_path_string, project(lon, lat)->(x, y))."""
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
    for i, (pid, url) in enumerate(raw):
        lat, lon, date = photo_meta(url)
        metas.append({"url": url, "lat": lat, "lon": lon, "date": date})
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

    # download + encode thumbnails, shrinking if over the size budget
    ordered = [m for g in merged for m in g["members"]]
    raws = []
    for i, m in enumerate(ordered):
        try:
            raws.append(fetch(m["url"] + "=w640-no"))
        except Exception:
            raws.append(None)
        if (i + 1) % 25 == 0:
            print(f"  thumbs {i + 1}/{len(ordered)}")

    def encode_all(px, q):
        out = []
        for m, r in zip(ordered, raws):
            if r is None:
                out.append(None)
                continue
            try:
                im = ImageOps.exif_transpose(Image.open(io.BytesIO(r)))
                im.thumbnail((px, px))
                buf = io.BytesIO()
                im.convert("RGB").save(buf, "JPEG", quality=q, optimize=True, progressive=True)
                out.append((base64.b64encode(buf.getvalue()).decode(), im.size))
            except Exception:
                out.append(None)
        return out

    for px, q in [(560, 66), (480, 58), (400, 50), (320, 45)]:
        encoded = encode_all(px, q)
        total = sum(len(e[0]) for e in encoded if e)
        if total <= DATA_BUDGET:
            break
    print(f"image data: {total / 1e6:.1f} MB base64 at {px}px q{q}")

    places, photos, years = [], [], set()
    ei = 0
    for g in merged:
        kept = 0
        first = last = ""
        for m in g["members"]:
            e = encoded[ei]
            ei += 1
            if e is None:
                continue
            ds, yr = fmt_date(m["date"])
            if yr:
                years.add(yr)
            photos.append({"src": "data:image/jpeg;base64," + e[0],
                           "p": len(places), "date": ds, "y": yr,
                           "w": e[1][0], "h": e[1][1]})
            kept += 1
            last = ds or last
            first = first or ds
        if not kept:
            continue
        places.append({"name": g["name"], "x": g["x"], "y": g["y"], "n": kept,
                       "dates": (first + " – " + last) if first != last else first})

    if years:
        lo, hi = min(years), max(years)
        yrs = str(lo) if lo == hi else f"{lo}–{hi}"
        firstd = min((p for p in photos if p["date"]), key=lambda p: (p["y"], MONTHS.index(p["date"].split()[0]), int(p["date"].split()[1])))
        lastd = max((p for p in photos if p["date"]), key=lambda p: (p["y"], MONTHS.index(p["date"].split()[0]), int(p["date"].split()[1])))
        if lo == hi:
            daterange = f"{firstd['date']} – {lastd['date']}"
        else:
            daterange = f"{firstd['date']}, {firstd['y']} – {lastd['date']}, {lastd['y']}"
    else:
        yrs, daterange = "", ""

    n_mapped = sum(1 for p in places if p["x"] is not None)
    data_json = json.dumps({"places": places, "photos": photos},
                           separators=(",", ":")).replace("</", "<\\/")
    html = (TEMPLATE
            .replace("__NPHOTOS__", str(len(photos)))
            .replace("__NPLACES__", str(n_mapped))
            .replace("__YEARS__", yrs)
            .replace("__DATERANGE__", daterange)
            .replace("__STATEPATH__", state_path)
            .replace("__DATA__", data_json))
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"WROTE {OUT_PATH} ({os.path.getsize(OUT_PATH) / 1e6:.2f} MB)")
    print(f"SUMMARY photos={len(photos)} places={len(places)} range={daterange}")


TEMPLATE = r'''<title>Bloom Atlas</title>
<style>
:root {
  --bg: #F1F3EC;
  --surface: #FAFBF6;
  --ink: #232B20;
  --muted: #68705F;
  --line: #D9DCCB;
  --accent: #A93963;
  --accent-soft: #A9396322;
  --leaf: #567050;
  --state: #E3E7D8;
  --state-line: #F1F3EC;
  --frame: #FFFFFF;
  --frame-ink: #3A3A33;
  --frame-muted: #8A8A7E;
  --scrim: rgba(24, 28, 20, 0.82);
  --shadow: 0 2px 6px rgba(35, 43, 32, 0.14), 0 10px 24px rgba(35, 43, 32, 0.10);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #171A14;
    --surface: #21251C;
    --ink: #ECEBDF;
    --muted: #9BA18C;
    --line: #353C2E;
    --accent: #E084A9;
    --accent-soft: #E084A926;
    --leaf: #8FAF87;
    --state: #262C20;
    --state-line: #171A14;
    --scrim: rgba(8, 10, 6, 0.86);
    --shadow: 0 2px 6px rgba(0, 0, 0, 0.5), 0 12px 28px rgba(0, 0, 0, 0.45);
  }
}
:root[data-theme="dark"] {
  --bg: #171A14;
  --surface: #21251C;
  --ink: #ECEBDF;
  --muted: #9BA18C;
  --line: #353C2E;
  --accent: #E084A9;
  --accent-soft: #E084A926;
  --leaf: #8FAF87;
  --state: #262C20;
  --state-line: #171A14;
  --scrim: rgba(8, 10, 6, 0.86);
  --shadow: 0 2px 6px rgba(0, 0, 0, 0.5), 0 12px 28px rgba(0, 0, 0, 0.45);
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: "Iowan Old Style", "Palatino Linotype", Palatino, "Book Antiqua", Georgia, serif;
  font-size: 17px;
  line-height: 1.55;
}
.wrap { max-width: 1080px; margin: 0 auto; padding: 0 24px; }

.eyebrow {
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--leaf);
}
header.hero { padding: 72px 0 44px; text-align: center; }
header.hero h1 {
  font-size: clamp(44px, 7vw, 76px);
  font-weight: 400;
  letter-spacing: -0.01em;
  margin: 14px 0 10px;
  text-wrap: balance;
  line-height: 1.05;
}
header.hero h1 em { font-style: italic; color: var(--accent); }
.deck {
  max-width: 34em;
  margin: 0 auto;
  color: var(--muted);
  font-size: 19px;
  text-wrap: balance;
}
.statline {
  margin-top: 26px;
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 13.5px;
  color: var(--muted);
  display: flex;
  justify-content: center;
  flex-wrap: wrap;
  gap: 6px 0;
}
.statline b { color: var(--ink); font-weight: 600; }
.statline .dot { margin: 0 12px; color: var(--line); }

.divider {
  display: flex; align-items: center; justify-content: center;
  gap: 14px; margin: 10px auto 0; color: var(--leaf);
}
.divider::before, .divider::after {
  content: ""; height: 1px; width: 72px; background: var(--line);
}

section { padding: 52px 0 12px; }
.section-head { margin-bottom: 26px; }
.section-head h2 {
  font-size: clamp(28px, 4vw, 38px);
  font-weight: 400;
  margin: 8px 0 6px;
  text-wrap: balance;
}
.section-head p { color: var(--muted); margin: 0; max-width: 44em; }

.map-card {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: clamp(8px, 2.5vw, 28px);
  position: relative;
}
.map-card svg { display: block; width: 100%; height: auto; }
.states { fill: var(--state); stroke: var(--state-line); stroke-width: 1; }
.marker circle.spot {
  fill: var(--accent);
  fill-opacity: 0.85;
  stroke: var(--surface);
  stroke-width: 2;
  transition: fill-opacity 0.15s ease;
}
.marker circle.halo { fill: var(--accent); fill-opacity: 0.14; }
.marker { cursor: pointer; outline: none; }
.marker:hover circle.spot, .marker:focus-visible circle.spot { fill-opacity: 1; }
.marker:focus-visible circle.halo { fill-opacity: 0.3; }
.marker text {
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 13px;
  font-weight: 600;
  fill: var(--ink);
  paint-order: stroke;
  stroke: var(--surface);
  stroke-width: 3px;
  stroke-linejoin: round;
}
.marker text .count { font-weight: 400; fill: var(--muted); }
.map-note {
  margin-top: 10px;
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 12.5px;
  color: var(--muted);
}
#tooltip {
  position: absolute;
  pointer-events: none;
  background: var(--ink);
  color: var(--bg);
  border-radius: 5px;
  padding: 8px 12px;
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 12.5px;
  line-height: 1.45;
  max-width: 230px;
  opacity: 0;
  transition: opacity 0.12s ease;
  transform: translate(-50%, calc(-100% - 12px));
  white-space: nowrap;
  z-index: 5;
}
#tooltip.on { opacity: 1; }
#tooltip b { font-size: 13px; }

.chips {
  display: flex; flex-wrap: wrap; gap: 8px;
  margin: 0 0 30px;
}
.chip {
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 13px;
  font-weight: 500;
  color: var(--ink);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 7px 14px;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.chip:hover { border-color: var(--accent); }
.chip:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.chip.on {
  background: var(--accent);
  border-color: var(--accent);
  color: #FFF8FA;
}
.chip .n { opacity: 0.65; font-weight: 400; margin-left: 4px; }

.gallery-bar {
  display: flex; align-items: flex-end; justify-content: space-between;
  gap: 16px; flex-wrap: wrap; margin-bottom: 26px;
}
button.shuffle {
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--accent);
  background: var(--accent-soft);
  border: none;
  border-radius: 999px;
  padding: 10px 18px;
  cursor: pointer;
}
button.shuffle:hover { filter: brightness(0.96); }
button.shuffle:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

#gallery {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  align-items: flex-start;
  gap: 34px 26px;
  padding: 18px 0 46px;
}
.print {
  background: var(--frame);
  padding: 9px 9px 10px;
  border-radius: 2px;
  box-shadow: var(--shadow);
  width: 208px;
  cursor: zoom-in;
  border: none;
  text-align: left;
  transition: transform 0.25s ease, box-shadow 0.25s ease;
}
.print img { display: block; width: 100%; height: auto; border-radius: 1px; background: #DDD; }
.print figcaption, .print .cap {
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 11px;
  color: var(--frame-ink);
  padding-top: 7px;
  display: flex;
  justify-content: space-between;
  gap: 8px;
}
.print .cap .date { color: var(--frame-muted); }
.print:hover, .print:focus-visible { transform: rotate(0deg) translateY(-4px) scale(1.04) !important; z-index: 2; position: relative; }
.print:focus-visible { outline: 3px solid var(--accent); outline-offset: 3px; }

#lightbox {
  position: fixed; inset: 0;
  background: var(--scrim);
  display: none;
  align-items: center; justify-content: center;
  flex-direction: column;
  z-index: 50;
  padding: 28px;
}
#lightbox.on { display: flex; }
#lightbox img {
  max-width: min(92vw, 700px);
  max-height: 78vh;
  border: 10px solid #FFF;
  border-radius: 2px;
  box-shadow: 0 24px 60px rgba(0,0,0,0.5);
}
#lightbox .lb-cap {
  font-family: ui-sans-serif, system-ui, sans-serif;
  color: #F3F1E8;
  font-size: 14px;
  margin-top: 16px;
  text-align: center;
}
#lightbox .lb-cap b { font-weight: 600; }
#lightbox .lb-cap span { opacity: 0.7; }
#lb-close {
  position: absolute; top: 18px; right: 22px;
  background: none; border: none; color: #F3F1E8;
  font-size: 32px; line-height: 1; cursor: pointer; padding: 6px;
  font-family: ui-sans-serif, system-ui, sans-serif;
}
#lb-close:focus-visible { outline: 2px solid #FFF; }

footer {
  border-top: 1px solid var(--line);
  margin-top: 30px;
  padding: 30px 0 56px;
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 13px;
  color: var(--muted);
  text-align: center;
}
footer a { color: var(--leaf); }

@media (prefers-reduced-motion: reduce) {
  * { transition: none !important; }
}
@media (max-width: 560px) {
  #gallery { gap: 26px 16px; }
  .print { width: 44%; min-width: 140px; }
  .marker text { font-size: 17px; }
}
</style>

<header class="hero">
  <div class="wrap">
    <div class="eyebrow">A field record &middot; __YEARS__</div>
    <h1>Bloom <em>Atlas</em></h1>
    <p class="deck">One summer of flowers, photographed wherever they were found &mdash; and pinned back onto the map by the camera that saw them.</p>
    <div class="statline">
      <span><b>__NPHOTOS__</b>&nbsp;photographs</span><span class="dot">&middot;</span>
      <span><b>__NPLACES__</b>&nbsp;places</span><span class="dot">&middot;</span>
      <span><b>__DATERANGE__</b></span>
    </div>
    <div class="divider" aria-hidden="true">&#10047;</div>
  </div>
</header>

<section id="map-section">
  <div class="wrap">
    <div class="section-head">
      <div class="eyebrow">The map</div>
      <h2>Where each one was found</h2>
      <p>Every photograph carries the GPS fix of the ground it was taken on. Marker size reflects how many flowers were gathered at each stop &mdash; select a marker to see them below.</p>
    </div>
    <div class="map-card">
      <svg viewBox="0 0 975 610" role="img" aria-label="Map of the contiguous United States showing __NPLACES__ photo locations">
        <path class="states" d="__STATEPATH__"></path>
        <g id="markers"></g>
      </svg>
      <div id="tooltip" role="status"></div>
    </div>
    <p class="map-note">Locations read from each photograph&rsquo;s camera GPS data.</p>
  </div>
</section>

<section id="gallery-section">
  <div class="wrap">
    <div class="gallery-bar">
      <div class="section-head" style="margin-bottom:0">
        <div class="eyebrow">The collection</div>
        <h2>Scattered blooms</h2>
        <p id="filter-note">Every print lands at a slightly different angle &mdash; scatter them again, or select any one for a closer look.</p>
      </div>
      <button class="shuffle" id="shuffle">&#10047;&nbsp; Scatter again</button>
    </div>
    <div class="chips" id="chips" role="group" aria-label="Filter photographs by place"></div>
  </div>
  <div class="wrap" style="max-width:1180px">
    <div id="gallery"></div>
  </div>
</section>

<footer>
  <div class="wrap">
    Photographs from a <a href="https://photos.app.goo.gl/Huo45z7YZ9tgUHhD7" target="_blank" rel="noopener">shared Google Photos album</a> &middot; locations from camera GPS &middot; map drawn in an Albers equal-area projection
  </div>
</footer>

<div id="lightbox" role="dialog" aria-modal="true" aria-label="Photograph viewer">
  <button id="lb-close" aria-label="Close viewer">&times;</button>
  <img id="lb-img" src="" alt="">
  <div class="lb-cap"><b id="lb-place"></b> <span id="lb-date"></span></div>
</div>

<script type="application/json" id="site-data">__DATA__</script>
<script>
(function () {
  var DATA = JSON.parse(document.getElementById('site-data').textContent);
  var PLACES = DATA.places, PHOTOS = DATA.photos;
  var STATE_ABBR = {
    'Alabama':'AL','Alaska':'AK','Arizona':'AZ','Arkansas':'AR','California':'CA','Colorado':'CO',
    'Connecticut':'CT','Delaware':'DE','Florida':'FL','Georgia':'GA','Hawaii':'HI','Idaho':'ID',
    'Illinois':'IL','Indiana':'IN','Iowa':'IA','Kansas':'KS','Kentucky':'KY','Louisiana':'LA',
    'Maine':'ME','Maryland':'MD','Massachusetts':'MA','Michigan':'MI','Minnesota':'MN',
    'Mississippi':'MS','Missouri':'MO','Montana':'MT','Nebraska':'NE','Nevada':'NV',
    'New Hampshire':'NH','New Jersey':'NJ','New Mexico':'NM','New York':'NY','North Carolina':'NC',
    'North Dakota':'ND','Ohio':'OH','Oklahoma':'OK','Oregon':'OR','Pennsylvania':'PA',
    'Rhode Island':'RI','South Carolina':'SC','South Dakota':'SD','Tennessee':'TN','Texas':'TX',
    'Utah':'UT','Vermont':'VT','Virginia':'VA','Washington':'WA','West Virginia':'WV',
    'Wisconsin':'WI','Wyoming':'WY','District of Columbia':'DC'
  };
  PLACES.forEach(function (p) {
    var parts = p.name.split(', ');
    p.short = parts.length > 1 ? parts[0] + ', ' + (STATE_ABBR[parts[1]] || parts[1]) : parts[0];
  });

  var filter = -1; // -1 = all
  var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ---------- map markers ---------- */
  var LABELS = {
    'Orlando, Florida':          { dx: 28,  dy: 5,   anchor: 'start' },
    'St. Louis area, Missouri':  { dx: 18,  dy: -4,  anchor: 'start' },
    'Davis County, Utah':        { dx: -14, dy: 5,   anchor: 'end' },
    'Crawford County, Missouri': { dx: 6,   dy: 24,  anchor: 'start' },
    'Branson, Missouri':         { dx: -13, dy: 10,  anchor: 'end' },
    'Moscow, Idaho':             { dx: 18,  dy: 5,   anchor: 'start' }
  };
  var svgNS = 'http://www.w3.org/2000/svg';
  var markersG = document.getElementById('markers');
  var tooltip = document.getElementById('tooltip');
  var mapCard = document.querySelector('.map-card');

  PLACES.forEach(function (p, pi) {
    if (p.x == null) return; // photos without GPS: chip only, no marker
    var r = 4 + Math.sqrt(p.n) * 2;
    var g = document.createElementNS(svgNS, 'g');
    g.setAttribute('class', 'marker');
    g.setAttribute('tabindex', '0');
    g.setAttribute('role', 'button');
    g.setAttribute('aria-label', p.name + ', ' + p.n + ' photographs. Activate to view them.');
    var halo = document.createElementNS(svgNS, 'circle');
    halo.setAttribute('class', 'halo');
    halo.setAttribute('cx', p.x); halo.setAttribute('cy', p.y); halo.setAttribute('r', r + 7);
    var spot = document.createElementNS(svgNS, 'circle');
    spot.setAttribute('class', 'spot');
    spot.setAttribute('cx', p.x); spot.setAttribute('cy', p.y); spot.setAttribute('r', r);
    var lbl = document.createElementNS(svgNS, 'text');
    var L = LABELS[p.name] || { dx: 14, dy: 5, anchor: 'start' };
    lbl.setAttribute('x', p.x + (L.anchor === 'end' ? -r + L.dx : r + L.dx - 14));
    lbl.setAttribute('y', p.y + L.dy);
    lbl.setAttribute('text-anchor', L.anchor);
    lbl.textContent = p.short + ' ';
    var cnt = document.createElementNS(svgNS, 'tspan');
    cnt.setAttribute('class', 'count');
    cnt.textContent = '(' + p.n + ')';
    lbl.appendChild(cnt);
    g.appendChild(halo); g.appendChild(spot); g.appendChild(lbl);

    function showTip() {
      tooltip.innerHTML = '<b>' + p.name + '</b><br>' + p.n +
        (p.n === 1 ? ' photograph' : ' photographs') + ' &middot; ' + p.dates;
      var cardBox = mapCard.getBoundingClientRect();
      var spotBox = spot.getBoundingClientRect();
      tooltip.style.left = (spotBox.left + spotBox.width / 2 - cardBox.left) + 'px';
      tooltip.style.top = (spotBox.top - cardBox.top) + 'px';
      tooltip.classList.add('on');
    }
    function hideTip() { tooltip.classList.remove('on'); }
    function select() {
      setFilter(pi);
      document.getElementById('gallery-section').scrollIntoView(
        reduceMotion ? {} : { behavior: 'smooth' });
    }
    g.addEventListener('mouseenter', showTip);
    g.addEventListener('mouseleave', hideTip);
    g.addEventListener('focus', showTip);
    g.addEventListener('blur', hideTip);
    g.addEventListener('click', select);
    g.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); select(); }
    });
    markersG.appendChild(g);
  });

  /* ---------- filter chips ---------- */
  var chipsBox = document.getElementById('chips');
  function makeChip(label, n, value) {
    var b = document.createElement('button');
    b.className = 'chip';
    b.setAttribute('aria-pressed', 'false');
    b.innerHTML = label + '<span class="n">' + n + '</span>';
    b.addEventListener('click', function () { setFilter(value); });
    chipsBox.appendChild(b);
    return b;
  }
  var chipEls = [makeChip('All places', PHOTOS.length, -1)];
  PLACES.forEach(function (p, pi) { chipEls.push(makeChip(p.short, p.n, pi)); });

  function setFilter(v) {
    filter = v;
    chipEls.forEach(function (c, i) {
      var on = (i === 0 ? -1 : i - 1) === filter;
      c.classList.toggle('on', on);
      c.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    renderGallery();
  }

  /* ---------- gallery ---------- */
  var gallery = document.getElementById('gallery');
  var order = PHOTOS.map(function (_, i) { return i; });

  function shuffleOrder() {
    for (var i = order.length - 1; i > 0; i--) {
      var j = Math.floor(Math.random() * (i + 1));
      var t = order[i]; order[i] = order[j]; order[j] = t;
    }
  }

  function renderGallery() {
    gallery.textContent = '';
    var frag = document.createDocumentFragment();
    order.forEach(function (idx) {
      var ph = PHOTOS[idx];
      if (filter !== -1 && ph.p !== filter) return;
      var place = PLACES[ph.p];
      var card = document.createElement('button');
      card.className = 'print';
      var rot = (Math.random() * 11 - 5.5).toFixed(2);
      var dy = (Math.random() * 12 - 6).toFixed(1);
      card.style.transform = 'rotate(' + rot + 'deg) translateY(' + dy + 'px)';
      card.setAttribute('aria-label',
        'Flower photographed in ' + place.name + (ph.date ? ', ' + ph.date : '') + '. Open larger view.');
      var img = document.createElement('img');
      img.src = ph.src;
      img.alt = '';
      img.width = ph.w; img.height = ph.h;
      img.decoding = 'async';
      var cap = document.createElement('span');
      cap.className = 'cap';
      cap.innerHTML = '<span>' + place.short + '</span><span class="date">' + ph.date + '</span>';
      card.appendChild(img);
      card.appendChild(cap);
      card.addEventListener('click', function () { openLightbox(idx); });
      frag.appendChild(card);
    });
    gallery.appendChild(frag);
  }

  shuffleOrder();
  renderGallery();
  document.getElementById('shuffle').addEventListener('click', function () {
    shuffleOrder();
    renderGallery();
  });

  /* ---------- lightbox ---------- */
  var lb = document.getElementById('lightbox');
  var lbImg = document.getElementById('lb-img');
  var lastFocus = null;
  function openLightbox(idx) {
    var ph = PHOTOS[idx], place = PLACES[ph.p];
    lastFocus = document.activeElement;
    lbImg.src = ph.src;
    lbImg.alt = 'Flower photographed in ' + place.name + (ph.date ? ' on ' + ph.date : '');
    document.getElementById('lb-place').textContent = place.name;
    document.getElementById('lb-date').textContent = ph.date ? '· ' + ph.date + (ph.y ? ', ' + ph.y : '') : '';
    lb.classList.add('on');
    document.getElementById('lb-close').focus();
  }
  function closeLightbox() {
    lb.classList.remove('on');
    lbImg.src = '';
    if (lastFocus) lastFocus.focus();
  }
  document.getElementById('lb-close').addEventListener('click', closeLightbox);
  lb.addEventListener('click', function (e) { if (e.target === lb) closeLightbox(); });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && lb.classList.contains('on')) closeLightbox();
  });
})();
</script>
'''

if __name__ == "__main__":
    main()
