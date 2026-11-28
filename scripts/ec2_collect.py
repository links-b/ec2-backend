#!/usr/bin/env python3
"""Collect public inputs and transfer one completed HF archive slot at a time."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen

from ec2_blocks import FORMAT
from ec2_format import BUCKET, SLOT_COUNT, SLOT_PATTERN, current_slot, name_at, oldest_slot, time_of
from regional_store import DIRECTORY
from regional_weather import load, WEATHER
from weather_history import cloud_archive_at

REPO = "taigatakano/tokyo"
AWS = Path.home() / ".local/bin/aws"
STATE = DIRECTORY / "ec2-history-transfer.json"


def aws(*args):
    subprocess.run([str(AWS), "s3api", *args, "--bucket", BUCKET,
                    "--profile", "ec2-workshop", "--no-cli-pager"],
                   check=True, stdout=subprocess.DEVNULL, timeout=600)


def put(path, key):
    aws("put-object", "--key", key, "--body", str(path))


def read_json(url):
    with urlopen(url, timeout=60) as response:
        return json.load(response)


def write_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE)


def collect_weather(once):
    sent = {}
    while True:
        try:
            now = datetime.now(timezone.utc)
            load(now, refresh=True)
            cloud = cloud_archive_at(now)
            if not cloud or now.timestamp() - int(cloud.stem) > 900:
                subprocess.run([sys.executable, str(Path(__file__).with_name("clouds.py"))],
                               check=True, timeout=140)
                cloud = cloud_archive_at(now)
            for name, path in (("jma-msm.npz", WEATHER), ("cloud.bin", cloud)):
                if path and sent.get(name) != path.stat().st_mtime_ns:
                    revision = path.stat().st_mtime_ns
                    put(path, "incoming/weather/" + name)
                    sent[name] = revision
                    print(f"SENT {name} {now.isoformat()}", flush=True)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"WEATHER RETRY: {error}", flush=True)
            if once:
                raise
        if once:
            return
        time.sleep(120)


def next_complete(state):
    from huggingface_hub import HfApi

    now = current_slot()
    api = HfApi(token=False)
    info = api.dataset_info(REPO)
    for entry in sorted(info.siblings, key=lambda v: v.rfilename, reverse=True):
        path = entry.rfilename.split("/")
        if len(path) == 3 and path[2] == "index.json" and SLOT_PATTERN.fullmatch(path[1]):
            stamp = time_of(path[1])
            if oldest_slot(now) <= stamp < now and stamp == current_slot(stamp) and path[1] not in state["done"]:
                return info.sha, path[1]
    return None


def upload_history(sha, name):
    prefix = f"https://huggingface.co/datasets/{REPO}/resolve/{sha}/data/{name}/"
    remote = f"incoming/history/{name}/"
    data = read_json(prefix + "index.json")
    files = [entry["name"] for entry in data["shards"]]
    if (len(set(files)) != 36 or len(files) != 36 or
            any(not re.fullmatch(r"y\d{6}-x\d{6}\.tar", f) for f in files)):
        raise ValueError("Unexpected Hugging Face archive contents")
    def transfer(entry):
        with TemporaryDirectory(prefix="tokyo-hf-ingest-") as scratch:
            file = Path(scratch) / entry["name"]
            with urlopen(prefix + file.name, timeout=120) as src, file.open("wb") as out:
                shutil.copyfileobj(src, out, 2 ** 20)
            with file.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if file.stat().st_size != entry["bytes"] or digest != entry["sha256"]:
                raise ValueError(f"Archive SHA mismatch: {file.name}")
            put(file, remote + file.name)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(transfer, data["shards"]))
    with TemporaryDirectory() as directory:
        path = Path(directory) / "index.json"
        path.write_text(json.dumps(data))
        put(path, remote + path.name)
    print(f"STAGED {name} from Hugging Face {sha}", flush=True)
    return files


def cleanup_if_received(state):
    item = state["pending"]
    name = item["name"]
    if not SLOT_PATTERN.fullmatch(name):
        raise ValueError("Invalid pending state")
    index = f"/srv/tokyo-compute/frames/{name}/index.json"
    cmd = f"grep -q {FORMAT} {index} 2>/dev/null"
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                             "ec2-64c128t", cmd], timeout=60)
    if result.returncode != 0 and time_of(name) >= oldest_slot(current_slot()):
        return False
    for file in ["index.json", *item["files"]]:
        if file != "index.json" and not re.fullmatch(r"y\d{6}-x\d{6}\.tar", file):
            raise ValueError("Invalid pending archive filename")
        aws("delete-object", "--key", f"incoming/history/{name}/{file}")
    print(f"STAGING CLEANUP {name} received={result.returncode == 0}", flush=True)
    state["done"].append(name)
    state["done"] = [n for n in state["done"] if time_of(n) >= oldest_slot(current_slot())]
    state["pending"] = None
    write_state(state)
    return True


def collect_history():
    state = json.loads(STATE.read_text()) if STATE.is_file() else {"done": [], "pending": None}
    while True:
        try:
            pending = state["pending"]
            if pending is None:
                next_item = next_complete(state)
                if next_item:
                    sha, name = next_item
                    state["pending"] = pending = {"sha": sha, "name": name, "files": None}
                    write_state(state)
            if pending and pending["files"] is None:
                pending["files"] = upload_history(pending["sha"], pending["name"])
                write_state(state)
            if state["pending"] and cleanup_if_received(state):
                continue
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"HISTORY RETRY: {error}", flush=True)
        time.sleep(60)


def collect_capacity(end, once):
    name = name_at(end)
    source = f"/srv/tokyo-compute/validation/replay-{name}/capacity.json"
    target = DIRECTORY / f"ec2-zstd-capacity-{name}.json"
    previous = None
    while True:
        try:
            payload = subprocess.check_output(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                                               "ec2-64c128t", "cat", source], timeout=45)
            status = json.loads(payload)
            if status["last_utc"] != name or status["slots_expected"] != SLOT_COUNT:
                raise ValueError("Capacity report is for a different verification window")
            temporary = target.with_suffix(".part")
            temporary.write_bytes(payload)
            temporary.replace(target)
            completed = status["slots_available"]
            if completed != previous:
                print(f"CAPACITY {completed}/{SLOT_COUNT} slots, {status['allocated_bytes']} allocated bytes", flush=True)
                previous = completed
            if completed == SLOT_COUNT:
                return
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
            print(f"CAPACITY RETRY: {error}", flush=True)
            if once:
                raise
        if once:
            return
        time.sleep(120)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("weather", "history", "capacity"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--end", type=datetime.fromisoformat)
    args = parser.parse_args()
    if args.mode == "capacity" and (args.end is None or args.end.utcoffset() is None):
        parser.error("capacity requires --end with a time zone")
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    if args.mode == "weather":
        collect_weather(args.once)
    elif args.mode == "history":
        collect_history()
    else:
        collect_capacity(current_slot(args.end.timestamp()), args.once)


if __name__ == "__main__":
    main()
