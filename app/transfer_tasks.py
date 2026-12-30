"""文件整理任务与跨进程路径占用。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from config import Config


@dataclass
class TaskExecution:
    task_id: str
    current_file: str | None = None
    writes: int = 0
    attachments: frozenset[str] = frozenset()


active_task = ContextVar("active_transfer_task", default=None)
executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="file-transfer")


class PathConflict(ValueError):
    pass


@contextmanager
def database(write=False):
    from app.db.sqlite_queue import file_queue

    path = os.path.join(Config().get_config_path(), "transfer-tasks.sqlite3")
    with file_queue(path).enter(), _task_connection(path, write) as connection:
        yield connection


@contextmanager
def _task_connection(path, write):
    connection = sqlite3.connect(path, timeout=15)
    try:
        connection.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, actor TEXT, nonce TEXT, params TEXT, state TEXT,
            revision INTEGER DEFAULT 1, progress REAL, message TEXT, pid INTEGER,
            failed_path TEXT, source_directory TEXT,
            UNIQUE(actor, nonce))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS reservations (
            task TEXT, path TEXT, subtree INTEGER, identity TEXT)""")
        if write:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    finally:
        connection.close()


def canonical(path):
    return os.path.normcase(os.path.realpath(path))


def identity(path):
    try:
        info = os.stat(path)
        return f"{info.st_dev}:{info.st_ino}"
    except FileNotFoundError:
        return None


def reserve(connection, task, path, subtree):
    inode = identity(path)
    for other, existing, directory, existing_inode in connection.execute(
            """SELECT r.task,r.path,r.subtree,r.identity FROM reservations r
               LEFT JOIN tasks t ON t.id=r.task
               WHERE r.task != ? AND (t.id IS NULL OR t.state IN ('queued','running'))""", (task,)):
        try:
            ancestor = os.path.commonpath([path, existing])
        except ValueError:
            ancestor = None
        if (path == existing or (inode is not None and inode == existing_inode)
                or (subtree and ancestor == path) or (directory and ancestor == existing)):
            raise PathConflict("该路径与正在整理的文件或目录重叠")
    connection.execute("INSERT INTO reservations VALUES (?,?,?,?)", (task, path, subtree, inode))


def submit(actor, nonce, params, execute):
    payload = json.dumps(params, sort_keys=True, ensure_ascii=False)
    with database(True) as connection:
        recover_interrupted(connection)
        previous = connection.execute("SELECT id,params FROM tasks WHERE actor=? AND nonce=?", (actor, nonce)).fetchone()
        if previous:
            if previous[1] != payload:
                raise PathConflict("请求编号已用于另一项整理任务")
            return previous[0]
        task = uuid4().hex
        source = params["inpath"]
        reserve(connection, task, source, os.path.isdir(source))
        if params.get("outpath"):
            target = params["outpath"]
            if target == source or (os.path.isdir(source)
                    and os.path.splitdrive(source)[0] == os.path.splitdrive(target)[0]
                    and os.path.commonpath([source, target]) == source):
                raise PathConflict("目标目录不能位于来源目录内")
        connection.execute("""INSERT INTO tasks (id,actor,nonce,params,state,pid,source_directory)
            VALUES (?,?,?,?,?,?,?)""", (task, actor, nonce, payload, "queued", os.getpid(),
                                       source if os.path.isdir(source) else os.path.dirname(source)))
    executor.submit(run, task, params, execute)
    return task


def report(value=None, message=None):
    task = active_task.get()
    if task:
        with database(True) as connection:
            connection.execute("""UPDATE tasks SET revision=revision+1,
                progress=COALESCE(?,progress),message=COALESCE(?,message) WHERE id=?""",
                               (value, message, task.task_id))


def run(task, params, execute):
    execution = TaskExecution(task)
    token = active_task.set(execution)
    state, message = "failed", "整理中断，请回来源目录核对"
    try:
        while True:
            with database(True) as connection:
                recover_interrupted(connection)
                running = connection.execute("SELECT COUNT(*) FROM tasks WHERE state='running'").fetchone()[0]
                if running < 2:
                    source_identity = connection.execute(
                        "SELECT identity FROM reservations WHERE task=? AND path=?",
                        (task, params["inpath"])).fetchone()
                    if not source_identity or source_identity[0] is None or source_identity[0] != identity(params["inpath"]):
                        raise PathConflict("来源已移动或替换，请重新选择")
                    connection.execute("UPDATE tasks SET state='running',revision=revision+1 WHERE id=?", (task,))
                    break
            time.sleep(0.5)
        if canonical(params["inpath"]) != params["inpath"]:
            raise PathConflict("来源路径已变化")
        result = execute(params)
        state = "succeeded" if result.get("retcode") == 0 else "failed"
        message = result.get("retmsg")
    except (ValueError, OSError) as error:
        message = str(error)
    except Exception:
        logging.getLogger(__name__).exception("整理任务执行失败：%s", task)
    finally:
        try:
            if state == "failed" and execution.writes:
                state = "partial"
            failed_path = execution.current_file if state != "succeeded" else None
            source = params["inpath"]
            source_removed = state == "succeeded" and not os.path.exists(source)
            with database(True) as connection:
                if source_removed:
                    connection.execute("UPDATE tasks SET source_directory=? WHERE id=? AND source_directory=?",
                                       (os.path.dirname(source), task, source))
                connection.execute("""UPDATE tasks SET state=?,message=?,failed_path=?,revision=revision+1
                    WHERE id=?""", (state, message, failed_path, task))
                connection.execute("DELETE FROM reservations WHERE task=?", (task,))
        finally:
            active_task.reset(token)
            from app.db import close_db
            close_db()


def recover_interrupted(connection):
    if os.name != "posix":
        return
    for task, pid in connection.execute(
            "SELECT id,pid FROM tasks WHERE state IN ('queued','running')").fetchall():
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            connection.execute("""UPDATE tasks SET state='interrupted',revision=revision+1,
                message=? WHERE id=?""", ("执行进程已结束，请核对来源及目标目录", task))
            connection.execute("DELETE FROM reservations WHERE task=?", (task,))
        except PermissionError:
            continue


def tasks(actor):
    with database(True) as connection:
        recover_interrupted(connection)
        rows = connection.execute("""SELECT id,params,state,revision,progress,message,failed_path,source_directory FROM tasks
            WHERE actor=? ORDER BY (state IN ('queued','running')) DESC,rowid DESC LIMIT 100""", (actor,)).fetchall()
    for task, payload, state, revision, progress, message, failed_path, directory in rows:
        source = json.loads(payload)["inpath"]
        yield dict(task_id=task, source=source, state=state, revision=revision,
                   progress=progress, message=message, focus_path=failed_path or source,
                   return_dir=os.path.dirname(failed_path) if failed_path else directory)


@contextmanager
def occupy(*paths):
    task = active_task.get()
    owner = task.task_id if task else uuid4().hex
    with database(True) as connection:
        for path in dict.fromkeys(filter(None, paths)):
            reserve(connection, owner, canonical(path), os.path.isdir(path))
    try:
        yield
    finally:
        if not task:
            with database(True) as connection:
                connection.execute("DELETE FROM reservations WHERE task=?", (owner,))
