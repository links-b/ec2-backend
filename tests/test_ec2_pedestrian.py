import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlencode

import numpy as np

from ec2_pedestrian import E7, PedestrianData, PedestrianError, grams, snap_keys


class PedestrianTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        (self.root / "metadata.json").write_text(json.dumps({
            "schema": 1, "bounds": [139, 35, 140, 36], "source": {"snapshot_date": "2026-11-27"},
        }))
        with sqlite3.connect(self.root / "places.sqlite3") as db:
            db.executescript("""
                CREATE TABLE places (id INTEGER PRIMARY KEY, osm_type TEXT, osm_id INTEGER,
                                     name TEXT, category TEXT, lon REAL, lat REAL, priority INTEGER);
                CREATE TABLE names (name TEXT, place_id INTEGER);
                CREATE INDEX lookup_names ON names (name, place_id);
                CREATE VIRTUAL TABLE name_fts USING fts5(grams, name UNINDEXED, place_id UNINDEXED);
                INSERT INTO places VALUES (1,'node',29,'東京駅','railway/station',139.76,35.68,95);
                INSERT INTO places VALUES (2,'way',30,'新東京ビル','building/office',139.75,35.68,12);
            """)
            names = [("東京駅", 1), ("tokyo", 1), ("新東京ビル", 2)]
            db.executemany("INSERT INTO names VALUES (?,?)", names)
            db.executemany("INSERT INTO name_fts VALUES (?,?,?)", ((grams(n), n, ref) for n, ref in names))
        # Two connected edges. The first is one-way.
        nodes = np.round(E7 * np.array([[139.7600, 35.68], [139.7603, 35.68], [139.7606, 35.68]])).astype("i4")
        edges = np.array([[0, 1, 1], [1, 2, 3]], dtype="i4")
        keys = snap_keys((nodes[edges[:, 0]].astype("i8") + nodes[edges[:, 1]]) // 2)
        for name, item in (("nodes", nodes), ("edges", edges), ("adjacency", np.array([1, 2, 1])),
                           ("offsets", np.array([0, 1, 2, 3])), ("snap_edges", np.argsort(keys)),
                           ("snap_keys", np.sort(keys))):
            np.save(self.root / f"{name}.npy", item, allow_pickle=False)
        self.service = PedestrianData(self.root)

    def result(self, start, end):
        return self.service.route(urlencode({
            "from_lon": start, "from_lat": 35.68, "to_lon": end, "to_lat": 35.68,
        }))

    def test_japanese_prefix_and_english_alias(self):
        results = self.service.search(urlencode({"q": "東京", "lat": 35.68, "lon": 139.75}))
        self.assertEqual([f["id"] for f in results["features"]], ["node/29", "way/30"])
        results = self.service.search(urlencode({"q": "Ｔｏｋｙｏ Station"}))
        self.assertEqual(results["features"][0]["geometry"]["coordinates"], [139.76, 35.68])
        self.assertEqual(self.service.search("q=doesnotexist")["features"], [])

    def test_directed_route_and_segment_snap(self):
        route = self.result(139.7601, 139.7605)["features"][0]
        self.assertEqual(route["geometry"]["coordinates"],
                         [[139.7601, 35.68], [139.7603, 35.68], [139.7605, 35.68]])
        self.assertAlmostEqual(route["properties"]["distance_m"], 36.1, delta=.2)
        self.assertEqual(route["properties"]["start_snap_m"], 0)
        with self.assertRaises(PedestrianError) as error:
            self.result(139.7605, 139.7601)
        self.assertEqual((error.exception.status, error.exception.code), (404, "walking_route_not_found"))

    def test_travel_on_same_segment(self):
        route = self.result(139.7601, 139.7602)["features"][0]
        self.assertEqual(len(route["geometry"]["coordinates"]), 2)
        self.assertAlmostEqual(route["properties"]["distance_m"], 9, delta=.2)

    def test_fallback_from_disconnected_segment(self):
        nodes = np.round(E7 * np.array([
            [139.7600, 35.6800], [139.7603, 35.6800], [139.7606, 35.6800],
            [139.7600, 35.6801], [139.7601, 35.6801],
        ])).astype("i4")
        edges = np.array([[0, 1, 3], [1, 2, 3], [3, 4, 3]], dtype="i4")
        keys = snap_keys((nodes[edges[:, 0]].astype("i8") + nodes[edges[:, 1]]) // 2)
        for name, item in (("nodes", nodes), ("edges", edges), ("adjacency", np.array([1, 0, 2, 1, 4, 3])),
                           ("offsets", np.array([0, 1, 3, 4, 5, 6])), ("snap_edges", np.argsort(keys)),
                           ("snap_keys", np.sort(keys))):
            np.save(self.root / f"{name}.npy", item, allow_pickle=False)
        route = self.service.route("from_lon=139.76004&from_lat=35.6801&to_lon=139.7606&to_lat=35.68")
        result = route["features"][0]
        self.assertEqual(result["geometry"]["coordinates"][0], [139.76004, 35.68])
        self.assertAlmostEqual(result["properties"]["start_snap_m"], 11.1, delta=.15)

    def test_invalid_request_and_unavailable_data(self):
        for query, code in (("q=word&lat=35.0", "invalid_search"), ("q=word&limit=21", "invalid_limit"),
                            ("q=word&q=duplicate", "invalid_query"), ("q=word&lat=nan&lon=35", "invalid_coordinate")):
            with self.subTest(query=query):
                with self.assertRaises(PedestrianError) as error:
                    self.service.search(query)
                self.assertEqual((error.exception.status, error.exception.code), (400, code))
        with self.assertRaises(PedestrianError) as error:
            PedestrianData(self.root / "absent").search("q=word")
        self.assertEqual((error.exception.status, error.exception.code), (503, "osm_data_unavailable"))

    def test_route_busy_and_out_of_range(self):
        for _ in range(2):
            self.assertTrue(self.service.route_worker.acquire(blocking=False))
        self.service.route_worker.wait_s = 0
        try:
            with self.assertRaises(PedestrianError) as error:
                self.result(139.7601, 139.7605)
            self.assertEqual((error.exception.status, error.exception.code), (503, "walking_route_busy"))
        finally:
            for _ in range(2):
                self.service.route_worker.release()
        with self.assertRaises(PedestrianError) as error:
            self.result(139.7601, 139.999)
        self.assertEqual((error.exception.status, error.exception.code), (422, "route_span_too_large"))
