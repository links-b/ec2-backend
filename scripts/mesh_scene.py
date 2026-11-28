"""Share PLATEAU mesh and material decoding between the live and archive renderers."""
import gzip
from pathlib import Path
import struct

import numpy as np
import warp as wp

MESH_DIR = Path("public/plateau")


def load_geometry(tiles, overview=False):
    vertices, indices, categories = [], [], []
    count = 0
    suffix = "-overview" if overview else ""
    for item in tiles:
        west, north, _, _ = item["bounds"]
        base = MESH_DIR / (item["id"] + suffix)
        with gzip.open(base.with_suffix(".bin.gz"), "rb") as source:
            raw = source.read()
        magic, nv, ni = struct.unpack_from("<4sII", raw)
        if magic != b"PLT1":
            raise ValueError("Bad PLATEAU tile")
        points = np.frombuffer(raw, "<f4", nv * 3, 12).reshape(-1, 3).copy()
        points[:, 0] += west
        points[:, 2] += north
        faces = np.frombuffer(raw, "<i4", ni, 12 + nv * 12)
        try:
            with gzip.open(base.with_suffix(".mat.gz"), "rb") as material:
                classes = np.frombuffer(material.read(), "u1")
        except FileNotFoundError:
            classes = np.zeros(ni // 3, dtype="u1")
        if len(classes) != ni // 3:
            raise ValueError(f"Material sidecar does not match tile {item['id']}")
        categories.append(classes)
        vertices.append(points)
        indices.append(faces + count)
        count += nv
    return tuple(np.concatenate(parts) for parts in (vertices, indices, categories))


def upload_geometry(geometry, stream):
    positions, triangles, classes = geometry
    with wp.ScopedStream(stream, sync_enter=False):
        points = wp.array(positions, dtype=wp.vec3, device=stream.device)
        faces = wp.array(triangles, dtype=wp.int32, device=stream.device)
        mesh = wp.Mesh(points=points, indices=faces, bvh_constructor="lbvh")
        return mesh, wp.array(classes, dtype=wp.uint8, device=stream.device)
