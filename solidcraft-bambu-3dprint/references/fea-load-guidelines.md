# Open-Source 3D Load & Bending FEA Guidelines (`Gmsh` + `scikit-fem`)

`scripts/fea_load_check.py` connects **SolidCraft `.sc` / `.step` exports** directly to **Gmsh** (OpenCASCADE 3D tetrahedral meshing) and **scikit-fem** (3D quadratic-tet `ElementTetP2` continuum linear elasticity). It replaces hand-waved beam guesses with real 3D solid mechanics while remaining transparent about FDM modeling limits.

---

## 1. When to Run FEA (and When to Skip It)

- **Run FEA** on:
  - Mounting brackets, shelves, wall hooks, lamp/camera/monitor arms (bending + Z-peel check)
  - Snap-fit clips, C-springs, latches, compliant arms (displacement-driven peak strain + reaction-force check)
  - Clamps, cable strain-reliefs, screw flanges, load-bearing enclosures
- **Skip FEA** on purely cosmetic parts, static desktop trays, or unloaded covers.

---

## 2. Setting Up Clean Boundary Conditions

1. **Always inspect volumes and exact bounding boxes first:**
   ```bash
   "$PY" "$S/fea_load_check.py" part.sc --list-bodies
   ```
   Never guess `--fixed` or `--load-region` coordinates from memory.
2. **Choose realistic support (`--fixed`) and load (`--load-region`) surfaces:**
   - **Bolted base plate / wall mount:** fix the mounting face (`"z<=0.5"`) or the bolt-hole washer region (`"z<=0.5 and x>=-25 and x<=25"`). Fixing the entire bottom face is slightly stiffer than bolt pads; if bolts only sit at corners, narrow the fixed selector to the bolt zones!
   - **Bending / hanging load:** apply total force in Newtons (`1 kgf ≈ 9.81 N`; include dynamic shock factor `1.5–2×` for hand-operated parts). Example: a `2.5 kg` shelf load → `--force "0,0,-25"` or `-50` N with shock.
   - **Snap-fit / trouser clip / spring deflection:** use `--displacement` instead of `--force`! Example: opening a C-spring clip by `4.0 mm` along `+X` while fixing the spine (`x<=-40`):
     ```bash
     "$PY" "$S/fea_load_check.py" clip.step \
       --fixed "x<=-40.0" --load-region "x>=38.0,y<=-20.0" \
       --displacement "4.0,nan,nan" --material tpu-68d --knockdown 0.85
     ```
     Use `nan` for unconstrained axes so the loaded tip is free to slide/rotate naturally without artificial constraint stress! The script reports both **peak strain (%)** and the **reaction force (N)** needed to open the clip.

---

## 3. FDM Anisotropy & Knockdown Factors (Read Carefully)

A real FDM print is **not** a 100%-dense isotropic injection-molded solid. `fea_load_check.py` models this conservatively in two ways:

1. **Shell/Infill Knockdown Factor (`--knockdown`):**
   - `0.55 – 0.65`: Standard print (`2–3` walls, `15%` gyroid infill)
   - `0.70` *(default)*: Functional print (`4` walls, `25%` infill)
   - `0.85`: High-strength / thin-wall solid-perimeter print (`6+` walls or `100%` wall loops, e.g. clips & hooks)
   - `1.00`: Analytical solid verification only (matching textbook continuum formulas)
2. **Dual Failure Screening (`SF_xy` vs `SF_z`):**
   - **`sf_xy_von_mises`** compares full 3D Von Mises stress against `sy_xy_effective` (filament-plane yield).
   - **`sf_z_interlayer_peel`** compares tensile normal stress across layers $\max(\sigma_{zz}, 0)$ against `sy_z_effective` (inter-layer delamination).
   - **Rule of thumb:** If `sf_z < sf_xy` and `sf_z < 2.0`, do NOT just thicken the part — **rotate the print orientation 90°** so the bending tension runs in XY, or add gussets/ribs/internal fillets (`R ≥ 2 mm`) at `peak_z_peel_xyz_mm`!

---

## 4. Reading Results Like a Mechanical Engineer (Avoid FEA Traps)

1. **Sharp re-entrant corner singularities:** In linear elasticity, a mathematically sharp 90° internal corner has infinite theoretical stress, so `peak_von_mises_mpa` grows as `--mesh-size` gets smaller.
   - Always inspect **`p99_von_mises_mpa` vs `peak_von_mises_mpa`**.
   - If `peak > 1.8 × p99` right at a sharp internal corner, either add a real internal fillet (`R ≥ 1–2 mm`) in SolidCraft (which fixes both the print and the stress riser!) or refine `--mesh-size` by 0.6× and confirm whether deflection and `p99` have converged.
2. **Mesh convergence sanity check:** Run once at default `--mesh-size`, then once at `0.7 × mesh_size`. Deflection should change by `< 5%`. Always keep `--order 2` (quadratic tets) for bending — linear tets (`--order 1`) suffer shear locking and artificially under-predict deflection!
3. **Know when linear FEA stops applying:**
   - **Large strains (`> 5%`) or large rotations** (soft TPU 95A, deep living hinges, snap-through buckling) exceed small-strain linear elasticity. Use `--export-inp mesh.inp` to hand the Gmsh quadratic mesh to **CalculiX (`ccx`)** for `*STATIC, NLGEOM` nonlinear analysis, and always validate with a physical print.
   - **Creep & fatigue:** PLA creeps under constant static clamping loads even at `SF = 3`; switch to PETG, ABS/ASA, or PA for sustained clamping or springs.
   - **Contact assemblies:** Multi-part sliding/clamping contact is not modeled by single-body linear FEA — verify clearances in `dfam_audit.py --assembly` and test physically.
