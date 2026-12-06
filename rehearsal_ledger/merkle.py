"""RFC 6962 style Merkle tree, inclusion proofs and verification.

The archive commits to an ordered list of receipts by publishing the Merkle
Tree Hash (MTH) of their leaf hashes.  A single receipt can then be proven to
sit at a specific ordered position without disclosing the whole batch.
"""

from .canonical import EMPTY_ROOT, node_hash


def _split(n):
    """Largest power of two strictly less than n (n > 1)."""
    k = 1
    while k * 2 < n:
        k *= 2
    return k


def mth(leaves):
    """Merkle Tree Hash over an ordered list of leaf hashes."""
    n = len(leaves)
    if n == 0:
        return EMPTY_ROOT
    if n == 1:
        return leaves[0]
    k = _split(n)
    return node_hash(mth(leaves[:k]), mth(leaves[k:]))


def audit_path(leaves, index):
    """Return the sibling hashes on the path from leaf `index` to the root."""
    n = len(leaves)
    if n <= 1:
        return []
    k = _split(n)
    if index < k:
        return audit_path(leaves[:k], index) + [mth(leaves[k:])]
    return audit_path(leaves[k:], index - k) + [mth(leaves[:k])]


def verify_inclusion(root, index, tree_size, leaf_h, path):
    """Verify that `leaf_h` sits at `index` in a tree of `tree_size` leaves."""
    if not (0 <= index < tree_size):
        return False
    if leaf_h is None:
        return False
    fn, sn = index, tree_size - 1
    r = leaf_h
    for sibling in path:
        if fn % 2 == 1 or fn == sn:
            r = node_hash(sibling, r)
            while fn % 2 == 0 and fn != 0:
                fn //= 2
                sn //= 2
        else:
            r = node_hash(r, sibling)
        fn //= 2
        sn //= 2
    return sn == 0 and r == root
