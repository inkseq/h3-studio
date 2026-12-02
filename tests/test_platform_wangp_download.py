"""Tiny fake SDK/files/processes only: no downloads, installations or GPU calls."""

import copy
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from studio_platform.inference.wangp_contract import EngineManifest
from studio_platform.runtime_hosts import wangp_download as fetch
from studio_platform.runtime_hosts import wangp_session as session


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.models = self.root / "models"
        self.models.mkdir()
        self.progress = self.root / "progress.json"
        self.manifest = json.loads(
            (
                Path(__file__).resolve().parents[1] / "deploy/wangp/manifest.json"
            ).read_text()
        )
        self.manifest["runtime_digest_kind"] = "sixnine-environment-lock-sha256"
        self.payloads = {"tiny.bin": b"safe", "second/config.json": b"{}"}
        self.manifest["components"] = {
            "model": {
                "repository": "example/pinned",
                "revision": "a" * 40,
                "precision": "bf16",
                "files": [
                    {
                        "path": name,
                        "size_bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                    for name, data in self.payloads.items()
                ],
            }
        }
        self.digest = EngineManifest.from_dict(self.manifest).digest
        self.path = self.root / "manifest.json"
        self.path.write_text(json.dumps(self.manifest))
        disk = patch.object(
            fetch.shutil,
            "disk_usage",
            return_value=NS(free=fetch.MAX_TOTAL + fetch.HEADROOM),
        )
        disk.start()
        self.addCleanup(disk.stop)

    def sdk(self, **kwargs):
        self.assertIs(kwargs["token"], False)
        self.assertEqual(kwargs["endpoint"], "https://huggingface.co")
        self.assertEqual(kwargs["revision"], "a" * 40)
        self.assertEqual(kwargs["repo_id"], "example/pinned")
        self.assertFalse(kwargs["force_download"])
        self.assertIn(kwargs["filename"], self.payloads)
        target = Path(kwargs["local_dir"]) / kwargs["filename"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.payloads[kwargs["filename"]])
        return str(target)

    def run_fetch(self, **kwargs):
        return fetch.fetch_files(
            self.manifest,
            self.digest,
            self.models,
            self.progress,
            downloader=kwargs.pop("downloader", self.sdk),
            **kwargs,
        )

    def receipt(self):
        return {
            "state": "downloaded_unverified",
            "manifest_digest": self.digest,
            "files_complete": 2,
            "files_total": 2,
            "bytes_complete": 6,
            "bytes_total": 6,
            "inference_verified": False,
        }

    def test_exact_files_public_auth_and_completion_are_not_runtime_qualification(self):
        self.run_fetch()
        self.assertEqual(json.loads(self.progress.read_text()), self.receipt())
        self.assertEqual(
            sorted(
                p.relative_to(self.models).as_posix()
                for p in self.models.rglob("*")
                if p.is_file()
            ),
            sorted(self.payloads),
        )

    def test_live_received_bytes_are_reported_between_file_completions(self):
        seen = []

        def partial_sdk(**kwargs):
            if kwargs["filename"] == "tiny.bin":
                folder = self.models / ".cache" / "huggingface" / "download"
                folder.mkdir(parents=True, exist_ok=True)
                partial = folder / "abc.etag.incomplete"
                partial.write_bytes(b"saf")
                deadline = time.monotonic() + 5
                while not seen and time.monotonic() < deadline:
                    value = json.loads(self.progress.read_text())
                    if value.get("bytes_received") == 3:
                        seen.append(value)
                    time.sleep(0.005)
                partial.unlink()
            return self.sdk(**kwargs)

        with patch.dict(os.environ, {"HF_HUB_DISABLE_XET": "1"}):
            self.run_fetch(downloader=partial_sdk, workers=1, tick_seconds=0.01)
        self.assertEqual(seen[0]["bytes_complete"], 0)
        self.assertEqual(seen[0]["state"], "downloading")
        self.assertEqual(
            json.loads(self.progress.read_text()),
            {**self.receipt(), "bytes_received": 6},
        )

    def test_received_bytes_are_omitted_when_partials_are_not_http_files(self):
        folder = self.models / ".cache" / "huggingface" / "download"
        folder.mkdir(parents=True)
        (folder / "abc.etag.incomplete").write_bytes(b"x" * 4)
        # Xet may preallocate a whole object, so its stat size is not progress.
        with patch.dict(os.environ, {"HF_HUB_DISABLE_XET": "0"}):
            self.run_fetch(tick_seconds=0.01)
        self.assertEqual(json.loads(self.progress.read_text()), self.receipt())

    def test_v3_fl_ref_locator_keeps_original_manifest_and_complete_content(self):
        from studio_platform.runtime_catalog import engine_manifest

        digests = {
            "fl": "e32a141d43774d2e1b61bb45432aea2a2bde3e66e36318c84dd8d4538e64d530",
            "ref": "47e46d47404c198c667bcb5114b4680bab5ed0aac60c5f77c610a197d62d7367",
        }
        for mode in ("fl", "ref"):
            with self.subTest(mode=mode):
                manifest = engine_manifest(
                    "h3-pruned-rank8-int8-quanto-int8-vae-int8-sdpa-p4-29gib-total-v3",
                    mode,
                )
                document = copy.deepcopy(manifest.document)
                records = fetch.selected_files(document, manifest.digest)
                self.assertEqual(manifest.digest, digests[mode])
                self.assertEqual(len(records), 10)
                self.assertEqual(
                    fetch._content_preserving_revision(
                        document, manifest.digest, records
                    ),
                    "8d9093438ffb3e33d6a058cc20fa3b7ca31f5752",
                )
                self.assertTrue(
                    all(
                        row[2] == "adc81ccb71352192214d83d5fafb9487e860be39"
                        for row in records
                    )
                )
                self.assertEqual(document, manifest.document)

    def test_v4_same_content_locator_accepts_only_exact_new_manifest(self):
        from studio_platform.runtime_catalog import engine_manifest

        for mode in ('fl', 'ref'):
            manifest = engine_manifest(
                'h3-pruned-rank8-int8-quanto-int8-vae-int8-sdpa-p4-29gib-cgroups-v4',
                mode,
            )
            records = fetch.selected_files(manifest.document, manifest.digest)
            self.assertEqual(
                fetch._content_preserving_revision(
                    manifest.document, manifest.digest, records
                ),
                '8d9093438ffb3e33d6a058cc20fa3b7ca31f5752',
            )
            self.assertEqual(len(records), 10)
            original = copy.deepcopy(manifest.document)
            document = copy.deepcopy(original)
            document['components']['transformer']['files'][0]['sha256'] = '0' * 64
            changed = EngineManifest.from_dict(document).digest
            sdk = Mock()
            with self.assertRaisesRegex(ValueError, 'model_download_locator_invalid'):
                fetch.fetch_files(
                    document, changed, self.models, self.progress, downloader=sdk
                )
            sdk.assert_not_called()
            self.assertEqual(manifest.document, original)

    def test_new_base_fl_locator_preserves_exact_selected_content_and_old_base_transport(
        self,
    ):
        from studio_platform.runtime_catalog import engine_manifest, PROFILE_IDS

        manifest = engine_manifest(PROFILE_IDS[7], 'fl')
        records = fetch.selected_files(manifest.document, manifest.digest)
        self.assertEqual(
            fetch._content_preserving_revision(
                manifest.document, manifest.digest, records
            ),
            '8d9093438ffb3e33d6a058cc20fa3b7ca31f5752',
        )
        self.assertEqual(len(records), 10)
        self.assertEqual(sum(row[4] for row in records), 92058859491)
        old = engine_manifest(PROFILE_IDS[1], 'fl')
        self.assertIsNone(
            fetch._content_preserving_revision(
                old.document, old.digest, fetch.selected_files(old.document, old.digest)
            )
        )
        sdk = Mock()
        for field in ('size_bytes', 'sha256', 'path'):
            document = copy.deepcopy(manifest.document)
            transformer = document['components']['transformer']['files'][0]
            transformer[field] = (
                transformer[field] + 1 if field == 'size_bytes' else '0' * 64
            )
            changed = EngineManifest.from_dict(document).digest
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, 'model_download_locator_invalid'),
            ):
                fetch.fetch_files(
                    document, changed, self.models, self.progress, downloader=sdk
                )
        sdk.assert_not_called()

    def test_gpu_r2_profiles_use_existing_content_preserving_locator_only(self):
        from studio_platform.runtime_catalog import engine_manifest

        pairs = (
            (
                'h3-pruned-rank8-int8-sdpa-p4-29gib-fl-r2-v5',
                'h3-pruned-rank8-int8-quanto-int8-vae-int8-sdpa-p4-29gib-cgroups-v4',
            ),
            (
                'h3-unpruned33b-int8-qwenbf16-vaefp16-sdpa-p3-144gib-fl-r2-v3',
                'h3-unpruned33b-int8-qwenbf16-vaefp16-sdpa-p3-144gib-single-fl-v2',
            ),
        )
        for profile, previous in pairs:
            with self.subTest(profile=profile):
                manifest = engine_manifest(profile, 'fl')
                records = fetch.selected_files(manifest.document, manifest.digest)
                old = engine_manifest(previous, 'fl')
                self.assertEqual(
                    records, fetch.selected_files(old.document, old.digest)
                )
                self.assertEqual(
                    fetch._content_preserving_revision(
                        manifest.document, manifest.digest, records
                    ),
                    '8d9093438ffb3e33d6a058cc20fa3b7ca31f5752',
                )
                changed = copy.deepcopy(manifest.document)
                changed['components']['transformer']['files'][0]['sha256'] = '0' * 64
                sdk = Mock()
                with self.assertRaisesRegex(
                    ValueError, 'model_download_locator_invalid'
                ):
                    fetch.fetch_files(
                        changed,
                        EngineManifest.from_dict(changed).digest,
                        self.models,
                        self.progress,
                        downloader=sdk,
                    )
                sdk.assert_not_called()

    def test_every_published_full_controls_selection_uses_verified_locator_before_sdk_retry(
        self,
    ):
        from studio_platform.runtime_catalog import (
            PROFILE_IDS,
            engine_manifest,
            get_profile,
        )

        profiles = [
            identity
            for identity in PROFILE_IDS
            if get_profile(identity).get('compiler_epoch') == 'full-controls-v2'
        ]
        self.assertTrue(profiles)
        for profile in profiles:
            for mode in ('fl', 'ref'):
                with self.subTest(profile=profile, mode=mode):
                    manifest = engine_manifest(profile, mode)
                    original = copy.deepcopy(manifest.document)
                    records = fetch.selected_files(original, manifest.digest)
                    # A turbo profile pins one extra LoRA file.
                    turbo = 'acceleration' in get_profile(profile)
                    self.assertEqual(len(records), 11 if turbo else 10)
                    located = fetch._content_preserving_revision(
                        original, manifest.digest, records
                    )
                    direct = set(fetch._DIRECT_FILES.values())
                    if isinstance(located, dict):
                        # Per-file locator: only whitelisted direct rows leave 8d90934.
                        self.assertEqual(set(located), {row[3] for row in records})
                        self.assertLessEqual(
                            set(located.values()), {fetch._LOCATOR_REVISION, *direct}
                        )
                        self.assertEqual(
                            located[records[0][3]], fetch._LOCATOR_REVISION
                        )
                    else:
                        self.assertEqual(located, fetch._LOCATOR_REVISION)
                    self.assertTrue(
                        all(
                            row[1] == fetch._LOCATOR_REPOSITORY
                            and row[2] in {fetch._LOCATOR_ORIGINAL, *direct}
                            for row in records
                        )
                    )
                    sdk = Mock(side_effect=RuntimeError('public transfer unavailable'))
                    with self.assertRaisesRegex(ValueError, '^model_download_failed$'):
                        fetch.fetch_files(
                            manifest.document,
                            manifest.digest,
                            self.models,
                            self.progress,
                            downloader=sdk,
                            workers=1,
                            sleep=lambda _: None,
                        )
                    self.assertEqual(sdk.call_count, 2)
                    for call in sdk.call_args_list:
                        self.assertEqual(
                            call.kwargs['revision'], fetch._LOCATOR_REVISION
                        )
                        self.assertEqual(call.kwargs['repo_id'], records[0][1])
                        self.assertEqual(call.kwargs['filename'], records[0][3])
                        self.assertIs(call.kwargs['token'], False)
                    self.assertEqual(manifest.document, original)

    def test_direct_rows_need_their_own_revision_and_exact_content(self):
        from studio_platform.runtime_catalog import engine_manifest

        manifest = engine_manifest(
            'h3-pruned-rank8-int8-sage2-cu130-wgp9cb2-taomate5-v9', 'fl'
        )
        records = fetch.selected_files(manifest.document, manifest.digest)
        located = fetch._content_preserving_revision(
            manifest.document, manifest.digest, records
        )
        self.assertEqual(
            located['minimax_h3/minimax_h3_video_vae_int8_convrot.safetensors'],
            '98b5288b174fe08f6d54f9af0dc46ee8bb58b225',
        )
        for revision, sha in (
            # New content claimed at the original revision.
            (fetch._LOCATOR_ORIGINAL, fetch._V9_VAE[3]),
            # Original content claimed at the direct revision.
            ('98b5288b174fe08f6d54f9af0dc46ee8bb58b225', fetch._VAE_ORIGINAL[3]),
        ):
            document = copy.deepcopy(manifest.document)
            document['components']['video_vae']['revision'] = revision
            document['components']['video_vae']['files'][0]['sha256'] = sha
            with (
                self.subTest(revision=revision),
                self.assertRaisesRegex(ValueError, 'model_download_locator_invalid'),
            ):
                fetch._content_preserving_revision(
                    document,
                    manifest.digest,
                    [
                        (r[0], r[1], revision, r[3], r[4])
                        if r[3].endswith('video_vae_int8_convrot.safetensors')
                        else r
                        for r in records
                    ],
                )

    def test_full_controls_changed_content_or_manifest_rejects_before_sdk(self):
        from studio_platform.runtime_catalog import (
            PROFILE_IDS,
            engine_manifest,
            get_profile,
        )

        profiles = [
            identity
            for identity in PROFILE_IDS
            if get_profile(identity).get('compiler_epoch') == 'full-controls-v2'
        ]
        sdk = Mock()
        for profile in profiles:
            for mode in ('fl', 'ref'):
                manifest = engine_manifest(profile, mode)
                for change in (
                    'missing',
                    'size',
                    'sha256',
                    'git_blob_sha1',
                    'repository',
                    'revision',
                    'runtime',
                ):
                    document = copy.deepcopy(manifest.document)
                    transformer = document['components']['transformer']
                    text_files = document['components']['text_encoder']['files']
                    if change == 'missing':
                        text_files.pop()
                    elif change == 'size':
                        transformer['files'][0]['size_bytes'] += 1
                    elif change == 'sha256':
                        transformer['files'][0]['sha256'] = '0' * 64
                    elif change == 'git_blob_sha1':
                        text_files[1]['git_blob_sha1'] = '0' * 40
                    elif change == 'repository':
                        transformer['repository'] = 'other/repository'
                    elif change == 'revision':
                        transformer['revision'] = 'b' * 40
                    else:
                        document['runtime_digest'] = '0' * 64
                    digest = EngineManifest.from_dict(document).digest
                    with (
                        self.subTest(profile=profile, mode=mode, change=change),
                        self.assertRaisesRegex(
                            ValueError, 'model_download_locator_invalid'
                        ),
                    ):
                        fetch.fetch_files(
                            document, digest, self.models, self.progress, downloader=sdk
                        )
        sdk.assert_not_called()

    def test_full_controls_alias_requires_catalog_and_complete_verified_file_identity(
        self,
    ):
        from studio_platform import runtime_catalog as catalog

        profile = catalog.get_profile(
            'h3-unpruned33b-int8-sdpa-p3-144gib-single-controls-v4'
        )
        alias = 'h3-test-full-controls-content-alias'
        unknown = copy.deepcopy(catalog.engine_manifest(profile['id'], 'ref').document)
        unknown.update(profile_id=alias, deployment_profile_id=alias)
        digest = EngineManifest.from_dict(unknown).digest
        self.assertIsNone(
            fetch._content_preserving_revision(
                unknown, digest, fetch.selected_files(unknown, digest)
            )
        )
        profile['id'] = alias
        metadata = self.root / (alias + '.json')
        metadata.write_text(json.dumps(profile))
        with (
            patch.object(catalog, 'PROFILE_IDS', (*catalog.PROFILE_IDS, alias)),
            patch.object(catalog, 'PROFILE_DIRECTORY', self.root),
        ):
            manifest = catalog.engine_manifest(alias, 'ref')
            self.assertEqual(
                fetch._content_preserving_revision(
                    manifest.document,
                    manifest.digest,
                    fetch.selected_files(manifest.document, manifest.digest),
                ),
                fetch._LOCATOR_REVISION,
            )
            # A trusted catalog identity alone cannot redirect unreviewed bytes.
            profile['components']['transformer_ref']['files'][0]['sha256'] = '0' * 64
            previous_stat = metadata.stat()
            metadata.write_text(json.dumps(profile))
            # This same-size rewrite must be a new catalog revision. Fast local
            # filesystems can otherwise retain the cache's exact stat key.
            os.utime(
                metadata,
                ns=(
                    previous_stat.st_atime_ns,
                    previous_stat.st_mtime_ns + 1_000_000_000,
                ),
            )
            changed = catalog.engine_manifest(alias, 'ref')
            sdk = Mock()
            with self.assertRaisesRegex(ValueError, 'model_download_locator_invalid'):
                fetch.fetch_files(
                    changed.document,
                    changed.digest,
                    self.models,
                    self.progress,
                    downloader=sdk,
                )
            sdk.assert_not_called()

    def test_v3_changed_content_or_revision_refuses_before_sdk(self):
        from studio_platform.runtime_catalog import engine_manifest

        manifest = engine_manifest(
            "h3-pruned-rank8-int8-quanto-int8-vae-int8-sdpa-p4-29gib-total-v3", "ref"
        )
        sdk = Mock()
        for change in (
            "missing",
            "size",
            "sha256",
            "git_blob_sha1",
            "repository",
            "revision",
        ):
            document = copy.deepcopy(manifest.document)
            transformer = document["components"]["transformer"]
            files = document["components"]["text_encoder"]["files"]
            if change == "missing":
                files.pop()
            elif change == "size":
                transformer["files"][0]["size_bytes"] += 1
            elif change == "sha256":
                transformer["files"][0]["sha256"] = "0" * 64
            elif change == "git_blob_sha1":
                files[1]["git_blob_sha1"] = "0" * 40
            elif change == "repository":
                transformer["repository"] = "other/repository"
            else:
                transformer["revision"] = "b" * 40
            digest = EngineManifest.from_dict(document).digest
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "model_download_locator_invalid"),
            ):
                fetch.fetch_files(
                    document, digest, self.models, self.progress, downloader=sdk
                )
        sdk.assert_not_called()

    def test_v3_sdk_initial_and_retry_use_only_approved_revision(self):
        from studio_platform.runtime_catalog import engine_manifest

        for mode in ("fl", "ref"):
            with self.subTest(mode=mode):
                manifest = engine_manifest(
                    "h3-pruned-rank8-int8-quanto-int8-vae-int8-sdpa-p4-29gib-total-v3",
                    mode,
                )
                original = copy.deepcopy(manifest.document)
                calls = []

                def unavailable(**kwargs):
                    calls.append(kwargs)
                    raise RuntimeError("HTTP404 https://signed.invalid/?token=PRIVATE")

                with self.assertRaisesRegex(ValueError, "^model_download_failed$"):
                    fetch.fetch_files(
                        manifest.document,
                        manifest.digest,
                        self.models,
                        self.progress,
                        downloader=unavailable,
                        workers=1,
                        sleep=lambda _: None,
                    )
                self.assertEqual(len(calls), 2)
                for call in calls:
                    self.assertEqual(
                        call,
                        {
                            "repo_id": "DeepBeepMeep/MiniMax-H3",
                            "filename": fetch.selected_files(original, manifest.digest)[
                                0
                            ][3],
                            "revision": "8d9093438ffb3e33d6a058cc20fa3b7ca31f5752",
                            "local_dir": str(self.models),
                            "token": False,
                            "endpoint": fetch.ENDPOINT,
                            "force_download": False,
                            "etag_timeout": 30,
                        },
                    )
                self.assertEqual(manifest.document, original)
                self.assertEqual(
                    json.loads(self.progress.read_text())["state"], "failed"
                )
                self.assertNotIn("PRIVATE", self.progress.read_text())

    def test_bad_allowlist_and_unpinned_revision_fail_before_sdk(self):
        sdk = Mock()
        changes = [
            lambda c: c.update(revision="main"),
            lambda c: c.update(repository="https://evil.invalid"),
            lambda c: c["files"][0].update(path="../secret"),
            lambda c: c["files"][0].update(path="*.bin"),
            lambda c: c["files"][0].update(path=".cache/token"),
            lambda c: c["files"].append(copy.deepcopy(c["files"][0])),
            lambda c: c["files"][0].update(sha256="invalid"),
        ]
        for index, change in enumerate(changes):
            document = copy.deepcopy(self.manifest)
            change(document["components"]["model"])
            with (
                self.subTest(index=index),
                self.assertRaisesRegex(ValueError, "manifest_invalid"),
            ):
                # digest is not a substitute for validating the allowlist.
                digest = hashlib.sha256(
                    json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                fetch.fetch_files(
                    document, digest, self.models, self.progress, downloader=sdk
                )
        sdk.assert_not_called()
        with self.assertRaisesRegex(ValueError, "manifest_changed"):
            fetch.fetch_files(
                self.manifest, "b" * 64, self.models, self.progress, downloader=sdk
            )

    def test_sdk_retry_keeps_its_partial_and_never_restarts_bootstrap(self):
        calls = {}
        partial = self.models / ".cache" / "download.incomplete"

        def sdk(**kwargs):
            name = kwargs["filename"]
            calls[name] = calls.get(name, 0) + 1
            if name == "tiny.bin":
                partial.parent.mkdir(exist_ok=True)
                if calls[name] == 1:
                    partial.write_bytes(b"sa")
                    raise TimeoutError("https://signed.invalid/?token=DO_NOT_RECORD")
                self.assertEqual(partial.read_bytes(), b"sa")
                with partial.open("ab") as stream:
                    stream.write(b"fe")
                partial.replace(self.models / name)
                return str(self.models / name)
            return self.sdk(**kwargs)

        self.run_fetch(downloader=sdk, sleep=lambda _: None)
        self.assertEqual(calls, {"tiny.bin": 2, "second/config.json": 1})
        self.assertEqual((self.models / "tiny.bin").read_bytes(), b"safe")
        self.assertNotIn("DO_NOT_RECORD", self.progress.read_text())

    def test_concurrency_is_bounded_to_two_and_reports_completed_files_only(self):
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        active = peak = 0

        def sdk(**kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            barrier.wait(timeout=5)
            result = self.sdk(**kwargs)
            with lock:
                active -= 1
            return result

        self.run_fetch(downloader=sdk)
        self.assertEqual(peak, 2)
        self.assertNotIn("bytes_received", self.progress.read_text())

    def test_sdk_error_and_output_are_not_exposed_by_cli(self):
        calls = []

        def sdk(**kwargs):
            calls.append(kwargs)
            print("SIGNED_URL_TOKEN")
            print("SIGNED_URL_TOKEN", file=sys.stderr)
            raise RuntimeError("https://private.invalid/?sig=SIGNED_URL_TOKEN")

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(sys.modules, {"huggingface_hub": NS(hf_hub_download=sdk)}),
            patch.object(fetch.time, "sleep"),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            # Use one worker; the real child has an independent process/logging state.
            code = fetch.main(
                [
                    "--manifest",
                    str(self.path),
                    "--expected-digest",
                    self.digest,
                    "--model-root",
                    str(self.models),
                    "--progress",
                    str(self.progress),
                    "--workers",
                    "1",
                    "--owner-pid",
                    str(os.getpid()),
                ],
                guard=lambda *_: None,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue() + err.getvalue(), "")
        self.assertNotIn("SIGNED_URL_TOKEN", self.progress.read_text())
        self.assertEqual(
            json.loads(self.progress.read_text())["code"], "model_download_failed"
        )
        self.assertTrue(all(call["token"] is False for call in calls))

    def test_first_failure_latches_before_blocked_peer_or_queued_files_finish(self):
        third = {
            "path": "queued.bin",
            "size_bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
        }
        self.manifest["components"]["model"]["files"].append(third)
        self.digest = EngineManifest.from_dict(self.manifest).digest
        blocked, release = threading.Event(), threading.Event()
        errors, calls = [], []

        def sdk(**kwargs):
            name = kwargs["filename"]
            calls.append(name)
            if name == "tiny.bin":
                self.assertTrue(blocked.wait(timeout=5))
                raise RuntimeError("https://signed.invalid/?token=DO_NOT_RECORD")
            if name == "second/config.json":
                blocked.set()
                if not release.wait(timeout=5):
                    raise RuntimeError("test peer release timed out")
                return self.sdk(**kwargs)
            self.fail("a queued file must not start after the first-failure latch")

        def invoke():
            try:
                self.run_fetch(downloader=sdk, sleep=lambda _: None)
            except Exception as error:
                errors.append(str(error))

        caller = threading.Thread(target=invoke)
        caller.start()
        try:
            deadline = time.monotonic() + 5
            failed = False
            while time.monotonic() < deadline:
                if self.progress.exists():
                    failed = (
                        json.loads(self.progress.read_text()).get("state") == "failed"
                    )
                    if failed:
                        break
                time.sleep(0.01)
            self.assertTrue(
                failed, "parent must observe failure before the other SDK call returns"
            )
            self.assertTrue(caller.is_alive())
            self.assertNotIn("queued.bin", calls)
        finally:
            release.set()
            caller.join(timeout=5)
        self.assertFalse(caller.is_alive())
        self.assertEqual(errors, ["model_download_failed"])
        self.assertEqual(json.loads(self.progress.read_text())["state"], "failed")
        self.assertNotIn("DO_NOT_RECORD", self.progress.read_text())

    def test_same_size_corrupt_download_is_rejected_by_retained_full_verifier(self):
        def corrupt(**kwargs):
            target = self.sdk(**kwargs)
            if kwargs["filename"] == "tiny.bin":
                Path(target).write_bytes(b"EVIL")
            return target

        self.run_fetch(downloader=corrupt)
        self.assertEqual(
            json.loads(self.progress.read_text())["state"], "downloaded_unverified"
        )
        config = self.root / "wgp_config.json"
        config.write_text(json.dumps(session.config_for_model_root(self.models)))
        with (
            patch(
                "studio_platform.runtime_hosts.wangp_environment.verify_bound_environment",
                return_value={},
            ),
            patch.object(
                session.importlib.metadata,
                "version",
                side_effect=session.CORE_VERSIONS.__getitem__,
            ),
        ):
            with self.assertRaisesRegex(ValueError, "component_hash_mismatch"):
                session.verify_runtime(self.root, config, self.path, self.models)

    def test_wrong_size_and_outside_sdk_result_are_rejected(self):
        for outside in (False, True):

            def sdk(**kwargs):
                target = self.root / "outside" if outside else Path(self.sdk(**kwargs))
                target.write_bytes(b"incorrect")
                return str(target)

            with (
                self.subTest(outside=outside),
                self.assertRaisesRegex(
                    ValueError, "model_download_(size_mismatch|path_invalid)"
                ),
            ):
                self.run_fetch(downloader=sdk)
            for p in self.models.rglob("*"):
                if p.is_file():
                    p.unlink()

    def partial_path(self, filename, etag="etag"):
        relative = Path(filename)
        folder = self.models / ".cache" / "huggingface" / "download" / relative.parent
        folder.mkdir(parents=True, exist_ok=True)
        name = fetch._short_hash(relative.name + ".metadata")
        return folder / f"{name}.{etag}.incomplete"

    def test_file_bytes_reads_the_sdk_partial_for_that_file_only(self):
        self.partial_path("second/config.json").write_bytes(b"{")
        self.partial_path("tiny.bin").write_bytes(b"sa")
        (self.partial_path("tiny.bin").parent / "other.etag.incomplete").write_bytes(
            b"zzzz"
        )
        self.assertEqual(fetch.file_bytes(self.models, "tiny.bin"), 2)
        self.assertEqual(fetch.file_bytes(self.models, "second/config.json"), 1)
        (self.models / "tiny.bin").write_bytes(b"safe")
        self.assertEqual(fetch.file_bytes(self.models, "tiny.bin"), 4)
        self.assertEqual(fetch.file_bytes(self.models, "missing.bin"), 0)

    def test_stalled_file_fails_fast_while_other_files_complete(self):
        released = threading.Event()
        self.addCleanup(released.set)
        now = [0.0]
        calls = []

        def stalling_sdk(**kwargs):
            calls.append(kwargs["filename"])
            if kwargs["filename"] != "tiny.bin":
                return self.sdk(**kwargs)
            # Some bytes arrive, then the transfer hangs with no progress. The
            # owner would kill this process; here the test releases the thread.
            self.partial_path("tiny.bin").write_bytes(b"sa")
            released.wait(10)
            raise OSError("signed https://example.invalid/secret url")

        def ticking_clock():
            now[0] += 30  # Each watchdog tick sees 30 s pass.
            return now[0]

        original_write = fetch.write_progress

        def write_and_release(path, value):
            original_write(path, value)
            if value["state"] == "failed":
                released.set()  # Stands in for the owner killing this child.

        with (
            patch.dict(os.environ, {"HF_HUB_DISABLE_XET": "1"}),
            patch.object(fetch, "write_progress", side_effect=write_and_release),
            self.assertRaisesRegex(ValueError, "^model_download_stalled$"),
        ):
            self.run_fetch(
                downloader=stalling_sdk,
                tick_seconds=0.01,
                stall_seconds=120,
                clock=ticking_clock,
            )
        value = json.loads(self.progress.read_text())
        self.assertEqual(value["state"], "failed")
        self.assertEqual(value["code"], "model_download_stalled")
        self.assertNotIn("example.invalid", self.progress.read_text())
        # The stalled transfer was not retried in-process (its SDK lock is held).
        self.assertEqual(calls.count("tiny.bin"), 1)

    def test_slow_but_moving_file_is_not_a_stall(self):
        now = [0.0]
        readings = [0]
        partial = self.partial_path("tiny.bin")
        started, finished = threading.Event(), threading.Event()

        def slow_sdk(**kwargs):
            if kwargs["filename"] == "tiny.bin":
                started.set()
                # The clock grows the partial; this thread only waits for it.
                # The timeout is a safety net, not part of the outcome.
                if not finished.wait(10):
                    raise AssertionError("the fake clock never grew the partial")
                partial.unlink()
            return self.sdk(**kwargs)

        def moving_clock():
            # Fake time moves only while tiny.bin is in flight. Each reading is
            # 30 s later and every second reading also finds one more byte on
            # disk, so the watchdog sees at most 60 s without growth whatever
            # the thread scheduling. After 240 s (twice the limit) time stops
            # and the SDK call returns.
            if started.is_set() and readings[0] < 8:
                readings[0] += 1
                now[0] += 30
                if readings[0] % 2 == 0:
                    partial.write_bytes(b"s" * (readings[0] // 2))
                if readings[0] == 8:
                    finished.set()
            return now[0]

        with patch.dict(os.environ, {"HF_HUB_DISABLE_XET": "1"}):
            self.run_fetch(
                downloader=slow_sdk,
                # One worker: the other file is never in flight while fake time
                # moves, so it cannot look stalled either.
                workers=1,
                tick_seconds=0.005,
                stall_seconds=120,
                clock=moving_clock,
            )
        value = json.loads(self.progress.read_text())
        self.assertEqual(value["state"], "downloaded_unverified")
        self.assertEqual(value["files_complete"], 2)
        # tiny.bin was in flight for longer than the stall limit.
        self.assertEqual(now[0], 240)

    def test_total_missing_disk_preflight_prevents_sdk_calls(self):
        sdk = Mock()
        with patch.object(
            fetch.shutil, "disk_usage", return_value=NS(free=fetch.HEADROOM + 5)
        ):
            with self.assertRaisesRegex(ValueError, "disk_headroom"):
                self.run_fetch(downloader=sdk)
        sdk.assert_not_called()

    def test_environment_ignores_inherited_identity_endpoint_and_native_logs(self):
        value = fetch.download_environment(
            {
                "PATH": "retained",
                "HF_TOKEN": "SECRET",
                "HF_ENDPOINT": "https://bad",
                "HUGGING_FACE_HUB_TOKEN": "SECRET",
                "HF_XET_LOG_DEST": "/private/log",
                "RUST_LOG": "debug",
            },
            self.root,
        )
        self.assertNotIn("SECRET", json.dumps(value))
        self.assertEqual(value["HF_ENDPOINT"], fetch.ENDPOINT)
        self.assertEqual(value["HF_XET_LOG_DEST"], os.devnull)
        self.assertEqual(value["HF_XET_LOG_FILE"], os.devnull)
        self.assertEqual(value["HF_HUB_DISABLE_IMPLICIT_TOKEN"], "1")
        self.assertEqual(value["HF_HUB_DISABLE_TELEMETRY"], "1")
        self.assertEqual(value["HF_HUB_DISABLE_PROGRESS_BARS"], "1")
        self.assertEqual(value["HF_HUB_DISABLE_XET"], "1")
        self.assertEqual(value["RUST_LOG"], "off")

    def run_child(self, child, **kwargs):
        return fetch.run_download(
            sys.executable,
            self.root,
            self.path,
            self.digest,
            self.models,
            self.root / "download-state",
            {},
            kwargs.pop("progress", Mock()),
            popen=child,
            **kwargs,
        )

    def test_child_receipt_is_required_and_stdout_stderr_are_discarded(self):
        seen = []

        def launch(command, **kwargs):
            seen.append(kwargs)
            progress = Path(command[command.index("--progress") + 1])
            fetch.write_progress(progress, self.receipt())
            return NS(poll=lambda: 0, wait=lambda **_: 0)

        value = self.run_child(launch)
        self.assertEqual(value["state"], "downloaded_unverified")
        self.assertEqual(seen[0]["stdout"], subprocess.DEVNULL)
        self.assertEqual(seen[0]["stderr"], subprocess.DEVNULL)
        self.assertTrue(seen[0]["start_new_session"])
        self.assertEqual(seen[0]["env"]["HF_HUB_OFFLINE"], "0")

    def test_final_receipt_arriving_between_observation_and_exit_is_reread(self):
        def launch(command, **kwargs):
            progress = Path(command[command.index('--progress') + 1])
            earlier = self.receipt()
            earlier['state'] = 'downloading'
            fetch.write_progress(progress, earlier)

            def exited():
                fetch.write_progress(progress, self.receipt())
                return 0

            return NS(poll=exited, wait=lambda **_: 0)

        value = self.run_child(launch)
        self.assertEqual(value, self.receipt())
        self.assertFalse((self.root / 'download-state/failure.json').exists())

    def test_post_exit_receipt_is_still_fully_validated(self):
        def launch(command, **kwargs):
            progress = Path(command[command.index('--progress') + 1])
            earlier = self.receipt()
            earlier['state'] = 'downloading'
            fetch.write_progress(progress, earlier)

            def exited():
                changed = self.receipt()
                changed['manifest_digest'] = '0' * 64
                fetch.write_progress(progress, changed)
                return 0

            return NS(poll=exited, wait=lambda **_: 0)

        stop = Mock()
        with self.assertRaisesRegex(ValueError, 'model_download_progress_invalid'):
            self.run_child(launch, stop=stop)
        stop.assert_called_once()
        failure = json.loads((self.root / 'download-state/failure.json').read_text())
        self.assertEqual(failure['download_failure']['stop_status'], 'confirmed')

    def test_final_incomplete_receipts_and_nonzero_exit_cannot_pass(self):
        for case in ('nonzero', 'files', 'bytes', 'unfinished'):
            with self.subTest(case=case):

                def launch(command, **kwargs):
                    path = Path(command[command.index('--progress') + 1])
                    earlier = self.receipt()
                    earlier['state'] = 'downloading'
                    fetch.write_progress(path, earlier)

                    def exited():
                        changed = self.receipt()
                        if case == 'files':
                            changed['files_complete'] -= 1
                        elif case == 'bytes':
                            changed['bytes_complete'] -= 1
                        elif case == 'unfinished':
                            changed['state'] = 'downloading'
                        fetch.write_progress(path, changed)
                        return 1 if case == 'nonzero' else 0

                    return NS(poll=exited, wait=lambda **_: 0)

                stop = Mock()
                with self.assertRaisesRegex(ValueError, '^model_download_failed$'):
                    fetch.run_download(
                        sys.executable,
                        self.root,
                        self.path,
                        self.digest,
                        self.models,
                        self.root / ('download-state-' + case),
                        {},
                        Mock(),
                        popen=launch,
                        stop=stop,
                    )
                stop.assert_called_once()

    def test_deadline_stops_and_reaps_exact_child_with_no_relaunch(self):
        child = NS(poll=lambda: None)
        launch, stop = Mock(return_value=child), Mock()
        clock = iter([0, 0, 2])
        with self.assertRaisesRegex(ValueError, "model_download_timeout"):
            self.run_child(
                launch,
                timeout=1,
                clock=lambda: next(clock),
                sleep=lambda _: None,
                stop=stop,
            )
        launch.assert_called_once()
        stop.assert_called_once_with(child)
        with self.assertRaisesRegex(ValueError, "state_exists"):
            self.run_child(launch)
        launch.assert_called_once()

    def test_failed_or_malformed_progress_never_reports_success(self):
        value = self.receipt()
        value["url"] = "SECRET"

        def launch(command, **kwargs):
            fetch.write_progress(command[command.index("--progress") + 1], value)
            return NS(poll=lambda: 0, wait=lambda **_: 0)

        stop, progress = Mock(), Mock()
        with self.assertRaisesRegex(ValueError, "progress_invalid"):
            self.run_child(launch, stop=stop, progress=progress)
        stop.assert_called_once()
        progress.assert_not_called()

    def stalled_receipt(self):
        value = self.receipt()
        value.update(
            state="failed",
            code="model_download_stalled",
            files_complete=1,
            bytes_complete=4,
        )
        return value

    def test_first_stall_relaunches_the_child_once_and_resumes(self):
        children = []

        def launch(command, **kwargs):
            path = command[command.index("--progress") + 1]
            if not children:
                fetch.write_progress(path, self.stalled_receipt())
                child = NS(poll=Mock(return_value=None), name="stalled")
            else:
                fetch.write_progress(path, self.receipt())
                child = NS(poll=lambda: 0, wait=lambda **_: 0, name="resumed")
            children.append(child)
            return child

        stop = Mock()
        value = self.run_child(launch, stop=stop)
        self.assertEqual(value["state"], "downloaded_unverified")
        self.assertEqual([c.name for c in children], ["stalled", "resumed"])
        stop.assert_called_once_with(children[0])
        self.assertFalse((self.root / "download-state/failure.json").exists())

    def test_second_stall_fails_with_the_stalled_code(self):
        children = []

        def launch(command, **kwargs):
            fetch.write_progress(
                command[command.index("--progress") + 1], self.stalled_receipt()
            )
            children.append(NS(poll=Mock(return_value=None)))
            return children[-1]

        stop = Mock()
        with self.assertRaisesRegex(ValueError, "^model_download_stalled$"):
            self.run_child(launch, stop=stop)
        self.assertEqual(len(children), 2)
        self.assertEqual(stop.call_args_list, [((c,),) for c in children])
        failure = json.loads((self.root / "download-state/failure.json").read_text())
        self.assertEqual(
            failure["download_failure"],
            {"error_code": "model_download_stalled", "stop_status": "confirmed"},
        )

    def test_stall_reported_at_child_exit_also_relaunches(self):
        children = []

        def launch(command, **kwargs):
            path = command[command.index("--progress") + 1]
            final = self.stalled_receipt() if not children else self.receipt()
            earlier = self.receipt()
            earlier.update(state="downloading", files_complete=0, bytes_complete=0)
            fetch.write_progress(path, earlier)

            def exited():
                fetch.write_progress(path, final)
                return 1 if final["state"] == "failed" else 0

            children.append(NS(poll=exited, wait=lambda **_: 0))
            return children[-1]

        value = self.run_child(launch, stop=Mock())
        self.assertEqual(value, self.receipt())
        self.assertEqual(len(children), 2)

    def test_failure_receipt_stops_and_reaps_child_while_sdk_peer_still_runs(self):
        value = self.receipt()
        value.update(
            state="failed",
            code="model_download_failed",
            files_complete=0,
            bytes_complete=0,
        )
        child = NS(poll=Mock(return_value=None))

        def launch(command, **kwargs):
            fetch.write_progress(command[command.index("--progress") + 1], value)
            return child

        stop = Mock()
        with self.assertRaisesRegex(ValueError, "model_download_failed"):
            self.run_child(launch, stop=stop)
        stop.assert_called_once_with(child)
        child.poll.assert_not_called()  # failure is actionable before an exit acknowledgement

    def test_failed_stop_preserves_initiating_failure_and_owner_receipt_without_relaunch(
        self,
    ):
        value = self.receipt()
        value.update(state="failed", code="model_download_size_mismatch")
        child = NS(poll=Mock(return_value=None))

        def launch(command, **kwargs):
            fetch.write_progress(command[command.index("--progress") + 1], value)
            return child

        launcher = Mock(side_effect=launch)
        stop = Mock(side_effect=ValueError("model_download_stop_unconfirmed"))
        with self.assertRaisesRegex(
            fetch.DownloadFailure, "^model_download_stop_unconfirmed$"
        ) as caught:
            self.run_child(launcher, stop=stop)
        expected = {
            "error_code": "model_download_size_mismatch",
            "stop_status": "unconfirmed",
        }
        self.assertEqual(caught.exception.diagnosis, expected)
        failure = self.root / "download-state/failure.json"
        saved = json.loads(failure.read_text())
        self.assertEqual(
            saved,
            {
                "state": "failed",
                "manifest_digest": self.digest,
                "error_code": "model_download_stop_unconfirmed",
                "download_failure": expected,
            },
        )
        # A native peer's late progress cannot overwrite the owner's stop facts.
        fetch.write_progress(self.root / "download-state/progress.json", self.receipt())
        self.assertEqual(json.loads(failure.read_text()), saved)
        with self.assertRaisesRegex(ValueError, "state_exists"):
            self.run_child(launcher, stop=stop)
        launcher.assert_called_once()
        stop.assert_called_once_with(child)

    def test_raw_failure_and_failed_stop_messages_are_never_retained(self):
        child = NS(
            poll=Mock(side_effect=RuntimeError("https://signed.invalid/?token=SECRET"))
        )
        stop = Mock(side_effect=OSError("SECRET private process details"))
        with self.assertRaisesRegex(
            fetch.DownloadFailure, "stop_unconfirmed"
        ) as caught:
            self.run_child(Mock(return_value=child), stop=stop)
        self.assertEqual(
            caught.exception.diagnosis,
            {"error_code": "model_download_failed", "stop_status": "unconfirmed"},
        )
        raw = (self.root / "download-state/failure.json").read_text()
        self.assertNotIn("SECRET", raw)
        self.assertNotIn("signed.invalid", raw)

    def test_confirmed_stop_keeps_original_timeout_and_explicit_proof(self):
        child = NS(poll=lambda: None)
        clock = iter([0, 2])
        stop = Mock()
        with self.assertRaisesRegex(
            fetch.DownloadFailure, "^model_download_timeout$"
        ) as caught:
            self.run_child(
                Mock(return_value=child),
                timeout=1,
                clock=lambda: next(clock),
                stop=stop,
            )
        self.assertEqual(
            caught.exception.diagnosis,
            {"error_code": "model_download_timeout", "stop_status": "confirmed"},
        )
        saved = json.loads((self.root / "download-state/failure.json").read_text())
        self.assertEqual(saved["download_failure"], caught.exception.diagnosis)
        stop.assert_called_once_with(child)

    def test_failure_receipt_write_error_cannot_prevent_stop_or_mask_original(self):
        child = NS(poll=Mock(side_effect=ValueError("model_download_cache_limit")))
        stop = Mock(side_effect=OSError("SECRET"))
        with (
            patch.object(
                fetch, "record_failure", side_effect=OSError("private full disk")
            ),
            self.assertRaisesRegex(fetch.DownloadFailure, "stop_unconfirmed") as caught,
        ):
            self.run_child(Mock(return_value=child), stop=stop)
        self.assertEqual(
            caught.exception.diagnosis["error_code"], "model_download_cache_limit"
        )
        stop.assert_called_once_with(child)

    def test_no_child_handle_is_not_reported_as_confirmed_stop(self):
        stop = Mock()
        with self.assertRaisesRegex(
            fetch.DownloadFailure, "^model_download_failed$"
        ) as caught:
            self.run_child(
                Mock(side_effect=OSError("private launch details")), stop=stop
            )
        self.assertEqual(
            caught.exception.diagnosis,
            {"error_code": "model_download_failed", "stop_status": "not_observed"},
        )
        stop.assert_not_called()

    def test_keyboard_interrupt_remains_interrupt_after_stop(self):
        child = NS(poll=Mock(side_effect=KeyboardInterrupt))
        stop = Mock()
        with self.assertRaises(KeyboardInterrupt):
            self.run_child(Mock(return_value=child), stop=stop)
        self.assertEqual(
            json.loads((self.root / "download-state/failure.json").read_text())[
                "download_failure"
            ],
            {"error_code": "model_download_failed", "stop_status": "confirmed"},
        )
        stop.assert_called_once_with(child)

    def test_cache_overflow_stops_child(self):
        child = NS(poll=lambda: None)

        def launch(*args, **kwargs):
            cache = self.root / "download-state/cache"
            cache.mkdir()
            (cache / "oversize").write_bytes(b"12345")
            return child

        stop = Mock()
        with (
            patch.object(fetch, "CACHE_LIMIT", 4),
            self.assertRaisesRegex(ValueError, "cache_limit"),
        ):
            self.run_child(launch, stop=stop)
        stop.assert_called_once_with(child)

    @unittest.skipUnless(os.name == "posix", "POSIX process group contract")
    def test_real_idle_child_is_killed_and_reaped_without_running_sdk(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time;time.sleep(60)"], start_new_session=True
        )
        self.addCleanup(lambda: child.kill() if child.poll() is None else None)
        fetch.stop_child(child)
        self.assertIsNotNone(child.returncode)

    def test_failed_reap_is_not_stop_proof(self):
        child = NS(
            poll=lambda: 1, wait=Mock(side_effect=subprocess.TimeoutExpired("fake", 10))
        )
        with self.assertRaisesRegex(ValueError, "stop_unconfirmed"):
            fetch.stop_child(child)

    @unittest.skipUnless(
        sys.platform == "linux", "Linux parent-death and timer contract"
    )
    def test_os_deadline_terminates_inert_child_without_sdk_or_python_callback(self):
        program = "import os,time;from studio_platform.runtime_hosts.wangp_download import child_guard;child_guard(os.getppid(),.2);time.sleep(60)"
        child = subprocess.Popen(
            [sys.executable, "-c", program], start_new_session=True
        )
        self.addCleanup(lambda: child.kill() if child.poll() is None else None)
        self.assertEqual(child.wait(timeout=5), -fetch.signal.SIGALRM)

    @unittest.skipUnless(sys.platform == "linux", "Linux parent-death contract")
    def test_original_owner_exit_kills_guarded_child_even_in_its_own_session(self):
        child_code = "import os,time;from studio_platform.runtime_hosts.wangp_download import child_guard;child_guard(os.getppid(),30);print(os.getpid(),flush=True);time.sleep(60)"
        owner_code = "import subprocess,sys; p=subprocess.Popen([sys.executable,'-c',sys.argv[1]],stdout=subprocess.PIPE,text=True,start_new_session=True);print(p.stdout.readline().strip(),flush=True)"
        owner = subprocess.Popen(
            [sys.executable, "-c", owner_code, child_code],
            stdout=subprocess.PIPE,
            text=True,
        )
        raw, _ = owner.communicate(timeout=5)
        self.assertEqual(owner.returncode, 0)
        pid = int(raw.strip())
        alive = True
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    fields = Path(f"/proc/{pid}/stat").read_text().split()
                    alive = fields[2] not in {"Z", "X"}
                except FileNotFoundError:
                    alive = False
                if not alive:
                    break
                time.sleep(0.02)
            self.assertFalse(
                alive,
                "original owner exit must not leave the isolated download running",
            )
        finally:
            if alive:
                os.kill(pid, fetch.signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
