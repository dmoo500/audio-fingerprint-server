"""Local Discogs metadata matching and index generation."""

from __future__ import annotations

import gzip
import logging
import os
import shutil
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import quote

from audio_fingerprint import MAX_DURATION

from fingerprint_server.album_names import album_lookup_names
from fingerprint_server.async_utils import run_sync
from fingerprint_server.musicbrainz import (
    MetadataNotFound,
    MetadataRecordingUnconfirmed,
    MetadataSearchIncompleteRecordings,
    MusicBrainzService,
    RecordingReviewRequired,
    _normalized_name,
)
from fingerprint_server.schemas import metadata_searchable

LOGGER = logging.getLogger(__name__)
INDEX_VERSION = 1
INDEX_APPLICATION_ID = 0x44495343


class DiscogsUnavailable(Exception):
    """A local Discogs lookup must be retried later."""


def _duration(value: str) -> int | None:
    parts = value.strip().split(":")
    if len(parts) not in (2, 3) or not all(
        len(part) <= 9 and part.isascii() and part.isdecimal() for part in parts
    ):
        return None
    numbers = [int(part) for part in parts]
    if any(part >= 60 for part in numbers[1:]):
        return None
    result = 0
    for part in numbers:
        result = result * 60 + part
    return result if 0 < result <= MAX_DURATION + 2 else None


def _artists(elements: list[ET.Element]) -> str:
    return "\x1f".join(sorted({_normalized_name(item.text or "") for item in elements} - {""}))


def _validate_index(db: sqlite3.Connection) -> None:
    if (
        db.execute("PRAGMA application_id").fetchone()[0] != INDEX_APPLICATION_ID
        or db.execute("PRAGMA user_version").fetchone()[0] != INDEX_VERSION
    ):
        raise ValueError("Unsupported Discogs index")


def build_index(dump: Path, destination: Path, *, minimum_free_bytes: int = 0) -> int:
    """Build and atomically replace a local index from a complete Discogs release dump."""
    if dump.resolve() == destination.resolve():
        raise ValueError("Discogs dump and index must be different files")
    if destination.exists():
        uri = f"file:{quote(str(destination.resolve()))}?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            _validate_index(db)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(fd)
    temporary = Path(filename)
    count = 0
    skipped = 0
    try:
        with sqlite3.connect(temporary) as db, gzip.open(dump, "rb") as source:
            db.execute(
                "CREATE TABLE tracks (title TEXT NOT NULL, artists TEXT NOT NULL, "
                "album TEXT NOT NULL, duration INTEGER NOT NULL, "
                "PRIMARY KEY(title,artists,album,duration)) WITHOUT ROWID"
            )
            parser = ET.iterparse(source, events=("start", "end"))
            _, root = next(parser)
            if root.tag != "releases":
                raise ValueError("Not a Discogs release dump")
            releases = 0
            for event, release in parser:
                if event != "end" or release.tag != "release":
                    continue
                releases += 1
                if (
                    minimum_free_bytes
                    and releases % 1000 == 0
                    and shutil.disk_usage(destination.parent).free < minimum_free_bytes
                ):
                    raise OSError("Insufficient free space while building Discogs index")
                album = _normalized_name(release.findtext("title", ""))
                release_artists = _artists(release.findall("artists/artist/name"))
                for track in release.findall("tracklist/track"):
                    title = _normalized_name(track.findtext("title", ""))
                    artists = _artists(track.findall("artists/artist/name")) or release_artists
                    duration = _duration(track.findtext("duration", ""))
                    if album and title and artists and duration:
                        db.execute(
                            "INSERT OR IGNORE INTO tracks VALUES(?,?,?,?)",
                            (title, artists, album, duration),
                        )
                    else:
                        skipped += 1
                root.clear()
            count = db.execute("SELECT count(*) FROM tracks").fetchone()[0]
            if not count:
                raise ValueError("Discogs release dump has no usable tracks")
            db.execute(f"PRAGMA application_id={INDEX_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={INDEX_VERSION}")
            db.commit()
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Discogs index integrity check failed")
        os.replace(temporary, destination)
        LOGGER.info("Built Discogs index: %s distinct matches; %s skipped tracks", count, skipped)
    finally:
        temporary.unlink(missing_ok=True)
    return count


def matches(index: Path, metadata: dict[str, Any]) -> bool:
    """Check title, artist credits, album and duration against the local Discogs index."""
    title, artists, album, duration = (
        metadata.get("title"),
        metadata.get("artists"),
        metadata.get("album"),
        metadata.get("duration"),
    )
    if (
        not metadata_searchable(metadata)
        or not isinstance(title, str)
        or not isinstance(album, str)
        or not isinstance(artists, list)
        or any(not isinstance(artist, str) or not _normalized_name(artist) for artist in artists)
        or not isinstance(duration, (int, float))
    ):
        return False
    title = _normalized_name(title)
    albums = tuple(_normalized_name(value) for value in album_lookup_names(album))
    if not title or not albums[0]:
        return False
    album_without_edition = albums[-1]
    credits = "\x1f".join(sorted({_normalized_name(artist) for artist in artists}))
    uri = f"file:{quote(str(index.resolve()))}?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        _validate_index(db)
        return (
            db.execute(
                "SELECT 1 FROM tracks WHERE title=? AND artists=? AND album IN (?,?) "
                "AND duration BETWEEN ? AND ? LIMIT 1",
                (title, credits, albums[0], album_without_edition, duration - 2, duration + 2),
            ).fetchone()
            is not None
        )


async def verify_metadata(
    musicbrainz: MusicBrainzService,
    index: Path | None,
    metadata: dict[str, Any],
    selected_mbid: str | None,
) -> tuple[dict[str, Any], bool]:
    """Verify metadata with MusicBrainz, then optionally a local Discogs index."""
    try:
        result = await musicbrainz.verify(
            metadata, selected_mbid=selected_mbid, use_audiodb=index is None
        )
        return result, False
    except (
        MetadataNotFound,
        MetadataRecordingUnconfirmed,
        MetadataSearchIncompleteRecordings,
        RecordingReviewRequired,
    ) as err:
        if index is None or (selected_mbid and not isinstance(err, MetadataNotFound)):
            raise
        try:
            found = await run_sync(matches, index, metadata)
        except (OSError, sqlite3.Error, ValueError) as index_error:
            raise DiscogsUnavailable("Discogs index unavailable") from index_error
        if found:
            result = dict(metadata)
            result.pop("recording_mbid", None)
            return result, True
        if not isinstance(err, MetadataNotFound):
            raise
        if musicbrainz.audiodb is None:
            raise
        return await musicbrainz.verify(metadata, selected_mbid=selected_mbid), False
