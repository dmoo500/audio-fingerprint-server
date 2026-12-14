"""Local Discogs index and metadata matching."""

import gzip
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock
from xml.etree.ElementTree import ParseError

import httpx
import pytest
from test_metadata_gate import document, use_schema_fifteen_reverse_layout
from test_musicbrainz_validation import (
    ISRC,
    MBID,
    OTHER,
    online_settings,
    online_store,
    recording,
    run_until_idle,
)

from fingerprint_server.database.sqlite.migrations import DB_SCHEMA_VERSION
from fingerprint_server.discogs import DiscogsUnavailable, build_index, matches, verify_metadata
from fingerprint_server.musicbrainz import (
    MetadataRecordingUnconfirmed,
    MetadataSearchIncompleteRecordings,
    MusicBrainzService,
    MusicBrainzUnavailable,
    RecordingReviewRequired,
    VerificationPending,
)
from fingerprint_server.settings import Settings
from fingerprint_server.worker import Worker

RELEASES = """\
<releases>
  <release id="1">
    <title>Album</title>
    <artists><artist><name>Example Artist</name></artist></artists>
    <tracklist>
      <track><title>A Song</title><duration>3:10</duration></track>
      <track><title>Other Song</title><duration></duration></track>
      <track><title>Invalid Duration</title><duration>99999999999999999999999:00</duration></track>
    </tracklist>
  </release>
</releases>
"""


def test_discogs_settings_require_musicbrainz(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured fallback cannot run without MusicBrainz verification."""
    monkeypatch.setenv("FP_UPLOAD_KEY", "u" * 24)
    monkeypatch.setenv("FP_READ_KEY", "r" * 24)
    monkeypatch.setenv("FP_DISCOGS_INDEX", "")
    assert Settings().discogs_index is None
    monkeypatch.setenv("FP_DISCOGS_INDEX", "/data/discogs.sqlite")
    with pytest.raises(ValueError, match="requires MusicBrainz verification"):
        Settings()
    monkeypatch.setenv("FP_MUSICBRAINZ_ENABLED", "true")
    monkeypatch.setenv("FP_MUSICBRAINZ_CONTACT", "test@example.org")
    assert Settings().discogs_index == Path("/data/discogs.sqlite")


def test_index_matches_complete_track_metadata(tmp_path: Path) -> None:
    """A complete matching track is found without requiring an ISRC or MBID."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    dump.write_bytes(gzip.compress(RELEASES.encode()))
    assert build_index(dump, index) == 1
    metadata = {
        "title": "A SONG",
        "artists": ["Example Artist"],
        "album": "Album",
        "duration": 191.0,
    }
    assert matches(index, metadata)
    for field, value in (
        ("title", "Different Song"),
        ("artists", ["Different Artist"]),
        ("album", "Different Album"),
        ("duration", 193.0),
    ):
        assert not matches(index, {**metadata, field: value})


@pytest.mark.parametrize(
    ("album", "matched"),
    [
        ("Album - Single", True),
        ("Album - EP", True),
        ("Album - single", True),
        ("Album (Single)", True),
        ("Album [EP]", True),
        ("Album (Deluxe Edition)", True),
        ("Album - Expanded Edition", True),
        ("Album [2011 Remastered]", True),
        ("Album (Remastered 2011)", True),
        ("Album (Bonus Track Version)", True),
        ("Album (25th Anniversary Edition)", True),
        ("Album (Deluxe Edition) - Single", True),
        ("Album (Live) - EP", False),
        ("Album (Live) (Deluxe Edition)", False),
        ("Album (Deluxe)", False),
        ("Album Deluxe Edition", False),
        ("Album (Radio Edit)", False),
        ("Album (Rerecorded)", False),
        ("Album (Extended Mix)", False),
        ("Different Album - Single", False),
        ("Album - Remixes", False),
        ("Album - EP - Single", False),
        ("Album [feat. Artist] - Single", False),
    ],
)
def test_discogs_album_format_suffix(tmp_path: Path, album: str, matched: bool) -> None:
    """Only explicitly supported, delimited trailing edition labels are ignored."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    dump.write_bytes(gzip.compress(RELEASES.encode()))
    build_index(dump, index)
    metadata = {
        "title": "A Song",
        "artists": ["Example Artist"],
        "album": album,
        "duration": 190.0,
    }
    assert matches(index, metadata) is matched


def test_failed_import_preserves_existing_index(tmp_path: Path) -> None:
    """An incomplete new dump never replaces a previously usable index."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    dump.write_bytes(gzip.compress(RELEASES.encode()))
    build_index(dump, index)
    dump.write_bytes(gzip.compress(b"<releases><release>"))
    with pytest.raises(ParseError):
        build_index(dump, index)
    with sqlite3.connect(index) as db:
        assert db.execute("SELECT count(*) FROM tracks").fetchone()[0] == 1
    assert set(tmp_path.iterdir()) == {dump, index}


def test_import_refuses_to_replace_other_files(tmp_path: Path) -> None:
    """The importer refuses to overwrite a dump or an unrelated SQLite database."""
    dump = tmp_path / "releases.xml.gz"
    dump.write_bytes(gzip.compress(RELEASES.encode()))
    with pytest.raises(ValueError, match="different files"):
        build_index(dump, dump)
    other = tmp_path / "other.sqlite"
    with sqlite3.connect(other) as db:
        db.execute("CREATE TABLE important (value TEXT)")
    with pytest.raises(ValueError, match="Unsupported Discogs index"):
        build_index(dump, other)
    with sqlite3.connect(other) as db:
        assert db.execute("SELECT count(*) FROM important").fetchone()[0] == 0


def test_schema_upgrade_preserves_musicbrainz_verification(tmp_path: Path) -> None:
    """Schema 14 verified references remain published after the compatibility upgrade."""
    store = online_store(tmp_path)
    payload = document()
    store.submit("original", json.dumps(payload), 10)
    store.finish("original", "reference", payload["metadata"], [], verified=True)
    with store.connect() as db:
        use_schema_fifteen_reverse_layout(db)
        db.execute("PRAGMA user_version=14")
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        assert tuple(
            db.execute(
                "SELECT publication_ready,verification_version FROM reference_tracks"
            ).fetchone()
        ) == (1, 1)


def test_discogs_publication_cannot_assign_unverified_mbid(tmp_path: Path) -> None:
    """A Discogs-only result cannot become a verified MusicBrainz recording key."""
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"]["recording_mbid"] = MBID
    store.submit("candidate", json.dumps(payload), 10)
    with pytest.raises(ValueError, match="unverified MusicBrainz"):
        store.finish(
            "candidate",
            "reference",
            payload["metadata"],
            [],
            verified=True,
            allow_missing_identifier=True,
        )
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 0


def test_discogs_republication_clears_retained_recording_key(tmp_path: Path) -> None:
    """A withheld reference cannot retain an unconfirmed recording key."""
    store = online_store(tmp_path)
    metadata = {**document()["metadata"], "recording_mbid": MBID}
    store.submit("original", json.dumps(document()), 10)
    store.finish("original", "reference", metadata, [], verified=True)
    with store.connect() as db:
        db.execute("UPDATE reference_tracks SET publication_ready=0")
    store.submit("candidate", json.dumps(document()), 10)
    del metadata["recording_mbid"]
    store.finish(
        "candidate", "reference", metadata, [], verified=True, allow_missing_identifier=True
    )
    with store.connect() as db:
        row = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
    assert "recording_mbid" not in json.loads(row["metadata"])
    assert row["recording_key"] is None


@pytest.mark.parametrize("matched", [True, False])
@pytest.mark.parametrize("supplied_mbid", [True, False])
@pytest.mark.parametrize("album", ["Album", "Album - Single"])
async def test_worker_discogs_fallback_after_musicbrainz_not_found(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    matched: bool,
    supplied_mbid: bool,
    album: str,
) -> None:
    """A matching Discogs track publishes without treating the supplied MBID as verified."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    title = "Title" if matched else "Other"
    dump.write_bytes(
        gzip.compress(
            (
                "<releases><release><title>Album</title>"
                "<artists><artist><name>Artist</name></artist></artists>"
                f"<tracklist><track><title>{title}</title><duration>0:12</duration>"
                "</track></tracklist></release></releases>"
            ).encode()
        )
    )
    build_index(dump, index)
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": album,
        "duration": 12.0,
    }
    if supplied_mbid:
        payload["metadata"]["recording_mbid"] = MBID
    store.submit("candidate", json.dumps(payload), 10)
    configuration = online_settings(tmp_path).model_copy(update={"discogs_index": index})

    def reply(request: httpx.Request) -> httpx.Response:
        if "/recording/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json={"count": 0, "offset": 0, "recordings": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "_wait_until", AsyncMock())
        row = await run_until_idle(worker, store, "candidate")
    assert row["state"] == ("processed" if matched else "pending_metadata"), row
    with store.connect() as db:
        reference = db.execute(
            "SELECT metadata,recording_key,verification_version FROM reference_tracks"
        ).fetchone()
    if matched:
        assert reference is not None
        assert json.loads(reference["metadata"])["album"] == album
        assert "recording_mbid" not in json.loads(reference["metadata"])
        assert reference["recording_key"] is None
        assert reference["verification_version"] == 1
        assert store.match([("0" * 20, 0)])[0]["metadata"]["title"] == "Title"
        store.initialize()
        with store.connect() as db:
            assert db.execute("SELECT publication_ready FROM reference_tracks").fetchone()[0] == 1
    else:
        assert reference is None


async def test_worker_defers_when_discogs_index_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Index errors do not publish or consume a completed pending check."""
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
        "recording_mbid": MBID,
    }
    store.submit("candidate", json.dumps(payload), 10)
    configuration = online_settings(tmp_path).model_copy(
        update={"discogs_index": tmp_path / "missing.sqlite"}
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(404))
    ) as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "_wait_until", AsyncMock())
        row = await run_until_idle(worker, store, "candidate")
    assert row["state"] == "pending_metadata"
    assert row["error"] == "Discogs index unavailable"
    with store.connect() as db:
        assert db.execute("SELECT pending_rechecks FROM submissions").fetchone()[0] == 0


async def test_discogs_does_not_override_an_ambiguous_musicbrainz_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unresolved or incomplete MusicBrainz results do not trigger the fallback."""
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
        "recording_mbid": MBID,
    }
    store.submit("candidate", json.dumps(payload), 10)
    configuration = online_settings(tmp_path).model_copy(
        update={"discogs_index": tmp_path / "missing.sqlite"}
    )
    async with httpx.AsyncClient() as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "prefetch", AsyncMock())
        monkeypatch.setattr(
            worker.musicbrainz,
            "verify",
            AsyncMock(side_effect=VerificationPending("MusicBrainz result ambiguous")),
        )
        row = await run_until_idle(worker, store, "candidate")
    assert row["state"] == "pending_metadata"
    assert row["error"] == "MusicBrainz result ambiguous"


@pytest.mark.parametrize("existing_review", [False, True])
@pytest.mark.parametrize("matched", [False, True])
async def test_discogs_checks_recordings_requiring_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_review: bool, matched: bool
) -> None:
    """A Discogs match publishes without choosing an ambiguous recording."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    title = "Title" if matched else "Other"
    dump.write_bytes(
        gzip.compress(
            (
                "<releases><release><title>Album</title>"
                "<artists><artist><name>Artist</name></artist></artists>"
                f"<tracklist><track><title>{title}</title><duration>0:12</duration>"
                "</track></tracklist></release></releases>"
            ).encode()
        )
    )
    build_index(dump, index)
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
    }
    store.submit("candidate", json.dumps(payload), 10)
    candidates = [{"id": MBID}, {"id": "00000000-0000-4000-8000-000000000002"}]
    configuration = online_settings(tmp_path).model_copy(
        update={"discogs_index": None if existing_review else index}
    )
    async with httpx.AsyncClient() as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "prefetch", AsyncMock())
        verify = AsyncMock(side_effect=RecordingReviewRequired(candidates))
        monkeypatch.setattr(worker.musicbrainz, "verify", verify)
        if existing_review:
            row = await run_until_idle(worker, store, "candidate")
            assert row["state"] == "pending_metadata"
            worker.settings = configuration.model_copy(update={"discogs_index": index})
            store.request_pending_recheck()
        row = await run_until_idle(
            worker,
            store,
            "candidate",
            completed=lambda: verify.await_count >= (2 if existing_review else 1),
        )
    assert row["state"] == ("processed" if matched else "pending_metadata")
    with store.connect() as db:
        reference = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
        review = db.execute(
            "SELECT candidates,selected_mbid FROM musicbrainz_reviews WHERE submission_id=?",
            ("candidate",),
        ).fetchone()
    if matched:
        assert reference is not None
        assert "recording_mbid" not in json.loads(reference["metadata"])
        assert reference["recording_key"] is None
    else:
        assert reference is None
        assert review is not None
        assert json.loads(review["candidates"]) == candidates
        assert review["selected_mbid"] is None


@pytest.mark.parametrize(
    "error",
    [
        RecordingReviewRequired([{"id": MBID}]),
        MetadataSearchIncompleteRecordings("incomplete"),
        MetadataRecordingUnconfirmed("unconfirmed"),
    ],
)
async def test_discogs_does_not_override_a_selected_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: VerificationPending
) -> None:
    """A manually selected recording cannot be replaced by a Discogs-only result."""
    async with httpx.AsyncClient() as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "verify", AsyncMock(side_effect=error))
        with pytest.raises(type(error)):
            await verify_metadata(service, tmp_path / "missing.sqlite", {}, MBID)


async def test_review_discogs_index_failure_does_not_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable Discogs index does not confirm ambiguous metadata."""
    async with httpx.AsyncClient() as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(
            service, "verify", AsyncMock(side_effect=RecordingReviewRequired([{"id": MBID}]))
        )
        metadata = {"title": "Title", "artists": ["Artist"], "album": "Album", "duration": 12}
        with pytest.raises(DiscogsUnavailable):
            await verify_metadata(service, tmp_path / "missing.sqlite", metadata, None)


async def test_discogs_fallback_after_musicbrainz_returns_multiple_recordings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple matching MusicBrainz recordings can be published using Discogs metadata."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    dump.write_bytes(
        gzip.compress(
            b"<releases><release><title>Album</title>"
            b"<artists><artist><name>Artist</name></artist></artists>"
            b"<tracklist><track><title>Title</title><duration>0:12</duration>"
            b"</track></tracklist></release></releases>"
        )
    )
    build_index(dump, index)
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12,
    }
    store.submit("candidate", json.dumps(payload), 10)

    def reply(request: httpx.Request) -> httpx.Response:
        assert "query" in request.url.params
        candidates = [
            {**recording(identifier), "length": 12000, "isrcs": []} for identifier in (MBID, OTHER)
        ]
        return httpx.Response(200, json={"count": 2, "offset": 0, "recordings": candidates})

    configuration = online_settings(tmp_path).model_copy(update={"discogs_index": index})
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "_wait_until", AsyncMock())
        row = await run_until_idle(worker, store, "candidate")
    assert row["state"] == "processed"
    with store.connect() as db:
        reference = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
        assert "recording_mbid" not in json.loads(reference["metadata"])
        assert reference["recording_key"] is None


@pytest.mark.parametrize("status", [429, 503])
async def test_discogs_does_not_override_musicbrainz_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Rate limits and outages are not treated as missing recordings."""
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status))
    ) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", AsyncMock())
        with pytest.raises(MusicBrainzUnavailable) as error:
            await verify_metadata(
                service,
                tmp_path / "missing.sqlite",
                {"recording_mbid": MBID},
                None,
            )
    assert error.value.status == status


@pytest.mark.parametrize("index_state", ["matching", "not_matching", "disabled", "unavailable"])
async def test_discogs_fallback_for_incomplete_musicbrainz_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index_state: str
) -> None:
    """Incomplete MusicBrainz recordings need an independent Discogs match."""
    index = tmp_path / "discogs.sqlite"
    if index_state in ("matching", "not_matching"):
        dump = tmp_path / "releases.xml.gz"
        title = "Title" if index_state == "matching" else "Different"
        dump.write_bytes(
            gzip.compress(
                (
                    "<releases><release><title>Album</title>"
                    "<artists><artist><name>Artist</name></artist></artists>"
                    f"<tracklist><track><title>{title}</title><duration>0:12</duration>"
                    "</track></tracklist></release></releases>"
                ).encode()
            )
        )
        build_index(dump, index)
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
    }
    store.submit("candidate", json.dumps(payload), 10)
    configuration = online_settings(tmp_path).model_copy(
        update={"discogs_index": None if index_state == "disabled" else index}
    )
    response = {
        "count": 1,
        "offset": 0,
        "recordings": [{"id": MBID, "title": "Title", "artist-credit": [{"name": "Artist"}]}],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=response))
    ) as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "_wait_until", AsyncMock())
        row = await run_until_idle(worker, store, "candidate")
    if index_state == "matching":
        assert row["state"] == "processed"
        with store.connect() as db:
            reference = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
        assert "recording_mbid" not in json.loads(reference["metadata"])
        assert reference["recording_key"] is None
    else:
        assert row["state"] == "pending_metadata"
        assert row["error"] == (
            "Discogs index unavailable"
            if index_state == "unavailable"
            else "MusicBrainz metadata search has incomplete recordings"
        )


@pytest.mark.parametrize("source", ["supplied_mbid", "metadata_search"])
@pytest.mark.parametrize("index_state", ["matching", "not_matching", "disabled", "unavailable"])
async def test_discogs_fallback_for_unconfirmed_musicbrainz_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, index_state: str
) -> None:
    """Discogs can confirm metadata when the MusicBrainz recording cannot."""
    index = tmp_path / "discogs.sqlite"
    if index_state in ("matching", "not_matching"):
        dump = tmp_path / "releases.xml.gz"
        title = "Title" if index_state == "matching" else "Other"
        dump.write_bytes(
            gzip.compress(
                (
                    "<releases><release><title>Album</title>"
                    "<artists><artist><name>Artist</name></artist></artists>"
                    f"<tracklist><track><title>{title}</title><duration>0:12</duration>"
                    "</track></tracklist></release></releases>"
                ).encode()
            )
        )
        build_index(dump, index)
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
        "isrc": ISRC,
    }
    if source == "supplied_mbid":
        payload["metadata"]["recording_mbid"] = MBID
    store.submit("candidate", json.dumps(payload), 10)
    configuration = online_settings(tmp_path).model_copy(
        update={"discogs_index": None if index_state == "disabled" else index}
    )

    def reply(request: httpx.Request) -> httpx.Response:
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if "/recording/" in request.url.path:
            return httpx.Response(200, json={**recording(), "title": "Different", "length": 12000})
        return httpx.Response(
            200,
            json={
                "count": 1,
                "offset": 0,
                "recordings": [{**recording(), "length": 12000}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "_wait_until", AsyncMock())
        row = await run_until_idle(worker, store, "candidate")
    assert row["state"] == ("processed" if index_state == "matching" else "pending_metadata")
    with store.connect() as db:
        reference = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
    if index_state == "matching":
        assert reference is not None
        assert "recording_mbid" not in json.loads(reference["metadata"])
        assert reference["recording_key"] is None
    else:
        assert reference is None
        assert row["error"] == (
            "Discogs index unavailable"
            if index_state == "unavailable"
            else (
                "MusicBrainz ISRC not found; metadata unconfirmed"
                if source == "supplied_mbid"
                else "MusicBrainz metadata search recording not confirmed"
            )
        )


async def test_discogs_does_not_override_confirmed_identifier_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discogs cannot resolve a definite MusicBrainz identifier conflict."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    dump.write_bytes(
        gzip.compress(
            b"<releases><release><title>Album</title>"
            b"<artists><artist><name>Artist</name></artist></artists>"
            b"<tracklist><track><title>Title</title><duration>0:12</duration>"
            b"</track></tracklist></release></releases>"
        )
    )
    build_index(dump, index)
    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
        "recording_mbid": MBID,
        "isrc": ISRC,
    }
    store.submit("candidate", json.dumps(payload), 10)

    def reply(request: httpx.Request) -> httpx.Response:
        if "/recording/" in request.url.path:
            return httpx.Response(200, json={**recording(), "isrcs": []})
        return httpx.Response(200, json={"isrc": ISRC, "recordings": [recording()]})

    configuration = online_settings(tmp_path).model_copy(
        update={"discogs_index": index, "housekeeping_enabled": False}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(store, configuration, client)
        monkeypatch.setattr(worker.musicbrainz, "_wait_until", AsyncMock())
        row = await run_until_idle(worker, store, "candidate")
    assert row["state"] == "pending_metadata"
    assert row["error"] == "MusicBrainz recording and ISRC conflict"
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 0


async def test_discogs_does_not_override_release_identifier_conflict(tmp_path: Path) -> None:
    """A search result's conflicting release identifier is not bypassed."""
    dump = tmp_path / "releases.xml.gz"
    index = tmp_path / "discogs.sqlite"
    dump.write_bytes(
        gzip.compress(
            b"<releases><release><title>Album</title>"
            b"<artists><artist><name>Artist</name></artist></artists>"
            b"<tracklist><track><title>Title</title><duration>0:12</duration>"
            b"</track></tracklist></release></releases>"
        )
    )
    build_index(dump, index)
    release = {"id": OTHER, "title": "Album", "release-group": {"primary-type": "Album"}}
    different = {**release, "id": "00000000-0000-4000-8000-000000000003"}

    def reply(request: httpx.Request) -> httpx.Response:
        releases = [different] if "/recording/" in request.url.path else [release]
        result = {**recording(), "length": 12000, "releases": releases, "release-count": 1}
        if "/recording/" in request.url.path:
            return httpx.Response(200, json=result)
        return httpx.Response(200, json={"count": 1, "offset": 0, "recordings": [result]})

    metadata = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12.0,
        "release_mbid": OTHER,
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(VerificationPending) as error:
            await verify_metadata(service, index, metadata, None)
    assert not isinstance(error.value, MetadataRecordingUnconfirmed)
