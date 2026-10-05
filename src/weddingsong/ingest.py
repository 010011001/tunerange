"""Getting audio in.

Three rules here earn their keep. A file is audio because ffprobe says so,
never because of its extension or the MIME type the browser claimed.
Duration is checked before anything expensive runs - a three-hour livestream
URL should cost a second to refuse, not forty minutes of CPU. And every path
handed downstream is absolute, because lv-chordia resolves a relative path
against its own package directory rather than the working directory.
"""
from __future__ import annotations

import json
import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import settings

SUPPORTED_EXTENSIONS = frozenset({".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac"})

ANALYSIS_SAMPLE_RATE = 44100
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")


class IngestError(Exception):
    """Something about the input is wrong, with the HTTP status to report."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class IngestResult:
    original_path: Path
    analysis_path: Path
    duration_s: float
    title: str


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"{cmd[0]} timed out", 504) from exc
    except FileNotFoundError as exc:
        raise IngestError(f"{cmd[0]} is not installed", 500) from exc


def probe_duration(path: Path) -> float:
    """Duration in seconds. Raises IngestError(415) if this is not audio."""
    proc = _run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type:format=duration",
        "-of", "json", str(path),
    ], timeout=60)
    if proc.returncode != 0:
        raise IngestError("That file is not audio we can read.", 415)
    try:
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        if not streams or streams[0].get("codec_type") != "audio":
            raise IngestError("That file has no audio track.", 415)
        return float(data["format"]["duration"])
    except IngestError:
        raise
    except (KeyError, ValueError, IndexError) as exc:
        raise IngestError("That file is not audio we can read.", 415) from exc


def _check_duration(duration_s: float) -> None:
    if duration_s > settings.max_audio_seconds:
        limit = settings.max_audio_seconds // 60
        raise IngestError(
            f"That audio is too long ({duration_s / 60:.0f} min). The limit is {limit} min.",
            413,
        )


def _to_analysis_wav(source: Path, dest_dir: Path) -> Path:
    out = dest_dir / f"{source.stem}.analysis.wav"
    proc = _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source), "-ac", "1", "-ar", str(ANALYSIS_SAMPLE_RATE),
        "-vn", str(out),
    ])
    if proc.returncode != 0 or not out.exists():
        raise IngestError(f"Could not decode that audio: {proc.stderr.strip()[:200]}", 415)
    return out


def _safe_stem(name: str) -> str:
    return _SAFE_NAME.sub("_", Path(name).stem).strip() or "song"


def _prepared_dir(dest_dir: Path) -> Path:
    """Absolute destination directory, created if missing."""
    dest_dir = Path(dest_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir


def ingest_upload(data: bytes, filename: str, dest_dir: Path) -> IngestResult:
    if not data:
        raise IngestError("That file is empty.", 415)
    if len(data) > settings.max_upload_bytes:
        limit_mb = settings.max_upload_bytes // (1024 * 1024)
        raise IngestError(f"That file is larger than {limit_mb} MB.", 413)

    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise IngestError(f"{suffix or 'That file type'} is not supported. Try: {supported}", 415)

    dest_dir = _prepared_dir(dest_dir)
    original = dest_dir / f"{uuid.uuid4().hex}{suffix}"
    original.write_bytes(data)

    try:
        duration = probe_duration(original)
        _check_duration(duration)
        analysis = _to_analysis_wav(original, dest_dir)
    except IngestError:
        original.unlink(missing_ok=True)
        raise

    return IngestResult(original, analysis, duration, _safe_stem(filename))


def ingest_url(url: str, dest_dir: Path) -> IngestResult:
    """Fetch audio from a URL with yt-dlp.

    Duration is read from yt-dlp's metadata and checked *before* downloading,
    so a livestream costs one metadata request rather than a full fetch.
    """
    if not url.strip():
        raise IngestError("No URL given.", 400)
    dest_dir = _prepared_dir(dest_dir)

    meta_proc = _run(["yt-dlp", "--no-playlist", "--dump-single-json", "--", url], timeout=120)
    if meta_proc.returncode != 0:
        detail = (meta_proc.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise IngestError(f"Could not read that link: {detail[:200]}", 422)

    try:
        meta = json.loads(meta_proc.stdout)
    except ValueError as exc:
        raise IngestError("Could not read that link.", 422) from exc

    if meta.get("is_live"):
        raise IngestError("That is a live stream, which cannot be analysed.", 413)

    declared = meta.get("duration")
    if declared:
        _check_duration(float(declared))

    title = _safe_stem(meta.get("title") or "download")
    stem = dest_dir / uuid.uuid4().hex
    dl_proc = _run([
        "yt-dlp", "--no-playlist", "-f", "bestaudio/best",
        "-x", "--audio-format", "mp3",
        "-o", f"{stem}.%(ext)s", "--", url,
    ], timeout=600)
    if dl_proc.returncode != 0:
        detail = (dl_proc.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise IngestError(f"Download failed: {detail[:200]}", 422)

    downloaded = next(iter(sorted(dest_dir.glob(f"{stem.name}.*"))), None)
    if downloaded is None:
        raise IngestError("Download produced no audio file.", 422)

    try:
        duration = probe_duration(downloaded)
        _check_duration(duration)          # the real file, in case metadata lied
        analysis = _to_analysis_wav(downloaded, dest_dir)
    except IngestError:
        downloaded.unlink(missing_ok=True)
        raise

    return IngestResult(downloaded, analysis, duration, title)
