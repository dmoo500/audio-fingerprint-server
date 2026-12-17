"""Lossless document storage backed by SQLite's shared hash dictionary."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import sqlite3
import struct
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import numpy as np
import numpy.typing as npt
import zstandard
from audio_fingerprint import MAX_DOCUMENT_BYTES

LOGGER = logging.getLogger(__name__)
MAGIC = b"FPD1"
HEADER = struct.Struct(">4sIIIBB32s")
GENERATION_KEY = "document_dictionary_generation"
DEPENDENCIES = """
CREATE TABLE submission_document_references (
    submission_id TEXT PRIMARY KEY REFERENCES submissions(id) ON DELETE CASCADE,
    reference_id INTEGER NOT NULL REFERENCES reference_tracks(id)
) WITHOUT ROWID
"""
TRIGGERS = (
    """CREATE TRIGGER submission_document_dependency_update
    AFTER UPDATE OF document_compressed ON submissions
    WHEN NEW.document_compressed IS NOT OLD.document_compressed
    BEGIN DELETE FROM submission_document_references WHERE submission_id=NEW.id; END""",
    f"""CREATE TRIGGER document_dictionary_delete AFTER DELETE ON landmark_hashes
    BEGIN UPDATE service_state SET value=hex(randomblob(16))
    WHERE key='{GENERATION_KEY}'; END""",
    f"""CREATE TRIGGER document_dictionary_update AFTER UPDATE OF id,hash ON landmark_hashes
    BEGIN UPDATE service_state SET value=hex(randomblob(16))
    WHERE key='{GENERATION_KEY}'; END""",
)


def install_dictionary_documents(db: sqlite3.Connection) -> None:
    """Install document dependencies and cache invalidation in the caller's transaction."""
    db.execute(DEPENDENCIES)
    db.execute(
        "CREATE INDEX submission_document_reference ON submission_document_references(reference_id)"
    )
    db.execute(
        "INSERT OR IGNORE INTO service_state(key,value) VALUES(?,hex(randomblob(16)))",
        (GENERATION_KEY,),
    )
    for statement in TRIGGERS:
        db.execute(statement)


def validate_dictionary_documents(db: sqlite3.Connection) -> None:
    """Reject incomplete dictionary-backed document storage and dependencies."""
    columns = {
        row[1]: row[2].upper()
        for row in db.execute("PRAGMA table_info(submission_document_references)")
    }
    triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    if (
        columns != {"submission_id": "TEXT", "reference_id": "INTEGER"}
        or not {
            "submission_document_dependency_update",
            "document_dictionary_delete",
            "document_dictionary_update",
        }
        <= triggers
        or db.execute("SELECT 1 FROM service_state WHERE key=?", (GENERATION_KEY,)).fetchone()
        is None
    ):
        raise RuntimeError("Incomplete dictionary document storage")
    dependencies = {
        (row[2], row[3], row[4], row[6])
        for row in db.execute("PRAGMA foreign_key_list(submission_document_references)")
    }
    if (
        dependencies
        != {
            ("submissions", "submission_id", "id", "CASCADE"),
            ("reference_tracks", "reference_id", "id", "NO ACTION"),
        }
        or db.execute(
            "SELECT 1 FROM submissions s WHERE "
            "coalesce(substr(s.document_compressed,1,4)=x'46504431',0) IS NOT "
            "(EXISTS(SELECT 1 FROM submission_document_references d "
            "WHERE d.submission_id=s.id)) LIMIT 1"
        ).fetchone()
    ):
        raise RuntimeError("Invalid dictionary document dependencies")


def generation(db: sqlite3.Connection) -> str:
    """Return the identity of the current dictionary generation."""
    row = db.execute("SELECT value FROM service_state WHERE key=?", (GENERATION_KEY,)).fetchone()
    if row is None:
        raise ValueError("Missing document dictionary generation")
    return str(row[0])


def _lookup(db: sqlite3.Connection, ids: list[int]) -> dict[int, bytes]:
    result: dict[int, bytes] = {}
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        placeholders = ",".join("?" * len(batch))
        result.update(
            db.execute(f"SELECT id,hash FROM landmark_hashes WHERE id IN ({placeholders})", batch)
        )
    if len(result) != len(ids) or any(len(value) != 10 for value in result.values()):
        raise ValueError("Submission document names missing or invalid dictionary hashes")
    return result


class DocumentHashCache:
    """Bound the retained hash cache, with validating SQLite reads for misses."""

    def __init__(self, path: Path, size_mib: int = 256) -> None:
        if size_mib < 0:
            raise ValueError("Document cache size must not be negative")
        self.path = path
        self.limit_bytes = size_mib * 1024 * 1024
        self._lock = threading.Lock()
        self._generation: str | None = None
        self._entries = np.empty((0, 11), dtype=np.uint8)

    @property
    def retained_bytes(self) -> int:
        """Return the bytes retained for cached hashes and presence flags."""
        with self._lock:
            return self._entries.nbytes

    def warm(self, db: sqlite3.Connection) -> None:
        """Load the bounded dictionary before the service starts processing jobs."""
        epoch = generation(db)
        with self._lock:
            if self.limit_bytes and self._generation != epoch:
                self._load(epoch)

    def hashes(self, db: sqlite3.Connection, ids: npt.NDArray[np.uint64]) -> npt.NDArray[np.uint8]:
        """Return the hashes visible in the caller's current read snapshot."""
        epoch = generation(db)
        with self._lock:
            if self.limit_bytes and self._generation != epoch:
                self._load(epoch)
            elif (
                self.limit_bytes
                and len(ids)
                and int(ids.max()) >= len(self._entries)
                and len(self._entries) < self.limit_bytes // 11
            ):
                self._extend(epoch)
            output = np.empty((len(ids), 10), dtype=np.uint8)
            present = ids < len(self._entries)
            if self._generation == epoch and np.any(present):
                positions = np.flatnonzero(present)
                present[positions] = self._entries[ids[positions], 10] != 0
                output[present] = self._entries[ids[present], :10]
            else:
                present[:] = False
        if not np.all(present):
            unique = np.unique(ids[~present])
            mapping = _lookup(db, unique.tolist())
            table = np.frombuffer(
                b"".join(mapping[int(value)] for value in unique), dtype=np.uint8
            ).reshape(-1, 10)
            output[~present] = table[np.searchsorted(unique, ids[~present])]
        return output

    def _load(self, expected: str) -> None:
        # Never cache uncommitted inserts: a rolled-back ID can later mean a different hash.
        uri = f"file:{quote(str(self.path.resolve()))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source:
            source.execute("BEGIN")
            if generation(source) != expected:
                return
            maximum = source.execute("SELECT coalesce(max(id),0) FROM landmark_hashes").fetchone()[
                0
            ]
            capacity = min(maximum + 1, self.limit_bytes // 11)
            # Drop the old allocation before loading another generation to respect the budget.
            self._entries = np.empty((0, 11), dtype=np.uint8)
            self._generation = None
            self._entries = np.zeros((capacity, 11), dtype=np.uint8)
            self._fill(source, 1)
            self._generation = expected
            LOGGER.info("Loaded document hash cache: %s bytes", self._entries.nbytes)

    def _extend(self, expected: str) -> None:
        uri = f"file:{quote(str(self.path.resolve()))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source:
            source.execute("BEGIN")
            if generation(source) != expected:
                return
            maximum = source.execute("SELECT coalesce(max(id),0) FROM landmark_hashes").fetchone()[
                0
            ]
            old_size = len(self._entries)
            capacity = min(maximum + 1, self.limit_bytes // 11)
            if capacity <= old_size:
                return
            # Only copied lookup results escape the lock, so the owned array can grow in place.
            self._entries.resize((capacity, 11), refcheck=False)
            self._fill(source, old_size)

    def _fill(self, source: sqlite3.Connection, start: int) -> None:
        with memoryview(self._entries).cast("B") as buffer:
            for identifier, digest in source.execute(
                "SELECT id,hash FROM landmark_hashes WHERE id>=? AND id<? ORDER BY id",
                (start, len(self._entries)),
            ):
                if not isinstance(digest, bytes) or len(digest) != 10:
                    raise ValueError("Invalid document hash dictionary entry")
                buffer[identifier * 11 : (identifier + 1) * 11] = digest + b"\x01"


def _dtype(id_width: int, delta_width: int) -> np.dtype:
    if id_width not in (1, 2, 4, 8) or delta_width not in (1, 2, 4, 8):
        raise ValueError("Invalid dictionary document integer width")
    return np.dtype([("id", f"<u{id_width}"), ("delta", f"<u{delta_width}")])


def _width(value: int) -> int:
    return next(width for width in (1, 2, 4, 8) if value < 1 << (width * 8))


def compress_dictionary_document(
    db: sqlite3.Connection, raw: bytes, reference_key: str | None
) -> tuple[bytes, int] | None:
    """Compact an eligible document, retaining its exact text and reference dependency."""
    from fingerprint_server.core.database.sqlite.reverse_index import read_reference_hash_ids

    if reference_key is None:
        return None
    reference = db.execute(
        "SELECT id FROM reference_tracks WHERE reference_key=?", (reference_key,)
    ).fetchone()
    if reference is None:
        return None
    document = json.loads(raw)
    if not isinstance(document, dict) or document.get("fingerprints_encoding") != (
        "sha1-80-offset-delta-v1"
    ):
        return None
    encoded = document.get("fingerprints")
    if not isinstance(encoded, str) or not encoded:
        return None
    try:
        encoded_bytes = encoded.encode("ascii")
        binary = base64.b64decode(encoded_bytes, validate=True)
    except (UnicodeEncodeError, binascii.Error):
        return None
    if base64.b64encode(binary) != encoded_bytes or raw.count(encoded_bytes) != 1:
        return None
    hashes: list[bytes] = []
    deltas: list[int] = []
    position = 0
    while position < len(binary):
        digest = binary[position : position + 10]
        position += 10
        delta = shift = 0
        while True:
            if len(digest) != 10 or position >= len(binary) or shift > 56:
                return None
            byte = binary[position]
            position += 1
            delta |= (byte & 127) << shift
            if byte < 128:
                if shift and not byte:
                    return None
                break
            shift += 7
        hashes.append(digest)
        deltas.append(delta)
    if not hashes:
        return None
    mapping: dict[bytes, int] = {}
    unique = sorted(set(hashes))
    for start in range(0, len(unique), 500):
        batch = unique[start : start + 500]
        placeholders = ",".join("?" * len(batch))
        mapping.update(
            db.execute(f"SELECT hash,id FROM landmark_hashes WHERE hash IN ({placeholders})", batch)
        )
    # A linked reference must own every required hash before it can protect their lifetime.
    if len(mapping) != len(unique) or not set(mapping.values()).issubset(
        read_reference_hash_ids(db, reference[0])
    ):
        return None
    if min(mapping.values()) < 1 or max(mapping.values()) >= 1 << 63:
        return None
    id_width, delta_width = _width(max(mapping.values())), _width(max(deltas))
    records = np.empty(len(hashes), dtype=_dtype(id_width, delta_width))
    records["id"] = [mapping[digest] for digest in hashes]
    records["delta"] = deltas
    prefix, suffix = raw.split(encoded_bytes, 1)
    payload = prefix + suffix + records.tobytes()
    header = HEADER.pack(
        MAGIC,
        len(prefix),
        len(suffix),
        len(records),
        id_width,
        delta_width,
        hashlib.sha256(raw).digest(),
    )
    return header + zstandard.ZstdCompressor(level=6, write_checksum=True).compress(payload), (
        reference[0]
    )


def restore_dictionary_document(
    db: sqlite3.Connection,
    compressed: bytes,
    size: int,
    cache: DocumentHashCache | None = None,
) -> str:
    """Restore and validate an original document within a consistent dictionary snapshot."""
    if len(compressed) < HEADER.size:
        raise ValueError("Truncated dictionary document")
    _, prefix_size, suffix_size, count, id_width, delta_width, checksum = HEADER.unpack_from(
        compressed
    )
    dtype = _dtype(id_width, delta_width)
    frame = compressed[HEADER.size :]
    expected_size = prefix_size + suffix_size + count * dtype.itemsize
    parameters = zstandard.get_frame_parameters(frame)
    if (
        not count
        or count > size // 12
        or prefix_size + suffix_size > size
        or parameters.content_size != expected_size
        or parameters.window_size > MAX_DOCUMENT_BYTES * 2
    ):
        raise ValueError("Invalid dictionary document dimensions")
    payload = zstandard.ZstdDecompressor().decompress(frame, allow_extra_data=False)
    records = np.frombuffer(payload[prefix_size + suffix_size :], dtype=dtype)
    ids = records["id"].astype(np.uint64)
    deltas = records["delta"].astype(np.uint64)
    if np.any(ids == 0) or np.any(ids >= 1 << 63) or np.any(deltas >= 1 << 63):
        raise ValueError("Invalid dictionary document values")
    db.execute("SAVEPOINT restore_dictionary_document")
    try:
        if cache is not None:
            hashes = cache.hashes(db, ids)
        else:
            unique = np.unique(ids)
            mapping = _lookup(db, unique.tolist())
            table = np.frombuffer(
                b"".join(mapping[int(value)] for value in unique), dtype=np.uint8
            ).reshape(-1, 10)
            hashes = table[np.searchsorted(unique, ids)]
    finally:
        db.execute("RELEASE restore_dictionary_document")
    # Rebuild all original offset deltas; no time positions or hashes are discarded.
    groups = max(1, (int(deltas.max()).bit_length() + 6) // 7)
    output = np.empty((count, 10 + groups), dtype=np.uint8)
    output[:, :10] = hashes
    mask = np.zeros(output.shape, dtype=np.bool_)
    mask[:, :11] = True
    for index in range(groups):
        remaining = deltas >> (7 * index)
        output[:, 10 + index] = (remaining & 127) | np.where(remaining >= 128, 128, 0).astype(
            np.uint64
        )
        if index:
            mask[:, 10 + index] = (deltas >> (7 * index)) != 0
    raw = (
        payload[:prefix_size]
        + base64.b64encode(output[mask].tobytes())
        + payload[prefix_size : prefix_size + suffix_size]
    )
    if len(raw) != size or hashlib.sha256(raw).digest() != checksum:
        raise ValueError("Dictionary document checksum or size mismatch")
    return raw.decode("utf-8")


def materialize_reference_documents(db: sqlite3.Connection, reference_id: int) -> None:
    """Make dependent documents self-contained before removing a reference's hashes."""
    from fingerprint_server.core.database.sqlite.documents import _compress_document

    count = 0
    while row := db.execute(
        "SELECT s.id,s.document_compressed,s.document_bytes "
        "FROM submission_document_references d JOIN submissions s ON s.id=d.submission_id "
        "WHERE d.reference_id=? LIMIT 1",
        (reference_id,),
    ).fetchone():
        identifier, compressed, size = row
        raw = restore_dictionary_document(db, compressed, size).encode()
        standalone = _compress_document(raw)
        db.execute(
            "UPDATE submissions SET document_compressed=?,document_optimized=0 WHERE id=?",
            (standalone, identifier),
        )
        count += 1
    if count:
        LOGGER.info("Made %s retained documents independent of reference %s", count, reference_id)


def migrate_dictionary_documents(db: sqlite3.Connection) -> None:
    """Verify every retained document while converting eligible storage atomically."""
    from fingerprint_server.core.database.sqlite.documents import (
        restore_document,
    )

    install_dictionary_documents(db)
    converted = checked = 0
    rows = db.execute(
        "SELECT id,document,document_compressed,document_bytes,document_chars,reference_id "
        "FROM submissions ORDER BY rowid"
    )
    for identifier, projection, old, size, chars, reference_key in rows:
        document = restore_document(projection, old, size, db=db)
        raw = document.encode()
        if old is not None and chars != len(document):
            raise ValueError("Invalid retained submission character count")
        if len(raw) > MAX_DOCUMENT_BYTES:
            LOGGER.warning("Retaining oversized submission during migration: %s", identifier)
            checked += 1
            continue
        if not db.execute("SELECT json_valid(?)", (document,)).fetchone()[0]:
            LOGGER.warning("Retaining invalid JSON submission during migration: %s", identifier)
            checked += 1
            continue
        candidate = compress_dictionary_document(db, raw, reference_key)
        # Legacy/unlinked documents stay self-contained; they cannot borrow a reference's hashes.
        if candidate is None:
            checked += 1
            continue
        compressed = candidate[0]
        if old is not None and len(compressed) >= len(old):
            compressed = old
        projected = (
            db.execute("SELECT json_remove(?,'$.fingerprints')", (document,)).fetchone()[0]
            if old is None
            else projection
        )
        if old is None and len(compressed) + len(projected.encode()) >= len(raw):
            checked += 1
            continue
        if restore_document(projection, compressed, len(raw), db=db) != document:
            raise ValueError("Dictionary migration round-trip mismatch")
        projection = projected
        db.execute(
            "UPDATE submissions SET document=?,document_compressed=?,document_bytes=?,"
            "document_chars=?,document_optimized=1 WHERE id=?",
            (projection, compressed, len(raw), len(document), identifier),
        )
        if compressed.startswith(MAGIC):
            assert candidate is not None
            db.execute(
                "INSERT INTO submission_document_references VALUES(?,?)",
                (identifier, candidate[1]),
            )
            converted += 1
        checked += 1
        if checked % 100 == 0:
            LOGGER.info(
                "Verified %s submission documents; %s dictionary-backed", checked, converted
            )
    LOGGER.info("Verified all %s documents; %s dictionary-backed", checked, converted)
