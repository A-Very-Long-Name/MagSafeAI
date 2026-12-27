"""Read-only window evidence cannot affect unrelated tasks or synthesize a result."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_tasks import READY, A, B, M, T, U

from magai import config
from magai.cards import COUNTS, FLAGS, CardReader, marker
from magai.desktop import Routes
from magai.model import Ledger


def sample(**kw):
    row = dict.fromkeys(FLAGS, False)
    row.update(dict.fromkeys(COUNTS, 0))
    row.update(web=1, route="")
    row.update(kw)
    return row


class CardWindow(unittest.TestCase):
    def setUp(self):
        self.book = Ledger()
        self.t = self.book.begin("work", A, T, "merged", 2, "prompt-id")
        self.b = self.book.begin("codex", B, U, "local", 3, "turn")
        self.reader = CardReader(None)
        self.cfg = copy.deepcopy(config.DEFAULT)
        self.cfg["card_accessibility"] = True
        self.r = Routes()
        self.r.routes = {"1": A}
        self.r.updated = {"1": 1}
        self.s = SimpleNamespace(routes=self.r, book=self.book)
        self.reader.last_request = 7
        self.reader.pending = {A: T}
        self.card = sample(skip=True, send=True, pair=True, root=True)

    def show(self, *rows, count=None):
        self.reader.accept(
            dict(rows=list(rows), ms=11, windows=len(rows) if count is None else count),
            self.cfg,
            self.s,
        )
        return self.book.choose(self.cfg, READY)

    def test_orange_while_background_then_end(self):
        self.assertEqual(self.show(self.card), "waiting")
        self.assertEqual(self.t.state, "running")
        self.assertFalse(self.t.requests)
        self.r.routes = {"1": B}
        self.assertEqual(self.show(sample(composer=True)), "waiting")
        self.assertEqual(self.show(sample(composer=True)), "waiting")
        self.assertEqual(self.show(), "waiting")
        self.book.move(self.t, "result", 9, "new-history-and-end")
        self.assertEqual(self.show(self.card), "running")
        self.assertTrue(self.t.unread)
        self.assertEqual(self.b.state, "running")

    def test_precise_window_required_for_multiple_chats(self):
        self.r.routes["2"] = B
        self.assertEqual(self.show(self.card, sample()), "running")
        self.assertEqual(self.show(dict(self.card, route=B), sample()), "running")
        self.assertEqual(self.show(dict(self.card, route=A), sample()), "waiting")
        self.assertEqual(self.b.card_count, 0)
        self.assertEqual(self.show(sample(route=A, root=True, update=True), sample()), "running")
        self.assertEqual(self.t.state, "running")

    def test_normal_text_reply_button_and_history_do_not_trigger(self):
        for row in [
            sample(composer=True, send=True),
            sample(skip=True),
            sample(reply=True),
            sample(update=True, root=True),
            sample(submit=True),
            sample(root=True),
            dict(self.card, conflict=True),
            dict(self.card, web=2),
            dict(self.card, route=B),
        ]:
            self.assertEqual(self.show(row), "running")
        self.r.updated["1"] = 8
        self.assertEqual(self.show(self.card), "running")
        self.r.updated["1"] = 2
        self.reader.pending[A] = U
        self.assertEqual(self.show(self.card), "running")
        self.reader.pending[A] = T
        self.cfg["sources"]["work"] = False
        self.assertEqual(self.show(self.card), "running")

    def test_dismissal_requires_positive_replacement(self):
        self.book.link(M, A)
        self.r.routes = {"1": M}
        self.assertEqual(self.show(self.card), "waiting")
        self.assertEqual(self.show(sample()), "waiting")
        self.assertEqual(self.show(sample(composer=True, limited=True)), "waiting")
        self.assertEqual(self.show(sample(composer=True)), "waiting")
        self.assertEqual(self.show(sample(composer=True)), "running")
        self.assertEqual(self.t.state, "running")

    def test_control_clear_preserves_other_card_and_approval(self):
        self.show(self.card)
        self.assertEqual(self.t.card_count, 1)
        self.book.set_cards(self.t, {marker(self.t): 1, "aaaaaaaaaaaa": 1})
        self.book.block(self.t, "request", 9, "approval")
        self.assertEqual(self.show(sample(update=True, root=True)), "waiting")
        self.assertEqual(self.t.facts["cards"], {"aaaaaaaaaaaa": 1})
        self.reader.forget(self.book)
        self.assertEqual(self.t.card_count, 1)
        self.assertEqual(self.t.requests, ["request"])

    def test_multiwindow_active_signal_wins_over_submitted(self):
        self.assertEqual(
            self.show(dict(self.card, route=A), sample(route=A, update=True, root=True)), "waiting"
        )
        self.assertFalse(self.t.unread)
        self.assertNotIn(A, str(self.reader.status()))

    def test_invalid_summary_rejected(self):
        for row in [
            dict(self.card, web=True),
            dict(self.card, pair=1),
            dict(self.card, buttons=-4),
        ]:
            with self.assertRaises(ValueError):
                self.show(row)
        self.assertFalse(self.t.card_count)

    def test_native_numeric_traversal_limit(self):
        self.assertEqual(self.show(dict(self.card, limited=1)), "waiting")
        self.assertTrue(self.reader.status()["observations"][0]["limited"])
        with self.assertRaises(ValueError):
            self.show(dict(self.card, limited=2))

    def test_provisional_card_survives_prompt_binding(self):
        self.book.move(self.t, "cancelled", 3, "done")
        t = self.book.begin("work", A, "event-0123456789ab", "merged", 4, "prepared")
        self.reader.pending[A] = t.turn
        self.assertEqual(self.show(self.card), "waiting")
        self.book.assign_turn(t, U)
        self.reader.pending[A] = U
        self.assertEqual(self.show(sample(composer=True)), "waiting")
        self.assertEqual(self.show(sample(composer=True)), "running")
        self.assertEqual(t.card_count, 0)

    def local_card(self):
        self.r.routes = {"1": B}
        self.r.snapshot = {"pid": 123, "front": True}
        self.reader.foreground = True
        self.reader.pending = {B: U}
        key = "abcdabcd1234"
        self.b.facts["card_times"] = {key: 3500}
        self.book.set_cards(self.b, {key: 1})
        self.reader.local_at_scan = {B: key}
        return key

    def test_skip_local_panel_requires_stable_pair_then_two_composers(self):
        self.local_card()
        plain = sample(composer=True)
        for row in [plain, plain, sample(root=True, reply=True), plain, plain, self.card, plain]:
            self.assertEqual(self.show(row), "waiting")
        self.assertEqual(self.show(plain), "running")
        self.assertFalse(self.b.card_count)
        self.assertEqual(self.b.state, "running")
        self.assertFalse(self.b.seen)
        self.assertFalse(self.b.unread)

    def test_local_skip_never_crosses_routes_or_offline_or_hidden_panels(self):
        self.local_card()
        plain = sample(composer=True)
        for other in [
            [],
            [sample()],
            [sample(route=A, composer=True)],
            [sample(composer=True, limited=True)],
            [plain, plain],
        ]:
            self.show(self.card)
            self.show(*other)
            self.show(plain)
            self.assertEqual(self.show(plain), "waiting")
        self.show(self.card)
        self.r.updated["1"] = 6
        self.show(plain)
        self.assertEqual(self.show(plain), "waiting")
        self.show(self.card)
        self.r.snapshot["front"] = False
        self.show(plain)
        self.r.snapshot["front"] = True
        self.show(plain)
        self.assertEqual(self.show(plain), "waiting")

    def test_cannot_assign_skip_to_a_different_or_second_local_card(self):
        key = self.local_card()
        other = "abcdabcd5678"
        plain = sample(composer=True)
        self.show(self.card)
        self.b.facts["card_times"][other] = 4000
        self.book.set_cards(self.b, {key: 1, other: 1})
        self.show(plain)
        self.assertEqual(self.show(plain), "waiting")
        self.assertEqual(self.b.card_count, 2)
        self.book.set_cards(self.b, {other: 1})
        self.show(self.card)
        self.reader.local_at_scan = {B: other}
        self.show(plain)
        self.assertEqual(self.show(plain), "waiting")

    def test_no_window_sampling_without_eligible_turns(self):
        self.book.move(self.t, "cancelled", 4, "done")
        self.r.snapshot = {"pid": 123, "front": True}
        self.s.available = lambda now: READY
        self.reader.proc = SimpleNamespace(poll=lambda: None)
        self.reader.input = 9
        self.reader.trusted = True
        with patch("magai.cards.os.write") as write:
            self.reader.tick(6, self.cfg, self.s, True)
            write.assert_called_once_with(9, b"P")
            self.reader.sent = None
            self.reader.next = 17
            self.local_card()
            self.reader.tick(7, self.cfg, self.s, True)
            write.assert_called_with(9, b"S")
            self.assertEqual(self.reader.pending, {B: U})
            self.reader.sent = None
            self.r.snapshot["locked"] = True
            self.reader.tick(18, self.cfg, self.s, True)
            write.assert_called_with(9, b"P")
