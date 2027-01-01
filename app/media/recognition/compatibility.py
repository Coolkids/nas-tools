"""旧版 API 结构只读取 V3 历史记录，绝不访问旧表。"""

from datetime import datetime, timezone
import json
import os
import tempfile
from types import SimpleNamespace
from enum import Enum

from app.storage.recognition import TraceRow, EventRow, CandidateRow
from app.media.recognition.repository import RecognitionRepository, TERMINAL, utc_now, encode
from app.media.recognition.query_service import HistoryQuery, trace_page, trace_pipeline, ORDER
from app.media.recognition.trace import redact


def timestamp(value):
    if not value:
        return utc_now()
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    # 历史界面日期使用本地时间；新记录器生成的日期包含 UTC。
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def summary(payload):
    """构建精简的列表视图投影，不包含原始输入或响应。"""
    overall = payload.get("overall_result") or {}

    def tmdb_identity(value):
        if not isinstance(value, dict):
            return None
        media_type = value.get("media_type")
        if isinstance(media_type, Enum):
            media_type = media_type.value
        return {"id": value.get("id"), "media_type": media_type,
                "title": value.get("title") or value.get("name")}

    summary = {
        "overall_result": {
            "status": overall.get("status"),
            "reason": overall.get("reason"),
            "business_result": overall.get("business_result"),
            "selected_provider": overall.get("selected_provider"),
            "elapsed_ms": overall.get("elapsed_ms"),
            "tmdb_result": tmdb_identity(overall.get("tmdb_result")),
        },
        "provider_results": [{
            key: item.get(key) for key in (
                "attempt_id", "provider_id", "status", "normalized_result",
                "elapsed_ms", "error")
        } for item in (payload.get("provider_results") or [])],
        "tmdb_results": [{
            "provider_id": item.get("provider_id"),
            "status": item.get("status"),
            "result": tmdb_identity(item.get("result")),
        } for item in (payload.get("tmdb_results") or [])],
        "actions": [{key: item.get(key) for key in ("sequence", "action_type", "status")}
                    for item in (payload.get("actions") or [])],
    }
    if "candidate_similarities" in overall:
        summary["overall_result"]["selection_method"] = overall.get("selection_method")
        summary["overall_result"]["candidate_similarities"] = [{
            key: item.get(key) for key in (
                "id", "media_type", "title", "provider_ids", "similarity_score",
                "comparison_group", "retained", "selected")
        } for item in overall["candidate_similarities"]]
    return summary


def bundle(payload):
    """将实时旧版算法报告转换为当前暂存格式。"""
    from app.media.recognition.records import _recognition_generation, recognition_config, json_safe
    payload = redact(json_safe(payload))
    overall = payload.get("overall_result") or {}
    lower = str(overall.get("status") or "failed").lower()
    running = lower == "running" or overall.get("lifecycle") == "running" or payload.get("in_progress") is True
    kind = "RUNNING" if running else {"success": "PARSED", "skipped": "SKIPPED", "cancelled": "CANCELLED"}.get(lower, "FAILED")
    result = overall.get("tmdb_result") or {}
    identity = result.get("id")
    media_type = result.get("media_type")
    media_type = {"电视剧": "tv", "动漫": "tv", "anime": "tv", "电影": "movie"}.get(media_type, media_type)
    if isinstance(identity, str) and identity.isdecimal():
        identity = int(identity)
    if not running and lower == "success" and type(identity) is int and identity > 0 and media_type in {"movie", "tv"}:
        kind = "MATCHED"
    reason = overall.get("reason")
    if kind == "FAILED" and reason and ("timeout" in reason or "deadline" in reason):
        kind = "TIMEOUT"
    if kind == "FAILED" and reason in {"ambiguous_tmdb", "insufficient_evidence", "review_required"}:
        kind = "REVIEW_REQUIRED"
    mode = payload.get("record_mode") or (recognition_config("recognition").get("records") or {}).get("mode", "failed")
    if mode not in {"all", "failed", "none"}:
        mode = "failed"
    request_id = str(payload["request_id"])
    created = timestamp(payload.get("created_at"))
    events = []
    for sequence, action in enumerate(payload.get("actions") or [], 1):
        events.append({"schema_version": 3, "request_id": request_id, "seq": sequence,
            "node_id": "legacy/"+str(action.get("action_type", "action")), "event_type": str(action.get("action_type", "action")),
            "status": action.get("status", "unknown"), "offset_ns": int(action.get("offset_ns", sequence)),
            "emitted_at_utc": timestamp(action.get("time") or created), "durability": "persistent" if mode == "all" else "temporary",
            "payload": {"legacy_action": action, "provider_id": action.get("provider_id")}})
    compatibility = {key: payload.get(key) for key in ("stage", "context", "provider_results", "tmdb_results", "overall_result")}
    compatibility["summary"] = summary(payload)
    outcome = {"request_id": request_id, "status": kind, "failure_code": reason,
        "duration_ms": overall.get("elapsed_ms"), "result": {"media_type": media_type, "tmdb_id": identity,
            "title": result.get("title") or result.get("name")} if kind == "MATCHED" else None,
        "compatibility": compatibility}
    if "llm_usage" in overall:
        outcome["llm_usage"] = overall["llm_usage"]
    trace = {"request_id": request_id, "started_at": created, "started_monotonic_ns": int(payload.get("started_monotonic_ns", 0)),
        "finished_at": None if running else timestamp(payload.get("finished_at")), "mode": mode, "status": kind,
        "source": payload.get("source") or "unknown", "input": {"title": payload.get("original_name"),
            "stage": payload.get("stage", "resolve"), "actor_id": str(payload.get("actor_id", "0"))}, "outcome": outcome}
    context = payload.get("context") or {}
    if isinstance(context.get("title"), str) and context["title"].strip():
        trace["input"]["title"] = context["title"]
    for key in ("subtitle", "name", "cache", "force", "chinese"):
        if context.get(key) is not None:
            trace["input"][key] = context[key]
    for key in ("year", "season"):
        value = context.get(key)
        if type(value) is int or isinstance(value, str) and value.isdecimal():
            trace["input"][key] = int(value)
    media_hint = context.get("mtype") or context.get("media_type")
    media_hint = {"电视剧": "tv", "动漫": "anime", "电影": "movie", "未知": "unknown"}.get(media_hint,media_hint)
    if media_hint in {"movie", "tv", "anime", "unknown"}:
        trace["input"]["mtype"] = media_hint
    return {"schema_version": 3, "generation": _recognition_generation(), "updated_at": utc_now(),
        "owner_pid": os.getpid(), "owner_id": f"pid:{os.getpid()}", "trace": trace, "events": events, "candidates": []}


def retained(value):
    trace = value["trace"]
    return trace["mode"] == "all" or trace["mode"] == "failed" and trace["status"] in {"FAILED", "TIMEOUT", "REVIEW_REQUIRED"}


def legacy_payload(trace):
    """为旧版算法轨迹和原生 V3 轨迹提供统一的详情投影。"""
    outcome = trace.get("outcome") or {}
    compatibility = outcome.get("compatibility") or {}
    actions = []
    for event in trace.get("events", []):
        body = event.get("payload") or {}
        actions.append(body.get("legacy_action") or {"action_id": f"{trace['request_id']}:{event['seq']}",
            "sequence": event["seq"], "action_type": event.get("event_type"), "status": event.get("status"),
            "input": body.get("input", {}), "output": body, "time": event.get("emitted_at_utc")})
    result = outcome.get("result") or {}
    overall = compatibility.get("overall_result") or {"status": {"MATCHED": "success", "PARSED": "success",
        "SKIPPED": "skipped", "CANCELLED": "cancelled", "RUNNING": "running", "QUEUED": "running"}.get(trace["status"], "failed"),
        "reason": outcome.get("failure_code"), "elapsed_ms": outcome.get("duration_ms"),
        "tmdb_result": {"id": result.get("tmdb_id"), "media_type": result.get("media_type"), "title": result.get("title")} if trace["status"] == "MATCHED" else None}
    if "llm_usage" in outcome:
        overall = {**overall, "llm_usage": outcome["llm_usage"]}
    return {"schema_version": 3, "request_id": trace["request_id"], "original_name": trace["input"].get("title"),
        "source": trace["source"], "stage": trace["input"].get("stage", "resolve"), "created_at": trace["started_at"],
        "context": compatibility.get("context") or {}, "actions": actions,
        "provider_results": compatibility.get("provider_results") or [], "tmdb_results": compatibility.get("tmdb_results") or [],
        "overall_result": overall, "trace": trace}


def record_view(payload, compact=False):
    row = {"REQUEST_ID": payload["request_id"], "ORIGINAL_NAME": payload.get("original_name"), "SOURCE": payload.get("source"),
        "STAGE": payload.get("stage"), "CREATED_AT": payload.get("created_at"), "SUMMARY": encode(summary(payload))}
    if not compact:
        for key in ("context", "actions", "provider_results", "overall_result", "tmdb_results"):
            row[key.upper()] = encode(payload.get(key))
    return SimpleNamespace(**row)


class LegacyHistory:
    def __init__(self, repository=None):
        self.repository = repository or RecognitionRepository()

    def insert(self, payload):
        value = bundle(payload)
        if not retained(value):
            return False
        return payload["request_id"] if self.repository.save(value["trace"], value["events"], value["candidates"]) else False

    def conditions(self, actor="0", **filters):
        query = HistoryQuery(self.repository).conditions(actor, {k: v for k, v in filters.items() if k != "status"})
        conditions = [query]
        if filters.get("status"):
            status = filters["status"].lower()
            native = {"success": ["MATCHED", "PARSED"], "failed": ["FAILED", "TIMEOUT", "REVIEW_REQUIRED"],
                      "skipped": ["SKIPPED"], "cancelled": ["CANCELLED"], "running": ["RUNNING", "QUEUED"]}.get(
                          status, [status.upper()])
            conditions.append({"$or": [{"status": {"$in": native}}, {"view.statuses": status}]})
        for key, op in (("created_from", "$gte"), ("created_to", "$lte"), ("snapshot_at", "$lte")):
            if filters.get(key):
                conditions.append({"started_at": {op: timestamp(filters[key])}})
        if filters.get("before_cursor"):
            created, identity = filters["before_cursor"]
            conditions.append(self.before(timestamp(created), str(identity)))
        return trace_pipeline({"$and": conditions}, filters)

    @staticmethod
    def before(created, identity):
        return {"$or": [{"started_at": {"$lt": created}}, {"started_at": created, "request_id": {"$lt": identity}}]}

    def listing(self, *, actor="0", page=1, page_size=20, include_total=True, **filters):
        stages = self.conditions(actor, **filters)
        with self.repository.transaction(lock=False) as (session, _):
            total, rows = trace_page(session, stages, max(1, int(page)), min(100, int(page_size)), include_total)
        items = []
        for row in rows:
            view = row["view"]
            value = view["summary"]
            if not value:
                payload = legacy_payload(dict(row, input={"title": view["title"], "stage": view["stage"]},
                    outcome={"failure_code": view["failure_code"], "duration_ms": view["duration_ms"],
                             "result": {"media_type": view["media_type"], "tmdb_id": view["tmdb_id"],
                                        "title": view["result_title"]}}))
                value = summary(payload)
            items.append(SimpleNamespace(REQUEST_ID=row["request_id"], CREATED_AT=row["started_at"],
                                         SOURCE=row["source"], ORIGINAL_NAME=view["title"],
                                         STAGE=view["stage"] or "resolve", SUMMARY=encode(value)))
        return total, items

    def detail(self, request_id, actor="0"):
        # 必须先完成授权，再读取完整事件和候选项正文。
        if HistoryQuery(self.repository).detail(request_id, actor) is None:
            return None, []
        trace = self.repository.get(request_id)
        if trace is None:
            return None, []
        payload = legacy_payload(trace)
        attempts = [SimpleNamespace(ATTEMPT_ID=str(item.get("attempt_id")), PROVIDER_ID=str(item.get("provider_id")),
            STATUS=item.get("status"), INPUT=encode(item.get("input")), RAW_RESULT=encode(item.get("raw_result")),
            NORMALIZED_RESULT=encode(item.get("normalized_result")), TMDB_RESULTS=encode(item.get("tmdb_results")),
            ERROR=item.get("error"), ELAPSED_MS=item.get("elapsed_ms")) for item in payload["provider_results"]]
        return record_view(payload), attempts

    def append(self, request_id, action_type, reason, details=None, business_status="skipped"):
        with self.repository.transaction() as (session, _state):
            row = session.get(TraceRow, str(request_id))
            if row is None:
                return False
            outcome = json.loads(row.OUTCOME or "{}")
            if not outcome.get("compatibility"):
                projected = legacy_payload({"request_id": row.REQUEST_ID, "source": row.SOURCE,
                    "started_at": row.STARTED_AT, "status": row.STATUS, "input": json.loads(row.INPUT), "outcome": outcome})
                outcome["compatibility"] = {key: projected[key] for key in ("stage", "context", "provider_results", "tmdb_results", "overall_result")}
            compatibility = outcome["compatibility"]
            overall = compatibility.setdefault("overall_result", {})
            overall["business_result"] = {"status": business_status, "reason": reason, "details": redact(details or {})}
            attempts = compatibility.get("provider_results") or []
            attempt_id = None
            for attempt in reversed(attempts):
                if attempt.get("provider_id") == "anitopy_ml" and attempt.get("status") == "skipped":
                    attempt_id = attempt.get("attempt_id")
                    if str(attempt.get("error") or "").startswith("ai_deferred"):
                        attempt["error"] = reason
                    break
            latest = session.documents(EventRow, {"request_id": row.REQUEST_ID}, order=[("seq", -1)], limit=1)
            seq = latest[0]["seq"] + 1 if latest else 1
            previous_event = latest[0]["payload"] if latest else None
            offset = json.loads(previous_event).get("offset_ns", 0) if previous_event else 0
            action = {"action_id": f"{request_id}:{seq}", "sequence": seq, "action_type": action_type,
                "provider_id": "anitopy_ml", "attempt_id": attempt_id, "status": business_status, "input": {}, "output": redact(details or {}), "reason": reason, "time": utc_now()}
            session.add(EventRow(REQUEST_ID=row.REQUEST_ID, SEQ=seq, NODE_ID="legacy/"+action_type, STATUS=business_status,
                PAYLOAD=encode({"schema_version": 3, "request_id": row.REQUEST_ID, "seq": seq, "node_id": "legacy/"+action_type,
                    "event_type": action_type, "status": business_status, "emitted_at_utc": utc_now(), "offset_ns": offset,
                    "durability": "persistent", "payload": {"legacy_action": action, "provider_id": "anitopy_ml", "after_completion": row.STATUS in TERMINAL}})))
            previous = compatibility.get("summary") or summary({"overall_result": overall})
            previous["overall_result"]["business_result"] = overall["business_result"]
            previous["provider_results"] = summary({"provider_results": attempts})["provider_results"]
            previous.setdefault("actions", []).append({key: action[key] for key in ("sequence", "action_type", "status")})
            compatibility["summary"] = previous
            row.OUTCOME, row.VERSION = encode(redact(outcome)), row.VERSION+1
            return True

    def export(self, *, actor="0", page_size=100, **filters):
        """开始 HTTP 流式传输前先生成一致的读取快照。"""
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as output:
            with self.repository.transaction(lock=False) as (session, _):
                stages = self.conditions(actor, **filters)
                cursor = None
                while True:
                    query = list(stages)
                    if cursor:
                        query.append({"$match": self.before(*cursor)})
                    rows = session.aggregate(TraceRow, [*query, {"$sort": ORDER}, {"$limit": min(100, page_size)}])
                    if not rows:
                        break
                    match = {"request_id": {"$in": [row["request_id"] for row in rows]}}
                    events, candidates = {}, {}
                    for model, target, order in ((EventRow, events, [("request_id", 1), ("seq", 1)]),
                                                 (CandidateRow, candidates, [("request_id", 1), ("rank", 1), ("tmdb_id", 1)])):
                        for item in session.documents(model, match, order=order, fields=["request_id", "payload"]):
                            target.setdefault(item["request_id"], []).append(json.loads(item["payload"]))
                    for row in rows:
                        identity = row["request_id"]
                        trace = {k: row[k] for k in ("request_id", "started_at", "finished_at", "status", "source", "version")}
                        trace.update(mode=row["record_mode"], input=json.loads(row["input"]), outcome=json.loads(row["outcome"]),
                                     events=events.get(identity, []), candidates=candidates.get(identity, []))
                        output.write(json.dumps(legacy_payload(trace), ensure_ascii=False, separators=(",", ":"))+"\n")
                    cursor = rows[-1]["started_at"], rows[-1]["request_id"]
            output.seek(0)
            yield from output

    def archive(self, older_than, archive_path, delete_archived=False, batch_size=500):
        if type(delete_archived) is not bool:
            raise ValueError("delete_archived must be boolean")
        directory = os.path.dirname(os.path.abspath(archive_path))
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".recognition-archive-", suffix=".tmp")
        count = deleted = 0
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                for line in self.export(created_to=older_than):
                    output.write(line)
                    count += 1
                output.flush()
                os.fsync(output.fileno())
            if not count:
                return {"archived_count": 0, "deleted_count": 0, "archive_path": None}
            os.link(temporary, archive_path)
            if delete_archived:
                from app.media.recognition.cleanup import CleanupService
                with open(archive_path, encoding="utf-8") as source:
                    for line in source:
                        item = json.loads(line)
                        with self.repository.transaction() as (session, _):
                            row = session.get(TraceRow, item["request_id"])
                            if row is None or row.STATUS not in TERMINAL or row.VERSION != item["trace"]["version"] or self.repository._protected(session,row):
                                continue
                            deleted += CleanupService._delete(session, [row.REQUEST_ID])
            return {"archived_count": count, "deleted_count": deleted, "archive_path": archive_path}
        finally:
            os.unlink(temporary)
