"""Convert an immutable PLATEAU map release to gzip-encoded USDZ delivery."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import gzip
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

import numpy as np

from ec2_add_hikagemichi_mesh import OVERVIEW_LIMIT, RELEASE_FILES, read_glb
from ec2_map_data import MAX_ASSET_BYTES, USDZ_FORMAT, reader
from ec2_prepare_map_data import write_json


def array(doc, buffer, index, dtype, width):
    accessor = doc["accessors"][index]
    view = doc["bufferViews"][accessor["bufferView"]]
    if view["buffer"] != 0 or "byteStride" in view or "sparse" in accessor:
        raise ValueError("Unsupported PLATEAU accessor layout")
    position = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    return np.frombuffer(buffer, dtype, count=accessor["count"] * width, offset=position).reshape(-1, width)


def package(glb, directory, double_sided=False):
    from pxr import Gf, Sdf, Usd, UsdGeom, UsdShade, UsdUtils, Vt

    doc, buffer = read_glb(glb)
    stage = Usd.Stage.CreateInMemory()
    root = UsdGeom.Xform.Define(stage, "/Tile")
    stage.SetDefaultPrim(root.GetPrim())
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1)
    def material_for(parent, index):
        data = doc["materials"][index]["pbrMetallicRoughness"]
        path = f"{parent}/Materials/M{index}"
        material = UsdShade.Material.Define(stage, path)
        shader = UsdShade.Shader.Define(stage, f"{path}/Preview")
        shader.CreateIdAttr("UsdPreviewSurface")
        shader.CreateInput("diffuseColor", Sdf.ValueTypeNames.Color3f).Set(Gf.Vec3f(*data["baseColorFactor"][:3]))
        shader.CreateInput("metallic", Sdf.ValueTypeNames.Float).Set(float(data.get("metallicFactor", 0)))
        shader.CreateInput("roughness", Sdf.ValueTypeNames.Float).Set(float(data.get("roughnessFactor", 1)))
        material.CreateSurfaceOutput().ConnectToSource(shader.CreateOutput("surface", Sdf.ValueTypeNames.Token))
        return material

    stage.CreateClassPrim("/Templates")
    for i, entry in enumerate(doc["meshes"]):
        parts = entry["primitives"]
        accessors = {part["attributes"]["POSITION"] for part in parts}
        if len(accessors) != 1:
            raise ValueError("PLATEAU materials must share mesh positions")
        points = array(doc, buffer, accessors.pop(), "<f4", 3)
        template = f"/Templates/M{i}"
        mesh = UsdGeom.Mesh.Define(stage, template)
        mesh.CreatePointsAttr(Vt.Vec3fArray.FromNumpy(points))
        mesh.CreateExtentAttr([Gf.Vec3f(*map(float, point)) for point in (points.min(axis=0), points.max(axis=0))])
        mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
        if double_sided:
            mesh.CreateDoubleSidedAttr(True)
        indices = np.concatenate([array(doc, buffer, part["indices"], "<i4", 1).ravel() for part in parts])
        if indices.size % 3 or indices.min() < 0 or indices.max() >= len(points):
            raise ValueError("Invalid PLATEAU triangles")
        mesh.CreateFaceVertexIndicesAttr(Vt.IntArray.FromNumpy(indices))
        mesh.CreateFaceVertexCountsAttr(Vt.IntArray.FromNumpy(np.full(len(indices) // 3, 3, dtype=np.int32)))
        binding = UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim())
        if len(parts) == 1:
            binding.Bind(material_for(template, parts[0]["material"]))
        else:
            offset = 0
            for j, part in enumerate(parts):
                faces = doc["accessors"][part["indices"]]["count"] // 3
                members = Vt.IntArray.FromNumpy(np.arange(offset, offset + faces, dtype=np.int32))
                subset = binding.CreateMaterialBindSubset(f"Part{j}", members)
                UsdShade.MaterialBindingAPI.Apply(subset.GetPrim()).Bind(material_for(template, part["material"]))
                offset += faces
            binding.SetMaterialBindSubsetsFamilyType(UsdGeom.Tokens.partition)

    def scene_node(index, parent):
        entry = doc["nodes"][index]
        path = f"{parent}/N{index}"
        node = UsdGeom.Xform.Define(stage, path)
        prim = node.GetPrim()
        if "name" in entry:
            prim.SetDisplayName(entry["name"])
        for key, value in entry.get("extras", {}).items():
            if isinstance(value, (bool, int, float, str)):
                prim.SetCustomDataByKey(key, value)
        if "translation" in entry:
            node.AddTranslateOp().Set(Gf.Vec3d(*entry["translation"]))
        if "rotation" in entry:
            x, y, z, w = entry["rotation"]
            node.AddOrientOp().Set(Gf.Quatf(w, Gf.Vec3f(x, y, z)))
        if "scale" in entry:
            node.AddScaleOp().Set(Gf.Vec3f(*entry["scale"]))
        if "mesh" in entry:
            geometry = stage.OverridePrim(f"{path}/Geometry")
            geometry.GetReferences().AddInternalReference(f"/Templates/M{entry['mesh']}")
        for child in entry.get("children", ()):
            scene_node(child, path)

    for index in doc["scenes"][doc["scene"]]["nodes"]:
        scene_node(index, "/Tile")

    crate, archive = directory / "Tile.usdc", directory / "Tile.usdz"
    if not stage.GetRootLayer().Export(str(crate)) or not UsdUtils.CreateNewUsdzPackage(
        Sdf.AssetPath(str(crate)), str(archive),
    ):
        raise ValueError("Could not produce a valid USDZ package")
    return archive.read_bytes()


def convert(job):
    tile, lod, blob, etag = job
    if sha256(blob).hexdigest() != etag:
        raise ValueError(f"Source checksum mismatch for {tile}/{lod}")
    with TemporaryDirectory() as work:
        usdz = package(gzip.decompress(blob), Path(work))
    body = gzip.compress(usdz, compresslevel=3, mtime=0)
    limit = OVERVIEW_LIMIT if lod == "overview" else MAX_ASSET_BYTES
    if len(body) > limit:
        raise ValueError(f"USDZ exceeds the serving limit for {tile}/{lod}: {len(body)} > {limit}")
    return tile, lod, body, sha256(body).hexdigest(), len(usdz)


def prepare(base, out, workers):
    if out.exists():
        raise FileExistsError(out)
    catalog = json.loads((base / "plateau/catalog.json").read_bytes())
    if catalog["mesh_format"] != "glTF 2.0 GLB" or catalog["axis_order"] != ["east", "up", "south"]:
        raise ValueError("Unexpected PLATEAU source mesh format")
    catalog["mesh_format"] = USDZ_FORMAT
    index = {tile["id"]: tile["lods"] for tile in catalog["tiles"]}
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as work:
        stage = Path(work) / "release"
        (stage / "plateau").mkdir(parents=True)
        shutil.copytree(base / "osm", stage / "osm")
        with reader(base / "plateau/buildings.sqlite3") as src, closing(sqlite3.connect(
            stage / "plateau/buildings.sqlite3",
        )) as dst, ProcessPoolExecutor(max_workers=workers) as pool:
            src.backup(dst)
            jobs = src.execute("SELECT tile,lod,body,etag FROM meshes ORDER BY tile,lod")
            # Bound SQLite blobs and completed results held by the parent process.
            while batch := jobs.fetchmany(workers * 3):
                for tile, lod, body, etag, size in pool.map(convert, batch):
                    dst.execute("UPDATE meshes SET body=?, etag=? WHERE tile=? AND lod=?", (body, etag, tile, lod))
                    index[tile][lod].update(bytes=len(body), decoded_bytes=size, etag=etag,
                                           path=f"/v1/plateau/mesh?tile={tile}&lod={lod}&format=usdz")
            dst.commit()
        write_json(stage / "plateau/catalog.json", catalog)
        files = []
        for name in RELEASE_FILES:
            path = stage / name
            with path.open("rb") as stream:
                files.append({"path": name, "bytes": path.stat().st_size, "sha256": file_digest(stream, "sha256").hexdigest()})
        write_json(stage / "manifest.json", {"files": files})
        stage.rename(out)
    return sha256((out / "manifest.json").read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_release", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    os.environ.setdefault("PXR_WORK_THREAD_LIMIT", "1")
    print(prepare(args.base_release, args.output, args.workers), flush=True)


if __name__ == "__main__":
    main()
