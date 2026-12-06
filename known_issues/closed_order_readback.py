"""Regression for finding a completed paper refund by work-order after shift change."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rehearsal_ledger import PAID, PENDING, REFUND
from rehearsal_ledger.orchestrate import (
    Teller, account_x, answer_after_close, build_drill_archive, handover,
)


class ClosedOrderReadbackRegression(unittest.TestCase):
    def make_teller(self):
        teller = Teller(build_drill_archive())
        teller.trust_latest("B1")
        return teller

    def test_next_shift_can_find_work_when_evidence_is_pending(self):
        day_teller = self.make_teller()
        day_teller.archive.withhold("B1", 12)
        account = account_x()
        pending = day_teller.query(
            account, (11, 13), ["B1"], "2026-11-01T13:00:00Z", target_seq=12
        )
        self.assertEqual(pending.status, PENDING)
        self.assertEqual(answer_after_close(handover(day_teller), account.workorder), pending)

    def test_next_shift_can_find_original_completed_refund(self):
        day_teller = self.make_teller()
        account = account_x()
        issued = day_teller.query(
            account, (11, 13), ["B1"], "2026-11-01T13:00:00Z", target_seq=12
        )
        self.assertEqual((issued.status, issued.amount_units), (REFUND, 6))
        self.assertEqual(account.payment_receipts, [issued.payment])
        lookup = answer_after_close(handover(day_teller), account.workorder)
        self.assertIsNotNone(
            lookup, "D3: completed work-order lookup must find the original signed result"
        )
        self.assertIn(lookup.status, (REFUND, PAID))
        self.assertEqual(lookup.payment, issued.payment)
        self.assertEqual(account.payment_receipts, [issued.payment])


if __name__ == "__main__":
    unittest.main(verbosity=2)
