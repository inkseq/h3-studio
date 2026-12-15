"""RunPod's own worker limit on a serverless endpoint (#1369).

RunPod lowers `workersMax` on an endpoint that gets no requests: to 2 after
three days and to 0 after seven (its serverless troubleshooting page). At 0
nothing runs there. `/run` answered 409 on staging (#1272), which the enhance
backend counted as an unknown submission: the job never started and kept its
credits held. The serverless API (/run, /status, /health) does not show the
limit; the account GraphQL API does, with the key each lane already holds.

Reads only: nothing here changes an endpoint, and a lowered limit is raised by
an operator (docs/ENHANCE.md). A read that fails says nothing and the last
known limit stays, so a failed read alone never refuses a job. A 0 that no
read has confirmed for `ZERO_TRUST_SECONDS` stops refusing: `/run` is tried
again, and RunPod's own 409 is a clean refusal.
"""

from pathlib import Path

import httpx

from .registry import RUNPOD_SERVERLESS

GRAPHQL = "https://api.runpod.io/graphql"
QUERY = "query { myself { endpoints { id workersMax } } }"
TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 1024**2
# A limit above 0 is trusted this long: RunPod takes days to lower one.
READ_SECONDS = 300
# A limit of 0 is read again this soon, so a restored endpoint serves at once
# and a burst of submits to one at 0 costs one read.
ZERO_READ_SECONDS = 30
# A 0 refuses jobs only this long after the last read that answered. While
# RunPod's API cannot be read, a restored endpoint must not stay refused.
ZERO_TRUST_SECONDS = 120
# The job error and the alert; fixed names, never RunPod's own text.
SCALED_TO_ZERO = "serverless_endpoint_scaled_to_zero"
ALERT = "capacity_serverless_endpoint_zero"
DIAGNOSIS = "endpoint_scaled_to_zero"

# endpoint id -> its last read, in this process only: "read_at" (last try),
# "answered_at" (last read that told the limit), "workers_max", "zero_since",
# and "seen_above_zero" (this process has read a limit above 0 there).
_endpoints = {}
# lane -> endpoint id, as the last health sweep found them configured.
_watched = {}


def read_workers_max(api_key, endpoint_id, *, transport=None):
    """One bounded read of the endpoint's `workersMax`; None when it cannot be told.

    The key travels in the header only and no answer text is kept or logged.
    """
    try:
        with httpx.Client(
            transport=transport,
            timeout=TIMEOUT_SECONDS,
            trust_env=False,
            follow_redirects=False,
        ) as session:
            answer = session.post(
                GRAPHQL,
                headers={"Authorization": "Bearer " + api_key},
                json={"query": QUERY},
            )
        if answer.status_code != 200 or len(answer.content) > MAX_RESPONSE_BYTES:
            return None
        for row in answer.json()["data"]["myself"]["endpoints"]:
            if row["id"] == endpoint_id:
                limit = row["workersMax"]
                return limit if type(limit) is int and limit >= 0 else None
    except Exception:
        pass
    return None


def workers_max(api_key, endpoint_id, now, *, reader=None):
    """The endpoint's last known `workersMax`; None when it cannot be told.

    None until a read has answered, and again for a 0 that has gone
    `ZERO_TRUST_SECONDS` without a read confirming it.
    """
    state = _endpoints.setdefault(
        endpoint_id,
        {
            "read_at": None,
            "answered_at": None,
            "workers_max": None,
            "zero_since": None,
            "seen_above_zero": False,
        },
    )
    keep = ZERO_READ_SECONDS if state["workers_max"] == 0 else READ_SECONDS
    if state["read_at"] is None or not 0 <= now - state["read_at"] < keep:
        state["read_at"] = now
        try:
            limit = (reader or read_workers_max)(api_key, endpoint_id)
        except Exception:
            limit = None
        if limit is None:
            print("runpod_endpoint_read_unavailable", flush=True)
        else:  # An unknown limit changes nothing.
            state["workers_max"] = limit
            state["answered_at"] = now
            if limit != 0:
                state["zero_since"] = None
                state["seen_above_zero"] = True
            elif state["zero_since"] is None:
                state["zero_since"] = now
    if (
        state["workers_max"] == 0
        and not 0 <= now - state["answered_at"] <= ZERO_TRUST_SECONDS
    ):
        return None  # The alert's episode stays; only the refusal lapses.
    return state["workers_max"]


def configured(service):
    """{lane: (api_key, endpoint_id)} for each endpoint a configured lane submits to."""
    found = {}
    settings = service.settings
    if getattr(settings, "enhance_enabled", False):
        from ..enhance_backend import FILENAME, load_config

        try:
            config = load_config(Path(settings.data_dir) / "runtime-secrets" / FILENAME)
            found["enhance"] = (config.api_key, config.endpoint_id)
        except ValueError:
            pass  # The backend reports its own missing or invalid credential.
    client = getattr(getattr(service, "capacity", None), "client", None)
    lanes = getattr(client, "lanes", None)
    lane = lanes.get(RUNPOD_SERVERLESS.id) if isinstance(lanes, dict) else None
    # Only a lane wired to read its limit; one built without it reads nothing.
    if lane is not None and getattr(lane, "endpoint_limit", None) is not None:
        found["generation"] = (lane.config["api_key"], lane.config["endpoint_id"])
    return found


def refresh(service, now, *, reader=None):
    """The health sweep's read of every configured endpoint, outside any transaction."""
    lanes = configured(service)
    _watched.clear()
    for lane, (api_key, endpoint_id) in lanes.items():
        _watched[lane] = endpoint_id
        before = _endpoints.get(endpoint_id, {}).get("zero_since")
        workers_max(api_key, endpoint_id, now, reader=reader)
        if before is None and _endpoints[endpoint_id]["zero_since"] is not None:
            print(SCALED_TO_ZERO + " " + lane, flush=True)


def zero_lanes():
    """(lane, since) for each watched lane whose endpoint last read 0; no I/O."""
    found = []
    for lane, endpoint_id in sorted(_watched.items()):
        since = _endpoints.get(endpoint_id, {}).get("zero_since")
        if since is not None:
            found.append((lane, since))
    return found


def resume(lane, stored_since):
    """Continue the stored alert episode for a lane this process found at 0.

    The time an endpoint went to 0 lives in this process only, so a restarted
    controller would alert again for an endpoint left at 0 on purpose. When
    the process has never read that endpoint above 0, the stored alert's
    `since` (None when there is none) is taken over. Returns the lane's since.
    """
    state = _endpoints.get(_watched.get(lane), {})
    if stored_since is not None and not state.get("seen_above_zero", True):
        state["zero_since"] = stored_since
    return state.get("zero_since")


def restarted_at_zero(lane):
    """True while this process has read the lane's endpoint only at 0; no I/O."""
    state = _endpoints.get(_watched.get(lane), {})
    return state.get("zero_since") is not None and not state["seen_above_zero"]
