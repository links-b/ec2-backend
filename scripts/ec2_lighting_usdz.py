"""Convert baked-lighting geometry to USDZ without changing its raster atlas."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from functools import lru_cache
import gzip
from io import BytesIO
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from zipfile import ZipFile, ZipInfo

import numpy as np

from ec2_convert_plateau_usdz import array, read_glb
from ec2_map_data import MAX_ASSET_BYTES, reader


COLD_CONVERSIONS = BoundedSemaphore(2)
CACHE_FILENAME = "lighting-usdz.sqlite3"


def convert(blob):
    os.environ.setdefault("PXR_WORK_THREAD_LIMIT", "1")
    from pxr import Gf, Sdf, Usd, UsdGeom, Vt

    doc, data = read_glb(gzip.decompress(blob))
    mesh_data, = doc["meshes"]
    part, = mesh_data["primitives"]
    attrs = part["attributes"]
    points = array(doc, data, attrs["POSITION"], "<f4", 3)
    uv = array(doc, data, attrs["TEXCOORD_1"], "<f4", 2).copy()
    faces = array(doc, data, part["indices"], "<i4", 1).ravel()
    if (len(uv) != len(points) or len(faces) % 3 or faces.min() < 0 or faces.max() >= len(points)
            or not np.isfinite(uv).all() or not np.isfinite(points).all()):
        raise ValueError("Invalid lightmap mesh layout")
    # The baked file keeps its top-left image origin. USD's st uses bottom-left.
    uv[:, 1] = 1 - uv[:, 1]
    stage = Usd.Stage.CreateInMemory()
    stage.SetDefaultPrim(UsdGeom.Xform.Define(stage, "/Tile").GetPrim())
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1)
    mesh = UsdGeom.Mesh.Define(stage, "/Tile/Mesh")
    mesh.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(points))
    mesh.CreateExtentAttr([Gf.Vec3f(*map(float, point)) for point in (points.min(axis=0), points.max(axis=0))])
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    mesh.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(faces))
    mesh.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(np.full(len(faces) // 3, 3, dtype=np.int32)))
    primvar = UsdGeom.PrimvarsAPI(mesh).CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.vertex)
    primvar.Set(Vt.Vec2fArray.FromNumpy(uv))
    with TemporaryDirectory() as scratch:
        crate = Path(scratch) / "Tile.usdc"
        if not stage.GetRootLayer().Export(str(crate)):
            raise ValueError("Could not write lighting USDC")
        package = single_layer_usdz(crate.read_bytes())
    wire = gzip.compress(package, compresslevel=3, mtime=0)
    if len(wire) > MAX_ASSET_BYTES:
        raise ValueError("Lighting USDZ exceeds the response size limit")
    return wire, sha256(wire).hexdigest()


def single_layer_usdz(crate):
    # The single USDC layer has no dependencies. Use a fixed ZIP timestamp
    # and an extra field to align the stored layer's data on a 64-byte boundary.
    layer = ZipInfo("Tile.usdc")
    padding = -(30 + len(layer.filename) + 4) % 64
    layer.extra = struct.pack("<HH", 0x1986, padding) + bytes(padding)
    output = BytesIO()
    with ZipFile(output, "w") as package:
        package.writestr(layer, crate)
    return output.getvalue()


@lru_cache(maxsize=16)
def convert_cached(blob):
    return convert(blob)


def cached_row(path, source_etag):
    if path.is_file():
        try:
            with reader(path) as db:
                return db.execute("SELECT body,etag FROM meshes WHERE source_etag=? AND length(body)<=?",
                                  (source_etag, MAX_ASSET_BYTES)).fetchone()
        except (OSError, sqlite3.Error):
            pass
    return None


def prepare_row(row):
    source_etag, blob = row
    if sha256(blob).hexdigest() != source_etag:
        raise ValueError("Baked geometry checksum mismatch")
    return source_etag, *convert(blob)


def build_cache(geometry, output, workers):
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as scratch:
        path = Path(scratch) / CACHE_FILENAME
        with reader(geometry) as src, closing(sqlite3.connect(path)) as dst,                 ProcessPoolExecutor(max_workers=workers) as pool:
            dst.execute("CREATE TABLE meshes (source_etag TEXT PRIMARY KEY, body BLOB NOT NULL, "
                        "etag TEXT NOT NULL) WITHOUT ROWID")
            rows = src.execute("SELECT etag, body FROM meshes ORDER BY tile, atlas, surface")
            seen = set()
            while batch := rows.fetchmany(workers * 2):
                pending = []
                for row in batch:
                    if row[0] not in seen:
                        seen.add(row[0])
                        pending.append(row)
                dst.executemany("INSERT INTO meshes VALUES (?,?,?)", pool.map(prepare_row, pending))
            dst.commit()
        path.chmod(0o644)
        path.replace(output)
    return len(seen)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("geometry", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--workers", type=int, default=8, choices=range(1, 33))
    args = parser.parse_args()
    print(build_cache(args.geometry, args.output, args.workers), flush=True)


if __name__ == "__main__":
    main()
