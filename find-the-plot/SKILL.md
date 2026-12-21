---
name: find-the-plot
description: Trigger on /find-the-plot <URL>, /find_the_plot <URL>, or any request to pinpoint the exact Polish cadastral parcel (działka ewidencyjna), street address, and building footprint for a property listing using official Polish government geospatial services (Warsaw BGiK WFS, GUGiK EGiB WFS, ULDK, and GUGiK High-Resolution Orthophotos).
---

# Find the Plot — Polish Cadastral & Aerial Property Locator

Locate the exact cadastral parcel (`ID_DZIALKI`), official building record (`ID_BUDYNKU`), street address (`EMUiA`), and verified aerial match for a Polish house or land listing URL.

Works with local DreamHome listing pages (`http://<host>:<port>/listing/<portal>/<id>`), external Polish real-estate portals (`nieruchomosci-online.pl`, `otodom.pl`, `gratka.pl`, `morizon.pl`, `olx.pl`, `adresowo.pl`), or manually supplied attributes (plot area, district/coordinates, floor plan, photos).

## Helper Script & API Reference

- Executable stdlib-only CLI: [scripts/find_plot.py](scripts/find_plot.py) (zero third-party Python packages required).
- Official Polish government WFS/WMS/ULDK schemas, Warsaw district TERYT codes, and CRS axis-order rules: [references/polish-egib-apis.md](references/polish-egib-apis.md).

## End-to-End Procedure

Always create a scratch folder under the conversation artifact scratch directory (or `/tmp/find_plot_<slug>`) for downloaded photos, candidate grids, and orthophoto overlays — never write temporary artifacts into a git repository.

### Step 1 — Extract All Listing Signals & Media

1. Run the listing inspector on the supplied URL:

   ```bash
   python3 "<skill-dir>/scripts/find_plot.py" inspect-url "<LISTING_URL>" --out "<SCRATCH_DIR>"
   ```

   - For local DreamHome listing pages, `inspect-url` automatically extracts the title, plot area (`m²`), usable area (`m²`), storeys, approximate portal coordinates, Polish/English description, **all grouped duplicate offers on the same host** (which often carry a tighter sub-district tag or closer pin), and downloads all listing photos into `<SCRATCH_DIR>/photos/`.
   - For external portals blocked by JS rendering or anti-bot walls, open the URL with the browser tool to read the attributes and photos. Never attempt to bypass a CAPTCHA.

2. Inspect the downloaded photos (using `read_file`), prioritizing **floor plans** (often the last photo) and **exterior / garden / roof / attic / window-view photos**. Record the architectural fingerprint:
   - **Plot area** ($m^2$) — primary quantitative filter.
   - **Storeys** (`parter` + `I piętro` + `II piętro` / `poddasze` — note EGiB may record a house with a converted attic as either `2` or `3` above-ground floors).
   - **Detached vs. semi-detached / terraced** (`wolnostojący` vs. `bliźniak` / `szeregowiec`).
   - **Distinctive geometry:** curved bays/turrets, L-shaped garage wings, roof terraces (`taras`), skylights, solar panels, indoor/outdoor pools, dormer arrangement, driveway orientation, and neighboring building colors/shapes.
   - **Location clues:** district (`dzielnica`), sub-district (`osiedle`), nearby landmarks, street mentions, and approximate portal pin.

### Step 2 — Filter Official Polish EGiB Parcels & Buildings

Run `search` against the official government EGiB WFS to pull every parcel matching the plot area and cross-reference it with building footprints (`budynki`) and address points (`punkty_adresowe`):

- **Inside Warsaw (fastest — server-side ECQL `area(GEOMETRY)` filter on Warsaw BGiK WFS):**

  ```bash
  python3 "<skill-dir>/scripts/find_plot.py" search \
    --area <PLOT_M2> --tol 3 \
    --district <WARSAW_DISTRICT> \
    --pin-lat <PIN_LAT> --pin-lon <PIN_LON> \
    --out "<SCRATCH_DIR>"
  ```

  If the listing sits near a district border (or no district is known), omit `--district` and search by radius across all Warsaw districts:

  ```bash
  python3 "<skill-dir>/scripts/find_plot.py" search \
    --area <PLOT_M2> --tol 3 \
    --lat <PIN_LAT> --lon <PIN_LON> --radius-m 2500 \
    --out "<SCRATCH_DIR>"
  ```

- **Outside Warsaw (nationwide Poland via GUGiK `UslugaZbiorcza` EGiB WFS):**

  ```bash
  python3 "<skill-dir>/scripts/find_plot.py" search \
    --nationwide \
    --area <PLOT_M2> --tol 5 \
    --lat <PIN_LAT> --lon <PIN_LON> --radius-m 1500 \
    --out "<SCRATCH_DIR>"
  ```

- Inspect `<SCRATCH_DIR>/candidates_grid.svg.png` (or `.svg`) with `read_file` alongside the listing floor plan. Shortlist the top 3–8 candidates matching storey count, building footprint size (`~usable_area / storeys`), detachment, proximity to the pin/sub-district, and footprint geometry.

> **Important:** EGiB ground-floor polygons often simplify curved bays into straight segments and omit cantilevered upper-floor bays, roof skylights, terraces, and solar panels. Never eliminate a plausible candidate on polygon vertex count alone — always check the aerial orthophoto in Step 3.

### Step 3 — Ground-Truth on GUGiK High-Resolution Orthophotos

Download official GUGiK High-Resolution aerial orthophotos with the parcel boundary, neighboring parcel lines, building footprint, and EMUiA house numbers overlaid:

```bash
python3 "<skill-dir>/scripts/find_plot.py" ortho \
  --parcel-id "<ID_DZIALKI_1>" --parcel-id "<ID_DZIALKI_2>" \
  --out "<SCRATCH_DIR>/ortho" \
  --check-rcn
```

Inspect every generated `*_overlay.svg.png` with `read_file` and verify a 1-to-1 match against the listing photos and floor plan:
- Roof geometry (pitched vs. flat, ridge direction, dormers, skylights, solar panels).
- Facade projections (curved bays, turrets, porches, attached garages, upper-floor terraces).
- Driveway and street geometry (corner plot vs. mid-block, side-lane access, garden layout).
- Surrounding context visible through windows or garden photos (neighboring roof color, sheds, trees, fences).

### Step 4 — Escalation Ladder (When the First Pass Misses)

If none of the first-pass candidates match visually:
1. **Widen area tolerance** (`--tol 10` or `--tol 20`): brokers sometimes round, copy outdated numbers, or quote land-register area that differs slightly from digitized EGiB polygon geometry.
2. **Expand spatial scope:** drop `--district` and run `--lat <PIN_LAT> --lon <PIN_LON> --radius-m 3500` to catch adjacent districts/communes (brokers frequently market border houses under a neighboring prestigious district).
3. **Check composite multi-parcel / leased-strip plots:** some single-family properties span two adjacent parcels (e.g., main residential parcel + front driveway strip or rear wooded municipal garden strip advertised as `"456 m² + 400 m²"`). Inspect adjacent parcels touching promising buildings and flag ownership vs. lease (`dzierżawa`) caveats.
4. **Building-first search:** when plot area is missing or inaccurate, filter `wfs:budynki` near the pin by `KONDYGNACJE_NADZIEMNE` and footprint area (`usable_area / storeys ± 25%`), then inspect orthophotos of matching roofs.
5. **Off-plan / under-construction developer estates:** if the listing shows 3D renders, `"stan deweloperski"`, or a handover date in the future, individual house plots are usually **not yet subdivided in EGiB** (`ID_BUDYNKU` absent) and the portal pin is often a district placeholder several km away:
   - Search the web using exact marketing fingerprints (number of homes, shared park area, exact usable `m²` to two decimals, nearby landmarks/streets) to identify the developer project name and official site.
   - Extract the developer's site coordinates and full unit roster (often embedded in the HTML/JS table or interactive map JSON) to match the exact unit number (`Dom #`) by unique plot `m²` and orientation.
   - Locate the **parent EGiB parcel** containing the developer's site coordinates, match its polygon shape against the aerial site render, and check GUGiK RCN for a recent bulk land-acquisition transaction on that parent parcel.

### Step 5 — Auto-Update DreamHome Pin & Trace Backlink (High / Very-High Confidence)

Whenever the listing comes from a live DreamHome instance (`http(s)://<host>:<port>/listing/<portal>/<id>`) and your verification reaches **`high`** or **`very-high`** confidence, immediately write the confirmed exact pin and a human-auditable conversation backlink (`conversation://<CONVERSATION_ID>`) back to DreamHome:

#### Preferred One-Command Shortcut

```bash
python3 "<skill-dir>/scripts/find_plot.py" update-dreamhome \
  --listing-url "<DREAMHOME_LISTING_URL>" \
  --lat <LAT> --lon <LON> \
  --address "<FULL_STREET_ADDRESS>" \
  --parcel-id "<ID_DZIALKI>" \
  --building-id "<ID_BUDYNKU>" \
  --conversation-id "<CONVERSATION_ID>" \
  --confidence high \
  --summary "<1-LINE_EVIDENCE_SUMMARY>"
```

What `update-dreamhome` enforces automatically:
- Refuses to write unless `--confidence` is `high` or `very-high`.
- Fetches the live listing page first to check for a pre-existing human exact pin (`exactLat`, `exactLon`, and the saved map link in `<textarea name="location">`).
- **Preserves conflicting old exact pins:** if an existing exact pin is already saved and lies **≥ 50 m** away (`--preserve-threshold-m 50`), it appends `from Antigravity, comment: old exact link <OLD_LINK>` to the comment so no prior human work is ever lost.
- `POST`s the new exact pin to `/listing/<portal>/<id>/location` **without** `location=` so DreamHome persists `lat`, `lon` (precision `±10 m`), `address`, `google_maps_url`, `note` (with `conversation://<CONVERSATION_ID>`), and `use_exact=1`, immediately recalculating commutes.
- `POST`s a full trace comment (`author=Antigravity`, address, parcel/building IDs, Geoportal & Google Maps links, `conversation://<CONVERSATION_ID>`, evidence, and any preserved old exact link) to `/listing/<portal>/<id>/comment`.
- Supports `--dry-run` to preview payloads before mutating.

#### Direct `curl` POST Shortcuts (Reference)

```bash
# 1) Save exact pin + address + note (omit `location` so lat/lon are never re-geocoded)
curl -sS -i -X POST "<BASE_URL>/listing/<portal>/<id>/location" \
  --data-urlencode "lat=<LAT>" \
  --data-urlencode "lon=<LON>" \
  --data-urlencode "address=<FULL_STREET_ADDRESS>" \
  --data-urlencode "google_maps_url=https://www.google.com/maps/search/?api=1&query=<LAT>,<LON>" \
  --data-urlencode "note=Antigravity (high) | parcel <ID_DZIALKI> | conversation://<CONVERSATION_ID>" \
  --data-urlencode "use_exact=1"

# 2) Add trace comment (include old-pin line whenever an existing exact pin was >= 50 m away)
curl -sS -i -X POST "<BASE_URL>/listing/<portal>/<id>/comment" \
  --data-urlencode "author=Antigravity" \
  --data-urlencode "body=Antigravity exact location verified (high confidence): <FULL_STREET_ADDRESS>
Parcel: <ID_DZIALKI>
Geoportal: https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel=<ID_DZIALKI>
Trace: conversation://<CONVERSATION_ID>
from Antigravity, comment: old exact link <OLD_EXACT_LINK_IF_DIFFERENT>"
```

Expected response: `HTTP/1.1 303 See Other` with `location: /listing/<portal>/<id>?msg=Exact+location+saved+and+commute+recalculated.` (never treat `flash_error=` in the redirect header as success).

### Step 6 — Known Errors, Gotchas & Field Cases

- **GUGiK `HighResolution` WMS blank white tiles:** For some sectors (e.g., parts of Ursynów and southern Wilanów), `ORTO/WMS/HighResolution` returns a valid `image/jpeg` that is solid white (~10 KB at 600 px, ~28 KB at 1000 px, ~40 KB at 1200 px). `fetch_orthophoto` automatically detects low-entropy blank tiles (`< max(18 KB, 0.05 * width * height)`) and falls back to `ORTO/WMS/StandardResolution`.
- **GUGiK RCN WFS `EPSG:2180` axis order:** `https://mapy.geoportal.gov.pl/wss/service/rcn` (WFS 1.1.0) requires **`(Northing, Easting)`** inside `<Box srsName="EPSG:2180"><coordinates>minN,minE maxN,maxE</coordinates></Box>`. Passing `(Easting, Northing)` queries transposed coordinates in another voivodeship and produces false hits.
- **Warsaw BGiK WFS `punkty_adresowe` field names:** Unlike `wfs:dzialki` and `wfs:budynki` (which use `GEOMETRY`), `wfs:punkty_adresowe` uses geometry column `SHAPE`, street name `NAZWA_ULICY`, and house number `NUMER_PORZADKOWY`.
- **SVG `<image>` compatibility in `rsvg-convert`:** Always include both `href` and `xlink:href` (with `xmlns:xlink="http://www.w3.org/1999/xlink"`) on embedded base64 orthophotos so `rsvg-convert` never rasterizes a blank white background.
- **Rowhouse / semi-detached mirror-twin disambiguation & aerial parallax:** Aerial orthophotos exhibit ~2–3 m roof-tilt parallax relative to ground-level EGiB footprints. Never pick between mirror-image twins from roof alignment alone — cross-check interior-to-exterior rear step handedness, attic skylight slope side, front facade projection offset, and sightlines to neighboring roofs.
- **DreamHome `location` vs. `lat`/`lon` precedence:** In `POST /listing/<portal>/<id>/location`, if the `location` field is non-empty, DreamHome ignores `lat`, `lon`, `address`, and `google_maps_url` and parses `location` alone. Always omit `location` when sending structured `lat` + `lon` + `address` + `google_maps_url` + `note`.
- **Multiple DreamHome hosts (LAN production vs. local dev):** Always `POST` updates back to the **same host** (`scheme://host:port`) that the user supplied in the listing URL (e.g. `https://dreamhome.lan:9000` vs. `http://127.0.0.1:9000`) — local dev instances may have an older DB snapshot.

### Step 7 — Final Report Format

Present a concise, verifiable answer containing:
1. **Confirmed Address & Cadastral IDs:**
   - Full street address + postal code + district/sub-district.
   - `ID_DZIALKI` (Obręb + Działka nr) and `ID_BUDYNKU` (`RODZAJ`, `KONDYGNACJE_NADZIEMNE`, ground footprint in `m²`).
   - Official polygon area (`m²`) vs. listed plot area (`m²`).
2. **Coordinates & Direct Links:**
   - WGS84 coordinates (parcel centroid and EMUiA address point).
   - Google Maps link (`https://www.google.com/maps/search/?api=1&query=<lat>,<lon>`).
   - Official Geoportal direct parcel link (`https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel=<ID_DZIALKI>`).
3. **Verification Evidence:**
   - Bullet list of matched architectural, roof, and site features confirmed against the listing floor plan/photos.
   - Clickable file link to the rendered orthophoto overlay image (`*_overlay.svg.png`) and candidate grid (`candidates_grid.svg.png`).
   - Note whether GUGiK RCN has any historical notarised transaction (`ms:dzialki` / `ms:budynki`) for the confirmed plot.
4. **DreamHome Update Status:** Confirm whether the exact pin and conversation backlink comment were posted (and whether an older conflicting pin was preserved in comments).
5. **Confidence & Caveats:** If evidence is partial (e.g., no exterior photos or floor plan in the listing, or off-plan subdivision pending), state the confidence level and list any runner-up parcel IDs or caveats honestly rather than guessing.
