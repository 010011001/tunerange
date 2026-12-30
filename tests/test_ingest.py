import subprocess
from pathlib import Path

import pytest

from tunerange.ingest import (
    IngestError, ingest_upload, probe_duration, SUPPORTED_EXTENSIONS,
)


def make_wav(path, seconds=3.0):
    """A real audio file, made with ffmpeg so ffprobe will accept it."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         str(path)],
        check=True,
    )
    return path


def test_probe_duration_of_real_audio(tmp_path):
    wav = make_wav(tmp_path / "a.wav", 2.0)
    assert probe_duration(wav) == pytest.approx(2.0, abs=0.2)


def test_probe_rejects_a_file_that_is_not_audio(tmp_path):
    fake = tmp_path / "nope.mp3"
    fake.write_bytes(b"MZ\x90\x00this is not audio at all")
    with pytest.raises(IngestError) as exc:
        probe_duration(fake)
    assert exc.value.status_code == 415


def test_upload_produces_a_mono_44k_wav(tmp_path):
    source = make_wav(tmp_path / "in.wav", 2.0)
    result = ingest_upload(source.read_bytes(), "in.wav", tmp_path / "out")
    assert result.analysis_path.exists()
    assert result.analysis_path.suffix == ".wav"
    # ffprobe emits these in the stream's own field order, not the order asked
    # for, so compare as a set of values rather than a fixed string.
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=channels,sample_rate",
         "-of", "csv=p=0", str(result.analysis_path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert set(probe.split(",")) == {"1", "44100"}, f"want mono 44.1k, got {probe}"


def test_upload_keeps_the_original_file_too(tmp_path):
    source = make_wav(tmp_path / "in.wav", 1.0)
    result = ingest_upload(source.read_bytes(), "in.wav", tmp_path / "out")
    assert result.original_path.exists()
    assert result.original_path != result.analysis_path


def test_analysis_path_is_absolute(tmp_path):
    # Task 1 found lv-chordia resolves a relative path against its own package
    # directory, so what ingest hands downstream must already be absolute.
    source = make_wav(tmp_path / "in.wav", 1.0)
    result = ingest_upload(source.read_bytes(), "in.wav", tmp_path / "out")
    assert result.analysis_path.is_absolute()
    assert result.original_path.is_absolute()


def test_title_comes_from_the_filename(tmp_path):
    source = make_wav(tmp_path / "in.wav", 1.0)
    result = ingest_upload(source.read_bytes(), "Perfect - Ed Sheeran.mp3", tmp_path / "out")
    assert result.title == "Perfect - Ed Sheeran"


def test_upload_rejects_an_unsupported_extension(tmp_path):
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"whatever", "song.txt", tmp_path / "out")
    assert exc.value.status_code == 415
    assert ".txt" not in SUPPORTED_EXTENSIONS


def test_upload_rejects_a_file_over_the_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr("tunerange.ingest.settings.max_upload_bytes", 1024)
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"x" * 2048, "big.mp3", tmp_path / "out")
    assert exc.value.status_code == 413


def test_upload_rejects_audio_longer_than_the_duration_cap(tmp_path, monkeypatch):
    # Review Focus #3: a duration bomb must be refused before analysis,
    # not after forty minutes of CPU.
    monkeypatch.setattr("tunerange.ingest.settings.max_audio_seconds", 2)
    source = make_wav(tmp_path / "long.wav", 6.0)
    with pytest.raises(IngestError) as exc:
        ingest_upload(source.read_bytes(), "long.wav", tmp_path / "out")
    assert exc.value.status_code == 413
    assert "too long" in str(exc.value).lower()


def test_upload_rejects_empty_input(tmp_path):
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"", "empty.mp3", tmp_path / "out")
    assert exc.value.status_code == 415


def test_a_rejected_upload_leaves_no_file_behind(tmp_path, monkeypatch):
    monkeypatch.setattr("tunerange.ingest.settings.max_audio_seconds", 2)
    source = make_wav(tmp_path / "long.wav", 6.0)
    out = tmp_path / "out"
    with pytest.raises(IngestError):
        ingest_upload(source.read_bytes(), "long.wav", out)
    assert list(out.glob("*")) == [], "scratch must be cleaned when ingest refuses"


# --- URL ingest: SSRF and duration bombs (review findings 7 and 8) --------

@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "gopher://example.com/",
    "ftp://example.com/x.mp3",
    "http://127.0.0.1:8000/",
    "http://localhost:5678/",
    "http://169.254.169.254/latest/meta-data/",
    "http://192.168.1.10:11434/api/tags",
    "http://10.0.0.5/",
    "http://[::1]:4000/",
])
def test_url_ingest_refuses_local_and_non_http_targets(url, tmp_path):
    """The server can reach n8n, Supabase, Ollama, Singerist and the trading
    bot. An unauthenticated URL field must not become a probe for them."""
    from tunerange.ingest import ingest_url
    with pytest.raises(IngestError) as exc:
        ingest_url(url, tmp_path / "out")
    assert exc.value.status_code in (400, 422)


def test_url_ingest_allows_an_ordinary_public_host(tmp_path, monkeypatch):
    """The guard must not refuse the thing the feature exists for."""
    from tunerange import ingest as ing
    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)

    def fake_run(cmd, timeout=None):
        raise ing.IngestError("stopped before network", 422)

    monkeypatch.setattr(ing, "_run", fake_run)
    with pytest.raises(IngestError) as exc:
        ing.ingest_url("https://www.youtube.com/watch?v=abc", tmp_path / "out")
    assert "stopped before network" in str(exc.value)


def test_url_ingest_refuses_a_playlist(tmp_path, monkeypatch):
    from tunerange import ingest as ing
    import json as _json
    import subprocess as _sp
    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    monkeypatch.setattr(ing, "_run", lambda cmd, timeout=None: _sp.CompletedProcess(
        cmd, 0, _json.dumps({"_type": "playlist", "title": "mix", "entries": []}), ""))
    with pytest.raises(IngestError) as exc:
        ing.ingest_url("https://www.youtube.com/playlist?list=x", tmp_path / "out")
    assert exc.value.status_code == 413
    assert "playlist" in str(exc.value).lower()


def test_url_ingest_refuses_unknown_duration(tmp_path, monkeypatch):
    """A missing duration must be a refusal, not a free pass to download."""
    from tunerange import ingest as ing
    import json as _json
    import subprocess as _sp
    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    monkeypatch.setattr(ing, "_run", lambda cmd, timeout=None: _sp.CompletedProcess(
        cmd, 0, _json.dumps({"title": "mystery"}), ""))
    with pytest.raises(IngestError) as exc:
        ing.ingest_url("https://example.com/x", tmp_path / "out")
    assert exc.value.status_code == 413


def test_url_ingest_refuses_a_live_stream(tmp_path, monkeypatch):
    from tunerange import ingest as ing
    import json as _json
    import subprocess as _sp
    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    monkeypatch.setattr(ing, "_run", lambda cmd, timeout=None: _sp.CompletedProcess(
        cmd, 0, _json.dumps({"is_live": True, "title": "live"}), ""))
    with pytest.raises(IngestError) as exc:
        ing.ingest_url("https://example.com/live", tmp_path / "out")
    assert "live" in str(exc.value).lower()


def test_url_download_is_size_and_duration_capped(tmp_path, monkeypatch):
    """-f bestaudio/best falls back to video; bound it explicitly."""
    from tunerange import ingest as ing
    import json as _json
    import subprocess as _sp
    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    seen = []

    def fake_run(cmd, timeout=None):
        seen.append(cmd)
        if "--dump-single-json" in cmd:
            return _sp.CompletedProcess(cmd, 0, _json.dumps(
                {"title": "ok", "duration": 200}), "")
        return _sp.CompletedProcess(cmd, 1, "", "stopped")

    monkeypatch.setattr(ing, "_run", fake_run)
    with pytest.raises(IngestError):
        ing.ingest_url("https://example.com/x", tmp_path / "out")
    download = seen[-1]
    assert "--max-filesize" in download
    for cmd in seen[:2]:
        assert "--no-playlist" in cmd
        assert "--no-update" in cmd
        assert cmd[cmd.index("--js-runtimes") + 1] == "node"


def test_a_failed_url_download_leaves_no_partial_files(tmp_path, monkeypatch):
    from tunerange import ingest as ing
    import json as _json
    import subprocess as _sp
    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    out = tmp_path / "out"

    def fake_run(cmd, timeout=None):
        if "--dump-single-json" in cmd:
            return _sp.CompletedProcess(cmd, 0, _json.dumps(
                {"title": "ok", "duration": 100}), "")
        # Simulate yt-dlp leaving a partial behind before failing.
        stem = [c for c in cmd if c.endswith(".%(ext)s")][0].replace(".%(ext)s", "")
        Path(stem + ".part").write_bytes(b"partial")
        return _sp.CompletedProcess(cmd, 1, "", "network died")

    monkeypatch.setattr(ing, "_run", fake_run)
    with pytest.raises(IngestError):
        ing.ingest_url("https://example.com/x", out)
    assert list(out.glob("*")) == [], list(out.glob("*"))


def test_a_failed_download_logs_the_reason_but_does_not_return_it(tmp_path, monkeypatch, caplog):
    """The client gets a generic message so the endpoint cannot be used to
    probe internal ports; the operator gets the real reason in the journal.

    Found on 2026-10-06: a real download failed and the cause was
    unrecoverable, because the SSRF fix stopped echoing stderr without
    logging it anywhere.
    """
    import json as _json
    import logging
    import subprocess as _sp

    from tunerange import ingest as ing

    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)

    def fake_run(cmd, timeout=None):
        if "--dump-single-json" in cmd:
            return _sp.CompletedProcess(cmd, 0, _json.dumps(
                {"title": "ok", "duration": 100}), "")
        return _sp.CompletedProcess(cmd, 1, "", "ERROR: Sign in to confirm you are not a bot")

    monkeypatch.setattr(ing, "_run", fake_run)
    with caplog.at_level(logging.WARNING, logger="tunerange.ingest"):
        with pytest.raises(IngestError) as exc:
            ing.ingest_url("https://example.com/x", tmp_path / "out")

    assert "not a bot" not in str(exc.value), "the reason must not reach the client"
    assert "not a bot" in caplog.text, "the reason must reach the journal"


def test_a_failed_metadata_lookup_is_logged_too(tmp_path, monkeypatch, caplog):
    import logging
    import subprocess as _sp

    from tunerange import ingest as ing

    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    monkeypatch.setattr(ing, "_run", lambda cmd, timeout=None: _sp.CompletedProcess(
        cmd, 1, "", "ERROR: Video unavailable"))
    with caplog.at_level(logging.WARNING, logger="tunerange.ingest"):
        with pytest.raises(IngestError):
            ing.ingest_url("https://example.com/x", tmp_path / "out")
    assert "Video unavailable" in caplog.text


def test_mp3_input_is_accepted(tmp_path):
    src = tmp_path / "in.mp3"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         str(src)],
        check=True,
    )
    result = ingest_upload(src.read_bytes(), "in.mp3", tmp_path / "out")
    assert result.duration_s == pytest.approx(1.0, abs=0.3)


def test_an_upload_title_keeps_its_punctuation(tmp_path):
    """Files are stored under a uuid, so the title never touches the disk and
    has no reason to lose its commas: "You, Me, and Jesus" stays as written."""
    source = make_wav(tmp_path / "in.wav", 1.0)
    result = ingest_upload(source.read_bytes(), "You, Me, and Jesus.mp3", tmp_path / "out")
    assert result.title == "You, Me, and Jesus"


from tunerange import ingest as _ingest_module

_REAL_RUN = _ingest_module._run


def _fake_download(ing, monkeypatch, meta, workdir):
    """Run ingest_url with yt-dlp faked and ffprobe/ffmpeg real."""
    import json as _json
    import shutil
    import subprocess as _sp

    monkeypatch.setattr(ing, "_resolve_public", lambda host: None)
    audio = make_wav(workdir / "fake-download.wav", 1.0)

    def fake_run(cmd, timeout=None):
        if cmd[0] != "yt-dlp":
            return _REAL_RUN(cmd, timeout=timeout)
        if "--dump-single-json" in cmd:
            return _sp.CompletedProcess(cmd, 0, _json.dumps(meta), "")
        stem = [c for c in cmd if c.endswith(".%(ext)s")][0].replace(".%(ext)s", "")
        shutil.copy(audio, stem + ".mp3")
        return _sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ing, "_run", fake_run)


@pytest.mark.parametrize("youtube_title", [
    "Arbor North - You, Me, and Jesus (Official Lyric Video)",
    "Phil Wickham - It's Always Been You (Official Lyric Video)",
    "Walk With You | Michael Bethany | Official Lyric Video",
    "The Killers - Mr. Brightside",
])
def test_a_url_title_is_kept_as_written(youtube_title, tmp_path, monkeypatch):
    """Found on 2026-10-06: the set list read "You_ Me_ and Jesus _Official
    Lyric Video_" because the title went through the filename sanitiser, and
    Path().stem would also have cut "Mr. Brightside" down to "Mr"."""
    from tunerange import ingest as ing
    _fake_download(ing, monkeypatch, {"title": youtube_title, "duration": 100}, tmp_path)
    result = ing.ingest_url("https://example.com/x", tmp_path / "out")
    assert result.title == youtube_title


def test_a_url_title_is_tidied_but_not_rewritten(tmp_path, monkeypatch):
    from tunerange import ingest as ing
    _fake_download(ing, monkeypatch,
                   {"title": "  Two\n  lines\tand   gaps  ", "duration": 100}, tmp_path)
    assert ing.ingest_url("https://example.com/x", tmp_path / "out").title == "Two lines and gaps"


def test_a_blank_url_title_falls_back_to_song(tmp_path, monkeypatch):
    from tunerange import ingest as ing
    _fake_download(ing, monkeypatch, {"title": "   ", "duration": 100}, tmp_path)
    assert ing.ingest_url("https://example.com/x", tmp_path / "out").title == "song"


def test_a_huge_url_title_is_capped(tmp_path, monkeypatch):
    from tunerange import ingest as ing
    _fake_download(ing, monkeypatch, {"title": "x" * 5000, "duration": 100}, tmp_path)
    assert len(ing.ingest_url("https://example.com/x", tmp_path / "out").title) <= 200
