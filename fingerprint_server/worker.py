"""Orchestrate durable submissions and publish verified references."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any
from uuid import UUID

import aiohttp
import httpx
from pydantic import ValidationError

from fingerprint_server.artwork import ArtworkResolver
from fingerprint_server.async_utils import run_sync
from fingerprint_server.audiodb import AudioDBClient, AudioDBUnavailable
from fingerprint_server.database import Storage
from fingerprint_server.database.sqlite import Store
from fingerprint_server.database.sqlite.reverse_index import ReverseIndexError
from fingerprint_server.discogs import DiscogsUnavailable, verify_metadata
from fingerprint_server.musicbrainz import (
    EnrichmentError,
    MissingIdentifierVerification,
    MusicBrainzService,
    MusicBrainzUnavailable,
    RecordingReviewRequired,
    UnresolvableVerification,
    VerificationPending,
)
from fingerprint_server.recording_review import RecordingReviews
from fingerprint_server.reference_housekeeping import ReferenceHousekeeping
from fingerprint_server.schemas import (
    Metadata,
    Submission,
    acoustic_reference_id,
    decode_submission,
    has_metadata_value,
    metadata_complete,
)
from fingerprint_server.settings import Settings

LOGGER = logging.getLogger(__name__)
PUBLICATION_LOGGER = logging.getLogger("uvicorn.error.fingerprint.worker")


class Worker:
    """Validate durable submissions and atomically publish reference landmarks."""

    def __init__(
        self,
        store: Storage,
        settings: Settings,
        client: httpx.AsyncClient,
        audiodb_session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.client = client
        if settings.theaudiodb_api_key is not None and audiodb_session is None:
            raise ValueError("TheAudioDB requires an HTTP session")
        audiodb = (
            AudioDBClient(store, settings.theaudiodb_api_key, audiodb_session)
            if settings.theaudiodb_api_key is not None and audiodb_session is not None
            else None
        )
        self.musicbrainz = MusicBrainzService(store, settings, client, audiodb)
        self.artwork = ArtworkResolver(store, self.musicbrainz)
        self.reviews = RecordingReviews(store)
        self.wakeup = asyncio.Event()
        self.manual_pending_pass = False
        self.reference_housekeeping = ReferenceHousekeeping(store)
        self._reference_cursor = (0, 0)
        self._reference_check_due = time.monotonic() + 30
        self._document_cursor = 0
        self._document_check_due = time.monotonic() + 30
        self._posting_check_due = time.monotonic() + 30
        self._cache_cursor = ""
        self._cache_cleanup_due = time.monotonic() + 30

    async def run(self, pending_ids: list[str] | None = None) -> None:
        """Process queued work and eligible pending rechecks until cancelled."""
        await run_sync(self.artwork.queue.initialize)
        while True:
            self.wakeup.clear()
            await self._wait_for_musicbrainz_cooldown()
            if self.settings.musicbrainz_enabled:
                await self.artwork.process_one()
            if pending_ids is None and self.settings.musicbrainz_enabled:
                pending_ids = await run_sync(self.store.take_pending_recheck)
                if pending_ids is not None:
                    LOGGER.info(
                        "Manual pending metadata pass started; submissions=%s; "
                        "deletions disabled; completed rechecks preserved",
                        len(pending_ids),
                    )
            self.manual_pending_pass = pending_ids is not None
            compacted = 0
            if isinstance(self.store, Store) and time.monotonic() >= self._posting_check_due:
                compacted = await run_sync(self.store.compact_landmarks)
                self._posting_check_due = time.monotonic() + (0 if compacted else 30)
            row = await run_sync(self.store.claim, pending_ids)
            if row is None:
                if pending_ids is not None:
                    LOGGER.info("Manual pending metadata pass completed; no deletions requested")
                    pending_ids = None
                    self.manual_pending_pass = False
                    continue
                if (
                    self.settings.musicbrainz_enabled
                    and self.settings.housekeeping_enabled
                    and time.monotonic() >= self._reference_check_due
                ):
                    cursor = await run_sync(
                        self.reference_housekeeping.check_next, self._reference_cursor
                    )
                    self._reference_cursor = cursor or (0, 0)
                    self._reference_check_due = time.monotonic() + (30 if cursor else 86400)
                    continue
                if (
                    self.settings.housekeeping_enabled
                    and time.monotonic() >= self._cache_cleanup_due
                ):
                    cache_cursor, deleted = await run_sync(
                        self.store.cleanup_musicbrainz_cache, self._cache_cursor
                    )
                    self._cache_cursor = cache_cursor or ""
                    if deleted:
                        LOGGER.info("Removed %s expired MusicBrainz cache entries", deleted)
                    self._cache_cleanup_due = time.monotonic() + (5 if cache_cursor else 86400)
                    continue
                if isinstance(self.store, Store) and time.monotonic() >= self._document_check_due:
                    await self._compress_next_document(self.store)
                    continue
                if compacted:
                    continue
                if self.settings.musicbrainz_enabled and not self.wakeup.is_set():
                    await self.artwork.process_one(prewarm=True)
                try:
                    timeout: float = 1 if self.settings.service_role == "worker" else 30
                    if isinstance(self.store, Store):
                        timeout = min(
                            timeout,
                            max(0.1, self._document_check_due - time.monotonic()),
                            max(0.1, self._posting_check_due - time.monotonic()),
                        )
                    if self.settings.housekeeping_enabled:
                        timeout = min(timeout, max(0.1, self._cache_cleanup_due - time.monotonic()))
                    await asyncio.wait_for(self.wakeup.wait(), timeout=timeout)
                except TimeoutError:
                    pass
                continue
            if pending_ids is not None:
                pending_ids.remove(row["id"])
            elif row["pending_recheck"]:
                LOGGER.info(
                    "Housekeeping checking submission %s; completed_rechecks=%s",
                    row["id"],
                    row["pending_rechecks"],
                )
            self.musicbrainz.lookup_call = "-"
            review = None
            discogs_verified = False
            try:
                submission = await run_sync(decode_submission, row["document"])
                metadata = submission.metadata.model_dump(exclude_none=True)
                if self.settings.musicbrainz_enabled:
                    review = await run_sync(self.reviews.get, row["id"])
                    if row["id"] not in self.musicbrainz.batch_submissions:
                        upcoming = await run_sync(self.store.preview_metadata, pending_ids)
                        await self.musicbrainz.prefetch([row, *upcoming])
                    reference_id = row["reference_id"] or acoustic_reference_id(submission)
                    try:
                        old = await run_sync(self.store.reference_metadata, reference_id)
                    except ValueError as err:
                        raise EnrichmentError("Retained reference metadata is invalid") from err
                    if old:
                        try:
                            Metadata.model_validate(
                                {key: old[key] for key in Metadata.model_fields if key in old}
                            )
                        except ValidationError as err:
                            raise EnrichmentError("Retained reference metadata is invalid") from err
                    if metadata.get("recording_mbid") and old.get("recording_mbid"):
                        if UUID(metadata["recording_mbid"]) != UUID(old["recording_mbid"]):
                            raise UnresolvableVerification(
                                "Conflicting retained recording identifier"
                            )
                    old_isrc = old.get("isrc")
                    new_isrc = metadata.get("isrc")
                    if old_isrc and new_isrc and old_isrc.upper() != new_isrc.upper():
                        old_candidate = dict(old)
                        if not old_candidate.get("recording_mbid") and metadata.get(
                            "recording_mbid"
                        ):
                            old_candidate["recording_mbid"] = metadata["recording_mbid"]
                        old_verified = await self.musicbrainz.verify(old_candidate)
                        new_candidate = dict(metadata)
                        if not new_candidate.get("recording_mbid") and old.get("recording_mbid"):
                            new_candidate["recording_mbid"] = old["recording_mbid"]
                        new_verified = await self.musicbrainz.verify(new_candidate)
                        if not old_verified.get("recording_mbid") or not new_verified.get(
                            "recording_mbid"
                        ):
                            raise VerificationPending(
                                "Retained ISRC recording identity remains ambiguous"
                            )
                        if old_verified["recording_mbid"] != new_verified["recording_mbid"]:
                            raise UnresolvableVerification(
                                "Conflicting retained recording identifiers"
                            )
                        metadata["recording_mbid"] = old_verified["recording_mbid"]
                    for key in ("title", "artists", "album", "duration", "isrc", "recording_mbid"):
                        value = old.get(key)
                        if not has_metadata_value(metadata.get(key)) and has_metadata_value(value):
                            metadata[key] = value
                    for key in ("title", "artists", "duration"):
                        if has_metadata_value(old.get(key)):
                            metadata[key] = old[key]
                    selected_mbid = review["selected_mbid"] if review else None
                    if (
                        selected_mbid
                        and metadata.get("recording_mbid")
                        and UUID(metadata["recording_mbid"]) != UUID(selected_mbid)
                    ):
                        raise UnresolvableVerification(
                            "Selected MusicBrainz recording conflicts with retained metadata"
                        )
                    unconfirmed_mbid = metadata.get("recording_mbid")
                    metadata, discogs_verified = await verify_metadata(
                        self.musicbrainz, self.settings.discogs_index, metadata, selected_mbid
                    )
                    if discogs_verified and unconfirmed_mbid:
                        LOGGER.info(
                            "Submission %s MusicBrainz recording ID remains unconfirmed", row["id"]
                        )
                    for key in ("title", "artists", "album", "duration", "isrc", "recording_mbid"):
                        value = old.get(key)
                        if has_metadata_value(value) and not (
                            discogs_verified and key == "recording_mbid"
                        ):
                            metadata[key] = value
                    validated = submission.model_dump()
                    validated["metadata"] = metadata
                    try:
                        await run_sync(Submission.model_validate, validated)
                    except ValidationError as err:
                        raise UnresolvableVerification(
                            "Enriched metadata conflicts with fingerprint coverage"
                        ) from err
                    for key, value in old.items():
                        if key not in validated["metadata"] and not (
                            discogs_verified and key == "recording_mbid"
                        ):
                            metadata[key] = value
                metadata.pop("release_mbid", None)
                metadata.pop("release_group_mbid", None)
                metadata.pop("album_barcode", None)
                metadata.pop("disc_number", None)
                metadata.pop("track_number", None)
                if not metadata_complete(metadata, allow_missing_identifier=discogs_verified):
                    reason = "Incomplete metadata"
                    if self.settings.musicbrainz_enabled:
                        missing = [
                            key
                            for key in ("title", "artists", "album", "duration")
                            if not has_metadata_value(metadata.get(key))
                        ]
                        reason += " after MusicBrainz verification: " + ", ".join(missing)
                    if review is not None:
                        await run_sync(self.reviews.hold, row["id"], reason)
                    else:
                        await self._retain_pending(
                            row, reason, completed_check=self.settings.musicbrainz_enabled
                        )
                    continue
                await run_sync(
                    self.publish,
                    row["id"],
                    submission,
                    metadata,
                    row["reference_id"],
                    discogs_verified=discogs_verified,
                )
                if self.settings.musicbrainz_enabled:
                    PUBLICATION_LOGGER.info(
                        "Submission %s verified with %s and published",
                        row["id"],
                        "Discogs" if discogs_verified else "MusicBrainz",
                    )
            except DiscogsUnavailable as err:
                LOGGER.warning("Submission %s Discogs lookup deferred: %s", row["id"], err)
                await run_sync(self.store.defer_pending_recheck, row["id"], str(err), 300)
            except AudioDBUnavailable as err:
                LOGGER.warning("Submission %s TheAudioDB lookup deferred: %s", row["id"], err)
                await run_sync(self.store.defer_pending_recheck, row["id"], str(err), err.delay)
            except MusicBrainzUnavailable as err:
                if pending_ids is not None:
                    pending_ids.append(row["id"])
                delay = err.delay
                LOGGER.warning(
                    "MusicBrainz service cooldown: HTTP status=%s; retrying in %s seconds; "
                    "submission=%s; attempt preserved; api_call=%s",
                    err.status,
                    math.ceil(delay),
                    row["id"],
                    self.musicbrainz.lookup_call,
                )
                await run_sync(
                    self.store.defer_musicbrainz,
                    row["id"],
                    delay,
                    row["pending_recheck"],
                )
            except RecordingReviewRequired as err:
                await run_sync(self.reviews.hold, row["id"], str(err), err.candidates)
                LOGGER.info("Submission %s awaits manual MusicBrainz selection", row["id"])
            except VerificationPending as err:
                if review is not None:
                    await run_sync(self.reviews.hold, row["id"], str(err))
                else:
                    await self._retain_pending(row, str(err), completed_check=True)
            except UnresolvableVerification as err:
                if review is not None:
                    await run_sync(self.reviews.hold, row["id"], str(err))
                elif (
                    pending_ids is None
                    and self.settings.musicbrainz_enabled
                    and self.settings.housekeeping_enabled
                ):
                    if isinstance(err, MissingIdentifierVerification):
                        try:
                            deleted, reference_deleted, landmarks_deleted = await run_sync(
                                self.store.delete_missing_identifier_submission, row["id"]
                            )
                        except ReverseIndexError as index_error:
                            LOGGER.error(
                                "Submission %s cleanup deferred: damaged reverse index: %s",
                                row["id"],
                                index_error,
                            )
                            await run_sync(
                                self.store.defer_pending_recheck,
                                row["id"],
                                "Reference reverse index is damaged",
                                self.settings.pending_recheck_days * 86400,
                            )
                            continue
                    else:
                        deleted = await run_sync(self.store.delete_submission, row["id"])
                        reference_deleted = False
                        landmarks_deleted = 0
                    if deleted:
                        LOGGER.warning(
                            "Submission %s deleted as unresolvable: %s; "
                            "completed_rechecks=%s; api_call=%s; reference %s; "
                            "landmarks_deleted=%s; housekeeping=true",
                            row["id"],
                            err,
                            row["pending_rechecks"],
                            self.musicbrainz.lookup_call,
                            "deleted with landmarks" if reference_deleted else "retained",
                            landmarks_deleted,
                        )
                else:
                    await run_sync(self.store.pending_metadata, row["id"], str(err))
            except EnrichmentError as err:
                LOGGER.warning(
                    "Submission %s MusicBrainz response will be retried without using a check: "
                    "%s; api_call=%s",
                    row["id"],
                    err,
                    self.musicbrainz.lookup_call,
                )
                if row["pending_recheck"]:
                    await run_sync(
                        self.store.defer_pending_recheck,
                        row["id"],
                        str(err),
                        self.settings.pending_recheck_days * 86400,
                    )
                else:
                    await run_sync(self.store.pending_metadata, row["id"], str(err))
            except (ValidationError, ValueError) as err:
                LOGGER.error("Submission %s failed validation: %s", row["id"], type(err).__name__)
                await run_sync(
                    self.store.fail, row["id"], "Invalid reference or metadata response", None
                )
            except (httpx.HTTPError, TimeoutError) as err:
                if row["pending_recheck"]:
                    retry = min(300 * row["attempts"], 3600)
                    LOGGER.warning(
                        "Submission %s pending check unavailable: %s; HTTP status=%s; "
                        "attempt=%s; retry_seconds=%s; api_call=%s",
                        row["id"],
                        type(err).__name__,
                        self._http_status(err),
                        row["attempts"],
                        retry,
                        self.musicbrainz.lookup_call,
                    )
                    await run_sync(
                        self.store.defer_pending_recheck,
                        row["id"],
                        "Metadata lookup unavailable",
                        retry,
                    )
                else:
                    retry = min(300 * row["attempts"], 3600) if row["attempts"] < 3 else None
                    LOGGER.warning(
                        "Submission %s metadata lookup failed: %s; HTTP status=%s; "
                        "attempt=%s; retry_seconds=%s; api_call=%s",
                        row["id"],
                        type(err).__name__,
                        self._http_status(err),
                        row["attempts"],
                        retry,
                        self.musicbrainz.lookup_call,
                    )
                    await run_sync(self.store.fail, row["id"], "Metadata lookup unavailable", retry)

    def publish(
        self,
        submission_id: str,
        submission: Submission,
        metadata: dict[str, Any],
        reference_id: str | None = None,
        *,
        discogs_verified: bool = False,
    ) -> None:
        """Deduplicate exact acoustic references without overwriting conflicting metadata."""
        self.store.finish(
            submission_id,
            reference_id or acoustic_reference_id(submission),
            metadata,
            submission.fingerprints,
            verified=self.settings.musicbrainz_enabled,
            allow_missing_identifier=discogs_verified,
        )

    async def _wait_for_musicbrainz_cooldown(self) -> None:
        if not isinstance(self.store, Store):
            await self.musicbrainz.wait_for_cooldown()
            return
        while True:
            timeout = max(0.1, self._document_check_due - time.monotonic())
            try:
                await asyncio.wait_for(self.musicbrainz.wait_for_cooldown(), timeout)
            except TimeoutError:
                await self._compress_next_document(self.store)
            else:
                return

    async def _compress_next_document(self, store: Store) -> None:
        cursor = await run_sync(store.compress_next_document, self._document_cursor)
        self._document_cursor = cursor or 0
        self._document_check_due = time.monotonic() + (5 if cursor is not None else 86400)

    async def _retain_pending(
        self, row: dict[str, Any], reason: str, completed_check: bool = False
    ) -> None:
        if completed_check and self.settings.musicbrainz_enabled:
            deleted = await run_sync(
                self.store.complete_pending_check,
                row["id"],
                reason,
                row["pending_recheck"] and not self.manual_pending_pass,
            )
            if deleted:
                LOGGER.warning(
                    "Submission %s deleted after %s unresolved completed MusicBrainz checks; "
                    "reason=%s; api_call=%s; references and landmarks retained; housekeeping=true",
                    row["id"],
                    self.settings.pending_max_rechecks,
                    reason,
                    self.musicbrainz.lookup_call,
                )
            else:
                LOGGER.info(
                    "Submission %s remains pending after MusicBrainz check; "
                    "completed_rechecks=%s; next_check_days=%s; reason=%s; api_call=%s",
                    row["id"],
                    row["pending_rechecks"]
                    + int(
                        row["pending_recheck"]
                        and self.settings.housekeeping_enabled
                        and not self.manual_pending_pass
                    ),
                    self.settings.pending_recheck_days,
                    reason,
                    self.musicbrainz.lookup_call,
                )
        else:
            await run_sync(self.store.pending_metadata, row["id"], reason)

    @staticmethod
    def _http_status(error: Exception) -> str:
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        return str(status) if status is not None else "unavailable"
