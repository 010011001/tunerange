"""Paths and limits. Every value is env-overridable; defaults match the spec."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_DEFAULT_DATA_DIR = Path("/mnt/external/Projects/tunerange/data")
_DEFAULT_CACHE_DIR = Path("/mnt/external/runtime/singerist-media-cache")


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def _optional_env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class Settings:
    data_dir: Path = field(
        default_factory=lambda: _env_path("TUNERANGE_DATA_DIR", _DEFAULT_DATA_DIR)
    )
    # Shared, content-addressed local media cache. A temporary test data dir
    # gets a sibling cache unless the operator explicitly configures one.
    media_cache_dir: Path | None = field(
        default_factory=lambda: _optional_env_path("TUNERANGE_MEDIA_CACHE_DIR")
    )
    max_upload_bytes: int = field(
        default_factory=lambda: _env_int("TUNERANGE_MAX_UPLOAD_BYTES", 50 * 1024 * 1024)
    )
    max_queue: int = field(
        default_factory=lambda: _env_int("TUNERANGE_MAX_QUEUE", 5)
    )
    # Maximum heavy operations running at once across public and private work.
    # Pools start with one warm worker and grow on demand up to this ceiling.
    # Two is the safe limit on the current 8-core / 14 GB home server.
    max_concurrency: int = field(
        default_factory=lambda: _env_int("TUNERANGE_MAX_CONCURRENCY", 2)
    )
    analysis_timeout_s: int = field(
        default_factory=lambda: _env_int("TUNERANGE_ANALYSIS_TIMEOUT_S", 600)
    )
    # Removing the drums from the longest set song takes about 4 minutes; this
    # leaves room for a 15-minute upload, with margin (drumless spec §4).
    separation_timeout_s: int = field(
        default_factory=lambda: _env_int("TUNERANGE_SEPARATION_TIMEOUT_S", 1800)
    )
    max_audio_seconds: int = field(
        default_factory=lambda: _env_int("TUNERANGE_MAX_AUDIO_SECONDS", 900)
    )
    max_semitones: int = field(
        default_factory=lambda: _env_int("TUNERANGE_MAX_SEMITONES", 6)
    )
    host: str = field(
        default_factory=lambda: os.environ.get("TUNERANGE_HOST", "127.0.0.1")
    )
    port: int = field(
        default_factory=lambda: _env_int("TUNERANGE_PORT", 8800)
    )
    # Every change to the set list needs this key; reading never does. Empty
    # means nothing can change - a missing key locks the app, never opens it.
    owner_key: str = field(
        default_factory=lambda: os.environ.get("TUNERANGE_OWNER_KEY", "")
    )

    def __post_init__(self) -> None:
        self.max_concurrency = max(1, int(self.max_concurrency))
        if self.media_cache_dir is None:
            try:
                live = self.data_dir.resolve() == _DEFAULT_DATA_DIR.resolve()
            except OSError:
                live = False
            self.media_cache_dir = _DEFAULT_CACHE_DIR if live else self.data_dir / "media-cache"
        else:
            self.media_cache_dir = Path(self.media_cache_dir)

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def render_dir(self) -> Path:
        return self.data_dir / "renders"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tunerange.db"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.upload_dir, self.render_dir, self.work_dir,
                  self.media_cache_dir):
            p.mkdir(parents=True, exist_ok=True)


settings = Settings()
