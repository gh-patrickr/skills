#!/usr/bin/env python3
"""Deterministically export BIMCraft 3D GLB, storey bands, room measurements, and
high-readability dimensioned SVG/PNG floor plans from any `.bimc` model.

Stdlib-only Python 3. Uses `bimcraft-cli` (and optional `rsvg-convert` for PNG previews).
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any


def _find_bimcraft_cli() -> str:
    for cand in (
        os.environ.get("BIMCRAFT_CLI", ""),
        shutil.which("bimcraft-cli") or "",
        "/usr/local/bin/bimcraft-cli",
        "/usr/local/share/bimcraft/bin/bimcraft-cli",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise FileNotFoundError("bimcraft-cli not found on PATH or /usr/local/bin/bimcraft-cli")


def _slug(text: str) -> str:
    norm = text.strip().replace("ł", "l").replace("Ł", "L")
    norm = unicodedata.normalize("NFKD", norm).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^a-zA-Z0-9]+", "_", norm.lower()).strip("_")
    return s or "floor"


def _run_bimcraft_script(cli: str, commands: list[str]) -> list[dict[str, Any]]:
    with tempfile.NamedTemporaryFile("w", suffix=".bimscr", delete=False, encoding="utf-8") as fh:
        fh.write("\n".join(commands) + "\n")
        scr = fh.name
    try:
        proc = subprocess.run(
            [cli, "run", "--script", scr],
            capture_output=True,
            text=True,
            env={**os.environ, "BIMCRAFT_NO_UPDATE_CHECK": "1"},
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"bimcraft-cli failed ({proc.returncode}): {proc.stderr[-1500:]}\n{proc.stdout[-1500:]}")
        out = []
        for ln in proc.stdout.splitlines():
            s = ln.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    out.append(json.loads(s))
                except Exception:
                    pass
        return out
    finally:
        try:
            os.unlink(scr)
        except OSError:
            pass


def _ray_hits_segment(
    px: float, py: float, dx: float, dy: float, x1: float, y1: float, x2: float, y2: float
) -> float | None:
    """Return distance t > 0 where ray (px,py)+t*(dx,dy) hits segment (x1,y1)-(x2,y2)."""
    sx, sy = x2 - x1, y2 - y1
    denom = dx * sy - dy * sx
    if abs(denom) < 1e-9:
        return None
    qpx, qpy = x1 - px, y1 - py
    t = (qpx * sy - qpy * sx) / denom
    u = (qpx * dy - qpy * dx) / denom
    if t > 1.0 and -0.02 <= u <= 1.02:
        return t
    return None


def _estimate_room_wl_m(room: dict[str, Any], level_walls: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    """Compute clear interior W x L (m) by casting orthogonal rays from room point
    to room-bounding walls, falling back to perimeter/area rectangle solution."""
    pt = room.get("point")
    area_m2 = float(room.get("area_m2") or 0.0)
    perim_m = float(room.get("perimeter_m") or 0.0)

    ray_w = None
    ray_h = None
    if isinstance(pt, list) and len(pt) == 2 and level_walls:
        px, py = float(pt[0]), float(pt[1])
        hits = {}
        for name, (dx, dy) in [("e", (1.0, 0.0)), ("w", (-1.0, 0.0)), ("n", (0.0, 1.0)), ("s", (0.0, -1.0))]:
            best = None
            for w in level_walls:
                if not w.get("room_bounding", True):
                    continue
                s = w.get("start")
                e = w.get("end")
                if not (isinstance(s, list) and isinstance(e, list)):
                    continue
                t = _ray_hits_segment(px, py, dx, dy, float(s[0]), float(s[1]), float(e[0]), float(e[1]))
                if t is not None:
                    thick = float(w.get("thickness") or 0.0)
                    clear = max(0.0, t - thick * 0.5)
                    if best is None or clear < best:
                        best = clear
            hits[name] = best
        if hits["e"] is not None and hits["w"] is not None:
            ray_w = (hits["e"] + hits["w"]) / 1000.0
        if hits["n"] is not None and hits["s"] is not None:
            ray_h = (hits["n"] + hits["s"]) / 1000.0

    # Validate ray dimensions against room area (if within 35% of rectangular area, trust ray-cast)
    if ray_w and ray_h and ray_w > 0.4 and ray_h > 0.4:
        if area_m2 <= 0.1 or 0.55 <= (ray_w * ray_h) / area_m2 <= 1.65:
            return round(ray_w, 2), round(ray_h, 2)

    # Fallback: exact rectangle from area A and perimeter P: w + l = P/2, w * l = A
    if area_m2 > 0.2 and perim_m > 1.0:
        half_p = perim_m * 0.5
        disc = half_p * half_p - 4.0 * area_m2
        if disc >= 0.0:
            root = math.sqrt(disc)
            l_val = (half_p + root) * 0.5
            w_val = (half_p - root) * 0.5
            if w_val > 0.3 and l_val > 0.3:
                return round(l_val, 2), round(w_val, 2)
    if ray_w and ray_h:
        return round(ray_w, 2), round(ray_h, 2)
    return None, None


def _render_dimensioned_svg(
    project_name: str,
    level_name: str,
    elevation_mm: float,
    walls: list[dict[str, Any]],
    doors: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    rooms_enriched: list[dict[str, Any]],
    out_svg: Path,
) -> None:
    """Render an ultra-readable, print-crisp dimensioned architectural SVG floor plan."""
    xs: list[float] = []
    ys: list[float] = []
    for w in walls:
        for end_k in ("start", "end"):
            pt = w.get(end_k)
            if isinstance(pt, list) and len(pt) == 2:
                xs.append(float(pt[0]))
                ys.append(float(pt[1]))
    for r in rooms_enriched:
        pt = r.get("point")
        if isinstance(pt, list) and len(pt) == 2:
            xs.append(float(pt[0]))
            ys.append(float(pt[1]))

    if not xs or not ys:
        return

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(1000.0, max_x - min_x)
    span_y = max(1000.0, max_y - min_y)

    # Target crisp 1600px wide drawing with generous margins for exterior dimension chains & header/footer
    target_draw_w = 1320.0
    target_draw_h = 920.0
    scale = min(target_draw_w / span_x, target_draw_h / span_y)

    margin_l = 120.0
    margin_r = 90.0
    margin_t = 135.0
    draw_w = span_x * scale
    draw_h = span_y * scale

    # Room schedule footer height
    cols = 3
    sched_rows = math.ceil(len(rooms_enriched) / cols) if rooms_enriched else 0
    footer_h = (60.0 + sched_rows * 26.0) if sched_rows else 50.0
    svg_w = int(round(margin_l + draw_w + margin_r))
    svg_h = int(round(margin_t + draw_h + 75.0 + footer_h))

    def tx(x_mm: float) -> float:
        return margin_l + (x_mm - min_x) * scale

    def ty(y_mm: float) -> float:
        # Flip Y because architectural +Y is North (up), SVG +Y is down
        return margin_t + (max_y - y_mm) * scale

    total_area = sum(float(r.get("area_m2") or 0.0) for r in rooms_enriched)
    elev_m = elevation_mm / 1000.0
    elev_str = f"+{elev_m:.2f} m" if elev_m >= 0 else f"{elev_m:.2f} m"

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_w}" height="{svg_h}" viewBox="0 0 {svg_w} {svg_h}">',
        "<style>",
        "  .bg { fill: #ffffff; }",
        "  .hdr-title { font: 700 22px system-ui, -apple-system, sans-serif; fill: #0f172a; }",
        "  .hdr-sub { font: 600 14px system-ui, -apple-system, sans-serif; fill: #475569; }",
        "  .dim-line { stroke: #334155; stroke-width: 1.4; }",
        "  .dim-ext { stroke: #94a3b8; stroke-width: 1; stroke-dasharray: 4 3; }",
        "  .dim-txt { font: 700 14px system-ui, -apple-system, sans-serif; fill: #0f172a; }",
        "  .wall-ext { stroke: #1e293b; stroke-linecap: square; }",
        "  .wall-int { stroke: #334155; stroke-linecap: square; }",
        "  .win-frame { stroke: #0284c7; stroke-linecap: butt; }",
        "  .win-glass { stroke: #e0f2fe; stroke-linecap: butt; }",
        "  .door-gap { stroke: #ffffff; stroke-linecap: butt; }",
        "  .door-leaf { stroke: #b45309; stroke-width: 2.2; fill: none; }",
        "  .door-arc { stroke: #d97706; stroke-width: 1.2; stroke-dasharray: 4 3; fill: none; }",
        "  .rm-box { fill: rgba(255,255,255,0.92); stroke: #cbd5e1; stroke-width: 1.2; }",
        "  .rm-name { font: 700 14px system-ui, -apple-system, sans-serif; fill: #0f172a; }",
        "  .rm-area { font: 800 14px system-ui, -apple-system, sans-serif; fill: #1d4ed8; }",
        "  .rm-dims { font: 700 12.5px system-ui, -apple-system, sans-serif; fill: #334155; }",
        "  .sched-hdr { font: 700 13px system-ui, -apple-system, sans-serif; fill: #0f172a; }",
        "  .sched-row { font: 500 12.5px system-ui, -apple-system, sans-serif; fill: #1e293b; }",
        "</style>",
        f'<rect class="bg" width="{svg_w}" height="{svg_h}"/>',
        # Header bar
        f'<rect x="0" y="0" width="{svg_w}" height="68" fill="#f8fafc"/>',
        f'<line x1="0" y1="68" x2="{svg_w}" y2="68" stroke="#cbd5e1" stroke-width="1.5"/>',
        f'<text x="28" y="32" class="hdr-title">{html.escape(level_name)} — Dimensioned Floor Plan</text>',
        f'<text x="28" y="54" class="hdr-sub">{html.escape(project_name)}  ·  Elevation {elev_str}  ·  {len(rooms_enriched)} rooms  ·  Total {total_area:.2f} m²</text>',
        # North arrow in header right
        f'<g transform="translate({svg_w - 58}, 34)">',
        '  <circle cx="0" cy="0" r="18" fill="#ffffff" stroke="#334155" stroke-width="1.4"/>',
        '  <polygon points="0,-13 5,6 0,2 -5,6" fill="#0f172a"/>',
        '  <text x="0" y="-21" text-anchor="middle" font-family="system-ui,sans-serif" font-size="11" font-weight="700" fill="#0f172a">N</text>',
        "</g>",
    ]

    # Subtle 1m background grid inside footprint bounding box
    parts.append('<g opacity="0.28">')
    gx = math.ceil(min_x / 1000.0) * 1000.0
    while gx <= max_x:
        xpx = tx(gx)
        parts.append(f'<line x1="{xpx:.1f}" y1="{margin_t:.1f}" x2="{xpx:.1f}" y2="{margin_t + draw_h:.1f}" stroke="#cbd5e1" stroke-width="0.8"/>')
        gx += 1000.0
    gy = math.ceil(min_y / 1000.0) * 1000.0
    while gy <= max_y:
        ypx = ty(gy)
        parts.append(f'<line x1="{margin_l:.1f}" y1="{ypx:.1f}" x2="{margin_l + draw_w:.1f}" y2="{ypx:.1f}" stroke="#cbd5e1" stroke-width="0.8"/>')
        gy += 1000.0
    parts.append("</g>")

    # Exterior overall dimensions (top & left)
    top_dim_y = margin_t - 34.0
    left_dim_x = margin_l - 42.0
    parts.append(f'<line class="dim-ext" x1="{margin_l:.1f}" y1="{top_dim_y - 8:.1f}" x2="{margin_l:.1f}" y2="{margin_t:.1f}"/>')
    parts.append(f'<line class="dim-ext" x1="{margin_l + draw_w:.1f}" y1="{top_dim_y - 8:.1f}" x2="{margin_l + draw_w:.1f}" y2="{margin_t:.1f}"/>')
    parts.append(f'<line class="dim-line" x1="{margin_l:.1f}" y1="{top_dim_y:.1f}" x2="{margin_l + draw_w:.1f}" y2="{top_dim_y:.1f}"/>')
    parts.append(f'<line class="dim-line" x1="{margin_l - 5:.1f}" y1="{top_dim_y + 5:.1f}" x2="{margin_l + 5:.1f}" y2="{top_dim_y - 5:.1f}"/>')
    parts.append(f'<line class="dim-line" x1="{margin_l + draw_w - 5:.1f}" y1="{top_dim_y + 5:.1f}" x2="{margin_l + draw_w + 5:.1f}" y2="{top_dim_y - 5:.1f}"/>')
    parts.append(f'<text class="dim-txt" x="{margin_l + draw_w * 0.5:.1f}" y="{top_dim_y - 8:.1f}" text-anchor="middle">{span_x / 1000.0:.2f} m</text>')

    parts.append(f'<line class="dim-ext" x1="{left_dim_x - 8:.1f}" y1="{margin_t:.1f}" x2="{margin_l:.1f}" y2="{margin_t:.1f}"/>')
    parts.append(f'<line class="dim-ext" x1="{left_dim_x - 8:.1f}" y1="{margin_t + draw_h:.1f}" x2="{margin_l:.1f}" y2="{margin_t + draw_h:.1f}"/>')
    parts.append(f'<line class="dim-line" x1="{left_dim_x:.1f}" y1="{margin_t:.1f}" x2="{left_dim_x:.1f}" y2="{margin_t + draw_h:.1f}"/>')
    parts.append(f'<line class="dim-line" x1="{left_dim_x - 5:.1f}" y1="{margin_t + 5:.1f}" x2="{left_dim_x + 5:.1f}" y2="{margin_t - 5:.1f}"/>')
    parts.append(f'<line class="dim-line" x1="{left_dim_x - 5:.1f}" y1="{margin_t + draw_h + 5:.1f}" x2="{left_dim_x + 5:.1f}" y2="{margin_t + draw_h - 5:.1f}"/>')
    parts.append(f'<text class="dim-txt" transform="translate({left_dim_x - 10:.1f},{margin_t + draw_h * 0.5:.1f}) rotate(-90)" text-anchor="middle">{span_y / 1000.0:.2f} m</text>')

    # Draw walls (thicker exterior walls first, interior partitions on top)
    wmap = {w.get("guid"): w for w in walls if w.get("guid")}
    for w in walls:
        s = w.get("start")
        e = w.get("end")
        if not (isinstance(s, list) and isinstance(e, list)):
            continue
        thick_mm = float(w.get("thickness") or 120.0)
        sw = max(2.2, thick_mm * scale)
        cls = "wall-ext" if thick_mm >= 220.0 else "wall-int"
        parts.append(
            f'<line class="{cls}" x1="{tx(s[0]):.1f}" y1="{ty(s[1]):.1f}" '
            f'x2="{tx(e[0]):.1f}" y2="{ty(e[1]):.1f}" stroke-width="{sw:.2f}"/>'
        )

    # Draw windows
    for win in windows:
        at = win.get("at")
        w = wmap.get(win.get("host"))
        if not (isinstance(at, list) and w):
            continue
        s, e = w["start"], w["end"]
        L = math.hypot(e[0] - s[0], e[1] - s[1])
        if L < 1.0:
            continue
        ux, uy = (e[0] - s[0]) / L, (e[1] - s[1]) / L
        hw = float(win.get("width") or 1200.0) * 0.5
        ax, ay = float(at[0]) - hw * ux, float(at[1]) - hw * uy
        bx, by = float(at[0]) + hw * ux, float(at[1]) + hw * uy
        sw = max(4.5, float(w.get("thickness") or 240.0) * scale)
        parts.append(
            f'<line class="win-frame" x1="{tx(ax):.1f}" y1="{ty(ay):.1f}" x2="{tx(bx):.1f}" y2="{ty(by):.1f}" stroke-width="{sw + 1.0:.2f}"/>'
        )
        parts.append(
            f'<line class="win-glass" x1="{tx(ax):.1f}" y1="{ty(ay):.1f}" x2="{tx(bx):.1f}" y2="{ty(by):.1f}" stroke-width="{max(2.0, sw * 0.45):.2f}"/>'
        )

    # Draw doors with swing arcs
    for d in doors:
        at = d.get("at")
        w = wmap.get(d.get("host"))
        if not (isinstance(at, list) and w):
            continue
        s, e = w["start"], w["end"]
        L = math.hypot(e[0] - s[0], e[1] - s[1])
        if L < 1.0:
            continue
        ux, uy = (e[0] - s[0]) / L, (e[1] - s[1]) / L
        vx, vy = -uy, ux
        if d.get("flip_hand"):
            ux, uy = -ux, -uy
        if d.get("flip_facing"):
            vx, vy = -vx, -vy
        dw = float(d.get("width") or 900.0)
        hw = dw * 0.5
        ax, ay = float(at[0]) - hw * ux, float(at[1]) - hw * uy
        bx, by = float(at[0]) + hw * ux, float(at[1]) + hw * uy
        sw = max(4.0, float(w.get("thickness") or 120.0) * scale + 1.5)
        parts.append(
            f'<line class="door-gap" x1="{tx(ax):.1f}" y1="{ty(ay):.1f}" x2="{tx(bx):.1f}" y2="{ty(by):.1f}" stroke-width="{sw:.2f}"/>'
        )
        if d.get("operation", "swing") == "swing":
            leaf = dw * 0.92
            hx, hy = ax, ay
            ox, oy = hx + leaf * vx, hy + leaf * vy
            r_px = leaf * scale
            parts.append(
                f'<line class="door-leaf" x1="{tx(hx):.1f}" y1="{ty(hy):.1f}" x2="{tx(ox):.1f}" y2="{ty(oy):.1f}"/>'
            )
            # Determine sweep flag in SVG space
            # Cross product of (bx-hx, by-hy) and (ox-hx, oy-hy) in SVG coords (y inverted)
            v1x, v1y = tx(bx) - tx(hx), ty(by) - ty(hy)
            v2x, v2y = tx(ox) - tx(hx), ty(oy) - ty(hy)
            sweep = 1 if (v1x * v2y - v1y * v2x) > 0 else 0
            parts.append(
                f'<path class="door-arc" d="M {tx(bx):.1f} {ty(by):.1f} A {r_px:.1f} {r_px:.1f} 0 0 {sweep} {tx(ox):.1f} {ty(oy):.1f}"/>'
            )
        else:
            parts.append(
                f'<line class="door-leaf" stroke-dasharray="6 3" x1="{tx(ax):.1f}" y1="{ty(ay):.1f}" x2="{tx(bx):.1f}" y2="{ty(by):.1f}"/>'
            )

    # High-readability room callout pills (with gentle collision nudging)
    placed_boxes: list[tuple[float, float, float, float]] = []
    for r in rooms_enriched:
        pt = r.get("point")
        if not (isinstance(pt, list) and len(pt) == 2):
            continue
        cx, cy = tx(float(pt[0])), ty(float(pt[1]))
        name_txt = str(r.get("name") or "Room")
        num_txt = str(r.get("number") or "")
        label = f"{num_txt} {name_txt}".strip() if num_txt else name_txt
        if len(label) > 24:
            label = label[:23] + "…"
        area_txt = f"{float(r.get('area_m2') or 0.0):.1f} m²"
        wm, lm = r.get("width_m"), r.get("length_m")
        dims_txt = f"{wm:.2f} × {lm:.2f} m" if (wm is not None and lm is not None) else ""

        box_w = max(108.0, min(210.0, max(len(label) * 7.6, len(dims_txt) * 7.2) + 20.0))
        box_h = 54.0 if dims_txt else 38.0

        # Simple collision nudge if another pill overlaps
        for _ in range(8):
            x0, y0 = cx - box_w * 0.5, cy - box_h * 0.5
            x1, y1 = cx + box_w * 0.5, cy + box_h * 0.5
            overlap = any(not (x1 < bx0 or x0 > bx1 or y1 < by0 or y0 > by1) for bx0, by0, bx1, by1 in placed_boxes)
            if not overlap:
                break
            cy += box_h * 0.55

        x0, y0 = cx - box_w * 0.5, cy - box_h * 0.5
        placed_boxes.append((x0, y0, x0 + box_w, y0 + box_h))
        parts.append(f'<rect class="rm-box" x="{x0:.1f}" y="{y0:.1f}" width="{box_w:.1f}" height="{box_h:.1f}" rx="7"/>')
        parts.append(f'<text class="rm-name" x="{cx:.1f}" y="{y0 + 17:.1f}" text-anchor="middle">{html.escape(label)}</text>')
        if dims_txt:
            parts.append(f'<text class="rm-area" x="{cx:.1f}" y="{y0 + 34:.1f}" text-anchor="middle">{area_txt}</text>')
            parts.append(f'<text class="rm-dims" x="{cx:.1f}" y="{y0 + 49:.1f}" text-anchor="middle">{dims_txt}</text>')
        else:
            parts.append(f'<text class="rm-area" x="{cx:.1f}" y="{y0 + 33:.1f}" text-anchor="middle">{area_txt}</text>')

    # Scale bar below drawing
    sb_y = margin_t + draw_h + 36.0
    bar_m = 5.0 if span_x >= 8000 else 2.0
    bar_px = bar_m * 1000.0 * scale
    parts.append(f'<line x1="{margin_l:.1f}" y1="{sb_y:.1f}" x2="{margin_l + bar_px:.1f}" y2="{sb_y:.1f}" stroke="#0f172a" stroke-width="3"/>')
    parts.append(f'<line x1="{margin_l:.1f}" y1="{sb_y - 5:.1f}" x2="{margin_l:.1f}" y2="{sb_y + 5:.1f}" stroke="#0f172a" stroke-width="2"/>')
    parts.append(f'<line x1="{margin_l + bar_px:.1f}" y1="{sb_y - 5:.1f}" x2="{margin_l + bar_px:.1f}" y2="{sb_y + 5:.1f}" stroke="#0f172a" stroke-width="2"/>')
    parts.append(f'<text class="dim-txt" x="{margin_l + bar_px + 10:.1f}" y="{sb_y + 5:.1f}">{bar_m:.0f} m scale</text>')

    # Room measurements schedule footer
    if rooms_enriched:
        fy = margin_t + draw_h + 66.0
        parts.append(f'<rect x="20" y="{fy:.1f}" width="{svg_w - 40}" height="{footer_h - 14:.1f}" rx="8" fill="#f8fafc" stroke="#cbd5e1" stroke-width="1"/>')
        parts.append(f'<text class="sched-hdr" x="34" y="{fy + 22:.1f}">Room Measurements ({level_name} · Total {total_area:.2f} m²)</text>')
        col_w = (svg_w - 68.0) / cols
        for idx, r in enumerate(rooms_enriched):
            c = idx % cols
            row_i = idx // cols
            rx = 34.0 + c * col_w
            ry = fy + 46.0 + row_i * 26.0
            num = f"{r['number']} " if r.get("number") else ""
            wm, lm = r.get("width_m"), r.get("length_m")
            wl = f" ({wm:.2f} × {lm:.2f} m)" if (wm is not None and lm is not None) else ""
            txt = f"{num}{r['name']}: {float(r['area_m2']):.2f} m²{wl}"
            parts.append(f'<text class="sched-row" x="{rx:.1f}" y="{ry:.1f}">{html.escape(txt)}</text>')

    parts.append("</svg>")
    out_svg.write_text("\n".join(parts) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Export GLB, floor bands, room measurements, and dimensioned SVGs from a .bimc model.")
    ap.add_argument("model_bimc", help="Path to BIMCraft .bimc model")
    ap.add_argument("--out", required=True, help="Output directory for exported artifacts")
    ap.add_argument("--no-png", action="store_true", help="Skip rsvg-convert PNG rasterization")
    args = ap.parse_args()

    cli = _find_bimcraft_cli()
    model_path = Path(args.model_bimc).resolve()
    if not model_path.is_file():
        print(f"Model not found: {model_path}", file=sys.stderr)
        return 1

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) Export whole_house.glb + sheets.pdf (if sheets exist) + copy model.bimc
    glb_path = out_dir / "whole_house.glb"
    subprocess.run(
        [cli, "convert", str(model_path), str(glb_path)],
        check=True,
        env={**os.environ, "BIMCRAFT_NO_UPDATE_CHECK": "1"},
    )
    if model_path != out_dir / "model.bimc":
        shutil.copy2(model_path, out_dir / "model.bimc")

    # 2) Query full structured model data in one deterministic bimcraft-cli run
    responses = _run_bimcraft_script(
        cli,
        [
            f'open {{"path": {json.dumps(str(model_path))}}}',
            'inspect {"brief": true}',
            'elements {"category": "level"}',
            'elements {"category": "room"}',
            'elements {"category": "wall"}',
            'elements {"category": "door"}',
            'elements {"category": "window"}',
            'clash {"a": ["door"], "b": ["wall", "component"]}',
        ],
    )
    insp = responses[1]
    levels_el = responses[2].get("elements", [])
    rooms_el = responses[3].get("elements", [])
    walls_el = responses[4].get("elements", [])
    doors_el = responses[5].get("elements", [])
    windows_el = responses[6].get("elements", [])
    clash_res = responses[7] if len(responses) > 7 else {}

    project_name = str(insp.get("name") or model_path.stem)
    levels_sorted = sorted(levels_el, key=lambda lv: float(lv.get("elevation") or 0.0))

    # Build floor elevation bands (metres) for the interactive Three.js per-floor viewer
    floors_meta: list[dict[str, Any]] = []
    all_rooms_flat: list[dict[str, Any]] = []
    exported_plans: list[dict[str, Any]] = []
    rsvg = shutil.which("rsvg-convert")

    for i, lv in enumerate(levels_sorted):
        lv_guid = lv.get("guid")
        lv_name = str(lv.get("name") or f"Level {i + 1}")
        elev_mm = float(lv.get("elevation") or 0.0)
        lv_walls = [w for w in walls_el if w.get("level") == lv_guid]
        lv_doors = [d for d in doors_el if d.get("level") == lv_guid]
        lv_windows = [w for w in windows_el if w.get("level") == lv_guid]
        lv_rooms = [r for r in rooms_el if r.get("level") == lv_guid]

        if not lv_rooms and not lv_walls:
            continue

        # Next level's elevation defines storey top; fallback to max wall height or 3000 mm
        if i + 1 < len(levels_sorted):
            next_elev = levels_sorted[i + 1].get("elevation")
            top_mm = float(next_elev) if next_elev is not None else (elev_mm + 3000.0)
        else:
            max_wh = max((float(w.get("height") or 0.0) for w in lv_walls), default=3000.0)
            top_mm = elev_mm + max(2400.0, min(4200.0, max_wh))

        y_min = round(elev_mm / 1000.0, 3)
        y_max = round(top_mm / 1000.0, 3)
        cut_top = round(max(y_min + 1.0, y_max - 0.30), 3)

        # Enrich rooms with ray-cast interior W x L measurements
        rooms_enriched: list[dict[str, Any]] = []
        for r in sorted(lv_rooms, key=lambda x: (str(x.get("number") or ""), str(x.get("name") or ""))):
            wm, lm = _estimate_room_wl_m(r, lv_walls)
            rec = {
                "floor": lv_name,
                "number": str(r.get("number") or ""),
                "name": str(r.get("name") or "Room"),
                "width_m": wm,
                "length_m": lm,
                "area_m2": round(float(r.get("area_m2") or 0.0), 2),
                "enclosed": bool(r.get("enclosed", True)),
                "point": r.get("point"),
            }
            rooms_enriched.append(rec)
            all_rooms_flat.append({k: v for k, v in rec.items() if k not in ("point", "enclosed")})

        # Only include habitable/built storeys in floor-switcher pills (skip bare roof parapets with 0 rooms if rooms exist elsewhere)
        if lv_rooms or not rooms_el:
            floors_meta.append({
                "name": lv_name,
                "y_min": y_min,
                "y_max": y_max,
                "cut_top": cut_top,
                "floor_order": i,
                "rooms_count": len(rooms_enriched),
                "area_m2": round(sum(r["area_m2"] for r in rooms_enriched), 2),
            })

            svg_name = f"floor_{i:02d}_{_slug(lv_name)}.svg"
            svg_path = out_dir / svg_name
            _render_dimensioned_svg(
                project_name,
                lv_name,
                elev_mm,
                lv_walls,
                lv_doors,
                lv_windows,
                rooms_enriched,
                svg_path,
            )
            png_path = None
            if rsvg and not args.no_png:
                png_path = out_dir / svg_name.replace(".svg", ".png")
                subprocess.run([rsvg, "-w", "1600", str(svg_path), "-o", str(png_path)], check=False)
            exported_plans.append({
                "floor_label": lv_name,
                "floor_order": i,
                "svg": str(svg_path),
                "png": str(png_path) if png_path and png_path.is_file() else None,
                "rooms": len(rooms_enriched),
                "area_m2": round(sum(r["area_m2"] for r in rooms_enriched), 2),
            })

    (out_dir / "floors.json").write_text(json.dumps(floors_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out_dir / "rooms.json").write_text(json.dumps(all_rooms_flat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    clashes = clash_res.get("clashes", []) if isinstance(clash_res, dict) else []
    qa = {
        "project_name": project_name,
        "warnings": insp.get("warnings", []),
        "counts": insp.get("counts", {}),
        "floors": floors_meta,
        "rooms_total": len(all_rooms_flat),
        "total_area_m2": round(sum(r["area_m2"] for r in all_rooms_flat), 2),
        "native_clash_count": len(clashes),
        "plans": exported_plans,
        "glb": str(glb_path),
        "glb_bytes": glb_path.stat().st_size if glb_path.is_file() else 0,
    }
    (out_dir / "qa_report.json").write_text(json.dumps(qa, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(qa, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
