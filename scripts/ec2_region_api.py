#!/usr/bin/env python3
"""Regional API with bounded reads and opt-in telemetry behind an HTTPS ALB listener."""
import argparse
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
from pathlib import Path
import re
from threading import BoundedSemaphore, Lock
import time
from urllib.parse import parse_qsl

import zstandard as zstd

from ec2_blocks import BLOCK, point_blocks, read_points, read_window
from ec2_cooling_spots import PATH as COOLING_SPOTS_PATH, cooling_spots
from ec2_format import (FRAMES, INTERVAL, LAYERS, SLOT_PATTERN, TILE, WORLD,
                        current_slot, latest_window, name_at, oldest_slot, time_of, utc)
from ec2_geo import cell_center, raster_cell
from ec2_grid import grid_metadata
from ec2_lightmap_api import ROUTES as LIGHTMAP_ROUTES, LightmapData
from ec2_loop_jobs import PATH as LOOP_JOB_PATH, REQUEST_FIELDS as LOOP_JOB_FIELDS, LoopJobs, job_id
from ec2_map_data import ROUTES as MAP_ROUTES, MapData, MapDataError
from ec2_pedestrian import EXPLORE_PATH, ROUTE_PATH, SEARCH_PATH, ExploreRequest, PedestrianData, PedestrianError
from ec2_readiness import DataReadiness
from ec2_snapshot_catalog import completed_slots, in_rollover_grace, listing, provenance
from ec2_telemetry import (BODY_LIMIT as TELEMETRY_BODY_LIMIT, PATH as TELEMETRY_PATH,
                           TelemetryCollector, observations, receipt_day)
from ec2_request_identity import CLIENT_IP_HEADER, forwarded_client
from ec2_route_environment import RouteEnvironment
from solar import solar_position

MAX_BLOCKS = 24
MAX_RAW_BYTES = 2 * 1024 ** 2
MAX_EDGE = 1024
MAX_IDENTITIES = 1024
MAX_SAMPLES = 16
ASSET_CLIENT_RATE = 32
ASSET_CLIENT_BURST = 128
ASSET_GLOBAL_RATE = 128
ASSET_GLOBAL_BURST = 512
RASTER_ROUTES = ('/v1/snapshots', '/v1/snapshot', '/v1/grid', '/v1/region', '/v1/samples')
ASSET_ROUTES = frozenset(MAP_ROUTES) | frozenset(LIGHTMAP_ROUTES)
PUBLIC_ROUTES = {*RASTER_ROUTES, *ASSET_ROUTES, SEARCH_PATH, ROUTE_PATH, EXPLORE_PATH,
                 LOOP_JOB_PATH, COOLING_SPOTS_PATH}
LOG = logging.getLogger('regional-api')


class RequestError(Exception):
    def __init__(self, status, message, *, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def block_span(start, length):
    end = start + length - 1
    per_tile = (TILE + BLOCK - 1) // BLOCK
    first = start // TILE * per_tile + (start % TILE) // BLOCK
    last = end // TILE * per_tile + (end % TILE) // BLOCK
    return last - first + 1


def parameters(query, accepted):
    fields = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=len(accepted))
    args = dict(fields)
    if len(fields) != len(args) or args.keys() - accepted:
        raise ValueError('Unexpected or repeated parameter')
    return args


def parse_slot(value, end, *, rollover_root=None):
    if not SLOT_PATTERN.fullmatch(value):
        raise ValueError('Invalid slot syntax')
    stamp = time_of(value)
    if stamp % INTERVAL:
        raise ValueError('Invalid slot alignment')
    if not oldest_slot(end) <= stamp <= end and not in_rollover_grace(rollover_root, stamp, end):
        raise RequestError(404, 'snapshot_unavailable')
    return stamp


def sample_data(location, cell, values, when):
    lon, lat = location
    row, col = cell
    solar_up = solar_position(when, lat, lon)[1]
    return {'coordinate': location, 'cell_center_wgs84': cell_center(row, col), 'row': row, 'col': col,
            'sun_elevation_deg': round(math.degrees(math.asin(max(-1, min(1, solar_up)))), 3),
            'uv_percent': values['uv'], 'direct_solar_w_m2': values['solar'], 'vertical_wind_mm_s': values['wind']}


@dataclass(frozen=True)
class Region:
    stamp: int
    layer: str
    row: int
    col: int
    height: int
    width: int
    blocks: int

    @classmethod
    def parse(cls, query, window_end=None, *, rollover_root=None):
        basic = {'slot', 'layer', 'height', 'width'}
        try:
            args = parameters(query, basic | {'row', 'col', 'lat', 'lon'})
            locator = args.keys() - basic
            if not basic <= args.keys() or locator not in ({'row', 'col'}, {'lat', 'lon'}) or args['layer'] not in LAYERS:
                raise ValueError
            if any(not re.fullmatch(r'[0-9]{1,6}', args[name]) for name in ('height', 'width')):
                raise ValueError
            height, width = int(args['height']), int(args['width'])
            if locator == {'row', 'col'}:
                if any(not re.fullmatch(r'[0-9]{1,6}', args[name]) for name in ('row', 'col')):
                    raise ValueError
                row, col = int(args['row']), int(args['col'])
            else:
                row, col = raster_cell(float(args['lon']), float(args['lat']))
                row, col = row - height // 2, col - width // 2
            if min(row, col) < 0 or min(height, width) < 1 or max(row + height, col + width) > WORLD:
                raise ValueError
            end = current_slot() if window_end is None else window_end
            stamp = parse_slot(args['slot'], end, rollover_root=rollover_root)
        except RequestError:
            raise
        except ValueError as exc:
            raise RequestError(400, 'invalid_region') from exc
        blocks = block_span(row, height) * block_span(col, width)
        if (max(height, width) > MAX_EDGE or blocks > MAX_BLOCKS
                or height * width * LAYERS[args['layer']]['bytes_per_cell'] > MAX_RAW_BYTES):
            raise RequestError(413, 'region_too_large')
        return cls(stamp, args['layer'], row, col, height, width, blocks)


def client_identity(headers):
    try:
        return forwarded_client(headers.get_all(CLIENT_IP_HEADER) or [])
    except ValueError as exc:
        raise RequestError(403, str(exc)) from exc


class Limits:
    """Charge work credits with a global ceiling and bounded per-source-IP state."""
    def __init__(self, global_rate=20, global_burst=1200, *, client_rate=2, client_burst=120):
        self.clients = OrderedDict()
        self.global_rate = global_rate
        self.global_burst = global_burst
        self.client_rate = client_rate
        self.client_burst = client_burst
        self.global_bucket = (global_burst, time.monotonic())
        self.lock = Lock()

    def take(self, identity, cost):
        return self.take_with_retry(identity, cost) is None

    def take_with_retry(self, identity, cost):
        """Return the delay in seconds when either bucket cannot pay the charge."""
        with self.lock:
            now = time.monotonic()
            while self.clients and now - next(iter(self.clients.values()))[1] >= 60:
                self.clients.popitem(last=False)
            if identity not in self.clients and len(self.clients) >= MAX_IDENTITIES:
                oldest_seen = next(iter(self.clients.values()))[1]
                return math.ceil(60 - (now - oldest_seen))
            credits, seen = self.clients.get(identity, (self.client_burst, now))
            global_credits, global_seen = self.global_bucket
            credits = min(self.client_burst, credits + (now - seen) * self.client_rate)
            global_credits = min(self.global_burst, global_credits + (now - global_seen) * self.global_rate)
            if min(credits, global_credits) < cost:
                return math.ceil(max(1, (cost - credits) / self.client_rate,
                                     (cost - global_credits) / self.global_rate))
            self.clients[identity] = (credits - cost, now)
            self.clients.move_to_end(identity)
            self.global_bucket = global_credits - cost, now
            return None


class RegionalServer(ThreadingHTTPServer):
    def __init__(self, address, root, workers, map_root=Path('map-data'), pedestrian_root=Path('pedestrian-data'),
                 lighting_root=Path('lighting-data'), *, admission_timeout=0.020, backlog=16,
                 global_rate=20, global_burst=1200, asset_global_rate=ASSET_GLOBAL_RATE,
                 asset_global_burst=ASSET_GLOBAL_BURST, telemetry=None):
        self.request_queue_size = backlog
        self.admission_timeout = admission_timeout
        self.root = root
        self.map_data = MapData(map_root)
        self.pedestrian = PedestrianData(pedestrian_root)
        self.loop_jobs = LoopJobs(self.pedestrian.explore_loop_job)
        self.lightmaps = LightmapData(lighting_root)
        self.readiness = DataReadiness(root, map_root, pedestrian_root, lighting_root)
        self.limits = Limits(global_rate, global_burst)
        self.asset_limits = Limits(asset_global_rate, asset_global_burst,
                                   client_rate=ASSET_CLIENT_RATE, client_burst=ASSET_CLIENT_BURST)
        self.telemetry = telemetry
        self.telemetry_body_slots = BoundedSemaphore(2)
        self.telemetry_limits = Limits(global_rate=4, global_burst=16, client_rate=1/30, client_burst=2)
        self.worker_slots = BoundedSemaphore(workers)
        self.asset_worker_slots = BoundedSemaphore(max(1, workers // 2))
        super().__init__(address, Handler)

    def server_close(self):
        self.loop_jobs.close()
        super().server_close()

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(5)
        return request, address

    def process_request(self, request, address):
        if not self.worker_slots.acquire(timeout=self.admission_timeout):
            try:
                request.settimeout(0.05)
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nRetry-After: 1\r\n'
                                b'Content-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.worker_slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.worker_slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = 'RegionalRaster'
    sys_version = ''

    def log_request(self, code='-', size='-'):
        path = self.path.partition('?')[0]
        if path == '/ready' or (path == '/health' and code == 200):
            # Product-level readiness changes are logged once per transition.
            return
        LOG.info('status=%s route=%s', code, path if path in ('/health', TELEMETRY_PATH) or path in PUBLIC_ROUTES else 'other')

    def log_error(self, _format, *_args):
        LOG.warning('HTTP request parsing failed')

    def respond(self, status, payload, content_type='application/json', headers=()):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        if status not in (204, 304):
            self.send_header('Content-Length', str(len(payload)))
        if not any(name.lower() == 'cache-control' for name, _ in headers):
            self.send_header('Cache-Control', 'private, no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for name, value in headers:
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        asset_request = self.path.partition('?')[0] in ASSET_ROUTES
        asset_slot = asset_request and self.server.asset_worker_slots.acquire(blocking=False)
        try:
            self.serve_get(asset_request and not asset_slot)
        finally:
            if asset_slot:
                self.server.asset_worker_slots.release()

    def serve_get(self, asset_busy):
        try:
            status, payload, content_type, headers = self.route(asset_busy=asset_busy)
        except (RequestError, MapDataError, PedestrianError) as exc:
            status, payload, content_type = exc.status, json.dumps({'error': str(exc)}).encode(), 'application/json'
            headers = [('Retry-After', getattr(exc, 'retry_after', None) or 1)] if status in (429, 503) else []
        except (OSError, ValueError, zstd.ZstdError):
            LOG.error('API data read failed')
            status, payload, content_type, headers = 503, b'{"error":"temporarily_unavailable"}', 'application/json', []
        try:
            self.respond(status, payload, content_type, headers)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def do_POST(self):
        self.close_connection = True
        if self.path.partition('?')[0] == LOOP_JOB_PATH:
            self.serve_loop_job()
            return
        try:
            self.collect_telemetry()
        except RequestError as exc:
            status = exc.status
            payload = json.dumps({'error': str(exc)}).encode()
            headers = [('Retry-After', 30)] if status == 429 else [('Retry-After', 10)] if status == 503 else []
        else:
            status, payload, headers = 202, b'{"status":"accepted"}', []
        try:
            self.respond(status, payload, headers=headers)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def do_DELETE(self):
        self.close_connection = True
        self.serve_loop_job()

    def serve_loop_job(self):
        try:
            path, _, query = self.path.partition('?')
            if path != LOOP_JOB_PATH:
                raise RequestError(404, 'unknown_route')
            self.check_empty_request()
            result = self.loop_job(query, client_identity(self.headers))
        except (RequestError, PedestrianError) as exc:
            retry = [('Retry-After', 1)] if exc.status in (429, 503) else []
            result = exc.status, json.dumps({'error': str(exc)}).encode(), 'application/json', retry
        try:
            self.respond(*result)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def loop_job(self, query, owner):
        try:
            if self.command == 'POST':
                fields = parameters(query, LOOP_JOB_FIELDS | {'mode', 'seed'})
                if not LOOP_JOB_FIELDS <= fields.keys():
                    raise ValueError
                identity = job_id(fields['request_id'])
                request = ExploreRequest.parse(fields, default_mode='loop')
                if request.mode != 'loop':
                    raise PedestrianError(400, 'invalid_explore_mode')
            else:
                fields = parameters(query, {'id'})
                if 'id' not in fields:
                    raise ValueError
                identity = job_id(fields['id'])
        except ValueError as exc:
            raise RequestError(400, 'invalid_route_job_query') from exc
        if self.command == 'DELETE':
            self.charge(owner, 1)
            self.server.loop_jobs.cancel(owner, identity)
            return 204, b'', 'application/json', []
        if self.command == 'POST':
            status, data = self.server.loop_jobs.submit(owner, identity, request, lambda cost: self.charge(owner, cost))
        else:
            self.charge(owner, 1)
            status, data = self.server.loop_jobs.poll(owner, identity)
        headers = [('Retry-After', 1), ('Location', f'{LOOP_JOB_PATH}?id={identity}')] if status == 202 else []
        return (status, json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode(),
                'application/geo+json' if status == 200 else 'application/json', headers)

    def collect_telemetry(self):
        if self.path != TELEMETRY_PATH:
            raise RequestError(404, 'unknown_route')
        identity = client_identity(self.headers)
        if self.server.telemetry is None:
            raise RequestError(503, 'telemetry_unavailable')
        if self.headers.get_all('Expect'):
            raise RequestError(417, 'telemetry_expectation_not_supported')
        content_types = self.headers.get_all('Content-Type', [])
        if (len(content_types) != 1
                or re.fullmatch(r'application/json(?:;[ \t]*charset=utf-8)?', content_types[0], re.I) is None
                or self.headers.get_all('Content-Encoding')):
            raise RequestError(415, 'telemetry_content_type_not_supported')
        lengths = self.headers.get_all('Content-Length', [])
        if (len(lengths) != 1 or re.fullmatch(r'[1-9][0-9]{0,9}', lengths[0]) is None
                or self.headers.get_all('Transfer-Encoding')):
            raise RequestError(400, 'invalid_telemetry_framing')
        length = int(lengths[0])
        if length > TELEMETRY_BODY_LIMIT:
            raise RequestError(413, 'telemetry_body_too_large')
        if not self.server.telemetry_body_slots.acquire(blocking=False):
            raise RequestError(503, 'telemetry_unavailable')
        try:
            if not self.server.telemetry_limits.take(identity, 1):
                raise RequestError(429, 'telemetry_budget_exhausted')
            deadline = time.monotonic() + 1
            payload = bytearray()
            original_timeout = self.connection.gettimeout()
            try:
                while len(payload) < length:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    self.connection.settimeout(remaining)
                    part = self.rfile.read1(length - len(payload))
                    if not part:
                        raise RequestError(400, 'invalid_telemetry_framing')
                    payload.extend(part)
            except TimeoutError as exc:
                raise RequestError(408, 'telemetry_body_timeout') from exc
            except OSError as exc:
                raise RequestError(400, 'invalid_telemetry_framing') from exc
            finally:
                self.connection.settimeout(original_timeout)
            try:
                keys = observations(payload, receipt_day())
            except ValueError as exc:
                raise RequestError(400, 'invalid_telemetry_event') from exc
            if not self.server.telemetry.submit(keys):
                raise RequestError(503, 'telemetry_unavailable')
        finally:
            self.server.telemetry_body_slots.release()

    def check_empty_request(self):
        if len(self.path) > 768:
            raise RequestError(414, 'request_target_too_long')
        if self.headers.get_all('Transfer-Encoding') or self.headers.get_all('Content-Length') not in (None, ['0']):
            raise RequestError(400, 'request_body_not_supported')

    def route(self, *, asset_busy=False):
        self.check_empty_request()
        if self.path == '/health':
            if not self.server.root.is_dir():
                raise RequestError(503, 'storage_unavailable')
            return 200, b'{}', 'application/json', []
        if self.path == '/ready':
            unavailable = self.server.readiness.unavailable()
            return (503 if unavailable else 200, json.dumps({'unavailable': unavailable}).encode(),
                    'application/json', [])
        path, _, query = self.path.partition('?')
        if path not in PUBLIC_ROUTES:
            raise RequestError(404, 'unknown_route')
        identity = client_identity(self.headers)
        if path == LOOP_JOB_PATH:
            return self.loop_job(query, identity)
        if path == COOLING_SPOTS_PATH:
            self.charge(identity, 1)
            try:
                area = parameters(query, {'area'}).get('area')
            except ValueError as exc:
                raise RequestError(400, 'invalid_cooling_spots_query') from exc
            if area != 'azabudai':
                raise RequestError(400, 'invalid_cooling_spots_area')
            return cooling_spots(self.headers)
        if path in ASSET_ROUTES:
            if asset_busy:
                raise RequestError(503, 'asset_delivery_busy')
            source = self.server.map_data if path in MAP_ROUTES else self.server.lightmaps
            return source.handle(path, query, self.headers, lambda cost: self.charge_asset(identity, cost))
        if path in (SEARCH_PATH, ROUTE_PATH, EXPLORE_PATH):
            if path == SEARCH_PATH:
                self.charge(identity, 4)
                data = self.server.pedestrian.search(query)
            elif path == EXPLORE_PATH:
                self.charge(identity, 12)
                data = self.server.pedestrian.explore(query)
            else:
                self.charge(identity, 12)
                environment = RouteEnvironment(self.server.root, lambda cost: self.charge(identity, cost))
                data = self.server.pedestrian.route(query, environment)
            return 200, json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode(), 'application/geo+json', []
        if path == '/v1/snapshots':
            self.charge(identity, 1)
            if query:
                raise RequestError(400, 'unexpected_query')
            data = listing(completed_slots(self.server.root))
            return 200, json.dumps(data).encode(), 'application/json', []
        if path == '/v1/grid':
            self.charge(identity, 1)
            if query:
                raise RequestError(400, 'unexpected_query')
            return 200, json.dumps(grid_metadata()).encode(), 'application/json', []
        if path == '/v1/snapshot':
            self.charge(identity, 1)
            return self.snapshot(query)
        if path == '/v1/samples':
            return self.samples(query, identity)
        try:
            root = self.server.root
            region = Region.parse(query, latest_window(root), rollover_root=root)
        except RequestError:
            self.charge(identity, 1)
            raise
        self.charge(identity, region.blocks)
        try:
            cells = read_window(region.stamp, region.layer, region.row, region.col,
                                region.height, region.width, self.server.root)
        except FileNotFoundError as exc:
            raise RequestError(404, 'snapshot_unavailable') from exc
        payload = zstd.ZstdCompressor(level=1, write_checksum=True).compress(cells)
        info = LAYERS[region.layer]
        headers = [('X-Raster-Slot', name_at(region.stamp)), ('X-Raster-Layer', region.layer),
                   ('X-Raster-Row', region.row), ('X-Raster-Col', region.col),
                   ('X-Raster-Height', region.height), ('X-Raster-Width', region.width),
                   ('X-Raster-Dtype', info['dtype']), ('X-Raster-Nodata', info['nodata'])]
        if region.layer == 'wind':
            try:
                index = json.loads((self.server.root / name_at(region.stamp) / 'index.json').read_text())
                method = index.get('wind_model', {}).get('method', 'jma-msm-diagnostic')
                if re.fullmatch(r'[a-z0-9-]{1,64}', method):
                    headers.append(('X-Raster-Wind-Model', method))
            except (OSError, ValueError):
                pass
        return 200, payload, 'application/zstd', headers

    def snapshot(self, query):
        try:
            args = parameters(query, {'slot'})
            stamp = parse_slot(args['slot'], latest_window(self.server.root))
        except (KeyError, ValueError) as exc:
            raise RequestError(400, 'invalid_snapshot') from exc
        slot = name_at(stamp)
        try:
            index = json.loads((self.server.root / slot / 'index.json').read_text())
        except FileNotFoundError as exc:
            raise RequestError(404, 'snapshot_unavailable') from exc
        data = provenance(slot, index)
        return 200, json.dumps(data).encode(), 'application/json', []

    def samples(self, query, identity):
        try:
            args = parameters(query, {'points', 'slot'})
            raw_points = args['points'].split(';', MAX_SAMPLES)
            if not 1 <= len(raw_points) <= MAX_SAMPLES:
                raise ValueError
            coordinates = [tuple(map(float, pair.split(','))) for pair in raw_points]
            if any(len(pair) != 2 for pair in coordinates):
                raise ValueError
            cells = [raster_cell(*location) for location in coordinates]
            if any(min(row, col) < 0 or max(row, col) >= WORLD for row, col in cells):
                raise ValueError
            if 'slot' in args:
                root = self.server.root
                slot = name_at(parse_slot(args['slot'], latest_window(root), rollover_root=root))
            else:
                slots = completed_slots(self.server.root)
                if not slots:
                    raise RequestError(404, 'snapshot_unavailable')
                slot = slots[0]
        except (KeyError, ValueError) as exc:
            self.charge(identity, 1)
            raise RequestError(400, 'invalid_samples') from exc
        except RequestError:
            self.charge(identity, 1)
            raise
        groups = point_blocks(cells)
        self.charge(identity, len(groups) * len(LAYERS))
        try:
            values = read_points(self.server.root / slot, groups, len(cells))
        except FileNotFoundError as exc:
            raise RequestError(404, 'snapshot_unavailable') from exc
        when = utc(time_of(slot))
        samples = [sample_data(loc, cell, value, when)
                   for loc, cell, value in zip(coordinates, cells, values, strict=True)]
        return 200, json.dumps({'slot_utc': slot, 'cell_m': 1, 'samples': samples}).encode(), 'application/json', []

    def charge(self, identity, blocks):
        if not self.server.limits.take(identity, blocks):
            raise RequestError(429, 'request_budget_exhausted')

    def charge_asset(self, identity, cost):
        retry_after = self.server.asset_limits.take_with_retry(identity, cost)
        if retry_after is not None:
            raise RequestError(429, 'asset_budget_exhausted', retry_after=retry_after)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--root', type=Path, default=FRAMES)
    parser.add_argument('--map-root', type=Path, default=Path('map-data'))
    parser.add_argument('--pedestrian-root', type=Path, default=Path('pedestrian-data'))
    parser.add_argument('--lighting-root', type=Path, default=Path('lighting-data'))
    parser.add_argument('--workers', type=int, choices=range(1, 33), default=4)
    args = parser.parse_args()
    try:
        workers = int(os.environ.get('TOKYO_API_WORKERS', args.workers))
        admission_ms = int(os.environ.get('TOKYO_API_ADMISSION_MS', '20'))
        backlog = int(os.environ.get('TOKYO_API_ACCEPT_BACKLOG', '16'))
        global_rate = int(os.environ.get('TOKYO_API_GLOBAL_CREDITS_PER_SECOND', '20'))
        global_burst = int(os.environ.get('TOKYO_API_GLOBAL_BURST', '1200'))
        asset_global_rate = int(os.environ.get('TOKYO_API_ASSET_GLOBAL_CREDITS_PER_SECOND', ASSET_GLOBAL_RATE))
        asset_global_burst = int(os.environ.get('TOKYO_API_ASSET_GLOBAL_BURST', ASSET_GLOBAL_BURST))
    except ValueError:
        parser.error('API admission and work-budget settings require integers')
    if not (1 <= workers <= 32 and 0 <= admission_ms <= 250 and 1 <= backlog <= 256):
        parser.error('API admission settings are outside their supported range')
    if global_rate <= 0 or global_burst <= 0:
        parser.error('API global rate and burst must be positive')
    if asset_global_rate <= 0 or asset_global_burst < 8:
        parser.error('API asset global rate must be positive and burst must be at least 8')
    logging.basicConfig(level=logging.INFO)
    LOG.info('admission workers=%s wait_ms=%s backlog=%s rate=%s burst=%s asset_rate=%s asset_burst=%s',
             workers, admission_ms, backlog, global_rate, global_burst, asset_global_rate, asset_global_burst)
    telemetry = TelemetryCollector.from_environment()
    try:
        with RegionalServer((args.bind, args.port), args.root, workers, args.map_root, args.pedestrian_root,
                            args.lighting_root, admission_timeout=admission_ms / 1000, backlog=backlog,
                            global_rate=global_rate, global_burst=global_burst, asset_global_rate=asset_global_rate,
                            asset_global_burst=asset_global_burst, telemetry=telemetry) as server:
            server.serve_forever()
    finally:
        if telemetry is not None:
            telemetry.close()


if __name__ == '__main__':
    main()
