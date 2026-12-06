"""Index station: classify quote samples and publish a versioned reference price.

The maintenance-service index is built from *quote samples* (报名价).  A sample
is never accepted as one undifferentiated number: the station classifies it by
how far it has progressed through the ledger, and only the classes that still
count are allowed into the reference price.

Sample classes
--------------
``received``       (已收)     a lawfully effective *original revenue
                              recognition* -- the service was really taken and
                              booked.  Counts.
``pending_actual`` (待实收)   an actually-listed quote / commitment that has
                              **not** been fulfilled yet.  The initial report
                              may carry these; they count until they exit.
``exited``         (退出)     the deposit was given back (or the listing was
                              withdrawn).  Does **not** count.

A *refund receipt* (退款回条) is exit evidence for an existing sample.  It is
**never** booked as a new ``received`` sample: a next-day refund slip proves a
deposit came back, not that a new service was sold.  The station enforces this
structurally -- ``settle_refund`` only flips a sample to ``exited``; it can
never create a received one.

Versioned reference
-------------------
Every published price is a :class:`ReferencePrice` carrying its version, the
*sample scope* it was computed from, and its effective interval.  References
are immutable: a later update produces a new version, and a historical trade
can still be read back against the exact scope in force when it executed.

Two conventions are available, matching the association's two allowed paths:

* ``FREEZE``     -- keep the day-open uniform benchmark committed until close;
                  a revision is published for the *next* day.
* ``NEW_PERIOD`` -- open a new index period with the updated price and use it
                  at the *next* clearing.

The update window is explicit: ``open_update_window`` / ``close_update_window``
gate whether a late material may still change *today's* period.  Outside the
window the station refuses to mutate the current reference and points the
caller at a next-day revision instead.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# Sample classes.
RECEIVED = "received"            # 已收
PENDING_ACTUAL = "pending_actual"  # 待实收
EXITED = "exited"                # 退出

# Material states around a cancellation.
CANCEL_INTENT = "cancel_intent"    # 取消意向 -- late material, not yet an exit
SETTLED_REFUND = "settled_refund"  # 已结退款 -- a real, settled refund

# Benchmark conventions.
FREEZE = "freeze_until_close"   # 维持日初承诺的统一基准直到当日收市
NEW_PERIOD = "new_period"       # 开新指数期，下一次清盘采用更新价


class IndexError(Exception):
    pass


@dataclass
class QuoteSample:
    """One quote sample and the class it currently belongs to."""

    sample_id: str
    seller: str
    price_units: int
    units: int
    status: str
    workorder: str = ""          # ties a sample to a cancel/refund record
    listed_at: str = ""          # 实际挂牌 time
    received_at: Optional[str] = None
    exited_at: Optional[str] = None

    def counts(self) -> bool:
        return self.status in (RECEIVED, PENDING_ACTUAL)


@dataclass(frozen=True)
class ReferencePrice:
    """An immutable, versioned reference price."""

    version: int
    price_units: int
    sample_ids: Tuple[str, ...]
    sample_snapshot: Tuple[Tuple[str, str, int, int], ...]  # (id, status, price, units)
    effective_from: str
    effective_to: Optional[str]
    committed_at: str
    policy: str
    note: str = ""

    def covers(self, when: str) -> bool:
        """Lexicographic ISO-timestamp interval check."""
        if when < self.effective_from:
            return False
        return self.effective_to is None or when <= self.effective_to


@dataclass
class _RefundMemo:
    """The index station's copy of a settled refund receipt."""

    workorder: str
    sample_id: str
    payer: str
    amount_units: int
    settled_at: str
    evidence: str = ""


class IndexStation:
    """Hold quote samples, classify them, and publish versioned references."""

    def __init__(self, policy: str = NEW_PERIOD):
        self.policy = policy
        self._samples: Dict[str, QuoteSample] = {}
        self._refs: List[ReferencePrice] = []
        self._intents: Dict[str, str] = {}          # sample_id -> cancel_intent at
        self._refunds: List[_RefundMemo] = []
        self._update_window_open = False
        self._received_units_at_last: int = 0

    # -- listing / recognition ------------------------------------------

    def list_quote(self, sample_id: str, seller: str, price_units: int,
                   units: int, at: str, *, workorder: str = "") -> QuoteSample:
        """Record an actual listing (实际挂牌) as a not-yet-fulfilled sample."""
        if sample_id in self._samples:
            raise IndexError(f"sample {sample_id!r} already exists")
        s = QuoteSample(
            sample_id=sample_id, seller=seller, price_units=price_units,
            units=units, status=PENDING_ACTUAL, workorder=workorder, listed_at=at,
        )
        self._samples[sample_id] = s
        return s

    def recognize_revenue(self, sample_id: str, seller: str, price_units: int,
                          units: int, at: str, *, workorder: str = "") -> QuoteSample:
        """Record a lawfully effective original revenue recognition (已收)."""
        if sample_id in self._samples:
            raise IndexError(f"sample {sample_id!r} already exists")
        s = QuoteSample(
            sample_id=sample_id, seller=seller, price_units=price_units,
            units=units, status=RECEIVED, workorder=workorder,
            listed_at=at, received_at=at,
        )
        self._samples[sample_id] = s
        return s

    # -- cancellation intent / settled refund ---------------------------

    def record_cancel_intent(self, sample_id: str, at: str) -> None:
        """A late material arrives as a *cancellation intent* -- not yet an exit.

        The sample keeps counting; this only records that a cancellation is in
        the air.  It becomes an exit only once the refund is *settled*.
        """
        self._require(sample_id)
        self._intents[sample_id] = at

    def settle_refund(self, refund: "_RefundLike", at: str) -> QuoteSample:
        """Settle a real refund receipt against its sample (退出).

        The sample is marked ``exited`` -- it stops counting toward the
        reference.  A refund slip is exit evidence only; it is never turned
        into a new ``received`` sample.
        """
        if not self._update_window_open:
            raise IndexError(
                "update window is closed; a late refund may not change today's "
                "period -- publish a next-day revision instead"
            )
        sample = self._find_for_refund(refund)
        if sample.status == EXITED:
            raise IndexError(f"sample {sample.sample_id!r} already exited")
        sample.status = EXITED
        sample.exited_at = at
        self._intents.pop(sample.sample_id, None)
        memo = _RefundMemo(
            workorder=getattr(refund, "workorder", ""),
            sample_id=sample.sample_id,
            payer=getattr(refund, "payer", ""),
            amount_units=getattr(refund, "amount_units", 0),
            settled_at=at,
            evidence=getattr(refund, "evidence", ""),
        )
        self._refunds.append(memo)
        return sample

    def _find_for_refund(self, refund) -> QuoteSample:
        wo = getattr(refund, "workorder", "")
        sid = getattr(refund, "sample_id", None)
        if sid is not None:
            self._require(sid)
            return self._samples[sid]
        for s in self._samples.values():
            if s.workorder and s.workorder == wo and s.status != EXITED:
                return s
        raise IndexError(f"no live sample matches refund for workorder {wo!r}")

    # -- update window ---------------------------------------------------

    def open_update_window(self) -> None:
        self._update_window_open = True

    def close_update_window(self) -> None:
        self._update_window_open = False

    @property
    def update_window_open(self) -> bool:
        return self._update_window_open

    # -- reference computation ------------------------------------------

    def active_samples(self) -> List[QuoteSample]:
        return [s for s in self._samples.values() if s.counts()]

    def received_samples(self) -> List[QuoteSample]:
        return [s for s in self._samples.values() if s.status == RECEIVED]

    def received_units(self) -> int:
        return sum(s.units for s in self.received_samples())

    def compute_price(self) -> int:
        active = self.active_samples()
        total_units = sum(s.units for s in active)
        if total_units <= 0:
            raise IndexError("no countable samples; cannot form a reference")
        value = sum(s.price_units * s.units for s in active)
        # Weighted average, rounded half up, deterministic integer units.
        return (value + total_units // 2) // total_units

    def commit(self, *, committed_at: str, effective_from: str,
               effective_to: Optional[str] = None,
               policy: Optional[str] = None, note: str = "") -> ReferencePrice:
        """Publish the next immutable reference version from active samples."""
        policy = policy or self.policy
        active = sorted(self.active_samples(), key=lambda s: s.sample_id)
        price = self.compute_price()
        version = (self._refs[-1].version + 1) if self._refs else 1
        ref = ReferencePrice(
            version=version,
            price_units=price,
            sample_ids=tuple(s.sample_id for s in active),
            sample_snapshot=tuple(
                (s.sample_id, s.status, s.price_units, s.units) for s in active
            ),
            effective_from=effective_from,
            effective_to=effective_to,
            committed_at=committed_at,
            policy=policy,
            note=note,
        )
        self._refs.append(ref)
        self._received_units_at_last = self.received_units()
        return ref

    def carry_forward(self, *, committed_at: str, effective_from: str,
                      effective_to: Optional[str] = None,
                      policy: Optional[str] = None, note: str = "",
                      keep_version: int = 1) -> ReferencePrice:
        """Freeze: keep a commitment's price/scope, extend its interval.

        Used by the ``FREEZE`` convention to hold the day-open uniform
        benchmark in force until close (or, with a raised ``effective_from``,
        to register a next-day revision that itself reuses the same scope).
        The retained samples are re-snapshotted from the current state so the
        audit trail stays honest about what is still in force; the *price* is
        taken from ``keep_version`` untouched.
        """
        policy = policy or self.policy
        kept = self.reference(keep_version)
        held_ids = tuple(sid for sid in kept.sample_ids if sid in self._samples)
        version = (self._refs[-1].version + 1) if self._refs else 1
        ref = ReferencePrice(
            version=version,
            price_units=kept.price_units,
            sample_ids=held_ids,
            sample_snapshot=tuple(
                (sid, self._samples[sid].status,
                 self._samples[sid].price_units, self._samples[sid].units)
                for sid in held_ids
            ),
            effective_from=effective_from,
            effective_to=effective_to,
            committed_at=committed_at,
            policy=policy,
            note=note,
        )
        self._refs.append(ref)
        return ref

    # -- lookup ----------------------------------------------------------
    def references(self) -> List[ReferencePrice]:
        return list(self._refs)

    def reference(self, version: int) -> ReferencePrice:
        for r in self._refs:
            if r.version == version:
                return r
        raise IndexError(f"no reference version {version}")

    def latest_reference(self) -> ReferencePrice:
        if not self._refs:
            raise IndexError("no reference published yet")
        return self._refs[-1]

    def effective_reference(self, when: str) -> ReferencePrice:
        """The version whose effective interval contains `when` (latest wins)."""
        candidates = [r for r in self._refs if r.covers(when)]
        if not candidates:
            raise IndexError(f"no reference is in force at {when!r}")
        return candidates[-1]

    def sample(self, sample_id: str) -> QuoteSample:
        self._require(sample_id)
        return self._samples[sample_id]

    def samples_for_reference(self, version: int) -> List[QuoteSample]:
        """Current-state view of the samples named by a reference version."""
        ref = self.reference(version)
        return [self._samples[sid] for sid in ref.sample_ids if sid in self._samples]

    def _require(self, sample_id: str) -> None:
        if sample_id not in self._samples:
            raise IndexError(f"unknown sample {sample_id!r}")


class _RefundLike:
    """Structural stand-in for an external refund receipt type."""

    sample_id: Optional[str] = None
    workorder: str = ""
    payer: str = ""
    amount_units: int = 0
    evidence: str = ""
