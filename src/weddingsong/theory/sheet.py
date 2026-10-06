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

from .chords import NO_CHORD, Chord, format_chord
from .notes import NATURAL_PC, Key, key_for_shift, semitones_between
from .transpose import transpose_chord

TAB_WIDTH = 4

# Display suffix -> internal quality. The inverse of chords.QUALITY_DISPLAY,
# plus the spellings real sheets actually use. A suffix absent from here is a
# rejection, because this decides whether a whole line is chords or lyrics.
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
# Sites and word processors write sharps and flats as symbols.
_ACCIDENTAL_SYMBOLS = str.maketrans({"\u266f": "#", "\u266d": "b"})
_ROOT = re.compile(r"^([A-G])([#b]?)(.*)$")

# A heading rather than a line of words: "[Verse 1]", "(Bridge)", "Chorus:".
_SECTION = re.compile(r"^\s*(?:\[.*\]|\(.*\)|[A-Za-z][A-Za-z0-9 ]{0,24}:)\s*$")


def is_section_marker(line: str) -> bool:
    """True for a structural heading, which carries no words to hang chords on."""
    return bool(_SECTION.match(line))


def _note_pc(note: str) -> int | None:
    m = re.fullmatch(r"([A-G])([#b]?)", note)
    if not m:
        return None
    offset = {"": 0, "#": 1, "b": -1}[m.group(2)]
    return (NATURAL_PC[m.group(1)] + offset) % 12


def parse_chord_token(token: str) -> Chord | None:
    """Parse one chord token, or return None if it is not a chord.

    Strict by design: an unrecognised suffix is a rejection, not a
    pass-through, because the result decides whether a whole line is chords or
    lyrics. `Add` must not read as A with suffix `dd`.
    """
    # One character each, so a column measured on the raw line still holds.
    token = token.strip().translate(_ACCIDENTAL_SYMBOLS)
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
        # if that line is lyrics - two chord lines in a row stay separate, and
        # a section heading is not a line of words. An intro's chords sitting
        # above "[Verse 1]" would otherwise collide past its end and vanish.
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if (j < len(lines) and _positions(lines[j]) is None
                and not is_section_marker(lines[j])):
            rows.append(SheetRow("lyric", lines[j].rstrip(), positioned))
            i = j + 1
        else:
            rows.append(SheetRow("chords", "", positioned))
            i += 1

    return rows


# --- laying a parsed sheet out, in a key ----------------------------------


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
    for pc in sorted(row.chords, key=lambda p: p.column):
        col = anchor_column(row.text, pc.column)
        if anchors and col <= anchors[-1][0]:
            # A second chord on one anchor is never dropped (spec 11). Inside
            # a word it splits the word where it was written; past the end of
            # the line, or in the gap before a word, it follows the chord
            # before it as a chunk with no text.
            previous = anchors[-1][0]
            col = pc.column if previous < pc.column < len(row.text) else previous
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
    precedence as the chord grid, and the same two functions do the work, so
    there is only one answer anywhere to what a chord is called in a key.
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
