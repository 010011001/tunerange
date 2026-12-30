from pathlib import Path

from tunerange.config import Settings


def test_defaults_live_on_external_disk_not_tmp():
    s = Settings()
    for p in (s.data_dir, s.upload_dir, s.render_dir, s.work_dir, s.media_cache_dir):
        assert str(p).startswith("/mnt/external/"), f"{p} must not be on the NVMe"
    assert not str(s.work_dir).startswith("/tmp")
    assert s.media_cache_dir == Path("/mnt/external/runtime/singerist-media-cache")


def test_limits_match_the_spec():
    s = Settings()
    assert s.max_upload_bytes == 50 * 1024 * 1024
    assert s.max_queue == 5
    assert s.max_concurrency == 2
    assert s.analysis_timeout_s == 600
    assert s.max_audio_seconds == 900
    assert s.max_semitones == 6
    assert (s.host, s.port) == ("127.0.0.1", 8800)


def test_env_overrides_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("TUNERANGE_MEDIA_CACHE_DIR", raising=False)
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path))
    s = Settings()
    assert s.data_dir == tmp_path
    assert s.upload_dir == tmp_path / "uploads"
    assert s.media_cache_dir == tmp_path / "media-cache"


def test_env_overrides_media_cache_dir_and_ensure_dirs_creates_it(monkeypatch, tmp_path):
    cache_dir = tmp_path / "shared-cache"
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TUNERANGE_MEDIA_CACHE_DIR", str(cache_dir))
    s = Settings()
    assert s.media_cache_dir == cache_dir
    s.ensure_dirs()
    assert cache_dir.is_dir() and (tmp_path / "data" / "uploads").is_dir()


def test_drum_removal_has_its_own_timeout(monkeypatch):
    """Drumless spec §4: about 7x the longest set song's expected time."""
    assert Settings().separation_timeout_s == 1800
    monkeypatch.setenv("TUNERANGE_SEPARATION_TIMEOUT_S", "60")
    assert Settings().separation_timeout_s == 60


def test_max_concurrency_is_env_overridable_and_at_least_one(monkeypatch):
    monkeypatch.setenv("TUNERANGE_MAX_CONCURRENCY", "1")
    assert Settings().max_concurrency == 1
    monkeypatch.setenv("TUNERANGE_MAX_CONCURRENCY", "0")
    assert Settings().max_concurrency == 1
