"""One-off pruning of repeated provider charge inspections (#1098).

Before change-only writes, every check interval appended a new
`provider_charges_inspected` receipt even when nothing had changed. Per subject
(instance intent), in (observed_at, id) order, a run is a maximal sequence of
receipts with the same result: all facts except the statement provenance
(`window_start`, `window_end`, `statement_sha256`), compared as canonical
JSON. Receipts whose facts are not a JSON object never join a run.

This command deletes only receipts strictly inside a run, which leaves exactly
the shape the change-only writer produces. Every distinct result survives, in
order, with its first observation and its last observation, each with its own
provenance, byte for byte; the newest receipt is never touched. What goes is
intermediate check times and the provenance of those intermediate reads.
Removing interior rows never moves a run boundary, so a rerun plans only what
is left and a finished table plans nothing.

Dry run by default. `--apply` deletes at most `--batch` rows per transaction.
Each transaction locks the subject's receipts, deletes, re-reads the locked
rows and commits only if the run sequence is unchanged; receipts the controller
appends meanwhile are not part of the check. A subject whose lock or statement
times out is skipped and counted; rerun later (exit code 75).

On PostgreSQL `--apply` refuses unless a valid, ready, plain B-tree index on
(intent_id, operation), such as `ix_scaler_intent_operation` from revision
20261026_0008, exists: without it every per-subject read scans the table and
would hit the statement timeout while holding the controller's receipt writes.
Adopt it first under docs/LOOKUP-INDEXES.md.

Output is closed identifiers and counts only; no receipt ids, intents or
facts. No provider, ledger or schema writes.

    python -m studio_platform.invoice_checks_retention            # dry run
    python -m studio_platform.invoice_checks_retention --apply
"""

from __future__ import annotations

import argparse
import json
import re

from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from .invoice_checks import OPERATION, result_key
from .repository import Repository, scaler_receipts

SUBJECT_PAGE = 200
MAX_BATCH = 5000
# lock_not_available, query_canceled (statement_timeout): retry later.
BUSY_SQLSTATES = frozenset({"55P03", "57014"})
INDEX_SHAPE = re.compile(
    r"CREATE INDEX \S+ ON \S+ USING btree \(intent_id, operation\)", re.ASCII
)


class RetentionError(Exception):
    """Closed diagnostic code only."""


def canonical(facts):
    """Exact comparison text: keys sorted; true/1 and 1/1.0 stay distinct."""
    return json.dumps(facts, sort_keys=True, separators=(",", ":"))


def run_key(row):
    """Same key means same result; a non-object receipt is its own run."""
    key = result_key(row["facts"])
    return ("result", key) if key is not None else ("opaque", row["id"])


def runs(rows):
    """[(key, first row, last row)] for rows in (observed_at, id) order."""
    found = []
    for row in rows:
        key = run_key(row)
        if found and found[-1][0] == key:
            found[-1][2] = row
        else:
            found.append([key, row, row])
    return [(key, first, last) for key, first, last in found]


def signature(rows):
    """What must survive: each run's result, first and last receipt verbatim."""
    return [
        (
            key,
            first["id"],
            first["observed_at"],
            canonical(first["facts"]),
            last["id"],
            last["observed_at"],
            canonical(last["facts"]),
        )
        for key, first, last in runs(rows)
    ]


def interior(rows):
    """Receipts whose predecessor and successor hold the same result."""
    keys = [run_key(row) for row in rows]
    return [
        rows[i]
        for i in range(1, len(rows) - 1)
        if keys[i - 1] == keys[i] == keys[i + 1]
    ]


def provenance_only(rows):
    """Interior receipts that are not exact copies of both neighbours."""
    keys = [run_key(row) for row in rows]
    texts = [canonical(row["facts"]) for row in rows]
    return sum(
        1
        for i in range(1, len(rows) - 1)
        if keys[i - 1] == keys[i] == keys[i + 1]
        and not texts[i - 1] == texts[i] == texts[i + 1]
    )


def lookup_index_present(connection):
    if connection.dialect.name != "postgresql":
        return True
    # Only usable indexes: a failed or unfinished build is valid=false/ready=false.
    definitions = connection.execute(
        text(
            "SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i "
            "JOIN pg_class t ON t.oid = i.indrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = current_schema() "
            "AND t.relname = 'platform_scaler_receipts' "
            "AND i.indisvalid AND i.indisready"
        )
    ).scalars()
    return any(INDEX_SHAPE.fullmatch(value) for value in definitions)


def _subjects(connection, after):
    return list(
        connection.execute(
            select(scaler_receipts.c.intent_id)
            .where(
                scaler_receipts.c.operation == OPERATION,
                scaler_receipts.c.intent_id > after,
            )
            .group_by(scaler_receipts.c.intent_id)
            .order_by(scaler_receipts.c.intent_id)
            .limit(SUBJECT_PAGE)
        ).scalars()
    )


def _rows(connection, intent, *, lock=False):
    query = (
        select(
            scaler_receipts.c.id,
            scaler_receipts.c.observed_at,
            scaler_receipts.c.facts,
        )
        .where(
            scaler_receipts.c.intent_id == intent,
            scaler_receipts.c.operation == OPERATION,
        )
        .order_by(scaler_receipts.c.observed_at, scaler_receipts.c.id)
    )
    if lock:
        query = query.with_for_update()
    return [dict(row) for row in connection.execute(query).mappings()]


def _prune_subject(repo, intent, batch):
    """Delete up to `batch` interior rows in one proven transaction.

    Returns the deleted count, or None when the subject is busy (retry later).
    """
    try:
        with repo.transaction() as connection:
            if connection.dialect.name == "postgresql":
                # Never hold the controller's receipt writes for long.
                connection.exec_driver_sql("SET LOCAL lock_timeout = '1s'")
                connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            rows = _rows(connection, intent, lock=True)
            locked = {row["id"] for row in rows}
            before = signature(rows)
            doomed = [row["id"] for row in interior(rows)][:batch]
            if not doomed:
                return 0
            removed = 0
            for offset in range(0, len(doomed), 500):
                removed += connection.execute(
                    delete(scaler_receipts).where(
                        scaler_receipts.c.id.in_(doomed[offset : offset + 500]),
                        scaler_receipts.c.intent_id == intent,
                        scaler_receipts.c.operation == OPERATION,
                    )
                ).rowcount
            # Only the locked rows: a receipt appended meanwhile is not ours.
            after = [row for row in _rows(connection, intent) if row["id"] in locked]
            if (
                removed != len(doomed)
                or signature(after) != before
                or len(after) != len(rows) - removed
            ):
                # Raising rolls the whole subject transaction back.
                raise RetentionError("charge_receipt_retention_not_lossless")
            return removed
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) in BUSY_SQLSTATES:
            return None
        raise


def prune(repo, *, apply=False, batch=500):
    if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
        raise RetentionError("charge_receipt_retention_batch_invalid")
    with repo.engine.connect() as connection:
        indexed = lookup_index_present(connection)
    if apply and not indexed:
        raise RetentionError("charge_receipt_retention_lookup_index_missing")
    report = dict(
        state="complete",
        operation=OPERATION,
        mode="apply" if apply else "dry_run",
        lookup_index_present=indexed,
        subjects=0,
        subjects_busy=0,
        rows=0,
        states=0,
        duplicate_rows=0,
        duplicate_facts_bytes=0,
        provenance_only_rows=0,
        deleted=0,
    )
    after = ""
    while True:
        with repo.engine.connect() as connection:
            subjects = _subjects(connection, after)
        if not subjects:
            break
        for intent in subjects:
            with repo.engine.connect() as connection:
                rows = _rows(connection, intent)
            doomed = interior(rows)
            report["subjects"] += 1
            report["rows"] += len(rows)
            report["states"] += len(runs(rows))
            report["duplicate_rows"] += len(doomed)
            report["duplicate_facts_bytes"] += sum(
                len(canonical(row["facts"]).encode()) for row in doomed
            )
            report["provenance_only_rows"] += provenance_only(rows)
            while apply and doomed:
                removed = _prune_subject(repo, intent, batch)
                if removed is None:
                    report["subjects_busy"] += 1
                    break
                report["deleted"] += removed
                if removed < batch:
                    break
        after = subjects[-1]
    if report["subjects_busy"]:
        report.update(
            state="retry", reason_code="charge_receipt_retention_subject_busy"
        )
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete interior repeated receipts; default is a read-only dry run",
    )
    parser.add_argument("--batch", type=int, default=500)
    args = parser.parse_args(argv)
    from .settings import database_url_from_environment

    repo = Repository(database_url_from_environment())
    try:
        report = prune(repo, apply=args.apply, batch=args.batch)
    except RetentionError as error:
        report = {"state": "refused", "reason_code": str(error)}
    except Exception as error:
        # Database errors may echo statements or values; publish the type only.
        report = {
            "state": "failed",
            "reason_code": "charge_receipt_retention_failed",
            "error_type": type(error).__name__,
        }
    finally:
        repo.close()
    print(json.dumps(report, sort_keys=True))
    return {"complete": 0, "retry": 75}.get(report["state"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
