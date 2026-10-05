"""Chords as pitch classes plus a quality string.

Storing a chord as integers is what makes transposition arithmetic. The
spelling of a root - F# or Gb - is decided only when formatting, against a
key. An unrecognised quality is always passed through verbatim: the upstream
model's vocabulary can grow without breaking this module.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .notes import NATURAL_PC, Key, spell_pc

# Scale degrees used in JAMS inversion notation, in semitones above the root.
# lv-chordia emits this form in practice (observed: "C:maj/5").
DEGREE_SEMITONES = {
    "1": 0, "b2": 1, "2": 2, "#2": 3, "b3": 3, "3": 4, "4": 5, "#4": 6,
    "b5": 6, "5": 7, "#5": 8, "b6": 8, "6": 9, "b7": 10, "7": 11,
    "b9": 1, "9": 2, "#9": 3, "11": 5, "#11": 6, "13": 9,
}

# Intervals above the root for the qualities we know. Anything absent falls
# back to the root alone rather than guessing.
QUALITY_INTERVALS: dict[str, tuple[int, ...]] = {
    "maj": (0, 4, 7), "min": (0, 3, 7), "dim": (0, 3, 6), "aug": (0, 4, 8),
    "maj7": (0, 4, 7, 11), "min7": (0, 3, 7, 10), "7": (0, 4, 7, 10),
    "dim7": (0, 3, 6, 9), "hdim7": (0, 3, 6, 10), "minmaj7": (0, 3, 7, 11),
    "maj6": (0, 4, 7, 9), "min6": (0, 3, 7, 9), "6": (0, 4, 7, 9),
    "9": (0, 4, 7, 10, 2), "maj9": (0, 4, 7, 11, 2), "min9": (0, 3, 7, 10, 2),
    "sus2": (0, 2, 7), "sus4": (0, 5, 7),
}

# How a quality is written on a chart. Unlisted qualities are appended as-is.
QUALITY_DISPLAY = {
    "maj": "", "min": "m", "dim": "dim", "aug": "aug",
    "maj7": "maj7", "min7": "m7", "7": "7", "dim7": "dim7",
    "hdim7": "m7b5", "minmaj7": "mMaj7", "maj6": "6", "min6": "m6",
    "6": "6", "9": "9", "maj9": "maj9", "min9": "m9",
    "sus2": "sus2", "sus4": "sus4",
}

_NOTE_RE = re.compile(r"^([A-G])([#b]*)$")


def _note_to_pc(note: str) -> int | None:
    m = _NOTE_RE.match(note)
    if not m:
        return None
    letter, accidentals = m.group(1), m.group(2)
    offset = accidentals.count("#") - accidentals.count("b")
    return (NATURAL_PC[letter] + offset) % 12


@dataclass(frozen=True)
class Chord:
    root_pc: int | None
    quality: str
    bass_pc: int | None = None

    @property
    def is_no_chord(self) -> bool:
        return self.root_pc is None


NO_CHORD = Chord(None, "", None)


@dataclass(frozen=True)
class ChordSegment:
    start_s: float
    end_s: float
    chord: Chord

    @property
    def duration(self) -> float:
        return self.end_s - self.start_s


def parse_jams(label: str) -> Chord:
    """Parse a JAMS chord label. Handles 'C', 'C:maj', 'C:maj/5' and 'C:maj/E'."""
    label = label.strip()
    if not label or label in ("N", "X"):
        return NO_CHORD

    head, _, bass_part = label.partition("/")
    root_part, _, quality = head.partition(":")
    root_pc = _note_to_pc(root_part)
    if root_pc is None:
        return NO_CHORD
    quality = quality or "maj"

    bass_pc = None
    if bass_part:
        if bass_part in DEGREE_SEMITONES:
            bass_pc = (root_pc + DEGREE_SEMITONES[bass_part]) % 12
        else:
            bass_pc = _note_to_pc(bass_part)
    if bass_pc == root_pc:
        bass_pc = None

    return Chord(root_pc, quality, bass_pc)


def format_chord(chord: Chord, key: Key) -> str:
    """Render a chord for a chart, spelled in `key`."""
    if chord.is_no_chord:
        return "N.C."
    root = spell_pc(chord.root_pc, key)
    suffix = QUALITY_DISPLAY.get(chord.quality, chord.quality)
    text = f"{root}{suffix}"
    if chord.bass_pc is not None:
        text += f"/{spell_pc(chord.bass_pc, key)}"
    return text


def chord_tones(chord: Chord) -> tuple[int, ...]:
    """Absolute pitch classes sounded by a chord, for key estimation."""
    if chord.is_no_chord:
        return ()
    intervals = QUALITY_INTERVALS.get(chord.quality, (0,))
    return tuple((chord.root_pc + i) % 12 for i in intervals)
