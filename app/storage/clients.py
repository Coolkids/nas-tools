"""每个应用循环独占异步客户端，不向同步 SDK 工作线程传递连接。"""

import time
from uuid import uuid4

from app.storage.command_metrics import MongoCommands
from app.storage.metrics import StorageMetrics
from app.storage.configuration import ConfigurationRepository
from app.storage.search import SearchRepository
from app.storage.history import HistoryRepository
from app.storage.media import MediaRepository
from app.storage.subscriptions import SubscriptionRepository

from pymongo import AsyncMongoClient
from valkey.asyncio import Valkey
from valkey.exceptions import ValkeyError


class StorageClients:
    def __init__(self, settings, directory):
        self.prefix = settings.valkey.prefix
        self.commands = MongoCommands(settings.mongodb.database)
        self.mongo = AsyncMongoClient(event_listeners=[self.commands],
                                      **settings.mongodb.client_options(directory))
        self.database = self.mongo[settings.mongodb.database]
        self.configuration = ConfigurationRepository(self.database)
        self.search = SearchRepository(self.database)
        self.history = HistoryRepository(self.database)
        self.media = MediaRepository(self.database)
        self.subscriptions = SubscriptionRepository(self.database)
        self.cache = Valkey(**settings.valkey.client_options())
        self.metrics = StorageMetrics(self, settings)

    async def open(self):
        hello = await self.mongo.admin.command("hello")
        if not hello.get("setName") and hello.get("msg") != "isdbgrid":
            raise RuntimeError("MongoDB 需要支持事务的副本集或分片集群")
        probe = self.prefix + "startup:" + uuid4().hex
        if not await self.cache.set(probe, "ready", nx=True, ex=15) or await self.cache.get(probe) != b"ready":
            raise RuntimeError("Valkey 读写检查失败")
        await self.cache.delete(probe)
        return (await self.mongo.server_info())["version"]

    async def close(self):
        await self.metrics.close()
        try:
            await self.cache.aclose()
        finally:
            await self.mongo.close()

    async def read_cache(self, cache, key):
        wire = cache.store._key(cache.name, key)
        try:
            raw = await self.cache.get(wire)
        except (ValkeyError, OSError) as error:
            from app.alerts import storage_error
            storage_error(error)
            if cache.name == "TokenCache":
                raise
            return None
        record = cache.store._unpack(wire, raw)
        return record[1] if record else None

    async def write_cache(self, cache, key, value):
        wire = cache.store._key(cache.name, key)
        ttl = cache.ttl
        expires = time.time() + ttl if ttl else None
        payload = cache.store._pack(wire, (key, value, expires))
        try:
            return await self.cache.set(wire, payload, ex=ttl or None)
        except (ValkeyError, OSError) as error:
            from app.alerts import storage_error
            storage_error(error)
            if cache.name == "TokenCache":
                raise
            return False
