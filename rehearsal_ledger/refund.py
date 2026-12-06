"""Refund cabinet: decide whether a work order may be refunded, and issue it.

Rules encoded here (all from the drill):

* A **true refund** is issued only on a receipt (positive proof the deposit was
  taken against a recorded cancellation) or on a **complete negative basis** (a
  verified, contiguous coverage of the store's whole window showing no honoured
  sale for the work order, bracketed by the store's own other records).
* A reservation that was **already fulfilled** (an honoured sale on record) is
  *not* refunded -- the original request stays on the books ("留账不退").
* A reservation that was **already refunded** is answered idempotently with the
  *original payment result*, rather than refunding a second time.
* A reservation whose evidence is unknown is left **pending** and can be
  queried again later.
* A sequence gap in the public commitment, or an unobtainable original receipt,
  is reported as an **uncovered range** so a downstream body can decide.
* Only deposits of a **reversible** class are refundable.
"""

from typing import List, Optional, Tuple

from .coverage import Coverage
from .model import (
    CANCEL,
    HOLD,
    PAID,
    PENDING,
    REFUND,
    REVERSIBLE,
    SALE,
    Decision,
    PaymentReceipt,
    RefundAccount,
)


class RefundError(Exception):
    pass


def decide(
    account: RefundAccount,
    coverage: Optional[Coverage],
    window: Tuple[int, int],
    now: str,
    *,
    target_seq: Optional[int] = None,
) -> Decision:
    """Return what the cabinet is allowed to do for this account's work order.

    `coverage` may be None when the original receipt could not be obtained and
    no interval covers the window; the order is then pending with the missing
    ranges recorded.

    `target_seq`, when known (from the appointment request), is the archive
    position the request is about.  A complete negative basis then requires the
    store's own other records to bracket it on both sides.
    """

    if account.deposit_class != REVERSIBLE:
        return Decision(
            status=HOLD,
            reason="deposit class is not reversible",
            workorder=account.workorder,
            basis="deposit_class",
        )

    if coverage is None:
        return Decision(
            status=PENDING,
            reason=(
                "original receipt unavailable and no verified interval covering "
                "the store's window"
            ),
            workorder=account.workorder,
            missing=(window,),
            basis="no_coverage",
        )

    if coverage.store_id != account.store_id:
        # A coverage assembled for another store cannot answer for this one.
        return Decision(
            status=PENDING,
            reason="coverage was assembled for a different store",
            workorder=account.workorder,
            missing=(window,),
            basis="scope_mismatch",
        )

    missing = coverage.missing_ranges(window[0], window[1])
    if missing:
        # Gaps -- a missing middle sequence, or an unobtainable original
        # receipt -- are handed downstream explicitly, never glossed as
        # "no sale".
        return Decision(
            status=PENDING,
            reason="uncovered ranges remain in the requested window",
            workorder=account.workorder,
            missing=tuple(missing),
            basis="uncovered_ranges",
        )

    mine = coverage.find_workorder(account.workorder)

    # A completed, honoured sale means the appointment happened: no refund.
    # This is checked first so that revealing a hidden real sale at a sequence
    # that used to be a cancellation keeps the original request on the books
    # and unrefunded, even if it had already been disbursed.
    honoured = [r for r in mine if r.kind == SALE]
    if honoured:
        return Decision(
            status=HOLD,
            reason="appointment was fulfilled (honoured sale on record)",
            workorder=account.workorder,
            basis="fulfilled",
        )

    # A cancellation for this work order with a reversible deposit is the
    # positive receipt that grounds a true refund.
    cancels = [r for r in mine if r.kind == CANCEL]
    if cancels:
        if account.remaining() == 0:
            return _already_paid(account, "cancellation_receipt")
        amount = min(account.remaining(), _deposit_for(account, cancels))
        if amount <= 0:
            return _already_paid(account, "cancellation_receipt")
        payment = _issue(account, amount, now, basis="cancellation receipt")
        return Decision(
            status=REFUND,
            reason="reversible deposit taken against a recorded cancellation",
            workorder=account.workorder,
            amount_units=amount,
            basis="cancellation_receipt",
            payment=payment,
        )

    # Complete negative basis: a fully verified contiguous window, bracketed by
    # the store's own records, that contains no honoured sale for the work
    # order.  The absence is positively established, not merely "not found".
    if _brackets_target(coverage, window, target_seq):
        if account.remaining() == 0:
            return _already_paid(account, "complete_negative")
        amount = min(account.remaining(), account.deposit_units)
        if amount <= 0:
            return _already_paid(account, "complete_negative")
        payment = _issue(account, amount, now, basis="complete negative coverage")
        return Decision(
            status=REFUND,
            reason=(
                "contiguous verified coverage of the store's window shows no "
                "honoured sale for this work order (complete negative basis)"
            ),
            workorder=account.workorder,
            amount_units=amount,
            basis="complete_negative",
            payment=payment,
        )

    return Decision(
        status=PENDING,
        reason="coverage is contiguous but does not positively bracket the target",
        workorder=account.workorder,
        missing=(),
        basis="not_bracketed",
    )


def _deposit_for(account: RefundAccount, cancels) -> int:
    units = sum(r.deposit_units for r in cancels if r.payer == account.payer)
    return units if units else account.deposit_units


def _brackets_target(coverage: Coverage, window, target_seq) -> bool:
    """True when the store's own records bracket the target/window.

    "Bracketed by the specimen's other records on both sides" is the archive
    counter-proof the drill asks for.  Another store's receipts never create a
    bracket.  When the exact target position is known we require a store record
    strictly below and strictly above it; otherwise we require the store to be
    demonstrably active across the window (at least two records spanning it).
    """
    recs = coverage.store_receipts()
    if len(recs) < 2:
        return False
    seqs = [r.seq for r in recs]
    if target_seq is not None:
        return any(s < target_seq for s in seqs) and any(s > target_seq for s in seqs)
    # No exact position: the window must be spanned by the store's records.
    return seqs[0] < seqs[-1] and seqs[0] <= window[0] and seqs[-1] >= window[1]


def _already_paid(account: RefundAccount, basis: str) -> Decision:
    """Idempotent answer: return the original payment result, do not pay twice."""
    if account.payment_receipts:
        payment = account.payment_receipts[-1]
        return Decision(
            status=PAID,
            reason="deposit already refunded; returning the original payment result",
            workorder=account.workorder,
            amount_units=payment.amount_units,
            basis=basis,
            payment=payment,
        )
    # Balance was moved to "already refunded" without a stored receipt; still
    # answer idempotently with a replayed result carrying the recorded amount.
    replayed = PaymentReceipt(
        workorder=account.workorder,
        payer=account.payer,
        amount_units=account.refunded_units,
        issued_at="<earlier>",
        evidence=f"replayed from cabinet balance ({basis})",
    )
    return Decision(
        status=PAID,
        reason="deposit already refunded (balance shows full refund)",
        workorder=account.workorder,
        amount_units=account.refunded_units,
        basis=basis,
        payment=replayed,
    )


def _issue(account: RefundAccount, amount: int, now: str, basis: str) -> PaymentReceipt:
    if amount <= 0:
        raise RefundError("refund amount must be positive")
    receipt = PaymentReceipt(
        workorder=account.workorder,
        payer=account.payer,
        amount_units=amount,
        issued_at=now,
        evidence=basis,
    )
    account.refunded_units += amount
    account.payment_receipts.append(receipt)
    return receipt
