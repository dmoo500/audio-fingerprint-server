# Setup and deployment

[Home](../../README.md) · [Documentation](../README.md)

## Local setup

After upgrading a gateway deployment, apply its normal gateway configuration to add the upload-protected availability route without replacing existing personal credentials. Older clients may ignore the additive capability; older servers remain usable by clients that treat absent availability support as optional.

Clone using the technical directory name expected by the Docker build:

```sh
git clone https://github.com/dmoo500/audio-fingerprint-server.git music-assistant-fingerprint-server
cd music-assistant-fingerprint-server
uv venv --python 3.14
uv pip install -e '.[dev]'
export FP_UPLOAD_KEY="$(uv run --no-sync python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export FP_READ_KEY="$(uv run --no-sync python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run --no-sync python -m fingerprint_server.shared.aiohttp.runner fingerprint_server.core.app --port 8097
```

Keep these keys privately for your session. Set the MA provider's URL to `http://localhost:8097` and its API key to `FP_UPLOAD_KEY` when MA runs on the same machine. MA in another container needs a reachable HTTPS destination; localhost there means that container, not this host. Do not relax the MA provider's HTTP guard.

The API port no longer serves a microphone page. For browser recognition, start the [standalone recognition app](recognition.md) and open <http://127.0.0.1:8100>. The app supplies its read credentials server-side; visitors do not enter keys.

Enable sharing in MA **before** analyzing reference tracks. Old private analyses are not backfilled. The reference database must contain the song and the captured passage must overlap indexed audio. New full-track references have no sampling gaps; legacy references remain only partially covered.

## Docker

### Gateway admission protection

The HTTP runner loads the packaged `fingerprint_server/logging.json` in Docker and native runs. Console output contains Unix epoch seconds with millisecond precision, severity, logger name and message. For example: `1794764000.125 INFO: [fingerprint_server.core.worker.service] ...`. Gateway access logs are JSON with numeric Unix `timestamp`, `level`, method, path and status; Nginx/APISIX native diagnostic logs retain their own format.

Backend access lines include elapsed application time, for example `"POST /api/v1/dejavu/submissions HTTP/1.1" 202 duration_ms=42.31 complete=true`. The monotonic timer includes request-body handling and sending the response through the application, not gateway/network transit or subsequent asynchronous worker processing. `complete=false` indicates an interrupted response or failure; when no response status was sent, the log reports 500. Query strings and credentials are omitted. Gateway JSON access logs additionally report `duration_seconds` (whole gateway request) and `upstream_seconds` (backend response time, or `"-"` when no backend was contacted). These are seconds, unlike the backend's `duration_ms`. Restart the gateway after changing its log format. Packaged logging suppresses Uvicorn's duplicate, untimed access lines; the duration lines also work in native development runs.

The optional APISIX deployment applies an IP-based global rule before route authentication: five requests per second with burst capacity ten, and at most eight concurrent in-flight requests per direct peer IP, with excess requests rejected using HTTP 429. Existing per-consumer route quotas still apply. The shared IP budget also covers public routes and invalid credentials; clients behind the same NAT share it. These controls are local to the gateway instance, not a distributed quota.

APISIX authentication can reject a request during rewrite, before ordinary access-phase rate limiters execute. The global rule therefore invokes OpenResty's leaky-bucket limiter through the supported serverless rewrite hook, using the enabled limit-req shared dictionary; the concurrency limiter remains in the access phase. A local Docker check returned 11 authentication rejections and 21 rate-limit rejections for a 32-request invalid-credential burst, including forged forwarded-IP headers. A separate ten-request overlapping probe admitted eight requests and rejected two; the temporary probe route was removed. These are bounded functional checks, not a load-capacity benchmark.

Gateway header inactivity is limited to ten seconds, body inactivity to thirty seconds, idle keep-alive to thirty seconds, and request bodies to 36 MiB. Body inactivity is not a total upload deadline or minimum transfer-rate guarantee; the backend also bounds body-reading time and recognition concurrency. The connection plugin limits in-flight HTTP requests, not every open TCP socket. Application admission controls do not prevent bandwidth-exhaustion or distributed DDoS attacks; public deployments still need upstream network/edge protection.

This configuration assumes direct access. Do not trust arbitrary forwarded-IP headers. Before placing a proxy or tunnel in front of APISIX, explicitly configure trusted proxy addresses and verify client-IP handling; otherwise every proxied client shares the proxy's budget. Re-run gateway `configure` after upgrading to install the owned `fingerprint-admission` global rule; unrelated global rules and personal consumers are not changed. Restart the gateway when changing its plugin list or Nginx timeouts.

The build context is the parent directory; use the clone directory name shown above. Only this project's source is copied into the image; the shared library is installed from its pinned public Git revision. From this directory, set both private key environment variables and run `docker compose up --build`. The named volume holds the durable queue and references. The web port is bound only to loopback. Use an authenticated HTTPS deployment and review operational limits before exposing the service publicly. Microphone access on non-localhost sites requires HTTPS.

SQLite/WAL remains the default and requires **one application process**. PostgreSQL supports a combined process or separate API/worker roles, plus an [opt-in two-API deployment](replicas.md) behind APISIX; ingestion still has exactly one worker. Never delete the SQLite volume during upgrades; back up the database with SQLite's backup API (or with the service stopped), not by copying a live database without its WAL. Startup upgrades recognized older SQLite databases before starting the worker or serving requests; see the version and recovery policy below. Incomplete historical references remain excluded from recognition and their formerly processed uploads become `pending_metadata`. Malformed historical coverage is counted as partial for otherwise complete references.

The SQLite service takes an exclusive operating-system lock before any migration or interrupted-job recovery. A second service using the same database fails startup without requeuing the active worker's submissions. The separate Admin process can still access the database. The lock is held through worker shutdown and outstanding blocking work; process exit also releases it.

This guard requires Linux or macOS and a local filesystem with working `flock` semantics. Do not place the SQLite database on a network filesystem, give the same database different hard-link names, or delete its adjacent `.lock` file while a service is running. The empty lock file remains after shutdown and is not a stale lock. Older service versions do not honor it, so stop them before activating the updated service. It does not protect against manual offline tools or other programs that ignore the service lock.

Never run two receiver workers against the same database. Keep credentials, collection backups and machine-specific Compose overrides outside version control. If MA already binds port 8097, use a local override for the gateway's published port; do not publish the backend.

### MusicBrainz capacity planning before public operation

An optional, separately operated MusicBrainz mirror is a future capacity option, not part of this deployment. The worker uses recording-ID and ISRC lookups as well as recording and release searches, so a mirror must support those search endpoints too. Measure time spent on uncached lookups versus landmark publication before provisioning a mirror; neither more APIs nor a mirror alone proves higher ingestion throughput.

The client accepts `FP_MUSICBRAINZ_BASE_URL`, but still paces uncached requests at 1.1-second intervals for every endpoint. A mirror therefore also needs a tested, explicitly bounded private-endpoint request policy before we can use its additional capacity. Keep caching and error cooldowns. Do not silently fall back to the public API with a higher private-mirror request budget.

The [official mirror deployment](https://github.com/metabrainz/musicbrainz-docker) lists approximately two CPU threads, 4 GB RAM and 100 GB disk without indexed search; search, imports, backups and upgrades need additional resources. Confirm the chosen release's search support, architecture and resource requirements before provisioning. Keep its database, credentials, volumes and release lifecycle separate from the fingerprint database.

Before enabling it for public operation, plan:

- Initial MusicBrainz dump import and hourly [Live Data Feed](https://musicbrainz.org/doc/Live_Data_Feed) replication, with a private MetaBrainz token and the appropriate personal/noncommercial or commercial usage arrangement.
- Monitoring of replication lag, lookup errors, disk space and backup recovery.
- Pinned mirror releases and the upstream [release-specific upgrade procedure](https://github.com/metabrainz/musicbrainz-docker/releases): data replication, application upgrades, schema migrations and PostgreSQL major upgrades are separate operations, not automatic image replacements.
- A maintenance plan that retains queued submissions while verification is unavailable; recognition against already published references does not require a live MusicBrainz request.

### Optional PostgreSQL backend

This is an experimental alternative, not an automatic conversion or an instruction to switch an existing installation. SQLite files and settings remain unchanged. Back up PostgreSQL separately with PostgreSQL-aware tooling or your managed database's backup service; SQLite's automatic pre-upgrade backup does not protect it.

Install `uv pip install -e '.[postgres]'` for native runs. The Docker image includes this extra. Provision PostgreSQL 17 (the tested version) with a dedicated database and role allowed to create and own the target schema. Use a direct connection or a **session-mode** pooler: transaction-mode pooling is incompatible with the process ownership locks. Configure standard libpq variables such as `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER` and `PGPASSFILE`. Protect the password file and use `PGSSLMODE=verify-full` plus the appropriate trusted certificate for remote databases. Alternatively, inject `FP_POSTGRES_DSN` as a secret; do not put credentials in command-line arguments or version control.

| Setting | Default | Meaning |
| --- | --- | --- |
| `FP_DATABASE_BACKEND` | `sqlite` | Explicitly choose `sqlite` or `postgres`; errors never fall back to another database. |
| `FP_DATABASE` | `data/fingerprints.db` | SQLite path; ignored by PostgreSQL. |
| `FP_SQLITE_DOCUMENT_CACHE_MIB` | `256` | Retained SQLite document hash-cache budget in MiB; `0` disables it. Decoding buffers and the rest of the process use additional memory. Missing hashes are read from SQLite; see the [migration guide](database-migration.md#sqlite-schema-18-dictionary-backed-documents). |
| `FP_POSTGRES_SCHEMA` | `fingerprints` | Dedicated schema; 1–63 lowercase ASCII letters, digits or underscores, starting with a letter. A missing schema is created; an unrecognized existing schema or unsupported version stops startup. |
| `FP_POSTGRES_DSN` | unset | Optional secret libpq connection string; otherwise use standard libpq environment variables. |
| `FP_SERVICE_ROLE` | `all` | `all` runs API and worker together; PostgreSQL also permits `api` or `worker` separately. SQLite rejects split roles. |
| `FP_API_REPLICAS_ENABLED` | `false` | Allow shared API membership only with PostgreSQL and `FP_SERVICE_ROLE=api`; keep the worker separate. See [replica setup and limits](replicas.md). |

With the same private credentials, database connection and verification/housekeeping settings supplied to both processes:

```sh
export FP_DATABASE_BACKEND=postgres
export FP_POSTGRES_SCHEMA=fingerprints

# Terminal / process 1: HTTP API only
FP_SERVICE_ROLE=api uv run --no-sync python -m fingerprint_server.shared.aiohttp.runner \
  fingerprint_server.core.app --port 8097

# Terminal / process 2: one ingestion worker, no HTTP listener
FP_SERVICE_ROLE=worker uv run --no-sync python -m fingerprint_server.core.worker.runtime
```

For a combined process, omit `FP_SERVICE_ROLE` and start Uvicorn as above. In Compose, add a private override supplying the libpq variables or an `env_file` to `fingerprints`; the base files forward the backend and schema selection, not database passwords. Splitting roles additionally requires a separate worker service with the same environment/network and command `["python", "-m", "fingerprint_server.core.worker.runtime"]`, while setting `FP_SERVICE_ROLE=api` on the HTTP service. Do not publish a worker port.

By default PostgreSQL session locks reject a second API process, and they always reject a second worker for the same database/schema. Opt-in API replicas use shared API membership; they cannot overlap an exclusive combined/default API process. Use stop-then-start / `Recreate` when changing modes or replacing the worker; rolling schema upgrades are not supported. Ownership connections are checked every five seconds; loss stops the local worker and makes the API reject requests. A worker token fences stale mutations after another worker takes ownership. `/health` and upload admission require a running local worker, or an external worker with both a held lock and a heartbeat younger than twenty seconds. Database failures surface as errors, not successful empty matches. The standalone worker polls for new work every second; the combined process retains immediate local wakeups.

Only the ingestion owner recovers interrupted jobs and applies verification-mode transitions; API startup never resets active claims. Queue admission and other mutations serialize through a transaction lock, preserving shared count/UTF-8 byte budgets and atomic publication/cleanup. Reads use short-lived connections and consistent snapshots. Lookup statements have a 60-second timeout and lock waits a 15-second timeout; long imports use the separate offline tool. PostgreSQL request-rate budgets and the two recognition slots are database-wide; adding API replicas does not multiply those limits. This stage is not a high-availability deployment or a parallel-load capacity claim.

Import SQLite with the [offline migration tool](../benchmarks/postgresql-runtime.md#offline-migration), not by merely changing `FP_DATABASE_BACKEND`. Its PostgreSQL format 5 is the runtime's row layout; select its destination schema explicitly. After import, run PostgreSQL `VACUUM (ANALYZE)` on the target tables using the target schema's search path before measuring recognition performance. A production switch still needs a separately approved final snapshot, recognition comparison and rollback/reconciliation plan. Do not resume writes on both copies.

The [database migration guide](database-migration.md) covers both directions. The reverse exporter produces a new, checked SQLite schema 18 file containing the current PostgreSQL collection, including later changes, while all PostgreSQL API/worker roles are stopped. It never merges or overwrites databases.

An isolated [full-collection runtime and restore rehearsal](../benchmarks.md#full-collection-runtime-and-restore-rehearsal) has passed on the local setup. It validated import, sampled recognition parity, real API/worker subprocesses, worker recovery, synthetic housekeeping and complete dump/restore content checks without switching the live installation. PostgreSQL still used about 2.22 times the occupied SQLite space, before WAL and backups. Repeat the rehearsal on the intended destination before treating those local timings as deployment expectations.

### Database upgrades and version policy

Independent versions describe different contracts:

| Version | Current value | When it changes |
| --- | --- | --- |
| SQLite schema (`PRAGMA user_version`, `DB_SCHEMA_VERSION`) | 18 | SQLite layout, document encoding or verification compatibility needs a migration |
| PostgreSQL schema (`migration_info.format_version`) | 5 (row), 6 (postings) | PostgreSQL layout or verification compatibility needs a migration; independent of SQLite's version |
| HTTP API major version | `/api/v1` | An incompatible request/response contract requires a new API major version |
| Fingerprint format (`format_id`) | v1 and v2 supported | Acoustic parameters or coverage semantics change |
| Landmark encoding (`fingerprints_encoding`) | `sha1-80-offset-delta-v1` or legacy JSON | Lossless landmark representation changes |

DB version 0 denotes the original unversioned databases, with or without the publication-readiness column. New installations create schema 18 directly.

| SQLite migration | Change |
| --- | --- |
| 1 | Completes the publication gate. |
| 2 | Converts hashes to binary storage and assigns internal integer reference IDs. Public reference keys, submission IDs, decoded documents, metadata, offsets, cache entries and publication decisions are retained. This is a storage change, not a fingerprint algorithm or HTTP API change; producers need no update or reanalysis. |
| 3 | Compacts valid canonical submission documents using the shared codec. Invalid or noncanonical records are logged and retained unchanged; migration never invents replacement IDs. |
| 4 | Records verification versions and configuration transitions. |
| 5 | Adds pending-housekeeping counters and deadlines with a seven-day grace period and no migration-time deletion. |
| 6 | Adds FIFO admission timestamps and durable background-work classification, retaining existing queue order and pending deadlines/counters without deleting anything. |
| 7 | Adds a logical-recording key and associates only references whose recording ID was verified by the current MusicBrainz verification version. Invalid or missing metadata is logged and left ungrouped; acoustic references, landmarks and submission IDs are not merged or deleted. |
| 8 | Adds an index for finding landmarks by reference; it does not delete data. |
| 9 | Creates a derived, automatically maintained submission metadata projection for admin queries. |
| 10 | Stores submission states and common errors compactly while preserving unknown values and public text. |
| 11 | Replaces repeated SQLite landmark hashes with a shared dictionary and indexed postings while retaining complete hashes, references and offsets. |
| 12 | Adds fields for losslessly compressed SQLite submission documents; the idle worker gradually processes eligible documents after startup. |
| 13 | Replaces the per-posting reverse index with one entry per reference and hash, preserving all postings and the `landmarks` view. |
| 14 | Enables checksummed Zstandard documents and tracks gradual background conversion; legacy zlib documents remain readable. |
| 15 | Protects broader metadata-verification semantics from older binaries without changing existing verification decisions. |
| 16 | Stores the SQLite reference/hash reverse index as checksummed, delta-coded blocks. Before the old table is dropped, the upgrade compares it with all postings, checks its foreign keys and verifies every converted pair; a differing old index is rebuilt from the postings. Postings, the `landmarks` view and recognition are unchanged. The upgrade scans the collection and performs indexed checks for every distinct posting pair; allow substantial downtime and space for the backup and WAL. Rebuilding an inconsistent index also needs temporary sorting space. |
| 17 | Converts existing SQLite postings into verified, checksummed blocks and uses a durable row buffer for new postings, compacted by the worker. It also schedules previously optimized documents for a gradual level-6 compression recheck. The offline upgrade needs space for the backup, old and new posting layouts and WAL; see the [migration guide](database-migration.md). |
| 18 | Converts eligible retained documents to checksummed dictionary-backed storage in one verified offline pass. Reference dependencies and transactional materialization protect documents during cleanup. Legacy or unsuitable documents remain readable and unchanged. Postings, acoustic data and recognition are unchanged. |

Before upgrading an existing database, startup creates a consistent SQLite backup beside it named `<database>.pre-v<old-version>-<timestamp>.bak` and logs its path. The backup includes committed WAL data, is private to the file owner and is not automatically deleted. Allow space for this full backup, the replacement tables and the migration WAL. The schema 8 landmark index also requires substantial additional disk space, including temporary space during construction; its size depends on the collection. Large collections can take time to upgrade; do not start a second server process. All migration steps and version changes commit together. A failed migration rolls back and stops startup with an error instead of resetting the collection. Invalid hashes, orphaned landmarks, unknown layouts and newer unsupported schema versions are refused rather than discarded or guessed.

The compact tables use fewer active pages, but SQLite reuses freed pages rather than automatically shrinking the file. Optional file compaction with SQLite `VACUUM` should be scheduled separately while the service is stopped, after a backup and with enough temporary disk space. Startup does not run `VACUUM`.

For a downgrade, stop the service and restore the pre-upgrade backup using SQLite's backup tooling before starting the older executable. Do not run old code against the compact schema or copy over a database while its WAL/SHM files are still in use. A restore loses uploads accepted after that backup; retain the upgraded database separately if those later uploads need recovery.

If a schema 16 reference/hash block is damaged, recognition continues unchanged, but deleting that reference fails with a `ReverseIndexError` without deleting anything, and housekeeping defers the affected pair. With the service stopped and a backup taken, `rebuild_reference_blocks` from `fingerprint_server.core.database.sqlite.reverse_index` rebuilds and verifies all blocks from the postings inside one transaction; alternatively restore a backup.

Stop all API, worker and administration processes before upgrading; PostgreSQL needs a separately verified backup. Startup migrates PostgreSQL row formats 1 and 3 to 5 and postings formats 2 and 4 to 6, preserving the landmark layout. Do not run older binaries against the upgraded database. `migration_info.sqlite_schema_version` records importer provenance, not the runtime's schema version. A storage-only change does not bump the API. An incompatible API change needs a new route version and coordinated producer support. A new acoustic format needs an explicit `format_id`, receiver support before producers enable it, and a compatibility decision; a DB migration never relabels old fingerprints.
