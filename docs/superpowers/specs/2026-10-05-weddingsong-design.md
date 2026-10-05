# WeddingSong — Design Spec

**Date:** 2026-10-05
**Status:** Approved design, pending implementation plan
**Host:** PlayGrounds (`/mnt/external/Projects/weddingsong`)

## 1. Purpose

Upload a song, get its chords, and change its key — both the chord chart the
musicians read and the audio the singer rehearses against.

The driving need is finding a **singable key**. A song in the original artist's
key is often wrong for the person actually singing it at a wedding. Today that
means either transposing by hand on paper or not bothering. This app makes the
answer one click: pick a key, the chart re-spells itself and the audio comes
back pitched to match.

**Users:** a handful of trusted people — the owner, singers, musicians. Not
public traffic, though the URL is reachable by anyone who has it (see §11).

**Success criteria:**

1. Upload an MP3 or paste a YouTube link; a chord chart appears.
2. The detected key is right, or can be corrected in one click when it is not.
3. Choosing a new key re-spells every chord **correctly**, including slash
   chords and enharmonics (see §6 — this is the part that must be exact).
4. The audio for that key plays, at the original tempo, without sounding
   mangled.
5. The chart follows the playback: the current chord is highlighted.

## 2. Scope

**In scope (v1):**

- Audio file upload (MP3, WAV, M4A, FLAC, OGG)
- YouTube / direct URL ingest
- Automatic chord recognition with timestamps
- Automatic key estimation, with manual override
- Chord-chart transposition by target key or by semitones
- Pitch-shifted audio render of the full mix, tempo preserved
- Synchronised playback: current chord highlighted
- Single-page web UI, reachable over ngrok

**Explicitly out of scope (v1):**

- Vocal removal / karaoke backing tracks (Demucs). Deferred deliberately: it
  is the memory-heavy step that has OOM-killed this machine before, and the v1
  need is rehearsal, not performance. The design leaves room for it as a later
  toggle (§13).
- Manual chord-chart editing, lyrics, beat/bar gridding, MIDI export, capo
  suggestions, user accounts, multi-tenancy.

## 3. Constraints

These are measured facts about the host, not assumptions.

| Constraint | Value | Consequence for the design |
|---|---|---|
| CPU | i7-9700, 8 cores | All inference is CPU-only |
| GPU | AMD RX 6400, **no CUDA** | torch must be the `+cpu` build |
| RAM | 15 GB total, ~9.8 GB available | Service must be memory-capped |
| OOM history | `systemd-oomd` killed the GNOME session 4x in one day when the Singerist worker ran unbounded | Caps are mandatory from first deploy, not later |
| NVMe (`/`) | 116 GB, 68% used | venv and all data live on `/mnt/external` (671 GB free) |
| ngrok | Free tier: **one agent at a time**, reserved domain | The tunnel is *moved*, never doubled; a rival agent fails `ERR_NGROK_334` |
| Python | 3.12.3 | Rules out several chord libraries (§5) |

## 4. Architecture

A standalone Python service. Deliberately **not** built inside Singerist: that
app is being switched off, and building on top of it would mean it could not
stay off, while risking an app that already works.

```
browser ──► FastAPI (127.0.0.1:8800) ──► SQLite (jobs + songs + chords)
                   │
                   └──► worker thread, concurrency 1
                          ingest → analyze → keyfinder   (once per song)
                          transpose → render             (once per key)
```

Analysis runs **once per song**. Transposition is then instant and
re-runnable, because the chords are stored as normalised pitch classes rather
than text (§7) — changing key is arithmetic, not string surgery.

### Five units

Each has one job, a defined interface, and is testable alone.

**1. `ingest`** — accept a file or URL, produce a normalised WAV.

- Validates by **probing the container with ffprobe**, not by trusting the
  file extension or client-supplied MIME type.
- URL fetch via `yt-dlp`, audio-only.
- Normalises to 44.1 kHz mono WAV for analysis; keeps the original file for
  playback and rendering.
- *Depends on:* ffmpeg, ffprobe, yt-dlp.
  *Returns:* `(original_path, analysis_wav_path, duration_s, title)`.

**2. `analyze`** — audio in, chord segments out.

- Wraps `lv-chordia` (§5). Vocabulary: `submission` (~170 chords).
- *Returns:* `[{start_s, end_s, label}]` in JAMS form (`C:maj`, `A:min7`,
  `F#:dim`, `N` for no-chord).
- Parses each JAMS label into `(root_pc, bass_pc, quality)` and keeps the raw
  label for debugging.
- *Depends on:* lv-chordia, torch. The single heaviest step; hard-timeout at
  10 minutes.

**3. `keyfinder`** — chord segments in, key estimate out.

- Estimates the key **from the detected chords**, not from raw chroma. Having
  the harmony already makes this both simpler and more reliable than a
  chroma-only approach: build a duration-weighted pitch-class profile from
  each chord's *tones* (a C major chord held 4 s contributes C, E and G
  weighted by 4), then correlate against the 24 major/minor key profiles.
- Tie-breakers, in order: the final chord of the song (cadence), then the
  first chord. Both are strong tonic indicators in popular music.
- *Returns:* `(key, confidence)`. Confidence is surfaced in the UI, because
  key detection is never certain — see the override requirement in §6.
- *Depends on:* nothing but the chord list. Pure function → trivially testable.

**4. `transpose`** — the correctness-critical unit. Pure functions, no I/O.
See §6 for the rules it must implement.

**5. `render`** — produce pitch-shifted audio.

- One ffmpeg pass using the `rubberband` filter, already present on this host:
  `rubberband=pitch=<2^(n/12)>:pitchq=quality:formant=preserved:transients=crisp`
- `formant=preserved` keeps shifted vocals from sounding like chipmunks;
  `tempo` is left at 1 so duration is unchanged.
- Renders are **cached by `(song_id, semitones)`** — asking for the same key
  twice costs nothing.
- *Depends on:* ffmpeg.

## 5. Why `lv-chordia`

The established chord-recognition packages do not run on this host:

| Library | Blocker |
|---|---|
| `chord-extractor` + Chordino | `requires_python <3.12`; host has 3.12.3. Depends on `vamp`, last released **2015**, cp27 wheels only |
| `madmom` | Last release 2018; incompatible with numpy 2.x |
| `basic-pitch` | Pinned to `tensorflow<2.15.1` |
| `autochord` | TensorFlow-based, unmaintained |

**`lv-chordia`** (MIT, ISMIR 2019, *Large-Vocabulary Chord Transcription via
Chord Structure Decomposition*) fits:

- `requires-python >=3.10`, classifiers through 3.13 — works on 3.12.3
- Needs `torch>=2.13.0`; this host already runs torch **2.13.0+cpu** for
  Singerist, so the CPU wheel is a known-good quantity here
- Weights are **bundled in the package** — 28 MB, 5-model ensemble, no runtime
  download. Inference is fully offline, which suits a home server
- Decomposes recognition into **root + bass + chord type**, so slash chords
  (`C/E`) are first-class. Most alternatives collapse them
- Outputs timestamped JAMS labels — exactly the shape the chart needs
- Actively maintained, CI tests, MIT licence

**Risk:** it is a 14-star repository that has not been run on this machine.

**Mitigation:** the first task in the implementation plan is a throwaway spike
— install into a scratch venv, run one real song, verify the chords and
timings are sane on CPU, and measure wall-clock and peak RSS. If it fails, the
fallback is an in-house librosa-chroma + Viterbi decoder: lower accuracy
(~70% vs ~83%), but no external dependency risk. The decision is made on
evidence before any product code is written.

## 6. Transposition correctness

This is the heart of the app and the thing comparable tools get wrong. It is
specified exhaustively because it must be exact.

### Rules

1. **Chord quality is invariant.** `maj`, `min`, `7`, `maj7`, `min7`, `dim`,
   `aug`, `sus2`, `sus4`, `6`, `9`, … pass through a transposition untouched.
   Only roots and bass notes move. The canonical quality set is whatever
   `lv-chordia`'s vocabulary emits; an unrecognised quality is **passed
   through verbatim rather than erroring**, so a vocabulary change upstream
   can never break transposition.
2. **Roots move by pitch class:** `new_pc = (old_pc + n) mod 12`.
3. **Spelling is chosen from the target key signature, never by lookup
   table.** A naive semitone map produces `Gb` where a musician expects `F#`.
   The rule: derive the target key's seven diatonic spellings from its
   position on the circle of fifths. If the new pitch class is diatonic to the
   target key, use that spelling.
4. **Non-diatonic (chromatic) notes follow the key's accidental direction.** A
   sharp key spells them with sharps, a flat key with flats.
5. **Slash-chord bass notes obey the same rules** as roots.
6. **Choosing the target key from a semitone shift:** prefer the enharmonic
   spelling with the fewest accidentals. For the 6-sharp/6-flat tie (F# vs
   Gb), prefer sharps shifting up and flats shifting down, which is
   conventional practice. An explicit user-chosen target key always wins over
   this heuristic.
7. **Minor keys use the relative-minor signature** (A minor → 0 accidentals,
   not A major's 3 sharps).
8. **The detected key must be user-overridable.** Detection is never perfect,
   and every transposition is relative to the source key — so a wrong
   detection poisons every result downstream. The override is a correctness
   requirement, not a convenience.

### Acceptance table

These cases become the unit-test table. Each must pass exactly.

| From | Shift | To | Required output |
|---|---|---|---|
| C major | +2 | D major | C→D, Am→Bm, F→G, G→A, **Em→F#m** (not Gbm) |
| C major | -1 | B major | C→B, F→E, G→F#, Am→G#m |
| A major | +1 | Bb major | A→Bb, D→Eb, E→F, **F#m→Gm** (not F##m) |
| Eb major | +1 | E major | Eb→E, Ab→A, Bb→B, Cm→C#m |
| G major | +3 | Bb major | G→Bb, C→Eb, D→F, Em→Gm |
| A minor | +3 | C minor | Am→Cm, F→Ab, G→Bb, Dm→Fm |
| C major | +2 | D major | **C/E → D/F#** (slash root and bass both move) |
| Bb major | -2 | Ab major | **Bb/D → Ab/C** |
| C major | 0 | C major | identity — every chord unchanged |
| F major | +6 | B major | F→B, Bb→E, C→F#, Dm→G#m |

Additional invariants to test as properties:

- Transposing by `+n` then `-n` returns the original chord for all 12 roots
  and all supported qualities.
- Transposing by 12 is the identity.
- `N` (no-chord) is never transposed.

### Audio side

Semitone shift `n` → pitch scale factor `2^(n/12)`. Shifts beyond **±6** are
rejected (past half an octave the result is musically meaningless). Shifts of
**±5 or ±6** render but carry a UI quality warning, because rubberband
smearing becomes audible there. The chart itself has no such limit — a chart
can be transposed anywhere.

## 7. Data model (SQLite)

```
songs   (id, title, source_kind, source_ref, original_path, analysis_path,
         duration_s, detected_key, key_confidence, key_override,
         status, created_at)
chords  (song_id, idx, start_s, end_s, root_pc, bass_pc, quality, label_raw)
renders (song_id, semitones, path, created_at)       -- cache
jobs    (id, song_id, stage, status, progress, error, created_at, updated_at)
```

Storing `root_pc` / `bass_pc` / `quality` as normalised fields rather than a
label string is the decision that makes §6 tractable: transposition reads
integers and writes spellings, and never parses text at transpose time.

`key_override`, when set, takes precedence over `detected_key` everywhere.

## 8. API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | the single-page UI |
| `POST` | `/api/songs` | multipart upload → `{job_id}` |
| `POST` | `/api/songs/url` | `{url}` → `{job_id}` |
| `GET` | `/api/jobs/{id}` | `{status, stage, progress, error?}` for polling |
| `GET` | `/api/songs` | list analysed songs |
| `GET` | `/api/songs/{id}` | metadata + full chord list |
| `PATCH` | `/api/songs/{id}` | set `key_override` |
| `GET` | `/api/songs/{id}/chords?target_key=D` | transposed chart. Accepts `target_key` **or** `semitones`; if both are supplied `target_key` wins, per §6 rule 6. Neither means the original key |
| `GET` | `/api/songs/{id}/audio?semitones=2` | pitch-shifted audio; renders on demand, then cached |
| `DELETE` | `/api/songs/{id}` | remove song, renders and scratch files |

## 9. UI

One page, no build step: FastAPI + Jinja2 templates + vanilla JS. A home
server should not need an npm toolchain kept alive to serve one page.

Three states on the same page:

1. **Empty** — drop zone plus a URL field.
2. **Working** — stage and progress, polled from `/api/jobs/{id}`. Honest
   stage names (`fetching`, `normalising`, `finding chords`, `estimating
   key`), because chord analysis takes minutes on CPU and a silent spinner
   reads as a hang.
3. **Result** — detected key with its confidence and a correction control; a
   key selector (target key *or* ±semitones); the chord chart; an audio
   player.

The chart and audio stay in sync by timestamp: a `timeupdate` handler on the
`<audio>` element highlights the chord segment containing the current time.
Clicking a chord seeks to it — which is what makes the thing usable for
rehearsal rather than just informative.

## 10. Error handling

| Case | Behaviour |
|---|---|
| Not actually audio (extension spoofed) | ffprobe rejects it → `415` with a plain-language message |
| File over 50 MB | `413` |
| URL fetch fails (removed, geo-blocked, private) | job fails with yt-dlp's reason, phrased for a human |
| Analysis exceeds 10 min | job killed, marked failed, scratch cleaned |
| Queue over 5 pending | `429` — protects the CPU |
| Shift outside ±6 | `400` |
| Service killed (OOM) mid-job | on startup, jobs still marked `running` are reconciled to `failed` — otherwise they hang forever |
| Disk full | job fails with a clear message; scratch is cleaned on both success and failure |

Guardrails chosen because the URL is unauthenticated: the size cap, the type
allowlist and the queue-depth limit bound what a stranger with the link can
cost the server, without putting a password in front of the band.

## 11. Deployment

- **Code:** `/mnt/external/Projects/weddingsong`
- **venv:** `.venv` on the external disk — torch is ~2.5 GB and the NVMe is
  68% full
- **Port:** `8800` on `127.0.0.1` (verified free; 8787 is tradingbot, 4000
  Singerist, 5678 n8n, 8000 Supabase, 11434 Ollama)
- **Unit:** `weddingsong.service`, `User=reymarkfallorina`,
  `RequiresMountsFor=/mnt/external`
- **Memory caps, from the first deploy:** `MemoryHigh=4G`, `MemoryMax=6G`,
  `MemorySwapMax=4G`. Sized for torch CPU inference with 28 MB of weights —
  well under Singerist's 7G/9G, which had to cover Demucs plus forced
  alignment. The cap means a runaway job is killed rather than the desktop.
- **Scratch:** `/mnt/external/Projects/weddingsong/data/work`, never `/tmp`
  (which lives on the near-full NVMe)

### ngrok cutover

Order matters, because the free tier admits one agent at a time against a
reserved domain:

1. `systemctl --user stop tradingbot-ngrok.service` — releases the domain.
   The `tradingbot-paper` container keeps running and keeps trading.
2. Wait for the old session to drop, or the new agent fails `ERR_NGROK_334`.
3. Start `weddingsong-ngrok.service` → `ngrok http 8800`, with a
   wait-for-port `ExecStartPre` copying the `tradingbot-wait-dashboard`
   pattern, so the tunnel never advertises a URL that answers 502.

The public URL stays the same reserved `*.ngrok-free.dev` domain, pointed at a
new target. Reverting is symmetrical: stop `weddingsong-ngrok`, start
`tradingbot-ngrok`.

### Singerist

`systemctl stop singerist-api singerist-worker` — stopped now to free RAM and
CPU, left **enabled** so a reboot restores them. No data is touched.

## 12. Testing

TDD throughout, per `superpowers:test-driven-development`.

- **`transpose`** — table-driven tests from the §6 acceptance table, plus the
  round-trip and identity properties across all 12 roots x all supported
  qualities. Pure functions, so this is fast and exhaustive. This is the
  highest-value test suite in the project.
- **`keyfinder`** — synthetic chord sequences with known keys (I-V-vi-IV in
  all 12 majors, i-iv-v in all 12 minors), plus cadence tie-break cases.
- **`ingest`** — rejects a renamed non-audio file; accepts each supported
  format; enforces the size cap.
- **`render`** — asserts the ffmpeg command is built correctly for a given
  semitone shift, and that output duration matches input (tempo preserved).
- **Integration** (`-m slow`) — full pipeline over a short real clip,
  following the `slow` marker convention already used in the Singerist worker.
- **API contract** — endpoint shapes and status codes for each §10 case.

## 13. Risks and future work

| Risk | Mitigation |
|---|---|
| `lv-chordia` unverified on this host | Spike first, before product code. Fallback: librosa chroma + Viterbi |
| Accuracy on OPM / Filipino wedding repertoire — the model is trained on Western pop | Key override ships in v1; chord-chart editing is the v2 answer if detection proves weak on real material |
| Analysis slow on CPU (expect minutes) | Honest progress UI; renders cached; queue depth 1 |
| torch install size and time | External disk, CPU-only wheel index |

**Deferred, in rough priority order:** vocal removal via Demucs for true
backing tracks; manual chord-chart correction; beat and bar gridding for a
more readable chart; lyrics alignment (Singerist already solves this and the
code could be lifted); MIDI or ChordPro export; capo suggestions for guitar.
