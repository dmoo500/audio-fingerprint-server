"""Conservative housekeeping of fully contained acoustic references."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import ValidationError

from fingerprint_server.core.database.codes import SubmissionState
from fingerprint_server.core.database.logic import full_coverage
from fingerprint_server.core.database.sqlite import Store
from fingerprint_server.core.database.sqlite.documents import restore_document
from fingerprint_server.core.database.sqlite.landmarks import delete_reference_landmarks
from fingerprint_server.core.database.sqlite.migrations import METADATA_VERIFICATION_VERSION
from fingerprint_server.core.database.sqlite.posting_blocks import PostingBlockError, iter_postings
from fingerprint_server.core.database.sqlite.reverse_index import (
    ReverseIndexError,
    read_reference_hash_ids,
)
from fingerprint_server.core.schemas import acoustic_reference_id, decode_submission

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fingerprint_server.core.database import Storage

LOGGER = logging.getLogger(__name__)
MAX_REFERENCE_LANDMARKS = 150_000
MAX_ALIGNMENT_CANDIDATES = 128
MAX_UNLINKED_SUBMISSIONS = 500
AUDIT_SECONDS = 3.0
Pair = tuple[int, int]
Point = tuple[int | bytes, int]


class AuditDeferred(Exception):
    """The bounded audit could not establish a safe result."""


def contained_offset(smaller: set[Point], larger: set[Point], deadline: float) -> int | None:
    """Return a consistent offset when every smaller landmark is present."""
    if not smaller or len(smaller) > len(larger):
        return None
    offsets: dict[int | bytes, set[int]] = defaultdict(set)
    for digest, offset in larger:
        offsets[digest].add(offset)
    anchor = min(smaller, key=lambda point: len(offsets.get(point[0], ())))
    candidates = {offset - anchor[1] for offset in offsets.get(anchor[0], ())}
    if len(candidates) > MAX_ALIGNMENT_CANDIDATES:
        raise AuditDeferred("too many possible time alignments")
    for index, (digest, offset) in enumerate(smaller):
        if index % 256 == 0 and time.monotonic() > deadline:
            raise AuditDeferred("landmark comparison exceeded its time budget")
        candidates = {shift for shift in candidates if (digest, offset + shift) in larger}
        if not candidates:
            return None
    return min(candidates) if candidates else None


class ReferenceHousekeeping:
    """Check one verified recording pair and remove only proven redundant data."""

    def __init__(self, store: Storage) -> None:
        self.store = store

    @contextmanager
    def connection(self, *, write: bool) -> Iterator[Any]:
        """Use a consistent read or the backend's existing serialized write transaction."""
        if isinstance(self.store, Store):
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield db
                finally:
                    db.set_progress_handler(None, 0)
        else:
            from psycopg.errors import QueryCanceled

            with self.store.connect(write=write) as db:
                try:
                    yield db
                except QueryCanceled as err:
                    raise AuditDeferred("database query exceeded its time budget") from err

    def sql(self, sql: str) -> str:
        """Adapt placeholders to the selected backend."""
        return sql if isinstance(self.store, Store) else sql.replace("?", "%s")

    def check_next(self, cursor: Pair) -> Pair | None:
        """Check the next pair and return its cursor, or None after a complete pass."""
        deadline = time.monotonic() + AUDIT_SECONDS
        pair: Pair | None = None
        try:
            with self.connection(write=False) as db:
                self._set_timeout(db, deadline)
                row = db.execute(
                    self.sql(
                        "SELECT a.id AS first,b.id AS second FROM reference_tracks a "
                        "JOIN reference_tracks b ON a.recording_key=b.recording_key AND a.id<b.id "
                        "WHERE a.recording_key IS NOT NULL AND a.publication_ready=1 "
                        "AND b.publication_ready=1 AND a.verification_version=? "
                        "AND b.verification_version=? "
                        "AND (a.id>? OR (a.id=? AND b.id>?)) ORDER BY a.id,b.id LIMIT 1"
                    ),
                    (
                        METADATA_VERIFICATION_VERSION,
                        METADATA_VERIFICATION_VERSION,
                        cursor[0],
                        cursor[0],
                        cursor[1],
                    ),
                ).fetchone()
                if row is None:
                    return None
                pair = (row["first"], row["second"])
                candidate = self._candidate(db, pair, deadline)
            if candidate is None:
                return pair
            deadline = time.monotonic() + AUDIT_SECONDS
            with self.connection(write=True) as db:
                self._set_timeout(db, deadline)
                if self._candidate(db, pair, deadline) != candidate:
                    LOGGER.info("Reference housekeeping deferred: candidate changed")
                    return pair
                if time.monotonic() > deadline:
                    raise AuditDeferred("cleanup exceeded its time budget")
                source, survivor, shift = candidate
                deleted = db.execute(
                    self.sql("DELETE FROM submissions WHERE reference_id=?"), (source["key"],)
                ).rowcount
                if isinstance(self.store, Store):
                    landmarks = delete_reference_landmarks(db, source["id"])
                else:
                    from fingerprint_server.core.database.postgres.postings import (
                        POSTINGS_VERSION,
                        delete,
                    )

                    if self.store._format_version == POSTINGS_VERSION:

                        def check_budget() -> None:
                            if time.monotonic() > deadline:
                                raise AuditDeferred("deletion exceeded its time budget")

                        landmarks = delete(db, source["id"], check_budget=check_budget)
                    else:
                        landmarks = db.execute(
                            self.sql("DELETE FROM landmarks WHERE reference_id=?"), (source["id"],)
                        ).rowcount
                db.execute(self.sql("DELETE FROM reference_tracks WHERE id=?"), (source["id"],))
            LOGGER.info(
                "Reference housekeeping deleted contained reference %s; survivor=%s; "
                "offset_hops=%s; submissions=%s; landmarks=%s; housekeeping=true",
                source["key"],
                survivor["key"],
                shift,
                deleted,
                landmarks,
            )
        except AuditDeferred as err:
            LOGGER.warning("Reference housekeeping skipped pair %s: %s", pair, err)
        except ReverseIndexError as err:
            LOGGER.error(
                "Reference housekeeping skipped pair %s: damaged reverse index: %s", pair, err
            )
        except sqlite3.OperationalError as err:
            if err.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT or time.monotonic() <= deadline:
                raise
            LOGGER.warning("Reference housekeeping timed out for pair %s", pair)
        return pair if pair is not None else cursor

    def _set_timeout(self, db: Any, deadline: float) -> None:
        if isinstance(self.store, Store):
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        else:
            db.execute("SET LOCAL statement_timeout = '3s'")

    def _points(self, db: Any, reference_id: int, deadline: float) -> set[Point]:
        args: tuple[int | str, ...]
        if isinstance(self.store, Store):
            try:
                hash_ids = read_reference_hash_ids(db, reference_id)
            except ReverseIndexError as err:
                raise AuditDeferred(f"damaged reverse index: {err}") from None
            if len(hash_ids) > MAX_REFERENCE_LANDMARKS:
                raise AuditDeferred("reference exceeds the landmark audit limit")
            sqlite_points: set[Point] = set()
            try:
                for hash_id in hash_ids:
                    row = db.execute(
                        "SELECT posting_parts FROM landmark_hashes WHERE id=?", (hash_id,)
                    ).fetchone()
                    if row is None:
                        raise AuditDeferred("reverse index names a missing hash")
                    for reference, offset in iter_postings(db, hash_id, row[0]):
                        if reference == reference_id:
                            sqlite_points.add((hash_id, offset))
                            if len(sqlite_points) > MAX_REFERENCE_LANDMARKS:
                                raise AuditDeferred("reference exceeds the landmark audit limit")
                    if time.monotonic() > deadline:
                        raise AuditDeferred("reading landmarks exceeded its time budget")
            except PostingBlockError as err:
                raise AuditDeferred(f"damaged posting blocks: {err}") from err
            return sqlite_points
        else:
            from fingerprint_server.core.database.postgres.postings import POSTINGS_VERSION

            if self.store._format_version == POSTINGS_VERSION:
                sql = (
                    'SELECT p.hash AS digest,u."offset" FROM landmark_postings p '
                    'CROSS JOIN LATERAL unnest(p.reference_ids,p.offsets) u(reference_id,"offset") '
                    "WHERE p.reference_ids @> ARRAY[?]::bigint[] AND u.reference_id=?"
                )
                args = (reference_id, reference_id)
            else:
                sql = 'SELECT hash AS digest,"offset" FROM landmarks WHERE reference_id=?'
                args = (reference_id,)
        points: set[Point] = set()
        for row in db.execute(self.sql(f"{sql} LIMIT {MAX_REFERENCE_LANDMARKS + 1}"), args):
            points.add((row["digest"], row["offset"]))
            if len(points) > MAX_REFERENCE_LANDMARKS:
                raise AuditDeferred("reference exceeds the landmark audit limit")
            if len(points) % 4096 == 0 and time.monotonic() > deadline:
                raise AuditDeferred("reading landmarks exceeded its time budget")
        return points

    def _candidate(self, db: Any, pair: Pair, deadline: float) -> tuple[Any, Any, int] | None:
        rows = db.execute(
            self.sql(
                "SELECT id,reference_key AS key,metadata,recording_key,publication_ready,"
                "verification_version FROM reference_tracks WHERE id IN (?,?) ORDER BY id"
            ),
            pair,
        ).fetchall()
        if (
            len(rows) != 2
            or not rows[0]["recording_key"]
            or rows[0]["recording_key"] != rows[1]["recording_key"]
            or any(
                not row["publication_ready"]
                or row["verification_version"] != METADATA_VERIFICATION_VERSION
                for row in rows
            )
        ):
            return None
        try:
            metadata = json.loads(rows[0]["metadata"])
            if (
                not isinstance(metadata, dict)
                or metadata != json.loads(rows[1]["metadata"])
                or UUID(metadata["recording_mbid"]).hex != rows[0]["recording_key"]
            ):
                return None
        except (AttributeError, KeyError, TypeError, ValueError):
            raise AuditDeferred("invalid retained reference metadata") from None
        points = [self._points(db, row["id"], deadline) for row in rows]
        for source_index, survivor_index in ((0, 1), (1, 0)):
            source, survivor = rows[source_index], rows[survivor_index]
            if survivor["key"] >= source["key"]:
                continue
            shift = contained_offset(points[source_index], points[survivor_index], deadline)
            if shift is None:
                continue
            if not self._documents_safe(db, source, survivor, deadline):
                continue
            return (dict(source), dict(survivor), shift)
        return None

    def _documents_safe(self, db: Any, source: Any, survivor: Any, deadline: float) -> bool:
        retained_metadata = json.loads(source["metadata"])
        fields = (
            "id,document,state,document_compressed,document_bytes"
            if isinstance(self.store, Store)
            else "id,document,state"
        )
        for reference, want_full in ((source, False), (survivor, True)):
            rows = db.execute(
                self.sql(f"SELECT {fields} FROM submissions WHERE reference_id=?"),
                (reference["key"],),
            )
            found = False
            for row in rows:
                if row["state"] != SubmissionState.PROCESSED:
                    return False
                if time.monotonic() > deadline:
                    raise AuditDeferred("checking submissions exceeded its time budget")
                try:
                    raw = (
                        restore_document(
                            row["document"],
                            row["document_compressed"],
                            row["document_bytes"],
                            db=db,
                            cache=self.store.document_cache,
                        )
                        if isinstance(self.store, Store)
                        else row["document"]
                    )
                    document = decode_submission(raw)
                    if acoustic_reference_id(document) != reference["key"]:
                        raise AuditDeferred("submission does not match its retained reference")
                    if reference["id"] == source["id"] and any(
                        retained_metadata.get(key) != value
                        for key, value in document.metadata.model_dump(
                            exclude_none=True, exclude_unset=True
                        ).items()
                    ):
                        return False
                    full = full_coverage(raw, reference["metadata"])
                except (TypeError, ValueError, ValidationError):
                    raise AuditDeferred("invalid retained submission") from None
                found |= full == want_full
            if not found:
                return False
        if db.execute(
            self.sql("SELECT 1 FROM artwork_requests WHERE reference_key=?"), (source["key"],)
        ).fetchone():
            return False
        unlinked_fields = (
            "document,document_compressed,document_bytes"
            if isinstance(self.store, Store)
            else "document"
        )
        rows = db.execute(
            f"SELECT {unlinked_fields} FROM submissions WHERE reference_id IS NULL "
            f"LIMIT {MAX_UNLINKED_SUBMISSIONS + 1}"
        )
        for index, row in enumerate(rows):
            if index >= MAX_UNLINKED_SUBMISSIONS:
                raise AuditDeferred("too many unlinked submissions to check")
            if time.monotonic() > deadline:
                raise AuditDeferred("checking unlinked submissions exceeded its time budget")
            try:
                raw = (
                    restore_document(
                        row["document"],
                        row["document_compressed"],
                        row["document_bytes"],
                        db=db,
                        cache=self.store.document_cache,
                    )
                    if isinstance(self.store, Store)
                    else row["document"]
                )
                if acoustic_reference_id(decode_submission(raw)) == source["key"]:
                    return False
            except (TypeError, ValueError, ValidationError):
                raise AuditDeferred("unlinked submission cannot be checked") from None
        return True
