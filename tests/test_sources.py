"""Production SQL & log parser exercised on isolated, content-free sources."""

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from test_tasks import READY, A, B, M, T, U, V, sample

from magai import config
from magai.desktop import parse
from magai.model import Ledger
from magai.sources import Sources

FIX = Path(__file__).parent / "fixtures"
EPOCH = datetime(2020, 2, 26, 2, 0, tzinfo=timezone.utc).timestamp()
FILE = "codex-desktop-" + U + "-8-t0-00000.log"


def sql(root, path, ddl):
    db = sqlite3.connect(root / path, isolation_level=None)
    db.executescript(ddl)
    return db


def fixture(name):
    return json.loads((FIX / name).read_bytes())


class LocalSystem(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "sqlite").mkdir()
        self.logs = self.root / "logs"
        self.folder = self.logs / "2020/02/26"
        self.folder.mkdir(parents=True)
        self.file = self.folder / FILE
        self.file.write_bytes(b"ignored baseline record\n")
        self.stamp()
        self.h = sql(
            self.root,
            "thread_history_1.sqlite",
            """
            create table thread_turns(thread_id,turn_id,status,started_at,completed_at);
            create table thread_items(thread_id,turn_id,item_type,rollout_ordinal);
        """,
        )
        self.s = sql(
            self.root,
            "state_5.sqlite",
            """
            create table threads(id,originator,source,thread_source);
            create table thread_read_receipts(thread_id,first_unread_turn,last_published_turn);
        """,
        )
        self.g = sql(
            self.root,
            ".codex-global-state.sqlite",
            """
            create table settings(key primary key,value);
        """,
        )
        self.d = sql(
            self.root,
            "sqlite/codex.db",
            """
            create table local_thread_catalog(thread_id primary key,conversation_origin,chatgpt_async_status,
                                               source_updated_at,source_kind,missing_candidate);
            create table active_chat_turns(thread_id primary key,observed_at_ms);
        """,
        )
        self.s.execute(
            "insert into threads values(?,?,?,?)", (A, "Codex Desktop", "vscode", "user")
        )
        self.s.execute(
            "insert into threads values(?,?,?,?)",
            (B, "codex_work_desktop", "vscode", "chatgpt_handoff"),
        )
        self.b = Ledger()
        self.feed = Sources(self.root, self.logs, self.b)
        self.now = EPOCH
        self.seconds = 0
        self.sync()
        self.assertTrue(all(self.feed.available(self.now).values()))

    def tearDown(self):
        self.feed.close()
        for db in (self.h, self.s, self.d, self.g):
            db.close()
        self.tmp.cleanup()

    def stamp(self):
        os.utime(self.file, (EPOCH + 4000, EPOCH + 4000))

    def append(self, text):
        with self.file.open("a") as f:
            f.write(text + "\n")
        self.stamp()

    def sync(self, ts=None, **kw):
        self.now = ts or self.now + 1
        info = sample(self.now, start=EPOCH - 1)
        info.update(kw)
        self.feed.sample(info)
        self.feed.sync({"all"}, self.now)

    def restart(self):
        saved = json.loads(json.dumps(dict(book=self.b.dump(), sources=self.feed.dump())))
        self.feed.close()
        self.b = Ledger(saved["book"])
        self.feed = Sources(self.root, self.logs, self.b, saved["sources"])

    def task(self, sid, tid, state="inProgress"):
        self.h.execute(
            "insert into thread_turns values(?,?,?,?,?)", (sid, tid, state, self.now, None)
        )

    def active(self, sid=A):
        self.d.execute(
            "insert or replace into active_chat_turns values (?,?)", (sid, int(1000 * self.now))
        )

    def end(self, sid, tid, status="completed"):
        self.h.execute(
            "update thread_turns set status=?,completed_at=? where thread_id=? and turn_id=?",
            (status, self.now, sid, tid),
        )
        self.d.execute("delete from active_chat_turns where thread_id=?", (sid,))

    def value(self, key, obj):
        self.g.execute("insert or replace into settings values (?,?)", (key, json.dumps(obj)))

    def prompt(self, tid=T, trace=U):
        self.value(
            "chatgpt-conversation-resume-tokens-v1",
            {
                json.dumps(["test", A]): {
                    "promptMessageId": tid,
                    "turnTraceId": trace,
                    "token": "NEVER_RETAIN",
                }
            },
        )

    def revision(self, v, asynchronous=None):
        self.d.execute(
            "insert or replace into local_thread_catalog values(?,'tpp',?,?,'chatgpt',0)",
            (A, asynchronous, v),
        )

    def display(self):
        return self.b.choose(config.DEFAULT, self.feed.available(self.now))

    def test_synthetic_merged_projection(self):
        # Link via the observed client-thread-bindings pair, never by time.
        counts = []
        for e in fixture("merged.json"):
            ts = datetime.fromisoformat(e["at"].replace("Z", "+00:00")).timestamp()
            if "prompt" in e:
                self.value("client-thread-bindings-v1", {"local-chatgpt:" + M: A})
                self.prompt(e["prompt"], e["trace"])
            elif "revision" in e:
                self.revision(e["revision"])
            else:
                self.append(e["line"])
            self.sync(ts)
            if "prompt" in e:
                self.assertEqual(self.display(), "running")
                self.assertEqual(self.feed.merged.task(A).turn, e["prompt"])
                self.assertEqual(self.b.canonical(M), A)
            if "ownerRoutePath=/local/" in e.get("line", "") and self.feed.merged.task(A):
                self.assertEqual(self.display(), "running")
            n = sum(t.unread for t in self.b.tasks.values())
            if not counts or counts[-1] != n:
                counts.append(n)
        self.assertEqual(counts, [0, 1, 2, 3, 4])
        self.assertTrue(all(t.state == "result" for t in self.b.tasks.values()))
        data = json.dumps(self.feed.dump()) + json.dumps(self.b.dump())
        self.assertNotIn("NEVER_RETAIN", data)
        self.assertNotIn("response=", data)
        self.sync(front=False)
        self.assertFalse(self.feed.acknowledge(self.now))
        self.sync()
        self.assertEqual(self.feed.acknowledge(self.now), 4)
        self.assertEqual(self.display(), "idle")

    def test_synthetic_approval_projection(self):
        rows = fixture("approval.json")
        actions = []
        for line in rows:
            event = parse(line.encode())
            self.feed.merged.event(event)
            actions.append(self.b.choose(config.DEFAULT, READY))
        self.assertEqual(actions, ["waiting", "idle", "idle"])
        request = list(self.b.tasks.values())[0]
        self.assertEqual(request.state, "ended")
        self.assertEqual(request.session, parse(rows[2].encode()).other)

    def test_utc_rotation_ahead_of_local_midnight(self):
        import time
        from unittest.mock import patch

        from magai.desktop import Tail

        tail = Tail(self.logs)
        born = EPOCH - 5
        try:
            with patch.dict(os.environ, TZ="America/Los_Angeles"):
                time.tzset()
                self.assertEqual(datetime.fromtimestamp(EPOCH).day, 25)
                tail.poll(8, born, EPOCH, force=True)
                self.assertTrue(tail.healthy)
                new = self.logs / "2020/02/27"
                new.mkdir(parents=True)
                logfile = new / FILE.replace("00000.log", "00001.log")
                row = fixture("final.json")[1].replace(
                    "2020-02-26T02:11:50.000Z", "2020-02-27T00:01:00.000Z"
                )
                ts = parse(row.encode()).ts
                self.assertEqual(datetime.fromtimestamp(ts).day, 26)
                logfile.write_text(row + "\n")
                os.utime(logfile, (ts, ts))
                (_, events), fresh = tail.poll(8, born, ts, force=True)
                self.assertFalse(fresh)
                self.assertEqual([(e.kind, e.sid) for e in events], [("prepare", A)])
                self.assertFalse(tail.poll(8, born, ts + 1, force=True)[0][1])
        finally:
            time.tzset()

    def test_synthetic_status_counts_projected(self):
        # Deliberately synthetic counts for both supported local origins.
        counts = {}
        for group in fixture("terminal-counts.json"):
            for n in range(group["n"]):
                sid = f"aaaabbbb-0000-4000-b000-{len(counts) + 1000:012d}"
                self.s.execute(
                    "insert into threads values(?,?,?,?)",
                    (sid, group["origin"], "vscode", group["kind"]),
                )
                self.task(sid, U, group["status"])
                counts[sid] = group["status"]
        self.sync()
        self.assertEqual({t.session: t.state for t in self.b.tasks.values()}, counts)
        self.assertEqual(self.display(), "failed")
        self.assertEqual(sum(t.state == "failed" for t in self.b.tasks.values()), 3)
        self.assertEqual(sum(t.state == "interrupted" for t in self.b.tasks.values()), 4)

    def test_thread_sql_approval_and_tool(self):
        self.task(A, T)
        self.h.execute("insert into thread_items values(?,?,?,?)", (A, T, "commandExecution", 1))
        self.active()
        self.sync()
        self.assertEqual(self.display(), "running")
        t = self.b.find(A, T, "local")
        self.assertEqual(t.phase, "command")
        self.b.block(t, "r", self.now, "approval")
        self.sync()
        self.assertEqual(self.display(), "waiting")
        self.b.resolve("r", self.now)
        self.end(A, T, "failed")
        self.task(B, U)
        self.sync()
        self.assertEqual(self.display(), "failed")
        self.b.seen(A, self.now)
        self.assertEqual(self.display(), "running")
        self.end(B, U, "interrupted")
        self.sync()
        self.assertEqual(self.display(), "idle")

    def test_first_install_filters_historical_and_review(self):
        self.task(B, T, "failed")
        self.task(A, U)
        self.active()
        self.s.execute(
            "insert into threads values(?,?,?,?)", (M, "Codex Desktop", "vscode", "review")
        )
        self.task(M, V)
        self.active(M)
        self.feed.close()
        self.feed = Sources(self.root, self.logs, self.b)
        self.sync()
        self.assertEqual(len(self.b.tasks), 1)
        self.assertEqual(self.b.find(A, U, "local").state, "running")

    def test_delayed_origin_mapping(self):
        self.task(M, U)
        self.sync()
        self.assertFalse(self.b.tasks)
        self.s.execute(
            "insert into threads values(?,?,?,?)", (M, "Codex Desktop", "vscode", "user")
        )
        self.sync()
        self.assertEqual(self.display(), "running")

    def test_task_started_and_completed_between_polls(self):
        self.task(A, T)
        self.end(A, T)
        self.sync()
        self.assertEqual(self.display(), "completed")

    def test_receipt_without_focus_never_clears(self):
        self.task(A, T)
        self.active()
        self.sync()
        self.s.execute("insert into thread_read_receipts values(?,?,?)", (A, T, T))
        self.end(A, T)
        self.sync(exact=A)
        self.sync(exact=A)
        self.assertFalse(self.feed.acknowledge(self.now))
        self.s.execute("update thread_read_receipts set first_unread_turn=null")
        self.sync(exact=B)
        self.assertFalse(self.feed.acknowledge(self.now))
        self.sync(exact=A)
        self.assertEqual(self.feed.acknowledge(self.now), 1)

    def test_restart_scans_gap(self):
        self.task(A, T)
        self.active()
        self.sync()
        self.restart()
        self.end(A, T)
        self.task(B, U, "failed")
        self.sync()
        self.assertEqual(self.display(), "failed")
        self.assertEqual(len(self.b.tasks), 2)
        self.assertEqual(sum(t.unread for t in self.b.tasks.values()), 2)
        self.restart()
        self.sync()
        self.assertEqual(len(self.b.tasks), 2)

    def test_same_desktop_restart_inprogress_without_active_table(self):
        self.task(A, T)
        self.sync()
        self.assertEqual(self.display(), "running")
        self.restart()
        self.sync()
        self.assertEqual(self.display(), "running")
        self.end(A, T)
        self.sync()
        self.assertEqual(self.display(), "completed")

    def test_unknown_needs_new_execution_for_same_turn(self):
        self.h.execute("alter table thread_items add column created_at_ms")
        self.task(A, T)
        self.sync()
        task = self.b.find(A, T, "local")
        self.b.move(task, "unknown", self.now, "not-live-at-restart")

        def post(sid, tid, kind, delta):
            self.h.execute(
                "insert into thread_items values(?,?,?,?,?)",
                (sid, tid, kind, 1, int((self.now + delta) * 1000)),
            )
            self.sync()

        post(A, T, "reasoning", -1)
        post(B, T, "reasoning", 0.2)
        post(A, U, "commandExecution", 0.2)
        post(A, T, "userMessage", 0.2)
        self.assertEqual(self.display(), "idle")
        post(A, T, "commandExecution", 0.2)
        self.assertEqual(self.display(), "running")

    def test_desktop_lost_and_relaunch(self):
        self.task(A, T)
        self.active()
        self.sync()
        self.sync(pid=0, start=0)
        self.assertEqual(self.display(), "idle")
        self.assertEqual(self.b.find(A, T, "local").state, "unknown")
        self.sync(start=self.now + 1, pid=9)
        self.assertEqual(self.display(), "idle")
        self.end(A, T, "interrupted")
        self.sync()
        self.assertEqual(self.display(), "idle")

    def test_asleep_and_wake(self):
        self.task(A, T)
        self.active()
        self.sync()
        self.sync(sleep=True)
        self.assertEqual(self.display(), "idle")
        self.sync()
        self.assertEqual(self.display(), "running")

    def test_expired_observer(self):
        self.task(A, T)
        self.sync()
        self.assertFalse(any(self.feed.available(self.now + 16).values()))

    def test_broken_history_and_recovery(self):
        self.task(A, T)
        self.active()
        self.sync()
        path = self.root / "thread_history_1.sqlite"
        hold = self.root / "backup"
        path.rename(hold)
        with self.assertLogs("magai", logging.ERROR):
            self.sync()
        self.assertFalse(self.feed.available(self.now)["local"])
        self.assertEqual(self.display(), "idle")
        hold.rename(path)
        self.sync()
        self.assertEqual(self.display(), "running")

    def test_log_disappears(self):
        self.prompt()
        self.sync()
        self.assertEqual(self.display(), "running")
        self.file.rename(self.folder / "old")
        with self.assertLogs("magai", logging.WARNING):
            self.sync()
        self.assertEqual(self.display(), "idle")
        self.assertFalse(self.feed.available(self.now)["merged"])

    def test_sql_read_only(self):
        for channel in (
            self.feed.hist.state,
            self.feed.hist.history,
            self.feed.catdb,
            self.feed.globaldb,
        ):
            self.assertEqual(channel.db.execute("pragma query_only").fetchone(), (1,))
            with self.assertRaises(sqlite3.OperationalError):
                channel.db.execute("create table forbidden(x)")

    def test_partial_lines_log_rotation(self):
        message = fixture("merged.json")[0]["line"]
        with self.file.open("a") as f:
            f.write(message[:90])
        self.stamp()
        self.sync()
        self.assertFalse(self.b.tasks)
        self.append(message[90:])
        self.sync()
        self.assertEqual(len(self.b.tasks), 1)
        self.file.rename(self.folder / "old")
        self.append(fixture("merged.json")[1]["line"])
        self.sync()
        self.assertEqual(self.feed.routes.routes["1"], M)
        self.assertEqual(len(self.b.tasks), 1)

    def test_live_reload_no_dup(self):
        self.append(fixture("merged.json")[0]["line"])
        self.sync()
        self.prompt()
        self.sync()
        self.restart()
        self.sync()
        self.assertEqual(len(self.b.tasks), 2)  # no binding evidence in this case

    def test_unverified_numeric_codes_cannot_imply_running_or_result(self):
        self.revision(101, 3)
        self.sync()
        self.assertEqual(self.display(), "idle")
        self.revision(102, 4)
        self.sync()
        self.assertEqual(self.display(), "idle")
        self.assertFalse(self.b.tasks)

    def test_new_process_does_not_revive_stale_rows_on_unrelated_updates(self):
        self.task(A, T)
        self.active()
        self.sync()
        self.sync(pid=0, start=0)
        born = self.now + 5
        self.sync(born, pid=9, start=born)
        self.assertEqual(self.display(), "idle")
        self.revision(301)
        self.sync(pid=9, start=born)
        self.assertEqual(self.display(), "idle")
        self.assertEqual(self.b.find(A, T, "local").state, "unknown")
        self.active()
        self.sync(pid=9, start=born)
        self.assertEqual(self.display(), "running")

    def test_source_switch_does_not_track_new_work(self):
        self.feed.configure(
            dict(config.DEFAULT, sources={"work": False, "chatgpt": True, "codex": True})
        )
        self.append(fixture("merged.json")[0]["line"])
        self.value("client-thread-bindings-v1", {"local-chatgpt:" + M: A})
        self.prompt()
        self.task(B, V)
        self.sync()
        self.assertFalse(self.b.tasks)
        self.task(A, U)
        self.sync()
        self.assertEqual(self.b.find(A, U, "local").source, "codex")

    def test_codex_switch_reacquires_only_active_turn(self):
        self.feed.configure(
            dict(config.DEFAULT, sources={"work": True, "chatgpt": True, "codex": False})
        )
        self.task(A, U)
        self.active()
        self.sync()
        self.assertFalse(self.b.tasks)
        self.feed.configure(config.DEFAULT)
        self.sync()
        self.assertEqual(self.display(), "running")

    def test_global_toggle_no_false_unread(self):
        self.feed.configure(
            dict(config.DEFAULT, sources={"work": False, "chatgpt": False, "codex": False})
        )
        self.task(A, U, "completed")
        self.prompt()
        self.sync()
        self.assertFalse(self.b.tasks)
        self.feed.configure(config.DEFAULT)
        self.sync()
        self.assertEqual(self.display(), "idle")

    def test_catalog_stream_without_outcome_is_unknown(self):
        self.revision(100, 3)
        self.sync()
        self.revision(101, None)
        self.sync()
        self.assertEqual(self.display(), "idle")
        self.assertFalse(any(t.unread for t in self.b.tasks.values()))

    def test_synthetic_refresh_no_display_gap(self):
        # Actual fifth-turn log timestamps. Split every line into its own
        # notification, including the 40 ms between release and refetch.
        from unittest.mock import patch

        from test_runtime import Fake

        from magai.driver import Driver
        from magai.service import Agent

        scenario = [parse(line.encode()) for line in fixture("refresh.json")]
        base = scenario[0].ts - 1
        self.revision(EPOCH + 400)
        self.sync(base)
        self.feed.merged.sizes[A] = 16
        hw = Fake()
        agent = Agent.__new__(Agent)
        agent.cfg = config.DEFAULT
        agent.driver = Driver(hw, clock=lambda: hw.now)
        agent.sources = self.feed
        agent.book = self.b
        agent.observer = object()
        agent.observer_ready = True
        agent.manual_until = 0.0
        agent.next_scan = float("inf")

        def update(ts):
            # The log has multi-second gaps. The live loop still sends the
            # read-only controller heartbeats between these notifications.
            while hw.link and ts - hw.last_io >= 2.0:
                hw.now = hw.last_io + 1.95
                hw.request(255)
            hw.now = ts
            with patch("magai.service.time.time", return_value=ts):
                agent.update(ts)

        timeline = []
        for line, e in zip(fixture("refresh.json"), scenario):
            if e.kind == "release":
                self.prompt()
                self.sync(e.ts - 1)
                update(e.ts - 1)
            self.append(line)
            self.sync(e.ts)
            if e.kind == "route" and e.sid == A and self.now > base + 45:
                self.sync(e.ts + 0.15)
                self.feed.acknowledge(self.now)
            update(self.now)
            timeline.append((e.kind, agent.driver.mode))
            if e.kind == "snapshot":
                self.assertEqual(self.feed.merged.task(A).state, "finishing")
                self.revision(EPOCH + 530)
                self.sync(e.ts + 0.15)
                update(self.now)
                self.assertEqual(agent.driver.mode, "green_breathe")
                self.assertEqual(self.feed.acknowledge(self.now), 0)
                self.sync(self.now + config.DEFAULT["timing"]["green_on_ms"] / 1000 + 0.02)
                update(self.now)
        self.assertEqual(
            timeline[1:6],
            [(k, "orange_slow") for k in ("prepare", "route", "release", "refresh", "snapshot")],
        )
        self.assertEqual(timeline[-1], ("route", "auto"))
        self.assertEqual([x for x in hw.log if x != 255], [6, 3, 1, 0])

    def test_lost_refresh_never_implies_success(self):
        scenario = [parse(line.encode()) for line in fixture("refresh.json")]
        self.revision(101)
        self.sync(scenario[0].ts - 1)
        for line, e in zip(fixture("refresh.json"), scenario):
            if e.kind == "snapshot":
                break
            if e.kind == "release":
                self.prompt()
            self.append(line)
            self.sync(e.ts)
        t = self.feed.merged.task(A)
        self.assertEqual(t.state, "finishing")
        self.sync(self.now + 20)
        self.assertEqual(t.state, "unknown")
        self.assertFalse(t.unread)
        self.assertEqual(self.display(), "idle")

    def test_missing_log_recovery_does_not_replay_old_starts(self):
        self.append(fixture("merged.json")[0]["line"])
        self.sync()
        self.assertEqual(self.display(), "running")
        hold = self.folder / "gone"
        self.file.rename(hold)
        with self.assertLogs("magai", logging.WARNING):
            self.sync()
        self.assertEqual(self.display(), "idle")
        hold.rename(self.file)
        self.sync()
        self.assertTrue(self.feed.available(self.now)["merged"])
        self.assertEqual(self.display(), "idle")
        self.assertFalse(any(t.unread for t in self.b.tasks.values()))

    def paginated(self, change_graph=True, apply=True, old_log=False):
        records = fixture("pagination.json")
        prev = fixture("refresh.json")[5]
        self.append(prev)
        self.revision(EPOCH + 530)
        self.sync(parse(prev.encode()).ts)
        for line in records[:-1]:
            event = parse(line.encode())
            if event.kind == "route" and event.sid == B:
                self.prompt()
            if event.kind == "snapshot":
                self.revision(EPOCH + 630)
                if not change_graph:
                    line = line.replace("mappingSize=29", "mappingSize=25")
                if not apply:
                    line = line.replace("currentNodeApplied=true", "currentNodeApplied=false")
                if old_log:
                    self.feed.merged.task(A).facts.pop("prior_graph", None)
            self.append(line)
            self.sync(event.ts, front=False)
        return self.b.find(A, T, "merged")

    def test_same_page_new_graph(self):
        t = self.paginated()
        self.assertEqual(t.facts["base"], 19)
        self.assertEqual(t.facts["snapshot"], 19)
        self.assertEqual((t.facts["prior_graph"], t.facts["graph"]), (25, 29))
        self.assertTrue(t.unread)
        self.assertEqual(self.display(), "completed")
        self.sync()
        self.assertFalse(self.feed.acknowledge(self.now))
        line = fixture("pagination.json")[-1]
        self.append(line)
        self.sync(parse(line.encode()).ts, front=False)
        self.assertFalse(self.feed.acknowledge(self.now))
        self.sync()
        self.assertTrue(self.feed.acknowledge(self.now))
        self.assertEqual(self.display(), "idle")

    def test_same_size_without_any_new_history(self):
        t = self.paginated(change_graph=False)
        self.assertEqual(t.state, "unknown")
        self.assertFalse(t.unread)

    def test_final_live_background_turn_retained_until_exact_focus(self):
        previous = fixture("pagination.json")[5]
        self.append(previous)
        self.revision(EPOCH + 630)
        self.sync(parse(previous.encode()).ts)
        for line in fixture("final.json"):
            event = parse(line.encode())
            if event.kind == "snapshot":
                self.revision(EPOCH + 730)
            self.append(line)
            self.sync(event.ts, front=event.kind == "prepare")
            if event.kind == "route" and event.sid == B:
                self.prompt()
                self.sync(event.ts + 0.75, front=False)
                self.assertEqual(self.feed.merged.task(A).turn, T)
            if event.kind in ("prepare", "refresh", "release"):
                self.assertEqual(self.display(), "running")
            if event.kind == "snapshot":
                t = self.b.find(A, T, "merged")
                self.assertEqual(t.state, "result")
                self.assertEqual((t.facts["base"], t.facts["snapshot"]), (19, 19))
                self.assertEqual((t.facts["prior_graph"], t.facts["graph"]), (29, 33))
                self.assertEqual(self.display(), "completed")
                self.sync(event.ts + 10)
                self.assertFalse(self.feed.acknowledge(self.now))
            self.assertFalse(self.feed.acknowledge(self.now))
        self.assertEqual(self.display(), "completed")
        self.sync(self.now + 32.0)
        self.assertEqual(self.feed.acknowledge(self.now), 1)
        self.assertEqual(self.display(), "idle")

    def test_graph_growth_cannot_override_unapplied_snapshot(self):
        t = self.paginated(apply=False)
        self.assertFalse(t.unread)

    def test_upgrade_rechecks_exact_pending_event(self):
        t = self.paginated(old_log=True)
        self.assertEqual(t.state, "unknown")
        t.facts.pop("graph", None)
        self.restart()
        self.sync(front=False)
        self.assertEqual(self.b.find(A, T, "merged").state, "result")

    def test_upgrade_cannot_reuse_a_different_end(self):
        t = self.paginated(old_log=True)
        t.facts.pop("graph", None)
        t.changed += 1
        self.restart()
        self.sync(front=False)
        self.assertFalse(self.b.find(A, T, "merged").unread)

    def test_end_in_foreground_avoids_transient_success_flash(self):
        self.task(A, T)
        self.active()
        self.sync(exact=A)
        self.end(A, T)
        self.feed.sync({"all"}, self.now + 0.2)
        self.assertGreater(self.feed.pending_view("completed", self.now + 0.25), 0)
        self.assertFalse(self.feed.acknowledge(self.now + 0.25))
        self.sync(exact=A)
        self.assertTrue(self.feed.acknowledge(self.now))
        self.assertEqual(self.display(), "idle")

    def test_focus_wait_never_clears_an_unseen_alert(self):
        self.task(A, T)
        self.sync(exact=A)
        self.end(A, T, "failed")
        self.feed.sync({"all"}, self.now + 0.2)
        self.assertGreater(self.feed.pending_view("failed", self.now + 0.21), 0)
        self.assertEqual(self.feed.pending_view("failed", self.now + 0.5), 0)
        self.sync(exact=B)
        self.assertFalse(self.feed.acknowledge(self.now))
        self.assertEqual(self.display(), "failed")
