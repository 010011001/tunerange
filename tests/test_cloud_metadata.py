from contextlib import contextmanager
from uuid import uuid4
import pytest
from tunerange import db
from tunerange.config import Settings
from tunerange.private_pipeline import PrivatePipeline,PipelineError
from tunerange.cloud_metadata import CloudConfig,CloudWriter,CloudUnavailable,AccountUnavailable,TABLES

A=str(uuid4());B=str(uuid4())
class FakeStore: pass
class FakeCursor:
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def executemany(self,query,rows):
        assert '%s' in query and 'ON CONFLICT' in query
        self.rowcount=len(rows)
        assert all(A in r for r in rows)
class FakeRemote:
    def cursor(self):return FakeCursor()

@pytest.fixture
def setup(tmp_path):
    st=Settings(data_dir=tmp_path);st.ensure_dirs();conn=db.connect(st.db_path);db.init_schema(conn)
    pipe=PrivatePipeline(conn,st,FakeStore(),True)
    cfg=CloudConfig('aws-1-eu-west-1.pooler.supabase.com','singerist_worker.'+'a'*20,'private-secret','a'*20)
    writer=CloudWriter(conn,cfg)
    yield conn,pipe,writer
    conn.close()

def test_snapshot_is_account_scoped_idempotent_and_retryable(setup,monkeypatch):
    conn,p,w=setup
    task,_=p.reserve_import(A,str(uuid4()),'A.mp3',4)
    p.reserve_import(B,str(uuid4()),'B.mp3',4)
    snap=w.snapshot(A);assert len(snap['songs'])==1 and snap['songs'][0]['user_id']==A
    assert set(snap)==set(TABLES) and all('object_path' not in r for r in snap['songs'])
    assert not w.snapshot(str(uuid4()))['songs']
    @contextmanager
    def fake():yield FakeRemote()
    monkeypatch.setattr(w,'connect',fake)
    assert w.sync_user(A);assert not w.sync_user(A)
    p.fail(task,'fixture failure');assert w.sync_user(A)
    assert w.snapshot(A)['daily_usage'][0]['imports_used']==0
    @contextmanager
    def fail():raise CloudUnavailable('offline');yield
    monkeypatch.setattr(w,'connect',fail)
    with pytest.raises(CloudUnavailable):w.sync_user(A,force=True)
    assert 'private-secret' not in repr(w.config)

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
