"""Single-host, bounded queue for longer pedestrian loop searches."""

from collections import deque
from dataclasses import dataclass, field
import logging
import re
from threading import Condition, Event, Thread
from time import monotonic

from ec2_pedestrian import ExploreRequest, PedestrianError

PATH = '/v1/routes/walking/explore/jobs'
REQUEST_FIELDS = {'from_lat', 'from_lon', 'distance_m', 'request_id'}
PENDING = frozenset(('queued', 'running'))
RETENTION_SECONDS = 300
MAX_PENDING_JOBS = 4
MAX_RECORDS = 128
MAX_OWNER_RECORDS = 8
LOG = logging.getLogger('regional-api')


def job_id(value):
    if not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', value, re.I | re.A):
        raise PedestrianError(400, 'invalid_route_job_id')
    return value.lower()


@dataclass
class LoopJob:
    request: ExploreRequest | None
    state: str = 'queued'
    cancelled: Event = field(default_factory=Event)
    expiry: float | None = None
    result: dict | None = None
    error: PedestrianError | None = None

    def finish(self, state, expiry):
        self.state = state
        self.expiry = expiry

    def response(self, identity):
        if self.state in PENDING:
            return 202, {'id': identity, 'status': self.state}
        if self.state == 'cancelled':
            return 409, {'status': 'failed', 'error': 'route_job_cancelled'}
        if self.error is not None:
            return self.error.status, {'status': 'failed', 'error': self.error.code}
        return 200, self.result


class LoopJobs:
    def __init__(self, run, *, clock=monotonic):
        self.run = run
        self.clock = clock
        self.condition = Condition()
        self.pending = deque()
        self.records = {}
        self.running = None
        self.closed = False
        self.worker = None

    def prune(self):
        now = self.clock()
        for key, job in tuple(self.records.items()):
            if key != self.running and job.expiry is not None and job.expiry <= now:
                del self.records[key]

    def make_room(self, owner):
        owned = [(job.expiry, key) for key, job in self.records.items() if key[0] == owner]
        if len(owned) >= MAX_OWNER_RECORDS:
            oldest = min((expiry, key) for expiry, key in owned if key != self.running and expiry is not None)
            del self.records[oldest[1]]
        if len(self.records) < MAX_RECORDS:
            return
        terminal = [(job.expiry, key) for key, job in self.records.items()
                    if key != self.running and job.expiry is not None]
        if not terminal:
            raise PedestrianError(503, 'route_job_queue_full')
        del self.records[min(terminal)[1]]

    def submit(self, owner, identity, request, charge):
        key = (owner, identity)
        with self.condition:
            self.prune()
            if (job := self.records.get(key)) is not None:
                if job.request is not None and job.request != request:
                    raise PedestrianError(409, 'route_job_request_mismatch')
                charge(1)
                return job.response(identity)
            if self.closed or len(self.pending) >= MAX_PENDING_JOBS:
                raise PedestrianError(503, 'route_job_queue_full')
            if (any(queued[0] == owner for queued in self.pending)
                    or self.running is not None and self.running[0] == owner):
                raise PedestrianError(429, 'route_job_already_active')
            charge(12)
            self.make_room(owner)
            job = self.records[key] = LoopJob(request)
            self.pending.append(key)
            if self.worker is None:
                self.worker = Thread(target=self.work, daemon=True, name='loop-route-job')
                self.worker.start()
            self.condition.notify()
            return job.response(identity)

    def poll(self, owner, identity):
        with self.condition:
            self.prune()
            if (job := self.records.get((owner, identity))) is None:
                raise PedestrianError(404, 'route_job_not_found')
            return job.response(identity)

    def cancel(self, owner, identity):
        key = (owner, identity)
        with self.condition:
            self.prune()
            job = self.records.get(key)
            if job is None:
                # A cancellation can reach the server before a racing submission.
                self.make_room(owner)
                job = self.records[key] = LoopJob(None)
            elif job.state not in PENDING:
                return
            elif job.state == 'queued':
                self.pending.remove(key)
            job.cancelled.set()
            job.finish('cancelled', self.clock() + RETENTION_SECONDS)

    def work(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending)
                if self.closed:
                    return
                key = self.running = self.pending.popleft()
                job = self.records[key]
                job.state = 'running'
            error, result = None, None
            try:
                result = self.run(job.request, job.cancelled)
            except PedestrianError as exc:
                error = PedestrianError(exc.status, exc.code)
            except Exception:
                LOG.error('Loop route job failed')
                error = PedestrianError(503, 'route_job_failed')
            with self.condition:
                if not job.cancelled.is_set():
                    job.result, job.error = result, error
                    job.finish('failed' if error is not None else 'succeeded', self.clock() + RETENTION_SECONDS)
                self.running = None

    def close(self):
        with self.condition:
            self.closed = True
            if self.running is not None:
                self.records[self.running].cancelled.set()
            for key in self.pending:
                self.records[key].finish('cancelled', self.clock() + RETENTION_SECONDS)
            self.pending.clear()
            self.condition.notify_all()
        if self.worker is not None:
            self.worker.join()
