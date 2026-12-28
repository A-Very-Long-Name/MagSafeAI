"""Login agent. Event ingestion, state and output have independent health."""

import fcntl
import json
import logging
import os
import selectors
import signal
import socket
import stat
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler

from . import config as cfg
from .cards import CardReader
from .driver import Driver
from .events import Changes
from .exercise import AlertDemo
from .model import LIVE, Ledger, tag
from .privileged import SOCK
from .sources import Sources

LOG = logging.getLogger("magai")


def load_state():
    if not cfg.STATE.exists():
        return {}
    try:
        if cfg.STATE.is_symlink():
            raise ValueError("state symlink")
        data = json.loads(cfg.STATE.read_bytes())
        if data.get("schema") != 2:
            raise ValueError("schema")
        book = Ledger(data["book"])
        sources = Sources(cfg.CODEX, cfg.LOGS, book, data["sources"])
        for name, (ino, offset) in sources.tail.offsets.items():
            if (
                not isinstance(name, str)
                or not isinstance(ino, int)
                or not isinstance(offset, int)
                or offset < 0
            ):
                raise ValueError("cursor")
        if sources.hist.head is not None and not isinstance(sources.hist.head, int):
            raise ValueError("cursor")
        for sid, (prompt, trace) in (sources.merged.anchors or {}).items():
            if not all(isinstance(x, str) and len(x) == 36 for x in (sid, prompt, trace)):
                raise ValueError("turn anchor")
        for meta in sources.merged.catalog.values():
            if not isinstance(meta, dict) or not isinstance(
                meta.get("revision") or 0, (float, int)
            ):
                raise ValueError("catalog")
        if not all(isinstance(v, int) for v in sources.merged.sizes.values()):
            raise ValueError("mapping size")
        return data
    except (ValueError, TypeError, KeyError, IndexError, OSError, AttributeError) as err:
        LOG.error("state could not be read (%s), preserving copy", type(err).__name__)
        cfg.STATE.rename(cfg.DATA / ("state-invalid-" + str(int(time.time())) + ".json"))
        return {}


class Agent:
    demo = None
    preview = None

    def __init__(self):
        try:
            self.cfg = cfg.read()
        except (ValueError, OSError, TypeError):
            # Stay reachable even if settings are damaged during a reboot.
            self.cfg = dict(cfg.DEFAULT, enabled=False)
        self.handler = RotatingFileHandler(
            cfg.LOGFILE,
            maxBytes=self.cfg["log_bytes"],
            backupCount=self.cfg["log_files"],
            encoding="utf8",
        )
        self.handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(self.handler)
        LOG.setLevel(self.cfg["log_level"])
        state = load_state()
        self.book = Ledger(state.get("book"))
        self.sources = Sources(cfg.CODEX, cfg.LOGS, self.book, state.get("sources"))
        self.begin = time.time()
        self.driver = Driver()
        self.bus = selectors.DefaultSelector()
        self.notices = Changes(self.bus)
        self.cards = CardReader(self.bus)
        self.debounce = 0.0
        self.observer = None
        self.observer_try = 0.0
        self.observer_delay = 1.0
        self.observer_sent = 0.0
        self.buffer = b""
        self.running = True
        self.server = None
        self.dirty = {"all"}
        self.changed_at = 0.0
        self.next_scan = 0.0
        self.next_sample = 0.0
        self.next_save = 0.0
        self.last_saved = (-1, -1)
        self.manual_until = 0.0
        self.settings_error = None
        self.filetime = None
        self.last_health = {}
        self.last_focus_request = 0.0
        self.detail_queued = False
        self.next_state_retry = 0.0
        self.n_samples = 0
        self.n_sync = 0
        self.delays = 0
        self.invalidate()
        self.config_reload()

    def config_reload(self):
        try:
            st = cfg.CONFIG.stat()
            key = (st.st_ino, st.st_mtime_ns, st.st_size)
            if key == self.filetime:
                return
            new = cfg.read()
            auto_changed = (
                new["autostart"] != self.cfg["autostart"] or new["autostart"] != cfg.PLIST.exists()
            )
            if auto_changed:
                from .install import write_agent_manifest

                write_agent_manifest(new["autostart"])
            self.cfg = new
            self.sources.configure(new)
            self.filetime = key
            self.handler.maxBytes = new["log_bytes"]
            self.handler.backupCount = new["log_files"]
            LOG.setLevel(new["log_level"])
            LOG.info(
                "settings enabled=%s hardware=%s sources=%s priority=%s merged=%s",
                new["enabled"],
                new["hardware"],
                new["sources"],
                new["priority"],
                new["merged_result"],
            )
            self.settings_error = None
            self.next_scan = 0.0
        except (OSError, ValueError, TypeError, RuntimeError) as e:
            error = type(e).__name__
            if error != self.settings_error:
                LOG.error("keeping last good config (%s)", error)
            self.settings_error = error
            self.filetime = None

    def persist(self, now, force=False):
        rev = (self.book.revision, self.sources.changes)
        if self.last_saved == rev and not force:
            return
        if not force and now < self.next_state_retry:
            return
        if not force and now < self.next_save and self.last_saved[0] == rev[0]:
            return
        try:
            cfg.atomic(
                cfg.STATE, {"schema": 2, "book": self.book.dump(), "sources": self.sources.dump()}
            )
            self.last_saved = rev
            self.next_save = now + 10
        except OSError as e:
            LOG.error("state persistence errno=%s", e.errno)
            self.next_state_retry = now + 5

    def invalidate(self):
        # Retain route history for the same app process, but make its old
        # window, cable and power sample ineligible until a new reconciliation.
        self.observer_ready = False
        self.sample_received = False
        self.require_after = time.time()
        self.next_sample = 0.0
        self.detail_queued = False
        self.sources.routes.focused = None

    def check_gap(self):
        if self.driver.withdraw_stale():
            self.invalidate()

    def observe(self):
        self.invalidate()
        try:
            self.observer = subprocess.Popen(
                [str(cfg.ROOT / "bin/events"), str(cfg.CODEX), str(cfg.CONFIG)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                start_new_session=False,
                close_fds=True,
            )
            self.bus.register(self.observer.stdout, selectors.EVENT_READ, "events")
            os.set_blocking(self.observer.stdin.fileno(), False)
            self.buffer = b""
            self.observer_sent = time.monotonic()
            self.next_sample = self.observer_sent + 2.0
            LOG.info("observer launched pid=%s", self.observer.pid)
        except OSError as e:
            LOG.error("observer launch error=%s", e.errno)
            self.disconnect()

    def disconnect(self):
        self.invalidate()
        self.driver.release()
        if self.observer:
            try:
                self.bus.unregister(self.observer.stdout)
            except (KeyError, ValueError):
                pass
            self.observer.stdin.close()
            self.observer.stdout.close()
            try:
                self.observer.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                self.observer.terminate()
                try:
                    self.observer.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    self.observer.kill()
                    self.observer.wait(timeout=1)
        self.observer = None
        self.observer_try = time.monotonic() + self.observer_delay
        self.observer_delay = min(60.0, self.observer_delay * 2)
        if self.running:
            LOG.warning("observer disconnected, LED released")

    def need_focus(self):
        return self.cfg["view_policy"] != "manual" and any(
            t.unread and self.cfg["sources"].get(t.source) for t in self.book.tasks.values()
        )

    def request_sample(self, detail):
        if not self.observer:
            return
        if self.observer_sent:
            if detail:
                self.detail_queued = True
            return
        try:
            if not self.observer.stdin.write(b"S" if detail else b"P"):
                raise BlockingIOError("observer busy")
            self.observer_sent = time.monotonic()
        except OSError:
            self.disconnect()

    def enqueue(self, sources):
        if not self.dirty:
            self.changed_at = max(time.monotonic() + 0.06, self.debounce)
        self.dirty.update(sources)

    def incoming(self):
        data = os.read(self.observer.stdout.fileno(), 65536)
        if not data:
            self.disconnect()
            return
        self.buffer += data
        if len(self.buffer) > 262144:
            self.disconnect()
            return
        while b"\n" in self.buffer:
            raw, self.buffer = self.buffer.split(b"\n", 1)
            obj = json.loads(raw)
            if obj["type"] == "change":
                self.enqueue(obj["from"])
                continue
            if obj["type"] != "sample":
                continue
            self.n_samples += 1
            self.observer_delay = 1.0
            if obj["reason"] in ("poll", "start"):
                self.observer_sent = 0.0
            if not self.accept_sample(obj):
                continue
            if self.detail_queued and not self.observer_sent:
                self.detail_queued = False
                if not obj.get("detailed"):
                    self.request_sample(True)
            old = self.sources.routes.snapshot
            self.sources.sample(obj)
            if obj["reason"] not in ("poll", "power", "blur", "focus", "space") or any(
                obj.get(k) != old.get(k) for k in ("pid", "sleep", "cable", "locked", "watch")
            ):
                LOG.info(
                    "OS %s pid=%s connected=%s sleep=%s watch=%s",
                    obj["reason"],
                    obj["pid"],
                    obj["cable"],
                    obj["sleep"],
                    obj["watch"],
                )
            elif obj["reason"] in ("focus", "blur"):
                LOG.debug("front=%s windows=%s", obj["front"], obj["visible"])
            if not obj["pid"] or obj["sleep"] or obj["cable"] != 1:
                self.driver.release()
            if obj["reason"] != "poll" or old.get("pid") != obj["pid"]:
                self.enqueue({"all"})
                self.changed_at = 0.0
            elif obj.get("detailed") and self.need_focus():
                self.enqueue({"focus"})
                self.changed_at = 0.0

    def accept_sample(self, obj):
        # Buffered events may predate a sleep, stalled controller or restart.
        # Only an observer start or a response to our poll can reopen the gate.
        current = time.time()
        stamp = obj["time"]
        if current - stamp > 5 or stamp - current > 1:
            self.next_sample = 0.0
            return False
        if not self.sample_received:
            if obj["reason"] not in ("start", "poll") or (stamp < self.require_after <= current):
                self.next_sample = 0.0
                return False
            self.sample_received = True
            self.next_scan = 0.0
        return True

    def scan_time(self, now):
        due = min(self.next_scan, self.changed_at if self.dirty else float("inf"))
        # A normal database sweep can cost an entire edge under load. The
        # observer still handles detach, sleep, exit and controls immediately.
        # Bound deferral even when every write is slow or data keeps arriving.
        edge = self.driver.next
        if (
            self.driver.mode == "orange_fast_software"
            and self.driver.reason == "active"
            and "config" not in self.dirty
            and 0 < edge - now <= 0.030
            and 0 < edge - due <= 0.030
        ):
            return edge
        return due

    def sync(self, now):
        if now >= self.next_scan:
            self.dirty.add("all")
        changes = self.dirty
        self.dirty = set()
        if "config" in changes or "all" in changes:
            self.config_reload()
        if "all" in changes:
            self.next_scan = now + self.cfg["poll_seconds"]
        if not self.sample_received:
            return
        previous = self.book.revision
        routes = self.sources.routes
        last_route = (routes.updated.copy(), routes.focused)
        self.notices.update(cfg.CONFIG, self.sources)
        self.sources.sync(changes)
        self.debounce = now + 0.2
        if "all" in changes or "log" in changes:
            self.notices.update(cfg.CONFIG, self.sources)
        self.n_sync += 1
        health = self.sources.health
        if self.last_health != health:
            LOG.info("source health %s", health)
            self.last_health = health.copy()
        if self.sources.routes.snapshot.get("front") and self.need_focus():
            # The application snapshot must attest to focus *after* a route
            # change. A fresh sample also handles a task ending in foreground.
            if (
                previous != self.book.revision
                or last_route != (routes.updated, routes.focused)
                or ("all" in changes and not self.sources.routes.snapshot.get("detailed"))
            ) and now - self.last_focus_request > 0.18:
                self.request_sample(True)
                self.last_focus_request = now
        self.sources.acknowledge(time.time())
        if not self.observer_ready:
            self.observer_ready = True
            LOG.info("observer ready after fresh sample and source check")

    def available(self, when):
        if not self.observer or not self.observer_ready:
            return dict(local=False, merged=False, request=False)
        return self.sources.available(when)

    def update(self, now):
        self.check_gap()
        now_wall = time.time()
        info = self.sources.routes.snapshot
        states = self.available(now_wall)
        logical = self.book.choose(self.cfg, states)
        reason = "active"
        if now < self.manual_until:
            reason = "manual"
        elif not self.cfg["enabled"]:
            reason = "paused"
        elif not self.cfg["hardware"]:
            reason = "observe-only"
        elif (
            not self.observer
            or not self.observer_ready
            or not info
            or now_wall - info.get("time", 0) > 15
        ):
            reason = "observer-down"
        elif info.get("sleep"):
            reason = "sleep"
        elif info.get("cable") != 1:
            reason = "detached"
        elif not any(states.values()):
            reason = "no-source"
        if (
            reason == "active"
            and states.get("merged")
            and logical == "idle"
            and self.driver.state == "running"
            and self.driver.reason == "active"
        ):
            remaining = self.sources.merged.coalescing(now_wall)
            if remaining:
                self.next_scan = min(self.next_scan, now + remaining)
                logical = "running"
        if reason == "active" and logical in ("completed", "failed"):
            delay = self.sources.pending_view(logical, now_wall)
            if delay > 0:
                # Avoid a single green/orange flash when the just-finished turn
                # is already on screen. Only the actual focus event can mark it seen.
                self.next_scan = min(self.next_scan, now + delay)
                logical = self.driver.state if self.driver.reason == "active" else "idle"
        failures = self.driver.failures
        question = logical == "waiting" and self.book.card_count(self.cfg, states) > 0
        # Use the existing lease for previews. Never return the connector
        # to the system green between active orange phases.
        self.preview = None
        if self.demo:
            phase = self.demo.current(now)
            if not phase or reason != "active" or question or logical not in ("idle", "running"):
                self.demo = None
                LOG.info("alert preview ended")
            else:
                logical, deadline, label = phase
                self.preview = dict(id=self.demo.id, label=label)

        self.driver.apply(
            logical,
            self.cfg,
            reason,
            question=question,
            preview=bool(self.preview),
            deadline=deadline if self.preview else float("inf"),
        )

        if self.driver.failures > failures and reason == "active":
            self.invalidate()

    def status(self):
        when = time.time()
        info = self.sources.routes.snapshot if self.observer_ready else {}
        current = self.sources.routes.active(when, self.cfg["view_policy"]) if info else None
        ordered = sorted(
            (t for t in self.book.tasks.values() if self.cfg["sources"].get(t.source)),
            key=lambda t: t.changed,
            reverse=True,
        )
        visible = [t for t in ordered if t.unread or t.state in LIVE or t.state == "unknown"]
        return dict(
            build=cfg.BUILD,
            agent="running",
            pid=os.getpid(),
            started=self.begin,
            enabled=self.cfg["enabled"],
            hardware=self.cfg["hardware"],
            autostart=self.cfg["autostart"],
            settings_error=self.settings_error,
            sources=self.cfg["sources"],
            merged_result=self.cfg["merged_result"],
            prompt_only_seconds=self.cfg["prompt_only_seconds"],
            priority=self.cfg["priority"],
            view_policy=self.cfg["view_policy"],
            observer_pid=self.observer.pid if self.observer else None,
            observer_ready=self.observer_ready,
            slow_stages=self.delays,
            desktop_pid=info.get("pid"),
            files=self.sources.health,
            source_errors=self.sources.failures,
            available=self.available(when),
            fsevents=info.get("watch"),
            monitor_sample_at=info.get("time"),
            front=bool(info.get("front")),
            windows=info.get("windows") if info.get("detailed") else None,
            focus=tag(self.book.canonical(current)) if current else None,
            ax=bool(info.get("ax")),
            card_reader=self.cards.status(),
            asleep=info.get("sleep"),
            magsafe=info.get("cable"),
            helper_socket=SOCK.is_socket(),
            lamp=self.driver.status(),
            demo=self.preview,
            pending_cards=self.book.card_count(self.cfg, self.available(when)),
            counts={
                "running": sum(t.state in ("running", "starting", "finishing") for t in ordered),
                "waiting": sum(t.state == "waiting" for t in ordered),
                "unread": sum(t.unread for t in ordered),
                "unknown": sum(t.state == "unknown" for t in ordered),
            },
            tasks=[t.public() for t in visible],
            recent=[t.public() for t in ordered[:10]],
            scans=self.n_sync,
            samples=self.n_samples,
            file_events=self.notices.events,
            watched_files=len(self.notices.by_fd),
        )

    def command(self, request):
        action = request.get("action")
        now = time.monotonic()
        if action == "cadence":
            return {"edges": self.driver.cadence()}
        if action == "refresh-cards":
            self.cards.refresh()
            return {"ok": True}
        if action == "status":
            return self.status()
        if action in ("demo-alerts", "demo-state"):
            if self.demo or now < self.manual_until:
                return {"ok": False, "error": "另一个灯效测试正在进行"}
            state = seconds = None
            if action == "demo-state":
                state, seconds = request.get("state"), request.get("seconds")
                if (
                    state not in ("running", "waiting", "failed", "completed")
                    or type(seconds) not in (int, float)
                    or not 1 <= seconds <= 120
                ):
                    return {"ok": False, "error": "无效的测试状态或时长"}
            self.demo = AlertDemo(self.cfg, now, state, seconds)
            self.update(now)
            if not self.demo:
                return {"ok": False, "error": "需要已连接的自动控制，且当前没有待处理的提示"}
            LOG.info("alert preview started")
            return {"ok": True, "id": self.demo.id}
        if action == "end-demo":
            if self.demo and self.demo.id == request.get("id"):
                self.demo = None
                self.update(now)
            return {"ok": True}
        if action == "reload":
            self.config_reload()
            self.update(now)
            return {"ok": self.settings_error is None, "error": self.settings_error}
        if action == "acquire-test":
            if self.manual_until > now or self.demo:
                return {"ok": False, "error": "test already active"}
            self.manual_until = now + min(180, max(10, float(request.get("seconds", 50))))
            self.driver.release()
            self.update(now)
            LOG.info("manual test entered")
        elif action == "release-test":
            self.manual_until = 0
            self.driver.retry = 0
            self.request_sample(True)
            self.enqueue({"all"})
            LOG.info("manual test ended")
        elif action == "ack-card":
            token = request.get("id")
            matches = [
                t
                for t in self.book.tasks.values()
                if t.via == "local"
                and t.card_count
                and isinstance(token, str)
                and token in t.facts["cards"]
            ]
            if len(matches) != 1 or not self.book.handle_card(matches[0], token, "manual"):
                return {"ok": False, "error": "请使用 status 中一张尚未处理的本地提问卡编号"}
            self.update(now)
            self.persist(time.monotonic(), True)
        elif action == "seen":
            token = request.get("id")
            matches = [t for t in self.book.tasks.values() if t.unread and tag(t.turn) == token]
            if len(matches) != 1:
                return {"ok": False, "error": "choose one unread turn from status"}
            t = matches[0]
            self.book.seen(t.session, evidence="manual", turn=t.turn)
            self.update(now)
        elif action == "reset":
            self.config_reload()
            if self.cfg["enabled"] or self.manual_until > now:
                return {"ok": False, "error": "pause first or finish test"}
            self.driver.release(True)
            self.update(now)
            return {"ok": not self.driver.error, "error": self.driver.error}
        elif action == "probe":
            if self.cfg["hardware"] and self.manual_until <= now:
                self.driver.check()
            return self.driver.status()
        else:
            return {"ok": False, "error": "unknown action"}
        return {"ok": True}

    def serve_one(self):
        try:
            conn, _ = self.server.accept()
            with conn:
                conn.settimeout(0.3)
                raw = b""
                while len(raw) < 1024 and b"\n" not in raw:
                    part = conn.recv(1024)
                    if not part:
                        break
                    raw += part
                q = json.loads(raw)
                if not isinstance(q, dict):
                    return
                v = self.command(q)
                conn.sendall(json.dumps(v, ensure_ascii=False, allow_nan=False).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            LOG.debug("control client disconnected")
        except (ValueError, TypeError, TimeoutError, OSError, OverflowError) as e:
            LOG.warning("control request rejected: %s", type(e).__name__)

    def quit(self, *_):
        self.running = False

    def timing(self, stage, start, allowance=0.0):
        delay = time.monotonic() - start - allowance
        if delay >= 0.5:
            self.delays += 1
            LOG.warning("event loop late stage=%s extra=%.3fs", stage, delay)

    def run(self):
        LOG.info("MagSafeAI %s start pid=%d", cfg.BUILD, os.getpid())
        self.server = socket.socket(socket.AF_UNIX)
        if os.path.lexists(cfg.CONTROL):
            st = cfg.CONTROL.lstat()
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
                raise RuntimeError("bad control path")
            cfg.CONTROL.unlink()
        self.server.bind(str(cfg.CONTROL))
        os.chmod(cfg.CONTROL, 0o600)
        self.server.listen(5)
        self.server.setblocking(False)
        self.bus.register(self.server, selectors.EVENT_READ, "control")
        signal.signal(signal.SIGTERM, self.quit)
        signal.signal(signal.SIGINT, self.quit)
        signal.signal(signal.SIGHUP, lambda *_: self.enqueue({"all"}))
        self.driver.start_clock()
        try:
            while self.running:
                self.check_gap()
                now = time.monotonic()
                if not self.observer and now >= self.observer_try:
                    self.observe()
                if self.observer and self.observer_sent and now - self.observer_sent > 5:
                    self.disconnect()
                if self.observer and now >= self.next_sample:
                    need = self.need_focus()
                    self.request_sample(need)
                    self.next_sample = now + min(6.0, self.cfg["poll_seconds"])
                if now >= self.scan_time(now):
                    # Service a due pulse before *one* sweep. Always sweep,
                    # even after a slow acknowledgement, to see real replies.
                    if (
                        self.driver.mode == "orange_fast_software"
                        and self.driver.reason == "active"
                        and now >= self.driver.next
                        and "config" not in self.dirty
                    ):
                        self.update(now)
                    started = time.monotonic()
                    self.sync(started)
                    self.timing("reconcile", started)
                self.cards.tick(time.monotonic(), self.cfg, self.sources, self.observer_ready)
                self.update(time.monotonic())
                started = time.monotonic()
                self.persist(started)
                self.timing("save", started)
                wake = min(
                    self.scan_time(started),
                    self.cards.next,
                    self.next_sample if self.observer else self.observer_try,
                    self.driver.next,
                    self.manual_until if self.manual_until > now else float("inf"),
                )
                started = time.monotonic()
                wait = max(0.0, min(1.8, wake - started))
                ready = self.bus.select(wait)
                self.timing("select", started, wait)
                self.check_gap()
                for key, _ in ready:
                    started = time.monotonic()
                    if key.data == "events":
                        self.incoming()
                    elif key.data == "cards":
                        self.cards.incoming(self.cfg, self.sources, self.observer_ready)
                    elif key.data == "vnode":
                        self.enqueue(self.notices.received())
                    else:
                        self.serve_one()
                    self.timing(key.data, started)
        finally:
            self.driver.stop_clock()
            self.driver.release()
            self.cards.close()
            self.persist(time.monotonic(), True)
            self.disconnect()
            self.sources.close()
            self.notices.close()
            self.bus.close()
            self.server.close()
            cfg.CONTROL.unlink(missing_ok=True)
            LOG.info("agent stopped")


def main():
    os.umask(0o077)
    if os.getuid() < 500:
        raise SystemExit("login user required")
    with cfg.RUNLOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        try:
            Agent().run()
        except Exception:
            # Traceback module names and locations are safe. SQL/user values
            # are deliberately excluded from the rotating diagnostics.
            import traceback

            cause = sys.exc_info()
            where = traceback.extract_tb(cause[2])[-1]
            LOG.error(
                "agent exception %s in %s line=%d", cause[0].__name__, where.name, where.lineno
            )
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
