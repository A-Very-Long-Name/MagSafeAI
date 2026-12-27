"""Pattern clock and four-field ACLC protocol. No privileged code here."""

import dataclasses
import socket
import struct
import time

from .privileged import SOCK

QUERY = 254
PING = 255
CODES = {0, 1, 3, 4, 6, 7}
ERRORS = (
    "ok",
    "wrong-user",
    "bad-op",
    "IOKit",
    "readback",
    "no-MagSafe",
    "another-owner",
    "rate",
    "lease",
)
MODES = {
    "auto",
    "off",
    "green",
    "orange",
    "orange_slow",
    "orange_fast",
    "green_slow",
    "green_breathe",
    "double",
    "orange_burst",
    "orange_slow_software",
    "orange_fast_software",
}
STATES = ("waiting", "failed", "running", "completed")


@dataclasses.dataclass(frozen=True)
class Reply:
    value: int
    cable: int
    wrote: bool
    ms: float


class HardwareError(OSError):
    pass


class Guard:
    def __init__(self, path=SOCK):
        self.path = str(path)
        self.link = None
        self.last = None
        self.count = 0
        self.last_io = 0.0
        self.reply = None

    def _connect(self):
        if self.link is None:
            self.link = socket.socket(socket.AF_UNIX)
            self.link.settimeout(1.6)
            self.link.connect(self.path)

    def request(self, op):
        if op not in CODES | {PING, QUERY}:
            raise ValueError("invalid ACLC code")
        try:
            started = time.monotonic()
            self._connect()
            # A slow write or heartbeat need not end the lease and expose
            # macOS's green LED. Let the guard's 3 s I/O watchdog act first.
            self.link.settimeout(1.6 if op == QUERY else 3.25)
            for _ in range(2):
                self.link.sendall(bytes([op]))
                data = b""
                while len(data) < 8:
                    block = self.link.recv(8 - len(data))
                    if not block:
                        raise HardwareError("ACLC connection closed")
                    data += block
                rc, actual, cable, changed, code = struct.unpack("!BBBBI", data)
                if rc != 7:
                    break
                time.sleep(0.08)
            if rc:
                detail = ERRORS[rc] if rc < len(ERRORS) else "protocol"
                raise HardwareError(f"ACLC {detail} op={op:02x} actual={actual:02x} io={code:08x}")
            if op in CODES:
                if op and actual != op:
                    raise HardwareError("ACLC unexpected readback")
                self.last = op
            self.last_io = time.monotonic()
            self.count += int(bool(changed))
            self.reply = Reply(
                actual,
                cable if cable < 2 else -1,
                bool(changed),
                round((self.last_io - started) * 1000, 2),
            )
            return self.reply
        except (OSError, ValueError):
            self.close()
            raise

    def close(self):
        if self.link:
            self.link.close()
        self.link = None
        self.last = None

    def release(self, force=False):
        try:
            if force or self.link and self.last not in (0, None):
                return self.request(0)
        finally:
            self.close()


def steps(mode, timing):
    """Sequence of (ACLC code, seconds). Duration 0 = hardware latched mode."""
    fixed = {"auto": 0, "off": 1, "green": 3, "orange": 4, "orange_slow": 6, "orange_fast": 7}
    if mode in fixed:
        return ((fixed[mode], 0),)
    if mode == "green_breathe":
        # The connector fades on 03 <-> 01. Minimise time at the bottom
        # of the dip without high-frequency writes or new firmware commands.
        return ((3, timing["green_on_ms"] / 1000), (1, timing["green_off_ms"] / 1000))
    if mode == "orange_burst":
        # Group the connector's own fast pulses. Only the group envelope
        # and pause are scheduled here, never the individual orange edges.
        return ((7, timing["failure_burst_ms"] / 1000), (1, timing["failure_pause_ms"] / 1000))
    if mode == "double":
        n = timing["failure_count"]
        return tuple(
            pair
            for i in range(n)
            for pair in (
                (4, timing["failure_on_ms"] / 1000),
                (1, timing["failure_pause_ms" if i == n - 1 else "failure_gap_ms"] / 1000),
            )
        )
    if mode not in MODES:
        raise ValueError("unknown LED mode")
    speed = "fast" if "fast" in mode else "slow"
    return (
        (3 if mode == "green_slow" else 4, timing[speed + "_on_ms"] / 1000),
        (1, timing[speed + "_off_ms"] / 1000),
    )


class Pattern:
    def __init__(self):
        self.sequence = ()
        self.index = 0
        self.next = float("inf")
        self.mode = None

    def select(self, mode, timing, now):
        sequence = steps(mode, timing)
        if (mode, sequence) == (self.mode, self.sequence):
            return False
        self.mode = mode
        self.sequence = sequence
        self.index = 0
        self.next = now
        return True

    def advance(self, now):
        if now < self.next:
            return None
        value, delay = self.sequence[self.index]
        self.index = (self.index + 1) % len(self.sequence)
        # Carry small wake-up errors into the next fast edge, including the
        # off -> on boundary. A stall starts a new beat, never a catch-up loop.
        origin = now
        if self.mode == "orange_fast_software" and now - self.next <= min(delay / 10, 0.015):
            origin = self.next
        self.next = origin + delay if delay else float("inf")
        return value
