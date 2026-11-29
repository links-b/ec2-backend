import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import numpy as np

from ec2_landmark_index import build_cache
from ec2_pedestrian import E7, PedestrianData, PedestrianError, WalkingExploration, distance, segment_key, snap_keys


def make_graph(root, coordinates, links):
    nodes = np.round(E7 * np.array(coordinates)).astype("i4")
    edges = np.array(links, dtype="i4")
    neighbors = [[] for _ in nodes]
    for left, right, directions in links:
        if directions & 1:
            neighbors[left].append(right)
        if directions & 2:
            neighbors[right].append(left)
    offsets = np.cumsum([0, *(len(adjacent) for adjacent in neighbors)])
    keys = snap_keys((nodes[edges[:, 0]].astype("i8") + nodes[edges[:, 1]]) // 2)
    order = np.argsort(keys, kind="stable")
    arrays = {
        "nodes": nodes, "edges": edges, "offsets": offsets,
        "adjacency": np.array([vertex for adjacent in neighbors for vertex in sorted(adjacent)]),
        "snap_edges": order, "snap_keys": keys[order],
    }
    for name, values in arrays.items():
        np.save(root / f"{name}.npy", values, allow_pickle=False)
    (root / "metadata.json").write_text(json.dumps({
        "schema": 1, "bounds": [139, 35, 140, 36], "source": {"snapshot_date": "2026-11-27"},
    }))
    return PedestrianData(root)


class ExploreWalkingTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.vertices = [
            (139.76, 35.68), (139.7612, 35.68), (139.7612, 35.681), (139.76, 35.681),
        ]
        self.edges = [(0, 1, 3), (1, 2, 3), (2, 3, 3), (0, 3, 3)]

    @staticmethod
    def query(mode, goal, seed=42, longitude=139.7605):
        return urlencode({"from_lat": 35.68, "from_lon": longitude,
                          "distance_m": goal, "mode": mode, "seed": seed})

    def test_loop_closes_at_an_interior_snap_using_each_part_once(self):
        service = make_graph(self.root, self.vertices, self.edges)
        result = service.explore(self.query("loop", 440))
        line = result["features"][0]["geometry"]["coordinates"]
        self.assertEqual(line[0], [139.7605, 35.68])
        self.assertEqual(line[-1], line[0])
        segments = [segment_key(left, right) for left, right in zip(line, line[1:])]
        self.assertEqual(len(segments), len(set(segments)))
        self.assertEqual(len(segments), 5)
        self.assertAlmostEqual(sum(distance(a, b) for a, b in zip(line, line[1:])), 439, delta=2)
        self.assertEqual(result, service.explore(self.query("loop", 440)))

    def test_native_search_preserves_blocked_segments_across_duplicate_nodes(self):
        vertices = [*self.vertices, self.vertices[0], self.vertices[1]]
        edges = [*self.edges, (0, 4, 3), (4, 5, 3), (5, 1, 3)]
        service = make_graph(self.root, vertices, edges)
        graph = service.dataset(routing=True)[3]
        if graph.native is None:
            self.skipTest("Rust walking solver unavailable")
        blocked = {segment_key(*vertices[:2])}
        native = WalkingExploration(graph, 440, 42, True)
        result = native.path(0, 1, 500, blocked)
        with patch.object(graph, "native", None):
            python = WalkingExploration(graph, 440, 42, True)
            expected = python.path(0, 1, 500, blocked)
        self.assertEqual(result[0], [0, 3, 2, 1])
        self.assertEqual(result[0], expected[0])
        self.assertAlmostEqual(result[1], expected[1])
        self.assertEqual(native.expansions, python.expansions)

    def test_native_search_reports_consumed_budget_on_limit(self):
        service = make_graph(self.root, self.vertices, self.edges)
        graph = service.dataset(routing=True)[3]
        if graph.native is None:
            self.skipTest("Rust walking solver unavailable")
        native = WalkingExploration(graph, 440, 42, True)
        native.max_expansions = 1
        self.assertIsNone(native.path(0, 2, 500, set()))
        self.assertTrue(native.limited)
        self.assertEqual(native.expansions, 1)

    def test_one_way_chooses_between_nearby_targets_by_seed(self):
        service = make_graph(self.root, self.vertices, self.edges)
        endpoints = set()
        for seed in range(12):
            result = service.explore(self.query("one_way", 110, seed=seed, longitude=139.76))
            line = result["features"][0]["geometry"]["coordinates"]
            self.assertNotEqual(line[0], line[-1])
            self.assertAlmostEqual(sum(distance(a, b) for a, b in zip(line, line[1:])), 110, delta=25)
            endpoints.add(tuple(line[-1]))
        self.assertGreater(len(endpoints), 1)

    def test_defaults_and_invalid_controls(self):
        service = make_graph(self.root, self.vertices, self.edges)
        query = "from_lat=35.68&from_lon=139.76&distance_m=110"
        with patch("ec2_pedestrian.randbits", return_value=42):
            result = service.explore(query)
        self.assertEqual((result["mode"], result["seed"]), ("one_way", 42))
        for invalid, code in (
            (query.replace("110", "5001"), "invalid_explore_distance"),
            (query + "&mode=out_and_back", "invalid_explore_mode"),
            (query + "&seed=4294967296", "invalid_explore_seed"),
            (query + "&distance_m=110", "invalid_query"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(PedestrianError) as error:
                service.explore(invalid)
            self.assertEqual((error.exception.status, error.exception.code), (400, code))

    def test_one_way_routes_to_the_first_ranked_verified_landmark(self):
        service = make_graph(self.root, self.vertices, self.edges)
        with sqlite3.connect(self.root / "places.sqlite3") as db:
            db.execute("""CREATE TABLE places (
                id INTEGER PRIMARY KEY, osm_type TEXT, osm_id INTEGER, name TEXT,
                category TEXT, lon REAL, lat REAL, priority INTEGER
            )""")
            db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?)", [
                (1, "node", 101, "Garden", "leisure/garden", 139.7612, 35.68, 73),
                (2, "node", 102, "Park", "leisure/park", 139.76, 35.681, 73),
                (3, "node", 103, "Too close", "leisure/park", 139.76001, 35.68, 73),
            ])
        query = self.query("one_way", 110, longitude=139.76)
        with patch("ec2_pedestrian.rank_landmarks", return_value=None):
            local = service.explore(query)
        self.assertEqual(local["destination_selection"], "landmark_fallback")
        with TemporaryDirectory() as directory:
            index = build_cache(self.root, Path(directory))
            with sqlite3.connect(index) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM landmark_positions").fetchone()[0], 3)
            with patch.dict("os.environ", {"TOKYO_WALK_LANDMARK_INDEX_DIR": directory}), \
                    patch("ec2_pedestrian.rank_landmarks", return_value=None):
                self.assertEqual(service.explore(query), local)
        self.assertEqual(set(item["id"] for item in local["landmarks"]), {"node/101", "node/102"})
        with patch("ec2_pedestrian.rank_landmarks", return_value=[1, 0]) as rank:
            ranked = service.explore(query)
        rank.assert_called_once()
        self.assertEqual(ranked["destination_selection"], "bedrock")
        self.assertEqual(ranked["landmarks"], list(reversed(local["landmarks"])))
        feature = ranked["features"][0]
        self.assertEqual(feature["geometry"]["coordinates"][-1], ranked["landmarks"][0]["coordinate"])
        self.assertEqual(feature["properties"]["distance_m"], ranked["landmarks"][0]["distance_m"])
        with patch("ec2_pedestrian.rank_landmarks") as rank:
            service.explore(self.query("loop", 440))
        rank.assert_not_called()

    def test_tree_does_not_return_a_backtracked_loop(self):
        service = make_graph(self.root, self.vertices, self.edges[:3])
        with self.assertRaises(PedestrianError) as error:
            service.explore(self.query("loop", 260))
        self.assertIn(error.exception.status, (404, 422))

    def test_one_way_cycle_is_followed_in_its_legal_direction(self):
        links = [(0, 1, 1), (1, 2, 1), (2, 3, 1), (0, 3, 2)]
        service = make_graph(self.root, self.vertices, links)
        result = service.explore(self.query("loop", 440))
        line = result["features"][0]["geometry"]["coordinates"]
        self.assertEqual(line, [
            [139.7605, 35.68], [139.7612, 35.68], [139.7612, 35.681],
            [139.76, 35.681], [139.76, 35.68], [139.7605, 35.68],
        ])

    def test_reverse_directions_cannot_create_a_cycle(self):
        links = [(0, 1, 1), (1, 2, 1), (2, 3, 1), (0, 3, 1)]
        service = make_graph(self.root, self.vertices, links)
        with self.assertRaises(PedestrianError) as error:
            service.explore(self.query("loop", 440))
        self.assertIn(error.exception.status, (404, 422))
