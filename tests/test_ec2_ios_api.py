from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote, urlencode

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

    def test_geojson_and_cached_assets_keep_the_common_authentication_boundary(self):
        with TemporaryDirectory() as temporary:
            with api.RegionalServer(('127.0.0.1', 0), Path(temporary), 4) as server:
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                leaf = quote('-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----')

                def request(path, authenticated=True):
                    with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=2)) as conn:
                        conn.request('GET', path, headers={api.LEAF_HEADER: leaf} if authenticated else {})
                        response = conn.getresponse()
                        return response.status, response.headers, response.read()

                try:
                    with patch.object(server.pedestrian, 'route', return_value={'type': 'FeatureCollection'}) as route:
                        self.assertEqual(request(api.ROUTE_PATH, False)[0], 403)
                        route.assert_not_called()
                        status, headers, body = request(api.ROUTE_PATH + '?from_lat=35.7')
                        route.assert_called_once()
                        query, environment = route.call_args.args
                        self.assertEqual(query, 'from_lat=35.7')
                        self.assertIsInstance(environment, api.RouteEnvironment)
                        self.assertEqual(environment.root, server.root)
                        self.assertEqual(status, 200)
                        self.assertEqual(headers['Content-Type'], 'application/geo+json')
                        self.assertEqual(json.loads(body)['type'], 'FeatureCollection')
                    with patch.object(server.map_data, 'handle', return_value=(
                        304, b'', 'model/gltf-binary', [('Cache-Control', 'private, max-age=60')]
                    )):
                        status, headers, body = request('/v1/plateau/mesh')
                        self.assertEqual(status, 304)
                        self.assertEqual(headers.get_all('Cache-Control'), ['private, max-age=60'])
                        self.assertEqual(body, b'')
                finally:
                    server.shutdown()
                    worker.join(2)
