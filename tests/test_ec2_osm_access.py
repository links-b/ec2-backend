import unittest

from ec2_osm_access import allows_walking, blocks_walk


class PublicWalkingAccessTests(unittest.TestCase):
    def test_dedicated_foot_access_overrides_road_wide_restrictions(self):
        self.assertEqual(allows_walking({"highway": "service", "access": "private", "foot": "yes"}), 3)
        self.assertEqual(allows_walking({"highway": "residential", "access": "destination"}), 0)
        self.assertEqual(allows_walking({"highway": "footway", "foot": "destination"}), 0)
        self.assertEqual(allows_walking({"highway": "motorway", "foot": "yes"}), 0)
        self.assertEqual(allows_walking({"highway": "trunk", "access": "yes"}), 0)

    def test_directional_tags_and_fixed_conveyor_direction(self):
        self.assertEqual(allows_walking({"highway": "residential", "oneway": "yes"}), 3)
        cases = (
            ({"oneway": "yes"}, 1),
            ({"oneway": "yes", "oneway:foot": "no"}, 3),
            ({"oneway:foot": "reversible"}, 0),
            ({"access:forward": "no"}, 2),
            ({"foot": "no", "foot:forward": "yes"}, 1),
            ({"access:backward": "no", "foot": "designated"}, 3),
            ({"conveying": "forward"}, 1),
            ({"oneway:foot": "yes", "conveying": "backward"}, 0),
            ({"conveying": "backward"}, 2),
            ({"conveying": "reversible"}, 0),
            ({"conveying": "yes", "oneway:foot": "-1"}, 2),
        )
        for tags, expected in cases:
            with self.subTest(tags=tags):
                self.assertEqual(allows_walking({"highway": "steps", **tags}), expected)

    def test_only_outdoor_edges_and_explicit_crossings(self):
        for tags in ({"highway": "corridor"}, {"highway": "steps", "indoor": "corridor"},
                     {"highway": "footway", "footway": "crossing", "crossing": "no"}):
            with self.subTest(tags=tags):
                self.assertEqual(allows_walking(tags), 0)
        self.assertEqual(allows_walking({"highway": "footway", "footway": "crossing", "crossing": "unmarked"}), 3)

    def test_separate_sidewalks_avoid_road_centerline_but_shared_sidewalks_still_work(self):
        self.assertEqual(allows_walking({"highway": "primary", "sidewalk:both": "separate"}), 0)
        self.assertEqual(allows_walking({"highway": "primary", "sidewalk:left": "separate", "sidewalk:right": "no"}), 0)
        self.assertEqual(allows_walking({"highway": "primary", "sidewalk:left": "separate", "sidewalk:right": "yes"}), 3)
        self.assertEqual(allows_walking({"highway": "primary", "sidewalk:both": "no"}), 0)
        self.assertEqual(allows_walking({"highway": "residential", "sidewalk:both": "no"}), 3)
        self.assertEqual(allows_walking({"highway": "residential", "sidewalk:both": "separate", "foot": "yes"}), 3)

    def test_no_profile_can_depend_on_conditional_access_opening_at_query_time(self):
        self.assertEqual(allows_walking({"highway": "footway", "foot:conditional": "no @ (Sa-Su; PH)"}), 0)
        self.assertEqual(allows_walking({"highway": "footway", "foot:forward:conditional": "no @ (wet)"}), 2)
        self.assertEqual(allows_walking({"highway": "footway", "foot": "no", "foot:conditional": "yes @ (Sa-Su)"}), 0)
        self.assertEqual(allows_walking({"highway": "steps", "oneway:foot:conditional": "-1 @ (Mo-Fr)"}), 2)
        self.assertEqual(allows_walking({"highway": "footway", "motor_vehicle:conditional": "no @ (Mo-Fr)"}), 3)

    def test_locked_and_restricted_nodes_with_or_without_barrier(self):
        self.assertTrue(blocks_walk({"entrance": "service", "access": "private"}))
        self.assertFalse(blocks_walk({"entrance": "yes", "access": "private", "foot": "permissive"}))
        self.assertTrue(blocks_walk({"barrier": "gate", "locked": "yes", "foot": "yes"}))
        self.assertTrue(blocks_walk({"barrier": "gate", "locked:conditional": "yes @ (sunset-sunrise)"}))
        self.assertTrue(blocks_walk({"foot": "no"}))
        self.assertTrue(blocks_walk({"access:conditional": "no @ (Mo-Fr)"}))
        self.assertFalse(blocks_walk({"barrier": "bollard", "motor_vehicle": "no"}))
