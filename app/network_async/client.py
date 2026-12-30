"""无登录态的异步 HTTP 读取，共享连接但不向其他请求转发 Cookie。"""

import asyncio
from contextlib import asynccontextmanager

import httpx


async def _strip_cookies(request):
    request.headers.pop("cookie", None)


class HttpPool:
    def __init__(self, limit=24, per_site=2, backlog=96):
        self._capacity = limit + backlog
        self._global = asyncio.Semaphore(limit)
        self._sites = {}
        self._per_site = per_site
        self._client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
            event_hooks={"request": [_strip_cookies]},
        )

    @asynccontextmanager
    async def _slot(self, site):
        if self._capacity <= 0:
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
        async with asyncio.timeout(timeout), self._slot(site):
            # 仅允许同源跳转，避免向其他服务发送索引器密钥。
            target = httpx.URL(url)
            for _ in range(6):
                async with self._client.stream("GET", target, headers=headers, timeout=timeout) as response:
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
                    return body.decode(response.encoding or "utf-8", errors="replace")
            raise ValueError("重定向次数过多")

    async def close(self):
        await self._client.aclose()
