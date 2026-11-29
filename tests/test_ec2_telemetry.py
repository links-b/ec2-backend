from collections import Counter
from contextlib import closing
from datetime import date
from http.client import HTTPConnection
import json
from pathlib import Path
from queue import Queue
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from psycopg import Connection, Error, conninfo
from psycopg.errors import SerializationFailure

from ec2_region_api import RegionalServer
from ec2_telemetry import DsqlCounts, TelemetryCollector, observations

CERT = quote('-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----')
AUTH = 'X-Amzn-Mtls-Clientcert-Leaf'
DAY = date(2026, 11, 29)
HOST = 'a' * 26 + '.dsql-ab12.ap-northeast-1.on.aws'
REGIONAL_ADDRESS = 'vpce-0123456789abcdef0-90abc8de.dsql-ab12.ap-northeast-1.vpce.amazonaws.com'
LOCATION = {'event': 'location', 'consent': True, 'client': 'ios', 'cell': [84, 91]}
ROUTE = {'event': 'route_search', 'consent': True, 'client': 'ios', 'profile': 'shade',
         'origin': [84, 91], 'destination': [85, 92]}


class TestTelemetry(unittest.TestCase):
    def test_projects_only_independent_counter_keys(self):
        self.assertEqual(observations(json.dumps(ROUTE).encode(), DAY), (
            (DAY, 'route_origin', 84, 91, 'ios', 'shade'), (DAY, 'route_destination', 85, 92, 'ios', 'shade')))
        self.assertEqual(observations(json.dumps(LOCATION).encode(), DAY), (
            (DAY, 'location', 84, 91, 'ios', 'none'),))

    def test_rejects_nonconsent_precise_coordinates_extra_fields_and_duplicate_fields(self):
        cases = ({**LOCATION, 'consent': 1}, {**LOCATION, 'consent': False}, {**LOCATION, 'cell': [84.0, 91]},
                 {**LOCATION, 'cell': [84, 150]}, {**LOCATION, 'cell': [True, 91]}, {**LOCATION, 'lat': 35.4},
                 {**LOCATION, 'client': 'device-123'}, {**ROUTE, 'profile': 'text'},
                 {**LOCATION, 'device_id': 'unique'}, {'consent': True, 'client': 'ios'})
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                observations(json.dumps(case).encode(), DAY)
        with self.assertRaises(ValueError):
            observations(b'{"consent":false,"consent":true}', DAY)

    def test_writer_batches_and_runs_retention_even_without_traffic(self):
        written = Queue()
        sink = MagicMock()
        sink.prune.return_value = 0
        sink.write.side_effect = written.put
        collector = TelemetryCollector(sink)
        self.addCleanup(collector.close)
        self.assertTrue(collector.available.wait(2))
        keys = observations(json.dumps(LOCATION).encode(), DAY)
        self.assertTrue(collector.submit(keys))
        self.assertTrue(collector.submit(keys))
        self.assertEqual(written.get(timeout=2), Counter({keys[0]: 2}))
        self.assertFalse(collector.stopping.is_set())
        sink.prune.assert_called_once()

    def test_official_connector_produces_verified_libpq_options(self):
        sink = DsqlCounts(HOST)
        options = {}

        def check_connection(**parameters):
            for parameter in ('autocommit', 'prepare_threshold', 'context', 'row_factory', 'cursor_factory'):
                parameters.pop(parameter)
            options.update(conninfo.conninfo_to_dict(conninfo.make_conninfo(**parameters)))
            return MagicMock(closed=False)

        with patch('dsql_core.token_manager.TokenManager.get_token', return_value='ephemeral-test-token') as sign, \
                patch.object(Connection, 'connect', side_effect=check_connection), \
                patch('ec2_telemetry.socket.getaddrinfo') as lookup:
            self.assertIs(sink.connect(), sink.connect())
            lookup.assert_not_called()
            self.assertNotIn('hostaddr', options)
            lookup.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('172.31.12.10', 5432))]
            DsqlCounts(HOST, REGIONAL_ADDRESS).connect()
            lookup.assert_called_once_with(REGIONAL_ADDRESS, 5432, socket.AF_INET, socket.SOCK_STREAM)
            self.assertEqual(sign.call_args.args[0]['host'], HOST)
        self.assertEqual(options['host'], HOST)
        self.assertEqual(options['hostaddr'], '172.31.12.10')
        self.assertEqual(options['sslmode'], 'verify-full')
        self.assertEqual(options['user'], 'telemetry_writer')
        with self.assertRaises(ValueError):
            DsqlCounts('a' * 26 + '.dsql.ap-northeast-1.on.aws')

    def test_vpce_transport_rejects_other_hosts_and_nonprivate_resolution(self):
        for invalid in ('172.31.12.10', 'private.example', REGIONAL_ADDRESS.replace('dsql-ab12', 'dsql-other'),
                        REGIONAL_ADDRESS.replace('90abc8de', '90abc8de-ap-northeast-1c')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                DsqlCounts(HOST, invalid)
        sink = DsqlCounts(HOST, REGIONAL_ADDRESS)
        for invalid in ('8.8.8.8', '169.254.169.254', '127.0.0.1'):
            with self.subTest(invalid=invalid), patch('ec2_telemetry.socket.getaddrinfo') as lookup:
                lookup.return_value = [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', (addr, 5432)) for addr in ('10.0.8.15', invalid)
                ]
                with self.assertRaises(ValueError):
                    sink.private_address()

    def test_prune_counts_rows_and_retries_only_aborted_transactions(self):
        sink = DsqlCounts('a' * 26 + '.dsql-ab12.ap-northeast-1.on.aws')
        conn = MagicMock()
        update = conn.cursor.return_value.__enter__.return_value.executemany
        with patch.object(sink, 'connect', return_value=conn), patch('ec2_telemetry.sleep'):
            for affected in (0, 512):
                conn.execute.return_value.fetchone.return_value = (affected,)
                self.assertEqual(sink.prune(), affected)
            conn.execute.assert_called_with('SELECT count(*) FROM telemetry.prune()')
            key = (DAY, 'location', 2, 3, 'ios', 'none')
            class NativeConflict(Error):
                sqlstate = 'OC000'

            update.side_effect = (SerializationFailure(), NativeConflict(), None)
            sink.write(Counter({key: 1}))
            self.assertEqual(update.call_count, 3)
            update.reset_mock(side_effect=True)
            update.side_effect = Error()
            with self.assertRaises(Error):
                sink.write(Counter({key: 1}))
            self.assertEqual(update.call_count, 1)


class TestTelemetryHttp(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.inbox = Queue()
        self.sink = MagicMock()
        self.sink.submit.side_effect = lambda keys: self.inbox.put(keys) is None
        self.server = RegionalServer(('127.0.0.1', 0), Path(root.name), 4, telemetry=self.sink)
        self.addCleanup(self.server.server_close)
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def send(self, path='/v1/telemetry', body=None, headers=None, method='POST'):
        if body is None and method == 'POST':
            body = json.dumps(LOCATION).encode()
        if headers is None:
            headers = {AUTH: CERT, 'Content-Type': 'application/json; charset=utf-8'}
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)) as client:
            client.request(method, path, body, headers)
            with client.getresponse() as response:
                return response.status, response.headers, response.read()

    def test_accepts_opt_in_coarse_report_and_uses_separate_budget(self):
        for report, expected in (
            (LOCATION, (('location', 84, 91, 'ios', 'none'),)),
            (ROUTE, (('route_origin', 84, 91, 'ios', 'shade'), ('route_destination', 85, 92, 'ios', 'shade'))),
        ):
            status, headers, body = self.send(body=json.dumps(report).encode())
            self.assertEqual(status, 202)
            self.assertEqual(headers['Cache-Control'], 'private, no-store')
            self.assertEqual(json.loads(body), {'status': 'accepted'})
            self.assertEqual(tuple(key[1:] for key in self.inbox.get(timeout=1)), expected)
        self.assertEqual(self.send()[0], 429)
        self.assertEqual(self.send('/v1/grid', method='GET')[0], 200)
        self.assertFalse(self.inbox.qsize())

    def test_requires_certificate_and_exact_path(self):
        self.assertEqual(self.send(headers={'Content-Type': 'application/json'})[0], 403)
        self.assertEqual(self.send('/v1/telemetry?unexpected=1')[0], 404)
        self.assertEqual(self.send('/v1/other')[0], 404)
        self.assertEqual(self.send(method='GET')[0], 404)
        self.sink.submit.assert_not_called()

    def test_rejects_size_media_and_transfer_encoding(self):
        self.assertEqual(self.send(body=b'x' * 385)[0], 413)
        self.assertEqual(self.send(headers={AUTH: CERT, 'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.send(headers={AUTH: CERT, 'Content-Type': 'application/json',
                                           'Transfer-Encoding': 'chunked'})[0], 400)
        self.sink.submit.assert_not_called()

    def test_two_slow_bodies_leave_http_workers_for_functional_requests(self):
        admitted = Queue()
        take = self.server.telemetry_limits.take

        def take_and_signal(identity, cost):
            accepted = take(identity, cost)
            admitted.put(accepted)
            return accepted

        def open_stalled():
            client = socket.create_connection(('127.0.0.1', self.server.server_port), timeout=3)
            self.addCleanup(client.close)
            client.sendall(f'POST /v1/telemetry HTTP/1.1\r\nHost: localhost\r\n{AUTH}: {CERT}\r\n'
                           'Content-Type: application/json\r\nContent-Length: 50\r\n\r\n'.encode())
            self.assertTrue(admitted.get(timeout=2))
            return client

        with patch.object(self.server.telemetry_limits, 'take', side_effect=take_and_signal):
            with open_stalled(), open_stalled():
                self.assertEqual(self.send()[0], 503)
                self.assertEqual(self.send('/v1/grid', method='GET')[0], 200)
        self.sink.submit.assert_not_called()

    def test_body_timeout_and_errors_do_not_log_body_or_change_readiness(self):
        with self.assertLogs('regional-api', level='INFO') as logged:
            with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=3) as client:
                client.sendall(f'POST /v1/telemetry HTTP/1.1\r\nHost: localhost\r\n{AUTH}: {CERT}\r\n'
                               'Content-Type: application/json\r\nContent-Length: 50\r\n\r\n'
                               'sensitive-body'.encode())
                with client.makefile('rb') as response:
                    self.assertIn(b'408', response.readline())
            self.assertNotIn('sensitive-body', ''.join(logged.output))
        self.sink.submit.assert_not_called()
        self.server.telemetry = None
        self.assertEqual(self.send()[0], 503)
        self.assertEqual(self.send('/v1/grid', method='GET')[0], 200)
