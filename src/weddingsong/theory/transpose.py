"""Transposition: spec §6.

Two moves, kept apart on purpose. Moving a chord is arithmetic on pitch
classes. Choosing how the result is *written* is a separate step, done
against the target key - which is the only way F# and Gb come out right.
"""
from __future__ import annotations

from dataclasses import dataclass

from .chords import Chord, ChordSegment, format_chord
from .notes import Key, key_for_shift, semitones_between


@dataclass(frozen=True)
class ChartEntry:
    start_s: float
    end_s: float
    label: str


@dataclass(frozen=True)
class Chart:
    target_key: Key
    semitones: int
    entries: list[ChartEntry]


def transpose_chord(chord: Chord, semitones: int) -> Chord:
    """Move a chord by `semitones`. Quality is untouched; so is no-chord."""
    if chord.is_no_chord:
        return chord
    bass = None if chord.bass_pc is None else (chord.bass_pc + semitones) % 12
    return Chord((chord.root_pc + semitones) % 12, chord.quality, bass)


def transpose_segments(segments: list[ChordSegment], semitones: int) -> list[ChordSegment]:
    """Transpose every segment, leaving timings alone."""
    return [
        ChordSegment(s.start_s, s.end_s, transpose_chord(s.chord, semitones))
        for s in segments
    ]


def transposed_chart(
    segments: list[ChordSegment],
    source_key: Key,
    *,
    target_key: Key | None = None,
    semitones: int | None = None,
) -> Chart:
    """Build a rendered chart.

    `target_key` wins over `semitones` when both are given (spec §6 rule 6).
    Neither means the original key.
    """
    if target_key is not None:
        shift = semitones_between(source_key, target_key)
        resolved_key = target_key
    elif semitones is not None:
        shift = semitones
        resolved_key = key_for_shift(source_key, semitones)
    else:
        shift, resolved_key = 0, source_key

    moved = transpose_segments(segments, shift)
    entries = [
        ChartEntry(s.start_s, s.end_s, format_chord(s.chord, resolved_key))
        for s in moved
    ]
    return Chart(resolved_key, shift, entries)
