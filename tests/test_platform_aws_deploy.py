"""Fixed-document deployment contract; fake AWS and host only, no network."""

import contextlib
import importlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from tools import deploy_aws_release as runner

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'deploy' / 'platform'))
host = importlib.import_module('deploy_approved')
COMMIT = 'a' * 40
COMMAND = 'a1234567-1234-1234-1234-123456789abc'


class RunnerTests(unittest.TestCase):
    def api(self, statuses):
        api = mock.Mock()
        api.send_command.return_value = {'Command': {'CommandId': COMMAND}}
        api.get_command_invocation.side_effect = statuses
        return api

    def success(self, commit=COMMIT):
        return {
            'Status': 'Success',
            'DocumentName': runner.DOCUMENT,
            'DocumentVersion': '2',
            'StandardOutputContent': json.dumps(
                {'state': 'approved_application_release_healthy', 'commit': commit}
            ),
        }

    def test_exact_instance_document_version_and_commit_no_arbitrary_commands(self):
        api = self.api([{'Status': 'Pending'}, self.success()])
        with contextlib.redirect_stdout(io.StringIO()):
            result = runner.deploy(COMMIT, api=api, sleep=lambda _: None)
        params = api.send_command.call_args.kwargs
        self.assertEqual(params['InstanceIds'], [runner.INSTANCE])
        self.assertEqual(params['DocumentName'], 'Sixnine-DeployApprovedRelease')
        self.assertEqual(params['DocumentVersion'], '2')
        self.assertEqual(params['Parameters'], {'Commit': [COMMIT]})
        self.assertNotIn('ServiceRoleArn', params)
        self.assertEqual(result['state'], 'deployment_completed')

    def test_unsafe_commit_rejected_before_api(self):
        api = mock.Mock()
        for value in ('main', COMMIT + ';touch /tmp/x', '$HOME', '../' + COMMIT):
            with self.assertRaises(ValueError):
                runner.deploy(value, api=api)
        api.send_command.assert_not_called()

    def test_old_document_receipt_cannot_confirm_new_helper_deployment(self):
        receipt = {**self.success(), 'DocumentVersion': '1'}
        api = self.api([receipt])
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'document version'),
        ):
            runner.deploy(COMMIT, resume_command=COMMAND, api=api)
        api.send_command.assert_not_called()

    def test_resume_does_not_submit_again_or_accept_another_receipt(self):
        api = self.api([self.success('b' * 40)])
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'does not match'),
        ):
            runner.deploy(COMMIT, resume_command=COMMAND, api=api)
        api.send_command.assert_not_called()

    def test_failed_remote_output_is_never_printed_or_resubmitted(self):
        api = self.api(
            [{'Status': 'Failed', 'StandardErrorContent': 'synthetic-private-output'}]
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(RuntimeError):
            runner.deploy(COMMIT, api=api)
        self.assertNotIn('synthetic-private-output', out.getvalue())
        self.assertEqual(api.send_command.call_count, 1)

    def test_staging_queues_behind_a_busy_release_lock(self):
        busy = {
            'Status': 'Failed',
            'StandardErrorContent': 'environment_release_lock_busy_before_change; '
            'preserve and inspect the original candidate/command\n'
            'failed to run commands: exit status 1',
        }
        staged = {
            'Status': 'Success',
            'DocumentName': 'Inkseq-DeployStagingRelease',
            'DocumentVersion': '1',
            'StandardOutputContent': json.dumps(
                {
                    'state': 'staging_release_healthy',
                    'commit': COMMIT,
                    'candidate_sha256': 'c' * 64,
                }
            ),
        }
        api = self.api([busy, staged])
        waits = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = runner.deploy(
                COMMIT, target='staging', api=api, sleep=waits.append
            )
        self.assertEqual(result['state'], 'deployment_completed')
        self.assertEqual(api.send_command.call_count, 2)
        self.assertEqual(waits, [runner.LOCK_RETRY_SECONDS])
        self.assertIn('release_lock_busy_waiting', out.getvalue())
        # Production never resubmits on its own; the closed code is reported.
        api = self.api([busy])
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'environment_release_lock_busy'),
        ):
            runner.deploy(COMMIT, api=api, sleep=lambda _: None)
        self.assertEqual(api.send_command.call_count, 1)

    BUSY_BEFORE_CHANGE = {
        'Status': 'Failed',
        'StandardErrorContent': 'environment_release_lock_busy_before_change; '
        'preserve and inspect the original candidate/command\n',
    }

    def staged_receipt(self):
        return {
            'Status': 'Success',
            'DocumentName': 'Inkseq-DeployStagingRelease',
            'DocumentVersion': '1',
            'StandardOutputContent': json.dumps(
                {
                    'state': 'staging_release_healthy',
                    'commit': COMMIT,
                    'candidate_sha256': 'c' * 64,
                }
            ),
        }

    def test_resubmission_after_retention_gets_a_fresh_polling_window(self):
        now = [0.0]
        busy_until, host_runs = 780.0, 1800.0  # Retention 13 min, deploy 30 min.

        def invocation(**kwargs):
            if kwargs['CommandId'] == COMMAND:
                return (
                    self.BUSY_BEFORE_CHANGE
                    if now[0] >= busy_until
                    else {'Status': 'InProgress'}
                )
            started = invocation.second
            return (
                self.staged_receipt()
                if now[0] >= started + host_runs
                else {'Status': 'InProgress'}
            )

        second = 'b1234567-1234-1234-1234-123456789abc'

        def send_command(**kwargs):
            if api.send_command.call_count == 1:
                return {'Command': {'CommandId': COMMAND}}
            invocation.second = now[0]
            return {'Command': {'CommandId': second}}

        api = mock.Mock()
        api.send_command.side_effect = send_command
        api.get_command_invocation.side_effect = invocation

        def sleep(seconds):
            now[0] += seconds

        with contextlib.redirect_stdout(io.StringIO()):
            result = runner.deploy(
                COMMIT, target='staging', api=api, clock=lambda: now[0], sleep=sleep
            )
        self.assertEqual(result['command_id'], second)
        self.assertEqual(api.send_command.call_count, 2)
        # Longer than one 1900 s window from the first submission.
        self.assertGreater(now[0], 1900)

    def test_queueing_stops_at_the_cap_and_says_nothing_changed(self):
        now = [0.0]
        api = self.api(None)
        api.get_command_invocation.side_effect = lambda **_: self.BUSY_BEFORE_CHANGE

        def sleep(seconds):
            now[0] += seconds

        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(
                RuntimeError, 'refused before any host change; rerun the same commit'
            ),
        ):
            runner.deploy(
                COMMIT, target='staging', api=api, clock=lambda: now[0], sleep=sleep
            )
        # Every resubmission still had a full polling window inside the cap.
        self.assertLessEqual(now[0] + 1900, 1900 + runner.LOCK_QUEUE_SECONDS)
        self.assertEqual(
            api.send_command.call_count,
            1 + runner.LOCK_QUEUE_SECONDS // runner.LOCK_RETRY_SECONDS,
        )
        # Production never resubmits, and reports the same before-change refusal.
        api = self.api([self.BUSY_BEFORE_CHANGE])
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'refused before any host change'),
        ):
            runner.deploy(COMMIT, promote=True, api=api, sleep=lambda _: None)
        self.assertEqual(api.send_command.call_count, 1)

    def test_staging_job_timeout_covers_queueing_and_polling(self):
        workflow = (ROOT / '.github/workflows/ci.yml').read_text()
        job = workflow.split('\n  deploy-staging-aws:\n', 1)[1].split(
            '\n  journeys-staging:', 1
        )[0]
        minutes = int(job.split('timeout-minutes: ', 1)[1].split('\n', 1)[0])
        self.assertGreater(minutes * 60, runner.LOCK_QUEUE_SECONDS + 1900 + 120)

    def test_legacy_lock_busy_after_a_change_is_not_resubmitted(self):
        # Older helpers used this code after the containers had switched (#1302).
        legacy = {
            'Status': 'Failed',
            'StandardErrorContent': 'environment_release_lock_busy; preserve and inspect '
            'the original candidate/command\nfailed to run commands: exit status 1',
        }
        api = self.api([legacy])
        waits = []
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            self.assertRaisesRegex(
                RuntimeError, r'\(environment_release_lock_busy\); the host may already'
            ),
        ):
            runner.deploy(COMMIT, target='staging', api=api, sleep=waits.append)
        self.assertEqual(api.send_command.call_count, 1)
        self.assertEqual(waits, [])
        self.assertNotIn('release_lock_busy_waiting', out.getvalue())

    def test_failed_submission_names_only_the_error_code_or_class(self):
        from botocore.exceptions import ClientError, EndpointConnectionError

        for error, name in (
            (
                ClientError(
                    {
                        'Error': {
                            'Code': 'ThrottlingException',
                            'Message': 'PRIVATE_ACCOUNT_DETAIL',
                        },
                        'ResponseMetadata': {'RequestId': 'PRIVATE_REQUEST'},
                    },
                    'SendCommand',
                ),
                'ThrottlingException',
            ),
            (
                ClientError(
                    {'Error': {'Code': 'PRIVATE CODE; text', 'Message': 'PRIVATE'}},
                    'SendCommand',
                ),
                'ClientError',
            ),
            (
                EndpointConnectionError(endpoint_url='https://PRIVATE_ENDPOINT'),
                'EndpointConnectionError',
            ),
            (TimeoutError('PRIVATE_HOST'), 'TimeoutError'),
        ):
            with self.subTest(name=name):
                api = mock.Mock()
                api.send_command.side_effect = error
                with self.assertRaises(RuntimeError) as raised:
                    runner.deploy(COMMIT, target='staging', api=api)
                message = str(raised.exception)
                self.assertIn(f'Submission outcome unknown ({name})', message)
                self.assertNotIn('PRIVATE', message)
                self.assertIsNone(raised.exception.__cause__)

    def test_failure_names_only_the_host_closed_code(self):
        refusal = {
            'Status': 'Failed',
            'StandardErrorContent': 'staging_compact_release_disk_headroom; preserve and '
            'inspect the original candidate/command\n',
        }
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(
                RuntimeError, r'\(staging_compact_release_disk_headroom\)'
            ),
        ):
            runner.deploy(
                COMMIT, target='staging', api=self.api([refusal]), sleep=lambda _: None
            )
        private = {
            'Status': 'Failed',
            'StandardErrorContent': 'secret_path; something else',
        }
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, r'\(unknown\)'),
        ):
            runner.deploy(COMMIT, api=self.api([private]), sleep=lambda _: None)

    def test_lost_send_response_not_retried_automatically(self):
        api = mock.Mock()
        api.send_command.side_effect = TimeoutError('synthetic-freeform-error')
        with self.assertRaisesRegex(RuntimeError, 'outcome unknown') as error:
            runner.deploy(COMMIT, api=api)
        self.assertNotIn('synthetic-freeform-error', str(error.exception))
        self.assertEqual(api.send_command.call_count, 1)
        api.get_command_invocation.assert_not_called()

    def test_timeout_does_not_cancel_a_potentially_running_release(self):
        api = self.api([{'Status': 'InProgress'}])
        times = iter((0, 0, 2001))
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'not cancelled'),
        ):
            runner.deploy(
                COMMIT, api=api, clock=lambda: next(times), sleep=lambda _: None
            )
        api.cancel_command.assert_not_called()


class HostAndDocumentTests(unittest.TestCase):
    def test_active_unknown_scaler_or_running_controller_blocks_cd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'gpu-scaler'
            folder.mkdir()
            marker = folder / 'active.json'
            with (
                mock.patch.object(host.release, 'regular'),
                mock.patch.object(host.release, 'command', return_value=b'') as command,
            ):
                for value in ({'version': 1, 'active': True}, {'version': 1}, {}):
                    marker.write_text(json.dumps(value))
                    with self.assertRaisesRegex(
                        host.release.ReleaseError, 'explicit_safe_restore'
                    ):
                        host.require_no_gpu_acceptance(root)
                command.assert_not_called()
                marker.write_text(json.dumps({'version': 1, 'active': False}))
                command.side_effect = [b'', b'controller-id']
                with self.assertRaisesRegex(
                    host.release.ReleaseError, 'worker_still_running'
                ):
                    host.require_no_gpu_acceptance(root)
                self.assertIn(
                    'label=com.docker.compose.service=gpu-controller',
                    command.call_args.args[0],
                )

    def test_active_unknown_and_running_acceptance_block_routine_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / 'gpu-acceptance'
            folder.mkdir()
            marker = folder / 'active.json'
            with (
                mock.patch.object(host.release, 'regular'),
                mock.patch.object(host.release, 'command', return_value=b'') as command,
            ):
                for value in ({'version': 1, 'active': True}, {'version': 1}, {}):
                    marker.write_text(json.dumps(value))
                    with self.assertRaisesRegex(
                        host.release.ReleaseError, 'explicit_safe_restore'
                    ):
                        host.require_no_gpu_acceptance(root)
                command.assert_not_called()
                marker.write_text(json.dumps({'version': 1, 'active': False}))
                host.require_no_gpu_acceptance(root)
                command.return_value = b'container-id'
                with self.assertRaisesRegex(
                    host.release.ReleaseError, 'worker_still_running'
                ):
                    host.require_no_gpu_acceptance(root)

    def test_active_acceptance_stops_before_fetch_or_apply_under_host_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'release-state.json').write_text(json.dumps({'current': 'b' * 40}))
            (root / 'gpu-acceptance').mkdir()
            (root / 'gpu-acceptance' / 'active.json').write_text(
                json.dumps({'version': 1, 'active': True})
            )
            fake_fcntl = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=mock.Mock())
            with (
                mock.patch.dict(sys.modules, {'fcntl': fake_fcntl}),
                mock.patch.object(host.release, 'check_host'),
                mock.patch.object(host.release, 'regular'),
                mock.patch.object(host.fetch_release_s3, 'fetch') as fetch,
                mock.patch.object(host.release, 'protected_directory'),
                mock.patch.object(host.release, 'command', return_value=b''),
                mock.patch.object(host.release, 'apply_locked') as apply,
            ):
                with self.assertRaisesRegex(
                    host.release.ReleaseError, 'explicit_safe_restore'
                ):
                    host.deploy(COMMIT, root=root)
                fetch.assert_not_called()
                apply.assert_not_called()

    def test_document_has_one_env_commit_and_fixed_root_entry(self):
        for name, helper in (
            ("ssm-deploy-document.json", "deploy_approved.py"),
            ("ssm-frontend-document.json", "deploy_frontend.py"),
        ):
            with self.subTest(document=name):
                doc = json.loads((ROOT / 'deploy/platform/ec2' / name).read_text())
                self.assertEqual(set(doc['parameters']), {'Commit'})
                self.assertEqual(
                    doc['parameters']['Commit']['allowedPattern'], '^[0-9a-f]{40}$'
                )
                self.assertEqual(
                    doc['parameters']['Commit']['interpolationType'], 'ENV_VAR'
                )
                self.assertEqual(len(doc['mainSteps']), 1)
                commands = doc['mainSteps'][0]['inputs']['runCommand']
                self.assertNotIn('{{', '\n'.join(commands))
                self.assertEqual(
                    commands[-1],
                    'exec /usr/bin/python3 /opt/sixnine-release-origin-v1/'
                    + helper
                    + ' "$SSM_Commit"',
                )

    def test_host_rejects_first_publication_and_preserves_existing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_file = root / 'release-state.json'
            state_file.write_text(json.dumps({'current': None, 'pending': COMMIT}))
            fake_fcntl = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=mock.Mock())
            with (
                mock.patch.dict(sys.modules, {'fcntl': fake_fcntl}),
                mock.patch.object(host.release, 'check_host'),
                mock.patch.object(host.release, 'regular'),
                mock.patch.object(host.fetch_release_s3, 'fetch') as fetch,
                mock.patch.object(host.release, 'apply_locked') as apply,
            ):
                with self.assertRaisesRegex(host.release.ReleaseError, 'first_release'):
                    host.deploy(COMMIT, root=root)
                fetch.assert_not_called()
                apply.assert_not_called()
            self.assertIsNone(json.loads(state_file.read_text())['current'])

    def test_host_fetch_failure_never_applies_or_self_approves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'release-state.json').write_text(json.dumps({'current': 'b' * 40}))
            fake_fcntl = types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=mock.Mock())
            with (
                mock.patch.dict(sys.modules, {'fcntl': fake_fcntl}),
                mock.patch.object(host.release, 'check_host'),
                mock.patch.object(host.release, 'regular'),
                mock.patch.object(
                    host.fetch_release_s3,
                    'fetch',
                    side_effect=host.release.ReleaseError(
                        'independent_release_approval_missing'
                    ),
                ),
                mock.patch.object(host.release, 'command', return_value=b''),
                mock.patch.object(host.release, 'apply_locked') as apply,
            ):
                with self.assertRaises(host.release.ReleaseError):
                    host.deploy(COMMIT, root=root)
                apply.assert_not_called()
            self.assertFalse((root / 'approved-releases').exists())


if __name__ == '__main__':
    unittest.main()
