"""Bounded previews on the live connection and standalone calibration."""

import datetime as dt
import json
import logging
import time

from .lamp import PING, QUERY, Guard, Pattern
from .privileged import ROOT

PLAN = [
    ("auto", 2),
    ("off", 3),
    ("green", 3),
    ("orange", 3),
    ("orange_slow", 6),
    ("orange_fast", 5),
    ("green_slow", 6),
    ("double", 5.75),
]


def stamp():
    return dt.datetime.now().isoformat(timespec="milliseconds")


def alerts(config, only=None, seconds=None):
    """Generate a private question, its response and a failed turn, never IPC events."""
    from .desktop import Event, Merged, Routes
    from .model import Ledger

    # Simulated lifecycle events must never appear in the real task log.
    board = Ledger(logger=logging.Logger("magai.private-demo", logging.CRITICAL))
    session = "11111111-1111-4111-b111-111111111111"
    turn = "22222222-2222-4222-b222-222222222222"
    task = board.begin("codex", session, turn, "local", time.time(), "demo")
    view = Merged(board, Routes())
    enabled = dict(config, enabled=True, sources=dict(config["sources"], codex=True))

    def display(expected, duration, label):
        state = board.choose(enabled, dict(local=True, merged=True, request=True))
        if state != expected:
            raise RuntimeError("模拟任务状态异常，已停止测试")
        return state, duration, label

    if only:
        if only == "waiting":
            board.set_cards(task, {"111111111111": 1})
        elif only in ("failed", "completed"):
            board.move(task, only, time.time(), "demo-turn-" + only)
        label = {
            "failed": "整轮任务失败",
            "waiting": "等待回答",
            "completed": "完成待查看",
            "running": "继续工作",
        }[only]
        yield display(only, seconds, label)
        return

    # Only the bounded demo schedules a synthetic reply at 10 s.
    board.set_cards(task, {"111111111111": 1})
    yield display("waiting", 10, "提问卡，任务继续")
    board.set_cards(task, {})
    yield display("running", 3.5, "继续工作")
    view.event(Event(time.time(), "question", session, request="demo-input"))
    yield display("waiting", 8, "等待回答")
    view.event(Event(time.time(), "resolved", request="demo-input"))
    yield display("running", 4, "已回答，继续工作")
    board.move(task, "failed", time.time(), "demo-turn-failed")
    yield display("failed", 9.59, "整轮任务失败")
    board.seen(session, turn=turn)


class AlertDemo:
    """A fixed, short preview driven by the existing controller connection."""

    def __init__(self, config, now, only=None, seconds=None):
        self.id = time.monotonic_ns()
        self.phases = []
        for state, duration, label in alerts(config, only, seconds):
            now += duration
            self.phases.append((state, now, label))

    def current(self, now):
        return next((phase for phase in self.phases if now < phase[1]), None)


def follow_demo(call, state=None, seconds=None):
    """The agent owns the clock, so even a killed CLI cannot leave a preview on."""
    start = call("demo-state", state=state, seconds=seconds) if state else call("demo-alerts")
    token = start["id"]
    last = None
    try:
        while True:
            data = call("status")
            lamp = data["lamp"]
            if lamp["error"]:
                raise RuntimeError(lamp["error"])
            demo = data.get("demo")
            if not demo or demo["id"] != token:
                print(stamp(), "模拟结束，已返回自动控制", lamp["mode"], flush=True)
                return
            if last != lamp["write_count"]:
                last = lamp["write_count"]
                print(
                    stamp(),
                    "模拟",
                    demo["label"],
                    lamp["mode"],
                    "read=" + str(lamp["aclc"]),
                    "writes=" + str(last),
                    flush=True,
                )
            time.sleep(0.08)
    finally:
        call("end-demo", id=token)


def exercise(config, mode=None, seconds=None, full=False):
    g = Guard()
    timings = config["timing"]
    schedule = (
        PLAN
        if full
        else [
            (config["modes"][s], 4 if s == "idle" else 6)
            for s in ("idle", "running", "waiting", "completed", "failed")
        ]
    )
    if mode == "alerts":
        schedule = ((config["modes"][state], length) for state, length, _ in alerts(config))
    elif mode is not None:
        if mode == "question":
            mode = "waiting"
        schedule = [(config["modes"].get(mode, mode), seconds or 6)]

    def request(code, name):
        reply = g.request(code)
        print(
            stamp(),
            name,
            f"op={code:02x} read={reply.value:02x} ms={reply.ms} write={int(reply.wrote)} cable={reply.cable}",
            flush=True,
        )
        return reply

    try:
        if request(QUERY, "probe").cable != 1:
            raise RuntimeError("MagSafe 3 未连接")
        for name, delay in schedule:
            pattern = Pattern()
            t = time.monotonic()
            end = t + delay
            pattern.select(name, timings, t)
            while time.monotonic() < end:
                t = time.monotonic()
                code = pattern.advance(t)
                if code is not None:
                    request(code, name)
                elif t >= g.last_io + 1.7:
                    request(PING, name)
                deadline = min(end, g.last_io + 1.7, pattern.next)
                time.sleep(max(0, deadline - time.monotonic()))
    finally:
        try:
            if g.link:
                request(0, "reset")
                time.sleep(0.5)
                request(QUERY, "system")
        finally:
            g.close()


if __name__ == "__main__":
    exercise(json.loads((ROOT / "config.json").read_text()), full=True)
