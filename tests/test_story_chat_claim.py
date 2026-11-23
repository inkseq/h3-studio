"""One model call per story chat turn id (#1186): claims, expiry and the turn deadline."""

import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from studio_platform import story_chat_claim
from studio_platform.api import create_app
from studio_platform.google_chat import ChatError, GoogleChatClient
from studio_platform.settings import Settings
from studio_platform.story_chat_stream import TURN_SECONDS, planned
from test_story_chat import CAST
from test_platform_repository import LedgerCase
from test_story_chat_stream import StreamingModel, events

QUIET = {"reply": "Noted.", "chips": [], "actions": []}


class TurnClaimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        settings = Settings(
            Path(self.tmp.name), auth_mode="local-test", story_chat_enabled=True
        )
        self.model = StreamingModel()
        self.app = create_app(settings, story_chat_client=self.model)
        self.addCleanup(self.app.state.repository.engine.dispose)
        self.client = TestClient(self.app)
        self.client.post("/api/auth/login", json={"username": "superdan"})
        chat = self.client.post("/v1/story-chats", json={"language": "en"})
        self.project = chat.json()["project_id"]

    def post(self, turn_id="turn-0001", text="Hi"):
        return self.client.post(
            f"/v1/story-chats/{self.project}/turns",
            json={"turn_id": turn_id, "text": text},
        )

    def stream(self, turn_id="turn-0001", text="Hi"):
        with self.client.stream(
            "POST",
            f"/v1/story-chats/{self.project}/turns/stream",
            json={"turn_id": turn_id, "text": text},
        ) as response:
            return events(response.read().decode())

    def messages(self):
        return self.client.get(f"/v1/story-chats/{self.project}").json()["messages"]

    def test_a_resend_while_the_model_writes_never_calls_it_again(self):
        seen = {}

        def resend():
            seen["plain"] = self.post()
            seen["stream"] = self.stream()

        self.model.during = resend
        self.model.plans.append(CAST)
        first = self.post()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(len(self.model.calls), 1)
        plain = seen["plain"]
        self.assertEqual(plain.status_code, 409)
        self.assertEqual(plain.headers["retry-after"], "3")
        self.assertEqual(
            plain.json()["detail"],
            {"code": "story_chat_turn_in_progress", "retry_after": 3},
        )
        self.assertEqual(
            seen["stream"],
            [
                (
                    "error",
                    {
                        "status": 409,
                        "detail": {
                            "code": "story_chat_turn_in_progress",
                            "retry_after": 3,
                        },
                    },
                )
            ],
        )
        # Once stored, the same id replays the stored turn, still without a call.
        replay = self.post()
        self.assertEqual(replay.json()["turn"], first.json()["turn"])
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(len(self.messages()), 2)

    def test_a_streamed_turn_holds_the_claim_too(self):
        seen = {}
        self.model.during = lambda: seen.setdefault("plain", self.post())
        self.model.plans.append(CAST)
        name, done = self.stream()[-1]
        self.assertEqual(name, "done")
        self.assertEqual(seen["plain"].status_code, 409)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.post().json()["turn"], done["turn"])

    def test_another_turn_id_is_not_held_up(self):
        seen = {}

        def other():
            self.model.plans.append(QUIET)
            seen["other"] = self.post("turn-0002", "And more")

        self.model.during = other
        self.model.plans.append(CAST)
        first = self.post()
        self.assertEqual(seen["other"].status_code, 200, seen["other"].text)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(len(self.model.calls), 2)

    def test_a_failed_turn_releases_its_claim(self):
        self.model.plans += [ChatError("upstream_timeout", "timeout", 502), CAST]
        self.assertEqual(self.post().status_code, 502)
        again = self.post()
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(len(self.model.calls), 2)
        # A turn refused before the model (the turn limit) releases it as well.
        with mock.patch("studio_platform.story_chat_routes.MAX_TURNS", 1):
            self.assertEqual(self.post("turn-0002").status_code, 429)
        self.model.plans.append(QUIET)
        self.assertEqual(self.post("turn-0002").status_code, 200)

    def test_a_claim_left_by_a_dead_worker_expires(self):
        # The worker died between the claim and its release.
        with mock.patch.object(story_chat_claim, "release"):
            self.model.plans.append(ChatError("upstream_timeout", "timeout", 502))
            self.assertEqual(self.post().status_code, 502)
        self.model.plans.append(CAST)
        held = self.post()
        self.assertEqual(held.status_code, 409)
        self.assertEqual(len(self.model.calls), 1)
        later = time.time() + story_chat_claim.CLAIM_SECONDS + 1
        with mock.patch.object(story_chat_claim, "_now", return_value=later):
            taken = self.post()
        self.assertEqual(taken.status_code, 200, taken.text)
        self.assertEqual(len(self.model.calls), 2)

    def test_the_model_gets_one_deadline_for_the_whole_turn(self):
        self.model.plans.append(CAST)
        before = time.monotonic()
        self.stream()
        deadline = self.model.deadlines[-1]
        self.assertGreaterEqual(deadline, before + TURN_SECONDS)
        self.assertLessEqual(deadline, time.monotonic() + TURN_SECONDS)


class ClaimStoreTests(LedgerCase):
    """The claim rows alone; on PostgreSQL too when PLATFORM_TEST_DATABASE_URL is set."""

    def setUp(self):
        super().setUp()
        settings = SimpleNamespace(tenant_id=self.scope.tenant_id)
        self.app = SimpleNamespace(
            state=SimpleNamespace(repository=self.repo, settings=settings)
        )
        self.principal = SimpleNamespace(owner=self.scope.owner_id, actor_id="browser")

    def claim(self, turn_id="turn-0001"):
        return story_chat_claim.claim(self.app, self.principal, "p1", turn_id)

    def test_racing_claims_admit_exactly_one(self):
        results, start = [], threading.Barrier(6)

        def race():
            start.wait()
            try:
                results.append(self.claim())
            except HTTPException as error:
                results.append(error.detail["code"])

        threads = [threading.Thread(target=race) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        tokens = [r for r in results if r != "story_chat_turn_in_progress"]
        self.assertEqual(len(results), 6)
        self.assertEqual(len(tokens), 1, results)

    def test_release_drops_only_its_own_claim(self):
        token = self.claim()
        story_chat_claim.release(self.app, self.principal, "p1", "turn-0001", "other")
        with self.assertRaises(HTTPException):
            self.claim()
        story_chat_claim.release(self.app, self.principal, "p1", "turn-0001", token)
        self.assertTrue(self.claim())

    def test_expired_claims_are_pruned_on_the_next_write(self):
        self.claim("turn-0001")
        later = time.time() + story_chat_claim.CLAIM_SECONDS + 1
        with mock.patch.object(story_chat_claim, "_now", return_value=later):
            self.claim("turn-0002")
        scope = story_chat_claim._scope(self.app, self.principal)
        row = self.app.state.repository.get_document(scope, story_chat_claim.KIND, "p1")
        self.assertEqual(sorted(row["payload"]["claims"]), ["turn-0002"])


class TurnDeadlineTests(unittest.TestCase):
    def google(self, chunks):
        body = "".join("data: " + json.dumps(c) + "\r\n\r\n" for c in chunks)
        config = SimpleNamespace(
            base_url="https://generativelanguage.googleapis.com", api_key="k"
        )
        return GoogleChatClient(
            loader=lambda: config,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)),
        )

    def test_a_stream_past_its_deadline_stops(self):
        part = {"candidates": [{"content": {"parts": [{"text": '{"reply": "Hi"}'}]}}]}
        seen = []
        with self.assertRaises(ChatError) as caught:
            self.google([part]).generate_stream(
                "gemini-3.8-flash",
                [{"role": "user", "text": "x"}],
                "",
                on_text=seen.append,
                deadline=time.monotonic() - 1,
            )
        self.assertEqual(caught.exception.code, "upstream_timeout")
        self.assertEqual(seen, [])
        # Within the deadline the same stream completes.
        result = self.google([part]).generate_stream(
            "gemini-3.8-flash",
            [{"role": "user", "text": "x"}],
            "",
            deadline=time.monotonic() + 60,
        )
        self.assertEqual(result["text"], '{"reply": "Hi"}')

    def test_no_second_ask_once_the_deadline_has_passed(self):
        class Blocked:
            calls = 0

            def generate(self, *args, **kwargs):
                Blocked.calls += 1
                raise ChatError("empty_or_blocked", "blocked", 502)

        ask = (Blocked(), ("m", [], ""), {}, None, json.loads)
        with self.assertRaises(ChatError):
            planned(*ask, deadline=time.monotonic() - 1)
        self.assertEqual(Blocked.calls, 1)
        with self.assertRaises(ChatError):
            planned(*ask, deadline=time.monotonic() + 60)
        self.assertEqual(Blocked.calls, 3)


if __name__ == "__main__":
    unittest.main()
