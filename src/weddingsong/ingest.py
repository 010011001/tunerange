"""Getting audio in.

Three rules here earn their keep. A file is audio because ffprobe says so,
never because of its extension or the MIME type the browser claimed.
Duration is checked before anything expensive runs - a three-hour livestream
URL should cost a second to refuse, not forty minutes of CPU. And every path
handed downstream is absolute, because lv-chordia resolves a relative path
against its own package directory rather than the working directory.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import subprocess
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import settings

logger = logging.getLogger("weddingsong.ingest")

SUPPORTED_EXTENSIONS = frozenset({".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac"})

ANALYSIS_SAMPLE_RATE = 44100

# A hard ceiling on what a download may pull before extraction. `best` can
# fall back to video, so a 15-minute 4K file would otherwise pass every
# duration guard and still write a gigabyte.
MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
MAX_TITLE_CHARS = 200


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


def _display_title(text: str) -> str:
    """A title as the page shows it.

    Files are stored under a uuid, so a title never touches the disk and has
    no reason to lose its punctuation. It is only tidied: control characters
    and runs of whitespace become single spaces, and it is capped in length.
    """
    tidy = " ".join(_CONTROL_CHARS.sub(" ", text).split())
    return tidy[:MAX_TITLE_CHARS].rstrip() or "song"


def _prepared_dir(dest_dir: Path) -> Path:
    """Absolute destination directory, created if missing."""
    dest_dir = Path(dest_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    return dest_dir


def check_extension(filename: str) -> str:
    """Return the validated lowercase suffix, or raise IngestError(415)."""
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise IngestError(
            f"{suffix or 'That file type'} is not supported. Try: {supported}", 415
        )
    return suffix


def staged_upload_path(filename: str, dest_dir: Path) -> Path:
    """Where to stream an incoming upload. Validates the extension first.

    The name is a uuid plus the validated suffix, so a hostile filename
    contributes nothing but its extension.
    """
    suffix = check_extension(filename)
    return _prepared_dir(dest_dir) / f"{uuid.uuid4().hex}{suffix}"


def ingest_staged(original: Path, filename: str, dest_dir: Path) -> IngestResult:
    """Validate and normalise a file already streamed to disk.

    Separate from `ingest_upload` so the HTTP layer can write the body out in
    chunks rather than holding it in memory - forty concurrent 50 MB uploads
    would otherwise be 2 GB of live bytes, over the service's MemoryHigh.
    """
    original = Path(original)
    dest_dir = _prepared_dir(dest_dir)
    try:
        if original.stat().st_size == 0:
            raise IngestError("That file is empty.", 415)
        duration = probe_duration(original)
        _check_duration(duration)
        analysis = _to_analysis_wav(original, dest_dir)
    except IngestError:
        original.unlink(missing_ok=True)
        raise

    return IngestResult(original, analysis, duration, _display_title(Path(filename).stem))


def ingest_upload(data: bytes, filename: str, dest_dir: Path) -> IngestResult:
    if not data:
        raise IngestError("That file is empty.", 415)
    if len(data) > settings.max_upload_bytes:
        limit_mb = settings.max_upload_bytes // (1024 * 1024)
        raise IngestError(f"That file is larger than {limit_mb} MB.", 413)

    original = staged_upload_path(filename, dest_dir)
    original.write_bytes(data)
    return ingest_staged(original, filename, dest_dir)


def _resolve_public(host: str) -> None:
    """Refuse a host that resolves anywhere on this machine or this network.

    The server can reach n8n, Supabase, Ollama, Singerist and the trading bot
    on localhost, plus the whole LAN and the cloud metadata address. The URL
    field is unauthenticated, so without this it is a scanner for all of them.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise IngestError("Could not find that host.", 422) from exc

    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_reserved or address.is_multicast
                or address.is_unspecified):
            raise IngestError("That address is not reachable from here.", 400)


def check_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise IngestError("Only http and https links are supported.", 400)
    if not parsed.hostname:
        raise IngestError("That link has no host.", 400)
    _resolve_public(parsed.hostname)


def ingest_url(url: str, dest_dir: Path) -> IngestResult:
    """Fetch audio from a URL with yt-dlp.

    Duration is read from yt-dlp's metadata and checked *before* downloading,
    so a livestream costs one metadata request rather than a full fetch, and
    an unknown duration is refused rather than waved through.
    """
    url = url.strip()
    if not url:
        raise IngestError("No URL given.", 400)
    check_url(url)
    dest_dir = _prepared_dir(dest_dir)

    meta_proc = _run(["yt-dlp", "--no-playlist", "--dump-single-json", "--", url], timeout=120)
    if meta_proc.returncode != 0:
        # The detail goes to the journal, not to the caller: echoing it back
        # would make this endpoint an oracle for which hosts answer.
        logger.warning("yt-dlp metadata failed for %s: %s",
                       url, meta_proc.stderr.strip()[-500:])
        raise IngestError("Could not read that link.", 422)

    try:
        meta = json.loads(meta_proc.stdout)
    except ValueError as exc:
        raise IngestError("Could not read that link.", 422) from exc

    if meta.get("is_live"):
        raise IngestError("That is a live stream, which cannot be analysed.", 413)
    if meta.get("_type") == "playlist" or "entries" in meta:
        raise IngestError("That is a playlist. Link a single song instead.", 413)

    declared = meta.get("duration")
    if not declared:
        raise IngestError(
            "That link does not say how long it is, so it cannot be checked "
            "against the length limit.", 413)
    _check_duration(float(declared))

    title = _display_title(str(meta.get("title") or ""))
    stem = dest_dir / uuid.uuid4().hex
    try:
        dl_proc = _run([
            "yt-dlp", "--no-playlist",
            "-f", "bestaudio[ext=m4a]/bestaudio/best",
            "--max-filesize", str(MAX_DOWNLOAD_BYTES),
            "--match-filter", f"duration < {settings.max_audio_seconds}",
            "-x", "--audio-format", "mp3",
            "-o", f"{stem}.%(ext)s", "--", url,
        ], timeout=600)
        if dl_proc.returncode != 0:
            logger.warning("yt-dlp download failed for %s: %s",
                           url, dl_proc.stderr.strip()[-500:])
            raise IngestError("Download failed.", 422)

        downloaded = next(iter(sorted(dest_dir.glob(f"{stem.name}.*"))), None)
        if downloaded is None:
            raise IngestError("Download produced no audio file.", 422)

        duration = probe_duration(downloaded)
        _check_duration(duration)          # the real file, in case metadata lied
        analysis = _to_analysis_wav(downloaded, dest_dir)
    except IngestError:
        # yt-dlp leaves .part and intermediate files behind on failure.
        for leftover in dest_dir.glob(f"{stem.name}*"):
            leftover.unlink(missing_ok=True)
        raise

    return IngestResult(downloaded, analysis, duration, title)
