#!/usr/bin/python3
"""Publish both catalogs from the active EC2 map release with one S3 write."""

import argparse
from base64 import b64encode
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory


ROOT = Path("/srv/tokyo-serve")
BUCKET_FILE = Path("/etc/tokyo-map-catalog-bucket")
ASSETS_FLAG = Path("/etc/tokyo-map-catalog-assets-enabled")
KEY = "catalogs/v1/current.json"
MAX_CATALOG_BYTES = 2 * 1024**2
MAX_LAMBDA_RESPONSE_BYTES = 950_000
RESPONSE_FIELDS_RESERVE = 1024
SCHEMA = 1
STAMP = ".catalog-published.json"
SHA256 = re.compile(r"[0-9a-f]{64}")
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
CATALOGS = {"plateau": "plateau/catalog.json", "osm": "osm/tiles.json"}


def read_bounded(path, limit):
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError(f"Unexpected catalog path: {path.name}")
    with path.open("rb") as source:
        payload = source.read(limit + 1)
    if not 0 < len(payload) <= limit:
        raise ValueError(f"Catalog file exceeds its size limit: {path.name}")
    return payload


def active_map(root, expected=None):
    root = root.resolve(strict=True)
    link = root / "map-data"
    release = link.resolve(strict=True)
    if (not link.is_symlink() or release.parent != root / ".static-releases/map" or
            not SHA256.fullmatch(release.name) or (expected is not None and release.name != expected)):
        raise ValueError("Unexpected active map release")
    return release


def export_release(release):
    manifest = read_bounded(release / "manifest.json", 65536)
    if sha256(manifest).hexdigest() != release.name:
        raise ValueError("Active map manifest checksum mismatch")
    catalog_files = json.loads(manifest)["files"]
    entries = {item["path"]: item for item in catalog_files}
    if len(entries) != len(catalog_files):
        raise ValueError("Duplicate active map manifest entries")
    document = {"schema": SCHEMA, "map_manifest_sha256": release.name}
    for key, name in CATALOGS.items():
        raw = read_bounded(release / name, MAX_CATALOG_BYTES)
        item = entries[name]
        if len(raw) != item["bytes"] or sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError(f"Map catalog checksum mismatch: {name}")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError(f"Invalid catalog object: {name}")
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        # The Lambda returns this JSON as a string inside another JSON document.
        wire_body = json.dumps(body, ensure_ascii=True)
        if len(wire_body) + RESPONSE_FIELDS_RESERVE > MAX_LAMBDA_RESPONSE_BYTES:
            raise ValueError(f"Unfiltered map catalog exceeds the Lambda response size limit: {name}")
        document[key] = value
    tiles = document["plateau"].get("tiles")
    if (not isinstance(tiles, list) or len(tiles) > 4096 or
            document["osm"].get("format") != "mvt"):
        raise ValueError("Unsupported map catalog format")
    encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > MAX_CATALOG_BYTES:
        raise ValueError("Map catalog bundle exceeds its size limit")
    return release.name, encoded


def export(root, expected=None):
    return export_release(active_map(root, expected))


def configured_bucket(config=BUCKET_FILE):
    if not config.is_file():
        return None
    bucket = config.read_text().strip()
    if not BUCKET.fullmatch(bucket):
        raise ValueError("Invalid catalog bucket")
    return bucket


def catalog_assets_enabled(flag=ASSETS_FLAG):
    return flag.is_file()


def staged_stamp(path, data):
    with NamedTemporaryFile(dir=path.parent, prefix=f"{STAMP}.", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(json.dumps(data, separators=(",", ":")).encode())
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    return temporary


def publish(bucket, root=ROOT, expected=None, catalog=None, assets_enabled=None):
    if not BUCKET.fullmatch(bucket):
        raise ValueError("Invalid catalog bucket")
    active = active_map(root, expected)
    stamp = active.parent / STAMP
    state = {"bucket": bucket, "key": KEY, "schema": SCHEMA, "revision": active.name}
    if assets_enabled is None:
        assets_enabled = catalog_assets_enabled()
    if assets_enabled:
        state["assets_schema"] = 1
    try:
        if json.loads(read_bounded(stamp, 1024)) == state:
            return False
    except (OSError, ValueError):
        pass
    revision, payload = catalog if catalog is not None else export_release(active)
    if revision != active.name:
        raise ValueError("Map catalog does not match the active release")
    checksum = b64encode(sha256(payload).digest()).decode("ascii")
    pending = staged_stamp(stamp, state)
    try:
        if assets_enabled:
            from publish_plateau_assets import publish_assets

            # The current catalog pointer only advances after the same generation's asset index exists.
            publish_assets(bucket, active)
        with TemporaryDirectory() as scratch:
            output = Path(scratch) / "current.json"
            output.write_bytes(payload)
            subprocess.run([
                "aws", "s3api", "put-object", "--bucket", bucket, "--key", KEY, "--body", str(output),
                "--content-type", "application/json", "--checksum-algorithm", "SHA256", "--checksum-sha256", checksum,
                "--metadata", f"map-manifest-sha256={revision}", "--no-cli-pager",
            ], check=True, stdout=subprocess.DEVNULL, timeout=45)
        pending.replace(stamp)
        fd = os.open(stamp.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        pending.unlink(missing_ok=True)
    print(f"Published map catalog {revision} ({len(payload)} bytes)")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket", nargs="?")
    parser.add_argument("--expected")
    args = parser.parse_args()
    if args.expected is not None and not SHA256.fullmatch(args.expected):
        parser.error("A lowercase manifest SHA-256 is required")
    bucket = args.bucket or configured_bucket()
    if bucket is None:
        return
    with (ROOT / ".static-releases/map/.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.bucket is not None or args.expected is not None:
                raise
            return
        publish(bucket, expected=args.expected)


if __name__ == "__main__":
    main()
