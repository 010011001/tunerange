"""Private queue, quotas, and R2 ownership with inert byte fixtures; no music."""
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch
import hashlib, sqlite3, time
import pytest
from fastapi.testclient import TestClient
from tunerange import db, ingest
from tunerange.app import create_app
from tunerange.auth import AuthConfig,ORIGIN
from tunerange.config import Settings
from tunerange.media_cache import analysis_key
from tunerange.private_pipeline import PrivatePipeline,PipelineError,MAX_MEDIA_BYTES
from tunerange.separate import SeparationError
from tunerange.storage import R2Config,R2Store,StorageError,object_key,digest_file
from tunerange.theory.chords import ChordSegment, parse_jams
from tunerange.theory.notes import parse_key

A=str(uuid4());B=str(uuid4())
class FakeStore:
    def __init__(self): self.objects={}
    def put(self,key,path,content_type):
        self.objects[key]=path.read_bytes();return path.stat().st_size,digest_file(path)
    def get_url(self,key,expires):
        assert key in self.objects and expires>time.time();return 'https://storage.example.invalid/private-signed'
    def download(self,key,path,expected_bytes,expected_digest):
        import hashlib
        data=self.objects[key]
        assert len(data)==expected_bytes and hashlib.sha256(data).hexdigest()==expected_digest
        path.write_bytes(data)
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
    assert 'high volume of requests' in str(e.value).lower()
    assert 'queue is full' in str(e.value).lower()

def test_queued_private_work_reports_high_volume_and_position(pipe):
    first,_=pipe.reserve_url(A,str(uuid4()),'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
    second,_=pipe.reserve_url(B,str(uuid4()),'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
    with pipe.conn:
        pipe.conn.execute('UPDATE private_tasks SET created_at=100 WHERE id=?',(first['id'],))
        pipe.conn.execute('UPDATE private_tasks SET created_at=200 WHERE id=?',(second['id'],))
    one=pipe.task_view(A,first['id']);two=pipe.task_view(B,second['id'])
    assert one['status']=='queued' and one['queue_position']==1
    assert 'high volume of requests' in one['message'] and 'in the queue' in one['message']
    assert two['status']=='queued' and two['queue_position']==2
    assert '#2 in the queue' in two['message'] and 'start automatically' in two['message']
    active=pipe.active_tasks(A)
    assert active[0]['message']==one['message'] and active[0]['queue_position']==1

def test_cache_reuse_expiry_deletion_and_quota(pipe,tmp_path):
    task,_=pipe.reserve_import(A,str(uuid4()),'a.mp3',4)
    path=tmp_path/'inert.bin';path.write_bytes(b'test')
    pipe._store_media(task,path,'mp3',None,int(time.time())+60)
    with pipe.conn:
        pipe.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],));pipe.conn.execute("UPDATE songs SET status='ready' WHERE id=?",(task['song_id'],))
    pub=pipe.task_view(A,task['id'])['song_id']
    local=pipe.audio_path(A,pub,0)[0]
    assert local.is_file() and pipe.settings.media_cache_dir in local.parents
    with pytest.raises(PipelineError) as ex:pipe.audio_path(B,pub,0)
    assert ex.value.status==404
    r=pipe.reserve_render(A,pub,2,str(uuid4()));assert r['status']=='queued'
    same=pipe.reserve_render(A,pub,2,str(uuid4()));assert same['id']==r['id']
    with pytest.raises(PipelineError):pipe.reserve_render(A,pub,3,str(uuid4()))
    with pipe.conn: row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(r['id'],)).fetchone())
    pipe._store_media(row,path,'mp3',r['transposition_id'],int(time.time())+60)
    with pipe.conn:pipe.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(r['id'],))
    cached=pipe.reserve_render(A,pub,2,str(uuid4()));assert cached['cached'] and pipe.usage(A)['renders_used']==1
    assert pipe.audio_path(A,pub,2)[1]==r['transposition_id']
    assert not pipe.store.objects
    keys=[r['cache_key'] for r in pipe.conn.execute('SELECT cache_key FROM private_media WHERE song_id=?',(task['song_id'],))]
    assert keys and all(pipe.cache.path_for(k) for k in keys)
    with pipe.conn:pipe.conn.execute('UPDATE private_media SET expires_at=0')
    with pytest.raises(PipelineError):pipe.audio_path(A,pub,2)
    pipe._gc()
    assert all(not (pipe.settings.media_cache_dir/k).exists() for k in keys)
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
    assert not pipe.store.objects and not pipe.stage_path(task).exists()
    assert pipe.conn.execute('SELECT count(*) FROM private_media WHERE song_id=?',(task['song_id'],)).fetchone()[0]==1
    pub=pipe.task_view(A,task['id'])['song_id']
    view=pipe.reserve_render(A,pub,2,str(uuid4()));assert view['status']=='queued'
    t=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(view['id'],)).fetchone())
    def fake_render(path,folder,shift):
        assert path.is_file() and pipe.settings.media_cache_dir in path.parents
        dest=folder/'inert-output.bin';dest.write_bytes(b'test-result');return dest
    monkeypatch.setattr('tunerange.private_pipeline.render_shifted',fake_render)
    pipe._process(t)
    assert pipe.task_view(A,t['id'])['status']=='done'
    assert not pipe.store.objects and pipe.reserve_render(A,pub,2,str(uuid4()))['cached']
    assert pipe.conn.execute('SELECT count(*) FROM private_media WHERE song_id=?',(task['song_id'],)).fetchone()[0]==2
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
    path,variant=pipe.audio_path(A,pub,0,'off')
    assert path.is_file() and variant
    shifted=pipe.reserve_render(A,pub,2,str(uuid4()),'off');assert shifted['status']=='queued'
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(shifted['id'],)).fetchone())
    pipe._process(row)
    assert pipe.task_view(A,shifted['id'])['status']=='done'
    assert calls=={'vocals':1,'shift':1}
    assert pipe.audio_path(A,pub,2,'off')[1]==shifted['transposition_id']
    cached=pipe.reserve_render(A,pub,2,str(uuid4()),'off')
    assert cached['cached'] and cached['status']=='done'
    assert pipe.usage(A)['renders_used']==2
    with pytest.raises(PipelineError) as e:pipe.reserve_render(A,pub,0,str(uuid4()),'maybe')
    assert e.value.status==400
    with pytest.raises(PipelineError) as e:pipe.audio_path(B,pub,0,'off')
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
    with pytest.raises(PipelineError):pipe.audio_path(A,pub,0,'off')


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
    assert audio.status_code==200 and audio.content==b'instrumental-audio'
    assert audio.headers['content-type'].startswith('audio/')
    assert audio.headers['x-transposition-id']==response.json()['transposition_id']
    full=client.get(f'/api/songs/{pub}/audio')
    assert full.status_code==200 and full.content==b'original-audio'
    monkeypatch.setattr('tunerange.private_pipeline.separation_available',lambda:False)
    assert client.get(f'/api/songs/{pub}').json()['instrumental'] is True
    p.conn.close()


def test_upload_transfer_is_r2_ingress_then_local_cache_only(pipe,tmp_path,monkeypatch):
    task,new=pipe.reserve_import(A,str(uuid4()),'transfer.mp3',4)
    assert new
    pipe.stage_path(task).write_bytes(b'test')
    pipe.queue_import(task)
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(task['id'],)).fetchone())
    key=row['transfer_key']
    assert row['status']=='queued' and key and row['transfer_sha256']==digest_file_bytes(b'test')
    assert list(pipe.store.objects)==[key]
    assert key.startswith('singerist-private/v1/'+A+'/')
    assert not pipe.stage_path(task).exists()
    assert not [p for p in pipe.cache.root.rglob('*') if p.is_file()]
    monkeypatch.setattr(pipe,'_prepare_audio',lambda path,suffix,analysis:45.0)
    monkeypatch.setattr('tunerange.private_pipeline.analyze_chords',lambda analysis:[])
    monkeypatch.setattr('tunerange.private_pipeline.estimate_key',
                        lambda segments:SimpleNamespace(key=parse_key('C major'),confidence=.9))
    pipe._process(row)
    assert pipe.task_view(A,task['id'])['status']=='done'
    assert not pipe.store.objects
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(task['id'],)).fetchone())
    assert row['transfer_key'] is None
    media=pipe.conn.execute('SELECT * FROM private_media WHERE song_id=?',(task['song_id'],)).fetchone()
    assert media['cache_key'].startswith('originals/')
    assert pipe.cache.path_for(media['cache_key']).read_bytes()==b'test'
    assert pipe.cache.path_for(analysis_key(media['sha256'])) is not None


def digest_file_bytes(data):
    return hashlib.sha256(data).hexdigest()


def test_direct_url_import_caches_locally_without_r2(pipe,tmp_path,monkeypatch):
    url='https://www.youtube.com/watch?v=dQw4w9WgXcQ'
    task,new=pipe.reserve_url(A,str(uuid4()),url)
    assert new and task['status']=='queued'
    fetched=tmp_path/'fetched.mp3'; fetched.write_bytes(b'local-url-audio')
    result=ingest.IngestResult(fetched,fetched,8.0,
        'Victory Worship - Tribes (Official Music Video)','Victory Worship','Tribes')
    monkeypatch.setattr(ingest,'ingest_url',lambda link,folder: result)
    def forbidden_put(*args,**kwargs):
        raise AssertionError('URL imports must not use R2 ingress')
    monkeypatch.setattr(pipe.store,'put',forbidden_put)
    monkeypatch.setattr(pipe,'_prepare_audio',lambda *args: 8.0)
    monkeypatch.setattr('tunerange.private_pipeline.analyze_chords',lambda analysis:[
        ChordSegment(0,4,parse_jams('C'))])
    monkeypatch.setattr('tunerange.private_pipeline.estimate_key',
                        lambda segments:SimpleNamespace(key=parse_key('C major'),confidence=.9))
    row=dict(pipe.conn.execute('SELECT * FROM private_tasks WHERE id=?',(task['id'],)).fetchone())
    pipe._process(row)
    assert pipe.task_view(A,task['id'])['status']=='done'
    assert not pipe.store.objects
    media=pipe.conn.execute('SELECT * FROM private_media WHERE song_id=?',(task['song_id'],)).fetchone()
    assert media['cache_key'].startswith('originals/')
    assert pipe.cache.path_for(media['cache_key']).read_bytes()==b'local-url-audio'
    assert pipe.cache.path_for(analysis_key(media['sha256'])) is not None
    song=pipe.conn.execute('SELECT * FROM songs WHERE id=?',(task['song_id'],)).fetchone()
    assert song['status']=='ready' and song['title']=='Victory Worship - Tribes (Official Music Video)'
    assert song['artist']=='Victory Worship' and song['track']=='Tribes'
    assert list(pipe.cache.staging_root.iterdir())==[]


def test_private_audio_streams_local_file_with_ranges_and_private_headers(tmp_path):
    app=create_app(Settings(data_dir=tmp_path),AuthConfig(True,'https://test.supabase.co','sb_publishable_test'),
                   private_enabled=True,r2_store=FakeStore())
    p=app.state.private_pipeline
    task,_=p.reserve_import(A,str(uuid4()),'song.wav',10)
    path=tmp_path/'original.wav';path.write_bytes(b'0123456789')
    p._store_media(task,path,'wav',None,int(time.time())+300)
    with p.conn:
        p.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],))
        p.conn.execute("UPDATE songs SET status='ready' WHERE id=?",(task['song_id'],))
    pub=p.task_view(A,task['id'])['song_id']
    client=TestClient(app,base_url=ORIGIN,follow_redirects=False);client.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=A):client.get('/auth/callback?code=fake')
    other=TestClient(app,base_url=ORIGIN,follow_redirects=False);other.get('/auth/google')
    with patch('tunerange.auth.exchange_google',return_value=B):other.get('/auth/callback?code=fake')
    guest=TestClient(app,base_url=ORIGIN,follow_redirects=False)

    full=client.get(f'/api/songs/{pub}/audio')
    assert full.status_code==200 and full.content==b'0123456789'
    assert full.headers['content-type'].startswith('audio/wav')
    assert 'private' in full.headers['cache-control'] and 'no-store' in full.headers['cache-control']
    assert full.headers['referrer-policy']=='no-referrer'
    partial=client.get(f'/api/songs/{pub}/audio',headers={'Range':'bytes=2-5'})
    assert partial.status_code==206 and partial.content==b'2345'
    assert partial.headers['content-range']=='bytes 2-5/10'
    assert 'private' in partial.headers['cache-control'] and 'no-store' in partial.headers['cache-control']
    assert other.get(f'/api/songs/{pub}/audio').status_code==404
    assert guest.get(f'/api/songs/{pub}/audio').status_code==401
    # The response came from the local cache, not a remote redirect.
    assert 'location' not in full.headers
    p.conn.close()


def test_legacy_private_media_migrates_and_lazily_materializes_r2_objects(tmp_path):
    settings=Settings(data_dir=tmp_path);settings.ensure_dirs()
    conn=db.connect(settings.db_path);db.init_schema(conn)
    song_id=db.create_song(conn,'Legacy','upload','legacy',user_id=A)
    with conn:conn.execute("UPDATE songs SET status='ready' WHERE id=?",(song_id,))
    owner=db.song_ownership(conn,song_id);public=owner['public_id']
    variant_id=db.transposition_id(conn,song_id,2,'on','on')
    conn.executescript("""
    CREATE TABLE private_tasks(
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
    CREATE TABLE private_media(
     id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
     variant_id TEXT, object_key TEXT NOT NULL UNIQUE,
     suffix TEXT NOT NULL, bytes INTEGER NOT NULL CHECK(bytes > 0), sha256 TEXT,
     state TEXT NOT NULL CHECK(state IN ('staged','ready','delete_pending','deleted')),
     created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
     FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE,
     FOREIGN KEY(variant_id,song_id,user_id) REFERENCES transpositions(id,song_id,user_id) ON DELETE CASCADE
    );
    CREATE UNIQUE INDEX private_one_original ON private_media(song_id) WHERE variant_id IS NULL AND state IN ('staged','ready');
    CREATE UNIQUE INDEX private_one_variant ON private_media(variant_id) WHERE variant_id IS NOT NULL AND state IN ('staged','ready');
    """)
    store=FakeStore()
    now=int(time.time())
    original_bytes=b'legacy-original';original_obj=str(uuid4())
    original_key_r2=object_key(A,public,original_obj,'mp3')
    store.objects[original_key_r2]=original_bytes
    variant_bytes=b'legacy-variant';variant_obj=str(uuid4())
    variant_key_r2=object_key(A,public,variant_obj,'mp3')
    store.objects[variant_key_r2]=variant_bytes
    with conn:
        conn.execute(
            "INSERT INTO private_media(id,song_id,user_id,variant_id,object_key,suffix,bytes,sha256,state,created_at,expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,'ready',?,?)",
            (original_obj,song_id,A,None,original_key_r2,'mp3',len(original_bytes),digest_file_bytes(original_bytes),now,now+3600))
        conn.execute(
            "INSERT INTO private_media(id,song_id,user_id,variant_id,object_key,suffix,bytes,sha256,state,created_at,expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,'ready',?,?)",
            (variant_obj,song_id,A,variant_id,variant_key_r2,'mp3',len(variant_bytes),digest_file_bytes(variant_bytes),now,now+3600))
    p=PrivatePipeline(conn,settings,store,True)
    columns={row['name']:row for row in conn.execute('PRAGMA table_info(private_media)')}
    assert 'cache_key' in columns and 'last_used_at' in columns
    assert columns['object_key']['notnull']==0
    assert conn.execute('SELECT count(*) FROM private_media').fetchone()[0]==2

    local_path,_=p.audio_path(A,public,0)
    assert local_path.is_file() and local_path.read_bytes()==original_bytes
    assert settings.media_cache_dir in local_path.parents
    assert original_key_r2 not in store.objects
    original_row=conn.execute('SELECT * FROM private_media WHERE variant_id IS NULL').fetchone()
    assert original_row['object_key'] is None and original_row['cache_key'].startswith('originals/')
    assert original_row['last_used_at'] is not None
    variant_path,got_variant=p.audio_path(A,public,2)
    assert got_variant==variant_id and variant_path.is_file()
    assert variant_path.read_bytes()==variant_bytes
    assert variant_key_r2 not in store.objects
    variant_row=conn.execute('SELECT * FROM private_media WHERE variant_id=?',(variant_id,)).fetchone()
    assert variant_row['object_key'] is None and variant_row['cache_key'].startswith('variants/legacy/')
    # Subsequent playback uses the local cache directly.
    store.download=lambda *args,**kwargs: (_ for _ in ()).throw(AssertionError('should not re-download'))
    assert p.audio_path(A,public,0)[0]==local_path
    assert p.audio_path(A,public,2)[0]==variant_path
    conn.close()


def test_shared_cache_accounting_reference_gc_and_analysis_cleanup(pipe,tmp_path):
    data=b'shared-audio';path=tmp_path/'shared.mp3';path.write_bytes(data)
    task_a,_=pipe.reserve_import(A,str(uuid4()),'a.mp3',len(data))
    task_b,_=pipe.reserve_import(B,str(uuid4()),'b.mp3',len(data))
    expires=int(time.time())+300
    row_a=pipe._store_media(task_a,path,'mp3',None,expires)
    row_b=pipe._store_media(task_b,path,'mp3',None,expires)
    assert row_a['cache_key']==row_b['cache_key']
    key=row_a['cache_key'];analysis=pipe.cache.write_json(analysis_key(row_a['sha256']),{'version':1})
    assert pipe.cache.path_for(key).read_bytes()==data
    assert pipe.metrics()['storage_bytes']==len(data)
    stray=pipe.cache.root/'analysis'/'zz'/'stray.json';stray.parent.mkdir(parents=True);stray.write_bytes(b'{}')
    assert pipe._sweep_orphans(min_age=0)==1 and not stray.exists()
    assert pipe.cache.path_for(key) and pipe.cache.path_for(analysis)

    with pipe.conn:pipe.conn.execute("UPDATE private_media SET expires_at=0 WHERE user_id=?",(A,))
    pipe._gc()
    assert pipe.cache.path_for(key) is not None and pipe.cache.path_for(analysis) is not None
    deleted=pipe.conn.execute('SELECT state,cache_key FROM private_media WHERE song_id=?',(task_a['song_id'],)).fetchone()
    assert deleted['state']=='deleted' and deleted['cache_key'] is None
    assert pipe.metrics()['storage_bytes']==len(data)

    with pipe.conn:pipe.conn.execute("UPDATE private_media SET expires_at=0 WHERE user_id=?",(B,))
    pipe._gc()
    assert pipe.cache.path_for(key) is None and pipe.cache.path_for(analysis) is None
    assert pipe.metrics()['storage_bytes']==0


def test_storage_cap_rejection_removes_newly_cached_file(pipe,tmp_path,monkeypatch):
    monkeypatch.setattr('tunerange.private_pipeline.STORAGE_CAP',10)
    task,_=pipe.reserve_import(A,str(uuid4()),'too-big.mp3',20)
    path=tmp_path/'too-big.mp3';path.write_bytes(b'x'*20)
    with pytest.raises(PipelineError) as exc:
        pipe._store_media(task,path,'mp3',None,int(time.time())+300)
    assert exc.value.status==503
    assert pipe.conn.execute('SELECT count(*) FROM private_media').fetchone()[0]==0
    assert not [p for p in pipe.cache.root.rglob('*') if p.is_file()]


def test_start_cleans_interrupted_reserved_transfer_but_keeps_queued_transfer(pipe,tmp_path,monkeypatch):
    reserved,_=pipe.reserve_import(A,str(uuid4()),'reserved.mp3',4)
    pipe.stage_path(reserved).write_bytes(b'test')
    owner=db.song_ownership(pipe.conn,reserved['song_id'])
    orphan_key=object_key(A,owner['public_id'],reserved['id'],'mp3')
    pipe.store.objects[orphan_key]=b'test'

    queued,_=pipe.reserve_import(B,str(uuid4()),'queued.mp3',4)
    pipe.stage_path(queued).write_bytes(b'data')
    pipe.queue_import(queued)
    queued_key=next(k for k in pipe.store.objects if k!=orphan_key)
    assert queued_key!=orphan_key

    monkeypatch.setattr(pipe,'_loop',lambda: None)
    pipe.start()
    assert pipe.stop()
    failed_row=pipe.conn.execute('SELECT status,error FROM private_tasks WHERE id=?',(reserved['id'],)).fetchone()
    assert failed_row['status']=='failed' and 'Interrupted' in failed_row['error']
    assert orphan_key not in pipe.store.objects
    queued_row=pipe.conn.execute('SELECT status,transfer_key FROM private_tasks WHERE id=?',(queued['id'],)).fetchone()
    assert queued_row['status']=='queued' and queued_row['transfer_key']==queued_key
    assert queued_key in pipe.store.objects
    assert not pipe.stage_path(reserved).exists() and not pipe.stage_path(queued).exists()
    assert pipe.usage(A)['imports_used']==0


def test_legacy_r2_delete_failure_still_evicts_local_cache_and_retries(pipe,tmp_path,monkeypatch):
    task,_=pipe.reserve_import(A,str(uuid4()),'legacy.mp3',4)
    path=tmp_path/'legacy.mp3';path.write_bytes(b'legacy')
    row=pipe._store_media(task,path,'mp3',None,int(time.time())+300)
    local=pipe.cache.path_for(row['cache_key'])
    assert local and local.is_file()
    owner=db.song_ownership(pipe.conn,task['song_id'])
    legacy_key=object_key(A,owner['public_id'],row['id'],'mp3')
    with pipe.conn:
        pipe.conn.execute("UPDATE private_media SET object_key=?,state='ready',expires_at=? WHERE id=?",
                          (legacy_key,0,row['id']))
        pipe.conn.execute("UPDATE songs SET status='ready' WHERE id=?", (task['song_id'],))
    blocked=True
    def flaky_delete(key):
        if blocked:
            raise StorageError('offline')
        pipe.store.objects.pop(key,None)
    monkeypatch.setattr(pipe.store,'delete',flaky_delete)
    pipe._gc()
    updated=pipe.conn.execute('SELECT * FROM private_media WHERE id=?',(row['id'],)).fetchone()
    assert updated['state']=='delete_pending'
    assert updated['cache_key'] is None and updated['object_key']==legacy_key
    assert not local.exists()
    assert pipe.metrics()['storage_bytes']==0
    blocked=False
    pipe._gc()
    final=pipe.conn.execute('SELECT state,object_key,cache_key FROM private_media WHERE id=?',(row['id'],)).fetchone()
    assert final['state']=='deleted' and final['object_key'] is None and final['cache_key'] is None


def test_failed_import_evicts_cached_media_and_releases_quota(pipe,tmp_path):
    task,_=pipe.reserve_import(A,str(uuid4()),'bad.mp3',4)
    path=tmp_path/'bad.mp3';path.write_bytes(b'data')
    media=pipe._store_media(task,path,'mp3',None,int(time.time())+300)
    cached=pipe.cache.path_for(media['cache_key'])
    assert cached and cached.is_file()
    pipe.fail(task,'Invalid audio')
    assert pipe.usage(A)['imports_used']==0
    assert pipe.conn.execute('SELECT state FROM private_media WHERE id=?',(media['id'],)).fetchone()['state']=='delete_pending'
    pipe._gc()
    assert not cached.exists()
    row=pipe.conn.execute('SELECT state,cache_key FROM private_media WHERE id=?',(media['id'],)).fetchone()
    assert row['state']=='deleted' and row['cache_key'] is None
