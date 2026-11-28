from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import ec2_region_api as api
from ec2_blocks import point_blocks
from ec2_format import current_slot, name_at
from ec2_geo import cell_center, project, raster_cell, unproject


class IOSApiTests(unittest.TestCase):
    def test_cells_round_trip_at_bounds_and_tokyo_station(self):
        self.assertEqual(project(139.76713, 35.68124), (0, 0))
        self.assertEqual(unproject(0, 0), (139.76713, 35.68124))
        for row, col in [(0, 0), (299999, 299999), (170000, 180000)]:
            self.assertEqual(raster_cell(*cell_center(row, col)), (row, col))

    def test_centered_window_uses_same_cells_as_explicit_window(self):
        end = current_slot()
        arguments = dict(slot=name_at(end), layer='wind', height=5, width=8)
        lon, lat = cell_center(9999, 10000)
        geographic = api.Region.parse(urlencode(dict(arguments, lon=lon, lat=lat)), end)
        explicit = api.Region.parse(urlencode(dict(arguments, row=9997, col=9996)), end)
        self.assertEqual(geographic, explicit)
        with self.assertRaises(api.RequestError) as error:
            api.Region.parse(urlencode(dict(arguments, lon='nan', lat=lat)), end)
        self.assertEqual(error.exception.status, 400)

    def test_samples_bucket_charged_per_distinct_block_and_missing_is_null(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            slot = name_at(current_slot())
            (root / slot).mkdir()
            (root / slot / 'index.json').write_text('{}')
            handler = object.__new__(api.Handler)
            handler.server = SimpleNamespace(root=root)
            handler.charge = Mock()
            points = ';'.join(','.join(map(str, cell_center(row, col)))
                              for row, col in ((170002, 180003), (170004, 180005), (170004, 180005)))
            with patch.object(api, 'read_points', return_value=[{'uv': None, 'solar': 0, 'wind': -12}] * 3):
                status, payload, _, _ = handler.samples(urlencode({'points': points}), b'certificate')
            self.assertEqual(status, 200)
            body = json.loads(payload)
            self.assertEqual(body['slot_utc'], slot)
            self.assertEqual(len(body['samples']), 3)
            self.assertIsNone(body['samples'][0]['uv_percent'])
            self.assertEqual(body['samples'][0]['direct_solar_w_m2'], 0)
            self.assertEqual(body['samples'][0]['vertical_wind_mm_s'], -12)
            handler.charge.assert_called_once_with(b'certificate', 3)

    def test_point_groups_split_at_pack_and_block_edges(self):
        self.assertEqual(len(point_blocks([(9999, 9999), (10000, 10000), (10256, 10000)])), 3)

    def test_sun_elevation_distinguishes_day_and_night(self):
        location = (139.76713, 35.68124)
        cell = raster_cell(*location)
        values = {'uv': 0, 'solar': 0, 'wind': 0}
        noon_jst = datetime(2026, 11, 28, 3, tzinfo=timezone.utc)
        night_jst = datetime(2026, 11, 28, 15, tzinfo=timezone.utc)
        self.assertGreater(api.sample_data(location, cell, values, noon_jst)['sun_elevation_deg'], 0)
        self.assertLess(api.sample_data(location, cell, values, night_jst)['sun_elevation_deg'], 0)
