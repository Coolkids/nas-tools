"""Valkey 业务缓存。同步入口供既有业务工作线程调用。"""

import hashlib
import hmac
import math
import os
from pathlib import Path
import pickle
import re
import secrets
import tempfile
from threading import RLock
import time

from valkey import Valkey
from valkey.exceptions import ValkeyError

from app.storage.settings import ValkeySettings
from app.utils.cache_atomic import AtomicCacheMixin, V3_NAMESPACES

RECOGNITION_SPOOL = "recognition_v3_spool"

CACHE_NAMESPACE_REGISTRY = (
    "tmdb_supply", "TmdbWebSearchCache", "TorznabCache", "WebSearchCache",
    "WebMediaInfoCache", "TmdbEnTitleCache", "TmdbHotMoviesCache", "TmdbHotTvsCache",
    "TmdbNewMoviesCache", "TmdbNewTvsCache", "TmdbUpcomingMoviesCache", "TmdbTrendingCache",
    "TmdbSeasonDetailCache", "tmdb_metadata", "bangumi", "douban_api",
    "douban_detail", "douban_user", "fanart", "web_request", "wallpaper", "tmdb_request",
    "recognition_tmdb", "recognition_decision", "recognition_parse",
) + V3_NAMESPACES


def instance_secret(directory):
    """所有业务进程共享本地凭据，避免读取外部实例中其他应用写入的序列化值。"""
    path = directory / ".valkey-signing-key"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory) as stream:
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(stream.fileno())
            try:
                os.link(stream.name, path)
            except FileExistsError:
                pass
    secret = path.read_bytes()
    if len(secret) != 32:
        raise RuntimeError("Valkey 缓存凭据损坏")
    return secret


class CacheStore(AtomicCacheMixin):
    def __init__(self):
        self._lock = RLock()
        self._connection = None
        self.revision = 0

    @property
    def _client(self):
        with self._lock:
            if self._connection is None:
                from config import Config
                settings = ValkeySettings.model_validate(Config().get_config("valkey") or {})
                directory = Path(Config().get_config_path())
                self._secret = instance_secret(directory)
                generation = (directory / "db" / "cache-generation").read_bytes()
                if not generation:
                    raise RuntimeError("缺少业务缓存版本")
                self._base = settings.prefix + hashlib.sha256(self._secret + generation).hexdigest()[:32] + ":"
                self._connection = Valkey(**settings.client_options())
                self._endpoint = dict(mode=settings.mode, host=settings.host or "127.0.0.1",
                                      port=settings.port, db=settings.db, tls=settings.tls)
            return self._connection

    @property
    def generation(self):
        self._client
        return hashlib.sha256(self._base.encode()).hexdigest()[:32]

    def initialize(self):
        self._client.ping()
        self.rebuild_recognition_indexes()

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
                self.revision += 1

    def status(self):
        with self._lock:
            self._client
            return {"backend": "valkey", "configured_backend": "valkey", **self._endpoint}

    def _prefix(self, namespace):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", namespace):
            raise ValueError("缓存命名空间无效")
        self._client
        return self._base + namespace + ":"

    def _call(self, namespace, operation, blocked=None):
        # 原子操作遇到连接错误直接失败，不能用本地缓存替代分布式租约。
        try:
            return operation()
        except (ValkeyError, OSError) as error:
            from app.alerts import storage_error
            storage_error(error)
            raise

    def _key(self, namespace, key):
        return self._prefix(namespace) + hashlib.sha256(pickle.dumps(key, protocol=4)).hexdigest()

    def _pack(self, wire_key, record):
        data = pickle.dumps(record, protocol=5)
        return hmac.digest(self._secret, wire_key.encode() + data, "sha256") + data

    def _unpack(self, wire_key, raw):
        if raw is None:
            return None
        signature = hmac.digest(self._secret, wire_key.encode() + raw[32:], "sha256")
        if not hmac.compare_digest(signature, raw[:32]):
            raise ValueError("Valkey 缓存签名不匹配")
        record = pickle.loads(raw[32:])
        return record if record[2] is None or record[2] > time.time() else None

    def get(self, namespace, key):
        if namespace in V3_NAMESPACES:
            value = self.envelope_get(namespace, key)
            return (key, value, value["stale_until"]) if value is not None else None
        wire_key = self._key(namespace, key)
        try:
            return self._unpack(wire_key, self._client.get(wire_key))
        except (ValkeyError, OSError) as error:
            from app.alerts import storage_error
            storage_error(error)
            if namespace in {"TokenCache", RECOGNITION_SPOOL}:
                raise
            return None

    def put(self, namespace, key, value, expires=None):
        if namespace in V3_NAMESPACES:
            return self.envelope_restore(namespace, key, value)
        return self.put_many(namespace, [(key, value, expires)]) == 1

    def put_many(self, namespace, records):
        if namespace in V3_NAMESPACES:
            return sum(self.envelope_restore(namespace, key, value) for key, value, _ in records)
        count = 0
        try:
            with self._client.pipeline(transaction=False) as pipe:
                for key, value, expires in records:
                    wire_key = self._key(namespace, key)
                    if expires is not None and expires <= time.time():
                        pipe.delete(wire_key)
                    else:
                        ttl = math.ceil(expires * 1000) if expires is not None else None
                        pipe.set(wire_key, self._pack(wire_key, (key, value, expires)), pxat=ttl)
                        count += 1
                pipe.execute()
        except (ValkeyError, OSError) as error:
            from app.alerts import storage_error
            storage_error(error)
            if namespace in {"TokenCache", RECOGNITION_SPOOL}:
                raise
            return 0
        return count

    def delete(self, namespace, key):
        if namespace in V3_NAMESPACES:
            return self.envelope_delete(namespace, key)
        return self._call(namespace, lambda: self._client.delete(self._key(namespace, key)))

    def _clear_remote(self, namespace):
        batch = []
        for key in self._client.scan_iter(match=self._prefix(namespace) + "*", count=500):
            batch.append(key)
            if len(batch) == 500:
                self._client.unlink(*batch)
                batch.clear()
        if batch:
            self._client.unlink(*batch)
        self.revision += 1

    def clear(self, namespace):
        self._clear_remote(namespace)
        return True

    def iter_records(self, namespace, strict=False):
        if namespace in V3_NAMESPACES:
            yield from self.envelope_records(namespace)
            return
        cursor = 0
        while True:
            cursor, keys = self._client.scan(cursor, match=self._prefix(namespace) + "*", count=250)
            if keys:
                for key, raw in zip(keys, self._client.mget(keys)):
                    record = self._unpack(key.decode(), raw)
                    if record is not None:
                        yield record
            if not cursor:
                break

    def load(self, namespace, strict=False):
        return list(self.iter_records(namespace, strict))

    def scan_source(self):
        with self._lock:
            return self._client, self._base

    def memory_info(self, namespace):
        pattern = self._v3_prefix(namespace) + "entry:*" if namespace in V3_NAMESPACES else self._prefix(namespace) + "*"
        entries = sum(1 for _ in self._client.scan_iter(match=pattern, count=500))
        return {"entries": entries, "memory_bytes": None, "bytes": None,
                "store_bytes": None, "backend": "valkey", "persistent": True}

    def prune_expired(self, namespace):
        return self.envelope_prune(namespace) if namespace in V3_NAMESPACES else 0


STORE = CacheStore()
