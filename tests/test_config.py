from weddingsong.config import Settings


def test_defaults_live_on_external_disk_not_tmp():
    s = Settings()
    for p in (s.data_dir, s.upload_dir, s.render_dir, s.work_dir):
        assert str(p).startswith("/mnt/external/"), f"{p} must not be on the NVMe"
    assert not str(s.work_dir).startswith("/tmp")


def test_limits_match_the_spec():
    s = Settings()
    assert s.max_upload_bytes == 50 * 1024 * 1024
    assert s.max_queue == 5
    assert s.analysis_timeout_s == 600
    assert s.max_audio_seconds == 900
    assert s.max_semitones == 6
    assert (s.host, s.port) == ("127.0.0.1", 8800)


def test_env_overrides_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    s = Settings()
    assert s.data_dir == tmp_path
    assert s.upload_dir == tmp_path / "uploads"


def test_drum_removal_has_its_own_timeout(monkeypatch):
    """Drumless spec §4: about 7x the longest set song's expected time."""
    assert Settings().separation_timeout_s == 1800
    monkeypatch.setenv("WEDDINGSONG_SEPARATION_TIMEOUT_S", "60")
    assert Settings().separation_timeout_s == 60
