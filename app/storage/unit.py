"""供同步业务线程使用的 MongoDB 事务入口，客户端和会话仅由应用循环操作。"""

import asyncio
from pymongo.errors import PyMongoError
from contextlib import contextmanager
from types import SimpleNamespace

from app.runtime.lifecycle import runtime
from app.storage.documents import next_id


class Unit:
    def __init__(self, read_only):
        self.read_only = read_only

    async def begin(self, resources):
        self.storage = resources.storage
        self.db = resources.storage.database
        self.session = self.db.client.start_session(snapshot=self.read_only)
        if not self.read_only:
            await self.session.start_transaction()

    async def end(self, success):
        try:
            if not self.read_only:
                if success:
                    await self.session.commit_transaction()
                else:
                    await self.session.abort_transaction()
        finally:
            await self.session.end_session()

    def call(self, operation):
        return runtime.service(lambda _: operation(self.db, self.session)).result()

    def get(self, name, uid):
        return self.one(name, {"_id": uid})

    def one(self, name, query):
        row = self.call(lambda db, tx: db[name].find_one(query, session=tx))
        return SimpleNamespace(**row) if row else None

    def rows(self, name, query=None, order=None, limit=0):
        async def fetch(db, tx):
            cursor = db[name].find(query or {}, session=tx).sort(order or [("_id", 1)])
            return [SimpleNamespace(**doc) async for doc in cursor.limit(limit)]
        return self.call(fetch)

    def insert(self, name, /, **fields):
        async def add(db, tx):
            if "id" not in fields:
                fields["id"] = await next_id(db, name, session=tx)
            await db[name].insert_one({"_id": fields["id"], **fields}, session=tx)
        self.call(add)

    def update(self, name, query, changes, *, upsert=False):
        result = self.call(lambda db, tx: db[name].update_one(query, {"$set": changes}, upsert=upsert, session=tx))
        return result.matched_count


@contextmanager
def transaction(*, read_only=False):
    unit = Unit(read_only)
    runtime.service(unit.begin).result()
    try:
        yield unit
    except BaseException:
        runtime.service(lambda _: unit.end(False)).result()
        raise
    else:
        runtime.service(lambda _: unit.end(True)).result()


class SerializedUnit(Unit):
    async def begin(self, resources):
        await super().begin(resources)
        if self.read_only:
            return
        # 同一业务域的写事务先竞争同一文档，读快照不参与竞争。
        for attempt in range(150):
            try:
                await self.db.sequences.update_one({"_id": self.lock_key}, {"$inc": {"value": 1}},
                                                   upsert=True, session=self.session)
                return
            except PyMongoError as exc:
                if self.session.in_transaction:
                    await self.session.abort_transaction()
                if attempt == 149 or not (exc.has_error_label("TransientTransactionError") or exc.code == 11000):
                    await self.session.end_session()
                    raise
                await asyncio.sleep(min(.1, .005 * (attempt + 1)))
                await self.session.start_transaction()
