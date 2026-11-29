from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from urllib.parse import quote, urlencode
from uuid import uuid4

from ec2_loop_jobs import MAX_PENDING_JOBS, PATH, RETENTION_SECONDS, LoopJobs
from ec2_pedestrian import ExploreRequest, PedestrianError
from ec2_region_api import RegionalServer
from ec2_request_identity import LEAF_HEADER


class LoopJobHTTPTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.started = Event()
        self.complete = Event()
        self.cancelled = Event()
        self.server = RegionalServer(('127.0.0.1', 0), Path(root.name), 2)
        self.server.loop_jobs.run = self.execute
        self.http = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        self.http.start()
        self.addCleanup(self.stop_server)
        self.id = str(uuid4())

    def stop_server(self):
        self.complete.set()
        self.server.shutdown()
        self.server.server_close()
        self.http.join(2)

    def execute(self, request, cancelled):
        self.started.set()
        deadline = monotonic() + 3
        while monotonic() < deadline:
            if cancelled.is_set():
                self.cancelled.set()
                raise PedestrianError(409, 'route_job_cancelled')
            if self.complete.wait(.01):
                if request.target == 1300:
                    raise PedestrianError(422, 'route_search_limit')
                if request.target == 1400:
                    raise PedestrianError(503, 'osm_data_unavailable')
                return {'type': 'FeatureCollection', 'mode': 'loop', 'features': []}
        raise RuntimeError('Test did not release worker')

    def request(self, method='GET', *, owner='AQID', path=None, body=None, **fields):
        if path is None:
            path = PATH
        if not fields:
            fields = {'id': self.id}
        path += '?' + urlencode(fields)
        headers = {} if owner is None else {
            LEAF_HEADER: quote(f'-----BEGIN CERTIFICATE-----\n{owner}\n-----END CERTIFICATE-----')
        }
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)) as connection:
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                payload = response.read()
                return response.status, json.loads(payload) if payload else None, response.headers

    def submit(self, *, owner='AQID', identity=None, target=1200):
        return self.request('POST', owner=owner, from_lon='139.7414', from_lat='35.6626', mode='loop',
                            distance_m=target, request_id=identity or self.id)

    def terminal(self):
        deadline = monotonic() + 2
        while monotonic() < deadline:
            result = self.request()
            if result[0] != 202:
                return result
            sleep(.01)
        self.fail('Job did not finish')

    def test_poll_and_idempotent_submission_are_certificate_scoped(self):
        status, body, headers = self.submit(identity=self.id.upper())
        self.assertEqual((status, body), (202, {'id': self.id, 'status': 'queued'}))
        self.assertEqual(headers['Location'], f'{PATH}?id={self.id}')
        self.assertEqual(headers['Retry-After'], '1')
        self.assertTrue(self.started.wait(2))
        self.assertEqual(self.request()[:2], (202, {'id': self.id, 'status': 'running'}))
        self.assertEqual(self.submit()[:2], (202, {'id': self.id, 'status': 'running'}))
        self.assertEqual(self.submit(identity=str(uuid4()))[:2], (429, {'error': 'route_job_already_active'}))
        self.assertEqual(self.submit(target=1500)[:2], (409, {'error': 'route_job_request_mismatch'}))
        self.assertEqual(self.request(owner='AwIB')[:2], (404, {'error': 'route_job_not_found'}))
        self.assertEqual(self.request(owner=None)[:2], (403, {'error': 'client_identity_required'}))
        self.assertEqual(self.request('DELETE', owner='AwIB')[0], 204)
        self.assertEqual(self.request()[0], 202)
        self.complete.set()
        status, body, headers = self.terminal()
        self.assertEqual((status, body['type'], body['mode']), (200, 'FeatureCollection', 'loop'))
        self.assertEqual(headers['Content-Type'], 'application/geo+json')
        self.assertEqual(self.submit()[:2], (status, body))

    def test_failure_is_terminal_even_on_service_unavailable(self):
        for target, status, code in ((1300, 422, 'route_search_limit'), (1400, 503, 'osm_data_unavailable')):
            self.id = str(uuid4())
            self.assertEqual(self.submit(target=target)[0], 202)
            self.complete.set()
            actual, body, headers = self.terminal()
            self.assertEqual((actual, body), (status, {'status': 'failed', 'error': code}))
            self.assertIsNone(headers.get('Retry-After'))

    def test_cancellation_wins_before_submission_and_interrupts_running(self):
        pending = str(uuid4())
        self.assertEqual(self.request('DELETE', id=pending)[0], 204)
        self.assertEqual(self.submit(identity=pending)[:2], (409, {'status': 'failed', 'error': 'route_job_cancelled'}))
        self.assertEqual(self.submit()[0], 202)
        self.assertTrue(self.started.wait(2))
        self.assertEqual(self.request('DELETE')[0], 204)
        self.assertTrue(self.cancelled.wait(2))
        self.assertEqual(self.request()[:2], (409, {'status': 'failed', 'error': 'route_job_cancelled'}))

    def test_validates_request_and_rejects_bodies(self):
        self.assertEqual(self.submit(identity='bad')[:2], (400, {'error': 'invalid_route_job_id'}))
        self.assertEqual(self.request('POST', body=b'x')[:2], (400, {'error': 'request_body_not_supported'}))
        self.assertEqual(self.request('POST')[:2], (400, {'error': 'invalid_route_job_query'}))
        self.assertEqual(self.request('DELETE', path='/v1/grid')[:2], (404, {'error': 'unknown_route'}))


class LoopJobQueueTests(unittest.TestCase):
    def test_queue_is_bounded_and_cancelled_items_expire(self):
        started, release = Event(), Event()
        clock = [0]

        def run(_request, _cancelled):
            started.set()
            release.wait(2)
            return {}

        jobs = LoopJobs(run, clock=lambda: clock[0])
        self.addCleanup(jobs.close)
        self.addCleanup(release.set)
        request = ExploreRequest((139.7414, 35.6626), 1200, 'loop', 42)
        charges = []
        jobs.submit(b'owner0', 'active', request, charges.append)
        self.assertTrue(started.wait(1))
        for i in range(MAX_PENDING_JOBS):
            jobs.submit(str(i).encode(), str(i), request, charges.append)
        with self.assertRaisesRegex(PedestrianError, 'route_job_queue_full'):
            jobs.submit(b'new', 'new', request, charges.append)
        jobs.cancel(b'0', '0')
        jobs.submit(b'new', 'new', request, charges.append)
        self.assertEqual(charges, [12] * (MAX_PENDING_JOBS + 2))
        self.assertEqual(jobs.poll(b'0', '0')[0], 409)
        clock[0] += RETENTION_SECONDS
        with self.assertRaisesRegex(PedestrianError, 'route_job_not_found'):
            jobs.poll(b'0', '0')
