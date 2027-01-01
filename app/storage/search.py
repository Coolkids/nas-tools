"""搜索任务、结果及订阅源去重。"""

import hashlib

from pymongo import UpdateOne

from app.storage.documents import next_id, reserve_ids


def digest(*values):
    """保持旧数据库唯一键摘要的字节编码。"""
    result = hashlib.sha256()
    for value in values:
        if value is None:
            return None
        data = str(value).encode("utf-8", "surrogatepass")
        result.update(len(data).to_bytes(8, "big"))
        result.update(data)
    return result.hexdigest()


class SearchRepository:
    def __init__(self, database):
        self.db = database
        self.tasks = database.search_task
        self.results = database.search_result_info

    async def replace_results(self, keyword, rows):
        if not rows:
            return True
        ids = await reserve_ids(self.db, self.results.name, len(rows))
        documents = [dict(row, _id=uid, id=uid) for uid, row in zip(ids, rows)]

        async def replace(session):
            if keyword:
                await self.results.delete_many({"keyword": str(keyword)}, session=session)
            await self.results.insert_many(documents, session=session)
            return True

        async with self.db.client.start_session() as session:
            return await session.with_transaction(replace)

    async def save_task(self, keyword, status, start_time=None, end_time=None, message=None):
        if not isinstance(keyword, str) or not keyword:
            raise ValueError("搜索关键词不能为空")
        where = {"keyword": keyword, "keyword_hash": digest(keyword)}
        fields = {"status": status}
        timing = {"start_time": start_time, "end_time": end_time, "message": message}
        fields.update({k: v for k, v in timing.items() if v is not None or status == "pending"})
        if (await self.tasks.update_one(where, {"$set": fields})).matched_count:
            return True
        uid = await next_id(self.db, self.tasks.name)
        initial = {k: None for k in timing if k not in fields}
        await self.tasks.update_one(where, {"$set": fields, "$setOnInsert": dict(initial, _id=uid, id=uid)},
                                    upsert=True)
        return True

    async def list_tasks(self, limit=20):
        if limit <= 0:
            return []
        return await self.tasks.find().sort("_id", -1).limit(limit).to_list()

    async def cleanup(self, *, keyword=None, limit=None, active=None):
        async def remove(session):
            keep = set(active or ())
            if keyword is not None:
                query = {"keyword": str(keyword)}
            elif limit is not None:
                candidates = self.tasks.find({}, {"keyword": 1, "status": 1}, session=session)
                keys = [row["keyword"] async for row in candidates.sort("_id", -1).skip(limit)
                        if row["status"] not in {"pending", "running"}]
                query = {"keyword": {"$in": keys}}
            elif active is not None:
                pending = self.tasks.find({"status": {"$in": ["running", "pending"]}}, {"keyword": 1}, session=session)
                async for row in pending:
                    if row.get("keyword"):
                        keep.add(row["keyword"])
                query = {"keyword": {"$nin": list(keep)}}
            else:
                raise ValueError("缺少清理条件")
            results = await self.results.delete_many(query, session=session)
            tasks = await self.tasks.delete_many(query, session=session)
            return {"deleted_results": results.deleted_count, "deleted_tasks": tasks.deleted_count,
                    "skipped_tasks": len(keep)}

        async with self.db.client.start_session() as session:
            return await session.with_transaction(remove)

    async def mark_torrents(self, rows):
        if not rows:
            return 0
        ids = await reserve_ids(self.db, "rss_torrents", len(rows))
        requests = []
        for uid, row in zip(ids, rows):
            url = row.get("enclosure") or None
            where = ({"enclosure_hash": digest(url), "enclosure": url} if url
                     else {"torrent_name": row["torrent_name"], "enclosure": None})
            values = {k: v for k, v in row.items() if k != "enclosure"}
            requests.append(UpdateOne(where, {"$set": values, "$setOnInsert": {"_id": uid, "id": uid}}, upsert=True))
        await self.db.rss_torrents.bulk_write(requests)
        return len(rows)

    async def add_douban(self, fields):
        uid = await next_id(self.db, "douban_medias")
        await self.db.douban_medias.update_one({"name": fields["name"]},
            {"$setOnInsert": dict(fields, _id=uid, id=uid)}, upsert=True)
        return True
