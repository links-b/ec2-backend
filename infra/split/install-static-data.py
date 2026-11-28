#!/usr/bin/python3
"""Verify and activate one map or pedestrian dataset on the serving instance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

ROOT = Path("/srv/tokyo-serve")
SHA256 = re.compile(r"[0-9a-f]{64}")
DATASETS = {
    "map": ("map-data", {
        "plateau/buildings.sqlite3", "plateau/catalog.json", "osm/kanto.mbtiles", "osm/tiles.json",
    }),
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


def download(bucket, key, dest):
    for attempt in range(4):
        try:
            subprocess.run(["aws", "s3api", "get-object", "--bucket", bucket, "--key", key, str(dest)],
                           check=True, timeout=1200, stdout=subprocess.DEVNULL)
            return
        except subprocess.SubprocessError:
            dest.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def verify(file, item):
    return file.is_file() and file.stat().st_size == item["bytes"] and digest(file) == item["sha256"]


def activate(bucket, kind, checksum, releases):
    public_name, expected = DATASETS[kind]
    prefix = f"incoming/static/{kind}/{checksum}"
    final = releases / checksum
    stage = releases / f".{checksum}.staging"
    public = ROOT / public_name
    if public.is_symlink() and public.resolve() == final:
        print(f"{kind} already active {checksum}")
        return
    if not final.is_dir():
        stage.mkdir(exist_ok=True)
        manifest = stage / "manifest.json"
        download(bucket, f"{prefix}/manifest.json", manifest)
        if manifest.stat().st_size > 65536 or digest(manifest) != checksum:
            raise ValueError("Static dataset manifest checksum or size is invalid")
        items = json.loads(manifest.read_bytes())["files"]
        if (len(items) != len(expected) or {item["path"] for item in items} != expected or
                any(type(item["bytes"]) is not int or item["bytes"] <= 0
                    or not SHA256.fullmatch(item["sha256"]) for item in items)):
            raise ValueError("Static dataset manifest has invalid entries")
        if shutil.disk_usage(ROOT).free < sum(item["bytes"] for item in items) + 8 * 1024**3:
            raise OSError("Insufficient free disk for the static dataset")

        def install(item):
            name = item["path"]
            file = stage / name
            if verify(file, item):
                return
            file.parent.mkdir(parents=True, exist_ok=True)
            part = file.with_suffix(file.suffix + ".part")
            download(bucket, f"{prefix}/{name}", part)
            if not verify(part, item):
                part.unlink()
                raise ValueError(f"Static dataset integrity check failed at {name}")
            part.chmod(0o644)
            part.replace(file)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(install, items))
        manifest.chmod(0o644)
        stage.replace(final)

    old = public.resolve() if public.is_symlink() else None
    link = public.with_suffix(".next")
    link.unlink(missing_ok=True)
    link.symlink_to(final.relative_to(ROOT))
    link.replace(public)
    for release in releases.iterdir():
        if SHA256.fullmatch(release.name) and release not in (final, old):
            shutil.rmtree(release)
    print(f"{kind} activated {checksum}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bucket")
    parser.add_argument("kind", choices=DATASETS)
    parser.add_argument("manifest_sha256")
    args = parser.parse_args()
    if os.getuid() != 0 or not SHA256.fullmatch(args.manifest_sha256):
        parser.error("Root access and a lowercase SHA-256 are required")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", args.bucket):
        parser.error("Invalid S3 bucket name")
    os.umask(0o022)
    releases = ROOT / ".static-releases" / args.kind
    releases.mkdir(parents=True, exist_ok=True)
    with (releases / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        activate(args.bucket, args.kind, args.manifest_sha256, releases)


if __name__ == "__main__":
    main()
