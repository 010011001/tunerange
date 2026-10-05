import pytest

from weddingsong.keyfinder import estimate_key
from weddingsong.theory.chords import NO_CHORD, ChordSegment, parse_jams
from weddingsong.theory.notes import Key, parse_key


def segments_from(labels, seconds=2.0):
    return [ChordSegment(i * seconds, (i + 1) * seconds, parse_jams(l))
            for i, l in enumerate(labels)]


# I-V-vi-IV in every major key: the most common progression in popular music.
MAJOR_PROGRESSIONS = {
    "C major": ["C", "G", "A:min", "F"],
    "G major": ["G", "D", "E:min", "C"],
    "D major": ["D", "A", "B:min", "G"],
    "A major": ["A", "E", "F#:min", "D"],
    "E major": ["E", "B", "C#:min", "A"],
    "F major": ["F", "C", "D:min", "Bb"],
    "Bb major": ["Bb", "F", "G:min", "Eb"],
    "Eb major": ["Eb", "Bb", "C:min", "Ab"],
}


@pytest.mark.parametrize("key_text,labels", MAJOR_PROGRESSIONS.items())
def test_finds_major_keys_from_one_four_five_six(key_text, labels):
    est = estimate_key(segments_from(labels * 4))
    assert est.key == parse_key(key_text)
    assert est.confidence > 0.0


MINOR_PROGRESSIONS = {
    "A minor": ["A:min", "D:min", "E:min", "A:min"],
    "E minor": ["E:min", "A:min", "B:min", "E:min"],
    "D minor": ["D:min", "G:min", "A:min", "D:min"],
    "C minor": ["C:min", "F:min", "G:min", "C:min"],
}


@pytest.mark.parametrize("key_text,labels", MINOR_PROGRESSIONS.items())
def test_finds_minor_keys(key_text, labels):
    est = estimate_key(segments_from(labels * 4))
    assert est.key == parse_key(key_text)


def test_longer_chords_count_for_more():
    # F is held 10x longer than the rest; the key should be F, not C.
    segs = [
        ChordSegment(0.0, 20.0, parse_jams("F")),
        ChordSegment(20.0, 22.0, parse_jams("C")),
        ChordSegment(22.0, 24.0, parse_jams("Bb")),
    ]
    assert estimate_key(segs).key == parse_key("F major")


def test_no_chord_segments_are_ignored():
    labels = ["N", "C", "N", "G", "N", "A:min", "N", "F"]
    assert estimate_key(segments_from(labels * 4)).key == parse_key("C major")


def test_all_silence_yields_no_key_and_zero_confidence():
    # Review Focus #2: no harmony must not divide by zero or assert a key.
    segs = [ChordSegment(i * 2.0, (i + 1) * 2.0, NO_CHORD) for i in range(10)]
    est = estimate_key(segs)
    assert est.key is None
    assert est.confidence == 0.0


def test_empty_input_yields_no_key():
    est = estimate_key([])
    assert est.key is None
    assert est.confidence == 0.0


def test_zero_duration_segments_do_not_crash():
    segs = [ChordSegment(1.0, 1.0, parse_jams("C")), ChordSegment(1.0, 1.0, parse_jams("G"))]
    est = estimate_key(segs)
    assert est.confidence == 0.0


def test_confidence_is_between_zero_and_one():
    est = estimate_key(segments_from(["C", "G", "A:min", "F"] * 4))
    assert 0.0 <= est.confidence <= 1.0


def test_ambiguous_input_scores_lower_than_clear_input():
    clear = estimate_key(segments_from(["C", "G", "A:min", "F"] * 4))
    chromatic = estimate_key(segments_from(
        ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]))
    assert chromatic.confidence < clear.confidence


def test_finds_the_key_of_the_real_song_the_spike_analysed():
    """Task 1: lv-chordia produced these chords for a real C major song.

    Singerist's own stored music_key for that track is 'C major', so this is
    a check against two independent sources rather than a synthetic example.
    """
    observed = ["C:maj", "G:maj", "A:min", "F:maj", "C:maj",
                "G:maj", "A:min7", "F:maj", "C:maj/5", "C:maj"]
    est = estimate_key(segments_from(observed))
    assert est.key == parse_key("C major")
