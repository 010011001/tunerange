# WeddingSong — Drums Off — Design Spec

**Date:** 2026-10-14
**Status:** Approved design (approach and all three sections, 2026-10-14), pending implementation plan
**Builds on:** `2026-10-05-weddingsong-design.md` §2 and §13, which deferred Demucs
"as a later toggle"

## 1. Purpose

Let the singer and the band rehearse a song without its drums, in any key.

Some songs in the wedding set will be performed without drums. In Reymark's
words: *"some song might not have a drums so we need to hear it."* Rehearsing
against the full recording is rehearsing a different arrangement from the one
that will be played.

**The use is rehearsal only** (Reymark, 2026-10-14). The drumless version is
heard on phones while practising and is never played to guests. The bar is
"clearly the song without its drums", not studio-clean: a faint trace of a
cymbal is acceptable.

**Success criteria:**

1. Every set song has a Drums switch; off plays the song without its drums.
2. It works in every key the page offers, and the chord highlighting stays in
   time.
3. Flipping the switch mid-song keeps your place and keeps playing.
4. Nobody waits on the day: every set song is prepared, in every key, ahead of
   time.
5. Nothing that works today changes. Songs open with drums, existing links and
   the 72 saved keys behave exactly as before, and a failed drum removal never
   harms a song.

## 2. Why it fits now

The original spec deferred source separation because it is "the memory-heavy
step that has OOM-killed this machine before". That concern is now answered by
measurement on this host rather than by hope:

| Fact | Value | Source |
|---|---|---|
| Model | `htdemucs`, Demucs 4.1.0 | Singerist worker, same host |
| Speed | 149 s for a 244 s song (0.61x real time) | Singerist `separate.py`, measured here |
| Peak memory | 1,992 MB RSS | same |
| Longest set song | *Walk With You* (380 s): 198 s (0.52x real time), 2,441 MB peak, `OTHER_METHOD = "add"`, heard and approved by Reymark | plan Task 0, 2026-10-14 |
| This service's caps | `MemoryHigh=4G`, `MemoryMax=6G` | `deploy/weddingsong.service` |
| Weights | 81 MB, already in `~/.cache/huggingface` | on disk |
| torch | 2.13.0+cpu in both venvs | `pip show` |

Two-stem mode runs the full four-source model and changes only what is saved,
so removing drums costs the same as Singerist's measured vocal split. The
longest set song is 380 s (*Walk With You*), 56% longer than the measured one,
and the output buffers grow with length, so it is measured before anything is
built (§10 step 0) rather than assumed.

## 3. Scope

**In scope:**

- Remove the drums from a song once, on request with the owner key, on the
  existing one-at-a-time worker
- Serve the drumless version in every key, through the existing pitch shift
  and render cache
- A Drums switch on the song page, carried in the web address
- Take a drumless version down again, with the owner key
- Prepare all six set songs, in every key, before the wedding
- The README: adding a song, preparing every key, limits, layout

**Out of scope:** removing vocals or any other instrument (the same separation
could give a backing track later; not built); quality fit for playing to guests
(`htdemucs_ft`, offline downloads); a per-song "opens without drums" default; a
drum volume slider; separating automatically on ingest; mixing in the browser.

## 4. Making a drumless version

A new module, `src/weddingsong/separate.py`, built like `analyze.py`: the model
runs in a child process, bounded by a timeout. The web process never imports
torch, and a runaway run is killed without taking the service with it.

```
python -m demucs -n htdemucs --two-stems drums -d cpu --segment 7 \
    --mp3 --mp3-bitrate 320 -o <work dir> --filename "{stem}.{ext}" <original>
```

- **`sys.executable -m demucs`**, never a bare `demucs`: the service's own
  interpreter, so it cannot fail the way Singerist's did when `demucs` was not
  on systemd's `PATH`.
- **`--segment 7`** is Singerist's measured setting (the model's maximum is
  7.8 s).
- **`--two-stems drums`** writes `drums.mp3` and `no_drums.mp3` under
  `<work dir>/htdemucs/` (Demucs always adds the model's name). The second is
  everything except the drums: vocals, bass and the rest. `drums.mp3` is
  discarded.
- **MP3 at 320 kbps.** The original is MP3, the player plays MP3, and
  rubberband reads it as it reads the original. A second lossy generation at
  320 kbps is inaudible for rehearsal, and it makes the drumless file a drop-in
  stand-in for `original_path`.
- **`HF_HUB_OFFLINE=1`** in the child's environment. The weights load from the
  local cache and the service never contacts Hugging Face; a missing cache
  fails at once with its reason instead of downloading.
- **Threads:** `OMP_NUM_THREADS=6` is inherited from the unit.
- **Timeout:** `WEDDINGSONG_SEPARATION_TIMEOUT_S`, default 1800 s. That is
  about 7x the expected time for the longest set song, and over 3x the
  expected time for a 15-minute upload (about 550 s).

The work happens in a fresh directory, `data/work/drumless-<job id>/`, which is
removed whatever the outcome. The result moves into place with `os.replace` as
`uploads/<original stem>.drumless.mp3`: the same disk, so the move is atomic
and nothing ever reads half a file.

**If the drums leave a trace:** `--other-method minus` saves the original minus
the drums estimate, instead of the sum of the other three estimates (and names
the file `minus_drums.mp3` rather than `no_drums.mp3`). It is one setting in
`separate.py`, tried only if the step 0 sample disappoints.

## 5. The job

The drum removal runs on the existing worker, so it never overlaps chord
detection: the two heaviest things this service does (about 2 GB and 1.2 GB at
peak) stay one at a time.

- `jobs` gains `kind`, default `'analysis'`. A drum removal is
  `kind = 'drumless'`, and the worker dispatches on it.
- Stages: `removing drums` (progress 0.1), then `done` (1.0).
- It counts against the same queue limit of five.

**A failed drum removal never touches the song.** Today `_fail` deletes the
song's audio and marks it `failed`. That is right for an upload that never
produced chords, and it would be a disaster for a set song that already works.
A `drumless` job's failure:

- marks only the job `failed`, with the reason;
- deletes only its own work directory and any partial output;
- leaves `original_path` and its file, `status = 'ready'`, the chords, the
  sheet and the renders exactly as they were.

On restart, `reconcile_orphaned_jobs` fails pending and running jobs, and fails
only those *songs* whose status is pending or running. A drum removal never
changes its song's status, so an interrupted one leaves the song `ready`. A test
pins this, so it does not rest on coincidence.

If the song is deleted while its drums are being removed, the job sees that
when the child finishes, deletes its output and records nothing.

## 6. Every key

The drumless MP3 is a second source for the existing pitch shift, and
`render_shifted` does not change. Given `<stem>.drumless.mp3` it writes
`<stem>.drumless.+2.mp3` into the same `renders/<song id>/` folder, behind the
same one-at-a-time render gate, with the same atomic write, and is recorded in
`drumless_renders` (§7) as a full-mix key is in `renders`. At 0 semitones the
drumless MP3 is served directly, as the original is today.

`delete_song` already removes the whole render folder; it also removes
`drumless_path`.

## 7. Data model

Additive only. No table is rebuilt and no existing row is rewritten, so
reverting the code alone undoes the feature, and the old code runs unchanged on
the new database.

```sql
ALTER TABLE songs ADD COLUMN drumless_path TEXT;   -- NULL: not prepared
ALTER TABLE jobs  ADD COLUMN kind TEXT NOT NULL DEFAULT 'analysis';

CREATE TABLE IF NOT EXISTS drumless_renders (
    song_id    INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    semitones  INTEGER NOT NULL,
    path       TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (song_id, semitones)
);
```

The two `ALTER`s follow the `position` column's pattern in `init_schema`: each
is added only when missing.

**Why a second table, not a `drums` column on `renders`:** `renders`' primary
key is `(song_id, semitones)`. Widening it means rebuilding the table that
holds the 72 verified renders, and it would make reverting the code break
`cache_render`, whose `ON CONFLICT(song_id, semitones)` would no longer match a
key.

## 8. API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/songs/{id}/drumless` | owner key. Queue a drum removal: `202 {"job_id": ...}`; poll `GET /api/jobs/{job_id}` |
| `GET` | `/api/songs/{id}/audio?semitones=2&drums=off` | the drumless version in that key. `drums` defaults to `on` |
| `DELETE` | `/api/songs/{id}/drumless` | owner key. Take the drumless version down: its MP3, its renders and their rows, and clear `drumless_path`. The full mix and everything else about the song are untouched |
| `GET` | `/api/songs/{id}` | gains `"drumless": true` or `false` |
| `DELETE` | `/api/songs/{id}` | also deletes the drumless MP3 |

`drums` takes `on` or `off`. Defaulting to `on` keeps every existing link,
bookmark and the README's pre-render loop meaning exactly what it does now.

The `POST` takes no body, but the write guard refuses a body-less write that
declares no `Content-Length`, so the README's command sends `-d ''`.

## 9. The page

- **The switch** sits in the player bar, between the song details and play.
  The player is fixed to the screen, so the switch can be flipped mid-song
  while reading the sheet. It is a `<button role="switch">` labelled "Drums";
  checked means drums on.
- **Drums on by default.** Every song opens with drums on. Turning them off is
  written into the address, `#/song/6?key=D%20major&drums=off`, with
  `replaceState` as a key change is. A reload, a bookmark and a shared link
  restore it, and back does not walk through every flip. Opening another song
  starts with drums on again, because only some songs are played without them.
- **Flipping** calls the existing `loadAudio`, which already keeps the position
  and the playing state across a change of source.
- **The player line** reads "Michael Bethany · in D major · no drums". A
  drumless key not made yet shows the existing waiting state, worded "Preparing
  D major without drums…".
- **Not prepared:** the switch is shown disabled, greyed and not pressable,
  titled "No drumless version yet". This matches the nudge buttons at their
  limits.
- **Unchanged:** the chord sheet, the chord grid and its highlighting, and
  "Back to original", which resets the key and leaves the switch alone.

## 10. Rollout

Every step that changes the live system waits for Reymark's OK.

0. **A listening sample, before any code.** *Walk With You* (380 s, the
   longest) goes through Singerist's existing Demucs, with nothing installed,
   inside `systemd-run --user --scope -p MemoryMax=4G` and under
   `/usr/bin/time -v` for its peak memory, into this job's scratch directory.
   The output goes to a scratch directory outside `data/`, and the app's files
   are only read. Reymark listens. If it is not good enough for rehearsal, the
   work stops there; `--other-method minus` (§4) is the one thing worth trying
   first.
1. **Build** on branch `worktree-drumless`, test first (§12).
2. **Install** `demucs==4.1.0` into the live venv. First, `pip install
   --dry-run` with a constraints file of the current `pip freeze` must show
   additions only, and that list is shown before installing. The install is
   inert until a restart, and only the child process ever imports it. Pin it in
   `requirements-dev.txt` and `pyproject.toml`. Note that worktrees symlink
   `.venv` to this same venv.
3. **Back up** the database with `Connection.backup` (there is no `sqlite3`
   CLI here) as `data/backups/weddingsong-<date>-before-drumless.db`.
4. **Merge** into `main`, staging explicit paths only, after
   `git merge-tree --write-tree main worktree-drumless` shows no `.venv`. Then
   confirm `.venv/bin/uvicorn` still exists.
5. **Restart** `weddingsong.service` (Reymark's call). Check: active, the page
   answers 200, an existing key plays, `renders` still has 72 rows, every song
   says `"drumless": false`.
6. **Prepare the set.** *Walk With You* first, heard on the page; then the
   other five; then every shifted drumless key, through the README loop with
   `&drums=off`. Check each drumless render's length against the original's.
7. **Undo:** revert the merge and restart. The database can stay as it is (§7).

**Cost for the set** (six songs, 1,685 s of audio): removing drums, about
17 min of CPU in all (1,685 s x 0.61); the 72 drumless keys, about 20 to
50 min (15 to 43 s a key, as the full-mix keys took); disk, about 310 MB of
renders plus 67 MB of drumless MP3s, against 671 GB free.

## 11. Error handling

| Case | Behaviour |
|---|---|
| `POST` or `DELETE /api/songs/{id}/drumless` without the owner key | `403`, from the existing write guard |
| `POST`: song not `ready`, no `original_path`, or its file missing | `409`, nothing queued |
| `POST`: already prepared | `200 {"drumless": true}`, nothing queued |
| `POST` or `DELETE` while a drum removal for it is queued or running | `409`, nothing changed |
| `DELETE`: nothing prepared | `200 {"drumless": false}`, nothing changed |
| Queue full | `429`, as for uploads |
| `drums` neither `on` nor `off` | `400` |
| `drums=off` before the song is prepared | `409 No drumless version of this song yet.` |
| Demucs fails, times out or leaves no output | job `failed` with the reason; the song untouched (§5) |
| The service restarts mid-removal | job failed by the existing reconcile; the song stays `ready` |
| The song is deleted mid-removal | output deleted when the child finishes; nothing recorded |
| Weights missing from the cache | fails at once, offline, with the reason in the job; nothing is downloaded |
| A drumless key fails to render | the existing render errors, and the page's existing "Could not prepare the audio" state |

## 12. Testing

Test first, the house way: the fast suite never loads the model.

- **Failure path, first.** A failing `drumless` job leaves `original_path` and
  its file, `status`, the chords, the sheet and the renders exactly as they
  were. Reconcile after an interrupted one leaves the song `ready`.
- **`separate.py`.** The command is built correctly (`sys.executable -m
  demucs`, `--two-stems drums`, `--segment 7`, `--mp3`, the offline variable).
  Success moves `no_drums.mp3` into place and removes the rest. A non-zero
  exit, a timeout and missing output each raise with a reason and leave no
  files behind. The runner is injected, as in Singerist's tests.
- **`db`.** The three additions apply to an old-schema database and are
  harmless on a second start. On a copy of the real database the six songs and
  72 renders survive unchanged.
- **API.** Every row of §11. `drums=on` and an omitted `drums` behave exactly
  as today. `drums=off` at 0 semitones serves the drumless file; at ±N it
  renders once, caches in `drumless_renders`, and serves the cache after.
- **UI assets.** The switch exists with `role="switch"`, and the address
  carries `drums=off`.
- **Browser** (Playwright, phone width). The switch flips, the address
  follows, the position survives a flip, and the switch is disabled when the
  song is not prepared.
- **`slow`.** One real `htdemucs` run on a few seconds of synthetic audio, end
  to end.
- The existing 458 tests stay green.

## 13. Risks

| Risk | Mitigation |
|---|---|
| Separation quality: a cymbal trace, softer strums | The bar is rehearsal. Heard in step 0 before any code; `--other-method minus` as the fallback |
| The longest song needs more memory than the measured one | Measured in step 0 under a 4 GB cap. If tight: a smaller `--segment`, or a length cap on drum removal |
| Installing into the live venv breaks the service | The dry run must show additions only; only the child imports `demucs`; nothing loads until a restart; `pip uninstall` reverses it |
| The weights cache is shared with Singerist, under `~` | A missing cache fails at once and says so; one online run without the offline flag restores it |
| A restart shortly before the wedding | The database changes are additive; undo is revert and restart; a backup is taken first |
| Drumless and full mix drift apart when flipping | Demucs keeps the sample count; both MP3s come from LAME, whose delay is about 25 ms at most, below what a flip can reveal |
