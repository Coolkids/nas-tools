"""Torznab 搜索编排。网络在应用循环中执行，缓存、解析和过滤留在工作线程。"""

import asyncio
import datetime
from enum import Enum
from threading import Event

import httpx

import log
from app.utils import TorznabCache


class SearchMode(Enum):
    """每个站点从发出请求到读完响应的时限，单位为秒。"""

    DEFAULT = 120
    WEB = 30 * 60


class IndexerResponseTimeout(TimeoutError):
    pass


async def _search_one(resources, client, indexer, keyword, filters, media, ua, mode, stopped):
    started = datetime.datetime.now()
    url = await resources.blocking(client.search_url, indexer, keyword, filters)
    if not url:
        return []
    cache_key = f"torznab:metadata:v1:{url}"
    results = await resources.storage.read_cache(TorznabCache, cache_key)
    if results is None:
        try:
            xml = await resources.http.get_text(
                url, site=indexer.domain, timeout=mode.value,
                headers={"User-Agent": ua, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
            )
        except (TimeoutError, httpx.TimeoutException):
            stopped.set()
            raise IndexerResponseTimeout(
                f"{indexer.name} 响应超时（上限 {mode.value} 秒），放弃本次检索结果"
            ) from None
        if not xml:
            return []
        results = await resources.blocking(client.parse_results, xml, stopped)
        if stopped.is_set():
            return []
        await resources.storage.write_cache(TorznabCache, cache_key, results)
    return await resources.database(client.finish_search, results, 100 - int(indexer.pri),
                                    indexer, filters, media, started, stopped)


async def search_sites(resources, client, indexers, concurrency, keyword, filters, media, progress, ua,
                       *, mode=SearchMode.DEFAULT):
    stopped = Event()
    pending = iter(indexers)
    results = []
    completed = 0

    async def worker():
        nonlocal completed
        # 领取站点和汇总结果都在同一循环完成，不跨等待点共享迭代操作。
        for indexer in pending:
            if stopped.is_set():
                return
            try:
                items = await _search_one(resources, client, indexer, keyword, filters, media, ua, mode, stopped)
                if items:
                    results.extend(items)
            except (IndexerResponseTimeout, asyncio.CancelledError):
                # 取消网络等待，并让已经进入同步解析的线程在条目之间退出。
                stopped.set()
                raise
            except Exception as exc:
                # 异常消息可能包含带密钥的完整 URL。
                await resources.blocking(log.error, f"【Indexer】{indexer.name} 检索失败：{type(exc).__name__}")
            completed += 1
            progress.update(ptype="search", value=round(100 * completed / len(indexers)))

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, len(indexers))):
                group.create_task(worker())
    except* IndexerResponseTimeout as failures:
        for error in failures.exceptions:
            log.warn(f"【Indexer】{error}")
        # 不能当作空结果，否则会触发备用标题检索或继续处理部分匹配。
        raise failures.exceptions[0] from None
    return results
