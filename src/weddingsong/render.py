"""Pitch-shifted audio, via ffmpeg's rubberband filter.

`tempo` is deliberately never set: the song must keep its original length so
the chord timestamps still line up with the audio. `formant=preserved` is
what stops a shifted vocal sounding like a chipmunk.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from .config import settings

WARN_FROM_SEMITONES = 5


class RenderError(Exception):
    def __init__(self, message: str, status_code: int = 500) -> None:
        super().__init__(message)
        self.status_code = status_code


def pitch_factor(semitones: int) -> float:
    """Equal-tempered frequency ratio for a semitone shift."""
    return 2 ** (semitones / 12)


def shift_quality_warning(semitones: int) -> str | None:
    """Warn near the edges of the range, where time-stretch artefacts show."""
    if abs(semitones) >= WARN_FROM_SEMITONES:
        return (
            f"{semitones:+d} semitones is a big shift - the audio may sound "
            "smeared. The chord chart is unaffected."
        )
    return None


def build_ffmpeg_command(src: Path | str, dest: Path | str, semitones: int) -> list[str]:
    limit = settings.max_semitones
    if abs(semitones) > limit:
        raise RenderError(
            f"Audio can only be shifted by up to {limit} semitones (asked for {semitones:+d}).",
            400,
        )
    filt = (
        f"rubberband=pitch={pitch_factor(semitones):.6f}"
        ":pitchq=quality:formant=preserved:transients=crisp"
    )
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src), "-filter:a", filt, "-vn", str(dest),
    ]


def render_shifted(src: Path, dest_dir: Path, semitones: int) -> Path:
    """Render `src` shifted by `semitones` into `dest_dir`. Returns the path."""
    src = Path(src)
    if not src.exists():
        raise RenderError(f"No such audio file: {src}", 404)

    dest_dir = Path(dest_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{src.stem}.{semitones:+d}.mp3"

    cmd = build_ffmpeg_command(src, dest, semitones)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired as exc:
        raise RenderError("Pitch shifting timed out.", 504) from exc
    except FileNotFoundError as exc:
        raise RenderError("ffmpeg is not installed.", 500) from exc

    if proc.returncode != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise RenderError(f"Pitch shifting failed: {proc.stderr.strip()[:200]}", 500)
    return dest
