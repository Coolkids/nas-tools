"""FastAPI 与原生异步事件流共用应用循环。"""
import asyncio
import socket
from contextlib import aclosing, nullcontext

import uvicorn
from starlette.responses import StreamingResponse


async def _disconnect(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


async def _pump(stream, send):
    async with aclosing(stream):
        async for frame in stream:
            async with asyncio.timeout(30):
                await send({"type": "http.response.body", "body": frame.encode(), "more_body": True})
    await send({"type": "http.response.body", "body": b""})


class EventStream(StreamingResponse):
    def __init__(self, factory):
        self.factory = factory
        super().__init__((), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no", "Vary": "Cookie"
        })

    async def __call__(self, scope, receive, send):
        state = scope["app"].state
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        sender = asyncio.create_task(_pump(self.factory(state.resources), send))
        listener = asyncio.create_task(_disconnect(receive))
        state.streams.add(sender)
        try:
            await asyncio.wait((sender, listener), return_when=asyncio.FIRST_COMPLETED)
            if sender.cancelled() and not listener.done():
                await send({"type": "http.response.body", "body": b""})
            elif sender.done() and not sender.cancelled():
                sender.result()
        except (OSError, TimeoutError):
            pass
        finally:
            state.streams.discard(sender)
            sender.cancel()
            listener.cancel()
            await asyncio.gather(sender, listener, return_exceptions=True)


def stream_response(factory):
    return EventStream(factory)


class Server(uvicorn.Server):
    def __init__(self, config, stopping):
        super().__init__(config)
        self.stopping = stopping

    def capture_signals(self):
        # 主进程统一处理退出和恢复重启信号。
        return nullcontext()

    async def on_tick(self, counter):
        return self.stopping.is_set() or await super().on_tick(counter)

    async def shutdown(self, sockets=None):
        # 长连接不应阻碍普通请求的优雅退出。
        for stream in tuple(self.config.app.state.streams):
            stream.cancel()
        await super().shutdown(sockets)


async def serve(app, options, stopping):
    cert, key = options.get("ssl_context", (None, None))
    config = uvicorn.Config(
        app, host=options["host"], port=options["port"],
        ssl_certfile=cert, ssl_keyfile=key, proxy_headers=False,
        access_log=False, ws="none", lifespan="on",
        timeout_graceful_shutdown=15, log_config=None,
    )
    server = Server(config, stopping)
    try:
        # asyncio 默认将 IPv6 套接字设为仅 IPv6，容器反向代理仍需通过 IPv4 回环访问。
        if options["host"] == "::" and socket.has_dualstack_ipv6():
            with socket.create_server(("::", options["port"]), family=socket.AF_INET6,
                                      dualstack_ipv6=True) as listener:
                await server.serve(sockets=[listener])
        else:
            await server.serve()
    except SystemExit as error:
        cause = getattr(app.state, "startup_error", None)
        if cause is not None:
            raise cause from None
        raise RuntimeError(f"ASGI 服务启动失败，请检查监听地址 {options['host']} 和端口 {options['port']}") from error
    if not server.started:
        raise RuntimeError("FastAPI 生命周期启动失败")
