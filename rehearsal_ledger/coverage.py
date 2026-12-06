"""Verified coverage over a contiguous stretch of archive positions.

A store's absence at some sequence can only be argued from a *contiguous,
verified* interval of the global archive: if every position between `lo` and
`hi` has been proven against a trusted root, then no hidden receipt for the
store can be sitting in a gap.  Two shortcuts are explicitly rejected:

* a sequence gap inside the public commitment is an uncovered range, and
* another store's receipt at an adjacent position does not stand in for this
  store's own record.

A :class:`Coverage` therefore records the global seq -> receipt map for every
proven position, and the refund logic filters by store afterwards.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import IntervalProof, Receipt
from .archive import verify_interval


class CoverageError(Exception):
    pass


@dataclass
class Coverage:
    store_id: str
    lo: int
    hi: int
    receipts: Dict[int, Receipt] = field(default_factory=dict)
    origins: Dict[int, Tuple[str, int]] = field(default_factory=dict)  # seq -> (batch, ver)

    def is_contiguous(self) -> bool:
        return all(seq in self.receipts for seq in range(self.lo, self.hi + 1))

    def missing_ranges(self, window_lo: int, window_hi: int) -> List[Tuple[int, int]]:
        """Ranges inside the requested window that have no proven receipt."""
        missing: List[Tuple[int, int]] = []
        run_start: Optional[int] = None
        for seq in range(window_lo, window_hi + 1):
            if seq not in self.receipts:
                if run_start is None:
                    run_start = seq
            else:
                if run_start is not None:
                    missing.append((run_start, seq - 1))
                    run_start = None
        if run_start is not None:
            missing.append((run_start, window_hi))
        return missing

    def store_receipts(self) -> List[Receipt]:
        return [r for _, r in sorted(self.receipts.items())
                if r.store_id == self.store_id]

    def find_workorder(self, workorder: str) -> List[Receipt]:
        return [r for _, r in sorted(self.receipts.items())
                if r.workorder == workorder and r.store_id == self.store_id]


def assemble_coverage(
    store_id: str,
    window_lo: int,
    window_hi: int,
    intervals: List[IntervalProof],
    trusted_roots,
) -> Coverage:
    """Merge verified interval proofs into one coverage object.

    `trusted_roots` is a mapping batch_id -> trusted header (or a callable
    returning one).  Every interval must verify against the trusted root, and
    overlapping intervals must agree on the receipt at each position.
    """
    cov = Coverage(store_id=store_id, lo=window_lo, hi=window_hi)
    for interval in intervals:
        header = _resolve_root(trusted_roots, interval.batch_id, interval.version)
        if header is None:
            raise CoverageError(
                f"no trusted root for batch {interval.batch_id!r} v{interval.version}"
            )
        if not verify_interval(interval, header):
            raise CoverageError(
                f"interval {interval.batch_id!r} [{interval.lo},{interval.hi}] "
                "does not verify against the trusted root"
            )
        for proof in interval.ends:
            seq = proof.receipt.seq
            if seq < window_lo or seq > window_hi:
                continue
            prev = cov.receipts.get(seq)
            if prev is not None and prev.as_record() != proof.receipt.as_record():
                raise CoverageError(f"conflicting receipts at seq {seq}")
            cov.receipts[seq] = proof.receipt
            cov.origins[seq] = (interval.batch_id, interval.version)
    return cov


def _resolve_root(trusted_roots, batch_id, version):
    roots = trusted_roots.get(batch_id) if hasattr(trusted_roots, "get") else None
    if roots is None:
        return None
    if isinstance(roots, dict):
        return roots.get(version)
    # a single header object or list of headers
    if isinstance(roots, (list, tuple)):
        for h in roots:
            if h.version == version:
                return h
        return None
    return roots if getattr(roots, "version", None) == version else None
