"""Isolated root-attestation protocol tests; no Docker, AWS, or production calls."""

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from test_business_backup_schedule import load

h = load('business_backup')
spec = importlib.util.spec_from_file_location(
    'business_backup_ack', Path(h.__file__).with_name('business_backup_ack.py')
)
ack = importlib.util.module_from_spec(spec)
with mock.patch.dict(
    sys.modules,
    {
        'business_backup': h,
        **({'fcntl': mock.Mock()} if sys.platform == 'win32' else {}),
    },
):
    spec.loader.exec_module(ack)


@unittest.skipIf(
    sys.platform == 'win32', 'Unix ownership/open flags; exercised by Linux CI'
)
class GenericCaptureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.prior = self.root / '2030-01-02'
        self.prior.mkdir(mode=0o700)
        self.cfg = {
            'environment': 'production',
            'instance_id': h.HOSTS['production'],
            'target': {'bucket': 'sixnine-business-backup-829135631045-ap-southeast-1'},
        }
        self.expected = {
            'release': 'a' * 40,
            'image': 'sha256:' + 'b' * 64,
            **{
                k: 'c' * 64
                for k in (
                    'config_sha256',
                    'release_state_sha256',
                    'helper_sha256',
                    'operator_sha256',
                )
            },
        }
        self.intent = {
            'version': 3,
            'day': self.prior.name,
            'commit': 'd' * 40,
            'image': 'sha256:' + 'e' * 64,
            'operation_id': '8e51de50-8b9d-4338-beda-c02b94d06aca',
            'automatic_retry': False,
        }
        self.write('intent.json', self.intent)
        phase = {
            'version': 1,
            'phase': 'snapshot',
            'observed_at': '2030-01-02T16:30:00Z',
            'automatic_retry': False,
        }
        self.write('phase-snapshot-started.json', phase)
        self.write(
            'phase-snapshot-unknown.json',
            {
                **phase,
                'observed_at': '2030-01-02T16:32:00Z',
                'code': 'backup_docker_failed_or_unknown',
            },
        )
        self.listing = {
            'bucket': self.cfg['target']['bucket'],
            'prefix': 'business-backups/' + self.intent['operation_id'] + '/',
            'versions': 0,
            'delete_markers': 0,
            'listing_complete': True,
            'listing_started_at': '2030-01-02T17:00:00Z',
            'checked_at': '2030-01-02T17:00:10Z',
        }
        self.now = h.datetime.fromisoformat('2030-01-02T17:01:00+00:00')
        for patch in (
            mock.patch.object(h, 'protected', side_effect=self.safe_path),
            mock.patch.object(h, 'datetime', wraps=h.datetime),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        h.datetime.now.return_value = self.now

    def safe_path(self, path, directory=False):
        path = Path(path)
        if (
            path.is_symlink()
            or not (path.is_dir() if directory else path.is_file())
            or path.stat().st_mode & 0o022
        ):
            raise ValueError('backup_path_unprotected')
        return path  # Temp-root ownership only is abstracted; mode/link checks remain.

    def write(self, name, value):
        path = self.prior / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def bytes(self):
        return {p.name: p.read_bytes() for p in self.prior.iterdir() if p.is_file()}

    def value(self):
        _, evidence, _ = h.capture_evidence(self.prior)
        return {
            'version': 2,
            'state': 'failed_capture_reconciled_not_completed',
            'day': self.prior.name,
            'operation_id': self.intent['operation_id'],
            'evidence': evidence,
            **self.listing,
            **self.expected,
            'acknowledged_at': '2030-01-02T17:01:00Z',
            'zero_work': True,
            'no_writer_or_transport': True,
            'partials_preserved': True,
            'automatic_retry': False,
        }

    def install(self, value=None):
        self.write(h.FAILED_CAPTURE_ACK, self.value() if value is None else value)

    def check(self, day='2030-01-03', cfg=None):
        return h.check_history(self.root, day, self.cfg if cfg is None else cfg)

    def test_future_unregistered_day_is_read_only_and_never_completed(self):
        self.install()
        before = self.bytes()
        self.assertFalse(self.check())
        self.assertFalse(self.check('2030-01-04'))
        self.assertEqual(before, self.bytes())
        self.assertFalse((self.prior / 'completed.json').exists())
        self.assertFalse((self.root / '2030-01-03').exists())
        for day in ('2030-01-02', '2030-01-01', '2030-02-31', '2030-1-3'):
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.check(day)

    def test_no_ack_cannot_implicitly_approve_failure(self):
        before = self.bytes()
        with self.assertRaisesRegex(ValueError, 'prior_outcome'):
            self.check()
        self.assertEqual(before, self.bytes())

    def test_remote_identity_time_and_boolean_attestations_fail_closed(self):
        good = self.value()
        for field, bad in [
            ('versions', 1),
            ('versions', False),
            ('delete_markers', 1),
            ('listing_complete', False),
            ('prefix', 'business-backups/other/'),
            ('operation_id', 'other'),
            ('bucket', 'other'),
            ('day', '2030-01-01'),
            ('evidence', {}),
            ('zero_work', False),
            ('no_writer_or_transport', False),
            ('partials_preserved', False),
            ('automatic_retry', True),
            ('image', 'latest'),
            ('release', 'main'),
            ('helper_sha256', 'bad'),
            ('listing_started_at', '2030-01-02T16:31:00Z'),
            ('checked_at', '2030-01-02T17:02:00Z'),
            ('acknowledged_at', '2030-01-02T17:06:00Z'),
            ('checked_at', '2030-01-02'),
            ('state', 'completed'),
        ]:
            with self.subTest(field=field), self.assertRaises((ValueError, TypeError)):
                self.install({**good, field: bad})
                self.check()
        self.install({**good, 'skip_history': True})
        with self.assertRaises(ValueError):
            self.check()

    def test_original_inventory_and_permissions_are_revalidated(self):
        self.install()
        before = self.bytes()
        for name in (
            'target.json',
            'receipt.json',
            'completed.json',
            'output',
            'phase-handoff-started.json',
            'phase-transfer-started.json',
            'recovery-intent.json',
            'phase-snapshot-returned.json',
        ):
            with self.subTest(name=name):
                self.write(name, {})
                with self.assertRaises(ValueError):
                    self.check()
                (self.prior / name).unlink()
        for name in (
            'intent.json',
            'phase-snapshot-started.json',
            'phase-snapshot-unknown.json',
        ):
            path = self.prior / name
            path.write_bytes(before[name] + b' ')
            with self.assertRaises(ValueError):
                self.check()
            path.unlink()
            with self.assertRaises(ValueError):
                self.check()
            path.write_bytes(before[name])
            path.chmod(0o600)
        path = self.prior / h.FAILED_CAPTURE_ACK
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'not_private'):
            self.check()
        path.chmod(0o600)
        original = self.prior / 'intent.json'
        original.unlink()
        original.symlink_to(path)
        with self.assertRaisesRegex(ValueError, 'unprotected'):
            self.check()

    def test_ack_cannot_move_to_different_host_or_day(self):
        self.install()
        for cfg in (
            {},
            {**self.cfg, 'environment': 'staging'},
            {**self.cfg, 'instance_id': h.HOSTS['staging']},
            {**self.cfg, 'target': {'bucket': 'other'}},
        ):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                self.check(cfg=cfg)
        self.prior.rename(self.root / '2030-01-01')
        with self.assertRaises(ValueError):
            self.check()

    def staging(self):
        """Switch the fixture to staging's own host and reviewed bucket (#1098)."""
        bucket = h.CAPTURE_ACK_BUCKETS['staging']
        self.cfg = {
            'environment': 'staging',
            'instance_id': h.HOSTS['staging'],
            'target': {'bucket': bucket},
        }
        self.listing = {**self.listing, 'bucket': bucket}
        return bucket

    def full_config(self, environment, bucket):
        return {
            'version': 1,
            'environment': environment,
            'instance_id': h.HOSTS[environment],
            'target': {
                'account_id': '829135631045',
                'region': 'ap-southeast-1',
                'bucket': bucket,
                'kms_key_arn': 'arn:aws:kms:ap-southeast-1:829135631045:key/'
                + '0' * 36,
                'role_arn': 'arn:aws:iam::829135631045:role/backup',
            },
        }

    def qualify(self, cfg):
        """The real qualification; only host reads, release files and Docker are faked."""
        app = json.dumps({'image': self.expected['image'], 'running': True})
        with (
            mock.patch.object(ack, 'pins'),
            mock.patch.object(h, 'read', return_value=cfg),
            mock.patch.object(ack, 'Path') as path,
            mock.patch.object(h, 'HELPERS', self.root),
            mock.patch.object(sys, 'path', list(sys.path)),
            mock.patch.dict(sys.modules, {'release': mock.Mock()}),
            mock.patch.object(h, 'approved_image'),
            mock.patch.object(h, 'docker', return_value=app),
            mock.patch.object(ack, 'quiet') as quiet,
        ):
            path.return_value.read_text.return_value = cfg['instance_id'] + '\n'
            result = ack.qualify(self.prior, self.expected)
            quiet.assert_called_once_with(self.intent['operation_id'])
            return result

    def test_qualify_binds_each_environment_to_its_own_host_and_bucket(self):
        buckets = h.CAPTURE_ACK_BUCKETS
        self.assertEqual(set(buckets), {'production', 'staging'})
        self.assertNotEqual(buckets['staging'], buckets['production'])
        for environment in ('production', 'staging'):
            cfg = self.full_config(environment, buckets[environment])
            with self.subTest(environment=environment):
                self.assertEqual(
                    self.qualify(cfg), (cfg, h.capture_evidence(self.prior))
                )
        for environment, bucket in (
            ('staging', buckets['production']),
            ('production', buckets['staging']),
            # Valid for the config reader, but not a reviewed bucket.
            ('staging', 'inkseq-business-backup-staging-test'),
            ('production', 'sixnine-business-backup-test'),
        ):
            with (
                self.subTest(environment=environment, bucket=bucket),
                self.assertRaisesRegex(ValueError, 'backup_ack_target_refused'),
            ):
                self.qualify(self.full_config(environment, bucket))
        # An unknown environment: the config reader refuses it, and so does the table.
        cfg = {
            **self.full_config('staging', buckets['staging']),
            'environment': 'preview',
        }
        with self.assertRaisesRegex(ValueError, 'backup_host_mismatch'):
            self.qualify(cfg)
        with (
            mock.patch.dict(h.HOSTS, {'preview': cfg['instance_id']}),
            self.assertRaisesRegex(ValueError, 'backup_ack_target_refused'),
        ):
            self.qualify(cfg)

    def test_staging_acknowledgement_unblocks_later_days_on_staging_only(self):
        staging = self.staging()
        production = h.CAPTURE_ACK_BUCKETS['production']
        with self.assertRaisesRegex(ValueError, 'prior_outcome'):
            self.check()
        original = h.capture_evidence(self.prior)
        before = self.bytes()
        with (
            mock.patch.object(ack, 'qualify', return_value=(self.cfg, original)),
            mock.patch.object(ack, 'negative_listing', return_value=self.listing),
        ):
            result = ack.adopt(self.prior, self.expected, execute=True)
            with self.assertRaises(ValueError):
                ack.adopt(self.prior, self.expected, execute=True)
        self.assertEqual(result['state'], 'failed_capture_reconciled_not_completed')
        self.assertFalse(result['completed'])
        written = self.bytes()
        self.assertEqual(
            json.loads(written.pop(h.FAILED_CAPTURE_ACK))['bucket'], staging
        )
        self.assertEqual(written, before)
        # The timer's reader lets the next days run; the failed day stays failed.
        self.assertFalse(self.check())
        self.assertFalse(self.check('2030-01-04'))
        self.assertFalse((self.prior / 'completed.json').exists())
        for day in ('2030-01-02', '2030-01-01'):
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.check(day)
        for cfg in (
            {**self.cfg, 'environment': 'production'},
            {**self.cfg, 'instance_id': h.HOSTS['production']},
            {**self.cfg, 'target': {'bucket': production}},
            {**self.cfg, 'target': {'bucket': 'inkseq-business-backup-staging-test'}},
            {**self.cfg, 'environment': 'preview'},
            {**self.cfg, 'environment': ['staging']},
            {**self.cfg, 'target': None},
            # Production's own valid config never accepts staging's attestation.
            {
                'environment': 'production',
                'instance_id': h.HOSTS['production'],
                'target': {'bucket': production},
            },
            {
                'environment': 'production',
                'instance_id': h.HOSTS['production'],
                'target': {'bucket': staging},
            },
        ):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                self.check(cfg=cfg)

    def test_crossed_environment_or_unreviewed_bucket_never_writes(self):
        buckets = h.CAPTURE_ACK_BUCKETS
        original = h.capture_evidence(self.prior)
        for environment, bucket in (
            ('staging', buckets['production']),
            ('production', buckets['staging']),
            ('staging', 'inkseq-business-backup-staging-test'),
            ('preview', buckets['staging']),
        ):
            cfg = {
                'environment': environment,
                'instance_id': h.HOSTS.get(environment, h.HOSTS['staging']),
                'target': {'bucket': bucket},
            }
            with (
                self.subTest(environment=environment, bucket=bucket),
                mock.patch.object(ack, 'qualify', return_value=(cfg, original)),
                mock.patch.object(
                    ack,
                    'negative_listing',
                    return_value={**self.listing, 'bucket': bucket},
                ),
            ):
                with self.assertRaisesRegex(ValueError, 'backup_ack_target_refused'):
                    ack.adopt(self.prior, self.expected, execute=True)
                self.assertFalse((self.prior / h.FAILED_CAPTURE_ACK).exists())
        # A production attestation is valid on production and never under staging's config.
        self.install()
        self.assertFalse(self.check())
        self.staging()
        with self.assertRaisesRegex(ValueError, 'ack_invalid'):
            self.check()

    def test_capture_phase_semantics_even_when_attested_hashes_match(self):
        bad = json.loads((self.prior / 'phase-snapshot-unknown.json').read_text())
        for update in (
            {'phase': 'transfer'},
            {'automatic_retry': True},
            {'code': 'success'},
            {'observed_at': '2030-01-02T16:29:00Z'},
        ):
            self.write('phase-snapshot-unknown.json', {**bad, **update})
            with self.assertRaises(ValueError):
                h.capture_evidence(self.prior)

    def test_plan_and_apply_repeat_guards_preserve_originals_and_refuse_replay(self):
        original = h.capture_evidence(self.prior)
        before = self.bytes()
        with (
            mock.patch.object(
                ack, 'qualify', return_value=(self.cfg, original)
            ) as qualify,
            mock.patch.object(
                ack, 'negative_listing', return_value=self.listing
            ) as listing,
        ):
            self.assertEqual(
                ack.adopt(self.prior, self.expected)['state'], 'qualified_only'
            )
            listing.assert_not_called()
            self.assertEqual(before, self.bytes())
            result = ack.adopt(self.prior, self.expected, execute=True)
            self.assertEqual(result['state'], 'failed_capture_reconciled_not_completed')
            self.assertFalse(result['completed'])
            self.assertEqual(qualify.call_count, 3)
            self.assertEqual(
                {k: v for k, v in self.bytes().items() if k != h.FAILED_CAPTURE_ACK},
                before,
            )
            with self.assertRaises(ValueError):
                ack.adopt(self.prior, self.expected, execute=True)
        self.assertFalse(self.check())

    def test_stale_listing_changed_cas_or_guard_failure_never_writes(self):
        original = h.capture_evidence(self.prior)
        for changed in (
            RuntimeError('active writer'),
            (self.cfg, (self.intent, {}, original[2])),
        ):
            with (
                mock.patch.object(
                    ack, 'qualify', side_effect=[(self.cfg, original), changed]
                ),
                mock.patch.object(ack, 'negative_listing', return_value=self.listing),
            ):
                with self.assertRaises((ValueError, RuntimeError)):
                    ack.adopt(self.prior, self.expected, execute=True)
                self.assertFalse((self.prior / h.FAILED_CAPTURE_ACK).exists())
        with (
            mock.patch.object(ack, 'qualify', return_value=(self.cfg, original)),
            mock.patch.object(
                ack,
                'negative_listing',
                return_value={
                    **self.listing,
                    'listing_started_at': '2030-01-02T16:50:00Z',
                },
            ),
        ):
            with self.assertRaisesRegex(ValueError, 'stale'):
                ack.adopt(self.prior, self.expected, execute=True)
            self.assertFalse((self.prior / h.FAILED_CAPTURE_ACK).exists())

    def test_live_guard_rejects_work_writer_transport_and_service(self):
        nonce = self.intent['operation_id']
        for work, process, names, service in [
            (1, '', '', 'failed'),
            (0, 'studio_platform.backup_cli', '', 'failed'),
            (0, '', 'inkseq-backup-transfer-' + nonce, 'failed'),
            (0, '', '', 'deactivating'),
        ]:
            with (
                mock.patch.object(
                    h,
                    'docker',
                    side_effect=[
                        json.dumps({'nonterminal_jobs': work}),
                        process,
                        names,
                    ],
                ),
                mock.patch.object(
                    ack.subprocess,
                    'run',
                    return_value=mock.Mock(returncode=0, stdout=service),
                ),
            ):
                with self.assertRaises(ValueError):
                    ack.quiet(nonce)

    def test_pin_schema_and_changed_files_refuse_before_live_validation(self):
        with self.assertRaisesRegex(ValueError, 'pin_fields'):
            ack.pins({**self.expected, 'zero_work': True})
        with mock.patch.object(ack, 'digest', return_value='f' * 64):
            with self.assertRaisesRegex(ValueError, 'pin_changed'):
                ack.pins(self.expected)

    def test_operator_requires_root_and_nonblocking_release_lock(self):
        with mock.patch.object(os, 'geteuid', return_value=10001):
            with self.assertRaisesRegex(ValueError, 'root_required'):
                ack.run(self.prior.name, self.expected)
        lock = self.root / 'release.lock'
        lock.write_text('')
        lock.chmod(0o600)
        fd = os.open(lock, os.O_RDWR)
        try:
            ack.fcntl.flock(fd, ack.fcntl.LOCK_EX | ack.fcntl.LOCK_NB)
            with (
                mock.patch.object(os, 'geteuid', return_value=0),
                mock.patch.object(h, 'ROOT', self.root),
                mock.patch.object(h, 'STATE', self.root),
                mock.patch.object(ack, 'adopt') as adopt,
            ):
                with self.assertRaises(BlockingIOError):
                    ack.run(self.prior.name, self.expected, execute=True)
                adopt.assert_not_called()
        finally:
            os.close(fd)

    def test_listing_error_and_exclusive_write_failure_preserve_original_tree(self):
        before = self.bytes()
        original = h.capture_evidence(self.prior)
        with (
            mock.patch.object(ack, 'qualify', return_value=(self.cfg, original)),
            mock.patch.object(
                ack,
                'negative_listing',
                side_effect=TimeoutError('unknown read outcome'),
            ),
        ):
            with self.assertRaises(TimeoutError):
                ack.adopt(self.prior, self.expected, execute=True)
        self.assertEqual(before, self.bytes())
        with (
            mock.patch.object(ack, 'qualify', return_value=(self.cfg, original)),
            mock.patch.object(ack, 'negative_listing', return_value=self.listing),
            mock.patch.object(
                h, 'record', side_effect=FileExistsError('already exists')
            ),
        ):
            with self.assertRaises(FileExistsError):
                ack.adopt(self.prior, self.expected, execute=True)
        self.assertEqual(before, self.bytes())

    def test_listing_consumes_every_page_and_refuses_versions_errors_or_incomplete(
        self,
    ):
        for pages, valid in [
            ([{'IsTruncated': True}, {'IsTruncated': False}], True),
            ([{'IsTruncated': False, 'Versions': [{}]}], False),
            (
                [{'IsTruncated': True}, {'IsTruncated': False, 'DeleteMarkers': [{}]}],
                False,
            ),
            ([{'IsTruncated': True}], False),
            ([], False),
            ([{}], False),
        ]:
            client = mock.Mock()
            client.get_paginator.return_value.paginate.return_value = iter(pages)
            target = {
                'account_id': '829135631045',
                'region': 'ap-southeast-1',
                'bucket': self.cfg['target']['bucket'],
                'prefix': 'business-backups/' + self.intent['operation_id'],
                'kms_key_arn': 'unused',
                'role_arn': 'unused',
            }
            # Execute exactly the listing program with only its imports stubbed.
            modules = {
                'studio_platform.backup_remote': mock.Mock(
                    BackupTarget=lambda **v: type('Target', (), v)()
                ),
                'studio_platform.backup_remote_cli': mock.Mock(
                    aws_client=mock.Mock(return_value=client)
                ),
            }
            with (
                mock.patch.dict(sys.modules, modules),
                mock.patch.object(sys, 'argv', ['read', json.dumps(target)]),
                mock.patch('builtins.print') as output,
            ):
                if valid:
                    exec(compile(ack.LIST, '<listing>', 'exec'), {})
                    self.assertTrue(
                        json.loads(output.call_args.args[0])['listing_complete']
                    )
                else:
                    with self.assertRaises(ValueError):
                        exec(compile(ack.LIST, '<listing>', 'exec'), {})
            client.get_paginator.assert_called_once_with('list_object_versions')
            client.put_object.assert_not_called()
            client.delete_object.assert_not_called()


@unittest.skipIf(
    sys.platform == 'win32', 'Unix ownership/open flags; exercised by Linux CI'
)
class FailedTransferTests(unittest.TestCase):
    """#1335: an upload that stopped partway, with no completion object.

    The transport files mirror what copy_backup really writes: its own
    operation id, the exact target, and an uncertainty record.
    """

    NONCE = '8e51de50-8b9d-4338-beda-c02b94d06aca'
    TRANSPORT = 'ffc0f680-6f19-4f9a-a432-f8102c147d1b'

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.prior = self.root / '2030-01-02'
        self.prior.mkdir(mode=0o700)
        self.cfg = {
            'environment': 'production',
            'instance_id': h.HOSTS['production'],
            'target': {
                'account_id': '829135631045',
                'region': 'ap-southeast-1',
                'bucket': 'sixnine-business-backup-829135631045-ap-southeast-1',
                'kms_key_arn': 'arn:aws:kms:ap-southeast-1:829135631045:key/x',
                'role_arn': 'arn:aws:iam::829135631045:role/backup',
            },
        }
        self.expected = {
            'release': 'a' * 40,
            'image': 'sha256:' + 'b' * 64,
            **{
                k: 'c' * 64
                for k in (
                    'config_sha256',
                    'release_state_sha256',
                    'helper_sha256',
                    'operator_sha256',
                )
            },
        }
        self.intent = {
            'version': 3,
            'day': self.prior.name,
            'commit': 'd' * 40,
            'image': 'sha256:' + 'e' * 64,
            'operation_id': self.NONCE,
            'automatic_retry': False,
        }
        self.target = {**self.cfg['target'], 'prefix': 'business-backups/' + self.NONCE}
        self.write('intent.json', self.intent)
        self.write('target.json', self.target)
        minute = 30
        for step in ('snapshot', 'handoff', 'transfer'):
            for outcome in ('started', 'unknown' if step == 'transfer' else 'returned'):
                value = {
                    'version': 1,
                    'phase': step,
                    'observed_at': '2030-01-02T16:%02d:00Z' % minute,
                    'automatic_retry': False,
                }
                if outcome == 'unknown':
                    value['code'] = 'backup_docker_failed_or_unknown'
                self.write('phase-%s-%s.json' % (step, outcome), value)
                minute += 1
        (self.prior / 'snapshot').mkdir(mode=0o500)
        self.addCleanup((self.prior / 'snapshot').chmod, 0o700)
        transfer = self.prior / 'output' / 'transfer'
        transfer.mkdir(parents=True, mode=0o700)
        self.transport_intent = {
            'format': 'sixnine-private-backup-copy-v3',
            'operation_id': self.TRANSPORT,
            'phase': 'before_remote_write',
            'target': self.target,
            # Real transport intents list every file (~470 KB on production).
            'files': [
                {'name': 'media/%064d.bin' % i, 'size_bytes': 1, 'sha256': 'a' * 64}
                for i in range(1000)
            ],
            'objects': 404,
            'bytes': 1,
        }
        self.write('output/transfer/intent.json', self.transport_intent)
        self.write(
            'output/transfer/uncertain.json',
            {
                'phase': 'reconcile_exact_prefix_no_replay',
                'code': 'backup_readback_unconfirmed',
            },
        )
        self.listing = {
            'bucket': self.cfg['target']['bucket'],
            'prefix': 'business-backups/' + self.NONCE + '/',
            'versions': 404,
            'delete_markers': 0,
            'completion_present': False,
            'listing_complete': True,
            'listing_started_at': '2030-01-02T17:00:00Z',
            'checked_at': '2030-01-02T17:00:10Z',
        }
        self.now = h.datetime.fromisoformat('2030-01-02T17:01:00+00:00')
        for patch in (
            mock.patch.object(h, 'protected', side_effect=self.safe_path),
            mock.patch.object(h, 'datetime', wraps=h.datetime),
            # The fixture owner stands in for the transport user (10001).
            mock.patch.object(h, 'TRANSPORT_UIDS', frozenset({0, os.getuid()})),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        h.datetime.now.return_value = self.now

    def safe_path(self, path, directory=False):
        path = Path(path)
        if (
            path.is_symlink()
            or not (path.is_dir() if directory else path.is_file())
            or path.stat().st_mode & 0o022
        ):
            raise ValueError('backup_path_unprotected')
        return path

    def write(self, name, value):
        path = self.prior / name
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def files(self):
        return {
            p.relative_to(self.prior).as_posix(): p.read_bytes()
            for p in self.prior.rglob('*')
            if p.is_file()
        }

    def value(self, **changes):
        _, evidence, _ = h.transfer_evidence(self.prior, self.cfg)
        return {
            'version': 3,
            'state': 'failed_transfer_reconciled_not_completed',
            'day': self.prior.name,
            'operation_id': self.NONCE,
            'evidence': evidence,
            **self.listing,
            **self.expected,
            'acknowledged_at': '2030-01-02T17:01:00Z',
            'stopped_transports': [],
            'no_writer_or_transport': True,
            'partials_preserved': True,
            'automatic_retry': False,
            **changes,
        }

    def install(self, value=None):
        self.write(h.FAILED_TRANSFER_ACK, self.value() if value is None else value)

    def check(self, day='2030-01-03', cfg=None):
        return h.check_history(self.root, day, self.cfg if cfg is None else cfg)

    def test_unacknowledged_failed_upload_still_blocks(self):
        with self.assertRaisesRegex(ValueError, 'prior_outcome'):
            self.check()

    def test_acknowledged_failed_upload_lets_later_days_run_without_completing_it(self):
        self.install()
        before = self.files()
        self.assertFalse(self.check())
        self.assertFalse((self.prior / 'completed.json').exists())
        self.assertEqual(before, self.files())
        for day in ('2030-01-02', '2030-01-01'):
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.check(day)

    def test_attestation_fields_fail_closed(self):
        good = self.value()
        for field, bad in [
            ('version', 2),
            ('state', 'failed_capture_reconciled_not_completed'),
            ('completion_present', True),
            ('delete_markers', 1),
            ('versions', -1),
            ('versions', True),
            ('listing_complete', False),
            ('prefix', 'business-backups/other/'),
            ('bucket', 'other'),
            ('operation_id', self.TRANSPORT),
            ('day', '2030-01-01'),
            ('evidence', {}),
            ('partials_preserved', False),
            ('no_writer_or_transport', False),
            ('automatic_retry', True),
            ('release', 'main'),
            ('listing_started_at', '2030-01-02T16:30:00Z'),
            ('acknowledged_at', '2030-01-02T17:06:00Z'),
            ('stopped_transports', [{'name': 'x', 'exit_code': 1}]),
            (
                'stopped_transports',
                [
                    {
                        'name': 'inkseq-backup-transfer-' + self.NONCE,
                        'exit_code': 1,
                        'finished_at': '2030-01-02T17:00:30+00:00',
                    }
                ],
            ),
        ]:
            with self.subTest(field=field), self.assertRaises((ValueError, TypeError)):
                self.install({**good, field: bad})
                self.check()
            (self.prior / h.FAILED_TRANSFER_ACK).unlink()
        self.install(
            {
                **good,
                'stopped_transports': [
                    {
                        'name': 'inkseq-backup-transfer-' + self.NONCE,
                        'exit_code': 1,
                        'finished_at': '2030-01-02T16:34:59+00:00',
                    }
                ],
            }
        )
        self.assertFalse(self.check())

    def test_ack_must_be_private(self):
        self.install()
        (self.prior / h.FAILED_TRANSFER_ACK).chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'not_private'):
            self.check()

    def test_only_the_exact_failed_upload_shape_qualifies(self):
        for name in ('receipt.json', 'completed.json', 'phase-transfer-returned.json'):
            with self.subTest(name=name):
                self.write(name, {})
                with self.assertRaises(ValueError):
                    h.transfer_evidence(self.prior, self.cfg)
                (self.prior / name).unlink()
        extra = self.prior / 'output' / 'transfer' / 'completion.json'
        extra.write_text('{}')
        with self.assertRaises(ValueError):
            h.transfer_evidence(self.prior, self.cfg)
        extra.unlink()
        h.transfer_evidence(self.prior, self.cfg)

    def test_transport_records_bind_by_target_format_and_uncertainty(self):
        for changes in (
            {'target': {**self.target, 'prefix': 'business-backups/other'}},
            {'format': 'sixnine-private-backup-copy-v2'},
            {'phase': 'copy_complete'},
            {'operation_id': 'not-a-uuid'},
        ):
            with self.subTest(changes=changes):
                self.write(
                    'output/transfer/intent.json', {**self.transport_intent, **changes}
                )
                with self.assertRaisesRegex(ValueError, 'intent_mismatch'):
                    h.transfer_evidence(self.prior, self.cfg)
        self.write('output/transfer/intent.json', self.transport_intent)
        for uncertain in (
            {
                'phase': 'reconcile_exact_prefix_no_replay',
                'code': 'backup_object_already_exists',
            },
            {'phase': 'other', 'code': 'backup_readback_unconfirmed'},
            {
                'phase': 'reconcile_exact_prefix_no_replay',
                'code': 'backup_readback_unconfirmed',
                'extra': 1,
            },
        ):
            with self.subTest(uncertain=uncertain):
                self.write('output/transfer/uncertain.json', uncertain)
                with self.assertRaisesRegex(ValueError, 'uncertainty_refused'):
                    h.transfer_evidence(self.prior, self.cfg)

    def test_phase_order_and_day_are_checked(self):
        late = json.loads((self.prior / 'phase-snapshot-started.json').read_text())
        self.write(
            'phase-snapshot-started.json',
            {**late, 'observed_at': '2030-01-02T16:59:00Z'},
        )
        with self.assertRaisesRegex(ValueError, 'time_invalid'):
            h.transfer_evidence(self.prior, self.cfg)
        self.write(
            'phase-snapshot-started.json',
            {**late, 'observed_at': '2030-01-01T16:29:00Z'},
        )
        with self.assertRaisesRegex(ValueError, 'time_invalid'):
            h.transfer_evidence(self.prior, self.cfg)

    def test_directories_owned_by_anyone_else_are_refused(self):
        with mock.patch.object(h, 'TRANSPORT_UIDS', frozenset({0})):
            with self.assertRaisesRegex(ValueError, 'unprotected'):
                h.transfer_evidence(self.prior, self.cfg)

    def test_a_capture_failure_or_other_host_cannot_use_it(self):
        self.install()
        for cfg in (
            {**self.cfg, 'environment': 'staging'},
            {**self.cfg, 'instance_id': h.HOSTS['staging']},
            {**self.cfg, 'target': {**self.cfg['target'], 'bucket': 'other'}},
        ):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                self.check(cfg=cfg)
        (self.prior / 'phase-transfer-unknown.json').unlink()
        with self.assertRaises(ValueError):
            self.check()

    def test_staging_cannot_use_the_upload_acknowledgement(self):
        # #1098 opened only the capture mode to staging; --transfer stays production only.
        bucket = h.CAPTURE_ACK_BUCKETS['staging']
        staging = {
            'version': 1,
            'environment': 'staging',
            'instance_id': h.HOSTS['staging'],
            'target': {
                **self.cfg['target'],
                'bucket': bucket,
                'kms_key_arn': 'arn:aws:kms:ap-southeast-1:829135631045:key/'
                + '0' * 36,
            },
        }
        self.assertTrue(h.capture_ack_target(staging))
        with (
            mock.patch.object(ack, 'pins'),
            mock.patch.object(h, 'read', return_value=staging),
            mock.patch.object(ack, 'Path') as path,
        ):
            path.return_value.read_text.return_value = staging['instance_id']
            with self.assertRaisesRegex(ValueError, 'backup_ack_production_only'):
                ack.qualify_transfer(self.prior, self.expected)
        # The same failed upload recorded on staging's own host and bucket: the
        # evidence is well formed, and the timer's reader still refuses the host.
        self.cfg = staging
        self.target = {**staging['target'], 'prefix': 'business-backups/' + self.NONCE}
        self.write('target.json', self.target)
        self.write(
            'output/transfer/intent.json',
            {**self.transport_intent, 'target': self.target},
        )
        self.listing = {**self.listing, 'bucket': bucket}
        h.transfer_evidence(self.prior, staging)
        self.install()
        with self.assertRaisesRegex(ValueError, 'backup_failed_capture_host_refused'):
            self.check()

    def test_plan_writes_nothing_and_execute_writes_one_ack_then_refuses_replay(self):
        original = h.transfer_evidence(self.prior, self.cfg)
        before = self.files()
        with (
            mock.patch.object(
                ack, 'qualify_transfer', return_value=(self.cfg, original, [])
            ) as qualify,
            mock.patch.object(
                ack, 'transfer_listing', return_value=self.listing
            ) as listing,
        ):
            plan = ack.adopt_transfer(self.prior, self.expected)
            self.assertEqual(plan['state'], 'qualified_only')
            listing.assert_not_called()
            self.assertEqual(before, self.files())
            result = ack.adopt_transfer(self.prior, self.expected, execute=True)
            self.assertEqual(
                result['state'], 'failed_transfer_reconciled_not_completed'
            )
            self.assertFalse(result['completed'])
            self.assertEqual(result['versions'], 404)
            self.assertEqual(qualify.call_count, 3)
            self.assertEqual(
                {k: v for k, v in self.files().items() if k != h.FAILED_TRANSFER_ACK},
                before,
            )
            with self.assertRaises((ValueError, FileExistsError)):
                ack.adopt_transfer(self.prior, self.expected, execute=True)
        self.assertFalse(self.check())

    def test_whole_rule_runs_before_the_one_time_write(self):
        original = h.transfer_evidence(self.prior, self.cfg)
        # Only the full rule refuses a non-production host; evidence checks alone pass.
        other = {**self.cfg, 'environment': 'staging'}
        with (
            mock.patch.object(
                ack, 'qualify_transfer', return_value=(other, original, [])
            ),
            mock.patch.object(ack, 'transfer_listing', return_value=self.listing),
        ):
            with self.assertRaises(ValueError):
                ack.adopt_transfer(self.prior, self.expected, execute=True)
        self.assertFalse((self.prior / h.FAILED_TRANSFER_ACK).exists())

    def test_a_completion_object_or_stale_listing_never_writes(self):
        original = h.transfer_evidence(self.prior, self.cfg)
        with (
            mock.patch.object(
                ack, 'qualify_transfer', return_value=(self.cfg, original, [])
            ),
            mock.patch.object(
                h,
                'docker',
                return_value=json.dumps({**self.listing, 'completion_present': True}),
            ),
        ):
            with self.assertRaisesRegex(ValueError, 'completion_present'):
                ack.adopt_transfer(self.prior, self.expected, execute=True)
        with (
            mock.patch.object(
                ack, 'qualify_transfer', return_value=(self.cfg, original, [])
            ),
            mock.patch.object(
                ack,
                'transfer_listing',
                return_value={
                    **self.listing,
                    'listing_started_at': '2030-01-02T16:50:00Z',
                },
            ),
        ):
            with self.assertRaisesRegex(ValueError, 'stale'):
                ack.adopt_transfer(self.prior, self.expected, execute=True)
        self.assertFalse((self.prior / h.FAILED_TRANSFER_ACK).exists())

    def test_writer_guard_records_stopped_transports_and_refuses_live_ones(self):
        name = 'inkseq-backup-transfer-' + self.NONCE
        service = mock.Mock(returncode=0, stdout='failed\n')

        def docker(states):
            def run(args, **kwargs):
                if args[:2] == ['ps', '-a']:
                    return name + '\nunrelated\n'
                return json.dumps(states)

            return run

        exited = {
            'Status': 'exited',
            'Running': False,
            'ExitCode': 1,
            'FinishedAt': '2030-01-02T16:34:59Z',
        }
        with (
            mock.patch.object(h, 'docker', side_effect=docker(exited)),
            mock.patch.object(ack.subprocess, 'run', return_value=service),
        ):
            self.assertEqual(
                ack.no_writer(self.NONCE),
                [
                    {
                        'name': name,
                        'exit_code': 1,
                        'finished_at': '2030-01-02T16:34:59+00:00',
                    }
                ],
            )
        for live in (
            {**exited, 'Status': 'running', 'Running': True},
            {**exited, 'Status': 'created'},
            {**exited, 'Status': 'paused'},
        ):
            with (
                self.subTest(live=live['Status']),
                mock.patch.object(h, 'docker', side_effect=docker(live)),
                mock.patch.object(ack.subprocess, 'run', return_value=service),
                self.assertRaisesRegex(ValueError, 'container_evidence'),
            ):
                ack.no_writer(self.NONCE)
        with (
            mock.patch.object(h, 'docker', side_effect=docker(exited)),
            mock.patch.object(
                ack.subprocess,
                'run',
                return_value=mock.Mock(returncode=0, stdout='active\n'),
            ),
            self.assertRaisesRegex(ValueError, 'service_active'),
        ):
            ack.no_writer(self.NONCE)


if __name__ == '__main__':
    unittest.main()
