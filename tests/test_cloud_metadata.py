from contextlib import contextmanager
from uuid import uuid4
import pytest
import json
import time
from tunerange import db
from tunerange.config import Settings
from tunerange.private_pipeline import PrivatePipeline,PipelineError
from tunerange.cloud_metadata import CloudConfig,CloudWriter,CloudUnavailable,AccountUnavailable,TABLES

A=str(uuid4());B=str(uuid4())
class FakeStore: pass
class FakeCursor:
    def __init__(self,remote):self.remote=remote;self.rowcount=0;self._row=None
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def execute(self,query,params=None):
        if 'information_schema.columns' in query:
            assert query.count('(')==query.count(')')
            columns=self.remote.columns_ready
            self._row=(columns,columns,columns,
                       "CHECK ((source_kind = ANY (ARRAY['upload'::text, 'url'::text])))"
                       if self.remote.url_allowed else "CHECK ((source_kind = 'upload'::text))")
        return self
    def fetchone(self):return self._row
    def executemany(self,query,rows):
        assert '%s' in query and 'ON CONFLICT' in query
        self.remote.writes.append((query,rows))
        self.rowcount=len(rows)
        assert all(A in r for r in rows)
class FakeRemote:
    def __init__(self,schema_ready=True,*,columns_ready=None,url_allowed=None):
        self.columns_ready=schema_ready if columns_ready is None else columns_ready
        self.url_allowed=schema_ready if url_allowed is None else url_allowed
        self.writes=[]
    def cursor(self):return FakeCursor(self)

@pytest.fixture
def setup(tmp_path):
    st=Settings(data_dir=tmp_path);st.ensure_dirs();conn=db.connect(st.db_path);db.init_schema(conn)
    pipe=PrivatePipeline(conn,st,FakeStore(),True)
    cfg=CloudConfig('aws-1-eu-west-1.pooler.supabase.com','singerist_worker.'+'a'*20,'private-secret','a'*20)
    writer=CloudWriter(conn,cfg)
    yield conn,pipe,writer
    conn.close()

def test_snapshot_is_account_scoped_idempotent_and_retryable(setup,tmp_path,monkeypatch):
    conn,p,w=setup
    task,_=p.reserve_import(A,str(uuid4()),'A.mp3',4)
    p.reserve_import(B,str(uuid4()),'B.mp3',4)
    audio=tmp_path/'fixture.bin';audio.write_bytes(b'fixture-audio')
    p._store_media(task,audio,'mp3',None,int(time.time())+300)
    snap=w.snapshot(A);assert len(snap['songs'])==1 and snap['songs'][0]['user_id']==A
    assert set(snap)==set(TABLES) and all('object_path' not in r for r in snap['songs'])
    media=snap['media_objects'];assert len(media)==1
    assert media[0]['cache_key'].startswith('originals/')
    assert 'object_key' not in media[0] and 'last_used_at' in media[0]
    assert str(tmp_path) not in json.dumps(snap)
    assert not w.snapshot(str(uuid4()))['songs']
    remote=FakeRemote()
    @contextmanager
    def fake():yield remote
    monkeypatch.setattr(w,'connect',fake)
    assert w.sync_user(A);assert not w.sync_user(A)
    assert remote.writes and any('cache_key' in q and 'object_key' not in q for q,_ in remote.writes)
    p.fail(task,'fixture failure');assert w.sync_user(A)
    assert w.snapshot(A)['daily_usage'][0]['imports_used']==0
    @contextmanager
    def fail():raise CloudUnavailable('offline');yield
    monkeypatch.setattr(w,'connect',fail)
    with pytest.raises(CloudUnavailable):w.sync_user(A,force=True)
    assert 'private-secret' not in repr(w.config)

def test_snapshot_never_mirrors_absolute_or_traversal_cache_keys(setup,tmp_path):
    conn,p,w=setup
    task,_=p.reserve_import(A,str(uuid4()),'A.mp3',4)
    # A valid local cache entry first, then tamper with the ledger value.
    source=tmp_path/'x.mp3'
    source.write_bytes(b'audio-bytes')
    p._store_media(task,source,'mp3',None,int(time.time())+300)
    with conn:conn.execute("UPDATE private_media SET cache_key=? WHERE song_id=?",(str(source.resolve()),task['song_id']))
    snap=w.snapshot(A)
    assert snap['media_objects'][0]['cache_key'] is None
    assert str(source.resolve()) not in json.dumps(snap)
    with conn:conn.execute("UPDATE private_media SET cache_key=? WHERE song_id=?",('originals/../escape.mp3',task['song_id']))
    assert w.snapshot(A)['media_objects'][0]['cache_key'] is None

def test_writer_defers_sync_until_schema_migration_is_applied(setup,monkeypatch):
    conn,p,w=setup
    p.reserve_import(A,str(uuid4()),'a.mp3',4)
    old_remote=FakeRemote(schema_ready=False)
    @contextmanager
    def old():yield old_remote
    monkeypatch.setattr(w,'connect',old)
    with pytest.raises(CloudUnavailable) as exc:w.sync_user(A)
    assert 'schema' in str(exc.value).lower()
    assert not old_remote.writes and not w.schema_ready
    new_remote=FakeRemote(schema_ready=True)
    @contextmanager
    def new():yield new_remote
    monkeypatch.setattr(w,'connect',new)
    assert w.sync_user(A) and w.schema_ready and new_remote.writes

@pytest.mark.parametrize('columns_ready,url_allowed',[(False,True),(True,False)])
def test_writer_requires_both_cache_columns_and_url_constraint(setup,monkeypatch,columns_ready,url_allowed):
    conn,p,w=setup
    p.reserve_import(A,str(uuid4()),'a.mp3',4)
    remote=FakeRemote(columns_ready=columns_ready,url_allowed=url_allowed)
    @contextmanager
    def fake():yield remote
    monkeypatch.setattr(w,'connect',fake)
    with pytest.raises(CloudUnavailable) as exc:w.sync_user(A)
    assert 'migration' in str(exc.value).lower()
    assert not remote.writes and not w.schema_ready

def test_snapshot_carries_url_source_kind_after_schema_upgrade(setup,monkeypatch):
    conn,p,w=setup
    p.reserve_url(A,str(uuid4()),'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
    snap=w.snapshot(A)
    assert snap['songs'][0]['source_kind']=='url'
    remote=FakeRemote(schema_ready=True)
    @contextmanager
    def fake():yield remote
    monkeypatch.setattr(w,'connect',fake)
    assert w.sync_user(A)
    songs_query,songs_rows=next((q,r) for q,r in remote.writes if q.startswith('INSERT INTO public.songs('))
    assert 'source_kind' in songs_query and any('url' in r for r in songs_rows)

def test_account_enforcement_fails_closed(setup,monkeypatch):
    conn,p,w=setup;p.cloud=w
    def disabled(user):raise AccountUnavailable('Account is not active')
    monkeypatch.setattr(w,'plan',disabled)
    with pytest.raises(PipelineError) as e:p.reserve_import(A,str(uuid4()),'a.mp3',4)
    assert e.value.status==403 and not db.list_private_songs(conn,A)
    def offline(user):raise CloudUnavailable('offline')
    monkeypatch.setattr(w,'plan',offline)
    with pytest.raises(PipelineError) as e:p.reserve_import(A,str(uuid4()),'a.mp3',4)
    assert e.value.status==503 and not db.list_private_songs(conn,A)
    monkeypatch.setattr(w,'plan',lambda u:{'daily_imports':1,'daily_renders':1,'max_active_jobs':1,'max_duration_seconds':60,'max_upload_bytes':3,'media_retention_hours':1})
    with pytest.raises(PipelineError) as e:p.reserve_import(A,str(uuid4()),'a.mp3',4)
    assert e.value.status==413
    t,_=p.reserve_import(A,str(uuid4()),'a.mp3',2)
    assert p.usage(A)['imports_limit']==1
    with conn:conn.execute("update private_tasks set status='done' where id=?",(t['id'],))
    with pytest.raises(PipelineError) as e:p.reserve_import(A,str(uuid4()),'b.mp3',2)
    assert e.value.status==429
