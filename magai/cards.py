"""Optional, read-only macOS card indicators. The renderer can omit OS banners."""

import json
import logging
import math
import os
import selectors
import subprocess
import tempfile
import time
from pathlib import Path

from . import config as cfg
from .model import LIVE, tag, uid

LOG = logging.getLogger("magai")
BUNDLE = "bin/MagSafeAI Cards.app"
FLAGS = (
    "root",
    "pair",
    "send",
    "skip",
    "next",
    "other",
    "reply",
    "submit",
    "update",
    "composer",
    "limited",
    "conflict",
)
COUNTS = ("nodes", "classes", "fields", "buttons", "matched_bounds", "web", "depth")


def evidence(row):
    """A question requires a real panel or its specific controls. Text never qualifies."""
    if row.get("conflict") or row.get("web") != 1:
        return None
    group = row.get("root") or row.get("other") or row.get("reply")
    if row.get("update") and group and not row.get("pair"):
        return "submitted"
    if row.get("pair") and (row.get("skip") and (row.get("send") or row.get("next"))):
        return "card"
    if group and row.get("skip") and (row.get("send") or row.get("next")):
        return "card"
    if row.get("root") and (row.get("reply") or row.get("other")):
        return "card"
    if row.get("composer") and not group and not row.get("limited") and not row.get("skip"):
        return "composer"
    return None


def window_session(row, count, routes, began, book):
    """Prefer an exact app document. Fallback needs ONE unchanged route and window."""
    if row.get("conflict") or row.get("web") != 1:
        return None
    direct = book.canonical(uid(row.get("route")))
    if count == 1 and len(routes.routes) == 1:
        win, sid = next(iter(routes.routes.items()))
        if routes.updated.get(win, 0) > began:
            return None
        sid = book.canonical(sid)
        if direct and sid and direct != sid:
            return None
        return direct or sid
    return direct


def marker(t):
    # The dictionary already belongs to one task. Its provisional turn ID
    # may be replaced by a prompt after we have observed the card.
    legacy = tag(("control-card", t.turn))
    return legacy if legacy in t.facts.get("cards", {}) else tag("control-card")


def clear(book, t):
    pending = t.facts.get("cards", {}).copy()
    if pending.pop(marker(t), None) is not None:
        book.set_cards(t, pending)


def authorize():
    app = cfg.APP / BUNDLE
    if not app.is_dir() or app.is_symlink():
        raise RuntimeError("请先安装新版 MagSafeAI")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", app], check=True, timeout=6)
    subprocess.run(
        ["/usr/bin/open", "-n", "-g", "-W", app, "--args", "--authorize"], check=True, timeout=20
    )


class CardReader:
    """Launch the optional signed app through Launch Services under its own identity.

    Two private FIFOs are unlinked once the app has acknowledged the connection.
    Only P (trust), S (structural flags) and Q (quit) go to the child.
    """

    def __init__(self, bus):
        self.bus = bus
        self.proc = self.tmp = self.input = self.output = None
        self.buffer = b""
        self.retry = 0.0
        self.next = float("inf")
        self.sent = None
        self.enabled = False
        self.trusted = None
        self.samples = 0
        self.failures = 0
        self.summary = {}
        self.pending = {}
        self.closures = {}
        self.local_at_scan = {}
        self.local_panels = {}
        self.idle = True
        self.foreground = False
        self.watching = False
        self.permission_retries = 0
        self.recheck_at = 0
        self.last_good = 0.0
        self.last_request = 0.0
        self.closing = []

    def start(self, now):
        self.tmp = tempfile.TemporaryDirectory(prefix=".cards-", dir=cfg.DATA)
        path = Path(self.tmp.name)
        a, b = path / "ask", path / "status"
        for f in (a, b):
            os.mkfifo(f, 0o600)
        self.input = os.open(a, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
        self.output = os.open(b, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
        self.bus.register(self.output, selectors.EVENT_READ, "cards")
        self.proc = subprocess.Popen(
            [
                "/usr/bin/open",
                "-n",
                "-g",
                "-j",
                "-W",
                "--stdin",
                a,
                "--stdout",
                b,
                cfg.ROOT / BUNDLE,
                "--args",
                "--observe",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        self.sent = now
        self.next = now + 6

    def stop(self):
        if self.input is not None:
            try:
                os.write(self.input, b"Q")
            except OSError:
                pass
        if self.output is not None:
            try:
                self.bus.unregister(self.output)
            except (ValueError, KeyError, OSError):
                pass
        for f in (self.input, self.output):
            if f is not None:
                os.close(f)
        if self.tmp:
            self.tmp.cleanup()
        if self.proc:
            self.closing.append(self.proc)
        self.proc = self.input = self.output = self.tmp = self.sent = None
        self.buffer = b""
        self.last_request = 0
        self.next = float("inf")
        self.pending.clear()
        self.closures.clear()
        self.local_at_scan.clear()
        self.local_panels.clear()
        self.idle = True
        self.watching = False

    def refresh(self):
        # AXIsProcessTrusted may stay false in an already-running process
        # after the user grants permission. Never open Settings on our own.
        self.stop()
        self.retry = self.next = self.recheck_at = self.permission_retries = 0
        self.trusted = None
        self.summary = {}

    def close(self):
        self.stop()
        for p in self.closing:
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    def offline(self, now):
        self.stop()
        self.trusted = None
        self.failures += 1
        self.retry = self.next = now + min(120, 2 ** min(self.failures, 7))
        LOG.warning("card observer disconnected, failures=%d", self.failures)

    def status(self):
        return dict(
            enabled=self.enabled,
            watching=self.watching,
            trusted=self.trusted,
            connected=self.proc is not None,
            samples=self.samples,
            failures=self.failures,
            **self.summary,
        )

    def tick(self, now, settings, sources, ready):
        book = sources.book
        self.closing = [p for p in self.closing if p.poll() is None]
        enabled = (
            settings.get("card_accessibility", False)
            and settings["enabled"]
            and any(settings["sources"].values())
        )
        if enabled != self.enabled:
            self.enabled = enabled
            self.retry = 0
            self.next = 0
        if not enabled:
            if self.proc:
                self.stop()
            self.next = float("inf")
            self.trusted = None
            self.summary = {}
            self.forget(book)
            return
        if not self.proc:
            if now >= self.retry:
                try:
                    self.start(now)
                except (OSError, ValueError, RuntimeError):
                    self.offline(now)
            return
        if self.trusted is False and self.recheck_at and now >= self.recheck_at:
            self.stop()
            self.trusted = None
            self.recheck_at = 0
            self.next = 0
            return
        if self.proc.poll() is not None or (self.sent is not None and now - self.sent >= 6):
            self.offline(now)
            return
        if self.sent is not None or (now < self.next and not self.idle):
            return
        meta = sources.routes.snapshot
        can_scan = ready and meta.get("pid") and not meta.get("locked") and not meta.get("sleep")
        available = sources.available(time.time())
        # A late panel may be the first real activity after a plain chat
        # catalog update. Never scan indefinitely for an uncertain prompt.
        wall = time.time()
        visible = {book.canonical(s) for s in sources.routes.routes.values()}
        visible.add(book.canonical(uid(meta.get("exact"))))
        watch = [
            t
            for t in book.tasks.values()
            if (t.via == "merged" or (t.via == "local" and t.card_count))
            and (
                t.state in LIVE
                or (
                    t.unconfirmed_prompt
                    and t.session in visible
                    and 0 <= wall - t.began < settings["prompt_only_seconds"]
                    and sources.merged.current_prompt(t)
                )
            )
            and settings["sources"].get(t.source)
            and available.get(t.via)
        ]
        # Only an active merged turn or a pending local card needs AX.
        scan = bool(can_scan and self.trusted and watch)
        if not scan and now < self.next:
            return
        self.idle = not scan
        self.watching = scan
        self.foreground = bool(meta.get("front"))
        if not scan:
            self.summary = {}
            self.closures.clear()
            self.local_panels.clear()
        self.last_request = time.time()
        self.pending = {t.session: t.turn for t in watch} if scan else {}
        self.local_at_scan = {
            t.session: next(iter(t.facts["cards"]))
            for t in watch
            if scan and t.via == "local" and t.card_count == 1
        }
        self.pid = meta.get("pid") if scan else None
        try:
            os.write(self.input, b"S" if scan else b"P")
            self.sent = now
            self.next = now + 6
        except OSError:
            self.offline(now)

    def forget(self, book):
        for t in list(book.tasks.values()):
            if t.via == "merged" and t.state in LIVE and t.card_count:
                clear(book, t)

    def incoming(self, settings, sources, ready):
        now = time.monotonic()
        try:
            self.buffer += os.read(self.output, 32768)
            if len(self.buffer) > 16384:
                raise ValueError()
            if b"\n" not in self.buffer:
                return
            line, self.buffer = self.buffer.split(b"\n", 1)
            data = json.loads(line)
            if not isinstance(data, dict) or type(data.get("trusted")) is not bool:
                raise ValueError()
            if self.tmp:
                self.tmp.cleanup()
                self.tmp = None
            self.sent = None
            self.failures = 0
            if self.trusted != data["trusted"]:
                self.trusted = data["trusted"]
                LOG.info("card observer accessibility=%s", self.trusted)
            if not self.trusted:
                if not self.recheck_at and self.permission_retries < 3:
                    self.recheck_at = now + (8, 22, 50)[self.permission_retries]
                    self.permission_retries += 1
                self.forget(sources.book)
                self.next = now + 3
                self.summary = {}
                return
            self.permission_retries = self.recheck_at = 0
            self.next = (
                now + (10 if self.idle else settings["card_poll_seconds"])
                if self.last_request
                else now
            )
            if not ready or "rows" not in data:
                return
            snapshot = sources.routes.snapshot
            if (
                snapshot.get("pid") != data.get("pid")
                or self.pid != data.get("pid")
                or snapshot.get("sleep")
                or snapshot.get("locked")
                or not settings["enabled"]
                or not settings.get("card_accessibility")
                or not 0 <= time.time() - self.last_request < 2.5
            ):
                self.local_panels.clear()
                self.closures.clear()
                return
            self.accept(data, settings, sources, sources.available(time.time()))
        except (ValueError, KeyError, TypeError, OSError, OverflowError, AttributeError):
            self.offline(now)

    def accept(self, data, settings, sources, available=None):
        book = sources.book
        windows = data["windows"]
        rows = data["rows"]
        if (
            type(windows) is not int
            or not 0 <= windows <= 64
            or not isinstance(rows, list)
            or len(rows) > min(5, windows)
        ):
            raise ValueError()
        if not isinstance(data.get("ms"), (float, int)) or not math.isfinite(data["ms"]):
            raise ValueError()
        observations = []
        answers = {}
        panels = set()
        for row in rows:
            # The native C comparison (limit != 0) is an NSNumber 0/1,
            # even though the remaining Objective-C BOOL flags are JSON booleans.
            if (
                isinstance(row, dict)
                and type(row.get("limited")) is int
                and row["limited"] in (0, 1)
            ):
                row = dict(row, limited=bool(row["limited"]))
            if not isinstance(row, dict) or not all(type(row.get(k)) is bool for k in FLAGS):
                raise ValueError()
            if any(type(row.get(k)) is not int or not 0 <= row[k] <= 1000 for k in COUNTS):
                raise ValueError()
            sid = window_session(row, windows, sources.routes, self.last_request, book)
            result = evidence(row)
            observations.append(
                dict(
                    identified=bool(sid),
                    exact=bool(uid(row.get("route"))),
                    indicator=result,
                    **{k: row[k] for k in FLAGS + COUNTS},
                )
            )
            if sid and result:
                answers.setdefault(sid, set()).add(result)
                if result == "card" and row["root"] and row["pair"]:
                    panels.add(sid)
        self.samples += 1
        self.last_good = time.time()
        self.summary = dict(
            checked=self.last_good, windows=windows, ms=data["ms"], observations=observations
        )
        confirmed = {}
        local_panels = {}
        for sid, signals in answers.items():
            candidates = [
                t
                for t in book.current(sid)
                if t.state in LIVE
                or ("card" in signals and t.unconfirmed_prompt and sources.merged.current_prompt(t))
            ]
            if len(candidates) != 1:
                continue
            t = candidates[0]
            if (
                t.via not in ("merged", "local")
                or (available is not None and not available.get(t.via))
                or not settings["sources"].get(t.source)
                or self.pending.get(sid) != t.turn
                or t.began > self.last_request
            ):
                continue
            if t.via == "local":
                # A skip may have no persisted answer. Arm only on a visible
                # Skip + Send/Next panel for one exact outstanding local card.
                # Two normal composer observations must immediately follow
                # on the same active route. Never treat a missing window,
                # route change, unavailable source or free text as a skip.
                token = self.local_at_scan.get(sid)
                routes = sources.routes
                snapshot = routes.snapshot
                if (
                    not token
                    or t.card_count != 1
                    or token not in t.facts["cards"]
                    or windows != 1
                    or len(routes.routes) != 1
                    or not self.foreground
                    or not snapshot.get("front")
                    or snapshot.get("locked")
                    or snapshot.get("sleep")
                ):
                    continue
                win, route = next(iter(routes.routes.items()))
                if book.canonical(route) != sid:
                    continue
                identity = (sid, t.turn, token, win, routes.updated.get(win), snapshot.get("pid"))
                if sid in panels:
                    local_panels[identity] = 0
                elif signals == {"composer"} and identity in self.local_panels:
                    if self.local_panels[identity]:
                        book.handle_card(t, token, "panel-closed")
                    else:
                        local_panels[identity] = 1
                continue
            key = marker(t)
            if "card" in signals:
                if not t.card_count:
                    if t.unconfirmed_prompt:
                        book.move(t, "running", self.last_request, "prompt-card")
                    book.set_cards(t, {key: 1})
            elif "submitted" in signals:
                clear(book, t)
            elif signals == {"composer"} and key in t.facts.get("cards", {}):
                # Never clear on absent controls, another page or another
                # window. Require a positively identified regular composer
                # on this exact turn twice after the panel has been replaced.
                if self.closures.get(sid) == t.turn:
                    clear(book, t)
                else:
                    confirmed[sid] = t.turn
        self.closures = confirmed
        self.local_panels = local_panels
