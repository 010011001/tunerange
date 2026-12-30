"""Private, reference-text alignment. No transcription or source retrieval."""
from __future__ import annotations
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import unicodedata
from array import array
from pathlib import Path

from .model_cache import find_snapshot

MAX_WORDS = 1800
MAX_TEXT_BYTES = 20000
LANGUAGES = {"en", "tl", "es", "fr", "de", "it", "pt", "id"}
MODEL_REVISION = "536b0662742c02347bc0e980a01041f333bce120"
ALIGNMENT_VERSION = "3"
_SECTION = re.compile(
    r"^\s*(?:\[(?:verse|chorus|pre[- ]chorus|bridge|intro|outro|hook|refrain|instrumental|interlude|tag|ending)\b[^\]]*\]"
    r"|\((?:verse|chorus|pre[- ]chorus|bridge|intro|outro|hook|refrain|instrumental|interlude|tag|ending)\)"
    r"|(?:verse|chorus|pre[- ]chorus|bridge|intro|outro|hook|refrain|instrumental|interlude|tag|ending)\s*\d*:)\s*$",
    re.IGNORECASE,
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS private_alignments(
 id TEXT PRIMARY KEY, song_id INTEGER NOT NULL, user_id TEXT NOT NULL,
 digest TEXT NOT NULL, text TEXT, language TEXT NOT NULL, result TEXT,
 status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
 stage TEXT, error TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
 FOREIGN KEY(song_id,user_id) REFERENCES song_owners(song_id,user_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS private_alignments_owner ON private_alignments(user_id,created_at);
CREATE UNIQUE INDEX IF NOT EXISTS private_alignment_active ON private_alignments(user_id)
 WHERE status IN ('queued','running');
"""

def model_path() -> Path:
    found = find_snapshot("Systran/faster-whisper-small", MODEL_REVISION)
    if found:
        return found[0]
    return Path.home()/".cache/huggingface/hub/models--Systran--faster-whisper-small/snapshots"/MODEL_REVISION

def available(data: Path) -> bool:
    deps = data/"alignment-deps"
    return all((deps/p).is_dir() for p in (
        "faster_whisper", "ctranslate2", "av", "tokenizers", "torchaudio",
    )) and all(
        (model_path()/p).is_file() for p in ("model.bin","tokenizer.json","config.json"))

def normalize(word):
    return "".join(c for c in unicodedata.normalize("NFKC",word).casefold() if c.isalnum())

def spoken_text(text):
    """Keep stanza boundaries but omit common non-sung section headings."""
    return "\n".join("" if _SECTION.fullmatch(line) else line for line in text.split("\n"))

def validate_reference(text, language):
    text = text.replace("\r\n","\n").replace("\r","\n").strip()
    words = spoken_text(text).split()
    if language not in LANGUAGES | {"auto"} or not 2 <= len(words) <= MAX_WORDS or len(text.encode()) > MAX_TEXT_BYTES or "\0" in text:
        raise ValueError("Supply 2–1800 words of authorized plain lyrics and choose the language.")
    if any(not normalize(w) for w in words):
        raise ValueError("Remove standalone punctuation or section markers before alignment.")
    return text

def fingerprint(text,language):
    return hashlib.sha256((MODEL_REVISION+"\0"+ALIGNMENT_VERSION+"\0"+language+"\0"+text).encode()).hexdigest()

def _word_matches(expected, actual):
    """Return the best monotonic exact-word mapping, tolerating extras/misses."""
    left=[normalize(word) for word in expected]
    right=[normalize(word.get("word", "")) for word in actual]
    rows=[array("H",[0])*(len(right)+1)]
    for i,word in enumerate(left,1):
        prior=rows[-1]; row=array("H",[0])*(len(right)+1)
        for j,observed in enumerate(right,1):
            row[j]=prior[j-1]+1 if word and word==observed else max(prior[j],row[j-1])
        rows.append(row)
    mapping={};i=len(left);j=len(right)
    while i and j:
        if left[i-1] and left[i-1]==right[j-1] and rows[i][j]==rows[i-1][j-1]+1:
            mapping[i-1]=j-1;i-=1;j-=1
        elif rows[i][j-1]>=rows[i-1][j]: j-=1
        else: i-=1
    return mapping

def validate_timings(text, actual, duration):
    """Keep trustworthy word onsets; leave unmatched words unchorded."""
    expected = text.split()
    mapping=_word_matches(expected,actual)
    if len(mapping)/max(1,len(expected)) < 0.5:
        raise ValueError("The words could not be aligned reliably. Check the lyrics and version.")
    previous = 0.0
    result=[]
    for index in range(len(expected)):
        observed=actual[mapping[index]] if index in mapping else None
        if observed is None:
            result.append(None)
            continue
        try:
            start,end,prob=(float(observed[k]) for k in ("start","end","probability"))
        except (KeyError,TypeError,ValueError):
            result.append(None)
            continue
        if not all(map(math.isfinite,(start,end,prob))) or start==end or prob<0.1:
            result.append(None)
            continue
        if not (0 <= start and previous-0.08 <= start < end <= duration+0.25 and 0 <= prob <= 1 and end-start <= 12):
            result.append(None)
            continue
        start=max(0.0,start);end=min(duration,end)
        if end<=start:
            result.append(None)
            continue
        result.append({"start":round(start,3),"end":round(end,3),"probability":round(prob,3)})
        previous=end
    timed=[word for word in result if word is not None]
    minimum_timed=min(3,len(expected))
    if len(timed)<minimum_timed or len(timed)/max(1,len(expected)) < 0.45:
        raise ValueError("The words could not be aligned reliably. Check the lyrics and version.")
    confidence=sum(word["probability"] for word in timed)/len(timed)
    if confidence<0.15 or (timed[-1]["end"]-timed[0]["start"])/duration<0.10:
        raise ValueError("Alignment confidence is too low. Check the recording and supplied words.")
    # Preserve the actual input spelling, punctuation, and stanza breaks.
    return {"text":text,"words":result,"confidence":round(confidence,3)}

def align_locally(data: Path, audio: Path, text: str, language: str, duration: float, folder: Path):
    if not available(data): raise ValueError("Local alignment model is not ready.")
    req,output=folder/"alignment-input.json",folder/"alignment-output.json"
    req.write_text(json.dumps({"text":spoken_text(text),"language":language}),encoding="utf-8")
    # A separate bounded process releases model RAM after each request; the
    # shared heavy gate bounds simultaneous transposition/analysis/alignment.
    env={"PATH":os.environ.get("PATH","/usr/bin:/bin"),"HOME":str(Path.home()),
         "PYTHONPATH":str(data/"alignment-deps"),"HF_HUB_OFFLINE":"1","TRANSFORMERS_OFFLINE":"1",
         "OMP_NUM_THREADS":"3","MKL_NUM_THREADS":"3","TOKENIZERS_PARALLELISM":"false"}
    proc=subprocess.run([sys.executable,str(Path(__file__).with_name("alignment_worker.py")),
       str(audio),str(req),str(output),str(model_path())],
       env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=1200,check=False)
    if proc.returncode or not output.is_file(): raise ValueError("The alignment worker could not complete this recording.")
    result=validate_timings(spoken_text(text),json.loads(output.read_text()),duration)
    result["text"]=text
    return result

def sheet_rows(aligned, entries):
    """Map measured word onsets to existing chart segments, not guessed chords."""
    words=iter(aligned["words"]); rows=[]; index=0
    for line in aligned["text"].split("\n"):
        if not line.strip():
            rows.append({"kind":"lyric","chunks":[{"chord":None,"text":" "}]})
            continue
        if _SECTION.fullmatch(line):
            rows.append({"kind":"lyric","chunks":[{"chord":None,"text":line}]})
            continue
        chunks=[]; prior=None
        # Preserve all spaces within a line, including the gap between words.
        for match in re.finditer(r"\S+\s*", line):
            w=next(words); t=w["start"] if w else None
            while t is not None and index<len(entries) and entries[index]["end_s"] <= t: index+=1
            active=entries[index] if t is not None and index<len(entries) and entries[index]["start_s"]<=t<entries[index]["end_s"] else None
            label=active["label"] if active else None
            if label=="N.C.": label=None
            part=match.group()
            if chunks and label==prior: chunks[-1]["text"]+=part
            else: chunks.append({"chord":label,"text":part})
            prior=label
        rows.append({"kind":"lyric","chunks":chunks})
    return rows
