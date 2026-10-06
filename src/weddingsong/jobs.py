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
from pathlib import Path

from . import db
from .analyze import analyze_chords
from .config import Settings
from .ingest import check_url, ingest_staged, ingest_upload, ingest_url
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

        # Reconcile at construction, not at start(): anything still marked
        # pending or running belongs to a previous process that died, and
        # failing it here is safe. Doing it in start() would also fail jobs
        # this process queued between construction and start.
        db.reconcile_orphaned_jobs(self.conn)

    # --- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Begin processing. Idempotent."""
        if self._thread is not None:
            return
        self._stopping.clear()
        self._thread = threading.Thread(
            target=self._run, name="weddingsong-worker", daemon=True
        )
        self._thread.start()

    def stop(self) -> bool:
        """Stop the worker. Returns True if it actually finished.

        A False return means a job is still running - analysis has up to ten
        minutes - and the caller must not tear down anything it is using.
        """
        self._stopping.set()
        self._work.put(None)
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout=15)
        if thread.is_alive():
            return False
        self._thread = None
        return True

    # --- submission ------------------------------------------------------

    @property
    def queue_full(self) -> bool:
        return db.pending_job_count(self.conn) >= self.settings.max_queue

    def _guard_capacity(self) -> None:
        if self.queue_full:
            raise QueueFullError(
                f"{self.settings.max_queue} songs are already queued. Try again shortly."
            )

    def _enqueue_ingested(self, result, filename: str) -> str:
        song_id = db.create_song(self.conn, result.title, "upload", filename)
        db.set_song_analysis(
            self.conn, song_id,
            original_path=str(result.original_path),
            analysis_path=str(result.analysis_path),
            duration_s=result.duration_s,
        )
        return db.create_job(self.conn, song_id)

    def submit_upload(self, data: bytes, filename: str) -> str:
        """Validate and enqueue an upload. Raises IngestError on bad input."""
        with self._lock:
            self._guard_capacity()
            # Validate and write to disk now, so the caller gets a real error
            # rather than a job that fails a minute later.
            result = ingest_upload(data, filename, self.settings.upload_dir)
            job_id = self._enqueue_ingested(result, filename)
        self._work.put(job_id)
        return job_id

    def submit_staged_upload(self, staged: Path, filename: str) -> str:
        """Enqueue a file the HTTP layer already streamed to upload_dir."""
        with self._lock:
            self._guard_capacity()
            result = ingest_staged(staged, filename, self.settings.upload_dir)
            job_id = self._enqueue_ingested(result, filename)
        self._work.put(job_id)
        return job_id

    def submit_url(self, url: str) -> str:
        """Enqueue a URL. The fetch happens on the worker, since it is slow.

        The address is validated here rather than on the worker so a link to
        something local is refused outright, instead of being accepted and
        quietly failing a moment later having consumed a queue slot.
        """
        check_url(url)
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
                self._fail(job_id, None, exc)

    def _discard_files(self, song_id: int, *, keep_original: bool) -> None:
        """Remove the scratch a job leaves behind.

        The analysis WAV is never read again once chords are stored, and it is
        the big one - about 75MB for a 15-minute song. The original is kept
        only when the song is still playable.
        """
        song = db.get_song(self.conn, song_id)
        if song is None:
            return
        paths = [song["analysis_path"]]
        if not keep_original:
            paths.append(song["original_path"])
        for path in paths:
            if path:
                Path(path).unlink(missing_ok=True)

    def _fail(self, job_id: str, song_id: int | None, exc: BaseException) -> None:
        """Record a failure. The song is failed before the job, because clients
        poll the job: by the time one sees 'failed' the song must agree."""
        if song_id is None:
            row = db.get_job(self.conn, job_id)
            song_id = row["song_id"] if row else None
        if song_id is not None:
            # A song that never produced chords cannot be played or charted,
            # so nothing it wrote is worth keeping.
            self._discard_files(song_id, keep_original=False)
            db.set_song_status(self.conn, song_id, "failed")
        db.update_job(self.conn, job_id, status="failed", error=str(exc)[:500])

    def _process(self, job_id: str) -> None:
        job = db.get_job(self.conn, job_id)
        if job is None or job["status"] == "failed":
            return
        song_id = job["song_id"]
        song = db.get_song(self.conn, song_id)
        if song is None:
            return
        try:
            self._run_stages(job_id, song_id, song)
        except Exception as exc:
            # song_id is in scope here, so the failure never depends on being
            # able to re-read the job row.
            self._fail(job_id, song_id, exc)

    def _run_stages(self, job_id: str, song_id: int, song) -> None:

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

        # The analysis WAV has done its job; only the original is still needed.
        self._discard_files(song_id, keep_original=True)

        # Same ordering on success: the song is ready before the job says done.
        db.set_song_status(self.conn, song_id, "ready")
        db.update_job(self.conn, job_id, status="done", stage="done", progress=1.0)
