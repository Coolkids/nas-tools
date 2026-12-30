"""Torznab 搜索编排。网络在应用循环中执行，缓存、解析和过滤留在工作线程。"""

import asyncio
import datetime

import log
from app.utils import TorznabCache


async def _search_one(resources, client, indexer, keyword, filters, media, ua):
    started = datetime.datetime.now()
    url = await resources.blocking(client.search_url, indexer, keyword, filters)
    if not url:
        return []
    cache_key = f"torznab:metadata:v1:{url}"
    results = await resources.database(TorznabCache.get, cache_key)
    if results is None:
        xml = await resources.http.get_text(
            url, site=indexer.domain,
            headers={"User-Agent": ua, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
        if not xml:
            return []
        results = await resources.database(client.parse_and_cache, cache_key, xml)
    return await resources.database(client.finish_search, results, 100 - int(indexer.pri),
                                    indexer, filters, media, started)


async def search_sites(resources, client, indexers, concurrency, keyword, filters, media, progress, ua):
    pending = iter(indexers)
    results = []
    completed = 0

    async def worker():
        nonlocal completed
        # 领取站点和汇总结果都在同一循环完成，不跨等待点共享迭代操作。
        for indexer in pending:
            try:
                items = await _search_one(resources, client, indexer, keyword, filters, media, ua)
                if items:
                    results.extend(items)
            except Exception as exc:
                # 异常消息可能包含带密钥的完整 URL。
                await resources.blocking(log.error, f"【Indexer】{indexer.name} 检索失败：{type(exc).__name__}")
            completed += 1
            progress.update(ptype="search", value=round(100 * completed / len(indexers)))

    async with asyncio.TaskGroup() as group:
        for _ in range(min(concurrency, len(indexers))):
            group.create_task(worker())
    return results
