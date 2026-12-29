"""Process-local FIFO admission for complete SQLite write transactions."""

from collections import deque
from contextlib import contextmanager
from threading import Event, Lock, get_ident
from time import monotonic


class SQLiteWriteQueue:
    def __init__(self, capacity=256, timeout=60):
        self.capacity = capacity
        self.timeout = timeout
        self._lock = Lock()
        self._waiting = deque()
        self._owner = None
        self._count = self._timeouts = self._rejected = self._peak = 0
        self._seconds = 0.0

    def metrics(self):
        with self._lock:
            return dict(sqlite_write_waiting=len(self._waiting),
                        sqlite_write_peak=self._peak,
                        sqlite_write_count=self._count,
                        sqlite_write_wait_seconds=self._seconds,
                        sqlite_write_timeouts=self._timeouts,
                        sqlite_write_rejected=self._rejected)

    def _admit(self, tid, started):
        # Called under _lock, together with the handoff or immediate admission.
        self._owner = tid
        self._count += 1
        self._seconds += monotonic() - started

    @contextmanager
    def enter(self):
        tid = get_ident()
        started = monotonic()
        ticket = None
        with self._lock:
            nested = self._owner == tid
            if not nested:
                if self._owner is None and not self._waiting:
                    self._admit(tid, started)
                else:
                    if len(self._waiting) >= self.capacity:
                        self._rejected += 1
                        raise TimeoutError("SQLite write queue full")
                    ticket = Event()
                    self._waiting.append(ticket)
                    self._peak = max(self._peak, len(self._waiting))
        if nested:
            yield
            return
        try:
            if ticket is not None:
                ready = ticket.wait(self.timeout)
                with self._lock:
                    if not ready:
                        self._timeouts += 1
                        raise TimeoutError("SQLite write queue timeout")
                    self._waiting.popleft()
                    self._admit(tid, started)
            yield
        finally:
            with self._lock:
                if self._owner == tid:
                    self._owner = None
                elif ticket in self._waiting:
                    self._waiting.remove(ticket)
                if self._owner is None and self._waiting:
                    self._waiting[0].set()
