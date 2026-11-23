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
A pass walks the holds in (created_at, id) order from where the last one
stopped, for a few seconds at most, and starts again from the oldest once it
reaches the newest, so holds it cannot prove never keep newer ones waiting.

Run as a module (`--count`) it only counts what a pass would do; every
settlement it tries is rolled back.
"""

from __future__ import annotations

import argparse
import json
import logging
import time

from sqlalchemy import and_, exists, inspect, or_, select, text

from . import credits, service_credits
from .credit_schema import entries
from .guided import receipts
from .identity_schema import users
from .repository import Scope

SWEEP_SECONDS = 300
BATCH = 200
# A pass starts no new hold after this long; the next pass resumes there.
PASS_BUDGET_SECONDS = 5.0
# The read-only count may take longer (run it off-peak); it says if it stopped.
COUNT_BUDGET_SECONDS = 120.0
# Lock waits of one hold are bounded on PostgreSQL: a busy owner waits a pass.
LOCK_TIMEOUT_MS = 2000
START_KEY = {
    service_credits.REFERENCE_TYPE: "story-chat-image-start-",
    "speech": "speech-v1:start:",
}

_logger = logging.getLogger(__name__)


def _unconfirmed():
    return credits.CreditError("credit_attachment_outcome_unconfirmed")


def stale_holds(connection, now, *, after=None, limit=BATCH):
    """Unlocked prefilter in (created_at, id) order after `after`; settle() rechecks."""
    if not credits._ready(connection):
        return []
    terminal = entries.alias("stale_service_terminal")
    query = (
        select(
            entries.c.id,
            entries.c.created_at,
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
    )
    if after is not None:
        query = query.where(
            or_(
                entries.c.created_at > after[0],
                and_(entries.c.created_at == after[0], entries.c.id > after[1]),
            )
        )
    rows = connection.execute(
        query.order_by(entries.c.created_at, entries.c.id).limit(limit)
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


def _scope(binding):
    return Scope(
        binding["tenant"], binding["owner"], binding["project_id"], binding["actor_id"]
    )


def _bound_lock_waits(connection):
    if connection.dialect.name == "postgresql":
        # This transaction only; the role's own setting returns at commit.
        connection.execute(
            text("SELECT set_config('lock_timeout', :value, true)"),
            {"value": f"{LOCK_TIMEOUT_MS}ms"},
        )


def _started(connection, hold, request_id):
    """The start receipt's binding that this hold froze; None when there is none.

    The same request id in several projects of the owner is told apart by the
    hold's own fingerprint; anything but exactly one match is unproven.
    """
    rows = (
        connection.execute(
            select(receipts.c.actor, receipts.c.project_id, receipts.c.response).where(
                receipts.c.tenant == hold["tenant"],
                receipts.c.owner == hold["owner"],
                receipts.c.actor == hold["actor"],
                receipts.c.key == START_KEY[hold["service"]] + request_id,
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        return None
    if len(rows) == 1:
        # The ledger checks this rebuilt binding against the hold's fingerprint.
        return _binding(hold, request_id, rows[0])
    stored = (
        connection.execute(
            select(
                entries.c.fingerprint, entries.c.held_delta, entries.c.price_revision
            ).where(entries.c.id == hold["id"])
        )
        .mappings()
        .one()
    )
    quote = {
        "credits": stored["held_delta"],
        "price_revision": stored["price_revision"],
    }
    matches = []
    for row in rows:
        try:
            binding = _binding(hold, request_id, row)
            checked = service_credits._binding(
                _scope(binding), hold["reference"], binding, hold["service"]
            )
        except credits.CreditError:
            continue
        if service_credits._fingerprint(checked, quote) == stored["fingerprint"]:
            matches.append(binding)
    if len(matches) != 1:
        raise _unconfirmed()
    return matches[0]


def _settle(connection, repo, hold):
    """One hold's settlement inside the caller's transaction."""
    service, reference = hold["service"], hold["reference"]
    request_id = reference.removeprefix(service + ":")
    _bound_lock_waits(connection)
    if not inspect(connection).has_table(receipts.name):
        raise _unconfirmed()
    binding = _started(connection, hold, request_id)
    if binding is not None:
        return service_credits.settle_stale(
            connection,
            repo,
            _scope(binding),
            reference,
            binding=binding,
            service=service,
        )
    if service == "speech":
        # Voice writes its start receipt before the hold: absence is unexplained.
        raise _unconfirmed()
    return service_credits.release_unstarted(
        connection, repo, hold["tenant"], hold["owner"], reference
    )


def _outcome(result):
    if result is None or not result["created"]:
        return None
    return {"capture": "captured", "release": "released"}[result["entry"]["kind"]]


def settle(repo, hold):
    """One hold, one transaction: "captured", "released", or None when left open."""
    with repo.transaction() as connection:
        result = _settle(connection, repo, hold)
    return _outcome(result)


class _Preview(Exception):
    def __init__(self, outcome):
        super().__init__("preview")
        self.outcome = outcome


def preview(repo, hold):
    """What settle() would do now, in a transaction that is always rolled back."""
    try:
        with repo.transaction() as connection:
            raise _Preview(_outcome(_settle(connection, repo, hold)))
    except _Preview as done:
        return done.outcome


def _walk(repo, state, act, *, budget_s, clock):
    """Act on old open holds in cursor order, within `budget_s`.

    Always tries at least one hold, so a slow scan cannot stall the cursor.
    Returns the counts and whether the walk reached the newest hold.
    """
    deadline = clock() + budget_s
    counts = {"captured": 0, "released": 0, "left_open": 0}
    tried = 0
    while True:
        with repo.engine.connect() as connection:
            found = stale_holds(
                connection, repo.clock(), after=state.get("after"), limit=BATCH
            )
        for hold in found:
            if tried and clock() > deadline:
                return counts, False
            tried += 1
            try:
                outcome = act(repo, hold)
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
            state["after"] = (hold["created_at"], hold["id"])
        if len(found) < BATCH:
            state["after"] = None  # Reached the newest: next pass from the oldest.
            return counts, True
        if clock() > deadline:
            return counts, False


def sweep(repo, state=None, *, budget_s=PASS_BUDGET_SECONDS, clock=time.monotonic):
    """Settle each provably finished or dead hold once; one bad hold blocks no other.

    `state` keeps the cursor between passes ({"after": (created_at, id)}). A
    pass starts no further hold after `budget_s`; the next pass resumes after
    the last hold it tried, and the one after the newest starts from the oldest.
    """
    counts, _ = _walk(
        repo, {} if state is None else state, settle, budget_s=budget_s, clock=clock
    )
    if sum(counts.values()):
        _logger.info("service_hold_sweep %s", counts)
    return counts


def count(repo, *, budget_s=COUNT_BUDGET_SECONDS, clock=time.monotonic):
    """Read-only: how many old open holds a pass would capture, release or leave.

    Walks every old open hold from the oldest, as passes do, until the newest or
    `budget_s`; `complete` says which. Every settlement it tries is rolled back.
    """
    counts, complete = _walk(repo, {}, preview, budget_s=budget_s, clock=clock)
    return {**counts, "complete": complete}


class Sweeper:
    """One pass per interval, resuming where the last stopped; a failure waits."""

    def __init__(self, repo, *, clock=time.monotonic):
        self.repo, self.clock, self.last = repo, clock, None
        self.state = {}

    def sweep_if_due(self):
        now = self.clock()
        if self.last is not None and now - self.last < SWEEP_SECONDS:
            return None
        self.last = now
        try:
            return sweep(self.repo, self.state)
        except Exception as error:
            _logger.warning(
                "service_hold_sweep_failed error_type=%s", type(error).__name__
            )
            return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--count",
        action="store_true",
        required=True,
        help="count old open holds by what a pass would do; writes nothing",
    )
    parser.parse_args(argv)
    from .repository import Repository
    from .settings import database_url_from_environment

    repo = Repository(database_url_from_environment())
    try:
        print(json.dumps(count(repo), sort_keys=True))
    finally:
        repo.close()


if __name__ == "__main__":
    main()
