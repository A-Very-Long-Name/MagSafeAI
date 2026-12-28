"""Exercise the production event loop with isolated SQLite, OS signals and fake I/O.

This runner never starts a launch job, connects to the installed service, reads
the user's history, or links a real SMC driver. No injection path is installed.
"""

import argparse
import json
import os
import select
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_sources import A, B, LocalSystem, T, U, V, fixture

from magai import config as cfg
from magai import service
from magai.control import call
from magai.driver import Driver
from magai.lamp import Guard
from magai.model import tag

HERE = Path(__file__).resolve()
PROJECT = HERE.parents[1]
PLAIN_SESSION = "eeeeeeee-eeee-4eee-aeee-eeeeeeeeeeee"


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def note(*items):
    print(stamp(), *items, flush=True)


def observer():
    """Use the native event format on an ordinary pipe, no window or IOKit calls."""

    def emit(row):
        print(json.dumps(row), flush=True)

    current = None
    while True:
        data = json.loads(Path("sample.json").read_bytes())
        if data != current:
            emit(
                dict(
                    data,
                    type="sample",
                    time=time.time(),
                    reason="start" if current is None else data["reason"],
                )
            )
            current = data
        if select.select([sys.stdin.fileno()], [], [], 0.04)[0]:
            b = os.read(sys.stdin.fileno(), 128)
            if not b:
                break
            emit(dict(current, type="sample", time=time.time(), reason="poll"))


def paths(d):
    cfg.ROOT = cfg.DATA = cfg.CODEX = d
    cfg.LOGS = d / "logs"
    cfg.CONFIG = d / "config.json"
    cfg.STATE = d / "state.json"
    cfg.CONTROL = d / "control.sock"
    cfg.RUNLOCK = d / "agent.lock"
    cfg.LOGFILE = d / "events.log"
    cfg.PLIST = d / "not-a-login-item"
    service.SOCK = d / "sim.sock"


def agent():
    d = Path.cwd()
    assert d.parent == Path("/private/tmp") and (d / "lab-only").is_file()
    paths(d)
    cfg.read = partial(cfg.read, path=cfg.CONFIG)
    guard = Guard(d / "sim.sock")
    service.Driver = partial(Driver, guard=guard)
    with patch("magai.install.write_agent_manifest", side_effect=AssertionError):
        return service.main()


class Lab:
    def __init__(self, mock):
        self.db = mock
        self.d = d = mock.root
        paths(d)
        self.worker = self.guard = None
        self.info = dict(
            pid=8,
            start=time.time() - 5,
            front=False,
            locked=False,
            sleep=False,
            cable=1,
            detailed=True,
            windows=1,
            visible=1,
            watch=True,
            top=4,
            exact="",
            reason="blur",
        )
        self.begin = time.monotonic()
        (d / "lab-only").touch()
        self.sample()
        self.db.folder = cfg.LOGS / datetime.now(timezone.utc).strftime("%Y/%m/%d")
        self.db.folder.mkdir(parents=True, exist_ok=True)
        self.log = self.db.folder / self.db.file.name
        self.log.write_text("baseline\n")
        self.config = dict(cfg.DEFAULT, autostart=False, poll_seconds=0.8)
        cfg.atomic(cfg.CONFIG, self.config)
        (d / "bin").mkdir()
        p = d / "bin/events"
        import shlex

        p.write_text(
            "#!/bin/sh\nexec "
            + shlex.join([sys.executable, "-I", "-B", str(HERE), "--observer"])
            + "\n"
        )
        p.chmod(0o700)
        # Match the installed six-second lease. Other fake guard tests use
        # 950 ms to test the watchdog in isolation without the agent loop.
        source = (PROJECT / "native/guard.c").read_text()
        assert "#define LEASE_MS 950" in source
        c = d / "simulator.c"
        c.write_text(source.replace("#define LEASE_MS 950", "#define LEASE_MS 6000"))
        subprocess.run(
            [
                "/usr/bin/clang",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-DFAKE_DEVICE",
                f"-DOWNER_UID={os.getuid()}",
                "-I",
                PROJECT / "native",
                c,
                PROJECT / "tests/fake_device.c",
                "-o",
                d / "sim",
            ],
            check=True,
        )

    def launch(self):
        self.worker = subprocess.Popen([sys.executable, "-B", "-I", HERE, "--child"], cwd=self.d)

    def sample(self, **update):
        self.info.update(update)
        cfg.atomic(self.d / "sample.json", self.info)

    def event(self, line):
        with self.log.open("a") as f:
            f.write(stamp() + " " + line.split(" ", 1)[1] + "\n")

    def read(self):
        return (
            [int(x) for x in (self.d / "record").read_text().split()]
            if (self.d / "record").exists()
            else []
        )

    def wait(self, name, mode=None, unread=None, extra=None, timeout=6):
        limit = time.monotonic() + timeout
        x = None
        while time.monotonic() < limit:
            assert self.guard.poll() is None
            if self.worker.poll() is not None:
                print(cfg.LOGFILE.read_text() if cfg.LOGFILE.exists() else "startup failed")
                raise AssertionError(self.worker.returncode)
            try:
                x = call("status", timeout=0.7)
            except OSError:
                time.sleep(0.055)
                continue
            y = x["lamp"]
            if (
                x["observer_ready"]
                and (mode is None or y["mode"] == mode)
                and (y["connected"] == (y["mode"] != "auto"))
                and not y["pending"]
                and (unread is None or x["counts"]["unread"] == unread)
                and (extra is None or extra(x))
                and not y["error"]
            ):
                note(
                    name,
                    y["mode"],
                    "unread",
                    x["counts"]["unread"],
                    "last",
                    self.read()[-1:] or "-",
                    "writes",
                    len(self.read()),
                )
                return x
            time.sleep(0.055)
        print(
            (self.d / "events.log").read_text()[-2000:] if (self.d / "events.log").exists() else ""
        )
        raise AssertionError((name, x and x["lamp"], x and x["counts"]))

    def stop(self):
        for p in (self.worker, self.guard):
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()

    def prompt_without_stream(self):
        """An ordinary submission can update history without a lifecycle log."""
        sid = PLAIN_SESSION
        self.db.value(
            "chatgpt-conversation-resume-tokens-v1",
            {
                json.dumps(["test", sid]): {
                    "promptMessageId": V,
                    "turnTraceId": U,
                    "token": "NEVER_RETAIN",
                }
            },
        )
        self.wait("plain submission", "orange_slow", 0)
        self.db.d.execute(
            "insert or replace into local_thread_catalog values(?,NULL,NULL,?,'chatgpt',0)",
            (sid, time.time()),
        )
        self.wait(
            "catalog alone yields the lamp without claiming completion",
            "auto",
            0,
            lambda x: (
                x["counts"]["running"] == 0
                and any(
                    t["session"] == tag(sid)
                    and t["status"] == "unknown"
                    and t["evidence"] == "prompt-catalog-only"
                    for t in x["tasks"]
                )
            ),
            timeout=21,
        )
        assert self.read()[-2:] == [6, 0]
        self.worker.terminate()
        self.worker.wait(5)
        self.launch()
        self.wait("restart keeps stale submission silent", "auto", 0)
        self.event(
            "stamp info [electron-message-handler] chatgpt_conversation_async_status_updated "
            f"conversationId={sid} asyncStatus=streaming"
        )
        self.wait("real progress resumes", "orange_slow", 0)
        self.event(
            "stamp info [electron-message-handler] chatgpt_conversation_refetch_completed "
            f"conversationId={sid} statusAfter=cancelled"
        )
        self.wait("explicit cancellation restores system control", "auto", 0)
        assert self.read()[-2:] == [6, 0]

    def execute(self):
        self.guard = subprocess.Popen([self.d / "sim"], cwd=self.d)
        rows = fixture("final.json")
        self.db.h.execute("alter table thread_items add column created_at_ms")
        self.db.h.execute("alter table thread_items add column item_json")
        self.event(fixture("pagination.json")[5])
        self.db.revision(100)
        self.db.d.execute(
            "insert into local_thread_catalog values(?,NULL,NULL,?,'chatgpt',0)",
            (PLAIN_SESSION, time.time() - 180),
        )
        self.launch()
        self.wait("baseline", "auto", 0, lambda x: all(x["available"].values()))
        assert not self.read()
        self.event(rows[0])
        self.event(rows[1])
        self.wait("submit A", "orange_slow", 0)
        self.event(rows[2])
        self.db.prompt()
        self.wait(
            "background A, showing B",
            "orange_slow",
            0,
            lambda x: any(t["turn"] == tag(T) for t in x["tasks"]),
        )
        self.event(rows[3])
        self.event(rows[4])
        self.wait(
            "explicit refresh pending",
            "orange_slow",
            0,
            lambda x: x["tasks"][0]["status"] == "finishing",
        )
        assert self.read() == [6]
        self.db.revision(200)
        self.event(rows[5])
        self.wait("new graph 29 to 33", "green_breathe", 1)
        self.sample(front=True, reason="focus")
        self.wait("wrong active session", "green_breathe", 1, lambda x: x["focus"] == tag(B))
        self.sample(front=False, reason="blur")
        self.wait("lost app focus", "green_breathe", 1, lambda x: not x["front"])
        self.event(rows[6])
        time.sleep(0.45)
        self.wait("A selected while app inactive", "green_breathe", 1)
        self.wait(
            "three green pulses still unviewed",
            "green_breathe",
            1,
            lambda _: self.read()[-5:] == [3, 1, 3, 1, 3],
        )
        self.sample(front=True, reason="focus")
        self.wait("A active", "auto", 0)
        assert self.read()[-1] == 0

        self.sample(front=False, reason="blur")
        self.wait("background", "auto", 0, lambda x: not x["front"])
        self.db.now = time.time()
        self.db.task(A, U)
        self.db.active(A)
        self.db.task(B, V)
        self.db.active(B)
        self.wait(
            "two concurrent local tasks", "orange_slow", 0, lambda x: x["counts"]["running"] == 2
        )
        ask, reply, _ = fixture("approval.json")
        ask = ask.replace("77777777-7777-4777-b777-777777777777", A)
        self.event(
            ask.replace("received approval", "received question").replace(
                "manager:" + "a" * 32 + ":1", "undefined"
            )
        )
        time.sleep(0.35)
        self.wait("malformed request ignored", "orange_slow", 0)
        last = len(self.read())
        self.db.h.execute(
            "insert into thread_items values (?,?,?,?,?,?)",
            (
                A,
                U,
                "agentMessage",
                1,
                int(time.time() * 1000),
                json.dumps(
                    dict(id="call_demo", delivery="async", questions=[{"title": "NEVER_RETAIN"}])
                ),
            ),
        )
        self.wait(
            "card only, work continues",
            "orange_fast_software",
            0,
            lambda x: (
                x["lamp"]["notice"] == "question"
                and x["pending_cards"] == 1
                and x["lamp"]["aclc"] == "04"
                and x["counts"]["running"] == 2
                and not x["counts"]["waiting"]
            ),
        )
        # No timeout, no intervening native or green states, even
        # while the desktop continues recording work in the same turn.
        self.db.h.execute(
            "insert into thread_items values (?,?,?,?,?,?)",
            (A, U, "commandExecution", 2, int(time.time() * 1000), "{}"),
        )
        time.sleep(11.4)
        x = self.wait(
            "still flashing after 11 s of execution",
            "orange_fast_software",
            0,
            lambda x: x["pending_cards"] == 1 and x["lamp"]["aclc"] == "04",
        )
        flashes = self.read()[last:]
        assert len(flashes) >= 48
        assert flashes == [4 if i % 2 == 0 else 1 for i in range(len(flashes))]
        self.worker.terminate()
        self.worker.wait(6)
        self.launch()
        self.wait(
            "restart retains unanswered card",
            "orange_fast_software",
            0,
            lambda x: x["pending_cards"] == 1 and x["lamp"]["aclc"] == "04",
        )
        body = (
            "<send_user_message_question_reply>\n"
            + json.dumps(
                [
                    {
                        "questionItemId": json.dumps(["request_user_input_async", "call_demo", 0]),
                        "answer": "NEVER_RETAIN",
                    }
                ]
            )
            + "\n</send_user_message_question_reply>\n"
        )
        self.db.h.execute(
            "insert into thread_items values (?,?,?,?,?,?)",
            (
                A,
                U,
                "userMessage",
                3,
                int(time.time() * 1000),
                json.dumps(dict(content=[dict(type="text", text=body)])),
            ),
        )
        self.wait(
            "matching card answer returns to work",
            "orange_slow",
            0,
            lambda x: x["pending_cards"] == 0 and x["lamp"]["aclc"] == "06",
        )
        before = self.read()
        token = call("demo-state", state="failed", seconds=2.74)["id"]
        self.wait(
            "isolated failure preview does not create an unread result",
            "double",
            0,
            lambda x: x["demo"]["id"] == token and x["counts"]["running"] == 2,
        )
        self.wait(
            "preview timer restores work on the same lease",
            "orange_slow",
            0,
            lambda x: not x["demo"] and x["lamp"]["aclc"] == "06",
        )
        assert self.read()[len(before) :] == [4, 1, 4, 1] * 2 + [6]
        token = call("demo-alerts")["id"]
        self.wait(
            "preview does not inject a task",
            "orange_fast_software",
            0,
            lambda x: x["demo"]["id"] == token and not x["counts"]["waiting"],
        )
        self.event(ask)
        self.wait(
            "blocking approval overrides preview",
            "orange_fast_software",
            0,
            lambda x: not x["demo"] and x["counts"]["waiting"] == 1,
        )
        self.db.now = time.time()
        self.db.end(B, V, "failed")
        self.wait("failure queued by waiting", "orange_fast_software", 1)
        self.event(reply)
        self.wait("approved, failure takes priority", "double", 1)
        self.sample(front=True, exact=A, reason="focus")
        self.wait("wrong session cannot clear failure", "double", 1, lambda x: x["focus"] == tag(A))
        self.worker.kill()
        self.worker.wait()
        for _ in range(40):
            if self.read()[-1] == 0:
                break
            time.sleep(0.05)
        assert self.read()[-1] == 0
        self.launch()
        self.wait("restart retains failure", "double", 1, lambda x: x["counts"]["running"] == 1)
        self.sample(exact=B)
        self.wait("right session returns to running", "orange_slow", 0)
        self.sample(sleep=True, reason="sleep")
        self.wait("sleep", "auto", 0, lambda x: x["asleep"])
        self.sample(sleep=False, reason="wake")
        self.wait("wake", "orange_slow", 0)
        self.sample(cable=0, reason="power")
        self.wait("unplug", "auto", 0, lambda x: x["magsafe"] == 0)
        self.sample(cable=1, reason="power")
        x = self.wait("plug back", "orange_slow", 0)
        assert self.read()[-1] == 6

        old = x["lamp"]["write_count"]
        try:
            self.worker.send_signal(signal.SIGSTOP)
            time.sleep(6.65)
            assert self.read()[-1] == 0 and (self.d / "sim.lease").stat().st_size == 0
            note("6 s heartbeat missed, watchdog restored automatic mode")
            # Delayed events predate resumption, none may re-enable output.
            self.sample(front=False, reason="blur")
            self.sample(cable=0, reason="power")
            time.sleep(0.15)
        finally:
            self.worker.send_signal(signal.SIGCONT)
        x = self.wait(
            "resumed unplugged, no stale write",
            "auto",
            0,
            lambda x: x["lamp"]["stale_connections"] == 1 and x["magsafe"] == 0,
        )
        assert x["lamp"]["write_count"] == old and self.read()[-1] == 0
        self.sample(cable=1, reason="power")
        x = self.wait("revalidated, exactly one restoring write", "orange_slow", 0)
        assert x["lamp"]["write_count"] == old + 1 and not x["lamp"]["error"]
        assert x["lamp"]["aclc"] == "06" and self.read()[-2:] == [0, 6]

        self.sample(pid=0, start=0, reason="exit")
        self.wait("app exited", "auto", 0, lambda x: x["counts"]["unknown"] == 1)
        born = time.time() + 0.05
        self.log = self.log.with_name(self.log.name.replace("-8-t0-", "-9-t0-"))
        self.log.write_text("new process\n")
        # Remove prior-process activity; an old row must stay unknown.
        self.db.d.execute("delete from active_chat_turns")
        self.sample(pid=9, start=born, reason="launch")
        self.wait(
            "new app, stale row ignored",
            "auto",
            0,
            lambda x: x["desktop_pid"] == 9 and x["available"]["local"],
        )
        self.db.revision(201)
        time.sleep(0.55)
        self.wait("unrelated database write ignored", "auto", 0)
        self.db.now = time.time()
        self.db.active(A)
        self.wait("explicit activity restored", "orange_slow", 0)
        self.db.end(A, U, "interrupted")
        self.wait("interrupt releases", "auto", 0, lambda x: x["counts"]["running"] == 0)
        self.prompt_without_stream()
        self.stop()
        assert self.read()[-1] == 0 and not (self.d / "sim.sock").exists()
        assert "NEVER_RETAIN" not in cfg.STATE.read_text() + cfg.LOGFILE.read_text()
        assert "Broken pipe" not in cfg.LOGFILE.read_text()
        note(
            "PASS application and hardware simulated, production agent, private temporary directory only"
        )


def run():
    system = LocalSystem()
    with patch("tempfile.tempdir", "/private/tmp"):
        system.setUp()
    try:
        system.feed.close()
        lab = Lab(system)
        try:
            lab.execute()
        finally:
            lab.stop()
    finally:
        system.tearDown()


if __name__ == "__main__":
    if sys.argv[1:] == ["--observer"]:
        observer()
    elif sys.argv[1:] == ["--child"]:
        raise SystemExit(agent())
    else:
        p = argparse.ArgumentParser()
        p.add_argument("--isolated", required=True, action="store_true")
        p.parse_args()
        run()
