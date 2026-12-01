"""The local release fallback: fixtures never invoke Docker, npm, curl or a cloud."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import local_release as release

SHA = "a" * 40
BASE = "b" * 40


class LocalReleaseTests(unittest.TestCase):
    def test_selections_are_the_ones_the_containers_job_packages(self):
        text = (release.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        found = release.selections()
        self.assertEqual(len(found), text.count("--migration-selection "))
        self.assertEqual(len(found), len(set(found)))

    def test_kind_follows_the_ci_rule_for_a_push_to_main(self):
        for chosen, expected in (
            ({"containers": True, "frontend": True}, "platform"),
            ({"containers": False, "frontend": True}, "frontend"),
        ):
            with (
                patch.object(
                    release.ci_changes, "git_changes", return_value=[("M", "x")]
                ),
                patch.object(release.ci_changes, "classify", return_value=chosen),
            ):
                self.assertEqual(release.release_kind(BASE, SHA), expected)
        with (
            patch.object(release.ci_changes, "git_changes", return_value=[]),
            patch.object(
                release.ci_changes,
                "classify",
                return_value={"containers": False, "frontend": False},
            ),
        ):
            with self.assertRaises(SystemExit):
                release.release_kind(BASE, SHA)

    def test_native_sources_must_be_the_bound_bytes(self):
        binding = json.loads(release.BINDING.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temporary:
            source, out = Path(temporary) / "source", Path(temporary) / "out"
            source.mkdir()
            out.mkdir()
            for name, item in binding["objects"].items():
                (source / name).write_bytes(
                    b"x" * item["size"]
                )  # right size, wrong bytes
            with self.assertRaises(SystemExit):
                release.retained(source, out)

    def test_build_refuses_a_commit_without_a_passing_local_ci_receipt(self):
        with (
            patch.object(release.local_ci, "git", side_effect=[SHA, ""]),
            patch.object(
                release.local_ci, "receipt_problem", return_value="no local CI receipt"
            ),
            patch.object(release.subprocess, "run") as run,
        ):
            with self.assertRaises(SystemExit) as refused:
                release.build(BASE, None)
        self.assertIn("no local CI receipt", str(refused.exception))
        run.assert_not_called()

    def test_recorder_lists_objects_instead_of_sending_them(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / "image.tar.gz").write_bytes(b"image")
            recorder = release.Recorder(out)
            with (out / "image.tar.gz").open("rb") as body:
                recorder.put_object(
                    Bucket="b",
                    Key="releases/x/image.tar.gz",
                    Body=body,
                    IfNoneMatch="*",
                )
            recorder.put_object(
                Bucket="b", Key="staging-candidates/x.json", Body=b"{}\n"
            )
            self.assertEqual(
                [item["key"] for item in recorder.objects],
                ["releases/x/image.tar.gz", "staging-candidates/x.json"],
            )
            self.assertEqual(
                recorder.objects[0]["sha256"], hashlib.sha256(b"image").hexdigest()
            )
            self.assertEqual(Path(recorder.objects[1]["file"]).read_bytes(), b"{}\n")

    def upload_fixture(
        self, out, *, content=b"bytes", planned=b"bytes", signatures=None
    ):
        artifact = out / "frontend.tar.gz"
        artifact.write_bytes(content)
        plan = {
            "objects": [
                {
                    "bucket": "bucket",
                    "key": "releases/x/frontend.tar.gz",
                    "file": str(artifact),
                    "size": len(planned),
                    "sha256": hashlib.sha256(planned).hexdigest(),
                },
                {
                    "bucket": "bucket",
                    "key": "staging-candidates/x.json",
                    "file": str(artifact),
                    "size": len(planned),
                    "sha256": hashlib.sha256(planned).hexdigest(),
                },
            ]
        }
        (out / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        signed = {
            "query": "X-Amz-Security-Token=secret",
            "signatures": signatures or {},
        }
        (out / "urls.json").write_text(json.dumps(signed), encoding="utf-8")
        return out / "plan.json", out / "urls.json"

    def test_upload_sends_only_signed_objects_create_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            files = self.upload_fixture(
                Path(temporary), signatures={"releases/x/frontend.tar.gz": "a" * 64}
            )
            with patch.object(release.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(release.upload(*files), 0)
        (command,), _ = run.call_args
        self.assertEqual(run.call_count, 1)
        self.assertIn("If-None-Match: *", command)
        self.assertIn("x-amz-server-side-encryption: AES256", command)
        self.assertEqual(
            command[-1],
            "https://bucket.s3.ap-southeast-1.amazonaws.com/releases/x/frontend.tar.gz"
            "?X-Amz-Security-Token=secret&X-Amz-Signature=" + "a" * 64,
        )

    def test_upload_refusals_never_print_the_url(self):
        key = "releases/x/frontend.tar.gz"
        cases = (
            {
                "content": b"new bytes",
                "signatures": {key: "a" * 64},
            },  # changed after the plan
            {"signatures": {"releases/other": "a" * 64}},  # not a planned object
            {"signatures": {key: "not-a-signature"}},
            {"signatures": {}},
        )
        for case in cases:
            with tempfile.TemporaryDirectory() as temporary:
                files = self.upload_fixture(Path(temporary), **case)
                with patch.object(release.subprocess, "run") as run:
                    with self.assertRaises(SystemExit) as refused:
                        release.upload(*files)
                run.assert_not_called()
                self.assertNotIn("secret", str(refused.exception))

    def test_a_failed_upload_reports_only_the_key_and_exit_code(self):
        with tempfile.TemporaryDirectory() as temporary:
            files = self.upload_fixture(
                Path(temporary), signatures={"staging-candidates/x.json": "b" * 64}
            )
            with patch.object(release.subprocess, "run") as run:
                run.return_value.returncode = 22
                run.return_value.stderr = "curl: (22) https://bucket/...secret"
                with self.assertRaises(SystemExit) as refused:
                    release.upload(*files)
        self.assertEqual(
            str(refused.exception),
            "staging-candidates/x.json: upload failed (curl exit 22)",
        )


if __name__ == "__main__":
    unittest.main()
