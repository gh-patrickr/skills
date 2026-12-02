#!/usr/bin/env python3
"""Bambu Studio CLI slicing wrapper, stdlib 3MF/G-code auditor, and safe handoff helper.

Stdlib-only (runs in any Python 3.10+ environment, including CI without Bambu Studio).

Subcommands:
  detect                 Locate Bambu Studio CLI binary (macOS/Linux/Windows)
  slice <in.3mf|.stl>    Run Bambu Studio CLI headlessly (--slice 0 --export-3mf)
                         and automatically audit the resulting sliced 3MF/G-code
  inspect <file>         Inspect any .3mf (Bambu or vanilla) or .gcode file for
                         presets, overrides, bed bounds, print time, filament g,
                         layer count, temps, and accidental support generation
  handoff <file.3mf>     Print/open safe human-in-the-loop Bambu Studio or Bambu Connect URI
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"


def find_bambu_cli() -> str | None:
    env_bin = os.environ.get("BAMBU_STUDIO_CLI")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("bambu-studio", "BambuStudio", "bambu-studio.exe"):
        found = shutil.which(name)
        if found:
            return found
    candidates = [
        "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
        str(Path.home() / "Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
        r"C:\Program Files\Bambu Studio\bambu-studio.exe",
        "/usr/bin/bambu-studio",
        "/usr/local/bin/bambu-studio",
    ]
    for c in candidates:
        if Path(c).is_file():
            return c
    return None


def parse_gcode_text(gcode: str) -> dict[str, Any]:
    """Extract verified print facts from Bambu Studio / OrcaSlicer G-code comments."""
    def grab(pattern: str) -> str | None:
        m = re.search(pattern, gcode, re.M)
        return m.group(1).strip() if m else None

    layer_count = grab(r";\s*total layer number:\s*(\d+)")
    est_time = grab(r";\s*(?:total )?estimated printing time[^=]*=\s*(.+)")
    filament_g = grab(r";\s*total filament weight\s*\[g\]\s*:\s*([0-9., ]+)") or grab(
        r";\s*filament used \[g\]\s*=\s*([0-9., ]+)"
    )
    filament_mm = grab(r";\s*total filament length\s*\[mm\]\s*:\s*([0-9., ]+)") or grab(
        r";\s*filament used \[mm\]\s*=\s*([0-9., ]+)"
    )
    nozzle_temp = grab(r";\s*nozzle_temperature\s*=\s*(.+)")
    bed_temp = grab(r";\s*(?:textured_plate_temp|hot_plate_temp|bed_temperature)\s*=\s*(.+)")
    layer_h = grab(r";\s*layer_height\s*=\s*([0-9.]+)")
    wall_loops = grab(r";\s*wall_loops\s*=\s*(\d+)")
    infill = grab(r";\s*sparse_infill_density\s*=\s*([0-9.%]+)")
    supports_enabled = grab(r";\s*enable_support\s*=\s*(\d+)")

    support_sections = len(re.findall(r";\s*TYPE:Support\b", gcode))
    overhang_sections = len(re.findall(r";\s*TYPE:Overhang wall\b", gcode))
    bridge_sections = len(re.findall(r";\s*TYPE:Bridge\b", gcode))
    tool_changes = len(re.findall(r"^\s*M620\s+S\d+", gcode, re.M))

    z_vals = [float(z) for z in re.findall(r";\s*Z_HEIGHT:\s*([0-9.]+)", gcode)]
    if not z_vals:
        z_vals = [float(z) for z in re.findall(r"^G[01]\s+[^\n]*Z([0-9.]+)", gcode, re.M)]

    return {
        "total_layers": int(layer_count) if layer_count else None,
        "estimated_time": est_time,
        "filament_weight_g": filament_g,
        "filament_length_mm": filament_mm,
        "layer_height_mm": float(layer_h) if layer_h else None,
        "wall_loops": int(wall_loops) if wall_loops else None,
        "sparse_infill_density": infill,
        "nozzle_temperature_c": nozzle_temp,
        "bed_temperature_c": bed_temp,
        "enable_support_setting": supports_enabled,
        "support_toolpath_sections": support_sections,
        "overhang_wall_sections": overhang_sections,
        "bridge_sections": bridge_sections,
        "ams_filament_changes": tool_changes,
        "min_z_mm": round(min(z_vals), 3) if z_vals else None,
        "max_z_mm": round(max(z_vals), 3) if z_vals else None,
    }


def inspect_3mf(path: Path) -> dict[str, Any]:
    """Inspect a Bambu Studio or vanilla 3MF archive using stdlib only."""
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        has_project_cfg = "Metadata/project_settings.config" in names
        has_model_cfg = "Metadata/model_settings.config" in names
        has_slice_info = "Metadata/slice_info.config" in names
        gcode_files = sorted(n for n in names if n.lower().endswith(".gcode"))
        object_models = sorted(n for n in names if n.startswith("3D/Objects/") and n.endswith(".model"))

        project_summary: dict[str, Any] = {}
        if has_project_cfg:
            try:
                cfg = json.loads(zf.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
                for key in (
                    "printer_settings_id",
                    "print_settings_id",
                    "filament_settings_id",
                    "nozzle_diameter",
                    "layer_height",
                    "wall_loops",
                    "sparse_infill_density",
                    "sparse_infill_pattern",
                    "enable_support",
                    "brim_type",
                    "different_settings_to_system",
                ):
                    if key in cfg:
                        project_summary[key] = cfg[key]
            except Exception as exc:
                project_summary["parse_error"] = str(exc)

        slice_info_summary: dict[str, Any] = {}
        if has_slice_info:
            try:
                root = ET.fromstring(zf.read("Metadata/slice_info.config"))
                plates = []
                for plate in root.findall(".//plate"):
                    meta = {m.attrib.get("key", ""): m.attrib.get("value", "") for m in plate.findall("metadata")}
                    filaments = [dict(f.attrib) for f in plate.findall("filament")]
                    plates.append({"metadata": meta, "filaments": filaments})
                slice_info_summary["plates"] = plates
            except Exception as exc:
                slice_info_summary["parse_error"] = str(exc)

        gcode_reports: dict[str, Any] = {}
        for gf in gcode_files:
            gcode_reports[gf] = parse_gcode_text(zf.read(gf).decode("utf-8", errors="replace"))

        # Check root model for BambuStudio version metadata
        bambu_3mf_version = None
        if "3D/3dmodel.model" in names:
            try:
                root = ET.fromstring(zf.read("3D/3dmodel.model"))
                for md in root.findall(f"{{{CORE_NS}}}metadata"):
                    if md.attrib.get("name") == "BambuStudio:3mfVersion":
                        bambu_3mf_version = (md.text or "").strip()
            except Exception:
                pass

    return {
        "file": str(path),
        "type": "3mf",
        "bambu_3mf_version": bambu_3mf_version,
        "is_bambu_project": bool(has_project_cfg and has_model_cfg),
        "is_sliced_3mf": bool(gcode_files),
        "object_model_count": len(object_models),
        "gcode_files": gcode_files,
        "project_settings": project_summary,
        "slice_info": slice_info_summary,
        "gcode_audit": gcode_reports,
    }


def cmd_detect(_args: argparse.Namespace) -> int:
    cli = find_bambu_cli()
    out = {
        "found": cli is not None,
        "binary": cli,
        "install_hint_macos": "brew install --cask bambu-studio",
        "install_hint_linux": "Download Bambu Studio AppImage/Flatpak from https://github.com/bambulab/BambuStudio/releases",
    }
    print(json.dumps(out, indent=2))
    return 0 if cli else 1


def cmd_inspect(args: argparse.Namespace) -> int:
    path = args.file.resolve()
    if not path.is_file():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2
    ext = path.suffix.lower()
    if ext == ".3mf":
        report = inspect_3mf(path)
    elif ext == ".gcode":
        report = {"file": str(path), "type": "gcode", "gcode_audit": parse_gcode_text(path.read_text(encoding="utf-8", errors="replace"))}
    else:
        print(f"error: unsupported extension '{ext}' (expected .3mf or .gcode)", file=sys.stderr)
        return 2

    # Optional support-free assertion
    exit_code = 0
    if args.forbid_supports:
        audits = report.get("gcode_audit", {})
        if report["type"] == "gcode":
            audits = {"gcode": audits}
        for name, a in audits.items():
            if (a.get("support_toolpath_sections") or 0) > 0:
                report.setdefault("gate_failures", []).append(
                    f"supports_generated_in_{name}: {a['support_toolpath_sections']} support sections"
                )
                exit_code = 1

    print(json.dumps(report, indent=2))
    return exit_code


def cmd_slice(args: argparse.Namespace) -> int:
    cli = find_bambu_cli()
    if not cli:
        print(
            json.dumps(
                {
                    "error": "Bambu Studio CLI binary not found",
                    "install_hint_macos": "brew install --cask bambu-studio",
                    "env_override": "Set BAMBU_STUDIO_CLI=/path/to/BambuStudio",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    in_path = args.input.resolve()
    if not in_path.is_file():
        print(f"error: input not found: {in_path}", file=sys.stderr)
        return 2

    out_3mf = args.out.resolve() if args.out else in_path.with_name(f"{in_path.stem}.gcode.3mf")
    out_3mf.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="bambu_slice_") as tmpdir:
        cmd = [cli]
        if args.settings:
            cmd += ["--load-settings", args.settings]
        if args.filaments:
            cmd += ["--load-filaments", args.filaments]
        if args.orient:
            cmd += ["--orient"]
        if args.arrange is not None:
            cmd += ["--arrange", str(args.arrange)]
        cmd += [
            "--slice",
            str(args.plate),
            "--outputdir",
            tmpdir,
            "--export-3mf",
            str(out_3mf),
            "--debug",
            str(args.debug),
            str(in_path),
        ]

        proc = subprocess.run(cmd, capture_output=True, text=True)
        result: dict[str, Any] = {
            "command": cmd,
            "returncode": proc.returncode,
            "output_3mf": str(out_3mf),
            "stdout_tail": proc.stdout.splitlines()[-25:],
            "stderr_tail": proc.stderr.splitlines()[-25:],
        }
        if proc.returncode == 0 and out_3mf.is_file():
            result["audit"] = inspect_3mf(out_3mf)
            if args.forbid_supports:
                for name, a in result["audit"].get("gcode_audit", {}).items():
                    if (a.get("support_toolpath_sections") or 0) > 0:
                        result.setdefault("gate_failures", []).append(
                            f"supports_generated_in_{name}: {a['support_toolpath_sections']} support sections"
                        )
        print(json.dumps(result, indent=2))
        if proc.returncode != 0 or result.get("gate_failures"):
            return 1
        return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    path = args.file.resolve()
    if not path.is_file():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2
    encoded = urllib.parse.quote(str(path), safe="/:")
    connect_uri = f"bambu-connect://import-file?path={encoded}"
    out = {
        "file": str(path),
        "bambu_connect_uri": connect_uri,
        "macos_open_cmd": f'open -a BambuStudio "{path}"',
        "safety_note": "Opens file for human preview and print confirmation; never auto-starts a physical print.",
    }
    if args.open:
        if sys.platform == "darwin":
            subprocess.run(["open", "-a", "BambuStudio", str(path)], check=False)
            out["opened"] = True
        else:
            out["opened"] = False
            out["note"] = "--open is macOS-only; open the 3MF in Bambu Studio manually."
    print(json.dumps(out, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Bambu Studio CLI slicing, 3MF/G-code auditing, and safe handoff.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Locate Bambu Studio CLI binary")
    p_det.set_defaults(func=cmd_detect)

    p_ins = sub.add_parser("inspect", help="Audit a .3mf or .gcode file (stdlib-only)")
    p_ins.add_argument("file", type=Path)
    p_ins.add_argument("--forbid-supports", action="store_true", help="Exit 1 if any G-code support toolpaths were generated")
    p_ins.set_defaults(func=cmd_inspect)

    p_sl = sub.add_parser("slice", help="Slice headlessly with Bambu Studio CLI and audit output")
    p_sl.add_argument("input", type=Path, help="Input .3mf or .stl")
    p_sl.add_argument("-o", "--out", type=Path, default=None, help="Output sliced .gcode.3mf path")
    p_sl.add_argument("--settings", default=None, help='Full JSON settings "machine.json;process.json"')
    p_sl.add_argument("--filaments", default=None, help='Full filament JSON(s) "fil1.json;fil2.json"')
    p_sl.add_argument("--plate", type=int, default=0, help="Plate index (0 = all plates)")
    p_sl.add_argument("--orient", action="store_true", help="Pass --orient to Bambu Studio")
    p_sl.add_argument("--arrange", type=int, choices=[0, 1], default=None, help="Pass --arrange 0|1")
    p_sl.add_argument("--debug", type=int, default=2, help="Bambu Studio CLI debug level (0-5)")
    p_sl.add_argument("--forbid-supports", action="store_true", help="Fail gate if slicer generated support toolpaths")
    p_sl.set_defaults(func=cmd_slice)

    p_ho = sub.add_parser("handoff", help="Generate safe Bambu Studio / Bambu Connect handoff command")
    p_ho.add_argument("file", type=Path)
    p_ho.add_argument("--open", action="store_true", help="Open in Bambu Studio on macOS (does NOT start printing)")
    p_ho.set_defaults(func=cmd_handoff)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
