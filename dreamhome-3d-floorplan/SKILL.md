---
name: dreamhome-3d-floorplan
description: >-
  Trigger on /dreamhome-3d-floorplan <DREAMHOME_LISTING_URL> or when building
  BIMCraft 3D models and readable dimensioned floor plans for a DreamHome
  property and uploading them back to DreamHome. Uses deterministic Python
  scripts for listing fetching, BIMCraft export, per-floor storey-band
  extraction, high-readability room-measurement SVG/PNG floorplan rendering,
  and multipart upload to keep token consumption minimal.
---

# DreamHome 3D Model & Dimensioned Floorplan Pipeline

Build an accurate, zero-clash **BIMCraft** multi-storey 3D model (`.glb` + `.bimc`) and **high-readability dimensioned floor plans** (`.svg` + room measurements) for a single DreamHome property, then upload all deliverables directly back to DreamHome so they appear immediately in the interactive **per-floor / whole-outside 3D viewer** and **floorplans gallery**.

> **Cost & Scope Rule:** Never run this skill in batch across all homes. Run it **only** for a single property explicitly requested by the user or triggered from DreamHome's per-property **Generate 3D Model & Floorplans (AGY)** button.

## Deterministic Scripts (Always Use These — Do Not Reinvent)

All scripts are **Python 3 stdlib-only** (zero pip dependencies) and live under `<skill-dir>/scripts/`:

1. **`fetch_listing_assets.py`** — Fetches DreamHome listing facts, extracts grouped metadata, downloads listing photos, and ranks likely floor-plan images so you inspect only the relevant plans + 1–2 exterior photos.
2. **`export_and_annotate.py`** — Runs `bimcraft-cli` once to export `whole_house.glb`, `model.ifc`, `sheets.pdf`, extracts exact storey Y-bands (`floors.json`) and room `W × L m` / `m²` measurements (`rooms.json`), renders crisp, high-readability dimensioned SVG (and PNG via `rsvg-convert`) floor plans for every storey, and runs BIMCraft's native clash & warning audit (`qa_report.json`).
3. **`upload_to_dreamhome.py`** — Uploads `whole_house.glb` (with `floors.json` and `rooms.json` metadata attached), all annotated floor plans, `sheets.pdf`, and `model.bimc` directly to DreamHome (`POST <BASE>/api/listing/<portal>/<id>/bim/upload` with `replace_same=1`).

---

## Token-Efficient 4-Step Procedure

Always work in a scratch directory under `/tmp/dreamhome_3d_<portal>_<id>` (or `~/dsh/bimcraft/<slug>` when authoring locally).

### Step 1 — Deterministic Listing Fetch & Floorplan Selection

```bash
python3 "<skill-dir>/scripts/fetch_listing_assets.py" \
  "<DREAMHOME_LISTING_URL>" \
  --out "/tmp/dreamhome_3d_<id>"
```

- Read `/tmp/dreamhome_3d_<id>/listing.json` (price, usable area `m²`, plot `m²`, rooms, description, and ranked `floorplan_candidates`).
- Open **only** the identified floor-plan image(s) (plus 1–2 exterior photos for roof/facade verification) with `read_file`. Do not burn tokens opening dozens of redundant interior photos.
- If the listing has **no floor plan image at all**, check whether room counts/dimensions in the description allow a clearly-labeled schematic model; if not, report honestly to the user rather than fabricating walls.

### Step 2 — Author & Build the BIMCraft Model

Write a clean, deterministic BIMCraft script (`build.bimscr` or `generate.py`) following `bimcraft-building-plans` rules:
- **Units:** millimetres (`1000 mm = 1 m`), `+X` East, `+Y` North, `+Z` elevation.
- **Clockwise exterior wall loops** so exterior cladding faces outward.
- **True storey elevations** (`level` commands for Basement / Ground / 1st / 2nd / Roof).
- **Every enclosed space gets a `room` element** with a clear name and number (e.g. `"Salon z kuchnią"`, `"Sypialnia 1"`, `"Łazienka"`).
- **Zero warnings / zero clashes**: align doors/windows on host walls (`flip_facing`/`flip_hand`), attach gable walls to pitched roofs, cut stair `shaft`s cleanly.

Build the `.bimc` project:

```bash
BIMCRAFT_NO_UPDATE_CHECK=1 bimcraft-cli run \
  --script "/tmp/dreamhome_3d_<id>/build.bimscr" \
  --save "/tmp/dreamhome_3d_<id>/model.bimc"
```

### Step 3 — Deterministic Export, Floor-Band Extraction & Readable Dimensioned Plans

```bash
python3 "<skill-dir>/scripts/export_and_annotate.py" \
  "/tmp/dreamhome_3d_<id>/model.bimc" \
  --out "/tmp/dreamhome_3d_<id>/export"
```

This single deterministic command produces:
- `export/whole_house.glb` — full exterior + multi-storey 3D glTF model.
- `export/floors.json` — exact per-storey `[y_min, y_max, cut_top]` elevation bands (metres) used by DreamHome's interactive Three.js viewer to isolate each floor cleanly or view the whole outside house.
- `export/rooms.json` — every room's floor, number, name, `width_m × length_m`, and `area_m2`.
- `export/floor_<idx>_<slug>.svg` (and `.png` if `rsvg-convert` is available) — ultra-readable vector floor plans with bold room names, `m²` pills, `W × L m` room dimensions, exterior overall dimensions, doors/windows, scale bar, and storey room schedule.
- `export/qa_report.json` — BIMCraft warnings, enclosed room counts, per-level area totals, and native 3D door-vs-wall/component clashes.

Inspect `export/qa_report.json` and glance at one rendered `export/floor_*.png` (if generated) to verify `warnings == []`, `clashes == 0`, and that room areas match the source plan within ~3%. Fix `build.bimscr` and re-run Step 3 if needed.

### Step 4 — Deterministic Upload Directly to DreamHome

```bash
python3 "<skill-dir>/scripts/upload_to_dreamhome.py" \
  "<DREAMHOME_LISTING_URL>" \
  --export-dir "/tmp/dreamhome_3d_<id>/export"
```

Uploads:
1. `whole_house.glb` (`kind=model_3d`, `floor_label="Whole House"`, with `floors_json` and `rooms_json` attached).
2. Every `floor_*.svg` dimensioned floor plan (`kind=floorplan`, sorted by storey elevation).
3. `model.bimc` (`kind=bim_source`, so the user can open/edit the project directly in BIMCraft desktop!).

---

## Final Report Format

Reply concisely with:
- Property URL & storeys modeled (with total `m²` vs listed `m²`).
- QA summary (`warnings`, `rooms_enclosed`, `native_clashes`).
- Uploaded DreamHome asset IDs / URLs (`whole_house.glb`, dimensioned floor plans, `model.bimc`).
