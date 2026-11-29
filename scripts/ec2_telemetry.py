"""Coarsened, opt-in observation counts and the isolated DSQL writer."""
from collections import Counter
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address, IPv4Network
import json
import logging
import os
from queue import Empty, Full, Queue
import random
import re
import socket
from threading import Event, Thread
from time import monotonic, sleep

from ec2_format import WORLD

PATH = '/v1/telemetry'
BODY_LIMIT = 384
CELL_M = 2000
CELLS = WORLD // CELL_M
JST = timezone(timedelta(hours=9))
CLIENTS = ('ios', 'android', 'web', 'cli', 'other')
PROFILES = ('walking', 'shade', 'shade_wind')
PRIVATE_HOST = re.compile(r'[a-z0-9]{26}\.(dsql-[a-z0-9]+)\.ap-northeast-1\.on\.aws')
PRIVATE_NETWORKS = tuple(IPv4Network(network) for network in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
DSQL_PORT = 5432
LOG = logging.getLogger('regional-api.telemetry')


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate JSON field')
    return obj


def cell(value):
    if (type(value) is not list or len(value) != 2
            or any(type(part) is not int or not 0 <= part < CELLS for part in value)):
        raise ValueError('invalid coarse cell')
    return tuple(value)


def observations(payload, day):
    """Project one submission to independent daily counter keys."""
    report = json.loads(payload.decode('utf-8'), object_pairs_hook=unique_object)
    if type(report) is not dict or report.get('consent') is not True:
        raise ValueError('explicit consent is required')
    client = report.get('client')
    if client not in CLIENTS:
        raise ValueError('invalid client family')
    fields = {'event', 'consent', 'client'}
    if report.get('event') == 'location' and report.keys() == fields | {'cell'}:
        return ((day, 'location', *cell(report['cell']), client, 'none'),)
    if report.get('event') == 'route_search' and report.keys() == fields | {'origin', 'destination', 'profile'}:
        profile = report['profile']
        if profile in PROFILES:
            return ((day, 'route_origin', *cell(report['origin']), client, profile),
                    (day, 'route_destination', *cell(report['destination']), client, profile))
    raise ValueError('invalid telemetry event fields')


class DsqlCounts:
    def __init__(self, hostname, regional_address=None):
        match = PRIVATE_HOST.fullmatch(hostname)
        if match is None:
            raise ValueError('DSQL requires a Tokyo PrivateLink hostname')
        if regional_address is not None:
            service = re.escape(match.group(1))
            pattern = rf'vpce-[0-9a-f]{{17}}-[a-z0-9]{{1,32}}\.{service}\.ap-northeast-1\.vpce\.amazonaws\.com'
            if re.fullmatch(pattern, regional_address) is None:
                raise ValueError('DSQL address must be the regional PrivateLink endpoint for this service')
        self.hostname = hostname
        self.regional_address = regional_address
        self.connection = None
        self.opened = 0.

    def private_address(self):
        addresses = tuple(dict.fromkeys(
            IPv4Address(info[4][0]) for info in socket.getaddrinfo(
                self.regional_address, DSQL_PORT, socket.AF_INET, socket.SOCK_STREAM
            )
        ))
        if not addresses or any(not any(address in network for network in PRIVATE_NETWORKS) for address in addresses):
            raise ValueError('DSQL endpoint must resolve exclusively to private IPv4 addresses')
        return str(random.choice(addresses))

    def connect(self):
        import aurora_dsql_psycopg as dsql

        if self.connection is None or self.connection.closed or monotonic() - self.opened >= 3300:
            self.close()
            # Only the dialed IP changes. The canonical hostname still identifies and authenticates the service.
            transport = {'hostaddr': self.private_address()} if self.regional_address else {}
            self.connection = dsql.connect(self.hostname, region='ap-northeast-1', user='telemetry_writer',
                                           dbname='postgres', port=DSQL_PORT, sslmode='verify-full',
                                           sslrootcert='/etc/pki/tls/certs/ca-bundle.crt',
                                           connect_timeout=3, autocommit=True, **transport)
            self.opened = monotonic()
        return self.connection

    def write(self, counts):
        from aurora_dsql_psycopg import is_occ_error
        from psycopg import Error

        rows = [(*key, increment) for key, increment in sorted(counts.items())]
        conn = self.connect()
        for attempt in range(3):
            try:
                with conn.transaction(), conn.cursor() as cursor:
                    cursor.executemany(
                        'SELECT telemetry.increment(%s::date, %s::text, %s::smallint, %s::smallint, '
                        '%s::text, %s::text, %s::integer)', rows)
                return
            except Error as exc:
                # An OCC error confirms the transaction was rejected. Do not replay ambiguous failures.
                if not is_occ_error(exc) or attempt == 2:
                    raise
                sleep(random.uniform(0.01, 0.04) * (attempt + 1))

    def prune(self):
        return self.connect().execute('SELECT count(*) FROM telemetry.prune()').fetchone()[0]

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None


class TelemetryCollector:
    def __init__(self, sink):
        self.sink = sink
        self.pending = Queue(maxsize=256)
        self.available = Event()
        self.stopping = Event()
        self.thread = Thread(target=self.writer, name='telemetry-writer', daemon=True)
        self.thread.start()

    @classmethod
    def from_environment(cls):
        hostname = os.environ.get('TOKYO_TELEMETRY_DSQL_HOST')
        if not hostname:
            return None
        try:
            return cls(DsqlCounts(hostname, os.environ.get('TOKYO_TELEMETRY_DSQL_ADDRESS') or None))
        except ValueError:
            LOG.error('Telemetry disabled because its DSQL endpoint configuration is invalid')
            return None

    def submit(self, keys):
        if not self.available.is_set() or self.stopping.is_set():
            return False
        try:
            # The queue holds counter keys only. Request bodies and authentication data stay in the handler.
            self.pending.put_nowait(keys)
        except Full:
            return False
        return True

    def writer(self):
        next_prune = 0.
        try:
            while not self.stopping.is_set():
                try:
                    if monotonic() >= next_prune:
                        removed = self.sink.prune()
                        next_prune = monotonic() + (5 if removed == 512 else 3600)
                        self.available.set()
                    try:
                        keys = self.pending.get(timeout=0.5)
                    except Empty:
                        continue
                    self.stopping.wait(0.25)
                    counts = Counter(keys)
                    for _ in range(63):
                        try:
                            counts.update(self.pending.get_nowait())
                        except Empty:
                            break
                    self.sink.write(counts)
                except Exception:
                    self.available.clear()
                    self.sink.close()
                    LOG.warning('Telemetry writer unavailable')
                    self.stopping.wait(10)
                    next_prune = 0.
        finally:
            self.sink.close()

    def close(self):
        self.available.clear()
        self.stopping.set()
        self.thread.join(timeout=1)


def receipt_day():
    return datetime.now(JST).date()
