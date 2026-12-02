"""Stale picture and voice holds end once, from the request's own receipts.

Real temporary ledger and receipts, fake picture and voice models. A request that
stopped mid-way is released as stale_unattached, a delivered one is captured, and
anything unproven stays open.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import time
import unittest
from unittest.mock import patch

from sqlalchemy import func, insert, select

from studio_platform import (
    credits,
    service_credits as service,
    service_credits_recovery as recovery,
    speech_provider,
)
from studio_platform.credit_schema import accounts, entries
from studio_platform.guided import receipts
from studio_platform.identity_schema import users
from studio_platform.speech_requests import SpeechRequest
from studio_platform.story_chat_images import GeminiImageClient
import test_service_credit_core as core_fixtures
import test_speech_billing as speech_fixtures
import test_speech_credit_core as speech_core_fixtures
import test_story_chat_image_credits as image_fixtures
from test_speech import mp3

OLD = service.STALE_AFTER_SECONDS + 60
NOTHING = {"captured": 0, "released": 0, "left_open": 0}


class Stopped(RuntimeError):
    """Stands in for the API process ending in the middle of a request."""


class RouteRecovery:
    """Shared helpers for the HTTP-level cases (real app, real ledger)."""

    policy = image_fixtures.RealCreditImageTests.policy
    balance = image_fixtures.RealCreditImageTests.balance

    def sweep(self, age=OLD):
        """Run the pass as the controller would, `age` seconds from now."""
        clock = self.repo.clock
        self.repo.clock = lambda: clock() + age
        try:
            return recovery.sweep(self.repo)
        finally:
            self.repo.clock = clock

    def provider_takes(self, seconds):
        """The fake provider call returns after `seconds` on the ledger clock."""
        clock = self.repo.clock
        self.addCleanup(setattr, self.repo, "clock", clock)

        def wait():
            self.repo.clock = lambda: clock() + seconds

        return wait

    def sweep_inside_attach(self, prefix):
        """Recovery settles the hold while the request waits inside its attach edit."""
        original, swept = self.app.state.guided.mutate, []

        def stalled(principal, project_id, body, key=None, **kwargs):
            if key and key.startswith(prefix):
                swept.append(self.sweep())
            return original(principal, project_id, body, key, **kwargs)

        self.app.state.guided.mutate = stalled
        self.addCleanup(setattr, self.app.state.guided, "mutate", original)
        return swept

    def rows(self, service_name):
        with self.repo.engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(entries)
                    .where(entries.c.reference_type == service_name)
                    .order_by(entries.c.created_at)
                ).mappings()
            ]

    def assert_ledger_adds_up(self):
        with self.repo.engine.connect() as connection:
            amount, held = connection.execute(
                select(func.sum(entries.c.amount), func.sum(entries.c.held_delta))
            ).one()
            account = connection.execute(select(accounts)).mappings().one()
        self.assertEqual((account["balance"], account["held"]), (amount, held))

    def counted_today(self):
        with self.repo.engine.connect() as connection:
            owner = connection.execute(select(users.c.owner)).scalar_one()
            return credits.daily_projection(
                connection, self.tenant, owner, self.repo.clock()
            )

    def assert_released_once(self, service_name, reference, credits_held):
        hold, release = self.rows(service_name)
        self.assertEqual((hold["kind"], hold["held_delta"]), ("hold", credits_held))
        self.assertEqual(
            {
                key: release[key]
                for key in (
                    "kind",
                    "reason",
                    "amount",
                    "held_delta",
                    "balance_after",
                    "held_after",
                    "reference_id",
                    "idempotency_key",
                    "actor",
                    "price_revision",
                )
            },
            {
                "kind": "release",
                "reason": "stale_unattached",
                "amount": 0,
                "held_delta": -credits_held,
                "balance_after": 100,
                "held_after": 0,
                "reference_id": reference,
                "idempotency_key": reference + ":release",
                "actor": hold["actor"],
                "price_revision": hold["price_revision"],
            },
        )
        self.assert_ledger_adds_up()


class PictureHoldRecoveryTests(RouteRecovery, unittest.TestCase):
    draw = image_fixtures.RealCreditImageTests.draw

    def setUp(self):
        image_fixtures.RealCreditImageTests.setUp(self)
        self.policy(True)

    def code(self, response):
        return response.json()["detail"]["code"]

    def stop_while_drawing(self, request_id):
        def stop():
            raise Stopped()

        self.images.during = stop
        try:
            response = self.draw(request_id)
        except Stopped:
            return
        self.assertEqual(response.status_code, 500, response.text)

    def stop_at_the_start_fence(self, request_id):
        original = self.app.state.guided.mutate

        def stop(principal, project_id, body, key=None, **kwargs):
            if key and key.startswith("story-chat-image-start-"):
                raise Stopped()
            return original(principal, project_id, body, key, **kwargs)

        self.app.state.guided.mutate = stop
        try:
            response = self.draw(request_id)
        except Stopped:
            return
        else:
            self.assertEqual(response.status_code, 500, response.text)
        finally:
            self.app.state.guided.mutate = original

    def test_stop_while_drawing_is_released_once_and_the_replay_is_final(self):
        self.stop_while_drawing("pic-stop-0001")
        self.assertEqual(self.balance(), (100, 5))
        self.assertEqual(self.counted_today(), 5)
        self.assertEqual(
            self.code(self.draw("pic-stop-0001")), "story_chat_image_in_progress"
        )
        # A young hold may still belong to a running request: nothing moves.
        self.assertEqual(self.sweep(age=0), NOTHING)
        self.assertEqual(self.sweep(age=service.STALE_AFTER_SECONDS - 60), NOTHING)
        self.assertEqual(self.balance(), (100, 5))

        self.assertEqual(self.sweep(), {**NOTHING, "released": 1})
        self.assertEqual(self.balance(), (100, 0))
        self.assertEqual(self.counted_today(), 0)
        self.assert_released_once(
            "story_chat_image", "story_chat_image:pic-stop-0001", 5
        )
        # A second pass finds nothing and writes nothing.
        self.assertEqual(self.sweep(), NOTHING)
        self.assertEqual(len(self.rows("story_chat_image")), 2)

        replay = self.draw("pic-stop-0001")
        self.assertEqual(replay.status_code, 409, replay.text)
        self.assertEqual(self.code(replay), "story_chat_image_released")
        self.assertEqual(len(self.images.calls), 1)
        # The credits are usable again under a new request id.
        fresh = self.draw("pic-stop-0002")
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(self.balance(), (95, 0))
        self.assert_ledger_adds_up()

    def test_stop_before_the_start_fence_is_released_without_a_binding(self):
        self.stop_at_the_start_fence("pic-fence-0001")
        self.assertEqual(self.balance(), (100, 5))
        self.assertEqual(self.images.calls, [])
        self.assertEqual(
            self.code(self.draw("pic-fence-0001")), "story_chat_image_in_progress"
        )
        self.assertEqual(self.sweep(age=service.STALE_AFTER_SECONDS - 60), NOTHING)
        self.assertEqual(self.sweep(), {**NOTHING, "released": 1})
        self.assertEqual(self.sweep(), NOTHING)
        self.assert_released_once(
            "story_chat_image", "story_chat_image:pic-fence-0001", 5
        )
        replay = self.draw("pic-fence-0001")
        self.assertEqual(replay.status_code, 409, replay.text)
        self.assertEqual(self.code(replay), "story_chat_image_released")
        self.assertEqual(self.images.calls, [])

    def test_delivered_picture_with_a_lost_capture_is_captured_not_released(self):
        original = service.service_capture
        calls = []

        def lost_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise credits.CreditError("credit_service_unavailable", 503)
            return original(*args, **kwargs)

        with patch.object(service, "service_capture", lost_once):
            first = self.draw("pic-kept-0001")
            self.assertEqual(first.status_code, 503, first.text)
            self.assertEqual(self.balance(), (100, 5))
            self.assertEqual(self.sweep(age=0), NOTHING)
            self.assertEqual(self.sweep(), {**NOTHING, "captured": 1})
        self.assertEqual(self.balance(), (95, 0))
        self.assertEqual(
            [row["kind"] for row in self.rows("story_chat_image")], ["hold", "capture"]
        )
        self.assertEqual(self.sweep(), NOTHING)
        replay = self.draw("pic-kept-0001")
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(self.balance(), (95, 0))
        self.assertEqual(len(self.images.calls), 1)
        self.assert_ledger_adds_up()

    def test_settled_requests_are_never_touched(self):
        self.assertEqual(self.draw("pic-done-0001").status_code, 200)
        self.images.fail = image_fixtures.ImageError("image_not_returned", 422)
        self.assertEqual(self.draw("pic-done-0002").status_code, 422)
        self.images.fail = None
        before = self.rows("story_chat_image")
        self.assertEqual(self.sweep(), NOTHING)
        self.assertEqual(self.rows("story_chat_image"), before)
        self.assertEqual(self.balance(), (95, 0))

    def test_a_request_past_its_deadline_never_attaches(self):
        self.images.during = self.provider_takes(service.ATTACH_DEADLINE_SECONDS - 60)
        slow = self.draw("pic-slow-0001")
        self.assertEqual(slow.status_code, 200, slow.text)
        self.assertEqual(self.balance(), (95, 0))
        self.images.during = self.provider_takes(service.ATTACH_DEADLINE_SECONDS + 1)
        late = self.draw("pic-late-0001")
        self.assertEqual(late.status_code, 504, late.text)
        self.assertIs(late.json()["detail"]["nothing_charged"], True)
        self.assertEqual(len(self.images.calls), 2)
        self.assertEqual(self.balance(), (95, 0))
        self.assertEqual(
            [(row["kind"], row["reason"]) for row in self.rows("story_chat_image")][2:],
            [("hold", "Story image reserved"), ("release", "stale_unattached")],
        )
        self.assert_ledger_adds_up()
        with self.repo.engine.connect() as connection:
            keys = set(connection.execute(select(receipts.c.key)).scalars())
        self.assertIn("story-chat-image-start-pic-late-0001", keys)
        self.assertNotIn("story-chat-image-pic-late-0001", keys)
        project = self.client.get("/v1/projects/" + self.story["project_id"]).json()
        self.assertNotIn(
            "image-pic-late-0001", [e["id"] for e in project["project"]["entities"]]
        )
        self.assertEqual(self.sweep(), NOTHING)
        self.assertEqual(
            self.code(self.draw("pic-late-0001")), "story_chat_image_released"
        )

    def test_a_request_stalled_inside_its_attach_edit_never_lands(self):
        # Past every check before the edit, the request stalls (a lock wait, a
        # paused process) while recovery releases its hold. The edit refuses.
        swept = self.sweep_inside_attach("story-chat-image-pic-")
        late = self.draw("pic-stall-0001")
        self.assertEqual(swept, [{**NOTHING, "released": 1}])
        self.assertEqual(late.status_code, 504, late.text)
        self.assertIs(late.json()["detail"]["nothing_charged"], True)
        self.assertEqual(self.balance(), (100, 0))
        self.assert_released_once(
            "story_chat_image", "story_chat_image:pic-stall-0001", 5
        )
        with self.repo.engine.connect() as connection:
            keys = set(connection.execute(select(receipts.c.key)).scalars())
        self.assertNotIn("story-chat-image-pic-stall-0001", keys)
        project = self.client.get("/v1/projects/" + self.story["project_id"]).json()
        self.assertNotIn(
            "image-pic-stall-0001", [e["id"] for e in project["project"]["entities"]]
        )
        self.assertEqual(
            self.code(self.draw("pic-stall-0001")), "story_chat_image_released"
        )

    def test_a_late_refusal_whose_release_fails_does_not_claim_nothing_charged(self):
        self.images.during = self.provider_takes(service.ATTACH_DEADLINE_SECONDS + 1)
        with patch.object(
            service,
            "service_release",
            side_effect=credits.CreditError("credit_service_unavailable", 503),
        ):
            late = self.draw("pic-late-0002")
        self.assertEqual(late.status_code, 504, late.text)
        self.assertNotIn("nothing_charged", late.json()["detail"])
        self.assertEqual(self.balance(), (100, 5))
        self.assertEqual(self.sweep(), {**NOTHING, "released": 1})
        self.assertEqual(self.balance(), (100, 0))


class VoiceHoldRecoveryTests(RouteRecovery, unittest.TestCase):
    payload = speech_fixtures.SpeechBillingTests.payload
    speak = speech_fixtures.SpeechBillingTests.speak

    @classmethod
    def setUpClass(cls):
        cls.audio = mp3()

    def setUp(self):
        speech_fixtures.SpeechBillingTests.setUp(self)

    def test_stop_during_the_voice_call_is_released_once_and_the_replay_is_final(
        self,
    ):
        self.adapter.fail = speech_provider.SpeechError("speech_provider_timeout", 504)
        # The process ends before the request can release its own hold.
        with patch.object(SpeechRequest, "release", return_value=False):
            first = self.speak()
        self.assertEqual(first.status_code, 504, first.text)
        self.adapter.fail = None
        self.assertEqual(self.balance(), (100, 2))
        self.assertEqual(self.counted_today(), 2)
        self.assertEqual(self.speak().json()["detail"]["code"], "speech_in_progress")
        self.assertEqual(self.sweep(age=0), NOTHING)
        self.assertEqual(self.sweep(age=service.STALE_AFTER_SECONDS - 60), NOTHING)
        self.assertEqual(self.balance(), (100, 2))

        self.assertEqual(self.sweep(), {**NOTHING, "released": 1})
        self.assertEqual(self.balance(), (100, 0))
        self.assertEqual(self.counted_today(), 0)
        self.assert_released_once("speech", "speech:speech-paid-0001", 2)
        self.assertEqual(self.sweep(), NOTHING)
        self.assertEqual(len(self.rows("speech")), 2)

        replay = self.speak()
        self.assertEqual(replay.status_code, 409, replay.text)
        self.assertEqual(replay.json()["detail"]["code"], "speech_released")
        self.assertIs(replay.json()["detail"]["nothing_charged"], True)
        self.assertEqual(len(self.adapter.calls), 1)
        fresh = self.speak("speech-paid-0002")
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(self.balance(), (98, 0))
        self.assert_ledger_adds_up()

    def test_delivered_voice_with_a_lost_capture_is_captured_not_released(self):
        with patch.object(
            service,
            "service_capture",
            side_effect=credits.CreditError("credit_service_unavailable", 503),
        ):
            first = self.speak()
        self.assertEqual(first.status_code, 503, first.text)
        self.assertEqual(self.balance(), (100, 2))
        self.assertEqual(self.sweep(age=0), NOTHING)
        self.assertEqual(self.sweep(), {**NOTHING, "captured": 1})
        self.assertEqual(self.balance(), (98, 0))
        self.assertEqual(
            [row["kind"] for row in self.rows("speech")], ["hold", "capture"]
        )
        self.assertEqual(self.sweep(), NOTHING)
        replay = self.speak()
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(self.balance(), (98, 0))
        self.assertEqual(len(self.adapter.calls), 1)
        self.assert_ledger_adds_up()

    def slow_voice(self, seconds):
        wait, original = self.provider_takes(seconds), self.adapter.synthesize

        def synthesize(*args):
            wait()
            return original(*args)

        return patch.object(self.adapter, "synthesize", side_effect=synthesize)

    def test_a_request_past_its_deadline_never_attaches(self):
        with self.slow_voice(service.ATTACH_DEADLINE_SECONDS + 1):
            late = self.speak()
        self.assertEqual(late.status_code, 502, late.text)
        self.assertEqual(late.json()["detail"]["code"], "speech_store_failed")
        self.assertIs(late.json()["detail"]["nothing_charged"], True)
        self.assertEqual(self.balance(), (100, 0))
        self.assert_released_once("speech", "speech:speech-paid-0001", 2)
        with self.repo.engine.connect() as connection:
            keys = set(connection.execute(select(receipts.c.key)).scalars())
        self.assertNotIn("speech-v1:attach:speech-paid-0001", keys)
        self.assertEqual(self.sweep(), NOTHING)
        self.assertEqual(self.speak().json()["detail"]["code"], "speech_released")

    def test_a_request_stalled_inside_its_attach_edit_never_lands(self):
        swept = self.sweep_inside_attach("speech-v1:attach:")
        late = self.speak()
        self.assertEqual(swept, [{**NOTHING, "released": 1}])
        self.assertEqual(late.status_code, 502, late.text)
        self.assertEqual(late.json()["detail"]["code"], "speech_store_failed")
        self.assertIs(late.json()["detail"]["nothing_charged"], True)
        self.assertEqual(self.balance(), (100, 0))
        self.assert_released_once("speech", "speech:speech-paid-0001", 2)
        with self.repo.engine.connect() as connection:
            keys = set(connection.execute(select(receipts.c.key)).scalars())
        self.assertNotIn("speech-v1:attach:speech-paid-0001", keys)
        self.assertEqual(self.speak().json()["detail"]["code"], "speech_released")

    def test_free_requests_have_no_deadline_and_no_hold(self):
        self.policy(False)
        with self.slow_voice(service.ATTACH_DEADLINE_SECONDS + 1):
            self.assertEqual(self.speak().status_code, 200)
        self.assertEqual(self.rows("speech"), [])
        self.assertEqual(self.sweep(), NOTHING)


class HoldRecoveryCoreTests(unittest.TestCase):
    """Ledger-level cases: races, unproven evidence and the interval gate."""

    def setUp(self):
        self.f = core_fixtures.ServiceCreditTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.addCleanup(self.f.tearDown)
        self.repo, self.scope = self.f.repo, self.f.scope

    def start(self, binding=None, project_id=None, **changes):
        """The immutable start receipt the picture route writes before drawing."""
        binding = binding or self.f.binding
        marker = {
            "card_id": binding["card_id"],
            "at": "2026-10-23T10:00:00.000Z",
            "input_hash": binding["input_hash"],
            "charged": True,
            **changes,
        }
        requests = {binding["request_id"]: marker}
        with self.repo.transaction() as connection:
            connection.execute(
                insert(receipts).values(
                    tenant=self.scope.tenant_id,
                    owner=self.scope.owner_id,
                    actor=self.scope.actor_id,
                    project_id=project_id or self.scope.project_id,
                    key="story-chat-image-start-" + binding["request_id"],
                    fingerprint="5" * 64,
                    created_at=self.f.now,
                    response={
                        "id": self.scope.project_id,
                        "version": 2,
                        "project": {
                            "entities": [],
                            "journey": {"storyChat": {"imageRequests": requests}},
                        },
                    },
                )
            )

    def hold(self, request_id, **start):
        """One more charged picture request with its hold and start receipt."""
        self.f.binding = {**self.f.binding, "request_id": request_id}
        self.f.reference = "story_chat_image:" + request_id
        self.f.call(service.service_hold)
        self.start(**start)
        self.f.now += 1

    def grow_old(self, seconds=OLD):
        self.f.now += seconds

    def together(self, *operations):
        def run(operation):
            try:
                return operation()
            except credits.CreditError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            return list(pool.map(run, operations))

    def terminals(self):
        with self.repo.engine.connect() as connection:
            return [
                (row["kind"], row["reason"])
                for row in connection.execute(
                    select(entries).where(entries.c.kind.in_(("capture", "release")))
                ).mappings()
            ]

    def test_bounds_keep_recovery_clear_of_a_running_request(self):
        longest_call = GeminiImageClient(lambda: None).timeout.read
        self.assertGreaterEqual(service.ATTACH_DEADLINE_SECONDS, 4 * longest_call)
        self.assertGreaterEqual(
            service.STALE_AFTER_SECONDS, 3 * service.ATTACH_DEADLINE_SECONDS
        )

    def test_the_age_bound_is_enforced_under_the_lock_not_only_by_the_prefilter(self):
        self.f.call(service.service_hold)
        self.start()
        hold = {
            "tenant": self.scope.tenant_id,
            "owner": self.scope.owner_id,
            "actor": self.scope.actor_id,
            "service": "story_chat_image",
            "reference": self.f.reference,
        }
        self.assertIsNone(recovery.settle(self.repo, hold))
        with self.repo.transaction() as connection:
            self.assertIsNone(
                service.release_unstarted(
                    connection,
                    self.repo,
                    self.scope.tenant_id,
                    self.scope.owner_id,
                    self.f.reference,
                )
            )
        self.assertEqual(self.f.totals(), (100, 5, 2))
        self.grow_old()
        self.assertEqual(recovery.settle(self.repo, hold), "released")
        self.assertIsNone(recovery.settle(self.repo, hold))
        self.assertEqual(self.f.totals(), (100, 0, 3))

    def test_release_then_a_late_completion_can_never_also_capture(self):
        self.f.call(service.service_hold)
        self.start()
        self.grow_old()
        self.assertEqual(recovery.sweep(self.repo), {**NOTHING, "released": 1})
        # The deadline stops a real request here; even without it the ledger refuses.
        self.f.attach()
        with self.assertRaisesRegex(credits.CreditError, "credit_terminal_conflict"):
            self.f.call(service.service_capture)
        self.assertEqual(self.terminals(), [("release", "stale_unattached")])
        self.assertEqual(self.f.totals(), (100, 0, 3))

    def test_sweep_racing_a_late_capture_ends_in_one_capture(self):
        self.f.call(service.service_hold)
        self.start()
        self.f.attach()
        self.grow_old()
        self.together(
            lambda: self.f.call(service.service_capture),
            lambda: recovery.sweep(self.repo),
            lambda: recovery.sweep(self.repo),
        )
        self.assertEqual([kind for kind, _ in self.terminals()], ["capture"])
        self.assertEqual(self.f.totals(), (95, 0, 3))

    def test_sweep_racing_the_requests_own_release_ends_in_one_release(self):
        self.f.call(service.service_hold)
        self.start()
        self.grow_old()
        self.together(
            lambda: self.f.call(service.service_release, reason="provider_failed"),
            lambda: recovery.sweep(self.repo),
            lambda: recovery.sweep(self.repo),
        )
        self.assertEqual([kind for kind, _ in self.terminals()], ["release"])
        self.assertEqual(self.f.totals(), (100, 0, 3))

    def test_unproven_holds_stay_open_and_do_not_block_others(self):
        # Hold one: its start receipt froze other material than the hold did.
        self.f.call(service.service_hold)
        self.start(input_hash="b" * 64)
        # Hold two: an attachment exists without a start receipt (old history).
        second = {**self.f.binding, "request_id": "request_5678"}
        self.f.binding, self.f.reference = second, "story_chat_image:request_5678"
        self.f.call(service.service_hold)
        self.f.attach()
        # Hold three: the start receipt says the request was free.
        third = {**second, "request_id": "request_9012"}
        self.f.binding, self.f.reference = third, "story_chat_image:request_9012"
        self.f.call(service.service_hold)
        self.start(charged=False)
        # Hold four: delivered, but the stored picture is not ready.
        fourth = {**second, "request_id": "request_3456"}
        self.f.binding, self.f.reference = fourth, "story_chat_image:request_3456"
        self.f.project["entities"] = self.f.project["entities"][:1]
        self.f.call(service.service_hold)
        self.start()
        self.f.attach(status="pending")
        # Hold five is plainly dead and is the only one released.
        fifth = {**second, "request_id": "request_7890"}
        self.f.binding, self.f.reference = fifth, "story_chat_image:request_7890"
        self.f.call(service.service_hold)
        self.start()
        self.grow_old()
        with self.assertLogs(recovery.__name__, "WARNING") as logs:
            counts = recovery.sweep(self.repo)
        self.assertEqual(counts, {"captured": 0, "released": 1, "left_open": 4})
        self.assertEqual(self.terminals(), [("release", "stale_unattached")])
        self.assertEqual(self.f.totals(), (100, 20, 7))
        self.assertNotIn(self.scope.owner_id, "".join(logs.output))

    def small_batches(self, size=3):
        """Fetch `size` holds at a time, however the query's limit is passed."""
        stack = ExitStack()
        stack.enter_context(patch.object(recovery, "BATCH", size))
        stack.enter_context(
            patch.dict(recovery.stale_holds.__kwdefaults__, {"limit": size})
        )
        return stack

    def test_holds_it_cannot_prove_never_keep_newer_ones_waiting(self):
        for number in range(4):
            self.hold(f"request_bad{number}", input_hash="b" * 64)
        self.hold("request_dead1")
        self.hold("request_dead2")
        self.grow_old()
        with self.small_batches(), self.assertLogs(recovery.__name__):
            counts = recovery.sweep(self.repo)
        self.assertEqual(counts, {"captured": 0, "released": 2, "left_open": 4})
        self.assertEqual(self.f.totals(), (100, 20, 9))

    def test_a_pass_out_of_time_resumes_where_it_stopped_and_then_wraps(self):
        for number in range(4):
            self.hold(f"request_bad{number}", input_hash="b" * 64)
        self.hold("request_dead1")
        self.hold("request_dead2")
        self.grow_old()
        ticks, state = iter(range(1000)), {}

        def run():
            # Each look at the time costs one tick: two holds per pass.
            return recovery.sweep(
                self.repo, state, budget_s=1, clock=lambda: next(ticks)
            )

        with self.small_batches(), self.assertLogs(recovery.__name__):
            passes = [run() for _ in range(4)]
        self.assertEqual(
            passes,
            [
                {**NOTHING, "left_open": 2},
                {**NOTHING, "left_open": 2},
                {**NOTHING, "released": 2},
                {**NOTHING, "left_open": 2},
            ],
        )
        self.assertEqual(self.f.totals(), (100, 20, 9))

    def test_a_pass_with_no_time_left_still_moves_the_cursor_by_one(self):
        for number in range(3):
            self.hold(f"request_bad{number}", input_hash="b" * 64)
        self.hold("request_dead1")
        self.grow_old()
        state = {}
        with self.small_batches(2), self.assertLogs(recovery.__name__):
            passes = [recovery.sweep(self.repo, state, budget_s=-1) for _ in range(4)]
        self.assertEqual(passes[:3], [{**NOTHING, "left_open": 1}] * 3)
        self.assertEqual(passes[3], {**NOTHING, "released": 1})

    def test_count_says_when_it_stopped_before_the_newest_hold(self):
        for number in range(3):
            self.hold(f"request_dead{number}")
        self.grow_old()
        with self.small_batches(2):
            partial = recovery.count(self.repo, budget_s=-1)
            whole = recovery.count(self.repo)
        self.assertEqual(partial, {**NOTHING, "released": 1, "complete": False})
        self.assertEqual(whole, {**NOTHING, "released": 3, "complete": True})
        self.assertEqual(self.terminals(), [])

    def test_a_request_that_settles_after_the_prefilter_is_left_alone(self):
        self.hold("request_own1")
        self.f.attach()
        delivered = self.f.reference, self.f.binding
        self.hold("request_own2")
        self.grow_old()
        with self.repo.engine.connect() as connection:
            found = recovery.stale_holds(connection, self.repo.clock())
        self.assertEqual(len(found), 2)
        # Both requests end on their own between the prefilter and settle().
        self.f.call(service.service_release, reason="provider_failed")
        self.f.reference, self.f.binding = delivered
        self.f.call(service.service_capture)
        self.assertEqual(
            [recovery.settle(self.repo, hold) for hold in found], [None] * 2
        )
        self.assertEqual(
            sorted(self.terminals()),
            [("capture", "Story image captured"), ("release", "provider_failed")],
        )
        self.assertEqual(self.f.totals(), (95, 0, 5))

    def test_the_start_receipt_is_told_apart_by_the_hold_it_froze(self):
        # The same request id also started in another project of the owner.
        self.f.call(service.service_hold)
        self.start(project_id="project-2", card_id="character-two")
        self.start()
        self.grow_old()
        self.assertEqual(recovery.sweep(self.repo), {**NOTHING, "released": 1})
        self.assertEqual(self.f.totals(), (100, 0, 3))

    def test_two_start_receipts_that_both_fail_to_match_stay_open(self):
        self.f.call(service.service_hold)
        self.start(project_id="project-2")
        self.start(input_hash="b" * 64)
        self.grow_old()
        with self.assertLogs(recovery.__name__, "WARNING"):
            self.assertEqual(recovery.sweep(self.repo), {**NOTHING, "left_open": 1})
        self.assertEqual(self.f.totals(), (100, 5, 2))

    def test_count_reports_what_a_pass_would_do_and_writes_nothing(self):
        self.hold("request_dead1")
        self.hold("request_kept1")
        self.f.attach()
        self.hold("request_bad1", input_hash="b" * 64)
        self.grow_old()

        def rows():
            with self.repo.engine.connect() as connection:
                return connection.execute(
                    select(func.count()).select_from(entries)
                ).scalar_one()

        before = rows()
        counts = recovery.count(self.repo)
        self.assertEqual(
            counts, {"captured": 1, "released": 1, "left_open": 1, "complete": True}
        )
        self.assertEqual(rows(), before)
        self.assertEqual(self.terminals(), [])
        with self.assertLogs(recovery.__name__):
            self.assertEqual(
                recovery.sweep(self.repo),
                {"captured": 1, "released": 1, "left_open": 1},
            )

    def test_a_busy_owner_is_left_for_a_later_pass_on_postgres(self):
        if self.repo.engine.dialect.name != "postgresql":
            self.skipTest("lock waits are bounded on PostgreSQL only")
        from studio_platform.content_lifecycle import owner_reference_gate

        self.f.call(service.service_hold)
        self.start()
        self.grow_old()
        with self.repo.engine.connect() as busy:
            busy.begin()
            owner_reference_gate(busy, self.scope.tenant_id, self.scope.owner_id)
            started = time.monotonic()
            with self.assertLogs(recovery.__name__, "WARNING"):
                counts = recovery.sweep(self.repo)
            waited = time.monotonic() - started
            busy.rollback()
        self.assertEqual(counts, {**NOTHING, "left_open": 1})
        self.assertLess(waited, recovery.LOCK_TIMEOUT_MS / 1000 + 5)
        self.assertEqual(recovery.sweep(self.repo), {**NOTHING, "released": 1})

    def test_voice_hold_without_its_start_receipt_stays_open(self):
        voice = speech_core_fixtures.SpeechCreditTests()
        voice.setUp()
        self.addCleanup(voice.doCleanups)
        voice.call(service.service_hold)
        voice.f.now += OLD
        with self.assertLogs(recovery.__name__, "WARNING"):
            self.assertEqual(recovery.sweep(voice.repo), {**NOTHING, "left_open": 1})
        self.assertEqual(voice.f.totals(), (100, 2, 2))

    def test_sweeper_runs_once_per_interval_and_survives_a_failed_pass(self):
        self.f.call(service.service_hold)
        self.grow_old()
        ticks = [50.0]
        sweeper = recovery.Sweeper(self.repo, clock=lambda: ticks[0])
        self.assertEqual(sweeper.sweep_if_due(), {**NOTHING, "released": 1})
        ticks[0] += recovery.SWEEP_SECONDS - 1
        self.assertIsNone(sweeper.sweep_if_due())
        ticks[0] += 1
        self.assertEqual(sweeper.sweep_if_due(), NOTHING)
        ticks[0] += recovery.SWEEP_SECONDS
        with (
            patch.object(recovery, "sweep", side_effect=OSError("down")),
            self.assertLogs(recovery.__name__, "WARNING"),
        ):
            self.assertIsNone(sweeper.sweep_if_due())
        self.assertEqual(self.f.totals(), (100, 0, 3))


if __name__ == "__main__":
    unittest.main()
