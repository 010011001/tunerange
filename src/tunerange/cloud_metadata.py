"""Restricted Supabase metadata writer. The local ledger is the admission source.
Only account-scoped metadata (not audio, local file paths, emails or session data)
is mirrored. A durable fingerprint avoids full writes when nothing has changed;
failed transactions retry from the same local snapshot.
"""
from __future__ import annotations
from dataclasses import dataclass,field
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime,timezone
import hashlib,json,logging,os,re,threading,time
from dotenv import dotenv_values
from . import db
from .media_cache import MediaCacheError, validate_key

log=logging.getLogger(__name__)
class CloudUnavailable(RuntimeError): pass
class AccountUnavailable(RuntimeError): pass

@dataclass(frozen=True)
class CloudConfig:
    host:str=''
    user:str=''
    password:str=field(default='',repr=False)
    project:str=''
    port:int=5432
    root_cert:str='/etc/ssl/certs/ca-certificates.crt'
    @property
    def ready(self):
        return bool(re.fullmatch(r'aws-\d+-[a-z0-9-]+\.pooler\.supabase\.com',self.host) and re.fullmatch(r'[a-z0-9]{20}',self.project) and self.user=='singerist_worker.'+self.project and self.port==5432 and self.password and Path(self.root_cert).is_file())
    @classmethod
    def load(cls):
        path=Path(__file__).resolve().parents[2]/'.env';env=dotenv_values(path,interpolate=False) if path.is_file() else {}
        def val(k,default=''):return os.environ.get(k,env.get(k) or default)
        match=re.fullmatch(r'https://([a-z0-9]{20})\.supabase\.co/?',val('SUPABASE_URL'))
        return cls(val('SINGERIST_DB_HOST'),val('SINGERIST_DB_USER'),val('SINGERIST_DB_PASSWORD'),match[1] if match else '',5432,val('SINGERIST_DB_ROOT_CERT','/etc/ssl/certs/ca-certificates.crt'))

TABLES={
 'songs':('id user_id title source_kind duration_seconds detected_key status created_at','id'),
 'transpositions':('id song_id user_id semitones drums vocals created_at','id'),
 'processing_jobs':('id song_id user_id transposition_id request_id kind status safe_error created_at updated_at','id'),
 'media_objects':('id song_id user_id transposition_id cache_key size_bytes sha256 state created_at expires_at last_used_at','id'),
 'daily_usage':('user_id utc_date imports_used renders_used','user_id utc_date'),
}

def utc(value):
    if isinstance(value,(float,int)):return datetime.fromtimestamp(value,tz=timezone.utc)
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)

class CloudWriter:
    def __init__(self,conn,config):
        if not config.ready:raise CloudUnavailable('Metadata connection not configured')
        self.conn=conn;self.config=config;self.stop_event=threading.Event();self.thread=None;self.slots=threading.BoundedSemaphore(2)
        self.last_ok=None;self.last_error=False;self.plan_cache={};self.plan_lock=threading.Lock()
        self.schema_ready=False;self.schema_lock=threading.Lock()
        with db._write_lock,self.conn:
            self.conn.execute('CREATE TABLE IF NOT EXISTS cloud_sync_state(user_id TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,synced_at INTEGER NOT NULL)')
    @contextmanager
    def connect(self):
        if not self.slots.acquire(timeout=5):raise CloudUnavailable('Metadata connection busy')
        try:
            import psycopg
            with psycopg.connect(host=self.config.host,port=self.config.port,dbname='postgres',user=self.config.user,password=self.config.password,sslmode='verify-full',sslrootcert=self.config.root_cert,connect_timeout=5,application_name='singerist_metadata',prepare_threshold=None) as c:
                c.execute("SET LOCAL statement_timeout = '10s'")
                yield c
        except Exception as exc:
            if isinstance(exc,(AccountUnavailable,CloudUnavailable)):raise
            raise CloudUnavailable('Secure metadata connection unavailable') from None
        finally:self.slots.release()
    def verify(self):
        with self.connect() as c:
            row=c.execute("select current_user,has_table_privilege(current_user,'public.songs','INSERT'),has_table_privilege(current_user,'public.account_entitlements','SELECT'),has_table_privilege(current_user,'public.account_entitlements','UPDATE'),has_schema_privilege(current_user,'auth','USAGE'),has_table_privilege(current_user,'public.profiles','SELECT')").fetchone()
            if row!=('singerist_worker',True,True,False,False,False):raise CloudUnavailable('Unexpected metadata privileges')
        return True
    def plan(self,user):
        # Short cache protects the three-connection role without letting a
        # revoked account continue indefinitely. A miss fails closed.
        with self.plan_lock:
            prev=self.plan_cache.get(user)
            if prev and time.monotonic()-prev[0]<10:return dict(prev[1])
        with self.connect() as c:
            row=c.execute('select e.status,p.daily_imports,p.daily_renders,p.max_active_jobs,p.max_duration_seconds,p.max_upload_bytes,p.media_retention_hours from public.account_entitlements e join public.plans p on p.id=e.plan_id where e.user_id=%s',(user,)).fetchone()
        if not row or row[0]!='active':raise AccountUnavailable('Your account is not active.')
        limits=dict(zip(('daily_imports','daily_renders','max_active_jobs','max_duration_seconds','max_upload_bytes','media_retention_hours'),row[1:]))
        with self.plan_lock:self.plan_cache[user]=(time.monotonic(),limits.copy())
        return limits
    def snapshot(self,user):
        # Grab a consistent per-owner snapshot under the local synchronization lock.
        with db._write_lock:
            songs=self.conn.execute('select o.public_id as id,o.user_id,s.title,s.source_kind,s.duration_s as duration_seconds,s.detected_key,s.status,s.created_at from song_owners o join songs s on s.id=o.song_id where o.user_id=? order by o.public_id',(user,)).fetchall()
            variants=self.conn.execute('select t.id,o.public_id as song_id,t.user_id,t.semitones,t.drums,t.vocals,t.created_at from transpositions t join song_owners o on o.song_id=t.song_id and o.user_id=t.user_id where t.user_id=? order by t.id',(user,)).fetchall()
            jobs=self.conn.execute('select t.id,o.public_id as song_id,t.user_id,t.variant_id as transposition_id,t.request_id,t.kind,t.status,t.error as safe_error,t.created_at,t.updated_at from private_tasks t join song_owners o on o.song_id=t.song_id and o.user_id=t.user_id where t.user_id=? order by t.id',(user,)).fetchall()
            media=self.conn.execute('select m.id,o.public_id as song_id,m.user_id,m.variant_id as transposition_id,m.cache_key,m.bytes as size_bytes,m.sha256,m.state,m.created_at,m.expires_at,m.last_used_at from private_media m join song_owners o on o.song_id=m.song_id and o.user_id=m.user_id where m.user_id=? order by m.id',(user,)).fetchall()
            usage=self.conn.execute("select user_id,date(created_at,'unixepoch') as utc_date,sum(case when kind='import' and status='done' then 1 else 0 end) imports_used,sum(case when kind='render' and status='done' then 1 else 0 end) renders_used from private_tasks where user_id=? group by user_id,date(created_at,'unixepoch') order by utc_date",(user,)).fetchall()
        snapshot={table:[dict(r) for r in rows] for table,rows in zip(TABLES,(songs,variants,jobs,media,usage))}
        for row in snapshot['media_objects']:
            # Never mirror an absolute local filesystem path even if the local
            # ledger were tampered with; only validated relative cache keys.
            value=row.get('cache_key')
            if value:
                try: row['cache_key']=validate_key(value)
                except MediaCacheError: row['cache_key']=None
        return snapshot
    def _require_schema(self,remote):
        if self.schema_ready:return
        # Local cache metadata needs nullable object_key, cache_key and
        # last_used_at columns, plus URL uploads allowed by the songs check.
        query=("select "
               "exists(select 1 from information_schema.columns where table_schema='public' and table_name='media_objects' and column_name='cache_key'),"
               "exists(select 1 from information_schema.columns where table_schema='public' and table_name='media_objects' and column_name='last_used_at'),"
               "not exists(select 1 from information_schema.columns where table_schema='public' and table_name='media_objects' and column_name='object_key' and is_nullable='NO'),"
               "coalesce((select pg_get_constraintdef(oid) from pg_constraint where conrelid='public.songs'::regclass and conname='songs_source_kind_check'),'')")
        with remote.cursor() as curs:
            curs.execute(query)
            row=curs.fetchone()
        if not row or not row[0] or not row[1] or not row[2] or "'url'" not in str(row[3] or ''):
            raise CloudUnavailable('Metadata schema migration required')
        with self.schema_lock:self.schema_ready=True
    def _write(self,remote,snapshot):
        for table,(col_text,pk_text) in TABLES.items():
            columns=col_text.split();pk=pk_text.split();updates=[c for c in columns if c not in pk and c not in ('user_id','song_id')]
            # Names are fixed static schema constants, never request inputs.
            query=f'INSERT INTO public.{table}({",".join(columns)}) VALUES({",".join(["%s"]*len(columns))}) ON CONFLICT({",".join(pk)}) DO UPDATE SET '+','.join(f'{c}=excluded.{c}' for c in updates)+f' WHERE {table}.user_id=excluded.user_id'
            if 'song_id' in columns:query+=f' AND {table}.song_id=excluded.song_id'
            rows=[]
            for row in snapshot[table]:
                values=[utc(row[c]) if c in ('created_at','updated_at','expires_at','last_used_at') and row[c] is not None else row[c] for c in columns]
                rows.append(tuple(values))
            if rows:
                with remote.cursor() as curs:
                    curs.executemany(query,rows)
                    if curs.rowcount!=len(rows):raise CloudUnavailable('Metadata ownership conflict')
    def sync_user(self,user,force=False):
        snap=self.snapshot(user);fingerprint=hashlib.sha256(json.dumps(snap,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with db._write_lock:
            last=self.conn.execute('select fingerprint from cloud_sync_state where user_id=?',(user,)).fetchone()
        if not force and last and last['fingerprint']==fingerprint:return False
        if not snap['songs']:return False
        with self.connect() as remote:
            self._require_schema(remote)
            self._write(remote,snap)
        with db._write_lock,self.conn:self.conn.execute('insert into cloud_sync_state(user_id,fingerprint,synced_at) values(?,?,?) on conflict(user_id) do update set fingerprint=excluded.fingerprint,synced_at=excluded.synced_at',(user,fingerprint,int(time.time())))
        return True
    def _loop(self):
        while not self.stop_event.is_set():
            try:
                with db._write_lock:users=[r[0] for r in self.conn.execute('select distinct user_id from song_owners')]
                for user in users:
                    if self.stop_event.is_set():break
                    self.sync_user(user)
                self.last_ok=int(time.time());self.last_error=False
            except Exception:self.last_error=True;log.warning('Singerist metadata sync unavailable; will retry')
            self.stop_event.wait(30)
    def start(self):
        if self.thread is None:self.thread=threading.Thread(target=self._loop,name='singerist-metadata-sync',daemon=True);self.thread.start()
    def stop(self):
        self.stop_event.set()
        if self.thread:self.thread.join(15)
        return not self.thread or not self.thread.is_alive()
