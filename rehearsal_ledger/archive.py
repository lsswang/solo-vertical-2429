"""A storefront-scoped archive with public, versioned batch commitments.

When a batch is committed the archive publishes a :class:`BatchHeader`.  The
underlying receipts stay private; a caller proves a receipt's ordered position
by requesting an inclusion proof (or a covering interval) *and* the disclosed
leaf.  The verifier never trusts the archive -- every proof is checked against
the published header root.

Commitments are immutable snapshots.  If a receipt is amended (e.g. a hidden
real sale is revealed at a sequence that used to be a cancellation) the archive
publishes a *new* header version and keeps the old snapshot readable, so a
historical proof can still be re-checked against the root it was issued under.

The archive can also *withhold* a position (simulating an unobtainable original
receipt).  Withheld positions cannot be proven; callers must route around them
and report the resulting uncovered range downstream.
"""

from typing import Dict, Iterable, List, Optional, Tuple

from .canonical import leaf_hash
from .merkle import audit_path, mth, verify_inclusion
from .model import (
    BatchHeader,
    InclusionProof,
    IntervalProof,
    Receipt,
    replace_receipt,
)


class ArchiveError(Exception):
    pass


class Archive:
    """Mutable archive store for several stores, with immutable commitments."""

    def __init__(self):
        # batch_id -> version -> ordered receipts snapshot
        self._snapshots: Dict[str, Dict[int, List[Receipt]]] = {}
        # batch_id -> version -> published header
        self._headers: Dict[str, Dict[int, BatchHeader]] = {}
        # store_id -> set of batch ids that may contain it
        self._store_batches: Dict[str, set] = {}
        # (batch_id, seq) that cannot be proven (unobtainable original receipt)
        self._withheld: set = set()

    # -- authoring -------------------------------------------------------

    def create_batch(
        self,
        batch_id: str,
        receipts: Iterable[Receipt],
        committed_at: str,
        addresses: Iterable[str],
    ) -> BatchHeader:
        if batch_id in self._snapshots:
            raise ArchiveError(f"batch {batch_id!r} already exists")
        recs = list(receipts)
        _assert_ordered_and_unique(recs)
        for r in recs:
            self._store_batches.setdefault(r.store_id, set()).add(batch_id)
        return self._publish(batch_id, recs, committed_at, addresses)

    def amend_receipt(self, batch_id: str, seq: int, committed_at: str,
                      addresses: Iterable[str], **changes) -> BatchHeader:
        """Replace one receipt and publish a new (higher) header version.

        Used when a previously hidden real sale is revealed at a sequence that
        used to be a cancellation.  Old versions remain readable so historical
        proofs stay checkable, but only the latest version is the truthful root
        going forward.
        """
        recs = list(self._latest_receipts(batch_id))
        for i, r in enumerate(recs):
            if r.seq == seq:
                recs[i] = replace_receipt(r, **changes)
                break
        else:
            raise ArchiveError(f"seq {seq} not in batch {batch_id!r}")
        self._withheld.discard((batch_id, seq))
        return self._publish(batch_id, recs, committed_at, addresses)

    def _publish(self, batch_id: str, recs: List[Receipt],
                 committed_at, addresses) -> BatchHeader:
        existing = self._headers.get(batch_id)
        version = (max(existing) + 1) if existing else 1
        leaves = [leaf_hash(r.as_record()) for r in recs]
        header = BatchHeader(
            batch_id=batch_id,
            seq_start=recs[0].seq,
            seq_end=recs[-1].seq,
            root=mth(leaves),
            tree_size=len(recs),
            committed_at=committed_at,
            addresses=tuple(addresses),
            version=version,
        )
        self._snapshots.setdefault(batch_id, {})[version] = list(recs)
        self._headers.setdefault(batch_id, {})[version] = header
        return header

    # -- withholding -----------------------------------------------------

    def withhold(self, batch_id: str, seq: int) -> None:
        """Make a position impossible to prove (unobtainable original)."""
        self._index_of_seq(batch_id, seq)  # must exist
        self._withheld.add((batch_id, seq))

    # -- reading / proving ----------------------------------------------

    def headers(self, batch_id: str) -> List[BatchHeader]:
        return [self._headers[batch_id][v] for v in sorted(self._headers[batch_id])]

    def latest_header(self, batch_id: str) -> BatchHeader:
        return self.headers(batch_id)[-1]

    def header(self, batch_id: str, version: int) -> BatchHeader:
        try:
            return self._headers[batch_id][version]
        except KeyError:
            raise ArchiveError(f"no version {version} for {batch_id!r}")

    def batches_for_store(self, store_id: str) -> List[str]:
        return sorted(self._store_batches.get(store_id, set()))

    def receipts(self, batch_id: str) -> List[Receipt]:
        return list(self._latest_receipts(batch_id))

    def _latest_receipts(self, batch_id: str) -> List[Receipt]:
        try:
            snaps = self._snapshots[batch_id]
        except KeyError:
            raise ArchiveError(f"unknown batch {batch_id!r}")
        return snaps[max(snaps)]

    def _receipts_at(self, batch_id: str, version: int) -> List[Receipt]:
        try:
            return self._snapshots[batch_id][version]
        except KeyError:
            raise ArchiveError(f"no version {version} for {batch_id!r}")

    def width(self, batch_id: str) -> int:
        return len(self._latest_receipts(batch_id))

    def seq_span(self, batch_id: str) -> Tuple[int, int]:
        recs = self._latest_receipts(batch_id)
        return recs[0].seq, recs[-1].seq

    def _index_of_seq(self, batch_id: str, seq: int, version: Optional[int] = None) -> int:
        recs = self._latest_receipts(batch_id) if version is None \
            else self._receipts_at(batch_id, version)
        for i, r in enumerate(recs):
            if r.seq == seq:
                return i
        raise ArchiveError(f"seq {seq} not archived in {batch_id!r}")

    def prove(self, batch_id: str, seq: int, version: Optional[int] = None) -> InclusionProof:
        """Prove the receipt at `seq` against a header version (latest default)."""
        if (batch_id, seq) in self._withheld:
            raise ArchiveError(f"receipt at seq {seq} of {batch_id!r} is unobtainable")
        ver = version if version is not None else max(self._headers[batch_id])
        recs = self._receipts_at(batch_id, ver)
        leaves = [leaf_hash(r.as_record()) for r in recs]
        idx = self._index_of_seq(batch_id, seq, ver)
        header = self.header(batch_id, ver)
        path = audit_path(leaves, idx)
        assert header.root == mth(leaves)
        return InclusionProof(
            batch_id=batch_id,
            root=header.root,
            version=ver,
            index=idx,
            tree_size=len(leaves),
            leaf_hash=leaves[idx],
            path=tuple(path),
            receipt=recs[idx],
        )

    def withheld_positions(self, batch_id: str, lo: int, hi: int) -> List[int]:
        """Sequences in [lo, hi] that this archive cannot prove."""
        return [s for s in range(lo, hi + 1)
                if (batch_id, s) in self._withheld]

    def provable_segments(self, batch_id: str, lo: int, hi: int,
                          version: Optional[int] = None) -> List[Tuple[int, int]]:
        """Split [lo, hi] into maximal runs that can be proven (no withhold)."""
        ver = version if version is not None else max(self._headers[batch_id])
        recs = self._receipts_at(batch_id, ver)
        present = {r.seq for r in recs}
        segs: List[Tuple[int, int]] = []
        run_start = None
        for seq in range(lo, hi + 1):
            ok = seq in present and (batch_id, seq) not in self._withheld
            if ok and run_start is None:
                run_start = seq
            elif not ok and run_start is not None:
                segs.append((run_start, seq - 1))
                run_start = None
        if run_start is not None:
            segs.append((run_start, hi))
        return segs

    def prove_interval(self, batch_id: str, lo: int, hi: int,
                       version: Optional[int] = None) -> IntervalProof:
        """Prove every position between seq `lo` and `hi` inclusive.

        Materialises a proof for every covered sequence, so the caller can
        inspect the full contents -- that is what lets the cabinet say "these
        are all the records, and X is not among them" rather than "not found".
        """
        ver = version if version is not None else max(self._headers[batch_id])
        recs = self._receipts_at(batch_id, ver)
        lo_i = self._index_of_seq(batch_id, lo, ver)
        hi_i = self._index_of_seq(batch_id, hi, ver)
        if lo_i > hi_i:
            raise ArchiveError("lo must not be after hi")
        proofs = tuple(self.prove(batch_id, recs[i].seq, ver) for i in range(lo_i, hi_i + 1))
        return IntervalProof(
            batch_id=batch_id, version=ver, lo=lo, hi=hi, ends=proofs,
        )


def _assert_ordered_and_unique(recs: List[Receipt]) -> None:
    if not recs:
        raise ArchiveError("a batch needs at least one receipt")
    seqs = [r.seq for r in recs]
    if seqs != sorted(seqs):
        raise ArchiveError("receipts must be archived in ascending seq order")
    if len(set(seqs)) != len(seqs):
        raise ArchiveError("duplicate seq within a batch")


def verify_proof(proof: InclusionProof, header: Optional[BatchHeader] = None) -> bool:
    """Check an inclusion proof against a trusted header root.

    If `header` is None the proof is checked against the root it carries, which
    only proves self-consistency; callers that care must supply the
    independently obtained header.
    """
    root = header.root if header else proof.root
    version = header.version if header else proof.version
    tree_size = header.tree_size if header else proof.tree_size
    if version != proof.version:
        return False
    # Re-derive the leaf from the disclosed receipt: a proof for a different
    # record will fail.
    if leaf_hash(proof.receipt.as_record()) != proof.leaf_hash:
        return False
    return verify_inclusion(root, proof.index, tree_size, proof.leaf_hash, proof.path)


def verify_interval(interval: IntervalProof,
                    header: Optional[BatchHeader] = None) -> bool:
    """Check that an interval is internally consistent and contiguous."""
    if not interval.ends:
        return False
    seqs = interval.positions()
    if seqs[0] != interval.lo or seqs[-1] != interval.hi:
        return False
    if seqs != list(range(interval.lo, interval.hi + 1)):
        return False
    return all(verify_proof(p, header) for p in interval.ends)
