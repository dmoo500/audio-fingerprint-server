"""Batch insertion and safe removal of SQLite landmark postings."""

import itertools
import logging
import sqlite3
from collections.abc import Iterable

from fingerprint_server.core.database.sqlite.dictionary_documents import (
    materialize_reference_documents,
)
from fingerprint_server.core.database.sqlite.posting_blocks import (
    LANDMARKS_VIEW,
    POSTING_BLOCKS_TABLE,
    POSTING_BUFFER_TABLE,
    PostingBlockError,
    iter_postings,
    read_blocks,
    write_blocks,
)
from fingerprint_server.core.database.sqlite.reverse_index import (
    REFERENCE_BLOCKS_TABLE,
    ReverseIndexError,
    add_reference_hash_ids,
    build_reference_blocks,
    iter_reference_pairs,
    read_reference_hash_ids,
    rebuild_reference_blocks,
)

# A shared hash dictionary avoids repeating the ten-byte hash in every posting.
LANDMARK_SCHEMA = f"""
CREATE TABLE landmark_hashes (
    id INTEGER PRIMARY KEY, posting_parts INTEGER NOT NULL DEFAULT 0 CHECK(posting_parts>=0),
    hash BLOB NOT NULL UNIQUE CHECK(typeof(hash)='blob' AND length(hash)=10)
);
{POSTING_BUFFER_TABLE};
{POSTING_BLOCKS_TABLE};
{REFERENCE_BLOCKS_TABLE};
{LANDMARKS_VIEW};
"""

LOGGER = logging.getLogger(__name__)


def validate_landmark_dictionary(
    db: sqlite3.Connection, *, reverse_layout: str, posting_blocks: bool = False
) -> None:
    """
    Reject an incomplete or unrecognized dictionary layout.

    :param db: Connection to a schema 11 or newer database.
    :param reverse_layout: ``"index"`` (11-12), ``"rows"`` (13-15) or ``"blocks"`` (16+).
    """
    if reverse_layout not in ("index", "rows", "blocks"):
        raise ValueError("Unknown reverse landmark layout")
    expected_columns = {
        "landmark_hashes": {"id": "INTEGER", "hash": "BLOB"},
        "landmark_postings": {
            "hash_id": "INTEGER",
            "reference_id": "INTEGER",
            "offset": "INTEGER",
        },
    }
    if posting_blocks:
        expected_columns["landmark_hashes"]["posting_parts"] = "INTEGER"
        expected_columns["landmark_posting_blocks"] = {
            "hash_id": "INTEGER",
            "part": "INTEGER",
            "parts": "INTEGER",
            "posting_count": "INTEGER",
            "payload": "BLOB",
        }
    if reverse_layout == "rows":
        expected_columns["landmark_reference_hashes"] = {
            "reference_id": "INTEGER",
            "hash_id": "INTEGER",
        }
    if reverse_layout == "blocks":
        expected_columns["landmark_reference_blocks"] = {
            "reference_id": "INTEGER",
            "part": "INTEGER",
            "parts": "INTEGER",
            "hash_count": "INTEGER",
            "payload": "BLOB",
        }
    columns = {}
    for table, expected in expected_columns.items():
        rows = db.execute(f"PRAGMA table_info({table})").fetchall()
        columns[table] = {row[1]: row for row in rows}
        if {row[1]: row[2].upper() for row in rows} != expected:
            raise RuntimeError(f"Unrecognized fingerprint database columns in {table}")
    if columns["landmark_hashes"]["id"][5] != 1 or [
        columns["landmark_postings"][name][5] for name in ("hash_id", "reference_id", "offset")
    ] != [1, 2, 3]:
        raise RuntimeError("Unrecognized fingerprint landmark primary keys")
    unique_hash = any(
        index[2]
        and not index[4]
        and [
            row[0]
            for row in db.execute(
                "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index[1],)
            )
        ]
        == ["hash"]
        for index in db.execute("PRAGMA index_list(landmark_hashes)")
    )
    reference_index = reverse_layout != "index" or any(
        not index[4]
        and [
            row[0]
            for row in db.execute(
                "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index[1],)
            )
        ][:1]
        == ["reference_id"]
        for index in db.execute("PRAGMA index_list(landmark_postings)")
    )
    foreign_keys = {
        (row[2], row[3], row[4]) for row in db.execute("PRAGMA foreign_key_list(landmark_postings)")
    }
    if reverse_layout == "rows" and (
        [columns["landmark_reference_hashes"][name][5] for name in ("reference_id", "hash_id")]
        != [1, 2]
        or {
            (row[2], row[3], row[4])
            for row in db.execute("PRAGMA foreign_key_list(landmark_reference_hashes)")
        }
        != {
            ("landmark_hashes", "hash_id", "id"),
            ("reference_tracks", "reference_id", "id"),
        }
    ):
        raise RuntimeError("Incomplete fingerprint landmark indexes or foreign keys")
    if reverse_layout == "blocks":
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='landmark_reference_blocks'"
        ).fetchone()[0]
        if " ".join(sql.split()) != " ".join(REFERENCE_BLOCKS_TABLE.split()):
            raise RuntimeError("Unrecognized fingerprint reverse index blocks; refusing to migrate")
    if posting_blocks:
        sql = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='landmark_posting_blocks'"
        ).fetchone()[0]
        if " ".join(sql.split()) != " ".join(POSTING_BLOCKS_TABLE.split()):
            raise RuntimeError("Unrecognized fingerprint posting blocks; refusing to migrate")
    if (
        not unique_hash
        or not reference_index
        or foreign_keys
        != {
            ("landmark_hashes", "hash_id", "id"),
            ("reference_tracks", "reference_id", "id"),
        }
    ):
        raise RuntimeError("Incomplete fingerprint landmark indexes or foreign keys")
    view = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='landmarks'"
    ).fetchone()
    if view is None or {row[1] for row in db.execute("PRAGMA table_info(landmarks)")} != {
        "hash",
        "reference_id",
        "offset",
    }:
        raise RuntimeError("Unrecognized fingerprint landmark view; refusing to migrate")


def migrate_binary_landmarks(db: sqlite3.Connection) -> None:
    """Convert legacy textual landmark hashes in the caller's transaction."""
    if (
        db.execute(
            "SELECT 1 FROM landmarks WHERE typeof(hash)!='text' OR length(hash)!=20 "
            "OR hash GLOB '*[^0-9a-f]*' LIMIT 1"
        ).fetchone()
        is not None
    ):
        raise RuntimeError("Invalid stored landmark hash; refusing to upgrade")
    db.execute(
        "CREATE TABLE reference_tracks_new ("
        "id INTEGER PRIMARY KEY, reference_key TEXT NOT NULL UNIQUE, metadata TEXT NOT NULL, "
        "created_at REAL NOT NULL, publication_ready INTEGER NOT NULL DEFAULT 0)"
    )
    db.execute(
        "INSERT INTO reference_tracks_new(reference_key,metadata,created_at,publication_ready) "
        "SELECT id,metadata,created_at,publication_ready FROM reference_tracks ORDER BY id"
    )
    db.execute(
        "CREATE TABLE landmarks_new ("
        "hash BLOB NOT NULL CHECK(typeof(hash)='blob' AND length(hash)=10), "
        "reference_id INTEGER NOT NULL REFERENCES reference_tracks_new(id), "
        "offset INTEGER NOT NULL, PRIMARY KEY(hash,reference_id,offset)) WITHOUT ROWID"
    )
    db.create_function("fingerprint_hash_bytes", 1, _hash_bytes, deterministic=True)
    try:
        db.execute(
            "INSERT INTO landmarks_new(hash,reference_id,offset) "
            "SELECT fingerprint_hash_bytes(l.hash),t.id,l.offset FROM landmarks l "
            "JOIN reference_tracks_new t ON t.reference_key=l.reference_id"
        )
    finally:
        db.create_function("fingerprint_hash_bytes", 1, None)
    if (
        db.execute("SELECT count(*) FROM landmarks").fetchone()[0]
        != db.execute("SELECT count(*) FROM landmarks_new").fetchone()[0]
    ):
        raise RuntimeError("Landmark migration would lose rows; refusing to upgrade")
    db.execute("DROP TABLE landmarks")
    db.execute("DROP TABLE reference_tracks")
    db.execute("ALTER TABLE reference_tracks_new RENAME TO reference_tracks")
    db.execute("ALTER TABLE landmarks_new RENAME TO landmarks")
    db.execute("CREATE INDEX references_ready ON reference_tracks(publication_ready,id)")


def _hash_bytes(digest: str) -> bytes:
    if not isinstance(digest, str) or len(digest) != 20:
        raise ValueError("Invalid stored landmark hash")
    result = bytes.fromhex(digest)
    if len(result) != 10:
        raise ValueError("Invalid stored landmark hash")
    return result


def migrate_landmark_dictionary(db: sqlite3.Connection) -> None:
    """Convert all existing landmarks in the caller's transaction."""
    LOGGER.info("Building the SQLite landmark hash dictionary")
    db.execute(
        "CREATE TABLE landmark_hashes (id INTEGER PRIMARY KEY,"
        "hash BLOB NOT NULL UNIQUE CHECK(typeof(hash)='blob' AND length(hash)=10))"
    )
    db.execute(
        "INSERT INTO landmark_hashes(hash) SELECT DISTINCT hash FROM landmarks ORDER BY hash"
    )
    db.execute(
        "CREATE TABLE landmark_postings ("
        "hash_id INTEGER NOT NULL REFERENCES landmark_hashes(id),"
        "reference_id INTEGER NOT NULL REFERENCES reference_tracks(id),"
        "offset INTEGER NOT NULL,PRIMARY KEY(hash_id,reference_id,offset)) WITHOUT ROWID"
    )
    LOGGER.info("Converting SQLite landmark postings")
    db.execute(
        "INSERT INTO landmark_postings "
        "SELECT dense_rank() OVER (ORDER BY hash),reference_id,offset FROM landmarks"
    )
    if (
        db.execute("SELECT count(*) FROM landmarks").fetchone()[0]
        != db.execute("SELECT count(*) FROM landmark_postings").fetchone()[0]
    ):
        raise RuntimeError("Landmark migration would lose rows; refusing to upgrade")
    LOGGER.info("Building the SQLite landmark reference index")
    db.execute("CREATE INDEX landmark_postings_reference ON landmark_postings(reference_id)")
    db.execute("DROP TABLE landmarks")
    db.execute(
        "CREATE VIEW landmarks AS SELECT h.hash,p.reference_id,p.offset "
        "FROM landmark_hashes h CROSS JOIN landmark_postings p ON p.hash_id=h.id"
    )


def migrate_reference_hashes(db: sqlite3.Connection) -> None:
    """Replace the per-posting reverse index in the caller's transaction."""
    LOGGER.info("Building the SQLite landmark reference/hash index")
    db.execute(
        "CREATE TABLE landmark_reference_hashes ("
        "reference_id INTEGER NOT NULL REFERENCES reference_tracks(id),"
        "hash_id INTEGER NOT NULL REFERENCES landmark_hashes(id),"
        "PRIMARY KEY(reference_id,hash_id)) WITHOUT ROWID"
    )
    db.execute(
        "INSERT INTO landmark_reference_hashes "
        "SELECT DISTINCT reference_id,hash_id FROM landmark_postings"
    )
    db.execute("DROP INDEX landmark_postings_reference")


def migrate_reference_blocks(db: sqlite3.Connection) -> None:
    """Replace the reference/hash rows with verified blocks in the caller's transaction."""
    LOGGER.info("Checking the SQLite landmark reference/hash index against all postings")
    db.execute(REFERENCE_BLOCKS_TABLE)
    source = (
        "SELECT reference_id,hash_id FROM landmark_reference_hashes ORDER BY reference_id,hash_id"
    )
    rows = db.execute("SELECT count(*) FROM landmark_reference_hashes").fetchone()[0]
    postings, missing = db.execute(
        "SELECT count(*),count(*) FILTER (WHERE NOT EXISTS ("
        "SELECT 1 FROM landmark_reference_hashes r "
        "WHERE r.reference_id=p.reference_id AND r.hash_id=p.hash_id)) "
        "FROM (SELECT hash_id,reference_id FROM landmark_postings "
        "GROUP BY hash_id,reference_id) p"
    ).fetchone()
    if rows == postings and not missing:
        if db.execute("PRAGMA foreign_key_check(landmark_reference_hashes)").fetchone() is not None:
            raise RuntimeError("Reference/hash index has orphaned entries; refusing to upgrade")
        LOGGER.info("Building SQLite reference/hash blocks from %s entries", rows)
        count = build_reference_blocks(db, source)
        sentinel = (-1, -1)
        for before, after in itertools.zip_longest(
            db.execute(source), iter_reference_pairs(db), fillvalue=sentinel
        ):
            if tuple(before) != after:
                raise RuntimeError("Reference/hash block verification failed; refusing to upgrade")
    else:
        LOGGER.warning(
            "Reference/hash index differs from landmark postings (%s index entries, "
            "%s posting pairs, %s missing pairs); "
            "rebuilding it from the postings",
            rows,
            postings,
            missing,
        )
        count = rebuild_reference_blocks(db)
    if count != postings:
        raise RuntimeError("Reference/hash block count mismatch; refusing to upgrade")
    db.execute("DROP TABLE landmark_reference_hashes")
    LOGGER.info("Verified %s SQLite reference/hash entries in blocks", count)


def insert_landmarks(
    db: sqlite3.Connection,
    rows: Iterable[tuple[bytes, int, int]],
    *,
    reverse_index: bool = True,
    new_reference: bool = False,
) -> None:
    """
    Insert complete landmarks in the caller's transaction.

    :param db: Connection inside the caller's write transaction.
    :param rows: Landmark hash, internal reference ID and offset triples.
    :param reverse_index: Also update the reference/hash blocks. Bulk loaders that pass
        ``False`` must call ``rebuild_reference_blocks`` before committing.
    :param new_reference: All incoming references were created in this transaction.
    """
    db.execute(
        "CREATE TEMP TABLE incoming_landmarks ("
        "hash BLOB NOT NULL,reference_id INTEGER NOT NULL,offset INTEGER NOT NULL,"
        "PRIMARY KEY(hash,reference_id,offset)) WITHOUT ROWID"
    )
    try:
        db.executemany("INSERT INTO incoming_landmarks VALUES(?,?,?)", rows)
        if not new_reference:
            incoming = db.execute(
                "SELECT h.id,h.posting_parts,l.reference_id,l.offset FROM incoming_landmarks l "
                "JOIN landmark_hashes h ON h.hash=l.hash "
                "WHERE h.posting_parts>0 ORDER BY h.id,l.reference_id,l.offset"
            )
            for hash_id, group in itertools.groupby(incoming, key=lambda row: row[0]):
                entries = list(group)
                existing = set(read_blocks(db, hash_id, entries[0][1]))
                if any((row[2], row[3]) in existing for row in entries):
                    raise sqlite3.IntegrityError("Duplicate landmark in posting blocks")
        db.execute(
            "INSERT INTO landmark_hashes(hash) "
            "SELECT DISTINCT hash FROM incoming_landmarks WHERE true "
            "ON CONFLICT(hash) DO NOTHING"
        )
        insert = (
            "INSERT INTO landmark_postings(hash_id,reference_id,offset) "
            "SELECT h.id,l.reference_id,l.offset FROM incoming_landmarks l "
            "CROSS JOIN landmark_hashes h ON h.hash=l.hash"
        )
        if reverse_index:
            # RETURNING reuses the dictionary join instead of resolving every hash twice.
            pairs = sorted(set(map(tuple, db.execute(f"{insert} RETURNING reference_id,hash_id"))))
            add_reference_hash_ids(db, pairs)
        else:
            db.execute(insert)
    finally:
        db.execute("DROP TABLE incoming_landmarks")


def delete_reference_landmarks(db: sqlite3.Connection, reference_id: int) -> int:
    """
    Delete a reference's postings and dictionary entries no longer used.

    Raises ``ReverseIndexError`` without deleting anything if the reference's blocks are
    missing, damaged or name a hash the reference has no posting for.
    """
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("SAVEPOINT delete_reference_landmarks")
    try:
        materialize_reference_documents(db, reference_id)
        hash_ids = read_reference_hash_ids(db, reference_id)
        if not hash_ids:
            if db.execute(
                "SELECT 1 FROM landmark_postings WHERE reference_id=? LIMIT 1", (reference_id,)
            ).fetchone() or any(
                reference == reference_id
                for hash_id, parts in db.execute(
                    "SELECT id,posting_parts FROM landmark_hashes WHERE posting_parts>0"
                )
                for reference, _offset in iter_postings(db, hash_id, parts)
            ):
                raise ReverseIndexError(
                    f"Reverse index of reference {reference_id} has missing blocks"
                )
        count = 0
        for hash_id in hash_ids:
            row = db.execute(
                "SELECT posting_parts FROM landmark_hashes WHERE id=?", (hash_id,)
            ).fetchone()
            if row is None:
                raise ReverseIndexError(
                    f"Reverse index of reference {reference_id} names missing hash"
                )
            parts = row[0]
            blocks = read_blocks(db, hash_id, parts)
            retained = [pair for pair in blocks if pair[0] != reference_id]
            count += len(blocks) - len(retained)
            deleted = db.execute(
                "DELETE FROM landmark_postings WHERE hash_id=? AND reference_id=?",
                (hash_id, reference_id),
            ).rowcount
            if len(blocks) == len(retained) and not deleted:
                raise ReverseIndexError(
                    f"Reverse index of reference {reference_id} names missing postings"
                )
            count += deleted
            if len(retained) != len(blocks):
                write_blocks(db, hash_id, retained)
            db.execute(
                "DELETE FROM landmark_hashes WHERE id=? AND posting_parts=0 "
                "AND NOT EXISTS (SELECT 1 FROM landmark_postings WHERE hash_id=?)",
                (hash_id, hash_id),
            )
        db.execute("DELETE FROM landmark_reference_blocks WHERE reference_id=?", (reference_id,))
        db.execute("RELEASE delete_reference_landmarks")
        return count
    except PostingBlockError as err:
        db.execute("ROLLBACK TO delete_reference_landmarks")
        db.execute("RELEASE delete_reference_landmarks")
        raise ReverseIndexError(
            f"Damaged posting blocks for reference {reference_id}: {err}"
        ) from err
    except BaseException:
        db.execute("ROLLBACK TO delete_reference_landmarks")
        db.execute("RELEASE delete_reference_landmarks")
        raise
