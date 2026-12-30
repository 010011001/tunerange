"""The page in a real browser - what string checks on app.js cannot see.

Every case here is a defect the final review found by driving the shipped
page at phone width. Skipped where Playwright is not installed (the
production venv has none); run with a venv that has it:

    <venv-with-playwright>/bin/python -m pytest tests/test_browser.py
"""
import re
import socket
import subprocess
import threading
import time

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from tunerange import db                                   # noqa: E402
from tunerange.app import create_app                       # noqa: E402
from tunerange.config import Settings                      # noqa: E402
from tunerange.theory.chords import ChordSegment, parse_jams  # noqa: E402
from tunerange.theory.notes import parse_key               # noqa: E402

LONG_LINE = " ".join(["lengthy"] * 22)                       # ~170 characters

SHEET_A = "\n".join([
    "[Verse]",
    "Ebsus4 Db",                  # a label wider than its words, then a chord past the end
    "I   am",
    "G C",                        # two chords inside one word
    "alphaword and more words",
    "C",
    LONG_LINE,                    # one chord over a line far wider than a phone
])
SHEET_B = "[Intro]\nG   D   Em   C\n\n[Verse]\nG       D\nbravoword is song two"
SHEET_C = "[Verse]\nAm      E\ncharlieword is song three"
SHEET_D = "[Verse]\nG       C\ndeltaword is song four"
AUDIO_SECONDS = 6


def _make_mp3(path, seconds):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}", "-codec:a", "libmp3lame",
                    str(path)], check=True)
    return path


def _seed(conn, title, position, sheet, audio=None, key="C major"):
    song_id = db.create_song(conn, title, "url", title, user_id="1f32dddc-d1e6-41a0-88ee-9bbbadbc5683")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 2.0, parse_jams("C")),
                                   ChordSegment(2.0, 4.0, parse_jams("G"))])
    db.set_detected_key(conn, song_id, parse_key(key), 0.9)
    if audio is not None:
        db.set_song_analysis(conn, song_id, original_path=str(audio),
                             analysis_path=str(audio), duration_s=float(AUDIO_SECONDS))
    db.set_song_status(conn, song_id, "ready")
    db.set_song_position(conn, song_id, position)
    db.save_sheet(conn, song_id, sheet)
    return song_id


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    data = tmp_path_factory.mktemp("data")
    mp.setenv("TUNERANGE_DATA_DIR", str(data))
    settings = Settings()
    mp.setattr("tunerange.ingest.settings", settings)
    mp.setattr("tunerange.auth.UserSessions.user", lambda self, request: "1f32dddc-d1e6-41a0-88ee-9bbbadbc5683")
    app = create_app(settings)
    conn = app.state.conn
    audio = _make_mp3(data / "song-a.mp3", AUDIO_SECONDS)
    audio_d = _make_mp3(data / "song-d.mp3", AUDIO_SECONDS)
    drumless_d = _make_mp3(data / "song-d.drumless.mp3", AUDIO_SECONDS)
    ids = {"A": _seed(conn, "Song A", 1, SHEET_A, audio=audio),
           "B": _seed(conn, "Song B \u2014 Band B", 2, SHEET_B),
           "C": _seed(conn, "Song C", 3, SHEET_C, key="A minor"),
           "D": _seed(conn, "Song D \u2014 Band D", 4, SHEET_D, audio=audio_d)}
    db.set_drumless(conn, ids["D"], str(drumless_d))
    mixes = settings.render_dir / str(ids["D"])
    mixes.mkdir()
    for name in ("instrumental.mp3", "instrumental.drumless.mp3"):
        (mixes / name).write_bytes(audio_d.read_bytes())

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < deadline, "test server did not start"
        time.sleep(0.05)

    with sync_api.sync_playwright() as pw:
        browser = pw.chromium.launch()
        yield {"base": f"http://127.0.0.1:{port}", "browser": browser,
               "conn": conn, "ids": {k: db.song_ownership(conn,v)["public_id"] for k,v in ids.items()}}
        browser.close()
    server.should_exit = True
    thread.join(10)
    mp.undo()


@pytest.fixture()
def page(site):
    page = site["browser"].new_page(viewport={"width": 360, "height": 800})
    page.goto(site["base"] + "/", wait_until="networkidle")
    page.wait_for_selector("#song-list:not([hidden])")
    yield page
    page.close()


def _open(page, title):
    page.click(f".songs button:has-text('{title}')")
    page.wait_for_function(
        "t => document.getElementById('song-title').textContent === t", arg=title)


def _sheet_shows(page, word):
    page.wait_for_function(
        "w => !document.getElementById('chord-sheet').hidden &&"
        " document.getElementById('chord-sheet').textContent.includes(w)", arg=word)


def _back(page):
    page.click("#start-over")
    page.wait_for_selector("#song-list:not([hidden])")


def test_adjacent_chord_labels_never_touch(page):
    """Review I1: "D#mB", "Ab/CDb" and "GC" on the live sheets - a short word
    or an empty chunk put the next chord flush against the one before."""
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    gaps = page.evaluate("""() => {
        const out = [];
        for (const row of document.querySelectorAll('#chord-sheet .sheet-row')) {
            const labels = [...row.querySelectorAll('.chunk b')]
                .filter(b => b.textContent.trim())
                .map(b => {
                    const r = document.createRange();
                    r.selectNodeContents(b);
                    const box = r.getBoundingClientRect();
                    return {text: b.textContent, left: box.left, right: box.right, top: box.top};
                });
            for (let i = 1; i < labels.length; i++) {
                if (Math.abs(labels[i].top - labels[i - 1].top) < 2) {
                    out.push([labels[i - 1].text + '|' + labels[i].text,
                              labels[i].left - labels[i - 1].right]);
                }
            }
        }
        return out;
    }""")
    assert gaps, "the sheet should have adjacent chords to measure"
    touching = [pair for pair, gap in gaps if gap < 4]
    assert touching == [], f"chord labels touching: {touching}"


def test_a_long_line_wraps_instead_of_widening_the_page(page):
    """Review I2: a chunk could not wrap, so one long line made the page
    scroll sideways and ran past the edge of the paper."""
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    overflow = page.evaluate("document.documentElement.scrollWidth"
                             " - document.documentElement.clientWidth")
    assert overflow == 0
    spill = page.evaluate("""() => {
        const edge = document.getElementById('chord-sheet').getBoundingClientRect().right;
        return Math.max(...[...document.querySelectorAll('#chord-sheet .chunk')]
            .map(c => c.getBoundingClientRect().right - edge));
    }""")
    assert spill <= 0.5, f"a chunk runs {spill}px past the sheet"


def test_switching_songs_never_shows_the_previous_songs_chords(page, site):
    """Review I4: while the next song's sheet was loading, the page showed the
    previous song's chords under the new title."""
    song_b = site["ids"]["B"]

    def slow(route):
        time.sleep(1.5)
        route.continue_()

    page.route(f"**/api/songs/{song_b}/sheet*", slow)
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    _back(page)
    _open(page, "Song B")
    assert "and more words" not in page.inner_text("#result-panel"), \
        "song A's sheet is showing under song B's title"
    _sheet_shows(page, "is song two")


def test_a_sheet_that_fails_to_load_says_so_and_leaves_nothing_stale(page, site):
    page.route(f"**/api/songs/{site['ids']['B']}/sheet*", lambda route: route.abort())
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    _back(page)
    _open(page, "Song B")
    page.wait_for_selector("#sheet-error:not([hidden])")
    assert "and more words" not in page.inner_text("#result-panel")


def test_walking_the_whole_page_sends_only_reads(page):
    """The owner chose a read-only page: open every song, change key, nudge,
    go back - and not one request may try to change anything."""
    sent = []
    page.on("request", lambda r: sent.append((r.method, r.url)))
    for title in ("Song A", "Song B"):
        _open(page, title)
        page.select_option("#key-select", "D major")
        page.wait_for_function(
            "() => document.getElementById('key-now').textContent.trim() === 'D major'")
        page.click("#semitone-control button[data-step='1']")
        page.wait_for_timeout(300)
        page.click("#reset-key")
        page.wait_for_timeout(300)
        _back(page)
    assert sent, "the walk should have made requests"
    assert {method for method, _ in sent} == {"GET"}, [s for s in sent if s[0] != "GET"]



# --- the light, Claude-style page and the Spotify-style player (2026-10-06) ---

def _luminance(css_color):
    r, g, b = (int(x) / 255 for x in re.findall(r"\d+", css_color)[:3])
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def test_the_home_screen_is_light(page):
    """Asked for on 2026-10-06: light everywhere, the home screen included."""
    ground = page.evaluate("getComputedStyle(document.body).backgroundColor")
    card = page.evaluate(
        "getComputedStyle(document.querySelector('.songs button')).backgroundColor")
    words = page.evaluate("getComputedStyle(document.querySelector('.song-name')).color")
    assert _luminance(ground) > 0.85, ground
    assert _luminance(card) > 0.85, card
    assert _luminance(words) < 0.1, words
    assert page.is_hidden("#player-bar"), "the player belongs to a song, not to the list"


def test_the_song_page_is_light_too(page):
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    ground = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert _luminance(ground) > 0.85, ground


def test_a_song_shows_its_title_and_artist_apart(page):
    _open(page, "Song B")
    assert page.text_content("#song-artist").strip() == "Band B"


def test_the_song_page_has_no_detected_key_line(page):
    """Asked for on 2026-10-06: remove the detected key, the one with the %."""
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    text = page.inner_text("body")
    assert "% sure" not in text
    assert "Detected" not in text


def test_the_player_sits_at_the_bottom_and_nothing_hides_behind_it(page):
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    where = ("() => { const r = document.getElementById('player-bar')"
             ".getBoundingClientRect(); return {top: r.top, bottom: r.bottom,"
             " height: window.innerHeight}; }")
    first = page.evaluate(where)
    assert first["height"] - first["bottom"] <= 32, first
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    page.wait_for_timeout(250)
    after = page.evaluate(where)
    assert abs(after["bottom"] - first["bottom"]) < 1, "the player must not scroll away"
    end = page.evaluate("document.querySelector('#chord-sheet .sheet-row:last-child')"
                        ".getBoundingClientRect().bottom")
    assert end <= after["top"], "the end of the sheet is hidden behind the player"


def test_the_player_names_the_song_and_its_key(page):
    _open(page, "Song A")
    assert page.text_content("#player-title").strip() == "Song A"
    assert "C major" in page.text_content("#player-sub")
    page.select_option("#key-select", "D major")
    page.wait_for_function(
        "() => document.getElementById('player-sub').textContent.includes('D major')")


def test_the_play_button_plays_and_pauses(page):
    _open(page, "Song A")
    assert page.get_attribute("#play-button", "aria-label") == "Play"
    page.click("#play-button")
    page.wait_for_function("() => !document.getElementById('player').paused")
    assert page.get_attribute("#play-button", "aria-label") == "Pause"
    page.wait_for_function("() => document.getElementById('time-now').textContent === '0:01'",
                           timeout=10000)
    assert page.text_content("#time-total").strip() == "0:06"
    page.click("#play-button")
    page.wait_for_function("() => document.getElementById('player').paused")
    assert page.get_attribute("#play-button", "aria-label") == "Play"


def test_the_scrubber_moves_the_song(page):
    _open(page, "Song A")
    page.click("#play-button")
    page.wait_for_function("() => !document.getElementById('player').paused")
    page.evaluate("""() => {
        const seek = document.getElementById('seek');
        seek.value = 3;
        seek.dispatchEvent(new Event('input', {bubbles: true}));
        seek.dispatchEvent(new Event('change', {bubbles: true}));
    }""")
    page.wait_for_function("() => document.getElementById('player').currentTime >= 2.9")


def test_leaving_a_song_stops_its_audio(page):
    _open(page, "Song A")
    page.click("#play-button")
    page.wait_for_function("() => !document.getElementById('player').paused")
    _back(page)
    page.wait_for_function("() => document.getElementById('player').paused")
    assert page.is_hidden("#player-bar")


def test_a_chord_only_row_is_one_line_tall(page):
    """The intro's chords sat over an empty line of text, which opened a gap
    before the next section. Only a lyric row needs a line under its chords."""
    _open(page, "Song B")
    _sheet_shows(page, "is song two")
    row, label = page.evaluate("""() => {
        const row = document.querySelector('#chord-sheet .sheet-row.chords');
        return [row.getBoundingClientRect().height,
                row.querySelector('.chunk b').getBoundingClientRect().height];
    }""")
    assert row <= label * 1.2, (row, label)



# --- transposing: a key nobody has played yet is made on the server first ----

_NEW_KEY_AUDIO = re.compile(r".*/audio\?semitones=-?[1-9]")


def test_a_new_key_shows_it_is_being_transposed_until_the_audio_arrives(page):
    """Asked for on 2026-10-06: a loading animation while a key is still being
    transposed. The audio is asked for as soon as the key is chosen."""
    def slow(route):
        time.sleep(2.5)
        route.continue_()

    page.route(_NEW_KEY_AUDIO, slow)
    _open(page, "Song A")
    page.select_option("#key-select", "D major")
    page.wait_for_selector("#player-bar.transposing", timeout=5000)
    assert "Transposing to D major" in page.text_content("#player-sub")
    assert page.is_visible("#player-bar .eq"), "the bouncing bars show while it works"
    page.wait_for_selector("#player-bar:not(.transposing)", timeout=30000)
    assert "in D major" in page.text_content("#player-sub")


def test_a_saved_key_never_flashes_the_transposing_state(page):
    page.evaluate("""() => {
        window.sawTransposing = false;
        const bar = document.getElementById('player-bar');
        new MutationObserver(() => {
            if (bar.classList.contains('transposing')) { window.sawTransposing = true; }
        }).observe(bar, {attributes: true});
    }""")
    _open(page, "Song A")                     # the original key is never rendered
    page.wait_for_function("() => document.getElementById('time-total').textContent === '0:06'")
    page.wait_for_timeout(1000)
    assert page.evaluate("window.sawTransposing") is False


def test_a_key_that_fails_to_transpose_says_so(page):
    page.route(_NEW_KEY_AUDIO, lambda route: route.abort())
    _open(page, "Song A")
    page.select_option("#key-select", "D major")
    page.wait_for_function(
        "() => document.getElementById('player-sub').textContent.includes('Could not prepare')",
        timeout=10000)
    assert page.is_visible("#player-bar:not(.transposing)")


def test_nudging_through_keys_asks_only_for_the_last_one(page):
    """Each new key is a render on the server; tapping + three times must not
    queue three of them."""
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/audio?" in r.url else None)
    _open(page, "Song A")
    for step in ("+1", "+2", "+3"):
        page.click("#semitone-control button[data-step='1']")
        page.wait_for_function(
            "s => document.getElementById('semitone-readout').textContent === s", arg=step)
    # The key you stop on is asked for once the choice settles, and loads.
    page.wait_for_function("() => { const p = document.getElementById('player');"
                           " return p.src.endsWith('semitones=3') && p.readyState >= 1; }",
                           timeout=30000)
    shifts = [u.rsplit("semitones=", 1)[1] for u in asked]
    assert "3" in shifts, shifts
    assert "1" not in shifts and "2" not in shifts, shifts


def test_a_song_with_no_audio_says_so_rather_than_failing(page):
    _open(page, "Song B \u2014 Band B".split(" \u2014 ")[0])
    assert "No audio" in page.text_content("#player-sub")
    assert page.is_disabled("#play-button")



# --- only the keys that belong to this song (2026-10-07) ---------------------

def _key_options(page):
    return page.eval_on_selector_all("#key-select option",
                                     "e => e.map(x => x.value).filter(Boolean)")


def test_a_major_song_offers_only_major_keys(page):
    """Found in the smoke test: picking "A minor" for a major song labelled it
    A minor while handing out A major chords. The wrong names are gone."""
    _open(page, "Song A")
    options = _key_options(page)
    assert options, "no keys offered at all"
    assert [o for o in options if o.endswith("minor")] == []
    for expected in ("C major", "D major", "Ab major"):
        assert expected in options


def test_a_minor_song_offers_only_minor_keys(page):
    _open(page, "Song C")
    options = _key_options(page)
    assert options, "no keys offered at all"
    assert [o for o in options if o.endswith("major")] == []
    assert "A minor" in options


def test_the_key_list_follows_the_song_you_opened(page):
    _open(page, "Song C")
    assert all(o.endswith("minor") for o in _key_options(page))
    _back(page)
    _open(page, "Song A")
    assert all(o.endswith("major") for o in _key_options(page))


# --- the nudge buttons stop looking pressable at the limit -------------------

UP = "#semitone-control button[data-step='1']"
DOWN = "#semitone-control button[data-step='-1']"


def _nudge_to(page, reading, selector):
    page.click(selector)
    page.wait_for_function("r => document.getElementById('semitone-readout').textContent === r",
                           arg=reading, timeout=20000)


def test_the_nudge_buttons_grey_out_at_the_limit(page):
    """Found in the smoke test: at the limit the button still looked pressable
    and silently did nothing."""
    _open(page, "Song A")
    assert not page.is_disabled(UP) and not page.is_disabled(DOWN)
    for step in range(1, 7):
        _nudge_to(page, f"+{step}", UP)
    assert page.is_disabled(UP), "the + button is still pressable at +6"
    assert not page.is_disabled(DOWN), "the - button must still work at +6"
    for step in range(5, -1, -1):
        _nudge_to(page, f"+{step}" if step else "0", DOWN)
    assert not page.is_disabled(UP)
    for step in range(1, 7):
        _nudge_to(page, f"-{step}", DOWN)
    assert page.is_disabled(DOWN), "the - button is still pressable at -6"
    assert not page.is_disabled(UP)


def test_choosing_a_far_key_also_greys_out_the_button(page):
    _open(page, "Song A")                       # C major
    page.select_option("#key-select", "F# major")           # six steps away
    page.wait_for_function(
        "() => document.getElementById('semitone-readout').textContent === '+6'", timeout=20000)
    assert page.is_disabled(UP)


def test_going_back_to_the_original_key_wakes_the_buttons(page):
    _open(page, "Song A")
    page.select_option("#key-select", "F# major")
    page.wait_for_function(
        "() => document.getElementById('semitone-readout').textContent === '+6'", timeout=20000)
    page.click("#reset-key")
    page.wait_for_function(
        "() => document.getElementById('semitone-readout').textContent === '0'", timeout=20000)
    assert not page.is_disabled(UP) and not page.is_disabled(DOWN)


# --- the song and key live in the web address --------------------------------

def test_opening_a_song_puts_it_in_the_address(page, site):
    _open(page, "Song A")
    assert f"/song/{site['ids']['A']}" in page.url


def test_changing_key_puts_the_key_in_the_address(page):
    _open(page, "Song A")
    page.select_option("#key-select", "D major")
    page.wait_for_function(
        "() => document.getElementById('key-now').textContent.trim() === 'D major'", timeout=20000)
    page.wait_for_function("() => decodeURIComponent(location.hash).includes('D major')",
                           timeout=10000)


def test_reloading_keeps_the_song_and_the_key(page):
    """Found in the smoke test: a reload dumped you back at the list and lost
    the key you had chosen."""
    _open(page, "Song A")
    page.select_option("#key-select", "D major")
    page.wait_for_function(
        "() => document.getElementById('key-now').textContent.trim() === 'D major'", timeout=20000)
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('song-title').textContent === 'Song A'", timeout=20000)
    page.wait_for_function(
        "() => document.getElementById('key-now').textContent.trim() === 'D major'", timeout=20000)
    _sheet_shows(page, "and more words")


def test_back_returns_to_the_list_instead_of_leaving(page, site):
    """Found in the smoke test: the back button left the app altogether."""
    _open(page, "Song A")
    page.go_back()
    page.wait_for_selector("#song-list:not([hidden])", timeout=10000)
    assert page.is_hidden("#result-panel")
    assert page.url.startswith(site["base"]), f"left the app: {page.url}"


def test_back_once_is_enough_however_many_keys_you_tried(page):
    """Each key must not become its own step in the browser's history."""
    _open(page, "Song A")
    for key in ("D major", "E major", "Bb major"):
        page.select_option("#key-select", key)
        page.wait_for_function("k => document.getElementById('key-now').textContent.trim() === k",
                               arg=key, timeout=20000)
    page.go_back()
    page.wait_for_selector("#song-list:not([hidden])", timeout=10000)


def test_a_link_straight_to_a_song_in_a_key_works(page, site):
    """What a shared link or a bookmark has to do."""
    page.goto(f"{site['base']}/#/song/{site['ids']['A']}?key=D%20major",
              wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('song-title').textContent === 'Song A'", timeout=20000)
    page.wait_for_function(
        "() => document.getElementById('key-now').textContent.trim() === 'D major'", timeout=20000)
    _sheet_shows(page, "and more words")
    chords = page.eval_on_selector_all(
        "#chord-sheet .chunk b", "e => e.map(x => x.textContent.trim()).filter(Boolean)")
    assert "D" in chords, chords[:8]


def test_a_link_to_a_nudged_key_works_too(page, site):
    page.goto(f"{site['base']}/#/song/{site['ids']['A']}?nudge=-2", wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('semitone-readout').textContent === '-2'", timeout=20000)
    assert page.text_content("#key-now").strip() == "Bb major"


def test_a_link_to_a_song_that_is_gone_shows_the_list(page):
    page.goto(f"{page.url.split('#')[0]}#/song/999999", wait_until="networkidle")
    page.wait_for_selector("#song-list:not([hidden])", timeout=15000)
    assert page.is_hidden("#result-panel")


def test_the_list_has_a_plain_address_to_return_to(page):
    _open(page, "Song A")
    _back(page)
    page.wait_for_function("() => !location.hash.includes('/song/')", timeout=10000)



def test_a_slow_answer_for_the_old_song_cannot_paint_under_the_new_one(page, site):
    """Found over the public link on 2026-10-07: leaving a song while one of
    its sheet requests was still in flight let that sheet paint itself again,
    and the next song's title then appeared above it - "Walk With You" over
    You, Me, and Jesus's chords for about a fifth of a second.

    Clearing the sheet when a new song opens was not enough: the late reply
    simply drew itself back in. The request itself has to be disowned.
    """
    song_a, song_b = site["ids"]["A"], site["ids"]["B"]

    def slow(ms):
        def handler(route):
            time.sleep(ms / 1000)
            route.continue_()
        return handler

    # Song A's sheet is slow; Song B's details arrive first, its sheet last.
    page.route(re.compile(rf".*/api/songs/{song_a}/sheet"), slow(1500))
    page.route(re.compile(rf".*/api/songs/{song_b}$"), slow(600))
    page.route(re.compile(rf".*/api/songs/{song_b}/sheet"), slow(2500))

    page.click(".songs button:has-text('Song A')")
    page.wait_for_function("() => document.getElementById('song-title').textContent === 'Song A'",
                           timeout=20000)
    _back(page)                                   # A's sheet is still on its way
    page.click(".songs button:has-text('Song B')")

    seen = None
    for _ in range(60):
        state = page.evaluate("""() => ({
            title: document.getElementById('song-title').textContent,
            shown: !document.getElementById('result-panel').hidden
                   && !document.getElementById('chord-sheet').hidden,
            text: document.getElementById('chord-sheet').textContent
        })""")
        if state["shown"] and state["title"].startswith("Song B"):
            if "and more words" in state["text"]:
                seen = state["text"].strip()[:60]
                break
            if "is song two" in state["text"]:
                break                              # Song B's own sheet arrived
        page.wait_for_timeout(100)
    assert seen is None, f"Song A's sheet was shown under Song B's title: {seen!r}"


# --- drums off (2026-10-14) --------------------------------------------------

_PLAYER_SRC = "() => document.getElementById('player').src"


def _drums(page):
    return page.get_attribute("#drums-switch", "aria-checked")


def _open_d(page):
    _open(page, "Song D")
    page.wait_for_selector("#drums-switch:not([disabled])")


def test_a_song_without_a_drumless_version_greys_the_switch(page):
    _open(page, "Song A")
    assert page.is_disabled("#drums-switch")
    assert page.get_attribute("#drums-switch", "title") == "No drumless version yet"
    assert _drums(page) == "true"


def test_turning_drums_off_plays_the_drumless_version_and_says_so(page):
    _open_d(page)
    assert _drums(page) == "true", "every song opens with its drums"
    page.click("#drums-switch")
    assert _drums(page) == "false"
    page.wait_for_function(f"() => ({_PLAYER_SRC})().endsWith('semitones=0&drums=off')")
    page.wait_for_function(
        "() => document.getElementById('player-sub').textContent.includes('no drums')")
    page.wait_for_function("() => location.hash.endsWith('drums=off')")


def test_flipping_the_switch_keeps_your_place_and_keeps_playing(page):
    _open_d(page)
    page.click("#play-button")
    page.wait_for_function("() => document.getElementById('player').currentTime >= 1.5")
    page.click("#drums-switch")
    page.wait_for_function(
        "() => { const p = document.getElementById('player');"
        " return p.src.includes('drums=off') && !p.paused && p.currentTime >= 1.5; }",
        timeout=15000)


def test_drums_off_survives_a_key_change_and_back_to_original(page):
    _open_d(page)
    page.click("#drums-switch")
    page.select_option("#key-select", "D major")
    page.wait_for_function(
        f"() => {{ const s = ({_PLAYER_SRC})();"
        " return s.includes('semitones=2') && s.endsWith('drums=off'); }",
        timeout=30000)
    page.click("#reset-key")
    page.wait_for_function(f"() => ({_PLAYER_SRC})().endsWith('semitones=0&drums=off')",
                           timeout=15000)
    assert _drums(page) == "false"
    assert "drums=off" in page.url


def test_flipping_drums_right_after_choosing_a_key_plays_both_choices(page):
    """Review Focus 1: the latest choice wins, whatever order the replies
    come back in."""
    _open_d(page)
    page.select_option("#key-select", "E major")       # +4, settles for 600 ms
    page.click("#drums-switch")                         # before it settles
    page.wait_for_function(
        f"() => {{ const s = ({_PLAYER_SRC})();"
        " return s.includes('semitones=4') && s.endsWith('drums=off'); }",
        timeout=30000)
    page.wait_for_timeout(1500)                         # nothing older lands after it
    src = page.evaluate(_PLAYER_SRC)
    assert "semitones=4" in src and src.endswith("drums=off"), src


def test_a_new_drumless_key_shows_it_is_being_prepared(page):
    def slow(route):
        time.sleep(2.5)
        route.continue_()

    page.route(re.compile(r".*/audio\?semitones=-?[1-9]\d*&drums=off"), slow)
    _open_d(page)
    page.click("#drums-switch")
    page.select_option("#key-select", "F major")
    page.wait_for_selector("#player-bar.transposing", timeout=5000)
    assert "Preparing F major without drums" in page.text_content("#player-sub")
    page.wait_for_selector("#player-bar:not(.transposing)", timeout=30000)
    assert "no drums" in page.text_content("#player-sub")


def test_a_reload_keeps_drums_off(page):
    _open_d(page)
    page.click("#drums-switch")
    page.wait_for_function("() => location.hash.endsWith('drums=off')")
    page.reload(wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('drums-switch').getAttribute('aria-checked') === 'false'",
        timeout=20000)
    page.wait_for_function(f"() => ({_PLAYER_SRC})().endsWith('drums=off')", timeout=15000)


def test_opening_a_song_again_brings_the_drums_back(page):
    _open_d(page)
    page.click("#drums-switch")
    _back(page)
    _open_d(page)
    assert _drums(page) == "true"
    assert "drums=off" not in page.url


def test_a_link_to_drums_off_for_an_unprepared_song_plays_with_drums(page, site):
    """Review Focus 2: a shared link can outlive a take-down."""
    page.goto(f"{site['base']}/#/song/{site['ids']['A']}?drums=off", wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('song-title').textContent === 'Song A'", timeout=20000)
    page.wait_for_function(
        "() => { const p = document.getElementById('player');"
        " return p.getAttribute('src') && !p.src.includes('drums=off'); }", timeout=15000)
    assert page.is_disabled("#drums-switch")
    assert _drums(page) == "true"
    page.wait_for_function("() => !location.hash.includes('drums=off')", timeout=10000)


def test_a_link_with_a_nudge_and_drums_off_works(page, site):
    page.goto(f"{site['base']}/#/song/{site['ids']['D']}?nudge=-2&drums=off",
              wait_until="networkidle")
    page.wait_for_function(
        "() => document.getElementById('semitone-readout').textContent === '-2'", timeout=20000)
    page.wait_for_function(f"() => ({_PLAYER_SRC})().endsWith('semitones=-2&drums=off')",
                           timeout=30000)


def test_flipping_drums_sends_only_reads(page):
    sent = []
    page.on("request", lambda r: sent.append(r.method))
    _open_d(page)
    page.click("#drums-switch")
    page.wait_for_timeout(500)
    page.click("#drums-switch")
    page.wait_for_timeout(500)
    assert set(sent) == {"GET"}, sent


def test_flipping_drums_while_a_key_is_preparing_keeps_your_place(page):
    """Review finding 1: until the new audio's details arrive the player reads
    paused at 0:00, so a flip made while a key was still being prepared
    stopped the song and sent it back to the start."""
    def slow(route):
        time.sleep(2.5)
        route.continue_()

    page.route(re.compile(r".*/audio\?semitones=4"), slow)
    _open_d(page)
    page.click("#play-button")
    page.wait_for_function("() => document.getElementById('player').currentTime >= 1.5")
    page.select_option("#key-select", "E major")
    page.wait_for_selector("#player-bar.transposing", timeout=5000)   # E major is loading
    page.click("#drums-switch")
    page.wait_for_function(
        "() => { const p = document.getElementById('player');"
        " return p.src.endsWith('semitones=4&drums=off') && p.readyState >= 1; }",
        timeout=30000)
    page.wait_for_function(
        "() => { const p = document.getElementById('player');"
        " return !p.paused && p.currentTime >= 1.5; }", timeout=10000)


def test_a_song_opened_after_another_starts_from_the_top(page, site):
    """Found while fixing review finding 1: the position was read from the
    player before its audio changed, so a song opened after another one had
    played to two seconds began at two seconds."""
    _open(page, "Song A")
    page.click("#play-button")
    page.wait_for_function("() => document.getElementById('player').currentTime >= 2")
    _back(page)
    _open_d(page)
    page.wait_for_function(
        "id => { const p = document.getElementById('player');"
        " return p.src.includes('/api/songs/' + id + '/') && p.readyState >= 1; }",
        arg=site["ids"]["D"], timeout=15000)
    page.wait_for_timeout(300)
    state = page.evaluate("() => { const p = document.getElementById('player');"
                          " return {t: p.currentTime, paused: p.paused}; }")
    assert state["t"] < 0.5 and state["paused"], state


def test_instrumental_switch_keeps_key_drums_and_position(page):
    _open_d(page)
    page.click("#vocals-switch")
    page.select_option("#key-select", "D major")
    page.wait_for_function("""() => {
        const p = document.getElementById('player');
        return p.src.endsWith('semitones=2&vocals=off') && p.readyState >= 1;
    }""")
    page.click("#play-button")
    page.wait_for_function("() => document.getElementById('player').currentTime >= 1")
    page.click("#drums-switch")
    page.wait_for_function("""() => {
        const p = document.getElementById('player');
        return p.src.endsWith('semitones=2&drums=off&vocals=off') &&
               !p.paused && p.currentTime >= 1;
    }""")
    page.reload(wait_until="networkidle")
    assert page.get_attribute("#vocals-switch", "aria-checked") == "false"
    assert _drums(page) == "false"
    assert page.input_value("#key-select") == "D major"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click("#vocals-switch")
    page.wait_for_function(f"() => ({_PLAYER_SRC})().endsWith('semitones=2&drums=off')")
    _back(page)
    _open(page, "Song A")
    assert page.is_hidden("#vocals-switch")


def test_recording_mixes_voice_and_song_and_stays_local(page, tmp_path):
    # Two distinct tones let us check the actual download, not just button state.
    page.evaluate("""() => {
      navigator.mediaDevices.getUserMedia = async () => {
        const ctx = new AudioContext();
        await ctx.resume();
        const tone = ctx.createOscillator(), output = ctx.createMediaStreamDestination();
        tone.frequency.value = 880;
        tone.connect(output);
        tone.start();
        window.testMic = output.stream;
        return output.stream;
      };
    }""")
    writes = []
    page.on("request", lambda req: writes.append(req.url) if req.method != "GET" else None)
    _open_d(page)
    page.click("#vocals-switch")
    page.wait_for_function("() => document.getElementById('player').src.includes('vocals=off')")
    page.click("#record")
    page.wait_for_selector('#record[aria-pressed="true"]', timeout=5000)
    page.wait_for_function("() => document.getElementById('player').currentTime > 2")
    page.click("#record")
    page.wait_for_selector("#takes article")
    assert not page.evaluate("testMic.active")
    assert "instrumental" in page.inner_text("#take-list")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.reload(wait_until="networkidle")
    page.click("#my-takes")
    with page.expect_download() as pending:
        page.click("#take-list a")
    path = tmp_path / pending.value.suggested_filename
    pending.value.save_as(path)
    assert path.stat().st_size > 1000
    for frequency in (440, 880):
        probe = subprocess.run(
            ["ffmpeg", "-hide_banner", "-i", str(path), "-af",
             f"bandpass=f={frequency}:width_type=h:w=8,volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, check=True)
        level = re.search(r"mean_volume: (-?[0-9.]+) dB", probe.stderr)
        assert level and float(level[1]) > -40, probe.stderr
    page.on("dialog", lambda prompt: prompt.accept())
    page.click("#take-list button:has-text('Delete')")
    page.wait_for_selector("#take-list article", state="detached")
    assert not writes


def test_mic_denial_keeps_playback_available(page):
    page.evaluate("""() => {
      navigator.mediaDevices.getUserMedia = () => Promise.reject(new DOMException('', 'NotAllowedError'));
    }""")
    _open_d(page)
    page.click("#record")
    page.wait_for_selector("#record-status:has-text('settings')")
    assert page.inner_text("#record") == "Record"
    page.click("#play-button")
    page.wait_for_function("() => document.getElementById('player').currentTime > 0.2")


def test_cancel_during_mic_prompt_releases_late_permission(page):
    page.evaluate("""() => {
      navigator.mediaDevices.getUserMedia = () => new Promise(resolve => {
        window.allowMic = () => {
          const ctx = new AudioContext();
          window.lateMic = ctx.createMediaStreamDestination().stream;
          resolve(lateMic);
        };
      });
    }""")
    _open_d(page)
    page.click("#record")
    page.wait_for_function("() => !!window.allowMic")
    page.click("#record")
    page.evaluate("allowMic()")
    page.wait_for_function("() => !lateMic.active")
    assert page.inner_text("#record") == "Record"
    assert page.evaluate("document.getElementById('player').paused")


def test_mic_interruption_and_storage_failure_keep_download(page):
    page.evaluate("""() => {
      Object.defineProperty(window, 'indexedDB', {value: null});
      navigator.mediaDevices.getUserMedia = async () => {
        const ctx = new AudioContext();
        await ctx.resume();
        window.mic = ctx.createMediaStreamDestination().stream;
        return mic;
      };
    }""")
    _open_d(page)
    page.click("#record")
    page.wait_for_function("() => document.getElementById('player').currentTime > 1")
    page.evaluate("mic.getAudioTracks()[0].dispatchEvent(new Event('ended'))")
    page.wait_for_selector("#take-list a")
    assert "Microphone disconnected" in page.inner_text("#take-note")
    assert "Download before closing" in page.inner_text("#take-note")
    assert not page.evaluate("mic.active")
    page.click("#close-takes")
    page.click("#my-takes")
    page.wait_for_selector("#take-list a")


def _sync_test_mic(page, output_latency, base_latency, input_latency, simulated_mic_lag=None):
    # Fake device telemetry, but use real Web Audio, MediaRecorder, and a
    # synthetic source. No microphone permission or actual device is required.
    page.evaluate("""args => {
      const proto = AudioContext.prototype;
      Object.defineProperty(proto, "outputLatency", {get: () => args[0], configurable: true});
      Object.defineProperty(proto, "baseLatency", {get: () => args[1], configurable: true});
      const makeDelay = proto.createDelay;
      proto.createDelay = function(max) {
        window.testDelay = makeDelay.call(this, max);
        return testDelay;
      };
      navigator.mediaDevices.getUserMedia = async () => {
        const ctx = new AudioContext();
        await ctx.resume();
        const osc = ctx.createOscillator(), out = ctx.createMediaStreamDestination();
        osc.frequency.value = 880;
        const gate = ctx.createGain();
        gate.gain.value = args[3] === null ? 1 : 0;
        osc.connect(gate).connect(out);
        osc.start();
        if (args[3] !== null) {
          document.getElementById("player").addEventListener("playing", () => {
            gate.gain.setValueAtTime(1, ctx.currentTime + args[3]);
          }, {once: true});
        }
        const track = out.stream.getAudioTracks()[0];
        Object.defineProperty(track, "getSettings", {value: () => ({latency: args[2]})});
        window.syncTestMic = out.stream;
        return out.stream;
      };
    }""", [output_latency, base_latency, input_latency, simulated_mic_lag])


def _saved_take_meta(page):
    return page.evaluate("""() => new Promise((resolve, reject) => {
      const req = indexedDB.open("weddingsong-takes", 1);
      req.onerror = () => reject(req.error);
      req.onsuccess = () => {
        const db = req.result;
        const rows = db.transaction("takes", "readonly").objectStore("takes").getAll();
        rows.onsuccess = () => {
          const take = rows.result[0];
          db.close();
          resolve({ms: take.syncMs, mode: take.syncMode});
        };
        rows.onerror = () => reject(rows.error);
      };
    })""")


def test_recording_compensation_uses_device_latency_and_delays_only_saved_music(page, tmp_path):
    import numpy as np

    _sync_test_mic(page, 0.12, 0.03, 0.05, simulated_mic_lag=0.20)
    _open_d(page)
    page.click("#record")
    page.wait_for_selector('#record[aria-pressed="true"]')
    assert abs(page.evaluate("testDelay.delayTime.value") - 0.20) < 0.001
    page.wait_for_function("document.getElementById('player').currentTime > 2")
    page.click("#record")
    page.wait_for_selector("#takes article")
    assert not page.evaluate("syncTestMic.active")
    assert _saved_take_meta(page) == {"ms": 200, "mode": "estimated"}
    with page.expect_download() as pending:
        page.click("#take-list a")
    path = tmp_path / pending.value.suggested_filename
    pending.value.save_as(path)
    # Decode the actual file. The synthetic mic emits an 880 Hz tone 200 ms
    # after the undelayed player starts; its first tone should be close to the
    # compensated 440 Hz backing onset, within scheduler/codec tolerance.
    rate = 8000
    raw = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(path),
        "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"
    ])
    pcm = np.frombuffer(raw, dtype="<f4")
    n = rate // 50  # 20 ms, Hann weighting rejects the other tone.
    frames = pcm[:len(pcm)//n*n].reshape(-1, n) * np.hanning(n)
    def extent(freq):
        amplitude = np.abs(frames @ np.exp(-2j*np.pi*freq*np.arange(n)/rate))
        hits = np.flatnonzero(amplitude > 0.18 * amplitude.max())
        return hits[0] / 50, hits[-1] / 50
    music_start, music_end = extent(440)
    mic_start, mic_end = extent(880)
    assert abs(music_start - mic_start) <= 0.10, (music_start, mic_start)
    # The 200 ms delay must not lop off the backing track when Stop is tapped.
    assert music_end - music_start >= 1.85
    assert abs(music_end - mic_end) <= 0.12


@pytest.mark.parametrize("output,base,input_,expected,mode", [
    (0, 0, None, 160, "fallback"),
    (0.04, 0.01, None, 130, "partial"),
    (0.65, 0.04, 0.55, 750, "estimated"),
])
def test_recording_sync_fallback_partial_and_cap(page, output, base, input_, expected, mode):
    _sync_test_mic(page, output, base, input_)
    _open_d(page)
    page.click("#record")
    page.wait_for_selector('#record[aria-pressed="true"]')
    assert abs(page.evaluate("testDelay.delayTime.value") * 1000 - expected) < 1
    page.wait_for_function("document.getElementById('player').currentTime > 0.5")
    page.click("#record")
    page.wait_for_selector("#takes article")
    assert not page.evaluate("syncTestMic.active")
    assert _saved_take_meta(page) == {"ms": expected, "mode": mode}


def test_tunerange_library_search_and_original_order(page):
    assert page.title() == "Singerist | Your music. Your key."
    assert page.locator("#song-list .song-name").all_text_contents() == [
        "Song A", "Song B", "Song C", "Song D"]
    assert page.locator("#song-count").inner_text() == "4 songs"
    search = page.locator("#song-search")
    search.fill("band b")
    assert page.locator("#song-list .song-name").all_text_contents() == ["Song B"]
    assert page.locator("#song-count").inner_text() == "1 of 4 songs"
    search.fill("A minor")
    assert page.locator("#song-list .song-name").all_text_contents() == ["Song C"]
    search.fill("nothing matches")
    assert page.locator("#song-search-empty").is_visible()
    assert page.locator("#song-list").is_hidden()
    page.locator("#clear-search").click()
    assert search.input_value() == ""
    assert page.locator("#song-list .song-name").count() == 4
    search.fill("Song D")
    _open(page, "Song D")
    assert page.locator(".singerist-header").is_hidden()
    assert page.locator("#empty-panel").is_hidden()
    assert page.locator("#key-select").is_visible()
    _back(page)
    assert page.locator("#song-search").input_value() == "Song D"
    page.locator("#clear-search").click()
    assert page.locator("#song-list .song-name").count() == 4


@pytest.mark.parametrize("width", [320, 390, 768, 1440])
def test_tunerange_responsive_home(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
    assert page.locator("#browse-songs").is_visible()
    page.locator("#browse-songs").click()
    assert page.locator("#song-search").evaluate("(e) => document.activeElement === e")
    assert page.locator("#song-list .song-name").count() == 4


def test_tunerange_handles_empty_and_failed_library(page, site):
    page.route("**/api/songs", lambda route: route.fulfill(status=503))
    page.reload()
    sync_api.expect(page.locator("#empty-error")).to_be_visible()
    assert page.locator("#retry-library").is_visible()
    assert page.locator("#library-loading").is_hidden()
    page.unroute("**/api/songs")
    page.route("**/api/songs", lambda route: route.fulfill(json={"songs": []}))
    page.locator("#retry-library").click()
    sync_api.expect(page.locator("#song-list-empty")).to_be_visible()
    assert page.locator("#song-count").inner_text() == "0 songs"
    assert page.locator("#empty-error").is_hidden()
    assert page.locator("#song-search-empty").is_hidden()

def test_tunerange_shares_the_song_workspace_palette(page):
    home_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    home_key = page.locator(".song-key").first.evaluate("(e) => [getComputedStyle(e).color, getComputedStyle(e).backgroundColor]")
    assert page.locator(".singerist-brand").inner_text() == "Singerist."
    assert home_bg == "rgb(250, 249, 245)"
    assert home_key == ["rgb(168, 73, 42)", "rgb(247, 233, 225)"]
    _open(page, "Song A")
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == home_bg
    assert page.locator("#play-button").evaluate("(e) => getComputedStyle(e).backgroundColor") == "rgb(201, 100, 66)"
    assert page.locator(".singerist-header").is_hidden()

def test_import_preview_checks_source_without_network_or_mutation(page):
    requests = []
    page.on("request", lambda req: requests.append((req.method, req.url)))
    page.locator("#import-check").click()
    assert "Choose a supported" in page.locator("#import-status").inner_text()
    page.locator("#import-audio").set_input_files({"name": "not-a-song.exe", "mimeType": "application/octet-stream", "buffer": b"hello"})
    assert "Choose an MP3" in page.locator("#import-status").inner_text()
    page.locator("#import-audio").set_input_files({"name": "practice.mp3", "mimeType": "audio/mpeg", "buffer": b"test"})
    assert page.locator("#import-file-name").inner_text() == "practice.mp3"
    page.locator("#import-check").click()
    assert "verified when imports are enabled" in page.locator("#import-status").inner_text()
    page.locator("#import-youtube-tab").click()
    assert page.locator("#import-file-panel").is_hidden()
    field = page.locator("#import-youtube-url")
    for url, response in [
        ("https://youtube.com/playlist?list=abc", "Playlists aren't supported"),
        ("https://www.youtube.com/watch?v=ClBnyXq-AB0&list=abc", "No download started"),
        ("https://music.youtube.com/watch?v=ClBnyXq-AB0&list=LM", "No download started"),
        ("https://youtube.com.evil.example/watch?v=ClBnyXq-AB0", "Use an HTTPS link"),
        ("https://www.youtube.com/live/ClBnyXq-AB0", "Live stream links aren't supported"),
        ("https://youtu.be/ClBnyXq-AB0", "No download started"),
        ("https://www.youtube.com/watch?v=ClBnyXq-AB0", "No download started"),
    ]:
        field.fill(url)
        page.locator("#import-check").click()
        assert response in page.locator("#import-status").inner_text()
    assert requests == []
    _open(page, "Song A")
    assert page.locator("#song-import").is_hidden()
    assert page.locator("#key-select").is_visible()

@pytest.mark.parametrize("width", [320, 390, 768, 1440])
def test_import_preview_layout(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
    original_hash = page.evaluate("location.hash")
    page.locator(".import-primary").click()
    assert page.evaluate("location.hash") == original_hash
    assert page.locator("#import-drop").is_visible()
    page.locator("#import-youtube-tab").click()
    assert page.locator("#import-youtube-url").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
