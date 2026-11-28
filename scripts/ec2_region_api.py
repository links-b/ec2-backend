#!/usr/bin/env python3
"""Bounded read-only raster delivery behind an ALB mTLS verify listener."""
import argparse
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import ssl
from threading import BoundedSemaphore, Lock
import time
from urllib.parse import parse_qsl, unquote

import zstandard as zstd

from ec2_blocks import BLOCK, FORMAT, read_window
from ec2_format import (FRAMES, INTERVAL, LAYERS, SLOT_PATTERN, TILE, WORLD,
                        current_slot, latest_window, name_at, oldest_slot, time_of)
from regional_store import NORTH, WEST

LEAF_HEADER = 'X-Amzn-Mtls-Clientcert-Leaf'
MAX_BLOCKS = 24
MAX_RAW_BYTES = 2 * 1024 ** 2
MAX_EDGE = 1024
MAX_IDENTITIES = 1024
LOG = logging.getLogger('regional-api')


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def completed_slots(root):
    end = latest_window(root)
    return [name_at(stamp) for stamp in range(end, oldest_slot(end) - INTERVAL, -INTERVAL)
            if (root / name_at(stamp) / 'index.json').is_file()]


def block_span(start, length):
    end = start + length - 1
    per_tile = (TILE + BLOCK - 1) // BLOCK
    first = start // TILE * per_tile + (start % TILE) // BLOCK
    last = end // TILE * per_tile + (end % TILE) // BLOCK
    return last - first + 1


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
    def parse(cls, query, window_end=None):
        names = ('slot', 'layer', 'row', 'col', 'height', 'width')
        try:
            pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=len(names))
            args = dict(pairs)
            if len(pairs) != len(names) or set(args) != set(names) or args['layer'] not in LAYERS:
                raise ValueError
            if not SLOT_PATTERN.fullmatch(args['slot']):
                raise ValueError
            stamp = time_of(args['slot'])
            if stamp % INTERVAL:
                raise ValueError
            if any(not re.fullmatch(r'[0-9]{1,6}', args[name]) for name in names[2:]):
                raise ValueError
            row, col, height, width = (int(args[name]) for name in names[2:])
            if min(height, width) < 1 or max(row + height, col + width) > WORLD:
                raise ValueError
        except ValueError as exc:
            raise RequestError(400, 'invalid_region') from exc
        end = current_slot() if window_end is None else window_end
        if not oldest_slot(end) <= stamp <= end:
            raise RequestError(404, 'snapshot_unavailable')
        blocks = block_span(row, height) * block_span(col, width)
        if (max(height, width) > MAX_EDGE or blocks > MAX_BLOCKS
                or height * width * LAYERS[args['layer']]['bytes_per_cell'] > MAX_RAW_BYTES):
            raise RequestError(413, 'region_too_large')
        return cls(stamp, args['layer'], row, col, height, width, blocks)


def client_identity(headers):
    values = headers.get_all(LEAF_HEADER) or []
    if len(values) != 1 or len(values[0]) > 12_000:
        raise RequestError(403, 'client_identity_required')
    try:
        pem = unquote(values[0], errors='strict')
        match = re.fullmatch(r'-----BEGIN CERTIFICATE-----\s+([A-Za-z0-9+/=\s]+)-----END CERTIFICATE-----\s*', pem)
        if not match:
            raise ValueError
        der = ssl.PEM_cert_to_DER_cert(pem.strip())
        if not der:
            raise ValueError
    except ValueError as exc:
        raise RequestError(403, 'invalid_client_identity') from exc
    return sha256(der).digest()


class Limits:
    """Charge real source blocks, with a global ceiling and bounded per-certificate state."""
    def __init__(self):
        self.clients = OrderedDict()
        self.global_bucket = (1200, time.monotonic())
        self.lock = Lock()

    def take(self, identity, cost):
        with self.lock:
            now = time.monotonic()
            while self.clients and now - next(iter(self.clients.values()))[1] >= 60:
                self.clients.popitem(last=False)
            if identity not in self.clients and len(self.clients) >= MAX_IDENTITIES:
                return False
            credits, seen = self.clients.get(identity, (120, now))
            global_credits, global_seen = self.global_bucket
            credits = min(120, credits + (now - seen) * 2)
            global_credits = min(1200, global_credits + (now - global_seen) * 20)
            if min(credits, global_credits) < cost:
                return False
            self.clients[identity] = (credits - cost, now)
            self.clients.move_to_end(identity)
            self.global_bucket = global_credits - cost, now
            return True


class RegionalServer(ThreadingHTTPServer):
    request_queue_size = 8

    def __init__(self, address, root, workers):
        self.root = root
        self.limits = Limits()
        self.worker_slots = BoundedSemaphore(workers)
        super().__init__(address, Handler)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(5)
        return request, address

    def process_request(self, request, address):
        if not self.worker_slots.acquire(blocking=False):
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
        if path == '/health' and code == 200:
            return
        LOG.info('status=%s route=%s', code, path if path in ('/health', '/v1/snapshots', '/v1/region') else 'other')

    def respond(self, status, payload, content_type='application/json', headers=()):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'private, no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for name, value in headers:
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        try:
            status, payload, content_type, headers = self.route()
        except RequestError as exc:
            status, payload, content_type = exc.status, json.dumps({'error': str(exc)}).encode(), 'application/json'
            headers = [('Retry-After', 1)] if status in (429, 503) else []
        except (OSError, ValueError, zstd.ZstdError):
            LOG.error('snapshot read failed')
            status, payload, content_type, headers = 503, b'{"error":"temporarily_unavailable"}', 'application/json', []
        try:
            self.respond(status, payload, content_type, headers)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def route(self):
        if len(self.path) > 768:
            raise RequestError(414, 'request_target_too_long')
        if self.headers.get_all('Transfer-Encoding') or self.headers.get_all('Content-Length') not in (None, ['0']):
            raise RequestError(400, 'request_body_not_supported')
        if self.path == '/health':
            if not self.server.root.is_dir():
                raise RequestError(503, 'storage_unavailable')
            return 200, b'{}', 'application/json', []
        path, _, query = self.path.partition('?')
        if path not in ('/v1/snapshots', '/v1/region'):
            raise RequestError(404, 'unknown_route')
        identity = client_identity(self.headers)
        if path == '/v1/snapshots':
            self.charge(identity, 1)
            if query:
                raise RequestError(400, 'unexpected_query')
            data = {'format': FORMAT, 'cell_m': 1, 'origin_m': [WEST, NORTH],
                    'raster_shape': [WORLD, WORLD], 'layers': LAYERS, 'slots_utc': completed_slots(self.server.root)}
            return 200, json.dumps(data).encode(), 'application/json', []
        try:
            region = Region.parse(query, latest_window(self.server.root))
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

    def charge(self, identity, blocks):
        if not self.server.limits.take(identity, blocks):
            raise RequestError(429, 'request_budget_exhausted')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--root', type=Path, default=FRAMES)
    parser.add_argument('--workers', type=int, choices=range(1, 33), default=4)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    with RegionalServer((args.bind, args.port), args.root, args.workers) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
