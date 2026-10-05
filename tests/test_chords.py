import pytest

from weddingsong.theory.chords import (
    Chord, ChordSegment, NO_CHORD, parse_jams, format_chord, chord_tones,
)
from weddingsong.theory.notes import Key


def test_parse_simple_triads():
    assert parse_jams("C:maj") == Chord(0, "maj", None)
    assert parse_jams("A:min") == Chord(9, "min", None)
    assert parse_jams("F#:dim") == Chord(6, "dim", None)
    assert parse_jams("Bb:maj7") == Chord(10, "maj7", None)


def test_parse_no_chord():
    assert parse_jams("N") == NO_CHORD
    assert parse_jams("N").is_no_chord


def test_bare_root_means_major():
    assert parse_jams("C") == Chord(0, "maj", None)


def test_parse_slash_chord_by_scale_degree():
    # JAMS inversion notation: /3 is the major third above the root.
    assert parse_jams("C:maj/3") == Chord(0, "maj", 4)
    assert parse_jams("C:maj/5") == Chord(0, "maj", 7)
    assert parse_jams("G:7/b7") == Chord(7, "7", 5)


def test_parse_the_slash_form_the_spike_actually_observed():
    # Task 1 found lv-chordia emits scale-degree form: C:maj/5, D:maj/5.
    # /5 above C is G, above D is A.
    assert parse_jams("C:maj/5") == Chord(0, "maj", 7)
    assert parse_jams("D:maj/5") == Chord(2, "maj", 9)
    assert format_chord(parse_jams("C:maj/5"), Key("C", "major")) == "C/G"
    assert format_chord(parse_jams("D:maj/5"), Key("D", "major")) == "D/A"


def test_parse_slash_chord_by_absolute_note():
    assert parse_jams("C:maj/E") == Chord(0, "maj", 4)
    assert parse_jams("Bb:maj/D") == Chord(10, "maj", 2)


def test_bass_equal_to_root_is_normalised_away():
    assert parse_jams("C:maj/1") == Chord(0, "maj", None)


def test_format_uses_key_spelling():
    assert format_chord(Chord(2, "maj", None), Key("D", "major")) == "D"
    assert format_chord(Chord(11, "min", None), Key("D", "major")) == "Bm"
    assert format_chord(Chord(6, "min", None), Key("D", "major")) == "F#m"   # not Gbm
    assert format_chord(Chord(7, "min", None), Key("Bb", "major")) == "Gm"   # not F##m


def test_format_slash_chord():
    assert format_chord(Chord(2, "maj", 6), Key("D", "major")) == "D/F#"
    assert format_chord(Chord(8, "maj", 0), Key("Ab", "major")) == "Ab/C"


def test_format_no_chord():
    assert format_chord(NO_CHORD, Key("C", "major")) == "N.C."


def test_known_qualities_get_friendly_names():
    k = Key("C", "major")
    assert format_chord(Chord(0, "maj", None), k) == "C"
    assert format_chord(Chord(0, "min", None), k) == "Cm"
    assert format_chord(Chord(0, "min7", None), k) == "Cm7"
    assert format_chord(Chord(0, "maj7", None), k) == "Cmaj7"
    assert format_chord(Chord(0, "7", None), k) == "C7"
    assert format_chord(Chord(0, "hdim7", None), k) == "Cm7b5"
    assert format_chord(Chord(0, "sus4", None), k) == "Csus4"


def test_unknown_quality_passes_through_verbatim():
    # Review Focus #1: an unrecognised quality must render, not crash.
    k = Key("C", "major")
    assert format_chord(Chord(0, "sus4(b7)", None), k) == "Csus4(b7)"
    assert format_chord(Chord(0, "min(11)", None), k) == "Cmin(11)"
    assert parse_jams("C:weird(99)") == Chord(0, "weird(99)", None)


def test_chord_tones_of_triads():
    assert chord_tones(Chord(0, "maj", None)) == (0, 4, 7)
    assert chord_tones(Chord(9, "min", None)) == (9, 0, 4)
    assert chord_tones(Chord(0, "min7", None)) == (0, 3, 7, 10)


def test_chord_tones_of_unknown_quality_falls_back_to_root():
    assert chord_tones(Chord(5, "weird(99)", None)) == (5,)


def test_chord_tones_of_no_chord_is_empty():
    assert chord_tones(NO_CHORD) == ()


def test_segment_duration():
    seg = ChordSegment(1.5, 4.0, Chord(0, "maj", None))
    assert seg.duration == pytest.approx(2.5)
