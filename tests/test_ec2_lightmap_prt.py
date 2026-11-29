import importlib.util
from datetime import datetime, timezone
import unittest

import numpy as np


@unittest.skipUnless(importlib.util.find_spec("scipy"), "PRT dependencies are installed on the bake worker")
class TransferTest(unittest.TestCase):
    def test_monthly_anchor_and_daylight_interpolation(self):
        from ec2_lightmap_prt import anchor_day, anchor_weights

        date = datetime(2026, 11, 28, 3, tzinfo=timezone.utc)
        self.assertEqual(anchor_day(date).isoformat(), "2026-11-15")
        self.assertEqual(anchor_weights(date), (2, 3, 0.5))
        self.assertEqual(anchor_weights(date.replace(hour=5)), (3, 4, 0.5))
        with self.assertRaisesRegex(ValueError, "11:00"):
            anchor_weights(date.replace(hour=7))

    def test_sky_and_sun_mix_independently(self):
        from ec2_lightmap_prt import mix

        coeff = np.zeros((2, 5, 3), dtype="f4")
        coeff[:, 0] = 1
        coeff[:, 2] = 2
        coeff[:, 3] = 4
        value = mix(coeff, 1, np.array([0, 1], "f4"), (2, 3, 0.5))
        np.testing.assert_allclose(value[1] - value[0], [3, 3, 3])
        self.assertTrue(np.all(value[0] > 0))

    def test_prefilter_does_not_change_constant_transfer(self):
        from ec2_lightmap_prt import denoise_ground, denoise_building, pack_coefficients, SCALE

        constant = np.full((64, 5, 3), .35, "f4")
        np.testing.assert_allclose(denoise_ground(constant, 8), constant, atol=1e-6)
        coord = np.stack(np.mgrid[:8, :8], axis=-1).reshape(-1, 2)
        points = np.column_stack((coord, np.zeros(len(coord))))
        normals = np.tile([0, 0, 1], (len(coord), 1))
        packs = pack_coefficients(denoise_building(constant, points, normals, np.zeros(len(coord)), 1))
        np.testing.assert_allclose(packs.astype("f4") / SCALE, constant, atol=1 / SCALE)
        with self.assertRaisesRegex(ValueError, "finite"):
            pack_coefficients(np.full((1, 5, 3), np.inf, dtype="f4"))
