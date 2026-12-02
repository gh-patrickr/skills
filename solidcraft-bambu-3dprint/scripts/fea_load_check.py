#!/usr/bin/env python3
"""Open-source 3D Linear-Elastic Load & Bending FEA for SolidCraft STEP/SC models.

Uses battle-tested open-source finite element tools — NEVER invented heuristics:
  - Gmsh (OpenCASCADE kernel) to import exact B-rep `.step` geometry and generate
    3D quadratic tetrahedral meshes (`ElementTetP2`, avoiding linear-tet shear locking).
  - scikit-fem (SciPy sparse direct solver) to assemble and solve 3D continuum
    linear elasticity with real boundary conditions (fixed face/region + force,
    pressure, or prescribed displacement for snap-fits/clips).
  - FDM Anisotropy & Shell Knockdown Evaluator: computes BOTH full 3D Von Mises
    stress (vs. XY filament yield strength) AND Z-axis inter-layer normal peel
    tensile stress max(sigma_zz, 0) (vs. Z inter-layer yield strength), plus peak
    principal strain (%) and exact [x, y, z] hotspot coordinates.

All material presets are anchored to Bambu Lab published Technical Data Sheets (TDS)
with an explicit configurable printed-shell stiffness/strength knockdown factor.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import gmsh
import numpy as np
from skfem import Basis, BilinearForm, ElementTetP1, ElementTetP2, ElementVector, MeshTet, enforce, solve
from skfem.helpers import ddot, eye, sym_grad, trace

# Bambu Lab TDS reference properties (solid molded/100%-infill XY & Z baselines; MPa & %)
# Users can override with --e-mpa, --nu, --sy-xy, --sy-z, --knockdown.
MATERIALS: dict[str, dict[str, Any]] = {
    "pla": {
        "name": "Bambu PLA Basic",
        "E_mpa": 2580.0,
        "nu": 0.35,
        "sy_xy_mpa": 35.0,
        "sy_z_mpa": 22.0,
        "allowable_strain_pct": 1.5,  # Brittle in FDM; creep under sustained load
        "note": "Stiff but brittle; creeps under sustained load. Avoid for cyclic snap-fits.",
    },
    "petg": {
        "name": "Bambu PETG HF",
        "E_mpa": 2050.0,
        "nu": 0.37,
        "sy_xy_mpa": 34.0,
        "sy_z_mpa": 20.0,
        "allowable_strain_pct": 3.0,
        "note": "Ductile default for functional brackets and removable snap-fits.",
    },
    "abs": {
        "name": "Bambu ABS",
        "E_mpa": 1880.0,
        "nu": 0.35,
        "sy_xy_mpa": 33.0,
        "sy_z_mpa": 16.0,
        "allowable_strain_pct": 3.0,
        "note": "Heat resistant (Tg ~100 C); higher warp and lower Z-layer adhesion than PETG.",
    },
    "asa": {
        "name": "Bambu ASA",
        "E_mpa": 1950.0,
        "nu": 0.35,
        "sy_xy_mpa": 36.0,
        "sy_z_mpa": 17.0,
        "allowable_strain_pct": 2.8,
        "note": "UV & outdoor weather resistant; enclosed printer required.",
    },
    "petg-cf": {
        "name": "Bambu PETG-CF",
        "E_mpa": 3350.0,
        "nu": 0.34,
        "sy_xy_mpa": 42.0,
        "sy_z_mpa": 15.0,
        "allowable_strain_pct": 1.0,
        "note": "High XY stiffness, low Z elongation (~35-45% Z strength); never use for flexures/clips.",
    },
    "paht-cf": {
        "name": "Bambu PAHT-CF (dry)",
        "E_mpa": 4200.0,
        "nu": 0.35,
        "sy_xy_mpa": 65.0,
        "sy_z_mpa": 25.0,
        "allowable_strain_pct": 1.5,
        "note": "High heat/stiffness; strongly anisotropic; moisture reduces modulus ~30-40%.",
    },
    "tpu-68d": {
        "name": "Bambu TPU for AMS (Shore 68D)",
        "E_mpa": 420.0,
        "nu": 0.42,
        "sy_xy_mpa": 26.0,
        "sy_z_mpa": 18.0,
        "allowable_strain_pct": 12.0,
        "note": "Semi-rigid tough elastomer; large deflections (>5% strain) need nonlinear verification.",
    },
    "tpu-95a": {
        "name": "Bambu TPU 95A HF",
        "E_mpa": 55.0,
        "nu": 0.45,
        "sy_xy_mpa": 14.0,
        "sy_z_mpa": 11.0,
        "allowable_strain_pct": 25.0,
        "note": "Flexible elastomer; linear FEA is valid only for small deflections (<5% strain).",
    },
}


def export_solidcraft_to_step(sc_path: Path, step_out: Path) -> None:
    cli = shutil.which("solidcraft-cli")
    if not cli:
        for cand in [
            "/usr/local/bin/solidcraft-cli",
            "/Applications/SolidCraft.app/Contents/MacOS/solidcraft-cli",
        ]:
            if Path(cand).is_file():
                cli = cand
                break
    if not cli:
        raise FileNotFoundError("solidcraft-cli not found on PATH; export STEP manually or install SolidCraft.")
    cmd = [cli, "run", "--in", str(sc_path), "--out", str(step_out), "--quiet"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not step_out.is_file():
        raise RuntimeError(f"solidcraft-cli STEP export failed (rc={proc.returncode}): {proc.stderr.strip()}")


def parse_selector(expr: str) -> Any:
    """Parse safe coordinate predicate(s) like 'x<=0.5', 'z>=39.5 and y<=5', or 'x>=79,z>=2'.

    Supported syntax: comma or 'and' separated clauses of `<axis><op><number>`
    where axis in {x, y, z} and op in {<=, >=, <, >, ==}.
    """
    raw_clauses = []
    for part in expr.replace(" and ", ",").replace("&&", ",").split(","):
        p = part.strip()
        if p:
            raw_clauses.append(p)
    if not raw_clauses:
        raise ValueError(f"Empty region selector: {expr!r}")

    parsed: list[tuple[int, str, float]] = []
    axis_map = {"x": 0, "y": 1, "z": 2}
    for cl in raw_clauses:
        matched = False
        for op in ("<=", ">=", "==", "<", ">"):
            if op in cl:
                lhs, rhs = cl.split(op, 1)
                ax = lhs.strip().lower()
                if ax not in axis_map:
                    raise ValueError(f"Invalid axis '{ax}' in selector clause '{cl}'")
                parsed.append((axis_map[ax], op, float(rhs.strip())))
                matched = True
                break
        if not matched:
            raise ValueError(f"Invalid selector clause '{cl}'. Use e.g. 'x<=0.5' or 'x>=79,z<=6'.")

    def predicate(coords: np.ndarray) -> np.ndarray:
        # coords shape: (3, N)
        mask = np.ones(coords.shape[1], dtype=bool)
        for ax_idx, op, val in parsed:
            c = coords[ax_idx]
            if op == "<=":
                mask &= c <= val
            elif op == ">=":
                mask &= c >= val
            elif op == "<":
                mask &= c < val
            elif op == ">":
                mask &= c > val
            elif op == "==":
                mask &= np.abs(c - val) <= 1e-4
        return mask

    return predicate


def list_step_bodies(step_path: Path) -> list[dict[str, Any]]:
    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    try:
        gmsh.model.add("inspect")
        gmsh.model.occ.importShapes(str(step_path))
        gmsh.model.occ.synchronize()
        vols = gmsh.model.getEntities(dim=3)
        out = []
        for idx, (dim, tag) in enumerate(vols):
            bb = gmsh.model.getBoundingBox(dim, tag)
            mass = gmsh.model.occ.getMass(dim, tag)
            out.append(
                {
                    "body_index": idx,
                    "volume_mm3": round(float(mass), 2),
                    "bbox_min_mm": [round(bb[0], 3), round(bb[1], 3), round(bb[2], 3)],
                    "bbox_max_mm": [round(bb[3], 3), round(bb[4], 3), round(bb[5], 3)],
                }
            )
        return out
    finally:
        gmsh.finalize()


def mesh_step_with_gmsh(
    step_path: Path,
    mesh_size_mm: float | None,
    order: int,
    body_index: int = -1,
    export_inp: Path | None = None,
) -> tuple[MeshTet, dict[str, Any]]:
    """Import STEP via Gmsh OpenCASCADE kernel and produce a 3D tetrahedral MeshTet."""
    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    try:
        gmsh.model.add("part")
        gmsh.model.occ.importShapes(str(step_path))
        gmsh.model.occ.synchronize()

        vols = gmsh.model.getEntities(dim=3)
        total_vols = len(vols)
        if total_vols == 0:
            raise ValueError(f"No 3D solid volumes found in STEP file: {step_path}")
        if body_index < 0:
            masses = [gmsh.model.occ.getMass(dim, tag) for dim, tag in vols]
            body_index = int(np.argmax(masses))
        if body_index >= total_vols:
            raise ValueError(f"body_index={body_index} out of range (STEP has {total_vols} volume(s))")

        # Keep only the selected volume if multi-body STEP
        if total_vols > 1:
            to_remove = [v for i, v in enumerate(vols) if i != body_index]
            gmsh.model.occ.remove(to_remove, recursive=True)
            gmsh.model.occ.synchronize()
            vols = gmsh.model.getEntities(dim=3)

        xmin, ymin, zmin, xmax, ymax, zmax = gmsh.model.getBoundingBox(3, vols[0][1])
        diag = math.sqrt((xmax - xmin) ** 2 + (ymax - ymin) ** 2 + (zmax - zmin) ** 2)
        h = mesh_size_mm if mesh_size_mm is not None else max(1.0, min(6.0, diag / 28.0))

        gmsh.option.setNumber("Mesh.CharacteristicLengthMin", h * 0.5)
        gmsh.option.setNumber("Mesh.CharacteristicLengthMax", h)
        gmsh.option.setNumber("Mesh.Algorithm3D", 1)  # Delaunay
        gmsh.option.setNumber("Mesh.ElementOrder", 1)  # Generate linear tet topology; skfem lifts to P2 cleanly
        gmsh.model.mesh.generate(3)

        # Extract linear tet nodes & elements directly from Gmsh memory (no temp file needed)
        node_tags, node_coords, _ = gmsh.model.mesh.getNodes()
        coords = np.asarray(node_coords, dtype=float).reshape(-1, 3)
        tag_to_idx = {int(t): idx for idx, t in enumerate(node_tags)}

        elem_types, _, elem_node_tags = gmsh.model.mesh.getElements(dim=3)
        tet_conn = None
        for et, en in zip(elem_types, elem_node_tags):
            if et == 4:  # 4-node tetrahedron
                raw = np.asarray(en, dtype=int).reshape(-1, 4)
                tet_conn = np.vectorize(tag_to_idx.get)(raw)
                break
        if tet_conn is None or len(tet_conn) == 0:
            raise RuntimeError("Gmsh produced zero tetrahedral elements.")

        if export_inp is not None:
            if order == 2:
                gmsh.model.mesh.setOrder(2)
            export_inp.parent.mkdir(parents=True, exist_ok=True)
            gmsh.write(str(export_inp))

        # Keep only referenced vertices (removes orphan CAD control points)
        used_nodes, inv = np.unique(tet_conn, return_inverse=True)
        p = coords[used_nodes].T.copy()  # (3, N)
        t = inv.reshape(-1, 4).T.copy()  # (4, M)
        mesh = MeshTet(p, t)

        info = {
            "volumes_in_step": total_vols,
            "selected_body_index": body_index,
            "bbox_min_mm": [round(xmin, 3), round(ymin, 3), round(zmin, 3)],
            "bbox_max_mm": [round(xmax, 3), round(ymax, 3), round(zmax, 3)],
            "mesh_size_target_mm": round(h, 3),
            "element_order": order,
            "tet_elements": int(mesh.nelements),
            "linear_vertices": int(mesh.nvertices),
        }
        return mesh, info
    finally:
        gmsh.finalize()


def solve_linear_elasticity(
    mesh: MeshTet,
    E_eff_mpa: float,
    nu: float,
    fixed_selector: str,
    load_selector: str,
    force_n: tuple[float, float, float] | None,
    disp_mm: tuple[float, float, float] | None,
    order: int = 2,
) -> dict[str, Any]:
    """Assemble and solve 3D linear elasticity in mm / N / MPa units using scikit-fem."""
    elem = ElementVector(ElementTetP2() if order == 2 else ElementTetP1())
    basis = Basis(mesh, elem)

    lam = E_eff_mpa * nu / ((1.0 + nu) * (1.0 - 2.0 * nu))
    mu = E_eff_mpa / (2.0 * (1.0 + nu))

    @BilinearForm
    def stiffness(u, v, _w):
        eps_u = sym_grad(u)
        eps_v = sym_grad(v)
        sigma_u = 2.0 * mu * eps_u + lam * eye(trace(eps_u), 3)
        return ddot(sigma_u, eps_v)

    K = stiffness.assemble(basis)

    # Identify fixed DOFs (Dirichlet u = 0)
    fixed_pred = parse_selector(fixed_selector)
    fixed_dofs = basis.get_dofs(fixed_pred).flatten()
    if len(fixed_dofs) == 0:
        raise ValueError(f"Fixed selector '{fixed_selector}' matched 0 DOFs! Check part bounding box.")

    # Identify loaded DOFs
    load_pred = parse_selector(load_selector)
    load_dof_obj = basis.get_dofs(load_pred)
    load_nodal = load_dof_obj.nodal  # dict: 'u^1', 'u^2', 'u^3'
    n_load_nodes = len(load_nodal["u^1"])
    if n_load_nodes == 0:
        raise ValueError(f"Load selector '{load_selector}' matched 0 nodes! Check part bounding box.")

    f_vec = np.zeros(basis.N, dtype=float)
    x_bc = np.zeros(basis.N, dtype=float)
    dirichlet_dofs = fixed_dofs

    if force_n is not None:
        # Distribute total force evenly over loaded boundary nodes (total sum = exact force_n in N)
        # Note: for fine uniform meshes on planar/curved faces, nodal sum == exact resultant force.
        fx, fy, fz = force_n
        f_vec[load_nodal["u^1"]] += fx / n_load_nodes
        f_vec[load_nodal["u^2"]] += fy / n_load_nodes
        f_vec[load_nodal["u^3"]] += fz / n_load_nodes
    elif disp_mm is not None:
        # Prescribed displacement on load region (ideal for snap-fit clip deflection checks!)
        dx, dy, dz = disp_mm
        add_dofs = []
        for comp_name, val in zip(("u^1", "u^2", "u^3"), (dx, dy, dz)):
            if not math.isnan(val):
                d = load_nodal[comp_name]
                x_bc[d] = val
                add_dofs.append(d)
        if not add_dofs:
            raise ValueError("Prescribed displacement has all NaN components.")
        dirichlet_dofs = np.unique(np.concatenate([fixed_dofs] + add_dofs))
    else:
        raise ValueError("Provide either --force Fx,Fy,Fz or --displacement Dx,Dy,Dz.")

    K_e, f_e = enforce(K, f_vec, D=dirichlet_dofs, x=x_bc)
    u = solve(K_e, f_e)

    # Reaction force on loaded region (useful when displacement-driven, e.g., clip snap force!)
    reaction_all = K @ u
    reaction_load = [
        round(float(reaction_all[load_nodal["u^1"]].sum()), 3),
        round(float(reaction_all[load_nodal["u^2"]].sum()), 3),
        round(float(reaction_all[load_nodal["u^3"]].sum()), 3),
    ]

    # Displacements at mesh vertices
    u_x = u[basis.nodal_dofs[0]]
    u_y = u[basis.nodal_dofs[1]]
    u_z = u[basis.nodal_dofs[2]]
    u_mag = np.sqrt(u_x**2 + u_y**2 + u_z**2)
    max_disp_idx = int(np.argmax(u_mag))
    max_disp_mm = float(u_mag[max_disp_idx])
    max_disp_xyz = [round(float(mesh.p[k, max_disp_idx]), 2) for k in range(3)]

    # Evaluate element-centroid stress & strain tensors (averages quadrature points per tet
    # to avoid artificial corner-node singularities while preserving bending accuracy!)
    uh = basis.interpolate(u)
    eps = sym_grad(uh)  # shape (3, 3, nelems, nqp)
    tr_eps = trace(eps)  # (nelems, nqp)
    sigma = 2.0 * mu * eps + lam * eye(tr_eps, 3)  # (3, 3, nelems, nqp)

    # Average per element over quadrature points
    s_el = sigma.mean(axis=-1)  # (3, 3, nelems)
    e_el = eps.mean(axis=-1)  # (3, 3, nelems)

    sxx, syy, szz = s_el[0, 0], s_el[1, 1], s_el[2, 2]
    sxy, syz, szx = s_el[0, 1], s_el[1, 2], s_el[2, 0]
    vm = np.sqrt(
        0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
        + 3.0 * (sxy**2 + syz**2 + szx**2)
    )
    # Z inter-layer tensile peel stress (only positive tension peels layers apart)
    z_peel = np.maximum(szz, 0.0)

    # Max principal strain (%) per element via eigenvalues of symmetric 3x3 strain tensor
    e_mats = np.transpose(e_el, (2, 0, 1))  # (nelems, 3, 3)
    eigvals = np.linalg.eigvalsh(e_mats)
    max_abs_strain_pct = np.max(np.abs(eigvals), axis=1) * 100.0

    # Element centroids
    el_centroids = mesh.p[:, mesh.t].mean(axis=1)  # (3, nelems)

    vm_idx = int(np.argmax(vm))
    zp_idx = int(np.argmax(z_peel))
    st_idx = int(np.argmax(max_abs_strain_pct))

    return {
        "dofs": int(basis.N),
        "fixed_dofs": int(len(fixed_dofs)),
        "loaded_nodes": int(n_load_nodes),
        "max_displacement_mm": round(max_disp_mm, 4),
        "max_displacement_xyz_mm": max_disp_xyz,
        "max_disp_components_mm": [
            round(float(u_x[max_disp_idx]), 4),
            round(float(u_y[max_disp_idx]), 4),
            round(float(u_z[max_disp_idx]), 4),
        ],
        "reaction_force_on_load_region_n": reaction_load,
        "peak_von_mises_mpa": round(float(vm[vm_idx]), 3),
        "p99_von_mises_mpa": round(float(np.percentile(vm, 99)), 3),
        "peak_von_mises_xyz_mm": [round(float(el_centroids[k, vm_idx]), 2) for k in range(3)],
        "peak_z_peel_mpa": round(float(z_peel[zp_idx]), 3),
        "peak_z_peel_xyz_mm": [round(float(el_centroids[k, zp_idx]), 2) for k in range(3)],
        "peak_principal_strain_pct": round(float(max_abs_strain_pct[st_idx]), 3),
        "peak_strain_xyz_mm": [round(float(el_centroids[k, st_idx]), 2) for k in range(3)],
        "_el_centroids": el_centroids,
        "_vm": vm,
        "_z_peel": z_peel,
    }


def save_stress_plot(res: dict[str, Any], out_png: Path, title: str) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    c = res["_el_centroids"]
    vm = res["_vm"]
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.8), dpi=150)

    order = np.argsort(vm)
    sc1 = axes[0].scatter(c[0, order], c[2, order], c=vm[order], s=4, cmap="inferno")
    axes[0].set_aspect("equal", "box")
    axes[0].set_xlabel("X (mm)")
    axes[0].set_ylabel("Z (mm)")
    axes[0].set_title("XZ Von Mises Stress (MPa)")
    plt.colorbar(sc1, ax=axes[0], label="MPa")

    sc2 = axes[1].scatter(c[0, order], c[1, order], c=vm[order], s=4, cmap="inferno")
    axes[1].set_aspect("equal", "box")
    axes[1].set_xlabel("X (mm)")
    axes[1].set_ylabel("Y (mm)")
    axes[1].set_title("XY Von Mises Stress (MPa)")
    plt.colorbar(sc2, ax=axes[1], label="MPa")

    fig.suptitle(title, fontsize=11)
    plt.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_png)
    plt.close(fig)


def main() -> int:
    ap = argparse.ArgumentParser(description="Gmsh + scikit-fem 3D FEA load/bending check for SolidCraft models.")
    ap.add_argument("input", type=Path, help="Input .step or .sc file")
    ap.add_argument("--list-bodies", action="store_true", help="List volumes and bounding boxes in STEP/.sc and exit")
    ap.add_argument("--fixed", default=None, help="Fixed support selector, e.g. 'x<=0.5' or 'z<=0.5'")
    ap.add_argument("--load-region", default=None, help="Loaded region selector, e.g. 'x>=79.5' or 'z>=39.5'")
    ap.add_argument("--force", default=None, help="Total load vector Fx,Fy,Fz in Newtons (e.g. '0,0,-20')")
    ap.add_argument("--displacement", default=None, help="Prescribed displacement Dx,Dy,Dz in mm (use 'nan' for free axes)")
    ap.add_argument("--material", default="petg", choices=sorted(MATERIALS.keys()), help="Bambu TDS material preset")
    ap.add_argument("--e-mpa", type=float, default=None, help="Override Young's modulus E (MPa)")
    ap.add_argument("--nu", type=float, default=None, help="Override Poisson's ratio")
    ap.add_argument("--sy-xy", type=float, default=None, help="Override XY yield strength (MPa)")
    ap.add_argument("--sy-z", type=float, default=None, help="Override Z inter-layer yield strength (MPa)")
    ap.add_argument(
        "--knockdown",
        type=float,
        default=0.70,
        help="FDM printed shell/infill knockdown factor applied to E and yield (default 0.70 for 4 walls/25%% infill; use 1.0 for analytical solid validation)",
    )
    ap.add_argument("--mesh-size", type=float, default=None, help="Target tetrahedral element size in mm (auto if omitted)")
    ap.add_argument("--order", type=int, choices=[1, 2], default=2, help="Tet element order (2=quadratic P2 default, 1=linear P1)")
    ap.add_argument("--body", type=int, default=-1, help="0-based volume index if STEP has multiple bodies (-1 = largest volume)")
    ap.add_argument("--min-sf", type=float, default=2.0, help="Target minimum safety factor (default 2.0)")
    ap.add_argument("--plot", type=Path, default=None, help="Save XZ/XY Von Mises stress hotspot PNG")
    ap.add_argument("--export-inp", type=Path, default=None, help="Optional CalculiX .inp mesh export from Gmsh")
    ap.add_argument("--json-out", type=Path, default=None, help="Write JSON report to path")
    args = ap.parse_args()

    in_path = args.input.resolve()
    if not in_path.is_file():
        print(f"error: file not found: {in_path}", file=sys.stderr)
        return 2

    force_n = tuple(float(v) for v in args.force.split(",")) if args.force else None
    disp_mm = tuple(float(v) for v in args.displacement.split(",")) if args.displacement else None
    if force_n is not None and len(force_n) != 3:
        raise ValueError("--force must have 3 comma-separated floats (Fx,Fy,Fz in N)")
    if disp_mm is not None and len(disp_mm) != 3:
        raise ValueError("--displacement must have 3 comma-separated floats (Dx,Dy,Dz in mm)")

    mat = dict(MATERIALS[args.material])
    E_raw = args.e_mpa if args.e_mpa is not None else mat["E_mpa"]
    nu = args.nu if args.nu is not None else mat["nu"]
    sy_xy_raw = args.sy_xy if args.sy_xy is not None else mat["sy_xy_mpa"]
    sy_z_raw = args.sy_z if args.sy_z is not None else mat["sy_z_mpa"]
    kd = args.knockdown

    E_eff = E_raw * kd
    sy_xy_eff = sy_xy_raw * kd
    sy_z_eff = sy_z_raw * kd

    tmp_ctx = None
    step_path = in_path
    if in_path.suffix.lower() == ".sc":
        tmp_ctx = tempfile.TemporaryDirectory(prefix="sc_fea_")
        step_path = Path(tmp_ctx.name) / f"{in_path.stem}.step"
        export_solidcraft_to_step(in_path, step_path)

    try:
        if args.list_bodies:
            print(json.dumps({"input": str(in_path), "bodies": list_step_bodies(step_path)}, indent=2))
            return 0
        if not args.fixed or not args.load_region:
            ap.error("--fixed and --load-region are required unless --list-bodies is set")
        mesh, mesh_info = mesh_step_with_gmsh(
            step_path, mesh_size_mm=args.mesh_size, order=args.order, body_index=args.body, export_inp=args.export_inp
        )
        try:
            res = solve_linear_elasticity(
                mesh,
                E_eff_mpa=E_eff,
                nu=nu,
                fixed_selector=args.fixed,
                load_selector=args.load_region,
                force_n=force_n,  # type: ignore[arg-type]
                disp_mm=disp_mm,  # type: ignore[arg-type]
                order=args.order,
            )
        except ValueError as exc:
            raise ValueError(
                f"{exc} (selected body {mesh_info['selected_body_index']} bbox: "
                f"{mesh_info['bbox_min_mm']} -> {mesh_info['bbox_max_mm']}; use --list-bodies to inspect all volumes)"
            ) from exc
        if args.plot:
            save_stress_plot(res, args.plot, f"{in_path.name} — {mat['name']} (kd={kd})")
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    # Safety factors (guard against zero stress)
    vm_peak = res["peak_von_mises_mpa"]
    zp_peak = res["peak_z_peel_mpa"]
    sf_xy = round(sy_xy_eff / vm_peak, 2) if vm_peak > 1e-6 else 999.0
    sf_z = round(sy_z_eff / zp_peak, 2) if zp_peak > 1e-6 else 999.0
    sf_min = min(sf_xy, sf_z)
    strain_ok = res["peak_principal_strain_pct"] <= mat["allowable_strain_pct"]

    warnings: list[str] = []
    if sf_xy < args.min_sf:
        warnings.append(
            f"low_xy_safety_factor: SF_xy={sf_xy} < {args.min_sf} (peak VM={vm_peak} MPa vs eff yield {sy_xy_eff:.1f} MPa at {res['peak_von_mises_xyz_mm']})"
        )
    if sf_z < args.min_sf:
        warnings.append(
            f"low_z_peel_safety_factor: SF_z={sf_z} < {args.min_sf} (peak Z peel={zp_peak} MPa vs eff Z yield {sy_z_eff:.1f} MPa at {res['peak_z_peel_xyz_mm']} — reorient part or add ribs!)"
        )
    if not strain_ok:
        warnings.append(
            f"strain_exceeds_allowable: peak={res['peak_principal_strain_pct']}% > {mat['allowable_strain_pct']}% for {mat['name']}"
        )
    if res["peak_principal_strain_pct"] > 5.0:
        warnings.append("large_strain_caveat: >5% strain exceeds small-strain linear elasticity validity; verify with nonlinear solver (CalculiX) or physical coupon.")

    # Strip internal numpy arrays before JSON output
    clean_res = {k: v for k, v in res.items() if not k.startswith("_")}
    report = {
        "input": str(in_path),
        "solver": "Gmsh OpenCASCADE + scikit-fem 3D continuum linear elasticity",
        "mesh": mesh_info,
        "material": {
            "preset": args.material,
            "name": mat["name"],
            "E_nominal_mpa": E_raw,
            "E_effective_mpa": round(E_eff, 1),
            "nu": nu,
            "sy_xy_effective_mpa": round(sy_xy_eff, 2),
            "sy_z_effective_mpa": round(sy_z_eff, 2),
            "allowable_strain_pct": mat["allowable_strain_pct"],
            "fdm_knockdown_factor": kd,
            "note": mat["note"],
        },
        "load_case": {
            "fixed_selector": args.fixed,
            "load_selector": args.load_region,
            "force_n": list(force_n) if force_n else None,
            "displacement_mm": list(disp_mm) if disp_mm else None,
        },
        "results": clean_res,
        "assessment": {
            "sf_xy_von_mises": sf_xy,
            "sf_z_interlayer_peel": sf_z,
            "sf_governing": sf_min,
            "strain_within_allowable": strain_ok,
            "target_min_sf": args.min_sf,
            "status": "PASS" if (sf_min >= args.min_sf and strain_ok) else "WARN",
            "warnings": warnings,
        },
        "assumptions": [
            "Linear elastic small-strain isotropic continuum with uniform FDM knockdown factor.",
            "Inter-layer failure screened separately via tensile sigma_zz vs. Bambu TDS Z-strength.",
            "Re-entrant sharp corners produce mesh-dependent peak stresses; compare p99_von_mises_mpa vs peak_von_mises_mpa and refine --mesh-size to check convergence.",
            "FEA does not replace a physical load test on the actual printed part.",
        ],
    }

    text = json.dumps(report, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["assessment"]["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
