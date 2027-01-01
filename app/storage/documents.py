"""MongoDB 业务集合、唯一约束和数字主键分配。"""

from pymongo import ReturnDocument

SCHEMA_VERSION = 1

UNIQUE = {
    "system_dict": ("type", "key"),
    "config_users": ("name",),
    "rss_tv_episodes": ("rssid",),
    "rss_torrents": ("enclosure_hash",),
    "search_task": ("keyword_hash",),
    "sync_history": ("path_dest_hash",),
    "mediasync_items": ("server", "generation_id", "item_id"),
    "mediasync_statistics": ("server",),
    "mediasync_sync_jobs": ("job_id",),
    "mcp_subscription_receipt": ("preview",),
    "mcp_batches": ("owner", "nonce"),
    "mcp_files": ("id",),
    "mcp_roots": ("owner", "path"),
    "transfer_tasks": ("actor", "nonce"),
}

LOOKUP = {
    "job_schedules": [("namespace", "id")],
    "config_filter_group": [("group_name",)],
    "userrss_task_history": [("task_id", "date")],
    "sync_history": [("dest",)],
    "transfer_history": [("source_path", "source_filename", "dest_path", "dest_filename"), ("date", "_id")],
    "transfer_unknown": [("path",), ("state",)],
    "transfer_blacklist": [("path",)],
    "download_history": [("date", "_id"), ("title",), ("tmdbid",)],
    "rss_history": [("finish_time", "_id"), ("type", "rssid")],
    "search_result_info": [("keyword", "_id")],
    "search_task": [("status",), ("keyword",)],
    "custom_words": [("group_id",), ("replaced",), ("front", "back")],
    "custom_word_groups": [("tmdbid", "type")],
    "message_client": [("type", "interactive")],
    "config_filter_rules": [("group_id",)],
    "douban_medias": [("name", "year")],
    "rss_torrents": [("torrent_name",), ("title", "year", "season", "episode")],
    "rss_movies": [("name", "year"), ("tmdbid",), ("state",)],
    "rss_tvs": [("name", "year", "season"), ("tmdbid", "season"), ("state",)],
    "recognition_trace": [("finished_at", "request_id"), ("started_at", "request_id"),
                          ("view.actor_id", "started_at", "request_id"), ("status", "finished_at")],
    "recognition_task": [("kind", "lease_until", "task_id"), ("request_id", "state", "lease_until"),
                         ("kind", "owner_id", "lease_until"), ("kind", "created_at", "task_id")],
    "recognition_usage": [("actor_id", "recorded_at"), ("recorded_at",)],
    "recognition_candidate": [("request_id", "rank")],
    "recognition_event": [("request_id", "seq"), ("request_id", "view.provider_id"), ("request_id", "view.action_type")],
    "mediasync_items": [("server", "library"), ("tmdbid", "generation_id"), ("server", "title", "generation_id")],
    "subscription_watch": [("rss_id",)],
    "transfer_tasks": [("actor", "cursor"), ("state",)],
    "transfer_reservations": [("task", "path")],
    "mcp_plans": [("root", "cursor")],
    "mcp_batches": [("plan", "state"), ("cursor",)],
    "mcp_actions": [("state", "batch"), ("batch", "cursor")],
    "mcp_files": [("plan", "stamp"), ("plan", "seq"), ("plan", "target"), ("plan", "status", "seq")],
}


async def create_indexes(database):
    await database["message_client"].create_index("type", unique=True,
        partialFilterExpression={"interactive": 1}, name="one_interactive_client")
    await database["config_sync_paths"].create_index("source", unique=True,
        partialFilterExpression={"enabled": 1}, name="one_active_source")
    for name, fields in UNIQUE.items():
        # 旧库允许含 NULL 的唯一键重复，空字符串仍参与防重。
        await database[name].create_index([(field, 1) for field in fields], unique=True,
                                          partialFilterExpression={field: {"$type": "string"} for field in fields})
    for name, indexes in LOOKUP.items():
        for fields in indexes:
            await database[name].create_index([(field, 1) for field in fields])


async def reserve_ids(database, name, count, *, session=None):
    if count < 1:
        raise ValueError("分配数量必须为正数")
    counter = await database["sequences"].find_one_and_update(
        {"_id": name}, {"$inc": {"value": count}}, upsert=True, session=session,
        return_document=ReturnDocument.AFTER)
    end = counter["value"] + 1
    return range(end - count, end)


async def next_id(database, name, *, session=None):
    return (await reserve_ids(database, name, 1, session=session))[0]


async def prepare_business_database(database, directory, config):
    """拒绝将旧安装、无身份的已有数据库或尚未验收的迁移当成全新安装。"""
    from uuid import uuid4
    from app.storage.bootstrap import private_file

    root = directory / "db"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    binding = root / "business-instance"
    expected = binding.read_text().strip() if binding.exists() else None
    collections = set(await database.list_collection_names())
    control = database["migration_control"]
    if "migration_control" in collections:
        migration = await control.find_one({"_id": "manifest"})
        if not migration or migration.get("phase") != "activated":
            raise RuntimeError("MongoDB 迁移尚未完成业务验收，不能启动应用")
    versions = database["schema_versions"]
    schema = await versions.find_one({"_id": "business"})
    if not schema:
        old_files = ["db/nastools.db", "user.db", "media.db", "db/user.db", "db/media.db",
                     "transfer-tasks.sqlite3", ".maintenance/storage-jobs.sqlite3"]
        if collections or expected is not None or "database" in config or any((directory / p).exists() for p in old_files):
            raise RuntimeError("检测到旧安装、已有业务数据或实例绑定，禁止创建空库")
        schema = {"_id": "business", "version": SCHEMA_VERSION, "instance": uuid4().hex, "state": "initializing"}
        await versions.insert_one(schema)
    if schema.get("version") != SCHEMA_VERSION or not schema.get("instance"):
        raise RuntimeError("业务库版本或实例身份不匹配")
    if expected is not None and schema["instance"] != expected:
        raise RuntimeError("当前配置绑定了其他 MongoDB 业务库")
    if expected is None:
        if schema.get("state") != "initializing":
            raise RuntimeError("缺少配置与业务库的绑定记录")
        private_file(binding, schema["instance"])
    if schema.get("state") == "initializing":
        from app.storage.configuration import ConfigurationRepository
        from app.storage.templates import builtin_filter_groups, builtin_rss_parsers

        await create_indexes(database)
        config_repo = ConfigurationRepository(database)
        await config_repo.restore_filters(builtin_filter_groups())
        await config_repo.initialize_parsers(builtin_rss_parsers())
        await versions.update_one({"_id": "business", "instance": schema["instance"]},
                                  {"$set": {"state": "ready"}})
    elif schema.get("state") != "ready":
        raise RuntimeError("业务库尚未就绪")
    # 在已有集合里验证事务能力，回滚探针，不持久化临时数据。
    async with database.client.start_session() as session:
        await session.start_transaction()
        try:
            probe = {"_id": "startup-" + uuid4().hex}
            await versions.insert_one(probe.copy(), session=session)
            if not await versions.find_one(probe, session=session):
                raise RuntimeError("MongoDB 事务读写检查失败")
        finally:
            await session.abort_transaction()
    return schema["instance"]
