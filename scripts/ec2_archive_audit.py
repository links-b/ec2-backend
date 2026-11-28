#!/usr/bin/env python3
"""Measure an exact day of indexed EC2 snapshots using filesystem allocation."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil

from ec2_blocks import FORMAT
from ec2_format import FRAMES, INTERVAL, SLOT_BYTES, SLOT_COUNT, current_slot, latest_window, name_at, oldest_slot, sync_directory

TWO_TIB = 2 * 1024 ** 4


def audit(root, end):
    counts = {}
    payload = allocated = 0
    missing = []
    max_seconds = 0
    for stamp in range(oldest_slot(end), end + INTERVAL, INTERVAL):
        name = name_at(stamp)
        folder = root / name
        path = folder / "index.json"
        if not path.is_file():
            missing.append(name)
            continue
        frame = json.loads(path.read_text())
        if frame["format"] != FORMAT:
            raise ValueError(f"Unexpected format: {path}")
        counts[frame["source"]] = counts.get(frame["source"], 0) + 1
        payload += frame["payload_bytes"]
        allocated += frame["allocated_bytes"] + path.stat().st_blocks * 512 + folder.stat().st_blocks * 512
        allocated += sum((folder / s["name"]).stat().st_blocks * 512 for s in frame["shards"])
        max_seconds = max(max_seconds, frame.get("calculation_seconds", 0))
    disk = shutil.disk_usage(root)
    return {"first_utc": name_at(oldest_slot(end)), "last_utc": name_at(end),
            "slots_expected": SLOT_COUNT, "slots_available": SLOT_COUNT - len(missing),
            "slots_missing": missing, "sources": counts, "payload_bytes": payload,
            "uncompressed_equivalent_bytes": (SLOT_COUNT - len(missing)) * SLOT_BYTES,
            "allocated_bytes": allocated, "volume_total_bytes": disk.total,
            "volume_available_bytes": disk.free, "max_calculation_seconds": max_seconds,
            "fits_2_tib": allocated <= TWO_TIB if not missing else None}


def save_audit(root, end):
    result = audit(root, end)
    temporary = root / "capacity.part"
    temporary.write_text(json.dumps(result, indent=2) + "\n")
    temporary.replace(root / "capacity.json")
    sync_directory(root)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=FRAMES)
    parser.add_argument("--end", type=datetime.fromisoformat)
    args = parser.parse_args()
    end = current_slot(args.end.timestamp()) if args.end else latest_window(args.root)
    print(json.dumps(audit(args.root, end), indent=2))


if __name__ == "__main__":
    main()
