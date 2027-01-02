"""无登录态的异步 HTTP 读取，共享连接但不向其他请求转发 Cookie。"""

import asyncio
import time
import uuid
from app.alerts import alerts, digest, network
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class ReadResult:
    status: int
    body: bytes
    content_type: str
    encoding: str


async def _strip_cookies(request):
    request.headers.pop("cookie", None)


class HttpPool:
    def __init__(self, limit=24, per_site=2, backlog=96):
        self._capacity = limit + backlog
        self._global = asyncio.Semaphore(limit)
        self._sites = {}
        self._pending = {}
        self._per_site = per_site
        self._client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
            event_hooks={"request": [_strip_cookies]},
        )

    @asynccontextmanager
    async def _slot(self, site):
        if self._capacity <= 0:
            alerts.fail("system", digest("http_queue"), "QUEUE_BUSY", "异步网络请求队列已满")
            raise RuntimeError("异步网络请求队列已满")
        self._capacity -= 1
        # 先等待站点名额，避免单个慢站占满全局连接。
        if site not in self._sites:
            self._sites[site] = [asyncio.Semaphore(self._per_site), 0]
        entry = self._sites[site]
        entry[1] += 1
        try:
            async with entry[0], self._global:
                yield
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self._sites[site]
            self._capacity += 1

    async def get_text(self, url, *, site, headers=None, timeout=30, max_bytes=16 << 20):
        # 索引器从获得请求名额后开始计时，完整读取响应后结束计时。
        async with self._slot(site), asyncio.timeout(timeout):
            result = await self._fetch(url, headers, timeout, max_bytes)
        return result.body.decode(result.encoding, errors="replace")

    async def read_shared(self, url, *, headers, timeout=5, max_bytes=16 << 20, proxy=None, managed=False):
        """只合并同一地址、凭据和请求选项的在途读取，完成后不缓存。"""
        target = httpx.URL(url)
        site = (target.scheme, target.host, target.port)
        key = (url, tuple(sorted(headers.items())), timeout, max_bytes, proxy, managed)
        task = self._pending.get(key)
        if task is None:
            task = asyncio.create_task(self._read(url, site, headers, timeout, max_bytes, proxy, managed))
            self._pending[key] = task

            def done(future):
                self._pending.pop(key, None)
                # 最后一个等待者也可能已取消，仍需回收请求异常。
                if not future.cancelled():
                    future.exception()

            task.add_done_callback(done)
        return await asyncio.shield(task)

    @asynccontextmanager
    async def _transport(self, proxy):
        if not proxy:
            yield self._client
            return
        # 代理配置可热更新，临时会话不在请求结束后保留代理凭据。
        async with httpx.AsyncClient(proxy=proxy, event_hooks={"request": [_strip_cookies]}) as client:
            yield client

    async def _read(self, url, site, headers, timeout, max_bytes, proxy=None, managed=False):
        sent = False
        started = time.monotonic_ns()
        try:
            async with asyncio.timeout(timeout), self._slot(site):
                sent = True
                result = await self._fetch(url, headers, timeout, max_bytes, proxy)
        except Exception as error:
            error.alert_request = uuid.uuid4().hex
            if not sent:
                error.alert_local = True
                if isinstance(error, TimeoutError):
                    alerts.fail("system", digest("http_wait"), "QUEUE_TIMEOUT", "网络请求排队超时")
            elif not managed and getattr(getattr(error, "response", None), "status_code", None) not in (304, 404):
                network("integration", digest(site, headers, url), started, error, needed=0,
                        reason="invalid" if isinstance(error, ValueError) else None)
            raise
        return result

    async def _fetch(self, url, headers, timeout, max_bytes, proxy=None):
        async with self._transport(proxy) as client:
            # 仅允许同源跳转，避免向其他服务发送索引器密钥。
            target = httpx.URL(url)
            for _ in range(6):
                async with client.stream("GET", target, headers=headers, timeout=timeout) as response:
                    if response.has_redirect_location:
                        dest = target.join(response.headers["location"])
                        if (dest.scheme, dest.netloc) != (target.scheme, target.netloc):
                            raise ValueError("拒绝跨源重定向")
                        target = dest
                        continue
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > max_bytes:
                            raise ValueError("响应超过大小限制")
                        body.extend(chunk)
                    return ReadResult(response.status_code, bytes(body), response.headers.get("content-type", ""),
                                      response.encoding or "utf-8")
            raise ValueError("重定向次数过多")

    async def close(self):
        await self._client.aclose()
