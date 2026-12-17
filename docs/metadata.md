# Metadata verification and pending submissions

[Home](../README.md) · [Documentation](README.md)

## Optional metadata enrichment

New submissions require a valid ISRC. Title, complete artist credits, album and duration are also required for publication. MusicBrainz, Discogs and TheAudioDB are independent, optional checkers: the first source to confirm the submitted metadata is sufficient. The ISRC does not have to be confirmed by every source.

![Publication flow: required fields, optional independent checkers, retained-identity protection and atomic publication.](metadata-verification.svg)

Disabled sources are skipped. A manually selected MusicBrainz recording must be checked by MusicBrainz; other sources cannot override it. If no source confirms the submission and a source was unavailable, the check is deferred rather than counted as a completed negative result. [Housekeeping](#pending-metadata-housekeeping) governs scheduled retries and deletion.

Checkers use source data only as evidence: they do not fill in missing fields or overwrite supplied or retained metadata. A submitted Recording MBID is published as verified only if MusicBrainz confirms it. A withheld reference cannot be republished with different retained metadata. Verification confirms metadata, not the submitted audio.

Availability checks never contact MusicBrainz: they use published references and stored verified identities. An ISRC-only reference without a verified recording MBID cannot be considered full.

### MusicBrainz lookups and availability

Set `FP_MUSICBRAINZ_ENABLED=true` and `FP_MUSICBRAINZ_CONTACT` to a suitable contact to enable MusicBrainz. `FP_MUSICBRAINZ_BASE_URL` defaults to `https://musicbrainz.org/ws/2`; set it to another MusicBrainz-compatible API base for a self-hosted instance, including any path prefix:

```sh
export FP_MUSICBRAINZ_ENABLED=true
export FP_MUSICBRAINZ_CONTACT="operator@example.org"
export FP_MUSICBRAINZ_BASE_URL="https://metadata.example.org/musicbrainz/ws/2"
```

The worker uses `/recording/{mbid}?inc=artists+isrcs+releases&fmt=json` and `/isrc/{isrc}?inc=artists+releases&fmt=json`. HTTP is supported for explicitly configured local instances; use HTTPS for remote endpoints. Embedded credentials, query strings and fragments in the base URL are rejected. Both Compose modes pass these settings through; recreate the service after changing them. Inside a container, `localhost` refers to that container, so use a hostname reachable from the backend. Cache keys include the API endpoint and response version, so older cache entries and results from a different endpoint are not reused.

The worker checks supplied recording MBIDs and ISRCs and their relationship when MusicBrainz can resolve them. If an ISRC lookup is empty, it can search for a unique recording using the complete title, artist credits and duration as described below; that does not confirm the ISRC association. Redirects are withheld rather than assumed valid. Lookups are paced at least 1.1 seconds apart and cached for seven days, including empty and ambiguous results; outages are not cached.

| Response or failure | Worker behavior |
| --- | --- |
| HTTP 429, 502 | Defer MusicBrainz requests without consuming an attempt; exponential backoff starts at 30 seconds and reaches at most 15 minutes. Other configured checkers can still confirm the submission. |
| HTTP 503 | The same deferral starts at 60 seconds; each consecutive 503 adds ten seconds, up to 15 minutes. An actual HTTP 200 or 404 resets the backoff; cache hits do not. |
| Other HTTP or network failure | Initial processing retains its three-attempt retry limit; pending rechecks defer without consuming a completed check. |

A longer `Retry-After` delay always takes precedence. The shared cooldown is held in memory and resets on restart, but a delayed submission remains in the queue. While MusicBrainz is cooling down, other configured checkers can process further submissions without making MusicBrainz requests. If no other checker is configured, the worker waits for the cooldown as before. Logs distinguish service-wide cooldowns from per-submission failures, show retry delays in whole seconds and include the lookup method/path (recording MBID or ISRC), without credentials or response bodies. Successful verification and publication emits an INFO message; an HTTP 200 alone is not reported as successful publication. Submissions already marked failed by older versions are not automatically requeued.

MusicBrainz must confirm the submitted title, artists, album and duration, including when a Recording MBID or ISRC lookup identifies a recording. Missing or conflicting required fields are not filled from MusicBrainz. Existing reviews and stored references are not rewritten. Unresolved results follow the bounded pending lifecycle below. MusicBrainz validates identifiers and metadata, not that submitted fingerprints match the recording or that the audio is authentic.

MusicBrainz HTTP handling, identifier verification, cache access and service-wide pacing/backoff live in `fingerprint_server/core/musicbrainz/`; the worker owns submission orchestration and publication. A supplied recording MBID can disambiguate several ISRC recordings, but must agree with the ISRC lookup and with the recording's ISRC list when that list is available. MusicBrainz must also provide a recording matching all four required fields before its checker can confirm the submission; an ISRC match alone is insufficient. If no unambiguous recording is identified, another checker may still confirm the submitted metadata. Per the [MusicBrainz lookup contract](https://musicbrainz.org/doc/MusicBrainz_API#Lookups_for_other_unique_identifiers), ISRC lookup lists are unpaged and complete even without `recording-count`; a single result is not marked ambiguous just because that optional count is absent.

### Optional Discogs checker

An optional local Discogs release index independently verifies the supplied title, complete artist credits, album and duration. All names must match after case, accent and punctuation normalization, and the duration must be within two seconds. Album comparisons use the same submitted-name variants as MusicBrainz, described below. Discogs cannot verify an ISRC or MBID: a supplied MBID that MusicBrainz did not confirm is retained in the original submission but is not published as a verified recording ID. Discogs can confirm metadata during a MusicBrainz outage or after a source-specific identifier conflict, but cannot override retained-identity conflicts or an administrator's selected recording. If no source can confirm the submission and a source is unavailable, the check is deferred rather than counted as a completed negative result.

Download a Discogs release XML dump and build the index with `python -m scripts.import_discogs_dump releases.xml.gz discogs.sqlite`, then set `FP_DISCOGS_INDEX` to its path inside the worker container, for example `/data/discogs.sqlite`. MusicBrainz does not need to be enabled. For the PostgreSQL replica deployment, mount the index in the worker container. Matching is local and sends no submission data to Discogs.

The index is not updated automatically by default. Build a replacement from a newer dump at the same path; the importer validates it before atomically replacing the old index. Allow disk space for both generations and the dump. A missing duration or other incomplete track metadata is skipped, so a not-found result can reflect incomplete or outdated Discogs data.

An optional daily updater is prepared in [`discogs-update.service`](operations/discogs-update.service) and [`discogs-update.timer`](operations/discogs-update.timer); neither is installed or enabled automatically. After deploying an image containing the updater, adapt the container name and baseline in the service to the running worker before installing and enabling the units. Existing installed service units must be updated to the new `fingerprint_server.core.discogs.update` module and systemd reloaded when upgrading. The updater runs inside that container using its existing settings and index volume. It downloads only public Discogs data; no submission information is sent to Discogs.

The updater checks the current and preceding calendar years for a release dump and its checksum, verifies the complete download, builds a separate index and atomically installs it.

![Discogs index update: public dump, checksum verification, separate build, atomic installation and a non-destructive pending pass only for changed searchable tracks.](metadata-discogs-index.svg)

| Operational concern | Requirement or behavior |
| --- | --- |
| Capacity | The updater keeps at least 5 GiB free and requires space for the dump and twice the current index size before starting. The build can take hours and uses worker-container resources. |
| Concurrent imports | Do not run a manual import at the same time. |
| Older index baseline | An index generated by an older importer has no dump date or checksum. Before enabling the timer, replace `YYYYMMDD:SHA256` with the independently verified identity of the dump used to build that index (the SHA-256 must be lowercase). Do not guess it: without a verified baseline the updater refuses to run because it cannot safely rule out downgrading an index of unknown origin. Once an updated index has been installed, its own metadata takes precedence. |
| Failure | The existing index remains in place unless the replacement was already installed; in the latter case the next run recovers the pending review request. The updater never removes backup files. |
| Invalid `Retry-After` | Further downloads are blocked until an operator checks the server response and removes the `cooldown` file in the index's `.discogs.sqlite.update` work directory. |

Only newly added or changed searchable tracks trigger one non-destructive pending pass; a new dump without such tracks does not. The update records its dump date, checksum and whether it added searchable tracks in the new index; the request is deduplicated in the existing service-state table. Existing manual reviews are included in this pass and in an administrator-requested pending recheck. The usual MusicBrainz cooldowns and pending-pass behavior apply. Discogs requests are spaced at least 1.1 seconds apart, and requests that Discogs asks to delay are postponed across restarts.

### Additional recording resolution

![MusicBrainz resolution: bounded identifier and metadata lookups, strict same-recording confirmation and targeted album evidence without overriding release hints.](metadata-recording-resolution.svg)

#### Identifier batches and strict metadata search

The worker previews up to 19 eligible submissions alongside the current job without claiming them. For two or more submissions with at least two distinct recording IDs, it sends one escaped recording search combining exact `rid` terms with `OR`, requesting at most 100 results. The batch shares the existing pacing, cooldown and endpoint-versioned cache. Only complete search responses provide positive evidence; empty or truncated responses fall back to direct lookups and never mark individual identifiers absent. Exactly requested recording IDs with explicit ISRC lists can satisfy a recording lookup.

An ISRC-only submission uses the direct ISRC lookup because search results do not prove an exhaustive ISRC-to-recording mapping. When multiple recordings share an ISRC, a recording ID is assigned only if exactly one matches the supplied metadata; otherwise the supplied metadata is retained without an ID. Only one bounded batch of evidence is held in worker memory, and pending-pass deletion/retry protections are unchanged. No database migration is needed.

When an ISRC has no MusicBrainz result, the worker can query `/recording` using escaped title and artist search terms. If the first 25 results are incomplete, it searches again within two seconds of the submitted duration, requesting up to 100 results per page and at most two pages. More than 200 results or inconsistent pages remain incomplete. Automatic assignment requires exactly one candidate from a **complete** result set, followed by a successful direct recording lookup. Both the search candidate and direct lookup must have the same normalized full title and artist-credit set as the submission, and an explicit duration within two seconds. Normalization ignores case, accents, punctuation and spacing, but does not drop words such as "live", "remix" or "edit". MusicBrainz disambiguation text must also be reflected in the submitted title. Missing durations, partial lists, conflicting credits and multiple matching recordings stay pending.

#### Album evidence and recording identity

For all three checkers, the submitted album is also checked without trailing `Single`, `EP`, `Deluxe`, `Deluxe Edition`, `Expanded Edition`, `Remastered`, `Bonus Track(s) Version`, `Bonus Track(s) Edition` or `Anniversary Edition` labels when separated by ` - ` or enclosed in parentheses or brackets. A year alongside `Remastered` and an ordinal before `Anniversary Edition` are supported. Multiple supported labels may be removed, but recording or artist qualifiers such as `Live`, `Remix`, `Radio Edit`, `Rerecorded` and `feat.` are retained. The source's album name is not shortened, and the submitted metadata is never rewritten. These comparisons do not prove audio identity or that two editions are identical.

If that search is incomplete, or has multiple candidates with incomplete release lists, and no release identifier is available, the worker can make an additional search restricted to the supplied album name. If that search conclusively finds nothing and a supported suffix was removed, it can search once more using the shortened name. It accepts a candidate only when the search is complete and unambiguous and a direct recording lookup confirms the same strict track metadata. An exact normalized submitted-name variant must be present in the direct lookup, or in the album search when the direct lookup's release list is incomplete. A complete direct release list that contradicts the supplied album prevents assignment. If the general search is complete, the recording must also appear among its matching candidates. A release identifier is never overridden by the album-name search.

When an ISRC or Recording MBID already identifies a recording but its incomplete release list does not include the submitted album, verification can use the same album search restricted to that exact recording ID. It still requires complete, unambiguous album evidence and matching title, full artist credits and duration; it does not change submitted metadata, select another recording or override a supplied release identifier.

#### Release context and cache safety

For an album containing the word "live", a uniquely identified barcode release can also corroborate the exact disambiguation `live, <submitted album>`; it does not permit other version qualifiers. Title, artists, duration and the recording's release association are still checked, including on subsequent verification.

Disc and track numbers are shown as hints for manual review; they never select an ambiguous recording. When a submitted title omits a parenthesized version suffix, MusicBrainz may still confirm it if a submitted recording MBID or an ISRC uniquely associated with one recording identifies it, and the submitted barcode uniquely identifies a release whose exact disc and track position points to the same recording. The title base, artist credits, album and duration must also match. The release track title must match either the submitted or recording title after normalization; explicitly different versions and source-title typos remain unconfirmed. This exception does not rewrite metadata or prove the audio. An ISRC that MusicBrainz cannot associate remains unconfirmed.

The matched recording is used as evidence for confirmation; its MBID and other source metadata are not added to the submission or published reference. This confirms a **metadata match**, not the supplied ISRC association or the audio itself. A supplied MBID that does not exist, a conflicting confirmed ISRC association, or an upstream failure does not trigger MusicBrainz's metadata-search fallback, although another configured checker can still confirm the submitted metadata.

Searches share the existing worker lock, 1.1-second pacing, endpoint-specific seven-day cache, bounded response parser and service-wide cooldowns. Cache parser version 9 includes release classification for album selection and review hints; older cached values are not reused. Existing pending deadlines, verification versions and stored submissions are not migrated or automatically requeued. The normal pending recheck or explicit operator pass can retry them. The MusicBrainz search itself does not contact another metadata provider.

When housekeeping is enabled, the idle worker scans the enrichment cache in batches of at most 100 entries and removes only expired MusicBrainz entries. Active cache entries, other providers' entries and recording reviews are retained. Cleanup makes SQLite pages available for reuse but does not reduce the database file size; it does not run VACUUM.

### Optional TheAudioDB checker

TheAudioDB is disabled unless `FP_THEAUDIODB_API_KEY` is set to an authorized numeric v1 API key. MusicBrainz does not need to be enabled. Set the key in the operator's private environment, not in the repository. The regular and gateway Compose deployments pass it to the worker; in the replica deployment only the worker receives it. Restart the service after changing the setting.

![Optional source comparison: MusicBrainz API verification, Discogs local matching and TheAudioDB single-artist search, including request pacing, caches and identifier limits.](metadata-checkers.svg)

The worker can send the submitted artist and track title to TheAudioDB when MusicBrainz and Discogs do not confirm them. One unambiguous candidate must match the complete title, artist, album and duration within two seconds; supported album edition suffixes are handled as above. Because TheAudioDB supplies a single artist credit, submissions with multiple artist credits are not independently confirmed. When both sides provide an ISRC or Recording MBID, those must also agree for TheAudioDB to confirm; a missing optional field in its response does not block confirmation. No MusicBrainz ID is adopted from TheAudioDB, and a submitted ID is not published as verified by it. This is a metadata match, not proof of the audio or of an ISRC association.

The worker makes at most one TheAudioDB request per search, at least 2.1 seconds apart, and caches valid responses for seven days. HTTP 429, 502 and 503 pause requests for at least one minute, respecting longer `Retry-After` values. Network errors, API errors and invalid responses are not cached or counted as completed pending checks. The limit is per worker; an operator sharing a key with other services must account for their requests as well. Pacing and cooldowns are held in memory and reset on restart.

TheAudioDB's [API documentation](https://www.theaudiodb.com/free_music_api) and [terms](https://www.theaudiodb.com/docs_terms_of_use.php) describe a free test key and development use, while its [pricing page](https://www.theaudiodb.com/pricing) lists track searches and MusicBrainz-ID lookups under the paid tier. Confirm that the intended key and hosted usage are permitted before enabling this in a public service. The operator is responsible for meeting attribution, privacy and other provider requirements. This integration does not make an API key available to clients or send fingerprints or audio to TheAudioDB.

[AcoustID's public API](https://acoustid.org/webservice) supports lookup by Chromaprint fingerprint or AcoustID track ID, and `/v2/track/list_by_mbid` lists AcoustIDs associated with MusicBrainz recording IDs. It does **not document a direct ISRC search**. A response can contain ISRCs without offering ISRC as a search input. The MBID reverse lookup does not solve missing MBIDs, and Dejavu landmarks cannot be submitted as Chromaprint. AcoustID is therefore not an additional resolver here; a future integration would require an explicitly supported input and review of its API-key, rate-limit and usage conditions.

### Pending metadata housekeeping

![Pending lifecycle: three completed negative rechecks by default, successful publication, non-destructive manual passes and cooldown deferrals that do not spend rechecks.](metadata-pending-lifecycle.svg)

#### Verification transitions and manual passes

On both backends, enabling verification withholds existing unverified references from recognition and statistics, and requeues eligible previously processed submissions once. Existing pending submissions keep their housekeeping deadlines. References and landmarks are retained until the normal housekeeping policy permits deletion. Disabling verification restores the offline completeness gate; re-enabling retains successful verification rather than reprocessing the entire collection. Verification is disabled by default. SQLite schema upgrades create the documented pre-upgrade backup; PostgreSQL backups must be arranged separately. In a split deployment, only worker startup applies verification transitions; use matching settings on both processes.

Older versions do not support Discogs-only or TheAudioDB-only verification and reject those configurations. Before a rollback, review the checker settings and publication implications; disabling all verification restores the less restrictive offline completeness gate.

For a one-time non-destructive operator pass, run `docker compose exec fingerprints python -c 'from fingerprint_server.core.settings import Settings; from fingerprint_server.core.database import create_store; create_store(Settings()).request_pending_recheck()'` (use `-f compose.gateway.yaml` for the gateway deployment). This selects the configured backend without initializing it or recovering jobs. The running worker picks up the request within its idle polling interval, snapshots existing pending submissions and checks them regardless of their deadline. At least one checker must be enabled. This pass never deletes submissions or consumes completed rechecks; successful results publish normally and unresolved results remain pending. Unavailable sources are retried after their cooldown rather than silently completing the pass. The request is consumed once, not repeated at every restart; an interrupted pass leaves unprocessed rows pending.

#### Automatic checks and queue admission

Housekeeping runs in the existing worker, only when at least one metadata checker and housekeeping are enabled. Configure these environment settings before starting the server; both Compose deployments pass them through. Recreate the backend after changing them.

| Setting | Default | Meaning |
| --- | --- | --- |
| `FP_HOUSEKEEPING_ENABLED` | `true` | Retry eligible pending submissions and delete exhausted or definitively unresolvable submissions. When false, neither automatic pending rechecks nor automatic deletion runs; ordinary processing continues. |
| `FP_PENDING_MAX_RECHECKS` | `3` | Maximum additional completed unresolved checks after initial processing, from 1 to 1000. Delete the submission after the last unresolved check. |
| `FP_PENDING_RECHECK_DAYS` | `7` | Days between completed checks, at least the seven-day MusicBrainz cache lifetime. Changes apply when scheduling the next deadline; existing persisted deadlines are retained. |
| `FP_BACKGROUND_RECHECK_QUEUE_WINDOW` | `2` | Maximum combined background jobs admitted to the shared queue, including the job being processed (1–1000). Applies to scheduled pending checks and mode/version reverification. |

Automatic background work is admitted gradually at the tail of the same FIFO queue as new uploads. FIFO order uses a separate admission timestamp, not the original upload date. With the default window, at most two background jobs are queued or processing at once; a free slot is replenished when the worker next claims work. New uploads retain their queue position ahead of subsequently admitted background jobs. Reverification of previously processed submissions waits as pending work until admitted, without spending a pending-recheck attempt merely for verification. The setting is an admission window, not parallelism: there is still only one ingestion worker and one shared MusicBrainz cooldown. Lowering the window preserves already admitted jobs and their positions, and pauses further admission until capacity is available. If housekeeping is disabled, admitted scheduled pending checks return to pending without consuming a completed check; required mode/version verification can still run when a checker is enabled.

For example, set `FP_BACKGROUND_RECHECK_QUEUE_WINDOW=2` in the Compose environment or `.env` file and recreate the backend. Both Compose variants forward this setting. Manual operator passes intentionally keep their existing exclusive, non-destructive behavior and bypass the automatic window; this change does not interrupt or reprioritize a currently running manual pass.

#### Deferral, deletion and retained references

Unconfirmed metadata normally gets bounded rechecks; after the configured number of completed negative checks, housekeeping deletes the submission, not its reference or landmarks. A definitive retained-identity conflict may be deleted earlier. Existing submissions without an ISRC or with missing required metadata, and retained-metadata conflicts, are deferred without consuming completed checks. New uploads without a valid ISRC are rejected before storage. Network failures, service cooldowns and malformed responses do not consume completed rechecks or prove a submission unresolvable; initial network failures still have a bounded retry limit. Invalid documents are marked failed.

Pending deadlines and completed-check counts are durable. An interrupted check does not consume a completed check; existing deadlines are not reset by restarting or enabling verification.

When the worker is idle, it also checks verified references of the same recording for a partial reference whose every landmark is present in a full reference at one consistent time offset. It only deletes the partial reference, its landmarks and its processed submissions if metadata and linked documents are safe to remove and the full reference already wins matching ties. Conflicting metadata in a linked submission, unprocessed or uncheckable dependencies and artwork retain the partial reference. Checks are limited in time and size, so a skipped pair is not proof that it is unique; each pass is retried later. Deletion is rechecked in a transaction and logged, and the deleted submissions' status becomes not found. No audio is requested and no database schema change is needed.

After deletion, the status endpoint returns not found; uploading the identical document starts a new lifecycle. Scheduled checks and committed automatic deletions are logged with their reason. SQLite reuses freed pages without automatically shrinking the file; PostgreSQL relies on autovacuum. Housekeeping does not run `VACUUM`.
