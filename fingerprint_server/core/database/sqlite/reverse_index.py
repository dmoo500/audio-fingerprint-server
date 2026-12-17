"""Checksummed, delta-coded SQLite reference-to-hash index blocks."""

from __future__ import annotations

import hashlib
import itertools
import logging
import sqlite3
import struct
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager

LOGGER = logging.getLogger(__name__)
BLOCK_VERSION = 1
BLOCK_SIZE = 384
MAX_HASH_ID = (1 << 63) - 1
DIGEST_BYTES = 8
MAX_PAYLOAD = 1 + BLOCK_SIZE * 9 + DIGEST_BYTES
_KEY = struct.Struct(">qqqq")
_PERSON = b"ma-fp-reverse"
# The reverse index lets cleanup find a reference's hashes without scanning all postings.
REFERENCE_BLOCKS_TABLE = f"""
CREATE TABLE landmark_reference_blocks (
    reference_id INTEGER NOT NULL REFERENCES reference_tracks(id),
    part INTEGER NOT NULL,
    parts INTEGER NOT NULL,
    hash_count INTEGER NOT NULL,
    payload BLOB NOT NULL,
    PRIMARY KEY(reference_id,part),
    CHECK(part>=0 AND part<parts),
    CHECK(hash_count BETWEEN 1 AND {BLOCK_SIZE}),
    CHECK(length(payload) BETWEEN hash_count+{1 + DIGEST_BYTES}
        AND hash_count*9+{1 + DIGEST_BYTES}),
    CHECK(substr(payload,1,1)=x'{BLOCK_VERSION:02x}')
) WITHOUT ROWID, STRICT
"""


class ReverseIndexError(RuntimeError):
    """A reference-to-hash block is damaged, truncated or inconsistent."""


def encode_block(reference_id: int, part: int, parts: int, hash_ids: Sequence[int]) -> bytes:
    """
    Encode one block of strictly increasing, positive hash IDs.

    :param reference_id: Internal reference ID the block belongs to.
    :param part: Zero-based block number.
    :param parts: Total number of blocks of the reference.
    :param hash_ids: Strictly increasing hash IDs, at most ``BLOCK_SIZE``.
    """
    if not 1 <= len(hash_ids) <= BLOCK_SIZE:
        raise ValueError("Invalid reverse index block size")
    raw = bytearray((BLOCK_VERSION,))
    append = raw.append
    previous = 0
    for value in hash_ids:
        delta = value - previous
        if delta <= 0 or value > MAX_HASH_ID:
            raise ValueError("Reverse index hash IDs must be positive and strictly increasing")
        previous = value
        while delta > 127:
            append((delta & 127) | 128)
            delta >>= 7
        append(delta)
    raw += _digest(reference_id, part, parts, len(hash_ids), raw)
    return bytes(raw)


def decode_block(
    reference_id: int, part: int, parts: int, hash_count: int, payload: object
) -> list[int]:
    """
    Decode and fully validate one stored block.

    :param reference_id: Internal reference ID of the stored row.
    :param part: Stored zero-based block number.
    :param parts: Stored total number of blocks.
    :param hash_count: Stored number of hash IDs in the block.
    :param payload: Stored block payload.
    """
    if (
        not isinstance(payload, bytes)
        or not 1 <= hash_count <= BLOCK_SIZE
        or not 0 <= part < parts
        or not hash_count + 1 + DIGEST_BYTES <= len(payload) <= MAX_PAYLOAD
    ):
        raise ReverseIndexError(f"Malformed reverse index block {reference_id}/{part}")
    if payload[0] != BLOCK_VERSION:
        raise ReverseIndexError(f"Unsupported reverse index block version {payload[0]}")
    body = payload[:-DIGEST_BYTES]
    if _digest(reference_id, part, parts, hash_count, body) != payload[-DIGEST_BYTES:]:
        raise ReverseIndexError(f"Reverse index block {reference_id}/{part} checksum mismatch")
    hash_ids: list[int] = []
    append = hash_ids.append
    previous = delta = shift = 0
    for byte in itertools.islice(body, 1, None):
        delta |= (byte & 127) << shift
        if byte & 128:
            shift += 7
            if shift > 56:
                raise ReverseIndexError(f"Overlong reverse index value in {reference_id}/{part}")
            continue
        if not delta or (shift and not byte):
            raise ReverseIndexError(f"Non-canonical reverse index value in {reference_id}/{part}")
        previous += delta
        append(previous)
        delta = shift = 0
    if shift or len(hash_ids) != hash_count or previous > MAX_HASH_ID:
        raise ReverseIndexError(f"Truncated reverse index block {reference_id}/{part}")
    return hash_ids


def read_reference_hash_ids(db: sqlite3.Connection, reference_id: int) -> list[int]:
    """
    Return the validated, strictly increasing hash IDs indexed for a reference.

    :param db: Connection to a schema 16 database.
    :param reference_id: Internal reference ID.
    """
    rows = db.execute(
        "SELECT reference_id,part,parts,hash_count,payload FROM landmark_reference_blocks "
        "WHERE reference_id=? ORDER BY part",
        (reference_id,),
    ).fetchall()
    return _decode_reference(reference_id, rows)


def iter_reference_pairs(db: sqlite3.Connection) -> Iterator[tuple[int, int]]:
    """Yield every validated reference/hash ID pair in primary-key order."""
    rows = db.execute(
        "SELECT reference_id,part,parts,hash_count,payload FROM landmark_reference_blocks "
        "ORDER BY reference_id,part"
    )
    for reference_id, group in itertools.groupby(rows, key=lambda row: row[0]):
        for hash_id in _decode_reference(reference_id, list(group)):
            yield reference_id, hash_id


def write_reference_hash_ids(
    db: sqlite3.Connection, reference_id: int, hash_ids: Sequence[int]
) -> None:
    """
    Replace a reference's blocks with strictly increasing hash IDs.

    :param db: Connection inside the caller's write transaction.
    :param reference_id: Internal reference ID.
    :param hash_ids: Complete, strictly increasing set of indexed hash IDs.
    """
    db.execute("DELETE FROM landmark_reference_blocks WHERE reference_id=?", (reference_id,))
    db.executemany(
        "INSERT INTO landmark_reference_blocks(reference_id,part,parts,hash_count,payload) "
        "VALUES(?,?,?,?,?)",
        _blocks(reference_id, hash_ids),
    )


def add_reference_hash_ids(db: sqlite3.Connection, pairs: Iterable[tuple[int, int]]) -> None:
    """
    Merge reference/hash ID pairs, ordered by reference and hash ID, into the index.

    :param db: Connection inside the caller's write transaction.
    :param pairs: Distinct pairs ordered by reference ID and hash ID.
    """
    for reference_id, group in itertools.groupby(pairs, key=lambda pair: pair[0]):
        incoming = [pair[1] for pair in group]
        existing = read_reference_hash_ids(db, reference_id)
        if existing:
            incoming = sorted(set(existing).union(incoming))
        write_reference_hash_ids(db, reference_id, incoming)


def build_reference_blocks(db: sqlite3.Connection, query: str) -> int:
    """
    Write blocks from a query returning distinct ``(reference_id, hash_id)`` pairs in order.

    :param db: Connection inside the caller's write transaction with an empty block table.
    :param query: Trusted SQL returning pairs ordered by reference ID and hash ID.
    """
    count = 0
    for reference_id, group in itertools.groupby(db.execute(query), key=lambda row: row[0]):
        hash_ids = [row[1] for row in group]
        count += len(hash_ids)
        db.executemany(
            "INSERT INTO landmark_reference_blocks(reference_id,part,parts,hash_count,payload) "
            "VALUES(?,?,?,?,?)",
            _blocks(reference_id, hash_ids),
        )
    return count


def rebuild_reference_blocks(db: sqlite3.Connection) -> int:
    """Rebuild every block from the landmark postings and verify the result."""
    db.execute("DELETE FROM landmark_reference_blocks")
    with _posting_pairs(db) as query:
        count = build_reference_blocks(db, query)
    verify_reference_blocks(db)
    return count


def verify_reference_blocks(db: sqlite3.Connection) -> int:
    """
    Verify all blocks against the distinct reference/hash pairs of the postings.

    :param db: Connection to a schema 16 database; expensive on large collections.
    """
    with _posting_pairs(db) as query:
        expected = db.execute(query)
        count = 0
        for pair, actual in itertools.zip_longest(expected, iter_reference_pairs(db)):
            if pair is None or actual is None or tuple(pair) != actual:
                raise ReverseIndexError("Reverse index does not match landmark postings")
            count += 1
        return count


@contextmanager
def _posting_pairs(db: sqlite3.Connection) -> Iterator[str]:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='landmark_posting_blocks'"
    ).fetchone():
        yield (
            "SELECT reference_id,hash_id FROM landmark_postings "
            "GROUP BY reference_id,hash_id ORDER BY reference_id,hash_id"
        )
        return
    if (
        not db.execute("SELECT 1 FROM landmark_posting_blocks LIMIT 1").fetchone()
        and not db.execute("SELECT 1 FROM landmark_hashes WHERE posting_parts>0 LIMIT 1").fetchone()
    ):
        yield (
            "SELECT reference_id,hash_id FROM landmark_postings "
            "GROUP BY reference_id,hash_id ORDER BY reference_id,hash_id"
        )
        return
    from fingerprint_server.core.database.sqlite.posting_blocks import iter_postings

    db.execute(
        "CREATE TEMP TABLE posting_reference_pairs(reference_id INTEGER NOT NULL,"
        "hash_id INTEGER NOT NULL,PRIMARY KEY(reference_id,hash_id)) WITHOUT ROWID"
    )
    try:
        hashes = db.execute("SELECT id,posting_parts FROM landmark_hashes ORDER BY id")
        for hash_id, parts in hashes:
            previous = None
            for reference, _offset in iter_postings(db, hash_id, parts):
                if reference != previous:
                    db.execute(
                        "INSERT INTO posting_reference_pairs VALUES(?,?)", (reference, hash_id)
                    )
                    previous = reference
        yield (
            "SELECT reference_id,hash_id FROM posting_reference_pairs ORDER BY reference_id,hash_id"
        )
    finally:
        db.execute("DROP TABLE posting_reference_pairs")


def _blocks(
    reference_id: int, hash_ids: Sequence[int]
) -> Iterator[tuple[int, int, int, int, bytes]]:
    parts = -(-len(hash_ids) // BLOCK_SIZE)
    for part in range(parts):
        chunk = hash_ids[part * BLOCK_SIZE : (part + 1) * BLOCK_SIZE]
        if part and chunk[0] <= hash_ids[part * BLOCK_SIZE - 1]:
            raise ValueError("Reverse index hash IDs must be strictly increasing")
        yield reference_id, part, parts, len(chunk), encode_block(reference_id, part, parts, chunk)


def _decode_reference(reference_id: int, rows: Sequence[Sequence[object]]) -> list[int]:
    hash_ids: list[int] = []
    if not rows:
        return hash_ids
    parts = rows[0][2]
    if not isinstance(parts, int) or len(rows) != parts:
        raise ReverseIndexError(f"Reverse index blocks of reference {reference_id} are incomplete")
    for expected, (stored_reference, part, stored_parts, hash_count, payload) in enumerate(rows):
        if (
            stored_reference != reference_id
            or part != expected
            or stored_parts != parts
            or not isinstance(hash_count, int)
            or (part != parts - 1 and hash_count != BLOCK_SIZE)
        ):
            raise ReverseIndexError(
                f"Inconsistent reverse index blocks of reference {reference_id}"
            )
        block = decode_block(reference_id, expected, parts, hash_count, payload)
        if hash_ids and block[0] <= hash_ids[-1]:
            raise ReverseIndexError(f"Unordered reverse index blocks of reference {reference_id}")
        hash_ids.extend(block)
    return hash_ids


def _digest(
    reference_id: int, part: int, parts: int, hash_count: int, body: bytes | bytearray
) -> bytes:
    digest = hashlib.blake2b(digest_size=DIGEST_BYTES, person=_PERSON)
    digest.update(_KEY.pack(reference_id, part, parts, hash_count))
    digest.update(body)
    return digest.digest()
