"""识别事务。仅记录写事务中读取后发生变化的文档，按集合批量提交。"""

from contextlib import contextmanager
from collections import defaultdict

from pymongo import InsertOne, ReplaceOne

from app.runtime.lifecycle import runtime
from app.storage.unit import SerializedUnit, Unit
from app.storage.recognition import StateRow


class RecognitionSession(SerializedUnit):
    lock_key = "recognition_lock"

    def __init__(self, read_only):
        super().__init__(read_only)
        self.tracked = {}

    def track(self, model, doc):
        row = model(**{k.upper(): v for k, v in doc.items() if k not in ("_id", "view")})
        if self.read_only:
            return row
        return self.tracked.setdefault((model, repr(doc["_id"])), (row, vars(row).copy()))[0]

    def add(self, row):
        if self.read_only:
            raise RuntimeError("只读快照无法写入")
        values = tuple(getattr(row, field.upper()) for field in row.keys)
        key = row.identity(values[0] if len(values) == 1 else values)
        self.tracked[type(row), repr(key)] = (row, None)

    def get(self, model, key):
        uid = model.identity(key)
        entry = self.tracked.get((model, repr(uid)))
        if entry:
            return entry[0]
        doc = self.call(lambda db, tx: db[model.collection].find_one({"_id": uid}, session=tx))
        return self.track(model, doc) if doc else None

    def documents(self, model, query, *, order=None, skip=0, limit=0, fields=None):
        async def fetch(db, tx):
            cursor = db[model.collection].find(query, fields, session=tx)
            if order:
                cursor = cursor.sort(order)
            return await cursor.skip(skip).limit(limit).to_list()
        return self.call(fetch)

    def records(self, model, query, **options):
        return [self.track(model, doc) for doc in self.documents(model, query, **options)]

    def aggregate(self, model, pipeline):
        async def fetch(db, tx):
            cursor = await db[model.collection].aggregate(pipeline, session=tx)
            return await cursor.to_list()
        return self.call(fetch)

    def count(self, model, query):
        return self.call(lambda db, tx: db[model.collection].count_documents(query, session=tx))

    def distinct(self, model, key, query):
        # 分片集合的事务内通过聚合去重。
        rows = self.aggregate(model, [{"$match": query}, {"$group": {"_id": "$" + key}}])
        return [row["_id"] for row in rows]

    def remove(self, model, query):
        return self.call(lambda db, tx: db[model.collection].delete_many(query, session=tx)).deleted_count

    def delete(self, row):
        uid = row.document()["_id"]
        entry = self.tracked.pop((type(row), repr(uid)), None)
        if not entry or entry[1] is not None:
            self.remove(type(row), {"_id": uid})

    def flush(self):
        writes = defaultdict(list)
        for row, original in self.tracked.values():
            if original == vars(row):
                continue
            doc = row.document()
            writes[row.collection].append(InsertOne(doc) if original is None else
                                          ReplaceOne({"_id": doc["_id"]}, doc))

        async def save(db, tx):
            for name, operations in writes.items():
                await db[name].bulk_write(operations, session=tx)
        if writes:
            self.call(save)
        self.tracked.clear()


@contextmanager
def recognition_transaction(lock=True, *, write=False):
    session = RecognitionSession(not (lock or write))
    # 独立用量写入只依赖调用编号唯一性，无需竞争识别历史清理锁。
    if write and not lock:
        runtime.service(lambda resources: Unit.begin(session, resources)).result()
    else:
        runtime.service(session.begin).result()
    try:
        state = None
        if lock:
            state = session.get(StateRow, "history")
            if state is None:
                state = StateRow(STATE_ID="history")
                session.add(state)
        yield session, state
        session.flush()
    except BaseException:
        runtime.service(lambda _: session.end(False)).result()
        raise
    else:
        runtime.service(lambda _: session.end(True)).result()
