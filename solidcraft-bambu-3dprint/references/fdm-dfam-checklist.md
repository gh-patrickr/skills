# FDM Design-for-Additive-Manufacturing (DfAM) Do's & Don'ts Checklist

Quantified baseline for a **0.4 mm nozzle, 0.20 mm layer height** on Bambu Lab FDM printers (A1 mini, A1, P1S, X1C, H2D/H2C). Every number below is an engineering starting point — **a 20-minute physical fit coupon printed on the target printer + filament overrides every table value**.

---

## 1. Edges: Chamfer Over Fillet (High-Priority Rule)

| DO | DON'T | Causal Physics & Numbers |
|---|---|---|
| **Chamfer all bed-contact and downward-overhanging edges at 45°** (`0.4–0.8 mm` on build-plate edges; `1–3 mm` under ledges). | **Never fillet a bed-contact edge or downward-facing overhang/lip.** | A fillet starts tangential to the bed (`0°` horizontal overhang) and changes overhang angle on every layer, causing drooping, curled perimeters, or forced supports. A 45° chamfer maintains a constant self-supporting overhang, eases plate removal, and hides elephant's foot. |
| **Use a "chamfillet"** (45° chamfer for the first `0.8–1.5 mm` blending smoothly into a fillet above) when an ergonomic rounded underside is required. | Don't use a single large radius tangent to `Z = 0`. | Keeps the steepest bottom section at a printable 45° while preserving rounded hand-feel higher up. |
| **Fillet vertical Z-edges and loaded internal corners** (`R ≥ 0.5–1.0 mm`; `R ≥ 1.0 mm` for brittle PLA or CF-filled filaments; `R ≈ 0.5 × t` at snap-clip roots). | Never leave sharp internal 90° corners at load-bearing transitions (bracket roots, screw bosses, cantilever clips). | Vertical fillets print purely in-plane (0° overhang penalty) and dramatically cut stress concentration (`K_t`). |
| **Skip the bed chamfer ONLY when it would eat a 1-extrusion-wide lip/groove land** (e.g., thin tongue-and-groove lid rims); document reliance on Bambu Studio's elephant-foot compensation (`0.15 mm`). | Don't blindly apply a 1 mm bottom chamfer that destroys a 0.8 mm sealing lip. | Thin features need full first-layer contact width to adhere. |

---

## 2. Overhangs, Bridges & Support-Free Design

| DO | DON'T | Causal Physics & Numbers |
|---|---|---|
| **Treat supports as a design defect.** Keep unsupported overhangs `≤ 45°` from vertical (`≤ 40°` for PETG-CF / PAHT-CF / ABS). | Never place supports on mating, sealing, sliding, or print-in-place clearance faces. | Support interfaces scar surfaces by `0.15–0.30 mm`, ruin tight fits, and lock moving joints. |
| **Follow the support-elimination ladder in order:** (1) Reorient part → (2) 45° chamfers / teardrops / peaked roofs → (3) Split into flat-printable sub-parts joined with screws/dowels/dovetails → (4) Model thin breakaway supports only as a last resort. | Don't leave flat unsupported internal ceilings or one-sided cantilevers. | Internal supports inside cavities cannot be removed cleanly; a 45° gable roof prints cleanly with zero supports. |
| **Design short flat spans as true 2-sided bridges** (`≤ 10–15 mm` conservative, up to `20 mm` PLA with strong part cooling) anchored on walls at both ends. | Don't mistake a 1-sided cantilever shelf for a bridge. | A filament strand needs tension anchored at both ends to span cleanly. |

---

## 3. Holes, Counterbores & Fasteners

| DO | DON'T | Causal Physics & Numbers |
|---|---|---|
| **Use 45° teardrop or flat-bridged-top profiles for horizontal holes `Ø > 4–5 mm`.** | Don't model horizontal screw/shaft bores as nominal circles when exact diameter matters. | Circular roofs flatten into 90° overhangs at the crown and sag `0.2–0.5 mm`. |
| **Add diametral compensation (`+0.15 to +0.30 mm`) to vertical functional holes** (or ream precision bearing/pivot bores after printing). | Don't assume a CAD `Ø 3.0 mm` hole prints at `3.0 mm`. | Extruded plastic pulls inward around concave curves; M3 clearance hole = `3.4 mm`, M4 = `4.5 mm`, M5 = `5.5 mm`. |
| **Bridge downward counterbores & nut pockets with a 1-layer (`0.20 mm`) sacrificial membrane** (punch out with screw/drill) or **2-step crossed bridges** (bridge X, then Y, then circle). | Don't model a small through-hole opening directly into the ceiling of a larger bottom counterbore. | Slicers cannot print an unsupported ring floating in mid-air inside a wider counterbore. |
| **Use heat-set brass inserts for repeated assembly:** check the vendor datasheet, size blind depth `+1.0 mm` deeper than insert length, keep radial boss wall `≥ 2.0–2.5 mm` (M3 typical: bore `~4.0–4.4 mm`, boss `OD ≥ 9.5 mm`, gusseted to wall). | Never use a steel cutting tap-drill diameter (`minor Ø`) for a plain machine bolt self-tapping into plastic. | Forming a full 60° thread in PLA displaces too much plastic and splits the boss. Plain bolts need a pilot near pitch-Ø (test via pilot ladder); dedicated plastic thread-forming screws use `~0.8 × major Ø`; captive hex nut pockets use `+0.2 mm` per side. |
| **Reserve printed plastic threads for coarse closures (`≥ M8`, pitch `≥ 1.5 mm`, 45°/trapezoidal flank profile, `−0.15 to −0.25 mm` flank clearance per side, vertical Z axis).** | Don't print M3/M4 threads in FDM for structural clamping. | Fine printed threads strip on the first cycle and depend heavily on layer height. |

---

## 4. Walls, Orientation, Strength & Anti-Warp Geometry

| DO | DON'T | Causal Physics & Numbers |
|---|---|---|
| **Size walls in multiples of extrusion width (`0.42–0.45 mm` on 0.4 mm nozzle):** `0.8 mm` minimum non-structural, `1.2–1.6 mm` enclosure/light, `2.0–2.4 mm` structural; floors/roofs `≥ 0.8–1.2 mm` (`4–6` layers at `0.20 mm`). | Never model features `< 0.45 mm` wide (Arachne silently drops them) or solid blocks thicker than `~4 mm` without hollowing + ribbing. | Strength comes from **perimeters (3–5 wall loops)** and ribs, not solid infill mass; thick slabs warp and waste filament. |
| **Orient primary tension, bending, and clip roots in the XY plane.** | Never pull Z-layer lines apart in tension/peel (vertical pins `< Ø 3 mm`, upright cantilever hooks, Z-loaded screw lugs). | Inter-layer Z strength is ~40–75% of XY (and ~35–45% in CF-filled), while Z elongation drops 3–4× causing sudden brittle fracture. |
| **Print pins/dowels horizontally with flat sides** (D-profile, double-flat, hex 30°, or octagon 45°) instead of upright round pins. | Don't print a gear with an integral coaxial vertical shaft attached. | Horizontal flat-sided pins align continuous extruded strands along bending/shear loads with zero supports. |
| **Fight warp in CAD before reaching for a slicer brim:** skeletonize large flat bases (`> 140 mm` span) with perimeter rails + cross-ribs + open windows, round plan corners (`R ≥ 5–8 mm`), and model snap-off `Ø 12 × 0.20 mm` mouse-ears at sharp tips. | Don't ship a large contiguous solid flat slab (`contiguity > 0.60` over `> 140 mm`) in PETG/ABS/ASA/PA. | Thermal shrinkage stress scales super-linearly with contiguous bed-contact span and lifts corners right off magnetic plates. |
| **Keep debossed/embossed text readable:** top-face deboss `≥ 0.4–0.6 mm` deep, stroke width `≥ 0.8 mm` (2 lines), height `≥ 4–5 mm`; side-wall emboss `≤ 0.6 mm` proud (avoids overhang). | Don't put raised detail on the bed-contact face (`Z = 0`) — it floats the entire part on stilts! | Flush-engrave bottom text (`0.2–0.4 mm` deep) or use face-down multi-color inlay instead. |

---

## 5. Tolerances, Snap-Fits & Print-in-Place (PIP)

### Starting Clearances (Per Side, 0.4 mm Nozzle, 0.20 mm Layer)
Always drive fits from **one named SolidCraft parameter** so a single tweak retunes the whole assembly:

| Fit Class | Clearance per Side (mm) | Notes |
|---|---:|---|
| Press / interference fit | `-0.05 to +0.05` | Never exceed `0.10 mm` radial interference in PLA (cracks); add relief slots on press bores. |
| Snug / tight removable / latch face | `0.10 – 0.15` | Good for friction caps and clip retention faces. |
| Sliding / drawer / lid tongue-and-groove | `0.20 – 0.30` | Fix the tongue nominal; open only the groove by clearance. |
| Print-in-place (PIP) joint / hinge | `0.30 – 0.40` | Add `+0.10 mm` under overhanging roofs; Z clearance `≥ 1 layer + 0.10 mm` (`≥ 0.30 mm`). |
| Large-nozzle (`0.6 / 0.8 mm`) adjustment | `+0.05 to +0.10` | Wider lines have larger corner swell and seam bulge. |

### Snap-Fits, Living Hinges & PIP Mechanisms
- **Cantilever snap-fit beam:** keep length-to-thickness ratio $L/t \ge 8\text{–}10$ (PLA) or $5\text{–}8$ (PETG/ABS/ASA); taper tip thickness to `0.5 × root`; root fillet `R ≈ 0.5 × t`; lead-in angle `25–35°`; retention angle `35–45°` (removable) or `90°` (permanent).
- **Check bending strain** (and confirm in `fea_load_check.py --displacement`):
  $$\varepsilon = \frac{1.5 \, t \, y}{L^2}$$
  Keep $\varepsilon \le 1.5\%$ (PLA), $\le 3.0\%$ (PETG/ABS/ASA), and **halve the allowable strain if bending across Z layers** or for >50 repeated cycles. **Never use PLA or CF-filled filaments for living hinges or cyclic snap clips.**
- **Living hinge:** `0.4–0.8 mm` thick, strands aligned across the bend in XY, unfilled PETG / PP / PA / TPU only.
- **Print-in-place hinge:** use a **double-cone (`≤ 45°`)** or diamond-profile pin/bore, bearing length `≥ 1.5 × D`, chamfer bottom edges `0.4–0.6 mm` to prevent elephant's foot welding, disable supports in the gap, and include a geometric travel stop.
