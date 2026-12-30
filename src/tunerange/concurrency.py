"""Bounded, adaptive concurrency for CPU- and memory-heavy work.

The service runs as one process on one host. There is no Celery/Redis worker
fleet to coordinate: SQLite is the durable queue, and this module supplies the
two pieces a small worker pool needs in-process.

* ``ConcurrencyGate`` is a re-entrant, bounded semaphore. Heavy operations
  (analysis, separation, pitch shifting, alignment) share one gate, so the
  number of expensive jobs running at once is bounded no matter which queue
  they came from.
* ``AdaptiveWorkerPool`` starts with one idle worker and grows on demand up
  to its configured maximum when work is waiting. Extra workers retire after
  an idle period, leaving one warm worker. That is the single-host equivalent
  of scaling a worker deployment from one replica to two when the queue
  backs up.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque

log = logging.getLogger(__name__)

# Shown whenever work is accepted but has to wait for a heavy worker, and when
# the bounded queue has no room left. Keep the wording explicit: a user should
# know the wait is expected and that their request is not lost.
HIGH_VOLUME_MESSAGE = (
    "There's a high volume of requests at the moment. Please wait — your "
    "request is in the queue and will start automatically."
)
QUEUE_FULL_MESSAGE = (
    "There's a high volume of requests at the moment and the queue is full. "
    "Please wait a moment and try again."
)


def queued_message(position: int | None = None) -> str:
    if position and position > 1:
        return (
            f"There's a high volume of requests at the moment. You are #{position} "
            "in the queue — please wait; your request will start automatically."
        )
    return HIGH_VOLUME_MESSAGE


class ConcurrencyGate:
    """A re-entrant lock with a configurable number of shared permits.

    Re-entrancy matters because a private task holds the gate for the whole
    workflow and may call ``render_shifted`` internally. A thread that already
    holds a permit must not consume a second one or deadlock against itself.
    """

    def __init__(self, limit: int = 1) -> None:
        self._cond = threading.Condition()
        self._limit = max(1, int(limit))
        self._used = 0
        self._holders: dict[int, int] = {}

    @property
    def limit(self) -> int:
        with self._cond:
            return self._limit

    @property
    def in_use(self) -> int:
        with self._cond:
            return self._used

    def configure(self, limit: int) -> None:
        with self._cond:
            self._limit = max(1, int(limit))
            self._cond.notify_all()

    def acquire(self, timeout: float | None = None) -> bool:
        ident = threading.get_ident()
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            if ident in self._holders:
                self._holders[ident] += 1
                return True
            if self._used < self._limit:
                self._holders[ident] = 1
                self._used += 1
                return True
            while self._used >= self._limit:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
            self._holders[ident] = 1
            self._used += 1
            return True

    def release(self) -> None:
        ident = threading.get_ident()
        with self._cond:
            depth = self._holders.get(ident)
            if not depth:
                raise RuntimeError("release unlocked ConcurrencyGate")
            if depth > 1:
                self._holders[ident] = depth - 1
            else:
                del self._holders[ident]
                self._used -= 1
                self._cond.notify_all()

    def __enter__(self) -> "ConcurrencyGate":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class AdaptiveWorkerPool:
    """One warm worker, scaling up to ``max_workers`` while work is queued."""

    def __init__(
        self,
        handler,
        *,
        max_workers: int = 1,
        min_workers: int = 1,
        name: str = "worker",
        idle_timeout: float = 60.0,
    ) -> None:
        self._handler = handler
        self._max = max(1, int(max_workers))
        self._min = max(1, min(int(min_workers), self._max))
        self._name = name
        self._idle_timeout = max(0.05, float(idle_timeout))
        self._cond = threading.Condition()
        self._items: deque = deque()
        self._workers: set[threading.Thread] = set()
        self._idle = 0
        self._starting = 0
        self._active = 0
        self._started = False
        self._stopping = False
        self._next_id = 0

    @property
    def max_workers(self) -> int:
        return self._max

    @property
    def worker_count(self) -> int:
        with self._cond:
            return len(self._workers)

    @property
    def active_count(self) -> int:
        with self._cond:
            return self._active

    @property
    def pending_count(self) -> int:
        with self._cond:
            return len(self._items)

    def start(self) -> None:
        with self._cond:
            self._stopping = False
            self._started = True
            # Default is one warm worker; bursts scale on submit. Pending
            # work submitted before start() drains on that worker.
            while len(self._workers) < self._min:
                self._spawn_locked()

    def submit(self, item) -> None:
        with self._cond:
            if self._stopping:
                raise RuntimeError(f"{self._name} pool is stopping")
            self._items.append(item)
            # Work must not run before start(): the queue is durable and tests
            # (and shutdown) rely on submissions staying pending until then.
            if self._started:
                self._scale_locked()
            self._cond.notify()

    def _scale_locked(self) -> None:
        if self._stopping or not self._started:
            return
        # Workers that are idle or still starting are ready to pick up pending
        # items. Counting a just-spawned worker as active would over-scale on
        # the very first submission.
        available = self._idle + self._starting
        shortage = len(self._items) - available
        if shortage <= 0:
            return
        room = self._max - len(self._workers)
        for _ in range(min(shortage, room)):
            self._spawn_locked()

    def _spawn_locked(self) -> None:
        self._next_id += 1
        thread = threading.Thread(
            target=self._worker_loop,
            name=f"{self._name}-{self._next_id}",
            daemon=True,
        )
        self._workers.add(thread)
        self._starting += 1
        thread.start()

    def _worker_loop(self) -> None:
        current = threading.current_thread()
        first = True
        while True:
            item = None
            with self._cond:
                if first:
                    self._starting -= 1
                    first = False
                while True:
                    if self._stopping:
                        self._workers.discard(current)
                        self._cond.notify_all()
                        return
                    if self._items:
                        item = self._items.popleft()
                        self._active += 1
                        break
                    over_min = len(self._workers) > self._min
                    deadline = (
                        time.monotonic() + self._idle_timeout if over_min else None
                    )
                    self._idle += 1
                    try:
                        while not self._stopping and not self._items:
                            if deadline is None:
                                self._cond.wait()
                            else:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                self._cond.wait(remaining)
                    finally:
                        self._idle -= 1
                    if not self._stopping and not self._items:
                        if len(self._workers) > self._min:
                            self._workers.discard(current)
                            self._cond.notify_all()
                            return
                        # Another extra worker retired first and this is now the
                        # warm minimum worker; wait without a deadline.
                        continue
                    # Woken by an item or a stop; re-check at the top.
            try:
                self._handler(item)
            except Exception:
                log.exception("%s worker failed on queued item", self._name)
            finally:
                with self._cond:
                    self._active -= 1
                    self._cond.notify_all()

    def stop(self, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            self._started = False
            self._stopping = True
            workers = list(self._workers)
            self._cond.notify_all()
        for worker in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(remaining)
        return not any(worker.is_alive() for worker in workers)
