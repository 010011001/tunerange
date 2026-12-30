"""Pitch-shifted audio, via ffmpeg's rubberband filter.

`tempo` is deliberately never set: the song must keep its original length so
the chord timestamps still line up with the audio. `formant=preserved` is
what stops a shifted vocal sounding like a chipmunk.
"""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from .concurrency import ConcurrencyGate
from .config import settings

WARN_FROM_SEMITONES = 5

# Rendering is one of the most expensive things this service does - measured
# at ~6.6x real-time, against ~31x for analysis - and the audio endpoint is
# reachable without authentication. FastAPI runs sync handlers in a 40-slot
# threadpool, so without this gate a stranger with the link could have forty
# rubberband processes running at once and the cgroup would OOM-kill the
# service. The gate is shared by every heavy job and configured from
# Settings.max_concurrency at app startup (two on the live server).
_render_gate = ConcurrencyGate(settings.max_concurrency)
RENDER_WAIT_SECONDS = 180

# Different keys of the same source may render concurrently up to the gate
# limit, but the same destination must never be written twice at once.
_dest_locks: dict[str, threading.Lock] = {}
_dest_locks_guard = threading.Lock()


def _destination_lock(dest: Path) -> threading.Lock:
    key = str(dest.resolve())
    with _dest_locks_guard:
        lock = _dest_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _dest_locks[key] = lock
        return lock


def configure_heavy_concurrency(limit: int) -> None:
    """Apply the configured ceiling to every heavy operation's shared gate."""
    _render_gate.configure(limit)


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
    """Render `src` shifted by `semitones` into `dest_dir`. Returns the path.

    Serialised against other renders, and written to a temporary name before
    being moved into place, so a reader streaming the cached file can never
    see it half-written.
    """
    src = Path(src)
    if not src.exists():
        raise RenderError(f"No such audio file: {src}", 404)

    dest_dir = Path(dest_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{src.stem}.{semitones:+d}.mp3"

    # Validate the shift before queueing behind the gate: a bad request should
    # fail at once rather than wait three minutes to be told it was invalid.
    build_ffmpeg_command(src, dest, semitones)

    if not _render_gate.acquire(timeout=RENDER_WAIT_SECONDS):
        raise RenderError(
            "There's a high volume of requests at the moment and audio rendering "
            "is busy. Please wait a moment and try again.", 503
        )
    try:
        # Acquire the per-destination lock only after a gate permit. Heavy
        # callers may hold the gate re-entrantly and call render_shifted, so
        # taking this lock first would invert the order and deadlock.
        dest_lock = _destination_lock(dest)
        with dest_lock:
            # Another caller may have finished this exact render while we waited.
            if dest.exists():
                return dest

            # Keep the .mp3 suffix: ffmpeg picks the muxer from the extension.
            tmp = dest_dir / f"{dest.stem}.{os.getpid()}.part.mp3"
            cmd = build_ffmpeg_command(src, tmp, semitones)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            except subprocess.TimeoutExpired as exc:
                tmp.unlink(missing_ok=True)
                raise RenderError("Pitch shifting timed out.", 504) from exc
            except FileNotFoundError as exc:
                raise RenderError("ffmpeg is not installed.", 500) from exc

            if proc.returncode != 0 or not tmp.exists():
                tmp.unlink(missing_ok=True)
                raise RenderError(f"Pitch shifting failed: {proc.stderr.strip()[:200]}", 500)

            os.replace(tmp, dest)
            return dest
    finally:
        _render_gate.release()
