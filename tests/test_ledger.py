"""Unit tests for the rehearsal ledger.

Run with:  python3 -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rehearsal_ledger.canonical import leaf_hash, sha256_hex
from rehearsal_ledger.merkle import audit_path, mth, verify_inclusion
from rehearsal_ledger.archive import Archive, ArchiveError, verify_interval, verify_proof
from rehearsal_ledger.coverage import CoverageError, assemble_coverage
from rehearsal_ledger.model import (
    CANCEL, HOLD, NON_REVERSIBLE, PAID, PENDING, REFUND, REVERSIBLE,
    SALE, RefundAccount, make_receipt,
)
from rehearsal_ledger.orchestrate import (
    account_x, add_backfill_batch, build_drill_archive, handover,
    restore_cancellation, reveal_hidden_sale, Teller,
)


class MerkleTests(unittest.TestCase):
    def test_proofs_all_sizes(self):
        for n in range(0, 33):
            leaves = [sha256_hex(bytes([i])) for i in range(n)]
            root = mth(leaves)
            for i in range(n):
                path = audit_path(leaves, i)
                self.assertTrue(verify_inclusion(root, i, n, leaves[i], path))
                self.assertFalse(
                    verify_inclusion(root, i, n, sha256_hex(b"x"), path))

    def test_empty_root(self):
        self.assertEqual(mth([]), sha256_hex(b""))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.a = build_drill_archive()
        self.a_trust = {h.version: h for h in self.a.headers("B1")}

    def test_proof_against_root(self):
        p = self.a.prove("B1", 12)
        self.assertTrue(verify_proof(p, self.a.latest_header("B1")))
        self.assertEqual(p.index, 1)

    def test_forged_receipt_rejected(self):
        p = self.a.prove("B1", 12)
        forged = type(p)(
            batch_id=p.batch_id, root=p.root, version=p.version, index=p.index,
            tree_size=p.tree_size, leaf_hash=p.leaf_hash, path=p.path,
            receipt=make_receipt(store_id="S1", seq=12, kind=SALE,
                                 workorder="WO-X", payer="bob",
                                 deposit_units=6, at="2026-11-01T10:00:00Z"),
        )
        self.assertFalse(verify_proof(forged, self.a.latest_header("B1")))

    def test_interval_contiguous(self):
        iv = self.a.prove_interval("B1", 11, 13)
        self.assertTrue(verify_interval(iv, self.a.latest_header("B1")))
        self.assertEqual(iv.positions(), [11, 12, 13])

    def test_amend_versions(self):
        h = reveal_hidden_sale(self.a, "2026-12-02T01:00:00Z")
        self.assertEqual(h.version, 2)
        self.assertNotEqual(self.a.header("B1", 1).root, h.root)
        # old proof still verifies against old root
        old = self.a.prove_interval("B1", 11, 13, version=1)
        self.assertTrue(verify_interval(old, self.a.header("B1", 1)))
        # new proof verifies against new root
        new = self.a.prove_interval("B1", 11, 13)
        self.assertTrue(verify_interval(new, h))

    def test_withhold_blocks_proof(self):
        self.a.withhold("B1", 12)
        with self.assertRaises(ArchiveError):
            self.a.prove("B1", 12)

    def test_unordered_batch_rejected(self):
        recs = [
            make_receipt(store_id="S9", seq=5, kind=SALE, workorder="w",
                         payer="p", deposit_units=1, at="t"),
            make_receipt(store_id="S9", seq=4, kind=SALE, workorder="w",
                         payer="p", deposit_units=1, at="t"),
        ]
        with self.assertRaises(ArchiveError):
            self.a.create_batch("bad", recs, "t", ["S9"])


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.a = build_drill_archive()
        self.t = Teller(self.a)
        self.t.trust_latest("B1")

    def test_gap_reported(self):
        a = Archive()
        recs = [make_receipt(store_id="S1", seq=s, kind=SALE, workorder=f"W{s}",
                             payer="x", deposit_units=1, at="t") for s in (11, 13)]
        a.create_batch("g", recs, "t", ["S1"])
        t = Teller(a)
        t.trust_latest("g")
        cov = t.coverage_from_archive("S1", (11, 13), ["g"])
        self.assertEqual(cov.missing_ranges(11, 13), [(12, 12)])

    def test_conflict_detected(self):
        a = build_drill_archive()
        t = Teller(a)
        t.trust_latest("B1")
        hb = add_backfill_batch(
            a,
            [make_receipt(store_id="S1", seq=11, kind=CANCEL, workorder="DIFF",
                          payer="x", deposit_units=1, at="different")],
            "late", batch_id="clash",
        )
        t.trust_header(hb)
        with self.assertRaises(CoverageError):
            t.coverage_from_archive("S1", (11, 13), ["B1", "clash"])


class RefundTests(unittest.TestCase):
    def setUp(self):
        self.a = build_drill_archive()
        self.t = Teller(self.a)
        self.t.trust_latest("B1")

    def test_refund_six_on_cancel(self):
        acct = account_x()
        d = self.t.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, REFUND)
        self.assertEqual(d.amount_units, 6)
        self.assertEqual(acct.remaining(), 0)

    def test_non_reversible_held(self):
        acct = RefundAccount(workorder="WO-X", payer="bob",
                             deposit_class=NON_REVERSIBLE, deposit_units=6,
                             store_id="S1")
        d = self.t.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, HOLD)

    def test_fulfilled_holds(self):
        h = reveal_hidden_sale(self.a, "t1")
        self.t.trust_header(h)
        acct = account_x()
        d = self.t.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, HOLD)
        self.assertEqual(acct.remaining(), 6)

    def test_idempotent_already_paid(self):
        acct = account_x()
        acct.refunded_units = 6
        d = self.t.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, PAID)
        self.assertEqual(d.amount_units, 6)

    def test_pending_when_withheld_and_index_lie(self):
        self.a.withhold("B1", 12)
        self.t.index_claim("S1", "WO-X", "no_sale")
        acct = account_x()
        d = self.t.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, PENDING)
        self.assertEqual(d.missing, ((12, 12),))

    def test_backfill_resolves(self):
        self.a.withhold("B1", 12)
        acct = account_x()
        self.t.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        hb = add_backfill_batch(
            self.a,
            [make_receipt(store_id="S1", seq=12, kind=CANCEL, workorder="WO-X",
                          payer="bob", deposit_units=6, at="2026-11-01T10:00:00Z")],
            "later", batch_id="B-late",
        )
        self.t.trust_header(hb)
        d = self.t.query(acct, (11, 13), ["B1", "B-late"], "now2", target_seq=12)
        self.assertEqual(d.status, REFUND)

    def test_negative_basis(self):
        stranger = RefundAccount(workorder="NOPE", payer="dan",
                                 deposit_class=REVERSIBLE, deposit_units=5,
                                 store_id="S1")
        d = self.t.query(stranger, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, REFUND)
        self.assertEqual(d.basis, "complete_negative")

    def test_handover_carries_trust(self):
        t2 = handover(self.t)
        acct = account_x()
        d = t2.query(acct, (11, 13), ["B1"], "now", target_seq=12)
        self.assertEqual(d.status, REFUND)


if __name__ == "__main__":
    unittest.main()
