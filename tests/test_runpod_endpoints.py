"""RunPod endpoint worker limit (#1369) against a fake GraphQL API; no network."""

import json
import unittest

import httpx

from studio_platform.providers import runpod_endpoints
from studio_platform.providers.runpod_endpoints import (
    READ_SECONDS,
    ZERO_READ_SECONDS,
    ZERO_TRUST_SECONDS,
    read_workers_max,
    workers_max,
)

KEY = "k" * 32


def clear():
    runpod_endpoints._endpoints.clear()
    runpod_endpoints._watched.clear()


def account(*rows, status=200):
    """A transport answering as the account whose endpoints are `rows`."""
    seen = []

    def handle(request):
        seen.append(request)
        if isinstance(status, Exception):
            raise status
        return httpx.Response(status, json={"data": {"myself": {"endpoints": rows}}})

    return httpx.MockTransport(handle), seen


class ReadTests(unittest.TestCase):
    def test_one_read_only_query_with_the_key_in_the_header(self):
        transport, seen = account(
            {"id": "other", "workersMax": 3}, {"id": "abc123", "workersMax": 0}
        )
        self.assertEqual(read_workers_max(KEY, "abc123", transport=transport), 0)
        self.assertEqual(read_workers_max(KEY, "other", transport=transport), 3)
        request = seen[0]
        self.assertEqual(str(request.url), "https://api.runpod.io/graphql")
        self.assertEqual(request.headers["authorization"], "Bearer " + KEY)
        query = json.loads(request.content)["query"]
        self.assertTrue(query.startswith("query "))
        self.assertNotIn("mutation", query)
        self.assertNotIn(KEY, str(request.url) + request.content.decode())

    def test_an_answer_that_does_not_name_the_limit_is_unknown(self):
        row = {"id": "abc123", "workersMax": 3}
        cases = (
            account(row, status=400),  # A GraphQL validation error.
            account(row, status=401),
            account(row, status=503),
            account(row, status=httpx.ConnectTimeout("lost")),
            account({"id": "other", "workersMax": 0}),  # Not this account's.
            account({"id": "abc123", "workersMax": None}),
            account({"id": "abc123", "workersMax": True}),
            account({"id": "abc123", "workersMax": -1}),
            account({"id": "abc123"}),
            (httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")), []),
            (httpx.MockTransport(lambda r: httpx.Response(200, json={})), []),
        )
        for transport, _ in cases:
            self.assertIsNone(read_workers_max(KEY, "abc123", transport=transport))


class CacheTests(unittest.TestCase):
    def setUp(self):
        clear()
        self.addCleanup(clear)
        self.answers, self.reads = [], 0

    def reader(self, api_key, endpoint_id):
        self.reads += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def limit(self, now):
        return workers_max(KEY, "abc123", now, reader=self.reader)

    def since(self):
        return runpod_endpoints._endpoints["abc123"]["zero_since"]

    def test_a_limit_above_zero_is_kept_for_five_minutes(self):
        self.answers = [3, 2]
        self.assertEqual(self.limit(1000), 3)
        self.assertEqual(self.limit(1000 + READ_SECONDS - 1), 3)
        self.assertEqual(self.reads, 1)
        self.assertEqual(self.limit(1000 + READ_SECONDS), 2)
        self.assertEqual(self.reads, 2)
        self.assertIsNone(self.since())

    def test_zero_is_read_again_soon_and_a_restored_endpoint_serves(self):
        self.answers = [0, 0, 3]
        self.assertEqual(self.limit(1000), 0)
        self.assertEqual(self.limit(1000 + ZERO_READ_SECONDS - 1), 0)
        self.assertEqual(self.reads, 1)  # A burst of submits costs one read.
        self.assertEqual(self.limit(1000 + ZERO_READ_SECONDS), 0)
        self.assertEqual(self.since(), 1000)  # The first read of 0, kept.
        self.assertEqual(self.limit(1000 + 2 * ZERO_READ_SECONDS), 3)
        self.assertIsNone(self.since())

    def test_a_failed_read_keeps_the_last_known_limit(self):
        self.answers = [None, 3, None, RuntimeError("secret text"), 0, None]
        self.assertIsNone(self.limit(0))  # Unknown from the start: never 0.
        # A failed read is not retried at once.
        self.assertIsNone(self.limit(READ_SECONDS - 1))
        self.assertEqual(self.limit(READ_SECONDS), 3)
        self.assertEqual(self.limit(2 * READ_SECONDS), 3)
        self.assertEqual(self.limit(3 * READ_SECONDS), 3)
        self.assertEqual(self.limit(4 * READ_SECONDS), 0)
        zero_at = 4 * READ_SECONDS
        # Known 0, then unreadable: still 0, and still the same episode.
        self.assertEqual(self.limit(zero_at + ZERO_READ_SECONDS), 0)
        self.assertEqual(self.since(), zero_at)
        self.assertEqual(self.answers, [])

    def test_a_zero_no_read_confirms_stops_refusing(self):
        # A restored endpoint must not stay refused while RunPod's API cannot
        # be read: the 0 lapses, /run is tried, and the episode is kept.
        self.answers = [0, None, None, None, None, None, 0, 2]
        self.assertEqual(self.limit(1000), 0)
        for step in range(1, ZERO_TRUST_SECONDS // ZERO_READ_SECONDS + 1):
            self.assertEqual(self.limit(1000 + step * ZERO_READ_SECONDS), 0)
        lapsed = 1000 + ZERO_TRUST_SECONDS + ZERO_READ_SECONDS
        self.assertIsNone(self.limit(lapsed))
        self.assertEqual(self.since(), 1000)  # The alert's episode stays.
        # A read that answers 0 again refuses again.
        self.assertEqual(self.limit(lapsed + ZERO_READ_SECONDS), 0)
        self.assertEqual(self.limit(lapsed + 2 * ZERO_READ_SECONDS), 2)
        self.assertEqual(self.answers, [])


class NameTests(unittest.TestCase):
    def test_the_job_error_and_the_alert_are_known_codes(self):
        from studio_platform import generation_diagnostics, telemetry
        from studio_platform.inference.protocol import (
            SubmissionRejected,
            rejection_code,
        )

        code = runpod_endpoints.SCALED_TO_ZERO
        self.assertEqual(rejection_code(SubmissionRejected(code)), code)
        # Any other adapter text stays inside the adapter.
        for other in ("runpod_enhance_run_refused", 7, None):
            error = SubmissionRejected() if other is None else SubmissionRejected(other)
            self.assertEqual(rejection_code(error), "submission_rejected")
        self.assertIn(code, telemetry.ERROR_CODES)
        self.assertIn(code, generation_diagnostics._WORKER_CODES)
        self.assertEqual(generation_diagnostics.failure_reason(code), code)
        self.assertEqual(generation_diagnostics.failure_stage(code), "submission")
        self.assertIn(runpod_endpoints.ALERT, telemetry.ERROR_CODES)


if __name__ == "__main__":
    unittest.main()
