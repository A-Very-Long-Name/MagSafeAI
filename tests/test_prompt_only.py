"""A saved prompt is not evidence of a continuously running turn."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_sources
from test_controls import sample as panel
from test_tasks import READY, A, B, M, T, U, V, meta

from magai import config
from magai.cards import CardReader
from magai.desktop import Event, Merged, Routes
from magai.model import Ledger


class PromptDisplay(unittest.TestCase):
    def setUp(self):
        self.b = Ledger()
        self.m = Merged(self.b, Routes())
        self.m.batch([], [], {}, {}, {A: meta(60, False)}, 90, baseline=True)
        self.tick(100, head={A: [T, U]})
        self.t = self.b.find(A, T, "merged")
        self.assertEqual(self.t.state, "running")
        self.assertEqual(self.t.source, "chatgpt")

    def tick(self, now, *events, head=None, catalog=None, bindings=None):
        self.m.batch([], list(events), bindings or {}, head, catalog, now)
        return self.b.choose(config.DEFAULT, READY)

    def test_same_conversation_saved_after_submission_never_claims_success(self):
        self.assertEqual(self.tick(108, catalog={A: meta(108, False)}), "running")
        self.assertEqual(self.tick(114), "running")
        self.assertEqual(self.tick(115), "idle")
        self.assertTrue(self.t.unconfirmed_prompt)
        self.assertEqual(self.t.evidence, "prompt-catalog-only")
        self.assertFalse(self.t.unread or self.t.seen or self.t.viewed)
        self.assertEqual(self.tick(2100, head={A: [T, U]}), "idle")

    def test_no_revival_or_expiry_reset_on_restart(self):
        self.tick(110)
        self.b = Ledger(json.loads(json.dumps(self.b.dump())))
        self.m = Merged(self.b, Routes(), json.loads(json.dumps(self.m.dump())))
        self.assertEqual(self.tick(219), "running")
        self.assertEqual(self.tick(220), "idle")
        self.assertEqual(self.b.find(A, T, "merged").evidence, "prompt-only")
        self.b = Ledger(json.loads(json.dumps(self.b.dump())))
        self.m = Merged(self.b, Routes(), json.loads(json.dumps(self.m.dump())))
        self.assertEqual(self.tick(1200, head={A: [T, U]}), "idle")
        self.assertEqual(self.tick(1201, head={A: [V, M]}), "running")
        self.assertEqual(self.b.find(A, T, "merged").state, "superseded")
        self.assertEqual(self.m.task(A).turn, V)

    def test_unrelated_updates_routes_and_stale_revision_cannot_cut_short(self):
        self.assertEqual(
            self.tick(122, Event(110, "route", B, "1"), catalog={B: meta(120, False)}), "running"
        )
        self.assertEqual(self.tick(130, catalog={A: meta(99, False)}), "running")
        self.assertEqual(self.tick(139, head={A: [T, M]}, catalog={A: meta(121, False)}), "running")
        self.assertEqual(self.tick(221), "idle")
        self.assertFalse(self.t.unread or self.t.seen)

    def test_other_real_runs_and_unread_outcomes_are_untouched(self):
        local = self.b.begin("codex", B, M, "local", 100, "thread-turn")
        self.assertEqual(self.tick(230), "running")
        self.assertTrue(self.t.unconfirmed_prompt)
        self.b.move(local, "completed", 240, "end")
        self.assertEqual(self.tick(320), "completed")
        self.assertTrue(local.unread)
        self.b.seen(B, 340, turn=M)
        self.assertEqual(self.tick(380), "idle")

    def test_explicit_running_signal_beats_soft_limit_even_after_hours(self):
        self.tick(103, Event(103, "async", A, status="streaming"))
        self.assertEqual(self.tick(80000, catalog={A: meta(120, False)}), "running")
        self.assertEqual(self.t.state, "running")

    def test_work_origin_and_active_turns_are_not_expired(self):
        self.m.active = {A: 100}
        self.assertEqual(self.tick(2400, catalog={A: meta(225, False)}), "running")
        self.m.active = {}
        self.assertEqual(self.tick(2440, catalog={A: meta(240, True)}), "running")
        self.assertEqual(self.t.source, "work")
        self.assertEqual(self.tick(20000), "running")

    def test_no_fast_withdrawal_on_first_catalog_insert(self):
        self.t.facts["prior"] = None
        self.assertEqual(self.tick(140, catalog={A: meta(104, False)}), "running")
        self.assertEqual(self.tick(220), "idle")
        self.assertEqual(self.t.evidence, "prompt-only")

    def test_numeric_async_metadata_does_not_prove_an_outcome(self):
        system = test_sources.LocalSystem()
        system.setUp()
        self.addCleanup(system.tearDown)
        system.d.execute(
            "insert into local_thread_catalog values(?,NULL,NULL,?,'chatgpt',0)",
            (A, system.now - 500),
        )
        system.sync()
        system.prompt()
        system.sync()
        start = system.now
        system.d.execute(
            "update local_thread_catalog set source_updated_at=?,chatgpt_async_status=3 where thread_id=?",
            (start + 5, A),
        )
        system.sync(start + 90)
        self.assertEqual(system.display(), "running")
        system.d.execute(
            "update local_thread_catalog set chatgpt_async_status=NULL where thread_id=?", (A,)
        )
        system.sync(start + 91)
        self.assertEqual(system.display(), "idle")
        self.assertTrue(system.b.find(A, T, "merged").unconfirmed_prompt)

    def test_old_activity_or_other_session_does_not_pin_a_prompt(self):
        self.m.active = {A: 21, B: 800}
        self.assertEqual(self.tick(1200), "idle")
        self.assertFalse(self.t.unread)

    def test_reload_updates_the_limit_even_if_sources_are_unchanged(self):
        system = test_sources.LocalSystem()
        system.setUp()
        self.addCleanup(system.tearDown)
        system.prompt()
        system.sync()
        start = system.now
        system.feed.configure(dict(config.DEFAULT, prompt_only_seconds=30))
        system.sync(start + 29)
        self.assertEqual(system.display(), "running")
        system.sync(start + 31)
        self.assertEqual(system.display(), "idle")

    def test_no_window_scanning_forever_for_an_unconfirmed_submission(self):
        self.assertEqual(self.tick(119, catalog={A: meta(106, False)}), "idle")
        reader = CardReader(None)
        reader.trusted = True
        reader.proc = SimpleNamespace(poll=lambda: None)
        reader.input = 8
        routes = self.m.routes
        routes.snapshot = {"pid": 8, "front": True}
        routes.routes = {"1": A}
        s = SimpleNamespace(book=self.b, merged=self.m, routes=routes, available=lambda when: READY)
        cfg = dict(config.DEFAULT, card_accessibility=True)
        with (
            patch("magai.cards.os.write") as write,
            patch("magai.cards.time.time", return_value=120),
        ):
            reader.tick(120, cfg, s, True)
            write.assert_called_with(8, b"S")
        reader.sent = None
        with (
            patch("magai.cards.os.write") as write,
            patch("magai.cards.time.time", return_value=241),
        ):
            reader.tick(241, cfg, s, True)
            write.assert_called_with(8, b"P")
        self.assertFalse(reader.watching)

    def test_late_positive_signal_can_resume_the_same_turn(self):
        self.assertEqual(self.tick(500), "idle")
        self.assertEqual(
            self.tick(510, Event(510, "async", A, status="active-async-turn")), "running"
        )
        self.assertEqual(self.tick(50000), "running")
        self.assertEqual(self.tick(50001, Event(50001, "snapshot", A, status="error")), "failed")
        self.assertTrue(self.t.unread)

    def test_a_real_history_result_can_still_arrive(self):
        self.assertEqual(self.tick(120, catalog={A: meta(119, False)}), "idle")
        response = Event(
            129, "snapshot", A, status="idle", reason="explicit_update", size=9, applied=True
        )
        self.assertEqual(self.tick(129, response), "completed")
        self.assertTrue(self.t.unread)
        self.assertEqual(self.t.state, "result")
        self.assertEqual(self.tick(4000), "completed")

    def test_no_expiry_during_requests_or_cards(self):
        self.assertEqual(self.tick(102, Event(102, "approval", A, request="q")), "waiting")
        self.assertEqual(self.tick(6000, catalog={A: meta(150, False)}), "waiting")
        self.assertEqual(self.tick(6001, Event(6001, "resolved", request="q")), "running")
        self.assertEqual(self.tick(6020, Event(6020, "card", A)), "waiting")
        self.assertEqual(self.tick(8000), "waiting")
        with patch("magai.model.time.time", return_value=8010):
            self.b.set_cards(self.t, {})
        self.assertEqual(self.tick(8011), "running")
        self.assertEqual(self.tick(8130), "idle")

    def test_late_real_request_preserves_turn_and_priority(self):
        self.assertEqual(self.tick(500), "idle")
        self.assertEqual(self.tick(510, Event(510, "question", A, request="q")), "waiting")
        self.assertEqual(self.t.requests, ["q"])
        self.assertEqual(self.tick(520, Event(520, "resolved", request="q")), "running")
        self.assertEqual(self.tick(521, Event(521, "snapshot", A, status="cancelled")), "idle")
        self.assertEqual(self.t.state, "cancelled")
        self.assertFalse(self.t.unread)

    def test_pending_card_must_match_a_current_turn(self):
        self.assertEqual(self.tick(500), "idle")
        self.assertEqual(self.tick(502, Event(99, "card", A)), "idle")
        self.assertEqual(
            self.tick(503, Event(503, "card-ref", A, turn=V, request="f" * 12, size=1)), "idle"
        )
        self.assertEqual(self.tick(504, Event(504, "card", A)), "waiting")
        self.assertEqual(self.t.card_count, 1)
        self.assertEqual(self.tick(1600), "waiting")

    def test_inflight_accessibility_sample_requires_exact_session_and_card(self):
        self.assertEqual(self.tick(119, catalog={A: meta(106, False)}), "idle")
        reader = CardReader(None)
        reader.last_request = 118
        reader.pending = {A: T}
        s = SimpleNamespace(book=self.b, merged=self.m, routes=self.m.routes)

        def receive(**kw):
            reader.accept(dict(rows=[panel(**kw)], ms=3, windows=1), config.DEFAULT, s, READY)
            return self.b.choose(config.DEFAULT, READY)

        self.assertEqual(receive(route=B, root=True, skip=True, send=True, pair=True), "idle")
        self.assertEqual(receive(route=A, composer=True), "idle")
        self.assertEqual(receive(route=A, root=True, skip=True, send=True, pair=True), "waiting")
        self.assertEqual(self.tick(1600), "waiting")

    def test_application_exit_invalidates_an_unconfirmed_prompt(self):
        self.assertEqual(self.tick(500), "idle")
        self.b.orphan({"merged"}, 501, "application-exit")
        self.assertFalse(self.t.unconfirmed_prompt)
        self.assertEqual(self.tick(510, Event(510, "card", A)), "idle")

    def test_late_work_binding_restores_a_prepared_turn(self):
        self.tick(500)
        self.m.event(Event(95, "prepare", M))
        self.assertEqual(self.tick(502, bindings={M: A}), "running")
        self.assertEqual(len(self.b.current(A, "merged")), 1)
        self.assertEqual(self.t.source, "work")
        self.assertTrue(self.t.facts["prepared"])
        self.assertEqual(self.tick(8500), "running")

    def test_synthetic_database_replay_without_an_end_or_events(self):
        # Run through the real SQLite readers, log tail, persistence and display.
        system = test_sources.LocalSystem()
        system.setUp()
        self.addCleanup(system.tearDown)

        def save(timestamp):
            system.d.execute(
                "insert or replace into local_thread_catalog values(?,NULL,NULL,?,'chatgpt',0)",
                (A, timestamp),
            )

        save(system.now - 800)
        system.sync()
        system.prompt()
        system.sync()
        submitted = system.now
        self.assertEqual(system.display(), "running")
        save(submitted + 9)
        system.sync(submitted + 9)
        system.restart()
        system.sync(submitted + 16)
        self.assertEqual(system.display(), "idle")
        self.assertTrue(system.b.find(A, T, "merged").unconfirmed_prompt)
        system.sync(submitted + 7200)
        self.assertFalse(any(t.unread or t.seen for t in system.b.tasks.values()))

    def test_new_option_is_backward_compatible_and_strict(self):
        old = copy.deepcopy(config.DEFAULT)
        old.pop("prompt_only_seconds")
        self.assertEqual(config.validate(old)["prompt_only_seconds"], 120)
        for value in [True, 0, 14, 3601, 120.0, "55"]:
            with self.assertRaises(ValueError):
                config.validate(dict(old, prompt_only_seconds=value))
