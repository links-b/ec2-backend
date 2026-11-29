"""Walking route contracts tested against tiny indexed street networks."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from random import Random
import runpy
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import ModuleType
import sqlite3
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import numpy as np

from ec2_pedestrian import (
    ATTRIBUTION,
    E7,
    MAX_SNAP_M,
    MAX_SNAP_PER_BAND,
    METRES_PER_X,
    METRES_PER_Y,
    SNAP_BAND_M,
    PedestrianData,
    PedestrianError,
    WalkingExploration,
    snap_keys,
)
from ec2_readiness import check_routing


ORIGIN_LON = 139.76
ORIGIN_LAT = 35.68
SOURCE = {"name": "OpenStreetMap", "snapshot_date": "2026-11-27"}


def point(east_m, north_m):
    """Place a fixture point in WGS84, matching the route index precision."""
    return round(ORIGIN_LON + east_m / METRES_PER_X, 7), round(ORIGIN_LAT + north_m / METRES_PER_Y, 7)


def query(start, end):
    return urlencode({"from_lon": start[0], "from_lat": start[1], "to_lon": end[0], "to_lat": end[1]})


def write_graph(root, points, edges, bounds=(139, 35, 140, 36)):
    """Publish the six read-only arrays consumed by the real walking backend."""
    nodes = np.rint(E7 * np.asarray(points)).astype("i4")
    segments = np.asarray(edges, dtype="i4")
    outgoing = [[] for _ in nodes]
    for left, right, mask in edges:
        if mask & 1:
            outgoing[left].append(right)
        if mask & 2:
            outgoing[right].append(left)
    adjacency = np.array([neighbor for group in outgoing for neighbor in group], dtype="i4")
    offsets = np.cumsum([0, *(len(group) for group in outgoing)], dtype="u8")
    keys = snap_keys((nodes[segments[:, 0]].astype("i8") + nodes[segments[:, 1]]) // 2)
    order = np.argsort(keys, kind="stable")
    for name, value in (
        ("nodes", nodes), ("edges", segments), ("adjacency", adjacency), ("offsets", offsets),
        ("snap_keys", keys[order]), ("snap_edges", order),
    ):
        np.save(root / f"{name}.npy", value, allow_pickle=False)
    (root / "metadata.json").write_text(json.dumps({"schema": 1, "source": SOURCE, "bounds": bounds}),
                                      encoding="utf-8")
    return PedestrianData(root)


class WalkingRouteContractTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make_street(self, nodes=5):
        points = [point(index * 20, 0) for index in range(nodes)]
        return write_graph(self.root, points, [(i, i + 1, 3) for i in range(nodes - 1)])

    def assert_route_error(self, pedestrian, start, end, status, code):
        with self.assertRaises(PedestrianError) as raised:
            pedestrian.route(query(start, end))
        self.assertEqual((raised.exception.status, raised.exception.code), (status, code))

    def test_shortest_path_preserves_geometry_order_and_excludes_snap_offsets(self):
        points = [point(0, 0), point(30, 0), point(60, 0), point(90, 0),
                  point(30, 30), point(60, 30)]
        pedestrian = write_graph(self.root, points, [
            (0, 1, 3), (1, 4, 3), (4, 5, 3), (5, 2, 3), (2, 3, 3), (1, 2, 3),
        ])
        start, end = point(5, 5), point(85, -4)
        result = pedestrian.route(query(start, end))
        expected = [list(point(5, 0)), list(points[1]), list(points[2]), list(point(85, 0))]
        self.assertEqual(result["type"], "FeatureCollection")
        self.assertEqual(result["profile"], "walking")
        self.assertEqual(result["source"], SOURCE)
        self.assertEqual(result["attribution"], ATTRIBUTION)
        self.assertEqual(len(result["features"]), 1)
        feature = result["features"][0]
        self.assertEqual(feature["type"], "Feature")
        self.assertEqual(feature["geometry"], {"type": "LineString", "coordinates": expected})
        self.assertEqual(feature["properties"], {
            "distance_m": 80.0, "estimated_duration_s": 62, "start_snap_m": 5.0, "end_snap_m": 4.0,
        })
        reverse = pedestrian.route(query(end, start))["features"][0]
        self.assertEqual(reverse["geometry"]["coordinates"], expected[::-1])
        self.assertEqual(reverse["properties"]["start_snap_m"], 4.0)
        self.assertEqual(reverse["properties"]["end_snap_m"], 5.0)

    def test_reverse_oneway_uses_legal_detour_in_place_of_shorter_segment(self):
        points = [point(0, 0), point(30, 0), point(60, 0), point(90, 0),
                  point(30, 25), point(60, 25)]
        pedestrian = write_graph(self.root, points, [
            (0, 1, 3), (1, 2, 1), (2, 3, 3), (1, 4, 3), (4, 5, 3), (5, 2, 3),
        ])
        forward = pedestrian.route(query(point(5, 0), point(85, 0)))["features"][0]
        self.assertEqual(forward["properties"]["distance_m"], 80.0)
        reverse = pedestrian.route(query(point(85, 0), point(5, 0)))["features"][0]
        self.assertEqual(reverse["properties"]["distance_m"], 130.0)
        self.assertEqual(reverse["geometry"]["coordinates"], [
            list(point(85, 0)), list(points[2]), list(points[5]),
            list(points[4]), list(points[1]), list(point(5, 0)),
        ])

    def test_shortest_paths_match_bellman_ford_on_seeded_directed_networks(self):
        points = [point(east * 15, north * 15) for north in range(5) for east in range(5)]
        # A traversable perimeter guarantees a route in both directions.
        perimeter = (0, 1, 2, 3, 4, 9, 14, 19, 24, 23, 22, 21, 20, 15, 10, 5, 0)
        backbone = {tuple(sorted(pair)) for pair in zip(perimeter, perimeter[1:])}
        possible = set(backbone)
        for node in range(len(points)):
            if node % 5 < 4:
                possible.add((node, node + 1))
            if node // 5 < 4:
                possible.add((node, node + 5))
            if node % 5 < 4 and node // 5 < 4:
                possible.add((node, node + 6))
        for seed in (15, 33, 92, 106):
            rng = Random(seed)
            edges = [(left, right, 3 if (left, right) in backbone else rng.randint(1, 3))
                     for left, right in sorted(possible)]
            pedestrian = write_graph(self.root, points, edges)
            allowed = {}
            for left, right, mask in edges:
                distance_m = math.hypot((points[left][0] - points[right][0]) * METRES_PER_X,
                                        (points[left][1] - points[right][1]) * METRES_PER_Y)
                if mask & 1:
                    allowed[left, right] = distance_m
                if mask & 2:
                    allowed[right, left] = distance_m
            for start, end in ((0, 24), (20, 4), (4, 15), (14, 0)):
                with self.subTest(seed=seed, start=start, end=end):
                    shortest = [math.inf] * len(points)
                    shortest[start] = 0.0
                    for _ in points[1:]:
                        for (left, right), distance_m in allowed.items():
                            shortest[right] = min(shortest[right], shortest[left] + distance_m)
                    route = pedestrian.route(query(points[start], points[end]))["features"][0]
                    vertices = [points.index(tuple(p)) for p in route["geometry"]["coordinates"]]
                    self.assertEqual((vertices[0], vertices[-1]), (start, end))
                    self.assertEqual(len(vertices), len(set(vertices)))
                    self.assertTrue(all(pair in allowed for pair in zip(vertices, vertices[1:])))
                    self.assertAlmostEqual(route["properties"]["distance_m"], shortest[end], delta=0.051)

    def test_grade_separated_crossing_without_shared_osm_node_stays_disconnected(self):
        across = [point(x, 0) for x in range(-200, 201, 20)]
        up = [point(0, y) for y in range(-200, 201, 20)]
        self.assertEqual(across[10], up[10])
        edges = ([(i, i + 1, 3) for i in range(len(across) - 1)] +
                 [(len(across) + i, len(across) + i + 1, 3) for i in range(len(up) - 1)])
        pedestrian = write_graph(self.root, across + up, edges)
        self.assert_route_error(pedestrian, point(-190, 0), point(0, 190), 404, "walking_route_not_found")

    def test_snap_threshold_and_nearest_segment_interior(self):
        points = [point(0, 0), point(35, 0), point(0, -14), point(35, -14)]
        pedestrian = write_graph(self.root, points, [(0, 1, 3), (2, 3, 3)])
        from_lat_offset = MAX_SNAP_M - 1
        result = pedestrian.route(query(point(12, from_lat_offset), point(25, 2)))["features"][0]
        self.assertEqual(result["geometry"]["coordinates"], [list(point(12, 0)), list(point(25, 0))])
        self.assertEqual(result["properties"]["start_snap_m"], float(from_lat_offset))
        self.assertEqual(result["properties"]["distance_m"], 13.0)
        self.assert_route_error(pedestrian, point(12, MAX_SNAP_M + 1), point(25, 2), 422, "no_walkable_segment")

    def test_dense_snap_search_caps_candidates_per_radial_band(self):
        centers = [(east, north) for east in range(-144, 145, 9) for north in range(-144, 145, 9)]
        points = [point(east + side, north) for east, north in centers for side in (-0.4, 0.4)]
        pedestrian = write_graph(self.root, points, [(i, i + 1, 3) for i in range(0, len(points), 2)])
        graph = pedestrian.dataset(routing=True)[-1]
        options = graph.snaps(point(0, 0))
        errors = [offset for _, _, _, offset in options]
        bands = Counter(int(offset / SNAP_BAND_M) for offset in errors)
        self.assertEqual(errors, sorted(errors))
        self.assertAlmostEqual(errors[0], 0.0)
        self.assertLessEqual(errors[-1], MAX_SNAP_M)
        self.assertEqual(max(bands.values()), MAX_SNAP_PER_BAND)

    def test_unwalked_direct_span_and_coverage_rejected_separately(self):
        pedestrian = write_graph(self.root, [point(0, 0), point(20, 0)], [(0, 1, 3)],
                                 bounds=(139.75, 35.67, 139.77, 35.69))
        self.assert_route_error(pedestrian, point(5, 0), point(12_006, 0), 422, "route_span_too_large")
        self.assert_route_error(pedestrian, point(5, 0), (139.76, 35.6901), 422, "outside_osm_coverage")
        self.assert_route_error(pedestrian, (139.7499, 35.68), point(5, 0), 422, "outside_osm_coverage")

    def test_search_limits_actual_routed_length_and_geometry(self):
        pedestrian = self.make_street()
        start, end = point(1, 0), point(79, 0)
        self.assertEqual(pedestrian.route(query(start, end))["features"][0]["properties"]["distance_m"], 78.0)
        with patch("ec2_pedestrian.MAX_PATH_M", 77):
            self.assert_route_error(pedestrian, start, end, 422, "route_search_limit")
        with patch("ec2_pedestrian.MAX_GEOMETRY_POINTS", 2):
            self.assert_route_error(pedestrian, start, end, 422, "route_search_limit")

    def test_search_expansion_limit_stops_graph_traversal(self):
        graph = self.make_street().dataset(routing=True)[-1]
        start, end = point(1, 0), point(79, 0)
        with self.assertRaisesRegex(PedestrianError, "^route_search_limit$") as raised:
            graph.search(graph.snaps(start)[:1], graph.snaps(end)[:1], end, float("inf"), max_expansions=1)
        self.assertEqual(raised.exception.status, 422)

    def test_loop_job_tries_another_snap_before_exhausting_shared_budget(self):
        graph = self.make_street(nodes=20).dataset(routing=True)[-1]
        start = point(39, 1)
        search = WalkingExploration(graph, 1500, 42, loop=True, cancelled=Event())
        search.max_expansions = 100
        result = ([start, point(60, 40), start], 1500, 20)

        def proposals(snap, _phase, _variants, _blocked):
            if snap == graph.snaps(start)[0]:
                search.expansions += search.max_expansions // 2
                yield None
                search.expansions += search.max_expansions // 2
                yield None
            else:
                yield result

        with patch.object(search, "proposals", side_effect=proposals):
            self.assertEqual(search.route(start), result)

    def test_async_loop_job_keeps_its_time_budget_after_the_previous_node_limit(self):
        graph = self.make_street(nodes=20).dataset(routing=True)[-1]
        with patch("ec2_pedestrian.monotonic", return_value=10.0) as clock:
            search = WalkingExploration(graph, 1500, 42, loop=True, cancelled=Event())
            search.expansions = 150_000
            self.assertTrue(search.budget_available())
            clock.return_value = search.deadline
            self.assertFalse(search.budget_available())

    def test_search_time_limit_stops_both_initial_and_fallback_search(self):
        pedestrian = self.make_street(nodes=160)
        now = iter((10.0, 10.0, 11.0, 12.0))
        # Both candidate passes have enough edges to reach the periodic clock check.
        # The first pass expires inside its short budget, the fallback inside the shared budget.
        graph = pedestrian.dataset(routing=True)[-1]
        with patch.object(graph, "native", None), patch("ec2_pedestrian.monotonic", side_effect=now) as clock:
            self.assert_route_error(pedestrian, point(1, 0), point(3179, 0), 422, "route_search_limit")
        self.assertEqual(clock.call_count, 4)

    def test_serving_readiness_accepts_the_native_graph_wrapper(self):
        self.make_street()
        with sqlite3.connect(self.root / "places.sqlite3") as db:
            db.execute("create table if not exists places (id integer)")
            db.execute("insert into places (id) values (1)")
        check_routing(self.root)

    def test_native_path_preserves_python_result_and_obeys_expired_budget(self):
        graph = self.make_street(nodes=160).dataset(routing=True)[-1]
        if graph.native is None:
            self.skipTest("Rust solver is tested in the offline release")
        start, end = point(1, 0), point(3179, 0)
        native = graph.route(start, end)
        with patch.object(graph, "native", None):
            python = graph.route(start, end)
        self.assertEqual(native.line, python.line)
        self.assertAlmostEqual(native.length, python.length)
        with self.assertRaisesRegex(PedestrianError, "^route_search_limit$"):
            graph.search(graph.snaps(start)[:1], graph.snaps(end)[:1], end, 0, max_expansions=10_000)

    def test_malformed_route_queries_are_rejected_before_loading_graph(self):
        pedestrian = self.make_street()
        valid = {"from_lat": "35.68", "from_lon": "139.76", "to_lat": "35.68", "to_lon": "139.7601"}
        baseline = urlencode(valid)
        invalid = [
            (baseline + "&from_lat=35", "invalid_query"),
            (baseline + "&via=35", "invalid_query"),
            (urlencode({key: value for key, value in valid.items() if key != "from_lat"}), "invalid_query"),
            ("from_lon&from_lat=35.68&to_lat=35.68&to_lon=139.76", "invalid_query"),
            (baseline.replace("from_lon=139.76", "from_lon=%C0%AF"), "invalid_query"),
            (baseline.replace("from_lon=139.76", "from_lon=%ZZ"), "invalid_coordinate"),
            (baseline.replace("from_lat=35.68", "from_lat=35.68%0A"), "invalid_coordinate"),
        ]
        invalid += [
            (urlencode({**valid, "from_lat": value}), "invalid_coordinate")
            for value in ("", " 35.68", "35.68 ", "91", "-91", "NaN", "Infinity", "3.568e1", "３５", "35.68000000001")
        ]
        invalid += [
            (urlencode({**valid, "to_lon": value}), "invalid_coordinate") for value in ("181", "-181")
        ]
        with patch.object(pedestrian, "dataset", side_effect=AssertionError("graph loaded for bad input")):
            for raw, code in invalid:
                with self.subTest(raw=raw), self.assertRaisesRegex(PedestrianError, f"^{code}$") as raised:
                    pedestrian.route(raw)
                self.assertEqual(raised.exception.status, 400)

    def test_walking_search_admits_two_runs_and_three_waiters(self):
        pedestrian = self.make_street()
        graph = pedestrian.dataset(routing=True)[-1]
        admission = pedestrian.route_worker
        admission.wait_s = 1  # Keep the fixture deterministic under a contended CI runner.
        admitted, do_finish, two_running = Event(), Event(), Event()
        counter = Lock()
        counts = Counter()
        request = query(point(1, 0), point(79, 0))
        real_route = graph.route
        real_admit = admission.outstanding.acquire

        def observe_admission(*, blocking):
            granted = real_admit(blocking=blocking)
            if granted:
                with counter:
                    counts["admitted"] += 1
                    if counts["admitted"] == 5:
                        admitted.set()
            return granted

        def held_route(start, end):
            with counter:
                counts["running"] += 1
                if counts["running"] == 2:
                    two_running.set()
            if not do_finish.wait(5):
                raise TimeoutError("test did not release graph search")
            return real_route(start, end)

        with patch.object(admission.outstanding, "acquire", side_effect=observe_admission), \
             patch.object(graph, "route", side_effect=held_route) as planner, ThreadPoolExecutor(5) as pool:
            waiting = [pool.submit(pedestrian.route, request) for _ in range(5)]
            try:
                self.assertTrue(two_running.wait(5))
                self.assertTrue(admitted.wait(5))
                with self.assertRaisesRegex(PedestrianError, "^walking_route_busy$") as raised:
                    pedestrian.route(request)
                self.assertEqual(raised.exception.status, 503)
                self.assertEqual(planner.call_count, 2)
            finally:
                do_finish.set()
            for result in waiting:
                self.assertEqual(result.result(timeout=5)["features"][0]["properties"]["distance_m"], 78.0)

    def test_failed_search_releases_walking_worker(self):
        pedestrian = self.make_street()
        graph = pedestrian.dataset(routing=True)[-1]
        start, end = point(5, 0), point(79, 0)
        with patch.object(graph, "route", side_effect=PedestrianError(422, "route_search_limit")):
            self.assert_route_error(pedestrian, start, end, 422, "route_search_limit")
        self.assertEqual(pedestrian.route(query(start, end))["features"][0]["properties"]["distance_m"], 74.0)


class OSMWalkingAccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The offline builder's pure tag policies do not use PyOsmium. Supply its base
        # class only, so the locked serve environment can run these tests without PBF tools.
        osmium = ModuleType("osmium")
        osmium.SimpleHandler = object
        builder = Path(__file__).resolve().parents[1] / "scripts" / "ec2_build_pedestrian.py"
        with patch.dict(sys.modules, {"osmium": osmium}):
            cls.access_policy = runpy.run_path(str(builder))

    def test_osm_ways_select_passable_directions(self):
        allows_walking = self.access_policy["allows_walking"]
        for tags, directions in (
            ({"highway": "footway"}, 3),
            ({"highway": "residential", "oneway": "yes"}, 3),
            ({"highway": "steps", "oneway:foot": "yes"}, 1),
            ({"highway": "steps", "oneway:foot": "-1"}, 2),
            ({"highway": "footway", "foot:forward": "no", "foot:backward": "no"}, 0),
            ({"highway": "footway", "foot": "no"}, 0),
            ({"highway": "footway", "access": "private", "foot": "designated"}, 3),
            ({"highway": "service", "access": "private"}, 0),
            ({"highway": "motorway", "foot": "yes"}, 0),
            ({"highway": "trunk"}, 0),
            ({"highway": "primary", "sidewalk": "no"}, 0),
            ({"highway": "secondary", "sidewalk": "separate"}, 0),
            ({"highway": "pedestrian", "area": "yes"}, 0),
            ({"highway": "path", "construction": "yes"}, 0),
            ({"highway": "footway", "indoor": "yes"}, 0),
        ):
            with self.subTest(tags=tags):
                self.assertEqual(allows_walking(tags), directions)

    def test_osm_node_barriers_distinguish_locked_and_public_access(self):
        blocks_walk = self.access_policy["blocks_walk"]
        for tags, blocked in (
            ({"barrier": "gate"}, False),
            ({"barrier": "bollard"}, False),
            ({"barrier": "gate", "locked": "yes"}, True),
            ({"barrier": "gate", "access": "private"}, True),
            ({"barrier": "gate", "access": "private", "foot": "yes"}, False),
            ({"barrier": "fence"}, True),
            ({"foot": "no"}, True),
        ):
            with self.subTest(tags=tags):
                self.assertIs(blocks_walk(tags), blocked)
