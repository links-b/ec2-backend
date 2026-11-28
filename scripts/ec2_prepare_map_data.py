#!/usr/bin/env python3
"""Build immutable production PLATEAU and OSM delivery assets offline."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime
import gzip
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import struct
from xml.etree import ElementTree
from zipfile import ZipFile

import numpy as np

from ec2_map_data import MAX_ASSET_BYTES, reader
from ec2_geo import LOCAL_CRS, unproject
from geo_origin import LAT, LON

PLATEAU_SOURCE = "https://www.geospatial.jp/ckan/dataset/plateau-tokyo23ku-2022"
PLATEAU_POLICY = "https://www.mlit.go.jp/plateau/site-policy/"
OSM_SOURCE = "https://download.geofabrik.de/asia/japan/kanto-shortbread-1.0.mbtiles"
GML = "{http://www.opengis.net/gml}"
BLDG = "{http://www.opengis.net/citygml/building/2.0}"
CORE = "{http://www.opengis.net/citygml/2.0}"
BUILDING_TILE = re.compile(r"/udx/bldg/([0-9]{8})_bldg_6697_.*\.gml$")
MATERIALS = (
    ("unclassified", [.62, .63, .64, 1]),
    ("small_building", [.51, .51, .48, 1]),
    ("typical_building", [.65, .65, .64, 1]),
    ("large_building", [.78, .81, .85, 1]),
)
def padded(data, fill):
    return data + fill * (-len(data) % 4)


def glb(points, triangles, classes):
    positions = points.tobytes()
    indices = []
    views = [{"buffer": 0, "byteOffset": 0, "byteLength": len(positions), "target": 34962}]
    accessors = [{"bufferView": 0, "componentType": 5126, "count": len(points), "type": "VEC3",
                  "min": points.min(axis=0).tolist(), "max": points.max(axis=0).tolist()}]
    primitives = []
    offset = len(positions)
    for material, _ in enumerate(MATERIALS):
        found = triangles[classes == material]
        if not found.size:
            continue
        encoded = found.tobytes()
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(encoded), "target": 34963})
        accessors.append({"bufferView": len(views) - 1, "componentType": 5125, "count": found.size,
                          "type": "SCALAR", "min": [int(found.min())], "max": [int(found.max())]})
        primitives.append({"attributes": {"POSITION": 0}, "indices": len(accessors) - 1,
                           "material": material})
        indices.append(encoded)
        offset += len(encoded)
    data = padded(b"".join([positions, *indices]), b"\0")
    materials = [{"name": name, "pbrMetallicRoughness": {"baseColorFactor": color,
                                                          "metallicFactor": 0, "roughnessFactor": .85}}
                 for name, color in MATERIALS]
    metadata = {"asset": {"version": "2.0", "generator": "Tokyo Regional API"},
                "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
                "meshes": [{"primitives": primitives}], "materials": materials, "accessors": accessors,
                "bufferViews": views, "buffers": [{"byteLength": len(data)}]}
    header = padded(json.dumps(metadata, separators=(",", ":")).encode(), b" ")
    size = 12 + 8 + len(header) + 8 + len(data)
    return b"".join((struct.pack("<4sII", b"glTF", 2, size), struct.pack("<I4s", len(header), b"JSON"),
                    header, struct.pack("<I4s", len(data), b"BIN\0"), data))


def convert(job):
    source, tile, lod = job
    key = tile if lod == "full" else f"{tile}-overview"
    with gzip.open(source / f"{key}.bin.gz", "rb") as mesh:
        raw = mesh.read()
    magic, vertices, indices = struct.unpack_from("<4sII", raw)
    if magic != b"PLT1" or not vertices or not indices or indices % 3 or len(raw) != 12 + 12 * vertices + 4 * indices:
        raise ValueError(f"Invalid PLT1 source tile {key}")
    points = np.frombuffer(raw, "<f4", count=vertices * 3, offset=12).reshape(-1, 3)
    faces = np.frombuffer(raw, "<u4", count=indices, offset=12 + 12 * vertices).reshape(-1, 3)
    if not np.isfinite(points).all() or faces.max() >= vertices:
        raise ValueError(f"Invalid positions or indices in {key}")
    with gzip.open(source / f"{key}.mat.gz", "rb") as material:
        classes = np.frombuffer(material.read(), "u1")
    if len(classes) != len(faces) or classes.max() >= len(MATERIALS):
        raise ValueError(f"Invalid materials for {key}")
    encoded = glb(points, faces, classes)
    body = gzip.compress(encoded, compresslevel=3, mtime=0)
    if len(body) > MAX_ASSET_BYTES:
        raise ValueError(f"Mesh exceeds compressed response limit: {key}")
    return tile, lod, body, sha256(body).hexdigest(), len(encoded), vertices, len(faces)


def write_json(path, document):
    path.write_text(json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


def linear_ring(element, exterior):
    points = element.findtext(f"{GML}LinearRing/{GML}posList")
    if not points:
        return None
    coordinates = points.split()
    if len(coordinates) < 9 or len(coordinates) % 3:
        return None
    ring = []
    for index in range(0, len(coordinates), 3):
        lat, lon = map(float, coordinates[index:index + 2])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        point = [round(lon, 7), round(lat, 7)]
        if not ring or point != ring[-1]:
            ring.append(point)
    if ring[-1] != ring[0]:
        ring.append(ring[0])
    if len(ring) < 4:
        return None
    x0, y0 = ring[0]
    area = sum((a[0] - x0) * (b[1] - y0) - (a[1] - y0) * (b[0] - x0)
               for a, b in zip(ring, ring[1:]))
    if area == 0:
        return None
    if (area > 0) != exterior:
        ring.reverse()
    return ring


def plan_feature(building):
    identifier = building.get(f"{GML}id")
    if not identifier:
        return None
    properties = {}
    height = building.find(f"{BLDG}measuredHeight")
    if height is not None and height.text and height.get("uom") == "m":
        metres = float(height.text)
        if math.isfinite(metres) and metres >= 0:
            properties["measured_height_m"] = metres
    for source in ("lod0FootPrint", "lod0RoofEdge"):
        shape = building.find(f"{BLDG}{source}")
        if shape is None:
            continue
        polygons = []
        for polygon in shape.iter(f"{GML}Polygon"):
            outer = polygon.find(f"{GML}exterior")
            outline = linear_ring(outer, True) if outer is not None else None
            if not outline:
                continue
            holes = (linear_ring(hole, False) for hole in polygon.findall(f"{GML}interior"))
            polygons.append([outline, *(hole for hole in holes if hole)])
        if polygons:
            properties["geometry_source"] = source
            single = len(polygons) == 1
            return {"type": "Feature", "id": identifier, "properties": properties,
                    "geometry": {"type": "Polygon" if single else "MultiPolygon",
                                 "coordinates": polygons[0] if single else polygons}}


def convert_plans(job):
    archive, member, tile = job
    features = []
    with ZipFile(archive) as files, files.open(member) as source:
        events = iter(ElementTree.iterparse(source, events=("start", "end")))
        _, root = next(events)
        for event, node in events:
            if event != "end" or node.tag != f"{CORE}cityObjectMember":
                continue
            building = node.find(f"{BLDG}Building")
            if building is not None:
                feature = plan_feature(building)
                if feature is not None:
                    features.append(feature)
            root.remove(node)
    body = gzip.compress(json.dumps({"type": "FeatureCollection", "features": features},
                                    separators=(",", ":")).encode(), compresslevel=3, mtime=0)
    if len(body) > MAX_ASSET_BYTES:
        raise ValueError(f"Building plans exceed compressed response limit: {tile}")
    return tile, body, sha256(body).hexdigest(), len(features)


def build_plateau(source, output, workers, citygml=None):
    document = json.loads((source / "manifest.json").read_bytes())
    output.mkdir(parents=True, exist_ok=True)
    records = {}
    for item in document["tiles"]:
        tile = item["id"]
        if not re.fullmatch(r"[0-9]{8}", tile) or tile in records:
            raise ValueError(f"Invalid or duplicate PLATEAU tile: {tile}")
        west, north, east, south = item["bounds"]
        sw, ne = unproject(west, south), unproject(east, north)
        # The northwest point is the origin of the PLT1 and GLB vertex coordinates.
        records[tile] = {"id": tile, "bounds": [*sw, *ne], "origin": unproject(west, north),
                         "origin_world_m": [west, north], "buildings": item["buildings"], "lods": {}}
    jobs = ((source, tile, lod) for tile in records for lod in ("full", "overview"))
    target = output / "buildings.sqlite3"
    temporary = target.with_suffix(".part")
    temporary.unlink(missing_ok=True)
    with closing(sqlite3.connect(temporary)) as db, ProcessPoolExecutor(max_workers=workers) as pool:
        db.execute("CREATE TABLE meshes (tile TEXT, lod TEXT, body BLOB NOT NULL, etag TEXT NOT NULL, "
                   "PRIMARY KEY (tile,lod)) WITHOUT ROWID")
        db.execute("CREATE TABLE plans (tile TEXT PRIMARY KEY, body BLOB NOT NULL, etag TEXT NOT NULL) WITHOUT ROWID")
        for tile, lod, body, etag, raw_bytes, vertices, triangles in pool.map(convert, jobs, chunksize=6):
            db.execute("INSERT INTO meshes VALUES (?,?,?,?)", (tile, lod, body, etag))
            records[tile]["lods"][lod] = {"bytes": len(body), "decoded_bytes": raw_bytes, "etag": etag,
                                          "vertices": vertices, "triangles": triangles,
                                          "path": f"/v1/plateau/mesh?tile={tile}&lod={lod}"}
        if citygml:
            with ZipFile(citygml) as archive:
                members = {match[1]: name for name in archive.namelist() if (match := BUILDING_TILE.search(name))}
            jobs = ((citygml, members[tile], tile) for tile in records)
            for tile, body, etag, features in pool.map(convert_plans, jobs, chunksize=2):
                db.execute("INSERT INTO plans VALUES (?,?,?)", (tile, body, etag))
                records[tile]["building_plans"] = {"features": features, "bytes": len(body), "etag": etag,
                                                   "path": f"/v1/plateau/buildings?tile={tile}"}
        db.commit()
    temporary.replace(target)
    write_json(output / "catalog.json", {
        "dataset": "plateau-tokyo23ku-2022", "source": PLATEAU_SOURCE, "license": PLATEAU_POLICY,
        "attribution": "Derived building meshes from Project PLATEAU (MLIT), Tokyo 23 wards, 2022",
        "source_lod": "LOD1", "mesh_format": "glTF 2.0 GLB", "axis_order": ["east", "up", "south"],
        "unit": "m", "vertical_reference": "per-building base, normalized to a flat ground plane",
        "world_crs": LOCAL_CRS, "world_origin": [LON, LAT], "tiles": list(records.values()),
    })


def build_osm(source, output, modified):
    output.mkdir(parents=True, exist_ok=True)
    with reader(source) as db:
        source_meta = dict(db.execute("SELECT name,value FROM metadata"))
        if source_meta["format"] != "pbf":
            raise ValueError("Expected a Mapbox vector tile package")
        minzoom, maxzoom = (int(source_meta[name]) for name in ("minzoom", "maxzoom"))
        if not 0 <= minzoom <= maxzoom <= 22:
            raise ValueError("Unexpected OSM tile zoom range")
        bounds = list(map(float, source_meta["bounds"].split(",")))
        layers = json.loads(source_meta["json"])["vector_layers"]
        max_bytes = db.execute("SELECT max(length(tile_data)) FROM tiles").fetchone()[0]
        if not max_bytes or max_bytes > MAX_ASSET_BYTES or db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("OSM tile package is corrupt or exceeds the response size limit")
    target = output / "kanto.mbtiles"
    temporary = target.with_suffix(".part")
    shutil.copyfile(source, temporary)
    temporary.replace(target)
    write_json(output / "tiles.json", {
        "dataset": "openstreetmap-geofabrik-kanto-shortbread",
        "attribution": "© OpenStreetMap contributors, processed by Geofabrik GmbH",
        "license": "https://www.openstreetmap.org/copyright",
        "source": OSM_SOURCE, "source_updated_utc": modified.isoformat(),
        "format": "mvt", "scheme": "xyz", "schema": "https://shortbread-tiles.org/schema/1.0/",
        "bounds": bounds, "minzoom": minzoom, "maxzoom": maxzoom, "vector_layers": layers,
        "tile_template": "/v1/osm/tile?z={z}&x={x}&y={y}",
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plateau", type=Path, help="directory of converted PLT1 building tiles")
    parser.add_argument("--citygml", type=Path, help="official Tokyo 23 wards 2022 CityGML ZIP for 2D plans")
    parser.add_argument("--osm", type=Path, help="Geofabrik Kantō Shortbread MBTiles")
    parser.add_argument("--osm-updated", type=datetime.fromisoformat, help="upstream MBTiles last modified time")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    if not (args.plateau or args.osm) or not 1 <= args.workers <= 32:
        parser.error("provide a data source and between 1 and 32 workers")
    if args.osm and (not args.osm_updated or args.osm_updated.utcoffset() is None):
        parser.error("provide --osm-updated with a timezone")
    if args.plateau:
        build_plateau(args.plateau, args.output / "plateau", args.workers, args.citygml)
    if args.osm:
        build_osm(args.osm, args.output / "osm", args.osm_updated)


if __name__ == "__main__":
    main()
