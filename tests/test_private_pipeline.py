"""Private queue, quotas, and R2 ownership with inert byte fixtures; no music."""
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch
import sqlite3,time
import pytest
from fastapi.testclient import TestClient
from tunerange import db
from tunerange.app import create_app
from tunerange.auth import AuthConfig,ORIGIN
from tunerange.config import Settings
from tunerange.private_pipeline import PrivatePipeline,PipelineError,MAX_MEDIA_BYTES
from tunerange.separate import SeparationError
from tunerange.storage import R2Config,R2Store,StorageError,object_key,digest_file

A=str(uuid4());B=str(uuid4())
class FakeStore:
    def __init__(self): self.objects={}
    def put(self,key,path,content_type):
        self.objects[key]=path.read_bytes();return path.stat().st_size,digest_file(path)
    def get_url(self,key,expires):
        assert key in self.objects and expires>time.time();return 'https://storage.example.invalid/private-signed'
    def delete(self,key): self.objects.pop(key,None)

@pytest.fixture
def pipe(tmp_path):
    settings=Settings(data_dir=tmp_path);settings.ensure_dirs()
    c=db.connect(settings.db_path);db.init_schema(c)
    p=PrivatePipeline(c,settings,FakeStore(),True)
    yield p;c.close()

def test_reservation_bounded_idempotent_separate_accounts(pipe):
    request=str(uuid4());a,new=pipe.reserve_import(A,request,'test.mp3',10)
    assert new and a['status']=='reserved'
    second,new=pipe.reserve_import(A,request,'test.mp3',10);assert not new and second['id']==a['id']
    with pytest.raises(PipelineError) as ex:pipe.reserve_import(A,str(uuid4()),'test.mp3',10)
    assert ex.value.status==429
    b,_=pipe.reserve_import(B,str(uuid4()),'test.mp3',10)
    assert pipe.task_view(A,a['id'])['song_id']!=pipe.task_view(B,b['id'])['song_id']
    with pytest.raises(PipelineError) as ex:pipe.task_view(B,a['id'])
    assert ex.value.status==404
    pipe.fail(a,'Invalid file');assert pipe.usage(A)['imports_used']==0
    assert pipe.usage(B)['imports_used']==1
    with pytest.raises(PipelineError):pipe.reserve_import(A,str(uuid4()),'a.mp3',MAX_MEDIA_BYTES+1)
    with pytest.raises(PipelineError):pipe.reserve_import(A,str(uuid4()),'a.html',1)

def test_daily_quota_and_global_capacity(pipe):
    for i in range(3):
        task,_=pipe.reserve_import(A,str(uuid4()),'a.mp3',1)
        with pipe.conn:pipe.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],))
    with pytest.raises(PipelineError) as e:pipe.reserve_import(A,str(uuid4()),'a.mp3',1)
    assert e.value.status==429
    for i in range(5):pipe.reserve_import(str(uuid4()),str(uuid4()),'a.mp3',1)
    with pytest.raises(PipelineError) as e:pipe.reserve_import(B,str(uuid4()),'a.mp3',1)
    assert e.value.status==429

def test_cache_reuse_expiry_deletion_and_quota(pipe,tmp_path):
    task,_=pipe.reserve_import(A,str(uuid4()),'a.mp3',4)
    path=tmp_path/'inert.bin';path.write_bytes(b'test')
    pipe._store_media(task,path,'mp3',None,int(time.time())+60)
    with pipe.conn:
        pipe.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],));pipe.conn.execute("UPDATE songs SET status='ready' WHERE id=?",(task['song_id'],))
    pub=pipe.task_view(A,task['id'])['song_id']
    assert pipe.audio_url(A,pub,0)[0].startswith('https://')
    with pytest.raises(PipelineError) as ex:pipe.audio_url(B,pub,0)
    assert ex.value.status==404
    r=pipe.reserve_render(A,pub,2,str(uuid4()));assert r['status']=='queued'
    same=pipe.reserve_render(A,pub,2,str(uuid4()));assert same['id']==r['id']
    with pytest.raises(PipelineError):pipe.reserve_render(A,pub,3,str(uuid4()))
    with pipe.conn: row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(r['id'],)).fetchone())
    pipe._store_media(row,path,'mp3',r['transposition_id'],int(time.time())+60)
    with pipe.conn:pipe.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(r['id'],))
    cached=pipe.reserve_render(A,pub,2,str(uuid4()));assert cached['cached'] and pipe.usage(A)['renders_used']==1
    assert pipe.audio_url(A,pub,2)[1]==r['transposition_id']
    assert all('/'+A+'/' in key for key in pipe.store.objects)
    with pipe.conn:pipe.conn.execute('UPDATE private_media SET expires_at=0')
    with pytest.raises(PipelineError):pipe.audio_url(A,pub,2)
    pipe._gc();assert not pipe.store.objects
    assert pipe.delete_private(A,pub)['deleted'];assert pipe.usage(A)['renders_used']==1

def test_api_rejects_guest_cross_site_unauthorized_and_invalid_bytes(tmp_path):
    app=create_app(Settings(data_dir=tmp_path),AuthConfig(True,'https://test.supabase.co','sb_publishable_test'),private_enabled=True,r2_store=FakeStore())
    client=TestClient(app,base_url=ORIGIN,follow_redirects=False)
    assert client.post('/api/private/imports',content=b'test').status_code==401
    client.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=A):client.get('/auth/callback?code=fake')
    headers={'Origin':ORIGIN,'X-File-Name':'a.mp3','X-Request-Id':str(uuid4()),'X-Media-Rights':'confirmed','Content-Type':'application/octet-stream'}
    assert client.post('/api/private/imports',headers={**headers,'Origin':'https://evil.invalid'},content=b'test').status_code==403
    assert client.post('/api/private/imports',headers={**headers,'X-Media-Rights':'no'},content=b'test').status_code==400
    r=client.post('/api/private/imports',headers=headers,content=b'not an audio file');assert r.status_code==202
    task_id=r.json()['id'];p=app.state.private_pipeline
    row=dict(p.conn.execute('SELECT * FROM private_tasks WHERE id=?',(task_id,)).fetchone())
    assert row['status']=='queued';p._process(row)
    assert client.get('/api/private/tasks/'+task_id).json()['status']=='failed'
    assert client.get('/api/private/usage').json()['imports_used']==0
    assert not p.store.objects and not p.stage_path(row).exists()
    # A second account cannot poll the first account's task.
    other=TestClient(app,base_url=ORIGIN,follow_redirects=False);other.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=B):other.get('/auth/callback?code=fake')
    assert other.get('/api/private/tasks/'+task_id).status_code==404
    assert other.get('/api/private/admin/metrics').status_code==404
    p.conn.close()

def test_disabled_uploads_fail_before_reading(tmp_path):
    app=create_app(Settings(data_dir=tmp_path),AuthConfig(True,'https://test.supabase.co','sb_publishable_test'),private_enabled=False)
    c=TestClient(app,base_url=ORIGIN,follow_redirects=False);c.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=A):c.get('/auth/callback?code=fake')
    assert c.post('/api/private/imports',headers={'Origin':ORIGIN},content=b'inert').status_code==503
    app.state.conn.close()

def test_storage_key_namespace_and_credential_repr():
    cfg=R2Config('https://'+'a'*32+'.r2.cloudflarestorage.com','tunerange','secret-key','secret-value')
    assert cfg.ready and 'secret-key' not in repr(cfg) and 'secret-value' not in repr(cfg)
    s=R2Store(cfg,client=object());key=object_key(A,B,str(uuid4()),'bin');assert key.startswith('singerist-private/v1/'+A+'/')
    with pytest.raises(StorageError):s.get_url('../other',int(time.time())+60)
    with pytest.raises(StorageError):s.get_url(key,0)

def test_concurrent_reservations_never_overbook(pipe):
    from concurrent.futures import ThreadPoolExecutor
    def reserve(user):
        try:return pipe.reserve_import(user,str(uuid4()),'song.mp3',5)[0]['id']
        except PipelineError as exc: assert exc.status==429;return None
    users=[A]*8+[str(uuid4()) for _ in range(12)]
    with ThreadPoolExecutor(max_workers=8) as pool: results=list(pool.map(reserve,users))
    assert sum(r is not None for r in results)==5
    assert sum(r is not None for r in results[:8])==1
    assert pipe.metrics()['jobs']['reserved']==5

def test_successful_pipeline_with_mocked_media_processing(pipe,tmp_path,monkeypatch):
    # Inert bytes and test doubles verify orchestration, not audio quality.
    from types import SimpleNamespace
    from tunerange.theory.notes import parse_key
    task,_=pipe.reserve_import(A,str(uuid4()),'a.mp3',4)
    pipe.stage_path(task).write_bytes(b'test');pipe.queue_import(task)
    monkeypatch.setattr(pipe,'_prepare_audio',lambda path,suffix,analysis:45.0)
    monkeypatch.setattr('tunerange.private_pipeline.analyze_chords',lambda analysis:[])
    monkeypatch.setattr('tunerange.private_pipeline.estimate_key',lambda segments:SimpleNamespace(key=parse_key('C major'),confidence=.9))
    pipe._process(task)
    assert pipe.task_view(A,task['id'])['status']=='done'
    assert len(pipe.store.objects)==1 and not pipe.stage_path(task).exists()
    pub=pipe.task_view(A,task['id'])['song_id']
    view=pipe.reserve_render(A,pub,2,str(uuid4()));assert view['status']=='queued'
    t=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(view['id'],)).fetchone())
    def fake_download(key,path,length,sha):path.write_bytes(pipe.store.objects[key])
    def fake_render(path,folder,shift):
        dest=folder/'inert-output.bin';dest.write_bytes(b'test-result');return dest
    monkeypatch.setattr(pipe.store,'download',fake_download,raising=False)
    monkeypatch.setattr('tunerange.private_pipeline.render_shifted',fake_render)
    pipe._process(t)
    assert pipe.task_view(A,t['id'])['status']=='done'
    assert len(pipe.store.objects)==2 and pipe.reserve_render(A,pub,2,str(uuid4()))['cached']
    assert pipe.usage(A)['imports_used']==1 and pipe.usage(A)['renders_used']==1


def test_pilot_allowlist_restricts_private_uploads(pipe):
    pipe.allowed_users={A}
    assert pipe.can_use(A) and not pipe.can_use(B) and not pipe.can_use(None)
    with pytest.raises(PipelineError) as e:pipe.reserve_import(B,str(uuid4()),'a.mp3',4)
    assert e.value.status==503
    task,new=pipe.reserve_import(A,str(uuid4()),'a.mp3',4);assert new


def test_private_lyrics_are_separate_from_sheets_and_account_scoped(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), AuthConfig(True, 'https://test.supabase.co', 'sb_publishable_test'),
                     private_enabled=True, r2_store=FakeStore())
    conn = app.state.conn
    client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    client.get('/auth/google')
    with patch('tunerange.auth.exchange_google', return_value=A):
        client.get('/auth/callback?code=fake')
    for uid in (B, A):
        song = db.create_song(conn, 'Test', 'upload', 'fixture', user_id=uid)
        db.set_song_status(conn, song, 'ready')
        public = db.song_ownership(conn, song)['public_id']
        path = f'/api/private/songs/{public}/lyrics'
        payload = {'text': 'Test line'}
        assert client.put(path, json=payload).status_code == 403
        db.save_sheet(conn, song, 'C')
        response = client.put(path, json=payload, headers={'Origin': ORIGIN})
        assert response.status_code == (200 if uid == A else 404)
        assert db.get_sheet(conn, song) == 'C'
    assert client.get(f'/api/songs/{public}').json()['lyrics'] == 'Test line'
    assert client.put(path, json={'text': 'é' * 33000}, headers={'Origin': ORIGIN}).status_code == 413
    app.state.private_pipeline.delete_private(A, public)
    assert db.get_song(conn, song)['lyrics'] is None
    conn.close()


def _private_song_with_original(pipe,tmp_path):
    task,_=pipe.reserve_import(A,str(uuid4()),'song.mp3',4)
    path=tmp_path/'original.bin';path.write_bytes(b'original-audio')
    pipe._store_media(task,path,'mp3',None,int(time.time())+300)
    with pipe.conn:
        pipe.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],))
        pipe.conn.execute("UPDATE songs SET status='ready' WHERE id=?",(task['song_id'],))
    return task,pipe.task_view(A,task['id'])['song_id']


def _render_doubles(pipe,monkeypatch,calls):
    def download(key,path,length,sha): path.write_bytes(pipe.store.objects[key])
    def remove(path,folder):
        calls['vocals']+=1
        dest=path.with_name(path.stem+'.instrumental.mp3')
        dest.write_bytes(b'instrumental-audio');return dest
    def shift(path,folder,amount):
        calls['shift']+=1
        dest=folder/('shifted-'+str(amount)+'.mp3')
        dest.write_bytes(b'shifted-'+path.read_bytes());return dest
    monkeypatch.setattr(pipe.store,'download',download,raising=False)
    monkeypatch.setattr('tunerange.private_pipeline.remove_vocals',remove)
    monkeypatch.setattr('tunerange.private_pipeline.render_shifted',shift)


def test_private_instrumental_is_prepared_once_and_shifted_from_cache(pipe,tmp_path,monkeypatch):
    task,pub=_private_song_with_original(pipe,tmp_path)
    calls={'vocals':0,'shift':0};_render_doubles(pipe,monkeypatch,calls)
    monkeypatch.setattr('tunerange.private_pipeline.separation_available',lambda:False)
    assert pipe.instrumental_available(task['song_id']) is False
    assert pipe.reserve_render(A,pub,0,str(uuid4()),'on')['status']=='done'
    base=pipe.reserve_render(A,pub,0,str(uuid4()),'off');assert base['status']=='queued'
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(base['id'],)).fetchone())
    pipe._process(row)
    assert pipe.task_view(A,base['id'])['status']=='done'
    assert pipe.instrumental_available(task['song_id']) is True
    assert calls=={'vocals':1,'shift':0}
    url,variant=pipe.audio_url(A,pub,0,'off')
    assert url.startswith('https://') and variant
    shifted=pipe.reserve_render(A,pub,2,str(uuid4()),'off');assert shifted['status']=='queued'
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(shifted['id'],)).fetchone())
    pipe._process(row)
    assert pipe.task_view(A,shifted['id'])['status']=='done'
    assert calls=={'vocals':1,'shift':1}
    assert pipe.audio_url(A,pub,2,'off')[1]==shifted['transposition_id']
    cached=pipe.reserve_render(A,pub,2,str(uuid4()),'off')
    assert cached['cached'] and cached['status']=='done'
    assert pipe.usage(A)['renders_used']==2
    with pytest.raises(PipelineError) as e:pipe.reserve_render(A,pub,0,str(uuid4()),'maybe')
    assert e.value.status==400
    with pytest.raises(PipelineError) as e:pipe.audio_url(B,pub,0,'off')
    assert e.value.status==404


def test_private_instrumental_failure_is_reported_and_not_charged(pipe,tmp_path,monkeypatch):
    task,pub=_private_song_with_original(pipe,tmp_path)
    def download(key,path,length,sha): path.write_bytes(pipe.store.objects[key])
    def boom(path,folder): raise SeparationError('Removing the vocals failed: weights not found')
    monkeypatch.setattr(pipe.store,'download',download,raising=False)
    monkeypatch.setattr('tunerange.private_pipeline.remove_vocals',boom)
    render=pipe.reserve_render(A,pub,0,str(uuid4()),'off')
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(render['id'],)).fetchone())
    pipe._process(row)
    view=pipe.task_view(A,render['id'])
    assert view['status']=='failed' and 'weights not found' in view['error']
    assert pipe.usage(A)['renders_used']==0
    with pytest.raises(PipelineError):pipe.audio_url(A,pub,0,'off')


def test_private_instrumental_audio_endpoint_and_isolation(tmp_path,monkeypatch):
    app=create_app(Settings(data_dir=tmp_path),AuthConfig(True,'https://test.supabase.co','sb_publishable_test'),private_enabled=True,r2_store=FakeStore())
    p=app.state.private_pipeline
    task,_=p.reserve_import(A,str(uuid4()),'song.mp3',4)
    path=tmp_path/'original.bin';path.write_bytes(b'original-audio')
    p._store_media(task,path,'mp3',None,int(time.time())+300)
    with p.conn:
        p.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],))
        p.conn.execute("UPDATE songs SET status='ready' WHERE id=?",(task['song_id'],))
    pub=p.task_view(A,task['id'])['song_id']
    client=TestClient(app,base_url=ORIGIN,follow_redirects=False);client.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=A):client.get('/auth/callback?code=fake')
    other=TestClient(app,base_url=ORIGIN,follow_redirects=False);other.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=B):other.get('/auth/callback?code=fake')
    monkeypatch.setattr('tunerange.private_pipeline.separation_available',lambda:True)
    song=client.get(f'/api/songs/{pub}').json()
    assert song['private_media'] and song['instrumental']
    assert client.get(f'/api/songs/{pub}/audio',params={'vocals':'off'}).status_code==409
    assert client.get(f'/api/songs/{pub}/audio',params={'drums':'off'}).status_code==400
    assert client.get(f'/api/songs/{pub}/audio',params={'vocals':'no'}).status_code==400
    assert other.get(f'/api/songs/{pub}/audio',params={'vocals':'off'}).status_code==404
    calls={'vocals':0,'shift':0};_render_doubles(p,monkeypatch,calls)
    response=client.post('/api/private/renders',
        json={'song_id':pub,'semitones':0,'vocals':'off','request_id':str(uuid4())},
        headers={'Origin':ORIGIN})
    assert response.status_code==202 and response.json()['status']=='queued'
    row=dict(p.conn.execute('SELECT * FROM private_tasks WHERE id=?',(response.json()['id'],)).fetchone())
    p._process(row)
    assert client.get('/api/private/tasks/'+response.json()['id']).json()['status']=='done'
    audio=client.get(f'/api/songs/{pub}/audio',params={'vocals':'off'})
    assert audio.status_code==307 and audio.headers['location'].startswith('https://')
    assert audio.headers['x-transposition-id']==response.json()['transposition_id']
    assert client.get(f'/api/songs/{pub}/audio').status_code==307
    monkeypatch.setattr('tunerange.private_pipeline.separation_available',lambda:False)
    assert client.get(f'/api/songs/{pub}').json()['instrumental'] is True
    p.conn.close()
