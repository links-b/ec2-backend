#!/usr/bin/env python3
"""Headless EC2 CPU computation and local retention of regional raster shards."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import islice
import json
import multiprocessing as mp
import os
from pathlib import Path
import shutil
import time

import numpy as np
import warp as wp
import zstandard as zstd

from cloud_model import decode_clouds
from ec2_archive_audit import save_audit
from ec2_backfill import restore_replay
from ec2_blocks import BLOCK, dimension, pack_name, read_block, write_pack
from ec2_cfd_archive import WindOverlay, make_overlay
from ec2_cfd_offload import BUCKET, DEFAULT_PATCHES, MAX_PATCHES
from ec2_cfd_regional import project_regional
from ec2_weather_input import read_cloud, read_jma
from ec2_format import (FRAMES, INPUTS, INTERVAL, LAYERS, TILE, current_slot, name_at,
                        oldest_slot, require_space, retain, shard_tiles, shards, slot_lock,
                        sync_directory, time_of, utc, write_index)
from gi_kernel import Atmosphere, Grid
from mesh_scene import MESH_DIR, load_geometry
from regional_kernel import regional_cells
from regional_store import FORCING_STEP, NORTH, WEST
from regional_weather import forcing, interpolate_jma

MESH = CLASSES = BOUNDS = SKY = WIND = ATMOS = OUTPUT = None
CFD = None
BATCH_TILES = 16
SHARD_GROUP = 3
WIND_INDEX = tuple(LAYERS).index("wind")


def init_geometry():
    global MESH, CLASSES, BOUNDS
    tiles = json.loads((MESH_DIR / "manifest.json").read_text())["tiles"]
    positions, triangles, classes = load_geometry(tiles)
    points = wp.array(positions, dtype=wp.vec3, device="cpu")
    indices = wp.array(triangles, dtype=wp.int32, device="cpu")
    MESH = wp.Mesh(points=points, indices=indices, bvh_constructor="sah")
    CLASSES = wp.array(classes, dtype=wp.uint8, device="cpu")
    w, n, e, s = np.asarray([tile["bounds"] for tile in tiles]).T
    BOUNDS = wp.vec4(w.min() - 12_000, n.min() - 12_000, e.max() + 12_000, s.max() + 12_000)


def weather_at(stamp, cloud_file=None, weather_file=INPUTS / "jma-msm.npz"):
    coefficients = forcing(read_jma(weather_file, stamp), stamp)
    if cloud_file is not None:
        candidates = [cloud_file]
    else:
        backups = [path for path in (INPUTS / "clouds").glob("*.bin")
                   if path.stem.isdecimal() and 0 <= stamp - int(path.stem) <= 4200]
        candidates = [INPUTS / "cloud.bin", *sorted(backups, reverse=True)]
    for candidate in candidates:
        try:
            cloud, observed = read_cloud(candidate)
        except (OSError, ValueError):
            continue
        if 0 <= stamp - observed <= 4200:
            return coefficients, cloud
    return coefficients, None


def regional_wind(stamp, coefficients, raw_weather):
    sample = interpolate_jma(read_jma(raw_weather, stamp), stamp)
    solution = project_regional(sample, spacing_m=FORCING_STEP)
    coefficients[..., 4] = solution.vertical_m_s
    return {"method": "regional-terrain-following-pressure-projection", "horizontal_cell_m": FORCING_STEP,
            "vertical_cell_m": 25, "layers": 24, "height_m": 10, "thermal_buoyancy": False,
            "divergence_rms_before_s-1": solution.initial_divergence_rms,
            "divergence_rms_after_s-1": solution.final_divergence_rms}


def prepare(stamp, tile_size, coefficients, cloud, lanes=1):
    global SKY, WIND, ATMOS, OUTPUT
    SKY = wp.array(np.ascontiguousarray(coefficients[..., :4]), dtype=wp.vec4, device="cpu")
    WIND = wp.array(np.ascontiguousarray(coefficients[..., 4]), dtype=float, device="cpu")
    ATMOS = Atmosphere()
    ATMOS.shadows = 1
    grid = Grid()
    if cloud:
        pixels, header = decode_clouds(cloud)
        grid.height, grid.width = pixels.shape[:2]
        grid.west = grid.north = -header["span"] / 2
        grid.step = header["span"] / grid.width
        grid.pixels = wp.array(pixels.ravel(), dtype=wp.uint8, device="cpu")
        ATMOS.cloud_depth_max_m = header["cloud_depth_max_m"]
        age = max(0, min(1200, stamp - datetime.fromisoformat(header["observed"]).timestamp()))
        ATMOS.low_drift, ATMOS.mid_drift, ATMOS.high_drift = [wp.vec2(x * age, z * age) for x, z in header["wind"]]
    else:
        grid.pixels = wp.zeros(1, dtype=wp.uint8, device="cpu")
    ATMOS.clouds = grid
    shape = (lanes, tile_size, tile_size)
    if OUTPUT is None or OUTPUT[0].shape != shape:
        OUTPUT = tuple(np.frombuffer(mp.RawArray(code, lanes * tile_size ** 2), dtype=layer["dtype"]).reshape(shape)
                       for code, layer in zip(("B", "h", "h"), LAYERS.values(), strict=True))


def compute_rows(job):
    lane, first, last, west, north, edge, mode = job
    arrays = [wp.array(a[lane, first:last], dtype=dtype, device="cpu", copy=False)
              for a, dtype in zip(OUTPUT, (wp.uint8, wp.int16, wp.int16))]
    wp.launch(regional_cells, dim=(last - first, edge), inputs=[
        MESH.id, CLASSES, BOUNDS, ATMOS, SKY, WIND, float(FORCING_STEP),
        float(WEST), float(NORTH), float(west), float(north), 1.0, first, mode, *arrays],
        device="cpu", record_tape=False)


def evaluate(pool, workers, row, col, size):
    pool.map(compute_rows, [(0, i * size // workers, (i + 1) * size // workers,
                             WEST + col, NORTH + row, size, 4) for i in range(workers)], chunksize=1)


def write_layer(job):
    lane, index, path, row, col = job
    output = OUTPUT[index][lane]
    if CFD is not None and index == WIND_INDEX:
        CFD.apply_to(output, row, col)
    write_pack(path, output)


def batches(entries, size):
    entries = iter(entries)
    while batch := list(islice(entries, size)):
        yield batch


def pack_present(path):
    index_bytes = 8 * (dimension(TILE) ** 2 + 1)
    try:
        with path.open("rb") as source:
            first = int.from_bytes(source.read(8), "little")
            source.seek(index_bytes - 8)
            end = int.from_bytes(source.read(8), "little")
            return first == index_bytes < end == path.stat().st_size
    except FileNotFoundError:
        return False


def copy_night_pack(reference, path):
    temporary = path.with_suffix(".tmp")
    with reference.open("rb") as source, temporary.open("wb") as output:
        shutil.copyfileobj(source, output)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def write_group(pool, group, path, night_reference):
    require_space(path, concurrent_shards=len(group))
    targets = []
    tiles = []
    for row, col, name in group:
        target = path / name
        temporary = target.with_suffix(".part")
        temporary.mkdir(exist_ok=True)
        targets.append((target, temporary))
        for r, c in shard_tiles(row, col):
            packs = [(i, temporary / pack_name(r, c, layer)) for i, layer in enumerate(LAYERS)]
            incomplete = [(i, pack) for i, pack in packs if not pack_present(pack)]
            if night_reference is not None:
                for i, pack in incomplete:
                    if i != WIND_INDEX:
                        copy_night_pack(night_reference / name / pack.name, pack)
                incomplete = [(i, pack) for i, pack in incomplete if i == WIND_INDEX]
            if incomplete:
                tiles.append((r, c, incomplete))
    mode = 2 if night_reference is not None else 4
    for batch in batches(tiles, BATCH_TILES):
        pool.map(compute_rows, [(lane, first, min(first + BLOCK, TILE), WEST + col, NORTH + row, TILE, mode)
                                for lane, (row, col, _) in enumerate(batch) for first in range(0, TILE, BLOCK)],
                 chunksize=1)
        pool.map(write_layer, [(lane, index, file, row, col) for lane, (row, col, packs) in enumerate(batch)
                               for index, file in packs], chunksize=1)
    for target, temporary in targets:
        sync_directory(temporary)
        temporary.replace(target)
    sync_directory(path)
    return len(tiles)


def frame(stamp, workers, destination=FRAMES, cloud_file=None, archived_weather=None,
          night_reference=None, stop_at=None, cfd_workers=0, cfd_offload_bucket=None,
          cfd_offload_patches=DEFAULT_PATCHES):
    global CFD
    path = destination / name_at(stamp)
    path.mkdir(parents=True, exist_ok=True)
    if (path / "index.json").is_file():
        return
    started = path / "started_at"
    if not started.is_file():
        temporary = started.with_suffix(".part")
        temporary.write_text(str(time.time()))
        temporary.replace(started)
    start = float(started.read_text())
    run_cfd = cfd_workers and not any(path.glob("y*-x*"))
    raw_weather = path / "cfd-jma.npz"
    background = {"method": "jma-msm-diagnostic", "height_m": 10}
    if archived_weather is None:
        frozen = path / "weather.npz"
        if not frozen.is_file():
            source = INPUTS / "jma-msm.npz"
            if run_cfd:
                source = freeze_jma(source, raw_weather, stamp)
            forcing_data, observation = weather_at(stamp, cloud_file, source)
            if run_cfd:
                background = regional_wind(stamp, forcing_data, source)
            temporary = frozen.with_suffix(".part")
            with temporary.open("wb") as file:
                np.savez(file, forcing=forcing_data, cloud=np.frombuffer(observation or b"", dtype="u1"),
                         wind_model=json.dumps(background))
            temporary.replace(frozen)
        with np.load(frozen) as data:
            weather, cloud = data["forcing"], data["cloud"].tobytes() or None
            if "wind_model" in data:
                background = json.loads(data["wind_model"].item())
    else:
        weather, cloud = archived_weather
    overlay_path = path / "cfd-wind.npz"
    CFD = None
    wind_model = background
    if overlay_path.is_file():
        CFD = WindOverlay.load(overlay_path)
    elif run_cfd:
        began = time.monotonic()
        source = raw_weather if raw_weather.is_file() else INPUTS / "jma-msm.npz"
        CFD = make_overlay(source, stamp, workers=cfd_workers, cache=INPUTS / "cfd-roofs",
                           offload_bucket=cfd_offload_bucket, offload_patches=cfd_offload_patches)
        CFD.save(overlay_path)
        print(f"CFD {path.name} {len(CFD.wind)}/{CFD.planned} patches seconds={time.monotonic()-began:.2f}",
              flush=True)
    if CFD is not None:
        wind_model = {"method": "nested-finite-volume-pressure-projection", "cell_m": 8, "height_m": 10,
                      "planned": CFD.planned, "solved": len(CFD.wind), "failed": len(CFD.failed),
                      "outside": background["method"], "background": background, "thermal_buoyancy": False}
    prepare(stamp, TILE, weather, cloud, BATCH_TILES)
    pending = [(row, col, name) for row, col, name in shards() if not (path / name).is_dir()]
    with mp.get_context("fork").Pool(workers) as pool:
        for group in batches(pending, SHARD_GROUP):
            if stop_at is not None and time.time() >= stop_at:
                return
            if destination == FRAMES and stamp < oldest_slot(current_slot() - INTERVAL):
                return
            t0 = time.monotonic()
            tiles = write_group(pool, group, path, night_reference)
            print(f"SHARDS {path.name} {' '.join(name for _, _, name in group)} tiles={tiles} "
                  f"seconds={time.monotonic()-t0:.2f}", flush=True)
    elapsed = time.time() - start
    origin = "ec2-cpu-replay" if archived_weather is not None else "ec2-cpu-warp"
    write_index(path, stamp, origin, elapsed, bool(cloud), night_reference, wind_model)
    (path / "weather.npz").unlink(missing_ok=True)
    overlay_path.unlink(missing_ok=True)
    raw_weather.unlink(missing_ok=True)
    started.unlink()
    print(f"COMPUTED {utc(stamp).isoformat()} seconds={elapsed:.2f} cloud={bool(cloud)}", flush=True)


def freeze_jma(source, target, stamp):
    if target.is_file():
        try:
            read_jma(target, stamp)
            return target
        except (OSError, ValueError):
            target.unlink()
    temporary = target.with_suffix(".part")
    try:
        shutil.copyfile(source, temporary)
        read_jma(temporary, stamp)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target



def replay(directory, workers):
    inputs = sorted(directory.glob("*.npz"))
    if not inputs:
        raise ValueError(f"No replay weather inputs in {directory}")
    stamps = [time_of(path.stem) for path in inputs]
    if stamps != list(range(oldest_slot(stamps[-1]), stamps[-1] + INTERVAL, INTERVAL)):
        raise ValueError("Replay requires exactly 48 consecutive 30-minute input snapshots")
    destination = Path("validation") / f"replay-{name_at(stamps[-1])}"
    destination.mkdir(parents=True, exist_ok=True)
    pending = []
    night_reference = None
    for stamp, path in zip(stamps, inputs, strict=True):
        folder = destination / name_at(stamp)
        with np.load(path) as data:
            sun = data["forcing"][..., 1]
        if not (folder / "index.json").is_file():
            pending.append((stamp, path, float(np.mean(sun)), bool(np.max(sun) <= 0)))
        elif night_reference is None and np.max(sun) <= 0:
            night_reference = folder
    if pending:
        # Finish any interrupted slot, then measure an actual daylight slot early.
        peak = max(pending, key=lambda entry: entry[2])[0]
        pending.sort(key=lambda entry: (not (destination / name_at(entry[0])).exists(), entry[0] != peak))
    for stamp, path, _, night in pending:
        with np.load(path) as data:
            archived_weather = data["forcing"], data["cloud"].tobytes() or None
        frame(stamp, workers, destination, archived_weather=archived_weather,
              night_reference=night_reference if night else None)
        if night and night_reference is None:
            night_reference = destination / name_at(stamp)
        result = save_audit(destination, stamps[-1])
        print("CAPACITY " + json.dumps({k: v for k, v in result.items() if k != "slots_missing"}), flush=True)
    if not pending:
        save_audit(destination, stamps[-1])


def benchmark(stamp, workers, edge, cloud_file):
    weather, cloud = weather_at(stamp, cloud_file)
    prepare(stamp, edge, weather, cloud)
    row, col = 167_000, 177_000
    destination = Path("validation") / name_at(stamp) / "zstd256-sample"
    destination.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    with mp.get_context("fork").Pool(workers) as pool:
        evaluate(pool, workers, row, col, edge)
    computed = time.monotonic()
    with ThreadPoolExecutor(3) as compression:
        for task in [compression.submit(write_layer, (0, i, destination / pack_name(row, col, layer), row, col))
                     for i, layer in enumerate(LAYERS)]:
            task.result()
    sync_directory(destination)
    written = time.monotonic()
    compressed_size = 0
    decoder = zstd.ZstdDecompressor()
    for layer, lanes in zip(LAYERS, OUTPUT, strict=True):
        array = lanes[0]
        path = destination / pack_name(row, col, layer)
        compressed_size += path.stat().st_size
        with path.open("rb") as source:
            for y in range(0, edge, BLOCK):
                for x in range(0, edge, BLOCK):
                    actual = read_block(source.fileno(), decoder, y // BLOCK, x // BLOCK, array.dtype, edge)
                    if not np.array_equal(actual, array[y:y + BLOCK, x:x + BLOCK]):
                        raise ValueError(f"Zstandard block read-back failed: {path} ({y}, {x})")
    print(json.dumps(dict(stamp=utc(stamp).isoformat(), path=str(destination), workers=workers,
                          cells=edge ** 2, cloud=bool(cloud), compute_s=round(computed-start, 3),
                          write_s=round(written-computed, 3), bytes=compressed_size)), flush=True)


def repair_history(now, workers):
    deadline = now + INTERVAL - 15
    for stamp in range(now - INTERVAL, oldest_slot(now) - INTERVAL, -INTERVAL):
        if time.time() >= deadline:
            return
        if (FRAMES / name_at(stamp) / "index.json").is_file():
            continue
        try:
            with slot_lock(stamp, blocking=False):
                if not restore_replay(stamp):
                    frame(stamp, workers, stop_at=deadline)
            return
        except BlockingIOError:
            continue
        except (OSError, ValueError) as error:
            print(f"BACKFILL WAIT {utc(stamp).isoformat()} {error}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=64)
    parser.add_argument("--cfd-workers", type=int, default=int(os.environ.get("TOKYO_CFD_WORKERS", "0")))
    parser.add_argument("--cfd-offload-bucket", default=os.environ.get("TOKYO_CFD_OFFLOAD_BUCKET"))
    parser.add_argument("--cfd-offload-patches", type=int,
                        default=os.environ.get("TOKYO_CFD_OFFLOAD_PATCHES", DEFAULT_PATCHES))
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--bench-size", type=int, default=TILE)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--stamp")
    parser.add_argument("--validation", action="store_true")
    parser.add_argument("--cloud", type=Path)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    if not 1 <= args.workers <= args.bench_size <= TILE:
        parser.error("Invalid benchmark size or worker count")
    if not 0 <= args.cfd_workers <= args.workers:
        parser.error("CFD worker count must be between zero and --workers")
    if args.replay and (args.once or args.benchmark or args.cloud):
        parser.error("--replay uses a directory of complete historical inputs")
    if args.cfd_offload_bucket and (not args.cfd_workers or not BUCKET.fullmatch(args.cfd_offload_bucket)
                                    or not 1 <= args.cfd_offload_patches <= MAX_PATCHES):
        parser.error("CFD offload requires a bucket, enabled CFD, and a valid patch count")
    cfd_options = {"cfd_workers": args.cfd_workers, "cfd_offload_bucket": args.cfd_offload_bucket,
                   "cfd_offload_patches": args.cfd_offload_patches}
    if args.validation and not args.once:
        parser.error("--validation requires --once")
    if args.stamp and not (args.once or args.benchmark):
        parser.error("--stamp requires --once or --benchmark")
    stamp = int(datetime.fromisoformat(args.stamp).timestamp()) if args.stamp else current_slot()
    if stamp != current_slot(stamp) and not args.benchmark:
        parser.error("Snapshot timestamps must align to the 30-minute UTC interval")
    for path in (INPUTS, FRAMES):
        path.mkdir(parents=True, exist_ok=True)
    wp.init()
    wp.load_module("regional_kernel", device="cpu")
    init_geometry()
    if args.replay:
        replay(args.replay, args.workers)
        return
    if args.benchmark:
        benchmark(stamp, args.workers, args.bench_size, args.cloud)
        return
    if args.once:
        if args.validation:
            frame(stamp, args.workers, Path("validation"), args.cloud, **cfd_options)
        else:
            with slot_lock(stamp):
                frame(stamp, args.workers, cloud_file=args.cloud, **cfd_options)
        return
    while True:
        stamp = current_slot()
        retain(stamp)
        try:
            with slot_lock(stamp):
                completed = (FRAMES / name_at(stamp) / "index.json").is_file()
                frame(stamp, args.workers, **cfd_options)
                if not completed and (FRAMES / name_at(stamp) / "index.json").is_file():
                    save_audit(FRAMES, stamp)
            repair_history(stamp, args.workers)
        except (OSError, ValueError) as error:
            print(f"WAIT {utc(stamp).isoformat()} {error}", flush=True)
            time.sleep(30)
            continue
        time.sleep(min(10, max(1, stamp + INTERVAL - time.time())))


if __name__ == "__main__":
    main()
