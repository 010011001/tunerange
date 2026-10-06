import subprocess
import time
from pathlib import Path

import pytest

from weddingsong import db
from weddingsong.config import Settings
from weddingsong.jobs import JobQueue, QueueFullError


def make_wav(path, seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    s = Settings()
    s.ensure_dirs()
    # ingest reads the module-level settings singleton, so point it here too.
    monkeypatch.setattr("weddingsong.ingest.settings", s)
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
    from weddingsong.ingest import IngestError
    with pytest.raises(IngestError):
        queue.submit_upload(b"not audio at all", "x.mp3")


def test_an_unsupported_extension_is_rejected_at_submit_time(queue):
    from weddingsong.ingest import IngestError
    with pytest.raises(IngestError):
        queue.submit_upload(b"data", "song.txt")


def test_a_failing_stage_fails_the_job_with_a_reason(queue, tmp_path, monkeypatch):
    from weddingsong.analyze import AnalysisError

    def boom(_path):
        raise AnalysisError("model exploded")

    monkeypatch.setattr("weddingsong.jobs.analyze_chords", boom)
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
    from weddingsong.analyze import AnalysisError
    from weddingsong.theory.chords import ChordSegment, parse_jams

    calls = {"n": 0}

    def flaky(_path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AnalysisError("first one fails")
        return [ChordSegment(0.0, 2.0, parse_jams("C:maj")),
                ChordSegment(2.0, 4.0, parse_jams("G:maj"))]

    monkeypatch.setattr("weddingsong.jobs.analyze_chords", flaky)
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
    from weddingsong.theory.chords import ChordSegment, parse_jams

    monkeypatch.setattr(
        "weddingsong.jobs.analyze_chords",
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
    from weddingsong.analyze import AnalysisError

    monkeypatch.setattr(
        "weddingsong.jobs.analyze_chords",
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
