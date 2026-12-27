"""Deterministic state transitions without hardware or desktop access."""

import copy
import unittest

from magai import config
from magai.desktop import Event, Merged, Routes, parse, route_id
from magai.lamp import Guard, Pattern, steps
from magai.model import Ledger
from magai.sources import Sources

A = "11111111-1111-4111-b111-111111111111"
B = "22222222-2222-4222-b222-222222222222"
T = "33333333-3333-4333-b333-333333333333"
U = "44444444-4444-4444-b444-444444444444"
V = "55555555-5555-4555-b555-555555555555"
M = "66666666-6666-4666-b666-666666666666"
READY = dict(local=True, merged=True, request=True)


def sample(ts, **kw):
    return dict(
        dict(
            pid=8,
            cable=1,
            start=10,
            front=True,
            locked=False,
            sleep=False,
            windows=1,
            visible=1,
            detailed=True,
            time=ts,
            top=91,
            reason="poll",
        ),
        **kw,
    )


def meta(ts, work=True, code=None):
    return dict(revision=ts, work=work, **{"async": code})


def log(line):
    return parse(("2020-02-26T02:01:40.000Z info " + line + "\n").encode())


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.b = Ledger()
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.x = self.b.begin("codex", A, T, "local", 100, "db")
        self.y = self.b.begin("work", B, U, "merged", 101, "prompt")

    def state(self):
        return self.b.choose(self.cfg, READY)

    def test_overlap(self):
        self.b.move(self.x, "completed", 103, "completed")
        self.assertEqual(self.state(), "running")
        self.assertTrue(self.x.unread)
        self.b.move(self.y, "result", 104, "snapshot")
        self.assertEqual(self.state(), "completed")
        self.assertEqual(self.b.seen(B, 108), 1)
        self.assertEqual(self.state(), "completed")
        self.assertEqual(self.b.seen(A, 108), 1)
        self.assertEqual(self.state(), "idle")

    def test_wait_fail_resume(self):
        self.b.move(self.x, "failed", 102, "failed")
        self.assertEqual(self.state(), "failed")
        self.b.block(self.y, "r", 104, "approval")
        self.b.block(self.y, "s", 105, "question")
        self.assertEqual(self.state(), "waiting")
        self.b.resolve("wrong", 107)
        self.b.resolve("s", 108)
        self.assertEqual(self.state(), "waiting")
        self.b.resolve("r", 109)
        self.assertEqual(self.state(), "failed")
        self.b.seen(B, 110)
        self.assertTrue(self.x.unread)
        self.b.seen(A, 111)
        self.assertEqual(self.state(), "running")
        self.b.move(self.y, "interrupted", 112, "explicit")
        self.assertEqual(self.state(), "idle")
        self.assertFalse(self.b.move(self.y, "failed", 113, "late"))

    def test_priority(self):
        self.b.move(self.x, "failed", 102, "failed")
        self.cfg["priority"] = ["running", "completed", "failed", "waiting"]
        self.assertEqual(self.state(), "running")
        self.cfg["sources"]["work"] = False
        self.assertEqual(self.state(), "failed")
        self.cfg["enabled"] = False
        self.assertEqual(self.state(), "idle")

    def test_durable_and_strict(self):
        self.b.move(self.x, "cancelled", 102, "cancelled")
        self.b.move(self.y, "result", 103, "new-history-and-end")
        self.b.trim(0)
        self.b = Ledger(self.b.dump())
        self.assertEqual(self.state(), "completed")
        self.assertEqual(self.b.seen(B, 101), 0)
        self.cfg["merged_result"] = "strict"
        self.assertEqual(self.state(), "idle")
        self.assertTrue(self.b.find(B, U, "merged").unread)

    def test_new_turn_not_terminal(self):
        self.b.move(self.x, "completed", 101, "db")
        z = self.b.begin("codex", A, V, "local", 103, "db")
        self.assertEqual(z.state, "running")
        self.assertIs(self.b.begin("codex", A, T, "local", 104, "db"), self.x)
        self.assertTrue(self.x.unread)
        self.assertEqual(self.b.seen(A, 108, turn=V), 0)

    def test_no_guess_when_sources_down(self):
        self.assertEqual(self.b.choose(self.cfg, {}), "idle")
        self.b.orphan({"local", "merged"}, 200, "exit")
        self.assertEqual(self.state(), "idle")
        self.assertFalse(self.x.unread)


class MergedTests(unittest.TestCase):
    def setUp(self):
        self.b = Ledger()
        self.m = Merged(self.b, Routes())
        self.m.batch([], [], {}, {}, {A: meta(8)}, 11, True)
        self.m.sizes[A] = 4

    def send(self, ts=12):
        self.m.event(Event(ts, "prepare", A))
        self.m.batch([], [], {}, {A: [T, M]}, None, ts + 1)
        return self.m.task(A)

    def snapshot(self, ts=20, size=7, reason="explicit_update", applied=True, status="idle"):
        return Event(ts, "snapshot", A, status=status, reason=reason, size=size, applied=applied)

    def test_first_local_id_binding(self):
        self.m.event(Event(11.1, "prepare", B))
        self.m.batch([], [], {B: A}, {A: [T, M]}, None, 14)
        t = self.b.find(A, T, "merged")
        self.assertEqual(t.state, "running")
        self.m.batch([], [Event(18, "release", B), self.snapshot()], {}, None, {A: meta(19)}, 21)
        self.assertEqual(t.state, "result")
        self.assertTrue(t.unread)
        self.assertEqual(self.b.seen(B, 22), 1)

    def test_release_has_no_outcome(self):
        t = self.send()
        self.m.batch([], [Event(16, "release", A)], {}, None, {A: meta(15)}, 17)
        self.assertEqual(t.state, "unknown")
        self.assertFalse(t.unread)
        self.m.event(self.snapshot())
        self.assertEqual(t.state, "result")

    def test_refresh_before_catalog(self):
        t = self.send()
        self.m.batch([], [self.snapshot(), Event(21, "release", A)], {}, None, None, 21)
        self.assertEqual(t.state, "unknown")
        self.m.batch([], [], {}, None, {A: meta(19)}, 22)
        self.assertEqual(t.state, "result")

    def test_conditions(self):
        for params in [dict(size=4), dict(size=5), dict(reason=None), dict(applied=False)]:
            with self.subTest(**params):
                self.setUp()
                t = self.send()
                self.m.batch(
                    [],
                    [Event(16, "release", A), self.snapshot(**params)],
                    {},
                    None,
                    {A: meta(19)},
                    21,
                )
                self.assertFalse(t.unread)

    def test_no_false_success_on_transport(self):
        t = self.send()
        self.m.event(Event(18, "recovered", A))
        self.m.event(Event(19, "turn-notice", A))
        self.assertEqual(t.state, "running")

    def test_named_cloud_signal_not_completed_by_numeric_status(self):
        self.m.event(Event(12, "refresh", A, status="active-async-turn"))
        t = self.m.task(A)
        self.assertEqual(t.state, "running")
        self.m.event(Event(14, "async", A, status="4"))
        self.assertEqual(t.state, "running")
        self.assertFalse(t.unread)

    def test_error_cancellation_interruption(self):
        for raw, state in [
            ("error", "failed"),
            ("interrupted", "interrupted"),
            ("canceled", "cancelled"),
        ]:
            with self.subTest(raw=raw):
                self.setUp()
                t = self.send()
                self.m.event(self.snapshot(status=raw))
                self.m.event(self.snapshot(ts=21))
                self.assertEqual(t.state, state)
                self.assertEqual(t.unread, state == "failed")

    def test_no_cross_session_finish(self):
        t = self.send()
        self.m.batch(
            [],
            [
                Event(15, "release", B),
                Event(
                    16,
                    "snapshot",
                    B,
                    status="idle",
                    reason="explicit_update",
                    size=12,
                    applied=True,
                ),
            ],
            {},
            None,
            {B: meta(15)},
            17,
        )
        self.assertEqual(t.state, "running")

    def test_known_start_never_guesses_by_age(self):
        t = self.send()
        self.m.batch([], [], {}, None, None, 100000)
        self.assertEqual(t.state, "running")

    def test_realistic_blocking(self):
        t = self.send()
        manager = "manager:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa:1"
        prefix = "[electron-message-handler] [desktop-notifications] "
        self.assertIsNone(
            log(
                prefix
                + "show notification conversationId="
                + A
                + " kind=question requestId=undefined"
            )
        )
        self.assertIsNone(
            log(prefix + "received question conversationId=" + A + " requestId=undefined")
        )
        self.m.event(
            log(prefix + "received approval conversationId=" + A + " requestId=" + manager)
        )
        self.assertEqual(t.state, "waiting")
        e = log(
            "[host-app-server-manager] Sending server response id="
            + manager
            + " method=item/commandExecution/requestApproval response=DO_NOT_STORE"
        )
        self.assertNotIn("DO_NOT_STORE", str(e))
        self.m.event(e)
        self.assertEqual(t.state, "running")

    def test_no_history_replay(self):
        self.m.batch([self.snapshot()], [], {}, {A: [T, U]}, {A: meta(20)}, 21, True)
        self.assertFalse(self.b.tasks)
        self.m.batch([], [], {}, {A: [T, U]}, None, 22)
        self.assertFalse(self.b.tasks)

    def test_input_blocks_until_same_request_is_answered(self):
        t = self.send()
        req = "manager:" + "e" * 32 + ":31"
        prefix = "[electron-message-handler] [desktop-notifications] received question "
        self.m.event(log(prefix + "conversationId=" + A + " requestId=" + req))
        self.assertEqual(t.state, "waiting")
        self.m.event(Event(t.changed + 1, "route", B, window="1"))
        self.assertEqual(self.b.choose(config.DEFAULT, READY), "waiting")
        reply = "[host-app-server-manager] Sending server response id="
        method = " method=item/tool/requestUserInput response=REDACTED"
        self.m.event(log(reply + req + "0" + method))
        self.assertEqual(t.state, "waiting")
        self.m.event(log(reply + req + method))
        self.assertEqual(t.state, "running")
        self.assertFalse(t.unread)

    def test_closed_window_keeps_confirmed_turn_through_background_end(self):
        self.m.event(Event(11.5, "route", A, window="1"))
        t = self.send()
        self.m.event(Event(14, "closed", window="1"))
        self.assertEqual(self.b.choose(config.DEFAULT, READY), "running")
        self.m.batch([], [Event(17, "release", A), self.snapshot()], {}, None, {A: meta(19)}, 20)
        self.assertEqual(self.b.choose(config.DEFAULT, READY), "completed")
        self.assertTrue(t.unread)
        self.assertFalse(self.m.routes.routes)

    def test_unread_and_live_survive_many_turns_and_restarts(self):
        import json

        failed = self.b.begin("codex", B, U, "local", 10, "db")
        self.b.move(failed, "failed", 11, "turn-failed")
        open_turn = self.b.begin("work", A, T, "merged", 11, "prompt")
        for i in range(5000):
            turn = f"aaaabbbb-0000-4000-b000-{i + 1:012d}"
            job = self.b.begin("codex", B, turn, "local", i + 15, "db")
            self.b.move(job, "completed", i + 16, "end")
            self.assertEqual(self.b.seen(B, i + 16, turn=turn), 1)
            if i % 50 == 49:
                self.b = Ledger(json.loads(json.dumps(self.b.dump())))
                self.assertLessEqual(len(self.b.tasks), 130)
                self.assertTrue(self.b.tasks[failed.key].unread)
                self.assertEqual(self.b.tasks[open_turn.key].state, "running")
                self.assertEqual(self.b.choose(config.DEFAULT, READY), "failed")
        self.assertEqual(self.b.seen(B, 10000, turn=U), 1)
        self.assertEqual(self.b.choose(config.DEFAULT, READY), "running")

    def test_second_prompt(self):
        t = self.send()
        self.m.batch([], [Event(15, "release", A), self.snapshot()], {}, None, {A: meta(19)}, 20)
        self.m.batch([], [Event(21, "prepare", A)], {}, {A: [V, M]}, None, 22)
        self.assertTrue(t.unread)
        self.assertEqual(self.m.task(A).turn, V)
        self.assertEqual(self.m.task(A).state, "running")

    def test_new_prompt_binding_before_log(self):
        self.m.batch([], [], {}, {A: [T, M]}, None, 13)
        self.m.event(Event(12, "prepare", A))
        self.assertEqual(len(self.b.tasks), 1)
        self.assertEqual(self.m.task(A).turn, T)

    def test_strict_parse(self):
        self.assertEqual(route_id("/c/local-chatgpt%3A" + A + "?t=1"), A)
        self.assertEqual(route_id("/local/" + A), A)
        self.assertIsNone(route_id("/settings/" + A))
        self.assertIsNone(log("[anything] received approval conversationId=" + A + " requestId=2"))
        self.assertIsNone(
            log(
                "[electron-message-handler] chatgpt_conversation_refetch_completed conversationId=invalid"
            )
        )

    def test_ordinary_unlabelled_is_not_work(self):
        self.m.batch([], [], {}, {B: [U, V]}, {B: meta(10, False)}, 12)
        self.assertEqual(self.m.task(B).source, "chatgpt")


class FocusTests(unittest.TestCase):
    def setUp(self):
        b = Ledger()
        self.s = Sources(config.ROOT, config.ROOT, b)
        self.s.tail.healthy = True
        self.s.health = {"global": True, "log": True, "local": True, "catalog": True}
        self.s.sample(sample(18))
        self.r = self.s.routes
        self.r.event(Event(17, "route", A, "1"))
        self.t = b.begin("work", A, T, "merged", 14, "start")
        b.move(self.t, "result", 19, "snapshot")

    def test_activity_and_navigation(self):
        self.assertEqual(self.s.acknowledge(19.2), 0)
        self.r.event(Event(20, "route", B, "1"))
        self.s.sample(sample(21))
        self.assertEqual(self.s.acknowledge(21.1), 0)
        self.r.event(Event(21.3, "route", A, "1"))
        self.assertEqual(self.s.acknowledge(21.4), 0)
        self.s.sample(sample(22))
        self.assertEqual(self.s.acknowledge(22.2), 1)

    def test_locked_other_app_or_inactive(self):
        for opts in (
            dict(visible=0),
            dict(locked=True),
            dict(sleep=True),
            dict(front=False),
            dict(windows=2),
            dict(detailed=False),
            dict(exact=B),
        ):
            self.s.sample(sample(22, **opts))
            self.assertEqual(self.s.acknowledge(22.2), 0)
        self.s.sample(sample(23))
        self.assertEqual(self.s.acknowledge(30), 0)

    def test_multiple_windows(self):
        self.s.sample(sample(23, windows=2))
        self.r.event(Event(22, "route", B, "2"))
        self.assertEqual(self.s.acknowledge(23.1), 0)
        self.r.event(Event(22.8, "focus", window="2", focused=True))
        self.assertEqual(self.s.acknowledge(23.1), 0)
        self.s.sample(sample(24, windows=2, exact=A))
        self.assertEqual(self.s.acknowledge(24.1), 1)

    def test_corresponding_focus_only(self):
        self.r.event(Event(22, "route", B, "2"))
        self.r.event(Event(23, "focus", window="1", focused=True))
        self.s.sample(sample(23.2, windows=2))
        self.assertEqual(self.s.acknowledge(23.3), 1)

    def test_new_sample_and_source(self):
        self.s.sample(sample(22))
        self.s.after[self.t.key] = 22.1
        self.assertFalse(self.s.acknowledge(22.2))
        self.s.health["catalog"] = False
        self.s.sample(sample(22.4))
        self.assertFalse(self.s.acknowledge(22.6))

    def test_closed_route(self):
        self.r.event(Event(22, "closed", window="1"))
        self.s.sample(sample(23))
        self.assertFalse(self.s.acknowledge(23.1))


class PatternTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.times = self.cfg["timing"]

    def test_exact_steps(self):
        self.assertEqual(steps("double", self.times), ((4, 0.2), (1, 0.17), (4, 0.2), (1, 0.8)))
        self.assertEqual(steps("green_slow", self.times), ((3, 1), (1, 1)))
        self.assertEqual(steps("orange_fast", self.times), ((7, 0),))
        self.assertEqual(steps("orange_slow", self.times), ((6, 0),))
        self.times["failure_count"] = 3
        self.assertEqual(len(steps("double", self.times)), 6)

    def test_limit(self):
        for k in (2, 5, 8, 18, 128, 253):
            with self.assertRaises(ValueError):
                Guard().request(k)

    def test_stall_no_burst(self):
        p = Pattern()
        p.select("double", self.times, 100)
        self.assertEqual(p.advance(100), 4)
        self.assertEqual(p.advance(200), 1)
        self.assertIsNone(p.advance(200))
        self.assertIsNone(p.advance(200.05))

    def test_config_boundaries(self):
        config.validate(self.cfg)
        for k, v in [
            ("priority", ["running"] * 4),
            ("poll_seconds", 0.001),
            ("merged_result", "green"),
            ("enabled", "True"),
            ("hardware", 1),
            ("log_files", False),
        ]:
            with self.assertRaises(ValueError):
                config.validate(dict(self.cfg, **{k: v}))
        self.cfg["modes"]["running"] = "0x05"
        with self.assertRaises(ValueError):
            config.validate(self.cfg)
