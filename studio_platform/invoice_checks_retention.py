"""One-off lossless pruning of repeated provider charge inspections (#1098).

Before change-only writes, every check interval appended a new
`provider_charges_inspected` receipt even when nothing changed. Per subject
(instance intent), in (observed_at, id) order, a run is a maximal sequence of
receipts whose facts are identical as canonical JSON. This command deletes only
the receipts strictly inside a run. The first receipt (when the state was first
seen) and the last receipt (when it was last confirmed) of every run stay, so
every distinct inspection state, its first and last observation and the newest
receipt survive. Removing interior rows never changes run boundaries, so a
rerun plans only what is left and a finished run plans nothing.

Dry run by default; `--apply` deletes at most `--batch` rows per transaction,
locks the subject's receipts first, and re-reads the subject before commit to
prove its run sequence is unchanged. Output is closed identifiers and counts
only; no receipt ids, intents or facts. No provider, ledger or schema access.

    python -m studio_platform.invoice_checks_retention            # dry run
    python -m studio_platform.invoice_checks_retention --apply
"""

from __future__ import annotations

import argparse
import json

from sqlalchemy import delete, select

from .invoice_checks import OPERATION, result_key
from .repository import Repository, scaler_receipts

SUBJECT_PAGE = 200
MAX_BATCH = 5000


class RetentionError(Exception):
    """Closed diagnostic code only."""


def canonical(facts):
    """Exact comparison text: keys sorted; true/1 and 1/1.0 stay distinct."""
    return json.dumps(facts, sort_keys=True, separators=(",", ":"))


def runs(rows):
    """[(facts text, first row, last row)] for rows in (observed_at, id) order."""
    found = []
    for row in rows:
        text = canonical(row["facts"])
        if found and found[-1][0] == text:
            found[-1][2] = row
        else:
            found.append([text, row, row])
    return [(text, first, last) for text, first, last in found]


def signature(rows):
    """What must survive: every run's state with its first and last receipt."""
    return [
        (text, first["id"], first["observed_at"], last["id"], last["observed_at"])
        for text, first, last in runs(rows)
    ]


def interior(rows):
    """Receipts with an identical predecessor and an identical successor."""
    texts = [canonical(row["facts"]) for row in rows]
    return [
        rows[i]
        for i in range(1, len(rows) - 1)
        if texts[i - 1] == texts[i] == texts[i + 1]
    ]


def provenance_only(rows):
    """Read-only count: interior rows if statement provenance were ignored."""
    keys = [result_key(row["facts"]) for row in rows]
    return sum(
        1
        for i in range(1, len(rows) - 1)
        if keys[i] is not None and keys[i - 1] == keys[i] == keys[i + 1]
    )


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
    """Delete up to `batch` interior rows in one proven transaction."""
    with repo.transaction() as connection:
        if connection.dialect.name == "postgresql":
            # Never hold the controller's receipt writes for long.
            connection.exec_driver_sql("SET LOCAL lock_timeout = '1s'")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
        rows = _rows(connection, intent, lock=True)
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
        after = _rows(connection, intent)
        if (
            removed != len(doomed)
            or signature(after) != before
            or len(after) != len(rows) - removed
        ):
            # Raising rolls the whole subject transaction back.
            raise RetentionError("charge_receipt_retention_not_lossless")
        return removed


def prune(repo, *, apply=False, batch=500):
    if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
        raise RetentionError("charge_receipt_retention_batch_invalid")
    report = dict(
        state="complete",
        operation=OPERATION,
        mode="apply" if apply else "dry_run",
        subjects=0,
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
            return report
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
            report["provenance_only_rows"] += provenance_only(rows) - len(doomed)
            while apply:
                removed = _prune_subject(repo, intent, batch)
                report["deleted"] += removed
                if removed < batch:
                    break
        after = subjects[-1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete exact interior duplicates; default is a read-only dry run",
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
    return 0 if report["state"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
