import base64
import hashlib
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from tunerange.app import create_app
from tunerange.auth import AuthConfig, ORIGIN, SESSION, VERIFIER, exchange_google
from tunerange.config import Settings

CONFIG = AuthConfig(True, 'https://singeristtest.supabase.co', 'sb_publishable_test')
USER = '1f32dddc-d1e6-41a0-88ee-9bbbadbc5683'

@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path), CONFIG), base_url=ORIGIN, follow_redirects=False) as c:
        yield c


def test_disabled_without_credentials(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path), AuthConfig()), base_url=ORIGIN, follow_redirects=False) as c:
        assert c.get('/api/auth/me').json() == {'enabled': False, 'signed_in': False}
        assert c.get('/auth/google').headers['location'] == ORIGIN + '/?auth=unavailable'
        assert 'Google sign-in is being set up' in c.get('/').text
        assert not (tmp_path/'auth-sessions.db').exists()


def test_only_https_supabase_public_key_allowed():
    assert CONFIG.ready
    for url,key in [('http://example.supabase.co','sb_publishable_test'), ('https://evil.example','sb_publishable_test'), ('https://example.supabase.co:invalid','sb_publishable_test'), ('https://example.supabase.co','sb_secret_test'), ('https://example.supabase.co/path','sb_publishable_test')]:
        assert not AuthConfig(True,url,key).ready
    assert not AuthConfig(False, CONFIG.url, CONFIG.public_key).ready


def test_pkce_and_cookie_security(client):
    r = client.get('/auth/google')
    assert r.status_code == 303
    q = parse_qs(urlsplit(r.headers['location']).query)
    assert q['provider'] == ['google'] and q['redirect_to'] == [ORIGIN+'/auth/callback']
    assert q['code_challenge_method'] == ['s256']
    verifier = client.cookies.get(VERIFIER)
    assert q['code_challenge'] == [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')]
    assert all(x in r.headers['set-cookie'].lower() for x in ['secure','httponly','samesite=lax','path=/'])
    assert r.headers['cache-control']=='private, no-store'


def test_callback_needs_pkce_cookie(client,monkeypatch):
    def never(*args): raise AssertionError('No exchange without verifier')
    monkeypatch.setattr('tunerange.auth.exchange_google',never)
    assert client.get('/auth/callback?code=fake').headers['location'] == ORIGIN+'/?auth=failed'
    assert not client.get('/api/auth/me').json()['signed_in']


def test_login_is_not_owner_and_signout_csrf(client,monkeypatch):
    client.get('/auth/google'); verifier=client.cookies.get(VERIFIER)
    def verify(config,code,provided):
        assert (config,code,provided)==(CONFIG,'one-time-code',verifier)
        return USER
    monkeypatch.setattr('tunerange.auth.exchange_google',verify)
    r=client.get('/auth/callback?code=one-time-code')
    assert r.headers['location']==ORIGIN+'/'
    assert client.cookies.get(SESSION) and not client.cookies.get(VERIFIER)
    assert 'httponly' in r.headers.get_list('set-cookie')[-1].lower()
    assert client.get('/api/auth/me').json()['signed_in']
    assert 'Sign out' in client.get('/').text
    assert client.patch('/api/songs/0',json={}).status_code==403
    assert client.post('/auth/logout',headers={'Origin':'https://not-singerist.example'}).status_code==403
    assert client.get('/api/auth/me').json()['signed_in']
    assert client.post('/auth/logout',headers={'Origin':ORIGIN}).status_code==303
    assert not client.get('/api/auth/me').json()['signed_in']
    assert client.get('/auth/callback?code=one-time-code').headers['location']==ORIGIN+'/?auth=failed'


def test_provider_failure_does_not_authenticate(client,monkeypatch):
    client.get('/auth/google')
    def fail(*args): raise ValueError('invalid authorization')
    monkeypatch.setattr('tunerange.auth.exchange_google',fail)
    assert client.get('/auth/callback?code=failed').headers['location']==ORIGIN+'/?auth=failed'
    assert not client.get('/api/auth/me').json()['signed_in']


def test_server_exchange_verifies_user_endpoint(monkeypatch):
    calls=[]
    def handler(request):
        calls.append(request)
        if request.url.path.endswith('/token'):
            assert request.url.params['grant_type']=='pkce'
            assert b'code_verifier' in request.content and b'auth_code' in request.content
            return httpx.Response(200,json={'access_token':'test-access','refresh_token':'never-store'})
        assert request.headers['Authorization']=='Bearer test-access'
        assert request.url.path.endswith('/user')
        return httpx.Response(200,json={'id':USER,'app_metadata':{'provider':'google'}})
    original=httpx.Client
    monkeypatch.setattr('tunerange.auth.httpx.Client',lambda **kw:original(transport=httpx.MockTransport(handler),**kw))
    assert exchange_google(CONFIG,'code','verifier')==USER
    assert len(calls)==2


GATED_PATHS = ("/api/songs", "/api/songs/123", "/api/songs/123/chords?semitones=2",
               "/api/songs/123/sheet?target_key=D+major", "/api/songs/123/audio?semitones=2",
               "/api/jobs/example", "/api/transpositions/example")

def assert_guest(client):
    page = client.get('/')
    assert page.status_code == 200
    assert 'Find your key.' in page.text
    assert 'Sign in to unlock the transposition workspace' in page.text
    for control in ('id="song-import"', 'id="song-list"', 'id="key-select"', '<audio', '/static/app.js?', 'Sign out'):
        assert control not in page.text, control
    assert 'no-store' in page.headers['cache-control']
    for path in GATED_PATHS:
        for method in ('GET', 'HEAD'):
            r = client.request(method, path)
            assert r.status_code == 401, (method, path)
            assert 'no-store' in r.headers['cache-control']
            assert r.headers['cloudflare-cdn-cache-control'] == 'no-store'

def test_workspace_is_not_rendered_or_accessible_to_guests(client):
    assert_guest(client)
    client.cookies.set(SESSION, 'a' * 43)  # forged opaque token
    assert_guest(client)

def test_real_session_changes_page_and_unlocks_reads_not_writes(client, monkeypatch):
    from tunerange import db
    from tunerange.theory.notes import parse_key
    conn = client.app.state.conn
    song = db.create_song(conn, 'Workspace fixture', 'upload', 'fixture', user_id=USER)
    db.set_detected_key(conn, song, parse_key('C major'), 0.9)
    db.set_song_status(conn, song, 'ready')
    song = db.song_ownership(conn, song)['public_id']
    assert_guest(client)
    client.get('/auth/google')
    monkeypatch.setattr('tunerange.auth.exchange_google', lambda *args: USER)
    assert client.get('/auth/callback?code=test').status_code == 303
    html = client.get('/').text
    for control in ('your workspace.', 'Sign out', 'Signed in', 'id="song-import"', 'id="song-list"', 'id="key-select"', '/static/app.js?'):
        assert control in html, control
    assert 'Continue with Google' not in html
    assert client.get('/api/songs').status_code == 200
    r = client.get(f'/api/songs/{song}/chords?semitones=2')
    assert r.status_code == 200 and r.json()['semitones'] == 2
    assert 'no-store' in r.headers['cache-control']
    assert client.get(f'/api/songs/{song}/audio?semitones=2').status_code == 409 # no media
    assert client.post('/api/songs/url', json={'url':'https://example.invalid'}).status_code == 403
    assert client.patch(f'/api/songs/{song}', json={'title':'Changed'}).status_code == 403
    assert client.post('/auth/logout',headers={'Origin':ORIGIN}).status_code==303
    assert_guest(client)

def test_expired_session_cannot_open_workspace(client, monkeypatch):
    import sqlite3
    client.get('/auth/google')
    monkeypatch.setattr('tunerange.auth.exchange_google', lambda *args: USER)
    client.get('/auth/callback?code=test')
    with sqlite3.connect(client.app.state.user_sessions.path) as c:
        c.execute('UPDATE sessions SET expires=0')
    assert_guest(client)

def test_auth_unavailable_fails_closed(tmp_path):
    with TestClient(create_app(Settings(data_dir=tmp_path), AuthConfig()), base_url=ORIGIN) as c:
        assert 'id="song-import"' not in c.get('/').text
        for path in GATED_PATHS:
            assert c.get(path).status_code == 401
