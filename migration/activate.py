"""停写状态下逐条验收迁移结果。默认只读，显式指定正式配置路径才会切换。"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from bson import BSON
from pymongo import AsyncMongoClient
from ruamel.yaml import YAML
from valkey.asyncio import Valkey

from app.storage.archives import COLLECTIONS
from app.storage.bootstrap import private_file
from app.storage.documents import SCHEMA_VERSION, UNIQUE
from app.storage.settings import StorageSettings
from migration.convert import collection_name, document, verify_recognition
from migration.stage import records, sources


class VerificationError(ValueError):
    pass


async def compare(db, folder, table, entry):
    name = collection_name(table)
    expected = {}
    high = entry["high_water"]

    async def flush():
        keys = [doc["_id"] for doc in expected.values()]
        async for actual in db[name].find({"_id": {"$in": keys}}):
            original = expected.pop(BSON.encode({"_id": actual["_id"]}), None)
            if (not original or original.keys() != actual.keys()
                    or BSON.encode(original) != BSON.encode({k: actual[k] for k in original})):
                raise VerificationError(f"{table} 存在字段或类型差异")
        if expected:
            raise VerificationError(f"{table} 缺少记录")

    for seq, row in records(folder, table, entry):
        item = document({"_id": seq, "row": row}, entry["primary_key"], table)
        if isinstance(item["_id"], int):
            high = max(high, item["_id"])
        key = BSON.encode({"_id": item["_id"]})
        if key in expected:
            raise VerificationError(f"{table} 主键重复")
        expected[key] = item
        if len(expected) == 200:
            await flush()
    if expected:
        await flush()
    if await db[name].count_documents({}) != entry["rows"]:
        raise VerificationError(f"{table} 条数不一致")
    for sequence, value in [(name, high), (name + "_cursor", entry["rows"] if name in
            {"transfer_tasks", "mcp_actions", "mcp_plans", "mcp_batches"} else 0)]:
        if value and not await db.sequences.find_one({"_id": sequence, "value": value}):
            raise VerificationError(f"{table} 序列高水位不匹配")


async def verify(db, folder, tables, package, directory):
    marker = await db.migration_control.find_one({"_id": "manifest", "package": package})
    if not marker or marker["phase"] not in ("converted", "binding"):
        raise VerificationError("目标尚未完成转换或已被接管")
    schema = await db.schema_versions.find_one({"_id": "business", "package": package, "version": SCHEMA_VERSION})
    if not schema or schema.get("instance"):
        raise VerificationError("目标版本不匹配或已绑定")
    mapped = {collection_name(table) for table in tables}
    for name in set(COLLECTIONS) - mapped - {"sequences"}:
        if await db[name].find_one({}, {"_id": 1}):
            raise VerificationError(f"{name} 已有其他业务数据")
    for name, fields in UNIQUE.items():
        indexes = await db[name].index_information()
        if not any(index.get("unique") and index["key"] == [(key, 1) for key in fields] for index in indexes.values()):
            raise VerificationError(f"{name} 缺少唯一索引")
    for table, entry in tables.items():
        if not await db.migration_control.find_one({"_id": table, "package": package, "verified": True, "converted": True}):
            raise VerificationError(f"{table} 未完成转换")
        await compare(db, folder, table, entry)
    await verify_recognition(db, directory)
    async for row in db.rss_tv_episodes.find({}, {"rssid": 1}):
        key = row["rssid"]
        if not isinstance(key, str) or not key.isdecimal() or not await db.rss_tvs.find_one({"_id": int(key)}, {"_id": 1}):
            raise VerificationError("缺集记录未关联到有效剧集订阅")
    async for row in db.mediasync_statistics.find():
        items = db.mediasync_items
        where = {"server": row["server"], "generation_id": row["active_generation"]}
        movies = await items.count_documents(dict(where, item_type={"$regex": "^movie$", "$options": "i"}))
        series = await items.count_documents(dict(where, item_type={"$regex": "^(show|series)$", "$options": "i"}))
        if (movies, series, movies+series) != tuple(int(row[k]) for k in ("movie_count", "tv_count", "total_count")):
            raise VerificationError("活动媒体代次与统计不一致")
    return marker


async def publish(db, marker, config, target, content):
    if target.is_symlink() or not target.is_file() or target.resolve() == config.resolve() or target.parent.resolve() != config.parent.resolve():
        raise VerificationError("正式配置必须是同目录下独立的原配置文件")
    root = config.parent / "db"
    root.mkdir(mode=0o700, exist_ok=True)
    binding = root / "business-instance"
    package = marker["package"]
    previous = root / ("before-migration-" + package + ".yaml")
    fingerprint = hashlib.sha256(content.encode()).hexdigest()
    control = db.migration_control
    if marker["phase"] == "converted":
        current = YAML(typ="safe").load(target.read_bytes().decode("utf-8"))
        candidate = YAML(typ="safe").load(content)
        storage_keys = {"database", "mongodb", "valkey", "cache"}
        if not isinstance(current, dict) or any(candidate.get(k) != v for k, v in current.items() if k not in storage_keys):
            raise VerificationError("新版配置应保留原配置中的业务设置")
        if binding.exists() or previous.exists():
            raise VerificationError("目录已有绑定或同名备份，拒绝覆盖")
        marker.update(instance=uuid4().hex, target=target.name, fingerprint=fingerprint,
                      original=hashlib.sha256(target.read_bytes()).hexdigest(), phase="binding")
        claim = await control.replace_one({"_id": "manifest", "package": package, "phase": "converted"}, marker)
        if not claim.matched_count:
            raise VerificationError("迁移状态发生变化")
    if marker["target"] != target.name or marker["fingerprint"] != fingerprint:
        raise VerificationError("切换中断后配置发生变化")
    instance = marker["instance"]
    if binding.exists() and binding.read_text().strip() != instance:
        raise VerificationError("目录已绑定到其他数据库")
    old = target.read_bytes()
    if hashlib.sha256(old).hexdigest() not in (marker["original"], fingerprint):
        raise VerificationError("正式配置已被其他进程修改")
    if not previous.exists() and hashlib.sha256(old).hexdigest() == marker["original"]:
        private_file(previous, old.decode("utf-8"))
    if not previous.is_file() or hashlib.sha256(previous.read_bytes()).hexdigest() != marker["original"]:
        raise VerificationError("原配置备份缺失或损坏")
    private_file(binding, instance)
    private_file(target, content)

    async def finish(tx):
        result = await control.update_one({"_id": "manifest", "package": package, "phase": "binding", "instance": instance},
                                          {"$set": {"phase": "activated"}}, session=tx)
        if not result.matched_count:
            raise VerificationError("切换标记发生变化")
        result = await db.schema_versions.update_one({"_id": "business", "package": package, "instance": {"$exists": False}},
            {"$set": {"state": "ready", "instance": instance}}, session=tx)
        if not result.matched_count:
            raise VerificationError("业务库身份发生变化")

    async with db.client.start_session() as tx:
        await tx.with_transaction(finish)


async def main(config, folder, target):
    content = config.read_bytes().decode("utf-8")
    cfg = YAML(typ="safe").load(content)
    if not isinstance(cfg, dict) or "database" in cfg or any(key not in cfg for key in ("mongodb", "valkey")):
        raise VerificationError("新版配置必须明确指定 MongoDB 和 Valkey，移除旧 database 节")
    if set(cfg.get("cache") or {}) - {"ttl_seconds"}:
        raise VerificationError("新版 cache 节只保留 ttl_seconds")
    settings = StorageSettings.model_validate(cfg)
    raw = (folder / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    package = hashlib.sha256(raw).hexdigest()
    tables = dict(sources(manifest))
    async with AsyncMongoClient(**settings.mongodb.client_options(config.parent)) as client:
        db = client[settings.mongodb.database]
        hello = await client.admin.command("hello")
        if not hello.get("setName") and hello.get("msg") != "isdbgrid":
            raise VerificationError("MongoDB 未启用事务拓扑")
        async with Valkey(**settings.valkey.client_options()) as cache:
            await cache.ping()
        marker = await verify(db, folder, tables, package, config.parent)
        if target:
            # 只保留已核对的来源、包摘要和行数，不发布源库地址及凭据。
            marker["report"] = dict(source=manifest["source"], package=package,
                                    tables={name: entry["rows"] for name, entry in tables.items()})
            await publish(db, marker, config, target, content)
        print(json.dumps(dict(package=package, source=manifest["source"], activated=bool(target),
                              tables={name: entry["rows"] for name, entry in tables.items()}), ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--activate", type=Path, metavar="LIVE_CONFIG")
    parser.add_argument("--offline", action="store_true", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(main(args.config, args.package, args.activate))
    except VerificationError as error:
        parser.exit(1, f"迁移验收中止，{error}。禁止启动业务。\n")
    except Exception as error:
        parser.exit(1, f"迁移验收中止（{type(error).__name__}），请保持停写并核对迁移状态。\n")
