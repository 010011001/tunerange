import pytest

from weddingsong import db
from weddingsong.theory.chords import ChordSegment, parse_jams
from weddingsong.theory.notes import parse_key


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.init_schema(c)
    yield c
    c.close()


def test_create_and_get_song(conn):
    song_id = db.create_song(conn, "Test Song", "upload", "test.mp3")
    row = db.get_song(conn, song_id)
    assert row["title"] == "Test Song"
    assert row["status"] == "pending"


def test_chords_round_trip_including_slash_and_no_chord(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    segments = [
        ChordSegment(0.0, 2.0, parse_jams("C:maj")),
        ChordSegment(2.0, 4.5, parse_jams("C:maj/3")),
        ChordSegment(4.5, 5.0, parse_jams("N")),
        ChordSegment(5.0, 7.0, parse_jams("A:min7")),
    ]
    db.save_chords(conn, song_id, segments)
    assert db.load_chords(conn, song_id) == segments


def test_saving_chords_twice_replaces_rather_than_appends(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("C"))])
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("G"))])
    assert db.load_chords(conn, song_id) == [ChordSegment(0.0, 1.0, parse_jams("G"))]


def test_key_override_beats_detected_key(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.set_detected_key(conn, song_id, parse_key("C major"), 0.8)
    assert db.effective_key(conn, song_id) == parse_key("C major")
    db.set_key_override(conn, song_id, parse_key("A minor"))
    assert db.effective_key(conn, song_id) == parse_key("A minor")


def test_effective_key_is_none_when_nothing_is_set(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    assert db.effective_key(conn, song_id) is None


def test_job_lifecycle(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    job_id = db.create_job(conn, song_id)
    assert db.get_job(conn, job_id)["status"] == "pending"
    db.update_job(conn, job_id, status="running", stage="finding chords", progress=0.5)
    row = db.get_job(conn, job_id)
    assert (row["status"], row["stage"], row["progress"]) == ("running", "finding chords", 0.5)


def test_pending_job_count_counts_pending_and_running(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    a = db.create_job(conn, song_id)
    db.create_job(conn, song_id)
    assert db.pending_job_count(conn) == 2
    db.update_job(conn, a, status="done")
    assert db.pending_job_count(conn) == 1


def test_reconcile_orphaned_jobs_fails_rows_left_running(conn):
    # Review Focus #5: a kill mid-analysis must not leave a job running forever.
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    job_id = db.create_job(conn, song_id)
    db.update_job(conn, job_id, status="running", stage="finding chords")
    assert db.reconcile_orphaned_jobs(conn) == 1
    row = db.get_job(conn, job_id)
    assert row["status"] == "failed"
    assert "interrupted" in row["error"].lower()
    assert db.pending_job_count(conn) == 0


def test_render_cache(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    assert db.find_render(conn, song_id, 2) is None
    db.cache_render(conn, song_id, 2, "/tmp/x.mp3")
    assert db.find_render(conn, song_id, 2) == "/tmp/x.mp3"
    assert db.find_render(conn, song_id, 3) is None


def test_render_cache_is_idempotent(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.cache_render(conn, song_id, 2, "/a.mp3")
    db.cache_render(conn, song_id, 2, "/b.mp3")
    assert db.find_render(conn, song_id, 2) == "/b.mp3"


def test_delete_song_removes_chords_jobs_and_renders(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("C"))])
    db.create_job(conn, song_id)
    db.cache_render(conn, song_id, 2, "/a.mp3")
    db.delete_song(conn, song_id)
    assert db.get_song(conn, song_id) is None
    assert db.load_chords(conn, song_id) == []
    assert db.find_render(conn, song_id, 2) is None


def test_update_job_rejects_unknown_fields(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    job_id = db.create_job(conn, song_id)
    with pytest.raises(ValueError):
        db.update_job(conn, job_id, status="running", bogus_column="x")


def test_set_song_status(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.set_song_status(conn, song_id, "ready")
    assert db.get_song(conn, song_id)["status"] == "ready"


def test_set_song_analysis_records_paths_and_duration(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.set_song_analysis(conn, song_id, original_path="/a.mp3",
                         analysis_path="/a.wav", duration_s=123.5)
    row = db.get_song(conn, song_id)
    assert row["original_path"] == "/a.mp3"
    assert row["analysis_path"] == "/a.wav"
    assert row["duration_s"] == pytest.approx(123.5)


def test_reconcile_also_fails_the_song_not_just_the_job(conn):
    """_process sets BOTH job and song to 'running'. Reconciling only the job
    leaves every interrupted song reported as 'running' forever."""
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    job_id = db.create_job(conn, song_id)
    db.update_job(conn, job_id, status="running", stage="finding chords")
    db.set_song_status(conn, song_id, "running")

    db.reconcile_orphaned_jobs(conn)

    assert db.get_job(conn, job_id)["status"] == "failed"
    assert db.get_song(conn, song_id)["status"] == "failed"


def test_save_chords_is_atomic_against_concurrent_writers(conn):
    """save_chords is DELETE + INSERT + commit on a connection the HTTP
    handlers share. Another thread committing mid-way would publish the
    DELETE on its own, and a reader would see a song with no chords at all.
    """
    import threading

    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    chords = [ChordSegment(i * 1.0, i + 1.0, parse_jams("C")) for i in range(40)]
    db.save_chords(conn, song_id, chords)

    other = db.create_song(conn, "other", "upload", "o.mp3")
    empties, stop = [], threading.Event()

    def rewrite():
        for _ in range(25):
            db.save_chords(conn, song_id, chords)
        stop.set()

    def meddle():
        while not stop.is_set():
            db.set_key_override(conn, other, parse_key("D major"))
            db.cache_render(conn, other, 2, "/x.mp3")

    def observe():
        while not stop.is_set():
            if len(db.load_chords(conn, song_id)) == 0:
                empties.append(1)

    threads = [threading.Thread(target=f) for f in (rewrite, meddle, observe)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not empties, f"a reader saw the song with zero chords {len(empties)} times"


def test_reconcile_leaves_finished_songs_alone(conn):
    done = db.create_song(conn, "done", "upload", "a.mp3")
    db.set_song_status(conn, done, "ready")
    db.reconcile_orphaned_jobs(conn)
    assert db.get_song(conn, done)["status"] == "ready"


# --- chord sheets ---------------------------------------------------------

def test_sheet_round_trip(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    assert db.get_sheet(conn, song_id) is None
    db.save_sheet(conn, song_id, "C   Am\nI found a love")
    assert db.get_sheet(conn, song_id) == "C   Am\nI found a love"


def test_saving_a_sheet_twice_replaces_it(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_sheet(conn, song_id, "first")
    db.save_sheet(conn, song_id, "second")
    assert db.get_sheet(conn, song_id) == "second"


def test_delete_sheet(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_sheet(conn, song_id, "C")
    db.delete_sheet(conn, song_id)
    assert db.get_sheet(conn, song_id) is None


def test_deleting_a_song_removes_its_sheet(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_sheet(conn, song_id, "C")
    db.delete_song(conn, song_id)
    assert db.get_sheet(conn, song_id) is None


def test_songs_list_in_set_order_then_newest_first(conn):
    a = db.create_song(conn, "A", "url", "a")
    b = db.create_song(conn, "B", "url", "b")
    c = db.create_song(conn, "C", "url", "c")
    d = db.create_song(conn, "D", "url", "d")
    db.set_song_position(conn, c, 1)
    db.set_song_position(conn, a, 2)
    assert [r["id"] for r in db.list_songs(conn)] == [c, a, d, b]


def test_clearing_a_position_drops_the_song_out_of_the_set_order(conn):
    a = db.create_song(conn, "A", "url", "a")
    b = db.create_song(conn, "B", "url", "b")
    db.set_song_position(conn, a, 1)
    db.set_song_position(conn, a, None)
    assert [r["id"] for r in db.list_songs(conn)] == [b, a]


def test_a_song_can_be_renamed(conn):
    song_id = db.create_song(conn, "You_ Me_ and Jesus", "url", "x")
    db.set_song_title(conn, song_id, "You, Me, and Jesus")
    assert db.get_song(conn, song_id)["title"] == "You, Me, and Jesus"


def test_an_existing_database_gains_the_position_column(tmp_path):
    """The live database was created before positions existed; init_schema
    must add the column without touching the songs already in it."""
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE songs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            source_kind TEXT NOT NULL, source_ref TEXT, original_path TEXT,
            analysis_path TEXT, duration_s REAL, detected_key TEXT,
            key_confidence REAL, key_override TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT (datetime('now')));
        INSERT INTO songs (title, source_kind) VALUES ('Old song', 'url');
    """)
    old.commit()
    old.close()

    c = db.connect(path)
    db.init_schema(c)
    db.init_schema(c)                      # and it is safe to run twice
    rows = db.list_songs(c)
    assert [r["title"] for r in rows] == ["Old song"]
    assert rows[0]["position"] is None
    c.close()
