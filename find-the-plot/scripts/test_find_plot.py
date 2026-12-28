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


def _sq(x0: float, y0: float, w: float, h: float) -> list[list[list[float]]]:
    return [[[x0, y0], [x0 + w, y0], [x0 + w, y0 + h], [x0, y0 + h], [x0, y0]]]


class TestFastPathHelpers(unittest.TestCase):
    def test_polygon_centroid_is_precise_with_large_projected_coords(self) -> None:
        ring = _sq(7_509_000.0, 5_779_000.0, 20.0, 10.0)[0]
        cx, cy = fp.polygon_centroid(ring)
        self.assertAlmostEqual(cx, 7_509_010.0, places=3)
        self.assertAlmostEqual(cy, 5_779_005.0, places=3)

    def test_inner_point_of_l_shape_is_inside(self) -> None:
        ring = [[0, 0], [10, 0], [10, 2], [2, 2], [2, 10], [0, 10], [0, 0]]
        mp = [[[[float(a), float(b)] for a, b in ring]]]
        x, y = fp.inner_point(mp)
        self.assertTrue(fp.point_in_multipolygon(x, y, mp))

    def test_polygons_touch_detects_shared_wall_only(self) -> None:
        a = [_sq(0, 0, 10, 8)]
        b = [_sq(10.2, 0, 10, 8)]
        c = [_sq(15, 20, 5, 5)]
        self.assertTrue(fp.polygons_touch(a, b))
        self.assertFalse(fp.polygons_touch(a, c))

    def test_overlap_and_twin_building_spanning_two_parcels(self) -> None:
        parcel = [_sq(0, 0, 10, 30)]
        twin = {"type": "Feature", "properties": {"ID_BUDYNKU": "B1", "RODZAJ": "m", "KONDYGNACJE_NADZIEMNE": 2},
                "geometry": {"type": "Polygon", "coordinates": _sq(2, 5, 16, 10)}}
        blds = fp.summarize_buildings(parcel, [twin])
        self.assertEqual(len(blds), 1)
        self.assertLess(blds[0]["share"], 0.8)
        self.assertGreaterEqual(fp.effective_attached(blds[0]), 1)
        cx, cy = blds[0]["centroid_xy"]
        self.assertTrue(fp.point_in_multipolygon(cx, cy, parcel))

    def test_fingerprint_semi_detached_three_storeys(self) -> None:
        txt = ("Dom w zabudowie bliźniaczej przy ul. Sytej, osiedle \"Rezydencja Wilanówka\" zrealizowane w 2008 roku. "
               "Parter: salon. I piętro: sypialnie. II piętro: sypialnia. Basen, fotowoltaika. Zawady.")
        f = fp.extract_listing_fingerprint(txt)
        self.assertEqual(f["property_type"], "semi-detached")
        self.assertEqual(f["storeys_est"], 3)
        self.assertEqual(f["year_built"], 2008)
        self.assertIn("pool", f["features"])
        self.assertIn("solar", f["features"])
        self.assertEqual(f["warsaw_district"], "wilanow")
        self.assertIn("Sytej", f["street_mentions"])
        self.assertIn("Rezydencja Wilanówka", f["estate_names"])

    def test_street_key_handles_declension(self) -> None:
        self.assertEqual(fp._street_key("ul. Sytej"), fp._street_key("ulica Syta"))
        self.assertEqual(fp._street_key("Bruzdowej"), fp._street_key("ul. Bruzdowa"))

    def test_scoring_prefers_matching_semi_detached_on_named_street(self) -> None:
        fpr = {"property_type": "semi-detached", "storeys_est": 3, "street_mentions": ["Sytej"]}
        good = {"id_dzialki": "A", "area_m2": 273.2, "dist_m": 900.0, "addrs": ["ul. Syta 179M"],
                "buildings": [{"rodzaj": "m", "floors": 3, "area": 70.0, "attached": 1, "share": 1.0}]}
        bad = {"id_dzialki": "B", "area_m2": 272.0, "dist_m": 100.0, "addrs": ["ul. Inna 1"],
               "buildings": [{"rodzaj": "m", "floors": 1, "area": 200.0, "attached": 0, "share": 1.0}]}
        ranked = fp.rank_matches([bad, good], target_area=273.0, tol=3.0, usable_m2=196.0, fingerprint=fpr)
        self.assertEqual(ranked[0]["id_dzialki"], "A")
        self.assertTrue(any("street match" in w for w in ranked[0]["why"]))

    def test_wkt_parsing_polygon_and_multipolygon(self) -> None:
        mp = fp.wkt_to_multipolygon("SRID=2180;POLYGON((0 0,10 0,10 10,0 10,0 0),(2 2,4 2,4 4,2 4,2 2))")
        self.assertAlmostEqual(fp.multipolygon_area(mp), 96.0)
        mp2 = fp.wkt_to_multipolygon("MULTIPOLYGON(((0 0,1 0,1 1,0 1,0 0)),((5 5,7 5,7 7,5 7,5 5)))")
        self.assertEqual(len(mp2), 2)
        self.assertAlmostEqual(fp.multipolygon_area(mp2), 5.0)

    def test_rcn_address_and_area_matching(self) -> None:
        self.assertEqual(fp._rcn_address("MSC:Warszawa;UL:ulica Syta;NR_PORZ:181"), "ul. Syta 181, Warszawa")
        recs = [
            {"layer": "dzialki", "trans": "1", "parcel_area": "273", "usable_m2": None, "parcel_id": "P1", "dist_m": 50},
            {"layer": "dzialki", "trans": "1", "parcel_area": "273", "usable_m2": None, "parcel_id": "P1", "dist_m": 50},
            {"layer": "lokale", "trans": "2", "parcel_area": None, "usable_m2": "196.4", "parcel_id": None, "dist_m": 80},
            {"layer": "lokale", "trans": "3", "parcel_area": None, "usable_m2": "150", "parcel_id": None, "dist_m": 10},
        ]
        hits = fp.rcn_area_matches(recs, 273.0, 196.0)
        self.assertEqual([h["trans"] for h in hits], ["1", "2"])

    def test_prior_antigravity_comment_extraction(self) -> None:
        page = ("<div class='comment-body'>Antigravity exact location verified (very-high confidence): "
                "ul. Syta 179M, 02-987 Warszawa\nParcel: 146516_8.0611.43 | Building: 146516_8.0611.55_BUD\n"
                "Trace: conversation://b267a35e-783d-4a79-9f6f-4ca08764ce6c</div>")
        prior = fp.extract_prior_antigravity_result(page)
        self.assertIsNotNone(prior)
        self.assertEqual(prior["parcel_id"], "146516_8.0611.43")
        self.assertEqual(prior["building_id"], "146516_8.0611.55_BUD")
        self.assertEqual(prior["conversation"], "b267a35e-783d-4a79-9f6f-4ca08764ce6c")

    def test_listing_photos_tag_floor_plans(self) -> None:
        page = ('<title>T</title><img src="/thumb/a.webp?w=960" alt="Floor plan 1" />'
                '<img src="/thumb/b.jpg?w=640" alt="Photo 1" />')
        info = fp.parse_listing_html(page, page_url="http://h:9000/listing/x/1")
        self.assertEqual(info["photo_kinds"], ["floorplan", "photo"])

    def test_api_aliases_exist(self) -> None:
        self.assertIs(fp.wgs84_to_epsg2178, fp.wgs84_to_2178)
        self.assertIs(fp.wgs84_to_epsg2180, fp.wgs84_to_2180)
        self.assertEqual(fp.WARSAW_WFS, fp.WARSAW_WFS_URL)
        for name in fp.STABLE_API:
            self.assertTrue(callable(getattr(fp, name)), name)

    def test_conversation_id_detection(self) -> None:
        import os
        from unittest import mock
        self.assertEqual(fp.detect_conversation_id("abc"), "abc")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "env-id"}):
            self.assertEqual(fp.detect_conversation_id(None), "env-id")
        uid = "11788d07-9d0f-403b-909c-0675c66ef84b"
        with mock.patch.dict(os.environ, {"PWD": f"/srv/agent/.gemini/antigravity-cli/brain/{uid}/scratch"}, clear=True):
            with mock.patch.object(os, "getcwd", return_value="/"):
                self.assertEqual(fp.detect_conversation_id(None), uid)

    def test_street_cleaning_and_query_stem(self) -> None:
        self.assertEqual(fp._clean_street_mention("Syta Bliźniak"), "Syta")
        self.assertEqual(fp._clean_street_mention("Aleksandra Kostki Napierskiego Dom"), "Aleksandra Kostki Napierskiego")
        self.assertIsNone(fp._clean_street_mention("name"))
        self.assertEqual(fp._street_query_stem("Sytej"), "Syt")
        self.assertEqual(fp._street_query_stem("Bruzdowej"), "Bruzdow")
        self.assertEqual(fp._street_query_stem("Aleksandra Kostki Napierskiego"), "Napiersk")

    def test_fingerprint_does_not_force_one_storey_when_pietro_present(self) -> None:
        txt = "Dom 1-piętrowy z parterowym salonem i poddaszem użytkowym przy ul. Sytej Bliźniak"
        f = fp.extract_listing_fingerprint(txt)
        self.assertNotEqual(f["storeys_est"], 1)
        self.assertTrue(f["has_attic"])
        self.assertEqual(f["street_mentions"], ["Sytej"])

    def test_undivided_2x_semi_detached_scores_well(self) -> None:
        fpr = {"property_type": "semi-detached", "storeys_est": 2, "street_mentions": ["Prętowa"]}
        undivided = {
            "id_dzialki": "TWIN", "area_m2": 1200.0, "dist_m": 120.0, "addrs": ["ul. Prętowa 19P"],
            "buildings": [{"rodzaj": "m", "floors": 2, "area": 254.0, "attached": 0, "share": 1.0}],
        }
        wrong = {
            "id_dzialki": "WRONG", "area_m2": 600.0, "dist_m": 800.0, "addrs": ["ul. Inna 5"],
            "buildings": [{"rodzaj": "m", "floors": 1, "area": 60.0, "attached": 0, "share": 1.0}],
        }
        ranked = fp.rank_matches([wrong, undivided], target_area=600.0, tol=48.0, usable_m2=240.0, fingerprint=fpr)
        self.assertEqual(ranked[0]["id_dzialki"], "TWIN")
        self.assertTrue(any("twin footprint" in w or "shared plot" in w for w in ranked[0]["why"]))

    def test_dedup_pins_merges_close_and_keeps_distinct(self) -> None:
        pins = fp.dedup_pins([(52.23, 21.01), (52.23 + 0.0001, 21.01 + 0.0001), (52.24, 21.02)])
        self.assertEqual(len(pins), 2)

    def test_build_enriched_record_keeps_empty_near_pin(self) -> None:
        pf = {"type": "Feature", "properties": {"ID_DZIALKI": "146516_8.0001.1"},
              "geometry": {"type": "Polygon", "coordinates": _sq(7_509_000.0, 5_779_000.0, 20.0, 25.0)}}
        mp = fp.geometry_to_multipolygon(pf["geometry"])
        rec = fp._build_enriched_record(
            pfeature=pf, p_mp=mp, p_area=500.0, nationwide=False,
            pins_xy=[(7_509_020.0, 5_779_010.0)], bfeats=[], afeats=[],
            include_empty=False, include_empty_near_m=150.0,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertTrue(rec["empty_building"])
    def test_tiny_shed_penalized_and_poziom_phrase_safe(self) -> None:
        f = fp.extract_listing_fingerprint("Na 1 poziomie znajduje się salon, kuchnia i łazienka.")
        self.assertNotEqual(f["storeys_est"], 1)
        shed = {"id_dzialki": "S", "area_m2": 283.0, "dist_m": 100.0, "addrs": [],
                "buildings": [{"rodzaj": "m", "floors": 1, "area": 1.9, "attached": 0, "share": 1.0}]}
        house = {"id_dzialki": "H", "area_m2": 283.0, "dist_m": 100.0, "addrs": [],
                 "buildings": [{"rodzaj": "m", "floors": 2, "area": 110.0, "attached": 0, "share": 1.0}]}
        ranked = fp.rank_matches([shed, house], target_area=283.0, tol=10.0, usable_m2=200.0, fingerprint={"property_type": "unknown"})
        self.assertEqual(ranked[0]["id_dzialki"], "H")
    def test_plot_area_typo_repaired_from_description(self) -> None:
        page = ("<title>Dom 200 m2</title>plot 41900 m² "
                "Opis (Polish original) działka: 419 m², dom w zabudowie bliźniaczej. English translation")
        info = fp.parse_listing_html(page)
        self.assertEqual(info["plot_area_m2"], 419.0)
        self.assertEqual(info["plot_typo_repaired"], (41900.0, 419.0))

    def test_composite_adjacent_parcels_detected_and_scored(self) -> None:
        g1 = {"type": "Polygon", "coordinates": _sq(0.0, 0.0, 20.0, 16.5)}   # 330 m2
        g2 = {"type": "Polygon", "coordinates": _sq(20.0, 0.0, 12.1, 20.0)}  # 242 m2 -> sum 572 m2
        pool = {
            "146505_8.0409.16": [{"properties": {"ID_DZIALKI": "146505_8.0409.16"}, "geometry": g1}, {"local"}],
            "146505_8.0409.15": [{"properties": {"ID_DZIALKI": "146505_8.0409.15"}, "geometry": g2}, {"local"}],
        }
        matches = [{
            "id_dzialki": "146505_8.0409.16", "area_m2": 330.0, "dist_m": 200.0, "addrs": [],
            "sources": ["local"], "parcel_geom": g1,
            "buildings": [{"rodzaj": "m", "floors": 3, "area": 100.0, "attached": 1, "share": 1.0}],
        }]
        hits = fp.detect_composite_parcels(matches, pool, target_area=572.0, in_warsaw=False)
        self.assertEqual(hits, 1)
        self.assertAlmostEqual(matches[0]["composite_sum"], 572.0, places=1)
        sc, why = fp.score_candidate(matches[0], target_area=572.0, tol=20.0, usable_m2=250.0, fingerprint={"property_type": "semi-detached", "storeys_est": 3})
        self.assertTrue(any("composite" in w for w in why))
        self.assertGreater(sc, 7.0)

    def test_suburb_and_offplan_detection(self) -> None:
        txt = 'Inwestycja "Riverside" w Kępa Oborska, gm. Konstancin-Jeziorna, stan deweloperski, 253,12 m².'
        f = fp.extract_listing_fingerprint(txt)
        self.assertEqual(f["suburb_commune"], "konstancin")
        self.assertTrue(f["is_offplan"])
        self.assertIn("253,12", f["usable_2dec"])
        qs = fp.suggest_offplan_web_queries({"fingerprint": f, "usable_area_m2": 253.12})
        self.assertTrue(len(qs) >= 1 and "253,12" in " ".join(qs))
    def test_attached_ignores_garage_and_underground_storey_ignored(self) -> None:
        parcel = [_sq(0.0, 0.0, 30.0, 30.0)]
        house = {"type": "Feature", "properties": {"ID_BUDYNKU": "H1", "RODZAJ": "m", "KONDYGNACJE_NADZIEMNE": 2},
                 "geometry": {"type": "Polygon", "coordinates": _sq(5.0, 5.0, 12.0, 10.0)}}
        garage = {"type": "Feature", "properties": {"ID_BUDYNKU": "G1", "RODZAJ": "t", "KONDYGNACJE_NADZIEMNE": 1},
                  "geometry": {"type": "Polygon", "coordinates": _sq(17.1, 5.0, 6.0, 8.0)}}
        blds = fp.summarize_buildings(parcel, [house, garage])
        h = [b for b in blds if b["id"] == "H1"][0]
        self.assertEqual(h["attached"], 0)
        f = fp.extract_listing_fingerprint("Dom posiada 1 kondygnację podziemną oraz parter i piętro.")
        self.assertEqual(f["storeys_est"], 2)

    def test_read_conversation_token_usage_sums_and_deduplicates(self) -> None:
        import json
        import os
        import tempfile
        from unittest import mock

        cid = "11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "brain" / cid / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            tpath = logs_dir / "transcript.jsonl"
            lines = [
                json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"}),
                json.dumps({
                    "step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                    "input_tokens": 15000, "cache_read_tokens": 0, "output_tokens": 400,
                }),
                # Duplicate step_index 1 should replace rather than double-count
                json.dumps({
                    "step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                    "input_tokens": 15891, "cache_read_tokens": 0, "output_tokens": 571,
                }),
                json.dumps({
                    "step_index": 4, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                    "input_tokens": 3125, "cache_read_tokens": 13834, "output_tokens": 53,
                }),
                json.dumps({
                    "step_index": 9, "type": "CHECKPOINT", "model": "gemini-4-neon-high",
                    "input_tokens": 2000, "cache_read_tokens": 16000, "output_tokens": 300,
                }),
                "{truncated-json-line",
            ]
            tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": tmp}, clear=True):
                found = fp.find_conversation_transcript(f"conversation://{cid}")
                self.assertEqual(found, tpath)
                usage = fp.read_conversation_token_usage(cid)

            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertEqual(usage["cached_input_tokens"], 29834)
            self.assertEqual(usage["uncached_input_tokens"], 21016)
            self.assertEqual(usage["output_tokens"], 924)
            self.assertEqual(usage["turns"], 3)
            self.assertEqual(usage["model"], "gemini-4-neon-high")

    def test_find_conversation_transcript_from_pwd_and_full_fallback(self) -> None:
        import os
        import tempfile
        from unittest import mock

        cid = "22222222-3333-4444-5555-666666666666"
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / ".gemini" / "antigravity-cli" / "brain" / cid
            scratch = brain / "scratch" / "work"
            logs_dir = brain / ".system_generated" / "logs"
            scratch.mkdir(parents=True)
            logs_dir.mkdir(parents=True)
            full_path = logs_dir / "transcript_full.jsonl"
            full_path.write_text('{"step_index": 1, "input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 20}\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"PWD": str(scratch)}, clear=True):
                with mock.patch.object(os, "getcwd", return_value="/"):
                    found = fp.find_conversation_transcript(cid)
            self.assertEqual(found, full_path)

    def test_build_dreamhome_update_payloads_includes_token_usage_in_comment(self) -> None:
        usage = {
            "cached_input_tokens": 439743,
            "uncached_input_tokens": 67635,
            "output_tokens": 11008,
            "turns": 12,
            "model": "gemini-4-neon-high",
        }
        res = fp.build_dreamhome_update_payloads(
            lat=52.1642,
            lon=21.1154,
            address="ul. Syta 179M, 02-987 Warszawa",
            parcel_id="146516_8.0611.43",
            building_id="146516_8.0611.55_BUD",
            conversation_id="f518bb7d-a4e7-417a-8626-d50def568dfa",
            confidence="high",
            summary="Roof and pool match",
            token_usage=usage,
        )
        body = res["comment_fields"]["body"]
        self.assertIn(
            "Tokens: cached input 439,743 | uncached input 67,635 | output 11,008 (12 turns, gemini-4-neon-high)",
            body,
        )
        # Token line belongs in the comment, not cluttering the location pin note
        self.assertNotIn("Tokens:", res["location_fields"]["note"])
        # Existing prior-result parser must still extract all fields cleanly
        prior = fp.extract_prior_antigravity_result(f"<div class='comment-body'>{body}</div>")
        self.assertIsNotNone(prior)
        assert prior is not None
        self.assertEqual(prior["parcel_id"], "146516_8.0611.43")
        self.assertEqual(prior["building_id"], "146516_8.0611.55_BUD")
        self.assertEqual(prior["conversation"], "f518bb7d-a4e7-417a-8626-d50def568dfa")

        # Omitting turns/model keeps a clean token line without empty parentheses
        res_plain = fp.build_dreamhome_update_payloads(
            lat=52.1642,
            lon=21.1154,
            address="ul. Syta 179M, 02-987 Warszawa",
            parcel_id="146516_8.0611.43",
            conversation_id="f518bb7d-a4e7-417a-8626-d50def568dfa",
            confidence="high",
            token_usage={"cached_input_tokens": 1000, "uncached_input_tokens": 200, "output_tokens": 50},
        )
        self.assertIn(
            "Tokens: cached input 1,000 | uncached input 200 | output 50",
            res_plain["comment_fields"]["body"],
        )
        self.assertNotIn("()", res_plain["comment_fields"]["body"])

        # Absent token usage omits the Tokens line completely
        res_none = fp.build_dreamhome_update_payloads(
            lat=52.1642,
            lon=21.1154,
            address="ul. Syta 179M, 02-987 Warszawa",
            parcel_id="146516_8.0611.43",
            conversation_id="f518bb7d-a4e7-417a-8626-d50def568dfa",
            confidence="high",
        )
        self.assertNotIn("Tokens:", res_none["comment_fields"]["body"])


if __name__ == "__main__":
    unittest.main()
