"""Chord recognition via lv-chordia.

Inference runs in a child process. That is what makes the spec's 600 s
timeout enforceable from a worker thread, keeps a bloated run from taking
the service down with it, and spares the web process from importing torch
at all. Everything shape-related lives in `_segments_from_raw`, which is
pure and needs no model.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .config import settings
from .theory.chords import ChordSegment, parse_jams

CHORD_DICT = "submission"   # ~170 chords: the vocabulary/accuracy sweet spot

# Run in the child: read audio, print JSON. Kept as source so there is no
# second entry point to keep in sync.
_RUNNER = (
    "import json,sys\n"
    "from lv_chordia.chord_recognition import chord_recognition\n"
    "json.dump(chord_recognition(audio_path=sys.argv[1], chord_dict_name=sys.argv[2]), sys.stdout)\n"
)


class AnalysisError(Exception):
    """Chord recognition could not produce a usable chart."""


def _segments_from_raw(raw: list[dict]) -> list[ChordSegment]:
    """Turn lv-chordia's JSON into ChordSegments.

    Zero- and negative-length segments are dropped: they carry no harmony and
    would divide by zero in the key finder.
    """
    if not raw:
        raise AnalysisError("Chord recognition returned nothing for this audio.")

    segments = [
        ChordSegment(float(item["start_time"]), float(item["end_time"]),
                     parse_jams(str(item["chord"])))
        for item in raw
    ]
    usable = sorted(
        (s for s in segments if s.end_s > s.start_s),
        key=lambda s: s.start_s,
    )
    if not usable:
        raise AnalysisError("Chord recognition returned no usable segments.")
    return usable


def _run_recognition(wav_path: Path) -> list[dict]:
    """Run the model in a child process, bounded by the configured timeout.

    The path is passed absolute: lv-chordia resolves a relative path against
    its own package directory, not the working directory.
    """
    timeout = settings.analysis_timeout_s
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _RUNNER, str(wav_path), CHORD_DICT],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AnalysisError(
            f"Analysis took too long (over {timeout // 60} minutes) and was stopped."
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        raise AnalysisError(f"Chord recognition failed: {detail[:300]}")

    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise AnalysisError("Chord recognition produced unreadable output.") from exc


def analyze_chords(wav_path: Path | str) -> list[ChordSegment]:
    """Recognise chords in a WAV, as time-ordered segments."""
    wav_path = Path(wav_path)
    if not wav_path.exists():
        raise AnalysisError(f"No such audio file: {wav_path}")
    try:
        raw = _run_recognition(wav_path.resolve())
    except AnalysisError:
        raise
    except Exception as exc:  # the model surface is broad; report, never leak
        raise AnalysisError(f"Chord recognition failed: {exc}") from exc
    return _segments_from_raw(raw)
