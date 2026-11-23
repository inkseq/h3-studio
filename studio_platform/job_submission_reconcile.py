"""A hosted submission whose answer was lost: find it, end it, or keep asking.

The submit POST to a hosted vendor timed out or answered 5xx, so the job is
`submission_unknown` and its attempt has no vendor task id. Nothing is ever
submitted again. Each reconcile turn asks the adapter to look the ORIGINAL
submission up (`reconcile(tag)`), exactly as our own engines are asked, and
there are three answers:

- found (a task id): the worker records it and polls and collects as usual;
- `not_found`: the vendor's own read answered and holds no such submission.
  The turn records NOT_FOUND on the job. When the turn before recorded it too
  and NEVER_ACCEPTED_AFTER_S have passed since the POST, the job ends as
  failed with NEVER_ACCEPTED: `queue.fail` closes the attempt at zero cost and
  releases the credit hold in the same lease-fenced transaction;
- `unknown` (the read failed, or the adapter cannot look a submission up):
  the job stays unknown and is asked again less and less often, and every turn
  past UNRESOLVED_ALERT_AFTER_S logs an error. A time limit alone never ends
  it: a render the vendor did accept must be collected, not written off.

The decision reads only what is stored (the attempt's submission time and the
job's last recorded answer), the clock and this turn's answer, so replays and
restarts reach the same result, and the lease fence lets one worker write it.
"""

import logging

from .providers.hosted_models import BACKEND

logger = logging.getLogger(__name__)

NOT_FOUND = "hosted_submission_not_found"
NEVER_ACCEPTED = "hosted_submission_never_accepted"
# "Not found" must still be the vendor's answer this long after the POST. This
# is the longest hosted render deadline (Vivix): a request the vendor accepted
# late has long since appeared in its own read by then.
NEVER_ACCEPTED_AFTER_S = 1800
# Lookups thin out with the submission's age: half its age, within these.
RETRY_MIN_S = 30
RETRY_MAX_S = 600
# An unresolved submission older than this logs an error on every turn.
UNRESOLVED_ALERT_AFTER_S = 3600


def retry_after_s(age_s):
    return min(RETRY_MAX_S, max(RETRY_MIN_S, age_s / 2))


def unresolved(runner, job, lease, attempt, outcome):
    """One reconcile turn that found no task id; returns the worker's summary."""
    started = attempt["submission_started_at"]
    hosted = runner.backend.kind == BACKEND and started is not None
    age = runner.repo.clock() - started if hosted else None
    missing = hosted and outcome.state == "not_found"
    if missing and age >= NEVER_ACCEPTED_AFTER_S and job["error_code"] == NOT_FOUND:
        runner._generation_finish(lease, "failure", error_code=NEVER_ACCEPTED)
        if job["status"] == "cancel_requested":
            return runner._summary(
                runner.queue.confirm_cancel(
                    lease, upstream_stopped=True, actual_cost_microusd=0
                )
            )
        return runner._fail(
            job, lease, NEVER_ACCEPTED, actual_cost_microusd=0, upstream_stopped=True
        )
    runner._generation_note("submission_needs_reconciliation")
    if hosted and age >= UNRESOLVED_ALERT_AFTER_S:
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
            retry_after_s=retry_after_s(age) if hosted else 30,
            error_code=NOT_FOUND if missing else "submission_needs_reconciliation",
        )
    )
