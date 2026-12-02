# Bambu Lab Printers, Materials, Bambu Studio CLI & Safe Printer Control

## 1. Bambu Lab Build Volumes & Constraints

| Printer | Usable Bed `X × Y × Z` (mm) | Enclosure / Chamber | Key Constraints |
|---|---:|---|---|
| **A1 mini** | `180 × 180 × 180` | Open frame | Best for PLA, PETG, TPU (`TPU for AMS` 68D or external spool 95A). Avoid ABS/ASA/PA warp-heavy parts. Bed-slinger: orient tall narrow parts along the Y-axis motion direction to reduce wobble. |
| **A1** | `256 × 256 × 256` | Open frame | Same open-frame material limits as A1 mini; larger bed enables bigger flat parts (watch warp contiguity `> 140 mm`). |
| **P1P** | `256 × 256 × 256` | Open CoreXY | CoreXY stability; keep an exclusion zone in the front-left cutter corner (`~18 × 28 mm`) if AMS is enabled. |
| **P1S / X1C / X1E** | `256 × 256 × 256` | Enclosed CoreXY | Handles ABS, ASA, PC, PAHT-CF (hardened nozzle required for CF/GF). Keep `~18 × 28 mm` front-left cutter keepout on multi-material prints; avoid placing thin warp-prone edges directly in front of the left auxiliary fan. |
| **H2D / H2C** | `325 × 320 × 325` | Heated chamber / Dual nozzle | Check dual-nozzle single-extruder reach zones before packing wide single-material plates; heated chamber reduces ABS/ASA/PA warping dramatically. |

---

## 2. Bambu Lab Material Selection & TDS Baselines

*(Matches presets in `scripts/fea_load_check.py`. Always consult the specific filament's Technical Data Sheet for critical parts.)*

| Material | `E` (MPa) | `Sy XY` / `Sy Z` (MPa) | Max Safe Strain | Heat (HDT/Tg) | Use When… | Avoid When… |
|---|---:|---:|---:|---:|---|---|
| **PLA Basic** | `2580` | `35 / 22` | `1.5%` | `~55–60 °C` | Prototypes, jigs, stiff unloaded parts, cleanest overhangs & tolerances | Car interiors, hot electronics (`>50 °C`), sustained clamp loads (creeps!), cyclic snap-fits, outdoor UV |
| **PETG HF** | `2050` | `34 / 20` | `3.0%` | `~70–75 °C` | **Default functional plastic:** brackets, enclosures, removable snap-fits, mild outdoor | Hot cabins (`>70 °C`), cyanoacrylate (CA glue bonds poorly to PETG) |
| **ABS / ASA** | `1880–1950` | `33–36 / 16–17` | `2.8–3.0%` | `~95–100 °C` | Automotive, heat near motors/regulators, outdoor UV (**ASA**), acetone smoothing | Open-frame printers (A1/A1 mini/P1P), large solid un-skeletonized bases |
| **PETG-CF** | `3350` | `42 / 15` | `1.0%` | `~74 °C` | Stiff matte structural frames & enclosures loaded in XY | Clips, snap-fits, living hinges, Z-peel loads (brittle in Z!), brass nozzles (needs hardened steel) |
| **PAHT-CF** | `4200` (dry) | `65 / 25` | `1.5%` | `~170–190 °C` | High-temp / high-stiffness structural brackets | Un-dried filament (hygroscopic; moisture drops stiffness 30–40%), open-frame printers |
| **TPU 68D (AMS)** | `420` | `26 / 18` | `12%` | `~65 °C` | Semi-rigid tough springs, bike clips, impact bumpers, AMS-compatible flexible parts | High-precision rigid mounts; requires slow speed & 4–6 wall loops for spring tuning |
| **TPU 95A HF** | `55` | `14 / 11` | `25%` | `~60 °C` | Gaskets, soft grips, vibration dampers (external spool only, never AMS!) | Structural brackets, narrow cantilevered hooks |

---

## 3. Bambu Studio CLI Reference (`scripts/bambu_pipeline.py`)

### Binary Paths & Installation
- **macOS:** `/Applications/BambuStudio.app/Contents/MacOS/BambuStudio` (`brew install --cask bambu-studio`)
- **Linux:** `bambu-studio` (AppImage / Flatpak from `bambulab/BambuStudio/releases`)
- **Windows:** `C:\Program Files\Bambu Studio\bambu-studio.exe`
- **Override:** set `BAMBU_STUDIO_CLI=/path/to/BambuStudio`.

### Verified CLI Flags
| Flag | Purpose & Gotchas |
|---|---|
| `--slice 0` (or `--slice 1`) | Slice all plates (`0`) or a specific 1-based plate index (`1`, `2`, …). |
| `--export-3mf out.gcode.3mf` | Export the sliced project containing toolpaths (`Metadata/plate_*.gcode`) and `slice_info.config`. |
| `--export-slicedata dir/` | Dump intermediate G-code and slicing metadata to a directory. |
| `--load-settings "machine.json;process.json"` | Load **full, flattened** machine + process JSONs (partial inheritance fragments fail or silently fall back to defaults!). |
| `--load-filaments "fil1.json;fil2.json"` | Load full filament preset JSON(s) matching slot order. |
| `--arrange 0\|1` / `--orient` | Disable (`0`) when your SolidCraft `.3mf` already sets exact print pose & plate layout! |
| `--outputdir dir/` | Directory for logs and auxiliary exports. |
| `--debug 2` | Log verbosity (`0` fatal … `5` trace). |

### Two Clean Packaging & Slicing Modes
1. **Native Bambu `.3mf` project first (recommended):** Build a Bambu Production-Extension `.3mf` with embedded `Metadata/project_settings.config`, `Metadata/model_settings.config`, and `different_settings_to_system` (for example via a workspace packer like `scripts/sc_bambu_3mf.py`), then slice it with:
   ```bash
   python3 "$S/bambu_pipeline.py" slice part.3mf -o part.gcode.3mf --forbid-supports
   ```
2. **Direct STL + explicit JSON configs:**
   ```bash
   python3 "$S/bambu_pipeline.py" slice part.stl \
     --settings "machine_full.json;process_full.json" \
     --filaments "filament_full.json" \
     --arrange 0 -o part.gcode.3mf --forbid-supports
   ```

### Mandatory G-Code Audit Checks
Every sliced `.gcode.3mf` inspected by `bambu_pipeline.py` should be checked for:
- `is_sliced_3mf == true` (actual `.gcode` present, not merely an unsliced project container)
- `support_toolpath_sections == 0` when the part was designed support-free
- Verified `wall_loops`, `layer_height_mm`, `nozzle_temperature_c`, `bed_temperature_c`, `filament_weight_g`, `estimated_time`, and `ams_filament_changes`
- `max_z_mm` matches CAD height (catches silent scaling or wrong orientation!)

---

## 4. Safe Printer Control & Handoff Protocol

### Preferred Path — Human-in-the-Loop Handoff (Zero Credentials)
```bash
python3 "$S/bambu_pipeline.py" handoff part.3mf --open   # macOS: opens Bambu Studio for visual layer preview
```
Or hand off the generated `bambu-connect://import-file?path=...` URI. The user visually checks layer 1, seams, and overhangs before pressing Print.

### Optional Path — LAN-Only Direct Printer Control (FTPS 990 + MQTTS 8883)
If the user explicitly enables LAN-Only Mode and uses a battle-tested open-source Bambu LAN CLI (such as `bambu-cli` or `bambulabs_api`):
1. **Read-only by default:** Status, AMS tray mapping, temps, and chamber camera snapshots may run freely.
2. **Secrets hygiene:** Printer IP, serial number, and 8-char LAN access code MUST come from environment variables (`BAMBU_IP`, `BAMBU_SERIAL`, `BAMBU_ACCESS_CODE`) or an untracked local file with `chmod 600` — **never** inside `SKILL.md`, repo scripts, git commits, or command logs.
3. **Hard physical safety gates before starting any print:**
   - Never start a print without explicit user confirmation on the exact file, plate, filament mapping, and estimated time/weight.
   - Verify the build plate is physically clear (live camera snapshot or explicit user confirmation) before uploading/starting.
   - Never issue raw G-code (`M104`/`M140`/`G28`), `stop`, or `pause` commands autonomously without user confirmation.
