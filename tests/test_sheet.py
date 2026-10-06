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
