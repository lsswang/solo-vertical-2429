"""Domain objects for the rehearsal ledger.

Terminology (matches the drill):

* Receipt (回执)      -- one committed appointment record at a known archive
                        position.  The leaf that gets hashed into a batch root.
* BatchHeader (批头)  -- the public registration of a batch: start/end sequence,
                        the ordered receipt root, the commitment moment and the
                        valid business addresses.
* RefundAccount (退款柜账户) -- payer identity, reversible deposit class, the
                        amount already refunded and the payment receipts.
* Decision (判定)     -- what the teller is allowed to do given the evidence:
                        refund, hold (keep on the books) or pending (unresolved).

Nothing here talks to disk or to another module; these are pure values.
"""

from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

# Receipt kinds.
SALE = "sale"       # 成交 / booked appointment that was honoured
CANCEL = "cancel"   # 取消
VOID = "void"       # anything else the store committed (e.g. no-show note)

# Deposit classes.  Only a reversible deposit may be given back.
REVERSIBLE = "reversible"
NON_REVERSIBLE = "non_reversible"


@dataclass(frozen=True)
class Receipt:
    """A single committed appointment record."""

    store_id: str
    seq: int
    kind: str
    workorder: str
    payer: str
    deposit_units: int
    at: str

    def as_record(self) -> dict:
        """Canonical record used for hashing (frozen field order irrelevant)."""
        return {
            "store_id": self.store_id,
            "seq": self.seq,
            "kind": self.kind,
            "workorder": self.workorder,
            "payer": self.payer,
            "deposit_units": self.deposit_units,
            "at": self.at,
        }


@dataclass(frozen=True)
class BatchHeader:
    """The public commitment of one batch (what everyone can see)."""

    batch_id: str
    seq_start: int
    seq_end: int
    root: str
    tree_size: int
    committed_at: str
    addresses: Tuple[str, ...]
    version: int = 1

    def as_record(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "seq_start": self.seq_start,
            "seq_end": self.seq_end,
            "root": self.root,
            "tree_size": self.tree_size,
            "committed_at": self.committed_at,
            "addresses": list(self.addresses),
            "version": self.version,
        }


@dataclass(frozen=True)
class InclusionProof:
    """Proof that a receipt sits at an ordered position of a committed batch."""

    batch_id: str
    root: str
    version: int
    index: int
    tree_size: int
    leaf_hash: str
    path: Tuple[str, ...]
    receipt: Receipt

    @property
    def seq(self) -> int:
        return self.receipt.seq


@dataclass(frozen=True)
class IntervalProof:
    """A verifiable interval: every position in [lo, hi] proven by inclusion."""

    batch_id: str
    version: int
    lo: int
    hi: int
    ends: Tuple[InclusionProof, ...]  # proofs at lo and hi *and* interior ones

    def positions(self) -> List[int]:
        return [p.receipt.seq for p in self.ends]

    def receipts(self) -> List[Receipt]:
        return [p.receipt for p in self.ends]


@dataclass
class RefundAccount:
    """What the refund cabinet knows about one payer/work order."""

    workorder: str
    payer: str
    deposit_class: str
    deposit_units: int
    store_id: Optional[str] = None
    refunded_units: int = 0
    payment_receipts: List["PaymentReceipt"] = field(default_factory=list)

    def remaining(self) -> int:
        return max(0, self.deposit_units - self.refunded_units)


@dataclass(frozen=True)
class PaymentReceipt:
    """A true refund receipt issued by the cabinet."""

    workorder: str
    payer: str
    amount_units: int
    issued_at: str
    evidence: str  # short human-readable description of the basis


# Decision statuses.
REFUND = "refund"
PAID = "paid"        # already refunded; answer idempotently with original result
HOLD = "hold"        # keep on the books, do not refund (already honoured)
PENDING = "pending"  # not enough evidence yet; queryable as unresolved


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    workorder: str
    amount_units: int = 0
    basis: Optional[str] = None            # kind of evidence used
    missing: Tuple[Tuple[int, int], ...] = ()  # uncovered ranges, for pending
    payment: Optional[PaymentReceipt] = None

    @property
    def refunds(self) -> bool:
        return self.status == REFUND

def make_receipt(**kw) -> Receipt:
    return Receipt(**kw)


def replace_receipt(r: Receipt, **changes) -> Receipt:
    return replace(r, **changes)
