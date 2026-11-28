#!/usr/bin/env python3
"""Read weather inputs and verified 1 m archives through the private S3 endpoint."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import shutil
import subprocess
import tarfile
import time

import numpy as np
import zstandard as zstd

from ec2_blocks import pack_name, write_pack
from ec2_weather_input import MAX_CLOUD_BYTES, MAX_JMA_BYTES, read_cloud, read_jma

from ec2_format import (BUCKET, FRAMES, INBOX, INPUTS, LAYERS, MAX_INDEX_BYTES, MAX_SHARD_BYTES,
                        SLOT_PATTERN, TILE, current_slot,
                        oldest_slot, require_space, retain, shard_tiles, shards, slot_lock,
                        sync_directory, time_of, utc, write_index)


def aws(*args):
    command = ["aws", "s3api", *args, "--bucket", BUCKET, "--output", "json"]
    return json.loads(subprocess.check_output(command, timeout=180))


def fetch(key, target, limit, *, exact=False):
    head = aws("head-object", "--key", key)
    size = head["ContentLength"]
    if type(size) is not int or not 0 < size <= limit or exact and size != limit:
        raise ValueError(f"Unexpected S3 object size for {key}")
    partial = target.with_name(target.name + ".partial")
    try:
        metadata = aws("get-object", "--key", key, "--if-match", head["ETag"], str(partial))
        if partial.stat().st_size != size:
            raise ValueError(f"Incomplete S3 object {key}")
        partial.replace(target)
        return metadata
    finally:
        partial.unlink(missing_ok=True)


def stage_weather(etags):
    for name, limit in (("jma-msm.npz", MAX_JMA_BYTES), ("cloud.bin", MAX_CLOUD_BYTES)):
        try:
            stage_weather_file(etags, name, limit)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"WEATHER RETRY {name}: {error}", flush=True)


def stage_weather_file(etags, name, limit):
    key = "incoming/weather/" + name
    target = INPUTS / name
    meta = aws("head-object", "--key", key)
    revision = meta["ETag"]
    if etags.get(name) == revision and target.is_file():
        return
    if not 0 < meta["ContentLength"] <= limit:
        raise ValueError("Weather input exceeds size limit")
    candidate = target.with_name(target.name + ".candidate")
    observed = None
    try:
        aws("get-object", "--key", key, "--if-match", revision, str(candidate))
        if candidate.stat().st_size != meta["ContentLength"]:
            raise ValueError("Weather input size changed during download")
        if name == "cloud.bin":
            _, observed = read_cloud(candidate)
            now = time.time()
            if not now - 25 * 3600 <= observed <= now + 900:
                raise ValueError("Cloud observation time is outside the ingestion window")
        else:
            read_jma(candidate, current_slot())
        candidate.replace(target)
    finally:
        candidate.unlink(missing_ok=True)
    if observed is not None:
        archive = INPUTS / "clouds"
        archive.mkdir(exist_ok=True)
        snapshot = archive / f"{observed}.bin"
        if not snapshot.exists():
            snapshot.hardlink_to(target)
        for path in archive.glob("*.bin"):
            if path.stem.isdecimal() and int(path.stem) < observed - 25 * 3600:
                path.unlink(missing_ok=True)
    etags[name] = revision
    print(f"WEATHER {name} modified={meta['LastModified']}", flush=True)


def decode_shard(archive, temporary, expected):
    remaining = expected.copy()
    decoder = zstd.ZstdDecompressor()
    with tarfile.open(archive, "r:") as tar:
        for member in tar:
            if not member.isfile() or member.name not in remaining:
                raise ValueError(f"Unexpected archive member: {member.name}")
            name, dtype = remaining.pop(member.name)
            size = TILE ** 2 * dtype.itemsize
            with tar.extractfile(member) as compressed, decoder.stream_reader(
                    compressed, read_across_frames=True) as raw:
                pixels = raw.read(size)
                if len(pixels) != size or raw.read(1):
                    raise ValueError(f"Unexpected decoded tile size: {name}")
            write_pack(temporary / name, np.frombuffer(pixels, dtype=dtype).reshape(TILE, TILE))
    if remaining:
        raise ValueError("Missing raw tiles in historical shard")


def receive_shard(prefix, dest, item):
    name = item["name"]
    target = dest / name.removesuffix(".tar")
    if target.is_dir():
        return
    archive = dest / name
    temporary = target.with_suffix(".part")
    if temporary.exists():
        shutil.rmtree(temporary)
    archive.unlink(missing_ok=True)
    size = item["bytes"]
    if type(size) is not int or not 0 < size <= MAX_SHARD_BYTES:
        raise ValueError("History shard size is outside the ingestion envelope")
    require_space(FRAMES, 4 * size, concurrent_shards=4)
    temporary.mkdir()
    try:
        fetch(prefix + name, archive, size, exact=True)
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != item["sha256"]:
            raise ValueError(f"Archive checksum mismatch for {name}")
        expected = {f"{row:06d}-{col:06d}.{layer}.bin.zst": (pack_name(row, col, layer), np.dtype(info["dtype"]))
                    for row, col in shard_tiles(item["row"], item["col"]) for layer, info in LAYERS.items()}
        decode_shard(archive, temporary, expected)
        sync_directory(temporary)
        temporary.replace(target)
        sync_directory(dest)
    finally:
        archive.unlink(missing_ok=True)


def receive_slot(key, now):
    name = key.split("/")[-2]
    if not SLOT_PATTERN.fullmatch(name):
        return
    stamp = time_of(name)
    if stamp != current_slot(stamp) or not oldest_slot(now) <= stamp < now:
        return
    with slot_lock(stamp):
        now = current_slot()
        if stamp < oldest_slot(now):
            return
        final = FRAMES / name
        if (final / "index.json").is_file():
            return
        dest = INBOX / name
        dest.mkdir(exist_ok=True)
        path = dest / "source.json"
        fetch(key, path, MAX_INDEX_BYTES)
        data = json.loads(path.read_text())
        items = data["shards"]
        expected = {f"{shard}.tar": (row, col) for row, col, shard in shards()}
        if len(items) != len(expected) or {v["name"]: (v["row"], v["col"]) for v in items} != expected:
            raise ValueError("Invalid archive manifest")
        if utc(stamp).isoformat() != data["timestamp_utc"]:
            raise ValueError("Archive manifest timestamp mismatch")
        if final.exists():
            shutil.rmtree(final)
        prefix = key.rsplit("/", 1)[0] + "/"
        with ThreadPoolExecutor(max_workers=4) as pool:
            for start in range(0, len(items), 4):
                if stamp < oldest_slot(current_slot()):
                    return
                tasks = [pool.submit(receive_shard, prefix, dest, item) for item in items[start:start + 4]]
                for task in tasks:
                    task.result()
        path.unlink()
        write_index(dest, stamp, "huggingface-1m")
        dest.replace(final)
        sync_directory(FRAMES)
        print(f"IMPORTED {data['timestamp_utc']} shards={len(items)} source=huggingface-1m", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("weather", "history"), default="history")
    args = parser.parse_args()
    for path in (INPUTS, INBOX, FRAMES):
        path.mkdir(exist_ok=True)
    etags = {}
    while True:
        try:
            if args.mode == "weather":
                stage_weather(etags)
            else:
                listing = aws("list-objects-v2", "--prefix", "incoming/history/")
                now = current_slot()
                retain(now)
                for item in listing.get("Contents", []):
                    key = item["Key"]
                    if key.endswith("/index.json"):
                        receive_slot(key, now)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError, zstd.ZstdError) as error:
            print(f"{args.mode.upper()} RETRY: {error}", flush=True)
        time.sleep(60)


if __name__ == "__main__":
    main()
