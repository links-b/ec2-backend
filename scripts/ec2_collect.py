#!/usr/bin/env python3
"""Stage public weather and historical source data for the private compute worker."""

import argparse
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen

from ec2_format import BUCKET, SLOT_PATTERN, current_slot, oldest_slot, time_of
from regional_store import DIRECTORY
from regional_weather import WEATHER, load
from weather_history import cloud_archive_at

REPO = "taigatakano/tokyo"
STATE = DIRECTORY / "ec2-history-transfer.json"
CLOUD_HISTORY = Path("data/noaa-himawari9/history")
WEATHER_INTERVAL = 120


def aws(*args, output=False):
    return subprocess.run(
        ["aws", "s3api", *args, "--bucket", os.environ.get("TOKYO_INGEST_BUCKET", BUCKET), "--no-cli-pager"],
        check=True, stdout=subprocess.PIPE if output else subprocess.DEVNULL, timeout=600,
    ).stdout


def put(path, key, digest=None):
    options = []
    if digest:
        options = ["--checksum-sha256", b64encode(bytes.fromhex(digest)).decode(),
                   "--metadata", "sha256=" + digest]
    aws("put-object", "--key", key, "--body", str(path), *options)


def read_json(url):
    with urlopen(url, timeout=60) as response:
        return json.load(response)


def write_state(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state))
    temporary.replace(STATE)


def is_new(path, name, sent):
    return path is not None and sent.get(name) != path.stat().st_mtime_ns


def send_weather(path, name, sent):
    if is_new(path, name, sent):
        revision = path.stat().st_mtime_ns
        put(path, "incoming/weather/" + name)
        sent[name] = revision
        print(f"SENT {name} {datetime.now(timezone.utc).isoformat()}", flush=True)


def collect_weather(once):
    sent = {}
    while True:
        now = datetime.now(timezone.utc)
        # Keep independent inputs flowing when one source is delayed.
        failures = []
        try:
            load(now, refresh=True)
            send_weather(WEATHER, "jma-msm.npz", sent)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            failures.append(("JMA_MSM", error))
        try:
            subprocess.run(
                [sys.executable, "-c", "from clouds import refresh; refresh()"],
                check=True, timeout=180, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
            )
            cloud = cloud_archive_at(datetime.now(timezone.utc))
            if cloud and time.time() - int(cloud.stem) <= 4200:
                send_weather(cloud, "cloud.bin", sent)
            for snapshot in CLOUD_HISTORY.glob("*.bin"):
                if snapshot.stem.isdecimal() and int(snapshot.stem) < now.timestamp() - 25 * 3600:
                    snapshot.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            failures.append(("HIMAWARI", error))
        for source, error in failures:
            print(f"WEATHER {source} RETRY: {error}", flush=True)
        if once:
            if failures:
                raise RuntimeError("One or more weather inputs could not be refreshed")
            return
        time.sleep(WEATHER_INTERVAL)


def next_complete(state):
    from huggingface_hub import HfApi

    now = current_slot()
    api = HfApi(token=False)
    info = api.dataset_info(REPO)
    for entry in sorted(info.siblings, key=lambda value: value.rfilename, reverse=True):
        path = entry.rfilename.split("/")
        if len(path) == 3 and path[0] == "data" and path[2] == "index.json" and SLOT_PATTERN.fullmatch(path[1]):
            stamp = time_of(path[1])
            if oldest_slot(now) <= stamp < now and stamp == current_slot(stamp) and path[1] not in state["done"]:
                return info.sha, path[1]
    return None


def staged_parts(remote):
    encoded = aws("list-objects-v2", "--prefix", remote, "--output", "json", output=True)
    return {item["Key"].removeprefix(remote): item["Size"] for item in json.loads(encoded).get("Contents", [])}


def upload_history(sha, name):
    prefix = f"https://huggingface.co/datasets/{REPO}/resolve/{sha}/data/{name}/"
    remote = f"incoming/history/{name}/"
    data = read_json(prefix + "index.json")
    entries = data["shards"]
    files = [entry["name"] for entry in entries]
    if (len(set(files)) != 36 or len(files) != 36 or
            any(not re.fullmatch(r"y\d{6}-x\d{6}\.tar", file) for file in files)):
        raise ValueError("Unexpected Hugging Face archive contents")
    staged = staged_parts(remote)
    if "index.json" in staged:
        return
    if any(not 0 < entry["bytes"] < 5 * 1024**3 or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])
           for entry in entries):
        raise ValueError("Unexpected historical shard size or checksum")

    def transfer(entry):
        key = remote + entry["name"]
        if staged.get(entry["name"]) == entry["bytes"]:
            head = json.loads(aws("head-object", "--key", key, "--output", "json", output=True))
            if head.get("Metadata", {}).get("sha256") == entry["sha256"]:
                return
        with TemporaryDirectory(prefix="tokyo-hf-ingest-") as scratch:
            file = Path(scratch) / entry["name"]
            size = entry["bytes"]
            if shutil.disk_usage(scratch).free < size + 2 * 1024**3:
                raise OSError(f"Insufficient staging space for {file.name}")
            with urlopen(prefix + file.name, timeout=120) as src, file.open("wb") as out:
                remaining = size
                while remaining:
                    block = src.read(min(remaining, 2 ** 20))
                    if not block:
                        break
                    out.write(block)
                    remaining -= len(block)
                if remaining or src.read(1):
                    raise ValueError(f"Unexpected archive size: {file.name}")
            with file.open("rb") as stream:
                digest = file_digest(stream, "sha256").hexdigest()
            if digest != entry["sha256"]:
                raise ValueError(f"Archive SHA mismatch: {file.name}")
            put(file, key, digest)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(transfer, entries))
    with TemporaryDirectory() as directory:
        path = Path(directory) / "index.json"
        path.write_text(json.dumps(data))
        put(path, remote + path.name)
    print(f"STAGED {name} from Hugging Face {sha}", flush=True)


def collect_history(once):
    state = json.loads(STATE.read_text()) if STATE.is_file() else {"done": [], "pending": None}
    while True:
        try:
            state["done"] = [name for name in state["done"] if time_of(name) >= oldest_slot(current_slot())]
            pending = state["pending"]
            if pending is not None and time_of(pending["name"]) < oldest_slot(current_slot()):
                pending = state["pending"] = None
                write_state(state)
            if pending is None:
                next_item = next_complete(state)
                if next_item:
                    sha, name = next_item
                    pending = state["pending"] = {"sha": sha, "name": name}
                    write_state(state)
            if pending:
                upload_history(pending["sha"], pending["name"])
                state["done"].append(pending["name"])
                state["pending"] = None
                write_state(state)
                if not once:
                    continue
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"HISTORY RETRY: {error}", flush=True)
            if once:
                raise
        if once:
            return
        time.sleep(120)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("weather", "history"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    if args.mode == "weather":
        collect_weather(args.once)
    else:
        collect_history(args.once)


if __name__ == "__main__":
    main()
