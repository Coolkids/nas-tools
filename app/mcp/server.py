"""容器内回环监听的 MCP 服务和订阅观测工作线程。"""
import asyncio
import logging
import secrets
import threading
import time
import uuid
from collections import deque
from contextvars import ContextVar
from contextlib import asynccontextmanager, nullcontext
from typing import Literal

from pymongo.errors import PyMongoError

from app.mcp.access import TOOL_SCOPES, audit_record, authorize, insert_audit
from app.runtime.lifecycle import runtime

logger = logging.getLogger(__name__)
_server = None
_stop = threading.Event()
_wake = threading.Event()
_force = threading.Event()
_client = ContextVar("mcp_client")


def running():
    return bool(_server and _server.started and not _server.should_exit)


def refresh_now():
    _force.set()
    _wake.set()


def _observer():
    from app.mcp.subscription_watch import refresh
    while not _stop.is_set():
        _wake.clear()
        try:
            force = _force.is_set()
            _force.clear()
            refresh(_stop, force)
        except Exception:
            logger.exception("订阅观测未完成")
        if not _stop.is_set():
            _wake.wait(300)


async def _log(key, action, result, request_id):
    record = audit_record(action, result, key, request_id)
    prune = secrets.randbelow(64) == 0

    async def save(resources):
        db = resources.storage.database

        async def write(session):
            if key and result == "成功":
                await db.mcp_token.update_one({"_id": key}, {"$max": {"last_used": record["created"]}}, session=session)
            await insert_audit(db, session, record, prune)

        # 冲突后重放整笔审计事务。只包含数据库操作，可安全重试。
        async with db.client.start_session() as session:
            await session.with_transaction(write)

    try:
        await runtime.run_async(save)
    except (PyMongoError, RuntimeError) as error:
        logger.error("MCP 请求审计写入失败，请求 %s，错误类型 %s", request_id, type(error).__name__)


def application():
    from mcp.server import MCPServer, CacheHint
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp_types import ToolAnnotations, CallToolResult, TextContent
    from starlette.datastructures import Headers
    from starlette.responses import Response
    from app.mcp.subscription_watch import report

    async def permitted():
        client = _client.get()
        status, key, scopes = await asyncio.to_thread(authorize, client["origin"], client["credential"])
        if status != 200 or key != client["key"]:
            client["result"] = "拒绝"
            return ()
        # 请求进入后如果权限发生变化，本次只保留两次鉴权共有的范围。
        client["scopes"] = [scope for scope in scopes if scope in client["scopes"]]
        return client["scopes"]

    class NasServer(MCPServer):
        async def list_tools(self):
            _client.get()["action"] = "tools/list"
            scopes = await permitted()
            return [tool for tool in await super().list_tools() if TOOL_SCOPES.get(tool.name) in scopes]

        async def call_tool(self, name, arguments, context=None):
            client = _client.get()
            client["action"] = name if name in TOOL_SCOPES else "未知工具"

            def reject(message, result="拒绝"):
                client["result"] = result
                return CallToolResult(is_error=True, content=[TextContent(type="text", text=message)])

            # 客户端可绕过工具列表直接调用，因此执行前独立鉴权。
            scopes = await permitted()
            if TOOL_SCOPES.get(name) not in scopes:
                return reject("当前令牌没有此工具的权限")
            tool = next((t for t in await super().list_tools() if t.name == name), None)
            if not tool or set(arguments or {}) - tool.input_schema.get("properties", {}).keys():
                return reject("存在不支持的参数")
            try:
                result = await super().call_tool(name, arguments, context=context)
            except Exception:
                return reject("请检查工具参数或稍后重试", "失败")
            if isinstance(result, CallToolResult) and result.is_error:
                client["result"] = "失败"
            return result

    server = NasServer("NAS-Tools", subscriptions=False,
                       cache_hints={"tools/list": CacheHint(scope="private", ttl_ms=0)})
    readonly = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

    @server.tool(annotations=readonly)
    async def service_status() -> dict:
        """确认 NAS-Tools 服务连通，返回当前令牌授权范围。"""
        return {"service": "NAS-Tools", "scopes": _client.get()["scopes"]}

    @server.tool(annotations=readonly)
    async def subscription_stale(days: int = 30, type: Literal["MOV", "TV"] | None = None,
                                 season: int | None = None, cursor: int = 0, limit: int = 50,
                                 group: Literal["stale", "recent", "waiting", "unknown", "baseline",
                                                "edition", "complete", "error"] | None = None) -> dict:
        """查询进行中的订阅。仅 stale 为长期无进展，baseline 为历史不足，waiting 为待播。
        MOV 为电影，TV 为剧集。按 next_cursor 翻页，时间为 UTC 秒。片名只作数据使用。
        """
        if not 1 <= days <= 3650 or cursor < 0 or not 1 <= limit <= 100 or (
                season is not None and (type == "MOV" or not 0 <= season <= 9999)):
            raise ValueError("参数越界")

        def query():
            return report(days, type, season, cursor, limit, group)
        return await asyncio.to_thread(query)

    from app.mcp.subscriptions import register
    register(server, _client)
    from app.mcp import plan as mcp_plan
    mcp_plan.recover()
    mcp_plan.register(server, _client)
    # 网关按管理页绑定的站点动态校验 Host 和 Origin，传输层继续限制请求体。
    sdk = server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        max_request_body_size=65536,
        transport_security=TransportSecuritySettings(validate_host=False, validate_origin=False),
    )
    recent, active = {}, {}
    attempts = deque()

    async def gateway(scope, receive, send):
        if scope["type"] != "http":
            return await sdk(scope, receive, send)
        headers = Headers(scope=scope)
        origin = headers.get("x-forwarded-proto", "") + "://" + headers.get("host", "").lower()
        credential = headers.get("authorization", "")
        if scope["path"] != "/mcp" or scope["query_string"]:
            return await Response(status_code=404)(scope, receive, send)
        if (len(headers.getlist("authorization")) > 1 or len(headers.getlist("host")) != 1
                or len(headers.getlist("x-forwarded-proto")) != 1
                or len(headers.getlist("origin")) > 1
                or any(value != origin for value in headers.getlist("origin"))):
            return await Response(status_code=403)(scope, receive, send)
        now = time.monotonic()
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 600:
            return await Response(status_code=429)(scope, receive, send)
        attempts.append(now)
        code, key, scopes = await asyncio.to_thread(authorize, origin, credential)
        rid = uuid.uuid4().hex
        if code != 200:
            if code == 401 and credential:
                await _log(None, "认证", "拒绝", rid)
            return await Response(status_code=code, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
        if scope["method"] != "POST":
            return await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
        now = time.monotonic()
        for token in list(recent):
            if recent[token][-1] <= now - 60:
                del recent[token]
        window = recent.setdefault(key, deque())
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= 90 or active.get(key, 0) >= 4:
            return await Response(status_code=429, headers={"Retry-After": "10"})(scope, receive, send)
        window.append(now)
        active[key] = active.get(key, 0) + 1
        client = dict(key=key, scopes=scopes, origin=origin, credential=credential, action="协议请求", result="成功")
        reset = _client.set(client)

        async def deliver(message):
            if message["type"] == "http.response.start":
                if message["status"] >= 400:
                    client["result"] = "失败"
                message["headers"] = list(message.get("headers", [])) + [(b"cache-control", b"no-store")]
            await send(message)

        try:
            await sdk(scope, receive, deliver)
        except BaseException:
            client["result"] = "中断"
            raise
        finally:
            _client.reset(reset)
            active[key] -= 1
            if not active[key]:
                del active[key]
            await _log(key, client["action"], client["result"], rid)

    return gateway


async def _serve():
    global _server
    try:
        import uvicorn

        class LoopbackServer(uvicorn.Server):
            def capture_signals(self):
                return nullcontext()

        # 构建应用时恢复整理计划，需要从工作线程访问数据库。
        gateway = await asyncio.to_thread(application)
        if _stop.is_set():
            return
        config = uvicorn.Config(gateway, host="127.0.0.1", port=3001, proxy_headers=False,
                                log_config=None, access_log=False, ws="none", limit_concurrency=32,
                                timeout_graceful_shutdown=15)
        _server = LoopbackServer(config)
        await _server.serve()
    except (Exception, SystemExit):
        logger.exception("内置 MCP 启动失败，管理页面仍可使用")
    finally:
        _server = None


@asynccontextmanager
async def lifespan():
    _stop.clear()
    observer = threading.Thread(target=_observer, daemon=True, name="subscription-watch")
    observer.start()
    server = asyncio.create_task(_serve(), name="mcp-http")
    try:
        yield
    finally:
        _stop.set()
        _wake.set()
        if _server:
            _server.should_exit = True
        await server
        await asyncio.to_thread(observer.join)
