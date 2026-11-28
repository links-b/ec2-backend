#!/usr/bin/python3
"""Publish both catalogs from the active EC2 map release with one S3 write."""

import argparse
from base64 import b64encode
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


ROOT = Path("/srv/tokyo-serve")
BUCKET_FILE = Path("/etc/tokyo-map-catalog-bucket")
KEY = "catalogs/v1/current.json"
MAX_CATALOG_BYTES = 2 * 1024**2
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


def export(root, expected=None):
    active = active_map(root, expected)
    manifest = read_bounded(active / "manifest.json", 65536)
    if sha256(manifest).hexdigest() != active.name:
        raise ValueError("Active map manifest checksum mismatch")
    catalog_files = json.loads(manifest)["files"]
    entries = {item["path"]: item for item in catalog_files}
    if len(entries) != len(catalog_files):
        raise ValueError("Duplicate active map manifest entries")
    document = {"schema": 1, "map_manifest_sha256": active.name}
    for key, name in CATALOGS.items():
        raw = read_bounded(active / name, MAX_CATALOG_BYTES)
        item = entries[name]
        if len(raw) != item["bytes"] or sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError(f"Map catalog checksum mismatch: {name}")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError(f"Invalid catalog object: {name}")
        document[key] = value
    if (not isinstance(document["plateau"].get("tiles"), list) or
            document["osm"].get("format") != "mvt"):
        raise ValueError("Unsupported map catalog format")
    encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > MAX_CATALOG_BYTES:
        raise ValueError("Map catalog bundle exceeds its size limit")
    return active.name, encoded


def publish(bucket, root=ROOT, expected=None):
    if not BUCKET.fullmatch(bucket):
        raise ValueError("Invalid catalog bucket")
    revision, payload = export(root, expected)
    checksum = b64encode(sha256(payload).digest()).decode("ascii")
    with TemporaryDirectory() as scratch:
        output = Path(scratch) / "current.json"
        output.write_bytes(payload)
        subprocess.run([
            "aws", "s3api", "put-object", "--bucket", bucket, "--key", KEY, "--body", str(output),
            "--content-type", "application/json", "--checksum-algorithm", "SHA256", "--checksum-sha256", checksum,
            "--metadata", f"map-manifest-sha256={revision}", "--no-cli-pager",
        ], check=True, stdout=subprocess.DEVNULL, timeout=45)
    print(f"Published map catalog {revision} ({len(payload)} bytes)")


def publish_if_configured(root, checksum, config=BUCKET_FILE):
    if config.is_file():
        publish(config.read_text().strip(), root, checksum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument("--expected")
    args = parser.parse_args()
    if args.expected is not None and not SHA256.fullmatch(args.expected):
        parser.error("A lowercase manifest SHA-256 is required")
    with (ROOT / ".static-releases/map/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        publish(args.bucket, expected=args.expected)


if __name__ == "__main__":
    main()
