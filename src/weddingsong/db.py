"""SQLite persistence.

Chords are stored as pitch-class integers plus a quality string, never as
display text - that is what lets transposition stay arithmetic. `label_raw`
is kept alongside purely so a questionable chart can be traced back to what
the model actually said.
"""
from __future__ import annotations

import functools
import sqlite3
import threading
import uuid
from pathlib import Path

from .theory.chords import Chord, ChordSegment
from .theory.notes import Key, format_key, parse_key

# One connection is shared by the worker thread and every HTTP handler.
# SQLite serialises at the C level so the file cannot corrupt, but the
# *transaction* is shared: each helper ends in commit(), so a commit from one
# thread publishes whatever another thread has pending. That is how
# save_chords - DELETE then INSERT then commit - could have its DELETE
# committed alone, leaving a reader looking at a song with no chords.
_write_lock = threading.RLock()


def _serialised(fn):
    """Serialise one access to the shared connection.

    Reads take the lock as well as writes. A reader on the *same* connection
    sees that connection's uncommitted statements, so without this a reader
    can land between save_chords' DELETE and its INSERT and observe a song
    with no chords - reproduced 37 times in a few seconds before this existed.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _write_lock:
            return fn(*args, **kwargs)
    return wrapper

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
    position        INTEGER,
    drumless_path   TEXT,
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

CREATE TABLE IF NOT EXISTS sheets (
    song_id    INTEGER PRIMARY KEY REFERENCES songs(id) ON DELETE CASCADE,
    text       TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS jobs (
    id         TEXT    PRIMARY KEY,
    song_id    INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    kind       TEXT    NOT NULL DEFAULT 'analysis',
    stage      TEXT    NOT NULL DEFAULT 'queued',
    status     TEXT    NOT NULL DEFAULT 'pending',
    progress   REAL    NOT NULL DEFAULT 0.0,
    error      TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS drumless_renders (
    song_id    INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    semitones  INTEGER NOT NULL,
    path       TEXT    NOT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (song_id, semitones)
);
"""

ACTIVE_STATUSES = ("pending", "running")
JOB_KINDS = ("analysis", "drumless")


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(songs)")}
    if "position" not in columns:
        # Databases made before songs had a set order.
        conn.execute("ALTER TABLE songs ADD COLUMN position INTEGER")
    if "drumless_path" not in columns:
        # Databases made before a song could be heard without its drums.
        conn.execute("ALTER TABLE songs ADD COLUMN drumless_path TEXT")
    job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    if "kind" not in job_columns:
        conn.execute("ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'analysis'")
    conn.commit()


# --- songs ---------------------------------------------------------------

@_serialised
def create_song(conn: sqlite3.Connection, title: str, source_kind: str,
                source_ref: str | None) -> int:
    cur = conn.execute(
        "INSERT INTO songs (title, source_kind, source_ref) VALUES (?, ?, ?)",
        (title, source_kind, source_ref),
    )
    conn.commit()
    return int(cur.lastrowid)


@_serialised
def set_song_analysis(conn: sqlite3.Connection, song_id: int, *, original_path: str,
                      analysis_path: str, duration_s: float) -> None:
    conn.execute(
        "UPDATE songs SET original_path = ?, analysis_path = ?, duration_s = ? WHERE id = ?",
        (original_path, analysis_path, duration_s, song_id),
    )
    conn.commit()


@_serialised
def set_song_status(conn: sqlite3.Connection, song_id: int, status: str) -> None:
    conn.execute("UPDATE songs SET status = ? WHERE id = ?", (status, song_id))
    conn.commit()


@_serialised
def get_song(conn: sqlite3.Connection, song_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM songs WHERE id = ?", (song_id,)).fetchone()


@_serialised
def list_songs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Songs with a set position first, in that order; then the rest, newest first."""
    return conn.execute(
        "SELECT * FROM songs"
        " ORDER BY position IS NULL, position, created_at DESC, id DESC"
    ).fetchall()


@_serialised
def set_song_title(conn: sqlite3.Connection, song_id: int, title: str) -> None:
    conn.execute("UPDATE songs SET title = ? WHERE id = ?", (title, song_id))
    conn.commit()


@_serialised
def set_song_position(conn: sqlite3.Connection, song_id: int, position: int | None) -> None:
    conn.execute("UPDATE songs SET position = ? WHERE id = ?", (position, song_id))
    conn.commit()


@_serialised
def delete_song(conn: sqlite3.Connection, song_id: int) -> None:
    conn.execute("DELETE FROM songs WHERE id = ?", (song_id,))
    conn.commit()


# --- keys ----------------------------------------------------------------

@_serialised
def set_detected_key(conn: sqlite3.Connection, song_id: int, key: Key | None,
                     confidence: float) -> None:
    conn.execute(
        "UPDATE songs SET detected_key = ?, key_confidence = ? WHERE id = ?",
        (format_key(key) if key else None, confidence, song_id),
    )
    conn.commit()


@_serialised
def set_key_override(conn: sqlite3.Connection, song_id: int, key: Key | None) -> None:
    conn.execute(
        "UPDATE songs SET key_override = ? WHERE id = ?",
        (format_key(key) if key else None, song_id),
    )
    conn.commit()


@_serialised
def effective_key(conn: sqlite3.Connection, song_id: int) -> Key | None:
    row = get_song(conn, song_id)
    if row is None:
        return None
    text = row["key_override"] or row["detected_key"]
    return parse_key(text) if text else None


# --- chords --------------------------------------------------------------

@_serialised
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


@_serialised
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

@_serialised
def cache_render(conn: sqlite3.Connection, song_id: int, semitones: int, path: str) -> None:
    conn.execute(
        "INSERT INTO renders (song_id, semitones, path) VALUES (?, ?, ?)"
        " ON CONFLICT(song_id, semitones) DO UPDATE SET path = excluded.path",
        (song_id, semitones, path),
    )
    conn.commit()


@_serialised
def find_render(conn: sqlite3.Connection, song_id: int, semitones: int) -> str | None:
    row = conn.execute(
        "SELECT path FROM renders WHERE song_id = ? AND semitones = ?",
        (song_id, semitones),
    ).fetchone()
    return row["path"] if row else None


# --- drumless versions ---------------------------------------------------

@_serialised
def set_drumless(conn: sqlite3.Connection, song_id: int, path: str | None) -> None:
    """Record a song's drumless version (None: it has none).

    Every key made from the previous version is forgotten in the same
    transaction: served under the new version's name it would play the old
    audio.
    """
    conn.execute("DELETE FROM drumless_renders WHERE song_id = ?", (song_id,))
    conn.execute("UPDATE songs SET drumless_path = ? WHERE id = ?", (path, song_id))
    conn.commit()


@_serialised
def cache_drumless_render(conn: sqlite3.Connection, song_id: int, semitones: int,
                          path: str) -> None:
    conn.execute(
        "INSERT INTO drumless_renders (song_id, semitones, path) VALUES (?, ?, ?)"
        " ON CONFLICT(song_id, semitones) DO UPDATE SET path = excluded.path",
        (song_id, semitones, path),
    )
    conn.commit()


@_serialised
def find_drumless_render(conn: sqlite3.Connection, song_id: int,
                         semitones: int) -> str | None:
    row = conn.execute(
        "SELECT path FROM drumless_renders WHERE song_id = ? AND semitones = ?",
        (song_id, semitones),
    ).fetchone()
    return row["path"] if row else None


@_serialised
def list_drumless_renders(conn: sqlite3.Connection, song_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT path FROM drumless_renders WHERE song_id = ? ORDER BY semitones",
        (song_id,),
    ).fetchall()
    return [r["path"] for r in rows]


@_serialised
def has_active_drumless_job(conn: sqlite3.Connection, song_id: int) -> bool:
    placeholders = ", ".join("?" * len(ACTIVE_STATUSES))
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE song_id = ? AND kind = 'drumless'"
        f" AND status IN ({placeholders}) LIMIT 1",
        (song_id, *ACTIVE_STATUSES),
    ).fetchone()
    return row is not None


# --- sheets --------------------------------------------------------------

@_serialised
def save_sheet(conn: sqlite3.Connection, song_id: int, text: str) -> None:
    conn.execute(
        "INSERT INTO sheets (song_id, text) VALUES (?, ?)"
        " ON CONFLICT(song_id) DO UPDATE SET text = excluded.text,"
        " created_at = datetime('now')",
        (song_id, text),
    )
    conn.commit()


@_serialised
def get_sheet(conn: sqlite3.Connection, song_id: int) -> str | None:
    row = conn.execute(
        "SELECT text FROM sheets WHERE song_id = ?", (song_id,)
    ).fetchone()
    return row["text"] if row else None


@_serialised
def delete_sheet(conn: sqlite3.Connection, song_id: int) -> None:
    conn.execute("DELETE FROM sheets WHERE song_id = ?", (song_id,))
    conn.commit()


# --- jobs ----------------------------------------------------------------

@_serialised
def create_job(conn: sqlite3.Connection, song_id: int, kind: str = "analysis") -> str:
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind: {kind!r}")
    job_id = uuid.uuid4().hex
    conn.execute("INSERT INTO jobs (id, song_id, kind) VALUES (?, ?, ?)",
                 (job_id, song_id, kind))
    conn.commit()
    return job_id


@_serialised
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


@_serialised
def get_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


@_serialised
def pending_job_count(conn: sqlite3.Connection) -> int:
    placeholders = ", ".join("?" * len(ACTIVE_STATUSES))
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM jobs WHERE status IN ({placeholders})",
        ACTIVE_STATUSES,
    ).fetchone()
    return int(row["n"])


@_serialised
def reconcile_orphaned_jobs(conn: sqlite3.Connection) -> int:
    """Fail jobs left mid-flight by a crash or an OOM kill.

    Without this a killed job stays 'running' forever, the queue never drains
    and the UI spins on a job nothing is working on.

    The song row is failed alongside it: `_process` marks both as running, so
    reconciling only the job would leave every interrupted song reported as
    'running' for good.
    """
    placeholders = ", ".join("?" * len(ACTIVE_STATUSES))
    cur = conn.execute(
        "UPDATE jobs SET status = 'failed',"
        " error = 'Interrupted: the service restarted while this job was running',"
        " updated_at = datetime('now')"
        f" WHERE status IN ({placeholders})",
        ACTIVE_STATUSES,
    )
    conn.execute(
        f"UPDATE songs SET status = 'failed' WHERE status IN ({placeholders})",
        ACTIVE_STATUSES,
    )
    conn.commit()
    return cur.rowcount
