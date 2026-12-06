#!/usr/bin/env python3
"""End-to-end acceptance walk-through for the rehearsal ledger.

Run with:  python3 acceptance.py

Each section maps to a requirement in the drill and prints PASS/FAIL.  The exit
code is non-zero if any check fails, so this doubles as a smoke test.
"""

import sys
import traceback

from rehearsal_ledger import (
    ArchiveError,
    HOLD,
    NON_REVERSIBLE,
    PAID,
    PENDING,
    REFUND,
    RefundAccount,
    make_receipt,
    verify_interval,
    verify_proof,
)
from rehearsal_ledger.model import CANCEL, REVERSIBLE, SALE
from rehearsal_ledger.orchestrate import (
    account_x,
    add_backfill_batch,
    build_drill_archive,
    handover,
    restore_cancellation,
    reveal_hidden_sale,
    Teller,
)

NOW = "2026-12-02T00:00:00Z"
WINDOW = (11, 13)
_checks = []


def check(name, cond, detail=""):
    _checks.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


def section(title):
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


def fresh():
    a = build_drill_archive()
    t = Teller(a)
    t.trust_latest("B1")
    return a, t


def main():
    # ------------------------------------------------------------------
    section("1. Archive proof: ordered position against the public root")
    a, t = fresh()
    hdr = a.latest_header("B1")
    p12 = a.prove("B1", 12)
    check("inclusion proof for seq 12 verifies against trusted root",
          verify_proof(p12, hdr))
    check("seq 12 sits at ordered index 1", p12.index == 1, f"index={p12.index}")
    interval = a.prove_interval("B1", 11, 13)
    check("interval proof [11,13] is contiguous and verifies",
          verify_interval(interval, hdr))
    # A proof for a different record must fail.
    forged = type(p12)(
        batch_id=p12.batch_id, root=p12.root, version=p12.version,
        index=p12.index, tree_size=p12.tree_size, leaf_hash=p12.leaf_hash,
        path=p12.path,
        receipt=make_receipt(store_id="S1", seq=12, kind=SALE, workorder="WO-X",
                             payer="bob", deposit_units=6, at="x"),
    )
    check("forged receipt (sale instead of cancel) fails verification",
          not verify_proof(forged, hdr))

    # ------------------------------------------------------------------
    section("2. Refund on a cancellation receipt (reversible deposit, 6 units)")
    a, t = fresh()
    acct = account_x()
    d = t.query(acct, WINDOW, ["B1"], NOW, target_seq=12)
    check("status is REFUND", d.status == REFUND, d.status)
    check("refund is the full six units", d.amount_units == 6, str(d.amount_units))
    check("a true payment receipt was issued", d.payment is not None)
    check("cabinet balance now zero", acct.remaining() == 0, str(acct.remaining()))

    # ------------------------------------------------------------------
    section("3. Non-reversible deposit is not refunded")
    a, t = fresh()
    nr = RefundAccount(workorder="WO-X", payer="bob",
                       deposit_class=NON_REVERSIBLE, deposit_units=6, store_id="S1")
    d = t.query(nr, WINDOW, ["B1"], NOW, target_seq=12)
    check("status is HOLD", d.status == HOLD, d.status)
    check("no payment issued", d.payment is None)

    # ------------------------------------------------------------------
    section("4. Already fulfilled: no refund, request stays on the books")
    a, t = fresh()
    h = reveal_hidden_sale(a, "2026-12-02T01:00:00Z")  # seq 12 -> real sale
    t.trust_header(h)
    acct = account_x()
    # The original request had already been disbursed before the reveal.
    acct.refunded_units = 6
    d = t.query(acct, WINDOW, ["B1"], "2026-12-02T02:00:00Z", target_seq=12)
    check("status is HOLD (fulfilled)", d.status == HOLD, d.status)
    check("nothing additionally refunded", acct.remaining() == 0)
    # Also with a fresh, undisbursed account: must not pay now.
    acct2 = account_x()
    d2 = t.query(acct2, WINDOW, ["B1"], "2026-12-02T02:00:00Z", target_seq=12)
    check("unknown-then-revealed sale is not refunded", d2.status == HOLD, d2.status)
    check("fresh account untouched", acct2.remaining() == 6)

    # ------------------------------------------------------------------
    section("5. Amend root and re-verify against the new commitment")
    a, t = fresh()
    old_root = a.latest_header("B1").root
    h = reveal_hidden_sale(a, "2026-12-02T01:00:00Z")
    t.trust_header(h)
    new_root = a.latest_header("B1").root
    check("new root differs from old root", old_root != new_root)
    new_interval = a.prove_interval("B1", 11, 13)
    check("re-verified interval under the new root",
          verify_interval(new_interval, a.header("B1", h.version)))
    old_interval = a.prove_interval("B1", 11, 13, version=1)
    check("historical version-1 proof still verifies under the old root",
          verify_interval(old_interval, a.header("B1", 1)))

    # ------------------------------------------------------------------
    section("6. Restore cancellation, balance already 6 -> original result")
    a, t = fresh()
    restore_cancellation(a, "2026-12-02T03:00:00Z")
    t.trust_latest("B1")
    acct = account_x()
    acct.refunded_units = 6  # cabinet balance moved to "already refunded 6"
    d = t.query(acct, WINDOW, ["B1"], "2026-12-02T04:00:00Z", target_seq=12)
    check("status is PAID (idempotent)", d.status == PAID, d.status)
    check("original refund amount replayed", d.amount_units == 6, str(d.amount_units))
    check("replayed result carries a payment receipt", d.payment is not None)
    check("balance not moved again", acct.remaining() == 0)

    # Continuous account: the very same object refunded, then re-queried.
    a2, t2 = fresh()
    live = account_x()
    first = t2.query(live, WINDOW, ["B1"], "2026-12-02T04:30:00Z", target_seq=12)
    again = t2.query(live, WINDOW, ["B1"], "2026-12-02T04:40:00Z", target_seq=12)
    check("re-query on a paid account returns the identical payment receipt",
          again.status == PAID and again.payment is first.payment)
    check("re-query did not issue a second payment", len(live.payment_receipts) == 1)

    # ------------------------------------------------------------------
    section("7. Seq 12 unobtainable, old sync index claims 'no sale'")
    a, t = fresh()
    a.withhold("B1", 12)
    t.index_claim("S1", "WO-X", "no_sale")
    acct = account_x()
    d = t.query(acct, WINDOW, ["B1"], NOW, target_seq=12)
    check("status is PENDING, not refund", d.status == PENDING, d.status)
    check("uncovered range is seq 12", d.missing == ((12, 12),), str(d.missing))
    check("stale index claim cannot override verified interval",
          d.basis != "no_sale")
    check("balance untouched while unresolved", acct.remaining() == 6)
    check("request is queryable as unresolved", t.pending("WO-X") is not None)

    # Other store's record cannot stand in for this store's missing slot.
    a2, t2 = fresh()
    a2.withhold("B1", 12)
    d_other = t2.query(account_x(), WINDOW, ["B1"], NOW, target_seq=12)
    check("another store's adjacent records do not fill the gap",
          d_other.status == PENDING and d_other.missing == ((12, 12),))

    # An unseen store and an unseen work order must be handled, not crash.
    unseen_store = RefundAccount(workorder="WO-NEW-999", payer="zoe",
                                 deposit_class=REVERSIBLE, deposit_units=2,
                                 store_id="S-UNSEEN")
    d_unseen = t.query(unseen_store, WINDOW, ["B1"], NOW, target_seq=12)
    check("unseen store/work order is handled as pending, not an error",
          d_unseen.status == PENDING, d_unseen.status)

    # ------------------------------------------------------------------
    section("8. Cross-batch backfill closes the gap while the shop is open")
    a, t = fresh()
    a.withhold("B1", 12)
    acct = account_x()
    d0 = t.query(acct, WINDOW, ["B1"], NOW, target_seq=12)
    check("initially pending", d0.status == PENDING)
    backfill = make_receipt(store_id="S1", seq=12, kind=CANCEL, workorder="WO-X",
                            payer="bob", deposit_units=6,
                            at="2026-11-01T10:00:00Z")
    hb = add_backfill_batch(a, [backfill], "2026-12-02T05:00:00Z")
    t.trust_header(hb)
    d1 = t.query(acct, WINDOW, ["B1", hb.batch_id], "2026-12-02T05:10:00Z", target_seq=12)
    check("gap closed -> refund six", d1.status == REFUND and d1.amount_units == 6,
          f"{d1.status}/{d1.amount_units}")
    check("original pending cleared", t.pending("WO-X") is None)

    # ------------------------------------------------------------------
    section("9. Closing with a segment still missing -> stays pending")
    a, t = fresh()
    a.withhold("B1", 11)
    a.withhold("B1", 12)
    acct = account_x()
    t.query(acct, WINDOW, ["B1"], NOW, target_seq=12)
    # A later backfill covers only seq 11 (matching the original record), not 12.
    part = [make_receipt(store_id="S1", seq=11, kind=SALE, workorder="WO-OTHER-11",
                         payer="alice", deposit_units=4, at="2026-11-01T09:00:00Z")]
    hb = add_backfill_batch(a, part, "2026-12-02T06:00:00Z", batch_id="B-part")
    t.trust_header(hb)
    d = t.query(acct, WINDOW, ["B1", "B-part"], "2026-12-02T06:10:00Z", target_seq=12)
    check("partial backfill leaves request pending",
          d.status == PENDING, d.status)
    check("the still-missing segment is reported",
          d.missing == ((12, 12),), str(d.missing))

    # ------------------------------------------------------------------
    section("10. Complete negative basis: verified absence is refundable")
    a, t = fresh()
    stranger = RefundAccount(workorder="WO-NOT-HERE", payer="dan",
                             deposit_class=REVERSIBLE, deposit_units=5, store_id="S1")
    d = t.query(stranger, WINDOW, ["B1"], NOW, target_seq=12)
    check("fully verified window, no honoured sale -> refund",
          d.status == REFUND, d.status)
    check("full five units refunded", d.amount_units == 5, str(d.amount_units))
    check("basis is complete negative coverage", d.basis == "complete_negative")
    # But a store with no bracketing records cannot claim absence.
    lonely = RefundAccount(workorder="WO-NOT-HERE", payer="dan",
                           deposit_class=REVERSIBLE, deposit_units=5, store_id="S2")
    d2 = t.query(lonely, WINDOW, ["B1"], NOW, target_seq=12)
    check("wrong-store coverage cannot ground a negative refund",
          d2.status == PENDING, d2.status)

    # ------------------------------------------------------------------
    section("11. Shift handover re-answers with a wider window")
    a, t = fresh()
    acct = account_x()
    d_first = t.query(acct, (12, 12), ["B1"], NOW, target_seq=12)
    check("first shift, narrow window -> refund six",
          d_first.status == REFUND, d_first.status)
    teller2 = handover(t)
    acct2 = account_x()
    d_second = teller2.query(acct2, WINDOW, ["B1"], "2026-12-02T07:00:00Z", target_seq=12)
    check("second shift, wider window still refunds (same cancellation)",
          d_second.status == REFUND and d_second.amount_units == 6,
          f"{d_second.status}/{d_second.amount_units}")
    check("trusted roots carried across the handover",
          "B1" in teller2.trusted())

    # ------------------------------------------------------------------
    section("12. Late material changes what a closed cabinet may answer")
    a, t = fresh()
    a.withhold("B1", 12)
    acct = account_x()
    d_open = t.query(acct, WINDOW, ["B1"], NOW, target_seq=12)
    check("before closing: pending on seq 12", d_open.status == PENDING)
    t2 = handover(t)
    check("handover keeps the request pending",
          t2.pending("WO-X") is not None)
    # Late backfill arrives.
    late = make_receipt(store_id="S1", seq=12, kind=CANCEL, workorder="WO-X",
                        payer="bob", deposit_units=6, at="2026-11-01T10:00:00Z")
    hb = add_backfill_batch(a, [late], "2026-12-02T08:00:00Z", batch_id="B-late")
    t2.trust_header(hb)
    d_late = t2.query(acct, WINDOW, ["B1", "B-late"], "2026-12-02T08:10:00Z",
                      target_seq=12)
    check("late backfill turns pending into a refund",
          d_late.status == REFUND and d_late.amount_units == 6,
          f"{d_late.status}/{d_late.amount_units}")

    # ------------------------------------------------------------------
    section("13. Public commitment with a missing middle seq -> uncovered")
    a = build_drill_archive()
    t = Teller(a)
    only = [make_receipt(store_id="S1", seq=s, kind=SALE, workorder=f"WO-{s}",
                         payer="z", deposit_units=1, at="t") for s in (11, 13)]
    a.create_batch("B-gap", only, committed_at=NOW, addresses=("S1-front",))
    t.trust_latest("B-gap")
    acct = account_x()
    d = t.query(acct, WINDOW, ["B-gap"], NOW, target_seq=12)
    check("missing middle sequence is handed downstream as a gap",
          d.status == PENDING and d.missing == ((12, 12),), str(d.missing))

    # ------------------------------------------------------------------
    print("\n" + "=" * 70)
    failed = [c for c in _checks if not c[1]]
    print(f"{len(_checks) - len(failed)}/{len(_checks)} checks passed")
    if failed:
        print("FAILED:")
        for name, _, detail in failed:
            print(f"  - {name}  {detail}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
