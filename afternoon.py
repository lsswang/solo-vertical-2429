#!/usr/bin/env python3
"""Afternoon drill: index pricing + matching board, end to end.

The association offers two ways to finish an unsettled index period after a
late, real cancellation refund.  Each is run end to end here:

* **Path A** (``FREEZE``)     -- hold the *day-open uniform benchmark* until
  close; publish a *next-day revision*; the next-day clearing adopts it.
* **Path B** (``NEW_PERIOD``) -- open a *new index period* with the updated
  price and adopt it at the next clearing (the afternoon's single settlement).

The shared facts (identical in both runs):

* The initial report recognises two quote prices: a cheap one (S-C=100) and a
  dear one (S-E=118).  Both are *committed but not yet fulfilled* sample quotes
  and both count toward today's reference at first.
* A signs one service on the morning benchmark of 109 (the average of the two
  quotes).  That sale becomes a *received* original revenue recognition
  (S-AM=109).
  => Before the refund, the afternoon reference averages to 109, inside B's
  limit of 112.
* The **real cancellation refund** arrives later and, once *settled*, exits the
  cheap S-C sample.  The refund slip is **never** booked as a new received
  sample.  The remaining samples average to 114 -- above B's limit.
* B is ahead of C in the written queue.  C is willing to pay the updated price.

Everything is local simulation; no money moves.

Run with:  python3 afternoon.py
"""

import sys
import traceback

from rehearsal_ledger.index_station import FREEZE, NEW_PERIOD, IndexStation
from rehearsal_ledger.matching_board import MatchingBoard
from rehearsal_ledger.orchestrate import (
    Teller, account_x, build_drill_archive, handover,
)

AM = "2026-12-06T09:00:00Z"
AM_CLOSE = "2026-12-06T12:00:00Z"
PM_REF = "2026-12-06T13:00:00Z"
PM_TRADE = "2026-12-06T15:30:00Z"   # after the settlement window
SETTLE = "2026-12-06T15:00:00Z"     # the one settlement window
DAY_END = "2026-12-06T18:00:00Z"
NEXT_REF = "2026-12-07T09:00:00Z"
NEXT_TRADE = "2026-12-07T10:00:00Z"

A_MORNING_PRICE = 109     # (100 + 118) // 2 -- day-open benchmark
B_LIMIT = 112             # B caps at 112
AFTER_REFUND_PRICE = 114  # (118 + 109) rounded half-up -- above B's limit

_checks = []


def check(name, cond, detail=""):
    _checks.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


def section(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


# ---------------------------------------------------------------------------
# The real cancellation refund, sourced from the archive cabinet
# ---------------------------------------------------------------------------


class RefundSlip:
    """External shape of a cabinet refund receipt for sample S-C."""

    sample_id = "S-C"
    workorder = "WO-X"
    payer = "bob"
    amount_units = 0
    evidence = ""


def real_refund_from_cabinet():
    """Pull the genuine cancellation refund for WO-X from the archive cabinet.

    This signed refund receipt is the "next-day received refund voucher" the
    drill warns about: it is *exit evidence* only and must not be counted as a
    new received sample.
    """
    archive = build_drill_archive()
    teller = Teller(archive)
    teller.trust_latest("B1")
    acct = account_x()
    d = teller.query(acct, (11, 13), ["B1"], "2026-12-06T13:10:00Z", target_seq=12)
    assert d.payment is not None, "cabinet must issue a true refund receipt"
    slip = RefundSlip()
    slip.amount_units = d.amount_units
    slip.evidence = d.basis or ""
    return slip, d, teller, acct


def fresh_station(policy):
    """Initial report: two committed-but-unfulfilled quote prices."""
    st = IndexStation(policy=policy)
    st.list_quote("S-C", seller="C", price_units=100, units=1, at=AM,
                  workorder="WO-X")     # cheap one, later refunded
    st.list_quote("S-E", seller="E", price_units=118, units=1, at=AM,
                  workorder="WO-E")     # dear one, stays pending
    return st


def run_path(policy):
    """Drive the full day under one convention. Returns a result dict."""
    print(f"\n--- convention: {policy} ---")
    result = {"policy": policy}

    # 1. Morning: day-open uniform benchmark over the two initial quotes.
    st = fresh_station(policy)
    ref_am = st.commit(committed_at=AM, effective_from=AM, effective_to=AM_CLOSE,
                       policy=policy, note="day-open uniform benchmark")
    check("morning benchmark = weighted average of the two quotes",
          ref_am.price_units == A_MORNING_PRICE
          and ref_am.sample_ids == ("S-C", "S-E"),
          f"v{ref_am.version}={ref_am.price_units} {ref_am.sample_ids}")
    result["am_ref"] = ref_am

    # 2. A signs ONE service on the morning benchmark (A-morning trade).
    am_board = MatchingBoard(st)
    am_board.submit_buy(party="A", limit_units=120, units=1, at=AM, order_id="AB")
    am_board.submit_sell(seller="A", ask_units=100, units=1, at=AM, order_id="AS")
    am_trades = am_board.match(AM, reference_version=ref_am.version)
    check("A-morning service executes at the day-open benchmark",
          len(am_trades) == 1 and am_trades[0].price_units == A_MORNING_PRICE,
          f"{[(t.trade_id, t.price_units) for t in am_trades]}")
    result["am_trade"] = am_trades[0]

    # 3. A's honoured sale becomes a received original revenue recognition.
    st.recognize_revenue("S-AM", seller="A", price_units=A_MORNING_PRICE,
                         units=1, at=AM_CLOSE, workorder="WO-A")
    check("received recognition is booked from the signed service (not a refund)",
          st.sample("S-AM").status == "received",
          st.sample("S-AM").status)

    # Afternoon pre-settle reference (refund not yet confirmed).
    ref_pre = st.commit(committed_at=PM_REF, effective_from=AM_CLOSE,
                        effective_to=DAY_END, policy=policy,
                        note="afternoon, refund not yet confirmed")
    check("before refund: cheap quote keeps the reference within B's limit",
          ref_pre.price_units <= B_LIMIT, f"v{ref_pre.version}={ref_pre.price_units}")
    check("pre-settle reference counts all three live samples",
          set(ref_pre.sample_ids) == {"S-C", "S-E", "S-AM"},
          list(ref_pre.sample_ids))
    result["pre_ref"] = ref_pre

    # 4. Afternoon board: B queues first (written rule), C queues second.
    board = MatchingBoard(st)
    order_b = board.submit_buy(party="B", limit_units=B_LIMIT, units=1,
                               at=PM_REF, order_id="BUY-B")
    order_c = board.submit_buy(party="C", limit_units=130, units=1,
                               at=PM_REF, order_id="BUY-C")
    sell_d = board.submit_sell(seller="D", ask_units=100, units=1, at=PM_REF,
                               order_id="SELL-D")   # the single afternoon service
    sell_e = board.submit_sell(seller="E", ask_units=130, units=1, at=PM_REF,
                               order_id="SELL-E")   # E's remaining share, unfilled
    check("B is ahead of C in the written queue",
          order_b.seq < order_c.seq, f"seqB={order_b.seq} seqC={order_c.seq}")

    # 5. The late material arrives as a cancel intent, then the refund settles.
    st.open_update_window()
    st.record_cancel_intent("S-C", at=PM_REF)
    check("cancel intent alone does not change counting samples",
          st.sample("S-C").status == "pending_actual"
          and "S-C" in ref_pre.sample_ids, st.sample("S-C").status)

    slip, d, teller, acct = real_refund_from_cabinet()
    check("refund receipt is the cabinet's verified cancellation (6 units)",
          d.status in ("refund", "paid") and slip.amount_units == 6,
          f"{d.status}/{slip.amount_units}")

    exited = st.settle_refund(slip, at=SETTLE)
    check("settled refund turns the cheap sample into an exit",
          exited.status == "exited", exited.status)
    check("refund slip is NOT booked as a new received sample",
          [s.sample_id for s in st.received_samples()] == ["S-AM"],
          [s.sample_id for s in st.received_samples()])
    st.close_update_window()

    # 6. After the refund settles the remaining samples form an updated index.
    #    Path B uses it today; path A holds it for tomorrow and freezes today.
    ref_post = st.commit(
        committed_at=SETTLE,
        effective_from=SETTLE if policy == NEW_PERIOD else NEXT_REF,
        effective_to=None, policy=policy,
        note="updated price after settled refund",
    )
    check("remaining samples still form an updated index",
          ref_post.sample_ids == ("S-AM", "S-E"),
          list(ref_post.sample_ids))
    check("updated price (114) is above B's limit (112)",
          ref_post.price_units == AFTER_REFUND_PRICE
          and ref_post.price_units > B_LIMIT,
          f"v{ref_post.version}={ref_post.price_units}")
    result["post_ref"] = ref_post

    # 7. Execute the afternoon per convention.
    pm_at = PM_TRADE
    if policy == NEW_PERIOD:
        # New period opened at settlement; the afternoon trade (after the
        # settlement window) is the next clearing and uses the updated price.
        ref_trade = st.effective_reference(pm_at)
        check("new period: the effective reference at trade time is the updated one",
              ref_trade.version == ref_post.version
              and ref_trade.price_units == AFTER_REFUND_PRICE,
              f"v{ref_trade.version}={ref_trade.price_units} @{pm_at}")
        pm_trades = board.match(pm_at, reference_version=ref_post.version)
        check("new index period: C buys at the effective updated price",
              len(pm_trades) == 1 and pm_trades[0].buyer == "C"
              and pm_trades[0].price_units == AFTER_REFUND_PRICE,
              f"{[(t.buyer, t.price_units) for t in pm_trades]}")
        check("B is out: updated price exceeds its limit",
              order_b.status == "open" and order_b.remaining_units == 1,
              order_b.status)
        check("C is served after B in the written queue",
              order_c.status == "filled" and order_c.remaining_units == 0,
              order_c.status)
        check("the single afternoon service share is deducted",
              sell_d.status == "filled" and sell_d.remaining_units == 0,
              sell_d.status)
        result["pm_trade"] = pm_trades[0]
        result["detail"] = "new index period; next clearing uses updated price"
    else:
        # Freeze: keep the day-open benchmark in force until close.  Today's
        # afternoon lot clears on it; ref_post is the next-day revision.
        ref_close = st.carry_forward(
            committed_at=SETTLE, effective_from=AM, effective_to=DAY_END,
            policy=FREEZE, note="frozen day-open benchmark kept until close",
            keep_version=ref_am.version,
        )
        check("freeze: benchmark carried forward keeps the day-open price",
              ref_close.price_units == A_MORNING_PRICE,
              f"v{ref_close.version}={ref_close.price_units}")
        ref_trade = st.effective_reference(pm_at)
        check("freeze: the effective reference at trade time is the frozen one",
              ref_trade.version == ref_close.version
              and ref_trade.price_units == A_MORNING_PRICE,
              f"v{ref_trade.version}={ref_trade.price_units} @{pm_at}")
        pm_trades = board.match(pm_at, reference_version=ref_close.version)
        check("freeze: afternoon lot clears on the day-open benchmark",
              len(pm_trades) == 1 and pm_trades[0].buyer == "B"
              and pm_trades[0].price_units == A_MORNING_PRICE,
              f"{[(t.buyer, t.price_units) for t in pm_trades]}")
        check("freeze: B (limit 112) can afford the frozen 109", order_b.status
              == "filled", order_b.status)
        check("freeze: the single afternoon service share is deducted",
              sell_d.status == "filled" and sell_d.remaining_units == 0,
              sell_d.status)
        result["pm_trade"] = pm_trades[0]

        # Next-day revision (ref_post) only becomes effective tomorrow.
        ref_next = ref_post
        check("freeze: next-day revision is above B's limit",
              ref_next.price_units == AFTER_REFUND_PRICE
              and ref_next.price_units > B_LIMIT,
              f"v{ref_next.version}={ref_next.price_units}")
        check("freeze: next-day revision is NOT effective today",
              not ref_next.covers(pm_at), f"effective_from={ref_next.effective_from}")
        board.submit_buy(party="C", limit_units=130, units=1, at=NEXT_TRADE,
                         order_id="BUY-C-next")
        board.submit_sell(seller="D", ask_units=100, units=1, at=NEXT_TRADE,
                          order_id="SELL-D-next")
        next_trades = board.match(NEXT_TRADE, reference_version=ref_next.version)
        check("freeze: next-day clearing adopts the updated price",
              len(next_trades) == 1 and next_trades[0].buyer == "C"
              and next_trades[0].price_units == AFTER_REFUND_PRICE,
              f"{[(t.buyer, t.price_units) for t in next_trades]}")
        result["next_ref"] = ref_next
        result["detail"] = "frozen benchmark to close; next-day revision adopted"
        result["readback_seed"] = next_trades[0].trade_id

    # 8. Read the orders + execution prices back twice from the SAME entrance.
    trade_id = result["pm_trade"].trade_id
    snap1 = board.market_snapshot()
    price1 = board.query_trade(trade_id).price_units
    board.match(PM_TRADE, reference_version=result["pm_trade"].reference_version)
    snap2 = board.market_snapshot()
    price2 = board.query_trade(trade_id).price_units
    check("same market entrance: two reads agree on orders and prices",
          snap1 == snap2 and price1 == price2,
          f"trades={len(snap2['trades'])} price={price2}")
    check("readback prices equal the reference in force at each trade time",
          all(board.query_trade(t["trade_id"]).price_units
              == st.reference(t["reference_version"]).price_units
              for t in snap2["trades"]),
          [(t["trade_id"], t["price_units"]) for t in snap2["trades"]])

    # 9. Audit the samples used by the trade id, then cancel E's remaining
    #    share; the index credentials must survive untouched.
    review = board.samples_used_by_trade(trade_id)
    used_ref = st.reference(result["pm_trade"].reference_version)
    check("post-trade review by trade id matches the executed reference version",
          tuple((x["sample_id"], x["status"], x["price_units"], x["units"])
                for x in review) == used_ref.sample_snapshot,
          f"v{used_ref.version} {review}")
    check("no refund slip was ever booked as a received sample",
          not any(x["sample_id"] == "S-C" and x["status"] == "received"
                  for x in review),
          [x for x in review if x["sample_id"] == "S-C"])
    if sell_e.status == "open":
        cancelled = board.cancel_sell("SELL-E")
        check("a seller's remaining share can be cancelled on its own",
              cancelled.status == "cancelled" and cancelled.remaining_units == 0,
              cancelled.status)
        check("cancelling the share leaves the trade's index credentials intact",
              board.query_trade(trade_id).reference_version
              == result["pm_trade"].reference_version
              and len(board.samples_used_by_trade(trade_id)) == len(review),
              f"v{result['pm_trade'].reference_version}")

    result["board"] = board
    result["station"] = st
    result["trade"] = board.query_trade(trade_id).as_record()
    result["samples"] = review
    return result


def main():
    section("0. Closed-order readback survives the shift change")
    archive = build_drill_archive()
    day = Teller(archive)
    day.trust_latest("B1")
    acct = account_x()
    issued = day.query(acct, (11, 13), ["B1"], "2026-12-06T13:00:00Z",
                       target_seq=12)
    night = handover(day)
    closed = night.answer_after_close(acct.workorder)
    check("settled work order readable by original number after handover",
          closed is not None and closed.payment == issued.payment
          and closed.status in ("refund", "paid"),
          f"{getattr(closed, 'status', None)}")
    check("readback does not reopen or double-pay the trade",
          len(acct.payment_receipts) == 1, len(acct.payment_receipts))

    section("1. Path B: new index period, next clearing at the updated price")
    res_b = run_path(NEW_PERIOD)

    section("2. Path A: freeze the day-open benchmark, publish next-day revision")
    res_a = run_path(FREEZE)

    section("3. Summary")
    for name, res in (("B", res_b), ("A", res_a)):
        tr = res["trade"]
        print(f"  Path {name}: {res['detail']}")
        print(f"    afternoon trade {tr['trade_id']}: buyer={tr['buyer']} "
              f"units={tr['units']} price={tr['price_units']} "
              f"index=v{tr['reference_version']}")
        print(f"    samples audited by trade id: "
              f"{[(s['sample_id'], s['status']) for s in res['samples']]}")
    check("B: pre-refund price within B's limit; post-refund above it",
          res_b["pre_ref"].price_units <= B_LIMIT
          and res_b["post_ref"].price_units > B_LIMIT,
          f"{res_b['pre_ref'].price_units}->{res_b['post_ref'].price_units}")
    check("A: A-morning trade unaltered (never reopened)",
          res_a["am_trade"].price_units == A_MORNING_PRICE,
          res_a["am_trade"].price_units)

    print("\n" + "=" * 72)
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
