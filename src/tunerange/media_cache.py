"""Content-addressed local media cache shared by every private account.

R2 is only a temporary transfer ingress for uploads. Once a worker has
validated and copied a file here, playback and every transposition come from
this local cache. Database rows own the *relative* cache key; they never store
an absolute filesystem path in Supabase.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

# Bump either version when the corresponding algorithm/output changes, so old
# cached derivatives can never be mistaken for output from a new engine.
VARIANT_ENGINE_VERSION = "v1"
ANALYSIS_VERSION = "v1"
MAX_CACHE_KEY_CHARS = 512
_KEY_RE = re.compile(r"^[a-z0-9_.+/-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SUFFIX_RE = re.compile(r"^[a-z0-9]{1,8}$")
_PRUNE_STOP = {"originals", "variants", "analysis", "staging"}


class MediaCacheError(RuntimeError):
    pass


@dataclass(frozen=True)
class CacheEntry:
    key: str
    sha256: str
    bytes: int
    path: Path


def digest_file(path: Path | str) -> str:
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _validate_sha256(value: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise MediaCacheError("Invalid media checksum")
    return value


def _validate_suffix(value: str) -> str:
    if not isinstance(value, str) or not _SUFFIX_RE.fullmatch(value):
        raise MediaCacheError("Invalid media format suffix")
    return value


def original_key(sha256: str, suffix: str) -> str:
    sha256 = _validate_sha256(sha256)
    suffix = _validate_suffix(suffix)
    return validate_key(f"originals/{sha256[:2]}/{sha256}.{suffix}")


def variant_key(source_sha256: str, semitones: int, drums: str,
                vocals: str, *, engine: str = VARIANT_ENGINE_VERSION) -> str:
    source_sha256 = _validate_sha256(source_sha256)
    if abs(semitones) > 11 or drums not in ("on", "off") or vocals not in ("on", "off"):
        raise MediaCacheError("Unsupported transposition cache key")
    shift = "0" if semitones == 0 else (f"p{semitones}" if semitones > 0 else f"m{-semitones}")
    return validate_key(
        f"variants/{source_sha256[:2]}/{source_sha256}/{engine}/"
        f"{shift}/{drums}-{vocals}.mp3"
    )


def analysis_key(source_sha256: str, *, version: str = ANALYSIS_VERSION) -> str:
    source_sha256 = _validate_sha256(source_sha256)
    return validate_key(
        f"analysis/{source_sha256[:2]}/{source_sha256}/{version}/chords.json"
    )


def legacy_variant_key(sha256: str, suffix: str) -> str:
    sha256 = _validate_sha256(sha256)
    suffix = _validate_suffix(suffix)
    return validate_key(f"variants/legacy/{sha256[:2]}/{sha256}.{suffix}")


def validate_key(key: str) -> str:
    if not isinstance(key, str) or not 0 < len(key) <= MAX_CACHE_KEY_CHARS:
        raise MediaCacheError("Invalid media cache key")
    if not _KEY_RE.fullmatch(key) or "\\" in key or ".." in key:
        raise MediaCacheError("Invalid media cache key")
    parts = key.split("/")
    if len(parts) < 2 or parts[0] not in _PRUNE_STOP - {"staging"}:
        raise MediaCacheError("Invalid media cache key")
    if any(part in ("", ".", "..") for part in parts):
        raise MediaCacheError("Invalid media cache key")
    return key


class MediaCache:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass
        for name in ("originals", "variants", "analysis", "staging"):
            folder = self.root / name
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                folder.chmod(0o700)
            except OSError:
                pass
        self.staging_root = self.root / "staging"

    def path_for(self, key: str) -> Path | None:
        """Resolve a validated relative key and return it only if it is a file."""
        try:
            key = validate_key(key)
        except MediaCacheError:
            return None
        candidate = self.root.joinpath(*key.split("/"))
        try:
            parent = candidate.parent.resolve()
        except OSError:
            return None
        if parent != self.root and self.root not in parent.parents:
            return None
        return candidate if candidate.is_file() and not candidate.is_symlink() else None

    def require_path(self, key: str) -> Path:
        path = self.path_for(key)
        if path is None:
            raise MediaCacheError("Cached media is missing")
        return path

    def _destination(self, key: str) -> Path:
        key = validate_key(key)
        dest = self.root.joinpath(*key.split("/"))
        try:
            parent = dest.parent.resolve()
        except OSError as exc:
            raise MediaCacheError("Invalid media cache destination") from exc
        if parent != self.root and self.root not in parent.parents:
            raise MediaCacheError("Invalid media cache destination")
        return dest

    def _copy_into(self, source: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = dest.parent / f".{dest.name}.{uuid4().hex}.part"
        try:
            with source.open("rb") as reader, tmp.open("xb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def store_file(self, source: Path | str, key: str) -> CacheEntry:
        """Atomically place `source` at `key`, reusing existing content."""
        source = Path(source)
        if not source.is_file():
            raise MediaCacheError("Source media is missing")
        dest = self._destination(key)
        size = source.stat().st_size
        if size <= 0:
            raise MediaCacheError("Source media is empty")
        digest = digest_file(source)
        if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == size:
            if digest_file(dest) == digest:
                return CacheEntry(validate_key(key), digest, size, dest)
        self._copy_into(source, dest)
        return CacheEntry(validate_key(key), digest, size, dest)

    def store_original(self, source: Path | str, suffix: str,
                       *, expected_sha256: str | None = None) -> CacheEntry:
        source = Path(source)
        if not source.is_file():
            raise MediaCacheError("Source media is missing")
        size = source.stat().st_size
        if size <= 0:
            raise MediaCacheError("Source media is empty")
        digest = digest_file(source)
        if expected_sha256 is not None and digest != expected_sha256:
            raise MediaCacheError("Source checksum changed")
        key = original_key(digest, suffix)
        dest = self._destination(key)
        if not (dest.is_file() and not dest.is_symlink()
                and dest.stat().st_size == size and digest_file(dest) == digest):
            self._copy_into(source, dest)
        return CacheEntry(key, digest, size, dest)

    def store_variant(self, source: Path | str, source_sha256: str,
                      semitones: int, drums: str, vocals: str) -> CacheEntry:
        key = variant_key(source_sha256, semitones, drums, vocals)
        return self.store_file(source, key)

    def store_legacy_variant(self, source: Path | str, suffix: str,
                             expected_sha256: str) -> CacheEntry:
        expected_sha256 = _validate_sha256(expected_sha256)
        source = Path(source)
        if not source.is_file() or digest_file(source) != expected_sha256:
            raise MediaCacheError("Source checksum changed")
        return self.store_file(source, legacy_variant_key(expected_sha256, suffix))

    def write_json(self, key: str, payload: object) -> str:
        key = validate_key(key)
        dest = self._destination(key)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = dest.parent / f".{dest.name}.{uuid4().hex}.part"
        try:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with tmp.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return key

    def read_json(self, key: str) -> object | None:
        path = self.path_for(key)
        if path is None:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def remove(self, key: str) -> bool:
        try:
            path = self.path_for(key)
        except MediaCacheError:
            return False
        if path is None:
            return False
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        parent = path.parent
        while parent != self.root and parent.name not in _PRUNE_STOP:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True

    def sweep_orphans(self, referenced_keys: set[str], referenced_sha256: set[str],
                      *, min_age: float | None = None) -> int:
        """Remove cache files no live media row references.

        `min_age` avoids deleting a file another process just placed before its
        database row was committed. A startup sweep can use zero because no
        worker is running yet.
        """
        expected = set(referenced_keys)
        for sha in referenced_sha256:
            try:
                expected.add(analysis_key(sha))
            except MediaCacheError:
                continue
        now = time.time()
        removed = 0
        for prefix in ("originals", "variants", "analysis"):
            base = self.root / prefix
            if not base.is_dir() or base.is_symlink():
                continue
            for dirpath, dirnames, filenames in os.walk(
                base, topdown=False, followlinks=False
            ):
                directory = Path(dirpath)
                for name in filenames:
                    path = directory / name
                    try:
                        if path.is_symlink() or path.is_dir():
                            continue
                        rel = path.relative_to(self.root).as_posix()
                        if rel in expected:
                            continue
                        if min_age is not None and now - path.stat().st_mtime < min_age:
                            continue
                        path.unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        continue
                if directory != base:
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
        return removed

    def cleanup_staging(self, *, max_age: float | None = None) -> int:
        removed = 0
        now = time.time()
        try:
            entries = list(self.staging_root.iterdir())
        except OSError:
            return 0
        for entry in entries:
            try:
                if max_age is not None and now - entry.stat().st_mtime < max_age:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        return removed
