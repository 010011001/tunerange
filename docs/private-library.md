# Private library and transposition identities

Authentication identity comes from the verified Supabase Google sign-in UUID, never an identity supplied by a library request. The live processing database is SQLite; `song_owners` maps each new private song to a UUIDv4 and its owning Auth UUID. The internal integer song ID remains for files, jobs, and maintenance only. `transpositions` allocates a stable UUID for each unique `(song, semitones, drums, vocals)`; its compound foreign key requires the same owner as the song. A repeated transposition returns the same UUID. The metadata ID records a requested chart shift, not proof of a completed audio render, and it is not a bearer credential.

Normal account requests list only owned song rows and must resolve UUIDs through the authenticated owner. Song detail, chords, sheets, audio, job polling and transposition detail all enforce this. Unknown and other-account objects return 404; guests return 401. Existing maintenance-key APIs remain available to the operator; the pre-existing catalog has no account owner and is not exposed to normal accounts. No existing catalog or audio was deleted or automatically assigned.

## Imports, media cache and playback

Private imports are available to active signed-in accounts when the feature flags allow them (`SINGERIST_PRIVATE_UPLOADS_ENABLED` and either `SINGERIST_PRIVATE_UPLOADS_PUBLIC=1` or a pilot allowlist). Uploads require explicit media-rights confirmation; YouTube links require lawful rights and download directly on the worker.

Media is stored only in the shared local content-addressed cache (`TUNERANGE_MEDIA_CACHE_DIR`, default `/mnt/external/runtime/singerist-media-cache`). Originals, rendered variants, instrumentals and cached chord/key analysis are deduplicated by content and referenced by DB rows. R2 holds only short-lived upload transfers (`singerist-private/v1/...`) that the worker deletes after downloading and processing. Playback streams the local file through the authenticated API with Range support and private/no-store/no-referrer headers.

Rows expire at most 48 hours from the original import. Expired media is refused immediately; GC clears local files and cached analysis once no live row references them, and retries any legacy R2 deletion independently. Failed processing tasks are not charged against daily import/render quotas.

Supabase mirrors owned songs, transpositions, jobs, daily usage and media metadata. It stores relative cache keys only (`originals/...`, `variants/...`, `analysis/...`), never absolute filesystem paths. The runtime writer verifies the required Supabase schema before syncing; if `supabase/migrations/20261228000000_singerist_local_media_cache.sql` has not been applied, sync defers safely and retries automatically. The local SQLite database remains authoritative for ownership, admission and queue state.
