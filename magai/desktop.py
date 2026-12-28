"""Read desktop lifecycle metadata. Unknown records cannot produce a success."""

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

from .config import DEFAULT
from .model import LIVE, tag, uid

LOG = logging.getLogger("magai")
FILE = re.compile(r"codex-desktop-([0-9a-f-]{36})-(\d+)-t0-.*\.log\Z", re.I)
HEADER = re.compile(rb"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z) (?:info|warning|warn|error) (.*)")
FIELD = re.compile(rb"(?:^| )([A-Za-z]+)=([^\s]+)")
VALID_REQ = re.compile(r"(?:manager:[a-f0-9-]{24,40}:\d+|\d{1,14}|[a-fA-F0-9-]{36})\Z")
CARD_FORWARD = b"[notifications-service] [desktop-notifications] forward show kind=question notificationId=async-question-"
TRACK = {
    CARD_FORWARD: "card-ref",
    b"[browser-session-registry] IAB_LIFECYCLE prepared local Work session route ": "prepare",
    b"[browser-session-registry] IAB_LIFECYCLE canceled local Work session route ": "release",
    b"[browser-session-registry] IAB_LIFECYCLE bound local Work Codex session route ": "bind",
    b"[browser-session-registry] IAB_LIFECYCLE removed browser session window ": "closed",
    b"[electron-message-handler] IAB_LIFECYCLE received browser sidebar owner sync ": "route",
    b"[electron-message-handler] chatgpt_conversation_refetch_started ": "refresh",
    b"[electron-message-handler] chatgpt_conversation_refetch_completed ": "snapshot",
    b"[electron-message-handler] chatgpt_conversation_async_status_updated ": "async",
    b"[electron-message-handler] chatgpt_completion_transport_recovery_completed ": "recovered",
    b"[electron-message-handler] [desktop-notifications] received approval ": "approval",
    b"[electron-message-handler] [desktop-notifications] received question ": "question",
    b"[electron-message-handler] [desktop-notifications] show notification ": "card",
    b"[electron-message-handler] [desktop-notifications] received turn-complete ": "turn-notice",
    b"[host-app-server-manager] Sending server response ": "resolved",
}
RESOLUTIONS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
    "execCommandApproval",
    "applyPatchApproval",
}


def route_id(value):
    if not isinstance(value, str):
        return None
    path = unquote(value.split("?", 1)[0].split("#", 1)[0]).rstrip("/")
    parts = path.split("/")
    if len(parts) < 3 or parts[-2] not in ("c", "local", "threads"):
        return None
    if len(parts) != 3 and not (len(parts) == 5 and parts[1] in ("g", "project", "p")):
        return None
    return uid(parts[-1])


@dataclass(frozen=True)
class Event:
    ts: float
    kind: str
    sid: str | None = None
    window: str | None = None
    other: str | None = None
    status: str | None = None
    request: str | None = None
    reason: str | None = None
    size: int = 0
    applied: bool = False
    focused: bool | None = None
    turn: str | None = None
    graph: int = 0


def parse(line, main=True):
    if not any(
        word in line[:160]
        for word in (
            b"[electron-message-handler]",
            b"IAB_LIFECYCLE",
            b"Sending server response",
            b"[notifications-service]",
        )
    ):
        return
    m = HEADER.match(line[:8192])
    if not m:
        return
    rest = m[2]
    match = next(((k, v) for k, v in TRACK.items() if rest.startswith(k)), None)
    if not match:
        if not main or b"rendererWindowFocused=" not in rest:
            return
        kind = "focus"
        rest = rest[rest.find(b" ") + 1 :]
    else:
        head, kind = match
        rest = rest[len(head) :]
    # Ignore payloads, response bodies and notification text entirely.
    if kind == "resolved":
        rest = rest.split(b" response=", 1)[0]
    try:
        ts = datetime.fromisoformat(m[1].decode().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return

    if kind == "card-ref":
        # Only event routing IDs survive parsing. The last field is the
        # same [tool, call id, index] used by structured card replies.
        try:
            ids = json.loads(rest)
            if not isinstance(ids, list) or len(ids) != 6 or not isinstance(ids[5], str):
                return
            session, turn = uid(ids[3]), uid(ids[4])
            ref = json.loads(ids[5])
            if (
                session
                and turn
                and isinstance(ref, list)
                and len(ref) == 3
                and ref[0] in ("request_user_input_async", "request_user_input")
                and isinstance(ref[1], str)
                and 0 < len(ref[1]) <= 180
                and type(ref[2]) is int
                and 0 <= ref[2] < 10000
            ):
                return Event(ts, kind, session, request=tag(ref[1]), turn=turn, size=ref[2] + 1)
        except (ValueError, TypeError, RecursionError, UnicodeError):
            pass
        return

    def get(name):
        x = re.search(rb"(?:^| )" + name.encode() + rb"=([^ \r\n]+)", rest)
        return x[1][:550].decode("ascii", "ignore") if x else None

    win = get("windowId") or get("rendererWindowId")
    if not main or not win or not win.isdecimal():
        win = None
    focused = None
    if win and get("rendererWindowFocused") in ("true", "false"):
        focused = get("rendererWindowFocused") == "true" and get("rendererWindowVisible") != "false"
    if kind == "focus":
        if not win or focused is None:
            return
        return Event(ts, kind, window=win, focused=focused)
    if kind in ("route", "closed"):
        if win:
            return Event(ts, kind, route_id(get("ownerRoutePath")), win)
        return
    sid = uid(get("conversationId"))
    if kind == "resolved":
        req = get("id")
        if get("method") in RESOLUTIONS and VALID_REQ.fullmatch(req or ""):
            return Event(ts, kind, request=tag(req))
        return
    if not sid:
        return
    if kind == "card":
        # A question banner is an attention signal. It cannot declare
        # the underlying task blocked without a valid server request.
        if (
            win
            and focused is not None
            and get("kind") == "question"
            and get("requestId") == "undefined"
        ):
            return Event(ts, kind, sid, window=win, focused=focused)
        if win and focused is not None:
            return Event(ts, "focus", window=win, focused=focused)
        return
    secondary = uid(get("browserConversationId"))
    if kind == "bind" and not secondary:
        return
    req = get("requestId")
    if kind in ("question", "approval"):
        if not VALID_REQ.fullmatch(req or ""):
            return
        req = tag(req)
    else:
        req = None
    status = (
        get("statusAfter")
        if kind == "snapshot"
        else get("statusBefore")
        if kind == "refresh"
        else get("asyncStatus")
    )
    if status not in (
        "idle",
        "streaming",
        "active-tpp-turn",
        "active-async-turn",
        "error",
        "cancelled",
        "canceled",
        "interrupted",
        "3",
        "4",
    ):
        status = None
    size = get("snapshotMappingSize") or "0"
    graph = get("mappingSize") or "0"
    return Event(
        ts,
        kind,
        sid,
        win,
        secondary,
        status,
        req,
        "explicit_update" if get("reason") == "explicit_update" else None,
        int(size) if size.isdecimal() and len(size) < 10 else 0,
        get("currentNodeApplied") == "true",
        focused,
        uid(get("turnId")),
        int(graph) if graph.isdecimal() and len(graph) < 10 else 0,
    )


class Routes:
    def __init__(self):
        self.routes = {}
        self.updated = {}
        self.focused = None
        self.focus_when = 0.0
        self.snapshot = {}
        self.focus_top = None
        self.boot = 0.0

    def sample(self, info):
        if info.get("pid") != self.snapshot.get("pid") or info.get("start") != self.snapshot.get(
            "start"
        ):
            self.routes.clear()
            self.updated.clear()
            self.focused = None
            self.focus_when = 0.0
            self.boot = info.get("start") or 0.0
        if (
            not info.get("front")
            or info.get("locked")
            or info.get("sleep")
            or info.get("reason") in ("space", "blur", "hide", "focus", "wake", "exit", "launch")
            or self.focus_top
            and self.focus_top != info.get("top")
        ):
            self.focused = None
        self.snapshot = info
        self.focus_top = info.get("top")

    def event(self, e, seed=False):
        if not e.window:
            return
        if e.kind in ("route", "closed") and e.ts >= self.updated.get(e.window, 0):
            if e.kind == "closed":
                self.routes.pop(e.window, None)
                if self.focused == e.window:
                    self.focused = None
            else:
                self.routes[e.window] = e.sid
            self.updated[e.window] = e.ts
        if not seed and e.focused is not None and e.ts >= self.focus_when:
            if e.focused:
                self.focused = e.window
            elif self.focused == e.window:
                self.focused = None
            self.focus_when = e.ts

    def active(self, now, policy="focused"):
        if policy == "manual":
            return None
        s = self.snapshot
        if (
            not s.get("front")
            or not s.get("visible")
            or not s.get("pid")
            or not s.get("detailed")
            or s.get("locked")
            or s.get("sleep")
            or not 0 <= now - s.get("time", 0) < 2.5
        ):
            return None
        if uid(s.get("exact")):
            return uid(s["exact"])
        if policy == "document":
            return None
        if s.get("windows") == 1 and len(self.routes) == 1:
            win = next(iter(self.routes))
        elif (
            policy == "focused"
            and self.focused
            and self.focused in self.routes
            and s["time"] >= self.focus_when
            and self.focus_when >= max(self.updated.values(), default=0)
            and 0 <= now - self.focus_when < 1.4
        ):
            win = self.focused
        else:
            return None
        # Require a window observation after the last navigation.
        if s["time"] < self.updated.get(win, 0):
            return None
        return self.routes.get(win)


class Tail:
    """Process-scoped offsets. Rotate safely and never consume a partial record."""

    def __init__(self, root, saved=None):
        self.root = Path(root)
        self.offsets = (saved or {}).get("offsets", {})
        self.boot = (saved or {}).get("boot")
        self.group = (saved or {}).get("group")
        self.paths = {}
        self.discovered = 0.0
        self.healthy = False
        self.overflow = False

    def dump(self):
        return dict(boot=self.boot, group=self.group, offsets=self.offsets)

    def discover(self, pid, born, now):
        dirs = set()
        for zone in (None, timezone.utc):
            d = datetime.fromtimestamp(now, zone).date()
            first = datetime.fromtimestamp(born or now, zone).date()
            days = min(31, max(1, (d - first).days + 1)) if not self.paths else 1
            for age in range(days + 1):
                dirs.add(self.root / (d - timedelta(days=age)).strftime("%Y/%m/%d"))
        files = []
        for directory in dirs:
            for f in directory.glob("codex-desktop-*-t0-*.log"):
                m = FILE.fullmatch(f.name)
                if not m or f.is_symlink():
                    continue
                try:
                    mt = f.stat().st_mtime
                except FileNotFoundError:
                    continue
                if mt >= born - 1:
                    files.append((mt, m[1], int(m[2]), f))
        matches = [v for v in files if v[2] == pid]
        if matches:
            self.group = max(matches)[1]
        current = {p.name: (p, fp == pid) for _, group, fp, p in files if group == self.group}
        if not self.paths:
            self.paths = current
        else:
            self.paths.update(current)
            self.paths = {n: a for n, a in self.paths.items() if a[0].exists()}
        self.discovered = time.monotonic()

    def poll(self, pid, born, now, force=False):
        self.overflow = False
        if not pid:
            self.healthy = False
            return ([], []), False
        boot = f"{pid}-{int(born)}"
        first = not self.paths
        fresh = self.boot != boot
        if fresh:
            self.boot = boot
            self.group = None
            self.paths = {}
            self.offsets = {}
            first = True
        if first or force or time.monotonic() - self.discovered >= 8:
            self.discover(pid, born, now)
        self.healthy = any(
            is_main and p.is_file() and not p.is_symlink() for p, is_main in self.paths.values()
        )
        if not self.healthy:
            # Never consume helper-process events without the matching main
            # process log. Rebuild the baseline only when it becomes available.
            self.boot = None
            self.paths.clear()
            return ([], []), True
        events = []
        seed = []
        for name, (p, main) in list(self.paths.items()):
            try:
                if p.is_symlink():
                    continue
                st = p.stat()
                ino, off = self.offsets.get(name, [st.st_ino, 0])
                restored = first and off > 0 and ino == st.st_ino and off <= st.st_size
                if ino != st.st_ino or off > st.st_size:
                    off = 0
                # A restart needs route state, never historic task notifications.
                start = 0 if first and main else off
                if start == st.st_size:
                    continue
                if st.st_size - start > 32 * 1024 * 1024:
                    start = st.st_size - 32 * 1024 * 1024
                    if start > off and not fresh:
                        self.overflow = True
                with p.open("rb") as f:
                    f.seek(start)
                    if start not in (0, off):
                        f.readline()
                    pos = f.tell()
                    while pos < st.st_size:
                        row = f.readline(1024 * 1024)
                        if not row or not row.endswith(b"\n"):
                            if len(row) >= 1024 * 1024:
                                while row and not row.endswith(b"\n"):
                                    row = f.readline(65536)
                                pos = f.tell()
                                continue
                            break
                        pos = f.tell()
                        e = parse(row, main)
                        if not e or e.ts < born - 1:
                            continue
                        if fresh or (restored and pos <= off):
                            if e.kind in ("route", "closed", "bind", "snapshot") or (
                                restored and e.kind in ("prepare", "release", "refresh")
                            ):
                                seed.append(e)
                        else:
                            events.append(e)
                    self.offsets[name] = [st.st_ino, max(off, pos) if restored else pos]
            except FileNotFoundError:
                self.paths.pop(name, None)
        self.offsets = {n: v for n, v in self.offsets.items() if n in self.paths}
        return (sorted(seed, key=lambda e: e.ts), sorted(events, key=lambda e: e.ts)), fresh


class Merged:
    """Correlate the signed-in desktop's local route, turn metadata and refresh."""

    def __init__(self, ledger, routes, saved=None):
        self.book = ledger
        self.routes = routes
        saved = saved or {}
        self.anchors = saved.get("anchors")
        self.catalog = saved.get("catalog", {})
        self.sizes = saved.get("sizes", {})
        self.graphs = saved.get("graphs", {})
        self.bound = set(saved.get("bound", []))
        self.enabled = {"chatgpt", "work", "codex"}
        self.work_routes = set(self.bound)
        self.active = {}
        self.prompt_only_seconds = DEFAULT["prompt_only_seconds"]
        self.restore_bindings = bool(saved and ledger.aliases)

    def product(self, sid, meta=None):
        info = self.catalog.get(sid, {}) if meta is None else meta
        if sid in self.work_routes or info.get("work"):
            return "work"
        return "chatgpt"

    def dump(self):
        # Keep only task metadata needed to continue an existing turn or compare
        # the current prompt. The desktop rebuilds all other mappings locally.
        sessions = {t.session for t in self.book.tasks.values() if t.via == "merged"}
        sessions.update(self.anchors or {})
        return dict(
            anchors=self.anchors,
            catalog={k: v for k, v in self.catalog.items() if k in sessions},
            sizes={k: v for k, v in self.sizes.items() if k in sessions},
            graphs={k: v for k, v in self.graphs.items() if k in sessions},
            bound=sorted(self.bound & sessions),
        )

    def linked(self, a, b):
        b = self.book.canonical(b)
        if not a or not b or self.book.canonical(a) == b:
            return
        # Keep the original alias for Ledger's conflict check. Converting
        # it first could accidentally link two independent conversations.
        self.book.link(a, b)
        if self.book.canonical(a) != b:
            return
        if a in self.work_routes:
            self.work_routes.discard(a)
            self.work_routes.add(b)
        if a in self.graphs:
            self.graphs.setdefault(b, self.graphs.pop(a))
        if a in self.sizes:
            self.sizes.setdefault(b, self.sizes.pop(a))
        if a in self.bound:
            self.bound.discard(a)
            self.bound.add(b)
        if self.anchors and a in self.anchors:
            self.anchors.setdefault(b, self.anchors.pop(a))
        self.join_bound_turns(b)

    def join_bound_turns(self, sid):
        """A local preparation and an already observed server prompt may join late.

        Only use an explicit ID mapping and the saved authoritative prompt/trace.
        No wall-clock proximity or title matching. 2.5.1 could accumulate the
        same split multiple times, including unrelated streaming placeholders.
        Validate the whole shape before changing any row.
        """
        b = self.book
        head = (self.anchors or {}).get(sid)
        if not head or sid not in b.aliases.values():
            return
        rows = sorted(
            (
                t
                for t in b.current(sid, "merged")
                if t.state in LIVE
                or t.unconfirmed_prompt
                or t.evidence in ("route-released", "idle-without-new-result")
            ),
            key=lambda t: t.began,
        )
        if len(rows) < 2:
            return
        pairs = []
        prep = None
        for row in rows:
            if row.turn.startswith("event-") and row.facts.get("prepared"):
                if prep:
                    return
                prep = row
            elif row.turn.startswith("event-") and row.facts.get("streaming"):
                if not pairs or prep or row.requests or row.card_count:
                    return
                pairs[-1][2].append(row)
            elif row.facts.get("anchored") and not row.facts.get("prepared") and prep:
                if prep.trace and row.trace and prep.trace != row.trace:
                    return
                pairs.append((prep, row, []))
                prep = None
            else:
                return
        if not pairs or prep or [pairs[-1][1].turn, pairs[-1][1].trace] != list(head):
            return
        if any(t.requests or t.card_count for a, h, _ in pairs[:-1] for t in (a, h)):
            return
        for index, (start, task, extras) in enumerate(pairs):
            task.source = "work"
            task.began = min(task.began, start.began)
            for name in ("prior", "prior_graph", "base"):
                if start.facts.get(name) is not None and task.facts.get(name) is None:
                    task.facts[name] = start.facts[name]
            for name in ("prepared", "streaming", "bound", "released"):
                if start.facts.get(name):
                    task.facts[name] = True
            if extras:
                task.facts["streaming"] = True
            for name in ("cards", "card_refs"):
                if start.facts.get(name):
                    task.facts[name] = {**start.facts[name], **task.facts.get(name, {})}
            task.requests = list(dict.fromkeys(task.requests + start.requests))
            if task.requests:
                b.move(task, "waiting", max(start.changed, task.changed), "bound-request")
            elif task.unconfirmed_prompt:
                b.move(task, "running", max(start.changed, task.changed), "bound-preparation")
            for tmp in [start, *extras]:
                b.tasks.pop(tmp.key)
            b.revision += 1
            if index + 1 < len(pairs):
                # A later prompt replaces this run. Do not manufacture a
                # success, a failure, or a new unread from past ambiguity.
                b.move(task, "superseded", pairs[index + 1][1].began, "new-prompt-for-session")
            b.logger.info(
                "joined work session=%s turn=%s provisional=%d",
                tag(sid),
                tag(task.turn),
                1 + len(extras),
            )
        self.work_routes.add(sid)
        return pairs[-1][1]

    def task(self, sid):
        tasks = self.book.current(sid, "merged")
        if len(tasks) > 1:
            tasks = [t for t in tasks if t.state in LIVE]
        return tasks[0] if len(tasks) == 1 else None

    def start(self, sid, ts, proof, turn=None, trace=None, source=None):
        sid = self.book.canonical(sid)
        meta = self.catalog.get(sid, {})
        source = source or self.product(sid)
        if source not in self.enabled:
            return None
        task = self.book.begin(
            source,
            sid,
            turn or "event-" + tag((sid, ts, proof)),
            "merged",
            ts,
            proof,
            "starting" if proof == "work-prepare" else "running",
            trace=trace,
        )
        task.facts.update(
            prior=meta.get("revision"),
            base=self.sizes.get(sid),
            prior_graph=self.graphs.get(sid),
            prepared=proof == "work-prepare",
        )
        return task

    def anchor(self, sid, prompt, trace, now):
        sid = self.book.canonical(sid)
        b = self.book
        if self.product(sid) not in self.enabled or b.find(sid, prompt, "merged"):
            return
        t = self.task(sid)
        if t and t.turn.startswith("event-"):
            t = b.assign_turn(t, prompt, trace)
            if t.state not in ("waiting", "running"):
                b.move(t, "running", now, "prompt-id")
        else:
            if t:
                b.move(t, "superseded", now, "new-prompt-for-session")
            t = self.start(sid, now, "prompt-id", prompt, trace)
        t.facts["anchored"] = True
        b.revision += 1

    def confirm(self, t, ts):
        if (
            not t
            or t.source not in self.enabled
            or t.state not in ("waiting", "starting", "running", "finishing", "unknown")
        ):
            return
        if t.state == "unknown" and t.evidence in (
            "source-disabled",
            "application-exit",
            "log-discontinuity",
        ):
            return
        f = t.facts
        meta = self.catalog.get(t.session, {})
        # Only an explicit refetch of the same conversation can establish
        # this phase. Its deadline merely withdraws an unconfirmed display.
        # A timer never creates a result, failure or cancellation.
        fetching = (
            f.get("anchored") and f.get("refresh_at") is not None and ts <= f["refresh_at"] + 15
        )
        if (f.get("released") or f.get("bound") or not f.get("prepared")) and f.get("snapshot"):
            revision = meta.get("revision")
            prior = f.get("prior")
            new_version = isinstance(revision, (int, float)) and (prior is None or revision > prior)
            enough = (f.get("base") is None and f["snapshot"] >= 3) or (
                f.get("base") is not None and f["snapshot"] >= f["base"] + 2
            )
            # The last page can be the same size in consecutive turns.
            # Credit growth of the renderer's merged mapping only together
            # with a real applied response, a newer catalog and the turn ID.
            if not enough and f.get("prior_graph") and f.get("graph"):
                enough = (
                    f["graph"] >= f["prior_graph"] + 2
                    and f["snapshot"] >= 3
                    and f["graph"] >= f["snapshot"]
                )
            if f.get("anchored") and enough and new_version and not f.get("cancel"):
                # Outcome deliberately stays "result", never "completed".
                self.book.move(t, "result", ts, "new-history-and-end")
                return
            if fetching and enough and not new_version:
                self.book.move(t, "finishing", ts, "waiting-for-catalog")
            elif t.state != "unknown":
                self.book.move(t, "unknown", ts, "idle-without-new-result")
        elif f.get("released") and t.state != "waiting":
            if fetching:
                self.book.move(t, "finishing", ts, "refresh-in-progress")
            elif t.state != "unknown":
                self.book.move(t, "unknown", ts, "route-released")

    def current_prompt(self, t):
        return (self.anchors or {}).get(t.session) == [t.turn, t.trace]

    def check_prompt(self, t, now):
        """A persisted prompt proves submission, never indefinite execution.

        Only the plain chat path can have nothing else for an entire turn.
        A newer catalog entry can be an edit or an intermediate update. Neither
        that entry nor an elapsed display window is an outcome or read receipt.
        """
        if t.source != "chatgpt" or t.source not in self.enabled or t.state != "running":
            return
        f = t.facts
        if (
            not f.get("anchored")
            or t.evidence not in ("prompt-id", "request-resolved", "prompt-card")
            or t.card_count
            or t.requests
            or t.session in self.work_routes
            or t.session in self.bound
            or self.active.get(t.session, -1) >= t.began
            or any(f.get(k) for k in ("streaming", "prepared", "bound", "released", "snapshot"))
        ):
            return
        # Allow asynchronous delivery of Work route bindings and refreshes.
        age = now - max(t.changed, f.get("refresh_at") or t.changed)
        if age < 15:
            return
        # A first catalog appearance can simply be a new conversation.
        # Compare two revisions of an existing conversation for the shorter path.
        meta = self.catalog.get(t.session, {})
        revision = meta.get("revision")
        prior = f.get("prior")
        if (
            isinstance(revision, (int, float))
            and isinstance(prior, (int, float))
            and revision > max(t.changed, prior)
            and not meta.get("async_hint")
            and self.current_prompt(t)
        ):
            self.book.move(t, "unknown", now, "prompt-catalog-only")
        elif age >= self.prompt_only_seconds:
            self.book.move(t, "unknown", now, "prompt-only")

    def coalescing(self, now):
        # Hold the previous orange display briefly if the release was the last
        # line of one filesystem notification. A same-ID refresh can arrive
        # in the next notification. Never hold a stale source or invent an end.
        for t in self.book.tasks.values():
            if (
                t.state == "unknown"
                and t.evidence == "route-released"
                and t.via == "merged"
                and t.source in self.enabled
                and t.facts.get("anchored")
                and 0 <= now - t.changed < 0.3
            ):
                return 0.3 - (now - t.changed)
        return 0.0

    def event(self, e, seed=False):
        b = self.book
        self.routes.event(e, seed)
        sid = b.canonical(e.sid)
        if e.kind == "bind":
            self.linked(e.sid, e.other)
            sid = b.canonical(e.other)
            self.work_routes.add(sid)
            if not seed:
                self.bound.add(sid)
                task = self.task(sid)
                if task:
                    task.facts["bound"] = True
                    if task.unconfirmed_prompt and e.ts >= task.began and self.current_prompt(task):
                        task.source = "work"
                        b.move(task, "running", e.ts, "bound-preparation")
            return
        if e.kind == "prepare":
            self.work_routes.add(sid)
        if seed:
            if e.kind == "snapshot" and e.applied and e.size and e.graph:
                self.graphs[sid] = e.graph
                # Re-open only a pending decision whose exact saved terminal
                # event is present. Neither past turns nor old alerts are replayed.
                pending = self.task(sid)
                if (
                    pending
                    and pending.facts.get("anchored")
                    and (self.anchors or {}).get(sid, [None])[0] == pending.turn
                ):
                    f = pending.facts
                    if e.ts < pending.began and e.size == f.get("base"):
                        f["prior_graph"] = e.graph
                    if (
                        pending.evidence == "idle-without-new-result"
                        and pending.changed == e.ts
                        and e.size == f.get("snapshot")
                        and e.status == "idle"
                        and e.reason == "explicit_update"
                    ):
                        f["graph"] = e.graph
            if e.kind == "snapshot" and e.applied and e.size and sid not in self.sizes:
                self.sizes[sid] = e.size
            elif e.kind == "snapshot" and e.applied and not self.book.current(sid, "merged"):
                self.sizes[sid] = e.size
            return
        if e.kind in ("route", "closed", "focus"):
            return
        if e.kind == "resolved":
            b.resolve(e.request, e.ts)
            return
        if not sid:
            return
        if e.kind in ("card", "card-ref", "approval", "question"):
            # No notification can reopen a finished turn. A submission that
            # lost its display may still receive its first actual user request.
            candidate = self.task(sid)
            if (
                candidate
                and candidate.unconfirmed_prompt
                and candidate.source in self.enabled
                and self.current_prompt(candidate)
                and e.ts >= candidate.began
                and (not e.turn or e.turn == candidate.turn)
                and not any(q.state in LIVE for q in b.current(sid))
            ):
                b.move(candidate, "running", e.ts, "prompt-card")
        if e.kind in ("card", "card-ref"):
            # Local turns have their own exact SQL projection, even if no
            # notification was shown. Never double-count their OS banners.
            active = [t for t in b.current(sid) if t.state in LIVE]
            if (
                len(active) != 1
                or active[0].via != "merged"
                or active[0].source not in self.enabled
            ):
                return
            task = active[0]
            if e.ts < task.began:
                return
            fallback = tag(("banner", task.turn))
            pending = task.facts.get("cards", {}).copy()
            if e.kind == "card":
                if not pending:
                    pending[fallback] = 1
            elif e.turn and e.request and e.size > 0:
                pending.pop(fallback, None)
                refs = task.facts.setdefault("card_refs", {})
                old = refs.get(e.request)
                if not old or e.size > old[3]:
                    refs[e.request] = [e.sid, e.turn, int(e.ts * 1000), e.size]
                    pending[e.request] = e.size
            b.set_cards(task, pending)
            return
        if e.kind in ("approval", "question"):
            tasks = [x for x in b.current(sid) if x.state != "unknown"]
            # The server request is sufficient to show waiting. Its resolution
            # alone cannot say whether the associated task finished.
            product = tasks[0].source if tasks else "work"
            if product not in self.enabled:
                return
            if len(tasks) == 1 and tasks[0].via != "request":
                t = tasks[0]
            else:
                t = b.begin(product, sid, "event-" + e.request, "request", e.ts, "unbound-request")
            b.block(t, e.request, e.ts, "blocking-" + e.kind)
            return
        if e.kind == "turn-notice":
            # A generic notification carries no success/failure status.
            for q in b.current(sid, "request"):
                b.move(q, "ended", e.ts, "turn-notice")
            for q in b.current(sid, "merged"):
                if q.card_count and e.ts >= q.began and (not e.turn or e.turn == q.turn):
                    b.set_cards(q, {})
            return
        if self.product(sid) not in self.enabled:
            return
        t = self.task(sid)
        if t and e.ts < t.began and not t.facts.get("anchored"):
            return
        if e.kind == "prepare":
            if t and t.facts.get("anchored") and not t.facts.get("prepared") and t.began >= e.ts:
                t.source = "work"
                t.facts["prepared"] = True
                if t.unconfirmed_prompt and self.current_prompt(t):
                    b.move(t, "running", e.ts, "bound-preparation")
                return
            if t:
                b.move(t, "superseded", e.ts, "next-preparation")
            self.start(sid, e.ts, "work-prepare", source="work")
            return
        if e.kind == "release":
            if t and t.facts.get("prepared"):
                t.facts["released"] = True
                self.confirm(t, e.ts)
            return
        if e.kind == "recovered":
            # A repaired transport says nothing about the outcome of the turn.
            return
        if e.kind not in ("refresh", "async", "snapshot"):
            return
        # The observed build supplied only named running states. Numeric
        # asyncStatus values alone do not attest to an active or finished turn.
        if e.status in ("streaming", "active-async-turn", "active-tpp-turn"):
            if not t:
                t = self.start(sid, e.ts, "streaming")
            if not t:
                return
            if t.state != "waiting":
                b.move(t, "running", e.ts, "streaming")
            t.facts["streaming"] = True
        if e.kind == "refresh" and e.reason == "explicit_update" and t:
            if t.facts.get("anchored"):
                t.facts["refresh_at"] = e.ts
                b.revision += 1
                self.confirm(t, e.ts)
        if e.kind != "snapshot":
            return
        if e.applied and e.size:
            self.sizes[sid] = e.size
            if e.graph:
                self.graphs[sid] = e.graph
        if not t:
            return
        if e.status in ("cancelled", "canceled", "interrupted"):
            b.move(
                t,
                "interrupted" if e.status == "interrupted" else "cancelled",
                e.ts,
                "explicit-stop",
            )
        elif e.status == "error":
            b.move(t, "failed", e.ts, "explicit-error")
        elif e.status == "idle" and e.reason == "explicit_update" and e.applied:
            t.facts["snapshot"] = e.size
            t.facts["graph"] = e.graph
            b.revision += 1
            self.confirm(t, e.ts)
        elif e.reason == "explicit_update":
            t.facts.pop("refresh_at", None)
            if e.status in ("streaming", "active-async-turn", "active-tpp-turn"):
                t.facts.pop("released", None)
            b.revision += 1

    def batch(self, seed, events, bindings, anchors, catalog, now, baseline=False):
        repaired = {}
        if self.restore_bindings and not baseline and self.anchors:
            for sid in {self.book.canonical(a) for a in self.book.aliases}:
                if sid not in self.anchors:
                    continue
                t = self.join_bound_turns(sid)
                if t and (anchors is None or anchors.get(sid) == self.anchors[sid]):
                    repaired[sid] = t
        self.restore_bindings = False
        for a, b in bindings.items():
            self.linked(a, b)
        if catalog:
            self.work_routes.update(s for s, c in catalog.items() if c.get("work"))
        for e in seed:
            if e.kind not in ("prepare", "release", "refresh"):
                self.event(e, True)
            # A previously split turn may have ended while the old listener
            # had no unique task. Never start a task from seed records.
            if repaired and e.kind in ("prepare", "release", "refresh", "snapshot"):
                sid = self.book.canonical(e.sid)
                t = repaired.get(sid)
                if not t or e.ts < t.began or t.state not in LIVE | {"unknown"}:
                    continue
                if e.kind == "prepare":
                    if e.ts > t.began:
                        repaired.pop(sid, None)
                elif e.ts >= t.changed and self.task(sid) is t:
                    self.event(e)
        if baseline or self.anchors is None:
            self.anchors = anchors if anchors is not None else self.anchors
            if catalog is not None:
                self.catalog = catalog
        changes = (
            {}
            if anchors is None or self.anchors is None
            else {
                sid: v for sid, v in anchors.items() if v[0] != (self.anchors.get(sid) or [None])[0]
            }
        )
        # Bind changed prompt IDs before consuming terminal records from one flush.
        for e in events:
            if e.kind in (
                "release",
                "refresh",
                "snapshot",
                "async",
                "recovered",
                "card",
                "card-ref",
            ):
                sid = self.book.canonical(e.sid)
                if sid in changes:
                    self.anchor(sid, *changes.pop(sid), e.ts)
            self.event(e)
        for sid, (prompt, trace) in changes.items():
            self.anchor(sid, prompt, trace, now)
        if anchors is not None:
            self.anchors = anchors
        if catalog is not None:
            for sid, meta in catalog.items():
                t = self.task(sid)
                if t and meta.get("work") and t.source != "work":
                    t.source = "work"
                    self.book.revision += 1
            self.catalog = catalog
        for t in list(self.book.tasks.values()):
            if t.via == "merged" and t.state not in ("completed", "result", "failed"):
                self.confirm(t, now)
                self.check_prompt(t, now)
