"""Verify integrity and losslessness of compact SQLite posting blocks."""

import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from test_metadata_gate import metadata, use_schema_sixteen_posting_layout
from test_server import settings

from fingerprint_server.core.database.sqlite import Store, posting_blocks
from fingerprint_server.core.database.sqlite.landmarks import (
    delete_reference_landmarks,
    insert_landmarks,
)
from fingerprint_server.core.database.sqlite.posting_blocks import (
    BLOCK_SIZE,
    PostingBlockError,
    decode_block,
    encode_block,
    iter_postings,
    merge_postings,
    read_blocks,
    write_blocks,
)
from fingerprint_server.core.database.sqlite.reverse_index import ReverseIndexError
from fingerprint_server.core.worker import Worker


@pytest.mark.parametrize("count", [1, BLOCK_SIZE - 1, BLOCK_SIZE, BLOCK_SIZE + 1])
def test_posting_blocks_preserve_order_and_values(count: int) -> None:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE landmark_posting_blocks(hash_id INTEGER,part INTEGER,parts INTEGER,"
        "posting_count INTEGER,payload BLOB,PRIMARY KEY(hash_id,part))"
    )
    db.execute("CREATE TABLE landmark_hashes(id INTEGER PRIMARY KEY,posting_parts INTEGER)")
    db.execute("INSERT INTO landmark_hashes VALUES(3,0)")
    postings = [(1 + index // 3, index * 1000) for index in range(count)]
    write_blocks(db, 3, postings)
    expected_parts = db.execute("SELECT posting_parts FROM landmark_hashes").fetchone()[0]
    assert read_blocks(db, 3, expected_parts) == postings


@pytest.mark.parametrize("damage", ["checksum", "other_hash", "other_part", "truncated"])
def test_corrupt_posting_blocks_are_rejected(damage: str) -> None:
    payload = encode_block(3, 0, 1, [(1, 0), (1, 500), (5_000_000_000, 32)])
    hash_id, part = 3, 0
    if damage == "checksum":
        payload = payload[:-1] + bytes([payload[-1] ^ 1])
    elif damage == "other_hash":
        hash_id = 4
    elif damage == "other_part":
        part = 1
    else:
        payload = payload[:-1]
    with pytest.raises(PostingBlockError):
        decode_block(hash_id, part, 2 if part else 1, 3, payload)


def test_posting_buffer_rejects_duplicate_pairs() -> None:
    assert list(merge_postings([(1, 2), (3, 4)], [(2, 1)])) == [(1, 2), (2, 1), (3, 4)]
    with pytest.raises(PostingBlockError, match="Duplicate"):
        list(merge_postings([(1, 2)], [(1, 2)]))


def test_buffer_compaction_preserves_recognition_and_reference_deletion(tmp_path: Path) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    prints = [(f"{index:020x}", index) for index in range(300)]
    for reference in ("first", "second"):
        store.submit(reference, "{}", 10)
        store.finish(reference, reference, metadata(), prints)
    before = store.match(prints[:30])
    with store.connect() as db:
        expected = [tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")]
    assert 0 < store.compact_landmarks() <= 128
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] > 0
        assert db.execute("SELECT count(*) FROM landmark_posting_blocks").fetchone()[0] > 0
        actual = [tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")]
        assert actual == expected
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate landmark"):
            insert_landmarks(db, [(bytes.fromhex(prints[0][0]), 1, prints[0][1])])
    assert store.match(prints[:30]) == before
    with store.connect() as db:
        assert delete_reference_landmarks(db, 1) == len(prints)
        remaining = [tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")]
        assert remaining == [entry for entry in expected if entry[1] == 2]
    assert [row["reference_id"] for row in store.match(prints[:30])] == ["second"]


def test_missing_entire_block_set_is_rejected(tmp_path: Path) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4)])
    assert store.compact_landmarks() == 1
    with store.connect() as db:
        db.execute("DELETE FROM landmark_posting_blocks")
    with pytest.raises(PostingBlockError, match="Incomplete"):
        store.match([("01" * 10, 4)])


@pytest.mark.parametrize("part", [0, 1, 2])
def test_missing_individual_block_is_rejected(part: int) -> None:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE landmark_posting_blocks(hash_id INTEGER,part INTEGER,parts INTEGER,"
        "posting_count INTEGER,payload BLOB,PRIMARY KEY(hash_id,part))"
    )
    db.execute("CREATE TABLE landmark_hashes(id INTEGER PRIMARY KEY,posting_parts INTEGER)")
    db.execute("INSERT INTO landmark_hashes VALUES(3,0)")
    write_blocks(db, 3, [(index + 1, 0) for index in range(BLOCK_SIZE * 2 + 1)])
    db.execute("DELETE FROM landmark_posting_blocks WHERE hash_id=3 AND part=?", (part,))
    with pytest.raises(PostingBlockError, match="Incomplete"):
        read_blocks(db, 3, 3)


def test_deletion_rolls_back_if_later_posting_block_is_damaged(tmp_path: Path) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4), ("02" * 10, 5)])
    while store.compact_landmarks():
        pass
    with store.connect() as db:
        payload = db.execute(
            "SELECT payload FROM landmark_posting_blocks WHERE hash_id=2"
        ).fetchone()[0]
        db.execute(
            "UPDATE landmark_posting_blocks SET payload=? WHERE hash_id=2",
            (payload[:-1] + bytes([payload[-1] ^ 1]),),
        )
        before = [
            tuple(row)
            for row in db.execute(
                "SELECT hash_id,part,parts,posting_count,payload FROM landmark_posting_blocks "
                "ORDER BY hash_id,part"
            )
        ]
        with pytest.raises(ReverseIndexError, match="Damaged posting blocks"):
            delete_reference_landmarks(db, 1)
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT hash_id,part,parts,posting_count,payload FROM landmark_posting_blocks "
                "ORDER BY hash_id,part"
            )
        ] == before
        assert db.execute("SELECT count(*) FROM landmark_reference_blocks").fetchone()[0] == 1


@pytest.mark.parametrize("reverse_index", [False, True])
def test_duplicate_in_blocks_is_rejected_even_without_reverse_index(
    tmp_path: Path, reverse_index: bool
) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4)])
    assert store.compact_landmarks() == 1
    with store.connect() as db:
        db.execute("DELETE FROM landmark_reference_blocks")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate landmark"):
            insert_landmarks(db, [(bytes.fromhex("01" * 10), 1, 4)], reverse_index=reverse_index)
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 0


def test_reader_snapshot_remains_consistent_during_compaction(tmp_path: Path) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4)])
    with store.connect() as reader:
        reader.execute("BEGIN")
        hash_id, parts = reader.execute("SELECT id,posting_parts FROM landmark_hashes").fetchone()
        assert list(iter_postings(reader, hash_id, parts)) == [(1, 4)]
        assert store.compact_landmarks() == 1
        assert list(iter_postings(reader, hash_id, parts)) == [(1, 4)]
        assert reader.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 1
    with store.connect() as fresh:
        assert fresh.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 0
        parts = fresh.execute("SELECT posting_parts FROM landmark_hashes").fetchone()[0]
        assert list(iter_postings(fresh, hash_id, parts)) == [(1, 4)]


def test_compaction_allows_readers_and_serializes_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    prints = [("01" * 10, 4)]
    store.finish("first", "first", metadata(), prints)
    expected = store.match(prints)
    started, release = threading.Event(), threading.Event()
    original_write = posting_blocks.write_blocks

    def pause(db: sqlite3.Connection, hash_id: int, pairs: list[tuple[int, int]]) -> None:
        original_write(db, hash_id, pairs)
        started.set()
        if not release.wait(5):
            raise TimeoutError("Compaction was not released")

    monkeypatch.setattr(posting_blocks, "write_blocks", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        compacting = pool.submit(store.compact_landmarks)
        try:
            assert started.wait(5)
            assert store.match(prints) == expected
            submitting = pool.submit(store.submit, "second", "{}", 10)
        finally:
            release.set()
        assert compacting.result(timeout=5) == 1
        assert submitting.result(timeout=5)
    assert store.match(prints) == expected


async def test_worker_compacts_even_when_submissions_are_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4)])
    store.submit("second", "{}", 10)
    original_claim = store.claim

    def claim_and_stop(pending_ids: list[str] | None = None) -> None:
        assert original_claim(pending_ids)["id"] == "second"
        with store.connect() as db:
            assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 0
        raise RuntimeError("Claim observed")

    monkeypatch.setattr(store, "claim", claim_and_stop)
    async with httpx.AsyncClient() as client:
        worker = Worker(store, settings(tmp_path, musicbrainz_enabled=False), client)
        worker._posting_check_due = 0
        with pytest.raises(RuntimeError, match="Claim observed"):
            await worker.run()


def test_compaction_respects_time_budget_between_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4), ("02" * 10, 5)])
    times = iter((0.0, 1.0))
    monkeypatch.setattr(posting_blocks.time, "monotonic", lambda: next(times))
    assert store.compact_landmarks() == 1
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM landmark_posting_blocks").fetchone()[0] == 1


@pytest.mark.parametrize("after_commit", [False, True])
def test_compaction_survives_process_exit(tmp_path: Path, after_commit: bool) -> None:
    path = tmp_path / "postings.db"
    store = Store(path)
    store.initialize()
    store.submit("first", "{}", 10)
    prints = [("01" * 10, 4)]
    store.finish("first", "first", metadata(), prints)
    script = """
import os
import sys
from pathlib import Path
from fingerprint_server.core.database.sqlite import Store, posting_blocks

if sys.argv[2] == "before":
    original = posting_blocks.write_blocks
    def interrupt(db, hash_id, pairs):
        original(db, hash_id, pairs)
        os._exit(37)
    posting_blocks.write_blocks = interrupt
Store(Path(sys.argv[1])).compact_landmarks()
os._exit(37)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(path), "after" if after_commit else "before"],
        check=False,
        timeout=10,
    )
    assert result.returncode == 37
    with store.connect() as db:
        buffered = db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0]
        blocks = db.execute("SELECT count(*) FROM landmark_posting_blocks").fetchone()[0]
        assert (buffered, blocks) == ((0, 1) if after_commit else (1, 0))
        hash_id, parts = db.execute("SELECT id,posting_parts FROM landmark_hashes").fetchone()
        assert list(iter_postings(db, hash_id, parts)) == [(1, 4)]
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_failed_block_migration_keeps_original_schema_and_postings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    prints = [("01" * 10, 4), ("02" * 10, 7)]
    store.finish("first", "first", metadata(), prints)
    with store.connect() as db:
        use_schema_sixteen_posting_layout(db)
        db.execute("PRAGMA user_version=16")
        original = [tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")]
    original_write = posting_blocks.write_blocks
    written = 0

    def interrupt(db: sqlite3.Connection, hash_id: int, pairs: list[tuple[int, int]]) -> None:
        nonlocal written
        original_write(db, hash_id, pairs)
        written += 1
        if written == 2:
            raise RuntimeError("Simulated interruption")

    monkeypatch.setattr(posting_blocks, "write_blocks", interrupt)
    with pytest.raises(RuntimeError, match="Simulated interruption"):
        store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 16
        assert [
            tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")
        ] == original
        assert (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='landmark_posting_blocks'"
            ).fetchone()[0]
            == 0
        )
    assert len(list(tmp_path.glob("*.pre-v16-*.bak"))) == 1


def test_migration_rejects_orphaned_posting_before_converting(tmp_path: Path) -> None:
    path = tmp_path / "postings.db"
    store = Store(path)
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("01" * 10, 4)])
    with store.connect() as db:
        use_schema_sixteen_posting_layout(db)
        db.execute("PRAGMA user_version=16")
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO landmark_postings VALUES(1,9999,5)")
    with pytest.raises(PostingBlockError, match="orphaned"):
        store.initialize()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 16
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 2


def test_failed_compaction_rolls_back_the_whole_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "postings.db")
    store.initialize()
    store.submit("first", "{}", 10)
    prints = [("01" * 10, 4), ("02" * 10, 7)]
    store.finish("first", "first", metadata(), prints)
    original_write = posting_blocks.write_blocks
    written = 0

    def interrupt(db: sqlite3.Connection, hash_id: int, pairs: list[tuple[int, int]]) -> None:
        nonlocal written
        original_write(db, hash_id, pairs)
        written += 1
        if written == 2:
            raise RuntimeError("Simulated interruption")

    monkeypatch.setattr(posting_blocks, "write_blocks", interrupt)
    monkeypatch.setattr(posting_blocks, "COMPACTION_BUDGET_SECONDS", 60)
    with pytest.raises(RuntimeError, match="Simulated interruption"):
        store.compact_landmarks()
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM landmark_posting_blocks").fetchone()[0] == 0
    assert store.match(prints)
