"""Pure health projection; no provider, credential, database or rental effects."""

import copy
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import func, insert, select, update

from studio_platform.capacity_health import evaluate
from studio_platform.capacity_health import (
    check,
    record,
    snapshot,
    pending_reports,
    _event,
    queue_episode_ages,
    worker_unreachable,
)
from studio_platform.dstack_demand_policy import policy_key, read_runtime
from studio_platform.dstack_controller import DstackController
from studio_platform.operator_capacity import operator_nodes, operator_policy
from studio_platform.repository import outbox
from studio_platform.queue import TaskQueue
from studio_platform.telemetry import NullTelemetry
from studio_platform.error_monitoring import report_capacity_health, sanitized_event
from test_platform_repository import LedgerCase
import test_dstack_operator as operators
import test_dstack_controller as controllers


class CapacityHealthTests(unittest.TestCase):
    def setUp(self):
        self.node = {
            "intent_id": "a" * 32,
            "pool": "p",
            "provider": "vast",
            "provider_instance_id": "123",
            "desired_state": "running",
            "runtime_state": "ready",
            "payload": {
                "dstack": {
                    "apply_started": True,
                    "apply_started_at": 100,
                    "first_runtime_ready_at": 200,
                    "observed_at": 1000,
                    "profile_id": "profile",
                    "mode": "ref",
                    "model_id": "model",
                    "configuration_id": "config",
                    "manifest_digest": "digest",
                }
            },
        }
        self.job = {
            "id": "job",
            "status": "queued",
            "created_at": 100,
            "updated_at": 1000,
            "current_attempt_id": None,
            "request": {
                "deployment_profile_id": "profile",
                "request": {"mode": "ref", "model": "model"},
            },
            "execution_plan": {
                "pool": "p",
                "model_id": "model",
                "configuration_id": "config",
                "engine_manifest_digest": "digest",
            },
        }
        self.worker = {
            "id": "dstack-" + "a" * 32,
            "provider": "vast",
            "instance_id": "123",
            "state": "ready",
            "expires_at": 10**6,
            "current_job_id": None,
        }

    def evaluate(
        self, *, now=1000, nodes=None, jobs=None, attempts=(), workers=None, **kwargs
    ):
        return evaluate(
            nodes or [self.node],
            jobs or [self.job],
            attempts,
            [self.worker] if workers is None else workers,
            now=now,
            **kwargs,
        )

    def test_served_machine_without_a_live_worker_is_stopped_and_replaced(self):
        # #1140: after a deploy the dial-out worker never re-registered and the
        # paid machine sat idle with work queued.
        self.node["payload"]["dstack"].update(
            state="runtime_unconfirmed", observed_at=1
        )
        expired = {**self.worker, "expires_at": 50}
        retired = {**self.worker, "state": "retired", "expires_at": 20}
        for workers in ([], [expired], [retired]):
            with self.subTest(workers=workers):
                finding = self.evaluate(workers=workers)[0]
                self.assertEqual(
                    (finding["diagnosis"], finding["stop_replace"]),
                    ("worker_unreachable", True),
                )
        # A worker lost less than the grace window ago may still come back.
        recent = {**self.worker, "expires_at": 900}
        self.assertFalse(self.evaluate(workers=[recent])[0]["stop_replace"])
        # A live registration, or a fresh ready runtime, is not unreachable.
        finding = self.evaluate()[0]
        self.assertEqual(finding["diagnosis"], "dispatch_unobserved")
        self.assertFalse(finding["stop_replace"])
        # A ready runtime with no worker says nothing by itself (nobody may
        # have looked: the controller was down), and a busy one is working.
        binding = self.node["payload"]["dstack"]
        binding.update(state="ready", observed_at=990)
        self.assertFalse(self.evaluate(workers=[])[0]["stop_replace"])
        # #1321: the control plane has refused this ready machine's worker on
        # every pass since 300 and still does. Paid 23 minutes on staging.
        refused = {
            "worker_id": self.worker["id"],
            "reason_code": "worker_registration_refused",
            "registered": False,
            "observed_at": 990,
            "since": 300,
        }
        binding["registration_observation"] = refused
        for workers in ([], [retired], [expired]):
            with self.subTest(refused_with=workers):
                finding = self.evaluate(workers=workers)[0]
                self.assertEqual(
                    (finding["diagnosis"], finding["stop_replace"]),
                    ("worker_unreachable", True),
                )
        for change in (
            {"since": 401},  # Refused for less than the grace window.
            {"observed_at": 699},  # Nobody has tried for five minutes.
            {"since": None},
            {"reason_code": "global_capacity_exceeded"},  # Its own diagnosis.
            {"reason_code": None, "registered": True},  # Admitted since.
        ):
            with self.subTest(change=change):
                binding["registration_observation"] = {**refused, **change}
                self.assertFalse(worker_unreachable(binding, [], 1000))
                self.assertFalse(self.evaluate(workers=[])[0]["stop_replace"])
        binding["registration_observation"] = refused
        self.assertTrue(worker_unreachable(binding, [], 1000))
        # A worker that admits, or a runtime at work, is not lost whatever is
        # recorded.
        self.assertFalse(worker_unreachable(binding, [self.worker], 1000))
        binding.update(state="busy")
        self.assertFalse(worker_unreachable(binding, [], 1000))
        del binding["registration_observation"]
        # A machine that never became ready is the startup watchdog's case.
        self.node["payload"]["dstack"].update(
            state="runtime_unconfirmed", observed_at=1, first_runtime_ready_at=None
        )
        self.assertEqual(self.evaluate(workers=[]), [])

    def test_queue_age_uses_original_episode_not_refreshed_updated_at(self):
        findings = self.evaluate(now=2001, queue_ages={"job": 100})
        self.assertEqual(
            [row["code"] for row in findings if row["resource_id"] == "job"],
            ["capacity_queue_age"],
        )
        self.job["updated_at"] = 2001
        self.assertEqual(self.evaluate(now=2001, queue_ages={"job": 100}), findings)

    def test_registration_refusal_alerts_without_replacing_healthy_machine(self):
        self.node["payload"]["dstack"]["registration_observation"] = {
            "reason_code": "global_capacity_exceeded"
        }
        finding = self.evaluate()[0]
        self.assertEqual(
            (finding["code"], finding["diagnosis"], finding["stop_replace"]),
            ("capacity_paid_idle_queue", "registration_capacity", False),
        )

    def test_newly_queued_work_does_not_make_previously_idle_node_look_stalled(self):
        self.job["created_at"] = 950
        self.assertEqual(self.evaluate(now=1000), [])
        self.job["created_at"] = 100
        self.assertEqual(self.evaluate(now=1000, queue_ages={"job": 950}), [])

    def test_queued_deferred_attempts_without_submission_or_live_lease_do_not_hide_paid_idle(
        self,
    ):
        self.node["runtime_state"] = "runtime_unconfirmed"
        self.node["payload"]["dstack"].update(
            reason_code="dstack_runtime_not_observed", state="runtime_unconfirmed"
        )
        deferred = [
            {
                "id": "deferred-" + str(index),
                "job_id": "job",
                "worker_id": "dstack-" + "a" * 32,
                "status": "deferred",
                "submission_started_at": None,
                "upstream_task_id": None,
                "updated_at": 1000,
            }
            for index in range(9)
        ]
        self.job.update(
            current_attempt_id=deferred[-1]["id"],
            lease_worker_id=None,
            lease_expires_at=None,
        )
        finding = self.evaluate(attempts=deferred)[0]
        self.assertEqual(
            (finding["code"], finding["diagnosis"], finding["stop_replace"]),
            ("capacity_paid_idle_queue", "dispatch_unobserved", False),
        )
        self.job.update(
            status="claimed",
            lease_worker_id=deferred[-1]["worker_id"],
            lease_expires_at=1030,
        )
        queued = copy.deepcopy(self.job)
        queued.update(
            id="next-queued",
            status="queued",
            current_attempt_id=None,
            lease_worker_id=None,
            lease_expires_at=None,
        )
        self.assertEqual(self.evaluate(jobs=[self.job, queued], attempts=deferred), [])

    def test_only_fresh_positive_host_fault_requests_stop_and_replace(self):
        self.node["payload"]["dstack"]["reason_code"] = "runtime_process_exited"
        self.assertTrue(self.evaluate()[0]["stop_replace"])
        self.node["payload"]["dstack"]["observed_at"] = 1
        self.assertFalse(self.evaluate()[0]["stop_replace"])

    def test_active_attempt_and_incompatible_queue_never_become_idle_stop(self):
        active = {
            "id": "attempt",
            "job_id": "job",
            "worker_id": "dstack-" + "a" * 32,
            "status": "running",
            "submission_started_at": 300,
        }
        self.job.update(status="running", current_attempt_id="attempt")
        queued = copy.deepcopy(self.job)
        queued.update(id="other", status="queued", current_attempt_id=None)
        self.assertEqual(self.evaluate(jobs=[self.job, queued], attempts=[active]), [])
        self.job.update(status="queued", current_attempt_id=None)
        self.job["request"]["request"]["mode"] = "fl"
        self.assertEqual(self.evaluate(), [])

    def test_two_empty_start_stop_cycles_pause_only_current_enable_window(self):
        nodes = []
        for identity, started, ended in (("a" * 32, 100, 200), ("b" * 32, 300, 400)):
            node = copy.deepcopy(self.node)
            node.update(
                intent_id=identity, runtime_state="stopped", desired_state="stopped"
            )
            node["payload"]["dstack"].update(
                apply_started_at=started, first_stopped_at=ended
            )
            nodes.append(node)
        findings = self.evaluate(
            nodes=nodes, demand_enabled=True, demand_enabled_since=50
        )
        self.assertEqual(findings[0]["code"], "capacity_demand_start_loop")
        self.assertEqual(len(findings[0]["node_ids"]), 2)
        self.assertEqual(
            self.evaluate(nodes=nodes, demand_enabled=True, demand_enabled_since=250),
            [],
        )
        self.assertEqual(self.evaluate(nodes=nodes, demand_enabled=False), [])
        attempt = {
            "id": "attempt",
            "job_id": "job",
            "worker_id": "dstack-" + "a" * 32,
            "status": "succeeded",
            "submission_started_at": 150,
            "updated_at": 170,
        }
        self.assertEqual(
            self.evaluate(nodes=nodes, demand_enabled=True, attempts=[attempt]), []
        )

    def test_serverless_starts_stopped_while_queued_are_not_a_loop(self):
        # Review of #1329: a serverless job that never ran is recorded under
        # its own placeholder name (job-<id>, unbound-<run id>) so its removal
        # can be proven (#1328). That name is no allocation: two such stops
        # must not pause demand for the whole tenant as our own start loop.
        nodes = []
        for identity, started, ended, name in (
            ("a" * 32, 100, 200, "job-1"),
            ("b" * 32, 300, 400, "unbound-" + "c" * 8),
        ):
            node = copy.deepcopy(self.node)
            node.update(
                intent_id=identity,
                runtime_state="stopped",
                desired_state="stopped",
                provider_instance_id=name,
            )
            node["payload"]["dstack"].update(
                backend="runpod-serverless",
                provider_instance_id=name,
                apply_started_at=started,
                first_stopped_at=ended,
                first_runtime_ready_at=None,
            )
            nodes.append(node)
        loop = lambda: [  # noqa: E731
            f["code"]
            for f in self.evaluate(
                nodes=nodes, demand_enabled=True, demand_enabled_since=50
            )
        ]
        self.assertNotIn("capacity_demand_start_loop", loop())
        # A worker's own id is an allocation: the start failed on its lane,
        # which cools alone (scheduling.health), and is still no tenant loop.
        from studio_platform.scheduling.health import lane

        self.assertEqual([lane(node, 1000) for node in nodes], [None, None])
        for node, worker in zip(nodes, ("w1", "w2")):
            node["provider_instance_id"] = worker
            node["payload"]["dstack"]["provider_instance_id"] = worker
        self.assertEqual(
            [lane(node, 1000) for node in nodes], ["runpod-serverless"] * 2
        )
        self.assertNotIn("capacity_demand_start_loop", loop())

    def test_repeated_poll_and_single_original_cycle_cannot_create_loop(self):
        node = copy.deepcopy(self.node)
        node.update(runtime_state="stopped", desired_state="stopped")
        node["payload"]["dstack"]["first_stopped_at"] = 300
        self.assertEqual(self.evaluate(nodes=[node, node], demand_enabled=True), [])

    def test_health_sentry_event_is_closed_and_content_free(self):
        client = Mock()
        report_capacity_health(
            client,
            {
                "event_id": "00000000-0000-4000-8000-000000000000",
                "code": "capacity_queue_age",
                "diagnosis": "queue_age",
            },
        )
        event = client.capture_event.call_args.args[0]
        event.update(
            request={"cookie": "secret"},
            user={"email": "secret"},
            extra={"prompt": "secret"},
        )
        clean = sanitized_event(event)
        self.assertEqual(
            set(clean), {"platform", "level", "message", "event_id", "tags"}
        )
        self.assertNotIn("secret", str(clean))
        event["tags"]["diagnosis"] = ["malformed"]
        self.assertIsNone(sanitized_event(event))


class HealthLedgerTests(LedgerCase):
    def setUp(self):
        super().setUp()
        self.service = SimpleNamespace(
            repo=self.repo, settings=SimpleNamespace(tenant_id=self.scope.tenant_id)
        )

    def events(self, event_type):
        with self.repo.engine.connect() as connection:
            return list(
                connection.execute(
                    select(outbox).where(outbox.c.event_type == event_type)
                ).mappings()
            )

    def test_a_low_hosted_balance_alerts_once_and_again_when_hosted_stops(self):
        # #1319, 2026-11-20: the vendor balance reached 0.13 USD, hosted was
        # off on staging and production, and one log line was the only trace.
        from studio_platform.scheduling import rebind

        saved = dict(rebind._balance)
        self.addCleanup(
            lambda: (rebind._balance.clear(), rebind._balance.update(saved))
        )
        rebind._balance.clear()
        rebind._balance.update(usd=None, read_at=None)
        vendor = SimpleNamespace(everyframe_enabled=True)
        step = rebind.BALANCE_READ_SECONDS

        self.service.settings.everyframe_enabled = True

        def read(amount):
            self.now += step
            rebind.refresh_balance(vendor, self.now, reader=lambda _settings: amount)
            # The sweep's own read is not due again for four hours.
            return check(self.service, NullTelemetry())["new_alerts"]

        self.assertEqual(read(50.0), 0)
        self.assertEqual(read(6.0), 1)  # Under the warning level.
        self.assertEqual(read(5.0), 0)  # The same episode.
        self.assertEqual(read(0.13), 1)  # Hosted has stopped.
        self.assertEqual(read(0.13), 0)
        alerts = [
            row["payload"]
            for row in self.events("capacity.health_alert")
            if row["payload"]["code"] == "capacity_hosted_balance_low"
        ]
        self.assertEqual(
            [alert["diagnosis"] for alert in alerts],
            ["hosted_balance_low", "hosted_stopped"],
        )
        self.assertNotIn("0.13", str(alerts))  # No amount leaves the process.
        self.assertEqual(read(30.0), 0)
        self.assertIsNone(rebind.balance_alert(vendor))
        self.assertEqual(read(6.0), 1)  # A new episode after a top-up.
        # An unreadable balance neither raises nor clears an alert.
        self.now += step
        rebind.refresh_balance(vendor, self.now, reader=lambda _settings: None)
        self.assertEqual(rebind.balance_alert(vendor)[1], "hosted_balance_low")
        client = Mock()
        report_capacity_health(client, {**alerts[1], "event_id": alerts[1]["event_id"]})
        clean = sanitized_event(client.capture_event.call_args.args[0])
        self.assertEqual(
            clean["tags"],
            {"code": "capacity_hosted_balance_low", "diagnosis": "hosted_stopped"},
        )

    def test_an_endpoint_scaled_to_zero_alerts_once_for_each_lane(self):
        # #1369, 2026-12-12: RunPod had set every idle endpoint's workersMax to
        # 0, the production enhance endpoint included, and nothing said so.
        from studio_platform import enhance_backend
        from studio_platform.providers import runpod_endpoints as endpoints

        def clear():
            endpoints._endpoints.clear()
            endpoints._watched.clear()

        clear()
        self.addCleanup(clear)
        limits = {}
        lane = SimpleNamespace(
            config={"api_key": "lane-key", "endpoint_id": "lane1"},
            endpoint_limit=endpoints.workers_max,
        )
        self.service.settings.enhance_enabled = True
        self.service.settings.data_dir = "/data"
        self.service.capacity = SimpleNamespace(
            client=SimpleNamespace(lanes={"runpod-serverless": lane})
        )
        for target in (
            patch.object(
                enhance_backend,
                "load_config",
                lambda path: enhance_backend.Config("enhance-key", "enhance1", 970),
            ),
            patch.object(
                endpoints, "read_workers_max", lambda key, endpoint: limits[endpoint]
            ),
        ):
            target.start()
            self.addCleanup(target.stop)

        def sweep(enhance, generation):
            limits.update(enhance1=enhance, lane1=generation)
            self.now += endpoints.READ_SECONDS
            return check(self.service, NullTelemetry())["new_alerts"]

        self.assertEqual(sweep(3, 2), 0)
        self.assertEqual(sweep(0, 0), 2)  # Both in one sweep: one alert each.
        self.assertEqual(sweep(0, 0), 0)  # The same episodes.
        # An unreadable limit neither raises nor clears an alert.
        self.assertEqual(sweep(None, None), 0)
        self.assertEqual(
            [name for name, _ in endpoints.zero_lanes()], ["enhance", "generation"]
        )
        self.assertEqual(sweep(3, 0), 0)  # Enhance restored by an operator.
        self.assertEqual([name for name, _ in endpoints.zero_lanes()], ["generation"])
        self.assertEqual(sweep(0, 0), 1)  # A new episode for enhance only.
        alerts = [
            row["payload"]
            for row in self.events("capacity.health_alert")
            if row["payload"]["code"] == "capacity_serverless_endpoint_zero"
        ]
        self.assertEqual(
            [(alert["detail"], alert["diagnosis"]) for alert in alerts],
            [
                ("enhance", "endpoint_scaled_to_zero"),
                ("generation", "endpoint_scaled_to_zero"),
                ("enhance", "endpoint_scaled_to_zero"),
            ],
        )
        for private in ("enhance1", "lane1", "enhance-key", "lane-key"):
            self.assertNotIn(private, str(alerts))  # No id or key leaves.
        client = Mock()
        report_capacity_health(client, alerts[0])
        clean = sanitized_event(client.capture_event.call_args.args[0])
        self.assertEqual(
            clean["tags"],
            {
                "code": "capacity_serverless_endpoint_zero",
                "diagnosis": "endpoint_scaled_to_zero",
                "detail": "enhance",
            },
        )
        # A restarted controller forgets when an endpoint went to 0. One left
        # at 0 (staging parks its generation lane there) must not alert again
        # at every restart: the stored episode continues.
        clear()
        self.assertEqual(sweep(0, 0), 0)
        self.assertEqual(sweep(0, 0), 0)
        # Seen above 0 by the new process and back at 0: a new episode.
        self.assertEqual(sweep(3, 0), 0)
        self.assertEqual(sweep(0, 0), 1)
        # A lane that is no longer configured, or was built without the read,
        # is not watched: enhance switched off, the serverless lane unwired.
        self.service.settings.enhance_enabled = False
        lane.endpoint_limit = None
        self.assertEqual(sweep(0, 0), 0)
        self.assertEqual(endpoints.zero_lanes(), [])

    def test_queue_alert_is_deduplicated_without_mutating_job_or_hold(self):
        original = self.job()
        before = self.repo.get_job(self.scope, original["id"])
        budget = self.repo.get_budget("owner-budget")
        self.now += 1801
        self.assertEqual(check(self.service, NullTelemetry())["new_alerts"], 1)
        self.assertEqual(check(self.service, NullTelemetry())["new_alerts"], 0)
        self.assertEqual(len(self.events("capacity.health_alert")), 1)
        self.assertEqual(len(self.events("capacity.health_alert_reported")), 1)
        self.assertEqual(self.repo.get_job(self.scope, original["id"]), before)
        self.assertEqual(self.repo.get_budget("owner-budget"), budget)

    def test_repeated_real_claim_defer_does_not_reset_wait_but_submission_does(self):
        original = self.job()
        queue = TaskQueue(self.repo)
        for _ in range(9):
            self.now += 200
            claim = queue.claim(
                "fixture-worker", original["pool"], job_ids=[original["id"]]
            )
            self.assertIsNotNone(claim)
            self.now += 1
            queue.defer_unsubmitted(
                claim.lease, retry_after_s=1, error_code="worker_preparation_not_ready"
            )
        with self.repo.engine.connect() as connection:
            self.assertEqual(
                queue_episode_ages(connection, self.scope.tenant_id)[original["id"]],
                original["created_at"],
            )
        self.assertEqual(check(self.service, NullTelemetry())["new_alerts"], 1)
        self.now += 2
        claim = queue.claim(
            "fixture-worker", original["pool"], job_ids=[original["id"]]
        )
        queue.begin_submission(claim.lease)
        queue.record_submitted(claim.lease, "fixture-task")
        queue.reclaim_capacity(
            self.scope,
            original["id"],
            expected_attempt_id=claim.lease.attempt_id,
            expected_fence=claim.lease.fence,
            reason="capacity_owner_recovery",
            evidence_id="fixture-loss",
        )
        with self.repo.engine.connect() as connection:
            self.assertEqual(
                queue_episode_ages(connection, self.scope.tenant_id)[original["id"]],
                self.now,
            )
        self.assertEqual(check(self.service, NullTelemetry())["new_alerts"], 0)

    def test_paused_cancelled_and_running_history_resets_waiting_episode(self):
        originals = [
            (state, self.job(key="history-" + state))
            for state in ("paused", "cancelled", "running")
        ]
        with self.repo.engine.connect() as connection:
            sequence = (
                connection.execute(
                    select(func.max(outbox.c.job_event_seq))
                ).scalar_one()
                or 0
            )
        for state, original in originals:
            with self.subTest(state=state):
                self.now += 1000
                with self.repo.transaction() as connection:
                    for status, stamp in (
                        (state, self.now - 500),
                        ("queued", self.now),
                    ):
                        sequence += 1
                        connection.execute(
                            insert(outbox).values(
                                id=str(uuid.uuid4()),
                                event_type="job.fixture",
                                aggregate_id=original["id"],
                                job_event_seq=sequence,
                                payload={"public_state": {"status": status}},
                                created_at=stamp,
                            )
                        )
                with self.repo.engine.connect() as connection:
                    self.assertEqual(
                        queue_episode_ages(connection, self.scope.tenant_id)[
                            original["id"]
                        ],
                        self.now,
                    )

    def test_failed_export_remains_pending_until_same_event_is_accepted(self):
        self.job()
        self.now += 1801
        telemetry = Mock(enabled=True)
        telemetry.start.return_value.finish.side_effect = [None, 0.0]
        telemetry.force_flush.return_value = True
        reporter = Mock(return_value="accepted")
        check(self.service, telemetry, reporter)
        self.assertEqual(len(self.events("capacity.health_alert_reported")), 0)
        check(self.service, telemetry, reporter)
        self.assertEqual(len(self.events("capacity.health_alert")), 1)
        self.assertEqual(len(self.events("capacity.health_alert_reported")), 1)

    def test_hundred_alerts_share_one_flush_and_failed_flush_keeps_original_ids_pending(
        self,
    ):
        with self.repo.transaction() as connection:
            original_ids = {
                _event(
                    connection,
                    self.scope.tenant_id,
                    {
                        "version": 1,
                        "resource_id": str(uuid.uuid4()),
                        "code": "capacity_queue_age",
                        "diagnosis": "queue_age",
                    },
                    self.now,
                )["event_id"]
                for _ in range(100)
            }
        telemetry = Mock(enabled=True)
        telemetry.start.return_value.finish.return_value = 0.0
        telemetry.force_flush.side_effect = [False, True]
        reporter = Mock(return_value="accepted")
        pending_reports(self.service, telemetry, reporter)
        self.assertEqual(telemetry.force_flush.call_count, 1)
        self.assertEqual(len(self.events("capacity.health_alert_reported")), 0)
        pending_reports(self.service, telemetry, reporter)
        self.assertEqual(telemetry.force_flush.call_count, 2)
        acknowledgements = self.events("capacity.health_alert_reported")
        self.assertEqual(
            {row["payload"]["alert_event_id"] for row in acknowledgements}, original_ids
        )
        self.assertEqual(
            {call.args[0]["event_id"] for call in reporter.call_args_list}, original_ids
        )


class DemandLoopLedgerTests(LedgerCase):
    preview = operators.DstackOperatorTests.preview
    start = operators.DstackOperatorTests.start
    _queued_native = controllers.DstackControllerTests._queued_native

    def setUp(self):
        super().setUp()
        operators.DstackOperatorTests._setup_dstack(self)
        with self.repo.transaction() as connection:
            connection.execute(
                insert(operator_policy).values(
                    id=policy_key(self.scope.tenant_id),
                    version=1,
                    payload={"tenant_id": self.scope.tenant_id, "enabled": True},
                    actor="qa-admin",
                    updated_at=self.now - 1,
                )
            )
        # Work was already waiting when the machines became ready; without it
        # an idle ready machine is only a start overshoot (not a loop).
        self.waiting = self._queued_native("fl")
        self.now += 1
        for index in range(2):
            node = self.start(key="empty-cycle-" + str(index))["node_id"]
            self.now += 10
            with self.repo.transaction() as connection:
                row = (
                    connection.execute(
                        select(operator_nodes).where(operator_nodes.c.intent_id == node)
                    )
                    .mappings()
                    .one()
                )
                payload = copy.deepcopy(row["payload"])
                # Ready but never served: the loop the global pause still owns.
                # A start that never became ready only cools its lane (#931).
                payload["dstack"].update(
                    first_runtime_ready_at=self.now - 5,
                    first_stopped_at=self.now,
                    state="stopped",
                )
                connection.execute(
                    update(operator_nodes)
                    .where(operator_nodes.c.intent_id == node)
                    .values(
                        payload=payload,
                        desired_state="stopped",
                        runtime_state="stopped",
                    )
                )

    def test_loop_pauses_existing_policy_once_and_manual_enable_starts_new_window(self):
        result = check(self.service, NullTelemetry())
        self.assertTrue(result["demand_paused"])
        with self.repo.engine.connect() as connection:
            self.assertFalse(read_runtime(connection, self.scope.tenant_id)["enabled"])
        self.assertFalse(check(self.service, NullTelemetry())["demand_paused"])
        self.assertEqual(len(self.events()), 1)
        self.now += 1
        with self.repo.transaction() as connection:
            connection.execute(
                update(operator_policy)
                .where(operator_policy.c.id == policy_key(self.scope.tenant_id))
                .values(
                    version=3,
                    updated_at=self.now,
                    actor="qa-admin",
                    payload={"tenant_id": self.scope.tenant_id, "enabled": True},
                )
            )
        self.assertFalse(check(self.service, NullTelemetry())["demand_paused"])

    def events(self):
        with self.repo.engine.connect() as connection:
            return list(
                connection.execute(
                    select(outbox).where(outbox.c.event_type == "capacity.health_alert")
                ).mappings()
            )

    def test_second_stop_forces_pause_before_next_demand_decision_not_after_cadence(
        self,
    ):
        controller = DstackController(
            self.service, SimpleNamespace(readiness=Mock(), close=Mock())
        )
        controller._health_checked_at = self.now
        self.now += 1
        with self.repo.transaction() as connection:
            row = list(connection.execute(select(operator_nodes)).mappings())[-1]
            payload = copy.deepcopy(row["payload"])
            payload["dstack"]["first_stopped_at"] = self.now
            connection.execute(
                update(operator_nodes)
                .where(operator_nodes.c.intent_id == row["intent_id"])
                .values(payload=payload)
            )
        with patch.object(controller, "_refresh_pending_removal"):
            result = controller.tick()
        self.assertTrue(result["health_check"]["demand_paused"])
        with self.repo.engine.connect() as connection:
            self.assertFalse(read_runtime(connection, self.scope.tenant_id)["enabled"])


class RefusalCountTests(unittest.TestCase):
    def test_refusals_are_counted_by_reason_and_reset_on_read(self):
        from studio_platform.capacity_reasons import count, drain

        drain()
        count("claim", "worker_readiness_unconfirmed")
        count("claim", "worker_readiness_unconfirmed")
        count("defer", None)
        self.assertEqual(
            drain(),
            {"claim:worker_readiness_unconfirmed": 2, "defer:none": 1},
        )
        self.assertEqual(drain(), {})


class StartOvershootTests(unittest.TestCase):
    def test_ready_machine_that_idled_after_the_queue_drained_is_not_a_loop(self):
        nodes = []
        for identity, started in (("a" * 32, 100), ("b" * 32, 300)):
            nodes.append(
                {
                    "intent_id": identity,
                    "pool": "p",
                    "provider": "vast",
                    "provider_instance_id": "i-" + identity[:4],
                    "desired_state": "stopped",
                    "runtime_state": "stopped",
                    "payload": {
                        "dstack": {
                            "apply_started": True,
                            "apply_started_at": started,
                            "first_runtime_ready_at": started + 50,
                            "first_stopped_at": started + 100,
                            "profile_id": "profile",
                            "mode": "ref",
                            "model_id": "model",
                            "configuration_id": "config",
                            "manifest_digest": "digest",
                        }
                    },
                }
            )
        waiting = {
            "id": "job",
            "status": "queued",
            "created_at": 10,
            "updated_at": 10,
            "current_attempt_id": None,
            "request": {
                "deployment_profile_id": "profile",
                "request": {"mode": "ref", "model": "model"},
            },
            "execution_plan": {
                "pool": "p",
                "model_id": "model",
                "configuration_id": "config",
                "engine_manifest_digest": "digest",
            },
        }
        done = {**waiting, "status": "succeeded"}
        codes = lambda jobs: [
            f["code"]
            for f in evaluate(
                nodes,
                jobs,
                (),
                (),
                now=1000,
                demand_enabled=True,
                demand_enabled_since=50,
            )
        ]
        self.assertIn("capacity_demand_start_loop", codes([waiting]))
        self.assertNotIn("capacity_demand_start_loop", codes([done]))
