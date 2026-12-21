#!/usr/bin/env python3
"""Offline stdlib unit tests for find_plot.py."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import find_plot as fp  # noqa: E402


class TestProjectionsAndGeometry(unittest.TestCase):
    def test_wgs84_2178_roundtrip(self) -> None:
        lat_in = 52.23
        lon_in = 21.01
        e, n = fp.wgs84_to_2178(lat_in, lon_in)
        # Warsaw lies near E ~ 7,500,000 m, N ~ 5,788,000 m in EPSG:2178
        self.assertTrue(7_495_000 < e < 7_515_000, f"unexpected easting {e}")
        self.assertTrue(5_780_000 < n < 5_800_000, f"unexpected northing {n}")
        lat_out, lon_out = fp.epsg2178_to_wgs84(e, n)
        self.assertAlmostEqual(lat_in, lat_out, places=6)
        self.assertAlmostEqual(lon_in, lon_out, places=6)

    def test_wgs84_2180_roundtrip(self) -> None:
        lat_in = 52.23
        lon_in = 21.01
        e, n = fp.wgs84_to_2180(lat_in, lon_in)
        self.assertTrue(630_000 < e < 650_000, f"unexpected easting {e}")
        self.assertTrue(480_000 < n < 495_000, f"unexpected northing {n}")
        lat_out, lon_out = fp.epsg2180_to_wgs84(e, n)
        self.assertAlmostEqual(lat_in, lat_out, places=6)
        self.assertAlmostEqual(lon_in, lon_out, places=6)

    def test_multipolygon_area_with_hole(self) -> None:
        outer = [[0.0, 0.0], [20.0, 0.0], [20.0, 25.0], [0.0, 25.0], [0.0, 0.0]]
        hole = [[5.0, 5.0], [10.0, 5.0], [10.0, 10.0], [5.0, 10.0], [5.0, 5.0]]
        self.assertAlmostEqual(fp.multipolygon_area([[outer]]), 500.0, places=6)
        self.assertAlmostEqual(fp.multipolygon_area([[outer, hole]]), 475.0, places=6)

    def test_point_in_multipolygon_respects_hole(self) -> None:
        outer = [[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0], [0.0, 0.0]]
        hole = [[6.0, 6.0], [14.0, 6.0], [14.0, 14.0], [6.0, 14.0], [6.0, 6.0]]
        mp = [[outer, hole]]
        self.assertTrue(fp.point_in_multipolygon(3.0, 3.0, mp))
        self.assertFalse(fp.point_in_multipolygon(10.0, 10.0, mp))
        self.assertFalse(fp.point_in_multipolygon(25.0, 10.0, mp))

    def test_arc_score_detects_curved_bay(self) -> None:
        rect = [[[0.0, 0.0], [12.0, 0.0], [12.0, 10.0], [0.0, 10.0], [0.0, 0.0]]]
        self.assertEqual(fp.arc_score([rect]), 0)

        # Add a semicircular turret discretized into 8 short chords (radius ~2.5m)
        ring: list[list[float]] = [[0.0, 0.0], [10.0, 0.0]]
        for step in range(9):
            ang = -math.pi / 2 + step * (math.pi / 8)
            ring.append([10.0 + 2.5 * math.cos(ang), 5.0 + 2.5 * math.sin(ang)])
        ring.extend([[10.0, 10.0], [0.0, 10.0], [0.0, 0.0]])
        self.assertGreaterEqual(fp.arc_score([[ring]]), 6)


class TestDistrictAndFilters(unittest.TestCase):
    def test_resolve_warsaw_teryt(self) -> None:
        self.assertEqual(fp.resolve_warsaw_teryt("Wilanów"), "146516_8")
        self.assertEqual(fp.resolve_warsaw_teryt("wilanow"), "146516_8")
        self.assertEqual(fp.resolve_warsaw_teryt("Dzielnica Żoliborz"), "146519_8")
        self.assertEqual(fp.resolve_warsaw_teryt("Praga-Północ"), "146508_8")
        self.assertEqual(fp.resolve_warsaw_teryt("146505_8"), "146505_8")
        with self.assertRaises(ValueError):
            fp.resolve_warsaw_teryt("NonexistentDistrict")

    def test_build_warsaw_parcel_cql(self) -> None:
        cql = fp.build_warsaw_parcel_cql(473.0, 3.0, teryt_prefix="146516_8")
        self.assertEqual(
            cql,
            "ID_DZIALKI LIKE '146516_8.%' AND area(GEOMETRY) BETWEEN 470.00 AND 476.00",
        )
        cql_box = fp.build_warsaw_parcel_cql(
            500.0, 5.0, bbox_2178=(7500000.0, 5780000.0, 7501000.0, 5781000.0)
        )
        self.assertIn("BBOX(GEOMETRY,7500000.00,5780000.00,7501000.00,5781000.00,'EPSG:2178')", cql_box)
        self.assertIn("area(GEOMETRY) BETWEEN 495.00 AND 505.00", cql_box)


class TestParsersAndRendering(unittest.TestCase):
    def test_parse_gugik_egib_gml(self) -> None:
        gml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"
            xmlns:ms="http://mapserver.gis.umn.edu/mapserver"
            xmlns:gml="http://www.opengis.net/gml/3.2">
          <wfs:member>
            <ms:dzialki>
              <ms:ID_DZIALKI>146516_8.0001.10</ms:ID_DZIALKI>
              <ms:NUMER_DZIALKI>10</ms:NUMER_DZIALKI>
              <ms:geom>
                <gml:Polygon><gml:exterior><gml:LinearRing>
                  <gml:posList>480000 640000 480000 640020 480025 640020 480025 640000 480000 640000</gml:posList>
                </gml:LinearRing></gml:exterior></gml:Polygon>
              </ms:geom>
            </ms:dzialki>
          </wfs:member>
        </wfs:FeatureCollection>"""
        feats = fp.parse_gugik_egib_gml(gml, "dzialki")
        self.assertEqual(len(feats), 1)
        self.assertEqual(feats[0]["properties"]["ID_DZIALKI"], "146516_8.0001.10")
        area = fp.multipolygon_area(feats[0]["geometry"]["coordinates"])
        self.assertAlmostEqual(area, 500.0, places=4)

    def test_parse_listing_html(self) -> None:
        sample = """<!doctype html><html><head>
        <title>Sample detached house 240 m2 — Local UI</title></head><body>
        <div>plot 480 m²</div>
        <div>Usable / Total Area 240.0 m²</div>
        <div>Areas: ['SampleArea'] Streets: []</div>
        <a href="/listing/portal_a/1001?return_to=/">dup</a>
        <img src="/thumb/media/aa/sample1.jpg" alt="Photo 1"/>
        <img src="/static/favicon.svg" alt="icon"/>
        <script>
          const inferredLat = 52.23;
          const inferredLon = 21.01;
        </script></body></html>"""
        parsed = fp.parse_listing_html(sample, page_url="http://example.test:9000/listing/portal_b/2002")
        self.assertEqual(parsed["plot_area_m2"], 480.0)
        self.assertEqual(parsed["usable_area_m2"], 240.0)
        self.assertAlmostEqual(parsed["lat"], 52.23)
        self.assertAlmostEqual(parsed["lon"], 21.01)
        self.assertEqual(parsed["areas"], ["SampleArea"])
        self.assertEqual(parsed["grouped_paths"], ["/listing/portal_a/1001"])
        self.assertEqual(parsed["photos"], ["http://example.test:9000/thumb/media/aa/sample1.jpg"])

    def test_svg_renderers(self) -> None:
        parcel_geom = {
            "type": "MultiPolygon",
            "coordinates": [[[[0.0, 0.0], [20.0, 0.0], [20.0, 24.0], [0.0, 24.0], [0.0, 0.0]]]],
        }
        bldg_geom = {
            "type": "MultiPolygon",
            "coordinates": [[[[4.0, 4.0], [16.0, 4.0], [16.0, 14.0], [4.0, 14.0], [4.0, 4.0]]]],
        }
        match = {
            "id_dzialki": "146516_8.0001.10",
            "area_m2": 480.0,
            "dist_m": 250.0,
            "arc_score": 0,
            "addrs": ["ulica Przykładowa 1"],
            "buildings": [{"floors": 2, "rodzaj": "m", "area": 120.0}],
            "parcel_geom": parcel_geom,
            "building_geoms": [bldg_geom],
        }
        grid_svg = fp.build_candidates_grid_svg([match])
        self.assertIn("<svg", grid_svg)
        self.assertIn("ul. Przykładowa 1", grid_svg)
        self.assertIn("480.0m2", grid_svg)

        overlay_svg = fp.build_ortho_overlay_svg(
            b"\xff\xd8\xff",
            cx=10.0,
            cy=12.0,
            half_span=25.0,
            size_px=600,
            target_pid="146516_8.0001.10",
            nearby_parcels=[{"properties": {"ID_DZIALKI": "146516_8.0001.10"}, "geometry": parcel_geom}],
            target_buildings=[{"properties": {"ID_BUDYNKU": "B1"}, "geometry": bldg_geom}],
            nearby_addresses=[
                {"properties": {"NUMER_PORZADKOWY": "1"}, "geometry": {"coordinates": [10.0, 12.0]}}
            ],
        )
        self.assertIn("data:image/jpeg;base64,", overlay_svg)
        self.assertIn("xlink:href=\"data:image/jpeg;base64,", overlay_svg)
        self.assertIn("#00e5ff", overlay_svg)
        self.assertIn("#facc15", overlay_svg)


class TestDreamHomeShortcutAndReliability(unittest.TestCase):
    def test_haversine_m(self) -> None:
        self.assertAlmostEqual(fp.haversine_m(52.23, 21.01, 52.23, 21.01), 0.0, places=3)
        # ~0.01 deg lat is ~1112 m
        d = fp.haversine_m(52.23, 21.01, 52.24, 21.01)
        self.assertTrue(1050.0 < d < 1180.0, f"unexpected distance {d}")

    def test_extract_dreamhome_exact_pin(self) -> None:
        html_with_pin = """
        <script>
          const exactLat = 52.231;
          const exactLon = 21.012;
        </script>
        <form method="post" action="/listing/portal_a/1001/location">
          <textarea name="location">https:&#x2f;&#x2f;maps.example.test&#x2f;@52.231,21.012,18z</textarea>
        </form>"""
        pin = fp.extract_dreamhome_exact_pin(html_with_pin)
        self.assertAlmostEqual(pin["lat"], 52.231)
        self.assertAlmostEqual(pin["lon"], 21.012)
        self.assertEqual(pin["link"], "https://maps.example.test/@52.231,21.012,18z")

        html_empty = "<script>const exactLat = null; const exactLon = null;</script>"
        pin_empty = fp.extract_dreamhome_exact_pin(html_empty)
        self.assertIsNone(pin_empty["lat"])
        self.assertIsNone(pin_empty["link"])

    def test_build_dreamhome_update_payloads_preserves_far_old_pin(self) -> None:
        far_old = {
            "lat": 52.24,
            "lon": 21.02,
            "link": "https://maps.app.goo.gl/oldPinExample",
        }
        res = fp.build_dreamhome_update_payloads(
            lat=52.23,
            lon=21.01,
            address="ul. Przykładowa 1, 00-001 Warszawa",
            parcel_id="146516_8.0001.10",
            building_id="146516_8.0001.100_BUD",
            conversation_id="00000000-0000-0000-0000-000000000001",
            confidence="very-high",
            existing_pin=far_old,
        )
        # Must omit `location` so lat/lon + address + google_maps_url + note all persist
        self.assertNotIn("location", res["location_fields"])
        self.assertEqual(res["location_fields"]["use_exact"], "1")
        self.assertEqual(res["location_fields"]["address"], "ul. Przykładowa 1, 00-001 Warszawa")
        self.assertIn(
            "conversation://00000000-0000-0000-0000-000000000001",
            res["location_fields"]["note"],
        )
        self.assertTrue(res["preserved_old_pin"])
        self.assertIn(
            "from Antigravity, comment: old exact link https://maps.app.goo.gl/oldPinExample",
            res["comment_fields"]["body"],
        )

    def test_build_dreamhome_update_payloads_skips_preserve_for_nearby_pin(self) -> None:
        near_old = {
            "lat": 52.23 + 0.0001,
            "lon": 21.01 + 0.0001,
            "link": "https://maps.example.test/@52.23,21.01,18z",
        }
        res = fp.build_dreamhome_update_payloads(
            lat=52.23,
            lon=21.01,
            address="ul. Przykładowa 1, 00-001 Warszawa",
            parcel_id="146516_8.0001.10",
            conversation_id="conversation://00000000-0000-0000-0000-000000000001",
            confidence="high",
            existing_pin=near_old,
        )
        self.assertFalse(res["preserved_old_pin"])
        self.assertNotIn("old exact link", res["comment_fields"]["body"])

    def test_build_dreamhome_update_payloads_rejects_low_confidence(self) -> None:
        with self.assertRaises(ValueError):
            fp.build_dreamhome_update_payloads(
                lat=52.23,
                lon=21.01,
                address="ul. Testowa 1",
                parcel_id="146516_8.0001.10",
                conversation_id="abc",
                confidence="medium",
            )

    def test_blank_ortho_jpeg_detection(self) -> None:
        # 28 KB at 1000x1000 is a solid-white GUGiK tile; 298 KB is real ortho
        self.assertTrue(fp._is_likely_blank_ortho_jpeg(b"\xff" * 27_971, 1000))
        self.assertFalse(fp._is_likely_blank_ortho_jpeg(b"\xff" * 298_013, 1000))
        self.assertTrue(fp._is_likely_blank_ortho_jpeg(b"\xff" * 10_000, 600))
        self.assertFalse(fp._is_likely_blank_ortho_jpeg(b"\xff" * 95_000, 600))


if __name__ == "__main__":
    unittest.main()
