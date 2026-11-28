"""Bounded offline lookup and shortest-path walking over a versioned OSM extract."""

from contextlib import closing
from heapq import heappop, heappush
import json
import math
from pathlib import Path
import re
import sqlite3
from threading import BoundedSemaphore, Lock
from time import monotonic
import unicodedata
from urllib.parse import parse_qsl

import numpy as np


E7 = 10_000_000
METRES_PER_Y = 111_195.0
METRES_PER_X = METRES_PER_Y * math.cos(math.radians(35.75))
GRID = 20_000
GRID_STRIDE = 200_000
MAX_SNAP_M = 150
MAX_DIRECT_M = 12_000
MAX_PATH_M = 25_000
MAX_EXPANSIONS = 180_000
MAX_VISIT_SECONDS = 1.35
SNAP_BAND_M = 30
MAX_SNAP_PER_BAND = 32
SNAP_COST = 5
MAX_GEOMETRY_POINTS = 8000
ATTRIBUTION = "© OpenStreetMap contributors"
SEARCH_PATH = "/v1/places/search"
ROUTE_PATH = "/v1/routes/walking"


class PedestrianError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(code)


def normalize_name(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join("".join(char if char.isalnum() else " " for char in value).split())


def parameters(query, allowed, required):
    try:
        raw = parse_qsl(query, strict_parsing=True, keep_blank_values=True,
                        max_num_fields=len(allowed), errors="strict")
        fields = dict(raw)
        if len(fields) != len(raw) or not required <= fields.keys() <= allowed:
            raise ValueError
        return fields
    except ValueError:
        raise PedestrianError(400, "invalid_query") from None


def coord(fields, lat, lon):
    try:
        if any(not re.fullmatch(r"[+-]?[0-9]{1,3}(?:\.[0-9]{1,10})?", fields[key])
               for key in (lat, lon)):
            raise ValueError
        y, x = (float(fields[key]) for key in (lat, lon))
        if not (-90 <= y <= 90 and -180 <= x <= 180):
            raise ValueError
        return x, y
    except ValueError:
        raise PedestrianError(400, "invalid_coordinate") from None


def distance(left, right):
    return math.hypot((left[0] - right[0]) * METRES_PER_X, (left[1] - right[1]) * METRES_PER_Y)


def geography(point):
    return [round(float(number), 7) for number in point]


def format_collection(source, features, **extra):
    return {"type": "FeatureCollection", "source": source, "attribution": ATTRIBUTION, "features": features, **extra}


def snap_keys(points):
    bins = np.floor_divide(points, GRID).astype("i8")
    return bins[..., 1] * GRID_STRIDE + bins[..., 0]


class PedestrianData:
    def __init__(self, root):
        self.root = Path(root)
        self.loaded_root = self.source = self.bounds = self.graph = None
        self.lock = Lock()
        self.route_worker = BoundedSemaphore(1)

    def dataset(self, routing=False):
        try:
            resolved = self.root.resolve(strict=True)
            with self.lock:
                if self.loaded_root != resolved:
                    data = json.loads((resolved / "metadata.json").read_text())
                    if data["schema"] != 1:
                        raise ValueError("OSM index schema mismatch")
                    self.source, self.bounds = data["source"], data["bounds"]
                    self.loaded_root, self.graph = resolved, None
                if routing and self.graph is None:
                    self.graph = WalkingGraph(resolved)
                return self.loaded_root, self.source, self.bounds, self.graph
        except (OSError, ValueError, KeyError):
            raise PedestrianError(503, "osm_data_unavailable") from None

    @staticmethod
    def check_bounds(point, bounds):
        if not (bounds[0] <= point[0] <= bounds[2] and bounds[1] <= point[1] <= bounds[3]):
            raise PedestrianError(422, "outside_osm_coverage")

    def search(self, query):
        fields = parameters(query, {"q", "limit", "lat", "lon"}, {"q"})
        raw = fields["q"].strip()
        normalized = normalize_name(raw)
        anchor = fields.keys() & {"lat", "lon"}
        if not 2 <= len(raw) <= 80 or len(normalized) < 2 or len(anchor) == 1:
            raise PedestrianError(400, "invalid_search")
        limit = fields.get("limit", "8")
        if not re.fullmatch(r"(?:[1-9]|1[0-9]|20)", limit):
            raise PedestrianError(400, "invalid_limit")
        nearby = coord(fields, "lat", "lon") if "lat" in fields else None
        root, source, bounds, _ = self.dataset()
        if nearby:
            self.check_bounds(nearby, bounds)
        station_name = (normalized.removesuffix(" station") if normalized.endswith(" station")
                        else normalized.removesuffix("駅") if normalized.endswith("駅") else "")
        try:
            uri = (root / "places.sqlite3").as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                candidates = db.execute(
                    """SELECT place_id, MAX(rank) FROM (
                        SELECT place_id, CASE WHEN name = ? THEN 3 ELSE 2 END AS rank
                        FROM (SELECT name, place_id FROM names
                              WHERE name >= ? AND name < ? ORDER BY name LIMIT 1500)
                        UNION ALL
                        SELECT place_id, 4 FROM (
                              SELECT place_id FROM names JOIN places ON place_id = places.id
                              WHERE names.name = ? AND places.category IN
                              ('railway/station', 'railway/halt', 'public_transport/station') LIMIT 100)
                        UNION ALL
                        SELECT place_id, 1 FROM (
                              SELECT place_id FROM name_fts WHERE name_fts MATCH ?
                              AND instr(name, ?) > 0 LIMIT 1500)
                    ) GROUP BY place_id""",
                    (normalized, normalized, normalized + chr(0x10FFFF), station_name, gram_query(normalized), normalized),
                ).fetchall()
                if not candidates:
                    return format_collection(source, [])
                ranks = dict(candidates)
                # Read `places` in bounded batches, supported by even older SQLite variable limits.
                records = []
                for offset in range(0, len(candidates), 500):
                    ids = [place_id for place_id, _ in candidates[offset:offset + 500]]
                    binds = ",".join("?" for _ in ids)
                    records.extend(db.execute(f"""SELECT id, osm_type, osm_id, name, category, lon, lat, priority
                                                  FROM places WHERE id IN ({binds})""", ids))
        except sqlite3.Error:
            raise PedestrianError(503, "osm_data_unavailable") from None

        def rank(row):
            key, _, _, name, _, lon, lat, priority = row
            proximity = distance(nearby, (lon, lat)) if nearby else 0
            return -ranks[key], -priority, proximity, name, key

        features = []
        for _, kind, osm_id, name, category, lon, lat, _ in sorted(records, key=rank)[:int(limit)]:
            props = {"name": name, "category": category, "osm_type": kind, "osm_id": osm_id}
            if nearby:
                props["distance_m"] = round(distance(nearby, (lon, lat)))
            features.append({"type": "Feature", "id": f"{kind}/{osm_id}", "properties": props,
                             "geometry": {"type": "Point", "coordinates": geography((lon, lat))}})
        return format_collection(source, features)

    def route(self, query):
        fields = parameters(query, {"from_lat", "from_lon", "to_lat", "to_lon"},
                            {"from_lat", "from_lon", "to_lat", "to_lon"})
        start, end = coord(fields, "from_lat", "from_lon"), coord(fields, "to_lat", "to_lon")
        if distance(start, end) > MAX_DIRECT_M:
            raise PedestrianError(422, "route_span_too_large")
        _, source, bounds, graph = self.dataset(routing=True)
        self.check_bounds(start, bounds)
        self.check_bounds(end, bounds)
        if not self.route_worker.acquire(blocking=False):
            raise PedestrianError(503, "walking_route_busy")
        try:
            line, length, first_snap, last_snap = graph.route(start, end)
        finally:
            self.route_worker.release()
        props = {"distance_m": round(length, 1), "estimated_duration_s": round(length / 1.3),
                 "start_snap_m": round(first_snap, 1), "end_snap_m": round(last_snap, 1)}
        feature = {"type": "Feature", "geometry": {"type": "LineString", "coordinates": line},
                   "properties": props}
        return format_collection(source, [feature], profile="walking")


def grams(value):
    return " ".join(f"g{ord(a):06x}{ord(b):06x}" for a, b in zip(value, value[1:]))


def gram_query(value):
    return " AND ".join(dict.fromkeys(grams(value).split()))


class WalkingGraph:
    def __init__(self, root):
        (self.nodes, self.edges, self.adjacency, self.offsets, self.snap_edges, self.snap_keys) = (
            np.load(root / f"{name}.npy", mmap_mode="r", allow_pickle=False)
            for name in ("nodes", "edges", "adjacency", "offsets", "snap_edges", "snap_keys")
        )

    def point(self, vertex):
        x, y = self.nodes[vertex]
        return float(x) / E7, float(y) / E7

    def snaps(self, point):
        x, y = (int(value * E7) // GRID for value in point)
        keys = np.array([(y + dy) * GRID_STRIDE + x + dx for dy in (-1, 0, 1) for dx in (-1, 0, 1)])
        low = np.searchsorted(self.snap_keys, keys, side="left")
        high = np.searchsorted(self.snap_keys, keys, side="right")
        found = np.concatenate([self.snap_edges[a:b] for a, b in zip(low, high)])
        if not len(found):
            raise PedestrianError(422, "no_walkable_segment")
        segments = self.nodes[self.edges[found, :2]].astype("f8") / E7
        relative = (segments - point) * (METRES_PER_X, METRES_PER_Y)
        left = relative[:, 0]
        vector = relative[:, 1] - left
        lengths = np.sum(vector * vector, axis=1)
        t = np.clip(np.divide(-np.sum(left * vector, axis=1), lengths,
                              out=np.zeros_like(lengths), where=lengths > 0), 0.0, 1.0)
        offsets = np.sum((left + t[:, None] * vector) ** 2, axis=1)
        nearby = np.flatnonzero(offsets <= MAX_SNAP_M**2)
        if not len(nearby):
            raise PedestrianError(422, "no_walkable_segment")
        options, bins, bands = [], {}, {}
        for index in nearby[np.argsort(offsets[nearby], kind="stable")]:
            error = math.sqrt(offsets[index])
            band = int(error / SNAP_BAND_M)
            if bands.get(band, 0) == MAX_SNAP_PER_BAND:
                continue
            edge = int(found[index])
            along = float(t[index])
            snapped = tuple(segments[index, 0] + along * (segments[index, 1] - segments[index, 0]))
            key = (int(snapped[0] * METRES_PER_X / 8), int(snapped[1] * METRES_PER_Y / 8))
            if bins.get(key, 0) >= 2:
                continue
            bins[key] = bins.get(key, 0) + 1
            bands[band] = bands.get(band, 0) + 1
            options.append((edge, along, snapped, error))
        return options

    def exits(self, edge, t, incoming=False):
        left, right, mask = map(int, self.edges[edge])
        length = distance(self.point(left), self.point(right))
        exits = {}
        # A point at a graph vertex can use any incident legal edge.
        if mask & (1 if incoming else 2) or t <= 1e-8:
            exits[left] = length * t
        if mask & (2 if incoming else 1) or t >= 1 - 1e-8:
            exits[right] = length * (1 - t)
        return exits

    def connectors(self, options, incoming):
        neighbors = {}
        for option in options:
            edge, along, _, error = option
            for node, cost in self.exits(edge, along, incoming=incoming).items():
                total = cost + SNAP_COST * error
                if node not in neighbors or total < neighbors[node][0]:
                    neighbors[node] = (total, option)
        return neighbors

    def route(self, start, end):
        first, last = self.snaps(start), self.snaps(end)
        deadline = monotonic() + MAX_VISIT_SECONDS
        try:
            closest = self.search(first[:1], last[:1], end, min(deadline, monotonic() + .22), 30_000)
            if closest is not None:
                return closest
        except PedestrianError as error:
            if error.code != "route_search_limit":
                raise
        spread = max(5, distance(start, end) * .35)
        first = [option for option in first if option[3] <= max(first[0][3], spread)]
        last = [option for option in last if option[3] <= max(last[0][3], spread)]
        route = self.search(first, last, end, deadline, MAX_EXPANSIONS)
        if route is None:
            raise PedestrianError(404, "walking_route_not_found")
        return route

    def search(self, first, last, end, deadline, max_expansions):
        starts, ends = self.connectors(first, False), self.connectors(last, True)
        best_cost, end_vertex, direct = MAX_PATH_M + 2 * MAX_SNAP_M * SNAP_COST, None, None
        incoming = {option[0]: option for option in last}
        for edge, t0, p0, first_error in first:
            if edge in incoming:
                _, t1, p1, last_error = incoming[edge]
                direction = 1 if t1 >= t0 else 2
                length = distance(p0, p1)
                cost = length + SNAP_COST * (first_error + last_error)
                if cost < best_cost and (self.edges[edge, 2] & direction or t0 == t1):
                    direct = [geography(p0), geography(p1)], length, first_error, last_error
                    best_cost = cost
        next_nodes = [(cost + distance(self.point(node), end), cost, node) for node, (cost, _) in starts.items()]
        next_nodes.sort()
        previous = {node: None for node in starts}
        best = {node: cost for node, (cost, _) in starts.items()}
        expansions = 0
        while next_nodes:
            priority, cost, vertex = heappop(next_nodes)
            if priority >= best_cost:
                break
            if cost > best[vertex]:
                continue
            if vertex in ends and cost + ends[vertex][0] < best_cost:
                best_cost, end_vertex = cost + ends[vertex][0], vertex
            expansions += 1
            if expansions > max_expansions or (expansions % 128 == 0 and monotonic() > deadline):
                raise PedestrianError(422, "route_search_limit")
            origin = self.point(vertex)
            for adjacent in self.adjacency[self.offsets[vertex]:self.offsets[vertex + 1]]:
                neighbor = int(adjacent)
                target = self.point(neighbor)
                total = cost + distance(origin, target)
                if total >= best.get(neighbor, best_cost):
                    continue
                estimate = total + distance(target, end)
                if estimate < best_cost:
                    previous[neighbor], best[neighbor] = vertex, total
                    heappush(next_nodes, (estimate, total, neighbor))
        if end_vertex is None:
            return direct
        _, _, p1, last_error = ends[end_vertex][1]
        result = [geography(p1)]
        while end_vertex is not None:
            if len(result) > MAX_GEOMETRY_POINTS:
                raise PedestrianError(422, "route_search_limit")
            point = geography(self.point(end_vertex))
            if result[-1] != point:
                result.append(point)
            if previous[end_vertex] is None:
                break
            end_vertex = previous[end_vertex]
        _, _, p0, first_error = starts[end_vertex][1]
        length = best_cost - SNAP_COST * (first_error + last_error)
        if length > MAX_PATH_M:
            raise PedestrianError(422, "route_search_limit")
        first = geography(p0)
        if result[-1] != first or len(result) == 1:
            result.append(first)
        return result[::-1], max(0, length), first_error, last_error
