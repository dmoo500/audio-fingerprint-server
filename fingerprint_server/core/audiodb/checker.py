"""Independent TheAudioDB metadata verification."""

import math
from typing import Any

from fingerprint_server.core.album_names import album_lookup_names
from fingerprint_server.core.audiodb.client import AudioDBClient
from fingerprint_server.core.metadata.base import MetadataChecker, MetadataField
from fingerprint_server.core.musicbrainz.matching import _normalized_name
from fingerprint_server.core.schemas import metadata_searchable


class AudioDBChecker(MetadataChecker):
    """Verify complete metadata independently using TheAudioDB."""

    name = "TheAudioDB"
    optional_fields: frozenset[MetadataField] = frozenset({"isrc", "recording_mbid"})

    def __init__(self, client: AudioDBClient) -> None:
        self.client = client

    async def check_fields(self, metadata: dict[str, Any]) -> bool:
        """Confirm metadata only when a single complete candidate matches."""
        artists = metadata.get("artists")
        title, album, duration = (
            metadata.get("title"),
            metadata.get("album"),
            metadata.get("duration"),
        )
        if (
            not metadata_searchable(metadata)
            or not isinstance(artists, list)
            or len(artists) != 1
            or not isinstance(artists[0], str)
            or not isinstance(title, str)
            or not isinstance(album, str)
            or not _normalized_name(album)
            or isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not math.isfinite(duration)
            or duration <= 0
        ):
            return False
        albums = {_normalized_name(name) for name in album_lookup_names(album)}
        matches = []
        for candidate in await self.client.search(artists[0], title, wait_for_cooldown=False):
            candidate_title = candidate.get("strTrack")
            candidate_artist = candidate.get("strArtist")
            candidate_album = candidate.get("strAlbum")
            length = candidate.get("intDuration")
            if (
                isinstance(length, str)
                and len(length) <= 10
                and length.isascii()
                and length.isdigit()
            ):
                length = int(length)
            if (
                not isinstance(candidate_title, str)
                or _normalized_name(title) != _normalized_name(candidate_title)
                or not isinstance(candidate_artist, str)
                or _normalized_name(artists[0]) != _normalized_name(candidate_artist)
                or not isinstance(candidate_album, str)
                or _normalized_name(candidate_album) not in albums
                or type(length) is not int
                or length <= 0
                or abs(length - duration * 1000) > 2000
            ):
                continue
            if not self.optional_fields_match(
                metadata,
                {
                    "isrc": candidate.get("strISRC"),
                    "recording_mbid": candidate.get("strMusicBrainzID"),
                },
            ):
                return False
            if candidate not in matches:
                matches.append(candidate)
        return len(matches) == 1
