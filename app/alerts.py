"""主进程告警状态。调用者只传受控文案，对象和配置标识仅保留摘要。"""
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextvars import ContextVar
from functools import wraps
from datetime import datetime, timedelta, timezone

_http_context = ContextVar("alert_http_context", default=None)
SOURCES = dict(system="系统内部", scraper="媒体刮削", artwork="图片资源", tmdb="TMDB",
               integration="外部服务", indexer="索引器", downloader="下载器",
               valkey="Valkey", mongodb="MongoDB")
STORAGE = ("valkey", "mongodb")
ACTIONS = frozenset(("get_alert_summary", "list_alerts", "get_alert", "clear_alert"))


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def digest(*parts):
    return hashlib.sha256(repr(parts).encode("utf-8", "replace")).hexdigest()[:32]


def public(row):
    return {k: v for k, v in row.items() if not k.startswith("_")}


class Alerts:
    def __init__(self):
        self.lock = threading.RLock()
        self.changed = threading.Event()
        self.stopping = threading.Event()
        self.active = {}
        self.history = {}
        self.seen = OrderedDict()
        self.failed_tasks = OrderedDict()
        self.overflow = False
        self.persistence = "memory"
        self.running = False
        self.targets = {}

    def start(self, directory, targets):
        from app.storage.bootstrap import private_file
        self.path = directory / ".alerts.json"
        self.write = private_file
        self.targets = targets
        self.changed.clear()
        self.stopping.clear()
        self.active.clear()
        self.history.clear()
        self.seen.clear()
        self.failed_tasks.clear()
        self.overflow = False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data["version"] != 1 or not isinstance(data.get("items"), list):
                raise ValueError
            for key in data.get("failed_tasks", [])[-4096:]:
                if isinstance(key, str) and re.fullmatch("[a-f0-9]{32}", key):
                    self.failed_tasks[key] = True
            for row in data["items"]:
                if (not isinstance(row, dict) or row.get("source") not in SOURCES
                        or row.get("level") not in ("warning", "error")
                        or row.get("state") not in ("active", "cleared", "recovered", "retired")
                        or row.get("resolution") not in ("auto", "manual")
                        or not all(isinstance(row.get(k), str) for k in (
                            "id", "_key", "_scope", "first_at", "last_at", "event", "target",
                            "title", "stage", "description", "advice"))
                        or type(row.get("count")) is not int or type(row.get("revision")) is not int
                        or type(row.get("external_http")) is not bool
                        or type(row.get("_needed")) is not int):
                    continue
                if row["state"] == "active":
                    row.update(_failed=0, _success=0, _last=0)
                    if len(self.active) < 1000:
                        self.active[row["_key"]] = row
                elif isinstance(row.get("closed_at"), str):
                    self.history[row["id"]] = row
            self.overflow = data.get("overflow") is True
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        self._trim()
        for row in list(self.active.values()):
            if row["source"] in STORAGE and row["_scope"] != targets[row["source"]]:
                self._close(row, "retired")
        self.persistence = "memory"
        self.running = True
        self.worker = threading.Thread(target=self._writer, name="alerts-writer", daemon=True)
        self.worker.start()
        self.changed.set()

    def stop(self):
        with self.lock:
            self.running = False
            self.stopping.set()
        self.changed.set()
        self.worker.join(timeout=5)

    def _writer(self):
        while True:
            self.changed.wait()
            self.stopping.wait(.2)
            with self.lock:
                self.changed.clear()
                final = self.stopping.is_set()
                rows = [dict(row) for row in (*self.active.values(), *self.history.values())]
                snapshot = dict(version=1, overflow=self.overflow, items=rows, failed_tasks=list(self.failed_tasks))
            try:
                self.write(self.path, json.dumps(snapshot, separators=(",", ":")))
                self.persistence = "file"
            except Exception:
                self.persistence = "memory"
                if not final:
                    self.stopping.wait(10)
                    self.changed.set()
            if final:
                return

    def _trim(self):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        while self.history:
            key = next(iter(self.history))
            if len(self.history) <= 1000 and self.history[key]["closed_at"] >= cutoff:
                break
            del self.history[key]
            self.changed.set()

    def _close(self, row, state):
        del self.active[row["_key"]]
        if len(self.active) < 998:
            self.overflow = False
        row.update(state=state, closed_at=stamp(), closed_by="管理员" if state == "cleared" else None,
                   close_reason={"cleared": "管理员已核对", "recovered": "同一对象验证成功",
                                 "retired": "停止监测"}[state])
        self.history[row["id"]] = row
        self._trim()
        self.changed.set()

    def fail(self, source, scope, event, title, *, target=None, stage="execution", description=None,
             advice=None, needed=0, warning=False, http=None, started=None, operation=None, log_ref=None):
        key = digest(source, scope, event)
        with self.lock:
            if not self.running:
                return
            if operation:
                token = (key, operation)
                if token in self.seen:
                    return
                self.seen[token] = True
                if len(self.seen) > 4096:
                    self.seen.popitem(last=False)
            now = stamp()
            row = self.active.get(key)
            if not row:
                reserved = len(set(STORAGE) - {r["source"] for r in self.active.values()})
                if len(self.active) >= 1000 - (0 if source in STORAGE else reserved):
                    self.overflow = True
                    self.changed.set()
                    return
                row = dict(id=uuid.uuid4().hex, source=source, event=event, first_at=now, count=0,
                           revision=0, state="active", closed_at=None, close_reason=None, closed_by=None,
                           _key=key, _scope=scope, _failed=0, _needed=needed,
                           resolution="auto" if needed else "manual")
                self.active[key] = row
            if not needed:
                row.update(_needed=0, resolution="manual")
            row.update(last_at=now, count=row["count"]+1, revision=row["revision"]+1,
                       _success=0, _last=0, _failed=max(row["_failed"], started or time.monotonic_ns()),
                       title=title, target=target or SOURCES[source], stage=stage, http=http,
                       external_http=http is not None, log_ref=log_ref,
                       level="warning" if warning else "error",
                       description=description or title,
                       advice=advice or "请核对相关任务及运行日志，处理后手动清除。")
            self.changed.set()
            return row["id"]

    def success(self, source, scope, started):
        with self.lock:
            for row in tuple(self.active.values()):
                if (row["source"] == source and row["_scope"] == scope and row["_needed"]
                        and started > max(row["_failed"], row["_last"])):
                    row["_last"] = started
                    row["_success"] += 1
                    if row["_success"] >= row["_needed"]:
                        self._close(row, "recovered")
                    else:
                        row["revision"] += 1
                        self.changed.set()

    def current(self, source, scope):
        with self.lock:
            return next((r["id"] for r in self.active.values()
                         if r["source"] == source and r["_scope"] == scope), None)

    def storage(self, service, status, started=None):
        if not self.running:
            return
        scope = self.targets[service]
        if status == "online":
            self.success(service, scope, started)
        elif status in ("offline", "auth"):
            self.fail(service, scope, "CONNECTION", SOURCES[service] + (" 认证失败" if status == "auth" else " 连接中断"),
                      stage="connection", started=started, needed=2,
                      advice="检查服务、网络与凭据。连续两次连接探测成功后自动恢复。")
        else:
            with self.lock:
                for row in self.active.values():
                    if row["source"] == service:
                        row["_success"] = 0
                        row["_last"] = started or time.monotonic_ns()

    def _summary(self):
        total = len(self.active)
        errors = sum(r["level"] == "error" for r in self.active.values())
        return dict(active_count=total, error_count=errors, warning_count=total-errors,
                    persistence=self.persistence, overflow=self.overflow)

    def action(self, cmd, data):
        invalid = {"code": 400, "msg": "告警参数无效"}
        if not isinstance(data, dict):
            return invalid
        with self.lock:
            self._trim()
            if cmd == "get_alert_summary":
                return dict(code=0, **self._summary())
            if cmd == "list_alerts":
                view, source, level = data.get("view", "active"), data.get("source"), data.get("level")
                limit, cursor = data.get("limit", 20), data.get("cursor", 0)
                if (view not in ("active", "history") or level not in (None, "error", "warning")
                        or source not in (None, *SOURCES) or type(limit) is not int or not 1 <= limit <= 100
                        or type(cursor) is not int or not 0 <= cursor <= 1000
                        or type(data.get("external_http", False)) is not bool):
                    return invalid
                rows = self.active.values() if view == "active" else self.history.values()
                rows = [r for r in rows if (not source or r["source"] == source)
                        and (not data.get("external_http") or r["external_http"])]
                counts = {k: sum(r["level"] == k for r in rows) for k in ("error", "warning")}
                rows = [r for r in rows if not level or r["level"] == level]
                rows.sort(key=lambda r: (r["level"] == "error", r["last_at"]) if view == "active"
                          else r["closed_at"], reverse=True)
                end = cursor + limit
                return dict(code=0, items=[public(r) for r in rows[cursor:end]], total=len(rows),
                            level_counts=counts, next_cursor=end if end < len(rows) else None,
                            summary=self._summary())
            identity = data.get("id")
            if not isinstance(identity, str):
                return invalid
            row = self.history.get(identity) or next((r for r in self.active.values() if r["id"] == identity), None)
            if not row:
                return {"code": 404, "msg": "告警不存在或已过期"}
            if cmd == "clear_alert":
                if (row["resolution"] != "manual" or row["state"] not in ("active", "cleared")
                        or type(data.get("revision")) is not int or data["revision"] != row["revision"]):
                    return {"code": 409, "msg": "告警状态已改变，请重新核对后再确认"}
                if row["state"] == "active":
                    self._close(row, "cleared")
            return dict(code=0, alert=public(row), summary=self._summary())


alerts = Alerts()


def internal(module, location, error=None, log_ref=None):
    if not alerts.running or _http_context.get():
        return
    if isinstance(error, BaseException) and (not isinstance(error, Exception) or getattr(error, "_nastool_reported", False)):
        return
    module = module if re.fullmatch(r"(?:app|web)(?:\.[a-zA-Z0-9_]+)+", module or "") else "系统内部"
    kind = type(error).__name__ if error else "ERROR"
    if not re.fullmatch("[A-Za-z_]{1,48}", kind):
        kind = "Exception"
    alerts.fail("system", digest(module, location, kind), "INTERNAL", "系统执行异常",
                target=module, description=f"运行中发生 {kind}，相关操作可能未完成。",
                log_ref=log_ref)
    if error is not None:
        try:
            error._nastool_reported = True
        except Exception:
            pass


class ErrorHandler(logging.Handler):
    def emit(self, record):
        if (_http_context.get() or record.name == __name__ or getattr(record, "alert_handled", False)
                or record.exc_info and isinstance(record.exc_info[1], BaseException)
                and not isinstance(record.exc_info[1], Exception)):
            return
        internal(record.name, (record.filename, record.lineno), record.exc_info[1] if record.exc_info else None)


def storage_error(error):
    from valkey.exceptions import AuthenticationError, AuthorizationError, ConnectionError, TimeoutError
    if isinstance(error, AuthorizationError):
        return
    if isinstance(error, (ConnectionError, TimeoutError, OSError)):
        error._nastool_reported = True
        alerts.storage("valkey", "auth" if isinstance(error, AuthenticationError) else "offline")


def network(source, scope, started, error=None, *, status=None, method="GET", target=None,
            title=None, reason=None, needed=1, stage=None, operation=None, advice=None):
    """只提取受控分类，不保存错误、响应正文或地址。"""
    if not alerts.running or getattr(error, "alert_local", False):
        return
    response = getattr(error, "response", None)
    status = status or getattr(response, "status_code", None) or getattr(error, "status", None)
    status = status if type(status) is int and 100 <= status <= 599 else None
    if not reason:
        if status:
            reason = {401: "auth", 403: "auth", 407: "proxy", 429: "rate_limit", 404: "missing"}.get(
                status, "upstream" if status >= 500 else "response")
        else:
            current = error
            reason = "connection"
            for _ in range(5):
                if current is None:
                    break
                name = type(current).__name__.lower()
                if "timeout" in name:
                    reason = "timeout"
                elif "ssl" in name or "certificate" in name:
                    reason = "tls"
                elif "proxy" in name:
                    reason = "proxy"
                elif "gaierror" in name or "nameresolution" in name:
                    reason = "dns"
                elif "auth" in name or "loginfailed" in name or "permission" in name:
                    reason = "auth"
                current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    labels = dict(timeout="请求超时", connection="连接失败", tls="TLS 握手失败", dns="域名解析失败",
                  proxy="代理连接失败", auth="认证或授权失败", rate_limit="请求被限流",
                  upstream="上游服务异常", missing="目标资源缺失", response="响应异常", invalid="响应校验失败")
    if reason not in labels:
        reason = "response"
    if method not in ("GET", "POST", "HEAD", "PUT", "DELETE", "PATCH"):
        method = "HTTP"
    retry = getattr(error, "retry_after_seconds", None)
    if retry is None and response is not None:
        retry = (getattr(response, "headers", None) or {}).get("Retry-After")
    http = dict(service=SOURCES[source], method=method, status=status, reason=reason)
    if type(retry) in (int, float) and 0 <= retry <= 86400:
        http["retry_after_seconds"] = int(retry)
    elif isinstance(retry, str) and re.fullmatch("[0-9]{1,5}", retry) and int(retry) <= 86400:
        http["retry_after_seconds"] = int(retry)
    if error is not None:
        try:
            error._nastool_reported = True
        except Exception:
            pass
    return alerts.fail(source, scope, "HTTP_" + reason.upper(), title or SOURCES[source] + labels[reason],
                       target=target or SOURCES[source] + " · " + scope[:8], description=labels[reason],
                       stage=stage or reason, http=http, started=started, needed=needed, operation=operation,
                       warning=(reason == "rate_limit" or method == "GET" and
                                (reason in ("timeout", "upstream", "missing")
                                 or source == "artwork" and reason == "invalid")),
                       advice=advice or ("检查服务及授权。同一对象请求验证成功后自动恢复。" if needed
                                        else "核对本次请求的实际结果，避免重复提交。"))


def install_hooks(loop):
    handler = ErrorHandler(logging.ERROR)
    root = logging.getLogger()
    root.addHandler(handler)
    previous_thread = threading.excepthook
    previous_async = loop.get_exception_handler()

    def uncaught(error):
        if isinstance(error, Exception):
            tb = error.__traceback__
            while tb and tb.tb_next:
                tb = tb.tb_next
            if tb:
                internal(tb.tb_frame.f_globals.get("__name__"), tb.tb_lineno, error)

    def thread_hook(args):
        uncaught(args.exc_value)
        previous_thread(args)

    def async_hook(event_loop, context):
        uncaught(context.get("exception"))
        if previous_async:
            previous_async(event_loop, context)
        else:
            event_loop.default_exception_handler(context)

    threading.excepthook = thread_hook
    loop.set_exception_handler(async_hook)

    def restore():
        root.removeHandler(handler)
        threading.excepthook = previous_thread
        loop.set_exception_handler(previous_async)

    return restore


def provider_result(task, value, status):
    """在主管进程读取工作结果，跳过未发出请求的取消、排队与配置错误。"""
    if not alerts.running or status == "cancelled" or task.item.payload.get("probe"):
        return
    if task.dispatched is None:
        if status in ("error", "timeout"):
            alerts.fail("system", digest(task.item.kind), "WORK_QUEUE", "识别工作队列不可用")
        return
    if task.item.kind != "parse":
        return
    if status == "error":
        alerts.fail("system", digest("worker", task.item.kind), "PROCESS", "识别子进程异常")
        return
    if getattr(value, "provider_id", None) != "openai":
        return
    diagnostics = getattr(value, "raw_result", None)
    attempts = diagnostics.get("attempts") if isinstance(diagnostics, dict) else None
    if not attempts or not isinstance(attempts[-1], dict):
        return
    options = task.item.payload.get("options") or {}
    scope = digest("ai", *(options.get(k) for k in ("service_type", "base_url", "model", "secret_revision", "api_key")))
    sequence = int(task.dispatched * 1e9)
    if value.status == "success":
        alerts.success("integration", scope, sequence)
    else:
        code = attempts[-1].get("http_status")
        network("integration", scope, sequence, status=code, operation=task.task_id, target="AI 识别服务", method="POST",
                reason="timeout" if value.status == "timeout" else "invalid" if code == 200 else None)


def tmdb_scope(url, method):
    from urllib.parse import parse_qs, urlsplit
    parts = urlsplit(url)
    return digest(parts.netloc, method, re.sub(r"/[0-9]+", "/#", parts.path),
                  parse_qs(parts.query).get("api_key"))


def tmdb_failure(url, method, sequence, error):
    error = error.last_attempt.exception() if hasattr(error, "last_attempt") else error
    code = getattr(getattr(error, "response", None), "status_code", None)
    scope = tmdb_scope(url, method)
    network("tmdb", digest(scope, url) if code == 404 else scope, sequence, error,
            needed=0 if code == 404 else 1, method=method.upper(),
            reason="invalid" if isinstance(error, ValueError) or type(error).__name__ == "TMDbException" else None)



class HttpOutcome:
    """有业务判定的调用由外层决定最终结果，中间尝试不单独建单。"""

    def __init__(self, source, scope, target, method="GET", needed=1):
        self.source, self.scope, self.target = source, scope, target
        self.method, self.needed = method, needed
        self.started = time.monotonic_ns()
        self.error = self.status = None
        self.valid = False
        self.ignore = False

    def __enter__(self):
        self.token = _http_context.set(self)
        return self

    def __exit__(self, kind, error, tb):
        _http_context.reset(self.token)
        if self.ignore or kind and not isinstance(error, Exception):
            if error is not None and self.ignore:
                error._nastool_reported = True
            return
        if self.valid and error is None:
            alerts.success(self.source, self.scope, self.started)
            return
        if error is not None and self.error is None:
            self.error = error
        if error is not None and getattr(error, "_nastool_reported", False):
            return
        network(self.source, self.scope, self.started, self.error, status=self.status,
                target=self.target, method=self.method, needed=self.needed,
                reason="invalid" if self.status == 200 or not self.error and not self.status else None,
                operation=getattr(self.error, "alert_request", None))


def observed_request(func):
    """包在 Tenacity 外层，兼容重试耗尽返回 None 的现有约定。"""
    @wraps(func)
    def request(client, url, *args, **kwargs):
        parent = _http_context.get()
        method = "POST" if func.__name__.startswith("post") else "GET"
        scope = digest(method, url, client._headers, client._cookies)
        outcome = parent or HttpOutcome("integration", scope, "外部请求 · " + scope[:8], method, 0)
        token = _http_context.set(outcome)
        try:
            result = func(client, url, *args, **kwargs)
            if parent is None and (outcome.error or outcome.status and outcome.status >= 400
                                   and outcome.status != 404):
                network("integration", scope, outcome.started, outcome.error, method=method,
                        status=outcome.status, needed=0)
            return result
        except Exception as error:
            outcome.error = error
            if parent is None:
                network("integration", scope, outcome.started, error, method=method, needed=0)
            raise
        finally:
            _http_context.reset(token)
    return request


def http_response(response):
    outcome = _http_context.get()
    if outcome:
        outcome.status = response.status_code
        outcome.error = None


def exhausted(state):
    outcome = _http_context.get()
    if outcome:
        outcome.error = state.outcome.exception()
        outcome.status = None
    return None
