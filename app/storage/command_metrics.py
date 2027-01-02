"""业务客户端的命令统计。事件对象、命令与响应均不保留。"""

from collections import Counter
from math import ceil, log
from threading import Lock

from pymongo.monitoring import CommandListener


def percentile(histogram):
    """对数直方图的 P95 桶上界，单位毫秒，桶宽约 5%。"""
    remaining = ceil(sum(histogram.values()) * .95)
    for bucket in sorted(histogram):
        remaining -= histogram[bucket]
        if remaining <= 0:
            return round(1.05 ** bucket / 1000, 3)
    return None


# 只归类已知只读阶段，写入、变更流以及语义未知的管道不参与速率和耗时。
READ_STAGES = frozenset("""
    $addFields $bucket $bucketAuto $count $densify $documents $facet $fill $geoNear
    $graphLookup $group $limit $lookup $match $project $redact $replaceRoot $replaceWith
    $sample $search $searchMeta $set $setWindowFields $skip $sort $sortByCount $unionWith
    $unset $unwind $vectorSearch
""".split())


class MongoCommands(CommandListener):
    def __init__(self, database):
        self.database = database
        self.monitored = False
        self.lock = Lock()
        self.pending = {}
        self.counts = Counter()
        self.durations = Counter()

    def started(self, event):
        if event.database_name != self.database:
            return
        name = event.command_name.lower()
        if name in ("find", "getmore", "count", "distinct"):
            kind = "read"
        elif name in ("insert", "update", "delete", "findandmodify", "bulkwrite"):
            kind = "write"
        elif name == "aggregate":
            stages = event.command.get("pipeline")
            if not isinstance(stages, list) or any(
                    not isinstance(stage, dict) or len(stage) != 1 or
                    next(iter(stage)) not in READ_STAGES
                    for stage in stages):
                return
            kind = "read"
        else:
            return
        with self.lock:
            self.pending[event.connection_id, event.request_id] = kind

    def succeeded(self, event):
        with self.lock:
            kind = self.pending.pop((event.connection_id, event.request_id), None)
            if kind:
                self.counts[kind] += 1
                self.durations[ceil(log(max(1, event.duration_micros), 1.05))] += 1

    def failed(self, event):
        with self.lock:
            kind = self.pending.pop((event.connection_id, event.request_id), None)
        if self.monitored and kind:
            from app.alerts import alerts
            failure = event.failure
            code = failure.get("code") if isinstance(failure, dict) else None
            if code == 18:
                alerts.storage("mongodb", "auth")
            elif code in (6, 7, 89, 9001) or isinstance(failure, dict) and failure.get("errtype") in (
                    "AutoReconnect", "NetworkTimeout", "ConnectionFailure", "ServerSelectionTimeoutError"):
                alerts.storage("mongodb", "offline")

    def drain(self):
        with self.lock:
            counts, durations = self.counts, self.durations
            self.counts, self.durations = Counter(), Counter()
            return counts, durations
