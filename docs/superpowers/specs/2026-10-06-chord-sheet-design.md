# WeddingSong — Chord Sheet — Design Spec

**Date:** 2026-10-06
**Status:** Approved design, pending implementation plan
**Supersedes:** the result view described in `2026-10-05-weddingsong-design.md` §9

## 1. Purpose

Turn the result page into the thing a musician actually reads: **the words down
the page with the chords sitting above the syllable where they change**, and one
unmistakable control at the top to change the key.

What exists today is a grid of chord chips with no words, and two key dropdowns
sitting beside each other. The second one — labelled *"Detected A♭ major.
Wrong?"* — does not transpose; it corrects a mis-detection. Reymark used it to
change the key, which set `key_override = 'G major'` on a song detected as A♭
with 98.2% confidence. The chart did not move (`semitones: 0`) and the chords
were re-spelled against the wrong key, producing `C#` where A♭ major wants `Db`.
Reported as *"I tried to change the key but it's not working."* That is a design
fault, and this redesign removes the trap rather than documenting it.

**Success criteria:**

1. The body of the page is the lyrics.
2. Each chord sits above the word it lands on.
3. Changing the key moves the chords, in one obvious control, with no second
   control that looks like it does the same thing.
4. A song with no lyrics still works, and offers a way to supply them.
5. Nothing that works today stops working: transposition, pitch-shifted audio,
   playback highlighting.

## 2. Scope

**In scope:**

- Lyrics from LRCLIB, from pasted text, or from Whisper transcription
- Word-level chord placement where timings allow, line-level otherwise
- Chord-sheet rendering that wraps correctly on a phone
- A single prominent key control; the override demoted and conditional
- A paste box, reachable whether or not lyrics were found

**Out of scope:**

- Editing individual chords
- Scraping Google or lyrics sites (see §4)
- Forced alignment (see §3)
- Printing/PDF export, ChordPro export, capo suggestions, transposed lyrics

## 3. Constraints

| Constraint | Consequence |
|---|---|
| `MemoryMax=6G`; measured peak today **993 MB** | A new model stage must fit in the remaining headroom |
| Singerist's forced alignment (MMS_FA) wants **7–9 GB** — the step that OOM-killed the desktop on 2026-08-29 | **Forced alignment is rejected.** Word timings come from `faster-whisper`'s own `word_timestamps=True`, which is far cheaper |
| `faster-whisper-small`, `-base`, `-medium` already cached in `~/.cache/huggingface` (2.2 GB) | No model download; inference is offline |
| Service runs as `reymarkfallorina` | It can read that cache |
| LRCLIB coverage measured by Singerist at **57%** on the OPM catalogue | The paste path is not a rare fallback; it is a main route |
| Analysis today takes ~12 s for a 285 s song | Adding transcription must not make that feel broken (§10) |

## 4. Where lyrics come from

Reymark asked for "Google search, there should be lyrics and sites". There is no
build that delivers that reliably:

- Google has no lyrics API; scraping result pages breaks within weeks.
- Genius's official API returns metadata **without** lyrics, by design.
- Musixmatch's free tier returns roughly 30% of a song.
- Lyrics sites forbid scraping and change their markup constantly.

So the same outcome is reached a different way, in this order:

**1. LRCLIB** — a free, purpose-built API for time-synced lyrics, already proven
on this host by Singerist. Queried by title, artist and duration. Returns either
*synced* lyrics (LRC, line-level timestamps) or *plain* lyrics (no timings).

Title and artist are resolved from what ingest already knows: for a URL, yt-dlp's
`title`, `artist` and `uploader` fields; for an upload, ffprobe's container tags,
falling back to the filename. A title like
`Ed Sheeran - Perfect (Official Music Video)` is split on the first hyphen and
stripped of bracketed noise. Duration must match within **±8 s** or it is a
different recording whose timings will not fit — the tolerance Singerist uses.

**2. Pasted text** — the user supplies the words. Always available, always
correct, and the answer to "there should be lyrics and sites": find them
anywhere, paste them here. This is a first-class control, not a last resort.

**3. Whisper** — `faster-whisper`, model `small`, `device="cpu"`,
`compute_type="int8"`, `word_timestamps=True`. Always produces something.
Accuracy on Filipino is poor — Singerist's own stored output shows per-word
confidence of 0.15–0.5 — so its results are labelled in the UI as transcribed,
and the paste box stays offered.

Precedence: an explicit paste always wins. Otherwise LRCLIB, then Whisper.
Whichever is used is recorded and shown, so a wrong word is attributable.

## 5. Timings, and what happens without them

A chord is placed by timestamp, so a lyric line needs a start time.

| Source | Words | Line timings | Word timings |
|---|---|---|---|
| LRCLIB synced | correct | yes | no |
| LRCLIB plain | correct | **no** | no |
| Pasted | correct | **no** | no |
| Whisper | often wrong | yes | yes |

**The rule: synced where possible, static where not.**

- **With line timings**, the sheet is live: it scrolls and highlights during
  playback, as the chord grid does today.
- **Without them**, the sheet is static — correct words, chords placed by
  section, no highlighting. A printed chord sheet does not move either, and is
  still the thing musicians read from. Nothing is silently approximate.

Two alternatives were rejected. Running Whisper underneath pasted text to borrow
its timing skeleton gains sync, but when the line mapping slips the chords land
over the wrong words with no signal that anything is wrong — a confidently wrong
sheet is worse than an honest static one. Forced alignment is the correct
solution and does not fit the memory budget (§3).

## 6. Placing a chord over a word

The core of the feature, and a pure function: chord segments plus lyric lines in,
positioned sheet rows out. No I/O, no model, exhaustively testable.

For each lyric line spanning `[line.start, line.end)`:

1. Select chords whose `start_s` falls within the line, plus the chord already
   sounding at `line.start` if it began earlier (so a line never opens with no
   chord over its first word).
2. For each selected chord, find its anchor in the text:
   - **With word timings:** the word whose `[start, end)` contains the chord's
     start. Chords land on real word boundaries.
   - **Without word timings:** interpolate. `f = (chord.start - line.start) /
     (line.end - line.start)`, take `round(f × len(text))` as a character
     offset, then snap **left** to the nearest word boundary — snapping left
     means a chord arrives at or before its word, which is how a player reads
     ahead.
3. Merge chords landing on the same word, keeping the first.
4. Emit the line as an ordered list of **chunks**: `{chord | None, text}`.

A line with no chords is all text in one chunk. A chord with no line to live in —
an intro, an instrumental break, an outro — becomes a bare chord row between
lines, so no chord is ever dropped from the sheet.

**Transposition reuses what exists.** Chunks hold the same `Chord` values the
grid does; the label is rendered through `format_chord(chord, target_key)` from
`theory/chords.py`. Changing the key re-renders the sheet with no new
transposition logic, and the §6 acceptance table of the original spec still
governs correctness.

## 7. Rendering

Each chunk is one `inline-block`, with the chord on its own line above the text:

```html
<span class="chunk"><b>Ab</b>I found a love </span>
<span class="chunk"><b>Fm</b>for me</span>
```

```css
.chunk { display: inline-block; vertical-align: bottom; white-space: pre; }
.chunk b { display: block; }       /* the chord, above its word */
```

Inline-block is what makes this survive a phone. Absolutely positioning chords
over text looks right at one width and slides out of alignment at every other;
chunks reflow with the text and keep each chord over its own word. A chunk never
splits mid-word because its text carries its own trailing space.

## 8. The key control

The bug in §1 is removed by making the two controls unmistakably different:

- **Changing the key** is one control at the top of the sheet, beside the key
  name — the existing "Play in" selector plus the ± nudge, made prominent. It is
  the only thing that looks like changing the key.
- **Correcting a mis-detection** becomes a small text link, *"not in A♭ major?"*,
  shown **only when `key_confidence < 0.75`**. At 98.2% it would not have
  appeared at all, and the trap could not have been sprung. Clicking it reveals
  the override select.

The spec's rule that detection must be overridable (original §6 rule 8) still
holds: the control exists, it is simply no longer competing for the same intent.

## 9. Data model

Two tables, following the existing normalised pattern:

```sql
CREATE TABLE lyrics (
    song_id   INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    idx       INTEGER NOT NULL,
    start_s   REAL,              -- NULL when the source carried no timings
    end_s     REAL,
    text      TEXT    NOT NULL,
    PRIMARY KEY (song_id, idx)
);

CREATE TABLE lyric_words (
    song_id   INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    line_idx  INTEGER NOT NULL,
    idx       INTEGER NOT NULL,
    start_s   REAL    NOT NULL,
    end_s     REAL    NOT NULL,
    text      TEXT    NOT NULL,
    PRIMARY KEY (song_id, line_idx, idx)
);
```

`songs` gains `lyric_source TEXT` — `'lrclib' | 'pasted' | 'whisper' | 'none'`.

Nullable `start_s` is what carries "static sheet" through the system: one field,
checked in one place, rather than a parallel flag that can disagree with itself.

## 10. Pipeline and timing

Lyrics become a stage after key estimation:

```
ingest → analyze → keyfinder → lyrics → ready
```

LRCLIB is one HTTP request and effectively free. Whisper is not: `small` on CPU
runs at roughly 3–6× real-time, so a 4-minute song costs **40–80 s** on top of
today's 12 s. That is a large change to how the wait feels, so:

- The song reaches `ready` **after chords and key**, exactly as it does now, and
  the sheet appears immediately with whatever lyrics LRCLIB gave.
- When Whisper is needed it runs as a **second stage**, and the page updates in
  place when it lands. The chord sheet is usable the whole time.
- Whisper obeys the same subprocess-with-timeout discipline as `analyze.py`
  (original spec §9 ruling), bounded by `settings.analysis_timeout_s`.

**How the page learns the second stage finished.** The lyrics stage is its own
`jobs` row against the same song, so the existing `GET /api/jobs/{id}` polling
carries it with no new mechanism. `GET /api/songs/{id}` gains `lyrics_job_id`,
null once nothing is pending. The page polls that job exactly as it polls
analysis, and re-fetches the sheet when it reports done. A failed lyrics job
never changes the song's `ready` status — it only sets `lyric_source='none'`.

A new setting, `WEDDINGSONG_WHISPER_MODEL`, defaults to `small` and can be set
to `base` to trade accuracy for speed.

## 11. API

| Method | Path | Change |
|---|---|---|
| `GET` | `/api/songs/{id}` | adds `lyric_source` and a `sheet` object |
| `GET` | `/api/songs/{id}/sheet?target_key=D` | the chord sheet in a key: rows of chunks |
| `PUT` | `/api/songs/{id}/lyrics` | paste lyrics; replaces any existing, sets source `pasted` |
| `DELETE` | `/api/songs/{id}/lyrics` | drop pasted lyrics and fall back |

`GET …/chords` stays exactly as it is. The grid remains the no-lyrics view, so
the existing endpoint and its tests keep their meaning.

Paste request body — JSON, one field, newline-separated lines; blank lines are
kept as stanza breaks:

```json
{"text": "I found a love for me\nDarling just dive right in\n\nWell I found a girl"}
```

A paste carries no timings, so the sheet it produces is static (§5) and the
response reports `"synced": false`. `DELETE` restores whatever LRCLIB or Whisper
had found, re-running neither.

Sheet payload:

```json
{"target_key": "D major", "semitones": 2, "synced": true,
 "lyric_source": "lrclib",
 "rows": [{"start_s": 19.7, "end_s": 26.0,
           "chunks": [{"chord": "D", "text": "I found a love "},
                      {"chord": "Bm", "text": "for me"}]}]}
```

## 12. Error handling

| Case | Behaviour |
|---|---|
| LRCLIB has no match | fall through to Whisper; no error shown |
| LRCLIB is down or slow | one retry, then fall through. Never fails the song |
| LRCLIB returns a stub (< 1 line per 25 s) | treated as no match, per Singerist's measured threshold |
| Duration differs by > 8 s | treated as no match — a different recording's timings will not fit |
| Whisper fails or times out | song is still `ready` with `lyric_source='none'`; the grid plus a paste box is shown |
| Instrumental, no vocals | same as above |
| Pasted text is empty or whitespace | `400`, existing lyrics untouched |
| Pasted text exceeds 64 KB | `413` |
| Lyrics exist but no chord overlaps a line | the line renders as plain text, which is correct |

## 13. Testing

- **Placement** (`theory/sheet.py`) — the highest-value suite, and pure: chords
  anchored to the right word with word timings; interpolated and snapped left
  without them; a chord sounding across a line boundary appearing over the first
  word; two chords on one word merging; instrumental chords surviving as bare
  rows; a line with no chords; an empty lyric set.
- **Transposition through the sheet** — the original §6 acceptance table applied
  to sheet rows, proving the key control moves chord labels and nothing else.
- **LRCLIB client** — synced and plain parsing, no-match, stub rejection,
  duration mismatch, a 503 retried once, malformed LRC lines skipped. All
  against a faked HTTP callable; no network in tests.
- **Metadata resolution** — `Artist - Title (Official Video)` and friends.
- **Whisper wrapper** — shape conversion and timeout, with the model faked;
  one `slow` test doing real transcription of a short clip.
- **API** — paste, replace, delete, the 400/413 cases, and `sheet` reflecting a
  key change.
- **Rendering** — chunks present in the HTML and no absolute positioning, so the
  wrap behaviour cannot silently regress.

## 14. Risks

| Risk | Mitigation |
|---|---|
| Whisper pushes peak memory past the 6 GB cap | Measure before building the stage. `small`/int8 should be ~1–2 GB against 993 MB today, leaving room, but it is measured, not assumed |
| Whisper's Filipino accuracy is poor | Source is labelled in the UI, paste box always offered, LRCLIB tried first |
| LRCLIB coverage lower than hoped | The paste path is designed as a main route, not an edge case |
| Interpolated placement is visibly off on long lines | Snap-left keeps a chord at or before its word; a wrong-but-early chord is readable, a late one is not |
| Transcription makes the wait feel broken | Two-stage: sheet is usable before Whisper finishes (§10) |
