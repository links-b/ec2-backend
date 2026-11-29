#!/usr/bin/python3
"""Activate one GitHub release requested by the fixed SSM Document."""
import ast
from contextlib import ExitStack, contextmanager
import fcntl
from hashlib import sha256
import json
import os
import pwd
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from urllib.request import urlopen

BASE = Path('/opt/tokyo-ec2-backend')
TOOLS = Path('/usr/local/libexec/tokyo-ec2-deploy')
BUCKET_FILE = Path('/etc/tokyo-ec2-deploy-bucket')
ROLE_FILE = Path('/etc/tokyo-ec2-deploy-role')
COMPUTE_LOCKS = Path('/srv/tokyo-compute/frames/.locks')
COMPUTE_QUEUE = BASE / 'compute-queued.json'
RELEASE = re.compile(r'[0-9a-f]{40}-[1-9][0-9]{0,9}-[1-9][0-9]{0,3}')
CHECKSUM = re.compile(r'[0-9a-f]{64}')
COMPUTE_SERVICES = ('tokyo-s3-weather', 'tokyo-s3-ingest', 'tokyo-cpu-archive')
API_SERVICE = 'tokyo-regional-api'
SERVE_SERVICES = ('tokyo-frame-mirror', API_SERVICE)
SERVE_MODULES = ('ec2_region_api', 'ec2_frame_sync')
PUBLISHER = 'tokyo-frame-publisher'
COMPUTE_MODULES = ('ec2_cpu_archive', 'ec2_ingest', 'ec2_frame_sync')


def host_configuration():
    role = ROLE_FILE.read_text().strip() if ROLE_FILE.is_file() else 'combined'
    services = COMPUTE_SERVICES
    runtime = Path('/srv/tokyo-compute/runtime/bin/python3.11')
    if role == 'lighting':
        return Path('/srv/tokyo-lighting/runtime/bin/python3.11'), ('tokyo-lighting-bake.timer',), (
            'ec2_run_lightmaps', 'ec2_lightmap_prt', 'xatlas')
    if role == 'serve':
        return Path('/srv/tokyo-serve/runtime/bin/python3.11'), SERVE_SERVICES, SERVE_MODULES
    modules = ('ec2_cpu_archive', 'ec2_ingest')
    if role == 'compute':
        return runtime, (*services, PUBLISHER), (*modules, 'ec2_frame_sync')
    if role == 'combined':
        if Path(f'/etc/systemd/system/{PUBLISHER}.service').is_file():
            services = (*services, PUBLISHER)
            modules = (*modules, 'ec2_frame_sync')
        return runtime, (*services, API_SERVICE), (*modules, 'ec2_region_api')
    raise ValueError(f'Invalid deployment host role {role}')


def runtime_inputs(release, entry_points):
    scripts = {path.stem: path for path in (release / 'scripts').glob('*.py')}
    check = list(entry_points)
    hashes = {}
    while check:
        name = check.pop()
        if name in hashes:
            continue
        source = scripts[name].read_bytes()
        hashes[name] = sha256(source).hexdigest()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                check.extend(alias.name.partition('.')[0] for alias in node.names
                             if alias.name.partition('.')[0] in scripts)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported = node.module.partition('.')[0]
                if imported in scripts:
                    check.append(imported)
    requirements = (release / 'requirements.lock').read_text().splitlines()
    return hashes, tuple(line.strip() for line in requirements if line.strip() and not line.lstrip().startswith('#'))


def save_compute_queue(release, checksum):
    pending = COMPUTE_QUEUE.with_suffix('.part')
    pending.write_text(json.dumps({'release': release, 'checksum': checksum}))
    pending.replace(COMPUTE_QUEUE)
    print(f'Queued {release} for the next idle compute frame boundary')


@contextmanager
def compute_boundary():
    user = pwd.getpwnam('ec2-user')
    try:
        COMPUTE_LOCKS.mkdir()
    except FileExistsError:
        pass
    else:
        os.chown(COMPUTE_LOCKS, user.pw_uid, user.pw_gid)
    with ExitStack() as handles:
        directory = os.open(COMPUTE_LOCKS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        handles.callback(os.close, directory)
        for index in range(48):
            fd = os.open(str(index), os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644, dir_fd=directory)
            handles.callback(os.close, fd)
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError('Invalid compute frame lock')
            if metadata.st_uid == 0:
                os.fchown(fd, user.pw_uid, user.pw_gid)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def activate_queued():
    if not COMPUTE_QUEUE.is_file():
        return
    if ROLE_FILE.read_text().strip() != 'compute':
        raise ValueError('Only the compute worker may use the frame-boundary queue')
    queued = json.loads(COMPUTE_QUEUE.read_text())
    release, checksum = queued['release'], queued['checksum']
    if not RELEASE.fullmatch(release) or not CHECKSUM.fullmatch(checksum):
        raise ValueError('Invalid compute queue entry')
    with compute_boundary() as idle:
        if idle:
            activate(release, checksum, at_boundary=True)
            COMPUTE_QUEUE.unlink(missing_ok=True)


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
            if not entry.isfile() or not (str(name) in ('requirements.lock', 'requirements-lighting.lock') or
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


def check_running(services):
    for service in services:
        run('systemctl', 'is-active', '--quiet', service)
    if API_SERVICE in services:
        check_api('/health')


def check_api(path):
    with urlopen(f'http://127.0.0.1:8765{path}', timeout=4) as response:
        if response.status != 200:
            raise RuntimeError(f'Regional API {path[1:]} check failed')


def restart_and_check(services):
    restartable = tuple(unit for unit in services if not unit.endswith('.timer'))
    if restartable:
        run('systemctl', 'restart', *restartable)
    for _ in range(3):
        time.sleep(3)
        check_running(services)


def release_order(release):
    return tuple(map(int, release.split('-')[1:]))


def skip_unchanged_serve(release, previous, candidate, checked):
    if runtime_inputs(previous, SERVE_MODULES) != runtime_inputs(candidate, SERVE_MODULES):
        return False
    try:
        check_running(SERVE_SERVICES)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False
    check_api('/ready')
    shutil.rmtree(candidate)
    temporary = checked.with_suffix('.part')
    temporary.write_text(f'{release}\n')
    temporary.replace(checked)
    print(f'Serving runtime unchanged in {release}; retained live API and frame mirror')
    return True


def remove_release(directory):
    with (directory / '.lease').open('a') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        shutil.rmtree(directory)
        return True


def activate(release, checksum, at_boundary=False):
    runtime, services, modules = host_configuration()
    is_compute = services == (*COMPUTE_SERVICES, PUBLISHER)
    is_serve = services == SERVE_SERVICES
    releases = BASE / 'releases'
    release_dir = releases / release
    archive = BASE / 'download.tar.gz'
    scratch = release_dir / '.preflight'
    pending = BASE / 'pending.json'
    checked = BASE / 'serve-checked-release'
    if pending.is_file() and (not is_compute or at_boundary):
        select(json.loads(pending.read_text())['previous'])
        restart_and_check(services)
        pending.unlink()
    previous = current()
    last_checked = checked.read_text().strip() if is_serve and checked.exists() else None
    if last_checked is not None and not RELEASE.fullmatch(last_checked):
        raise ValueError('Invalid last checked serve release')
    latest = max(filter(None, (previous, last_checked)), key=release_order, default=None)
    if latest == release:
        print(f'Already processed {release}')
        return
    if latest and release_order(release) <= release_order(latest):
        raise ValueError('Refusing to activate an older GitHub run')
    if shutil.disk_usage(BASE).free < 2 * 1024**3:
        raise OSError('Insufficient space for a new release and the rollback copy')
    archive.unlink(missing_ok=True)
    if release_dir.exists() and not remove_release(release_dir):
        raise RuntimeError('Release directory is in use')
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
        lease = release_dir / '.lease'
        lease.touch(mode=0o644)
        lease.chmod(0o644)
        unpack(archive, release_dir)
        if is_serve and previous and skip_unchanged_serve(release, releases / previous, release_dir, checked):
            return
        if is_compute and not at_boundary:
            if previous and not pending.is_file() and (
                runtime_inputs(releases / previous, COMPUTE_MODULES) == runtime_inputs(release_dir, COMPUTE_MODULES)
            ):
                shutil.rmtree(release_dir)
                COMPUTE_QUEUE.unlink(missing_ok=True)
                print(f'Compute runtime unchanged in {release}; ongoing calculations are preserved')
                return
            shutil.rmtree(release_dir)
            save_compute_queue(release, checksum)
            return
        venv = release_dir / '.venv'
        venv.mkdir()
        shutil.chown(venv, user='ec2-user', group='ec2-user')
        scratch.mkdir(mode=0o750)
        shutil.chown(scratch, user='ec2-user', group='ec2-user')
        temporary_files = scratch / 'tmp'
        temporary_files.mkdir()
        shutil.chown(temporary_files, user='ec2-user', group='ec2-user')
        env = {**os.environ, 'UV_CACHE_DIR': str(scratch / 'uv'), 'TMPDIR': str(temporary_files),
               'XDG_CACHE_HOME': str(scratch), 'PYTHONPATH': str(release_dir / 'scripts')}
        as_user = ('runuser', '-u', 'ec2-user', '--', '/usr/bin/setpriv', '--no-new-privs', '--')
        run(*as_user, str(TOOLS / 'uv'), 'venv', '--offline', '--python', str(runtime), str(venv),
            cwd=release_dir, env=env)
        python = venv / 'bin/python'
        requirements = 'requirements-lighting.lock' if services == ('tokyo-lighting-bake.timer',) else 'requirements.lock'
        run(*as_user, str(TOOLS / 'uv'), 'pip', 'sync', '--offline', '--no-index', '--link-mode', 'copy',
            '--require-hashes', '--find-links', str(release_dir / 'wheels'), '--python', str(python),
            str(release_dir / requirements), cwd=release_dir, env=env)
        run(*as_user, str(python), '-m', 'unittest', 'discover', '-s', 'tests', cwd=release_dir, env=env)
        run(*as_user, str(python), '-c', 'import ' + ', '.join(modules), cwd=release_dir, env=env)
        if is_serve:
            run(*as_user, str(python), str(TOOLS / 'check-serve-data.py'), cwd=release_dir, env=env)
        temporary = pending.with_suffix('.part')
        temporary.write_text(json.dumps({'previous': previous}))
        temporary.replace(pending)
        try:
            select(release)
            restart_and_check(services)
        except Exception:
            select(previous)
            restart_and_check(services)
            pending.unlink()
            raise
        pending.unlink()
    finally:
        archive.unlink(missing_ok=True)
        if scratch.exists():
            shutil.rmtree(scratch)
    for directory in releases.iterdir():
        if (directory.name not in (release, previous) and RELEASE.fullmatch(directory.name)
                and directory.is_dir() and not directory.is_symlink()):
            remove_release(directory)
    print(f'Activated {release}')


def acquire_deploy_lock(lock, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.25, remaining))


def main():
    queued = sys.argv[1:] == ['--queued']
    if not queued and (len(sys.argv) != 3 or not RELEASE.fullmatch(sys.argv[1]) or not CHECKSUM.fullmatch(sys.argv[2])):
        raise SystemExit('Invalid release or checksum')
    os.environ['AWS_DEFAULT_REGION'] = 'ap-northeast-1'
    os.environ['AWS_PAGER'] = ''
    (BASE / 'releases').mkdir(parents=True, exist_ok=True)
    with (BASE / 'lock').open('a') as lock:
        os.fchmod(lock.fileno(), 0o644)
        if not acquire_deploy_lock(lock, 0 if queued else 90):
            if queued:
                return
            raise TimeoutError('Deployment lock remained busy for 90 seconds')
        if queued:
            activate_queued()
        else:
            activate(*sys.argv[1:])


if __name__ == '__main__':
    main()
