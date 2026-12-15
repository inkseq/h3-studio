"""A hosted submit whose answer was lost: found, never accepted, or still unknown.

Real WorkerRunner turns on a hosted slot against a fake vendor adapter, with a
real credit hold on the job. No network, no vendor, no paid call.
"""

import copy
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest import mock
import uuid

from sqlalchemy import Column, MetaData, String, Table, insert, select, update

from studio_platform import credits
from studio_platform import job_submission_reconcile as reconcile
from studio_platform.capabilities import compile_request
from studio_platform.control import WorkerControl, WorkerSpec
from studio_platform.credit_schema import entries, metadata
from studio_platform.identity_schema import admin_audit, users
from studio_platform.inference.protocol import Outcome, SubmissionUncertain
from studio_platform.providers.everyframe import EveryFrameBackend
from studio_platform.providers.hosted_models import (
    BACKEND,
    MODELS,
    POOL,
    PROVIDER,
    RECIPES,
)
from studio_platform.queue import TaskQueue
from studio_platform.repository import (
    LeaseLost,
    attempts,
    jobs,
    plans,
    request_hash,
)
from studio_platform.scheduling.rebind import rebind
from studio_platform.storage import LocalObjectStore
from studio_platform.worker import WorkerRunner
import test_credits
from test_platform_api import generation_request
from test_platform_repository import LedgerCase

TURBO = MODELS["h3-max-turbo"]
SLOT = "dbos-everyframe-test-0"
RENDER = "rnd_lost_answer_1"
COST = 38_000


class Vendor:
    """What the vendor holds. Every adapter instance (a restart) shares it."""

    def __init__(self, *, accepts, state="running", reachable=True):
        self.accepts, self.state, self.reachable = accepts, state, reachable
        self.posts, self.lookups, self.renders = [], 0, {}
        # The account our key reads and submits as; a rotation changes it.
        self.account = "everyframe:account-one"


class FakeHosted:
    """A hosted adapter whose submit answer is always lost.

    Unlike today's vendor adapter it can look a submission up by the attempt
    tag: the render if the vendor took it, `not_found` if it holds none, and
    `unknown` while the vendor cannot be read.
    """

    kind, enabled = BACKEND, True

    def __init__(self, vendor, slot_key="test-slot", during_lookup=None):
        self.vendor, self.slot_key = vendor, slot_key
        self.during_lookup = during_lookup
        self.cost_resolver = lambda job, task_id: COST

    def prepare(self, job, tag, store, heartbeat):
        return object()

    def submission_identity(self):
        return self.vendor.account

    def submit(self, prepared, tag):
        self.vendor.posts.append(tag)
        if self.vendor.accepts:
            self.vendor.renders[tag] = RENDER
        raise SubmissionUncertain("fake_render_unknown")

    def reconcile(self, tag, task_id=None):
        if task_id is not None:
            return self.poll(tag, task_id)
        self.vendor.lookups += 1
        if self.during_lookup is not None:
            self.during_lookup()
        if not self.vendor.reachable:
            return Outcome("unknown")
        found = self.vendor.renders.get(tag)
        return Outcome("not_found") if found is None else self.poll(tag, found)

    def poll(self, tag, task_id):
        if not self.vendor.reachable:
            return Outcome("unknown", task_id)
        return Outcome(self.vendor.state, task_id, actual_cost_microusd=COST)

    def cancel(self, tag, task_id):
        return False

    def fetch(self, job, tag, task_id, target_dir, heartbeat):
        raw = Path(target_dir) / "vendor.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=gray:size=832x480:rate=24:duration=5",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=mono",
                "-shortest",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(raw),
            ],
            check=True,
        )
        # The real adapter's own normalisation, so collection checks real media.
        return EveryFrameBackend(None, "/unused")._normalize(job, raw, Path(target_dir))

    def close(self):
        pass


class HostedSubmissionUnknownTests(LedgerCase):
    policy = test_credits.CreditTests.policy
    seed = test_credits.CreditTests.seed
    hold = test_credits.CreditTests.hold
    balance = test_credits.CreditTests.balance
    assert_invariants = test_credits.CreditTests.assert_invariants

    def setUp(self):
        super().setUp()
        users.create(self.repo.engine)
        admin_audit.create(self.repo.engine)
        metadata.create_all(self.repo.engine)
        version = Table(
            "alembic_version",
            MetaData(),
            Column("version_num", String(32), primary_key=True),
        )
        version.create(self.repo.engine)
        self.user_id = str(uuid.uuid4())
        with self.repo.transaction() as connection:
            connection.execute(insert(version).values(version_num="20261019_0004"))
            connection.execute(
                insert(users).values(
                    id=self.user_id,
                    tenant=self.scope.tenant_id,
                    owner=self.scope.owner_id,
                    role="user",
                    status="active",
                    display_name="fixture",
                    created_at=self.now,
                    updated_at=self.now,
                )
            )
        self.store = LocalObjectStore(Path(self.temp.name) / "objects")
        self.control = WorkerControl(self.repo)
        self.control.register(
            WorkerSpec(
                SLOT,
                POOL,
                PROVIDER,
                SLOT,
                (),
                RECIPES,
                TURBO.id,
                TURBO.configuration_id,
                BACKEND,
            )
        )
        self.control.mark_ready(SLOT, upstream_idle_confirmed=True)
        self.seed()
        self.job = self.hosted_job()

    def hosted_job(self):
        """A queued take with a 20-credit hold, moved to the hosted slot."""
        self.policy(False)
        value, _ = compile_request(generation_request(), lambda _: None)
        execution = {
            "pool": "own",
            "backend": "wangp-worker",
            "enabled": True,
            "expected_runtime_s": 60,
            "configuration_id": "v9",
        }
        plan = self.repo.create_plan(
            self.scope,
            copy.deepcopy(value),
            execution,
            expires_at=self.now + 1000,
            estimated_cost_microusd=100_000,
        )
        job = self.repo.create_job(
            self.scope,
            plan["id"],
            uuid.uuid4().hex,
            budget_account_ids=["owner-budget"],
            spending_actor="key:original-agent",
        )
        execution = {
            **execution,
            "credit_quote": {
                "version": 1,
                "enforced": True,
                "user_id": self.user_id,
                "credits": 20,
                "price_revision": "price-1",
                "tier": "standard",
            },
        }
        digest = request_hash(
            {
                "request_hash": plan["request_hash"],
                "plan_hash": request_hash(execution),
                "estimated_cost_microusd": plan["estimated_cost_microusd"],
            }
        )
        with self.repo.transaction() as connection:
            connection.execute(
                update(plans)
                .where(plans.c.id == plan["id"])
                .values(execution_plan=execution, plan_hash=request_hash(execution))
            )
            connection.execute(
                update(jobs)
                .where(jobs.c.id == job["id"])
                .values(execution_plan=execution, request_hash=digest)
            )
        self.policy(True)
        self.hold({**job, "execution_plan": execution, "request_hash": digest})
        with self.repo.transaction() as connection:
            self.assertTrue(
                rebind(self.repo, connection, self.row(job["id"]), TURBO.id, self.now)
            )
        return job["id"]

    def row(self, identity=None):
        with self.repo.engine.connect() as connection:
            return dict(
                connection.execute(
                    select(jobs).where(jobs.c.id == (identity or self.job))
                )
                .mappings()
                .one()
            )

    def attempt_rows(self):
        with self.repo.engine.connect() as connection:
            return [
                dict(item)
                for item in connection.execute(
                    select(attempts).where(attempts.c.job_id == self.job)
                ).mappings()
            ]

    def credit_kinds(self):
        with self.repo.engine.connect() as connection:
            return list(
                connection.execute(
                    select(entries.c.kind)
                    .where(
                        entries.c.reference_type == "job",
                        entries.c.reference_id == self.job,
                    )
                    .order_by(entries.c.created_at)
                ).scalars()
            )

    def money(self):
        account = self.balance()
        return account["balance"], account["held"]

    def turn(self, vendor, *, name="one", during_lookup=None):
        """One turn of a freshly started worker process on the hosted slot."""
        work = Path(self.temp.name) / ("worker-" + name)
        work.mkdir(exist_ok=True)
        return WorkerRunner(
            self.repo,
            self.store,
            work,
            backend=FakeHosted(vendor, during_lookup=during_lookup),
            control=self.control,
            retry_after_s=0,
            submission_guard=lambda _: True,
        ).run_once(SLOT, POOL)

    def lose_the_answer(self, vendor):
        self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        self.assertEqual(self.money(), (100, 20))
        self.assertEqual(len(vendor.posts), 1)

    def wait(self, seconds):
        self.now += seconds

    def test_a_render_the_vendor_took_is_attached_and_polled(self):
        vendor = Vendor(accepts=True)
        self.lose_the_answer(vendor)
        self.wait(31)
        self.assertEqual(self.turn(vendor)["state"], "running")
        (attempt,) = self.attempt_rows()
        self.assertEqual(
            (attempt["status"], attempt["upstream_task_id"]), ("running", RENDER)
        )
        # A restarted worker keeps polling the same render.
        self.wait(5)
        self.assertEqual(self.turn(vendor, name="restarted")["state"], "running")
        self.assertEqual((len(vendor.posts), vendor.lookups), (1, 1))
        self.assertEqual(self.credit_kinds(), ["hold"])
        self.assertEqual(self.money(), (100, 20))

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_a_finished_render_is_collected_and_charged_once(self):
        vendor = Vendor(accepts=True, state="succeeded")
        self.lose_the_answer(vendor)
        self.wait(31)
        self.assertEqual(self.turn(vendor)["state"], "succeeded")
        done = self.row()
        self.assertEqual((done["status"], done["error_code"]), ("succeeded", None))
        self.assertEqual(done["result"]["actual_cost_microusd"], COST)
        self.assertEqual(self.credit_kinds(), ["hold", "capture"])
        self.assertEqual(self.money(), (80, 0))
        for name in ("again", "and-again"):
            self.wait(600)
            self.assertEqual(self.turn(vendor, name=name)["state"], "idle")
        self.assertEqual(self.credit_kinds(), ["hold", "capture"])
        self.assertEqual(self.money(), (80, 0))
        self.assertEqual(len(vendor.posts), 1)
        self.assertEqual(len(self.attempt_rows()), 1)
        budget = self.repo.get_budget("owner-budget")
        self.assertEqual(
            (budget["reserved_microusd"], budget["spent_microusd"]), (0, COST)
        )
        self.assert_invariants()

    def test_a_submit_the_vendor_never_took_fails_and_releases_once(self):
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        # "Not found" before the bound proves nothing yet: it is recorded and
        # the hold stays.
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S - 1)
        self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        self.assertEqual(self.row()["error_code"], reconcile.NOT_FOUND)
        self.assertEqual(self.money(), (100, 20))
        self.wait(reconcile.RETRY_MAX_S)
        self.assertEqual(self.turn(vendor, name="restarted")["state"], "failed")
        failed = self.row()
        self.assertEqual(
            (failed["status"], failed["error_code"]),
            ("failed", reconcile.NEVER_ACCEPTED),
        )
        self.assertEqual(failed["result"]["actual_cost_microusd"], 0)
        (attempt,) = self.attempt_rows()
        self.assertEqual(
            (
                attempt["status"],
                attempt["upstream_stopped"],
                attempt["upstream_task_id"],
            ),
            ("failed", 1, None),
        )
        self.assertEqual(self.credit_kinds(), ["hold", "release"])
        self.assertEqual(self.money(), (100, 0))
        for name in ("again", "and-again"):
            self.wait(600)
            self.assertEqual(self.turn(vendor, name=name)["state"], "idle")
        self.assertEqual(self.credit_kinds(), ["hold", "release"])
        self.assertEqual(self.money(), (100, 0))
        self.assertEqual(self.repo.get_budget("owner-budget")["reserved_microusd"], 0)
        self.assertEqual(len(vendor.posts), 1)
        # The slot is free again for the next take.
        self.assertEqual(self.control.get(SLOT)["current_job_id"], None)
        self.assert_invariants()

    def test_an_unreadable_vendor_stays_unknown_backs_off_and_raises_a_signal(self):
        vendor = Vendor(accepts=True, reachable=False)
        self.lose_the_answer(vendor)
        delays = []
        with self.assertNoLogs(reconcile.logger, "ERROR"):
            while self.now - 1000 < reconcile.UNRESOLVED_ALERT_AFTER_S - 700:
                self.wait(1)
                self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
                delays.append(self.row()["not_before"] - self.now)
                self.wait(delays[-1])
        self.assertEqual(delays[0], reconcile.RETRY_MIN_S)
        self.assertEqual(delays, sorted(delays))
        self.assertEqual(delays[-1], reconcile.RETRY_MAX_S)
        # Far past every bound it is still unknown, still held, never re-posted.
        self.wait(6 * 3600)
        with self.assertLogs(reconcile.logger, "ERROR") as logged:
            self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            ["hosted_submission_unresolved"],
        )
        self.assertEqual(logged.records[0].job_id, self.job)
        self.assertEqual(self.row()["not_before"] - self.now, reconcile.RETRY_MAX_S)
        self.assertEqual(self.credit_kinds(), ["hold"])
        self.assertEqual(self.money(), (100, 20))
        self.assertEqual(len(vendor.posts), 1)
        # The vendor is readable again: the render it took all along is found
        # and attached. It is hours past the model's deadline by now, so the
        # existing deadline rule then moves the take on, keeping its charge.
        vendor.reachable = True
        self.wait(reconcile.RETRY_MAX_S)
        self.turn(vendor, name="restarted")
        (attempt,) = self.attempt_rows()
        self.assertEqual(
            (attempt["upstream_task_id"], attempt["actual_cost_microusd"]),
            (RENDER, COST),
        )
        self.assertEqual(self.row()["error_code"], "hosted_render_deadline")
        self.assertEqual(self.credit_kinds(), ["hold"])
        self.assertEqual(len(vendor.posts), 1)

    def test_one_not_found_answer_is_never_enough(self):
        vendor = Vendor(accepts=False, reachable=False)
        self.lose_the_answer(vendor)

        def answer(reachable, name):
            vendor.reachable = reachable
            self.wait(reconcile.RETRY_MAX_S)
            state = self.turn(vendor, name=name)["state"]
            return state, self.row()["error_code"]

        self.wait(2 * reconcile.NEVER_ACCEPTED_AFTER_S)
        unknown = ("submission_unknown", "submission_needs_reconciliation")
        missing = ("submission_unknown", reconcile.NOT_FOUND)
        with self.assertLogs(reconcile.logger, "ERROR") as logged:
            self.assertEqual(answer(False, "one"), unknown)
            # Well past the bound, yet the first "not found" only starts the
            # count, and an unreadable turn in between starts it again.
            self.assertEqual(answer(True, "two"), missing)
            self.assertEqual(answer(False, "three"), unknown)
            self.assertEqual(answer(True, "four"), missing)
            self.assertEqual(self.credit_kinds(), ["hold"])
            self.assertEqual(self.money(), (100, 20))
            self.assertEqual(answer(True, "five"), ("failed", reconcile.NEVER_ACCEPTED))
        # The first turn that left it unresolved after an hour said so, once.
        self.assertEqual([record.answer for record in logged.records], ["unknown"])
        self.assertEqual(self.credit_kinds(), ["hold", "release"])
        self.assertEqual(self.money(), (100, 0))
        self.assertEqual(len(vendor.posts), 1)

    def test_not_found_answers_before_the_bound_never_end_the_job(self):
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        answers = []
        # Answers well apart, but all before NEVER_ACCEPTED_AFTER_S.
        while self.now - 1000 + reconcile.RETRY_MAX_S < (
            reconcile.NEVER_ACCEPTED_AFTER_S
        ):
            self.wait(reconcile.RETRY_MAX_S)
            answers.append((self.turn(vendor)["state"], self.row()["error_code"]))
        self.assertGreaterEqual(len(answers), 2)
        self.assertEqual(
            set(answers), {("submission_unknown", reconcile.NOT_FOUND)}, answers
        )
        self.assertEqual(self.credit_kinds(), ["hold"])
        self.assertEqual(self.money(), (100, 20))
        self.wait(reconcile.RETRY_MAX_S)
        self.assertEqual(self.turn(vendor)["state"], "failed")
        self.assertEqual(self.credit_kinds(), ["hold", "release"])

    def nudge(self):
        """Make the job due now, as an operator retry would, whatever its delay."""
        with self.repo.transaction() as connection:
            connection.execute(
                update(jobs).where(jobs.c.id == self.job).values(not_before=self.now)
            )

    def test_two_not_found_answers_close_together_are_not_enough(self):
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S)
        self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        first = self.row()["result"][reconcile.NOTE]["not_found_at"]
        self.assertEqual(first, self.now)
        for _ in range(3):
            self.wait(199)
            self.nudge()
            self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
            self.assertEqual(self.row()["error_code"], reconcile.NOT_FOUND)
            self.assertEqual(
                self.row()["result"][reconcile.NOTE]["not_found_at"], first
            )
        self.assertEqual(self.credit_kinds(), ["hold"])
        self.wait(reconcile.NOT_FOUND_GAP_S - 3 * 199)
        self.nudge()
        self.assertEqual(self.turn(vendor)["state"], "failed")
        self.assertEqual(self.credit_kinds(), ["hold", "release"])

    def test_not_found_counts_only_from_the_account_that_submitted(self):
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        self.assertEqual(
            self.row()["result"][reconcile.NOTE]["identity"], "everyframe:account-one"
        )
        # The key was rotated to another account: its reads prove nothing.
        vendor.account = "everyframe:account-two"
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S)
        with self.assertLogs(reconcile.logger, "ERROR"):
            for name in ("one", "two", "three", "four"):
                self.wait(reconcile.RETRY_MAX_S)
                self.assertEqual(
                    self.turn(vendor, name=name)["state"], "submission_unknown"
                )
                self.assertEqual(
                    self.row()["error_code"], "submission_needs_reconciliation"
                )
        self.assertEqual(self.credit_kinds(), ["hold"])
        # The original account is back: two answers from it end the job.
        vendor.account = "everyframe:account-one"
        for state in ("submission_unknown", "failed"):
            self.wait(reconcile.RETRY_MAX_S)
            self.assertEqual(self.turn(vendor)["state"], state)
        self.assertEqual(self.credit_kinds(), ["hold", "release"])
        self.assertEqual(len(vendor.posts), 1)

    def test_a_lost_submit_without_a_known_account_never_ends_on_not_found(self):
        vendor = Vendor(accepts=False)
        with mock.patch.object(
            FakeHosted, "submission_identity", side_effect=OSError("no config")
        ):
            self.lose_the_answer(vendor)
        self.assertNotIn(reconcile.NOTE, self.row()["result"] or {})
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S)
        for _ in range(3):
            self.wait(reconcile.RETRY_MAX_S)
            self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        self.assertEqual(self.credit_kinds(), ["hold"])

    def test_the_bound_is_the_longest_hosted_deadline(self):
        self.assertEqual(
            reconcile.NEVER_ACCEPTED_AFTER_S,
            max(model.deadline_s for model in MODELS.values()),
        )
        self.assertGreaterEqual(reconcile.NEVER_ACCEPTED_AFTER_S, 1800)

    def test_the_vendor_account_fingerprint_hides_the_key(self):
        def identity(key):
            backend = EveryFrameBackend(None, "/unused")
            backend._config = mock.Mock(api_key=key)
            return backend.submission_identity()

        one, again, other = (
            identity("ef_key_one"),
            identity("ef_key_one"),
            identity("ef_key_two"),
        )
        self.assertEqual(one, again)
        self.assertNotEqual(one, other)
        self.assertNotIn("ef_key_one", one)
        self.assertRegex(one, r"^everyframe:[0-9a-f]{16}$")

    def test_the_internal_notes_are_never_shown_to_the_owner(self):
        from types import SimpleNamespace

        from studio_platform.generation_services import GenerationRead

        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S)
        self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        row = self.row()
        self.assertIn("not_found_at", row["result"][reconcile.NOTE])
        # This fixture's hand-made quote has no price breakdown; the view needs one.
        quote = {**row["execution_plan"]["credit_quote"], "breakdown": {}}
        row["execution_plan"] = {**row["execution_plan"], "credit_quote": quote}
        view = GenerationRead(
            self.repo, SimpleNamespace(tenant_id=row["tenant_id"])
        ).public_job(row, cancellation={})
        self.assertEqual(view["error_code"], reconcile.NOT_FOUND)
        self.assertNotIn(reconcile.NOTE, view["result"] or {})

    def test_the_new_answers_are_known_error_codes(self):
        from studio_platform import generation_diagnostics, telemetry

        for code in (reconcile.NOT_FOUND, reconcile.NEVER_ACCEPTED):
            self.assertIn(code, telemetry.ERROR_CODES)
            self.assertIn(code, generation_diagnostics._WORKER_CODES)

    def test_a_stale_worker_is_fenced_and_the_hold_is_released_once(self):
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S)
        self.assertEqual(self.turn(vendor)["state"], "submission_unknown")
        self.wait(reconcile.RETRY_MAX_S)
        second, writes = {}, []
        fail = TaskQueue.fail

        def counted(queue, lease, *args, **kwargs):
            try:
                result = fail(queue, lease, *args, **kwargs)
            except LeaseLost:
                writes.append("fenced")
                raise
            writes.append("failed")
            return result

        def overtaken():
            # The first worker stalls inside its lookup until its lease is gone;
            # a second process on the same slot then takes the job over.
            if not second:
                second["ran"] = True
                self.wait(901)
                second["result"] = self.turn(vendor, name="second")

        with mock.patch.object(TaskQueue, "fail", counted):
            # The first worker has two "not found" answers and tries to end the
            # job, but its lease is gone. The second starts the count again.
            first = self.turn(vendor, during_lookup=overtaken)
            self.assertEqual(first["state"], "lease_lost_reconcile_required")
            self.assertEqual(second["result"]["state"], "submission_unknown")
            self.assertEqual(writes, ["fenced"])
            self.assertEqual(self.row()["status"], "submission_unknown")
            self.assertEqual(self.credit_kinds(), ["hold"])
            self.assertEqual(self.money(), (100, 20))
            self.wait(reconcile.RETRY_MAX_S)
            self.assertEqual(self.turn(vendor, name="third")["state"], "failed")
        self.assertEqual(writes, ["fenced", "failed"])
        self.assertEqual(self.row()["error_code"], reconcile.NEVER_ACCEPTED)
        self.assertEqual(self.credit_kinds(), ["hold", "release"])
        self.assertEqual(self.money(), (100, 0))
        self.assertEqual(len(vendor.posts), 1)
        self.assertEqual(len(self.attempt_rows()), 1)
        self.assert_invariants()

    def test_a_cancelled_take_the_vendor_never_took_is_cancelled_and_released(self):
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        self.assertEqual(
            self.repo.request_cancel(self.scope, self.job)["status"], "cancel_requested"
        )
        self.wait(60)
        self.turn(vendor)
        self.assertEqual(self.row()["status"], "cancel_requested")
        self.assertEqual(self.money(), (100, 20))
        self.wait(reconcile.NEVER_ACCEPTED_AFTER_S)
        self.assertEqual(self.turn(vendor, name="restarted")["state"], "cancelled")
        self.assertEqual(self.credit_kinds(), ["hold", "release"])
        self.assertEqual(self.money(), (100, 0))
        self.assertEqual(len(vendor.posts), 1)

    def test_only_a_hosted_adapter_may_end_a_job_on_not_found(self):
        """Our own engines keep their fixed 30 s reconcile and never fail here."""
        vendor = Vendor(accepts=False)
        self.lose_the_answer(vendor)
        self.wait(10 * reconcile.NEVER_ACCEPTED_AFTER_S)
        backend = FakeHosted(vendor)
        backend.kind = "comfy-worker"
        runner = WorkerRunner(
            self.repo, self.store, Path(self.temp.name), backend=backend
        )
        claim = self.control.claim(SLOT, POOL, purpose="reconcile", lease_seconds=900)
        (attempt,) = self.attempt_rows()
        with self.assertNoLogs(reconcile.logger, "ERROR"):
            result = reconcile.unresolved(
                runner, claim.job, claim.lease, attempt, Outcome("not_found")
            )
        self.assertEqual(result["state"], "submission_unknown")
        self.assertEqual(self.row()["error_code"], "submission_needs_reconciliation")
        self.assertEqual(self.row()["not_before"] - self.now, 30)
        self.assertEqual(self.money(), (100, 20))


if __name__ == "__main__":
    unittest.main()
