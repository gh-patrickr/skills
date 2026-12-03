---
name: solidcraft-bambu-3dprint
description: Use when designing, reviewing, load-checking, slicing, or preparing any 3D-printable part with SolidCraft (MCP or solidcraft-cli) and Bambu Studio CLI / Bambu Lab printers — enforces quantified FDM DfAM checklists (chamfer-over-fillet, overhangs, walls, clearances, Z-anisotropy, warping), automated mesh/overhang/wall audits, open-source Gmsh + scikit-fem 3D bending/load FEA, Bambu Studio CLI slicing & G-code verification, and safe printer handoff.
---

# SolidCraft + Bambu Studio 3D-Printing Pipeline

End-to-end engineering skill for turning requirements into **physically printable, load-checked, slice-verified** Bambu Lab parts authored parametrically in **SolidCraft**.

> **Toolchain boundaries (do not duplicate upstream docs):**
> - **SolidCraft command syntax & kernel traps** → load the bundled upstream skills (`solidcraft-modeling`, `solidcraft-checking`, `solidcraft-editing`, `solidcraft-mechanisms`, `solidcraft-sheetmetal`).
> - **Interactive offline 3D HTML viewer** → use the sibling `solidcraft-model-viewer` skill (`sc_view.py`).
> - **This skill owns everything between CAD intent and plastic on the build plate:** FDM DfAM checklists, quantitative mesh/overhang/wall/warp audits, open-source 3D continuum FEA, Bambu Studio CLI slicing & G-code verification, and safe printer handoff.

## Progressive-Disclosure Reference Map

Load only what the current step requires:

| When the task involves… | Read |
|---|---|
| Any FDM geometry, edges, holes, fits, snaps, bosses, hinges, or warping | [`references/fdm-dfam-checklist.md`](references/fdm-dfam-checklist.md) |
| Bambu printer beds, material tradeoffs (PLA/PETG/ABS/ASA/TPU/CF), Bambu Studio CLI flags, or LAN printer control | [`references/bambu-materials-and-cli.md`](references/bambu-materials-and-cli.md) |
| Load-bearing brackets, clips, mounts, bending deflection, or Z-layer peel stress checks | [`references/fea-load-guidelines.md`](references/fea-load-guidelines.md) |

## Bundled Scripts & Domain Environment

Set `S` to this skill's directory (e.g. `~/.gemini/config/skills/solidcraft-bambu-3dprint` or `~/.dsh/skills/solidcraft-bambu-3dprint`).

- **One-time domain venv (Gmsh, scikit-fem, trimesh, manifold3d, shapely, scipy, matplotlib):**
  ```bash
  bash "$S/scripts/setup_venv.sh"          # creates ~/.venvs/solidcraft-3dp (Python 3.12 via uv)
  PY="$HOME/.venvs/solidcraft-3dp/bin/python"
  ```
  Never borrow an unrelated project's venv and never install into system Python.
- **`scripts/dfam_audit.py`** (`$PY`): quantitative topology, floating-island, bed-fit, overhang-angle & bottom-fillet-suspect, ray-cast wall thickness, warp-contiguity, and multi-body clearance/interference audit (accepts `.sc`, `.stl`, `.3mf`).
- **`scripts/fea_load_check.py`** (`$PY`): real 3D quadratic-tet continuum FEA (`Gmsh` OpenCASCADE STEP mesher + `scikit-fem`) reporting deflection, Von Mises stress, **Z-axis inter-layer peel stress**, peak strain, and `[x, y, z]` hotspots (accepts `.sc` or `.step`).
- **`scripts/bambu_pipeline.py`** (stdlib `python3`, zero third-party deps): locates Bambu Studio CLI, slices headlessly (`--slice 0 --export-3mf`), audits `.3mf` presets & G-code (print time, grams, layers, temps, accidental `; TYPE:Support` gate), and emits safe human-in-the-loop handoff commands.

---

## Mandatory 6-Gate Workflow

Never skip a gate and never declare a part "printable" from a compile or single isometric render alone.

### Gate 1 — Brief, Printer, Material & Orientation (Before Modeling)
1. **Lock real dimensions first.** Mating hardware (PCBs, bearings, bolts, rails, connectors, existing parts) must come from a datasheet, caliper measurement, or user number — never from memory. Tag any fallback as an explicit `ASSUMPTION` in code/notes.
2. **Choose printer, nozzle & material** from [`references/bambu-materials-and-cli.md`](references/bambu-materials-and-cli.md) (default when unstated: Bambu Lab A1 mini `180×180×180 mm` or user's named Bambu printer, `0.4 mm` nozzle, `0.20 mm` layers, PLA for rigid prototypes / PETG for functional brackets & clips).
3. **Choose print orientation and load path before sketching.** Model in print pose with the flat bed face on `Z = 0`. Align tension, bending, and snap-fit deflection in **XY** — never load Z-layer boundaries in peel/tension if reorientation or splitting can avoid it.

### Gate 2 — Parametric SolidCraft Build (DfAM-First)
Apply [`references/fdm-dfam-checklist.md`](references/fdm-dfam-checklist.md) while building via SolidCraft MCP (`batch`, `measure`, `body_topology`, `check_parameters`):
- **Chamfer bottom & downward-overhanging edges at 45° (`0.4–0.8 mm` on bed edges); NEVER put fillets on bed-contact or overhanging undersides** (a fillet starts near 0° horizontal and changes overhang angle every layer). Use a *chamfillet* (45° chamfer blending into a fillet) when a rounded look is needed.
- **Supports are a design defect.** Keep unsupported overhangs `≤ 47°` from vertical (`≤ 40°` for CF-filled), use teardrop/flat-top profiles for horizontal holes `> 4–5 mm`, and close downward counterbores with a `0.2 mm` sacrificial membrane or 2-step crossed bridge. Short bridges (`≤ 10 mm` span) and vertical ISO threads are flagged as advisory notes to review rather than hard blockers.
- **Walls in extrusion-width multiples** (`≥ 1.2 mm` structural on 0.4 mm nozzle); hollow and rib anything thicker than ~`4 mm`; skeletonize large flat bases (`> 140 mm` span) to kill warp.
- **Named clearance parameter** driving every mating fit (never zero gap; suggest a 20-minute fit coupon for critical fits).
- **Verify per stage in SolidCraft:** compare `measure` (volume, bbox, COM) against your hand calculation after each batch, check hole/boss locations with `body_topology`, and run `check_parameters` across extreme parameter values.

### Gate 3 — Multi-Angle + Section Visual Inspection
Export `.sc`, `.step`, `.stl`, `.glb` and render multi-angle + bottom + cross-section views using `solidcraft-cli snapshot` (or MCP `screenshot`), then **actually inspect every PNG** with `read_file`:
```bash
for v in iso front right top bottom; do
  solidcraft-cli snapshot part.sc --view "$v" --out "renders/${v}.png"
done
solidcraft-cli snapshot part.sc --view iso --section "z=10" --out renders/section_z.png
```
Look specifically for: non-piercing bores, floating bodies, inverted cuts, colliding assemblies, and unchamfered bed edges.

### Gate 4 — Quantitative DfAM Mesh Audit (`dfam_audit.py`)
Run on the `.sc` (auto-exports `.3mf` preserving per-body names) or exported `.stl`/`.3mf`:
```bash
"$PY" "$S/dfam_audit.py" part.sc --bed a1mini --max-overhang 47 --min-wall 1.2 \
  --assembly --plot renders/dfam_overhangs.png --json-out renders/dfam_report.json
```
- **Hard fail (`errors > 0`):** non-manifold edges, inverted volume, floating islands, bed-volume overflow, or unintended assembly interference. Fix in SolidCraft before moving on.
- **Actionable warnings (`warnings > 0`):** genuine unsupported overhangs `> 47°`, low-Z `bottom_fillet_suspect`, thin structural walls (`< 1.2 mm`), and `warp_contiguity_risk`.
- **Advisory notes (`advisory_notes`):** multi-body sibling-supported overhangs (flush multicolor inlays & modeled `0.08–0.40 mm`-gap break-off support pucks), printable short bridges (`≤ 10 mm` minor span), and vertical helical ISO thread flanks — reported transparently for active engineering review without creating noisy false failures.

### Gate 5 — Open-Source 3D Load / Bending FEA (`fea_load_check.py`)
**Required whenever the part carries a mechanical load, flexes (clip/snap-fit/hook), clamps hardware, or has a cantilevered bracket/arm.** Skip only for unloaded decorative/static organizer trays.
1. Inspect volumes and exact bounding boxes in the SolidCraft `.step`/`.sc` first:
   ```bash
   "$PY" "$S/fea_load_check.py" part.sc --list-bodies
   ```
2. Run 3D quadratic-tet continuum FEA with realistic support/load regions and FDM knockdown (default `0.70` for 4 walls / ~25% infill):
   ```bash
   "$PY" "$S/fea_load_check.py" part.sc --body -1 \
     --fixed "z<=0.5" --load-region "z>=42.0" --force "0,-25,0" \
     --material petg --knockdown 0.70 --min-sf 2.0 \
     --plot renders/fea_stress.png --json-out renders/fea_report.json
   ```
3. **Check BOTH safety factors and strain:**
   - `sf_xy_von_mises ≥ 2.0` (in-plane filament yield)
   - `sf_z_interlayer_peel ≥ 2.0` (Z-axis inter-layer delamination — if this governs, **reorient the part** or add ribs/gussets/internal fillets at `peak_z_peel_xyz_mm`!)
   - `strain_within_allowable == true` (critical for snap-fits & clips; for deflection-driven clips use `--displacement "dx,dy,dz"` and inspect reaction force + peak strain).
4. See [`references/fea-load-guidelines.md`](references/fea-load-guidelines.md) for mesh-convergence checks, singularity interpretation (`p99` vs `peak`), and when nonlinear CalculiX / physical testing is mandatory.

### Gate 6 — Bambu Studio CLI Slicing, G-Code Gate & Safe Printer Handoff
1. **Package a native Bambu `.3mf`** (if the workspace provides a project packer like `scripts/sc_bambu_3mf.py`, run it first so machine/process/filament presets and `different_settings_to_system` overrides are embedded cleanly).
2. **Slice headlessly with Bambu Studio CLI and audit the G-code** (when Bambu Studio is installed — check via `detect`):
   ```bash
   python3 "$S/bambu_pipeline.py" detect
   python3 "$S/bambu_pipeline.py" slice part.3mf -o part.gcode.3mf --forbid-supports
   ```
   If slicing from raw `.stl`, supply full (not partial) JSON profiles: `--settings "machine.json;process.json" --filaments "filament.json"`.
   If Bambu Studio is not installed on the current host, run `python3 "$S/bambu_pipeline.py" inspect part.3mf` to verify container presets and state plainly that the part is **packaged, not slice-verified** until sliced in Bambu Studio.
3. **Deliver interactive viewer & safe handoff:**
   - Pack an interactive HTML preview with `solidcraft-model-viewer` (`sc_view.py part.glb -o part.html`).
   - Emit safe human-in-the-loop handoff (`python3 "$S/bambu_pipeline.py" handoff part.3mf`).
   - **Printer control safety rule:** Never auto-start a physical print, heat a nozzle/bed, or cancel a job without explicit user confirmation and a verified clear build plate. Never store printer access codes or serials in tracked files.

---

## Pre-Delivery Epistemic Checklist

Report these statuses explicitly — never inflate one into the next:

- [ ] **Geometry Verified:** SolidCraft `measure` + `body_topology` + multi-angle & section PNGs inspected by eye.
- [ ] **DfAM Audited:** `dfam_audit.py` has `0` errors; bottom chamfers (no bed fillets), unsupported overhangs `≤ 47°`, walls `≥ 1.2 mm`, clearances parameterized, warp risk addressed, and any `advisory_notes` (short bridges, threads, break-off supports) reviewed.
- [ ] **Load Checked (if structural/flexing):** `fea_load_check.py` reports `SF_xy`, `SF_z` (inter-layer peel), deflection, and peak strain with explicit assumptions & knockdown factor.
- [ ] **Slice Verified vs. Packaged Only:** State clearly whether Bambu Studio CLI actually sliced the `.gcode.3mf` (with exact print time, grams, layers, and `0` unexpected supports) or whether only an unsliced `.3mf` project was packaged.
- [ ] **Physically Validated (User):** Mark critical fits/loads as *pending fit coupon / physical test* until printed on the target Bambu machine.
