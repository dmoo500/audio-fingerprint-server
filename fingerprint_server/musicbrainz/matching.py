"""Metadata matching and search helpers for MusicBrainz verification."""

import math
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID

from fingerprint_server.album_names import album_lookup_names


def _normalized_name(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKD", value.lower()) if char.isalnum())


def _release_evidence(recording: dict[str, Any], metadata: dict[str, Any]) -> bool:
    """Match the supplied release and group against the same MusicBrainz release."""
    release = str(UUID(value)) if (value := metadata.get("release_mbid")) else None
    group = str(UUID(value)) if (value := metadata.get("release_group_mbid")) else None
    return any(
        (not release or release == release_id) and (not group or group == group_id)
        for release_id, group_id in recording["release_ids"]
    )


def _metadata_matches(
    recording: dict[str, Any], metadata: dict[str, Any], *, contextual: bool = False
) -> bool:
    """Require exact normalized credits/title, explicit duration and no version ambiguity."""
    title = metadata.get("title")
    artists = metadata.get("artists")
    duration = metadata.get("duration")
    length = recording.get("length")
    credits = recording.get("artists", [])
    if (
        not isinstance(title, str)
        or not _normalized_name(title)
        or not isinstance(artists, list)
        or not artists
        or any(not isinstance(artist, str) or not _normalized_name(artist) for artist in artists)
        or isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration <= 0
        or type(length) is not int
        or abs(length - duration * 1000) > 2000
    ):
        return False
    version = recording.get("disambiguation", "")
    if contextual:
        expected = {_normalized_name(artist) for artist in artists}
        alternatives = recording["credit_names"]
        if len(artists) != len(alternatives) or not all(
            _normalized_name(artist) in {_normalized_name(name) for name in names}
            for artist, names in zip(artists, alternatives, strict=True)
        ):
            if expected != {_normalized_name(name) for name in credits}:
                return False
        candidate_title = recording.get("title", "")
        return bool(candidate_title) and _normalized_name(title) == _normalized_name(
            f"{candidate_title} {version}"
            if version and not _normalized_name(candidate_title).endswith(_normalized_name(version))
            else candidate_title
        )
    if version != "":
        return False
    return _normalized_name(title) == _normalized_name(recording.get("title", "")) and {
        _normalized_name(artist) for artist in artists
    } == {_normalized_name(artist) for artist in credits}


def _search_phrase(value: str) -> str:
    return '"' + re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", value) + '"'


def _matches_text(left: str, right: str) -> bool:
    """Compare names using a lightweight approximation of MA's loose comparison."""
    left, right = left.strip().lower(), right.strip().lower()
    if not left or not right or abs(len(left) - len(right)) > 4:
        return False
    left = left.replace(" & ", " and ")
    right = right.replace(" & ", " and ")
    normalized_left = _normalized_name(left)
    normalized_right = _normalized_name(right)
    if normalized_left == normalized_right:
        return True
    accuracy = 0.9 if len(left) + len(right) > 18 else 0.8
    return SequenceMatcher(a=left, b=right).ratio() > accuracy


def _matches_album(album: str, release: str) -> bool:
    """Compare an album using existing fuzzy matching and exact edition-free variants."""
    names = album_lookup_names(album)
    return _matches_text(names[0], release) or (
        len(names) > 1 and _normalized_name(names[1]) == _normalized_name(release)
    )


def _barcode_album_matches(album: str, release: str) -> bool:
    """Compare album names for a uniquely identified barcode release."""
    if _matches_album(album, release):
        return True
    for short, long in ((album, release), (release, album)):
        base, separator, subtitle = long.rpartition(":")
        if (
            separator
            and subtitle.strip()
            and _normalized_name(base)
            and _normalized_name(short) == _normalized_name(base)
        ):
            return True
    return False


def _live_album_matches(recording: dict[str, Any], metadata: dict[str, Any]) -> bool:
    """Match the specific live-album disambiguation against the supplied album."""
    album = metadata.get("album")
    version = recording.get("disambiguation", "")
    if not isinstance(album, str) or not re.search(r"\blive\b", album, re.IGNORECASE):
        return False
    live = re.fullmatch(r"\s*live\s*,\s*(.+?)\s*", version, re.IGNORECASE)
    return bool(
        live
        and _normalized_name(live[1]) == _normalized_name(album)
        and _metadata_matches({**recording, "disambiguation": ""}, metadata, contextual=True)
    )


def recording_matches(recording: dict[str, Any], metadata: dict[str, Any]) -> bool:
    """Match a reused ISRC against supplied title, artists and available duration."""
    title = metadata.get("title")
    artists = metadata.get("artists")
    if not isinstance(title, str) or not isinstance(artists, list) or not artists:
        return False
    candidate_title = recording.get("title")
    candidate_artists = recording.get("artist_names", recording.get("artists", []))
    if not isinstance(candidate_title, str) or not _matches_text(title, candidate_title):
        return False
    if not any(
        isinstance(artist, str) and isinstance(candidate, str) and _matches_text(artist, candidate)
        for artist in artists
        for candidate in candidate_artists
    ):
        return False
    length = recording.get("length")
    duration = metadata.get("duration")
    return length is None or duration is None or abs(length - duration * 1000) <= 8000


def _audiodb_candidate(candidate: dict[str, Any], metadata: dict[str, Any]) -> str | None:
    """Accept an exact TheAudioDB candidate only as a recording lookup hint."""
    for field, expected in (
        ("strTrack", metadata["title"]),
        ("strArtist", metadata["artists"][0]),
        ("strAlbum", metadata["album"]),
    ):
        value = candidate.get(field)
        if (
            not isinstance(value, str)
            or len(value) > 500
            or not _normalized_name(value)
            or _normalized_name(value) != _normalized_name(expected)
        ):
            return None
    length = candidate.get("intDuration")
    if isinstance(length, str) and len(length) <= 10 and length.isascii() and length.isdigit():
        length = int(length)
    if type(length) is not int or length <= 0 or abs(length - metadata["duration"] * 1000) > 2000:
        return None
    isrc = candidate.get("strISRC")
    if isrc and (
        not isinstance(isrc, str)
        or (metadata.get("isrc") and isrc.upper() != metadata["isrc"].upper())
    ):
        return None
    identifier = candidate.get("strMusicBrainzID")
    if not isinstance(identifier, str) or len(identifier) > 36:
        return None
    try:
        return str(UUID(identifier))
    except ValueError:
        return None
