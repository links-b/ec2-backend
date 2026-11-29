#!/usr/bin/env python3
"""Normalize the Hikagemichi handoff into render-only Azabudai anchors."""

import argparse
from collections import defaultdict
from hashlib import file_digest, sha256
import json
import math
from pathlib import Path
import re
import subprocess


SOURCE_ROOT = "handoff/hikagemichi/azabudai"
SOURCE_REPOSITORY = "https://github.com/links-b/ec2-backend"
SOURCE_REVISION = "51efe41ad44fdd57d0d672e5d6dd08ed7fa2af92"
OSM_ID = re.compile(r"(node|way|relation)/([0-9]+)")
MARKED = {"marked", "zebra"}


def git(*args):
    return subprocess.check_output(["git", *args]).decode()


def handoff(revision, name):
    return json.loads(git("show", f"{revision}:{SOURCE_ROOT}/{name}.json"))


def coordinates(row):
    lon, lat = row["lng"], row["lat"]
    if (type(lon) not in (int, float) or type(lat) not in (int, float)
            or not -180 <= lon <= 180 or not -90 <= lat <= 90):
        raise ValueError("invalid WGS84 placement")
    return round(lon, 7), round(lat, 7)


def placement(identifier, kind, row, source):
    lon, lat = coordinates(row)
    item = {"id": identifier, "kind": kind, "lon": lon, "lat": lat, "confidence": "low", "source": source}
    if row.get("level"):
        item["level"] = row["level"]
    return item


def osm_reference(row):
    sources = [entry.removeprefix("OSM ") for entry in row["sources"] if entry.startswith("OSM ")]
    if len(sources) != 1 or not OSM_ID.fullmatch(sources[0]):
        raise ValueError(f"invalid OSM reference in {row['slug']}")
    return sources[0]


def crossing_marking(row, survey):
    assessed = (survey.get("read") or {}).get("crosswalk_marking")
    if assessed in {"yes", "no"}:
        return assessed, "hikagemichi_survey"
    tagged = set((row.get("crossing") or "").split(";"))
    if "unmarked" in tagged:
        return "no", "osm_tag"
    if tagged & MARKED:
        return "yes", "osm_tag"
    return "unknown", None


def normalize(revision):
    nodes = handoff(revision, "nodes")["nodes"]
    osm = {row["osm"]: row for row in handoff(revision, "osm_landmarks")["landmarks"]}
    surveys = handoff(revision, "survey_crossings")["crossings"]
    entrances = handoff(revision, "entrances_derived")["entrances"]
    better = {osm_reference(row) for row in nodes if row["kind"] in {"station_exit", "elevator"}}
    items = []
    for row in nodes:
        source = osm_reference(row)
        kind = row["kind"]
        if kind == "vertical" and source in better:
            continue
        item = placement(row["slug"], kind, row, f"OSM {source}")
        if kind == "crossing":
            osm_row = osm.get(source, {})
            if osm_row.get("crossing") == "no":
                continue
            value, basis = crossing_marking(osm_row, surveys.get(source, {}))
            item["marking"] = value
            if basis:
                item["marking_source"] = basis
        items.append(item)

    for reference, row in osm.items():
        kind = {"highway=steps": "steps", "highway=traffic_signals": "traffic_signal"}.get(row["kind"])
        if not kind:
            continue
        if not OSM_ID.fullmatch(reference):
            raise ValueError(f"invalid OSM reference: {reference}")
        source = f"OSM {reference}"
        item = placement(f"osm-{kind}-{reference.replace('/', '-')}", kind, row, source)
        if row.get("layer"):
            item["layer"] = row["layer"]
        items.append(item)

    seen_entrances = set()
    for facility, entries in sorted(entrances.items()):
        for row in entries:
            coordinate = coordinates(row)
            if coordinate in seen_entrances:
                continue
            seen_entrances.add(coordinate)
            token = sha256(f"{facility}:{coordinate[0]:.7f},{coordinate[1]:.7f}".encode()).hexdigest()[:16]
            items.append(placement(f"entrance-{token}", "entrance", row,
                                   f"Hikagemichi entrance viewpoint {facility}"))
    items.sort(key=lambda item: item["id"])
    if len({item["id"] for item in items}) != len(items):
        raise ValueError("duplicate placement IDs")
    return items


def local_tangent(anchor, points):
    metres_x = 111_195 * math.cos(math.radians(anchor[1]))
    origin = [((lon - anchor[0]) * metres_x, (lat - anchor[1]) * 111_195) for lon, lat in points]
    segments = []
    for (x, y), (end_x, end_y) in zip(origin, origin[1:]):
        dx, dy = end_x - x, end_y - y
        length_sq = dx * dx + dy * dy
        if length_sq < .01:
            continue
        fraction = min(1.0, max(0.0, -(x * dx + y * dy) / length_sq))
        distance = math.hypot(x + dx * fraction, y + dy * fraction)
        segments.append((distance, math.degrees(math.atan2(dx, dy))))
    return min(segments) if segments else (math.inf, 0)


def uphill(incline):
    if incline in {"up", "down"}:
        return 1 if incline == "up" else -1
    if re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)[%°]?", incline):
        value = float(incline.rstrip("%°"))
        return (value > 0) - (value < 0)
    return 0


def add_bearings(path, items):
    # Build-time only, using two streaming passes and retaining only feature nodes.
    import osmium

    stairs = {int(x["source"].split("/")[-1]): x for x in items if x["kind"] == "steps"}
    crossings = {int(x["source"].split("/")[-1]): x for x in items if x["kind"] == "crossing"}
    stair_ways, crossing_ways = {}, defaultdict(list)
    wanted = set()

    class SelectWays(osmium.SimpleHandler):
        def way(self, way):
            if way.id in stairs and way.tags.get("highway") == "steps":
                refs = tuple(node.ref for node in way.nodes)
                stair_ways[way.id] = refs, uphill(way.tags.get("incline", ""))
                wanted.update(refs)
            if way.tags.get("footway") == "crossing":
                refs = tuple(node.ref for node in way.nodes)
                for identifier in crossings.keys() & set(refs):
                    crossing_ways[identifier].append(refs)
                    wanted.update(refs)

    points = {}

    class SelectNodes(osmium.SimpleHandler):
        def node(self, node):
            if node.id in wanted and node.location.valid():
                points[node.id] = node.location.lon, node.location.lat

    SelectWays().apply_file(str(path))
    SelectNodes().apply_file(str(path))
    for identifier, (refs, direction) in stair_ways.items():
        if not all(node in points for node in refs):
            continue
        item = stairs[identifier]
        distance, heading = local_tangent((item["lon"], item["lat"]), [points[node] for node in refs])
        if distance <= 20:
            if direction < 0:
                heading += 180
            period = 360 if direction else 180
            item["heading_deg"] = round(heading % period, 2) % period
            item["heading_source"] = "osm_way_incline" if direction else "osm_way_axis"
    for identifier, ways in crossing_ways.items():
        if len(ways) != 1 or not all(node in points for node in ways[0]):
            continue
        item = crossings[identifier]
        distance, heading = local_tangent((item["lon"], item["lat"]), [points[node] for node in ways[0]])
        if distance <= 8:
            item["heading_deg"] = round(heading % 180, 2) % 180
            item["heading_source"] = "osm_crossing_way_axis"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ref", default=SOURCE_REVISION, help="Git revision containing the Hikagemichi handoff")
    parser.add_argument("--osm-pbf", type=Path, help="Dated local OSM PBF for geometry-derived bearings (PyOsmium)")
    args = parser.parse_args()
    revision = git("rev-parse", "--verify", f"{args.ref}^{{commit}}").strip()
    items = normalize(revision)
    document = {"schema": 1, "source_revision": revision,
                "source_url": f"{SOURCE_REPOSITORY}/tree/{revision}/{SOURCE_ROOT}",
                "attribution": ["© OpenStreetMap contributors", "Hikagemichi",
                                "LINKS:POWER of DATA x DATA 2026ハッカソンイベント"],
                "placements": items}
    if args.osm_pbf:
        add_bearings(args.osm_pbf, items)
        with args.osm_pbf.open("rb") as stream:
            document["osm_pbf_sha256"] = file_digest(stream, "sha256").hexdigest()
    args.output.write_text(json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
