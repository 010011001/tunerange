# Chord Sheet Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show a song's lyrics with its chords above the words, and transpose the whole sheet from one key control at the top.

**Architecture:** A pasted chord sheet is stored as raw text and parsed on read. Parsing yields rows of positioned chords plus lyric text; rendering turns a row into `inline-block` chunks, each carrying one chord above one piece of text. Transposition reuses `theory/transpose.py` and `theory/chords.py` unchanged, so there is only ever one implementation of what a chord is called in a given key.

**Tech Stack:** Python 3.12, FastAPI, SQLite, vanilla JS. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-10-06-chord-sheet-design.md`

## Global Constraints

- No new runtime dependencies. The sheet feature is pure Python plus what is already installed.
- Transposition goes through `transpose_chord()` and `format_chord()` from `src/weddingsong/theory/`. **No second transposition implementation may be written.** The ten-row acceptance table in `tests/test_transpose.py` governs correctness.
- Sheet text cap **64 KB**; empty or whitespace-only is a `400`.
- `GET /api/songs/{id}/chords` and its tests are untouched: the grid remains the no-sheet view.
- The override control is rendered **only when `key_confidence < 0.75`**.
- Tabs are expanded to 4 spaces before any column arithmetic.
- Run tests with `.venv/bin/pytest`; the venv is the production one at `/mnt/external/Projects/weddingsong/.venv`, symlinked into the worktree.
- Commit after every task. Never push to `main`.

## Review Focus

Five things real pasted sheets will do that the happy path does not. Each has a test pinned to the task that owns the code.

1. **Section markers** — `[Verse 1]`, `(Chorus)`, `Bridge:` appear in almost every real sheet. They must survive as visible text, never be parsed as chords or silently dropped. → Task 1.
2. **Tabs instead of spaces** — a tab is one character but displays as several, so column arithmetic silently misplaces every chord after it. → Task 1.
3. **A chord column past the end of its lyric line** — a trailing chord over the last word, or a chord line longer than the words beneath it. Must not raise or drop the chord. → Task 2.
4. **A lyric line that is a bare chord-shaped word** — a line reading just `A` or `Am`. It will be read as chords; the damage must be limited to that line rather than swallowing the line beneath it. → Task 1.
5. **CRLF line endings** — pasting out of a browser or a Windows editor. A stray `\r` would otherwise end up inside chord tokens and inside rendered text. → Task 1.

---

## File Structure

```
src/weddingsong/theory/sheet.py       parse + chunk a chord sheet (pure, no I/O)
src/weddingsong/db.py                 + sheets table and 3 queries
src/weddingsong/ingest.py             + log yt-dlp's stderr before discarding it
src/weddingsong/app.py                + PUT/GET/DELETE sheet endpoints
src/weddingsong/templates/index.html  + sheet view, reworked key control
src/weddingsong/static/app.css        + chunk styles
src/weddingsong/static/app.js         + sheet rendering, key control wiring
tests/test_sheet.py                   new — the parser and chunker
tests/test_db.py                      + sheets storage
tests/test_ingest.py                  + the logging fix
tests/test_api.py                     + the three endpoints
tests/test_ui_assets.py               + markup contract
```

`theory/sheet.py` is pure on purpose: it is where the correctness lives, and it must be testable without a database, a server or a browser.

---

### Task 1: Parse a chord sheet into rows

**Files:**
- Create: `src/weddingsong/theory/sheet.py`
- Test: `tests/test_sheet.py`

**Interfaces:**
- Consumes: `Chord`, `NO_CHORD` from `weddingsong.theory.chords`; `NATURAL_PC` from `weddingsong.theory.notes`.
- Produces:
  - `PositionedChord(column: int, chord: Chord)` frozen dataclass
  - `SheetRow(kind: str, text: str, chords: tuple[PositionedChord, ...])` frozen dataclass; `kind` is `"lyric"` or `"chords"`
  - `parse_chord_token(token: str) -> Chord | None`
  - `is_chord_line(line: str) -> bool`
  - `parse_sheet(text: str) -> list[SheetRow]`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_sheet.py
import pytest

from weddingsong.theory.chords import Chord
from weddingsong.theory.sheet import (
    PositionedChord, SheetRow, parse_chord_token, is_chord_line, parse_sheet,
)


@pytest.mark.parametrize("token,expected", [
    ("C", Chord(0, "maj", None)),
    ("Am", Chord(9, "min", None)),
    ("F#m7", Chord(6, "min7", None)),
    ("Bbmaj7", Chord(10, "maj7", None)),
    ("D/F#", Chord(2, "maj", 6)),
    ("Csus4", Chord(0, "sus4", None)),
    ("G7", Chord(7, "7", None)),
    ("Cm7b5", Chord(0, "hdim7", None)),
    ("Dsus2", Chord(2, "sus2", None)),
    ("Ebdim", Chord(3, "dim", None)),
    ("Aaug", Chord(9, "aug", None)),
])
def test_parses_real_chord_tokens(token, expected):
    assert parse_chord_token(token) == expected


def test_parses_the_tokens_from_the_three_real_songs():
    # Detected on the live service for the three wedding songs.
    for token in ("Gb", "Db", "Ebm", "Cb", "Gb/Bb", "Ebm7",
                  "Ab", "Eb/G", "Fm", "Cm", "Bbm", "Ab/C", "Fm7",
                  "C", "Dsus4", "D", "C/E", "G", "Am", "G/B", "Am7",
                  "Cmaj7", "Em7", "Gsus2", "Em"):
        assert parse_chord_token(token) is not None, token


def test_unknown_or_non_chord_tokens_are_rejected():
    for token in ("love", "Darling", "and", "Be", "Add", "Can", "I",
                  "[Verse", "1]", "x", "", "H", "Cfoo", "Am9zzz"):
        assert parse_chord_token(token) is None, token


def test_no_chord_markers_parse():
    assert parse_chord_token("N.C.").is_no_chord
    assert parse_chord_token("NC").is_no_chord


def test_a_line_is_chords_only_when_every_token_is_a_chord():
    assert is_chord_line("C   Am   F   G")
    assert is_chord_line("  Ab      Fm   Db/F  ")
    assert not is_chord_line("I found a love for me")
    assert not is_chord_line("C   Am   darling   G")
    assert not is_chord_line("")
    assert not is_chord_line("   ")


def test_section_markers_are_never_chords():
    # Review Focus #1: every real sheet has these.
    for line in ("[Verse 1]", "[Chorus]", "(Bridge)", "Verse:", "Chorus",
                 "[Instrumental]", "x2"):
        assert not is_chord_line(line), line


def test_section_markers_survive_as_visible_text():
    rows = parse_sheet("[Chorus]\nC   G\nI found a love")
    assert rows[0] == SheetRow("lyric", "[Chorus]", ())


def test_chord_line_pairs_with_the_lyric_line_under_it():
    rows = parse_sheet("C       Am\nI found a love")
    assert len(rows) == 1
    row = rows[0]
    assert row.kind == "lyric"
    assert row.text == "I found a love"
    assert row.chords == (PositionedChord(0, Chord(0, "maj", None)),
                          PositionedChord(8, Chord(9, "min", None)))


def test_chord_line_with_nothing_under_it_stands_alone():
    rows = parse_sheet("C   Am   F   G\n\nC   G")
    assert [r.kind for r in rows] == ["chords", "chords"]
    assert rows[0].text == ""


def test_two_chord_lines_in_a_row_do_not_swallow_each_other():
    rows = parse_sheet("C   Am\nF   G\nI found a love")
    assert rows[0].kind == "chords"
    assert rows[1].kind == "lyric"
    assert rows[1].text == "I found a love"


def test_lyrics_with_no_chords_are_kept():
    rows = parse_sheet("I found a love\nfor me")
    assert [r.text for r in rows] == ["I found a love", "for me"]
    assert all(r.chords == () for r in rows)


def test_blank_lines_are_dropped():
    rows = parse_sheet("\n\nC   Am\nI found a love\n\n\n")
    assert len(rows) == 1


def test_tabs_are_expanded_before_columns_are_measured():
    # Review Focus #2: a tab is one character but displays as several, so
    # without expansion every chord after it lands in the wrong place.
    rows = parse_sheet("C\tAm\nI found a love for me")
    assert rows[0].chords[0].column == 0
    assert rows[0].chords[1].column == 4


def test_crlf_input_parses_cleanly():
    # Review Focus #5: pasting out of a browser.
    rows = parse_sheet("C       Am\r\nI found a love\r\n")
    assert rows[0].text == "I found a love"
    assert "\r" not in rows[0].text
    assert rows[0].chords[1].chord == Chord(9, "min", None)


def test_a_bare_chord_shaped_lyric_line_does_not_swallow_the_next_line():
    # Review Focus #4: a line reading just "A" is read as chords, but the
    # damage must stop there.
    rows = parse_sheet("A\nI found a love")
    assert rows[0].kind == "lyric"
    assert rows[0].text == "I found a love"
    assert len(rows) == 1


def test_empty_sheet_is_empty():
    assert parse_sheet("") == []
    assert parse_sheet("\n\n  \n") == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_sheet.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'weddingsong.theory.sheet'`

- [ ] **Step 3: Write `src/weddingsong/theory/sheet.py`**

```python
"""Parse a chord sheet - chords on one line, the words they sit over on the
next - into rows this app can transpose and render.

The parser is deliberately strict about what counts as a chord line. Reading a
lyric line as chords would delete the words; reading a chord line as lyrics
merely prints it verbatim. The second mistake is cheap and visible, so the
rules favour it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .chords import NO_CHORD, Chord
from .notes import NATURAL_PC

TAB_WIDTH = 4

# Display suffix -> internal quality. The inverse of chords.QUALITY_DISPLAY,
# plus the spellings real sheets actually use.
SUFFIX_QUALITY: dict[str, str] = {
    "": "maj", "maj": "maj", "M": "maj",
    "m": "min", "min": "min", "-": "min",
    "dim": "dim", "o": "dim", "°": "dim",
    "aug": "aug", "+": "aug",
    "7": "7", "maj7": "maj7", "M7": "maj7", "Δ7": "maj7",
    "m7": "min7", "min7": "min7", "-7": "min7",
    "dim7": "dim7", "o7": "dim7",
    "m7b5": "hdim7", "ø7": "hdim7", "m7-5": "hdim7",
    "mmaj7": "minmaj7", "mMaj7": "minmaj7", "m(maj7)": "minmaj7",
    "6": "maj6", "m6": "min6",
    "9": "9", "maj9": "maj9", "M9": "maj9", "m9": "min9",
    "sus": "sus4", "sus2": "sus2", "sus4": "sus4",
    "2": "sus2", "4": "sus4", "5": "5",
    "add9": "add9", "add2": "add2", "add4": "add4",
    "7sus4": "7sus4", "9sus4": "9sus4",
    "11": "11", "13": "13", "m11": "min11", "m13": "min13",
    "7b5": "7b5", "7#5": "7#5", "7b9": "7b9", "7#9": "7#9", "6/9": "6/9",
}

_NO_CHORD_TOKENS = frozenset({"N.C.", "NC", "n.c.", "nc"})
_ROOT = re.compile(r"^([A-G])([#b]?)(.*)$")


def _note_pc(note: str) -> int | None:
    m = re.fullmatch(r"([A-G])([#b]?)", note)
    if not m:
        return None
    offset = {"": 0, "#": 1, "b": -1}[m.group(2)]
    return (NATURAL_PC[m.group(1)] + offset) % 12


def parse_chord_token(token: str) -> Chord | None:
    """Parse one chord token, or return None if it is not a chord.

    Strict by design: an unrecognised suffix is a rejection, not a pass-through,
    because the result decides whether a whole line is chords or lyrics.
    """
    token = token.strip()
    if not token:
        return None
    if token in _NO_CHORD_TOKENS:
        return NO_CHORD

    head, slash, bass_part = token.partition("/")
    m = _ROOT.match(head)
    if not m:
        return None
    root_pc = _note_pc(m.group(1) + m.group(2))
    if root_pc is None:
        return None

    quality = SUFFIX_QUALITY.get(m.group(3))
    if quality is None:
        return None

    bass_pc = None
    if slash:
        bass_pc = _note_pc(bass_part)
        if bass_pc is None:
            return None
        if bass_pc == root_pc:
            bass_pc = None

    return Chord(root_pc, quality, bass_pc)


@dataclass(frozen=True)
class PositionedChord:
    column: int
    chord: Chord


@dataclass(frozen=True)
class SheetRow:
    kind: str                                  # "lyric" | "chords"
    text: str                                  # "" for a chords row
    chords: tuple[PositionedChord, ...] = ()


def _positions(line: str) -> tuple[PositionedChord, ...] | None:
    """Positioned chords for a line, or None if it is not a chord line."""
    if not line.strip():
        return None
    found: list[PositionedChord] = []
    for m in re.finditer(r"\S+", line):
        chord = parse_chord_token(m.group())
        if chord is None:
            return None
        found.append(PositionedChord(m.start(), chord))
    return tuple(found)


def is_chord_line(line: str) -> bool:
    return _positions(line.expandtabs(TAB_WIDTH)) is not None


def parse_sheet(text: str) -> list[SheetRow]:
    """Turn sheet text into rows of chords and lyrics."""
    lines = [l.expandtabs(TAB_WIDTH)
             for l in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]

    rows: list[SheetRow] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        positioned = _positions(line)
        if positioned is None:
            rows.append(SheetRow("lyric", line.rstrip(), ()))
            i += 1
            continue

        # A chord line takes the next non-blank line as its lyrics, but only
        # if that line is lyrics - two chord lines in a row stay separate.
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and _positions(lines[j]) is None:
            rows.append(SheetRow("lyric", lines[j].rstrip(), positioned))
            i = j + 1
        else:
            rows.append(SheetRow("chords", "", positioned))
            i += 1

    return rows
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_sheet.py -q`
Expected: all passed

If `test_a_bare_chord_shaped_lyric_line_does_not_swallow_the_next_line` fails, the pairing logic is treating the bare `A` as a chord line and consuming the line below it. That is the intended behaviour of the pairing rule, and the test asserts the *outcome a reader wants*: check that `A` paired with the lyric produces one `lyric` row whose text is the lyric. Adjust the assertion only if the row shape differs, never to accept the lyric being dropped.

- [ ] **Step 5: Run the whole suite**

Run: `.venv/bin/pytest -q -m "not slow"`
Expected: all passed, nothing else disturbed

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/theory/sheet.py tests/test_sheet.py
git commit -m "feat(theory): parse a chord sheet into positioned rows"
```

---

### Task 2: Turn rows into transposed chunks

**Files:**
- Modify: `src/weddingsong/theory/sheet.py`
- Test: `tests/test_sheet.py`

**Interfaces:**
- Consumes: `SheetRow`, `PositionedChord` (Task 1); `transpose_chord` from `weddingsong.theory.transpose`; `format_chord` from `weddingsong.theory.chords`; `Key`, `key_for_shift`, `semitones_between` from `weddingsong.theory.notes`.
- Produces:
  - `Chunk(chord: str | None, text: str)` frozen dataclass
  - `RenderedRow(kind: str, chunks: tuple[Chunk, ...])` frozen dataclass
  - `RenderedSheet(target_key: Key, semitones: int, rows: list[RenderedRow])` frozen dataclass
  - `anchor_column(text: str, column: int) -> int`
  - `render_sheet(rows, source_key, *, target_key=None, semitones=None) -> RenderedSheet`

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_sheet.py
from weddingsong.theory.notes import parse_key
from weddingsong.theory.sheet import (
    Chunk, RenderedRow, anchor_column, render_sheet,
)


def test_anchor_inside_a_word_snaps_back_to_its_start():
    text = "I found a love for me"
    assert anchor_column(text, 3) == 2        # inside "found" -> start of it
    assert anchor_column(text, 2) == 2
    assert anchor_column(text, 0) == 0


def test_anchor_in_a_gap_moves_to_the_next_word():
    text = "I found     a love"
    assert anchor_column(text, 8) == 12       # in the gap -> start of "a"


def test_anchor_past_the_end_clamps():
    # Review Focus #3: a chord sitting past the end of its lyric line.
    text = "short"
    assert anchor_column(text, 99) == len(text)


def test_a_chord_past_the_line_end_is_kept_not_dropped():
    rows = parse_sheet("C                   G\nshort line")
    sheet = render_sheet(rows, parse_key("C major"))
    labels = [c.chord for c in sheet.rows[0].chunks if c.chord]
    assert labels == ["C", "G"]


def test_text_before_the_first_chord_becomes_a_chunk_with_no_chord():
    rows = parse_sheet("    C\nI found a love")
    sheet = render_sheet(rows, parse_key("C major"))
    chunks = sheet.rows[0].chunks
    assert chunks[0].chord is None
    assert chunks[0].text == "I "
    assert chunks[1].chord == "C"


def test_chunks_rejoin_to_the_original_line():
    rows = parse_sheet("C       Am      F\nI found a love for me today")
    sheet = render_sheet(rows, parse_key("C major"))
    assert "".join(c.text for c in sheet.rows[0].chunks) == "I found a love for me today"


def test_two_chords_on_one_word_keep_the_first():
    rows = parse_sheet("C C\nword")
    sheet = render_sheet(rows, parse_key("C major"))
    assert [c.chord for c in sheet.rows[0].chunks if c.chord] == ["C"]


def test_a_chords_row_renders_as_chunks_with_no_text():
    rows = parse_sheet("C   Am   F   G")
    sheet = render_sheet(rows, parse_key("C major"))
    row = sheet.rows[0]
    assert row.kind == "chords"
    assert [c.chord for c in row.chunks] == ["C", "Am", "F", "G"]
    assert all(c.text == "" for c in row.chunks)


def test_a_lyric_row_with_no_chords_is_one_plain_chunk():
    rows = parse_sheet("[Chorus]")
    sheet = render_sheet(rows, parse_key("C major"))
    assert sheet.rows[0].chunks == (Chunk(None, "[Chorus]"),)


SHEET = "C       Am      F       G\nI found a love for me today"


def test_transposing_a_sheet_by_target_key():
    rows = parse_sheet(SHEET)
    sheet = render_sheet(rows, parse_key("C major"), target_key=parse_key("D major"))
    assert sheet.semitones == 2
    assert [c.chord for c in sheet.rows[0].chunks if c.chord] == ["D", "Bm", "G", "A"]


def test_transposing_a_sheet_by_semitones():
    rows = parse_sheet(SHEET)
    sheet = render_sheet(rows, parse_key("C major"), semitones=2)
    assert sheet.target_key == parse_key("D major")


def test_sheet_transposition_spells_like_the_acceptance_table():
    # The same rule the grid obeys: F#m in D major, never Gbm.
    rows = parse_sheet("C   Em   F#dim\nwords here now")
    sheet = render_sheet(rows, parse_key("C major"), semitones=2)
    assert [c.chord for c in sheet.rows[0].chunks if c.chord] == ["D", "F#m", "G#dim"]


def test_slash_chords_transpose_in_a_sheet():
    rows = parse_sheet("C/E\nword")
    sheet = render_sheet(rows, parse_key("C major"), semitones=2)
    assert [c.chord for c in sheet.rows[0].chunks if c.chord] == ["D/F#"]


def test_the_real_phil_wickham_progression_transposes_to_g():
    # Detected on the live service as Gb major; G is a singable target.
    rows = parse_sheet("Gb      Db      Ebm     Cb\nIt has always been you Lord")
    sheet = render_sheet(rows, parse_key("Gb major"), target_key=parse_key("G major"))
    assert [c.chord for c in sheet.rows[0].chunks if c.chord] == ["G", "D", "Em", "C"]


def test_no_target_means_the_original_key():
    rows = parse_sheet(SHEET)
    sheet = render_sheet(rows, parse_key("C major"))
    assert sheet.semitones == 0
    assert [c.chord for c in sheet.rows[0].chunks if c.chord] == ["C", "Am", "F", "G"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_sheet.py -q`
Expected: FAIL — `ImportError: cannot import name 'Chunk'`

- [ ] **Step 3: Append to `src/weddingsong/theory/sheet.py`**

```python
from .chords import format_chord
from .notes import Key, key_for_shift, semitones_between
from .transpose import transpose_chord


@dataclass(frozen=True)
class Chunk:
    chord: str | None
    text: str


@dataclass(frozen=True)
class RenderedRow:
    kind: str
    chunks: tuple[Chunk, ...]


@dataclass(frozen=True)
class RenderedSheet:
    target_key: Key
    semitones: int
    rows: list[RenderedRow]


def anchor_column(text: str, column: int) -> int:
    """The column a chord should attach to: the start of the word it sits on.

    Inside a word, walk back to that word's start - a chord belongs to the word
    it begins over. In the gap between words, walk forward to the next word,
    because a chord written in a gap belongs to what follows it.
    """
    if column >= len(text):
        return len(text)
    if column <= 0:
        return 0
    if text[column].isspace():
        while column < len(text) and text[column].isspace():
            column += 1
        return column
    while column > 0 and not text[column - 1].isspace():
        column -= 1
    return column


def _chunk_lyric(row: SheetRow, semitones: int, key: Key) -> tuple[Chunk, ...]:
    anchors: list[tuple[int, str]] = []
    seen: set[int] = set()
    for pc in sorted(row.chords, key=lambda p: p.column):
        col = anchor_column(row.text, pc.column)
        if col in seen:
            continue                     # two chords on one word: keep the first
        seen.add(col)
        label = format_chord(transpose_chord(pc.chord, semitones), key)
        anchors.append((col, label))

    if not anchors:
        return (Chunk(None, row.text),)

    chunks: list[Chunk] = []
    if anchors[0][0] > 0:
        chunks.append(Chunk(None, row.text[:anchors[0][0]]))
    for n, (col, label) in enumerate(anchors):
        end = anchors[n + 1][0] if n + 1 < len(anchors) else len(row.text)
        chunks.append(Chunk(label, row.text[col:end]))
    return tuple(chunks)


def render_sheet(
    rows: list[SheetRow],
    source_key: Key,
    *,
    target_key: Key | None = None,
    semitones: int | None = None,
) -> RenderedSheet:
    """Transpose a parsed sheet and lay each row out as chunks.

    `target_key` wins over `semitones`; neither means the original key. Same
    precedence as the chord grid, and the same two functions do the work.
    """
    if target_key is not None:
        shift, key = semitones_between(source_key, target_key), target_key
    elif semitones is not None:
        shift, key = semitones, key_for_shift(source_key, semitones)
    else:
        shift, key = 0, source_key

    out: list[RenderedRow] = []
    for row in rows:
        if row.kind == "chords":
            chunks = tuple(
                Chunk(format_chord(transpose_chord(pc.chord, shift), key), "")
                for pc in sorted(row.chords, key=lambda p: p.column)
            )
            out.append(RenderedRow("chords", chunks))
        else:
            out.append(RenderedRow("lyric", _chunk_lyric(row, shift, key)))
    return RenderedSheet(key, shift, out)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_sheet.py -q`
Expected: all passed

- [ ] **Step 5: Run the whole suite**

Run: `.venv/bin/pytest -q -m "not slow"`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/theory/sheet.py tests/test_sheet.py
git commit -m "feat(theory): transpose a sheet into chord-over-word chunks"
```

---

### Task 3: Store a sheet

**Files:**
- Modify: `src/weddingsong/db.py`
- Test: `tests/test_db.py`

**Interfaces:**
- Consumes: `_serialised`, `SCHEMA` in `db.py`.
- Produces: `save_sheet(conn, song_id, text) -> None`, `get_sheet(conn, song_id) -> str | None`, `delete_sheet(conn, song_id) -> None`.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_db.py
def test_sheet_round_trip(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    assert db.get_sheet(conn, song_id) is None
    db.save_sheet(conn, song_id, "C   Am\nI found a love")
    assert db.get_sheet(conn, song_id) == "C   Am\nI found a love"


def test_saving_a_sheet_twice_replaces_it(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_sheet(conn, song_id, "first")
    db.save_sheet(conn, song_id, "second")
    assert db.get_sheet(conn, song_id) == "second"


def test_delete_sheet(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_sheet(conn, song_id, "C")
    db.delete_sheet(conn, song_id)
    assert db.get_sheet(conn, song_id) is None


def test_deleting_a_song_removes_its_sheet(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_sheet(conn, song_id, "C")
    db.delete_song(conn, song_id)
    assert db.get_sheet(conn, song_id) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_db.py -q`
Expected: FAIL — `AttributeError: module 'weddingsong.db' has no attribute 'get_sheet'`

- [ ] **Step 3: Add the table to `SCHEMA` in `src/weddingsong/db.py`**

Append inside the `SCHEMA` string, after the `jobs` table:

```sql
CREATE TABLE IF NOT EXISTS sheets (
    song_id    INTEGER PRIMARY KEY REFERENCES songs(id) ON DELETE CASCADE,
    text       TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
```

- [ ] **Step 4: Add the three queries to `src/weddingsong/db.py`**

Place them after the renders section:

```python
# --- sheets --------------------------------------------------------------

@_serialised
def save_sheet(conn: sqlite3.Connection, song_id: int, text: str) -> None:
    conn.execute(
        "INSERT INTO sheets (song_id, text) VALUES (?, ?)"
        " ON CONFLICT(song_id) DO UPDATE SET text = excluded.text,"
        " created_at = datetime('now')",
        (song_id, text),
    )
    conn.commit()


@_serialised
def get_sheet(conn: sqlite3.Connection, song_id: int) -> str | None:
    row = conn.execute(
        "SELECT text FROM sheets WHERE song_id = ?", (song_id,)
    ).fetchone()
    return row["text"] if row else None


@_serialised
def delete_sheet(conn: sqlite3.Connection, song_id: int) -> None:
    conn.execute("DELETE FROM sheets WHERE song_id = ?", (song_id,))
    conn.commit()
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_db.py -q`
Expected: all passed. `CREATE TABLE IF NOT EXISTS` means the live database gains the table on next start with no migration.

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/db.py tests/test_db.py
git commit -m "feat(db): store a chord sheet per song"
```

---

### Task 4: Log why a download failed

A defect found on 2026-10-06: one of the three songs failed with `Download failed.` and the reason was unrecoverable. The SSRF fix correctly stopped echoing yt-dlp's stderr to the client, but never logged it either, so nothing anywhere recorded the cause. The spec for that fix said to keep the detail in the journal; this implements that half.

**Files:**
- Modify: `src/weddingsong/ingest.py`
- Test: `tests/test_ingest.py`

**Interfaces:**
- Produces: module-level `logger = logging.getLogger("weddingsong.ingest")`; behaviour unchanged for callers.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_ingest.py
def test_a_failed_download_logs_the_reason_but_does_not_return_it(tmp_path, monkeypatch, caplog):
    """The client gets a generic message so the endpoint cannot be used to
    probe internal ports; the operator gets the real reason in the journal."""
    import json as _json
    import logging
    import subprocess as _sp

    from weddingsong import ingest as ing

    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)

    def fake_run(cmd, timeout=None):
        if "--dump-single-json" in cmd:
            return _sp.CompletedProcess(cmd, 0, _json.dumps(
                {"title": "ok", "duration": 100}), "")
        return _sp.CompletedProcess(cmd, 1, "", "ERROR: Sign in to confirm you are not a bot")

    monkeypatch.setattr(ing, "_run", fake_run)
    with caplog.at_level(logging.WARNING, logger="weddingsong.ingest"):
        with pytest.raises(IngestError) as exc:
            ing.ingest_url("https://example.com/x", tmp_path / "out")

    assert "not a bot" not in str(exc.value), "the reason must not reach the client"
    assert "not a bot" in caplog.text, "the reason must reach the journal"


def test_a_failed_metadata_lookup_is_logged_too(tmp_path, monkeypatch, caplog):
    import logging
    import subprocess as _sp

    from weddingsong import ingest as ing

    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    monkeypatch.setattr(ing, "_run", lambda cmd, timeout=None: _sp.CompletedProcess(
        cmd, 1, "", "ERROR: Video unavailable"))
    with caplog.at_level(logging.WARNING, logger="weddingsong.ingest"):
        with pytest.raises(IngestError):
            ing.ingest_url("https://example.com/x", tmp_path / "out")
    assert "Video unavailable" in caplog.text
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_ingest.py -q`
Expected: FAIL — `assert 'not a bot' in caplog.text` fails; nothing is logged

- [ ] **Step 3: Add logging to `src/weddingsong/ingest.py`**

At the top, after the other imports:

```python
import logging

logger = logging.getLogger("weddingsong.ingest")
```

Then replace the two places that discard stderr. The metadata failure:

```python
    if meta_proc.returncode != 0:
        # The detail goes to the journal, not to the caller: echoing it back
        # would turn this endpoint into an oracle for which hosts answer.
        logger.warning("yt-dlp metadata failed for %s: %s",
                       url, meta_proc.stderr.strip()[-500:])
        raise IngestError("Could not read that link.", 422)
```

And the download failure:

```python
        if dl_proc.returncode != 0:
            logger.warning("yt-dlp download failed for %s: %s",
                           url, dl_proc.stderr.strip()[-500:])
            raise IngestError("Download failed.", 422)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_ingest.py -q`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/ingest.py tests/test_ingest.py
git commit -m "fix: log why a download failed instead of discarding it"
```

---

### Task 5: Sheet endpoints

**Files:**
- Modify: `src/weddingsong/app.py`
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: `parse_sheet`, `render_sheet` (Tasks 1-2); `save_sheet`, `get_sheet`, `delete_sheet` (Task 3).
- Produces: `PUT|GET|DELETE /api/songs/{id}/sheet`; `has_sheet` on `GET /api/songs/{id}`.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_api.py
SHEET_TEXT = "C       Am      F       G\nI found a love for me today"


def test_put_and_get_a_sheet(client, ready_song):
    assert client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": SHEET_TEXT}).status_code == 200
    r = client.get(f"/api/songs/{ready_song}/sheet")
    assert r.status_code == 200
    body = r.json()
    assert body["target_key"] == "C major"
    assert body["semitones"] == 0
    labels = [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]]
    assert labels == ["C", "Am", "F", "G"]


def test_sheet_transposes_by_target_key(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{ready_song}/sheet",
                      params={"target_key": "D major"}).json()
    assert body["semitones"] == 2
    labels = [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]]
    assert labels == ["D", "Bm", "G", "A"]


def test_sheet_transposes_by_semitones(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{ready_song}/sheet",
                      params={"semitones": 2}).json()
    assert body["target_key"] == "D major"


def test_sheet_keeps_the_words(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{ready_song}/sheet").json()
    text = "".join(c["text"] for c in body["rows"][0]["chunks"])
    assert text == "I found a love for me today"


def test_putting_a_sheet_twice_replaces_it(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": "G\nhello"})
    body = client.get(f"/api/songs/{ready_song}/sheet").json()
    assert [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]] == ["G"]


def test_delete_a_sheet(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    assert client.delete(f"/api/songs/{ready_song}/sheet").status_code == 200
    assert client.get(f"/api/songs/{ready_song}/sheet").status_code == 404


def test_sheet_for_a_song_without_one_is_404(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}/sheet").status_code == 404


def test_empty_sheet_text_is_rejected(client, ready_song):
    assert client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": "   \n  "}).status_code == 400


def test_oversized_sheet_is_rejected(client, ready_song):
    assert client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": "C\n" * 40000}).status_code == 413


def test_song_detail_reports_whether_it_has_a_sheet(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}").json()["has_sheet"] is False
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    assert client.get(f"/api/songs/{ready_song}").json()["has_sheet"] is True


def test_sheet_for_an_unknown_song_is_404(client):
    assert client.get("/api/songs/99999/sheet").status_code == 404
    assert client.put("/api/songs/99999/sheet", json={"text": "C"}).status_code == 404


def test_putting_a_sheet_reports_chords_the_audio_disagrees_with(client, ready_song):
    """Two independent sources agreeing is evidence; where they differ is
    exactly where a human should look."""
    body = client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": "C   Am   Bb\nwords go here"}).json()
    assert set(body["sheet_only"]) == {"Bb"}
    assert "G" in body["detected_only"]


def test_a_sheet_for_a_keyless_song_renders_untransposed(client):
    conn = client.app.state.conn
    song_id = db.create_song(conn, "Keyless", "upload", "k.mp3")
    db.set_song_status(conn, song_id, "ready")
    client.put(f"/api/songs/{song_id}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{song_id}/sheet").json()
    assert body["target_key"] is None
    assert [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]] == ["C", "Am", "F", "G"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_api.py -q`
Expected: FAIL — 405 or 404 on the PUT; the route does not exist

- [ ] **Step 3: Add the endpoints to `src/weddingsong/app.py`**

Add the imports near the other theory imports:

```python
from .theory.sheet import parse_sheet, render_sheet
```

Add a model beside `KeyPatch`:

```python
class SheetBody(BaseModel):
    text: str


MAX_SHEET_BYTES = 64 * 1024
```

Add `has_sheet` to the `get_song` response dict:

```python
            "has_sheet": db.get_sheet(conn, song_id) is not None,
```

Then the three routes, after `get_chords`:

```python
    @app.put("/api/songs/{song_id}/sheet")
    def put_sheet(song_id: int, payload: SheetBody):
        _song_or_404(song_id)
        text = payload.text
        if not text.strip():
            raise HTTPException(400, "That sheet is empty.")
        if len(text.encode("utf-8")) > MAX_SHEET_BYTES:
            raise HTTPException(413, "That sheet is larger than 64 KB.")

        db.save_sheet(conn, song_id, text)

        # Cross-check against what the audio said, so a disagreement is
        # visible rather than silently trusted either way.
        key = db.effective_key(conn, song_id) or Key("C", "major")
        pasted = {
            chunk.chord
            for row in render_sheet(parse_sheet(text), key).rows
            for chunk in row.chunks
            if chunk.chord
        }
        detected = {
            format_chord(seg.chord, key)
            for seg in db.load_chords(conn, song_id)
            if not seg.chord.is_no_chord
        }
        return {
            "saved": True,
            "sheet_only": sorted(pasted - detected),
            "detected_only": sorted(detected - pasted),
        }

    @app.get("/api/songs/{song_id}/sheet")
    def get_sheet(song_id: int, target_key: str | None = None,
                  semitones: int | None = None):
        _song_or_404(song_id)
        text = db.get_sheet(conn, song_id)
        if text is None:
            raise HTTPException(404, "That song has no chord sheet yet.")

        source = db.effective_key(conn, song_id)
        parsed_target = None
        if target_key:
            try:
                parsed_target = parse_key(target_key)
            except ValueError as exc:
                raise HTTPException(400, f"{target_key!r} is not a key.") from exc

        if source is None:
            # Nothing to transpose from; show it as written.
            sheet = render_sheet(parse_sheet(text), Key("C", "major"))
            target_name, shift = None, 0
        else:
            sheet = render_sheet(parse_sheet(text), source,
                                 target_key=parsed_target, semitones=semitones)
            target_name, shift = format_key(sheet.target_key), sheet.semitones

        return {
            "target_key": target_name,
            "semitones": shift,
            "rows": [
                {"kind": row.kind,
                 "chunks": [{"chord": c.chord, "text": c.text} for c in row.chunks]}
                for row in sheet.rows
            ],
        }

    @app.delete("/api/songs/{song_id}/sheet")
    def remove_sheet(song_id: int):
        _song_or_404(song_id)
        db.delete_sheet(conn, song_id)
        return {"deleted": song_id}
```

Add `format_chord` to the chords import at the top of `app.py`:

```python
from .theory.chords import format_chord
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_api.py -q`
Expected: all passed

- [ ] **Step 5: Run the whole suite**

Run: `.venv/bin/pytest -q -m "not slow"`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/app.py tests/test_api.py
git commit -m "feat(api): load, read and remove a chord sheet"
```

---

### Task 6: Show the sheet, and fix the key control

**Files:**
- Modify: `src/weddingsong/templates/index.html`, `src/weddingsong/static/app.css`, `src/weddingsong/static/app.js`
- Test: `tests/test_ui_assets.py`

**Interfaces:** consumes the Task 5 endpoints. No new ids are removed; `key-select`, `semitone-control`, `chord-chart`, `player`, `detected-key`, `key-override` all remain so existing tests keep passing.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_ui_assets.py
def test_page_has_a_sheet_container_and_a_paste_box(client):
    html = client.get("/").text
    for element_id in ("chord-sheet", "sheet-paste", "sheet-text", "sheet-save"):
        assert f'id="{element_id}"' in html, f"missing #{element_id}"


def test_css_styles_chunks_as_inline_block_not_absolute(client):
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".chunk" in css
    assert "inline-block" in css
    chunk_block = css[css.index(".chunk"):css.index(".chunk") + 400]
    assert "position: absolute" not in chunk_block, (
        "absolute positioning only lines up at one width; chunks must reflow")


def test_the_key_control_is_the_prominent_one(client):
    html = client.get("/").text
    # The override lives behind a disclosure, not beside the key selector.
    assert 'id="override-reveal"' in html
    assert html.index('id="key-select"') < html.index('id="override-reveal"')


def test_js_fetches_the_sheet_and_hides_the_override_when_confident(client):
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "/sheet" in js
    assert "0.75" in js, "the override is revealed only below 0.75 confidence"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_ui_assets.py -q`
Expected: FAIL — `missing #chord-sheet`

- [ ] **Step 3: Replace the result panel's controls and body in `src/weddingsong/templates/index.html`**

Replace the block from `<div class="controls">` through `<div id="chord-chart" class="chart"></div>` with:

```html
      <div class="controls">
        <div class="control">
          <label for="key-select">Play in</label>
          <select id="key-select"></select>
        </div>

        <div class="control">
          <span class="control-label">Nudge</span>
          <div id="semitone-control">
            <button type="button" data-step="-1" aria-label="Down one semitone">&minus;</button>
            <output id="semitone-readout">0</output>
            <button type="button" data-step="1" aria-label="Up one semitone">+</button>
          </div>
        </div>

        <button type="button" id="reset-key" class="plain">Back to original</button>
      </div>

      <p class="detected-note">
        Detected <strong id="detected-key">&nbsp;</strong><span id="key-confidence"
          class="confidence"></span>.
        <button type="button" id="override-reveal" class="linky" hidden>not right?</button>
      </p>
      <div id="override-wrap" class="control" hidden>
        <label for="key-override">The song is really in</label>
        <select id="key-override"></select>
      </div>

      <p id="audio-warning" class="message message-warn" role="status" hidden></p>
      <p id="chart-note" class="message" hidden></p>

      <div id="chord-sheet" class="sheet" hidden></div>
      <div id="chord-chart" class="chart"></div>

      <details id="sheet-paste" class="paste">
        <summary>Paste a chord sheet</summary>
        <p class="hint">Chords on one line, the words they sit over on the next.</p>
        <textarea id="sheet-text" rows="10" spellcheck="false"
                  placeholder="C       Am      F       G&#10;I found a love for me"></textarea>
        <button type="button" id="sheet-save">Save sheet</button>
        <p id="sheet-status" class="hint" role="status"></p>
      </details>
```

- [ ] **Step 4: Add the styles to `src/weddingsong/static/app.css`**

Append before the quality-floor section:

```css
/* ---- the chord sheet --------------------------------------------------- */
/* Each chord sits above its own word in an inline-block, so the pair moves
   together when the line wraps. Absolute positioning lines up at exactly one
   width and drifts at every other. */

.sheet { margin: 1.1rem 0 1.25rem; padding-top: 1.1rem; border-top: 1px solid #ded5c2; }

.sheet-row { margin-bottom: 0.45rem; line-height: 1.35; }
.sheet-row.chords { margin-bottom: 0.9rem; }

.chunk {
  display: inline-block;
  vertical-align: bottom;
  white-space: pre;
}

.chunk b {
  display: block;
  font-weight: 700;
  font-stretch: 94%;
  color: var(--brass);
  line-height: 1.2;
}

.chunk.plain b { visibility: hidden; }

.detected-note { margin: 0 0 0.9rem; color: var(--ink-soft); font-size: 0.9rem; }

.linky {
  background: none;
  border: none;
  padding: 0;
  color: var(--ink-soft);
  font: inherit;
  text-decoration: underline;
  cursor: pointer;
}
.linky:hover { color: var(--ink); }

.paste { margin-top: 1.5rem; border-top: 1px solid #ded5c2; padding-top: 1rem; }
.paste summary { cursor: pointer; color: var(--ink-soft); font-size: 0.9rem; }
.paste textarea {
  width: 100%;
  margin: 0.6rem 0;
  padding: 0.6rem;
  border: 1px solid #c3bba8;
  border-radius: var(--radius);
  background: #fbf8f1;
  color: var(--ink);
  font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  font-size: 0.85rem;
}
```

- [ ] **Step 5: Wire it up in `src/weddingsong/static/app.js`**

Inside the IIFE, add these functions before `init`:

```javascript
  function renderSheet(sheet) {
    var host = el("chord-sheet");
    host.innerHTML = "";
    (sheet.rows || []).forEach(function (row) {
      var div = document.createElement("div");
      div.className = "sheet-row " + row.kind;
      row.chunks.forEach(function (chunk) {
        var span = document.createElement("span");
        span.className = "chunk" + (chunk.chord ? "" : " plain");
        var b = document.createElement("b");
        b.textContent = chunk.chord || " ";
        span.appendChild(b);
        span.appendChild(document.createTextNode(chunk.text));
        div.appendChild(span);
      });
      host.appendChild(div);
    });
    host.hidden = false;
    el("chord-chart").hidden = true;
  }

  function loadSheet(params) {
    var query = new URLSearchParams(params || {}).toString();
    return fetch("/api/songs/" + state.songId + "/sheet?" + query)
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (sheet) {
        if (sheet) {
          state.hasSheet = true;
          renderSheet(sheet);
        } else {
          state.hasSheet = false;
          el("chord-sheet").hidden = true;
          el("chord-chart").hidden = false;
        }
        return sheet;
      });
  }

  function saveSheet() {
    el("sheet-status").textContent = "Saving…";
    fetch("/api/songs/" + state.songId + "/sheet", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: el("sheet-text").value })
    }).then(function (r) {
      if (!r.ok) { return readError(r).then(function (m) { throw new Error(m); }); }
      return r.json();
    }).then(function (body) {
      var notes = [];
      if (body.sheet_only.length) {
        notes.push("not heard in the audio: " + body.sheet_only.join(", "));
      }
      if (body.detected_only.length) {
        notes.push("heard but not in the sheet: " + body.detected_only.join(", "));
      }
      el("sheet-status").textContent = notes.length
        ? "Saved. " + notes.join("; ")
        : "Saved. Every chord matches the audio.";
      el("sheet-paste").open = false;
      loadSheet(currentKeyParams());
    }).catch(function (err) {
      el("sheet-status").textContent = err.message;
    });
  }

  function currentKeyParams() {
    var chosen = el("key-select").value;
    return chosen ? { target_key: chosen } : { semitones: state.semitones || 0 };
  }
```

In `loadSong`, after `renderChart(song.chart, song.effective_key);` add:

```javascript
      el("override-reveal").hidden = !(song.key_confidence !== null
                                       && song.key_confidence < 0.75);
      el("override-wrap").hidden = true;
      loadSheet({});
```

In `fetchChart`, after `renderChart(chart, chart.target_key);` add:

```javascript
        if (state.hasSheet) { loadSheet(currentKeyParams()); }
```

And in `init`, add:

```javascript
    el("sheet-save").addEventListener("click", saveSheet);
    el("override-reveal").addEventListener("click", function () {
      el("override-wrap").hidden = !el("override-wrap").hidden;
    });
```

- [ ] **Step 6: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_ui_assets.py tests/test_api.py -q`
Expected: all passed

- [ ] **Step 7: Check it renders**

Start the app on a scratch database and screenshot the result panel with a sheet loaded, at 900 px and 390 px. Confirm chords sit above their words, the sheet wraps without chords drifting, and there is no horizontal overflow at 390 px.

- [ ] **Step 8: Commit**

```bash
git add src/weddingsong/templates/index.html src/weddingsong/static/app.css src/weddingsong/static/app.js tests/test_ui_assets.py
git commit -m "feat(ui): chord sheet view and a single key control"
```

---

### Task 7: Load the three real sheets and ship it

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Run the whole suite**

Run: `.venv/bin/pytest -q`
Expected: all passed, including the two `slow` tests

- [ ] **Step 2: Merge and restart the service**

```bash
git -C /mnt/external/Projects/weddingsong merge lyrics-sheet --no-edit
sudo systemctl restart weddingsong.service
sleep 8
curl -s -o /dev/null -w 'HTTP %{http_code}\n' http://127.0.0.1:8800/
```

Expected: `HTTP 200`. The `sheets` table is created on start by `CREATE TABLE IF NOT EXISTS`.

- [ ] **Step 3: Find a chord sheet for each of the three songs**

Songs on the live service: id 4 *It's Always Been You* (Phil Wickham, detected G♭ major), id 6 *Walk With You* (Michael Bethany, detected G major), id 7 *You, Me, and Jesus* (Arbor North, detected A♭ major).

For each, obtain a chords-over-lyrics sheet and compare its chords against the detected set above before loading. Where the sheet is written in a different key from the recording, note it — §6 of the spec reads a sheet in the song's key, so a sheet in a different key must be transposed to the song's key before loading, or the labels will be wrong.

- [ ] **Step 4: Load each sheet and read the cross-check**

```bash
curl -s -X PUT http://127.0.0.1:8800/api/songs/4/sheet \
  -H 'Content-Type: application/json' \
  --data-binary @/path/to/sheet-4.json
```

where the file is `{"text": "..."}`. Expected: `sheet_only` and `detected_only` are empty or explainable. A chord in `sheet_only` that the audio never plays is the signal that the sheet is in the wrong key or is for a different arrangement — investigate before accepting it.

- [ ] **Step 5: Verify each sheet transposes**

```bash
curl -s "http://127.0.0.1:8800/api/songs/6/sheet?target_key=A%20major" \
  | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['target_key'], d['semitones']); [print(' '.join((c['chord'] or '') + c['text'] for c in r['chunks'])) for r in d['rows'][:6]]"
```

Expected: chords moved, words unchanged, spelling correct for the target key.

- [ ] **Step 6: Check it in a browser over the public URL**

Open the ngrok URL, pick each song, change the key, and confirm the chords move above the words and nothing drifts out of alignment on a phone-width window.

- [ ] **Step 7: Update `README.md` and commit**

Add a "Chord sheets" section covering: what a sheet is, that it is read in the song's key, the paste box, and the cross-check. Update the test count.

```bash
git add README.md
git commit -m "docs: chord sheets in the README"
```

---

## Notes for the executor

- **`theory/sheet.py` is where the correctness lives.** It is pure; if a test there fails, the code is wrong, not the test.
- **Never add a second transposition path.** Every chord label comes from `transpose_chord` then `format_chord`. If a sheet chord looks wrong in a new key, the bug is in the shared engine and the acceptance table in `tests/test_transpose.py` should have caught it — add the missing row there.
- **The parser favours showing a line verbatim over eating it.** If a real sheet renders a chord line as text, that is the safe failure; widen `SUFFIX_QUALITY` rather than loosening `_positions`.
- **Run `-m "not slow"` by default.** The two slow tests load the chord model; run the full suite at Task 7.
