#!/usr/bin/python3
"""Read the production serving data from the isolated release preflight."""
import json
from pathlib import Path
from urllib.parse import quote
import sqlite3

import numpy as np

from ec2_format import SLOT_COUNT, time_of
from ec2_region_api import completed_slots, read_window


def check_database(path, table):
    uri = f"file:{quote(str(path.resolve(strict=True)))}?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as db:
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:
            raise ValueError(f"Empty serving data table {table} in {path.name}")


def main():
    root = Path('/srv/tokyo-serve')
    frames = root / 'frames'
    slots = completed_slots(frames)
    if len(slots) != SLOT_COUNT:
        raise ValueError(f"Expected {SLOT_COUNT} available raster frames; got {len(slots)}")
    for slot in (slots[0], slots[-1]):
        for layer in ('uv', 'solar', 'wind'):
            cells = read_window(time_of(slot), layer, 165800, 170900, 2, 2, frames)
            if cells.shape != (2, 2):
                raise ValueError(f"Invalid {layer} raster sample at {slot}")
    maps = root / 'map-data'
    check_database(maps / 'plateau/buildings.sqlite3', 'meshes')
    check_database(maps / 'osm/kanto.mbtiles', 'tiles')
    routing = root / 'pedestrian-data'
    info = json.loads((routing / 'metadata.json').read_text())
    if info.get('schema') != 1 or not np.load(routing / 'nodes.npy', mmap_mode='r', allow_pickle=False).size:
        raise ValueError('Missing or invalid pedestrian index')
    print(f"Serving data ready for {len(slots)} frames, maps and pedestrian routes")


if __name__ == '__main__':
    main()
