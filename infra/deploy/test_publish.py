import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


PUBLISH = Path(__file__).resolve().with_name('publish.sh')
COMPUTE = 'i-00000000000000001'
SERVE = 'i-00000000000000002'
BAKE = 'i-00000000000000003'
COLLECTOR = 'i-00000000000000004'


class PublishRoutingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.api_log = self.root / 'api.jsonl'
        self.artifact = self.root / 'bundle.tar.gz'
        self.artifact.write_bytes(b'synthetic release')
        stub = self.bin / 'stub'
        stub.write_text(f'#!{sys.executable}\n' + dedent('''\
            import json
            import os
            from pathlib import Path
            import sys

            command = Path(sys.argv[0]).name
            arguments = sys.argv[1:]
            if command == 'git':
                print(os.environ['GITHUB_SHA'] + '\\trefs/heads/main')
            elif command == 'curl':
                print(json.dumps({'value': 'test-oidc-token'}))
            else:
                with Path(os.environ['TEST_CALL_LOG']).open('a') as log:
                    log.write(json.dumps(arguments) + '\\n')
                operation = arguments[:2]
                if operation == ['sts', 'assume-role-with-web-identity']:
                    print(json.dumps({'Credentials': {'AccessKeyId': 'test-id',
                          'SecretAccessKey': 'test-secret', 'SessionToken': 'test-session'}}))
                elif operation == ['ssm', 'send-command']:
                    print('test-command')
                elif operation == ['ssm', 'get-command-invocation']:
                    instance = arguments[arguments.index('--instance-id') + 1]
                    failed = instance == os.environ.get('TEST_FAIL_INSTANCE')
                    print(json.dumps({'Status': 'Failed' if failed else 'Success',
                          'StandardOutputContent': '', 'StandardErrorContent': 'intentional failure'}))
                elif operation != ['s3api', 'put-object']:
                    raise SystemExit('Unexpected AWS command')
            '''))
        stub.chmod(0o755)
        for name in ('git', 'curl', 'aws'):
            (self.bin / name).symlink_to(stub)

    def publish(self, failed_instance=''):
        env = {
            'PATH': f'{self.bin}{os.pathsep}{os.defpath}',
            'HOME': str(self.root),
            'TMPDIR': str(self.root),
            'GITHUB_SERVER_URL': 'https://github.invalid',
            'GITHUB_REPOSITORY': 'example/backend',
            'GITHUB_SHA': 'a' * 40,
            'GITHUB_RUN_ID': '1',
            'GITHUB_RUN_NUMBER': '2',
            'GITHUB_RUN_ATTEMPT': '1',
            'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'test-request-token',
            'ACTIONS_ID_TOKEN_REQUEST_URL': 'https://oidc.invalid/?fixture=1',
            'DEPLOY_ROLE_ARN': 'test-role',
            'DEPLOY_BUCKET': 'test-bucket',
            'DEPLOY_INSTANCE_ID': COMPUTE,
            'DEPLOY_SERVE_INSTANCE_ID': SERVE,
            'DEPLOY_BAKE_INSTANCE_ID': BAKE,
            'DEPLOY_COLLECTOR_INSTANCE_ID': COLLECTOR,
            'DEPLOY_SSM_DOCUMENT': 'test-backend-deploy',
            'TEST_CALL_LOG': str(self.api_log),
            'TEST_FAIL_INSTANCE': failed_instance,
        }
        completed = subprocess.run(['bash', str(PUBLISH), str(self.artifact)], env=env,
                                   capture_output=True, text=True, timeout=10, check=False)
        calls = [json.loads(line) for line in self.api_log.read_text().splitlines()]
        return completed, calls

    def test_ssm_targets_only_compute_and_serve_and_announces_bake_after_both_succeed(self):
        completed, calls = self.publish()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        targets = [call for call in calls if call[:2] == ['ssm', 'send-command']]
        self.assertEqual(len(targets), 1)
        command = targets[0]
        self.assertEqual(command[command.index('--instance-ids') + 1:command.index('--parameters')], [COMPUTE, SERVE])
        checked = [call[call.index('--instance-id') + 1] for call in calls
                   if call[:2] == ['ssm', 'get-command-invocation']]
        self.assertEqual(checked, [COMPUTE, SERVE])
        self.assertEqual(calls[-1][:2], ['s3api', 'put-object'])
        self.assertIn('deployment/bake-current.json', calls[-1])

    def test_failed_serve_deploy_does_not_announce_bake_revision(self):
        completed, calls = self.publish(failed_instance=SERVE)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn('intentional failure', completed.stderr)
        self.assertFalse(any('deployment/bake-current.json' in call for call in calls))
