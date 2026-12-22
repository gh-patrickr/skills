#!/usr/bin/env python3
"""Deterministically fetch DreamHome listing facts & photos and flag likely floor plans.

Stdlib-only Python 3. Minimizes LLM token consumption by extracting structured
metadata and ranking candidate floor-plan photos before the agent opens any image.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path


def _fetch_bytes(url: str, timeout: int = 30) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "DreamHome-3D-Skill/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def parse_listing_url(listing_url: str) -> tuple[str, str, str]:
    u = urllib.parse.urlparse(listing_url.strip())
    m = re.search(r"/listing/([^/]+)/([^/?#]+)", u.path)
    if not m:
        raise ValueError(f"Expected DreamHome URL /listing/<portal>/<id>, got: {listing_url}")
    base = f"{u.scheme}://{u.netloc}"
    return base, m.group(1), m.group(2)


def _strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s)).strip()


def extract_listing_info(page_html: str, base_url: str, portal: str, listing_id: str) -> dict:
    # MiniJinja escapes '/' as '&#x2f;' in attribute values; unescape a copy for URL matching.
    unescaped_html = html.unescape(page_html)
    title_m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.S | re.I)
    title = _strip_tags(title_m.group(1)) if title_m else f"{portal}/{listing_id}"

    # Extract media/thumb URLs referenced in the gallery, preserving DreamHome's floor-plan signal (w=960)
    media_paths: list[str] = []
    floorplan_flagged: set[str] = set()
    seen = set()
    for m in re.finditer(r'src="/thumb/media/([^"?#]+)\?[^"]*w=960', unescaped_html):
        floorplan_flagged.add("/media/" + m.group(1))
    for m in re.finditer(r'(?:src|href)="(/media/[^"?#]+)"', unescaped_html):
        p = m.group(1)
        if p not in seen:
            seen.add(p)
            media_paths.append(p)
    # Also detect thumbnails if full media link isn't present
    if not media_paths:
        for m in re.finditer(r'src="/thumb/(?:media/)?([^"?#]+)"', unescaped_html):
            p = "/media/" + m.group(1)
            if p not in seen:
                seen.add(p)
                media_paths.append(p)

    # Extract key facts from table rows (<th>Key</th><td>Val</td>)
    facts: dict[str, str] = {}
    for m in re.finditer(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", page_html, re.S | re.I):
        k = re.sub(r"\s+", " ", _strip_tags(m.group(1)))
        v = re.sub(r"\s+", " ", _strip_tags(m.group(2)))
        if k and v and k not in facts:
            facts[k] = v[:300]

    # Extract description text block if present
    desc = ""
    dm = re.search(r'<div[^>]*class="[^"]*desc[^"]*"[^>]*>(.*?)</div>', page_html, re.S | re.I)
    if dm:
        desc = re.sub(r"\s+", " ", _strip_tags(dm.group(1)))[:4000]

    return {
        "base_url": base_url,
        "portal": portal,
        "listing_id": listing_id,
        "listing_url": f"{base_url}/listing/{portal}/{listing_id}",
        "title": title,
        "facts": facts,
        "description_excerpt": desc,
        "media_paths": media_paths,
        "floorplan_flagged": sorted(floorplan_flagged),
    }


def _score_floorplan_candidate(path: Path, source_path: str, floorplan_flagged: set[str], idx: int, total: int) -> int:
    """Cheap heuristic ranking likely floor-plan images without external deps."""
    score = 0
    if source_path in floorplan_flagged:
        score += 100
    low = path.name.lower()
    if any(k in low for k in ("rzut", "plan", "floor", "parter", "pietro", "kondygnac")):
        score += 50
    # Polish real-estate portals very frequently place floor plans in the last 1-4 photos
    if total >= 4 and idx >= total - 4:
        score += 15
    if path.suffix.lower() == ".png":
        score += 10
    if path.suffix.lower() == ".svg":
        score += 40
    return score


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch DreamHome listing facts and photos for 3D modeling.")
    ap.add_argument("listing_url", help="DreamHome listing URL (e.g. http://dreamhome-web:9000/listing/otodom/123)")
    ap.add_argument("--out", required=True, help="Output working directory")
    ap.add_argument("--max-photos", type=int, default=40, help="Max photos to download (default 40)")
    args = ap.parse_args()

    base_url, portal, listing_id = parse_listing_url(args.listing_url)
    out_dir = Path(args.out)
    photos_dir = out_dir / "photos"
    photos_dir.mkdir(parents=True, exist_ok=True)

    raw_html, _ = _fetch_bytes(f"{base_url}/listing/{portal}/{listing_id}")
    page_html = raw_html.decode("utf-8", errors="replace")
    info = extract_listing_info(page_html, base_url, portal, listing_id)

    downloaded: list[dict] = []
    media_paths = info["media_paths"][: max(1, args.max_photos)]
    flagged = set(info.get("floorplan_flagged") or [])
    total = len(media_paths)
    for idx, mp in enumerate(media_paths):
        ext = Path(mp).suffix.lower() or ".jpg"
        dest = photos_dir / f"photo_{idx + 1:02d}{ext}"
        try:
            data, _ = _fetch_bytes(f"{base_url}{mp}", timeout=20)
            dest.write_bytes(data)
            downloaded.append({
                "index": idx + 1,
                "path": str(dest),
                "source_path": mp,
                "bytes": len(data),
                "is_portal_floorplan": mp in flagged,
                "floorplan_score": _score_floorplan_candidate(dest, mp, flagged, idx, total),
            })
        except Exception as exc:
            downloaded.append({
                "index": idx + 1,
                "source_path": mp,
                "error": str(exc),
                "floorplan_score": -1,
            })

    ranked = sorted(
        [d for d in downloaded if "path" in d],
        key=lambda x: (-x["floorplan_score"], x["index"]),
    )
    info["photos"] = downloaded
    info["floorplan_candidates"] = ranked[:8]

    out_json = out_dir / "listing.json"
    out_json.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "listing_json": str(out_json),
        "title": info["title"],
        "photos_downloaded": sum(1 for d in downloaded if "path" in d),
        "top_floorplan_candidates": [c["path"] for c in ranked[:5]],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
