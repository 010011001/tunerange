import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tunerange import db
from tunerange.app import create_app
from tunerange.config import Settings
from tunerange.theory.chords import ChordSegment, parse_jams
from tunerange.theory.notes import parse_key


def make_wav(path, seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


OWNER_KEY = "test-owner-key"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """The owner's client: every request carries the owner key."""
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TUNERANGE_OWNER_KEY", OWNER_KEY)
    s = Settings()
    # ingest binds the settings singleton at import time, so point it here too.
    monkeypatch.setattr("tunerange.ingest.settings", s)
    app = create_app(s)
    with TestClient(app, headers={"X-Owner-Key": OWNER_KEY}) as c:
        yield c


@pytest.fixture()
def ready_song(client):
    """A song with chords and a detected key, without running the model."""
    conn = client.app.state.conn
    song_id = db.create_song(conn, "Test", "upload", "t.mp3")
    db.save_chords(conn, song_id, [
        ChordSegment(0.0, 2.0, parse_jams("C")),
        ChordSegment(2.0, 4.0, parse_jams("G")),
        ChordSegment(4.0, 6.0, parse_jams("A:min")),
        ChordSegment(6.0, 8.0, parse_jams("C:maj/3")),
    ])
    db.set_detected_key(conn, song_id, parse_key("C major"), 0.9)
    db.set_song_status(conn, song_id, "ready")
    return song_id


def test_index_serves_the_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_song_detail_returns_chords_in_the_original_key(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}")
    assert r.status_code == 200
    body = r.json()
    assert body["detected_key"] == "C major"
    assert [e["label"] for e in body["chart"]["entries"]] == ["C", "G", "Am", "C/E"]


def test_transposing_by_target_key(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"target_key": "D major"})
    assert r.status_code == 200
    body = r.json()
    assert body["target_key"] == "D major"
    assert body["semitones"] == 2
    assert [e["label"] for e in body["entries"]] == ["D", "A", "Bm", "D/F#"]


def test_transposing_by_semitones(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"semitones": 2})
    assert r.json()["target_key"] == "D major"


def test_target_key_wins_when_both_are_given(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords",
                   params={"target_key": "D major", "semitones": 7})
    assert r.json()["semitones"] == 2


def test_key_override_changes_the_source_of_every_transposition(client, ready_song):
    assert client.patch(f"/api/songs/{ready_song}",
                        json={"key_override": "A minor"}).status_code == 200
    r = client.get(f"/api/songs/{ready_song}")
    assert r.json()["effective_key"] == "A minor"


def test_clearing_the_key_override_falls_back_to_detected(client, ready_song):
    client.patch(f"/api/songs/{ready_song}", json={"key_override": "A minor"})
    client.patch(f"/api/songs/{ready_song}", json={"key_override": None})
    assert client.get(f"/api/songs/{ready_song}").json()["effective_key"] == "C major"


def test_a_bad_key_override_is_rejected(client, ready_song):
    r = client.patch(f"/api/songs/{ready_song}", json={"key_override": "H major"})
    assert r.status_code == 400


def test_a_bad_target_key_is_rejected(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"target_key": "H major"})
    assert r.status_code == 400


def test_chords_endpoint_warns_at_a_large_shift(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}/chords",
                      params={"semitones": 5}).json()["audio_warning"]
    assert client.get(f"/api/songs/{ready_song}/chords",
                      params={"semitones": 2}).json()["audio_warning"] is None


def test_chart_may_be_transposed_beyond_the_audio_limit(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"semitones": 11})
    assert r.status_code == 200
    assert r.json()["audio_available"] is False


def test_audio_rejects_a_shift_outside_the_range(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}/audio", params={"semitones": 9}).status_code == 400


def test_unknown_song_is_a_404(client):
    assert client.get("/api/songs/99999").status_code == 404
    assert client.get("/api/songs/99999/chords").status_code == 404


def test_unknown_job_is_a_404(client):
    assert client.get("/api/jobs/deadbeef").status_code == 404


def test_upload_of_a_non_audio_file_is_415(client):
    r = client.post("/api/songs", files={"file": ("x.mp3", b"not audio", "audio/mpeg")})
    assert r.status_code == 415


def test_upload_of_an_unsupported_type_is_415(client):
    r = client.post("/api/songs", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 415


def test_oversized_upload_is_413(client):
    client.app.state.settings.max_upload_bytes = 512
    r = client.post("/api/songs", files={"file": ("big.mp3", b"x" * 2048, "audio/mpeg")})
    assert r.status_code == 413


def test_upload_returns_a_job_id_that_can_be_polled(client, tmp_path):
    wav = make_wav(tmp_path / "a.wav")
    r = client.post("/api/songs", files={"file": ("a.wav", wav.read_bytes(), "audio/wav")})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert client.get(f"/api/jobs/{job_id}").status_code == 200


def test_url_submission_returns_a_job_id(client):
    r = client.post("/api/songs/url", json={"url": "https://example.com/x.mp3"})
    assert r.status_code == 202
    assert "job_id" in r.json()


def test_empty_url_is_rejected(client):
    assert client.post("/api/songs/url", json={"url": "  "}).status_code == 400


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:5678/",                    # n8n
    "http://127.0.0.1:8000/",                    # Supabase
    "http://127.0.0.1:11434/api/tags",           # Ollama
    "http://169.254.169.254/latest/meta-data/",  # cloud metadata
    "http://192.168.1.1/",                       # the LAN
    "file:///etc/passwd",
])
def test_a_local_url_is_refused_at_submit_not_queued(client, url):
    """Refuse outright rather than accepting and failing later: a hostile link
    should not even cost a queue slot."""
    r = client.post("/api/songs/url", json={"url": url})
    assert r.status_code in (400, 422), r.status_code
    assert client.get("/api/songs").json()["songs"] == []


def test_queue_full_is_429(client, tmp_path):
    client.app.state.settings.max_queue = 1
    wav = make_wav(tmp_path / "a.wav")
    client.post("/api/songs", files={"file": ("a.wav", wav.read_bytes(), "audio/wav")})
    r = client.post("/api/songs", files={"file": ("b.wav", wav.read_bytes(), "audio/wav")})
    assert r.status_code == 429
    assert "high volume of requests" in r.json()["detail"].lower()
    assert "queue is full" in r.json()["detail"].lower()


def test_queued_jobs_explain_high_volume_and_wait(tmp_path, monkeypatch):
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TUNERANGE_OWNER_KEY", OWNER_KEY)
    s = Settings()
    monkeypatch.setattr("tunerange.ingest.settings", s)
    app = create_app(s)
    client = TestClient(app, headers={"X-Owner-Key": OWNER_KEY})
    try:
        # Without entering the lifespan the durable worker pool stays idle,
        # so the accepted job is observably pending.
        accepted = client.post("/api/songs/url", json={"url": "https://example.com/x.mp3"})
        assert accepted.status_code == 202
        body = accepted.json()
        assert body["status"] == "pending" and body["queued"] is True
        assert "high volume of requests" in body["message"].lower()
        assert "in the queue" in body["message"]
        polled = client.get(f"/api/jobs/{body['job_id']}")
        assert polled.status_code == 200
        assert polled.json()["queued"] is True
        assert polled.json()["message"] == body["message"]
    finally:
        client.close()
        app.state.conn.close()


def test_songs_list_and_delete(client, ready_song):
    assert any(s["id"] == ready_song for s in client.get("/api/songs").json()["songs"])
    assert client.delete(f"/api/songs/{ready_song}").status_code == 200
    assert client.get(f"/api/songs/{ready_song}").status_code == 404


def test_song_with_no_key_still_serves_its_chart(client):
    conn = client.app.state.conn
    song_id = db.create_song(conn, "Keyless", "upload", "k.mp3")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 2.0, parse_jams("C"))])
    db.set_song_status(conn, song_id, "ready")
    r = client.get(f"/api/songs/{song_id}")
    assert r.status_code == 200
    assert r.json()["effective_key"] is None
    assert r.json()["chart"]["note"], "must say why it cannot transpose yet"


def test_audio_for_a_song_with_no_file_is_409(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/audio", params={"semitones": 0})
    assert r.status_code == 409


def test_audio_at_zero_shift_serves_the_original(client, tmp_path):
    conn = client.app.state.conn
    src = make_wav(tmp_path / "orig.wav", 1.0)
    song_id = db.create_song(conn, "Has audio", "upload", "o.wav")
    db.set_song_analysis(conn, song_id, original_path=str(src),
                         analysis_path=str(src), duration_s=1.0)
    r = client.get(f"/api/songs/{song_id}/audio", params={"semitones": 0})
    assert r.status_code == 200
    assert int(r.headers["content-length"]) > 0


def test_audio_render_is_cached_after_the_first_request(client, tmp_path):
    conn = client.app.state.conn
    src = make_wav(tmp_path / "orig.wav", 1.0)
    song_id = db.create_song(conn, "Has audio", "upload", "o.wav")
    db.set_song_analysis(conn, song_id, original_path=str(src),
                         analysis_path=str(src), duration_s=1.0)
    assert db.find_render(conn, song_id, 2) is None
    assert client.get(f"/api/songs/{song_id}/audio", params={"semitones": 2}).status_code == 200
    cached = db.find_render(conn, song_id, 2)
    assert cached is not None
    assert client.get(f"/api/songs/{song_id}/audio", params={"semitones": 2}).status_code == 200
    assert db.find_render(conn, song_id, 2) == cached


def test_no_deprecation_warnings_from_the_app(tmp_path, monkeypatch, recwarn):
    """FastAPI's on_event is deprecated; the app must use lifespan instead."""
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path))
    s = Settings()
    monkeypatch.setattr("tunerange.ingest.settings", s)
    with TestClient(create_app(s)) as c:
        c.get("/")
    deprecations = [w for w in recwarn if issubclass(w.category, DeprecationWarning)
                    and "on_event" in str(w.message)]
    assert not deprecations, [str(w.message) for w in deprecations]


# --- upload bounds (review finding 3) -------------------------------------

def test_oversized_upload_is_rejected_on_content_length_before_reading(client):
    """A multi-GB body must be refused from the header, not materialized first.

    Starlette's multipart parser has no file-size limit of its own and spills
    past 1MB to a real temp file, so reading first is how the disk fills.
    """
    client.app.state.settings.max_upload_bytes = 1024
    r = client.post(
        "/api/songs",
        content=b"x" * 4096,
        headers={"Content-Type": "multipart/form-data; boundary=zz",
                 "Content-Length": str(50 * 1024 * 1024 * 1024)},
    )
    assert r.status_code == 413


def test_upload_spooling_never_touches_tmp(client, tmp_path):
    """Spec section 11: scratch lives on /mnt/external, never on the NVMe."""
    import tempfile
    assert str(tmp_path) in tempfile.gettempdir()


def test_a_body_over_the_cap_is_refused_even_without_content_length(client, tmp_path):
    client.app.state.settings.max_upload_bytes = 2048
    wav = make_wav(tmp_path / "a.wav", 2.0)
    big = wav.read_bytes()
    assert len(big) > 2048
    r = client.post("/api/songs", files={"file": ("a.wav", big, "audio/wav")})
    assert r.status_code == 413


def test_a_refused_upload_leaves_nothing_in_the_upload_dir(client, tmp_path):
    client.app.state.settings.max_upload_bytes = 2048
    wav = make_wav(tmp_path / "a.wav", 2.0)
    client.post("/api/songs", files={"file": ("a.wav", wav.read_bytes(), "audio/wav")})
    leftovers = list(client.app.state.settings.upload_dir.glob("*"))
    assert leftovers == [], leftovers


# --- chord sheets ---------------------------------------------------------

SHEET_TEXT = "C       Am      F       G\nI found a love for me today"


def test_put_and_get_a_sheet(client, ready_song):
    assert client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": SHEET_TEXT}).status_code == 200
    r = client.get(f"/api/songs/{ready_song}/sheet")
    assert r.status_code == 200
    body = r.json()
    assert body["target_key"] == "C major"
    assert body["semitones"] == 0
    labels = [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]]
    assert labels == ["C", "Am", "F", "G"]


def test_sheet_transposes_by_target_key(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{ready_song}/sheet",
                      params={"target_key": "D major"}).json()
    assert body["semitones"] == 2
    labels = [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]]
    assert labels == ["D", "Bm", "G", "A"]


def test_sheet_transposes_by_semitones(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{ready_song}/sheet",
                      params={"semitones": 2}).json()
    assert body["target_key"] == "D major"


def test_sheet_keeps_the_words(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{ready_song}/sheet").json()
    text = "".join(c["text"] for c in body["rows"][0]["chunks"])
    assert text == "I found a love for me today"


def test_putting_a_sheet_twice_replaces_it(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": "G\nhello"})
    body = client.get(f"/api/songs/{ready_song}/sheet").json()
    assert [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]] == ["G"]


def test_delete_a_sheet(client, ready_song):
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    assert client.delete(f"/api/songs/{ready_song}/sheet").status_code == 200
    assert client.get(f"/api/songs/{ready_song}/sheet").status_code == 404


def test_sheet_for_a_song_without_one_is_404(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}/sheet").status_code == 404


def test_empty_sheet_text_is_rejected(client, ready_song):
    assert client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": "   \n  "}).status_code == 400


def test_oversized_sheet_is_rejected(client, ready_song):
    assert client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": "C\n" * 40000}).status_code == 413


def test_song_detail_reports_whether_it_has_a_sheet(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}").json()["has_sheet"] is False
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": SHEET_TEXT})
    assert client.get(f"/api/songs/{ready_song}").json()["has_sheet"] is True


def test_sheet_for_an_unknown_song_is_404(client):
    assert client.get("/api/songs/99999/sheet").status_code == 404
    assert client.put("/api/songs/99999/sheet", json={"text": "C"}).status_code == 404


def test_putting_a_sheet_reports_chords_the_audio_disagrees_with(client, ready_song):
    """Two independent sources agreeing is evidence; where they differ is
    exactly where a human should look."""
    body = client.put(f"/api/songs/{ready_song}/sheet",
                      json={"text": "C   Am   Bb\nwords go here"}).json()
    assert set(body["sheet_only"]) == {"Bb"}
    assert "G" in body["detected_only"]


def test_a_sheet_for_a_keyless_song_renders_untransposed(client):
    conn = client.app.state.conn
    song_id = db.create_song(conn, "Keyless", "upload", "k.mp3")
    db.set_song_status(conn, song_id, "ready")
    client.put(f"/api/songs/{song_id}/sheet", json={"text": SHEET_TEXT})
    body = client.get(f"/api/songs/{song_id}/sheet").json()
    assert body["target_key"] is None
    assert [c["chord"] for c in body["rows"][0]["chunks"] if c["chord"]] == ["C", "Am", "F", "G"]


def test_a_song_can_be_renamed_through_the_api(client, ready_song):
    r = client.patch(f"/api/songs/{ready_song}", json={"title": "  You, Me, and Jesus "})
    assert r.status_code == 200
    assert client.get(f"/api/songs/{ready_song}").json()["title"] == "You, Me, and Jesus"


@pytest.mark.parametrize("title", ["", "   ", "x" * 201])
def test_a_blank_or_huge_title_is_refused(client, ready_song, title):
    assert client.patch(f"/api/songs/{ready_song}", json={"title": title}).status_code == 400
    assert client.get(f"/api/songs/{ready_song}").json()["title"] == "Test"


def test_patching_one_field_leaves_the_others_alone(client, ready_song):
    """key_override=None means "clear it". A rename must not send that by
    omission and wipe a correction someone made."""
    client.patch(f"/api/songs/{ready_song}", json={"key_override": "D major"})
    client.patch(f"/api/songs/{ready_song}", json={"title": "Renamed"})
    client.patch(f"/api/songs/{ready_song}", json={"position": 1})
    body = client.get(f"/api/songs/{ready_song}").json()
    assert body["key_override"] == "D major"
    assert body["title"] == "Renamed"


def test_the_song_list_follows_the_set_order(client):
    conn = client.app.state.conn
    ids = [db.create_song(conn, name, "url", name) for name in ("first", "second", "third")]
    # The order given for the wedding is not the order they were loaded in.
    for position, song_id in enumerate([ids[0], ids[2], ids[1]], start=1):
        assert client.patch(f"/api/songs/{song_id}", json={"position": position}).status_code == 200
    songs = client.get("/api/songs").json()["songs"]
    assert [s["title"] for s in songs] == ["first", "third", "second"]
    assert [s["position"] for s in songs] == [1, 2, 3]


@pytest.mark.parametrize("position", [0, -1, "first"])
def test_a_position_must_be_a_positive_whole_number(client, ready_song, position):
    assert client.patch(f"/api/songs/{ready_song}", json={"position": position}).status_code == 422


def test_a_position_can_be_cleared(client, ready_song):
    client.patch(f"/api/songs/{ready_song}", json={"position": 2})
    assert client.patch(f"/api/songs/{ready_song}", json={"position": None}).status_code == 200
    songs = client.get("/api/songs").json()["songs"]
    assert songs[0]["position"] is None


def test_the_load_cross_check_sees_every_chord(client, ready_song):
    """A second chord on one word used to vanish from the render, and with it
    from the cross-check: a sheet holding C and G reported G as missing."""
    r = client.put(f"/api/songs/{ready_song}/sheet",
                   json={"text": "C   G\nHello from song one"})
    assert r.status_code == 200
    assert r.json()["detected_only"] == ["Am", "C/E"]
    assert r.json()["sheet_only"] == []


def test_the_load_response_counts_the_lines_read_as_chords(client, ready_song):
    text = "C   G\nwords under chords\nAm  F\n\nwords on their own"
    r = client.put(f"/api/songs/{ready_song}/sheet", json={"text": text})
    assert r.json()["chord_lines"] == 2


def test_a_sheet_with_no_chord_lines_says_so(client, ready_song):
    """Spec 11: accepted, renders as plain lyrics, and the load response says
    so - otherwise a sheet that will never change key looks like a success."""
    r = client.put(f"/api/songs/{ready_song}/sheet",
                   json={"text": "just words\nand more words"})
    assert r.status_code == 200
    assert r.json()["chord_lines"] == 0


@pytest.mark.parametrize("method, path", [
    ("PUT", "/api/songs/{song}/sheet"),
    ("PATCH", "/api/songs/{song}"),
    ("POST", "/api/songs/url"),
])
def test_an_oversized_json_body_is_refused_from_its_header(client, ready_song, method, path):
    """Found in the final review: an 80 MB PUT was read into memory (RSS 57 MB
    to 303 MB) before the 64 KB sheet check ran. A JSON body is refused from
    its declared length, like an upload."""
    r = client.request(method, path.format(song=ready_song), content=b'{"text": "C"}',
                       headers={"Content-Type": "application/json",
                                "Content-Length": str(10 * 1024 * 1024)})
    assert r.status_code == 413


def test_a_json_body_with_no_declared_length_is_refused(client, ready_song):
    """Without a length the cap above cannot be checked before reading, so a
    chunked JSON body is refused outright. Browsers always send the length."""
    def chunks():
        yield b'{"text": "C"}'
    r = client.request("PUT", f"/api/songs/{ready_song}/sheet", content=chunks(),
                       headers={"Content-Type": "application/json"})
    assert r.status_code == 411


def test_a_full_size_sheet_still_fits_under_the_json_cap(client, ready_song):
    text = ("C       Am      F       G\n" + "x" * 30 + "\n") * 1100
    assert 60 * 1024 < len(text.encode()) <= 64 * 1024
    assert client.put(f"/api/songs/{ready_song}/sheet", json={"text": text}).status_code == 200


def _import_app_module(tmp_path, statement):
    import os
    import sys
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, TUNERANGE_DATA_DIR=str(tmp_path / "data"), PYTHONPATH=str(src), SINGERIST_AUTH_ENABLED="0")
    subprocess.run([sys.executable, "-c", statement], env=env, check=True, timeout=60)
    return sorted(p.name for p in (tmp_path / "data").rglob("*.db"))


def test_importing_the_app_module_opens_no_database(tmp_path):
    """Found in the final review: `app = create_app()` ran at import, so
    merely importing tunerange.app - as every test file does - opened the
    production database, migrated it and reconciled its running jobs."""
    assert _import_app_module(tmp_path, "import tunerange.app") == []


def test_the_app_is_still_built_when_the_server_asks_for_it(tmp_path):
    """uvicorn loads `tunerange.app:app`, which must still produce the app."""
    found = _import_app_module(
        tmp_path, "import tunerange.app as m; from fastapi import FastAPI; "
                  "assert isinstance(m.app, FastAPI)")
    assert found == ["tunerange.db"]  # explicitly disabled auth in the subprocess



# --- a read-only page: every change needs the owner key ------------------------

WRITES = [
    ("POST", "/api/songs/url", {"json": {"url": "https://example.com/x"}}),
    ("POST", "/api/songs", {"files": {"file": ("a.mp3", b"x" * 64, "audio/mpeg")}}),
    ("PATCH", "/api/songs/{song}", {"json": {"title": "Vandalised"}}),
    ("PUT", "/api/songs/{song}/sheet", {"json": {"text": "C\nvandalised"}}),
    ("DELETE", "/api/songs/{song}/sheet", {}),
    ("DELETE", "/api/songs/{song}", {}),
    ("POST", "/api/songs/{song}/drumless", {}),
    ("DELETE", "/api/songs/{song}/drumless", {}),
]


@pytest.mark.parametrize("method, path, kwargs", WRITES)
@pytest.mark.parametrize("key", [None, "", "wrong-key"])
def test_every_change_needs_the_owner_key(client, ready_song, method, path, kwargs, key):
    """The owner chose a read-only page (2026-10-06): anyone with the link
    can read, change key and listen, but nothing they send changes the set."""
    client.put(f"/api/songs/{ready_song}/sheet", json={"text": "C\nthe real sheet"})
    stranger = TestClient(client.app)
    headers = {} if key is None else {"X-Owner-Key": key}
    r = stranger.request(method, path.format(song=ready_song), headers=headers, **kwargs)
    assert r.status_code == 403
    song = client.get(f"/api/songs/{ready_song}")
    assert song.status_code == 200 and song.json()["title"] == "Test"
    sheet = client.get(f"/api/songs/{ready_song}/sheet").json()
    assert "the real sheet" in str(sheet)
    assert [s["id"] for s in client.get("/api/songs").json()["songs"]] == [ready_song]


def test_the_owner_key_opens_every_change(client, ready_song):
    assert client.patch(f"/api/songs/{ready_song}", json={"title": "Owner"}).status_code == 200
    assert client.get(f"/api/songs/{ready_song}").json()["title"] == "Owner"


def test_with_no_owner_key_configured_nothing_can_change(client, ready_song):
    """No key in the environment must mean locked, not open."""
    client.app.state.settings.owner_key = ""
    r = client.patch(f"/api/songs/{ready_song}", json={"title": "x"},
                     headers={"X-Owner-Key": ""})
    assert r.status_code == 403


@pytest.mark.parametrize("path", [
    "/", "/api/songs", "/api/songs/{song}", "/api/songs/{song}/chords?semitones=2",
])
def test_guest_can_only_read_landing(client, ready_song, path):
    assert TestClient(client.app).get(path.format(song=ready_song)).status_code == (200 if path == "/" else 401)


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_api_is_not_advertised(client, path):
    """/docs listed every write endpoint, with a form to call each one."""
    assert TestClient(client.app).get(path).status_code == 404


# --- drums off (2026-10-14) ---------------------------------------------------

def _fake_remove_drums(original, work_dir):
    """Stands in for Demucs: a real MP3 beside the original."""
    from tunerange.separate import drumless_path_for
    out = drumless_path_for(Path(original))
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=330:duration=1",
                    "-codec:a", "libmp3lame", str(out)], check=True)
    return out


@pytest.fixture()
def song_with_audio(client, monkeypatch):
    """A ready set song with its original on disk, and Demucs faked."""
    monkeypatch.setattr("tunerange.jobs.remove_drums", _fake_remove_drums)
    conn = client.app.state.conn
    original = make_wav(client.app.state.settings.upload_dir / "abc.wav", 1.0)
    song_id = db.create_song(conn, "Walk With You — Michael Bethany", "url", "u")
    db.set_song_analysis(conn, song_id, original_path=str(original),
                         analysis_path=str(original), duration_s=1.0)
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("G"))])
    db.set_detected_key(conn, song_id, parse_key("G major"), 0.9)
    db.set_song_status(conn, song_id, "ready")
    return song_id


def _wait_for_job(client, job_id, timeout=30.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish")


@pytest.fixture()
def drumless_song(client, song_with_audio):
    r = client.post(f"/api/songs/{song_with_audio}/drumless")
    assert r.status_code == 202, r.text
    assert _wait_for_job(client, r.json()["job_id"])["status"] == "done"
    return song_with_audio


def test_a_song_says_whether_it_has_a_drumless_version(client, song_with_audio):
    assert client.get(f"/api/songs/{song_with_audio}").json()["drumless"] is False


def test_removing_drums_is_queued_and_polled_like_any_job(client, song_with_audio):
    r = client.post(f"/api/songs/{song_with_audio}/drumless")
    assert r.status_code == 202
    job = _wait_for_job(client, r.json()["job_id"])
    assert (job["status"], job["stage"]) == ("done", "done")
    assert client.get(f"/api/songs/{song_with_audio}").json()["drumless"] is True


def test_asking_again_once_prepared_does_nothing(client, drumless_song):
    r = client.post(f"/api/songs/{drumless_song}/drumless")
    assert r.status_code == 200
    assert r.json() == {"drumless": True}


def test_asking_while_a_removal_is_queued_is_refused(client, song_with_audio):
    db.create_job(client.app.state.conn, song_with_audio, kind="drumless")   # queued
    assert client.post(f"/api/songs/{song_with_audio}/drumless").status_code == 409
    assert client.delete(f"/api/songs/{song_with_audio}/drumless").status_code == 409


def test_a_song_with_no_audio_cannot_have_its_drums_removed(client, ready_song):
    assert client.post(f"/api/songs/{ready_song}/drumless").status_code == 409


def test_a_song_that_is_not_ready_cannot_have_its_drums_removed(client, song_with_audio):
    db.set_song_status(client.app.state.conn, song_with_audio, "running")
    assert client.post(f"/api/songs/{song_with_audio}/drumless").status_code == 409


def test_a_song_whose_audio_file_is_gone_cannot_have_its_drums_removed(client, song_with_audio):
    Path(db.get_song(client.app.state.conn, song_with_audio)["original_path"]).unlink()
    assert client.post(f"/api/songs/{song_with_audio}/drumless").status_code == 409


def test_removing_drums_from_an_unknown_song_is_404(client):
    assert client.post("/api/songs/99999/drumless").status_code == 404
    assert client.delete("/api/songs/99999/drumless").status_code == 404


def test_a_full_queue_refuses_a_drum_removal(client, song_with_audio):
    client.app.state.settings.max_queue = 1
    db.create_job(client.app.state.conn, song_with_audio)      # an analysis, queued
    assert client.post(f"/api/songs/{song_with_audio}/drumless").status_code == 429


def test_drums_off_before_it_is_prepared_is_409(client, song_with_audio):
    r = client.get(f"/api/songs/{song_with_audio}/audio",
                   params={"semitones": 0, "drums": "off"})
    assert r.status_code == 409
    assert r.json()["detail"] == "No drumless version of this song yet."


@pytest.mark.parametrize("value", ["no", "OFF", "0", ""])
def test_drums_must_be_on_or_off(client, drumless_song, value):
    r = client.get(f"/api/songs/{drumless_song}/audio",
                   params={"semitones": 0, "drums": value})
    assert r.status_code == 400


def test_drums_on_and_omitted_serve_the_original_exactly_as_before(client, drumless_song):
    original = Path(db.get_song(client.app.state.conn, drumless_song)["original_path"])
    for params in ({"semitones": 0}, {"semitones": 0, "drums": "on"}):
        r = client.get(f"/api/songs/{drumless_song}/audio", params=params)
        assert r.status_code == 200
        assert r.content == original.read_bytes()


def test_drums_off_in_the_original_key_serves_the_drumless_file(client, drumless_song):
    path = Path(db.get_song(client.app.state.conn, drumless_song)["drumless_path"])
    r = client.get(f"/api/songs/{drumless_song}/audio",
                   params={"semitones": 0, "drums": "off"})
    assert r.status_code == 200
    assert r.content == path.read_bytes()


def test_drums_off_in_another_key_is_made_once_then_kept(client, drumless_song):
    conn = client.app.state.conn
    assert db.find_drumless_render(conn, drumless_song, 2) is None
    first = client.get(f"/api/songs/{drumless_song}/audio",
                       params={"semitones": 2, "drums": "off"})
    assert first.status_code == 200
    cached = db.find_drumless_render(conn, drumless_song, 2)
    assert cached and Path(cached).name == "abc.drumless.+2.mp3"
    second = client.get(f"/api/songs/{drumless_song}/audio",
                        params={"semitones": 2, "drums": "off"})
    assert second.content == first.content
    assert db.find_render(conn, drumless_song, 2) is None, "the full mix's keys are separate"


def test_the_full_mix_in_a_key_is_unaffected_by_a_drumless_one(client, drumless_song):
    conn = client.app.state.conn
    client.get(f"/api/songs/{drumless_song}/audio", params={"semitones": 2, "drums": "off"})
    assert client.get(f"/api/songs/{drumless_song}/audio",
                      params={"semitones": 2}).status_code == 200
    assert Path(db.find_render(conn, drumless_song, 2)).name == "abc.+2.mp3"


def test_guest_cannot_access_drumless_audio(client, ready_song):
    r = TestClient(client.app).get(f"/api/songs/{ready_song}/audio",
                                   params={"semitones": 0, "drums": "off"})
    assert r.status_code == 401


def test_a_drumless_version_whose_file_is_gone_does_not_count(client, drumless_song):
    Path(db.get_song(client.app.state.conn, drumless_song)["drumless_path"]).unlink()
    assert client.get(f"/api/songs/{drumless_song}").json()["drumless"] is False
    assert client.get(f"/api/songs/{drumless_song}/audio",
                      params={"semitones": 0, "drums": "off"}).status_code == 409


def test_taking_a_drumless_version_down(client, drumless_song):
    conn = client.app.state.conn
    client.get(f"/api/songs/{drumless_song}/audio", params={"semitones": 2, "drums": "off"})
    client.get(f"/api/songs/{drumless_song}/audio", params={"semitones": 2})
    song = db.get_song(conn, drumless_song)
    drumless = Path(song["drumless_path"])
    drumless_key = Path(db.find_drumless_render(conn, drumless_song, 2))
    full_key = Path(db.find_render(conn, drumless_song, 2))

    r = client.delete(f"/api/songs/{drumless_song}/drumless")
    assert r.status_code == 200 and r.json() == {"drumless": False}
    assert not drumless.exists() and not drumless_key.exists()
    assert client.get(f"/api/songs/{drumless_song}").json()["drumless"] is False
    assert Path(song["original_path"]).exists() and full_key.exists(), (
        "the full mix is untouched")
    assert client.get(f"/api/songs/{drumless_song}/audio",
                      params={"semitones": 2, "drums": "off"}).status_code == 409


def test_taking_down_what_is_not_there_does_nothing(client, song_with_audio):
    r = client.delete(f"/api/songs/{song_with_audio}/drumless")
    assert r.status_code == 200 and r.json() == {"drumless": False}


def test_a_taken_down_version_can_be_made_again(client, drumless_song):
    client.delete(f"/api/songs/{drumless_song}/drumless")
    r = client.post(f"/api/songs/{drumless_song}/drumless")
    assert r.status_code == 202
    assert _wait_for_job(client, r.json()["job_id"])["status"] == "done"
    assert client.get(f"/api/songs/{drumless_song}").json()["drumless"] is True


def test_deleting_a_song_deletes_its_drumless_version(client, drumless_song):
    drumless = Path(db.get_song(client.app.state.conn, drumless_song)["drumless_path"])
    assert client.delete(f"/api/songs/{drumless_song}").status_code == 200
    assert not drumless.exists()


def test_a_failed_drum_removal_leaves_the_song_playable(client, song_with_audio, monkeypatch):
    from tunerange.separate import SeparationError

    def boom(original, work_dir):
        raise SeparationError("Removing the drums failed: weights not found")

    monkeypatch.setattr("tunerange.jobs.remove_drums", boom)
    r = client.post(f"/api/songs/{song_with_audio}/drumless")
    job = _wait_for_job(client, r.json()["job_id"])
    assert job["status"] == "failed" and "weights not found" in job["error"]
    song = client.get(f"/api/songs/{song_with_audio}").json()
    assert song["status"] == "ready" and song["drumless"] is False
    assert client.get(f"/api/songs/{song_with_audio}/audio",
                      params={"semitones": 0}).status_code == 200


def test_instrumental_audio_is_separate_for_each_mix_and_key(client, drumless_song):
    base = f"/api/songs/{drumless_song}"
    audio = base + "/audio"
    assert not client.get(base).json()["instrumental"]
    assert client.get(audio + "?vocals=off").status_code == 409
    assert client.get(audio + "?vocals=no").status_code == 400

    directory = client.app.state.settings.render_dir / str(drumless_song)
    directory.mkdir(exist_ok=True)
    for name, freq in (("instrumental", 330), ("instrumental.drumless", 220)):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"sine=frequency={freq}:duration=1", str(directory / f"{name}.mp3")],
                       check=True)
    assert client.get(base).json()["instrumental"]
    mixes = set()
    for drums in ("on", "off"):
        for semitones in (0, 2):
            url = f"{audio}?vocals=off&drums={drums}&semitones={semitones}"
            response = client.get(url)
            assert response.status_code == 200
            assert response.content != client.get(f"{audio}?semitones={semitones}").content
            assert client.get(url, headers={"Range": "bytes=0-63"}).content == response.content[:64]
            mixes.add(response.content)
    assert len(mixes) == 4
    assert client.delete(base).status_code == 200
    assert not directory.exists()
