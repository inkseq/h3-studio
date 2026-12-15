"""One model call per story chat turn id (#1186).

A turn is replayed from the story once it is stored. Before that, while the model is
still writing, the turn id is claimed in one small side document per story, so a second
request with the same id (a manual resend, a second tab) gets a retryable 409 instead of
a second model call. The client then reads the story, as after a dropped stream.

The claim is a row in the existing documents table (compare-and-set on its version), so
it holds across worker threads and processes without a schema change. It is released
when the turn is stored or fails; a claim older than CLAIM_SECONDS belongs to a worker
that died and is taken over by the next request.
"""

from __future__ import annotations

import logging
import time
import uuid

from fastapi import HTTPException

from .repository import Conflict, NotFound, Scope
from .story_chat_stream import TURN_SECONDS

KIND = "story_chat_turn_claims"
# The model phase stops at TURN_SECONDS (plus at most one HTTP read); storing follows.
CLAIM_SECONDS = TURN_SECONDS + 180
RETRY_AFTER = 3
_TRIES = 4
log = logging.getLogger(__name__)


def _now():
    return time.time()


def _scope(app, principal):
    return Scope(
        app.state.settings.tenant_id,
        principal.owner,
        "__story_chat_claims",
        principal.actor_id,
    )


def _current(app, principal, project_id):
    try:
        row = app.state.repository.get_document(
            _scope(app, principal), KIND, project_id
        )
    except NotFound:
        return None, {}
    claims = row["payload"].get("claims")
    return row, claims if isinstance(claims, dict) else {}


def _live(claims, now):
    return {
        turn_id: value
        for turn_id, value in claims.items()
        if isinstance(value, dict)
        and isinstance(value.get("at"), (int, float))
        and now - value["at"] < CLAIM_SECONDS
    }


def _write(app, principal, project_id, row, claims):
    app.state.repository.put_document(
        _scope(app, principal),
        KIND,
        project_id,
        {"claims": claims},
        expected_version=row["version"] if row else 0,
    )


def in_progress():
    raise HTTPException(
        409,
        {"code": "story_chat_turn_in_progress", "retry_after": RETRY_AFTER},
        headers={"Retry-After": str(RETRY_AFTER)},
    )


def claim(app, principal, project_id, turn_id):
    """A token for this turn id, or a retryable 409 while another request holds it."""
    for _attempt in range(_TRIES):
        row, claims = _current(app, principal, project_id)
        now = _now()
        live = _live(claims, now)  # expired claims are dropped on every write
        if turn_id in live:
            in_progress()
        token = uuid.uuid4().hex
        live[turn_id] = {"at": now, "token": token}
        try:
            _write(app, principal, project_id, row, live)
            return token
        except Conflict:
            continue  # another turn of this story claimed or released meanwhile
    in_progress()


def release(app, principal, project_id, turn_id, token):
    """Drop this request's own claim. Best effort: expiry covers a failed release."""
    try:
        for _attempt in range(_TRIES):
            row, claims = _current(app, principal, project_id)
            held = claims.get(turn_id)
            if not isinstance(held, dict) or held.get("token") != token:
                return  # expired and taken over; never drop someone else's claim
            live = _live(claims, _now())
            live.pop(turn_id, None)
            try:
                _write(app, principal, project_id, row, live)
                return
            except Conflict:
                continue
    except Exception:
        log.warning("story chat turn claim not released; it expires", exc_info=True)
