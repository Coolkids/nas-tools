"""进程内按先到先得的顺序调度完整的 SQLite 写事务。"""

import logging
import os
from collections import deque
from contextlib import contextmanager
from threading import Event, Lock, get_ident
from time import monotonic


class SQLiteQueueError(TimeoutError):
    """写队列已满或等待超时，尚未执行写入。"""


class SQLiteWriteQueue:
    def __init__(self, capacity=256, timeout=60):
        self.capacity = capacity
        self.timeout = timeout
        self._lock = Lock()
        self._waiting = deque()
        self._owner = None
        self._count = self._timeouts = self._rejected = self._peak = 0
        self._seconds = self._max_wait = 0.0
        self._admitted_at = None
        self._recent = deque()

    def owns_slot(self):
        with self._lock:
            return self._owner == get_ident()

    def _trim(self, now):
        while self._recent and self._recent[0][0] <= int(now) - 60:
            self._recent.popleft()

    def _fail(self, reason):
        logging.getLogger(__name__).warning("SQLite 写队列%s，等待数 %d，容量 %d", reason, len(self._waiting), self.capacity)
        raise SQLiteQueueError("SQLite 写队列" + reason)

    def metrics(self):
        with self._lock:
            now = monotonic()
            self._trim(now)
            return dict(sqlite_write_capacity=self.capacity,
                        sqlite_write_last_minute=sum(count for _, count in self._recent),
                        sqlite_write_active_seconds=now - self._admitted_at if self._owner is not None else None,
                        sqlite_write_max_wait_seconds=self._max_wait,
                        sqlite_write_waiting=len(self._waiting),
                        sqlite_write_peak=self._peak,
                        sqlite_write_count=self._count,
                        sqlite_write_wait_seconds=self._seconds,
                        sqlite_write_timeouts=self._timeouts,
                        sqlite_write_rejected=self._rejected)

    def _admit(self, tid, started):
        # 持锁完成交接，计时只统计最外层准入。
        self._owner = tid
        self._count += 1
        self._admitted_at = monotonic()
        wait = self._admitted_at - started
        self._seconds += wait
        self._max_wait = max(self._max_wait, wait)
        self._trim(self._admitted_at)
        # 按秒聚合，避免高吞吐时为每次准入保存时间戳。
        second = int(self._admitted_at)
        if self._recent and self._recent[-1][0] == second:
            self._recent[-1][1] += 1
        else:
            self._recent.append([second, 1])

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
                        self._fail("已满")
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
                        self._fail("等待超时")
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


_file_queues = {}
_registry_lock = Lock()


def file_queue(path):
    """各辅助库按实际文件共用队列，避免不同命名空间竞争同一个文件。"""
    key = os.path.normcase(os.path.realpath(path))
    with _registry_lock:
        if key not in _file_queues:
            _file_queues[key] = SQLiteWriteQueue()
        return _file_queues[key]
