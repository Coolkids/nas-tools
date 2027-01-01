"""识别文档的主键与检索字段，离线转换和在线写入共用。"""

import json
from types import SimpleNamespace


class Record(SimpleNamespace):
    def __init__(self, **values):
        super().__init__(**{**self.defaults, **values})

    defaults = {}

    @classmethod
    def identity(cls, value):
        if len(cls.keys) == 1:
            if not isinstance(value, str):
                raise ValueError("识别记录主键必须为字符串")
            return value
        return dict(zip(cls.keys, value, strict=True))

    def document(self):
        fields = {k.lower(): v for k, v in vars(self).items()}
        values = tuple(fields[key] for key in self.keys)
        fields["_id"] = self.identity(values[0] if len(values) == 1 else values)
        return project(self.collection, fields)


class TraceRow(Record):
    collection, keys = "recognition_trace", ("request_id",)
    defaults = dict(FINISHED_AT=None, OUTCOME=None)


class TaskRow(Record):
    collection, keys = "recognition_task", ("task_id",)
    defaults = dict(REQUEST_ID=None, CANCEL_REASON=None, CONTROL=None, LEASE_UNTIL=0)


class EventRow(Record):
    collection, keys = "recognition_event", ("request_id", "seq")


class CandidateRow(Record):
    collection, keys = "recognition_candidate", ("request_id", "media_type", "tmdb_id")


class StateRow(Record):
    collection, keys = "recognition_record_state", ("state_id",)
    defaults = dict(VERSION=0, CLEAR_FINISHED_BEFORE=None, CLEANUP_OWNER=None, CLEANUP_UNTIL=0, STATE=None)


class SecretRow(Record):
    collection, keys = "recognition_secret", ("name",)


class OverrideRow(Record):
    collection, keys = "recognition_override", ("override_key",)


class UsageRow(Record):
    collection, keys = "recognition_usage", ("call_id",)


def actor_id(data):
    value = data.get("actor_id")
    if value is not None and type(value) not in (str, int):
        raise ValueError("识别记录用户编号格式无效")
    return str(value) if value is not None else None


def project(name, fields):
    if name == TraceRow.collection:
        inputs = json.loads(fields["input"])
        outcome = json.loads(fields.get("outcome") or "null") or {}
        result = outcome.get("result") or {}
        compat = outcome.get("compatibility") or {}
        overall = compat.get("overall_result") or {}
        business = overall.get("business_result") or {}
        fields["view"] = dict(
            actor_id=actor_id(inputs), title=inputs.get("title"), stage=inputs.get("stage"),
            media_type=result.get("media_type"), result_title=result.get("title"), tmdb_id=result.get("tmdb_id"),
            source_trace_id=result.get("source_trace_id"), score=outcome.get("score"),
            duration_ms=outcome.get("duration_ms"), cache_source=outcome.get("cache_source"),
            failure_code=outcome.get("failure_code"), llm_usage=outcome.get("llm_usage"),
            summary=compat.get("summary"), statuses=[str(v.get("status") or "").lower() for v in (overall, business)],
            reasons=[v.get("reason") for v in (overall, business)])
    elif name == EventRow.collection:
        payload = json.loads(fields["payload"]).get("payload") or {}
        fields["view"] = dict(provider_id=payload.get("provider_id") if isinstance(payload, dict) else None,
                              action_type=fields["node_id"].lower().removeprefix("legacy/"))
    elif name == TaskRow.collection:
        control = json.loads(fields.get("control") or "{}")
        fields["view"] = {"actor_id": actor_id(control), "operation": control.get("operation")}
    elif name == UsageRow.collection:
        fields["view"] = {"source": json.loads(fields["usage_data"]).get("source")}
    return fields
