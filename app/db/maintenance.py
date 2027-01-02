"""单应用实例的 MongoDB 维护任务。恢复只在业务启动前发布。"""

import asyncio
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import time
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from app.runtime.lifecycle import runtime
from app.storage.archives import COLLECTIONS, Staging, artifact, backup, checksum, inspect_archive, upload
from app.storage.documents import SCHEMA_VERSION

STATS = "database_statistics"
BACKUP = "database_backup"
CHECK = "database_backup_check"
RESTORE = "database_restore"
SWITCH = "storage_switch"
logger = logging.getLogger(__name__)
_restart = None


def set_restart_callback(callback):
    global _restart
    _restart = callback


async def _request_restart(db, identity):
    if not _restart:
        return False
    if not await db.maintenance_jobs.find_one({"_id": identity, "status": "RESTART_PENDING",
                                               "kind": {"$in": [RESTORE, SWITCH]}}):
        return False
    async def restart_if_pending():
        if await db.maintenance_jobs.find_one({"_id": identity, "status": "RESTART_PENDING"}):
            _restart()
    asyncio.get_running_loop().call_later(1.5, lambda: asyncio.create_task(restart_if_pending()))
    return True


def retry_database_restart(job_id):
    return isinstance(job_id, str) and _call(lambda db: _request_restart(db, job_id))


def _directory():
    from config import Config
    return Path(Config().get_config_path())


def _call(operation):
    return runtime.service(lambda r: operation(r.storage.database)).result()


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _public(job):
    if not job:
        return None
    return {key: job[key] for key in ("job_id", "kind", "status", "stage", "progress", "created_at",
            "updated_at", "message", "result", "error", "cancel_requested") if key in job}


def get_database_job(job_id):
    if isinstance(job_id, str):
        return _public(_call(lambda db: db.maintenance_jobs.find_one({"_id": job_id})))


def latest(kind):
    return _public(_call(lambda db: db.maintenance_jobs.find_one({"kind": kind}, sort=[("created_at", -1)])))


async def _update(db, identity, status, message, *, done=False, **fields):
    values = dict(status=status, stage=status, message=message, updated_at=time.time(), **fields)
    if done:
        values["busy"] = False
    await db.maintenance_jobs.update_one({"_id": identity}, {"$set": values})


async def _statistics(db, progress):
    tables = {}
    async with db.client.start_session(snapshot=True) as tx:
        for index, name in enumerate(COLLECTIONS):
            tables[name] = await db[name].count_documents({}, session=tx)
            await progress((index + 1) / len(COLLECTIONS))
    return dict(tables=tables, statistics_at=_stamp(), total_rows=sum(tables.values()))


async def _worker(db, directory, job):
    identity, kind = job["job_id"], job["kind"]

    async def progress(fraction):
        result = await db.maintenance_jobs.update_one({"_id": identity, "cancel_requested": False},
            {"$set": {"progress": fraction * .99, "updated_at": time.time()}})
        if not result.matched_count:
            raise InterruptedError

    try:
        if kind == STATS:
            result = await _statistics(db, progress)
        elif kind == BACKUP:
            result = await backup(db, artifact(directory, identity), progress)
            result["filename"] = f"nastools-mongodb-{identity[:12]}.zip"
            result["sha256"] = result["archive_sha256"]
        else:
            path = artifact(directory, job["upload_id"], upload=True)
            result = await inspect_archive(directory, path, progress)
            result["upload_id"] = job["upload_id"]
        status = "READY" if kind == CHECK else "SUCCEEDED"
        completed = await db.maintenance_jobs.update_one({"_id": identity, "cancel_requested": False}, {"$set": {
            "status": status, "stage": status, "message": "备份校验通过" if kind == CHECK else "任务完成",
            "result": result, "progress": 1, "updated_at": time.time(), "busy": False}})
        if not completed.matched_count:
            raise InterruptedError
    except InterruptedError:
        await _update(db, identity, "CANCELLED", "任务已取消", done=True)
    except Exception as error:
        from app.alerts import alerts, digest
        alerts.fail("system", digest(identity), "MAINTENANCE", "数据库维护任务失败",
                    target="数据库维护 · " + digest(identity)[:8], advice="检查备份格式、主密钥、磁盘空间和连接。")
        logger.error("MongoDB 维护任务 %s 失败，异常类型 %s", identity, type(error).__name__, extra={"alert_handled": True})
        await _update(db, identity, "FAILED", "任务失败，请检查备份格式、主密钥、空间或数据库连接",
                      done=True, error=type(error).__name__)


async def _submit(db, directory, kind, values):
    jobs = db.maintenance_jobs
    now = time.time()
    identity = uuid4().hex
    status = {STATS: "COUNTING", BACKUP: "EXPORTING", CHECK: "CHECKING_BACKUP", RESTORE: "RESTART_PENDING"}[kind]
    job = dict(_id=identity, job_id=identity, kind=kind, status=status, stage=status, created_at=now,
               updated_at=now, progress=0, busy=True, cancel_requested=False, message="任务已启动")
    if kind == CHECK:
        job["upload_id"] = values.get("upload_id")
        if not artifact(directory, job["upload_id"], upload=True).is_file():
            raise ValueError("上传文件不存在")
    if kind == RESTORE:
        check_id = values.get("check_id")
        if values.get("confirm_replace") is not True or not isinstance(check_id, str):
            raise ValueError("需要确认恢复并提供检查编号")
        check = await jobs.find_one({"_id": check_id, "kind": CHECK, "status": "READY", "updated_at": {"$gt": now-600}})
        if not check:
            raise ValueError("检查凭证无效或已过期")
        job.update(upload_id=check["upload_id"], check_id=check_id, digest=check["result"]["archive_sha256"],
                   message="已确认恢复，等待应用重启后切换")
    try:
        await jobs.insert_one(job)
    except DuplicateKeyError:
        current = await jobs.find_one({"busy": True})
        if not current or any(job.get(k) != current.get(k) for k in ("kind", "upload_id", "check_id")):
            raise ValueError("其他数据库维护任务正在执行")
        job = current
    else:
        if kind == RESTORE:
            await _request_restart(db, identity)
        else:
            task = asyncio.create_task(_worker(db, directory, job))
            _workers.add(task)
            task.add_done_callback(_workers.discard)
    return dict(code=0, job_id=job["job_id"], job=_public(job))


_workers = set()


async def drain_maintenance():
    """等已接单的归档和统计写完结果，再释放存储连接。"""
    if _workers:
        await asyncio.gather(*tuple(_workers), return_exceptions=True)


def _start(kind, values=None):
    directory = _directory()
    try:
        return _call(lambda db: _submit(db, directory, kind, values or {}))
    except ValueError as error:
        return {"code": 1, "msg": str(error)}
    except Exception as error:
        logger.error("提交维护任务失败，异常类型 %s", type(error).__name__)
        return {"code": 1, "msg": "无法提交维护任务，请检查存储连接"}


def start_database_statistics_refresh(values=None):
    return _start(STATS, values)


def start_database_backup(values=None):
    return _start(BACKUP, values)


def check_database_backup(values=None):
    return _start(CHECK, values)


def start_database_restore(values=None):
    return _start(RESTORE, values)


def cancel_database_job(job_id):
    if not isinstance(job_id, str):
        return False
    async def cancel(db):
        result = await db.maintenance_jobs.update_one(
            {"_id": job_id, "kind": {"$ne": SWITCH}, "status": {"$in": ["RESTART_PENDING", "READY"]}},
            {"$set": dict(busy=False, status="CANCELLED", stage="CANCELLED", message="已取消", updated_at=time.time())})
        if not result.matched_count:
            result = await db.maintenance_jobs.update_one({"_id": job_id, "busy": True, "kind": {"$nin": [RESTORE, SWITCH]}},
                                                          {"$set": {"cancel_requested": True}})
        return bool(result.matched_count)
    return _call(cancel)


def upload_database_backup(file_stream):
    try:
        return upload(_directory(), file_stream)
    except (OSError, ValueError):
        return {"code": 1, "msg": "无法保存上传文件，请检查文件大小和剩余空间"}


def database_backup_path(backup_id):
    job = get_database_job(backup_id)
    if not job or job["kind"] not in (BACKUP, RESTORE):
        return None
    result = job.get("result") or {}
    expected = result.get("pre_restore_sha256" if job["kind"] == RESTORE else "archive_sha256")
    path = artifact(_directory(), backup_id)
    if expected and path.is_file() and checksum(path) == expected:
        return str(path), result.get("filename") or f"nastools-before-restore-{backup_id[:12]}.zip"


async def _info(resources):
    store = resources.storage
    db = store.database
    jobs = {}
    for kind in (STATS, BACKUP, CHECK, RESTORE):
        job = await db.maintenance_jobs.find_one({"kind": kind}, sort=[("created_at", -1)])
        if job:
            jobs[kind] = _public(job)
    last = await db.maintenance_jobs.find_one({"kind": STATS, "status": "SUCCEEDED"}, sort=[("created_at", -1)])
    result = last["result"] if last else {}
    sizes = await db.command("dbStats")
    active = dict(type="mongodb", name=db.name, mode=store.mode,
                  nodes=sorted(f"{host}:{port}" for host, port in store.mongo.nodes))
    tables = result.get("tables", {})
    latest_restore = await db.maintenance_jobs.find_one({"kind": RESTORE, "status": "SUCCEEDED"},
                                                       sort=[("created_at", -1)])
    latest_backup = await db.maintenance_jobs.find_one({"kind": BACKUP, "status": "SUCCEEDED"},
                                                      sort=[("created_at", -1)])
    status = dict(active=active, connected=True, server_version=store.version,
                  latest_restore=_public(latest_restore), latest_backup=_public(latest_backup),
                  schema_revision=SCHEMA_VERSION, expected_schema_revision=SCHEMA_VERSION,
                  tables=tables, table_count_mode="exact" if last else "pending", table_count_reasons={},
                  logical_domains={"MongoDB": tables}, exact_statistics_at=result.get("statistics_at"),
                  statistics_at=_stamp(), maintenance_jobs=jobs,
                  statistics_job=jobs.get(STATS), current_job=_public(await db.maintenance_jobs.find_one({"busy": True})),
                  storage=dict(data_bytes=sizes["dataSize"], index_bytes=sizes["indexSize"],
                               total_bytes=sizes["totalSize"], storage_bytes=sizes["storageSize"]))
    return dict(code=0, database=status)


def get_database_info():
    return runtime.service(_info).result()


def _expire(directory):
    for folder in ("database-uploads", "database-backups"):
        for path in (directory / ".maintenance" / folder).glob("*"):
            if re.fullmatch(r"[0-9a-f]{32}\.(zip|partial)", path.name) and not path.is_symlink():
                if path.stat().st_mtime < time.time() - 30 * 86400:
                    path.unlink(missing_ok=True)


async def _collection_ids(db):
    cursor = await db.list_collections()
    return {row["name"]: row["info"]["uuid"] async for row in cursor if "uuid" in row.get("info", {})}


async def _restore(db, directory, job):
    identity = job["job_id"]
    staging = Staging(db, identity)
    before = artifact(directory, identity)
    source = artifact(directory, job["upload_id"], upload=True)

    async def progress(value):
        await db.maintenance_jobs.update_one({"_id": identity}, {"$set": {"progress": value, "updated_at": time.time()}})

    if job["status"] != "PUBLISHING":
        try:
            await _update(db, identity, "BUILDING_STAGE", "正在校验并构建临时集合")
            result = await inspect_archive(directory, source, lambda v: progress(v*.45), staging)
            if result["archive_sha256"] != job["digest"]:
                raise ValueError("备份文件已变化")
            await _update(db, identity, "BACKING_UP_CURRENT", "正在备份当前数据库")
            before.with_suffix(".partial").unlink(missing_ok=True)
            old = await backup(db, before, lambda v: progress(.45+v*.45))
            result["pre_restore_sha256"] = old["archive_sha256"]
            result["pre_restore_rows"] = old["total_rows"]
            identifiers = await _collection_ids(db)
            staged = {name: identifiers[staging.prefix + name] for name in COLLECTIONS}
        except Exception as error:
            await _update(db, identity, "FAILED", "恢复准备失败，业务数据未变更", error=type(error).__name__, done=True)
            for name in COLLECTIONS:
                await staging[name].drop()
            return
        await _update(db, identity, "PUBLISHING", "正在切换业务集合", result=result, staged=staged)
    else:
        staged = job["staged"]
        if await asyncio.to_thread(checksum, before) != job["result"]["pre_restore_sha256"]:
            raise RuntimeError("恢复前备份缺失或损坏，禁止继续切换")

    # 改名保留集合 UUID。只有目标 UUID 与发布清单一致才能跳过已切换的集合。
    identifiers = await _collection_ids(db)
    for name in COLLECTIONS:
        if identifiers.get(name) == staged[name]:
            continue
        if identifiers.get(staging.prefix + name) != staged[name]:
            raise RuntimeError("恢复集合身份不匹配，禁止启动业务")
        await staging[name].rename(name, dropTarget=True)
    published = await _collection_ids(db)
    if any(published.get(name) != staged[name] for name in COLLECTIONS):
        raise RuntimeError("恢复结果与发布清单不一致，禁止启动业务")
    await db.mediasync_sync_jobs.update_many({}, {"$set": {"lease_until": 0}})
    await db.transfer_reservations.delete_many({})
    for namespace in ("main", "rss", "torrent_remover", "speed_limiter"):
        await db.schedule_namespaces.update_one({"_id": namespace}, {"$set": {"ready": True}}, upsert=True)
    await db.maintenance_jobs.delete_many({"kind": STATS})
    await db.maintenance_jobs.update_many({"kind": CHECK, "status": "READY"}, {"$set": {"status": "CANCELLED", "stage": "CANCELLED", "message": "备份检查凭证已失效"}})
    await db.schema_versions.update_one({"_id": "business"}, {"$set": {"generation": identity}})
    await _update(db, identity, "SUCCEEDED", "恢复完成，已保存恢复前备份", progress=1, done=True)


async def initialize_maintenance(db, directory, instance):
    jobs = db.maintenance_jobs
    await jobs.create_index("busy", unique=True, partialFilterExpression={"busy": True})
    await jobs.create_index([("kind", 1), ("created_at", -1)])
    job = await jobs.find_one({"busy": True})
    if job:
        if job["kind"] == RESTORE:
            await _restore(db, directory, job)
        else:
            await _update(db, job["job_id"], "INTERRUPTED", "应用重启，任务中断", done=True)
    try:
        await asyncio.to_thread(_expire, directory)
    except OSError:
        logger.warning("清理过期备份文件失败")
    schema = await db.schema_versions.find_one({"_id": "business"})
    return schema.get("generation", instance)
