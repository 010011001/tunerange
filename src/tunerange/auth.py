"""Optional Google sign-in via a dedicated Supabase project, using PKCE.

Never grants owner rights or enables uploads. No Google/Supabase tokens are
stored in the browser or persisted. Only an opaque, expiring app session is.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

ORIGIN = 'https://singerist.com'
CALLBACK = ORIGIN + '/auth/callback'
SESSION = '__Host-singerist-session'
VERIFIER = '__Host-singerist-pkce'
SESSION_SECONDS = 24 * 60 * 60
COOKIE_FLAGS = {'secure': True, 'httponly': True, 'samesite': 'lax', 'path': '/'}
TOKEN_RE = re.compile(r'^[A-Za-z0-9_-]{43,128}$')


@dataclass(frozen=True)
class AuthConfig:
    enabled: bool = False
    url: str = ''
    public_key: str = ''

    @property
    def ready(self) -> bool:
        try:
            u = urlsplit(self.url)
            has_port = u.port is not None
        except ValueError:
            return False
        if not (self.enabled and u.scheme == 'https' and re.fullmatch(r'[a-z0-9]+\.supabase\.co', u.hostname or '') and not (u.username or u.password or u.query or u.fragment or has_port) and u.path in ('', '/')):
            return False
        if self.public_key.startswith('sb_publishable_'):
            return True
        # Legacy anon JWTs are valid public credentials; NEVER accept a service-role key.
        try:
            import json
            payload = self.public_key.split('.')[1]
            role = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4))).get('role')
            return role == 'anon'
        except (IndexError, ValueError, TypeError, AttributeError):
            return False

    @classmethod
    def load(cls) -> 'AuthConfig':
        path = Path(__file__).resolve().parents[2] / '.env'
        env = dotenv_values(path, interpolate=False) if path.is_file() else {}
        def value(name):
            return os.environ.get(name, env.get(name) or '')
        return cls(value('SINGERIST_AUTH_ENABLED').lower() in ('1', 'true', 'yes'), value('SUPABASE_URL').rstrip('/'), value('SUPABASE_ANON_KEY'))


def _private(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def _redirect(path='/'):
    return _private(RedirectResponse(ORIGIN + path, status_code=303))


def _clear(response, name):
    response.delete_cookie(name, **COOKIE_FLAGS)


def _digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


class UserSessions:
    def __init__(self, path: Path, config: AuthConfig):
        self.path = path
        self.config = config
        if self.config.ready:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            except FileExistsError:
                if path.is_symlink() or not path.is_file():
                    raise ValueError('Invalid auth database')
            path.chmod(0o600)
            with closing(sqlite3.connect(path)) as c, c:
                c.execute('CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires INTEGER NOT NULL)')
                c.execute('DELETE FROM sessions WHERE expires <= ?', (int(time.time()),))

    def user(self, request: Request) -> str | None:
        token = request.cookies.get(SESSION, '')
        if not self.config.ready or not TOKEN_RE.fullmatch(token):
            return None
        with closing(sqlite3.connect(self.path)) as c:
            row = c.execute('SELECT user_id FROM sessions WHERE token_hash=? AND expires>?', (_digest(token), int(time.time()))).fetchone()
        return row[0] if row else None

    def remove(self, request: Request):
        token = request.cookies.get(SESSION, '')
        if self.config.ready and TOKEN_RE.fullmatch(token):
            with closing(sqlite3.connect(self.path)) as c, c:
                c.execute('DELETE FROM sessions WHERE token_hash=?', (_digest(token),))

    def create(self, user_id: str, request: Request) -> str:
        self.remove(request)
        token = secrets.token_urlsafe(32)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute('DELETE FROM sessions WHERE expires<=?', (int(time.time()),))
            c.execute('INSERT INTO sessions VALUES (?,?,?)', (_digest(token), user_id, int(time.time()) + SESSION_SECONDS))
        return token


def exchange_google(config: AuthConfig, code: str, verifier: str) -> str:
    """Exchange the one-time code, then independently verify the user with Auth."""
    headers = {'apikey': config.public_key, 'Accept': 'application/json'}
    with httpx.Client(timeout=10, follow_redirects=False) as client:
        res = client.post(config.url + '/auth/v1/token', params={'grant_type': 'pkce'}, headers=headers, json={'auth_code': code, 'code_verifier': verifier})
        res.raise_for_status()
        token = res.json()['access_token']
        if not isinstance(token, str) or not token:
            raise ValueError('Missing access token')
        res = client.get(config.url + '/auth/v1/user', headers={**headers, 'Authorization': 'Bearer ' + token})
        res.raise_for_status()
        user = res.json()
    if user.get('is_anonymous') or user.get('app_metadata', {}).get('provider') != 'google':
        raise ValueError('Not an authenticated Google user')
    return str(UUID(user['id']))


def install_auth(app: FastAPI, sessions: UserSessions):
    config = sessions.config

    @app.get('/auth/google', include_in_schema=False)
    def begin(request: Request):
        if not config.ready:
            return _redirect('/?auth=unavailable')
        if request.url.hostname != 'singerist.com':
            return _redirect('/auth/google')
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).decode('ascii').rstrip('=')
        params = {'provider': 'google', 'redirect_to': CALLBACK, 'code_challenge': challenge, 'code_challenge_method': 's256'}
        response = _private(RedirectResponse(config.url + '/auth/v1/authorize?' + urlencode(params), status_code=303))
        response.set_cookie(VERIFIER, verifier, max_age=600, **COOKIE_FLAGS)
        return response

    @app.get('/auth/callback', include_in_schema=False)
    def callback(request: Request):
        verifier = request.cookies.get(VERIFIER, '')
        code = request.query_params.get('code', '')
        if not config.ready or request.url.hostname != 'singerist.com' or not TOKEN_RE.fullmatch(verifier) or not code or len(code) > 2048 or 'error' in request.query_params:
            response = _redirect('/?auth=failed'); _clear(response, VERIFIER); return response
        try:
            user = exchange_google(config, code, verifier)
            token = sessions.create(user, request)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
            response = _redirect('/?auth=failed'); _clear(response, VERIFIER); return response
        response = _redirect()
        _clear(response, VERIFIER)
        response.set_cookie(SESSION, token, max_age=SESSION_SECONDS, **COOKIE_FLAGS)
        return response

    @app.get('/api/auth/me', include_in_schema=False)
    def me(request: Request):
        return _private(JSONResponse({'enabled': config.ready, 'signed_in': bool(sessions.user(request))}))

    @app.post('/auth/logout', include_in_schema=False)
    def logout(request: Request):
        if request.url.hostname != 'singerist.com' or request.headers.get('origin') != ORIGIN:
            return _private(JSONResponse({'detail': 'Invalid sign-out request.'}, status_code=403))
        sessions.remove(request)
        response = _redirect()
        _clear(response, SESSION); _clear(response, VERIFIER)
        return response
