"""文件整理任务与跨进程路径占用。"""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from config import Config

active_task = ContextVar("active_transfer_task", default=None)
executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="file-transfer")


class PathConflict(ValueError):
    pass


@contextmanager
def database(write=False):
    connection = sqlite3.connect(os.path.join(Config().get_config_path(), "transfer-tasks.sqlite3"), timeout=15)
    try:
        connection.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, actor TEXT, nonce TEXT, params TEXT, state TEXT,
            revision INTEGER DEFAULT 1, progress REAL, message TEXT, pid INTEGER,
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
            "SELECT task,path,subtree,identity FROM reservations WHERE task != ?", (task,)):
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
        connection.execute("INSERT INTO tasks (id,actor,nonce,params,state,pid) VALUES (?,?,?,?,?,?)",
                           (task, actor, nonce, payload, "queued", os.getpid()))
    executor.submit(run, task, params, execute)
    return task


def report(value=None, message=None):
    task = active_task.get()
    if task:
        with database(True) as connection:
            connection.execute("""UPDATE tasks SET revision=revision+1,
                progress=COALESCE(?,progress),message=COALESCE(?,message) WHERE id=?""",
                               (value, message, task))


def run(task, params, execute):
    token = active_task.set(task)
    state, message = "failed", "整理中断，请回来源目录核对"
    try:
        while True:
            with database(True) as connection:
                recover_interrupted(connection)
                running = connection.execute("SELECT COUNT(*) FROM tasks WHERE state='running'").fetchone()[0]
                if running < 2:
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
    finally:
        try:
            with database(True) as connection:
                connection.execute("UPDATE tasks SET state=?,message=?,revision=revision+1 WHERE id=?",
                                   (state, message, task))
                connection.execute("DELETE FROM reservations WHERE task=?", (task,))
        finally:
            active_task.reset(token)
            from app.db import close_db
            close_db()


def recover_interrupted(connection):
    for task, state, pid in connection.execute(
            "SELECT id,state,pid FROM tasks WHERE state IN ('queued','running')").fetchall():
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            connection.execute("""UPDATE tasks SET state='interrupted',revision=revision+1,
                message=? WHERE id=?""", ("执行进程已结束，请核对来源及目标目录", task))
            if state == "queued":
                connection.execute("DELETE FROM reservations WHERE task=?", (task,))
        except PermissionError:
            continue


def tasks(actor):
    with database(True) as connection:
        recover_interrupted(connection)
        rows = connection.execute("""SELECT id,params,state,revision,progress,message FROM tasks
            WHERE actor=? ORDER BY (state IN ('queued','running')) DESC,rowid DESC LIMIT 100""", (actor,)).fetchall()
    for task, payload, state, revision, progress, message in rows:
        source = json.loads(payload)["inpath"]
        yield dict(task_id=task, source=source, state=state, revision=revision,
                   progress=progress, message=message, return_dir=source if os.path.isdir(source)
                   else os.path.dirname(source))


@contextmanager
def occupy(*paths):
    task = active_task.get()
    owner = task or uuid4().hex
    with database(True) as connection:
        for path in dict.fromkeys(filter(None, paths)):
            reserve(connection, owner, canonical(path), os.path.isdir(path))
    try:
        yield
    finally:
        if not task:
            with database(True) as connection:
                connection.execute("DELETE FROM reservations WHERE task=?", (owner,))
