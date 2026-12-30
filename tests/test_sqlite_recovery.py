"""验证 FIFO 交接、期限、失败清理和整笔事务重试。"""

import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from app.db.sqlite_queue import SQLiteQueueError, SQLiteWriteQueue


def wait_until(predicate):
    limit = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < limit
        time.sleep(.001)


@pytest.mark.parametrize("timeout", [False, True])
def test_handoff(timeout):
    queue = SQLiteWriteQueue()
    paused, resume = threading.Event(), threading.Event()
    order = []

    class DelayedTicket(threading.Event):
        def wait(self, seconds):
            assert super().wait(5)
            # 精确停在已通知但尚未取得队列锁的位置，也模拟超时与通知相撞。
            paused.set()
            assert resume.wait(5)
            return not timeout

    def write(name):
        with queue.enter():
            assert queue.owns_slot()
            order.append(name)

    with ThreadPoolExecutor(3) as pool:
        with queue.enter():
            with patch("app.db.sqlite_queue.Event", DelayedTicket):
                first = pool.submit(write, "B")
                wait_until(lambda: queue.metrics()["sqlite_write_waiting"] == 1)
            second = pool.submit(write, "C")
            wait_until(lambda: queue.metrics()["sqlite_write_waiting"] == 2)
        assert paused.wait(5)
        last = pool.submit(write, "E")
        wait_until(lambda: queue.metrics()["sqlite_write_waiting"] == 3)
        assert order == []
        resume.set()
        if timeout:
            with pytest.raises(SQLiteQueueError):
                first.result(5)
        else:
            first.result(5)
        second.result(5)
        last.result(5)
    assert order == (["C", "E"] if timeout else ["B", "C", "E"])
    assert queue.metrics()["sqlite_write_waiting"] == 0


def test_recovery(tmp_path):
    # 数据库管理器依赖全局配置，单独进程确保不接触本地配置。
    config = tmp_path / "config.yaml"
    config.write_text("app: {}\npt: {}\nmedia: {}\ndatabase:\n  type: sqlite\n")
    subprocess.run([sys.executable, "-m", "tests.test_sqlite_recovery"],
                   cwd=Path(__file__).resolve().parents[1], timeout=40, check=True,
                   env={**os.environ, "NASTOOL_CONFIG": str(config)})


def exercise():
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError
    from app.db import DATABASE as db
    from app.db.models import SYSTEMDICT
    from app.db.sqlite_watch import SQLiteWriteTimeout, SQLiteWriteWatch

    assert Path(db.engine.url.database).is_relative_to(Path(os.environ["NASTOOL_CONFIG"]).parent)
    SYSTEMDICT.__table__.create(db.engine)
    db._watch = SQLiteWriteWatch(.01, .02, .04, .15)

    def add(session, key):
        session.add(SYSTEMDICT(TYPE="test", KEY=key, VALUE="1"))
        session.flush()

    def keys():
        with db.read_transaction() as reader:
            return {row.KEY for row in reader.query(SYSTEMDICT)}

    def insert(key, background=False):
        try:
            with db.transaction(background=background) as session:
                add(session, key)
        finally:
            db.close_session()

    with ThreadPoolExecutor(2) as pool:
        with pytest.raises(SQLiteWriteTimeout):
            with db.transaction() as session:
                add(session, "expired")
                wait_until(lambda: db.metrics()["sqlite_write_congested"])
                with pytest.raises(SQLiteQueueError):
                    pool.submit(insert, "cleanup", True).result(2)
                next_job = pool.submit(insert, "next")
                wait_until(lambda: db.metrics()["sqlite_write_waiting"] == 1)
                time.sleep(.17)
                assert not next_job.done()
        next_job.result(3)
    assert keys() == {"next"}
    assert db.metrics()["sqlite_write_deferred"] == 1
    assert not db.metrics()["sqlite_write_congested"]
    insert("resumed", True)

    slow = "WITH RECURSIVE n(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM n WHERE i<100000000) "
    for sql in [slow + "SELECT sum(i) FROM n",
                slow + "UPDATE SYSTEM_DICT SET VALUE=(SELECT sum(i) FROM n)"]:
        with pytest.raises(SQLiteWriteTimeout):
            with db.transaction() as session:
                add(session, "slow")
                session.execute(text(sql))
        assert keys() == {"next", "resumed"}
    assert db.metrics()["sqlite_write_execution_timeouts"] == 3
    with db.engine.connect() as con:
        assert con.exec_driver_sql("PRAGMA busy_timeout").scalar() == 60000

    # 独立连接持有物理写锁，验证锁等待也受剩余预算限制。
    external = sqlite3.connect(db.engine.url.database)
    try:
        external.execute("BEGIN IMMEDIATE")
        with pytest.raises(SQLiteWriteTimeout):
            insert("locked")
    finally:
        external.close()
    assert "locked" not in keys()
    db._watch.timeout = 5
    with patch.object(db.session, "rollback", side_effect=RuntimeError("回滚失败")):
        with pytest.raises(RuntimeError, match="废弃"):
            with db.transaction() as session:
                add(session, "rollback-failure")
                raise ValueError
    assert db.metrics()["sqlite_write_rollback_failures"] == 1
    assert "rollback-failure" not in keys()
    insert("after-invalidate")

    def busy():
        return OperationalError("test", {}, Exception("database is locked"))

    with patch.object(db.session, "commit", side_effect=busy()) as commit:
        with pytest.raises(OperationalError):
            db.run_transaction(lambda s: add(s, "commit-failure"), retry_safe=True)
        assert commit.call_count == 1
    assert "commit-failure" not in keys()

    calls = []

    def write(session):
        keys_before = {row.KEY for row in session.query(SYSTEMDICT)}
        calls.append(keys_before)
        if len(calls) == 1:
            # 在读快照建立后模拟外部进程提交，制造真实 SQLITE_BUSY_SNAPSHOT。
            external = sqlite3.connect(db.engine.url.database)
            try:
                external.execute("UPDATE SYSTEM_DICT SET VALUE='changed' WHERE KEY='next'")
                external.commit()
            finally:
                external.close()
        add(session, "retry")
        assert "other" in keys_before
        return "done"

    def backoff(seconds):
        assert seconds == .5 and not db._writes.owns_slot()
        insert("other")

    with patch("app.db.manager.time.sleep", backoff):
        assert db.run_transaction(write, retry_safe=True) == "done"
    assert len(calls) == 2 and "retry" not in calls[1]
    assert db.metrics()["sqlite_busy_snapshot_errors"] == 1
    assert db.metrics()["retries"] == 1
    def unsafe(session):
        raise busy()

    with pytest.raises(OperationalError):
        db.run_transaction(unsafe)
    assert db.metrics()["retries"] == 1
    assert db.metrics()["sqlite_write_waiting"] == db.metrics()["pool_checked_out"] == 0
    assert db.metrics()["sqlite_write_active_seconds"] is None
    # 即使回滚和失效处理同时失败，也不放行下一笔业务写入。
    with patch.object(db.session, "rollback", side_effect=ValueError), \
            patch.object(db.session, "invalidate", side_effect=OSError):
        with pytest.raises(OSError):
            with db.transaction() as session:
                add(session, "uncertain")
                raise RuntimeError
    assert db.metrics()["sqlite_write_fault"]
    with ThreadPoolExecutor(1) as pool:
        with pytest.raises(RuntimeError, match="无法确认"):
            pool.submit(insert, "must-not-run").result(3)
    db.close_session()
    assert not ({"uncertain", "must-not-run"} & keys())
    db.dispose()


if __name__ == "__main__":
    exercise()
