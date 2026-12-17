# Architecture and data flow

[Home](../README.md) · [Documentation](README.md)

## How it works

There are two separate paths: contributors build the reference collection by submitting fingerprints; listeners query that collection with a short microphone capture. Recognition does **not** add the microphone recording to the collection or learn an unknown song. The server does not crawl a music catalogue or fetch reference audio itself.

### 1. Read reference audio and submit fingerprints

Reference extraction happens on the producer side, not in this server. The compatible MA analysis integration must be installed and sharing enabled; this project does not install that integration into MA.

```mermaid
flowchart TD
    A["Compatible producer: local reference analysis in MA"] --> B["Shared fingerprint library: decode PCM and resample to 44.1 kHz mono"]
    B --> C["Process the whole track in overlapping hop-aligned windows of at most 30 seconds"]
    C --> D["Spectrogram peaks: hash frequency pairs and keep absolute FFT-hop offsets"]
    D --> E["JSON: format, windows, fingerprints and allowlisted metadata"]
    E --> F["POST submissions: upload key and canonical document SHA-256"]
    F --> G["Server: authenticate, enforce limits and validate document and coverage"]
    G --> H["Commit submission: queue eligible work or retain pending_metadata"]
    H --> I["HTTP 202: accepted, not yet searchable"]
```

The shared `audio-fingerprint` library implements window sampling and landmark extraction. A landmark is a frequency-pair hash plus a time offset, not an audio file or a title-based identifier. New v2 windows cover the entire decoded track; their approximately ten-second overlap protects context at section boundaries. Old v1 references still have unsampled gaps. Existing private analyses are not automatically uploaded. Repeated identical documents reuse their submission ID; already processed ones return HTTP 200 instead of adding queue work.

### 2. Process the queue and publish a reference

```mermaid
flowchart TD
    A["Worker claims queued submission"] --> B["Validate document and supplied metadata"]
    B -->|Invalid| F["Failed"]
    B -->|Missing ISRC or required metadata| P["Pending metadata"]
    B -->|Complete| C{"Metadata checkers enabled?"}
    C -->|Yes| D["Check retained identity and configured sources"]
    D -->|Unconfirmed or unavailable| P
    D -->|Confirmed| E["Check retained reference and publish atomically"]
    C -->|No| E
    E -->|Retained metadata conflict| P
    E -->|Published| G["Searchable reference; submission processed"]
    P -->|Retry or manual check| A
```

The submission ID covers the **whole document**, including metadata. The reference ID covers the **acoustic content and coverage**, excluding metadata. Multiple submissions can therefore point to one reference, and a later duplicate does not overwrite its metadata. An exact acoustic duplicate can make an excluded reference searchable when its retained metadata matches, without deleting its landmarks or original submission. Compact and legacy encodings of the same canonical document share an ID. Different acoustic formats or sampled passages are not automatically merged into one song.

New uploads require a valid ISRC. Publication also requires title, artists, album and duration; stored submissions without an ISRC or required metadata stay pending. When verification is enabled, one configured checker must confirm the metadata; otherwise the offline completeness gate applies. Sources do not fill in or replace submitted metadata. The [verification flow and housekeeping policy](metadata.md#optional-metadata-enrichment) explain source fallbacks, retained-identity protection, retries and possible deletion. To correct metadata, submit a corrected document; its whole-document submission ID differs from the original.

Publishing is atomic: recognition cannot see a half-inserted reference. On worker startup, interrupted queued work retains its FIFO position and background classification without spending a completed recheck. An interrupted manual pending check returns to `pending_metadata`. An unexpected worker crash is reported and makes the health check fail rather than pretending ingestion still works. SQLite runs API and worker together. PostgreSQL supports separate roles and [opt-in API replicas](operations/replicas.md) with shared request/concurrency budgets; ingestion ownership remains exclusive. PostgreSQL API startup never recovers another process's jobs. Multiple workers are always rejected.

### 3. Recognize a microphone capture

```mermaid
flowchart TD
    A["Browser: microphone permission"] --> B["Capture ten seconds of mono PCM in memory"]
    B --> C["Stop microphone tracks; encode little-endian float32 PCM"]
    C --> D["Recognition app forwards PCM with server-side credentials"]
    D --> E["Server: authenticate, enforce limits, decode PCM and resample"]
    E --> F["Shared library: extract query landmarks in memory"]
    F --> G["SQLite or PostgreSQL: join query hashes to indexed reference landmarks"]
    G --> H["Group votes by reference and consistent time-offset difference"]
    H --> I["Rank candidates; check match count, fraction, time span and separation"]
    I --> J["matched with reference metadata, no_match or ambiguous"]
    J --> K["Browser displays result; no capture or query is persisted"]
```

For each matching hash, the matcher subtracts the query offset from the reference offset. Many distinct landmarks agreeing on that difference support the same alignment within a track. The server performs this database lookup and ranking; the shared library only supplies the acoustic extraction. Weak or insufficiently separated candidates do not produce a match. Invalid input, overload and excessive candidate counts return explicit HTTP errors, not `no_match`.

The candidate lookup streams and groups up to 1,000,000 matching landmark rows per request. This budget counts rows, not songs. If the limit is exceeded, the server rejects the request rather than returning a partial ranking; common hashes are not discarded, so competing recordings still contribute to ambiguity decisions.

Only indexed passages can contribute matching landmarks. Metadata verification does not add fingerprints and cannot make an unindexed song recognizable.

The optional [public recognition app](operations/recognition.md) places a separate web backend in front of this same recognition path. Visitors record in the browser, but the web backend supplies its own read-only credentials; no API key reaches the browser. It exposes only song title, artists, album and a cached count of searchable recordings. Landmark extraction remains in the fingerprint API.

## Database tables

This is a recognition index with a durable ingestion queue, not a full music-library database. It does not maintain separate artist, album, user, audio-file or recognition history tables. Much of the structured input is retained as JSON:

| Persistent table | Contents | Purpose |
| --- | --- | --- |
| `submissions` | Legacy or compact JSON, queue state, attempts, retry time, error, published reference ID, FIFO admission time and background-check lifecycle | Durable processing, duplicate upload handling, bounded background admission and status; JSON includes analysis windows and supplied metadata |
| `reference_tracks` | Internal integer ID, public acoustic reference key, metadata JSON, creation time, publication readiness, verification version and optional verified recording key | Retained acoustic variants; verified recording keys group logical recordings without merging their fingerprints |
| `landmark_hashes` (SQLite) | Each distinct ten-byte hash and its internal integer ID | Shared lossless hash dictionary |
| `landmark_posting_blocks` (SQLite) | Checksummed blocks of reference IDs and offsets by hash | Compact searchable postings |
| `landmark_postings` (SQLite) | Hash ID, internal reference ID and absolute offset in FFT hops | Durable write buffer before block compaction |
| `landmark_reference_blocks` (SQLite) | Per reference, the sorted distinct hash IDs in checksummed, delta-coded blocks of up to 384 IDs | Find all postings for a reference without repeating each offset; not used by recognition |
| `landmarks` (PostgreSQL) | Ten-byte hash, internal reference ID and offset | Searchable index in the row layout; SQLite exposes a read-only view of blocks and buffer |
| `submission_metadata` (SQLite) | Derived, searchable submission fields | Admin filtering and sorting without restoring full documents |
| `submission_document_references` (SQLite) | A dictionary-backed document's internal reference dependency | Keep borrowed hash IDs valid until the document is deleted or made self-contained |
| `enrichment_cache` | Versioned endpoint and identifier key, lookup result JSON and expiry | Cache metadata lookup results; normally empty when enrichment is disabled |
| `service_state` | Configuration transition markers | Keep enable and disable transitions durable and idempotent |

```mermaid
erDiagram
    reference_tracks ||--o{ landmark_postings : "buffered postings"
    reference_tracks ||--o{ landmark_reference_blocks : "reverse index"
    landmark_hashes ||--o{ landmark_postings : "buffered postings"
    landmark_hashes ||--o{ landmark_posting_blocks : "compacted postings"
    reference_tracks |o--o{ submissions : "logically linked after processing"
    submissions {
        TEXT id PK
        TEXT document
        INTEGER state
        TEXT state_raw
        TEXT reference_id
        REAL enqueued_at
        INTEGER background_kind
        INTEGER pending_rechecks
        REAL pending_due_at
        INTEGER pending_check
    }
    reference_tracks {
        INTEGER id PK
        TEXT reference_key UK
        TEXT metadata
        TEXT recording_key
    }
    landmark_hashes {
        INTEGER id PK
        BLOB hash UK
    }
    landmark_postings {
        INTEGER hash_id PK, FK
        INTEGER reference_id PK, FK
        INTEGER offset PK
    }
    landmark_posting_blocks {
        INTEGER hash_id PK, FK
        INTEGER part PK
        BLOB payload
    }
    landmark_reference_blocks {
        INTEGER reference_id PK, FK
        INTEGER part PK
        BLOB payload
    }
    enrichment_cache {
        TEXT isrc PK
        TEXT document
        REAL expires_at
    }
    service_state {
        TEXT key PK
        TEXT value
    }
```

SQLite schema 17 stores new postings in the row buffer and gradually compacts them into checksummed blocks of up to 256 postings per hash. Recognition and deletion read both; the read-only `landmarks` view reconstructs their rows but cannot validate block checksums. The separate reverse index stores each reference's distinct hash IDs in checksummed blocks of up to 384 IDs. Damaged or inconsistent reverse blocks stop deletion rather than silently removing data. See the [migration guide](operations/database-migration.md) for compaction and recovery details.

Schema 18 additionally stores eligible submission documents using dictionary IDs and their complete original offset deltas. A checksum covers the original JSON, not just its compressed representation. Reference deletion first makes dependent documents self-contained within the deletion transaction. The configurable, bounded hash cache accelerates reconstruction but is not a source of truth: misses use SQLite, and dictionary deletions or changes invalidate cached generations. No recognition hashes, offsets or time ranges are removed.

PostgreSQL's default row layout has a reference foreign key and hash-first primary key; an optional experimental layout stores bounded posting arrays. Both backends retain complete ten-byte hashes. The submission link uses the public acoustic key rather than the internal integer ID. PostgreSQL uses bigint reference IDs and an explicit `queue_order` instead of SQLite's rowid FIFO tie-breaker. Its `migration_info` records format and import provenance; transient ownership and heartbeat values use `service_state`.

Recognition creates a connection-local temporary `query` table; it disappears when the connection closes. Both backends use the same ranking, coverage and identifier-resolution decisions. Coverage is derived from submitted windows and duration. SQLite WAL/SHM files are database support files, not tables. Count references and decoded landmarks separately; a table count does not describe the collection.
