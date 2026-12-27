"""Question lights depend on outstanding cards, never elapsed time or prose."""

import copy
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from test_runtime import Fake
from test_tasks import READY, A, B, T, U, log

from magai import config
from magai.desktop import Event, Merged, Routes
from magai.driver import Driver
from magai.model import Ledger, tag
from magai.sources import History

CARD = "call_" + "a" * 32
SECOND = "call_" + "b" * 32


def reply(key=CARD, index=0):
    return dict(
        questionItemId=json.dumps(["request_user_input_async", key, index]), answer="NEVER_RETAIN"
    )


def answer(*items):
    text = (
        "<send_user_message_question_reply>\n"
        + json.dumps(items)
        + "\n</send_user_message_question_reply>\n"
    )
    return dict(content=[dict(type="text", text=text)])


class Cards(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.b = Ledger()
        self.b.opened = 100
        self.t = self.b.begin("codex", A, T, "local", 101, "turn")
        self.h = sqlite3.connect(":memory:")
        self.addCleanup(self.h.close)
        self.h.execute(
            "create table thread_items(thread_id,turn_id,item_id,item_type,created_at_ms,item_json)"
        )
        self.hist = History(Path("."), self.b)

    def post(self, item, when, kind="userMessage", key=U, sid=A, turn=T):
        self.h.execute(
            "insert into thread_items values(?,?,?,?,?,?)",
            (
                sid,
                turn,
                key,
                kind,
                int(when * 1000),
                json.dumps(item) if not isinstance(item, str) else item,
            ),
        )

    def card(self, key=CARD, when=102, n=1, delivery="async"):
        self.post(
            dict(delivery=delivery, questions=[{"title": "NEVER_RETAIN"}] * n),
            when,
            "agentMessage",
            key,
        )

    def refresh(self, when, t=None):
        self.hist.detect_card(self.h, t or self.t, when)
        return self.b.choose(self.cfg, READY)

    def test_upgrade_existing_config(self):
        self.cfg["question_notice_seconds"] = 10
        self.cfg["timing"].update(
            question_gap_ms=280, question_pause_ms=1000, question_burst_ms=560
        )
        self.cfg["modes"].update(question="orange_question", waiting="orange_fast")
        self.cfg["timing"].update(fast_on_ms=150, fast_off_ms=150)
        self.cfg["timing"]["green_on_ms"] = 1350
        new = config.validate(self.cfg)
        self.assertNotIn("question_notice_seconds", new)
        self.assertNotIn("question", new["modes"])
        self.assertEqual(new["modes"]["waiting"], config.DEFAULT["modes"]["waiting"])
        for key in ("fast_on_ms", "fast_off_ms"):
            self.assertEqual(new["timing"][key], config.DEFAULT["timing"][key])
        self.assertEqual(new["timing"]["green_on_ms"], 1350)

    def test_existing_custom_wait_settings_preserved(self):
        for mode, on, off in [
            ("orange_fast", 190, 150),
            ("orange_fast_software", 170, 210),
            ("off", 150, 150),
        ]:
            old = copy.deepcopy(self.cfg)
            old["modes"].update(question="orange_question", waiting=mode)
            old["timing"].update(fast_on_ms=on, fast_off_ms=off)
            new = config.validate(old)
            self.assertEqual(new["modes"]["waiting"], mode)
            self.assertEqual((new["timing"]["fast_on_ms"], new["timing"]["fast_off_ms"]), (on, off))
            self.assertEqual(config.validate(copy.deepcopy(new)), new)

    def test_same_mode_beyond_expiry_and_reconnect(self):
        self.card()
        self.assertEqual(self.refresh(101.9), "running")
        for now in (102, 112, 162, 3300, 86400):
            self.assertEqual(self.refresh(now), "waiting")
            self.assertEqual(self.t.card_count, 1)
            self.assertEqual(self.t.state, "running")
            self.assertFalse(self.t.requests)
        restored = Ledger(json.loads(json.dumps(self.b.dump())))
        self.assertEqual(restored.choose(self.cfg, READY), "waiting")
        self.assertEqual(restored.card_count(self.cfg, READY), 1)
        self.assertFalse(self.b.seen(A))
        self.assertEqual(self.b.choose(self.cfg, {}), "idle")
        self.assertEqual(self.b.choose(self.cfg, READY), "waiting")

    def test_only_exact_new_reply_releases(self):
        self.card()
        self.post(answer(reply()), 101.9)
        self.post(answer(reply(SECOND)), 108)
        self.post(answer(reply()), 109, sid=B)
        self.post(answer(reply()), 110, turn=U)
        self.post(answer(reply(CARD, 1)), 111)
        self.post(dict(content=[dict(text="ordinary follow-up")]), 114)
        self.post({}, 115, "commandExecution")
        self.assertEqual(self.refresh(130), "waiting")
        self.post(answer(reply()), 132)
        self.assertEqual(self.refresh(133), "running")
        self.assertEqual(self.refresh(2100), "running")
        self.assertEqual(self.t.card_count, 0)

    def test_structured_card_without_delivery_marker(self):
        self.card(delivery=None)
        self.assertEqual(self.refresh(105), "waiting")

    def test_multiple_cards_and_partial_duplicate_answers(self):
        self.card(n=2)
        self.card(SECOND, 103)
        self.assertEqual(self.refresh(103), "waiting")
        self.assertEqual(self.t.card_count, 2)
        self.post(answer(reply(), reply()), 104)
        self.assertEqual(self.refresh(105), "waiting")
        self.assertEqual(self.t.card_count, 2)
        self.post(answer(reply(SECOND)), 106)
        self.assertEqual(self.refresh(107), "waiting")
        self.assertEqual(self.t.card_count, 1)
        self.post(answer(reply(CARD, 1)), 300)
        self.assertEqual(self.refresh(301), "running")

    def test_multi_answer_envelope(self):
        self.card(n=2)
        self.post(answer(reply(), reply(CARD, 1)), 105)
        self.assertEqual(self.refresh(106), "running")

    def test_led_only_receipt_is_scoped_and_persists(self):
        self.card()
        self.card(SECOND, 103)
        self.assertEqual(self.refresh(104), "waiting")
        first, second = self.t.public()["local_cards"]
        self.assertEqual(first["created"], 102)
        self.assertNotEqual(first["id"], second["id"])
        self.assertFalse(self.b.handle_card(self.t, "ffffffffffff", "manual"))
        self.assertTrue(self.b.handle_card(self.t, first["id"], "manual"))
        self.assertFalse(self.b.handle_card(self.t, first["id"], "manual"))
        self.assertEqual(self.t.public()["local_cards"], [second])
        self.b = Ledger(self.b.dump())
        self.t = self.b.find(A, T, "local")
        self.hist = History(Path("."), self.b)
        self.assertEqual(self.refresh(108), "waiting")
        self.assertEqual(self.t.public()["local_cards"], [second])
        self.post(answer(reply(SECOND)), 109)
        self.assertEqual(self.refresh(111), "running")
        self.card(CARD, 112)
        self.assertEqual(self.refresh(113), "waiting")
        self.assertNotEqual(first["id"], self.t.public()["local_cards"][0]["id"])
        self.b.move(self.t, "completed", 116, "test")
        self.assertNotIn("card_times", self.t.facts)
        self.assertNotIn("handled_cards", self.t.facts)
        self.assertNotIn("NEVER_RETAIN", str(self.b.dump()))

    def test_skipped_card_does_not_approve_or_release_another_turn(self):
        other = self.b.begin("work", B, U, "local", 101, "prompt")
        self.card()
        self.post({"questions": [{}]}, 102, "agentMessage", CARD, sid=B, turn=U)
        self.refresh(103)
        self.refresh(103, other)
        self.b.block(self.t, "real-approval", 104, "approval")
        token = self.t.public()["local_cards"][0]["id"]
        self.assertFalse(self.b.handle_card(other, token, "manual"))
        self.assertTrue(self.b.handle_card(self.t, token, "panel-closed"))
        self.assertEqual(self.refresh(105), "waiting")
        self.assertEqual(self.t.card_count, 0)
        self.assertEqual(other.card_count, 1)
        self.assertEqual(self.t.requests, ["real-approval"])
        self.assertEqual(self.t.state, "waiting")

    def test_async_card_with_id_only_in_json(self):
        self.post({"id": CARD, "questions": [{}]}, 102, "agentMessage", None)
        self.assertEqual(self.refresh(103), "waiting")
        self.post(answer(reply()), 104)
        self.assertEqual(self.refresh(105), "running")

    def test_independent_threads_do_not_release_each_other(self):
        other = self.b.begin("work", B, U, "local", 101, "prompt")
        self.card()
        self.post({"questions": [{}]}, 103, "agentMessage", CARD, sid=B, turn=U)
        self.refresh(104)
        self.assertEqual(self.refresh(104, other), "waiting")
        self.assertEqual(self.b.card_count(self.cfg, READY), 2)
        self.post(answer(reply()), 105)
        self.refresh(106)
        self.assertEqual(self.refresh(106, other), "waiting")
        self.assertEqual(self.b.card_count(self.cfg, READY), 1)
        self.assertFalse(self.t.card_count)
        self.assertEqual(other.card_count, 1)
        self.post(answer(reply()), 107, sid=B, turn=U)
        self.assertEqual(self.refresh(108, other), "running")
        self.assertEqual(self.b.card_count(self.cfg, READY), 0)

    def test_cancelled_or_interrupted_card_does_not_reappear(self):
        self.card()
        self.assertEqual(self.refresh(104), "waiting")
        self.b.move(self.t, "interrupted", 105, "turn-interrupted")
        self.assertEqual(self.refresh(106), "idle")
        self.assertEqual(self.b.card_count(self.cfg, READY), 0)
        self.assertFalse(self.t.unread)

    def test_unrelated_or_invalid_text_never_drives_led(self):
        for item in (
            {"text": "Would you reply?"},
            {"delivery": "async", "questions": []},
            {"questions": "?"},
            "{",
            {"questions": [0]},
        ):
            self.post(item, 102, "agentMessage", CARD)
        self.assertEqual(self.refresh(103), "running")
        self.card(when=104)
        for item in (
            "{",
            answer({"questionItemId": "not-json"}),
            answer("not-an-answer"),
            answer({"questionItemId": json.dumps(["wrong", CARD, 0])}),
            {"content": [{"text": "prefix " + answer(reply())["content"][0]["text"]}]},
            answer({"questionItemId": "[]"}),
        ):
            self.post(item, 105)
        self.assertEqual(self.refresh(106), "waiting")

    def test_approval_does_not_clear_unrelated_card(self):
        self.card()
        self.refresh(103)
        self.b.block(self.t, "command", 104, "approval")
        self.b.resolve("command", 110)
        self.assertEqual(self.refresh(113), "waiting")
        self.post(answer(reply()), 115)
        self.assertEqual(self.refresh(116), "running")

    def test_card_cannot_release_live_request(self):
        self.card()
        self.b.block(self.t, "input", 103, "blocking-question")
        self.assertEqual(self.refresh(104), "waiting")
        self.post(answer(reply()), 105)
        self.assertEqual(self.refresh(106), "waiting")
        self.assertEqual(self.t.card_count, 0)
        self.b.resolve("input", 110)
        self.assertEqual(self.refresh(111), "running")

    def test_card_has_waiting_priority_without_losing_failure(self):
        self.card()
        t = self.b.begin("work", B, U, "merged", 100, "prompt")
        self.b.move(t, "failed", 105, "failure")
        self.assertEqual(self.refresh(106), "waiting")
        self.post(answer(reply()), 107)
        self.assertEqual(self.refresh(110), "failed")
        self.assertTrue(t.unread)

    def test_disable_app_pause_then_resume(self):
        self.card()
        self.refresh(103)
        self.assertEqual(self.b.choose(dict(self.cfg, enabled=False), READY), "idle")
        self.cfg["sources"]["codex"] = False
        self.assertEqual(self.b.choose(self.cfg, READY), "idle")
        self.cfg["sources"]["codex"] = True
        self.assertEqual(self.refresh(1111), "waiting")

    def test_withdrawal_and_terminal_clear(self):
        self.card()
        self.assertEqual(self.refresh(105), "waiting")
        self.h.execute("delete from thread_items where item_id=?", (CARD,))
        self.assertEqual(self.refresh(106), "running")
        self.card(when=107)
        self.assertEqual(self.refresh(108), "waiting")
        self.b.move(self.t, "completed", 109, "turn-completed")
        self.assertEqual(self.refresh(111), "completed")
        self.assertEqual(self.t.card_count, 0)
        self.assertNotIn("cards", self.t.facts)

    def test_metadata_only_logs_and_state(self):
        self.card()
        with patch("magai.model.LOG.info") as logger:
            self.refresh(105)
            self.refresh(110)
            self.assertEqual(logger.call_count, 1)
            data = json.dumps(self.b.dump()) + str(logger.call_args)
            self.assertNotIn("NEVER_RETAIN", data)
            self.assertNotIn(CARD, data)

    def test_no_mode_restart_during_approval_or_multiple_cards(self):
        self.cfg["modes"]["waiting"] = "orange_fast"
        hw = Fake()
        driver = Driver(hw, clock=lambda: hw.now)
        driver.apply("running", self.cfg)
        for i in range(100):
            hw.now += 1
            driver.apply("waiting", self.cfg, question=not (20 <= i < 60))
        self.assertEqual([x for x in hw.log if x < 254], [6, 1, 7])
        driver.apply("running", self.cfg)
        hw.now += 1
        driver.apply("running", self.cfg)
        self.assertEqual([x for x in hw.log if x < 254], [6, 1, 7, 1, 6])

    def test_three_minutes_of_cards_and_blocking_questions_share_one_clock(self):
        hw = Fake()
        driver = Driver(hw, clock=lambda: hw.now)
        driver.apply("running", self.cfg)
        start = hw.now
        for i in range(900):
            driver.apply("waiting", self.cfg, question=(i % 101) < 75)
            self.assertEqual(hw.last, 4 if i % 2 == 0 else 1)
            self.assertAlmostEqual(driver.next - hw.now, 0.2)
            # An overlapping approval or a second card should not restart the cycle.
            next_edge = driver.next
            hw.now += 0.08
            driver.apply("waiting", self.cfg, question=(i % 3 == 0))
            self.assertEqual(driver.next, next_edge)
            hw.now = next_edge
        self.assertAlmostEqual(hw.now - start, 180)
        driver.apply("running", self.cfg)
        self.assertEqual(hw.log, [6] + [4, 1] * 450 + [6])

    def test_merged_question_reference_and_precise_receipt(self):
        view = Merged(self.b, Routes())
        banner = log(
            "[electron-message-handler] [desktop-notifications] show notification conversationId="
            + B
            + " kind=question rendererWindowFocused=false rendererWindowId=1 rendererWindowVisible=true requestId=undefined"
        )
        self.assertEqual(banner.kind, "card")
        view.event(banner)
        self.assertEqual(self.b.card_count(self.cfg, READY), 0)
        task = self.b.begin("work", B, U, "merged", banner.ts - 2, "prompt")
        view.event(banner, True)
        self.assertFalse(task.card_count)
        view.event(banner)
        self.assertEqual(task.card_count, 1)
        ref = json.dumps(
            ["profile", "account", "host", B, T, json.dumps(["request_user_input_async", CARD, 0])]
        )
        evt = log(
            "[notifications-service] [desktop-notifications] forward show kind=question notificationId=async-question-"
            + ref
        )
        self.assertEqual(evt.request, tag(CARD))
        view.event(evt)
        view.event(evt)
        self.assertEqual(task.card_count, 1)
        self.assertEqual(self.b.choose(self.cfg, READY), "waiting")
        with patch.object(self.hist.history, "open", return_value=self.h):
            self.post(answer(reply(SECOND)), banner.ts + 2, sid=B, turn=T)
            self.hist.check_merged_cards(banner.ts + 8)
            self.assertEqual(self.b.choose(self.cfg, READY), "waiting")
            self.post(answer(reply()), banner.ts + 9, sid=B, turn=T)
            self.hist.check_merged_cards(banner.ts + 12)
            self.assertEqual(self.b.choose(self.cfg, READY), "running")
            self.assertFalse(task.card_count)

    def test_log_only_card_not_cleared_by_focus(self):
        task = self.b.begin("work", B, U, "merged", 104, "prompt")
        view = Merged(self.b, Routes())
        view.event(Event(105, "card", B))
        view.event(Event(106, "route", A, window="1"))
        self.assertEqual(self.b.choose(self.cfg, READY), "waiting")
        view.event(Event(107, "turn-notice", B, turn=T))
        self.assertEqual(task.card_count, 1)
        view.event(Event(108, "turn-notice", B, turn=U))
        self.assertEqual(task.card_count, 0)
