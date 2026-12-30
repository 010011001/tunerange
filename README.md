# Singerist — music transposition

Public website: https://singerist.com/. The existing internal `tunerange` package and service names are retained to keep this app separate from the original Singerist Karaoke project.

A set list of songs, each with its chord sheet, in whatever key you choose —
both the chart the musicians read and the audio the singer rehearses against.

The point is finding a **singable key**. A song in the original artist's key is
often wrong for whoever is actually singing it. Pick a key and the chart
re-spells itself while the audio comes back pitched to match, at the original
tempo, with the chords still lined up to the playback.

## What it does

- Shows a fixed set list: the page has no way to add a song. The owner adds
  one through the API, from a YouTube link or an MP3, WAV, M4A, FLAC or OGG
- Recognises chords with timestamps, including slash chords (`D/F#`)
- Estimates the key from the detected chords; the owner can correct it
- Transposes by target key or by semitones, offering only keys of the song's
  own kind: a major song never offers a minor key, which would be the right
  sound under the wrong name
- Pitch-shifts the audio, tempo unchanged. Each key is made once and kept
  (`data/renders/`); while a new one is being made, the player shows it
  transposing
- A player fixed to the bottom of the screen, like Spotify's: play and
  pause, a scrubber and times, always in the key you chose
- A **Drums** switch in the player plays the song without its drums, in any
  key, for rehearsing a song that will be played without them. The owner
  makes each song's drumless version once (see "Drums off")
- A light page throughout, in Claude's manner: ivory paper, serif lyrics,
  terracotta chords
- For a song with no sheet, a chord grid that highlights the current chord as
  it plays; click a chord to jump to it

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
| Drum removal | **195 s** for *Walk With You* (380 s); service peak 2,430 MB, against a 6 GB cap; lengths kept to 0.06 s |

Chord recognition is `lv-chordia` (ISMIR 2019, MIT), running on CPU with
bundled weights and no network access. Pitch shifting is ffmpeg's `rubberband`
filter with `formant=preserved`, so shifted vocals do not chipmunk.

## Running it

    python3 -m venv .venv
    .venv/bin/pip install torch==2.13.0+cpu --index-url https://download.pytorch.org/whl/cpu
    .venv/bin/pip install -r requirements-dev.txt
    PYTHONPATH=src .venv/bin/uvicorn tunerange.app:app --host 127.0.0.1 --port 8800

Then open <http://127.0.0.1:8800/>.

Deployment as a service, and publishing it over ngrok, are in
[`deploy/README.md`](deploy/README.md).

## Changing the set: the owner key

The page is **read-only**. Anyone with the link can open a song, change its key
and listen, but every change to the set list - adding, renaming, ordering,
deleting, loading a sheet, correcting a key - needs the owner key in an
`X-Owner-Key` header. It is checked from the headers before any body is read,
and without a configured key nothing can change at all. The key lives in a
root-only file (see [`deploy/README.md`](deploy/README.md)); load it into your
shell without printing it:

    KEY=$(sudo sed -n 's/^TUNERANGE_OWNER_KEY=//p' /etc/tunerange/owner.env)

## Adding a song to the set

The page lists only songs that have a **set position**, in that order. A song
added through the API stays off the page until it is given one.

    # 1. Load it from a link (or POST a file to /api/songs) and wait for the job
    curl -X POST http://127.0.0.1:8800/api/songs/url -H "X-Owner-Key: $KEY" \
      -H 'Content-Type: application/json' -d '{"url": "https://youtu.be/..."}'
    curl http://127.0.0.1:8800/api/jobs/<job_id>      # until "status": "done"

    # 2. Name it and place it in the set
    curl -X PATCH http://127.0.0.1:8800/api/songs/<song_id> -H "X-Owner-Key: $KEY" \
      -H 'Content-Type: application/json' \
      -d '{"title": "Walk With You - Michael Bethany", "position": 3}'

    # 3. Make its drumless version (see "Drums off")
    curl -X POST http://127.0.0.1:8800/api/songs/<song_id>/drumless \
      -H "X-Owner-Key: $KEY" -d ''

`PATCH` changes only the fields it is sent. `"position": null` takes a song off
the page without deleting it; `DELETE /api/songs/<song_id>` deletes it.

## Finding and reviewing lyrics

Lyrics come from supplied text or lyric files. Do not use speech-to-text for this project.

Saved lyrics appear below the chords. Under **Add lyrics** or **Edit lyrics**,
open **Search lyric databases** and check the title and artist before
choosing a provider. **Find plain lyrics on LRCLIB** sends the search terms to
LRCLIB's metadata search and lists plain-lyrics matches by closest duration.
If none fit, try Lyricsify and then Genius. These searches do not import text.
The LRCLIB, Lyricsify and Genius links open searches in a new tab. No audio
is sent to these services. Verify the recording and words yourself.

Paste lyrics you have permission to use or open a UTF-8 TXT or LRC file.
You can also open a local Singerist Karaoke track’s `lyrics.json` to import
just its text lines. Review the words before saving. Timing tags are removed. Accounts with private uploads
enabled can save up to 64 KB per song, while preview mode displays the
words until you leave the song. Removing lyrics leaves the chord sheet
intact. Deleting a private song clears its saved lyrics.

The detected chords transpose independently. Plain lyrics do not indicate
where chord changes fall. For precise placement use a chord sheet.

## Chord sheets

A song can carry a **chord sheet**: chords on one line, the words they sit over
on the next, the way every chord site writes them.

    [Verse 1]
               F#
    You saw me first
        C#                          D#m
    You let me in when I was at my worst

Load one with the owner key:

    curl -X PUT http://127.0.0.1:8800/api/songs/4/sheet -H "X-Owner-Key: $KEY" \
      -H 'Content-Type: application/json' -d '{"text": "..."}'

Then the key control at the top transposes the whole sheet, chords staying over
their own words. The song and the key live in the web address
(`/#/song/6?key=D%20major`), so the back button, a reload, a bookmark and a
shared link all behave the way a browser is expected to behave. Trying keys
within one song does not pile up history: one press of back returns to the
list however many keys were tried. A sheet is read **in the song's key**, so a chart written in a
different key must be transposed to the song's key before loading — or set the
song's key to match with `PATCH /api/songs/{id}` and `key_override`.

**The load is cross-checked.** The response reports which chords appear in the
sheet but never in the audio, and vice versa. That is how a wrong chord gets
caught: loading a chart for *Walk With You* reported `sheet_only: ["Gm"]`, a
chord that is not diatonic in G major and that the recording never plays — the
source had a typo for `Am`.

The parser is strict about what counts as a chord line: every token must parse,
or the line is shown verbatim as lyrics. So `[Verse 1]`, `x2` and stray notes
survive on screen rather than being eaten. A chord row is never paired with a
section heading, so an intro's chords stay on their own line. Sharps and flats
may be written as symbols (`B♭`, `F♯m`). If no line at all reads as chords,
the load response says so (`"chord_lines": 0`) and so does the page.

**No chord is ever dropped.** Two chords over one word are both shown: a second
chord inside a word splits it where it was written, and chords past the end of
a line follow it in order.

The sheet does not scroll with playback — pasted text carries no timings, and a
chord sheet does not need to move to be read.

## Recording a rehearsal

Choose the key and mix, put on headphones, and tap **Record**. Allow microphone
access when prompted. Playback starts at the current position. **Stop**, pause,
the end of the track, changing the mix or leaving the page ends the take.
Keep the browser visible and wait for the save confirmation before closing it.

**My takes** lists this song's recordings in the current browser on this device
and site. Each take contains the selected audio and microphone mixed together.
The microphone is never sent to the speakers. Recording uses Web Audio and
MediaRecorder over HTTPS or localhost. There is no upload endpoint for takes.

New takes estimate the playback and microphone path delay from browser audio
latency settings and automatically delay the backing track only inside the
recorded mix. No calibration step or extra permission is required. Where a
browser does not expose useful latency values, the app estimates the missing
parts (80 ms per missing input/output path); compensation is capped at 750 ms.
The estimated delay and telemetry mode are stored with new takes locally.
The singer hears the original undelayed track. Stopping normally flushes the
short delayed recording tail before releasing the microphone; hiding or leaving
the page stops capture immediately. The app does not reprocess existing takes.
Browser and headset latency estimates are imperfect, particularly on mobile
and Bluetooth devices, so use wired headphones if possible.

The browser stores completed recordings in IndexedDB. Download a file for a
lasting copy, especially when using a private tab or a temporary tunnel address.
If browser storage fails the take stays in memory until the tab closes. Use
**Download** or the device share sheet where available. Deleting a take only
removes the browser's copy.

## Vocals off

The **Vocals** switch sits beside **Drums** on every song that offers an
instrumental. Both switches keep the current key and playback position. Share a
rehearsal link such as `/#/song/12?vocals=off` or
`/#/song/12?vocals=off&drums=off`. Opening a song from the list still plays the
original mix.

For private uploads and YouTube links, turning Vocals off queues Demucs
(`htdemucs`) vocal removal on the same bounded heavy-processing pool as chord
detection (one warm worker, scaling to at most two under backlog).
The first request counts as one of the daily renders, is cached in the local
content-addressed media cache until the song expires (at most 48 hours), and
every key is then served from that cached instrumental with the usual pitch
shift. Uploads use R2 only as a temporary transfer; playback streams the local
cache and YouTube imports download directly locally. A failed removal
leaves the full mix untouched and is not charged; the player shows the reason.
The switch appears while a cached instrumental exists or Demucs and its cached
weights are available and the song's audio has not expired.

For the owner-key set, the owner prepares the two MP3s offline in
`data/renders/<song_id>/`. Use the same recording and duration as the original.
For a four-stem Demucs separation, mix bass, other and drums into
`instrumental.mp3`, and bass and other into `instrumental.drumless.mp3`. Omit
the vocal stem from both. The switch appears when both files are present. The
Drums switch still requires the regular drumless track. The player caches
shifted versions alongside each mix. If replacing the mixes, clear their old
shifted copies (`instrumental.*.±N.mp3` and `instrumental.±N.mp3`) first.

## Drums off

Some songs will be played without drums, so each one can be heard without them:
the **Drums** switch in the player. It works in every key, keeps your place when
flipped, and is part of the address (`#/song/6?key=D%20major&drums=off`). Every
song opens with its drums.

A song's drumless version is made once, by Demucs (`htdemucs`), on the same
bounded heavy-processing pool as chord detection, in about 0.6x the song's
length. Make one with the owner key, then wait for its job:

    curl -X POST http://127.0.0.1:8800/api/songs/<song_id>/drumless \
      -H "X-Owner-Key: $KEY" -d ''
    curl http://127.0.0.1:8800/api/jobs/<job_id>      # until "status": "done"

Until then the switch is greyed out. A failed attempt leaves the song exactly as
it was. To take a drumless version down - say it sounds wrong - and make it again:

    curl -X DELETE http://127.0.0.1:8800/api/songs/<song_id>/drumless \
      -H "X-Owner-Key: $KEY"

The model loads from the copy cached under `$HF_HOME` or
`~/.cache/huggingface` (including Singerist's provisioned copy under
`/mnt/external/runtime/singerist-model-cache/huggingface`); the service never
downloads it. If every cache is lost, one run of `python -m demucs` by hand,
without `HF_HUB_OFFLINE`, restores it.

## Every key, ahead of time

A key nobody has played yet takes 15-30 seconds to make, once. To make every
key of the set ahead of time, with drums and without - so nobody waits at the
wedding - ask for each:

    for id in $(curl -s http://127.0.0.1:8800/api/songs | python3 -c \
        'import json,sys; print(*[s["id"] for s in json.load(sys.stdin)["songs"] if s["position"]])'); do
      for drums in on off; do
        for k in -6 -5 -4 -3 -2 -1 1 2 3 4 5 6; do
          curl -s -o /dev/null "http://127.0.0.1:8800/api/songs/$id/audio?semitones=$k&drums=$drums"
        done
      done
    done

Keys already made come back at once, so it is safe to run again after adding
a song. A song with no drumless version answers `drums=off` with a quick 409;
make its drumless version first.

## Tests

    .venv/bin/pytest -m "not slow"    # fast: no model, no network
    .venv/bin/pytest                  # everything, including real inference

545 tests: 498 here and 47 in the browser. The `slow` marker covers the three
that load a model.
`tests/test_browser.py` drives the real page in Chromium at phone width and
is skipped unless Playwright is installed; run it with a venv that has it:

    <venv-with-playwright>/bin/python -m pytest tests/test_browser.py

Importing `tunerange.app` opens nothing: the served app is built only when
uvicorn asks for `tunerange.app:app`, so the tests never touch the real
database.

## Limits

- Uploads are capped at 50 MB and 15 minutes of audio
- Five jobs may be queued. One warm worker starts per queue and a second wakes
  under backlog, with at most two heavy operations running at once across
  analysis, drum removal, rendering and alignment. Removing drums is stopped
  after 30 minutes. When work has to wait, the UI and API say there is a high
  volume of requests and that the queued request will start automatically; a
  full queue says so and asks the user to try again shortly
- Audio shifts are limited to ±6 semitones, with a quality warning past ±4.
  The **chart** has no such limit
- Reading is open to anyone with the URL; every change needs the owner key,
  and the API is not advertised (`/docs`, `/redoc` and `/openapi.json` are
  off). Even with the key, the caps above still hold: uploads are refused on
  `Content-Length` before the body is read, every JSON body over 256 KB is
  refused the same way (and one that declares no length is refused
  outright), renders share the bounded heavy-operation gate (at most two at
  once on this server), and URL ingest refuses anything that resolves to this
  machine or the LAN - so the link cannot be
  used to probe n8n, Supabase, Ollama or the trading bot

## Layout

    src/tunerange/theory/     pure music theory - no I/O, no dependencies
      notes.py                  keys, signatures, note spelling
      chords.py                 Chord type, JAMS parsing, display
      transpose.py              transposition (spec section 6)
    src/tunerange/
      ingest.py                 file/URL in, normalised WAV out
      analyze.py                chord recognition, in a child process
      keyfinder.py              chords in, key estimate out
      render.py                 pitch shifting via ffmpeg
      separate.py               drum removal via Demucs, in a child process
      media_cache.py            content-addressed local media/analysis cache
      private_pipeline.py       private imports, quotas, variants and GC
      alignment.py              local forced lyric alignment
      cloud_metadata.py         Supabase metadata mirror
      db.py                     SQLite
      concurrency.py            adaptive worker pools and shared heavy gate
      jobs.py                   public job worker pool
      app.py                    HTTP
    deploy/                     systemd units and operational notes
    docs/superpowers/           design spec, implementation plan, spike findings
