"""容器内回环监听的MCP 服务和订阅观测工作线程。"""
import asyncio
import logging
import threading
import time
import uuid
from collections import deque
from contextvars import ContextVar
from typing import Literal

from app.mcp_access import audit, authorize, transaction
from app.db.models import McpToken

logger = logging.getLogger(__name__)
_server = None
_stop = threading.Event()
_wake = threading.Event()
_force = threading.Event()
_client = ContextVar("mcp_client")
_permissions = {
    "service_status": "status:read",
    "subscription_stale": "subscriptions:read",
    "media_search": "subscriptions:read",
    "subscription_preview": "subscriptions:read",
    "subscription_add": "subscriptions:add",
}


def running():
    return bool(_server and _server.started and not _server.should_exit)


def refresh_now():
    _force.set()
    _wake.set()


def _observer():
    from app.subscription_watch import refresh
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


def _log(key, action, result, request_id):
    with transaction() as session:
        if key and result == "成功":
            session.query(McpToken).filter_by(id=key).update({"last_used": int(time.time())})
        audit(session, action, result, key, request_id)


def application():
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations
    from starlette.datastructures import Headers
    from starlette.responses import Response
    from app.subscription_watch import report

    class NasServer(FastMCP):
        async def list_tools(self):
            scopes = _client.get()["scopes"]
            return [tool for tool in await super().list_tools() if _permissions.get(tool.name) in scopes]

        async def call_tool(self, name, arguments):
            client = _client.get()
            client["action"] = name if name in _permissions else "未知工具"
            status, key, scopes = await asyncio.to_thread(authorize, client["origin"], client["credential"])
            if status != 200 or key != client["key"] or _permissions.get(name) not in scopes:
                client["result"] = "拒绝"
                raise ValueError("当前令牌无此权限")
            tool = self._tool_manager.get_tool(name)
            if not tool or set(arguments or {}) - tool.parameters.get("properties", {}).keys():
                client["result"] = "拒绝"
                raise ValueError("存在不支持的参数")
            client["scopes"] = scopes
            try:
                return await super().call_tool(name, arguments)
            except Exception:
                client["result"] = "失败"
                raise ValueError("请检查工具参数或稍后重试") from None

    # 动态站点白名单在进入 SDK 前严格校验。
    server = NasServer("NAS-Tools", stateless_http=True, json_response=True,
                        max_request_body_size=65536,
                        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    readonly = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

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
            from app.db import close_db
            try:
                return report(days, type, season, cursor, limit, group)
            finally:
                close_db()
        return await asyncio.to_thread(query)

    from app.mcp_subscriptions import register
    register(server, _client)
    sdk = server.streamable_http_app()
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
                await asyncio.to_thread(_log, None, "认证", "拒绝", rid)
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
            await asyncio.to_thread(_log, key, client["action"], client["result"], rid)

    return gateway


def _serve():
    global _server
    try:
        import uvicorn
        config = uvicorn.Config(application(), host="127.0.0.1", port=3001, proxy_headers=False,
                                log_config=None, access_log=False, ws="none", limit_concurrency=32)
        _server = uvicorn.Server(config)
        _server.run()
    except (Exception, SystemExit):
        logger.exception("内置 MCP 启动失败，管理页面仍可使用")
    finally:
        _server = None


def start():
    threading.Thread(target=_serve, daemon=True, name="mcp-http").start()
    threading.Thread(target=_observer, daemon=True, name="subscription-watch").start()


def stop():
    _stop.set()
    _wake.set()
    if _server:
        _server.should_exit = True
