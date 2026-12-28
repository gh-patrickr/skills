---
name: find-the-plot
description: Trigger on /find-the-plot <URL>, /find_the_plot <URL>, or any request to pinpoint the exact Polish cadastral parcel (działka ewidencyjna), street address, and building footprint for a property listing using official Polish government geospatial services (Warsaw BGiK WFS, GUGiK EGiB WFS, ULDK, UUG, RCN, and GUGiK High-Resolution Orthophotos).
---

# Find the Plot — Polish Cadastral & Aerial Property Locator

Locate the exact cadastral parcel (`ID_DZIALKI`), building record (`ID_BUDYNKU`), street address (EMUiA / PRG), and an aerial-photo match for a Polish house or land listing, then save the pin back to DreamHome.

Works with DreamHome listing pages (`http(s)://<host>:<port>/listing/<portal>/<id>`), external Polish portals (`otodom.pl`, `gratka.pl`, `morizon.pl`, `olx.pl`, `adresowo.pl`, `nieruchomosci-online.pl`), or hand-supplied attributes.

- CLI (stdlib-only, Python ≥ 3.9): [scripts/find_plot.py](scripts/find_plot.py) — run `find_plot.py <cmd> --help`.
- Service schemas, TERYT codes, CRS axis rules: [references/polish-egib-apis.md](references/polish-egib-apis.md).
- Accuracy regression harness for scoring changes: [scripts/benchmark_auto.py](scripts/benchmark_auto.py).

## Token budget rules (read first)

An analysis of ~700 BACKEND runs showed most tokens went into things a script does better. Follow these rules:

1. **Use the subcommands below. Do not write inline Python against `find_plot` internals.** Agents in past runs guessed function names (`wgs84_to_epsg2178`, `wfs_get`, `poly_area`) and wrong `fetch_orthophoto` signatures hundreds of times. If you really need the Python API, run `find_plot.py api` first. Python in the BACKEND is 3.11: **no backslashes inside f-string `{…}` expressions** (227 past failures).
2. **Read sheets, not single images.** `auto` writes ONE photo contact sheet and ONE ortho sheet of the top candidates. Read those first. After that, open at most 2–3 single photos or floor plans at `MediaResolution: medium`. Do not re-read an image you already viewed.
3. **Don't read `listing.json`.** `auto` / `inspect-url` already print the fingerprint, description, grouped offers, saved pin and any **prior Antigravity result**.
4. **`search_web` smartly, not as brute-force house-number guessing.** For finished homes, exhaust `auto` + page 2 + the scripted EGiB ladder first, then use focused `search_web` queries (exact unique room sizes, broker name, distinctive phrases) if EGiB alone didn't isolate it. **Exception — off-plan / developer estates:** when `auto` prints `OFF-PLAN / DEVELOPER ESTATE DETECTED`, run its suggested 2–3 `search_web` queries **immediately** to get the project site & unit roster instead of wasting turns on unsubdivided single-plot queries.
5. **Escalate with scripts, NEVER custom brute-force district sweeps:** `ortho --offset 12`, `around`, `street`, `buildings`, `rcn` replace the hand-written BBOX / address / RCN / roof-sweep scripts that past sessions kept rewriting. **Explicitly prohibited:** writing ad-hoc Python scripts to render district-wide polygon-IoU / shape-matching / multi-year fotoplan montages (`shape_sheet`, `warsaw_sheet`, `att2nd_sheet`, `montage`) across dozens of unranked houses when the structured clues didn't isolate a candidate.
6. **Hard stop at 30 planner turns (~90 steps) or 12 minutes:** Normal listings finish in 5–15 turns with `auto`, and hard composite/off-plan ones in 12–26 turns. If you have not reached `high` confidence by **turn 30**, **STOP searching immediately** and write your final report with the best runner-ups and honest medium/low confidence — never burn 40–50+ turns thrashing. (On `BACKEND`, `agy-bridge` also enforces a hard cutoff at **36 turns / 15 min / 2.8M tokens**.)

## Fast path (most listings: 6–10 turns)

Use a scratch dir under the conversation (`<brain>/<conversation-id>/scratch/find_plot_<slug>`). Never write scratch files into a git repo.

### 1 — One command does inspection, search, scoring, RCN and ortho

```bash
python3 "<skill-dir>/scripts/find_plot.py" auto "<LISTING_URL>" --out "<SCRATCH_DIR>"
```

`auto` runs these steps deterministically (~30–45 s via OR-batched Warsaw WFS):
- Fetches the listing and all grouped duplicate offers on the same host in parallel (repairing obvious portal plot-area typos like `41900` vs `419 m²` from the Polish description). Downloads photos in parallel (floor plans saved as `floorplan_NN.jpg`) and builds `photos_contact_sheet.svg.png`.
- Fingerprints the description: `property_type` (detached / semi-detached / terraced), `storeys_est` + `has_attic` + `is_offplan` + `usable_2dec`, `year_built`, features (pool, roof terrace, PV, garage…), cleaned street mentions (with Polish declension handling), estate names, Warsaw district / neighbourhood / suburb commune, and rental flag.
- Collects **all distinct pins** across the primary listing and grouped duplicate offers (switching to nationwide GUGiK if any pin or the title names a Warsaw suburb), and merges **7 fast candidate sources** in parallel: tight plot area (±2.5%), wide area (±13%), 2× area (undivided semi-detached twin parcels), **building-footprint matches (`usable / storeys`, 0.55–1.70× within 1 km)**, every parcel within 260 m of each distinct pin, tight district match, and parcels along any mentioned Warsaw street.
- Enriches up to ~260–400 tiered candidates via OR-batched BBOX WFS queries: buildings (floors, footprint, **residential-only attached neighbours**, and `share` on parcel when EGiB records both twin halves as one building), EMUiA addresses, **adjacent composite-parcel `A+B` & consecutive-split sums**, and retains empty-building parcels near pins / exact areas for off-plan homes.
- **Scores** candidates on area fit (including composite `A+B` sums, undivided 2× twin parcels & 2× twin footprints, and off-plan parent parcels), storeys (attic-aware), footprint ≈ usable/storeys (penalizing tiny sheds < 25 m²), detached/semi/terraced vs attached/twin, street-name match, minimum distance to any grouped pin, RCN usable-area match, and any prior Antigravity result.
- Queries GUGiK RCN in parallel within 500 m for notarised sales whose plot or usable area matches the listing.
- Renders `ortho_sheet.svg.png`: the **top 12 candidates (4×3 grid)** in ONE image (cyan = parcel, yellow dashed = EGiB building, red = address numbers). Writes `summary.json`, `matches.json`, and `candidates_grid.svg.png`. When `is_offplan` is detected, prints ready-to-run `search_web` queries for the developer project.

If the output shows **PRIOR RESULT** (an earlier Antigravity comment), check that parcel first. If the photos agree, re-confirm and save. Don't search from scratch. Use `--blind` to deliberately ignore saved pins and prior results.

### 2 — Visual check (2–4 image reads)

Read `photos_contact_sheet.svg.png`, then `ortho_sheet.svg.png`. Match roof shape and ridge direction, dormers/skylights, PV panels, pools, terraces, garage wing side, driveway and corner position, and neighbouring roofs. Do this against the floor plans and exterior photos.

> EGiB footprints simplify curved bays and omit cantilevers, skylights, terraces and PV. Never drop a plausible candidate on vertex count alone. Aerial photos show 2–3 m roof-tilt parallax. Never pick between **mirror-image twins** (equal scores, e.g. `Syta 179M/179R/179S/179W`) from roof alignment alone. Cross-check garage/entrance handedness, rear-step side, skylight slope side, front projection offset, and sightlines to neighbouring roofs.

If you need a closer or wider view, use one command, not inline code:
`ortho --parcel-id A --parcel-id B --half-span-m 40 --size 800 --out <dir>/ortho` (writes a combined `ortho_sheet`), or `ortho --lat <lat> --lon <lon> --half-span-m 80 --out <dir>/ortho` for an area overlay.

### 3 — Dossier for the chosen parcel

```bash
python3 "<skill-dir>/scripts/find_plot.py" parcel-info --parcel-id "<ID_DZIALKI>" --rcn --listing-url "<LISTING_URL>"
```

Prints area, gmina/obręb, buildings (`share_on_parcel`, `attached`), touching neighbour parcels (useful for multi-parcel / strip plots), the address, the WGS84 point and RCN sales for this parcel/building/address. The address comes from the EMUiA point inside the parcel, else the nearest point ≤ 40 m, else GUGiK UUG reverse geocoding (nationwide, with postcode). The WGS84 point is the main residential building centroid, or a parcel inner point if there is no building.

### 4 — Save to DreamHome (high / very-high confidence only)

```bash
python3 "<skill-dir>/scripts/find_plot.py" update-dreamhome \
  --listing-url "<DREAMHOME_LISTING_URL>" --parcel-id "<ID_DZIALKI>" \
  --confidence high --summary "<1-line evidence>"
```

`--lat/--lon/--address/--building-id` are **auto-resolved** from the parcel (same logic as `parcel-info`). Override them only if the dossier is wrong. `--conversation-id` is auto-detected from the `/brain/<id>/` working directory or `ANTIGRAVITY_CONVERSATION_ID`. Pass it explicitly if detection fails. The command:
- Refuses anything below `high`.
- Reads the live page. If an existing exact pin is **≥ 50 m** away, it keeps that pin's link in the comment (`from Antigravity, comment: old exact link …`).
- POSTs `/location` **without** `location=`, so the structured lat/lon/address/note are stored (`use_exact=1`), and POSTs a trace comment with the parcel/building IDs, Geoportal and Google links, `conversation://<id>`, and cumulative conversation token usage (`Tokens: cached input … | uncached input … | output …`, auto-read from the conversation's `transcript.jsonl`, or overridable via `--transcript` / `--cached-input-tokens` / `--uncached-input-tokens` / `--output-tokens`).
- Supports `--dry-run`. Success means `HTTP 303` with `msg=…`. A `flash_error=` in the redirect is a failure.
- Always posts to the **same host** given in the listing URL (LAN prod vs local dev may hold different DB snapshots).

## Escalation ladder (when `auto` misses)

Go in this order. Each step is one command with compact table output:

| Situation | Command |
| --- | --- |
| Match not in first 12 tiles (ranks 13–36 already in `matches.json`) | `ortho --from-matches <dir>/matches.json --offset 12 --top 12 --out <dir>/ortho_p2` (one image read for ranks 13–24; `--offset 24` for 25–36) |
| Area probably mistyped / rounded | `auto <URL> --out <dir> --tol 40` (or `--area <alt>`, e.g. the land-register figure) |
| Border house / wrong district pin | `auto <URL> --out <dir> --radius-m 4000`, or `--district <name>`, or `--lat/--lon <better pin from a grouped offer>` |
| Street known from text, number unknown | `street --name Syta [--area 273 --tol 10] --pin-lat .. --pin-lon .. --as-matches --out <dir>` then `ortho --from-matches <dir>/matches.json --out <dir>/ortho` |
| Need everything around a point | `around --lat .. --lon .. --radius-m 150 [--min-area/--max-area/--floors/--street] --ortho --out <dir>` (numbered overlay = table rows) |
| No plot area (rentals, flats-in-house) or EGiB area unusable | `buildings --lat .. --lon .. --radius-m 1500 --footprint 80:140 --floors 2 --type semi-detached --out <dir>` → one `buildings_sheet` image with numbered tiles |
| Sales history / leads | `rcn --lat .. --lon .. --radius-m 500 --plot-area 273 --usable 196` |
| Composite plots ("456 m² + 400 m²") | `parcel-info` lists touching neighbours with areas. Check the sum and flag lease (`dzierżawa`) caveats |
| Off-plan developer estate (renders, "stan deweloperski", future handover) | Plots are usually not subdivided yet. Run the `suggested_web_queries` printed by `auto` immediately (developer site + `dane.gov.pl` price register) to find the project name, unit roster & coordinates, then `around` at the site to confirm the parent parcel and `rcn` for the bulk land purchase |

## Known errors & gotchas (already handled by the scripts)

- **GUGiK HighResolution blank white tiles** (parts of Ursynów/Wilanów) → automatic fallback to StandardResolution.
- **HTTP 400 on Warsaw BGiK WFS with `count=`:** `wms2.um.warszawa.pl` throws `HTTP 400 NoApplicableCode` when `count` is combined with ECQL `area(GEOMETRY)` and large result sets → `warsaw_wfs_query` automatically retries without `count`.
- **HTTP 559 `MgConnectionFailedException` / timeouts** from GUGiK → `http_get_bytes` retries with backoff. Network errors in sweeps are logged as `warn:` and skipped.
- **Axis order:** Warsaw CQL `BBOX(...)` needs the 6th `'EPSG:2178'` argument. GUGiK EGiB WFS 2.0 and RCN WFS 1.1 boxes take **(Northing, Easting)** in EPSG:2180. WMS 1.1.1 takes (E, N).
- **Precision:** projected coordinates (~7.5e6 m) lose precision in naive shoelace centroids. Use `polygon_centroid` / `inner_point` (local origin).
- **Warsaw `wfs:punkty_adresowe`** uses geometry `SHAPE`, street `NAZWA_ULICY` (`"ulica Syta"`) and number `NUMER_PORZADKOWY`.
- **rsvg-convert in the BACKEND has no WebP loader** → contact sheets embed JPEG/PNG only and list skipped files. On macOS without rsvg, the qlmanage fallback crops to a square, so install `librsvg` for local runs.
- **DreamHome `location` field** overrides lat/lon if non-empty → `update-dreamhome` never sends it.

## Final report format

1. **Address & IDs:** full address + postcode + district/sub-district; `ID_DZIALKI`; `ID_BUDYNKU` (`RODZAJ`, storeys, footprint m²); official parcel area vs listed area.
2. **Coordinates & links:** WGS84 point, Google Maps link, Geoportal `identifyParcel` link.
3. **Evidence:** matched features (bullets), links to `ortho_sheet.svg.png` / contact sheet, and any RCN transaction.
4. **DreamHome status:** pin + comment posted? Old conflicting pin preserved?
5. **Confidence & caveats:** level, runner-up parcel IDs (twins!), off-plan / multi-parcel caveats. Don't guess.
