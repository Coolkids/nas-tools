"""文件整理任务与跨进程路径占用。"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app.services import transfers
from app.services.streams import SnapshotFeed
from app.storage.organizer import store as database


@dataclass
class TaskExecution:
    task_id: str
    current_file: str | None = None
    writes: int = 0
    attachments: frozenset[str] = frozenset()
    stopped: bool = False

    def check_stop(self):
        with database() as db:
            self.stopped = bool(db.first("transfer_stops", {"task": self.task_id}))
        if self.stopped:
            raise ValueError("整理已停止，已写入的文件会保留")


active_task = ContextVar("active_transfer_task", default=None)
executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="file-transfer")


class PathConflict(ValueError):
    pass


ACTIVE = ["queued", "running"]


def change(db, task, **values):
    db.change("transfer_tasks", {"id": task}, values, {"revision": 1})


def release(db, task):
    db.delete("transfer_reservations", {"task": task})
    db.delete("transfer_stops", {"task": task})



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
    for row in connection.find("transfer_reservations", {"task": {"$ne": task}}):
        existing, directory, existing_inode = row["path"], row["subtree"], row["identity"]
        try:
            ancestor = os.path.commonpath([path, existing])
        except ValueError:
            ancestor = None
        if (path == existing or (inode is not None and inode == existing_inode)
                or (subtree and ancestor == path) or (directory and ancestor == existing)):
            raise PathConflict("该路径与正在整理的文件或目录重叠")
    connection.add("transfer_reservations", task=task, path=path, subtree=subtree, identity=inode, pid=os.getpid())


def submit(actor, nonce, params, execute):
    payload = json.dumps(params, sort_keys=True, ensure_ascii=False)
    with database(True) as connection:
        recover_interrupted(connection)
        previous = connection.first("transfer_tasks", {"actor": str(actor), "nonce": nonce})
        if previous:
            if previous["params"] != payload:
                raise PathConflict("请求编号已用于另一项整理任务")
            return previous["id"]
        task = uuid4().hex
        source = params["inpath"]
        reserve(connection, task, source, os.path.isdir(source))
        if params.get("outpath"):
            target = params["outpath"]
            if target == source or (os.path.isdir(source)
                    and os.path.splitdrive(source)[0] == os.path.splitdrive(target)[0]
                    and os.path.commonpath([source, target]) == source):
                raise PathConflict("目标目录不能位于来源目录内")
        connection.add("transfer_tasks", id=task, actor=str(actor), nonce=nonce, params=payload,
                       state="queued", pid=os.getpid(), revision=1, progress=None, message=None, failed_path=None,
                       source_directory=source if os.path.isdir(source) else os.path.dirname(source))
    # 提交后再投递，防止工作线程读不到尚未提交的记录。
    try:
        transfers.enqueue(task, execute)
    except transfers.QueueUnavailable:
        with database(True) as db:
            if db.delete("transfer_tasks", {"id": task, "state": "queued"}):
                release(db, task)
        raise
    feed.notify()
    return task


def report(value=None, message=None):
    task = active_task.get()
    if task:
        with database(True) as connection:
            change(connection, task.task_id, **{k: v for k, v in {"progress": value, "message": message}.items()
                                                if v is not None})
        feed.notify()


def interrupt_queued(task):
    with database(True) as connection:
        if connection.first("transfer_tasks", {"id": task, "state": "queued", "pid": os.getpid()}):
            change(connection, task, state="interrupted", message="整理未开始，请重新提交")
            release(connection, task)
    feed.notify()


def request_stop(actor, task):
    """只允许任务所有者取消排队任务或请求在下一个文件边界停止。"""
    with database(True) as connection:
        row = connection.first("transfer_tasks", {"actor": str(actor), "id": task, "state": {"$in": ACTIVE}})
        if not row:
            return False
        if row["state"] == "queued":
            change(connection, task, state="interrupted", message="已取消排队")
            release(connection, task)
        else:
            connection.update("transfer_stops", {"_id": task}, {"task": task}, upsert=True)
            change(connection, task, message="已请求停止，等待当前文件处理完成")
    feed.notify()
    return True


def run_once(task, execute, stopping):
    """返回 False 表示跨进程名额不足，调用者稍后重试。"""
    if stopping.is_set():
        interrupt_queued(task)
        return True
    with database(True) as connection:
        recover_interrupted(connection)
        row = connection.first("transfer_tasks", {"id": task, "state": "queued", "pid": os.getpid()})
        if not row:
            return True
        if connection.count("transfer_tasks", {"state": "running"}) >= 2:
            return False
        params = json.loads(row["params"])
        source_identity = connection.first("transfer_reservations", {"task": task, "path": params["inpath"]})
        change(connection, task, state="running")
    feed.notify()
    execution = TaskExecution(task)
    token = active_task.set(execution)
    state, message = "failed", "整理中断，请回来源目录核对"
    try:
        if not source_identity or source_identity["identity"] is None or source_identity["identity"] != identity(params["inpath"]):
            raise PathConflict("来源已移动或替换，请重新选择")
        if canonical(params["inpath"]) != params["inpath"]:
            raise PathConflict("来源路径已变化")
        execution.check_stop()
        result = execute(params)
        state = "succeeded" if result.get("retcode") == 0 else "failed"
        message = result.get("retmsg")
    except (ValueError, OSError) as error:
        message = str(error)
    except Exception:
        logging.getLogger(__name__).exception("整理任务执行失败：%s", task, extra={"alert_handled": True})
    finally:
        try:
            if state == "failed" and execution.writes:
                state = "partial"
            elif execution.stopped:
                state = "interrupted"
            if state in ("failed", "partial") and not execution.stopped:
                from app.alerts import alerts, digest
                alerts.fail("system", digest(task), "TRANSFER", "整理部分完成" if state == "partial" else "整理任务失败",
                            target="整理任务 · " + digest(task)[:8], advice="核对来源目录、目标文件及已完成的操作。")
            failed_path = execution.current_file if state != "succeeded" else None
            source = params["inpath"]
            source_removed = state == "succeeded" and not os.path.exists(source)
            with database(True) as connection:
                extra = {"source_directory": os.path.dirname(source)} if source_removed else {}
                change(connection, task, state=state, message=message, failed_path=failed_path, **extra)
                release(connection, task)
        finally:
            active_task.reset(token)
            feed.notify()
    return True


def recover_startup():
    # 容器重启后可能复用相同 PID，启动服务前核对上一次遗留的任务。
    with database(True) as connection:
        # 离线迁移的占用没有进程归属，旧服务已停写，不允许直接续跑。
        connection.delete("transfer_reservations", {"pid": {"$exists": False}})
        recover_interrupted(connection, startup=True)


def recover_interrupted(connection, startup=False):
    active = connection.find("transfer_tasks", {"state": {"$in": ACTIVE}}, fields=["id", "pid"])
    owners = {r["id"]: r["pid"] for r in active}
    if startup:
        for task in owners:
            if not connection.first("transfer_reservations", {"task": task}):
                owners[task] = os.getpid()
    for row in connection.find("transfer_reservations", {"pid": {"$exists": True}}, fields=["task", "pid"]):
        owners.setdefault(row["task"], row["pid"])
    for task, pid in owners.items():
        if pid == os.getpid():
            if not startup:
                continue
        elif os.name == "posix":
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                continue
            else:
                continue
        else:
            continue
        change(connection, task, state="interrupted", message="执行进程已结束，请核对来源及目标目录")
        release(connection, task)


def tasks(actor):
    with database() as connection:
        rows = connection.recent("transfer_tasks", {"actor": str(actor)}, ACTIVE, 100)
    for row in rows:
        source = json.loads(row["params"])["inpath"]
        failed_path = row["failed_path"]
        yield dict(task_id=row["id"], source=source, state=row["state"], revision=row["revision"],
                   progress=row["progress"], message=row["message"], focus_path=failed_path or source,
                   return_dir=os.path.dirname(failed_path) if failed_path else row["source_directory"])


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
                connection.delete("transfer_reservations", {"task": owner})


def _snapshots(actors):
    return {actor: json.dumps(list(tasks(actor)), ensure_ascii=False) for actor in actors}


# 进程内写入主动通知，低频补偿其他进程的变化。
feed = SnapshotFeed(_snapshots, interval=5)
