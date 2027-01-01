"""仅归档业务集合。按固定清单读取 BSON，不解压用户指定的路径。"""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import time
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from bson import BSON

from app.storage.documents import SCHEMA_VERSION, create_indexes
from app.storage.recognition import project


COLLECTIONS = tuple("""
config_filter_group config_filter_rules config_rss_parser config_sync_paths config_users config_user_rss
custom_words custom_word_groups douban_medias download_history download_setting mcp_audit mcp_service
mcp_subscription_receipt mcp_token mediasync_items mediasync_statistics mediasync_sync_jobs message_client
recognition_override recognition_record_state recognition_secret recognition_task recognition_trace
recognition_usage recognition_candidate recognition_event rss_history rss_movies rss_torrents rss_tvs
rss_tv_episodes search_result_info search_task subscription_watch sync_history system_dict torrent_remove_task
transfer_blacklist transfer_history transfer_unknown userrss_task_history transfer_tasks transfer_reservations
transfer_stops mcp_batches mcp_actions mcp_roots mcp_plans mcp_files sequences job_schedules schedule_namespaces
""".split())
MAX_FILE = 100 * 1024**3
MAX_RAW = 200 * 1024**3
FORMAT = "nastools-mongodb-bson-1"


def artifact(directory, identity, *, upload=False):
    if not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{32}", identity):
        raise ValueError("无效的备份编号")
    root = Path(directory) / ".maintenance" / ("database-uploads" if upload else "database-backups")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (identity + ".zip")
    if path.is_symlink():
        raise ValueError("备份路径异常")
    return path


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def upload(directory, stream):
    identity = uuid4().hex
    path = artifact(directory, identity, upload=True)
    size = 0
    digest = hashlib.sha256()
    try:
        with path.open("xb") as output:
            os.chmod(path, 0o600)
            while data := stream.read(1024**2):
                size += len(data)
                if size > MAX_FILE:
                    raise ValueError("备份超过上传限制")
                digest.update(data)
                output.write(data)
            if not size:
                raise ValueError("备份文件为空")
            output.flush()
            os.fsync(output.fileno())
        return dict(code=0, upload_id=identity, size_bytes=size, sha256=digest.hexdigest())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _digest_batch(digest, batch):
    for doc in batch:
        digest.update(BSON.encode(doc))


def _write(stream, batch, digest):
    size = 0
    for doc in batch:
        wire = BSON.encode(doc)
        stream.write(wire)
        digest.update(wire)
        size += len(wire)
    return size


async def backup(db, path, progress):
    temporary = path.with_suffix(".partial")
    manifest = dict(format=FORMAT, schema_revision=SCHEMA_VERSION, source_database_type="mongodb",
                    created_at=time.time(), tables={})
    total = 0
    try:
        with temporary.open("xb") as output:
            os.chmod(temporary, 0o600)
            with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=3) as archive:
                async with db.client.start_session(snapshot=True) as session:
                    for index, name in enumerate(COLLECTIONS):
                        count = 0
                        digest = hashlib.sha256()
                        cursor = db[name].find({}, session=session).sort("_id", 1)
                        with archive.open(name + ".bson", "w", force_zip64=True) as stream:
                            while batch := await cursor.to_list(32):
                                total += await asyncio.to_thread(_write, stream, batch, digest)
                                count += len(batch)
                                if total > MAX_RAW or output.tell() > MAX_FILE:
                                    raise ValueError("超过备份容量限制")
                        manifest["tables"][name] = dict(rows=count, sha256=digest.hexdigest())
                        await progress((index + 1) / len(COLLECTIONS))
                archive.writestr("manifest.json", json.dumps(manifest))
            output.flush()
            os.fsync(output.fileno())
        if temporary.stat().st_size > MAX_FILE:
            raise ValueError("超过备份容量限制")
        os.replace(temporary, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return await asyncio.to_thread(summary, path, manifest)
    finally:
        temporary.unlink(missing_ok=True)


def summary(path, manifest):
    tables = {k: v["rows"] for k, v in manifest["tables"].items()}
    return dict(tables=tables, total_rows=sum(tables.values()), source_database_type="mongodb",
                created_at=manifest["created_at"], schema_revision=SCHEMA_VERSION,
                archive_sha256=checksum(path), size_bytes=path.stat().st_size, full_database=True)


def _manifest(archive):
    allowed = {name + ".bson" for name in COLLECTIONS} | {"manifest.json"}
    entries = archive.infolist()
    if len(entries) != len(allowed) or set(archive.namelist()) != allowed:
        raise ValueError("备份集合清单不匹配")
    if sum(item.file_size for item in entries) > MAX_RAW + 1024**2 or archive.getinfo("manifest.json").file_size > 1024**2:
        raise ValueError("备份解压大小超限")
    data = json.loads(archive.read("manifest.json"))
    if (data["format"] != FORMAT or data["schema_revision"] != SCHEMA_VERSION
            or set(data["tables"]) != set(COLLECTIONS) or type(data["created_at"]) not in (float, int)):
        raise ValueError("备份格式或结构版本不匹配")
    return data


def _read(stream, digest, name, directory):
    rows, size = [], 0
    while len(rows) < 128 and size < 8 * 1024**2:
        header = stream.read(4)
        if not header:
            break
        length, = struct.unpack("<i", header)
        if not 5 <= length <= 16 * 1024**2:
            raise ValueError("非法 BSON 长度")
        wire = header + stream.read(length - 4)
        doc = BSON(wire).decode()
        if "_id" not in doc or BSON.encode(doc) != wire:
            raise ValueError("非法 BSON 记录")
        if name.startswith("recognition_") and project(name, doc.copy()) != doc:
            raise ValueError("识别检索字段不匹配")
        if name == "recognition_secret":
            from app.media.recognition.secrets import SecretManager
            SecretManager(root=directory).verify_ciphertext(doc)
        digest.update(wire)
        size += length
        rows.append(doc)
    return rows


class Staging:
    def __init__(self, db, identity):
        self.db = db
        self.prefix = "restore_" + identity + "_"

    def __getitem__(self, name):
        if name not in COLLECTIONS:
            raise ValueError("未知业务集合")
        return self.db[self.prefix + name]


async def inspect_archive(directory, path, progress, staging=None):
    with ZipFile(path) as archive:
        manifest = await asyncio.to_thread(_manifest, archive)
        for index, name in enumerate(COLLECTIONS):
            digest = hashlib.sha256()
            count = 0
            if staging is not None:
                await staging[name].drop()
                await staging.db.create_collection(staging.prefix + name)
            with archive.open(name + ".bson") as stream:
                while rows := await asyncio.to_thread(_read, stream, digest, name, directory):
                    if staging is not None:
                        await staging[name].insert_many(rows)
                    count += len(rows)
            if manifest["tables"][name] != {"rows": count, "sha256": digest.hexdigest()}:
                raise ValueError("集合数量或摘要不匹配")
            await progress((index + 1) / len(COLLECTIONS))
    if staging is not None:
        await create_indexes(staging)
        # 从 MongoDB 回读待发布数据，校验实际写入顺序、类型和内容。
        for name in COLLECTIONS:
            digest = hashlib.sha256()
            cursor = staging[name].find({}).sort("_id", 1)
            while batch := await cursor.to_list(32):
                await asyncio.to_thread(_digest_batch, digest, batch)
            if digest.hexdigest() != manifest["tables"][name]["sha256"]:
                raise ValueError("临时集合回读校验失败")
    return await asyncio.to_thread(summary, path, manifest)
