"""Stem removal (drums or vocals), via Demucs.

The model runs in a child process, as chord recognition does: that is what
makes the timeout enforceable from the worker thread, keeps a bloated run from
taking the service down with it, and spares the web process from importing
torch at all.

Measured on this host: htdemucs took 198 s and peaked at 2,441 MB for the
longest set song (380 s). Two-stem mode runs the full four-source model and
changes only what is saved, so removing drums costs the same as removing vocals.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from .config import settings
from .model_cache import find_snapshot

MODEL = "htdemucs"
MODEL_REPO = "adefossez/HTDemucs"
# Singerist's measured setting; htdemucs was trained on 7.8 s segments.
SEGMENT_SECONDS = 7
# The original is MP3 and the player plays MP3. At 320 kbps a second lossy
# generation is inaudible, and the separated file can stand in for the original
# wherever the original is read - rubberband included.
MP3_BITRATE = 320
# How "everything but the target stem" is made, chosen by ear on the longest set
# song (plan Task 0): "add" sums Demucs' other three estimates, "minus"
# subtracts its target estimate from the original. Demucs names the file after
# the method.
OTHER_METHOD = "add"
# Per-target output names and destination suffixes. A vocal removal produces
# the instrumental (drums, bass and other kept; vocals omitted).
_RESULTS = {
    "drums": {
        "add": "no_drums.mp3",
        "minus": "minus_drums.mp3",
        "suffix": ".drumless.mp3",
    },
    "vocals": {
        "add": "no_vocals.mp3",
        "minus": "minus_vocals.mp3",
        "suffix": ".instrumental.mp3",
    },
}
_LABELS = {"drums": "drums", "vocals": "vocals"}


class SeparationError(Exception):
    """Demucs could not produce the requested separated version."""


def drumless_path_for(original: Path) -> Path:
    """A song's drumless version lives beside its original."""
    return original.with_name(f"{original.stem}.drumless.mp3")


def instrumental_path_for(original: Path) -> Path:
    """A song's instrumental (vocals removed) lives beside its original."""
    return original.with_name(f"{original.stem}.instrumental.mp3")


def available() -> bool:
    """Whether Demucs and its offline weights are present on this host."""
    if importlib.util.find_spec("demucs") is None:
        return False
    found = find_snapshot(MODEL_REPO)
    return bool(found and any(p.is_file() for p in found[0].glob("*.safetensors")))


def _result_path(original: Path, target: str) -> Path:
    if target == "drums":
        return drumless_path_for(original)
    if target == "vocals":
        return instrumental_path_for(original)
    raise ValueError(f"unsupported separation target: {target!r}")


def build_demucs_command(src: Path, out_dir: Path, target: str = "drums") -> list[str]:
    if target not in _RESULTS:
        raise ValueError(f"unsupported separation target: {target!r}")
    # The service's own interpreter, never a bare `demucs`: Singerist's worker
    # failed when that script was not on systemd's PATH.
    return [
        sys.executable, "-m", "demucs",
        "-n", MODEL, "--two-stems", target, "--other-method", OTHER_METHOD,
        "-d", "cpu", "--segment", str(SEGMENT_SECONDS),
        "--mp3", "--mp3-bitrate", str(MP3_BITRATE),
        "-o", str(out_dir), "--filename", "{stem}.{ext}",
        str(src),
    ]


def _failure(proc: subprocess.CompletedProcess, label: str) -> SeparationError:
    if proc.returncode == -signal.SIGKILL:
        # The memory cap's OOM kill leaves no message of its own.
        return SeparationError(
            f"Removing the {label} was killed, most likely for running out of memory.")
    detail = (proc.stderr.strip().splitlines() or ["no output"])[-1]
    return SeparationError(f"Removing the {label} failed: {detail[:300]}")


def _separate(original: Path | str, work_dir: Path | str, target: str) -> Path:
    original = Path(original).resolve()
    if not original.exists():
        raise SeparationError(f"No such audio file: {original}")
    if target not in _RESULTS:
        raise ValueError(f"unsupported separation target: {target!r}")
    label = _LABELS[target]
    work_dir = Path(work_dir)
    timeout = settings.separation_timeout_s
    # The weights load from the local cache, never the network: a service on a
    # public link should not reach out, and a missing cache should fail at once
    # rather than start a download.
    env = {**os.environ, "HF_HUB_OFFLINE": "1"}
    found = find_snapshot(MODEL_REPO)
    if found:
        _snapshot, hub = found
        env["HF_HUB_CACHE"] = str(hub)
        env["HUGGINGFACE_HUB_CACHE"] = str(hub)
        if hub.name == "hub":
            env["HF_HOME"] = str(hub.parent)
    method = OTHER_METHOD
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(build_demucs_command(original, work_dir, target),
                                  capture_output=True, text=True,
                                  timeout=timeout, env=env)
        except subprocess.TimeoutExpired as exc:
            raise SeparationError(
                f"Removing the {label} took too long (over {timeout // 60} minutes) "
                "and was stopped.") from exc
        if proc.returncode != 0:
            raise _failure(proc, label)
        produced = work_dir / MODEL / _RESULTS[target][method]
        if not produced.exists():
            raise SeparationError(f"Removing the {label} produced no file.")
        dest = _result_path(original, target)
        os.replace(produced, dest)
        return dest
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def remove_drums(original: Path | str, work_dir: Path | str) -> Path:
    """Write `original` without its drums beside it, and return that path.

    `work_dir` is scratch for this run alone and is removed whatever happens.
    The result moves into place in one step, so nothing ever reads half a file.
    """
    return _separate(original, work_dir, "drums")


def remove_vocals(original: Path | str, work_dir: Path | str) -> Path:
    """Write an instrumental version of `original` beside it and return it.

    The vocal stem is omitted; drums, bass and the remaining accompaniment are
    kept. `work_dir` is scratch for this run alone and is removed whatever
    happens. The result moves into place in one step.
    """
    return _separate(original, work_dir, "vocals")
