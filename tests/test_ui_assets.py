import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tunerange.app import create_app
from tunerange.config import Settings

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "tunerange"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TUNERANGE_DATA_DIR", str(tmp_path))
    s = Settings()
    monkeypatch.setattr("tunerange.ingest.settings", s)
    monkeypatch.setattr("tunerange.auth.UserSessions.user", lambda self, request: "test-user")
    with TestClient(create_app(s, private_enabled=False)) as c:
        yield c


def test_page_loads_its_own_css_and_js(client):
    html = client.get("/").text
    assert "/static/app.css" in html
    assert "/static/app.js" in html


def test_static_assets_are_served(client):
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_page_has_its_states_and_the_key_control(client):
    html = client.get("/").text
    for element_id in ("song-list", "result-panel",
                       "key-select", "semitone-control", "chord-chart", "player",
                       "player-bar", "play-button", "seek"):
        assert f'id="{element_id}"' in html, f"missing #{element_id}"


def test_the_page_offers_no_way_to_add_a_song(client):
    """This is a fixed set of songs on a public URL. Adding is done through
    the API by the owner, so the page must not invite a stranger to upload."""
    html = client.get("/").text
    for gone in ('id="drop-zone"', 'id="url-input"', 'id="url-form"',
                 'id="file-input"', "Upload a file", "Paste a link"):
        assert gone not in html, f"{gone} should be gone"


def test_static_assets_are_cache_busted(client):
    """Six redeploys in a day left browsers serving a stale app.js. The asset
    URLs carry a version that changes when the file does."""
    html = client.get("/").text
    assert re.search(r'/static/app\.css\?v=\w+', html), "css needs a version"
    assert re.search(r'/static/app\.js\?v=\w+', html), "js needs a version"
    assert re.search(r'/static/app-recorder\.js\?v=\w+', html), "recorder needs a version"


def test_js_lists_songs_and_syncs_playback():
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "/api/songs" in js
    assert "timeupdate" in js, "must follow playback to highlight the current chord"


def test_js_has_no_build_step_dependencies():
    js = (PACKAGE / "static" / "app.js").read_text()
    assert not re.search(r"^\s*import\s+.*from\s+['\"]", js, re.M), "no bundler available"
    assert "require(" not in js


def test_css_defines_a_highlight_for_the_current_chord():
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".chord.current" in css


def test_the_max_semitone_limit_reaches_the_javascript(client):
    html = client.get("/").text
    assert "MAX_SEMITONES" in html
    assert "= 6" in html.replace(" ", " ")




def test_the_page_shows_the_sheet_and_offers_no_way_to_change_anything(client):
    """The owner chose a read-only page (2026-10-06). The paste box and the
    key correction both wrote to the shared set list, so they are gone; the
    owner changes songs through the API with the owner key."""
    html = client.get("/").text
    assert 'id="chord-sheet"' in html
    for gone in ("sheet-paste", "sheet-text", "sheet-save", "key-override",
                 "override-reveal", "override-wrap"):
        assert f'id="{gone}"' not in html, f"#{gone} would change the set list"
    assert re.findall(r'<textarea id="([^"]+)"', html) == ["lyrics-input"]


def test_chord_alignment_is_automatic_not_a_separate_manual_option(client):
    html = client.get("/").text
    assert "Align chords with your lyrics" not in html
    assert 'id="alignment-tools"' not in html
    js = (PACKAGE / "static" / "app-alignment.js").read_text()
    assert "window.alignLyricsAutomatically" in js
    assert 'language:"auto"' in js
    css = (PACKAGE / "static" / "app.css").read_text()
    assert "#alignment-tools" not in css


def test_busy_queue_copy_explains_high_volume_and_automatic_start(client):
    private_js = (PACKAGE / "static" / "app-private.js").read_text()
    assert "high volume of requests at the moment" in private_js
    assert "in the queue and will start automatically" in private_js
    assert "onStatus(task.status,task.message,task.queue_position)" in private_js
    assert "message||HIGH_VOLUME" in private_js
    lyrics_js = (PACKAGE / "static" / "app-lyrics.js").read_text()
    assert "high volume of requests at the moment" in lyrics_js
    assert "Chord sync queued" in lyrics_js
    alignment_js = (PACKAGE / "static" / "app-alignment.js").read_text()
    assert "data.message ||" in alignment_js
    assert "high volume of requests at the moment" in alignment_js
    app_js = (PACKAGE / "static" / "app.js").read_text()
    assert "high volume of requests at the moment" in app_js
    assert "audioQueuedMessage" in app_js
    html = client.get("/").text
    assert 'id="import-status" role="status" aria-live="polite"' in html
    assert 'id="lyrics-auto-status" class="message" role="status" aria-live="polite"' in html


def test_lyrics_and_chord_sync_show_staged_progress(client):
    html = client.get("/").text
    assert 'id="lyrics-loading"' in html
    for label in ("Find lyrics", "Analyze audio", "Sync chords"):
        assert label in html
    js = (PACKAGE / "static" / "app-lyrics.js").read_text()
    for label in ("Finding your lyrics", "Preparing the song", "Analyzing the song",
                  "Syncing chords to lyrics", "window.lyricsLoader"):
        assert label in js
    alignment_js = (PACKAGE / "static" / "app-alignment.js").read_text()
    assert "progressStage" in alignment_js
    assert 'data.stage === "syncing"' in alignment_js
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".lyrics-loading-ring" in css
    assert "#lyrics-reading:has(#lyrics-loading:not([hidden])) #lyrics-display" in css


def test_failed_alignment_waits_for_explicit_retry_and_ignores_stale_polls(client):
    js = (PACKAGE / "static" / "app-alignment.js").read_text()
    assert 'existing.status === "failed" && !allowRetry' in js
    assert "alignLyricsAutomatically(song, text, true)" in js
    assert "token === sequence" in js


def test_css_styles_chunks_as_inline_block_not_absolute(client):
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".chunk" in css
    assert "inline-block" in css
    chunk_block = css[css.index(".chunk"):css.index(".chunk") + 400]
    assert "position: absolute" not in chunk_block, (
        "absolute positioning only lines up at one width; chunks must reflow")


def test_the_key_control_is_the_only_one(client):
    html = client.get("/").text
    assert html.count("<select") == 1
    assert 'id="key-select"' in html


def test_js_fetches_the_sheet_and_sends_no_changes(client):
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "/sheet" in js
    for verb in ("POST", "PUT", "PATCH", "DELETE"):
        assert f'method: "{verb}"' not in js, f"the page must not {verb}"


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


def test_an_empty_set_list_says_so(client):
    """With no way to add a song from the page, an empty list must not look
    like a page that failed to load."""
    html = client.get("/").text
    assert 'id="song-list-empty"' in html
    js = (PACKAGE / "static" / "app.js").read_text()
    assert 'el("song-list-empty").hidden' in js, "the empty note must be wired"


def test_the_way_back_does_not_offer_to_add_a_song(client):
    html = client.get("/").text
    assert "Add another song" not in html
    assert 'id="start-over"' in html, "there is still a way back to the list"


def test_no_upload_styles_or_wiring_are_left_behind(client):
    css = (PACKAGE / "static" / "app.css").read_text()
    js = (PACKAGE / "static" / "app.js").read_text()
    for gone in ("#drop-zone", ".sources", ".source-title"):
        assert gone not in css, f"{gone} styles a control that no longer exists"
    for gone in ("drop-zone", "url-form", "file-input", "/api/jobs/"):
        assert gone not in js, f"{gone} is wiring for a control that no longer exists"


def test_the_page_lists_ready_private_songs_without_requiring_set_position(client):
    js = (PACKAGE / "static" / "app.js").read_text()
    assert 'return s.status === "ready";' in js
    assert 'typeof s.position === "number"' not in js


def test_the_song_list_has_no_divider_left_over_from_the_upload_boxes(client):
    """The divider separated the list from the two ways in. With those gone
    the list is the panel's only content, and the divider opened it with an
    empty band and a rule."""
    css = (PACKAGE / "static" / "app.css").read_text()
    start = css.index(".songs {")
    rule = css[start:css.index("}", start)]
    assert "border-top" not in rule
    assert "margin-top" not in rule



def test_the_detected_key_line_is_gone(client):
    """Asked for on 2026-10-06: "remove the detected key (the one with the
    %)". The key the song is in is still shown; how sure the model was is not."""
    html = client.get("/").text
    js = (PACKAGE / "static" / "app.js").read_text()
    for gone in ('id="detected-key"', 'id="key-confidence"', "Detected"):
        assert gone not in html, f"{gone} should be gone"
    assert "% sure" not in js
    assert "key_confidence" not in js


def test_the_player_is_a_bar_fixed_to_the_bottom(client):
    """Asked for on 2026-10-06: the play button at the bottom, like Spotify.
    The audio element keeps playing the sound; the bar is its controls."""
    html = client.get("/").text
    css = (PACKAGE / "static" / "app.css").read_text()
    start = css.index(".player-bar {")
    rule = css[start:css.index("}", start)]
    assert "position: fixed" in rule
    assert "bottom:" in rule
    audio_tag = html[html.index("<audio"):html.index(">", html.index("<audio"))]
    assert "controls" not in audio_tag, "the bar replaces the browser's own controls"


def test_js_keeps_the_song_in_the_address_and_minds_the_limits(client):
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "popstate" in js, "the back button must be handled"
    assert "#/song/" in js, "a song needs its own address"
    assert "replaceState" in js and "pushState" in js, (
        "opening a song and changing its key are different kinds of step")
    assert "disabled" in js, "the nudge buttons must grey out at the limit"


def test_opening_a_song_disowns_the_last_songs_replies(client):
    """Found over the public link on 2026-10-07: a sheet reply still on its way
    for the song you just left painted itself under the new song's title.
    Clearing the sheet did not help - the reply simply drew itself back in."""
    js = (PACKAGE / "static" / "app.js").read_text()
    start = js.index("function loadSong(")
    body = js[start:js.index("fetch(\"/api/songs/\" + songId", start)]
    assert "state.sheetRequest" in body, (
        "loadSong must move the sheet-request counter, so a reply for the "
        "previous song is ignored rather than drawn")


def test_the_drums_switch_sits_beside_back_to_original(client):
    """Asked for on 2026-10-14: hear a song without its drums. Reymark, once
    he saw it in the player: "The drumless option should be besides the back
    to original" - so it sits in the key card, after that button."""
    html = client.get("/").text
    card = html[html.index('class="key-card"'):html.index('id="audio-warning"')]
    tag = re.search(r'<button[^>]*id="drums-switch"[^>]*>', card)
    assert tag, "the switch belongs beside Back to original"
    assert 'role="switch"' in tag.group(0)
    assert 'aria-checked="true"' in tag.group(0), "drums are on until turned off"
    assert card.index('id="reset-key"') < card.index('id="drums-switch"')
    bar = html[html.index('id="player-bar"'):html.index("<audio")]
    assert 'id="drums-switch"' not in bar, "one switch, in one place"


def test_js_asks_for_the_drumless_audio_and_keeps_it_in_the_address(client):
    js = (PACKAGE / "static" / "app.js").read_text()
    assert '"&drums=off"' in js, "the audio request carries the switch"
    assert '"drums=off"' in js, "and so does the address"
    assert "aria-checked" in js


def test_css_shows_drums_off_and_not_yet_apart_from_on(client):
    css = (PACKAGE / "static" / "app.css").read_text()
    assert '.drums-switch[aria-checked="false"]' in css
    assert ".drums-switch:disabled" in css

def test_import_preview_is_disclosed_and_does_not_call_api(client):
    html = client.get("/").text
    assert 'id="song-import"' in html
    assert "Nothing is uploaded or downloaded yet" in html
    assert re.search(r'/static/app-import\.js\?v=\w+', html)
    source = client.get("/static/app-import.js")
    assert source.status_code == 200
    assert not re.search(r"\b(fetch|XMLHttpRequest|sendBeacon)\s*\(", source.text)
