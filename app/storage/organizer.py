"""整理任务与 MCP 清单共用的事务和路径占用。"""

from contextlib import contextmanager
from contextvars import ContextVar


from app.runtime.lifecycle import runtime
from app.storage.documents import next_id, reserve_ids
from app.storage.unit import SerializedUnit


class Organizer(SerializedUnit):
    lock_key = "organizer_lock"

    def find(self, name, query, *, order=None, limit=0, fields=None):
        async def fetch(db, tx):
            projection = {"_id": 0}
            if fields:
                projection.update(dict.fromkeys(fields, 1))
            cursor = db[name].find(query, projection, session=tx)
            if order:
                cursor = cursor.sort(order)
            return await cursor.limit(limit).to_list()
        return self.call(fetch)

    def first(self, name, query, order=None):
        rows = self.find(name, query, order=order, limit=1)
        return rows[0] if rows else None

    def recent(self, name, query, states, limit):
        active = self.find(name, {**query, "state": {"$in": states}}, order=[("cursor", -1)], limit=limit)
        if len(active) < limit:
            active.extend(self.find(name, {**query, "state": {"$nin": states}},
                                    order=[("cursor", -1)], limit=limit - len(active)))
        return active

    def add(self, name, **row):
        async def save(db, tx):
            if name in ("mcp_batches", "mcp_plans", "mcp_actions", "transfer_tasks"):
                row["cursor"] = await next_id(db, name + "_cursor", session=tx)
            if name == "mcp_actions":
                row["_id"] = {"batch": row["batch"], "file": row["file"]}
            elif "id" in row:
                row["_id"] = row["id"]
            await db[name].insert_one(row, session=tx)
        self.call(save)

    def add_files(self, batch):
        if not batch:
            return

        async def save(db, tx):
            ids = await reserve_ids(db, "mcp_files", len(batch), session=tx)
            await db.mcp_files.insert_many([
                dict(_id=i, seq=i, id=fid, plan=plan, path=path, stamp=stamp, size=size,
                     status="pending", target=None, evidence=None)
                for i, (fid, plan, path, stamp, size) in zip(ids, batch)
            ], session=tx)
        self.call(save)

    def change(self, name, query, values=None, inc=None):
        changes = {}
        if values:
            changes["$set"] = values
        if inc:
            changes["$inc"] = inc
        return self.call(lambda db, tx: db[name].update_many(query, changes, session=tx)).matched_count

    def delete(self, name, query):
        return self.call(lambda db, tx: db[name].delete_many(query, session=tx)).deleted_count

    def count(self, name, query):
        return self.call(lambda db, tx: db[name].count_documents(query, session=tx))

    def file_counts(self, plan):
        async def counts(db, tx):
            cursor = await db.mcp_files.aggregate([
                {"$match": {"plan": plan}}, {"$group": {"_id": "$status", "count": {"$sum": 1}}}
            ], session=tx)
            return {row["_id"]: row["count"] async for row in cursor}
        return self.call(counts)


_current = ContextVar("organizer_session", default=None)


@contextmanager
def store(write=False):
    # 管理接口的令牌、目录授权、批次变更和审计共用一次提交。
    current = _current.get()
    if current is not None:
        if write and current.read_only:
            raise RuntimeError("只读快照不能写入整理任务")
        yield current
        return
    unit = Organizer(not write)
    runtime.service(unit.begin).result()
    token = _current.set(unit)
    try:
        yield unit
    except BaseException:
        runtime.service(lambda _: unit.end(False)).result()
        raise
    else:
        runtime.service(lambda _: unit.end(True)).result()
    finally:
        _current.reset(token)
