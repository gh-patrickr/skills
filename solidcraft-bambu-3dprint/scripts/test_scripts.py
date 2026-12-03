#!/usr/bin/env python3
"""Unit and analytical verification tests for solidcraft-bambu-3dprint scripts.

Stdlib tests (bambu_pipeline.py) run in any Python 3.10+ environment (including CI).
Mesh DfAM and 3D FEA analytical validation tests run automatically whenever
trimesh / gmsh / scikit-fem are installed (e.g. ~/.venvs/solidcraft-3dp/bin/python).
"""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import bambu_pipeline as bp  # noqa: E402

HAS_TRIMESH = importlib.util.find_spec("trimesh") is not None
HAS_FEA = importlib.util.find_spec("gmsh") is not None and importlib.util.find_spec("skfem") is not None


class TestBambuPipelineStdlib(unittest.TestCase):
    """Stdlib-only tests covering Bambu 3MF inspection, G-code parsing, and gates."""

    def test_parse_gcode_extracts_facts_and_supports(self) -> None:
        sample = """
; total layer number: 125
; total estimated printing time (normal mode) = 1h 23m 45s
; total filament weight [g] : 42.6
; total filament length [mm] : 14210.5
; layer_height = 0.2
; wall_loops = 4
; sparse_infill_density = 25%
; nozzle_temperature = 220
; textured_plate_temp = 65
; enable_support = 0
; Z_HEIGHT: 0.2
G1 X10 Y10 Z0.2 F1200
; TYPE:Outer wall
; TYPE:Overhang wall
; TYPE:Bridge
; Z_HEIGHT: 25.0
G1 X10 Y10 Z25.0 F1200
"""
        res = bp.parse_gcode_text(sample)
        self.assertEqual(res["total_layers"], 125)
        self.assertEqual(res["estimated_time"], "1h 23m 45s")
        self.assertEqual(res["filament_weight_g"], "42.6")
        self.assertAlmostEqual(res["layer_height_mm"], 0.2)
        self.assertEqual(res["wall_loops"], 4)
        self.assertEqual(res["support_toolpath_sections"], 0)
        self.assertEqual(res["overhang_wall_sections"], 1)
        self.assertEqual(res["bridge_sections"], 1)
        self.assertAlmostEqual(res["min_z_mm"], 0.2)
        self.assertAlmostEqual(res["max_z_mm"], 25.0)

    def test_inspect_3mf_distinguishes_unsliced_vs_sliced_and_forbid_supports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            unsliced = Path(td) / "project.3mf"
            with zipfile.ZipFile(unsliced, "w") as zf:
                zf.writestr(
                    "3D/3dmodel.model",
                    '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
                    '<metadata name="BambuStudio:3mfVersion">1</metadata></model>',
                )
                zf.writestr(
                    "Metadata/project_settings.config",
                    json.dumps({"printer_settings_id": "Bambu Lab A1 mini 0.4 nozzle", "wall_loops": "4"}),
                )
                zf.writestr("Metadata/model_settings.config", "<config/>")
                zf.writestr("Metadata/slice_info.config", "<config/>")
                zf.writestr("3D/Objects/object_1.model", "<model/>")

            rep = bp.inspect_3mf(unsliced)
            self.assertTrue(rep["is_bambu_project"])
            self.assertFalse(rep["is_sliced_3mf"])
            self.assertEqual(rep["bambu_3mf_version"], "1")
            self.assertEqual(rep["object_model_count"], 1)

            # Now write a sliced 3MF containing accidental support toolpaths
            sliced = Path(td) / "sliced.gcode.3mf"
            with zipfile.ZipFile(sliced, "w") as zf:
                zf.writestr("Metadata/project_settings.config", json.dumps({"enable_support": "1"}))
                zf.writestr("Metadata/model_settings.config", "<config/>")
                zf.writestr("Metadata/plate_1.gcode", "; total layer number: 10\n; TYPE:Support\nG1 Z2.0\n")

            rep2 = bp.inspect_3mf(sliced)
            self.assertTrue(rep2["is_sliced_3mf"])
            self.assertEqual(rep2["gcode_audit"]["Metadata/plate_1.gcode"]["support_toolpath_sections"], 1)

            # CLI --forbid-supports must exit 1
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "bambu_pipeline.py"), "inspect", str(sliced), "--forbid-supports"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("supports_generated", proc.stdout)


@unittest.skipUnless(HAS_TRIMESH, "trimesh not installed in active interpreter")
class TestDfamAuditGeometry(unittest.TestCase):
    """Verify DfAM checks on synthetic meshes with exact known ground truth."""

    def test_chamfer_vs_bottom_fillet_overhang_detection(self) -> None:
        import numpy as np
        import trimesh
        import dfam_audit as da

        # 1) 40x40x20 mm block with 45-deg 2 mm bottom chamfer -> 0 mm^2 steep overhang!
        # Construct revolved/extruded frustum bottom + top prism via trimesh convex hull of vertices
        # Bottom Z=0: 36x36 centered; Z=2: 40x40 centered; Z=20: 40x40 centered
        pts_chamfer = np.array(
            [
                [-18, -18, 0], [18, -18, 0], [18, 18, 0], [-18, 18, 0],
                [-20, -20, 2], [20, -20, 2], [20, 20, 2], [-20, 20, 2],
                [-20, -20, 20], [20, -20, 20], [20, 20, 20], [-20, 20, 20],
            ],
            dtype=float,
        )
        m_chamfer = trimesh.convex.convex_hull(pts_chamfer)
        rep_c = da.analyze_single_mesh("chamfered", m_chamfer, (180, 180, 180), 45.5, 1.2, 0.4, 300)
        self.assertEqual(rep_c["errors"], [])
        self.assertEqual(rep_c["overhangs"]["steep_area_mm2"], 0.0)
        self.assertEqual(rep_c["overhangs"]["low_z_bottom_fillet_area_mm2"], 0.0)

        # 2) Same 40x40x20 mm block with a 4 mm quarter-circle bottom fillet -> triggers overhang + bottom_fillet_suspect!
        rings = []
        r = 4.0
        for step in range(9):
            theta = (math.pi / 2.0) * (step / 8.0)  # 0 at bottom tangent, pi/2 at vertical wall
            z = r * (1.0 - math.cos(theta))
            half = 16.0 + r * math.sin(theta)
            rings.extend([[-half, -half, z], [half, -half, z], [half, half, z], [-half, half, z]])
        rings.extend([[-20, -20, 20], [20, -20, 20], [20, 20, 20], [-20, 20, 20]])
        m_fillet = trimesh.convex.convex_hull(np.array(rings, dtype=float))
        rep_f = da.analyze_single_mesh("filleted", m_fillet, (180, 180, 180), 45.0, 1.2, 0.4, 300)
        self.assertGreater(rep_f["overhangs"]["low_z_bottom_fillet_area_mm2"], 50.0)
        self.assertTrue(any("bottom_fillet_suspect" in w for w in rep_f["warnings"]))

    def test_warp_contiguity_and_floating_island(self) -> None:
        import trimesh
        import dfam_audit as da

        # Large solid 160x160x6 mm slab -> warp_contiguity_risk
        slab = trimesh.creation.box(extents=[160.0, 160.0, 6.0])
        slab.apply_translation([0.0, 0.0, 3.0])
        rep_w = da.analyze_single_mesh("slab", slab, (180, 180, 180), 45.0, 1.2, 0.4, 200)
        self.assertTrue(rep_w["bed_contact_and_warp"]["warp_risk"])
        self.assertTrue(any("warp_contiguity_risk" in w for w in rep_w["warnings"]))

        # Base box + disconnected floating island at Z=10 mm -> hard error
        base = trimesh.creation.box(extents=[30.0, 30.0, 5.0])
        base.apply_translation([0.0, 0.0, 2.5])
        floater = trimesh.creation.box(extents=[10.0, 10.0, 5.0])
        floater.apply_translation([0.0, 0.0, 12.5])
        combined = trimesh.util.concatenate([base, floater])
        rep_fl = da.analyze_single_mesh("floating", combined, (180, 180, 180), 45.0, 1.2, 0.4, 200)
        self.assertEqual(len(rep_fl["topology"]["floating_islands"]), 1)
        self.assertTrue(any("floating_islands" in e for e in rep_fl["errors"]))

    def test_load_bambu_production_extension_3mf(self) -> None:
        import dfam_audit as da

        sub_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            "<resources>"
            '<object id="1" type="model"><mesh>'
            "<vertices>"
            '<vertex x="-5" y="-5" z="-5"/><vertex x="5" y="-5" z="-5"/>'
            '<vertex x="5" y="5" z="-5"/><vertex x="-5" y="5" z="-5"/>'
            '<vertex x="-5" y="-5" z="5"/><vertex x="5" y="-5" z="5"/>'
            '<vertex x="5" y="5" z="5"/><vertex x="-5" y="5" z="5"/>'
            "</vertices>"
            "<triangles>"
            '<triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="3" v3="2"/>'
            '<triangle v1="4" v2="5" v3="6"/><triangle v1="4" v2="6" v3="7"/>'
            '<triangle v1="0" v2="1" v3="5"/><triangle v1="0" v2="5" v3="4"/>'
            '<triangle v1="2" v2="3" v3="7"/><triangle v1="2" v2="7" v3="6"/>'
            '<triangle v1="1" v2="2" v3="6"/><triangle v1="1" v2="6" v3="5"/>'
            '<triangle v1="3" v2="0" v3="4"/><triangle v1="3" v2="4" v3="7"/>'
            "</triangles></mesh></object></resources></model>"
        )
        root_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
            ' xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">'
            "<resources>"
            '<object id="2" type="model"><components>'
            '<component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            "</components></object>"
            "</resources>"
            '<build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 90 90 5" printable="1"/></build>'
            "</model>"
        )
        ms_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><config>'
            '<object id="2"><metadata key="name" value="CubeObj"/>'
            '<part id="1"><metadata key="name" value="CubePart"/></part>'
            "</object></config>"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bambu_prod.3mf"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("3D/3dmodel.model", root_xml)
                zf.writestr("3D/Objects/object_1.model", sub_xml)
                zf.writestr("Metadata/model_settings.config", ms_xml)
            meshes = da.load_meshes(p)
            self.assertEqual(len(meshes), 1)
            name, mesh = meshes[0]
            self.assertEqual(name, "CubePart")
            self.assertAlmostEqual(float(mesh.bounds[0][2]), 0.0, places=4)
            self.assertAlmostEqual(float(mesh.bounds[1][2]), 10.0, places=4)
            self.assertAlmostEqual(float(mesh.bounds[0][0]), 85.0, places=4)
            self.assertAlmostEqual(float(mesh.bounds[1][0]), 95.0, places=4)

    def test_non_watertight_mesh_reports_error_without_crashing(self) -> None:
        import trimesh
        import dfam_audit as da

        box = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
        box.apply_translation([0.0, 0.0, 10.0])
        # Remove one face so mesh is open/non-watertight
        open_mesh = trimesh.Trimesh(vertices=box.vertices, faces=box.faces[:-1], process=False)
        rep = da.analyze_single_mesh("open_box", open_mesh, (180, 180, 180), 47.0, 1.2, 0.4, 100)
        self.assertFalse(rep["topology"]["watertight"])
        self.assertTrue(any("non_manifold" in e for e in rep["errors"]))

    def test_smart_breakoff_support_flush_inlay_and_short_bridge(self) -> None:
        import trimesh
        import dfam_audit as da

        # 1) Horizontal overhang backed 0.20 mm below by a modeled break-off support puck -> 0 overhang warnings!
        # L-shaped bridge: base pillar [0..10, 0..20, 0..10] + overhanging roof [0..26, 0..20, 6..10]
        pillar = trimesh.creation.box(extents=[10.0, 20.0, 10.0])
        pillar.apply_translation([5.0, 10.0, 5.0])
        roof = trimesh.creation.box(extents=[26.0, 20.0, 4.0])
        roof.apply_translation([13.0, 10.0, 8.0])
        part = trimesh.boolean.union([pillar, roof], engine="manifold")

        # Without sibling support: 16x20 mm overhang -> MUST warn!
        rep_unsup = da.analyze_single_mesh("overhang_part", part, (180, 180, 180), 47.0, 1.2, 0.4, 200)
        self.assertTrue(any("overhang_exceeds_47deg" in w for w in rep_unsup["warnings"]))

        # With modeled break-off support puck 0.20 mm underneath (Z = 0..5.80 mm): warning clears + advisory note logged!
        puck = trimesh.creation.box(extents=[16.0, 20.0, 5.80])
        puck.apply_translation([18.0, 10.0, 2.90])
        rep_sup = da.analyze_single_mesh(
            "overhang_part", part, (180, 180, 180), 47.0, 1.2, 0.4, 200, sibling_meshes=[puck]
        )
        self.assertEqual(rep_sup["overhangs"]["steep_area_mm2"], 0.0)
        self.assertGreater(rep_sup["overhangs"]["sibling_breakoff_area_mm2"], 250.0)
        self.assertFalse(any("overhang_exceeds" in w for w in rep_sup["warnings"]))
        self.assertTrue(any("sibling_breakoff_supported" in n for n in rep_sup["advisory_notes"]))

        # 2) Flush multicolor inlay (0.60 mm tall glyph inside a 40x20x3 mm carrier plate)
        carrier = trimesh.creation.box(extents=[40.0, 20.0, 3.0])
        carrier.apply_translation([20.0, 10.0, 1.5])
        pocket = trimesh.creation.box(extents=[4.0, 4.0, 0.60])
        pocket.apply_translation([20.0, 10.0, 0.30])
        carrier_cut = trimesh.boolean.difference([carrier, pocket], engine="manifold")
        rep_glyph = da.analyze_single_mesh(
            "glyph", pocket, (180, 180, 180), 47.0, 1.2, 0.4, 150, sibling_meshes=[carrier_cut]
        )
        self.assertEqual(rep_glyph["role"], "flush_inlay")
        self.assertEqual(rep_glyph["warnings"], [])
        rep_carrier = da.analyze_single_mesh(
            "carrier", carrier_cut, (180, 180, 180), 47.0, 1.2, 0.4, 200, sibling_meshes=[pocket]
        )
        self.assertGreater(rep_carrier["overhangs"]["sibling_flush_inlay_area_mm2"], 10.0)
        self.assertFalse(any("overhang_exceeds" in w for w in rep_carrier["warnings"]))

        # 3) Short 4 mm slot bridge (<= 10 mm span) -> advisory_notes, NOT warning!
        block = trimesh.creation.box(extents=[30.0, 20.0, 8.0])
        block.apply_translation([15.0, 10.0, 4.0])
        slot = trimesh.creation.box(extents=[20.0, 4.0, 2.0])
        slot.apply_translation([15.0, 10.0, 1.0])
        slotted = trimesh.boolean.difference([block, slot], engine="manifold")
        rep_br = da.analyze_single_mesh("slotted", slotted, (180, 180, 180), 47.0, 1.2, 0.4, 200)
        self.assertEqual(rep_br["overhangs"]["steep_area_mm2"], 0.0)
        self.assertGreater(rep_br["overhangs"]["short_bridge_area_mm2"], 60.0)
        self.assertFalse(any("overhang_exceeds" in w for w in rep_br["warnings"]))
        self.assertTrue(any("short_bridge" in n for n in rep_br["advisory_notes"]))


@unittest.skipUnless(HAS_FEA, "gmsh / scikit-fem not installed in active interpreter")
class TestFeaAnalyticalBenchmark(unittest.TestCase):
    """Validate Gmsh + scikit-fem 3D P2 solver against exact Timoshenko cantilever theory."""

    def test_cantilever_beam_matches_timoshenko_within_2pct(self) -> None:
        import gmsh
        import fea_load_check as fea

        L, b, h = 100.0, 10.0, 10.0
        P, E, nu = 10.0, 2500.0, 0.35
        with tempfile.TemporaryDirectory() as td:
            step = Path(td) / "cantilever.step"
            gmsh.initialize()
            gmsh.option.setNumber("General.Terminal", 0)
            gmsh.model.add("beam")
            gmsh.model.occ.addBox(0.0, 0.0, 0.0, L, b, h)
            gmsh.model.occ.synchronize()
            gmsh.write(str(step))
            gmsh.finalize()

            mesh, _ = fea.mesh_step_with_gmsh(step, mesh_size_mm=3.5, order=2, body_index=-1)
            res = fea.solve_linear_elasticity(
                mesh,
                E_eff_mpa=E,
                nu=nu,
                fixed_selector="x<=0.01",
                load_selector="x>=99.99",
                force_n=(0.0, 0.0, -P),
                disp_mm=None,
                order=2,
            )

        I = b * (h**3) / 12.0
        G = E / (2.0 * (1.0 + nu))
        delta_timo = (P * L**3) / (3.0 * E * I) + (P * L) / ((5.0 / 6.0) * G * b * h)
        fem_delta = abs(res["max_disp_components_mm"][2])
        rel_err = abs(fem_delta - delta_timo) / delta_timo
        self.assertLess(rel_err, 0.02, f"FEM deflection {fem_delta:.4f} mm vs Timoshenko {delta_timo:.4f} mm (err={rel_err:.2%})")

        # Exact reaction force balance
        self.assertAlmostEqual(res["reaction_force_on_load_region_n"][2], -P, places=1)


if __name__ == "__main__":
    unittest.main()
