#!/usr/bin/python3
"""Verify and activate one static dataset on the serving instance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from publish_map_catalog import catalog_assets_enabled, configured_bucket, export_release, publish
from publish_plateau_assets import preflight_assets

ROOT = Path("/srv/tokyo-serve")
SHA256 = re.compile(r"[0-9a-f]{64}")
LIGHTING_SLOT = re.compile(r"slots/(\d{8}T\d{2}(?:00|30)00Z)\.sqlite3")
MAX_LIGHTING_SLOTS = 50
LIGHTING_POINTER = "incoming/static/lighting/current.json"
DATASETS = {
    "map": ("map-data", {
        "plateau/buildings.sqlite3", "plateau/catalog.json", "osm/kanto.mbtiles", "osm/tiles.json",
    }),
    "lighting": ("lighting-data", {"geometry.sqlite3"}),
    "routing": ("pedestrian-data", {
        "metadata.json", "places.sqlite3", "nodes.npy", "edges.npy", "adjacency.npy",
        "offsets.npy", "snap_edges.npy", "snap_keys.npy",
    }),
}


def digest(file):
    hashed = sha256()
    with file.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
            hashed.update(chunk)
    return hashed.hexdigest()



def object_head(bucket, key, allow_absent=False):
    result = subprocess.run([
        "aws", "s3api", "head-object", "--bucket", bucket, "--key", key,
        "--query", "{size:ContentLength,etag:ETag}", "--output", "json",
    ], capture_output=True, timeout=30, text=True)
    if result.returncode:
        if allow_absent and re.search(r"\((?:403|404|AccessDenied|NoSuchKey)\)", result.stderr):
            return None
        raise RuntimeError(result.stderr.strip())
    metadata = json.loads(result.stdout)
    if type(metadata.get("size")) is not int or not isinstance(metadata.get("etag"), str):
        raise ValueError(f"Invalid S3 object metadata for {key}")
    return metadata


def download(bucket, key, dest, metadata):
    for attempt in range(4):
        try:
            subprocess.run([
                "aws", "s3api", "get-object", "--bucket", bucket, "--key", key,
                "--if-match", metadata["etag"], str(dest),
            ], check=True, timeout=1200, stdout=subprocess.DEVNULL)
            return
        except subprocess.SubprocessError:
            dest.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def verify(file, item):
    return file.is_file() and file.stat().st_size == item["bytes"] and digest(file) == item["sha256"]


def current_lighting(bucket, releases):
    listing = subprocess.run([
        "aws", "s3api", "list-objects-v2", "--no-paginate", "--bucket", bucket,
        "--prefix", LIGHTING_POINTER, "--max-keys", "1",
        "--query", "Contents[0].Key", "--output", "json",
    ], capture_output=True, check=True, timeout=30)
    if json.loads(listing.stdout) != LIGHTING_POINTER:
        return None
    with TemporaryDirectory(dir=releases) as scratch:
        pointer = Path(scratch) / "current.json"
        subprocess.run([
            "aws", "s3api", "get-object", "--bucket", bucket, "--key",
            LIGHTING_POINTER, "--range", "bytes=0-512", str(pointer),
        ], stdout=subprocess.DEVNULL, check=True, timeout=30)
        if pointer.stat().st_size > 512:
            raise ValueError("Lighting release pointer exceeds 512 bytes")
        data = json.loads(pointer.read_bytes())
        if (not isinstance(data, dict) or set(data) != {"manifest_sha256"} or
                not isinstance(data["manifest_sha256"], str) or not SHA256.fullmatch(data["manifest_sha256"])):
            raise ValueError("Invalid lighting release pointer")
        return data["manifest_sha256"]


def validate_files(kind, items, expected):
    paths = {item["path"] for item in items}
    if (len(paths) != len(items) or not expected <= paths or
            any(type(item["bytes"]) is not int or item["bytes"] <= 0
                or not SHA256.fullmatch(item["sha256"]) for item in items)):
        raise ValueError("Static dataset manifest has invalid entries")
    extras = paths - expected
    if kind != "lighting" and extras:
        raise ValueError("Static dataset manifest has unexpected files")
    if len(extras) > MAX_LIGHTING_SLOTS:
        raise ValueError("Too many lighting slots")
    for path in extras:
        slot = LIGHTING_SLOT.fullmatch(path)
        if not slot:
            raise ValueError(f"Invalid lighting slot path {path}")
        datetime.strptime(slot[1], "%Y%m%dT%H%M%SZ")
    if kind == "lighting":
        size_limits = {path: (2 if path in expected else 5) * 1024**3 for path in paths}
        if any(item["bytes"] > size_limits[item["path"]] for item in items):
            raise ValueError("Lighting geometry or slot exceeds its file size limit")


def newest_slot(manifest):
    items = json.loads(manifest.read_bytes())["files"]
    return max((slot[1] for item in items if (slot := LIGHTING_SLOT.fullmatch(item["path"]))), default="")


def activate(bucket, kind, checksum, releases, automatic=False):
    public_name, expected = DATASETS[kind]
    prefix = f"incoming/static/{kind}/{checksum}"
    final = releases / checksum
    stage = releases / f".{checksum}.staging"
    public = ROOT / public_name
    catalog_bucket = configured_bucket() if kind == "map" else None
    assets_enabled = bool(catalog_bucket and catalog_assets_enabled())
    if public.is_symlink() and public.resolve() == final:
        if catalog_bucket:
            publish(catalog_bucket, ROOT, checksum, assets_enabled=assets_enabled)
        print(f"{kind} already active {checksum}")
        return
    old = public.resolve() if public.is_symlink() else None
    for partial in releases.glob(".*.staging"):
        if partial != stage and SHA256.fullmatch(partial.name[1:-8]) and not partial.is_symlink():
            shutil.rmtree(partial)
    if not final.is_dir():
        stage.mkdir(exist_ok=True)
        manifest = stage / "manifest.json"
        if kind == "lighting":
            prefix = f"incoming/static/lighting/releases/{checksum}"
            head = object_head(bucket, f"{prefix}/manifest.json", allow_absent=True)
            if head is None:
                prefix = f"incoming/static/lighting/{checksum}"
                head = object_head(bucket, f"{prefix}/manifest.json")
        else:
            head = object_head(bucket, f"{prefix}/manifest.json")
        if not 0 < head["size"] <= 65536:
            raise ValueError("Static dataset manifest exceeds its size limit")
        download(bucket, f"{prefix}/manifest.json", manifest, head)
        if manifest.stat().st_size != head["size"] or digest(manifest) != checksum:
            raise ValueError("Static dataset manifest checksum or size is invalid")
        items = json.loads(manifest.read_bytes())["files"]
        validate_files(kind, items, expected)
        if automatic and old and newest_slot(manifest) < newest_slot(old / "manifest.json"):
            print("Ignoring lighting pointer older than the installed generation")
            shutil.rmtree(stage)
            return
        if shutil.disk_usage(ROOT).free < sum(item["bytes"] for item in items) + 8 * 1024**3:
            raise OSError("Insufficient free disk for the static dataset")

        def install(item):
            name = item["path"]
            file = stage / name
            if verify(file, item):
                return
            file.parent.mkdir(parents=True, exist_ok=True)
            part = file.with_suffix(file.suffix + ".part")
            key = f"{prefix}/{name}"
            head = object_head(bucket, key)
            if head["size"] != item["bytes"]:
                raise ValueError(f"Unexpected S3 object size for {name}")
            download(bucket, key, part, head)
            if not verify(part, item):
                part.unlink()
                raise ValueError(f"Static dataset integrity check failed at {name}")
            part.chmod(0o644)
            part.replace(file)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(install, items))
        manifest.chmod(0o644)
        stage.replace(final)

    if automatic and old and newest_slot(final / "manifest.json") < newest_slot(old / "manifest.json"):
        print("Ignoring lighting pointer older than the installed generation")
        return
    catalog = export_release(final) if catalog_bucket else None
    if assets_enabled:
        preflight_assets(final)
    link = public.with_suffix(".next")
    link.unlink(missing_ok=True)
    link.symlink_to(final.relative_to(ROOT))
    link.replace(public)
    if catalog_bucket:
        try:
            publish(catalog_bucket, ROOT, checksum, catalog, assets_enabled=assets_enabled)
        except (OSError, subprocess.SubprocessError):
            print(f"Map generation {checksum} is active locally; catalog publication is pending", file=sys.stderr)
            raise
    for release in releases.iterdir():
        if SHA256.fullmatch(release.name) and release not in (final, old):
            shutil.rmtree(release)
    print(f"{kind} activated {checksum}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument("kind", choices=DATASETS)
    parser.add_argument("manifest_sha256", nargs="?")
    parser.add_argument("--current", action="store_true", help="Read the current lighting release pointer")
    args = parser.parse_args()
    if os.getuid() != 0:
        parser.error("Root access is required")
    if args.current:
        if args.kind != "lighting" or args.manifest_sha256 is not None:
            parser.error("--current only applies to lighting and replaces the manifest SHA-256")
    elif args.manifest_sha256 is None or not SHA256.fullmatch(args.manifest_sha256):
        parser.error("A lowercase manifest SHA-256 is required")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", args.bucket):
        parser.error("Invalid S3 bucket name")
    os.umask(0o022)
    releases = ROOT / ".static-releases" / args.kind
    releases.mkdir(parents=True, exist_ok=True)
    with (releases / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checksum = current_lighting(args.bucket, releases) if args.current else args.manifest_sha256
        if checksum:
            public = ROOT / DATASETS[args.kind][0]
            if not args.current or public.resolve() != releases / checksum:
                activate(args.bucket, args.kind, checksum, releases, automatic=args.current)


if __name__ == "__main__":
    main()
