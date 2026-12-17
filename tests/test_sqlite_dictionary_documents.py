"""Verify dictionary-backed documents, bounded caching and offline migration."""

import base64
import hashlib
import json
import runpy
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
from audio_fingerprint.codec import encode_document
from test_metadata_gate import use_schema_seventeen_document_layout
from test_server import settings
from test_sqlite_document_compression import submission

from fingerprint_server.core.database import create_store
from fingerprint_server.core.database.sqlite import Store, documents
from fingerprint_server.core.database.sqlite import dictionary_documents as codec
from fingerprint_server.core.database.sqlite.landmarks import delete_reference_landmarks
from fingerprint_server.core.database.sqlite.migrations import initialize_database
from fingerprint_server.core.database.sqlite.reverse_index import (
    ReverseIndexError,
    write_reference_hash_ids,
)
from fingerprint_server.core.schemas import decode_submission


def published(store: Store, identifier: str = "item", *, compact: bool = True) -> str:
    """Store a representative compact document with unique, incompressible hashes."""
    data = json.loads(submission())
    data["fingerprints"] = sorted(
        [[hashlib.sha1(str(index).encode()).hexdigest()[:20], index % 100] for index in range(2048)]
    )
    raw = json.dumps(encode_document(data), ensure_ascii=False, indent=1) + "\n"
    store.submit(identifier, raw, 10)
    parsed = decode_submission(raw)
    store.finish(
        identifier,
        identifier,
        parsed.metadata.model_dump(exclude_none=True),
        parsed.fingerprints,
        verified=True,
    )
    if compact:
        with store.connect() as db:
            rowid = db.execute(
                "SELECT rowid FROM submissions WHERE id=?", (identifier,)
            ).fetchone()[0]
        assert store.compress_next_document(rowid - 1) == rowid
    return raw


def read_document(store: Store, identifier: str = "item", *, cache: bool = True) -> str:
    """Restore a retained document using its own database and optional cache."""
    with store.connect() as db:
        row = db.execute(
            "SELECT document,document_compressed,document_bytes FROM submissions WHERE id=?",
            (identifier,),
        ).fetchone()
        return documents.restore_document(
            *row, db=db, cache=store.document_cache if cache else None
        )


@pytest.mark.parametrize("cache_mib", [0, 1, 256])
def test_dictionary_round_trip_queue_and_recognition(tmp_path: Path, cache_mib: int) -> None:
    store = Store(tmp_path / "store.db", document_cache_mib=cache_mib)
    store.initialize()
    raw = published(store)
    with store.connect() as db:
        row = db.execute("SELECT document_compressed FROM submissions WHERE id='item'").fetchone()
        assert row[0].startswith(codec.MAGIC)
        assert len(row[0]) < len(documents._compress_document(raw.encode()))
        assert db.execute("SELECT count(*) FROM submission_document_references").fetchone()[0] == 1
    assert read_document(store) == raw
    assert read_document(store, cache=False) == raw
    assert store.document_cache.retained_bytes <= cache_mib * 1024 * 1024
    assert store.submit("item", raw, 10)["document"] == raw
    before = store.match(decode_submission(raw).fingerprints[:40])
    assert before
    store.initialize()
    assert store.match(decode_submission(raw).fingerprints[:40]) == before
    with store.connect() as db:
        db.execute("UPDATE submissions SET state=0 WHERE id='item'")
    claimed = store.claim()
    assert claimed is not None and claimed["document"] == raw


def test_reference_deletion_materializes_documents_and_cleans_dependency(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = published(store)
    with store.connect() as db:
        internal = db.execute("SELECT id FROM reference_tracks").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM reference_tracks WHERE id=?", (internal,))
        assert delete_reference_landmarks(db, internal) == 2048
        db.execute("DELETE FROM reference_tracks WHERE id=?", (internal,))
        assert db.execute("SELECT count(*) FROM landmark_hashes").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM submission_document_references").fetchone()[0] == 0
    assert read_document(store) == raw
    assert store.submit("item", raw, 10)["document"] == raw


def test_submission_deletion_cascades_without_deleting_shared_hashes(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    published(store)
    assert store.delete_submission("item")
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM submission_document_references").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM landmark_hashes").fetchone()[0] == 2048


def test_failed_reference_deletion_rolls_back_document_materialization(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = published(store)
    with store.connect() as db:
        blob = bytearray(
            db.execute("SELECT payload FROM landmark_reference_blocks WHERE part=0").fetchone()[0]
        )
        blob[-1] ^= 1
        db.execute("UPDATE landmark_reference_blocks SET payload=? WHERE part=0", (bytes(blob),))
    with store.connect() as db:
        with pytest.raises(ReverseIndexError):
            delete_reference_landmarks(db, 1)
        assert (
            db.execute("SELECT substr(document_compressed,1,4) FROM submissions").fetchone()[0]
            == codec.MAGIC
        )
        assert db.execute("SELECT count(*) FROM submission_document_references").fetchone()[0] == 1
    assert read_document(store) == raw


def test_compression_defers_when_dictionary_changes_during_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = published(store, compact=False)
    original = documents.compress_dictionary_document

    def change_dictionary(
        db: sqlite3.Connection, data: bytes, reference: str | None
    ) -> tuple[bytes, int] | None:
        candidate = original(db, data, reference)
        with store.connect() as writer:
            writer.execute("INSERT INTO landmark_hashes(id,hash) VALUES(9999,?)", (b"q" * 10,))
            writer.execute("DELETE FROM landmark_hashes WHERE id=9999")
        return candidate

    monkeypatch.setattr(documents, "compress_dictionary_document", change_dictionary)
    caplog.set_level("INFO")
    assert store.compress_next_document(0) == 1
    assert "dictionary changed" in caplog.text
    assert read_document(store) == raw
    with store.connect() as db:
        assert db.execute("SELECT document_optimized FROM submissions").fetchone()[0] == 0


def test_cache_handles_reused_ids_rollback_and_new_hashes(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db", document_cache_mib=1)
    store.initialize()
    with store.connect() as db:
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(1,?)", (b"a" * 10,))
    store.document_cache = codec.DocumentHashCache(store.path, 1)
    ids = np.array([1], dtype=np.uint64)
    with store.connect() as db:
        assert store.document_cache.hashes(db, ids).tobytes() == b"a" * 10
        db.execute("DELETE FROM landmark_hashes WHERE id=1")
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(1,?)", (b"b" * 10,))
        assert store.document_cache.hashes(db, ids).tobytes() == b"b" * 10
        db.rollback()
        assert store.document_cache.hashes(db, ids).tobytes() == b"a" * 10
    with store.connect() as db:
        db.execute("DELETE FROM landmark_hashes WHERE id=1")
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(1,?)", (b"c" * 10,))
    with store.connect() as db:
        assert store.document_cache.hashes(db, ids).tobytes() == b"c" * 10
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(2,?)", (b"d" * 10,))
        assert (
            store.document_cache.hashes(db, np.array([2], dtype=np.uint64)).tobytes() == b"d" * 10
        )
        db.rollback()
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(2,?)", (b"e" * 10,))
        assert (
            store.document_cache.hashes(db, np.array([2], dtype=np.uint64)).tobytes() == b"e" * 10
        )


def test_cache_bounds_sparse_ids_and_concurrent_readers(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db", document_cache_mib=1)
    store.initialize()
    raw = published(store)
    with store.connect() as db:
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(?,?)", ((1 << 40), b"x" * 10))
    store.document_cache = codec.DocumentHashCache(store.path, 1)
    with ThreadPoolExecutor(max_workers=4) as executor:
        assert list(executor.map(lambda _: read_document(store), range(8))) == [raw] * 8
    with store.connect() as db:
        ids = np.array([1 << 40], dtype=np.uint64)
        assert store.document_cache.hashes(db, ids).tobytes() == b"x" * 10
    assert store.document_cache.retained_bytes <= 1024 * 1024


@pytest.mark.parametrize("damage", ["truncated", "extra", "checksum", "missing_hash", "wrong_hash"])
def test_damage_is_explicit_and_never_claims_job(tmp_path: Path, damage: str) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    published(store)
    with store.connect() as db:
        blob = db.execute("SELECT document_compressed FROM submissions").fetchone()[0]
        if damage == "missing_hash":
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DELETE FROM landmark_hashes WHERE id=1")
        elif damage == "wrong_hash":
            db.execute("UPDATE landmark_hashes SET hash=? WHERE id=1", (b"z" * 10,))
        else:
            damaged = (
                blob[:-1]
                if damage == "truncated"
                else blob + b"extra"
                if damage == "extra"
                else blob[: codec.HEADER.size - 1]
                + bytes([blob[codec.HEADER.size - 1] ^ 1])
                + blob[codec.HEADER.size :]
            )
            db.execute("UPDATE submissions SET document_compressed=?", (damaged,))
        db.execute("UPDATE submissions SET state=0")
    with pytest.raises(ValueError):
        store.claim()
    queued = store.get_submission("item")
    assert queued is not None and queued["state"] == "queued"


def test_offline_migration_checks_all_documents_and_exports_original(tmp_path: Path) -> None:
    pytest.importorskip("psycopg")
    migration = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts" / "migrate_sqlite_to_postgres.py")
    )
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = published(store, compact=False)
    store.submit("unlinked", raw, 10)
    with store.connect() as db:
        use_schema_seventeen_document_layout(db)
        db.execute("PRAGMA user_version=17")
    before = store.match(decode_submission(raw).fingerprints[:40])
    store.initialize()
    assert read_document(store) == read_document(store, "unlinked") == raw
    assert store.match(decode_submission(raw).fingerprints[:40]) == before
    with store.connect() as db:
        migration["validate_source"](db)
        exported = list(migration["source_rows"](db, "submissions"))
        assert {row[1] for row in exported} == {raw}
        assert db.execute("PRAGMA user_version").fetchone()[0] == 18
    store.initialize()
    assert len(list(tmp_path.glob("*.bak"))) == 1


def test_migration_rolls_back_documents_schema_and_dependency_table_on_error(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = published(store, compact=False)
    store.submit("bad", raw, 10)
    with store.connect() as db:
        use_schema_seventeen_document_layout(db)
        db.execute(
            "UPDATE submissions SET document='{}',document_compressed=?,"
            "document_bytes=100,document_chars=100 WHERE id='bad'",
            (b"bad",),
        )
        db.execute("PRAGMA user_version=17")
    with pytest.raises(ValueError):
        store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 17
        assert db.execute("SELECT document FROM submissions WHERE id='item'").fetchone()[0] == raw
        assert (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='submission_document_references'"
            ).fetchone()
            is None
        )
        db.execute("DELETE FROM submissions WHERE id='bad'")
    store.initialize()
    assert read_document(store) == raw


def test_migration_interruption_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = published(store, compact=False)
    with store.connect() as db:
        use_schema_seventeen_document_layout(db)
        db.execute("PRAGMA user_version=17")
    original = codec.compress_dictionary_document

    def interrupt(
        db: sqlite3.Connection, data: bytes, reference: str | None
    ) -> tuple[bytes, int] | None:
        original(db, data, reference)
        raise KeyboardInterrupt

    monkeypatch.setattr(codec, "compress_dictionary_document", interrupt)
    with store.connect() as db, pytest.raises(KeyboardInterrupt):
        initialize_database(db, store.path, create_backup=False)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 17
        assert db.execute("SELECT document FROM submissions").fetchone()[0] == raw


def test_cache_setting_reaches_store_and_zero_disables_it(tmp_path: Path) -> None:
    store = create_store(settings(tmp_path, sqlite_document_cache_mib=0))
    assert isinstance(store, Store)
    store.initialize()
    raw = published(store)
    assert read_document(store) == raw
    assert store.document_cache.retained_bytes == 0


def test_dictionary_codec_preserves_wide_ids_and_all_varint_boundaries(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db", document_cache_mib=1)
    store.initialize()
    digest = b"x" * 10
    payload = bytearray()
    for delta in (0, 127, 128, 16383, 16384, (1 << 63) - 1):
        payload.extend(digest)
        while delta >= 128:
            payload.append((delta & 127) | 128)
            delta >>= 7
        payload.append(delta)
    raw = json.dumps(
        {
            "fingerprints_encoding": "sha1-80-offset-delta-v1",
            "fingerprints": base64.b64encode(payload).decode(),
            "metadata": {"title": "Synthetic é"},
        },
        ensure_ascii=False,
    ).encode()
    with store.connect() as db:
        db.execute(
            "INSERT INTO reference_tracks(id,reference_key,metadata,created_at) "
            "VALUES(1,'ref','{}',0)"
        )
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(?,?)", ((1 << 63) - 1, digest))
        write_reference_hash_ids(db, 1, [(1 << 63) - 1])
        candidate = codec.compress_dictionary_document(db, raw, "ref")
        assert candidate is not None
        assert (
            documents.restore_document(
                "{}", candidate[0], len(raw), db=db, cache=store.document_cache
            ).encode()
            == raw
        )
        noncanonical = dict(json.loads(raw))
        noncanonical["fingerprints"] = base64.b64encode(digest + b"\x80\x00").decode()
        assert (
            codec.compress_dictionary_document(db, json.dumps(noncanonical).encode(), "ref") is None
        )


def test_cache_honors_an_old_snapshot_after_another_connection_reuses_an_id(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db", document_cache_mib=1)
    store.initialize()
    with store.connect() as db:
        db.execute("INSERT INTO landmark_hashes(id,hash) VALUES(1,?)", (b"a" * 10,))
    store.document_cache = codec.DocumentHashCache(store.path, 1)
    ids = np.array([1], dtype=np.uint64)
    with store.connect() as old:
        old.execute("BEGIN")
        assert store.document_cache.hashes(old, ids).tobytes() == b"a" * 10
        with store.connect() as new:
            new.execute("DELETE FROM landmark_hashes WHERE id=1")
            new.execute("INSERT INTO landmark_hashes(id,hash) VALUES(1,?)", (b"b" * 10,))
        with store.connect() as current:
            assert store.document_cache.hashes(current, ids).tobytes() == b"b" * 10
        assert store.document_cache.hashes(old, ids).tobytes() == b"a" * 10
