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
_ROOT = re.compile(r"^([A-G])([#b]?)(.*)$")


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
