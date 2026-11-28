"""Reuse verified complete replays when a production slot is missing."""
import json
import os
from pathlib import Path
import shutil

from ec2_blocks import FORMAT, pack_name
from ec2_format import FRAMES, LAYERS, name_at, shard_tiles, shards, sync_directory, utc

VALIDATION = Path("validation")


def restore_replay(stamp, frames=FRAMES, validation=VALIDATION):
    """Promote a complete replay under the caller's slot lock."""
    slot = name_at(stamp)
    target = frames / slot
    if (target / "index.json").is_file():
        return False
    for index in sorted(validation.glob(f"replay-*/{slot}/index.json"), reverse=True):
        try:
            data = json.loads(index.read_text())
            if (data.get("format") != FORMAT or data.get("timestamp_utc") != utc(stamp).isoformat()
                    or data.get("source") != "ec2-cpu-replay"):
                continue
            expected = {name: {pack_name(r, c, layer) for r, c in shard_tiles(row, col) for layer in LAYERS}
                        for row, col, name in shards()}
            if len(data["shards"]) != len(expected) or {item["name"] for item in data["shards"]} != expected.keys():
                continue
            for name, packs in expected.items():
                actual = {file.name for file in (index.parent / name).glob("*.zstb") if file.is_file()}
                if actual != packs:
                    break
            else:
                temporary = frames / f".{slot}.restore"
                if temporary.exists():
                    shutil.rmtree(temporary)
                shutil.copytree(index.parent, temporary, copy_function=os.link)
                if target.exists():
                    # A completed index can only appear while holding this same slot lock.
                    shutil.rmtree(target)
                temporary.replace(target)
                sync_directory(frames)
                print(f"RESTORED {slot} from {index.parent.parent}", flush=True)
                return True
        except (OSError, ValueError, KeyError) as error:
            print(f"REPLAY RESTORE {slot}: {error}", flush=True)
    return False
