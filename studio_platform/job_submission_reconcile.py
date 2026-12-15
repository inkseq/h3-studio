"""A hosted submission whose answer was lost: find it, end it, or keep asking.

The submit POST to a hosted vendor timed out or answered 5xx, so the job is
`submission_unknown` and its attempt has no vendor task id. Nothing is ever
submitted again. Each reconcile turn asks the adapter to look the ORIGINAL
submission up (`reconcile(tag)`), exactly as our own engines are asked, and
there are three answers:

- found (a task id): the worker records it and polls and collects as usual;
- `not_found`: the vendor's own read answered and holds no such submission.
  It counts only when the adapter still submits as the account the POST went
  out as (`submitted_as`), and the turn records NOT_FOUND on the job with the
  time of the first such answer in a row. The job ends as failed with
  NEVER_ACCEPTED only when the turn before recorded it too, the first answer
  is at least NOT_FOUND_GAP_S old and NEVER_ACCEPTED_AFTER_S have passed
  since the POST: `queue.fail` closes the attempt at zero cost and releases
  the credit hold in the same lease-fenced transaction;
- `unknown` (the read failed, the adapter cannot look a submission up, or it
  reads as another account): the job stays unknown and is asked again less
  and less often, and the first turn past UNRESOLVED_ALERT_AFTER_S logs an
  error once. A time limit alone never ends it: a render the vendor did
  accept must be collected, not written off. After a key rotation or an
  account switch, submissions lost under the old account stay unknown and
  wait for an operator.

The decision reads only what is stored (the attempt's submission time, the
job's last recorded answer and its notes in the job result), the clock and
this turn's answer, so replays and restarts reach the same result, and the
lease fence lets one worker write it.
"""

import logging

from .providers.hosted_models import BACKEND, MODELS

logger = logging.getLogger(__name__)

NOT_FOUND = "hosted_submission_not_found"
NEVER_ACCEPTED = "hosted_submission_never_accepted"
# Internal notes in the job result (never shown to the owner).
NOTE = "hosted_submission"
# "Not found" must still be the vendor's answer this long after the POST: the
# longest hosted render deadline. A request the vendor accepted late has long
# since appeared in its own read by then.
NEVER_ACCEPTED_AFTER_S = max(model.deadline_s for model in MODELS.values())
# The two "not found" answers that end a job are at least this far apart.
NOT_FOUND_GAP_S = 600
# Lookups thin out with the submission's age: half its age, within these.
RETRY_MIN_S = 30
RETRY_MAX_S = 600
# An unresolved submission older than this logs an error, once per attempt.
UNRESOLVED_ALERT_AFTER_S = 3600


def retry_after_s(age_s):
    return min(RETRY_MAX_S, max(RETRY_MIN_S, age_s / 2))


def submitted_as(backend, lease):
    """The note a lost hosted submit keeps: which account the POST went out as."""
    identity = getattr(backend, "submission_identity", None)
    if backend.kind != BACKEND or identity is None:
        return None
    try:
        return {NOTE: {"attempt_id": lease.attempt_id, "identity": identity()}}
    except Exception:
        return None  # Unknown account: no "not found" will ever count.


def _note(job, lease):
    note = (job.get("result") or {}).get(NOTE)
    if type(note) is not dict or note.get("attempt_id") != lease.attempt_id:
        return {"attempt_id": lease.attempt_id}
    return dict(note)


def _same_account(runner, note):
    try:
        current = runner.backend.submission_identity()
    except Exception:
        return False
    return isinstance(note.get("identity"), str) and current == note["identity"]


def unresolved(runner, job, lease, attempt, outcome):
    """One reconcile turn that found no task id; returns the worker's summary."""
    started = attempt["submission_started_at"]
    hosted = runner.backend.kind == BACKEND and started is not None
    if not hosted:
        runner._generation_note("submission_needs_reconciliation")
        return runner._summary(
            runner.queue.release(
                lease, retry_after_s=30, error_code="submission_needs_reconciliation"
            )
        )
    now = runner.repo.clock()
    age, note = now - started, _note(job, lease)
    missing = outcome.state == "not_found" and _same_account(runner, note)
    if missing:
        if job["error_code"] != NOT_FOUND or "not_found_at" not in note:
            note["not_found_at"] = now  # The first "not found" in a row.
        elif (
            age >= NEVER_ACCEPTED_AFTER_S
            and now - note["not_found_at"] >= NOT_FOUND_GAP_S
        ):
            return _never_accepted(runner, job, lease)
    else:
        # The new error_code alone starts the count again; this keeps the notes
        # from showing a "first not found" that no longer applies.
        note.pop("not_found_at", None)
    runner._generation_note("submission_needs_reconciliation")
    if age >= UNRESOLVED_ALERT_AFTER_S and not note.get("alerted"):
        note["alerted"] = True
        logger.error(
            "hosted_submission_unresolved",
            extra={
                "job_id": lease.job_id,
                "attempt_id": lease.attempt_id,
                "age_s": int(age),
                "answer": "not_found" if missing else "unknown",
            },
        )
    return runner._summary(
        runner.queue.release(
            lease,
            retry_after_s=retry_after_s(age),
            error_code=NOT_FOUND if missing else "submission_needs_reconciliation",
            result_patch={NOTE: note},
        )
    )


def _never_accepted(runner, job, lease):
    if job["status"] == "cancel_requested":
        summary = runner._summary(
            runner.queue.confirm_cancel(
                lease, upstream_stopped=True, actual_cost_microusd=0
            )
        )
    else:
        summary = runner._fail(
            job, lease, NEVER_ACCEPTED, actual_cost_microusd=0, upstream_stopped=True
        )
    # Only once the fenced write has ended the attempt.
    runner._generation_finish(lease, "failure", error_code=NEVER_ACCEPTED)
    return summary
