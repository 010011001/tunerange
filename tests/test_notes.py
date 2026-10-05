import pytest

from weddingsong.theory.notes import (
    Key, parse_key, format_key, diatonic_spellings, spell_pc,
    key_for_shift, semitones_between,
)


def test_pitch_class_of_tonic():
    assert Key("C", "major").tonic_pc == 0
    assert Key("F#", "major").tonic_pc == 6
    assert Key("Bb", "major").tonic_pc == 10


@pytest.mark.parametrize("tonic,mode,sig", [
    ("C", "major", 0), ("G", "major", 1), ("D", "major", 2), ("B", "major", 5),
    ("F#", "major", 6), ("F", "major", -1), ("Bb", "major", -2),
    ("Eb", "major", -3), ("Ab", "major", -4), ("Gb", "major", -6),
    ("A", "minor", 0), ("E", "minor", 1), ("C", "minor", -3), ("F#", "minor", 3),
])
def test_key_signatures(tonic, mode, sig):
    assert Key(tonic, mode).signature == sig


def test_minor_uses_relative_minor_signature():
    # A minor has no accidentals, unlike A major's three sharps.
    assert Key("A", "minor").signature == 0
    assert Key("A", "major").signature == 3


def test_diatonic_spellings_of_d_major():
    # D E F# G A B C#
    assert diatonic_spellings(Key("D", "major")) == {
        2: "D", 4: "E", 6: "F#", 7: "G", 9: "A", 11: "B", 1: "C#",
    }


def test_diatonic_spellings_of_c_minor():
    # Natural minor: C D Eb F G Ab Bb
    assert diatonic_spellings(Key("C", "minor")) == {
        0: "C", 2: "D", 3: "Eb", 5: "F", 7: "G", 8: "Ab", 10: "Bb",
    }


def test_spell_diatonic_note_uses_the_key_spelling():
    assert spell_pc(6, Key("D", "major")) == "F#"     # not Gb
    assert spell_pc(3, Key("Bb", "major")) == "Eb"    # not D#
    assert spell_pc(8, Key("C", "minor")) == "Ab"     # not G#


def test_spell_chromatic_note_follows_key_accidental_direction():
    assert spell_pc(6, Key("C", "major")) == "F#"     # sharp key -> sharps
    assert spell_pc(6, Key("F", "major")) == "Gb"     # flat key -> flats
    assert spell_pc(1, Key("C", "major")) == "C#"


@pytest.mark.parametrize("src,semis,expected", [
    (Key("C", "major"), 2, Key("D", "major")),
    (Key("C", "major"), -1, Key("B", "major")),      # 5 sharps beats Cb's 7 flats
    (Key("A", "major"), 1, Key("Bb", "major")),      # A# major is not a key
    (Key("Eb", "major"), 1, Key("E", "major")),
    (Key("G", "major"), 3, Key("Bb", "major")),
    (Key("A", "minor"), 3, Key("C", "minor")),
    (Key("F", "major"), 6, Key("B", "major")),
    (Key("C", "major"), 6, Key("F#", "major")),      # 6/6 tie, up -> sharps
    (Key("C", "major"), -6, Key("Gb", "major")),     # 6/6 tie, down -> flats
    (Key("C", "major"), 0, Key("C", "major")),
])
def test_key_for_shift(src, semis, expected):
    assert key_for_shift(src, semis) == expected


def test_semitones_between_is_zero_for_enharmonic_same_key():
    # Review Focus #4: Db and C# are the same pitch; the shift is 0, not 12 or -11.
    assert semitones_between(Key("C#", "major"), Key("Db", "major")) == 0
    assert semitones_between(Key("C", "major"), Key("C", "major")) == 0


def test_semitones_between_takes_the_short_way_round():
    assert semitones_between(Key("C", "major"), Key("D", "major")) == 2
    assert semitones_between(Key("C", "major"), Key("B", "major")) == -1
    assert semitones_between(Key("C", "major"), Key("A", "major")) == -3


@pytest.mark.parametrize("text,expected", [
    ("D", Key("D", "major")),
    ("D major", Key("D", "major")),
    ("Bbm", Key("Bb", "minor")),
    ("A minor", Key("A", "minor")),
    ("f# minor", Key("F#", "minor")),
    ("Eb", Key("Eb", "major")),
])
def test_parse_key(text, expected):
    assert parse_key(text) == expected


def test_parse_key_rejects_nonsense():
    with pytest.raises(ValueError):
        parse_key("H major")


def test_format_key_roundtrips():
    for k in (Key("D", "major"), Key("A", "minor"), Key("Bb", "major")):
        assert parse_key(format_key(k)) == k
