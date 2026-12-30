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

logger = logging.getLogger("tunerange.ingest")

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
    artist: str = ""
    track: str = ""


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


def _tidy_title(text: str) -> str:
    """Collapse whitespace/control characters and cap the display length."""
    return " ".join(_CONTROL_CHARS.sub(" ", text).split())[:MAX_TITLE_CHARS].rstrip()


def _display_title(text: str) -> str:
    """A title as the page shows it.

    Files are stored under a uuid, so a title never touches the disk and has
    no reason to lose its punctuation. It is only tidied: control characters
    and runs of whitespace become single spaces, and it is capped in length.
    """
    return _tidy_title(text) or "song"


def _clean_field(text: object) -> str:
    if not str(text or "").strip():
        return ""
    return _tidy_title(str(text))


_JUNK_SUFFIX = re.compile(
    r"\s*(?:[\(\[]\s*(?:official\s+)?(?:lyric\s+video|music\s+video|video|lyrics?|audio|visualizer|performance|mv|hd|4k)[^\]\)]*[\)\]]\s*)+$",
    re.IGNORECASE,
)

# Qualifiers that describe a version of a recording rather than part of the
# song's base title or artist name. They are removed from the fields used to
# query a lyric provider, while the raw display metadata is preserved.
_DESCRIPTOR_START = re.compile(
    r"^(?:live|acoustic|unplugged|official|lyric(?:s)?|music\s+video|video|"
    r"audio|visualizer|performance|studio|remaster(?:ed)?|radio\s+edit|edit|"
    r"remix|mix|version|album\s+version|single\s+version|bonus\s+track|"
    r"extended|demo|instrumental|karaoke|feat\.?|ft\.?|featuring|with|"
    r"\d{4}\s+remaster(?:ed)?|recorded\s+(?:live\s+)?(?:at|in)|"
    r"session\s+(?:recording|version))\b",
    re.IGNORECASE,
)
_BRACKETED = re.compile(r"[\(\[]([^()\[\]]*)[\)\]]")
_TRAILING_DESCRIPTOR = re.compile(
    r"\s+[-–—|/]\s*(?:"
    r"live(?:\s+(?:at|from|in|version|session|recording|stream)\b.*)?"
    r"|acoustic(?:\s+version)?|unplugged(?:\s+version)?"
    r"|official(?:\b.*)?|lyric(?:s)?(?:\s+video)?|music\s+video|video|audio|"
    r"visualizer|performance(?:\s+video)?|studio(?:\s+version)?"
    r"|remaster(?:ed)?(?:\s+\d{4})?|radio\s+edit|edit|remix|mix|version"
    r"|album\s+version|single\s+version|bonus\s+track|extended(?:\s+(?:mix|version))?"
    r"|demo|instrumental|karaoke|feat\.?\s+.*|ft\.?\s+.*|featuring\s+.*"
    r"|with\s+.*|\d{4}\s+remaster(?:ed)?|recorded\s+(?:live\s+)?(?:at|in)\b.*"
    r"|session\s+(?:recording|version)"
    r")$",
    re.IGNORECASE,
)
_FEAT_CREDIT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+.+$", re.IGNORECASE)
_ARTIST_CHANNEL_NOISE = re.compile(
    r"\s*[-–—]\s*(?:topic|vevo|official(?:\s+(?:artist\s+)?(?:channel|video|audio))?)\s*$"
    r"|\s+(?:vevo|official(?:\s+(?:artist\s+)?(?:channel|video|audio))?)\s*$"
    r"|vevo\s*$",
    re.IGNORECASE,
)


def _is_descriptor(text: str) -> bool:
    return bool(_DESCRIPTOR_START.match((text or "").strip()))


def _is_pure_descriptor(text: str) -> bool:
    """True when a separator side is only a version/video qualifier."""
    value = _clean_field(text)
    return bool(value) and bool(_DESCRIPTOR_START.match(value))


def _has_version_descriptor(text: str) -> bool:
    """True when a side of a title carries a version/video qualifier."""
    if _TRAILING_DESCRIPTOR.search(text or ""):
        return True
    return any(_is_descriptor(match.group(1)) for match in _BRACKETED.finditer(text or ""))


def clean_title(text: object) -> str:
    """Base song title with version/video qualifiers removed for lookup.

    Examples:
      "When I Say Your Name (Acoustic)" -> "When I Say Your Name"
      "Tribes (Official Music Video)" -> "Tribes"
      "Song - Live at Wembley" -> "Song"
    Parentheses that are part of the actual title are kept.
    """
    original = _clean_field(text)
    if not original:
        return ""
    value = original
    previous = None
    while previous != value:
        previous = value
        value = _BRACKETED.sub(
            lambda match: " " if _is_descriptor(match.group(1)) else match.group(0),
            value,
        )
        value = " ".join(value.split()).strip()
    value = _FEAT_CREDIT.sub("", value).strip()
    previous = None
    while previous != value:
        previous = value
        value = _TRAILING_DESCRIPTOR.sub("", value).strip()
    value = value.strip(" -–—|/").strip()
    return _clean_field(value) or original


def display_artist(text: object) -> str:
    """Artist as displayed: channel noise removed, featured credits kept."""
    original = _clean_field(text)
    if not original:
        return ""
    value = original
    previous = None
    while previous != value:
        previous = value
        value = _ARTIST_CHANNEL_NOISE.sub("", value).strip()
        value = _strip_track_junk(value)
        value = " ".join(value.split()).strip()
    return _clean_field(value) or original


def clean_artist(text: object) -> str:
    """Primary artist name without channel, video, or featured-credit noise."""
    original = display_artist(text)
    if not original:
        return ""
    value = original
    previous = None
    while previous != value:
        previous = value
        value = _BRACKETED.sub(
            lambda match: " " if _is_descriptor(match.group(1)) else match.group(0),
            value,
        )
        value = " ".join(value.split()).strip()
    value = _FEAT_CREDIT.sub("", value).strip()
    return _clean_field(value) or original


def _strip_track_junk(text: str) -> str:
    previous = None
    while previous != text:
        previous = text
        text = _JUNK_SUFFIX.sub("", text).strip()
    return text


def _artist_matches(known: str, candidate: str) -> bool:
    wanted = set(clean_artist(known).casefold().split())
    found = set(clean_artist(candidate).casefold().split())
    if not wanted or not found:
        return False
    return len(wanted & found) / len(wanted | found) >= 0.6


def parse_artist_title(text: str, known_artist: str = "") -> tuple[str, str]:
    """Best-effort (artist, track) from a display title or file name.

    Handles "Artist - Title" and "Title - Artist", the legacy
    "Song — Artist" form, YouTube's "Title | Artist | ..." shape, and the
    common "Title (Acoustic) - Artist" filename shape. A known artist from
    trusted metadata (tags or yt-dlp) breaks orientation ties. Returns
    ("", cleaned text) when no separator is present.
    """
    cleaned = _clean_field(text)
    if not cleaned:
        return "", ""
    known = clean_artist(known_artist)
    if " | " in cleaned:
        parts = [part.strip() for part in cleaned.split(" | ") if part.strip()]
        parts = [part for part in parts if not _is_descriptor(part)]
        if len(parts) >= 2:
            if known:
                for index, part in enumerate(parts):
                    if _artist_matches(known, part):
                        track = next((p for i, p in enumerate(parts) if i != index), "")
                        return display_artist(part), _strip_track_junk(_clean_field(track))
            return display_artist(parts[1]), _strip_track_junk(_clean_field(parts[0]))
        if len(parts) == 1:
            return "", _strip_track_junk(parts[0])
    for separator in (" — ", " – ", " - "):
        if separator in cleaned:
            left, right = cleaned.split(separator, 1)
            left_clean, right_clean = _clean_field(left), _clean_field(right)
            if not left_clean or not right_clean:
                continue
            left_disp = _strip_track_junk(left_clean)
            right_disp = _strip_track_junk(right_clean)
            if known:
                left_match = _artist_matches(known, left_disp)
                right_match = _artist_matches(known, right_disp)
                if left_match and not right_match:
                    return display_artist(left_disp), right_disp
                if right_match and not left_match:
                    return display_artist(right_disp), left_disp
            # Stored legacy library titles use "Song — Artist".
            if separator == " — ":
                return display_artist(right_disp), left_disp
            # "Song - Live", "Song - Official Video": the right side is a
            # qualifier, not an artist, so keep the song title and let tags
            # or the lyric resolver supply any artist metadata.
            if _is_pure_descriptor(right_disp) and not _is_pure_descriptor(left_disp):
                return "", left_disp
            left_ver = _has_version_descriptor(left_clean)
            right_ver = _has_version_descriptor(right_clean)
            # "Title (Acoustic) - Artist": the descriptor belongs to the title.
            if left_ver and not right_ver:
                return display_artist(right_disp), left_disp
            # "Artist - Title (Official Music Video)": descriptor on the title.
            if right_ver and not left_ver:
                return display_artist(left_disp), right_disp
            # Plain "Artist - Title" is the standard filename convention;
            # the lyric resolver can swap an ambiguous pair if metadata matches.
            return display_artist(left_disp), right_disp
    return "", _strip_track_junk(cleaned)


def tags_metadata(tags: dict[str, str]) -> tuple[str, str]:
    """(artist, track) from embedded tags, preserving display names."""
    artist = display_artist(tags.get("artist") or tags.get("album_artist") or "")
    track = _strip_track_junk(_clean_field(tags.get("title") or ""))
    return artist, track


def probe_tags(path: Path) -> dict[str, str]:
    """Embedded artist/title tags, or {} when unreadable. Never raises."""
    try:
        proc = _run([
            "ffprobe", "-v", "error", "-show_entries", "format_tags",
            "-of", "json", str(path),
        ], timeout=60)
        if proc.returncode != 0:
            return {}
        tags = (json.loads(proc.stdout).get("format", {}) or {}).get("tags") or {}
    except Exception:
        return {}
    cleaned = {}
    for key, value in tags.items():
        field = _clean_field(value)
        if field:
            cleaned[str(key).lower()] = field
    return cleaned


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

    title = _display_title(Path(filename).stem)
    tags = probe_tags(original)
    tag_artist, tag_track = tags_metadata(tags)
    parsed_artist, parsed_track = parse_artist_title(title, known_artist=tag_artist)
    return IngestResult(original, analysis, duration, title,
                        tag_artist or parsed_artist,
                        tag_track or parsed_track or title)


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


_YOUTUBE_HOSTS = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be",
})
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")

# YouTube now requires a JavaScript runtime to solve its player challenge.
# The venv's yt-dlp only enables deno by default, which is not installed; node
# is available on the host, so enable it explicitly for metadata and audio.
_YTDLP_COMMON = ("--no-update", "--no-playlist", "--js-runtimes", "node")


def check_youtube_url(url: str) -> str:
    """Return the single YouTube video id, or raise IngestError(400).

    Private URL imports only accept a single YouTube video. A watch link that
    also carries a playlist query (``v=...&list=...``) still identifies one
    video, so its ``list`` parameter is ignored; the worker always asks
    yt-dlp to run with ``--no-playlist``. The generic SSRF guard still runs
    before any lookup so a hostname that resolves internally is refused
    either way.
    """
    url = (url or "").strip()
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    bad = IngestError("Paste a private HTTPS YouTube video link.", 400)
    if (parsed.scheme != "https" or host not in _YOUTUBE_HOSTS
            or parsed.username or parsed.password or parsed.port):
        raise bad
    if parsed.path == "/playlist":
        raise IngestError("Playlists aren't supported. Link one video.", 400)
    query = urllib.parse.parse_qs(parsed.query)
    if host == "youtu.be":
        video_id = parsed.path.strip("/")
    elif parsed.path == "/watch" and len(query.get("v", [])) == 1:
        video_id = query["v"][0]
    elif parsed.path.startswith("/shorts/"):
        video_id = parsed.path[len("/shorts/"):].strip("/")
    elif parsed.path.startswith("/live/"):
        raise IngestError("Live stream links aren't supported.", 400)
    else:
        raise bad
    if not _YOUTUBE_ID.fullmatch(video_id or ""):
        raise bad
    check_url(url)
    return video_id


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

    meta_proc = _run(["yt-dlp", *_YTDLP_COMMON, "--dump-single-json", "--", url], timeout=120)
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
    raw_artist = (meta.get("artist") or meta.get("creator") or meta.get("uploader")
                  or meta.get("channel") or "")
    artist = display_artist(raw_artist)
    meta_track = _strip_track_junk(_clean_field(meta.get("track") or ""))
    parsed_artist, parsed_track = parse_artist_title(title, known_artist=artist)
    artist = artist or parsed_artist
    track = meta_track or parsed_track
    stem = dest_dir / uuid.uuid4().hex
    try:
        dl_proc = _run([
            "yt-dlp", *_YTDLP_COMMON,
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

        tags = probe_tags(downloaded)
        if tags:
            tag_artist, tag_track = tags_metadata(tags)
            artist = artist or tag_artist
            if not track and tag_track:
                track = tag_track
        track = _strip_track_junk(track or title)

        duration = probe_duration(downloaded)
        _check_duration(duration)          # the real file, in case metadata lied
        analysis = _to_analysis_wav(downloaded, dest_dir)
    except IngestError:
        # yt-dlp leaves .part and intermediate files behind on failure.
        for leftover in dest_dir.glob(f"{stem.name}*"):
            leftover.unlink(missing_ok=True)
        raise

    return IngestResult(downloaded, analysis, duration, title, artist, track)
