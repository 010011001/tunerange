"""The page in a real browser - what string checks on app.js cannot see.

Every case here is a defect the final review found by driving the shipped
page at phone width. Skipped where Playwright is not installed (the
production venv has none); run with a venv that has it:

    <venv-with-playwright>/bin/python -m pytest tests/test_browser.py
"""
import socket
import threading
import time

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from weddingsong import db                                   # noqa: E402
from weddingsong.app import create_app                       # noqa: E402
from weddingsong.config import Settings                      # noqa: E402
from weddingsong.theory.chords import ChordSegment, parse_jams  # noqa: E402
from weddingsong.theory.notes import parse_key               # noqa: E402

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
SHEET_B = "G       D\nbravoword is song two"


def _seed(conn, title, position, sheet):
    song_id = db.create_song(conn, title, "url", title)
    db.save_chords(conn, song_id, [ChordSegment(0.0, 2.0, parse_jams("C")),
                                   ChordSegment(2.0, 4.0, parse_jams("G"))])
    db.set_detected_key(conn, song_id, parse_key("C major"), 0.9)
    db.set_song_status(conn, song_id, "ready")
    db.set_song_position(conn, song_id, position)
    db.save_sheet(conn, song_id, sheet)
    return song_id


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path_factory.mktemp("data")))
    settings = Settings()
    mp.setattr("weddingsong.ingest.settings", settings)
    app = create_app(settings)
    conn = app.state.conn
    ids = {"A": _seed(conn, "Song A", 1, SHEET_A), "B": _seed(conn, "Song B", 2, SHEET_B)}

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
               "conn": conn, "ids": ids}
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


def test_the_paste_box_starts_empty_for_each_song(page):
    """Review I5: text typed on one song was still in the box on the next,
    one click from replacing that song's checked sheet."""
    _open(page, "Song A")
    page.click("#sheet-paste summary")
    page.fill("#sheet-text", "C\nmeant for song A")
    _back(page)
    _open(page, "Song B")
    assert page.input_value("#sheet-text") == ""


def test_replacing_a_sheet_asks_first(page, site):
    conn, song_a = site["conn"], site["ids"]["A"]
    _open(page, "Song A")
    _sheet_shows(page, "and more words")
    page.click("#sheet-paste summary")
    page.fill("#sheet-text", "D\nreplacement text")

    asked = []
    page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    page.click("#sheet-save")
    page.wait_for_timeout(500)
    assert asked, "saving over an existing sheet must ask first"
    assert db.get_sheet(conn, song_a) == SHEET_A, "declining must leave the sheet alone"
