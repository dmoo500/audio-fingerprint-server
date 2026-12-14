"""Rate-limited MusicBrainz lookups, response validation and identifier verification."""

from __future__ import annotations

import json
import logging
import math
import re
from typing import TYPE_CHECKING, Any
from uuid import UUID

from fingerprint_server.album_names import album_lookup_names
from fingerprint_server.musicbrainz.client import MusicBrainzClient
from fingerprint_server.musicbrainz.errors import (
    EnrichmentError as EnrichmentError,
)
from fingerprint_server.musicbrainz.errors import (
    MetadataNotFound,
    MetadataRecordingUnconfirmed,
    MetadataSearchIncompleteRecordings,
    MetadataSearchUnresolved,
    MissingIdentifierVerification,
    RecordingReviewRequired,
    UnresolvableVerification,
    VerificationPending,
)
from fingerprint_server.musicbrainz.errors import (
    MusicBrainzUnavailable as MusicBrainzUnavailable,
)
from fingerprint_server.musicbrainz.matching import (
    _audiodb_candidate,
    _barcode_album_matches,
    _live_album_matches,
    _matches_album,
    _metadata_matches,
    _normalized_name,
    _release_evidence,
    _search_phrase,
    recording_matches,
)
from fingerprint_server.schemas import ISRC_PATTERN, has_metadata_value, metadata_searchable

if TYPE_CHECKING:
    import httpx

    from fingerprint_server.audiodb import AudioDBClient
    from fingerprint_server.database import Storage
    from fingerprint_server.settings import Settings

LOGGER = logging.getLogger(__name__)


class MusicBrainzService(MusicBrainzClient):
    """Verify recording identifiers with bounded, cached and globally paced requests."""

    def __init__(
        self,
        store: Storage,
        settings: Settings,
        client: httpx.AsyncClient,
        audiodb: AudioDBClient | None = None,
    ) -> None:
        super().__init__(store, settings, client)
        self.audiodb = audiodb

    async def prefetch(self, rows: list[dict[str, Any]]) -> None:
        """Fetch positive identifier evidence for up to twenty eligible submissions."""
        identifiers: set[tuple[str, str]] = set()
        for row in rows[:20]:
            try:
                metadata = json.loads(row["document"]).get("metadata", {})
                if not isinstance(metadata, dict):
                    continue
                mbid = metadata.get("recording_mbid")
                if isinstance(mbid, str):
                    identifiers.add(("rid", str(UUID(mbid))))
            except (ValueError, TypeError, AttributeError):
                # The ordinary per-submission parser reports malformed documents.
                continue
        if len(rows) < 2 or len(identifiers) < 2:
            self.batch_recordings.clear()
            self.batch_submissions = {row["id"] for row in rows[:20]}
            return
        query = " OR ".join(f"{kind}:{_search_phrase(key)}" for kind, key in sorted(identifiers))
        response = await self.lookup("batch", query)
        self.batch_recordings.clear()
        self.batch_submissions = {row["id"] for row in rows[:20]}
        if response["status"] != "resolved" or not response["complete"]:
            LOGGER.info(
                "MusicBrainz batch: submissions=%s; identifiers=%s; recordings=%s; "
                "complete=%s; using direct lookups",
                len(self.batch_submissions),
                len(identifiers),
                len(response.get("recordings", [])),
                response.get("complete", False),
            )
            return
        for recording in response["recordings"]:
            if ("rid", recording["id"]) in identifiers and recording["isrcs"] is not None:
                self.batch_recordings[recording["id"]] = recording
        LOGGER.info(
            "MusicBrainz batch: submissions=%s; identifiers=%s; recording_evidence=%s",
            len(self.batch_submissions),
            len(identifiers),
            len(self.batch_recordings),
        )

    async def verify(
        self,
        metadata: dict[str, Any],
        *,
        selected_mbid: str | None = None,
        use_audiodb: bool = True,
    ) -> dict[str, Any]:
        """Verify supplied identifiers and fill only missing, unambiguous fields."""
        mbid = selected_mbid or metadata.get("recording_mbid")
        isrc = metadata.get("isrc")
        recording: dict[str, Any] | None = None
        if mbid:
            try:
                canonical = str(UUID(mbid))
            except (ValueError, TypeError, AttributeError) as err:
                raise UnresolvableVerification("Invalid MusicBrainz recording identifier") from err
            if not metadata.get("album") and not self.batch_recordings.get(canonical, {}).get(
                "album"
            ):
                self.batch_recordings.pop(canonical, None)
            response = await self.lookup("recording", canonical)
            if response["status"] != "resolved":
                if response["status"] == "not found" and not selected_mbid:
                    raise MetadataNotFound("MusicBrainz recording not found")
                raise VerificationPending(f"MusicBrainz recording {response['status']}")
            recording = response["recording"]
            if recording["id"] != canonical:
                raise UnresolvableVerification("MusicBrainz recording identifier conflict")
            if selected_mbid and not await self._confirmed_recording_matches(recording, metadata):
                raise VerificationPending("Selected MusicBrainz recording no longer matches")
        if isrc:
            if not isinstance(isrc, str) or re.fullmatch(ISRC_PATTERN, isrc) is None:
                raise UnresolvableVerification("Invalid MusicBrainz ISRC")
            normalized = isrc.upper()
            response = await self.lookup("isrc", normalized)
            if response["status"] != "resolved":
                if response["status"] != "not found":
                    raise VerificationPending(f"MusicBrainz ISRC {response['status']}")
                if recording is None:
                    recording = await self._resolve_metadata(metadata, use_audiodb=use_audiodb)
                elif not await self._confirmed_recording_matches(recording, metadata):
                    raise MetadataRecordingUnconfirmed(
                        "MusicBrainz ISRC not found; metadata unconfirmed"
                    )
                LOGGER.info(
                    "MusicBrainz recording %s resolved by exact metadata; "
                    "ISRC association remains unconfirmed",
                    recording["id"],
                )
            elif recording:
                candidates = response["recordings"]
                if recording["isrcs"] is None:
                    raise VerificationPending("MusicBrainz recording ISRCs unavailable")
                if normalized not in recording["isrcs"]:
                    raise UnresolvableVerification("MusicBrainz recording and ISRC conflict")
                if not any(item["id"] == recording["id"] for item in candidates):
                    if not response["complete"]:
                        raise VerificationPending("MusicBrainz ISRC recording list incomplete")
                    raise UnresolvableVerification("MusicBrainz recording and ISRC conflict")
            elif not response["complete"] or not response["recordings"]:
                raise VerificationPending("MusicBrainz ISRC ambiguous")
            elif len(response["recordings"]) > 1:
                candidates = {
                    item["id"]: item
                    for item in response["recordings"]
                    if recording_matches(item, metadata)
                }
                if len(candidates) != 1:
                    LOGGER.info(
                        "MusicBrainz confirmed ISRC %s with %s matching recordings; "
                        "retaining supplied metadata without assigning a recording MBID",
                        normalized,
                        len(candidates),
                    )
                    return dict(metadata)
                recording = next(iter(candidates.values()))
            else:
                recording = response["recordings"][0]
        if recording is None:
            recording = await self._resolve_metadata(metadata, use_audiodb=use_audiodb)
        assert recording is not None
        result = dict(metadata)
        for field in ("title", "artists", "album", "recording_mbid"):
            if not has_metadata_value(result.get(field)):
                value = recording["id"] if field == "recording_mbid" else recording.get(field)
                if value:
                    result[field] = value
        isrcs = recording["isrcs"]
        if not result.get("isrc") and isrcs and len(set(isrcs)) == 1:
            result["isrc"] = isrcs[0]
        return result

    async def _resolve_metadata(
        self, metadata: dict[str, Any], *, use_audiodb: bool = True
    ) -> dict[str, Any]:
        """Resolve exactly one complete metadata candidate, then verify its recording lookup."""
        try:
            return await self._search_metadata(metadata)
        except MetadataSearchUnresolved as err:
            if self.audiodb is None or (not use_audiodb and isinstance(err, MetadataNotFound)):
                raise
            album = metadata.get("album")
            title = metadata.get("title")
            artists = metadata.get("artists")
            if (
                not isinstance(album, str)
                or not _normalized_name(album)
                or not isinstance(title, str)
                or not isinstance(artists, list)
                or not artists
                or not isinstance(artists[0], str)
            ):
                raise
            candidates = await self.audiodb.search(artists[0], title)
            identifiers = {
                identifier
                for candidate in candidates
                if (identifier := _audiodb_candidate(candidate, metadata)) is not None
            }
            if len(identifiers) != 1:
                raise
            identifier = next(iter(identifiers))
            response = await self.lookup("recording", identifier, use_batch=False)
            if response["status"] != "resolved":
                raise
            recording = response["recording"]
            if (
                recording["id"] != identifier
                or not _metadata_matches(recording, metadata, contextual=True)
                or not any(
                    _normalized_name(album) == _normalized_name(name)
                    for name in recording["albums"]
                )
                or (
                    (metadata.get("release_mbid") or metadata.get("release_group_mbid"))
                    and not _release_evidence(recording, metadata)
                )
            ):
                raise
            LOGGER.info("MusicBrainz recording %s resolved using TheAudioDB candidate", identifier)
            return recording

    async def _search_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        """Resolve a candidate using MusicBrainz metadata search."""
        title, artists = metadata.get("title"), metadata.get("artists")
        if not metadata_searchable(metadata):
            if not metadata.get("isrc") and not metadata.get("recording_mbid"):
                raise MissingIdentifierVerification("MusicBrainz identifier unavailable")
            raise VerificationPending("MusicBrainz ISRC not found; search metadata incomplete")
        assert isinstance(title, str) and isinstance(artists, list)
        title_clause = f"recording:{_search_phrase(title)}"
        if versioned := re.fullmatch(r"(.+?)\s+\([^()]+\)", title):
            title_clause = f"({title_clause} OR recording:{_search_phrase(versioned[1])})"
        query = " AND ".join(
            [title_clause] + [f"artist:{_search_phrase(artist)}" for artist in artists]
        )
        album = metadata.get("album")
        barcode_release = None
        if not metadata.get("release_mbid") and not metadata.get("release_group_mbid"):
            barcode_release = await self._barcode_release(metadata)
            if barcode_release:
                metadata = {**metadata, "release_mbid": barcode_release}
        scope = [
            f"{field}:{UUID(value)}"
            for key, field in (("release_mbid", "reid"), ("release_group_mbid", "rgid"))
            if (value := metadata.get(key))
        ]
        if scope:
            # Search responses can omit releases without saying the list is incomplete.
            scoped = await self.lookup("search", " AND ".join([query, *scope]))
            if scoped["status"] == "resolved" and scoped["complete"]:
                if (
                    not barcode_release
                    and metadata.get("album_barcode")
                    and any(_live_album_matches(item, metadata) for item in scoped["recordings"])
                ):
                    barcode_release = await self._barcode_release(metadata)
                    if barcode_release and (
                        not metadata.get("release_mbid")
                        or str(UUID(metadata["release_mbid"])) == barcode_release
                    ):
                        metadata = {**metadata, "release_mbid": barcode_release}
                    else:
                        barcode_release = None
                matches = {
                    item["id"]
                    for item in scoped["recordings"]
                    if _metadata_matches(item, metadata, contextual=True)
                    or (barcode_release and _live_album_matches(item, metadata))
                }
                if len(matches) == 1:
                    identifier = next(iter(matches))
                    hydrated = await self.lookup("recording", identifier)
                    if (
                        hydrated["status"] == "resolved"
                        and hydrated["recording"]["id"] == identifier
                        and (
                            _metadata_matches(hydrated["recording"], metadata, contextual=True)
                            or (
                                barcode_release
                                and _live_album_matches(hydrated["recording"], metadata)
                            )
                        )
                        and _release_evidence(hydrated["recording"], metadata)
                    ):
                        LOGGER.info(
                            "MusicBrainz recording %s resolved by release scope", identifier
                        )
                        return hydrated["recording"]
        response = await self.lookup("search", query)
        duration = metadata.get("duration")
        if (
            response["status"] == "resolved"
            and not response["complete"]
            and not isinstance(duration, bool)
            and isinstance(duration, (int, float))
            and math.isfinite(duration)
            and duration > 0
        ):
            lower = max(0, math.ceil(duration * 1000 - 2000))
            upper = math.floor(duration * 1000 + 2000)
            narrowed = await self.lookup("search_expanded", f"{query} AND dur:[{lower} TO {upper}]")
            if narrowed["status"] == "resolved" and narrowed["complete"]:
                response = narrowed
        if response["status"] == "not found" and response.get("complete") is True:
            raise MetadataNotFound("MusicBrainz metadata search found no matching recording")
        if response["status"] != "resolved" or not response["complete"]:
            if (
                response["status"] == "resolved"
                and not scope
                and isinstance(album, str)
                and _normalized_name(album)
            ):
                if recording := await self._search_album(query, album, metadata):
                    return recording
            raise MetadataSearchUnresolved("MusicBrainz metadata search missing or incomplete")
        candidates = {
            candidate["id"]: candidate
            for candidate in response["recordings"]
            if _metadata_matches(candidate, metadata, contextual=True)
        }
        if not candidates:
            if any(
                not candidate.get("title")
                or not candidate["artists"]
                or not candidate.get("length")
                for candidate in response["recordings"]
            ):
                raise MetadataSearchIncompleteRecordings(
                    "MusicBrainz metadata search has incomplete recordings"
                )
            raise MetadataNotFound("MusicBrainz metadata search found no matching recording")
        album = metadata.get("album")
        has_release_hint = bool(metadata.get("release_mbid") or metadata.get("release_group_mbid"))
        album_candidates = {
            key: candidate
            for key, candidate in candidates.items()
            if (
                _release_evidence(candidate, metadata)
                if has_release_hint
                else isinstance(album, str)
                and any(_matches_album(album, name) for name in candidate["albums"])
            )
        }
        # A partial release list cannot rule out a competing recording on the same album.
        use_album = bool(album_candidates) and all(
            candidate["albums_complete"] for candidate in candidates.values()
        )
        if (
            len(candidates) > 1
            and album_candidates
            and not use_album
            and not has_release_hint
            and isinstance(album, str)
        ):
            if recording := await self._search_album(query, album, metadata, set(candidates)):
                return recording
        if use_album:
            candidates = album_candidates
        if len(candidates) > 1:
            raise RecordingReviewRequired(
                [
                    {
                        **{
                            key: candidate.get(key)
                            for key in (
                                "id",
                                "title",
                                "artists",
                                "length",
                                "disambiguation",
                                "earliest_album",
                            )
                        },
                        "albums": candidate["review_albums"],
                        "other_releases": candidate["review_releases"],
                    }
                    for candidate in candidates.values()
                ]
            )
        identifier = next(iter(candidates))
        hydrated = await self.lookup("recording", identifier)
        if (
            hydrated["status"] != "resolved"
            or hydrated["recording"]["id"] != identifier
            or not _metadata_matches(hydrated["recording"], metadata, contextual=True)
            or (
                use_album
                and not (
                    _release_evidence(hydrated["recording"], metadata)
                    if has_release_hint
                    else isinstance(album, str)
                    and any(_matches_album(album, name) for name in hydrated["recording"]["albums"])
                )
            )
        ):
            message = "MusicBrainz metadata search recording not confirmed"
            if hydrated["status"] == "resolved" and (
                hydrated["recording"]["id"] != identifier
                or (
                    use_album
                    and has_release_hint
                    and not _release_evidence(hydrated["recording"], metadata)
                )
            ):
                raise VerificationPending(message)
            raise MetadataRecordingUnconfirmed(message)
        LOGGER.info("MusicBrainz recording %s resolved by exact metadata", identifier)
        return hydrated["recording"]

    async def _search_album(
        self,
        query: str,
        album: str,
        metadata: dict[str, Any],
        candidate_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        album_names = {_normalized_name(name) for name in album_lookup_names(album)}
        for variant in album_lookup_names(album):
            scoped = await self.lookup("search", f"{query} AND release:{_search_phrase(variant)}")
            if scoped["status"] == "not found" and scoped.get("complete"):
                continue
            if scoped["status"] != "resolved" or not scoped["complete"]:
                return None
            matches = {
                item["id"]: item
                for item in scoped["recordings"]
                if _metadata_matches(item, metadata, contextual=True)
            }
            if len(matches) != 1:
                return None
            identifier, candidate = next(iter(matches.items()))
            if candidate_ids is not None and identifier not in candidate_ids:
                return None
            hydrated = await self.lookup("recording", identifier)
            if (
                hydrated["status"] != "resolved"
                or hydrated["recording"]["id"] != identifier
                or not _metadata_matches(hydrated["recording"], metadata, contextual=True)
            ):
                return None
            recording = hydrated["recording"]
            if not any(_normalized_name(name) in album_names for name in recording["albums"]) and (
                recording["albums_complete"]
                or not any(_normalized_name(name) in album_names for name in candidate["albums"])
            ):
                return None
            LOGGER.info("MusicBrainz recording %s resolved by album search", identifier)
            return recording
        return None

    async def _barcode_release(self, metadata: dict[str, Any]) -> str | None:
        barcode, album = metadata.get("album_barcode"), metadata.get("album")
        if not isinstance(barcode, str) or not isinstance(album, str) or not album.strip():
            return None
        payload = barcode.lstrip("0")
        variants = {payload.zfill(size) for size in (8, 12, 13, 14, 15) if len(payload) <= size}
        response = await self.lookup(
            "release_search",
            "(" + " OR ".join(f"barcode:{item}" for item in sorted(variants)) + ")",
        )
        if response["status"] != "resolved" or not response["complete"]:
            return None
        releases = {
            item["id"]: item["title"]
            for item in response["releases"]
            if item["barcode"].lstrip("0") == payload
        }
        if len(releases) != 1:
            return None
        release_id, release_title = next(iter(releases.items()))
        return release_id if _barcode_album_matches(album, release_title) else None

    async def _confirmed_recording_matches(
        self, recording: dict[str, Any], metadata: dict[str, Any]
    ) -> bool:
        if _metadata_matches(recording, metadata, contextual=True):
            return True
        if not _live_album_matches(recording, metadata):
            return False
        release_id = await self._barcode_release(metadata)
        if not release_id or (
            metadata.get("release_mbid") and str(UUID(metadata["release_mbid"])) != release_id
        ):
            return False
        return _release_evidence(recording, {**metadata, "release_mbid": release_id})
