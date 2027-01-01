"""媒体库快照。每次写入、发布和清理都通过同一作业文档校验租约。"""

import time
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from app.storage.documents import next_id, reserve_ids


def identifier(value):
    return None if value is None else str(value)


class MediaRepository:
    def __init__(self, database):
        self.db = database
        self.jobs = database.mediasync_sync_jobs
        self.stats = database.mediasync_statistics
        self.items = database.mediasync_items

    async def transaction(self, callback):
        async with self.db.client.start_session() as session:
            return await session.with_transaction(callback)

    async def acquire(self, server, seconds):
        if not server or seconds <= 0:
            return None

        async def claim(tx):
            job = await self.jobs.find_one({"_id": server}, session=tx)
            now = time.time()
            if job and job["lease_until"] > now:
                return None
            stats = await self.stats.find_one({"server": server}, session=tx)
            lease = dict(server=server, job_id=uuid4().hex, generation_id=uuid4().hex,
                         expected_active_generation=stats["active_generation"] if stats else "legacy",
                         lease_token=int(job["lease_token"] if job else 0) + 1,
                         lease_until=now + seconds, lease_seconds=seconds)
            await self.jobs.replace_one({"_id": server}, {**lease, "status": "RUNNING", "updated_at": now},
                                        upsert=True, session=tx)
            return lease

        try:
            return await self.transaction(claim)
        except DuplicateKeyError:
            # 首次建作业时另一实例可能同时抢到服务器主键。
            if await self.jobs.find_one({"_id": server, "lease_until": {"$gt": time.time()}}):
                return None
            raise

    @staticmethod
    def owner(lease):
        return {"_id": lease["server"], "job_id": lease["job_id"], "lease_token": lease["lease_token"],
                "generation_id": lease["generation_id"], "lease_until": {"$gt": time.time()}}

    async def heartbeat(self, lease, seconds, status=None):
        now = time.time()
        changes = {"updated_at": now}
        if status:
            changes.update(status=status, lease_until=0)
        else:
            changes["lease_until"] = now + seconds
        result = await self.jobs.update_one(self.owner(lease), {"$set": changes})
        return bool(result.matched_count)

    async def guard(self, tx, lease, status):
        query = self.owner(lease)
        if status in ("WRITING", "CLEANUP_PENDING"):
            query["status"] = {"$in": ["RUNNING", "WRITING"]}
        now = time.time()
        result = await self.jobs.update_one(query, {"$set": {
            **({"status": status} if status else {}), "updated_at": now, "lease_until": now + lease["lease_seconds"]
        }}, session=tx)
        if not result.matched_count:
            raise RuntimeError("媒体同步租约失效或作业阶段已改变")

    async def write(self, lease, items):
        if not items:
            return 0
        rows = [dict(server=lease["server"], generation_id=lease["generation_id"],
                     library=item.get("library"), item_id=identifier(item["id"]), item_type=item["type"],
                     title=item["title"], orgin_title=item.get("originalTitle"), year=identifier(item.get("year")),
                     tmdbid=identifier(item.get("tmdbid")), imdbid=identifier(item.get("imdbid")),
                     path=item.get("path")) for item in items]

        async def save(tx):
            await self.guard(tx, lease, "WRITING")
            ids = await reserve_ids(self.db, self.items.name, len(rows), session=tx)
            await self.items.insert_many([dict(row, _id=i, id=i) for row, i in zip(rows, ids)], session=tx)
            return len(rows)
        return await self.transaction(save)

    async def publish(self, lease, movies, series):
        server, generation = lease["server"], lease["generation_id"]

        async def switch(tx):
            query = {"server": server, "generation_id": generation}
            cursor = await self.items.aggregate([
                {"$match": query},
                {"$group": {"_id": {"$toLower": "$item_type"}, "count": {"$sum": 1}}}
            ], session=tx)
            counts = {row["_id"]: row["count"] async for row in cursor}
            if (counts.get("movie", 0) != movies or counts.get("series", 0) + counts.get("show", 0) != series
                    or sum(counts.values()) != movies + series):
                raise RuntimeError("媒体快照数量不一致，拒绝发布")
            stats = await self.stats.find_one({"server": server}, session=tx)
            if (stats["active_generation"] if stats else "legacy") != lease["expected_active_generation"]:
                raise RuntimeError("活动媒体代次已变化，拒绝发布")
            await self.guard(tx, lease, "CLEANUP_PENDING")
            values = dict(server=server, active_generation=generation, total_count=str(movies + series),
                          movie_count=str(movies), tv_count=str(series), update_time=time.strftime("%Y-%m-%d %H:%M:%S"))
            if stats:
                await self.stats.update_one({"_id": stats["_id"]}, {"$set": values}, session=tx)
            else:
                uid = await next_id(self.db, self.stats.name, session=tx)
                await self.stats.insert_one(dict(values, _id=uid, id=uid), session=tx)
            return dict(generation_id=generation, total_count=movies + series, movie=movies, series=series)
        return await self.transaction(switch)

    async def cleanup(self, lease, size, generation):
        server = lease["server"]

        async def remove(tx):
            await self.guard(tx, lease, None)
            stats = await self.stats.find_one({"server": server}, session=tx)
            active = stats["active_generation"] if stats else "legacy"
            if generation == active:
                raise RuntimeError("禁止清理当前活动媒体代次")
            query = {"server": server, "generation_id": generation or {"$ne": active}}
            ids = [r["_id"] async for r in self.items.find(query, {"_id": 1}, session=tx).limit(size)]
            if not ids:
                return 0
            return (await self.items.delete_many({"_id": {"$in": ids}}, session=tx)).deleted_count

        total = 0
        while removed := await self.transaction(remove):
            total += removed
        return total

    async def stale(self):
        return await self.jobs.distinct("server", {"lease_until": {"$lte": time.time()},
                                                   "status": {"$nin": ["SUCCEEDED", "INTERRUPTED"]}})

    async def exists(self, server, title, year, tmdbid):
        if not server or not title:
            return False
        match = {"server": server, "title": str(title)}
        if year:
            match["year"] = str(year)
        query = match
        if tmdbid:
            match["tmdbid"] = {"$in": [None, "", str(tmdbid)]}
            query = {"$or": [{"tmdbid": str(tmdbid)}, match]}
        # 统计与明细从同一快照读取，避免发布后清理旧数据导致漏查。
        async with self.db.client.start_session(snapshot=True) as tx:
            stats = {r["server"]: r["active_generation"] async for r in self.stats.find({}, session=tx)}
            active = [{"server": key, "generation_id": value} for key, value in stats.items()]
            active.append({"server": {"$nin": list(stats)}, "generation_id": "legacy"})
            return await self.items.find_one({"$and": [query, {"$or": active}]}, {"_id": 1}, session=tx) is not None
