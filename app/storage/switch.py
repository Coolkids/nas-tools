"""网页换库在业务停写后执行，连接配置只在目标校验通过后生效。"""

import asyncio
from copy import deepcopy
import hashlib
import json
import logging
from pathlib import Path
import time
from uuid import uuid4

from bson import BSON
from pymongo import IndexModel, ReadPreference
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError, ServerSelectionTimeoutError
from valkey.exceptions import AuthenticationError, ValkeyError

from app.runtime.lifecycle import runtime
from app.storage.bootstrap import private_file, VERSION
from app.storage.clients import StorageClients
from app.storage.documents import prepare_business_database
from app.storage.settings import MongoSettings, StorageSettings, ValkeySettings
from config import CONFIG_LOCK, Config

SETTINGS = {"mongodb": MongoSettings, "valkey": ValkeySettings}
FIELDS = {
    "mongodb": {"mode", "database", "uri", "username", "connect_timeout_seconds"},
    "valkey": {"mode", "host", "port", "db", "prefix", "tls", "username", "connect_timeout_seconds"},
}
PRIVATE = {"password", "password_file", "tls_ca_file"}
logger = logging.getLogger(__name__)


class SwitchError(ValueError):
    """可以直接显示在管理页的失败原因。"""


def _files(directory, kind):
    root = directory / "db"
    return root / "storage-switch.json", root / f"{kind}-switch-error.json"


def _read(path):
    return json.loads(path.read_bytes()) if path.is_file() else None


def _digest(section):
    wire = json.dumps(section, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(wire).hexdigest()


def _public(kind, options):
    result = options.model_dump(exclude=PRIVATE)
    result["password_set"] = bool(options.password or options.password_file)
    result["custom_ca"] = options.tls_ca_file is not None
    return result


def _kind(values):
    kind = values.get("kind") if isinstance(values, dict) else None
    if not isinstance(kind, str) or kind not in SETTINGS:
        raise SwitchError("请选择 MongoDB 或 Valkey")
    return kind


def connection_info(values):
    kind = _kind(values)
    cfg = Config()
    pending_path, failure_path = _files(Path(cfg.get_config_path()), kind)
    section = SETTINGS[kind].model_validate(cfg.get_config(kind) or {})
    pending = _read(pending_path)
    return dict(code=0, connection=_public(kind, section), busy=pending is not None,
                error=(_read(failure_path) or {}).get("reason"))


def _candidate(kind, current, values):
    submitted = values.get("connection")
    if not isinstance(submitted, dict) or submitted.keys() - (FIELDS[kind] | {"password"}):
        raise SwitchError("连接参数无效")
    proposed = {key: val for key, val in submitted.items() if val is not None and val != ""}
    mode = proposed.get("mode")
    if mode not in ("internal", "external"):
        raise SwitchError("请选择连接方式")
    if mode == "internal":
        for key in ("username", "password", "host", "uri"):
            proposed.pop(key, None)
        if kind == "valkey":
            proposed.pop("port", None)
            proposed.pop("tls", None)
    if mode == "external" and current.mode == "external":
        address = ("uri",) if kind == "mongodb" else ("host", "port", "tls")
        if all(proposed.get(key, getattr(current, key)) == getattr(current, key) for key in address):
            if "password" not in submitted and proposed.get("username") == current.username:
                if current.password:
                    proposed["password"] = current.password.get_secret_value()
                if current.password_file:
                    proposed["password_file"] = str(current.password_file)
            if current.tls_ca_file:
                proposed["tls_ca_file"] = str(current.tls_ca_file)
    try:
        candidate = SETTINGS[kind].model_validate(proposed)
    except ValueError:
        raise SwitchError("连接参数无效，请检查地址、端口、用户名和口令") from None
    return candidate, proposed


def _require_internal(kind, options, directory):
    if options.mode != "internal":
        return
    import configparser
    config = configparser.RawConfigParser()
    config.read("/tmp/nastool-supervisord.conf")
    if not config.has_section("program:" + kind):
        raise SwitchError("当前容器未启动内置服务，请先准备内置服务，或选择外部连接")
    if kind == "mongodb":
        marker = _read(directory / "db" / "mongodb-instance.json") or {}
        if marker.get("phase") != "ready" or marker.get("version") != VERSION or marker.get("database") != options.database:
            raise SwitchError("内置 MongoDB 卷尚未就绪或数据库名称与卷登记不一致")


def _failure(error, step):
    if isinstance(error, SwitchError):
        return str(error)
    if isinstance(error, ServerSelectionTimeoutError):
        return f"{step}失败，MongoDB 连接超时，请检查地址、副本集名称和 TLS 设置"
    if isinstance(error, AuthenticationError) or isinstance(error, OperationFailure) and error.code == 18:
        return f"{step}失败，身份验证未通过，请检查用户名和口令"
    if isinstance(error, OperationFailure) and error.code == 13:
        return f"{step}失败，MongoDB 账号缺少所需的读写或建索引权限"
    if isinstance(error, ValkeyError):
        return f"{step}失败，请检查 Valkey 地址、TLS 和读写权限"
    if isinstance(error, OSError):
        return f"{step}失败，请检查配置目录、凭据文件和剩余空间"
    logger.error("存储连接切换在 %s 失败，异常类型 %s", step, type(error).__name__)
    return f"{step}失败（{type(error).__name__}），当前配置继续使用"


async def _empty(db):
    if await db.list_collection_names():
        raise SwitchError("目标 MongoDB 非空，必须使用没有任何集合的数据库")


async def _open(kind, store, candidate):
    try:
        version = await store.open()
    except RuntimeError as error:
        raise SwitchError(str(error)) from None
    if kind == "mongodb":
        if candidate.mode == "internal" and version != VERSION:
            raise SwitchError("内置 MongoDB 的运行版本与配置卷不匹配")
        await _empty(store.database.with_options(read_preference=ReadPreference.PRIMARY))
    return version


async def _schedule(resources, kind, options, section, before, directory):
    from app.db.maintenance import SWITCH, _request_restart, _restart

    if not _restart:
        raise SwitchError("当前进程不支持网页重启")
    config = dict(Config().get_config(), **{kind: section})
    _require_internal(kind, options, directory)
    pending_path, failure_path = _files(directory, kind)
    if pending_path.exists():
        raise SwitchError("另一个连接切换正在进行")
    probe = StorageClients(StorageSettings.model_validate(config), directory)
    try:
        await _open(kind, probe, options)
    finally:
        await probe.close()

    db = resources.storage.database
    identity = uuid4().hex
    now = time.time()
    try:
        await db.maintenance_jobs.insert_one(dict(_id=identity, job_id=identity, kind=SWITCH,
            status="RESTART_PENDING", stage="RESTART_PENDING", created_at=now, updated_at=now,
            busy=True, message="连接已通过检查，等待应用重启"))
    except DuplicateKeyError:
        raise SwitchError("有数据库维护任务正在执行，请稍后再试") from None

    try:
        private_file(pending_path, json.dumps(dict(kind=kind, id=identity, before=before, connection=section)))
    except Exception:
        await _finish(db, identity)
        raise
    failure_path.unlink(missing_ok=True)
    await _request_restart(db, identity)
    return dict(code=0, pending=True)


def save_connection(values):
    kind = _kind(values)
    cfg = Config()
    current = cfg.get_config(kind) or {}
    settings = SETTINGS[kind].model_validate(current)
    candidate, section = _candidate(kind, settings, values)
    if settings == candidate:
        return dict(code=0, pending=False)
    if values.get("confirm") is not True:
        raise SwitchError("需要确认保存配置并重启服务")
    try:
        directory = Path(cfg.get_config_path())
        return runtime.service(lambda r: _schedule(r, kind, candidate, section, _digest(current), directory)).result()
    except (PyMongoError, ValkeyError, OSError, ValueError, RuntimeError) as error:
        raise SwitchError(_failure(error, "连接检查")) from None


async def _signature(cursor, destination=None):
    count = 0
    digest = hashlib.sha256()
    async with cursor:
        while batch := await cursor.to_list(32):
            for document in batch:
                digest.update(BSON.encode(document))
            if destination is not None:
                await destination.insert_many(batch)
            count += len(batch)
    return count, digest.digest()


async def _copy(source, destination, identity):
    # 只向本次在空库中创建的集合写入。失败后保留现场，不能自动清空用户数据库。
    source = source.with_options(read_preference=ReadPreference.PRIMARY)
    destination = destination.with_options(read_preference=ReadPreference.PRIMARY)
    marker = "storage_switch_claim"
    await _empty(destination)
    await destination.create_collection(marker)
    await destination[marker].insert_one({"_id": identity})
    expected = {marker}
    definitions = await (await source.list_collections()).to_list()
    for item in definitions:
        name = item["name"]
        if item.get("type") != "collection" or name == marker or name.startswith("system."):
            raise SwitchError("源库包含无法自动迁移的视图、系统集合或未完成的迁移")
        if set(await destination.list_collection_names()) != expected:
            raise SwitchError("迁移期间目标库出现其他集合，已停止迁移")
        target = await destination.create_collection(name, **item.get("options", {}))
        expected.add(name)
        old = source[name]
        expected_data = await _signature(old.find().sort("_id", 1), target)
        if expected_data != await _signature(target.find().sort("_id", 1)):
            raise SwitchError(f"集合 {name} 的记录数或内容校验失败")
        indexes = await old.index_information()
        models = [
            IndexModel(spec["key"], name=index, **{k: v for k, v in spec.items() if k not in {"v", "key", "ns"}})
            for index, spec in indexes.items() if index != "_id_"
        ]
        if models:
            await target.create_indexes(models)
    if set(await destination.list_collection_names()) != expected:
        raise SwitchError("迁移期间目标库集合结构发生变化")
    await destination[marker].drop()


def _save(cfg, kind, before, section):
    with CONFIG_LOCK:
        config = deepcopy(cfg.get_config())
        if _digest(config.get(kind) or {}) != before:
            raise SwitchError("连接配置已被其他操作修改，请重新提交")
        config[kind] = section
        cfg.save_config(config, private=True)


async def _finish(db, identity):
    from app.db.maintenance import SWITCH
    await db.maintenance_jobs.delete_one({"_id": identity, "kind": SWITCH})


async def apply_pending(source, directory):
    """从启动前的原库迁移。失败时继续使用原配置和客户端。"""
    from app.db.maintenance import SWITCH
    pending_path, _ = _files(directory, "mongodb")
    pending = _read(pending_path)
    if not pending:
        return None
    kind, identity, section = pending["kind"], pending["id"], pending["connection"]
    _, failure_path = _files(directory, kind)
    cfg = Config()
    if cfg.get_config(kind) == section:
        # 配置已原子发布，进程在清理切换记录之前退出。
        pending_path.unlink(missing_ok=True)
        return None

    store = None
    published = False
    step = "连接检查"
    try:
        if not await source.database.maintenance_jobs.find_one({"_id": identity, "busy": True, "kind": SWITCH}):
            raise SwitchError("找不到等待执行的切换任务")
        if _digest(cfg.get_config(kind) or {}) != pending["before"]:
            raise SwitchError("连接配置已被其他操作修改，请重新提交")
        settings = StorageSettings.model_validate(dict(cfg.get_config(), **{kind: section}))
        options = getattr(settings, kind)
        _require_internal(kind, options, directory)
        store = StorageClients(settings, directory)
        version = await _open(kind, store, options)
        if kind == "mongodb":
            step = "MongoDB 数据复制和校验"
            await _copy(source.database, store.database, identity)
            await store.database.command("dbStats")
            await prepare_business_database(store.database, directory, cfg.get_config())
            await _finish(store.database, identity)
        else:
            step = "Valkey 待存档记录检查"
            from app.utils.cache_backend import RECOGNITION_SPOOL, STORE
            def pending_recognition():
                return next(STORE.iter_records(RECOGNITION_SPOOL, strict=True), None) is not None
            if await asyncio.to_thread(pending_recognition):
                raise SwitchError("旧 Valkey 含有待入库识别记录，应用启动后会尝试回放，请稍后重试")

        step = "保存连接配置"
        await asyncio.to_thread(_save, cfg, kind, pending["before"], section)
        published = True
    except Exception as error:
        reason = _failure(error, step)
        if step == "MongoDB 数据复制和校验":
            reason += "。目标库可能保留部分迁移数据，确认后请使用新的空数据库重试"
        private_file(failure_path, json.dumps({"reason": reason}, ensure_ascii=False))
        logger.error("存储连接切换失败（%s），原因 %s", kind, reason)
    finally:
        if not published and store is not None:
            await store.close()
    pending_path.unlink(missing_ok=True)
    try:
        await _finish(source.database, identity)
    except PyMongoError:
        logger.warning("清理旧数据库的存储切换任务失败")
    if published:
        return store, settings, version
    return None
