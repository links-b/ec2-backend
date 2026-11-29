"""Serve precomputed GI geometry and textures on the regional API."""

import json
from pathlib import Path
import re
import sqlite3

from ec2_format import INTERVAL, SLOT_PATTERN, time_of, utc
from ec2_map_data import (GLB, MAX_ASSET_BYTES, SHA256, MapDataError, encode_json, overlaps, parse_bbox,
                          read_query, reader, response)


ROUTES = frozenset(("/v1/lighting/slots", "/v1/lighting/tiles", "/v1/lighting/mesh", "/v1/lighting/texture"))
SURFACES = frozenset(("building", "ground"))
TEXTURE_TYPES = {"ktx2": "image/ktx2", "png": "image/png"}


class LightmapDataError(MapDataError):
    pass


def timestamp(value):
    try:
        if not SLOT_PATTERN.fullmatch(value):
            raise ValueError
        stamp = time_of(value)
        if stamp % INTERVAL:
            raise ValueError
    except ValueError as exc:
        raise LightmapDataError(400, "invalid_lighting_slot") from exc
    return stamp


def surface_query(data):
    tile, surface = data.get("tile", ""), data.get("surface", "")
    if not re.fullmatch(r"[0-9]{8}", tile) or surface not in SURFACES:
        raise LightmapDataError(400, "invalid_lighting_surface")
    return tile, surface


def immutable(body, content_type, headers, max_age, etag, extras=()):
    status, payload, kind, cache = response(body, content_type, headers, max_age, extras, etag)
    return status, payload, kind, [
        (name, f"{value}, immutable" if name == "Cache-Control" else value) for name, value in cache
    ]


def tile_metadata(encoded):
    tile = json.loads(encoded)
    for surface in tile.get("surfaces", {}).values():
        for texture in surface.get("textures", {}).values():
            # Releases made before per-format resizing stored the common dimensions once.
            texture.setdefault("width", surface["width"])
            texture.setdefault("height", surface["height"])
    return tile


class LightmapData:
    def __init__(self, root):
        self.root = Path(root)

    def handle(self, path, query, headers, charge):
        try:
            release = self.root.resolve(strict=True)
            if path == "/v1/lighting/slots":
                charge(1)
                read_query(query, set())
                return self.slots(release, headers)
            if path == "/v1/lighting/tiles":
                charge(1)
                fields = read_query(query, {"slot", "bbox"})
                return self.tiles(release, fields, headers)
            if path == "/v1/lighting/mesh":
                charge(8)
                fields = read_query(query, {"tile", "surface", "atlas"})
                return self.mesh(release, fields, headers)
            if path == "/v1/lighting/texture":
                charge(8)
                fields = read_query(query, {"slot", "tile", "surface", "format", "revision"})
                return self.texture(release, fields, headers)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise LightmapDataError(503, "lighting_data_unavailable") from exc
        raise LightmapDataError(404, "unknown_route")

    @staticmethod
    def slot_path(release, slot):
        stamp = timestamp(slot)
        path = release / "slots" / f"{slot}.sqlite3"
        if not path.is_file():
            raise LightmapDataError(404, "lighting_slot_not_found")
        return path, stamp

    @staticmethod
    def slots(release, headers):
        names = []
        directory = release / "slots"
        if directory.is_dir():
            for file in directory.glob("*.sqlite3"):
                try:
                    if file.is_file():
                        names.append((timestamp(file.stem), file.stem))
                except LightmapDataError:
                    continue
        names = [name for _, name in sorted(names, reverse=True)[:48]]
        return response(encode_json({"slots_utc": names}), "application/json", headers, 60)

    def tiles(self, release, fields, headers):
        slot = fields.get("slot", "")
        path, stamp = self.slot_path(release, slot)
        bbox = parse_bbox(fields["bbox"]) if "bbox" in fields else None
        with reader(path) as db:
            rows = db.execute("SELECT metadata FROM tiles ORDER BY tile")
            tiles = [tile_metadata(encoded) for encoded, in rows]
        mode = tiles[0].get("method", "diffuse-path-tracing") if tiles else "diffuse-path-tracing"
        matches = [tile for tile in tiles if bbox is None or overlaps(bbox, tile["bounds"])]
        doc = {"slot": slot, "time_utc": utc(stamp).isoformat(), "model": mode,
               "color": {"output_space": "sRGB", "tone_mapping": "reinhard",
                         "meaning": "modeled diffuse surface appearance"},
               "texcoord": "TEXCOORD_1", "texture_origin": "top-left",
               "material": "unlit", "tiles": matches,
               "source": {"geometry": "https://www.geospatial.jp/ckan/dataset/plateau-tokyo23ku-2022",
                          "license": "https://www.mlit.go.jp/plateau/site-policy/",
                          "attribution": "Derived from Project PLATEAU (MLIT), Tokyo 23 wards, 2022"}}
        return response(encode_json(doc), "application/json", headers, 300)

    @staticmethod
    def mesh(release, fields, headers):
        tile, surface = surface_query(fields)
        atlas = fields.get("atlas", "")
        if not re.fullmatch(r"[0-9a-f]{64}", atlas):
            raise LightmapDataError(400, "invalid_lighting_atlas")
        with reader(release / "geometry.sqlite3") as db:
            result = db.execute("SELECT body,etag FROM meshes WHERE tile=? AND atlas=? AND surface=? "
                                "AND length(body)<=?", (tile, atlas, surface, MAX_ASSET_BYTES)).fetchone()
        if result is None:
            raise LightmapDataError(404, "lighting_tile_not_found")
        body, etag = result
        return immutable(body, GLB, headers, 31536000, etag, [("Content-Encoding", "gzip")])

    def texture(self, release, fields, headers):
        tile, surface = surface_query(fields)
        fmt = fields.get("format", "ktx2")
        if fmt not in TEXTURE_TYPES:
            raise LightmapDataError(400, "invalid_lighting_format")
        revision = fields.get("revision")
        if revision is not None and not re.fullmatch(r"[0-9a-f]{64}", revision):
            raise LightmapDataError(400, "invalid_lighting_revision")
        path, _ = self.slot_path(release, fields.get("slot", ""))
        with reader(path) as db:
            result = db.execute("SELECT body,etag,atlas FROM textures WHERE tile=? AND surface=? AND format=? "
                                "AND length(body)<=?", (tile, surface, fmt, MAX_ASSET_BYTES)).fetchone()
        if result is None:
            raise LightmapDataError(404, "lighting_tile_not_found")
        body, etag, atlas = result
        if not isinstance(atlas, str) or not SHA256.fullmatch(atlas):
            raise ValueError("Invalid stored lighting atlas")
        extra = [("X-Lighting-Atlas", atlas)]
        if revision is not None:
            if revision != etag:
                raise LightmapDataError(404, "lighting_texture_revision_not_found")
            return immutable(body, TEXTURE_TYPES[fmt], headers, 86400, etag, extra)
        return response(body, TEXTURE_TYPES[fmt], headers, 300, extra, etag)
