# SQLite storage benchmarks

[Home](../../README.md) · [Documentation](../README.md) · [Benchmark overview](../benchmarks.md)

## Database storage

Schema 2 replaced hexadecimal TEXT hashes with ten-byte BLOBs, introduced internal integer reference IDs and used a `WITHOUT ROWID` landmark table. Public reference keys, acoustic hashes and offsets were preserved. The query-first indexed join avoided the full landmark scan seen in the initial compact-layout experiment.

Schema 11 stores each distinct ten-byte hash once and uses integer IDs in its postings and reference index. Previously, the same hash was stored with each landmark occurrence and repeated in the reference index. The shared dictionary replaces these repeated hashes with smaller integer IDs; it adds its own table and index, so the saving depends on how often hashes recur. All hashes, reference links and offsets are retained exactly: this does not remove fingerprints or merge recordings.

In the 2026-11-27 backup, 265,109,078 landmark occurrences share 17,659,127 distinct hashes, about 15 occurrences per hash on average. In a separate local prototype using a snapshot with 236,051,356 landmarks and 16,885,292 distinct hashes, the landmark tables and indexes occupied 10,960,461,824 bytes before and 8,044,195,840 bytes after (26.6% less). This is one collection, not a guaranteed saving. The prototype was vacuumed before its physical file size was measured; an automatic upgrade does not vacuum and therefore does not immediately shrink the file.

```mermaid
xychart-beta
    title "Landmark tables and indexes: local schema 11 prototype"
    x-axis ["Before schema 11", "Schema 11"]
    y-axis "Occupied GiB" 0 --> 12
    bar [10.21, 7.49]
```

A separate 15-minute local query benchmark compared 48 real landmark windows against both complete layouts. Median SQLite candidate retrieval was 448 ms before and 424 ms after; all candidate rows matched. This measured retrieval and reading, not the whole recognition request, and the shared machine and OS cache affected timings. It is not a production latency or capacity guarantee.

On a later 23 GiB offline backup, ten three-second windows were compared three times each using the old query and a reference map loaded within the same SQLite read snapshot. The median per-window time ratio was 0.718 (about 28% faster), including map loading and ranking; all rankings matched. Individual ratios ranged from 0.638 to 1.009. This excludes audio extraction, networking and query preparation, and the shared machine was also running a migration experiment.

On a private copy of that backup, a schema-13 reverse-index prototype reduced occupied pages from 23.12 to 21.17 GiB (8.44%); foreign-key and SQLite quick checks passed. The file grew from 23.12 to 28.41 GiB during conversion, with 7.24 GiB reusable afterward; the WAL peaked at approximately 5.33 GiB. Without `VACUUM`, freed pages stay available for future writes rather than being returned to the operating system. Results and required space depend on the collection and are not a guarantee.

For schema 14, an offline sample of 160 existing schema-13 documents used 10.02% fewer compressed document bytes with the new lossless format. Median restoration was 2.32 ms with zlib and 2.41 ms with the new format; three in-memory SQLite read passes took 1.14 and 1.19 seconds respectively. A separate isolated SQLite test incrementally rewrote 80 documents, verified every original, and reduced occupied pages from 60,399,616 to 54,181,888 bytes (10.29%) in that small test database. These are document-focused local measurements, not a whole-collection saving or a production performance guarantee.

| Measurement | Before | After | Interpretation |
| --- | --: | --: | --- |
| Generated v2 migration fixture, 71,954 landmarks: active SQLite pages | 16.23 MiB | 3.54 MiB | About 78% less active space for this fixture |
| Deployed database after schema 2 migration: physical file | Not a controlled comparison | 4,502.23 MiB | File still includes reusable pages; no `VACUUM` performed |
| Same deployed database: active / reusable space | Not a controlled comparison | 893.57 / 3,608.66 MiB | Freed pages can be reused without shrinking the file |

```mermaid
xychart-beta
    title "Migration fixture: active SQLite space"
    x-axis ["Before schema 2", "After schema 2"]
    y-axis "MiB" 0 --> 18
    bar [16.23, 3.54]
```

The deployed snapshot contained 274 references. It is a historical snapshot, not the current database size or a projection per song. An earlier upper-limit synthetic baseline with 36 MB JSON and one million landmarks occupied about 238.3 MiB; it was not a before/after measurement of the deployed collection. Schema 3 subsequently compacted stored submission documents; no isolated schema 3 space-saving percentage was measured. Transactional upgrades, pre-upgrade backups including WAL data, and rejection of unsupported layouts are shipped safeguards, not speed or size improvements. None of these upgrades resets the collection.

## Deployed SQLite storage snapshots

Snapshots 1–3 are read-only SQLite measurements using schema 7. They illustrate how the database grew as references and landmarks were added. They are an example of possible growth, not a forecast: future storage needs depend on the contributed recordings. These measurements predate the schema 8 reference index and do not represent PostgreSQL.

The chart uses a separate vertical scale for each measurement; line slopes across different scales are not directly comparable. Dashed vertical markers show schema changes between observations, not their exact timing. Hollow dashed size markers identify estimated hypothetical points, not measurements; their reference and landmark counts match the associated real snapshot. The points are equally spaced, not a time axis.

![SQLite DB Growth: occupied space, stored references, and stored landmarks](../sqlite-db-growth.svg)

The before/after panel lists the measured comparisons available for schemas 2, 11, 12 and 13. Only schema 13 compares the same deployed collection immediately before and after the migration. The other rows are isolated tests with different scopes, not changes in total production database size. No directly comparable before/after measurements are available for the other schema upgrades; growth between ordinary snapshots must not be attributed to an upgrade.

The chart also shows three illustrative estimated size points, not additional measurements. Point 7E estimates the size before schema 11 using the same collection as snapshot 7: scaling the prototype's old landmark storage and new postings by the 265,109,078/236,051,356 landmark ratio, and its dictionary by the 17,659,127/16,885,292 distinct-hash ratio, suggests about 3,200 MiB saved. That is roughly 26% of the already-upgraded 12,111.45 MiB snapshot, or 21% of the reconstructed pre-upgrade size; it assumes comparable item sizes and no other data changes. Points 10B and 10E estimate snapshot 10 before and after all schema-12 document compression, holding the collection constant: scaling an earlier 7,329.54 MiB submission table from 7,413 to 7,424 documents and applying the 400-document sample's 25.46% rate suggests about 1,900 MiB total savings. Assuming the 870 documents already compressed at snapshot 10 are representative, roughly 1,700 MiB, or 7% of that snapshot, remained to be saved. Document sizes vary and the table also contains other data, so none of these estimates is a verified production result or a separate historical measurement.

The chart now also includes the schema 8 pre-PostgreSQL backup (3,299.09 MiB, 845 stored references, 57,373,098 landmarks) and the verified SQLite return export from the isolated compact-runtime rehearsal (3,336.75 MiB file size, 846 references, 57,377,988 landmarks). Snapshot 5 includes synthetic test changes and was never the live database. The return point is a newly created file whose occupied pages were not separately measured; its size uses a hollow marker and dashed segment, not a claim that file size equals occupied pages. The early schema 7 points predate a secondary index, so the change in size is not solely collection growth. The chart uses **all stored references**, including unpublished ones; the earlier version of this diagram displayed published counts.

Snapshot 6 measures the live SQLite database after the return from PostgreSQL: **6,673.21 MiB occupied**, **1,714 stored references** and **116,999,128 landmarks**. The main database measured 6,674.29 MiB including reusable pages, excluding WAL.

Snapshot 7 measures a consistent SQLite backup from 2026-11-27 after the schema 11 upgrade: **12,111.45 MiB occupied**, **3,852 stored references** and **265,109,078 landmarks**, with 17,659,127 distinct hashes. The backup file was 22,250.43 MiB, including 10,138.97 MiB of reusable pages; its file size excludes the live database's WAL. The backup also contained 3,889 submissions. The collection changed between snapshots 6 and 7, so their sizes do not measure the saving from the schema upgrade. The reusable pages are not lost data or extra space returned to the operating system: SQLite keeps them in the file for future writes. The migration does not run `VACUUM` to shrink that file.

Snapshot 8 is a read-only measurement of the live schema 11 database on 2026-11-30: **16,106.28 MiB occupied**, **4,939 stored references** and **344,917,244 landmarks**. The main database file measured 22,250.43 MiB, including 6,144.14 MiB of reusable pages; its file size excludes WAL. The page counts and item counts share one read transaction; the physical file size was measured separately while the service was running.

Snapshot 9 is a read-only measurement of the live schema 11 database on 2026-12-04: **22,076.37 MiB occupied**, **6,668 stored references** and **471,871,662 landmarks**. The main database file measured 22,250.43 MiB, including 174.05 MiB of reusable pages; the WAL measured 1,535.43 MiB separately. The page counts and item counts share one read transaction; the physical file sizes were measured separately while the service was running.

Snapshot 10 is a read-only measurement of the live schema 12 database on 2026-12-06: **23,565.62 MiB occupied**, **7,175 stored references** and **508,147,120 landmarks**. The main file measured 23,734.63 MiB, including 169.02 MiB of reusable pages; the WAL measured 460.98 MiB separately. The database contained 7,424 submissions, of which 870 had been compressed in the background. Compression frees pages for reuse but does not automatically shrink the file. Page counts and item counts share one read transaction; physical file sizes were measured separately while the service was running. Changes in collection size and ongoing compression mean this is not an isolated measurement of schema 12 savings.

Snapshot 13 was measured after stopping the schema 13 service immediately before the schema 14 rollout: **23,791.51 MiB occupied**, **8,722 stored references** and **609,705,356 landmarks**. The additional data since snapshot 12 is collection growth, not a measured compression saving.

Snapshot 14 is a read-only measurement after schema 14 background conversion completed and before the subsequent offline VACUUM: **23,249.81 MiB occupied**, **8,774 stored references** and **612,870,936 landmarks**. All 9,179 retained submission documents were marked optimized. One read transaction measured the counts and occupied pages; at that point the file contained **5,840.55 MiB** of reusable pages, excluding WAL. The collection changed since snapshot 13, so the 541.70 MiB decrease in occupied space is not an isolated compression saving and no space was automatically returned to the operating system.

The subsequent offline `VACUUM INTO` reduced the main database file from **29,090.36 MiB** to **21,211.55 MiB**. Both files passed `quick_check`; their schemas, submission and reference data, submission projections and landmark counts were compared before the compacted file was activated. The original remains as a separate server-side backup, so keeping it consumes disk space.

Snapshot 15 is a read-only measurement after the offline VACUUM and schema 15 rollout: **21,210.80 MiB occupied**, **8,774 stored references** and **612,870,936 landmarks**. One read transaction measured the page and item counts; the main file and WAL, measured separately while the service was running, were **21,211.57 MiB** and **3.09 MiB** respectively. The decrease from snapshot 14 reflects the intervening VACUUM, not a measured saving from schema 15.

Occupied space rose from 1,418.54 to 2,111.26 MiB; published references from 460 to 715; and stored landmarks from 38,637,618 to 56,424,148. Stored acoustic references, including unpublished ones, numbered 575, 670 and 830. Published references had 426, 521 and 680 distinct verified recording identities, respectively, and 32, 32 and 33 references without a verified identity.

The occupied-page figure excludes reusable free pages, but includes all database tables and indexes, not just published fingerprints. It is measured as `(page_count - freelist_count) * page_size` using SQLite's read-only `PRAGMA` queries.

This is a real deployment example, not a per-song storage guarantee. Track duration, landmark density, multiple acoustic variants of the same recording, pending submissions and cached metadata all affect storage. Published references without verified identities cannot safely be deduplicated into logical recordings, so the reference count must not be interpreted as a count of unique songs.

Snapshot values and provenance for both database charts live in [`database-growth.json`](../database-growth.json). Landmark labels are rounded to two decimal places in millions (`M`); the exact counts remain in the data and point tooltips. Add measured points there and run `python scripts/render_database_growth.py` to regenerate `sqlite-db-growth.svg` and `psql-db-growth.svg`. Keep occupied SQLite pages separate from physical file size; see the [PostgreSQL chart](postgresql-runtime.md#database-growth) for its different size definition.
