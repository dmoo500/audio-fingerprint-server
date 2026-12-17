# Moving between SQLite and PostgreSQL

[Home](../../README.md) · [Documentation](../README.md) · [Deployment](deployment.md)

Only the fingerprint service database is moved. Music Assistant's own library database is unrelated and remains unchanged. SQLite and PostgreSQL store the same collection using different physical layouts. The SQLite submission metadata projection is rebuilt from the stored documents when exporting from PostgreSQL; it is not an independent source of truth.

For an SQLite schema upgrade, stop all API, worker and administration processes before starting the new version. Back up PostgreSQL separately; SQLite creates its usual pre-upgrade backup and needs enough free space for it. Start the backend before the administration service. Do not mix old and new binaries against the same database. PostgreSQL's API/worker ownership locks do not detect a separately running admin service, so stopping it is an operator step. Older binaries cannot read the upgraded format; restoring an older backup loses any later writes. SQLite also needs space for the WAL; the upgrade and integrity checks can take time on large collections. Schema 11 rebuilds the entire landmark index: allow space for the backup, old and new layouts, the migration WAL and temporary index construction. Schema 12 adds document storage fields without rebuilding that index, but still performs the backup and foreign-key check. Schema 16 checks every distinct posting against the reverse index before conversion; an inconsistent index must also be rebuilt using temporary sorting space. Plan for substantial downtime and monitor the migration logs and free space, including SQLite's temporary-file location. An upgrade does not run `VACUUM` or shrink the SQLite file automatically.

Schema 17 checks the existing posting foreign keys, converts the postings into checksummed blocks in one offline transaction and verifies the decoded postings before removing the old layout. Allow space for both layouts, a full backup and the migration WAL; monitor free space and progress throughout. After startup, new postings first enter a durable row-based buffer. The SQLite worker compacts buffered hashes in batches between jobs and continues when idle; sustained ingestion can still make the buffer grow faster than compaction. Batches stop between hashes after a soft 20 ms budget, but a single large hash, I/O or the commit can take longer. Recognition and deletion read both layouts. The read-only `landmarks` compatibility view decodes blocks using standard SQLite, but full scans can be very slow and the view cannot validate block checksums; application reads and the SQLite-to-PostgreSQL importer use the validating decoder.

On one production collection of 634 million postings, the upgrade temporarily consumed about 24 GiB of additional disk space without a server-side backup, and took 86.8 minutes excluding backup and download. A separate backup needs additional space. These figures are observations, not capacity or timing guarantees.

The SQLite worker also gradually compresses eligible submission documents in idle time, one transaction at a time. Schema 17 schedules previously optimized documents for another pass at Zstandard level 6, retaining the existing compressed data whenever it is smaller. Full original documents are retained losslessly; SQLite queries continue to use a small JSON projection. Compressed and uncompressed documents can coexist, and the worker resumes scanning after a restart. Invalid or unsuitable documents are retained unchanged. Queue and manual work take priority, but compression can continue while the worker is waiting for a MusicBrainz cooldown; a busy worker may take a long time to finish. Freed pages are reused inside the database rather than immediately returned to the operating system. PostgreSQL continues to store full documents as text.

### SQLite schema 18: dictionary-backed documents

Schema 18 performs one complete offline pass over the retained documents. Eligible compact documents borrow the shared dictionary's hash IDs instead of repeating every ten-byte hash. All original offset deltas, JSON formatting and metadata are retained, and every converted document is reconstructed and compared byte-for-byte before the transaction commits. Documents without a suitable linked reference, legacy encodings, invalid JSON and documents that would grow remain in their existing representation. Damaged compressed documents stop the upgrade and roll back all changes; they are never silently dropped. The postings, reverse-index formats, `landmarks` compatibility view and recognition algorithm are unchanged.

The `submission_document_references` table protects the linked reference with a foreign key. Before deleting its landmarks, cleanup reconstructs any dependent documents and stores self-contained compressed versions in the same transaction. Deleting a submission removes only its dependency; shared hashes and other submissions remain. A decoding or deletion error rolls back both operations.

`FP_SQLITE_DOCUMENT_CACHE_MIB` sets the retained hash-cache budget in MiB (default `256`; `0` disables it). The service loads the prefix of the committed hash dictionary that fits the budget before processing jobs. Missing hashes, newer hashes and IDs beyond the budget are read from SQLite in the document's read snapshot. The setting does not cap total process memory: decoding arrays, SQLite caches and other runtime data are additional. Deleting or changing dictionary entries invalidates the cache; a later restoration may reload it. Rolled-back inserts are never cached. A smaller or disabled cache saves RAM but makes restoration slower; neither changes the document, time coverage or recognition results.

#### Choosing a document-cache budget

Size this cache by the highest dictionary hash ID, not by scans, tracks, postings or database file size. Each ID slot uses eleven bytes: ten hash bytes and a presence flag. References share hashes, while gaps left by deleted IDs still occupy slots in the directly addressed cache.

| Cache budget | Highest hash ID that fits completely, approximately |
| --- | --- |
| 64 MiB | 6.10 million |
| 128 MiB | 12.20 million |
| 256 MiB | 24.40 million |
| 512 MiB | 48.81 million |
| 1,024 MiB | 97.61 million |

For complete coverage of the current dictionary, calculate `ceil((highest_hash_id + 1) * 11 / 1048576)` MiB. Obtain the ID with the read-only query `SELECT coalesce(max(id), 0) FROM landmark_hashes;`. Choose a budget above that minimum to leave growth headroom, provided the host has enough RAM for the rest of the application and operating system. The budget is a ceiling, not a reservation: the cache initially allocates only enough slots for the current highest ID and grows within its limit.

For example, the [full-backup rehearsal](../benchmarks/sqlite-storage.md#full-schema-18-rehearsal) needed 254.87 MiB for a highest hash ID of 24,295,232. A 256 MiB budget covered it but left little room for growth; 512 MiB would allow that ID range roughly to double without SQL fallback. This is sizing guidance, not a measured optimal setting or a whole-process RAM requirement. Smaller caches remain supported, but misses can make document restoration substantially slower. Increasing the cache beyond complete dictionary coverage does not itself improve recognition accuracy or cache more than the dictionary contains.

Stop API, worker and administration services before this upgrade, retain a verified backup and allow space for the backup, old and new document payloads and WAL. The pass can take substantial time and logs progress; do not interrupt it merely because it is slow. An upgrade does not shrink the database file. For a later rollout, record occupied and reusable pages, file/WAL sizes and collection counts immediately before and after the migration, and append the two growth measurements with their provenance. Do not label local rehearsal measurements as production growth.

## PostgreSQL compact layout and rollback

**Experimental; not recommended for deployment.** The full-collection rehearsal on 2026-11-17 passed data and runtime checks but increased landmark storage from 6,704,136,192 to 8,410,185,728 bytes (+25.4%). The fixed block boundaries fragment posting lists too heavily. At the time, the local service remained on format 1; the postings implementation and commands below are retained for investigation, not as a space-saving upgrade recommendation.

Format 5 stores a row per landmark; format 6 stores sorted, paired arrays of reference IDs and offsets, grouped by the complete 80-bit hash. Formats 3 and 4 use the same respective layouts but predate independent Discogs verification. Reference-ID blocks of 32 and offset blocks of 1,024 limit each posting to at most 32,768 unique pairs, independently of catalogue growth. A primary key, array checks and reference-integrity triggers enforce valid blocks, unique sorted pairs and existing reference IDs. The runtime keeps its schema-wide writer lock; two APIs can still read while the single worker writes.

This bounded layout differs from the unbounded experimental layout. Do not assume the experimental 69% saving applies to it. Measure the actual migrated collection and recognition behavior before selecting it.

New databases and SQLite imports initially use format 5. The `--target` values `1` and `2` select the row and postings layouts respectively; for the current storage schema they produce formats 5 and 6. Layout conversions are explicit and offline, not an automatic startup operation:

```sh
# Make and verify a PostgreSQL backup, then stop all APIs, workers and admin.
uv run --no-sync python scripts/migrate_postgres_layout.py \
  --schema fingerprints --target 2
```

The migration requires all API, worker and write ownership locks, converts every landmark, compares a canonical binary SHA-256 checksum and updates the format version in one transaction. Other tables and identity sequences are unchanged. A failed conversion rolls back; rerunning the requested format is a no-op. Allow space for both layouts, sorting and WAL during conversion. Run `VACUUM (ANALYZE)` afterward before measuring performance.

To return to the row layout while preserving changes made since the upgrade:

```sh
# Stop all APIs, workers and admin again; use the current database, not an old backup.
uv run --no-sync python scripts/migrate_postgres_layout.py \
  --schema fingerprints --target 1
```

The reverse conversion verifies every landmark before replacing the posting lists. Both formats support the SQLite exporter below. The postings `landmarks` view is a read-compatible decoded representation, not a writable table. Start only runtime versions supporting the selected format. Preserve the database backup and previous container image until authenticated gateway requests, worker health and sampled recognition have passed.

## One writable database

Stop ingestion and all API, worker and administration processes before the final transfer in either direction. Do not write to both copies. Keep the old database and a verified backup until the destination has been checked and the rollback window has ended.

```mermaid
flowchart LR
    S["Stop SQLite service; retain backup"] --> P["Import into new PostgreSQL schema"]
    P --> V["Validate all rows, landmarks and sampled recognition"]
    V --> R["Run service on PostgreSQL only"]
    R --> F["For rollback: stop all PostgreSQL roles"]
    F --> E["Export current collection into new SQLite file"]
    E --> C["Verify, retain previous files, select exported file"]
    C --> Q["Run service on SQLite only"]
```

Changing the backend setting does not copy data. The migration tools never change the running deployment, overwrite an existing destination, or merge independently modified databases. Set private libpq connection variables (`PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSFILE`) before these commands; do not place passwords in shell arguments. Install the PostgreSQL extra for native migration commands.

## SQLite to PostgreSQL

```sh
uv run --no-sync python scripts/migrate_sqlite_to_postgres.py \
  /private/path/fingerprints.db --schema fingerprints
```

The importer accepts schemas 11 through 18, creates a consistent SQLite snapshot, checks integrity and foreign keys, and requires a **new** PostgreSQL schema. It restores compressed documents, including dictionary-backed documents, to their original text and compares all metadata fields, preserves queue order, verifies every landmark with a binary SHA-256 checksum and row count, creates constraints/indexes and resets identity sequences. A failure, including a damaged compressed document, rolls back the new schema. Existing source files are not changed. Run PostgreSQL `VACUUM (ANALYZE)` on the imported tables before measuring lookup performance. Keep the same verification, housekeeping and queue settings on the new runtime; changing them can intentionally change recovery behavior. When present, the application-key registry, artwork requests, MusicBrainz reviews and hourly administration history are transferred too. Gateway personal keys and configuration are stored separately and require their own backups.

See the [measured import/runtime rehearsal](../benchmarks/postgresql-runtime.md). PostgreSQL needs substantially more disk space than occupied SQLite pages, plus WAL, temporary files and backups.

## PostgreSQL back to SQLite

```sh
# Stop all API, worker and administration processes first.
uv run --no-sync python scripts/migrate_postgres_to_sqlite.py \
  /private/path/fingerprints-returned.db --schema fingerprints
```

The exporter takes exclusive API/worker/writer advisory locks before opening a repeatable-read, read-only snapshot. It rejects active service roles, including opt-in API replicas, and prevents another role starting during the export. Use a dedicated direct or session-mode PostgreSQL connection. These locks coordinate API and worker roles, not the standalone administration service or unrelated administrators issuing SQL; stop the admin service and do not modify the source manually during export.

All reference IDs/keys, documents, publication/verification fields, metadata, landmarks, cache entries, service-state values and queue/retry state are copied. PostgreSQL `queue_order` becomes SQLite's submission `rowid`, preserving FIFO ties and gaps. New PostgreSQL records and deletions are reflected in the result. PostgreSQL-only rate/ownership state is retained; SQLite does not interpret it. The application-key registry, artwork requests, MusicBrainz reviews and hourly administration history are retained when present. Gateway personal keys and configuration are separate from this database and are not included in the export. To use the standalone administration service with SQLite, share the same database directory and configure its worker health URL as described in the [administrator guide](admin.md).

Metadata is compared field by field. Every landmark is checked against the source-stream SHA-256 digest and row count. The exporter then builds SQLite's indexes, rebuilds the reference/hash blocks from the postings and verifies them, checks integrity and foreign keys, sets schema 18 and analyzes the result. Documents are initially stored as text and may later be compressed by the SQLite worker. It does **not** run worker recovery or rewrite processing states; ordinary SQLite startup performs its existing recovery afterward.

The output is built privately in the destination directory, then published without overwriting an existing file or symlink. Failure removes the partial file. Allow disk space and time for a complete copy; this is not an incremental sync or an online hot standby.

Before starting SQLite:

1. Compare statistics, availability and sampled recognition against PostgreSQL.
2. Keep PostgreSQL stopped and preserve the original SQLite file and backups.
3. Configure `FP_DATABASE_BACKEND=sqlite`, `FP_SERVICE_ROLE=all`, `FP_API_REPLICAS_ENABLED=false` and point `FP_DATABASE` at the new exported file. Ensure its owner can write it and its parent directory for WAL/SHM files.
4. Start exactly one SQLite service process and check health, queue recovery, authenticated requests and recognition through the gateway.

Do not replace an SQLite file while any process still has it or its WAL/SHM files open. Restoring only the pre-PostgreSQL backup discards all later writes; use the **current PostgreSQL export** when those writes must be retained.

## Reproducible checks

```sh
FP_TEST_POSTGRES=1 uv run --no-sync pytest -q \
  tests/test_postgres_migration.py tests/test_postgres_reverse_migration.py \
  tests/test_postgres_runtime_trial.py

uv run --no-sync python scripts/postgres_runtime_trial.py \
  /path/to/fingerprints.db --samples 50 --repetitions 1 \
  --report /private/path/roundtrip-result.json
```

The full-collection trial uses a read-only SQLite backup and disposable PostgreSQL, adds synthetic post-import data and exercises cleanup, then exports back to SQLite and compares runtime results. It also checks PostgreSQL source content is unchanged by export and verifies `pg_dump`/restore independently. Nothing in this rehearsal selects a new backend for the running service.

### Full-collection reverse-export measurement

The 2026-11-17 local rehearsal imported 56,915,996 landmarks from 838 references. After synthetic ingestion and cleanup, the reverse exporter verified **56,920,886 landmarks, 839 references and 922 submissions**, including all cache and service-state fields. The new SQLite file occupied **3,468,591,104 bytes** (3.23 GiB); export, secondary-index construction and integrity checks took **402.5 seconds**. This excludes subsequent runtime comparisons.

All 50 sampled recognition outcomes agreed between the returned SQLite file and PostgreSQL: 46 ranked candidate results and four explicit candidate-limit errors. Statistics and availability for 100 reference-derived items also agreed, and the PostgreSQL source content was unchanged. The separate PostgreSQL dump/restore passed every application-table checksum and all 50 recognition samples. These are local functional measurements, not guaranteed rollback durations on another host.
