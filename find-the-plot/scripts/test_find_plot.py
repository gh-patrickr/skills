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
        self.assertIn("#00e5ff", overlay_svg)
        self.assertIn("#facc15", overlay_svg)


if __name__ == "__main__":
    unittest.main()
