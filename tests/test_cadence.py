"""No physical device or real tasks. Fake clocks intentionally vary I/O latency."""

import copy
import unittest
from unittest.mock import patch

from test_runtime import Fake

from magai import config, install
from magai.driver import Driver
from magai.service import Agent


class Cadence(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.hw = Fake()
        self.driver = Driver(self.hw, clock=lambda: self.hw.now)
        self.start = self.hw.now
        self.latency = 0.12
        request = self.hw.request

        def delayed(value):
            self.hw.now += self.latency
            return request(value)

        self.hw.request = delayed

    def test_small_wake_errors_do_not_accumulate(self):
        for i in range(500):
            self.driver.apply("waiting", self.cfg, question=(i % 11 != 0))
            self.assertAlmostEqual(self.driver.next, self.start + 0.2 * (i + 1))
            self.hw.now = self.driver.next + ((i + 1) % 8) * 0.002
        self.assertEqual(self.hw.log, [4, 1] * 250)

    def test_slow_readback_never_adds_a_fixed_pause(self):
        for i, latency in enumerate((0.12, 0.19, 0.82, 0.24, 0.11)):
            self.latency = latency
            started = self.hw.now
            self.driver.apply("waiting", self.cfg)
            self.assertAlmostEqual(self.driver.next, started + 0.2)
            self.assertEqual(len(self.hw.log), i + 1)
            self.hw.now = max(self.hw.now, self.driver.next)
        self.driver.apply("running", self.cfg)
        self.assertEqual(self.hw.log, [4, 1, 4, 1, 4, 6])

    def test_late_select_rebases_instead_of_catching_up(self):
        self.driver.apply("waiting", self.cfg)
        self.hw.now = self.driver.next + 0.3
        started = self.hw.now
        self.driver.apply("waiting", self.cfg)
        self.assertAlmostEqual(self.driver.next, started + 0.2)
        self.driver.apply("idle", self.cfg, reason="sleep")
        self.assertEqual(self.hw.log, [4, 1, 0])

    def test_disk_scan_can_wait_at_most_thirty_ms_never_control(self):
        a = Agent.__new__(Agent)
        a.driver = self.driver
        a.driver.apply("waiting", self.cfg)
        a.next_scan = self.start + 2
        a.dirty = {"local"}
        edge = a.driver.next
        a.changed_at = edge - 0.025
        self.assertEqual(a.scan_time(edge - 0.025), edge)
        self.assertLessEqual(a.scan_time(edge), edge)
        a.dirty.add("config")
        self.assertEqual(a.scan_time(edge - 0.025), a.changed_at)
        a.dirty = {"all"}
        a.changed_at = edge - 0.09
        self.assertEqual(a.scan_time(edge - 0.025), a.changed_at)
        a.driver.apply("running", self.cfg)
        a.changed_at = edge - 0.015
        self.assertEqual(a.scan_time(edge - 0.015), a.changed_at)

    def test_previous_double_only_migrated_on_matching_stock_upgrade(self):
        last = copy.deepcopy(self.cfg)
        last["timing"].update(failure_gap_ms=200, failure_pause_ms=1000)
        for previous, user, expected in [(last, last, self.cfg), (self.cfg, last, last)]:
            with patch.object(config, "read", return_value=previous):
                data = copy.deepcopy(user)
                install.upgrade_failure_profile(data)
                self.assertEqual(data, expected)
        with patch.object(config, "read", return_value=last):
            for key in (
                "failure_count",
                "failure_gap_ms",
                "failure_on_ms",
                "failure_pause_ms",
                "failure_burst_ms",
            ):
                data = copy.deepcopy(last)
                data["timing"][key] += 1
                original = copy.deepcopy(data)
                install.upgrade_failure_profile(data)
                self.assertEqual(data, original)


class ClockWorker(unittest.TestCase):
    def setUp(self):
        import threading

        self.ready = threading.Event()
        self.hw = Fake()
        self.clock = Driver(self.hw, clock=lambda: self.hw.now)
        request = self.hw.request

        def recorded(v):
            try:
                return request(v)
            finally:
                self.ready.set()

        self.hw.request = recorded
        self.clock.start_clock()
        self.addCleanup(self.clock.stop_clock)
        self.cfg = copy.deepcopy(config.DEFAULT)

    def step(self, when, expected=True):
        with self.clock.condition:
            self.ready.clear()
            self.hw.now = when
            self.clock.condition.notify_all()
        self.assertEqual(self.ready.wait(1 if expected else 0.065), expected)

    def test_maintains_edges_while_main_busy_and_expires(self):
        self.clock.apply("waiting", self.cfg)
        for _ in range(5):
            self.step(self.clock.pattern.next)
        self.assertEqual(self.hw.log, [4, 1] * 3)
        self.step(51.41, False)
        self.ready.clear()
        self.clock.apply("waiting", self.cfg)
        self.assertTrue(self.ready.wait(1))
        self.assertEqual(self.hw.log, [4, 1] * 3 + [4])
        self.clock.apply("running", self.cfg)
        self.step(52, False)
        self.assertEqual(self.hw.log[-1], 6)
        self.assertEqual([t[1] for t in self.clock.cadence()], self.hw.log[:-1])

    def test_preview_deadline_and_sleep_are_strict(self):
        self.clock.apply("waiting", self.cfg, preview=True, deadline=50.35)
        self.step(50.2)
        self.step(50.36, False)
        self.clock.apply("waiting", self.cfg, reason="sleep")
        self.step(50.6, False)
        self.assertEqual(self.hw.log, [4, 1, 0])
        self.assertIsNone(self.hw.link)

    def test_io_failure_disarms_immediately(self):
        self.clock.apply("waiting", self.cfg)
        self.hw.error = True
        with self.assertLogs("magai", level="ERROR"):
            self.step(50.2)
            self.assertTrue(self.clock.withdraw_stale())
        self.assertFalse(self.clock.withdraw_stale())
        self.step(50.7, False)
        self.assertIsNotNone(self.clock.error)
        self.assertIsNone(self.hw.link)
