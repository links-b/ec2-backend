#!/usr/bin/env python3
"""Publish immutable, complete raster frames to private S3, or mirror them for serving."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time

from ec2_blocks import FORMAT, pack_name
from ec2_format import (FRAMES, INTERVAL, LAYERS, MAX_INDEX_BYTES, MAX_SHARD_BYTES, SLOT_PATTERN, current_slot,
                        keep_slot, latest_window, name_at, oldest_slot, shard_tiles, shards, slot_lock)
from ec2_format import sync_directory, time_of, utc
from ec2_publish_snapshot_catalog import publish as publish_snapshot_catalog

PREFIX = "frames/"
CHUNK = 1024 ** 2
SHA = re.compile(r"[0-9a-f]{64}")
POOL_TRANSFER_LIMIT = 32
EXPECTED = {name: {pack_name(r, c, layer) for r, c in shard_tiles(row, col) for layer in LAYERS}
            for row, col, name in shards()}
SYNC_ERRORS = (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError)


def run(*args, output=False):
    return subprocess.run(["aws", "--no-cli-pager", *args], check=True, timeout=600,
                          stdout=subprocess.PIPE if output else subprocess.DEVNULL).stdout


def key(slot, name):
    return f"{PREFIX}{slot}/{name}"


def active_names(now):
    return [name_at(stamp) for stamp in range(now, oldest_slot(now) - 2 * INTERVAL, -INTERVAL)]


def available(bucket):
    listing = json.loads(run("s3api", "list-objects-v2", "--bucket", bucket, "--prefix", PREFIX,
                             "--query", "Contents[?ends_with(Key, '/index.json')].Key",
                             "--output", "json", output=True))
    return {match[1] for entry in listing or ()
            if (match := re.fullmatch(r"frames/(\d{8}T\d{6}Z)/index\.json", entry))}


def digest(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def put(bucket, object_key, source):
    run("s3", "cp", "--only-show-errors", str(source), f"s3://{bucket}/{object_key}")


def get(bucket, object_key, dest, limit, *, exact=False):
    args = ("--bucket", bucket, "--key", object_key)
    meta = json.loads(run("s3api", "head-object", *args, output=True))
    size = meta["ContentLength"]
    if type(size) is not int or not 0 < size <= limit or exact and size != limit:
        raise ValueError(f"Unexpected S3 object size in {object_key}")
    run("s3api", "get-object", *args, "--if-match", meta["ETag"], str(dest))
    if dest.stat().st_size != size:
        raise ValueError(f"Incomplete S3 object {object_key}")


def validate_index(data, slot):
    if (data["format"] != FORMAT or name_at(time_of(slot)) != slot or
            data["timestamp_utc"] != utc(time_of(slot)).isoformat() or
            {item["name"] for item in data["shards"]} != EXPECTED.keys() or
            len(data["shards"]) != len(EXPECTED)):
        raise ValueError("Unexpected archive index")


def publish(bucket, root, slot, pool):
    with slot_lock(time_of(slot)):
        index = root / slot / "index.json"
        if not index.is_file():
            return
        data = json.loads(index.read_text())
        validate_index(data, slot)
        with TemporaryDirectory(prefix=".publish-", dir=root) as scratch:
            temporary = Path(scratch)

            def upload(name):
                path = temporary / f"{name}.tar"
                with tarfile.open(path, "w") as archive:
                    for filename in sorted(EXPECTED[name]):
                        archive.add(root / slot / name / filename, arcname=filename)
                entry = {"bytes": path.stat().st_size, "sha256": digest(path)}
                put(bucket, key(slot, path.name), path)
                path.unlink()
                return name, entry

            # Wait for all workers before disposing of their shared scratch directory.
            jobs = [pool.submit(upload, name) for name in EXPECTED]
            collect(jobs)
            data["transport"] = dict(job.result() for job in jobs)
            staged = temporary / "index.json"
            staged.write_text(json.dumps(data))
            run("s3api", "put-object", "--bucket", bucket, "--key", key(slot, staged.name),
                "--body", str(staged))
    print(f"PUBLISHED {slot}", flush=True)


def collect(jobs):
    wait(jobs)
    for job in jobs:
        job.result()


def extract(archive, target, expected):
    with tarfile.open(archive, "r:") as source:
        members = source.getmembers()
        if (len(members) != len(expected) or {entry.name for entry in members} != expected or
                any(not entry.isfile() for entry in members)):
            raise ValueError("Unexpected shard entries")
        for entry in members:
            with source.extractfile(entry) as data, (target / entry.name).open("wb") as dest:
                shutil.copyfileobj(data, dest, CHUNK)
                dest.flush()
                os.fsync(dest.fileno())


def mirror(bucket, root, slot, pool):
    target = root / slot
    temporary = root / f".{slot}.mirror"
    temporary.mkdir(exist_ok=True)
    index = temporary / "index.json"
    get(bucket, key(slot, "index.json"), index, MAX_INDEX_BYTES)
    data = json.loads(index.read_text())
    validate_index(data, slot)
    transport = data.pop("transport")
    if (transport.keys() != EXPECTED.keys() or
            any(type(item["bytes"]) is not int or not 0 < item["bytes"] <= MAX_SHARD_BYTES
                or not SHA.fullmatch(item["sha256"])
                for item in transport.values())):
        raise ValueError("Invalid transport checksums or sizes")
    remaining = sorted(item["bytes"] for name, item in transport.items() if not (temporary / name).is_dir())
    required = sum(remaining) + sum(remaining[-POOL_TRANSFER_LIMIT:]) + 2 * 1024**3
    if shutil.disk_usage(root).free < required:
        raise OSError("Insufficient disk for the next complete mirrored slot")

    def download(name):
        final = temporary / name
        if final.is_dir():
            return
        part = temporary / f".{name}.part"
        if part.exists():
            shutil.rmtree(part)
        part.mkdir()
        path = temporary / f"{name}.tar"
        path.unlink(missing_ok=True)
        try:
            item = transport[name]
            get(bucket, key(slot, path.name), path, item["bytes"], exact=True)
            if digest(path) != item["sha256"]:
                raise ValueError(f"Invalid shard payload in {slot}/{name}")
            extract(path, part, EXPECTED[name])
            sync_directory(part)
            part.replace(final)
        finally:
            path.unlink(missing_ok=True)

    jobs = [pool.submit(download, name) for name in EXPECTED]
    collect(jobs)
    with index.open("w") as output:
        json.dump(data, output)
        output.flush()
        os.fsync(output.fileno())
    sync_directory(temporary)
    temporary.replace(target)
    sync_directory(root)
    print(f"MIRRORED {slot}", flush=True)


def cycle(bucket, root, mode, pool, once, retry_after):
    ready = available(bucket)
    now = current_slot()
    names = active_names(now)
    for expired in retry_after.keys() - set(names):
        del retry_after[expired]
    if mode == "mirror":
        end = latest_window(root, now)
        for item in root.iterdir():
            name = item.name.removeprefix(".").removesuffix(".mirror")
            if (item.is_dir() and not item.is_symlink() and SLOT_PATTERN.fullmatch(name)
                    and not keep_slot(time_of(name), now, end)):
                shutil.rmtree(item)
    for slot in names:
        if retry_after.get(slot, 0) > time.monotonic():
            continue
        present = (root / slot / "index.json").is_file()
        if mode == "publish" and present and slot not in ready:
            transfer = publish
        elif mode == "mirror" and not present and slot in ready:
            transfer = mirror
        else:
            continue
        try:
            transfer(bucket, root, slot, pool)
        except SYNC_ERRORS as error:
            if once:
                raise
            retry_after[slot] = time.monotonic() + 90
            print(f"{mode.upper()} RETRY {slot}: {error}", flush=True)
            continue
        retry_after.pop(slot, None)
        # Rediscover newest completed work between slots during bootstrap and normal operation.
        if not once:
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("publish", "mirror"))
    parser.add_argument("--root", type=Path, default=FRAMES)
    parser.add_argument("--workers", type=int, default=8, choices=range(1, POOL_TRANSFER_LIMIT + 1))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    bucket = os.environ["TOKYO_ARCHIVE_BUCKET"]
    args.root.mkdir(parents=True, exist_ok=True)
    if args.mode == "publish":
        for work in args.root.glob(".publish-*"):
            if work.is_dir() and not work.is_symlink():
                shutil.rmtree(work)
    retry_after = {}
    catalog_config = Path("/etc/tokyo-map-catalog-bucket")
    previous_catalog = None
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while True:
            try:
                worked = cycle(bucket, args.root, args.mode, pool, args.once, retry_after)
                if args.once:
                    return
                if args.mode == "mirror" and catalog_config.is_file():
                    try:
                        previous_catalog = publish_snapshot_catalog(catalog_config.read_text().strip(), args.root,
                                                                    previous_catalog)
                    except SYNC_ERRORS:
                        print("SNAPSHOT CATALOG RETRY: publication unavailable", flush=True)
                if worked:
                    continue
            except SYNC_ERRORS as error:
                if args.once:
                    raise
                print(f"{args.mode.upper()} RETRY: {error}", flush=True)
            time.sleep(20)


if __name__ == "__main__":
    main()
