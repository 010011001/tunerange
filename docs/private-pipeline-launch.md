# Singerist private processing

## Architecture

Private songs are identified by owner-scoped UUIDs; the live processing database
is SQLite. Media is stored in a shared local content-addressed cache, not in
cloud object storage.

- **Uploads:** the browser streams the file to local staging. The server verifies
  it and uploads it to Cloudflare R2 only as a temporary transfer object
  (`singerist-private/v1/{user}/{song}/{object}.{suffix}`). The worker downloads
  the transfer into the local cache, verifies size and SHA-256, then deletes the
  transfer once processing is terminal. R2 is never used for playback.
- **YouTube links:** the worker downloads the audio directly into the local
  cache. No R2 object is created. Only lawful links the user has rights to
  process are accepted; the API requires explicit rights confirmation.
- **Local cache:** `TUNERANGE_MEDIA_CACHE_DIR` (default
  `/mnt/external/runtime/singerist-media-cache` for the live data directory,
  otherwise `<data_dir>/media-cache`). Layout uses content hashes:
  `originals/<sha[:2]>/<sha>.<suffix>`, `variants/<sha[:2]>/<sha>/v1/<shift>/<drums>-<vocals>.mp3`,
  and `analysis/<sha[:2]>/<sha>/v1/chords.json`. Keys are validated relative
  lowercase paths; traversal, absolute paths and symlink escapes are refused.
  Files are deduplicated by content and live in `0700` directories/`0600` files.
  A shared file is removed only when no live media row references it. Legacy
  R2-backed rows are lazily materialized into the local cache on first use,
  and the old R2 object is removed on a best-effort basis.
- **Playback:** authenticated account-scoped requests stream the local file with
  Range support via `FileResponse`. Responses are private/no-store and carry
  `Referrer-Policy: no-referrer`. Expired or unowned media returns 404/410/401
  as appropriate and is never redirected to R2.
- **Metadata:** Supabase mirrors private metadata with relative `cache_key` and
  `last_used_at` values only; absolute local paths are never written. The cloud
  writer checks the required schema before syncing. If the Supabase migration
  below has not been applied, sync is safely deferred with
  `Metadata schema migration required` and retried automatically; local
  playback and processing continue.

## Implemented safeguards

- Google sign-in and account/profile/free-plan provisioning in Supabase.
- Private local song IDs and transposition IDs; compound owner checks,
  account-scoped job lookup, non-public old catalog.
- Durable local queue with one warm worker per queue and on-demand scaling up
  to `TUNERANGE_MAX_CONCURRENCY` (2 on the live server). Legacy/private
  processing and alignment share the heavy-operation gate, so at most two
  expensive jobs run at once. Max five private reserved/queued/running jobs,
  max one active job per signed-in user, UTC-day limits of 3 new imports and 6
  new renders. While a request waits, its status view reports its queue
  position and explains the high request volume; a full queue returns a
  high-volume/queue-full message. Idempotent cache hits are free and failed tasks release usage.
  Maximum 24 attempts/day; 8 GiB managed-media safety cap. Raw upload requires
  canonical Origin, session, explicit media rights, length, 50 MiB cap and
  validated audio-only format and duration <= 600 seconds.
- Media retention is at most 48 hours from the original import. Expired media
  is refused immediately and cleaned by GC, including local cache files,
  cached analysis and terminal R2 transfer objects. Reference counting keeps
  shared cache entries until every live reference expires.
- Per-user/song/shift/vocals caching, deletion outbox state and GC, status
  polling and refresh recovery. Browser recordings and selected-song controls
  are retained locally in the browser.
- Instrumental (`vocals=off`) variants are separated on demand with cached
  Demucs weights, cached locally, and serve all pitch shifts without
  re-uploading or re-separating. Failed separation is not charged.
- `/admin` aggregate dashboard and `/api/private/admin/metrics` gated by
  maintenance key or explicit allowlist of authenticated UUIDs. No automatic
  admin account.
- Five Supabase metadata tables: `songs`, `transpositions`, `media_objects`,
  `processing_jobs`, `daily_usage`. RLS enabled; anonymous reads and client
  writes denied; media keys backend-only. Local SQLite remains authoritative
  for admission, queueing and ownership; Supabase is an idempotent mirror.
- Lyrics and alignment: lyrics are saved with provenance (LRCLIB, lyrics.ovh,
  or manual), and force-sync aligns supplied/uploaded lyrics locally against
  the recording. Provider timestamps are never used for chord placement.

## Deployment / launch checklist

1. Apply `supabase/migrations/20261228000000_singerist_local_media_cache.sql`
   with a role that can run DDL on the dedicated Supabase project (not the
   restricted runtime role). This adds `cache_key`/`last_used_at`, allows
   `songs.source_kind = 'url'`, and relaxes the legacy `object_key` constraint.
   Until applied, cloud metadata sync defers safely and metrics report
   `metadata_schema_ready = false`; the feature still works locally.
2. Ensure the service user can read/write `TUNERANGE_MEDIA_CACHE_DIR` (or the
   default path) and that it is on the external disk, not `/tmp`. Check the
   systemd unit has no `ProtectSystem`/`ReadWritePaths` restriction blocking it.
3. The existing R2 credentials are only used for temporary upload transfers.
   Keep the prefix-scoped key/validator and optionally retain a 2-day
   prefix-lifecycle cleanup backstop for `singerist-private/v1/`; no bucket CORS
   or public bucket URL is required for local playback.
4. Connect Supabase metadata with a least-privilege runtime role (no
   service-role exposure): read plan/entitlement, limited writes on app-owned
   metadata tables/privacy tables. Configure TLS verification and secrets in
   `.env`. The local queue remains authoritative. Run a sync check.
5. Pilot with an audio file the owner has permission to process (not an
   external URL): validate upload transfer deletion, local cache files and
   permissions, real chord analysis, pitch-shift render, local playback with
   Range requests, quota/free-cache reuse, retry, expiry/GC and analysis cache
   reuse. Re-run after enabling public accounts with an accurate privacy notice
   covering retention and deletion.
6. Enable the relevant flags only after the checklist passes:
   `SINGERIST_PRIVATE_UPLOADS_ENABLED=1`, and for all active signed-in accounts
   `SINGERIST_PRIVATE_UPLOADS_PUBLIC=1` (or list pilot UUIDs in
   `SINGERIST_PRIVATE_UPLOADS_PILOT_USER_IDS`). Add an explicit admin UUID with
   owner approval for dashboard access. No paid plan or new cloud service is
   required.
7. Only lawful user uploads and YouTube links are allowed. Keep the legal
   notice accurate before enabling public accounts.
