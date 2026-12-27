"""Test LED timing, structured cards, and non-persistent previews."""

import copy
import unittest

from test_runtime import Fake
from test_tasks import READY, A, B, T

from magai import config
from magai.driver import Driver
from magai.exercise import AlertDemo
from magai.lamp import Pattern, steps
from magai.model import Ledger


class Tuning(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.book = Ledger()
        self.book.opened = 100
        self.t = self.book.begin("codex", A, T, "local", 101, "test")
        self.hw = Fake()
        self.driver = Driver(self.hw, clock=lambda: self.hw.now)

    def test_defaults(self):
        m = self.cfg["modes"]
        seq = {k: steps(v, self.cfg["timing"]) for k, v in m.items()}
        self.assertEqual(seq["running"], ((6, 0),))
        self.assertEqual(seq["waiting"], ((4, 0.2), (1, 0.2)))
        self.assertEqual(seq["failed"], ((4, 0.2), (1, 0.17), (4, 0.2), (1, 0.8)))
        self.assertNotIn("question", seq)
        self.assertNotIn("question_notice_seconds", self.cfg)
        self.assertEqual(seq["completed"], ((3, 1.12), (1, 0.13)))

    def test_old_file_preserves_profile(self):
        for name in (
            "green_on_ms",
            "green_off_ms",
            "failure_burst_ms",
            "native_gap_ms",
        ):
            del self.cfg["timing"][name]
        self.cfg["modes"].update(completed="green_slow", failed="double")
        new = config.validate(self.cfg)
        self.assertEqual(new["modes"]["completed"], "green_slow")
        self.assertEqual(new["modes"]["failed"], "double")
        self.assertEqual(new["timing"]["green_off_ms"], 130)

    def test_timing_validation(self):
        for n in (-1, 61, True, 1.2):
            with self.assertRaises(ValueError):
                config.validate(dict(self.cfg, question_notice_seconds=n))
        for k in ("green_on_ms", "green_off_ms", "failure_burst_ms"):
            with self.assertRaises(ValueError):
                config.validate(dict(self.cfg, timing=dict(self.cfg["timing"], **{k: 99})))

    def test_loop_without_restart_or_black_pause(self):
        self.book.move(self.t, "completed", 102, "turn")
        pattern = Pattern()
        t = 0
        for i in range(12000):
            state = self.book.choose(self.cfg, READY)
            self.assertEqual(state, "completed")
            self.assertEqual(
                pattern.select(self.cfg["modes"][state], self.cfg["timing"], t), i == 0
            )
            self.assertEqual(pattern.advance(t), 3 if i % 2 == 0 else 1)
            t = pattern.next
        self.assertAlmostEqual(t, 7500)
        self.assertFalse(self.book.seen(B))
        self.assertEqual(self.book.seen(A), 1)
        self.assertEqual(self.book.choose(self.cfg, READY), "idle")

    def test_green_settings_do_not_change_orange(self):
        self.cfg["timing"].update(green_on_ms=350, green_off_ms=220)
        self.assertEqual(steps("green_breathe", self.cfg["timing"]), ((3, 0.35), (1, 0.22)))
        self.assertEqual(steps("orange_burst", self.cfg["timing"]), ((7, 0.56), (1, 0.8)))

    def test_demo_does_not_log_fake_task_events(self):
        with self.assertNoLogs("magai", level="INFO"):
            AlertDemo(self.cfg, self.hw.now)

    def test_transition_after_slow_write(self):
        self.cfg["modes"]["waiting"] = "orange_fast"
        self.driver.apply("running", self.cfg)
        request = self.hw.request

        def delayed(code):
            if code == 1:
                self.hw.now += 0.7
            return request(code)

        self.hw.request = delayed
        self.driver.apply("waiting", self.cfg)
        self.assertGreaterEqual(self.driver.next - self.hw.now, 0.32)
        self.driver.apply("waiting", self.cfg)
        self.assertEqual(self.hw.log, [6, 1])
        self.hw.now = self.driver.next
        self.driver.apply("waiting", self.cfg)
        self.assertEqual(self.hw.log, [6, 1, 7])

    def run_demo(self):
        self.driver.apply("running", self.cfg)
        demo = AlertDemo(self.cfg, self.hw.now)
        trace = []
        for i in range(3601):
            self.hw.now = 50 + i / 100
            phase = demo.current(self.hw.now)
            state = phase[0] if phase else "running"
            if not trace or state != trace[-1]:
                trace.append(state)
            self.driver.apply(state, self.cfg)
        self.assertEqual(trace, ["waiting", "running", "waiting", "running", "failed", "running"])
        self.assertEqual(len(self.book.tasks), 1)
        self.assertEqual(self.t.state, "running")
        return [n for n in self.hw.log if n < 254]

    def test_demo_no_intermediate_reset_or_green(self):
        seq = self.run_demo()
        self.assertEqual(seq[0], 6)
        self.assertEqual(seq.count(6), 4)
        first = seq.index(6, 1)
        second = seq.index(6, first + 1)
        for group, minimum in [(seq[1:first], 46), (seq[first + 1 : second], 36)]:
            self.assertGreaterEqual(len(group), minimum)
            self.assertEqual(group, [4 if i % 2 == 0 else 1 for i in range(len(group))])
        self.assertEqual(seq[second:], [6] + [4, 1, 4, 1] * 7 + [6])

    def test_native_option_demo_never_releases_between_states(self):
        self.cfg["modes"]["waiting"] = "orange_fast"
        self.cfg["modes"]["failed"] = "orange_burst"
        self.assertEqual(
            self.run_demo(),
            [6, 1, 7, 1, 6, 1, 7, 1, 6, 1] + [7, 1] * 7 + [6],
        )
