"""将冻结格式的导出包写入 MongoDB 隔离集合，禁止自动切换业务库。"""

import argparse
import asyncio
import base64
import hashlib
import json
from pathlib import Path

from pymongo import AsyncMongoClient, UpdateOne

from app.storage.settings import StorageSettings

SCHEMA = json.loads(Path(__file__).with_name("legacy").joinpath("schema.json").read_text())
AUXILIARY = {
    "transfer-tasks.sqlite3": {"tasks", "reservations", "transfer_stops", "mcp_batches", "mcp_actions",
                               "mcp_roots", "mcp_plans", "mcp_files"},
    ".maintenance/storage-jobs.sqlite3": {"storage_jobs", "storage_job_events"},
}


def sources(manifest):
    if manifest["format"] != 1 or manifest["source"] not in {"sqlite", "mysql", "mariadb", "postgresql"}:
        raise ValueError("不支持的导出格式")
    if manifest["tables"].keys() != SCHEMA.keys():
        raise ValueError("主库清单不完整")
    for name, entry in manifest["tables"].items():
        expected = SCHEMA[name]
        if set(entry["columns"]) != set(expected["columns"]) or entry["primary_key"] != expected["primary_key"]:
            raise ValueError("主库字段不匹配")
        yield name, entry
    for path, tables in manifest["auxiliary"].items():
        if path not in AUXILIARY or tables.keys() - AUXILIARY[path]:
            raise ValueError("辅助库清单异常")
        yield from tables.items()


def records(folder, name, entry):
    path = folder / (name + ".jsonl")
    if path.is_symlink() or entry["file"] != path.name:
        raise ValueError("无效的导出文件")
    count = 0
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for count, line in enumerate(file, 1):
            digest.update(line)
            row = json.loads(line)
            if row.keys() != set(entry["columns"]):
                raise ValueError("数据字段与导出清单不一致")
            for key, value in row.items():
                if isinstance(value, dict):
                    if value.keys() != {"binary"}:
                        raise ValueError("未知字段编码")
                    row[key] = base64.b64decode(value["binary"], validate=True)
            yield count, row
    if digest.hexdigest() != entry["sha256"] or count != entry["rows"]:
        raise ValueError("源文件摘要或行数不匹配")


def encode(value):
    if isinstance(value, bytes):
        return {"binary": base64.b64encode(value).decode("ascii")}
    raise ValueError("暂存字段无法无损还原")


async def stage_table(database, folder, name, entry, control, package):
    collection = database["legacy_" + name.lower()]
    # 使用包内行号而非逻辑主键，避免路径预留等无主键记录被去重。
    batch = []
    checkpoint = await control.find_one({"_id": name, "package": package}) or {}
    offset = checkpoint.get("offset", 0)
    for seq, row in records(folder, name, entry):
        if seq <= offset:
            continue
        batch.append(UpdateOne({"_id": seq}, {"$setOnInsert": {"row": row}}, upsert=True))
        if len(batch) >= 250 or seq == entry["rows"]:
            await collection.bulk_write(batch)
            await control.update_one({"_id": name, "package": package}, {"$max": {"offset": seq}}, upsert=True)
            batch.clear()
    digest = hashlib.sha256()
    count = 0
    async for document in collection.find().sort("_id", 1).batch_size(250):
        count += 1
        if document["_id"] != count:
            raise ValueError("暂存记录顺序不一致")
        line = json.dumps(document["row"], ensure_ascii=False, sort_keys=True, allow_nan=False,
                          default=encode, separators=(",", ":"))
        digest.update((line + "\n").encode())
    if count != entry["rows"] or digest.hexdigest() != entry["sha256"]:
        raise ValueError("目标集合回读摘要不匹配")
    await control.update_one({"_id": name, "package": package}, {"$set": {"verified": True}}, upsert=True)


async def stage(config, folder):
    raw = (folder / "manifest.json").read_bytes()
    package = hashlib.sha256(raw).hexdigest()
    tables = dict(sources(json.loads(raw)))
    # 写库前先扫完整个包，源文件在导入中发生变化时还会再次校验。
    for name, entry in tables.items():
        for _ in records(folder, name, entry):
            pass
    settings = StorageSettings.read(config).mongodb
    async with AsyncMongoClient(**settings.client_options(config.parent)) as client:
        database = client[settings.database]
        control = database["migration_control"]
        existing = set(await database.list_collection_names())
        if not existing:
            await control.insert_one({"_id": "manifest", "package": package, "phase": "staging"})
        elif "migration_control" not in existing or existing - {"migration_control", *("legacy_" + n.lower() for n in tables)}:
            raise ValueError("目标库不为空")
        marker = await control.find_one({"_id": "manifest"})
        if not marker or marker["package"] != package or marker["phase"] not in {"staging", "verified"}:
            raise ValueError("目标库与当前迁移包不匹配")
        for name, entry in tables.items():
            await stage_table(database, folder, name, entry, control, package)
        await control.update_one({"_id": "manifest", "package": package, "phase": "staging"},
                                 {"$set": {"phase": "verified"}})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    args = parser.parse_args()
    if not args.config.is_file():
        parser.error("目标配置不存在")
    try:
        asyncio.run(stage(args.config, args.package))
    except Exception as error:
        parser.exit(1, f"暂存未完成（{type(error).__name__}），禁止切换数据库\n")
