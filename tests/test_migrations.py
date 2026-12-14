"""Versioned upgrades preserve stored content and the external recognition contract."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from test_metadata_gate import (
    LEGACY_SCHEMA,
    legacy_store,
    metadata,
    use_legacy_landmark_layout,
    use_schema_twelve_landmark_layout,
)

from fingerprint_server.core.database.logic import MAX_MATCH_CANDIDATES
from fingerprint_server.core.database.sqlite import MATCH_QUERY, QueryTooBroadError, Store
from fingerprint_server.core.database.sqlite.landmarks import (
    delete_reference_landmarks,
    insert_landmarks,
)
from fingerprint_server.core.database.sqlite.migrations import (
    DB_SCHEMA_VERSION,
    _migrate_binary_landmarks,
)
from fingerprint_server.core.database.sqlite.reverse_index import iter_reference_pairs


def snapshot(path: Path) -> list[tuple[str, list[tuple[object, ...]]]]:
    """Capture every user table and its rows without modifying the database."""
    with sqlite3.connect(path) as db:
        tables = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()
        return [(name, db.execute(f'SELECT * FROM "{name}"').fetchall()) for (name,) in tables]


def test_fresh_database_is_current_and_compact(tmp_path: Path) -> None:
    store = Store(tmp_path / "fresh.db")
    store.initialize()
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name='landmark_postings'").fetchone()[
            0
        ]
        assert "WITHOUT ROWID" in sql
    assert list(tmp_path.glob("*.bak")) == []


def test_schema_seven_upgrade_creates_reference_index_and_backup(tmp_path: Path) -> None:
    store = Store(tmp_path / "legacy.db")
    store.initialize()
    with store.connect() as db:
        use_legacy_landmark_layout(db)
        db.execute("DROP INDEX landmarks_reference")
        db.execute("PRAGMA user_version=7")
    before = snapshot(store.path)
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT payload FROM landmark_reference_blocks "
            "WHERE reference_id=? ORDER BY part",
            (1,),
        ).fetchall()
        assert any("PRIMARY KEY" in row[3] for row in plan)
    backups = list(tmp_path.glob("*.pre-v7-*.bak"))
    assert len(backups) == 1
    assert snapshot(backups[0]) == before
    store.initialize()
    assert list(tmp_path.glob("*.bak")) == backups


def test_schema_seven_index_failure_rolls_back(tmp_path: Path) -> None:
    store = Store(tmp_path / "legacy.db")
    store.initialize()
    with store.connect() as db:
        use_legacy_landmark_layout(db)
        db.execute("DROP INDEX landmarks_reference")
        db.execute("CREATE VIEW landmarks_reference AS SELECT 1")
        db.execute("PRAGMA user_version=7")
    before = snapshot(store.path)
    with pytest.raises(sqlite3.OperationalError, match="landmarks_reference"):
        store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
    assert snapshot(store.path) == before
    backup = next(tmp_path.glob("*.pre-v7-*.bak"))
    assert snapshot(backup) == before


@pytest.mark.parametrize(("version", "existing_gate"), [(0, False), (0, True), (1, True)])
def test_legacy_upgrade_preserves_content_and_external_keys(
    tmp_path: Path, version: int, existing_gate: bool
) -> None:
    payload = '{"original":"document"}'
    store = legacy_store(tmp_path / "legacy.db", json.dumps(metadata()), payload)
    with store.connect() as db:
        if existing_gate:
            db.execute(
                "ALTER TABLE reference_tracks ADD COLUMN publication_ready "
                "INTEGER NOT NULL DEFAULT 0"
            )
        db.execute(f"PRAGMA user_version={version}")
        if version == 1:
            db.execute("UPDATE reference_tracks SET publication_ready=1")
        db.execute(
            "INSERT INTO submissions(id,document,state,attempts,retry_at,error,created_at) "
            "VALUES('claimed','{}','processing',2,42,'retry',5)"
        )
        db.execute("INSERT INTO enrichment_cache VALUES('ISRC','{}',123)")
    before = snapshot(store.path)
    store.initialize()
    assert store.match([("0" * 20, 0)])[0]["reference_id"] == "legacy"
    original = store.get_submission("old")
    claimed = store.get_submission("claimed")
    assert original is not None and original["reference_id"] == "legacy"
    assert claimed is not None and claimed["state"] == "queued"
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        assert tuple(
            db.execute("SELECT reference_key,metadata,created_at FROM reference_tracks").fetchone()
        ) == ("legacy", json.dumps(metadata()), 0)
        assert tuple(
            db.execute(
                "SELECT typeof(hash),length(hash),hex(hash),typeof(reference_id),offset "
                "FROM landmarks"
            ).fetchone()
        ) == ("blob", 10, "0" * 20, "integer", 0)
        assert (
            db.execute("SELECT document FROM submissions WHERE id='old'").fetchone()[0] == payload
        )
        assert tuple(
            db.execute(
                "SELECT attempts,retry_at,error,created_at FROM submissions WHERE id='claimed'"
            ).fetchone()
        ) == (2, 42, "retry", 5)
        assert tuple(db.execute("SELECT * FROM enrichment_cache").fetchone()) == ("ISRC", "{}", 123)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    backups = list(tmp_path.glob("*.bak"))
    assert len(backups) == 1
    assert snapshot(backups[0]) == before
    after = snapshot(store.path)
    store.initialize()
    assert snapshot(store.path) == after
    assert list(tmp_path.glob("*.bak")) == backups


@pytest.mark.parametrize("failure", ["invalid_hash", "orphan", "interrupted"])
def test_failed_migration_rolls_back_without_reset(tmp_path: Path, failure: str) -> None:
    store = legacy_store(tmp_path / "legacy.db", json.dumps(metadata()))
    with store.connect() as db:
        if failure == "invalid_hash":
            db.execute("UPDATE landmarks SET hash='not a valid hash'")
        if failure == "orphan":
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE landmarks SET reference_id='missing'")
    before = snapshot(store.path)
    if failure == "interrupted":

        def fail_after_rebuild(db: sqlite3.Connection) -> None:
            _migrate_binary_landmarks(db)
            raise RuntimeError("interrupted")

        with (
            patch(
                "fingerprint_server.core.database.sqlite.migrations._migrate_binary_landmarks",
                side_effect=fail_after_rebuild,
            ),
            pytest.raises(RuntimeError, match="interrupted"),
        ):
            store.initialize()
    else:
        with pytest.raises((sqlite3.Error, RuntimeError)):
            store.initialize()
    assert snapshot(store.path) == before
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
    assert snapshot(next(tmp_path.glob("*.bak"))) == before


@pytest.mark.parametrize("version", [-1, DB_SCHEMA_VERSION + 1])
def test_unsupported_version_is_rejected_without_writes(tmp_path: Path, version: int) -> None:
    store = legacy_store(tmp_path / "legacy.db", json.dumps(metadata()))
    with store.connect() as db:
        db.execute(f"PRAGMA user_version={version}")
    before = store.path.read_bytes()
    with pytest.raises(RuntimeError, match="Unsupported fingerprint DB schema"):
        store.initialize()
    assert store.path.read_bytes() == before
    assert list(tmp_path.glob("*.bak")) == []


def test_unknown_unversioned_schema_is_not_stamped_current(tmp_path: Path) -> None:
    path = tmp_path / "unknown.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated(value TEXT)")
    with pytest.raises(RuntimeError, match="Unrecognized fingerprint database"):
        Store(path).initialize()
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("unrelated",)]


def test_binary_match_plan_and_reference_order_are_preserved(tmp_path: Path) -> None:
    store = Store(tmp_path / "matches.db")
    store.initialize()
    hashes = [(f"{index:020x}", index) for index in range(50)]
    for key in ("z-reference", "a-reference"):
        store.submit(key, "{}", 10)
        store.finish(key, key, {**metadata(), "title": key}, hashes)
    result = store.match(hashes)
    assert [row["reference_id"] for row in result] == ["a-reference", "z-reference"]
    assert all(row["matched_landmarks"] == 50 for row in result)
    assert all(row["offset_seconds"] == 0 for row in result)
    with store.connect() as db:
        db.execute("CREATE TEMP TABLE query(hash BLOB,offset INTEGER,idx INTEGER)")
        db.executemany(
            "INSERT INTO query VALUES(?,?,?)",
            (
                (bytes.fromhex(digest), offset, index)
                for index, (digest, offset) in enumerate(hashes)
            ),
        )
        plan = [row["detail"] for row in db.execute("EXPLAIN QUERY PLAN " + MATCH_QUERY)]
        assert any("SEARCH h USING INDEX" in step for step in plan)
        buffer_plan = [
            row["detail"]
            for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT reference_id,offset "
                "FROM landmark_postings WHERE hash_id=?",
                (1,),
            )
        ]
        assert any("SEARCH landmark_postings USING PRIMARY KEY" in step for step in buffer_plan)


def test_schema_ten_dictionary_upgrade_preserves_shared_hashes_and_backup(tmp_path: Path) -> None:
    store = Store(tmp_path / "schema-ten.db")
    store.initialize()
    for submission, reference, hashes in (
        ("one", "first", [("0" * 20, 1), ("0" * 20, 3), ("f" * 20, 5)]),
        ("two", "second", [("0" * 20, 2), ("a" * 20, 4)]),
    ):
        store.submit(submission, "{}", 10)
        store.finish(submission, reference, metadata(), hashes)
    with store.connect() as db:
        use_legacy_landmark_layout(db)
        db.execute("PRAGMA user_version=10")
        before = [
            tuple(row)
            for row in db.execute(
                "SELECT hash,reference_id,offset FROM landmarks ORDER BY hash,reference_id,offset"
            )
        ]
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT hash,reference_id,offset FROM landmarks ORDER BY hash,reference_id,offset"
            )
        ] == before
        assert db.execute("SELECT count(*) FROM landmark_hashes").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM landmarks").fetchone()[0] == 5
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    backup = next(tmp_path.glob("*.pre-v10-*.bak"))
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert (
            db.execute(
                "SELECT hash,reference_id,offset FROM landmarks ORDER BY hash,reference_id,offset"
            ).fetchall()
            == before
        )
    store.initialize()
    assert list(tmp_path.glob("*.bak")) == [backup]


def test_dictionary_migration_rolls_back_and_can_retry(tmp_path: Path) -> None:
    from fingerprint_server.core.database.sqlite.migrations import _migrate_landmark_dictionary

    store = Store(tmp_path / "schema-ten.db")
    store.initialize()
    store.submit("one", "{}", 10)
    store.finish("one", "first", metadata(), [("0" * 20, 1)])
    with store.connect() as db:
        use_legacy_landmark_layout(db)
        db.execute("PRAGMA user_version=10")
    before = snapshot(store.path)

    def interrupt(db: sqlite3.Connection) -> None:
        _migrate_landmark_dictionary(db)
        raise RuntimeError("interrupted dictionary migration")

    with (
        patch(
            "fingerprint_server.core.database.sqlite.migrations._migrate_landmark_dictionary",
            side_effect=interrupt,
        ),
        pytest.raises(RuntimeError, match="interrupted dictionary"),
    ):
        store.initialize()
    assert snapshot(store.path) == before
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
    store.initialize()
    assert store.match([("0" * 20, 1)])[0]["reference_id"] == "first"


def test_schema_twelve_reverse_index_upgrade_preserves_and_deletes_landmarks(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "schema-twelve.db")
    store.initialize()
    for name in ("first", "second"):
        store.submit(name, "{}", 10)
        store.finish(name, name, metadata(), [("0" * 20, 1), ("0" * 20, 3), ("f" * 20, 5)])
    with store.connect() as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")]
        use_schema_twelve_landmark_layout(db)
        db.execute("PRAGMA user_version=12")
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        assert [
            tuple(row) for row in db.execute("SELECT * FROM landmarks ORDER BY 1,2,3")
        ] == before
        assert list(iter_reference_pairs(db)) == [(1, 1), (1, 2), (2, 1), (2, 2)]
        first = db.execute(
            "SELECT id FROM reference_tracks WHERE reference_key='first'"
        ).fetchone()[0]
        assert delete_reference_landmarks(db, first) == 3
        assert db.execute("SELECT count(*) FROM landmarks").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM landmark_hashes").fetchone()[0] == 2
        assert list(iter_reference_pairs(db)) == [(2, 1), (2, 2)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(list(tmp_path.glob("*.pre-v12-*.bak"))) == 1


def test_schema_twelve_reverse_index_failure_rolls_back(tmp_path: Path) -> None:
    from fingerprint_server.core.database.sqlite.migrations import migrate_reference_hashes

    store = Store(tmp_path / "interrupted.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("0" * 20, 1)])
    with store.connect() as db:
        use_schema_twelve_landmark_layout(db)
        db.execute("PRAGMA user_version=12")
    before = snapshot(store.path)

    def interrupt(db: sqlite3.Connection) -> None:
        migrate_reference_hashes(db)
        raise RuntimeError("interrupted reverse index migration")

    with (
        patch(
            "fingerprint_server.core.database.sqlite.migrations.migrate_reference_hashes",
            side_effect=interrupt,
        ),
        pytest.raises(RuntimeError, match="interrupted reverse index migration"),
    ):
        store.initialize()
    assert snapshot(store.path) == before
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12
    store.initialize()
    assert store.match([("0" * 20, 1)])[0]["reference_id"] == "first"


def test_reference_hashes_cover_insert_batches(tmp_path: Path) -> None:
    store = Store(tmp_path / "batches.db")
    store.initialize()
    store.submit("first", "{}", 10)
    store.finish("first", "first", metadata(), [("0" * 20, 1)])
    with store.connect() as db:
        reference = db.execute("SELECT id FROM reference_tracks").fetchone()[0]
        insert_landmarks(db, [(bytes(10), reference, 3)])
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 2
        assert list(iter_reference_pairs(db)) == [(reference, 1)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_missing_dictionary_reference_index_is_rejected(tmp_path: Path) -> None:
    store = Store(tmp_path / "incomplete.db")
    store.initialize()
    with store.connect() as db:
        use_schema_twelve_landmark_layout(db)
        db.execute("DROP INDEX landmark_postings_reference")
        db.execute("PRAGMA user_version=12")
    with pytest.raises(RuntimeError, match="landmark indexes"):
        store.initialize()


def test_invalid_publication_rolls_back_dictionary_and_reference(tmp_path: Path) -> None:
    store = Store(tmp_path / "duplicate.db")
    store.initialize()
    store.submit("one", "{}", 10)
    with pytest.raises(sqlite3.IntegrityError):
        store.finish("one", "first", metadata(), [("0" * 20, 1), ("0" * 20, 1)])
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM landmark_hashes").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0] == 0
    assert store.get_submission("one")["state"] == "queued"


def test_invalid_schema_ten_hash_rolls_back(tmp_path: Path) -> None:
    store = Store(tmp_path / "invalid-hash.db")
    store.initialize()
    store.submit("one", "{}", 10)
    store.finish("one", "first", metadata(), [("0" * 20, 1)])
    with store.connect() as db:
        use_legacy_landmark_layout(db)
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute("UPDATE landmarks SET hash=?", (b"short",))
        db.execute("PRAGMA user_version=10")
    before = snapshot(store.path)
    with pytest.raises(sqlite3.IntegrityError):
        store.initialize()
    assert snapshot(store.path) == before
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10


def test_versioned_legacy_missing_gate_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "broken.db"
    with sqlite3.connect(path) as db:
        db.executescript(LEGACY_SCHEMA)
        db.execute("PRAGMA user_version=1")
    with pytest.raises(RuntimeError, match="Unrecognized fingerprint database columns"):
        Store(path).initialize()


def test_binary_lookup_retains_candidate_limit(tmp_path: Path) -> None:
    store = Store(tmp_path / "broad.db")
    store.initialize()
    store.submit("broad", "{}", 10)
    store.finish(
        "broad",
        "broad",
        metadata(),
        [("0" * 20, offset) for offset in range(MAX_MATCH_CANDIDATES + 1)],
    )
    with pytest.raises(QueryTooBroadError):
        store.match([("0" * 20, 0)])


def test_failed_migration_can_be_retried_from_original_data(tmp_path: Path) -> None:
    store = legacy_store(tmp_path / "retry.db", json.dumps(metadata()))
    with (
        patch(
            "fingerprint_server.core.database.sqlite.migrations._migrate_binary_landmarks",
            side_effect=RuntimeError("interrupted"),
        ),
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        store.initialize()
    store.initialize()
    assert store.match([("0" * 20, 0)])[0]["reference_id"] == "legacy"
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION


def test_upgrade_backup_includes_committed_wal_data(tmp_path: Path) -> None:
    path = tmp_path / "wal.db"
    source = sqlite3.connect(path)
    try:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("PRAGMA wal_autocheckpoint=0")
        source.executescript(LEGACY_SCHEMA)
        source.execute(
            "INSERT INTO reference_tracks VALUES('from-wal',?,0)", (json.dumps(metadata()),)
        )
        source.execute("INSERT INTO landmarks VALUES(?,'from-wal',0)", ("0" * 20,))
        source.commit()
        assert path.with_name(f"{path.name}-wal").stat().st_size > 0
        before = snapshot(path)
        Store(path).initialize()
        assert snapshot(next(tmp_path.glob("*.bak"))) == before
        assert Store(path).match([("0" * 20, 0)])[0]["reference_id"] == "from-wal"
    finally:
        source.close()


def test_wrong_column_types_are_not_guessed_during_upgrade(tmp_path: Path) -> None:
    path = tmp_path / "wrong-types.db"
    with sqlite3.connect(path) as db:
        db.executescript(LEGACY_SCHEMA.replace("hash TEXT", "hash INTEGER"))
    with pytest.raises(RuntimeError, match="Unrecognized fingerprint database column types"):
        Store(path).initialize()
    assert list(tmp_path.glob("*.bak")) == []
