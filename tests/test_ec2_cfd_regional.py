import unittest

import numpy as np

from ec2_cfd_regional import _project, project_regional


class RegionalWindTests(unittest.TestCase):
    def test_horizontal_wind_on_flat_ground_has_no_vertical_component(self):
        sample = np.zeros((16, 16, 5))
        sample[..., 1] = 5
        result = project_regional(sample)
        self.assertEqual(result.vertical_m_s.dtype, np.float32)
        np.testing.assert_array_equal(result.vertical_m_s, 0)
        self.assertEqual(result.final_divergence_rms, 0)

    def test_impermeable_slope_converts_terrain_normal_flow_to_vertical(self):
        sample = np.zeros((8, 10, 5))
        sample[..., 1] = 5
        sample[..., 4] = np.arange(10) * 200
        result = project_regional(sample, spacing_m=20_000)
        np.testing.assert_allclose(result.vertical_m_s, .05)

    def test_convergence_and_divergence_produce_opposite_signed_motion(self):
        sample = np.zeros((16, 16, 5))
        sample[..., 1] = np.linspace(4, -4, 16)
        rising = project_regional(sample)
        sample[..., 1] *= -1
        sinking = project_regional(sample)
        self.assertGreater(rising.vertical_m_s[8, 8], 0)
        np.testing.assert_allclose(rising.vertical_m_s, -sinking.vertical_m_s)
        self.assertLess(rising.final_divergence_rms, rising.initial_divergence_rms * 1e-5)

    def test_pressure_projection_keeps_terrain_normal_bottom_flux_zero(self):
        faces = (np.ones((5, 4, 4)), np.ones((4, 5, 4)), np.ones((4, 4, 5)))
        faces[0][0] = 0
        projected, before, after, _ = _project(faces, (25, 20_000, 20_000))
        np.testing.assert_array_equal(projected[0][0], 0)
        self.assertLess(after, before * 1e-5)
