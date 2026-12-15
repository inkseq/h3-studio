"""The usage alarm counts minutes as GitHub bills them and raises one issue."""

from datetime import datetime, timezone
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tools import ci_usage as usage


def job(seconds, labels=("ubuntu-24.04",), conclusion="success"):
    return {
        "started_at": "2026-12-15T08:00:00Z",
        "completed_at": f"2026-12-15T08:{seconds // 60:02d}:{seconds % 60:02d}Z",
        "labels": list(labels),
        "conclusion": conclusion,
    }


def run(event, branch):
    return {"id": 1, "event": event, "head_branch": branch}


class FakeGitHub:
    def __init__(self, runs, open_issues=()):
        self.rows, self.open_issues, self.calls = runs, list(open_issues), []

    def runs(self, since):
        self.since = since
        return iter(self.rows)

    def call(self, path, body=None):
        self.calls.append((path, body))
        if path.startswith("/issues?"):
            return self.open_issues
        return {"number": 77}

    raise_issue = usage.GitHub.raise_issue


class MinutesTests(unittest.TestCase):
    def test_a_job_rounds_up_and_macos_counts_ten_times(self):
        self.assertEqual(usage.job_minutes(job(61)), 2)
        self.assertEqual(usage.job_minutes(job(60)), 1)
        self.assertEqual(usage.job_minutes(job(61, labels=("macos-15",))), 20)
        self.assertEqual(usage.job_minutes(job(30, labels=("windows-2025",))), 2)

    def test_skipped_unfinished_and_unstarted_jobs_cost_nothing(self):
        self.assertEqual(usage.job_minutes(job(300, conclusion="skipped")), 0)
        self.assertEqual(usage.job_minutes({"started_at": None, "labels": []}), 0)
        running = job(300)
        running["completed_at"] = None
        self.assertEqual(usage.job_minutes(running), 0)

    def test_minutes_are_grouped_by_who_started_the_run(self):
        table, total = usage.summarise(
            [
                (run("pull_request", "renovate/wangp-runtime"), [job(600), job(600)]),
                (run("pull_request", "dependabot/pip/x"), [job(60)]),
                (run("pull_request", "claude/fix"), [job(120)]),
                (run("push", "main"), [job(1800)]),
                (run("schedule", "main"), [job(60)]),
                (run("workflow_dispatch", "main"), [job(60)]),
            ]
        )
        self.assertEqual(table["bot"], {"runs": 2, "minutes": 21})
        self.assertEqual(table["pull request"], {"runs": 1, "minutes": 2})
        self.assertEqual(table["main"], {"runs": 1, "minutes": 30})
        self.assertEqual(table["schedule"]["minutes"], 1)
        self.assertEqual(table["manual"]["minutes"], 1)
        self.assertEqual(total, 55)


class BudgetTests(unittest.TestCase):
    NOW = datetime(2026, 12, 16, 18, 20, tzinfo=timezone.utc)

    def check(self, github, *argv):
        with (
            redirect_stdout(io.StringIO()) as out,
            patch.dict(usage.os.environ, {}, clear=True),
        ):
            code = usage.main(list(argv), github=github, now=self.NOW)
        return code, out.getvalue()

    def test_under_the_budget_passes_and_writes_nothing(self):
        github = FakeGitHub([(run("push", "main"), [job(1800)])])
        code, text = self.check(github, "--budget", "30", "--issue")
        self.assertEqual(code, 0)
        self.assertIn("**30** of a budget of 30", text)
        self.assertEqual(github.calls, [])
        self.assertEqual(github.since.isoformat(), "2026-12-09T18:20:00+00:00")

    def test_over_the_budget_fails_and_opens_one_issue(self):
        github = FakeGitHub([(run("pull_request", "renovate/x"), [job(1860)])])
        code, text = self.check(github, "--budget", "30", "--issue")
        self.assertEqual(code, 1)
        self.assertIn("| bot | 1 | 31 |", text)
        path, body = github.calls[-1]
        self.assertEqual(path, "/issues")
        self.assertEqual(body["title"], usage.ISSUE_TITLE)
        self.assertEqual(body["labels"], ["workflow", "priority:P1"])

    def test_an_open_issue_gets_a_comment_not_a_second_issue(self):
        github = FakeGitHub(
            [(run("push", "main"), [job(1860)])],
            open_issues=[
                {"number": 5, "title": usage.ISSUE_TITLE, "pull_request": {}},
                {"number": 9, "title": usage.ISSUE_TITLE},
            ],
        )
        code, _ = self.check(github, "--budget", "30", "--issue")
        self.assertEqual(code, 1)
        self.assertEqual(github.calls[-1][0], "/issues/9/comments")

    def test_without_issue_the_alarm_only_fails(self):
        github = FakeGitHub([(run("push", "main"), [job(1860)])])
        code, _ = self.check(github, "--budget", "30")
        self.assertEqual(code, 1)
        self.assertEqual(github.calls, [])


if __name__ == "__main__":
    unittest.main()
