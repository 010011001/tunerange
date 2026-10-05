import subprocess

import pytest

from weddingsong.ingest import (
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
    monkeypatch.setattr("weddingsong.ingest.settings.max_upload_bytes", 1024)
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"x" * 2048, "big.mp3", tmp_path / "out")
    assert exc.value.status_code == 413


def test_upload_rejects_audio_longer_than_the_duration_cap(tmp_path, monkeypatch):
    # Review Focus #3: a duration bomb must be refused before analysis,
    # not after forty minutes of CPU.
    monkeypatch.setattr("weddingsong.ingest.settings.max_audio_seconds", 2)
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
    monkeypatch.setattr("weddingsong.ingest.settings.max_audio_seconds", 2)
    source = make_wav(tmp_path / "long.wav", 6.0)
    out = tmp_path / "out"
    with pytest.raises(IngestError):
        ingest_upload(source.read_bytes(), "long.wav", out)
    assert list(out.glob("*")) == [], "scratch must be cleaned when ingest refuses"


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
