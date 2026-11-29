"""Append source CityGML building LOD2–4 to a deployed-format USDZ map release."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import gzip
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import ZipFile

import numpy as np

from ec2_add_hikagemichi_mesh import RELEASE_FILES
from ec2_convert_plateau_usdz import package
from ec2_geo import project
from ec2_map_data import MAX_ASSET_BYTES, USDZ_FORMAT, reader
from ec2_prepare_map_data import BLDG, CORE, GML, glb, write_json

MEMBER = re.compile(r"/udx/bldg/([0-9]{8})_bldg_6697_.*\.gml$")
GEOMETRY = re.compile(r"lod([1-4])(?:Solid|MultiSurface|Geometry)$")
ID = GML + "id"
HREF = "{http://www.w3.org/1999/xlink}href"
TAKESHIBA_SOURCE = "https://www.geospatial.jp/ckan/dataset/plateau-tokyo-takeshiba-2023"
PART_FACES = 90_000


def polygons(elements, by_id):
    visits = set()
    stack = list(reversed(elements))
    while stack:
        item = stack.pop()
        if item in visits:
            continue
        visits.add(item)
        if item.tag in (GML + "Polygon", GML + "Triangle"):
            yield item
            continue
        if link := item.get(HREF):
            target = by_id.get(link[1:]) if link.startswith("#") else None
            if target is None:
                raise ValueError(f"Missing local CityGML surface {link}")
            stack.append(target)
        stack.extend(reversed(item))


def coordinates(polygon):
    rings = []
    for boundary in polygon:
        if boundary.tag not in (GML + "exterior", GML + "interior"):
            continue
        ring = boundary.find(GML + "LinearRing")
        if ring is None:
            raise ValueError("Unsupported CityGML polygon ring")
        if positions := ring.findtext(GML + "posList"):
            values = np.fromstring(positions, sep=" ", dtype=np.float64).reshape(-1, 3)
        else:
            values = np.asarray([tuple(map(float, item.text.split())) for item in ring.findall(GML + "pos")])
        if len(values) < 3 or not np.isfinite(values).all():
            raise ValueError("Invalid CityGML coordinates")
        if np.array_equal(values[0], values[-1]):
            values = values[:-1]
        if len(values) >= 3:
            rings.append(values)
    return rings


def append_polygon(polygon, base, origin, vertices, indices):
    import mapbox_earcut

    rings = coordinates(polygon)
    if not rings:
        return
    raw = np.concatenate(rings)
    xy = [project(lon, lat) for lat, lon, _ in raw]
    points = np.column_stack((np.asarray(xy)[:, 0] - origin[0], raw[:, 2] - base,
                              np.asarray(xy)[:, 1] - origin[1]))
    outer = points[:len(rings[0])] - points[0]
    normal = np.cross(outer, np.roll(outer, -1, axis=0)).sum(axis=0)
    axis = int(np.argmax(np.abs(normal)))
    if abs(normal[axis]) < 1e-10:
        return
    disk = np.ascontiguousarray(points[:, [(axis + 1) % 3, (axis + 2) % 3]])
    ends = np.cumsum([len(ring) for ring in rings], dtype=np.uint32)
    faces = mapbox_earcut.triangulate_float64(disk, ends).reshape(-1, 3)
    if normal[axis] < 0:
        faces = faces[:, [0, 2, 1]]
    indices.extend((faces + len(vertices)).tolist())
    vertices.extend(points.tolist())


def building_geometry(building, wanted, origin, models):
    by_id = {item.get(ID): item for item in building.iter() if item.get(ID)}
    lods = {lod: [] for lod in ("1", *wanted)}
    for element in building.iter():
        if not element.tag.startswith(BLDG):
            continue
        match = GEOMETRY.fullmatch(element.tag[len(BLDG):])
        if match and match[1] in lods:
            lods[match[1]].append(element)
    if not any(lods[lod] for lod in wanted):
        return
    height = [float(ring[:, 2].min()) for p in polygons(lods["1"], by_id) for ring in coordinates(p)]
    if not height:
        # Detail-only sources can provide an explicit building-envelope ground anchor.
        lower = building.find(f"{GML}boundedBy/{GML}Envelope/{GML}lowerCorner")
        if lower is not None:
            height = [float(lower.text.split()[2])]
    if not height:
        raise ValueError(f"Building {building.get(ID)} has no LOD1 or building envelope elevation anchor")
    base = min(height)
    for lod in wanted:
        vertices, indices, buildings = models[lod]
        previous = len(indices)
        for polygon in polygons(lods[lod], by_id):
            append_polygon(polygon, base, origin, vertices, indices)
        if len(indices) > previous:
            models[lod] = vertices, indices, buildings + 1


def mesh_parts(vertices, faces):
    pending = [faces[i:i + PART_FACES] for i in range(0, len(faces), PART_FACES)]
    while pending:
        selected = pending.pop(0)
        unique, local = np.unique(selected, return_inverse=True)
        points = vertices[unique]
        local = local.reshape(-1, 3).astype("<u4")
        raw = glb(points, local, np.zeros(len(local), dtype="u1"))
        with TemporaryDirectory() as work:
            usdz = package(raw, Path(work), double_sided=True)
        body = gzip.compress(usdz, compresslevel=3, mtime=0)
        if len(body) > MAX_ASSET_BYTES:
            if len(selected) < 2:
                raise ValueError("Single source triangle exceeds the mesh cap")
            mid = len(selected) // 2
            pending[:0] = [selected[:mid], selected[mid:]]
        else:
            yield body, len(usdz), len(points), len(local)


def convert(job):
    archive, member, tile, origin, wanted, source = job
    collections = {lod: ([], [], 0) for lod in wanted}
    with ZipFile(archive) as z, z.open(member) as file:
        events = iter(ElementTree.iterparse(file, events=("start", "end")))
        _, root = next(events)
        for event, node in events:
            if event != "end" or node.tag != CORE + "cityObjectMember":
                continue
            building = node.find(BLDG + "Building")
            if building is not None:
                building_geometry(building, wanted, origin, collections)
            root.remove(node)
    results = {}
    for lod, (vertices, faces, buildings) in collections.items():
        if faces:
            parts = list(mesh_parts(np.asarray(vertices, dtype="<f4"), np.asarray(faces, dtype="<u4")))
            results[lod] = buildings, parts
    return tile, source, results


def jobs_for(archive, records, inventory, supplement=False):
    wanted = ("3", "4") if supplement else ("2", "3", "4")
    with ZipFile(archive) as z:
        members = {}
        sample_variants = {"53393680": "_223342_op.gml", "53393681": "_203040_op.gml"}
        for name in sorted(z.namelist()):
            if not (match := MEMBER.search(name)):
                continue
            tile = match[1]
            # The official archive includes multiple exports per tile.
            if supplement and (tile not in sample_variants or not name.endswith(sample_variants[tile])):
                continue
            members[tile] = name
        for tile, name in members.items():
            if tile not in records:
                continue
            levels = tuple(lod for lod in wanted if inventory is None or lod in inventory.get(name, ()))
            if levels:
                yield (archive, name, tile, records[tile]["origin_world_m"], levels,
                       "takeshiba-2023" if supplement else "tokyo23ku-2022")


def prepare(base, output, citygml, inventory, supplement, workers):
    if output.exists():
        raise FileExistsError(output)
    catalog = json.loads((base / "plateau/catalog.json").read_bytes())
    if catalog["mesh_format"] != USDZ_FORMAT or "detail_sources" in catalog:
        raise ValueError("Expected an unmodified USDZ map without source detail variants")
    records = {tile["id"]: tile for tile in catalog["tiles"]}
    catalog["lod_aliases"] = {"lod1": "full"}
    catalog["detail_sources"] = {"tokyo23ku-2022": {"url": catalog["source"], "year": 2022}}
    if supplement:
        catalog["detail_sources"]["takeshiba-2023"] = {"url": TAKESHIBA_SOURCE, "year": 2023,
                                                       "coverage": "Takeshiba sample"}
    jobs = list(jobs_for(citygml, records, inventory))
    if supplement:
        jobs.extend(jobs_for(supplement, records, None, supplement=True))
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as scratch:
        stage = Path(scratch) / "release"
        (stage / "plateau").mkdir(parents=True)
        shutil.copytree(base / "osm", stage / "osm")
        path = stage / "plateau/buildings.sqlite3"
        with reader(base / "plateau/buildings.sqlite3") as src, closing(sqlite3.connect(path)) as dst, \
                ProcessPoolExecutor(max_workers=workers) as pool:
            src.backup(dst)
            for tile, source, results in pool.map(convert, jobs, chunksize=1):
                for lod, (buildings, parts) in results.items():
                    key = f"lod{lod}"
                    entries = []
                    for part, (body, size, vertices, triangles) in enumerate(parts):
                        etag = sha256(body).hexdigest()
                        dst.execute("INSERT INTO meshes VALUES (?,?,?,?)", (tile, f"{key}:{part}", body, etag))
                        entries.append({"part": part, "bytes": len(body), "decoded_bytes": size, "etag": etag,
                                        "vertices": vertices, "triangles": triangles,
                                        "path": f"/v1/plateau/mesh?tile={tile}&lod={key}&part={part}&format=usdz"})
                    records[tile]["lods"][key] = {"source": source, "source_lod": f"LOD{lod}",
                                                  "buildings": buildings, "parts": entries}
            dst.commit()
        write_json(stage / "plateau/catalog.json", catalog)
        files = []
        for name in RELEASE_FILES:
            path = stage / name
            with path.open("rb") as file:
                files.append({"path": name, "bytes": path.stat().st_size, "sha256": file_digest(file, "sha256").hexdigest()})
        write_json(stage / "manifest.json", {"files": files})
        stage.rename(output)
    return sha256((output / "manifest.json").read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("citygml", type=Path)
    parser.add_argument("--inventory", type=Path, help="Optional ZIP member to source-LOD mapping")
    parser.add_argument("--takeshiba", type=Path, help="Official Takeshiba sample CityGML ZIP")
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 17))
    args = parser.parse_args()
    inventory = json.loads(args.inventory.read_bytes()) if args.inventory else None
    os.environ.setdefault("PXR_WORK_THREAD_LIMIT", "1")
    print(prepare(args.base, args.output, args.citygml, inventory, args.takeshiba, args.workers), flush=True)


if __name__ == "__main__":
    main()
