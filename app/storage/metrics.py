"""应用循环每 15 秒独立探测两个存储。序列只在管理员请求时聚合。"""

import asyncio
import time
from collections import Counter, deque
from dataclasses import dataclass, field

from pymongo.errors import ConnectionFailure, OperationFailure
from valkey.exceptions import AuthenticationError, AuthorizationError, NoPermissionError
from valkey.exceptions import ConnectionError as ValkeyConnectionError, TimeoutError as ValkeyTimeoutError

from app.alerts import alerts
from app.storage.command_metrics import percentile

WINDOWS = {"15m": (900, 15), "1h": (3600, 60), "6h": (21600, 300)}
COUNTERS = ("total_commands_processed", "keyspace_hits", "keyspace_misses", "expired_keys", "evicted_keys")
GAUGES = ("used_memory", "used_memory_peak", "maxmemory", "connected_clients")
SIZES = {"storage_bytes": "storageSize", "index_bytes": "indexSize", "data_bytes": "dataSize"}
RATES = {"mongodb": ("read", "write"), "valkey": ("commands",)}


@dataclass
class Sample:
    at: float = field(default_factory=time.time)
    tick: float = field(default_factory=time.monotonic)
    connection: str = "online"
    values: dict = field(default_factory=dict)
    reasons: dict = field(default_factory=dict)
    counts: dict = field(default_factory=dict)
    durations: Counter = field(default_factory=Counter)
    elapsed: float = 0
    counters: dict = field(default_factory=dict)
    instance: str | None = None
    segment: int = 0


def _reason(error):
    if (isinstance(error, (NoPermissionError, AuthenticationError, AuthorizationError))
            or isinstance(error, OperationFailure) and error.code in (13, 18)):
        return "permission"
    return "unavailable"


def _valkey(point, info, history):
    for key in GAUGES:
        if key in info:
            point.values[key] = info[key]
        else:
            point.reasons[key] = "unavailable"
    point.instance = info.get("run_id")
    point.counters = {key: info[key] for key in COUNTERS if key in info}
    for key, required in {"commands": ("total_commands_processed",),
                          "hit_rate": ("keyspace_hits", "keyspace_misses"),
                          "expired_keys": ("expired_keys",), "evicted_keys": ("evicted_keys",)}.items():
        if not point.instance or any(source not in point.counters for source in required):
            point.reasons[key] = "unavailable"
    previous = history[-1] if history else None
    if (not previous or not point.instance or point.instance != previous.instance
            or not 0 < point.tick - previous.tick <= 23
            or point.counters.keys() != previous.counters.keys()
            or any(value < previous.counters.get(key, 0) for key, value in point.counters.items())):
        point.segment += 1
        return

    key = "total_commands_processed"
    if key in point.counters and key in previous.counters:
        point.elapsed = point.tick - previous.tick
        point.counts["commands"] = point.counters[key] - previous.counters[key]

    # 以实际经过时间选择最近的五分钟基线，不跨重启、断点或计数器回退。
    base = next((p for p in reversed(history) if point.tick - p.tick >= 300), None)
    if not base or base.segment != point.segment:
        return
    delta = {key: value - base.counters[key] for key, value in point.counters.items()
             if key in base.counters and value >= base.counters[key]}
    for key in ("expired_keys", "evicted_keys"):
        if key in delta:
            point.values[key] = delta[key]
    if "keyspace_hits" in delta and "keyspace_misses" in delta:
        visits = delta["keyspace_hits"] + delta["keyspace_misses"]
        if visits:
            point.values["hit_rate"] = 100 * delta["keyspace_hits"] / visits
        else:
            point.reasons["hit_rate"] = "idle"


class StorageMetrics:
    def __init__(self, clients, settings):
        self.clients = clients
        self.modes = {"valkey": settings.valkey.mode, "mongodb": settings.mongodb.mode}
        self.history = {service: deque(maxlen=1441) for service in self.modes}
        self.tasks = []
        self.size_tick = float("-inf")
        self.sizes = {}
        self.size_error = None

    def start(self):
        self.clients.commands.monitored = True
        for service in self.modes:
            self.tasks.append(asyncio.create_task(self._run(service), name=f"metrics-{service}"))

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    async def _run(self, service):
        history = self.history[service]
        while True:
            started = time.monotonic()
            point = Sample(segment=history[-1].segment if history else 0)
            sequence = time.monotonic_ns()
            try:
                await self._sample(service, point, history)
            except Exception:
                # 采集自身出错只留下断点，不进入业务告警或暴露服务端返回值。
                point = Sample(connection="unknown", segment=point.segment + 1)
            alerts.storage(service, point.connection, sequence)
            history.append(point)
            await asyncio.sleep(max(0, 15 - (time.monotonic() - started)))

    async def _sample(self, service, point, history):
        mongo = service == "mongodb"
        if mongo:
            counts, durations = self.clients.commands.drain()
        try:
            async with asyncio.timeout(5):
                if mongo:
                    await self.clients.database.command("ping")
                else:
                    await self.clients.cache.ping()
        except Exception as error:
            if isinstance(error, AuthenticationError) or isinstance(error, OperationFailure) and error.code == 18:
                point.connection = "auth"
            elif _reason(error) == "permission":
                point.connection = "limited"
            elif isinstance(error, (ConnectionFailure, ValkeyConnectionError, ValkeyTimeoutError, OSError)):
                point.connection = "offline"
            else:
                point.connection = "unknown"
            point.segment += 1
            return
        point.values["latency_ms"] = (time.monotonic() - point.tick) * 1000
        if mongo:
            previous = history[-1] if history else None
            if previous and previous.connection == "online" and 0 < point.tick - previous.tick <= 23:
                point.elapsed = point.tick - previous.tick
                point.counts = {key: counts[key] for key in RATES[service]}
                point.durations = durations
            else:
                point.segment += 1
            await self._space(point)
        elif self.modes[service] == "internal":
            try:
                async with asyncio.timeout(5):
                    info = await self.clients.cache.info("memory", "clients", "stats", "server")
                _valkey(point, info, history)
            except Exception as error:
                point.segment += 1
                point.reasons.update(dict.fromkeys((*GAUGES, "commands", "hit_rate", "expired_keys",
                                                    "evicted_keys"), _reason(error)))
        elif history and point.tick - history[-1].tick > 23:
            point.segment += 1

    async def _space(self, point):
        if point.tick - self.size_tick >= 300:
            self.size_tick = point.tick
            self.sizes = {}
            self.size_error = None
            try:
                async with asyncio.timeout(5):
                    sizes = await self.clients.database.command("dbStats")
                self.sizes = {key: sizes[source] for key, source in SIZES.items() if source in sizes}
                if "storage_bytes" in self.sizes and "index_bytes" in self.sizes:
                    self.sizes["total_bytes"] = self.sizes["storage_bytes"] + self.sizes["index_bytes"]
                self.sizes["space_at"] = time.time()
            except Exception as error:
                self.size_error = _reason(error)
        point.values.update(self.sizes)
        for key in (*SIZES, "total_bytes"):
            if key not in self.sizes:
                point.reasons[key] = self.size_error or "unavailable"

    async def snapshot(self, service):
        # 已发布的点不再修改，工作线程只需一份浅拷贝。
        return self.modes[service], tuple(self.history[service])


def _bucket(points, service):
    last = points[-1]
    values = {"at": last.at, "segment": last.segment,
              "latency_ms": last.values.get("latency_ms")}
    if service == "valkey":
        values["used_memory"] = last.values.get("used_memory")
    else:
        combined = Counter()
        for point in points:
            combined.update(point.durations)
        values["p95_ms"] = percentile(combined)
    for key in RATES[service]:
        duration = sum(p.elapsed for p in points if key in p.counts)
        count = sum(p.counts.get(key, 0) for p in points)
        values[key] = round(count / duration, 3) if duration else None
    return values


def _series(history, service, span, interval):
    groups = {}
    cutoff = time.monotonic() - span
    for point in history:
        if point.tick >= cutoff:
            # 同一时间桶内的断点也不能被聚合抹掉。
            bucket = int(point.at // interval) if interval > 15 else point.tick
            groups.setdefault((bucket, point.segment, point.connection), []).append(point)
    return [_bucket(points, service) for points in groups.values()]


def _application(values, reasons):
    from app.utils.system_cache import cache_snapshot

    try:
        snapshot = cache_snapshot()
    except Exception:
        reasons.update(app_bytes="unavailable", entries="unavailable")
        return
    values["cache_at"] = snapshot["stats_at"]
    if snapshot["snapshot_state"] in ("ready", "partial"):
        values["missing_count"] = snapshot["missing_count"]
        values["entries"] = sum(row["entries"] for row in snapshot["caches"])
        values["app_bytes"] = snapshot["known_memory_bytes"]
        if snapshot["missing_count"]:
            denied = any(row["memory_reason"] == "permission" for row in snapshot["caches"])
            reasons["app_bytes"] = "permission" if denied else "partial"
    else:
        reason = snapshot["stats_error"] or snapshot["snapshot_state"]
        reasons.update(app_bytes=reason, entries=reason)


def report(runtime, data):
    if not isinstance(data, dict) or set(data) - {"service", "window"}:
        return {"code": 1, "msg": "指标参数无效"}
    service, window = data.get("service"), data.get("window", "1h")
    if service not in ("mongodb", "valkey") or not isinstance(window, str) or window not in WINDOWS:
        return {"code": 1, "msg": "服务或时间范围无效"}
    span, interval = WINDOWS[window]
    mode, history = runtime.call(lambda resources: resources.storage.metrics.snapshot(service), timeout=3)
    last = history[-1] if history else None
    connection = last.connection if last else "loading"
    if last and time.monotonic() - last.tick > 35:
        connection = "stale"
    values, reasons = {}, {}
    keys = ["latency_ms"]
    if service == "mongodb":
        keys.extend(("read", "write", "p95_ms", *SIZES, "total_bytes"))
    else:
        keys.extend(("app_bytes", "entries"))
        if mode == "internal":
            keys.extend((*GAUGES, "commands", "hit_rate", "expired_keys", "evicted_keys"))
    if connection == "online":
        values.update(last.values)
        reasons.update(last.reasons)
        recent = _bucket([last], service)
        for key in RATES[service]:
            if key in keys:
                values[key] = recent[key]
        if service == "mongodb":
            values["p95_ms"] = recent["p95_ms"]
            if last.elapsed and not last.durations:
                reasons["p95_ms"] = "idle"
        else:
            _application(values, reasons)
    for key in keys:
        if values.setdefault(key, None) is None:
            reasons.setdefault(key, "collecting" if connection == "online" else connection)
    return dict(code=0, service=service, mode=mode, connection=connection,
                sampled_at=last.at if last else None, interval_seconds=interval,
                last_success_at=next((p.at for p in reversed(history) if p.connection == "online"), None),
                latest=values, series=_series(history, service, span, interval),
                unavailable=reasons, alert_id=alerts.current(service, alerts.targets.get(service))
                if connection in ("offline", "auth") else None)
