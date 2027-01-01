"""为 V3 历史记录和运维控制提供简短、可移植的事务。"""

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import re
import time

from app.storage.recognition import TraceRow, EventRow, CandidateRow, TaskRow
from app.media.recognition.session import recognition_transaction


TERMINAL = frozenset({"MATCHED", "PARSED", "FAILED", "TIMEOUT", "REVIEW_REQUIRED", "CANCELLED", "SKIPPED"})
ACTIVE_TASKS = frozenset({"QUEUED", "RUNNING", "CANCELLING"})


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def encode(value):
    wire = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(wire.encode()) > 2 * 1024 * 1024:
        raise ValueError("recognition payload exceeds 2 MiB")
    return wire


def _fill_missing_scope(trace_input, scope):
    if trace_input.get("scope") is not None or not isinstance(scope, dict):
        return False
    from app.media.recognition.identity import IdentityScope
    try:
        if asdict(IdentityScope(**scope)) != scope:
            return False
    except (TypeError, ValueError):
        return False
    trace_input["scope"] = scope
    return True


def restore_trace_scope(request_id, trace_input, events):
    """旧记录只在同一请求的身份事件中保存了确认范围，读取时补全。"""
    if trace_input.get("scope") is not None:
        return
    for event in events:
        if (event.get("request_id") != request_id or event.get("node_id") != "identity"
                or event.get("event_type") != "identity_scope" or event.get("status") != "success"):
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and _fill_missing_scope(trace_input, payload.get("scope")):
            return


def reserved_tasks(session, now):
    return session.distinct(TaskRow, "request_id", {"kind": "recognition_idempotency", "lease_until": {"$gt": now}})


def active_requests(session, now):
    return session.distinct(TaskRow, "request_id", {"state": {"$in": list(ACTIVE_TASKS)}, "lease_until": {"$gt": now}})


class RecognitionRepository:
    transaction = staticmethod(recognition_transaction)

    @staticmethod
    def _protected(session, row, now=None):
        now = time.time() if now is None else now
        if row.EXPORT_UNTIL > now:
            return True
        return bool(session.documents(TaskRow, {"request_id": row.REQUEST_ID, "state": {"$in": list(ACTIVE_TASKS)},
                                                 "lease_until": {"$gt": now}}, limit=1, fields=["task_id"]))

    def save(self, trace, events=(), candidates=(), *, task_fence=None):
        status = trace["status"]
        if status not in TERMINAL | {"QUEUED", "RUNNING"}:
            raise ValueError("invalid trace status")
        mode = trace["mode"]
        if mode == "none":
            return False
        if mode not in {"all", "failed"}:
            raise ValueError("invalid record mode")
        with self.transaction() as (session, state):
            if task_fence is not None:
                task = session.get(TaskRow, trace["request_id"])
                control = json.loads(task.CONTROL or "{}") if task is not None else {}
                if (task is None or task.OWNER_ID != task_fence["owner"] or task.LEASE_UNTIL <= time.time()
                        or control.get("generation") != task_fence["generation"] or control.get("schema_version") != 3):
                    return False
            trace_input = trace.get("input", {})
            existing = session.get(TraceRow, trace["request_id"])
            finished = trace.get("finished_at")
            if (finished and state.CLEAR_FINISHED_BEFORE and finished <= state.CLEAR_FINISHED_BEFORE
                    and (existing is None or not self._protected(session, existing))):
                if existing is not None and existing.STATUS in {"RUNNING", "QUEUED"}:
                    session.remove(EventRow, {"request_id": existing.REQUEST_ID})
                    session.remove(CandidateRow, {"request_id": existing.REQUEST_ID})
                    session.delete(existing)
                return False
            if existing is None:
                existing = TraceRow(REQUEST_ID=trace["request_id"], STARTED_AT=trace["started_at"],
                    STARTED_MONOTONIC_NS=trace["started_monotonic_ns"], STATUS=status, RECORD_MODE=mode,
                    SOURCE=trace.get("source", "unknown"), VERSION=0, EXPORT_UNTIL=0,
                    INPUT=encode(trace_input))
                session.add(existing)
            elif existing.STARTED_AT != trace["started_at"]:
                raise ValueError("trace start time is immutable")
            elif existing.STATUS in TERMINAL and existing.STATUS != status:
                raise ValueError("terminal trace cannot transition backwards")
            elif trace_input.get("scope") is not None:
                # “记录全部”会在解析作品前建档，后续只补入确认范围，保留原始请求和归属。
                saved_input = json.loads(existing.INPUT)
                if _fill_missing_scope(saved_input, trace_input["scope"]):
                    existing.INPUT = encode(saved_input)
            existing.STATUS, existing.FINISHED_AT = status, finished
            existing.OUTCOME = encode(trace.get("outcome"))
            existing.VERSION += 1
            latest = session.documents(EventRow, {"request_id": existing.REQUEST_ID}, order=[("seq", -1)],
                                       limit=1, fields=["seq"])
            sequence = latest[0]["seq"] if latest else 0
            events = list(events)
            previous_ids = [event["seq"] for event in events if event["seq"] <= sequence]
            previous_rows = {}
            if previous_ids:
                previous_rows = {row.SEQ: row for row in session.records(
                    EventRow, {"request_id": existing.REQUEST_ID, "seq": {"$in": previous_ids}})}
            for event in events:
                seq = event["seq"]
                if seq <= sequence:
                    old = previous_rows.get(seq)
                    previous = json.loads(old.PAYLOAD) if old is not None else {}
                    if {k: v for k, v in previous.items() if k != "durability"} != {k: v for k, v in event.items() if k != "durability"}:
                        raise ValueError("conflicting event sequence")
                    if previous != event:
                        old.PAYLOAD = encode(event)
                    continue
                if seq != sequence + 1:
                    raise ValueError("event sequence gap")
                row = EventRow(REQUEST_ID=existing.REQUEST_ID, SEQ=seq, NODE_ID=event["node_id"],
                               STATUS=event["status"], PAYLOAD=encode(event))
                session.add(row)
                previous_rows[seq] = row
                sequence = seq
            candidates = list(candidates)
            known = {}
            if candidates:
                known = {(row.MEDIA_TYPE, row.TMDB_ID): row for row in session.records(
                    CandidateRow, {"request_id": existing.REQUEST_ID})}
            for candidate in candidates:
                if candidate["media_type"] not in {"movie", "tv"} or type(candidate["tmdb_id"]) is not int or candidate["tmdb_id"] <= 0:
                    raise ValueError("invalid candidate identity")
                key = (candidate["media_type"], candidate["tmdb_id"])
                row = known.get(key)
                if row is None:
                    row = CandidateRow(REQUEST_ID=existing.REQUEST_ID, MEDIA_TYPE=candidate["media_type"], TMDB_ID=candidate["tmdb_id"])
                    session.add(row)
                    known[key] = row
                row.RANK, row.PAYLOAD = candidate.get("rank"), encode(candidate)
            return True

    def get(self, request_id):
        with self.transaction(lock=False) as (session, _state):
            row = session.get(TraceRow, request_id)
            if row is None:
                return None
            events = [json.loads(item.PAYLOAD) for item in session.records(
                EventRow, {"request_id": request_id}, order=[("seq", 1)])]
            trace_input = json.loads(row.INPUT)
            restore_trace_scope(request_id, trace_input, events)
            candidates = session.records(CandidateRow, {"request_id": request_id}, order=[("rank", 1)])
            return {"request_id": request_id, "started_at": row.STARTED_AT, "finished_at": row.FINISHED_AT,
                    "started_monotonic_ns": row.STARTED_MONOTONIC_NS, "status": row.STATUS,
                    "mode": row.RECORD_MODE, "source": row.SOURCE, "version": row.VERSION,
                    "input": trace_input, "outcome": json.loads(row.OUTCOME),
                    "events": events,
                    "candidates": [json.loads(item.PAYLOAD) for item in candidates]}

    def export_lease(self, request_ids, seconds=60):
        if not 0 < seconds <= 300 or len(request_ids) > 2000:
            raise ValueError("invalid export lease")
        with self.transaction() as (session, _state):
            return session.call(lambda db, tx: db.recognition_trace.update_many(
                {"request_id": {"$in": list(request_ids)}}, {"$max": {"export_until": time.time() + seconds}},
                session=tx)).matched_count

    def task(self, task_id, *, owner, state="QUEUED", kind="recognition", request_id=None,
             lease_until=0, control=None, retain=True):
        allowed = {"scope", "cutoff", "deleted", "skipped", "remaining", "idempotency_hash", "error_code", "retention_cutoff", "max_records"}
        if control is not None and (not isinstance(control, dict) or set(control) - allowed):
            raise ValueError("task metadata cannot contain recognition input/result")
        for key, value in (control or {}).items():
            if key in {"deleted", "skipped", "remaining", "max_records"} and (type(value) is not int or value < 0):
                raise ValueError("invalid control counter")
            if key == "scope" and value not in {"expired", "all_completed"}:
                raise ValueError("invalid control scope")
            if key in {"cutoff", "retention_cutoff"}:
                datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
            if key == "idempotency_hash" and not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("invalid control digest")
            if key == "error_code" and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", value):
                raise ValueError("invalid control error code")
        if state not in ACTIVE_TASKS | {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"}:
            raise ValueError("invalid task state")
        with self.transaction() as (session, _record_state):
            row = session.get(TaskRow, task_id)
            if row is None:
                row = TaskRow(TASK_ID=task_id, OWNER_ID=str(owner), KIND=kind, REQUEST_ID=request_id,
                              STATE=state, LEASE_UNTIL=lease_until, CREATED_AT=utc_now())
                session.add(row)
            elif row.OWNER_ID != str(owner):
                raise ValueError("task owner mismatch")
            elif row.STATE in {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"} and state != row.STATE:
                raise ValueError("terminal task cannot transition backwards")
            row.STATE, row.LEASE_UNTIL = state, lease_until
            if control is not None:
                row.CONTROL = encode(control)
            if not retain and state not in ACTIVE_TASKS and lease_until <= time.time():
                session.delete(row)
        return task_id

    def get_task(self, task_id, owner):
        with self.transaction(lock=False) as (session, _state):
            row = session.get(TaskRow, task_id)
            if row is None or row.OWNER_ID != str(owner):
                return None
            return {"task_id": task_id, "state": row.STATE, "kind": row.KIND,
                    "control": json.loads(row.CONTROL or "{}"), "lease_until": row.LEASE_UNTIL}

    def active_task(self, request_id):
        with self.transaction(lock=False) as (session, _state):
            return bool(session.documents(TaskRow, {"request_id": str(request_id), "state": {"$in": list(ACTIVE_TASKS)},
                                                    "lease_until": {"$gt": time.time()}}, limit=1, fields=["task_id"]))

    def prune_tasks(self):
        now = time.time()
        current = datetime.fromtimestamp(now, timezone.utc)
        cutoff = (current-timedelta(days=1)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        volatile_cutoff = (current-timedelta(seconds=60)).isoformat(timespec="microseconds").replace("+00:00", "Z")
        with self.transaction() as (session, _state):
            session.call(lambda db, tx: db.recognition_task.update_many(
                {"state": {"$in": list(ACTIVE_TASKS)}, "lease_until": {"$lte": now},
                 "kind": {"$nin": ["cleanup", "recognition_async"]}}, {"$set": {"state": "INTERRUPTED"}}, session=tx))
            docs = session.aggregate(TaskRow, [
                {"$match": {"state": {"$nin": list(ACTIVE_TASKS)}, "lease_until": {"$lte": now},
                            "task_id": {"$nin": reserved_tasks(session, now)}}},
                {"$lookup": {"from": TraceRow.collection, "localField": "request_id", "foreignField": "_id",
                             "pipeline": [{"$project": {"_id": 1}}], "as": "saved"}},
                {"$match": {"$or": [{"created_at": {"$lt": cutoff}},
                                    {"kind": {"$in": ["recognition", "recognition_async"]}, "saved": []}]}},
                {"$sort": {"created_at": 1, "task_id": 1}}, {"$limit": 2000}, {"$unset": "saved"}])
            rows = [session.track(TaskRow, doc) for doc in docs]
            ids = []
            for row in rows:
                # 异步任务结束后留出与临时轨迹相同的轮询窗口；有效幂等预约另行保护。
                if row.KIND == "recognition_async":
                    control = json.loads(row.CONTROL or "{}")
                    released = control.get("resource_released_at") or control.get("updated_at") or row.CREATED_AT
                    if released > volatile_cutoff:
                        continue
                    mode = control.get("record_mode", "failed")
                    retained = mode == "all" or mode == "failed" and row.STATE in {"FAILED", "INTERRUPTED"}
                    if row.CREATED_AT >= cutoff and retained:
                        # 应保留的轨迹可能仍在等待暂存恢复，不能提前移除恢复所需的任务栅栏。
                        continue
                ids.append(row.TASK_ID)
            if ids:
                session.remove(TaskRow, {"task_id": {"$in": ids}})
            return len(ids)
