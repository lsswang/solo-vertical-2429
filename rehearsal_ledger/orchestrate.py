"""Orchestration: batches, shift handover, and the acceptance scenarios.

Flows the drill describes, each a named, replayable step:

* ``amend``      -- a hidden real sale is revealed at seq 12 (previously a
                    cancellation).  The root is amended and re-verified; the
                    original request had already been disbursed, so it is kept
                    on the books and NOT refunded again.
* ``restore``    -- the cancellation record is restored and only the cabinet
                    balance is set to "already refunded 6"; re-querying returns
                    the original payment result.
* ``withhold``   -- seq 12 cannot be fetched and an old sync index claims "no
                    sale".  The teller must not accept the claim; it reports the
                    uncovered range as pending.
* ``backfill``   -- a cross-batch, piecemeal authorised receipt closes the gap;
                    the pending request resolves against the wider material.
* ``handover``   -- a second shift re-answers a request with a wider window.

The teller holds a *trusted* view of published headers and will use a cached
sync index only as a hint -- never to override a verified interval.
"""

from typing import Dict, List, Optional, Tuple

from .archive import Archive, verify_interval
from .coverage import Coverage, assemble_coverage
from .model import (
    CANCEL,
    HOLD,
    PENDING,
    REFUND,
    REVERSIBLE,
    SALE,
    VOID,
    Decision,
    RefundAccount,
    make_receipt,
)
from .refund import decide


class Teller:
    """A cabinet teller that answers work-order queries against an archive."""

    def __init__(self, archive: Archive):
        self.archive = archive
        self._trusted: Dict[str, Dict[int, object]] = {}
        self._sync_index: Dict[Tuple[str, str], str] = {}  # (store, wo) -> claim
        self._open_requests: Dict[str, Decision] = {}
        # A readback index of *settled* answers, so a closed work order can
        # still be looked up by its original number after a shift change and
        # replayed with the original signed result (never reopened).
        self._answered: Dict[str, Decision] = {}

    # -- trust root ------------------------------------------------------

    def trust_header(self, header) -> None:
        self._trusted.setdefault(header.batch_id, {})[header.version] = header

    def trust_latest(self, batch_id: str) -> None:
        self.trust_header(self.archive.latest_header(batch_id))

    def trusted(self):
        return self._trusted

    # -- legacy, possibly-stale index ----------------------------------

    def index_claim(self, store_id: str, workorder: str, claim: str) -> None:
        """Record what a legacy sync index *claims* (a hint, not proof)."""
        self._sync_index[(store_id, workorder)] = claim

    def index_says_no_sale(self, store_id: str, workorder: str) -> bool:
        return self._sync_index.get((store_id, workorder)) == "no_sale"

    # -- coverage assembly ----------------------------------------------

    def coverage_from_archive(
        self, store_id: str, window: Tuple[int, int], batch_ids: List[str]
    ) -> Coverage:
        """Collect every provable segment from the given batches.

        Each batch contributes its maximal provable runs inside the window; a
        withheld position becomes a real hole and surfaces downstream as an
        uncovered range.  A cross-batch backfill that fills that hole in a
        later batch closes it, because coverage merges per position.
        """
        intervals = []
        for batch_id in batch_ids:
            try:
                lo_seq, hi_seq = self.archive.seq_span(batch_id)
                lo, hi = max(lo_seq, window[0]), min(hi_seq, window[1])
                if lo > hi:
                    continue
                for seg_lo, seg_hi in self.archive.provable_segments(batch_id, lo, hi):
                    intervals.append(self.archive.prove_interval(batch_id, seg_lo, seg_hi))
            except Exception:
                # unobtainable: its stretch stays uncovered
                continue
        return assemble_coverage(store_id, window[0], window[1], intervals, self._trusted)

    # -- query -----------------------------------------------------------

    def query(
        self,
        account: RefundAccount,
        window: Tuple[int, int],
        batch_ids: List[str],
        now: str,
        *,
        coverage: Optional[Coverage] = None,
        target_seq: Optional[int] = None,
    ) -> Decision:
        if coverage is None:
            coverage = self.coverage_from_archive(account.store_id, window, batch_ids)
        decision = decide(account, coverage, window, now, target_seq=target_seq)
        if decision.status == PENDING:
            self._open_requests[account.workorder] = decision
        else:
            self._open_requests.pop(account.workorder, None)
            # Keep the settled answer (with its signed payment receipt) so a
            # later shift can read the closed work order back by its number.
            self._answered[account.workorder] = decision
        return decision

    def pending(self, workorder: str) -> Optional[Decision]:
        return self._open_requests.get(workorder)

    def readback(self, workorder: str) -> Optional[Decision]:
        """Look up an already-settled work order by its original number.

        Returns the stored decision (including the original payment receipt)
        without re-deriving or reopening it.  Open requests are not settled, so
        they are not returned here -- use :meth:`pending` for those.
        """
        return self._answered.get(workorder)

    def answer_after_close(self, workorder: str) -> Optional[Decision]:
        """At/after closing, report a request: its original result if settled,
        otherwise the still-open (pending) decision."""
        settled = self._answered.get(workorder)
        if settled is not None:
            return settled
        return self._open_requests.get(workorder)


# ---------------------------------------------------------------------------
# Canonical drill dataset
# ---------------------------------------------------------------------------


def build_drill_archive() -> Archive:
    """Seq 11/12/13 in one store's window.

    11 and 13 belong to other appointments (11 a completed sale, 13 a
    cancellation for a different work order).  12 is a cancellation for the
    customer under test, who deposited six units.
    """
    a = Archive()
    recs = [
        make_receipt(
            store_id="S1", seq=11, kind=SALE, workorder="WO-OTHER-11",
            payer="alice", deposit_units=4, at="2026-11-01T09:00:00Z",
        ),
        make_receipt(
            store_id="S1", seq=12, kind=CANCEL, workorder="WO-X",
            payer="bob", deposit_units=6, at="2026-11-01T10:00:00Z",
        ),
        make_receipt(
            store_id="S1", seq=13, kind=CANCEL, workorder="WO-OTHER-13",
            payer="carol", deposit_units=3, at="2026-11-01T11:00:00Z",
        ),
    ]
    a.create_batch(
        "B1", recs, committed_at="2026-11-01T12:00:00Z",
        addresses=("S1-front",),
    )
    return a


def account_x(deposit_units: int = 6) -> RefundAccount:
    return RefundAccount(
        workorder="WO-X", payer="bob", deposit_class=REVERSIBLE,
        deposit_units=deposit_units, store_id="S1",
    )


# ---------------------------------------------------------------------------
# Scenario helpers used by the acceptance runner
# ---------------------------------------------------------------------------


def reveal_hidden_sale(a: Archive, when: str) -> object:
    """Amend seq 12 from cancellation (WO-X) into a real, honoured sale."""
    return a.amend_receipt(
        "B1", 12, committed_at=when, addresses=("S1-front",),
        kind=SALE, workorder="WO-X",payer="bob", deposit_units=6,
    )


def restore_cancellation(a: Archive, when: str) -> object:
    """Restore seq 12 back to the original cancellation record."""
    return a.amend_receipt(
        "B1", 12, committed_at=when, addresses=("S1-front",),
        kind=CANCEL, workorder="WO-X", payer="bob", deposit_units=6,
    )


def add_backfill_batch(a: Archive, receipts, when: str, batch_id: str = None) -> object:
    """Add a later batch carrying piecemeal-authorised receipts.

    Used to show a cross-batch backfill closing a gap while the shop is open.
    """
    return a.create_batch(
        batch_id or f"B-backfill-{when}", receipts, committed_at=when,
        addresses=("S1-front",),
    )


def answer_after_close(teller: Teller, workorder: str) -> Optional[Decision]:
    """At closing time, report a request by its original number.

    A settled order returns its original signed result; an unresolved one
    returns the still-pending decision (queryable later).
    """
    return teller.answer_after_close(workorder)


def handover(old: Teller) -> Teller:
    """Transfer an archive shift: trusted roots, stale-index hints, open work.

    The new teller reads the same archive but inherits the *verified* trust
    state and the still-open requests, so a second-shift answer cannot silently
    downgrade to an unverified claim.
    """
    new = Teller(old.archive)
    new._trusted = {b: dict(v) for b, v in old._trusted.items()}
    new._sync_index = dict(old._sync_index)
    new._open_requests = dict(old._open_requests)
    new._answered = dict(old._answered)
    return new

