"""Independent metadata checker regression tests."""

import asyncio
import gzip
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp_client import AsyncClient
from pydantic import SecretStr
from test_audiodb import session_for, track
from test_metadata_gate import document
from test_musicbrainz_validation import (
    ISRC,
    MBID,
    online_settings,
    online_store,
    recording,
    run_until_idle,
)
from test_server import UPLOAD, canonical, settings

from fingerprint_server.core.api import parse_submission
from fingerprint_server.core.app import create_app
from fingerprint_server.core.audiodb import AudioDBChecker, AudioDBClient
from fingerprint_server.core.database import create_store
from fingerprint_server.core.discogs import DiscogsChecker, build_index
from fingerprint_server.core.metadata.base import MetadataChecker
from fingerprint_server.core.metadata.verification import check_metadata
from fingerprint_server.core.musicbrainz import (
    MusicBrainzService,
    UnresolvableVerification,
    VerificationPending,
)
from fingerprint_server.core.musicbrainz.checker import MusicBrainzChecker
from fingerprint_server.core.schemas import Submission, acoustic_reference_id
from fingerprint_server.core.worker import Worker
from fingerprint_server.shared.aiohttp.support import HTTPError


def discogs_index(tmp_path: Path) -> Path:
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
    return index


def payload() -> dict:
    result = document()
    result["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Album",
        "duration": 12,
        "recording_mbid": MBID,
        "isrc": ISRC,
    }
    return result


async def test_discogs_publishes_during_musicbrainz_cooldown(tmp_path: Path) -> None:
    index = discogs_index(tmp_path)
    store = online_store(tmp_path)
    for submission_id in ("first", "second"):
        store.submit(submission_id, json.dumps(payload()), 10)
    requests = 0

    def reply(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(503, headers={"Retry-After": "60"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(
            store, online_settings(tmp_path).model_copy(update={"discogs_index": index}), client
        )
        row = await run_until_idle(worker, store, "second")
    assert row["state"] == "processed"
    assert store.get_submission("first")["state"] == "processed"
    assert requests == 1
    with store.connect() as db:
        assert all(
            "recording_mbid" not in json.loads(row[0]) and row[1] is None
            for row in db.execute("SELECT metadata,recording_key FROM reference_tracks")
        )


async def test_discogs_works_without_musicbrainz(tmp_path: Path) -> None:
    index = discogs_index(tmp_path)
    config = settings(tmp_path, discogs_index=index, musicbrainz_enabled=False)
    store = create_store(config)
    store.initialize()
    store.submit("candidate", json.dumps(payload()), 10)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected MusicBrainz request"))
    ) as client:
        row = await run_until_idle(Worker(store, config, client), store, "candidate")
    assert row["state"] == "processed"


async def test_audiodb_works_without_musicbrainz(tmp_path: Path) -> None:
    config = settings(tmp_path, theaudiodb_api_key=SecretStr("123"), musicbrainz_enabled=False)
    store = create_store(config)
    store.initialize()
    store.submit("candidate", json.dumps(payload()), 10)
    session = session_for({"track": [track(strMusicBrainzID=None)]})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected MusicBrainz request"))
    ) as client:
        row = await run_until_idle(Worker(store, config, client, session), store, "candidate")
    assert row["state"] == "processed"
    with store.connect() as db:
        metadata, key = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
    assert "recording_mbid" not in json.loads(metadata)
    assert key is None


async def test_manual_pass_continues_after_one_checker_is_unavailable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    index = discogs_index(tmp_path)
    store = online_store(tmp_path)
    missing = payload()
    missing["metadata"]["title"] = "Different"
    for submission_id, item in (("first", missing), ("second", payload())):
        store.submit(submission_id, json.dumps(item), 10)
        store.pending_metadata(submission_id)
    calls = 0

    def reply(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, headers={"Retry-After": "60"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        config = online_settings(tmp_path).model_copy(update={"discogs_index": index})
        worker = Worker(store, config, client)
        task = asyncio.create_task(worker.run(["first", "second", "already-removed"]))
        try:
            async with asyncio.timeout(5):
                while store.get_submission("second")["state"] != "processed":
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
            first = store.get_submission("first")
            assert first["state"] == "pending_metadata"
            assert first["attempts"] == 0
            assert calls == 1
            assert "Manual pending metadata pass completed" not in caplog.text
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.parametrize(
    ("tracks", "artists", "expected"),
    [
        ([track(strISRC=None)], ["Artist"], "processed"),
        ([track(strISRC=None)], ["Artist", "Guest"], "queued"),
        ([track(strISRC="USAAA2600002")], ["Artist"], "queued"),
        (
            [
                track(strISRC=None),
                track(strISRC=None, strMusicBrainzID="00000000-0000-4000-8000-000000000002"),
            ],
            ["Artist"],
            "queued",
        ),
        ([track(strISRC=None, intDuration=None)], ["Artist"], "queued"),
    ],
)
async def test_audiodb_independently_verifies_only_unambiguous_metadata(
    tmp_path: Path, tracks: list[dict], artists: list[str], expected: str
) -> None:
    store = online_store(tmp_path)
    item = payload()
    item["metadata"]["artists"] = artists
    item["metadata"]["isrc"] = "USAAA2600001"
    store.submit("candidate", json.dumps(item), 10)
    config = online_settings(tmp_path).model_copy(update={"theaudiodb_api_key": SecretStr("123")})
    session = session_for({"track": tracks})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(503))
    ) as client:
        worker = Worker(store, config, client, session)
        if expected == "processed":
            row = await run_until_idle(worker, store, "candidate")
        else:
            task = asyncio.create_task(worker.run())
            try:
                async with asyncio.timeout(5):
                    while not (row := store.get_submission("candidate"))["error"]:
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
    assert row["state"] == expected


def test_submission_without_isrc_is_rejected() -> None:
    item = payload()
    item["metadata"].pop("isrc", None)
    body, identifier = canonical(item)
    with pytest.raises(HTTPError, match="ISRC"):
        parse_submission(body, identifier)


@pytest.mark.parametrize(
    "change",
    [
        {"title": "Another title"},
        {"artist-credit": [{"name": "Another artist"}]},
        {"releases": [{"title": "Another album"}]},
        {"length": 15001},
        {"length": None},
    ],
)
async def test_musicbrainz_requires_all_common_fields_to_match(
    tmp_path: Path, change: dict
) -> None:
    source = {**recording(), "length": 12000, **change}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=source))
    ) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service.verify = AsyncMock(return_value={**payload()["metadata"], "isrc": ISRC})
        checker = MusicBrainzChecker(service, [])
        assert not await checker.check({**payload()["metadata"], "isrc": ISRC})


async def test_optional_musicbrainz_conflict_allows_independent_checker(tmp_path: Path) -> None:
    index = discogs_index(tmp_path)
    async with httpx.AsyncClient() as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service.verify = AsyncMock(side_effect=UnresolvableVerification("ISRC conflict"))
        metadata = {**payload()["metadata"], "isrc": ISRC}
        checker = await check_metadata(
            [MusicBrainzChecker(service, []), DiscogsChecker(index)], metadata
        )
    assert checker.name == "Discogs"
    assert metadata["recording_mbid"] == MBID


async def test_selected_recording_requires_musicbrainz(tmp_path: Path) -> None:
    config = settings(tmp_path, discogs_index=discogs_index(tmp_path))
    store = create_store(config)
    store.initialize()
    async with httpx.AsyncClient() as client:
        worker = Worker(store, config, client)
        with pytest.raises(VerificationPending, match="requires MusicBrainz"):
            await worker.metadata_verification._create_checkers(
                config, {"id": "selected"}, None, MBID
            )


async def test_http_rejects_missing_isrc_before_storing(tmp_path: Path) -> None:
    item = payload()
    item["metadata"].pop("isrc")
    body, identifier = canonical(item)
    app = create_app(settings(tmp_path))
    async with AsyncClient(app) as client:
        response = await client.post(
            "/api/v1/dejavu/submissions",
            content=body,
            headers={
                "X-API-Key": UPLOAD,
                "Idempotency-Key": identifier,
                "Content-Type": "application/json",
            },
        )
    assert response.status_code == 422
    assert "ISRC" in response.json()["detail"]


async def test_existing_submission_without_isrc_is_retained(tmp_path: Path) -> None:
    config = settings(tmp_path)
    store = create_store(config)
    store.initialize()
    item = payload()
    item["metadata"].pop("isrc")
    store.submit("legacy", json.dumps(item), 10)
    async with httpx.AsyncClient() as client:
        row = await run_until_idle(Worker(store, config, client), store, "legacy")
    assert row["state"] == "pending_metadata"
    assert row["error"] == "Submission requires an ISRC"
    assert store.get_submission("legacy") is not None
    with store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM reference_tracks").fetchone()[0] == 0


@pytest.mark.parametrize("missing", ["title", "artists", "album", "duration"])
async def test_common_required_fields_are_needed_before_a_lookup(
    tmp_path: Path, missing: str
) -> None:
    source = session_for({"track": [track()]})
    checker = AudioDBChecker(AudioDBClient(online_store(tmp_path), SecretStr("123"), source))
    metadata = payload()["metadata"]
    metadata.pop(missing)
    assert not await checker.check(metadata)
    source.get.assert_not_called()


async def test_missing_optional_recording_mbid_does_not_prevent_musicbrainz_confirmation(
    tmp_path: Path,
) -> None:
    source = {**recording(), "length": 12000}
    metadata = payload()["metadata"]
    metadata.pop("recording_mbid")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=source))
    ) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service.verify = AsyncMock(return_value={**metadata, "recording_mbid": MBID})
        result = await MusicBrainzChecker(service, []).check(metadata)
    assert result is True
    assert "recording_mbid" not in metadata
    assert "recording_mbid" not in service.verify.await_args.args[0]


@pytest.mark.parametrize(
    "source_track",
    [track(strISRC="USAAA2600002"), track(strMusicBrainzID="00000000-0000-4000-8000-000000000002")],
)
async def test_optional_audiodb_conflict_allows_discogs_confirmation(
    tmp_path: Path, source_track: dict
) -> None:
    index = discogs_index(tmp_path)
    source = session_for({"track": [source_track]})
    audiodb = AudioDBChecker(AudioDBClient(online_store(tmp_path), SecretStr("123"), source))
    checker = await check_metadata([audiodb, DiscogsChecker(index)], payload()["metadata"])
    assert checker.name == "Discogs"


async def test_musicbrainz_rejects_conflicting_optional_release(tmp_path: Path) -> None:
    source = {
        **recording(),
        "length": 12000,
        "releases": [{"title": "Album", "id": "00000000-0000-4000-8000-000000000002"}],
    }
    metadata = {**payload()["metadata"], "release_mbid": MBID}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=source))
    ) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service.verify = AsyncMock(return_value=metadata)
        assert not await MusicBrainzChecker(service, []).check(metadata)


async def test_musicbrainz_accepts_missing_optional_recording_isrc_list(tmp_path: Path) -> None:
    source = {**recording(), "isrcs": None}

    def reply(request: httpx.Request) -> httpx.Response:
        if "/isrc/" in request.url.path:
            return httpx.Response(200, json={"isrc": ISRC, "recordings": [source]})
        return httpx.Response(200, json=source)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service._wait_until = AsyncMock()
        assert await MusicBrainzChecker(service, []).check(payload()["metadata"])


async def test_discogs_does_not_clear_retained_recording_identity(tmp_path: Path) -> None:
    config = online_settings(tmp_path).model_copy(update={"discogs_index": discogs_index(tmp_path)})
    store = create_store(config)
    store.initialize()
    item = payload()
    reference = acoustic_reference_id(Submission.model_validate_json(json.dumps(item)))
    store.submit("original", json.dumps(item), 10)
    store.finish("original", reference, item["metadata"], [], verified=True)
    with store.connect() as db:
        db.execute("UPDATE reference_tracks SET publication_ready=0")
    store.submit("candidate", json.dumps(item), 10)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(503))
    ) as client:
        row = await run_until_idle(Worker(store, config, client), store, "candidate")
    assert row["state"] == "pending_metadata"
    assert row["error"] == "Retained metadata differs from submission"
    with store.connect() as db:
        retained = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
    assert json.loads(retained["metadata"])["recording_mbid"] == MBID
    assert retained["recording_key"] == MBID.replace("-", "")


async def test_source_checks_cannot_replace_conflicting_retained_metadata(tmp_path: Path) -> None:
    config = online_settings(tmp_path).model_copy(update={"discogs_index": discogs_index(tmp_path)})
    store = create_store(config)
    store.initialize()
    item = payload()
    reference = acoustic_reference_id(Submission.model_validate_json(json.dumps(item)))
    store.submit("original", json.dumps(item), 10)
    store.finish(
        "original",
        reference,
        {**item["metadata"], "title": "Different"},
        [],
        verified=True,
    )
    with store.connect() as db:
        db.execute("UPDATE reference_tracks SET publication_ready=0")
    store.submit("candidate", json.dumps(item), 10)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(503))
    ) as client:
        row = await run_until_idle(Worker(store, config, client), store, "candidate")
    assert row["state"] == "pending_metadata"
    assert row["error"] == "Retained metadata differs from submission"
    with store.connect() as db:
        retained = db.execute("SELECT metadata FROM reference_tracks").fetchone()
    assert json.loads(retained["metadata"])["title"] == "Different"


async def test_checker_cannot_replace_submitted_metadata(tmp_path: Path) -> None:
    source = {**recording(), "length": 12000}
    metadata = payload()["metadata"]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=source))
    ) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service.verify = AsyncMock(return_value={**metadata, "title": "Source title"})
        result = await MusicBrainzChecker(service, []).check(metadata)
    assert result is True
    assert metadata["title"] == "Title"


async def test_checker_cannot_mutate_submitted_artists() -> None:
    class MutatingChecker(MetadataChecker):
        name = "test"

        async def check_fields(self, metadata: dict) -> bool:
            metadata["artists"].append("Other")
            return True

    metadata = payload()["metadata"]
    assert await MutatingChecker().check(metadata)
    assert metadata["artists"] == ["Artist"]
