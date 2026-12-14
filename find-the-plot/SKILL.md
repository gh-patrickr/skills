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
3. **Check composite multi-parcel plots:** some single-family properties span two adjacent parcels (e.g., main residential parcel + private access strip or split backyard) whose combined area equals the listed plot size. Check adjacent parcels touching promising buildings.
4. **Building-first search:** when plot area is missing or inaccurate, filter `wfs:budynki` near the pin by `KONDYGNACJE_NADZIEMNE` and footprint area (`usable_area / storeys ± 25%`), then inspect orthophotos of matching roofs.

### Step 5 — Final Report Format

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
4. **Confidence & Caveats:** If evidence is partial (e.g., no exterior photos or floor plan in the listing), state the confidence level and list the remaining runner-up parcel IDs honestly rather than guessing.
