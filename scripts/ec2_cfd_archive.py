"""Generate nested PLATEAU CFD wind tiles and overlay them on a 1 m raster."""

import argparse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import numpy as np
import warp as wp

from ec2_cfd_offload import BUCKET, DEFAULT_PATCHES, MAX_PATCHES, offload
from ec2_cfd_patch import BLEND, CELL, CORE, HALO, MAX_STEPS, PATCH_SIZE, PLATEAU_NODATA, SIDE, solve_patch
from ec2_cfd_tile import building_heights, weather_at
from ec2_format import INTERVAL, WORLD
from mesh_scene import MESH_DIR
from regional_store import NORTH, WEST

_WORKER = None


def planned_tiles(manifest):
    """Plan only patches that intersect the measured 3-D building coverage."""
    edge = CELL * CORE
    tiles = set()
    for tile in manifest:
        west, north, east, south = tile["bounds"]
        first_row = int(np.floor((north - NORTH) / edge))
        last_row = int(np.ceil((south - NORTH) / edge))
        first_col = int(np.floor((west - WEST) / edge))
        last_col = int(np.ceil((east - WEST) / edge))
        tiles.update((r * CORE, c * CORE) for r in range(first_row, last_row)
                     for c in range(first_col, last_col)
                     if 0 <= r * edge and (r + 1) * edge <= WORLD
                     and 0 <= c * edge and (c + 1) * edge <= WORLD)
    return sorted(tiles)


def _initialize(manifest, cache, weather, stamp, steps):
    global _WORKER
    wp.config.quiet = True
    wp.init()
    _WORKER = manifest, cache, weather, stamp, steps


def _prepare_patch(task):
    manifest, cache, weather, stamp, _ = _WORKER
    row, col = task
    west, north = WEST + (col - HALO) * CELL, NORTH + (row - HALO) * CELL
    cached = cache / f"{row}-{col}.npy"
    try:
        roofs = np.load(cached, allow_pickle=False)
        if roofs.shape != (SIDE, SIDE):
            raise ValueError("Invalid cached CFD geometry dimensions")
    except FileNotFoundError:
        roofs, _ = building_heights(west, north, (SIDE, SIDE), CELL, manifest)
        with NamedTemporaryFile(dir=cache, prefix=cached.stem, suffix=".part", delete=False) as output:
            tmp = Path(output.name)
            try:
                np.save(output, roofs)
                output.flush()
                tmp.replace(cached)
            finally:
                tmp.unlink(missing_ok=True)
    if not np.any(roofs):
        return None
    wind = weather_at(weather, stamp, WEST + (col + CORE / 2) * CELL,
                      NORTH + (row + CORE / 2) * CELL)
    return roofs, wind


def _solve_patch(task):
    data = _prepare_patch(task)
    if data is None:
        return task, None, None
    return solve_patch(task, *data, _WORKER[-1])


def _solve_prepared(entry):
    task, data = entry
    return solve_patch(task, *data, _WORKER[-1])


def _compute_patches(pool, plan, bucket, limit, stamp, steps):
    if not bucket:
        return list(pool.map(_solve_patch, plan))

    # Sample across the domain and let EC2 run the rest while Lambda drains.
    count = min(limit, len(plan))
    selected = [plan[len(plan) * i // count] for i in range(count)]
    chosen = set(selected)
    prepared = {task: data for task, data in zip(
        selected, pool.map(_prepare_patch, selected), strict=True) if data is not None}
    local = [task for task in plan if task not in chosen]
    with ThreadPoolExecutor(max_workers=1) as transfer:
        remote = transfer.submit(offload, bucket, prepared, int(stamp), steps)
        outcomes = dict(zip(local, pool.map(_solve_patch, local), strict=True))
        outcomes.update(remote.result())
    pending = {task: data for task, data in prepared.items() if task not in outcomes}
    outcomes.update(zip(pending, pool.map(_solve_prepared, pending.items()), strict=True))
    print(f"CFD Lambda {len(prepared)-len(pending)}/{len(prepared)} completed, "
          f"{len(pending)} local fallback", flush=True)
    return [outcomes.get(task, (task, None, None)) for task in plan]


def make_overlay(weather, stamp, *, workers, cache, steps=10, around=None, offload_bucket=None,
                 offload_patches=DEFAULT_PATCHES):
    if offload_bucket and (not BUCKET.fullmatch(offload_bucket) or not 1 <= offload_patches <= MAX_PATCHES
                           or not 1 <= steps <= MAX_STEPS or stamp != int(stamp) or stamp % INTERVAL):
        raise ValueError("Invalid CFD offload configuration")
    manifest_path = MESH_DIR / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)["tiles"]
    plan = planned_tiles(manifest)
    if around is not None:
        row, col, extent = around
        plan = [(r, c) for r, c in plan if (r + CORE) * CELL > row and r * CELL < row + extent
                and (c + CORE) * CELL > col and c * CELL < col + extent]
    if not plan:
        raise ValueError("No PLATEAU coverage in the selected CFD domain")
    # Include mesh file metadata so a replacement cannot reuse stale roofs.
    version = sha256(manifest_bytes)
    for tile in manifest:
        source = MESH_DIR / f"{tile['id']}.bin.gz"
        stat = source.stat()
        version.update(f"{tile['id']}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    cache = Path(cache) / version.hexdigest()[:16]
    cache.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(max_workers=workers, initializer=_initialize,
                             initargs=(manifest, cache, weather, stamp, steps)) as pool:
        results, failed = [], []
        for origin, wind, diagnostic in _compute_patches(pool, plan, offload_bucket, offload_patches, stamp, steps):
            if wind is not None:
                results.append((origin, wind, diagnostic))
            elif diagnostic is not None:
                failed.append(origin)
    if not results:
        raise ValueError("No simulated CFD wind tiles")
    origins, wind, diagnostics = map(np.asarray, zip(*results, strict=True))
    return WindOverlay(origins, wind, diagnostics, failed, len(plan))


class WindOverlay:
    def __init__(self, origins, wind, diagnostics, failed=(), planned=None):
        self.origins = np.asarray(origins)
        self.wind = np.asarray(wind)
        self.diagnostics = np.asarray(diagnostics)
        self.failed = np.asarray(failed, dtype=np.int32).reshape(-1, 2)
        self.planned = len(wind) if planned is None else planned
        if (self.wind.shape != (len(wind), PATCH_SIZE, PATCH_SIZE) or self.wind.dtype != np.dtype("<i2")
                or self.origins.shape != (len(wind), 2) or self.origins.dtype.kind != "i"
                or self.diagnostics.shape != (len(wind), 2) or not np.isfinite(self.diagnostics).all()
                or self.planned < len(wind) + len(self.failed)):
            raise ValueError("Invalid CFD wind overlay arrays")
        dist = np.minimum(np.arange(PATCH_SIZE) + .5, np.arange(PATCH_SIZE, 0, -1) - .5)
        w = np.minimum(1., dist / (2 * BLEND)).astype(np.float32)
        self.weight = w[:, None] * w[None, :]

    @classmethod
    def load(cls, source):
        with np.load(source, allow_pickle=False) as data:
            if (data["cell_m"].item() != CELL or data["height_m"].item() != 10
                    or data["wind"].shape[1:] != (PATCH_SIZE, PATCH_SIZE)):
                raise ValueError("Unsupported CFD 10 m wind overlay")
            return cls(data["origins"], data["wind"], data["diagnostics"],
                       data["failed"] if "failed" in data else (),
                       data["planned"].item() if "planned" in data else None)

    def save(self, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, prefix=destination.stem, suffix=".part",
                                delete=False) as output:
            temporary = Path(output.name)
            try:
                np.savez_compressed(output, cell_m=CELL, height_m=10, origins=self.origins,
                                    wind=self.wind, diagnostics=self.diagnostics, failed=self.failed,
                                    planned=self.planned)
                output.flush()
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)

    def apply_to(self, output, row, col):
        """Blend 8 m CFD patches into a writable 1 m raster in place."""
        height, width = output.shape
        bottom, right = row + height, col + width
        y0, y1 = row // CELL, (bottom + CELL - 1) // CELL
        x0, x1 = col // CELL, (right + CELL - 1) // CELL
        hits = [(i, r, c) for i, (r, c) in enumerate(self.origins)
                if r + PATCH_SIZE > y0 and r < y1 and c + PATCH_SIZE > x0 and c < x1]
        if not hits:
            return
        shape = (y1 - y0, x1 - x0)
        numerator, weight, solid = (np.zeros(shape, dtype=np.float32) for _ in range(3))
        for i, r, c in hits:
            top, south = max(y0, r), min(y1, r + PATCH_SIZE)
            west, east = max(x0, c), min(x1, c + PATCH_SIZE)
            dst = np.s_[top-y0:south-y0, west-x0:east-x0]
            src = np.s_[top-r:south-r, west-c:east-c]
            part = self.wind[i][src]
            support = self.weight[src]
            fluid = part != PLATEAU_NODATA
            numerator[dst] += np.where(fluid, part, 0) * support
            weight[dst] += fluid * support
            solid[dst] += (~fluid) * support
        values = np.divide(numerator, weight, out=np.zeros_like(numerator), where=weight > 0)
        xs = np.arange(col, right) // CELL - x0
        # Apply without materializing a full 10 km raster of float weights.
        for start in range(0, height, 256):
            chunk = output[start:start+256]
            ys = np.arange(row + start, row + start + len(chunk)) // CELL - y0
            block = np.ix_(ys, xs)
            alpha = np.minimum(weight[block], 1.)
            available = (alpha > 0) & (chunk != PLATEAU_NODATA)
            combined = (1 - alpha) * chunk + alpha * values[block]
            chunk[available] = np.rint(combined[available]).astype("<i2")
            chunk[(solid[block] > weight[block]) & (solid[block] >= .5)] = PLATEAU_NODATA


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weather", type=Path, default=Path("inputs/jma-msm.npz"))
    parser.add_argument("--time", type=datetime.fromisoformat, required=True)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--steps", type=int, default=10)
    parser.add_argument("--offload-bucket")
    parser.add_argument("--offload-patches", type=int, default=DEFAULT_PATCHES)
    parser.add_argument("--cache", type=Path, default=Path("inputs/cfd-roofs"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--around", nargs=3, type=int, metavar=("ROW", "COL", "METERS"))
    args = parser.parse_args()
    if args.time.utcoffset() is None or args.workers < 1:
        parser.error("Require a timezone and a positive worker count")
    start = time.monotonic()
    overlay = make_overlay(args.weather, args.time.timestamp(), workers=args.workers,
                           cache=args.cache, steps=args.steps, around=args.around,
                           offload_bucket=args.offload_bucket, offload_patches=args.offload_patches)
    overlay.save(args.output)
    wind = overlay.wind[overlay.wind != PLATEAU_NODATA]
    print(json.dumps({
        "tiles": len(overlay.wind), "planned": overlay.planned, "failed": len(overlay.failed),
        "solve_cell_m": CELL, "height_m": 10, "workers": args.workers,
        "vertical_mm_s_min_max": [int(wind.min()), int(wind.max())],
        "unique_mm_s": int(np.unique(wind).size),
        "max_final_divergence_rms_s-1": float(overlay.diagnostics[:, 1].max()),
        "seconds": time.monotonic() - start,
    }), flush=True)


if __name__ == "__main__":
    main()
