"""Paths and limits. Every value is env-overridable; defaults match the spec."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_DEFAULT_DATA_DIR = Path("/mnt/external/Projects/weddingsong/data")


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class Settings:
    data_dir: Path = field(
        default_factory=lambda: _env_path("WEDDINGSONG_DATA_DIR", _DEFAULT_DATA_DIR)
    )
    max_upload_bytes: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_MAX_UPLOAD_BYTES", 50 * 1024 * 1024)
    )
    max_queue: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_MAX_QUEUE", 5)
    )
    analysis_timeout_s: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_ANALYSIS_TIMEOUT_S", 600)
    )
    # Removing the drums from the longest set song takes about 4 minutes; this
    # leaves room for a 15-minute upload, with margin (drumless spec §4).
    separation_timeout_s: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_SEPARATION_TIMEOUT_S", 1800)
    )
    max_audio_seconds: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_MAX_AUDIO_SECONDS", 900)
    )
    max_semitones: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_MAX_SEMITONES", 6)
    )
    host: str = field(
        default_factory=lambda: os.environ.get("WEDDINGSONG_HOST", "127.0.0.1")
    )
    port: int = field(
        default_factory=lambda: _env_int("WEDDINGSONG_PORT", 8800)
    )
    # Every change to the set list needs this key; reading never does. Empty
    # means nothing can change - a missing key locks the app, never opens it.
    owner_key: str = field(
        default_factory=lambda: os.environ.get("WEDDINGSONG_OWNER_KEY", "")
    )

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
        return self.data_dir / "weddingsong.db"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.upload_dir, self.render_dir, self.work_dir):
            p.mkdir(parents=True, exist_ok=True)


settings = Settings()
