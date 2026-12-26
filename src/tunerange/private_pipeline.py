"""Durable, bounded private import/render queue. Only verified account UUIDs enter here.
File uploads and single-link YouTube imports both enter here. Media is never shared across accounts, even if bytes match.
"""
from __future__ import annotations
import math
import json
import logging
import threading
import time
import tempfile
import shutil
from pathlib import Path
from uuid import UUID, uuid4
from . import db, ingest, alignment
from .storage import R2Store, StorageError, object_key, MAX_MEDIA_BYTES, RETENTION_SECONDS
from .analyze import analyze_chords
from .keyfinder import estimate_key
from .render import render_shifted, _render_gate
from .separate import remove_vocals, SeparationError, available as separation_available
from .cloud_metadata import AccountUnavailable,CloudUnavailable

log=logging.getLogger(__name__)
IMPORTS_PER_DAY=3
RENDERS_PER_DAY=6
MAX_DURATION=600
MAX_PENDING=5
MAX_ATTEMPTS=24
STORAGE_CAP=8*1024**3
ACTIVE=('reserved','queued','running')
FORMATS={'mp3':('mp3','audio/mpeg'),'wav':('wav','audio/wav'),'m4a':('mov','audio/mp4'),'flac':('flac','audio/flac')}
SCHEMA='''
CREATE TABLE IF NOT EXISTS private_tasks(
 id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('import','render')),
 variant_id TEXT, request_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('reserved','queued','running','done','failed')),
 suffix TEXT, bytes INTEGER NOT NULL DEFAULT 0, source_url TEXT, error TEXT,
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
 variant_id TEXT, object_key TEXT NOT NULL UNIQUE,
 suffix TEXT NOT NULL, bytes INTEGER NOT NULL CHECK(bytes > 0), sha256 TEXT,
 state TEXT NOT NULL CHECK(state IN ('staged','ready','delete_pending','deleted')),
 created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
 FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE,
 FOREIGN KEY(variant_id,song_id,user_id) REFERENCES transpositions(id,song_id,user_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS private_one_original ON private_media(song_id) WHERE variant_id IS NULL AND state IN ('staged','ready');
CREATE UNIQUE INDEX IF NOT EXISTS private_one_variant ON private_media(variant_id) WHERE variant_id IS NOT NULL AND state IN ('staged','ready');
CREATE INDEX IF NOT EXISTS private_media_expiry ON private_media(state,expires_at);
'''

class PipelineError(Exception):
    def __init__(self, message, status=400): super().__init__(message); self.status=status

def uid(v): return str(UUID(str(v)))

def now(): return int(time.time())

def day_start(): return now()//86400*86400

class PrivatePipeline:
    def __init__(self,conn,settings,store: R2Store|None,enabled=False,cloud=None,allowed_users=None):
        self.conn=conn;self.settings=settings;self.store=store;self.enabled=bool(enabled and store);self.cloud=cloud;self.allowed_users=allowed_users
        self.stage=settings.work_dir/'private-staging';self.stage.mkdir(parents=True,exist_ok=True,mode=0o700);self.stage.chmod(0o700)
        self.stop_event=threading.Event();self.wake=threading.Event();self.thread=None
        with db._write_lock:
            self.conn.executescript(SCHEMA + alignment.SCHEMA)
            task_columns={row["name"] for row in self.conn.execute("PRAGMA table_info(private_tasks)")}
            if "source_url" not in task_columns:
                self.conn.execute("ALTER TABLE private_tasks ADD COLUMN source_url TEXT")
            self.conn.commit()
    def start(self):
        if not self.store or self.thread: return
        with db._write_lock,self.conn:
            self.conn.execute("UPDATE songs SET status='failed' WHERE id IN (SELECT song_id FROM private_tasks WHERE kind='import' AND status IN ('reserved','running'))")
            self.conn.execute("UPDATE private_tasks SET status='failed',error='Interrupted by restart; no quota charged.',updated_at=? WHERE status IN ('reserved','running')",(now(),))
            self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE state='staged' OR (state='ready' AND variant_id IS NULL AND song_id IN (SELECT id FROM songs WHERE status='failed'))")
            self.conn.execute("UPDATE private_alignments SET status='failed',text=NULL,error='Interrupted by restart.',updated_at=? WHERE status='running'",(now(),))
        # Failed/incomplete upload scratch is never kept across a restart.
        for path in self.stage.iterdir():
            if path.is_dir() and not path.is_symlink() and path.name.startswith("tmp"):
                shutil.rmtree(path,ignore_errors=True)
            elif path.is_file() and not path.is_symlink():
                task=path.stem
                with db._write_lock: row=self.conn.execute("SELECT 1 FROM private_tasks WHERE id=? AND status='queued'",(task,)).fetchone()
                if row is None: path.unlink(missing_ok=True)
        self.thread=threading.Thread(target=self._loop,daemon=True,name='singerist-private-worker');self.thread.start()
    def stop(self):
        self.stop_event.set();self.wake.set()
        if self.thread: self.thread.join(15)
        return not self.thread or not self.thread.is_alive()
    def can_use(self,user):
        return bool(self.enabled and user and (self.allowed_users is None or user in self.allowed_users))
    def ensure_enabled(self,user):
        if not self.can_use(user): raise PipelineError('Private uploads are not enabled for this account yet.',503)
    def _lookup(self,user,request_id):
        return self.conn.execute('SELECT * FROM private_tasks WHERE user_id=? AND request_id=?',(user,request_id)).fetchone()
    def account_plan(self,user):
        limits={'daily_imports':IMPORTS_PER_DAY,'daily_renders':RENDERS_PER_DAY,'max_active_jobs':1,'max_duration_seconds':MAX_DURATION,'max_upload_bytes':MAX_MEDIA_BYTES,'media_retention_hours':48}
        if self.cloud is not None:
            try: resolved=self.cloud.plan(user)
            except AccountUnavailable as exc:raise PipelineError(str(exc),403) from None
            except CloudUnavailable:raise PipelineError('Account verification temporarily unavailable. Please retry.',503) from None
            limits={k:min(v,int(resolved[k])) for k,v in limits.items()}
        return limits
    def _limits(self,user,kind,plan=None):
        # All calls occur inside the same serialized transaction. Reservations
        # count against the quota until completed or failed; failed work is free.
        active=self.conn.execute("SELECT count(*) FROM private_tasks WHERE status IN ('reserved','queued','running')").fetchone()[0]
        active+=self.conn.execute("SELECT count(*) FROM private_alignments WHERE status IN ('queued','running')").fetchone()[0]
        if self.conn.execute("SELECT 1 FROM private_alignments WHERE user_id=? AND status IN ('queued','running')",(user,)).fetchone(): raise PipelineError('A lyric alignment is already in progress.',429)
        if active>=MAX_PENDING: raise PipelineError('Processing queue is full. Please try again later.',429)
        if self.conn.execute("SELECT 1 FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running')",(user,)).fetchone(): raise PipelineError('You already have a song or transposition being processed.',429)
        used=self.conn.execute("SELECT count(*) FROM private_tasks WHERE user_id=? AND kind=? AND created_at>=? AND status!='failed'",(user,kind,day_start())).fetchone()[0]
        if used>=((plan or {}).get('daily_imports',IMPORTS_PER_DAY) if kind=='import' else (plan or {}).get('daily_renders',RENDERS_PER_DAY)): raise PipelineError('Your daily free plan limit is reached. Try after midnight UTC.',429)
        attempts=self.conn.execute('SELECT count(*) FROM private_tasks WHERE user_id=? AND created_at>=?',(user,day_start())).fetchone()[0]
        if attempts>=MAX_ATTEMPTS: raise PipelineError('Too many attempts today. Try again tomorrow.',429)
    def reserve_import(self,user,request_id,filename,length):
        self.ensure_enabled(user);user=uid(user);request_id=uid(request_id);plan=self.account_plan(user)
        suffix=Path(filename).suffix.lower().lstrip('.')
        if suffix not in FORMATS: raise PipelineError('Choose an MP3, WAV, M4A or FLAC file.',415)
        if not 0<length<=plan['max_upload_bytes']: raise PipelineError('Audio file must be between 1 byte and 50 MB.',413)
        title=ingest._display_title(Path(filename).stem)
        parsed_artist,parsed_track=ingest.parse_artist_title(title)
        with db._write_lock,self.conn:
            prior=self._lookup(user,request_id)
            if prior:
                if prior['kind']!='import' or prior['bytes']!=length or prior['suffix']!=suffix: raise PipelineError('This request ID refers to a different upload.',409)
                return dict(prior),False
            self._limits(user,'import',plan); task=str(uuid4()); public=str(uuid4()); ts=now()
            song=self.conn.execute("INSERT INTO songs(title,source_kind,source_ref,artist,track) VALUES (?,'upload',NULL,?,?)",(title,parsed_artist or None,parsed_track or title)).lastrowid
            self.conn.execute('INSERT INTO song_owners(song_id,user_id,public_id) VALUES(?,?,?)',(song,user,public))
            self.conn.execute('INSERT INTO private_tasks(id,song_id,user_id,kind,request_id,status,suffix,bytes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',(task,song,user,'import',request_id,'reserved',suffix,length,ts,ts))
            return dict(self._lookup(user,request_id)),True
    def reserve_url(self,user,request_id,url):
        self.ensure_enabled(user);user=uid(user);request_id=uid(request_id);plan=self.account_plan(user)
        url=(url or "").strip()
        try: ingest.check_youtube_url(url)
        except ingest.IngestError as exc: raise PipelineError(str(exc),exc.status_code) from None
        with db._write_lock,self.conn:
            prior=self._lookup(user,request_id)
            if prior:
                if prior['kind']!='import' or prior['source_url']!=url: raise PipelineError('This request ID refers to a different link.',409)
                return dict(prior),False
            self._limits(user,'import',plan);task=str(uuid4());public=str(uuid4());ts=now()
            song=self.conn.execute("INSERT INTO songs(title,source_kind,source_ref) VALUES (?,'url',?)",(ingest._display_title(url),url)).lastrowid
            self.conn.execute('INSERT INTO song_owners(song_id,user_id,public_id) VALUES(?,?,?)',(song,user,public))
            self.conn.execute('INSERT INTO private_tasks(id,song_id,user_id,kind,request_id,status,suffix,bytes,source_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(task,song,user,'import',request_id,'queued',None,0,url,ts,ts))
        self.wake.set()
        return dict(self._lookup(user,request_id)),True
    def stage_path(self,task): return self.stage/(uid(task['id'])+'.'+task['suffix'])
    def queue_import(self,task):
        path=self.stage_path(task)
        if not path.is_file() or path.stat().st_size!=task['bytes']: raise PipelineError('Upload incomplete.',400)
        with db._write_lock,self.conn:
            changed=self.conn.execute("UPDATE private_tasks SET status='queued',updated_at=? WHERE id=? AND user_id=? AND status='reserved'",(now(),task['id'],task['user_id'])).rowcount
            if changed!=1: raise PipelineError('Upload no longer active.',409)
        self.wake.set()
    def fail(self,task,message):
        with db._write_lock,self.conn:
            self.conn.execute("UPDATE private_tasks SET status='failed',error=?,updated_at=? WHERE id=? AND status IN ('reserved','queued','running')",(message[:200],now(),task['id']))
            if task['kind']=='import': self.conn.execute("UPDATE songs SET status='failed' WHERE id=? AND status!='ready'",(task['song_id'],))
    def _media(self,song,variant=None):
        return self.conn.execute("SELECT * FROM private_media WHERE song_id=? AND variant_id IS ? AND state='ready' AND expires_at>?",(song,variant,now())).fetchone()
    def instrumental_available(self,song_id):
        with db._write_lock:
            if self._media(song_id) is None: return False
            cached=self.conn.execute(
                "SELECT 1 FROM private_media m JOIN transpositions t ON t.id=m.variant_id "
                "WHERE m.song_id=? AND m.state='ready' AND m.expires_at>? "
                "AND t.semitones=0 AND t.drums='on' AND t.vocals='off'",
                (song_id,now())).fetchone()
        return bool(cached) or separation_available()
    def reserve_render(self,user,public_id,shift,request_id,vocals='on'):
        self.ensure_enabled(user);user=uid(user);request_id=uid(request_id);plan=self.account_plan(user)
        if not isinstance(shift,int) or isinstance(shift,bool) or not -self.settings.max_semitones<=shift<=self.settings.max_semitones: raise PipelineError('Choose a supported key shift.',400)
        if vocals not in ('on','off'): raise PipelineError('vocals must be on or off.',400)
        with db._write_lock:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song: raise PipelineError('No such song.',404)
            if song['status']!='ready' or self._media(song['id']) is None: raise PipelineError('The original audio has expired or is not ready.',410)
            if shift==0 and vocals=='on': return {'status':'done','song_id':public_id,'transposition_id':None,'cached':True}
            variant=db.transposition_id(self.conn,song['id'],shift,'on',vocals)
            if self._media(song['id'],variant): return {'status':'done','song_id':public_id,'transposition_id':variant,'cached':True}
            with self.conn:
                existing=self._lookup(user,request_id)
                if existing:
                    if existing['variant_id']!=variant: raise PipelineError('Request ID already used.',409)
                    return self.task_view(user,existing['id'])
                active=self.conn.execute("SELECT id FROM private_tasks WHERE user_id=? AND variant_id=? AND status IN ('queued','running')",(user,variant)).fetchone()
                if active: return self.task_view(user,active['id'])
                self._limits(user,'render',plan);task=str(uuid4());ts=now()
                self.conn.execute("INSERT INTO private_tasks(id,song_id,user_id,kind,variant_id,request_id,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?)",(task,song['id'],user,'render',variant,request_id,ts,ts))
            self.wake.set(); return self.task_view(user,task)
    def reserve_alignment(self,user,public_id,text,language,rights):
        self.ensure_enabled(user);user=uid(user);self.account_plan(user)
        if not rights: raise PipelineError("Confirm rights to the uploaded audio and supplied lyrics.",400)
        if not alignment.available(self.settings.data_dir): raise PipelineError("Alignment engine is not ready.",503)
        try: text=alignment.validate_reference(text,language)
        except ValueError as exc: raise PipelineError(str(exc),400) from None
        digest=alignment.fingerprint(text,language)
        with db._write_lock,self.conn:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song: raise PipelineError("No such song.",404)
            if song["status"]!="ready" or self._media(song["id"]) is None:
                raise PipelineError("Alignment requires your song's unexpired audio.",410)
            old=self.conn.execute("SELECT * FROM private_alignments WHERE song_id=? AND user_id=? AND digest!='' ORDER BY created_at DESC,rowid DESC LIMIT 1",(song["id"],user)).fetchone()
            if old and old["digest"]==digest and old["status"] in ("queued","running","done"): return self.alignment_view(user,public_id)
            # Newly saved words replace an obsolete active run for this song:
            # cancel its row now so it can never publish stale timings later.
            if old and old["digest"]!=digest and old["status"] in ("queued","running"):
                self.conn.execute(
                    "UPDATE private_alignments SET text=NULL,result=NULL,digest='',"
                    "status='failed',error='Lyrics changed.',updated_at=? WHERE id=? AND status IN ('queued','running')",
                    (now(),old["id"]))
            if self.conn.execute("SELECT count(*) FROM private_alignments WHERE user_id=? AND created_at>=?",(user,day_start())).fetchone()[0]>=3:
                raise PipelineError("Three alignment attempts per UTC day. Try tomorrow.",429)
            active=self.conn.execute("SELECT count(*) FROM private_tasks WHERE status IN ('reserved','queued','running')").fetchone()[0]+self.conn.execute("SELECT count(*) FROM private_alignments WHERE status IN ('queued','running')").fetchone()[0]
            if active>=MAX_PENDING or self.conn.execute("SELECT 1 FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running')",(user,)).fetchone() or self.conn.execute("SELECT 1 FROM private_alignments WHERE user_id=? AND status IN ('queued','running')",(user,)).fetchone():
                raise PipelineError("Processing queue is busy. Try again later.",429)
            ts=now()
            # A new attempt supersedes any earlier result: until it finishes,
            # no aligned sheet may be served from the previous lyrics.
            self.conn.execute("UPDATE private_alignments SET result=NULL WHERE song_id=? AND status='done'",(song["id"],))
            self.conn.execute("INSERT INTO private_alignments(id,song_id,user_id,digest,text,language,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?)",(str(uuid4()),song["id"],user,digest,text,language,ts,ts))
        self.wake.set()
        return self.alignment_view(user,public_id)

    def invalidate_alignment(self,user,public_id,error=None):
        """Drop queued, running, or completed alignment for changed lyrics."""
        self.ensure_enabled(user);user=uid(user)
        with db._write_lock,self.conn:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song: return False
            self.conn.execute(
                "UPDATE private_alignments SET text=NULL,result=NULL,digest='',"
                "status='failed',error=?,updated_at=? WHERE song_id=? AND user_id=?"
                " AND (status IN ('queued','running') OR result IS NOT NULL OR digest!='')",
                (error,now(),song["id"],user))
        return True

    def alignment_view(self,user,public_id):
        with db._write_lock:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song or song["status"]=="deleted": raise PipelineError("No such song.",404)
            if song["status"]=="expired":
                return {"available":False,"status":"none","reason":"expired"}
            if song["status"]!="ready":
                return {"available":False,"status":"none","reason":"processing"}
            if self._media(song["id"]) is None:
                return {"available":False,"status":"none","reason":"expired"}
            if not self.can_use(user):
                return {"available":False,"status":"none","reason":"disabled"}
            if not alignment.available(self.settings.data_dir):
                return {"available":False,"status":"none","reason":"engine"}
            row=self.conn.execute("SELECT status,error FROM private_alignments WHERE song_id=? AND user_id=? AND digest!='' ORDER BY created_at DESC,rowid DESC LIMIT 1",(song["id"],user)).fetchone()
            return {"available":True,"status":row["status"] if row else "none","error":row["error"] if row else None}

    def remove_alignment(self,user,public_id):
        self.ensure_enabled(user)
        with db._write_lock,self.conn:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song: raise PipelineError("No such song.",404)
            if self.conn.execute("SELECT 1 FROM private_alignments WHERE song_id=? AND status IN ('queued','running')",(song["id"],)).fetchone():
                raise PipelineError("Wait for alignment to finish.",409)
            self.conn.execute("UPDATE private_alignments SET text=NULL,result=NULL,digest='',error=NULL,status='failed' WHERE song_id=? AND user_id=?",(song["id"],user))
        return self.alignment_view(user,public_id)

    def aligned_result(self,song_id):
        with db._write_lock:
            if self._media(song_id) is None: return None
            # Only the latest attempt counts: a newer queued/failed run must
            # never resurrect an earlier done result built from old lyrics.
            row=self.conn.execute("SELECT status,result FROM private_alignments WHERE song_id=? AND digest!='' ORDER BY created_at DESC,rowid DESC LIMIT 1",(song_id,)).fetchone()
            return json.loads(row["result"]) if row and row["status"]=="done" and row["result"] else None

    def _process_alignment(self,task):
        try:
            self.ensure_enabled(task["user_id"]);self.account_plan(task["user_id"])
            with db._write_lock:
                current=self.conn.execute("SELECT status,digest FROM private_alignments WHERE id=?",(task["id"],)).fetchone()
                if not current or not current["digest"] or current["status"] not in ("queued","running"):
                    return
                if current["status"]=="queued":
                    self.conn.execute("UPDATE private_alignments SET status='running',updated_at=? WHERE id=? AND status='queued'",(now(),task["id"]))
                    self.conn.commit()
                original=self._media(task["song_id"]);song=db.get_song(self.conn,task["song_id"])
            if original is None or not song or song["status"]!="ready": raise ValueError("Original audio expired.")
            with tempfile.TemporaryDirectory(dir=self.stage) as tmp:
                folder=Path(tmp);path=folder/("source."+original["suffix"])
                self.store.download(original["object_key"],path,original["bytes"],original["sha256"])
                # Decode only the song's stored original audio; no URL fetching.
                decoded=folder/"alignment.wav"; duration=self._prepare_audio(path,original["suffix"],decoded)
                result=alignment.align_locally(self.settings.data_dir,decoded,task["text"],task["language"],duration,folder)
            with db._write_lock,self.conn:
                current=self.conn.execute("SELECT status,digest FROM private_alignments WHERE id=?",(task["id"],)).fetchone()
                if not current or current["status"]!="running" or not current["digest"]:
                    return  # Superseded or invalidated while the aligner ran.
                if self._media(task["song_id"]) is None: raise ValueError("Original audio expired.")
                self.conn.execute("UPDATE private_alignments SET result=NULL,text=NULL,digest='' WHERE song_id=? AND user_id=? AND status='done' AND id!=?",(task["song_id"],task["user_id"],task["id"]))
                self.conn.execute("UPDATE private_alignments SET status='done',text=NULL,result=?,updated_at=? WHERE id=? AND status='running' AND digest!=''",(json.dumps(result,ensure_ascii=False),now(),task["id"]))
        except Exception:
            with db._write_lock,self.conn:
                current=self.conn.execute("SELECT status FROM private_alignments WHERE id=?",(task["id"],)).fetchone()
                if not current or current["status"]!="running": return
                self.conn.execute("UPDATE private_alignments SET result=NULL WHERE song_id=? AND user_id=? AND status='done' AND id!=?",(task["song_id"],task["user_id"],task["id"]))
                self.conn.execute("UPDATE private_alignments SET status='failed',text=NULL,result=NULL,error='Could not reliably align these lyrics. Check the version and try again.',updated_at=? WHERE id=? AND status='running'",(now(),task["id"]))

    def active_tasks(self,user):
        with db._write_lock:
            ids=self.conn.execute("SELECT id FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running') ORDER BY created_at",(user,)).fetchall()
            return [self.task_view(user,r['id']) for r in ids]
    def task_view(self,user,task_id):
        with db._write_lock:
            r=self.conn.execute('SELECT t.*,o.public_id FROM private_tasks t JOIN song_owners o ON o.song_id=t.song_id AND o.user_id=t.user_id WHERE t.id=? AND t.user_id=?',(task_id,user)).fetchone()
            if not r: raise PipelineError('No such processing job.',404)
            return {'id':r['id'],'song_id':r['public_id'],'transposition_id':r['variant_id'],'status':r['status'],'error':r['error'],'cached':False}
    def audio_url(self,user,public_id,shift,vocals='on'):
        self.account_plan(user)
        with db._write_lock:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song: raise PipelineError('No such song.',404)
            if not self.store: raise PipelineError('Storage unavailable.',503)
            if song['status']!='ready': raise PipelineError('Audio is not ready or has expired.',410)
            variant=None
            if shift or vocals!='on':
                row=self.conn.execute("SELECT id FROM transpositions WHERE song_id=? AND user_id=? AND semitones=? AND drums='on' AND vocals=?",(song['id'],user,shift,vocals)).fetchone()
                if not row: raise PipelineError('Instrumental is not ready.' if vocals!='on' and not shift else 'Transposition is not ready.',409)
                variant=row['id']
            media=self._media(song['id'],variant)
            if not media: raise PipelineError('Audio is not ready or has expired.',410 if not shift and vocals=='on' else 409)
            return self.store.get_url(media['object_key'],media['expires_at']),variant
    def usage(self,user):
        plan=self.account_plan(user)
        with db._write_lock:
            counts={k:self.conn.execute("SELECT count(*) FROM private_tasks WHERE user_id=? AND kind=? AND created_at>=? AND status!='failed'",(user,k,day_start())).fetchone()[0] for k in ('import','render')}
            active=self.conn.execute("SELECT count(*) FROM private_tasks WHERE user_id=? AND status IN ('reserved','queued','running')",(user,)).fetchone()[0]
            active+=self.conn.execute("SELECT count(*) FROM private_alignments WHERE user_id=? AND status IN ('queued','running')",(user,)).fetchone()[0]
            return {'imports_used':counts['import'],'imports_limit':plan['daily_imports'],'renders_used':counts['render'],'renders_limit':plan['daily_renders'],'active_jobs':active,'reset_at':day_start()+86400}
    def delete_private(self,user,public_id):
        with db._write_lock,self.conn:
            song=db.get_private_song(self.conn,user,uid(public_id))
            if not song: raise PipelineError('No such song.',404)
            if self.conn.execute("SELECT 1 FROM private_tasks WHERE song_id=? AND status IN ('reserved','queued','running')",(song['id'],)).fetchone(): raise PipelineError('A job is still processing this song.',409)
            if self.conn.execute("SELECT 1 FROM private_alignments WHERE song_id=? AND status IN ('queued','running')",(song['id'],)).fetchone(): raise PipelineError('A lyric alignment is still processing.',409)
            self.conn.execute("UPDATE private_alignments SET text=NULL,result=NULL,digest='',status='failed',error='Song deleted.' WHERE song_id=?",(song['id'],))
            self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE song_id=? AND state!='deleted'",(song['id'],))
            self.conn.execute("UPDATE private_tasks SET source_url=NULL WHERE song_id=?",(song['id'],))
            self.conn.execute("UPDATE songs SET status='deleted',title='Deleted song',lyrics=NULL,lrclib_id=NULL,lyrics_source=NULL,lyrics_source_id=NULL,lyrics_confirmed=0,source_ref=NULL,artist=NULL,track=NULL,detected_key=NULL,key_override=NULL,key_confidence=NULL,duration_s=NULL WHERE id=?",(song['id'],))
            self.conn.execute("DELETE FROM chords WHERE song_id=?",(song['id'],)); self.conn.execute("DELETE FROM sheets WHERE song_id=?",(song['id'],))
        self.wake.set(); return {'deleted':True}
    def metrics(self):
        with db._write_lock:
            return {'jobs':dict(self.conn.execute('SELECT status,count(*) FROM private_tasks GROUP BY status').fetchall()),'storage_bytes':self.conn.execute("SELECT coalesce(sum(bytes),0) FROM private_media WHERE state!='deleted'").fetchone()[0],'storage_cap_bytes':STORAGE_CAP,'queue_limit':MAX_PENDING,'active_accounts':self.conn.execute("SELECT count(distinct user_id) FROM private_tasks WHERE status IN ('reserved','queued','running')").fetchone()[0]}
    def _store_media(self,task,path,suffix,variant,expires):
        if expires<=now(): raise PipelineError("The original audio expired during processing.",410)
        size=path.stat().st_size;obj=str(uuid4());owner=db.song_ownership(self.conn,task['song_id']);key=object_key(owner['user_id'],owner['public_id'],obj,suffix)
        if not 0<size<=MAX_MEDIA_BYTES: raise PipelineError('Output file exceeds 50 MB.',413)
        with db._write_lock,self.conn:
            used=self.conn.execute("SELECT coalesce(sum(bytes),0) FROM private_media WHERE state!='deleted'").fetchone()[0]
            if used+size>STORAGE_CAP: raise PipelineError('Storage temporarily full.',503)
            self.conn.execute("INSERT INTO private_media(id,song_id,user_id,variant_id,object_key,suffix,bytes,state,created_at,expires_at) VALUES(?,?,?,?,?,?,?,'staged',?,?)",(obj,task['song_id'],task['user_id'],variant,key,suffix,size,now(),expires))
        try:
            n,digest=self.store.put(key,path,FORMATS[suffix][1]); assert n==size
            with db._write_lock,self.conn: self.conn.execute("UPDATE private_media SET state='ready',sha256=? WHERE id=? AND state='staged'",(digest,obj))
        except Exception:
            with db._write_lock,self.conn: self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE id=?",(obj,))
            raise
    def _prepare_audio(self,path,suffix,analysis):
        # Refuse containers not matching extension and all external protocols.
        fmt=FORMATS[suffix][0]
        probe=ingest._run(['ffprobe','-v','error','-protocol_whitelist','file,pipe','-format_whitelist',fmt,'-show_entries','stream=codec_type:stream_disposition=attached_pic:format=duration','-of','json',str(path)],timeout=60)
        if probe.returncode: raise PipelineError('Invalid or unsupported audio file.',415)
        try:
            data=json.loads(probe.stdout); duration=float(data['format']['duration']); streams=data['streams']
            if sum(s.get('codec_type')=='audio' for s in streams)!=1 or any(s.get('codec_type')!='audio' and not (s.get('codec_type')=='video' and s.get('disposition',{}).get('attached_pic')==1) for s in streams): raise ValueError()
        except (ValueError,KeyError,TypeError): raise PipelineError('Choose an audio-only file.',415) from None
        if not math.isfinite(duration) or not 0<duration<=MAX_DURATION: raise PipelineError('Audio must be up to 10 minutes.',413)
        result=ingest._run(['ffmpeg','-hide_banner','-loglevel','error','-y','-protocol_whitelist','file,pipe','-format_whitelist',fmt,'-i',str(path),'-t',str(MAX_DURATION),'-map','0:a:0','-ac','1','-ar','44100','-vn',str(analysis)],timeout=180)
        if result.returncode or not analysis.is_file(): raise PipelineError('Could not decode audio.',415)
        return duration
    def _process(self,task):
        try:
            plan=self.account_plan(task['user_id'])
            with tempfile.TemporaryDirectory(dir=self.stage) as tmp:
                folder=Path(tmp)
                if task['kind']=='import':
                    analysis=folder/'analysis.wav'
                    is_url=bool(task.get('source_url'))
                    if is_url:
                        url=task['source_url']
                        try:
                            ingest.check_youtube_url(url)
                            fetched=ingest.ingest_url(url,folder)
                        except ingest.IngestError as exc:
                            raise PipelineError(str(exc),exc.status_code) from None
                        path=Path(fetched.original_path);suffix=path.suffix.lower().lstrip('.')
                        if suffix not in FORMATS: raise PipelineError('Unsupported audio format from that link.',415)
                        if not 0<path.stat().st_size<=min(plan['max_upload_bytes'],MAX_MEDIA_BYTES): raise PipelineError('Audio exceeds your plan limits.',413)
                        duration=self._prepare_audio(path,suffix,analysis)
                        if duration>plan['max_duration_seconds']: raise PipelineError('Audio exceeds your plan limits.',413)
                        title=ingest._display_title(fetched.title)
                        artist=ingest.display_artist(fetched.artist)
                        track=ingest._strip_track_junk(ingest._clean_field(fetched.track) or ingest.clean_title(title))
                    else:
                        path=self.stage_path(task);suffix=task['suffix']
                        duration=self._prepare_audio(path,suffix,analysis)
                        if duration>plan['max_duration_seconds'] or task['bytes']>plan['max_upload_bytes']: raise PipelineError('Audio exceeds your plan limits.',413)
                        with db._write_lock:
                            row=self.conn.execute("SELECT title,artist,track FROM songs WHERE id=?",(task['song_id'],)).fetchone()
                        title=row['title'] if row else ''
                        tags=ingest.probe_tags(path)
                        tag_artist,tag_track=ingest.tags_metadata(tags)
                        parsed_artist,parsed_track=ingest.parse_artist_title(title,known_artist=tag_artist)
                        # Parsed sides already reflect the orientation known from
                        # trusted tags, so they take precedence over the
                        # placeholder stored when the upload was reserved.
                        artist=tag_artist or parsed_artist or (row['artist'] if row else None)
                        track=tag_track or parsed_track or (row['track'] if row else None) or title
                    segments=analyze_chords(analysis);estimate=estimate_key(segments)
                    db.save_chords(self.conn,task['song_id'],segments);db.set_detected_key(self.conn,task['song_id'],estimate.key,estimate.confidence)
                    self._store_media(task,path,suffix,None,now()+min(RETENTION_SECONDS,plan['media_retention_hours']*3600))
                    with db._write_lock,self.conn: self.conn.execute("UPDATE songs SET title=?,artist=?,track=?,duration_s=?,status='ready' WHERE id=?",(title or None,artist or None,track or None,duration,task['song_id']))
                else:
                    with db._write_lock:
                        original=self._media(task['song_id']); variant=self.conn.execute('SELECT * FROM transpositions WHERE id=? AND user_id=?',(task['variant_id'],task['user_id'])).fetchone()
                    if original is None or variant is None: raise PipelineError('Original audio has expired.',410)
                    path=folder/('source.'+original['suffix']);self.store.download(original['object_key'],path,original['bytes'],original['sha256'])
                    if variant['vocals']=='off':
                        base_id=db.transposition_id(self.conn,task['song_id'],0,'on','off')
                        with db._write_lock: base=self._media(task['song_id'],base_id)
                        if base is None:
                            instrumental=remove_vocals(path,folder/'vocals')
                            self._store_media(task,instrumental,'mp3',base_id,original['expires_at'])
                            with db._write_lock: base=self._media(task['song_id'],base_id)
                            if base is None: raise PipelineError('Could not prepare the instrumental.',503)
                        if variant['semitones']!=0:
                            base_path=folder/('base.'+base['suffix']);self.store.download(base['object_key'],base_path,base['bytes'],base['sha256'])
                            output=render_shifted(base_path,folder,variant['semitones']);self._store_media(task,output,'mp3',variant['id'],original['expires_at'])
                    else:
                        output=render_shifted(path,folder,variant['semitones']);self._store_media(task,output,'mp3',variant['id'],original['expires_at'])
            with db._write_lock,self.conn: self.conn.execute("UPDATE private_tasks SET status='done',updated_at=? WHERE id=?",(now(),task['id']))
        except PipelineError as e: self.fail(task,str(e))
        except SeparationError as e: self.fail(task,str(e))
        except Exception:
            log.warning('Private processing failed (details withheld)');self.fail(task,'Processing failed. No quota charged.')
        finally:
            if task['kind']=='import' and not task.get('source_url'): self.stage_path(task).unlink(missing_ok=True)
    def _gc(self):
        # Deny expired playback before deletion even if R2 is unavailable.
        with db._write_lock,self.conn:
            self.conn.execute("UPDATE private_media SET state='delete_pending' WHERE state='ready' AND expires_at<=?",(now(),))
            rows=self.conn.execute("SELECT id,object_key FROM private_media WHERE state='delete_pending' LIMIT 25").fetchall()
            self.conn.execute("UPDATE songs SET status='expired' WHERE status='ready' AND id IN (SELECT song_id FROM private_media WHERE variant_id IS NULL AND expires_at<=?)",(now(),))
            self.conn.execute("UPDATE private_alignments SET text=NULL,result=NULL,digest='',status='failed',error='Song expired.' WHERE song_id IN (SELECT id FROM songs WHERE status IN ('expired','deleted')) AND status!='running' AND (text IS NOT NULL OR result IS NOT NULL OR digest!='')")
        for row in rows:
            try: self.store.delete(row['object_key'])
            except StorageError: continue
            with db._write_lock,self.conn: self.conn.execute("UPDATE private_media SET state='deleted' WHERE id=?",(row['id'],))
    def _loop(self):
        next_gc=0
        while not self.stop_event.is_set():
            try:
                if time.monotonic()>=next_gc: self._gc();next_gc=time.monotonic()+60
                if self.enabled and _render_gate.acquire(timeout=.2):
                    try:
                        with db._write_lock,self.conn:
                            row=self.conn.execute("SELECT * FROM private_tasks WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
                            if row: self.conn.execute("UPDATE private_tasks SET status='running',updated_at=? WHERE id=?",(now(),row['id']))
                        if row: self._process(dict(row)); continue
                        with db._write_lock,self.conn:
                            align=self.conn.execute("SELECT * FROM private_alignments WHERE status='queued' ORDER BY created_at,rowid LIMIT 1").fetchone()
                            if align: self.conn.execute("UPDATE private_alignments SET status='running',updated_at=? WHERE id=?",(now(),align["id"]))
                        if align: self._process_alignment(dict(align)); continue
                    finally: _render_gate.release()
            except Exception: log.warning('Private queue housekeeping failed; retrying')
            self.wake.wait(1);self.wake.clear()
