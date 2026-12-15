"""Verify omitted track-version suffixes against a specific MusicBrainz release."""

import re
from typing import Any
from uuid import UUID

from fingerprint_server.core.musicbrainz.client import MusicBrainzClient
from fingerprint_server.core.musicbrainz.matching import (
    _matches_album,
    _metadata_matches,
    _normalized_name,
)


async def barcode_release(
    client: MusicBrainzClient, metadata: dict[str, Any]
) -> dict[str, str] | None:
    """Return a uniquely identified release for a submitted barcode."""
    barcode, album = metadata.get("album_barcode"), metadata.get("album")
    if not isinstance(barcode, str) or not barcode.strip("0"):
        return None
    if not isinstance(album, str) or not album.strip():
        return None
    payload = barcode.lstrip("0")
    variants = {payload.zfill(size) for size in (8, 12, 13, 14, 15) if len(payload) <= size}
    response = await client.lookup(
        "release_search",
        "(" + " OR ".join(f"barcode:{item}" for item in sorted(variants)) + ")",
    )
    if response["status"] != "resolved" or not response["complete"]:
        return None
    releases = {
        item["id"]: item for item in response["releases"] if item["barcode"].lstrip("0") == payload
    }
    return next(iter(releases.values())) if len(releases) == 1 else None


async def release_track_matches(
    client: MusicBrainzClient, recording: dict[str, Any], metadata: dict[str, Any]
) -> bool:
    """Confirm an omitted recording suffix using an exact release track."""
    title = recording.get("title")
    submitted = metadata.get("title")
    disc, number = metadata.get("disc_number"), metadata.get("track_number")
    mbid, isrc, album = (
        metadata.get("recording_mbid"),
        metadata.get("isrc"),
        metadata.get("album"),
    )
    if (
        not isinstance(title, str)
        or not isinstance(submitted, str)
        or not (isinstance(mbid, str) or isinstance(isrc, str))
        or type(disc) is not int
        or type(number) is not int
        or not isinstance(album, str)
        or recording.get("disambiguation")
    ):
        return False
    suffix = re.fullmatch(r"(.+?)\s+\(([^()]+)\)", title)
    if (
        not suffix
        or _normalized_name(submitted) != _normalized_name(suffix[1])
        or (isinstance(mbid, str) and str(UUID(mbid)) != recording["id"])
        or not _metadata_matches({**recording, "title": suffix[1]}, metadata, contextual=True)
        or not any(_matches_album(album, name) for name in recording["albums"])
    ):
        return False
    if not mbid:
        if not isinstance(isrc, str) or isrc.upper() not in (recording["isrcs"] or []):
            return False
        response = await client.lookup("isrc", isrc.upper())
        if (
            response["status"] != "resolved"
            or not response["complete"]
            or {item["id"] for item in response["recordings"]} != {recording["id"]}
        ):
            return False
    release = await barcode_release(client, metadata)
    if not release:
        return False
    if metadata.get("release_mbid") and str(UUID(metadata["release_mbid"])) != release["id"]:
        return False
    result = await client.lookup("release_tracks", release["id"])
    if (
        result["status"] != "resolved"
        or result["id"] != release["id"]
        or result["barcode"].lstrip("0") != metadata["album_barcode"].lstrip("0")
        or (
            metadata.get("release_group_mbid")
            and str(UUID(metadata["release_group_mbid"])) != result["group_id"]
        )
    ):
        return False
    tracks = [
        track
        for track in result["tracks"]
        if track["disc"] == disc and track["position"] == number and track["number"] == str(number)
    ]
    return (
        len(tracks) == 1
        and tracks[0]["recording_id"] == recording["id"]
        and _normalized_name(tracks[0]["title"])
        in {_normalized_name(title), _normalized_name(submitted)}
        and type(tracks[0]["length"]) is int
        and abs(tracks[0]["length"] - metadata["duration"] * 1000) <= 2000
    )
