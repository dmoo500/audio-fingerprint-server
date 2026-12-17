"""Durable SQLite queue and atomic, indexed recognition references."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import ValidationError as ValidationError

from fingerprint_server.core.database.codes import (
    SUBMISSION_ERRORS,
    SubmissionState,
    decode_submission_state,
)
from fingerprint_server.core.database.logic import QueryTooBroadError as QueryTooBroadError
from fingerprint_server.core.database.logic import (
    RetainedMetadataConflict as RetainedMetadataConflict,
)
from fingerprint_server.core.database.logic import (
    coverage_statistics,
    full_coverage,
    has_identifier,
    rank_matches,
    resolve_availability,
)
from fingerprint_server.core.database.logic import (
    initial_submission_state as initial_submission_state,
)
from fingerprint_server.core.database.metrics import initialize_metrics, searchable_recordings
from fingerprint_server.core.database.notifications import notify_sqlite, track_changes
from fingerprint_server.core.database.review_schema import REVIEW_TABLE
from fingerprint_server.core.database.sqlite.dictionary_documents import DocumentHashCache
from fingerprint_server.core.database.sqlite.migrations import (
    METADATA_VERIFICATION_VERSION,
    initialize_database,
)
from fingerprint_server.core.database.sqlite.posting_blocks import compact_postings, iter_postings
from fingerprint_server.core.database.sqlite.queue import StoreQueueMixin
from fingerprint_server.core.schemas import (
    acoustic_reference_id as acoustic_reference_id,
)
from fingerprint_server.core.schemas import (
    decode_submission as decode_submission,
)
from fingerprint_server.core.schemas import (
    metadata_complete,
)
from fingerprint_server.core.settings import (
    MUSICBRAINZ_CACHE_CLEANUP_BATCH_SIZE,
    MUSICBRAINZ_CACHE_TTL_DAYS,
)

MATCH_QUERY = """
    SELECT h.id,h.posting_parts,q.idx,q.offset
    FROM query q CROSS JOIN landmark_hashes h ON h.hash=q.hash
"""

LOGGER = logging.getLogger(__name__)


class QueueFullError(Exception):
    """The persistent submission queue is at capacity."""


class Store(StoreQueueMixin):
    """Single-process SQLite storage; call methods outside the event loop."""

    def __init__(
        self,
        path: Path,
        musicbrainz_enabled: bool = False,
        housekeeping_enabled: bool = True,
        pending_max_rechecks: int = 3,
        pending_recheck_days: int = MUSICBRAINZ_CACHE_TTL_DAYS,
        background_recheck_queue_window: int = 2,
        document_cache_mib: int = 256,
    ) -> None:
        self.path = path
        self.musicbrainz_enabled = musicbrainz_enabled
        self.housekeeping_enabled = housekeeping_enabled
        self.pending_max_rechecks = pending_max_rechecks
        self.pending_recheck_days = pending_recheck_days
        self.background_recheck_queue_window = background_recheck_queue_window
        self.document_cache = DocumentHashCache(path, document_cache_mib)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a short-lived connection with foreign-key enforcement."""
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        changes = track_changes(connection)
        try:
            with connection:
                yield connection
                written = connection.in_transaction and bool(connection.total_changes)
            if written:
                notify_sqlite(self.path, changes)
        finally:
            connection.close()

    @contextmanager
    def owner(self) -> Iterator[None]:
        """Retain exclusive service ownership without blocking separate admin connections."""
        import fcntl

        path = self.path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + ".lock")
        with lock_path.open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as err:
                raise RuntimeError(
                    f"SQLite database is already owned by another service: {path}"
                ) from err
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def initialize(self) -> None:
        """Upgrade storage and apply verification transitions before serving requests."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            initialize_database(db, self.path)
            db.execute("BEGIN IMMEDIATE")
            db.execute(REVIEW_TABLE)
            initialize_metrics(db)
            previous = db.execute(
                "SELECT value FROM service_state WHERE key='musicbrainz_enabled'"
            ).fetchone()
            previous_version = db.execute(
                "SELECT value FROM service_state WHERE key='verification_version'"
            ).fetchone()
            enabled = "1" if self.musicbrainz_enabled else "0"
            current_version = str(METADATA_VERIFICATION_VERSION)
            changed = previous is None or previous[0] != enabled
            if self.musicbrainz_enabled and (
                previous_version is None or previous_version[0] != current_version
            ):
                changed = True
            if changed:
                if self.musicbrainz_enabled:
                    db.execute(
                        "UPDATE reference_tracks SET publication_ready=0 "
                        "WHERE verification_version!=?",
                        (METADATA_VERIFICATION_VERSION,),
                    )
                    rows = db.execute(
                        "SELECT s.id FROM submissions s "
                        "LEFT JOIN reference_tracks t ON t.reference_key=s.reference_id "
                        f"WHERE s.state={SubmissionState.PROCESSED.value} AND "
                        "(s.reference_id IS NULL OR coalesce(t.verification_version,0)!=?)",
                        (METADATA_VERIFICATION_VERSION,),
                    ).fetchall()
                    for (submission_id,) in rows:
                        row = db.execute(
                            "SELECT s.document,s.state,t.metadata FROM submissions s "
                            "LEFT JOIN reference_tracks t ON t.reference_key=s.reference_id "
                            "WHERE s.id=?",
                            (submission_id,),
                        ).fetchone()
                        try:
                            supplied = json.loads(row["document"]).get("metadata", {})
                            existing = json.loads(row["metadata"]) if row["metadata"] else {}
                            usable = has_identifier(supplied) or (
                                row["state"] == SubmissionState.PROCESSED
                                and has_identifier(existing)
                            )
                        except (ValueError, TypeError, AttributeError):
                            LOGGER.warning(
                                "Cannot inspect retained metadata for submission %s",
                                submission_id,
                            )
                            usable = False
                        if usable:
                            db.execute(
                                "UPDATE submissions "
                                f"SET state={SubmissionState.PENDING_METADATA.value},"
                                "state_raw=NULL,attempts=0,"
                                "retry_at=0,error=NULL,background_kind=2,pending_check=0,"
                                "pending_due_at=?,enqueued_at=0 WHERE id=?",
                                (time.time(), submission_id),
                            )
                        elif row["metadata"] is not None:
                            db.execute(
                                "UPDATE submissions "
                                f"SET state={SubmissionState.PENDING_METADATA.value},"
                                "state_raw=NULL,error=?,"
                                "pending_due_at=CASE WHEN pending_due_at>0 THEN pending_due_at "
                                "ELSE ? END WHERE id=?",
                                (
                                    SUBMISSION_ERRORS.encode("MusicBrainz identifier unavailable"),
                                    time.time() + self.pending_recheck_days * 86400,
                                    submission_id,
                                ),
                            )
                else:
                    for row in db.execute(
                        "SELECT id,metadata FROM reference_tracks WHERE publication_ready=0"
                    ).fetchall():
                        try:
                            complete = metadata_complete(json.loads(row["metadata"]))
                        except (TypeError, ValueError):
                            LOGGER.warning(
                                "Cannot restore reference %s with invalid retained metadata",
                                row["id"],
                            )
                            complete = False
                        if complete:
                            db.execute(
                                "UPDATE reference_tracks SET publication_ready=1 WHERE id=?",
                                (row["id"],),
                            )
                    for (submission_id,) in db.execute(
                        "SELECT id FROM submissions "
                        f"WHERE state={SubmissionState.PENDING_METADATA.value}"
                    ).fetchall():
                        document = db.execute(
                            "SELECT document FROM submissions WHERE id=?", (submission_id,)
                        ).fetchone()[0]
                        try:
                            complete = metadata_complete(json.loads(document)["metadata"])
                        except (TypeError, ValueError, KeyError):
                            LOGGER.warning(
                                "Cannot restore submission %s with invalid retained metadata",
                                submission_id,
                            )
                            complete = False
                        if complete:
                            db.execute(
                                f"UPDATE submissions SET state={SubmissionState.QUEUED.value},"
                                "state_raw=NULL,attempts=0,retry_at=0,"
                                "error=NULL,background_kind=0,pending_check=0,enqueued_at=? "
                                "WHERE id=?",
                                (time.time(), submission_id),
                            )
                db.execute(
                    "INSERT OR REPLACE INTO service_state VALUES('musicbrainz_enabled',?)",
                    (enabled,),
                )
                if self.musicbrainz_enabled:
                    db.execute(
                        "INSERT OR REPLACE INTO service_state VALUES('verification_version',?)",
                        (current_version,),
                    )
            if not self.housekeeping_enabled or not self.musicbrainz_enabled:
                db.execute(
                    f"UPDATE submissions SET state={SubmissionState.PENDING_METADATA.value},"
                    f"state_raw=NULL,pending_check=0,background_kind=0 "
                    f"WHERE state={SubmissionState.QUEUED.value} "
                    "AND background_kind=1"
                )
        with self.connect() as db:
            self.document_cache.warm(db)

    def searchable_recordings(self) -> int:
        """Return the number of searchable logical recordings."""
        with self.connect() as db:
            return searchable_recordings(db)

    def statistics(self) -> dict[str, Any]:
        """Count acoustic references, logical recordings and uploads by coverage and state."""
        with self.connect() as db:
            db.execute("BEGIN")
            uploads = {
                "queued": 0,
                "processing": 0,
                "processed": 0,
                "failed": 0,
                "pending_metadata": 0,
            }
            for row in db.execute(
                "SELECT state,state_raw,count(*) AS count FROM submissions GROUP BY state,state_raw"
            ):
                state = decode_submission_state(row["state"], row["state_raw"])
                if state is not None:
                    uploads[state] = row["count"]
            rows = db.execute(
                "WITH representatives AS ("
                "SELECT reference_id,min(id) AS id FROM submissions "
                f"WHERE state={SubmissionState.PROCESSED.value} GROUP BY reference_id) "
                "SELECT t.id,t.reference_key,t.recording_key,t.publication_ready,"
                "s.document,t.metadata FROM reference_tracks t "
                "LEFT JOIN representatives r ON t.reference_key=r.reference_id "
                "LEFT JOIN submissions s ON s.id=r.id"
            )
            return coverage_statistics((dict(row) for row in rows), uploads)

    def cached_enrichment(self, key: str) -> dict[str, Any] | None:
        """Return unexpired metadata lookup data."""
        with self.connect() as db:
            row = db.execute(
                "SELECT document FROM enrichment_cache WHERE isrc=? AND expires_at>?",
                (key, time.time()),
            ).fetchone()
            return json.loads(row[0]) if row else None

    def cache_enrichment(self, key: str, document: dict[str, Any]) -> None:
        """Persist positive, ambiguous and empty lookups to avoid repeat requests."""
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO enrichment_cache VALUES(?,?,?)",
                (key, json.dumps(document), time.time() + MUSICBRAINZ_CACHE_TTL_DAYS * 86400),
            )

    def cleanup_musicbrainz_cache(self, cursor: str) -> tuple[str | None, int]:
        """Remove a bounded batch of expired MusicBrainz cache entries."""
        with self.connect() as db:
            keys = [
                row[0]
                for row in db.execute(
                    "SELECT isrc FROM enrichment_cache WHERE isrc>? ORDER BY isrc LIMIT ?",
                    (cursor, MUSICBRAINZ_CACHE_CLEANUP_BATCH_SIZE),
                )
            ]
            if not keys:
                return None, 0
            placeholders = ",".join("?" for _ in keys)
            result = db.execute(
                f"DELETE FROM enrichment_cache WHERE isrc IN ({placeholders}) "
                "AND substr(isrc,1,12)='musicbrainz:' AND expires_at<=?",
                (*keys, time.time()),
            )
            next_cursor = keys[-1] if len(keys) == MUSICBRAINZ_CACHE_CLEANUP_BATCH_SIZE else None
            return next_cursor, result.rowcount

    def match(self, query: list[tuple[str, int]]) -> list[dict[str, Any]]:
        """Rank offset-consistent matches, with distinct query pairs and bounded work."""
        with self.connect() as db:
            db.execute("BEGIN")
            db.execute("CREATE TEMP TABLE query(hash BLOB, offset INTEGER, idx INTEGER)")
            db.executemany(
                "INSERT INTO query VALUES(?,?,?)",
                (
                    (bytes.fromhex(digest), offset, index)
                    for index, (digest, offset) in enumerate(query)
                ),
            )
            references = {
                row["id"]: (row["reference_key"], row["recording_key"])
                for row in db.execute(
                    "SELECT id,reference_key,recording_key FROM reference_tracks "
                    "WHERE publication_ready=1"
                )
            }
            # Keep the small query outermost instead of scanning the whole landmark collection.
            rows = db.execute(MATCH_QUERY)

            def published_rows() -> Iterator[dict[str, Any]]:
                for row in rows:
                    for reference_id, offset in iter_postings(db, row["id"], row["posting_parts"]):
                        if reference := references.get(reference_id):
                            yield {
                                "reference_id": reference[0],
                                "recording_key": reference[1],
                                "delta": offset - row["offset"],
                                "idx": row["idx"],
                                "offset": row["offset"],
                            }

            def read_metadata(reference_id: str) -> str:
                return str(
                    db.execute(
                        "SELECT metadata FROM reference_tracks WHERE reference_key=?",
                        (reference_id,),
                    ).fetchone()[0]
                )

            return rank_matches(query, published_rows(), read_metadata)

    def compact_landmarks(self) -> int:
        """Merge a small batch of buffered postings into checked blocks."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return compact_postings(db)

    @staticmethod
    def _full_coverage(document: str | None, metadata: str) -> bool:
        """Check coverage, treating missing or malformed historical coverage as partial."""
        return full_coverage(document, metadata)

    def availability(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return coverage of published, verified recordings without upstream lookups."""
        mbids = {UUID(item["recording_mbid"]).hex for item in items if item.get("recording_mbid")}
        isrcs = {item["isrc"].upper() for item in items if item.get("isrc")}
        if not mbids and not isrcs:
            return [{"status": "unknown", "recording_mbid": None} for _ in items]
        clauses = []
        params: list[str] = []
        if mbids:
            clauses.append(f"t.recording_key IN ({','.join('?' for _ in mbids)})")
            params.extend(sorted(mbids))
        if isrcs:
            clauses.append(
                f"upper(json_extract(t.metadata,'$.isrc')) IN ({','.join('?' for _ in isrcs)})"
            )
            params.extend(sorted(isrcs))
        with self.connect() as db:
            rows = db.execute(
                "SELECT t.recording_key,t.metadata FROM reference_tracks t "
                "WHERE t.publication_ready=1 AND t.recording_key IS NOT NULL "
                "AND t.verification_version=? AND ("
                + " OR ".join(clauses)
                + ") ORDER BY t.id LIMIT 10000",
                [str(METADATA_VERIFICATION_VERSION), *params],
            ).fetchall()
        resolved = resolve_availability(items, [dict(row) for row in rows])
        keys = sorted({key for key in resolved if key is not None})
        coverage: dict[str, bool] = {key: False for key in keys}
        if keys:
            with self.connect() as db:
                variants = db.execute(
                    "WITH relevant AS (SELECT reference_key,recording_key,metadata "
                    "FROM reference_tracks WHERE publication_ready=1 AND verification_version=? "
                    f"AND recording_key IN ({','.join('?' for _ in keys)}) "
                    "ORDER BY id LIMIT 10000),"
                    "representatives AS (SELECT reference_id,min(id) AS id FROM submissions "
                    f"WHERE state={SubmissionState.PROCESSED.value} AND reference_id IN "
                    "(SELECT reference_key FROM relevant) GROUP BY reference_id) "
                    "SELECT t.recording_key,t.metadata,"
                    "CASE WHEN json_valid(s.document) THEN json_object("
                    "'windows',json_extract(s.document,'$.windows'),"
                    "'format_id',json_extract(s.document,'$.format_id')) END AS document "
                    "FROM relevant t LEFT JOIN representatives r ON r.reference_id=t.reference_key "
                    "LEFT JOIN submissions s ON s.id=r.id",
                    [str(METADATA_VERIFICATION_VERSION), *keys],
                )
                for row in variants:
                    document = row["document"]
                    if (
                        document
                        and json.loads(document).get("format_id")
                        in ("ma-dejavu-landmarks-v1", "ma-dejavu-landmarks-v2")
                        and self._full_coverage(document, row["metadata"])
                    ):
                        coverage[row["recording_key"]] = True
        return [
            {
                "status": "full" if key and coverage[key] else "partial" if key else "unknown",
                "recording_mbid": str(UUID(key)) if key else None,
            }
            for key in resolved
        ]
