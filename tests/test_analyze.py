import subprocess

import pytest

from weddingsong.analyze import AnalysisError, _segments_from_raw, analyze_chords
from weddingsong.theory.chords import Chord


def test_converts_raw_output_to_segments():
    raw = [
        {"start_time": 0.0, "end_time": 2.5, "chord": "C:maj"},
        {"start_time": 2.5, "end_time": 5.0, "chord": "A:min7"},
    ]
    segs = _segments_from_raw(raw)
    assert [(s.start_s, s.end_s) for s in segs] == [(0.0, 2.5), (2.5, 5.0)]
    assert segs[0].chord == Chord(0, "maj", None)
    assert segs[1].chord == Chord(9, "min7", None)


def test_keeps_no_chord_segments():
    raw = [{"start_time": 0.0, "end_time": 1.0, "chord": "N"}]
    segs = _segments_from_raw(raw)
    assert len(segs) == 1
    assert segs[0].chord.is_no_chord


def test_handles_slash_chords_in_either_notation():
    raw = [
        {"start_time": 0.0, "end_time": 1.0, "chord": "C:maj/3"},
        {"start_time": 1.0, "end_time": 2.0, "chord": "G:maj/B"},
    ]
    segs = _segments_from_raw(raw)
    assert segs[0].chord == Chord(0, "maj", 4)
    assert segs[1].chord == Chord(7, "maj", 11)


def test_handles_the_exact_output_shape_the_spike_observed():
    # Task 1 recorded keys ['chord', 'end_time', 'start_time'] and a leading
    # 0.02s N segment, plus scale-degree slash form.
    raw = [
        {"start_time": 0.0, "end_time": 0.02, "chord": "N"},
        {"start_time": 0.02, "end_time": 2.0, "chord": "C:maj"},
        {"start_time": 2.0, "end_time": 4.02, "chord": "C:maj/5"},
    ]
    segs = _segments_from_raw(raw)
    assert len(segs) == 3
    assert segs[0].chord.is_no_chord
    assert segs[2].chord == Chord(0, "maj", 7)


def test_drops_zero_and_negative_length_segments():
    raw = [
        {"start_time": 0.0, "end_time": 0.0, "chord": "C:maj"},
        {"start_time": 2.0, "end_time": 1.0, "chord": "D:maj"},
        {"start_time": 1.0, "end_time": 2.0, "chord": "G:maj"},
    ]
    segs = _segments_from_raw(raw)
    assert len(segs) == 1
    assert segs[0].chord == Chord(7, "maj", None)


def test_segments_come_back_in_time_order():
    raw = [
        {"start_time": 4.0, "end_time": 6.0, "chord": "G:maj"},
        {"start_time": 0.0, "end_time": 2.0, "chord": "C:maj"},
    ]
    assert [s.start_s for s in _segments_from_raw(raw)] == [0.0, 4.0]


def test_empty_output_is_an_error_not_an_empty_chart():
    with pytest.raises(AnalysisError):
        _segments_from_raw([])


def test_missing_file_raises(tmp_path):
    with pytest.raises(AnalysisError):
        analyze_chords(tmp_path / "nope.wav")


def test_inference_runs_out_of_process(tmp_path, monkeypatch):
    """The web process must never import torch to serve a chord chart."""
    import sys

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["timeout"] = kwargs.get("timeout")
        raise RuntimeError("stop here")

    monkeypatch.setattr("weddingsong.analyze.subprocess.run", fake_run)
    with pytest.raises(AnalysisError):
        analyze_chords(wav)
    assert captured["cmd"][0] == sys.executable
    assert "lv_chordia" in captured["cmd"][2]


def test_the_path_handed_to_the_model_is_absolute(tmp_path, monkeypatch):
    """lv-chordia resolves a relative path against its own package dir."""
    import os

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["audio_arg"] = cmd[3]
        raise RuntimeError("stop here")

    monkeypatch.setattr("weddingsong.analyze.subprocess.run", fake_run)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AnalysisError):
        analyze_chords("a.wav")          # deliberately relative
    assert os.path.isabs(captured["audio_arg"])


def test_analysis_timeout_is_enforced_from_settings(tmp_path, monkeypatch):
    """Spec §10: analysis exceeding the timeout fails the job, not the service."""
    import subprocess as sp

    monkeypatch.setattr("weddingsong.analyze.settings.analysis_timeout_s", 7)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise sp.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr("weddingsong.analyze.subprocess.run", fake_run)
    with pytest.raises(AnalysisError) as exc:
        analyze_chords(wav)
    assert seen["timeout"] == 7
    assert "too long" in str(exc.value).lower()


def test_subprocess_failure_is_reported_not_swallowed(tmp_path, monkeypatch):
    import subprocess as sp

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    monkeypatch.setattr(
        "weddingsong.analyze.subprocess.run",
        lambda cmd, **kw: sp.CompletedProcess(cmd, 1, "", "CUDA not available, boom"),
    )
    with pytest.raises(AnalysisError) as exc:
        analyze_chords(wav)
    assert "boom" in str(exc.value)


def test_unreadable_model_output_is_an_error(tmp_path, monkeypatch):
    import subprocess as sp

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    monkeypatch.setattr(
        "weddingsong.analyze.subprocess.run",
        lambda cmd, **kw: sp.CompletedProcess(cmd, 0, "not json at all", ""),
    )
    with pytest.raises(AnalysisError):
        analyze_chords(wav)


@pytest.mark.slow
def test_real_inference_on_a_synthetic_c_major_clip(tmp_path):
    """Real lv-chordia inference. Deselect with -m 'not slow'."""
    wav = tmp_path / "c.wav"
    # C-E-G mixed: a C major triad with enough length to decode.
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=261.63:duration=10",
         "-f", "lavfi", "-i", "sine=frequency=329.63:duration=10",
         "-f", "lavfi", "-i", "sine=frequency=392.00:duration=10",
         "-filter_complex", "amix=inputs=3:normalize=0",
         "-ar", "44100", "-ac", "1", str(wav)],
        check=True,
    )
    segs = analyze_chords(wav)
    assert segs, "inference returned no segments"
    assert all(s.end_s > s.start_s for s in segs)
    assert all(s.start_s <= s.end_s for s in segs)
