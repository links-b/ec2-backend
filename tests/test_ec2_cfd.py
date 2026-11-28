from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from ec2_cfd import Grid, solve
from ec2_cfd_archive import CELL, CORE, PATCH_SIZE, PLATEAU_NODATA, WindOverlay


class WindSolverTests(unittest.TestCase):
    def test_uniform_inflow_has_no_vertical_motion(self):
        roofs = np.zeros((35, 35), dtype=np.float32)
        result = solve(roofs, 5, 0, layers=16, steps=8, viscosity=0)
        np.testing.assert_array_equal(result.vertical_mm_s, 0)
        self.assertEqual(result.final_divergence_rms, 0)

    def test_obstacle_induces_vertical_motion_in_both_directions(self):
        roofs = np.zeros((35, 35), dtype=np.float32)
        roofs[13:22, 14:21] = 36
        result = solve(roofs, 5, 0, layers=16, steps=8)
        values = result.vertical_mm_s
        np.testing.assert_array_equal(values[roofs > 0], PLATEAU_NODATA)
        self.assertLess(values[roofs == 0].min(), -100)
        self.assertGreater(values[roofs == 0].max(), 100)
        self.assertLess(result.final_divergence_rms, result.initial_divergence_rms * .001)

    def test_projection_preserves_ground_and_building_impermeability(self):
        roofs = np.zeros((12, 13), dtype=np.float32)
        roofs[5:8, 4:7] = 24
        domain = Grid(roofs, 8, 6)
        boundary = np.ones((3, *domain.fluid.shape), dtype=np.float32)
        faces = domain.faces(boundary * domain.fluid, boundary)
        domain.project(faces, 180, .0005)
        np.testing.assert_array_equal(faces[0][0], 0)
        np.testing.assert_array_equal(faces[0][1:3, 5:8, 4:7], 0)
        np.testing.assert_array_equal(faces[1][:3, 5, 4:7], 0)
        np.testing.assert_array_equal(faces[2][:3, 5:8, 4], 0)

    def test_pressure_warm_start_saves_iterations_with_same_tolerance(self):
        class ColdStartGrid(Grid):
            def pressure(self, divergence, iterations, relative_tolerance):
                self.previous_pressure = None
                return super().pressure(divergence, iterations, relative_tolerance)

        roofs = np.zeros((35, 35), dtype=np.float32)
        roofs[13:22, 14:21] = 36
        with patch("ec2_cfd.Grid", ColdStartGrid):
            cold = solve(roofs, 5, 1, layers=16, steps=8)
        warm = solve(roofs, 5, 1, layers=16, steps=8)
        np.testing.assert_allclose(warm.vertical_mm_s, cold.vertical_mm_s, atol=1, rtol=0)
        self.assertLess(warm.pressure_iterations, cold.pressure_iterations)
        self.assertLess(warm.final_divergence_rms, warm.initial_divergence_rms * .001)


class WindOverlayTests(unittest.TestCase):
    def test_adjacent_tiles_blend_and_keep_signed_nodata(self):
        wind = np.full((2, PATCH_SIZE, PATCH_SIZE), 100, dtype="<i2")
        wind[1] = -100
        wind[1, 60:62, 60:62] = PLATEAU_NODATA
        overlay = WindOverlay(np.array([[0, 0], [0, CORE]]), wind, np.zeros((2, 2)))
        height = 30
        output = np.full((height, 2300), 10, dtype="<i2")
        row, col = 60 * CELL, 1
        output[0, 300] = PLATEAU_NODATA
        overlay.apply_to(output, row, col)
        seam = output[1, CORE * CELL - col:(PATCH_SIZE - 1) * CELL - col]
        self.assertGreater(seam[0], 0)
        self.assertLess(seam[-1], 0)
        self.assertLessEqual(np.abs(np.diff(seam)).max(), 13)
        self.assertEqual(output[0, 300], PLATEAU_NODATA)
        self.assertEqual(output[0, (CORE + 60) * CELL - col], PLATEAU_NODATA)
        self.assertEqual(output[0, -1], 10)
        subwindow = np.full((height, 110), 10, dtype="<i2")
        overlay.apply_to(subwindow, row, 1012)
        np.testing.assert_array_equal(subwindow, output[:, 1012-col:1122-col])

    def test_overlay_archive_round_trip(self):
        origins = np.array([[0, 0]])
        wind = np.full((1, PATCH_SIZE, PATCH_SIZE), -23, dtype="<i2")
        diagnostics = np.array([[.04, .000004]])
        built = WindOverlay(origins, wind, diagnostics, failed=[(256, 128)], planned=3)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "wind.npz"
            built.save(path)
            loaded = WindOverlay.load(path)
        np.testing.assert_array_equal(loaded.origins, origins)
        np.testing.assert_array_equal(loaded.wind, wind)
        np.testing.assert_array_equal(loaded.diagnostics, diagnostics)
        np.testing.assert_array_equal(loaded.failed, [[256, 128]])
        self.assertEqual(loaded.planned, 3)
