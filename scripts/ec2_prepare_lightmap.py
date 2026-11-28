#!/usr/bin/env python3
"""Prepare static GLB geometry and texel sampling buffers for a PLATEAU lightmap."""

import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
import struct

import numpy as np

from ec2_geo import LOCAL_CRS, project, unproject
from ec2_prepare_map_data import padded


TEXTURE_COORDINATE = "TEXCOORD_1"
GROUND_Y = -.4
PADDING = 4


def source_mesh(source, key):
    with gzip.open(source / f"{key}.bin.gz", "rb") as compressed:
        raw = compressed.read()
    magic, nv, ni = struct.unpack_from("<4sII", raw)
    if magic != b"PLT1" or not (nv and ni) or ni % 3 or len(raw) != 12 + nv * 12 + ni * 4:
        raise ValueError(f"Invalid PLT1 mesh: {key}")
    points = np.frombuffer(raw, dtype="<f4", count=nv * 3, offset=12).reshape(-1, 3)
    triangles = np.frombuffer(raw, dtype="<u4", count=ni, offset=12 + nv * 12).reshape(-1, 3)
    with gzip.open(source / f"{key}.mat.gz", "rb") as sidecar:
        material = np.frombuffer(sidecar.read(), dtype="u1")
    if material.size != len(triangles) or not np.isfinite(points).all() or triangles.max() >= len(points):
        raise ValueError(f"Invalid positions, indices or materials: {key}")
    return points, triangles, material


def atlas_mesh(points, triangles, resolution):
    # This preprocessor is run offline, with the pinned xatlas wheel available.
    import xatlas

    atlas = xatlas.Atlas()
    atlas.add_mesh(points, triangles)
    pack = xatlas.PackOptions()
    pack.resolution = resolution
    pack.padding = PADDING
    pack.bilinear = True
    atlas.generate(pack_options=pack)
    mapping, faces, uv = atlas[0]
    if atlas.atlas_count != 1:
        raise ValueError("Building atlas requires one texture page")
    if not np.array_equal(mapping[faces], triangles):
        raise ValueError("Charted triangles do not correspond to source material order")
    return points[mapping], faces, uv, (atlas.height, atlas.width)


def glb(points, triangles, uv):
    values = (np.asarray(points, dtype="<f4"), np.asarray(uv, dtype="<f4"),
              np.asarray(triangles.ravel(), dtype="<u4"))
    parts = [value.tobytes() for value in values]
    views, offset = [], 0
    for part, target in zip(parts, (34962, 34962, 34963), strict=True):
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(part), "target": target})
        offset += len(part)
    accessors = []
    for index, (value, component, shape) in enumerate(zip(values, (5126, 5126, 5125),
                                                          ("VEC3", "VEC2", "SCALAR"), strict=True)):
        accessors.append({"bufferView": index, "componentType": component, "count": len(value),
                          "type": shape, "min": np.atleast_1d(value.min(axis=0)).tolist(),
                          "max": np.atleast_1d(value.max(axis=0)).tolist()})
    metadata = {"asset": {"version": "2.0", "generator": "Tokyo Regional API"},
                "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1, TEXTURE_COORDINATE: 1},
                                             "indices": 2}]}],
                "bufferViews": views, "accessors": accessors, "buffers": [{"byteLength": offset}]}
    header = padded(json.dumps(metadata, separators=(",", ":")).encode(), b" ")
    size = 12 + 8 + len(header) + 8 + offset
    return b"".join((struct.pack("<4sII", b"glTF", 2, size), struct.pack("<I4s", len(header), b"JSON"), header,
                    struct.pack("<I4s", offset, b"BIN\0"), *parts))


def building_texels(local_points, triangles, uv, materials, shape, origin):
    height, width = shape
    world = local_points + np.asarray([origin[0], 0, origin[1]], dtype=np.float32)
    uv_pixels = uv * np.asarray([width, height], dtype=np.float32)
    position = np.zeros((height, width, 3), dtype=np.float32)
    normal = np.zeros_like(position)
    material = np.zeros(shape, dtype=np.uint8)
    valid = np.zeros(shape, dtype=bool)
    for face, kind in zip(triangles, materials, strict=True):
        points = world[face]
        a, b, c = uv_pixels[face]
        ab, ac = b - a, c - a
        determinant = ab[0] * ac[1] - ab[1] * ac[0]
        flat_normal = np.cross(points[1] - points[0], points[2] - points[0])
        normal_length = np.linalg.norm(flat_normal)
        if abs(determinant) < 1e-8 or normal_length < 1e-8:
            continue
        lower = np.maximum(0, np.ceil(np.minimum(np.minimum(a, b), c) - .5).astype(int))
        upper = np.minimum([width, height], np.floor(np.maximum(np.maximum(a, b), c) - .5).astype(int) + 1)
        if np.any(lower >= upper):
            continue
        slices = np.s_[lower[1]:upper[1], lower[0]:upper[0]]
        dx = np.arange(lower[0], upper[0], dtype=np.float32)[None, :] + .5 - a[0]
        dy = np.arange(lower[1], upper[1], dtype=np.float32)[:, None] + .5 - a[1]
        weight_b = (dx * ac[1] - dy * ac[0]) / determinant
        weight_c = (ab[0] * dy - ab[1] * dx) / determinant
        hit = (weight_b >= -1e-5) & (weight_c >= -1e-5) & (weight_b + weight_c <= 1.00001)
        # Adjacent faces can share an exact edge pixel. Keep whichever arrived first.
        hit &= ~valid[slices]
        position[slices][hit] = (points[0] + weight_b[hit, None] * (points[1] - points[0])
                                + weight_c[hit, None] * (points[2] - points[0]))
        normal[slices][hit] = flat_normal / normal_length
        material[slices][hit] = kind
        valid[slices] |= hit
    if not valid.any():
        raise ValueError("No atlas texels intersect building surfaces")
    return position, normal, material, valid


def ground_cell(tile):
    # JIS X 0410 third-level cell, 30 arcseconds north × 45 arcseconds east.
    south = int(tile[:2]) * (2 / 3) + int(tile[4]) / 12 + int(tile[6]) / 120
    west = int(tile[2:4]) + 100 + int(tile[5]) / 8 + int(tile[7]) / 80
    # Compute each edge on the common integer arcsecond lattice so adjacent cells meet exactly.
    east = (round(west * 3600) + 45) / 3600
    north = (round(south * 3600) + 30) / 3600
    southwest = (round(west * 3600) / 3600, round(south * 3600) / 3600)
    w, s = project(*southwest)
    e, n = project(east, north)
    return [w, n, e, s], [*southwest, east, north]


def ground_geometry(bounds, origin, resolution):
    west, north, east, south = bounds
    width, depth = east - west, south - north
    x, z = west - origin[0], north - origin[1]
    points = np.asarray([[x, GROUND_Y, z], [x + width, GROUND_Y, z],
                         [x + width, GROUND_Y, z + depth], [x, GROUND_Y, z + depth]], dtype=np.float32)
    faces = np.asarray([[0, 2, 1], [0, 3, 2]], dtype=np.uint32)
    uv = np.asarray([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=np.float32)
    step = (np.arange(resolution, dtype=np.float32) + .5) / resolution
    position = np.empty((resolution, resolution, 3), dtype=np.float32)
    position[:, :, 0] = west + step[None, :] * width
    position[:, :, 1] = GROUND_Y
    position[:, :, 2] = north + step[:, None] * depth
    normal = np.broadcast_to(np.asarray([0, 1, 0], dtype=np.float32), position.shape)
    material = np.zeros(position.shape[:2], dtype=np.uint8)
    valid = np.ones_like(material, dtype=bool)
    return glb(points, faces, uv), (position, normal, material, valid)


def write_buffer(path, array_groups, bounds, tile, atlas):
    names = ("position", "normal", "material", "valid")
    arrays = {f"{surface}_{name}": values
              for surface, group in array_groups.items() for name, values in zip(names, group, strict=True)}
    np.savez_compressed(path, ground_bounds=np.asarray(bounds), tile=tile, atlas=atlas, **arrays)


def prepare(source, tile, destination, building_resolution, ground_resolution, lod):
    manifest = json.loads((source / "manifest.json").read_bytes())
    entry = next((item for item in manifest["tiles"] if item["id"] == tile), None)
    if entry is None:
        raise ValueError(f"PLATEAU tile is unavailable: {tile}")
    west, north, east, south = entry["bounds"]
    building_bounds = [*unproject(west, south), *unproject(east, north)]
    origin = [west, north]
    ground_bounds, ground_wgs84 = ground_cell(tile)
    bounds = [min(*pair) if axis < 2 else max(*pair)
              for axis, pair in enumerate(zip(building_bounds, ground_wgs84, strict=True))]
    key = tile if lod == "full" else f"{tile}-overview"
    points, triangles, material = source_mesh(source, key)
    local_points, local_faces, uv, shape = atlas_mesh(points, triangles, building_resolution)
    building = glb(local_points, local_faces, uv)
    building_buffer = building_texels(local_points, local_faces, uv, material, shape, origin)
    ground, ground_buffer = ground_geometry(ground_bounds, origin, ground_resolution)
    atlas = sha256(building + ground).hexdigest()
    destination.mkdir(parents=True, exist_ok=True)
    write_buffer(destination / "texels.npz", {"building": building_buffer, "ground": ground_buffer},
                 ground_bounds, tile, atlas)
    (destination / "building.glb.gz").write_bytes(gzip.compress(building, compresslevel=3, mtime=0))
    (destination / "ground.glb.gz").write_bytes(gzip.compress(ground, compresslevel=3, mtime=0))
    document = {"tile": tile, "atlas": atlas, "bounds": bounds,
                "world_crs": LOCAL_CRS, "origin_world_m": origin, "axes": ["east", "up", "south"],
                "source_lod": "LOD1", "mesh_detail": lod, "texcoord": TEXTURE_COORDINATE,
                "surfaces": {"building": {"width": shape[1], "height": shape[0], "bounds": building_bounds,
                                          "valid_texels": int(building_buffer[3].sum())},
                             "ground": {"width": ground_resolution, "height": ground_resolution,
                                        "bounds": ground_wgs84,
                                        "valid_texels": ground_resolution**2}}}
    (destination / "atlas.json").write_text(json.dumps(document, separators=(",", ":")) + "\n")
    print(json.dumps(document, separators=(",", ":")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("public/plateau"))
    parser.add_argument("--tile", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--building-resolution", type=int, default=1024)
    parser.add_argument("--ground-resolution", type=int, default=256)
    parser.add_argument("--lod", choices=("full", "overview"), default="full")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]{8}", args.tile) or not (32 <= args.building_resolution <= 4096
                                                       and 32 <= args.ground_resolution <= 1024):
        parser.error("invalid tile or atlas resolution")
    prepare(args.source, args.tile, args.output, args.building_resolution, args.ground_resolution, args.lod)


if __name__ == "__main__":
    main()
