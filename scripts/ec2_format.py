"""Storage layout and UTC retention window for the headless EC2 worker."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import time

from regional_store import CELL, NORTH, SIZE, WEST

INPUTS = Path("inputs")
FRAMES = Path("frames")
INBOX = Path("history-inbox")
BUCKET = "ec2-64c128t-ingest-593026375821-apne1"
TILE, SHARD, WORLD = 10_000, 50_000, SIZE * CELL
LAYERS = {
    "uv": {"dtype": "|u1", "bytes_per_cell": 1, "units": "%", "nodata": 255},
    "wind": {"dtype": "<i2", "bytes_per_cell": 2, "units": "mm/s", "nodata": -32768},
    "solar": {"dtype": "<i2", "bytes_per_cell": 2, "units": "W/m²", "nodata": -32768},
}
BYTES_PER_CELL = sum(layer["bytes_per_cell"] for layer in LAYERS.values())
SHARD_BYTES = SHARD ** 2 * BYTES_PER_CELL
SLOT_BYTES = WORLD ** 2 * BYTES_PER_CELL
INTERVAL = 1800
SLOT_COUNT = 24 * 3600 // INTERVAL
SLOT_PATTERN = re.compile(r"\d{8}T\d{6}Z")
MAX_INDEX_BYTES = 256 * 1024
MAX_SHARD_BYTES = 15 * 1024**3


def current_slot(value=None):
    return int(time.time() if value is None else value) // INTERVAL * INTERVAL


def oldest_slot(now):
    return now - (SLOT_COUNT - 1) * INTERVAL


def latest_window(root, now=None):
    """Prefer the newest complete 48-slot run and keep serving it across gaps."""
    now = current_slot() if now is None else now
    try:
        folders = list(root.iterdir())
    except FileNotFoundError:
        return now - INTERVAL
    ready = []
    for folder in folders:
        if not SLOT_PATTERN.fullmatch(folder.name) or not (folder / "index.json").is_file():
            continue
        try:
            stamp = time_of(folder.name)
        except ValueError:
            continue
        if stamp <= now and stamp % INTERVAL == 0:
            ready.append(stamp)
    if not ready:
        return now - INTERVAL
    newest = end = max(ready)
    length = 0
    previous = newest
    for stamp in sorted(ready, reverse=True):
        if stamp != previous - INTERVAL:
            end, length = stamp, 0
        length += 1
        if length == SLOT_COUNT:
            return end
        previous = stamp
    return newest


def keep_slot(stamp, now, window_end):
    return stamp >= oldest_slot(now - INTERVAL) or oldest_slot(window_end) <= stamp <= window_end


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc)


def name_at(stamp):
    return utc(stamp).strftime("%Y%m%dT%H%M%SZ")


def time_of(name):
    return int(datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())


def shards():
    for row in range(0, WORLD, SHARD):
        for col in range(0, WORLD, SHARD):
            yield row, col, f"y{row:06d}-x{col:06d}"


def shard_tiles(row, col):
    for r in range(row, row + SHARD, TILE):
        for c in range(col, col + SHARD, TILE):
            yield r, c


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def slot_lock(stamp, blocking=True):
    locks = FRAMES / ".locks"
    locks.mkdir(parents=True, exist_ok=True)
    with (locks / str(stamp // INTERVAL % SLOT_COUNT)).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def write_index(folder, stamp, source, calculation_seconds=None, satellite_cloud=None, night_reference=None,
                wind_model=None):
    from ec2_blocks import BLOCK, FORMAT, dimension, pack_name

    entries = []
    index_bytes = 8 * (dimension(TILE) ** 2 + 1)
    for row, col, name in shards():
        logical = allocated = 0
        for r, c in shard_tiles(row, col):
            for layer in LAYERS:
                path = folder / name / pack_name(r, c, layer)
                info = path.stat()
                with path.open("rb") as pack:
                    first = int.from_bytes(pack.read(8), "little")
                    pack.seek(index_bytes - 8)
                    end = int.from_bytes(pack.read(8), "little")
                if first != index_bytes or end != info.st_size or end <= first:
                    raise ValueError(f"Invalid pack index: {path}")
                logical += info.st_size
                allocated += info.st_blocks * 512
        entries.append({"name": name, "row": row, "col": col, "bytes": logical, "allocated_bytes": allocated})
    index = {
        "format": FORMAT,
        "codec": {"name": "zstandard", "level": 1, "checksum": True},
        "block_shape": [BLOCK, BLOCK],
        "tile_layer_file": "{row:06d}-{col:06d}.{layer}.zstb",
        "offsets": "little-endian uint64 absolute offsets, row-major blocks, last entry is end of file",
        "payload_bytes": sum(shard["bytes"] for shard in entries),
        "allocated_bytes": sum(shard["allocated_bytes"] for shard in entries),
        "timestamp_utc": utc(stamp).isoformat(),
        "source": source,
        "interval_seconds": INTERVAL,
        "cell_m": 1,
        "tile_shape": [TILE, TILE],
        "raster_shape": [WORLD, WORLD],
        "axis_order": ["south", "east"],
        "bounds_m": [WEST, NORTH, WEST + WORLD, NORTH + WORLD],
        "layers": LAYERS,
        "shards": entries,
    }
    if calculation_seconds is not None:
        index["calculation_seconds"] = round(calculation_seconds, 3)
        index["satellite_cloud"] = satellite_cloud
    if night_reference is not None:
        index["night_solar_reference_utc"] = night_reference.name
    if wind_model is not None:
        index["wind_model"] = wind_model
    tmp = folder / "index.part"
    with tmp.open("w") as file:
        json.dump(index, file)
        file.flush()
        os.fsync(file.fileno())
    tmp.replace(folder / "index.json")
    sync_directory(folder)


def require_space(path, staged_bytes=0, concurrent_shards=1):
    # The raw shard size plus overhead bounds a write even for incompressible data.
    required = concurrent_shards * SHARD_BYTES * 102 // 100 + staged_bytes + 32 * 1024 ** 3
    if shutil.disk_usage(path).free < required:
        raise OSError(f"Need {required} bytes free for one shard and the filesystem reserve")


def retain(now):
    for root in (FRAMES, INBOX):
        if not root.is_dir():
            continue
        end = latest_window(root, now) if root == FRAMES else now
        for path in root.iterdir():
            if path.is_dir() and SLOT_PATTERN.fullmatch(path.name):
                stamp = time_of(path.name)
                if not keep_slot(stamp, now, end):
                    try:
                        with slot_lock(stamp, blocking=False):
                            if path.exists():
                                shutil.rmtree(path)
                    except BlockingIOError:
                        continue
