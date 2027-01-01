"""离线将已验证的暂存包转换为业务文档。完成后仍需业务验收才能启用。"""

import argparse
import asyncio
import hashlib
import json
import math
import re
from pathlib import Path

from bson import BSON
from pymongo import AsyncMongoClient, UpdateOne

from app.storage.recognition import project
from app.storage.documents import SCHEMA_VERSION, create_indexes
from app.storage.settings import StorageSettings
from migration.stage import encode, sources

# 不把原有序列化调度器对象直接作为可运行任务加载。
ARCHIVES = {"SCHEDULER_JOBS", "RSS_SCHEDULER_JOBS", "TORRENT_REMOVER_JOBS", "SPEED_LIMITER_JOBS",
            "DATABASE_MIGRATION_MARKERS", "storage_jobs", "storage_job_events"}
ALIASES = {"tasks": "transfer_tasks", "reservations": "transfer_reservations"}


# 旧版检查点任务只归档，MongoDB 不再注册此任务。
MAIN_JOBS = {
    "pttransfer", "subscribe_search_all", "douban", "media_sync", "metadata_save", "sync_transfer",
    "rss_search", "rss_refresh_metainfo", "unknown_metadata_cleanup", "wallpaper_refresh", "wal_checkpoint",
    "database_statistics", "recognition_hot_refresh", "recognition_hot_refresh_control",
    "recognition_record_cleanup", "transfer_history_cleanup", "subscription_history_cleanup",
    "download_history_cleanup",
}
JOB_PATTERNS = {
    "RSS_SCHEDULER_JOBS": r"rss_task_[0-9]+",
    "TORRENT_REMOVER_JOBS": r"torrent_remove_[0-9]+",
    "SPEED_LIMITER_JOBS": "playing_sessions",
}


def validate_schedule(table, fields):
    job_id = fields.get("id")
    stamp = fields.get("next_run_time")
    if not isinstance(job_id, str) or not (
            job_id in MAIN_JOBS if table == "SCHEDULER_JOBS" else re.fullmatch(JOB_PATTERNS[table], job_id)):
        raise ValueError(f"{table} 存在未映射的调度任务 {job_id!r}")
    if stamp is not None and (type(stamp) not in (int, float) or not math.isfinite(stamp)
                              or not 0 <= stamp < 253402300800):
        raise ValueError(f"{table} 任务 {job_id} 的下次执行时间无效")


def collection_name(name):
    return "archive_" + name.lower() if name in ARCHIVES else ALIASES.get(name, name.lower())


def document(source, keys, table):
    row = source["row"]
    fields = {key.lower(): value for key, value in row.items()}
    if len(fields) != len(row) or "_id" in fields or any(k.startswith("$") or "." in k for k in fields):
        raise ValueError("字段名无法无损映射")
    if table == "SCHEDULER_JOBS" or table in JOB_PATTERNS:
        validate_schedule(table, fields)
    if keys:
        if any(row[k] is None for k in keys):
            raise ValueError("业务主键为空")
        identity = row[keys[0]] if len(keys) == 1 else {k.lower(): row[k] for k in keys}
    elif table == "reservations":
        identity = source["_id"]
    else:
        raise ValueError("未声明主键")
    if table in {"tasks", "mcp_actions", "mcp_plans", "mcp_batches"}:
        fields["cursor"] = source["_id"]
    return project(collection_name(table), {"_id": identity, **fields})


async def convert_table(database, table, entry):
    name = collection_name(table)
    target = database[name]
    count = 0
    high = entry["high_water"]
    if type(high) is not int or high < 0 or high >= 2**63 - 1:
        raise ValueError("数字主键分配位置不可用")
    digest = hashlib.sha256()
    batch = []

    async def flush():
        await target.bulk_write([UpdateOne({"_id": item["_id"]}, {"$setOnInsert": item}, upsert=True)
                                 for item in batch])
        expected = {BSON.encode({"_id": item["_id"]}): item for item in batch}
        async for item in target.find({"_id": {"$in": [item["_id"] for item in batch]}}):
            original = expected.pop(BSON.encode({"_id": item["_id"]}))
            if item.keys() != original.keys():
                raise ValueError("目标字段集合不一致")
            if BSON.encode(original) != BSON.encode({k: item[k] for k in original}):
                raise ValueError("目标字段与源记录不一致")
        if expected:
            raise ValueError("目标记录缺失")
        batch.clear()

    async for source in database["legacy_" + table.lower()].find().sort("_id", 1).batch_size(200):
        count += 1
        line = json.dumps(source["row"], ensure_ascii=False, sort_keys=True, allow_nan=False,
                          default=encode, separators=(",", ":"))
        digest.update((line + "\n").encode())
        item = document(source, entry["primary_key"], table)
        if isinstance(item["_id"], int):
            high = max(high, item["_id"])
        batch.append(item)
        if len(batch) == 200:
            await flush()
    if batch:
        await flush()
    if count != entry["rows"] or digest.hexdigest() != entry["sha256"] or await target.count_documents({}) != count:
        raise ValueError("业务集合数量或暂存摘要不匹配")
    if count and table in {"tasks", "mcp_actions", "mcp_plans", "mcp_batches"}:
        await database["sequences"].update_one({"_id": name + "_cursor"}, {"$max": {"value": count}}, upsert=True)
    if high:
        await database["sequences"].update_one({"_id": name}, {"$max": {"value": high}}, upsert=True)


class RecognitionMigrationError(ValueError):
    """只包含可供操作人员查看的校验结果。"""


async def verify_recognition(database, directory):
    """拒绝断链、事件缺号或使用错误主密钥的识别数据。"""
    for name in ("recognition_event", "recognition_candidate"):
        rows = await database[name].aggregate([
            {"$group": {"_id": "$request_id"}},
            {"$lookup": {"from": "recognition_trace", "localField": "_id", "foreignField": "_id",
                         "pipeline": [{"$project": {"_id": 1}}], "as": "trace"}},
            {"$match": {"trace": []}}, {"$limit": 1},
        ], allowDiskUse=True)
        if await rows.to_list(1):
            raise RecognitionMigrationError(f"{name} 存在未关联到识别记录的明细")
    gaps = await database.recognition_event.aggregate([
        {"$group": {"_id": "$request_id", "first": {"$min": "$seq"}, "last": {"$max": "$seq"},
                    "count": {"$sum": 1}}},
        {"$match": {"$or": [{"first": {"$ne": 1}}, {"$expr": {"$ne": ["$count", "$last"]}}]}},
        {"$limit": 1},
    ], allowDiskUse=True)
    if await gaps.to_list(1):
        raise RecognitionMigrationError("识别事件序号不连续")
    async for secret in database.recognition_secret.find({}):
        from app.media.recognition.secrets import SecretManager, SecretUnavailable
        manager = SecretManager(root=directory)
        try:
            await asyncio.to_thread(manager.verify_ciphertext, secret)
        except SecretUnavailable:
            raise RecognitionMigrationError("识别凭据校验失败，请核对原主密钥、权限和密文") from None


async def convert(database, raw, directory):
    package = hashlib.sha256(raw).hexdigest()
    tables = dict(sources(json.loads(raw)))
    control = database["migration_control"]
    key = {"_id": "manifest", "package": package}
    marker = await control.find_one(key)
    if not marker or marker["phase"] not in {"verified", "converting"}:
        raise ValueError("缺少已验证的暂存包")
    allowed = {"migration_control", *("legacy_" + name.lower() for name in tables)}
    if marker["phase"] == "converting":
        allowed.update(collection_name(name) for name in tables)
        # 创建索引也会建立空集合，中断续传时必须识别这些已知集合。
        from app.storage.documents import UNIQUE, LOOKUP
        allowed.update({"sequences", "schema_versions", *UNIQUE, *LOOKUP})
    if set(await database.list_collection_names()) - allowed:
        raise ValueError("存在其他业务数据，停止转换")
    result = await control.update_one({**key, "phase": marker["phase"]}, {"$set": {"phase": "converting"}})
    if not result.matched_count:
        raise ValueError("迁移状态已改变")
    await create_indexes(database)
    for name, entry in tables.items():
        await convert_table(database, name, entry)
        await control.update_one({"_id": name, "package": package}, {"$set": {"converted": True}})
    await verify_recognition(database, directory)
    await database["schema_versions"].update_one({"_id": "business"},
        {"$set": {"version": SCHEMA_VERSION, "package": package}}, upsert=True)
    await control.update_one({**key, "phase": "converting"}, {"$set": {"phase": "converted"}})


async def main(config, folder):
    raw = (folder / "manifest.json").read_bytes()
    settings = StorageSettings.read(config).mongodb
    async with AsyncMongoClient(**settings.client_options(config.parent)) as client:
        await convert(client[settings.database], raw, config.parent)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    args = parser.parse_args()
    if not args.config.is_file():
        parser.error("目标配置不存在")
    try:
        asyncio.run(main(args.config, args.package))
    except RecognitionMigrationError as error:
        parser.exit(1, f"{error}，禁止切换数据库\n")
    except Exception as error:
        parser.exit(1, f"业务转换未完成（{type(error).__name__}），禁止切换数据库\n")
