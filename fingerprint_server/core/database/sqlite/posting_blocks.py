"""Checksummed delta-coded blocks of SQLite landmark postings."""

from __future__ import annotations

import hashlib
import heapq
import itertools
import logging
import sqlite3
import struct
import time
from collections.abc import Iterable, Iterator, Sequence

BLOCK_SIZE = 256
COMPACTION_BUDGET_SECONDS = 0.02
BLOCK_VERSION = 1
DIGEST_BYTES = 8
MAX_INTEGER = (1 << 63) - 1
_BLOCK_KEY = struct.Struct(">qqqq")
LOGGER = logging.getLogger(__name__)

POSTING_BUFFER_TABLE = """
CREATE TABLE landmark_postings (
    hash_id INTEGER NOT NULL REFERENCES landmark_hashes(id),
    reference_id INTEGER NOT NULL REFERENCES reference_tracks(id),
    offset INTEGER NOT NULL, PRIMARY KEY(hash_id, reference_id, offset)
) WITHOUT ROWID
"""
# Checksummed blocks keep postings compact and detect damage before matching.
POSTING_BLOCKS_TABLE = f"""
CREATE TABLE landmark_posting_blocks (
    hash_id INTEGER NOT NULL REFERENCES landmark_hashes(id),
    part INTEGER NOT NULL,
    parts INTEGER NOT NULL,
    posting_count INTEGER NOT NULL,
    payload BLOB NOT NULL,
    PRIMARY KEY(hash_id,part),
    CHECK(part>=0 AND part<parts),
    CHECK(posting_count BETWEEN 1 AND {BLOCK_SIZE}),
    CHECK(length(payload) BETWEEN 1+2*posting_count+{DIGEST_BYTES}
        AND 1+18*posting_count+{DIGEST_BYTES}),
    CHECK(substr(payload,1,1)=x'{BLOCK_VERSION:02x}')
) WITHOUT ROWID, STRICT
"""

# Keep the legacy read-only view usable with standard SQLite, without loading an extension.
_BYTE = (
    "((instr('0123456789ABCDEF',substr(hex(substr(d.payload,d.pos,1)),1,1))-1)*16"
    "+instr('0123456789ABCDEF',substr(hex(substr(d.payload,d.pos,1)),2,1))-1)"
)
_VALUE = f"(d.acc|(({_BYTE}&127)<<d.shift))"
_DONE = f"({_BYTE}<128)"
LANDMARKS_VIEW = f"""
CREATE VIEW landmarks AS
WITH RECURSIVE d(hash_id,part,payload,pos,acc,shift,reference,offset,field,emit) AS (
    SELECT hash_id,part,payload,2,0,0,0,0,0,0 FROM landmark_posting_blocks
    UNION ALL
    SELECT d.hash_id,d.part,d.payload,d.pos+1,
        CASE WHEN {_DONE} THEN 0 ELSE {_VALUE} END,
        CASE WHEN {_DONE} THEN 0 ELSE d.shift+7 END,
        CASE WHEN {_DONE} AND d.field=0 THEN d.reference+{_VALUE} ELSE d.reference END,
        CASE WHEN {_DONE} AND d.field=0 AND {_VALUE}!=0 THEN 0
             WHEN {_DONE} AND d.field=1 THEN d.offset+{_VALUE} ELSE d.offset END,
        CASE WHEN {_DONE} THEN 1-d.field ELSE d.field END,
        CASE WHEN {_DONE} AND d.field=1 THEN 1 ELSE 0 END
    FROM d WHERE d.pos<=length(d.payload)-{DIGEST_BYTES}
)
SELECT h.hash,d.reference AS reference_id,d.offset
FROM d CROSS JOIN landmark_hashes h ON h.id=d.hash_id WHERE d.emit=1
UNION ALL
SELECT h.hash,p.reference_id,p.offset
FROM landmark_hashes h CROSS JOIN landmark_postings p ON p.hash_id=h.id
"""


class PostingBlockError(RuntimeError):
    """A posting block is damaged, incomplete or inconsistent."""


def encode_block(hash_id: int, part: int, parts: int, postings: Sequence[tuple[int, int]]) -> bytes:
    """
    Encode an ordered block of distinct reference and offset pairs.

    :param hash_id: Internal hash ID the block belongs to.
    :param part: Zero-based block number.
    :param parts: Total number of blocks for this hash.
    :param postings: Ordered pairs, at most ``BLOCK_SIZE``.
    """
    if not 0 < hash_id <= MAX_INTEGER or not 0 <= part < parts <= MAX_INTEGER:
        raise ValueError("Invalid posting block key")
    if not 1 <= len(postings) <= BLOCK_SIZE:
        raise ValueError("Invalid posting block size")
    data = bytearray((BLOCK_VERSION,))
    reference = offset = 0
    for next_reference, next_offset in postings:
        if (
            not 0 < next_reference <= MAX_INTEGER
            or not 0 <= next_offset <= MAX_INTEGER
            or (next_reference, next_offset) <= (reference, offset)
        ):
            raise ValueError("Posting pairs must be positive, distinct and ordered")
        for value in (
            next_reference - reference,
            next_offset - (offset if next_reference == reference else 0),
        ):
            while value >= 128:
                data.append((value & 127) | 128)
                value >>= 7
            data.append(value)
        reference, offset = next_reference, next_offset
    data.extend(_digest(hash_id, part, parts, len(postings), data))
    return bytes(data)


def decode_block(
    hash_id: int, part: int, parts: int, count: int, payload: object
) -> list[tuple[int, int]]:
    """
    Decode and validate a block, including its identity and checksum.

    :param hash_id: Internal hash ID.
    :param part: Zero-based block number.
    :param parts: Total number of blocks for the hash.
    :param count: Number of stored pairs.
    :param payload: Versioned, checksummed block payload.
    """
    if (
        not 0 < hash_id <= MAX_INTEGER
        or not 0 <= part < parts <= MAX_INTEGER
        or not 1 <= count <= BLOCK_SIZE
        or not isinstance(payload, bytes)
        or not 1 + 2 * count + DIGEST_BYTES <= len(payload) <= 1 + 18 * count + DIGEST_BYTES
        or payload[0] != BLOCK_VERSION
    ):
        raise PostingBlockError(f"Malformed posting block {hash_id}/{part}")
    body = payload[:-DIGEST_BYTES]
    if _digest(hash_id, part, parts, count, body) != payload[-DIGEST_BYTES:]:
        raise PostingBlockError(f"Posting block {hash_id}/{part} checksum mismatch")
    numbers: list[int] = []
    number = shift = 0
    for byte in itertools.islice(body, 1, None):
        number |= (byte & 127) << shift
        if byte & 128:
            shift += 7
            if shift > 56:
                raise PostingBlockError(f"Overlong value in posting block {hash_id}/{part}")
        else:
            if number > MAX_INTEGER or (shift and not byte):
                raise PostingBlockError(f"Invalid value in posting block {hash_id}/{part}")
            numbers.append(number)
            number = shift = 0
    if shift or len(numbers) != count * 2:
        raise PostingBlockError(f"Truncated posting block {hash_id}/{part}")
    result: list[tuple[int, int]] = []
    reference = offset = 0
    for reference_delta, offset_delta in zip(numbers[::2], numbers[1::2], strict=True):
        next_reference = reference + reference_delta
        next_offset = offset_delta + (offset if reference_delta == 0 else 0)
        if (
            not 0 < next_reference <= MAX_INTEGER
            or next_offset > MAX_INTEGER
            or (next_reference, next_offset) <= (reference, offset)
        ):
            raise PostingBlockError(f"Invalid pair in posting block {hash_id}/{part}")
        result.append((next_reference, next_offset))
        reference, offset = next_reference, next_offset
    return result


def iter_blocks(
    db: sqlite3.Connection, hash_id: int, expected_parts: int
) -> Iterator[tuple[int, int]]:
    """Yield every validated posting in a hash's complete block set."""
    rows = db.execute(
        "SELECT part,parts,posting_count,payload FROM landmark_posting_blocks "
        "WHERE hash_id=? ORDER BY part",
        (hash_id,),
    )
    previous: tuple[int, int] | None = None
    found = 0
    for index, (part, parts, count, payload) in enumerate(rows):
        if part != index or parts != expected_parts:
            raise PostingBlockError(f"Incomplete posting blocks for hash {hash_id}")
        decoded = decode_block(hash_id, part, parts, count, payload)
        if previous is not None and decoded[0] <= previous:
            raise PostingBlockError(f"Unordered posting blocks for hash {hash_id}")
        yield from decoded
        previous = decoded[-1]
        found += 1
    if found != expected_parts:
        raise PostingBlockError(f"Incomplete posting blocks for hash {hash_id}")


def read_blocks(db: sqlite3.Connection, hash_id: int, expected_parts: int) -> list[tuple[int, int]]:
    """Read all validated posting blocks for a hash in posting order."""
    return list(iter_blocks(db, hash_id, expected_parts))


def write_blocks(db: sqlite3.Connection, hash_id: int, postings: Sequence[tuple[int, int]]) -> None:
    """Replace one hash's complete block set in the caller's transaction."""
    parts = (len(postings) + BLOCK_SIZE - 1) // BLOCK_SIZE
    db.execute("DELETE FROM landmark_posting_blocks WHERE hash_id=?", (hash_id,))
    db.executemany(
        "INSERT INTO landmark_posting_blocks(hash_id,part,parts,posting_count,payload) "
        "VALUES(?,?,?,?,?)",
        (
            (
                hash_id,
                part,
                parts,
                len(chunk),
                encode_block(hash_id, part, parts, chunk),
            )
            for part in range(parts)
            if (chunk := postings[part * BLOCK_SIZE : (part + 1) * BLOCK_SIZE])
        ),
    )
    updated = db.execute("UPDATE landmark_hashes SET posting_parts=? WHERE id=?", (parts, hash_id))
    if updated.rowcount != 1:
        raise PostingBlockError(f"Missing landmark hash {hash_id}")


def merge_postings(
    blocks: Iterable[tuple[int, int]], buffered: Iterable[tuple[int, int]]
) -> Iterator[tuple[int, int]]:
    """Merge distinct ordered posting streams, rejecting duplicates."""
    previous: tuple[int, int] | None = None
    for pair in heapq.merge(blocks, buffered):
        if previous is not None and pair <= previous:
            raise PostingBlockError("Duplicate or unordered posting pair")
        yield pair
        previous = pair


def iter_postings(
    db: sqlite3.Connection, hash_id: int, expected_parts: int
) -> Iterator[tuple[int, int]]:
    """Yield the validated union of a hash's blocks and write buffer."""
    buffered = (
        (row[0], row[1])
        for row in db.execute(
            "SELECT reference_id,offset FROM landmark_postings WHERE hash_id=? "
            "ORDER BY reference_id,offset",
            (hash_id,),
        )
    )
    yield from merge_postings(iter_blocks(db, hash_id, expected_parts), buffered)


def compact_postings(db: sqlite3.Connection, limit: int = 128) -> int:
    """Merge a bounded number of buffered hashes in the caller's write transaction."""
    deadline = time.monotonic() + COMPACTION_BUDGET_SECONDS
    hashes = db.execute(
        "SELECT hash_id FROM landmark_postings GROUP BY hash_id ORDER BY hash_id LIMIT ?",
        (limit,),
    ).fetchall()
    compacted = 0
    for (hash_id,) in hashes:
        row = db.execute(
            "SELECT posting_parts FROM landmark_hashes WHERE id=?", (hash_id,)
        ).fetchone()
        if row is None:
            raise PostingBlockError(f"Missing landmark hash {hash_id}")
        parts = row[0]
        pairs = list(iter_postings(db, hash_id, parts))
        write_blocks(db, hash_id, pairs)
        db.execute("DELETE FROM landmark_postings WHERE hash_id=?", (hash_id,))
        compacted += 1
        if time.monotonic() >= deadline:
            break
    return compacted


def iter_all_landmarks(db: sqlite3.Connection) -> Iterator[tuple[bytes, int, int]]:
    """Yield all validated landmarks ordered by fingerprint, reference and offset."""
    hashes = db.execute("SELECT id,hash,posting_parts FROM landmark_hashes ORDER BY hash")
    for hash_id, fingerprint, parts in hashes:
        for reference_id, offset in iter_postings(db, hash_id, parts):
            yield fingerprint, reference_id, offset


def migrate_posting_blocks(db: sqlite3.Connection) -> None:
    """Convert and verify all historical postings inside the caller's transaction."""
    LOGGER.info("Checking the SQLite landmark posting foreign keys")
    if db.execute("PRAGMA foreign_key_check(landmark_postings)").fetchone() is not None:
        raise PostingBlockError("Landmark postings contain orphaned references or hashes")
    LOGGER.info("Building checksummed SQLite landmark posting blocks")
    db.execute(
        "ALTER TABLE landmark_hashes ADD COLUMN posting_parts "
        "INTEGER NOT NULL DEFAULT 0 CHECK(posting_parts>=0)"
    )
    db.execute(POSTING_BLOCKS_TABLE)
    rows = db.execute(
        "SELECT hash_id,reference_id,offset FROM landmark_postings "
        "ORDER BY hash_id,reference_id,offset"
    )
    total = 0
    hashes = 0
    for hash_id, group in itertools.groupby(rows, key=lambda row: row[0]):
        pairs = [(row[1], row[2]) for row in group]
        write_blocks(db, hash_id, pairs)
        parts = (len(pairs) + BLOCK_SIZE - 1) // BLOCK_SIZE
        if read_blocks(db, hash_id, parts) != pairs:
            raise PostingBlockError(f"Posting block conversion mismatch for hash {hash_id}")
        total += len(pairs)
        hashes += 1
        if hashes % 1_000_000 == 0:
            LOGGER.info("Verified %s hashes and %s postings", hashes, total)
    if db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] != total:
        raise PostingBlockError("Posting block conversion count mismatch")
    db.execute("DROP VIEW landmarks")
    db.execute("DROP TABLE landmark_postings")
    db.execute(POSTING_BUFFER_TABLE)
    db.execute(LANDMARKS_VIEW)
    LOGGER.info("Verified %s postings across %s converted hashes", total, hashes)


def _digest(hash_id: int, part: int, parts: int, count: int, payload: bytes | bytearray) -> bytes:
    digest = hashlib.blake2b(digest_size=DIGEST_BYTES, person=b"fp-posting-v1")
    digest.update(_BLOCK_KEY.pack(hash_id, part, parts, count))
    digest.update(payload)
    return digest.digest()
