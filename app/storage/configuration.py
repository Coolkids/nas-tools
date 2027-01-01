"""用户、目录监控、过滤规则与消息配置。数据库会话只在应用事件循环内使用。"""

from pymongo.errors import DuplicateKeyError

from app.storage.documents import next_id


class ConfigurationRepository:
    def __init__(self, database):
        self.db = database
        self.users = database["config_users"]
        self.paths = database["config_sync_paths"]

    async def get_user(self, *, uid=None, name=None):
        if uid is not None:
            return await self.users.find_one({"_id": int(uid)})
        if isinstance(name, str) and name:
            return await self.users.find_one({"name": name})

    async def list_users(self):
        return await self.users.find({}, {"password": 0}).sort("_id", 1).to_list()

    async def create_user(self, name, password, pris):
        if not isinstance(name, str) or not name or not password:
            return False
        uid = await next_id(self.db, self.users.name)
        try:
            await self.users.insert_one({"_id": uid, "id": uid, "name": name, "password": password, "pris": pris})
        except DuplicateKeyError:
            return False
        return True

    async def delete_user(self, name):
        if not isinstance(name, str) or not name:
            return False
        return bool((await self.users.delete_one({"name": name})).deleted_count)

    async def list_paths(self, sid=None):
        return await self.paths.find({"_id": int(sid)} if sid else {}).sort("_id", 1).to_list()

    async def delete_path(self, sid):
        return bool((await self.paths.delete_one({"_id": int(sid)})).deleted_count)

    async def save_path(self, source, dest, unknown, mode, rename, enabled, note=None, sid=None):
        if not isinstance(source, str) or not source:
            raise ValueError("目录路径无效")
        identity = int(sid) if sid else await next_id(self.db, self.paths.name)
        document = {"_id": identity, "id": identity, "source": source, "dest": dest, "unknown": unknown,
                    "mode": mode, "rename": int(rename), "enabled": int(enabled), "note": note}
        return await self._change_path(identity, document, inserting=not sid)

    async def toggle_path(self, sid, rename=None, enabled=None):
        changes = {}
        if rename is not None:
            changes["rename"] = int(rename)
        if enabled is not None:
            changes["enabled"] = int(enabled)
        if not changes:
            return False
        return await self._change_path(int(sid), changes)

    async def _change_path(self, identity, changes, inserting=False):
        async def apply(session):
            if changes.get("enabled") == 1:
                source = changes.get("source")
                if source is None:
                    existing = await self.paths.find_one({"_id": identity}, session=session)
                    if existing is None:
                        raise ValueError("目录配置不存在")
                    source = existing["source"]
                # 启用同一来源的新规则时，旧规则和新规则必须一起提交。
                await self.paths.update_many({"source": source, "_id": {"$ne": identity}, "enabled": 1},
                                             {"$set": {"enabled": 0}}, session=session)
            if inserting:
                await self.paths.insert_one(changes, session=session)
            else:
                fields = {k: v for k, v in changes.items() if k != "_id"}
                result = await self.paths.update_one({"_id": identity}, {"$set": fields}, session=session)
                if not result.matched_count:
                    raise ValueError("目录配置不存在")
            return True

        async with self.db.client.start_session() as session:
            return await session.with_transaction(apply)

    async def records(self, collection, where=None, order=None):
        return await self.db[collection].find(where or {}).sort(order or [("_id", 1)]).to_list()

    async def save(self, collection, fields, identity=None, *, session=None):
        target = self.db[collection]
        if identity:
            result = await target.update_one({"_id": int(identity)}, {"$set": fields}, session=session)
            return bool(result.matched_count)
        uid = await next_id(self.db, collection, session=session)
        await target.insert_one({"_id": uid, "id": uid, **fields}, session=session)
        return True

    async def remove(self, collection, identity):
        if not identity:
            return False
        return bool((await self.db[collection].delete_one({"_id": int(identity)})).deleted_count)

    async def transaction(self, callback):
        async with self.db.client.start_session() as session:
            return await session.with_transaction(callback)

    async def delete_group(self, gid, *, words=False):
        groups, children = (("custom_word_groups", "custom_words") if words
                            else ("config_filter_group", "config_filter_rules"))
        gid = int(gid)

        async def apply(session):
            await self.db[children].delete_many({"group_id": gid if words else str(gid)}, session=session)
            await self.db[groups].delete_one({"_id": gid}, session=session)
            return True

        return await self.transaction(apply)

    async def filter_id(self, name, session=None):
        group = await self.db.config_filter_group.find_one({"group_name": str(name)}, session=session)
        return group["_id"] if group else ""

    async def default_filter(self, gid, session=None):
        if session is None:
            return await self.transaction(lambda tx: self.default_filter(gid, tx))
        groups = self.db.config_filter_group
        await groups.update_many({"is_default": "Y", "_id": {"$ne": int(gid)}},
                                 {"$set": {"is_default": "N"}}, session=session)
        if gid:
            result = await groups.update_one({"_id": int(gid)}, {"$set": {"is_default": "Y"}}, session=session)
            if not result.matched_count:
                raise ValueError("过滤规则组不存在")
        return True

    async def add_filter(self, name, default):
        async def apply(session):
            gid = await self.filter_id(name, session)
            if default == "Y":
                await self.default_filter(0, session)
            fields = {"is_default": default}
            if not gid:
                fields.update(group_name=str(name), note=None)
            return await self.save("config_filter_group", fields, gid, session=session)

        return await self.transaction(apply)

    async def restore_filters(self, groups):
        if not isinstance(groups, list) or not groups:
            raise ValueError("没有可恢复的内置规则组")

        async def apply(session):
            rules = self.db.config_filter_rules
            if any(g.get("default") == "Y" for g in groups):
                await self.default_filter(0, session)
            for group in groups:
                gid = int(group["id"])
                await rules.delete_many({"group_id": str(gid)}, session=session)
                document = {"_id": gid, "id": gid, "group_name": str(group["name"]),
                            "is_default": group.get("default") or "N", "note": group.get("note")}
                await self.db.config_filter_group.replace_one({"_id": gid}, document, upsert=True, session=session)
                rows = []
                for rule in group.get("rules", []):
                    rid = int(rule["id"])
                    rows.append({"_id": rid, "id": rid, "group_id": str(gid), "role_name": rule.get("name") or "",
                                 "priority": str(rule.get("priority") or ""), "include": rule.get("include"),
                                 "exclude": rule.get("exclude"), "size_limit": rule.get("size_limit"),
                                 "note": rule.get("note")})
                if rows:
                    await rules.insert_many(rows, session=session)
                for name, value in (("config_filter_group", gid),
                                    ("config_filter_rules", max((r["id"] for r in rows), default=0))):
                    await self.db.sequences.update_one({"_id": name}, {"$max": {"value": value}},
                                                       upsert=True, session=session)
            return True

        return await self.transaction(apply)

    async def message(self, fields, cid=None):
        async def apply(session):
            clients = self.db.message_client
            if fields.get("interactive") == 1:
                kind = fields.get("type")
                if kind is None:
                    current = await clients.find_one({"_id": int(cid)}, session=session)
                    if not current:
                        raise ValueError("消息客户端不存在")
                    kind = current["type"]
                await clients.update_many({"type": str(kind), "interactive": 1, "_id": {"$ne": int(cid or 0)}},
                                          {"$set": {"interactive": 0}}, session=session)
            if not await self.save("message_client", fields, cid, session=session):
                raise ValueError("消息客户端不存在")
            return True

        return await self.transaction(apply)

    async def retire_switch(self, switch):
        import json
        changed = 0
        clients = self.db.message_client
        async for doc in clients.find({}, {"switchs": 1}):
            try:
                values = json.loads(doc.get("switchs") or "[]")
            except (TypeError, ValueError):
                continue
            if isinstance(values, list) and switch in values:
                updated = json.dumps([item for item in values if item != switch], ensure_ascii=False)
                result = await clients.update_one({"_id": doc["_id"], "switchs": doc["switchs"]},
                                                  {"$set": {"switchs": updated}})
                changed += result.modified_count
        return changed

    async def exists(self, collection, where):
        return await self.db[collection].find_one(where, {"_id": 1}) is not None

    async def initialize_parsers(self, parsers):
        async def apply(session):
            for parser in parsers:
                await self.db.config_rss_parser.update_one(
                    {"_id": parser["id"]}, {"$setOnInsert": parser}, upsert=True, session=session)
            await self.db.sequences.update_one({"_id": "config_rss_parser"},
                {"$max": {"value": max(p["id"] for p in parsers)}}, upsert=True, session=session)
        await self.transaction(apply)

    async def advance_rss(self, tid, count, updated):
        # 旧导出包中处理量是十进制文本，增量和类型转换必须在同一次写入完成。
        previous = {"$convert": {"input": "$process_count", "to": "long", "onNull": 0}}
        result = await self.db.config_user_rss.update_one({"_id": int(tid)}, [
            {"$set": {"process_count": {"$toString": {"$add": [previous, int(count)]}},
                      "update_time": updated}}])
        return bool(result.matched_count)

    async def append_rss_media(self, tid, media):
        import json

        async def append(session):
            collection = self.db.config_user_rss
            query = {"_id": int(tid)}
            task = await collection.find_one(query, {"mediainfos": 1}, session=session)
            if not task:
                return False
            items = json.loads(task.get("mediainfos") or "[]")
            if any(i.get("id") == media["id"] and i.get("season") == media["season"] for i in items):
                return True
            items.append(media)
            await collection.update_one(query, {"$set": {"mediainfos": json.dumps(items)}}, session=session)
            return True

        return await self.transaction(append)

    async def get_dict(self, dtype, key):
        return await self.db.system_dict.find_one({"type": dtype, "key": key})

    async def set_dict(self, dtype, key, value, note):
        query = {"type": dtype, "key": key}
        change = {"$set": {"value": value}}
        if (await self.db.system_dict.update_one(query, change)).matched_count:
            return True
        uid = await next_id(self.db, "system_dict")
        try:
            await self.db.system_dict.insert_one({"_id": uid, "id": uid, **query, "value": value, "note": note})
        except DuplicateKeyError:
            if not (await self.db.system_dict.update_one(query, change)).matched_count:
                raise
        return True

    async def delete_dict(self, dtype, key):
        return (await self.db.system_dict.delete_one({"type": dtype, "key": key})).deleted_count
