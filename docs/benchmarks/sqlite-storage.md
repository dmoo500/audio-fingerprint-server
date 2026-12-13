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

### Exploratory work (not deployed)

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

The earlier migration's pair fingerprint could miss a permutation of associations. It was replaced with an exact posting-to-reverse comparison and exact block verification; the 2,035-second timing does not measure that corrected implementation. The independent full-data comparison confirms that particular migrated copy was correct, not that the earlier check could detect every error.

| Additional isolated check | Result and limitation |
| --- | --- |
| Add/merge outliers | 24 repeated pairs each: maximum schema-16 overhead was 32.68 ms for addition and 26.43 ms for merge. |
| Pair collection memory | On 110,194 synthetic SQLite rows, streaming rows into the deduplication set reduced traced peak Python allocations from 29.3 MB to 16.1 MB; at the one-million-fingerprint limit, 262.0 MB fell to 141.5 MB. Single-run pair-collection times were 137 → 125 ms and 1,746 → 1,554 ms respectively. This excludes SQLite's own memory and is not an end-to-end publication benchmark. |
| Full-size publishing and concurrent recognition | Three references with 80,322–110,194 fingerprints retained identical candidate streams and rankings; readers saw consistent before/after states. A six-pair repeat for one reference included a 242 ms slower run, with several seconds of I/O variation; a per-operation 100 ms limit is **not proven**. |
| Backup and recovery | The automatic backup and a deliberately failed upgrade took 72 seconds; rollback stayed on schema 13. The 30,503,456,768-byte backup passed `quick_check`, and SQLite backup-API restore took 44 seconds. Source, backup and restore matched from byte 100 onward and had identical schemas. |

## Deployed SQLite storage snapshots

The charts show **occupied SQLite pages**, all stored references (including unpublished ones), and landmarks. Each series has its own vertical scale; points are equally spaced and are not a time axis. Dashed vertical lines mark schema changes between observations, not their exact time. Hollow markers indicate an estimated size or a file-size-only point, not measured occupied pages.

![SQLite DB Growth snapshots 1–10: occupied space, stored references, and stored landmarks](../sqlite-db-growth.svg)

![SQLite DB Growth snapshots 11–20: occupied space, stored references, and stored landmarks](../sqlite-db-growth-11-20.svg)

The before/after panels use the separate tests in the schema table. Schema 13 compares the same deployed collection offline; schema 16 compares production snapshots before migration and just after startup, with matching reference and landmark counts but possible background metadata writes. Ordinary growth between other snapshots must not be attributed to an upgrade.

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
