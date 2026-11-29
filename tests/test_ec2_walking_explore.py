import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import numpy as np

from ec2_pedestrian import E7, PedestrianData, PedestrianError, distance, segment_key, snap_keys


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
