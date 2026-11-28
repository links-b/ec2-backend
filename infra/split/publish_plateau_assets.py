#!/usr/bin/python3
"""Publish immutable, range-addressable PLATEAU packs from a verified EC2 map release."""

import argparse
from base64 import b64encode
from contextlib import closing
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from publish_map_catalog import BUCKET, ROOT, SHA256, active_map, read_bounded


PREFIX = "assets/v1"
MAX_ASSET_BODY = 711_000
MAX_INDEX_BYTES = 1024**2
MAX_PACK_BYTES = 1024**3
MAX_TILES = 4096
TILE = re.compile(r"[0-9]{8}")
QUERIES = {
    "plans": "SELECT tile, {column}, etag FROM plans ORDER BY tile",
    "overview": "SELECT tile, {column}, etag FROM meshes WHERE lod='overview' ORDER BY tile",
}


def verified_inputs(release):
    manifest = read_bounded(release / "manifest.json", 65536)
    if sha256(manifest).hexdigest() != release.name:
        raise ValueError("Map manifest checksum mismatch")
    items = json.loads(manifest)["files"]
    files = {item["path"]: item for item in items}
    if len(files) != len(items):
        raise ValueError("Duplicate map manifest paths")
    catalog_file = files["plateau/catalog.json"]
    catalog = read_bounded(release / catalog_file["path"], 2 * 1024**2)
    if len(catalog) != catalog_file["bytes"] or sha256(catalog).hexdigest() != catalog_file["sha256"]:
        raise ValueError("PLATEAU catalog checksum mismatch")
    rows = json.loads(catalog)["tiles"]
    tiles = {row["id"] for row in rows}
    if len(tiles) != len(rows) or not 0 < len(tiles) <= MAX_TILES or any(not TILE.fullmatch(tile) for tile in tiles):
        raise ValueError("Invalid PLATEAU source tile coverage")
    item = files["plateau/buildings.sqlite3"]
    database = release / item["path"]
    if database.resolve(strict=True) != database or database.stat().st_size != item["bytes"]:
        raise ValueError("PLATEAU database path or size differs from manifest")
    digest = sha256()
    with database.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024**2), b""):
            digest.update(chunk)
    if digest.hexdigest() != item["sha256"]:
        raise ValueError("PLATEAU database checksum mismatch")
    return database, tiles


def make_pack(rows, path, expected):
    offset = 0
    digest = sha256()
    tiles = {}
    with path.open("xb") as output:
        for tile, body, etag in rows:
            if (tile not in expected or tile in tiles or not 0 < len(body) <= MAX_ASSET_BODY
                    or offset + len(body) > MAX_PACK_BYTES or not body.startswith(b"\x1f\x8b")
                    or sha256(body).hexdigest() != etag):
                raise ValueError(f"Unsuitable binary asset for Lambda: {path.name} {tile}")
            tiles[tile] = [offset, len(body), etag]
            output.write(body)
            digest.update(body)
            offset += len(body)
    if tiles.keys() != expected:
        raise ValueError(f"Incomplete PLATEAU pack: {path.name}")
    return {"bytes": offset, "tiles": tiles}, digest.digest()


def preflight_assets(release):
    database, expected = verified_inputs(release)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        for label, query in QUERIES.items():
            seen, total = set(), 0
            for tile, length, etag in db.execute(query.format(column="length(body)")):
                if (tile not in expected or tile in seen or not 0 < length <= MAX_ASSET_BODY
                        or not isinstance(etag, str) or not SHA256.fullmatch(etag)):
                    raise ValueError(f"Unsuitable binary asset for Lambda: {label} {tile}")
                seen.add(tile)
                total += length
            if seen != expected or total > MAX_PACK_BYTES:
                raise ValueError(f"Incomplete or oversized PLATEAU pack: {label}")


def create_packs(release, output):
    database, expected = verified_inputs(release)
    document = {"schema": 1, "map_manifest_sha256": release.name, "packs": {}}
    artifacts = []
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        for label, query in QUERIES.items():
            destination = output / f"{label}.pack"
            pack, digest = make_pack(db.execute(query.format(column="body")), destination, expected)
            document["packs"][label] = pack
            artifacts.append((destination, digest, "application/octet-stream"))
    index = output / "index.json"
    data = json.dumps(document, separators=(",", ":")).encode()
    if len(data) > MAX_INDEX_BYTES:
        raise ValueError("PLATEAU pack index exceeds response size limit")
    index.write_bytes(data)
    artifacts.append((index, sha256(data).digest(), "application/json"))
    return artifacts


def publish_assets(bucket, release):
    if not BUCKET.fullmatch(bucket) or not SHA256.fullmatch(release.name):
        raise ValueError("Invalid catalog bucket or map release")
    with TemporaryDirectory(dir=release.parent, prefix=".asset-pack-") as work:
        for path, digest, content_type in create_packs(release, Path(work)):
            subprocess.run([
                "aws", "s3api", "put-object", "--bucket", bucket,
                "--key", f"{PREFIX}/{release.name}/{path.name}", "--body", str(path), "--content-type", content_type,
                "--checksum-algorithm", "SHA256", "--checksum-sha256", b64encode(digest).decode("ascii"),
                "--metadata", f"map-manifest-sha256={release.name}", "--no-cli-pager",
            ], check=True, stdout=subprocess.DEVNULL, timeout=300)
            print(f"Published {path.name} for map {release.name} ({path.stat().st_size} bytes)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument("--expected")
    args = parser.parse_args()
    if args.expected is not None and not SHA256.fullmatch(args.expected):
        parser.error("A lowercase manifest SHA-256 is required")
    with (ROOT / ".static-releases/map/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        publish_assets(args.bucket, active_map(ROOT, args.expected))


if __name__ == "__main__":
    main()
