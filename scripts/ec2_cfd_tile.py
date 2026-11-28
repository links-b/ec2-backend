"""Rasterize PLATEAU roofs and run a CPU CFD tile against archived wind inputs."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import time

import numpy as np
import warp as wp

from ec2_cfd import solve
from mesh_scene import MESH_DIR, load_geometry
from regional_store import FORCING_STEP, NORTH, WEST


@wp.kernel
def rasterize_roofs(roof: wp.array2d(dtype=float), mesh: wp.uint64, west: float, north: float, cell: float):
    row, col = wp.tid()
    point = wp.vec3(west + (float(col) + .5) * cell, 900., north + (float(row) + .5) * cell)
    hit = wp.mesh_query_ray(mesh, point, wp.vec3(0., -1., 0.), 900.)
    if hit.result:
        roof[row, col] = wp.max(0., 900. - hit.t)


def weather_at(archive, stamp, x, z):
    with np.load(archive) as data:
        stamps = data["stamps"]
        if len(stamps) < 2 or not stamps[0] <= stamp <= stamps[-1]:
            raise ValueError("CFD weather time is outside the archive")
        right = min(np.searchsorted(stamps, stamp, side="right"), len(stamps) - 1)
        left = right - 1
        f = (stamp - stamps[left]) / (stamps[right] - stamps[left])
        values = data["data"]
        field = (1 - f) * values[left, ..., 1:4] + f * values[right, ..., 1:4]
    xx, zz = (x - WEST) / FORCING_STEP, (z - NORTH) / FORCING_STEP
    if not (0 <= xx <= field.shape[1] - 1 and 0 <= zz <= field.shape[0] - 1):
        raise ValueError("CFD tile is outside the weather domain")
    col, row = min(int(xx), field.shape[1] - 2), min(int(zz), field.shape[0] - 2)
    dx, dz = xx - col, zz - row
    a = (1 - dx) * field[row, col] + dx * field[row, col + 1]
    b = (1 - dx) * field[row + 1, col] + dx * field[row + 1, col + 1]
    return tuple(map(float, (1 - dz) * a + dz * b))


def building_heights(west, north, shape, cell, manifest=None):
    tiles = manifest if manifest is not None else json.loads((MESH_DIR / "manifest.json").read_text())["tiles"]
    east, south = west + shape[1] * cell, north + shape[0] * cell
    present = [tile for tile in tiles if tile["bounds"][2] > west and tile["bounds"][0] < east
               and tile["bounds"][3] > north and tile["bounds"][1] < south]
    if not present:
        return np.zeros(shape, dtype=np.float32), 0
    points, triangles, _ = load_geometry(present)
    if not len(triangles):
        return np.zeros(shape, dtype=np.float32), len(present)
    position = wp.array(points, dtype=wp.vec3, device="cpu")
    faces = wp.array(triangles, dtype=wp.int32, device="cpu")
    mesh = wp.Mesh(points=position, indices=faces)
    roof = wp.zeros(shape, dtype=float, device="cpu")
    wp.launch(rasterize_roofs, dim=shape, inputs=[roof, mesh.id, west, north, cell],
              device="cpu", record_tape=False)
    return roof.numpy(), len(present)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weather", type=Path, default=Path("inputs/jma-msm.npz"))
    parser.add_argument("--time", type=datetime.fromisoformat, required=True)
    parser.add_argument("--west", type=float, default=-512)
    parser.add_argument("--north", type=float, default=-512)
    parser.add_argument("--cells", type=int, default=128)
    parser.add_argument("--spacing", type=float, default=8)
    parser.add_argument("--layers", type=int, default=24)
    parser.add_argument("--steps", type=int, default=10)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.time.utcoffset() is None or args.spacing <= 0 or args.cells < 3:
        parser.error("Require a timezone, positive spacing and at least three cells per side")
    start = time.monotonic()
    wp.init()
    roofs, count = building_heights(args.west, args.north, (args.cells, args.cells), args.spacing)
    east, south, vertical = weather_at(args.weather, args.time.timestamp(),
                                       args.west + args.cells * args.spacing / 2,
                                       args.north + args.cells * args.spacing / 2)
    middle = time.monotonic()
    result = solve(roofs, east, south, background_vertical=vertical, cell_m=args.spacing,
                   layers=args.layers, steps=args.steps)
    values = result.vertical_mm_s
    valid = values[values != -32768]
    print(json.dumps({
        "building_source_tiles": count, "roof_cells": int(np.count_nonzero(roofs)),
        "inflow_east_south_up_m_s": [east, south, vertical],
        "min_p50_max_mm_s": np.quantile(valid, [0, .5, 1]).tolist(),
        "unique_mm_s": int(np.unique(valid).size), "masked": int((values == -32768).sum()),
        "initial_divergence_rms_s-1": result.initial_divergence_rms,
        "final_divergence_rms_s-1": result.final_divergence_rms,
        "pressure_iterations": result.pressure_iterations, "steps": result.steps,
        "prepare_seconds": middle - start, "solve_seconds": time.monotonic() - middle,
    }), flush=True)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(args.output, vertical_mm_s=values, roofs_m=roofs, west=args.west,
                           north=args.north, cell_m=args.spacing)


if __name__ == "__main__":
    main()
