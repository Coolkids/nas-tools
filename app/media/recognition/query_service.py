"""分页读取 V3 历史投影。列表和统计中不包含事件或候选项正文。"""

from datetime import datetime, timedelta, timezone
import json
import math

import re
from app.storage.recognition import TraceRow, EventRow, CandidateRow, UsageRow
from app.media.recognition.repository import RecognitionRepository, TERMINAL, restore_trace_scope
from app.media.recognition.llm_usage import TOKEN_FIELDS
from app.media.recognition.billing import BEIJING, amount


def date_value(value, end=False):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("invalid_date")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if end and len(value) == 10:
        parsed += timedelta(days=1)
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


ORDER = {"started_at": -1, "request_id": -1}


def trace_pipeline(match, filters):
    stages = [{"$match": match}]
    for key in ("provider_id", "action_type"):
        if not filters.get(key):
            continue
        value = str(filters[key])
        if key == "action_type":
            value = value.lower()
        stages.extend([
            {"$lookup": {"from": EventRow.collection, "localField": "request_id", "foreignField": "request_id",
                         "pipeline": [{"$match": {"view." + key: value}}, {"$limit": 1},
                                      {"$project": {"_id": 1}}], "as": "hit"}},
            {"$match": {"hit.0": {"$exists": True}}}, {"$unset": "hit"}])
    return stages


def trace_page(session, stages, page, size, include_total=True):
    total = None
    if include_total:
        counts = session.aggregate(TraceRow, [*stages, {"$count": "total"}])
        total = counts[0]["total"] if counts else 0
    rows = session.aggregate(TraceRow, [*stages, {"$sort": ORDER}, {"$skip": (page-1)*size},
        {"$limit": size}, {"$project": {"input": 0, "outcome": 0, "_id": 0}}])
    return total, rows


class HistoryQuery:
    def __init__(self, repository=None):
        self.repository = repository or RecognitionRepository()

    @staticmethod
    def permission(actor):
        return {} if str(actor) == "0" else {"view.actor_id": str(actor)}

    def conditions(self, actor, filters=None):
        filters = filters or {}
        query = self.permission(actor)
        if filters.get("source"):
            query["source"] = str(filters["source"])
        if filters.get("reason"):
            reason = str(filters["reason"])
            query["$or"] = [{"view.failure_code": reason}, {"view.reasons": reason}]
        if filters.get("title"):
            query["view.title"] = {"$regex": re.escape(str(filters["title"])), "$options": "i"}
        if filters.get("status"):
            if filters["status"] not in TERMINAL | {"RUNNING", "QUEUED"}:
                raise ValueError("invalid_status")
            query["status"] = filters["status"]
        if filters.get("type"):
            if filters["type"] not in {"movie", "tv"}:
                raise ValueError("invalid_media_type")
            query["view.media_type"] = filters["type"]
        if "cache_hit" in filters:
            query["view.cache_source"] = {"$ne": None} if filters["cache_hit"] else None
        for field, op in (("duration_min_ms", "$gte"), ("duration_max_ms", "$lte")):
            if field in filters:
                value = filters[field]
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError("invalid_duration")
                query.setdefault("view.duration_ms", {})[op] = value
        for field, op in (("date_from", "$gte"), ("date_to", "$lt")):
            if field in filters:
                query.setdefault("started_at", {})[op] = date_value(filters[field], end=field == "date_to")
        return query

    def listing(self, actor, page=1, page_size=50, filters=None):
        stages = trace_pipeline(self.conditions(actor, filters), filters or {})
        with self.repository.transaction(lock=False) as (session, _state):
            total, rows = trace_page(session, stages, page, page_size)
        items = []
        for row in rows:
            item = {key: row[key] for key in ("request_id", "started_at", "finished_at", "status", "record_mode", "source")}
            for field in ("title", "media_type", "result_title", "tmdb_id", "score", "duration_ms", "cache_source",
                          "failure_code", "source_trace_id", "llm_usage"):
                item[field] = row["view"].get(field)
            items.append(item)
            for field in ("score", "duration_ms"):
                if item[field] is not None:
                    item[field] = float(item[field])
            identity = item["tmdb_id"]
            identity = int(identity) if isinstance(identity, str) and identity.isdecimal() else identity
            item["tmdb_id"] = identity
            item["tmdb_url"] = (f"https://www.themoviedb.org/{item['media_type']}/{identity}"
                if item["status"] == "MATCHED" and item["media_type"] in {"movie", "tv"} and type(identity) is int and identity > 0 else None)
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    def detail(self, request_id, actor):
        with self.repository.transaction(lock=False) as (session, _state):
            query = {"request_id": str(request_id)}
            traces = session.documents(TraceRow, {**query, **self.permission(actor)}, limit=1)
            if not traces:
                return None
            row = traces[0]
            nodes = session.documents(EventRow, query, fields=["node_id", "status", "seq"], order=[("seq", 1)])
            states = {n["node_id"]: {"status": n["status"], "seq": n["seq"]} for n in nodes}
            trace_input = json.loads(row["input"])
            if trace_input.get("scope") is None and "identity" in states:
                events = session.documents(EventRow, dict(query, node_id="identity"), order=[("seq", 1)])
                restore_trace_scope(request_id, trace_input, (json.loads(e["payload"]) for e in events))
            return dict(request_id=request_id, started_at=row["started_at"], finished_at=row["finished_at"],
                        status=row["status"], retention=row["record_mode"], source=row["source"], version=row["version"],
                        input=trace_input, outcome=json.loads(row["outcome"]), last_seq=nodes[-1]["seq"] if nodes else 0,
                        nodes=states, durability="persistent")

    def events(self, request_id, after_seq=0, limit=100):
        with self.repository.transaction(lock=False) as (session, _state):
            query = {"request_id": str(request_id)}
            bounds = []
            for direction in (1, -1):
                edge = session.documents(EventRow, query, order=[("seq", direction)], limit=1, fields=["seq"])
                bounds.append(edge[0]["seq"] if edge else 0)
            rows = session.documents(EventRow, dict(query, seq={"$gt": after_seq}), order=[("seq", 1)], limit=limit+1)
        items = [json.loads(row["payload"]) for row in rows[:limit]]
        return {"events": items, "next_seq": items[-1]["seq"] if items else after_seq,
                "has_more": len(rows) > limit, "first_available_seq": bounds[0] or 0, "last_seq": bounds[1] or 0,
                "reset_required": bool(bounds[0] and after_seq < bounds[0]-1), "durability": "persistent"}

    def candidates(self, request_id, page=1, page_size=50):
        with self.repository.transaction(lock=False) as (session, _state):
            match = {"request_id": str(request_id)}
            total = session.count(CandidateRow, match)
            rows = session.aggregate(CandidateRow, [{"$match": match},
                {"$set": {"rank": {"$ifNull": ["$rank", 2147483647]}}},
                {"$sort": {"rank": 1, "media_type": 1, "tmdb_id": 1}},
                {"$skip": (page-1)*page_size}, {"$limit": page_size}])
        return {"items": [json.loads(row["payload"]) for row in rows], "total": total, "page": page, "page_size": page_size}

    def stats(self, actor, mode, filters=None):
        filters = filters or {}
        match = {"$and": [self.conditions(actor, filters),
                          {"status": {"$in": list(TERMINAL-{"PARSED", "SKIPPED"})},
                           "source": {"$nin": ["cache_refresh", "recognition_refresh", "cache_invalidate"]}}]}
        stages = trace_pipeline(match, filters)
        with self.repository.transaction(lock=False) as (session, _state):
            groups = session.aggregate(TraceRow, [*stages, {"$group": {"_id": "$status", "count": {"$sum": 1},
                "timed": {"$sum": {"$cond": [{"$isNumber": "$view.duration_ms"}, 1, 0]}}}}])
            counts = {g["_id"]: g["count"] for g in groups}
            total = sum(counts.values())
            durations = sum(g["timed"] for g in groups)
            p95 = None
            if mode == "all" and durations:
                result = session.aggregate(TraceRow, [*stages, {"$match": {"view.duration_ms": {"$type": "number"}}},
                    {"$sort": {"view.duration_ms": 1, "request_id": 1}}, {"$skip": math.ceil(durations*.95)-1},
                    {"$limit": 1}, {"$project": {"view.duration_ms": 1}}])
                p95 = result[0]["view"]["duration_ms"]
            usage_conditions = {} if str(actor) == "0" else {"actor_id": str(actor)}
            for field, op in (("date_from", "$gte"), ("date_to", "$lt")):
                if field in filters:
                    usage_conditions.setdefault("recorded_at", {})[op] = date_value(filters[field], end=field == "date_to")
            usage, trend, incomplete = usage_summary(session, usage_conditions, filters or {})
        decisions = sum(counts.get(key, 0) for key in ("MATCHED", "FAILED", "TIMEOUT", "REVIEW_REQUIRED"))
        return {"counts": counts, "saved_count": total, "record_mode": mode, "coverage": "saved_records",
                "population_complete": False, "metrics_scope": "saved_records_only",
                "success_rate": counts.get("MATCHED", 0)/decisions if mode == "all" and decisions else None,
                "p95_duration_ms": p95,
                "llm_usage": usage, "llm_usage_incomplete_records": incomplete, "usage_trend": trend,
                "coverage_description": "以下识别指标仅统计已保存的记录，排除缓存维护任务"}


def usage_summary(session, conditions, filters):
    """流式合计，兼容没有价格、来源或缓存字段的历史用量。"""
    source = filters.get("usage_source")
    if source:
        if source not in {"resolve", "parse_only", "probe"}:
            raise ValueError("invalid_usage_source")
        conditions["view.source"] = source
    start, end = filters.get("date_from"), filters.get("date_to")
    pattern = "%Y-%m"
    if start and end:
        span = datetime.fromisoformat(date_value(end, True)) - datetime.fromisoformat(date_value(start))
        if span <= timedelta(days=1):
            pattern = "%Y-%m-%d %H:00"
        elif span <= timedelta(days=93):
            pattern = "%Y-%m-%d"
    keys = (*TOKEN_FIELDS, "api_calls", "unknown_calls")
    total, groups = {}, {}
    incomplete = 0
    def batches():
        query = dict(conditions)
        while True:
            rows = session.documents(UsageRow, query, order=[("_id", 1)], limit=512)
            if not rows:
                return
            for row in rows:
                yield row["recorded_at"], row["usage_data"]
            query["_id"] = {"$gt": rows[-1]["_id"]}

    for stamp, raw in batches():
        item = json.loads(raw)
        label = datetime.fromisoformat(stamp).astimezone(BEIJING).strftime(pattern)
        group = groups.setdefault(label, {})
        incomplete += int(not item.get("usage_complete"))
        for target in (total, group):
            for key in keys:
                if item.get(key) is not None:
                    target[key] = target.get(key, 0) + item[key]
            if item.get("cost_units") is None:
                target["unpriced"] = target.get("unpriced", 0) + (item.get("api_calls") or 1)
            else:
                key = item["period"]
                target[key] = target.get(key, 0) + item["cost_units"]
            if item.get("cache_estimated"):
                target["cache_estimated"] = True

    def finish(data):
        priced = "peak" in data or "idle" in data or not data
        peak, idle = data.get("peak", 0), data.get("idle", 0)
        return {**{key: data.get(key, None if data else 0) for key in keys},
                "peak": amount(peak) if priced else None, "idle": amount(idle) if priced else None,
                "cost": amount(peak + idle) if priced else None, "unpriced": data.get("unpriced", 0),
                "cache_estimated": data.get("cache_estimated", False)}

    return {**finish(total), "usage_complete": not incomplete}, [
        {"label": label, **finish(data)} for label, data in sorted(groups.items())], incomplete
