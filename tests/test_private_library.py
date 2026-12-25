"""Two independent signed-in users; no real audio, no external provider calls."""
from uuid import UUID
import sqlite3
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from tunerange import db
from tunerange.app import create_app
from tunerange.auth import AuthConfig, ORIGIN
from tunerange.config import Settings
from tunerange.theory.notes import parse_key

A='1f32dddc-d1e6-41a0-88ee-9bbbadbc5683'
B='c15c7b8b-56f9-49c2-9804-dfd1b15ebaaa'

@pytest.fixture
def workspace(tmp_path):
    app=create_app(Settings(data_dir=tmp_path,owner_key='maintenance-key'),AuthConfig(True,'https://test.supabase.co','sb_publishable_test'))
    conn=app.state.conn
    a=db.create_song(conn,'A private','upload','fixture',user_id=A)
    b=db.create_song(conn,'B private','upload','fixture',user_id=B)
    legacy=db.create_song(conn,'Old catalog','upload','fixture')
    for song in (a,b,legacy):
        db.set_detected_key(conn,song,parse_key('C major'),.95)
        db.set_song_status(conn,song,'ready')
        db.save_sheet(conn,song,'Fixture text')
    aj=db.create_job(conn,a); db.update_job(conn,aj,status='done')
    bj=db.create_job(conn,b); db.update_job(conn,bj,status='done')
    clients=[]
    for uid in (A,B):
        c=TestClient(app,base_url=ORIGIN,follow_redirects=False)
        c.get('/auth/google')
        with patch('tunerange.auth.exchange_google',return_value=uid):
            assert c.get('/auth/callback?code=fixture').status_code==303
        clients.append(c)
    yield conn,clients, (a,b,legacy), (aj,bj)
    conn.close()

def test_private_library_uuids_and_access(workspace):
    conn,(a,b),(aid,bid,legacy),(aj,bj)=workspace
    a_pub=db.song_ownership(conn,aid)['public_id']; b_pub=db.song_ownership(conn,bid)['public_id']
    assert UUID(a_pub).version == UUID(b_pub).version == 4 and a_pub != b_pub
    for c, own, other, own_job, other_job in ((a,a_pub,b_pub,aj,bj),(b,b_pub,a_pub,bj,aj)):
        assert [s['id'] for s in c.get('/api/songs').json()['songs']] == [own]
        assert c.get('/api/songs/'+own).json()['id']==own
        assert c.get('/api/songs/'+own+'/sheet').status_code==200
        assert c.get('/api/jobs/'+own_job).json()['song_id']==own
        for other_path in ('/api/songs/'+other,'/api/songs/'+other+'/chords?semitones=2', '/api/songs/'+other+'/sheet','/api/songs/'+other+'/audio?semitones=2','/api/jobs/'+other_job,'/api/songs/'+str(legacy),'/api/songs/'+str(aid),'/api/songs/'+str(bid)):
            r=c.get(other_path)
            assert r.status_code==404, (other_path,r.status_code)
            assert 'no-store' in r.headers['cache-control']
        assert c.patch('/api/songs/'+other,json={'title':'stolen'}).status_code==403
        assert c.post('/api/songs/url',json={'url':'https://example.invalid/'}).status_code==403
    # Legacy records are still available only via the maintenance credential.
    assert a.get('/api/songs/'+str(legacy),headers={'X-Owner-Key':'maintenance-key'}).status_code==200

def test_transposition_identifiers_are_distinct_private_and_idempotent(workspace):
    conn,(a,b),(aid,bid,legacy),_=workspace
    ap=db.song_ownership(conn,aid)['public_id']; bp=db.song_ownership(conn,bid)['public_id']
    a_url='/api/songs/'+ap+'/chords?semitones=2'; b_url='/api/songs/'+bp+'/chords?semitones=2'
    ta=a.get(a_url).json()['transposition_id']; tb=b.get(b_url).json()['transposition_id']
    assert UUID(ta).version==UUID(tb).version==4 and ta!=tb
    assert a.get(a_url).json()['transposition_id']==ta
    assert a.get('/api/songs/'+ap+'/chords?semitones=-2').json()['transposition_id']!=ta
    assert a.get('/api/transpositions/'+ta).json()['song_id']==ap
    assert a.get('/api/transpositions/'+tb).status_code==404
    assert b.get('/api/transpositions/'+ta).status_code==404
    assert TestClient(a.app).get('/api/transpositions/'+ta).status_code==401
    assert db.transposition_id(conn,aid,2,drums='off')!=ta
    with pytest.raises(sqlite3.IntegrityError), conn:
        conn.execute('INSERT INTO transpositions(id,song_id,user_id,semitones,drums,vocals) VALUES(?,?,?,?,?,?)',('f4311144-b049-498a-981f-c39e1485dcb3',aid,B,4,'on','on'))
    db.delete_song(conn,aid)
    assert a.get('/api/transpositions/'+ta).status_code==404
    assert len(db.list_private_songs(conn,B))==1
    assert db.get_song(conn,legacy) is not None

def test_existing_database_never_assigns_legacy_songs(tmp_path):
    conn=db.connect(tmp_path/'old.db'); db.init_schema(conn)
    legacy=db.create_song(conn,'Old catalog','upload','fixture')
    db.init_schema(conn); db.init_schema(conn)
    assert db.get_song(conn,legacy) is not None
    assert not db.list_private_songs(conn,A)
    assert db.song_ownership(conn,legacy) is None
    conn.close()
