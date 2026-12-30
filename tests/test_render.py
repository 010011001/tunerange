import subprocess

import pytest

from tunerange.render import (
    RenderError, build_ffmpeg_command, pitch_factor, render_shifted,
    shift_quality_warning,
)


def make_wav(path, seconds=2.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


def duration_of(path):
    return float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip())


def test_pitch_factor_is_an_equal_tempered_ratio():
    assert pitch_factor(0) == pytest.approx(1.0)
    assert pitch_factor(12) == pytest.approx(2.0)
    assert pitch_factor(-12) == pytest.approx(0.5)
    assert pitch_factor(2) == pytest.approx(1.122462, abs=1e-6)


def test_command_uses_rubberband_with_the_quality_settings_from_the_spec():
    cmd = build_ffmpeg_command("in.mp3", "out.mp3", 2)
    joined = " ".join(cmd)
    assert "rubberband" in joined
    assert "pitch=1.122462" in joined
    assert "pitchq=quality" in joined
    assert "formant=preserved" in joined
    assert "transients=crisp" in joined
    assert "tempo=" not in joined          # duration must not change


def test_command_rejects_shifts_outside_the_audio_range():
    for bad in (7, -7, 24):
        with pytest.raises(RenderError) as exc:
            build_ffmpeg_command("in.mp3", "out.mp3", bad)
        assert exc.value.status_code == 400


def test_quality_warning_only_at_the_extremes():
    assert shift_quality_warning(0) is None
    assert shift_quality_warning(4) is None
    assert shift_quality_warning(-4) is None
    assert shift_quality_warning(5) is not None
    assert shift_quality_warning(-6) is not None


def test_busy_render_times_out_with_high_volume_message(tmp_path, monkeypatch):
    import tunerange.render as render_mod

    src = make_wav(tmp_path / "in.wav", 1.0)
    monkeypatch.setattr(render_mod._render_gate, "acquire", lambda timeout=None: False)
    with pytest.raises(RenderError) as exc:
        render_shifted(src, tmp_path / "out", 2)
    assert exc.value.status_code == 503
    assert "high volume of requests" in str(exc.value).lower()
    assert "please wait" in str(exc.value).lower()


def test_render_preserves_duration(tmp_path):
    src = make_wav(tmp_path / "in.wav", 2.0)
    out = render_shifted(src, tmp_path / "out", 3)
    assert out.exists()
    assert duration_of(out) == pytest.approx(duration_of(src), abs=0.15)


def test_render_actually_changes_the_pitch(tmp_path):
    """A 440 Hz tone shifted up 6 semitones must come back near 622.25 Hz.

    Without this the test suite would pass on a render that copied the file.
    6 is the largest shift the spec allows for audio.
    """
    import wave

    import numpy as np

    src = make_wav(tmp_path / "in.wav", 2.0)
    out = render_shifted(src, tmp_path / "out", 6)
    expected_hz = 440.0 * 2 ** (6 / 12)

    # Decode the render to raw mono 44.1k so the FFT is straightforward.
    decoded = tmp_path / "decoded.wav"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(out),
         "-ac", "1", "-ar", "44100", str(decoded)],
        check=True,
    )
    with wave.open(str(decoded)) as w:
        frames = w.readframes(w.getnframes())
        rate = w.getframerate()
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float64)
    # Analyse the middle second, away from edge artefacts.
    mid = samples[rate: 2 * rate] if len(samples) > 2 * rate else samples
    spectrum = np.abs(np.fft.rfft(mid))
    peak_hz = np.fft.rfftfreq(len(mid), 1 / rate)[int(np.argmax(spectrum))]
    assert peak_hz == pytest.approx(expected_hz, rel=0.05), (
        f"peak was {peak_hz:.1f} Hz, wanted ~{expected_hz:.1f} Hz"
    )


def test_zero_shift_still_produces_a_playable_file(tmp_path):
    src = make_wav(tmp_path / "in.wav", 1.0)
    out = render_shifted(src, tmp_path / "out", 0)
    assert out.exists() and out.stat().st_size > 0


def test_render_names_the_file_by_its_shift(tmp_path):
    src = make_wav(tmp_path / "in.wav", 1.0)
    assert "+3" in render_shifted(src, tmp_path / "out", 3).name
    assert "-2" in render_shifted(src, tmp_path / "out", -2).name


def test_render_of_a_missing_file_raises(tmp_path):
    with pytest.raises(RenderError):
        render_shifted(tmp_path / "nope.wav", tmp_path / "out", 1)


def test_render_writes_atomically_so_a_reader_never_sees_a_partial_file(tmp_path, monkeypatch):
    """The destination is deterministic and ffmpeg is called with -y, so two
    concurrent renders of the same shift would truncate and rewrite the same
    path while FileResponse streams it. Render to a temp name, then replace."""
    import tunerange.render as render_mod

    src = make_wav(tmp_path / "in.wav", 1.0)
    seen = {}
    real_run = render_mod.subprocess.run

    def spy(cmd, **kw):
        seen["output_arg"] = cmd[-1]
        return real_run(cmd, **kw)

    monkeypatch.setattr(render_mod.subprocess, "run", spy)
    out = render_shifted(src, tmp_path / "out", 2)
    assert seen["output_arg"] != str(out), "ffmpeg must not write the final path directly"
    assert ".part" in seen["output_arg"]
    assert out.exists()
    assert not list((tmp_path / "out").glob("*.part*")), "temp file must be cleaned up"


def test_concurrent_renders_of_the_same_shift_produce_one_file(tmp_path):
    """Twelve simultaneous requests must not spawn twelve ffmpeg processes
    writing one path."""
    import threading

    src = make_wav(tmp_path / "in.wav", 1.0)
    dest = tmp_path / "out"
    results, errors = [], []

    def go():
        try:
            results.append(render_shifted(src, dest, 2))
        except Exception as exc:        # noqa: BLE001 - recorded for the assert
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert not errors, errors
    assert len({str(r) for r in results}) == 1, "all callers get the same file"
    produced = list(dest.glob("*.mp3"))
    assert len(produced) == 1, f"expected one render, found {[p.name for p in produced]}"
