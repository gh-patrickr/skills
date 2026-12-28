#!/usr/bin/env python3
"""Polish Cadastral & Aerial Plot Locator CLI (stdlib-only).

Subcommands:
  inspect-url  Fetch a property listing URL (local DreamHome or generic HTML),
               extract plot/house attributes, follow grouped duplicate offers on
               the same host, and download listing photos.
  search       Query official Polish EGiB WFS (Warsaw BGiK GeoServer WFS or
               nationwide GUGiK UslugaZbiorcza WFS) for parcels matching a plot
               area, cross-reference buildings & address points, and render a
               visual SVG (+PNG when a converter is installed) candidate grid.
  ortho        Download GUGiK High-Resolution aerial orthophotos for candidate
               parcels (or a free --lat/--lon area), overlay official EGiB
               parcel/building boundaries and EMUiA address numbers, compose a
               single labelled contact sheet, and optionally query GUGiK RCN.
  auto         One-shot fast path: inspect-url + fingerprint + area search with
               automatic tolerance/radius widening + scoring + RCN leads +
               ortho sheet + summary.json/report.md.
  parcel-info  Full dossier for one ID_DZIALKI (area, buildings, attached
               neighbours, address, WGS84 point, RCN sales, ready update cmd).
  around       Parcels + buildings + addresses around a WGS84 point (table/JSON).
  street       Warsaw address points on a street with their parcels/buildings.
  buildings    Building-first sweep (floors / footprint range) + ortho sheet.
  rcn          GUGiK RCN notarised transactions near a point, with area matching.
  update-dreamhome  POST a high-confidence exact pin + trace comment
               (lat/lon/address/building are auto-resolved from --parcel-id).
  api          Print the stable Python helper API (do not guess function names).
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

USER_AGENT = "find-the-plot/1.0 (Polish EGiB geospatial helper)"
WARSAW_WFS_URL = "https://wms2.um.warszawa.pl/geoserver/wfs/wfs"
GUGIK_EGIB_WFS_URL = (
    "https://mapy.geoportal.gov.pl/wss/service/PZGIK/EGIB/WFS/UslugaZbiorcza"
)
GUGIK_ORTO_HIRES_WMS = (
    "https://mapy.geoportal.gov.pl/wss/service/PZGIK/ORTO/WMS/HighResolution"
)
GUGIK_ORTO_STD_WMS = (
    "https://mapy.geoportal.gov.pl/wss/service/PZGIK/ORTO/WMS/StandardResolution"
)
GUGIK_RCN_WFS_URL = "https://mapy.geoportal.gov.pl/wss/service/rcn"
GUGIK_ULDK_URL = "https://uldk.gugik.gov.pl/"

# Verified against Warsaw BGiK WFS (wfs:dzialki)
WARSAW_DISTRICTS: dict[str, tuple[str, str]] = {
    "bemowo": ("146502_8", "Dzielnica Bemowo"),
    "bialoleka": ("146503_8", "Dzielnica Białołęka"),
    "bielany": ("146504_8", "Dzielnica Bielany"),
    "mokotow": ("146505_8", "Dzielnica Mokotów"),
    "ochota": ("146506_8", "Dzielnica Ochota"),
    "praga-poludnie": ("146507_8", "Dzielnica Praga-Południe"),
    "praga poludnie": ("146507_8", "Dzielnica Praga-Południe"),
    "praga-polnoc": ("146508_8", "Dzielnica Praga-Północ"),
    "praga polnoc": ("146508_8", "Dzielnica Praga-Północ"),
    "rembertow": ("146509_8", "Dzielnica Rembertów"),
    "srodmiescie": ("146510_8", "Dzielnica Śródmieście"),
    "targowek": ("146511_8", "Dzielnica Targówek"),
    "ursus": ("146512_8", "Dzielnica Ursus"),
    "ursynow": ("146513_8", "Dzielnica Ursynów"),
    "wawer": ("146514_8", "Dzielnica Wawer"),
    "wesola": ("146515_8", "Dzielnica Wesoła"),
    "wilanow": ("146516_8", "Dzielnica Wilanów"),
    "wlochy": ("146517_8", "Dzielnica Włochy"),
    "wola": ("146518_8", "Dzielnica Wola"),
    "zoliborz": ("146519_8", "Dzielnica Żoliborz"),
}

# GRS80 ellipsoid constants (used by EPSG:2178 PUWG 2000/7 and EPSG:2180 PUWG 1992)
_GRS80_A = 6378137.0
_GRS80_F = 1.0 / 298.257222101
_GRS80_E2 = 2.0 * _GRS80_F - _GRS80_F * _GRS80_F
_GRS80_EP2 = _GRS80_E2 / (1.0 - _GRS80_E2)


def normalize_ascii(text: str) -> str:
    """Fold Polish diacritics (including ł/Ł) to lowercase ASCII."""
    trans = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")
    folded = text.translate(trans)
    norm = unicodedata.normalize("NFKD", folded)
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower().strip()


def resolve_warsaw_teryt(district: str) -> str:
    """Resolve a Warsaw district name or TERYT prefix to its 1465XX_8 prefix."""
    raw = district.strip()
    if re.fullmatch(r"1465\d{2}_8", raw):
        return raw
    key = normalize_ascii(raw)
    key = re.sub(r"^dzielnica\s+", "", key)
    if key in WARSAW_DISTRICTS:
        return WARSAW_DISTRICTS[key][0]
    raise ValueError(
        f"Unknown Warsaw district {district!r}. Known: "
        + ", ".join(sorted({v[1] for v in WARSAW_DISTRICTS.values()}))
    )


def _tm_forward(
    lat_deg: float, lon_deg: float, lon0_deg: float, k0: float, fe: float, fn: float
) -> tuple[float, float]:
    """Transverse Mercator forward projection on GRS80 (returns Easting, Northing)."""
    a = _GRS80_A
    e2 = _GRS80_E2
    ep2 = _GRS80_EP2
    phi = math.radians(lat_deg)
    lam = math.radians(lon_deg)
    lam0 = math.radians(lon0_deg)

    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    tan_phi = math.tan(phi)

    n_val = a / math.sqrt(1.0 - e2 * sin_phi * sin_phi)
    t_val = tan_phi * tan_phi
    c_val = ep2 * cos_phi * cos_phi
    a_val = cos_phi * (lam - lam0)

    e4 = e2 * e2
    e6 = e4 * e2
    m_val = a * (
        (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * phi
        - (3.0 * e2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * phi)
        + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * phi)
        - (35.0 * e6 / 3072.0) * math.sin(6.0 * phi)
    )

    easting = fe + k0 * n_val * (
        a_val
        + (1.0 - t_val + c_val) * (a_val**3) / 6.0
        + (5.0 - 18.0 * t_val + t_val * t_val + 72.0 * c_val - 58.0 * ep2)
        * (a_val**5)
        / 120.0
    )
    northing = fn + k0 * (
        m_val
        + n_val
        * tan_phi
        * (
            (a_val**2) / 2.0
            + (5.0 - t_val + 9.0 * c_val + 4.0 * c_val * c_val) * (a_val**4) / 24.0
            + (61.0 - 58.0 * t_val + t_val * t_val + 600.0 * c_val - 330.0 * ep2)
            * (a_val**6)
            / 720.0
        )
    )
    return easting, northing


def _tm_inverse(
    easting: float, northing: float, lon0_deg: float, k0: float, fe: float, fn: float
) -> tuple[float, float]:
    """Transverse Mercator inverse projection on GRS80 (returns lat_deg, lon_deg)."""
    a = _GRS80_A
    e2 = _GRS80_E2
    ep2 = _GRS80_EP2
    e4 = e2 * e2
    e6 = e4 * e2
    e1 = (1.0 - math.sqrt(1.0 - e2)) / (1.0 + math.sqrt(1.0 - e2))

    x = easting - fe
    y = northing - fn
    m_val = y / k0
    mu = m_val / (a * (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0))

    phi1 = (
        mu
        + (3.0 * e1 / 2.0 - 27.0 * (e1**3) / 32.0) * math.sin(2.0 * mu)
        + (21.0 * e1 * e1 / 16.0 - 55.0 * (e1**4) / 32.0) * math.sin(4.0 * mu)
        + (151.0 * (e1**3) / 96.0) * math.sin(6.0 * mu)
        + (1097.0 * (e1**4) / 512.0) * math.sin(8.0 * mu)
    )

    sin_p1 = math.sin(phi1)
    cos_p1 = math.cos(phi1)
    tan_p1 = math.tan(phi1)
    c1 = ep2 * cos_p1 * cos_p1
    t1 = tan_p1 * tan_p1
    n1 = a / math.sqrt(1.0 - e2 * sin_p1 * sin_p1)
    r1 = a * (1.0 - e2) / ((1.0 - e2 * sin_p1 * sin_p1) ** 1.5)
    d_val = x / (n1 * k0)

    lat = phi1 - (n1 * tan_p1 / r1) * (
        (d_val**2) / 2.0
        - (5.0 + 3.0 * t1 + 10.0 * c1 - 4.0 * c1 * c1 - 9.0 * ep2) * (d_val**4) / 24.0
        + (61.0 + 90.0 * t1 + 298.0 * c1 + 45.0 * t1 * t1 - 252.0 * ep2 - 3.0 * c1 * c1)
        * (d_val**6)
        / 720.0
    )
    lon = math.radians(lon0_deg) + (
        d_val
        - (1.0 + 2.0 * t1 + c1) * (d_val**3) / 6.0
        + (5.0 - 2.0 * c1 + 28.0 * t1 - 3.0 * c1 * c1 + 8.0 * ep2 + 24.0 * t1 * t1)
        * (d_val**5)
        / 120.0
    ) / cos_p1
    return math.degrees(lat), math.degrees(lon)


def wgs84_to_2178(lat: float, lon: float) -> tuple[float, float]:
    """Convert WGS84 (lat, lon) to EPSG:2178 PUWG 2000 zone 7 (Easting, Northing)."""
    return _tm_forward(lat, lon, lon0_deg=21.0, k0=0.999923, fe=7500000.0, fn=0.0)


def epsg2178_to_wgs84(easting: float, northing: float) -> tuple[float, float]:
    """Convert EPSG:2178 (Easting, Northing) to WGS84 (lat, lon)."""
    return _tm_inverse(easting, northing, lon0_deg=21.0, k0=0.999923, fe=7500000.0, fn=0.0)


def wgs84_to_2180(lat: float, lon: float) -> tuple[float, float]:
    """Convert WGS84 (lat, lon) to EPSG:2180 PUWG 1992 (Easting, Northing)."""
    return _tm_forward(lat, lon, lon0_deg=19.0, k0=0.9993, fe=500000.0, fn=-5300000.0)


def epsg2180_to_wgs84(easting: float, northing: float) -> tuple[float, float]:
    """Convert EPSG:2180 (Easting, Northing) to WGS84 (lat, lon)."""
    return _tm_inverse(easting, northing, lon0_deg=19.0, k0=0.9993, fe=500000.0, fn=-5300000.0)


def ring_area(ring: list[list[float]]) -> float:
    """Compute unsigned polygon ring area via Shoelace formula."""
    if len(ring) < 3:
        return 0.0
    acc = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def multipolygon_area(coords: list[Any]) -> float:
    """Compute area of a GeoJSON MultiPolygon (outer rings minus interior holes)."""
    total = 0.0
    for poly in coords:
        for idx, ring in enumerate(poly):
            a = ring_area(ring)
            total += a if idx == 0 else -a
    return total


def geometry_to_multipolygon(geom: dict[str, Any]) -> list[Any]:
    """Normalize GeoJSON Polygon or MultiPolygon coordinates to MultiPolygon shape."""
    gtype = geom.get("type")
    coords = geom.get("coordinates", [])
    if gtype == "Polygon":
        return [coords]
    if gtype == "MultiPolygon":
        return coords
    raise ValueError(f"Unsupported geometry type: {gtype}")


def coords_bbox(mp_coords: list[Any]) -> tuple[float, float, float, float]:
    xs = [pt[0] for poly in mp_coords for ring in poly for pt in ring]
    ys = [pt[1] for poly in mp_coords for ring in poly for pt in ring]
    return min(xs), min(ys), max(xs), max(ys)


def ring_centroid(ring: list[list[float]]) -> tuple[float, float]:
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    if not pts:
        return 0.0, 0.0
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def point_in_ring(x: float, y: float, ring: list[list[float]]) -> bool:
    """Ray-casting point-in-polygon test."""
    inside = False
    n = len(ring)
    if n < 3:
        return False
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        if (y1 > y) != (y2 > y):
            x_int = (x2 - x1) * (y - y1) / (y2 - y1) + x1
            if x < x_int:
                inside = not inside
    return inside


def point_in_multipolygon(x: float, y: float, mp_coords: list[Any]) -> bool:
    for poly in mp_coords:
        if poly and point_in_ring(x, y, poly[0]):
            in_hole = any(point_in_ring(x, y, hole) for hole in poly[1:])
            if not in_hole:
                return True
    return False


def arc_score(mp_coords: list[Any]) -> int:
    """Count consecutive short edges forming curved bays/turrets in a building ring."""
    if not mp_coords or not mp_coords[0] or not mp_coords[0][0]:
        return 0
    ring = mp_coords[0][0]
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    n = len(pts)
    if n < 4:
        return 0
    edges: list[tuple[float, float]] = []
    for i in range(n):
        dx = pts[(i + 1) % n][0] - pts[i][0]
        dy = pts[(i + 1) % n][1] - pts[i][1]
        edges.append((math.hypot(dx, dy), math.atan2(dy, dx)))
    score = 0
    for i in range(n):
        l1, a1 = edges[i]
        l2, a2 = edges[(i + 1) % n]
        da = abs((a2 - a1 + math.pi) % (2.0 * math.pi) - math.pi)
        if l1 < 3.0 and l2 < 3.0 and 0.08 < da < 1.1:
            score += 1
    return score


def build_warsaw_parcel_cql(
    area_m2: float,
    tol_m2: float,
    teryt_prefix: str | None = None,
    bbox_2178: tuple[float, float, float, float] | None = None,
) -> str:
    """Build a GeoServer ECQL filter for Warsaw BGiK wfs:dzialki."""
    lo = max(1.0, area_m2 - tol_m2)
    hi = area_m2 + tol_m2
    clauses = [f"area(GEOMETRY) BETWEEN {lo:.2f} AND {hi:.2f}"]
    if teryt_prefix:
        clauses.insert(0, f"ID_DZIALKI LIKE '{teryt_prefix}.%'")
    if bbox_2178:
        minx, miny, maxx, maxy = bbox_2178
        clauses.insert(
            0, f"BBOX(GEOMETRY,{minx:.2f},{miny:.2f},{maxx:.2f},{maxy:.2f},'EPSG:2178')"
        )
    return " AND ".join(clauses)


def http_get_bytes(url: str, timeout: int = 30, retries: int = 3) -> tuple[bytes, str]:
    """GET with retries/backoff for flaky GUGiK endpoints (HTTP 5xx incl. 559, timeouts)."""
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as err:
            last_exc = err
            if err.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
            last_exc = err
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1) ** 2)
    assert last_exc is not None
    raise last_exc


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def http_post_form(
    url: str,
    fields: dict[str, str],
    timeout: int = 30,
) -> tuple[int, str, str]:
    """POST application/x-www-form-urlencoded data without following redirects.

    DreamHome listing action endpoints respond with HTTP 303 See Other and a
    flash message query parameter in the Location header.
    """
    encoded = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Location", ""), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        if 300 <= err.code < 400:
            return err.code, err.headers.get("Location", ""), ""
        raise


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters between two WGS84 coordinates."""
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def extract_dreamhome_exact_pin(html_text: str) -> dict[str, Any]:
    """Extract existing human exact pin coordinates and map link from a DreamHome listing page."""
    lat_m = re.search(r"const\s+exactLat\s*=\s*(-?\d+(?:\.\d+)?)\s*;", html_text)
    lon_m = re.search(r"const\s+exactLon\s*=\s*(-?\d+(?:\.\d+)?)\s*;", html_text)
    old_lat = float(lat_m.group(1)) if lat_m else None
    old_lon = float(lon_m.group(1)) if lon_m else None

    old_link: str | None = None
    # The exact-location editor textarea holds the saved Google/Apple/Waze/OSM link.
    loc_form = re.search(
        r'action="[^"]*/location"[\s\S]{0,4000}?</form>', html_text, re.IGNORECASE
    )
    if loc_form:
        ta_m = re.search(
            r'<textarea[^>]*name="location"[^>]*>([\s\S]*?)</textarea>',
            loc_form.group(0),
            re.IGNORECASE,
        )
        if ta_m:
            candidate = html.unescape(ta_m.group(1)).strip()
            if candidate:
                old_link = candidate
    if not old_link and old_lat is not None and old_lon is not None:
        old_link = f"https://www.google.com/maps/search/?api=1&query={old_lat:.6f},{old_lon:.6f}"

    return {"lat": old_lat, "lon": old_lon, "link": old_link}


def format_token_usage_line(token_usage: dict[str, Any] | None) -> str | None:
    """Format cached/uncached input and output token counts for a DreamHome comment."""
    if not token_usage:
        return None
    cached = token_usage.get("cached_input_tokens")
    uncached = token_usage.get("uncached_input_tokens")
    output = token_usage.get("output_tokens")
    if cached is None and uncached is None and output is None:
        return None
    parts = [
        f"cached input {int(cached):,}" if cached is not None else "cached input n/a",
        f"uncached input {int(uncached):,}" if uncached is not None else "uncached input n/a",
        f"output {int(output):,}" if output is not None else "output n/a",
    ]
    meta: list[str] = []
    turns = token_usage.get("turns")
    if isinstance(turns, int) and not isinstance(turns, bool) and turns > 0:
        unit = "turn" if turns == 1 else "turns"
        meta.append(f"{turns} {unit}")
    model = str(token_usage.get("model") or "").strip()
    if model:
        meta.append(model)
    suffix = f" ({', '.join(meta)})" if meta else ""
    return f"Tokens: {' | '.join(parts)}{suffix}"


def build_dreamhome_update_payloads(
    *,
    lat: float,
    lon: float,
    address: str,
    parcel_id: str,
    conversation_id: str,
    confidence: str,
    building_id: str | None = None,
    summary: str | None = None,
    existing_pin: dict[str, Any] | None = None,
    preserve_threshold_m: float = 50.0,
    token_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build DreamHome /location and /comment POST payloads with safety rules."""
    conf_norm = confidence.strip().lower().replace("_", "-").replace(" ", "-")
    if conf_norm not in {"high", "very-high"}:
        raise ValueError(
            f"Refusing to update DreamHome exact pin with confidence={confidence!r}; "
            "only 'high' or 'very-high' confidence updates are permitted."
        )

    gmaps_url = f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"
    geoportal_url = f"https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel={parcel_id}"
    conv_link = (
        conversation_id
        if conversation_id.startswith("conversation://")
        else f"conversation://{conversation_id}"
    )

    note_parts = [f"Antigravity ({conf_norm})", f"parcel {parcel_id}"]
    if building_id:
        note_parts.append(f"building {building_id}")
    note_parts.append(conv_link)
    if summary:
        note_parts.append(summary.strip())
    note_text = " | ".join(note_parts)

    # IMPORTANT: Omit `location` so DreamHome's resolve_human_location takes the
    # explicit `lat` + `lon` branch (source=coords, precision=10m) and persists
    # `address`, `google_maps_url`, and `note` together without geocoding drift.
    location_fields = {
        "lat": f"{lat:.6f}",
        "lon": f"{lon:.6f}",
        "address": address.strip(),
        "google_maps_url": gmaps_url,
        "note": note_text,
        "use_exact": "1",
    }

    preserved_old_pin = False
    old_dist_m: float | None = None
    comment_lines = [
        f"Antigravity exact location verified ({conf_norm} confidence): {address.strip()}",
        f"Parcel: {parcel_id}" + (f" | Building: {building_id}" if building_id else ""),
        f"Geoportal: {geoportal_url}",
        f"Google Maps: {gmaps_url}",
        f"Trace: {conv_link}",
    ]
    tok_line = format_token_usage_line(token_usage)
    if tok_line:
        comment_lines.append(tok_line)
    if summary:
        comment_lines.append(f"Evidence: {summary.strip()}")

    if existing_pin and existing_pin.get("lat") is not None and existing_pin.get("lon") is not None:
        old_dist_m = haversine_m(
            float(existing_pin["lat"]), float(existing_pin["lon"]), lat, lon
        )
        if old_dist_m >= preserve_threshold_m:
            old_link = existing_pin.get("link") or (
                f"https://www.google.com/maps/search/?api=1&query="
                f"{float(existing_pin['lat']):.6f},{float(existing_pin['lon']):.6f}"
            )
            comment_lines.append(f"from Antigravity, comment: old exact link {old_link}")
            preserved_old_pin = True

    comment_fields = {
        "author": "Antigravity",
        "body": "\n".join(comment_lines),
    }

    return {
        "location_fields": location_fields,
        "comment_fields": comment_fields,
        "preserved_old_pin": preserved_old_pin,
        "old_dist_m": round(old_dist_m, 1) if old_dist_m is not None else None,
        "token_usage": token_usage,
    }


def warsaw_wfs_query(
    type_name: str,
    cql_filter: str,
    srs_name: str = "EPSG:2178",
    count: int | None = None,
    max_features: int | None = None,
    **_ignored: Any,
) -> dict[str, Any]:
    """Query Warsaw BGiK WFS; returns the GeoJSON FeatureCollection dict.

    type_name: wfs:dzialki | wfs:budynki | wfs:punkty_adresowe (geometry column SHAPE).
    """
    if count is None and max_features is not None:
        count = max_features
    if not type_name.startswith("wfs:"):
        type_name = "wfs:" + type_name
    params: dict[str, str] = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeNames": type_name,
        "outputFormat": "application/json",
        "srsName": srs_name,
        "CQL_FILTER": cql_filter,
    }
    if count is not None:
        params["count"] = str(count)
    url = WARSAW_WFS_URL + "?" + urllib.parse.urlencode(params)
    try:
        raw, _ = http_get_bytes(url, timeout=40)
    except urllib.error.HTTPError as err:
        # Warsaw GeoServer throws HTTP 400 when `count` is combined with ECQL area() / large results.
        if err.code == 400 and "count" in params:
            params.pop("count")
            url = WARSAW_WFS_URL + "?" + urllib.parse.urlencode(params)
            raw, _ = http_get_bytes(url, timeout=40)
        else:
            raise
    return json.loads(raw.decode("utf-8"))


def parse_gml_poslist(pos_text: str, swap_xy: bool = True) -> list[list[float]]:
    """Parse a GML posList string into [[E, N], ...].

    WFS 2.0.0 GML 3.2 in urn:ogc:def:crs:EPSG::2180 emits Northing Easting pairs,
    so swap_xy=True converts them into standard (Easting, Northing).
    """
    nums = [float(tok) for tok in pos_text.split()]
    pts: list[list[float]] = []
    for i in range(0, len(nums) - 1, 2):
        a, b = nums[i], nums[i + 1]
        pts.append([b, a] if swap_xy else [a, b])
    return pts


def parse_gugik_egib_gml(xml_bytes: bytes, feature_tag: str) -> list[dict[str, Any]]:
    """Parse GUGiK UslugaZbiorcza WFS 2.0.0 GML 3.2 into GeoJSON-like features."""
    root = ET.fromstring(xml_bytes)
    features: list[dict[str, Any]] = []
    for elem in root.iter():
        if not elem.tag.endswith("}" + feature_tag) and elem.tag != feature_tag:
            continue
        props: dict[str, Any] = {}
        rings: list[list[list[float]]] = []
        for child in elem:
            local = child.tag.split("}", 1)[-1]
            if local == "geom":
                for pl in child.iter():
                    if pl.tag.endswith("}posList") or pl.tag == "posList":
                        if pl.text and pl.text.strip():
                            rings.append(parse_gml_poslist(pl.text, swap_xy=True))
            else:
                props[local] = (child.text or "").strip() or None
        if not rings:
            continue
        features.append(
            {
                "type": "Feature",
                "properties": props,
                "geometry": {"type": "MultiPolygon", "coordinates": [rings]},
            }
        )
    return features


def gugik_egib_wfs_tile(
    type_name: str,
    bbox_2180: tuple[float, float, float, float],
) -> list[dict[str, Any]]:
    """Fetch ms:dzialki or ms:budynki from GUGiK UslugaZbiorcza for an EPSG:2180 tile."""
    min_e, min_n, max_e, max_n = bbox_2180
    params = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeNames": type_name,
        # WFS 2.0.0 with urn:ogc:def:crs:EPSG::2180 takes Northing, Easting order
        "BBOX": f"{min_n:.2f},{min_e:.2f},{max_n:.2f},{max_e:.2f},urn:ogc:def:crs:EPSG::2180",
    }
    url = GUGIK_EGIB_WFS_URL + "?" + urllib.parse.urlencode(params)
    raw, _ = http_get_bytes(url, timeout=45)
    tag = type_name.split(":", 1)[-1]
    return parse_gugik_egib_gml(raw, tag)


def parse_listing_html(raw_html: str, page_url: str = "") -> dict[str, Any]:
    """Extract key property signals, grouped links, and photo URLs from listing HTML."""
    title_m = re.search(r"<title>(.*?)</title>", raw_html, re.S | re.I)
    title = html.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip() if title_m else ""

    # DreamHome JS coordinate constants or generic JSON-LD / meta lat/lon
    lat = lon = None
    m_lat = re.search(r"const\s+(?:exactLat|inferredLat)\s*=\s*(-?\d+\.\d+)", raw_html)
    m_lon = re.search(r"const\s+(?:exactLon|inferredLon)\s*=\s*(-?\d+\.\d+)", raw_html)
    m_ilat = re.search(r"const\s+inferredLat\s*=\s*(-?\d+\.\d+)", raw_html)
    m_ilon = re.search(r"const\s+inferredLon\s*=\s*(-?\d+\.\d+)", raw_html)
    inferred = (float(m_ilat.group(1)), float(m_ilon.group(1))) if m_ilat and m_ilon else (None, None)
    if m_lat and m_lon:
        lat, lon = float(m_lat.group(1)), float(m_lon.group(1))
    else:
        m_jlat = re.search(r'"latitude"\s*:\s*"?(-?\d+\.\d+)"?', raw_html)
        m_jlon = re.search(r'"longitude"\s*:\s*"?(-?\d+\.\d+)"?', raw_html)
        if m_jlat and m_jlon:
            lat, lon = float(m_jlat.group(1)), float(m_jlon.group(1))

    plain = re.sub(r"<style[^>]*>.*?</style>", " ", raw_html, flags=re.S | re.I)
    plain = re.sub(r"<script[^>]*>.*?</script>", " ", plain, flags=re.S | re.I)
    plain = re.sub(r"<[^>]+>", "\n", plain)
    plain = html.unescape(plain)
    compact = re.sub(r"\s+", " ", plain)

    plot_m2 = None
    for pat in (
        r"plot\s+(\d+(?:[.,]\d+)?)\s*m[²2]",
        r"Plot\s*/\s*Garden\s*Area\s+(\d+(?:[.,]\d+)?)\s*m[²2]",
        r"(?:powierzchnia\s+działki|działka)\s*[:\-]?\s*(\d+(?:[.,]\d+)?)\s*(?:m[²2]|mkw)",
    ):
        m = re.search(pat, compact, re.I)
        if m:
            plot_m2 = float(m.group(1).replace(",", "."))
            break

    usable_m2 = None
    for pat in (
        r"Usable\s*/\s*Total\s*Area\s+(\d+(?:[.,]\d+)?)\s*m[²2]",
        r"(\d+(?:[.,]\d+)?)\s*(?:m[²2]|mkw)",
    ):
        m = re.search(pat, compact, re.I)
        if m:
            usable_m2 = float(m.group(1).replace(",", "."))
            break

    # Area/street clues extracted by DreamHome if present
    areas: list[str] = []
    streets: list[str] = []
    m_areas = re.search(r"Areas:\s*\[([^\]]*)\]", compact)
    if m_areas:
        areas = re.findall(r"'([^']+)'", m_areas.group(1))
    m_streets = re.search(r"Streets:\s*\[([^\]]*)\]", compact)
    if m_streets:
        streets = re.findall(r"'([^']+)'", m_streets.group(1))

    # Grouped DreamHome offers
    grouped_paths: list[str] = []
    for href in re.findall(r'href="(/listing/[^"?#]+)', raw_html):
        clean_href = html.unescape(href)
        if clean_href not in grouped_paths:
            grouped_paths.append(clean_href)

    # Photo URLs (+ kind: DreamHome tags floor plans with alt="Floor plan N")
    photos: list[str] = []
    photo_kinds: list[str] = []
    for tag in re.findall(r"<img\b[^>]*>", raw_html, re.I):
        m_src = re.search(r'\ssrc="([^"]+)"', tag, re.I)
        if not m_src:
            continue
        clean_src = html.unescape(m_src.group(1))
        if any(skip in clean_src.lower() for skip in ("favicon", "logo", "icon", ".svg")):
            continue
        if page_url:
            clean_src = urllib.parse.urljoin(page_url, clean_src)
        if clean_src in photos:
            continue
        m_alt = re.search(r'\salt="([^"]*)"', tag, re.I)
        alt = html.unescape(m_alt.group(1)).lower() if m_alt else ""
        is_plan = any(k in alt for k in ("floor plan", "rzut", "plan"))
        photos.append(clean_src)
        photo_kinds.append("floorplan" if is_plan else "photo")

    # Polish description (full original section when DreamHome renders it)
    desc = ""
    idx = plain.find("Opis (Polish original)")
    if idx != -1:
        end = plain.find("English translation", idx)
        chunk = plain[idx + len("Opis (Polish original)") : (end if end != -1 else idx + 6000)]
        desc = re.sub(r"\s+", " ", chunk).strip()
    else:
        desc = compact[:3000]

    # Sanity-check header plot area against Polish description (catches portal typos like 41900 vs 419 m2)
    desc_plot_m2 = None
    for pat in (
        r"(?:powierzchnia\s+działki|działk[ai])\s*[:\-]?\s*(?:o\s+powierzchni\s+(?:ok\.?\s*)?)?(\d+(?:[.,]\d+)?)\s*(?:m[²2]|mkw)",
        r"\bplot(?:\s+area)?\s*[:\-]?\s*(\d+(?:[.,]\d+)?)\s*m[²2]",
    ):
        m_dp = re.search(pat, desc, re.I)
        if m_dp:
            val = float(m_dp.group(1).replace(",", "."))
            if 50.0 <= val <= 50_000.0:
                desc_plot_m2 = val
                break
    plot_typo_repaired = None
    if desc_plot_m2 is not None and (
        plot_m2 is None
        or plot_m2 > 10_000.0
        or plot_m2 < 60.0
        or (plot_m2 > 5000.0 and abs(plot_m2 / 100.0 - desc_plot_m2) < 1.5)
    ):
        if plot_m2 is not None and plot_m2 != desc_plot_m2:
            plot_typo_repaired = (plot_m2, desc_plot_m2)
        plot_m2 = desc_plot_m2

    existing_pin = extract_dreamhome_exact_pin(raw_html)
    prior = extract_prior_antigravity_result(raw_html)

    return {
        "url": page_url,
        "title": title,
        "plot_area_m2": plot_m2,
        "plot_typo_repaired": plot_typo_repaired,
        "usable_area_m2": usable_m2,
        "lat": lat,
        "lon": lon,
        "inferred_lat": inferred[0],
        "inferred_lon": inferred[1],
        "areas": areas,
        "streets": streets,
        "grouped_paths": grouped_paths,
        "photos": photos,
        "photo_kinds": photo_kinds,
        "description_excerpt": desc[:1200],
        "description": desc[:6000],
        "existing_exact_pin": existing_pin,
        "prior_antigravity": prior,
    }


def extract_prior_antigravity_result(raw_html: str) -> dict[str, Any] | None:
    """Find an earlier 'Antigravity exact location verified' comment on a DreamHome page."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw_html))
    m = re.search(
        r"Antigravity exact location verified \(([\w\- ]+) confidence\):\s*([^\n]+?)\s+Parcel:\s*([0-9_./A-Za-z\-]+)"
        r"(?:\s*\|\s*Building:\s*([0-9_./A-Za-z\-]+))?",
        text,
    )
    if not m:
        return None
    conv = re.search(r"conversation://([0-9a-f\-]{36})", text[m.start() : m.start() + 3000])
    return {
        "confidence": m.group(1).strip(),
        "address": re.sub(r"\s+", " ", m.group(2)).strip(),
        "parcel_id": m.group(3),
        "building_id": m.group(4),
        "conversation": conv.group(1) if conv else None,
    }


# ---------------------------------------------------------------------------
# Listing fingerprint (deterministic text cues -> structured filters)
# ---------------------------------------------------------------------------

# Warsaw neighbourhoods / osiedla -> district key (WARSAW_DISTRICTS)
WARSAW_NEIGHBOURHOODS: dict[str, str] = {
    "zawady": "wilanow", "powsin": "wilanow", "powsinek": "wilanow", "kepa zawadowska": "wilanow",
    "blonia wilanowskie": "wilanow", "stary wilanow": "wilanow", "wilanow krolewski": "wilanow",
    "wilanow niski": "wilanow", "wilanow wysoki": "wilanow", "miasteczko wilanow": "wilanow",
    "wolica": "wilanow",
    "kabaty": "ursynow", "natolin": "ursynow", "pyry": "ursynow", "grabow": "ursynow",
    "jeziorki": "ursynow", "dabrowka": "ursynow", "imielin": "ursynow", "stoklosy": "ursynow",
    "skarpa powsinska": "ursynow", "wyczolki": "ursynow", "krasnowola": "ursynow", "moczydlo": "ursynow",
    "wolka weglowa": "bielany",
    "sadyba": "mokotow", "sluzew": "mokotow", "stegny": "mokotow", "siekierki": "mokotow",
    "czerniakow": "mokotow", "sielce": "mokotow", "ksawerow": "mokotow", "wierzbno": "mokotow",
    "sluzewiec": "mokotow", "augustowka": "mokotow", "krolikarnia": "mokotow",
    "anin": "wawer", "miedzylesie": "wawer", "radosc": "wawer", "falenica": "wawer",
    "marysin wawerski": "wawer", "miedzeszyn": "wawer", "sadul": "wawer", "zerzen": "wawer",
    "aleksandrow": "wawer", "saska kepa": "praga-poludnie", "goclaw": "praga-poludnie", "grochow": "praga-poludnie",
    "mlociny": "bielany", "wawrzyszew": "bielany", "chomiczowka": "bielany", "radiowo": "bielany",
    "wrzeciono": "bielany", "marymont": "bielany",
    "tarchomin": "bialoleka", "choszczowka": "bialoleka", "nowodwory": "bialoleka",
    "grodzisk": "bialoleka", "henrykow": "bialoleka", "kobialka": "bialoleka",
    "jelonki": "bemowo", "chrzanow": "bemowo", "boernerowo": "bemowo", "groty": "bemowo",
    "stara milosna": "wesola", "grzybowa": "wesola",
    "okecie": "wlochy", "salomea": "wlochy", "rakow": "wlochy", "opacz": "wlochy",
    "skorosze": "ursus", "golabki": "ursus", "szamoty": "ursus", "niedzwiadek": "ursus",
    "zacisze": "targowek", "brodno": "targowek", "elsnerow": "targowek",
    "szczesliwice": "ochota", "rakowiec": "ochota", "sady zoliborskie": "zoliborz",
}

_FEATURE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "pool": ("basen",),
    "roof_terrace": ("taras na dachu", "taras dachowy"),
    "solar": ("fotowolta", "panele sloneczne", "panele pv", " pv "),
    "double_garage": ("garaz dwustanowiskowy", "garaz 2-stanowiskowy", "garaz na 2"),
    "garage": ("garaz",),
    "basement": ("piwnica", "podpiwniczen", "kondygnacja podziemna"),
    "attic": ("poddasze",),
    "flat_roof": ("plaski dach", "dach plaski", "stropodach"),
    "gated_estate": ("osiedle zamkniete", "ogrodzonym osiedlu", "strzezone"),
    "corner_plot": ("narozn",),
    "forest": ("przy lesie", "las ", "lasu"),
    "sauna": ("sauna",),
}


_STREET_STOPWORDS: set[str] = {
    "dom", "blizniak", "segment", "willa", "mieszkanie", "apartament", "rezydencja", "lokal",
    "wilanow", "zawady", "powsin", "powsinek", "mokotow", "ursynow", "wawer", "warszawa",
    "kabaty", "sadyba", "pyry", "natolin", "siekierki", "stegny", "bemowo", "bielany",
    "bialoleka", "wesola", "wlochy", "ursus", "ochota", "wola", "zoliborz", "targowek",
    "rembertow", "srodmiescie", "praga", "sprzedaz", "wynajem", "najem", "nowy", "nowoczesny",
    "komfortowy", "piekny", "luksusowy", "przestronny", "rodzinny", "gotowy", "idealny",
    "na", "do", "przy", "blisko", "okolice", "okolicy", "cichy", "cichej", "spokojnej",
    "osiedle", "osiedlu", "name", "number", "street", "adres", "ulica",
}


def _clean_street_mention(raw: str) -> str | None:
    """Trim trailing listing/district words from a street regex capture."""
    words = raw.strip().split()
    while words and normalize_ascii(words[-1]) in _STREET_STOPWORDS:
        words.pop()
    while words and normalize_ascii(words[0]) in _STREET_STOPWORDS:
        words.pop(0)
    cleaned = " ".join(words).strip(" ,.;:-/()")
    if len(cleaned) < 3 or normalize_ascii(cleaned) in _STREET_STOPWORDS:
        return None
    return cleaned


_WARSAW_SUBURBS: tuple[str, ...] = (
    "konstancin", "kepa oborska", "piaseczno", "jozefoslaw", "julianow", "mysiadlo",
    "lady", "raszyn", "dawidy", "lesznowola", "stara iwiczna", "nowa iwiczna", "zalesie",
    "lomianki", "izabelin", "stare babice", "ozarow", "pruszkow", "michalowice",
    "marki", "zabki", "zielonka", "kobylka", "sulejowek", "jozefow", "otwock", "wiazowna",
)


def extract_listing_fingerprint(text: str) -> dict[str, Any]:
    """Derive structured search filters from listing title + description text (PL/EN)."""
    norm = " " + normalize_ascii(text) + " "
    ptype = "unknown"
    if re.search(r"blizniak|blizniacz|semi-detached|polblizniak", norm):
        ptype = "semi-detached"
    elif re.search(r"szeregow|segment|terraced|townhouse|szeregowiec", norm):
        ptype = "terraced"
    elif re.search(r"wolnostoj|detached|wolno stoj", norm):
        ptype = "detached"

    has_attic = "poddasze" in norm
    has_upper = bool(re.search(r"\bi pietr|\bpietro\b|pierwsze pietro|first floor|1st floor|\bpietrze\b", norm))
    has_second = bool(re.search(r"\bii pietr|drugie pietro|second floor|2nd floor", norm))

    storeys: int | None = None
    if (
        re.search(r"\bdom\s+parterowy\b|\bparterowy\s+dom\b|\bjednokondygnac|\bbungalow\b", norm)
        and not has_upper
        and not has_second
        and not has_attic
    ):
        storeys = 1
    levels = 0
    if re.search(r"\bparter\b|ground floor", norm):
        levels = 1
    if has_upper:
        levels = max(levels, 2)
    if has_second:
        levels = max(levels, 3)
    if has_attic and levels in (0, 1):
        levels = 2
    m_kond = re.search(
        r"\b(?:(?<!na\s)([1-4])\s*kondygnacj\w*(?!\s+podziemn)|([2-4])\s*poziom\w*)\b", norm
    )
    if storeys is None and m_kond:
        storeys = int(m_kond.group(1) or m_kond.group(2))
    if storeys is None and levels:
        storeys = levels

    year = None
    m_year = re.search(r"(?:rok budowy|wybudowan\w*|zrealizowan\w*|built)\D{0,25}((?:19|20)\d{2})", norm)
    if m_year:
        year = int(m_year.group(1))

    feats = [k for k, kws in _FEATURE_KEYWORDS.items() if any(kw in norm for kw in kws)]
    if "double_garage" in feats and "garage" in feats:
        feats.remove("garage")

    streets: list[str] = []
    seen_sk: set[str] = set()
    for m in re.finditer(
        r"\b(?:ul\.|ulicy|ulica|al\.|alei|aleja)\s+"
        r"([A-ZŁŚŻŹĆŃÓĘĄ][\wąćęłńóśźżĄĆĘŁŃÓŚŹŻ\-]+(?:\s+[A-ZŁŚŻŹĆŃÓĘĄ][\wąćęłńóśźż\-]+){0,2})",
        text,
    ):
        cleaned = _clean_street_mention(m.group(1))
        if not cleaned:
            continue
        sk = _street_key(cleaned)
        if sk and sk not in seen_sk:
            seen_sk.add(sk)
            streets.append(cleaned)
    estates = []
    for m in re.finditer(r"[Oo]siedl\w*\s+[\"„“]([^\"”“]{3,40})[\"”“]", text):
        if m.group(1) not in estates:
            estates.append(m.group(1))

    district = None
    for key, (_teryt, _name) in WARSAW_DISTRICTS.items():
        if re.search(r"\b" + re.escape(key.replace("-", " ")) + r"\b", norm.replace("-", " ")):
            district = key
            break
    neighbourhood = None
    for key, dist in WARSAW_NEIGHBOURHOODS.items():
        if re.search(r"\b" + re.escape(key) + r"\b", norm):
            neighbourhood = key
            district = district or dist
            break

    suburb = None
    for sub in _WARSAW_SUBURBS:
        if re.search(r"\b" + re.escape(sub) + r"\b", norm):
            suburb = sub
            break

    usable_2dec = re.findall(r"\b(\d{2,3}[.,]\d{2})\s*(?:m[²2]|mkw)", text)
    is_offplan = bool(
        re.search(
            r"stan\s+dewelopersk|w\s+budowie|oddanie\s+(?:w\s+|do\s+)?202[6-9]|planowane\s+oddanie|"
            r"termin\s+realizacji|rynek\s+pierwotny|etap\s+(?:[ivx]+|\d)|inwestycj[aei]\s+[a-z]",
            norm,
        )
        or (usable_2dec and re.search(r"\b(?:inwestycj|deweloper|osiedl|domow|etap)\w*", norm))
    )

    return {
        "property_type": ptype,
        "storeys_est": storeys,
        "has_attic": has_attic,
        "is_offplan": is_offplan,
        "usable_2dec": usable_2dec[:4],
        "year_built": year,
        "features": feats,
        "street_mentions": streets[:8],
        "estate_names": estates[:4],
        "warsaw_district": district,
        "neighbourhood": neighbourhood,
        "suburb_commune": suburb,
        "is_rental": bool(re.search(r"wynaj|for rent|najem|rent\b", norm)),
    }


def _image_mime(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def build_contact_sheet(
    image_paths: list[Path], out_svg: Path, cols: int = 6, tile: int = 260, title: str = ""
) -> Path | None:
    """Compose many photos into ONE labelled PNG so the agent reads 1 image instead of N.

    Only JPEG/PNG are embedded (rsvg-convert in the BACKEND has no WebP loader); others are
    listed in the footer. Returns the PNG path (or SVG path when no rasterizer exists).
    """
    items: list[tuple[str, str, str]] = []
    skipped: list[str] = []
    for p in image_paths:
        try:
            data = p.read_bytes()
        except OSError:
            continue
        mime = _image_mime(data)
        if mime not in ("image/jpeg", "image/png"):
            skipped.append(p.name)
            continue
        items.append((p.stem, mime, base64.b64encode(data).decode("ascii")))
    if not items:
        return None
    cols = max(1, min(cols, len(items)))
    rows = math.ceil(len(items) / cols)
    th = int(tile * 0.75)
    head = 28 if title else 0
    foot = 22 if skipped else 0
    w, h = cols * tile, rows * (th + 18) + head + foot
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
        f'<rect width="{w}" height="{h}" fill="#111"/>',
    ]
    if title:
        parts.append(
            f'<text x="8" y="20" fill="#fff" font-family="sans-serif" font-size="16" '
            f'font-weight="bold">{html.escape(title)}</text>'
        )
    for i, (stem, mime, b64) in enumerate(items):
        r, c = divmod(i, cols)
        x, y = c * tile, head + r * (th + 18)
        uri = f"data:{mime};base64,{b64}"
        parts.append(
            f'<image x="{x+2}" y="{y+16}" width="{tile-4}" height="{th}" '
            f'preserveAspectRatio="xMidYMid meet" href="{uri}" xlink:href="{uri}"/>'
        )
        color = "#facc15" if stem.startswith("floorplan") else "#fff"
        parts.append(
            f'<text x="{x+4}" y="{y+13}" fill="{color}" font-family="sans-serif" '
            f'font-size="13" font-weight="bold">{html.escape(stem)}</text>'
        )
    if skipped:
        parts.append(
            f'<text x="8" y="{h-6}" fill="#aaa" font-family="sans-serif" font-size="12">'
            f'not embedded (read individually): {html.escape(", ".join(skipped)[:180])}</text>'
        )
    parts.append("</svg>")
    out_svg.write_text("\n".join(parts), encoding="utf-8")
    png = render_svg_to_png(out_svg, width=min(w, 1800))
    return png or out_svg


def render_svg_to_png(svg_path: Path | str, width: int = 1400) -> Path | None:
    """Best-effort SVG -> PNG rasterization using rsvg-convert or macOS qlmanage."""
    svg_path = Path(svg_path)
    if shutil.which("rsvg-convert"):
        out_png = svg_path.with_suffix(".svg.png")
        res = subprocess.run(
            ["rsvg-convert", "-w", str(int(width)), "-o", str(out_png), str(svg_path)],
            capture_output=True,
            check=False,
        )
        if res.returncode == 0 and out_png.is_file():
            return out_png
    if shutil.which("qlmanage"):
        res = subprocess.run(
            ["qlmanage", "-t", "-s", "1600", "-o", str(svg_path.parent), str(svg_path)],
            capture_output=True,
            check=False,
        )
        out_png = svg_path.parent / (svg_path.name + ".png")
        if res.returncode == 0 and out_png.is_file():
            return out_png
    return None


def build_candidates_grid_svg(matches: list[dict[str, Any]], cols: int = 6) -> str:
    """Render an SVG visual comparison grid of candidate parcels and building footprints."""
    if not matches:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="80">'
            '<rect width="400" height="80" fill="#111"/>'
            '<text x="20" y="45" fill="#fff" font-family="sans-serif">No candidates matched</text>'
            "</svg>"
        )
    cell = 220
    rows = math.ceil(len(matches) / cols)
    width, height = cols * cell, rows * cell
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'style="background:#111;font-family:sans-serif">'
    ]
    for idx, m in enumerate(matches):
        gx = (idx % cols) * cell
        gy = (idx // cols) * cell
        p_mp = geometry_to_multipolygon(m["parcel_geom"])
        minx, miny, maxx, maxy = coords_bbox(p_mp)
        span = max(maxx - minx, maxy - miny, 1.0)
        pad = 24.0
        usable = cell - 2.0 * pad - 24.0
        scale = usable / span
        ox = gx + pad + (usable - (maxx - minx) * scale) / 2.0
        oy = gy + pad + 20.0 + (usable - (maxy - miny) * scale) / 2.0

        def tx(x: float, y: float) -> tuple[float, float]:
            return ox + (x - minx) * scale, oy + (maxy - y) * scale

        parts.append(
            f'<rect x="{gx+2}" y="{gy+2}" width="{cell-4}" height="{cell-4}" '
            f'fill="#1e293b" stroke="#334155" rx="6"/>'
        )
        for poly in p_mp:
            pstr = " ".join(f"{tx(p[0], p[1])[0]:.1f},{tx(p[0], p[1])[1]:.1f}" for p in poly[0])
            parts.append(
                f'<polygon points="{pstr}" fill="#0f172a" stroke="#38bdf8" stroke-width="1.5"/>'
            )
        for bg in m.get("building_geoms", []):
            b_mp = geometry_to_multipolygon(bg)
            for poly in b_mp:
                pstr = " ".join(
                    f"{tx(p[0], p[1])[0]:.1f},{tx(p[0], p[1])[1]:.1f}" for p in poly[0]
                )
                parts.append(
                    f'<polygon points="{pstr}" fill="#f59e0b" fill-opacity="0.85" '
                    f'stroke="#fef3c7" stroke-width="1.2"/>'
                )
        label = m["addrs"][0] if m.get("addrs") else m["id_dzialki"]
        label = label.replace("ulica ", "ul. ")[:26]
        dist_str = f"{m['dist_m']:.0f}m" if m.get("dist_m") is not None else "-"
        max_fl = max((b.get("floors") or 0 for b in m.get("buildings", [])), default=0)
        parts.append(
            f'<text x="{gx+8}" y="{gy+16}" fill="#f8fafc" font-size="11" '
            f'font-weight="bold">{idx+1}. {html.escape(label)}</text>'
        )
        parts.append(
            f'<text x="{gx+8}" y="{gy+30}" fill="#94a3b8" font-size="9.5">'
            f'{m["area_m2"]}m2 | {dist_str} | arc={m.get("arc_score", 0)} | {max_fl}fl</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def inspect_listing(url: str, out_dir: Path, max_photos: int = 30, photos: bool = True) -> dict[str, Any]:
    """Fetch listing + grouped offers, download photos, fingerprint, build a contact sheet."""
    photos_dir = out_dir / "photos"
    photos_dir.mkdir(parents=True, exist_ok=True)

    raw_bytes, _ = http_get_bytes(url, timeout=25)
    raw_html = raw_bytes.decode("utf-8", errors="replace")
    info = parse_listing_html(raw_html, page_url=url)

    # Follow grouped offers on the same host (e.g. DreamHome cross-portal duplicates) in parallel
    parsed_main = urllib.parse.urlparse(url)
    grouped_urls: list[str] = []
    for gpath in info["grouped_paths"]:
        gurl = urllib.parse.urljoin(url, gpath)
        if urllib.parse.urlparse(gurl).netloc != parsed_main.netloc:
            continue
        if urllib.parse.urlparse(gurl).path == parsed_main.path:
            continue
        if gurl not in grouped_urls:
            grouped_urls.append(gurl)

    def _fetch_grouped(gurl: str) -> dict[str, Any]:
        try:
            gbytes, _ = http_get_bytes(gurl, timeout=15, retries=1)
            ginfo = parse_listing_html(gbytes.decode("utf-8", errors="replace"), page_url=gurl)
            return {
                "url": gurl,
                "title": ginfo["title"],
                "lat": ginfo["lat"],
                "lon": ginfo["lon"],
                "inferred_lat": ginfo.get("inferred_lat"),
                "inferred_lon": ginfo.get("inferred_lon"),
                "areas": ginfo["areas"],
                "streets": ginfo["streets"],
                "plot_area_m2": ginfo["plot_area_m2"],
                "usable_area_m2": ginfo["usable_area_m2"],
                "description_excerpt": ginfo["description_excerpt"][:600],
            }
        except Exception as exc:
            return {"url": gurl, "error": str(exc)}

    if grouped_urls:
        with ThreadPoolExecutor(max_workers=6) as ex:
            grouped_details = list(ex.map(_fetch_grouped, grouped_urls))
    else:
        grouped_details = []
    info["grouped_offers"] = grouped_details

    fp_text = " ".join(
        [info["title"], info.get("description", "")]
        + [g.get("title", "") + " " + g.get("description_excerpt", "") for g in grouped_details]
    )
    info["fingerprint"] = extract_listing_fingerprint(fp_text)
    # Prefer streets DreamHome already extracted (cleaned against stopwords)
    seen_sk = {_street_key(x) for x in info["fingerprint"]["street_mentions"]}
    all_dh_streets = list(info.get("streets") or [])
    for gd in grouped_details:
        all_dh_streets.extend(gd.get("streets") or [])
    for s in all_dh_streets:
        cleaned = _clean_street_mention(s) if s and s[:1].isupper() else None
        if cleaned:
            sk = _street_key(cleaned)
            if sk and sk not in seen_sk:
                seen_sk.add(sk)
                info["fingerprint"]["street_mentions"].append(cleaned)

    downloaded: list[str] = []
    if photos and max_photos > 0:
        kinds = info.get("photo_kinds") or ["photo"] * len(info["photos"])
        jobs: list[tuple[str, Path]] = []
        n_plan = n_photo = 0
        for purl, kind in list(zip(info["photos"], kinds))[:max_photos]:
            if kind == "floorplan":
                n_plan += 1
                jobs.append((purl, photos_dir / f"floorplan_{n_plan:02d}.jpg"))
            else:
                n_photo += 1
                jobs.append((purl, photos_dir / f"photo_{n_photo:02d}.jpg"))

        def _dl_photo(item: tuple[str, Path]) -> str | None:
            purl, dst = item
            try:
                pbytes, _ = http_get_bytes(purl, timeout=15, retries=2)
                if _image_mime(pbytes) == "image/webp":
                    dst = dst.with_suffix(".webp")
                dst.write_bytes(pbytes)
                return str(dst)
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=8) as ex:
            downloaded = [p for p in ex.map(_dl_photo, jobs) if p]
    info["downloaded_photos"] = downloaded
    sheet = None
    if downloaded:
        ordered = sorted(
            (Path(p) for p in downloaded), key=lambda p: (not p.stem.startswith("floorplan"), p.stem)
        )
        sheet = build_contact_sheet(ordered, out_dir / "photos_contact_sheet.svg", title=info["title"][:110])
    info["contact_sheet"] = str(sheet) if sheet else None

    (out_dir / "listing.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
    return info


def print_listing_summary(info: dict[str, Any], out_dir: Path) -> None:
    fp = info.get("fingerprint", {})
    print(f"Title:       {info['title']}")
    print(f"Plot area:   {info['plot_area_m2']} m2 | Usable: {info['usable_area_m2']} m2")
    print(f"Pin coords:  {info['lat']}, {info['lon']}")
    print(
        f"Fingerprint: type={fp.get('property_type')} storeys~{fp.get('storeys_est')} "
        f"year={fp.get('year_built')} rental={fp.get('is_rental')} features={fp.get('features')}"
    )
    print(
        f"Location:    district={fp.get('warsaw_district')} neighbourhood={fp.get('neighbourhood')} "
        f"streets={fp.get('street_mentions')} estates={fp.get('estate_names')} areas={info.get('areas')}"
    )
    pin = info.get("existing_exact_pin") or {}
    if pin.get("lat") is not None:
        print(f"Exact pin:   already saved {pin.get('lat')}, {pin.get('lon')}")
    prior = info.get("prior_antigravity")
    if prior:
        print(
            f"PRIOR RESULT: Antigravity ({prior['confidence']}) -> {prior['address']} | parcel "
            f"{prior['parcel_id']} | building {prior.get('building_id')} | conv {prior.get('conversation')}"
        )
    for gd in info.get("grouped_offers", []):
        print(
            f"  Grouped:   {gd.get('url')} | pin=({gd.get('lat')},{gd.get('lon')}) "
            f"| plot={gd.get('plot_area_m2')} | streets={gd.get('streets')}"
        )
    plans = [p for p in info.get("downloaded_photos", []) if "floorplan_" in p]
    print(f"Photos:      {len(info.get('downloaded_photos', []))} downloaded ({len(plans)} floor plans) to {out_dir / 'photos'}")
    if info.get("contact_sheet"):
        print(f"Contact sheet (read this ONE image first): {info['contact_sheet']}")
    print(f"Description: {info.get('description', '')[:700]}")
    print(f"Saved:       {out_dir / 'listing.json'}")


def cmd_inspect_url(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    info = inspect_listing(args.url, out_dir, max_photos=args.max_photos, photos=not args.no_photos)
    print_listing_summary(info, out_dir)
    return 0


def _seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def polygons_touch(mp_a: list[Any], mp_b: list[Any], tol_m: float = 0.6) -> bool:
    """True when two (Multi)Polygon outer rings share a wall (vertex within tol of an edge)."""
    ax0, ay0, ax1, ay1 = coords_bbox(mp_a)
    bx0, by0, bx1, by1 = coords_bbox(mp_b)
    if ax0 - tol_m > bx1 or bx0 - tol_m > ax1 or ay0 - tol_m > by1 or by0 - tol_m > ay1:
        return False
    hits = 0
    for src, dst in ((mp_a, mp_b), (mp_b, mp_a)):
        for poly in dst:
            ring = poly[0]
            for spoly in src:
                for px, py in (q[:2] for q in spoly[0]):
                    for i in range(len(ring) - 1):
                        if _seg_dist(px, py, ring[i][0], ring[i][1], ring[i + 1][0], ring[i + 1][1]) <= tol_m:
                            hits += 1
                            break
                    if hits >= 2:
                        return True
    return False


def polygon_centroid(ring: list[list[float]]) -> tuple[float, float]:
    """Area-weighted centroid of a ring (falls back to vertex mean for degenerate rings).

    Coordinates are shifted to a local origin first: projected metric coordinates
    (~7.5e6 m) would otherwise lose precision in the cross products.
    """
    if not ring:
        return 0.0, 0.0
    x0, y0 = ring[0][0], ring[0][1]
    a = cx = cy = 0.0
    n = len(ring)
    for i in range(n - 1):
        x1, y1 = ring[i][0] - x0, ring[i][1] - y0
        x2, y2 = ring[i + 1][0] - x0, ring[i + 1][1] - y0
        cr = x1 * y2 - x2 * y1
        a += cr
        cx += (x1 + x2) * cr
        cy += (y1 + y2) * cr
    if abs(a) < 1e-9:
        return ring_centroid(ring)
    return x0 + cx / (3.0 * a), y0 + cy / (3.0 * a)


def inner_point(mp: list[Any]) -> tuple[float, float]:
    """A point guaranteed (best effort) to lie inside the largest polygon."""
    poly = max(mp, key=lambda p: ring_area(p[0]))
    cx, cy = polygon_centroid(poly[0])
    if point_in_multipolygon(cx, cy, [poly]):
        return cx, cy
    vx, vy = ring_centroid(poly[0])
    if point_in_multipolygon(vx, vy, [poly]):
        return vx, vy
    x0, y0, x1, y1 = coords_bbox([poly])
    for fy in (0.5, 0.35, 0.65, 0.2, 0.8):
        y = y0 + (y1 - y0) * fy
        xs = []
        ring = poly[0]
        for i in range(len(ring) - 1):
            (xa, ya), (xb, yb) = ring[i][:2], ring[i + 1][:2]
            if (ya > y) != (yb > y):
                xs.append(xa + (y - ya) * (xb - xa) / (yb - ya))
        xs.sort()
        if len(xs) >= 2:
            return (xs[0] + xs[1]) / 2.0, y
    return cx, cy


def _bbox_cql(col: str, x0: float, y0: float, x1: float, y1: float) -> str:
    return f"BBOX({col},{x0:.2f},{y0:.2f},{x1:.2f},{y1:.2f},'EPSG:2178')"


def fetch_buildings_bbox(nationwide: bool, x0: float, y0: float, x1: float, y1: float) -> list[dict[str, Any]]:
    if nationwide:
        return gugik_egib_wfs_tile("ms:budynki", (x0, y0, x1, y1))
    return warsaw_wfs_query("wfs:budynki", _bbox_cql("GEOMETRY", x0, y0, x1, y1)).get("features", [])


def fetch_parcels_bbox(nationwide: bool, x0: float, y0: float, x1: float, y1: float) -> list[dict[str, Any]]:
    if nationwide:
        return gugik_egib_wfs_tile("ms:dzialki", (x0, y0, x1, y1))
    return warsaw_wfs_query("wfs:dzialki", _bbox_cql("GEOMETRY", x0, y0, x1, y1)).get("features", [])


def fetch_addresses_bbox(nationwide: bool, x0: float, y0: float, x1: float, y1: float) -> list[dict[str, Any]]:
    if nationwide:
        return []
    return warsaw_wfs_query("wfs:punkty_adresowe", _bbox_cql("SHAPE", x0, y0, x1, y1)).get("features", [])


def _addr_label(props: dict[str, Any]) -> str:
    street = (props.get("NAZWA_ULICY") or "").replace("ulica ", "ul. ").strip()
    num = str(props.get("NUMER_PORZADKOWY") or "").strip()
    return f"{street} {num}".strip()


def overlap_stats(b_mp: list[Any], p_mp: list[Any], n: int = 9) -> tuple[float, tuple[float, float] | None]:
    """(share of polygon b inside polygon p, mean point of that shared part) by grid sampling."""
    x0, y0, x1, y1 = coords_bbox(b_mp)
    inside_b = 0
    both: list[tuple[float, float]] = []
    for i in range(n):
        for j in range(n):
            x = x0 + (i + 0.5) * (x1 - x0) / n
            y = y0 + (j + 0.5) * (y1 - y0) / n
            if point_in_multipolygon(x, y, b_mp):
                inside_b += 1
                if point_in_multipolygon(x, y, p_mp):
                    both.append((x, y))
    if not inside_b:
        return 0.0, None
    mean = (sum(p[0] for p in both) / len(both), sum(p[1] for p in both) / len(both)) if both else None
    return len(both) / inside_b, mean


def overlap_fraction(b_mp: list[Any], p_mp: list[Any], n: int = 9) -> float:
    """Approximate share of polygon b lying inside polygon p (grid sampling, stdlib only)."""
    return overlap_stats(b_mp, p_mp, n)[0]


def summarize_buildings(
    p_mp: list[Any], bfeatures: list[dict[str, Any]], floors_filter: int | None = None
) -> list[dict[str, Any]]:
    """Buildings on the parcel (centroid inside, or >=25% of the footprint inside), with
    attached-neighbour counts. EGiB sometimes registers both halves of a semi-detached
    house as ONE building spanning two parcels; `share` < 1 flags that case.
    """
    parsed = []
    for bf in bfeatures:
        try:
            b_mp = geometry_to_multipolygon(bf["geometry"])
        except ValueError:
            continue
        parsed.append((bf, b_mp))
    out: list[dict[str, Any]] = []
    for bf, b_mp in parsed:
        bcx, bcy = polygon_centroid(b_mp[0][0])
        share, part_xy = overlap_stats(b_mp, p_mp)
        if share < 0.25 and not (share > 0 and point_in_multipolygon(bcx, bcy, p_mp)):
            continue
        if share < 0.9 and part_xy:
            bcx, bcy = part_xy  # point on the part of the building that is on this parcel
        props = bf.get("properties", {})
        fl_raw = props.get("KONDYGNACJE_NADZIEMNE")
        try:
            floors = int(float(fl_raw)) if fl_raw not in (None, "") else None
        except (TypeError, ValueError):
            floors = None
        if floors_filter is not None and floors is not None and floors != floors_filter:
            continue
        # Only count touching residential buildings (not attached garages/sheds on the same plot)
        attached = sum(
            1
            for of, o_mp in parsed
            if of is not bf
            and (of.get("properties", {}).get("RODZAJ") or "").lower() in ("m", "mieszkalny", "")
            and polygons_touch(b_mp, o_mp)
        )
        bminx, bminy, bmaxx, bmaxy = coords_bbox(b_mp)
        out.append(
            {
                "id": props.get("ID_BUDYNKU"),
                "rodzaj": props.get("RODZAJ"),
                "floors": floors,
                "area": round(multipolygon_area(b_mp), 1),
                "verts": len(b_mp[0][0]) - 1,
                "span": f"{bmaxx-bminx:.1f}x{bmaxy-bminy:.1f}m",
                "arc": arc_score(b_mp),
                "attached": attached,
                "share": round(share, 2),
                "centroid_xy": [round(bcx, 2), round(bcy, 2)],
                "geom": bf["geometry"],
            }
        )
    return out


def effective_attached(b: dict[str, Any]) -> int:
    """Attached neighbours, counting a building that continues onto another parcel as attached."""
    return int(b.get("attached", 0)) + (1 if (b.get("share") or 1.0) < 0.8 else 0)


def on_parcel_area(b: dict[str, Any]) -> float:
    return round((b.get("area") or 0.0) * (b.get("share") or 1.0), 1)


def main_residential(buildings: list[dict[str, Any]]) -> dict[str, Any] | None:
    res = [b for b in buildings if (b.get("rodzaj") or "").lower() in ("m", "mieszkalny")]
    pool = res or buildings
    return max(pool, key=on_parcel_area) if pool else None


def _bbox_overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float], pad: float = 0.0) -> bool:
    return not (a[0] - pad > b[2] or b[0] - pad > a[2] or a[1] - pad > b[3] or b[1] - pad > a[3])


def _min_pin_dist(x: float, y: float, pins_xy: list[tuple[float, float]]) -> float | None:
    if not pins_xy:
        return None
    return min(math.hypot(x - px, y - py) for px, py in pins_xy)


def _build_enriched_record(
    *,
    pfeature: dict[str, Any],
    p_mp: list[Any],
    p_area: float,
    nationwide: bool,
    pins_xy: list[tuple[float, float]],
    bfeats: list[dict[str, Any]],
    afeats: list[dict[str, Any]],
    floors_filter: int | None = None,
    include_empty: bool = False,
    include_empty_near_m: float = 0.0,
    include_empty_exact_pct: float = 0.0,
    target_area: float | None = None,
) -> dict[str, Any] | None:
    pid = pfeature["properties"].get("ID_DZIALKI")
    pcx, pcy = inner_point(p_mp)
    dist_m = _min_pin_dist(pcx, pcy, pins_xy)
    inside_b = summarize_buildings(p_mp, bfeats, floors_filter)
    if not inside_b and not include_empty:
        keep_near = include_empty_near_m > 0 and dist_m is not None and dist_m <= include_empty_near_m
        keep_exact = bool(
            include_empty_exact_pct > 0
            and target_area
            and abs(p_area - target_area) / target_area <= include_empty_exact_pct
        )
        if not (keep_near or keep_exact):
            return None
    addrs: list[str] = []
    postcode = None
    for af in afeats:
        coords = af.get("geometry", {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        ax, ay = coords[0], coords[1]
        if point_in_multipolygon(ax, ay, p_mp):
            lab = _addr_label(af.get("properties", {}))
            if lab and lab not in addrs:
                addrs.append(lab)
                postcode = postcode or af.get("properties", {}).get("KOD_POCZTOWY")
    to_wgs = epsg2180_to_wgs84 if nationwide else epsg2178_to_wgs84
    plat, plon = to_wgs(pcx, pcy)
    return {
        "id_dzialki": pid,
        "area_m2": round(p_area, 2),
        "crs": "EPSG:2180" if nationwide else "EPSG:2178",
        "centroid_xy": [round(pcx, 2), round(pcy, 2)],
        "lat": round(plat, 6),
        "lon": round(plon, 6),
        "dist_m": round(dist_m, 1) if dist_m is not None else None,
        "arc_score": max((b["arc"] for b in inside_b), default=0),
        "addrs": addrs,
        "postcode": postcode,
        "buildings": [{k: v for k, v in b.items() if k != "geom"} for b in inside_b],
        "empty_building": len(inside_b) == 0,
        "parcel_geom": pfeature["geometry"],
        "building_geoms": [b["geom"] for b in inside_b],
    }


def enrich_parcel(
    pfeature: dict[str, Any],
    nationwide: bool,
    pin_xy: tuple[float, float] | None,
    floors_filter: int | None = None,
    include_empty: bool = False,
) -> dict[str, Any] | None:
    """Attach buildings (with attached counts), address points, centroid and distance to a parcel."""
    p_mp = geometry_to_multipolygon(pfeature["geometry"])
    p_area = multipolygon_area(p_mp)
    minx, miny, maxx, maxy = coords_bbox(p_mp)
    bfeats = fetch_buildings_bbox(nationwide, minx - 2, miny - 2, maxx + 2, maxy + 2)
    afeats = fetch_addresses_bbox(False, minx - 5, miny - 5, maxx + 5, maxy + 5) if not nationwide else []
    pins = [pin_xy] if pin_xy else []
    return _build_enriched_record(
        pfeature=pfeature, p_mp=p_mp, p_area=p_area, nationwide=nationwide, pins_xy=pins,
        bfeats=bfeats, afeats=afeats, floors_filter=floors_filter, include_empty=include_empty,
    )


def enrich_parcels_batch(
    pfeatures: list[dict[str, Any]],
    *,
    nationwide: bool,
    pins_xy: list[tuple[float, float]],
    floors_filter: int | None = None,
    include_empty: bool = False,
    include_empty_near_m: float = 0.0,
    include_empty_exact_pct: float = 0.0,
    target_area: float | None = None,
    workers: int = 8,
    batch_size: int = 12,
) -> list[dict[str, Any] | None]:
    """Enrich many parcels with ~15x fewer HTTP calls in Warsaw via OR-batched BBOX WFS queries."""
    if not pfeatures:
        return []
    if nationwide:
        pin0 = pins_xy[0] if pins_xy else None
        def _one_nw(pf: dict[str, Any]) -> dict[str, Any] | None:
            p_mp = geometry_to_multipolygon(pf["geometry"])
            p_area = multipolygon_area(p_mp)
            x0, y0, x1, y1 = coords_bbox(p_mp)
            bfeats = fetch_buildings_bbox(True, x0 - 2, y0 - 2, x1 + 2, y1 + 2)
            return _build_enriched_record(
                pfeature=pf, p_mp=p_mp, p_area=p_area, nationwide=True,
                pins_xy=pins_xy or ([pin0] if pin0 else []),
                bfeats=bfeats, afeats=[], floors_filter=floors_filter,
                include_empty=include_empty, include_empty_near_m=include_empty_near_m,
                include_empty_exact_pct=include_empty_exact_pct, target_area=target_area,
            )
        with ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(lambda pf: _safe(lambda: _one_nw(pf), None), pfeatures))

    # Warsaw: parse geometries once, group bboxes into OR-batches (or 1 merged box if compact)
    parsed: list[tuple[dict[str, Any], list[Any], float, tuple[float, float, float, float]]] = []
    for pf in pfeatures:
        p_mp = geometry_to_multipolygon(pf["geometry"])
        parsed.append((pf, p_mp, multipolygon_area(p_mp), coords_bbox(p_mp)))

    chunks = [parsed[i : i + batch_size] for i in range(0, len(parsed), batch_size)]

    def _fetch_chunk(chunk: list[tuple[dict[str, Any], list[Any], float, tuple[float, float, float, float]]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        xs0 = min(c[3][0] for c in chunk)
        ys0 = min(c[3][1] for c in chunk)
        xs1 = max(c[3][2] for c in chunk)
        ys1 = max(c[3][3] for c in chunk)
        if (xs1 - xs0) <= 500.0 and (ys1 - ys0) <= 500.0:
            cql_b = _bbox_cql("GEOMETRY", xs0 - 3, ys0 - 3, xs1 + 3, ys1 + 3)
            cql_a = _bbox_cql("SHAPE", xs0 - 6, ys0 - 6, xs1 + 6, ys1 + 6)
        else:
            cql_b = " OR ".join(_bbox_cql("GEOMETRY", b[0] - 3, b[1] - 3, b[2] + 3, b[3] + 3) for _, _, _, b in chunk)
            cql_a = " OR ".join(_bbox_cql("SHAPE", b[0] - 6, b[1] - 6, b[2] + 6, b[3] + 6) for _, _, _, b in chunk)
        bf = _safe(lambda: warsaw_wfs_query("wfs:budynki", cql_b).get("features", []), [])
        af = _safe(lambda: warsaw_wfs_query("wfs:punkty_adresowe", cql_a).get("features", []), [])
        return bf, af

    b_by_id: dict[str, tuple[dict[str, Any], tuple[float, float, float, float]]] = {}
    a_by_key: dict[tuple[Any, ...], tuple[dict[str, Any], float, float]] = {}
    with ThreadPoolExecutor(max_workers=min(workers, 6)) as ex:
        for bf_list, af_list in ex.map(_fetch_chunk, chunks):
            for bf in bf_list:
                bid = bf.get("properties", {}).get("ID_BUDYNKU") or str(id(bf))
                if bid in b_by_id:
                    continue
                try:
                    bb = coords_bbox(geometry_to_multipolygon(bf["geometry"]))
                except (KeyError, ValueError):
                    continue
                b_by_id[bid] = (bf, bb)
            for af in af_list:
                coords = af.get("geometry", {}).get("coordinates") or []
                if len(coords) < 2:
                    continue
                ax, ay = float(coords[0]), float(coords[1])
                key = (round(ax, 1), round(ay, 1), _addr_label(af.get("properties", {})))
                a_by_key.setdefault(key, (af, ax, ay))

    all_b = list(b_by_id.values())
    all_a = list(a_by_key.values())

    out: list[dict[str, Any] | None] = []
    for pf, p_mp, p_area, pbb in parsed:
        near_b = [bf for bf, bb in all_b if _bbox_overlaps(pbb, bb, pad=3.0)]
        near_a = [
            af for af, ax, ay in all_a
            if pbb[0] - 5.0 <= ax <= pbb[2] + 5.0 and pbb[1] - 5.0 <= ay <= pbb[3] + 5.0
        ]
        out.append(
            _build_enriched_record(
                pfeature=pf, p_mp=p_mp, p_area=p_area, nationwide=False, pins_xy=pins_xy,
                bfeats=near_b, afeats=near_a, floors_filter=floors_filter,
                include_empty=include_empty, include_empty_near_m=include_empty_near_m,
                include_empty_exact_pct=include_empty_exact_pct, target_area=target_area,
            )
        )
    return out


def search_candidates(
    *,
    area: float,
    tol: float,
    teryt: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_m: float = 1500.0,
    pin_lat: float | None = None,
    pin_lon: float | None = None,
    floors: int | None = None,
    include_empty: bool = False,
    nationwide: bool = False,
    max_candidates: int = 80,
    workers: int = 8,
    verbose: bool = True,
) -> list[dict[str, Any]]:
    """Area-filtered EGiB parcel search (Warsaw server-side ECQL or nationwide tiles), enriched."""
    if pin_lat is None:
        pin_lat, pin_lon = lat, lon
    if nationwide:
        if lat is None or lon is None:
            raise SystemExit("--nationwide requires --lat and --lon")
        cx, cy = wgs84_to_2180(lat, lon)
        radius = float(radius_m)
        tile = 500.0
        lo, hi = max(1.0, area - tol), area + tol
        nx = max(1, math.ceil((2.0 * radius) / tile))
        step = (2.0 * radius) / nx
        x0, y0 = cx - radius, cy - radius
        tiles = [
            (x0 + ix * step, y0 + iy * step, x0 + (ix + 1) * step, y0 + (iy + 1) * step)
            for ix in range(nx)
            for iy in range(nx)
        ]
        if verbose:
            print(f"Querying GUGiK UslugaZbiorcza WFS across {nx}x{nx} tiles ({2*radius:.0f}m span)...")
        seen: set[str] = set()
        parcels: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for feats in ex.map(lambda t: _safe(lambda: gugik_egib_wfs_tile("ms:dzialki", t), []), tiles):
                for feat in feats:
                    pid = feat["properties"].get("ID_DZIALKI")
                    if not pid or pid in seen:
                        continue
                    seen.add(pid)
                    a = multipolygon_area(geometry_to_multipolygon(feat["geometry"]))
                    if lo <= a <= hi:
                        parcels.append(feat)
        pin_xy = wgs84_to_2180(pin_lat, pin_lon) if pin_lat is not None and pin_lon is not None else None
    else:
        bbox_2178 = None
        if lat is not None and lon is not None:
            cx, cy = wgs84_to_2178(lat, lon)
            r = float(radius_m)
            bbox_2178 = (cx - r, cy - r, cx + r, cy + r)
        elif not teryt:
            raise SystemExit("Provide --district / --teryt or --lat + --lon")
        cql = build_warsaw_parcel_cql(area, tol, teryt_prefix=teryt, bbox_2178=bbox_2178)
        if verbose:
            print(f"Querying Warsaw BGiK WFS: {cql}")
        data = warsaw_wfs_query("wfs:dzialki", cql, srs_name="EPSG:2178")
        parcels = data.get("features", [])
        pin_xy = wgs84_to_2178(pin_lat, pin_lon) if pin_lat is not None and pin_lon is not None else None
    if verbose:
        print(f"Matched {len(parcels)} parcels in {area - tol:.1f}..{area + tol:.1f} m2")

    # Closest-to-pin first so the max_candidates cap keeps the most plausible ones
    if pin_xy:
        def _d(f: dict[str, Any]) -> float:
            mp = geometry_to_multipolygon(f["geometry"])
            x, y = ring_centroid(mp[0][0])
            return math.hypot(x - pin_xy[0], y - pin_xy[1])
        parcels.sort(key=_d)
    parcels = parcels[:max_candidates]
    results = enrich_parcels_batch(
        parcels,
        nationwide=nationwide,
        pins_xy=[pin_xy] if pin_xy else [],
        floors_filter=floors,
        include_empty=include_empty,
        workers=workers,
    )
    matches = [m for m in results if m]
    matches.sort(key=lambda m: (m["dist_m"] if m["dist_m"] is not None else 1e9, abs(m["area_m2"] - area)))
    return matches


def _safe(fn: Any, default: Any) -> Any:
    try:
        return fn()
    except Exception as exc:  # network flakiness must not kill a whole sweep
        print(f"  warn: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)
        return default


# ---------------------------------------------------------------------------
# Deterministic candidate scoring (replaces most manual shortlist reasoning)
# ---------------------------------------------------------------------------


def _street_key(s: str) -> str:
    s = normalize_ascii(s)
    s = re.sub(r"^(ul\.?|ulica|ulicy|al\.?|aleja|alei|pl\.?|plac|placu)\s+", "", s)
    s = re.sub(r"[^a-z0-9 ]", "", s).strip()
    # crude Polish declension stem per word: Sytej/Syta -> syt, Bruzdowej -> bruzdow
    return " ".join(re.sub(r"(iej|ej|ego|iego|a|y|i|e)$", "", w) if len(w) > 3 else w for w in s.split())


def score_candidate(
    m: dict[str, Any],
    *,
    target_area: float | None,
    tol: float,
    usable_m2: float | None,
    fingerprint: dict[str, Any] | None,
    rcn_parcels: set[str] | None = None,
) -> tuple[float, list[str]]:
    """Score a candidate parcel against the listing fingerprint. Returns (score, reasons)."""
    fp = fingerprint or {}
    ptype = fp.get("property_type", "unknown")
    score = 0.0
    why: list[str] = []
    shared_2x = False
    blds = m.get("buildings", [])
    res_blds = [b for b in blds if (b.get("rodzaj") or "").lower() in ("m", "mieszkalny")]
    main = main_residential(blds)
    if target_area:
        d = abs(m["area_m2"] - target_area)
        rel = d / target_area
        rel2 = abs(m["area_m2"] - 2.0 * target_area) / (2.0 * target_area)
        s1 = 4.0 * max(0.0, 1.0 - rel / 0.04)
        s2_cap = 3.2 if ptype == "semi-detached" else (2.0 if ptype in ("terraced", "unknown") else 0.0)
        s2 = s2_cap * max(0.0, 1.0 - rel2 / 0.04)
        comp_sum = m.get("composite_sum")
        s_comp = 0.0
        if comp_sum:
            rel_c = abs(comp_sum - target_area) / target_area
            s_comp = 3.8 * max(0.0, 1.0 - rel_c / 0.03)
        if s_comp > max(s1, s2) and s_comp > 0:
            score += s_comp
            partners = "+".join(m.get("composite_partners", []))
            why.append(f"composite +{partners}={comp_sum:.0f}m2")
        elif s2 > s1 and s2 > 0:
            score += s2
            shared_2x = True
            why.append(f"shared plot? {m['area_m2']:.0f}~2x listed")
        elif fp.get("is_offplan") and main is None and m["area_m2"] >= target_area * 1.5:
            # Unsubdivided developer parent parcel is naturally larger than 1 unit's plot
            score += 1.5
            why.append(f"off-plan parent? {m['area_m2']:.0f}m2")
        else:
            score += s1
            if s1 <= 0:
                score -= min(2.5, max(0.0, rel - 0.04) * 5.0)
            why.append(f"area d={d:.1f}")
    if main is None:
        # Neutral baseline: an undigitized new-build shouldn't lose -7 pts against built neighbours
        score += 2.2 if fp.get("is_offplan") else 1.2
        why.append("no EGiB bldg (off-plan?)" if fp.get("is_offplan") else "no EGiB bldg yet")
    else:
        if (main.get("rodzaj") or "").lower() in ("m", "mieszkalny"):
            score += 1.0
        storeys = fp.get("storeys_est")
        fl = main.get("floors")
        if storeys and fl:
            attic_ok = bool(fp.get("has_attic")) and storeys == 2 and fl == 3
            if fl == storeys or attic_ok:
                score += 1.6
                why.append(f"floors={fl} ok")
            elif abs(fl - storeys) == 1:
                score += 1.0
                why.append(f"floors={fl}~{storeys}")
            else:
                score -= 1.0
                why.append(f"floors={fl}!={storeys}")
        att = effective_attached(main)
        fpa = on_parcel_area(main)
        if fpa < 25.0:
            score -= 3.0
            why.append(f"tiny bldg {fpa}m2")
        expected = (usable_m2 / float(storeys or fl or 2)) if usable_m2 else None
        is_undivided_twin = (
            ptype in ("semi-detached", "terraced", "unknown")
            and (
                shared_2x
                or len(res_blds) >= 2
                or (att == 0 and expected is not None and 1.55 <= (fpa / expected) <= 2.75)
            )
        )
        if expected and fpa >= 25.0:
            ratio = fpa / expected
            if 0.55 <= ratio <= 1.55:
                score += 1.5
                why.append(f"footprint {fpa}m2 ok")
            elif is_undivided_twin and 1.4 <= ratio <= 2.85:
                score += 1.5
                why.append(f"twin footprint {fpa}m2 ok")
            elif 0.35 <= ratio <= 2.0:
                score += 0.5
            else:
                score -= 0.8
                why.append(f"footprint {fpa}m2 off")
        if ptype == "semi-detached":
            if att == 1 or is_undivided_twin:
                score += 1.6
                why.append("undivided twin" if is_undivided_twin and att == 0 else f"attached={att}")
            elif att == 0:
                score -= 0.4
                why.append("attached=0")
            else:
                score += 0.4
                why.append(f"attached={att}")
        elif ptype == "terraced":
            if att >= 1 or is_undivided_twin:
                score += 1.6
            else:
                score -= 1.2
            why.append(f"attached={att}")
        elif ptype == "detached":
            score += 1.0 if att == 0 else -1.2
            if att:
                why.append(f"attached={att}!")
    streets = {_street_key(s) for s in fp.get("street_mentions", []) if s}
    streets.discard("")
    if streets and m.get("addrs"):
        for a in m["addrs"]:
            ak = _street_key(re.sub(r"\s+\S*\d\S*$", "", a))
            if any(s and (s == ak or (ak and s.split()[0] == ak.split()[0])) for s in streets):
                score += 3.5
                why.append(f"street match {a}")
                break
    if m.get("dist_m") is not None:
        d = float(m["dist_m"])
        # Pin-exact (<45 m) gets a sharp peak; neighbourhood proximity adds a gentle tail.
        score += 3.5 * math.exp(-((d / 35.0) ** 2)) + 1.8 * math.exp(-d / 450.0) + 0.8 * math.exp(-d / 2000.0)
    if rcn_parcels and m["id_dzialki"] in rcn_parcels:
        score += 2.5
        why.append("RCN usable match")
    return round(score, 2), why


def rank_matches(
    matches: list[dict[str, Any]],
    *,
    target_area: float | None,
    tol: float,
    usable_m2: float | None,
    fingerprint: dict[str, Any] | None,
    rcn_parcels: set[str] | None = None,
) -> list[dict[str, Any]]:
    for m in matches:
        m["score"], m["why"] = score_candidate(
            m, target_area=target_area, tol=tol, usable_m2=usable_m2,
            fingerprint=fingerprint, rcn_parcels=rcn_parcels,
        )
    matches.sort(key=lambda m: (-m["score"], m["dist_m"] if m["dist_m"] is not None else 1e9))
    return matches


def cmd_search(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    teryt = resolve_warsaw_teryt(args.district) if args.district else args.teryt
    matches = search_candidates(
        area=args.area, tol=args.tol, teryt=teryt, lat=args.lat, lon=args.lon,
        radius_m=args.radius_m, pin_lat=args.pin_lat, pin_lon=args.pin_lon,
        floors=args.floors, include_empty=args.include_empty, nationwide=args.nationwide,
        max_candidates=args.max_candidates,
    )
    listing = None
    if args.listing_json and Path(args.listing_json).is_file():
        listing = json.loads(Path(args.listing_json).read_text(encoding="utf-8"))
    elif (out_dir / "listing.json").is_file():
        listing = json.loads((out_dir / "listing.json").read_text(encoding="utf-8"))
    if listing:
        rank_matches(
            matches, target_area=args.area, tol=args.tol,
            usable_m2=listing.get("usable_area_m2"), fingerprint=listing.get("fingerprint"),
        )
    return _write_search_outputs(matches, out_dir)


def _write_search_outputs(matches: list[dict[str, Any]], out_dir: Path, print_top: int = 25) -> int:
    matches_path = out_dir / "matches.json"
    matches_path.write_text(json.dumps(matches, indent=2, ensure_ascii=False), encoding="utf-8")
    print_candidate_table(matches[:print_top])
    if len(matches) > print_top:
        print(f"  ... {len(matches) - print_top} more in matches.json")
    svg_path = out_dir / "candidates_grid.svg"
    svg_path.write_text(build_candidates_grid_svg(matches[:36]), encoding="utf-8")
    png_path = render_svg_to_png(svg_path)
    print(f"Saved {len(matches)} matches to {matches_path}")
    print(f"Grid SVG: {svg_path}" + (f" | PNG: {png_path}" if png_path else ""))
    return 0


def print_candidate_table(matches: list[dict[str, Any]]) -> None:
    for idx, m in enumerate(matches, start=1):
        main = main_residential(m.get("buildings", []))
        bstr = (
            f"{main['rodzaj']}/{main['floors']}fl/{on_parcel_area(main)}m2/att{effective_attached(main)}/{main['span']}"
            + (f"/share{main.get('share')}" if (main.get('share') or 1) < 0.9 else "")
            if main else "-"
        )
        extra = len(m.get("buildings", [])) - (1 if main else 0)
        if extra > 0:
            bstr += f" (+{extra} bldg)"
        dist = f"{m['dist_m']:5.0f}m" if m.get("dist_m") is not None else "    -"
        sc = f"{m['score']:5.1f}" if "score" in m else "   - "
        why = ("; ".join(m.get("why", [])))[:90]
        print(
            f"{idx:2d}. s={sc} d={dist} {m['id_dzialki']:24s} {m['area_m2']:7.1f}m2 "
            f"{(', '.join(m.get('addrs', [])) or '-')[:28]:28s} {bstr} | {why}"
        )


def query_rcn_around(e2180: float, n2180: float, half_m: float = 40.0) -> dict[str, int]:
    """Query GUGiK RCN WFS for ms:dzialki and ms:budynki near an EPSG:2180 point.

    NOTE: GUGiK RCN WFS 1.1.0 `<Box srsName="EPSG:2180">` uses (Northing, Easting)
    axis order — passing (Easting, Northing) queries transposed coordinates in another
    voivodeship and produces false hits.
    """
    counts: dict[str, int] = {}
    filt = (
        "<Filter><BBOX><PropertyName>msGeometry</PropertyName>"
        '<Box srsName="EPSG:2180">'
        f"<coordinates>{n2180-half_m:.1f},{e2180-half_m:.1f} "
        f"{n2180+half_m:.1f},{e2180+half_m:.1f}</coordinates>"
        "</Box></BBOX></Filter>"
    )
    for tn in ("ms:dzialki", "ms:budynki"):
        url = GUGIK_RCN_WFS_URL + "?" + urllib.parse.urlencode(
            {
                "service": "WFS",
                "version": "1.1.0",
                "request": "GetFeature",
                "typeName": tn,
                "srsName": "EPSG:2180",
                "FILTER": filt,
            }
        )
        try:
            raw, _ = http_get_bytes(url, timeout=20)
            counts[tn] = raw.count(b"<gml:featureMember>")
        except Exception:
            counts[tn] = -1
    return counts


def _is_likely_blank_ortho_jpeg(data: bytes, size_px: int) -> bool:
    """Detect solid-white blank tiles that GUGiK HighResolution WMS returns for uncovered sectors.

    Real aerial orthophotos have high spatial entropy (~0.25-0.45 bytes/px), whereas
    solid-white JPEGs compress to ~0.025-0.035 bytes/px (e.g. ~28 KB at 1000x1000).
    """
    min_real_bytes = max(18_000, int(0.05 * size_px * size_px))
    return len(data) < min_real_bytes


def srs_for_easting(easting: float) -> str:
    """Guess the Polish metric CRS from an easting value (EPSG:2178 eastings are ~7.5e6)."""
    return "EPSG:2178" if easting > 1_000_000 else "EPSG:2180"


def fetch_ortho_bbox(
    srs: str, minx: float, miny: float, maxx: float, maxy: float, width: int, height: int
) -> bytes:
    """Download a GUGiK orthophoto JPEG for an explicit (Easting, Northing) bbox.

    HighResolution first, with blank-tile fallback to StandardResolution. Returns JPEG bytes.
    """
    params = {
        "SERVICE": "WMS",
        "VERSION": "1.1.1",
        "REQUEST": "GetMap",
        "LAYERS": "Raster",
        "STYLES": "",
        "SRS": srs,
        "BBOX": f"{minx:.2f},{miny:.2f},{maxx:.2f},{maxy:.2f}",
        "WIDTH": str(int(width)),
        "HEIGHT": str(int(height)),
        "FORMAT": "image/jpeg",
    }
    best: bytes | None = None
    size_ref = int(math.sqrt(max(1, int(width) * int(height))))
    for base in (GUGIK_ORTO_HIRES_WMS, GUGIK_ORTO_STD_WMS):
        url = base + "?" + urllib.parse.urlencode(params)
        try:
            data, ctype = http_get_bytes(url, timeout=30)
        except Exception:
            continue
        if "image" not in ctype.lower():
            continue
        if not _is_likely_blank_ortho_jpeg(data, size_ref):
            return data
        if best is None or len(data) > len(best):
            best = data
    if best is not None:
        return best
    raise RuntimeError(f"GUGiK WMS returned no image for {srs} bbox {minx},{miny},{maxx},{maxy}")


def fetch_orthophoto(
    srs: Any,
    cx: float,
    cy: float,
    half_span: float | None = None,
    size_px: int | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
    size: int | None = None,
) -> bytes:
    """Download a square GUGiK orthophoto JPEG centred on (cx, cy). Returns JPEG bytes.

    Canonical call: fetch_orthophoto("EPSG:2178", easting, northing, half_span_m, size_px).
    Tolerates the common mistake fetch_orthophoto(easting, northing, half_span_m, size_px)
    (CRS inferred from the easting magnitude) and width=/height=/size= keywords.
    """
    if not isinstance(srs, str):
        # Called without srs: shift arguments right.
        srs, cx, cy, half_span, size_px = srs_for_easting(float(srs)), srs, cx, cy, half_span  # type: ignore[assignment]
    if half_span is None:
        half_span = 30.0
    w = int(width or size or size_px or 800)
    h = int(height or w)
    half_y = float(half_span) * h / w
    return fetch_ortho_bbox(
        srs, cx - half_span, cy - half_y, cx + half_span, cy + half_y, w, h
    )


def _overlay_elements(
    jpeg_bytes: bytes,
    cx: float,
    cy: float,
    half_span: float,
    size_px: int,
    target_pid: str | None,
    parcels: list[dict[str, Any]],
    buildings: list[dict[str, Any]],
    addresses: list[dict[str, Any]],
    ox: float = 0.0,
    oy: float = 0.0,
    highlight_buildings: list[dict[str, Any]] | None = None,
    parcel_labels: dict[str, str] | None = None,
) -> list[str]:
    """SVG elements for one orthophoto tile with EGiB overlays, translated by (ox, oy)."""
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")

    def tx(x: float, y: float) -> tuple[float, float]:
        px = (x - (cx - half_span)) / (2.0 * half_span) * float(size_px) + ox
        py = ((cy + half_span) - y) / (2.0 * half_span) * float(size_px) + oy
        return px, py

    def pts(ring: list[list[float]]) -> str:
        return " ".join(f"{tx(q[0], q[1])[0]:.1f},{tx(q[0], q[1])[1]:.1f}" for q in ring)

    uri = f"data:image/jpeg;base64,{b64}"
    els = [
        f'<image href="{uri}" xlink:href="{uri}" x="{ox}" y="{oy}" width="{size_px}" height="{size_px}"/>'
    ]
    for pf in parcels:
        pid = pf.get("properties", {}).get("ID_DZIALKI")
        is_target = target_pid is not None and pid == target_pid
        try:
            mp = geometry_to_multipolygon(pf["geometry"])
        except (KeyError, ValueError):
            continue
        for poly in mp:
            if is_target:
                els.append(f'<polygon points="{pts(poly[0])}" fill="none" stroke="#00e5ff" stroke-width="3"/>')
            else:
                els.append(
                    f'<polygon points="{pts(poly[0])}" fill="none" stroke="rgba(255,255,255,0.5)" stroke-width="1"/>'
                )
        if parcel_labels and pid in parcel_labels:
            lx, ly = tx(*inner_point(mp))
            els.append(
                f'<text x="{lx:.1f}" y="{ly:.1f}" fill="#00e5ff" stroke="#000" stroke-width="3" '
                f'paint-order="stroke" font-family="sans-serif" font-size="14" font-weight="bold" '
                f'text-anchor="middle">{html.escape(parcel_labels[pid])}</text>'
            )
    for bf in buildings:
        try:
            mp = geometry_to_multipolygon(bf["geometry"])
        except (KeyError, ValueError):
            continue
        for poly in mp:
            els.append(
                f'<polygon points="{pts(poly[0])}" fill="none" stroke="rgba(250,204,21,0.55)" stroke-width="1.2"/>'
            )
    for bf in highlight_buildings or []:
        try:
            mp = geometry_to_multipolygon(bf["geometry"])
        except (KeyError, ValueError):
            continue
        for poly in mp:
            els.append(
                f'<polygon points="{pts(poly[0])}" fill="none" stroke="#facc15" stroke-width="2.4" stroke-dasharray="6 3"/>'
            )
    for af in addresses:
        coords = af.get("geometry", {}).get("coordinates", [])
        if len(coords) < 2:
            continue
        ax, ay = tx(coords[0], coords[1])
        if not (ox <= ax <= ox + size_px and oy <= ay <= oy + size_px):
            continue
        num = html.escape(str(af.get("properties", {}).get("NUMER_PORZADKOWY", "") or ""))
        els.append(f'<circle cx="{ax:.1f}" cy="{ay:.1f}" r="4" fill="#ef4444" stroke="#fff" stroke-width="1.2"/>')
        if num:
            els.append(
                f'<text x="{ax+6:.1f}" y="{ay+4:.1f}" fill="#fff" stroke="#000" stroke-width="2.5" '
                f'paint-order="stroke" font-family="sans-serif" font-size="12" font-weight="bold">{num}</text>'
            )
    return els


def build_ortho_overlay_svg(
    jpeg_bytes: bytes,
    cx: float,
    cy: float,
    half_span: float,
    size_px: int,
    target_pid: str,
    nearby_parcels: list[dict[str, Any]],
    target_buildings: list[dict[str, Any]],
    nearby_addresses: list[dict[str, Any]],
) -> str:
    """Build an SVG overlaying EGiB parcels, target buildings, and addresses on an orthophoto."""
    els = _overlay_elements(
        jpeg_bytes, cx, cy, half_span, size_px, target_pid, nearby_parcels, [],
        nearby_addresses, highlight_buildings=target_buildings,
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{size_px}" height="{size_px}" viewBox="0 0 {size_px} {size_px}">\n'
        + "\n".join(els)
        + "\n</svg>"
    )


def build_ortho_sheet(tiles: list[dict[str, Any]], out_svg: Path, cols: int = 3, tile_px: int = 460) -> Path | None:
    """Compose several labelled orthophoto overlays into ONE image (1 read instead of N).

    Each tile dict: label, jpeg, cx, cy, half, target_pid, parcels, buildings, addresses,
    highlight (list of building features), optional parcel_labels.
    """
    tiles = [t for t in tiles if t.get("jpeg")]
    if not tiles:
        return None
    cols = max(1, min(cols, len(tiles)))
    rows = math.ceil(len(tiles) / cols)
    lab_h = 36
    w, h = cols * tile_px, rows * (tile_px + lab_h)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
        f'<rect width="{w}" height="{h}" fill="#111"/>',
    ]
    for i, t in enumerate(tiles):
        r, c = divmod(i, cols)
        ox, oy = c * tile_px, r * (tile_px + lab_h)
        parts.extend(
            _overlay_elements(
                t["jpeg"], t["cx"], t["cy"], t["half"], tile_px, t.get("target_pid"),
                t.get("parcels", []), t.get("buildings", []), t.get("addresses", []),
                ox=ox, oy=oy + lab_h, highlight_buildings=t.get("highlight", []),
                parcel_labels=t.get("parcel_labels"),
            )
        )
        lines = str(t.get("label", "")).split("\n")[:2]
        for li, line in enumerate(lines):
            parts.append(
                f'<text x="{ox+6}" y="{oy+15+li*16}" fill="{"#00e5ff" if li == 0 else "#ddd"}" '
                f'font-family="sans-serif" font-size="{14 if li == 0 else 12}" font-weight="bold">'
                f"{html.escape(line[:70])}</text>"
            )
        parts.append(
            f'<rect x="{ox}" y="{oy}" width="{tile_px}" height="{tile_px+lab_h}" fill="none" stroke="#333"/>'
        )
    parts.append("</svg>")
    out_svg.write_text("\n".join(parts), encoding="utf-8")
    return render_svg_to_png(out_svg, width=min(w, 1800)) or out_svg


def _context_for(nationwide: bool, cx: float, cy: float, half: float) -> dict[str, list[dict[str, Any]]]:
    x0, y0, x1, y1 = cx - half, cy - half, cx + half, cy + half
    return {
        "parcels": _safe(lambda: fetch_parcels_bbox(nationwide, x0, y0, x1, y1), []),
        "buildings": _safe(lambda: fetch_buildings_bbox(nationwide, x0, y0, x1, y1), []),
        "addresses": _safe(lambda: fetch_addresses_bbox(nationwide, x0, y0, x1, y1), []),
    }


def ortho_tile_for_match(m: dict[str, Any], half: float, size_px: int, label: str) -> dict[str, Any]:
    nationwide = m.get("crs") == "EPSG:2180"
    srs = m.get("crs") or "EPSG:2178"
    cx, cy = m["centroid_xy"]
    ctx = _context_for(nationwide, cx, cy, half)
    jpeg = _safe(lambda: fetch_orthophoto(srs, cx, cy, half, size_px), None)
    return {
        "label": label, "jpeg": jpeg, "cx": cx, "cy": cy, "half": half,
        "target_pid": m["id_dzialki"], "parcels": ctx["parcels"], "buildings": [],
        "addresses": ctx["addresses"],
        "highlight": [{"geometry": g} for g in m.get("building_geoms", [])],
    }


def render_match_sheet(
    matches: list[dict[str, Any]], out_dir: Path, top: int = 6, half: float = 32.0, size_px: int = 460,
    name: str = "ortho_sheet",
) -> Path | None:
    sel = matches[:top]

    def _label(i: int, m: dict[str, Any]) -> str:
        main = main_residential(m.get("buildings", []))
        b = f"{main['floors']}fl {on_parcel_area(main)}m2 att{effective_attached(main)}" if main else "no bldg"
        return (
            f"#{i+1} {m['id_dzialki']}  {m['area_m2']:.0f}m2"
            + (f"  s={m['score']}" if "score" in m else "")
            + f"\n{(', '.join(m.get('addrs', [])) or '-')[:34]} | {b}"
        )

    with ThreadPoolExecutor(max_workers=6) as ex:
        tiles = list(ex.map(lambda im: ortho_tile_for_match(im[1], half, size_px, _label(*im)), enumerate(sel)))
    cols = 4 if len(tiles) > 9 else 3
    return build_ortho_sheet(tiles, out_dir / f"{name}.svg", cols=cols, tile_px=size_px)


# ---------------------------------------------------------------------------
# GUGiK RCN notarised transactions (price register)
# ---------------------------------------------------------------------------


def _rcn_address(raw: str | None) -> str:
    if not raw:
        return ""
    parts = dict(p.split(":", 1) for p in raw.split(";") if ":" in p)
    street = (parts.get("UL") or "").replace("ulica ", "ul. ")
    num = parts.get("NR_PORZ") or ""
    city = parts.get("MSC") or ""
    return ", ".join(x for x in (f"{street} {num}".strip(), city) if x)


def rcn_transactions(
    e2180: float, n2180: float, half_m: float = 300.0,
    layers: tuple[str, ...] = ("ms:dzialki", "ms:budynki", "ms:lokale"), max_features: int = 1500,
) -> list[dict[str, Any]]:
    """GUGiK RCN WFS 1.1.0 transactions in a box around an EPSG:2180 point (N,E Box order handled)."""
    filt = (
        "<Filter><BBOX><PropertyName>msGeometry</PropertyName>"
        '<Box srsName="EPSG:2180">'
        f"<coordinates>{n2180-half_m:.1f},{e2180-half_m:.1f} {n2180+half_m:.1f},{e2180+half_m:.1f}</coordinates>"
        "</Box></BBOX></Filter>"
    )
    out: list[dict[str, Any]] = []
    for tn in layers:
        url = GUGIK_RCN_WFS_URL + "?" + urllib.parse.urlencode(
            {"service": "WFS", "version": "1.1.0", "request": "GetFeature", "typeName": tn,
             "srsName": "EPSG:2180", "FILTER": filt, "maxFeatures": str(max_features)}
        )
        raw, _ = http_get_bytes(url, timeout=40)
        root = ET.fromstring(raw)
        for fm in root.iter():
            if not fm.tag.endswith("featureMember"):
                continue
            for feat in fm:
                props: dict[str, str] = {}
                xy = None
                for child in feat:
                    local = child.tag.split("}", 1)[-1]
                    if local == "GEOMETRIA":
                        for g in child.iter():
                            if (g.tag.endswith("posList") or g.tag.endswith("pos")) and g.text:
                                nums = [float(v) for v in g.text.split()]
                                if len(nums) >= 2:
                                    ns, es = nums[0::2], nums[1::2]
                                    xy = (sum(es) / len(es), sum(ns) / len(ns))  # (E, N)
                                break
                    else:
                        props[local] = (child.text or "").strip()
                usable = props.get("LOK_POW_UZYT") or props.get("BUD_POW_UZYT") or ""
                rec = {
                    "layer": tn.split(":")[1],
                    "trans": props.get("TRAN_OZNACZENIE_TRANS"),
                    "date": props.get("DOK_DATA"),
                    "price": props.get("TRAN_CENA_BRUTTO") or props.get("NIER_CENA_BRUTTO"),
                    "market": props.get("TRAN_RODZAJ_RYNKU"),
                    "kind": props.get("NIER_RODZAJ"),
                    "parcel_id": props.get("DZI_ID_DZIALKI") or None,
                    "parcel_area": props.get("DZI_POW_EWID") or None,
                    "building_id": props.get("BUD_ID_BUDYNKU") or None,
                    "usable_m2": usable or None,
                    "rooms": props.get("LOK_LICZBA_IZB") or None,
                    "address": _rcn_address(props.get("DZI_ADRES") or props.get("BUD_ADRES") or props.get("LOK_ADRES")),
                    "dist_m": round(math.hypot(xy[0] - e2180, xy[1] - n2180), 1) if xy else None,
                    "xy_2180": [round(xy[0], 1), round(xy[1], 1)] if xy else None,
                }
                out.append(rec)
    return out


def _num(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def rcn_area_matches(
    records: list[dict[str, Any]], plot_area: float | None, usable: float | None,
    plot_tol_pct: float = 1.0, usable_tol_pct: float = 2.5,
) -> list[dict[str, Any]]:
    """Filter RCN records whose parcel area or usable area matches the listing."""
    hits = []
    seen: set[tuple[Any, ...]] = set()
    for r in records:
        key = (r.get("layer"), r.get("trans"), r.get("usable_m2"), r.get("parcel_id"))
        if key in seen:
            continue
        seen.add(key)
        pa, ua = _num(r.get("parcel_area")), _num(r.get("usable_m2"))
        reason = []
        if plot_area and pa and abs(pa - plot_area) <= max(2.0, plot_area * plot_tol_pct / 100.0):
            reason.append(f"plot {pa:.0f}")
        if usable and ua and abs(ua - usable) <= max(2.0, usable * usable_tol_pct / 100.0):
            reason.append(f"usable {ua:.1f}")
        if reason:
            hits.append({**r, "match": "+".join(reason)})
    hits.sort(key=lambda r: (-(len(r["match"].split("+"))), r.get("dist_m") or 1e9))
    return hits


def print_rcn(records: list[dict[str, Any]], limit: int = 12) -> None:
    for r in records[:limit]:
        print(
            f"  {r.get('date') or '-':10s} {r['layer']:7s} {str(r.get('price') or '-'):>9s} PLN "
            f"{(r.get('market') or '')[:12]:12s} parcel={r.get('parcel_id') or '-'} "
            f"pa={r.get('parcel_area') or '-'} use={r.get('usable_m2') or '-'} d={r.get('dist_m')}m "
            f"{r.get('address') or ''} {('<' + r['match'] + '>') if r.get('match') else ''}"
        )


def cmd_rcn(args: argparse.Namespace) -> int:
    e, n = wgs84_to_2180(args.lat, args.lon)
    recs = rcn_transactions(e, n, half_m=args.radius_m)
    print(f"RCN records within {args.radius_m:.0f} m box: {len(recs)}")
    if args.plot_area or args.usable:
        recs = rcn_area_matches(recs, args.plot_area, args.usable)
        print(f"Area-matching records: {len(recs)}")
    else:
        recs.sort(key=lambda r: r.get("dist_m") or 1e9)
    print_rcn(recs, args.limit)
    if args.out:
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / "rcn.json").write_text(json.dumps(recs, indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


# ---------------------------------------------------------------------------
# Parcel dossier / address resolution
# ---------------------------------------------------------------------------


def _parse_nested_parens(s: str, i: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    buf = ""
    i += 1
    while i < len(s):
        c = s[i]
        if c == "(":
            sub, i = _parse_nested_parens(s, i)
            items.append(sub)
            continue
        if c == ")":
            if buf.strip():
                items.append(buf.strip())
            return items, i + 1
        if c == ",":
            if buf.strip():
                items.append(buf.strip())
            buf = ""
        else:
            buf += c
        i += 1
    return items, i


def wkt_to_multipolygon(wkt: str) -> list[Any]:
    """Parse POLYGON / MULTIPOLYGON WKT (optionally 'SRID=...;' prefixed) into MultiPolygon coords."""
    body = wkt.split(";", 1)[-1].strip()
    start = body.index("(")
    tree, _ = _parse_nested_parens(body, start)

    def ring(lst: list[str]) -> list[list[float]]:
        return [[float(a), float(b)] for a, b in (pt.split()[:2] for pt in lst)]

    if body.upper().startswith("MULTIPOLYGON"):
        return [[ring(r) for r in poly] for poly in tree]
    return [[ring(r) for r in tree]]


def uug_reverse_address(lat: float, lon: float) -> dict[str, Any] | None:
    """GUGiK UUG reverse geocoder (nationwide PRG address points, includes postcode)."""
    url = (
        "https://services.gugik.gov.pl/uug/?request=GetAddressReverse&srid=4326&location="
        + urllib.parse.quote(f"POINT({lon:.7f} {lat:.7f})")
    )
    try:
        raw, _ = http_get_bytes(url, timeout=15, retries=2)
        data = json.loads(raw.decode("utf-8"))
        res = (data.get("results") or {}).get("1")
        if not res:
            return None
        street = (res.get("street") or "").replace("ulica ", "ul. ")
        label = f"{street} {res.get('number') or ''}".strip()
        return {
            "label": label or (res.get("city") or ""),
            "postcode": res.get("code"),
            "city": res.get("city"),
            "distance_m": _num(res.get("distance")),
        }
    except Exception:
        return None


def is_warsaw_point(lat: float, lon: float) -> bool:
    """ULDK parcel TERYT check (1465 = Warszawa) with a bbox fallback."""
    try:
        raw, _ = http_get_bytes(
            GUGIK_ULDK_URL + "?" + urllib.parse.urlencode(
                {"request": "GetParcelByXY", "xy": f"{lon},{lat},4326", "result": "id"}
            ),
            timeout=15, retries=2,
        )
        lines = raw.decode("utf-8", errors="replace").splitlines()
        if len(lines) >= 2 and lines[0].strip() == "0":
            return lines[1].strip().startswith("1465")
    except Exception:
        pass
    return 52.097 <= lat <= 52.368 and 20.851 <= lon <= 21.271


def load_parcel_feature(pid: str) -> tuple[dict[str, Any] | None, bool]:
    """Return (feature, nationwide) for an ID_DZIALKI via Warsaw WFS or ULDK."""
    if pid.startswith("1465"):
        res = warsaw_wfs_query("wfs:dzialki", f"ID_DZIALKI='{pid}'")
        feats = res.get("features", [])
        return (feats[0] if feats else None), False
    raw, _ = http_get_bytes(
        GUGIK_ULDK_URL + "?" + urllib.parse.urlencode(
            {"request": "GetParcelById", "id": pid, "result": "id,geom_wkt", "srid": "2180"}
        ),
        timeout=20,
    )
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if len(lines) < 2 or lines[0].strip() != "0":
        return None, True
    wkt = lines[1].split("|", 1)[1]
    mp = wkt_to_multipolygon(wkt)
    return {"type": "Feature", "properties": {"ID_DZIALKI": pid},
            "geometry": {"type": "MultiPolygon", "coordinates": mp}}, True


def resolve_parcel(pid: str, with_rcn: bool = False, with_neighbours: bool = True) -> dict[str, Any]:
    """Everything needed to report/save a parcel: area, buildings, address, WGS84 point, links."""
    feat, nationwide = load_parcel_feature(pid)
    if feat is None:
        raise SystemExit(f"Parcel not found: {pid}")
    p_mp = geometry_to_multipolygon(feat["geometry"])
    minx, miny, maxx, maxy = coords_bbox(p_mp)
    bfeats = fetch_buildings_bbox(nationwide, minx - 3, miny - 3, maxx + 3, maxy + 3)
    blds = summarize_buildings(p_mp, bfeats)
    main = main_residential(blds)
    px, py = (main["centroid_xy"] if main else inner_point(p_mp))
    to_wgs = epsg2180_to_wgs84 if nationwide else epsg2178_to_wgs84
    lat, lon = to_wgs(px, py)

    addr_label, postcode, addr_src = "", None, None
    inside: list[str] = []
    if not nationwide:
        afs = fetch_addresses_bbox(False, minx - 40, miny - 40, maxx + 40, maxy + 40)
        best = None
        for af in afs:
            ax, ay = af["geometry"]["coordinates"][:2]
            lab = _addr_label(af.get("properties", {}))
            if point_in_multipolygon(ax, ay, p_mp):
                inside.append(lab)
                if best is None or best[0] > 0:
                    best = (0.0, af)
            else:
                d = math.hypot(ax - px, ay - py)
                if d <= 40 and (best is None or d < best[0]):
                    best = (d, af)
        if best:
            pr = best[1]["properties"]
            addr_label, postcode = _addr_label(pr), pr.get("KOD_POCZTOWY")
            addr_src = "inside parcel" if best[0] == 0 else f"nearest point {best[0]:.0f} m"
    city = "Warszawa" if not nationwide else None
    if not addr_label:
        uug = uug_reverse_address(lat, lon)
        if uug:
            addr_label, postcode, city = uug["label"], uug.get("postcode"), uug.get("city")
            addr_src = f"GUGiK UUG reverse ({uug.get('distance_m') or 0:.0f} m)"
    gmina = (feat.get("properties", {}).get("NAZWA_GMINY") or "").replace("Dzielnica ", "")
    full = addr_label
    if postcode or city:
        full += ", " + " ".join(x for x in (postcode, city) if x)
    if gmina and not nationwide:
        full += f" ({gmina})"

    neighbours: list[dict[str, Any]] = []
    if with_neighbours:
        for nf in fetch_parcels_bbox(nationwide, minx - 2, miny - 2, maxx + 2, maxy + 2):
            nid = nf.get("properties", {}).get("ID_DZIALKI")
            if not nid or nid == pid:
                continue
            try:
                n_mp = geometry_to_multipolygon(nf["geometry"])
            except ValueError:
                continue
            if polygons_touch(p_mp, n_mp, tol_m=0.4):
                neighbours.append({"id": nid, "area_m2": round(multipolygon_area(n_mp), 1)})

    rcn: list[dict[str, Any]] = []
    if with_rcn:
        e2, n2 = wgs84_to_2180(lat, lon)
        try:
            recs = rcn_transactions(e2, n2, half_m=70)
            akey = _street_key(addr_label) if addr_label else ""
            rcn = [
                r for r in recs
                if r.get("parcel_id") == pid
                or (main and r.get("building_id") == main.get("id"))
                or (akey and _street_key(r.get("address", "").split(",")[0]) == akey)
            ]
        except Exception as exc:
            rcn = [{"error": str(exc)[:200]}]

    return {
        "parcel_id": pid,
        "nationwide": nationwide,
        "area_m2": round(multipolygon_area(p_mp), 2),
        "gmina": gmina or None,
        "obreb": feat.get("properties", {}).get("NUMER_OBREBU"),
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "point_source": "main building centroid" if main else "parcel inner point",
        "address": full.strip(", "),
        "address_source": addr_src,
        "addresses_inside": inside,
        "building_id": main.get("id") if main else None,
        "buildings": [{k: v for k, v in b.items() if k != "geom"} for b in blds],
        "neighbours": neighbours,
        "rcn": rcn,
        "google_maps": f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}",
        "geoportal": f"https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel={pid}",
    }


def cmd_parcel_info(args: argparse.Namespace) -> int:
    for pid in args.parcel_id:
        info = resolve_parcel(pid, with_rcn=args.rcn)
        if args.json:
            print(json.dumps(info, indent=1, ensure_ascii=False))
            continue
        print(f"=== {pid} ({'nationwide' if info['nationwide'] else 'Warsaw'}) ===")
        print(f"  Area:        {info['area_m2']} m2 | gmina={info['gmina']} obreb={info['obreb']}")
        print(f"  Address:     {info['address'] or '-'}  [{info['address_source']}]  inside={info['addresses_inside']}")
        print(f"  Point WGS84: {info['lat']}, {info['lon']}  ({info['point_source']})")
        for b in info["buildings"]:
            print(
                f"  Building:    {b['id']} rodzaj={b['rodzaj']} floors={b['floors']} footprint={b['area']} m2 "
                f"share_on_parcel={b.get('share')} attached={b['attached']} span={b['span']} arc={b['arc']}"
            )
        if info["neighbours"]:
            print("  Neighbours:  " + ", ".join(f"{n['id']} ({n['area_m2']:.0f}m2)" for n in info["neighbours"][:10]))
        if args.rcn:
            print(f"  RCN sales:   {len(info['rcn'])}")
            print_rcn(info["rcn"], 8)
        print(f"  Google Maps: {info['google_maps']}")
        print(f"  Geoportal:   {info['geoportal']}")
        if args.listing_url:
            print(
                "  Save (after visual confirmation): python3 find_plot.py update-dreamhome "
                f"--listing-url \"{args.listing_url}\" --parcel-id \"{pid}\" --confidence high "
                "--summary \"<evidence>\""
            )
    return 0


# ---------------------------------------------------------------------------
# around / street / buildings
# ---------------------------------------------------------------------------


def _point_xy(lat: float, lon: float, nationwide: bool) -> tuple[float, float]:
    return wgs84_to_2180(lat, lon) if nationwide else wgs84_to_2178(lat, lon)


def cmd_around(args: argparse.Namespace) -> int:
    nationwide = args.nationwide or not is_warsaw_point(args.lat, args.lon)
    cx, cy = _point_xy(args.lat, args.lon, nationwide)
    r = float(args.radius_m)
    ctx = _context_for(nationwide, cx, cy, r)
    rows = []
    for pf in ctx["parcels"]:
        try:
            p_mp = geometry_to_multipolygon(pf["geometry"])
        except ValueError:
            continue
        a = multipolygon_area(p_mp)
        if args.min_area and a < args.min_area or args.max_area and a > args.max_area:
            continue
        blds = summarize_buildings(p_mp, ctx["buildings"], args.floors)
        if args.floors is not None and not blds:
            continue
        px, py = inner_point(p_mp)
        addrs = [
            _addr_label(af["properties"]) for af in ctx["addresses"]
            if point_in_multipolygon(af["geometry"]["coordinates"][0], af["geometry"]["coordinates"][1], p_mp)
        ]
        if args.street and not any(_street_key(args.street) in _street_key(x) for x in addrs):
            continue
        to_wgs = epsg2180_to_wgs84 if nationwide else epsg2178_to_wgs84
        lat, lon = to_wgs(px, py)
        rows.append({
            "id_dzialki": pf["properties"].get("ID_DZIALKI"), "area_m2": round(a, 2),
            "crs": "EPSG:2180" if nationwide else "EPSG:2178", "centroid_xy": [round(px, 2), round(py, 2)],
            "lat": round(lat, 6), "lon": round(lon, 6), "dist_m": round(math.hypot(px - cx, py - cy), 1),
            "addrs": addrs, "buildings": [{k: v for k, v in b.items() if k != "geom"} for b in blds],
            "building_geoms": [b["geom"] for b in blds], "parcel_geom": pf["geometry"],
        })
    rows.sort(key=lambda m: m["dist_m"])
    print(f"{len(rows)} parcels within {r:.0f} m box of {args.lat},{args.lon} ({'nationwide' if nationwide else 'Warsaw'})")
    print_candidate_table(rows[: args.limit])
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "around.json").write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
        if args.ortho:
            half = min(r, 150.0)
            jpeg = fetch_orthophoto("EPSG:2180" if nationwide else "EPSG:2178", cx, cy, half, 1000)
            labels = {m["id_dzialki"]: str(i + 1) for i, m in enumerate(rows[: args.limit])}
            tile = {"label": f"around {args.lat:.5f},{args.lon:.5f} +-{half:.0f} m (numbers = table rows)",
                    "jpeg": jpeg, "cx": cx, "cy": cy, "half": half, "target_pid": None,
                    "parcels": ctx["parcels"], "buildings": ctx["buildings"], "addresses": ctx["addresses"],
                    "parcel_labels": labels}
            png = build_ortho_sheet([tile], out / "around_ortho.svg", cols=1, tile_px=1000)
            print(f"Ortho overlay: {png}")
    return 0


def cmd_street(args: argparse.Namespace) -> int:
    name = args.name.replace("'", "''")
    cql = f"NAZWA_ULICY ILIKE '%{name}%'"
    if args.numbers:
        nums = [n.strip().replace("'", "") for n in args.numbers.split(",") if n.strip()]
        cql += " AND NUMER_PORZADKOWY IN (" + ",".join(f"'{n}'" for n in nums) + ")"
    pts = warsaw_wfs_query("wfs:punkty_adresowe", cql).get("features", [])
    print(f"{len(pts)} Warsaw address points match {args.name!r}")
    pts = pts[: args.limit]
    pin_xy = wgs84_to_2178(args.pin_lat, args.pin_lon) if args.pin_lat is not None else None

    def one(af: dict[str, Any]) -> dict[str, Any] | None:
        ax, ay = af["geometry"]["coordinates"][:2]
        feats = warsaw_wfs_query("wfs:dzialki", _bbox_cql("GEOMETRY", ax - 0.5, ay - 0.5, ax + 0.5, ay + 0.5)).get("features", [])
        for pf in feats:
            if point_in_multipolygon(ax, ay, geometry_to_multipolygon(pf["geometry"])):
                m = enrich_parcel(pf, False, pin_xy, include_empty=True)
                if m:
                    m["address_point"] = _addr_label(af["properties"])
                return m
        return None

    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = [m for m in ex.map(lambda a: _safe(lambda: one(a), None), pts) if m]
    seen: set[str] = set()
    uniq = []
    for m in rows:
        if m["id_dzialki"] not in seen:
            seen.add(m["id_dzialki"])
            uniq.append(m)
    if args.area:
        uniq = [m for m in uniq if abs(m["area_m2"] - args.area) <= args.tol]
    uniq.sort(key=lambda m: (abs(m["area_m2"] - args.area) if args.area else 0, m.get("dist_m") or 0))
    print_candidate_table(uniq)
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "street.json").write_text(json.dumps(uniq, indent=1, ensure_ascii=False), encoding="utf-8")
        _write_search_outputs(uniq, out, print_top=0) if args.as_matches else None
    return 0


def cmd_buildings(args: argparse.Namespace) -> int:
    lo, hi = (float(x) for x in args.footprint.split(":"))
    nationwide = False
    if args.lat is not None:
        nationwide = args.nationwide or not is_warsaw_point(args.lat, args.lon)
    feats: list[dict[str, Any]] = []
    if nationwide:
        cx, cy = wgs84_to_2180(args.lat, args.lon)
        r = min(float(args.radius_m), 1500.0)
        n = max(1, math.ceil(2 * r / 500.0))
        st = 2 * r / n
        tiles = [(cx - r + i * st, cy - r + j * st, cx - r + (i + 1) * st, cy - r + (j + 1) * st)
                 for i in range(n) for j in range(n)]
        with ThreadPoolExecutor(max_workers=8) as ex:
            for fs in ex.map(lambda t: _safe(lambda: gugik_egib_wfs_tile("ms:budynki", t), []), tiles):
                feats.extend(fs)
    else:
        clauses = [f"area(GEOMETRY) BETWEEN {lo:.1f} AND {hi:.1f}"]
        if args.rodzaj:
            clauses.append(f"RODZAJ='{args.rodzaj}'")
        if args.floors is not None:
            clauses.append(f"KONDYGNACJE_NADZIEMNE={int(args.floors)}")
        if args.lat is not None:
            cx, cy = wgs84_to_2178(args.lat, args.lon)
            r = float(args.radius_m)
            clauses.insert(0, _bbox_cql("GEOMETRY", cx - r, cy - r, cx + r, cy + r))
        elif args.district:
            clauses.insert(0, f"ID_BUDYNKU LIKE '{resolve_warsaw_teryt(args.district)}.%'")
            cx = cy = None  # type: ignore[assignment]
        else:
            raise SystemExit("Provide --lat/--lon or --district")
        feats = warsaw_wfs_query("wfs:budynki", " AND ".join(clauses)).get("features", [])
    rows = []
    seen: set[str] = set()
    for bf in feats:
        pr = bf.get("properties", {})
        bid = pr.get("ID_BUDYNKU")
        if bid in seen:
            continue
        seen.add(bid)
        mp = geometry_to_multipolygon(bf["geometry"])
        a = multipolygon_area(mp)
        try:
            fl = int(float(pr.get("KONDYGNACJE_NADZIEMNE"))) if pr.get("KONDYGNACJE_NADZIEMNE") not in (None, "") else None
        except (TypeError, ValueError):
            fl = None
        if not (lo <= a <= hi) or (args.floors is not None and fl != args.floors):
            continue
        if args.rodzaj and nationwide and (pr.get("RODZAJ") or "") != args.rodzaj:
            continue
        bx, by = polygon_centroid(mp[0][0])
        d = math.hypot(bx - cx, by - cy) if args.lat is not None else 0.0
        rows.append({"id": bid, "floors": fl, "area": round(a, 1), "xy": [bx, by], "dist_m": round(d, 1),
                     "geom": bf["geometry"], "arc": arc_score(mp)})
    rows.sort(key=lambda r: r["dist_m"])
    rows = rows[: args.limit]

    def ctx_row(r: dict[str, Any]) -> dict[str, Any]:
        bx, by = r["xy"]
        ctx = _context_for(nationwide, bx, by, 25.0)
        b_mp = geometry_to_multipolygon(r["geom"])
        r["attached"] = sum(
            1 for of in ctx["buildings"]
            if of.get("properties", {}).get("ID_BUDYNKU") != r["id"]
            and polygons_touch(b_mp, geometry_to_multipolygon(of["geometry"]))
        )
        r["parcel"] = None
        for pf in ctx["parcels"]:
            p_mp = geometry_to_multipolygon(pf["geometry"])
            if point_in_multipolygon(bx, by, p_mp):
                r["parcel"] = {"id": pf["properties"].get("ID_DZIALKI"), "area_m2": round(multipolygon_area(p_mp), 1)}
                r["addrs"] = [_addr_label(af["properties"]) for af in ctx["addresses"]
                              if point_in_multipolygon(*af["geometry"]["coordinates"][:2], p_mp)]
                break
        r["_ctx"] = ctx
        return r

    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = list(ex.map(lambda r: _safe(lambda: ctx_row(r), r), rows))
    want = {"semi-detached": lambda a: a == 1, "terraced": lambda a: a >= 1, "detached": lambda a: a == 0}
    if args.type in want:
        rows = [r for r in rows if want[args.type](r.get("attached", 0))]
    print(f"{len(rows)} buildings ({lo:.0f}-{hi:.0f} m2 footprint, floors={args.floors}, type={args.type})")
    for i, r in enumerate(rows, 1):
        p = r.get("parcel") or {}
        print(f"{i:2d}. d={r['dist_m']:6.0f}m {r['id']:28s} {r['floors']}fl {r['area']:6.1f}m2 att={r.get('attached')} "
              f"arc={r['arc']} parcel={p.get('id')} ({p.get('area_m2')}m2) {', '.join(r.get('addrs', []))[:40]}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "buildings.json").write_text(
            json.dumps([{k: v for k, v in r.items() if k not in ("geom", "_ctx")} for r in rows], indent=1, ensure_ascii=False),
            encoding="utf-8")
        if not args.no_sheet and rows:
            srs = "EPSG:2180" if nationwide else "EPSG:2178"
            sel = rows[: args.sheet_top]

            def tile(ir: tuple[int, dict[str, Any]]) -> dict[str, Any]:
                i, r = ir
                bx, by = r["xy"]
                ctx = r.get("_ctx") or {"parcels": [], "addresses": []}
                p = r.get("parcel") or {}
                return {"label": f"#{i+1} {r['floors']}fl {r['area']:.0f}m2 att{r.get('attached')}\n"
                                 f"{p.get('id')} {', '.join(r.get('addrs', []))[:30]}",
                        "jpeg": _safe(lambda: fetch_orthophoto(srs, bx, by, args.half_span_m, 320), None),
                        "cx": bx, "cy": by, "half": args.half_span_m, "target_pid": p.get("id"),
                        "parcels": ctx["parcels"], "addresses": ctx["addresses"],
                        "highlight": [{"geometry": r["geom"]}]}

            with ThreadPoolExecutor(max_workers=6) as ex:
                tiles = list(ex.map(tile, enumerate(sel)))
            png = build_ortho_sheet(tiles, out / "buildings_sheet.svg", cols=4, tile_px=320)
            print(f"Building sheet (1 image, {len(tiles)} tiles): {png}")
    return 0


# ---------------------------------------------------------------------------
# ortho
# ---------------------------------------------------------------------------


def cmd_ortho(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    half_span = float(args.half_span_m)
    size_px = int(args.size)

    if args.lat is not None and args.lon is not None and not args.parcel_id and not args.from_matches:
        nationwide = not is_warsaw_point(args.lat, args.lon)
        cx, cy = _point_xy(args.lat, args.lon, nationwide)
        ctx = _context_for(nationwide, cx, cy, half_span)
        jpeg = fetch_orthophoto("EPSG:2180" if nationwide else "EPSG:2178", cx, cy, half_span, size_px)
        tile = {"label": f"{args.lat:.5f},{args.lon:.5f} +-{half_span:.0f} m", "jpeg": jpeg, "cx": cx, "cy": cy,
                "half": half_span, "target_pid": None, "parcels": ctx["parcels"], "buildings": ctx["buildings"],
                "addresses": ctx["addresses"]}
        png = build_ortho_sheet([tile], out_dir / f"area_{args.lat:.5f}_{args.lon:.5f}.svg", cols=1, tile_px=size_px)
        print(f"Area overlay: {png}")
        return 0

    parcel_ids: list[str] = list(args.parcel_id or [])
    if args.from_matches:
        loaded = json.loads(Path(args.from_matches).read_text(encoding="utf-8"))
        start = max(0, int(getattr(args, "offset", 0) or 0))
        for m in loaded[start : start + args.top]:
            if m["id_dzialki"] not in parcel_ids:
                parcel_ids.append(m["id_dzialki"])
    if not parcel_ids:
        raise SystemExit("Provide --parcel-id <ID>, --from-matches <matches.json>, or --lat/--lon")

    def one(pid: str) -> dict[str, Any] | None:
        feat, nationwide = load_parcel_feature(pid)
        if feat is None:
            print(f"Parcel not found: {pid}")
            return None
        srs = "EPSG:2180" if nationwide else "EPSG:2178"
        p_mp = geometry_to_multipolygon(feat["geometry"])
        cx, cy = inner_point(p_mp)
        ctx = _context_for(nationwide, cx, cy, half_span)
        target_b = [bf for bf in ctx["buildings"]
                    if point_in_multipolygon(*polygon_centroid(geometry_to_multipolygon(bf["geometry"])[0][0]), p_mp)]
        jpeg = fetch_orthophoto(srs, cx, cy, half_span, size_px)
        safe = pid.replace("/", "_")
        (out_dir / f"{safe}.jpg").write_bytes(jpeg)
        svg = build_ortho_overlay_svg(jpeg, cx, cy, half_span, size_px, pid, ctx["parcels"], target_b, ctx["addresses"])
        svg_path = out_dir / f"{safe}_overlay.svg"
        svg_path.write_text(svg, encoding="utf-8")
        png_path = render_svg_to_png(svg_path)
        to_wgs = epsg2180_to_wgs84 if nationwide else epsg2178_to_wgs84
        lat, lon = to_wgs(cx, cy)
        addrs = [_addr_label(af["properties"]) for af in ctx["addresses"]
                 if point_in_multipolygon(*af["geometry"]["coordinates"][:2], p_mp)]
        lines = [f"=== {pid} ===", f"  Area ({srs}): {multipolygon_area(p_mp):.2f} m2",
                 f"  Centroid WGS84: {lat:.6f}, {lon:.6f}", f"  Addresses:      {addrs}"]
        for bf in target_b:
            bp = bf["properties"]
            ba = multipolygon_area(geometry_to_multipolygon(bf["geometry"]))
            lines.append(f"  Building:       {bp.get('ID_BUDYNKU')} | rodzaj={bp.get('RODZAJ')} "
                         f"| floors={bp.get('KONDYGNACJE_NADZIEMNE')} | footprint={ba:.2f} m2")
        lines.append(f"  Overlay:        {png_path or svg_path}")
        if args.check_rcn:
            e2180, n2180 = wgs84_to_2180(lat, lon)
            lines.append(f"  RCN nearby:     {query_rcn_around(e2180, n2180)}")
        print("\n".join(lines))
        return {"label": f"{pid}  {multipolygon_area(p_mp):.0f}m2\n{', '.join(addrs)[:40]}", "jpeg": jpeg,
                "cx": cx, "cy": cy, "half": half_span, "target_pid": pid, "parcels": ctx["parcels"],
                "addresses": ctx["addresses"], "highlight": target_b}

    with ThreadPoolExecutor(max_workers=6) as ex:
        tiles = [t for t in ex.map(lambda p: _safe(lambda: one(p), None), parcel_ids) if t]
    if len(tiles) > 1:
        png = build_ortho_sheet(tiles, out_dir / "ortho_sheet.svg", cols=3, tile_px=min(size_px, 460))
        print(f"Combined sheet (read this ONE image instead of each overlay): {png}")
    return 0


# ---------------------------------------------------------------------------
# auto (one-shot fast path)
# ---------------------------------------------------------------------------


def _feat_area_xy(f: dict[str, Any]) -> tuple[float, float, float]:
    mp = geometry_to_multipolygon(f["geometry"])
    x, y = ring_centroid(mp[0][0])
    return multipolygon_area(mp), x, y


def dedup_pins(pins: list[tuple[float, float]], min_sep_m: float = 80.0) -> list[tuple[float, float]]:
    """Keep distinct (lat, lon) pins separated by at least min_sep_m."""
    out: list[tuple[float, float]] = []
    for lat, lon in pins:
        if all(haversine_m(lat, lon, a, b) >= min_sep_m for a, b in out):
            out.append((lat, lon))
    return out


def _street_query_stem(mention: str) -> str:
    """Build a short Polish-declension-tolerant substring for WFS NAZWA_ULICY ILIKE."""
    toks = [t for t in mention.strip().split() if len(t) >= 3]
    if not toks:
        return ""
    word = toks[-1] if len(toks) > 1 and len(toks[-1]) >= 4 else toks[0]
    if len(word) > 5:
        word = re.sub(r"(?:iej|ej|ego|iego|ów|ow|ach|ami|om|ą|ę|a|y|i|e|u)$", "", word, flags=re.I)
    elif len(word) >= 4:
        word = re.sub(r"(?:ej|a|y|i|e)$", "", word, flags=re.I)
    return word.replace("'", "''") if len(word) >= 3 else ""


def _fetch_street_parcels_warsaw(
    street_mentions: list[str],
    pins_xy: list[tuple[float, float]],
    radius_m: float,
    area: float | None,
    want_double: bool,
) -> list[dict[str, Any]]:
    """Fetch Warsaw parcels along mentioned streets near the listing pin(s) via batched BBOXes."""
    stems: list[str] = []
    for m in street_mentions[:4]:
        st = _street_query_stem(m)
        if st and st.lower() not in {x.lower() for x in stems}:
            stems.append(st)
    if not stems:
        return []

    bbox_clause = ""
    if pins_xy:
        xs = [p[0] for p in pins_xy]
        ys = [p[1] for p in pins_xy]
        pad = radius_m + 1000.0
        bbox_clause = f" AND {_bbox_cql('SHAPE', min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)}"

    pts: list[tuple[float, float]] = []
    seen_pt: set[tuple[int, int]] = set()
    for st in stems[:3]:
        cql = f"NAZWA_ULICY ILIKE '%{st}%'{bbox_clause}"
        feats = _safe(lambda c=cql: warsaw_wfs_query("wfs:punkty_adresowe", c).get("features", []), [])
        for af in feats:
            coords = af.get("geometry", {}).get("coordinates") or []
            if len(coords) < 2:
                continue
            ax, ay = float(coords[0]), float(coords[1])
            key = (int(ax // 2), int(ay // 2))
            if key not in seen_pt:
                seen_pt.add(key)
                pts.append((ax, ay))
    if not pts:
        return []
    if pins_xy:
        pts.sort(key=lambda xy: _min_pin_dist(xy[0], xy[1], pins_xy) or 0.0)
    pts = pts[:320]

    chunks = [pts[i : i + 25] for i in range(0, len(pts), 25)]

    def _chunk_parcels(ch: list[tuple[float, float]]) -> list[tuple[dict[str, Any], list[tuple[float, float]]]]:
        cql = " OR ".join(_bbox_cql("GEOMETRY", x - 0.5, y - 0.5, x + 0.5, y + 0.5) for x, y in ch)
        flist = _safe(lambda: warsaw_wfs_query("wfs:dzialki", cql).get("features", []), [])
        return [(pf, ch) for pf in flist]

    found: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for pairs in ex.map(_chunk_parcels, chunks):
            for pf, ch in pairs:
                pid = pf.get("properties", {}).get("ID_DZIALKI")
                if not pid or pid in found:
                    continue
                mp = geometry_to_multipolygon(pf["geometry"])
                # Keep only parcels that actually contain one of the street's address points
                if not any(point_in_multipolygon(ax, ay, mp) for ax, ay in ch):
                    continue
                a = multipolygon_area(mp)
                if not (80.0 <= a <= 40000.0):
                    continue
                x, y = ring_centroid(mp[0][0])
                d = _min_pin_dist(x, y, pins_xy)
                near = d is not None and d <= 450.0
                area_ok = (
                    area is None
                    or abs(a - area) / area <= 0.40
                    or (want_double and abs(a - 2.0 * area) / (2.0 * area) <= 0.25)
                )
                if near or area_ok:
                    found[pid] = pf
    return list(found.values())


def _fetch_building_fp_parcels_warsaw(
    usable_m2: float | None,
    storeys_est: int | None,
    pins_xy: list[tuple[float, float]],
    want_double: bool,
    radius_m: float = 1000.0,
) -> list[dict[str, Any]]:
    """Find Warsaw parcels containing residential buildings matching usable/storeys near pins.

    Recovers listings whose broker-quoted plot area is missing, rounded by 10-35%, or composite.
    """
    if not usable_m2 or not pins_xy:
        return []
    exp = float(usable_m2) / float(storeys_est or 2)
    # Gross EGiB footprint often exceeds usable/storeys (walls, garage, stairs -> 0.55x..1.70x)
    lo1, hi1 = max(45.0, exp * 0.55), exp * 1.70
    area_clause = f"area(GEOMETRY) BETWEEN {lo1:.1f} AND {hi1:.1f}"
    if want_double:
        lo2, hi2 = max(90.0, exp * 1.60), exp * 2.75
        area_clause = f"({area_clause} OR area(GEOMETRY) BETWEEN {lo2:.1f} AND {hi2:.1f})"
    xs = [p[0] for p in pins_xy[:3]]
    ys = [p[1] for p in pins_xy[:3]]
    bbox_cql = _bbox_cql("GEOMETRY", min(xs) - radius_m, min(ys) - radius_m, max(xs) + radius_m, max(ys) + radius_m)
    cql = f"{bbox_cql} AND RODZAJ='m' AND {area_clause}"
    bfeats = _safe(lambda: warsaw_wfs_query("wfs:budynki", cql).get("features", []), [])
    scored_pts: list[tuple[float, float, float]] = []
    for bf in bfeats:
        try:
            mp = geometry_to_multipolygon(bf["geometry"])
        except (KeyError, ValueError):
            continue
        ba = multipolygon_area(mp)
        bx, by = polygon_centroid(mp[0][0])
        d = _min_pin_dist(bx, by, pins_xy) or 0.0
        if d > radius_m * 1.15:
            continue
        fit = min(abs(ba - exp) / exp, abs(ba - 2.0 * exp) / (2.0 * exp) + 0.08 if want_double else 9.0)
        scored_pts.append((fit + d / 750.0, bx, by))
    scored_pts.sort(key=lambda r: r[0])
    pts = [(x, y) for _, x, y in scored_pts[:130]]
    if not pts:
        return []
    chunks = [pts[i : i + 25] for i in range(0, len(pts), 25)]

    def _chunk_p(ch: list[tuple[float, float]]) -> list[tuple[dict[str, Any], list[tuple[float, float]]]]:
        cq = " OR ".join(_bbox_cql("GEOMETRY", x - 0.5, y - 0.5, x + 0.5, y + 0.5) for x, y in ch)
        flist = _safe(lambda: warsaw_wfs_query("wfs:dzialki", cq).get("features", []), [])
        return [(pf, ch) for pf in flist]

    found: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for pairs in ex.map(_chunk_p, chunks):
            for pf, ch in pairs:
                pid = pf.get("properties", {}).get("ID_DZIALKI")
                if not pid or pid in found:
                    continue
                mp = geometry_to_multipolygon(pf["geometry"])
                # Strictly keep only parcels that actually contain one of the matched building centroids
                if any(point_in_multipolygon(bx, by, mp) for bx, by in ch):
                    found[pid] = pf
    return list(found.values())


def detect_composite_parcels(
    matches: list[dict[str, Any]],
    pool: dict[str, list[Any]],
    target_area: float | None,
    in_warsaw: bool,
) -> int:
    """Detect touching 2-parcel (or consecutive split) sums matching target_area +-2.5%.

    Catches composite listings like 'main parcel + garden/driveway strip' (e.g. 373+20=393 m2,
    330+242=572 m2, 264+155=419 m2, or 4 consecutive splits 12/15..12/18=1592 m2).
    """
    if not target_area or target_area < 80.0:
        return 0
    tol = max(4.0, 0.025 * target_area)
    # Build candidate pool of all known parcels + fetch immediate neighbours for sub-area candidates
    sub_cands = [
        m for m in matches
        if 0.20 * target_area <= m["area_m2"] <= 0.96 * target_area
        and m.get("buildings")
        and ((m.get("dist_m") is not None and m["dist_m"] <= 1150.0) or "street" in (m.get("sources") or []))
    ]
    if not sub_cands:
        return 0

    all_p: dict[str, tuple[list[Any], float, tuple[float, float, float, float]]] = {}

    def _reg(pid: str, geom: dict[str, Any]) -> None:
        if pid in all_p:
            return
        try:
            mp = geometry_to_multipolygon(geom)
        except (KeyError, ValueError):
            return
        all_p[pid] = (mp, multipolygon_area(mp), coords_bbox(mp))

    for pid, (f, _tags) in pool.items():
        _reg(pid, f["geometry"])

    if in_warsaw:
        need = [m for m in sub_cands if "local" not in (m.get("sources") or [])][:45]
        chunks = [need[i : i + 15] for i in range(0, len(need), 15)]

        def _fetch_nb(ch: list[dict[str, Any]]) -> list[dict[str, Any]]:
            boxes = []
            for m in ch:
                mp = geometry_to_multipolygon(m["parcel_geom"])
                x0, y0, x1, y1 = coords_bbox(mp)
                boxes.append(_bbox_cql("GEOMETRY", x0 - 2.0, y0 - 2.0, x1 + 2.0, y1 + 2.0))
            return _safe(lambda: warsaw_wfs_query("wfs:dzialki", " OR ".join(boxes)).get("features", []), [])

        with ThreadPoolExecutor(max_workers=4) as ex:
            for flist in ex.map(_fetch_nb, chunks):
                for f in flist:
                    pid = f.get("properties", {}).get("ID_DZIALKI")
                    if pid:
                        _reg(pid, f["geometry"])

    hits = 0
    for m in sub_cands:
        pid = m["id_dzialki"]
        if pid not in all_p:
            _reg(pid, m["parcel_geom"])
        mp_a, area_a, bb_a = all_p[pid]
        obreb_a = pid.rsplit(".", 1)[0]
        # Gather touching neighbours in same obreb
        touching: list[tuple[str, float]] = []
        for npid, (mp_b, area_b, bb_b) in all_p.items():
            if npid == pid or not npid.startswith(obreb_a + "."):
                continue
            if not _bbox_overlaps(bb_a, bb_b, pad=0.6):
                continue
            if polygons_touch(mp_a, mp_b, tol_m=0.5):
                touching.append((npid, area_b))
        best: tuple[float, float, list[str]] | None = None
        for npid, area_b in touching:
            s = area_a + area_b
            err = abs(s - target_area)
            if err <= tol and (best is None or err < best[0]):
                best = (err, s, [npid.rsplit(".", 1)[-1]])
        # Also check same-parent-split group (e.g. 12/15 + 12/16 + 12/17 + 12/18)
        if best is None and "/" in pid:
            base = pid.rsplit("/", 1)[0] + "/"
            siblings = [
                (spid, sa) for spid, (_smp, sa, sbb) in all_p.items()
                if spid.startswith(base) and _bbox_overlaps(bb_a, sbb, pad=45.0)
            ]
            if 2 <= len(siblings) <= 6:
                tot = sum(sa for _, sa in siblings)
                err = abs(tot - target_area)
                if err <= tol:
                    best = (err, tot, [sp.rsplit(".", 1)[-1] for sp, _ in siblings if sp != pid])
        if best is not None:
            m["composite_sum"] = round(best[1], 2)
            m["composite_partners"] = best[2]
            hits += 1
    return hits


def suggest_offplan_web_queries(info: dict[str, Any]) -> list[str]:
    """Generate 2-3 high-signal web queries for off-plan / unsubdivided developer estates."""
    fp = info.get("fingerprint", {})
    loc = fp.get("neighbourhood") or fp.get("warsaw_district") or fp.get("suburb_commune") or "Warszawa"
    usable = info.get("usable_area_m2")
    u2 = fp.get("usable_2dec") or []
    estates = fp.get("estate_names") or []
    streets = fp.get("street_mentions") or []
    queries: list[str] = []
    if estates:
        queries.append(f'"{estates[0]}" {loc} ulica OR adres OR działka OR domy')
    if u2:
        queries.append(f'"{u2[0]}" "{loc}" dom OR bliźniak OR inwestycja OR dane.gov.pl')
    elif usable:
        queries.append(f'"{int(round(usable))}" "{loc}" inwestycja OR osiedle OR deweloper ulica OR działka')
    if streets:
        queries.append(f'"{streets[0]}" "{loc}" inwestycja OR deweloper OR domy')
    return queries[:3]


def collect_candidate_pool(
    *,
    area: float | None,
    usable_m2: float | None = None,
    storeys_est: int | None = None,
    pins: list[tuple[float, float]],
    in_warsaw: bool,
    district: str | None,
    street_mentions: list[str] | None = None,
    radius_m: float = 3000.0,
    local_m: float = 260.0,
    tol: float | None = None,
    want_double: bool = True,
    is_offplan: bool = False,
) -> tuple[dict[str, list[Any]], str]:
    """Merge fast candidate sources in parallel into one pool {pid: [feature, {tags}]}.

    Sources: `area_tight` (+-1.5% within radius), `area` (+-13%), `area2x` (~2x plot for
    undivided semi-detached), `bldg_fp` (buildings matching usable/storeys within 950 m),
    `local` (every parcel near ANY grouped pin), `district` (tight area across Warsaw
    district), and `street` (parcels along mentioned streets).
    """
    pool: dict[str, list[Any]] = {}
    used: list[str] = []

    def add(feats: list[dict[str, Any]], tag: str) -> None:
        n = 0
        for f in feats:
            pid = f.get("properties", {}).get("ID_DZIALKI")
            if not pid:
                continue
            pool.setdefault(pid, [f, set()])[1].add(tag)
            n += 1
        used.append(f"{tag}:{n}")

    tol_tight = max(7.0, 0.025 * area) if area else 0.0
    tol_a = tol or (max(15.0, 0.13 * area) if area else 0.0)
    tol_2 = max(18.0, 0.07 * 2.0 * area) if area else 0.0
    lat = pins[0][0] if pins else None
    lon = pins[0][1] if pins else None

    if in_warsaw:
        pins_xy = [wgs84_to_2178(a, b) for a, b in pins]
        tasks: list[tuple[str, Any]] = []
        if pins_xy:
            xs = [p[0] for p in pins_xy]
            ys = [p[1] for p in pins_xy]
            box = (min(xs) - radius_m, min(ys) - radius_m, max(xs) + radius_m, max(ys) + radius_m)
            if area:
                tasks.append((
                    "area_tight",
                    lambda b=box: warsaw_wfs_query(
                        "wfs:dzialki", build_warsaw_parcel_cql(area, tol_tight, bbox_2178=b)
                    ).get("features", []),
                ))
                tasks.append((
                    "area",
                    lambda b=box: warsaw_wfs_query(
                        "wfs:dzialki", build_warsaw_parcel_cql(area, tol_a, bbox_2178=b)
                    ).get("features", []),
                ))
                if want_double:
                    tasks.append((
                        "area2x",
                        lambda b=box: warsaw_wfs_query(
                            "wfs:dzialki", build_warsaw_parcel_cql(2.0 * area, tol_2, bbox_2178=b)
                        ).get("features", []),
                    ))
            if usable_m2:
                b_rad = 1400.0 if not area else 950.0
                tasks.append((
                    "bldg_fp",
                    lambda r=b_rad: _fetch_building_fp_parcels_warsaw(
                        usable_m2, storeys_est, pins_xy, want_double, radius_m=r
                    ),
                ))
            loc_r = max(local_m, 400.0) if is_offplan else local_m
            for idx, (cx, cy) in enumerate(pins_xy[:4]):
                tasks.append((
                    "local" if idx == 0 else f"local_g{idx}",
                    lambda x=cx, y=cy, lr=loc_r: [
                        f for f in fetch_parcels_bbox(False, x - lr, y - lr, x + lr, y + lr)
                        if 80.0 <= _feat_area_xy(f)[0] <= 40000.0
                    ],
                ))
        if area and district:
            teryt = resolve_warsaw_teryt(district)
            tasks.append((
                "district",
                lambda t=teryt: warsaw_wfs_query(
                    "wfs:dzialki", build_warsaw_parcel_cql(area, max(5.0, 0.015 * area), teryt_prefix=t)
                ).get("features", []),
            ))
        if street_mentions:
            tasks.append((
                "street",
                lambda: _fetch_street_parcels_warsaw(
                    street_mentions, pins_xy, radius_m, None if is_offplan else area, want_double
                ),
            ))
        with ThreadPoolExecutor(max_workers=7) as ex:
            results = list(ex.map(lambda item: (item[0], _safe(item[1], [])), tasks))
        for tag, feats in results:
            norm_tag = "local" if tag.startswith("local") else tag
            add(feats, norm_tag)
    elif lat is not None and lon is not None:
        pins_xy = [wgs84_to_2180(a, b) for a, b in pins]
        cx, cy = pins_xy[0]
        r = min(radius_m, 2000.0)
        n = max(1, math.ceil(2.0 * r / 500.0))
        st = 2.0 * r / n
        tiles = [(cx - r + i * st, cy - r + j * st, cx - r + (i + 1) * st, cy - r + (j + 1) * st)
                 for i in range(n) for j in range(n)]
        allf: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=8) as ex:
            for fs in ex.map(lambda t: _safe(lambda: gugik_egib_wfs_tile("ms:dzialki", t), []), tiles):
                for f in fs:
                    allf.setdefault(f["properties"].get("ID_DZIALKI") or str(id(f)), f)
        t_hits, a_hits, a2_hits, loc = [], [], [], []
        for f in allf.values():
            a, x, y = _feat_area_xy(f)
            if area and abs(a - area) <= tol_tight:
                t_hits.append(f)
            if area and abs(a - area) <= tol_a:
                a_hits.append(f)
            if area and want_double and abs(a - 2.0 * area) <= tol_2:
                a2_hits.append(f)
            if any(abs(x - px) <= local_m and abs(y - py) <= local_m for px, py in pins_xy) and 80.0 <= a <= 40000.0:
                loc.append(f)
        add(t_hits, "area_tight")
        add(a_hits, "area")
        if want_double:
            add(a2_hits, "area2x")
        add(loc, "local")
    return pool, " ".join(used) + f" (tol {tol_a:.0f} m2)"


def preselect_pool(
    pool: dict[str, list[Any]],
    area: float | None,
    pins_xy: list[tuple[float, float]],
    local_cap: int = 75,
    area_cap: int = 185,
) -> list[tuple[dict[str, Any], set[str]]]:
    """Tiered pre-ranking so street, tight-area, and building-footprint hits are never crowded out."""
    rows = []
    for f, tags in pool.values():
        a, x, y = _feat_area_xy(f)
        d = _min_pin_dist(x, y, pins_xy)
        d_val = d if d is not None else 0.0
        rel = min(abs(a - area) / area, abs(a - 2.0 * area) / (2.0 * area) + 0.015) if area else 1.0
        rows.append((f, tags, d_val, rel))

    chosen: set[int] = set()
    sel: list[tuple[dict[str, Any], set[str]]] = []

    def take(subset: list[Any], cap: int) -> None:
        n = 0
        for r in subset:
            if n >= cap:
                break
            rid = id(r[0])
            if rid in chosen:
                continue
            chosen.add(rid)
            sel.append((r[0], r[1]))
            n += 1

    # Tier 1: mentioned street parcels (area-fit + proximity)
    take(sorted((r for r in rows if "street" in r[1]), key=lambda r: r[3] / 0.04 + r[2] / 1200.0), 140)
    # Tier 2: tight area & district matches
    take(sorted((r for r in rows if "area_tight" in r[1] or "district" in r[1]), key=lambda r: r[3] / 0.02 + r[2] / 2500.0), 140)
    # Tier 3: building-footprint matched parcels (recovers bad/missing/composite plot areas!)
    take(sorted((r for r in rows if "bldg_fp" in r[1]), key=lambda r: r[2] / 600.0 + min(r[3], 0.5)), 120)
    # Tier 4: local parcels around all distinct pins
    take(sorted((r for r in rows if "local" in r[1]), key=lambda r: r[2]), local_cap)
    # Tier 5: remaining wide-area & 2x-area matches
    rem = max(40, area_cap - max(0, len(sel) - local_cap))
    take(sorted(rows, key=lambda r: r[3] / 0.05 + r[2] / 1500.0), rem)
    return sel


def cmd_auto(args: argparse.Namespace) -> int:
    t0 = time.time()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    info = inspect_listing(args.url, out, max_photos=args.max_photos)
    print_listing_summary(info, out)
    if info.get("plot_typo_repaired"):
        old_a, new_a = info["plot_typo_repaired"]
        print(f"Note:        repaired likely portal plot-area typo {old_a} -> {new_a} m2 from Polish description")
    fp = info.get("fingerprint", {})
    area = args.area or info.get("plot_area_m2")
    if not area:
        g_areas = [g["plot_area_m2"] for g in info.get("grouped_offers", []) if g.get("plot_area_m2")]
        area = g_areas[0] if g_areas else None
    usable = args.usable or info.get("usable_area_m2")
    if not usable:
        g_use = [g["usable_area_m2"] for g in info.get("grouped_offers", []) if g.get("usable_area_m2")]
        usable = g_use[0] if g_use else None

    raw_pins: list[tuple[float, float]] = []
    if args.lat is not None and args.lon is not None:
        raw_pins.append((args.lat, args.lon))
    elif args.blind:
        info["prior_antigravity"] = None
        if info.get("inferred_lat") is not None and info.get("inferred_lon") is not None:
            raw_pins.append((info["inferred_lat"], info["inferred_lon"]))
        for g in info.get("grouped_offers", []):
            if g.get("inferred_lat") is not None and g.get("inferred_lon") is not None:
                raw_pins.append((g["inferred_lat"], g["inferred_lon"]))
    else:
        if info.get("lat") is not None and info.get("lon") is not None:
            raw_pins.append((info["lat"], info["lon"]))
        for g in info.get("grouped_offers", []):
            if g.get("lat") is not None and g.get("lon") is not None:
                raw_pins.append((g["lat"], g["lon"]))
    pins = dedup_pins(raw_pins)
    lat, lon = pins[0] if pins else (None, None)

    district = args.district or fp.get("warsaw_district")
    # Check ALL pins & title for Warsaw vs suburbs (a suburb in title or a non-Warsaw pin switches to nationwide)
    title_norm = " " + normalize_ascii(info.get("title", "") + " " + " ".join(info.get("areas") or [])) + " "
    suburb_in_title = fp.get("suburb_commune") and re.search(r"\b" + re.escape(fp["suburb_commune"]) + r"\b", title_norm)
    non_warsaw_pins = [p for p in pins if not is_warsaw_point(p[0], p[1])]
    if non_warsaw_pins:
        in_warsaw = False
        pins = non_warsaw_pins + [p for p in pins if p not in non_warsaw_pins]
        lat, lon = pins[0]
    elif suburb_in_title or (fp.get("suburb_commune") and not district):
        in_warsaw = False
    else:
        in_warsaw = bool(pins) or bool(district)
    print(f"\nMode: {'Warsaw BGiK' if in_warsaw else 'nationwide GUGiK'} | area={area} usable={usable} "
          f"pins={len(pins)} ({lat},{lon}) district={district} suburb={fp.get('suburb_commune')} offplan={fp.get('is_offplan')}")

    # Kick off RCN in parallel while we fetch & enrich candidates (adds ~0s wall time)
    rcn_future = None
    rcn_exec = None
    if lat is not None and not args.no_rcn:
        rcn_exec = ThreadPoolExecutor(max_workers=1)
        e2, n2 = wgs84_to_2180(lat, lon)
        rcn_future = rcn_exec.submit(
            lambda: rcn_area_matches(_safe(lambda: rcn_transactions(e2, n2, half_m=args.rcn_radius_m), []), area, usable)
        )

    pool, stage = collect_candidate_pool(
        area=area,
        usable_m2=usable,
        storeys_est=fp.get("storeys_est"),
        pins=pins,
        in_warsaw=in_warsaw,
        district=district,
        street_mentions=fp.get("street_mentions"),
        radius_m=args.radius_m,
        local_m=args.local_m,
        tol=args.tol,
        want_double=fp.get("property_type") in ("semi-detached", "terraced", "unknown"),
        is_offplan=bool(fp.get("is_offplan")),
    )
    print(f"Candidate pool: {stage}")
    nationwide = not in_warsaw
    pins_xy = [_point_xy(a, b, nationwide) for a, b in pins]
    selected = preselect_pool(pool, area, pins_xy, local_cap=args.local_cap, area_cap=args.max_candidates)
    enriched = enrich_parcels_batch(
        [ft[0] for ft in selected],
        nationwide=nationwide,
        pins_xy=pins_xy,
        include_empty=bool(fp.get("is_offplan")),
        include_empty_near_m=300.0 if fp.get("is_offplan") else 150.0,
        include_empty_exact_pct=0.02,
        target_area=area,
        batch_size=15,
    )
    matches = []
    for (_feat, tags), m in zip(selected, enriched):
        if m:
            m["sources"] = sorted(tags)
            matches.append(m)
    comp_hits = detect_composite_parcels(matches, pool, area, in_warsaw)
    print(
        f"  -> {len(matches)} enriched candidates (from {len(pool)} parcels, {len(selected)} preselected"
        + (f", {comp_hits} composite A+B hits" if comp_hits else "")
        + ")"
    )
    tol_used = args.tol or max(15.0, 0.13 * area) if area else 0.0

    rcn_hits: list[dict[str, Any]] = []
    if rcn_future is not None:
        rcn_hits = _safe(lambda: rcn_future.result(timeout=45), [])
        assert rcn_exec is not None
        rcn_exec.shutdown(wait=False)
    # Only boost parcels where RCN matched USABLE area (house-specific), never generic plot-area-only hits
    rcn_parcels = {
        r["parcel_id"] for r in rcn_hits
        if r.get("parcel_id") and "usable" in (r.get("match") or "")
    }

    if matches:
        rank_matches(matches, target_area=area, tol=tol_used, usable_m2=usable, fingerprint=fp, rcn_parcels=rcn_parcels)
        prior = info.get("prior_antigravity") or {}
        for m in matches:
            if prior.get("parcel_id") and m["id_dzialki"] == prior["parcel_id"]:
                m["why"].append(f"PRIOR Antigravity result ({prior.get('confidence')})")
                m["score"] = round(m["score"] + 1.0, 2)
        matches.sort(key=lambda m: (-m["score"], m["dist_m"] if m["dist_m"] is not None else 1e9))
        _write_search_outputs(matches, out, print_top=args.print_top)
    else:
        print("No area match. Fallbacks: rerun with --tol 40 / --district, or building-first:\n"
              f"  python3 find_plot.py buildings --lat {lat} --lon {lon} --radius-m 1500 "
              f"--footprint {int((usable or 150) / (fp.get('storeys_est') or 2) * 0.65)}:"
              f"{int((usable or 150) / (fp.get('storeys_est') or 2) * 1.5)} "
              f"{'--floors ' + str(fp['storeys_est']) if fp.get('storeys_est') else ''} --out {out}")
    if rcn_hits:
        print(f"\nRCN area-matching sales near pin ({len(rcn_hits)}):")
        print_rcn(rcn_hits, 8)

    web_queries = suggest_offplan_web_queries(info) if fp.get("is_offplan") else []
    if web_queries:
        print("\nOFF-PLAN / DEVELOPER ESTATE DETECTED — individual plots may not be subdivided in EGiB yet.")
        print("Run these targeted web searches FIRST if the ortho sheet does not show the finished estate:")
        for q in web_queries:
            print(f"  search_web: {q}")

    sheet = None
    if matches and not args.no_ortho:
        sheet = render_match_sheet(matches, out, top=args.top, size_px=380 if args.top > 9 else 420)
        print(f"\nOrtho sheet (top {min(args.top, len(matches))}, cyan=parcel, yellow=EGiB building, red=address): {sheet}")

    top = matches[0] if matches else None
    margin = (matches[0]["score"] - matches[1]["score"]) if len(matches) > 1 else (matches[0]["score"] if matches else 0)
    summary = {
        "url": args.url, "title": info.get("title"), "plot_area_m2": area, "usable_m2": usable,
        "pin": [lat, lon], "pins": pins, "fingerprint": fp, "prior_antigravity": info.get("prior_antigravity"),
        "existing_exact_pin": info.get("existing_exact_pin"), "stage": stage, "tol": tol_used,
        "n_candidates": len(matches), "composite_hits": comp_hits, "score_margin_top1_top2": round(margin, 2),
        "suggested_web_queries": web_queries,
        "top": [{k: m.get(k) for k in ("id_dzialki", "area_m2", "score", "why", "addrs", "lat", "lon", "dist_m", "buildings")}
                for m in matches[: args.top]],
        "rcn_matches": rcn_hits[:15],
        "files": {"contact_sheet": info.get("contact_sheet"), "ortho_sheet": str(sheet) if sheet else None,
                  "matches": str(out / "matches.json"), "grid": str(out / "candidates_grid.svg.png")},
        "elapsed_s": round(time.time() - t0, 1),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"\nSummary: {out / 'summary.json'}  ({summary['elapsed_s']} s)")
    print("NEXT (keep it short):")
    print(f"  1. read_file {info.get('contact_sheet')}  (+ at most 2-3 single photos / floor plans)")
    if sheet:
        print(f"  2. read_file {sheet}")
    if top:
        print(f"  3. python3 find_plot.py parcel-info --parcel-id \"{top['id_dzialki']}\" --rcn --listing-url \"{args.url}\"")
        print(f"  4. python3 find_plot.py update-dreamhome --listing-url \"{args.url}\" --parcel-id \"<ID>\" "
              f"--confidence high --summary \"<evidence>\"")
        if margin >= 3 and any("street match" in w for w in top.get("why", [])):
            print("  hint: top-1 leads by >=3 points with a street match; confirm visually and save.")
    return 0


# ---------------------------------------------------------------------------
# DreamHome write-back
# ---------------------------------------------------------------------------


def detect_conversation_id(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    for key in ("ANTIGRAVITY_CONVERSATION_ID", "AGY_CONVERSATION_ID", "CONVERSATION_ID"):
        if os.environ.get(key):
            return os.environ[key]
    for cand in (os.getcwd(), os.environ.get("PWD", "")):
        m = re.search(r"/brain/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", cand or "")
        if m:
            return m.group(1)
    return None


def _clean_conversation_id(conversation_id: str) -> str:
    cid = conversation_id.strip()
    if cid.startswith("conversation://"):
        cid = cid[len("conversation://") :]
    return cid.strip("/")


def find_conversation_transcript(
    conversation_id: str,
    transcript_path: str | Path | None = None,
) -> Path | None:
    """Locate Antigravity's transcript.jsonl for a conversation (Desktop, IDE, or CLI BACKEND)."""
    if transcript_path:
        p = Path(transcript_path).expanduser()
        return p if p.is_file() else None

    cid = _clean_conversation_id(conversation_id)
    if not cid:
        return None

    brain_dirs: list[Path] = []
    seen: set[str] = set()

    def _add_brain(path: Path) -> None:
        key = str(path)
        if key not in seen:
            seen.add(key)
            brain_dirs.append(path)

    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        _add_brain(Path(app_data).expanduser() / "brain" / cid)

    brain_pat = re.compile(r"^(.*?/brain/" + re.escape(cid) + r")(?:/|$)")
    for cand in (os.getcwd(), os.environ.get("PWD", "")):
        if not cand:
            continue
        m = brain_pat.match(cand)
        if m:
            _add_brain(Path(m.group(1)))

    gemini_roots: list[Path] = []
    env_gemini = os.environ.get("ANTIGRAVITY_GEMINI_DIR", "").strip()
    if env_gemini:
        gemini_roots.append(Path(env_gemini).expanduser())
    home_gemini = Path.home() / ".gemini"
    if home_gemini not in gemini_roots:
        gemini_roots.append(home_gemini)

    for root in gemini_roots:
        for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
            _add_brain(root / sub / "brain" / cid)
        if root.is_dir():
            try:
                for entry in sorted(root.iterdir()):
                    if entry.is_dir():
                        _add_brain(entry / "brain" / cid)
            except OSError:
                pass

    for bdir in brain_dirs:
        logs_dir = bdir / ".system_generated" / "logs"
        for fname in ("transcript.jsonl", "transcript_full.jsonl"):
            cand_file = logs_dir / fname
            if cand_file.is_file():
                return cand_file
    return None


def _is_int_token(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def read_conversation_token_usage(
    conversation_id: str,
    transcript_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Sum cached input, uncached input, and output tokens from an Antigravity transcript.

    In Antigravity's transcript.jsonl, each LLM step (PLANNER_RESPONSE / CHECKPOINT)
    records ``cache_read_tokens`` (cached input), ``input_tokens`` (uncached input),
    and ``output_tokens`` (output).
    """
    path = find_conversation_transcript(conversation_id, transcript_path=transcript_path)
    if path is None:
        return None

    indexed: dict[int, dict[str, Any]] = {}
    unindexed: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                if not any(
                    _is_int_token(rec.get(k))
                    for k in ("cache_read_tokens", "input_tokens", "output_tokens")
                ):
                    continue
                step_idx = rec.get("step_index")
                if _is_int_token(step_idx):
                    indexed[int(step_idx)] = rec
                else:
                    unindexed.append(rec)
    except OSError:
        return None

    records = [indexed[k] for k in sorted(indexed)] + unindexed
    if not records:
        return None

    cached = 0
    uncached = 0
    output = 0
    last_model: str | None = None
    for rec in records:
        if _is_int_token(rec.get("cache_read_tokens")):
            cached += max(0, int(rec["cache_read_tokens"]))
        if _is_int_token(rec.get("input_tokens")):
            uncached += max(0, int(rec["input_tokens"]))
        if _is_int_token(rec.get("output_tokens")):
            output += max(0, int(rec["output_tokens"]))
        m = rec.get("model")
        if isinstance(m, str) and m.strip():
            last_model = m.strip()

    return {
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "output_tokens": output,
        "turns": len(records),
        "model": last_model,
        "transcript_path": str(path),
    }


def cmd_update_dreamhome(args: argparse.Namespace) -> int:
    parsed = urllib.parse.urlparse(args.listing_url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    listing_path = parsed.path.rstrip("/")
    if not re.match(r"^/listing/[^/]+/[^/]+$", listing_path):
        raise SystemExit(
            f"Expected DreamHome listing URL ending in /listing/<portal>/<id>, got: {args.listing_url}"
        )
    clean_url = base_url + listing_path

    conv = detect_conversation_id(args.conversation_id)
    if not conv:
        raise SystemExit("Pass --conversation-id (could not detect it from env or the working directory)")

    token_usage = read_conversation_token_usage(conv, transcript_path=args.transcript)
    if any(
        v is not None
        for v in (args.cached_input_tokens, args.uncached_input_tokens, args.output_tokens)
    ):
        merged = dict(token_usage or {})
        if args.cached_input_tokens is not None:
            merged["cached_input_tokens"] = args.cached_input_tokens
        if args.uncached_input_tokens is not None:
            merged["uncached_input_tokens"] = args.uncached_input_tokens
        if args.output_tokens is not None:
            merged["output_tokens"] = args.output_tokens
        token_usage = merged

    lat, lon, address, building_id = args.lat, args.lon, args.address, args.building_id
    if lat is None or lon is None or not address:
        res = resolve_parcel(args.parcel_id, with_neighbours=False)
        lat = lat if lat is not None else res["lat"]
        lon = lon if lon is not None else res["lon"]
        address = address or res["address"]
        building_id = building_id or res["building_id"]
        print(f"Resolved from parcel: {address} @ {lat}, {lon} ({res['point_source']}; address {res['address_source']})")
    if not address:
        raise SystemExit("Could not resolve an address; pass --address")

    raw_html, _ = http_get_bytes(clean_url, timeout=20)
    existing_pin = extract_dreamhome_exact_pin(raw_html.decode("utf-8", errors="replace"))

    payloads = build_dreamhome_update_payloads(
        lat=lat,
        lon=lon,
        address=address,
        parcel_id=args.parcel_id,
        conversation_id=conv,
        confidence=args.confidence,
        building_id=building_id,
        summary=args.summary,
        existing_pin=existing_pin,
        preserve_threshold_m=args.preserve_threshold_m,
        token_usage=token_usage,
    )

    print(f"Listing:        {clean_url}")
    print(f"Existing pin:   {existing_pin}")
    tok_line = format_token_usage_line(token_usage)
    print(f"Tokens:         {tok_line[len('Tokens: '):] if tok_line else 'unavailable (transcript not found)'}")
    if payloads["old_dist_m"] is not None:
        print(
            f"Pin delta:      {payloads['old_dist_m']} m "
            f"(preserve old link: {payloads['preserved_old_pin']})"
        )
    print(f"Location POST:  {clean_url}/location")
    print(f"  fields:       {json.dumps(payloads['location_fields'], ensure_ascii=False)}")
    if not args.no_comment:
        print(f"Comment POST:   {clean_url}/comment")
        print(f"  author:       {payloads['comment_fields']['author']}")
        print("  body:\n    " + payloads["comment_fields"]["body"].replace("\n", "\n    "))

    if args.dry_run:
        print("Dry-run: no changes sent.")
        return 0

    status_loc, loc_hdr, _ = http_post_form(f"{clean_url}/location", payloads["location_fields"])
    print(f"Location resp:  HTTP {status_loc} -> {urllib.parse.unquote_plus(loc_hdr)}")
    if status_loc >= 400 or "flash_error=" in loc_hdr:
        raise SystemExit(f"DreamHome /location update failed: HTTP {status_loc} {loc_hdr}")

    if not args.no_comment:
        status_com, com_hdr, _ = http_post_form(f"{clean_url}/comment", payloads["comment_fields"])
        print(f"Comment resp:   HTTP {status_com} -> {urllib.parse.unquote_plus(com_hdr)}")
        if status_com >= 400:
            raise SystemExit(f"DreamHome /comment update failed: HTTP {status_com} {com_hdr}")
    return 0


# ---------------------------------------------------------------------------
# Stable Python API + aliases for names agents commonly guess
# ---------------------------------------------------------------------------

STABLE_API = [
    "wgs84_to_2178", "epsg2178_to_wgs84", "wgs84_to_2180", "epsg2180_to_wgs84",
    "warsaw_wfs_query", "gugik_egib_wfs_tile", "geometry_to_multipolygon", "multipolygon_area",
    "inner_point", "polygon_centroid", "point_in_multipolygon", "polygons_touch",
    "fetch_orthophoto", "fetch_ortho_bbox", "build_ortho_sheet", "search_candidates", "enrich_parcel",
    "resolve_parcel", "rcn_transactions", "rcn_area_matches", "uug_reverse_address", "is_warsaw_point",
    "extract_listing_fingerprint", "wkt_to_multipolygon",
]

WARSAW_WFS = WAW_WFS = WARSAW_WFS_URL
wgs84_to_epsg2178 = wgs84_to_puwg2000 = wgs84_to_2178
wgs84_to_epsg2180 = wgs84_to_puwg92 = wgs84_to_puwg1992 = wgs84_to_2180
epsg2178_to_wgs = epsg2178_to_wgs84
epsg2180_to_wgs = epsg2180_to_wgs84
poly_area = ring_area
extract_rings = geometry_to_multipolygon


def wfs_get_features(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Alias: wfs_get_features([url,] type_name, cql_filter=..., max_features=...) -> feature list (Warsaw WFS)."""
    args_l = list(args)
    if args_l and str(args_l[0]).startswith("http"):
        args_l.pop(0)
    type_name = kwargs.pop("type_name", None) or kwargs.pop("typename", None) or (args_l.pop(0) if args_l else None)
    cql = kwargs.pop("cql_filter", None) or kwargs.pop("cql", None) or (args_l.pop(0) if args_l else "INCLUDE")
    return warsaw_wfs_query(type_name, cql, **kwargs).get("features", [])


wfs_get = warsaw_wfs = wfs_warsaw = bgik_wfs = wfs_get_features


def cmd_api(args: argparse.Namespace) -> int:
    import inspect

    mod = sys.modules[__name__]
    print("Stable find_plot Python API (import with sys.path.insert(0, '<skill-dir>/scripts'); import find_plot as fp)")
    print("Prefer CLI subcommands (auto, parcel-info, around, street, buildings, rcn, ortho) over inline code.\n")
    for name in STABLE_API:
        fn = getattr(mod, name)
        doc = (inspect.getdoc(fn) or "").split("\n")[0]
        print(f"fp.{name}{inspect.signature(fn)}\n    {doc}")
    print("\nCRS: Warsaw WFS = EPSG:2178 (E~7.5e6); GUGiK/ULDK/RCN = EPSG:2180. Python is 3.11 in BACKEND:"
          " no backslashes inside f-string expressions.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="find_plot.py",
        description="Locate Polish cadastral plots and aerial orthophotos for property listings.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_auto = sub.add_parser("auto", help="One-shot: inspect + search (auto-widening) + score + RCN + ortho sheet.")
    p_auto.add_argument("url", help="Listing URL")
    p_auto.add_argument("--out", required=True)
    p_auto.add_argument("--area", type=float, help="Override plot area m2")
    p_auto.add_argument("--usable", type=float, help="Override usable area m2")
    p_auto.add_argument("--tol", type=float, help="Area tolerance m2 (default max(8, 8%% of area))")
    p_auto.add_argument("--lat", type=float)
    p_auto.add_argument("--lon", type=float)
    p_auto.add_argument("--district", help="Warsaw district override")
    p_auto.add_argument("--radius-m", type=float, default=3000.0, help="Area-search radius around the pin")
    p_auto.add_argument("--local-m", type=float, default=260.0,
                        help="Always consider every parcel within this box around each distinct pin")
    p_auto.add_argument("--local-cap", type=int, default=75)
    p_auto.add_argument("--max-candidates", type=int, default=185)
    p_auto.add_argument("--max-photos", type=int, default=30)
    p_auto.add_argument("--top", type=int, default=12, help="Candidates on the ortho sheet (default 12 = 4x3)")
    p_auto.add_argument("--print-top", type=int, default=15)
    p_auto.add_argument("--rcn-radius-m", type=float, default=500.0)
    p_auto.add_argument("--no-rcn", action="store_true")
    p_auto.add_argument("--no-ortho", action="store_true")
    p_auto.add_argument("--blind", action="store_true", help="Ignore saved exact pin + prior Antigravity result")
    p_auto.set_defaults(func=cmd_auto)

    p_ins = sub.add_parser("inspect-url", help="Fetch a listing URL and extract clues/photos.")
    p_ins.add_argument("url", help="Property listing URL")
    p_ins.add_argument("--out", required=True, help="Scratch output directory")
    p_ins.add_argument("--max-photos", type=int, default=30)
    p_ins.add_argument("--no-photos", action="store_true")
    p_ins.set_defaults(func=cmd_inspect_url)

    p_s = sub.add_parser("search", help="Search official EGiB WFS parcels by plot area.")
    p_s.add_argument("--area", type=float, required=True, help="Target plot area in m2")
    p_s.add_argument("--tol", type=float, default=3.0, help="Area tolerance +/- m2 (default 3)")
    p_s.add_argument("--district", help="Warsaw district name (e.g. wilanow, mokotow)")
    p_s.add_argument("--teryt", help="Explicit Warsaw TERYT prefix (e.g. 146516_8)")
    p_s.add_argument("--lat", type=float, help="Search center latitude (WGS84)")
    p_s.add_argument("--lon", type=float, help="Search center longitude (WGS84)")
    p_s.add_argument("--radius-m", type=float, default=1500.0, help="Search half-span in meters")
    p_s.add_argument("--pin-lat", type=float, help="Listing pin latitude for distance ranking")
    p_s.add_argument("--pin-lon", type=float, help="Listing pin longitude for distance ranking")
    p_s.add_argument("--floors", type=int, help="Filter buildings by above-ground storeys")
    p_s.add_argument("--include-empty", action="store_true", help="Include parcels with no buildings")
    p_s.add_argument("--nationwide", action="store_true", help="Use nationwide GUGiK EGiB WFS")
    p_s.add_argument("--max-candidates", type=int, default=80)
    p_s.add_argument("--listing-json", help="listing.json for fingerprint scoring (default: <out>/listing.json)")
    p_s.add_argument("--out", required=True, help="Scratch output directory")
    p_s.set_defaults(func=cmd_search)

    p_pi = sub.add_parser("parcel-info", help="Dossier for one or more ID_DZIALKI (address, point, buildings, RCN).")
    p_pi.add_argument("--parcel-id", action="append", required=True)
    p_pi.add_argument("--rcn", action="store_true", help="Include RCN sales for this parcel/building/address")
    p_pi.add_argument("--listing-url", help="Print a ready update-dreamhome command")
    p_pi.add_argument("--json", action="store_true")
    p_pi.set_defaults(func=cmd_parcel_info)

    p_ar = sub.add_parser("around", help="Parcels/buildings/addresses around a point (table, JSON, ortho).")
    p_ar.add_argument("--lat", type=float, required=True)
    p_ar.add_argument("--lon", type=float, required=True)
    p_ar.add_argument("--radius-m", type=float, default=120.0)
    p_ar.add_argument("--min-area", type=float)
    p_ar.add_argument("--max-area", type=float)
    p_ar.add_argument("--floors", type=int)
    p_ar.add_argument("--street", help="Keep parcels whose address contains this street")
    p_ar.add_argument("--limit", type=int, default=40)
    p_ar.add_argument("--nationwide", action="store_true")
    p_ar.add_argument("--ortho", action="store_true", help="Render one labelled overlay (needs --out)")
    p_ar.add_argument("--out")
    p_ar.set_defaults(func=cmd_around)

    p_st = sub.add_parser("street", help="Warsaw: every address point on a street with parcel + building data.")
    p_st.add_argument("--name", required=True, help="Street name fragment, e.g. Syta")
    p_st.add_argument("--numbers", help="Comma list of house numbers, e.g. 179A,179B")
    p_st.add_argument("--area", type=float, help="Keep parcels within --tol of this area")
    p_st.add_argument("--tol", type=float, default=10.0)
    p_st.add_argument("--pin-lat", type=float)
    p_st.add_argument("--pin-lon", type=float)
    p_st.add_argument("--limit", type=int, default=250)
    p_st.add_argument("--as-matches", action="store_true", help="Also write matches.json + grid (for ortho --from-matches)")
    p_st.add_argument("--out")
    p_st.set_defaults(func=cmd_street)

    p_b = sub.add_parser("buildings", help="Building-first sweep by footprint/floors/type with an ortho sheet.")
    p_b.add_argument("--lat", type=float)
    p_b.add_argument("--lon", type=float)
    p_b.add_argument("--district")
    p_b.add_argument("--radius-m", type=float, default=1200.0)
    p_b.add_argument("--footprint", required=True, help="MIN:MAX footprint m2, e.g. 90:140")
    p_b.add_argument("--floors", type=int)
    p_b.add_argument("--rodzaj", default="m", help="EGiB RODZAJ (m=residential); '' for any")
    p_b.add_argument("--type", choices=["semi-detached", "terraced", "detached"], help="Filter by attached count")
    p_b.add_argument("--limit", type=int, default=60)
    p_b.add_argument("--sheet-top", type=int, default=24)
    p_b.add_argument("--half-span-m", type=float, default=28.0)
    p_b.add_argument("--no-sheet", action="store_true")
    p_b.add_argument("--nationwide", action="store_true")
    p_b.add_argument("--out")
    p_b.set_defaults(func=cmd_buildings)

    p_r = sub.add_parser("rcn", help="GUGiK RCN transactions near a point (optionally area-matched).")
    p_r.add_argument("--lat", type=float, required=True)
    p_r.add_argument("--lon", type=float, required=True)
    p_r.add_argument("--radius-m", type=float, default=300.0)
    p_r.add_argument("--plot-area", type=float)
    p_r.add_argument("--usable", type=float)
    p_r.add_argument("--limit", type=int, default=20)
    p_r.add_argument("--out")
    p_r.set_defaults(func=cmd_rcn)

    p_o = sub.add_parser("ortho", help="Render GUGiK orthophoto overlays (parcels, matches, or a free area).")
    p_o.add_argument("--parcel-id", action="append", help="Official ID_DZIALKI (repeatable)")
    p_o.add_argument("--from-matches", help="Load candidate parcel IDs from a search/auto matches.json")
    p_o.add_argument("--offset", type=int, default=0, help="Skip the first N matches (e.g. --offset 9 for page 2)")
    p_o.add_argument("--top", type=int, default=9, help="Number of matches to render when using --from-matches (default 9)")
    p_o.add_argument("--lat", type=float, help="Area mode: centre latitude (no parcel needed)")
    p_o.add_argument("--lon", type=float, help="Area mode: centre longitude")
    p_o.add_argument("--half-span-m", type=float, default=25.0, help="Half-width of ortho box in meters")
    p_o.add_argument("--size", type=int, default=600, help="Image size in pixels (default 600)")
    p_o.add_argument("--check-rcn", action="store_true", help="Also check GUGiK RCN nearby sales")
    p_o.add_argument("--out", required=True, help="Scratch output directory")
    p_o.set_defaults(func=cmd_ortho)

    p_u = sub.add_parser(
        "update-dreamhome",
        help="POST high-confidence exact pin + conversation backlink comment to DreamHome.",
    )
    p_u.add_argument("--listing-url", required=True, help="DreamHome listing URL (/listing/<portal>/<id>)")
    p_u.add_argument("--parcel-id", required=True, help="Confirmed EGiB ID_DZIALKI")
    p_u.add_argument("--lat", type=float, help="WGS84 latitude (default: main building centroid)")
    p_u.add_argument("--lon", type=float, help="WGS84 longitude (default: main building centroid)")
    p_u.add_argument("--address", help="Street address label (default: EMUiA/UUG address of the parcel)")
    p_u.add_argument("--building-id", help="EGiB ID_BUDYNKU (default: main residential building)")
    p_u.add_argument(
        "--conversation-id",
        help="Conversation ID (default: detected from env or the /brain/<id>/ working directory)",
    )
    p_u.add_argument(
        "--confidence",
        default="high",
        choices=["high", "very-high"],
        help="Confidence level (only high / very-high allowed)",
    )
    p_u.add_argument("--summary", help="Short verification note to include in note & comment")
    p_u.add_argument(
        "--preserve-threshold-m",
        type=float,
        default=50.0,
        help="Distance threshold (m) above which an existing exact pin link is preserved in comments",
    )
    p_u.add_argument(
        "--transcript",
        help="Path to Antigravity transcript.jsonl for token counts (auto-detected by default)",
    )
    p_u.add_argument(
        "--cached-input-tokens",
        type=int,
        help="Override cached input token count included in the DreamHome comment",
    )
    p_u.add_argument(
        "--uncached-input-tokens",
        type=int,
        help="Override uncached input token count included in the DreamHome comment",
    )
    p_u.add_argument(
        "--output-tokens",
        type=int,
        help="Override output token count included in the DreamHome comment",
    )
    p_u.add_argument("--no-comment", action="store_true", help="Skip posting to /comment")
    p_u.add_argument("--dry-run", action="store_true", help="Inspect existing pin and print payloads only")
    p_u.set_defaults(func=cmd_update_dreamhome)

    p_api = sub.add_parser("api", help="Print the stable Python helper API.")
    p_api.set_defaults(func=cmd_api)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
