"""Exercise SQLite administration against a real shared database."""

import json
import sqlite3
import threading
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from aiohttp_client import TestClient
from test_admin import ORIGIN, configuration, create_admin, login
from test_artwork_images import IMAGE

from fingerprint_server.admin.app import AdminSettings
from fingerprint_server.admin.errors import ActionFailed
from fingerprint_server.admin.sqlite_data import SQLiteAdminData
from fingerprint_server.core.artwork import ArtworkStore
from fingerprint_server.core.artwork.images import IMAGE_CACHE, ImageCache
from fingerprint_server.core.database.application_keys import ApplicationKeys, initialize
from fingerprint_server.core.database.codes import (
    SUBMISSION_ERRORS,
    SubmissionState,
    encode_submission_state,
)
from fingerprint_server.core.database.metrics import capture_hour
from fingerprint_server.core.database.sqlite import Store


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = AdminSettings.model_validate(
        configuration().model_dump()
        | {"database_backend": "sqlite", "database": tmp_path / "fingerprints.db"}
    )
    store = Store(settings.database)
    store.initialize()
    keys = ApplicationKeys(store)
    with keys.connection(write=True) as db:
        initialize(db)
    monkeypatch.setattr(
        httpx, "get", lambda *args, **kwargs: httpx.Response(200, json={"status": "ok"})
    )
    admin = SQLiteAdminData(settings, "http://fingerprints:8097/health")
    yield admin
    admin.close()


def insert_examples(data: SQLiteAdminData) -> None:
    with data.store.connect() as db:
        for index, state in enumerate(
            ("pending_metadata", "failed", "processed", "processing", "queued", "pending_metadata")
        ):
            metadata = {"title": f"Title {index}", "artists": ["Artist"], "album": "Album"}
            if index != 5:
                metadata["isrc"] = "USABC1234567"
            db.execute(
                "INSERT INTO submissions(id,state,document,created_at) VALUES(?,?,?,?)",
                (
                    str(index),
                    encode_submission_state(state),
                    json.dumps({"metadata": metadata, "fingerprints": ["secret"]}),
                    index + 1,
                ),
            )
        db.execute(
            "INSERT INTO reference_tracks(reference_key,metadata,created_at) VALUES('ref',?,1)",
            (json.dumps({"title": "Reference", "isrc": "USABC1234567"}),),
        )


def test_queries_actions_and_revisions(data: SQLiteAdminData) -> None:
    insert_examples(data)
    assert {row["id"] for row in data.read("unresolved")} == {"0", "1", "3", "4"}
    assert data.read("submissions", "Title", count=True) == 6
    assert data.read("submissions", "title-0", count=True) == 1
    assert data.read("submissions", {"artists": {"eq": "Artist"}}, count=True) == 6
    assert data.read("submissions", {"title": {"endswith": "0"}}, count=True) == 1
    with data.store.connect() as db:
        db.execute(
            "UPDATE submissions SET document=? WHERE id='5'",
            (json.dumps({"metadata": {"title": "Beyoncé", "artists": ["Artist"]}}),),
        )
    assert data.read("submissions", "BEYONCÉ", count=True) == 1
    assert data.read("submissions", pks=[], count=True) == 0
    assert data.read("submissions", pks=["0"])[0]["metadata"]["title"] == "Title 0"
    assert all("document" not in row for row in data.read("submissions"))
    assert len(data.read("submissions", skip=1, limit=2)) == 2
    assert data.read("references", count=True) == 1
    assert data.overview()["worker_available"]
    before = data.revisions()
    with data.store.connect() as db:
        db.execute(
            "UPDATE reference_tracks SET metadata=? WHERE reference_key='ref'",
            (json.dumps({"title": "Changed"}),),
        )
    assert data.revisions()["references"] != before["references"]
    for ids, action in ((["0", "3"], "delete"), (["2"], "retry"), (["4"], "delete")):
        with pytest.raises(ActionFailed):
            data.mutate(ids, action)
    data.mutate(["0", "1"], "retry")
    assert data.store.get_submission("0")["state"] == "queued"
    data.mutate(["2"], "delete")
    assert data.read("references", count=True) == 1
    with data.store.connect() as db:
        db.execute("UPDATE submissions SET state=? WHERE id='5'", (SubmissionState.FAILED,))
    data.settings = data.settings.model_copy(update={"queue_limit": 1})
    with pytest.raises(ActionFailed, match="Queue capacity"):
        data.mutate(["5"], "retry")
    assert data.store.get_submission("5")["state"] == "failed"
    for where in ({"evil": {"eq": "x"}}, {"id": {"unsupported": "x"}}, "x" * 201):
        with pytest.raises(ActionFailed):
            data.read("submissions", where)
    with pytest.raises(ActionFailed):
        data.read("submissions", order_by=["id;drop table submissions desc"])


def test_unfiltered_count_does_not_read_submission_documents(
    data: SQLiteAdminData, monkeypatch: pytest.MonkeyPatch
) -> None:
    insert_examples(data)
    monkeypatch.setattr(
        data,
        "source",
        Mock(side_effect=AssertionError("Unfiltered count must not load documents")),
    )
    assert data.read("submissions", count=True) == 6
    assert data.read("submissions", "", count=True) == 6
    with pytest.raises(ActionFailed):
        data.read("submissions", count=True, order_by=["not_a_field asc"])


@pytest.mark.parametrize(
    "order",
    [None, ["state asc"], ["state desc", "created_at asc"], ["id desc"]],
)
def test_unfiltered_page_matches_filtered_query(
    data: SQLiteAdminData, order: list[str] | None
) -> None:
    insert_examples(data)
    for offset in (0, 2, 5):
        page = data.read("submissions", skip=offset, limit=2, order_by=order)
        filtered = data.read(
            "submissions",
            {"id": {"not_contains": "not-present"}},
            skip=offset,
            limit=2,
            order_by=order,
        )
        assert page == filtered


def test_review_selection_is_atomic_and_state_guarded(data: SQLiteAdminData) -> None:
    insert_examples(data)
    with data.store.connect() as db:
        db.execute(
            "UPDATE submissions SET document=json_set(document,"
            "'$.metadata.disc_number',1,'$.metadata.track_number',19) WHERE id='0'"
        )
        db.execute(
            "INSERT INTO musicbrainz_reviews(submission_id,candidates) VALUES(?,?)",
            ("0", json.dumps([{"id": "candidate-a"}, {"id": "candidate-b"}])),
        )
    assert data.musicbrainz_reviews()[0]["title"] == "Title 0"
    assert data.musicbrainz_reviews()[0]["metadata"]["artists"] == ["Artist"]
    assert data.musicbrainz_reviews()[0]["metadata"]["disc_number"] == 1
    assert data.musicbrainz_reviews()[0]["metadata"]["track_number"] == 19
    with pytest.raises(ActionFailed):
        data.select_musicbrainz_candidate("0", "other")
    data.select_musicbrainz_candidate("0", "candidate-b")
    assert data.store.get_submission("0")["state"] == "queued"
    assert not data.musicbrainz_reviews()
    with pytest.raises(ActionFailed):
        data.select_musicbrainz_candidate("0", "candidate-a")


def test_review_deletion_requires_open_pending_review_and_preserves_reference(
    data: SQLiteAdminData,
) -> None:
    insert_examples(data)
    with data.store.connect() as db:
        db.execute("UPDATE submissions SET reference_id='ref' WHERE id='0'")
        db.execute(
            "INSERT INTO submissions(id,state,document,created_at) VALUES('6',?,'{}',1)",
            (SubmissionState.PENDING_METADATA,),
        )
        db.execute(
            "INSERT INTO landmark_hashes(hash) VALUES(?)",
            (bytes(10),),
        )
        db.execute(
            "INSERT INTO landmark_postings(hash_id,reference_id,offset) "
            "SELECT h.id,r.id,0 FROM landmark_hashes h,reference_tracks r "
            "WHERE r.reference_key='ref'"
        )
        for submission_id, selected in (("0", None), ("2", None), ("3", None), ("5", "mbid")):
            db.execute(
                "INSERT INTO musicbrainz_reviews VALUES(?, '[]', ?)",
                (submission_id, selected),
            )
    for submission_id in ("missing", "1", "2", "3", "5", "6"):
        with pytest.raises(ActionFailed, match="no longer pending"):
            data.delete_musicbrainz_review(submission_id)
    data.delete_musicbrainz_review("0")
    with data.store.connect() as db:
        assert db.execute("SELECT id FROM submissions WHERE id='0'").fetchone() is None
        assert (
            db.execute(
                "SELECT submission_id FROM musicbrainz_reviews WHERE submission_id='0'"
            ).fetchone()
            is None
        )
        assert db.execute("SELECT count(*) FROM reference_tracks").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM landmarks").fetchone()[0] == 1
    with pytest.raises(ActionFailed, match="no longer pending"):
        data.delete_musicbrainz_review("0")


def test_unknown_state_search_sort_and_retry(data: SQLiteAdminData) -> None:
    insert_examples(data)
    with data.store.connect() as db:
        db.execute(
            "UPDATE submissions SET state=?,state_raw=?,error=? WHERE id='1'",
            (SubmissionState.UNKNOWN, "0", SUBMISSION_ERRORS.encode("TheAudioDB HTTP 503")),
        )
        db.execute(
            "UPDATE submissions SET state=?,state_raw=?,error=? WHERE id='5'",
            (SubmissionState.UNKNOWN, "~future", SUBMISSION_ERRORS.encode("~dynamic detail")),
        )
    assert data.read("submissions", {"state": {"eq": "0"}}, count=True) == 1
    assert data.read("submissions", {"state": {"eq": "~future"}}, count=True) == 1
    assert data.read("submissions", {"error": {"contains": "audiodb http"}}, count=True) == 1
    assert data.read("submissions", {"error": {"eq": "~dynamic detail"}}, count=True) == 1
    rows = data.read("submissions", order_by=["state asc"])
    assert [row["state"] for row in rows] == sorted((row["state"] for row in rows), key=str.lower)
    data.settings = data.settings.model_copy(update={"queue_limit": 3})
    with pytest.raises(ActionFailed, match="Queue capacity"):
        data.mutate(["1", "5"], "retry")
    data.settings = data.settings.model_copy(update={"queue_limit": 100})
    data.mutate(["1", "5"], "retry")
    with data.store.connect() as db:
        rows = db.execute(
            "SELECT state,state_raw,error FROM submissions WHERE id IN ('1','5') ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        (SubmissionState.QUEUED, None, None),
        (SubmissionState.QUEUED, None, None),
    ]


@pytest.mark.parametrize("state", [SubmissionState.UNKNOWN, 999])
def test_invalid_state_does_not_decode_as_a_valid_status(data: SQLiteAdminData, state: int) -> None:
    insert_examples(data)
    with data.store.connect() as db:
        db.execute("UPDATE submissions SET state=?,state_raw=NULL WHERE id='1'", (state,))
    with pytest.raises(ValueError):
        data.store.get_submission("1")
    with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
        data.read("submissions", {"state": {"eq": "queued"}})


def test_mutation_serializes_against_worker(data: SQLiteAdminData) -> None:
    insert_examples(data)
    acquired = threading.Event()
    release = threading.Event()

    def worker() -> None:
        with data.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE submissions SET state=? WHERE id='1'", (SubmissionState.PROCESSING,))
            acquired.set()
            assert release.wait(5)

    thread = threading.Thread(target=worker)
    thread.start()
    assert acquired.wait(5)
    timer = threading.Timer(0.1, release.set)
    timer.start()
    try:
        with pytest.raises(ActionFailed, match="Active or queued"):
            data.mutate(["1"], "delete")
    finally:
        release.set()
        thread.join(timeout=5)
        timer.join()
    assert data.store.get_submission("1")["state"] == "processing"


def test_worker_health_and_missing_database(data: SQLiteAdminData, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(httpx, "get", Mock(side_effect=httpx.ConnectError("unavailable")))
    assert data.overview()["worker_available"] is False
    missing = SQLiteAdminData(
        data.settings.model_copy(update={"database": tmp_path / "missing.db"}),
        "http://fingerprints:8097/health",
    )
    with pytest.raises(sqlite3.OperationalError):
        missing.overview()
    assert not (tmp_path / "missing.db").exists()


def test_hourly_history(data: SQLiteAdminData) -> None:
    insert_examples(data)
    capture_hour(data.store, 1000)
    history = data.hourly_history(1000)
    assert len(history) == 1
    assert history[0]["queued"] == 1
    assert history[0]["processing"] == 1
    assert history[0]["pending_metadata"] == 2
    assert data.hourly_history(1720) == []


def test_recognition_statistics_requires_session(data: SQLiteAdminData) -> None:
    with data.store.connect() as db:
        db.execute("INSERT INTO recognition_metrics VALUES (1000,2,1,1,0,0)")
    with TestClient(create_admin(data.settings)) as client:
        assert client.get("/admin/api/recognition-statistics?period=all").status_code == 401
        assert login(client).status_code == 200
        result = client.get("/admin/api/recognition-statistics?period=all")
        assert result.status_code == 200
        assert result.json()["buckets"][0]["attempts"] == 2
        week = client.get("/admin/api/recognition-statistics?period=week")
        assert week.status_code == 200
        assert week.json()["end_minute"] - week.json()["start_minute"] == 7 * 24 * 60
        assert week.json()["bucket_minutes"] == 24 * 60
        identities = client.get(
            "/admin/api/recognition-statistics?period=week&include_identities=true"
        )
        assert identities.status_code == 200
        assert identities.json()["identities_available"] is True
        assert identities.json()["identities"] == []
        assert (
            client.get("/admin/api/recognition-statistics?include_identities=invalid").status_code
            == 400
        )
        assert client.get("/admin/api/recognition-statistics?period=invalid").status_code == 400


def test_full_admin_starts_with_sqlite(data: SQLiteAdminData) -> None:
    with data.store.connect() as db:
        db.execute(
            "INSERT INTO reference_tracks(reference_key,metadata,created_at,"
            "publication_ready,recording_key) VALUES "
            "('a','{}',0,1,'same'),('b','{}',0,1,'same'),"
            "('c','{}',0,1,NULL),('d','{}',0,1,''),('hidden','{}',0,0,'other')"
        )
    with TestClient(create_admin(data.settings)) as client:
        assert login(client).status_code == 200
        response = client.get("/admin/api/overview")
        assert response.status_code == 200
        overview = response.json()["overview"]
        assert overview["database_bytes"] > 0
        assert overview["references"] == {"published": 4, "stored": 5}
        assert overview["searchable_recordings"] == 3
        assert client.get("/admin/api/applications").status_code == 200
        response = client.post(
            "/admin/api/applications",
            headers=ORIGIN,
            json={"operation": "issue", "name": "sqlite-test"},
        )
        assert response.status_code == 200
        assert response.json()["new_key"].startswith("fpapp_")


def test_admin_artwork_requires_session_and_publication(
    data: SQLiteAdminData, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reference = "b" * 64
    image = "https://archive.org/download/example/cover-500.jpg"
    queue = ArtworkStore(data.store)
    queue.initialize()
    with data.store.connect() as db:
        db.execute(
            "INSERT INTO reference_tracks(reference_key,metadata,created_at,publication_ready) "
            "VALUES(?,?,0,1)",
            (
                reference,
                '{"recording_mbid":"4dc16a49-7330-4164-854b-b6a6d3a89a87","album":"Album"}',
            ),
        )
    monkeypatch.setenv("FP_ARTWORK_IMAGE_CACHE", str(tmp_path / "images.sqlite"))

    async def download(self: ImageCache, url: str) -> tuple[str, bytes]:
        assert url == image
        return "image/jpeg", IMAGE

    monkeypatch.setattr(ImageCache, "_download", download)
    app = create_admin(data.settings)
    with TestClient(app) as client:
        assert IMAGE_CACHE in app
        path = f"/admin/api/references/{reference}/artwork"
        image_path = path + "?image=1"
        assert client.get(path).status_code == 401
        assert client.get(image_path).status_code == 401
        assert queue.next() is None
        assert login(client).status_code == 200
        assert client.get(path).json() == {"status": "pending", "url": None}
        queue.finish(reference, image)
        assert client.get(path).json() == {"status": "ready", "url": image, "image": image_path}
        assert client.get(image_path).content == IMAGE
        queue.finish(reference, "https://other.example/cover")
        assert client.get(path).status_code == 502
        queue.finish(reference, image)
        with data.store.connect() as db:
            db.execute("UPDATE reference_tracks SET publication_ready=0")
        assert client.get(path).json() == {"status": "missing", "url": None}
        assert client.get(image_path).status_code == 404


def test_submission_list_sorts_text_and_only_reads_cached_artwork(data: SQLiteAdminData) -> None:
    queue = ArtworkStore(data.store)
    queue.initialize()
    image = "https://archive.org/download/example/cover-500.jpg"
    with data.store.connect() as db:
        for index, title in enumerate(("Zulu", "alpha", None, "")):
            reference = str(index) * 64
            metadata = {
                "title": title,
                "album": "Album",
                "recording_mbid": "4dc16a49-7330-4164-854b-b6a6d3a89a87",
            }
            db.execute(
                "INSERT INTO reference_tracks(reference_key,metadata,created_at,publication_ready) "
                "VALUES(?,?,0,?)",
                (reference, json.dumps(metadata), int(index != 2)),
            )
            db.execute(
                "INSERT INTO submissions(id,state,document,created_at,reference_id) "
                "VALUES(?,?,?,0,?)",
                (
                    str(index),
                    SubmissionState.PROCESSED,
                    json.dumps({"metadata": metadata}),
                    reference,
                ),
            )
    for index in (0, 1, 2):
        reference = str(index) * 64
        if index != 2:
            assert queue.request(reference)["status"] == "pending"
        else:
            with data.store.connect() as db:
                db.execute(
                    "INSERT INTO artwork_requests(reference_key,state,url,due_at,expires_at) "
                    "VALUES(?,'pending',NULL,0,0)",
                    (reference,),
                )
        queue.finish(reference, image if index != 0 else "https://not-archive.example/cover")

    with TestClient(create_admin(data.settings)) as client:
        assert login(client).status_code == 200
        path = "/admin/api/tables/submissions"
        for direction, ids in (("asc", ["1", "0", "2", "3"]), ("desc", ["0", "1", "2", "3"])):
            response = client.get(f"{path}?order_by=title:{direction}")
            assert response.status_code == 200
            result = response.json()
            assert [row["id"] for row in result["items"]] == ids
            assert {row["id"]: row["artwork_url"] for row in result["items"]} == {
                "0": None,
                "1": image,
                "2": None,
                "3": None,
            }
            assert "artwork_url" not in result["sortable"]
        assert client.get(f"{path}?order_by=artwork_url:asc").status_code == 422
        references = client.get("/admin/api/tables/references?order_by=title:asc").json()
        assert [row["id"] for row in references["items"]] == [
            str(index) * 64 for index in (1, 0, 2, 3)
        ]
        assert [row["artwork_url"] for row in references["items"]] == [image, None, None, None]
        assert "artwork_url" not in references["sortable"]
        assert client.get(f"{path}/1").json()["artwork_url"] == image
        assert client.get(f"{path}/2").json()["artwork_url"] is None
    with data.store.connect() as db:
        assert db.execute("SELECT count(*) FROM artwork_requests").fetchone()[0] == 3
