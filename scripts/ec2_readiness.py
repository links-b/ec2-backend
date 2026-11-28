"""Bounded storage probes for the private serving target."""

import json
import logging
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic

import zstandard

from ec2_blocks import read_window
from ec2_format import INTERVAL, LAYERS, SLOT_COUNT, current_slot, latest_window, name_at, oldest_slot
from ec2_lightmap_api import LightmapDataError, timestamp
from ec2_map_data import GZIP, reader
from ec2_pedestrian import WalkingGraph

LOG = logging.getLogger('regional-api')
CHECK_INTERVAL = 30
KTX2_MAGIC = b'\xabKTX 20\xbb\r\n\x1a\n'


def completed_slots(root):
    end = latest_window(root)
    return [name_at(stamp) for stamp in range(end, oldest_slot(end) - INTERVAL, -INTERVAL)
            if (root / name_at(stamp) / 'index.json').is_file()]


def check_raster(root):
    now = current_slot()
    end = latest_window(root, now)
    first = oldest_slot(end)
    if end < now - 2 * INTERVAL or any(
            not (root / name_at(stamp) / 'index.json').is_file() for stamp in range(first, end + INTERVAL, INTERVAL)):
        raise ValueError(f'No recent continuous {SLOT_COUNT}-slot raster window')
    for stamp in (end, first):
        for layer in LAYERS:
            if read_window(stamp, layer, 165800, 170900, 2, 2, root).shape != (2, 2):
                raise ValueError('Invalid raster sample')


def require_row(path, sql):
    with reader(path) as db:
        if db.execute(sql).fetchone() is None:
            raise ValueError(f'No data in {path.name}')


def check_maps(root):
    release = root.resolve(strict=True)
    require_row(release / 'plateau/buildings.sqlite3', 'SELECT 1 FROM meshes LIMIT 1')
    require_row(release / 'osm/kanto.mbtiles', 'SELECT 1 FROM tiles LIMIT 1')


def check_routing(root):
    release = root.resolve(strict=True)
    info = json.loads((release / 'metadata.json').read_text())
    graph = WalkingGraph(release)
    if info.get('schema') != 1 or any(not array.size for array in vars(graph).values()):
        raise ValueError('Invalid walking graph')
    require_row(release / 'places.sqlite3', 'SELECT 1 FROM places LIMIT 1')


def check_lighting(root):
    release = root.resolve(strict=True)
    slots = []
    for path in (release / 'slots').iterdir():
        if path.suffix == '.sqlite3':
            try:
                slots.append((timestamp(path.stem), path))
            except LightmapDataError:
                continue
    if not slots:
        raise ValueError('No available lighting slot')
    with reader(max(slots)[1]) as db:
        record = db.execute('SELECT tile, metadata FROM tiles ORDER BY tile LIMIT 1').fetchone()
        if record is None:
            raise ValueError('No available lighting tile')
        tile, encoded = record
        metadata = json.loads(encoded)
        atlas, surfaces = metadata['atlas'], metadata['surfaces']
        if not surfaces:
            raise ValueError('No available lighting surface')
        with reader(release / 'geometry.sqlite3') as geometry:
            for surface in surfaces:
                texture = db.execute(
                    "SELECT substr(body,1,12) FROM textures WHERE tile=? AND surface=? AND format='ktx2' AND atlas=?",
                    (tile, surface, atlas)).fetchone()
                mesh = geometry.execute(
                    'SELECT substr(body,1,2) FROM meshes WHERE tile=? AND surface=? AND atlas=?',
                    (tile, surface, atlas)).fetchone()
                if texture != (KTX2_MAGIC,) or mesh != (GZIP,):
                    raise ValueError('Missing or invalid matched lighting texture and geometry')


class DataReadiness:
    def __init__(self, frames, maps, routing, lighting):
        self.probes = (
            ('raster', check_raster, Path(frames)), ('maps', check_maps, Path(maps)),
            ('routing', check_routing, Path(routing)), ('lighting', check_lighting, Path(lighting)),
        )
        self.lock = Lock()
        self.result = tuple(name for name, _, _ in self.probes)
        self.valid_until = 0

    def unavailable(self):
        if monotonic() < self.valid_until or not self.lock.acquire(blocking=False):
            return self.result
        try:
            if monotonic() < self.valid_until:
                return self.result
            failed = []
            for name, check, root in self.probes:
                try:
                    check(root)
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, zstandard.ZstdError):
                    failed.append(name)
            failed = tuple(failed)
            if self.valid_until == 0 or failed != self.result:
                LOG.info('readiness unavailable=%s', ','.join(failed) or 'none')
            self.result = failed
            self.valid_until = monotonic() + CHECK_INTERVAL
            return self.result
        finally:
            self.lock.release()
