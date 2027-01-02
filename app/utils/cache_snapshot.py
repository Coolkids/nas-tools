"""按需采集当前世代的 Valkey 内存。只读取键名和 MEMORY USAGE。"""

import math
import random
import re
import sys
import time
from threading import Lock, Thread

from valkey.exceptions import NoPermissionError, ResponseError, TimeoutError as ValkeyTimeoutError

from app.utils.cache_atomic import V3_NAMESPACES

SAMPLE_LIMIT = 128
DEDUP_BYTES = 16 * 1024 * 1024
DIGEST = re.compile(b"[0-9a-f]{64}")


def _scan(client, base, names, check):
    prefixes = {(base + name + (":atomic:entry:" if name in V3_NAMESPACES else ":")).encode(): name
                for name in names}
    counts = dict.fromkeys(names, 0)
    samples = {name: [] for name in names}
    seen = set()
    size = cursor = 0
    while True:
        check()
        cursor, keys = client.scan(cursor=cursor, match=base + "*", count=500)
        for key in keys:
            name = prefixes.get(key[:-64])
            if name is None or not DIGEST.fullmatch(key[-64:]) or key in seen:
                continue
            seen.add(key)
            size += sys.getsizeof(key)
            if size + sys.getsizeof(seen) > DEDUP_BYTES:
                raise OverflowError
            counts[name] += 1
            pool = samples[name]
            if len(pool) < SAMPLE_LIMIT:
                pool.append(key)
            else:
                index = random.randrange(counts[name])
                if index < SAMPLE_LIMIT:
                    pool[index] = key
        if not cursor:
            return counts, samples


def _measure(client, count, keys, denied, check):
    total = valid = 0
    reason = "permission" if denied and count else None
    for offset in range(0, len(keys), 64):
        if reason:
            break
        check()
        with client.pipeline(transaction=False) as pipe:
            for key in keys[offset:offset + 64]:
                pipe.memory_usage(key)
            values = pipe.execute(raise_on_error=False)
        for value in values:
            if value is None:
                count -= 1
            elif isinstance(value, NoPermissionError):
                reason = "permission"
            elif isinstance(value, ResponseError):
                reason = reason or "command"
            elif isinstance(value, int) and value > 0:
                total += value
                valid += 1
            else:
                reason = reason or "command"
    if count and not valid and not reason:
        reason = "no_sample"
    memory = None if reason else (round(count * total / valid) if valid else 0)
    return dict(entries=count, sample_count=valid, memory_bytes=memory, memory_reason=reason)


class MemorySnapshots:
    """同一进程只运行一次扫描。切换连接、清理或更换清单时丢弃旧结果。"""

    def __init__(self):
        self.lock = Lock()
        self.target = None
        self.running = False

    def read(self, store, names, force=False):
        with self.lock:
            target = (store.revision, tuple(sorted(names)))
            if self.target != target:
                self.target = target
                self.rows = {}
                self.timestamp = self.error = None
                self.started = self.completed = float("-inf")
            now = time.monotonic()
            expired = now - self.completed >= 300
            if not self.running and now - self.started >= 30 and (expired or force or self.error):
                self.started = now
                self.running = True
                Thread(target=self._collect, args=(store, target), daemon=True,
                       name="cache-memory").start()
            retry_after = math.ceil(max(0, 30 - (now - self.started)))
            missing = len(names) - sum(row["memory_bytes"] is not None for row in self.rows.values())
            known = sum(row["memory_bytes"] or 0 for row in self.rows.values())
            if not self.rows:
                state = "unavailable" if self.error else "loading"
            elif expired or self.error:
                state = "stale"
            else:
                state = "partial" if missing else "ready"
            return self.rows, dict(snapshot_state=state, stats_at=self.timestamp,
                                   stats_refreshing=self.running, stats_error=self.error,
                                   refresh_after_seconds=retry_after,
                                   known_memory_bytes=known if known or not missing else None,
                                   missing_count=missing)

    def _collect(self, store, target):
        deadline = time.monotonic() + 30

        def check():
            if time.monotonic() >= deadline or store.revision != target[0]:
                raise TimeoutError

        error = None
        rows = {}
        try:
            check()
            client, base = store.scan_source()
            counts, samples = _scan(client, base, target[1], check)
            denied = False
            for name, count in counts.items():
                rows[name] = _measure(client, count, samples[name], denied, check)
                denied |= rows[name]["memory_reason"] == "permission"
            check()
        except NoPermissionError:
            error = "permission"
        except OverflowError:
            error = "budget"
        except (TimeoutError, ValkeyTimeoutError):
            error = "timeout"
        except Exception:
            # 不将连接信息或服务端错误原文透传给浏览器。
            error = "unavailable"
        finally:
            with self.lock:
                self.running = False
                if target == self.target and store.revision == target[0]:
                    self.error = error
                    if not error:
                        self.rows = rows
                        self.timestamp = time.time()
                        self.completed = time.monotonic()


SNAPSHOTS = MemorySnapshots()
