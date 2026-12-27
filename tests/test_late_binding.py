"""An explicit session mapping can be published *after* the first prompt ID."""

import json
import unittest
from pathlib import Path

from test_tasks import READY, A, B, M, T, U, V, meta

from magai import config
from magai.desktop import Event, Merged, Routes
from magai.model import Ledger


def synthetic():
    return json.loads((Path(__file__).parent / "fixtures/late_binding.json").read_text())


def identifier(i):
    return f"77777777-7777-4777-a777-{i:012d}"


def replay(view, rows):
    bindings = {}
    for row in rows:
        at = row["at"]
        kind = row["event"]
        events = []
        heads = None
        catalog = None
        if kind == "binding":
            bindings = {M: A}
        elif kind == "prompt":
            n = row["number"]
            heads = {A: [identifier(n), identifier(100 + n)]}
        elif kind == "revision":
            catalog = {A: meta(row["value"])}
        else:
            args = {k: v for k, v in row.items() if k not in ("at", "event", "session")}
            events = [Event(at, kind, A if row["session"] == "work" else M, **args)]
        view.batch([], events, bindings, heads, catalog, at)
        yield at, kind


class DeferredMapping(unittest.TestCase):
    def setUp(self):
        self.book = Ledger()
        self.view = Merged(self.book, Routes())
        self.view.batch([], [], {}, {}, {}, 1, True)

    def test_synthetic_projection_one_work_turn_per_prompt(self):
        results = []
        for at, kind in replay(self.view, synthetic()):
            if kind == "binding":
                self.assertEqual(len(self.book.current(A, "merged")), 1)
            if kind == "snapshot":
                task = max(self.book.tasks.values(), key=lambda t: t.began)
                results.append((task.state, task.unread))
                if task.unread:
                    self.book.seen(A, at + 0.01)
        self.assertEqual(results, [("result", True)] * 3 + [("running", False), ("result", True)])
        self.assertEqual(len(self.book.tasks), 5)
        self.assertEqual(len(self.book.current(A, "merged")), 1)
        t = self.view.task(A)
        self.assertEqual((t.turn, t.state, t.source), (identifier(5), "running", "work"))
        self.view.event(Event(105, "card", M))
        self.assertEqual(self.book.choose(config.DEFAULT, READY), "waiting")
        self.view.batch(
            [],
            [
                Event(110, "release", M),
                Event(
                    111,
                    "snapshot",
                    A,
                    status="idle",
                    applied=True,
                    reason="explicit_update",
                    size=43,
                    graph=54,
                ),
            ],
            {},
            None,
            {A: meta(5)},
            112,
        )
        self.assertEqual(t.state, "result")
        self.assertFalse(t.card_count)
        self.assertEqual(self.book.choose(config.DEFAULT, READY), "completed")

    def test_missing_mapping_stays_separate(self):
        list(replay(self.view, synthetic()[:2]))
        self.assertEqual(len(self.book.tasks), 2)
        self.assertFalse(self.book.aliases)
        self.assertEqual(self.view.task(A).turn, identifier(1))
        self.assertEqual(self.view.task(M).state, "starting")

    def test_late_binding_preserves_open_input_and_unrelated_tasks(self):
        unviewed = self.book.begin("codex", B, T, "local", 3, "task")
        self.book.move(unviewed, "failed", 4, "failed")
        other = self.book.begin("codex", B, U, "local", 6, "task")
        list(replay(self.view, synthetic()[:2]))
        first = self.view.task(M)
        head = self.view.task(A)
        self.book.set_cards(first, {"111111111111": 1})
        self.book.block(head, "token", 19, "approval")
        self.view.batch([], [], {M: A}, None, None, 20)
        task = self.view.task(A)
        self.assertIsNotNone(task)
        self.assertEqual(task.card_count, 1)
        self.assertEqual(task.requests, ["token"])
        self.book.resolve("token", 21)
        self.assertEqual(self.book.choose(config.DEFAULT, READY), "waiting")
        self.book.set_cards(task, {})
        self.assertEqual(self.book.choose(config.DEFAULT, READY), "failed")
        self.assertTrue(unviewed.unread)
        self.assertEqual(other.state, "running")

    def test_no_ambient_session_match(self):
        self.view.event(Event(10, "prepare", M))
        self.view.batch([], [], {}, {B: [U, V]}, None, 11)
        self.view.batch([], [], {M: A}, None, None, 12)
        self.assertEqual(len(self.book.tasks), 2)
        self.assertEqual(self.view.task(B).turn, U)
        self.assertEqual(self.view.task(A).state, "starting")

    def old_split(self):
        from unittest.mock import patch

        with patch.object(self.view, "join_bound_turns", return_value=None):
            list(replay(self.view, synthetic()))
        self.assertEqual(len(self.book.current(A, "merged")), 12)
        b = Ledger(self.book.dump())
        return b, Merged(b, Routes(), self.view.dump())

    def test_restart_repairs_only_last_confirmed_head(self):
        b, view = self.old_split()
        view.batch([], [], {M: A}, view.anchors, view.catalog, 114)
        self.assertEqual(len(b.current(A, "merged")), 1)
        self.assertEqual(view.task(A).turn, identifier(5))
        self.assertEqual(len(b.tasks), 5)
        self.assertFalse(any(t.unread for t in b.tasks.values()))
        view.batch([], [], {M: A}, view.anchors, view.catalog, 115)
        self.assertEqual(len(b.current(A, "merged")), 1)
        self.assertEqual(len(b.tasks), 5)

    def test_restart_recovers_only_exact_last_end_evidence(self):
        b, view = self.old_split()
        last_end = [
            Event(100, "release", M),
            Event(101, "refresh", A, reason="explicit_update", status="idle"),
            Event(
                103,
                "snapshot",
                A,
                status="idle",
                applied=True,
                reason="explicit_update",
                size=46,
                graph=61,
            ),
        ]
        view.batch(
            [Event(91, "snapshot", A, status="error"), *last_end],
            [],
            {M: A},
            view.anchors,
            {A: meta(5)},
            115,
        )
        self.assertFalse(b.current(A, "merged"))
        self.assertEqual([t.turn for t in b.tasks.values() if t.unread], [identifier(5)])
        self.assertEqual(b.find(A, identifier(5), "merged").state, "result")
        b.seen(A)
        resumed = Merged(b, Routes(), view.dump())
        resumed.batch(last_end, [], {M: A}, resumed.anchors, resumed.catalog, 118)
        self.assertFalse(any(t.unread for t in b.tasks.values()))

    def test_restart_never_applies_another_round_error(self):
        b, view = self.old_split()
        view.batch(
            [Event(100, "prepare", M), Event(101, "snapshot", A, status="error")],
            [],
            {M: A},
            view.anchors,
            view.catalog,
            112,
        )
        self.assertEqual(view.task(A).state, "running")
        self.assertFalse(any(t.unread for t in b.tasks.values()))

    def test_no_merge_if_conflicting_trace_or_ambiguous_preparations(self):
        list(replay(self.view, synthetic()[:2]))
        self.view.task(M).trace = U
        self.view.batch([], [], {M: A}, None, None, 20)
        self.assertEqual(len(self.book.current(A, "merged")), 2)
        self.assertFalse(any(t.unread for t in self.book.tasks.values()))

    def test_conflicting_alias_does_not_link_independent_canonical_sessions(self):
        self.view.linked(M, A)
        self.view.linked(M, B)
        self.assertEqual(self.book.canonical(M), A)
        self.assertEqual(self.book.canonical(A), A)
        self.assertEqual(self.book.canonical(B), B)
