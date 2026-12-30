"""主库写入期限与慢事务监控。只有持有写入资格的线程可以终止事务。"""

import logging
from math import ceil
import os
import sys
from threading import Condition, Thread, get_ident
from time import monotonic

from app.db.sqlite_queue import SQLiteQueueError


logger = logging.getLogger(__name__)


class SQLiteWriteTimeout(TimeoutError):
    """当前写事务超过执行期限。"""


class SQLiteWriteWatch:
    def __init__(self, slow=1, warning=5, congestion=15, timeout=30):
        self.slow = slow
        self.warning = warning
        self.congestion = congestion
        self.timeout = timeout
        self._condition = Condition()
        self._running = False
        self._started = None
        self._owner = None
        self._scope = None
        self._slow_count = self._expired_count = self._deferred = 0
        self._longest = 0.0

    def check_priority(self):
        with self._condition:
            if self._started is not None and monotonic() - self._started >= self.congestion:
                self._deferred += 1
                raise SQLiteQueueError("SQLite 写入拥塞，暂缓本次后台清理")

    def start(self, scope):
        with self._condition:
            if not self._running:
                Thread(target=self._monitor, name="sqlite-write-watch", daemon=True).start()
                self._running = True
            self._started = monotonic()
            self._owner = get_ident()
            self._scope = scope
            self._condition.notify()
            return self._started + self.timeout

    def finish(self):
        with self._condition:
            elapsed = monotonic() - self._started
            self._longest = max(self._longest, elapsed)
            self._slow_count += int(elapsed >= self.slow)
            self._expired_count += int(elapsed >= self.timeout)
            self._started = self._owner = self._scope = None
            self._condition.notify()

    def _monitor(self):
        # 单个按需启动的监控线程，不为每次写入创建定时器。
        previous = None
        while True:
            with self._condition:
                if self._started is None:
                    if not self._condition.wait_for(lambda: self._started is not None, timeout=60):
                        self._running = False
                        return
                if previous != self._started:
                    previous = self._started
                    thresholds = [(self.warning, logging.WARNING), (self.congestion, logging.ERROR),
                                  (self.timeout, logging.ERROR)]
                if not thresholds:
                    self._condition.wait()
                    continue
                limit, level = thresholds[0]
                elapsed = monotonic() - self._started
                if elapsed < limit:
                    self._condition.wait(limit - elapsed)
                    continue
                thresholds.pop(0)
                owner, scope = self._owner, self._scope
            # 只输出文件和行号，避免在日志中泄露 SQL 或参数。
            frame = sys._current_frames().get(owner)
            location = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}" if frame else "未知"
            del frame
            logger.log(level, "SQLite 写入占用 %.2f 秒，线程 %s，入口 %s，位置 %s",
                       elapsed, owner, scope, location)

    def metrics(self):
        with self._condition:
            age = monotonic() - self._started if self._started is not None else 0
            return dict(sqlite_write_slow_count=self._slow_count,
                        sqlite_write_longest_seconds=max(age, self._longest),
                        sqlite_write_execution_timeouts=self._expired_count,
                        sqlite_write_deferred=self._deferred,
                        sqlite_write_congested=age >= self.congestion,
                        sqlite_write_scope=self._scope,
                        sqlite_write_timeout_seconds=self.timeout)


def check_deadline(deadline):
    if deadline is not None and monotonic() >= deadline:
        raise SQLiteWriteTimeout("SQLite 写事务超过执行期限")


def arm_statement(connection, deadline):
    """虚拟机进度回调中断长 SQL，锁等待另用剩余预算限制。"""
    check_deadline(deadline)
    raw = connection.connection.driver_connection
    info = connection.info
    if "sqlite_write_deadline" not in info:
        info["sqlite_original_timeout"] = raw.execute("PRAGMA busy_timeout").fetchone()[0]
        info["sqlite_write_deadline"] = deadline
        raw.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
    remaining = min(info["sqlite_original_timeout"], max(1, ceil((deadline - monotonic()) * 1000)))
    if info.get("sqlite_busy_budget") != remaining:
        raw.execute(f"PRAGMA busy_timeout={remaining}")
        info["sqlite_busy_budget"] = remaining


def disarm(raw, info):
    """归还连接前撤销回调，避免影响回滚、维护或后续只读请求。"""
    deadline = info.pop("sqlite_write_deadline", None)
    if deadline is not None:
        raw.set_progress_handler(None, 0)
        raw.execute(f"PRAGMA busy_timeout={info.pop('sqlite_original_timeout')}")
        info.pop("sqlite_busy_budget", None)
    return deadline
