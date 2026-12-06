"""Deterministic serialisation and hash primitives.

Every record, header and receipt in this drill is hashed over a canonical
JSON encoding, so two verifiers that see the same object derive the same
bytes and therefore the same hashes.
"""

import hashlib
import json

# RFC 6962 domain-separation prefixes.  Leaves and interior nodes are hashed
# with different prefixes so a leaf can never be confused with an interior
# node (second-preimage hardening).
LEAF_PREFIX = b"\x00"
NODE_PREFIX = b"\x01"


def canonical_bytes(obj):
    """Stable, unambiguous JSON bytes (sorted keys, no whitespace)."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


# The empty Merkle tree hash, per RFC 6962.
EMPTY_ROOT = sha256_hex(b"")


def leaf_hash(record):
    """Hash a single record (a dict) into a Merkle leaf."""
    return sha256_hex(LEAF_PREFIX + canonical_bytes(record))


def node_hash(left_hex, right_hex):
    """Hash two child hashes into an interior node."""
    return sha256_hex(NODE_PREFIX + bytes.fromhex(left_hex) + bytes.fromhex(right_hex))
