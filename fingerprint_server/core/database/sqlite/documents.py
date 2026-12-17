"""Lossless storage for SQLite submission documents."""

import base64
import binascii
import hashlib
import json
import logging
import sqlite3
import struct
import zlib
from contextlib import AbstractContextManager
from typing import Protocol

import zstandard
from audio_fingerprint import MAX_DOCUMENT_BYTES

from fingerprint_server.core.database.sqlite.dictionary_documents import (
    MAGIC as DICTIONARY_MAGIC,
)
from fingerprint_server.core.database.sqlite.dictionary_documents import (
    DocumentHashCache,
    compress_dictionary_document,
    generation,
    restore_dictionary_document,
)

LOGGER = logging.getLogger(__name__)
ZSTD_MAGIC = b"FPZ1"
ZSTD_HEADER = struct.Struct(">4sII32s")

DOCUMENT_GUARDS = (
    """CREATE TRIGGER IF NOT EXISTS submission_document_insert_guard
    BEFORE INSERT ON submissions
    WHEN (NEW.document_compressed IS NULL) != (NEW.document_bytes IS NULL)
      OR (NEW.document_compressed IS NULL) != (NEW.document_chars IS NULL)
    BEGIN SELECT RAISE(ABORT,'inconsistent compressed submission'); END""",
    """CREATE TRIGGER IF NOT EXISTS submission_document_update_guard
    BEFORE UPDATE OF document,document_compressed,document_bytes,document_chars ON submissions
    WHEN (NEW.document_compressed IS NULL) != (NEW.document_bytes IS NULL)
      OR (NEW.document_compressed IS NULL) != (NEW.document_chars IS NULL)
      OR (OLD.document_compressed IS NOT NULL AND NEW.document_compressed IS OLD.document_compressed
          AND (NEW.document IS NOT OLD.document OR NEW.document_bytes IS NOT OLD.document_bytes
               OR NEW.document_chars IS NOT OLD.document_chars))
      OR (OLD.document_compressed IS NOT NULL AND NEW.document_compressed IS NULL
          AND NEW.document IS OLD.document)
    BEGIN SELECT RAISE(ABORT,'inconsistent compressed submission'); END""",
)


def validate_document_columns(db: sqlite3.Connection) -> None:
    """Reject an unrecognized compressed submission layout."""
    columns = {row[1]: row[2].upper() for row in db.execute("PRAGMA table_info(submissions)")}
    if any(
        columns.get(name) != expected
        for name, expected in (
            ("document_compressed", "BLOB"),
            ("document_bytes", "INTEGER"),
            ("document_chars", "INTEGER"),
        )
    ):
        raise RuntimeError("Unrecognized compressed submission columns")


def restore_document(
    document: str,
    compressed: bytes | None,
    size: int | None,
    *,
    db: sqlite3.Connection | None = None,
    cache: DocumentHashCache | None = None,
) -> str:
    """Return the original submission document, rejecting damaged compressed data."""
    if compressed is None:
        if size is not None:
            raise ValueError("Submission document has inconsistent compression metadata")
        return document
    if size is None or size < 0 or size > MAX_DOCUMENT_BYTES:
        raise ValueError("Submission document has invalid uncompressed size")
    try:
        if compressed.startswith(DICTIONARY_MAGIC):
            if db is None:
                raise ValueError("Dictionary document requires its source database")
            return restore_dictionary_document(db, compressed, size, cache)
        if compressed.startswith(ZSTD_MAGIC):
            if len(compressed) < ZSTD_HEADER.size:
                raise ValueError("Submission document has invalid compressed content")
            _, prefix_size, binary_size, checksum = ZSTD_HEADER.unpack_from(compressed)
            frame = compressed[ZSTD_HEADER.size :]
            frame_parameters = zstandard.get_frame_parameters(frame)
            frame_size = frame_parameters.content_size
            if (
                frame_size > size
                or frame_parameters.window_size > MAX_DOCUMENT_BYTES
                or prefix_size + binary_size > frame_size
            ):
                raise ValueError("Submission document has invalid compressed content")
            reconstructed_size = frame_size - binary_size + ((binary_size + 2) // 3) * 4
            if reconstructed_size != size:
                raise ValueError("Submission document has invalid compressed content")
            payload = zstandard.ZstdDecompressor().decompress(frame, allow_extra_data=False)
            # The stored binary avoids Base64 overhead, but callers need the original JSON bytes.
            raw = (
                payload[:prefix_size]
                + base64.b64encode(payload[prefix_size : prefix_size + binary_size])
                + payload[prefix_size + binary_size :]
                if binary_size
                else payload
            )
        else:
            decoder = zlib.decompressobj()
            raw = decoder.decompress(compressed, size + 1)
            if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                raise ValueError("Submission document has invalid compressed content")
        if len(raw) != size:
            raise ValueError("Submission document has invalid compressed content")
        # A checksum of the original also catches errors during reconstruction.
        if compressed.startswith(ZSTD_MAGIC) and hashlib.sha256(raw).digest() != checksum:
            raise ValueError("Submission document has invalid compressed content")
        return raw.decode("utf-8")
    except (zlib.error, zstandard.ZstdError, UnicodeDecodeError) as err:
        raise ValueError("Submission document has invalid compressed content") from err


def _compress_document(raw: bytes) -> bytes:
    document = json.loads(raw)
    prefix_size = binary_size = 0
    payload = raw
    if isinstance(document, dict) and document.get("fingerprints_encoding") == (
        "sha1-80-offset-delta-v1"
    ):
        fingerprints = document.get("fingerprints")
        if isinstance(fingerprints, str) and fingerprints:
            try:
                encoded = fingerprints.encode("ascii")
                packed = base64.b64decode(encoded, validate=True)
            except (UnicodeEncodeError, binascii.Error):
                LOGGER.warning(
                    "Cannot split invalid fingerprint encoding; retaining whole document"
                )
            else:
                # Only canonical, uniquely located Base64 can be rebuilt byte-for-byte.
                if base64.b64encode(packed) == encoded and raw.count(encoded) == 1:
                    prefix, suffix = raw.split(encoded, 1)
                    prefix_size, binary_size = len(prefix), len(packed)
                    payload = prefix + packed + suffix
    return ZSTD_HEADER.pack(ZSTD_MAGIC, prefix_size, binary_size, hashlib.sha256(raw).digest()) + (
        zstandard.ZstdCompressor(level=6, write_checksum=True).compress(payload)
    )


class SQLiteDocumentMixin(Protocol):
    """Compress retained documents without blocking ingestion for a full-table migration."""

    def connect(self) -> AbstractContextManager[sqlite3.Connection]: ...

    document_cache: DocumentHashCache

    def compress_next_document(self, cursor: int) -> int | None:
        """Compress one unchanged document after the cursor, or finish the current pass."""
        with self.connect() as db:
            row = db.execute(
                "SELECT rowid,id,document,document_compressed,document_bytes,document_chars,"
                "reference_id "
                "FROM submissions WHERE rowid>? AND document_optimized=0 "
                "ORDER BY rowid LIMIT 1",
                (cursor,),
            ).fetchone()
            if row is None:
                return None
            rowid, submission_id, projection, old_compressed, old_bytes, old_chars, reference = row
            try:
                document = restore_document(
                    projection, old_compressed, old_bytes, db=db, cache=self.document_cache
                )
            except (TypeError, ValueError) as err:
                LOGGER.warning("Cannot compress submission %s: %s", submission_id, err)
                return rowid
            if not isinstance(document, str):
                LOGGER.warning("Cannot compress non-text submission %s", submission_id)
                return rowid
            raw = document.encode("utf-8")
            if old_compressed is not None and old_chars != len(document):
                LOGGER.warning(
                    "Cannot compress submission %s: invalid character count", submission_id
                )
                return rowid
            if len(raw) > MAX_DOCUMENT_BYTES:
                LOGGER.warning("Cannot compress oversized submission %s", submission_id)
                return rowid
            if not db.execute("SELECT json_valid(?)", (document,)).fetchone()[0]:
                LOGGER.warning("Cannot compress invalid JSON submission %s", submission_id)
                return rowid
            if old_compressed is None:
                projection, equivalent = db.execute(
                    "SELECT projected,"
                    " json_type(original,'$.metadata') IS json_type(projected,'$.metadata')"
                    " AND json_extract(original,'$.metadata')"
                    " IS json_extract(projected,'$.metadata')"
                    " AND json_type(original,'$.windows') IS json_type(projected,'$.windows')"
                    " AND json_extract(original,'$.windows') IS json_extract(projected,'$.windows')"
                    " AND json_type(original,'$.format_id') IS json_type(projected,'$.format_id')"
                    " AND json_extract(original,'$.format_id')"
                    " IS json_extract(projected,'$.format_id')"
                    " FROM (SELECT ? AS original,json_remove(?,'$.fingerprints') AS projected)",
                    (document, document),
                ).fetchone()
                if not equivalent:
                    LOGGER.warning(
                        "Cannot compress submission %s: projection differs", submission_id
                    )
                    return rowid
            try:
                compressed = _compress_document(raw)
            except (ValueError, RecursionError) as err:
                LOGGER.warning(
                    "Cannot compress submission %s: %s", submission_id, type(err).__name__
                )
                return rowid
            if old_compressed is None and len(compressed) + len(projection.encode()) >= len(raw):
                return rowid
            if old_compressed is not None and len(compressed) >= len(old_compressed):
                compressed = old_compressed
            if (
                restore_document(projection, compressed, len(raw), db=db, cache=self.document_cache)
                != document
            ):
                raise ValueError("Submission compression failed its round-trip check")
            # Compression and dictionary reads must not hold up the SQLite writer.
            db.execute("SAVEPOINT prepare_dictionary_document")
            try:
                epoch = generation(db)
                candidate = compress_dictionary_document(db, raw, reference)
                if candidate is not None and len(candidate[0]) < len(compressed):
                    compressed = candidate[0]
                    if (
                        restore_document(
                            projection, compressed, len(raw), db=db, cache=self.document_cache
                        )
                        != document
                    ):
                        raise ValueError("Dictionary compression failed its round-trip check")
            finally:
                db.execute("RELEASE prepare_dictionary_document")
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT document,document_compressed,document_bytes,document_chars,reference_id "
                "FROM submissions WHERE rowid=? AND document_optimized=0",
                (rowid,),
            ).fetchone()
            if current is None or tuple(current) != (
                row[2],
                old_compressed,
                old_bytes,
                old_chars,
                reference,
            ):
                return rowid
            if generation(db) != epoch or (
                candidate is not None
                and db.execute(
                    "SELECT 1 FROM reference_tracks WHERE id=? AND reference_key=?",
                    (candidate[1], reference),
                ).fetchone()
                is None
            ):
                LOGGER.info(
                    "Deferring submission %s compression: dictionary changed", submission_id
                )
                return rowid
            db.execute(
                "UPDATE submissions SET document=?,document_compressed=?,document_bytes=?,"
                "document_chars=?,document_optimized=1 "
                "WHERE rowid=? AND document=? AND document_compressed IS ? "
                "AND document_bytes IS ? AND document_chars IS ? AND document_optimized=0",
                (
                    projection,
                    compressed,
                    len(raw),
                    len(document),
                    rowid,
                    document if old_compressed is None else row[2],
                    old_compressed,
                    old_bytes,
                    old_chars,
                ),
            )
            if candidate is not None and compressed.startswith(DICTIONARY_MAGIC):
                db.execute(
                    "INSERT OR REPLACE INTO submission_document_references VALUES(?,?)",
                    (submission_id, candidate[1]),
                )
            return rowid
