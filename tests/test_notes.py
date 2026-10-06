import pytest

from weddingsong.theory.notes import (
    MAJOR_SIGNATURES, MINOR_SIGNATURES,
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


def test_the_tritone_is_the_sharp_exception_in_each_key():
    # #IV is conventionally sharp where it is the tritone above the tonic...
    assert spell_pc(6, Key("C", "major")) == "F#"
    # ...but pc 6 is not the tritone of F major, so it reads as bII there.
    assert spell_pc(6, Key("F", "major")) == "Gb"
    # Everything else on the flat side lowers a degree rather than raising one.
    assert spell_pc(1, Key("C", "major")) == "Db"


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


# --- chromatic spelling (review finding 1) --------------------------------
#
# The flat side of a key is where pop and wedding repertoire lives: bVII, bVI
# and bIII are everywhere. Spelling them from a fixed sharp table gives a C
# major chart reading "A#", which a musician reads as broken.

@pytest.mark.parametrize("key_text,pc,expected", [
    # C major: signature 0, no accidental direction at all.
    ("C major", 10, "Bb"),    # bVII - the commonest borrowed chord there is
    ("C major", 8, "Ab"),     # bVI
    ("C major", 3, "Eb"),     # bIII
    ("C major", 1, "Db"),     # bII
    ("C major", 6, "F#"),     # #IV - the conventional exception
    # G major: one sharp, but its flat side is still flat.
    ("G major", 10, "Bb"),
    ("G major", 5, "F"),      # diatonic in G? no - F natural is bVII
    ("G major", 3, "Eb"),
    ("G major", 1, "C#"),     # #IV of G is C#
    # A minor: the raised 6th and 7th are sharp; everything else flat.
    ("A minor", 8, "G#"),     # raised 7th - the harmonic minor leading tone
    ("A minor", 6, "F#"),     # raised 6th - melodic minor
    ("A minor", 10, "Bb"),    # bII
    # F major: already flat, stays flat.
    ("F major", 3, "Eb"),
    ("F major", 8, "Ab"),
    ("F major", 11, "B"),     # #IV of F is B natural, not Cb
    # C minor: raised 6th and 7th again.
    ("C minor", 11, "B"),     # raised 7th
    ("C minor", 9, "A"),      # raised 6th
    ("C minor", 1, "Db"),     # bII
    ("C minor", 4, "E"),      # the major third - E, never Fb
    # B major: five sharps, and its #IV really is E#.
    ("B major", 5, "E#"),
    ("B major", 0, "C"),      # bII of B is C natural, not B#
    ("B major", 7, "G"),
])
def test_chromatic_notes_are_spelled_as_altered_scale_degrees(key_text, pc, expected):
    assert spell_pc(pc, parse_key(key_text)) == expected


def test_no_chromatic_spelling_needs_a_double_accidental():
    for key in [Key(t, "major") for t in MAJOR_SIGNATURES if abs(MAJOR_SIGNATURES[t]) <= 6] + \
               [Key(t, "minor") for t in MINOR_SIGNATURES if abs(MINOR_SIGNATURES[t]) <= 6]:
        for pc in range(12):
            spelled = spell_pc(pc, key)
            assert "##" not in spelled and "bb" not in spelled, f"{spelled} in {key}"
            assert len(spelled) <= 2, f"{spelled} in {key}"


def test_every_pitch_class_still_spells_to_the_right_pitch():
    """Whatever we call it, it must still BE the note we were asked for."""
    from weddingsong.theory.notes import NATURAL_PC
    for key in [Key(t, "major") for t in MAJOR_SIGNATURES if abs(MAJOR_SIGNATURES[t]) <= 6] + \
               [Key(t, "minor") for t in MINOR_SIGNATURES if abs(MINOR_SIGNATURES[t]) <= 6]:
        for pc in range(12):
            s = spell_pc(pc, key)
            offset = s[1:].count("#") - s[1:].count("b")
            assert (NATURAL_PC[s[0]] + offset) % 12 == pc, f"{s} is not pc {pc} in {key}"


def test_minor_six_semitone_tie_prefers_flats():
    # A minor +6: D# minor (6 sharps) and Eb minor (6 flats) tie on count.
    # Musicians read Eb minor; D# minor needs C## for its leading tone.
    assert key_for_shift(Key("A", "minor"), 6) == Key("Eb", "minor")
    assert key_for_shift(Key("A", "minor"), -6) == Key("Eb", "minor")
    # Major is unchanged: sharps going up, flats coming down.
    assert key_for_shift(Key("C", "major"), 6) == Key("F#", "major")
    assert key_for_shift(Key("C", "major"), -6) == Key("Gb", "major")
