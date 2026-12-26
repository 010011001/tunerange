import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tunerange import model_cache, separate
from tunerange.separate import (SeparationError, build_demucs_command,
                                  drumless_path_for, instrumental_path_for,
                                  remove_drums, remove_vocals)

RESULT_NAMES = {
    "drums": {"add": "no_drums.mp3", "minus": "minus_drums.mp3"},
    "vocals": {"add": "no_vocals.mp3", "minus": "minus_vocals.mp3"},
}


def _original(tmp_path, name="song.mp3"):
    src = tmp_path / "uploads" / name
    src.parent.mkdir()
    src.write_bytes(b"pretend audio")
    return src


def _fake_demucs(*, returncode=0, writes=True, stderr=""):
    """Stands in for the child process, writing what Demucs would write."""
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        if writes:
            out = Path(cmd[cmd.index("-o") + 1]) / "htdemucs"
            out.mkdir(parents=True, exist_ok=True)
            method = cmd[cmd.index("--other-method") + 1]
            target = cmd[cmd.index("--two-stems") + 1]
            (out / f"{target}.mp3").write_bytes(b"target stem")
            (out / RESULT_NAMES[target][method]).write_bytes(b"everything else")
        return subprocess.CompletedProcess(cmd, returncode, "", stderr)

    return run, seen


def test_the_drumless_version_lives_beside_its_original(tmp_path):
    assert drumless_path_for(tmp_path / "abc.mp3") == tmp_path / "abc.drumless.mp3"
    assert instrumental_path_for(tmp_path / "abc.mp3") == tmp_path / "abc.instrumental.mp3"


def test_removing_vocals_writes_an_instrumental_beside_the_original(tmp_path, monkeypatch):
    original = _original(tmp_path)
    run, seen = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    out = remove_vocals(original, tmp_path / "work" / "j")
    assert out == original.with_name("song.instrumental.mp3")
    assert out.read_bytes() == b"everything else"
    assert seen["cmd"][seen["cmd"].index("--two-stems") + 1] == "vocals"
    assert original.read_bytes() == b"pretend audio"
    assert not (tmp_path / "work" / "j").exists()


@pytest.mark.parametrize("name", ["abc.wav", "abc.m4a", "abc.flac", "abc.mp3"])
def test_any_original_gets_an_mp3_drumless_version_and_is_never_overwritten(tmp_path, name):
    """Review Focus 4: uploads come in five formats; the drumless version is
    always an MP3 beside the original, never the original itself."""
    original = tmp_path / name
    assert drumless_path_for(original) == tmp_path / "abc.drumless.mp3"
    assert drumless_path_for(original) != original


def test_the_command_runs_demucs_with_the_services_own_python(tmp_path):
    """Singerist's worker failed when a bare `demucs` was not on systemd's PATH."""
    cmd = build_demucs_command(tmp_path / "a.mp3", tmp_path / "work")
    assert cmd[:3] == [sys.executable, "-m", "demucs"]


def test_the_command_asks_for_drums_and_everything_else_as_mp3(tmp_path):
    cmd = build_demucs_command(tmp_path / "a.mp3", tmp_path / "work")
    joined = " ".join(cmd)
    for flag in ("-n htdemucs", "--two-stems drums", "-d cpu", "--segment 7",
                 "--mp3", "--mp3-bitrate 320", "--filename {stem}.{ext}"):
        assert flag in joined, flag
    assert cmd[cmd.index("--other-method") + 1] in RESULT_NAMES["drums"]
    assert cmd[cmd.index("-o") + 1] == str(tmp_path / "work")
    assert cmd[-1] == str(tmp_path / "a.mp3")


@pytest.mark.parametrize("method", ["add", "minus"])
def test_success_puts_the_drumless_version_beside_the_original(tmp_path, monkeypatch, method):
    """Both ways of making "everything but the drums" are found, whichever
    the listening sample chose."""
    monkeypatch.setattr("tunerange.separate.OTHER_METHOD", method)
    original = _original(tmp_path)
    run, _ = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    out = remove_drums(original, tmp_path / "work" / "drumless-job1")
    assert out == original.with_name("song.drumless.mp3")
    assert out.read_bytes() == b"everything else"
    assert original.read_bytes() == b"pretend audio", "the original is never touched"


def test_the_work_directory_is_removed_after_success(tmp_path, monkeypatch):
    original = _original(tmp_path)
    run, _ = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    work = tmp_path / "work" / "drumless-job1"
    remove_drums(original, work)
    assert not work.exists(), "the drums stem and the scratch must not pile up"


def test_the_model_never_reaches_the_network(tmp_path, monkeypatch):
    original = _original(tmp_path)
    run, seen = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    remove_drums(original, tmp_path / "work" / "j")
    assert seen["kwargs"]["env"]["HF_HUB_OFFLINE"] == "1"


def test_available_finds_the_model_in_hf_home_when_home_cache_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)
    monkeypatch.setattr(model_cache, "DEFAULT_EXTERNAL_HF_HOME", tmp_path / "missing-cache")
    monkeypatch.setattr(separate, "importlib",
                        types.SimpleNamespace(util=types.SimpleNamespace(find_spec=lambda name: object())))
    assert not separate.available()
    hf_home = tmp_path / "hf"
    snap = (hf_home / "hub" / "models--adefossez--HTDemucs" / "snapshots"
            / "cbc8a9b1a87023b7fd74e7b3412e6321c0eab003")
    snap.mkdir(parents=True)
    (snap / "955717e8.safetensors").write_bytes(b"weights")
    monkeypatch.setenv("HF_HOME", str(hf_home))
    assert separate.available()


def test_demucs_subprocess_is_pointed_at_the_resolved_cache(tmp_path, monkeypatch):
    hf_home = tmp_path / "hf"
    snap = (hf_home / "hub" / "models--adefossez--HTDemucs" / "snapshots"
            / "cbc8a9b1a87023b7fd74e7b3412e6321c0eab003")
    snap.mkdir(parents=True)
    (snap / "955717e8.safetensors").write_bytes(b"weights")
    monkeypatch.setenv("HF_HOME", str(hf_home))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)
    run, seen = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    remove_drums(_original(tmp_path), tmp_path / "work" / "j")
    env = seen["kwargs"]["env"]
    assert env["HF_HOME"] == str(hf_home)
    assert env["HF_HUB_CACHE"] == str(hf_home / "hub")
    assert env["HUGGINGFACE_HUB_CACHE"] == str(hf_home / "hub")


def test_the_path_handed_to_demucs_is_absolute(tmp_path, monkeypatch):
    _original(tmp_path)
    run, seen = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    monkeypatch.chdir(tmp_path / "uploads")
    remove_drums(Path("song.mp3"), tmp_path / "work" / "j")       # deliberately relative
    assert os.path.isabs(seen["cmd"][-1])


def test_the_timeout_comes_from_settings(tmp_path, monkeypatch):
    original = _original(tmp_path)
    monkeypatch.setattr("tunerange.separate.settings.separation_timeout_s", 9)
    run, seen = _fake_demucs()
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    remove_drums(original, tmp_path / "work" / "j")
    assert seen["kwargs"]["timeout"] == 9


def test_a_run_that_takes_too_long_is_stopped_and_cleaned_up(tmp_path, monkeypatch):
    original = _original(tmp_path)
    work = tmp_path / "work" / "j"

    def slow(cmd, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).mkdir(parents=True, exist_ok=True)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr("tunerange.separate.subprocess.run", slow)
    with pytest.raises(SeparationError, match="too long"):
        remove_drums(original, work)
    assert not work.exists()
    assert not drumless_path_for(original).exists()


def test_a_failed_run_reports_why_and_leaves_nothing_behind(tmp_path, monkeypatch):
    original = _original(tmp_path)
    work = tmp_path / "work" / "j"
    run, _ = _fake_demucs(returncode=1, writes=False,
                          stderr="Traceback ...\nRuntimeError: weights not found")
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    with pytest.raises(SeparationError, match="weights not found"):
        remove_drums(original, work)
    assert not work.exists()
    assert not drumless_path_for(original).exists()


def test_a_run_killed_for_memory_says_so(tmp_path, monkeypatch):
    """Review Focus 3: the memory cap's OOM kill ends the child with SIGKILL
    and no message; an empty reason would send whoever reads the job down
    the wrong path."""
    original = _original(tmp_path)
    run, _ = _fake_demucs(returncode=-9, writes=False)
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    with pytest.raises(SeparationError, match="memory"):
        remove_drums(original, tmp_path / "work" / "j")


def test_a_run_that_writes_nothing_is_an_error(tmp_path, monkeypatch):
    original = _original(tmp_path)
    run, _ = _fake_demucs(writes=False)
    monkeypatch.setattr("tunerange.separate.subprocess.run", run)
    with pytest.raises(SeparationError, match="no file"):
        remove_drums(original, tmp_path / "work" / "j")
    assert not drumless_path_for(original).exists()


def test_a_missing_original_is_an_error(tmp_path):
    with pytest.raises(SeparationError):
        remove_drums(tmp_path / "gone.mp3", tmp_path / "work" / "j")


@pytest.mark.slow
def test_real_demucs_removes_drums_from_a_synthetic_clip(tmp_path):
    """Real htdemucs, offline, end to end. Needs demucs in the venv (Task 6)."""
    pytest.importorskip("demucs")
    src = tmp_path / "uploads" / "clip.mp3"
    src.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=220:duration=8",
         "-ar", "44100", "-ac", "2", str(src)],
        check=True,
    )
    out = remove_drums(src, tmp_path / "work" / "j")
    assert out == drumless_path_for(src.resolve())
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(out)],
        capture_output=True, text=True, check=True)
    assert float(probe.stdout) == pytest.approx(8.0, abs=0.2), "the length is kept"
    assert not (tmp_path / "work" / "j").exists()
