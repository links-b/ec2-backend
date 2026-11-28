#!/usr/bin/env python3
"""Install a checksum-pinned source collector release and keep the preceding version."""

import fcntl
from hashlib import file_digest
from pathlib import Path, PurePosixPath
import os
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time

ROOT = Path("/opt/tokyo-collector")
RELEASES = ROOT / "releases"
CURRENT = ROOT / "current"
BOOTSTRAP_UV = ROOT / "bootstrap/bin/uv"
BUCKET = Path("/etc/tokyo-collector-deploy-bucket")
RELEASE_PATTERN = re.compile(r"[a-f0-9]{40}-[1-9][0-9]{0,10}-[1-9][0-9]{0,4}|bootstrap")
SERVICE = "tokyo-source-collector@"
REQUIRED = {"pyproject.toml", "uv.lock", ".python-version", "scripts/ec2_collect.py"}


def command(*args, **options):
    return subprocess.run(args, check=True, timeout=300, **options)


def unpack(artifact, target):
    with tarfile.open(artifact, "r:gz") as archive:
        members = archive.getmembers()
        regular = set()
        if len(members) > 200 or sum(member.size for member in members) > 8 * 1024**2:
            raise ValueError("Collector artifact is oversized")
        for member in members:
            path = PurePosixPath(member.name)
            parts = path.parts
            if member.isdir() and parts == ("scripts",):
                continue
            allowed = member.name in REQUIRED or (
                len(parts) == 2 and parts[0] == "scripts" and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*\.py", parts[1])
            )
            if member.name != str(path) or not member.isfile() or not allowed or member.name in regular:
                raise ValueError("Unexpected collector artifact member")
            regular.add(member.name)
        if not REQUIRED <= regular:
            raise ValueError("Collector artifact is missing required files")
        archive.extractall(target, filter="data")


def verify(path, checksum):
    with path.open("rb") as file:
        digest = file_digest(file, "sha256").hexdigest()
    if digest != checksum:
        raise ValueError("Collector artifact checksum mismatch")


def select(path):
    temp = ROOT / ".current"
    temp.unlink(missing_ok=True)
    if path is None:
        CURRENT.unlink(missing_ok=True)
        return
    temp.symlink_to(path)
    temp.replace(CURRENT)


def units():
    return ["weather", *(["history"] if subprocess.run(
        ["systemctl", "is-enabled", "--quiet", SERVICE + "history"], check=False, timeout=15,
    ).returncode == 0 else [])]


def restart(active):
    for service in active:
        command("systemctl", "restart", SERVICE + service)
    time.sleep(3)
    for service in active:
        command("systemctl", "is-active", "--quiet", SERVICE + service)


def activate(artifact, name, checksum, bootstrap=False):
    verify(artifact, checksum)
    destination = RELEASES / name
    previous = CURRENT.resolve(strict=True) if CURRENT.is_symlink() else None
    if previous == destination and not bootstrap:
        return
    if previous and not bootstrap and previous.name != "bootstrap":
        installed = tuple(map(int, previous.name.split("-")[1:]))
        candidate = tuple(map(int, name.split("-")[1:]))
        if candidate <= installed:
            raise ValueError("Refusing a stale collector release")
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(mode=0o755)
    try:
        unpack(artifact, destination)
        # Only uv and locked wheels run here. Smoke tests execute as the service user.
        command(str(BOOTSTRAP_UV), "sync", "--locked", "--extra", "collector", "--no-build",
                "--python", "/usr/bin/python3.11", cwd=destination,
                env={**os.environ, "UV_PYTHON_DOWNLOADS": "never", "UV_LINK_MODE": "copy"})
        command("runuser", "-u", "tokyo-collector", "--", "env", f"PYTHONPATH={destination / 'scripts'}",
                str(destination / ".venv/bin/python"), "-c", "import clouds, ec2_collect, huggingface_hub")
    except Exception:
        shutil.rmtree(destination)
        raise
    select(destination)
    if not bootstrap:
        enabled = units()
        try:
            restart(enabled)
        except Exception:
            select(previous)
            if previous is not None:
                restart(enabled)
            raise
    for path in RELEASES.iterdir():
        if path not in (previous, destination) and RELEASE_PATTERN.fullmatch(path.name) and path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
    print("Activated collector release", name, flush=True)


def main():
    if len(sys.argv) not in (3, 4):
        raise SystemExit("Usage: collector-deploy RELEASE SHA256 [LOCAL_ARTIFACT]")
    name, checksum = sys.argv[1:3]
    bootstrap = len(sys.argv) == 4
    if not RELEASE_PATTERN.fullmatch(name) or not re.fullmatch(r"[a-f0-9]{64}", checksum) or bootstrap != (name == "bootstrap"):
        raise SystemExit("Invalid collector release identifier or hash")
    RELEASES.mkdir(parents=True, exist_ok=True)
    with (ROOT / ".deploy.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if bootstrap:
            activate(Path(sys.argv[3]), name, checksum, bootstrap=True)
            return
        with TemporaryDirectory(dir=ROOT) as scratch:
            local = Path(scratch) / "release.tar.gz"
            command("aws", "s3api", "get-object", "--bucket", BUCKET.read_text().strip(),
                    "--key", f"releases/collector/{name}.tar.gz", str(local), stdout=subprocess.DEVNULL)
            activate(local, name, checksum)


if __name__ == "__main__":
    main()
