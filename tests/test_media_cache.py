"""Content-addressed local media cache: validation, dedup, repair and cleanup."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from tunerange.media_cache import (
    ANALYSIS_VERSION,
    MediaCache,
    MediaCacheError,
    analysis_key,
    digest_file,
    legacy_variant_key,
    original_key,
    variant_key,
    validate_key,
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_key_builders_validate_inputs_and_reject_traversal(tmp_path):
    digest = sha(b"audio")
    assert original_key(digest, "mp3") == f"originals/{digest[:2]}/{digest}.mp3"
    assert variant_key(digest, 2, "on", "off") == (
        f"variants/{digest[:2]}/{digest}/v1/p2/on-off.mp3"
    )
    assert variant_key(digest, -2, "on", "on") == (
        f"variants/{digest[:2]}/{digest}/v1/m2/on-on.mp3"
    )
    assert variant_key(digest, 0, "on", "off") == (
        f"variants/{digest[:2]}/{digest}/v1/0/on-off.mp3"
    )
    assert analysis_key(digest) == f"analysis/{digest[:2]}/{digest}/{ANALYSIS_VERSION}/chords.json"
    assert legacy_variant_key(digest, "mp3") == f"variants/legacy/{digest[:2]}/{digest}.mp3"

    for bad in ("", "A" * 64, "abc", "../" + digest):
        with pytest.raises(MediaCacheError):
            original_key(bad, "mp3")
    for bad in ("MP3", "m p3", "toolongformat", ""):
        with pytest.raises(MediaCacheError):
            original_key(digest, bad)
    for args in ((12, "on", "on"), (2, "maybe", "on"), (2, "on", "maybe")):
        with pytest.raises(MediaCacheError):
            variant_key(digest, *args)

    for bad in (
        "", "/originals/aa/name", "originals", "originals/", "originals//name",
        "originals/../escape", "originals/aa/../../escape", "staging/x",
        "other/aa/name", "originals/aa/name\\bad", "originals/aa/UPPER.mp3",
        "originals/" + "a" * 600, "originals/aa/name..mp3",
    ):
        with pytest.raises(MediaCacheError):
            validate_key(bad)


def test_path_resolution_rejects_symlink_escapes(tmp_path):
    root = tmp_path / "cache"
    cache = MediaCache(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.mp3").write_bytes(b"secret")
    digest = sha(b"secret")
    key = original_key(digest, "mp3")
    parent = root / "originals" / digest[:2]
    parent.symlink_to(outside, target_is_directory=True)
    assert cache.path_for(key) is None
    parent.unlink()
    # A symlinked file itself is also refused, even inside the root.
    parent.mkdir()
    (cache.root / key).symlink_to(outside / "secret.mp3")
    assert cache.path_for(key) is None
    assert cache.remove(key) is False


def test_store_dedup_repairs_corrupt_cache_hit_and_validates_checksum(tmp_path):
    cache = MediaCache(tmp_path / "cache")
    first = tmp_path / "first.mp3"
    first.write_bytes(b"same-audio-bytes")
    digest = digest_file(first)
    entry = cache.store_original(first, "mp3")
    assert entry.key == original_key(digest, "mp3")
    assert entry.sha256 == digest and entry.bytes == len(b"same-audio-bytes")
    assert entry.path.is_file() and entry.path.stat().st_mode & 0o777 == 0o600
    assert cache.root.stat().st_mode & 0o777 == 0o700

    second = tmp_path / "second.mp3"
    second.write_bytes(b"same-audio-bytes")
    again = cache.store_original(second, "mp3")
    assert again.key == entry.key and again.path == entry.path

    # A corrupt same-size file is detected and atomically repaired.
    entry.path.write_bytes(b"X" * entry.bytes)
    repaired = cache.store_original(second, "mp3")
    assert digest_file(repaired.path) == digest
    # A corrupt different-size file is replaced too.
    entry.path.write_bytes(b"short")
    repaired = cache.store_original(second, "mp3")
    assert digest_file(repaired.path) == digest

    # Mismatched expected digest is refused and never stored.
    bogus = tmp_path / "bogus.mp3"
    bogus.write_bytes(b"different")
    bad_key = original_key(digest_file(bogus), "mp3")
    with pytest.raises(MediaCacheError):
        cache.store_original(bogus, "mp3", expected_sha256=digest)
    assert cache.path_for(bad_key) is None

    # Variant storage and legacy checksum guard.
    variant = cache.store_variant(first, digest, 2, "on", "off")
    assert variant.key == variant_key(digest, 2, "on", "off")
    assert variant.path.read_bytes() == b"same-audio-bytes"
    with pytest.raises(MediaCacheError):
        cache.store_legacy_variant(first, "mp3", "0" * 64)
    legacy = cache.store_legacy_variant(first, "mp3", digest)
    assert legacy.key == legacy_variant_key(digest, "mp3")

    # Arbitrary keys cannot escape or write outside the cache.
    with pytest.raises(MediaCacheError):
        cache.store_file(first, "../escape.mp3")
    arbitrary = cache.store_file(first, variant_key("f" * 64, 1, "on", "on"))
    assert arbitrary.path.is_file()


def test_json_cache_roundtrip_handles_corruption_and_invalid_keys(tmp_path):
    cache = MediaCache(tmp_path / "cache")
    digest = sha(b"audio")
    key = analysis_key(digest)
    payload = {"version": 1, "segments": [{"root_pc": 0}]}
    assert cache.write_json(key, payload) == key
    assert cache.read_json(key) == payload
    cache.require_path(key).write_text("not json", encoding="utf-8")
    assert cache.read_json(key) is None
    assert cache.read_json("originals/../escape.json") is None
    with pytest.raises(MediaCacheError):
        cache.write_json("staging/escape.json", payload)


def test_sweep_orphans_preserves_live_references_and_analysis(tmp_path):
    cache = MediaCache(tmp_path / "cache")
    src_dir = tmp_path / "sources"
    src_dir.mkdir()
    live_src = src_dir / "live.mp3"
    live_src.write_bytes(b"live-audio")
    live_sha = digest_file(live_src)
    live = cache.store_original(live_src, "mp3")
    live_variant = cache.store_variant(live_src, live_sha, 2, "on", "on")
    live_analysis = cache.write_json(analysis_key(live_sha), {"version": 1})

    dead_src = src_dir / "dead.mp3"
    dead_src.write_bytes(b"dead-audio")
    dead_sha = digest_file(dead_src)
    dead = cache.store_original(dead_src, "mp3")
    dead_variant = cache.store_variant(dead_src, dead_sha, 2, "on", "on")
    dead_analysis = cache.write_json(analysis_key(dead_sha), {"version": 1})

    stray = cache.root / "originals" / "ff" / "stray.bin"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"stray")

    # Fresh unreferenced files are protected when min_age is given.
    assert cache.sweep_orphans({live.key, live_variant.key}, {live_sha}, min_age=3600) == 0

    removed = cache.sweep_orphans({live.key, live_variant.key}, {live_sha})
    assert removed == 4
    assert cache.path_for(live.key) and cache.path_for(live_variant.key)
    assert cache.path_for(live_analysis)
    for gone in (dead.key, dead_variant.key, dead_analysis):
        assert cache.path_for(gone) is None
    assert not stray.exists()

    # Explicit removal prunes empty fanout directories but not cache roots.
    assert cache.remove(live_variant.key) is True
    assert not cache.path_for(live_variant.key)
    assert (cache.root / "variants").is_dir()
    assert cache.remove("../escape") is False


def test_cleanup_staging_respects_age_and_removes_leftovers(tmp_path):
    cache = MediaCache(tmp_path / "cache")
    old_file = cache.staging_root / "old-file"
    old_file.write_bytes(b"old")
    old_dir = cache.staging_root / "old-dir"
    old_dir.mkdir()
    (old_dir / "partial").write_bytes(b"partial")
    new_file = cache.staging_root / "new-file"
    new_file.write_bytes(b"new")
    past = time.time() - 7200
    os.utime(old_file, (past, past))
    os.utime(old_dir, (past, past))

    assert cache.cleanup_staging(max_age=3600) == 2
    assert not old_file.exists() and not old_dir.exists()
    assert new_file.exists()
    assert cache.cleanup_staging() == 1
    assert not new_file.exists()
