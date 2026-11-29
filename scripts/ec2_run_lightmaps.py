#!/usr/bin/env python3
"""Compute, encode and publish an immutable PLATEAU lighting release on EC2."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from contextlib import closing
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from ec2_format import INTERVAL, SLOT_PATTERN, name_at, sync_directory
from mesh_scene import MESH_DIR

SCRIPTS = Path(__file__).resolve().parent
PREFIX = "incoming/static/lighting"


def json_bytes(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def mesh_revision(manifest, tiles, overview):
    revision = sha256(manifest)
    keys = list(tiles)
    if overview:
        keys.extend(f"{tile}-overview" for tile in tiles)
    for tile in sorted(keys):
        for suffix in ("bin.gz", "mat.gz"):
            name = f"{tile}.{suffix}"
            revision.update(name.encode())
            revision.update(bytes.fromhex(digest(MESH_DIR / name)))
    return revision.hexdigest()


def code_revision(*modules):
    return [digest(SCRIPTS / f"{module}.py") for module in modules]


def run(script, *arguments):
    subprocess.run([sys.executable, str(SCRIPTS / script), *map(str, arguments)], check=True)


def prepare(tile, parent, args):
    target = parent / tile
    if target.is_dir():
        return target
    with TemporaryDirectory(prefix=f".{tile}-", dir=parent) as work:
        staged = Path(work) / tile
        run("ec2_prepare_lightmap.py", "--source", MESH_DIR, "--tile", tile, "--output", staged,
            "--building-resolution", args.building_resolution, "--ground-resolution", args.ground_resolution,
            "--lod", args.lod)
        staged.replace(target)
    return target


def bake(tile, dest, atlases, weather, args):
    target = dest / f"{tile}.npz"
    if target.is_file():
        return target
    atlas = prepare(tile, atlases, args)
    run("ec2_lightmap_bake.py", "--atlas", atlas / "texels.npz", "--time", args.time.isoformat(),
        "--output", target, "--device", "cpu", "--cpu-workers", args.cpu_workers, "--samples", args.samples,
        "--bounces", args.bounces, *weather)
    return target



def bake_prt(selected, all_tiles, dest, atlases, transfer, weather, args):
    from ec2_lightmap_prt import CpuPRT

    missing = [tile for tile in selected if not (dest / f"{tile}.npz").is_file()]
    if missing:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            prepared = dict(zip(missing, pool.map(lambda tile: prepare(tile, atlases, args), missing), strict=True))
        # One BVH for all tiles. Sequential tile dispatch keeps the cache and HDR memory bounded.
        engine = CpuPRT(all_tiles, min(24, args.jobs * args.cpu_workers, len(os.sched_getaffinity(0))))
        try:
            for number, tile in enumerate(missing, 1):
                if shutil.disk_usage(dest).free < 12 * 1024**3:
                    raise OSError("Insufficient free disk to complete PRT baking and publication")
                engine.update(prepared[tile], transfer / f"{tile}.npz", dest / f"{tile}.npz", args.time,
                              weather if args.cloud else None, weather if args.weather else None)
                if number % 16 == 0 or number == len(missing):
                    print(f"PRT tile updates {number}/{len(missing)}", flush=True)
        finally:
            engine.close()
    return [dest / f"{tile}.npz" for tile in selected]


def prune_transfer(root, active):
    # Keep the active and one previous cache for retries and rollback.
    caches = []
    for candidate in root.iterdir():
        if (candidate.is_dir() and not candidate.is_symlink()
                and re.fullmatch(r"[0-9a-f]{20}-[0-9]{4}-[0-9]{2}", candidate.name)):
            caches.append(candidate)
    previous = sorted((x for x in caches if x != active), key=lambda x: x.stat().st_mtime, reverse=True)
    for expired in previous[1:]:
        shutil.rmtree(expired)

def release_files(root):
    return [root / "geometry.sqlite3", *sorted((root / "slots").glob("*.sqlite3"))]



def validate_prt_release(root, slot, selected):
    # The serving mirror enforces these exact per-file limits before activation.
    for path in release_files(root):
        limit = (2 if path.name == "geometry.sqlite3" else 5) * 1024**3
        if not 0 < path.stat().st_size <= limit:
            raise ValueError(f"PRT output exceeds the serving file limit: {path.name}")
    slot_path = root / "slots" / f"{slot}.sqlite3"
    with closing(sqlite3.connect(f"{slot_path.as_uri()}?mode=ro", uri=True)) as db:
        if [row[0] for row in db.execute("SELECT tile FROM tiles ORDER BY tile")] != selected:
            raise ValueError("PRT release is missing expected lighting tiles")
        if db.execute("SELECT count(*) FROM textures").fetchone()[0] != len(selected) * 4:
            raise ValueError("PRT release is missing expected texture variants")

def write_manifest(root):
    entries = [{"path": path.relative_to(root).as_posix(), "bytes": path.stat().st_size, "sha256": digest(path)}
               for path in release_files(root)]
    payload = json_bytes({"files": entries})
    (root / "manifest.json").write_bytes(payload)
    return sha256(payload).hexdigest()


def publish(bucket, root, revision):
    def upload(path, key):
        subprocess.run(["aws", "s3", "cp", "--no-cli-pager", "--only-show-errors", str(path),
                        f"s3://{bucket}/{key}"], check=True, timeout=1800)

    prefix = f"{PREFIX}/releases/{revision}"
    for path in release_files(root):
        upload(path, f"{prefix}/{path.relative_to(root).as_posix()}")
    upload(root / "manifest.json", f"{prefix}/manifest.json")
    with TemporaryDirectory(prefix=".pointer-", dir=root.parent) as work:
        pointer = Path(work) / "current.json"
        pointer.write_bytes(json_bytes({"manifest_sha256": revision}))
        upload(pointer, PREFIX + "/current.json")


def published_releases(releases):
    by_slot = {}
    for path in releases.iterdir():
        name = path.name.split("-", 1)[0]
        if path.is_dir() and SLOT_PATTERN.fullmatch(name):
            earlier = by_slot.get(name)
            if earlier is None or earlier.stat().st_mtime_ns < path.stat().st_mtime_ns:
                by_slot[name] = path
    return by_slot


def assemble(output, atlas_dirs, bakes, slot, build, args):
    releases = output / "releases"
    releases.mkdir(exist_ok=True)
    target = releases / f"{slot}-{build}"
    if target.is_dir():
        return target, digest(target / "manifest.json")
    with TemporaryDirectory(prefix=f".{slot}-", dir=releases) as scratch:
        work = Path(scratch)
        atlases = work / "atlases"
        atlases.mkdir()
        for path in atlas_dirs:
            (atlases / path.name).symlink_to(path.resolve(), target_is_directory=True)
        staged = work / "release"
        queue = ()
        if getattr(args, "encoder_bucket", None):
            batch = sha256(json_bytes([slot, build, args.encoder_bucket])).hexdigest()
            queue = ("--encoder-bucket", args.encoder_bucket, "--encoder-batch", batch)
        run("ec2_encode_lightmap.py", "--atlases", atlases, "--baked", *bakes, "--output", staged,
            "--ktx", args.ktx, "--threads", args.encode_threads, "--workers", args.encode_workers, *queue)
        entries = published_releases(releases)
        entries.pop(slot, None)
        for name, prior in sorted(entries.items(), reverse=True)[:args.keep_slots - 1]:
            database = prior / "slots" / f"{name}.sqlite3"
            # Earlier slots can share the static atlas only within the same geometry generation.
            if database.is_file() and digest(prior / "geometry.sqlite3") == digest(staged / "geometry.sqlite3"):
                os.link(database, staged / "slots" / database.name)
        revision = write_manifest(staged)
        sync_directory(staged)
        staged.replace(target)
        sync_directory(releases)
    return target, revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--time", type=datetime.fromisoformat, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--cloud", type=Path)
    source.add_argument("--weather", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ktx", default="ktx")
    parser.add_argument("--tile", action="append")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--cpu-workers", type=int, default=8)
    parser.add_argument("--encode-threads", type=int, default=4)
    parser.add_argument("--encode-workers", type=int, default=4)
    parser.add_argument("--samples", type=int, default=32)
    parser.add_argument("--bounces", type=int, default=20)
    parser.add_argument("--method", choices=("auto", "path-tracing", "prt"), default="auto")
    parser.add_argument("--building-resolution", type=int, default=768)
    parser.add_argument("--ground-resolution", type=int)
    parser.add_argument("--lod", choices=("full", "overview"), default="full")
    parser.add_argument("--keep-slots", type=int, default=2, choices=range(1, 5))
    parser.add_argument("--publish-bucket")
    parser.add_argument("--encoder-bucket", default=os.environ.get("TOKYO_LIGHTING_ENCODER_BUCKET"))
    args = parser.parse_args()
    if args.time.utcoffset() is None or args.time.microsecond or int(args.time.timestamp()) % INTERVAL:
        parser.error("Use a timezone-aware 30-minute snapshot time")
    if not (1 <= args.jobs <= 32 and 1 <= args.cpu_workers <= 128 and 1 <= args.encode_threads <= 32
            and 1 <= args.encode_workers <= 16
            and 1 <= args.samples <= 256 and 1 <= args.bounces <= 20):
        parser.error("Invalid worker or path-tracing settings")
    manifest_path = MESH_DIR / "manifest.json"
    manifest = manifest_path.read_bytes()
    tiles = json.loads(manifest)["tiles"]
    available = {tile["id"] for tile in tiles}
    method = args.method
    if method == "auto":
        method = os.environ.get("TOKYO_LIGHTING_METHOD") or ("prt" if args.publish_bucket else "path-tracing")
    if method not in {"prt", "path-tracing"}:
        parser.error("Unknown lighting method")
    if args.ground_resolution is None:
        args.ground_resolution = 256 if method == "prt" else 512
    if method == "prt":
        from ec2_lightmap_prt import anchor_day, anchor_weights
        try:
            anchor_weights(args.time)
        except ValueError as error:
            parser.error(str(error))
        if args.ground_resolution != 256:
            parser.error("PRT uses a 256² indirect ground atlas and a 1024² direct ground update")
        if args.publish_bucket and args.tile:
            parser.error("A published PRT release requires every PLATEAU tile")
    selected = sorted(available if args.tile is None else set(args.tile))
    if not selected or any(tile not in available for tile in selected):
        parser.error("Select tiles listed in the PLATEAU mesh manifest")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        slot = name_at(args.time.timestamp())
        releases = output / "releases"
        if args.publish_bucket and releases.is_dir() and slot < max(published_releases(releases), default=slot):
            parser.error("Refusing to roll the current lighting release back to an older slot")
        geometry_settings = [args.building_resolution, args.ground_resolution, args.lod,
                             mesh_revision(manifest, sorted(available), args.lod == "overview"),
                             code_revision("ec2_prepare_lightmap", "ec2_geo", "geo_origin")]
        atlas_key = sha256(json_bytes(geometry_settings)).hexdigest()[:20]
        atlas_dir = output / "atlases" / atlas_key
        atlas_dir.mkdir(parents=True, exist_ok=True)
        raw_source = (args.cloud or args.weather).read_bytes()
        bake_settings = [atlas_key, args.samples, args.bounces, sha256(raw_source).hexdigest(),
                         code_revision("ec2_lightmap_bake", "gi_kernel", "cloud_model", "mesh_scene",
                                       "regional_weather", "regional_store", "solar")]
        transfer = None
        if method == "prt":
            transfer_key = sha256(json_bytes([atlas_key, code_revision(
                "ec2_lightmap_prt", "ec2_lightmap_bake", "gi_kernel", "mesh_scene", "solar")])).hexdigest()[:20]
            transfer = output / "transfer" / f"{transfer_key}-{anchor_day(args.time):%Y-%m}"
            transfer.mkdir(parents=True, exist_ok=True)
            bake_settings.extend([method, transfer.name])
        bake_key = sha256(json_bytes(bake_settings)).hexdigest()[:20]
        output_settings = [bake_key, selected, digest(SCRIPTS / "ec2_encode_lightmap.py")]
        if args.encoder_bucket:
            output_settings.extend([args.encoder_bucket, *code_revision("ec2_encode_queue", "ec2_encode_worker")])
        build = sha256(json_bytes(output_settings)).hexdigest()[:20]
        target = output / "releases" / f"{slot}-{build}"
        if target.is_dir():
            revision = digest(target / "manifest.json")
        else:
            bake_dir = output / "bakes" / slot / bake_key
            bake_dir.mkdir(parents=True, exist_ok=True)
            weather = bake_dir / ("cloud.bin" if args.cloud else "weather.npz")
            weather.write_bytes(raw_source)
            selector = "--cloud" if args.cloud else "--weather"
            if transfer is None:
                with ThreadPoolExecutor(max_workers=args.jobs) as pool:
                    bakes = list(pool.map(lambda tile: bake(tile, bake_dir, atlas_dir, (selector, weather), args),
                                          selected))
            else:
                bakes = bake_prt(selected, tiles, bake_dir, atlas_dir, transfer, weather, args)
            target, revision = assemble(output, [atlas_dir / tile for tile in selected], bakes, slot, build, args)
        if args.publish_bucket:
            if transfer is not None:
                validate_prt_release(target, slot, selected)
            publish(args.publish_bucket, target, revision)
            if transfer is not None:
                prune_transfer(transfer.parent, transfer)
        # A completed release can be republished without keeping the large HDR intermediates.
        intermediates = output / "bakes" / slot
        if intermediates.is_dir():
            shutil.rmtree(intermediates)
        if args.publish_bucket and intermediates.parent.is_dir():
            for abandoned in intermediates.parent.iterdir():
                if (abandoned.is_dir() and not abandoned.is_symlink() and SLOT_PATTERN.fullmatch(abandoned.name)
                        and abandoned.name < slot):
                    shutil.rmtree(abandoned)
        releases = target.parent
        recent = sorted(published_releases(releases).items(), reverse=True)
        kept = {path for _, path in recent[:args.keep_slots]} | {target}
        for path in releases.iterdir():
            if path.is_dir() and SLOT_PATTERN.fullmatch(path.name.split("-", 1)[0]) and path not in kept:
                shutil.rmtree(path)
        print(json.dumps({"slot": slot, "tiles": len(selected), "manifest_sha256": revision,
                          "release": str(target), "seconds": round(time.monotonic() - started, 2)}), flush=True)


if __name__ == "__main__":
    main()
