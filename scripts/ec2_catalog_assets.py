"""Read authenticated, immutable PLATEAU assets from private S3 byte-range packs."""

from base64 import b64encode
from contextlib import closing
from hashlib import sha256
import json
import re

from ec2_map_data import GLB, GZIP, SHA256, USDZ, USDZ_FORMAT, MapDataError, response


PREFIX = "assets/v1"
MAX_ASSET_BODY = 711_000
MAX_INDEX_BYTES = 1024**2
MAX_PACK_BYTES = 1024**3
MAX_TILES = 4096
PACKS = {
    "plans": ("plans.pack", "application/geo+json"),
    "overview": ("overview.pack", GLB),
}
TILE = re.compile(r"[0-9]{8}")


def validate_index(document, revision):
    if (type(document["schema"]) is not int or document["schema"] != 1 or
            document["map_manifest_sha256"] != revision or document["packs"].keys() != PACKS.keys()):
        raise ValueError("Invalid PLATEAU asset index")
    for label, pack in document["packs"].items():
        size, tiles = pack["bytes"], pack["tiles"]
        if type(size) is not int or not 0 < size <= MAX_PACK_BYTES or not 0 < len(tiles) <= MAX_TILES:
            raise ValueError(f"Invalid PLATEAU {label} pack")
        end = 0
        for tile, asset in sorted(tiles.items(), key=lambda item: item[1][0]):
            start, length, etag = asset
            if (not TILE.fullmatch(tile) or type(start) is not int or start != end
                    or type(length) is not int or not 0 < length <= MAX_ASSET_BODY or not SHA256.fullmatch(etag)):
                raise ValueError(f"Invalid PLATEAU {label} pack index")
            end += length
        if end != size:
            raise ValueError(f"Invalid PLATEAU {label} pack size")
    if document["packs"]["plans"]["tiles"].keys() != document["packs"]["overview"]["tiles"].keys():
        raise ValueError("PLATEAU pack coverage differs")
    return document["packs"]


class PlateauAssets:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket
        self.cached = None

    def read_index(self, revision):
        if self.cached is not None and self.cached[0] == revision:
            return self.cached[1]
        src = self.client.get_object(Bucket=self.bucket, Key=f"{PREFIX}/{revision}/index.json",
                                     ChecksumMode="ENABLED")
        with closing(src["Body"]) as stream:
            size = src["ContentLength"]
            if type(size) is not int or not 0 < size <= MAX_INDEX_BYTES:
                raise ValueError("Invalid PLATEAU asset index size")
            body = stream.read(size + 1)
        if len(body) != size or b64encode(sha256(body).digest()).decode() != src.get("ChecksumSHA256"):
            raise ValueError("Invalid PLATEAU asset index checksum")
        index = validate_index(json.loads(body), revision)
        self.cached = (revision, index)
        return index

    def data(self, revision, key, start, length, etag, total):
        end = start + length - 1
        src = self.client.get_object(Bucket=self.bucket, Key=f"{PREFIX}/{revision}/{key}",
                                     Range=f"bytes={start}-{end}")
        with closing(src["Body"]) as stream:
            if src.get("ContentRange") != f"bytes {start}-{end}/{total}" or src.get("ContentLength") != length:
                raise ValueError("Unexpected PLATEAU asset range")
            body = stream.read(length + 1)
        if len(body) != length or not body.startswith(GZIP) or sha256(body).hexdigest() != etag:
            raise ValueError("PLATEAU asset verification failed")
        return body

    def serve(self, path, fields, revision, headers, mesh_format=None):
        tile = fields.get("tile", "")
        if path == "/v1/plateau/buildings":
            label = "plans"
        elif path == "/v1/plateau/mesh" and fields.get("lod") == "overview":
            label = "overview"
        else:
            raise MapDataError(400, "invalid_plateau_tile")
        if not TILE.fullmatch(tile):
            raise MapDataError(400, "invalid_plateau_tile")
        if not SHA256.fullmatch(revision):
            raise MapDataError(503, "map_data_unavailable")
        filename, mime = PACKS[label]
        if label == "overview":
            if mesh_format == USDZ_FORMAT:
                mime = USDZ
            elif fields.get("format") == "usdz":
                raise MapDataError(404, "map_tile_not_found")
        try:
            pack = self.read_index(revision)[label]
        except Exception as exc:
            raise MapDataError(503, "map_data_unavailable") from exc
        if tile not in pack["tiles"]:
            raise MapDataError(404, "map_tile_not_found")
        start, length, etag = pack["tiles"][tile]
        status, body, mime, outgoing = response(b"", mime, headers, 86400, [("Content-Encoding", "gzip")], etag)
        if status == 200:
            try:
                body = self.data(revision, filename, start, length, etag, pack["bytes"])
            except Exception as exc:
                raise MapDataError(503, "map_data_unavailable") from exc
        return status, body, mime, outgoing
