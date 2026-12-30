# Private Drive archives and temporary Gofile delivery

Public deployment target: `yack-order/library/downloader`. Adapted from
YOTO-json-extractor-v2 by Alberto Fernández; retain EXTRACTOR-LICENSE and the
upstream archive helper notices. The independent GUI checkout is unchanged.

Both workflows have `workflow_dispatch` only, run trusted main code on standard
Ubuntu GitHub-hosted runners, and accept only an opaque job ID. Publishing code
does not process any playlist or Drive file. Configure only
`TOYO_ARCHIVE_RUNNER_TOKEN` in Actions; Google refresh tokens/client secrets and
the Gofile account credential stay in Toyo. Active leases receive short-lived
Google access tokens, refreshed server-side on authorization expiry.

`runner.py` builds future archives, verifies extraction/manifests, uploads
resumably to private Drive, verifies a full SHA-256 download readback, and commits
the receipt. It does not upload a new build to Gofile. Legacy receipt completion
remains compatible, but new source responses require configured Drive storage.

Acknowledged completed uploads can finish without retrieving the playlist again.
Recovery verifies the original job property, destination, saved SHA-256, independent
download, extraction, manifest, CardID and track count. It preserves the saved
filename, demo/full label and playlist metadata, and never uploads a second copy.
If the final file acknowledgement is missing, recovery reads only completed writes
matching both the original job and saved hash; missing or ambiguous matches stop.
Explicit verification-only recovery cannot fall back to media fetching, a new
build or starting another upload session.

`storage_runner.py` runs explicitly requested inventory/inspection/import/handover
jobs and separately enabled on-demand delivery jobs. Source import reads and
destination import writes use the temporary current-account connections. New
builds and cold-to-hot transfers use the different runtime connection exclusively.
No job silently falls back to an import account.

Imports inventory only the selected folder tree, skip shortcuts, checkpoint
pages, and inspect archives in a resource-limited subprocess. Paths, duplicate
members, symlinks/junctions/sockets, encryption, corruption, identity conflicts,
unreadable audio, mismatched track counts, and manifest failures are rejected.
Current inspection limits: 10,000 members, 1 GiB/member, 8 GiB expanded, 2 GiB
subprocess address space on Linux, 20 minutes wall time, and available runner
disk space. Larger/unsupported candidates remain for review; sources are never
modified. Sanitize copies, remux without transcoding, regenerate safe metadata
and manifests, verify extraction, and upload/read back before indexing. Identical
sanitized content produces deterministic bytes and reuses its Drive object.

Free Gofile delivery uses only its ordinary public page and free upload endpoint.
Page results are present/missing/unknown. A loading shell, challenge, access
restriction, rate limit, or changed layout is unknown (see `restoreUnknown`
below). An explicit missing-content page must be observed twice before
replacing an existing copy. No Premium listing/direct-link APIs, fake retention
downloads, account creation, or challenge bypass is used. Returned upload size/MD5
must match the verified cold file; persist the receipt before publishing. This is
provider acknowledgement, not independent Gofile SHA-256 download readback.

A frozen file can still show a Download button. The browser observes the
public page's own folder response without replaying it. Two loads must show
`isFrozen: true` for the same unique filename, folder ID and file ID in a
complete listing. A folder notice alone cannot confirm this. Failed listings
leave the normal page checks and `restoreUnknown` policy in place.

When confirmed, the worker logs `archive.gofile_cold_storage` without
identifiers and reports the existing `missing` result. This means the public
copy is unavailable for delivery. It does not imply deletion.

- Normal delivery can restore the verified Drive archive.
- Check-only jobs complete with `missing`. A `gofile-check` job passes that
  result to `myo-presence`. Neither path uploads a file.
- Resuming a `provider-metadata` receipt requires a present file. A confirmed
  frozen copy fails with `verification_failed` without another upload.
- Podcast recovery stops before clicking a known frozen file.

No media, private source JSON, Google or Gofile locations, tokens, browser traces,
screenshots, caches, job summaries or workflow artifacts are published. All media
workspaces are temporary and removed on normal success/failure; GitHub destroys
the disposable runner after cancellation. Public logs contain only controlled
status codes, fixed labels, counts and timings. Offline tests use synthetic
fixtures and mocked providers:

```sh
python -m unittest discover -s downloader -p 'test_*.py'
```

### Successful storage jobs

After the server accepts the result and temporary files are cleaned up,
`storage_runner.py` logs one JSON event per successful job alongside
`Storage job completed`. This example shows a delivery where the server set
`restoreUnknown` and the worker restored the archive after an inconclusive check.

```json
{"event":"archive.delivery_completed","presence":"unknown","check_only":false,"resumed_receipt":false,"restored":true,"wall_seconds":25.4}
```

`presence` records the original Gofile page check (`present`, `missing` or
`unknown`). It is `null` if there was no page to check or a saved upload
receipt needed no page check. The example keeps `unknown` here even though
the completion request sends `missing`.

`restored` is true only when this attempt retrieved the verified Drive copy
and completed a new Gofile upload. A job with `check_only` set to true can
succeed with a missing file. Resuming an existing receipt sets
`resumed_receipt` without counting the previous upload. Success alone does
not prove a download works.

Other storage jobs log `archive.storage_completed` with their job kind.
Both events include `wall_seconds` from the start of the individual worker
through cleanup, excluding workflow setup and other jobs in the batch.
Neither includes identifiers, filenames, links, credentials or receipt data.

To measure a recovery, match `archive.gofile_cold_storage` with the
`archive.delivery_completed` event in the same job. Look for `restored: true`
to confirm a fresh upload. The time between these events excludes the queue
and the initial page checks. For a closer estimate of the user's wait, start
at the first workflow dispatch and include any retries. The worker cannot
see when the user clicked **Get link** or opened the download.

### Storage batches and inspection

Storage imports accept an optional bounded `job_ids` JSON array and `batch_id`
from Toyo. A runner installs dependencies once and processes files sequentially
in fresh subprocesses and temporary directories. Every file keeps its own D1
lease, checkpoint and result. Failed files do not block the remainder of the
explicit selection. Toyo defaults to four concurrent runners and five files per
runner, with bounded environment tuning. No runner claims unrelated queued work.
Only pip dependency packages are cached, never private inputs or archives.
Imports do not install Chromium; delivery installs it lazily when checking an
existing Gofile page. The workflow stays dispatch-only and does
not activate automatic processing. Pending work after interruption requires an
explicit Toyo Resume; dispatch generations reject stale workflows.


Inspection retention: inspection sanitizes and packages once, uploads into the
configured private Drive destination and verifies the full readback. Toyo keeps
an encrypted provenance-bound receipt and any embedded original JSON separately
in private R2. Inspection alone never registers a catalog archive or exports the
original metadata. Explicit import downloads and verifies the retained sanitized
file, ingests retained JSON, and registers that same Drive file; it never downloads
original media, sanitizes, compresses or uploads again. Missing, changed, obsolete
or superseded results require explicit re-inspection, with no rebuild fallback.
Unimported staged copies remain private until import or explicit owner cleanup.
Existing completed import rechecks reuse their acknowledged Drive file. These
changes enable no automatic processing and run no canaries on deployment.

## Diagnosing archive and storage job failures

Look for the first `archive.api_failure` in the job log. For example, a
rejected Toyo source request can produce this line.

```json
{"event":"archive.api_failure","operation":"source","stage":"fetching","kind":"http","http_status":409}
```

HTTP 409 alone cannot distinguish unavailable content from a lost lease.
Only an explicit `archive_withdrawn` or `reconnect_required` response adds
`api_code`. A failed `fail` operation means the worker could not report the
original error. Check earlier events. Transport errors may have no HTTP
status. Pauses, cancellations, recovered heartbeats and heartbeat failures
after a successful `complete` or `cold-complete` response produce no such event.

For `archive.unexpected_failure`, malformed JSON is classified as `metadata`
and interrupted or undecodable response bodies as `response`. Local file
errors remain `filesystem` with a fixed reason such as `missing`.

`archive.source_rejected` identifies a card ID, snapshot identity, track
count, duration or withdrawal notice check that failed in `runner.py`.
Other causes of `source_unavailable`, including a trashed Drive file or an
invalid Sooper Books source, can still have no diagnostic. These events
omit private values, URLs, account details and raw responses. Job error
codes are unchanged.

## Public Yoto Space discovery and versioned archives

`space-crawl.yml` dispatches `space_crawl.py` using an opaque leased discovery job.
It uses a fresh anonymous Chromium context and checkpoints public navigation,
reply expansion and pagination. Blocked or incomplete scans preserve the baseline.
No login, challenge bypass, or member-only crawling is performed.

Jobs marked `sourceKind=space` in the existing archive protocol capture media bytes
before version observation. Audio/image hashes and ordered sanitized metadata
identify a version. The same captured files are packaged; unchanged versions
reuse their verified archive. Later versions use `(v2)`, `(v3)`, etc. suffixes.
Public text and manifests contain no playback URLs; raw media inputs remain only
in the disposable workspace. The private API enforces source-scoped activation,
leases and verified runtime Drive storage. Publishing these files starts no crawl
or archive job. Run the synthetic tests with the command above; browser tests
also require `python -m playwright install chromium`.

## Momma Bear Audio

`momma_bear.py` performs paid-library discovery in an isolated Chromium context.
Its leased source response supplies encrypted-at-rest membership credentials in
memory only. It imports Yoto links or prepares a mapped MYO from numbered MP3s
when the publisher explicitly provides no Yoto link. `momma_resources.py` downloads
publisher documents into archive supplements with safe ZIP extraction and bounded
streaming. Membership cookies are never forwarded to resource hosts.

The `momma-bear.yml` workflow is dispatched only by the configured Toyo crawler.
Setup, canaries, source-scoped activation and the twice-monthly New York schedule
are managed at `/admin/momma-bear`. See `docs/MOMMA_BEAR_CRAWLER.md` in toyo-api.

Media downloads allow at most ten validated HTTPS redirects per attempt so
public podcast feeds can traverse multiple measurement services. Every hop still
requires a public address, preserves the descriptive User-Agent, and keeps the
existing credential-host restrictions. Redirect loops remain bounded.

Script entry points and imported helpers share `archive_errors.ArchiveError`.
Inspection failures retain their controlled codes even when Python executes
`runner.py` as `__main__`. Resource and archive-safety limits stop the affected
job without repeating the same work; the limits themselves remain unchanged.

## Restoration mappings and original images

Every new build and repacked import includes `restoration-map.json` (schemaVersion
1), itself covered by `manifest.json`. `playlist` names the exported card JSON.
`audio` is an ordered array with zero-based chapter/track indices, nullable original
keys, status, and local path/bytes/SHA-256 for the final tagged file. `visuals`
records RFC 6901 pointers relative to that card, detected MIME type, status, and
local path/bytes/SHA-256. Shared images can have multiple pointers to one file.
Source URLs and credentials are not stored in the mapping. Keys, hierarchy,
configuration and event rules are not regenerated or normalized.

`verified` describes a captured association, not behavioral equivalence. Imported
maps are checked against the playlist and file manifest and retain their file
associations across renaming. Legacy positional audio associations are explicitly
`legacy_order_unverified`; unknown visual associations are `unresolved` (pointer
without a file) or `unmapped` (file without a pointer). Missing keys remain null;
indices disambiguate duplicate keys. Older archives without maps remain readable. Repacking retains version/snapshot
evidence and validates podcast episode inventories, rebinding their member paths
and checksums to the rewritten audio files. Non-card JSON arrays are not mistaken
for a second playlist.

All saved image files retain their original bytes, including GIF/APNG/WebP frames,
frame timing, loop/disposal behavior and embedded metadata. Extensions come from
validated file contents, not URLs or input suffixes. The image metadata exception
is intentional; JSON, logs and audio retain their existing scrubbing. Only a
transient PNG derivative is used for audio cover tags. Images are limited to 16
MiB, 25 million pixels per frame, 2,000 frames and 100 million decoded pixels in
total, in addition to the existing archive budgets. Supported source formats are
PNG (including APNG), JPEG, GIF and WebP. Unsupported reference schemes remain
explicitly unresolved; yoto:# references use the fixed public card-content host.

Deferred work: behavior graph validation (toyo-api#171), restore tooling (#172),
and historical backfill where originals survive (#173). No existing stored archive
is rewritten by publishing this code, and no full-restoration claim is made.


## Podcast last-call copies

Preservation jobs have a distinct server-side origin and exact object identity. Storage delivery copies original bytes, validates the Drive version/SHA-256 and retains provider size/MD5 acknowledgement. After verified Drive deletion, `checkOnly` inputs contain no Drive or upload credential: the runner checks the existing public page and never uploads or restores. Unknown page results remain unknown.

An eligible promoted podcast can reuse its retained Gofile bytes through the normal public page; bounded streaming and exact length/SHA-256 checks precede extraction. Ambiguous download controls or browser challenges stop recovery. Expired volumes retain their history; currently authorized source episodes can populate a new bounded volume after promotion.

## Creator-requested MYO delivery

`gofile-only` sources use the existing bounded, scrubbed archive builder and generated-archive verification. A durable server-side upload intent precedes the only upload; an uncertain upload is held for recovery. Stored receipts resume verification without fetching source or uploading again. `gofile-check` sources only check the exact filename on the existing public Gofile page. Neither mode receives Drive credentials or enables restoration, cold-storage registration, updates, or rebuilding on expiry. Completion and email retries are independent.

## Public Sooper Books archives

`sooperbooks.py` builds provider-specific archives from public website manifests supplied by TOYO. It preserves MP3 and artwork bytes without retagging or transcoding, includes publisher attribution and CC BY-NC-ND 4.0 information, and uses the existing private Drive upload/readback and Gofile delivery pipeline. Storage identities retain the `sooperbooks:` namespace; they are not Yoto CardIDs. Complete series and chaptered books retain publisher order, including specials and credits. Sooper Books downloads are public through TOYO's dedicated provider endpoints. Other providers keep their existing authorization.

### Legacy imports and preview labels

The inspector keeps explicit `[DEMO]` labels and recognizes the Catalog’s Discover preview descriptions in playlist JSON or legacy `card.txt`. Full-card marketing descriptions remain full. ZIP and 7z imports retain the same path, encryption and size guards; mislabeled audio extensions are corrected by detecting and losslessly remuxing the original container.

Fresh inspections with at least 512 MiB of sanitized content use fast lossless LZMA2 packing. Verification, memory, member and archive-size limits are unchanged. Fresh inspections whose compressed source is at least 4 GiB have a bounded 2,300 CPU-second/2,400 wall-second budget; smaller files and retained uploads keep 1,100 CPU seconds/1,200 wall seconds. A retained upload checksum, session or file keeps the original packing strategy; completed inspection artifacts are reused. Generated archives keep their existing reproducible packing. A child killed by the CPU/resource guard is reported as `resource_limit`, rather than archive corruption.

Legacy `.opus` inputs are counted as audio and losslessly remuxed to the existing `.ogg` output format. Track-count, codec, privacy and full verification checks remain in force.

Cold-to-hot delivery: when the API sets `restoreUnknown`, an inconclusive Gofile page check restores the preserved cold archive just like a missing page. The observed result remains unknown; checksum, size, provider-receipt and uncertain-upload reconciliation checks still apply. Older APIs retain their previous behavior. Temporary podcast check-only jobs without cold storage cannot restore.
