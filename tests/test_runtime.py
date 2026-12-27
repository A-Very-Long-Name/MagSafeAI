"""Safety checks with no SMC, app, user data, or login service access."""

import copy
import logging
import os
import selectors
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_tasks import A, B, T, U, sample

from magai import config, install, service
from magai.driver import Driver
from magai.events import Changes
from magai.lamp import PING, QUERY, Guard, Reply
from magai.model import Ledger
from magai.sources import Sources


class Fake:
    """Controller simulator with an independent monotonic clock."""

    def __init__(self):
        self.link = None
        self.now = 50
        self.log = []
        self.last = None
        self.count = 0
        self.last_io = 0
        self.error = False

    def request(self, value):
        self.log.append(value)
        if self.error:
            raise OSError("test only")
        self.link = True
        wrote = value not in (PING, QUERY)
        if wrote:
            self.last = value
            self.count += 1
        self.last_io = self.now
        return Reply(self.last or 3, 1, wrote, 8)

    def close(self):
        self.link = None
        self.last = None

    def release(self, force=False):
        try:
            return self.request(0)
        finally:
            self.close()


class Runtime(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.hw = Fake()
        self.d = Driver(self.hw, clock=lambda: self.hw.now)

    def apply(self, state, reason="active", advance=0):
        self.hw.now += advance
        self.d.apply(state, self.cfg, reason)

    def test_idle_and_no_repeated_writes(self):
        self.apply("idle")
        self.assertEqual(self.hw.log, [])
        for n in range(12):
            self.apply("running", advance=1)
        self.assertEqual(self.hw.log, [6] + [PING] * 5)
        self.apply("idle")
        self.apply("idle")
        self.assertEqual(self.hw.log[-2:], [PING, 0])
        self.assertEqual(self.hw.count, 2)
        self.assertFalse(self.d.status()["connected"])

    def test_observer_power_and_reconnection(self):
        for reason in (
            "sleep",
            "detached",
            "observer-down",
            "manual",
            "no-source",
            "paused",
            "observe-only",
        ):
            self.apply("waiting")
            self.apply("waiting", reason)
            self.assertEqual(self.hw.log[-2:], [4, 0])
            self.assertEqual(self.d.mode, "auto")
            self.assertFalse(self.hw.link)

    def test_failure_retries_bounded(self):
        self.hw.error = True
        with self.assertLogs("magai", logging.ERROR):
            self.apply("running")
            self.assertEqual(self.d.retry, 51)
            self.apply("running", advance=0.9)
            self.assertEqual(len(self.hw.log), 1)
            self.apply("running", advance=0.11)
            self.assertAlmostEqual(self.d.retry, 53.01)
            for _ in range(8):
                self.apply("running", advance=65)
            self.assertAlmostEqual(self.d.retry - self.hw.now, 60)
        self.hw.error = False
        self.apply("running", advance=61)
        self.assertTrue(self.hw.link)
        self.assertFalse(self.d.error)
        self.assertEqual(self.d.failures, 0)

    def test_release_retry(self):
        self.apply("running")
        self.hw.error = True
        with self.assertLogs("magai", logging.ERROR):
            self.apply("idle")
        self.hw.error = False
        self.apply("idle", advance=1.01)
        self.assertFalse(self.d.dirty)
        self.assertFalse(self.hw.link)
        self.assertEqual(self.hw.log, [6, 0, 0])

    def test_sequence_and_mask(self):
        self.cfg["modes"].update(completed="green_slow", failed="double", waiting="orange_fast")
        self.cfg["timing"].update(failure_on_ms=150, failure_gap_ms=150, failure_pause_ms=1000)
        self.apply("running")
        self.apply("failed")
        self.apply("failed", advance=0.151)
        self.apply("failed", advance=0.151)
        self.apply("failed", advance=0.151)
        self.apply("failed", advance=0.9)
        self.apply("failed", advance=0.11)
        self.apply("waiting")
        self.apply("completed")
        self.apply("completed", advance=1.01)
        self.apply("idle")
        self.assertEqual(self.hw.log, [6, 4, 1, 4, 1, 4, 7, 3, 1, 0])

    def test_timing_hot_reload(self):
        self.cfg["modes"]["completed"] = "green_slow"
        self.apply("completed")
        self.cfg["timing"]["slow_on_ms"] = 200
        self.apply("completed")
        self.apply("completed", advance=0.21)
        self.assertEqual(self.hw.log, [3, 1])

    def test_heartbeat_read_does_not_write(self):
        self.d.check()
        self.assertEqual(self.hw.log, [QUERY])
        self.assertEqual(self.hw.count, 0)
        self.assertIsNone(self.hw.link)

    def agent_with_task(self):
        a = service.Agent.__new__(service.Agent)
        a.observer = object()
        a.observer_ready = a.sample_received = True
        a.cfg = self.cfg
        a.manual_until = 0
        a.book = Ledger()
        a.book.begin("codex", A, T, "local", time.time(), "in-progress")
        a.sources = Sources(config.ROOT, config.ROOT, a.book)
        a.sources.health = dict(local=True)
        a.sources.sample(sample(time.time()))
        a.driver = self.d
        return a

    def test_withdraw_before_using_expired_socket(self):
        a = self.agent_with_task()
        a.update(self.hw.now)
        self.assertEqual(self.hw.log, [6])
        self.hw.now += 8
        with self.assertLogs("magai", logging.WARNING):
            a.update(self.hw.now)
        self.assertFalse(a.observer_ready)
        self.assertIsNone(self.hw.link)
        self.assertEqual(self.d.mode, "auto")
        self.assertEqual(self.d.expirations, 1)
        self.assertEqual(self.hw.log, [6])
        self.hw.now += 1
        a.update(self.hw.now)
        self.assertEqual(self.hw.log, [6])
        self.assertFalse(a.accept_sample(sample(a.require_after - 0.02)))
        self.assertFalse(a.accept_sample(sample(time.time(), reason="focus")))
        fresh = sample(time.time())
        self.assertTrue(a.accept_sample(fresh))
        a.sources.sample(fresh)
        a.update(self.hw.now)
        self.assertEqual(self.hw.log, [6])
        a.observer_ready = True
        a.update(self.hw.now)
        self.assertEqual(self.hw.log, [6, 6])

    def test_target_is_not_reported_as_applied_during_backoff(self):
        self.apply("running")
        self.hw.now += 8
        with self.assertLogs("magai", logging.WARNING):
            self.assertTrue(self.d.withdraw_stale())
        self.apply("running")
        self.assertTrue(self.d.status()["pending"])
        self.assertIsNone(self.d.status()["aclc"])
        self.assertFalse(self.d.status()["connected"])
        self.apply("running", advance=0.46)
        self.assertEqual(self.d.status()["aclc"], "06")
        self.assertFalse(self.d.status()["pending"])

    def test_observer_respawn_requires_new_snapshot(self):
        a = self.agent_with_task()
        a.invalidate()
        a.update(self.hw.now)
        self.assertFalse(any(a.available(time.time()).values()))
        self.assertEqual(self.d.reason, "observer-down")
        self.assertFalse(a.accept_sample(sample(time.time() - 8, reason="start")))
        s = sample(time.time(), cable=0, reason="start")
        self.assertTrue(a.accept_sample(s))
        a.sources.sample(s)
        a.observer_ready = True
        a.update(self.hw.now)
        self.assertEqual(self.d.reason, "detached")
        self.assertEqual(self.hw.log, [])

    def test_connection_error_requires_reconciliation(self):
        a = self.agent_with_task()
        self.hw.error = True
        with self.assertLogs("magai", logging.ERROR):
            a.update(self.hw.now)
        self.assertFalse(a.observer_ready)
        self.hw.error = False
        self.hw.now += 2
        a.update(self.hw.now)
        self.assertEqual(self.hw.log, [6, 0])

    def test_slow_stages_identified_without_source_values(self):
        a = self.agent_with_task()
        a.delays = 0
        with self.assertLogs("magai", logging.WARNING) as logs:
            a.timing("select", time.monotonic() - 3, 1.5)
            with patch("magai.sources.time.monotonic", side_effect=[10, 11]):
                a.sources.check("local", lambda: "SECRET", 99)
        self.assertEqual(a.delays, 1)
        self.assertIn("stage=select", str(logs.output))
        self.assertIn("source=local", str(logs.output))
        self.assertNotIn("SECRET", str(logs.output))

    def test_temp_config_version(self):
        d = copy.deepcopy(self.cfg)
        d.pop("view_policy")
        self.assertEqual(config.validate(d)["view_policy"], "focused")
        with self.assertRaises(ValueError):
            config.validate(dict(d, view_policy="all-on-app-focus"))

    def test_session_view_config(self):
        b = Ledger()
        t = b.begin("work", A, T, "merged", 15, "prompt")
        b.move(t, "result", 16, "end")
        src = Sources(config.ROOT, config.ROOT, b)
        src.tail.healthy = True
        src.health = dict.fromkeys(("catalog", "global", "log", "local"), True)
        src.sample(sample(20, exact=A))
        src.configure(dict(self.cfg, view_policy="manual"))
        self.assertEqual(src.acknowledge(20.2), 0)
        src.configure(dict(self.cfg, view_policy="document"))
        self.assertEqual(src.acknowledge(20.2), 1)

    def test_source_disable_retains_unread_safely(self):
        s = Ledger()
        t = s.begin("work", A, T, "merged", 12, "prompt")
        x = s.begin("codex", B, U, "local", 13, "db")
        s.move(t, "result", 16, "end")
        src = Sources(config.ROOT, config.ROOT, s)
        src.configure(dict(self.cfg, sources=dict.fromkeys(self.cfg["sources"], False)))
        self.assertTrue(t.unread)
        self.assertEqual(x.state, "unknown")
        src.configure(self.cfg)
        self.assertTrue(t.unread)

    def test_private_atomic_config(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "settings"
            config.atomic(path, self.cfg)
            self.assertEqual(config.read(path), self.cfg)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            other = Path(d) / "link"
            other.symlink_to(path)
            with self.assertRaises(ValueError):
                config.read(other)

    def test_corruption_keeps_a_copy(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / "state.json"
            p.write_text('{"schema":2,"book":{"tasks":[{"bad":"row"}]}}')
            with (
                patch.object(config, "STATE", p),
                patch.object(config, "DATA", root),
                self.assertLogs("magai", logging.ERROR),
            ):
                self.assertEqual(service.load_state(), {})
            self.assertFalse(p.exists())
            self.assertEqual(len(list(root.glob("state-invalid-*.json"))), 1)

    def test_refuse_unknown_launch_entry(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "fake.plist"
            p.write_bytes(b"not this application")
            with self.assertRaises(RuntimeError):
                install.is_ours(p)
            self.assertEqual(p.read_bytes(), b"not this application")
            p.write_bytes(install.agent_bytes())
            self.assertTrue(install.is_ours(p))

    @unittest.skipUnless(hasattr(os, "O_EVTONLY"), "macOS")
    def test_write_and_atomic_replace(self):
        with tempfile.TemporaryDirectory() as d, selectors.DefaultSelector() as bus:
            watcher = Changes(bus)
            self.addCleanup(watcher.close)
            p = Path(d) / "test"
            p.touch()
            for i in range(4):
                watcher.attach(p, "config")
                if i % 2 == 0:
                    with p.open("a") as f:
                        f.write("change")
                else:
                    config.atomic(p, self.cfg)
                self.assertTrue(bus.select(0.6))
                self.assertIn("config", watcher.received())
                self.assertFalse(bus.select(0.01))
            watcher.close()

    def test_dedicated_guard_allows_no_custom_key(self):
        with self.assertRaises(ValueError):
            Guard().request(5)
