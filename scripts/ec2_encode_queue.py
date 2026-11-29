"""Submit one content-addressed encode job per tile and assemble complete results."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time

import zstandard as zstd

from ec2_encode_worker import (MAX_BAKE, MAX_INPUT, MAX_RESULT, VERSION, checksum, decode_result,
                               geometry_header, job_digest, result_key)

BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
WORKERS = 16
RESULT_WAIT_SECONDS = 1000


def aws(*args):
    response = subprocess.run(["aws", "--no-cli-pager", "s3api", *args, "--output", "json"], check=True,
                              stdout=subprocess.PIPE, timeout=90)
    return json.loads(response.stdout or "{}")


class EncoderBatch:
    def __init__(self, bucket, batch, slot, entries, geometry):
        if not BUCKET.fullmatch(bucket) or re.fullmatch(r"[0-9a-f]{64}", batch) is None:
            raise ValueError("Invalid texture encode bucket or batch identity")
        self.bucket, self.batch, self.slot = bucket, batch, slot
        self.entries, self.geometry = entries, geometry
        self.jobs = {}

    def completed(self):
        prefix = f"{VERSION}/results/{self.batch}/"
        contents = aws("list-objects-v2", "--bucket", self.bucket, "--prefix", prefix).get("Contents", [])
        return {item["Key"] for item in contents if item["Key"].startswith(prefix)}

    def submit(self, tile, ready):
        bake, source = self.entries[tile]
        size = bake.stat().st_size
        if not 0 < size <= MAX_BAKE:
            raise ValueError(f"Unexpected bake size for {tile}")
        mesh = self.geometry[tile, source["atlas"]]
        header = geometry_header(self.slot, mesh)
        compressor = zstd.ZstdCompressor(level=1, write_checksum=True, write_content_size=True)
        with TemporaryDirectory() as directory:
            staged = Path(directory) / "source.npz.zst"
            with bake.open("rb") as view, staged.open("wb") as file:
                with compressor.stream_writer(file, size=size) as wire:
                    shutil.copyfileobj(view, wire, 1024**2)
            if not 0 < staged.stat().st_size <= MAX_INPUT:
                raise ValueError(f"Unexpected compressed bake size for {tile}")
            payload = staged.read_bytes()
            digest = job_digest(payload, header)
            key = f"{VERSION}/jobs/{self.batch}/{tile}-{digest}.npz.zst"
            target = result_key(key)
            if target not in ready:
                # Identical writes can trigger another message after a failed batch. Results are conditionally put once.
                aws("put-object", "--bucket", self.bucket, "--key", key, "--body", str(staged),
                    "--metadata", json.dumps({"geometry": header}), "--checksum-algorithm", "SHA256",
                    "--checksum-sha256", checksum(payload))
        return tile, target

    def dispatch(self):
        ready = self.completed()
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            self.jobs = dict(pool.map(lambda tile: self.submit(tile, ready), self.entries))
        targets = set(self.jobs.values())
        print(f"Waiting for {len(targets)} Lambda tile results for {self.slot}", flush=True)
        deadline = time.monotonic() + RESULT_WAIT_SECONDS
        while missing := targets - self.completed():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{len(missing)} encode jobs still missing; leaving the published release in place")
            time.sleep(5)

    def result(self, tile):
        key = self.jobs[tile]
        args = ("--bucket", self.bucket, "--key", key)
        head = aws("head-object", *args)
        size = head["ContentLength"]
        if type(size) is not int or not 0 < size <= MAX_RESULT:
            raise ValueError("Unexpected encoded tile size")
        with TemporaryDirectory() as directory:
            output = Path(directory) / "result.zip"
            response = aws("get-object", *args, "--if-match", head["ETag"], "--checksum-mode", "ENABLED", str(output))
            if output.stat().st_size != size:
                raise ValueError("Encoded tile transfer was incomplete")
            payload = output.read_bytes()
            if checksum(payload) != response.get("ChecksumSHA256"):
                raise ValueError("Encoded tile checksum differs")
        _, source = self.entries[tile]
        atlas = source["atlas"]
        return decode_result(payload, tile, atlas, self.slot, self.geometry[tile, atlas], source)
