"""Stale picture and voice holds end once, from the request's own receipts.

Real temporary ledger and receipts, fake picture and voice models. A request that
stopped mid-way is released as stale_unattached, a delivered one is captured, and
anything unproven stays open.
"""

from concurrent.futures import ThreadPoolExecutor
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

    def start(self, binding=None, **changes):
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
                    project_id=self.scope.project_id,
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
