import pytest

from weddingsong.theory.chords import Chord, ChordSegment, NO_CHORD, parse_jams, format_chord
from weddingsong.theory.notes import Key, parse_key
from weddingsong.theory.transpose import (
    transpose_chord, transpose_segments, transposed_chart,
)

# Spec §6 acceptance table. Each row: source key, shift, expected target key,
# and the chord mappings that must hold exactly.
ACCEPTANCE = [
    ("C major", +2, "D major",  [("C", "D"), ("A:min", "Bm"), ("F", "G"), ("G", "A"), ("E:min", "F#m")]),
    ("C major", -1, "B major",  [("C", "B"), ("F", "E"), ("G", "F#"), ("A:min", "G#m")]),
    ("A major", +1, "Bb major", [("A", "Bb"), ("D", "Eb"), ("E", "F"), ("F#:min", "Gm")]),
    ("Eb major", +1, "E major", [("Eb", "E"), ("Ab", "A"), ("Bb", "B"), ("C:min", "C#m")]),
    ("G major", +3, "Bb major", [("G", "Bb"), ("C", "Eb"), ("D", "F"), ("E:min", "Gm")]),
    ("A minor", +3, "C minor",  [("A:min", "Cm"), ("F", "Ab"), ("G", "Bb"), ("D:min", "Fm")]),
    ("C major", +2, "D major",  [("C:maj/3", "D/F#")]),
    ("Bb major", -2, "Ab major", [("Bb:maj/3", "Ab/C")]),
    ("C major", 0, "C major",   [("C", "C"), ("A:min", "Am"), ("F", "F"), ("G", "G")]),
    ("F major", +6, "B major",  [("F", "B"), ("Bb", "E"), ("C", "F#"), ("D:min", "G#m")]),
]


@pytest.mark.parametrize("src,semis,target,mappings", ACCEPTANCE)
def test_acceptance_table(src, semis, target, mappings):
    source_key = parse_key(src)
    segments = [ChordSegment(i * 2.0, i * 2.0 + 2.0, parse_jams(label))
                for i, (label, _) in enumerate(mappings)]
    chart = transposed_chart(segments, source_key, semitones=semis)
    assert chart.target_key == parse_key(target)
    assert [e.label for e in chart.entries] == [want for _, want in mappings]


def test_quality_is_never_changed():
    for quality in ("maj", "min", "7", "maj7", "min7", "dim", "aug", "sus4", "hdim7", "weird(99)"):
        out = transpose_chord(Chord(0, quality, None), 5)
        assert out.quality == quality


def test_round_trip_is_identity_for_every_root_and_quality():
    for root in range(12):
        for quality in ("maj", "min", "7", "maj7", "min7", "dim", "aug", "sus2", "sus4"):
            original = Chord(root, quality, None)
            for n in range(-6, 7):
                assert transpose_chord(transpose_chord(original, n), -n) == original


def test_transposing_by_an_octave_is_identity():
    for root in range(12):
        c = Chord(root, "maj", 4)
        assert transpose_chord(c, 12) == c


def test_no_chord_is_never_transposed():
    assert transpose_chord(NO_CHORD, 5) == NO_CHORD


def test_slash_bass_moves_with_the_root():
    assert transpose_chord(Chord(0, "maj", 4), 2) == Chord(2, "maj", 6)


def test_timings_are_preserved():
    segments = [ChordSegment(0.0, 1.5, parse_jams("C")), ChordSegment(1.5, 4.25, parse_jams("G"))]
    out = transpose_segments(segments, 2)
    assert [(s.start_s, s.end_s) for s in out] == [(0.0, 1.5), (1.5, 4.25)]


def test_target_key_argument_wins_over_semitones():
    segments = [ChordSegment(0.0, 2.0, parse_jams("C"))]
    chart = transposed_chart(segments, parse_key("C major"),
                             target_key=parse_key("D major"), semitones=7)
    assert chart.semitones == 2
    assert chart.entries[0].label == "D"


def test_enharmonic_target_is_a_no_op():
    # Review Focus #4: overriding C# with Db must not shift anything.
    segments = [ChordSegment(0.0, 2.0, parse_jams("C#")), ChordSegment(2.0, 4.0, parse_jams("F#"))]
    chart = transposed_chart(segments, parse_key("C# major"), target_key=parse_key("Db major"))
    assert chart.semitones == 0
    assert [e.label for e in chart.entries] == ["Db", "Gb"]


def test_neither_argument_means_the_original_key():
    segments = [ChordSegment(0.0, 2.0, parse_jams("C"))]
    chart = transposed_chart(segments, parse_key("C major"))
    assert chart.semitones == 0
    assert chart.target_key == parse_key("C major")
    assert chart.entries[0].label == "C"


def test_chart_transposition_is_not_limited_to_six_semitones():
    # Only *audio* is capped at +/-6; a chart may go anywhere.
    segments = [ChordSegment(0.0, 2.0, parse_jams("C"))]
    chart = transposed_chart(segments, parse_key("C major"), semitones=11)
    assert chart.entries[0].label == "B"


def test_the_real_song_transposition_the_spike_measured():
    """Task 1 ran a real C major song and its +2 render through the model.

    The model itself produced exactly these pairs. Transposing the base chart
    by +2 must reproduce the +2 chart the model independently detected.
    """
    observed_base = ["C:maj", "A:min", "A:min7", "F:maj", "G:maj", "C:maj/5"]
    expected_plus2 = ["D", "Bm", "Bm7", "G", "A", "D/A"]
    segments = [ChordSegment(i * 2.0, i * 2.0 + 2.0, parse_jams(l))
                for i, l in enumerate(observed_base)]
    chart = transposed_chart(segments, parse_key("C major"), semitones=2)
    assert chart.target_key == parse_key("D major")
    assert [e.label for e in chart.entries] == expected_plus2
