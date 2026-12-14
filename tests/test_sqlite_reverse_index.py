"""Schema 16 reference/hash blocks: codec, migration, mutations and damage handling."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from test_metadata_gate import metadata, use_schema_fifteen_reverse_layout

from fingerprint_server.core.database.sqlite import Store
from fingerprint_server.core.database.sqlite.landmarks import (
    delete_reference_landmarks,
    insert_landmarks,
    migrate_reference_blocks,
)
from fingerprint_server.core.database.sqlite.migrations import DB_SCHEMA_VERSION
from fingerprint_server.core.database.sqlite.reverse_index import (
    BLOCK_SIZE,
    DIGEST_BYTES,
    ReverseIndexError,
    decode_block,
    encode_block,
    iter_reference_pairs,
    read_reference_hash_ids,
    rebuild_reference_blocks,
    verify_reference_blocks,
    write_reference_hash_ids,
)

BLOCKS = (
    "SELECT part,parts,hash_count,payload FROM landmark_reference_blocks "
    "WHERE reference_id=1 ORDER BY part"
)


def published(tmp_path: Path, count: int = 3) -> Store:
    store = Store(tmp_path / "reverse.db")
    store.initialize()
    for name in ("first", "second"):
        store.submit(name, "{}", 10)
        prints = [(f"{n:020x}", n) for n in range(1, count + 1)]
        store.finish(name, name, metadata(), prints)
    return store


def snapshot(store: Store) -> list[tuple[object, ...]]:
    with store.connect() as db:
        return [
            tuple(row)
            for query in (
                "SELECT * FROM landmarks ORDER BY 1,2,3",
                "SELECT * FROM landmark_reference_blocks ORDER BY 1,2",
                "SELECT id FROM landmark_hashes ORDER BY 1",
            )
            for row in db.execute(query)
        ]


@pytest.mark.parametrize(
    "count", [1, BLOCK_SIZE - 1, BLOCK_SIZE, BLOCK_SIZE + 1, 2 * BLOCK_SIZE + 1]
)
def test_blocks_round_trip_at_boundaries(tmp_path: Path, count: int) -> None:
    hash_ids = [n * n + (1 << 40) * (n % 3) for n in range(1, count + 1)]
    hash_ids.sort()
    store = published(tmp_path, 1)
    with store.connect() as db:
        write_reference_hash_ids(db, 1, hash_ids)
        assert read_reference_hash_ids(db, 1) == hash_ids
        rows = db.execute(BLOCKS).fetchall()
    assert [row["hash_count"] for row in rows[:-1]] == [BLOCK_SIZE] * (len(rows) - 1)
    assert {row["parts"] for row in rows} == {len(rows)}


@pytest.mark.parametrize(
    "damage",
    ["checksum", "version", "truncated", "extended", "other_reference", "other_part"],
)
def test_damaged_block_is_rejected(damage: str) -> None:
    payload = encode_block(7, 0, 1, [1, 200, 1 << 62])
    count = 3
    reference, part = 7, 0
    if damage == "checksum":
        payload = payload[:-1] + bytes([payload[-1] ^ 1])
    elif damage == "version":
        payload = b"\x02" + payload[1:]
    elif damage == "truncated":
        payload = payload[:2] + payload[-DIGEST_BYTES:]
    elif damage == "extended":
        payload = payload[:-DIGEST_BYTES] + b"\x01" + payload[-DIGEST_BYTES:]
    elif damage == "other_reference":
        reference = 8
    else:
        part = 1
    with pytest.raises(ReverseIndexError):
        decode_block(reference, part, 2 if part else 1, count, payload)


@pytest.mark.parametrize("body", [b"\x80\x00", b"\x00", b"\xff" * 9 + b"\x01", b"\x81"])
def test_non_canonical_values_are_rejected_even_with_valid_checksum(body: bytes) -> None:
    from fingerprint_server.core.database.sqlite.reverse_index import _digest

    raw = b"\x01" + body
    with pytest.raises(ReverseIndexError):
        decode_block(1, 0, 1, 1, raw + _digest(1, 0, 1, 1, raw))


@pytest.mark.parametrize("damage", ["missing_last", "missing_middle", "parts", "swapped"])
def test_inconsistent_block_sets_are_rejected(tmp_path: Path, damage: str) -> None:
    store = published(tmp_path, 1)
    with store.connect() as db:
        write_reference_hash_ids(db, 1, list(range(1, 2 * BLOCK_SIZE + 10)))
        write_reference_hash_ids(db, 2, list(range(1, 2 * BLOCK_SIZE + 10)))
        if damage == "missing_last":
            db.execute("DELETE FROM landmark_reference_blocks WHERE reference_id=1 AND part=2")
        elif damage == "missing_middle":
            db.execute("DELETE FROM landmark_reference_blocks WHERE reference_id=1 AND part=1")
        elif damage == "parts":
            db.execute("UPDATE landmark_reference_blocks SET parts=4 WHERE reference_id=1")
        else:
            db.execute(
                "UPDATE landmark_reference_blocks SET payload=(SELECT payload FROM "
                "landmark_reference_blocks WHERE reference_id=2 AND part=0) "
                "WHERE reference_id=1 AND part=0"
            )
        with pytest.raises(ReverseIndexError):
            read_reference_hash_ids(db, 1)
        with pytest.raises(ReverseIndexError):
            list(iter_reference_pairs(db))


def test_constraints_reject_oversized_or_unversioned_payloads(tmp_path: Path) -> None:
    store = published(tmp_path, 1)
    with store.connect() as db:
        for payload in (b"\x01" + b"\x80" * 20 + bytes(DIGEST_BYTES), b"\x02" + bytes(9)):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "UPDATE landmark_reference_blocks SET payload=? WHERE reference_id=1",
                    (payload,),
                )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE landmark_reference_blocks SET payload='text' WHERE reference_id=1")


def test_insert_batches_merge_and_deduplicate(tmp_path: Path) -> None:
    store = published(tmp_path, 1)
    with store.connect() as db:
        first = [(bytes([n % 256, n // 256]) + bytes(8), 1, n) for n in range(BLOCK_SIZE + 5)]
        insert_landmarks(db, first)
        insert_landmarks(db, [(bytes(10), 1, 9999), (b"\xff" * 10, 1, 1), (b"\xff" * 10, 1, 2)])
        expected = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT hash_id FROM landmark_postings WHERE reference_id=1 ORDER BY 1"
            )
        ]
        assert read_reference_hash_ids(db, 1) == expected
        assert len(expected) == BLOCK_SIZE + 7


def test_bulk_insert_without_index_requires_rebuild(tmp_path: Path) -> None:
    store = published(tmp_path, 1)
    with store.connect() as db:
        insert_landmarks(db, [(b"\xee" * 10, 2, 4)], reverse_index=False)
        assert read_reference_hash_ids(db, 2) == [1]
        assert rebuild_reference_blocks(db) == 3
        assert list(iter_reference_pairs(db)) == [(1, 1), (2, 1), (2, 2)]


def test_delete_refuses_damaged_or_overreaching_blocks(tmp_path: Path) -> None:
    store = published(tmp_path)
    before = snapshot(store)
    with store.connect() as db:
        payload = db.execute(
            "SELECT payload FROM landmark_reference_blocks WHERE reference_id=1"
        ).fetchone()[0]
        db.execute(
            "UPDATE landmark_reference_blocks SET payload=? WHERE reference_id=1",
            (payload[:-1] + bytes([payload[-1] ^ 1]),),
        )
        damaged = snapshot_rows(db)
        with pytest.raises(ReverseIndexError, match="checksum"):
            delete_reference_landmarks(db, 1)
        assert snapshot_rows(db) == damaged
        db.rollback()
    assert snapshot(store) == before
    with store.connect() as db:
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(99,?)", (b"\xaa" * 10,))
        write_reference_hash_ids(db, 1, [1, 2, 3, 99])
        with pytest.raises(ReverseIndexError, match="missing postings"):
            delete_reference_landmarks(db, 1)
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 6


def snapshot_rows(db: sqlite3.Connection) -> list[tuple[object, ...]]:
    return [tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")]


def test_schema_fifteen_upgrade_preserves_pairs_with_backup(tmp_path: Path) -> None:
    store = published(tmp_path, BLOCK_SIZE + 2)
    with store.connect() as db:
        expected = [
            tuple(row)
            for row in db.execute(
                "SELECT DISTINCT reference_id,hash_id FROM landmark_postings ORDER BY 1,2"
            )
        ]
        landmarks = snapshot_rows(db)
        use_schema_fifteen_reverse_layout(db)
        db.execute("PRAGMA user_version=15")
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        assert list(iter_reference_pairs(db)) == expected
        assert snapshot_rows(db) == landmarks
        assert (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='landmark_reference_hashes'"
            ).fetchone()[0]
            == 0
        )
    assert len(list(tmp_path.glob("*.pre-v15-*.bak"))) == 1


@pytest.mark.parametrize("difference", ["missing", "extra"])
def test_schema_fifteen_upgrade_rebuilds_differing_index(tmp_path: Path, difference: str) -> None:
    store = published(tmp_path)
    with store.connect() as db:
        expected = [
            tuple(row)
            for row in db.execute(
                "SELECT DISTINCT reference_id,hash_id FROM landmark_postings ORDER BY 1,2"
            )
        ]
        use_schema_fifteen_reverse_layout(db)
        if difference == "missing":
            db.execute("DELETE FROM landmark_reference_hashes WHERE reference_id=2 AND hash_id=3")
        else:
            db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(50,?)", (b"\xbb" * 10,))
            db.execute("INSERT INTO landmark_reference_hashes VALUES(1,50)")
        db.execute("PRAGMA user_version=15")
    store.initialize()
    with store.connect() as db:
        assert list(iter_reference_pairs(db)) == expected


def test_schema_fifteen_upgrade_rebuilds_swapped_reference_hash_pairs(tmp_path: Path) -> None:
    """Equal counts and per-column sums must not hide mismatched index pairs."""
    store = published(tmp_path, 2)
    with store.connect() as db:
        db.execute(
            "DELETE FROM landmark_postings WHERE "
            "(reference_id=1 AND hash_id=2) OR (reference_id=2 AND hash_id=1)"
        )
        use_schema_fifteen_reverse_layout(db)
        db.execute("DELETE FROM landmark_reference_hashes")
        db.executemany("INSERT INTO landmark_reference_hashes VALUES(?,?)", [(1, 2), (2, 1)])
        db.execute("PRAGMA user_version=15")
    store.initialize()
    with store.connect() as db:
        assert list(iter_reference_pairs(db)) == [(1, 1), (2, 2)]


def test_reverse_index_verification_rejects_swapped_pairs(tmp_path: Path) -> None:
    """Verification must check associations, not only their individual IDs."""
    store = published(tmp_path, 2)
    with store.connect() as db:
        db.execute(
            "DELETE FROM landmark_postings WHERE "
            "(reference_id=1 AND hash_id=2) OR (reference_id=2 AND hash_id=1)"
        )
        write_reference_hash_ids(db, 1, [2])
        write_reference_hash_ids(db, 2, [1])
        with pytest.raises(ReverseIndexError, match="does not match"):
            verify_reference_blocks(db)


@pytest.mark.parametrize("difference", ["missing", "extra"])
def test_reverse_index_verification_rejects_unequal_pairs(tmp_path: Path, difference: str) -> None:
    store = published(tmp_path)
    with store.connect() as db:
        if difference == "missing":
            write_reference_hash_ids(db, 1, [1, 2])
        else:
            db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(50,?)", (b"\xbb" * 10,))
            write_reference_hash_ids(db, 1, [1, 2, 3, 50])
        with pytest.raises(ReverseIndexError, match="does not match"):
            verify_reference_blocks(db)


def test_empty_reverse_index_migrates_and_verifies(tmp_path: Path) -> None:
    store = Store(tmp_path / "empty.db")
    store.initialize()
    with store.connect() as db:
        use_schema_fifteen_reverse_layout(db)
        db.execute("PRAGMA user_version=15")
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        assert verify_reference_blocks(db) == 0


def test_schema_fifteen_upgrade_failure_rolls_back(tmp_path: Path) -> None:
    store = published(tmp_path)
    with store.connect() as db:
        use_schema_fifteen_reverse_layout(db)
        db.execute("PRAGMA user_version=15")
    with store.connect() as db:
        before = [
            [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
            for table in ("landmark_reference_hashes", "landmark_postings")
        ]

    def interrupt(db: sqlite3.Connection) -> None:
        migrate_reference_blocks(db)
        raise RuntimeError("interrupted block migration")

    with (
        patch(
            "fingerprint_server.core.database.sqlite.migrations.migrate_reference_blocks",
            side_effect=interrupt,
        ),
        pytest.raises(RuntimeError, match="interrupted block migration"),
    ):
        store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 15
        assert [
            [tuple(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1,2")]
            for table in ("landmark_reference_hashes", "landmark_postings")
        ] == before
        assert (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='landmark_reference_blocks'"
            ).fetchone()[0]
            == 0
        )
    store.initialize()
    assert store.match([(f"{1:020x}", 1)])[0]["reference_id"] in {"first", "second"}


def test_changed_block_definition_is_rejected(tmp_path: Path) -> None:
    store = published(tmp_path, 1)
    with store.connect() as db:
        db.execute("ALTER TABLE landmark_reference_blocks RENAME TO old_blocks")
        db.execute(
            "CREATE TABLE landmark_reference_blocks (reference_id INTEGER NOT NULL,"
            "part INTEGER NOT NULL,parts INTEGER NOT NULL,hash_count INTEGER NOT NULL,"
            "payload BLOB NOT NULL,PRIMARY KEY(reference_id,part)) WITHOUT ROWID"
        )
        db.execute("INSERT INTO landmark_reference_blocks SELECT * FROM old_blocks")
        db.execute("DROP TABLE old_blocks")
    with pytest.raises(RuntimeError):
        store.initialize()
