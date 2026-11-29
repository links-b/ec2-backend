"""Submit bounded CFD jobs via the existing EC2 S3 gateway endpoint."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from ec2_cfd_patch import (RESULT, RESULT_BYTES, checksum, job_key, pack_job,
                           result_key, unpack_job, unpack_result)

MAX_PATCHES = 64
DEFAULT_PATCHES = 16
WAIT_SECONDS = 100
TRANSFER_WORKERS = 8
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")


def aws(*arguments):
    proc = subprocess.run(("aws", "--no-cli-pager", "s3api", *arguments, "--output", "json"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12, check=True)
    return json.loads(proc.stdout or "{}")


def ready(bucket, stamp):
    prefix = f"v1/results/{stamp}/"
    items = aws("list-objects-v2", "--bucket", bucket, "--prefix", prefix).get("Contents", [])
    return {obj["Key"]: obj["Size"] for obj in items if obj["Size"] in (RESULT.size, RESULT_BYTES)}


def upload(bucket, task, data, stamp, steps, existing):
    roofs, wind = data
    body = pack_job(task, roofs, wind, stamp, steps)
    digest = sha256(body).digest()
    key = job_key(stamp, task, digest)
    unpack_job(body, key)
    target = result_key(key)
    if target not in existing:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "job.bin"
            path.write_bytes(body)
            aws("put-object", "--bucket", bucket, "--key", key, "--body", str(path),
                "--checksum-algorithm", "SHA256", "--checksum-sha256", checksum(body))
    return target, (task, digest)


def download(bucket, key, size, task, digest):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "result.bin"
        response = aws("get-object", "--bucket", bucket, "--key", key, "--checksum-mode", "ENABLED",
                       "--range", f"bytes=0-{size-1}", str(path))
        if path.stat().st_size != size:
            raise ValueError("incomplete CFD result")
        body = path.read_bytes()
        # S3 ranged GET omits object checksums. Verify the full payload against its HEAD checksum.
        head = aws("head-object", "--bucket", bucket, "--key", key, "--checksum-mode", "ENABLED",
                   "--if-match", response["ETag"])
        if head["ContentLength"] != size or head.get("ChecksumSHA256") != checksum(body):
            raise ValueError("CFD result checksum mismatch")
    return task, unpack_result(body, task, digest)


def try_operation(op, *args):
    try:
        return op(*args)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None


def offload(bucket, prepared, stamp, steps):
    """Return validated results. The caller locally solves any missing patch."""
    if not prepared:
        return {}
    existing = try_operation(ready, bucket, stamp)
    if existing is None:
        return {}
    deadline = time.monotonic() + WAIT_SECONDS
    results = {}
    with ThreadPoolExecutor(max_workers=TRANSFER_WORKERS) as pool:
        jobs = dict(item for item in pool.map(
            lambda pair: try_operation(upload, bucket, *pair, stamp, steps, existing),
            prepared.items()) if item is not None)
        while jobs and time.monotonic() < deadline:
            available = jobs.keys() & existing.keys()
            transfers = [(key, existing[key], *jobs[key]) for key in available]
            downloaded = pool.map(lambda args: try_operation(download, bucket, *args), transfers)
            for item in downloaded:
                if item is not None:
                    results[item[0]] = item[1]
            for key in available:
                del jobs[key]
            if jobs:
                time.sleep(min(2, max(0, deadline - time.monotonic())))
                existing = try_operation(ready, bucket, stamp)
                if existing is None:
                    break
    return results
