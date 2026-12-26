"""Locate Singerist's pre-cached offline Hugging Face models.

The service user's home cache (`~/.cache/huggingface`) may be cleaned up, and
the provisioned copy on the media disk lives under `HF_HOME`. Both Demucs and
the alignment worker must find an existing snapshot without reaching the
network.
"""
from __future__ import annotations

import os
from pathlib import Path

# Provisioned with the Singerist worker on the external disk.
DEFAULT_EXTERNAL_HF_HOME = Path("/mnt/external/runtime/singerist-model-cache/huggingface")


def hf_hub_caches() -> list[Path]:
    """Candidate Hugging Face hub cache directories, in lookup order."""
    candidates: list[Path] = []
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        candidates.append(Path(hf_home).expanduser() / "hub")
    for name in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        value = os.environ.get(name)
        if value:
            candidates.append(Path(value).expanduser())
    candidates.append(Path.home() / ".cache/huggingface/hub")
    candidates.append(DEFAULT_EXTERNAL_HF_HOME / "hub")
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


def find_snapshot(repo_id: str, revision: str | None = None) -> tuple[Path, Path] | None:
    """Return (snapshot directory, hub cache containing it), or None."""
    folder = "models--" + repo_id.replace("/", "--")
    for hub in hf_hub_caches():
        snapshots = hub / folder / "snapshots"
        if revision:
            candidate = snapshots / revision
            if candidate.is_dir():
                return candidate, hub
        elif snapshots.is_dir():
            for candidate in sorted(snapshots.iterdir()):
                if candidate.is_dir():
                    return candidate, hub
    return None
