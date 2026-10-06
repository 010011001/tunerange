# WeddingSong

Upload a song, get its chords, and change the key — both the chart the
musicians read and the audio the singer rehearses against.

The point is finding a **singable key**. A song in the original artist's key is
often wrong for whoever is actually singing it. Pick a key and the chart
re-spells itself while the audio comes back pitched to match, at the original
tempo, with the chords still lined up to the playback.

## What it does

- Upload MP3, WAV, M4A, FLAC or OGG, or paste a YouTube link
- Recognises chords with timestamps, including slash chords (`D/F#`)
- Estimates the key from the detected chords, and lets you correct it
- Transposes by target key or by semitones
- Pitch-shifts the audio, tempo unchanged, cached per key
- Highlights the current chord as the song plays; click a chord to jump to it

## Correctness

Chords are stored as **pitch-class integers plus a quality string**, never as
display text, so transposing is arithmetic rather than string surgery.
Spelling is decided separately, against the target key's signature — which is
why C major up two semitones gives `F#m` and never `Gbm`, and why D♭ major
shows `Db Bbm7 Gb Ab` rather than a mix of sharps and flats.

`tests/test_transpose.py` carries the ten-row acceptance table from the design
spec, plus round-trip and octave identities across all 12 roots and 9
qualities.

## Measured on this machine

Verified against *Ako'y Babalik* (Callalily), 285 s, whose key Singerist
independently records as C major:

| | |
|---|---|
| Analysis | **11.9 s** for a 285 s song (~24× real-time) |
| Detected key | C major at 83% confidence — matches Singerist |
| Peak memory | 1178 MB, against a 6 GB cap |
| Pitch shift | 43 s to render, then cached; 285.10 s → 285.05 s |

Chord recognition is `lv-chordia` (ISMIR 2019, MIT), running on CPU with
bundled weights and no network access. Pitch shifting is ffmpeg's `rubberband`
filter with `formant=preserved`, so shifted vocals do not chipmunk.

## Running it

    python3 -m venv .venv
    .venv/bin/pip install torch==2.13.0+cpu --index-url https://download.pytorch.org/whl/cpu
    .venv/bin/pip install -r requirements-dev.txt
    PYTHONPATH=src .venv/bin/uvicorn weddingsong.app:app --host 127.0.0.1 --port 8800

Then open <http://127.0.0.1:8800/>.

Deployment as a service, and publishing it over ngrok, are in
[`deploy/README.md`](deploy/README.md).

## Tests

    .venv/bin/pytest -m "not slow"    # fast: no model, no network
    .venv/bin/pytest                  # everything, including real inference

264 tests. The `slow` marker covers the two that load the model.

## Limits

- Uploads are capped at 50 MB and 15 minutes of audio
- Five songs may be queued; one is analysed at a time
- Audio shifts are limited to ±6 semitones, with a quality warning past ±4.
  The **chart** has no such limit
- There is no authentication: anyone with the URL can upload. The caps
  above are what bounds that: uploads are refused on `Content-Length` before
  the body is read, renders are serialised one at a time, and URL ingest
  refuses anything that resolves to this machine or the LAN - so the link
  cannot be used to probe n8n, Supabase, Ollama or the trading bot

## Layout

    src/weddingsong/theory/     pure music theory - no I/O, no dependencies
      notes.py                  keys, signatures, note spelling
      chords.py                 Chord type, JAMS parsing, display
      transpose.py              transposition (spec section 6)
    src/weddingsong/
      ingest.py                 file/URL in, normalised WAV out
      analyze.py                chord recognition, in a child process
      keyfinder.py              chords in, key estimate out
      render.py                 pitch shifting via ffmpeg
      db.py                     SQLite
      jobs.py                   one-slot worker
      app.py                    HTTP
    deploy/                     systemd units and operational notes
    docs/superpowers/           design spec, implementation plan, spike findings
