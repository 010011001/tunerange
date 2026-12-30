"""No real audio or external lyrics: inert bytes and timing fixtures only."""
import time
from uuid import uuid4
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient
from tunerange import alignment,db
from tunerange.app import create_app
from tunerange.auth import AuthConfig,ORIGIN
from tunerange.config import Settings
from tunerange.private_pipeline import PipelineError, PrivatePipeline
from tunerange.theory.notes import parse_key
from tunerange.theory.chords import ChordSegment,parse_jams
from test_private_pipeline import FakeStore,A,B

def fixture_result(text="Alpha beta\n\nGamma delta"):
    return alignment.validate_timings(text,[
        {"word":w,"start":t,"end":t+.4,"probability":.88}
        for w,t in zip(text.split(),[1,2,5,6])
    ],8)

def test_mapping_and_validation():
    result=fixture_result()
    rows=alignment.sheet_rows(result,[{"label":"C","start_s":0,"end_s":1.5},
         {"label":"G","start_s":1.5,"end_s":5.5},{"label":"F","start_s":5.5,"end_s":8}])
    assert rows[0]["chunks"]==[{"chord":"C","text":"Alpha "},{"chord":"G","text":"beta"}]
    assert rows[1]["chunks"][0]["text"]==" "
    assert rows[2]["chunks"]==[{"chord":"G","text":"Gamma "},{"chord":"F","text":"delta"}]
    with pytest.raises(ValueError):alignment.validate_timings("Alpha beta",[],8)
    with pytest.raises(ValueError):alignment.validate_timings("Alpha beta",[
        {"word":"wrong","start":0,"end":1,"probability":.9},{"word":"beta","start":2,"end":3,"probability":.9}],8)
    with pytest.raises(ValueError):alignment.validate_reference("a "*1801,"en")

def test_partial_word_timings_keep_valid_chords_and_leave_missed_words_plain():
    actual=[
        {"word":"Alpha","start":1,"end":1.4,"probability":.9},
        {"word":"beta","start":1.5,"end":1.5,"probability":0},
        {"word":"extra","start":2,"end":2.2,"probability":.8},
        {"word":"gamma","start":3,"end":3.4,"probability":.8},
        {"word":"delta","start":4,"end":4.4,"probability":.9},
    ]
    result=alignment.validate_timings("Alpha beta gamma delta",actual,8)
    assert result["words"][1] is None
    rows=alignment.sheet_rows(result,[{"label":"C","start_s":0,"end_s":2},
         {"label":"G","start_s":2,"end_s":8}])
    assert rows[0]["chunks"]==[
        {"chord":"C","text":"Alpha "},{"chord":None,"text":"beta "},
        {"chord":"G","text":"gamma delta"},
    ]

def test_alignment_model_path_uses_hf_home_cache(tmp_path, monkeypatch):
    hf_home = tmp_path / "hf"
    snap = (hf_home / "hub" / "models--Systran--faster-whisper-small" / "snapshots"
            / alignment.MODEL_REVISION)
    snap.mkdir(parents=True)
    monkeypatch.setenv("HF_HOME", str(hf_home))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)
    assert alignment.model_path() == snap


def test_alignment_version_change_invalidates_prior_failed_digest():
    first=alignment.fingerprint("Alpha beta","auto")
    original=alignment.ALIGNMENT_VERSION
    try:
        alignment.ALIGNMENT_VERSION="next"
        assert alignment.fingerprint("Alpha beta","auto")!=first
    finally:
        alignment.ALIGNMENT_VERSION=original

def test_automatic_language_keeps_section_headings_out_of_word_alignment():
    text="[Verse 1]\nAlpha beta\n\n[Chorus]\nGamma delta"
    assert alignment.validate_reference(text,"auto")==text
    spoken=alignment.spoken_text(text)
    assert spoken=="\nAlpha beta\n\n\nGamma delta"
    result=alignment.validate_timings(spoken,[
        {"word":w,"start":t,"end":t+.4,"probability":.88}
        for w,t in zip(spoken.split(),[1,2,5,6])
    ],8)
    result["text"]=text
    rows=alignment.sheet_rows(result,[{"label":"C","start_s":0,"end_s":1.5},
         {"label":"G","start_s":1.5,"end_s":5.5},{"label":"F","start_s":5.5,"end_s":8}])
    assert rows[0]["chunks"]==[{"chord":None,"text":"[Verse 1]"}]
    assert rows[1]["chunks"]==[{"chord":"C","text":"Alpha "},{"chord":"G","text":"beta"}]
    assert rows[3]["chunks"]==[{"chord":None,"text":"[Chorus]"}]

def test_low_probability_music_words_can_still_align():
    actual=[
        {"word":"Alpha","start":1,"end":1.4,"probability":0.12},
        {"word":"beta","start":2,"end":2.4,"probability":0.18},
        {"word":"gamma","start":3,"end":3.4,"probability":0.17},
        {"word":"delta","start":4,"end":4.4,"probability":0.16},
    ]
    result=alignment.validate_timings("Alpha beta gamma delta",actual,8)
    assert len([word for word in result["words"] if word])==4

def test_worker_keeps_usable_words_despite_low_language_probability(tmp_path,monkeypatch):
    import json,sys,types
    from tunerange import alignment_worker
    audio=tmp_path/"audio.wav";audio.write_bytes(b"inert")
    request=tmp_path/"request.json"
    request.write_text(json.dumps({"text":"Alpha beta","language":"auto"}))
    output=tmp_path/"output.json"
    seen={}
    class FakeWhisperModel:
        def __init__(self,path,**kwargs): seen["init"]=kwargs
        def transcribe(self,path,**kwargs):
            seen["transcribe"]=kwargs
            words=[types.SimpleNamespace(word=w,start=t,end=t+.4,probability=.8)
                   for w,t in zip(("Alpha","beta"),(1.0,2.0))]
            info=types.SimpleNamespace(language="en",language_probability=.37)
            return iter([types.SimpleNamespace(words=words)]),info
    module=types.ModuleType("faster_whisper");module.WhisperModel=FakeWhisperModel
    monkeypatch.setitem(sys.modules,"faster_whisper",module)
    monkeypatch.setattr(sys,"argv",["alignment_worker.py",str(audio),str(request),
                                    str(output),str(tmp_path/"model")])
    assert alignment_worker.main()==0
    assert seen["transcribe"]["language"] is None
    assert seen["transcribe"]["word_timestamps"] is True
    result=alignment.validate_timings("Alpha beta",json.loads(output.read_text()),8)
    assert result["confidence"]==0.8

def test_private_queue_and_sheet(tmp_path,monkeypatch):
    app=create_app(Settings(data_dir=tmp_path),AuthConfig(True,'https://test.supabase.co','sb_publishable_test'),private_enabled=True,r2_store=FakeStore())
    p=app.state.private_pipeline
    monkeypatch.setattr(alignment,"available",lambda _:True)
    client=TestClient(app,base_url=ORIGIN,follow_redirects=False)
    other=TestClient(app,base_url=ORIGIN,follow_redirects=False)
    for c,uid in ((client,A),(other,B)):
        c.get('/auth/google')
        with patch('tunerange.auth.exchange_google',return_value=uid):c.get('/auth/callback?code=fake')
    task,_=p.reserve_import(A,str(uuid4()),'fixture.mp3',4)
    path=tmp_path/'fixture.bin';path.write_bytes(b'test')
    p._store_media(task,path,'mp3',None,int(time.time())+60)
    with p.conn:
        p.conn.execute("UPDATE private_tasks SET status='done' WHERE id=?",(task['id'],))
        p.conn.execute("UPDATE songs SET status='ready',duration_s=8 WHERE id=?",(task['song_id'],))
    db.set_detected_key(p.conn,task['song_id'],parse_key('C major'),.9)
    db.save_chords(p.conn,task['song_id'],[ChordSegment(0,1.5,parse_jams('C')),ChordSegment(1.5,5.5,parse_jams('G')),ChordSegment(5.5,8,parse_jams('F'))])
    song=p.task_view(A,task['id'])['song_id']
    url=f'/api/private/songs/{song}/alignment'
    payload={'text':'Alpha beta\n\nGamma delta','language':'auto','rights':True}
    assert other.get(url).status_code==404
    assert other.post(url,json=payload,headers={'Origin':ORIGIN}).status_code==404
    assert client.post(url,json=payload).status_code==403
    assert client.post(url,json={**payload,'rights':False},headers={'Origin':ORIGIN}).status_code==400
    assert client.post(url,json=payload,headers={'Origin':ORIGIN}).status_code==202
    queued_view=client.get(url).json()
    assert queued_view['status']=='queued' and queued_view['stage']=='queued'
    assert client.get(f'/api/songs/{song}/sheet').status_code==404
    with pytest.raises(PipelineError) as e:p.reserve_render(A,song,2,str(uuid4()))
    assert e.value.status==429
    with pytest.raises(PipelineError):p.delete_private(A,song)
    monkeypatch.setattr(p.store,'download',lambda key,path,*args:path.write_bytes(p.store.objects[key]),raising=False)
    def preparing(path,suffix,analysis):
        assert p.conn.execute("SELECT stage FROM private_alignments").fetchone()[0]=='preparing'
        return 8.0
    monkeypatch.setattr(p,'_prepare_audio',preparing)
    stages=[]
    original_stage=p._set_alignment_stage
    def record_stage(task_id,stage):
        stages.append(stage)
        original_stage(task_id,stage)
    monkeypatch.setattr(p,'_set_alignment_stage',record_stage)
    def aligning(*args):
        assert p.conn.execute("SELECT stage FROM private_alignments").fetchone()[0]=='analyzing'
        return fixture_result()
    monkeypatch.setattr(alignment,'align_locally',aligning)
    record=dict(p.conn.execute("SELECT * FROM private_alignments").fetchone())
    p._process_alignment(record)
    assert stages==['analyzing','syncing']
    done_view=client.get(url).json()
    assert done_view['status']=='done' and done_view['stage'] is None
    sheet=client.get(f'/api/songs/{song}/sheet').json()
    assert sheet['aligned'] and sheet['rows'][0]['chunks'][0]['chord']=='C'
    shifted=client.get(f'/api/songs/{song}/sheet?semitones=1').json()
    assert shifted['rows'][0]['chunks'][0]['chord']=='Db'
    assert shifted['rows'][0]['chunks'][0]['text']=='Alpha '
    assert other.get(f'/api/songs/{song}/sheet').status_code==404
    assert client.post(url,json=payload,headers={'Origin':ORIGIN}).json()['status']=='done'
    assert p.conn.execute("SELECT count(*) FROM private_alignments").fetchone()[0]==1
    assert client.post(url+'/remove',headers={'Origin':ORIGIN},json={}).json()['status']=='none'
    assert client.get(f'/api/songs/{song}/sheet').status_code==404
    p.delete_private(A,song)
    assert p.conn.execute("SELECT text,result,digest FROM private_alignments").fetchone()[:]==(None,None,'')
    p.conn.close()


def test_existing_alignment_table_migrates_stage_column(tmp_path):
    settings=Settings(data_dir=tmp_path);settings.ensure_dirs()
    conn=db.connect(settings.db_path);db.init_schema(conn)
    conn.executescript("""
    CREATE TABLE private_alignments(
     id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
     digest TEXT NOT NULL, text TEXT, language TEXT NOT NULL, result TEXT,
     status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
     error TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
     FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE
    );
    """)
    PrivatePipeline(conn,settings,None,False)
    columns={row['name'] for row in conn.execute('PRAGMA table_info(private_alignments)')}
    assert 'stage' in columns
    conn.close()
