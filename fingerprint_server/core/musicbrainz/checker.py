"""MusicBrainz metadata checker."""

from typing import Any
from uuid import UUID

from fingerprint_server.core.metadata.base import MetadataChecker, MetadataField
from fingerprint_server.core.musicbrainz.errors import MusicBrainzUnavailable
from fingerprint_server.core.musicbrainz.service import MusicBrainzService


class MusicBrainzChecker(MetadataChecker):
    """Verify metadata and identifiers with MusicBrainz."""

    name = "MusicBrainz"
    confirms_recording_mbid = True
    optional_fields: frozenset[MetadataField] = frozenset(
        {
            "isrc",
            "recording_mbid",
            "release_mbid",
            "release_group_mbid",
            "album_barcode",
            "disc_number",
            "track_number",
        }
    )

    def __init__(
        self,
        service: MusicBrainzService,
        rows: list[dict[str, Any]],
        *,
        selected_mbid: str | None = None,
    ) -> None:
        self.service = service
        self.rows = rows
        self.selected_mbid = selected_mbid

    async def check_fields(self, metadata: dict[str, Any]) -> bool:
        """Confirm the submitted fields without consulting other sources."""
        delay = self.service.cooldown_remaining()
        if delay > 0:
            raise MusicBrainzUnavailable(self.service.last_unavailable_status or 503, delay)
        if self.rows:
            await self.service.prefetch(self.rows)
        result = await self.service.verify(metadata, selected_mbid=self.selected_mbid)
        if not (recording_mbid := result.get("recording_mbid")):
            return False
        canonical = str(UUID(recording_mbid))
        response = await self.service.lookup("recording", canonical)
        if response["status"] != "resolved":
            return False
        recording = response["recording"]
        if recording["id"] != canonical:
            return False
        if not await self.service.matches_required_fields(recording, metadata):
            return False
        if not self.service.matches_optional_releases(recording, metadata):
            return False
        return True
