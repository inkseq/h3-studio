"""GitHub Actions runner minutes of the last days against a budget.

The organization was flagged on 2026-11-23 after a month of heavy free CI. Rules
that keep usage low live in the push hook and tools/ci_changes.py; this is the
alarm for the day one of them stops holding. It sums every job of every run in
the window from the jobs API (the approach of self-actuated/actions-usage and
austenstone/actions-usage), weights macOS and Windows as GitHub bills them, and
fails when the total is over the budget. With --issue it also opens one issue,
or comments on the open one.

    python tools/ci_usage.py --days 7 --budget 1500 [--issue]

It reads only run and job metadata of this repository and prints no token.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
import os
import urllib.request

API = "https://api.github.com"
ISSUE_TITLE = "Actions usage is over the weekly budget"
# Billing multipliers of GitHub-hosted runners.
WEIGHTS = (("macos", 10), ("windows", 2))


def parsed(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def job_minutes(job):
    """Weighted minutes of one job; GitHub rounds each job up to a whole minute."""
    if job.get("conclusion") == "skipped" or not job.get("started_at"):
        return 0
    if not job.get("completed_at"):
        return 0
    seconds = (parsed(job["completed_at"]) - parsed(job["started_at"])).total_seconds()
    if seconds <= 0:
        return 0
    labels = " ".join(job.get("labels") or ()).lower()
    weight = next((value for name, value in WEIGHTS if name in labels), 1)
    return math.ceil(seconds / 60) * weight


def group(run):
    """Who caused the run, so the report says where the minutes went."""
    branch = run.get("head_branch") or ""
    if branch.startswith(("renovate/", "dependabot/")):
        return "bot"
    return {"push": "main", "pull_request": "pull request", "schedule": "schedule"}.get(
        run.get("event"), "manual"
    )


def summarise(runs):
    """runs: [(run, [job, ...])] -> {group: {"runs": n, "minutes": m}} and the total."""
    table = {}
    for run, jobs in runs:
        row = table.setdefault(group(run), {"runs": 0, "minutes": 0})
        row["runs"] += 1
        row["minutes"] += sum(job_minutes(job) for job in jobs)
    return table, sum(row["minutes"] for row in table.values())


def report(table, total, days, budget):
    lines = [
        f"Actions runner minutes, last {days} days: **{total}** of a budget of {budget} "
        "(macOS counts 10x, Windows 2x).",
        "",
        "| Started by | Runs | Minutes |",
        "| --- | ---: | ---: |",
    ]
    for name, row in sorted(table.items(), key=lambda item: -item[1]["minutes"]):
        lines.append(f"| {name} | {row['runs']} | {row['minutes']} |")
    return "\n".join(lines) + "\n"


class GitHub:
    def __init__(self, repository, token):
        self.base = f"{API}/repos/{repository}"
        self.token = token

    def call(self, path, body=None):
        request = urllib.request.Request(
            path if path.startswith("https://") else self.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())

    def pages(self, path, key):
        for page in range(1, 51):
            rows = self.call(f"{path}&per_page=100&page={page}")[key]
            yield from rows
            if len(rows) < 100:
                return

    def runs(self, since):
        for run in self.pages(
            f"/actions/runs?created=>={since:%Y-%m-%dT%H:%M:%SZ}", "workflow_runs"
        ):
            yield (
                run,
                list(self.pages(f"/actions/runs/{run['id']}/jobs?filter=all", "jobs")),
            )

    def raise_issue(self, text):
        found = self.call("/issues?state=open&labels=workflow&per_page=100")
        for issue in found:
            if issue.get("title") == ISSUE_TITLE and "pull_request" not in issue:
                self.call(f"/issues/{issue['number']}/comments", {"body": text})
                return issue["number"]
        made = self.call(
            "/issues",
            {"title": ISSUE_TITLE, "body": text, "labels": ["workflow", "priority:P1"]},
        )
        return made["number"]


def main(argv=None, *, github=None, now=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--budget", type=int, default=1500)
    parser.add_argument("--issue", action="store_true")
    args = parser.parse_args(argv)
    github = github or GitHub(
        os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    )
    now = now or datetime.now(timezone.utc)
    table, total = summarise(github.runs(now - timedelta(days=args.days)))
    text = report(table, total, args.days, args.budget)
    print(text)
    if target := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(text)
    if total <= args.budget:
        return 0
    if args.issue:
        number = github.raise_issue(
            text + "\nFind what started the runs before merging anything else "
            "(`tools/ci_usage.py`, AGENTS.md: local CI first)."
        )
        print(f"over budget: issue {number}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
