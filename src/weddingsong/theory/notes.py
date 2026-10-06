"""Keys, key signatures and note spelling.

The rule that matters: a pitch class is spelled by looking it up in the
*target key's* diatonic set. That is why transposing C major up two
semitones yields F# and never Gb.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

NATURAL_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
LETTERS = "CDEFGAB"

SHARP_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT_NAMES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")

# Signed accidental count per key: positive = sharps, negative = flats.
MAJOR_SIGNATURES = {
    "Cb": -7, "Gb": -6, "Db": -5, "Ab": -4, "Eb": -3, "Bb": -2, "F": -1,
    "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7,
}
# A minor key carries its relative major's signature.
MINOR_SIGNATURES = {
    "Ab": -7, "Eb": -6, "Bb": -5, "F": -4, "C": -3, "G": -2, "D": -1,
    "A": 0, "E": 1, "B": 2, "F#": 3, "C#": 4, "G#": 5, "D#": 6, "A#": 7,
}

SHARP_ORDER = "FCGDAEB"
FLAT_ORDER = "BEADGCF"

# Scale degrees of the major and natural-minor scales, in semitones.
MAJOR_STEPS = (0, 2, 4, 5, 7, 9, 11)
MINOR_STEPS = (0, 2, 3, 5, 7, 8, 10)

_KEY_RE = re.compile(r"^\s*([A-Ga-g])([#b]?)\s*(maj|major|m|min|minor)?\s*$")


def _signatures(mode: str) -> dict[str, int]:
    return MAJOR_SIGNATURES if mode == "major" else MINOR_SIGNATURES


@dataclass(frozen=True)
class Key:
    tonic: str   # spelled, e.g. "C", "F#", "Bb"
    mode: str    # "major" or "minor"

    def __post_init__(self) -> None:
        if self.mode not in ("major", "minor"):
            raise ValueError(f"mode must be major or minor, got {self.mode!r}")
        if self.tonic not in _signatures(self.mode):
            raise ValueError(f"{self.tonic} {self.mode} is not a key signature")

    @property
    def tonic_pc(self) -> int:
        letter, accidental = self.tonic[0], self.tonic[1:]
        offset = {"": 0, "#": 1, "b": -1}[accidental]
        return (NATURAL_PC[letter] + offset) % 12

    @property
    def signature(self) -> int:
        return _signatures(self.mode)[self.tonic]


def parse_key(text: str) -> Key:
    m = _KEY_RE.match(text)
    if not m:
        raise ValueError(f"cannot parse key: {text!r}")
    letter, accidental, mode_word = m.group(1).upper(), m.group(2), m.group(3)
    mode = "minor" if mode_word in ("m", "min", "minor") else "major"
    return Key(letter + accidental, mode)


def format_key(key: Key) -> str:
    return f"{key.tonic} {key.mode}"


def diatonic_spellings(key: Key) -> dict[int, str]:
    """The key's seven pitch classes, each mapped to its spelling in this key."""
    sig = key.signature
    accidental_for = {letter: "" for letter in LETTERS}
    if sig > 0:
        for letter in SHARP_ORDER[:sig]:
            accidental_for[letter] = "#"
    elif sig < 0:
        for letter in FLAT_ORDER[:-sig]:
            accidental_for[letter] = "b"

    steps = MAJOR_STEPS if key.mode == "major" else MINOR_STEPS
    tonic_letter_idx = LETTERS.index(key.tonic[0])
    out: dict[int, str] = {}
    for degree, step in enumerate(steps):
        letter = LETTERS[(tonic_letter_idx + degree) % 7]
        out[(key.tonic_pc + step) % 12] = letter + accidental_for[letter]
    return out


def _alter(spelling: str, delta: int) -> str | None:
    """Raise or lower a spelled note by a semitone, keeping its letter.

    Returns None if the result would need a double accidental - nobody wants
    to read `F##` on a chord chart.
    """
    letter, accidentals = spelling[0], spelling[1:]
    offset = accidentals.count("#") - accidentals.count("b") + delta
    if not -1 <= offset <= 1:
        return None
    return letter + {1: "#", 0: "", -1: "b"}[offset]


def spell_pc(pc: int, key: Key) -> str:
    """Spell a pitch class in a key.

    A diatonic note is spelled as the key spells it. A chromatic note is
    spelled as an *altered scale degree* - the note a semitone away, flattened
    or sharpened - rather than from a fixed table. That is what makes bVII in
    C major come out as `Bb` and not `A#`: a sharp-side table would hand a
    singer a C major chart reading `A#`, which reads as a broken tool.

    Three cases take the raised spelling: the tritone above the tonic (#IV is
    conventionally sharp, so C major gives `F#`), and in a minor key the
    raised 6th and 7th, which are the melodic and harmonic minor degrees - A
    minor's leading tone is `G#`, never `Ab`.
    """
    pc %= 12
    diatonic = diatonic_spellings(key)
    if pc in diatonic:
        return diatonic[pc]

    lowered = _alter(diatonic[(pc + 1) % 12], -1) if (pc + 1) % 12 in diatonic else None
    raised = _alter(diatonic[(pc - 1) % 12], 1) if (pc - 1) % 12 in diatonic else None

    sharp_degrees = {(key.tonic_pc + 6) % 12}                    # #IV
    if key.mode == "minor":
        sharp_degrees |= {(key.tonic_pc + 9) % 12,               # raised 6th
                          (key.tonic_pc - 1) % 12}               # raised 7th
    if raised is not None and pc in sharp_degrees:
        return raised

    if lowered is not None and raised is not None:
        # Prefer the lowered reading - borrowed bVII/bVI/bIII are far commoner
        # than their sharp equivalents - unless it costs an extra accidental.
        def cost(s: str) -> int:
            return len(s) - 1
        return min((lowered, raised), key=cost) if cost(raised) < cost(lowered) else lowered
    if lowered is not None:
        return lowered
    if raised is not None:
        return raised
    return SHARP_NAMES[pc] if key.signature >= 0 else FLAT_NAMES[pc]


def key_for_shift(source: Key, semitones: int) -> Key:
    """Pick the target key for a shift: fewest accidentals wins; a 6-sharp /
    6-flat tie goes sharp when shifting up and flat when shifting down."""
    if semitones % 12 == 0:
        return source
    target_pc = (source.tonic_pc + semitones) % 12
    candidates = [
        Key(tonic, source.mode)
        for tonic in _signatures(source.mode)
        if Key(tonic, source.mode).tonic_pc == target_pc
    ]
    # On an exact 6-sharp/6-flat tie, major goes sharp climbing and flat
    # descending. Minor always goes flat: musicians read Eb minor, and D#
    # minor's harmonic leading tone would need C##.
    prefer_sharps = semitones > 0 and source.mode == "major"
    return min(
        candidates,
        key=lambda k: (abs(k.signature), -k.signature if prefer_sharps else k.signature),
    )


def semitones_between(source: Key, target: Key) -> int:
    """Signed shift from source to target, taking the shorter way round.

    Enharmonic keys are the same pitch, so the shift is 0 - not 12.
    """
    delta = (target.tonic_pc - source.tonic_pc) % 12
    return delta - 12 if delta > 6 else delta
