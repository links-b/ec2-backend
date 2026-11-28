from hashlib import sha256
from io import BytesIO, StringIO
import fcntl
import json
import os
from pathlib import Path
from subprocess import CalledProcessError
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import deploy


OLDER = f"{'a' * 40}-1-1"
CURRENT = f"{'b' * 40}-2-1"
CANDIDATE = f"{'c' * 40}-3-1"
NEWEST = f"{'d' * 40}-4-1"
ARCHIVE_SERVICES = ('tokyo-s3-weather', 'tokyo-s3-ingest', 'tokyo-cpu-archive', 'tokyo-frame-publisher')
SERVE_SERVICES = ('tokyo-frame-mirror', 'tokyo-regional-api')
LIGHTING_TIMER = 'tokyo-lighting-bake.timer'
ARTIFACT_FILES = {
    'requirements.lock': b'# Generated requirements\n',
    'requirements-lighting.lock': b'# Generated lighting requirements\n',
    'scripts/ec2_cpu_archive.py': b'from ec2_cfd import VALUE\n',
    'scripts/ec2_cfd.py': b'VALUE = 1\n',
    'scripts/ec2_ingest.py': b'',
    'scripts/ec2_frame_sync.py': b'',
    'scripts/ec2_region_api.py': b'import ec2_nested_api\n',
    'scripts/ec2_nested_api.py': b'from ec2_api_config import VALUE\n',
    'scripts/ec2_api_config.py': b'VALUE = 1\n',
    'scripts/ec2_run_lightmaps.py': b'',
}


class DeploymentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.base = self.root / 'backend'
        self.releases = self.base / 'releases'
        self.releases.mkdir(parents=True)
        self.tools = self.root / 'tools'
        self.role = self.root / 'role'
        self.bucket = self.root / 'bucket'
        self.bucket.write_text('test-deployment-bucket\n')
        self.locks = self.root / 'frame-locks'
        self.locks.mkdir()
        self.queue = self.base / 'queued.json'
        self.source = self.root / 'release.tar.gz'
        self.commands = []
        self.pending = self.base / 'pending.json'
        self.download = self.base / 'download.tar.gz'
        self.enterContext(patch.multiple(deploy, BASE=self.base, TOOLS=self.tools, ROLE_FILE=self.role,
                                         BUCKET_FILE=self.bucket, COMPUTE_LOCKS=self.locks,
                                         COMPUTE_QUEUE=self.queue))
        self.enterContext(patch.object(deploy.shutil, 'chown'))
        self.enterContext(patch.object(deploy.shutil, 'disk_usage', return_value=SimpleNamespace(free=10 * 1024**3)))
        self.enterContext(patch.object(deploy.time, 'sleep'))
        self.enterContext(patch.object(deploy.pwd, 'getpwnam',
                                       return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())))
        self.run = self.enterContext(patch.object(deploy, 'run', side_effect=self.run_command))
        self.health = self.enterContext(patch.object(deploy, 'urlopen'))
        self.health.return_value.__enter__.return_value.status = 200
        self.enterContext(patch('sys.stdout', new_callable=StringIO))
        self.seed_release(CURRENT)
        deploy.select(CURRENT)

    def seed_release(self, name):
        release = self.releases / name
        for filename, data in ARTIFACT_FILES.items():
            target = release / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return release

    def make_artifact(self, changes=None):
        with tarfile.open(self.source, 'w:gz') as archive:
            for name, data in (ARTIFACT_FILES | (changes or {})).items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, BytesIO(data))
        return sha256(self.source.read_bytes()).hexdigest()

    def run_command(self, *command, **_kwargs):
        self.commands.append((deploy.current(), command))
        if command[:3] == ('aws', 's3api', 'get-object'):
            Path(command[-1]).write_bytes(self.source.read_bytes())

    def restarts(self):
        return [(release, command[2:]) for release, command in self.commands
                if command[:2] == ('systemctl', 'restart')]

    def checked_services(self):
        return {command[3] for _, command in self.commands if command[:3] == ('systemctl', 'is-active', '--quiet')}

    def test_serve_preflight_failure_preserves_running_release(self):
        self.role.write_text('serve\n')

        def fail_preflight(*command, **kwargs):
            self.run_command(*command, **kwargs)
            if str(self.tools / 'check-serve-data.py') in command:
                raise CalledProcessError(1, command)

        self.run.side_effect = fail_preflight
        with self.assertRaises(CalledProcessError):
            deploy.activate(CANDIDATE, self.make_artifact({'scripts/ec2_api_config.py': b'VALUE = 2\n'}))

        self.assertEqual(deploy.current(), CURRENT)
        self.assertEqual(self.restarts(), [])
        self.health.assert_not_called()
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.download.exists())
        self.assertFalse((self.releases / CANDIDATE / '.preflight').exists())

    def test_serve_http_failure_after_switch_rolls_back_and_restarts_previous(self):
        self.role.write_text('serve\n')

        def health_for_active_release(*_args, **_kwargs):
            response = self.health.return_value
            response.__enter__.return_value.status = 503 if deploy.current() == CANDIDATE else 200
            return response

        self.health.side_effect = health_for_active_release
        with self.assertRaisesRegex(RuntimeError, 'health check failed'):
            deploy.activate(CANDIDATE, self.make_artifact({'scripts/ec2_api_config.py': b'VALUE = 2\n'}))

        self.assertEqual(deploy.current(), CURRENT)
        self.assertEqual(self.restarts(), [(CANDIDATE, SERVE_SERVICES), (CURRENT, SERVE_SERVICES)])
        self.assertEqual(self.checked_services(), set(SERVE_SERVICES))
        self.assertTrue((self.releases / CURRENT / 'requirements.lock').is_file())
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.download.exists())

    def test_serve_ignores_unrelated_modules_and_rejects_stale_changes(self):
        self.role.write_text('serve\n')
        checksum = self.make_artifact({'scripts/ec2_run_lightmaps.py': b'UNRELATED = 2\n'})
        deploy.activate(NEWEST, checksum)
        commands = self.commands.copy()
        deploy.activate(NEWEST, checksum)
        self.assertEqual(self.commands, commands)

        self.assertEqual(deploy.current(), CURRENT)
        self.assertEqual(self.restarts(), [])
        self.assertEqual(self.checked_services(), set(SERVE_SERVICES))
        self.health.assert_any_call('http://127.0.0.1:8765/ready', timeout=4)
        self.assertFalse((self.releases / NEWEST).exists())
        self.assertFalse(self.download.exists())

        with self.assertRaisesRegex(ValueError, 'older GitHub run'):
            deploy.activate(CANDIDATE, self.make_artifact({'scripts/ec2_api_config.py': b'VALUE = 3\n'}))

    def test_serve_installs_changes_to_mirror_or_locked_dependencies(self):
        self.role.write_text('serve\n')
        deploy.activate(CANDIDATE, self.make_artifact({'scripts/ec2_frame_sync.py': b'MIRROR_VERSION = 2\n'}))
        deploy.activate(NEWEST, self.make_artifact({'scripts/ec2_frame_sync.py': b'MIRROR_VERSION = 2\n',
                                                   'requirements.lock': b'package==1\n'}))

        self.assertEqual(deploy.current(), NEWEST)
        self.assertEqual(self.restarts(), [(CANDIDATE, SERVE_SERVICES), (NEWEST, SERVE_SERVICES)])

    def test_serve_recovers_unhealthy_service_even_with_unchanged_runtime(self):
        self.role.write_text('serve\n')

        def health_for_active_release(*_args, **_kwargs):
            response = self.health.return_value
            response.__enter__.return_value.status = 503 if deploy.current() == CURRENT else 200
            return response

        self.health.side_effect = health_for_active_release
        deploy.activate(CANDIDATE, self.make_artifact())

        self.assertEqual(deploy.current(), CANDIDATE)
        self.assertEqual(self.restarts(), [(CANDIDATE, SERVE_SERVICES)])

    def test_serve_reports_unready_data_without_restarting_healthy_processes(self):
        self.role.write_text('serve\n')

        def health_for_path(url, **_kwargs):
            response = self.health.return_value
            response.__enter__.return_value.status = 503 if url.endswith('/ready') else 200
            return response

        self.health.side_effect = health_for_path
        with self.assertRaisesRegex(RuntimeError, 'ready check failed'):
            deploy.activate(CANDIDATE, self.make_artifact())

        self.assertEqual(deploy.current(), CURRENT)
        self.assertEqual(self.restarts(), [])
        self.assertFalse((self.base / 'serve-checked-release').exists())

    def test_compute_change_waits_for_active_frame_and_applies_at_idle_boundary(self):
        self.role.write_text('compute\n')
        checksum = self.make_artifact({'scripts/ec2_cfd.py': b'VALUE = 2\n'})

        with (self.locks / '12').open('a') as active_frame:
            fcntl.flock(active_frame, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deploy.activate(CANDIDATE, checksum)
            deploy.activate_queued()
            self.assertEqual(deploy.current(), CURRENT)
            self.assertEqual(self.restarts(), [])
            self.assertEqual(json.loads(self.queue.read_text()), {'release': CANDIDATE, 'checksum': checksum})
            self.assertFalse((self.releases / CANDIDATE).exists())

        deploy.activate_queued()
        self.assertEqual(deploy.current(), CANDIDATE)
        self.assertEqual(self.restarts(), [(CANDIDATE, ARCHIVE_SERVICES)])
        self.assertEqual(self.checked_services(), set(ARCHIVE_SERVICES))
        self.assertFalse(self.queue.exists())
        self.health.assert_not_called()

    def test_serve_only_change_does_not_queue_or_restart_compute(self):
        self.role.write_text('compute\n')
        checksum = self.make_artifact({'scripts/ec2_region_api.py': b'API_VERSION = 2\n'})
        deploy.activate(CANDIDATE, checksum)

        self.assertEqual(deploy.current(), CURRENT)
        self.assertEqual(self.restarts(), [])
        self.assertFalse(self.queue.exists())
        self.assertFalse((self.releases / CANDIDATE).exists())

    def test_bake_deploy_keeps_leased_release_and_only_checks_its_timer(self):
        self.role.write_text('lighting\n')
        older = self.seed_release(OLDER)
        checksum = self.make_artifact({'scripts/ec2_run_lightmaps.py': b'BAKE_VERSION = 2\n'})
        with (older / '.lease').open('a') as active_bake:
            fcntl.flock(active_bake, fcntl.LOCK_SH | fcntl.LOCK_NB)
            deploy.activate(CANDIDATE, checksum)

            self.assertEqual(deploy.current(), CANDIDATE)
            self.assertTrue((older / 'scripts/ec2_run_lightmaps.py').is_file())
            self.assertEqual(self.restarts(), [])
            self.assertEqual(self.checked_services(), {LIGHTING_TIMER})
            self.health.assert_not_called()

        self.assertTrue(deploy.remove_release(older))
        self.assertFalse(older.exists())
