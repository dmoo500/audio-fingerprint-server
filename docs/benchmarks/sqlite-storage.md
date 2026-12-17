# SQLite storage benchmarks

[Home](../../README.md) · [Documentation](../README.md) · [Benchmark overview](../benchmarks.md)

These are historical measurements, not a capacity forecast. Results depend on the collection, schema and measurement method. **Do not compare percentages across rows:** each test covers a different dataset or part of the database.

## Schema changes and measured impact

| Schema | Change | Measured before → after | Scope |
| --- | --- | --- | --- |
| 0 | Original unversioned database | Not measured | Baseline |
| 1 | Publication gate | Not measured | No isolated comparison |
| 2 | Binary hashes and integer reference IDs | 16.23 → 3.54 MiB (−78%) | Synthetic 71,954-landmark SQLite fixture |
| 3 | Compact canonical submission documents | Not measured | No isolated comparison |
| 4 | Verification versions and service state | Not measured | No isolated comparison |
| 5 | Pending-check counters and deadlines | Not measured | No isolated comparison |
| 6 | Queue order and background-work classification | Not measured | No isolated comparison |
| 7 | Logical-recording keys | Not measured | No isolated comparison |
| 8 | Landmark reference index | Not measured | Adds an index; no isolated size comparison |
| 9 | Submission metadata projection | Not measured | No isolated comparison |
| 10 | Compact submission states and common errors | Not measured | No isolated comparison |
| 11 | Shared hash dictionary and integer postings | 10,452.71 → 7,671.54 MiB (−26.6%) | Offline landmark tables and indexes |
| 12 | Background document compression | 387.00 → 288.46 MiB (−25.46%) | Offline 400-document original bytes → zlib bytes plus projections |
| 13 | Deduplicated reference-to-hash index | 26,089.98 → 23,654.91 MiB (−9.33%) | Same deployed collection, pre-upgrade backup and offline post-upgrade snapshot |
| 14 | Checksummed Zstandard documents | 57.60 → 51.67 MiB (−10.29%) | Offline SQLite database with 80 documents |
| 15 | Verification compatibility guard | Not measured | No change to existing verification decisions; no isolated size comparison |
| 16 | Compressed reverse index | 24,947,208,192 → 19,000,152,064 occupied bytes (−23.84%) | Isolated schema-13 backup clone, not a production before/after comparison |
| 17 | Posting blocks with a write buffer; recheck documents with stronger compression | 18,473.52 → 11,002.93 MiB (−40.44%) | Same deployed collection, stopped before and after migration; background recompression not included |
| 18 | Dictionary-backed lossless documents with a bounded RAM cache | 12,217.41 → 8,095.28 MiB (−33.74%) | Same stopped production collection, migrated locally and checksum-verified after upload; no `VACUUM` |

Schema 2 retains public reference keys, hashes and offsets. Schemas 11 and 13 retain all hashes, reference links and offsets: neither removes fingerprints nor merges recordings. Schema 12 and 14 document compression is lossless and happens gradually in the background. See the [migration guide](../operations/database-migration.md) before upgrading.

### Additional test details

| Test | Result | Limits |
| --- | --- | --- |
| Schema 2 production snapshot | 4,502.23 MiB file; 893.57 MiB occupied and 3,608.66 MiB reusable; 274 references | Not a controlled before/after comparison; no `VACUUM` |
| Schema 11 dictionary prototype | 236,051,356 landmarks and 16,885,292 distinct hashes; vacuumed before measuring | Only landmark tables and indexes, not the whole DB; savings depend on hash reuse |
| Schema 11 candidate retrieval | Median 448 → 424 ms across 48 windows; candidate rows matched | Local SQLite retrieval only, not a full recognition request |
| Later reference-map lookup test | Median ratio 0.718 (about 28% faster); range 0.638–1.009; rankings matched | Ten three-second windows, three runs each; includes map loading and ranking but excludes extraction, networking and query preparation |
| Schema 13 offline conversion trial | 23.12 → 21.17 GiB occupied (−8.44%); checks passed | Separate backup; file temporarily grew to 28.41 GiB, with 7.24 GiB reusable and a WAL peak of about 5.33 GiB |
| Schema 14 compressed documents | 10.02% fewer compressed bytes across 160 documents; median restoration 2.32 → 2.41 ms | Offline zlib versus Zstandard sample; not whole-DB savings |
| Schema 14 SQLite reads | 1.14 → 1.19 seconds for three in-memory read passes | Same 160-document sample; not production latency |
| Schema 14 SQLite rewrite | 60,399,616 → 54,181,888 occupied bytes; all 80 original documents verified | Small isolated database; shown in the second chart |

The local timing tests ran on a shared machine and are not performance guarantees. An earlier synthetic baseline with 36 MB JSON and one million landmarks occupied about 238.3 MiB; it was not a production before/after measurement.

### Historical exploratory work

These are measurements of individual prototypes. Later schemas implement some related ideas; the prototype results are not measurements of the deployed implementation.

| Candidate | Isolated result | Remaining work |
| --- | --- | --- |
| Delta-encoded landmark blocks of up to 256 postings | Seven samples of 20,000 hash IDs each used 41.0–41.6% fewer occupied pages across the dictionary, postings and identical reverse table. Samples contained roughly 497,000–536,000 postings. | Historical data, in-memory SQLite and `VACUUM`; not whole-DB savings. Concurrent work, migration and end-to-end recognition remain untested. |
| Block updates | In two in-memory trials inserting three offsets for each of 3,000 existing hashes took 76–77 ms with blocks versus 13 ms with rows; deleting those newly added offsets took 76–77 ms versus 6–7 ms. | Illustrative prototype, not production throughput; only the appended-reference case was tested. |
| Posting blocks: delete an existing reference | In two sampled subsets, deleting one existing reference with 189–195 affected hashes took 0.52–0.81 ms for rows and 35–40 ms for 256-entry blocks. Remaining postings and dictionary membership were correct; postings were restored after rollback. | The prototype scans and decodes each affected hash's blocks; each trial selected the reference with the most sampled hashes. Not a complete-reference or production deletion timing. |
| Posting blocks: candidate retrieval and ranking | Six historical three-second landmark windows, each run three times, produced identical candidate streams and rankings. Instrumented median times were 1,460 ms for rows and 1,050 ms for blocks. | In-memory, warm-cache comparison over 271,301–946,152 published candidates per window; timings include per-candidate checksums. No audio capture, extraction, network or end-to-end accuracy test. |
| Reverse-index blocks of up to 384 hash IDs | Two samples of 20 published references each used about 85.2% fewer occupied reverse-table pages with delta encoding and optional zlib; every hash ID round-tripped exactly. | Only the reverse table was measured, not total DB savings. Larger blocks sometimes wasted substantially more SQLite page space. |
| Reverse-index blocks on the latest downloaded backup | For 60 sampled references and 3,536,296 reverse links, occupied reverse-table pages fell from 40,931,328 bytes with rows to 6,139,904 bytes with 384-entry delta/zlib blocks; all links round-tripped. Median reverse reads were 15.39 versus 8.48 ms, and staging links for deletion was 8.50 versus 36.87 ms. | Schema 13 snapshot, isolated in-memory test; timings exclude actual deletion, WAL and concurrency. The reduction applies to the sampled reverse table, not the whole database. |
| Full schema 13 → 16 migration | Occupied SQLite pages fell from 24,947,208,192 to 19,000,152,064 bytes: 5,947,056,128 bytes (5.54 GiB; 23.84%). The migration took 2,035 seconds with the earlier validation implementation. | Isolated copy of the downloaded backup, not deployed. `quick_check` passed; all dictionary rows, postings and decoded reverse pairs had matching SHA-256 checksums, and other tables matched row-for-row. The database file did not shrink without a separate `VACUUM`. |
| Corrected exact migration | The same backup migrated in 2,779 seconds; occupied pages were again 19,000,152,064 bytes. All 523,360,180 converted reverse pairs were checked exactly. | A separate isolated copy on a shared machine, including concurrent tests. `quick_check` passed; all dictionary rows, postings and decoded reverse pairs matched the source SHA-256 checksums, and other tables matched row-for-row. Three recognition samples had identical candidate streams and rankings. Not a deployment-time guarantee. |
| Reverse-index operations | Median insertion for 20 sampled references was 7.40 ms for rows, 17.21 ms for raw blocks and 21.55 ms for zlib blocks. In a separate test, deleting one reference took 309 ms versus 342 ms with zlib blocks; remaining postings and hashes and rollback were exact. | In-memory prototypes. Insert timings cover only the reverse index; the deletion subset included 56,778 hashes and 29.9 million postings, but only one reference's reverse entries. No WAL, concurrent access or migration test. |
| Reference publication baseline | Nine committed `Store.finish` calls took 36.52–54.90 seconds, median 45.73 seconds, on an isolated copy of the latest downloaded backup. The three historical documents contained 80,322–110,194 fingerprints; 5% of hash values were deterministically replaced to exercise new dictionary entries. | Shared machine, schema 13 data and schema 15 row-index code, including SQLite commit but excluding extraction and metadata lookup. Times for the same document varied by seconds, so these runs alone cannot resolve a 100 ms difference. |
| Zstandard level 6 instead of 3 | Across 120 historical documents, compressed document bytes fell by 1.96%; median compression rose from 1.92 to 4.56 ms. | Not a measurement of total SQLite savings or a production performance guarantee. |
| Posting blocks on the latest backup | Three random samples of 20,000 hash IDs each contained 494,076–536,493 postings. With blocks of up to 256 postings, the isolated posting table used 1,904,640–2,027,520 bytes versus 7,192,576–7,802,880 bytes for rows; all sampled posting lists round-tripped. | Pre-schema-16 backup, vacuumed in-memory tables without block integrity checks. Only the posting table is compared: the current schema-16 reverse index is already compressed and is not included in this saving. Not a whole-DB measurement or end-to-end performance test. |
| Posting blocks with a row-based write buffer | Three held-out reference samples, each covering 12,000 hashes, used 17.4–22.7 MB for compacted blocks versus 81.4–107.4 MB for the same base posting rows. Adding the held-out postings took 12.9–18.3 ms into the empty buffer, 45.1–53.0 ms into the row table, or 980–1,066 ms by rewriting blocks directly. All sampled lists and rollbacks matched; merging the buffer took 1.18–1.26 seconds. | Latest pre-schema-16 backup, in-memory SQLite, partial references, no WAL, concurrency, integrity checks or real background scheduling. Selecting hashes from a reference favors frequently occurring hashes; the storage ratio is not representative of the whole DB. Merge timing is one uninterrupted transaction, not a bounded concurrent implementation. |
| Buffered posting-block recognition | Six historical three-second windows, each run three times, produced identical candidate streams and rankings for rows, blocks, and blocks plus a write buffer. In a paired repeat, median instrumented times were 913, 748 and 769 ms respectively; the buffered version was 113–234 ms faster in all 18 pairs. Each window produced 425,458–572,764 published candidates. | Latest pre-schema-16 backup, warm in-memory tables; 4,746 of 3,052,495 sampled postings were buffered. No audio capture, extraction, network, competing writes or end-to-end accuracy test; this does not prove a per-operation latency bound. |
| Reconstructing documents from postings | Eight processed submissions reconstructed byte-for-byte; their compressed document blobs totaled 5,032,732 bytes versus 2,885 bytes for compressed document skeletons. Direct or batched reconstruction took median 8.43 or 8.27 seconds versus 2.37 ms to restore the existing blob. | Latest pre-schema-16 backup, 256 MiB SQLite cache, single local runs. The skeleton bytes exclude database and lookup costs; eight documents do not prove all submissions can be reconstructed or that references can safely be removed. No schema-16 or end-to-end API timing. |
| Level-6 recompression of optimized documents | All 9,179 optimized documents in the latest backup round-tripped exactly. Keeping the original when smaller reduced compressed blobs from 6,244,531,624 to 6,114,205,130 bytes (−130,326,494 bytes; 2.087%); 8,995 blobs became smaller. | Blob bytes, not measured production SQLite pages or file savings. The 187 unoptimized documents were excluded. In a separate 240-document sample, median compression was 2.06 ms at level 3 versus 4.55 ms at level 6; results include no live contention. |
| Full SQLite level-6 rewrite | On a schema-15 backup clone, occupied pages fell from 24,474,820,608 to 24,349,294,592 bytes (−125,526,016 bytes; 119.71 MiB; 0.513%). All 9,366 retained documents, including 187 unoptimized ones, matched the source byte-for-byte. The main file stayed at 24,476,315,648 bytes. Median write transaction was 1.58 ms, p95 9.79 ms and maximum 967.45 ms. | The 8,995 smaller blobs were rewritten in separate transactions; the original was kept otherwise. No `VACUUM`; freed pages are reusable, not returned to the OS. The full rewrite used a persistent connection, unlike the service. This does not measure schema-16 or production savings, and the maximum's cause was not established. |
| Level-6 contention | With five documents per level at five-second intervals, median recognition was 744.6 ms without compression, 745.2 ms with level 3 and 747.2 ms with level 6. A level-3 run spent up to 1,295.7 ms acquiring the write transaction. Under continuous compression of 512 documents per level, median recognition rose from 755.6 ms idle to 1,250.8 ms with level 3 and 1,140.9 ms with level 6. Recognition rankings stayed identical; candidate streams matched before and after each experiment. | Isolated schema-16 clone on a shared machine, one recognition window and synthetic submissions through `Store`, without HTTP, extraction or external services. Level 3 matched the production encoder on 24 documents; level 6 was a prototype using the same frame format. The existing background worker was exercised on unoptimized documents, not a new reoptimization implementation. Continuous compression is an artificial stress test, not the normal five-second schedule; timings varied, cohorts were small and not simultaneous, and an additional latency below 100 ms is not proven. `Store.finish` and real API requests were not measured. |
| Level-6 interruption and recovery | On the rewritten clone, killing a writer after an uncommitted update rolled it back; killing it after commit preserved the update. A deliberately damaged compressed frame was rejected, and the full database passed `quick_check`. | A single selected document and low-level SQLite rewrite were tested, including WAL frames before interruption. This does not prove recovery for an unimplemented reoptimization worker or migration, power loss, or other storage failures. |
| Document-only schema 17 upgrade rehearsal | Before posting-block conversion was added, an isolated full-size schema-16 clone upgraded in 260.58 seconds, including the foreign-key check. Twenty marked documents were scheduled for rechecking and remained byte-identical after the upgrade; three were reprocessed, and one recognition result matched before and after. | This timing excludes posting-block migration. The clone was based on an older backup and contained synthetic test submissions. Automatic backup was disabled only for this disposable copy. This does not verify all documents or establish production downtime or recognition performance. |
| Posting-block subset migration | An isolated sample of 20,000 hash IDs and 524,775 postings migrated in 0.96 seconds. All sampled postings and recognition rankings matched; block pages used 2,392,064 bytes. Median recognition across three runs was 10.82 ms before and 10.94 ms after. | This is a small, warm-cache sample, not a full database or end-to-end performance test. |
| Full posting-block migration | On an isolated schema-16 backup clone, occupied pages fell from 19,000,152,064 to 11,768,700,928 bytes (−6.73 GiB; −38.06%). All 609,705,356 postings matched the source exactly, as did the reference blocks, references, hashes and 9,116 submission rows apart from the expected optimization flag. Three recognition windows matched and `quick_check` passed. | Migration took 1,728.83 seconds without an automatic backup; the independent comparison and checks took additional time. The later-added pre-conversion foreign-key check is not included in that timing. No `VACUUM` was run and the file did not shrink. This is not a production downtime or saving guarantee. |
| Paired publication and compaction | On separate schema-16 and schema-17 copies of that subset, three synthetic 40,000-posting publications took median 181.74 and 131.69 ms respectively. Compacting the resulting buffer took 137 transactions and 2.33 seconds in total; median transaction was 11.81 ms and maximum 80.01 ms. | Before the soft per-batch time budget was added; shared machine during other tests, small historical subset and synthetic references. The 80 ms maximum is not a bound for larger or more popular hashes. Does not include HTTP, extraction or external metadata lookup. |
| Paired subset recognition | Five synthetic 200-hash queries on the paired subset copies produced identical rankings. Across three runs per query, median matching was 21.89 ms for schema 16 and 19.63 ms for compacted schema 17. | Warm, small historical subset with synthetic additions; no live capture, HTTP or concurrent compaction. Not a full-collection or end-to-end latency guarantee. |
| Subset recognition during compaction | On a separate schema-17 copy with 40,000 new buffered postings, median recognition was 19.39 ms over 15 idle runs and 55.64 ms over 42 runs overlapping 79 compaction batches; maxima were 37.31 and 84.13 ms. Rankings matched throughout. | Before the soft per-batch time budget was added. One synthetic 200-hash query, small warm subset, shared machine, no HTTP or extraction. Runs were not paired; this does not establish a maximum added latency. |
| Time-budgeted compaction contention | Repeating the subset test with the 20 ms soft batch budget gave median recognition of 19.39 ms idle and 56.88 ms during compaction; maxima were 38.43 and 104.93 ms across 15 and 47 runs. All rankings matched. | One synthetic query on a shared machine, with 123 overlapping compaction batches. The budget is checked between hashes, not during SQLite commit, and this result does not establish a maximum added latency or cover full-collection contention. |
| Full-collection matching | Three historical three-second windows containing 936–1,044 landmarks produced identical rankings on isolated schema-16 and schema-17 copies. Across three paired runs per window, median matching was 670.51 and 631.16 ms; maxima were 1,809.02 and 1,803.45 ms. | Ran while the independent full-data comparison was reading the copies, on a shared machine; 5% of the sample hashes were replaced deterministically. Matching only, without audio extraction, HTTP or concurrent compaction. These timings do not prove a maximum added latency. |
| Full-collection reference publication | On disposable APFS clones of the same schema-16 and schema-17 collections, three paired `Store.finish` calls for 80,322–110,194 landmarks took median 47.13 and 6.55 seconds respectively. | Shared machine while the full comparison was running; the schema-17 postings entered an initially empty row buffer and later compaction is excluded. Synthetic reference metadata and 5% replaced hashes; no HTTP, extraction or external lookup. This is not a production throughput guarantee. |
| Full-collection matching with a populated buffer | After those three publications, the same three historical windows again produced identical rankings. Median matching was 698.15 ms for schema 16 and 796.53 ms for schema 17; maxima were 2,122.63 and 2,007.55 ms. | Three paired runs per window, shared machine with the full comparison running, no concurrent compaction, HTTP or audio extraction. These variable timings do not establish an added-latency limit. |

The earlier migration's pair fingerprint could miss a permutation of associations. It was replaced with an exact posting-to-reverse comparison and exact block verification; the 2,035-second timing does not measure that corrected implementation. The independent full-data comparison confirms that particular migrated copy was correct, not that the earlier check could detect every error.

| Additional isolated check | Result and limitation |
| --- | --- |
| Add/merge outliers | 24 repeated pairs each: maximum schema-16 overhead was 32.68 ms for addition and 26.43 ms for merge. |
| Pair collection memory | On 110,194 synthetic SQLite rows, streaming rows into the deduplication set reduced traced peak Python allocations from 29.3 MB to 16.1 MB; at the one-million-fingerprint limit, 262.0 MB fell to 141.5 MB. Single-run pair-collection times were 137 → 125 ms and 1,746 → 1,554 ms respectively. This excludes SQLite's own memory and is not an end-to-end publication benchmark. |
| Full-size publishing and concurrent recognition | Three references with 80,322–110,194 fingerprints retained identical candidate streams and rankings; readers saw consistent before/after states. A six-pair repeat for one reference included a 242 ms slower run, with several seconds of I/O variation; a per-operation 100 ms limit is **not proven**. |
| Backup and recovery | The automatic backup and a deliberately failed upgrade took 72 seconds; rollback stayed on schema 13. The 30,503,456,768-byte backup passed `quick_check`, and SQLite backup-API restore took 44 seconds. Source, backup and restore matched from byte 100 onward and had identical schemas. |

## Full schema 18 rehearsal

On 2026-12-16, a private copy of the 2026-12-14 schema-17 backup was migrated offline. It contained 9,455 references, 9,562 submission documents and 24,295,232 dictionary hashes. All 9,430 linked documents were converted; the other 132 retained self-contained storage. No hashes, offsets or time ranges were removed.

| Measurement | Result |
| --- | --- |
| Occupied SQLite pages | 11,868,819,456 → 7,752,605,696 bytes: 3.83 GiB saved (34.68%) |
| Stored document payload | 6,522,653,971 → 2,405,964,131 bytes: 63.11% smaller |
| Physical main file | Unchanged at 11,904,507,904 bytes; no `VACUUM` |
| Offline migration | 3,802.47 seconds (about 63.4 minutes), excluding the independent post-migration comparison |
| Final-runtime cache | 267,247,563 retained bytes (254.87 MiB) within the configured 256 MiB budget; initial load 14.34 seconds |
| Cached document restoration | Median 6.29 ms, p95 10.53 ms, maximum 193.97 ms across all 9,430 converted documents |
| Previous self-contained restoration | Median 2.30 ms for those same documents |
| SQL fallback without the cache | Median 629.59 ms across 18 evenly spaced converted documents |

Every restored document matched the original JSON byte-for-byte, including a second full pass using the final runtime decoder and schema validator. All non-storage submission fields, pre-existing service-state values and the other original tables matched; this included all 24,295,232 dictionary rows, 1,475,104 reverse-index blocks, 25,266,082 posting blocks and 5,212,436 buffered postings. SQLite `integrity_check` and `foreign_key_check` passed, and the original backup's file checksum was unchanged.

Twelve approximately three-second landmark queries derived from stored documents produced identical recognition results before and after migration; all twelve returned matches, with no empty results or candidate-limit failures. These are stored-landmark checks, not microphone recordings or an end-to-end accuracy evaluation.

Timings are local shared-machine observations, not production latency or downtime guarantees. The retained cache budget excludes temporary decoding arrays, SQLite caches and other process memory. Disabling it or missing its cached ID range requires slower SQL lookups; dictionary invalidation can require another cache load. Freed database pages remain reusable inside the unchanged main file. No production service or growth snapshot was changed; a later rollout still requires measured growth points immediately before and after migration.

### Production rollout on 2026-12-16

All collection accessors were stopped before checkpointing and backing up the production database. The verified backup was downloaded, a separate copy migrated locally, and the migrated file uploaded with a matching SHA-256 checksum before atomic replacement and service activation. Both local database files were retained.

| Measurement | Result |
| --- | --- |
| Same production collection | 10,136 references, 10,541 documents and 702,336,776 landmarks before and after |
| Occupied SQLite pages | 12,810,883,072 → 8,488,513,536 bytes: 4.03 GiB saved (33.74%) |
| Stored document payload | 7,083,399,949 → 2,760,553,621 bytes (61.03% smaller) |
| Local migration | 4,130.14 seconds (68.8 minutes), excluding transfers and independent post-migration verification |
| Production cache configuration | 512 MiB ceiling; current dictionary retained 273,149,382 bytes (260.50 MiB) |
| Local cached restoration | Median 6.20 ms and p95 10.12 ms across 10,149 converted documents; cache load 12.07 seconds |
| Physical main file | Unchanged at 13,028,265,984 bytes; no `VACUUM` |

All 10,541 original documents were byte-identical, all pre-existing tables and service-state values matched, and SQLite integrity and foreign-key checks passed. Twelve stored-landmark recognition queries returned identical matches with no empty results or candidate-limit failures. After activation, core health and authenticated API access, the landmark endpoint, admin login/overview/logout, recognition assets and twelve consecutive gateway health requests passed. These checks do not measure microphone accuracy or production recognition latency. Growth points 20 and 21 record the stopped before/after collection, not later background activity; local migration timings are not downtime guarantees.

## Deployed SQLite storage snapshots

The charts show **occupied SQLite pages**, all stored references (including unpublished ones), and landmarks. Each series has its own vertical scale, shared across all SQLite chart groups so equal values have equal heights. Points are equally spaced and are not a time axis. Dashed vertical lines mark schema changes between observations, not their exact time. Hollow markers indicate an estimated size or a file-size-only point, not measured occupied pages.

When a schema change falls at a chart-group boundary, the next chart repeats the preceding measured snapshot for comparison without renumbering or recording another measurement. The 21–30 chart therefore starts with snapshot 20 (schema 17), followed by snapshot 21 (schema 18).

![SQLite DB Growth snapshots 1–10: occupied space, stored references, and stored landmarks](../sqlite-db-growth.svg)

![SQLite DB Growth snapshots 11–20: occupied space, stored references, and stored landmarks](../sqlite-db-growth-11-20.svg)

![SQLite DB Growth snapshots 21–30: occupied space, stored references, and stored landmarks](../sqlite-db-growth-21-30.svg)

The before/after panels use the separate tests in the schema table. Schema 13 compares the same deployed collection offline; schema 16 compares production snapshots before migration and just after startup, with matching reference and landmark counts but possible background metadata writes. Schemas 17 and 18 compare the same stopped production collection before and after migration; schema 18 was migrated locally and checksum-verified after upload. Ordinary growth between other snapshots must not be attributed to an upgrade.

### Reading the snapshots

Exact values and provenance for every point are in [`database-growth.json`](../database-growth.json) and the chart tooltips. The `M` labels round landmarks to two decimal places. Page and item counts for live points 6, 8–10, 14–15 and 17 share a read transaction; file and WAL sizes were measured separately.

| Point | Context and caveats |
| --- | --- |
| 1–3 | Live schema 7; before the schema 8 reference index. Published references rose from 460 to 715; stored references were 575, 670 and 830. Verified recording identities were 426, 521 and 680; 32, 32 and 33 published references lacked one. |
| 4 | Schema 8 backup before PostgreSQL; 3,299.09 MiB occupied, not the 4.40 GiB file size. |
| 5 | Isolated SQLite return-export rehearsal, including synthetic test changes; 3,336.75 MiB **file size**, not measured occupied pages or a live export. |
| 6 | Live SQLite after the PostgreSQL return; 6,673.21 MiB occupied, 6,674.29 MiB main file. |
| 7 | Schema 11 consistent backup; 12,111.45 MiB occupied, 22,250.43 MiB file including 10,138.97 MiB reusable; 17,659,127 distinct hashes and 3,889 submissions. |
| 8 | Live schema 11; 22,250.43 MiB file, including 6,144.14 MiB reusable. |
| 9 | Live schema 11; 22,250.43 MiB file, including 174.05 MiB reusable; 1,535.43 MiB WAL. |
| 10 | Live schema 12; 23,734.63 MiB file, including 169.02 MiB reusable; 460.98 MiB WAL. Of 7,424 submissions, 870 were compressed. |
| 11–12 | Same collection before and after schema 13; point 12 is an offline staging snapshot before service startup, without `VACUUM`. |
| 13 | Stopped schema 13 immediately before schema 14 rollout; growth since point 12 reflects collection changes. |
| 14 | Schema 14 after background conversion and before `VACUUM`; all 9,179 retained documents optimized, with 5,840.55 MiB reusable. The collection changed since point 13, so its 541.70 MiB decrease is not an isolated compression saving. |
| 15 | Schema 15 after offline `VACUUM`; 21,211.57 MiB main file and 3.09 MiB WAL. The decrease from point 14 reflects the intervening `VACUUM`, not a measured schema 15 saving. |
| 16–17 | Schema 15 immediately before and schema 16 immediately after migration: occupied pages decreased by 5,007.95 MiB (21.46%); both snapshots contain 8,981 references and 625,819,718 landmarks. The latter was taken after startup, so other background metadata writes cannot be excluded. No `VACUUM` was run. |
| 18–19 | Stopped schema 16 before and schema 17 after migration: occupied pages decreased by 7,470.59 MiB (40.44%); both snapshots contain 9,121 references and 634,315,394 landmarks. The main file remained 24,278.48 MiB without `VACUUM`; document recompression had not started. |
| 20–21 | Stopped schema 17 before and locally migrated schema 18 after migration: occupied pages decreased by 4,122.13 MiB (33.74%); both snapshots contain 10,136 references and 702,336,776 landmarks. The uploaded file was checksum-verified before activation. Main file unchanged at 13,028,265,984 bytes; no WAL or `VACUUM`. |

The offline `VACUUM INTO` between points 14 and 15 reduced the main file from **29,090.36 to 21,211.55 MiB**. Both files passed `quick_check`; schemas, submission and reference data, submission projections and landmark counts were compared before activation. The original was later downloaded and verified locally before its server copy was removed to make room for the schema 16 backup.

### Estimated points

These points are illustrations, **not additional measurements or verified production savings**. They use the same reference and landmark counts as their associated real snapshot.

| Point | Estimate | Basis and assumptions |
| --- | --- | --- |
| 7E | About 3,200 MiB saved by schema 11; roughly 26% of point 7 or 21% of the reconstructed pre-upgrade size | Scales the prototype's old landmark storage and new postings by 265,109,078/236,051,356 landmarks, and its dictionary by 17,659,127/16,885,292 distinct hashes. Assumes comparable item sizes and unchanged non-landmark data. |
| 10B / 10E | About 1,900 MiB total schema 12 savings; roughly 1,700 MiB (7% of point 10) remaining | Scales the earlier 7,329.54 MiB submission table from 7,413 to 7,424 documents and applies the 400-document sample's 25.46% rate. Assumes the 870 already-compressed documents are representative; document sizes vary and the table contains other data. |

### Measurement and maintenance

| Term | Meaning |
| --- | --- |
| Occupied SQLite space | `(page_count - freelist_count) * page_size`; includes all database tables and indexes, excludes reusable pages and WAL. |
| Reusable pages | Free pages retained inside the main file for later writes; compression or migration does not automatically return them to the operating system. |
| Stored references | Acoustic references, including unpublished ones; not a count of unique songs. References without verified identities cannot safely be deduplicated into logical recordings. |

After every deployed schema upgrade, add a new measured point and provenance to [`database-growth.json`](../database-growth.json), even when the size has not changed, then run `python scripts/render_database_growth.py`. SQLite charts are grouped by tens; add a link above when a new group is created. Keep occupied pages separate from physical file size; the [PostgreSQL chart](postgresql-runtime.md#database-growth) uses a different size definition.
