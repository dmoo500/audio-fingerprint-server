"""Conservative metadata resolution when MusicBrainz has no ISRC association."""

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError
from test_metadata_gate import document
from test_musicbrainz_validation import (
    ISRC,
    MBID,
    OTHER,
    online_settings,
    online_store,
    recording,
    run_until_idle,
)

from fingerprint_server.core.database.sqlite import Store
from fingerprint_server.core.musicbrainz import (
    EnrichmentError,
    MusicBrainzService,
    MusicBrainzUnavailable,
    RecordingReviewRequired,
    VerificationPending,
)
from fingerprint_server.core.musicbrainz.checker import MusicBrainzChecker
from fingerprint_server.core.musicbrainz.parsing import parse_release_tracks
from fingerprint_server.core.schemas import AvailabilityItem, SubmissionMetadata
from fingerprint_server.core.worker import Worker

METADATA = {"title": "Title", "artists": ["Artist"], "duration": 12.0, "isrc": ISRC}
RELEASE = "f2148a15-2589-4aa3-8db5-528950f44d20"
GROUP = "e80e2732-0343-42af-92c7-da4bdf9c30d6"
BARCODE = "012345678905"


def candidate(mbid: str = MBID, **fields):
    return {**recording(mbid), "length": 12000, "isrcs": [], **fields}


@pytest.mark.parametrize(
    "value", ["012345678904", "000000000000", "not-a-barcode", "１２３４５６７８"]
)
def test_invalid_album_barcode_is_rejected(value):
    with pytest.raises(ValidationError):
        SubmissionMetadata(album_barcode=value)


def test_barcode_is_not_an_availability_identity():
    with pytest.raises(ValidationError):
        AvailabilityItem(format_id="ma-dejavu-landmarks-v2", index=0, album_barcode=BARCODE)


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "1"])
@pytest.mark.parametrize("field", ["disc_number", "track_number"])
def test_invalid_track_positions_are_rejected(field, value):
    with pytest.raises(ValidationError):
        SubmissionMetadata(**{field: value})
    with pytest.raises(ValidationError):
        AvailabilityItem(format_id="ma-dejavu-landmarks-v2", index=0, **{field: 1})


async def test_track_positions_never_automatically_resolve_ambiguous_recordings(tmp_path):
    def reply(request):
        assert "query" in request.url.params
        recordings = [candidate(), candidate(OTHER)]
        return httpx.Response(200, json={"count": 2, "offset": 0, "recordings": recordings})

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata.update(album="Source album", release_mbid=RELEASE, disc_number=1, track_number=19)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(RecordingReviewRequired):
            await service.verify(metadata)


@pytest.mark.parametrize("release_count", [1, 2, 26])
async def test_barcode_scope_requires_one_complete_matching_release(tmp_path, release_count):
    searches = []
    release = {"id": RELEASE, "title": "Source album", "barcode": BARCODE}
    another = {"id": GROUP, "title": "Source album", "barcode": BARCODE}

    def reply(request):
        query = request.url.params.get("query")
        if request.url.path.endswith("/release"):
            assert query and "barcode:" in query
            releases = [release] + ([another] if release_count > 1 else [])
            return httpx.Response(
                200, json={"count": release_count, "offset": 0, "releases": releases}
            )
        if query:
            searches.append(query)
            recordings = [candidate()]
            if f"reid:{RELEASE}" not in query:
                recordings.append(candidate(OTHER))
            return httpx.Response(
                200, json={"count": len(recordings), "offset": 0, "recordings": recordings}
            )
        return httpx.Response(
            200,
            json=candidate(releases=[{"id": RELEASE, "title": "Source album"}]),
        )

    metadata = {k: v for k, v in METADATA.items() if k != "isrc"}
    metadata.update(album="Source album", album_barcode=BARCODE)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        if release_count == 1:
            assert (await service.verify(metadata))["recording_mbid"] == MBID
            assert f"reid:{RELEASE}" in searches[0]
        else:
            with pytest.raises(RecordingReviewRequired):
                await service.verify(metadata)
            assert all("reid:" not in query for query in searches)


@pytest.mark.parametrize(
    ("album", "release_album", "multiple", "scoped"),
    [
        ("Source album", "Source album: Longer subtitle", False, True),
        ("Source album: Longer subtitle", "Source album", False, True),
        ("Source album (Deluxe)", "Source album", False, True),
        ("Source album (Deluxe Edition)", "Source album", False, True),
        ("Source album live", "Source album: Longer subtitle", False, False),
        ("Source album", "Source album: Longer subtitle", True, False),
    ],
)
async def test_barcode_album_subtitle_requires_unambiguous_release(
    tmp_path, album, release_album, multiple, scoped
):
    searches = []
    release = {"id": RELEASE, "title": release_album, "barcode": BARCODE}
    another = {"id": GROUP, "title": "Different album", "barcode": BARCODE}

    def reply(request):
        query = request.url.params.get("query")
        if request.url.path.endswith("/release"):
            releases = [release, another] if multiple else [release]
            return httpx.Response(
                200, json={"count": len(releases), "offset": 0, "releases": releases}
            )
        if query:
            searches.append(query)
            recordings = [candidate()]
            if f"reid:{RELEASE}" not in query:
                recordings.append(candidate(OTHER))
            return httpx.Response(
                200, json={"count": len(recordings), "offset": 0, "recordings": recordings}
            )
        return httpx.Response(
            200, json=candidate(releases=[{"id": RELEASE, "title": release_album}])
        )

    metadata = {k: v for k, v in METADATA.items() if k != "isrc"}
    metadata.update(album=album, album_barcode=BARCODE)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        if scoped:
            assert (await service.verify(metadata))["recording_mbid"] == MBID
            assert f"reid:{RELEASE}" in searches[0]
        else:
            with pytest.raises(RecordingReviewRequired):
                await service.verify(metadata)
            assert all("reid:" not in query for query in searches)


async def test_barcode_album_subtitle_still_requires_recording_confirmation(tmp_path):
    searches = []
    hydrated = []

    def reply(request):
        query = request.url.params.get("query")
        if request.url.path.endswith("/release"):
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "offset": 0,
                    "releases": [
                        {
                            "id": RELEASE,
                            "title": "Source album: Longer subtitle",
                            "barcode": BARCODE,
                        }
                    ],
                },
            )
        if query:
            searches.append(query)
            recordings = [candidate()] if f"reid:{RELEASE}" in query else []
            return httpx.Response(
                200, json={"count": len(recordings), "offset": 0, "recordings": recordings}
            )
        hydrated.append(request.url.path)
        return httpx.Response(
            200,
            json=candidate(
                length=40000,
                releases=[{"id": RELEASE, "title": "Source album: Longer subtitle"}],
            ),
        )

    metadata = {k: v for k, v in METADATA.items() if k != "isrc"}
    metadata.update(album="Source album", album_barcode=BARCODE)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(VerificationPending):
            await service.verify(metadata)
    assert f"reid:{RELEASE}" in searches[0]
    assert hydrated == [f"/ws/2/recording/{MBID}"]


@pytest.mark.parametrize("with_recording_id", [False, True])
@pytest.mark.parametrize("hint", [None, RELEASE, OTHER])
async def test_live_barcode_release_matches_and_reverifies(tmp_path, with_recording_id, hint):
    release = {"id": RELEASE, "title": "The Live Record: Longer subtitle", "barcode": BARCODE}
    live = candidate(
        disambiguation="live, The Live Record",
        releases=[{"id": RELEASE, "title": release["title"]}],
    )

    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if request.url.path.endswith("/release"):
            return httpx.Response(200, json={"count": 1, "offset": 0, "releases": [release]})
        if "query" in request.url.params:
            return httpx.Response(200, json={"count": 1, "offset": 0, "recordings": [live]})
        return httpx.Response(200, json=live)

    metadata = {**METADATA, "album": "The Live Record", "album_barcode": BARCODE}
    if with_recording_id:
        metadata["recording_mbid"] = MBID
    if hint:
        metadata["release_mbid"] = hint
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        if hint == OTHER:
            with pytest.raises(VerificationPending):
                await service.verify(metadata)
        else:
            assert (await service.verify(metadata))["recording_mbid"] == MBID


@pytest.mark.parametrize(
    ("disambiguation", "recording_release", "length"),
    [
        ("live, The Live Record, remix", RELEASE, 12000),
        ("live, Different album", RELEASE, 12000),
        ("live, The Live Record", OTHER, 12000),
        ("live, The Live Record", RELEASE, 15000),
    ],
)
async def test_live_barcode_context_never_replaces_recording_checks(
    tmp_path, disambiguation, recording_release, length
):
    release = {"id": RELEASE, "title": "The Live Record: Longer subtitle", "barcode": BARCODE}
    live = candidate(
        disambiguation=disambiguation,
        length=length,
        releases=[{"id": recording_release, "title": release["title"]}],
    )

    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if request.url.path.endswith("/release"):
            return httpx.Response(200, json={"count": 1, "offset": 0, "releases": [release]})
        if "query" in request.url.params:
            return httpx.Response(200, json={"count": 1, "offset": 0, "recordings": [live]})
        return httpx.Response(200, json=live)

    metadata = {**METADATA, "album": "The Live Record", "album_barcode": BARCODE}
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(VerificationPending):
            await service.verify(metadata)


@pytest.mark.parametrize(
    ("metadata_change", "track_change", "release_change", "source_change", "expected"),
    [
        ({}, {}, {}, {}, True),
        ({}, {"title": "Title"}, {}, {}, True),
        ({"title": "Title (Radio edit)"}, {}, {}, {}, False),
        ({"artists": ["Another artist"]}, {}, {}, {}, False),
        ({"duration": 15.0}, {}, {}, {}, False),
        ({"album": "Another album"}, {}, {}, {}, False),
        ({"disc_number": None}, {}, {}, {}, False),
        ({"track_number": None}, {}, {}, {}, False),
        ({"album_barcode": None}, {}, {}, {}, False),
        ({"release_mbid": OTHER}, {}, {}, {}, False),
        ({"release_group_mbid": OTHER}, {}, {}, {}, False),
        ({}, {"recording": {"id": OTHER}}, {}, {}, False),
        ({}, {"position": 25}, {}, {}, False),
        ({}, {"number": "25"}, {}, {}, False),
        ({}, {"title": "Title (Radio edit)"}, {}, {}, False),
        ({}, {"title": "Title (Dub verison)"}, {}, {}, False),
        ({}, {"length": 15000}, {}, {}, False),
        ({}, {}, {"barcode": "111111111111"}, {}, False),
        ({}, {}, {}, {"disambiguation": "another version"}, False),
    ],
)
async def test_omitted_version_requires_exact_release_track(
    tmp_path, metadata_change, track_change, release_change, source_change, expected
):
    source = candidate(
        title="Title (Dub version)",
        releases=[{"id": RELEASE, "title": "Album"}],
        **source_change,
    )
    track = {
        "position": 26,
        "number": "26",
        "title": "Title (Dub version)",
        "length": 12000,
        "recording": {"id": MBID},
        **track_change,
    }
    release = {
        "id": RELEASE,
        "barcode": BARCODE,
        "release-group": {"id": GROUP},
        "media": [{"position": 1, "track-count": 1, "track-offset": 0, "tracks": [track]}],
        **release_change,
    }
    requests = []

    def reply(request):
        requests.append(request)
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if request.url.path.endswith("/release"):
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "offset": 0,
                    "releases": [{"id": RELEASE, "title": "Album (Deluxe)", "barcode": BARCODE}],
                },
            )
        if f"/release/{RELEASE}" in request.url.path:
            return httpx.Response(200, json=release)
        if "/recording/" in request.url.path:
            return httpx.Response(200, json=source)
        pytest.fail(f"Unexpected request: {request.url.path}")

    metadata = {
        **METADATA,
        "album": "Album",
        "album_barcode": BARCODE,
        "disc_number": 1,
        "track_number": 26,
        "recording_mbid": MBID,
        **metadata_change,
    }
    original = metadata.copy()
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service._wait_until = AsyncMock()
        try:
            confirmed = await MusicBrainzChecker(service, []).check(metadata)
        except VerificationPending:
            confirmed = False
        assert confirmed is expected
    assert metadata == original
    if expected:
        assert sum(f"/release/{RELEASE}" in request.url.path for request in requests) == 1


async def test_omitted_version_requires_unique_barcode_release(tmp_path):
    source = candidate(title="Title (Dub version)", releases=[{"id": RELEASE, "title": "Album"}])

    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if request.url.path.endswith("/release"):
            return httpx.Response(
                200,
                json={
                    "count": 2,
                    "offset": 0,
                    "releases": [
                        {"id": RELEASE, "title": "Album", "barcode": BARCODE},
                        {"id": OTHER, "title": "Album", "barcode": BARCODE},
                    ],
                },
            )
        if "/recording/" in request.url.path:
            return httpx.Response(200, json=source)
        pytest.fail(f"Unexpected request: {request.url.path}")

    metadata = {
        **METADATA,
        "album": "Album",
        "album_barcode": BARCODE,
        "disc_number": 1,
        "track_number": 26,
        "recording_mbid": MBID,
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        service._wait_until = AsyncMock()
        with pytest.raises(VerificationPending):
            await MusicBrainzChecker(service, []).check(metadata)


@pytest.mark.parametrize(("unique", "with_mbid"), [(True, False), (False, False), (True, True)])
async def test_omitted_version_publication_preserves_metadata(tmp_path, unique, with_mbid):
    source = candidate(
        title="Title (D.I.M. vs. Other remix)",
        isrcs=[ISRC],
        releases=[{"id": RELEASE, "title": "Album"}],
    )
    release = {
        "id": RELEASE,
        "barcode": BARCODE,
        "media": [
            {
                "position": 1,
                "track-count": 1,
                "track-offset": 0,
                "tracks": [
                    {
                        "position": 6,
                        "number": "6",
                        "title": "Title (D.I.M. vs Other remix)",
                        "length": 12000,
                        "recording": {"id": MBID},
                    }
                ],
            }
        ],
    }

    def reply(request):
        if "/isrc/" in request.url.path:
            recordings = [source] if unique else [source, candidate(OTHER, isrcs=[ISRC])]
            return httpx.Response(200, json={"isrc": ISRC, "recordings": recordings})
        if request.url.path.endswith("/release"):
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "offset": 0,
                    "releases": [{"id": RELEASE, "title": "Album", "barcode": BARCODE}],
                },
            )
        if f"/release/{RELEASE}" in request.url.path:
            return httpx.Response(200, json=release)
        if "/recording/" in request.url.path:
            return httpx.Response(200, json=source)
        pytest.fail(f"Unexpected request: {request.url.path}")

    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        **METADATA,
        "album": "Album",
        "album_barcode": BARCODE,
        "disc_number": 1,
        "track_number": 6,
    }
    if with_mbid:
        payload["metadata"]["recording_mbid"] = MBID
    store.submit("omitted-version", json.dumps(payload), 10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(store, online_settings(tmp_path), client)
        worker.musicbrainz._wait_until = AsyncMock()
        row = await run_until_idle(worker, store, "omitted-version")
    if unique:
        assert row["state"] == "processed"
        published = store.reference_metadata(row["reference_id"])
        assert published["title"] == "Title"
        assert published["isrc"] == ISRC
        assert published.get("recording_mbid") == (MBID if with_mbid else None)
        assert "album_barcode" not in published
        assert "disc_number" not in published
        assert "track_number" not in published
    else:
        assert row["state"] == "pending_metadata"


@pytest.mark.parametrize(("count", "offset"), [(2, 0), (1, 1), (None, 0)])
def test_release_tracks_require_complete_medium(count, offset):
    with pytest.raises(ValueError):
        parse_release_tracks(
            {
                "id": RELEASE,
                "barcode": BARCODE,
                "media": [
                    {
                        "position": 1,
                        "track-count": count,
                        "track-offset": offset,
                        "tracks": [
                            {
                                "position": 1,
                                "number": "1",
                                "title": "Title",
                                "length": 12000,
                                "recording": {"id": MBID},
                            }
                        ],
                    }
                ],
            }
        )


async def test_barcode_is_used_for_verification_but_not_published(tmp_path):
    def reply(request):
        query = request.url.params.get("query")
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if request.url.path.endswith("/release"):
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "offset": 0,
                    "releases": [{"id": RELEASE, "title": "Source album", "barcode": BARCODE}],
                },
            )
        if query:
            return httpx.Response(200, json={"count": 1, "offset": 0, "recordings": [candidate()]})
        return httpx.Response(
            200, json=candidate(releases=[{"id": RELEASE, "title": "Source album"}])
        )

    store = online_store(tmp_path)
    payload = document()
    payload["metadata"] = {
        "title": "Title",
        "artists": ["Artist"],
        "album": "Source album",
        "duration": 12.0,
        "isrc": ISRC,
        "album_barcode": BARCODE,
        "disc_number": 1,
        "track_number": 20,
    }
    store.submit("barcode", json.dumps(payload), 10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        worker = Worker(store, online_settings(tmp_path), client)
        row = await run_until_idle(worker, store, "barcode")
    assert row["state"] == "processed"
    published = store.reference_metadata(row["reference_id"])
    assert "recording_mbid" not in published
    assert "album_barcode" not in published
    assert "disc_number" not in published
    assert "track_number" not in published


@pytest.mark.parametrize("scope_field", ["release_mbid", "release_group_mbid"])
@pytest.mark.parametrize("confirmed", [True, False])
async def test_release_scope_requires_recording_confirmation(tmp_path, scope_field, confirmed):
    searches = []
    release = {"id": RELEASE, "title": "Source album", "release-group": {"id": GROUP}}
    hint = RELEASE if scope_field == "release_mbid" else GROUP
    clause = "reid" if scope_field == "release_mbid" else "rgid"

    def reply(request):
        if query := request.url.params.get("query"):
            searches.append(query)
            recordings = [candidate()]
            if f"{clause}:{hint}" not in query:
                recordings.append(candidate(OTHER))
            return httpx.Response(
                200, json={"count": len(recordings), "offset": 0, "recordings": recordings}
            )
        assert request.url.path.endswith(f"/recording/{MBID}")
        return httpx.Response(200, json=candidate(releases=[release] if confirmed else []))

    metadata = {k: v for k, v in METADATA.items() if k != "isrc"}
    metadata.update({scope_field: hint, "album": "Source album"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        if confirmed:
            result = await service.verify(metadata)
            assert result["recording_mbid"] == MBID
            assert result["album"] == "Source album"
        else:
            with pytest.raises(RecordingReviewRequired):
                await service.verify(metadata)
    assert f"{clause}:{hint}" in searches[0]
    assert len(searches) == (1 if confirmed else 2)


@pytest.mark.parametrize("with_isrc", [True, False])
async def test_unique_metadata_fills_recording_and_survives_reverification(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, with_isrc: bool
) -> None:
    calls = []

    def reply(request):
        calls.append(request)
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if "query" in request.url.params:
            return httpx.Response(200, json={"count": 1, "offset": 0, "recordings": [candidate()]})
        return httpx.Response(200, json=candidate())

    metadata = dict(METADATA)
    if not with_isrc:
        metadata.pop("isrc")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with caplog.at_level(logging.INFO):
            result = await service.verify(metadata)
            assert await service.verify(result) == result
            assert await service.verify(metadata) == result
    assert result["recording_mbid"] == MBID
    assert result["album"] == "Album"
    assert result["title"] == "Title"
    assert len(calls) == (3 if with_isrc else 2)
    assert "resolved by exact metadata" in caplog.text
    if with_isrc:
        assert result["isrc"] == ISRC
        assert "ISRC association remains unconfirmed" in caplog.text


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "Title (Live)"},
        {"disambiguation": "live"},
        {"length": 14001},
        {"length": None},
        {"artist-credit": [{"name": "Other Artist"}]},
    ],
)
async def test_versions_missing_duration_and_wrong_credits_not_guessed(tmp_path, fields):
    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200, json={"count": 1, "offset": 0, "recordings": [candidate(**fields)]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(EnrichmentError):
            await service.verify(dict(METADATA))


@pytest.mark.parametrize("count", [2, 26])
async def test_ambiguous_or_truncated_results_stay_pending(tmp_path, count):
    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200, json={"count": count, "offset": 0, "recordings": [candidate(), candidate(OTHER)]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(VerificationPending):
            await service.verify(dict(METADATA))


@pytest.mark.parametrize(
    ("scoped_count", "scoped_candidates", "hydrated", "resolved"),
    [
        (1, [candidate()], candidate(), True),
        (26, [candidate()], candidate(), False),
        (2, [candidate(), candidate(OTHER)], candidate(), False),
        (1, [candidate()], candidate(releases=[{"title": "Different album"}]), False),
        (1, [candidate()], candidate(disambiguation="live"), False),
    ],
)
async def test_incomplete_search_uses_album_only_with_unique_confirmed_recording(
    tmp_path, scoped_count, scoped_candidates, hydrated, resolved
):
    searches = []
    direct = []

    def reply(request):
        if query := request.url.params.get("query"):
            searches.append(query)
            if 'release:"Album"' in query:
                return httpx.Response(
                    200,
                    json={"count": scoped_count, "offset": 0, "recordings": scoped_candidates},
                )
            return httpx.Response(200, json={"count": 26, "offset": 0, "recordings": [candidate()]})
        direct.append(request.url.path)
        return httpx.Response(200, json=hydrated)

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata["album"] = "Album"
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        if resolved:
            assert (await service.verify(metadata))["recording_mbid"] == MBID
        else:
            with pytest.raises(VerificationPending):
                await service.verify(metadata)
    assert len(searches) == 3
    assert 'release:"Album"' in searches[2]
    assert bool(direct) is (scoped_count == 1)


async def test_album_search_does_not_override_a_release_identifier(tmp_path):
    searches = []

    def reply(request):
        query = request.url.params["query"]
        searches.append(query)
        return httpx.Response(200, json={"count": 26, "offset": 0, "recordings": [candidate()]})

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata.update(album="Album", release_mbid=RELEASE)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(VerificationPending):
            await service.verify(metadata)
    assert len(searches) == 3
    assert all('release:"Album"' not in query for query in searches)


@pytest.mark.parametrize(
    "second_page", ["complete", "limit", "changed_count", "duplicate", "too_many"]
)
async def test_duration_search_loads_one_bounded_page_and_requires_completeness(
    tmp_path, monkeypatch, second_page
):
    searches = []
    first_page = [candidate(str(UUID(int=index + 100)), title="Different") for index in range(100)]
    last_page = [candidate(str(UUID(int=index + 300)), title="Different") for index in range(18)]
    last_page.append(candidate())

    def reply(request):
        if query := request.url.params.get("query"):
            searches.append(request)
            if "dur:" not in query:
                return httpx.Response(
                    200, json={"count": 26, "offset": 0, "recordings": [candidate()]}
                )
            assert "dur:[10000 TO 14000]" in query
            assert request.url.params["limit"] == "100"
            offset = int(request.url.params["offset"])
            if offset == 0:
                count = 201 if second_page == "too_many" else 200 if second_page == "limit" else 119
                return httpx.Response(
                    200, json={"count": count, "offset": 0, "recordings": first_page}
                )
            assert offset == 100
            recordings = (
                [candidate(str(UUID(int=index + 300)), title="Different") for index in range(99)]
                + [candidate()]
                if second_page == "limit"
                else last_page.copy()
            )
            if second_page == "duplicate":
                recordings[0] = first_page[0]
            count = {"changed_count": 120, "limit": 200}.get(second_page, 119)
            return httpx.Response(
                200, json={"count": count, "offset": 100, "recordings": recordings}
            )
        return httpx.Response(200, json=candidate())

    async def no_wait(_deadline):
        pass

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        if second_page in ("complete", "limit"):
            assert (await service.verify(metadata))["recording_mbid"] == MBID
            assert (await service.verify(metadata))["recording_mbid"] == MBID
        else:
            with pytest.raises(VerificationPending):
                await service.verify(metadata)
    assert len(searches) == (2 if second_page == "too_many" else 3)


async def test_duration_search_outage_does_not_cache_partial_pages(tmp_path, monkeypatch):
    first_page = [candidate(str(UUID(int=index + 100))) for index in range(100)]

    def reply(request):
        if request.url.params["offset"] == "0":
            return httpx.Response(200, json={"count": 119, "offset": 0, "recordings": first_page})
        return httpx.Response(503)

    async def no_wait(_deadline):
        pass

    store = online_store(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(store, online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        with pytest.raises(MusicBrainzUnavailable):
            await service.lookup("search_expanded", "recording:example")
        assert service.cooldown_until > 0
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM enrichment_cache").fetchone()[0] == 0


async def test_empty_duration_search_preserves_album_fallback(tmp_path, monkeypatch):
    def reply(request):
        if query := request.url.params.get("query"):
            if "dur:" in query:
                return httpx.Response(200, json={"count": 0, "offset": 0, "recordings": []})
            if 'release:"Album"' in query:
                return httpx.Response(
                    200, json={"count": 1, "offset": 0, "recordings": [candidate()]}
                )
            return httpx.Response(200, json={"count": 26, "offset": 0, "recordings": [candidate()]})
        return httpx.Response(200, json=candidate())

    async def no_wait(_deadline):
        pass

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata["album"] = "Album"
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        assert (await service.verify(metadata))["recording_mbid"] == MBID


@pytest.mark.parametrize("first_result", ["empty", "ambiguous", "incomplete"])
async def test_album_suffix_fallback_preserves_search_safety(tmp_path, monkeypatch, first_result):
    searches = []

    def reply(request):
        if query := request.url.params.get("query"):
            searches.append(query)
            if r'release:"Album \(Deluxe Edition\)"' in query:
                recordings = [] if first_result == "empty" else [candidate(), candidate(OTHER)]
                count = 26 if first_result == "incomplete" else len(recordings)
                return httpx.Response(
                    200, json={"count": count, "offset": 0, "recordings": recordings}
                )
            if 'release:"Album"' in query:
                return httpx.Response(
                    200, json={"count": 1, "offset": 0, "recordings": [candidate()]}
                )
            return httpx.Response(200, json={"count": 26, "offset": 0, "recordings": [candidate()]})
        return httpx.Response(200, json=candidate())

    async def no_wait(_deadline):
        pass

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata["album"] = "Album (Deluxe Edition)"
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        if first_result == "empty":
            result = await service.verify(metadata)
            assert result["recording_mbid"] == MBID
            assert result["album"] == metadata["album"]
        else:
            with pytest.raises(VerificationPending):
                await service.verify(metadata)
    assert any('release:"Album"' in query for query in searches) is (first_result == "empty")


async def test_album_suffix_disambiguates_only_with_confirmed_release(tmp_path, monkeypatch):
    def reply(request):
        if "query" in request.url.params:
            recordings = [candidate(), candidate(OTHER, releases=[{"title": "Different album"}])]
            return httpx.Response(200, json={"count": 2, "offset": 0, "recordings": recordings})
        return httpx.Response(200, json=candidate())

    async def no_wait(_deadline):
        pass

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata["album"] = "Album (Bonus Track Version)"
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        result = await service.verify(metadata)
    assert result["recording_mbid"] == MBID
    assert result["album"] == metadata["album"]


async def test_album_suffix_variant_does_not_fuzzily_match_another_album(tmp_path, monkeypatch):
    def reply(request):
        recordings = [
            candidate(releases=[{"title": "Some Albun"}]),
            candidate(OTHER, releases=[{"title": "Another release"}]),
        ]
        return httpx.Response(200, json={"count": 2, "offset": 0, "recordings": recordings})

    async def no_wait(_deadline):
        pass

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata["album"] = "Some Album (Deluxe Edition)"
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        with pytest.raises(RecordingReviewRequired):
            await service.verify(metadata)


@pytest.mark.parametrize(
    ("scoped", "direct", "resolved"),
    [
        ("one", "incomplete", True),
        ("one", "complete_missing", False),
        ("missing_album", "incomplete", False),
        ("two", "incomplete", False),
        ("incomplete", "incomplete", False),
        ("unexpected_id", "incomplete", False),
        ("one", "wrong_duration", False),
    ],
)
async def test_other_release_requires_unique_search_and_recording_confirmation(
    tmp_path, monkeypatch, scoped, direct, resolved
):
    source_release = {
        "title": "Source single",
        "release-group": {"primary-type": "Single", "secondary-types": []},
    }
    found = candidate(releases=[source_release], **{"release-count": 2})
    competing = candidate(OTHER, releases=[{"title": "Another release"}], **{"release-count": 2})
    searches = []
    direct_calls = []

    def reply(request):
        if query := request.url.params.get("query"):
            searches.append(query)
            if 'release:"Source single"' not in query:
                recordings = [found, competing]
                return httpx.Response(200, json={"count": 2, "offset": 0, "recordings": recordings})
            recordings = [
                candidate("2bd4b578-2e51-4aa3-8db5-528950f44d20", releases=[source_release])
                if scoped == "unexpected_id"
                else candidate()
                if scoped == "missing_album"
                else found
            ]
            if scoped == "two":
                recordings.append(competing)
            count = 26 if scoped == "incomplete" else len(recordings)
            return httpx.Response(200, json={"count": count, "offset": 0, "recordings": recordings})
        direct_calls.append(request.url.path)
        releases = [{"title": "Different release"}]
        if direct == "complete_missing":
            hydrated = candidate(releases=releases)
        elif direct == "wrong_duration":
            hydrated = candidate(length=15000, releases=releases, **{"release-count": 2})
        else:
            hydrated = candidate(releases=releases, **{"release-count": 2})
        return httpx.Response(200, json=hydrated)

    async def no_wait(_deadline):
        pass

    metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
    metadata["album"] = "Source single"
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        if resolved:
            assert (await service.verify(metadata))["recording_mbid"] == MBID
        else:
            with pytest.raises(RecordingReviewRequired):
                await service.verify(metadata)
    assert len(searches) == 2
    assert bool(direct_calls) is (scoped not in ("two", "incomplete", "unexpected_id"))


@pytest.mark.parametrize(
    "scope", ["confirmed", "other_recording", "incomplete", "contradicted", "hinted"]
)
async def test_identifier_album_requires_complete_scoped_evidence(tmp_path, monkeypatch, scope):
    metadata = {**METADATA, "album": "Source single"}
    if scope == "hinted":
        metadata["release_mbid"] = RELEASE
    original = dict(metadata)
    source = {
        **recording(albums=["Different album"]),
        "release-count": 1 if scope == "contradicted" else 2,
    }
    requests = []

    def reply(request):
        requests.append(request.url)
        if "/isrc/" in request.url.path:
            return httpx.Response(
                200, json={"isrc": ISRC, "recording-count": 1, "recordings": [source]}
            )
        if "/recording/" in request.url.path:
            return httpx.Response(200, json=source)
        query = request.url.params["query"]
        assert f"rid:{MBID}" in query
        assert 'release:"Source single"' in query
        found = recording(OTHER if scope == "other_recording" else MBID, ["Source single"])
        return httpx.Response(
            200,
            json={"count": 26 if scope == "incomplete" else 1, "offset": 0, "recordings": [found]},
        )

    async def no_wait(_deadline):
        pass

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", no_wait)
        checker = MusicBrainzChecker(service, [])
        assert await checker.check(metadata) is (scope == "confirmed")
        assert metadata == original
        assert len(requests) == (2 if scope in ("contradicted", "hinted") else 3)
        assert await checker.check(metadata) is (scope == "confirmed")
        assert len(requests) == (2 if scope in ("contradicted", "hinted") else 3)


async def test_hydrated_recording_must_still_match(tmp_path):
    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if "query" in request.url.params:
            return httpx.Response(200, json={"count": 1, "offset": 0, "recordings": [candidate()]})
        return httpx.Response(200, json=candidate(disambiguation="radio edit"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(VerificationPending, match="not confirmed"):
            await service.verify(dict(METADATA))


async def test_earliest_official_album_is_only_a_review_hint(tmp_path):
    def release(
        title, release_date, *, status="Official", primary_type="Album", secondary_types=None
    ):
        return {
            "title": title,
            "date": release_date,
            "status": status,
            "release-group": {
                "title": title,
                "primary-type": primary_type,
                "secondary-types": secondary_types or [],
            },
        }

    releases = [
        release("Reissue", "2013-01-01"),
        release("Undated", ""),
        release("Early bootleg", "1980", status="Bootleg"),
        release("Early single", "1981", primary_type="Single"),
        release("Early compilation", "1982", secondary_types=["Compilation"]),
        {"title": "Unclassified release"},
        release("Invalid date", "1982-02-30"),
        release("Original album", "1985-06"),
    ]

    def reply(request):
        assert "query" in request.url.params
        return httpx.Response(
            200,
            json={
                "count": 2,
                "offset": 0,
                "recordings": [candidate(releases=releases), candidate(OTHER)],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        metadata = {key: value for key, value in METADATA.items() if key != "isrc"}
        with pytest.raises(RecordingReviewRequired) as review:
            await service.verify(metadata)
    candidates = {item["id"]: item for item in review.value.candidates}
    assert candidates[MBID]["earliest_album"] == {"title": "Original album", "date": "1985-06"}
    assert "Reissue" in candidates[MBID]["albums"]
    assert "Early single" not in candidates[MBID]["albums"]
    assert "Early compilation" not in candidates[MBID]["albums"]
    assert candidates[MBID]["other_releases"] == [
        {"title": "Early compilation", "type": "compilation"},
        {"title": "Early single", "type": "single"},
        {"title": "Unclassified release", "type": "unknown"},
    ]
    assert candidates[OTHER]["earliest_album"] is None
    assert "album" not in metadata and "recording_mbid" not in metadata


async def test_untyped_search_releases_remain_visible_in_reviews(tmp_path):
    def reply(request):
        assert "query" in request.url.params
        return httpx.Response(
            200,
            json={
                "count": 2,
                "offset": 0,
                "recordings": [
                    candidate(releases=[{"title": "Unden!able"}]),
                    candidate(OTHER, releases=[{"title": "Unden!able (Deluxe 2.0)"}]),
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(RecordingReviewRequired) as review:
            await service.verify({key: value for key, value in METADATA.items() if key != "isrc"})
    assert [item["other_releases"] for item in review.value.candidates] == [
        [{"title": "Unden!able", "type": "unknown"}],
        [{"title": "Unden!able (Deluxe 2.0)", "type": "unknown"}],
    ]
    assert all(
        not item["albums"] and not item["earliest_album"] for item in review.value.candidates
    )


@pytest.mark.parametrize("status", [429, 502, 503])
async def test_search_uses_shared_backoff(tmp_path, status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status))
    ) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        with pytest.raises(MusicBrainzUnavailable):
            await service.verify({key: value for key, value in METADATA.items() if key != "isrc"})
    assert service.cooldown_until > 0


async def test_search_escapes_lucene_input_and_uses_shared_pacing(tmp_path, monkeypatch):
    calls = []
    deadlines = []

    async def wait(deadline):
        deadlines.append(deadline)

    def reply(request):
        calls.append(request)
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json={"count": 0, "offset": 0, "recordings": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        service = MusicBrainzService(online_store(tmp_path), online_settings(tmp_path), client)
        monkeypatch.setattr(service, "_wait_until", wait)
        with pytest.raises(VerificationPending):
            await service.verify({**METADATA, "title": 'Title" OR artist:*'})
    assert (
        calls[-1].url.params["query"] == 'recording:"Title\\" OR artist\\:\\*" AND artist:"Artist"'
    )
    assert calls[-1].url.params["limit"] == "25"
    assert deadlines[0] == 0
    assert deadlines[1] > 0
    assert service.lookup_call == "GET /recording (metadata search)"


@pytest.mark.parametrize(
    "body",
    [
        {"recordings": []},
        {"count": True, "offset": 0, "recordings": []},
        {"count": 0, "offset": 1, "recordings": []},
        {"count": 0, "offset": 0, "recordings": [candidate()]},
    ],
)
async def test_malformed_search_not_cached(tmp_path, body):
    store = online_store(tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    ) as client:
        service = MusicBrainzService(store, online_settings(tmp_path), client)
        with pytest.raises(EnrichmentError, match="Invalid MusicBrainz"):
            await service.lookup("search", 'recording:"Title"')
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM enrichment_cache").fetchone()[0] == 0


@pytest.mark.parametrize("with_isrc", [True, False])
@pytest.mark.parametrize("incomplete_broad_search", [True, False])
async def test_worker_publishes_recovered_recording_without_changing_submission(
    tmp_path, with_isrc, incomplete_broad_search
):
    import json

    store = Store(tmp_path / "test.db", True, housekeeping_enabled=False)
    store.initialize()
    payload = document()
    payload["metadata"] = {**METADATA, "album": "Album"}
    if not with_isrc:
        payload["metadata"].pop("isrc")
    original = json.dumps(payload)
    store.submit("recover", original, 10)

    def reply(request):
        if "/isrc/" in request.url.path:
            return httpx.Response(404)
        if query := request.url.params.get("query"):
            count = 26 if incomplete_broad_search and 'release:"Album"' not in query else 1
            return httpx.Response(
                200, json={"count": count, "offset": 0, "recordings": [candidate()]}
            )
        return httpx.Response(200, json=candidate())

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        row = await run_until_idle(
            Worker(
                store,
                online_settings(tmp_path).model_copy(update={"housekeeping_enabled": False}),
                client,
            ),
            store,
            "recover",
        )
    assert row["state"] == ("processed" if with_isrc else "pending_metadata")
    with store.connect() as db:
        assert (
            db.execute("SELECT document FROM submissions WHERE id='recover'").fetchone()["document"]
            == original
        )
        reference = db.execute("SELECT metadata,recording_key FROM reference_tracks").fetchone()
    if with_isrc:
        assert json.loads(reference["metadata"]) == payload["metadata"]
        assert reference["recording_key"] is None
    else:
        assert row["error"] == "Submission requires an ISRC"
        assert reference is None
