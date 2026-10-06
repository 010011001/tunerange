# WeddingSong — Chord Sheet — Design Spec

**Date:** 2026-10-06 (rewritten the same day, see §2)
**Status:** Approved design, pending implementation plan
**Supersedes:** the result view described in `2026-10-05-weddingsong-design.md` §9

## 1. Purpose

Show the words down the page with the chords above them, and one control at the
top that changes the key.

The chord grid the app shows today has no words, and it has two key dropdowns
side by side. The second — *"Detected A♭ major. Wrong?"* — does not transpose;
it corrects a mis-detection. Reymark used it to change key, which set
`key_override = 'G major'` on a song detected as A♭ at 98.2% confidence. Nothing
moved (`semitones: 0`) and the chords were re-spelled against the wrong key,
giving `C#` where A♭ major wants `Db`. Reported as *"I tried to change the key
but it's not working."* That is a design fault. This removes the trap.

**Success criteria:**

1. The body of the page is the lyrics, with each chord above the word it lands on.
2. One control changes the key, and nothing beside it looks like it does the same.
3. Transposed chords are spelled correctly — `F#m` in D major, never `Gbm`.
4. Nothing that works today stops working: detection, the grid, the audio.

## 2. Why this spec is much smaller than its first draft

The first draft fetched lyrics from LRCLIB, transcribed with Whisper when that
missed, and placed chords by matching timestamps. Two facts killed all of it:

**The library is three songs.** Automatic lyrics acquisition exists to save
typing. At three songs that is ninety seconds of work, once, against a Whisper
stage costing 40–80 s per analysis, 1–2 GB against a 6 GB cap, and — on the
measured evidence of Singerist's own stored output, 0.15–0.5 per-word confidence
on Filipino — words that would be corrected by hand anyway.

**Pasted text has no timestamps.** Timestamp-matched placement needs a time for
each lyric line. Pasted lyrics have none, and spreading lines evenly across the
song puts chords over the wrong words wherever there is an intro, a solo or a
pause — discovered mid-performance, which is the worst possible moment.

Both problems disappear if the pasted sheet already has its chords positioned
over the words, because a human did the placement. The app's job becomes
transposing a sheet that is already correct.

## 3. Scope

**In scope:**

- Store a chord sheet (chords over lyrics) against a song
- Parse chord tokens out of it, keeping their column positions
- Transpose every chord into a chosen key, correctly spelled
- Render chords above their words, wrapping safely on a phone
- One prominent key control; the override demoted and conditional
- An endpoint to load a sheet, used by the operator for the three songs and
  exposed as a paste box in the UI

**Out of scope:** LRCLIB, Whisper, transcription, forced alignment, timestamped
lyrics, playback scrolling of the sheet, editing individual chords, ChordPro or
PDF export.

## 4. Where a sheet comes from

The operator finds a chord sheet for each song, checks it, and loads it through
the API. The UI also offers a paste box, so a sheet can be replaced without a
shell.

**Cross-check, not blind trust.** The app already detects chords from audio
independently. A loaded sheet's chord set is compared against the detected set
and a disagreement is reported at load time — not to block the load, but because
two independent sources agreeing is strong evidence both are right, and the one
place they differ is exactly where a human should look. For *Perfect*, detection
produced `Ab Fm Db Eb`; a sheet claiming the same is corroborated.

## 5. Parsing a chord sheet

The input is plain text in the near-universal format: a line of chords, then the
line of lyrics they sit over.

```
        Ab          Fm           Db        Eb
I found a love     for me    darling just dive right in
```

**Deciding what is a chord line.** A line is a chord line when it is non-empty
and **every** whitespace-separated token parses as a chord. One unparseable
token makes it a lyric line. This is deliberately strict: treating a lyric line
as chords would delete the words, while treating a chord line as lyrics merely
shows it verbatim — the cheaper mistake, and a visible one.

A chord token is `root[accidental][quality][/bass]` — `C`, `Am`, `F#m7`,
`Bbmaj7`, `D/F#`, `Csus4`, `N.C.`. Parsing reuses `theory/chords.py`; the token
grammar is the only new piece, and it is the inverse of the existing
`format_chord`.

**Pairing.** A chord line binds to the next non-empty line if that line is
lyrics; otherwise it stands alone — an intro, a turnaround, an instrumental.
Each chord records the **column** at which it starts.

**Output** is a list of rows, each either:
- `ChordRow(chords: [(column, Chord)])` — chords with nothing under them, or
- `LyricRow(text, chords: [(column, Chord)])` — a lyric line and the chords over it

A sheet with no chord lines at all is still valid: it renders as plain lyrics.
A sheet with no lyric lines is a chord chart, which also renders.

## 6. Transposing a sheet

Reuses the existing engine entirely. Each parsed `Chord` goes through
`transpose_chord(chord, semitones)` and is rendered with
`format_chord(chord, target_key)` — the same two functions the grid uses, under
the same ten-row acceptance table from the original spec §6. No new
transposition logic exists, so there is no second implementation to disagree
with the first.

**Columns shift when labels change length.** `Ab` becomes `G`, `F#m` becomes
`Gm` — a chord can get shorter or longer, so column positions are recomputed
after transposing rather than preserved. Rendering (§7) makes this a non-issue
by anchoring chords to words rather than to character columns.

**The source key** is the song's effective key, as now. A sheet does not declare
its own key; it is read in the key the song is in, and transposed from there.

## 7. Rendering

A lyric row becomes a sequence of **chunks**, each an `inline-block` carrying one
chord above one piece of text:

```html
<span class="chunk"><b>Ab</b>I found a love </span>
<span class="chunk"><b>Fm</b>for me</span>
```

```css
.chunk { display: inline-block; vertical-align: bottom; white-space: pre; }
.chunk b { display: block; }        /* the chord, directly above its word */
```

A chunk starts at each chord's column, snapped **left** to the nearest word
boundary so a chord sits at or before its word — which is how a player reads
ahead. Text before the first chord is a chunk with no chord.

Inline-block is what survives a phone. Absolutely positioning chords over text
is correct at exactly one width and slides out of alignment at every other;
chunks reflow with the text and each chord stays over its own word. A chunk
cannot split mid-word because its text carries its own trailing space.

Chord rows render as a single chunk row with no text beneath.

## 8. The key control

The §1 bug is removed by making the two controls unmistakably different:

- **Changing key** is one control at the top of the sheet, beside the key name:
  the existing "Play in" selector plus the ± nudge, made prominent. It is the
  only thing that looks like changing the key.
- **Correcting a mis-detection** becomes a small text link — *"not in A♭
  major?"* — shown **only when `key_confidence < 0.75`**. At 98.2% it would never
  have appeared and the trap could not have been sprung.

The original spec's rule that detection must be overridable (§6 rule 8) still
holds; the control exists, it just no longer competes for the same intent.

## 9. Data model

One table. The raw text is the source of truth and parsing happens on read —
deterministic, cheap, and it means a parser improvement applies to sheets
already loaded.

```sql
CREATE TABLE sheets (
    song_id    INTEGER PRIMARY KEY REFERENCES songs(id) ON DELETE CASCADE,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
```

No migration concerns: `songs` is unchanged, and a song without a row in
`sheets` behaves exactly as it does today.

## 10. API

| Method | Path | Purpose |
|---|---|---|
| `PUT` | `/api/songs/{id}/sheet` | load or replace a chord sheet. Body `{"text": "..."}` |
| `GET` | `/api/songs/{id}/sheet?target_key=G` | the parsed sheet in a key. Also accepts `semitones` |
| `DELETE` | `/api/songs/{id}/sheet` | remove it; the song reverts to the grid |

`GET /api/songs/{id}` gains `has_sheet`. `GET …/chords` is untouched, so the
grid and all its existing tests keep their meaning.

Response:

```json
{"target_key": "G major", "semitones": -1,
 "rows": [{"kind": "lyric",
           "chunks": [{"chord": null, "text": "I "},
                      {"chord": "G", "text": "found a love "},
                      {"chord": "Em", "text": "for me"}]},
          {"kind": "chords",
           "chunks": [{"chord": "C", "text": ""}, {"chord": "D", "text": ""}]}]}
```

## 11. Error handling

| Case | Behaviour |
|---|---|
| Sheet text empty or whitespace | `400`, existing sheet untouched |
| Sheet over 64 KB | `413` |
| No line parses as chords | accepted; renders as plain lyrics, and the load response says so |
| A chord token is unparseable | its line is treated as lyrics and shown verbatim — nothing is silently dropped |
| Song has no sheet | `GET` returns `404`; the UI shows the grid and a paste box |
| Song has no detected key | the sheet renders untransposed, with the existing note explaining why |
| Loaded chords disagree with detected chords | load succeeds; the response reports both sets (§4) |

## 12. Testing

- **Parser** — the highest-value suite, and pure. Chord line versus lyric line;
  a line of real words that happen to look chord-ish (`A`, `Am`, `I`) staying
  lyrics; column capture; chord lines with no lyrics beneath; blank lines;
  `N.C.`; slash chords; tabs; trailing whitespace; a sheet with no chords; a
  sheet with no lyrics; CRLF input.
- **Round trip** — parse then render at zero transposition reproduces the same
  chords over the same words.
- **Transposition through the sheet** — the original §6 acceptance table applied
  to sheet rows, including `C/E → D/F#` and `F#m → Gm`, proving the key control
  moves labels and nothing else.
- **Chunking** — snap-left behaviour, text before the first chord, two chords on
  one word.
- **API** — load, replace, delete, 400/413, `target_key` and `semitones`, and
  the cross-check report.
- **Rendering** — chunks present in the HTML and no absolute positioning, so the
  wrap behaviour cannot silently regress.
- **Key control** — the override is absent above 0.75 confidence and present
  below it.

## 13. Risks

| Risk | Mitigation |
|---|---|
| Real sheets are messier than the clean example | The parser is strict about what counts as chords and falls back to showing a line verbatim, so a surprise is visible rather than destructive. The three real sheets are tested against before this is called done |
| A sheet's chords disagree with the audio | Reported at load (§4) rather than hidden; the operator decides |
| Long lines wrap awkwardly on a phone | Chunks reflow; verified by screenshot at 390 px, as the existing UI was |
| Pasted sheets use a different key from the song | Out of scope by design — the sheet is read in the song's key. If this bites, the fix is a declared key per sheet, not guesswork |
