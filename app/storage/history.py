"""文件转移与下载记录。只操作数据库，不重放文件操作或下载请求。"""

import re

from pymongo import UpdateOne

from app.storage.documents import next_id, reserve_ids
from app.storage.search import digest

ORDER = [("date", -1), ("_id", -1)]


def match_text(value, *fields):
    if not value:
        return {}
    pattern = re.compile(re.escape(str(value)), re.I)
    return {"$or": [{field: pattern} for field in fields]}


class HistoryRepository:
    def __init__(self, db):
        self.db = db

    async def remember(self, name, key, fields):
        uid = await next_id(self.db, name)
        await self.db[name].update_one(key, {"$setOnInsert": dict(fields, _id=uid, id=uid)}, upsert=True)
        return True

    async def transfers(self, search, page, size):
        query = match_text(search, "source_filename", "title")
        async with self.db.client.start_session(snapshot=True) as session:
            total = await self.db.transfer_history.count_documents(query, session=session)
            cursor = self.db.transfer_history.find(query, session=session).sort(ORDER)
            return total, await cursor.skip((page - 1) * size).limit(size).to_list()

    async def statistics(self, begin):
        rows = await self.db.transfer_history.aggregate([
            {"$match": {"date": {"$gt": begin}}},
            {"$group": {"_id": {"day": {"$substrBytes": ["$date", 0, 10]}, "type": "$type"},
                        "total": {"$sum": 1}}},
            {"$sort": {"_id.day": 1, "_id.type": 1}},
        ])
        return [(r["_id"]["type"], r["_id"]["day"], r["total"]) async for r in rows]

    async def downloads(self, limit, offset=0, keyword=None, cursor=None):
        query = match_text(keyword, "title", "site", "torrent")
        if cursor is not None:
            date, uid = cursor["date"], cursor["id"]
            before = [{"date": date, "_id": {"$lt": uid}}]
            if date is not None:
                before.extend([{"date": {"$lt": date}}, {"date": None}])
            query = {"$and": [query, {"$or": before}]}
        return await self.db.download_history.find(query).sort(ORDER).skip(offset).limit(limit).to_list()

    async def prune(self, name, date_field, cutoff, maximum, batch_size):
        collection = self.db[name]
        total = 0
        for query, skip in (({date_field: {"$lt": cutoff}}, 0), ({}, maximum)):
            while True:
                rows = collection.find(query, {"_id": 1}).sort([(date_field, -1), ("_id", -1)])
                ids = [row["_id"] async for row in rows.skip(skip).limit(batch_size)]
                if not ids:
                    break
                result = await collection.delete_many({"_id": {"$in": ids}, **query})
                total += result.deleted_count
        return total

    async def sync_paths(self, dest):
        return {item["path"] async for item in self.db.sync_history.find({"dest": dest}, {"path": 1})}

    async def sync_batch(self, records):
        if not records:
            return 0
        ids = await reserve_ids(self.db, "sync_history", len(records))
        updates = []
        for uid, ((path, dest), src) in zip(ids, records.items()):
            key = {"path_dest_hash": digest(path, dest), "path": path, "dest": dest}
            updates.append(UpdateOne(key, {"$set": {"src": src}, "$setOnInsert": {"_id": uid, "id": uid}},
                                     upsert=True))
        await self.db.sync_history.bulk_write(updates)
        return len(records)

    async def clear_blacklist(self):
        async def clear(session):
            await self.db.transfer_blacklist.delete_many({}, session=session)
            await self.db.sync_history.delete_many({}, session=session)
            return True

        async with self.db.client.start_session() as session:
            return await session.with_transaction(clear)
