# Bloom Atlas

A field record of one summer of flowers: every photo in a
[shared Google Photos album](https://photos.app.goo.gl/Huo45z7YZ9tgUHhD7)
pinned onto a US map by its camera GPS, plus a scattered-print gallery.

The images are **hotlinked straight from Google Photos** — nothing here stores
or re-encodes them. The only build product is `site/data.json`: the photo
list, dates, GPS clusters, and place names, extracted from each original's
EXIF header.

## How it refreshes

There is no schedule. When photos are added to the album, press
**Actions → Refresh and deploy → Run workflow** on GitHub. The workflow runs
`build_data.py` (about a minute) and redeploys the Pages site.

## Files

- `site/index.html` — the static page; fetches `data.json` and hotlinks images
- `build_data.py` — metadata builder: scrapes the album, reads EXIF GPS/dates
  via range requests, clusters stops, reverse-geocodes new ones (Nominatim),
  writes `site/data.json`
- `build_site.py` — legacy self-contained builder that baked base64 thumbnails
  into a single HTML file (kept for the Claude artifact fallback)

Local preview: `python3 build_data.py site/data.json && python3 -m http.server -d site`
