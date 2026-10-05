"""Estimate a song's key from its chords.

Working from recognised chords rather than raw chroma: the harmony is
already known, so the profile is cleaner than anything read off a
spectrogram. Each chord contributes all of its tones, weighted by how long
it is held. The result is correlated against the 24 Krumhansl-Schmuckler
key profiles, with the final and first chords breaking ties - both are
strong tonic cues in popular music.
"""
from __future__ import annotations

from dataclasses import dataclass

from .theory.chords import ChordSegment, chord_tones
from .theory.notes import MAJOR_SIGNATURES, MINOR_SIGNATURES, Key

# Krumhansl-Schmuckler key profiles, rooted at pitch class 0.
MAJOR_PROFILE = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)

TIE_BREAK_BONUS = 0.03


@dataclass(frozen=True)
class KeyEstimate:
    key: Key | None
    confidence: float


def _pitch_class_profile(segments: list[ChordSegment]) -> list[float]:
    weights = [0.0] * 12
    for seg in segments:
        duration = seg.duration
        if duration <= 0:
            continue
        for pc in chord_tones(seg.chord):
            weights[pc] += duration
    return weights


def _correlation(observed: list[float], profile: tuple[float, ...], rotation: int) -> float:
    rotated = [profile[(i - rotation) % 12] for i in range(12)]
    mean_o = sum(observed) / 12
    mean_r = sum(rotated) / 12
    do = [v - mean_o for v in observed]
    dr = [v - mean_r for v in rotated]
    numerator = sum(a * b for a, b in zip(do, dr))
    denominator = (sum(a * a for a in do) * sum(b * b for b in dr)) ** 0.5
    return numerator / denominator if denominator else 0.0


def _candidate_keys() -> list[Key]:
    return (
        [Key(t, "major") for t in MAJOR_SIGNATURES if abs(MAJOR_SIGNATURES[t]) <= 6]
        + [Key(t, "minor") for t in MINOR_SIGNATURES if abs(MINOR_SIGNATURES[t]) <= 6]
    )


def estimate_key(segments: list[ChordSegment]) -> KeyEstimate:
    """Best key for these chords, with a 0..1 confidence.

    Returns `KeyEstimate(None, 0.0)` when there is no harmony to judge -
    silence, spoken word, or an unpitched loop.
    """
    profile = _pitch_class_profile(segments)
    if sum(profile) <= 0:
        return KeyEstimate(None, 0.0)

    sounding = [s for s in segments if not s.chord.is_no_chord and s.duration > 0]
    first_pc = sounding[0].chord.root_pc if sounding else None
    last_pc = sounding[-1].chord.root_pc if sounding else None

    scored: list[tuple[float, Key]] = []
    for key in _candidate_keys():
        reference = MAJOR_PROFILE if key.mode == "major" else MINOR_PROFILE
        score = _correlation(profile, reference, key.tonic_pc)
        if last_pc is not None and key.tonic_pc == last_pc:
            score += TIE_BREAK_BONUS
        if first_pc is not None and key.tonic_pc == first_pc:
            score += TIE_BREAK_BONUS / 2
        scored.append((score, key))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_key = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0

    # Confidence blends absolute fit with the margin over the next candidate:
    # a song that fits one key well and no other is the confident case.
    fit = max(0.0, min(1.0, best_score))
    margin = max(0.0, min(1.0, (best_score - runner_up) * 4))
    confidence = round(max(0.0, min(1.0, 0.6 * fit + 0.4 * margin)), 3)
    return KeyEstimate(best_key, confidence)
