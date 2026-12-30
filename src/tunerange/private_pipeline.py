"""Durable, bounded private import/render queue. Only verified account UUIDs enter here.

Uploads temporarily use R2 as transfer ingress. Once the local worker has
validated a file, the original and every variant live in the shared,
content-addressed local media cache. YouTube links are downloaded directly on
this machine. Playback is local; generated derivatives are never uploaded to
R2. Supabase mirrors relative cache keys, never absolute local paths.
"""
from __future__ import annotations
import json
import logging
import math
import shutil
import tempfile
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

from . import alignment, db, ingest
from .analyze import analyze_chords
from .cloud_metadata import AccountUnavailable, CloudUnavailable
from .concurrency import AdaptiveWorkerPool, QUEUE_FULL_MESSAGE, queued_message
from .keyfinder import estimate_key
from .media_cache import (
    MediaCache,
    MediaCacheError,
    analysis_key,
    legacy_variant_key,
    original_key,
    variant_key,
)
from .render import _render_gate, render_shifted
from .separate import SeparationError, available as separation_available, remove_vocals
from .storage import (
    MAX_MEDIA_BYTES,
    RETENTION_SECONDS,
    R2Store,
    StorageError,
    digest_file,
    object_key,
)
from .theory.chords import Chord, ChordSegment
from .theory.notes import format_key, parse_key

log = logging.getLogger(__name__)
IMPORTS_PER_DAY = 3
RENDERS_PER_DAY = 6
MAX_DURATION = 600
MAX_PENDING = 5
MAX_ATTEMPTS = 24
STORAGE_CAP = 8 * 1024**3
ACTIVE = ('reserved', 'queued', 'running')
FORMATS = {
    'mp3': ('mp3', 'audio/mpeg'),
    'wav': ('wav', 'audio/wav'),
    'm4a': ('mov', 'audio/mp4'),
    'flac': ('flac', 'audio/flac'),
}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS private_tasks(
 id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('import','render')),
 variant_id TEXT, request_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('reserved','queued','running','done','failed')),
 suffix TEXT, bytes INTEGER NOT NULL DEFAULT 0, source_url TEXT, error TEXT,
 transfer_key TEXT, transfer_sha256 TEXT,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
 FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE,
 FOREIGN KEY(variant_id,song_id,user_id) REFERENCES transpositions(id,song_id,user_id) ON DELETE CASCADE,
 UNIQUE(user_id,request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS private_one_active_per_user ON private_tasks(user_id) WHERE status IN ('reserved','queued','running');
CREATE INDEX IF NOT EXISTS private_tasks_queue ON private_tasks(status,created_at);
CREATE INDEX IF NOT EXISTS private_tasks_usage ON private_tasks(user_id,kind,created_at);
CREATE TABLE IF NOT EXISTS private_media(
 id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
 variant_id TEXT, object_key TEXT, cache_key TEXT,
 suffix TEXT NOT NULL, bytes INTEGER NOT NULL CHECK(bytes > 0), sha256 TEXT,
 state TEXT NOT NULL CHECK(state IN ('staged','ready','delete_pending','deleted')),
 created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, last_used_at INTEGER,
 FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE,
 FOREIGN KEY(variant_id,song_id,user_id) REFERENCES transpositions(id,song_id,user_id) ON DELETE CASCADE
);
'''
PRIVATE_MEDIA_INDEXES = '''
CREATE UNIQUE INDEX IF NOT EXISTS private_one_original ON private_media(song_id) WHERE variant_id IS NULL AND state IN ('staged','ready');
CREATE UNIQUE INDEX IF NOT EXISTS private_one_variant ON private_media(variant_id) WHERE variant_id IS NOT NULL AND state IN ('staged','ready');
CREATE INDEX IF NOT EXISTS private_media_expiry ON private_media(state,expires_at);
CREATE INDEX IF NOT EXISTS private_media_cache_ref ON private_media(cache_key,state);
'''


class PipelineError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def uid(v):
    return str(UUID(str(v)))


def now():
    return int(time.time())


def day_start():
    return now() // 86400 * 86400


class PrivatePipeline:
    def __init__(self, conn, settings, store: R2Store | None, enabled=False, cloud=None, allowed_users=None):
        self.conn = conn
        self.settings = settings
        self.store = store
        self.enabled = bool(enabled)
        self.cloud = cloud
        self.allowed_users = allowed_users
        self.cache = MediaCache(settings.media_cache_dir)
        self.stage = settings.work_dir / 'private-staging'
        self.stage.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.stage.chmod(0o700)
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self._inflight: set[tuple[str, str]] = set()
        self._inflight_lock = threading.Lock()
        self.pool = AdaptiveWorkerPool(
            self._run_job,
            max_workers=getattr(settings, 'max_concurrency', 2),
            name='singerist-private-worker',
        )
        with db._write_lock:
            self.conn.executescript(SCHEMA + alignment.SCHEMA)
            self._migrate_media_table()
            self.conn.executescript(PRIVATE_MEDIA_INDEXES)
            task_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(private_tasks)")}
            if "source_url" not in task_columns:
                self.conn.execute("ALTER TABLE private_tasks ADD COLUMN source_url TEXT")
            if "transfer_key" not in task_columns:
                self.conn.execute("ALTER TABLE private_tasks ADD COLUMN transfer_key TEXT")
            if "transfer_sha256" not in task_columns:
                self.conn.execute("ALTER TABLE private_tasks ADD COLUMN transfer_sha256 TEXT")
            alignment_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(private_alignments)")}
            if "stage" not in alignment_columns:
                self.conn.execute("ALTER TABLE private_alignments ADD COLUMN stage TEXT")
            self.conn.commit()

    def _migrate_media_table(self):
        """Upgrade the old R2-object table without losing ownership rows."""
        columns = {row["name"]: row for row in self.conn.execute("PRAGMA table_info(private_media)")}
        unique_object = False
        for index in self.conn.execute("PRAGMA index_list(private_media)").fetchall():
            if not index["unique"]:
                continue
            index_columns = [row["name"] for row in self.conn.execute(
                f"PRAGMA index_info('{index['name']}')")]
            if index_columns == ["object_key"]:
                unique_object = True
        needs = (
            "cache_key" not in columns
            or "last_used_at" not in columns
            or bool(columns.get("object_key") and columns["object_key"]["notnull"])
            or unique_object
        )
        if not needs:
            return
        self.conn.execute("ALTER TABLE private_media RENAME TO private_media_legacy")
        self.conn.execute('''
            CREATE TABLE private_media(
             id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
             variant_id TEXT, object_key TEXT, cache_key TEXT,
             suffix TEXT NOT NULL, bytes INTEGER NOT NULL CHECK(bytes > 0), sha256 TEXT,
             state TEXT NOT NULL CHECK(state IN ('staged','ready','delete_pending','deleted')),
             created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, last_used_at INTEGER,
             FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE,
             FOREIGN KEY(variant_id,song_id,user_id) REFERENCES transpositions(id,song_id,user_id) ON DELETE CASCADE
            )
        ''')
        self.conn.execute('''
            INSERT INTO private_media(id,song_id,user_id,variant_id,object_key,cache_key,
             suffix,bytes,sha256,state,created_at,expires_at,last_used_at)
            SELECT id,song_id,user_id,variant_id,object_key,NULL,
             suffix,bytes,sha256,state,created_at,expires_at,NULL
            FROM private_media_legacy
        ''')
        self.conn.execute("DROP TABLE private_media_legacy")

    def start(self):
        if not self.enabled or self.thread:
            return
        with db._write_lock, self.conn:
            interrupted_reserved = self.conn.execute(
                "SELECT t.id,t.suffix,o.user_id,o.public_id FROM private_tasks t "
                "JOIN song_owners o ON o.song_id=t.song_id AND o.user_id=t.user_id "
                "WHERE t.kind='import' AND t.status='reserved' AND t.source_url IS NULL"
            ).fetchall()
            self.conn.execute("UPDATE songs SET status='failed' WHERE id IN (SELECT song_id FROM private_tasks WHERE kind='import' AND status IN ('reserved','running'))")
            self.conn.execute("UPDATE private_tasks SET status='failed',error='Interrupted by restart; no quota charged.',updated_at=? WHERE status IN ('reserved','running')", (now(),))
            self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE state='staged' OR (state='ready' AND variant_id IS NULL AND song_id IN (SELECT id FROM songs WHERE status='failed'))")
            self.conn.execute("UPDATE private_alignments SET status='failed',stage=NULL,text=NULL,error='Interrupted by restart.',updated_at=? WHERE status='running'", (now(),))
        # A reserved upload may have reached R2 just before the crash without
        # its task row being updated. Its deterministic transfer key is safe to
        # delete; the object is no longer reachable from the queue.
        if self.store:
            for item in interrupted_reserved:
                try:
                    self.store.delete(object_key(
                        item['user_id'], item['public_id'], item['id'], item['suffix']
                    ))
                except (StorageError, ValueError):
                    pass
        # Failed/incomplete upload scratch is never kept across a restart.
        for path in self.stage.iterdir():
            if path.is_dir() and not path.is_symlink() and path.name.startswith("tmp"):
                shutil.rmtree(path, ignore_errors=True)
            elif path.is_file() and not path.is_symlink():
                task = path.stem
                with db._write_lock:
                    row = self.conn.execute("SELECT 1 FROM private_tasks WHERE id=? AND status='queued'", (task,)).fetchone()
                if row is None:
                    path.unlink(missing_ok=True)
        self.cache.cleanup_staging()
        self._sweep_orphans(min_age=0)
        self.pool.start()
        self.thread = threading.Thread(target=self._loop, daemon=True, name='singerist-private-scheduler')
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread:
            self.thread.join(15)
        scheduler_stopped = not self.thread or not self.thread.is_alive()
        workers_stopped = self.pool.stop(15)
        return scheduler_stopped and workers_stopped

    def can_use(self, user):
        return bool(self.enabled and user and (self.allowed_users is None or user in self.allowed_users))

    def ensure_enabled(self, user):
        if not self.can_use(user):
            raise PipelineError('Private uploads are not enabled for this account yet.', 503)

    def _lookup(self, user, request_id):
        return self.conn.execute('SELECT * FROM private_tasks WHERE user_id=? AND request_id=?', (user, request_id)).fetchone()

    def account_plan(self, user):
        limits = {'daily_imports': IMPORTS_PER_DAY, 'daily_renders': RENDERS_PER_DAY, 'max_active_jobs': 1, 'max_duration_seconds': MAX_DURATION, 'max_upload_bytes': MAX_MEDIA_BYTES, 'media_retention_hours': 48}
        if self.cloud is not None:
            try:
                resolved = self.cloud.plan(user)
            except AccountUnavailable as exc:
                raise PipelineError(str(exc), 403) from None
            except CloudUnavailable:
                raise PipelineError('Account verification temporarily unavailable. Please retry.', 503) from None
            limits = {k: min(v, int(resolved[k])) for k, v in limits.items()}
        return limits

    def _limits(self, user, kind, plan=None):
        active = self.conn.execute("SELECT count(*) FROM private_tasks WHERE status IN ('reserved','queued','running')").fetchone()[0]
        active += self.conn.execute("SELECT count(*) FROM private_alignments WHERE status IN ('queued','running')").fetchone()[0]
        if self.conn.execute("SELECT 1 FROM private_alignments WHERE user_id=? AND status IN ('queued','running')", (user,)).fetchone():
            raise PipelineError('A lyric alignment is already in the queue. Please wait for it to finish.', 429)
        if active >= MAX_PENDING:
            raise PipelineError(QUEUE_FULL_MESSAGE, 429)
        if self.conn.execute("SELECT 1 FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running')", (user,)).fetchone():
            raise PipelineError('You already have a song or transposition in the queue. Please wait for it to finish.', 429)
        used = self.conn.execute("SELECT count(*) FROM private_tasks WHERE user_id=? AND kind=? AND created_at>=? AND status!='failed'", (user, kind, day_start())).fetchone()[0]
        if used >= ((plan or {}).get('daily_imports', IMPORTS_PER_DAY) if kind == 'import' else (plan or {}).get('daily_renders', RENDERS_PER_DAY)):
            raise PipelineError('Your daily free plan limit is reached. Try after midnight UTC.', 429)
        attempts = self.conn.execute('SELECT count(*) FROM private_tasks WHERE user_id=? AND created_at>=?', (user, day_start())).fetchone()[0]
        if attempts >= MAX_ATTEMPTS:
            raise PipelineError('Too many attempts today. Try again tomorrow.', 429)

    def reserve_import(self, user, request_id, filename, length):
        self.ensure_enabled(user)
        user = uid(user)
        request_id = uid(request_id)
        plan = self.account_plan(user)
        suffix = Path(filename).suffix.lower().lstrip('.')
        if suffix not in FORMATS:
            raise PipelineError('Choose an MP3, WAV, M4A or FLAC file.', 415)
        if not 0 < length <= plan['max_upload_bytes']:
            raise PipelineError('Audio file must be between 1 byte and 50 MB.', 413)
        title = ingest._display_title(Path(filename).stem)
        parsed_artist, parsed_track = ingest.parse_artist_title(title)
        with db._write_lock, self.conn:
            prior = self._lookup(user, request_id)
            if prior:
                if prior['kind'] != 'import' or prior['bytes'] != length or prior['suffix'] != suffix:
                    raise PipelineError('This request ID refers to a different upload.', 409)
                return dict(prior), False
            self._limits(user, 'import', plan)
            task = str(uuid4())
            public = str(uuid4())
            ts = now()
            song = self.conn.execute("INSERT INTO songs(title,source_kind,source_ref,artist,track) VALUES (?,'upload',NULL,?,?)", (title, parsed_artist or None, parsed_track or title)).lastrowid
            self.conn.execute('INSERT INTO song_owners(song_id,user_id,public_id) VALUES(?,?,?)', (song, user, public))
            self.conn.execute('INSERT INTO private_tasks(id,song_id,user_id,kind,request_id,status,suffix,bytes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)', (task, song, user, 'import', request_id, 'reserved', suffix, length, ts, ts))
            return dict(self._lookup(user, request_id)), True

    def reserve_url(self, user, request_id, url):
        self.ensure_enabled(user)
        user = uid(user)
        request_id = uid(request_id)
        plan = self.account_plan(user)
        url = (url or "").strip()
        try:
            ingest.check_youtube_url(url)
        except ingest.IngestError as exc:
            raise PipelineError(str(exc), exc.status_code) from None
        with db._write_lock, self.conn:
            prior = self._lookup(user, request_id)
            if prior:
                if prior['kind'] != 'import' or prior['source_url'] != url:
                    raise PipelineError('This request ID refers to a different link.', 409)
                return dict(prior), False
            self._limits(user, 'import', plan)
            task = str(uuid4())
            public = str(uuid4())
            ts = now()
            song = self.conn.execute("INSERT INTO songs(title,source_kind,source_ref) VALUES (?,'url',?)", (ingest._display_title(url), url)).lastrowid
            self.conn.execute('INSERT INTO song_owners(song_id,user_id,public_id) VALUES(?,?,?)', (song, user, public))
            self.conn.execute('INSERT INTO private_tasks(id,song_id,user_id,kind,request_id,status,suffix,bytes,source_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (task, song, user, 'import', request_id, 'queued', None, 0, url, ts, ts))
        self.wake.set()
        return dict(self._lookup(user, request_id)), True

    def stage_path(self, task):
        return self.stage / (uid(task['id']) + '.' + task['suffix'])

    def queue_import(self, task):
        """Move a completed local upload to R2 as transfer ingress, then queue."""
        path = self.stage_path(task)
        if not path.is_file() or path.stat().st_size != task['bytes']:
            raise PipelineError('Upload incomplete.', 400)
        owner = db.song_ownership(self.conn, task['song_id'])
        if owner is None:
            raise PipelineError('Upload no longer active.', 409)
        key = object_key(owner['user_id'], owner['public_id'], task['id'], task['suffix'])
        digest = digest_file(path)
        if not self.store:
            raise PipelineError('Upload transfer storage is unavailable.', 503)
        try:
            size, stored_digest = self.store.put(key, path, FORMATS[task['suffix']][1])
        except StorageError:
            raise PipelineError('Could not transfer audio for processing. Please try again.', 503) from None
        if size != task['bytes'] or stored_digest != digest:
            try:
                self.store.delete(key)
            except StorageError:
                pass
            raise PipelineError('Could not verify transferred audio.', 503)
        with db._write_lock:
            with self.conn:
                changed = self.conn.execute(
                    "UPDATE private_tasks SET status='queued',transfer_key=?,transfer_sha256=?,updated_at=? "
                    "WHERE id=? AND user_id=? AND status='reserved'",
                    (key, digest, now(), task['id'], task['user_id'])).rowcount
            if changed != 1:
                try:
                    self.store.delete(key)
                except StorageError:
                    pass
                raise PipelineError('Upload no longer active.', 409)
        path.unlink(missing_ok=True)
        self.wake.set()

    def fail(self, task, message):
        with db._write_lock, self.conn:
            self.conn.execute("UPDATE private_tasks SET status='failed',error=?,updated_at=? WHERE id=? AND status IN ('reserved','queued','running')", (message[:200], now(), task['id']))
            if task['kind'] == 'import':
                self.conn.execute("UPDATE songs SET status='failed' WHERE id=? AND status!='ready'", (task['song_id'],))
                # If an import failed after registering media, never leave a
                # playable-looking cached derivative behind for a failed song.
                self.conn.execute(
                    "UPDATE private_media SET state='delete_pending' "
                    "WHERE song_id=? AND state IN ('staged','ready') "
                    "AND EXISTS(SELECT 1 FROM songs WHERE id=? AND status!='ready')",
                    (task['song_id'], task['song_id']))

    def _media(self, song, variant=None):
        row = self.conn.execute("SELECT * FROM private_media WHERE song_id=? AND variant_id IS ? AND state='ready' AND expires_at>?", (song, variant, now())).fetchone()
        if row is None:
            return None
        if row['cache_key']:
            return row if self.cache.path_for(row['cache_key']) is not None else None
        if row['object_key'] and self.store:
            return row  # Legacy R2 object can be materialized into the local cache.
        return None

    def _playable(self, row):
        if row is None:
            return False
        if row['cache_key'] and self.cache.path_for(row['cache_key']) is not None:
            return True
        return bool(row['object_key'] and self.store)

    def _touch(self, media_id):
        with db._write_lock, self.conn:
            self.conn.execute("UPDATE private_media SET last_used_at=? WHERE id=?", (now(), media_id))

    def _materialize(self, media, folder: Path | None = None):
        """Return a local cached path, migrating a legacy R2 object once if needed."""
        if media is None:
            raise PipelineError('Audio is not ready or has expired.', 410)
        if media['cache_key']:
            path = self.cache.path_for(media['cache_key'])
            if path is not None:
                self._touch(media['id'])
                return path
        if not self.store or not media['object_key'] or not media['sha256']:
            raise PipelineError('Audio is not ready or has expired.', 410)
        temp_context = None
        if folder is None:
            temp_context = tempfile.TemporaryDirectory(dir=self.cache.staging_root)
            folder = Path(temp_context.name)
        try:
            temp = folder / f"legacy-{media['id']}.{media['suffix']}"
            self.store.download(media['object_key'], temp, media['bytes'], media['sha256'])
            if media['variant_id']:
                entry = self.cache.store_legacy_variant(temp, media['suffix'], media['sha256'])
            else:
                entry = self.cache.store_original(temp, media['suffix'], expected_sha256=media['sha256'])
            with db._write_lock, self.conn:
                self.conn.execute("UPDATE private_media SET cache_key=?,last_used_at=? WHERE id=?", (entry.key, now(), media['id']))
            # The legacy R2 copy is now only a redundant second copy. Remove it
            # once and forget its key; until that delete succeeds, keep the key
            # so expiry GC can retry cleanly.
            if media['object_key']:
                try:
                    self.store.delete(media['object_key'])
                except StorageError:
                    pass
                else:
                    with db._write_lock, self.conn:
                        self.conn.execute(
                            "UPDATE private_media SET object_key=NULL WHERE id=? AND object_key=?",
                            (media['id'], media['object_key']))
            return entry.path
        except (StorageError, MediaCacheError):
            raise PipelineError('Audio is not ready or has expired.', 410) from None
        finally:
            if temp_context is not None:
                temp_context.cleanup()

    def instrumental_available(self, song_id):
        with db._write_lock:
            if self._media(song_id) is None:
                return False
            cached = self.conn.execute(
                "SELECT m.cache_key,m.object_key FROM private_media m JOIN transpositions t ON t.id=m.variant_id "
                "WHERE m.song_id=? AND m.state='ready' AND m.expires_at>? "
                "AND t.semitones=0 AND t.drums='on' AND t.vocals='off'",
                (song_id, now())).fetchone()
        return self._playable(cached) or separation_available()

    def reserve_render(self, user, public_id, shift, request_id, vocals='on'):
        self.ensure_enabled(user)
        user = uid(user)
        request_id = uid(request_id)
        plan = self.account_plan(user)
        if not isinstance(shift, int) or isinstance(shift, bool) or not -self.settings.max_semitones <= shift <= self.settings.max_semitones:
            raise PipelineError('Choose a supported key shift.', 400)
        if vocals not in ('on', 'off'):
            raise PipelineError('vocals must be on or off.', 400)
        with db._write_lock:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song:
                raise PipelineError('No such song.', 404)
            if song['status'] != 'ready' or self._media(song['id']) is None:
                raise PipelineError('The original audio has expired or is not ready.', 410)
            if shift == 0 and vocals == 'on':
                return {'status': 'done', 'song_id': public_id, 'transposition_id': None, 'cached': True}
            variant = db.transposition_id(self.conn, song['id'], shift, 'on', vocals)
            if self._media(song['id'], variant):
                return {'status': 'done', 'song_id': public_id, 'transposition_id': variant, 'cached': True}
            with self.conn:
                existing = self._lookup(user, request_id)
                if existing:
                    if existing['variant_id'] != variant:
                        raise PipelineError('Request ID already used.', 409)
                    return self.task_view(user, existing['id'])
                active = self.conn.execute("SELECT id FROM private_tasks WHERE user_id=? AND variant_id=? AND status IN ('queued','running')", (user, variant)).fetchone()
                if active:
                    return self.task_view(user, active['id'])
                self._limits(user, 'render', plan)
                task = str(uuid4())
                ts = now()
                self.conn.execute("INSERT INTO private_tasks(id,song_id,user_id,kind,variant_id,request_id,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?)", (task, song['id'], user, 'render', variant, request_id, ts, ts))
        self.wake.set()
        return self.task_view(user, task)

    def reserve_alignment(self, user, public_id, text, language, rights):
        self.ensure_enabled(user)
        user = uid(user)
        self.account_plan(user)
        if not rights:
            raise PipelineError("Confirm rights to the uploaded audio and supplied lyrics.", 400)
        if not alignment.available(self.settings.data_dir):
            raise PipelineError("Alignment engine is not ready.", 503)
        try:
            text = alignment.validate_reference(text, language)
        except ValueError as exc:
            raise PipelineError(str(exc), 400) from None
        digest = alignment.fingerprint(text, language)
        with db._write_lock, self.conn:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song:
                raise PipelineError("No such song.", 404)
            if song["status"] != "ready" or self._media(song["id"]) is None:
                raise PipelineError("Alignment requires your song's unexpired audio.", 410)
            old = self.conn.execute("SELECT * FROM private_alignments WHERE song_id=? AND user_id=? AND digest!='' ORDER BY created_at DESC,rowid DESC LIMIT 1", (song["id"], user)).fetchone()
            if old and old["digest"] == digest and old["status"] in ("queued", "running", "done"):
                return self.alignment_view(user, public_id)
            if old and old["digest"] != digest and old["status"] in ("queued", "running"):
                self.conn.execute(
                    "UPDATE private_alignments SET text=NULL,result=NULL,digest='',"
                    "status='failed',stage=NULL,error='Lyrics changed.',updated_at=? WHERE id=? AND status IN ('queued','running')",
                    (now(), old["id"]))
            if self.conn.execute("SELECT count(*) FROM private_alignments WHERE user_id=? AND created_at>=?", (user, day_start())).fetchone()[0] >= 3:
                raise PipelineError("Three alignment attempts per UTC day. Try tomorrow.", 429)
            active = self.conn.execute("SELECT count(*) FROM private_tasks WHERE status IN ('reserved','queued','running')").fetchone()[0] + self.conn.execute("SELECT count(*) FROM private_alignments WHERE status IN ('queued','running')").fetchone()[0]
            if active >= MAX_PENDING:
                raise PipelineError(QUEUE_FULL_MESSAGE, 429)
            if self.conn.execute("SELECT 1 FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running')", (user,)).fetchone():
                raise PipelineError("You already have a song or transposition in the queue. Please wait for it to finish.", 429)
            if self.conn.execute("SELECT 1 FROM private_alignments WHERE user_id=? AND status IN ('queued','running')", (user,)).fetchone():
                raise PipelineError("A lyric alignment is already in the queue. Please wait for it to finish.", 429)
            ts = now()
            self.conn.execute("UPDATE private_alignments SET result=NULL WHERE song_id=? AND status='done'", (song["id"],))
            self.conn.execute("INSERT INTO private_alignments(id,song_id,user_id,digest,text,language,status,stage,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued','queued',?,?)", (str(uuid4()), song["id"], user, digest, text, language, ts, ts))
        self.wake.set()
        return self.alignment_view(user, public_id)

    def invalidate_alignment(self, user, public_id, error=None):
        """Drop queued, running, or completed alignment for changed lyrics."""
        self.ensure_enabled(user)
        user = uid(user)
        with db._write_lock, self.conn:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song:
                return False
            self.conn.execute(
                "UPDATE private_alignments SET text=NULL,result=NULL,digest='',"
                "status='failed',stage=NULL,error=?,updated_at=? WHERE song_id=? AND user_id=?"
                " AND (status IN ('queued','running') OR result IS NOT NULL OR digest!='')",
                (error, now(), song["id"], user))
        return True

    def alignment_view(self, user, public_id):
        with db._write_lock:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song or song["status"] == "deleted":
                raise PipelineError("No such song.", 404)
            if song["status"] == "expired":
                return {"available": False, "status": "none", "reason": "expired"}
            if song["status"] != "ready":
                return {"available": False, "status": "none", "reason": "processing"}
            if self._media(song["id"]) is None:
                return {"available": False, "status": "none", "reason": "expired"}
            if not self.can_use(user):
                return {"available": False, "status": "none", "reason": "disabled"}
            if not alignment.available(self.settings.data_dir):
                return {"available": False, "status": "none", "reason": "engine"}
            row = self.conn.execute("SELECT rowid AS queue_rowid,created_at,status,stage,error FROM private_alignments WHERE song_id=? AND user_id=? AND digest!='' ORDER BY created_at DESC,rowid DESC LIMIT 1", (song["id"], user)).fetchone()
            status = row["status"] if row else "none"
            stage = row["stage"] if row else None
            if status == "queued" and not stage:
                stage = "queued"
            elif status == "running" and stage not in ("preparing", "analyzing", "syncing"):
                stage = "analyzing"
            if status not in ("queued", "running"):
                stage = None
            view = {"available": True, "status": status, "stage": stage,
                    "error": row["error"] if row else None}
            if status == "queued":
                position = self._alignment_queue_position(row)
                view["queue_position"] = position
                view["message"] = queued_message(position)
            return view

    def remove_alignment(self, user, public_id):
        self.ensure_enabled(user)
        with db._write_lock, self.conn:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song:
                raise PipelineError("No such song.", 404)
            if self.conn.execute("SELECT 1 FROM private_alignments WHERE song_id=? AND status IN ('queued','running')", (song["id"],)).fetchone():
                raise PipelineError("Wait for alignment to finish.", 409)
            self.conn.execute("UPDATE private_alignments SET text=NULL,result=NULL,digest='',stage=NULL,error=NULL,status='failed' WHERE song_id=? AND user_id=?", (song["id"], user))
        return self.alignment_view(user, public_id)

    def _set_alignment_stage(self, task_id, stage):
        with db._write_lock, self.conn:
            self.conn.execute(
                "UPDATE private_alignments SET stage=?,updated_at=? WHERE id=? AND status='running'",
                (stage, now(), task_id))

    def aligned_result(self, song_id):
        with db._write_lock:
            if self._media(song_id) is None:
                return None
            row = self.conn.execute("SELECT status,result FROM private_alignments WHERE song_id=? AND digest!='' ORDER BY created_at DESC,rowid DESC LIMIT 1", (song_id,)).fetchone()
            return json.loads(row["result"]) if row and row["status"] == "done" and row["result"] else None

    def _process_alignment(self, task):
        try:
            self.ensure_enabled(task["user_id"])
            self.account_plan(task["user_id"])
            with db._write_lock:
                current = self.conn.execute("SELECT status,digest FROM private_alignments WHERE id=?", (task["id"],)).fetchone()
                if not current or not current["digest"] or current["status"] not in ("queued", "running"):
                    return
                if current["status"] == "queued":
                    self.conn.execute("UPDATE private_alignments SET status='running',stage='preparing',updated_at=? WHERE id=? AND status='queued'", (now(), task["id"]))
                    self.conn.commit()
                elif current["status"] == "running":
                    self.conn.execute("UPDATE private_alignments SET stage='preparing',updated_at=? WHERE id=? AND status='running'", (now(), task["id"]))
                    self.conn.commit()
                original = self._media(task["song_id"])
                song = db.get_song(self.conn, task["song_id"])
            if original is None or not song or song["status"] != "ready":
                raise ValueError("Original audio expired.")
            with tempfile.TemporaryDirectory(dir=self.cache.staging_root) as tmp:
                folder = Path(tmp)
                path = self._materialize(original, folder)
                decoded = folder / "alignment.wav"
                duration = self._prepare_audio(path, original["suffix"], decoded)
                self._set_alignment_stage(task["id"], "analyzing")
                result = alignment.align_locally(self.settings.data_dir, decoded, task["text"], task["language"], duration, folder)
            self._set_alignment_stage(task["id"], "syncing")
            with db._write_lock, self.conn:
                current = self.conn.execute("SELECT status,digest FROM private_alignments WHERE id=?", (task["id"],)).fetchone()
                if not current or current["status"] != "running" or not current["digest"]:
                    return
                if self._media(task["song_id"]) is None:
                    raise ValueError("Original audio expired.")
                self.conn.execute("UPDATE private_alignments SET result=NULL,text=NULL,digest='' WHERE song_id=? AND user_id=? AND status='done' AND id!=?", (task["song_id"], task["user_id"], task["id"]))
                self.conn.execute("UPDATE private_alignments SET status='done',stage=NULL,text=NULL,result=?,updated_at=? WHERE id=? AND status='running' AND digest!=''", (json.dumps(result, ensure_ascii=False), now(), task["id"]))
        except Exception:
            with db._write_lock, self.conn:
                current = self.conn.execute("SELECT status FROM private_alignments WHERE id=?", (task["id"],)).fetchone()
                if not current or current["status"] != "running":
                    return
                self.conn.execute("UPDATE private_alignments SET result=NULL WHERE song_id=? AND user_id=? AND status='done' AND id!=?", (task["song_id"], task["user_id"], task["id"]))
                self.conn.execute("UPDATE private_alignments SET status='failed',stage=NULL,text=NULL,result=NULL,error='Could not reliably align these lyrics. Check the version and try again.',updated_at=? WHERE id=? AND status='running'", (now(), task["id"]))

    def active_tasks(self, user):
        with db._write_lock:
            ids = self.conn.execute("SELECT id FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running') ORDER BY created_at", (user,)).fetchall()
            return [self.task_view(user, r['id']) for r in ids]

    def _task_queue_position(self, row):
        before = self.conn.execute(
            "SELECT count(*) FROM private_tasks WHERE status='queued' AND "
            "(created_at < ? OR (created_at = ? AND id < ?))",
            (row['created_at'], row['created_at'], row['id']),
        ).fetchone()[0]
        return int(before) + 1

    def _alignment_queue_position(self, row):
        # The scheduler drains queued private tasks before queued alignments.
        waiting_tasks = self.conn.execute(
            "SELECT count(*) FROM private_tasks WHERE status='queued'"
        ).fetchone()[0]
        before = self.conn.execute(
            "SELECT count(*) FROM private_alignments WHERE status='queued' AND "
            "(created_at < ? OR (created_at = ? AND rowid < ?))",
            (row['created_at'], row['created_at'], row['queue_rowid']),
        ).fetchone()[0]
        return int(waiting_tasks) + int(before) + 1

    def task_view(self, user, task_id):
        with db._write_lock:
            r = self.conn.execute('SELECT t.*,o.public_id FROM private_tasks t JOIN song_owners o ON o.song_id=t.song_id AND o.user_id=t.user_id WHERE t.id=? AND t.user_id=?', (task_id, user)).fetchone()
            if not r:
                raise PipelineError('No such processing job.', 404)
            view = {'id': r['id'], 'song_id': r['public_id'], 'transposition_id': r['variant_id'], 'status': r['status'], 'error': r['error'], 'cached': False}
            if r['status'] == 'queued':
                position = self._task_queue_position(r)
                view['queue_position'] = position
                view['message'] = queued_message(position)
            return view

    def audio_path(self, user, public_id, shift, vocals='on'):
        """Return a local cached file path and optional transposition id."""
        self.account_plan(user)
        with db._write_lock:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song:
                raise PipelineError('No such song.', 404)
            if song['status'] != 'ready':
                raise PipelineError('Audio is not ready or has expired.', 410)
            variant = None
            if shift or vocals != 'on':
                row = self.conn.execute("SELECT id FROM transpositions WHERE song_id=? AND user_id=? AND semitones=? AND drums='on' AND vocals=?", (song['id'], user, shift, vocals)).fetchone()
                if not row:
                    raise PipelineError('Instrumental is not ready.' if vocals != 'on' and not shift else 'Transposition is not ready.', 409)
                variant = row['id']
            media = self._media(song['id'], variant)
            if not media:
                raise PipelineError('Audio is not ready or has expired.', 410 if not shift and vocals == 'on' else 409)
        return self._materialize(media), variant

    def usage(self, user):
        plan = self.account_plan(user)
        with db._write_lock:
            counts = {k: self.conn.execute("SELECT count(*) FROM private_tasks WHERE user_id=? AND kind=? AND created_at>=? AND status!='failed'", (user, k, day_start())).fetchone()[0] for k in ('import', 'render')}
            active = self.conn.execute("SELECT count(*) FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running')", (user,)).fetchone()[0]
            active += self.conn.execute("SELECT count(*) FROM private_alignments WHERE user_id=? AND status IN ('queued','running')", (user,)).fetchone()[0]
            return {'imports_used': counts['import'], 'imports_limit': plan['daily_imports'], 'renders_used': counts['render'], 'renders_limit': plan['daily_renders'], 'active_jobs': active, 'reset_at': day_start() + 86400}

    def delete_private(self, user, public_id):
        with db._write_lock, self.conn:
            song = db.get_private_song(self.conn, user, uid(public_id))
            if not song:
                raise PipelineError('No such song.', 404)
            if self.conn.execute("SELECT 1 FROM private_tasks WHERE song_id=? AND status IN ('reserved','queued','running')", (song['id'],)).fetchone():
                raise PipelineError('A job is still processing this song.', 409)
            if self.conn.execute("SELECT 1 FROM private_alignments WHERE song_id=? AND status IN ('queued','running')", (song['id'],)).fetchone():
                raise PipelineError('A lyric alignment is still processing.', 409)
            self.conn.execute("UPDATE private_alignments SET text=NULL,result=NULL,digest='',stage=NULL,status='failed',error='Song deleted.' WHERE song_id=?", (song['id'],))
            self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE song_id=? AND state!='deleted'", (song['id'],))
            self.conn.execute("UPDATE private_tasks SET source_url=NULL WHERE song_id=?", (song['id'],))
            self.conn.execute("UPDATE songs SET status='deleted',title='Deleted song',lyrics=NULL,lrclib_id=NULL,lyrics_source=NULL,lyrics_source_id=NULL,lyrics_confirmed=0,source_ref=NULL,artist=NULL,track=NULL,detected_key=NULL,key_override=NULL,key_confidence=NULL,duration_s=NULL WHERE id=?", (song['id'],))
            self.conn.execute("DELETE FROM chords WHERE song_id=?", (song['id'],))
            self.conn.execute("DELETE FROM sheets WHERE song_id=?", (song['id'],))
        self.wake.set()
        return {'deleted': True}

    def _storage_used(self):
        return self.conn.execute(
            "SELECT coalesce(sum(bytes),0) FROM ("
            "SELECT cache_key,max(bytes) AS bytes FROM private_media "
            "WHERE state!='deleted' AND cache_key IS NOT NULL GROUP BY cache_key)"
        ).fetchone()[0]

    def metrics(self):
        with db._write_lock:
            return {
                'jobs': dict(self.conn.execute('SELECT status,count(*) FROM private_tasks GROUP BY status').fetchall()),
                'storage_bytes': self._storage_used(),
                'storage_cap_bytes': STORAGE_CAP,
                'queue_limit': MAX_PENDING,
                'max_concurrency': self.pool.max_workers,
                'active_accounts': self.conn.execute("SELECT count(distinct user_id) FROM private_tasks WHERE status IN ('reserved','queued','running')").fetchone()[0],
            }

    def _discard_entry_if_unreferenced(self, key):
        with db._write_lock:
            refs = self.conn.execute(
                "SELECT count(*) FROM private_media WHERE cache_key=? AND state!='deleted'",
                (key,),
            ).fetchone()[0]
        if refs == 0:
            self.cache.remove(key)

    def _register_media(self, song_id, user_id, variant, entry, suffix, expires):
        old_key = None
        try:
            if expires <= now():
                raise PipelineError("The original audio expired during processing.", 410)
            if not 0 < entry.bytes <= MAX_MEDIA_BYTES:
                raise PipelineError('Output file exceeds 50 MB.', 413)
            if self.cache.path_for(entry.key) is None:
                raise PipelineError('Could not cache output audio.', 503)
            with db._write_lock, self.conn:
                existing = self.conn.execute(
                    "SELECT id,cache_key FROM private_media WHERE song_id=? AND variant_id IS ? AND state IN ('staged','ready')",
                    (song_id, variant)).fetchone()
                shared = self.conn.execute(
                    "SELECT 1 FROM private_media WHERE cache_key=? AND state!='deleted' AND NOT (song_id=? AND variant_id IS ?) LIMIT 1",
                    (entry.key, song_id, variant)).fetchone()
                if existing is None and not shared:
                    used = self._storage_used()
                    if used + entry.bytes > STORAGE_CAP:
                        raise PipelineError('Storage temporarily full.', 503)
                ts = now()
                if existing:
                    rowid = existing['id']
                    old_key = existing['cache_key']
                    self.conn.execute(
                        "UPDATE private_media SET cache_key=?,object_key=NULL,suffix=?,bytes=?,sha256=?,state='ready',"
                        "expires_at=?,last_used_at=? WHERE id=?",
                        (entry.key, suffix, entry.bytes, entry.sha256, expires, ts, rowid))
                else:
                    rowid = str(uuid4())
                    self.conn.execute(
                        "INSERT INTO private_media(id,song_id,user_id,variant_id,object_key,cache_key,suffix,bytes,sha256,state,created_at,expires_at,last_used_at) "
                        "VALUES(?,?,?,?,NULL,?,?,?,?,'ready',?,?,?)",
                        (rowid, song_id, user_id, variant, entry.key, suffix, entry.bytes, entry.sha256, ts, expires, ts))
                row = self.conn.execute("SELECT * FROM private_media WHERE id=?", (rowid,)).fetchone()
        except Exception:
            self._discard_entry_if_unreferenced(entry.key)
            raise
        if old_key and old_key != entry.key:
            self._discard_entry_if_unreferenced(old_key)
        return row

    def _store_media(self, task, path, suffix, variant, expires):
        """Store a completed media file in the local cache (and register it)."""
        path = Path(path)
        if variant:
            transposition = self.conn.execute("SELECT * FROM transpositions WHERE id=?", (variant,)).fetchone()
            original = self.conn.execute(
                "SELECT * FROM private_media WHERE song_id=? AND variant_id IS NULL AND state IN ('staged','ready') "
                "ORDER BY created_at DESC LIMIT 1", (task['song_id'],)).fetchone()
            if transposition and original and original['sha256']:
                key = variant_key(original['sha256'], transposition['semitones'], transposition['drums'], transposition['vocals'])
                entry = self.cache.store_file(path, key)
            else:
                digest = digest_file(path)
                entry = self.cache.store_legacy_variant(path, suffix, digest)
        else:
            entry = self.cache.store_original(path, suffix)
        return self._register_media(task['song_id'], task['user_id'], variant, entry, suffix, expires)

    def _prepare_audio(self, path, suffix, analysis):
        # Refuse containers not matching extension and all external protocols.
        fmt = FORMATS[suffix][0]
        probe = ingest._run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-format_whitelist', fmt, '-show_entries', 'stream=codec_type:stream_disposition=attached_pic:format=duration', '-of', 'json', str(path)], timeout=60)
        if probe.returncode:
            raise PipelineError('Invalid or unsupported audio file.', 415)
        try:
            data = json.loads(probe.stdout)
            duration = float(data['format']['duration'])
            streams = data['streams']
            if sum(s.get('codec_type') == 'audio' for s in streams) != 1 or any(s.get('codec_type') != 'audio' and not (s.get('codec_type') == 'video' and s.get('disposition', {}).get('attached_pic') == 1) for s in streams):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise PipelineError('Choose an audio-only file.', 415) from None
        if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION:
            raise PipelineError('Audio must be up to 10 minutes.', 413)
        result = ingest._run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-protocol_whitelist', 'file,pipe', '-format_whitelist', fmt, '-i', str(path), '-t', str(MAX_DURATION), '-map', '0:a:0', '-ac', '1', '-ar', '44100', '-vn', str(analysis)], timeout=180)
        if result.returncode or not analysis.is_file():
            raise PipelineError('Could not decode audio.', 415)
        return duration

    def _analyze_cached(self, sha256, analysis):
        """Reuse and persist chord/key analysis for identical audio content."""
        key = analysis_key(sha256)
        payload = self.cache.read_json(key)
        if isinstance(payload, dict) and payload.get('version') == 1 and isinstance(payload.get('segments'), list):
            try:
                segments = [
                    ChordSegment(
                        float(item['start_s']),
                        float(item['end_s']),
                        Chord(
                            None if item.get('root_pc') is None else int(item['root_pc']),
                            str(item.get('quality') or ''),
                            None if item.get('bass_pc') is None else int(item['bass_pc']),
                        ),
                    )
                    for item in payload['segments']
                ]
                if all(math.isfinite(s.start_s) and math.isfinite(s.end_s) and s.end_s >= s.start_s for s in segments):
                    key_text = payload.get('key')
                    return segments, (parse_key(key_text) if key_text else None), float(payload.get('confidence', 0.0))
            except (KeyError, TypeError, ValueError):
                pass
        segments = analyze_chords(str(analysis))
        estimate = estimate_key(segments)
        try:
            self.cache.write_json(key, {
                'version': 1,
                'segments': [
                    {'start_s': s.start_s, 'end_s': s.end_s,
                     'root_pc': s.chord.root_pc, 'bass_pc': s.chord.bass_pc,
                     'quality': s.chord.quality}
                    for s in segments
                ],
                'key': format_key(estimate.key) if estimate.key else None,
                'confidence': estimate.confidence,
            })
        except (OSError, MediaCacheError):
            log.warning('Could not cache chord analysis')
        return segments, estimate.key, estimate.confidence

    def _cleanup_transfer(self, task):
        transfer_key = task.get('transfer_key')
        if not transfer_key or not self.store:
            return
        try:
            self.store.delete(transfer_key)
        except StorageError:
            return
        with db._write_lock, self.conn:
            self.conn.execute("UPDATE private_tasks SET transfer_key=NULL WHERE id=? AND transfer_key=?", (task['id'], transfer_key))

    def _process(self, task):
        task = dict(task)
        with db._write_lock:
            current = self.conn.execute("SELECT * FROM private_tasks WHERE id=?", (task['id'],)).fetchone()
            if current is not None:
                task = dict(current)
        try:
            plan = self.account_plan(task['user_id'])
            with tempfile.TemporaryDirectory(dir=self.cache.staging_root) as tmp:
                folder = Path(tmp)
                if task['kind'] == 'import':
                    analysis = folder / 'analysis.wav'
                    is_url = bool(task.get('source_url'))
                    if is_url:
                        url = task['source_url']
                        try:
                            ingest.check_youtube_url(url)
                            fetched = ingest.ingest_url(url, folder)
                        except ingest.IngestError as exc:
                            raise PipelineError(str(exc), exc.status_code) from None
                        path = Path(fetched.original_path)
                        suffix = path.suffix.lower().lstrip('.')
                        if suffix not in FORMATS:
                            raise PipelineError('Unsupported audio format from that link.', 415)
                        if not 0 < path.stat().st_size <= min(plan['max_upload_bytes'], MAX_MEDIA_BYTES):
                            raise PipelineError('Audio exceeds your plan limits.', 413)
                        duration = self._prepare_audio(path, suffix, analysis)
                        if duration > plan['max_duration_seconds']:
                            raise PipelineError('Audio exceeds your plan limits.', 413)
                        title = ingest._display_title(fetched.title)
                        artist = ingest.display_artist(fetched.artist)
                        track = ingest._strip_track_junk(ingest._clean_field(fetched.track) or ingest.clean_title(title))
                    else:
                        transfer_key = task.get('transfer_key')
                        transfer_sha = task.get('transfer_sha256')
                        if not self.store or not transfer_key or not transfer_sha:
                            raise PipelineError('Upload transfer is missing. Please upload again.', 410)
                        path = folder / ('source.' + task['suffix'])
                        suffix = task['suffix']
                        try:
                            self.store.download(transfer_key, path, task['bytes'], transfer_sha)
                        except StorageError:
                            raise PipelineError('Could not retrieve uploaded audio for processing.', 503) from None
                        duration = self._prepare_audio(path, suffix, analysis)
                        if duration > plan['max_duration_seconds'] or task['bytes'] > plan['max_upload_bytes']:
                            raise PipelineError('Audio exceeds your plan limits.', 413)
                        with db._write_lock:
                            row = self.conn.execute("SELECT title,artist,track FROM songs WHERE id=?", (task['song_id'],)).fetchone()
                        title = row['title'] if row else ''
                        tags = ingest.probe_tags(path)
                        tag_artist, tag_track = ingest.tags_metadata(tags)
                        parsed_artist, parsed_track = ingest.parse_artist_title(title, known_artist=tag_artist)
                        artist = tag_artist or parsed_artist or (row['artist'] if row else None)
                        track = tag_track or parsed_track or (row['track'] if row else None) or title
                    source_sha = digest_file(path)
                    segments, detected_key, confidence = self._analyze_cached(source_sha, analysis)
                    expires = now() + min(RETENTION_SECONDS, plan['media_retention_hours'] * 3600)
                    if expires <= now():
                        raise PipelineError("The original audio expired during processing.", 410)
                    entry = self.cache.store_original(path, suffix, expected_sha256=source_sha)
                    self._register_media(task['song_id'], task['user_id'], None, entry, suffix, expires)
                    db.save_chords(self.conn, task['song_id'], segments)
                    db.set_detected_key(self.conn, task['song_id'], detected_key, confidence)
                    with db._write_lock, self.conn:
                        self.conn.execute("UPDATE songs SET title=?,artist=?,track=?,duration_s=?,status='ready' WHERE id=?", (title or None, artist or None, track or None, duration, task['song_id']))
                else:
                    with db._write_lock:
                        original = self._media(task['song_id'])
                        variant = self.conn.execute('SELECT * FROM transpositions WHERE id=? AND user_id=?', (task['variant_id'], task['user_id'])).fetchone()
                    if original is None or variant is None:
                        raise PipelineError('Original audio has expired.', 410)
                    original_path = self._materialize(original, folder)
                    source_sha = original['sha256'] or digest_file(original_path)
                    if variant['vocals'] == 'off':
                        base_id = db.transposition_id(self.conn, task['song_id'], 0, 'on', 'off')
                        with db._write_lock:
                            base = self._media(task['song_id'], base_id)
                        if base is None:
                            instrumental = remove_vocals(original_path, folder / 'vocals')
                            entry = self.cache.store_file(
                                instrumental, variant_key(source_sha, 0, 'on', 'off'))
                            self._register_media(task['song_id'], task['user_id'], base_id,
                                                 entry, 'mp3', original['expires_at'])
                            with db._write_lock:
                                base = self._media(task['song_id'], base_id)
                            if base is None:
                                raise PipelineError('Could not prepare the instrumental.', 503)
                        if variant['semitones'] != 0:
                            base_path = self._materialize(base, folder)
                            output = render_shifted(base_path, folder, variant['semitones'])
                            entry = self.cache.store_file(
                                output, variant_key(source_sha, variant['semitones'], 'on', 'off'))
                            self._register_media(task['song_id'], task['user_id'], variant['id'],
                                                 entry, 'mp3', original['expires_at'])
                    else:
                        output = render_shifted(original_path, folder, variant['semitones'])
                        entry = self.cache.store_file(
                            output, variant_key(source_sha, variant['semitones'], 'on', 'on'))
                        self._register_media(task['song_id'], task['user_id'], variant['id'],
                                             entry, 'mp3', original['expires_at'])
            with db._write_lock, self.conn:
                self.conn.execute("UPDATE private_tasks SET status='done',updated_at=? WHERE id=?", (now(), task['id']))
        except PipelineError as e:
            self.fail(task, str(e))
        except SeparationError as e:
            self.fail(task, str(e))
        except Exception:
            log.warning('Private processing failed (details withheld)')
            self.fail(task, 'Processing failed. No quota charged.')
        finally:
            if task['kind'] == 'import' and not task.get('source_url'):
                self.stage_path(task).unlink(missing_ok=True)
                self._cleanup_transfer(task)

    def _sweep_orphans(self, *, min_age=None):
        with db._write_lock:
            keys = {row[0] for row in self.conn.execute(
                "SELECT DISTINCT cache_key FROM private_media "
                "WHERE cache_key IS NOT NULL AND state!='deleted'")}
            shas = {row[0] for row in self.conn.execute(
                "SELECT DISTINCT sha256 FROM private_media "
                "WHERE sha256 IS NOT NULL AND state!='deleted'")}
        return self.cache.sweep_orphans(keys, shas, min_age=min_age)

    def _gc(self):
        # Deny expired playback before deletion even if R2 is unavailable.
        with db._write_lock, self.conn:
            self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE state='ready' AND expires_at<=?", (now(),))
            rows = self.conn.execute(
                "SELECT id,object_key,cache_key,sha256 FROM private_media "
                "WHERE state='delete_pending' ORDER BY (object_key IS NOT NULL),expires_at LIMIT 25"
            ).fetchall()
            self.conn.execute("UPDATE songs SET status='expired' WHERE status='ready' AND id IN (SELECT song_id FROM private_media WHERE variant_id IS NULL AND expires_at<=?)", (now(),))
            self.conn.execute("UPDATE private_alignments SET text=NULL,result=NULL,digest='',stage=NULL,status='failed',error='Song expired.' WHERE song_id IN (SELECT id FROM songs WHERE status IN ('expired','deleted')) AND status!='running' AND (text IS NOT NULL OR result IS NOT NULL OR digest!='')")
        for row in rows:
            # Local eviction is independent of legacy R2 deletion. An expired
            # row must stop counting toward local storage and must release its
            # cached file/analysis even when R2 is unavailable; only the row's
            # remote object deletion is retried later.
            if row['cache_key']:
                with db._write_lock, self.conn:
                    self.conn.execute("UPDATE private_media SET cache_key=NULL WHERE id=?", (row['id'],))
                    refs = self.conn.execute(
                        "SELECT count(*) FROM private_media WHERE cache_key=? AND state!='deleted'",
                        (row['cache_key'],)).fetchone()[0]
                if refs == 0:
                    self.cache.remove(row['cache_key'])
            if row['sha256']:
                with db._write_lock:
                    refs = self.conn.execute(
                        "SELECT count(*) FROM private_media WHERE sha256=? AND state!='deleted' AND id!=?",
                        (row['sha256'], row['id'])).fetchone()[0]
                if refs == 0:
                    try:
                        self.cache.remove(analysis_key(row['sha256']))
                    except MediaCacheError:
                        pass
            if row['object_key']:
                if not self.store:
                    continue
                try:
                    self.store.delete(row['object_key'])
                except StorageError:
                    continue
            with db._write_lock, self.conn:
                self.conn.execute(
                    "UPDATE private_media SET state='deleted',object_key=NULL,cache_key=NULL "
                    "WHERE id=? AND state='delete_pending'", (row['id'],))
        # R2 only holds short-lived transfer objects; remove them once terminal.
        if self.store:
            with db._write_lock:
                transfers = self.conn.execute("SELECT id,transfer_key FROM private_tasks WHERE transfer_key IS NOT NULL AND status IN ('done','failed') LIMIT 25").fetchall()
            for transfer in transfers:
                try:
                    self.store.delete(transfer['transfer_key'])
                except StorageError:
                    continue
                with db._write_lock, self.conn:
                    self.conn.execute("UPDATE private_tasks SET transfer_key=NULL WHERE id=?", (transfer['id'],))

    def _claim_next(self):
        with self._inflight_lock:
            inflight = tuple(self._inflight)
        busy_tasks = tuple(item_id for kind, item_id in inflight if kind == 'task')
        busy_align = tuple(item_id for kind, item_id in inflight if kind == 'alignment')
        with db._write_lock:
            if busy_tasks:
                marks = ','.join('?' * len(busy_tasks))
                row = self.conn.execute(
                    f"SELECT * FROM private_tasks WHERE status='queued' AND id NOT IN ({marks}) "
                    "ORDER BY created_at,id LIMIT 1", busy_tasks).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT * FROM private_tasks WHERE status='queued' "
                    "ORDER BY created_at,id LIMIT 1").fetchone()
            if row is not None:
                return 'task', dict(row)
            if busy_align:
                marks = ','.join('?' * len(busy_align))
                align = self.conn.execute(
                    f"SELECT * FROM private_alignments WHERE status='queued' AND id NOT IN ({marks}) "
                    "ORDER BY created_at,rowid LIMIT 1", busy_align).fetchone()
            else:
                align = self.conn.execute(
                    "SELECT * FROM private_alignments WHERE status='queued' "
                    "ORDER BY created_at,rowid LIMIT 1").fetchone()
            if align is not None:
                return 'alignment', dict(align)
        return None

    def _dispatch(self):
        limit = self.pool.max_workers
        while not self.stop_event.is_set():
            with self._inflight_lock:
                if len(self._inflight) >= limit:
                    return
            claimed = self._claim_next()
            if claimed is None:
                return
            kind, payload = claimed
            key = (kind, payload['id'])
            with self._inflight_lock:
                if key in self._inflight:
                    continue
                self._inflight.add(key)
            try:
                self.pool.submit((kind, payload))
            except Exception:
                with self._inflight_lock:
                    self._inflight.discard(key)
                raise

    def _run_job(self, item):
        kind, payload = item
        task_id = payload['id']
        try:
            with _render_gate:
                if kind == 'task':
                    with db._write_lock, self.conn:
                        changed = self.conn.execute(
                            "UPDATE private_tasks SET status='running',updated_at=? "
                            "WHERE id=? AND status='queued'", (now(), task_id)).rowcount
                    if changed == 1:
                        self._process(payload)
                else:
                    with db._write_lock, self.conn:
                        changed = self.conn.execute(
                            "UPDATE private_alignments SET status='running',"
                            "stage='preparing',updated_at=? "
                            "WHERE id=? AND status='queued'",
                            (now(), task_id)).rowcount
                    if changed == 1:
                        self._process_alignment(payload)
        except Exception:
            log.warning('Private processing worker failed; state will be reconciled')
        finally:
            with self._inflight_lock:
                self._inflight.discard((kind, task_id))
            self.wake.set()

    def _loop(self):
        next_gc = 0
        next_sweep = time.monotonic() + 3600
        while not self.stop_event.is_set():
            try:
                with self._inflight_lock:
                    idle = not self._inflight
                if idle:
                    if time.monotonic() >= next_gc:
                        self._gc()
                        next_gc = time.monotonic() + 60
                    if time.monotonic() >= next_sweep:
                        try:
                            self._sweep_orphans(min_age=3600)
                        except Exception:
                            log.warning('Private cache orphan sweep failed; retrying')
                        next_sweep = time.monotonic() + 3600
                if self.enabled:
                    self._dispatch()
            except Exception:
                log.warning('Private queue housekeeping failed; retrying')
            self.wake.wait(1)
            self.wake.clear()
