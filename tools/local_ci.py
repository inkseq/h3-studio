"""Run the CI gates on this Linux/WSL machine instead of GitHub Actions.

The commands are the ones `.github/workflows/ci.yml` runs: `tools/ci_changes.py`
picks the gates from the diff against the base, `tools/ci_test_shards.py` runs
the Python and PostgreSQL suites, and PostgreSQL shards each get a throwaway
`postgres:17-alpine` container. Results go to `local-ci/<sha>.json`.

Not run here: the container image build, the macOS Keychain helper, the
advisory dependency audit (pass `--audit`) and everything after the `test`
gate (publication, deployment, journeys). The receipt lists them as skipped.

After a push, `--report SHA` posts the `local-ci` commit status for a clean,
complete, passing receipt (the pre-push hook does this in the background).
GitHub's pull request CI then skips the test gates for that head.

Usage, from the checkout root (normally through `tools/local_ci.sh`):
    python tools/local_ci.py [--base REF] [--full] [--jobs N] [--audit]
    python tools/local_ci.py --report SHA [--wait SECONDS]
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import ci_changes  # noqa: E402

PYTHON_SHARDS = 6
POSTGRES_SHARDS = 10
POSTGRES_IMAGE = "postgres:17-alpine"
DB = "sixnine_test"
# Synthetic throwaway database only, the same value as the CI service.
DB_PASSWORD = "sixnine-ci-test-only"
FRONTEND_TOOL_TESTS = (
    "test_web_snapshot test_frontend_release test_frontend_deploy "
    "test_release_contract test_platform_frontend"
).split()
NOT_LOCAL = ("containers", "macos-helper", "publish/deploy/journeys")


def git(*args):
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def changed(base):
    """Working tree against the base, untracked files included, like a PR diff."""
    rows = []
    for line in git("diff", "--no-renames", "--name-status", base).splitlines():
        status, path = line.split("\t", 1)
        rows.append((status[0], path))
    rows += [
        ("A", path)
        for path in git("ls-files", "--others", "--exclude-standard").splitlines()
        if path and not path.startswith("local-ci/")
    ]
    return rows


def plan(selection, *, base, python, audit=False):
    """Gate name -> list of (command, cwd, extra env) steps, in CI's terms."""
    slow = json.dumps(selection["slow_modules"], separators=(",", ":"))
    unit = [python, "-m", "unittest"]
    gates = {
        "changes": [(unit + ["test_ci_changes", "test_ci_test_shards"], None, {})],
        "secret-scan": [([python, "tools/secret_scan.py", "--base", base], None, {})],
    }
    if selection["python"]:
        gates["format+ratchet"] = [
            ([python, "-m", "ruff", "format", "--check"], None, {}),
            ([python, "tools/check_maintainability.py", "--base-ref", base], None, {}),
        ]
        for i in range(PYTHON_SHARDS):
            gates[f"python-{i}"] = [(shard(python, "python", i, PYTHON_SHARDS, slow), None, {})]
    if selection["postgres"]:
        for i in range(POSTGRES_SHARDS):
            gates[f"postgres-{i}"] = [
                (shard(python, "postgres", i, POSTGRES_SHARDS, slow), None, {"POSTGRES": "1"})
            ]
    if selection["frontend"]:
        web, npm = "inkseq-web", npm_path()
        out = str(Path(tempfile.gettempdir()) / "inkseq-local-ci-web-dist")
        gates["frontend"] = [
            (["node", "deploy/tls/check_node_trust.mjs"], None, {}),
            ([python, "tools/sync_web_source.py", "--verify-snapshot"], None, {}),
            ([npm, "ci", "--ignore-scripts"], web, {}),
            ([npm, "test"], web, {}),
            ([npm, "run", "build", "--", "--base", "/", "--outDir", out], web, {}),
        ]
    if selection["frontend_tools"]:
        gates["frontend-tools"] = [(unit + FRONTEND_TOOL_TESTS, None, {})]
    if audit and selection["python"]:
        gates["dependency-audit"] = [([python, "tools/audit_dependencies.py"], None, {})]
    return gates


def npm_path():
    """The npm beside the node in use. In WSL, PATH can find Windows npm first."""
    node = shutil.which("node")
    sibling = Path(os.path.realpath(node)).with_name("npm") if node else None
    return str(sibling) if sibling and sibling.exists() else "npm"


def shard(python, suite, index, count, slow):
    return [
        python, "tools/ci_test_shards.py", "--suite", suite,
        "--shard-index", str(index), "--shard-count", str(count), "--slow-modules", slow,
    ]


def base_env():
    # Never pass GIT_DIR/GIT_WORK_TREE on: fixture tests run git and would write
    # into the checkout under test (#no-git-dir lesson, 2026-11-08).
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PYTHONPATH"] = str(ROOT / "tests")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Postgres:
    """One throwaway PostgreSQL 17 container with CI's pg_dump/pg_restore wrappers."""

    dir = None

    def __enter__(self):
        # The port is free when asked and can be taken before docker binds it
        # (a test in another shard, another container), so a refused start is
        # tried again on a new port before the gate fails.
        for _ in range(3):
            self.port = free_port()
            self.name = f"inkseq-local-ci-pg-{os.getpid()}-{self.port}"
            started = subprocess.run(
                ["docker", "run", "-d", "--rm", "--name", self.name,
                 "-e", f"POSTGRES_DB={DB}", "-e", f"POSTGRES_USER={DB}",
                 "-e", f"POSTGRES_PASSWORD={DB_PASSWORD}",
                 "-p", f"127.0.0.1:{self.port}:5432", POSTGRES_IMAGE],
                capture_output=True, text=True,
            )
            if started.returncode == 0:
                break
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        else:
            raise RuntimeError(
                f"local PostgreSQL did not start: {started.stderr.strip()[-300:]}"
            )
        for _ in range(60):
            ready = subprocess.run(
                ["docker", "exec", self.name, "pg_isready", "-U", DB, "-d", DB],
                capture_output=True,
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("local PostgreSQL did not become ready")
        self.dir = tempfile.TemporaryDirectory(prefix="inkseq-local-ci-pg-")
        return self

    def env(self):
        folder = Path(self.dir.name)
        dump, restore = folder / "pg-dump", folder / "pg-restore"
        dump.write_text(DUMP_WRAPPER.replace("CONTAINER_ID", self.name))
        restore.write_text(RESTORE_WRAPPER.replace("CONTAINER_ID", self.name))
        dump.chmod(0o700)
        restore.chmod(0o700)
        return {
            "PLATFORM_TEST_DATABASE_URL": (
                f"postgresql+psycopg://{DB}:{DB_PASSWORD}@127.0.0.1:{self.port}/{DB}"
            ),
            "PLATFORM_TEST_PG_DUMP": str(dump),
            "PLATFORM_TEST_PG_RESTORE": str(restore),
            "INKSEQ_CI_DBOS_OBSERVATION_ADVISORY": "1",
        }

    def __exit__(self, *_):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        if self.dir:  # absent when the container never started
            self.dir.cleanup()


# Same behaviour as the wrappers ci.yml writes: the container's own PG17 client,
# connecting to its own loopback database.
DUMP_WRAPPER = '''#!/usr/bin/env python3
import os, subprocess, sys
arguments = sys.argv[1:]
outputs = [value[7:] for value in arguments if value.startswith("--file=")]
if len(outputs) != 1:
    raise SystemExit("One original dump output is required")
command = ["docker", "exec"]
for name in ("PGUSER", "PGPASSWORD", "PGDATABASE", "PGSSLMODE", "PGCONNECT_TIMEOUT", "PGAPPNAME"):
    if name in os.environ:
        command += ["--env", name]
command += ["--env", "PGHOST=127.0.0.1", "--env", "PGPORT=5432", "CONTAINER_ID", "pg_dump"]
command += [value for value in arguments if not value.startswith("--file=")]
descriptor = os.open(outputs[0], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(descriptor, "wb") as archive:
    subprocess.run(command, stdout=archive, check=True, timeout=590)
'''
RESTORE_WRAPPER = '''#!/usr/bin/env python3
import subprocess, sys
arguments = sys.argv[1:]
fixed = ["--data-only", "--table=platform_budget_reservations", "--file=-"]
if len(arguments) != 4 or arguments[:3] != fixed:
    raise SystemExit("Only the original reservation archive readback is allowed")
with open(arguments[3], "rb") as archive:
    subprocess.run(["docker", "exec", "-i", "CONTAINER_ID", "pg_restore", *fixed],
                   stdin=archive, check=True, timeout=30)
'''


def run_gate(name, steps, logs):
    log = logs / f"{name}.log"
    began = time.monotonic()
    ok = True
    with log.open("w", encoding="utf-8") as out:
        needs_db = any(extra.get("POSTGRES") for _, _, extra in steps)
        context = Postgres() if needs_db else None
        try:
            db = context.__enter__().env() if context else {}
            for command, cwd, extra in steps:
                env = {**base_env(), **db, **{k: v for k, v in extra.items() if k != "POSTGRES"}}
                out.write(f"$ {' '.join(command)}\n")
                out.flush()
                done = subprocess.run(
                    command, cwd=ROOT / cwd if cwd else ROOT, env=env,
                    stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                )
                if done.returncode:
                    out.write(f"exit {done.returncode}\n")
                    ok = False
                    break
        except Exception as exc:  # docker missing, port race: a failed gate, not a crash
            out.write(f"gate error: {type(exc).__name__}: {exc}\n")
            ok = False
        finally:
            if context:
                context.__exit__(None, None, None)
    seconds = round(time.monotonic() - began)
    print(f"{'PASS' if ok else 'FAIL'}  {name:<18} {seconds:>5}s", flush=True)
    if not ok:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        print("\n".join("      " + line for line in tail), flush=True)
    return {"gate": name, "ok": ok, "seconds": seconds, "log": str(log.relative_to(ROOT))}


def receipt_problem(sha, run=subprocess.run):
    """None when local CI passed this exact commit cleanly, else why not."""
    try:
        receipt = json.loads((ROOT / "local-ci" / f"{sha[:12]}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "no local CI receipt"
    if receipt.get("head") != sha or receipt.get("dirty") or receipt.get("only") or not receipt.get("passed"):
        return "local CI was not a clean, complete, passing run"
    # Gates were chosen from the diff against the base; a base off main
    # (e.g. --base HEAD) could have selected too little.
    full = (receipt.get("selection") or {}).get("category") == "full"
    on_main = run(["git", "merge-base", "--is-ancestor", str(receipt.get("base")), "origin/main"],
                  cwd=ROOT, capture_output=True).returncode == 0
    if not (full or on_main):
        return "local CI chose its gates against a base that is not on main"
    return None


def check(sha, run=subprocess.run):
    """For the pre-push hook: a commit that needs any gate needs a passing receipt."""
    sha = git("rev-parse", sha)
    # The pushed commit need not be checked out (git push origin other-branch).
    raw = subprocess.run(["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-status",
                          "-z", git("merge-base", "origin/main", sha), sha, "--"],
                         cwd=ROOT, check=True, capture_output=True).stdout
    rows = ci_changes.parse_diff(raw)
    selection = ci_changes.classify(rows) if rows else {gate: False for gate in ci_changes.GATES}
    if not any(selection[gate] for gate in ci_changes.GATES):
        return 0
    problem = receipt_problem(sha, run)
    if problem:
        print(f"local-ci: {sha[:12]}: {problem}. Run tools/local_ci.sh first "
              "(emergency only: git push --no-verify).")
        return 1
    return 0


def report(sha, wait, *, run=subprocess.run, sleep=time.sleep, clock=time.time):
    """Post the `local-ci` commit status for a clean, complete, passing receipt.

    GitHub's `changes` job then skips the test gates for that pull request head
    (tools/ci_changes.py). The commit must already be on GitHub, so this retries
    for up to `wait` seconds right after a push. Needs `gh` signed in with write
    access; posts nothing for a dirty, partial or failing run.
    """
    sha = git("rev-parse", sha)
    problem = receipt_problem(sha, run)
    if problem:
        print(f"local-ci report: {sha[:12]}: {problem}")
        return 1
    receipt = json.loads((ROOT / "local-ci" / f"{sha[:12]}.json").read_text(encoding="utf-8"))
    gates = len(receipt.get("results") or [])
    description = f"{gates} gates passed locally in {receipt.get('minutes')} min"
    command = ["gh", "api", "-X", "POST", f"repos/{ci_changes.REPOSITORY}/statuses/{sha}",
               "-f", "state=success", "-f", f"context={ci_changes.LOCAL_CI_CONTEXT}",
               "-f", f"description={description}"]
    deadline = clock() + wait
    while True:
        if run(command, capture_output=True).returncode == 0:
            print(f"local-ci report: {sha[:12]} {description}")
            return 0
        if clock() >= deadline:
            print(f"local-ci report: could not post the status for {sha[:12]}")
            return 1
        sleep(10)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", help="base ref; default merge-base with origin/main")
    parser.add_argument("--full", action="store_true", help="run every gate regardless of the diff")
    parser.add_argument("--jobs", type=int, default=3, help="gates at once (default 3)")
    parser.add_argument("--audit", action="store_true", help="also run the advisory dependency audit")
    parser.add_argument("--only", help="comma-separated gate names to run (e.g. python-2,frontend)")
    parser.add_argument("--report", metavar="SHA",
                        help="post the local-ci GitHub status for this pushed commit's receipt; runs nothing")
    parser.add_argument("--wait", type=int, default=0, help="with --report: seconds to retry until the push lands")
    parser.add_argument("--check", metavar="SHA",
                        help="exit 1 if this commit needs gates and has no passing receipt; runs nothing")
    args = parser.parse_args(argv)
    if args.check:
        return check(args.check)
    if args.report:
        return report(args.report, args.wait)

    head = git("rev-parse", "HEAD")
    base = args.base or git("merge-base", "origin/main", "HEAD")
    rows = changed(base)
    dirty = bool(git("status", "--porcelain"))
    if args.full:
        selection = ci_changes.selection({"full"}, reason="local --full")
    elif rows:
        selection = ci_changes.classify(rows)
    else:
        selection = ci_changes.selection(set(), reason="no changes against base")
    gates = plan(selection, base=base, python=sys.executable, audit=args.audit)
    if args.only:
        wanted = set(args.only.split(","))
        gates = {k: v for k, v in gates.items() if k in wanted}

    print(f"head {head[:12]}{' +uncommitted' if dirty else ''}  base {base[:12]}  "
          f"{len(rows)} changed files  category {selection['category']} ({selection['reason']})")
    print(f"gates: {', '.join(gates)}  |  not run locally: {', '.join(NOT_LOCAL)}", flush=True)

    out = ROOT / "local-ci"
    logs = out / "logs" / head[:12]
    logs.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(lambda item: run_gate(*item, logs), gates.items()))
    passed = all(r["ok"] for r in results)
    receipt = {
        "head": head, "dirty": dirty, "base": base, "only": args.only,
        "selection": selection, "results": results, "passed": passed,
        "not_run_locally": list(NOT_LOCAL),
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "minutes": round((time.time() - started) / 60, 1),
    }
    path = out / f"{head[:12]}{'-dirty' if dirty else ''}.json"
    path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    failed = [r["gate"] for r in results if not r["ok"]]
    print(f"\n{'ALL PASSED' if passed else 'FAILED: ' + ', '.join(failed)}"
          f"  ({receipt['minutes']} min)  receipt {path.relative_to(ROOT)}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
