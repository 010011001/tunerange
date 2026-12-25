# Plan — any upload/link → verified lyrics → force-synced chords → transpose

Date: 2026-12-25

## Verified current capabilities (evidence)

### 1. Chord detection already works
- `src/tunerange/analyze.py` runs **lv-chordia** (`chord_recognition`, dictionary `submission`) in a child process and returns time-stamped `ChordSegment`s.
- `src/tunerange/jobs.py:_run_stages` saves those segments and runs `estimate_key` for every ready song, upload or URL.
- `src/tunerange/theory/transpose.py` transposes by pitch-class arithmetic; no re-detection is needed per key.
- Evidence:
  - `tests/test_analyze.py::test_real_inference_on_a_synthetic_c_major_clip` passes (real lv-chordia inference).
  - Production DB: **11 songs with detected charts, 1,090 chord segments, 11 detected keys**.

So the answer to “is there something that can know the chords so we can transpose soon?” is **yes — already installed and running**. It is an audio chord detector, not a published-chord database.

### 2. Force sync exists, but is restricted
- `src/tunerange/alignment.py` runs local **stable-ts + faster-whisper** forced alignment of supplied text against this recording, producing word timings (`validate_timings`).
- `alignment.sheet_rows` places each detected chord over the word where it is sounding, only when the word was timed on this audio.
- Model present and ready (`alignment.available(data) == True`); one completed alignment in DB (`song 13`).
- Gaps:
  - `private_pipeline.reserve_alignment` currently requires `source_kind == "upload"`: **URL songs can never be aligned**.
  - Alignment is only triggered from the browser after opening/saving, not as a pipeline stage after lyrics are saved.
  - `song 14` (Tribes) has two failed alignments; needs clearer diagnostics/retry, and wrong lyric/version or language is the likely cause.

### 3. Lyrics lookup exists and is persisted
- LRCLIB search by `track_name` + `artist_name`, strict title/artist match, ≤5 s duration, plain text accepted; accepted lyrics saved with `lrclib_id` and trigger alignment.
- Manual paste/upload (TXT/LRC/JSON) works and persists.
- Gaps:
  - Only one automatic source (LRCLIB). `song 15` (acoustic) has no LRCLIB entry within 5 s.
  - Metadata orientation can still invert filenames (`song 16`: artist/track swapped).
  - Text-only lyrics are accepted from LRCLIB only with a duration match; there is no multi-source candidate list or validation/confirm step for text-only results.

## Target flow

```
Upload file or YouTube URL
  → ingest audio + canonical metadata (title, artist, duration)
  → lyric search cascade (title + artist exact, any source)
  → validate identity/length, show source, persist chosen lyrics
  → queue forced alignment against this recording
  → map detected chord segments onto timed words
  → serve aligned sheet; transpose by semitones/key
  → on any failure: keep lyrics + chord reference separate and editable
```

## Implementation plan

### Phase 1 — Canonical metadata
- Persist `title`, `artist`, `track`, `duration` from trusted sources in priority order:
  1. yt-dlp metadata (`artist`/`creator`, `track`, `title`)
  2. embedded tags (`ffprobe`), including private imports (already added)
  3. filename parser, supporting both `Artist - Title` and `Title - Artist`; if ambiguous, resolve orientation by checking which candidate matches lyric search metadata, or ask the user.
- Backfill/reconcile existing songs; never silently write swapped artist/track.
- Acceptance: a known set of uploads/URLs yields correct artist/track; existing song 16 corrected.

### Phase 1.5 — Lyric-search cleanup (title / artist normalization)
Keep the original display title as metadata, but derive clean search fields for lyric lookup.
- Separate `raw_title` / `raw_artist` from `search_title` / `search_artist`.
- Strip performance/edition descriptors only for search:
  - bracketed or trailing forms of **Live, Acoustic, Official Music Video, Official Lyric Video, Lyrics, Audio, Visualizer, Performance, Studio, Remastered, Radio Edit, Edit, Mix, Version, Demo, Unplugged, Instrumental, Karaoke**.
  - patterns with `- Live`, `(Live at ...)`, `[Official Video]`, `(Remastered 2011)`, etc.
  - trailing featured credits (`feat.`, `ft.`, `featuring`, `with`) from the title; normalize artist to the primary artist for matching while preserving featured names in display metadata.
- Strip channel noise from artist (`- Topic`, `VEVO`, `Official`) and normalize punctuation/case/Unicode for comparison only.
- Resolve title/artist orientation (`Artist - Title` vs `Title - Artist`) before cleanup; use tags/YouTube metadata first, then candidate matching.
- Examples:
  - `When I Say Your Name (Acoustic) - Victory Worship` → title `When I Say Your Name`, artist `Victory Worship`.
  - `Victory Worship - Tribes (Official Music Video)` → title `Tribes`, artist `Victory Worship`.
  - `ULTI AGAD - Grizzy Bub (Official Lyric Video)` → title `ULTI AGAD`, artist `Grizzy Bub`.
  - `Song - Live` → title `Song`; matches a studio or live LRCLIB entry by base title + artist.
- Matching rule: **base title and artist must match**; qualifier differences (Live/Acoustic/etc.) do not reject a candidate. When several match, rank closest duration/qualifier, but do **not** hard-reject solely on duration once cleaned title + artist match. Lyrics correctness has priority over exact recording length.
- Lyrics text cleanup: strip LRC timestamps/header tags, provider annotations/section noise if not sung, and HTML entities; keep actual words/line breaks intact for alignment.

### Phase 2 — Multi-source lyric search + verification
- Provider adapters returning a common candidate shape: `{title, artist, duration, text, synced?, source, url}`.
- Search order (all queried using `search_title` + primary `search_artist`):
  1. **LRCLIB** — primary, no key.
  2. **lyrics.ovh** — free plain-text fallback by artist/title.
  3. Additional free sources as approved (e.g. Genius metadata/manual only; no scraping where ToS forbids it).
  4. **Manual paste/upload** — always available.
- Validation before auto-save:
  - normalized/cleaned base title and artist match expected metadata;
  - reject instrumental / clearly mismatched tracks;
  - duration used as ranking/tie-break (and to prefer exact recording), not a hard gate after base title + artist match;
  - text-only candidates are valid (no synced timestamps required; force sync supplies timings later).
- Show source and candidate; auto-save accepted match; save permanently (`lyrics`, `source`, `lyrics_confirmed`, `source_id`).
- Never use provider line timestamps for chord placement.
- Acceptance: catalog variants (`Live`, `Acoustic`, official video titles) reuse the same cleaned search metadata; songs with text-only matches still get saved lyrics; title/artist correctness is enforced; saved lyrics are never re-fetched.

### Phase 3 — Force sync for every source
- On lyrics save (auto or manual), queue an alignment job for both uploads and URLs with local audio.
- Remove the `source_kind == "upload"` restriction; align against the stored/streamable original audio.
- Keep the single worker gate and per-user limits; report queued/running/done/failed status in UI.
- If alignment fails: show lyrics and chord chart separately, allow edit + retry, no fake sheet.
- Acceptance: upload and YouTube song with saved lyrics produces an aligned sheet whose chord names are from the recording; transpose changes chord names by semitones.

### Phase 4 — Chords and transpose
- Keep **lv-chordia** detection as the automatic source of chords.
- Keep `theory/transpose.py` arithmetic transposition for detected and aligned charts.
- Pasted/imported chord sheets remain source-of-truth.
- Optional follow-up: detector quality pass (tuning, chord vocabulary, key confidence) only if spot checks show wrong chord names; transposition does not require a new detector.

## Test/verification plan
- Unit: metadata extraction both title orientations; provider adapter candidate validation; alignment gating and sheet mapping.
- Integration: mocked lyric provider + fake aligner → saved lyrics → queued alignment → aligned sheet; failed alignment → 404 sheet + separate views.
- Slow: real lv-chordia test (already exists); optional one real stable-ts alignment fixture.
- E2E browser: upload file and add URL, confirm lyrics saved, transpose, verify chord labels move by semitones.
- DB/reporting: songs ready with chart key, songs with saved lyrics by source, aligned vs failed.

## Risks / constraints
- No free API of official published chord charts; automatic chords are audio-detected.
- Lyrics provider licensing/ToS: keep adapters explicit and avoid illegal scraping.
- CPU cost: one heavy worker; lyric lookup + alignment must stay queued and bounded.
- Alignment accuracy depends on correct lyric version; text-only is alignable only if words match the recording.
- URL audio must remain locally accessible for alignment (private storage lifecycle).
