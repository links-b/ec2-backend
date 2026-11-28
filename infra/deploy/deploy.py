#!/usr/bin/python3
"""Activate one GitHub release requested by the fixed SSM Document."""
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import time
from urllib.request import urlopen

BASE = Path('/opt/tokyo-ec2-backend')
RUNTIME = Path('/srv/tokyo-compute/runtime/bin/python3.11')
TOOLS = Path('/usr/local/libexec/tokyo-ec2-deploy')
BUCKET_FILE = Path('/etc/tokyo-ec2-deploy-bucket')
RELEASE = re.compile(r'[0-9a-f]{40}-[1-9][0-9]{0,9}-[1-9][0-9]{0,3}')
CHECKSUM = re.compile(r'[0-9a-f]{64}')
SERVICES = ('tokyo-s3-weather', 'tokyo-s3-ingest', 'tokyo-cpu-archive', 'tokyo-regional-api')


def run(*args, **kwargs):
    subprocess.run(args, check=True, timeout=240, **kwargs)


def unpack(archive, directory):
    with tarfile.open(archive, 'r:gz') as tar:
        members = tar.getmembers()
        if len(members) > 128 or sum(entry.size for entry in members) > 512 * 1024**2:
            raise ValueError('Unexpected artifact size')
        seen = set()
        for entry in members:
            name = PurePosixPath(entry.name)
            if name in seen or name.is_absolute() or '..' in name.parts:
                raise ValueError('Unexpected artifact path')
            seen.add(name)
            if entry.isdir() and str(name) in ('scripts', 'tests', 'wheels'):
                continue
            suffixes = {'scripts': '.py', 'tests': '.py', 'wheels': '.whl'}
            if not entry.isfile() or not (str(name) == 'requirements.lock' or
                    len(name.parts) == 2 and name.parts[0] in suffixes and name.suffix == suffixes[name.parts[0]]):
                raise ValueError('Unexpected artifact member')
        tar.extractall(directory, filter='data')


def current():
    pointer = BASE / 'current'
    if not pointer.is_symlink():
        return None
    destination = Path(os.readlink(pointer))
    if destination.parent != Path('releases') or not RELEASE.fullmatch(destination.name):
        raise ValueError('Invalid current release pointer')
    return destination.name


def select(release):
    pointer = BASE / 'current'
    if release is None:
        pointer.unlink(missing_ok=True)
        return
    if not RELEASE.fullmatch(release) or not (BASE / 'releases' / release).is_dir():
        raise ValueError('Release directory unavailable')
    temporary = BASE / 'current.next'
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(Path('releases') / release)
    temporary.replace(pointer)


def restart_and_check():
    run('systemctl', 'restart', *SERVICES)
    for _ in range(3):
        time.sleep(3)
        for service in SERVICES:
            run('systemctl', 'is-active', '--quiet', service)
        with urlopen('http://127.0.0.1:8765/health', timeout=4) as response:
            if response.status != 200:
                raise RuntimeError('Regional API health check failed')


def activate(release, checksum):
    releases = BASE / 'releases'
    release_dir = releases / release
    archive = BASE / 'download.tar.gz'
    pending = BASE / 'pending.json'
    if pending.is_file():
        select(json.loads(pending.read_text())['previous'])
        restart_and_check()
        pending.unlink()
    previous = current()
    if previous == release:
        print(f'Already running {release}')
        return
    if previous and tuple(map(int, release.split('-')[1:])) <= tuple(map(int, previous.split('-')[1:])):
        raise ValueError('Refusing to activate an older GitHub run')
    if shutil.disk_usage(BASE).free < 2 * 1024**3:
        raise OSError('Insufficient space for a new release and the rollback copy')
    archive.unlink(missing_ok=True)
    if release_dir.exists():
        shutil.rmtree(release_dir)
    bucket = BUCKET_FILE.read_text().strip()
    try:
        run('aws', 's3api', 'get-object', '--bucket', bucket, '--key',
            f'releases/{release}.tar.gz', str(archive), stdout=subprocess.DEVNULL)
        with archive.open('rb') as stream:
            digest = sha256()
            for chunk in iter(lambda: stream.read(1024**2), b''):
                digest.update(chunk)
            if digest.hexdigest() != checksum:
                raise ValueError('Artifact checksum mismatch')
        release_dir.mkdir(mode=0o755)
        unpack(archive, release_dir)
        venv = release_dir / '.venv'
        venv.mkdir()
        shutil.chown(venv, user='ec2-user', group='ec2-user')
        env = {**os.environ, 'UV_CACHE_DIR': '/tmp/tokyo-ec2-uv', 'PYTHONPATH': str(release_dir / 'scripts')}
        as_user = ('runuser', '-u', 'ec2-user', '--', '/usr/bin/setpriv', '--no-new-privs', '--')
        run(*as_user, str(TOOLS / 'uv'), 'venv', '--offline', '--python', str(RUNTIME), str(venv),
            cwd=release_dir, env=env)
        python = venv / 'bin/python'
        run(*as_user, str(TOOLS / 'uv'), 'pip', 'sync', '--offline', '--no-index', '--link-mode', 'copy',
            '--require-hashes', '--find-links', str(release_dir / 'wheels'), '--python', str(python),
            str(release_dir / 'requirements.lock'), cwd=release_dir, env=env)
        run(*as_user, str(python), '-m', 'unittest', 'discover', '-s', 'tests', cwd=release_dir, env=env)
        run(*as_user, str(python), '-c', 'import ec2_cpu_archive, ec2_ingest', cwd=release_dir, env=env)
        temporary = pending.with_suffix('.part')
        temporary.write_text(json.dumps({'previous': previous}))
        temporary.replace(pending)
        try:
            select(release)
            restart_and_check()
        except Exception:
            select(previous)
            restart_and_check()
            pending.unlink()
            raise
        pending.unlink()
    finally:
        archive.unlink(missing_ok=True)
    for directory in releases.iterdir():
        if (directory.name not in (release, previous) and RELEASE.fullmatch(directory.name)
                and directory.is_dir() and not directory.is_symlink()):
            shutil.rmtree(directory)
    print(f'Activated {release}')


def main():
    if len(sys.argv) != 3 or not RELEASE.fullmatch(sys.argv[1]) or not CHECKSUM.fullmatch(sys.argv[2]):
        raise SystemExit('Invalid release or checksum')
    os.environ['AWS_DEFAULT_REGION'] = 'ap-northeast-1'
    os.environ['AWS_PAGER'] = ''
    (BASE / 'releases').mkdir(parents=True, exist_ok=True)
    with (BASE / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        activate(*sys.argv[1:])


if __name__ == '__main__':
    main()
