"""CI scope must fail closed; fixtures never invoke GitHub, Docker or a cloud."""

from pathlib import Path
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import ci_changes as ci


SHA = "a" * 40
BASE = "b" * 40
MAIN = "refs/heads/main"


class TestedInPullRequestTests(unittest.TestCase):
    TREE = "c" * 40

    def run_row(self, **changes):
        return {
            "path": ".github/workflows/ci.yml",
            "conclusion": "success",
            "head_repository": {"full_name": ci.REPOSITORY},
            "head_commit": {"tree_id": self.TREE},
            **changes,
        }

    def was_tested(self, rows):
        with patch.object(
            ci.subprocess, "check_output", return_value=(self.TREE + "\n").encode()
        ):
            return ci.tested_in_pull_request(
                Path("."), SHA, read_json=lambda path: {"workflow_runs": rows}
            )

    def test_only_a_passed_run_on_this_tree_in_this_repository_counts(self):
        self.assertTrue(self.was_tested([self.run_row()]))
        self.assertFalse(self.was_tested([]))
        self.assertFalse(
            self.was_tested([self.run_row(head_commit={"tree_id": "d" * 40})])
        )
        self.assertFalse(self.was_tested([self.run_row(conclusion="failure")]))
        self.assertFalse(
            self.was_tested([self.run_row(path=".github/workflows/x.yml")])
        )
        self.assertFalse(
            self.was_tested(
                [self.run_row(head_repository={"full_name": "fork/h3-studio"})]
            )
        )

    def test_any_doubt_runs_the_tests(self):
        def broken(_):
            raise ValueError("staging_baseline_unavailable")

        with patch.object(
            ci.subprocess, "check_output", return_value=(self.TREE + "\n").encode()
        ):
            self.assertFalse(
                ci.tested_in_pull_request(Path("."), SHA, read_json=broken)
            )
            self.assertFalse(
                ci.tested_in_pull_request(Path("."), SHA, read_json=lambda _: {})
            )

    def plan_main(self, tested):
        with (
            patch.object(
                ci, "git_changes", return_value=[("M", "studio_platform/worker.py")]
            ),
            patch.object(
                ci,
                "staging_platform_baseline",
                return_value={"commit": BASE, "run_id": 1, "run_attempt": 1},
            ),
            patch.object(ci, "tested_in_pull_request", return_value=tested),
        ):
            return ci.plan("push", {"before": BASE}, SHA, MAIN, Path("."))

    def test_main_skips_only_the_test_jobs_and_still_builds(self):
        result = self.plan_main(True)
        self.assertFalse(result["python"])
        self.assertFalse(result["postgres"])
        self.assertTrue(result["frontend"])
        self.assertTrue(result["containers"])
        self.assertEqual(result["action"], "stage-platform")

    def test_main_without_a_passed_pull_request_runs_everything(self):
        result = self.plan_main(False)
        self.assertTrue(result["python"])
        self.assertTrue(result["postgres"])
        self.assertNotIn("tested_in_pr", result)

    def plan_pull_request(self, tested, user_type="User", labels=()):
        event = {
            "pull_request": {
                "base": {"sha": BASE},
                "head": {"sha": "e" * 40},
                "user": {"type": user_type},
                "labels": [{"name": name} for name in labels],
            }
        }
        with (
            patch.object(
                ci, "git_changes", return_value=[("M", "studio_platform/worker.py")]
            ),
            patch.object(ci, "tested_in_pull_request") as reused,
            patch.object(ci, "tested_locally", return_value=tested) as local,
        ):
            result = ci.plan("pull_request", event, SHA, "refs/pull/1/merge", Path("."))
        reused.assert_not_called()
        return result, local

    def test_a_pull_request_skips_every_gate_once_local_ci_passed_its_head(self):
        result, local = self.plan_pull_request(True)
        self.assertFalse(any(result[gate] for gate in ci.GATES))
        self.assertTrue(result["tested_locally"])
        self.assertEqual(result["action"], "check")
        local.assert_called_once_with("e" * 40, wait=ci.LOCAL_CI_WAIT_SECONDS)

    def test_a_persons_pull_request_without_local_ci_fails_fast(self):
        with self.assertRaisesRegex(ValueError, "^local_ci_required"):
            self.plan_pull_request(False)
        with self.assertRaisesRegex(ValueError, "^local_ci_required"):
            self.plan_pull_request(False, labels=["when:before-launch"])

    def test_only_the_label_lets_github_run_the_tests(self):
        result, _ = self.plan_pull_request(False, labels=[ci.GITHUB_TESTS_LABEL])
        self.assertTrue(result["python"])
        self.assertTrue(result["containers"])
        self.assertNotIn("tested_locally", result)

    def test_a_bot_pull_request_runs_no_suite_without_the_label(self):
        with self.assertRaisesRegex(ValueError, "^local_ci_required"):
            self.plan_pull_request(False, user_type="Bot")
        result, local = self.plan_pull_request(
            False, user_type="Bot", labels=[ci.GITHUB_TESTS_LABEL]
        )
        self.assertTrue(result["python"])
        local.assert_called_once_with("e" * 40, wait=0)
        result, _ = self.plan_pull_request(True, user_type="Bot")
        self.assertFalse(any(result[gate] for gate in ci.GATES))

    def test_a_docs_only_pull_request_needs_no_local_ci(self):
        event = {"pull_request": {"base": {"sha": BASE}, "head": {"sha": "e" * 40}}}
        with (
            patch.object(ci, "git_changes", return_value=[("M", "README.md")]),
            patch.object(ci, "tested_locally") as local,
        ):
            result = ci.plan("pull_request", event, SHA, "refs/pull/1/merge", Path("."))
        self.assertEqual(result["category"], "docs")
        local.assert_not_called()

    def test_schedule_runs_everything_and_publishes_nothing(self):
        result = ci.plan("schedule", {}, SHA, MAIN, Path("."))
        self.assertEqual(result["reason"], "weekly-full-check")
        self.assertTrue(result["python"] and result["postgres"])
        self.assertEqual(result["action"], "check")


class LocalCiStatusTests(unittest.TestCase):
    HEAD = "e" * 40
    TREE = "c" * 40

    def status(self, sha=None, **row):
        return {
            "sha": sha or self.HEAD,
            "statuses": [{"context": "local-ci", "state": "success", **row}],
        }

    def test_only_a_successful_local_ci_status_on_this_commit_counts(self):
        def check(value):
            return ci.passed_locally(self.HEAD, read_json=lambda _: value)

        self.assertTrue(check(self.status()))
        self.assertFalse(check(self.status(state="pending")))
        self.assertFalse(check(self.status(context="ci/other")))
        self.assertFalse(check(self.status(sha="f" * 40)))
        self.assertFalse(check({"sha": self.HEAD, "statuses": []}))

    def test_waits_for_the_status_posted_after_the_push_then_gives_up(self):
        answers = [{"sha": self.HEAD, "statuses": []}, self.status()]
        sleeps = []
        self.assertTrue(
            ci.tested_locally(
                self.HEAD,
                wait=60,
                read_json=lambda _: answers.pop(0),
                sleep=sleeps.append,
            )
        )
        self.assertEqual(sleeps, [ci.LOCAL_CI_POLL_SECONDS])
        sleeps.clear()
        empty = {"sha": self.HEAD, "statuses": []}
        self.assertFalse(
            ci.tested_locally(
                self.HEAD, wait=30, read_json=lambda _: empty, sleep=sleeps.append
            )
        )
        self.assertEqual(sum(sleeps), 30)

    def test_any_doubt_or_bad_head_runs_the_tests(self):
        def broken(_):
            raise ValueError("staging_baseline_unavailable")

        self.assertFalse(ci.tested_locally(self.HEAD, read_json=broken))
        self.assertFalse(ci.tested_locally(None, read_json=lambda _: self.status()))
        self.assertFalse(ci.tested_locally("main", read_json=lambda _: self.status()))

    def answers(self, *, tree=None, repo=None, status=None):
        def read(path):
            if "/actions/runs" in path:
                return {"workflow_runs": []}
            if path.endswith("/pulls"):
                return [
                    {
                        "head": {
                            "sha": self.HEAD,
                            "repo": {"full_name": repo or ci.REPOSITORY},
                        }
                    }
                ]
            if "/git/commits/" in path:
                return {"tree": {"sha": tree or self.TREE}}
            return status or self.status()

        return read

    def merged(self, read):
        with patch.object(
            ci.subprocess, "check_output", return_value=(self.TREE + "\n").encode()
        ):
            return ci.tested_in_pull_request(Path("."), SHA, read_json=read)

    def test_main_reuses_local_ci_only_for_the_same_tree_in_this_repository(self):
        self.assertTrue(self.merged(self.answers()))
        self.assertFalse(self.merged(self.answers(tree="d" * 40)))
        self.assertFalse(self.merged(self.answers(repo="fork/h3-studio")))
        self.assertFalse(self.merged(self.answers(status=self.status(state="failure"))))

    def test_api_paths_stay_inside_this_repository(self):
        with patch.dict(
            ci.os.environ,
            {
                "GITHUB_REPOSITORY": ci.REPOSITORY,
                "GITHUB_TOKEN": "synthetic-runner-token",
            },
        ):
            for path in (
                "/repos/other/repo/commits/x/status",
                "/repos/inkseq/h3-studio/issues",
            ):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    ci.github_json(path)


class ChangeClassificationTests(unittest.TestCase):
    def assert_full(self, result):
        self.assertEqual(result["category"], "full")
        for gate in ("python", "postgres", "frontend", "containers"):
            self.assertTrue(result[gate], gate)
        self.assertTrue(result["macos_helper"])
        self.assertIsNone(result["slow_modules"])

    def test_only_explicit_document_modifications_skip_heavy_checks(self):
        result = ci.classify(
            [("M", "README.md"), ("M", "deploy/platform/RELEASE.zh-CN.md")]
        )
        self.assertEqual(result["category"], "docs")
        self.assertFalse(any(result[gate] for gate in ci.GATES))
        for path in ("new-guide.md", "skills/inkseq/SKILL.md", "tools/README.md"):
            with self.subTest(path=path):
                self.assert_full(ci.classify([("M", path)]))

    def test_reviewed_governance_modifications_are_docs_only(self):
        paths = (
            "AGENTS.md",
            "WORKFLOW.md",
            "docs/WORKFLOW.zh-CN.md",
            "docs/PROJECT-PLAN.md",
            "docs/CURRENT-BASELINE.md",
            "docs/GENERATION-CONTRACT.md",
            "docs/GENERATION-FOUNDATION-RESULT.md",
            "docs/PLANNING-INDEX.zh-CN.md",
            "docs/UNIFIED-BACKEND-API-PLAN.zh-CN.md",
            "docs/REUSE-AND-MIGRATION-DECISION.zh-CN.md",
        )
        # Release preparation imports DOCUMENTS as a dirty-source exemption.
        # Governance-only CI must not silently broaden that separate boundary.
        self.assertFalse(set(paths) & ci.DOCUMENTS)
        changes = [("M", path) for path in paths]
        result = ci.classify(changes)
        self.assertEqual(result["category"], "docs")
        self.assertFalse(any(result[gate] for gate in ci.GATES))
        for path in paths:
            self.assert_full(ci.classify([("T", path)]))

    def test_prose_additions_and_archives_do_not_run_runtime_suites(self):
        result = ci.classify(
            [
                ("D", "docs/old-guide.md"),
                ("A", "docs/archive/20261019/old-guide.md"),
                ("A", "docs/new-guide.md"),
            ]
        )
        self.assertEqual(result["category"], "docs")
        self.assertFalse(any(result[gate] for gate in ci.GATES))
        for path in (
            "docs/new-security.md",
            "docs/auth-policy.md",
            "docs/secrets.md",
            "skills/inkseq/SKILL.md",
            "tools/new-guide.md",
        ):
            self.assert_full(ci.classify([("A", path)]))
        self.assert_full(
            ci.classify(
                [
                    ("D", "studio_platform/auth.py"),
                    ("A", "docs/archive/removed-auth.md"),
                ]
            )
        )

    def test_governance_docs_cannot_hide_critical_changes(self):
        for path in (
            "studio_platform/auth.py",
            "studio_platform/settings.py",
            "studio_platform/queue.py",
            "studio_platform/on_demand_scaler.py",
            "tools/ci_changes.py",
            ".github/workflows/ci.yml",
            "workflow/project.json",
            ".gitignore",
            ".dockerignore",
            "skills/inkseq/SKILL.md",
            "new-policy.md",
        ):
            with self.subTest(path=path):
                self.assert_full(
                    ci.classify([("M", "AGENTS.md"), ("M", "WORKFLOW.md"), ("M", path)])
                )

    def test_docs_only_push_keeps_the_stable_test_aggregator(self):
        with (
            patch.object(
                ci,
                "git_changes",
                return_value=[("M", "AGENTS.md"), ("M", "WORKFLOW.md")],
            ),
            patch.object(
                ci,
                "staging_platform_baseline",
                return_value={"commit": BASE, "run_id": 1, "run_attempt": 1},
            ),
        ):
            result = ci.plan("push", {"before": BASE}, SHA, MAIN, Path("."))
        self.assertEqual(result["category"], "docs")
        self.assertEqual(result["action"], "check")
        self.assertFalse(any(result[gate] for gate in ci.GATES))

        # Without a YAML dependency, guard the small literal workflow contract:
        # no workflow-level paths filter may leave the required check pending,
        # and unselected heavy jobs still flow into the unconditional aggregator.
        workflow = (
            Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
        ).read_text(encoding="utf-8")
        triggers = workflow.split("\njobs:", 1)[0]
        self.assertNotRegex(triggers, r"(?m)^\s*paths(?:-ignore)?:")
        aggregate = workflow.split("\n  test:\n", 1)[1].split("\n  publish-aws:\n", 1)[
            0
        ]
        self.assertIn("if: always()", aggregate)
        self.assertIn(
            "needs: [changes, python, postgres, frontend, frontend-tools, containers]",
            aggregate,
        )
        self.assertIn(
            "expected = 'success' if selected == 'true' else 'skipped'", aggregate
        )

    def test_only_frontend_snapshot_can_use_frontend_gates(self):
        result = ci.classify(
            [
                ("M", "inkseq-web/src/Freestyle.jsx"),
                ("M", "inkseq-web/source-manifest.json"),
            ]
        )
        self.assertTrue(result["frontend"])
        self.assertTrue(result["frontend_tools"])
        for gate in ("python", "postgres", "containers"):
            self.assertFalse(result[gate], gate)
        for path in (
            "web/app.js",
            "other/src/App.jsx",
            "inkseq-web/start.sh",
            "inkseq-web/.env",
        ):
            self.assert_full(ci.classify([("M", path)]))

    def test_backend_changes_keep_full_python_database_and_image_checks(self):
        result = ci.classify([("M", "studio_platform/guided.py")])
        self.assertTrue(result["python"])
        self.assertTrue(result["postgres"])
        self.assertTrue(result["containers"])
        self.assertFalse(result["frontend"])
        self.assertFalse(result["macos_helper"])
        combined = ci.classify(
            [("M", "studio_platform/guided.py"), ("M", "inkseq-web/src/App.jsx")]
        )
        self.assertTrue(combined["frontend"])
        self.assertTrue(combined["python"])

    def test_slow_cpu_integration_selection_tracks_only_reviewed_dependencies(self):
        unrelated = ci.classify([("M", "studio_platform/agent_discovery.py")])
        self.assertEqual(unrelated["slow_modules"], [])
        media = ci.classify([("M", "studio_platform/render_backend.py")])
        self.assertIn("test_platform_render_backend", media["slow_modules"])
        self.assertIn("test_platform_render_subtitles", media["slow_modules"])
        self.assertNotIn("test_platform_backup_postgres", media["slow_modules"])
        for path in (
            "studio_platform/repository.py",
            "studio_platform/auth.py",
            "studio_platform/dstack_controller.py",
            "studio_platform/dbos_transport.py",
        ):
            self.assert_full(
                ci.classify([("M", "studio_platform/agent_discovery.py"), ("M", path)])
            )

    def test_native_keychain_gate_cannot_be_skipped_for_helper_or_unknown_changes(self):
        for path in (
            "skills/inkseq/scripts/connect.py",
            "test_agent_connect_macos_native.py",
            ".github/workflows/ci.yml",
            "new-security-code.py",
        ):
            self.assertTrue(ci.classify([("M", path)])["macos_helper"])
        for changes in (
            [("M", "README.md")],
            [("M", "inkseq-web/src/App.jsx")],
            [("M", "studio_platform/guided.py")],
        ):
            self.assertFalse(ci.classify(changes)["macos_helper"])
        workflow = (
            Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
        ).read_text(encoding="utf-8")
        block = workflow.split("\n  macos-helper:\n", 1)[1].split("\n  python:\n", 1)[0]
        self.assertIn("if: needs.changes.outputs.macos_helper == 'true'", block)
        self.assertIn("os: [macos-15, macos-15-intel]", block)
        self.assertIn("test_agent_connect_macos_native", block)
        self.assertIn('sys.platform == "darwin" or sys.exit', block)
        self.assertIn("persist-credentials: false", block)
        self.assertNotIn("secrets.", block)
        self.assertNotIn("pip install", block)

    def test_security_billing_provider_and_ci_changes_require_every_gate(self):
        for path in (
            "studio_platform/auth.py",
            "studio_platform/on_demand_scaler.py",
            "studio_platform/repository.py",
            "studio_platform/queue.py",
            "studio_platform/lium_provider.py",
            "studio_platform/unknown.py",
            "tools/ci_changes.py",
            ".github/workflows/ci.yml",
            "Dockerfile.platform",
            ".dockerignore",
            "requirements.lock.txt",
            "deploy/platform/release.py",
        ):
            with self.subTest(path=path):
                self.assert_full(ci.classify([("M", path)]))

    def test_added_removed_renamed_and_type_changed_safe_paths_still_require_full(self):
        for status in ("A", "D", "T", "U", "R100", "C100"):
            for path in ("inkseq-web/src/New.jsx", "tools/new-guide.md"):
                self.assert_full(ci.classify([(status, path)]))
        self.assert_full(ci.classify([("T", "README.md")]))
        self.assert_full(
            ci.classify(
                [("D", "studio_platform/auth.py"), ("A", "inkseq-web/src/Auth.jsx")]
            )
        )

    def test_unsafe_paths_never_reduce_verification(self):
        for path in (
            "inkseq-web/src/../../auth.py",
            "/inkseq-web/src/App.jsx",
            "inkseq-web\\src\\App.jsx",
            "inkseq-web/src//App.jsx",
            "inkseq-web/src/App.jsx\n",
            "C:/inkseq-web/src/App.jsx",
        ):
            self.assert_full(ci.classify([("M", path)]))

    def test_full_diff_is_not_truncated_at_github_path_filter_limit(self):
        raw = b"".join(f"M\0inkseq-web/src/View{n}.jsx\0".encode() for n in range(700))
        raw += b"M\0studio_platform/auth.py\0"
        changes = ci.parse_diff(raw)
        self.assertEqual(len(changes), 701)
        self.assert_full(ci.classify(changes))

    def test_nul_parser_rejects_partial_or_rename_records(self):
        self.assertEqual(ci.parse_diff(b"M\0README.md\0"), [("M", "README.md")])
        for raw in (
            b"M\0README.md",
            b"M\0",
            b"R100\0old\0new\0",
            b"M\0\0",
            b"M\0\xff\0",
        ):
            with self.assertRaises((ValueError, UnicodeError)):
                ci.parse_diff(raw)

    def test_git_unavailable_is_full_instead_of_empty_success(self):
        with patch.object(
            ci, "git_changes", side_effect=subprocess.CalledProcessError(1, "git")
        ):
            self.assert_full(ci.plan("push", {"before": BASE}, SHA, MAIN, Path(".")))
        with patch.object(
            ci, "git_changes", side_effect=ValueError("missing baseline")
        ):
            self.assert_full(ci.plan("pull_request", {}, SHA, MAIN, Path(".")))

    def test_pr_uses_tested_merge_sha_and_full_local_baseline(self):
        with patch.object(ci, "git_changes", return_value=[("M", "README.md")]) as read:
            result = ci.plan(
                "pull_request",
                {"pull_request": {"base": {"sha": BASE}}},
                SHA,
                "refs/pull/7/merge",
                Path("fixture"),
            )
        read.assert_called_once_with(Path("fixture"), BASE, SHA)
        self.assertEqual(result["category"], "docs")


class StagingBaselineTests(unittest.TestCase):
    def run_record(self, run_id=7, **changes):
        return dict(
            id=run_id,
            run_attempt=2,
            repository={"full_name": ci.REPOSITORY},
            path=ci.WORKFLOW_PATH,
            event="push",
            head_branch="main",
            head_sha=BASE,
            status="completed",
            conclusion="success",
            **changes,
        )

    def jobs(self, run_id=7, *, containers="success", deploy="success"):
        return {
            "total_count": 2,
            "jobs": [
                dict(
                    run_id=run_id,
                    head_sha=BASE,
                    run_attempt=2,
                    name=name,
                    status="completed",
                    conclusion=conclusion,
                )
                for name, conclusion in (
                    ("containers", containers),
                    ("deploy-staging-aws", deploy),
                )
            ],
        }

    def test_only_same_attempt_successful_platform_deploy_is_a_baseline(self):
        requested = []

        def read(path):
            requested.append(path)
            if "/workflows/" in path:
                return {"workflow_runs": [self.run_record(i) for i in (9, 8, 7)]}
            if "/runs/9/" in path:  # Green docs run, no deployment.
                return self.jobs(9, containers="skipped", deploy="skipped")
            if "/runs/8/" in path:  # Green frontend deployment, no platform.
                return self.jobs(8, containers="skipped")
            return self.jobs()

        with patch.object(ci, "git_ancestor") as ancestor:
            result = ci.staging_platform_baseline(Path("fixture"), SHA, read_json=read)
        self.assertEqual(result, {"commit": BASE, "run_id": 7, "run_attempt": 2})
        ancestor.assert_called_once_with(Path("fixture"), BASE, SHA)
        self.assertTrue(all("/attempts/2/jobs?" in p for p in requested[1:]))
        self.assertTrue(
            all(p.startswith("/repos/inkseq/h3-studio/actions/") for p in requested)
        )

    def test_cross_repository_workflow_and_job_identity_cannot_prove_a_deploy(self):
        cases = [
            ({"repository": {"full_name": "other/repo"}}, None),
            ({"path": ".github/workflows/other.yml"}, None),
            ({"head_branch": "feature"}, None),
            ({"event": "pull_request"}, None),
            ({"repository": None}, None),
            ({}, {"run_id": 8}),
            ({}, {"head_sha": SHA}),
            ({}, {"run_attempt": 1}),
            ({}, {"name": {}}),
        ]
        for run_change, job_change in cases:
            record = self.run_record()
            record.update(run_change)
            jobs = self.jobs()
            if job_change:
                jobs["jobs"][0].update(job_change)
            with (
                self.subTest(run=run_change, job=job_change),
                patch.object(ci, "git_ancestor") as ancestor,
                self.assertRaises(ValueError),
            ):
                ci.staging_platform_baseline(
                    Path("."),
                    SHA,
                    read_json=lambda path: (
                        {"workflow_runs": [record]} if "/workflows/" in path else jobs
                    ),
                )
            ancestor.assert_not_called()

    def test_failed_deploy_incomplete_jobs_and_bounded_history_are_not_success(self):
        for jobs in (
            self.jobs(deploy="failure"),
            self.jobs(deploy="cancelled"),
            dict(self.jobs(), total_count=101),
        ):
            with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                ci.staging_platform_baseline(
                    Path("."),
                    SHA,
                    read_json=lambda path: (
                        {"workflow_runs": [self.run_record()]}
                        if "/workflows/" in path
                        else jobs
                    ),
                )
        pages = []

        def read(path):
            if "/workflows/" in path:
                pages.append(path)
                return {
                    "workflow_runs": [
                        self.run_record(i + 1) for i in range(ci.RUNS_PER_PAGE)
                    ]
                }
            ident = int(path.split("/runs/", 1)[1].split("/", 1)[0])
            return self.jobs(ident, containers="skipped")

        with self.assertRaises(ValueError):
            ci.staging_platform_baseline(Path("."), SHA, read_json=read)
        self.assertEqual(len(pages), ci.MAX_RUN_PAGES)

    def test_runtime_from_cancelled_predecessor_forces_full_main_platform(self):
        with (
            patch.object(
                ci,
                "staging_platform_baseline",
                return_value={"commit": BASE, "run_id": 7, "run_attempt": 2},
            ),
            patch.object(
                ci,
                "git_changes",
                side_effect=[
                    [("M", "inkseq-web/src/App.jsx")],
                    [
                        ("M", "studio_platform/frontend.py"),
                        ("M", "inkseq-web/src/App.jsx"),
                    ],
                ],
            ) as read,
        ):
            result = ci.plan("push", {"before": "c" * 40}, SHA, MAIN, Path("."))
        self.assertEqual(result["action"], "stage-platform")
        self.assertEqual(result["reason"], "unshipped-platform-changes")
        self.assertTrue(
            all(result[g] for g in ("python", "postgres", "containers", "frontend"))
        )
        self.assertEqual(read.call_args_list[-1].args, (Path("."), BASE, SHA))
        self.assertEqual(result["staging_platform_baseline"]["run_attempt"], 2)

    def test_known_runtime_keeps_frontend_docs_fast_unknown_history_never_does(self):
        for changes, action in (
            ([("M", "README.md")], "check"),
            ([("M", "inkseq-web/src/App.jsx")], "stage-frontend"),
        ):
            with (
                self.subTest(changes=changes),
                patch.object(
                    ci,
                    "staging_platform_baseline",
                    return_value={"commit": BASE, "run_id": 7, "run_attempt": 2},
                ),
                patch.object(ci, "git_changes", return_value=changes),
            ):
                known = ci.plan("push", {"before": BASE}, SHA, MAIN, Path("."))
            self.assertEqual(known["action"], action)
            self.assertFalse(known["containers"])
            for error in (
                ValueError("missing"),
                OSError("unavailable"),
                subprocess.CalledProcessError(1, "git"),
            ):
                with (
                    patch.object(ci, "staging_platform_baseline", side_effect=error),
                    patch.object(ci, "git_changes", return_value=changes),
                ):
                    unknown = ci.plan("push", {"before": BASE}, SHA, MAIN, Path("."))
                self.assertEqual(unknown["action"], "stage-platform")
                self.assertTrue(unknown["macos_helper"])

    def test_pr_never_reads_deployment_history(self):
        with (
            patch.object(
                ci,
                "staging_platform_baseline",
                side_effect=AssertionError("no API on PR"),
            ) as read,
            patch.object(ci, "git_changes", return_value=[("M", "README.md")]),
        ):
            result = ci.plan(
                "pull_request",
                {"pull_request": {"base": {"sha": BASE}}},
                SHA,
                "refs/pull/1/merge",
                Path("."),
            )
        self.assertFalse(result["containers"])
        read.assert_not_called()

    def test_github_reader_does_not_follow_redirect_or_expose_token_errors(self):
        class Response(io.BytesIO):
            status = 200
            url = "https://api.github.com/repos/inkseq/h3-studio/actions/test"

        with (
            patch.dict(
                ci.os.environ,
                {
                    "GITHUB_REPOSITORY": ci.REPOSITORY,
                    "GITHUB_TOKEN": "synthetic-runner-token",
                },
            ),
            patch.object(ci.urllib.request, "build_opener") as opener,
        ):
            opener.return_value.open.return_value = Response(
                json.dumps({"jobs": []}).encode()
            )
            self.assertEqual(
                ci.github_json("/repos/inkseq/h3-studio/actions/test"), {"jobs": []}
            )
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, Response.url)
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 5)
            response = Response(b"{}")
            response.url = "https://other.invalid/"
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(ValueError, "^staging_baseline_unavailable$"):
                ci.github_json("/repos/inkseq/h3-studio/actions/test")
        with self.assertRaisesRegex(ValueError, "redirect_refused"):
            ci.NoRedirect().redirect_request(
                None, None, 302, "", {}, "https://other.invalid/"
            )

    def test_changes_job_has_actions_read_only_and_scoped_token(self):
        workflow = (
            Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
        ).read_text()
        changes = workflow.split("\n  changes:\n", 1)[1].split("\n  macos-helper:", 1)[
            0
        ]
        self.assertIn(
            "permissions: {contents: read, actions: read, statuses: read, pull-requests: read}",
            changes,
        )
        self.assertIn("GITHUB_TOKEN: ${{ github.token }}", changes)
        self.assertNotIn("id-token: write", changes)


class DispatchTests(unittest.TestCase):
    def test_native_retention_is_explicit_platform_prepare_only(self):
        values = {
            "retain_native_sources_run": "42",
            "retain_native_sources_commit": BASE,
            "retain_native_sources_index_sha256": "c" * 64,
        }
        self.assertEqual(
            ci.dispatch_action(
                dict(values, deploy="true", release_kind="platform"), MAIN
            ),
            "prepare-platform",
        )
        for change in (
            {},
            {"deploy": "true", "release_kind": "frontend"},
            {"approved_commit": SHA},
            {"approved_frontend_commit": SHA},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ci.dispatch_action(dict(values, **change), MAIN)
        for key in values:
            incomplete = dict(values, deploy="true", release_kind="platform")
            incomplete.pop(key)
            with self.subTest(missing=key), self.assertRaises(ValueError):
                ci.dispatch_action(incomplete, MAIN)

    def test_platform_preparation_is_always_full_and_not_deployment(self):
        result = ci.plan(
            "workflow_dispatch",
            {"inputs": {"deploy": "true", "release_kind": "platform"}},
            SHA,
            MAIN,
            Path("."),
        )
        self.assertEqual(result["action"], "prepare-platform")
        self.assertEqual(result["category"], "full")
        self.assertTrue(result["postgres"])

    def test_frontend_artifact_is_independent_of_python_pg_and_images(self):
        result = ci.plan(
            "workflow_dispatch",
            {"inputs": {"deploy": True, "release_kind": "frontend"}},
            SHA,
            MAIN,
            Path("."),
        )
        self.assertEqual(result["action"], "prepare-frontend")
        self.assertTrue(result["frontend"])
        self.assertTrue(result["frontend_tools"])
        for gate in ("python", "postgres", "containers"):
            self.assertFalse(result[gate], gate)

    def test_accepted_promotion_preserves_exact_commit_without_rebuilding(self):
        result = ci.plan(
            'workflow_dispatch',
            {'inputs': {'promote_commit': BASE}},
            SHA,
            MAIN,
            Path('.'),
        )
        self.assertEqual(result['action'], 'promote')
        self.assertFalse(any(result[gate] for gate in ci.GATES))
        for key in ('approved_commit', 'approved_frontend_commit'):
            with self.assertRaisesRegex(ValueError, 'staging_accepted'):
                ci.dispatch_action({key: BASE}, MAIN)

    def test_conflicting_inputs_invalid_refs_and_incomplete_hashes_fail(self):
        cases = [
            {"deploy": True, "approved_commit": SHA},
            {"approved_commit": SHA, "approved_frontend_commit": BASE},
            {"release_kind": "skip-everything"},
            {"deploy": 1},
            {"approved_commit": "main"},
            {"approved_frontend_commit": "a" * 39},
            {"resume_command": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
            {"approved_commit": SHA, "resume_command": "not-a-command-id"},
        ]
        for inputs in cases:
            with self.subTest(inputs=inputs), self.assertRaises(ValueError):
                ci.dispatch_action(inputs, MAIN)
        with self.assertRaises(ValueError):
            ci.dispatch_action({"deploy": True}, "refs/heads/topic")

    def test_push_cannot_smuggle_workflow_dispatch_inputs(self):
        with patch.object(
            ci, "git_changes", return_value=[("M", "studio_platform/auth.py")]
        ):
            result = ci.plan(
                "push",
                {
                    "before": BASE,
                    "inputs": {"deploy": True, "release_kind": "frontend"},
                },
                SHA,
                MAIN,
                Path("."),
            )
        self.assertEqual(result["action"], "stage-platform")
        self.assertTrue(result["postgres"])


class LocalGitDiffTests(unittest.TestCase):
    def setUp(self):
        # git exports GIT_DIR to hooks. A fixture repository that inherits it
        # commits into the caller's repository instead of its temporary one.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        patcher = patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_renaming_critical_file_cannot_hide_old_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return (
                    subprocess.check_output(
                        ["git", *args], cwd=root, stderr=subprocess.DEVNULL
                    )
                    .decode()
                    .strip()
                )

            git("init")
            git("config", "user.name", "Synthetic CI Test")
            git("config", "user.email", "ci@example.invalid")
            git("config", "commit.gpgsign", "false")
            hooks = root / "inert-hooks"
            hooks.mkdir()
            git("config", "core.hooksPath", str(hooks))
            (root / "studio_platform").mkdir()
            (root / "studio_platform/auth.py").write_text(
                "synthetic fixture\n", encoding="utf-8"
            )
            git("add", ".")
            git("commit", "-m", "fixture base")
            base = git("rev-parse", "HEAD")
            (root / "inkseq-web/src").mkdir(parents=True)
            git("mv", "studio_platform/auth.py", "inkseq-web/src/App.jsx")
            git("commit", "-m", "fixture rename")
            head = git("rev-parse", "HEAD")
            changes = ci.git_changes(root, base, head)
            self.assertIn(("D", "studio_platform/auth.py"), changes)
            self.assertIn(("A", "inkseq-web/src/App.jsx"), changes)
            self.assertTrue(ci.classify(changes)["postgres"])
            with self.assertRaises(ValueError):
                ci.git_changes(root, base, BASE)
            with self.assertRaises(ValueError):
                ci.git_changes(root, "0" * 40, head)


if __name__ == "__main__":
    unittest.main()
