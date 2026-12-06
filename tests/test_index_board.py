"""Unit tests for the index station and matching board.

Run with:  python3 -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rehearsal_ledger.index_station import (
    EXITED, FREEZE, NEW_PERIOD, PENDING_ACTUAL, RECEIVED, IndexStation,
)
from rehearsal_ledger.matching_board import BoardError, MatchingBoard
from rehearsal_ledger.orchestrate import (
    Teller, account_x, answer_after_close, build_drill_archive, handover,
)


AM = "2026-12-06T09:00:00Z"
PM = "2026-12-06T13:00:00Z"
TRADE = "2026-12-06T14:00:00Z"
SETTLE = "2026-12-06T15:00:00Z"


class _Slip:
    def __init__(self, sample_id, workorder, amount, payer="p"):
        self.sample_id = sample_id
        self.workorder = workorder
        self.amount_units = amount
        self.payer = payer
        self.evidence = "refund"


class IndexStationTests(unittest.TestCase):
    def make(self, policy=NEW_PERIOD):
        st = IndexStation(policy=policy)
        st.list_quote("S-C", "C", 100, 1, AM, workorder="WO-X")
        st.list_quote("S-E", "E", 118, 1, AM, workorder="WO-E")
        return st

    def test_versioned_reference_scope_and_effective_interval(self):
        st = self.make()
        ref = st.commit(committed_at=AM, effective_from=AM,
                        effective_to="2026-12-06T12:00:00Z")
        self.assertEqual((ref.version, ref.price_units), (1, 109))
        self.assertEqual(ref.sample_ids, ("S-C", "S-E"))
        self.assertTrue(ref.covers(AM))
        self.assertFalse(ref.covers("2026-12-06T12:30:00Z"))
        # A later commit is a new, immutable version; the old one is retained.
        ref2 = st.commit(committed_at=PM, effective_from=PM)
        self.assertEqual(ref2.version, 2)
        self.assertEqual(st.reference(1).price_units, 109)

    def test_refund_exits_sample_but_is_not_new_received(self):
        st = self.make()
        st.recognize_revenue("S-AM", "A", 109, 1, PM)
        st.open_update_window()
        st.settle_refund(_Slip("S-C", "WO-X", 6), SETTLE)
        self.assertEqual(st.sample("S-C").status, EXITED)
        self.assertEqual([s.sample_id for s in st.received_samples()], ["S-AM"])
        st.close_update_window()
        ref = st.commit(committed_at=SETTLE, effective_from=SETTLE)
        self.assertEqual(ref.sample_ids, ("S-AM", "S-E"))
        self.assertEqual(ref.price_units, 114)

    def test_cancel_intent_alone_does_not_exit(self):
        st = self.make()
        st.open_update_window()
        st.record_cancel_intent("S-C", PM)
        self.assertEqual(st.sample("S-C").status, PENDING_ACTUAL)
        self.assertIn("S-C", [s.sample_id for s in st.active_samples()])

    def test_settle_refund_refused_outside_update_window(self):
        st = self.make()
        with self.assertRaises(Exception):
            st.settle_refund(_Slip("S-C", "WO-X", 6), SETTLE)
        self.assertEqual(st.sample("S-C").status, PENDING_ACTUAL)


class MatchingBoardTests(unittest.TestCase):
    def build(self, policy=NEW_PERIOD):
        st = IndexStation(policy=policy)
        st.list_quote("S-C", "C", 100, 1, AM, workorder="WO-X")
        st.list_quote("S-E", "E", 118, 1, AM, workorder="WO-E")
        st.recognize_revenue("S-AM", "A", 109, 1, AM, workorder="WO-A")
        ref = st.commit(committed_at=AM, effective_from=AM)
        board = MatchingBoard(st)
        return st, board, ref

    def test_price_is_reference_not_limit(self):
        st, board, ref = self.build()
        board.submit_buy("B", limit_units=130, units=1, at=AM, order_id="BUYB")
        board.submit_sell("D", ask_units=90, units=1, at=AM, order_id="SELLD")
        trades = board.match(AM, reference_version=ref.version)
        self.assertEqual(trades[0].price_units, ref.price_units)

    def test_buyer_limit_filters_and_queue_order(self):
        st, board, ref = self.build()
        board.submit_buy("B", limit_units=112, units=1, at=AM, order_id="BUYB")
        board.submit_buy("C", limit_units=130, units=1, at=AM, order_id="BUYC")
        board.submit_sell("D", ask_units=90, units=1, at=AM, order_id="SELLD")
        trades = board.match(AM, reference_version=ref.version)
        # reference 109 <= B limit, so B (first in queue) takes the lot.
        self.assertEqual([(t.buyer, t.price_units) for t in trades], [("B", 109)])

    def test_share_deduction_and_trade_readback(self):
        st, board, ref = self.build()
        board.submit_buy("C", limit_units=130, units=2, at=AM, order_id="BUYC")
        board.submit_sell("D", ask_units=90, units=1, at=AM, order_id="SELLD")
        trades = board.match(AM, reference_version=ref.version, max_units=1)
        self.assertEqual(board.order("SELLD").remaining_units, 0)
        tr = board.query_trade(trades[0].trade_id)
        self.assertEqual(tr.price_units, ref.price_units)
        self.assertEqual(
            board.samples_used_by_trade(tr.trade_id),
            [{"sample_id": sid, "status": status,
              "price_units": p, "units": u}
             for sid, status, p, u in tr.sample_snapshot],
        )

    def test_cancel_share_keeps_trade_credentials(self):
        st, board, ref = self.build()
        board.submit_buy("C", limit_units=130, units=1, at=AM, order_id="BUYC")
        board.submit_sell("D", ask_units=90, units=1, at=AM, order_id="SELLD")
        board.submit_sell("E", ask_units=130, units=2, at=AM, order_id="SELLE")
        trades = board.match(AM, reference_version=ref.version)
        board.cancel_sell("SELLE")
        self.assertEqual(board.order("SELLE").status, "cancelled")
        self.assertEqual(board.query_trade(trades[0].trade_id).reference_version,
                         ref.version)

    def test_unknown_trade_raises(self):
        st, board, ref = self.build()
        with self.assertRaises(BoardError):
            board.query_trade("nope")


class ClosedOrderReadbackTests(unittest.TestCase):
    def test_settled_order_readable_after_handover(self):
        a = build_drill_archive()
        t = Teller(a)
        t.trust_latest("B1")
        acct = account_x()
        issued = t.query(acct, (11, 13), ["B1"], "2026-12-06T13:00:00Z",
                         target_seq=12)
        night = handover(t)
        closed = answer_after_close(night, acct.workorder)
        self.assertIsNotNone(closed)
        self.assertEqual(closed.payment, issued.payment)
        self.assertEqual(len(acct.payment_receipts), 1)


if __name__ == "__main__":
    unittest.main()
