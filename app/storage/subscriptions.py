"""电影与剧集订阅，按事务维护缺集、跟踪实例和完成记录。"""

import time
from uuid import uuid4

from app.storage.documents import next_id
from app.storage.history import match_text

COLLECTIONS = {"MOV": "rss_movies", "TV": "rss_tvs"}


def season_number(doc):
    value = str(doc.get("season") or "").upper().removeprefix("S")
    return int(value) if value.isdecimal() and len(value) <= 4 else None


def watch_document(kind, row):
    uid = uuid4().hex
    return dict(_id=uid, id=uid, kind=kind, rss_id=row["_id"], tmdb=row.get("tmdbid"),
                season=season_number(row), since=int(time.time()), progress=None, checked=None,
                succeeded=None, error=None, schedule=None, received=None, ended=None)


class SubscriptionRepository:
    def __init__(self, db):
        self.db = db
        self.watch = db.subscription_watch
        self.detail = db.rss_tv_episodes

    async def transaction(self, callback):
        async with self.db.client.start_session() as session:
            return await session.with_transaction(callback)

    async def begin_search(self, kind, rssid):
        result = await self.db[COLLECTIONS[kind]].update_one(
            {"_id": int(rssid)}, {"$set": {"state": "S"}})
        return bool(result.matched_count)

    async def reset_searching(self, kind, rssid=None):
        """启动时恢复全部中断的搜索，运行中只清理指定订阅。"""
        query = {"state": "S"}
        if rssid is not None:
            query["_id"] = int(rssid)
        result = await self.db[COLLECTIONS[kind]].update_many(query, {"$set": {"state": "R"}})
        return result.modified_count

    async def find_id(self, kind, title, year=None, season=None, tmdbid=None):
        if not title:
            return ""
        collection = self.db[COLLECTIONS[kind]]
        where = {"season": str(season)} if season else {}
        if tmdbid:
            found = await collection.find_one({**where, "tmdbid": str(tmdbid)})
            if found:
                return found["_id"]
            where["tmdbid"] = {"$in": ["", None]}
        where["name"] = str(title)
        if year:
            where["year"] = str(year)
        found = await collection.find_one(where)
        return found["_id"] if found else ""

    async def save(self, kind, fields, rssid=None, session=None):
        if session is None:
            return await self.transaction(lambda tx: self.save(kind, fields, rssid, tx))
        # 同类新增和修改先写同一版本号，避免并发事务在各自快照中均查不到重复项。
        await self.db.sequences.update_one({"_id": "subscription-write-" + kind},
            {"$inc": {"value": 1}}, upsert=True, session=session)
        collection = self.db[COLLECTIONS[kind]]
        identity = int(rssid) if rssid else None
        title = {"name": fields["name"], "year": fields["year"]}
        if fields.get("season"):
            title["season"] = fields["season"]
        alternatives = [title]
        if str(fields.get("tmdbid")).isdigit():
            tmdb = {"tmdbid": fields["tmdbid"]}
            if kind == "TV":
                tmdb["season"] = fields["season"]
            alternatives.append(tmdb)
        if await collection.find_one({"_id": {"$ne": identity}, "$or": alternatives}, session=session):
            return 9
        if identity is None:
            identity = await next_id(self.db, collection.name, session=session)
        elif not await collection.find_one({"_id": identity}, session=session):
            return -1
        doc = dict(fields, id=identity, _id=identity, filter_order=None)
        await collection.replace_one({"_id": identity}, doc, upsert=True, session=session)
        if kind == "TV" and rssid:
            await self.detail.delete_many({"rssid": str(identity)}, session=session)
        await self.ensure_watch(kind, doc, session)
        return 0

    async def ensure_watch(self, kind, row, session):
        query = {"kind": kind, "rss_id": row["_id"], "ended": None}
        previous = await self.watch.find_one(query, session=session)
        if previous and previous["tmdb"] == row.get("tmdbid") and previous["season"] == season_number(row):
            return previous
        if previous:
            await self.watch.update_many(query, {"$set": {"ended": int(time.time())}}, session=session)
        doc = watch_document(kind, row)
        await self.watch.insert_one(doc, session=session)
        return doc

    async def remove(self, kind, query, session=None):
        if session is None:
            return await self.transaction(lambda tx: self.remove(kind, query, tx))
        collection = self.db[COLLECTIONS[kind]]
        ids = [row["_id"] async for row in collection.find(query, {"_id": 1}, session=session)]
        if not ids:
            return False
        await self.watch.update_many({"kind": kind, "rss_id": {"$in": ids}, "ended": None},
                                     {"$set": {"ended": int(time.time())}}, session=session)
        if kind == "TV":
            await self.detail.delete_many({"rssid": {"$in": [str(i) for i in ids]}}, session=session)
        await collection.delete_many({"_id": {"$in": ids}}, session=session)
        return True

    async def episodes(self, rid, session=None):
        row = await self.detail.find_one({"rssid": str(rid)}, session=session)
        if row is None:
            return None
        return [int(ep) for ep in (row["episodes"] or "").split(",") if ep.strip()]

    async def write_episodes(self, rid, episodes, session=None):
        if session is None:
            return await self.transaction(lambda tx: self.write_episodes(rid, episodes, tx))
        if not await self.db.rss_tvs.find_one({"_id": int(rid)}, session=session):
            return False
        query = {"rssid": str(rid)}
        fields = {"episodes": ",".join(str(i) for i in (episodes or []))}
        if not (await self.detail.update_one(query, {"$set": fields}, session=session)).matched_count:
            uid = await next_id(self.db, self.detail.name, session=session)
            await self.detail.insert_one(dict(query, **fields, id=uid, _id=uid), session=session)
        return True

    async def update_tv(self, rid, fields, episodes=None):
        async def apply(session):
            row = await self.db.rss_tvs.find_one({"_id": int(rid)}, session=session)
            if not row:
                return False
            changes = fields.copy()
            missing = episodes
            if "total" in changes:
                total = changes["total"]
                if row["total_ep"] and row["total_ep"] != total:
                    return False
                start, old = row["current_ep"] or 1, row["total"] or 0
                previous = await self.episodes(rid, session)
                if previous is None:
                    lack = row["lack"] if row["lack"] is not None else old
                    previous = range(max(start, old - lack + 1), old + 1)
                missing = sorted({ep for ep in previous if start <= ep <= total}
                                 | set(range(max(start, old + 1), total + 1)))
            if missing is not None:
                changes["lack"] = len(missing)
                await self.write_episodes(rid, missing, session)
            await self.db.rss_tvs.update_one({"_id": int(rid)}, {"$set": changes}, session=session)
            return True
        return await self.transaction(apply)

    async def archive(self, fields, session=None):
        uid = await next_id(self.db, "rss_history", session=session)
        key = {"type": fields["type"], "rssid": fields["rssid"]}
        doc = dict(fields, id=uid, _id=uid, note=None, finish_time=time.strftime("%Y-%m-%d %H:%M:%S"))
        await self.db.rss_history.update_one(key, {"$setOnInsert": doc}, upsert=True, session=session)
        return True

    async def finish(self, rid, kind, image, desc):
        async def apply(session):
            query = {"_id": int(rid)}
            row = await self.db[COLLECTIONS[kind]].find_one(query, session=session)
            if not row:
                return 0
            fields = {k: row.get(k) for k in ("name", "keyword", "year", "tmdbid", "season")}
            fields.update(type=kind, rssid=str(rid), image=image, desc=desc, start=row.get("current_ep"),
                          total=row.get("total_ep") or row.get("total"))
            await self.archive(fields, session)
            await self.remove(kind, query, session)
            return 1
        return await self.transaction(apply)

    async def history(self, kind, rid, page, size, keyword):
        query = match_text(keyword, "name")
        if kind:
            query["type"] = str(kind)
        if rid:
            query = {"_id": int(rid)}
        async with self.db.client.start_session(snapshot=True) as session:
            history = self.db.rss_history
            total = await history.count_documents(query, session=session)
            rows = history.find(query, session=session).sort([("finish_time", -1), ("_id", -1)])
            return await rows.skip(0 if rid else (page - 1) * size).limit(size).to_list(), total
