"""Lossless storage for SQLite submission documents."""

import logging
import sqlite3
import zlib
from contextlib import AbstractContextManager
from typing import Protocol

from audio_fingerprint import MAX_DOCUMENT_BYTES

LOGGER = logging.getLogger(__name__)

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


def restore_document(document: str, compressed: bytes | None, size: int | None) -> str:
    """Return the original submission document, rejecting damaged compressed data."""
    if compressed is None:
        if size is not None:
            raise ValueError("Submission document has inconsistent compression metadata")
        return document
    if size is None or size < 0 or size > MAX_DOCUMENT_BYTES:
        raise ValueError("Submission document has invalid uncompressed size")
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(compressed, size + 1)
        if len(raw) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError("Submission document has invalid compressed content")
        return raw.decode("utf-8")
    except (zlib.error, UnicodeDecodeError) as err:
        raise ValueError("Submission document has invalid compressed content") from err


class SQLiteDocumentMixin(Protocol):
    """Compress retained documents without blocking ingestion for a full-table migration."""

    def connect(self) -> AbstractContextManager[sqlite3.Connection]: ...

    def compress_next_document(self, cursor: int) -> int | None:
        """Compress one unchanged document after the cursor, or finish the current pass."""
        with self.connect() as db:
            row = db.execute(
                "SELECT rowid,id,document FROM submissions "
                "WHERE rowid>? AND document_compressed IS NULL ORDER BY rowid LIMIT 1",
                (cursor,),
            ).fetchone()
            if row is None:
                return None
            rowid, submission_id, document = row
            if not isinstance(document, str):
                LOGGER.warning("Cannot compress non-text submission %s", submission_id)
                return rowid
            raw = document.encode("utf-8")
            if len(raw) > MAX_DOCUMENT_BYTES:
                LOGGER.warning("Cannot compress oversized submission %s", submission_id)
                return rowid
            if not db.execute("SELECT json_valid(?)", (document,)).fetchone()[0]:
                LOGGER.warning("Cannot compress invalid JSON submission %s", submission_id)
                return rowid
            projection, equivalent = db.execute(
                "SELECT projected,"
                " json_type(original,'$.metadata') IS json_type(projected,'$.metadata')"
                " AND json_extract(original,'$.metadata') IS json_extract(projected,'$.metadata')"
                " AND json_type(original,'$.windows') IS json_type(projected,'$.windows')"
                " AND json_extract(original,'$.windows') IS json_extract(projected,'$.windows')"
                " AND json_type(original,'$.format_id') IS json_type(projected,'$.format_id')"
                " AND json_extract(original,'$.format_id') IS json_extract(projected,'$.format_id')"
                " FROM (SELECT ? AS original,json_remove(?,'$.fingerprints') AS projected)",
                (document, document),
            ).fetchone()
            if not equivalent:
                LOGGER.warning("Cannot compress submission %s: projection differs", submission_id)
                return rowid
            compressed = zlib.compress(raw)
            if len(compressed) + len(projection.encode("utf-8")) >= len(raw):
                return rowid
            if restore_document(projection, compressed, len(raw)) != document:
                raise ValueError("Submission compression failed its round-trip check")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE submissions SET document=?,document_compressed=?,document_bytes=?,"
                "document_chars=? WHERE rowid=? AND document=? AND document_compressed IS NULL",
                (projection, compressed, len(raw), len(document), rowid, document),
            )
            return rowid
