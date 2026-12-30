"""同端口提供 Flask 接口和原生异步事件流。"""

import asyncio
import socket
from contextlib import aclosing

from a2wsgi import WSGIMiddleware
from flask import Response, request
import uvicorn


def stream_response(factory):
    """仅在 Flask 路由完成鉴权后登记流，保留会话刷新和响应头处理。"""
    scope = request.environ.get("asgi.scope")
    if request.method == "GET":
        if scope is None or "nas.stream" not in scope:
            return Response("事件流需要 ASGI 服务", status=503)
        scope["nas.stream"] = factory
    return Response(mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no", "Vary": "Cookie"
    })


async def _disconnect(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


async def _pump(stream, send):
    async with aclosing(stream):
        async for frame in stream:
            async with asyncio.timeout(30):
                await send({"type": "http.response.body", "body": frame.encode(), "more_body": True})
    await send({"type": "http.response.body", "body": b""})


class Gateway:
    def __init__(self, flask_app, resources, workers=24):
        self.resources = resources

        def wsgi(environ, start_response):
            # ASGI 服务器已经完成分块解码，告知 Werkzeug 可以按流读取至消息末尾。
            if environ.get("HTTP_TRANSFER_ENCODING", "").lower() == "chunked":
                environ["wsgi.input_terminated"] = True
            return flask_app(environ, start_response)

        self.wsgi = WSGIMiddleware(wsgi, workers=workers, send_queue_size=2)
        self.streams = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "GET" or not scope["path"].endswith("/stream"):
            return await self.wsgi(scope, receive, send)

        scope = {**scope, "nas.stream": None}
        factory = None

        async def handshake(message):
            nonlocal factory
            if message["type"] == "http.response.start" and message["status"] == 200:
                factory = scope["nas.stream"]
                if factory:
                    message["headers"] = [(k, v) for k, v in message["headers"] if k != b"content-length"]
            if not factory or message["type"] == "http.response.start":
                await send(message)

        await self.wsgi(scope, receive, handshake)
        if not factory:
            return
        sender = asyncio.create_task(_pump(factory(self.resources), send))
        listener = asyncio.create_task(_disconnect(receive))
        self.streams.add(sender)
        try:
            await asyncio.wait((sender, listener), return_when=asyncio.FIRST_COMPLETED)
            if sender.cancelled() and not listener.done():
                await send({"type": "http.response.body", "body": b""})
            elif sender.done() and not sender.cancelled():
                sender.result()
        except (OSError, TimeoutError):
            pass
        finally:
            self.streams.discard(sender)
            sender.cancel()
            listener.cancel()
            await asyncio.gather(sender, listener, return_exceptions=True)


class Server(uvicorn.Server):
    def __init__(self, config, stopping):
        super().__init__(config)
        self.stopping = stopping

    async def on_tick(self, counter):
        return self.stopping.is_set() or await super().on_tick(counter)

    async def shutdown(self, sockets=None):
        # 长连接不应阻碍普通请求的优雅退出。
        for stream in tuple(self.config.app.streams):
            stream.cancel()
        await super().shutdown(sockets)


async def serve(resources, app, options, stopping):
    gateway = Gateway(app, resources)
    cert, key = options.get("ssl_context", (None, None))
    config = uvicorn.Config(
        gateway, host=options["host"], port=options["port"],
        ssl_certfile=cert, ssl_keyfile=key, proxy_headers=False,
        access_log=False, ws="none", lifespan="off",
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
        raise RuntimeError("ASGI 服务启动失败") from error
    finally:
        gateway.wsgi.executor.shutdown(wait=False, cancel_futures=True)
