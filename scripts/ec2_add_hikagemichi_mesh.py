#!/usr/bin/env python3
"""Build a PLATEAU map release with the Hikagemichi street-object layer."""

import argparse
from collections import defaultdict
from contextlib import closing
from hashlib import file_digest, sha256
import gzip
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import struct
from tempfile import TemporaryDirectory

import numpy as np

from ec2_geo import LOCAL_CRS, project, unproject
from ec2_map_data import MAX_ASSET_BYTES, reader
from ec2_prepare_map_data import padded, write_json

LAYER = "hikagemichi-azabudai"
OVERVIEW_LIMIT = 711_000
MAX_PLACEMENT_GAP_M = 100
TEMPLATES = Path(__file__).resolve().parents[1] / "assets/hikagemichi/mesh_templates.json"
COLORS = {
    "tactile_guide": [0.95, 0.62, 0.035],
    "tactile_warning": [0.95, 0.62, 0.035],
    "crossing": [0.88, 0.91, 0.94],
    "crossing_marked": [0.92, 0.94, 0.96],
    "steps": [0.63, 0.64, 0.66],
    "traffic_signal": [0.15, 0.22, 0.25],
    "entrance": [0.45, 0.58, 0.66],
    "station_exit": [0.33, 0.52, 0.65],
    "vertical": [0.42, 0.53, 0.57],
    "elevator": [0.55, 0.69, 0.72],
    "toilet": [0.33, 0.59, 0.57],
}
RELEASE_FILES = ("osm/kanto.mbtiles", "osm/tiles.json", "plateau/buildings.sqlite3", "plateau/catalog.json")


def load_templates(path):
    data = json.loads(path.read_bytes())
    if data["schema"] != 1 or data["units"] != "m" or data["axes"] != "east,north,up":
        raise ValueError("Unsupported Blender template format")
    shapes = {}
    for kind, shape in data["templates"].items():
        vertices = np.asarray(shape["vertices"], dtype="<f4").reshape(-1, 3)
        indices = np.asarray(shape["indices"])
        if (kind not in COLORS or not 3 <= len(vertices) <= 8192 or not np.isfinite(vertices).all()
                or np.abs(vertices).max() > 30 or vertices[:, 2].min() < 0
                or indices.ndim != 1 or not 3 <= len(indices) <= 49152 or len(indices) % 3
                or indices.dtype.kind not in "iu" or indices.min() < 0 or indices.max() >= len(vertices)):
            raise ValueError(f"Invalid Blender mesh template: {kind}")
        # East/north/up and east/up/south are both right-handed.
        vertex_positions = vertices[:, [0, 2, 1]].copy()
        vertex_positions[:, 2] *= -1
        shapes[kind] = vertex_positions, indices.astype("<u4")
    return shapes


def index_placements(data, tiles, shapes):
    if data["schema"] != 1 or not re.fullmatch(r"[0-9a-f]{40}", data["source_revision"]):
        raise ValueError("Invalid placement source revision")
    if not 0 < len(data["placements"]) <= 20_000:
        raise ValueError("Invalid placement count")
    placements, seen = defaultdict(list), set()
    tile_extents = [(tile, (*project(*tile["bounds"][:2]), *project(*tile["bounds"][2:]))) for tile in tiles]
    for item in data["placements"]:
        identifier, kind = item["id"], item["kind"]
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 192 or identifier in seen or kind not in shapes:
            raise ValueError(f"Invalid or duplicate placement: {identifier}")
        seen.add(identifier)
        lon, lat = item["lon"], item["lat"]
        x, z = project(lon, lat)
        if "heading_deg" in item and (not math.isfinite(item["heading_deg"]) or not 0 <= item["heading_deg"] < 360):
            raise ValueError(f"Invalid placement heading: {identifier}")
        if kind == "tactile_guide" and ("heading_deg" not in item or not 0.05 <= item.get("length_m", 0) <= 500):
            raise ValueError(f"Invalid guidance strip: {identifier}")
        if kind == "crossing" and item.get("marking") == "yes" and "heading_deg" in item:
            kind = "crossing_marked"
        if kind not in shapes:
            raise ValueError(f"No template for {kind}")
        gap, _, tile = min(
            (math.hypot(max(west - x, x - east, 0), max(north - z, z - south, 0)), tile["id"], tile)
            for tile, (west, south, east, north) in tile_extents
        )
        if gap > MAX_PLACEMENT_GAP_M:
            raise ValueError(f"Placement outside PLATEAU tile coverage: {identifier}")
        origin_x, origin_z = tile["origin_world_m"]
        placements[tile["id"]].append((item, kind, [round(x - origin_x, 4), 0, round(z - origin_z, 4)]))
    return placements


def read_glb(raw):
    if len(raw) < 28 or struct.unpack_from("<4sII", raw) != (b"glTF", 2, len(raw)):
        raise ValueError("Invalid base GLB header")
    json_size, chunk = struct.unpack_from("<I4s", raw, 12)
    bin_header = 20 + json_size
    if chunk != b"JSON" or bin_header + 8 > len(raw):
        raise ValueError("Invalid base GLB JSON chunk")
    bin_size, chunk = struct.unpack_from("<I4s", raw, bin_header)
    if chunk != b"BIN\0" or bin_header + 8 + bin_size != len(raw):
        raise ValueError("Invalid base GLB BIN chunk")
    doc = json.loads(raw[20:bin_header])
    if len(doc["buffers"]) != 1 or "uri" in doc["buffers"][0] or doc["buffers"][0]["byteLength"] != bin_size:
        raise ValueError("Unexpected base GLB buffer layout")
    return doc, bytearray(raw[bin_header + 8:])


def add_shapes(raw, placements, shapes):
    doc, buffer = read_glb(raw)
    scene = doc["scenes"][doc["scene"]]["nodes"]
    parent = len(doc["nodes"])
    overlay_nodes = []
    doc["nodes"].append({"name": LAYER, "children": overlay_nodes})
    scene.append(parent)
    mesh_ids = {}
    extra_vertices = extra_triangles = 0
    for item, kind, position in placements:
        if kind not in mesh_ids:
            points, indices = shapes[kind]
            access = []
            for data, target, component, accessor_type in (
                (points, 34962, 5126, "VEC3"), (indices, 34963, 5125, "SCALAR"),
            ):
                view = len(doc["bufferViews"])
                doc["bufferViews"].append({"buffer": 0, "byteOffset": len(buffer),
                                           "byteLength": data.nbytes, "target": target})
                buffer.extend(data.tobytes())
                access.append(len(doc["accessors"]))
                doc["accessors"].append({"bufferView": view, "componentType": component, "count": len(data),
                                         "type": accessor_type, "min": np.atleast_1d(data.min(axis=0)).tolist(),
                                         "max": np.atleast_1d(data.max(axis=0)).tolist()})
            material = len(doc["materials"])
            doc["materials"].append({"name": f"{LAYER}/{kind}", "pbrMetallicRoughness": {
                "baseColorFactor": [*COLORS[kind], 1], "metallicFactor": 0, "roughnessFactor": .85}})
            mesh_ids[kind] = len(doc["meshes"])
            doc["meshes"].append({"name": f"{LAYER}/{kind}", "primitives": [
                {"attributes": {"POSITION": access[0]}, "indices": access[1], "material": material},
            ]})
            extra_vertices += len(points)
            extra_triangles += len(indices) // 3
        node = {"name": f"{LAYER}/{item['id']}", "mesh": mesh_ids[kind], "translation": position,
                "extras": {"layer": LAYER, "kind": item["kind"], "source_id": item["id"],
                           "source": item["source"], "confidence": item["confidence"]}}
        for field in ("level", "layer", "marking", "marking_source", "heading_source"):
            if field in item:
                node["extras"][f"source_{field}"] = item[field]
        if "heading_deg" in item:
            angle = math.radians(-item["heading_deg"]) / 2
            node["rotation"] = [0, math.sin(angle), 0, math.cos(angle)]
        if kind == "tactile_guide":
            node["scale"] = [1, 1, item["length_m"]]
        overlay_nodes.append(len(doc["nodes"]))
        doc["nodes"].append(node)
    bin_chunk = padded(bytes(buffer), b"\0")
    doc["buffers"][0]["byteLength"] = len(bin_chunk)
    header = padded(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode(), b" ")
    size = 28 + len(header) + len(bin_chunk)
    return b"".join((struct.pack("<4sII", b"glTF", 2, size), struct.pack("<I4s", len(header), b"JSON"),
                    header, struct.pack("<I4s", len(bin_chunk), b"BIN\0"), bin_chunk)), extra_vertices, extra_triangles


def update_meshes(root, catalog, placement_data, shapes):
    tiles = sorted(catalog["tiles"], key=lambda tile: tile["id"])
    grouped = index_placements(placement_data, tiles, shapes)
    path = root / "plateau/buildings.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        for tile in tiles:
            tile_id = tile["id"]
            if tile_id not in grouped:
                continue
            items = grouped[tile_id]
            tile["street_objects"] = len(items)
            origin_x, origin_z = tile["origin_world_m"]
            bounds = tile["bounds"]
            for item, kind, position in items:
                x, _, z = position
                horizontal = shapes[kind][0][:, [0, 2]] * [1, item.get("length_m", 1)]
                radius = math.ceil(float(np.linalg.norm(horizontal, axis=1).max()) * 100) / 100
                west, south = unproject(origin_x + x - radius, origin_z + z + radius)
                east, north = unproject(origin_x + x + radius, origin_z + z - radius)
                bounds = [min(bounds[0], west), min(bounds[1], south), max(bounds[2], east), max(bounds[3], north)]
            tile["bounds"] = bounds
            for lod, limit in (("full", MAX_ASSET_BYTES), ("overview", OVERVIEW_LIMIT)):
                record = db.execute("SELECT body, etag FROM meshes WHERE tile=? AND lod=?", (tile_id, lod)).fetchone()
                if record is None or sha256(record[0]).hexdigest() != record[1]:
                    raise ValueError(f"Missing or corrupt mesh {tile_id}/{lod}")
                encoded, vertices, triangles = add_shapes(gzip.decompress(record[0]), items, shapes)
                body = gzip.compress(encoded, compresslevel=3, mtime=0)
                if len(body) > limit:
                    raise ValueError(f"{tile_id}/{lod} exceeds the serving limit")
                etag = sha256(body).hexdigest()
                db.execute("UPDATE meshes SET body=?, etag=? WHERE tile=? AND lod=?", (body, etag, tile_id, lod))
                lod_info = tile["lods"][lod]
                lod_info.update(bytes=len(body), decoded_bytes=len(encoded), etag=etag,
                                vertices=lod_info["vertices"] + vertices, triangles=lod_info["triangles"] + triangles)
        db.commit()
    catalog["street_object_layer"] = {
        "id": LAYER, "source": placement_data["source_url"], "source_revision": placement_data["source_revision"],
        "attribution": ("Hikagemichi, LINKS:POWER of DATA x DATA 2026 and © OpenStreetMap contributors"),
        "openstreetmap_license": "https://www.openstreetmap.org/copyright",
        "geometry": "procedural visualization prototypes",
        "vertical_reference": "flat scene ground with schematic height",
        "placement": "handoff coordinates; ground alignment, dimensions and unrecorded headings are illustrative",
    }
    if "osm_pbf_sha256" in placement_data:
        catalog["street_object_layer"]["osm_pbf_sha256"] = placement_data["osm_pbf_sha256"]


def prepare(source, output, placement_path, template_path=TEMPLATES):
    if output.exists():
        raise FileExistsError(output)
    catalog = json.loads((source / "plateau/catalog.json").read_bytes())
    if "street_object_layer" in catalog:
        raise ValueError("Choose an unmodified base PLATEAU release")
    if catalog["axis_order"] != ["east", "up", "south"] or catalog["world_crs"] != LOCAL_CRS:
        raise ValueError("Unexpected PLATEAU coordinate system")
    placements = json.loads(placement_path.read_bytes())
    shapes = load_templates(template_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as scratch:
        stage = Path(scratch) / "release"
        (stage / "plateau").mkdir(parents=True)
        (stage / "osm").mkdir()
        with reader(source / "plateau/buildings.sqlite3") as base, closing(sqlite3.connect(
            stage / "plateau/buildings.sqlite3",
        )) as destination:
            base.backup(destination)
        for name in ("osm/kanto.mbtiles", "osm/tiles.json"):
            shutil.copyfile(source / name, stage / name)
        update_meshes(stage, catalog, placements, shapes)
        write_json(stage / "plateau/catalog.json", catalog)
        files = []
        for name in RELEASE_FILES:
            path = stage / name
            with path.open("rb") as stream:
                files.append({"path": name, "bytes": path.stat().st_size, "sha256": file_digest(stream, "sha256").hexdigest()})
        write_json(stage / "manifest.json", {"files": files})
        stage.rename(output)
    return sha256((output / "manifest.json").read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_release", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("placements", type=Path)
    parser.add_argument("--templates", type=Path, default=TEMPLATES)
    args = parser.parse_args()
    print(prepare(args.base_release, args.output, args.placements, args.templates))


if __name__ == "__main__":
    main()
