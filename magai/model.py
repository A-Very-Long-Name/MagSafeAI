"""Pure, per-turn state machine. Only an explicit event can finish a task."""

import hashlib
import logging
import re
import time
from dataclasses import asdict, dataclass, field

LOG = logging.getLogger("magai")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
TERMINAL = frozenset(
    ("completed", "failed", "result", "cancelled", "interrupted", "ended", "superseded")
)
UNREAD = frozenset(("completed", "failed", "result"))
LIVE = frozenset(("starting", "running", "finishing", "waiting"))


def uid(v):
    if not isinstance(v, str):
        return None
    if v.startswith("local-chatgpt:"):
        v = v[14:]
    return v.lower() if UUID.fullmatch(v) else None


def tag(value):
    return hashlib.blake2s(str(value).encode(), digest_size=6).hexdigest()


@dataclass
class Task:
    source: str
    session: str
    turn: str
    via: str
    state: str
    began: float
    changed: float
    evidence: str
    seen: bool = False
    viewed: float | None = None
    trace: str | None = None
    phase: str = ""
    requests: list = field(default_factory=list)
    facts: dict = field(default_factory=dict)

    @property
    def card_count(self):
        return len(self.facts.get("cards", {})) if self.state in LIVE else 0

    @property
    def unread(self):
        return self.state in UNREAD and not self.seen

    @property
    def unconfirmed_prompt(self):
        """A submission with no execution proof is still eligible for later events."""
        return (
            self.via == "merged"
            and self.state == "unknown"
            and self.evidence in ("prompt-only", "prompt-catalog-only")
            and bool(self.facts.get("anchored"))
        )

    @property
    def key(self):
        return self.via + ":" + self.session + ":" + self.turn

    def public(self):
        return dict(
            source=self.source,
            via=self.via,
            session=tag(self.session),
            turn=tag(self.turn),
            status=self.state,
            unread=self.unread,
            seen=self.seen,
            changed=self.changed,
            began=self.began,
            evidence=self.evidence,
            phase=self.phase,
            viewed=self.viewed,
            requests=len(self.requests),
            pending_cards=self.card_count,
            local_cards=[
                {"id": token, "created": ts / 1000}
                for token, ts in self.facts.get("card_times", {}).items()
                if self.card_count and token in self.facts["cards"] and self.via == "local"
            ],
        )


class Ledger:
    def __init__(self, saved=None, *, logger=LOG):
        self.logger = logger
        saved = saved or {}
        self.tasks = {}
        for item in saved.get("tasks", []):
            t = Task(**item)
            if (
                t.source not in ("codex", "work", "chatgpt")
                or t.via not in ("local", "merged", "request")
                or t.state not in LIVE | TERMINAL | {"unknown"}
                or not uid(t.session)
                or not (uid(t.turn) or re.fullmatch("event-[0-9a-f]{12}", t.turn))
                or not isinstance(t.requests, list)
                or not isinstance(t.facts, dict)
                or not isinstance(t.facts.get("cards", {}), dict)
                or not all(
                    isinstance(k, str)
                    and re.fullmatch("[0-9a-f]{12}", k)
                    and type(v) is int
                    and v > 0
                    for k, v in t.facts.get("cards", {}).items()
                )
                or not isinstance(t.facts.get("card_times", {}), dict)
                or not all(
                    t.via == "local"
                    and isinstance(k, str)
                    and re.fullmatch("[0-9a-f]{12}", k)
                    and type(stamp) is int
                    and 0 <= stamp < 10**15
                    for k, stamp in t.facts.get("card_times", {}).items()
                )
                or not isinstance(t.facts.get("handled_cards", {}), dict)
                or not all(
                    t.via == "local"
                    and isinstance(k, str)
                    and re.fullmatch("[0-9a-f]{12}", k)
                    and source in ("manual", "panel-closed")
                    for k, source in t.facts.get("handled_cards", {}).items()
                )
                or not isinstance(t.facts.get("card_refs", {}), dict)
                or not all(
                    k in t.facts.get("cards", {})
                    and isinstance(ref, list)
                    and len(ref) == 4
                    and uid(ref[0])
                    and uid(ref[1])
                    and type(ref[2]) is int
                    and 0 <= ref[2] < 10**15
                    and type(ref[3]) is int
                    and 0 < ref[3] <= 10000
                    for k, ref in t.facts.get("card_refs", {}).items()
                )
                or not isinstance(t.evidence, str)
                or not isinstance(t.phase, str)
                or not 0 <= t.began <= t.changed < 1e12
            ):
                raise ValueError("invalid task cache")
            self.tasks[t.key] = t
        self.aliases = saved.get("aliases", {})
        if not all(uid(k) and uid(v) for k, v in self.aliases.items()):
            raise ValueError("aliases")
        self.revision = 0
        self.opened = time.time()

    def canonical(self, sid):
        visited = set()
        while sid in self.aliases and sid not in visited:
            visited.add(sid)
            sid = self.aliases[sid]
        return sid

    def link(self, source, target):
        source, target = uid(source), uid(target)
        if not source or not target:
            return
        target = self.canonical(target)
        if source == target or self.canonical(source) == target:
            return
        if source in self.aliases and self.canonical(source) != target:
            self.logger.warning("conflicting session mapping session=%s", tag(source))
            return
        self.aliases[source] = target
        self.revision += 1
        for t in list(self.tasks.values()):
            if t.session == source:
                old = t.key
                t.session = target
                self.tasks.pop(old, None)
                if t.key not in self.tasks:
                    self.tasks[t.key] = t
                else:
                    prior = self.tasks[t.key]
                    if prior.state not in TERMINAL and t.state in TERMINAL:
                        self.tasks[t.key] = t
                self.logger.info("mapped session=%s to=%s", tag(source), tag(target))

    def find(self, sid, turn, via):
        return self.tasks.get(via + ":" + self.canonical(sid) + ":" + turn)

    def current(self, sid, via=None):
        sid = self.canonical(sid)
        return [
            t
            for t in self.tasks.values()
            if t.session == sid and (via is None or via == t.via) and t.state not in TERMINAL
        ]

    def note(self, t):
        self.revision += 1
        self.logger.info(
            "task %s/%s session=%s turn=%s state=%s unread=%s evidence=%s",
            t.source,
            t.via,
            tag(t.session),
            tag(t.turn),
            t.state,
            int(t.unread),
            t.evidence,
        )

    def begin(self, source, sid, turn, via, stamp, evidence, state="running", **extras):
        if not uid(sid) or not (uid(turn) or re.fullmatch("event-[0-9a-f]{12}", turn)):
            raise ValueError("bad task identifier")
        sid = self.canonical(sid)
        t = self.find(sid, turn, via)
        if t:
            if t.state == "unknown" and stamp >= t.changed:
                self.move(t, state, stamp, evidence)
            return t
        t = Task(source, sid, turn, via, state, stamp, stamp, evidence, **extras)
        self.tasks[t.key] = t
        self.note(t)
        return t

    def assign_turn(self, t, turn, trace=None):
        if not uid(turn) or t.state in TERMINAL:
            return t
        if t.turn != turn:
            if not t.turn.startswith("event-"):
                raise ValueError("cannot reuse a confirmed turn")
            self.tasks.pop(t.key, None)
            self.logger.info(
                "turn linked session=%s provisional=%s turn=%s",
                tag(t.session),
                tag(t.turn),
                tag(turn),
            )
            t.turn = turn
            if t.key in self.tasks:
                return self.tasks[t.key]
            self.tasks[t.key] = t
        t.trace = trace
        self.revision += 1
        return t

    def move(self, t, state, stamp, evidence):
        if t.state in TERMINAL or state == t.state:
            return False
        if state not in LIVE | TERMINAL | {"unknown"}:
            raise ValueError(state)
        if state in TERMINAL:
            t.requests.clear()
            t.facts.pop("cards", None)
            t.facts.pop("card_refs", None)
            t.facts.pop("card_times", None)
            t.facts.pop("handled_cards", None)
        if t.requests and state == "running":
            state = "waiting"
        if state == t.state:
            return False
        t.state = state
        t.changed = max(t.changed, t.began, stamp)
        t.evidence = evidence
        if state not in LIVE:
            t.phase = ""
        self.note(t)
        return True

    def block(self, t, req, stamp, evidence):
        if t.state in TERMINAL or req in t.requests:
            return
        t.requests.append(req)
        self.revision += 1
        self.move(t, "waiting", stamp, evidence)

    def set_cards(self, t, pending):
        """Keyed pending cards affect the lamp, never infer a paused execution."""
        if t.state not in LIVE or pending == t.facts.get("cards", {}):
            return
        if pending:
            t.facts["cards"] = dict(pending)
        else:
            t.facts.pop("cards", None)
            t.facts.pop("card_refs", None)
            if t.via == "merged" and t.source == "chatgpt" and t.state == "running":
                # A real panel may have stayed open for much longer than
                # the initial submission display. Give the reply its own window.
                t.changed = max(t.changed, time.time())
        self.revision += 1
        self.logger.info(
            "cards session=%s turn=%s pending=%d", tag(t.session), tag(t.turn), len(pending)
        )

    def handle_card(self, t, token, source):
        """A local LED receipt is never a reply to a chat or an approval."""
        if (
            t.via != "local"
            or not t.card_count
            or not isinstance(token, str)
            or token not in t.facts.get("card_times", {})
            or token not in t.facts["cards"]
            or source not in ("manual", "panel-closed")
        ):
            return False
        pending = t.facts["cards"].copy()
        del pending[token]
        t.facts.setdefault("handled_cards", {})[token] = source
        self.set_cards(t, pending)
        self.logger.info("card notice cleared turn=%s id=%s via=%s", tag(t.turn), token, source)
        return True

    def card_count(self, cfg, available):
        if not cfg["enabled"]:
            return 0
        return sum(
            t.card_count
            for t in self.tasks.values()
            if cfg["sources"].get(t.source) and available.get(t.via)
        )

    def resolve(self, req, stamp):
        for t in list(self.tasks.values()):
            if req not in t.requests:
                continue
            t.requests.remove(req)
            self.revision += 1
            if not t.requests:
                self.move(
                    t, "ended" if t.via == "request" else "running", stamp, "request-resolved"
                )

    def orphan(self, via, stamp, why):
        for t in self.tasks.values():
            if t.via in via and t.state in LIVE:
                self.move(t, "unknown", stamp, why)
            elif t.via in via and t.unconfirmed_prompt:
                t.evidence = why
                self.note(t)

    def seen(self, sid, stamp=None, evidence="active-window", turn=None):
        sid = self.canonical(sid)
        if not uid(sid):
            return 0
        n = 0
        when = time.time() if stamp is None else stamp
        for t in self.tasks.values():
            if (
                t.session == sid
                and t.unread
                and t.changed <= when
                and (turn is None or turn == t.turn)
            ):
                t.seen = True
                t.viewed = when
                n += 1
                self.logger.info("seen session=%s turn=%s via=%s", tag(sid), tag(t.turn), evidence)
        self.revision += n
        return n

    def choose(self, cfg, available):
        if not cfg["enabled"]:
            return "idle"
        active = set()
        for t in self.tasks.values():
            if not cfg["sources"].get(t.source, False) or not available.get(t.via, False):
                continue
            if t.card_count:
                active.add("waiting")
            elif t.state == "waiting":
                if available.get("request", False):
                    active.add("waiting")
            elif t.state in ("starting", "running", "finishing"):
                active.add("running")
            elif t.unread:
                if t.state == "result" and cfg.get("merged_result", "notify") == "strict":
                    continue
                active.add("failed" if t.state == "failed" else "completed")
        return next((s for s in cfg["priority"] if s in active), "idle")

    def trim(self, keep=128):
        old = [t for t in self.tasks.values() if t.state in TERMINAL and not t.unread]
        for t in sorted(old, key=lambda t: t.changed, reverse=True)[keep:]:
            self.tasks.pop(t.key, None)
        unresolved = [t for t in self.tasks.values() if t.state == "unknown"]
        for t in sorted(unresolved, key=lambda t: t.changed, reverse=True)[keep:]:
            self.tasks.pop(t.key, None)
        if len(self.aliases) > 4096:
            known = {t.session for t in self.tasks.values()}
            self.aliases = {
                k: v
                for i, (k, v) in enumerate(reversed(self.aliases.items()))
                if i < 2048 or self.canonical(v) in known
            }

    def dump(self):
        self.trim()
        sessions = {t.session for t in self.tasks.values()}
        aliases = {k: self.canonical(k) for k in self.aliases if self.canonical(k) in sessions}
        return {"tasks": [asdict(t) for t in self.tasks.values()], "aliases": aliases}
