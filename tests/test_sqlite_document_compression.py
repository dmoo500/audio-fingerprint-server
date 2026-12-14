"""Verify lossless background compression of SQLite submission documents."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import zstandard
from audio_fingerprint import FORMAT_ID, SAMPLE_RATE
from audio_fingerprint.codec import encode_document
from test_metadata_gate import use_schema_fifteen_reverse_layout, use_schema_sixteen_posting_layout
from test_server import settings

from fingerprint_server.core.database.codes import SubmissionState
from fingerprint_server.core.database.sqlite import QueueFullError, Store
from fingerprint_server.core.database.sqlite import documents as document_storage
from fingerprint_server.core.database.sqlite.documents import restore_document
from fingerprint_server.core.database.sqlite.migrations import DB_SCHEMA_VERSION
from fingerprint_server.core.schemas import acoustic_reference_id, decode_submission
from fingerprint_server.core.worker import Worker

MBID = "e9c2a2a3-4f4b-4b6a-9c31-3a8b2f3c7f10"


def test_binary_compression_preserves_exact_json_and_rejects_damage() -> None:
    encoded = base64.b64encode(bytes(range(256)) * 20).decode()
    raw = (
        ' { "fingerprints_encoding" : "sha1-80-offset-delta-v1", '
        f'"fingerprints" : "{encoded}", "metadata": {{"title":"é"}} }} \n'
    )
    compressed = document_storage._compress_document(raw.encode())
    assert restore_document("{}", compressed, len(raw.encode())) == raw
    header = document_storage.ZSTD_HEADER
    magic, prefix, binary, digest = header.unpack_from(compressed)
    assert binary > 0
    bad_header = header.pack(magic, prefix + 1, binary, digest) + compressed[header.size :]
    for damaged in (bad_header, compressed[:-1], compressed + b"extra"):
        with pytest.raises(ValueError, match="invalid compressed content"):
            restore_document("{}", damaged, len(raw.encode()))
    with pytest.raises(ValueError, match="invalid compressed content"):
        restore_document("{}", compressed, len(raw.encode()) - 1)


def test_noncanonical_base64_is_preserved_without_field_conversion() -> None:
    raw = (
        '{"fingerprints_encoding":"sha1-80-offset-delta-v1",'
        '"fingerprints":"\\/\\/8=","metadata":{"title":"\\\\u00e9"}}'
    )
    compressed = document_storage._compress_document(raw.encode())
    assert document_storage.ZSTD_HEADER.unpack_from(compressed)[2] == 0
    assert restore_document("{}", compressed, len(raw.encode())) == raw


def test_stronger_compression_reduces_document_size() -> None:
    raw = json.dumps({"fingerprints": list(range(2000))}).encode()
    compressed = document_storage._compress_document(raw)
    previous_frame = zstandard.ZstdCompressor(level=3, write_checksum=True).compress(raw)
    assert len(compressed) < document_storage.ZSTD_HEADER.size + len(previous_frame)
    assert restore_document("{}", compressed, len(raw)) == raw.decode()


def test_schema_sixteen_rechecks_optimized_documents_once(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = submission()
    raw_bytes = raw.encode()
    level_three = document_storage.ZSTD_HEADER.pack(
        document_storage.ZSTD_MAGIC, 0, 0, hashlib.sha256(raw_bytes).digest()
    ) + zstandard.ZstdCompressor(level=3, write_checksum=True).compress(raw_bytes)
    store.submit("item", raw, 10)
    with store.connect() as db:
        db.execute(
            "UPDATE submissions SET document=json_remove(document,'$.fingerprints'),"
            "document_compressed=?,document_bytes=?,document_chars=?,document_optimized=1",
            (level_three, len(raw_bytes), len(raw)),
        )
        use_schema_sixteen_posting_layout(db)
        db.execute("PRAGMA user_version=16")
    store.initialize()
    with store.connect() as db:
        row = db.execute("SELECT document_optimized FROM submissions").fetchone()
        assert row[0] == 0
    assert store.compress_next_document(0) == 1
    with store.connect() as db:
        row = db.execute(
            "SELECT document,document_compressed,document_bytes,document_optimized FROM submissions"
        ).fetchone()
        assert row[3] == 1
        assert len(row[1]) <= len(level_three)
        assert restore_document(row[0], row[1], row[2]) == raw
    store.initialize()
    assert store.compress_next_document(0) is None


def test_schema_thirteen_upgrade_and_background_conversion(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = json.dumps(encode_document(json.loads(submission())), ensure_ascii=False)
    store.submit("item", raw, 10)
    with store.connect() as db:
        db.execute(
            "UPDATE submissions SET document=json_remove(document,'$.fingerprints'),"
            "document_compressed=?,document_bytes=?,document_chars=? WHERE id='item'",
            (zlib.compress(raw.encode()), len(raw.encode()), len(raw)),
        )
        db.execute("ALTER TABLE submissions DROP COLUMN document_optimized")
        use_schema_fifteen_reverse_layout(db)
        db.execute("PRAGMA user_version=13")
    store.initialize()
    backup = next(tmp_path.glob("*.pre-v13-*.bak"))
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
    assert store.compress_next_document(0) == 1
    assert store.compress_next_document(0) is None
    with store.connect() as db:
        row = db.execute(
            "SELECT document,document_compressed,document_bytes,document_optimized FROM submissions"
        ).fetchone()
        assert row["document_optimized"] == 1
        assert row["document_compressed"].startswith(document_storage.ZSTD_MAGIC)
        assert (
            restore_document(row["document"], row["document_compressed"], row["document_bytes"])
            == raw
        )
    assert store.claim()["document"] == raw


def test_concurrent_recompression_does_not_overwrite_new_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = submission()
    changed = raw.replace("Synthetic", "Changed")
    store.submit("item", raw, 10)
    with store.connect() as db:
        db.execute(
            "UPDATE submissions SET document=json_remove(document,'$.fingerprints'),"
            "document_compressed=?,document_bytes=?,document_chars=? WHERE id='item'",
            (zlib.compress(raw.encode()), len(raw.encode()), len(raw)),
        )
    original = document_storage._compress_document

    def update_during_compression(data: bytes) -> bytes:
        with store.connect() as db:
            db.execute(
                "UPDATE submissions SET document=json_remove(?,'$.fingerprints'),"
                "document_compressed=?,document_bytes=?,document_chars=? WHERE id='item'",
                (changed, zlib.compress(changed.encode()), len(changed.encode()), len(changed)),
            )
        return original(data)

    monkeypatch.setattr(document_storage, "_compress_document", update_during_compression)
    assert store.compress_next_document(0) == 1
    with store.connect() as db:
        row = db.execute(
            "SELECT document,document_compressed,document_bytes,document_optimized FROM submissions"
        ).fetchone()
        assert row["document_optimized"] == 0
        assert (
            restore_document(row["document"], row["document_compressed"], row["document_bytes"])
            == changed
        )


def submission() -> str:
    """Return a valid, compressible document with non-ASCII metadata."""
    return json.dumps(
        {
            "format_id": FORMAT_ID,
            "sample_rate": SAMPLE_RATE,
            "offset_unit": "fft_hops",
            "windows": [{"start_sample": 0, "sample_count": 12 * SAMPLE_RATE}],
            "fingerprints": [[f"{index:020x}", index % 100] for index in range(1000)],
            "metadata": {
                "title": "Synthetic é",
                "artists": ["Artist"],
                "album": "Album",
                "duration": 12.0,
                "recording_mbid": MBID,
            },
        },
        ensure_ascii=False,
    )


def test_compression_preserves_recognition_coverage_and_queue(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db", True)
    store.initialize()
    raw = submission()
    parsed = decode_submission(raw)
    key = acoustic_reference_id(parsed)
    metadata = parsed.metadata.model_dump(exclude_none=True)
    store.submit("processed", raw, 10)
    store.finish("processed", key, metadata, parsed.fingerprints, verified=True)
    store.submit("queued", raw, 10)
    query = parsed.fingerprints[:20]
    item = {"format_id": FORMAT_ID, "recording_mbid": MBID}
    before_match = store.match(query)
    before_stats = store.statistics()
    before_availability = store.availability([item])
    assert store.compress_next_document(0) == 1
    assert store.compress_next_document(1) == 2
    assert store.compress_next_document(2) is None
    assert store.match(query) == before_match
    assert store.statistics() == before_stats
    assert store.availability([item]) == before_availability
    with store.connect() as db:
        row = db.execute(
            "SELECT document,document_compressed,document_bytes,document_chars "
            "FROM submissions WHERE id='queued'"
        ).fetchone()
        assert row["document_compressed"] is not None
        assert (
            restore_document(row["document"], row["document_compressed"], row["document_bytes"])
            == raw
        )
        assert row["document_chars"] == len(raw)
        assert row["document_bytes"] == len(raw.encode())
        assert json.loads(row["document"])["metadata"] == json.loads(raw)["metadata"]
    with pytest.raises(QueueFullError):
        store.submit("extra", "{}", 10, byte_limit=len(raw) + 1)
    claimed = store.claim()
    assert claimed is not None and claimed["document"] == raw
    assert store.submit("processed", raw, 10)["document"] == raw


def test_damaged_compressed_document_does_not_claim_job(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    store.submit("item", submission(), 10)
    assert store.compress_next_document(0) == 1
    with store.connect() as db:
        db.execute("UPDATE submissions SET document_compressed=? WHERE id='item'", (b"bad",))
    with pytest.raises(ValueError, match="invalid compressed content"):
        store.claim()
    assert store.get_submission("item")["state"] == "queued"


def test_concurrent_document_update_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = submission()
    changed = raw.replace("Synthetic", "Changed")
    store.submit("item", raw, 10)
    original = document_storage._compress_document

    def update_during_compression(data: bytes) -> bytes:
        with store.connect() as db:
            db.execute("UPDATE submissions SET document=? WHERE id='item'", (changed,))
        return original(data)

    monkeypatch.setattr(document_storage, "_compress_document", update_during_compression)
    assert store.compress_next_document(0) == 1
    with store.connect() as db:
        row = db.execute(
            "SELECT document,document_compressed FROM submissions WHERE id='item'"
        ).fetchone()
        assert row["document"] == changed and row["document_compressed"] is None


def test_invalid_document_is_retained_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    store.submit("item", "not-json", 10)
    assert store.compress_next_document(0) == 1
    with store.connect() as db:
        row = db.execute("SELECT document,document_compressed FROM submissions").fetchone()
        assert row["document"] == "not-json" and row["document_compressed"] is None
    assert "Cannot compress invalid JSON submission" in caplog.text


def test_changed_projection_is_retained_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = submission()
    store.submit("item", raw, 10)
    original_connect = store.connect

    @contextmanager
    def changed_projection():
        with original_connect() as db:
            db.create_function("json_remove", 2, lambda _document, _path: "{}")
            yield db

    monkeypatch.setattr(store, "connect", changed_projection)
    assert store.compress_next_document(0) == 1
    with original_connect() as db:
        row = db.execute("SELECT document,document_compressed FROM submissions").fetchone()
        assert row["document"] == raw and row["document_compressed"] is None
    assert "projection differs" in caplog.text


def test_schema_eleven_upgrade_keeps_documents_and_creates_backup(tmp_path: Path) -> None:
    from test_metadata_gate import use_schema_twelve_landmark_layout

    store = Store(tmp_path / "store.db")
    store.initialize()
    raw = submission()
    store.submit("item", raw, 10)
    with store.connect() as db:
        use_schema_twelve_landmark_layout(db)
        db.execute("DROP TRIGGER submission_document_insert_guard")
        db.execute("DROP TRIGGER submission_document_update_guard")
        for column in ("document_compressed", "document_bytes", "document_chars"):
            db.execute(f"ALTER TABLE submissions DROP COLUMN {column}")
        db.execute("PRAGMA user_version=11")
    store.initialize()
    backup = next(tmp_path.glob("*.pre-v11-*.bak"))
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 11
        assert db.execute("SELECT document FROM submissions").fetchone()[0] == raw
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == DB_SCHEMA_VERSION
        row = db.execute("SELECT document,document_compressed FROM submissions").fetchone()
        assert row["document"] == raw and row["document_compressed"] is None
    assert store.compress_next_document(0) == 1
    assert store.claim()["document"] == raw


@pytest.mark.parametrize(
    "update",
    [
        "document='{}'",
        "document_bytes=document_bytes+1",
        "document_chars=document_chars+1",
        "document_compressed=NULL,document_bytes=NULL,document_chars=NULL",
    ],
)
def test_compressed_projection_cannot_be_changed_alone(tmp_path: Path, update: str) -> None:
    store = Store(tmp_path / "store.db")
    store.initialize()
    store.submit("item", submission(), 10)
    store.compress_next_document(0)
    with pytest.raises(sqlite3.IntegrityError, match="inconsistent compressed submission"):
        with store.connect() as db:
            db.execute(f"UPDATE submissions SET {update} WHERE id='item'")
    assert store.get_submission("item")["state"] == "queued"


def test_compressed_unlinked_document_retains_its_reference(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.db", True)
    store.initialize()
    raw = submission()
    parsed = decode_submission(raw)
    key = acoustic_reference_id(parsed)
    store.submit("legacy", raw, 10)
    store.finish(
        "legacy", key, parsed.metadata.model_dump(exclude_none=True), parsed.fingerprints, True
    )
    incomplete = json.loads(raw)
    incomplete["metadata"] = {"duration": 12.0}
    with store.connect() as db:
        db.execute(
            "UPDATE submissions SET document=?,state=? WHERE id='legacy'",
            (json.dumps(incomplete), SubmissionState.PENDING_METADATA),
        )
        db.execute(
            "UPDATE reference_tracks SET metadata=?,publication_ready=0 WHERE reference_key=?",
            (json.dumps(incomplete["metadata"]), key),
        )
    store.submit("unlinked", raw, 10)
    assert store.compress_next_document(1) == 2
    assert store.delete_missing_identifier_submission("legacy") == (True, False, 0)
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 1


async def test_worker_compresses_in_idle_without_musicbrainz(tmp_path: Path) -> None:
    config = settings(tmp_path)
    store = Store(config.database)
    store.initialize()
    parsed = decode_submission(submission())
    store.submit("processed", submission(), 10)
    store.finish(
        "processed",
        acoustic_reference_id(parsed),
        parsed.metadata.model_dump(exclude_none=True),
        parsed.fingerprints,
    )
    done = threading.Event()
    original = store.compress_next_document

    def checked(cursor: int) -> int | None:
        result = original(cursor)
        done.set()
        return result

    store.compress_next_document = checked
    async with httpx.AsyncClient() as client:
        worker = Worker(store, config, client)
        worker._document_check_due = 0
        task = asyncio.create_task(worker.run())
        try:
            assert await asyncio.to_thread(done.wait, 5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    with store.connect() as db:
        assert db.execute("SELECT document_compressed IS NOT NULL FROM submissions").fetchone()[0]


async def test_worker_compresses_during_musicbrainz_cooldown_without_claiming(
    tmp_path: Path,
) -> None:
    config = settings(
        tmp_path, musicbrainz_enabled=True, musicbrainz_contact="test@example.invalid"
    )
    store = Store(config.database)
    store.initialize()
    parsed = decode_submission(submission())
    store.submit("processed", submission(), 10)
    store.finish(
        "processed",
        acoustic_reference_id(parsed),
        parsed.metadata.model_dump(exclude_none=True),
        parsed.fingerprints,
    )
    store.submit("queued", submission(), 10)
    done = threading.Event()
    original = store.compress_next_document

    def checked(cursor: int) -> int | None:
        result = original(cursor)
        done.set()
        return result

    def unexpected_request(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("MusicBrainz request during cooldown")

    store.compress_next_document = checked
    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
        worker = Worker(store, config, client)
        worker.musicbrainz.cooldown_until = time.monotonic() + 10
        worker._document_check_due = 0
        task = asyncio.create_task(worker.run())
        try:
            assert await asyncio.to_thread(done.wait, 3)
            assert not task.done()
            assert store.get_submission("queued")["state"] == "queued"
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    with store.connect() as db:
        assert (
            db.execute(
                "SELECT document_optimized FROM submissions WHERE id='processed'"
            ).fetchone()[0]
            == 1
        )
