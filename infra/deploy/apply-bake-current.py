#!/usr/bin/python3
"""Adopt the immutable release selected by the successful production CD run."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from deploy import BUCKET_FILE, CHECKSUM, RELEASE, ROLE_FILE, TOOLS


def main():
    if os.getuid() != 0 or ROLE_FILE.read_text().strip() != "lighting":
        raise PermissionError("This deployment helper requires the lighting worker")
    os.environ['AWS_DEFAULT_REGION'] = 'ap-northeast-1'
    os.environ['AWS_PAGER'] = ''
    bucket = BUCKET_FILE.read_text().strip()
    with TemporaryDirectory() as directory:
        pointer = Path(directory) / "bake-current.json"
        subprocess.run([
            "aws", "s3api", "get-object", "--bucket", bucket, "--key",
            "deployment/bake-current.json", "--range", "bytes=0-512", str(pointer),
        ], check=True, stdout=subprocess.DEVNULL, timeout=30)
        if pointer.stat().st_size > 512:
            raise ValueError("Bake release pointer exceeds 512 bytes")
        data = json.loads(pointer.read_bytes())
    if (not isinstance(data, dict) or set(data) != {"release", "checksum"} or
            not isinstance(data["release"], str) or not RELEASE.fullmatch(data["release"]) or
            not isinstance(data["checksum"], str) or not CHECKSUM.fullmatch(data["checksum"])):
        raise ValueError("Invalid bake release pointer")
    subprocess.run([str(TOOLS / "deploy.py"), data["release"], data["checksum"]], check=True, timeout=720)


if __name__ == "__main__":
    main()
