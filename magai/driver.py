"""One connection for a continuous display. Pattern deadlines use monotonic time."""

import logging
import select
import sys
import threading
import time
from collections import deque
from functools import wraps

from .lamp import PING, QUERY, Guard, Pattern

LOG = logging.getLogger("magai")


def serialized(fn):
    """The service and its timing thread always use the same single writer."""

    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self.condition:
            return fn(self, *args, **kwargs)

    return wrapped


class Driver:
    def __init__(self, guard=None, clock=time.monotonic):
        self.guard = guard or Guard()
        self.pattern = Pattern()
        self.clock = clock
        self.reason = "startup"
        self.state = "idle"
        self.mode = "auto"
        self.notice = None
        self.preview = False
        self.error = None
        self.failures = 0
        self.retry = 0.0
        self.observed = None
        self.reply = None
        self.next = float("inf")
        self.dirty = False
        self.expirations = 0
        self.condition = threading.Condition()
        self.worker = None
        self.clock_qos = False
        self.precise_timer = False
        self.valid_until = 0.0
        self.deadline = float("inf")
        self.worker_fault = False
        self.fast_edges = deque(maxlen=360)

    @serialized
    def start_clock(self):
        if self.worker is None:
            self.worker = threading.Thread(target=self._pulse, name="MagSafeAI-pulse", daemon=True)
            self.worker.start()

    def stop_clock(self):
        with self.condition:
            worker = self.worker
            self.worker = None
            self.valid_until = 0.0
            self.condition.notify_all()
        if worker:
            worker.join()

    def _pulse(self):
        if sys.platform == "darwin":
            # A user-visible response, not a real-time or busy-wait policy.
            # The thread blocks whenever a fast indication is not needed.
            try:
                import ctypes

                qos = ctypes.CDLL(None).pthread_set_qos_class_self_np
                qos.argtypes = [ctypes.c_uint, ctypes.c_int]
                qos.restype = ctypes.c_int
                self.clock_qos = qos(0x19, 0) == 0  # QOS_CLASS_USER_INITIATED
            except (OSError, AttributeError):
                pass
        queue = None
        if self.clock is time.monotonic and hasattr(select, "kqueue"):
            try:
                queue = select.kqueue()
                self.precise_timer = True
            except OSError:
                pass
        try:
            self._beats(queue)
        finally:
            if queue is not None:
                queue.close()
            self.precise_timer = False

    def _beats(self, queue):
        # A finite authorization from the main loop covers short database
        # stalls. This thread never connects, selects states or renews its
        # own authorization. It cannot keep the watchdog alive indefinitely.
        with self.condition:
            while self.worker is threading.current_thread():
                now = self.clock()
                if (
                    self.valid_until <= now
                    or not self.guard.link
                    or self.error
                    or self.pattern.mode != "orange_fast_software"
                    or self.pattern.next >= self.valid_until
                ):
                    self.condition.wait()
                    continue
                if self.pattern.next > now:
                    duration = self.pattern.next - now
                    if not self.precise_timer or duration > 0.30:
                        self.condition.wait(duration)
                        continue
                    # Timed condition waits in a launch agent can be coalesced
                    # by tens of ms. Use a one-shot kqueue timer only while a
                    # fast indication is armed. Never spin or hold the lock
                    # during the wait. No write happens until all checks above
                    # have run again (stop, unplug, preview deadline, etc).
                    self.condition.release()
                    try:
                        timer = select.kevent(
                            1,
                            filter=select.KQ_FILTER_TIMER,
                            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                            fflags=0x20 | 0x04,  # NOTE_CRITICAL | NOTE_NSECONDS
                            data=max(1, round(duration * 1e9)),
                        )
                        events = queue.control([timer], 1, duration + 0.25)
                        if events and events[0].flags & select.KQ_EV_ERROR:
                            self.precise_timer = False
                    except (OSError, ValueError):
                        self.precise_timer = False
                    finally:
                        self.condition.acquire()
                    continue
                self._advance(now, False, 0, pulse=True)
                if self.error:
                    self.worker_fault = True
                # Always let a queued stop or state change win after slow I/O.
                if self.pattern.next <= self.clock():
                    self.condition.wait(0.001)

    @serialized
    def cadence(self):
        # In memory only. Elapsed monotonic times and readbacks, no task IDs.
        return list(self.fast_edges)

    @serialized
    def withdraw_stale(self):
        """Discard an old connection before sending a command to an expired lease."""
        if self.worker_fault:
            self.worker_fault = False
            return True
        if self.guard.link is None:
            return False
        now = self.clock()
        silence = now - self.guard.last_io
        if silence < 5.75:
            return False
        # Closing the socket makes the guard release even if it hasn't reached
        # its six-second deadline. Don't reconnect just to send a second reset.
        self.guard.close()
        self.pattern = Pattern()
        self.reply = self.observed = None
        self.dirty = False
        self.retry = self.next = now + 0.45
        self.expirations += 1
        LOG.warning("ACLC stale connection discarded, gap=%.3fs", silence)
        return True

    def record(self, reply):
        if reply is None:
            return
        self.observed = time.time()
        self.reply = reply
        if self.error:
            LOG.info("ACLC connected again")
        self.failures = 0
        self.retry = 0
        self.error = None
        if reply.ms > 1000:
            LOG.warning("ACLC slow response latency_ms=%.2f", reply.ms)
        if reply.wrote:
            LOG.debug("ACLC value=%02x latency_ms=%.2f", reply.value, reply.ms)

    def fault(self, exc):
        self.failures += 1
        self.error = str(exc)[:200]
        self.guard.close()
        self.pattern = Pattern()
        backoff = min(60.0, 2.0 ** min(self.failures - 1, 6))
        self.retry = self.clock() + backoff
        self.next = self.retry
        LOG.error("ACLC error=%s retry=%.1fs", self.error, backoff)

    @serialized
    def release(self, force=False):
        self.valid_until = 0
        self.condition.notify_all()
        self.pattern = Pattern()
        self.next = float("inf")
        if self.guard.link or force:
            try:
                self.record(self.guard.release(force))
                self.dirty = False
                LOG.info("ACLC released to macOS")
            except OSError as e:
                self.fault(e)

    @serialized
    def check(self):
        if self.guard.link or self.clock() < self.retry:
            return
        try:
            self.record(self.guard.request(QUERY))
        except OSError as e:
            self.fault(e)
        finally:
            self.guard.close()

    @serialized
    def apply(
        self, state, cfg, reason="active", question=False, preview=False, deadline=float("inf")
    ):
        self.valid_until = 0
        self.deadline = deadline
        mode = cfg["modes"][state] if reason == "active" else "auto"
        notice = None
        if question and state == "waiting" and reason == "active":
            notice = "question"
        if (state, mode, reason, notice, preview) != (
            self.state,
            self.mode,
            self.reason,
            self.notice,
            self.preview,
        ):
            LOG.info(
                "%sdisplay state=%s mode=%s reason=%s notice=%s",
                "preview " if preview else "",
                state,
                mode,
                reason,
                notice or "-",
            )
            self.state, self.mode, self.reason = state, mode, reason
            self.notice = notice
            self.preview = preview
        now = self.clock()
        if mode == "auto":
            if self.guard.link:
                self.release()
            elif self.dirty and now >= self.retry and reason != "manual":
                self.release(True)
            else:
                self.next = self.retry if self.dirty and now < self.retry else float("inf")
            return
        if now < self.retry:
            self.next = self.retry
            return
        changed = self.pattern.select(mode, cfg["timing"], now)
        first = self.pattern.sequence[0][0]
        # A direct switch between the two native blink codes can read back
        # correctly yet look unchanged. One explicit OFF, never a system
        # release, marks the transition. No writes for subsequent steady blinks.
        gap = cfg["timing"]["native_gap_ms"] / 1000
        separating = (
            changed
            and gap
            and self.guard.last in (6, 7)
            and first in (6, 7)
            and (first != self.guard.last or mode == "orange_burst")
        )
        if mode == "orange_fast_software":
            if changed:
                self.fast_edges.clear()
            if (
                self.worker
                and self.worker.is_alive()
                and max(d for _, d in self.pattern.sequence) < 1.2
            ):
                self.valid_until = min(now + 1.4, deadline)
                if not changed and self.guard.link and not self.error:
                    self.next = min(now + 0.45, deadline)
                    self.condition.notify_all()
                    return
        self._advance(now, separating, gap)
        if self.valid_until and not self.error:
            self.next = min(now + 0.45, deadline)
        if self.worker:
            self.condition.notify_all()

    def _advance(self, now, separating, gap, pulse=False):
        if separating:
            code = 1
            self.pattern.next = now + gap
        else:
            code = self.pattern.advance(now)
        try:
            if code is not None and self.guard.last != code:
                self.dirty = True
                self.record(self.guard.request(code))
                if self.pattern.mode == "orange_fast_software":
                    self.fast_edges.append(
                        (
                            self.guard.count,
                            self.reply.value,
                            round(now, 6),
                            round(self.guard.last_io, 6),
                            self.reply.ms,
                        )
                    )
                if separating:
                    # Keep a visible separator if a slow I/O call used most of
                    # the initial interval. Ordinary pulses keep their cadence.
                    self.pattern.next = max(self.pattern.next, self.guard.last_io + gap / 2)
            elif now - self.guard.last_io >= 1.9:
                self.record(self.guard.request(PING))
            if not pulse:
                self.next = min(self.pattern.next, self.guard.last_io + 1.9, self.deadline)
        except OSError as e:
            self.fault(e)

    @serialized
    def status(self):
        last = self.reply
        return dict(
            logical=self.state,
            clock_qos=self.clock_qos,
            precise_timer=self.precise_timer,
            notice=self.notice,
            mode=self.mode,
            reason=self.reason,
            connected=self.guard.link is not None,
            pending=(self.mode != "auto" and self.guard.link is None)
            or (self.mode == "auto" and self.dirty),
            error=self.error,
            stale_connections=self.expirations,
            write_count=self.guard.count,
            aclc=f"{last.value:02x}" if last else None,
            sample_at=self.observed,
            latency_ms=last.ms if last else None,
            retry_seconds=round(max(0, self.retry - self.clock()), 2),
        )
