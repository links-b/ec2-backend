#!/usr/bin/env python3
"""Build immutable walking/search indexes from one dated Geofabrik Kanto PBF.

Install PyOsmium in a separate build environment. The serving runtime needs only
the backend's locked dependencies.
"""

import argparse
from array import array
from contextlib import closing
from hashlib import file_digest, sha256
import json
import math
from pathlib import Path
import sqlite3

import numpy as np
import osmium

from ec2_pedestrian import E7, METRES_PER_X, METRES_PER_Y, grams, normalize_name, snap_keys


# 42 m max segment length permits exact snapping from the same or adjacent 0.002° cells.
MAX_EDGE_M = 42
WALKABLE = {
    "footway", "pedestrian", "living_street", "residential", "unclassified", "service",
    "tertiary", "tertiary_link", "secondary", "secondary_link", "primary", "primary_link",
    "path", "track", "steps", "cycleway", "road", "corridor", "bridleway", "trunk", "trunk_link",
}
MAJOR = {"primary", "primary_link", "secondary", "secondary_link", "trunk", "trunk_link"}
ALLOWED = {"yes", "designated", "permissive", "official"}
BLOCKED = {"no", "private", "use_sidepath", "customers", "delivery", "permit", "agricultural", "forestry"}
FEATURES = (
    ("place", 85),
    ("railway", 82),
    ("tourism", 78),
    ("leisure", 73),
    ("historic", 70),
    ("amenity", 65),
    ("man_made", 58),
    ("natural", 58),
    ("shop", 46),
    ("office", 34),
    ("public_transport", 30),
    ("highway", 18),
    ("building", 12),
)
NAMES = ("name", "name:ja", "name:en", "name:ja-Latn", "official_name", "alt_name", "short_name", "loc_name")


def allows_walking(tags):
    foot = tags.get("foot")
    road = tags.get("highway")
    if (road not in WALKABLE or foot in BLOCKED or tags.get("area") == "yes" or
            tags.get("motorroad") == "yes" or tags.get("construction") or tags.get("proposed")):
        return 0
    if foot not in ALLOWED:
        if (tags.get("access") in BLOCKED or road in {"trunk", "trunk_link", "bridleway"}
                or tags.get("sidewalk") == "separate" or
                road in MAJOR and tags.get("sidewalk") == "no"):
            return 0
    if tags.get("indoor") == "yes" or tags.get("toll:foot") == "yes":
        return 0
    direction = tags.get("oneway:foot")
    forward = direction != "-1" and tags.get("foot:forward") not in BLOCKED
    backward = direction not in {"yes", "1", "true"} and tags.get("foot:backward") not in BLOCKED
    return int(forward) + 2 * int(backward)


def blocks_walk(tags):
    foot = tags.get("foot")
    if foot in ALLOWED:
        return False
    if foot in BLOCKED:
        return True
    return bool(tags.get("barrier") and (tags.get("access") in BLOCKED or tags.get("locked") == "yes"
                or tags.get("barrier") in {"wall", "fence", "hedge", "retaining_wall"}))


def category(tags):
    if tags.get("railway") in {"station", "halt"}:
        return "railway/" + tags["railway"], 95
    if tags.get("amenity") in {"hospital", "university", "townhall"}:
        return "amenity/" + tags["amenity"], 78
    for key, priority in FEATURES:
        if value := tags.get(key):
            return f"{key}/{value}", priority
    if tags.get("boundary") == "administrative":
        return "boundary/administrative", 85
    return None


def center(nodes):
    points = [(node.lon, node.lat) for node in nodes if node.location.valid()]
    if not points:
        return None
    x, y = zip(*points)
    return (min(x) + max(x)) / 2, (min(y) + max(y)) / 2


class Builder(osmium.SimpleHandler):
    def __init__(self, database):
        super().__init__()
        self.database = database
        self.places = []
        self.aliases = []
        self.place_id = 0
        self.vertices = {}
        self.coordinates = array("i")
        self.edges = array("i")
        self.barriers = set()

    def save_place(self, kind, ref, tags, detail, point):
        if point is None:
            return
        name = next((tags[key].strip() for key in NAMES if tags.get(key, "").strip()), "")
        if not name:
            return
        names = set()
        for key in NAMES:
            names.update(filter(None, map(normalize_name, tags.get(key, "").split(";"))))
        # Bound inputs from third-party tags. Strings are returned verbatim as JSON, never as HTML.
        self.place_id += 1
        self.places.append((self.place_id, kind, ref, name[:200], detail[0][:100], *point, detail[1]))
        self.aliases.extend((item, self.place_id) for item in sorted(names) if 2 <= len(item) <= 200)
        if len(self.places) >= 5000:
            self.flush_places()

    def flush_places(self):
        self.database.executemany("INSERT INTO places VALUES (?,?,?,?,?,?,?,?)", self.places)
        self.database.executemany("INSERT INTO names VALUES (?,?)", self.aliases)
        self.database.executemany("INSERT INTO name_fts VALUES (?,?,?)",
                                  ((grams(name), name, ref) for name, ref in self.aliases))
        self.places.clear()
        self.aliases.clear()

    def append_point(self, x, y):
        index = len(self.coordinates) // 2
        self.coordinates.extend((x, y))
        return index

    def vertex(self, node):
        index = self.vertices.get(node.ref)
        if index is None:
            point = node.location
            index = self.append_point(point.x, point.y)
            self.vertices[node.ref] = index
        return index

    def segment(self, first, last, start, end, direction):
        x, y = start.x, start.y
        dx, dy = end.x - x, end.y - y
        length = math.hypot(dx * METRES_PER_X / E7, dy * METRES_PER_Y / E7)
        pieces = math.ceil(length / MAX_EDGE_M)
        if length > 10_000:
            return
        left = first
        for i in range(1, pieces):
            middle = self.append_point(round(x + dx * i / pieces), round(y + dy * i / pieces))
            self.edges.extend((left, middle, direction))
            left = middle
        if length > 0 or first != last:
            self.edges.extend((left, last, direction))

    def node(self, node):
        if node.tags.get("barrier") or node.tags.get("foot") is not None:
            if blocks_walk(node.tags):
                self.barriers.add(node.id)
        if node.location.valid() and (node.tags.get("name") or node.tags.get("name:en") or node.tags.get("name:ja")):
            if detail := category(node.tags):
                self.save_place("node", node.id, node.tags, detail, (node.lon, node.lat))

    def way(self, way):
        tags = way.tags
        if tags.get("name") or tags.get("name:en") or tags.get("name:ja"):
            if detail := category(tags):
                self.save_place("way", way.id, tags, detail, center(way.nodes))
        if not (direction := allows_walking(tags)):
            return
        previous = None
        for node in way.nodes:
            if not node.location.valid() or node.ref in self.barriers:
                previous = None
                continue
            here = self.vertex(node)
            if previous is not None and previous[0] != here:
                self.segment(previous[0], here, previous[1], node.location, direction)
            previous = here, node.location

    def area(self, area):
        if area.from_way() or not (area.tags.get("name") or area.tags.get("name:en") or area.tags.get("name:ja")):
            return
        if detail := category(area.tags):
            outer = [node for ring in area.outer_rings() for node in ring]
            self.save_place("relation", area.orig_id(), area.tags, detail, center(outer))

    def routing(self, output):
        nodes = np.frombuffer(self.coordinates, dtype="i4").reshape(-1, 2)
        edges = np.frombuffer(self.edges, dtype="i4").reshape(-1, 3)
        if not len(edges):
            raise ValueError("No mapped walkable segments in extract")
        used = np.zeros(len(nodes), dtype=bool)
        used[edges[:, :2]] = True
        index = np.cumsum(used, dtype="i4") - 1
        edges[:, :2] = index[edges[:, :2]]
        nodes = nodes[used]
        flip = edges[:, 0] > edges[:, 1]
        edges[flip] = edges[flip][:, [1, 0, 2]]
        edges[flip, 2] = (edges[flip, 2] >> 1) + ((edges[flip, 2] & 1) << 1)
        edges = edges[np.lexsort((edges[:, 1], edges[:, 0]))]
        distinct = np.r_[True, np.any(edges[1:, :2] != edges[:-1, :2], axis=1)]
        masks = np.bitwise_or.reduceat(edges[:, 2], np.flatnonzero(distinct))
        edges = edges[distinct]
        edges[:, 2] = masks
        forward, backward = edges[edges[:, 2] & 1 > 0], edges[edges[:, 2] & 2 > 0]
        starts = np.concatenate((forward[:, 0], backward[:, 1]))
        ends = np.concatenate((forward[:, 1], backward[:, 0]))
        adjacency = ends[np.argsort(starts, kind="stable")]
        offsets = np.r_[0, np.cumsum(np.bincount(starts, minlength=len(nodes)), dtype="u8")].astype("u8")
        keys = snap_keys((nodes[edges[:, 0]].astype("i8") + nodes[edges[:, 1]]) // 2)
        order = np.argsort(keys, kind="stable")
        for name, data in (("nodes", nodes), ("edges", edges), ("adjacency", adjacency),
                           ("offsets", offsets), ("snap_edges", order.astype("i4")), ("snap_keys", keys[order])):
            np.save(output / f"{name}.npy", data, allow_pickle=False)
        return [*(nodes.min(axis=0) / E7).tolist(), *(nodes.max(axis=0) / E7).tolist()], len(nodes), len(edges)


def create_database(database):
    database.executescript("""
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        CREATE TABLE places (
            id INTEGER PRIMARY KEY, osm_type TEXT, osm_id INTEGER, name TEXT, category TEXT,
            lon REAL, lat REAL, priority INTEGER
        );
        CREATE TABLE names (name TEXT, place_id INTEGER);
        CREATE VIRTUAL TABLE name_fts USING fts5(grams, name UNINDEXED, place_id UNINDEXED);
    """)


def build(source, destination, stamp):
    if destination.exists():
        raise ValueError("The index destination must be a new directory")
    destination.mkdir(parents=True)
    pbf_digest = digest(source)
    with closing(sqlite3.connect(destination / "places.sqlite3")) as database:
        create_database(database)
        builder = Builder(database)
        builder.apply_file(source, locations=True, idx="sparse_mem_array")
        builder.flush_places()
        database.execute("CREATE INDEX lookup_names ON names (name, place_id)")
        database.execute("INSERT INTO name_fts(name_fts) VALUES('optimize')")
        database.commit()
    print(f"Indexed {builder.place_id} places", flush=True)
    bounds, vertices, segments = builder.routing(destination)
    source_data = {"name": "OpenStreetMap", "extract": "Geofabrik Kantō", "snapshot_date": stamp,
                   "license": "ODbL-1.0", "attribution_url": "https://www.openstreetmap.org/copyright"}
    metadata = {"schema": 1, "source": source_data, "bounds": bounds, "pbf_sha256": pbf_digest,
                "graph_nodes": vertices, "graph_segments": segments, "places": builder.place_id}
    (destination / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False) + "\n")
    print(json.dumps(metadata), flush=True)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def write_manifest(destination):
    files = [{"path": path.name, "bytes": path.stat().st_size, "sha256": digest(path)}
             for path in sorted(destination.iterdir())]
    manifest = (json.dumps({"files": files}, separators=(",", ":")) + "\n").encode()
    (destination / "manifest.json").write_bytes(manifest)
    print("Manifest SHA256", sha256(manifest).hexdigest(), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pbf", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--snapshot-date", required=True, help="Date identifying the source extract (YYYY-MM-DD)")
    args = parser.parse_args()
    build(args.pbf, args.output, args.snapshot_date)
    write_manifest(args.output)


if __name__ == "__main__":
    main()
