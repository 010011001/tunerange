"""Lyrics lookup, cleaned metadata, provenance, URL import and force-sync."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from tunerange import alignment, db, ingest
from tunerange import lyrics as lyrics_mod
from tunerange.app import create_app, _reconcile_song_metadata
from tunerange.auth import AuthConfig, ORIGIN
from tunerange.config import Settings
from tunerange.private_pipeline import MAX_PENDING
from tunerange.storage import digest_file
from tunerange.theory.chords import ChordSegment, parse_jams
from tunerange.theory.notes import parse_key

A = str(uuid4())
B = str(uuid4())


class MemoryStore:
    def __init__(self):
        self.objects = {}

    def put(self, key, path, content_type):
        data = path.read_bytes()
        self.objects[key] = data
        return len(data), digest_file(path)

    def get_url(self, key, expires):
        assert key in self.objects and expires > time.time()
        return "https://storage.example.invalid/private-signed"

    def download(self, key, path, expected_bytes, expected_digest):
        data = self.objects[key]
        assert len(data) == expected_bytes and digest_file_bytes(data) == expected_digest
        path.write_bytes(data)

    def delete(self, key):
        self.objects.pop(key, None)


def digest_file_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def signed_client(app, uid=A):
    client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    client.get("/auth/google")
    with patch("tunerange.auth.exchange_google", return_value=uid):
        assert client.get("/auth/callback?code=fixture").status_code == 303
    return client


def fake_httpx(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setattr("tunerange.ingest._resolve_public", lambda host: None)
    app = create_app(
        Settings(data_dir=tmp_path),
        AuthConfig(True, "https://test.supabase.co", "sb_publishable_test"),
        private_enabled=True,
        r2_store=MemoryStore(),
    )
    client = signed_client(app)
    yield app, client, app.state.private_pipeline
    app.state.conn.close()


def private_song(pipeline, tmp_path, *, filename="Victory Worship - When I Say Your Name (Acoustic).mp3", duration=210):
    task, _ = pipeline.reserve_import(A, str(uuid4()), filename, 4)
    path = tmp_path / f"fixture-{task['id']}.bin"
    path.write_bytes(b"inert audio fixture")
    pipeline._store_media(task, path, "mp3", None, int(time.time()) + 3600)
    with pipeline.conn:
        pipeline.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?", (task["id"],))
        pipeline.conn.execute(
            "UPDATE songs SET status='ready',duration_s=? WHERE id=?",
            (duration, task["song_id"]),
        )
    song_row = task["song_id"]
    db.set_detected_key(
        pipeline.conn, song_row,
        [ChordSegment(0, 1.5, parse_jams("C")),
         ChordSegment(1.5, 5.5, parse_jams("G")),
         ChordSegment(5.5, 8, parse_jams("F"))] and parse_key("C major"), .9,
    )
    db.save_chords(pipeline.conn, song_row, [
        ChordSegment(0, 1.5, parse_jams("C")),
        ChordSegment(1.5, 5.5, parse_jams("G")),
        ChordSegment(5.5, 8, parse_jams("F")),
    ])
    public = pipeline.task_view(A, task["id"])["song_id"]
    return task, song_row, public


def resolved_fixture(text="Found words here\nSecond line words", source="lrclib",
                     source_id="456", title="When I Say Your Name",
                     artist="Victory Worship", swapped=True):
    return lyrics_mod.Resolved(
        candidate=lyrics_mod.Candidate(
            source=source, source_id=source_id,
            title="When I Say Your Name (Acoustic)", artist="Victory Worship",
            text=text, duration_s=210.0,
        ),
        query_title=title, query_artist=artist, swapped=swapped,
        title_ratio=1.0, artist_ratio=1.0,
    )


def fixture_alignment(text="Alpha beta\n\nGamma delta"):
    return alignment.validate_timings(text, [
        {"word": w, "start": t, "end": t + .4, "probability": .88}
        for w, t in zip(text.split(), [1, 2, 5, 6])
    ], 8)


# --- metadata cleanup -----------------------------------------------------

def test_clean_search_metadata_keeps_display_qualifiers_for_matching():
    assert ingest.clean_title("When I Say Your Name (Acoustic)") == "When I Say Your Name"
    assert ingest.clean_title("Tribes (Official Music Video)") == "Tribes"
    assert ingest.clean_title("Song - Live at Wembley") == "Song"
    assert ingest.clean_title("Song (Remastered 2011)") == "Song"
    assert ingest.clean_title("Song feat. Guest") == "Song"
    assert ingest.clean_title("Song (with Guest)") == "Song"
    assert ingest.clean_title("Song - Live - Remastered") == "Song"
    assert ingest.display_artist("Artist - Topic") == "Artist"
    assert ingest.display_artist("ArtistVEVO") == "Artist"
    assert ingest.display_artist("Artist - Official Artist Channel") == "Artist"
    assert ingest.clean_artist("Artist feat. Guest") == "Artist"

    assert ingest.parse_artist_title(
        "When I Say Your Name (Acoustic) - Victory Worship"
    ) == ("Victory Worship", "When I Say Your Name (Acoustic)")
    assert ingest.parse_artist_title(
        "Victory Worship - Tribes (Official Music Video)"
    ) == ("Victory Worship", "Tribes")
    assert ingest.parse_artist_title("Song - Live") == ("", "Song")
    assert ingest.parse_artist_title("Song — Artist") == ("Artist", "Song")
    assert ingest.parse_artist_title(
        "Title - Artist", known_artist="Artist"
    ) == ("Artist", "Title")
    assert ingest.parse_artist_title(
        "ULTI AGAD - Grizzy Bub (Official Lyric Video)", known_artist="Grizzy Bub"
    ) == ("Grizzy Bub", "ULTI AGAD")


def test_metadata_reconciliation_swaps_orientation_and_preserves_qualifiers():
    song = {"artist": "Victory Worship - Topic", "track": "When I Say Your Name (Acoustic)"}
    resolved = resolved_fixture(swapped=False)
    # Already in the right orientation: remove channel noise, keep qualifier.
    assert _reconcile_song_metadata(song, resolved) == (
        "Victory Worship", "When I Say Your Name (Acoustic)"
    )
    swapped = {"artist": "When I Say Your Name (Acoustic)", "track": "Victory Worship"}
    assert _reconcile_song_metadata(swapped, resolved) == (
        "Victory Worship", "When I Say Your Name (Acoustic)"
    )
    missing = {"artist": "", "track": "Victory Worship"}
    assert _reconcile_song_metadata(missing, resolved) == (
        "Victory Worship", "When I Say Your Name"
    )
    wrong_title = {"artist": "Victory Worship - Topic", "track": "Someone Else"}
    assert _reconcile_song_metadata(wrong_title, resolved) == (
        "Victory Worship", "When I Say Your Name"
    )
    kept_title = {"artist": "Wrong Artist", "track": "When I Say Your Name (Acoustic)"}
    assert _reconcile_song_metadata(kept_title, resolved) == (
        "Victory Worship", "When I Say Your Name (Acoustic)"
    )


def test_youtube_url_validation_accepts_single_video_forms(monkeypatch):
    monkeypatch.setattr(ingest, "_resolve_public", lambda host: None)
    assert ingest.check_youtube_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert ingest.check_youtube_url("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert ingest.check_youtube_url("https://m.youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert ingest.check_youtube_url(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ"
    ) == "dQw4w9WgXcQ"
    assert ingest.check_youtube_url(
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=LM"
    ) == "dQw4w9WgXcQ"
    for bad in (
        "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/playlist?list=abc",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch?list=abc",
        "https://user:pass@www.youtube.com/watch?v=dQw4w9WgXcQ",
    ):
        with pytest.raises(ingest.IngestError) as exc:
            ingest.check_youtube_url(bad)
        assert exc.value.status_code == 400


# --- provider adapters ----------------------------------------------------

def test_provider_cleanup_strips_timestamps_headers_entities_and_annotations():
    raw = (
        "[ar:Artist]\n[ti:Song]\n[00:01.00]Song - Artist\n"
        "[00:02.00]<00:02.00>Hello <b>world</b><br>Second &amp; line\n"
        "Written by Someone\n"
    )
    cleaned = lyrics_mod.clean_provider_text(raw, "Song", "Artist")
    assert cleaned == "Hello world\nSecond & line"
    assert "[00:" not in cleaned and "<b>" not in cleaned
    assert lyrics_mod.valid_text(cleaned)
    assert lyrics_mod.valid_text("Two words")
    assert not lyrics_mod.valid_text("Only")
    assert not lyrics_mod.valid_text("bad\0text words")


def test_lrclib_ranking_uses_cleaned_metadata_and_duration_not_hard_cutoff():
    seen = []

    def handler(request: httpx.Request):
        if request.url.path == "/api/v2/search":
            seen.append(dict(request.url.params))
            return httpx.Response(200, json=[
                {"id": 1, "trackName": "Wrong Song", "artistName": "Victory Worship",
                 "duration": 210, "hasPlainLyrics": True},
                {"id": 2, "trackName": "When I Say Your Name (Live)",
                 "artistName": "Victory Worship", "duration": 230, "hasPlainLyrics": True},
                {"id": 3, "trackName": "When I Say Your Name",
                 "artistName": "Victory Worship - Topic", "duration": 201,
                 "hasPlainLyrics": True},
                {"id": 4, "trackName": "When I Say Your Name",
                 "artistName": "Victory Worship", "duration": 230,
                 "hasPlainLyrics": True},
            ])
        if request.url.path == "/api/get/4":
            return httpx.Response(200, json={
                "id": 4, "trackName": "When I Say Your Name",
                "artistName": "Victory Worship", "duration": 230,
                "plainLyrics": "[00:01.00]Cleaned <b>words</b> here\nSecond line",
            })
        if request.url.path == "/api/get/3":
            return httpx.Response(200, json={
                "id": 3, "trackName": "When I Say Your Name",
                "artistName": "Victory Worship", "duration": 201,
                "plainLyrics": "Closer duration words\nSecond line",
            })
        return httpx.Response(404)

    client = fake_httpx(handler)
    result = lyrics_mod.find_lyrics(
        "When I Say Your Name (Acoustic) - Victory Worship",
        "Victory Worship", "When I Say Your Name", 230, client=client,
    )
    assert result is not None
    assert result.candidate.source == "lrclib"
    assert result.candidate.source_id == "4"
    assert result.query_title == "When I Say Your Name"
    assert result.query_artist == "Victory Worship"
    assert result.candidate.text == "Cleaned words here\nSecond line"
    # The provider was asked with the cleaned base title and artist.
    assert {"track_name": "When I Say Your Name", "artist_name": "Victory Worship"} in seen


def test_find_lyrics_title_only_metadata_uses_lrclib_and_adopts_artist():
    seen = []

    def handler(request: httpx.Request):
        if request.url.path == "/api/v2/search":
            seen.append(dict(request.url.params))
            return httpx.Response(200, json=[{
                "id": 11146304,
                "trackName": "See A Victory | Live | Elevation Worship",
                "artistName": "Elevation Worship",
                "duration": 363.0,
                "hasPlainLyrics": True,
            }])
        if request.url.path == "/api/get/11146304":
            return httpx.Response(200, json={
                "id": 11146304,
                "trackName": "See A Victory | Live | Elevation Worship",
                "artistName": "Elevation Worship",
                "duration": 363.0,
                "plainLyrics": "The weapon may be formed\nBut it won't prosper",
            })
        return httpx.Response(404)

    result = lyrics_mod.find_lyrics(
        "See A Victory Live Elevation Worship",
        "",
        "See A Victory Live Elevation Worship",
        363.25,
        client=fake_httpx(handler),
    )
    assert result is not None
    assert result.candidate.source == "lrclib"
    assert result.candidate.source_id == "11146304"
    assert result.query_artist == "Elevation Worship"
    assert seen == [{"track_name": "See A Victory Live Elevation Worship"}]


def test_find_lyrics_resolves_swapped_title_artist_orientation():
    seen = []

    def handler(request: httpx.Request):
        if request.url.path == "/api/v2/search":
            params = dict(request.url.params)
            seen.append((params.get("track_name"), params.get("artist_name")))
            if (params.get("track_name"), params.get("artist_name")) == (
                "When I Say Your Name", "Victory Worship"
            ):
                return httpx.Response(200, json=[{
                    "id": 10, "trackName": "When I Say Your Name",
                    "artistName": "Victory Worship", "duration": 210,
                    "hasPlainLyrics": True,
                }])
            return httpx.Response(200, json=[])
        if request.url.path == "/api/get/10":
            return httpx.Response(200, json={
                "id": 10, "trackName": "When I Say Your Name",
                "artistName": "Victory Worship", "duration": 210,
                "plainLyrics": "Orientation resolved words\nSecond line",
            })
        return httpx.Response(404)

    # Stored metadata came from a filename guessed in the wrong order.
    result = lyrics_mod.find_lyrics(
        "When I Say Your Name - Victory Worship",
        "When I Say Your Name", "Victory Worship", 210,
        client=fake_httpx(handler),
    )
    assert result is not None and result.swapped is True
    assert result.query_title == "When I Say Your Name"
    assert result.query_artist == "Victory Worship"
    assert ("When I Say Your Name", "Victory Worship") in seen


def test_lyrics_ovh_fallback_is_used_when_lrclib_has_no_match():
    def handler(request: httpx.Request):
        if request.url.path == "/api/v2/search":
            return httpx.Response(404)
        if request.url.path == "/v1/Victory Worship/When I Say Your Name":
            return httpx.Response(200, json={
                "lyrics": "When I Say Your Name - Victory Worship\nLine one<br>Line two &amp; more"
            })
        return httpx.Response(404)

    result = lyrics_mod.find_lyrics(
        "When I Say Your Name", "Victory Worship", "When I Say Your Name", 210,
        client=fake_httpx(handler),
    )
    assert result is not None
    assert result.candidate.source == "lyrics.ovh"
    assert result.candidate.source_id == "Victory Worship - When I Say Your Name"
    assert result.candidate.text == "Line one\nLine two & more"


def test_find_lyrics_rejects_mismatched_title_artist_and_instrumental():
    def handler(request: httpx.Request):
        if request.url.path == "/api/v2/search":
            return httpx.Response(200, json=[
                {"id": 20, "trackName": "Another Song", "artistName": "Victory Worship",
                 "duration": 210, "hasPlainLyrics": True},
                {"id": 21, "trackName": "When I Say Your Name", "artistName": "Wrong Artist",
                 "duration": 210, "hasPlainLyrics": True},
                {"id": 22, "trackName": "When I Say Your Name", "artistName": "Victory Worship",
                 "duration": 210, "instrumental": True, "hasPlainLyrics": False},
            ])
        return httpx.Response(404)

    result = lyrics_mod.find_lyrics(
        "When I Say Your Name", "Victory Worship", "When I Say Your Name", 210,
        client=fake_httpx(handler),
    )
    assert result is None


# --- private lyrics API and provenance -----------------------------------

def test_find_lyrics_saves_provenance_reuses_saved_and_reconciles_metadata(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, song_row, public = private_song(pipeline, tmp_path)
    db.set_song_artist_track(pipeline.conn, song_row,
                             "When I Say Your Name (Acoustic)", "Victory Worship")
    monkeypatch.setattr(alignment, "available", lambda _: True)
    monkeypatch.setattr("tunerange.lyrics.find_lyrics",
                        lambda *a, **k: resolved_fixture())

    response = client.post(f"/api/private/songs/{public}/lyrics/find",
                           headers={"Origin": ORIGIN}, json={})
    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True and body["reused"] is False
    assert body["lyrics"] == "Found words here\nSecond line words"
    assert body["source"] == "lrclib" and body["source_id"] == "456"
    assert body["lrclib_id"] == 456
    assert body["artist"] == "Victory Worship"
    assert body["track"] == "When I Say Your Name (Acoustic)"

    saved = db.get_private_song(pipeline.conn, A, public)
    assert saved["lyrics"] == body["lyrics"]
    assert saved["lyrics_source"] == "lrclib"
    assert saved["lyrics_source_id"] == "456"
    assert saved["lrclib_id"] == 456
    assert saved["lyrics_confirmed"] == 1
    assert saved["artist"] == "Victory Worship"
    assert saved["track"] == "When I Say Your Name (Acoustic)"
    queued = pipeline.conn.execute(
        "SELECT status FROM private_alignments WHERE song_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (song_row,),
    ).fetchone()
    assert queued and queued["status"] == "queued"

    # Saved words are reused without contacting a provider again.
    with patch("tunerange.lyrics.find_lyrics", side_effect=AssertionError("should reuse")):
        reused = client.post(f"/api/private/songs/{public}/lyrics/find",
                             headers={"Origin": ORIGIN}, json={})
    assert reused.status_code == 200
    assert reused.json()["reused"] is True
    assert reused.json()["lyrics"] == body["lyrics"]
    assert reused.json()["source"] == "lrclib"
    assert pipeline.conn.execute(
        "SELECT count(*) FROM private_alignments WHERE song_id=?", (song_row,)
    ).fetchone()[0] == 1

    # Manual edit clears provider provenance but keeps the edited words.
    edited = client.put(f"/api/private/songs/{public}/lyrics",
                        headers={"Origin": ORIGIN},
                        json={"text": "Manual words\nSecond line"})
    assert edited.status_code == 200
    assert edited.json()["source"] is None and edited.json()["source_id"] is None
    manual = db.get_private_song(pipeline.conn, A, public)
    assert manual["lyrics"] == "Manual words\nSecond line"
    assert manual["lyrics_source"] is None
    assert manual["lyrics_source_id"] is None
    assert manual["lrclib_id"] is None


def test_find_lyrics_fills_missing_artist_from_title_only_match(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, song_row, public = private_song(pipeline, tmp_path)
    db.set_song_artist_track(
        pipeline.conn, song_row, None, "See A Victory Live Elevation Worship"
    )
    monkeypatch.setattr(alignment, "available", lambda _: False)
    monkeypatch.setattr("tunerange.lyrics.find_lyrics", lambda *a, **k: lyrics_mod.Resolved(
        candidate=lyrics_mod.Candidate(
            source="lrclib", source_id="11146304",
            title="See A Victory | Live | Elevation Worship",
            artist="Elevation Worship",
            text="The weapon may be formed\nBut it won't prosper",
            duration_s=363.0,
        ),
        query_title="See A Victory Live Elevation Worship",
        query_artist="Elevation Worship",
        swapped=False, title_ratio=1.0, artist_ratio=1.0,
    ))
    response = client.post(f"/api/private/songs/{public}/lyrics/find",
                           headers={"Origin": ORIGIN}, json={})
    assert response.status_code == 200
    body = response.json()
    assert body["found"] is True and body["source"] == "lrclib"
    assert body["artist"] == "Elevation Worship"
    saved = db.get_private_song(pipeline.conn, A, public)
    assert saved["artist"] == "Elevation Worship"
    assert saved["lyrics_source"] == "lrclib"
    assert saved["lyrics_source_id"] == "11146304"


def test_find_lyrics_does_not_queue_alignment_over_pasted_chord_sheet(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, song_row, public = private_song(pipeline, tmp_path)
    pasted = "C\nPasted words\nG\nSecond line"
    db.save_sheet(pipeline.conn, song_row, pasted)
    monkeypatch.setattr(alignment, "available", lambda _: True)
    monkeypatch.setattr("tunerange.lyrics.find_lyrics",
                        lambda *a, **k: resolved_fixture(text="Found words here\nSecond line words"))
    response = client.post(f"/api/private/songs/{public}/lyrics/find",
                           headers={"Origin": ORIGIN}, json={})
    assert response.status_code == 200 and response.json()["found"] is True
    assert pipeline.conn.execute(
        "SELECT count(*) FROM private_alignments WHERE song_id=?", (song_row,)
    ).fetchone()[0] == 0
    assert db.get_sheet(pipeline.conn, song_row) == pasted


def test_lyrics_ovh_source_is_persisted_without_lrclib_id(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, song_row, public = private_song(pipeline, tmp_path)
    monkeypatch.setattr("tunerange.lyrics.find_lyrics", lambda *a, **k: lyrics_mod.Resolved(
        candidate=lyrics_mod.Candidate(
            source="lyrics.ovh",
            source_id="Victory Worship - When I Say Your Name",
            title="When I Say Your Name", artist="Victory Worship",
            text="Fallback words here\nSecond line words", duration_s=None,
        ),
        query_title="When I Say Your Name", query_artist="Victory Worship",
        swapped=False, title_ratio=1.0, artist_ratio=1.0,
    ))
    monkeypatch.setattr(alignment, "available", lambda _: False)
    response = client.post(f"/api/private/songs/{public}/lyrics/find",
                           headers={"Origin": ORIGIN}, json={})
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "lyrics.ovh"
    assert body["source_id"] == "Victory Worship - When I Say Your Name"
    assert body["lrclib_id"] is None
    saved = db.get_private_song(pipeline.conn, A, public)
    assert saved["lyrics_source"] == "lyrics.ovh"
    assert saved["lyrics_source_id"] == "Victory Worship - When I Say Your Name"
    assert saved["lrclib_id"] is None
    assert saved["lyrics_confirmed"] == 1


def test_manual_lyrics_save_queues_once_and_accepts_legacy_lrclib_provenance(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, song_row, public = private_song(pipeline, tmp_path)
    monkeypatch.setattr(alignment, "available", lambda _: True)
    url = f"/api/private/songs/{public}/lyrics"
    text = "Alpha beta\n\nGamma delta"
    saved = client.put(url, headers={"Origin": ORIGIN}, json={"text": text})
    assert saved.status_code == 200
    assert saved.json()["source"] is None and saved.json()["source_id"] is None
    rows = pipeline.conn.execute(
        "SELECT status FROM private_alignments WHERE song_id=?", (song_row,)
    ).fetchall()
    assert [row["status"] for row in rows] == ["queued"]

    same = client.put(url, headers={"Origin": ORIGIN}, json={"text": text})
    assert same.status_code == 200
    rows = pipeline.conn.execute(
        "SELECT status FROM private_alignments WHERE song_id=?", (song_row,)
    ).fetchall()
    assert [row["status"] for row in rows] == ["queued"]

    legacy = client.put(url, headers={"Origin": ORIGIN},
                        json={"text": "Legacy words\nSecond line", "lrclib_id": 987})
    assert legacy.status_code == 200
    assert legacy.json()["source"] == "lrclib" and legacy.json()["source_id"] == "987"
    saved = db.get_private_song(pipeline.conn, A, public)
    assert saved["lyrics"] == "Legacy words\nSecond line"
    assert saved["lrclib_id"] == 987
    assert saved["lyrics_source"] == "lrclib"
    assert saved["lyrics_source_id"] == "987"
    statuses = pipeline.conn.execute(
        "SELECT status,digest FROM private_alignments WHERE song_id=? ORDER BY rowid",
        (song_row,),
    ).fetchall()
    assert statuses[0]["status"] == "failed" and statuses[0]["digest"] == ""
    assert statuses[-1]["status"] == "queued" and statuses[-1]["digest"]


# --- URL import and URL alignment ----------------------------------------

def test_url_import_api_is_idempotent_scoped_and_ready_for_alignment(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    other = signed_client(app, B)
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    request_id = str(uuid4())
    assert client.post("/api/private/urls", json={"url": url, "request_id": request_id, "rights": True}).status_code == 403
    assert client.post("/api/private/urls", headers={"Origin": ORIGIN},
                       json={"url": url, "request_id": request_id, "rights": False}).status_code == 400
    assert client.post("/api/private/urls", headers={"Origin": ORIGIN},
                       json={"url": "https://www.youtube.com/playlist?list=x",
                             "request_id": str(uuid4()), "rights": True}).status_code == 400
    accepted = client.post("/api/private/urls", headers={"Origin": ORIGIN},
                           json={"url": url, "request_id": request_id, "rights": True})
    assert accepted.status_code == 202
    body = accepted.json()
    assert body["status"] == "queued"
    task_id, public = body["id"], body["song_id"]
    task_row = pipeline.conn.execute("SELECT * FROM private_tasks WHERE id=?", (task_id,)).fetchone()
    assert task_row["source_url"] == url and task_row["kind"] == "import"
    song = pipeline.conn.execute("SELECT * FROM songs WHERE id=?", (task_row["song_id"],)).fetchone()
    assert song["source_kind"] == "url"
    assert other.get(f"/api/private/tasks/{task_id}").status_code == 404
    assert client.get("/api/private/usage").json()["imports_used"] == 1

    duplicate = client.post("/api/private/urls", headers={"Origin": ORIGIN},
                            json={"url": url, "request_id": request_id, "rights": True})
    assert duplicate.status_code == 202 and duplicate.json()["id"] == task_id
    mismatch = client.post("/api/private/urls", headers={"Origin": ORIGIN},
                           json={"url": "https://youtu.be/abcdefghijk",
                                 "request_id": request_id, "rights": True})
    assert mismatch.status_code == 409

    fetched = tmp_path / "fetched.mp3"
    fetched.write_bytes(b"inert fetched audio")
    result = ingest.IngestResult(
        fetched, fetched, 8.0,
        "Victory Worship - Tribes (Official Music Video)",
        "Victory Worship", "Tribes",
    )
    monkeypatch.setattr(ingest, "ingest_url", lambda link, folder: result)
    monkeypatch.setattr(pipeline, "_prepare_audio", lambda *args: 8.0)
    monkeypatch.setattr("tunerange.private_pipeline.analyze_chords", lambda analysis: [
        ChordSegment(0, 4, parse_jams("C")),
        ChordSegment(4, 8, parse_jams("G")),
    ])
    monkeypatch.setattr("tunerange.private_pipeline.estimate_key",
                        lambda segments: SimpleNamespace(key=parse_key("C major"), confidence=.9))
    row = dict(pipeline.conn.execute("SELECT * FROM private_tasks WHERE id=?", (task_id,)).fetchone())
    pipeline._process(row)
    assert client.get(f"/api/private/tasks/{task_id}").json()["status"] == "done"

    detail = client.get(f"/api/songs/{public}").json()
    assert detail["status"] == "ready"
    assert detail["artist"] == "Victory Worship"
    assert detail["track"] == "Tribes"
    assert detail["title"] == "Victory Worship - Tribes (Official Music Video)"
    assert [e["label"] for e in detail["chart"]["entries"]] == ["C", "G"]
    shifted = client.get(f"/api/songs/{public}/chords?semitones=2").json()
    assert [e["label"] for e in shifted["entries"]] == ["D", "A"]

    # URL songs can be force-synced and transposed too (no upload-only gate).
    monkeypatch.setattr(alignment, "available", lambda _: True)
    align_url = f"/api/private/songs/{public}/alignment"
    payload = {"text": "Alpha beta\n\nGamma delta", "language": "auto", "rights": True}
    started = client.post(align_url, headers={"Origin": ORIGIN}, json=payload)
    assert started.status_code == 202 and started.json()["status"] == "queued"
    alignment_body = started.json()
    assert alignment_body["queue_position"] == 1
    assert "high volume of requests" in alignment_body["message"].lower()
    assert "in the queue" in alignment_body["message"]
    polled = client.get(align_url).json()
    assert polled["queue_position"] == 1 and polled["message"] == alignment_body["message"]
    assert client.get(f"/api/songs/{public}/sheet").status_code == 404
    monkeypatch.setattr(alignment, "align_locally", lambda *args: fixture_alignment())
    record = dict(pipeline.conn.execute(
        "SELECT * FROM private_alignments WHERE song_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (song["id"],),
    ).fetchone())
    pipeline._process_alignment(record)
    assert client.get(align_url).json()["status"] == "done"
    sheet = client.get(f"/api/songs/{public}/sheet").json()
    assert sheet["aligned"] is True
    assert sheet["rows"][0]["chunks"][0]["chord"] == "C"
    transposed = client.get(f"/api/songs/{public}/sheet?semitones=1").json()
    assert transposed["rows"][0]["chunks"][0]["chord"] == "Db"

    # Expired media refuses alignment and hides the aligned sheet.
    with pipeline.conn:
        pipeline.conn.execute("UPDATE private_media SET expires_at=0 WHERE song_id=?", (song["id"],))
    unavailable = client.get(align_url).json()
    assert unavailable == {"available": False, "status": "none", "reason": "expired"}
    assert client.post(align_url, headers={"Origin": ORIGIN}, json=payload).status_code == 410
    assert client.get(f"/api/songs/{public}/sheet").status_code == 404


def test_alignment_queue_position_counts_waiting_imports(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    _task, _song_row, public = private_song(pipeline, tmp_path)
    monkeypatch.setattr(alignment, "available", lambda _: True)
    pipeline.reserve_url(B, str(uuid4()), "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    align_url = f"/api/private/songs/{public}/alignment"
    started = client.post(align_url, headers={"Origin": ORIGIN}, json={
        "text": "Alpha beta\n\nGamma delta", "language": "auto", "rights": True,
    })
    assert started.status_code == 202
    body = started.json()
    assert body["status"] == "queued" and body["queue_position"] == 2
    assert "#2 in the queue" in body["message"]
    assert "start automatically" in body["message"]
    polled = client.get(align_url).json()
    assert polled["queue_position"] == 2 and polled["message"] == body["message"]


def test_failed_alignment_keeps_lyrics_and_chord_reference_separate_then_retry(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, song_row, public = private_song(pipeline, tmp_path)
    lyrics_url = f"/api/private/songs/{public}/lyrics"
    align_url = f"/api/private/songs/{public}/alignment"
    text = "Alpha beta\n\nGamma delta"
    # Save lyrics while alignment is unavailable: no alignment row is created.
    monkeypatch.setattr(alignment, "available", lambda _: False)
    saved = client.put(lyrics_url, headers={"Origin": ORIGIN}, json={"text": text})
    assert saved.status_code == 200
    assert pipeline.conn.execute(
        "SELECT count(*) FROM private_alignments WHERE song_id=?", (song_row,)
    ).fetchone()[0] == 0

    monkeypatch.setattr(alignment, "available", lambda _: True)
    payload = {"text": text, "language": "auto", "rights": True}
    assert client.post(align_url, headers={"Origin": ORIGIN}, json=payload).status_code == 202
    monkeypatch.setattr(pipeline, "_prepare_audio", lambda *args: 8.0)
    def fail_align(*args):
        raise ValueError("The words could not be aligned reliably. Check the lyrics and version.")
    monkeypatch.setattr(alignment, "align_locally", fail_align)
    record = dict(pipeline.conn.execute(
        "SELECT * FROM private_alignments WHERE song_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (song_row,),
    ).fetchone())
    pipeline._process_alignment(record)
    failed = client.get(align_url).json()
    assert failed["available"] is True and failed["status"] == "failed"
    assert "Could not reliably align" in failed["error"]
    # Lyrics and the detected chord reference remain separate and editable.
    assert client.get(f"/api/songs/{public}").json()["lyrics"] == text
    assert len(client.get(f"/api/songs/{public}/chords").json()["entries"]) == 3
    assert client.get(f"/api/songs/{public}/sheet").status_code == 404

    # Retrying the same text is allowed and succeeds.
    retry = client.post(align_url, headers={"Origin": ORIGIN}, json=payload)
    assert retry.status_code == 202 and retry.json()["status"] == "queued"
    assert pipeline.conn.execute(
        "SELECT count(*) FROM private_alignments WHERE song_id=?", (song_row,)
    ).fetchone()[0] == 2
    monkeypatch.setattr(alignment, "align_locally", lambda *args: fixture_alignment())
    record = dict(pipeline.conn.execute(
        "SELECT * FROM private_alignments WHERE song_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (song_row,),
    ).fetchone())
    pipeline._process_alignment(record)
    assert client.get(align_url).json()["status"] == "done"
    sheet = client.get(f"/api/songs/{public}/sheet").json()
    assert sheet["aligned"] is True and sheet["rows"][0]["chunks"][0]["chord"] == "C"

    # A new attempt supersedes the old result immediately: no stale sheet.
    changed = client.post(align_url, headers={"Origin": ORIGIN},
                          json={"text": "Different words\nHere now",
                                "language": "auto", "rights": True})
    assert changed.status_code == 202 and changed.json()["status"] == "queued"
    assert client.get(f"/api/songs/{public}/sheet").status_code == 404


def test_upload_processing_uses_tag_artist_to_orient_filename(api, tmp_path, monkeypatch):
    app, client, pipeline = api
    task, _ = pipeline.reserve_import(
        A, str(uuid4()), "When I Say Your Name - Victory Worship.mp3", 4
    )
    pipeline.stage_path(task).write_bytes(b"test")
    pipeline.queue_import(task)
    monkeypatch.setattr(ingest, "probe_tags", lambda path: {"artist": "Victory Worship"})
    monkeypatch.setattr(pipeline, "_prepare_audio", lambda *args: 8.0)
    monkeypatch.setattr("tunerange.private_pipeline.analyze_chords", lambda analysis: [])
    monkeypatch.setattr("tunerange.private_pipeline.estimate_key",
                        lambda segments: SimpleNamespace(key=parse_key("C major"), confidence=.9))
    row = dict(pipeline.conn.execute("SELECT * FROM private_tasks WHERE id=?", (task["id"],)).fetchone())
    pipeline._process(row)
    saved = pipeline.conn.execute("SELECT * FROM songs WHERE id=?", (task["song_id"],)).fetchone()
    assert saved["artist"] == "Victory Worship"
    assert saved["track"] == "When I Say Your Name"
