#!/usr/bin/env python3
"""Package GI beauty lightmaps as Apple-native ASTC KTX2 and standard PNG."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from functools import lru_cache
import gzip
from hashlib import sha256
from itertools import islice
import json
from math import sqrt
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory
from zlib import compress, crc32

import numpy as np

from ec2_format import INTERVAL, name_at
from ec2_map_data import MAX_ASSET_BYTES
from ec2_prepare_lightmap import PADDING, TEXTURE_COORDINATE


SURFACES = ("building", "ground")
KTX_MAGIC = b"\xabKTX 20\xbb\r\n\x1a\n"
VK_ASTC_6X6_SRGB = 166
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MIP_LEVELS = 3


def linear_appearance(linear, coverage):
    if linear.ndim != 3 or linear.shape[-1] != 3 or coverage.shape != linear.shape[:2]:
        raise ValueError("Invalid lightmap surface or coverage dimensions")
    pixels = np.array(linear, dtype=np.float32, copy=True)
    if not np.isfinite(pixels[coverage]).all():
        raise ValueError("Non-finite baked GI")
    valid = coverage.copy()
    pixels[~valid] = 0
    # Atlas charts are separated by padding. Extend edges before the GPU sampler blends.
    for _ in range(PADDING):
        before = valid.copy()
        for dest, src in ((np.s_[1:, :], np.s_[:-1, :]), (np.s_[:-1, :], np.s_[1:, :]),
                          (np.s_[:, 1:], np.s_[:, :-1]), (np.s_[:, :-1], np.s_[:, 1:])):
            add = ~valid[dest] & before[src]
            pixels[dest][add] = pixels[src][add]
            valid[dest] |= add
    pixels = np.maximum(pixels, 0)
    return pixels / (1 + pixels)


def srgb_pixels(linear):
    srgb = np.where(linear <= .0031308, 12.92 * linear, 1.055 * np.power(linear, 1 / 2.4) - .055)
    return np.ascontiguousarray(np.rint(255 * srgb).astype(np.uint8))


def dilated_lighting(linear, coverage):
    return srgb_pixels(linear_appearance(linear, coverage))


def box_axis(pixels, axis, size):
    values = np.moveaxis(pixels, axis, 0)
    if len(values) == size:
        return pixels
    # Integrate pixel overlap over uniformly spaced edges of the entire original image.
    # This keeps UVs registered even when an atlas dimension is odd.
    prefix = np.empty((len(values) + 1, *values.shape[1:]), dtype=np.float32)
    prefix[0] = 0.
    np.cumsum(values, axis=0, out=prefix[1:])
    edges = np.linspace(0, len(values), size + 1)
    offsets = edges.astype(np.intp)
    fractions = (edges - offsets).astype(np.float32)[:, None, None]
    integral = prefix[offsets] + fractions * values[np.minimum(offsets, len(values) - 1)]
    return np.moveaxis(np.diff(integral, axis=0) * (size / len(values)), 0, axis)


def resized_appearance(pixels, width, height):
    return np.clip(box_axis(box_axis(pixels, 1, width), 0, height), 0, 1)


def fitting_texture(width, height, encode, limit):
    while True:
        body = encode(width, height)
        if not body:
            raise ValueError("Encoder produced an empty lightmap texture")
        if len(body) <= limit:
            return body, width, height
        if width == height == 1:
            raise ValueError("Minimum-size lightmap texture exceeds response limit")
        scale = min(.90, .95 * sqrt(limit / len(body)))
        width, height = max(1, int(width * scale)), max(1, int(height * scale))


def png_chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc32(kind + payload))


def png(pixels):
    height, width, channels = pixels.shape
    if channels != 3 or pixels.dtype != np.uint8:
        raise ValueError("PNG lightmaps require 8-bit RGB")
    # PNG filter Sub encodes per-channel deltas to retain compression on smooth irradiance.
    rows = np.empty((height, 1 + width * 3), dtype=np.uint8)
    rows[:, 0] = 1
    rows[:, 1:4] = pixels[:, 0, :]
    rows[:, 4:] = (pixels[:, 1:, :] - pixels[:, :-1, :]).reshape(height, -1)
    return b"".join((PNG_MAGIC, png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)),
                    png_chunk(b"sRGB", b"\0"), png_chunk(b"IDAT", compress(rows, 6)), png_chunk(b"IEND", b"")))


def mip_count(width, height):
    return min(MIP_LEVELS, max(width, height).bit_length())


def ktx2(encoder, source, destination, threads, width, height):
    levels = mip_count(width, height)
    mipmaps = ["--generate-mipmap", "--levels", str(levels), "--mipmap-filter", "box"] if levels > 1 else []
    subprocess.run([str(encoder), "create", "--format", "ASTC_6x6_SRGB_BLOCK", *mipmaps,
                    "--astc-quality", "fast", "--assign-tf", "srgb", "--zstd", "6",
                    "--threads", str(threads), str(source), str(destination)], check=True, timeout=300)
    payload = destination.read_bytes()
    if not payload.startswith(KTX_MAGIC):
        raise ValueError("KTX2 encoder produced an invalid signature")
    vk, _, w, h, _, _, _, mips, supercompression = struct.unpack_from("<9I", payload, len(KTX_MAGIC))
    if (vk, w, h, mips, supercompression) != (VK_ASTC_6X6_SRGB, width, height, levels, 2):
        raise ValueError("Encoder produced unexpected KTX2 shape, format or supercompression")
    return payload


def known_tile(meta):
    tile, atlas = meta["tile"], meta["atlas"]
    if not re.fullmatch(r"[0-9]{8}", tile) or not re.fullmatch(r"[0-9a-f]{64}", atlas):
        raise ValueError("Invalid lightmap tile or atlas digest")
    return tile, atlas


def package_geometry(atlases, root):
    target = root / "geometry.sqlite3"
    temporary = target.with_suffix(".part")
    temporary.unlink(missing_ok=True)
    entries = {}
    with closing(sqlite3.connect(temporary)) as db:
        db.execute("CREATE TABLE atlases (tile TEXT, atlas TEXT, metadata TEXT NOT NULL, "
                   "PRIMARY KEY(tile,atlas)) WITHOUT ROWID")
        db.execute("CREATE TABLE meshes (tile TEXT, atlas TEXT, surface TEXT, body BLOB NOT NULL, etag TEXT NOT NULL,"
                   " PRIMARY KEY(tile,atlas,surface)) WITHOUT ROWID")
        for folder in sorted(atlases.iterdir()):
            path = folder / "atlas.json"
            if not path.is_file():
                continue
            meta = json.loads(path.read_bytes())
            tile, atlas = known_tile(meta)
            if (tile, atlas) in entries:
                raise ValueError(f"Duplicate lightmap atlas row {tile}/{atlas}")
            digest = sha256()
            for surface in SURFACES:
                body = (folder / f"{surface}.glb.gz").read_bytes()
                if not 0 < len(body) <= MAX_ASSET_BYTES or not body.startswith(b"\x1f\x8b"):
                    raise ValueError(f"Invalid GLB packaging for {tile}/{surface}")
                glb = gzip.decompress(body)
                if struct.unpack_from("<4sII", glb) != (b"glTF", 2, len(glb)):
                    raise ValueError(f"Invalid GLB for {tile}/{surface}")
                digest.update(glb)
                etag = sha256(body).hexdigest()
                meta["surfaces"][surface]["mesh"] = {
                    "path": f"/v1/lighting/mesh?tile={tile}&surface={surface}&atlas={atlas}",
                    "bytes": len(body), "etag": etag,
                }
                db.execute("INSERT INTO meshes VALUES (?,?,?,?,?)", (tile, atlas, surface, body, etag))
            if digest.hexdigest() != atlas or meta["texcoord"] != TEXTURE_COORDINATE:
                raise ValueError(f"GLB meshes do not match atlas metadata for {tile}")
            db.execute("INSERT INTO atlases VALUES (?,?,?)", (tile, atlas, json.dumps(meta)))
            entries[tile, atlas] = meta
        if not entries:
            raise ValueError("No prepared lightmap geometry")
        db.commit()
    temporary.replace(target)
    return entries


def baked_slots(baked_files, geometry):
    slots = {}
    for bake in baked_files:
        with np.load(bake, allow_pickle=False) as data:
            meta = json.loads(data["metadata"].item())
        tile, atlas = known_tile(meta)
        if (tile, atlas) not in geometry:
            raise ValueError(f"Baked texture does not match a geometry atlas: {tile}/{atlas}")
        when = datetime.fromisoformat(meta["slot"])
        if when.utcoffset() is None or when.microsecond or int(when.timestamp()) % INTERVAL:
            raise ValueError("Baked time must lie on a 30-minute archive boundary")
        slot = name_at(when.timestamp())
        entries = slots.setdefault(slot, {})
        if tile in entries:
            raise ValueError(f"Duplicate baked texture tile {slot}/{tile}")
        entries[tile] = (bake, meta)
    return slots


def encode_surface(slot, tile, atlas, surface, linear, valid, meta, work, encoder, threads):
    height, width = meta["height"], meta["width"]
    if linear.shape != (height, width, 3) or valid.dtype != np.bool_ or int(valid.sum()) != meta["valid_texels"]:
        raise ValueError(f"Baked texel shape or coverage differs from atlas for {tile}/{surface}")
    appearance = linear_appearance(linear, valid)

    @lru_cache(maxsize=2)
    def png_at(w, h):
        pixels = appearance if (w, h) == (width, height) else resized_appearance(appearance, w, h)
        return png(srgb_pixels(pixels))

    def ktx_at(w, h):
        source = work / "texture.png"
        source.write_bytes(png_at(w, h))
        return ktx2(encoder, source, work / "texture.ktx2", threads, w, h)

    textures, rows = {}, []
    codecs = (("ktx2", ktx_at, "ASTC 6x6 sRGB + Zstandard"), ("png", png_at, "PNG"))
    for fmt, encode, compression in codecs:
        body, encoded_width, encoded_height = fitting_texture(width, height, encode, MAX_ASSET_BYTES)
        digest = sha256(bytes.fromhex(atlas))
        digest.update(body)
        etag = digest.hexdigest()
        rows.append((tile, atlas, surface, fmt, body, etag))
        textures[fmt] = {"path": (f"/v1/lighting/texture?slot={slot}&tile={tile}&surface={surface}&"
                                   f"format={fmt}&revision={etag}"),
                         "bytes": len(body), "etag": etag, "compression": compression,
                         "width": encoded_width, "height": encoded_height,
                         "mip_levels": mip_count(encoded_width, encoded_height) if fmt == "ktx2" else 1}
    return {**meta, "textures": textures}, rows


def encode_tile(slot, tile, bake, source, mesh, encoder, threads):
    atlas = source["atlas"]
    surfaces, rows = {}, []
    with np.load(bake, allow_pickle=False) as data, TemporaryDirectory() as work:
        for surface in SURFACES:
            surface_meta = mesh["surfaces"][surface]
            if surface == "ground" and source.get("method") == "precomputed-radiance-transfer":
                edge = source.get("ground_update_edge")
                if edge != 1024:
                    raise ValueError("PRT ground updates require a 1024² delivery atlas")
                surface_meta = {**surface_meta, "width": edge, "height": edge, "valid_texels": edge**2}
            info, assets = encode_surface(slot, tile, atlas, surface, data[surface], data[f"{surface}_valid"],
                                          surface_meta, Path(work), encoder, threads)
            if source.get("method") == "precomputed-radiance-transfer" and surface == "ground":
                if any(tex["width"] != edge or tex["height"] != edge for tex in info["textures"].values()):
                    raise ValueError("PRT ground texture cannot fit the delivery cap at 1024²")
            surfaces[surface] = info
            rows.extend(assets)
    return tile, rows, json.dumps({
        **mesh, "surfaces": surfaces, "method": source.get("method", "diffuse-path-tracing"),
        **({"prt": source["prt"]} if "prt" in source else {}),
        "samples_per_texel": source["samples_per_texel"],
        "maximum_diffuse_bounces": source["maximum_diffuse_bounces"],
        "context_m": source["context_m"], "weather": source["weather"],
    })


def package_slot(target, slot, entries, geometry, encoder, threads, workers, remote=None):
    temporary = target.with_suffix(".part")
    temporary.unlink(missing_ok=True)

    def encode(item):
        tile, (bake, source) = item
        mesh = geometry[tile, source["atlas"]]
        if remote is not None:
            return remote.result(tile)
        return encode_tile(slot, tile, bake, source, mesh, encoder, threads)

    if remote is not None:
        workers = max(8, workers)
    jobs = iter(entries.items())
    try:
        with closing(sqlite3.connect(temporary)) as db, ThreadPoolExecutor(max_workers=workers) as pool:
            db.execute("CREATE TABLE tiles (tile TEXT PRIMARY KEY, metadata TEXT NOT NULL) WITHOUT ROWID")
            db.execute("CREATE TABLE textures (tile TEXT, atlas TEXT, surface TEXT, format TEXT, body BLOB NOT NULL, "
                       "etag TEXT NOT NULL, PRIMARY KEY(tile,surface,format)) WITHOUT ROWID")
            while batch := list(islice(jobs, workers * 2)):
                for tile, rows, metadata in pool.map(encode, batch):
                    db.executemany("INSERT INTO textures VALUES (?,?,?,?,?,?)", rows)
                    db.execute("INSERT INTO tiles VALUES (?,?)", (tile, metadata))
            db.commit()
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--atlases", type=Path, required=True)
    parser.add_argument("--baked", type=Path, nargs="+", default=[])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ktx", default="ktx")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--encoder-bucket")
    parser.add_argument("--encoder-batch")
    args = parser.parse_args()
    if not (1 <= args.threads <= 32 and 1 <= args.workers <= 32):
        parser.error("Use between 1 and 32 encoder workers and threads per worker")
    if bool(args.encoder_bucket) != bool(args.encoder_batch):
        parser.error("The encoder bucket and batch must be supplied together")
    args.output.mkdir(parents=True, exist_ok=True)
    slots = args.output / "slots"
    slots.mkdir(exist_ok=True)
    geometry = package_geometry(args.atlases, args.output)
    for slot, entries in sorted(baked_slots(args.baked, geometry).items()):
        target = slots / f"{slot}.sqlite3"
        if target.exists():
            raise ValueError(f"Lightmap slot is immutable: {slot}")
        remote = None
        if args.encoder_bucket:
            from ec2_encode_queue import EncoderBatch

            remote = EncoderBatch(args.encoder_bucket, args.encoder_batch, slot, entries, geometry)
            remote.dispatch()
        package_slot(target, slot, entries, geometry, args.ktx, args.threads, args.workers, remote)
        print(json.dumps({"slot": slot, "tiles": len(entries), "bytes": target.stat().st_size}))


if __name__ == "__main__":
    main()
