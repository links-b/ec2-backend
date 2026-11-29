from http.client import HTTPConnection
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

import numpy as np
import zstandard as zstd

import ec2_region_api as api
from ec2_format import INTERVAL, current_slot, name_at, oldest_slot
from ec2_snapshot_catalog import SLOT_ROLLOVER_GRACE_S


class RegionApiTests(unittest.TestCase):
    WORKERS = 4

    def setUp(self):
        self.scratch = TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.slot = name_at(current_slot())
        root = Path(self.scratch.name)
        (root / self.slot).mkdir()
        (root / self.slot / 'index.json').write_text('{}')
        self.server = api.RegionalServer(('127.0.0.1', 0), root, workers=self.WORKERS)
        worker = Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.header = {api.CLIENT_IP_HEADER: '192.0.2.10'}

    def get(self, path, headers=None):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        try:
            connection.request('GET', path, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def region(self, params='row=9999&col=9999&height=2&width=2'):
        return f'/v1/region?slot={self.slot}&layer=wind&{params}'

    def test_cooling_spots_are_authenticated_and_cacheable(self):
        path = '/v1/cooling-spots?area=azabudai'
        self.assertEqual(self.get(path)[0], 403)
        status, headers, body = self.get(path, self.header)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'application/geo+json')
        self.assertEqual(headers['Cache-Control'], 'private, max-age=300')
        catalog = json.loads(body)
        self.assertEqual((catalog['type'], catalog['area']), ('FeatureCollection', 'azabudai'))
        self.assertTrue(catalog['sources'])
        features = {feature['id']: feature for feature in catalog['features']}
        self.assertEqual(len(features), len(catalog['features']))
        self.assertEqual(set(features), {'mori-jp-tower', 'garden-plaza', 'iikura-ikiiki-plaza',
                                         'azabu-regional-office', 'azabu-civic-center'})
        self.assertEqual(features['mori-jp-tower']['properties']['categories'], ['cooling_shelter'])
        self.assertEqual(features['azabu-regional-office']['properties']['categories'],
                         ['cooling_shelter', 'tokyo_cool_share'])
        self.assertEqual(features['azabu-regional-office']['geometry'], features['azabu-civic-center']['geometry'])
        self.assertNotEqual(features['azabu-regional-office']['properties']['indoor_location'],
                            features['azabu-civic-center']['properties']['indoor_location'])
        for feature in features.values():
            self.assertEqual(feature['geometry']['type'], 'Point')
            lon, lat = feature['geometry']['coordinates']
            self.assertTrue(139.73 < lon < 139.75 and 35.65 < lat < 35.67)
            self.assertEqual(feature['properties']['position_type'], 'building')

        status, cached_headers, body = self.get(path, {**self.header, 'If-None-Match': headers['ETag']})
        self.assertEqual((status, cached_headers['ETag'], body), (304, headers['ETag'], b''))

    def test_cooling_spots_reject_missing_area_and_extra_parameters(self):
        for query, error in (
            ('', 'invalid_cooling_spots_area'),
            ('?area=', 'invalid_cooling_spots_area'),
            ('?area=tokyo', 'invalid_cooling_spots_area'),
            ('?area=azabudai&area=azabudai', 'invalid_cooling_spots_query'),
            ('?area=azabudai&lat=35.66', 'invalid_cooling_spots_query'),
        ):
            with self.subTest(query=query):
                status, _, body = self.get(f'/v1/cooling-spots{query}', self.header)
                self.assertEqual((status, json.loads(body)), (400, {'error': error}))

    def test_walk_explore_is_an_authenticated_uncached_geojson_route(self):
        query = 'from_lat=35.66&from_lon=139.74&distance_m=600&mode=loop&seed=42'
        path = f'{api.EXPLORE_PATH}?{query}'
        plan = {'type': 'FeatureCollection', 'profile': 'walking', 'mode': 'loop', 'seed': 42, 'features': []}
        with patch.object(self.server.pedestrian, 'explore', return_value=plan) as explore, patch.object(
            self.server.limits, 'take', wraps=self.server.limits.take
        ) as take:
            self.assertEqual(self.get(path)[0], 403)
            explore.assert_not_called()
            status, headers, body = self.get(path, self.header)
        explore.assert_called_once_with(query)
        take.assert_called_once()
        self.assertEqual(take.call_args.args[1], 12)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'application/geo+json')
        self.assertEqual(headers['Cache-Control'], 'private, no-store')
        self.assertEqual(json.loads(body), plan)

    def test_walk_explore_uses_standard_error_response(self):
        query = 'from_lat=35.66&from_lon=139.74&distance_m=999999'
        status, _, body = self.get(f'{api.EXPLORE_PATH}?{query}', self.header)
        self.assertEqual((status, json.loads(body)), (400, {'error': 'invalid_explore_distance'}))

        gate = self.server.pedestrian.explore_worker
        self.assertTrue(gate.acquire())
        try:
            path = f'{api.EXPLORE_PATH}?from_lat=35.66&from_lon=139.74&distance_m=600'
            status, headers, body = self.get(path, self.header)
        finally:
            gate.release()
        self.assertEqual((status, json.loads(body)), (503, {'error': 'walking_route_busy'}))
        self.assertEqual(headers['Retry-After'], '1')

    def test_empty_vector_tile_has_no_content_length(self):
        empty = 204, b'', 'application/vnd.mapbox-vector-tile', [('Cache-Control', 'private, max-age=300')]
        with patch.object(self.server.map_data, 'handle', return_value=empty):
            status, headers, body = self.get('/v1/osm/tile?z=14&x=14552&y=6451', self.header)
        self.assertEqual((status, body), (204, b''))
        self.assertNotIn('Content-Length', headers)

    def test_readiness_reports_data_failure_without_affecting_liveness(self):
        with patch.object(self.server.readiness, 'unavailable', side_effect=[('lighting',), ()]):
            status, _, body = self.get('/ready')
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body), {'unavailable': ['lighting']})
            self.assertEqual(self.get('/health')[0], 200)
            self.assertEqual(self.get('/ready')[0], 200)
            self.assertEqual(self.get('/v1/ready', self.header)[0], 404)

    def test_configures_accept_backlog_and_admission_timeout(self):
        with api.RegionalServer(('127.0.0.1', 0), self.server.root, 2, admission_timeout=0.080, backlog=64) as server:
            self.assertEqual(server.request_queue_size, 64)
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with patch.object(server.worker_slots, 'acquire', wraps=server.worker_slots.acquire) as acquire:
                    connection = HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                    try:
                        connection.request('GET', '/health')
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        response.read()
                        acquire.assert_called_once_with(timeout=0.080)
                    finally:
                        connection.close()
            finally:
                server.shutdown()

    def test_configured_aggregate_budget_keeps_per_ip_limit(self):
        with patch.object(api.time, 'monotonic', return_value=10) as clock:
            limits = api.Limits(global_rate=90, global_burst=1800)
            for index in range(75):
                self.assertTrue(limits.take(bytes([index]), 24))
            self.assertFalse(limits.take(b'other', 1))
            clock.return_value = 11
            self.assertTrue(limits.take(b'other', 90))
            self.assertFalse(limits.take(b'new', 1))
            clock.return_value = 20
            self.assertTrue(limits.take(b'one', 120))
            self.assertFalse(limits.take(b'one', 1))
            self.assertTrue(limits.take(b'new', 1))

    def test_assets_and_walking_routes_have_independent_budgets(self):
        mesh = '/v1/plateau/mesh'
        texture = '/v1/lighting/texture'
        plan = {'type': 'FeatureCollection', 'features': []}

        def deliver(_path, _query, _headers, charge):
            charge(8)
            return 200, b'{}', 'application/json', []

        with patch.object(api.time, 'monotonic', return_value=10), patch.object(
            self.server, 'limits', api.Limits()
        ), patch.object(
            self.server, 'asset_limits', api.Limits(4, 128, client_rate=32, client_burst=128)
        ), patch.object(
            self.server.map_data, 'handle', side_effect=deliver
        ), patch.object(
            self.server.lightmaps, 'handle', side_effect=deliver
        ), patch.object(
            self.server.pedestrian, 'route', return_value=plan
        ), patch.object(
            self.server.pedestrian, 'search', return_value=plan
        ):
            self.assertEqual(self.get(texture)[0], 403)
            for _ in range(8):
                self.assertEqual(self.get(mesh, self.header)[0], 200)
                self.assertEqual(self.get(texture, self.header)[0], 200)
            status, headers, body = self.get(texture, self.header)
            self.assertEqual((status, json.loads(body)), (429, {'error': 'asset_budget_exhausted'}))
            self.assertEqual(headers['Retry-After'], '2')
            for _ in range(10):
                self.assertEqual(self.get(api.ROUTE_PATH, self.header)[0], 200)
            status, headers, body = self.get(api.SEARCH_PATH, self.header)
            self.assertEqual((status, json.loads(body)), (429, {'error': 'request_budget_exhausted'}))
            self.assertEqual(headers['Retry-After'], '1')

    def test_exhausted_route_budget_still_allows_assets(self):
        lighting_root = self.server.root / 'lighting'
        lighting_root.mkdir()
        with patch.object(api.time, 'monotonic', return_value=10), patch.object(
            self.server, 'limits', api.Limits(global_burst=1)
        ), patch.object(
            self.server, 'asset_limits', api.Limits(client_rate=32, client_burst=128)
        ), patch.object(
            self.server.lightmaps, 'root', lighting_root
        ):
            self.assertEqual(self.get('/v1/grid', self.header)[0], 200)
            self.assertEqual(self.get('/v1/grid', self.header)[0], 429)
            self.assertEqual(self.get('/v1/lighting/slots', self.header)[0], 200)

    def test_asset_workers_leave_capacity_for_walking_routes(self):
        started = [Event() for _ in range(2)]
        finish = Event()
        path = '/v1/lighting/texture'
        results = []

        def deliver(_path, query, _headers, _charge):
            started[int(query)].set()
            finish.wait(timeout=2)
            return 200, b'{}', 'application/json', []

        def get_asset(index):
            results.append(self.get(f'{path}?{index}', self.header)[0])

        with patch.object(self.server.lightmaps, 'handle', side_effect=deliver), patch.object(
            self.server.pedestrian, 'route', return_value={}
        ):
            workers = [Thread(target=get_asset, args=(index,)) for index in range(2)]
            for worker in workers:
                worker.start()
            try:
                self.assertTrue(all(event.wait(timeout=2) for event in started))
                self.assertEqual(self.get(path)[0], 403)
                status, headers, body = self.get(path, self.header)
                self.assertEqual((status, json.loads(body)), (503, {'error': 'asset_delivery_busy'}))
                self.assertEqual(headers['Retry-After'], '1')
                self.assertEqual(self.get(api.ROUTE_PATH, self.header)[0], 200)
            finally:
                finish.set()
                for worker in workers:
                    worker.join(timeout=2)
            self.assertEqual(results, [200, 200])

    def test_previous_48_slots_are_visible_while_next_slot_is_incomplete(self):
        now = current_slot()
        root = self.server.root
        (root / self.slot / "index.json").unlink()
        for stamp in range(oldest_slot(now - INTERVAL), now, INTERVAL):
            slot = root / name_at(stamp)
            slot.mkdir(exist_ok=True)
            (slot / "index.json").write_text("{}")
        earlier = root / name_at(oldest_slot(now - INTERVAL) - INTERVAL)
        earlier.mkdir()
        (earlier / "index.json").write_text("{}")
        activated = now + 10
        with patch("ec2_format.current_slot", return_value=now), patch.object(api.time, "time") as clock:
            clock.return_value = activated
            old = json.loads(self.get("/v1/snapshots", self.header)[2])["slots_utc"]
            self.assertEqual(len(old), 48)
            self.assertEqual(old[0], name_at(now - INTERVAL))
            region = f"/v1/region?slot={old[-1]}&layer=wind&row=0&col=0&height=1&width=1"
            samples = f"/v1/samples?slot={old[-1]}&points=139.767130,35.681240"
            newest = root / self.slot / "index.json"
            with patch.object(api, "read_window", return_value=np.ones((1, 1), dtype="<i2")), patch.object(
                api, "read_points", return_value=[{"uv": 1, "solar": 2, "wind": 3}]
            ):
                self.assertEqual(self.get(region, self.header)[0], 200)
                newest.write_text("{}")
                os.utime(newest, (activated, activated))

                listed = json.loads(self.get("/v1/snapshots", self.header)[2])["slots_utc"]
                self.assertEqual(len(listed), 48)
                self.assertEqual(listed[0], self.slot)
                self.assertNotIn(old[-1], listed)
                self.assertEqual(self.get(f"/v1/snapshot?slot={old[-1]}", self.header)[0], 404)

                clock.return_value = activated + SLOT_ROLLOVER_GRACE_S - 1
                self.assertEqual(self.get(region, self.header)[0], 200)
                self.assertEqual(self.get(samples, self.header)[0], 200)
                self.assertEqual(self.get(region.replace(old[-1], earlier.name), self.header)[0], 404)

                clock.return_value = activated + SLOT_ROLLOVER_GRACE_S
                self.assertEqual(self.get(region, self.header)[0], 404)
                self.assertEqual(self.get(samples, self.header)[0], 404)

                clock.return_value = activated - 1
                self.assertEqual(self.get(region, self.header)[0], 404)
                clock.return_value = activated + 1
                (root / old[-1] / "index.json").unlink()
                self.assertEqual(self.get(region, self.header)[0], 404)
                self.assertEqual(self.get(samples, self.header)[0], 404)

    def test_previous_complete_window_survives_two_missing_intervals_and_an_internal_gap(self):
        now = current_slot()
        root = self.server.root
        (root / self.slot / "index.json").unlink()
        previous = now - 2 * INTERVAL
        for stamp in range(oldest_slot(previous), previous + INTERVAL, INTERVAL):
            slot = root / name_at(stamp)
            slot.mkdir(exist_ok=True)
            (slot / "index.json").write_text("{}")
        with patch("ec2_format.current_slot", return_value=now):
            for _ in range(2):
                slots = json.loads(self.get("/v1/snapshots", self.header)[2])["slots_utc"]
                self.assertEqual(len(slots), 48)
                self.assertEqual(slots[0], name_at(previous))
                (root / name_at(now) / "index.json").write_text("{}")
            missing = root / name_at(now - INTERVAL)
            missing.mkdir()
            (missing / "index.json").write_text("{}")
            slots = json.loads(self.get("/v1/snapshots", self.header)[2])["slots_utc"]
            self.assertEqual(len(slots), 48)
            self.assertEqual(slots[0], name_at(now))

    def test_missing_or_malformed_identity(self):
        for headers in ({}, {api.CLIENT_IP_HEADER: 'invalid'}):
            self.assertEqual(self.get('/v1/snapshots', headers)[0], 403)

    def test_client_credit_scope_uses_the_alb_appended_address(self):
        from ec2_request_identity import forwarded_client

        self.assertEqual(forwarded_client(["203.0.113.5, 192.0.2.10"]),
                         forwarded_client(["192.0.2.10"]))
        self.assertNotEqual(forwarded_client(["203.0.113.5, 192.0.2.10"]),
                            forwarded_client(["203.0.113.5"]))
        with self.assertRaises(ValueError):
            forwarded_client(["203.0.113.5, invalid"])

    def test_duplicate_identity(self):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        try:
            connection.putrequest('GET', '/v1/snapshots')
            connection.putheader(api.CLIENT_IP_HEADER, self.header[api.CLIENT_IP_HEADER])
            connection.putheader(api.CLIENT_IP_HEADER, self.header[api.CLIENT_IP_HEADER])
            connection.endheaders()
            self.assertEqual(connection.getresponse().status, 403)
        finally:
            connection.close()

    def test_rejects_invalid_and_oversized_without_reading_storage(self):
        with patch.object(api, 'read_window') as read:
            for params in ('row=-1&col=1&height=1&width=1', 'row=1&col=1&height=1&width=1&row=2',
                           'row=299999&col=0&height=2&width=1'):
                self.assertEqual(self.get(self.region(params), self.header)[0], 400)
            self.assertEqual(self.get(self.region('row=1&col=1&height=1024&width=1024'), self.header)[0], 413)
            read.assert_not_called()

    def test_exact_signed_window_and_real_block_cost(self):
        cells = np.array([[-32768, 1234], [0, -1]], dtype='<i2')
        with patch.object(api, 'read_window', return_value=cells), patch.object(self.server.limits, 'take', return_value=True) as take:
            status, headers, payload = self.get(self.region(), self.header)
        self.assertEqual(status, 200)
        self.assertEqual(headers['X-Raster-Dtype'], '<i2')
        self.assertEqual(zstd.ZstdDecompressor().decompress(payload), cells.tobytes())
        self.assertEqual(take.call_args.args[1], 4)
        self.assertIn(self.slot, json.loads(self.get('/v1/snapshots', self.header)[2])['slots_utc'])

    def test_capacity_and_ip_budget(self):
        for _ in range(self.WORKERS):
            self.assertTrue(self.server.worker_slots.acquire(blocking=False))
        try:
            self.assertEqual(self.get('/health')[0], 503)
        finally:
            for _ in range(self.WORKERS):
                self.server.worker_slots.release()
        identity = b'test'
        for _ in range(5):
            self.assertTrue(self.server.limits.take(identity, 24))
        self.assertFalse(self.server.limits.take(identity, 24))
        self.assertTrue(self.server.limits.take(b'other', 24))


if __name__ == '__main__':
    unittest.main()
