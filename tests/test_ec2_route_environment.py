import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from ec2_blocks import BLOCK
from ec2_format import INTERVAL, name_at, oldest_slot, time_of
from ec2_geo import raster_cell
from ec2_pedestrian import E7, PedestrianData, PedestrianError, snap_keys
from ec2_route_environment import RouteEnvironment, summarize
from ec2_snapshot_catalog import SLOT_ROLLOVER_GRACE_S


DAY = "20261128T030000Z"
NIGHT = "20261128T130000Z"
BASE_QUERY = "from_lon=139.758&from_lat=35.68&to_lon=139.76&to_lat=35.68"


class RouteEnvironmentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "metadata.json").write_text(json.dumps({
            "schema": 1, "bounds": [139, 35, 140, 36], "source": {"snapshot_date": "2026-11-27"},
        }))
        # Short southeast branch and longer northern branch share two connectors.
        coordinates = [
            (139.758, 35.68), (139.75815, 35.68), (139.759, 35.68), (139.75985, 35.68), (139.76, 35.68),
            (139.7584, 35.68025), (139.7596, 35.68025),
        ]
        self.install_graph(root, coordinates, [[0, 1, 3], [1, 2, 3], [2, 3, 3], [3, 4, 3],
                                               [1, 5, 1], [5, 6, 1], [6, 3, 1]])
        self.service = PedestrianData(root)
        self.environment = RouteEnvironment(root / "frames")
        self.shaded_row = raster_cell(139.759, 35.6801)[0]

    @staticmethod
    def install_graph(root, coordinates, edges):
        nodes = np.round(E7 * np.asarray(coordinates)).astype("i4")
        edges = np.array(edges)
        keys = snap_keys((nodes[edges[:, 0]].astype("i8") + nodes[edges[:, 1]]) // 2)
        neighbors = [[] for _ in nodes]
        for left, right, flags in edges:
            if flags & 1:
                neighbors[left].append(right)
            if flags & 2:
                neighbors[right].append(left)
        offsets = np.cumsum([0] + [len(group) for group in neighbors])
        for name, item in (("nodes", nodes), ("edges", edges),
                           ("adjacency", np.array([j for group in neighbors for j in group])),
                           ("offsets", offsets), ("snap_edges", np.argsort(keys)), ("snap_keys", np.sort(keys))):
            np.save(root / f"{name}.npy", item, allow_pickle=False)

    def raster(self, *, sunny, shaded, wind_sunny=0, wind_shaded=0):
        def read(_, groups, count):
            self.assertLessEqual(len(groups), 24)
            values = [None] * count
            for (row, _, block_row, _), points in groups.items():
                for i, local_row, _ in points:
                    shade = row + block_row * BLOCK + local_row < self.shaded_row
                    values[i] = {"solar": shaded if shade else sunny,
                                 "wind": wind_shaded if shade else wind_sunny, "uv": 12 if shade else 88}
            return values
        return read

    def run_profile(self, profile, slot, read, *, query=BASE_QUERY):
        with patch("ec2_route_environment.completed_slots", return_value=[slot]), \
             patch("ec2_route_environment.read_points", side_effect=read) as sample:
            route = self.service.route(f"{query}&profile={profile}&slot={slot}", self.environment)
        sample.assert_called_once()
        self.assertEqual(route["profile"], profile)
        feature = route["features"][0]
        return feature["geometry"]["coordinates"], feature["properties"]

    def test_shade_chooses_a_real_longer_branch_and_reduces_daylight_exposure(self):
        default = self.service.route(BASE_QUERY)["features"][0]
        line, result = self.run_profile("shade", DAY, self.raster(sunny=750, shaded=0))
        self.assertGreater(result["distance_m"], default["properties"]["distance_m"])
        self.assertEqual(line[0], default["geometry"]["coordinates"][0])
        self.assertEqual(line[-1], default["geometry"]["coordinates"][-1])
        self.assertTrue(any(lat > 35.6802 for _, lat in line))
        report = result["environment"]
        self.assertTrue(report["selected_alternative"])
        self.assertEqual(report["selection_state"], "compared")
        self.assertEqual(report["objectives_compared"], ["solar"])
        self.assertGreater(report["sun_elevation_deg"], 30)
        self.assertLess(report["metrics"]["mean_direct_solar_w_m2"],
                        report["shortest_metrics"]["mean_direct_solar_w_m2"])
        self.assertGreater(report["metrics"]["low_direct_sun_fraction"], .5)

    def test_night_keeps_shortest_without_claiming_shade(self):
        line, result = self.run_profile("shade", NIGHT, self.raster(sunny=0, shaded=0))
        self.assertTrue(all(lat == 35.68 for _, lat in line))
        report = result["environment"]
        self.assertFalse(report["daylight"])
        self.assertLess(report["sun_elevation_deg"], 0)
        self.assertEqual(report["selection_state"], "no_daylight")
        self.assertEqual(report["objectives_compared"], [])
        self.assertIsNone(report["metrics"]["low_direct_sun_fraction"])
        self.assertIsNone(report["metrics"]["mean_relative_uv_percent"])

    def test_wind_at_night_selects_by_magnitude_preserving_signed_metrics(self):
        line, result = self.run_profile("shade_wind", NIGHT,
                                        self.raster(sunny=0, shaded=0, wind_sunny=-750, wind_shaded=-8))
        self.assertTrue(any(lat > 35.6802 for _, lat in line))
        report = result["environment"]
        self.assertEqual(report["objectives_compared"], ["wind"])
        self.assertLess(report["metrics"]["mean_vertical_wind_mm_s"], 0)
        self.assertLess(report["metrics"]["mean_absolute_vertical_wind_mm_s"],
                        report["shortest_metrics"]["mean_absolute_vertical_wind_mm_s"])

    def test_missing_solar_does_not_turn_a_route_into_shade(self):
        line, result = self.run_profile("shade", DAY, self.raster(sunny=750, shaded=None))
        self.assertTrue(all(lat == 35.68 for _, lat in line))
        report = result["environment"]
        self.assertEqual(report["selection_state"], "insufficient_data")
        self.assertFalse(report["selected_alternative"])
        metrics, coverage, penalty = summarize([{"solar": 300, "wind": -5, "uv": None}] * 4 +
                                              [{"solar": None, "wind": None, "uv": None}], True)
        self.assertEqual(metrics["mean_direct_solar_w_m2"], 300)
        self.assertEqual(metrics["coverage_fraction"]["solar"], .8)
        self.assertIn("solar", coverage)
        self.assertAlmostEqual(penalty["solar"], .44)

    def test_shade_does_not_trade_lower_observed_sun_for_better_coverage(self):
        baseline = self.service.route(BASE_QUERY)["features"][0]
        gap_row, gap_col = raster_cell(139.759, 35.68)

        def read(path, groups, count):
            values = self.raster(sunny=40, shaded=45)(path, groups, count)
            for (row, col, block_row, block_col), points in groups.items():
                for i, local_row, local_col in points:
                    cell_row = row + block_row * BLOCK + local_row
                    cell_col = col + block_col * BLOCK + local_col
                    if cell_row == gap_row and abs(cell_col - gap_col) <= 10:
                        values[i]["solar"] = None
            return values

        line, props = self.run_profile("shade", DAY, read)
        report = props["environment"]
        self.assertEqual(line, baseline["geometry"]["coordinates"])
        self.assertEqual(report["selection_state"], "compared")
        self.assertEqual(report["candidate_count_evaluated"], 2)
        self.assertFalse(report["selected_alternative"])
        self.assertGreaterEqual(report["shortest_metrics"]["coverage_fraction"]["solar"], .8)
        self.assertLess(report["shortest_metrics"]["coverage_fraction"]["solar"], 1)

        _, mixed_props = self.run_profile("shade_wind", DAY, read)
        mixed = mixed_props["environment"]
        self.assertTrue(mixed["selected_alternative"])
        self.assertGreater(mixed["metrics"]["mean_direct_solar_w_m2"],
                           mixed["shortest_metrics"]["mean_direct_solar_w_m2"])

    def test_directed_alternative_cannot_be_taken_backwards(self):
        reverse = "from_lon=139.76&from_lat=35.68&to_lon=139.758&to_lat=35.68"
        line, result = self.run_profile("shade", DAY, self.raster(sunny=750, shaded=0), query=reverse)
        self.assertTrue(all(lat == 35.68 for _, lat in line))
        self.assertEqual(result["environment"]["selection_state"], "no_comparable_alternative")

    def test_invalid_profile_and_slot_and_unavailable_completed_frame(self):
        for parameters, status, code in (
                ("&profile=shaded", 400, "invalid_walking_profile"),
                (f"&slot={DAY}", 400, "invalid_walking_profile"),
                ("&profile=shade&slot=20261128T030001Z", 400, "invalid_snapshot"),
                (f"&profile=shade&slot={NIGHT}", 404, "snapshot_unavailable")):
            with patch("ec2_route_environment.completed_slots", return_value=[DAY]), \
                 patch("ec2_route_environment.read_points") as sample, self.assertRaises(PedestrianError) as error:
                self.service.route(BASE_QUERY + parameters, self.environment)
            self.assertEqual((error.exception.status, error.exception.code), (status, code))
            sample.assert_not_called()

    def test_explicit_environment_slot_shares_bounded_rollover_grace(self):
        end = time_of(DAY)
        preceding = name_at(oldest_slot(end) - INTERVAL)
        activation = end + 10
        for slot in (DAY, preceding):
            path = self.environment.root / slot / "index.json"
            path.parent.mkdir(parents=True)
            path.write_text("{}")
            os.utime(path, (activation, activation))

        with patch("ec2_route_environment.completed_slots", return_value=[DAY]), patch(
            "ec2_snapshot_catalog.time.time"
        ) as clock:
            clock.return_value = activation + SLOT_ROLLOVER_GRACE_S - 1
            self.assertEqual(self.environment.slot(None), DAY)
            self.assertEqual(self.environment.slot(preceding), preceding)
            clock.return_value = activation + SLOT_ROLLOVER_GRACE_S
            with self.assertRaises(PedestrianError) as error:
                self.environment.slot(preceding)
            self.assertEqual((error.exception.status, error.exception.code), (404, "snapshot_unavailable"))

    def test_same_projected_endpoints_cannot_switch_to_another_deck(self):
        # Physically disconnected graph decks can share both projected endpoints.
        self.install_graph(self.service.root, [
            (139.758, 35.68), (139.759, 35.68), (139.76, 35.68),
            (139.758, 35.68), (139.759, 35.6804), (139.76, 35.68),
        ], [[0, 1, 3], [1, 2, 3], [3, 4, 3], [4, 5, 3]])
        line, props = self.run_profile("shade", DAY, self.raster(sunny=750, shaded=0))
        self.assertTrue(all(lat == 35.68 for _, lat in line))
        self.assertEqual(props["environment"]["candidate_count_evaluated"], 1)
        self.assertFalse(props["environment"]["selected_alternative"])

    def test_environment_admission_does_not_consume_distance_route_slot(self):
        self.assertTrue(self.service.environment_worker.acquire(blocking=False))
        try:
            self.assertEqual(self.service.route(BASE_QUERY)["profile"], "walking")
            with self.assertRaisesRegex(PedestrianError, "^walking_route_busy$") as failure:
                self.service.route(BASE_QUERY + "&profile=shade", self.environment)
            self.assertEqual(failure.exception.status, 503)
        finally:
            self.service.environment_worker.release()
