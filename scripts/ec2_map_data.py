"""Read-only PLATEAU meshes and OpenStreetMap vector tiles."""

from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qsl


ROUTES = frozenset(("/v1/plateau/tiles", "/v1/plateau/mesh", "/v1/plateau/buildings",
                    "/v1/osm/tiles", "/v1/osm/tile"))
MVT = "application/vnd.mapbox-vector-tile"
GLB = "model/gltf-binary"
USDZ = "model/vnd.usdz+zip"
USDZ_FORMAT = "USDZ"
DETAIL_LODS = frozenset(("lod2", "lod3", "lod4"))
MAX_ASSET_BYTES = 4 * 1024**2
GZIP = b"\x1f\x8b"
SHA256 = re.compile(r"[0-9a-f]{64}")


class MapDataError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def read_query(query, allowed):
    try:
        pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True,
                          max_num_fields=len(allowed))
    except ValueError as exc:
        raise MapDataError(400, "invalid_map_query") from exc
    fields = dict(pairs)
    if len(pairs) != len(fields) or fields.keys() - allowed or not all(fields.values()):
        raise MapDataError(400, "invalid_map_query")
    return fields


def parse_bbox(value):
    try:
        if len(value) > 100:
            raise ValueError
        west, south, east, north = box = tuple(float(value) for value in value.split(","))
        if not all(map(math.isfinite, box)) or not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
            raise ValueError
        return box
    except ValueError as exc:
        raise MapDataError(400, "invalid_bbox") from exc


def overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def read_integer(value, max_digits):
    if not re.fullmatch(fr"[0-9]{{1,{max_digits}}}", value):
        raise MapDataError(400, "invalid_tile")
    return int(value)


def reader(path):
    # Each request opens a short-lived read-only transaction. An operator can switch the
    # asset release symlink without changing the database underneath an active reader.
    path = path.resolve(strict=True)
    return closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True, timeout=1))


@lru_cache(maxsize=6)
def metadata(path):
    return json.loads(path.read_bytes())


def encode_json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def response(body, content_type, request, max_age, headers=(), etag=None):
    if etag is not None and (not isinstance(etag, str) or not SHA256.fullmatch(etag)):
        raise ValueError("Invalid asset ETag")
    tag = f'"{etag or sha256(body).hexdigest()}"'
    supplied = (item.strip().removeprefix("W/") for item in request.get("If-None-Match", "").split(","))
    validators = [("ETag", tag), ("Cache-Control", f"private, max-age={max_age}")]
    if any(item in ("*", tag) for item in supplied):
        return 304, b"", content_type, validators
    return 200, body, content_type, [*validators, *headers]


class MapData:
    def __init__(self, root):
        self.root = Path(root)

    def handle(self, path, query, headers, charge):
        try:
            # Interpret both metadata and the associated blob in the same generation.
            release = self.root.resolve(strict=True)
            if path == "/v1/plateau/tiles":
                charge(1)
                return self.plateau_tiles(release / "plateau", query, headers)
            if path == "/v1/plateau/mesh":
                charge(8)
                return self.mesh(release / "plateau", query, headers)
            if path == "/v1/plateau/buildings":
                charge(6)
                return self.buildings(release / "plateau", query, headers)
            if path == "/v1/osm/tiles":
                charge(1)
                read_query(query, set())
                document = metadata((release / "osm/tiles.json").resolve(strict=True))
                return response(encode_json(document), "application/json", headers, 300)
            if path == "/v1/osm/tile":
                charge(4)
                return self.osm_tile(release / "osm", query, headers)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise MapDataError(503, "map_data_unavailable") from exc
        raise MapDataError(404, "unknown_route")

    @staticmethod
    def plateau_tiles(root, query, headers):
        fields = read_query(query, {"bbox"})
        data = metadata((root / "catalog.json").resolve(strict=True))
        if "bbox" in fields:
            bbox = parse_bbox(fields["bbox"])
            data = {**data, "tiles": [tile for tile in data["tiles"] if overlaps(bbox, tile["bounds"])]}
        return response(encode_json(data), "application/json", headers, 300)

    @staticmethod
    def mesh(root, query, headers):
        fields = read_query(query, {"tile", "lod", "format", "part"})
        tile, lod = fields.get("tile", ""), fields.get("lod", "full")
        if (not re.fullmatch(r"[0-9]{8}", tile) or lod not in {"full", "overview", "lod1", *DETAIL_LODS}
                or fields.get("format", "usdz") != "usdz"
                or "part" in fields and (lod not in DETAIL_LODS or not re.fullmatch(r"0|[1-9][0-9]{0,3}", fields["part"]))):
            raise MapDataError(400, "invalid_plateau_tile")
        catalog_path = root / "catalog.json"
        mesh_format = metadata(catalog_path.resolve(strict=True)).get("mesh_format") if catalog_path.is_file() else None
        mime = USDZ if mesh_format == USDZ_FORMAT else GLB
        if ("format" in fields or lod in DETAIL_LODS) and mime != USDZ:
            raise MapDataError(404, "map_tile_not_found")
        key = f"{lod}:{fields.get('part', '0')}" if lod in DETAIL_LODS else "full" if lod == "lod1" else lod
        with reader(root / "buildings.sqlite3") as db:
            record = db.execute(
                "SELECT body, etag FROM meshes WHERE tile=? AND lod=? AND length(body)<=?",
                (tile, key, MAX_ASSET_BYTES),
            ).fetchone()
        if record is None:
            raise MapDataError(404, "map_tile_not_found")
        return response(record[0], mime, headers, 86400, [("Content-Encoding", "gzip")], etag=record[1])

    @staticmethod
    def buildings(root, query, headers):
        tile = read_query(query, {"tile"}).get("tile", "")
        if not re.fullmatch(r"[0-9]{8}", tile):
            raise MapDataError(400, "invalid_plateau_tile")
        with reader(root / "buildings.sqlite3") as db:
            record = db.execute("SELECT body, etag FROM plans WHERE tile=? AND length(body)<=?",
                                (tile, MAX_ASSET_BYTES)).fetchone()
        if record is None:
            raise MapDataError(404, "map_tile_not_found")
        return response(record[0], "application/geo+json", headers, 86400,
                        [("Content-Encoding", "gzip")], etag=record[1])

    @staticmethod
    def osm_tile(root, query, headers):
        fields = read_query(query, {"z", "x", "y"})
        z, x, y = (read_integer(fields.get(field, ""), digits)
                   for field, digits in (("z", 2), ("x", 8), ("y", 8)))
        data = metadata((root / "tiles.json").resolve(strict=True))
        if not data["minzoom"] <= z <= data["maxzoom"] or max(x, y) >= 1 << z:
            raise MapDataError(400, "invalid_tile")
        with reader(root / "kanto.mbtiles") as db:
            record = db.execute(
                "SELECT length(tile_data), substr(tile_data,1,?) FROM tiles "
                "WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                (MAX_ASSET_BYTES + 1, z, x, (1 << z) - 1 - y),
            ).fetchone()
        if record is None:
            return 204, b"", MVT, [("Cache-Control", "private, max-age=300")]
        size, body = record
        if size > MAX_ASSET_BYTES:
            raise MapDataError(503, "map_data_unavailable")
        content = [("Content-Encoding", "gzip")] if body.startswith(GZIP) else []
        return response(body, MVT, headers, 86400, content)
