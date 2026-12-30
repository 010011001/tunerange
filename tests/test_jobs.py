import subprocess
import threading
import time
from pathlib import Path

import pytest

from tunerange import db
from tunerange.config import Settings
from tunerange.jobs import JobQueue, QueueFullError


def make_wav(path, seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path))
    s = Settings()
    s.ensure_dirs()
    # ingest reads the module-level settings singleton, so point it here too.
    monkeypatch.setattr("tunerange.ingest.settings", s)
    conn = db.connect(s.db_path)
    db.init_schema(conn)
    q = JobQueue(conn, s)
    yield q
    q.stop()
    conn.close()


def wait_for(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def test_submitting_an_upload_creates_a_pending_job(queue, tmp_path):
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    assert db.get_job(queue.conn, job_id)["status"] in ("pending", "running", "done")


def test_submit_records_the_song_with_its_audio_paths(queue, tmp_path):
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    song_id = db.get_job(queue.conn, job_id)["song_id"]
    row = db.get_song(queue.conn, song_id)
    assert row["original_path"] and row["analysis_path"]
    assert row["duration_s"] == pytest.approx(1.0, abs=0.3)


def test_queue_refuses_work_past_the_cap(queue, tmp_path):
    # The queue cap is what protects the CPU on an unauthenticated URL.
    queue.settings.max_queue = 2
    wav = make_wav(tmp_path / "a.wav")
    queue.submit_upload(wav.read_bytes(), "a.wav")
    queue.submit_upload(wav.read_bytes(), "b.wav")
    with pytest.raises(QueueFullError) as exc:
        queue.submit_upload(wav.read_bytes(), "c.wav")
    assert exc.value.status_code == 429


def test_a_bad_upload_is_rejected_at_submit_time(queue):
    from tunerange.ingest import IngestError
    with pytest.raises(IngestError):
        queue.submit_upload(b"not audio at all", "x.mp3")


def test_an_unsupported_extension_is_rejected_at_submit_time(queue):
    from tunerange.ingest import IngestError
    with pytest.raises(IngestError):
        queue.submit_upload(b"data", "song.txt")


def test_a_failing_stage_fails_the_job_with_a_reason(queue, tmp_path, monkeypatch):
    from tunerange.analyze import AnalysisError

    def boom(_path):
        raise AnalysisError("model exploded")

    monkeypatch.setattr("tunerange.jobs.analyze_chords", boom)
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "failed")
    job = db.get_job(queue.conn, job_id)
    assert "model exploded" in job["error"]
    assert db.get_song(queue.conn, job["song_id"])["status"] == "failed"


def test_startup_reconciles_jobs_orphaned_by_a_restart(queue, tmp_path):
    # Review Focus #5: an OOM kill must not leave a job running forever.
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    db.update_job(queue.conn, job_id, status="running", stage="finding chords")

    second = JobQueue(queue.conn, queue.settings)
    second.start()
    second.stop()
    assert db.get_job(queue.conn, job_id)["status"] == "failed"


def test_stop_is_safe_when_never_started(queue):
    queue.stop()      # must not raise


def test_a_worker_survives_a_failed_job_and_runs_the_next(queue, tmp_path, monkeypatch):
    """One bad song must not wedge the queue for every song after it."""
    from tunerange.analyze import AnalysisError
    from tunerange.theory.chords import ChordSegment, parse_jams

    calls = {"n": 0}

    def flaky(_path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AnalysisError("first one fails")
        return [ChordSegment(0.0, 2.0, parse_jams("C:maj")),
                ChordSegment(2.0, 4.0, parse_jams("G:maj"))]

    monkeypatch.setattr("tunerange.jobs.analyze_chords", flaky)
    wav = make_wav(tmp_path / "a.wav")
    first = queue.submit_upload(wav.read_bytes(), "a.wav")
    second = queue.submit_upload(wav.read_bytes(), "b.wav")
    queue.start()

    assert wait_for(lambda: db.get_job(queue.conn, first)["status"] == "failed")
    assert wait_for(lambda: db.get_job(queue.conn, second)["status"] == "done")
    song_id = db.get_job(queue.conn, second)["song_id"]
    assert len(db.load_chords(queue.conn, song_id)) == 2


def test_a_successful_job_deletes_the_analysis_wav(queue, tmp_path, monkeypatch):
    """Nothing reads analysis_path after analysis. A 15-minute song leaves
    ~75MB of mono WAV behind forever if it is not cleaned up."""
    from tunerange.theory.chords import ChordSegment, parse_jams

    monkeypatch.setattr(
        "tunerange.jobs.analyze_chords",
        lambda p: [ChordSegment(0.0, 2.0, parse_jams("C:maj")),
                   ChordSegment(2.0, 4.0, parse_jams("G:maj"))],
    )
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    song_id = db.get_job(queue.conn, job_id)["song_id"]
    analysis = Path(db.get_song(queue.conn, song_id)["analysis_path"])
    original = Path(db.get_song(queue.conn, song_id)["original_path"])
    assert analysis.exists()

    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "done")

    assert not analysis.exists(), "analysis WAV must not outlive the job"
    assert original.exists(), "the original is still needed for playback"


def test_a_failed_job_cleans_up_both_files(queue, tmp_path, monkeypatch):
    """Spec section 10: scratch is cleaned on both success and failure."""
    from tunerange.analyze import AnalysisError

    monkeypatch.setattr(
        "tunerange.jobs.analyze_chords",
        lambda p: (_ for _ in ()).throw(AnalysisError("nope")),
    )
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    song_id = db.get_job(queue.conn, job_id)["song_id"]
    analysis = Path(db.get_song(queue.conn, song_id)["analysis_path"])
    original = Path(db.get_song(queue.conn, song_id)["original_path"])

    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "failed")

    assert not analysis.exists()
    assert not original.exists(), "a song that never produced chords keeps nothing"


@pytest.mark.slow
def test_full_pipeline_reaches_done_with_chords_and_a_key(queue, tmp_path):
    wav = make_wav(tmp_path / "song.wav", 8.0)
    job_id = queue.submit_upload(wav.read_bytes(), "song.wav")
    queue.start()
    assert wait_for(
        lambda: db.get_job(queue.conn, job_id)["status"] in ("done", "failed"),
        timeout=600,
    )
    job = db.get_job(queue.conn, job_id)
    assert job["status"] == "done", job["error"]
    assert db.load_chords(queue.conn, job["song_id"])


# --- drum removal: an extra on a song that already works (2026-10-14) -------

def _ready_song_with_audio(queue):
    """A set song as the live database holds them: ready, with chords, a
    sheet, a saved key and its original audio on disk."""
    from tunerange.theory.chords import ChordSegment, parse_jams
    conn, s = queue.conn, queue.settings
    original = make_wav(s.upload_dir / "abc.wav")
    song_id = db.create_song(conn, "Walk With You — Michael Bethany", "url", "u")
    db.set_song_analysis(conn, song_id, original_path=str(original),
                         analysis_path=str(s.upload_dir / "abc.analysis.wav"),
                         duration_s=1.0)
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("G:maj"))])
    db.save_sheet(conn, song_id, "G\nwalk with you")
    render = s.render_dir / str(song_id) / "abc.+2.mp3"
    render.parent.mkdir(parents=True)
    render.write_bytes(b"a saved key")
    db.cache_render(conn, song_id, 2, str(render))
    db.set_song_status(conn, song_id, "ready")
    return song_id, original, render


def _snapshot(conn, song_id):
    return (dict(db.get_song(conn, song_id)), db.load_chords(conn, song_id),
            db.get_sheet(conn, song_id), db.find_render(conn, song_id, 2))


def _fake_remove_drums(original, work_dir):
    """What Demucs leaves behind: a drumless MP3 beside the original."""
    from tunerange.separate import drumless_path_for
    out = drumless_path_for(Path(original))
    out.write_bytes(b"no drums here")
    return out


def test_a_failed_drum_removal_never_touches_the_song(queue, monkeypatch):
    """Today's failure path deletes a song's audio and marks it failed - right
    for an upload that never produced chords, a disaster for a set song."""
    from tunerange.separate import SeparationError

    def boom(original, work_dir):
        raise SeparationError("Removing the drums failed: weights not found")

    monkeypatch.setattr("tunerange.jobs.remove_drums", boom)
    song_id, original, render = _ready_song_with_audio(queue)
    before = _snapshot(queue.conn, song_id)

    job_id = queue.submit_drumless(song_id)
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "failed")

    assert "weights not found" in db.get_job(queue.conn, job_id)["error"]
    assert _snapshot(queue.conn, song_id) == before
    assert original.exists(), "the song's audio must survive"
    assert render.exists(), "its saved keys must survive"


def test_an_unexpected_error_in_a_drum_removal_still_spares_the_song(queue, monkeypatch):
    """Any exception, not only the expected kind, takes the drumless path."""
    monkeypatch.setattr("tunerange.jobs.remove_drums", lambda original, work_dir: 1 / 0)
    song_id, original, _ = _ready_song_with_audio(queue)
    job_id = queue.submit_drumless(song_id)
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "failed")
    assert db.get_song(queue.conn, song_id)["status"] == "ready"
    assert original.exists()


def test_a_drum_removal_interrupted_by_a_restart_leaves_the_song_ready(queue):
    song_id, original, _ = _ready_song_with_audio(queue)
    job_id = queue.submit_drumless(song_id)
    db.update_job(queue.conn, job_id, status="running", stage="removing drums")

    JobQueue(queue.conn, queue.settings).stop()          # what a restart does
    assert db.get_job(queue.conn, job_id)["status"] == "failed"
    assert db.get_song(queue.conn, song_id)["status"] == "ready"
    assert original.exists()


def test_a_restart_clears_scratch_left_by_an_interrupted_drum_removal(queue):
    leftover = queue.settings.work_dir / "drumless-deadbeef" / "htdemucs"
    leftover.mkdir(parents=True)
    (leftover / "drums.mp3").write_bytes(b"x" * 1024)
    spool = queue.settings.work_dir / "tmpabc123"        # Python's own temp files
    spool.write_bytes(b"an upload in flight")
    JobQueue(queue.conn, queue.settings).stop()
    assert not leftover.parent.exists()
    assert spool.exists(), "only drum-removal scratch is ours to clear"


def test_a_drum_removal_records_the_drumless_version(queue, monkeypatch):
    monkeypatch.setattr("tunerange.jobs.remove_drums", _fake_remove_drums)
    song_id, original, _ = _ready_song_with_audio(queue)
    job_id = queue.submit_drumless(song_id)
    assert db.get_job(queue.conn, job_id)["kind"] == "drumless"
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "done")
    job = db.get_job(queue.conn, job_id)
    assert (job["stage"], job["progress"]) == ("done", 1.0)
    song = db.get_song(queue.conn, song_id)
    assert song["drumless_path"] == str(original.with_name("abc.drumless.mp3"))
    assert Path(song["drumless_path"]).read_bytes() == b"no drums here"
    assert song["status"] == "ready"


def test_a_drum_removal_runs_in_its_own_scratch_directory(queue, monkeypatch):
    seen = {}

    def spy(original, work_dir):
        seen["work_dir"] = Path(work_dir)
        return _fake_remove_drums(original, work_dir)

    monkeypatch.setattr("tunerange.jobs.remove_drums", spy)
    song_id, _, _ = _ready_song_with_audio(queue)
    job_id = queue.submit_drumless(song_id)
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "done")
    assert seen["work_dir"] == queue.settings.work_dir / f"drumless-{job_id}"


def test_a_new_drumless_version_retires_keys_made_from_the_old_one(queue, monkeypatch):
    """Review Focus 5: the file and its row both go."""
    monkeypatch.setattr("tunerange.jobs.remove_drums", _fake_remove_drums)
    song_id, _, _ = _ready_song_with_audio(queue)
    stale = queue.settings.render_dir / str(song_id) / "abc.drumless.+3.mp3"
    stale.write_bytes(b"made from an older version")
    db.cache_drumless_render(queue.conn, song_id, 3, str(stale))

    job_id = queue.submit_drumless(song_id)
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "done")
    assert db.find_drumless_render(queue.conn, song_id, 3) is None
    assert not stale.exists()


def test_a_song_deleted_mid_removal_leaves_no_drumless_file(queue, monkeypatch):
    song_id, _, _ = _ready_song_with_audio(queue)
    seen = {}

    def delete_then_finish(original, work_dir):
        db.delete_song(queue.conn, song_id)             # the owner deletes it meanwhile
        seen["wrote"] = _fake_remove_drums(original, work_dir)
        return seen["wrote"]

    monkeypatch.setattr("tunerange.jobs.remove_drums", delete_then_finish)
    queue.submit_drumless(song_id)
    queue.start()
    assert wait_for(lambda: "wrote" in seen)
    assert wait_for(lambda: not seen["wrote"].exists())


def test_drum_removals_count_against_the_queue_limit(queue):
    queue.settings.max_queue = 1
    song_id, _, _ = _ready_song_with_audio(queue)
    queue.submit_drumless(song_id)
    with pytest.raises(QueueFullError):
        queue.submit_drumless(song_id)


def test_two_public_jobs_run_concurrently_up_to_configured_max(queue, tmp_path, monkeypatch):
    """The first job gets one warm worker; a second request wakes another."""
    from tunerange.theory.chords import ChordSegment, parse_jams

    lock = threading.Lock()
    active = max_active = started = 0
    both_started = threading.Event()
    release = threading.Event()

    def blocking_analyze(_path):
        nonlocal active, max_active, started
        with lock:
            active += 1
            started += 1
            max_active = max(max_active, active)
            if active == 2:
                both_started.set()
        release.wait(5)
        with lock:
            active -= 1
        return [ChordSegment(0.0, 2.0, parse_jams("C:maj"))]

    monkeypatch.setattr("tunerange.jobs.analyze_chords", blocking_analyze)
    queue.start()
    first = make_wav(tmp_path / "a.wav")
    first_id = queue.submit_upload(first.read_bytes(), "a.wav")
    assert wait_for(lambda: started >= 1)
    second = make_wav(tmp_path / "b.wav")
    second_id = queue.submit_upload(second.read_bytes(), "b.wav")
    try:
        assert both_started.wait(3), "second queued job should wake a second worker"
        assert max_active == 2
        release.set()
        assert wait_for(lambda: db.get_job(queue.conn, first_id)["status"] == "done")
        assert wait_for(lambda: db.get_job(queue.conn, second_id)["status"] == "done")
    finally:
        release.set()
