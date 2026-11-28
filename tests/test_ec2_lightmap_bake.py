import unittest

import numpy as np
import warp as wp

from ec2_lightmap_bake import _input_atlas, bake_lightmaps


class LightmapBakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        wp.init()

    def setUp(self):
        self.atlas = {
            "building_position": np.array([[[1, 2, 0], [0, 0, 0]]], dtype="f4"),
            "building_normal": np.array([[[-1, 0, 0], [0, 0, 0]]], dtype="f4"),
            "building_valid": np.array([[True, False]]),
            "building_material": np.array([[1, 0]], dtype="u1"),
            "ground_position": np.array([[[0, -.4, 0], [3, -.4, 0]]], dtype="f4"),
            "ground_normal": np.array([[[0, 1, 0], [0, 1, 0]]], dtype="f4"),
            "ground_valid": np.array([[True, True]]),
            "ground_material": np.zeros((1, 2), dtype="u1"),
        }
        vertices = np.array([[1, 0, -10], [1, 10, -10], [1, 10, 10], [1, 0, 10]], dtype="f4")
        self.geometry = (vertices, np.array([0, 1, 2, 0, 2, 3], dtype="i4"), np.array([1, 1], dtype="u1"))
        sun = (2**-.5, 2**-.5, 0)
        self.lighting = (sun, 1., 1., None, None, np.zeros((3, 2)))

    def test_direct_shadow_and_diffuse_paths_bake_into_both_textures(self):
        direct = bake_lightmaps(self.atlas, self.geometry, self.lighting, devices=["cpu"], samples=32, bounces=0)
        full = bake_lightmaps(self.atlas, self.geometry, self.lighting, devices=["cpu"], samples=32, bounces=20)
        self.assertEqual(full["building"].dtype, np.dtype("<f2"))
        self.assertTrue(np.all(direct["ground"][0, 1] > .1))
        np.testing.assert_array_equal(direct["ground"][0, 0], 0)
        self.assertTrue(np.all(full["ground"][0, 0] > 0))
        self.assertTrue(np.all(full["building"][0, 0] > 0))
        np.testing.assert_array_equal(full["building"][0, 1], 0)
        repeated = bake_lightmaps(self.atlas, self.geometry, self.lighting, devices=["cpu", "cpu"],
                                  samples=32, bounces=20)
        for surface in full:
            np.testing.assert_array_equal(repeated[surface], full[surface])

    def test_rejects_zero_normals_on_valid_texels(self):
        self.atlas["building_valid"][0, 1] = True
        with self.assertRaisesRegex(ValueError, "Invalid building lightmap texel atlas"):
            _input_atlas(self.atlas, "building")
