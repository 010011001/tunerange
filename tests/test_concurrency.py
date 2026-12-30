"""Bounded concurrency: one warm worker, scaled to the configured maximum."""
from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest

from tunerange import db
from tunerange.concurrency import (
    AdaptiveWorkerPool, ConcurrencyGate, HIGH_VOLUME_MESSAGE,
    QUEUE_FULL_MESSAGE, queued_message,
)
from tunerange.config import Settings
from tunerange.private_pipeline import PrivatePipeline
from test_private_pipeline import A, B, FakeStore


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_high_volume_messages_explain_queue_and_wait():
    assert "high volume of requests" in HIGH_VOLUME_MESSAGE
    assert "in the queue" in HIGH_VOLUME_MESSAGE
    assert "start automatically" in HIGH_VOLUME_MESSAGE
    assert "high volume of requests" in QUEUE_FULL_MESSAGE
    assert "queue is full" in QUEUE_FULL_MESSAGE
    assert queued_message() == HIGH_VOLUME_MESSAGE
    assert queued_message(1) == HIGH_VOLUME_MESSAGE
    second = queued_message(2)
    assert "high volume of requests" in second
    assert "#2 in the queue" in second
    assert "start automatically" in second


def test_gate_allows_limited_holders_and_is_reentrant():
    gate = ConcurrencyGate(2)
    assert gate.acquire(timeout=0)
    assert gate.acquire(timeout=0)          # re-entrant, same permit
    assert gate.in_use == 1
    gate.release()
    gate.release()
    assert gate.in_use == 0

    held = threading.Event()
    release = threading.Event()
    acquired = []

    def holder(name):
        assert gate.acquire(timeout=2)
        acquired.append(name)
        held.set()
        release.wait(5)
        gate.release()

    threads = [threading.Thread(target=holder, args=(str(i),)) for i in range(2)]
    for thread in threads:
        thread.start()
    assert held.wait(2)
    assert wait_for(lambda: len(acquired) == 2)
    assert gate.in_use == 2
    assert not gate.acquire(timeout=0.05)
    release.set()
    for thread in threads:
        thread.join(2)
    assert gate.in_use == 0


def test_adaptive_pool_starts_one_then_scales_to_max_and_retires_extra():
    lock = threading.Lock()
    active = started = completed = max_active = 0
    release = threading.Event()

    def handler(_item):
        nonlocal active, started, completed, max_active
        with lock:
            active += 1
            started += 1
            max_active = max(max_active, active)
        release.wait(5)
        with lock:
            active -= 1
            completed += 1

    pool = AdaptiveWorkerPool(
        handler, max_workers=2, min_workers=1, name="test-worker", idle_timeout=0.15
    )
    pool.start()
    assert wait_for(lambda: pool.worker_count == 1)
    for i in range(4):
        pool.submit(i)
    assert wait_for(lambda: started == 2)
    time.sleep(0.1)
    assert max_active == 2, "the pool must respect its configured maximum"
    assert pool.worker_count == 2, "backlog wakes a second worker"
    release.set()
    assert wait_for(lambda: completed == 4)
    assert wait_for(lambda: pool.worker_count == 1, timeout=3), "extra worker retires when idle"
    assert pool.stop()


def test_private_pipeline_uses_configured_concurrency(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, max_concurrency=2)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    pipe = PrivatePipeline(conn, settings, FakeStore(), True)
    for user in (A, B):
        task, _new = pipe.reserve_url(
            user, str(uuid4()), "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        )
        assert task["status"] == "queued"

    lock = threading.Lock()
    active = max_active = 0
    both_started = threading.Event()
    release = threading.Event()

    def fake_process(task):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            if active == 2:
                both_started.set()
        release.wait(5)
        with db._write_lock, pipe.conn:
            pipe.conn.execute(
                "UPDATE private_tasks SET status='done',updated_at=updated_at WHERE id=?",
                (task["id"],),
            )
        with lock:
            active -= 1

    monkeypatch.setattr(pipe, "_process", fake_process)
    try:
        pipe.start()
        assert both_started.wait(3)
        assert max_active == 2
        release.set()
        assert wait_for(
            lambda: conn.execute(
                "SELECT count(*) FROM private_tasks WHERE status='done'"
            ).fetchone()[0] == 2
        )
        assert pipe.stop()
    finally:
        release.set()
        pipe.stop()
        conn.close()


def test_private_pipeline_respects_a_one_worker_ceiling(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path, max_concurrency=1)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    pipe = PrivatePipeline(conn, settings, FakeStore(), True)
    for user in (A, B):
        task, _new = pipe.reserve_url(
            user, str(uuid4()), "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        )
        assert task["status"] == "queued"

    lock = threading.Lock()
    active = max_active = started = 0
    release = threading.Event()

    def fake_process(task):
        nonlocal active, max_active, started
        with lock:
            active += 1
            started += 1
            max_active = max(max_active, active)
        release.wait(5)
        with db._write_lock, pipe.conn:
            pipe.conn.execute(
                "UPDATE private_tasks SET status='done',updated_at=updated_at WHERE id=?",
                (task["id"],),
            )
        with lock:
            active -= 1

    monkeypatch.setattr(pipe, "_process", fake_process)
    try:
        pipe.start()
        assert wait_for(lambda: started == 1)
        time.sleep(0.15)
        assert max_active == 1
        release.set()
        assert wait_for(
            lambda: conn.execute(
                "SELECT count(*) FROM private_tasks WHERE status='done'"
            ).fetchone()[0] == 2
        )
        assert pipe.stop()
    finally:
        release.set()
        pipe.stop()
        conn.close()

def test_pool_holds_items_until_start_and_one_job_stays_on_one_worker():
    lock = threading.Lock()
    calls = []
    active = max_active = 0
    started = threading.Event()
    release = threading.Event()

    def handler(item):
        nonlocal active, max_active
        with lock:
            calls.append(item)
            active += 1
            max_active = max(max_active, active)
            started.set()
        release.wait(5)
        with lock:
            active -= 1

    pool = AdaptiveWorkerPool(
        handler, max_workers=2, min_workers=1, name="hold-worker", idle_timeout=0.1
    )
    pool.submit("one")
    time.sleep(0.1)
    assert calls == [] and pool.pending_count == 1 and pool.worker_count == 0
    pool.start()
    try:
        assert started.wait(2)
        time.sleep(0.15)
        assert calls == ["one"]
        assert max_active == 1
        assert pool.worker_count == 1, "a single job must keep the one warm worker"
        release.set()
        assert wait_for(lambda: pool.active_count == 0)
    finally:
        release.set()
        assert pool.stop()


def test_minimum_worker_survives_idle_timeout_without_fake_work():
    calls = []
    pool = AdaptiveWorkerPool(
        calls.append, max_workers=2, min_workers=1, name="idle-worker", idle_timeout=0.05
    )
    pool.start()
    try:
        time.sleep(0.2)
        assert calls == []
        assert pool.worker_count == 1
        pool.submit("x")
        assert wait_for(lambda: calls == ["x"])
    finally:
        assert pool.stop()

def test_private_alignment_runs_through_the_worker_pool(tmp_path, monkeypatch):
    from tunerange import alignment

    settings = Settings(data_dir=tmp_path, max_concurrency=2)
    settings.ensure_dirs()
    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    pipe = PrivatePipeline(conn, settings, FakeStore(), True)
    task, _new = pipe.reserve_import(A, str(uuid4()), "song.mp3", 4)
    path = tmp_path / "song.mp3"
    path.write_bytes(b"inert audio")
    pipe._store_media(task, path, "mp3", None, int(time.time()) + 300)
    with db._write_lock, conn:
        conn.execute("UPDATE private_tasks SET status='done' WHERE id=?", (task["id"],))
        conn.execute("UPDATE songs SET status='ready' WHERE id=?", (task["song_id"],))
    public = pipe.task_view(A, task["id"])["song_id"]
    monkeypatch.setattr(alignment, "available", lambda _: True)
    monkeypatch.setattr(pipe, "_prepare_audio", lambda *args: 8.0)
    monkeypatch.setattr(
        alignment, "align_locally", lambda *args: {"lines": [{"text": "Alpha beta"}]}
    )
    view = pipe.reserve_alignment(
        A, public, "Alpha beta", "auto", True
    )
    assert view["status"] == "queued"
    try:
        pipe.start()
        assert wait_for(
            lambda: pipe.alignment_view(A, public)["status"] == "done", timeout=5
        )
    finally:
        pipe.stop()
        conn.close()

