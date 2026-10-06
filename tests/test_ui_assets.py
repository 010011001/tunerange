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


def test_page_has_a_sheet_container_and_a_paste_box(client):
    html = client.get("/").text
    for element_id in ("chord-sheet", "sheet-paste", "sheet-text", "sheet-save"):
        assert f'id="{element_id}"' in html, f"missing #{element_id}"


def test_css_styles_chunks_as_inline_block_not_absolute(client):
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".chunk" in css
    assert "inline-block" in css
    chunk_block = css[css.index(".chunk"):css.index(".chunk") + 400]
    assert "position: absolute" not in chunk_block, (
        "absolute positioning only lines up at one width; chunks must reflow")


def test_the_key_control_is_the_prominent_one(client):
    html = client.get("/").text
    # The override lives behind a disclosure, not beside the key selector.
    assert 'id="override-reveal"' in html
    assert html.index('id="key-select"') < html.index('id="override-reveal"')


def test_js_fetches_the_sheet_and_hides_the_override_when_confident(client):
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "/sheet" in js
    assert "0.75" in js, "the override is revealed only below 0.75 confidence"


def test_a_chunk_with_no_text_still_gets_a_text_line(client):
    """Otherwise a chord past the end of its line, or a chord-only row, drops
    onto the lyric row and runs into the word before it."""
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "chunk.text || NBSP" in js
    assert "String.fromCharCode(160)" in js


def test_chord_only_rows_space_their_chords_apart(client):
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".sheet-row.chords .chunk" in css, (
        "a chord-only row has no words to separate its chords")


def test_hidden_really_hides_even_flex_containers(client):
    """`.chart` sets display:flex, which overrides the browser's default
    [hidden]{display:none}. Without an explicit rule the old chord grid stayed
    visible underneath the chord sheet."""
    css = (PACKAGE / "static" / "app.css").read_text()
    assert "[hidden]" in css
    rule = css[css.index("[hidden]"):css.index("[hidden]") + 80]
    assert "display: none" in rule
    assert "!important" in rule, "it must win against a display rule on the element"


def test_the_page_lists_songs_so_they_can_be_reopened(client):
    """Without this a song can only be reached by analysing it again, which
    makes a saved chord sheet unreachable."""
    html = client.get("/").text
    assert 'id="song-list"' in html
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "listSongs" in js


def test_page_declares_a_charset_and_viewport(client):
    html = client.get("/").text
    assert 'charset="utf-8"' in html.lower()
    assert "viewport" in html.lower()
