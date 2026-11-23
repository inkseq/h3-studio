"""The one-off charge receipt pruning keeps every distinct inspection state."""

import contextlib
import io
import itertools
import json
import os
import random
import uuid
from unittest.mock import patch

from sqlalchemy import insert, select

from studio_platform import invoice_checks_retention as retention
from studio_platform.invoice_checks import INTERVAL, OPERATION
from studio_platform.repository import scaler_receipts
from test_platform_repository import LedgerCase


def facts(state, *, window_end=None):
    """Realistic receipt facts; `state` picks the subject result."""
    complete = state in ("cost-a", "cost-b")
    return {
        "schema_version": 1,
        "provider": "vastai",
        "provider_instance_id": "123",
        "reason_code": "provider_statement_not_final"
        if complete
        else "provider_charge_record_missing",
        "reported_cost_microusd": {"cost-a": 123_000, "cost-b": 456_000}.get(state),
        "complete": complete,
        "final_cost_confirmed": False,
        "statement_sha256": ("a" * 64) if complete else None,
        "window_start": 100 if complete else None,
        "window_end": window_end if complete else None,
    }


# Values equal under Python == but distinct as JSON must never merge.
TRICKY = (
    {"complete": True},
    {"complete": 1},
    {"complete": 1.0},
    {"complete": "1"},
    {"complete": None},
)


class RetentionTests(LedgerCase):
    def setUp(self):
        super().setUp()
        self.repo.configure_pool(
            "retention-test", max_instances=50, max_physical_gpus=50
        )

    def intent(self):
        from sqlalchemy import update

        from studio_platform.repository import instance_intents

        ident = self.repo.reserve_instance_intent(
            self.scope,
            "retention-test",
            uuid.uuid4().hex,
            reserved_cost_microusd=1,
            hard_deadline=self.now + 3600,
            budget_account_ids=("owner-budget",),
            dry_run=False,
            provider="vast",
        )["id"]
        # A stopped rental awaiting its invoice, as in production.
        with self.repo.transaction() as conn:
            conn.execute(
                update(instance_intents)
                .where(instance_intents.c.id == ident)
                .values(state="destroyed")
            )
        return ident

    def write(self, intent, values, *, operation=OPERATION, times=None):
        rows = []
        with self.repo.transaction() as conn:
            for index, value in enumerate(values):
                row = dict(
                    id=str(uuid.uuid4()),
                    intent_id=intent,
                    operation=operation,
                    observed_at=times[index] if times else 1000.0 + index * INTERVAL,
                    facts=value,
                )
                conn.execute(insert(scaler_receipts).values(**row))
                rows.append(row)
        return rows

    def table(self):
        with self.repo.engine.connect() as conn:
            return {
                r["id"]: dict(r)
                for r in conn.execute(select(scaler_receipts)).mappings()
            }

    @staticmethod
    def expected_survivors(rows):
        """Independent reference: first and last of each groupby run."""
        ordered = sorted(rows, key=lambda r: (r["observed_at"], r["id"]))
        keep = set()
        for _, group in itertools.groupby(
            ordered, key=lambda r: json.dumps(r["facts"], sort_keys=True)
        ):
            group = list(group)
            keep.update((group[0]["id"], group[-1]["id"]))
        return keep

    def test_random_histories_lose_no_state_and_rerun_is_a_no_op(self):
        rng = random.Random(1098)
        subjects, other = {}, []
        for _ in range(12):
            intent = self.intent()
            values, times = [], []
            for step in range(rng.randrange(0, 60)):
                pick = rng.random()
                if pick < 0.7 and values:
                    values.append(json.loads(json.dumps(values[-1])))
                elif pick < 0.8:
                    values.append(dict(rng.choice(TRICKY)))
                else:
                    state = rng.choice(["cost-a", "cost-b", "missing"])
                    end = rng.choice([500, 600])
                    values.append(facts(state, window_end=end))
                # Ties in observed_at fall back to id order.
                times.append(1000.0 + (step // rng.choice([1, 2])) * INTERVAL)
            subjects[intent] = self.write(intent, values, times=times)
            # Other receipt kinds for the same subject are never touched.
            other += self.write(intent, values[:3], operation="reconcile")
        original = self.table()

        dry = retention.prune(self.repo)
        self.assertEqual(self.table(), original)
        survivors = set().union(
            *(self.expected_survivors(rows) for rows in subjects.values())
        )
        receipts = sum(len(rows) for rows in subjects.values())
        self.assertEqual(dry["rows"], receipts)
        self.assertEqual(dry["duplicate_rows"], receipts - len(survivors))
        self.assertEqual(dry["deleted"], 0)
        self.assertGreater(dry["duplicate_rows"], 0)

        applied = retention.prune(self.repo, apply=True, batch=7)
        self.assertEqual(applied["deleted"], dry["duplicate_rows"])
        after = self.table()
        # Survivors are byte-for-byte the original rows; only duplicates went.
        for ident, row in after.items():
            self.assertEqual(row, original[ident])
        self.assertEqual(
            {i for i, r in after.items() if r["operation"] == OPERATION}, survivors
        )
        self.assertTrue({r["id"] for r in other} <= set(after))
        for intent, rows in subjects.items():
            kept = sorted(
                (
                    r
                    for r in after.values()
                    if r["intent_id"] == intent and r["operation"] == OPERATION
                ),
                key=lambda r: (r["observed_at"], r["id"]),
            )
            ordered = sorted(rows, key=lambda r: (r["observed_at"], r["id"]))
            # Same state sequence, first and last receipt of every run.
            self.assertEqual(retention.signature(kept), retention.signature(ordered))
            self.assertEqual(
                {json.dumps(r["facts"], sort_keys=True) for r in kept},
                {json.dumps(r["facts"], sort_keys=True) for r in rows},
            )
            if rows:
                self.assertEqual(kept[-1]["id"], ordered[-1]["id"])
                self.assertEqual(kept[0]["id"], ordered[0]["id"])

        again = retention.prune(self.repo, apply=True)
        self.assertEqual((again["duplicate_rows"], again["deleted"]), (0, 0))
        self.assertEqual(self.table(), after)

    def test_json_distinct_values_never_merge(self):
        intent = self.intent()
        values = [dict(v) for v in TRICKY for _ in range(3)]
        self.write(intent, values)
        result = retention.prune(self.repo, apply=True)
        self.assertEqual(result["states"], len(TRICKY))
        self.assertEqual(result["deleted"], len(TRICKY))
        kept = [r["facts"] for r in self.table().values()]
        self.assertEqual(len(kept), 2 * len(TRICKY))
        for value in TRICKY:
            self.assertEqual(sum(json.dumps(k) == json.dumps(value) for k in kept), 2)

    def test_statement_provenance_is_reported_but_never_deleted(self):
        intent = self.intent()
        values = [facts("cost-a", window_end=500 + i) for i in range(10)]
        self.write(intent, values)
        result = retention.prune(self.repo, apply=True)
        self.assertEqual(result["duplicate_rows"], 0)
        self.assertEqual(result["provenance_only_rows"], 8)
        self.assertEqual(len(self.table()), 10)

    def test_a_deletion_that_would_lose_a_run_rolls_back(self):
        intent = self.intent()
        self.write(intent, [facts("missing")] * 4 + [facts("cost-a", window_end=1)])
        original = self.table()

        def wrong(rows):
            return rows[:2]  # includes the first receipt of the first run

        with patch.object(retention, "interior", side_effect=wrong):
            with self.assertRaises(retention.RetentionError) as raised:
                retention.prune(self.repo, apply=True)
        self.assertEqual(str(raised.exception), "charge_receipt_retention_not_lossless")
        self.assertEqual(self.table(), original)

    def test_cli_is_dry_run_by_default_and_prints_only_closed_fields(self):
        intent = self.intent()
        self.write(intent, [facts("missing")] * 5)
        original = self.table()
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"SIXNINE_DATABASE_URL": self.url}),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(retention.main([]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["duplicate_rows"], 3)
        self.assertEqual(self.table(), original)
        self.assertNotIn(intent, out.getvalue())
        self.assertEqual(
            set(report),
            {
                "state",
                "operation",
                "mode",
                "subjects",
                "rows",
                "states",
                "duplicate_rows",
                "duplicate_facts_bytes",
                "provenance_only_rows",
                "deleted",
            },
        )
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"SIXNINE_DATABASE_URL": self.url}),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(retention.main(["--apply", "--batch", "1"]), 0)
        self.assertEqual(json.loads(out.getvalue())["deleted"], 3)
        self.assertEqual(len(self.table()), 2)
        out = io.StringIO()
        with (
            patch.dict(os.environ, {"SIXNINE_DATABASE_URL": self.url}),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(retention.main(["--batch", "0"]), 1)
        self.assertEqual(
            json.loads(out.getvalue()),
            {
                "state": "refused",
                "reason_code": "charge_receipt_retention_batch_invalid",
            },
        )

    def test_writer_output_is_already_pruned(self):
        """Change-only writes leave nothing for the one-off command."""
        from types import SimpleNamespace
        from unittest.mock import Mock

        from sqlalchemy import update

        from studio_platform.invoice_checks import (
            inspect_pending_invoices,
            read_vast_charges,
        )
        from studio_platform.operator_capacity import operator_commands, operator_nodes
        from studio_platform.repository import budget_reservations, instance_intents

        intent = self.intent()
        self.now = 1792329300.0
        with self.repo.transaction() as conn:
            conn.execute(
                update(instance_intents)
                .where(instance_intents.c.id == intent)
                .values(
                    state="destroyed", provider_instance_id="123", created_at=self.now
                )
            )
            conn.execute(
                update(budget_reservations)
                .where(budget_reservations.c.reference_id == intent)
                .values(state="invoice_pending")
            )
            conn.execute(
                insert(operator_commands).values(
                    id="cmd-1",
                    actor="test",
                    idempotency_key="cmd-1",
                    request_hash="a" * 64,
                    kind="start",
                    state="complete",
                    payload={},
                    created_at=self.now,
                    updated_at=self.now,
                )
            )
            conn.execute(
                insert(operator_nodes).values(
                    intent_id=intent,
                    command_id="cmd-1",
                    ordinal=0,
                    binding_id="retention-test",
                    binding_hash="b" * 64,
                    payload={
                        "tenant_id": self.scope.tenant_id,
                        "capacity_backend": "dstack-v1",
                        "dstack": {"backend": "vastai", "provider_instance_id": "123"},
                    },
                    desired_state="stopped",
                    runtime_state="stopped",
                    updated_at=self.now,
                )
            )
        amounts = [".1"]

        def read(start, end):
            row = {
                "source": "instance-123",
                "type": "instance",
                "amount": amounts[0],
                "start": start,
                "end": end,
            }
            return read_vast_charges(
                lambda *_: {
                    "success": True,
                    "count": 1,
                    "total": 1,
                    "next_token": None,
                    "results": [row],
                },
                start,
                end,
            )

        client = SimpleNamespace(vast_charges=Mock(side_effect=read))
        for amount in [".1"] * 5 + [".2"] * 5 + [".1"] * 5:
            amounts[0] = amount
            inspect_pending_invoices(self.repo, self.scope.tenant_id, client)
            self.now += INTERVAL
        self.assertEqual(len(self.table()), 6)
        result = retention.prune(self.repo, apply=True)
        self.assertEqual(result["states"], 6)  # provenance differs per pass
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["provenance_only_rows"], 0)
