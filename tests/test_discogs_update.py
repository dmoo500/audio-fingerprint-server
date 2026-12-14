"""Scheduled Discogs updates use verified data and request only necessary reviews."""

import fcntl
import gzip
import hashlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_discogs import RELEASES
from test_musicbrainz_validation import online_settings, online_store

from fingerprint_server.core.database.sqlite import Store
from fingerprint_server.core.discogs import build_index, matches
from fingerprint_server.core.discogs.update import DiscogsClient, IndexUpdate, _read_update
from fingerprint_server.core.discogs.update import update as run_update
from fingerprint_server.core.settings import Settings


@pytest.fixture(autouse=True)
def no_request_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fingerprint_server.core.discogs.update.REQUEST_INTERVAL", 0)


def update(settings: Settings, client: httpx.Client) -> None:
    baseline = IndexUpdate(f"{datetime.now(UTC).year - 1}0101", "0" * 64, False)
    run_update(settings, client, baseline=baseline)


def _client(dump: bytes, *, checksum: str | None = None) -> tuple[httpx.Client, list[str]]:
    date = datetime.now(UTC).strftime("%Y0101")
    name = f"discogs_{date}_releases.xml.gz"
    checksum_name = f"discogs_{date}_CHECKSUM.txt"
    digest = checksum or hashlib.sha256(dump).hexdigest()
    requests: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        target = request.url.params.get("download") or request.url.params.get("prefix", "")
        requests.append(target)
        if target.endswith(f"{date[:4]}/"):
            return httpx.Response(200, text=f"{name}\n{checksum_name}")
        if target.endswith(checksum_name):
            return httpx.Response(200, text=f"{digest} {name}\n")
        if target.endswith(name):
            return httpx.Response(
                200, stream=httpx.ByteStream(dump), headers={"Content-Length": str(len(dump))}
            )
        return httpx.Response(200, text="")

    return httpx.Client(transport=httpx.MockTransport(reply)), requests


@pytest.fixture
def index_and_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    index = tmp_path / "discogs.sqlite"
    source = tmp_path / "old.gz"
    source.write_bytes(gzip.compress(RELEASES.encode()))
    build_index(source, index)
    store = online_store(tmp_path)
    settings = online_settings(tmp_path).model_copy(update={"discogs_index": index})
    monkeypatch.setattr(
        "fingerprint_server.core.discogs.update.shutil.disk_usage",
        lambda _: SimpleNamespace(free=100 * 1024**3),
    )
    return index, settings, store


def test_unchanged_tracks_do_not_request_recheck(index_and_settings) -> None:
    index, settings, store = index_and_settings
    with _client(gzip.compress(RELEASES.encode()))[0] as client:
        update(settings, client)
        assert _read_update(index).new_tracks is False
        assert store.take_pending_recheck() is None
        update(settings, client)
        assert store.take_pending_recheck() is None


def test_legacy_index_requires_known_baseline(index_and_settings) -> None:
    index, settings, store = index_and_settings
    with _client(gzip.compress(RELEASES.encode()))[0] as client:
        with pytest.raises(ValueError, match="verified --baseline"):
            run_update(settings, client)
    assert _read_update(index) is None
    assert store.take_pending_recheck() is None


def test_known_current_baseline_does_not_download(index_and_settings) -> None:
    index, settings, store = index_and_settings
    dump = gzip.compress(RELEASES.encode())
    date = datetime.now(UTC).strftime("%Y0101")
    baseline = IndexUpdate(date, hashlib.sha256(dump).hexdigest(), False)
    client, requests = _client(dump)
    with client:
        run_update(settings, client, baseline=baseline)
    assert len(requests) == 3
    assert _read_update(index) is None
    assert store.take_pending_recheck() is None


def test_changed_dump_with_same_date_is_installed(index_and_settings) -> None:
    index, settings, store = index_and_settings
    first = gzip.compress(RELEASES.replace("A Song", "First Song").encode())
    second = gzip.compress(RELEASES.replace("A Song", "Second Song").encode())
    with _client(first)[0] as client:
        update(settings, client)
    assert store.take_pending_recheck() == []
    with _client(second)[0] as client:
        update(settings, client)
    assert _read_update(index).checksum == hashlib.sha256(second).hexdigest()
    assert store.take_pending_recheck() == []


def test_new_tracks_recover_request_after_install_without_duplicates(
    index_and_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, settings, store = index_and_settings
    newer = gzip.compress(RELEASES.replace("A Song", "A New Song").encode())
    original = Store.request_discogs_recheck
    monkeypatch.setattr(
        Store, "request_discogs_recheck", lambda *_: (_ for _ in ()).throw(RuntimeError("crash"))
    )
    with sqlite3.connect(index) as old_reader, _client(newer)[0] as client:
        assert old_reader.execute("SELECT title FROM tracks").fetchone()[0] == "asong"
        with pytest.raises(RuntimeError, match="crash"):
            update(settings, client)
        assert old_reader.execute("SELECT title FROM tracks").fetchone()[0] == "asong"
        assert matches(
            index,
            {
                "title": "A New Song",
                "artists": ["Example Artist"],
                "album": "Album",
                "duration": 190,
            },
        )
        monkeypatch.setattr(Store, "request_discogs_recheck", original)
        update(settings, client)
        assert store.take_pending_recheck() == []
        update(settings, client)
        assert store.take_pending_recheck() is None


@pytest.mark.parametrize("bad_dump", [False, True])
def test_bad_checksum_or_dump_preserves_index(index_and_settings, bad_dump: bool) -> None:
    index, settings, store = index_and_settings
    before = index.read_bytes()
    dump = b"invalid gzip" if bad_dump else gzip.compress(RELEASES.encode())
    with _client(dump, checksum=None if bad_dump else "0" * 64)[0] as client:
        with pytest.raises((OSError, ValueError)):
            update(settings, client)
    assert index.read_bytes() == before
    assert store.take_pending_recheck() is None


def test_insufficient_space_preserves_index(index_and_settings, monkeypatch: pytest.MonkeyPatch):
    index, settings, store = index_and_settings
    before = index.read_bytes()
    monkeypatch.setattr(
        "fingerprint_server.core.discogs.update.shutil.disk_usage",
        lambda _: SimpleNamespace(free=0),
    )
    with _client(gzip.compress(RELEASES.encode()))[0] as client:
        with pytest.raises(OSError, match="free space"):
            update(settings, client)
    assert index.read_bytes() == before
    assert store.take_pending_recheck() is None


def test_space_exhausted_during_build_preserves_index(
    index_and_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index, _, _ = index_and_settings
    before = index.read_bytes()
    source = tmp_path / "large.gz"
    release = RELEASES.split("<releases>", 1)[1].split("</releases>", 1)[0]
    source.write_bytes(gzip.compress(f"<releases>{release * 1000}</releases>".encode()))
    monkeypatch.setattr(
        "fingerprint_server.core.discogs.index.shutil.disk_usage", lambda _: SimpleNamespace(free=0)
    )
    with pytest.raises(OSError, match="free space"):
        build_index(source, index, minimum_free_bytes=1)
    assert index.read_bytes() == before


def test_removed_tracks_alone_do_not_request_recheck(index_and_settings, tmp_path: Path) -> None:
    index, settings, store = index_and_settings
    source = tmp_path / "two-tracks.gz"
    source.write_bytes(
        gzip.compress(
            RELEASES.replace(
                "<track><title>A Song</title><duration>3:10</duration></track>",
                "<track><title>A Song</title><duration>3:10</duration></track>"
                "<track><title>Removed</title><duration>3:10</duration></track>",
            ).encode()
        )
    )
    build_index(source, index)
    with _client(gzip.compress(RELEASES.encode()))[0] as client:
        update(settings, client)
    assert _read_update(index).new_tracks is False
    assert store.take_pending_recheck() is None


def test_concurrent_update_does_not_download(index_and_settings) -> None:
    index, settings, _ = index_and_settings
    work = index.parent / f".{index.name}.update"
    work.mkdir()
    with (work / "lock").open("a+b") as lock, _client(b"")[0] as client:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already running"):
            update(settings, client)


def test_each_generation_is_requested_only_once(index_and_settings) -> None:
    _, _, store = index_and_settings
    assert store.request_discogs_recheck("first")
    assert store.take_pending_recheck() == []
    assert store.request_discogs_recheck("second")
    assert store.take_pending_recheck() == []
    assert not store.request_discogs_recheck("first")
    assert store.take_pending_recheck() is None


def test_rate_limit_is_retained_across_client_restarts(tmp_path: Path) -> None:
    calls = 0

    def reply(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "3600"})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        for _ in range(2):
            service = DiscogsClient(client, tmp_path / "cooldown")
            with pytest.raises(RuntimeError, match="no further requests"):
                service.latest(datetime.now(UTC).year)
    assert calls == 1


def test_requests_are_paced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fingerprint_server.core.discogs.update.REQUEST_INTERVAL", 1.1)
    clock = iter((10.0, 10.1, 11.2))
    delays: list[float] = []
    monkeypatch.setattr(
        "fingerprint_server.core.discogs.update.time.monotonic", lambda: next(clock)
    )
    monkeypatch.setattr("fingerprint_server.core.discogs.update.time.sleep", delays.append)
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        DiscogsClient(client, tmp_path / "cooldown").latest(datetime.now(UTC).year)
    assert delays == pytest.approx([1.0])


def test_year_transition_only_accepts_a_dump_with_checksum(tmp_path: Path) -> None:
    year = datetime.now(UTC).year

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.params["prefix"] == f"data/{year}/":
            return httpx.Response(200, text=f"discogs_{year}0101_releases.xml.gz")
        date = f"{year - 1}1201"
        return httpx.Response(
            200, text=f"discogs_{date}_releases.xml.gz discogs_{date}_CHECKSUM.txt"
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        assert DiscogsClient(client, tmp_path / "cooldown").latest(year) == f"{year - 1}1201"
