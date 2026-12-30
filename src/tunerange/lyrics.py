"""Free lyrics lookup with cleaned metadata and strict validation.

Providers are only a source of plain words. Their timing data is deliberately
ignored: chord positions come from aligning the saved text against this
recording, never from someone else's upload timestamps.
"""
from __future__ import annotations

import html
import logging
import math
import re
import unicodedata
import urllib.parse
from dataclasses import dataclass, replace

import httpx

from . import ingest

logger = logging.getLogger("tunerange.lyrics")

PROVIDER_TIMEOUT = 12.0
MAX_LYRICS_BYTES = 64 * 1024
LRCLIB_API = "https://lrclib.net/api"
LYRICS_OVH_API = "https://api.lyrics.ovh/v1"
USER_AGENT = "Singerist/0.1 (https://singerist.com)"
QUALIFIERS = ("live", "acoustic", "unplugged", "remaster", "remix", "demo",
              "instrumental", "karaoke", "radio edit")

_LRC_HEADER = re.compile(r"^\s*\[(?:ar|al|ti|au|by|offset|length|re|ve|la):[^\]]*\]\s*$", re.IGNORECASE)
_LRC_TIME = re.compile(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]")
_WORD_TIME = re.compile(r"<\d{1,3}:\d{2}(?:[.:]\d{1,3})?>")
_BREAK_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>]+>")
_PROVIDER_HEADER = re.compile(
    r"^\s*(?:written\s+by|lyrics?\s+by|composed\s+by|paroles\s+de\s+la\s+chanson|"
    r"submit\s+corrections|thanks\s+to)\b",
    re.IGNORECASE,
)


class ProviderError(RuntimeError):
    """One provider could not be reached or answered unexpectedly."""


@dataclass(frozen=True)
class Candidate:
    source: str
    source_id: str
    title: str
    artist: str
    text: str
    duration_s: float | None = None


@dataclass(frozen=True)
class Orientation:
    title: str
    artist: str
    swapped: bool


@dataclass(frozen=True)
class Resolved:
    candidate: Candidate
    query_title: str
    query_artist: str
    swapped: bool
    title_ratio: float
    artist_ratio: float


def word_tokens(text: object) -> list[str]:
    """Case/punctuation/diacritic-folded words for comparison only."""
    value = unicodedata.normalize("NFKD", str(text or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return re.findall(r"[a-z0-9]+", value.casefold())


def _field_ratio(wanted: object, found: object, *, allow_extra: bool = False) -> float:
    exp = set(word_tokens(wanted))
    got = set(word_tokens(found))
    if not exp or not got:
        return 0.0
    overlap = len(exp & got)
    if not overlap:
        return 0.0
    # An artist's collaboration credit ("Victory Worship & ...") still
    # matches the primary artist. Titles must match their base words closely.
    if allow_extra and exp <= got:
        return 1.0
    return overlap / len(exp | got)


def match_score(candidate: Candidate, wanted_title: str, wanted_artist: str) -> tuple[float, float]:
    title_ratio = _field_ratio(
        ingest.clean_title(wanted_title), ingest.clean_title(candidate.title)
    )
    wanted_clean_artist = ingest.clean_artist(wanted_artist)
    if not wanted_clean_artist:
        # We only have a title (for example an untagged upload named
        # "Title Live Artist"). The provider may supply the artist; it is not
        # a mismatch if we never had one to compare against.
        return title_ratio, 1.0
    artist_ratio = _field_ratio(
        wanted_clean_artist, ingest.clean_artist(candidate.artist),
        allow_extra=True,
    )
    return title_ratio, artist_ratio


def valid_text(text: str) -> bool:
    if not isinstance(text, str) or not text.strip() or "\0" in text:
        return False
    if len(text.encode("utf-8")) > MAX_LYRICS_BYTES:
        return False
    return len(word_tokens(text)) >= 2


def clean_provider_text(text: object, title: str = "", artist: str = "") -> str:
    """Plain, singable text with LRC/provider noise removed.

    Provider line timestamps are dropped rather than used later. Actual words,
    punctuation, and stanza breaks are preserved.
    """
    if not isinstance(text, str):
        return ""
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    value = html.unescape(value)
    value = _BREAK_TAG.sub("\n", value)
    value = _HTML_TAG.sub("", value)

    lines: list[str] = []
    for raw in value.split("\n"):
        if _LRC_HEADER.match(raw):
            continue
        line = _LRC_TIME.sub("", _WORD_TIME.sub("", raw)).strip()
        lines.append(line)

    wanted_title = set(word_tokens(ingest.clean_title(title)))
    wanted_artist = set(word_tokens(ingest.clean_artist(artist)))
    cleaned: list[str] = []
    checked_headers = 0
    for line in lines:
        stripped = line.strip()
        if stripped and checked_headers < 4:
            checked_headers += 1
            if _PROVIDER_HEADER.match(stripped):
                continue
            tokens = set(word_tokens(stripped))
            if (wanted_title and wanted_title <= tokens
                    and (not wanted_artist or wanted_artist & tokens)
                    and len(tokens) <= len(wanted_title | wanted_artist) + 4):
                # lyrics.ovh often prepends "Title - Artist" before the words.
                continue
        cleaned.append(line)

    joined = "\n".join(cleaned).strip()
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined


def orientations(song_title: str, artist: str, track: str) -> list[Orientation]:
    """Search orientations from stored metadata, plus the raw title parse.

    If no artist can be derived (an untagged file named only after the song),
    keep a title-only orientation. The provider response still has to match
    the title closely, and its artist is adopted into the saved metadata.
    """
    result: list[Orientation] = []
    seen: set[tuple[str, str]] = set()

    def add(title: object, artist_name: object, swapped: bool,
            *, allow_missing_artist: bool = False) -> None:
        base_title = ingest.clean_title(title)
        base_artist = ingest.clean_artist(artist_name)
        if not base_title or (not base_artist and not allow_missing_artist):
            return
        key = (base_title.casefold(), base_artist.casefold())
        if key in seen:
            return
        seen.add(key)
        result.append(Orientation(base_title, base_artist, swapped))

    if track and artist:
        add(track, artist, False)
        add(artist, track, True)
    if song_title:
        parsed_artist, parsed_track = ingest.parse_artist_title(song_title)
        if parsed_track and parsed_artist:
            add(parsed_track, parsed_artist, False)
            add(parsed_artist, parsed_track, True)
    if not result:
        fallback = track or song_title
        if fallback:
            add(fallback, artist, False, allow_missing_artist=True)
    return result


def _duration_distance(candidate: float | None, duration: float | None) -> float:
    try:
        c = float(candidate) if candidate is not None else None
    except (TypeError, ValueError):
        c = None
    try:
        d = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        d = None
    if c is None or d is None or not math.isfinite(c) or not math.isfinite(d) or c <= 0 or d <= 0:
        return math.inf
    return abs(c - d)


def _qualifier_penalty(song_title: str, track: str, candidate_title: str) -> int:
    raw = f"{track} {song_title}".casefold()
    found = candidate_title.casefold()
    penalty = 0
    for qualifier in QUALIFIERS:
        pattern = rf"\b{re.escape(qualifier)}\b"
        in_song = bool(re.search(pattern, raw))
        in_candidate = bool(re.search(pattern, found))
        if in_song != in_candidate:
            penalty += 1
    return penalty


def _json(response: httpx.Response, provider: str):
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise ProviderError(f"{provider} answered {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError(f"{provider} returned invalid JSON") from exc


def lrclib_search(title: str, artist: str, client: httpx.Client,
                  duration_s: float | None = None) -> list[Candidate]:
    """Search LRCLIB, then read plain lyrics for the best matching records."""
    params = {"track_name": title}
    if artist:
        params["artist_name"] = artist
    search = _json(client.get(
        f"{LRCLIB_API}/v2/search",
        params=params,
    ), "lrclib")
    if not isinstance(search, list):
        return []
    metadata: list[tuple[tuple, dict]] = []
    for item in search:
        if not isinstance(item, dict) or item.get("instrumental"):
            continue
        item_id = item.get("id")
        if isinstance(item_id, bool) or not isinstance(item_id, (int, str)) or not str(item_id).isdigit():
            continue
        if item.get("hasPlainLyrics") is False and item.get("hasSyncedLyrics") is False:
            continue
        probe = Candidate(
            source="lrclib", source_id=str(item_id),
            title=str(item.get("trackName") or ""),
            artist=str(item.get("artistName") or ""),
            text="", duration_s=None,
        )
        title_ratio, artist_ratio = match_score(probe, title, artist)
        if title_ratio < 0.8 or artist_ratio < 0.8:
            continue
        try:
            duration = float(item.get("duration")) if item.get("duration") is not None else None
        except (TypeError, ValueError):
            duration = None
        if duration is not None and (not math.isfinite(duration) or duration <= 0):
            duration = None
        rank = (
            round(title_ratio + artist_ratio, 6),
            min(title_ratio, artist_ratio),
            _duration_distance(duration, duration_s),
        )
        metadata.append((rank, {**item, "_duration": duration}))
    metadata.sort(key=lambda row: (-row[0][0], -row[0][1], row[0][2]))
    candidates: list[Candidate] = []
    for _, item in metadata[:4]:
        item_id = str(item["id"])
        record = _json(client.get(f"{LRCLIB_API}/get/{urllib.parse.quote(item_id)}"), "lrclib")
        if not isinstance(record, dict):
            continue
        raw_text = record.get("plainLyrics")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raw_text = record.get("syncedLyrics")
        if not isinstance(raw_text, str):
            continue
        text = clean_provider_text(raw_text, title=title, artist=artist)
        if not valid_text(text):
            continue
        try:
            duration = record.get("duration", item.get("_duration"))
            duration = float(duration) if duration is not None else None
        except (TypeError, ValueError):
            duration = None
        candidates.append(Candidate(
            source="lrclib",
            source_id=item_id,
            title=str(record.get("trackName") or item.get("trackName") or title),
            artist=str(record.get("artistName") or item.get("artistName") or artist),
            duration_s=duration if duration and math.isfinite(duration) and duration > 0 else None,
            text=text,
        ))
        if len(candidates) >= 2:
            break
    return candidates


def lyrics_ovh_search(title: str, artist: str, client: httpx.Client,
                      duration_s: float | None = None) -> list[Candidate]:
    """Plain-text fallback from lyrics.ovh when LRCLIB has no usable match."""
    safe_title = urllib.parse.quote(title, safe="")
    safe_artist = urllib.parse.quote(artist, safe="")
    data = _json(client.get(f"{LYRICS_OVH_API}/{safe_artist}/{safe_title}"), "lyrics.ovh")
    if not isinstance(data, dict) or not isinstance(data.get("lyrics"), str):
        return []
    text = clean_provider_text(data["lyrics"], title=title, artist=artist)
    if not valid_text(text):
        return []
    return [Candidate(
        source="lyrics.ovh",
        source_id=f"{artist} - {title}"[:200],
        title=title,
        artist=artist,
        duration_s=None,
        text=text,
    )]


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(PROVIDER_TIMEOUT, connect=5.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    )


def find_lyrics(song_title: str, artist: str, track: str,
                duration_s: float | None = None, *,
                client: httpx.Client | None = None) -> Resolved | None:
    """Return the best validated plain-lyrics match, or None.

    Providers are tried in order (LRCLIB first, lyrics.ovh fallback). Base
    title and artist must match; duration and version qualifiers rank
    otherwise valid matches instead of hard-rejecting them.
    """
    options = orientations(song_title, artist, track)
    if not options:
        return None
    owned = client is None
    http = client or _new_client()
    try:
        for provider in (lrclib_search, lyrics_ovh_search):
            matches: list[tuple[tuple, Resolved]] = []
            for option in options:
                # lyrics.ovh addresses lyrics by both artist and title; it
                # cannot be queried safely when the artist is unknown.
                if provider is lyrics_ovh_search and not option.artist:
                    continue
                try:
                    candidates = provider(option.title, option.artist, http,
                                          duration_s)
                except (httpx.HTTPError, ProviderError, ValueError) as exc:
                    logger.warning("Lyrics provider %s failed: %s", provider.__name__, exc)
                    continue
                for candidate in candidates:
                    title_ratio, artist_ratio = match_score(candidate, option.title, option.artist)
                    if title_ratio < 0.8 or artist_ratio < 0.8:
                        continue
                    text = clean_provider_text(candidate.text, option.title, option.artist)
                    if not valid_text(text):
                        continue
                    cleaned = replace(candidate, text=text)
                    distance = _duration_distance(cleaned.duration_s, duration_s)
                    penalty = _qualifier_penalty(song_title, track, cleaned.title)
                    rank = (
                        -(title_ratio + artist_ratio),
                        distance,
                        penalty,
                        1 if option.swapped else 0,
                        provider.__name__,
                    )
                    matches.append((rank, Resolved(
                        candidate=cleaned,
                        query_title=option.title,
                        query_artist=option.artist or ingest.display_artist(cleaned.artist),
                        swapped=option.swapped,
                        title_ratio=title_ratio,
                        artist_ratio=artist_ratio,
                    )))
            if matches:
                matches.sort(key=lambda item: item[0])
                return matches[0][1]
        return None
    finally:
        if owned:
            http.close()
