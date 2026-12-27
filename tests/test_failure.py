"""Double amber must work independently of native blink timing and never reset mid-test."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_runtime

from magai import cli, config, install
from magai.exercise import AlertDemo


class FailurePreview(unittest.TestCase):
    setUp = test_runtime.Runtime.setUp
    agent_with_task = test_runtime.Runtime.agent_with_task

    def run_action(self, agent, action="demo-state", **args):
        with patch("magai.service.time.monotonic", return_value=self.hw.now):
            return agent.command(dict(action=action, **args))

    def test_single_failure_keeps_connection_and_returns_to_work(self):
        agent = self.agent_with_task()
        agent.update(self.hw.now)
        before = agent.book.dump()
        start = self.hw.now
        self.assertTrue(self.run_action(agent, state="failed", seconds=13.7)["ok"])
        for i in range(40):
            self.assertTrue(self.d.preview)
            self.assertEqual(self.d.mode, "double")
            self.assertEqual(self.hw.last, (4, 1, 4, 1)[i % 4])
            self.assertAlmostEqual(self.d.next - self.hw.now, (0.2, 0.17, 0.2, 0.8)[i % 4])
            self.hw.now = self.d.next
            agent.update(self.hw.now)
        agent.update(start + 13.71)
        self.assertIsNone(agent.demo)
        self.assertFalse(self.d.preview)
        self.assertEqual(self.hw.log, [6] + [4, 1, 4, 1] * 10 + [6])
        self.assertEqual(agent.book.dump(), before)

    def test_actual_card_preempts_simulated_failure(self):
        a = self.agent_with_task()
        a.update(self.hw.now)
        result = self.run_action(a, state="failed", seconds=16)
        self.assertTrue(result["ok"])
        task = next(iter(a.book.tasks.values()))
        a.book.set_cards(task, {"aaaaaaaaaaaa": 1})
        a.update(self.hw.now)
        self.assertIsNone(a.preview)
        self.assertEqual(self.d.mode, "orange_fast_software")
        self.assertFalse(self.run_action(a, state="failed", seconds=16)["ok"])
        a.book.set_cards(task, {})
        a.update(self.hw.now)
        self.assertEqual(self.hw.log, [6, 4, 6])

    def test_stop_preview_does_not_stop_automatic_control(self):
        a = self.agent_with_task()
        a.update(self.hw.now)
        token = self.run_action(a, state="failed", seconds=24)["id"]
        self.assertFalse(self.run_action(a, state="failed", seconds=2)["ok"])
        self.run_action(a, "end-demo", id=token + 1)
        self.assertTrue(a.demo)
        self.run_action(a, "end-demo", id=token)
        self.assertIsNone(a.preview)
        self.assertEqual(self.hw.log, [6, 4, 6])

    def test_preview_commands_are_bounded_and_allow_only_logical_states(self):
        a = self.agent_with_task()
        for state in ["orange", "double", "off", "auto", "00", None, {"state": "failed"}]:
            self.assertFalse(self.run_action(a, state=state, seconds=10)["ok"])
        for seconds in (-1, 0, False, None, "10", 121, float("nan"), float("inf")):
            self.assertFalse(self.run_action(a, state="failed", seconds=seconds)["ok"])
        self.assertFalse(self.hw.log)
        for state in ("running", "waiting", "failed", "completed"):
            p = AlertDemo(self.cfg, 10, state, 4)
            self.assertEqual(p.current(10)[0], state)
            self.assertIsNone(p.current(14))

    def test_live_cli_never_acquires_manual_test(self):
        with (
            patch.object(cli.cfg, "read", return_value=self.cfg),
            patch.object(cli.cfg, "CONFIG") as setting,
            patch.object(cli, "optional", return_value={"agent": "running"}) as ipc,
            patch.object(cli, "follow_demo") as preview,
            patch.object(cli, "exercise") as direct,
        ):
            setting.exists.return_value = True
            for mode in ("failed", "question", "waiting", "completed", "running"):
                ipc.reset_mock()
                cli.test(SimpleNamespace(mode=mode, seconds=16))
                ipc.assert_called_once_with("status")
                preview.assert_called_with(cli.call, "waiting" if mode == "question" else mode, 16)
            direct.assert_not_called()

    def test_only_stock_failure_profile_is_migrated(self):
        old = copy.deepcopy(self.cfg)
        old["modes"]["failed"] = "orange_burst"
        old["timing"].update(failure_on_ms=150, failure_gap_ms=150, failure_pause_ms=1000)
        data = copy.deepcopy(old)
        with patch.object(config, "read", return_value=old):
            install.upgrade_failure_profile(data)
            self.assertEqual(data, self.cfg)
            for k, new in (
                ("failure_count", 3),
                ("failure_gap_ms", 170),
                ("failure_burst_ms", 500),
                ("failure_pause_ms", 1200),
            ):
                custom = copy.deepcopy(old)
                custom["timing"][k] = new
                original = copy.deepcopy(custom)
                install.upgrade_failure_profile(custom)
                self.assertEqual(custom, original)
        with patch.object(config, "read", return_value=self.cfg):
            custom = copy.deepcopy(old)
            install.upgrade_failure_profile(custom)
            self.assertEqual(custom, old)
