"""Safe removal of fully contained partial acoustic references."""

import json
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
from audio_fingerprint import FORMAT_ID, LEGACY_FORMAT_ID, SAMPLE_RATE
from test_musicbrainz_validation import online_settings

from fingerprint_server.core.artwork.store import ArtworkStore
from fingerprint_server.core.database import Storage
from fingerprint_server.core.database.codes import SubmissionState
from fingerprint_server.core.database.sqlite import Store
from fingerprint_server.core.database.sqlite.reverse_index import ReverseIndexError
from fingerprint_server.core.schemas import acoustic_reference_id, decode_submission
from fingerprint_server.core.worker import Worker
from fingerprint_server.core.worker.housekeeping import ReferenceHousekeeping, contained_offset

MBID = "e9c2a2a3-4f4b-4b6a-9c31-3a8b2f3c7f10"


def publish_pair(
    store: Storage, *, missing: bool = False, survivor_first: bool = True
) -> tuple[str, str]:
    """Create real submission documents with a shifted partial subset."""
    metadata = {
        "duration": 12.0,
        "title": "Synthetic track",
        "artists": ["Synthetic artist"],
        "album": "Synthetic album",
        "recording_mbid": MBID,
    }
    partial = {
        "format_id": LEGACY_FORMAT_ID,
        "sample_rate": SAMPLE_RATE,
        "offset_unit": "fft_hops",
        "windows": [{"start_sample": 0, "sample_count": 5 * SAMPLE_RATE}],
        "fingerprints": [[f"{n:020x}", n] for n in range(1, 5)],
        "metadata": metadata,
    }
    partial_raw = json.dumps(partial)
    partial_submission = decode_submission(partial_raw)
    partial_key = acoustic_reference_id(partial_submission)
    full = {
        **partial,
        "format_id": FORMAT_ID,
        "windows": [{"start_sample": 0, "sample_count": 12 * SAMPLE_RATE}],
        "fingerprints": [[f"{n:020x}", n + 1] for n in range(1, 4 if missing else 5)],
    }
    for extra in range(1000):
        full["fingerprints"] = full["fingerprints"][: 3 if missing else 4] + [
            [f"{extra + 100:020x}", 20]
        ]
        full_raw = json.dumps(full)
        full_submission = decode_submission(full_raw)
        full_key = acoustic_reference_id(full_submission)
        if (full_key < partial_key) == survivor_first:
            break
    else:
        raise AssertionError("Could not construct test reference order")
    for name, raw, document, key in (
        ("partial", partial_raw, partial_submission, partial_key),
        ("full", full_raw, full_submission, full_key),
    ):
        store.submit(name, raw, 10)
        store.finish(name, key, metadata, document.fingerprints, verified=True)
    ArtworkStore(store).initialize()
    return partial_key, full_key


def test_shifted_subset_cleanup_preserves_match_and_full_reference(tmp_path: Path) -> None:
    store = Store(tmp_path / "references.db", True)
    store.initialize()
    partial, full = publish_pair(store)
    query = [(f"{n:020x}", n) for n in range(1, 5)]
    before = store.match(query)
    assert before[0]["reference_id"] == full
    assert ReferenceHousekeeping(store).check_next((0, 0)) == (1, 2)
    assert store.match(query) == before
    assert store.get_submission("partial") is None
    assert store.get_submission("full")["reference_id"] == full
    with store.connect() as db:
        assert db.execute("SELECT reference_key FROM reference_tracks").fetchone()[0] == full
        assert db.execute("SELECT count(*) FROM landmarks").fetchone()[0] == 5
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            db.execute(
                "SELECT count(*) FROM reference_tracks WHERE reference_key=?", (partial,)
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    "condition",
    [
        "unique_landmark",
        "tie_order",
        "different_metadata",
        "conflicting_submission",
        "unlinked",
        "pending",
        "artwork",
        "damaged_reverse_index",
    ],
)
def test_unsafe_or_incomplete_pair_is_retained(tmp_path: Path, condition: str) -> None:
    store = Store(tmp_path / "references.db", True)
    store.initialize()
    partial, _ = publish_pair(
        store, missing=condition == "unique_landmark", survivor_first=condition != "tie_order"
    )
    with store.connect() as db:
        if condition == "different_metadata":
            db.execute(
                "UPDATE reference_tracks SET metadata=json_set(metadata,'$.album','Other') "
                "WHERE reference_key=?",
                (partial,),
            )
        elif condition == "unlinked":
            db.execute(
                "INSERT INTO submissions(id,document,state,created_at) "
                "SELECT 'unlinked',document,?,0 FROM submissions WHERE id='partial'",
                (SubmissionState.PENDING_METADATA,),
            )
        elif condition == "pending":
            db.execute(
                "UPDATE submissions SET state=? WHERE id='partial'",
                (SubmissionState.PENDING_METADATA,),
            )
        elif condition == "damaged_reverse_index":
            reference, payload = db.execute(
                "SELECT b.reference_id,b.payload FROM landmark_reference_blocks b "
                "JOIN reference_tracks r ON r.id=b.reference_id WHERE r.reference_key=?",
                (partial,),
            ).fetchone()
            db.execute(
                "UPDATE landmark_reference_blocks SET payload=? WHERE reference_id=?",
                (payload[:-1] + bytes([payload[-1] ^ 1]), reference),
            )
        elif condition == "artwork":
            db.execute(
                "INSERT INTO artwork_requests(reference_key,state,due_at,expires_at) "
                "VALUES(?,0,0,0)",
                (partial,),
            )
    if condition == "conflicting_submission":
        with store.connect() as db:
            raw = db.execute("SELECT document FROM submissions WHERE id='partial'").fetchone()[0]
        payload = json.loads(raw)
        payload["metadata"]["album"] = "Different album"
        raw = json.dumps(payload)
        document = decode_submission(raw)
        store.submit("conflicting", raw, 10)
        store.finish("conflicting", partial, payload["metadata"], document.fingerprints, True)
    assert ReferenceHousekeeping(store).check_next((0, 0)) == (1, 2)
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM submissions").fetchone()[0] >= 2


def test_cleanup_rolls_back_if_reference_deletion_fails(tmp_path: Path) -> None:
    store = Store(tmp_path / "references.db", True)
    store.initialize()
    partial, _ = publish_pair(store)
    with store.connect() as db:
        db.execute(
            "CREATE TRIGGER reject_cleanup BEFORE DELETE ON reference_tracks "
            "BEGIN SELECT RAISE(ABORT,'simulated failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        ReferenceHousekeeping(store).check_next((0, 0))
    assert store.get_submission("partial")["reference_id"] == partial
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM landmarks").fetchone()[0] == 9


def test_cleanup_rolls_back_if_reverse_index_fails_during_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store(tmp_path / "references.db", True)
    store.initialize()
    partial, _ = publish_pair(store)

    def fail_delete(db: sqlite3.Connection, reference_id: int) -> int:
        raise ReverseIndexError("simulated damaged block")

    monkeypatch.setattr(
        "fingerprint_server.core.worker.housekeeping.delete_reference_landmarks", fail_delete
    )
    assert ReferenceHousekeeping(store).check_next((0, 0)) == (1, 2)
    assert "damaged reverse index" in caplog.text
    assert store.get_submission("partial")["reference_id"] == partial
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM landmarks").fetchone()[0] == 9


def test_changed_candidate_is_rechecked_before_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "references.db", True)
    store.initialize()
    partial, _ = publish_pair(store)
    housekeeping = ReferenceHousekeeping(store)
    original = housekeeping._candidate
    changed = False

    def alter_candidate(db, pair, deadline):
        nonlocal changed
        result = original(db, pair, deadline)
        if result is not None and not changed:
            changed = True
            with store.connect() as writer:
                writer.execute(
                    "UPDATE reference_tracks SET metadata=json_set(metadata,'$.album','Other') "
                    "WHERE reference_key=?",
                    (partial,),
                )
        return result

    monkeypatch.setattr(housekeeping, "_candidate", alter_candidate)
    assert housekeeping.check_next((0, 0)) == (1, 2)
    assert changed
    assert store.get_submission("partial") is not None


@pytest.mark.parametrize("unlinked", [False, True])
def test_compressed_submission_dependencies_are_checked(tmp_path: Path, unlinked: bool) -> None:
    store = Store(tmp_path / "references.db", True)
    store.initialize()
    publish_pair(store)
    with store.connect() as db:
        raw = db.execute("SELECT document FROM submissions WHERE id='partial'").fetchone()[0]
        if not unlinked:
            db.execute("UPDATE submissions SET document=? WHERE id='partial'", (raw + " " * 5000,))
    if unlinked:
        store.submit("unlinked", raw + " " * 5000, 10)
        assert store.compress_next_document(2) == 3
    else:
        assert store.compress_next_document(0) == 1
    assert ReferenceHousekeeping(store).check_next((0, 0)) == (1, 2)
    assert (store.get_submission("partial") is not None) == unlinked


async def test_worker_checks_references_only_when_idle(tmp_path: Path) -> None:
    config = online_settings(tmp_path)
    store = Store(config.database, True)
    store.initialize()
    checked = threading.Event()
    async with httpx.AsyncClient() as client:
        worker = Worker(store, config, client)
        worker._reference_check_due = 0

        def check_next(cursor):
            checked.set()
            return None

        worker.reference_housekeeping.check_next = check_next
        import asyncio

        task = asyncio.create_task(worker.run())
        try:
            assert await asyncio.to_thread(checked.wait, 5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


def test_containment_requires_every_hash_and_one_offset() -> None:
    deadline = time.monotonic() + 10
    partial = {(1, 0), (1, 2), (2, 4)}
    assert contained_offset(partial, {(1, 3), (1, 5), (2, 7), (3, 0)}, deadline) == 3
    assert contained_offset(partial, {(1, 3), (1, 5), (2, 8), (3, 0)}, deadline) is None
