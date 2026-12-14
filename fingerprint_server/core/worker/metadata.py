"""Verify submissions against retained metadata and configured checkers."""

import logging
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from fingerprint_server.core.audiodb import AudioDBChecker, AudioDBClient
from fingerprint_server.core.database import Storage
from fingerprint_server.core.discogs import DiscogsChecker
from fingerprint_server.core.metadata.base import MetadataChecker, MissingRequiredMetadata
from fingerprint_server.core.metadata.verification import check_metadata
from fingerprint_server.core.musicbrainz import (
    EnrichmentError,
    MusicBrainzService,
    MusicBrainzUnavailable,
    UnresolvableVerification,
    VerificationPending,
)
from fingerprint_server.core.musicbrainz.checker import MusicBrainzChecker
from fingerprint_server.core.schemas import (
    Metadata,
    Submission,
    acoustic_reference_id,
)
from fingerprint_server.core.settings import Settings
from fingerprint_server.shared.async_utils import run_sync

LOGGER = logging.getLogger(__name__)


class MetadataVerification:
    """Apply retained identity checks and independent metadata verification."""

    def __init__(
        self, store: Storage, musicbrainz: MusicBrainzService, audiodb: AudioDBClient | None
    ) -> None:
        self.store = store
        self.musicbrainz = musicbrainz
        self.audiodb = audiodb

    async def verify(
        self,
        settings: Settings,
        row: dict[str, Any],
        submission: Submission,
        metadata: dict[str, Any],
        review: dict[str, Any] | None,
        pending_ids: list[str] | None,
    ) -> tuple[dict[str, Any], MetadataChecker]:
        """Check retained identity and return independently verified metadata."""
        missing = MetadataChecker.missing_required_fields(metadata)
        if missing:
            raise MissingRequiredMetadata(
                "Missing required submitted metadata: " + ", ".join(missing)
            )
        await self._check_retained_identity(settings, row, submission, metadata)
        selected_mbid = self._selected_recording(review, metadata)
        checkers = await self._create_checkers(settings, row, pending_ids, selected_mbid)
        checker = await check_metadata(checkers, metadata)
        if not checker.confirms_recording_mbid and metadata.get("recording_mbid"):
            LOGGER.info("Submission %s MusicBrainz recording ID remains unconfirmed", row["id"])
            metadata = {key: value for key, value in metadata.items() if key != "recording_mbid"}
        return metadata, checker

    async def _check_retained_identity(
        self,
        settings: Settings,
        row: dict[str, Any],
        submission: Submission,
        metadata: dict[str, Any],
    ) -> None:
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
                raise UnresolvableVerification("Conflicting retained recording identifier")
        old_isrc, new_isrc = old.get("isrc"), metadata.get("isrc")
        if old_isrc and new_isrc and old_isrc.upper() != new_isrc.upper():
            await self._check_retained_isrc(settings, old, metadata)

    async def _check_retained_isrc(
        self, settings: Settings, old: dict[str, Any], metadata: dict[str, Any]
    ) -> None:
        if not settings.musicbrainz_enabled:
            raise VerificationPending("Retained ISRC recording identity remains ambiguous")
        delay = self.musicbrainz.cooldown_remaining()
        if delay > 0:
            raise MusicBrainzUnavailable(self.musicbrainz.last_unavailable_status or 503, delay)
        old_candidate = dict(old)
        if not old_candidate.get("recording_mbid") and metadata.get("recording_mbid"):
            old_candidate["recording_mbid"] = metadata["recording_mbid"]
        old_verified = await self.musicbrainz.verify(old_candidate)
        new_candidate = dict(metadata)
        if not new_candidate.get("recording_mbid") and old.get("recording_mbid"):
            new_candidate["recording_mbid"] = old["recording_mbid"]
        new_verified = await self.musicbrainz.verify(new_candidate)
        if not old_verified.get("recording_mbid") or not new_verified.get("recording_mbid"):
            raise VerificationPending("Retained ISRC recording identity remains ambiguous")
        if old_verified["recording_mbid"] != new_verified["recording_mbid"]:
            raise UnresolvableVerification("Conflicting retained recording identifiers")

    @staticmethod
    def _selected_recording(review: dict[str, Any] | None, metadata: dict[str, Any]) -> str | None:
        selected_mbid = review["selected_mbid"] if review else None
        if (
            selected_mbid
            and metadata.get("recording_mbid")
            and UUID(metadata["recording_mbid"]) != UUID(selected_mbid)
        ):
            raise UnresolvableVerification(
                "Selected MusicBrainz recording conflicts with retained metadata"
            )
        return selected_mbid

    async def _create_checkers(
        self,
        settings: Settings,
        row: dict[str, Any],
        pending_ids: list[str] | None,
        selected_mbid: str | None,
    ) -> list[MetadataChecker]:
        checkers: list[MetadataChecker] = []
        if selected_mbid and not settings.musicbrainz_enabled:
            raise VerificationPending("Selected MusicBrainz recording requires MusicBrainz")
        if settings.musicbrainz_enabled:
            rows = []
            if row["id"] not in self.musicbrainz.batch_submissions:
                upcoming = await run_sync(self.store.preview_metadata, pending_ids)
                rows = [row, *upcoming]
            checkers.append(MusicBrainzChecker(self.musicbrainz, rows, selected_mbid=selected_mbid))
        if selected_mbid:
            return checkers
        if settings.discogs_index is not None:
            checkers.append(DiscogsChecker(settings.discogs_index))
        if self.audiodb is not None:
            checkers.append(AudioDBChecker(self.audiodb))
        return checkers
