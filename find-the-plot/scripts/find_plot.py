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
               parcels, overlay official EGiB parcel/building boundaries and
               EMUiA address numbers, and optionally query GUGiK RCN sales.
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
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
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


def http_get_bytes(url: str, timeout: int = 30) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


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
    }


def warsaw_wfs_query(
    type_name: str,
    cql_filter: str,
    srs_name: str = "EPSG:2178",
    count: int | None = None,
) -> dict[str, Any]:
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
    raw, _ = http_get_bytes(url, timeout=40)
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

    # Photo URLs
    photos: list[str] = []
    for src in re.findall(r'<img[^>]+src="([^"]+)"', raw_html, re.I):
        clean_src = html.unescape(src)
        if any(skip in clean_src.lower() for skip in ("favicon", "logo", "icon", ".svg")):
            continue
        if page_url:
            clean_src = urllib.parse.urljoin(page_url, clean_src)
        if clean_src not in photos:
            photos.append(clean_src)

    # Polish description snippet if present
    desc = ""
    idx = plain.find("Opis (Polish original)")
    if idx != -1:
        desc = re.sub(r"\s+", " ", plain[idx : idx + 2500]).strip()
    else:
        desc = compact[:1500]

    return {
        "url": page_url,
        "title": title,
        "plot_area_m2": plot_m2,
        "usable_area_m2": usable_m2,
        "lat": lat,
        "lon": lon,
        "areas": areas,
        "streets": streets,
        "grouped_paths": grouped_paths,
        "photos": photos,
        "description_excerpt": desc[:1200],
    }


def render_svg_to_png(svg_path: Path) -> Path | None:
    """Best-effort SVG -> PNG rasterization using macOS qlmanage or rsvg-convert."""
    if shutil.which("rsvg-convert"):
        out_png = svg_path.with_suffix(".svg.png")
        res = subprocess.run(
            ["rsvg-convert", "-w", "1400", "-o", str(out_png), str(svg_path)],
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
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")

    def tx(x: float, y: float) -> tuple[float, float]:
        px = (x - (cx - half_span)) / (2.0 * half_span) * float(size_px)
        py = ((cy + half_span) - y) / (2.0 * half_span) * float(size_px)
        return px, py

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{size_px}" height="{size_px}" viewBox="0 0 {size_px} {size_px}">',
        f'<image href="data:image/jpeg;base64,{b64}" xlink:href="data:image/jpeg;base64,{b64}" '
        f'x="0" y="0" width="{size_px}" height="{size_px}"/>',
    ]
    for pf in nearby_parcels:
        is_target = pf.get("properties", {}).get("ID_DZIALKI") == target_pid
        for poly in geometry_to_multipolygon(pf["geometry"]):
            pts = " ".join(f"{tx(q[0], q[1])[0]:.1f},{tx(q[0], q[1])[1]:.1f}" for q in poly[0])
            if is_target:
                parts.append(
                    f'<polygon points="{pts}" fill="none" stroke="#00e5ff" stroke-width="3"/>'
                )
            else:
                parts.append(
                    f'<polygon points="{pts}" fill="none" stroke="rgba(255,255,255,0.45)" stroke-width="1"/>'
                )
    for bf in target_buildings:
        for poly in geometry_to_multipolygon(bf["geometry"]):
            pts = " ".join(f"{tx(q[0], q[1])[0]:.1f},{tx(q[0], q[1])[1]:.1f}" for q in poly[0])
            parts.append(
                f'<polygon points="{pts}" fill="none" stroke="#facc15" '
                f'stroke-width="2.2" stroke-dasharray="6 3"/>'
            )
    for af in nearby_addresses:
        coords = af.get("geometry", {}).get("coordinates", [])
        if len(coords) < 2:
            continue
        ax, ay = tx(coords[0], coords[1])
        num = html.escape(str(af.get("properties", {}).get("NUMER_PORZADKOWY", "") or ""))
        parts.append(
            f'<circle cx="{ax:.1f}" cy="{ay:.1f}" r="5" fill="#ef4444" stroke="#fff" stroke-width="1.5"/>'
        )
        if num:
            parts.append(
                f'<text x="{ax+8:.1f}" y="{ay+4:.1f}" fill="#fff" stroke="#000" '
                f'stroke-width="2.5" paint-order="stroke" font-family="sans-serif" '
                f'font-size="13" font-weight="bold">{num}</text>'
            )
    parts.append("</svg>")
    return "\n".join(parts)


def cmd_inspect_url(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    photos_dir = out_dir / "photos"
    photos_dir.mkdir(parents=True, exist_ok=True)

    raw_bytes, _ = http_get_bytes(args.url, timeout=25)
    raw_html = raw_bytes.decode("utf-8", errors="replace")
    info = parse_listing_html(raw_html, page_url=args.url)

    # Follow grouped offers on the same host (e.g. DreamHome cross-portal duplicates)
    parsed_main = urllib.parse.urlparse(args.url)
    grouped_details: list[dict[str, Any]] = []
    for gpath in info["grouped_paths"]:
        gurl = urllib.parse.urljoin(args.url, gpath)
        if urllib.parse.urlparse(gurl).netloc != parsed_main.netloc:
            continue
        if urllib.parse.urlparse(gurl).path == parsed_main.path:
            continue
        try:
            gbytes, _ = http_get_bytes(gurl, timeout=15)
            ginfo = parse_listing_html(gbytes.decode("utf-8", errors="replace"), page_url=gurl)
            grouped_details.append(
                {
                    "url": gurl,
                    "title": ginfo["title"],
                    "lat": ginfo["lat"],
                    "lon": ginfo["lon"],
                    "areas": ginfo["areas"],
                    "streets": ginfo["streets"],
                    "plot_area_m2": ginfo["plot_area_m2"],
                }
            )
        except Exception as exc:
            grouped_details.append({"url": gurl, "error": str(exc)})
    info["grouped_offers"] = grouped_details

    downloaded: list[str] = []
    if not args.no_photos:
        for idx, purl in enumerate(info["photos"][: args.max_photos], start=1):
            dst = photos_dir / f"photo_{idx:02d}.jpg"
            try:
                pbytes, _ = http_get_bytes(purl, timeout=15)
                dst.write_bytes(pbytes)
                downloaded.append(str(dst))
            except Exception:
                continue
    info["downloaded_photos"] = downloaded

    listing_json = out_dir / "listing.json"
    listing_json.write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"Title:      {info['title']}")
    print(f"Plot area:  {info['plot_area_m2']} m2 | Usable: {info['usable_area_m2']} m2")
    print(f"Pin coords: {info['lat']}, {info['lon']}")
    print(f"Areas:      {info['areas']} | Streets: {info['streets']}")
    for gd in grouped_details:
        print(
            f"  Grouped:  {gd.get('url')} | coords=({gd.get('lat')},{gd.get('lon')}) "
            f"| areas={gd.get('areas')} | streets={gd.get('streets')}"
        )
    print(f"Photos:     {len(downloaded)} downloaded to {photos_dir}")
    print(f"Saved:      {listing_json}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    pin_lat = args.pin_lat if args.pin_lat is not None else args.lat
    pin_lon = args.pin_lon if args.pin_lon is not None else args.lon

    if args.nationwide:
        if args.lat is None or args.lon is None:
            raise SystemExit("--nationwide requires --lat and --lon")
        return _search_nationwide(args, out_dir, pin_lat, pin_lon)

    teryt = resolve_warsaw_teryt(args.district) if args.district else args.teryt
    bbox_2178 = None
    if args.lat is not None and args.lon is not None:
        cx, cy = wgs84_to_2178(args.lat, args.lon)
        r = float(args.radius_m)
        bbox_2178 = (cx - r, cy - r, cx + r, cy + r)
    elif not teryt:
        raise SystemExit("Provide --district / --teryt or --lat + --lon")

    cql = build_warsaw_parcel_cql(args.area, args.tol, teryt_prefix=teryt, bbox_2178=bbox_2178)
    print(f"Querying Warsaw BGiK WFS: {cql}")
    data = warsaw_wfs_query("wfs:dzialki", cql, srs_name="EPSG:2178")
    parcels = data.get("features", [])
    print(f"Matched {len(parcels)} parcels (totalFeatures={data.get('totalFeatures')})")

    pin_xy = wgs84_to_2178(pin_lat, pin_lon) if (pin_lat is not None and pin_lon is not None) else None

    matches: list[dict[str, Any]] = []
    for p in parcels[: args.max_candidates]:
        pid = p["properties"]["ID_DZIALKI"]
        p_mp = geometry_to_multipolygon(p["geometry"])
        p_area = multipolygon_area(p_mp)
        minx, miny, maxx, maxy = coords_bbox(p_mp)

        b_data = warsaw_wfs_query(
            "wfs:budynki",
            f"BBOX(GEOMETRY,{minx-1:.2f},{miny-1:.2f},{maxx+1:.2f},{maxy+1:.2f},'EPSG:2178')",
            srs_name="EPSG:2178",
        )
        inside_b: list[dict[str, Any]] = []
        for bf in b_data.get("features", []):
            b_mp = geometry_to_multipolygon(bf["geometry"])
            bcx, bcy = ring_centroid(b_mp[0][0])
            if not point_in_multipolygon(bcx, bcy, p_mp):
                continue
            floors = bf["properties"].get("KONDYGNACJE_NADZIEMNE")
            rodzaj = bf["properties"].get("RODZAJ")
            if args.floors is not None and floors != args.floors:
                continue
            b_area = multipolygon_area(b_mp)
            bminx, bminy, bmaxx, bmaxy = coords_bbox(b_mp)
            inside_b.append(
                {
                    "id": bf["properties"].get("ID_BUDYNKU"),
                    "rodzaj": rodzaj,
                    "floors": floors,
                    "area": round(b_area, 1),
                    "verts": len(b_mp[0][0]) - 1,
                    "span": f"{bmaxx-bminx:.1f}x{bmaxy-bminy:.1f}m",
                    "arc": arc_score(b_mp),
                    "geom": bf["geometry"],
                }
            )
        if not args.include_empty and not inside_b:
            continue

        a_data = warsaw_wfs_query(
            "wfs:punkty_adresowe",
            f"BBOX(SHAPE,{minx-5:.2f},{miny-5:.2f},{maxx+5:.2f},{maxy+5:.2f},'EPSG:2178')",
            srs_name="EPSG:2178",
        )
        addrs: list[str] = []
        for af in a_data.get("features", []):
            ax, ay = af["geometry"]["coordinates"][:2]
            if point_in_multipolygon(ax, ay, p_mp):
                pr = af["properties"]
                addr = f"{pr.get('NAZWA_ULICY', '')} {pr.get('NUMER_PORZADKOWY', '')}".strip()
                if addr:
                    addrs.append(addr)

        pcx, pcy = ring_centroid(p_mp[0][0])
        plat, plon = epsg2178_to_wgs84(pcx, pcy)
        dist_m = math.hypot(pcx - pin_xy[0], pcy - pin_xy[1]) if pin_xy else None
        max_arc = max((b["arc"] for b in inside_b), default=0)

        matches.append(
            {
                "id_dzialki": pid,
                "area_m2": round(p_area, 2),
                "crs": "EPSG:2178",
                "centroid_xy": [round(pcx, 2), round(pcy, 2)],
                "lat": round(plat, 6),
                "lon": round(plon, 6),
                "dist_m": round(dist_m, 1) if dist_m is not None else None,
                "arc_score": max_arc,
                "addrs": addrs,
                "buildings": [{k: v for k, v in b.items() if k != "geom"} for b in inside_b],
                "parcel_geom": p["geometry"],
                "building_geoms": [b["geom"] for b in inside_b],
            }
        )

    matches.sort(
        key=lambda m: (
            m["dist_m"] if m["dist_m"] is not None else 1e9,
            abs(m["area_m2"] - args.area),
        )
    )
    return _write_search_outputs(matches, out_dir)


def _search_nationwide(
    args: argparse.Namespace,
    out_dir: Path,
    pin_lat: float | None,
    pin_lon: float | None,
) -> int:
    cx, cy = wgs84_to_2180(args.lat, args.lon)
    radius = float(args.radius_m)
    tile = 500.0
    lo, hi = max(1.0, args.area - args.tol), args.area + args.tol

    seen_ids: set[str] = set()
    parcels: list[dict[str, Any]] = []
    nx = max(1, math.ceil((2.0 * radius) / tile))
    x0, y0 = cx - radius, cy - radius
    step = (2.0 * radius) / nx
    print(f"Querying GUGiK UslugaZbiorcza WFS across {nx}x{nx} tiles ({2*radius:.0f}m span)...")
    for ix in range(nx):
        for iy in range(nx):
            tb = (x0 + ix * step, y0 + iy * step, x0 + (ix + 1) * step, y0 + (iy + 1) * step)
            for feat in gugik_egib_wfs_tile("ms:dzialki", tb):
                pid = feat["properties"].get("ID_DZIALKI")
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                a = multipolygon_area(geometry_to_multipolygon(feat["geometry"]))
                if lo <= a <= hi:
                    parcels.append(feat)
    print(f"Matched {len(parcels)} parcels in {lo:.1f}..{hi:.1f} m2")

    pin_xy = wgs84_to_2180(pin_lat, pin_lon) if (pin_lat is not None and pin_lon is not None) else None
    matches: list[dict[str, Any]] = []
    for p in parcels[: args.max_candidates]:
        pid = p["properties"]["ID_DZIALKI"]
        p_mp = geometry_to_multipolygon(p["geometry"])
        p_area = multipolygon_area(p_mp)
        minx, miny, maxx, maxy = coords_bbox(p_mp)
        bldgs = gugik_egib_wfs_tile("ms:budynki", (minx - 2, miny - 2, maxx + 2, maxy + 2))
        inside_b: list[dict[str, Any]] = []
        for bf in bldgs:
            b_mp = geometry_to_multipolygon(bf["geometry"])
            bcx, bcy = ring_centroid(b_mp[0][0])
            if not point_in_multipolygon(bcx, bcy, p_mp):
                continue
            fl_raw = bf["properties"].get("KONDYGNACJE_NADZIEMNE")
            floors = int(float(fl_raw)) if fl_raw else None
            if args.floors is not None and floors != args.floors:
                continue
            b_area = multipolygon_area(b_mp)
            bminx, bminy, bmaxx, bmaxy = coords_bbox(b_mp)
            inside_b.append(
                {
                    "id": bf["properties"].get("ID_BUDYNKU"),
                    "rodzaj": bf["properties"].get("RODZAJ"),
                    "floors": floors,
                    "area": round(b_area, 1),
                    "verts": len(b_mp[0][0]) - 1,
                    "span": f"{bmaxx-bminx:.1f}x{bmaxy-bminy:.1f}m",
                    "arc": arc_score(b_mp),
                    "geom": bf["geometry"],
                }
            )
        if not args.include_empty and not inside_b:
            continue
        pcx, pcy = ring_centroid(p_mp[0][0])
        plat, plon = epsg2180_to_wgs84(pcx, pcy)
        dist_m = math.hypot(pcx - pin_xy[0], pcy - pin_xy[1]) if pin_xy else None
        matches.append(
            {
                "id_dzialki": pid,
                "area_m2": round(p_area, 2),
                "crs": "EPSG:2180",
                "centroid_xy": [round(pcx, 2), round(pcy, 2)],
                "lat": round(plat, 6),
                "lon": round(plon, 6),
                "dist_m": round(dist_m, 1) if dist_m is not None else None,
                "arc_score": max((b["arc"] for b in inside_b), default=0),
                "addrs": [],
                "buildings": [{k: v for k, v in b.items() if k != "geom"} for b in inside_b],
                "parcel_geom": p["geometry"],
                "building_geoms": [b["geom"] for b in inside_b],
            }
        )

    matches.sort(key=lambda m: (m["dist_m"] if m["dist_m"] is not None else 1e9))
    return _write_search_outputs(matches, out_dir)


def _write_search_outputs(matches: list[dict[str, Any]], out_dir: Path) -> int:
    matches_path = out_dir / "matches.json"
    matches_path.write_text(json.dumps(matches, indent=2, ensure_ascii=False), encoding="utf-8")

    for idx, m in enumerate(matches, start=1):
        bstr = ", ".join(
            f"{b['rodzaj']}/{b['floors']}fl/{b['area']}m2/{b['verts']}v/{b['span']}"
            for b in m["buildings"]
        )
        dist = f"{m['dist_m']:5.0f}m" if m["dist_m"] is not None else "    -"
        print(
            f"{idx:2d}. dist={dist} | arc={m['arc_score']:2d} | {m['id_dzialki']:22s} "
            f"| {m['area_m2']:6.2f}m2 | {str(m['addrs']):30s} | {bstr}"
        )

    svg_path = out_dir / "candidates_grid.svg"
    svg_path.write_text(build_candidates_grid_svg(matches), encoding="utf-8")
    png_path = render_svg_to_png(svg_path)
    print(f"Saved {len(matches)} matches to {matches_path}")
    print(f"Grid SVG: {svg_path}" + (f" | PNG: {png_path}" if png_path else ""))
    return 0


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


def fetch_orthophoto(
    srs: str, cx: float, cy: float, half_span: float, size_px: int
) -> bytes:
    """Download a GUGiK orthophoto JPEG (HighResolution with blank-tile fallback to StandardResolution)."""
    params = {
        "SERVICE": "WMS",
        "VERSION": "1.1.1",
        "REQUEST": "GetMap",
        "LAYERS": "Raster",
        "STYLES": "",
        "SRS": srs,
        "BBOX": f"{cx-half_span:.2f},{cy-half_span:.2f},{cx+half_span:.2f},{cy+half_span:.2f}",
        "WIDTH": str(size_px),
        "HEIGHT": str(size_px),
        "FORMAT": "image/jpeg",
    }
    best: bytes | None = None
    for base in (GUGIK_ORTO_HIRES_WMS, GUGIK_ORTO_STD_WMS):
        url = base + "?" + urllib.parse.urlencode(params)
        data, ctype = http_get_bytes(url, timeout=25)
        if "image" not in ctype.lower():
            continue
        if not _is_likely_blank_ortho_jpeg(data, size_px):
            return data
        if best is None or len(data) > len(best):
            best = data
    if best is not None:
        return best
    raise RuntimeError(f"GUGiK WMS returned non-image response for {srs} ({cx},{cy})")


def cmd_ortho(args: argparse.Namespace) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    parcel_ids: list[str] = list(args.parcel_id or [])
    if args.from_matches:
        loaded = json.loads(Path(args.from_matches).read_text(encoding="utf-8"))
        for m in loaded[: args.top]:
            if m["id_dzialki"] not in parcel_ids:
                parcel_ids.append(m["id_dzialki"])
    if not parcel_ids:
        raise SystemExit("Provide --parcel-id <ID> or --from-matches <matches.json>")

    half_span = float(args.half_span_m)
    size_px = int(args.size)

    for pid in parcel_ids:
        is_warsaw = pid.startswith("1465")
        if is_warsaw:
            srs = "EPSG:2178"
            p_res = warsaw_wfs_query("wfs:dzialki", f"ID_DZIALKI='{pid}'", srs_name=srs)
            if not p_res.get("features"):
                print(f"Parcel not found in Warsaw WFS: {pid}")
                continue
            pf = p_res["features"][0]
            p_mp = geometry_to_multipolygon(pf["geometry"])
            cx, cy = ring_centroid(p_mp[0][0])
            area_m2 = multipolygon_area(p_mp)
            lat, lon = epsg2178_to_wgs84(cx, cy)
            bbox_cql = (
                f"BBOX(GEOMETRY,{cx-half_span:.2f},{cy-half_span:.2f},"
                f"{cx+half_span:.2f},{cy+half_span:.2f},'EPSG:2178')"
            )
            nearby_p = warsaw_wfs_query("wfs:dzialki", bbox_cql, srs_name=srs).get("features", [])
            nearby_b = warsaw_wfs_query("wfs:budynki", bbox_cql, srs_name=srs).get("features", [])
            nearby_a = warsaw_wfs_query(
                "wfs:punkty_adresowe",
                f"BBOX(SHAPE,{cx-half_span:.2f},{cy-half_span:.2f},"
                f"{cx+half_span:.2f},{cy+half_span:.2f},'EPSG:2178')",
                srs_name=srs,
            ).get("features", [])
        else:
            srs = "EPSG:2180"
            uldk_u = (
                GUGIK_ULDK_URL
                + "?"
                + urllib.parse.urlencode(
                    {"request": "GetParcelById", "id": pid, "result": "id,geom_wkt", "srid": "2180"}
                )
            )
            raw_uldk, _ = http_get_bytes(uldk_u, timeout=20)
            lines = raw_uldk.decode("utf-8", errors="replace").splitlines()
            if len(lines) < 2 or lines[0].strip() != "0":
                print(f"Parcel not found in ULDK: {pid}")
                continue
            wkt = lines[1].split("|", 1)[1]
            pts_m = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", wkt)
            ring = [[float(x), float(y)] for x, y in pts_m]
            p_mp = [[ring]]
            cx, cy = ring_centroid(ring)
            area_m2 = multipolygon_area(p_mp)
            lat, lon = epsg2180_to_wgs84(cx, cy)
            tb = (cx - half_span, cy - half_span, cx + half_span, cy + half_span)
            nearby_p = gugik_egib_wfs_tile("ms:dzialki", tb)
            nearby_b = gugik_egib_wfs_tile("ms:budynki", tb)
            nearby_a = []

        target_b: list[dict[str, Any]] = []
        for bf in nearby_b:
            b_mp = geometry_to_multipolygon(bf["geometry"])
            bcx, bcy = ring_centroid(b_mp[0][0])
            if point_in_multipolygon(bcx, bcy, p_mp):
                target_b.append(bf)

        jpeg = fetch_orthophoto(srs, cx, cy, half_span, size_px)
        safe = pid.replace("/", "_")
        jpg_path = out_dir / f"{safe}.jpg"
        jpg_path.write_bytes(jpeg)

        svg = build_ortho_overlay_svg(
            jpeg, cx, cy, half_span, size_px, pid, nearby_p, target_b, nearby_a
        )
        svg_path = out_dir / f"{safe}_overlay.svg"
        svg_path.write_text(svg, encoding="utf-8")
        png_path = render_svg_to_png(svg_path)

        addrs_inside: list[str] = []
        for af in nearby_a:
            ax, ay = af["geometry"]["coordinates"][:2]
            if point_in_multipolygon(ax, ay, p_mp):
                pr = af["properties"]
                addrs_inside.append(
                    f"{pr.get('NAZWA_ULICY', '')} {pr.get('NUMER_PORZADKOWY', '')} "
                    f"({pr.get('KOD_POCZTOWY', '')})".strip()
                )

        print(f"=== {pid} ===")
        print(f"  Area ({srs}): {area_m2:.2f} m2")
        print(f"  Centroid WGS84: {lat:.6f}, {lon:.6f}")
        print(f"  Addresses:      {addrs_inside}")
        for bf in target_b:
            bp = bf["properties"]
            ba = multipolygon_area(geometry_to_multipolygon(bf["geometry"]))
            print(
                f"  Building:       {bp.get('ID_BUDYNKU')} | rodzaj={bp.get('RODZAJ')} "
                f"| floors={bp.get('KONDYGNACJE_NADZIEMNE')} | footprint={ba:.2f} m2"
            )
        print(f"  Google Maps:    https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}")
        print(f"  Geoportal:      https://mapy.geoportal.gov.pl/imap/Imgp_2.html?identifyParcel={pid}")
        print(f"  Overlay SVG:    {svg_path}" + (f" | PNG: {png_path}" if png_path else ""))
        if args.check_rcn:
            e2180, n2180 = wgs84_to_2180(lat, lon)
            rcn = query_rcn_around(e2180, n2180)
            print(f"  RCN nearby:     {rcn}")
    return 0


def cmd_update_dreamhome(args: argparse.Namespace) -> int:
    parsed = urllib.parse.urlparse(args.listing_url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    listing_path = parsed.path.rstrip("/")
    if not re.match(r"^/listing/[^/]+/[^/]+$", listing_path):
        raise SystemExit(
            f"Expected DreamHome listing URL ending in /listing/<portal>/<id>, got: {args.listing_url}"
        )
    clean_url = base_url + listing_path

    raw_html, _ = http_get_bytes(clean_url, timeout=20)
    existing_pin = extract_dreamhome_exact_pin(raw_html.decode("utf-8", errors="replace"))

    payloads = build_dreamhome_update_payloads(
        lat=args.lat,
        lon=args.lon,
        address=args.address,
        parcel_id=args.parcel_id,
        conversation_id=args.conversation_id,
        confidence=args.confidence,
        building_id=args.building_id,
        summary=args.summary,
        existing_pin=existing_pin,
        preserve_threshold_m=args.preserve_threshold_m,
    )

    print(f"Listing:        {clean_url}")
    print(f"Existing pin:   {existing_pin}")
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
        print(f"  body:\n    " + payloads["comment_fields"]["body"].replace("\n", "\n    "))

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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="find_plot.py",
        description="Locate Polish cadastral plots and aerial orthophotos for property listings.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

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
    p_s.add_argument("--out", required=True, help="Scratch output directory")
    p_s.set_defaults(func=cmd_search)

    p_o = sub.add_parser("ortho", help="Render GUGiK High-Res orthophoto overlays for parcels.")
    p_o.add_argument("--parcel-id", action="append", help="Official ID_DZIALKI (repeatable)")
    p_o.add_argument("--from-matches", help="Load top parcel IDs from a search matches.json")
    p_o.add_argument("--top", type=int, default=6, help="Number of top matches when using --from-matches")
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
    p_u.add_argument("--lat", type=float, required=True, help="Confirmed WGS84 latitude")
    p_u.add_argument("--lon", type=float, required=True, help="Confirmed WGS84 longitude")
    p_u.add_argument("--address", required=True, help="Confirmed street address label")
    p_u.add_argument("--parcel-id", required=True, help="Confirmed EGiB ID_DZIALKI")
    p_u.add_argument("--building-id", help="Optional EGiB ID_BUDYNKU")
    p_u.add_argument(
        "--conversation-id",
        required=True,
        help="Conversation ID or conversation://<id> backlink for human auditability",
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
    p_u.add_argument("--no-comment", action="store_true", help="Skip posting to /comment")
    p_u.add_argument("--dry-run", action="store_true", help="Inspect existing pin and print payloads only")
    p_u.set_defaults(func=cmd_update_dreamhome)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
