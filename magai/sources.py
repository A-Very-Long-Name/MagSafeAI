"""Read-only projections. SQL returns metadata only, never serialized items,
title, body, token, credentials, answers, attachments, drafts or tool arguments."""

import logging
import sqlite3
import time
from pathlib import Path

from .desktop import Merged, Routes, Tail
from .model import LIVE, tag, uid

LOG = logging.getLogger("magai")
STATUS = {
    "inProgress": "running",
    "completed": "completed",
    "failed": "failed",
    "interrupted": "interrupted",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}
PHASES = {
    "reasoning": "reasoning",
    "commandExecution": "command",
    "mcpToolCall": "tool",
    "dynamicToolCall": "tool",
    "webSearch": "tool",
    "fileChange": "tool",
    "imageGeneration": "tool",
    "agentMessage": "answer",
    "userMessage": "submitted",
    "sleep": "sleep",
}
ORIGINS = {"Codex Desktop": "codex", "codex_work_desktop": "work"}


class ReadOnly:
    def __init__(self, path):
        self.path = Path(path)
        self.db = None
        self.identity = None
        self.version = None

    def close(self):
        if self.db:
            self.db.close()
        self.db = None
        self.version = None

    def open(self):
        st = self.path.stat()
        ident = (st.st_dev, st.st_ino)
        if not self.db or self.identity != ident:
            self.close()
            self.identity = ident
            self.db = sqlite3.connect(
                self.path.as_uri() + "?mode=ro", uri=True, timeout=0.06, isolation_level=None
            )
            for pragma in (
                "query_only=ON",
                "trusted_schema=OFF",
                "temp_store=MEMORY",
                "cache_size=-512",
            ):
                self.db.execute("PRAGMA " + pragma)
        return self.db

    def load(self, reader, force=False):
        db = self.open()
        v = db.execute("PRAGMA data_version").fetchone()[0]
        if v == self.version and not force:
            return None
        out = reader(db)
        self.version = v
        return out


def read_global(db):
    bindings = {}
    for key, value in db.execute("""SELECT j.key, j.value
            FROM settings s, json_each(s.value) j
            WHERE s.key='client-thread-bindings-v1' AND j.type='text'
              AND (j.key LIKE 'local-chatgpt:%' OR j.key LIKE 'client-new-thread:%')"""):
        a = uid(key.split(":", 1)[-1])
        b = uid(value)
        if a and b:
            bindings[a] = b
    # JSON extraction is done inside SQLite. Never fetch the resume credential,
    # surrounding identity, serialized setting or conversation.
    anchors = {}
    for sid, prompt, trace in db.execute("""SELECT json_extract(v.key,'$[1]'),
                      json_extract(v.value,'$.promptMessageId'),json_extract(v.value,'$.turnTraceId')
                FROM settings s, json_each(s.value) v
                WHERE s.key='chatgpt-conversation-resume-tokens-v1'
                  AND json_valid(v.key) AND v.type='object'"""):
        if uid(sid) and uid(prompt) and uid(trace):
            anchors[uid(sid)] = [uid(prompt), uid(trace)]
    return bindings, anchors


def read_catalog(db):
    catalog = {}
    # A numeric status alone proves neither execution nor completion.
    # Its presence only rules out a quick downgrade based on catalog changes.
    fields = {col[1] for col in db.execute("PRAGMA table_info(local_thread_catalog)")}
    hint = "chatgpt_async_status IS NOT NULL" if "chatgpt_async_status" in fields else "0"
    for sid, origin, stamp, async_hint in db.execute(f"""SELECT thread_id,conversation_origin,
                source_updated_at, {hint} FROM local_thread_catalog
                WHERE source_kind='chatgpt' AND missing_candidate=0"""):
        if uid(sid):
            catalog[uid(sid)] = {"work": origin == "tpp", "revision": stamp}
            if async_hint:
                catalog[uid(sid)]["async_hint"] = True
    active = {
        uid(sid): stamp / 1000
        for sid, stamp in db.execute("SELECT thread_id,observed_at_ms FROM active_chat_turns")
        if uid(sid)
    }
    return catalog, active


class History:
    fields = "rowid,thread_id,turn_id,status,started_at,completed_at"

    def __init__(self, root, book, saved=None):
        self.enabled = {"work", "codex"}
        self.history = ReadOnly(root / "thread_history_1.sqlite")
        self.state = ReadOnly(root / "state_5.sqlite")
        self.book = book
        self.head = (saved or {}).get("head")
        self.file = (saved or {}).get("file")
        self.pending = set(tuple(v) for v in (saved or {}).get("pending", []))
        self.receipts = {}
        self.last_boot = None
        self.known_desktop = None
        self.seen_version = None
        self.card_fields = False
        self.card_db = None
        self.timestamped_items = False
        self.item_key = False

    def dump(self):
        return {"head": self.head, "file": self.file, "pending": sorted(self.pending)}

    def close(self):
        self.history.close()
        self.state.close()

    def item_fields(self, h):
        if self.card_db is not h:
            fields = {r[1] for r in h.execute("PRAGMA table_info(thread_items)")}
            self.card_fields = {"created_at_ms", "item_json"} <= fields
            self.item_key = "item_id" in fields
            self.timestamped_items = "created_at_ms" in fields
            self.card_db = h

    def confirm_local(self, h, t, pid, born, now):
        # A restart of the lamp alone must not drop a tracked in-progress
        # turn. active_chat_turns can be empty even during tool execution.
        if not t or t.began < born - 1:
            return False
        same = self.known_desktop == f"{pid}-{int(born)}"
        if same and t.state in LIVE:
            return True
        self.item_fields(h)
        if not self.timestamped_items:
            return False
        # A missing liveness marker needs a *new* execution item in this
        # exact session AND turn. A user post or another turn cannot revive it.
        since = max(born, t.began, t.changed if same else self.book.opened)
        return (
            h.execute(
                """SELECT 1 FROM thread_items WHERE thread_id=? AND turn_id=?
               AND created_at_ms > ? AND created_at_ms <= ?
               AND item_type IN ('reasoning','agentMessage','commandExecution','mcpToolCall',
                                 'dynamicToolCall','webSearch','fileChange','imageGeneration')
               LIMIT 1""",
                (t.session, t.turn, int(since * 1000), int(now * 1000)),
            ).fetchone()
            is not None
        )

    def answered(self, h, sid, turn, lo, hi):
        """Return only card identifier, question index and timestamp.

        The desktop encodes replies as an exact tagged JSON envelope. Keep
        the message body and the value of each answer entirely inside SQLite.
        """
        sql = """
        WITH messages AS MATERIALIZED (
           SELECT created_at_ms ts, trim(json_extract(item_json,'$.content[0].text'),
                 char(13)||char(10)||char(9)||' ') envelope
           FROM thread_items WHERE thread_id=:sid AND turn_id=:turn
             AND item_type='userMessage' AND created_at_ms BETWEEN :lo AND :hi
             AND json_valid(item_json)
        ), bodies AS (
           SELECT ts, substr(envelope,length(:op)+1,
                       length(envelope)-length(:op)-length(:cl)) body
           FROM messages
           WHERE substr(envelope,1,length(:op))=:op AND substr(envelope,-length(:cl))=:cl
        ), ids AS MATERIALIZED (
           SELECT ts, CASE WHEN j.type='object' THEN json_extract(j.value,'$.questionItemId') END ref
           FROM bodies, json_each(CASE WHEN json_valid(body) THEN
             CASE WHEN json_type(body)='array' THEN body ELSE '[]' END ELSE '[]' END) j
        ), checked AS (
           SELECT ts,CASE WHEN typeof(ref)='text' AND length(ref)<=320 AND json_valid(ref)
                 THEN ref ELSE '[]' END k FROM ids
        )
        SELECT json_extract(k,'$[1]'), json_extract(k,'$[2]'), ts
          FROM checked WHERE json_array_length(k)=3
          AND json_extract(k,'$[0]') IN ('request_user_input_async','request_user_input')
          AND json_type(k,'$[1]')='text' AND json_type(k,'$[2]')='integer'
        """
        result = {}
        for key, index, stamp in h.execute(
            sql,
            dict(
                sid=sid,
                turn=turn,
                lo=lo,
                hi=hi,
                op="<send_user_message_question_reply>",
                cl="</send_user_message_question_reply>",
            ),
        ):
            if isinstance(key, str) and 0 < len(key) <= 180 and type(index) is int and index >= 0:
                item = (tag(key), index)
                result[item] = max(result.get(item, 0), stamp)
        return result

    def detect_card(self, h, t, now):
        # Reconstruct open cards *only inside the exact live turn*. There is
        # no lookback timeout. A restart never replays a completed turn.
        self.item_fields(h)
        if not self.card_fields or t.state not in LIVE:
            return
        lo, hi = int(t.began * 1000), int(now * 1000)
        try:
            key = "json_extract(item_json,'$.id')"
            if self.item_key:
                key = f"coalesce(nullif(item_id,''),{key})"
            rows = h.execute(
                f"""SELECT {key}, created_at_ms, json_array_length(item_json,'$.questions')
                  FROM thread_items
                  WHERE thread_id=? AND turn_id=? AND item_type='agentMessage'
                    AND created_at_ms BETWEEN ? AND ?
                    AND CASE WHEN json_valid(item_json) THEN
                      json_type(item_json,'$.questions')='array'
                      AND json_type(item_json,'$.questions[0]')='object'
                    ELSE 0 END""",
                (t.session, t.turn, lo, hi),
            ).fetchall()
            cards = {
                tag(k if isinstance(k, str) and k else ("card", stamp)): (stamp, n)
                for k, stamp, n in rows
                if type(stamp) in (int, float) and type(n) is int and n > 0
            }
            pending = {}
            times = {}
            if cards:
                replies = self.answered(h, t.session, t.turn, min(a for a, n in cards.values()), hi)
                for key, (stamp, n) in cards.items():
                    sent = sum(
                        1
                        for (ref, i), ts in replies.items()
                        if ref == key and i < n and ts >= stamp
                    )
                    if sent < n:
                        # Scope a local receipt to a single presentation. A later
                        # card, another turn or a changed question count cannot
                        # inherit an earlier skip. No titles or answers escape SQL.
                        token = tag((t.session, t.turn, key, int(stamp), n))
                        times[token] = int(stamp)
                        if token not in t.facts.get("handled_cards", {}):
                            pending[token] = n - sent
            if times != t.facts.get("card_times", {}):
                if times:
                    t.facts["card_times"] = times
                else:
                    t.facts.pop("card_times", None)
                self.book.revision += 1
            self.book.set_cards(t, pending)
        except sqlite3.OperationalError as exc:
            if "no such" not in str(exc):
                raise
            self.card_fields = False
            LOG.warning("Card metadata unavailable")

    def check_merged_cards(self, now):
        # Some Work notifications identify a local execution turn separately
        # from the merged conversation prompt. Only resolve the matching card.
        for t in self.book.tasks.values():
            if t.via != "merged" or t.source not in self.enabled or not t.card_count:
                continue
            links = t.facts.get("card_refs", {})
            if not links:
                continue
            h = self.history.open()
            self.item_fields(h)
            if not self.card_fields:
                continue
            pending = t.facts["cards"].copy()
            for entry, details in list(links.items()):
                sid, turn, stamp, number = details
                answers = self.answered(h, sid, turn, stamp, int(now * 1000))
                remaining = number - sum(1 for ref, i in answers if ref == entry and i < number)
                if remaining:
                    pending[entry] = remaining
                else:
                    pending.pop(entry, None)
                    del links[entry]
            self.book.set_cards(t, pending)

    def origin(self, db, sid):
        row = db.execute(
            "SELECT originator,source,thread_source FROM threads WHERE id=?", (sid,)
        ).fetchone()
        if not row:
            return None
        who, src, kind = row
        if src != "vscode" or kind not in (None, "user", "chatgpt_handoff", "agent_created_thread"):
            return False
        return ORIGINS.get(who, False)

    def sync(self, active, pid, born, now, force=False):
        h = self.history.open()
        s = self.state.open()
        ident = list(self.history.identity)
        if self.file != ident:
            self.head = None
            self.file = ident
        fresh = self.head is None
        first = self.last_boot != (pid, born)
        versions = (
            h.execute("PRAGMA data_version").fetchone()[0],
            s.execute("PRAGMA data_version").fetchone()[0],
            self.history.identity,
            self.state.identity,
        )
        if not (fresh or first or force or self.seen_version != versions):
            return
        high = h.execute("SELECT coalesce(max(rowid),0) FROM thread_turns").fetchone()[0]
        if self.head is not None and high < self.head:
            fresh = True
        rows = {}
        live = {
            (t.session, t.turn)
            for t in self.book.tasks.values()
            if t.via == "local" and (t.state in LIVE or t.state == "unknown")
        }
        if fresh or first:
            for row in h.execute(
                "SELECT " + self.fields + " FROM thread_turns WHERE status='inProgress'"
            ):
                if row[1] in active and active[row[1]] >= born - 1 or (row[1], row[2]) in live:
                    rows[row[1], row[2]] = row
        if not fresh:
            for r in h.execute(
                "SELECT "
                + self.fields
                + " FROM thread_turns WHERE rowid>? AND rowid<=? ORDER BY rowid",
                (self.head, high),
            ):
                rows[r[1], r[2]] = r
        for pair in live | self.pending:
            if pair in rows:
                continue
            row = h.execute(
                "SELECT " + self.fields + " FROM thread_turns WHERE thread_id=? AND turn_id=?", pair
            ).fetchone()
            if row:
                rows[pair] = row
            elif pair in live:
                old = self.book.find(*pair, "local")
                self.book.move(old, "unknown", now, "row-missing")
        pending = set()
        for _, sid, tid, status, start, end in sorted(rows.values(), key=lambda x: x[0]):
            if not uid(sid) or not uid(tid):
                continue
            t = self.book.find(sid, tid, "local")
            origin = t.source if t else self.origin(s, sid)
            if origin is None:
                pending.add((sid, tid))
                continue
            if not origin or origin not in self.enabled:
                continue
            state = STATUS.get(status, "unknown")
            # A stale inProgress row must not come back one scan after a new
            # desktop process was detected. Recheck the active thread on
            # subsequent database changes as well, until it is confirmed.
            needs_confirmation = (
                first
                or (
                    t
                    and t.state == "unknown"
                    and t.evidence in ("application-exit", "not-live-at-restart", "source-disabled")
                )
                or (bool(start) and float(start) < born - 1)
            )
            if state == "running" and (
                not pid
                or (
                    needs_confirmation
                    and (sid not in active or active[sid] < born - 1)
                    and not self.confirm_local(h, t, pid, born, now)
                )
            ):
                if t:
                    self.book.move(t, "unknown", now, "not-live-at-restart")
                continue
            if not t:
                t = self.book.begin(origin, sid, tid, "local", float(start or now), "thread-turn")
            if state == "running":
                if t.state == "unknown":
                    self.book.move(t, "running", now, "live-turn")
                if t.state in LIVE:
                    self.detect_card(h, t, now)
                    r = h.execute(
                        """SELECT item_type FROM thread_items WHERE thread_id=? AND turn_id=?
                              ORDER BY rollout_ordinal DESC LIMIT 1""",
                        (sid, tid),
                    ).fetchone()
                    phase = PHASES.get(r[0], "task") if r else "submitted"
                    if phase != t.phase:
                        t.phase = phase
                        self.book.revision += 1
            else:
                self.book.move(t, state, float(end or now), "turn-" + state)
                if state != "unknown":
                    for wait in self.book.current(sid, "request"):
                        self.book.move(wait, "ended", float(end or now), "turn-finished")
        self.receipts = {}
        for t in self.book.tasks.values():
            if t.via != "local" or not t.unread or t.session in self.receipts:
                continue
            r = s.execute(
                """SELECT first_unread_turn,last_published_turn
                         FROM thread_read_receipts WHERE thread_id=?""",
                (t.session,),
            ).fetchone()
            if r:
                self.receipts[t.session] = r
        self.pending = pending
        self.head = high
        self.last_boot = (pid, born)
        self.known_desktop = f"{pid}-{int(born)}"
        self.seen_version = versions


class Sources:
    def __init__(self, root, logs, book, saved=None):
        saved = saved or {}
        self.book = book
        self.routes = Routes()
        self.tail = Tail(logs, saved.get("tail"))
        self.merged = Merged(book, self.routes, saved.get("merged"))
        self.hist = History(root, book, saved.get("history"))
        self.hist.known_desktop = self.tail.boot
        self.globaldb = ReadOnly(root / ".codex-global-state.sqlite")
        self.catdb = ReadOnly(root / "sqlite/codex.db")
        self.active = {}
        self.health = {}
        self.failures = {}
        self.last_synced = {}
        self.first = True
        self.pid = None
        self.changes = 0
        self.after = {t.key: 0.0 for t in book.tasks.values() if t.unread}
        self.need_snapshot = True
        self.enabled = {"work", "codex", "chatgpt"}
        self.view_policy = "focused"

    def configure(self, cfg):
        self.view_policy = cfg["view_policy"]
        self.merged.prompt_only_seconds = cfg["prompt_only_seconds"]
        allowed = {k for k, v in cfg["sources"].items() if v}
        if allowed == self.enabled:
            return
        self.enabled = allowed
        self.merged.enabled = allowed
        self.hist.enabled = allowed
        self.hist.last_boot = None
        self.need_snapshot = True
        for task in self.book.tasks.values():
            if task.source not in allowed and task.state in LIVE:
                task.requests.clear()
                self.book.move(task, "unknown", time.time(), "source-disabled")
        # On re-enabling, local status is re-queried. Skipped cloud history
        # must not be presented as a fresh alert.
        if not allowed & {"chatgpt", "work"}:
            self.merged.anchors = None
            self.globaldb.close()
        if not allowed & {"work", "codex"}:
            self.hist.close()
            self.hist.head = None
        if not allowed:
            self.tail.boot = None
            self.tail.paths.clear()
            self.close()

    def close(self):
        self.globaldb.close()
        self.catdb.close()
        self.hist.close()

    def dump(self):
        return {"tail": self.tail.dump(), "history": self.hist.dump(), "merged": self.merged.dump()}

    def sample(self, s):
        self.routes.sample(s)

    def check(self, name, fn, now):
        start = time.monotonic()
        try:
            x = fn()
        except (sqlite3.Error, OSError, ValueError, TypeError) as e:
            err = type(e).__name__
            if self.failures.get(name) != err:
                LOG.error("source=%s error=%s", name, err)
            self.failures[name] = err
            self.health[name] = False
            return None
        finally:
            elapsed = time.monotonic() - start
            if elapsed >= 0.5:
                LOG.warning("slow read source=%s elapsed=%.3fs", name, elapsed)
        if name == "log" and not self.tail.healthy:
            if self.failures.get(name) != "NoMainLog":
                LOG.warning("main desktop log not found")
            self.health[name] = False
            self.failures[name] = "NoMainLog"
            return x
        if not self.health.get(name):
            LOG.info("source=%s ready", name)
        self.failures.pop(name, None)
        self.health[name] = True
        self.last_synced[name] = now
        return x

    def available(self, now):
        info = self.routes.snapshot
        alive = bool(info.get("pid")) and now - info.get("time", 0) < 15 and not info.get("sleep")
        if not alive:
            return {"local": False, "merged": False, "request": False}
        return {
            "local": self.health.get("local", False),
            "merged": all(self.health.get(x) for x in ("catalog", "global", "log"))
            and self.tail.healthy,
            "request": self.health.get("log", False) and self.tail.healthy,
        }

    def sync(self, changed=None, now=None):
        now = time.time() if now is None else now
        info = self.routes.snapshot
        pid = info.get("pid", 0)
        born = info.get("start", 0)
        if not info:
            return
        boot = (pid, born)
        app_changed = self.pid != boot
        if app_changed:
            if self.pid is not None or (self.tail.boot and self.tail.boot != f"{pid}-{int(born)}"):
                self.book.orphan({"local", "merged", "request"}, now, "application-exit")
                for task in self.book.tasks.values():
                    if task.state == "unknown":
                        task.requests.clear()
                self.merged.anchors = None
                self.merged.bound.clear()
                self.merged.work_routes.clear()
                self.merged.sizes.clear()
                self.merged.graphs.clear()
                self.tail.paths.clear()
            LOG.info("desktop pid=%d observed", pid)
            self.pid = boot
        if not pid:
            self.health = dict.fromkeys(("log", "catalog", "local", "global"), False)
            self.need_snapshot = True
            self.tail.healthy = False
            return
        if not self.enabled:
            self.health = dict.fromkeys(("log", "catalog", "local", "global"), False)
            return
        before = self.book.revision
        # Data version checks also catch missed/coalesced notifications.
        rescan = self.first or app_changed or self.need_snapshot
        globalrow = None
        if self.enabled & {"chatgpt", "work"}:
            globalrow = self.check("global", lambda: self.globaldb.load(read_global, rescan), now)
        else:
            self.health["global"] = False
        catrow = self.check("catalog", lambda: self.catdb.load(read_catalog, rescan), now)
        bindings, anchors = globalrow or ({}, None)
        catalog = None
        if catrow:
            catalog, self.active = catrow
            self.merged.active = self.active
        old_head = self.hist.head
        if self.enabled & {"work", "codex"}:
            self.check(
                "local",
                lambda: self.hist.sync(
                    self.active, pid, born, now, force=bool(catrow is not None or self.first)
                ),
                now,
            )
        else:
            self.health["local"] = False
        tail_result = self.check(
            "log",
            lambda: self.tail.poll(
                pid, born, now, force=bool(changed and ("log" in changed or "all" in changed))
            ),
            now,
        )
        seed, events = [], []
        baseline = False
        if tail_result:
            (seed, events), baseline = tail_result
            if self.tail.overflow:
                LOG.warning("desktop log discontinuity")
                self.book.orphan({"request", "merged"}, now, "log-discontinuity")
        if not self.tail.healthy:
            self.health["log"] = False
            self.book.orphan({"request", "merged"}, now, "log-discontinuity")
            self.routes.routes.clear()
            self.routes.updated.clear()
            self.routes.focused = None
            for task in self.book.tasks.values():
                if task.state == "waiting" and task.via == "local":
                    task.requests.clear()
                    self.book.move(task, "unknown", now, "lost-request-stream")
        if not self.health.get("local"):
            self.hist.close()
            self.hist.seen_version = None
        if not self.health.get("global"):
            self.globaldb.close()
        if not self.health.get("catalog"):
            self.catdb.close()
        self.need_snapshot = not all(self.health.get(k) for k in ("catalog", "log")) or (
            bool(self.enabled & {"chatgpt", "work"}) and not self.health.get("global")
        )
        if self.tail.healthy and self.health.get("log"):
            self.merged.batch(seed, events, bindings, anchors, catalog, now, baseline=baseline)
        elif bindings:
            for a, b in bindings.items():
                self.merged.linked(a, b)
        if self.health.get("local") and any(
            t.via == "merged" and t.card_count for t in self.book.tasks.values()
        ):
            try:
                self.hist.check_merged_cards(now)
            except (sqlite3.Error, OSError) as exc:
                LOG.debug("card receipts unavailable (%s)", type(exc).__name__)
        if (
            before != self.book.revision
            or old_head != self.hist.head
            or globalrow
            or catrow
            or events
            or self.first
        ):
            self.changes += 1
        # Only a fresh focus sample after detection can confirm a new result.
        self.after = {
            t.key: self.after.get(t.key, now) for t in self.book.tasks.values() if t.unread
        }
        self.first = False

    def pending_view(self, logical, now):
        info = self.routes.snapshot
        if self.view_policy == "manual" or not info.get("front"):
            return 0.0
        candidates = {self.book.canonical(sid) for sid in self.routes.routes.values()}
        if uid(info.get("exact")):
            candidates.add(self.book.canonical(info["exact"]))
        deadline = None
        for t in self.book.tasks.values():
            if not t.unread or t.source not in self.enabled:
                continue
            if (t.state == "failed") != (logical == "failed"):
                continue
            stamp = self.after.get(t.key, 0)
            if t.session not in candidates or info.get("time", 0) >= stamp:
                return 0.0
            if deadline is None or stamp < deadline:
                deadline = stamp
        return max(0.0, deadline + 0.28 - now) if deadline is not None else 0.0

    def acknowledge(self, now):
        if not self.tail.healthy or not self.health.get("log"):
            return 0
        sid = self.book.canonical(self.routes.active(now, self.view_policy))
        if not sid:
            return 0
        info = self.routes.snapshot
        if not info or not info.get("front") or not info.get("visible"):
            return 0
        seen = 0
        for task in list(self.book.tasks.values()):
            if task.session != sid or not task.unread or task.source not in self.enabled:
                continue
            if info["time"] < max(task.changed, self.after.get(task.key, 0)):
                continue
            if not self.available(now).get(task.via):
                continue
            # Receipt is supplementary. A different window or app cannot clear
            # a result even if the app synchronizes its read receipts remotely.
            receipt = self.hist.receipts.get(sid)
            if task.via == "local" and receipt and receipt[0] and receipt[1] == task.turn:
                continue
            seen += self.book.seen(sid, info["time"], "focused-session", task.turn)
        return seen
