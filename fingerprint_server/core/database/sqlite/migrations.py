"""Transactional SQLite upgrades independent of API and fingerprint format versions."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import UUID

from audio_fingerprint.codec import encode_document

from fingerprint_server.core.database.codes import SubmissionState
from fingerprint_server.core.database.sqlite.dictionary_documents import (
    install_dictionary_documents,
    migrate_dictionary_documents,
    validate_dictionary_documents,
)
from fingerprint_server.core.database.sqlite.documents import (
    DOCUMENT_GUARDS,
    validate_document_columns,
)
from fingerprint_server.core.database.sqlite.landmarks import (
    LANDMARK_SCHEMA,
    migrate_reference_blocks,
    migrate_reference_hashes,
    validate_landmark_dictionary,
)
from fingerprint_server.core.database.sqlite.landmarks import (
    migrate_binary_landmarks as _migrate_binary_landmarks,
)
from fingerprint_server.core.database.sqlite.landmarks import (
    migrate_landmark_dictionary as _migrate_landmark_dictionary,
)
from fingerprint_server.core.database.sqlite.metadata import FIELDS, install_projection
from fingerprint_server.core.database.sqlite.posting_blocks import migrate_posting_blocks
from fingerprint_server.core.database.sqlite.submission_migration import _migrate_submission_codes
from fingerprint_server.core.schemas import decode_submission, metadata_complete
from fingerprint_server.core.settings import MUSICBRAINZ_CACHE_TTL_DAYS

LOGGER = logging.getLogger(__name__)
DB_SCHEMA_VERSION = 18
METADATA_VERIFICATION_VERSION = 1

SCHEMA = f"""
CREATE TABLE submissions (
    id TEXT PRIMARY KEY, document TEXT NOT NULL, state INTEGER NOT NULL, state_raw TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
    error TEXT, reference_id TEXT, created_at REAL NOT NULL,
    pending_rechecks INTEGER NOT NULL DEFAULT 0, pending_due_at REAL NOT NULL DEFAULT 0,
    pending_check INTEGER NOT NULL DEFAULT 0,
    enqueued_at REAL NOT NULL DEFAULT 0,
    background_kind INTEGER NOT NULL DEFAULT 0,
    document_compressed BLOB, document_bytes INTEGER, document_chars INTEGER,
    document_optimized INTEGER NOT NULL DEFAULT 0 CHECK(document_optimized IN (0,1))
);
CREATE INDEX submissions_pending ON submissions(state, retry_at, created_at);
CREATE INDEX submissions_pending_due ON submissions(state, pending_due_at, created_at);
CREATE INDEX submissions_fifo ON submissions(state,enqueued_at);
CREATE TABLE reference_tracks (
    id INTEGER PRIMARY KEY, reference_key TEXT NOT NULL UNIQUE,
    metadata TEXT NOT NULL, created_at REAL NOT NULL,
    publication_ready INTEGER NOT NULL DEFAULT 0,
    verification_version INTEGER NOT NULL DEFAULT 0,
    recording_key TEXT
);
CREATE INDEX references_ready ON reference_tracks(publication_ready,id);
CREATE INDEX references_recording ON reference_tracks(recording_key,id);
{LANDMARK_SCHEMA}
CREATE TABLE enrichment_cache (
    isrc TEXT PRIMARY KEY, document TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE service_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

LEGACY_COLUMNS = {
    "submissions": {
        "id",
        "document",
        "state",
        "attempts",
        "retry_at",
        "error",
        "reference_id",
        "created_at",
    },
    "reference_tracks": {"id", "metadata", "created_at"},
    "landmarks": {"hash", "reference_id", "offset"},
    "enrichment_cache": {"isrc", "document", "expires_at"},
}


def initialize_database(db: sqlite3.Connection, path: Path, *, create_backup: bool = True) -> None:
    """
    Upgrade a recognized database before the service starts.

    :param db: Connection with foreign keys enabled and no active transaction.
    :param path: Database path used for a pre-upgrade SQLite backup.
    :param create_backup: Create a backup before upgrading an existing database.
    """
    version = db.execute("PRAGMA user_version").fetchone()[0]
    empty = _validate_schema(db, version)
    if not empty and version < DB_SCHEMA_VERSION:
        if create_backup:
            backup_path = path.with_name(f"{path.name}.pre-v{version}-{time.time_ns()}.bak")
            os.close(os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            try:
                with closing(sqlite3.connect(backup_path)) as backup:
                    db.backup(backup)
            except sqlite3.Error:
                backup_path.unlink()
                raise
            LOGGER.warning("Backing up fingerprint database before upgrade: %s", backup_path)
        else:
            LOGGER.warning("Upgrading fingerprint database without a backup: %s", path)
        LOGGER.info("Upgrading fingerprint DB schema from %s to %s", version, DB_SCHEMA_VERSION)

    db.execute("PRAGMA journal_mode=WAL")
    foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
    if not empty and version < 10:
        db.execute("PRAGMA foreign_keys=OFF")
    previous_cache_size = None
    try:
        if not empty and version < DB_SCHEMA_VERSION:
            cache_size = db.execute("PRAGMA cache_size").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            cache_bytes = -cache_size * 1024 if cache_size < 0 else cache_size * page_size
            if cache_bytes < 64 * 1024 * 1024:
                db.execute("PRAGMA cache_size=-65536")
                previous_cache_size = cache_size
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        empty = _validate_schema(db, version)
        if empty:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
            install_projection(db)
            install_dictionary_documents(db)
            db.execute(f"PRAGMA user_version={DB_SCHEMA_VERSION}")
        else:
            if version < 1:
                _migrate_publication_gate(db)
                db.execute("PRAGMA user_version=1")
            if version < 2:
                _migrate_binary_landmarks(db)
                db.execute("PRAGMA user_version=2")
            if version < 3:
                _migrate_compact_documents(db)
                db.execute("PRAGMA user_version=3")
            if version < 4:
                db.execute(
                    "ALTER TABLE reference_tracks ADD COLUMN verification_version "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("CREATE TABLE service_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.execute("PRAGMA user_version=4")
            if version < 5:
                _migrate_pending_housekeeping(db)
                db.execute("PRAGMA user_version=5")
            if version < 6:
                _migrate_queue_order(db)
                db.execute("PRAGMA user_version=6")
            if version < 7:
                _migrate_logical_recordings(db)
                db.execute("PRAGMA user_version=7")
            if version < 8:
                db.execute(
                    "CREATE INDEX IF NOT EXISTS landmarks_reference ON landmarks(reference_id)"
                )
                db.execute("PRAGMA user_version=8")
            if version < 9:
                db.execute("PRAGMA user_version=9")
            if version < 10:
                _migrate_submission_codes(db)
                db.execute("PRAGMA user_version=10")
            if version < 11:
                _migrate_landmark_dictionary(db)
                db.execute("PRAGMA user_version=11")
            if version < 12:
                db.execute("ALTER TABLE submissions ADD COLUMN document_compressed BLOB")
                db.execute("ALTER TABLE submissions ADD COLUMN document_bytes INTEGER")
                db.execute("ALTER TABLE submissions ADD COLUMN document_chars INTEGER")
                db.execute("PRAGMA user_version=12")
            if version < 13:
                migrate_reference_hashes(db)
                db.execute("PRAGMA user_version=13")
            if version < 14:
                db.execute(
                    "ALTER TABLE submissions ADD COLUMN document_optimized "
                    "INTEGER NOT NULL DEFAULT 0 CHECK(document_optimized IN (0,1))"
                )
                db.execute("PRAGMA user_version=14")
            if version < 15:
                db.execute("PRAGMA user_version=15")
            if version < 16:
                migrate_reference_blocks(db)
                db.execute("PRAGMA user_version=16")
            if version < 17:
                migrate_posting_blocks(db)
                db.execute("UPDATE submissions SET document_optimized=0 WHERE document_optimized=1")
                db.execute("PRAGMA user_version=17")
            if version < 18:
                migrate_dictionary_documents(db)
                db.execute("PRAGMA user_version=18")
        if empty or version < 12:
            for statement in DOCUMENT_GUARDS:
                db.execute(statement)
        if empty or version < DB_SCHEMA_VERSION:
            cache_size = db.execute("PRAGMA cache_size").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            cache_bytes = -cache_size * 1024 if cache_size < 0 else cache_size * page_size
            if cache_bytes < 64 * 1024 * 1024 and previous_cache_size is None:
                db.execute("PRAGMA cache_size=-65536")
                previous_cache_size = cache_size
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError("Fingerprint database contains orphaned landmark references")
        db.execute(
            "UPDATE submissions SET "
            "state=CASE WHEN pending_check=1 AND background_kind=0 "
            f"THEN {SubmissionState.PENDING_METADATA.value} "
            f"ELSE {SubmissionState.QUEUED.value} END "
            f",state_raw=NULL WHERE state={SubmissionState.PROCESSING.value}"
        )
        db.commit()
    except BaseException:
        db.rollback()
        LOGGER.exception("Fingerprint database upgrade failed; original data retained: %s", path)
        raise
    finally:
        if previous_cache_size is not None:
            db.execute(f"PRAGMA cache_size={previous_cache_size}")
        if foreign_keys:
            db.execute("PRAGMA foreign_keys=ON")


def _validate_schema(db: sqlite3.Connection, version: int) -> bool:
    if version < 0 or version > DB_SCHEMA_VERSION:
        raise RuntimeError(
            f"Unsupported fingerprint DB schema version {version}; "
            f"this server supports up to {DB_SCHEMA_VERSION}. "
            "Use a compatible server or restore a pre-upgrade backup."
        )
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not tables and version == 0:
        return True
    expected_tables = set(LEGACY_COLUMNS)
    if version >= 11:
        expected_tables.remove("landmarks")
        expected_tables.update({"landmark_hashes", "landmark_postings"})
    if 13 <= version < 16:
        expected_tables.add("landmark_reference_hashes")
    if version >= 16:
        expected_tables.add("landmark_reference_blocks")
    if version >= 17:
        expected_tables.add("landmark_posting_blocks")
    if version >= 18:
        expected_tables.add("submission_document_references")
    if "artwork_requests" in tables:
        expected_tables.add("artwork_requests")
    expected_tables.update(
        tables
        & {
            "musicbrainz_reviews",
            "admin_hourly_metrics",
            "recognition_metrics",
            "recognition_identity_metrics",
            "submission_metadata",
            "application_key_schema",
            "application_keys",
        }
    )
    if bool("application_key_schema" in tables) != bool("application_keys" in tables):
        raise RuntimeError("Incomplete application key registry; refusing to migrate")
    if version >= 4:
        expected_tables.add("service_state")
    if version >= 9:
        expected_tables.add("submission_metadata")
    if tables != expected_tables:
        raise RuntimeError("Unrecognized fingerprint database tables; refusing to migrate")
    projection_fields = set(FIELDS) if version >= 10 else set(FIELDS) - {"state_raw"}
    if "submission_metadata" in tables:
        projection_columns = {
            row[1] for row in db.execute("PRAGMA table_info(submission_metadata)")
        }
        if version < 10 and "state_raw" in projection_columns:
            projection_fields.add("state_raw")
        if projection_columns != {"id", "metadata", *projection_fields}:
            raise RuntimeError("Unrecognized submission metadata projection")
    if version >= 10:
        for table in ("submissions", "submission_metadata"):
            types = {row[1]: row[2].upper() for row in db.execute(f"PRAGMA table_info({table})")}
            if types.get("state") != "INTEGER":
                raise RuntimeError(f"Unrecognized compact state column in {table}")
    if version >= 12:
        validate_document_columns(db)
    if version >= 14:
        types = {row[1]: row[2].upper() for row in db.execute("PRAGMA table_info(submissions)")}
        if types.get("document_optimized") != "INTEGER":
            raise RuntimeError("Unrecognized document optimization column")
    if version >= 18:
        validate_dictionary_documents(db)
    if version >= 9:
        triggers = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='submissions'"
            )
        }
        if (
            not {
                "submission_metadata_insert",
                "submission_metadata_update",
                "submission_metadata_fields",
                "submission_metadata_delete",
            }
            <= triggers
        ):
            raise RuntimeError("Incomplete submission metadata projection triggers")
        if (
            version >= 12
            and not {
                "submission_document_insert_guard",
                "submission_document_update_guard",
            }
            <= triggers
        ):
            raise RuntimeError("Incomplete compressed submission guards")
    for table, legacy in LEGACY_COLUMNS.items():
        if table == "landmarks" and version >= 11:
            continue
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        expected = legacy.copy()
        if table == "reference_tracks":
            if version >= 1 or "publication_ready" in columns:
                expected.add("publication_ready")
            if version >= 2:
                expected.add("reference_key")
            if version >= 4:
                expected.add("verification_version")
            if version >= 7:
                expected.add("recording_key")
        if table == "submissions" and version >= 5:
            expected.update({"pending_rechecks", "pending_due_at", "pending_check"})
        if table == "submissions" and version >= 6:
            expected.update({"enqueued_at", "background_kind"})
        if table == "submissions" and (version >= 10 or "state_raw" in columns):
            expected.add("state_raw")
        if table == "submissions" and version >= 12:
            expected.update({"document_compressed", "document_bytes", "document_chars"})
        if table == "submissions" and version >= 14:
            expected.add("document_optimized")
        if columns != expected:
            raise RuntimeError(
                f"Unrecognized fingerprint database columns in {table}; refusing to migrate"
            )
    if version >= 4 and {row[1] for row in db.execute("PRAGMA table_info(service_state)")} != {
        "key",
        "value",
    }:
        raise RuntimeError("Unrecognized fingerprint database columns in service_state")
    reference_columns = {
        row[1]: row[2].upper() for row in db.execute("PRAGMA table_info(reference_tracks)")
    }
    if version >= 11:
        validate_landmark_dictionary(
            db,
            reverse_layout="index" if version < 13 else "rows" if version < 16 else "blocks",
            posting_blocks=version >= 17,
        )
        landmark_columns = {"hash": "BLOB", "reference_id": "INTEGER"}
    else:
        landmark_columns = {
            row[1]: row[2].upper() for row in db.execute("PRAGMA table_info(landmarks)")
        }
    compact = version >= 2
    if (
        reference_columns["id"] != ("INTEGER" if compact else "TEXT")
        or landmark_columns["hash"] != ("BLOB" if compact else "TEXT")
        or landmark_columns["reference_id"] != ("INTEGER" if compact else "TEXT")
    ):
        raise RuntimeError("Unrecognized fingerprint database column types; refusing to migrate")
    if compact:
        table = "landmark_postings" if version >= 11 else "landmarks"
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()[0]
        if "WITHOUT ROWID" not in sql.upper():
            raise RuntimeError("Unrecognized fingerprint landmark layout; refusing to migrate")
    return False


def _migrate_queue_order(db: sqlite3.Connection) -> None:
    columns = {row[1] for row in db.execute("PRAGMA table_info(submissions)")}
    if "enqueued_at" not in columns:
        db.execute("ALTER TABLE submissions ADD COLUMN enqueued_at REAL NOT NULL DEFAULT 0")
    if "background_kind" not in columns:
        db.execute("ALTER TABLE submissions ADD COLUMN background_kind INTEGER NOT NULL DEFAULT 0")
    db.execute(
        "UPDATE submissions SET enqueued_at=coalesce(created_at,0),"
        "background_kind=CASE WHEN pending_check=1 THEN 1 "
        "WHEN reference_id IS NOT NULL THEN 2 ELSE 0 END "
        "WHERE state IN ('queued','processing')"
    )
    db.execute("CREATE INDEX IF NOT EXISTS submissions_fifo ON submissions(state,enqueued_at)")


def _migrate_logical_recordings(db: sqlite3.Connection) -> None:
    """Associate only references with current, verified MusicBrainz recording IDs."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(reference_tracks)")}
    if "recording_key" not in columns:
        db.execute("ALTER TABLE reference_tracks ADD COLUMN recording_key TEXT")
    for row in db.execute(
        "SELECT id,metadata FROM reference_tracks WHERE verification_version=?",
        (METADATA_VERIFICATION_VERSION,),
    ).fetchall():
        try:
            metadata = json.loads(row["metadata"])
            mbid = metadata.get("recording_mbid") if isinstance(metadata, dict) else None
            if not isinstance(mbid, str):
                raise ValueError("recording identifier missing")
            recording_key = UUID(mbid).hex
        except (AttributeError, TypeError, ValueError, UnicodeError, RecursionError):
            LOGGER.warning(
                "Skipping logical recording migration for reference %s with invalid verified "
                "metadata",
                row["id"],
            )
            continue
        db.execute(
            "UPDATE reference_tracks SET recording_key=? WHERE id=?",
            (recording_key, row["id"]),
        )
    db.execute(
        "CREATE INDEX IF NOT EXISTS references_recording ON reference_tracks(recording_key,id)"
    )


def _migrate_pending_housekeeping(db: sqlite3.Connection) -> None:
    """Add durable pending-check state without deleting or immediately retrying old rows."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(submissions)")}
    if "pending_rechecks" not in columns:
        db.execute("ALTER TABLE submissions ADD COLUMN pending_rechecks INTEGER NOT NULL DEFAULT 0")
    if "pending_due_at" not in columns:
        db.execute("ALTER TABLE submissions ADD COLUMN pending_due_at REAL NOT NULL DEFAULT 0")
    if "pending_check" not in columns:
        db.execute("ALTER TABLE submissions ADD COLUMN pending_check INTEGER NOT NULL DEFAULT 0")
    db.execute(
        "UPDATE submissions SET pending_rechecks=0,pending_due_at=? WHERE state='pending_metadata'",
        (time.time() + MUSICBRAINZ_CACHE_TTL_DAYS * 86400,),
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS submissions_pending_due "
        "ON submissions(state,pending_due_at,created_at)"
    )


def _migrate_publication_gate(db: sqlite3.Connection) -> None:
    columns = {row[1] for row in db.execute("PRAGMA table_info(reference_tracks)")}
    if "publication_ready" not in columns:
        db.execute(
            "ALTER TABLE reference_tracks ADD COLUMN publication_ready INTEGER NOT NULL DEFAULT 0"
        )
    for row in db.execute(
        "SELECT id,metadata FROM reference_tracks WHERE publication_ready=0"
    ).fetchall():
        try:
            complete = metadata_complete(json.loads(row[1]))
        except (TypeError, ValueError, UnicodeError):
            complete = False
        if complete:
            db.execute("UPDATE reference_tracks SET publication_ready=1 WHERE id=?", (row[0],))
    db.execute(
        "UPDATE submissions SET state='pending_metadata',error='Incomplete metadata' "
        "WHERE state='processed' AND reference_id IN "
        "(SELECT id FROM reference_tracks WHERE publication_ready=0)"
    )


def _migrate_compact_documents(db: sqlite3.Connection) -> None:
    for row in db.execute("SELECT id,document FROM submissions"):
        try:
            document = json.loads(row[1])
            decode_submission(row[1])
            compact = encode_document(document)
            encoded = json.dumps(compact, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, UnicodeError) as err:
            LOGGER.warning(
                "Retaining unconvertible fingerprint submission %s: %s", row[0], type(err).__name__
            )
            continue
        db.execute("UPDATE submissions SET document=? WHERE id=?", (encoded, row[0]))
