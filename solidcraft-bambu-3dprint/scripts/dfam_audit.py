#!/usr/bin/env python3
"""Quantitative FDM DfAM & printability auditor for SolidCraft exports.

Powered by battle-tested open-source geometry libraries (`trimesh`, `manifold3d`,
`shapely`, `scipy`, `numpy`). Accepts `.sc` (auto-exported via `solidcraft-cli`),
`.stl`, `.3mf`, or `.obj` and emits an evidence-only JSON report + optional
human-readable summary and overhang/contact diagnostic PNG.

Checks performed (never eyeballed, never guessed):
  1. Topology & Manifold: watertightness, non-manifold edge count, positive volume,
     body/component count, and disconnected floating-island detection (min_z > 0.6 mm).
  2. Bed Fit & Seating: exact X/Y/Z bounds vs. Bambu Lab build volume (0/90/diagonal
     fit), Z_min flush seating check (|min_z| <= 0.05 mm).
  3. Overhang Analysis: downward faces (n_z < 0) above bed (centroid_z >= 0.6 mm),
     exact incline from vertical = arccos(|n_z|), total overhang area > limit,
     clustered bounding boxes of overhang spots, and low-Z bottom-fillet detector
     (flags overhanging bands in 0.6 mm <= z <= 3.5 mm).
  4. Ray-Cast Wall Thickness: inward ray-casting from sampled outward surface faces
     reporting min, p05, and median wall thickness against nozzle multiples.
  5. Warp-Contiguity Risk: first-layer contact area ratio (contact_area / bbox_area)
     and max footprint span to flag large solid slabs prone to curling/warping.
  6. Multi-Body Clearance (optional `--assembly`): pairwise signed distance &
     interference check across separate components.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

_CORE_3MF_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_PROD_3MF_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

# Verified Bambu Lab usable build volumes (X, Y, Z in mm)
PRINTER_BEDS: dict[str, tuple[float, float, float]] = {
    "a1mini": (180.0, 180.0, 180.0),
    "a1": (256.0, 256.0, 256.0),
    "p1p": (256.0, 256.0, 256.0),
    "p1s": (256.0, 256.0, 256.0),
    "x1c": (256.0, 256.0, 256.0),
    "x1e": (256.0, 256.0, 256.0),
    "h2d": (325.0, 320.0, 325.0),
    "h2c": (325.0, 320.0, 325.0),
}


def parse_bed(spec: str) -> tuple[float, float, float]:
    key = spec.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if key in PRINTER_BEDS:
        return PRINTER_BEDS[key]
    parts = spec.lower().replace("×", "x").split("x")
    if len(parts) == 3:
        return tuple(float(p) for p in parts)  # type: ignore[return-value]
    raise ValueError(f"Unknown printer bed '{spec}'. Use one of {sorted(PRINTER_BEDS)} or WxDxH.")


def export_solidcraft_to_3mf(sc_path: Path, out_3mf: Path, quality: str = "fine") -> None:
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
        raise FileNotFoundError("solidcraft-cli not found on PATH; export STL/3MF manually or install SolidCraft.")
    cmd = [cli, "run", "--in", str(sc_path), "--out", str(out_3mf), "--quality", quality, "--quiet"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_3mf.is_file():
        raise RuntimeError(f"solidcraft-cli export failed (rc={proc.returncode}): {proc.stderr.strip()}")


def _parse_3mf_transform(raw: str | None) -> np.ndarray:
    """Parse 3MF 12-float affine matrix (row-vector layout) into a 4x4 homogeneous column-vector matrix."""
    mat = np.eye(4, dtype=float)
    if not raw:
        return mat
    vals = [float(x) for x in raw.split()]
    if len(vals) != 12:
        raise ValueError(f"Expected 12 floats in 3MF transform, got {len(vals)}")
    # 3MF stores row-vector convention: x' = x*m00 + y*m10 + z*m20 + tx
    mat[0, :4] = [vals[0], vals[3], vals[6], vals[9]]
    mat[1, :4] = [vals[1], vals[4], vals[7], vals[10]]
    mat[2, :4] = [vals[2], vals[5], vals[8], vals[11]]
    return mat


def _load_3mf_meshes(path: Path) -> list[tuple[str, trimesh.Trimesh]]:
    """Load vanilla or Bambu Studio Production-Extension split `.3mf` archives without optional deps."""
    ns = {"m": _CORE_3MF_NS, "p": _PROD_3MF_NS}
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "3D/3dmodel.model" not in names:
            raise ValueError(f"{path}: missing 3D/3dmodel.model")

        trees: dict[str, ET.Element] = {}

        def get_tree(model_path: str) -> ET.Element:
            norm = model_path.lstrip("/")
            if norm not in trees:
                trees[norm] = ET.fromstring(zf.read(norm))
            return trees[norm]

        # Read object & per-part names from Bambu Metadata/model_settings.config when present
        obj_names: dict[str, str] = {}
        part_names: dict[tuple[str, str], str] = {}
        if "Metadata/model_settings.config" in names:
            ms_root = ET.fromstring(zf.read("Metadata/model_settings.config"))
            for obj_el in ms_root.findall("./object"):
                oid = obj_el.attrib.get("id", "")
                for md in obj_el.findall("./metadata"):
                    if md.attrib.get("key") == "name" and md.attrib.get("value"):
                        obj_names[oid] = md.attrib["value"]
                for part_el in obj_el.findall("./part"):
                    pid = part_el.attrib.get("id", "")
                    for md in part_el.findall("./metadata"):
                        if md.attrib.get("key") == "name" and md.attrib.get("value"):
                            part_names[(oid, pid)] = md.attrib["value"]

        root = get_tree("3D/3dmodel.model")
        out: list[tuple[str, trimesh.Trimesh]] = []

        def collect(model_path: str, obj_id: str, tf: np.ndarray, parent_oid: str | None = None) -> None:
            tree = get_tree(model_path)
            obj_el = tree.find(f"./m:resources/m:object[@id='{obj_id}']", ns)
            if obj_el is None:
                raise ValueError(f"{path}: object id={obj_id} not found in {model_path}")

            name = (
                (part_names.get((parent_oid, obj_id)) if parent_oid else None)
                or obj_names.get(obj_id)
                or obj_el.attrib.get("name")
                or (obj_names.get(parent_oid) if parent_oid else None)
                or f"Object_{obj_id}"
            )
            mesh_el = obj_el.find("./m:mesh", ns)
            if mesh_el is not None:
                verts = np.array(
                    [
                        (float(v.attrib["x"]), float(v.attrib["y"]), float(v.attrib["z"]))
                        for v in mesh_el.findall("./m:vertices/m:vertex", ns)
                    ],
                    dtype=float,
                )
                tris = np.array(
                    [
                        (int(t.attrib["v1"]), int(t.attrib["v2"]), int(t.attrib["v3"]))
                        for t in mesh_el.findall("./m:triangles/m:triangle", ns)
                    ],
                    dtype=np.int64,
                )
                if len(verts) > 0 and len(tris) > 0:
                    m = trimesh.Trimesh(vertices=verts, faces=tris, process=False)
                    m.apply_transform(tf)
                    out.append((name, m))
                return

            comps_el = obj_el.find("./m:components", ns)
            if comps_el is not None:
                for comp in comps_el.findall("./m:component", ns):
                    sub_path = comp.attrib.get(f"{{{_PROD_3MF_NS}}}path") or model_path
                    sub_id = comp.attrib["objectid"]
                    sub_tf = tf @ _parse_3mf_transform(comp.attrib.get("transform"))
                    collect(sub_path, sub_id, sub_tf, parent_oid=parent_oid or obj_id)

        for item in root.findall("./m:build/m:item", ns):
            if item.attrib.get("printable", "1") == "0":
                continue
            item_tf = _parse_3mf_transform(item.attrib.get("transform"))
            collect("3D/3dmodel.model", item.attrib["objectid"], item_tf)

        if not out:
            raise ValueError(f"3MF '{path}' contains no triangle meshes.")
        return out


def load_meshes(path: Path) -> list[tuple[str, trimesh.Trimesh]]:
    if path.suffix.lower() == ".3mf":
        return _load_3mf_meshes(path)
    loaded = trimesh.load(str(path), process=False)
    if isinstance(loaded, trimesh.Trimesh):
        return [(path.stem, loaded)]
    if isinstance(loaded, trimesh.Scene):
        out: list[tuple[str, trimesh.Trimesh]] = []
        for node_name in loaded.graph.nodes_geometry:
            mat, geom_name = loaded.graph[node_name]
            geom = loaded.geometry[geom_name]
            if isinstance(geom, trimesh.Trimesh) and len(geom.faces) > 0:
                m = geom.copy()
                m.apply_transform(mat)
                out.append((str(node_name), m))
        if not out:
            raise ValueError(f"Scene '{path}' contains no triangle meshes.")
        return out
    raise ValueError(f"Unsupported mesh type loaded from '{path}': {type(loaded)}")


def check_bed_fit(dx: float, dy: float, dz: float, bed: tuple[float, float, float], margin: float = 2.0) -> dict[str, Any]:
    bx, by, bz = bed[0] - 2 * margin, bed[1] - 2 * margin, bed[2]
    fits_0 = dx <= bx and dy <= by and dz <= bz
    fits_90 = dy <= bx and dx <= by and dz <= bz
    # Check 45-deg diagonal bounding rectangle inside bx x by:
    # A rectangle (a x b) rotated by angle theta fits if a*cos + b*sin <= bx and a*sin + b*cos <= by
    fits_diag = False
    best_angle = 0.0
    if dz <= bz and not (fits_0 or fits_90):
        for deg in range(5, 86, 5):
            rad = math.radians(deg)
            w = dx * math.cos(rad) + dy * math.sin(rad)
            h = dx * math.sin(rad) + dy * math.cos(rad)
            if w <= bx and h <= by:
                fits_diag = True
                best_angle = float(deg)
                break
    return {
        "bed_mm": list(bed),
        "margin_per_side_mm": margin,
        "fits_0deg": bool(fits_0),
        "fits_90deg": bool(fits_90),
        "fits_rotated_xy": bool(fits_diag),
        "rotated_angle_deg": best_angle if fits_diag else None,
        "fits": bool(fits_0 or fits_90 or fits_diag),
    }


def _patch_geometry_metrics(mesh: trimesh.Trimesh, face_ids: list[int]) -> dict[str, float]:
    """Compute exact 2D XY minimum bridging span and annular thread-flank signature for a patch."""
    from shapely.geometry import MultiPoint

    verts = mesh.vertices[np.unique(mesh.faces[face_ids].ravel())]
    xy = verts[:, :2]
    z = verts[:, 2]
    z_span = float(z.max() - z.min()) if len(z) else 0.0

    min_span = 0.0
    max_span = 0.0
    if len(xy) >= 3:
        mrr = MultiPoint(xy).minimum_rotated_rectangle
        coords = list(mrr.exterior.coords) if hasattr(mrr, "exterior") else []
        if len(coords) >= 4:
            e1 = math.hypot(coords[1][0] - coords[0][0], coords[1][1] - coords[0][1])
            e2 = math.hypot(coords[2][0] - coords[1][0], coords[2][1] - coords[1][1])
            min_span, max_span = min(e1, e2), max(e1, e2)
        else:
            dx = float(xy[:, 0].max() - xy[:, 0].min())
            dy = float(xy[:, 1].max() - xy[:, 1].min())
            min_span, max_span = min(dx, dy), max(dx, dy)

    # Check if vertices form a narrow vertical annular ring/helix (e.g. vertical ISO threads)
    cx = 0.5 * float(xy[:, 0].min() + xy[:, 0].max())
    cy = 0.5 * float(xy[:, 1].min() + xy[:, 1].max())
    rel = xy - np.array([cx, cy])
    radii = np.linalg.norm(rel, axis=1)
    r_band = float(np.percentile(radii, 95) - np.percentile(radii, 5)) if len(radii) >= 4 else 999.0
    ang_bins = np.floor((np.degrees(np.arctan2(rel[:, 1], rel[:, 0])) + 180.0) / 10.0).astype(int) % 36
    ang_coverage_deg = float(len(np.unique(ang_bins)) * 10.0)

    return {
        "min_span_mm": round(min_span, 2),
        "max_span_mm": round(max_span, 2),
        "z_span_mm": round(z_span, 2),
        "radial_band_mm": round(r_band, 2),
        "angular_coverage_deg": round(ang_coverage_deg, 1),
    }


def cluster_overhang_faces(
    mesh: trimesh.Trimesh,
    face_indices: np.ndarray,
    face_areas: np.ndarray,
    overhang_deg: np.ndarray,
    *,
    bridge_max_span_mm: float = 10.0,
    max_clusters: int = 16,
) -> list[dict[str, Any]]:
    """Group overhanging faces into connected patches and classify bridges, thread flanks, and true overhangs."""
    if len(face_indices) == 0:
        return []
    idx_set = set(int(i) for i in face_indices)
    adj: dict[int, list[int]] = {i: [] for i in idx_set}
    for f1, f2 in mesh.face_adjacency:
        a, b = int(f1), int(f2)
        if a in idx_set and b in idx_set:
            adj[a].append(b)
            adj[b].append(a)

    visited: set[int] = set()
    patches: list[dict[str, Any]] = []
    area_map = {int(fi): float(ar) for fi, ar in zip(face_indices, face_areas)}
    deg_map = {int(fi): float(dg) for fi, dg in zip(face_indices, overhang_deg)}
    centroids = mesh.triangles_center

    for start in idx_set:
        if start in visited:
            continue
        stack = [start]
        comp: list[int] = []
        visited.add(start)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in adj[cur]:
                if nb not in visited:
                    visited.add(nb)
                    stack.append(nb)
        pts = centroids[comp]
        comp_areas = np.array([area_map[i] for i in comp], dtype=float)
        comp_degs = np.array([deg_map[i] for i in comp], dtype=float)
        area = float(comp_areas.sum())
        if area < 0.25:
            continue
        worst = float(comp_degs.max())
        median_deg = float(np.median(comp_degs))
        geom = _patch_geometry_metrics(mesh, comp)

        # Geometric classification (no part-name heuristics):
        # 1) Vertical helical thread flanks: full annular ring (>=270 deg), thin radial band (<=2.2 mm),
        #    multi-turn Z span (>=2.0 mm), flank angle centered around 60 deg ISO profile (50..68 deg).
        # 2) Short bridge / small bore roof: steep overhang (>=55 deg) with shortest XY span <= bridge_max_span_mm.
        # 3) Micro-facet sliver: tiny isolated patch (< 2.0 mm^2).
        # 4) Otherwise: genuine unsupported overhang requiring redesign or support.
        if (
            geom["angular_coverage_deg"] >= 270.0
            and geom["radial_band_mm"] <= 2.2
            and geom["z_span_mm"] >= 2.0
            and 50.0 <= median_deg <= 68.0
        ):
            classification = "thread_flank"
        elif worst >= 55.0 and geom["min_span_mm"] <= bridge_max_span_mm:
            classification = "short_bridge"
        elif area < 2.0:
            classification = "micro_facet"
        else:
            classification = "unsupported_overhang"

        patches.append(
            {
                "classification": classification,
                "area_mm2": round(area, 2),
                "max_overhang_from_vertical_deg": round(worst, 1),
                "median_overhang_from_vertical_deg": round(median_deg, 1),
                "min_span_mm": geom["min_span_mm"],
                "max_span_mm": geom["max_span_mm"],
                "face_count": len(comp),
                "bbox_min_mm": [round(float(v), 2) for v in pts.min(axis=0)],
                "bbox_max_mm": [round(float(v), 2) for v in pts.max(axis=0)],
                "near_bed_bottom_fillet_suspect": bool(
                    classification == "unsupported_overhang" and float(pts[:, 2].min()) <= 3.5
                ),
            }
        )
    patches.sort(key=lambda p: (0 if p["classification"] == "unsupported_overhang" else 1, -p["area_mm2"]))
    return patches[:max_clusters]


def _classify_sibling_support(
    mesh: trimesh.Trimesh,
    steep_indices: np.ndarray,
    sibling_meshes: list[trimesh.Trimesh] | None,
) -> tuple[np.ndarray, float, float]:
    """Cast downward rays from steep overhang faces to detect flush inlays or built-in break-off supports below.

    Returns `(unsupported_indices, flush_inlay_supported_area, breakoff_supported_area)`.
    """
    if len(steep_indices) == 0 or not sibling_meshes:
        return steep_indices, 0.0, 0.0

    # Keep only sibling meshes whose XY bbox overlaps this mesh
    b = mesh.bounds
    overlapping = [
        sm
        for sm in sibling_meshes
        if sm.bounds[1][0] >= b[0][0] - 0.5
        and sm.bounds[0][0] <= b[1][0] + 0.5
        and sm.bounds[1][1] >= b[0][1] - 0.5
        and sm.bounds[0][1] <= b[1][1] + 0.5
        and sm.bounds[0][2] <= b[1][2] + 0.5
    ]
    if not overlapping:
        return steep_indices, 0.0, 0.0

    sib_combined = overlapping[0] if len(overlapping) == 1 else trimesh.util.concatenate(overlapping)
    # Cast slightly upward-started downward ray (+0.03 mm along +Z, direction -Z) so exact z=0.000
    # flush-mating inlays hit cleanly at d ≈ 0.03 mm while 0.20 mm break-off pucks hit at d ≈ 0.23 mm!
    z_pad = 0.03
    origins = mesh.triangles_center[steep_indices].copy()
    origins[:, 2] += z_pad
    directions = np.zeros_like(origins)
    directions[:, 2] = -1.0

    locs, idx_ray, _ = sib_combined.ray.intersects_location(
        ray_origins=origins, ray_directions=directions, multiple_hits=False
    )
    if len(locs) == 0:
        return steep_indices, 0.0, 0.0

    gaps = (origins[idx_ray, 2] - locs[:, 2]) - z_pad
    supported_mask = np.zeros(len(steep_indices), dtype=bool)
    flush_area = 0.0
    breakoff_area = 0.0
    areas = mesh.area_faces[steep_indices]

    for r_i, gap in zip(idx_ray, gaps):
        if -0.05 <= gap <= 0.08:
            supported_mask[r_i] = True
            flush_area += float(areas[r_i])
        elif 0.08 < gap <= 0.40:
            supported_mask[r_i] = True
            breakoff_area += float(areas[r_i])

    return steep_indices[~supported_mask], flush_area, breakoff_area


def _is_flush_inlay_body(mesh: trimesh.Trimesh, sibling_meshes: list[trimesh.Trimesh] | None) -> bool:
    """Return True if this thin bed-seated body is flush-embedded inside a larger sibling body's cavity."""
    if not sibling_meshes:
        return False
    b = mesh.bounds
    size = b[1] - b[0]
    if size[2] > 1.2 or abs(float(b[0][2])) > 0.10:
        return False

    xy_area = max(float(size[0] * size[1]), 1e-6)
    carriers = [
        sm
        for sm in sibling_meshes
        if sm.bounds[0][0] <= b[0][0] + 0.1
        and sm.bounds[1][0] >= b[1][0] - 0.1
        and sm.bounds[0][1] <= b[0][1] + 0.1
        and sm.bounds[1][1] >= b[1][1] - 0.1
        and float((sm.bounds[1][0] - sm.bounds[0][0]) * (sm.bounds[1][1] - sm.bounds[0][1])) >= 5.0 * xy_area
        and sm.bounds[1][2] >= b[1][2] + 0.4
    ]
    if not carriers:
        return False

    # Sample up to 16 top-face centroids and verify a carrier body sits flush above them (gap <= 0.10 mm)
    top_faces = np.where((mesh.face_normals[:, 2] > 0.7) & (mesh.triangles_center[:, 2] >= b[1][2] - 0.1))[0]
    if len(top_faces) == 0:
        return False
    sel = top_faces[:16]
    z_pad = 0.03
    origins = mesh.triangles_center[sel].copy()
    origins[:, 2] -= z_pad
    dirs = np.zeros_like(origins)
    dirs[:, 2] = 1.0
    carrier_mesh = carriers[0] if len(carriers) == 1 else trimesh.util.concatenate(carriers)
    locs, idx_ray, _ = carrier_mesh.ray.intersects_location(ray_origins=origins, ray_directions=dirs, multiple_hits=False)
    if len(locs) == 0:
        return False
    gaps = (locs[:, 2] - origins[idx_ray, 2]) - z_pad
    flush_hits = int(np.sum((gaps >= -0.05) & (gaps <= 0.10)))
    return flush_hits >= max(1, int(0.5 * len(sel)))


def raycast_wall_thickness(mesh: trimesh.Trimesh, samples: int = 800, seed: int = 42) -> dict[str, Any]:
    """Estimate local wall thickness by casting inward rays from sampled surface points."""
    if not mesh.is_watertight or len(mesh.faces) == 0:
        return {"measured": False, "reason": "mesh is not watertight"}
    rng = np.random.default_rng(seed)
    # Sample surface points weighted by face area
    areas = mesh.area_faces
    total_area = float(areas.sum())
    if total_area <= 0:
        return {"measured": False, "reason": "zero surface area"}
    probs = areas / total_area
    face_ids = rng.choice(len(mesh.faces), size=samples, p=probs)
    tris = mesh.triangles[face_ids]
    # Uniform barycentric coordinates
    r1 = np.sqrt(rng.random(samples))
    r2 = rng.random(samples)
    pts = (1.0 - r1)[:, None] * tris[:, 0] + (r1 * (1.0 - r2))[:, None] * tris[:, 1] + (r1 * r2)[:, None] * tris[:, 2]
    normals = mesh.face_normals[face_ids]
    eps = 1e-3
    origins = pts - normals * eps
    directions = -normals

    locs, idx_ray, _ = mesh.ray.intersects_location(
        ray_origins=origins, ray_directions=directions, multiple_hits=False
    )
    if len(locs) == 0:
        return {"measured": False, "reason": "no inward ray intersections"}
    dists = np.linalg.norm(locs - origins[idx_ray], axis=1) + eps
    # Filter degenerate self-hits (< 0.05 mm)
    dists = dists[dists >= 0.05]
    if len(dists) == 0:
        return {"measured": False, "reason": "all ray hits degenerate (< 0.05 mm)"}
    return {
        "measured": True,
        "sample_hits": int(len(dists)),
        "min_mm": round(float(np.min(dists)), 3),
        "p05_mm": round(float(np.percentile(dists, 5)), 3),
        "p10_mm": round(float(np.percentile(dists, 10)), 3),
        "median_mm": round(float(np.median(dists)), 3),
    }


def analyze_single_mesh(
    name: str,
    mesh: trimesh.Trimesh,
    bed: tuple[float, float, float],
    max_overhang_deg: float,
    min_wall_mm: float,
    nozzle_mm: float,
    ray_samples: int,
    *,
    sibling_meshes: list[trimesh.Trimesh] | None = None,
    bridge_max_span_mm: float = 10.0,
) -> dict[str, Any]:
    # Clean duplicate vertices for accurate topology check without altering geometry
    m = mesh.copy()
    m.merge_vertices()
    bounds = m.bounds
    size = bounds[1] - bounds[0]
    min_z = float(bounds[0][2])

    is_flush_inlay = _is_flush_inlay_body(m, sibling_meshes)

    # Non-manifold edges: edges not shared by exactly 2 faces
    edges_sorted = np.sort(m.edges, axis=1)
    _, counts = np.unique(edges_sorted, axis=0, return_counts=True)
    non_manifold_edges = int(np.sum(counts != 2))

    # Connected bodies / floating islands (repair=False avoids mutating mesh or requiring networkx)
    components = m.split(only_watertight=False, repair=False)
    floating_islands = []
    for idx, comp in enumerate(components):
        c_min_z = float(comp.bounds[0][2])
        if c_min_z - min_z > 0.6:
            floating_islands.append(
                {
                    "component_index": idx,
                    "min_z_mm": round(c_min_z, 3),
                    "volume_mm3": round(float(abs(comp.volume)), 2) if comp.is_watertight else None,
                    "bbox_min_mm": [round(float(v), 2) for v in comp.bounds[0]],
                    "bbox_max_mm": [round(float(v), 2) for v in comp.bounds[1]],
                }
            )

    # Shift working copy to Z_min = 0 for overhang/bed analysis (while recording raw Z_min)
    z_offset = -min_z
    centroids = m.triangles_center.copy()
    centroids[:, 2] += z_offset
    normals = m.face_normals
    areas = m.area_faces

    # Bed-contact faces: centroid_z < 0.6 mm and pointing downward (n_z < -0.7)
    bed_mask = (centroids[:, 2] < 0.6) & (normals[:, 2] < -0.7)
    bed_area = float(areas[bed_mask].sum())
    if np.any(bed_mask):
        bed_pts = m.triangles[bed_mask].reshape(-1, 3)
        fp_dx = float(bed_pts[:, 0].max() - bed_pts[:, 0].min())
        fp_dy = float(bed_pts[:, 1].max() - bed_pts[:, 1].min())
        fp_bbox_area = max(fp_dx * fp_dy, 1e-6)
        contiguity = min(1.0, bed_area / fp_bbox_area)
        fp_max_span = max(fp_dx, fp_dy)
    else:
        fp_dx = fp_dy = fp_max_span = 0.0
        contiguity = 0.0

    # Overhang faces: pointing downward (n_z < -1e-4) AND above bed (centroid_z >= 0.6 mm)
    # Angle from vertical: vertical wall has n_z = 0 -> 0 deg overhang; horizontal ceiling has n_z = -1 -> 90 deg overhang.
    down_mask = (normals[:, 2] < -1e-4) & (centroids[:, 2] >= 0.6)
    down_indices = np.where(down_mask)[0]
    nz_abs = np.clip(np.abs(normals[down_indices, 2]), 0.0, 1.0)
    overhang_from_vert = np.degrees(np.arcsin(nz_abs))
    steep_sel = overhang_from_vert > max_overhang_deg
    steep_indices_all = down_indices[steep_sel]

    # Filter faces supported directly underneath by sibling bodies (flush multicolor inlays or break-off pucks)
    steep_indices, flush_sup_area, breakoff_sup_area = _classify_sibling_support(m, steep_indices_all, sibling_meshes)
    steep_areas = areas[steep_indices]
    steep_angles = np.degrees(np.arcsin(np.clip(np.abs(normals[steep_indices, 2]), 0.0, 1.0))) if len(steep_indices) else np.array([])

    overhang_patches = cluster_overhang_faces(
        m, steep_indices, steep_areas, steep_angles, bridge_max_span_mm=bridge_max_span_mm
    )

    actionable_patches = [p for p in overhang_patches if p["classification"] == "unsupported_overhang"]
    bridge_patches = [p for p in overhang_patches if p["classification"] == "short_bridge"]
    thread_patches = [p for p in overhang_patches if p["classification"] == "thread_flank"]

    actionable_ov_area = sum(p["area_mm2"] for p in actionable_patches)
    low_z_steep_area = sum(p["area_mm2"] for p in actionable_patches if p["near_bed_bottom_fillet_suspect"])

    wall_stats = raycast_wall_thickness(m, samples=ray_samples)
    bed_fit = check_bed_fit(float(size[0]), float(size[1]), float(size[2]), bed)

    # Assemble factual findings: hard errors, actionable warnings, and transparent advisory notes
    errors: list[str] = []
    warnings: list[str] = []
    advisory_notes: list[str] = []

    if is_flush_inlay:
        advisory_notes.append(f"flush_inlay: thin ({size[2]:.2f} mm) body flush-embedded inside sibling carrier")
    if flush_sup_area > 0.5:
        advisory_notes.append(f"sibling_flush_inlay_supported: {flush_sup_area:.1f} mm^2 backed by mating flush inlay")
    if breakoff_sup_area > 0.5:
        advisory_notes.append(f"sibling_breakoff_supported: {breakoff_sup_area:.1f} mm^2 backed by modeled break-off support (0.08..0.40 mm gap)")
    for bp in bridge_patches:
        advisory_notes.append(
            f"short_bridge: {bp['area_mm2']:.1f} mm^2 (min_span={bp['min_span_mm']:.1f} mm <= {bridge_max_span_mm:.1f} mm, "
            f"worst={bp['max_overhang_from_vertical_deg']:.1f} deg) — printable bridge, verify cooling"
        )
    for tp in thread_patches:
        advisory_notes.append(
            f"thread_flank: {tp['area_mm2']:.1f} mm^2 (median={tp['median_overhang_from_vertical_deg']:.1f} deg, "
            f"z_span={tp['bbox_max_mm'][2] - tp['bbox_min_mm'][2]:.1f} mm) — vertical ISO thread flank"
        )

    if not m.is_watertight or non_manifold_edges > 0:
        errors.append(f"non_manifold: watertight={m.is_watertight}, non_manifold_edges={non_manifold_edges}")
    if m.is_watertight and float(m.volume) <= 0:
        errors.append(f"inverted_normals: signed volume={float(m.volume):.3f} mm^3 <= 0")
    if floating_islands:
        errors.append(f"floating_islands: {len(floating_islands)} disconnected component(s) start > 0.6 mm above base")
    if not bed_fit["fits"]:
        errors.append(f"exceeds_bed: {size[0]:.1f}x{size[1]:.1f}x{size[2]:.1f} mm does not fit bed {bed}")
    if abs(min_z) > 0.05:
        warnings.append(f"not_seated_at_z0: min_z={min_z:.3f} mm (export/shift to Z=0 for print orientation)")
    if not is_flush_inlay and bed_area < 25.0:
        warnings.append(f"tiny_bed_contact: bed_contact_area={bed_area:.1f} mm^2 (< 25 mm^2)")
    if actionable_ov_area >= 2.0:
        worst_act = max(p["max_overhang_from_vertical_deg"] for p in actionable_patches)
        warnings.append(
            f"overhang_exceeds_{max_overhang_deg:.0f}deg: {actionable_ov_area:.1f} mm^2 across "
            f"{len(actionable_patches)} unsupported patch(es), worst={worst_act:.1f} deg from vertical"
        )
    if low_z_steep_area >= 2.0:
        warnings.append(
            f"bottom_fillet_suspect: {low_z_steep_area:.1f} mm^2 of >{max_overhang_deg:.0f} deg unsupported overhang "
            f"between Z=0.6..3.5 mm (replace bottom fillet with 45 deg chamfer)"
        )
    if not is_flush_inlay and wall_stats.get("measured") and wall_stats["p05_mm"] < min_wall_mm:
        warnings.append(
            f"thin_wall_p05: p05={wall_stats['p05_mm']:.2f} mm < min_wall={min_wall_mm:.2f} mm "
            f"(nozzle={nozzle_mm} mm; note sharp edge tips can reduce min_mm)"
        )
    if fp_max_span > 140.0 and contiguity > 0.60:
        warnings.append(
            f"warp_contiguity_risk: footprint span={fp_max_span:.1f} mm (>140 mm) with "
            f"contiguity={contiguity:.2f} (>0.60) — skeletonize base, round corners R>=5-8 mm, or add mouse-ears"
        )

    return {
        "name": name,
        "role": "flush_inlay" if is_flush_inlay else "structural",
        "topology": {
            "watertight": bool(m.is_watertight),
            "non_manifold_edges": non_manifold_edges,
            "vertices": int(len(m.vertices)),
            "faces": int(len(m.faces)),
            "components": int(len(components)),
            "volume_mm3": round(float(m.volume), 2) if m.is_watertight else None,
            "surface_area_mm2": round(float(m.area), 2),
            "floating_islands": floating_islands,
        },
        "bounds_mm": {
            "min": [round(float(v), 3) for v in bounds[0]],
            "max": [round(float(v), 3) for v in bounds[1]],
            "size": [round(float(v), 3) for v in size],
            "seated_at_z0": bool(abs(min_z) <= 0.05),
        },
        "bed_fit": bed_fit,
        "bed_contact_and_warp": {
            "contact_area_mm2": round(bed_area, 2),
            "footprint_dx_mm": round(fp_dx, 2),
            "footprint_dy_mm": round(fp_dy, 2),
            "footprint_max_span_mm": round(fp_max_span, 2),
            "contiguity_ratio": round(contiguity, 3),
            "warp_risk": bool(fp_max_span > 140.0 and contiguity > 0.60),
        },
        "overhangs": {
            "limit_from_vertical_deg": max_overhang_deg,
            "steep_area_mm2": round(float(actionable_ov_area), 2),
            "raw_steep_area_mm2": round(float(steep_areas.sum()), 2),
            "sibling_supported_area_mm2": round(flush_sup_area + breakoff_sup_area, 2),
            "sibling_flush_inlay_area_mm2": round(flush_sup_area, 2),
            "sibling_breakoff_area_mm2": round(breakoff_sup_area, 2),
            "short_bridge_area_mm2": round(sum(p["area_mm2"] for p in bridge_patches), 2),
            "thread_flank_area_mm2": round(sum(p["area_mm2"] for p in thread_patches), 2),
            "worst_angle_from_vertical_deg": round(float(steep_angles.max()), 1) if len(steep_angles) else 0.0,
            "low_z_bottom_fillet_area_mm2": round(float(low_z_steep_area), 2),
            "patches": overhang_patches,
        },
        "wall_thickness_raycast": wall_stats,
        "errors": errors,
        "warnings": warnings,
        "advisory_notes": advisory_notes,
    }


def check_assembly_pairs(meshes: list[tuple[str, trimesh.Trimesh]]) -> list[dict[str, Any]]:
    """Pairwise clearance & interference audit across separate bodies."""
    results: list[dict[str, Any]] = []
    if len(meshes) < 2:
        return results
    for i in range(len(meshes)):
        for j in range(i + 1, len(meshes)):
            n1, m1 = meshes[i]
            n2, m2 = meshes[j]
            # Fast AABB separation check first
            b1, b2 = m1.bounds, m2.bounds
            sep = np.maximum(0.0, np.maximum(b1[0] - b2[1], b2[0] - b1[1]))
            aabb_gap = float(np.linalg.norm(sep))
            if aabb_gap > 5.0:
                results.append(
                    {"pair": [n1, n2], "status": "separated", "min_clearance_mm": round(aabb_gap, 3), "overlap_mm3": 0.0}
                )
                continue
            # Sample points on m1 and measure signed distance to m2 (negative = outside in trimesh, positive = inside!)
            pts1, _ = trimesh.sample.sample_surface(m1, min(600, max(200, len(m1.faces))))
            sd = trimesh.proximity.signed_distance(m2, pts1)
            max_pen = float(np.max(sd))  # positive => penetration
            min_gap = float(-max_pen)
            overlap_vol = 0.0
            if max_pen > 1e-3 and m1.is_watertight and m2.is_watertight:
                try:
                    inter = trimesh.boolean.intersection([m1, m2], engine="manifold")
                    if isinstance(inter, trimesh.Trimesh) and len(inter.faces) > 0:
                        overlap_vol = float(abs(inter.volume))
                except Exception:
                    overlap_vol = -1.0
            status = "interference" if max_pen > 0.02 else ("touching" if min_gap < 0.05 else "clear")
            results.append(
                {
                    "pair": [n1, n2],
                    "status": status,
                    "min_clearance_mm": round(min_gap, 3),
                    "max_penetration_mm": round(max(0.0, max_pen), 3),
                    "overlap_mm3": round(overlap_vol, 3),
                }
            )
    return results


def save_overhang_plot(meshes: list[tuple[str, trimesh.Trimesh]], max_overhang_deg: float, out_png: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    all_m = trimesh.util.concatenate([m for _, m in meshes])
    min_z = float(all_m.bounds[0][2])
    c = all_m.triangles_center.copy()
    c[:, 2] -= min_z
    nz = all_m.face_normals[:, 2]
    bed_mask = (c[:, 2] < 0.6) & (nz < -0.7)
    down_mask = (nz < -1e-4) & (c[:, 2] >= 0.6)
    ang = np.degrees(np.arcsin(np.clip(np.abs(nz), 0.0, 1.0)))
    steep_mask = down_mask & (ang > max_overhang_deg)

    fig, axes = plt.subplots(1, 2, figsize=(11, 5), dpi=150)
    # Left: Bottom-up XY view showing bed contact (blue) & overhangs (red)
    ax = axes[0]
    ax.scatter(c[:, 0], c[:, 1], s=0.5, c="#CCCCCC", alpha=0.35, label="Body")
    if np.any(bed_mask):
        ax.scatter(c[bed_mask, 0], c[bed_mask, 1], s=2.0, c="#2563EB", alpha=0.8, label="Bed contact (Z<0.6)")
    if np.any(steep_mask):
        ax.scatter(c[steep_mask, 0], c[steep_mask, 1], s=4.0, c="#DC2626", alpha=0.9, label=f"Overhang >{max_overhang_deg:.0f}°")
    ax.set_aspect("equal", "box")
    ax.set_xlabel("X (mm)")
    ax.set_ylabel("Y (mm)")
    ax.set_title("XY Footprint & Overhang Map")
    ax.legend(loc="best", fontsize=8)
    ax.grid(True, alpha=0.25)

    # Right: Side XZ view showing overhang heights
    ax2 = axes[1]
    ax2.scatter(c[:, 0], c[:, 2], s=0.5, c="#CCCCCC", alpha=0.35, label="Body")
    if np.any(steep_mask):
        ax2.scatter(c[steep_mask, 0], c[steep_mask, 2], s=4.0, c="#DC2626", alpha=0.9, label=f"Overhang >{max_overhang_deg:.0f}°")
    ax2.axhline(0.0, color="#2563EB", linewidth=1.2, linestyle="--", label="Build plate (Z=0)")
    ax2.set_aspect("equal", "box")
    ax2.set_xlabel("X (mm)")
    ax2.set_ylabel("Z (mm)")
    ax2.set_title("XZ Side Overhang Elevation")
    ax2.legend(loc="best", fontsize=8)
    ax2.grid(True, alpha=0.25)

    plt.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_png)
    plt.close(fig)


def main() -> int:
    ap = argparse.ArgumentParser(description="Quantitative FDM DfAM auditor for SolidCraft (.sc/.stl/.3mf).")
    ap.add_argument("input", type=Path, help="Input .sc, .stl, .3mf, or .obj file")
    ap.add_argument("--bed", default="a1mini", help="Bambu printer name (a1mini, a1, p1s, x1c, h2d, h2c) or WxDxH mm")
    ap.add_argument("--max-overhang", type=float, default=47.0, help="Max unsupported overhang from vertical (deg, default 47)")
    ap.add_argument("--bridge-max-span", type=float, default=10.0, help="Max shortest XY span classified as a printable short bridge (mm, default 10)")
    ap.add_argument("--min-wall", type=float, default=1.2, help="Target min structural wall thickness (mm, default 1.2)")
    ap.add_argument("--nozzle", type=float, default=0.4, help="Nozzle diameter (mm, default 0.4)")
    ap.add_argument("--samples", type=int, default=800, help="Ray-cast samples for wall thickness (default 800)")
    ap.add_argument("--assembly", action="store_true", help="Run pairwise multi-body clearance/interference audit")
    ap.add_argument("--json-out", type=Path, default=None, help="Write full JSON report to this path")
    ap.add_argument("--plot", type=Path, default=None, help="Write XY/XZ overhang & bed-contact diagnostic PNG")
    ap.add_argument("--strict", action="store_true", help="Exit nonzero on warnings as well as errors")
    args = ap.parse_args()

    bed = parse_bed(args.bed)
    in_path = args.input.resolve()
    if not in_path.is_file():
        print(f"error: file not found: {in_path}", file=sys.stderr)
        return 2

    tmp_ctx = None
    mesh_path = in_path
    if in_path.suffix.lower() == ".sc":
        tmp_ctx = tempfile.TemporaryDirectory(prefix="sc_dfam_")
        mesh_path = Path(tmp_ctx.name) / f"{in_path.stem}.3mf"
        export_solidcraft_to_3mf(in_path, mesh_path)

    try:
        meshes = load_meshes(mesh_path)
        body_reports = [
            analyze_single_mesh(
                name,
                m,
                bed,
                args.max_overhang,
                args.min_wall,
                args.nozzle,
                args.samples,
                sibling_meshes=[om for j, (_, om) in enumerate(meshes) if j != i],
                bridge_max_span_mm=args.bridge_max_span,
            )
            for i, (name, m) in enumerate(meshes)
        ]
        assembly_pairs = check_assembly_pairs(meshes) if args.assembly and len(meshes) > 1 else []
        if args.plot:
            save_overhang_plot(meshes, args.max_overhang, args.plot)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    total_errors = sum(len(b["errors"]) for b in body_reports) + sum(
        1 for p in assembly_pairs if p["status"] == "interference"
    )
    total_warnings = sum(len(b["warnings"]) for b in body_reports)

    report = {
        "input": str(in_path),
        "printer_bed_mm": list(bed),
        "nozzle_mm": args.nozzle,
        "max_overhang_deg": args.max_overhang,
        "min_wall_mm": args.min_wall,
        "body_count": len(body_reports),
        "bodies": body_reports,
        "assembly_pairs": assembly_pairs,
        "summary": {
            "errors": total_errors,
            "warnings": total_warnings,
            "status": "FAIL" if total_errors > 0 else ("WARN" if total_warnings > 0 else "PASS"),
        },
        "caveat": "Geometry audit covers mesh topology, overhangs, ray-cast wall thickness, bed fit, and warp contiguity; real slicing and physical fit coupons remain required for print sign-off.",
    }

    text = json.dumps(report, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text + "\n", encoding="utf-8")
    print(text)

    if total_errors > 0:
        return 1
    if args.strict and total_warnings > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
