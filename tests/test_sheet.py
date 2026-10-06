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


def test_an_intro_chord_row_does_not_pair_with_the_section_marker_below_it():
    """Found loading a real Phil Wickham chart: the intro's four chords sat
    above "[Verse 1]", so three of them collided past its end and vanished.
    A marker is a heading, not a line of words to hang chords on."""
    rows = parse_sheet("[Intro]\nF#    C#    D#m    B\n\n[Verse 1]\nG\nYou saw me first")
    assert rows[0] == SheetRow("lyric", "[Intro]", ())
    assert rows[1].kind == "chords"
    assert len(rows[1].chords) == 4, "all four intro chords must survive"
    assert rows[2] == SheetRow("lyric", "[Verse 1]", ())


@pytest.mark.parametrize("marker", [
    "[Verse 1]", "[Chorus]", "(Bridge)", "[Instrumental]", "Chorus:", "Verse 2:",
])
def test_a_chord_line_never_takes_a_marker_as_its_lyrics(marker):
    rows = parse_sheet(f"C   Am\n{marker}\nreal words here")
    assert rows[0].kind == "chords"
    assert len(rows[0].chords) == 2
    assert rows[1] == SheetRow("lyric", marker, ())


def test_a_chord_line_still_pairs_with_ordinary_words(marker=None):
    rows = parse_sheet("C   Am\nI found a love")
    assert rows[0].kind == "lyric"
    assert rows[0].text == "I found a love"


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


# --- chunking and transposition -------------------------------------------

from weddingsong.theory.notes import parse_key                      # noqa: E402
from weddingsong.theory.sheet import (                              # noqa: E402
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


def test_two_chords_on_one_word_are_both_kept():
    """Found in the final review on 2026-10-06: the rule was "keep the first",
    so the live set list lost the closing B of a line in It's Always Been You
    and the C of two lines in Walk With You. Spec 11: nothing is silently
    dropped."""
    rows = parse_sheet("C C\nword")
    chunks = render_sheet(rows, parse_key("C major")).rows[0].chunks
    assert [c.chord for c in chunks if c.chord] == ["C", "C"]
    assert "".join(c.text for c in chunks) == "word"


def test_a_second_chord_inside_a_word_sits_where_it_was_written():
    rows = parse_sheet("C   G\nHallelujah")
    chunks = render_sheet(rows, parse_key("C major")).rows[0].chunks
    assert chunks == (Chunk("C", "Hall"), Chunk("G", "elujah"))


def test_several_chords_past_the_end_all_follow_the_line():
    rows = parse_sheet("G      D      Em     C\nhi")
    chunks = render_sheet(rows, parse_key("G major")).rows[0].chunks
    assert chunks == (Chunk("G", "hi"), Chunk("D", ""), Chunk("Em", ""), Chunk("C", ""))


def test_chords_written_in_one_gap_keep_their_order():
    rows = parse_sheet("  F  G\nI      love")
    chunks = render_sheet(rows, parse_key("C major")).rows[0].chunks
    assert chunks == (Chunk(None, "I      "), Chunk("F", ""), Chunk("G", "love"))


@pytest.mark.parametrize("key, chord_line, text", [
    # The column patterns of the three live lines that lost a chord, with
    # the words masked: It's Always Been You lost its closing B, Walk With
    # You lost the C on two lines.
    ("F# major", "B           F#             C#    D#m  B", " xx xxx xxx,  x xxxx xx'x xxx"),
    ("G major", "G C", "xxxx xxxx xx xx xxxxx"),
    ("G major", "G C", "xxxx xxxx xxx..."),
])
def test_the_live_lines_that_lost_a_chord_keep_every_chord(key, chord_line, text):
    rows = parse_sheet(chord_line + "\n" + text)
    chunks = render_sheet(rows, parse_key(key)).rows[0].chunks
    assert [c.chord for c in chunks if c.chord] == chord_line.split()
    assert "".join(c.text for c in chunks) == text


def test_every_parsed_chord_is_rendered_in_order():
    """The invariant behind the cases above: rendering never loses, adds or
    reorders a chord, and never changes the words."""
    import random

    from weddingsong.theory.chords import format_chord

    rng = random.Random(20261006)
    names = ["C", "G", "Am", "F", "D/F#", "Em7", "Bb", "C#m", "Gsus4", "Dadd9"]
    key = parse_key("C major")
    for _ in range(3000):
        words = ["x" * rng.randint(1, 9) for _ in range(rng.randint(1, 8))]
        text = (" " * rng.randint(0, 2)
                + "".join(w + " " * rng.randint(1, 4) for w in words).rstrip())
        line, col = "", rng.randint(0, 3)
        for _ in range(rng.randint(1, 6)):
            line = line.ljust(col) + rng.choice(names)
            col = len(line) + 1 + rng.randint(0, 12)
        rows = parse_sheet(line + "\n" + text)
        assert len(rows) == 1 and rows[0].kind == "lyric", (line, text)
        want = [format_chord(pc.chord, key)
                for pc in sorted(rows[0].chords, key=lambda p: p.column)]
        chunks = render_sheet(rows, key).rows[0].chunks
        assert [c.chord for c in chunks if c.chord] == want, (line, text)
        assert "".join(c.text for c in chunks) == text, (line, text)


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
    # Columns 0/6/11 land on "words", "here" and "now" - three distinct words,
    # so none of the chords merge.
    rows = parse_sheet("C     Em   F#dim\nwords here now")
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


@pytest.mark.parametrize("written, plain", [
    ("B\u266d", "Bb"), ("E\u266dm", "Ebm"), ("F\u266fm", "F#m"),
    ("C\u266f7", "C#7"), ("A\u266d/C", "Ab/C"), ("D/F\u266f", "D/F#"),
])
def test_sharps_and_flats_written_as_symbols_are_read(written, plain):
    """Sites and word processors write B-flat as one character. Unread, the
    whole line falls back to verbatim text and silently stops transposing."""
    assert parse_chord_token(written) == parse_chord_token(plain)


def test_a_line_of_symbol_accidentals_transposes_like_its_ascii_twin():
    key, target = parse_key("Bb major"), parse_key("C major")
    symbols = render_sheet(parse_sheet("B\u266d      F\u266fm\nwords and more"),
                           key, target_key=target)
    plain = render_sheet(parse_sheet("Bb      F#m\nwords and more"), key, target_key=target)
    assert symbols.rows == plain.rows
    assert symbols.rows[0].chunks[0].chord == "C"
