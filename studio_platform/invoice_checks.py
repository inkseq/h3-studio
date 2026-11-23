"""Bounded provider statement inspection, not financial settlement.

The existing controller safety callback records facts in scaler_receipts. A
Vast charge snapshot has no final-invoice flag and cannot settle a reservation,
allocate a rental bill to H3 jobs, or authorize a provider mutation.

Receipts record changes, not passes (#1098). Per pending instance, each run of
identical results keeps at most two rows: the receipt that first saw the result
and a closing receipt that the next equal pass moves forward (observed_at and
statement provenance). The latest receipt is therefore exactly what an
append-every-pass writer would have left, while an unchanged statement no
longer adds a row every check interval.
"""

from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import re
import time
import uuid

from sqlalchemy import func, insert, select, literal, or_, and_, update

from .providers.registry import VASTAI
from .repository import (
    budget_accounts,
    budget_reservations,
    instance_intents,
    scaler_receipts,
    spending_origins,
)

INTERVAL = 900
OPERATION = "provider_charges_inspected"
# Account-wide statement read (window end is the pass time), not this subject's
# result. A change here alone moves the closing receipt; it never adds a row.
PROVENANCE = frozenset({"statement_sha256", "window_start", "window_end"})
CHARGES_URL = "https://console.vast.ai/api/v0/charges/"


def read_vast_charges(read, start, end, *, monotonic=time.monotonic, timeout_budget=30):
    """Complete bounded same-account read; no top-up/payment endpoint."""
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 < start <= end
        or end - start > 31 * 86400
    ):
        raise ValueError("provider_charge_window_invalid")
    params = {
        "select_filters": json.dumps(
            {"day": {"gte": start, "lte": end}, "type": {"in": ["instance"]}}
        ),
        "format": "table",
        "limit": 500,
        "latest_first": "true",
    }
    deadline, seen, records, total = monotonic() + timeout_budget, set(), {}, None
    for _ in range(10):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError("provider_charge_read_timeout")
        page = read(params, min(15, remaining))
        if monotonic() >= deadline:
            raise ValueError("provider_charge_read_timeout")
        if (
            not isinstance(page, dict)
            or page.get("success") is not True
            or not isinstance(page.get("results"), list)
            or type(page.get("count")) is not int
            or page["count"] != len(page["results"])
            or not 0 <= page["count"] <= 500
            or type(page.get("total")) is not int
            or not 0 <= page["total"] <= 5000
            or total is not None
            and page["total"] != total
            or "next_token" not in page
        ):
            raise ValueError("provider_charge_page_unconfirmed")
        total = page["total"]
        for row in page["results"]:
            source = row.get("source") if isinstance(row, dict) else None
            if (
                not isinstance(row, dict)
                or row.get("type") != "instance"
                or not isinstance(source, str)
                or not re.fullmatch(r"instance-[1-9][0-9]{0,17}", source)
                or source in records
                or type(row.get("start")) is not int
                or type(row.get("end")) is not int
                or not start <= row["start"] <= row["end"] <= end
                or type(row.get("amount")) not in (str, int, float)
            ):
                raise ValueError("provider_charge_record_unconfirmed")
            try:
                amount = Decimal(str(row["amount"])) * 1_000_000
                if (
                    not amount.is_finite()
                    or not 0 <= amount < 2**63
                    or amount != amount.to_integral_value()
                ):
                    raise ValueError("provider_charge_amount_unconfirmed")
            except InvalidOperation:
                raise ValueError("provider_charge_amount_unconfirmed") from None
            records[source] = {
                "reported_cost_microusd": int(amount),
                "period_start": row["start"],
                "period_end": row["end"],
            }
        token = page["next_token"]
        if token is None:
            if len(records) != total:
                raise ValueError("provider_charge_total_unconfirmed")
            normalized = {"window_start": start, "window_end": end, "records": records}
            digest = hashlib.sha256(
                json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            return {
                **normalized,
                "statement_sha256": digest,
                "complete": True,
                "final_cost_confirmed": False,
            }
        if (
            not isinstance(token, str)
            or not re.fullmatch(r"[A-Za-z0-9+/=_-]{1,4096}", token)
            or token in seen
            or not page["results"]
            or len(records) >= total
        ):
            raise ValueError("provider_charge_cursor_unconfirmed")
        seen.add(token)
        params["after_token"] = token
    raise ValueError("provider_charge_page_limit")


def _pending(connection, tenant, *, owner=None):
    columns = [
        instance_intents.c.id,
        instance_intents.c.created_at,
        instance_intents.c.provider_instance_id,
        instance_intents.c.provider,
    ]
    if owner is None:
        from .operator_capacity import operator_nodes

        query = select(*columns, operator_nodes.c.payload).outerjoin(
            operator_nodes, operator_nodes.c.intent_id == instance_intents.c.id
        )
    else:
        query = select(*columns, literal(None).label("payload"))
    query = query.where(
        instance_intents.c.id.in_(
            select(budget_reservations.c.reference_id)
            .join(
                budget_accounts,
                budget_accounts.c.id == budget_reservations.c.account_id,
            )
            .outerjoin(
                spending_origins,
                and_(
                    spending_origins.c.reference_type == "instance",
                    spending_origins.c.reference_id
                    == budget_reservations.c.reference_id,
                ),
            )
            .where(
                budget_accounts.c.tenant_id == tenant,
                budget_reservations.c.reference_type == "instance",
                budget_reservations.c.state == "invoice_pending",
                *(
                    [
                        or_(
                            budget_accounts.c.owner_id == owner,
                            and_(
                                spending_origins.c.tenant_id == tenant,
                                spending_origins.c.owner_id == owner,
                            ),
                        )
                    ]
                    if owner is not None
                    else []
                ),
            )
        )
    )
    rows = list(
        connection.execute(query.order_by(instance_intents.c.id).limit(1001)).mappings()
    )
    if len(rows) > 1000:
        raise ValueError("provider_charge_scope_limit")
    return [{**r, "payload": r["payload"] or {}} for r in rows]


def _recent(connection, idents, depth=1):
    """Newest `depth` receipts per subject, newest first, in bounded queries.

    One ranked read per 500 subjects on the (intent_id, operation) lookup index
    replaces a sorted per-subject query; change-only writes keep each subject's
    rows few, so the rank scan stays small (#1300). Ranking uses only the narrow
    columns; facts are joined back for the selected rows.
    """
    found = {}
    idents = list(dict.fromkeys(idents))
    for offset in range(0, len(idents), 500):
        rank = (
            func.row_number()
            .over(
                partition_by=scaler_receipts.c.intent_id,
                order_by=(
                    scaler_receipts.c.observed_at.desc(),
                    scaler_receipts.c.id.desc(),
                ),
            )
            .label("receipt_rank")
        )
        ranked = (
            select(scaler_receipts.c.id, rank)
            .where(
                scaler_receipts.c.intent_id.in_(idents[offset : offset + 500]),
                scaler_receipts.c.operation == OPERATION,
            )
            .subquery()
        )
        rows = connection.execute(
            select(scaler_receipts)
            .join(ranked, ranked.c.id == scaler_receipts.c.id)
            .where(ranked.c.receipt_rank <= depth)
            .order_by(scaler_receipts.c.intent_id, ranked.c.receipt_rank)
        ).mappings()
        for row in rows:
            found.setdefault(row["intent_id"], []).append(row)
    return found


def result_key(facts):
    """Canonical subject result; JSON text keeps true/1 and 1/1.0 distinct."""
    if not isinstance(facts, dict):
        return None
    return json.dumps(
        {k: v for k, v in facts.items() if k not in PROVENANCE},
        sort_keys=True,
        separators=(",", ":"),
    )


def _extend_run(connection, recent, facts, now):
    """Move an existing closing receipt forward instead of adding a row.

    Only when the two newest receipts already hold this result: the run keeps
    its first receipt untouched and exactly one closing receipt. The UPDATE
    re-checks, in the same statement, that the closing receipt is unchanged,
    the receipt before it is unchanged and nothing newer exists. If it matches
    nothing the caller falls back to the normal insert, whose per-interval id
    still prevents a second receipt in the same interval; a lost race costs at
    most one extra receipt, which the next equal pass absorbs.
    """
    key = result_key(facts)
    if len(recent) < 2 or key is None:
        return None
    if result_key(recent[0]["facts"]) != key or result_key(recent[1]["facts"]) != key:
        return None
    other = scaler_receipts.alias("other_receipt")
    subject = and_(
        other.c.intent_id == recent[0]["intent_id"],
        other.c.operation == OPERATION,
    )
    previous = (
        select(other.c.id)
        .where(
            subject,
            other.c.id == recent[1]["id"],
            other.c.observed_at == recent[1]["observed_at"],
        )
        .exists()
    )
    newer = (
        select(other.c.id)
        .where(
            subject,
            other.c.id != recent[0]["id"],
            or_(
                other.c.observed_at > recent[0]["observed_at"],
                and_(
                    other.c.observed_at == recent[0]["observed_at"],
                    other.c.id > recent[0]["id"],
                ),
            ),
        )
        .exists()
    )
    return (
        connection.execute(
            update(scaler_receipts)
            .where(
                scaler_receipts.c.id == recent[0]["id"],
                scaler_receipts.c.operation == OPERATION,
                scaler_receipts.c.observed_at == recent[0]["observed_at"],
                previous,
                ~newer,
            )
            .values(observed_at=now, facts=facts)
        ).rowcount
        == 1
    )


def inspect_pending_invoices(repo, tenant, client):
    """One check per original instance/15min, even across controller restarts.

    Only existing operational receipts are inserted. Old invoices never wake
    the fast demand loop; this function is called by the existing safety sweep.
    """
    now = repo.clock()
    if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
        raise ValueError("provider_charge_clock_invalid")
    with repo.engine.connect() as connection:
        rows = _pending(connection, tenant)
        latest = _recent(connection, [row["id"] for row in rows])
        due, clock_unconfirmed = [], 0
        for row in rows:
            last = latest.get(row["id"], [None])[0]
            if last is not None and now - last["observed_at"] < 0:
                clock_unconfirmed += 1
                continue
            if last is None or now - last["observed_at"] >= INTERVAL:
                due.append(dict(row))
    if not due:
        return {
            "state": "clock_unconfirmed" if clock_unconfirmed else "not_due",
            "checked": 0,
            "ledger_writes": 0,
            "provider_mutations": 0,
        }
    candidates = [
        r
        for r in due
        if r["provider"] == "vast"
        and r["payload"].get("capacity_backend") == "dstack-v1"
        and r["payload"].get("tenant_id") == tenant
        and r["payload"].get("dstack", {}).get("backend") == VASTAI.id
        and r["payload"]["dstack"].get("provider_instance_id")
        == r["provider_instance_id"]
        and isinstance(r["provider_instance_id"], str)
        and re.fullmatch(r"[1-9][0-9]{0,17}", r["provider_instance_id"])
        and type(r["created_at"]) in (int, float)
        and math.isfinite(r["created_at"])
        and 0 < r["created_at"] <= now
        and int(now) - int(r["created_at"]) // 86400 * 86400 <= 31 * 86400
    ]
    snapshot, code = None, "provider_charge_identity_or_backend_unavailable"
    if candidates:
        start = int(min(r["created_at"] for r in candidates)) // 86400 * 86400
        try:
            snapshot = client.vast_charges(start, int(now))
            code = "provider_statement_not_final"
        except Exception:
            # Provider errors may contain authorization/labels; publish only
            # this closed code. No zero cost or successful check is inferred.
            code = "provider_charge_read_unavailable"
    written = extended = 0
    with repo.transaction() as connection:
        current = {r["id"]: r for r in _pending(connection, tenant)}
        recent = _recent(connection, [r["id"] for r in due], depth=2)
        for original in due:
            row = current.get(original["id"])
            if (
                row is None
                or row["provider_instance_id"] != original["provider_instance_id"]
                or row["payload"] != original["payload"]
                or row["provider"] != original["provider"]
            ):
                continue
            last = recent.get(row["id"], [None])[0]
            if last is not None and now - last["observed_at"] < INTERVAL:
                continue
            item = (
                snapshot["records"].get("instance-" + row["provider_instance_id"])
                if snapshot and original in candidates
                else None
            )
            reason = (
                (
                    "provider_statement_not_final"
                    if item
                    else "provider_charge_record_missing"
                )
                if snapshot and original in candidates
                else code
                if original in candidates
                else "provider_charge_identity_or_backend_unavailable"
            )
            facts = {
                "schema_version": 1,
                "provider": "vastai" if original in candidates else "unknown",
                "provider_instance_id": row["provider_instance_id"],
                "reason_code": reason,
                "reported_cost_microusd": item["reported_cost_microusd"]
                if item
                else None,
                "complete": bool(item),
                "final_cost_confirmed": False,
                "statement_sha256": snapshot["statement_sha256"] if item else None,
                "window_start": snapshot["window_start"] if item else None,
                "window_end": snapshot["window_end"] if item else None,
            }
            if _extend_run(connection, recent.get(row["id"], []), facts, now):
                extended += 1
                continue
            ident = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"inkseq:charge-check:{tenant}:{row['id']}:{int(now) // INTERVAL}",
                )
            )
            if connection.execute(
                select(scaler_receipts.c.id).where(scaler_receipts.c.id == ident)
            ).first():
                continue
            connection.execute(
                insert(scaler_receipts).values(
                    id=ident,
                    intent_id=row["id"],
                    operation=OPERATION,
                    observed_at=now,
                    facts=facts,
                )
            )
            written += 1
    return {
        "state": "observed",
        "checked": written + extended,
        "receipts_added": written,
        "receipts_extended": extended,
        "ledger_writes": 0,
        "provider_mutations": 0,
    }


def public_reconciliation(connection, tenant, owner, now):
    """Owner-scoped status only; a reported amount is never a settled cost."""
    rows = _pending(connection, tenant, owner=owner)
    latest = _recent(connection, [row["id"] for row in rows])
    checks = [latest.get(row["id"], [None])[0] for row in rows]
    future = any(r is not None and r["observed_at"] > now for r in checks)
    observed = [r for r in checks if r is not None and 0 <= now - r["observed_at"]]
    by_id = {r["id"]: r for r in rows}
    complete = [
        r
        for r in observed
        if r["facts"].get("complete") is True
        and r["facts"].get("provider_instance_id")
        == by_id[r["intent_id"]]["provider_instance_id"]
        and r["facts"].get("provider") == "vastai"
        and by_id[r["intent_id"]]["provider"] == "vast"
    ]
    identities = [
        (r["facts"]["provider"], r["facts"]["provider_instance_id"]) for r in complete
    ]
    duplicate = len(set(identities)) != len(identities)
    state = (
        "not_needed"
        if not rows
        else "unavailable"
        if future or duplicate
        else "not_checked"
        if not observed
        else "overdue"
        if any(now - r["observed_at"] >= 2 * INTERVAL for r in observed)
        else "unavailable"
        if len(complete) != len(rows)
        else "current"
    )
    return {
        "job": {
            "state": "allocation_required",
            "reason_code": "rental_cost_not_per_job_invoice",
        },
        "instance": {
            "state": state,
            "pending_count": len(rows),
            "checked_count": len(observed),
            "observed_at": min((r["observed_at"] for r in observed), default=None),
            "reported_cost_microusd": sum(
                r["facts"]["reported_cost_microusd"] for r in complete
            )
            if complete and not duplicate
            else None,
            "final_cost_confirmed": False,
            "check_interval_seconds": INTERVAL,
            "reason_code": "provider_charge_identity_conflict"
            if duplicate
            else "provider_charge_clock_unconfirmed"
            if future
            else "provider_statement_not_final"
            if state == "current"
            else "provider_charge_check_" + state,
        },
    }
