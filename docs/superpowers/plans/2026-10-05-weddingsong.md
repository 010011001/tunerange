# WeddingSong Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A web app where you upload a song (file or YouTube link), it detects the chords, and you can change the key — getting back both a correctly re-spelled chord chart and pitch-shifted audio.

**Architecture:** One standalone FastAPI service on `127.0.0.1:8800` with a single-threaded job worker. Audio analysis runs once per song via `lv-chordia`; chords are stored as **pitch-class integers plus a quality string**, never as text. Transposition is then pure arithmetic, and spelling (`F#` vs `Gb`) is a *rendering* concern parameterised by the target key. Audio is pitch-shifted by one ffmpeg `rubberband` pass and cached per semitone offset.

**Tech Stack:** Python 3.12, FastAPI + Uvicorn, Jinja2, SQLite (stdlib `sqlite3`), `lv-chordia` (torch 2.13.0+cpu), `yt-dlp`, ffmpeg/ffprobe, vanilla JS (no build step), pytest, systemd, ngrok.

**Spec:** `docs/superpowers/specs/2026-10-05-weddingsong-design.md`

## Global Constraints

- Python **3.12.3** — the host interpreter. `lv-chordia` requires `>=3.10`.
- torch must be the **CPU** build: `torch==2.13.0+cpu` from `https://download.pytorch.org/whl/cpu`. There is **no CUDA** on this host (AMD RX 6400).
- All of `.venv`, uploads, renders and scratch live under `/mnt/external/Projects/weddingsong` — **never `/tmp`**, which is on the 68%-full NVMe.
- Service binds **`127.0.0.1:8800`** only. Public access is via ngrok, never a direct bind.
- systemd caps, present from the first deploy: `MemoryHigh=4G`, `MemoryMax=6G`, `MemorySwapMax=4G`.
- Upload cap **50 MB**; pending-queue cap **5**; worker concurrency **1**; analysis timeout **600 s**; ingest duration cap **900 s** of audio.
- Audio pitch shift range **−6..+6 semitones** inclusive; outside that is a `400`.
- Chord quality strings are **passed through verbatim** when unrecognised — never raise, never drop.
- ngrok free tier admits **one agent at a time** on the reserved domain. A rival fails `ERR_NGROK_334`.
- Commit after every task. Never push to `main`.

## Review Focus

Five things the spec implies but which no task's happy path would exercise. Each has a test pinned to the task that owns the code.

1. **An unknown chord quality** (`sus4(b7)`, `maj(9)`, `min(11)`) arrives from `lv-chordia` and the display map has no entry — it must render verbatim, not crash or vanish. → Task 4.
2. **A song with no detectable harmony** — all `N` segments (silence, spoken word, a drum loop). Key estimation must not divide by zero or assert a confident key. → Task 6.
3. **A duration bomb** — a YouTube URL that is a 3-hour livestream or a playlist. Must be rejected before analysis, not after 40 minutes of CPU. → Task 8.
4. **Enharmonic no-op transposition** — `key_override` set to `Db` when detection said `C#`. The shift must be `0`, not `12` or `−11`, and the chart must come back unchanged. → Task 5.
5. **A job orphaned by a kill** — the service is OOM-killed or restarted mid-analysis, leaving a row marked `running` forever. Startup must reconcile it to `failed`. → Task 11.

---

## File Structure

```
pyproject.toml                      package metadata, deps, pytest config
.gitignore                          data/, .venv/, __pycache__
src/weddingsong/
  config.py                         paths and limits, read from env with defaults
  theory/notes.py                   pitch classes, key signatures, note spelling
  theory/chords.py                  Chord type, JAMS parsing, display formatting
  theory/transpose.py               transposition (pure arithmetic)
  keyfinder.py                      chord segments -> key estimate + confidence
  ingest.py                         file/URL -> normalised WAV
  analyze.py                        WAV -> chord segments (lv-chordia wrapper)
  render.py                         pitch-shifted audio via ffmpeg
  db.py                             SQLite schema and queries
  jobs.py                           single-slot worker queue
  app.py                            FastAPI routes
  templates/index.html              the one page
  static/app.js, static/app.css     UI behaviour and styling
tests/                              one test module per source module
deploy/weddingsong.service          systemd unit with memory caps
deploy/weddingsong-ngrok.service    ngrok tunnel unit
deploy/weddingsong-wait-app         wait-for-port guard for the tunnel
```

`theory/` is split from the rest because it is pure, has no I/O, and carries the project's correctness burden — it must be testable without a database, a model or a file.

---

## Phase 1 — De-risk

### Task 1: Spike — does `lv-chordia` actually work here?

Throwaway. No product code. The only deliverable is an answer written down.

**Files:**
- Create: `/home/reymarkfallorina/.claude/jobs/8ad80953/tmp/spike/` (scratch, outside the repo)
- Create: `docs/superpowers/spike-2026-10-05-lv-chordia.md` (the findings — this one is kept)

- [ ] **Step 1: Build a scratch venv with the CPU torch wheel**

```bash
mkdir -p "$CLAUDE_JOB_DIR/tmp/spike" && cd "$CLAUDE_JOB_DIR/tmp/spike"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install torch==2.13.0+cpu --index-url https://download.pytorch.org/whl/cpu
```

Expected: torch installs. If `2.13.0+cpu` is unavailable, run `.venv/bin/pip index versions torch --index-url https://download.pytorch.org/whl/cpu` and record the nearest available `2.13.x+cpu`; that becomes the pinned version everywhere in this plan.

- [ ] **Step 2: Install lv-chordia from git**

```bash
.venv/bin/pip install "lv-chordia @ git+https://github.com/openmirlab/lv-chordia.git"
```

Expected: installs without compiling anything. Record the resolved version and whether the 28 MB bundled weights landed:

```bash
.venv/bin/python -c "import lv_chordia, pathlib; p=pathlib.Path(lv_chordia.__file__).parent; print(p); print(sorted(x.name for x in p.rglob('*.sdict')))"
```

- [ ] **Step 3: Make a known-key test clip**

A synthetic clip, so the right answer is known in advance. C major, I–V–vi–IV, one chord per 2 s:

```bash
.venv/bin/pip install numpy soundfile
.venv/bin/python - <<'PY'
import numpy as np, soundfile as sf
sr = 44100
# C major, G major, A minor, F major as semitone sets above C3 (MIDI 48)
progression = [(0,4,7), (7,11,14), (9,12,16), (5,9,12)]
out = []
for _ in range(4):                       # 4 repeats -> 32 s
    for triad in progression:
        t = np.linspace(0, 2.0, int(sr*2.0), endpoint=False)
        chord = sum(np.sin(2*np.pi*(440*2**((48+s-69)/12))*t) for s in triad)
        env = np.minimum(1, np.minimum(t*20, (2.0-t)*20))   # avoid clicks
        out.append(chord/len(triad)*env)
sf.write('test_c_major.wav', np.concatenate(out)*0.5, sr)
print('wrote test_c_major.wav')
PY
```

- [ ] **Step 4: Run inference and measure cost**

```bash
/usr/bin/time -v .venv/bin/python -c "
from lv_chordia.chord_recognition import chord_recognition
import json
r = chord_recognition(audio_path='test_c_major.wav', chord_dict_name='submission')
print(json.dumps(r[:12], indent=1))
print('segments:', len(r))
" 2>&1 | tail -40
```

Record four things: (a) does it run at all, (b) are the chords roughly `C:maj G:maj A:min F:maj` repeating, (c) **the exact label syntax** — in particular how a slash chord is written (`C:maj/3` vs `C:maj/E`), (d) wall-clock and `Maximum resident set size` from `time -v`.

- [ ] **Step 5: Run it on one real song**

Use any MP3 on the host whose key you know. Record wall-clock, peak RSS, and whether the chords are musically plausible. This is the number that sets the UI's progress expectations.

- [ ] **Step 6: Write the findings and commit**

Create `docs/superpowers/spike-2026-10-05-lv-chordia.md` with: resolved torch version, resolved lv-chordia version, weights present yes/no, the exact JAMS label syntax observed (including slash form), seconds-of-audio per second-of-CPU, peak RSS, and a **GO / NO-GO verdict**.

**If NO-GO:** stop. Do not start Task 2. Report back — the fallback is an in-house librosa-chroma + Viterbi decoder, which is a different plan.

```bash
git add docs/superpowers/spike-2026-10-05-lv-chordia.md
git commit -m "docs: record lv-chordia spike findings"
```

---

## Phase 2 — Theory core (pure, no I/O)

### Task 2: Project scaffold and config

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/weddingsong/__init__.py`, `src/weddingsong/config.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: the pinned torch version from Task 1.
- Produces: `config.settings` — an object with `.data_dir`, `.upload_dir`, `.render_dir`, `.work_dir`, `.db_path`, `.max_upload_bytes`, `.max_queue`, `.analysis_timeout_s`, `.max_audio_seconds`, `.max_semitones`, `.host`, `.port`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_config.py
from weddingsong.config import Settings


def test_defaults_live_on_external_disk_not_tmp():
    s = Settings()
    for p in (s.data_dir, s.upload_dir, s.render_dir, s.work_dir):
        assert str(p).startswith("/mnt/external/"), f"{p} must not be on the NVMe"
    assert not str(s.work_dir).startswith("/tmp")


def test_limits_match_the_spec():
    s = Settings()
    assert s.max_upload_bytes == 50 * 1024 * 1024
    assert s.max_queue == 5
    assert s.analysis_timeout_s == 600
    assert s.max_audio_seconds == 900
    assert s.max_semitones == 6
    assert (s.host, s.port) == ("127.0.0.1", 8800)


def test_env_overrides_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    s = Settings()
    assert s.data_dir == tmp_path
    assert s.upload_dir == tmp_path / "uploads"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_config.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'weddingsong'`

- [ ] **Step 3: Write `pyproject.toml`**

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "weddingsong"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "fastapi>=0.115",
    "uvicorn[standard]>=0.30",
    "jinja2>=3.1",
    "python-multipart>=0.0.9",
    "yt-dlp>=2026.8.0",
    "numpy>=2.0",
    "lv-chordia",
]

[project.optional-dependencies]
dev = ["pytest>=8.0", "httpx>=0.27"]

[tool.setuptools.packages.find]
where = ["src"]

[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]
markers = [
    "slow: hits real inference or the network; deselect with -m 'not slow'",
]
```

- [ ] **Step 4: Write `.gitignore`**

```
.venv/
data/
__pycache__/
*.pyc
.pytest_cache/
```

- [ ] **Step 5: Write `src/weddingsong/config.py`**

```python
"""Paths and limits. Every value is env-overridable; defaults match the spec."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_DEFAULT_DATA_DIR = Path("/mnt/external/Projects/weddingsong/data")


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: _env_path("WEDDINGSONG_DATA_DIR", _DEFAULT_DATA_DIR))
    max_upload_bytes: int = field(default_factory=lambda: _env_int("WEDDINGSONG_MAX_UPLOAD_BYTES", 50 * 1024 * 1024))
    max_queue: int = field(default_factory=lambda: _env_int("WEDDINGSONG_MAX_QUEUE", 5))
    analysis_timeout_s: int = field(default_factory=lambda: _env_int("WEDDINGSONG_ANALYSIS_TIMEOUT_S", 600))
    max_audio_seconds: int = field(default_factory=lambda: _env_int("WEDDINGSONG_MAX_AUDIO_SECONDS", 900))
    max_semitones: int = field(default_factory=lambda: _env_int("WEDDINGSONG_MAX_SEMITONES", 6))
    host: str = field(default_factory=lambda: os.environ.get("WEDDINGSONG_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("WEDDINGSONG_PORT", 8800))

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def render_dir(self) -> Path:
        return self.data_dir / "renders"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "weddingsong.db"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.upload_dir, self.render_dir, self.work_dir):
            p.mkdir(parents=True, exist_ok=True)


settings = Settings()
```

- [ ] **Step 6: Create the real venv and install**

```bash
cd /mnt/external/Projects/weddingsong
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install torch==2.13.0+cpu --index-url https://download.pytorch.org/whl/cpu
.venv/bin/pip install "lv-chordia @ git+https://github.com/openmirlab/lv-chordia.git"
.venv/bin/pip install -e ".[dev]"
```

- [ ] **Step 7: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_config.py -v`
Expected: 3 passed

- [ ] **Step 8: Commit**

```bash
git add pyproject.toml .gitignore src/weddingsong/__init__.py src/weddingsong/config.py tests/test_config.py
git commit -m "feat: project scaffold and settings"
```

---

### Task 3: `theory/notes.py` — keys, signatures and note spelling

The foundation everything else stands on. Spelling is decided by **key signature**, never by a flat lookup table — that is what makes `F#` come out of D major and `Gb` out of D♭ major.

**Files:**
- Create: `src/weddingsong/theory/__init__.py`, `src/weddingsong/theory/notes.py`, `tests/test_notes.py`

**Interfaces:**
- Produces:
  - `Key(tonic: str, mode: str)` frozen dataclass; `.tonic_pc -> int`, `.signature -> int` (signed: `+2` = two sharps, `−3` = three flats)
  - `parse_key(text: str) -> Key` — accepts `"D"`, `"D major"`, `"Bbm"`, `"A minor"`, `"f# minor"`
  - `format_key(key: Key) -> str` — `"D major"`, `"A minor"`
  - `diatonic_spellings(key: Key) -> dict[int, str]` — the seven pitch classes of the key mapped to their spellings
  - `spell_pc(pc: int, key: Key) -> str`
  - `key_for_shift(source: Key, semitones: int) -> Key`
  - `semitones_between(source: Key, target: Key) -> int` — signed, in `−5..+6`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_notes.py
import pytest

from weddingsong.theory.notes import (
    Key, parse_key, format_key, diatonic_spellings, spell_pc,
    key_for_shift, semitones_between,
)


def test_pitch_class_of_tonic():
    assert Key("C", "major").tonic_pc == 0
    assert Key("F#", "major").tonic_pc == 6
    assert Key("Bb", "major").tonic_pc == 10


@pytest.mark.parametrize("tonic,mode,sig", [
    ("C", "major", 0), ("G", "major", 1), ("D", "major", 2), ("B", "major", 5),
    ("F#", "major", 6), ("F", "major", -1), ("Bb", "major", -2),
    ("Eb", "major", -3), ("Ab", "major", -4), ("Gb", "major", -6),
    ("A", "minor", 0), ("E", "minor", 1), ("C", "minor", -3), ("F#", "minor", 3),
])
def test_key_signatures(tonic, mode, sig):
    assert Key(tonic, mode).signature == sig


def test_minor_uses_relative_minor_signature():
    # A minor has no accidentals, unlike A major's three sharps.
    assert Key("A", "minor").signature == 0
    assert Key("A", "major").signature == 3


def test_diatonic_spellings_of_d_major():
    # D E F# G A B C#
    assert diatonic_spellings(Key("D", "major")) == {
        2: "D", 4: "E", 6: "F#", 7: "G", 9: "A", 11: "B", 1: "C#",
    }


def test_diatonic_spellings_of_c_minor():
    # Natural minor: C D Eb F G Ab Bb
    assert diatonic_spellings(Key("C", "minor")) == {
        0: "C", 2: "D", 3: "Eb", 5: "F", 7: "G", 8: "Ab", 10: "Bb",
    }


def test_spell_diatonic_note_uses_the_key_spelling():
    assert spell_pc(6, Key("D", "major")) == "F#"     # not Gb
    assert spell_pc(3, Key("Bb", "major")) == "Eb"    # not D#
    assert spell_pc(8, Key("C", "minor")) == "Ab"     # not G#


def test_spell_chromatic_note_follows_key_accidental_direction():
    assert spell_pc(6, Key("C", "major")) == "F#"     # sharp key -> sharps
    assert spell_pc(6, Key("F", "major")) == "Gb"     # flat key -> flats
    assert spell_pc(1, Key("C", "major")) == "C#"


@pytest.mark.parametrize("src,semis,expected", [
    (Key("C", "major"), 2, Key("D", "major")),
    (Key("C", "major"), -1, Key("B", "major")),      # 5 sharps beats Cb's 7 flats
    (Key("A", "major"), 1, Key("Bb", "major")),      # A# major is not a key
    (Key("Eb", "major"), 1, Key("E", "major")),
    (Key("G", "major"), 3, Key("Bb", "major")),
    (Key("A", "minor"), 3, Key("C", "minor")),
    (Key("F", "major"), 6, Key("B", "major")),
    (Key("C", "major"), 6, Key("F#", "major")),      # 6/6 tie, up -> sharps
    (Key("C", "major"), -6, Key("Gb", "major")),     # 6/6 tie, down -> flats
    (Key("C", "major"), 0, Key("C", "major")),
])
def test_key_for_shift(src, semis, expected):
    assert key_for_shift(src, semis) == expected


def test_semitones_between_is_zero_for_enharmonic_same_key():
    # Review Focus #4: Db and C# are the same pitch; the shift is 0, not 12 or -11.
    assert semitones_between(Key("C#", "major"), Key("Db", "major")) == 0
    assert semitones_between(Key("C", "major"), Key("C", "major")) == 0


def test_semitones_between_takes_the_short_way_round():
    assert semitones_between(Key("C", "major"), Key("D", "major")) == 2
    assert semitones_between(Key("C", "major"), Key("B", "major")) == -1
    assert semitones_between(Key("C", "major"), Key("A", "major")) == -3


@pytest.mark.parametrize("text,expected", [
    ("D", Key("D", "major")),
    ("D major", Key("D", "major")),
    ("Bbm", Key("Bb", "minor")),
    ("A minor", Key("A", "minor")),
    ("f# minor", Key("F#", "minor")),
    ("Eb", Key("Eb", "major")),
])
def test_parse_key(text, expected):
    assert parse_key(text) == expected


def test_parse_key_rejects_nonsense():
    with pytest.raises(ValueError):
        parse_key("H major")


def test_format_key_roundtrips():
    for k in (Key("D", "major"), Key("A", "minor"), Key("Bb", "major")):
        assert parse_key(format_key(k)) == k
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_notes.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'weddingsong.theory'`

- [ ] **Step 3: Write `src/weddingsong/theory/__init__.py`**

```python
"""Pure music theory. No I/O, no dependencies beyond the standard library."""
```

- [ ] **Step 4: Write `src/weddingsong/theory/notes.py`**

```python
"""Keys, key signatures and note spelling.

The rule that matters: a pitch class is spelled by looking it up in the
*target key's* diatonic set. That is why transposing C major up two
semitones yields F# and never Gb.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

NATURAL_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
LETTERS = "CDEFGAB"

SHARP_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT_NAMES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")

# Signed accidental count per key: positive = sharps, negative = flats.
MAJOR_SIGNATURES = {
    "Cb": -7, "Gb": -6, "Db": -5, "Ab": -4, "Eb": -3, "Bb": -2, "F": -1,
    "C": 0, "G": 1, "D": 2, "A": 3, "E": 4, "B": 5, "F#": 6, "C#": 7,
}
# A minor key carries its relative major's signature.
MINOR_SIGNATURES = {
    "Ab": -7, "Eb": -6, "Bb": -5, "F": -4, "C": -3, "G": -2, "D": -1,
    "A": 0, "E": 1, "B": 2, "F#": 3, "C#": 4, "G#": 5, "D#": 6, "A#": 7,
}

SHARP_ORDER = "FCGDAEB"
FLAT_ORDER = "BEADGCF"

# Scale degrees of the major and natural-minor scales, in semitones.
MAJOR_STEPS = (0, 2, 4, 5, 7, 9, 11)
MINOR_STEPS = (0, 2, 3, 5, 7, 8, 10)

_KEY_RE = re.compile(r"^\s*([A-Ga-g])([#b]?)\s*(maj|major|m|min|minor)?\s*$")


def _signatures(mode: str) -> dict[str, int]:
    return MAJOR_SIGNATURES if mode == "major" else MINOR_SIGNATURES


@dataclass(frozen=True)
class Key:
    tonic: str   # spelled, e.g. "C", "F#", "Bb"
    mode: str    # "major" or "minor"

    def __post_init__(self) -> None:
        if self.mode not in ("major", "minor"):
            raise ValueError(f"mode must be major or minor, got {self.mode!r}")
        if self.tonic not in _signatures(self.mode):
            raise ValueError(f"{self.tonic} {self.mode} is not a key signature")

    @property
    def tonic_pc(self) -> int:
        letter, accidental = self.tonic[0], self.tonic[1:]
        offset = {"": 0, "#": 1, "b": -1}[accidental]
        return (NATURAL_PC[letter] + offset) % 12

    @property
    def signature(self) -> int:
        return _signatures(self.mode)[self.tonic]


def parse_key(text: str) -> Key:
    m = _KEY_RE.match(text)
    if not m:
        raise ValueError(f"cannot parse key: {text!r}")
    letter, accidental, mode_word = m.group(1).upper(), m.group(2), m.group(3)
    mode = "minor" if mode_word in ("m", "min", "minor") else "major"
    return Key(letter + accidental, mode)


def format_key(key: Key) -> str:
    return f"{key.tonic} {key.mode}"


def diatonic_spellings(key: Key) -> dict[int, str]:
    """The key's seven pitch classes, each mapped to its spelling in this key."""
    sig = key.signature
    accidental_for = {letter: "" for letter in LETTERS}
    if sig > 0:
        for letter in SHARP_ORDER[:sig]:
            accidental_for[letter] = "#"
    elif sig < 0:
        for letter in FLAT_ORDER[:-sig]:
            accidental_for[letter] = "b"

    steps = MAJOR_STEPS if key.mode == "major" else MINOR_STEPS
    tonic_letter_idx = LETTERS.index(key.tonic[0])
    out: dict[int, str] = {}
    for degree, step in enumerate(steps):
        letter = LETTERS[(tonic_letter_idx + degree) % 7]
        out[(key.tonic_pc + step) % 12] = letter + accidental_for[letter]
    return out


def spell_pc(pc: int, key: Key) -> str:
    """Spell a pitch class in a key: diatonic spelling first, else follow the
    key's accidental direction."""
    pc %= 12
    diatonic = diatonic_spellings(key)
    if pc in diatonic:
        return diatonic[pc]
    return SHARP_NAMES[pc] if key.signature >= 0 else FLAT_NAMES[pc]


def key_for_shift(source: Key, semitones: int) -> Key:
    """Pick the target key for a shift: fewest accidentals wins; a 6-sharp /
    6-flat tie goes sharp when shifting up and flat when shifting down."""
    if semitones % 12 == 0:
        return source
    target_pc = (source.tonic_pc + semitones) % 12
    candidates = [
        Key(tonic, source.mode)
        for tonic in _signatures(source.mode)
        if Key(tonic, source.mode).tonic_pc == target_pc
    ]
    prefer_sharps = semitones > 0
    return min(
        candidates,
        key=lambda k: (abs(k.signature), -k.signature if prefer_sharps else k.signature),
    )


def semitones_between(source: Key, target: Key) -> int:
    """Signed shift from source to target, taking the shorter way round.

    Enharmonic keys are the same pitch, so the shift is 0 - not 12.
    """
    delta = (target.tonic_pc - source.tonic_pc) % 12
    return delta - 12 if delta > 6 else delta
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_notes.py -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/theory/__init__.py src/weddingsong/theory/notes.py tests/test_notes.py
git commit -m "feat(theory): keys, signatures and key-aware note spelling"
```

---

### Task 4: `theory/chords.py` — the `Chord` type, JAMS parsing, display

**Files:**
- Create: `src/weddingsong/theory/chords.py`, `tests/test_chords.py`

**Interfaces:**
- Consumes: `Key`, `spell_pc` from Task 3.
- Produces:
  - `Chord(root_pc: int | None, quality: str, bass_pc: int | None)` frozen dataclass; `.is_no_chord -> bool`
  - `ChordSegment(start_s: float, end_s: float, chord: Chord)` frozen dataclass; `.duration -> float`
  - `NO_CHORD: Chord` singleton
  - `parse_jams(label: str) -> Chord`
  - `format_chord(chord: Chord, key: Key) -> str`
  - `chord_tones(chord: Chord) -> tuple[int, ...]` — absolute pitch classes, used by the key finder

**Note on the slash format:** Task 1 Step 4 records whether `lv-chordia` emits `C:maj/3` (scale degree) or `C:maj/E` (absolute note). `parse_jams` handles **both**, so the spike's answer does not change this code.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_chords.py
import pytest

from weddingsong.theory.chords import (
    Chord, ChordSegment, NO_CHORD, parse_jams, format_chord, chord_tones,
)
from weddingsong.theory.notes import Key


def test_parse_simple_triads():
    assert parse_jams("C:maj") == Chord(0, "maj", None)
    assert parse_jams("A:min") == Chord(9, "min", None)
    assert parse_jams("F#:dim") == Chord(6, "dim", None)
    assert parse_jams("Bb:maj7") == Chord(10, "maj7", None)


def test_parse_no_chord():
    assert parse_jams("N") == NO_CHORD
    assert parse_jams("N").is_no_chord


def test_bare_root_means_major():
    assert parse_jams("C") == Chord(0, "maj", None)


def test_parse_slash_chord_by_scale_degree():
    # JAMS inversion notation: /3 is the major third above the root.
    assert parse_jams("C:maj/3") == Chord(0, "maj", 4)
    assert parse_jams("C:maj/5") == Chord(0, "maj", 7)
    assert parse_jams("G:7/b7") == Chord(7, "7", 5)


def test_parse_slash_chord_by_absolute_note():
    assert parse_jams("C:maj/E") == Chord(0, "maj", 4)
    assert parse_jams("Bb:maj/D") == Chord(10, "maj", 2)


def test_bass_equal_to_root_is_normalised_away():
    assert parse_jams("C:maj/1") == Chord(0, "maj", None)


def test_format_uses_key_spelling():
    assert format_chord(Chord(2, "maj", None), Key("D", "major")) == "D"
    assert format_chord(Chord(11, "min", None), Key("D", "major")) == "Bm"
    assert format_chord(Chord(6, "min", None), Key("D", "major")) == "F#m"   # not Gbm
    assert format_chord(Chord(7, "min", None), Key("Bb", "major")) == "Gm"   # not F##m


def test_format_slash_chord():
    assert format_chord(Chord(2, "maj", 6), Key("D", "major")) == "D/F#"
    assert format_chord(Chord(8, "maj", 0), Key("Ab", "major")) == "Ab/C"


def test_format_no_chord():
    assert format_chord(NO_CHORD, Key("C", "major")) == "N.C."


def test_known_qualities_get_friendly_names():
    k = Key("C", "major")
    assert format_chord(Chord(0, "maj", None), k) == "C"
    assert format_chord(Chord(0, "min", None), k) == "Cm"
    assert format_chord(Chord(0, "min7", None), k) == "Cm7"
    assert format_chord(Chord(0, "maj7", None), k) == "Cmaj7"
    assert format_chord(Chord(0, "7", None), k) == "C7"
    assert format_chord(Chord(0, "hdim7", None), k) == "Cm7b5"
    assert format_chord(Chord(0, "sus4", None), k) == "Csus4"


def test_unknown_quality_passes_through_verbatim():
    # Review Focus #1: an unrecognised quality must render, not crash.
    k = Key("C", "major")
    assert format_chord(Chord(0, "sus4(b7)", None), k) == "Csus4(b7)"
    assert format_chord(Chord(0, "min(11)", None), k) == "Cmin(11)"
    assert parse_jams("C:weird(99)") == Chord(0, "weird(99)", None)


def test_chord_tones_of_triads():
    assert chord_tones(Chord(0, "maj", None)) == (0, 4, 7)
    assert chord_tones(Chord(9, "min", None)) == (9, 0, 4)
    assert chord_tones(Chord(0, "min7", None)) == (0, 3, 7, 10)


def test_chord_tones_of_unknown_quality_falls_back_to_root():
    assert chord_tones(Chord(5, "weird(99)", None)) == (5,)


def test_chord_tones_of_no_chord_is_empty():
    assert chord_tones(NO_CHORD) == ()


def test_segment_duration():
    seg = ChordSegment(1.5, 4.0, Chord(0, "maj", None))
    assert seg.duration == pytest.approx(2.5)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_chords.py -v`
Expected: FAIL — cannot import `weddingsong.theory.chords`

- [ ] **Step 3: Write `src/weddingsong/theory/chords.py`**

```python
"""Chords as pitch classes plus a quality string.

Storing a chord as integers is what makes transposition arithmetic. The
spelling of a root - F# or Gb - is decided only when formatting, against a
key. An unrecognised quality is always passed through verbatim: the upstream
model's vocabulary can grow without breaking this module.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .notes import NATURAL_PC, Key, spell_pc

# Scale degrees used in JAMS inversion notation, in semitones above the root.
DEGREE_SEMITONES = {
    "1": 0, "b2": 1, "2": 2, "#2": 3, "b3": 3, "3": 4, "4": 5, "#4": 6,
    "b5": 6, "5": 7, "#5": 8, "b6": 8, "6": 9, "b7": 10, "7": 11,
    "b9": 1, "9": 2, "#9": 3, "11": 5, "#11": 6, "13": 9,
}

# Intervals above the root for the qualities we know. Anything absent falls
# back to the root alone rather than guessing.
QUALITY_INTERVALS: dict[str, tuple[int, ...]] = {
    "maj": (0, 4, 7), "min": (0, 3, 7), "dim": (0, 3, 6), "aug": (0, 4, 8),
    "maj7": (0, 4, 7, 11), "min7": (0, 3, 7, 10), "7": (0, 4, 7, 10),
    "dim7": (0, 3, 6, 9), "hdim7": (0, 3, 6, 10), "minmaj7": (0, 3, 7, 11),
    "maj6": (0, 4, 7, 9), "min6": (0, 3, 7, 9), "6": (0, 4, 7, 9),
    "9": (0, 4, 7, 10, 2), "maj9": (0, 4, 7, 11, 2), "min9": (0, 3, 7, 10, 2),
    "sus2": (0, 2, 7), "sus4": (0, 5, 7),
}

# How a quality is written on a chart. Unlisted qualities are appended as-is.
QUALITY_DISPLAY = {
    "maj": "", "min": "m", "dim": "dim", "aug": "aug",
    "maj7": "maj7", "min7": "m7", "7": "7", "dim7": "dim7",
    "hdim7": "m7b5", "minmaj7": "mMaj7", "maj6": "6", "min6": "m6",
    "6": "6", "9": "9", "maj9": "maj9", "min9": "m9",
    "sus2": "sus2", "sus4": "sus4",
}

_NOTE_RE = re.compile(r"^([A-G])([#b]*)$")


def _note_to_pc(note: str) -> int | None:
    m = _NOTE_RE.match(note)
    if not m:
        return None
    letter, accidentals = m.group(1), m.group(2)
    offset = accidentals.count("#") - accidentals.count("b")
    return (NATURAL_PC[letter] + offset) % 12


@dataclass(frozen=True)
class Chord:
    root_pc: int | None
    quality: str
    bass_pc: int | None = None

    @property
    def is_no_chord(self) -> bool:
        return self.root_pc is None


NO_CHORD = Chord(None, "", None)


@dataclass(frozen=True)
class ChordSegment:
    start_s: float
    end_s: float
    chord: Chord

    @property
    def duration(self) -> float:
        return self.end_s - self.start_s


def parse_jams(label: str) -> Chord:
    """Parse a JAMS chord label. Handles 'C', 'C:maj', 'C:maj/3' and 'C:maj/E'."""
    label = label.strip()
    if not label or label in ("N", "X"):
        return NO_CHORD

    head, _, bass_part = label.partition("/")
    root_part, _, quality = head.partition(":")
    root_pc = _note_to_pc(root_part)
    if root_pc is None:
        return NO_CHORD
    quality = quality or "maj"

    bass_pc = None
    if bass_part:
        if bass_part in DEGREE_SEMITONES:
            bass_pc = (root_pc + DEGREE_SEMITONES[bass_part]) % 12
        else:
            bass_pc = _note_to_pc(bass_part)
    if bass_pc == root_pc:
        bass_pc = None

    return Chord(root_pc, quality, bass_pc)


def format_chord(chord: Chord, key: Key) -> str:
    """Render a chord for a chart, spelled in `key`."""
    if chord.is_no_chord:
        return "N.C."
    root = spell_pc(chord.root_pc, key)
    suffix = QUALITY_DISPLAY.get(chord.quality, chord.quality)
    text = f"{root}{suffix}"
    if chord.bass_pc is not None:
        text += f"/{spell_pc(chord.bass_pc, key)}"
    return text


def chord_tones(chord: Chord) -> tuple[int, ...]:
    """Absolute pitch classes sounded by a chord, for key estimation."""
    if chord.is_no_chord:
        return ()
    intervals = QUALITY_INTERVALS.get(chord.quality, (0,))
    return tuple((chord.root_pc + i) % 12 for i in intervals)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_chords.py -v`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/theory/chords.py tests/test_chords.py
git commit -m "feat(theory): Chord type, JAMS parsing and key-aware display"
```

---

### Task 5: `theory/transpose.py` — the correctness-critical unit

This implements spec §6. The acceptance table is the test.

**Files:**
- Create: `src/weddingsong/theory/transpose.py`, `tests/test_transpose.py`

**Interfaces:**
- Consumes: `Chord`, `ChordSegment`, `format_chord` (Task 4); `Key`, `key_for_shift`, `semitones_between` (Task 3).
- Produces:
  - `transpose_chord(chord: Chord, semitones: int) -> Chord`
  - `transpose_segments(segments: list[ChordSegment], semitones: int) -> list[ChordSegment]`
  - `transposed_chart(segments, source_key, *, target_key=None, semitones=None) -> Chart`
  - `Chart(target_key: Key, semitones: int, entries: list[ChartEntry])`
  - `ChartEntry(start_s: float, end_s: float, label: str)`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_transpose.py
import pytest

from weddingsong.theory.chords import Chord, ChordSegment, NO_CHORD, parse_jams, format_chord
from weddingsong.theory.notes import Key, parse_key
from weddingsong.theory.transpose import (
    transpose_chord, transpose_segments, transposed_chart,
)

# Spec §6 acceptance table. Each row: source key, shift, expected target key,
# and the chord mappings that must hold exactly.
ACCEPTANCE = [
    ("C major", +2, "D major",  [("C", "D"), ("A:min", "Bm"), ("F", "G"), ("G", "A"), ("E:min", "F#m")]),
    ("C major", -1, "B major",  [("C", "B"), ("F", "E"), ("G", "F#"), ("A:min", "G#m")]),
    ("A major", +1, "Bb major", [("A", "Bb"), ("D", "Eb"), ("E", "F"), ("F#:min", "Gm")]),
    ("Eb major", +1, "E major", [("Eb", "E"), ("Ab", "A"), ("Bb", "B"), ("C:min", "C#m")]),
    ("G major", +3, "Bb major", [("G", "Bb"), ("C", "Eb"), ("D", "F"), ("E:min", "Gm")]),
    ("A minor", +3, "C minor",  [("A:min", "Cm"), ("F", "Ab"), ("G", "Bb"), ("D:min", "Fm")]),
    ("C major", +2, "D major",  [("C:maj/3", "D/F#")]),
    ("Bb major", -2, "Ab major", [("Bb:maj/3", "Ab/C")]),
    ("C major", 0, "C major",   [("C", "C"), ("A:min", "Am"), ("F", "F"), ("G", "G")]),
    ("F major", +6, "B major",  [("F", "B"), ("Bb", "E"), ("C", "F#"), ("D:min", "G#m")]),
]


@pytest.mark.parametrize("src,semis,target,mappings", ACCEPTANCE)
def test_acceptance_table(src, semis, target, mappings):
    source_key = parse_key(src)
    segments = [ChordSegment(i * 2.0, i * 2.0 + 2.0, parse_jams(label))
                for i, (label, _) in enumerate(mappings)]
    chart = transposed_chart(segments, source_key, semitones=semis)
    assert chart.target_key == parse_key(target)
    assert [e.label for e in chart.entries] == [want for _, want in mappings]


def test_quality_is_never_changed():
    for quality in ("maj", "min", "7", "maj7", "min7", "dim", "aug", "sus4", "hdim7", "weird(99)"):
        out = transpose_chord(Chord(0, quality, None), 5)
        assert out.quality == quality


def test_round_trip_is_identity_for_every_root_and_quality():
    for root in range(12):
        for quality in ("maj", "min", "7", "maj7", "min7", "dim", "aug", "sus2", "sus4"):
            original = Chord(root, quality, None)
            for n in range(-6, 7):
                assert transpose_chord(transpose_chord(original, n), -n) == original


def test_transposing_by_an_octave_is_identity():
    for root in range(12):
        c = Chord(root, "maj", 4)
        assert transpose_chord(c, 12) == c


def test_no_chord_is_never_transposed():
    assert transpose_chord(NO_CHORD, 5) == NO_CHORD


def test_slash_bass_moves_with_the_root():
    assert transpose_chord(Chord(0, "maj", 4), 2) == Chord(2, "maj", 6)


def test_timings_are_preserved():
    segments = [ChordSegment(0.0, 1.5, parse_jams("C")), ChordSegment(1.5, 4.25, parse_jams("G"))]
    out = transpose_segments(segments, 2)
    assert [(s.start_s, s.end_s) for s in out] == [(0.0, 1.5), (1.5, 4.25)]


def test_target_key_argument_wins_over_semitones():
    segments = [ChordSegment(0.0, 2.0, parse_jams("C"))]
    chart = transposed_chart(segments, parse_key("C major"),
                             target_key=parse_key("D major"), semitones=7)
    assert chart.semitones == 2
    assert chart.entries[0].label == "D"


def test_enharmonic_target_is_a_no_op():
    # Review Focus #4: overriding C# with Db must not shift anything.
    segments = [ChordSegment(0.0, 2.0, parse_jams("C#")), ChordSegment(2.0, 4.0, parse_jams("F#"))]
    chart = transposed_chart(segments, parse_key("C# major"), target_key=parse_key("Db major"))
    assert chart.semitones == 0
    assert [e.label for e in chart.entries] == ["Db", "Gb"]


def test_neither_argument_means_the_original_key():
    segments = [ChordSegment(0.0, 2.0, parse_jams("C"))]
    chart = transposed_chart(segments, parse_key("C major"))
    assert chart.semitones == 0
    assert chart.target_key == parse_key("C major")
    assert chart.entries[0].label == "C"


def test_chart_transposition_is_not_limited_to_six_semitones():
    # Only *audio* is capped at +/-6; a chart may go anywhere.
    segments = [ChordSegment(0.0, 2.0, parse_jams("C"))]
    chart = transposed_chart(segments, parse_key("C major"), semitones=11)
    assert chart.entries[0].label == "B"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_transpose.py -v`
Expected: FAIL — cannot import `weddingsong.theory.transpose`

- [ ] **Step 3: Write `src/weddingsong/theory/transpose.py`**

```python
"""Transposition: spec §6.

Two moves, kept apart on purpose. Moving a chord is arithmetic on pitch
classes. Choosing how the result is *written* is a separate step, done
against the target key - which is the only way F# and Gb come out right.
"""
from __future__ import annotations

from dataclasses import dataclass

from .chords import Chord, ChordSegment, format_chord
from .notes import Key, key_for_shift, semitones_between


@dataclass(frozen=True)
class ChartEntry:
    start_s: float
    end_s: float
    label: str


@dataclass(frozen=True)
class Chart:
    target_key: Key
    semitones: int
    entries: list[ChartEntry]


def transpose_chord(chord: Chord, semitones: int) -> Chord:
    """Move a chord by `semitones`. Quality is untouched; so is no-chord."""
    if chord.is_no_chord:
        return chord
    bass = None if chord.bass_pc is None else (chord.bass_pc + semitones) % 12
    return Chord((chord.root_pc + semitones) % 12, chord.quality, bass)


def transpose_segments(segments: list[ChordSegment], semitones: int) -> list[ChordSegment]:
    """Transpose every segment, leaving timings alone."""
    return [
        ChordSegment(s.start_s, s.end_s, transpose_chord(s.chord, semitones))
        for s in segments
    ]


def transposed_chart(
    segments: list[ChordSegment],
    source_key: Key,
    *,
    target_key: Key | None = None,
    semitones: int | None = None,
) -> Chart:
    """Build a rendered chart.

    `target_key` wins over `semitones` when both are given (spec §6 rule 6).
    Neither means the original key.
    """
    if target_key is not None:
        shift = semitones_between(source_key, target_key)
        resolved_key = target_key
    elif semitones is not None:
        shift = semitones
        resolved_key = key_for_shift(source_key, semitones)
    else:
        shift, resolved_key = 0, source_key

    moved = transpose_segments(segments, shift)
    entries = [
        ChartEntry(s.start_s, s.end_s, format_chord(s.chord, resolved_key))
        for s in moved
    ]
    return Chart(resolved_key, shift, entries)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_transpose.py -v`
Expected: all passed, including all 10 acceptance rows

- [ ] **Step 5: Run the whole theory suite together**

Run: `.venv/bin/pytest tests/test_notes.py tests/test_chords.py tests/test_transpose.py -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/theory/transpose.py tests/test_transpose.py
git commit -m "feat(theory): key-signature-aware transposition with spec acceptance table"
```

---

### Task 6: `keyfinder.py` — estimate the key from the chords

**Files:**
- Create: `src/weddingsong/keyfinder.py`, `tests/test_keyfinder.py`

**Interfaces:**
- Consumes: `ChordSegment`, `chord_tones` (Task 4); `Key` (Task 3).
- Produces: `estimate_key(segments: list[ChordSegment]) -> KeyEstimate`, and `KeyEstimate(key: Key | None, confidence: float)`. `key` is `None` when there is no harmony to judge.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_keyfinder.py
import pytest

from weddingsong.keyfinder import estimate_key
from weddingsong.theory.chords import NO_CHORD, ChordSegment, parse_jams
from weddingsong.theory.notes import Key, parse_key


def segments_from(labels, seconds=2.0):
    return [ChordSegment(i * seconds, (i + 1) * seconds, parse_jams(l))
            for i, l in enumerate(labels)]


# I-V-vi-IV in every major key: the most common progression in popular music.
MAJOR_PROGRESSIONS = {
    "C major": ["C", "G", "A:min", "F"],
    "G major": ["G", "D", "E:min", "C"],
    "D major": ["D", "A", "B:min", "G"],
    "A major": ["A", "E", "F#:min", "D"],
    "E major": ["E", "B", "C#:min", "A"],
    "F major": ["F", "C", "D:min", "Bb"],
    "Bb major": ["Bb", "F", "G:min", "Eb"],
    "Eb major": ["Eb", "Bb", "C:min", "Ab"],
}


@pytest.mark.parametrize("key_text,labels", MAJOR_PROGRESSIONS.items())
def test_finds_major_keys_from_one_four_five_six(key_text, labels):
    est = estimate_key(segments_from(labels * 4))
    assert est.key == parse_key(key_text)
    assert est.confidence > 0.0


MINOR_PROGRESSIONS = {
    "A minor": ["A:min", "D:min", "E:min", "A:min"],
    "E minor": ["E:min", "A:min", "B:min", "E:min"],
    "D minor": ["D:min", "G:min", "A:min", "D:min"],
    "C minor": ["C:min", "F:min", "G:min", "C:min"],
}


@pytest.mark.parametrize("key_text,labels", MINOR_PROGRESSIONS.items())
def test_finds_minor_keys(key_text, labels):
    est = estimate_key(segments_from(labels * 4))
    assert est.key == parse_key(key_text)


def test_longer_chords_count_for_more():
    # F is held 10x longer than the rest; the key should be F, not C.
    segs = [
        ChordSegment(0.0, 20.0, parse_jams("F")),
        ChordSegment(20.0, 22.0, parse_jams("C")),
        ChordSegment(22.0, 24.0, parse_jams("Bb")),
    ]
    assert estimate_key(segs).key == parse_key("F major")


def test_no_chord_segments_are_ignored():
    labels = ["N", "C", "N", "G", "N", "A:min", "N", "F"]
    assert estimate_key(segments_from(labels * 4)).key == parse_key("C major")


def test_all_silence_yields_no_key_and_zero_confidence():
    # Review Focus #2: no harmony must not divide by zero or assert a key.
    segs = [ChordSegment(i * 2.0, (i + 1) * 2.0, NO_CHORD) for i in range(10)]
    est = estimate_key(segs)
    assert est.key is None
    assert est.confidence == 0.0


def test_empty_input_yields_no_key():
    est = estimate_key([])
    assert est.key is None
    assert est.confidence == 0.0


def test_zero_duration_segments_do_not_crash():
    segs = [ChordSegment(1.0, 1.0, parse_jams("C")), ChordSegment(1.0, 1.0, parse_jams("G"))]
    est = estimate_key(segs)
    assert est.confidence == 0.0


def test_confidence_is_between_zero_and_one():
    est = estimate_key(segments_from(["C", "G", "A:min", "F"] * 4))
    assert 0.0 <= est.confidence <= 1.0


def test_ambiguous_input_scores_lower_than_clear_input():
    clear = estimate_key(segments_from(["C", "G", "A:min", "F"] * 4))
    chromatic = estimate_key(segments_from(
        ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]))
    assert chromatic.confidence < clear.confidence
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_keyfinder.py -v`
Expected: FAIL — cannot import `weddingsong.keyfinder`

- [ ] **Step 3: Write `src/weddingsong/keyfinder.py`**

```python
"""Estimate a song's key from its chords.

Working from recognised chords rather than raw chroma: the harmony is
already known, so the profile is cleaner than anything read off a
spectrogram. Each chord contributes all of its tones, weighted by how long
it is held. The result is correlated against the 24 Krumhansl-Schmuckler
key profiles, with the final and first chords breaking ties - both are
strong tonic cues in popular music.
"""
from __future__ import annotations

from dataclasses import dataclass

from .theory.chords import ChordSegment, chord_tones
from .theory.notes import MAJOR_SIGNATURES, MINOR_SIGNATURES, Key

# Krumhansl-Schmuckler key profiles, rooted at pitch class 0.
MAJOR_PROFILE = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)

TIE_BREAK_BONUS = 0.03


@dataclass(frozen=True)
class KeyEstimate:
    key: Key | None
    confidence: float


def _pitch_class_profile(segments: list[ChordSegment]) -> list[float]:
    weights = [0.0] * 12
    for seg in segments:
        duration = seg.duration
        if duration <= 0:
            continue
        for pc in chord_tones(seg.chord):
            weights[pc] += duration
    return weights


def _correlation(observed: list[float], profile: tuple[float, ...], rotation: int) -> float:
    rotated = [profile[(i - rotation) % 12] for i in range(12)]
    mean_o = sum(observed) / 12
    mean_r = sum(rotated) / 12
    do = [v - mean_o for v in observed]
    dr = [v - mean_r for v in rotated]
    numerator = sum(a * b for a, b in zip(do, dr))
    denominator = (sum(a * a for a in do) * sum(b * b for b in dr)) ** 0.5
    return numerator / denominator if denominator else 0.0


def _candidate_keys() -> list[Key]:
    return (
        [Key(t, "major") for t in MAJOR_SIGNATURES if abs(MAJOR_SIGNATURES[t]) <= 6]
        + [Key(t, "minor") for t in MINOR_SIGNATURES if abs(MINOR_SIGNATURES[t]) <= 6]
    )


def estimate_key(segments: list[ChordSegment]) -> KeyEstimate:
    """Best key for these chords, with a 0..1 confidence.

    Returns `KeyEstimate(None, 0.0)` when there is no harmony to judge -
    silence, spoken word, or an unpitched loop.
    """
    profile = _pitch_class_profile(segments)
    if sum(profile) <= 0:
        return KeyEstimate(None, 0.0)

    sounding = [s for s in segments if not s.chord.is_no_chord and s.duration > 0]
    first_pc = sounding[0].chord.root_pc if sounding else None
    last_pc = sounding[-1].chord.root_pc if sounding else None

    scored: list[tuple[float, Key]] = []
    for key in _candidate_keys():
        reference = MAJOR_PROFILE if key.mode == "major" else MINOR_PROFILE
        score = _correlation(profile, reference, key.tonic_pc)
        if last_pc is not None and key.tonic_pc == last_pc:
            score += TIE_BREAK_BONUS
        if first_pc is not None and key.tonic_pc == first_pc:
            score += TIE_BREAK_BONUS / 2
        scored.append((score, key))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_key = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0

    # Confidence blends absolute fit with the margin over the next candidate:
    # a song that fits one key well and no other is the confident case.
    fit = max(0.0, min(1.0, best_score))
    margin = max(0.0, min(1.0, (best_score - runner_up) * 4))
    confidence = round(max(0.0, min(1.0, 0.6 * fit + 0.4 * margin)), 3)
    return KeyEstimate(best_key, confidence)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_keyfinder.py -v`
Expected: all passed

If a major-key row fails, print the top three candidates for that progression and check whether `TIE_BREAK_BONUS` is swamping the correlation; it is deliberately small (0.03) so it only separates near-ties.

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/keyfinder.py tests/test_keyfinder.py
git commit -m "feat: estimate key from detected chords with confidence"
```

---

## Phase 3 — I/O edges

### Task 7: `db.py` — schema and queries

**Files:**
- Create: `src/weddingsong/db.py`, `tests/test_db.py`

**Interfaces:**
- Consumes: `Chord`, `ChordSegment` (Task 4); `Key` (Task 3).
- Produces: `connect(path) -> sqlite3.Connection`, `init_schema(conn)`, `create_song(conn, title, source_kind, source_ref) -> int`, `set_song_analysis(conn, song_id, *, original_path, analysis_path, duration_s)`, `set_song_status(conn, song_id, status)`, `save_chords(conn, song_id, segments)`, `load_chords(conn, song_id) -> list[ChordSegment]`, `set_detected_key(conn, song_id, key, confidence)`, `set_key_override(conn, song_id, key)`, `effective_key(conn, song_id) -> Key | None`, `get_song(conn, song_id) -> sqlite3.Row | None`, `list_songs(conn) -> list[sqlite3.Row]`, `delete_song(conn, song_id)`, `create_job(conn, song_id) -> str`, `update_job(conn, job_id, **fields)`, `get_job(conn, job_id) -> sqlite3.Row | None`, `pending_job_count(conn) -> int`, `reconcile_orphaned_jobs(conn) -> int`, `cache_render(conn, song_id, semitones, path)`, `find_render(conn, song_id, semitones) -> str | None`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_db.py
import pytest

from weddingsong import db
from weddingsong.theory.chords import ChordSegment, parse_jams
from weddingsong.theory.notes import parse_key


@pytest.fixture()
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    db.init_schema(c)
    yield c
    c.close()


def test_create_and_get_song(conn):
    song_id = db.create_song(conn, "Test Song", "upload", "test.mp3")
    row = db.get_song(conn, song_id)
    assert row["title"] == "Test Song"
    assert row["status"] == "pending"


def test_chords_round_trip_including_slash_and_no_chord(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    segments = [
        ChordSegment(0.0, 2.0, parse_jams("C:maj")),
        ChordSegment(2.0, 4.5, parse_jams("C:maj/3")),
        ChordSegment(4.5, 5.0, parse_jams("N")),
        ChordSegment(5.0, 7.0, parse_jams("A:min7")),
    ]
    db.save_chords(conn, song_id, segments)
    assert db.load_chords(conn, song_id) == segments


def test_saving_chords_twice_replaces_rather_than_appends(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("C"))])
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("G"))])
    assert db.load_chords(conn, song_id) == [ChordSegment(0.0, 1.0, parse_jams("G"))]


def test_key_override_beats_detected_key(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.set_detected_key(conn, song_id, parse_key("C major"), 0.8)
    assert db.effective_key(conn, song_id) == parse_key("C major")
    db.set_key_override(conn, song_id, parse_key("A minor"))
    assert db.effective_key(conn, song_id) == parse_key("A minor")


def test_effective_key_is_none_when_nothing_is_set(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    assert db.effective_key(conn, song_id) is None


def test_job_lifecycle(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    job_id = db.create_job(conn, song_id)
    assert db.get_job(conn, job_id)["status"] == "pending"
    db.update_job(conn, job_id, status="running", stage="finding chords", progress=0.5)
    row = db.get_job(conn, job_id)
    assert (row["status"], row["stage"], row["progress"]) == ("running", "finding chords", 0.5)


def test_pending_job_count_counts_pending_and_running(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    a = db.create_job(conn, song_id)
    db.create_job(conn, song_id)
    assert db.pending_job_count(conn) == 2
    db.update_job(conn, a, status="done")
    assert db.pending_job_count(conn) == 1


def test_reconcile_orphaned_jobs_fails_rows_left_running(conn):
    # Review Focus #5: a kill mid-analysis must not leave a job running forever.
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    job_id = db.create_job(conn, song_id)
    db.update_job(conn, job_id, status="running", stage="finding chords")
    assert db.reconcile_orphaned_jobs(conn) == 1
    row = db.get_job(conn, job_id)
    assert row["status"] == "failed"
    assert "interrupted" in row["error"].lower()
    assert db.pending_job_count(conn) == 0


def test_render_cache(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    assert db.find_render(conn, song_id, 2) is None
    db.cache_render(conn, song_id, 2, "/tmp/x.mp3")
    assert db.find_render(conn, song_id, 2) == "/tmp/x.mp3"
    assert db.find_render(conn, song_id, 3) is None


def test_render_cache_is_idempotent(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.cache_render(conn, song_id, 2, "/a.mp3")
    db.cache_render(conn, song_id, 2, "/b.mp3")
    assert db.find_render(conn, song_id, 2) == "/b.mp3"


def test_delete_song_removes_chords_jobs_and_renders(conn):
    song_id = db.create_song(conn, "S", "upload", "s.mp3")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 1.0, parse_jams("C"))])
    db.create_job(conn, song_id)
    db.cache_render(conn, song_id, 2, "/a.mp3")
    db.delete_song(conn, song_id)
    assert db.get_song(conn, song_id) is None
    assert db.load_chords(conn, song_id) == []
    assert db.find_render(conn, song_id, 2) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_db.py -v`
Expected: FAIL — cannot import `weddingsong.db`

- [ ] **Step 3: Write `src/weddingsong/db.py`**

```python
"""SQLite persistence.

Chords are stored as pitch-class integers plus a quality string, never as
display text - that is what lets transposition stay arithmetic. `label_raw`
is kept alongside purely so a questionable chart can be traced back to what
the model actually said.
"""
from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

from .theory.chords import Chord, ChordSegment
from .theory.notes import Key, format_key, parse_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS songs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT    NOT NULL,
    source_kind     TEXT    NOT NULL,
    source_ref      TEXT,
    original_path   TEXT,
    analysis_path   TEXT,
    duration_s      REAL,
    detected_key    TEXT,
    key_confidence  REAL,
    key_override    TEXT,
    status          TEXT    NOT NULL DEFAULT 'pending',
    created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chords (
    song_id   INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    idx       INTEGER NOT NULL,
    start_s   REAL    NOT NULL,
    end_s     REAL    NOT NULL,
    root_pc   INTEGER,
    bass_pc   INTEGER,
    quality   TEXT    NOT NULL,
    label_raw TEXT,
    PRIMARY KEY (song_id, idx)
);

CREATE TABLE IF NOT EXISTS renders (
    song_id    INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    semitones  INTEGER NOT NULL,
    path       TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (song_id, semitones)
);

CREATE TABLE IF NOT EXISTS jobs (
    id         TEXT    PRIMARY KEY,
    song_id    INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    stage      TEXT    NOT NULL DEFAULT 'queued',
    status     TEXT    NOT NULL DEFAULT 'pending',
    progress   REAL    NOT NULL DEFAULT 0.0,
    error      TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""

ACTIVE_STATUSES = ("pending", "running")


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


# --- songs ---------------------------------------------------------------

def create_song(conn: sqlite3.Connection, title: str, source_kind: str,
                source_ref: str | None) -> int:
    cur = conn.execute(
        "INSERT INTO songs (title, source_kind, source_ref) VALUES (?, ?, ?)",
        (title, source_kind, source_ref),
    )
    conn.commit()
    return int(cur.lastrowid)


def set_song_analysis(conn: sqlite3.Connection, song_id: int, *, original_path: str,
                      analysis_path: str, duration_s: float) -> None:
    conn.execute(
        "UPDATE songs SET original_path = ?, analysis_path = ?, duration_s = ? WHERE id = ?",
        (original_path, analysis_path, duration_s, song_id),
    )
    conn.commit()


def set_song_status(conn: sqlite3.Connection, song_id: int, status: str) -> None:
    conn.execute("UPDATE songs SET status = ? WHERE id = ?", (status, song_id))
    conn.commit()


def get_song(conn: sqlite3.Connection, song_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM songs WHERE id = ?", (song_id,)).fetchone()


def list_songs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM songs ORDER BY created_at DESC").fetchall()


def delete_song(conn: sqlite3.Connection, song_id: int) -> None:
    conn.execute("DELETE FROM songs WHERE id = ?", (song_id,))
    conn.commit()


# --- keys ----------------------------------------------------------------

def set_detected_key(conn: sqlite3.Connection, song_id: int, key: Key | None,
                     confidence: float) -> None:
    conn.execute(
        "UPDATE songs SET detected_key = ?, key_confidence = ? WHERE id = ?",
        (format_key(key) if key else None, confidence, song_id),
    )
    conn.commit()


def set_key_override(conn: sqlite3.Connection, song_id: int, key: Key | None) -> None:
    conn.execute(
        "UPDATE songs SET key_override = ? WHERE id = ?",
        (format_key(key) if key else None, song_id),
    )
    conn.commit()


def effective_key(conn: sqlite3.Connection, song_id: int) -> Key | None:
    row = get_song(conn, song_id)
    if row is None:
        return None
    text = row["key_override"] or row["detected_key"]
    return parse_key(text) if text else None


# --- chords --------------------------------------------------------------

def save_chords(conn: sqlite3.Connection, song_id: int,
                segments: list[ChordSegment]) -> None:
    conn.execute("DELETE FROM chords WHERE song_id = ?", (song_id,))
    conn.executemany(
        "INSERT INTO chords (song_id, idx, start_s, end_s, root_pc, bass_pc, quality, label_raw)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (song_id, i, s.start_s, s.end_s, s.chord.root_pc, s.chord.bass_pc,
             s.chord.quality, None)
            for i, s in enumerate(segments)
        ],
    )
    conn.commit()


def load_chords(conn: sqlite3.Connection, song_id: int) -> list[ChordSegment]:
    rows = conn.execute(
        "SELECT start_s, end_s, root_pc, bass_pc, quality FROM chords"
        " WHERE song_id = ? ORDER BY idx",
        (song_id,),
    ).fetchall()
    return [
        ChordSegment(r["start_s"], r["end_s"],
                     Chord(r["root_pc"], r["quality"], r["bass_pc"]))
        for r in rows
    ]


# --- renders -------------------------------------------------------------

def cache_render(conn: sqlite3.Connection, song_id: int, semitones: int, path: str) -> None:
    conn.execute(
        "INSERT INTO renders (song_id, semitones, path) VALUES (?, ?, ?)"
        " ON CONFLICT(song_id, semitones) DO UPDATE SET path = excluded.path",
        (song_id, semitones, path),
    )
    conn.commit()


def find_render(conn: sqlite3.Connection, song_id: int, semitones: int) -> str | None:
    row = conn.execute(
        "SELECT path FROM renders WHERE song_id = ? AND semitones = ?",
        (song_id, semitones),
    ).fetchone()
    return row["path"] if row else None


# --- jobs ----------------------------------------------------------------

def create_job(conn: sqlite3.Connection, song_id: int) -> str:
    job_id = uuid.uuid4().hex
    conn.execute("INSERT INTO jobs (id, song_id) VALUES (?, ?)", (job_id, song_id))
    conn.commit()
    return job_id


def update_job(conn: sqlite3.Connection, job_id: str, **fields) -> None:
    allowed = {"stage", "status", "progress", "error"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update job fields: {sorted(bad)}")
    assignments = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE jobs SET {assignments}, updated_at = datetime('now') WHERE id = ?",
        (*fields.values(), job_id),
    )
    conn.commit()


def get_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def pending_job_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM jobs WHERE status IN {ACTIVE_STATUSES}"
    ).fetchone()
    return int(row["n"])


def reconcile_orphaned_jobs(conn: sqlite3.Connection) -> int:
    """Fail jobs left mid-flight by a crash or an OOM kill.

    Without this a killed job stays 'running' forever, the queue never drains
    and the UI spins on a job nothing is working on.
    """
    cur = conn.execute(
        "UPDATE jobs SET status = 'failed',"
        " error = 'Interrupted: the service restarted while this job was running',"
        " updated_at = datetime('now')"
        " WHERE status IN ('pending', 'running')"
    )
    conn.commit()
    return cur.rowcount
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_db.py -v`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/db.py tests/test_db.py
git commit -m "feat: SQLite schema with normalised chord storage and job reconciliation"
```

---

### Task 8: `ingest.py` — file and URL in, normalised WAV out

**Files:**
- Create: `src/weddingsong/ingest.py`, `tests/test_ingest.py`

**Interfaces:**
- Consumes: `settings` (Task 2).
- Produces: `IngestResult(original_path: Path, analysis_path: Path, duration_s: float, title: str)`, `probe_duration(path) -> float`, `IngestError(Exception)` with `.status_code: int`, `ingest_upload(data: bytes, filename: str, dest_dir: Path) -> IngestResult`, `ingest_url(url: str, dest_dir: Path) -> IngestResult`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_ingest.py
import subprocess

import pytest

from weddingsong.ingest import (
    IngestError, ingest_upload, probe_duration, SUPPORTED_EXTENSIONS,
)


def make_wav(path, seconds=3.0):
    """A real audio file, made with ffmpeg so ffprobe will accept it."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         str(path)],
        check=True,
    )
    return path


def test_probe_duration_of_real_audio(tmp_path):
    wav = make_wav(tmp_path / "a.wav", 2.0)
    assert probe_duration(wav) == pytest.approx(2.0, abs=0.2)


def test_probe_rejects_a_file_that_is_not_audio(tmp_path):
    fake = tmp_path / "nope.mp3"
    fake.write_bytes(b"MZ\x90\x00this is not audio at all")
    with pytest.raises(IngestError) as exc:
        probe_duration(fake)
    assert exc.value.status_code == 415


def test_upload_produces_a_mono_44k_wav(tmp_path):
    source = make_wav(tmp_path / "in.wav", 2.0)
    result = ingest_upload(source.read_bytes(), "in.wav", tmp_path / "out")
    assert result.analysis_path.exists()
    assert result.analysis_path.suffix == ".wav"
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=channels,sample_rate",
         "-of", "csv=p=0", str(result.analysis_path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert probe == "1,44100"


def test_upload_keeps_the_original_file_too(tmp_path):
    source = make_wav(tmp_path / "in.wav", 1.0)
    result = ingest_upload(source.read_bytes(), "in.wav", tmp_path / "out")
    assert result.original_path.exists()
    assert result.original_path != result.analysis_path


def test_title_comes_from_the_filename(tmp_path):
    source = make_wav(tmp_path / "in.wav", 1.0)
    result = ingest_upload(source.read_bytes(), "Perfect - Ed Sheeran.mp3", tmp_path / "out")
    assert result.title == "Perfect - Ed Sheeran"


def test_upload_rejects_an_unsupported_extension(tmp_path):
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"whatever", "song.txt", tmp_path / "out")
    assert exc.value.status_code == 415
    assert ".txt" not in SUPPORTED_EXTENSIONS


def test_upload_rejects_a_file_over_the_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr("weddingsong.ingest.settings.max_upload_bytes", 1024)
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"x" * 2048, "big.mp3", tmp_path / "out")
    assert exc.value.status_code == 413


def test_upload_rejects_audio_longer_than_the_duration_cap(tmp_path, monkeypatch):
    # Review Focus #3: a duration bomb must be refused before analysis,
    # not after forty minutes of CPU.
    monkeypatch.setattr("weddingsong.ingest.settings.max_audio_seconds", 2)
    source = make_wav(tmp_path / "long.wav", 6.0)
    with pytest.raises(IngestError) as exc:
        ingest_upload(source.read_bytes(), "long.wav", tmp_path / "out")
    assert exc.value.status_code == 413
    assert "too long" in str(exc.value).lower()


def test_upload_rejects_empty_input(tmp_path):
    with pytest.raises(IngestError) as exc:
        ingest_upload(b"", "empty.mp3", tmp_path / "out")
    assert exc.value.status_code == 415
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_ingest.py -v`
Expected: FAIL — cannot import `weddingsong.ingest`

- [ ] **Step 3: Write `src/weddingsong/ingest.py`**

```python
"""Getting audio in.

Two rules here earn their keep. First, a file is audio because ffprobe says
so, never because of its extension or the MIME type the browser claimed.
Second, duration is checked before anything expensive runs - a three-hour
livestream URL should cost a second to refuse, not forty minutes of CPU.
"""
from __future__ import annotations

import json
import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import settings

SUPPORTED_EXTENSIONS = frozenset({".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac"})

ANALYSIS_SAMPLE_RATE = 44100
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ -]")


class IngestError(Exception):
    """Something about the input is wrong, with the HTTP status to report."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class IngestResult:
    original_path: Path
    analysis_path: Path
    duration_s: float
    title: str


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"{cmd[0]} timed out", 504) from exc
    except FileNotFoundError as exc:
        raise IngestError(f"{cmd[0]} is not installed", 500) from exc


def probe_duration(path: Path) -> float:
    """Duration in seconds. Raises IngestError(415) if this is not audio."""
    proc = _run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type:format=duration",
        "-of", "json", str(path),
    ], timeout=60)
    if proc.returncode != 0:
        raise IngestError("That file is not audio we can read.", 415)
    try:
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        if not streams or streams[0].get("codec_type") != "audio":
            raise IngestError("That file has no audio track.", 415)
        return float(data["format"]["duration"])
    except (KeyError, ValueError, IndexError) as exc:
        raise IngestError("That file is not audio we can read.", 415) from exc


def _check_duration(duration_s: float) -> None:
    if duration_s > settings.max_audio_seconds:
        limit = settings.max_audio_seconds // 60
        raise IngestError(
            f"That audio is too long ({duration_s / 60:.0f} min). The limit is {limit} min.",
            413,
        )


def _to_analysis_wav(source: Path, dest_dir: Path) -> Path:
    out = dest_dir / f"{source.stem}.analysis.wav"
    proc = _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source), "-ac", "1", "-ar", str(ANALYSIS_SAMPLE_RATE),
        "-vn", str(out),
    ])
    if proc.returncode != 0 or not out.exists():
        raise IngestError(f"Could not decode that audio: {proc.stderr.strip()[:200]}", 415)
    return out


def _safe_stem(name: str) -> str:
    return _SAFE_NAME.sub("_", Path(name).stem).strip() or "song"


def ingest_upload(data: bytes, filename: str, dest_dir: Path) -> IngestResult:
    if not data:
        raise IngestError("That file is empty.", 415)
    if len(data) > settings.max_upload_bytes:
        limit_mb = settings.max_upload_bytes // (1024 * 1024)
        raise IngestError(f"That file is larger than {limit_mb} MB.", 413)

    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise IngestError(f"{suffix or 'That file type'} is not supported. Try: {supported}", 415)

    dest_dir.mkdir(parents=True, exist_ok=True)
    original = dest_dir / f"{uuid.uuid4().hex}{suffix}"
    original.write_bytes(data)

    try:
        duration = probe_duration(original)
        _check_duration(duration)
        analysis = _to_analysis_wav(original, dest_dir)
    except IngestError:
        original.unlink(missing_ok=True)
        raise

    return IngestResult(original, analysis, duration, _safe_stem(filename))


def ingest_url(url: str, dest_dir: Path) -> IngestResult:
    """Fetch audio from a URL with yt-dlp.

    Duration is read from yt-dlp's metadata and checked *before* downloading,
    so a livestream costs one metadata request rather than a full fetch.
    """
    if not url.strip():
        raise IngestError("No URL given.", 400)
    dest_dir.mkdir(parents=True, exist_ok=True)

    meta_proc = _run(["yt-dlp", "--no-playlist", "--dump-single-json", "--", url], timeout=120)
    if meta_proc.returncode != 0:
        detail = (meta_proc.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise IngestError(f"Could not read that link: {detail[:200]}", 422)

    try:
        meta = json.loads(meta_proc.stdout)
    except ValueError as exc:
        raise IngestError("Could not read that link.", 422) from exc

    if meta.get("is_live"):
        raise IngestError("That is a live stream, which cannot be analysed.", 413)

    declared = meta.get("duration")
    if declared:
        _check_duration(float(declared))

    title = _safe_stem(meta.get("title") or "download")
    stem = dest_dir / uuid.uuid4().hex
    dl_proc = _run([
        "yt-dlp", "--no-playlist", "-f", "bestaudio/best",
        "-x", "--audio-format", "mp3",
        "-o", f"{stem}.%(ext)s", "--", url,
    ], timeout=600)
    if dl_proc.returncode != 0:
        detail = (dl_proc.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise IngestError(f"Download failed: {detail[:200]}", 422)

    downloaded = next(iter(sorted(dest_dir.glob(f"{stem.name}.*"))), None)
    if downloaded is None:
        raise IngestError("Download produced no audio file.", 422)

    try:
        duration = probe_duration(downloaded)
        _check_duration(duration)          # the real file, in case metadata lied
        analysis = _to_analysis_wav(downloaded, dest_dir)
    except IngestError:
        downloaded.unlink(missing_ok=True)
        raise

    return IngestResult(downloaded, analysis, duration, title)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_ingest.py -v`
Expected: all passed. These tests shell out to real ffmpeg/ffprobe, which are installed on this host.

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/ingest.py tests/test_ingest.py
git commit -m "feat: ingest uploads and URLs with ffprobe validation and duration caps"
```

---

### Task 9: `analyze.py` — the `lv-chordia` wrapper

**Files:**
- Create: `src/weddingsong/analyze.py`, `tests/test_analyze.py`

**Interfaces:**
- Consumes: `ChordSegment`, `parse_jams` (Task 4); `settings` (Task 2).
- Produces: `analyze_chords(wav_path: Path) -> list[ChordSegment]`, `AnalysisError(Exception)`, `_segments_from_raw(raw: list[dict]) -> list[ChordSegment]` (the pure part, tested without the model), `_run_recognition(wav_path) -> list[dict]`.

**Inference runs in a subprocess, not in-process.** Three reasons, and the first is a spec requirement:

1. Spec §10 demands a **600 s analysis timeout**. The worker is a thread, so `signal.alarm` is unavailable and a runaway `torch` call could not otherwise be interrupted. `subprocess.run(timeout=...)` can be.
2. Memory is bounded by a process that can be killed. If inference bloats, the child dies and the service survives — which is the whole point of `MemoryMax` not being a suicide pact.
3. The web process never imports `torch` at all, so the API server's resident set stays small instead of carrying a 2.5 GB framework to serve a chord chart.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_analyze.py
from pathlib import Path

import pytest

from weddingsong.analyze import AnalysisError, _segments_from_raw, analyze_chords
from weddingsong.theory.chords import Chord, parse_jams


def test_converts_raw_output_to_segments():
    raw = [
        {"start_time": 0.0, "end_time": 2.5, "chord": "C:maj"},
        {"start_time": 2.5, "end_time": 5.0, "chord": "A:min7"},
    ]
    segs = _segments_from_raw(raw)
    assert [(s.start_s, s.end_s) for s in segs] == [(0.0, 2.5), (2.5, 5.0)]
    assert segs[0].chord == Chord(0, "maj", None)
    assert segs[1].chord == Chord(9, "min7", None)


def test_keeps_no_chord_segments():
    raw = [{"start_time": 0.0, "end_time": 1.0, "chord": "N"}]
    segs = _segments_from_raw(raw)
    assert len(segs) == 1
    assert segs[0].chord.is_no_chord


def test_handles_slash_chords_in_either_notation():
    raw = [
        {"start_time": 0.0, "end_time": 1.0, "chord": "C:maj/3"},
        {"start_time": 1.0, "end_time": 2.0, "chord": "G:maj/B"},
    ]
    segs = _segments_from_raw(raw)
    assert segs[0].chord == Chord(0, "maj", 4)
    assert segs[1].chord == Chord(7, "maj", 11)


def test_drops_zero_and_negative_length_segments():
    raw = [
        {"start_time": 0.0, "end_time": 0.0, "chord": "C:maj"},
        {"start_time": 2.0, "end_time": 1.0, "chord": "D:maj"},
        {"start_time": 1.0, "end_time": 2.0, "chord": "G:maj"},
    ]
    segs = _segments_from_raw(raw)
    assert len(segs) == 1
    assert segs[0].chord == Chord(7, "maj", None)


def test_segments_come_back_in_time_order():
    raw = [
        {"start_time": 4.0, "end_time": 6.0, "chord": "G:maj"},
        {"start_time": 0.0, "end_time": 2.0, "chord": "C:maj"},
    ]
    assert [s.start_s for s in _segments_from_raw(raw)] == [0.0, 4.0]


def test_empty_output_is_an_error_not_an_empty_chart():
    with pytest.raises(AnalysisError):
        _segments_from_raw([])


def test_missing_file_raises(tmp_path):
    with pytest.raises(AnalysisError):
        analyze_chords(tmp_path / "nope.wav")


def test_inference_runs_out_of_process(tmp_path, monkeypatch):
    """The web process must never import torch to serve a chord chart."""
    import sys

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["timeout"] = kwargs.get("timeout")
        raise RuntimeError("stop here")

    monkeypatch.setattr("weddingsong.analyze.subprocess.run", fake_run)
    with pytest.raises(AnalysisError):
        analyze_chords(wav)
    assert captured["cmd"][0] == sys.executable
    assert "lv_chordia" in captured["cmd"][2]


def test_analysis_timeout_is_enforced_from_settings(tmp_path, monkeypatch):
    """Spec §10: analysis exceeding the timeout fails the job, not the service."""
    import subprocess as sp

    monkeypatch.setattr("weddingsong.analyze.settings.analysis_timeout_s", 7)
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise sp.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr("weddingsong.analyze.subprocess.run", fake_run)
    with pytest.raises(AnalysisError) as exc:
        analyze_chords(wav)
    assert seen["timeout"] == 7
    assert "too long" in str(exc.value).lower()


def test_subprocess_failure_is_reported_not_swallowed(tmp_path, monkeypatch):
    import subprocess as sp

    wav = tmp_path / "a.wav"
    wav.write_bytes(b"fake")
    monkeypatch.setattr(
        "weddingsong.analyze.subprocess.run",
        lambda cmd, **kw: sp.CompletedProcess(cmd, 1, "", "CUDA not available, boom"),
    )
    with pytest.raises(AnalysisError) as exc:
        analyze_chords(wav)
    assert "boom" in str(exc.value)


@pytest.mark.slow
def test_real_inference_on_a_synthetic_c_major_clip(tmp_path):
    """Real lv-chordia inference. Deselect with -m 'not slow'."""
    import subprocess
    wav = tmp_path / "c.wav"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i",
         "sine=frequency=261.63:duration=8,aevalsrc=0:d=0[s];"
         "sine=frequency=329.63:duration=8",
         "-filter_complex", "amix=inputs=2", str(wav)],
        check=True,
    )
    segs = analyze_chords(wav)
    assert segs, "inference returned no segments"
    assert all(s.end_s > s.start_s for s in segs)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_analyze.py -v -m "not slow"`
Expected: FAIL — cannot import `weddingsong.analyze`

- [ ] **Step 3: Write `src/weddingsong/analyze.py`**

```python
"""Chord recognition via lv-chordia.

Inference runs in a child process. That is what makes the spec's 600 s
timeout enforceable from a worker thread, keeps a bloated run from taking
the service down with it, and spares the web process from importing torch
at all. Everything shape-related lives in `_segments_from_raw`, which is
pure and needs no model.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .config import settings
from .theory.chords import ChordSegment, parse_jams

CHORD_DICT = "submission"   # ~170 chords: the vocabulary/accuracy sweet spot

# Run in the child: read audio, print JSON. Kept as source so there is no
# second entry point to keep in sync.
_RUNNER = (
    "import json,sys\n"
    "from lv_chordia.chord_recognition import chord_recognition\n"
    "json.dump(chord_recognition(audio_path=sys.argv[1], chord_dict_name=sys.argv[2]), sys.stdout)\n"
)


class AnalysisError(Exception):
    """Chord recognition could not produce a usable chart."""


def _segments_from_raw(raw: list[dict]) -> list[ChordSegment]:
    """Turn lv-chordia's JSON into ChordSegments.

    Zero- and negative-length segments are dropped: they carry no harmony and
    would divide by zero in the key finder.
    """
    if not raw:
        raise AnalysisError("Chord recognition returned nothing for this audio.")

    segments = [
        ChordSegment(float(item["start_time"]), float(item["end_time"]),
                     parse_jams(str(item["chord"])))
        for item in raw
    ]
    usable = sorted(
        (s for s in segments if s.end_s > s.start_s),
        key=lambda s: s.start_s,
    )
    if not usable:
        raise AnalysisError("Chord recognition returned no usable segments.")
    return usable


def _run_recognition(wav_path: Path) -> list[dict]:
    """Run the model in a child process, bounded by the configured timeout."""
    timeout = settings.analysis_timeout_s
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _RUNNER, str(wav_path), CHORD_DICT],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AnalysisError(
            f"Analysis took too long (over {timeout // 60} minutes) and was stopped."
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr.strip().splitlines() or ["no output"])[-1]
        raise AnalysisError(f"Chord recognition failed: {detail[:300]}")

    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise AnalysisError("Chord recognition produced unreadable output.") from exc


def analyze_chords(wav_path: Path) -> list[ChordSegment]:
    """Recognise chords in a WAV, as time-ordered segments."""
    wav_path = Path(wav_path)
    if not wav_path.exists():
        raise AnalysisError(f"No such audio file: {wav_path}")
    try:
        raw = _run_recognition(wav_path)
    except AnalysisError:
        raise
    except Exception as exc:  # the model surface is broad; report, never leak
        raise AnalysisError(f"Chord recognition failed: {exc}") from exc
    return _segments_from_raw(raw)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_analyze.py -v -m "not slow"`
Expected: all passed

- [ ] **Step 5: Run the slow test once to confirm real inference works**

Run: `.venv/bin/pytest tests/test_analyze.py -v -m slow`
Expected: PASS. This is the first time product code touches the model; if it fails, compare against the spike notes from Task 1.

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/analyze.py tests/test_analyze.py
git commit -m "feat: lv-chordia chord recognition wrapper"
```

---

### Task 10: `render.py` — pitch-shifted audio

**Files:**
- Create: `src/weddingsong/render.py`, `tests/test_render.py`

**Interfaces:**
- Consumes: `settings` (Task 2).
- Produces: `pitch_factor(semitones: int) -> float`, `build_ffmpeg_command(src, dest, semitones) -> list[str]`, `render_shifted(src: Path, dest_dir: Path, semitones: int) -> Path`, `RenderError(Exception)` with `.status_code`, `shift_quality_warning(semitones) -> str | None`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_render.py
import subprocess

import pytest

from weddingsong.render import (
    RenderError, build_ffmpeg_command, pitch_factor, render_shifted,
    shift_quality_warning,
)


def make_wav(path, seconds=2.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


def test_pitch_factor_is_an_equal_tempered_ratio():
    assert pitch_factor(0) == pytest.approx(1.0)
    assert pitch_factor(12) == pytest.approx(2.0)
    assert pitch_factor(-12) == pytest.approx(0.5)
    assert pitch_factor(2) == pytest.approx(1.122462, abs=1e-6)


def test_command_uses_rubberband_with_the_quality_settings_from_the_spec():
    cmd = build_ffmpeg_command("in.mp3", "out.mp3", 2)
    joined = " ".join(cmd)
    assert "rubberband" in joined
    assert "pitch=1.122462" in joined
    assert "pitchq=quality" in joined
    assert "formant=preserved" in joined
    assert "transients=crisp" in joined
    assert "tempo=" not in joined          # duration must not change


def test_command_rejects_shifts_outside_the_audio_range():
    for bad in (7, -7, 24):
        with pytest.raises(RenderError) as exc:
            build_ffmpeg_command("in.mp3", "out.mp3", bad)
        assert exc.value.status_code == 400


def test_quality_warning_only_at_the_extremes():
    assert shift_quality_warning(0) is None
    assert shift_quality_warning(4) is None
    assert shift_quality_warning(-4) is None
    assert shift_quality_warning(5) is not None
    assert shift_quality_warning(-6) is not None


def test_render_preserves_duration(tmp_path):
    src = make_wav(tmp_path / "in.wav", 2.0)
    out = render_shifted(src, tmp_path / "out", 3)
    assert out.exists()

    def duration(p):
        return float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(p)],
            capture_output=True, text=True, check=True,
        ).stdout.strip())

    assert duration(out) == pytest.approx(duration(src), abs=0.15)


def test_zero_shift_still_produces_a_playable_file(tmp_path):
    src = make_wav(tmp_path / "in.wav", 1.0)
    out = render_shifted(src, tmp_path / "out", 0)
    assert out.exists() and out.stat().st_size > 0


def test_render_names_the_file_by_its_shift(tmp_path):
    src = make_wav(tmp_path / "in.wav", 1.0)
    assert "+3" in render_shifted(src, tmp_path / "out", 3).name
    assert "-2" in render_shifted(src, tmp_path / "out", -2).name


def test_render_of_a_missing_file_raises(tmp_path):
    with pytest.raises(RenderError):
        render_shifted(tmp_path / "nope.wav", tmp_path / "out", 1)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_render.py -v`
Expected: FAIL — cannot import `weddingsong.render`

- [ ] **Step 3: Write `src/weddingsong/render.py`**

```python
"""Pitch-shifted audio, via ffmpeg's rubberband filter.

`tempo` is deliberately never set: the song must keep its original length so
the chord timestamps still line up with the audio. `formant=preserved` is
what stops a shifted vocal sounding like a chipmunk.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from .config import settings

WARN_FROM_SEMITONES = 5


class RenderError(Exception):
    def __init__(self, message: str, status_code: int = 500) -> None:
        super().__init__(message)
        self.status_code = status_code


def pitch_factor(semitones: int) -> float:
    """Equal-tempered frequency ratio for a semitone shift."""
    return 2 ** (semitones / 12)


def shift_quality_warning(semitones: int) -> str | None:
    """Warn near the edges of the range, where time-stretch artefacts show."""
    if abs(semitones) >= WARN_FROM_SEMITONES:
        return (
            f"{semitones:+d} semitones is a big shift - the audio may sound "
            "smeared. The chord chart is unaffected."
        )
    return None


def build_ffmpeg_command(src: Path | str, dest: Path | str, semitones: int) -> list[str]:
    limit = settings.max_semitones
    if abs(semitones) > limit:
        raise RenderError(
            f"Audio can only be shifted by up to {limit} semitones (asked for {semitones:+d}).",
            400,
        )
    filt = (
        f"rubberband=pitch={pitch_factor(semitones):.6f}"
        ":pitchq=quality:formant=preserved:transients=crisp"
    )
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src), "-filter:a", filt, "-vn", str(dest),
    ]


def render_shifted(src: Path, dest_dir: Path, semitones: int) -> Path:
    """Render `src` shifted by `semitones` into `dest_dir`. Returns the path."""
    src = Path(src)
    if not src.exists():
        raise RenderError(f"No such audio file: {src}", 404)

    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{src.stem}.{semitones:+d}.mp3"

    cmd = build_ffmpeg_command(src, dest, semitones)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired as exc:
        raise RenderError("Pitch shifting timed out.", 504) from exc
    except FileNotFoundError as exc:
        raise RenderError("ffmpeg is not installed.", 500) from exc

    if proc.returncode != 0 or not dest.exists():
        dest.unlink(missing_ok=True)
        raise RenderError(f"Pitch shifting failed: {proc.stderr.strip()[:200]}", 500)
    return dest
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_render.py -v`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/render.py tests/test_render.py
git commit -m "feat: rubberband pitch shifting with duration preserved"
```

---

## Phase 4 — Service

### Task 11: `jobs.py` — the single-slot worker

**Files:**
- Create: `src/weddingsong/jobs.py`, `tests/test_jobs.py`

**Interfaces:**
- Consumes: everything from Tasks 2, 4, 6, 7, 8, 9.
- Produces: `JobQueue(conn, settings)` with `.start()`, `.stop()`, `.submit_upload(data, filename) -> str`, `.submit_url(url) -> str`, `.queue_full -> bool`; and `QueueFullError(Exception)` with `.status_code = 429`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_jobs.py
import subprocess
import time

import pytest

from weddingsong import db
from weddingsong.config import Settings
from weddingsong.jobs import JobQueue, QueueFullError


def make_wav(path, seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


@pytest.fixture()
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    s = Settings()
    s.ensure_dirs()
    conn = db.connect(s.db_path)
    db.init_schema(conn)
    q = JobQueue(conn, s)
    yield q
    q.stop()
    conn.close()


def wait_for(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def test_submitting_an_upload_creates_a_pending_job(queue, tmp_path):
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    assert db.get_job(queue.conn, job_id)["status"] in ("pending", "running", "done")


def test_queue_refuses_work_past_the_cap(queue, tmp_path):
    # Review Focus: the queue cap is what protects the CPU on an open URL.
    queue.settings.max_queue = 2
    wav = make_wav(tmp_path / "a.wav")
    queue.submit_upload(wav.read_bytes(), "a.wav")
    queue.submit_upload(wav.read_bytes(), "b.wav")
    with pytest.raises(QueueFullError) as exc:
        queue.submit_upload(wav.read_bytes(), "c.wav")
    assert exc.value.status_code == 429


def test_a_bad_upload_fails_its_job_with_the_reason(queue):
    job_id = queue.submit_upload(b"not audio at all", "x.mp3")
    queue.start()
    assert wait_for(lambda: db.get_job(queue.conn, job_id)["status"] == "failed")
    assert db.get_job(queue.conn, job_id)["error"]


def test_an_unsupported_extension_is_rejected_at_submit_time(queue):
    from weddingsong.ingest import IngestError
    with pytest.raises(IngestError):
        queue.submit_upload(b"data", "song.txt")


def test_startup_reconciles_jobs_orphaned_by_a_restart(queue, tmp_path):
    # Review Focus #5: an OOM kill must not leave a job running forever.
    wav = make_wav(tmp_path / "a.wav")
    job_id = queue.submit_upload(wav.read_bytes(), "a.wav")
    db.update_job(queue.conn, job_id, status="running", stage="finding chords")

    second = JobQueue(queue.conn, queue.settings)
    second.start()
    second.stop()
    assert db.get_job(queue.conn, job_id)["status"] == "failed"


def test_stop_is_safe_when_never_started(queue):
    queue.stop()      # must not raise


@pytest.mark.slow
def test_full_pipeline_reaches_done_with_chords_and_a_key(queue, tmp_path):
    wav = make_wav(tmp_path / "song.wav", 8.0)
    job_id = queue.submit_upload(wav.read_bytes(), "song.wav")
    queue.start()
    assert wait_for(
        lambda: db.get_job(queue.conn, job_id)["status"] in ("done", "failed"),
        timeout=600,
    )
    job = db.get_job(queue.conn, job_id)
    assert job["status"] == "done", job["error"]
    assert db.load_chords(queue.conn, job["song_id"])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_jobs.py -v -m "not slow"`
Expected: FAIL — cannot import `weddingsong.jobs`

- [ ] **Step 3: Write `src/weddingsong/jobs.py`**

```python
"""A one-slot background worker.

Concurrency is deliberately 1. Chord recognition on this host is CPU-bound
and memory-hungry; two at once would just thrash and risk the memory cap.
Work is queued in SQLite rather than in memory so a restart can see what was
in flight and fail it honestly instead of leaving the UI spinning.
"""
from __future__ import annotations

import queue as queue_module
import sqlite3
import threading

from . import db
from .analyze import analyze_chords
from .config import Settings
from .ingest import ingest_upload, ingest_url
from .keyfinder import estimate_key


class QueueFullError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 429


class JobQueue:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self.conn = conn
        self.settings = settings
        self._work: queue_module.Queue = queue_module.Queue()
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._lock = threading.Lock()

    # --- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Reconcile anything a previous process left behind, then run."""
        orphaned = db.reconcile_orphaned_jobs(self.conn)
        if orphaned:
            # Drain queued work for jobs we just failed.
            while not self._work.empty():
                try:
                    self._work.get_nowait()
                except queue_module.Empty:
                    break
        if self._thread is not None:
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="weddingsong-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._work.put(None)
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # --- submission ------------------------------------------------------

    @property
    def queue_full(self) -> bool:
        return db.pending_job_count(self.conn) >= self.settings.max_queue

    def _guard_capacity(self) -> None:
        if self.queue_full:
            raise QueueFullError(
                f"{self.settings.max_queue} songs are already queued. Try again shortly."
            )

    def submit_upload(self, data: bytes, filename: str) -> str:
        """Validate and enqueue an upload. Raises IngestError on bad input."""
        with self._lock:
            self._guard_capacity()
            # Validate and write to disk now, so the caller gets a real error
            # rather than a job that fails a minute later.
            result = ingest_upload(data, filename, self.settings.upload_dir)
            song_id = db.create_song(self.conn, result.title, "upload", filename)
            db.set_song_analysis(
                self.conn, song_id,
                original_path=str(result.original_path),
                analysis_path=str(result.analysis_path),
                duration_s=result.duration_s,
            )
            job_id = db.create_job(self.conn, song_id)
        self._work.put(job_id)
        return job_id

    def submit_url(self, url: str) -> str:
        """Enqueue a URL. The fetch happens on the worker, since it is slow."""
        with self._lock:
            self._guard_capacity()
            song_id = db.create_song(self.conn, url[:120], "url", url)
            job_id = db.create_job(self.conn, song_id)
        self._work.put(job_id)
        return job_id

    # --- the worker ------------------------------------------------------

    def _run(self) -> None:
        while not self._stopping.is_set():
            job_id = self._work.get()
            if job_id is None:
                break
            try:
                self._process(job_id)
            except Exception as exc:                      # never kill the worker
                db.update_job(self.conn, job_id, status="failed", error=str(exc)[:500])
                job = db.get_job(self.conn, job_id)
                if job:
                    db.set_song_status(self.conn, job["song_id"], "failed")

    def _process(self, job_id: str) -> None:
        job = db.get_job(self.conn, job_id)
        if job is None or job["status"] == "failed":
            return
        song_id = job["song_id"]
        song = db.get_song(self.conn, song_id)
        if song is None:
            return

        db.update_job(self.conn, job_id, status="running", stage="preparing", progress=0.05)
        db.set_song_status(self.conn, song_id, "running")

        analysis_path = song["analysis_path"]
        if not analysis_path:
            db.update_job(self.conn, job_id, stage="fetching", progress=0.15)
            result = ingest_url(song["source_ref"], self.settings.upload_dir)
            db.set_song_analysis(
                self.conn, song_id,
                original_path=str(result.original_path),
                analysis_path=str(result.analysis_path),
                duration_s=result.duration_s,
            )
            self.conn.execute("UPDATE songs SET title = ? WHERE id = ?", (result.title, song_id))
            self.conn.commit()
            analysis_path = str(result.analysis_path)

        db.update_job(self.conn, job_id, stage="finding chords", progress=0.3)
        segments = analyze_chords(analysis_path)
        db.save_chords(self.conn, song_id, segments)

        db.update_job(self.conn, job_id, stage="estimating key", progress=0.9)
        estimate = estimate_key(segments)
        db.set_detected_key(self.conn, song_id, estimate.key, estimate.confidence)

        db.set_song_status(self.conn, song_id, "ready")
        db.update_job(self.conn, job_id, status="done", stage="done", progress=1.0)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_jobs.py -v -m "not slow"`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add src/weddingsong/jobs.py tests/test_jobs.py
git commit -m "feat: single-slot job worker with restart reconciliation"
```

---

### Task 12: `app.py` — the HTTP API

**Files:**
- Create: `src/weddingsong/app.py`, `tests/test_api.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `create_app(settings=None) -> FastAPI`, and module-level `app` for Uvicorn.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_api.py
import subprocess

import pytest
from fastapi.testclient import TestClient

from weddingsong import db
from weddingsong.app import create_app
from weddingsong.config import Settings
from weddingsong.theory.chords import ChordSegment, parse_jams
from weddingsong.theory.notes import parse_key


def make_wav(path, seconds=1.0):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)],
        check=True,
    )
    return path


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    app = create_app(Settings())
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def ready_song(client):
    """A song with chords and a detected key, without running the model."""
    conn = client.app.state.conn
    song_id = db.create_song(conn, "Test", "upload", "t.mp3")
    db.save_chords(conn, song_id, [
        ChordSegment(0.0, 2.0, parse_jams("C")),
        ChordSegment(2.0, 4.0, parse_jams("G")),
        ChordSegment(4.0, 6.0, parse_jams("A:min")),
        ChordSegment(6.0, 8.0, parse_jams("C:maj/3")),
    ])
    db.set_detected_key(conn, song_id, parse_key("C major"), 0.9)
    db.set_song_status(conn, song_id, "ready")
    return song_id


def test_index_serves_the_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_song_detail_returns_chords_in_the_original_key(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}")
    assert r.status_code == 200
    body = r.json()
    assert body["detected_key"] == "C major"
    assert [e["label"] for e in body["chart"]["entries"]] == ["C", "G", "Am", "C/E"]


def test_transposing_by_target_key(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"target_key": "D major"})
    assert r.status_code == 200
    body = r.json()
    assert body["target_key"] == "D major"
    assert body["semitones"] == 2
    assert [e["label"] for e in body["entries"]] == ["D", "A", "Bm", "D/F#"]


def test_transposing_by_semitones(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"semitones": 2})
    assert r.json()["target_key"] == "D major"


def test_target_key_wins_when_both_are_given(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords",
                   params={"target_key": "D major", "semitones": 7})
    assert r.json()["semitones"] == 2


def test_key_override_changes_the_source_of_every_transposition(client, ready_song):
    assert client.patch(f"/api/songs/{ready_song}",
                        json={"key_override": "A minor"}).status_code == 200
    r = client.get(f"/api/songs/{ready_song}")
    assert r.json()["effective_key"] == "A minor"


def test_a_bad_key_override_is_rejected(client, ready_song):
    r = client.patch(f"/api/songs/{ready_song}", json={"key_override": "H major"})
    assert r.status_code == 400


def test_chords_endpoint_warns_at_a_large_shift(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}/chords",
                      params={"semitones": 5}).json()["audio_warning"]
    assert client.get(f"/api/songs/{ready_song}/chords",
                      params={"semitones": 2}).json()["audio_warning"] is None


def test_chart_may_be_transposed_beyond_the_audio_limit(client, ready_song):
    r = client.get(f"/api/songs/{ready_song}/chords", params={"semitones": 11})
    assert r.status_code == 200
    assert r.json()["audio_available"] is False


def test_audio_rejects_a_shift_outside_the_range(client, ready_song):
    assert client.get(f"/api/songs/{ready_song}/audio", params={"semitones": 9}).status_code == 400


def test_unknown_song_is_a_404(client):
    assert client.get("/api/songs/99999").status_code == 404
    assert client.get("/api/songs/99999/chords").status_code == 404


def test_unknown_job_is_a_404(client):
    assert client.get("/api/jobs/deadbeef").status_code == 404


def test_upload_of_a_non_audio_file_is_415(client):
    r = client.post("/api/songs", files={"file": ("x.mp3", b"not audio", "audio/mpeg")})
    assert r.status_code == 415


def test_upload_of_an_unsupported_type_is_415(client):
    r = client.post("/api/songs", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 415


def test_oversized_upload_is_413(client, tmp_path):
    client.app.state.settings.max_upload_bytes = 512
    r = client.post("/api/songs", files={"file": ("big.mp3", b"x" * 2048, "audio/mpeg")})
    assert r.status_code == 413


def test_upload_returns_a_job_id_that_can_be_polled(client, tmp_path):
    wav = make_wav(tmp_path / "a.wav")
    r = client.post("/api/songs", files={"file": ("a.wav", wav.read_bytes(), "audio/wav")})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert client.get(f"/api/jobs/{job_id}").status_code == 200


def test_url_submission_returns_a_job_id(client):
    r = client.post("/api/songs/url", json={"url": "https://example.com/x.mp3"})
    assert r.status_code == 202
    assert "job_id" in r.json()


def test_empty_url_is_rejected(client):
    assert client.post("/api/songs/url", json={"url": "  "}).status_code == 400


def test_queue_full_is_429(client, tmp_path):
    client.app.state.settings.max_queue = 1
    wav = make_wav(tmp_path / "a.wav")
    client.post("/api/songs", files={"file": ("a.wav", wav.read_bytes(), "audio/wav")})
    r = client.post("/api/songs", files={"file": ("b.wav", wav.read_bytes(), "audio/wav")})
    assert r.status_code == 429


def test_songs_list_and_delete(client, ready_song):
    assert any(s["id"] == ready_song for s in client.get("/api/songs").json()["songs"])
    assert client.delete(f"/api/songs/{ready_song}").status_code == 200
    assert client.get(f"/api/songs/{ready_song}").status_code == 404


def test_song_with_no_key_still_serves_its_chart(client):
    conn = client.app.state.conn
    song_id = db.create_song(conn, "Keyless", "upload", "k.mp3")
    db.save_chords(conn, song_id, [ChordSegment(0.0, 2.0, parse_jams("C"))])
    db.set_song_status(conn, song_id, "ready")
    r = client.get(f"/api/songs/{song_id}")
    assert r.status_code == 200
    assert r.json()["effective_key"] is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_api.py -v`
Expected: FAIL — cannot import `weddingsong.app`

- [ ] **Step 3: Write `src/weddingsong/app.py`**

```python
"""HTTP surface.

Transposition is computed per request from stored pitch classes - cheap, and
it means no derived chart is ever stale. Audio renders are cached on disk,
because those are not cheap.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import db
from .config import Settings, settings as default_settings
from .ingest import IngestError
from .jobs import JobQueue, QueueFullError
from .render import RenderError, render_shifted, shift_quality_warning
from .theory.notes import Key, format_key, parse_key
from .theory.transpose import transposed_chart

PACKAGE_DIR = Path(__file__).parent


class UrlSubmission(BaseModel):
    url: str


class KeyPatch(BaseModel):
    key_override: str | None = None


def _chart_payload(conn, song_id: int, source_key: Key | None,
                   target_key: Key | None, semitones: int | None,
                   max_semitones: int) -> dict:
    segments = db.load_chords(conn, song_id)
    if source_key is None:
        # No key means nothing to transpose from: show the chart as detected,
        # spelled in C, and say so rather than guessing.
        chart = transposed_chart(segments, Key("C", "major"))
        return {
            "target_key": None,
            "semitones": 0,
            "entries": [vars(e) for e in chart.entries],
            "audio_available": True,
            "audio_warning": None,
            "note": "No key was detected, so the chart cannot be transposed yet. Set the key to enable it.",
        }

    chart = transposed_chart(segments, source_key, target_key=target_key, semitones=semitones)
    audio_available = abs(chart.semitones) <= max_semitones
    return {
        "target_key": format_key(chart.target_key),
        "semitones": chart.semitones,
        "entries": [vars(e) for e in chart.entries],
        "audio_available": audio_available,
        "audio_warning": shift_quality_warning(chart.semitones) if audio_available else None,
        "note": None,
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or default_settings
    settings.ensure_dirs()

    app = FastAPI(title="WeddingSong")
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    jobs = JobQueue(conn, settings)

    app.state.settings = settings
    app.state.conn = conn
    app.state.jobs = jobs

    @app.on_event("startup")
    def _startup() -> None:
        jobs.start()

    @app.on_event("shutdown")
    def _shutdown() -> None:
        jobs.stop()
        conn.close()

    def _song_or_404(song_id: int):
        row = db.get_song(conn, song_id)
        if row is None:
            raise HTTPException(404, "No such song.")
        return row

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return templates.TemplateResponse(request, "index.html",
                                          {"max_semitones": settings.max_semitones})

    @app.post("/api/songs", status_code=202)
    async def upload_song(file: UploadFile = File(...)):
        data = await file.read()
        try:
            job_id = jobs.submit_upload(data, file.filename or "upload.mp3")
        except QueueFullError as exc:
            raise HTTPException(429, str(exc)) from exc
        except IngestError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        return {"job_id": job_id}

    @app.post("/api/songs/url", status_code=202)
    def submit_url(payload: UrlSubmission):
        if not payload.url.strip():
            raise HTTPException(400, "No URL given.")
        try:
            job_id = jobs.submit_url(payload.url.strip())
        except QueueFullError as exc:
            raise HTTPException(429, str(exc)) from exc
        return {"job_id": job_id}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(404, "No such job.")
        return {
            "job_id": row["id"], "song_id": row["song_id"], "status": row["status"],
            "stage": row["stage"], "progress": row["progress"], "error": row["error"],
        }

    @app.get("/api/songs")
    def list_songs():
        return {"songs": [
            {"id": r["id"], "title": r["title"], "status": r["status"],
             "duration_s": r["duration_s"],
             "detected_key": r["detected_key"], "key_override": r["key_override"]}
            for r in db.list_songs(conn)
        ]}

    @app.get("/api/songs/{song_id}")
    def get_song(song_id: int):
        row = _song_or_404(song_id)
        effective = db.effective_key(conn, song_id)
        return {
            "id": row["id"], "title": row["title"], "status": row["status"],
            "duration_s": row["duration_s"],
            "detected_key": row["detected_key"],
            "key_confidence": row["key_confidence"],
            "key_override": row["key_override"],
            "effective_key": format_key(effective) if effective else None,
            "chart": _chart_payload(conn, song_id, effective, None, None,
                                    settings.max_semitones),
        }

    @app.patch("/api/songs/{song_id}")
    def patch_song(song_id: int, payload: KeyPatch):
        _song_or_404(song_id)
        if payload.key_override is None:
            db.set_key_override(conn, song_id, None)
        else:
            try:
                db.set_key_override(conn, song_id, parse_key(payload.key_override))
            except ValueError as exc:
                raise HTTPException(400, f"{payload.key_override!r} is not a key.") from exc
        effective = db.effective_key(conn, song_id)
        return {"effective_key": format_key(effective) if effective else None}

    @app.get("/api/songs/{song_id}/chords")
    def get_chords(song_id: int, target_key: str | None = None, semitones: int | None = None):
        _song_or_404(song_id)
        parsed_target = None
        if target_key:
            try:
                parsed_target = parse_key(target_key)
            except ValueError as exc:
                raise HTTPException(400, f"{target_key!r} is not a key.") from exc
        return _chart_payload(conn, song_id, db.effective_key(conn, song_id),
                              parsed_target, semitones, settings.max_semitones)

    @app.get("/api/songs/{song_id}/audio")
    def get_audio(song_id: int, semitones: int = 0):
        row = _song_or_404(song_id)
        if abs(semitones) > settings.max_semitones:
            raise HTTPException(
                400,
                f"Audio can only be shifted by up to {settings.max_semitones} semitones.",
            )
        if not row["original_path"]:
            raise HTTPException(409, "That song has no audio yet.")

        if semitones == 0:
            return FileResponse(row["original_path"], filename=f"{row['title']}.mp3")

        cached = db.find_render(conn, song_id, semitones)
        if cached and Path(cached).exists():
            return FileResponse(cached, filename=f"{row['title']} {semitones:+d}.mp3")

        try:
            out = render_shifted(Path(row["original_path"]),
                                 settings.render_dir / str(song_id), semitones)
        except RenderError as exc:
            raise HTTPException(exc.status_code, str(exc)) from exc
        db.cache_render(conn, song_id, semitones, str(out))
        return FileResponse(out, filename=f"{row['title']} {semitones:+d}.mp3")

    @app.delete("/api/songs/{song_id}")
    def delete_song(song_id: int):
        row = _song_or_404(song_id)
        for key in ("original_path", "analysis_path"):
            if row[key]:
                Path(row[key]).unlink(missing_ok=True)
        render_dir = settings.render_dir / str(song_id)
        if render_dir.exists():
            for f in render_dir.iterdir():
                f.unlink(missing_ok=True)
            render_dir.rmdir()
        db.delete_song(conn, song_id)
        return {"deleted": song_id}

    return app


app = create_app()
```

- [ ] **Step 4: Create placeholder template and static dirs so the app imports**

```bash
mkdir -p src/weddingsong/templates src/weddingsong/static
printf '<!doctype html><title>WeddingSong</title><p>UI lands in Task 13.</p>\n' > src/weddingsong/templates/index.html
touch src/weddingsong/static/.gitkeep
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_api.py -v`
Expected: all passed

- [ ] **Step 6: Commit**

```bash
git add src/weddingsong/app.py src/weddingsong/templates/index.html src/weddingsong/static/.gitkeep tests/test_api.py
git commit -m "feat: HTTP API for upload, analysis polling, transposition and audio"
```

---

### Task 13: The UI

**Files:**
- Create: `src/weddingsong/templates/index.html` (replace the placeholder), `src/weddingsong/static/app.css`, `src/weddingsong/static/app.js`
- Test: `tests/test_ui_assets.py`

**Interfaces:** consumes the Task 12 API only. No build step; no framework.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_ui_assets.py
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from weddingsong.app import create_app
from weddingsong.config import Settings

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "weddingsong"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WEDDINGSONG_DATA_DIR", str(tmp_path))
    with TestClient(create_app(Settings())) as c:
        yield c


def test_page_loads_its_own_css_and_js(client):
    html = client.get("/").text
    assert "/static/app.css" in html
    assert "/static/app.js" in html


def test_static_assets_are_served(client):
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_page_has_the_three_states_and_the_key_control(client):
    html = client.get("/").text
    for element_id in ("drop-zone", "url-input", "progress-panel", "result-panel",
                       "key-select", "semitone-control", "chord-chart", "player",
                       "detected-key", "key-override"):
        assert f'id="{element_id}"' in html, f"missing #{element_id}"


def test_js_polls_jobs_and_syncs_playback():
    js = (PACKAGE / "static" / "app.js").read_text()
    assert "/api/jobs/" in js, "must poll job status"
    assert "timeupdate" in js, "must follow playback to highlight the current chord"
    assert "/api/songs" in js


def test_js_has_no_build_step_dependencies():
    js = (PACKAGE / "static" / "app.js").read_text()
    assert not re.search(r"^\s*import\s+.*from\s+['\"]", js, re.M), "no bundler available"
    assert "require(" not in js


def test_css_defines_a_highlight_for_the_current_chord():
    css = (PACKAGE / "static" / "app.css").read_text()
    assert ".chord.current" in css
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_ui_assets.py -v`
Expected: FAIL — `/static/app.css` 404s and the ids are missing

- [ ] **Step 3: Write `src/weddingsong/templates/index.html`**

```html
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>WeddingSong</title>
  <link rel="stylesheet" href="/static/app.css">
</head>
<body>
  <header>
    <h1>WeddingSong</h1>
    <p class="tagline">Find the key you can actually sing.</p>
  </header>

  <main>
    <section id="empty-panel" class="panel">
      <div id="drop-zone" tabindex="0" role="button" aria-label="Choose or drop an audio file">
        <p><strong>Drop a song here</strong></p>
        <p class="muted">or click to choose &mdash; MP3, WAV, M4A, FLAC, OGG</p>
        <input type="file" id="file-input" accept="audio/*" hidden>
      </div>
      <div class="or">or paste a link</div>
      <form id="url-form">
        <input type="url" id="url-input" placeholder="https://www.youtube.com/watch?v=..." required>
        <button type="submit">Analyse</button>
      </form>
      <p id="empty-error" class="error" role="alert" hidden></p>
    </section>

    <section id="progress-panel" class="panel" hidden>
      <h2 id="progress-stage">Working&hellip;</h2>
      <div class="bar"><div id="progress-bar"></div></div>
      <p class="muted">Chord recognition runs on the CPU here, so a full song takes a few minutes.</p>
      <p id="progress-error" class="error" role="alert" hidden></p>
    </section>

    <section id="result-panel" class="panel" hidden>
      <h2 id="song-title"></h2>

      <div class="keys">
        <p>
          Detected key: <strong id="detected-key"></strong>
          <span id="key-confidence" class="muted"></span>
        </p>
        <label for="key-override">Wrong? Set it:</label>
        <select id="key-override"></select>
      </div>

      <div class="transpose">
        <label for="key-select">Play in</label>
        <select id="key-select"></select>
        <div id="semitone-control">
          <button type="button" data-step="-1" aria-label="Down a semitone">&minus;</button>
          <output id="semitone-readout">0</output>
          <button type="button" data-step="1" aria-label="Up a semitone">+</button>
        </div>
        <button type="button" id="reset-key">Original key</button>
      </div>

      <p id="audio-warning" class="warning" role="status" hidden></p>
      <p id="chart-note" class="muted" hidden></p>

      <audio id="player" controls preload="none"></audio>
      <div id="chord-chart" aria-live="off"></div>

      <button type="button" id="start-over">Analyse another song</button>
    </section>
  </main>

  <script>window.MAX_SEMITONES = {{ max_semitones }};</script>
  <script src="/static/app.js"></script>
</body>
</html>
```

- [ ] **Step 4: Write `src/weddingsong/static/app.css`**

```css
:root {
  --bg: #faf8f5;
  --panel: #fff;
  --ink: #241f1c;
  --muted: #7a716b;
  --accent: #9c5f3c;
  --accent-soft: #f3e4d8;
  --warn: #8a5a00;
  --error: #a32020;
  --radius: 10px;
}

* { box-sizing: border-box; }

body {
  margin: 0;
  padding: 2rem 1rem 4rem;
  background: var(--bg);
  color: var(--ink);
  font: 16px/1.55 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
}

header { max-width: 46rem; margin: 0 auto 2rem; }
h1 { margin: 0; font-size: 1.9rem; letter-spacing: -0.02em; }
.tagline { margin: 0.25rem 0 0; color: var(--muted); }
main { max-width: 46rem; margin: 0 auto; }

.panel {
  background: var(--panel);
  border: 1px solid #e8e0d8;
  border-radius: var(--radius);
  padding: 1.5rem;
  margin-bottom: 1.5rem;
}

.muted { color: var(--muted); font-size: 0.9rem; }
.error { color: var(--error); font-weight: 600; }
.warning { color: var(--warn); background: #fdf5e3; padding: 0.6rem 0.8rem; border-radius: 6px; }

#drop-zone {
  border: 2px dashed #d6c9bd;
  border-radius: var(--radius);
  padding: 2.5rem 1rem;
  text-align: center;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s;
}
#drop-zone:hover, #drop-zone:focus, #drop-zone.dragover {
  background: var(--accent-soft);
  border-color: var(--accent);
  outline: none;
}
#drop-zone p { margin: 0.2rem 0; }

.or { text-align: center; color: var(--muted); margin: 1.25rem 0 0.75rem; font-size: 0.9rem; }

#url-form { display: flex; gap: 0.5rem; }
#url-input { flex: 1; min-width: 0; }

input[type="url"], select {
  padding: 0.55rem 0.7rem;
  border: 1px solid #d6c9bd;
  border-radius: 6px;
  background: #fff;
  color: inherit;
  font: inherit;
}

button {
  padding: 0.55rem 1rem;
  border: 1px solid var(--accent);
  border-radius: 6px;
  background: var(--accent);
  color: #fff;
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}
button:hover { filter: brightness(1.08); }
#semitone-control button, #reset-key, #start-over {
  background: #fff; color: var(--accent);
}

.bar { height: 8px; background: #eee5dc; border-radius: 99px; overflow: hidden; }
#progress-bar { height: 100%; width: 0; background: var(--accent); transition: width 0.4s ease; }

.keys, .transpose {
  display: flex; flex-wrap: wrap; align-items: center; gap: 0.6rem;
  padding: 0.9rem 0; border-top: 1px solid #f0e8e0;
}
.keys p { margin: 0; }

#semitone-control { display: inline-flex; align-items: center; gap: 0.4rem; }
#semitone-readout { min-width: 2.5rem; text-align: center; font-variant-numeric: tabular-nums; }

audio { width: 100%; margin: 1rem 0; }

#chord-chart {
  display: flex; flex-wrap: wrap; gap: 0.4rem;
  font-variant-numeric: tabular-nums;
}
.chord {
  padding: 0.4rem 0.7rem;
  border: 1px solid #e8e0d8;
  border-radius: 6px;
  background: #fdfbf9;
  cursor: pointer;
  font-weight: 600;
  min-width: 3.4rem;
  text-align: center;
}
.chord:hover { border-color: var(--accent); }
.chord.current {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}
.chord.nc { color: var(--muted); font-weight: 400; }

#start-over { margin-top: 1.5rem; }
```

- [ ] **Step 5: Write `src/weddingsong/static/app.js`**

```javascript
/* WeddingSong UI. No bundler: plain DOM, fetch and an <audio> element. */
(function () {
  "use strict";

  var MAX = window.MAX_SEMITONES || 6;
  var NOTES = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"];
  var SHARPS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];

  var el = function (id) { return document.getElementById(id); };
  var state = { songId: null, semitones: 0, entries: [], poll: null };

  /* --- key dropdown options ------------------------------------------ */

  function keyOptions() {
    var out = [];
    ["major", "minor"].forEach(function (mode) {
      NOTES.forEach(function (note, i) {
        var label = note + " " + mode;
        out.push(label);
        if (SHARPS[i] !== note) { out.push(SHARPS[i] + " " + mode); }
      });
    });
    return out;
  }

  function fillKeySelects() {
    var options = keyOptions();
    [el("key-select"), el("key-override")].forEach(function (select) {
      select.innerHTML = "";
      var blank = document.createElement("option");
      blank.value = "";
      blank.textContent = select.id === "key-override" ? "(keep detected)" : "(original)";
      select.appendChild(blank);
      options.forEach(function (label) {
        var o = document.createElement("option");
        o.value = label;
        o.textContent = label;
        select.appendChild(o);
      });
    });
  }

  /* --- panels --------------------------------------------------------- */

  function show(panel) {
    ["empty-panel", "progress-panel", "result-panel"].forEach(function (id) {
      el(id).hidden = id !== panel;
    });
  }

  function fail(id, message) {
    var node = el(id);
    node.textContent = message;
    node.hidden = false;
  }

  /* --- submitting ----------------------------------------------------- */

  function readError(response) {
    return response.json()
      .then(function (body) { return body.detail || "Something went wrong."; })
      .catch(function () { return "Something went wrong (" + response.status + ")."; });
  }

  function submit(url, options) {
    el("empty-error").hidden = true;
    return fetch(url, options).then(function (r) {
      if (!r.ok) { return readError(r).then(function (m) { throw new Error(m); }); }
      return r.json();
    }).then(function (body) {
      show("progress-panel");
      el("progress-error").hidden = true;
      watchJob(body.job_id);
    }).catch(function (err) {
      fail("empty-error", err.message);
    });
  }

  function uploadFile(file) {
    var form = new FormData();
    form.append("file", file);
    submit("/api/songs", { method: "POST", body: form });
  }

  /* --- polling -------------------------------------------------------- */

  function watchJob(jobId) {
    if (state.poll) { clearInterval(state.poll); }
    state.poll = setInterval(function () {
      fetch("/api/jobs/" + jobId).then(function (r) { return r.json(); }).then(function (job) {
        el("progress-stage").textContent = (job.stage || "working") + "…";
        el("progress-bar").style.width = Math.round((job.progress || 0) * 100) + "%";
        if (job.status === "done") {
          clearInterval(state.poll);
          loadSong(job.song_id);
        } else if (job.status === "failed") {
          clearInterval(state.poll);
          fail("progress-error", job.error || "Analysis failed.");
        }
      }).catch(function () { /* transient; the next tick retries */ });
    }, 1500);
  }

  /* --- results -------------------------------------------------------- */

  function loadSong(songId) {
    state.songId = songId;
    state.semitones = 0;
    fetch("/api/songs/" + songId).then(function (r) { return r.json(); }).then(function (song) {
      el("song-title").textContent = song.title;
      el("detected-key").textContent = song.detected_key || "not detected";
      el("key-confidence").textContent = song.key_confidence
        ? " (confidence " + Math.round(song.key_confidence * 100) + "%)"
        : "";
      el("key-override").value = song.key_override || "";
      el("key-select").value = "";
      show("result-panel");
      renderChart(song.chart);
      loadAudio(0);
    });
  }

  function fetchChart(params) {
    var query = new URLSearchParams(params).toString();
    fetch("/api/songs/" + state.songId + "/chords?" + query)
      .then(function (r) { return r.json(); })
      .then(function (chart) {
        state.semitones = chart.semitones;
        el("semitone-readout").textContent = (chart.semitones > 0 ? "+" : "") + chart.semitones;
        if (chart.target_key) { el("key-select").value = chart.target_key; }
        renderChart(chart);
        if (chart.audio_available) { loadAudio(chart.semitones); }
      });
  }

  function renderChart(chart) {
    var warning = el("audio-warning");
    warning.hidden = !chart.audio_warning;
    warning.textContent = chart.audio_warning || "";

    var note = el("chart-note");
    note.hidden = !chart.note;
    note.textContent = chart.note || "";

    state.entries = chart.entries || [];
    var chartEl = el("chord-chart");
    chartEl.innerHTML = "";
    state.entries.forEach(function (entry, i) {
      var span = document.createElement("span");
      span.className = "chord" + (entry.label === "N.C." ? " nc" : "");
      span.textContent = entry.label;
      span.dataset.index = i;
      span.title = entry.start_s.toFixed(1) + "s";
      span.addEventListener("click", function () {
        el("player").currentTime = entry.start_s;
      });
      chartEl.appendChild(span);
    });
  }

  function loadAudio(semitones) {
    var player = el("player");
    var wasPlaying = !player.paused;
    var at = player.currentTime;
    player.src = "/api/songs/" + state.songId + "/audio?semitones=" + semitones;
    player.load();
    player.addEventListener("loadedmetadata", function once() {
      player.removeEventListener("loadedmetadata", once);
      player.currentTime = at;
      if (wasPlaying) { player.play().catch(function () {}); }
    });
  }

  /* --- playback sync -------------------------------------------------- */

  function highlightCurrent() {
    var now = el("player").currentTime;
    var active = -1;
    for (var i = 0; i < state.entries.length; i += 1) {
      if (state.entries[i].start_s <= now && now < state.entries[i].end_s) { active = i; break; }
    }
    var chords = el("chord-chart").children;
    for (var j = 0; j < chords.length; j += 1) {
      chords[j].classList.toggle("current", j === active);
    }
  }

  /* --- wiring --------------------------------------------------------- */

  function init() {
    fillKeySelects();

    el("drop-zone").addEventListener("click", function () { el("file-input").click(); });
    el("drop-zone").addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); el("file-input").click(); }
    });
    el("file-input").addEventListener("change", function (e) {
      if (e.target.files[0]) { uploadFile(e.target.files[0]); }
    });

    ["dragenter", "dragover"].forEach(function (type) {
      el("drop-zone").addEventListener(type, function (e) {
        e.preventDefault();
        el("drop-zone").classList.add("dragover");
      });
    });
    ["dragleave", "drop"].forEach(function (type) {
      el("drop-zone").addEventListener(type, function (e) {
        e.preventDefault();
        el("drop-zone").classList.remove("dragover");
      });
    });
    el("drop-zone").addEventListener("drop", function (e) {
      if (e.dataTransfer.files[0]) { uploadFile(e.dataTransfer.files[0]); }
    });

    el("url-form").addEventListener("submit", function (e) {
      e.preventDefault();
      submit("/api/songs/url", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: el("url-input").value })
      });
    });

    el("key-select").addEventListener("change", function (e) {
      if (e.target.value) { fetchChart({ target_key: e.target.value }); }
      else { fetchChart({ semitones: 0 }); }
    });

    el("key-override").addEventListener("change", function (e) {
      fetch("/api/songs/" + state.songId, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key_override: e.target.value || null })
      }).then(function () { loadSong(state.songId); });
    });

    Array.prototype.forEach.call(
      el("semitone-control").querySelectorAll("button"),
      function (button) {
        button.addEventListener("click", function () {
          var next = state.semitones + Number(button.dataset.step);
          if (Math.abs(next) > MAX) { return; }
          fetchChart({ semitones: next });
        });
      }
    );

    el("reset-key").addEventListener("click", function () { fetchChart({ semitones: 0 }); });
    el("start-over").addEventListener("click", function () {
      show("empty-panel");
      el("player").pause();
    });

    el("player").addEventListener("timeupdate", highlightCurrent);
  }

  document.addEventListener("DOMContentLoaded", init);
}());
```

- [ ] **Step 6: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_ui_assets.py tests/test_api.py -v`
Expected: all passed

- [ ] **Step 7: Commit**

```bash
git add src/weddingsong/templates/index.html src/weddingsong/static/app.css src/weddingsong/static/app.js tests/test_ui_assets.py
git commit -m "feat: single-page UI with key selector and playback-synced chart"
```

---

### Task 14: Deployment — systemd units and the ngrok cutover

**Files:**
- Create: `deploy/weddingsong.service`, `deploy/weddingsong-ngrok.service`, `deploy/weddingsong-wait-app`, `deploy/README.md`
- Test: `tests/test_deploy_units.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_deploy_units.py
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def test_app_unit_has_the_memory_caps_from_the_spec():
    unit = (DEPLOY / "weddingsong.service").read_text()
    assert "MemoryHigh=4G" in unit
    assert "MemoryMax=6G" in unit
    assert "MemorySwapMax=4G" in unit


def test_app_unit_waits_for_the_external_disk():
    unit = (DEPLOY / "weddingsong.service").read_text()
    assert "RequiresMountsFor=/mnt/external" in unit


def test_app_unit_binds_only_to_localhost_on_8800():
    unit = (DEPLOY / "weddingsong.service").read_text()
    assert "127.0.0.1" in unit
    assert "8800" in unit
    assert "0.0.0.0" not in unit


def test_app_unit_keeps_scratch_off_the_nvme():
    unit = (DEPLOY / "weddingsong.service").read_text()
    assert "WEDDINGSONG_DATA_DIR=/mnt/external" in unit


def test_app_unit_restarts_on_failure():
    assert "Restart=on-failure" in (DEPLOY / "weddingsong.service").read_text()


def test_ngrok_unit_tunnels_8800_and_waits_for_the_app():
    unit = (DEPLOY / "weddingsong-ngrok.service").read_text()
    assert "ngrok http 8800" in unit
    assert "ExecStartPre" in unit
    assert "weddingsong-wait-app" in unit


def test_ngrok_unit_documents_the_single_agent_constraint():
    unit = (DEPLOY / "weddingsong-ngrok.service").read_text()
    assert "ERR_NGROK_334" in unit


def test_wait_script_is_executable_and_polls_the_port():
    script = DEPLOY / "weddingsong-wait-app"
    assert script.stat().st_mode & 0o111, "wait script must be executable"
    body = script.read_text()
    assert "8800" in body
    assert body.startswith("#!")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_deploy_units.py -v`
Expected: FAIL — `deploy/` does not exist

- [ ] **Step 3: Write `deploy/weddingsong.service`**

```ini
[Unit]
Description=WeddingSong - chord detection and key transposition
After=network-online.target
Wants=network-online.target
# Every path this service uses lives on the external disk.
RequiresMountsFor=/mnt/external

[Service]
Type=simple
User=reymarkfallorina
Group=reymarkfallorina
WorkingDirectory=/mnt/external/Projects/weddingsong
Environment=WEDDINGSONG_DATA_DIR=/mnt/external/Projects/weddingsong/data
Environment=WEDDINGSONG_HOST=127.0.0.1
Environment=WEDDINGSONG_PORT=8800
# torch defaults to every core; leave headroom for the rest of the machine.
Environment=OMP_NUM_THREADS=6
ExecStart=/mnt/external/Projects/weddingsong/.venv/bin/uvicorn \
    weddingsong.app:app --host 127.0.0.1 --port 8800
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

# Memory ceilings. On 2026-08-29 an unbounded render job let systemd-oomd
# evict the GNOME session four times in one day, because nothing capped the
# worker and the desktop was what got chosen. MemoryHigh makes this service
# reclaim as it approaches the limit; MemoryMax is a hard stop that kills
# THIS service and nothing else. A refused analysis is harmless - the song
# simply is not added - while losing the desktop costs whatever was open.
MemoryHigh=4G
MemoryMax=6G
MemorySwapMax=4G

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 4: Write `deploy/weddingsong-wait-app`**

```bash
#!/usr/bin/env bash
# Exit 0 as soon as the app answers on its port; exit 1 after ~2 minutes.
#
# An open tunnel to a dead port publishes a 502 under the same public URL and
# looks like the app is broken, so the tunnel waits rather than advertising one.
set -euo pipefail

PORT="${WEDDINGSONG_PORT:-8800}"
for _ in $(seq 1 120); do
    if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:${PORT}/"; then
        echo "weddingsong is answering on ${PORT}"
        exit 0
    fi
    sleep 1
done

echo "weddingsong did not answer on ${PORT} within 120s" >&2
exit 1
```

Then: `chmod +x deploy/weddingsong-wait-app`

- [ ] **Step 5: Write `deploy/weddingsong-ngrok.service`**

```ini
[Unit]
Description=ngrok tunnel publishing WeddingSong
Documentation=file:///mnt/external/Projects/weddingsong/deploy/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=WEDDINGSONG_PORT=8800
# Wait for the app before advertising a URL for it.
ExecStartPre=/mnt/external/Projects/weddingsong/deploy/weddingsong-wait-app
ExecStart=/usr/local/bin/ngrok http 8800 \
    --config %h/.config/ngrok/ngrok.yml \
    --log=stdout --log-format=logfmt
Restart=on-failure
RestartSec=15

# One tunnel at a time. The free domain is reserved, so a second agent
# claiming it fails with ERR_NGROK_334 while the first keeps running. Stop
# the other tunnel (tradingbot-ngrok) before starting this one, and give the
# old session time to drop before reclaiming the name.

[Install]
WantedBy=default.target
```

- [ ] **Step 6: Write `deploy/README.md`**

```markdown
# Deploying WeddingSong

## Install

    sudo cp deploy/weddingsong.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now weddingsong.service
    systemctl status weddingsong.service
    curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8800/   # expect 200

## Publishing it

The ngrok free tier admits **one agent at a time** against the reserved
domain. A rival agent fails with `ERR_NGROK_334`, so the tunnel is moved,
never doubled.

    # Hand the domain over (tradingbot-ngrok is already stopped and disabled)
    systemctl --user stop tradingbot-ngrok.service

    mkdir -p ~/.config/systemd/user
    cp deploy/weddingsong-ngrok.service ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now weddingsong-ngrok.service

    # The public URL
    curl -s http://127.0.0.1:4040/api/tunnels \
      | python3 -c 'import sys,json; print(json.load(sys.stdin)["tunnels"][0]["public_url"])'

Free ngrok domains show a click-through warning page to browsers first. Click
"Visit Site" once per browser session.

## Giving the dashboard back to the trading bot

    systemctl --user disable --now weddingsong-ngrok.service
    systemctl --user enable --now tradingbot-ngrok.service

## Restoring Singerist

Singerist was stopped (not disabled) to free RAM and CPU:

    sudo systemctl start singerist-api.service singerist-worker.service

Note that Singerist and WeddingSong both want several gigabytes for torch. On
15 GB of RAM, running both while analysing a song is tight.

## Memory

`MemoryMax=6G` means a runaway analysis is killed rather than the desktop.
If analyses start failing with no error, check:

    journalctl -u weddingsong.service -n 50
    systemctl show weddingsong.service -p MemoryPeak
```

- [ ] **Step 7: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_deploy_units.py -v`
Expected: all passed

- [ ] **Step 8: Commit**

```bash
git add deploy/ tests/test_deploy_units.py
git commit -m "feat: systemd units with memory caps and ngrok cutover docs"
```

---

### Task 15: Install, verify end to end, publish

The first time the whole thing runs as a service. Nothing here is a unit test — it is the evidence that the app works.

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Run the whole suite, fast tests first**

```bash
.venv/bin/pytest -v -m "not slow"
```

Expected: everything passes. Fix anything that does not before continuing — do not install a failing build.

- [ ] **Step 2: Run the slow tests**

```bash
.venv/bin/pytest -v -m slow
```

Expected: real inference and the full pipeline pass.

- [ ] **Step 3: Install and start the service**

```bash
sudo cp deploy/weddingsong.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now weddingsong.service
systemctl is-active weddingsong.service
curl -s -o /dev/null -w 'index: HTTP %{http_code}\n' http://127.0.0.1:8800/
```

Expected: `active`, and `HTTP 200`.

- [ ] **Step 4: Prove the whole flow with a real song**

Upload a real MP3 whose key you know, poll until done, then check the chart transposes:

```bash
JOB=$(curl -s -F "file=@/path/to/a/real/song.mp3" http://127.0.0.1:8800/api/songs | python3 -c 'import sys,json; print(json.load(sys.stdin)["job_id"])')
echo "job: $JOB"

# Poll until done or failed
while :; do
  curl -s "http://127.0.0.1:8800/api/jobs/$JOB" | python3 -c 'import sys,json; j=json.load(sys.stdin); print(j["status"], j["stage"], j["progress"]); raise SystemExit(0 if j["status"] in ("done","failed") else 1)' && break
  sleep 5
done

SONG=$(curl -s "http://127.0.0.1:8800/api/jobs/$JOB" | python3 -c 'import sys,json; print(json.load(sys.stdin)["song_id"])')
curl -s "http://127.0.0.1:8800/api/songs/$SONG" | python3 -c 'import sys,json; s=json.load(sys.stdin); print("key:", s["detected_key"], s["key_confidence"]); print("first 8:", [e["label"] for e in s["chart"]["entries"][:8]])'
curl -s "http://127.0.0.1:8800/api/songs/$SONG/chords?semitones=2" | python3 -c 'import sys,json; c=json.load(sys.stdin); print("to", c["target_key"], ":", [e["label"] for e in c["entries"][:8]])'
```

Check three things by ear and eye: the detected key matches the song; the chords look plausible; the `+2` chart is spelled correctly (sharps where sharps belong).

- [ ] **Step 5: Prove the audio shifts and keeps its length**

```bash
curl -s "http://127.0.0.1:8800/api/songs/$SONG/audio?semitones=2" -o /tmp/shifted.mp3
for f in /path/to/a/real/song.mp3 /tmp/shifted.mp3; do
  ffprobe -v error -show_entries format=duration -of csv=p=0 "$f"
done
```

Expected: the two durations match within a fraction of a second. Then listen to `/tmp/shifted.mp3` — it should be the same song a tone higher, not a chipmunk.

- [ ] **Step 6: Check memory under load**

```bash
systemctl show weddingsong.service -p MemoryPeak
```

Expected: comfortably under `6G`. If it is close, record the number — it is the input to any future decision about adding Demucs.

- [ ] **Step 7: Publish over ngrok**

```bash
systemctl --user stop tradingbot-ngrok.service 2>/dev/null || true
mkdir -p ~/.config/systemd/user
cp deploy/weddingsong-ngrok.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now weddingsong-ngrok.service
sleep 8
curl -s http://127.0.0.1:4040/api/tunnels | python3 -c 'import sys,json; d=json.load(sys.stdin); [print(t["public_url"], "->", t["config"]["addr"]) for t in d["tunnels"]]'
```

Expected: the reserved `*.ngrok-free.dev` URL now points at `localhost:8800`. If it fails with `ERR_NGROK_334`, the old agent has not dropped yet — wait 30 s and `systemctl --user restart weddingsong-ngrok.service`.

- [ ] **Step 8: Open the public URL in a browser and run the flow by hand**

Upload a song, watch the progress stages, pick a new key, press play, and confirm the current chord highlights as it goes and clicking a chord seeks to it.

- [ ] **Step 9: Write the README and commit**

Replace `README.md` with: what the app does, the public URL, how to run the tests, how to restart the service, how to give the tunnel back to the trading bot, and how to restart Singerist. Then:

```bash
git add README.md
git commit -m "docs: README with deployment and operations notes"
```

---

## Notes for the executor

- **Phase 1 is a gate.** If the spike says NO-GO, stop and report. Everything after Task 1 assumes `lv-chordia` works.
- **Run `-m "not slow"` by default.** The slow tests load torch and take minutes; run them at Task 9, Task 11 and Task 15.
- **The theory tests are the project's spine.** If a change makes `tests/test_transpose.py` fail, the change is wrong — not the test. The acceptance table comes from the spec and was verified by hand.
- **Never widen the memory caps to make something pass.** The caps exist because this machine has already lost its desktop to an unbounded audio job. If analysis needs more than 6 GB, that is a finding to report, not a number to raise.
