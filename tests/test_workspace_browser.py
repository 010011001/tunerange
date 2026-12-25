"""Verify the guest and account views in Chromium without media or live credentials."""
import socket
import subprocess
import threading
import time
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from tunerange.app import create_app
from tunerange import db
from tunerange.theory.notes import parse_key
from tunerange.theory.chords import ChordSegment, parse_jams
from tunerange.auth import AuthConfig, ORIGIN, SESSION
from tunerange.config import Settings

playwright = pytest.importorskip('playwright.sync_api')
uvicorn = pytest.importorskip('uvicorn')

@pytest.mark.parametrize('width', [360, 1280])
def test_guest_to_workspace(tmp_path, width):
    app = create_app(Settings(data_dir=tmp_path, owner_key='test-only-owner'), AuthConfig(True, 'https://test.supabase.co', 'sb_publishable_test'), private_enabled=False)
    # Complete a mocked provider callback using the actual app session store.
    client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    client.get('/auth/google')
    with patch('tunerange.auth.exchange_google', return_value='1f32dddc-d1e6-41a0-88ee-9bbbadbc5683'):
        assert client.get('/auth/callback?code=fixture').status_code == 303
    token = client.cookies.get(SESSION)
    conn = app.state.conn
    for uid, title in [('1f32dddc-d1e6-41a0-88ee-9bbbadbc5683','Account A test song'), ('c15c7b8b-56f9-49c2-9804-dfd1b15ebaaa','Account B test song'), (None,'Legacy test song')]:
        song = db.create_song(conn,title,'upload','fixture',user_id=uid)
        db.set_song_status(conn,song,'ready')
        db.save_chords(conn, song, [ChordSegment(0, 2, parse_jams('C'))])
        db.set_detected_key(conn,song,parse_key('C major'),.9)
        with conn:
            conn.execute(
                "UPDATE songs SET lrclib_id=123, artist='Account A', track=?, duration_s=200,"
                " lyrics=?, lyrics_source='lrclib', lyrics_source_id='123', lyrics_confirmed=1"
                " WHERE id=?",
                (title, 'Automatically found lyrics' if title == 'Account A test song' else None, song),
            )
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
    cert, key = tmp_path/'cert.pem', tmp_path/'key.pem'
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=localhost','-keyout',str(key),'-out',str(cert)], check=True, capture_output=True)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning', ssl_certfile=str(cert), ssl_keyfile=str(key)))
    thread = threading.Thread(target=server.run, daemon=True); thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(.05)
        base = f'https://localhost:{port}'
        with playwright.sync_playwright() as pw:
            with pw.chromium.launch() as browser:
                context = browser.new_context(viewport={'width':width,'height':900}, ignore_https_errors=True)
                page = context.new_page()
                page.route('https://fonts.googleapis.com/**', lambda route: route.abort())
                page.route('https://fonts.gstatic.com/**', lambda route: route.abort())
                errors=[]; page.on('pageerror', lambda err: errors.append(str(err)))
                page.goto(base, wait_until='domcontentloaded')
                assert page.get_by_role('link',name='Continue with Google',exact=True).last.is_visible()
                assert page.locator('#song-import').count() == 0
                assert page.locator('#key-select').count() == 0
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert page.request.get(base+'/api/songs').status == 401
                context.add_cookies([{'name':SESSION,'value':token,'url':base,'secure':True,'httpOnly':True,'sameSite':'Lax'}])
                page.reload(wait_until='domcontentloaded')
                assert page.get_by_text('Signed in', exact=True).is_visible()
                assert page.get_by_role('heading',name='Welcome to your workspace.').is_visible()
                assert page.locator('#song-import').is_visible()
                assert page.get_by_role('button',name='Explore songs').is_visible()
                page.get_by_role('button',name='Account A test song',exact=False).wait_for(state='visible')
                assert page.get_by_text('Account B test song',exact=True).count()==0
                assert page.get_by_text('Legacy test song',exact=True).count()==0
                own=page.request.get(base+'/api/songs').json()['songs'][0]['id']
                page.get_by_role('button',name='Account A test song',exact=False).click()
                page.locator('#song-title').wait_for(state='visible')
                playwright.expect(page.locator('#lyrics-display')).to_have_text('Automatically found lyrics')
                assert page.locator('#lyrics-display').is_visible()
                assert not page.locator('#lyrics-tools').evaluate('(node) => node.open')
                assert '/song/'+own in page.url
                page.reload(wait_until='domcontentloaded')
                page.locator('#song-title').wait_for(state='visible')
                playwright.expect(page.locator('#lyrics-display')).to_have_text('Automatically found lyrics')
                assert page.locator('#song-title').text_content()=='Account A test song'
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert page.request.get(base+'/api/songs').status == 200
                assert page.get_by_text('View lyrics on LRCLIB', exact=False).count() == 0
                assert page.locator('#lyrics-display').is_visible()
                assert page.locator('#lyrics-search').count() == 0
                page.locator('#lyrics-tools summary').click()
                assert page.locator('#lyrics-file').is_visible()
                assert page.get_by_text('Lyrics not matching? Edit them below or upload a lyrics file.', exact=True).is_visible()
                assert page.get_by_label('Upload a lyrics file (TXT, LRC, or Singerist Karaoke JSON)').is_visible()
                page.locator('#lyrics-file').set_input_files({
                    'name': 'lyrics.json', 'mimeType': 'application/json',
                    'buffer': b'[{"t":0,"text":"First","words":[]},{"t":2,"text":"Second"}]'
                })
                playwright.expect(page.locator('#lyrics-input')).to_have_value('First\nSecond')
                page.locator('#lyrics-file').set_input_files({
                    'name': 'test.lrc', 'mimeType': 'text/plain', 'buffer': b'[ar:Fixture]\n[00:02.00]Test line'
                })
                playwright.expect(page.locator('#lyrics-input')).to_have_value('Test line')
                page.locator('#lyrics-apply').click()
                page.locator('#lyrics-display').wait_for()
                page.get_by_label('Up one semitone').click()
                playwright.expect(page.locator('#chord-chart .chord')).to_have_text('Db')
                assert page.locator('#lyrics-display').text_content() == 'Test line'
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                with conn:
                    conn.execute(
                        "UPDATE songs SET lyrics=?, lrclib_id=NULL, lyrics_source=NULL,"
                        " lyrics_source_id=NULL, lyrics_confirmed=0"
                        " WHERE id IN (SELECT song_id FROM song_owners WHERE public_id=?)",
                        ('Saved words', own),
                    )
                page.reload(wait_until='domcontentloaded')
                playwright.expect(page.locator('#lyrics-display')).to_have_text('Saved words')
                assert page.locator('#lyrics-display').is_visible()
                assert page.locator('#lyrics-input').is_hidden()
                # Plain text cannot be assigned a chord position without alignment data.
                assert page.locator('#chord-reference').is_visible()
                assert page.locator('#lyrics-reading .alignment-note').is_visible()
                assert page.locator('#chord-sheet').is_hidden()
                # A pre-aligned sheet uses the original chord-over-word presentation.
                song_row = conn.execute("SELECT song_id FROM song_owners WHERE public_id=?", (own,)).fetchone()
                db.save_sheet(conn, song_row[0], "C\nFixture text")
                page.reload(wait_until='domcontentloaded')
                paired = page.locator('#chord-sheet .chunk').filter(has_text='Fixture text')
                playwright.expect(paired).to_be_visible()
                page.get_by_role('button',name='Back to original').click()
                playwright.expect(paired.locator('b')).to_have_text('C')
                assert paired.locator('b').bounding_box()['y'] < paired.bounding_box()['y'] + paired.bounding_box()['height'] / 2
                assert page.locator('#chord-reference').is_hidden()
                assert page.locator('#lyrics-reading').is_hidden()
                page.get_by_label('Up one semitone').click()
                playwright.expect(paired.locator('b')).to_have_text('Db')
                assert page.locator('#lyrics-reading').is_hidden()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                # Removing the prepared sheet returns to the clearly labeled fallback.
                with conn:
                    conn.execute("DELETE FROM sheets WHERE song_id=?", (song_row[0],))
                page.reload(wait_until='domcontentloaded')
                playwright.expect(page.locator('#lyrics-reading')).to_be_visible()
                assert page.locator('#chord-reference').is_visible()
                assert not errors, errors
                context.clear_cookies()
                page.reload(wait_until='domcontentloaded')
                assert page.locator('#song-import').count() == 0
                assert page.request.get(base+'/api/songs/123/audio?semitones=2').status == 401
    finally:
        server.should_exit=True; thread.join(10)
