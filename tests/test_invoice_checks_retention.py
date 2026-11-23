"""The one-off charge receipt pruning keeps every distinct inspection result."""

import contextlib
import io
import itertools
import json
import os
import random
import unittest
import uuid
from unittest.mock import patch

from sqlalchemy import insert, select, text, update

from studio_platform import invoice_checks_retention as retention
from studio_platform.invoice_checks import INTERVAL, OPERATION, PROVENANCE
from studio_platform.repository import instance_intents, scaler_receipts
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
        "statement_sha256": format(window_end, "064x") if complete else None,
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
# Non-object facts never join a run.
OPAQUE = ("text", [1, 2], 7)


def reference_key(row):
    """Independent of the module: result = facts without the three fields."""
    value = row["facts"]
    if not isinstance(value, dict):
        return ("opaque", row["id"])
    kept = {k: v for k, v in value.items() if k not in PROVENANCE}
    return ("result", json.dumps(kept, sort_keys=True))


def ordered(rows):
    return sorted(rows, key=lambda r: (r["observed_at"], r["id"]))


def reference_runs(rows):
    """[(result, first row, last row)] by itertools.groupby."""
    found = []
    for key, group in itertools.groupby(ordered(rows), key=reference_key):
        group = list(group)
        found.append((key, group[0], group[-1]))
    return found


def run_view(rows):
    return [
        (key, first["id"], first["facts"], last["id"], last["facts"])
        for key, first, last in reference_runs(rows)
    ]


class RetentionTests(LedgerCase):
    def setUp(self):
        super().setUp()
        self.repo.configure_pool(
            "retention-test", max_instances=50, max_physical_gpus=50
        )
        self.postgres = self.repo.engine.dialect.name == "postgresql"
        if self.postgres:
            # The adopted 008 lookup index; `--apply` refuses without it.
            with self.repo.transaction() as conn:
                conn.execute(
                    text(
                        "CREATE INDEX ix_scaler_intent_operation "
                        "ON platform_scaler_receipts (intent_id, operation)"
                    )
                )

    def intent(self):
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

    def history(self, rng):
        values, times = [], []
        for step in range(rng.randrange(0, 60)):
            pick = rng.random()
            last = values[-1] if values else None
            if pick < 0.4 and last is not None:
                values.append(json.loads(json.dumps(last)))
            elif pick < 0.7 and isinstance(last, dict) and last.get("window_end"):
                # Same result, new statement provenance: the common case.
                cost = last["reported_cost_microusd"]
                state = "cost-a" if cost == 123_000 else "cost-b"
                values.append(facts(state, window_end=1000 + step))
            elif pick < 0.78:
                values.append(dict(rng.choice(TRICKY)))
            elif pick < 0.82:
                values.append(rng.choice(OPAQUE))
            else:
                state = rng.choice(["cost-a", "cost-b", "missing"])
                values.append(facts(state, window_end=1000 + step))
            # Ties in observed_at fall back to id order.
            times.append(1000.0 + (step // rng.choice([1, 2])) * INTERVAL)
        return values, times

    def test_random_histories_keep_every_result_with_first_and_last_receipt(self):
        rng = random.Random(1098)
        subjects, other = {}, []
        for _ in range(12):
            intent = self.intent()
            values, times = self.history(rng)
            subjects[intent] = self.write(intent, values, times=times)
            # Other receipt kinds for the same subject are never touched.
            other += self.write(intent, values[:3], operation="reconcile")
        original = self.table()

        dry = retention.prune(self.repo)
        self.assertEqual(self.table(), original)
        survivors = {
            row["id"]
            for rows in subjects.values()
            for _, first, last in reference_runs(rows)
            for row in (first, last)
        }
        receipts = sum(len(rows) for rows in subjects.values())
        self.assertEqual(dry["rows"], receipts)
        self.assertEqual(dry["duplicate_rows"], receipts - len(survivors))
        self.assertEqual(dry["deleted"], 0)
        self.assertGreater(dry["provenance_only_rows"], 0)
        self.assertGreater(dry["duplicate_rows"], dry["provenance_only_rows"])

        applied = retention.prune(self.repo, apply=True, batch=7)
        self.assertEqual(applied["state"], "complete")
        self.assertEqual(applied["deleted"], dry["duplicate_rows"])
        after = self.table()
        # Survivors are byte-for-byte the original rows; only repeats went.
        for ident, row in after.items():
            self.assertEqual(row, original[ident])
        self.assertEqual(
            {i for i, r in after.items() if r["operation"] == OPERATION}, survivors
        )
        self.assertTrue({r["id"] for r in other} <= set(after))
        for intent, rows in subjects.items():
            kept = ordered(
                r
                for r in after.values()
                if r["intent_id"] == intent and r["operation"] == OPERATION
            )
            # Same results in the same order, each with its own first and last
            # receipt (own observed_at and provenance).
            self.assertEqual(run_view(kept), run_view(rows))
            if rows:
                newest = ordered(rows)[-1]["id"]
                self.assertEqual(kept[-1], original[newest])
                self.assertEqual(kept[0]["id"], ordered(rows)[0]["id"])

        again = retention.prune(self.repo, apply=True)
        self.assertEqual((again["duplicate_rows"], again["deleted"]), (0, 0))
        self.assertEqual(self.table(), after)

    def test_json_distinct_values_and_non_objects_never_merge(self):
        intent = self.intent()
        values = [dict(v) for v in TRICKY for _ in range(3)] + list(OPAQUE) * 2
        self.write(intent, values)
        result = retention.prune(self.repo, apply=True)
        self.assertEqual(result["states"], len(TRICKY) + 2 * len(OPAQUE))
        self.assertEqual(result["deleted"], len(TRICKY))
        self.assertEqual(result["provenance_only_rows"], 0)
        kept = [r["facts"] for r in self.table().values()]
        self.assertEqual(len(kept), 2 * len(TRICKY) + 2 * len(OPAQUE))
        for value in TRICKY + OPAQUE:
            self.assertEqual(sum(json.dumps(k) == json.dumps(value) for k in kept), 2)

    def test_same_result_with_new_provenance_keeps_first_and_last_read(self):
        intent = self.intent()
        rows = self.write(
            intent, [facts("cost-a", window_end=500 + i) for i in range(10)]
        )
        result = retention.prune(self.repo, apply=True)
        self.assertEqual(result["duplicate_rows"], 8)
        self.assertEqual(result["provenance_only_rows"], 8)
        self.assertEqual(result["deleted"], 8)
        kept = ordered(self.table().values())
        self.assertEqual([r["id"] for r in kept], [rows[0]["id"], rows[-1]["id"]])
        self.assertEqual([r["facts"]["window_end"] for r in kept], [500, 509])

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

    def test_receipt_appended_during_pruning_is_neither_checked_nor_lost(self):
        intent = self.intent()
        self.write(intent, [facts("missing")] * 6)
        read = retention._rows
        appended = dict(
            id=str(uuid.uuid4()),
            intent_id=intent,
            operation=OPERATION,
            observed_at=1_000_000.0,
            facts=facts("cost-b", window_end=7),
        )

        def concurrent(connection, subject, *, lock=False):
            rows = read(connection, subject, lock=lock)
            if lock:
                # The controller commits a new receipt after our locked read.
                if self.postgres:
                    with self.repo.engine.begin() as other:
                        other.execute(insert(scaler_receipts).values(**appended))
                else:
                    connection.execute(insert(scaler_receipts).values(**appended))
            return rows

        with patch.object(retention, "_rows", side_effect=concurrent):
            result = retention.prune(self.repo, apply=True)
        self.assertEqual((result["state"], result["deleted"]), ("complete", 4))
        kept = ordered(self.table().values())
        self.assertEqual(len(kept), 3)
        self.assertEqual(kept[-1], appended)

    @unittest.skipUnless(
        os.environ.get("PLATFORM_TEST_DATABASE_URL"), "PostgreSQL locking"
    )
    def test_locked_subject_is_skipped_as_busy_not_as_a_loss(self):
        busy, free = self.intent(), self.intent()
        self.write(busy, [facts("missing")] * 5)
        self.write(free, [facts("missing")] * 5)
        with self.repo.engine.connect() as holder:
            transaction = holder.begin()
            holder.execute(
                select(scaler_receipts.c.id)
                .where(scaler_receipts.c.intent_id == busy)
                .with_for_update()
            ).all()
            result = retention.prune(self.repo, apply=True)
            transaction.rollback()
        self.assertEqual(
            (result["state"], result["reason_code"], result["subjects_busy"]),
            ("retry", "charge_receipt_retention_subject_busy", 1),
        )
        self.assertEqual(result["deleted"], 3)
        again = retention.prune(self.repo, apply=True)
        self.assertEqual((again["state"], again["deleted"]), ("complete", 3))

    @unittest.skipUnless(
        os.environ.get("PLATFORM_TEST_DATABASE_URL"), "PostgreSQL catalog"
    )
    def test_apply_refuses_without_the_lookup_index(self):
        intent = self.intent()
        self.write(intent, [facts("missing")] * 5)
        with self.repo.transaction() as conn:
            conn.execute(text("DROP INDEX ix_scaler_intent_operation"))
        original = self.table()
        with self.assertRaises(retention.RetentionError) as raised:
            retention.prune(self.repo, apply=True)
        self.assertEqual(
            str(raised.exception), "charge_receipt_retention_lookup_index_missing"
        )
        dry = retention.prune(self.repo)
        self.assertEqual(
            (dry["lookup_index_present"], dry["duplicate_rows"]), (False, 3)
        )
        self.assertEqual(self.table(), original)
        # Any plain B-tree on the same columns is the adopted shape.
        with self.repo.transaction() as conn:
            conn.execute(
                text(
                    "CREATE INDEX receipts_by_subject "
                    "ON platform_scaler_receipts (intent_id, operation)"
                )
            )
        self.assertEqual(retention.prune(self.repo, apply=True)["deleted"], 3)

    def test_cli_is_dry_run_by_default_and_prints_only_closed_fields(self):
        intent = self.intent()
        self.write(intent, [facts("missing")] * 5)
        original = self.table()

        def cli(*argv):
            out = io.StringIO()
            with (
                patch.dict(os.environ, {"SIXNINE_DATABASE_URL": self.url}),
                contextlib.redirect_stdout(out),
            ):
                code = retention.main(list(argv))
            self.assertNotIn(intent, out.getvalue())
            return code, json.loads(out.getvalue())

        code, report = cli()
        self.assertEqual(
            (code, report["mode"], report["duplicate_rows"]), (0, "dry_run", 3)
        )
        self.assertEqual(self.table(), original)
        self.assertEqual(
            set(report),
            {
                "state",
                "operation",
                "mode",
                "lookup_index_present",
                "subjects",
                "subjects_busy",
                "rows",
                "states",
                "duplicate_rows",
                "duplicate_facts_bytes",
                "provenance_only_rows",
                "deleted",
            },
        )
        code, report = cli("--apply", "--batch", "1")
        self.assertEqual((code, report["deleted"]), (0, 3))
        self.assertEqual(len(self.table()), 2)
        self.assertEqual(
            cli("--batch", "0"),
            (
                1,
                {
                    "state": "refused",
                    "reason_code": "charge_receipt_retention_batch_invalid",
                },
            ),
        )
        self.write(intent, [facts("missing")] * 3, times=[9e6, 9e6 + 1, 9e6 + 2])
        with patch.object(retention, "_prune_subject", return_value=None):
            code, report = cli("--apply")
        self.assertEqual((code, report["state"]), (75, "retry"))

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
        self.assertEqual(result["states"], 3)  # .1, .2, .1: two rows each
        self.assertEqual(result["deleted"], 0)
        self.assertEqual(result["provenance_only_rows"], 0)
