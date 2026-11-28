"""Project activated local frames into the bounded, checksummed Lambda catalog."""

from base64 import b64encode
from hashlib import sha256
import json
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

from ec2_format import INTERVAL, MAX_INDEX_BYTES, SLOT_COUNT, current_slot, time_of
from ec2_snapshot_catalog import KEY, completed_slots, provenance

MAX_ENTRY_BYTES = 80_000
MAX_BYTES = 2 * 1024**2


def document(root):
    slots = completed_slots(root)
    if (len(slots) != SLOT_COUNT or time_of(slots[0]) < current_slot() - 2 * INTERVAL
            or any(time_of(new) - time_of(old) != INTERVAL for new, old in zip(slots, slots[1:]))):
        raise ValueError("No recent continuous raster window")
    items = {}
    for slot in slots:
        with (root / slot / "index.json").open("rb") as source:
            raw = source.read(MAX_INDEX_BYTES + 1)
        if not 0 < len(raw) <= MAX_INDEX_BYTES:
            raise ValueError("Invalid raster index size")
        items[slot] = provenance(slot, json.loads(raw))
        if len(json.dumps(items[slot], ensure_ascii=True).encode()) > MAX_ENTRY_BYTES:
            raise ValueError("Snapshot metadata exceeds its size limit")
    payload = json.dumps({"schema": 1, "slots": items}, allow_nan=False).encode()
    if len(payload) > MAX_BYTES:
        raise ValueError("Snapshot catalog exceeds its size limit")
    return payload


def publish(bucket, root, previous=None):
    payload = document(root)
    checksum = b64encode(sha256(payload).digest()).decode()
    if checksum == previous:
        return checksum
    with TemporaryDirectory() as scratch:
        output = Path(scratch) / "current.json"
        output.write_bytes(payload)
        subprocess.run(["aws", "s3api", "put-object", "--bucket", bucket, "--key", KEY, "--body", str(output),
                        "--content-type", "application/json", "--checksum-algorithm", "SHA256",
                        "--checksum-sha256", checksum, "--no-cli-pager"], check=True, timeout=15,
                       stdout=subprocess.DEVNULL)
    print(f"Published snapshot catalog ({len(payload)} bytes)", flush=True)
    return checksum
