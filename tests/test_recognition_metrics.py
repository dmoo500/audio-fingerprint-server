"""Verify durable aggregate counters for recognition requests."""

import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from aiohttp_client import AsyncClient
from test_landmark_recognition import HEADERS, PATH, query
from test_postgres_migration import postgres as postgres
from test_server import audio, recognize, settings

from fingerprint_server.core.api_state import STORE
from fingerprint_server.core.app import create_app
from fingerprint_server.core.database.application_keys import ApplicationKeys
from fingerprint_server.core.database.recognition_metrics import (
    recognition_history,
    record_attempt,
    record_outcome,
)
from fingerprint_server.core.database.sqlite import QueryTooBroadError, Store


async def test_core_counts_both_routes_and_errors(tmp_path: Path, monkeypatch) -> None:
    application = create_app(settings(tmp_path))
    async with AsyncClient(application) as client:
        empty = query() | {"fingerprints": []}
        assert (await client.post(PATH, headers=HEADERS, json=empty)).json()["status"] == "no_match"
        assert (await recognize(client, audio(3) * 0)).json()["status"] == "no_match"
        assert (await client.post(PATH, headers=HEADERS, content=b"{")).status_code == 422
        assert (await client.post(PATH, headers={"X-API-Key": "wrong"})).status_code == 401
        assert (await client.post("/api/v1/dejavu/recognize")).status_code == 422
        candidate = {
            "matched_landmarks": 100,
            "match_fraction": 0.9,
            "matched_span_seconds": 3,
            "offset_seconds": 1,
        }
        monkeypatch.setattr(application[STORE], "match", lambda pairs: [candidate])
        assert (await client.post(PATH, headers=HEADERS, json=query())).json()[
            "status"
        ] == "matched"
        monkeypatch.setattr(application[STORE], "match", lambda pairs: [candidate, candidate])
        result = await client.post(PATH, headers=HEADERS, json=query())
        assert result.json()["status"] == "ambiguous"

        def too_broad(pairs):
            raise QueryTooBroadError

        monkeypatch.setattr(application[STORE], "match", too_broad)
        assert (await client.post(PATH, headers=HEADERS, json=query())).status_code == 503
        history = recognition_history(application[STORE], "all")
        bucket = history["buckets"][0]
        assert {
            k: bucket[k] for k in ("attempts", "matched", "no_match", "ambiguous", "failed")
        } == {
            "attempts": 8,
            "matched": 1,
            "no_match": 2,
            "ambiguous": 1,
            "failed": 4,
        }
    restarted = Store(tmp_path / "test.db")
    restarted.initialize()
    assert recognition_history(restarted, "all") == history


async def test_key_attribution_requires_valid_gateway_credentials(tmp_path: Path) -> None:
    from pydantic import SecretStr
    from test_server import READ

    legacy_key = "legacy-application-key-" + "a" * 24
    application = create_app(
        settings(tmp_path, gateway_enabled=True, application_key=SecretStr(legacy_key))
    )
    async with AsyncClient(application) as client:
        store = application[STORE]
        app_id, app_key = ApplicationKeys(store).issue("recognizer")
        base = {"X-API-Key": READ, "X-Consumer-Username": "website"}
        path = "/api/v1/dejavu/recognize/landmarks"
        assert (
            await client.post(path, headers={**base, "X-Application-Key": legacy_key})
        ).status_code == 415
        assert (
            await client.post(
                path,
                headers={
                    **base,
                    "X-Consumer-Username": "direct-client",
                    "X-Application-Key": app_key,
                },
            )
        ).status_code == 415
        assert (
            await client.post(
                path,
                headers={**base, "X-API-Key": "wrong", "X-Application-Key": app_key},
            )
        ).status_code == 401
        assert (
            await client.post(
                path,
                headers={
                    **base,
                    "X-Consumer-Username": "bad identity",
                    "X-Application-Key": app_key,
                },
            )
        ).status_code == 415
        history = recognition_history(store, "day", include_identities=True)
        assert history["identities"] == [
            {"personal": "direct-client", "application": f"app-{app_id}", "attempts": 1},
            {"personal": "website", "application": "fingerprint", "attempts": 1},
        ]
        assert history["buckets"][0]["attempts"] == 4
        assert legacy_key not in str(history)
        assert app_key not in str(history)


def test_key_metrics_upgrade_and_periods_preserve_existing_totals(
    tmp_path: Path, monkeypatch
) -> None:
    store = Store(tmp_path / "test.db")
    store.initialize()
    now = 30_000_017
    monkeypatch.setattr(
        "fingerprint_server.core.database.recognition_metrics.time.time", lambda: now * 60
    )
    with store.connect() as db:
        db.execute("DROP TABLE recognition_identity_metrics")
        db.execute("INSERT INTO recognition_metrics(minute,attempts) VALUES (?, 4)", (now,))
    assert not recognition_history(store, "day", include_identities=True)["identities_available"]
    store.initialize()
    for minute in (now - 60, now - 59, now):
        record_attempt(store, minute)
        record_outcome(store, minute, "no_match", ("user", "app-id"))
    store.initialize()
    hourly = recognition_history(store, "hour", include_identities=True)
    assert hourly["identities"] == [{"personal": "user", "application": "app-id", "attempts": 2}]
    assert sum(row["attempts"] for row in hourly["buckets"]) == 6
    assert (
        recognition_history(store, "all", include_identities=True)["identities"][0]["attempts"] == 3
    )


@pytest.mark.parametrize("operation", ["record_attempt", "record_outcome"])
async def test_persistence_failure_does_not_break_recognition(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture, operation: str
) -> None:
    application = create_app(settings(tmp_path))

    def fail(*args):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(f"fingerprint_server.core.app.{operation}", fail)
    with caplog.at_level(logging.ERROR):
        async with AsyncClient(application) as client:
            response = await client.post(PATH, headers=HEADERS, json=query() | {"fingerprints": []})
            assert response.json()["status"] == "no_match"
    assert "statistics are incomplete" in caplog.text


def test_concurrent_updates_and_window_boundaries(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path / "test.db")
    store.initialize()
    now = int(time.time()) // 60
    monkeypatch.setattr(
        "fingerprint_server.core.database.recognition_metrics.time.time", lambda: now * 60
    )

    def count(_: int) -> None:
        record_attempt(store, now)
        record_outcome(store, now, "matched")

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(count, range(40)))
    record_attempt(store, now - 60)
    record_outcome(store, now - 60, "failed")
    record_attempt(store, now - 59)
    hourly = recognition_history(store, "hour")
    assert sum(row["attempts"] for row in hourly["buckets"]) == 41
    assert sum(row["matched"] for row in hourly["buckets"]) == 40
    assert sum(row["failed"] for row in hourly["buckets"]) == 0
    assert sum(row["attempts"] for row in recognition_history(store, "all")["buckets"]) == 42
    assert sum(row["failed"] for row in recognition_history(store, "all")["buckets"]) == 1
    with pytest.raises(ValueError):
        recognition_history(store, "invalid")


def test_old_database_has_explicit_unavailable_state(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    store.initialize()
    with store.connect() as db:
        db.execute("DROP TABLE recognition_metrics")
    assert recognition_history(store, "all") == {"available": False, "buckets": []}
    store.initialize()
    assert recognition_history(store, "all")["available"]


@pytest.mark.parametrize(
    "period,duration",
    [("hour", 60), ("day", 1440), ("week", 10080), ("month", 43200), ("year", 525600)],
)
def test_chart_window_includes_inactive_intervals(
    tmp_path: Path, monkeypatch, period, duration
) -> None:
    store = Store(tmp_path / "test.db")
    store.initialize()
    now = 30_000_017
    monkeypatch.setattr(
        "fingerprint_server.core.database.recognition_metrics.time.time", lambda: now * 60
    )
    empty = recognition_history(store, period)
    assert empty["start_minute"] == now - duration + 1
    assert empty["end_minute"] == now + 1
    assert empty["buckets"] == []
    record_attempt(store, now - 40)
    history = recognition_history(store, period)
    assert history["start_minute"] == empty["start_minute"]
    assert history["end_minute"] == empty["end_minute"]
    assert len(history["buckets"]) == 1
    all_time = recognition_history(store, "all")
    assert all_time["start_minute"] == all_time["buckets"][0]["bucket"]
    assert all_time["end_minute"] == all_time["start_minute"] + all_time["bucket_minutes"]


def test_week_window_counts_only_the_last_seven_days(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path / "test.db")
    store.initialize()
    now = 30_000_017
    monkeypatch.setattr(
        "fingerprint_server.core.database.recognition_metrics.time.time", lambda: now * 60
    )
    for minute in (now - 10080, now - 10079, now, now + 1):
        record_attempt(store, minute)
    history = recognition_history(store, "week")
    assert history["start_minute"] == now - 10079
    assert history["end_minute"] == now + 1
    assert history["bucket_minutes"] == 1440
    assert sum(bucket["attempts"] for bucket in history["buckets"]) == 2
    assert [bucket["bucket"] for bucket in history["buckets"]] == [
        (now - 10079) // 1440 * 1440,
        now // 1440 * 1440,
    ]


def test_wal_readers_continue_while_a_writer_waits(tmp_path: Path) -> None:
    store = Store(tmp_path / "test.db")
    store.initialize()
    started = threading.Event()

    def writer() -> None:
        started.set()
        record_attempt(store, 123)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO recognition_metrics(minute,attempts) VALUES (456,1)")
            pending = executor.submit(writer)
            assert started.wait(2)
            assert recognition_history(store, "all")["buckets"] == []
            assert not pending.done()
        pending.result(timeout=5)
    assert sum(row["attempts"] for row in recognition_history(store, "all")["buckets"]) == 2


@pytest.mark.parametrize("period", ["day", "week"])
def test_postgres_counters_and_json_values(postgres, tmp_path: Path, period: str) -> None:
    from fingerprint_server.core.database.postgres import PostgresStore

    store = PostgresStore(
        settings(tmp_path, database_backend="postgres", postgres_schema="metrics")
    )
    store.initialize()
    now = int(time.time()) // 60
    record_attempt(store, now)
    record_outcome(store, now, "matched", ("user", "app-id"))
    bucket = recognition_history(store, period)["buckets"][0]
    assert bucket["attempts"] == bucket["matched"] == 1
    assert all(type(value) is int for value in bucket.values())
    assert recognition_history(store, period, include_identities=True)["identities"] == [
        {"personal": "user", "application": "app-id", "attempts": 1}
    ]
