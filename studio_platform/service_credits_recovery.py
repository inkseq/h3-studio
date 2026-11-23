"""Settle picture and voice holds whose request can no longer finish.

A request places its hold, calls the provider and attaches the result inside
one API call. A restart or an unexpected error in between leaves the hold open:
only the request that created it may release it, and a replay answers "in
progress". This pass ends such a hold once, from the request's own immutable
receipts: captured when the output was delivered, released as stale_unattached
when it was not. Anything it cannot prove stays open. It calls no provider.

It follows the job path: an unlocked prefilter, then one transaction per hold
that rechecks under the usual locks (settlement_recovery.release_terminal_jobs),
run on an interval from the controller heartbeat (workflow_retention.Sweeper).
"""

from __future__ import annotations

import logging
import time

from sqlalchemy import and_, exists, inspect, select

from . import credits, service_credits
from .credit_schema import entries
from .guided import receipts
from .identity_schema import users
from .repository import Scope

SWEEP_SECONDS = 300
BATCH = 200
START_KEY = {
    service_credits.REFERENCE_TYPE: "story-chat-image-start-",
    "speech": "speech-v1:start:",
}

_logger = logging.getLogger(__name__)


def _unconfirmed():
    return credits.CreditError("credit_attachment_outcome_unconfirmed")


def stale_holds(connection, now, *, limit=BATCH):
    """Unlocked prefilter, oldest first; settle() rechecks each hold under lock."""
    if not credits._ready(connection):
        return []
    terminal = entries.alias("stale_service_terminal")
    rows = connection.execute(
        select(
            entries.c.tenant,
            users.c.owner,
            entries.c.actor,
            entries.c.reference_type.label("service"),
            entries.c.reference_id.label("reference"),
        )
        .join(
            users,
            and_(users.c.id == entries.c.user_id, users.c.tenant == entries.c.tenant),
        )
        .where(
            entries.c.kind == "hold",
            entries.c.reference_type.in_(sorted(START_KEY)),
            entries.c.created_at <= now - service_credits.STALE_AFTER_SECONDS,
            ~exists(
                select(terminal.c.id).where(
                    terminal.c.tenant == entries.c.tenant,
                    terminal.c.user_id == entries.c.user_id,
                    terminal.c.reference_type == entries.c.reference_type,
                    terminal.c.reference_id == entries.c.reference_id,
                    terminal.c.kind.in_(("capture", "release")),
                )
            ),
        )
        .order_by(entries.c.created_at, entries.c.id)
        .limit(limit)
    )
    return [dict(row) for row in rows.mappings()]


def _binding(hold, request_id, receipt):
    """The request this hold froze, as its own immutable start receipt recorded it."""
    try:
        journey = receipt["response"]["project"]["journey"]
        if hold["service"] == "speech":
            marker = journey["speechRequests"][request_id]
            frozen = {"card_id": "speech-" + request_id, "speech": marker["speech"]}
        else:
            marker = journey["storyChat"]["imageRequests"][request_id]
            frozen = {"card_id": marker["card_id"]}
        if marker["charged"] is not True:
            raise _unconfirmed()
        frozen["input_hash"] = marker["input_hash"]
    except (KeyError, TypeError):
        raise _unconfirmed() from None
    return {
        "tenant": hold["tenant"],
        "owner": hold["owner"],
        "project_id": receipt["project_id"],
        "request_id": request_id,
        "actor_id": receipt["actor"],
        **frozen,
    }


def settle(repo, hold):
    """One hold, one transaction: "captured", "released", or None when left open."""
    service, reference = hold["service"], hold["reference"]
    request_id = reference.removeprefix(service + ":")
    with repo.transaction() as connection:
        if not inspect(connection).has_table(receipts.name):
            raise _unconfirmed()
        started = (
            connection.execute(
                select(receipts.c.actor, receipts.c.project_id, receipts.c.response)
                .where(
                    receipts.c.tenant == hold["tenant"],
                    receipts.c.owner == hold["owner"],
                    receipts.c.actor == hold["actor"],
                    receipts.c.key == START_KEY[service] + request_id,
                )
                .limit(2)
            )
            .mappings()
            .all()
        )
        if len(started) == 1:
            # The ledger checks this rebuilt binding against the hold's fingerprint.
            binding = _binding(hold, request_id, started[0])
            result = service_credits.settle_stale(
                connection,
                repo,
                Scope(
                    hold["tenant"],
                    hold["owner"],
                    binding["project_id"],
                    binding["actor_id"],
                ),
                reference,
                binding=binding,
                service=service,
            )
        elif started or service == "speech":
            # Voice writes its start receipt before the hold: absence is unexplained.
            raise _unconfirmed()
        else:
            result = service_credits.release_unstarted(
                connection, repo, hold["tenant"], hold["owner"], reference
            )
    if result is None or not result["created"]:
        return None
    return {"capture": "captured", "release": "released"}[result["entry"]["kind"]]


def sweep(repo):
    """Settle each provably finished or dead hold once; one bad hold blocks no other."""
    with repo.engine.connect() as connection:
        found = stale_holds(connection, repo.clock())
    counts = {"captured": 0, "released": 0, "left_open": 0}
    for hold in found:
        try:
            outcome = settle(repo, hold)
        except Exception as error:
            # Unproven or busy: the hold waits for a later pass. Exception text
            # may contain private values, so only a static code is logged.
            outcome = None
            _logger.warning(
                "service_hold_left_open service=%s code=%s",
                hold["service"],
                getattr(error, "code", type(error).__name__),
            )
        counts[outcome or "left_open"] += 1
    if found:
        _logger.info("service_hold_sweep %s", counts)
    return counts


class Sweeper:
    """One pass per interval; a failure waits for the next interval."""

    def __init__(self, repo, *, clock=time.monotonic):
        self.repo, self.clock, self.last = repo, clock, None

    def sweep_if_due(self):
        now = self.clock()
        if self.last is not None and now - self.last < SWEEP_SECONDS:
            return None
        self.last = now
        try:
            return sweep(self.repo)
        except Exception as error:
            _logger.warning(
                "service_hold_sweep_failed error_type=%s", type(error).__name__
            )
            return None
