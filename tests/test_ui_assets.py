import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from weddingsong.app import create_app
from weddingsong.config import Settings

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "weddingsong"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    s = Settings()
    monkeypatch.setattr("weddingsong.ingest.settings", s)
    with TestClient(create_app(s)) as c:
        yield c


def test_page_loads_its_own_css_and_js(client):
    html = client.get("/").text
    assert "/static/app.css" in html
    assert "/static/app.js" in html


def test_static_assets_are_served(client):
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_page_has_the_three_states_and_the_key_control(client):
    html = client.get("/").text
    for element_id in ("drop-zone", "url-input", "progress-panel", "result-panel",
                       "key-select", "semitone-control", "chord-chart", "player",
                       "detected-key", "key-override"):
        assert f'id="{element_id}"' in html, f"missing #{element_id}"


def test_js_polls_jobs_and_syncs_playback():
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "/api/jobs/" in js, "must poll job status"
    assert "timeupdate" in js, "must follow playback to highlight the current chord"
    assert "/api/songs" in js


def test_js_has_no_build_step_dependencies():
    js = (PACKAGE / "static" / "app.js").read_text()
    assert not re.search(r"^\s*import\s+.*from\s+['\"]", js, re.M), "no bundler available"
    assert "require(" not in js


def test_css_defines_a_highlight_for_the_current_chord():
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".chord.current" in css


def test_progress_copy_says_seconds_not_minutes(client):
    """Task 1 measured 31x real-time: a four-minute song takes ~9 seconds.

    Telling the user to expect "a few minutes" would make a 10-second wait
    look like a hang.
    """
    html = client.get("/").text.lower()
    assert "minute" not in html, "analysis takes seconds; do not promise minutes"
    assert "second" in html


def test_the_max_semitone_limit_reaches_the_javascript(client):
    html = client.get("/").text
    assert "MAX_SEMITONES" in html
    assert "= 6" in html.replace(" ", " ")


def test_both_ways_in_are_offered_as_equal_choices(client):
    """A link and a file are both first-class starting points.

    They get the same heading level and the same column, rather than the URL
    field being a footnote under a dominant drop zone.
    """
    html = client.get("/").text
    assert html.count('class="source-title"') == 2
    assert "Paste a link" in html
    assert "Upload a file" in html
    # Neither sits inside the other.
    link_at = html.index("Paste a link")
    file_at = html.index("Upload a file")
    assert html.index('id="url-input"') > link_at
    assert html.index('id="drop-zone"') > file_at
    assert 'id="url-input"' in html and 'id="drop-zone"' in html


def test_the_link_field_names_youtube_so_the_option_is_discoverable(client):
    html = client.get("/").text.lower()
    assert "youtube" in html


def test_page_declares_a_charset_and_viewport(client):
    html = client.get("/").text
    assert 'charset="utf-8"' in html.lower()
    assert "viewport" in html.lower()
