"""转移历史和识别词分组共用的 TMDB 海报查询。"""

import asyncio
import json

import httpx

import log
import time
from app.alerts import alerts, digest, network
from app.runtime.lifecycle import runtime
from app.services.reads import read_headers
from config import Config, TMDB_IMAGE_W500_URL


def fill_posters(tasks):
    from app.helper import MetaHelper
    from app.media import Media

    tmdb = Media().tmdb
    if not tmdb or not tmdb.domain:
        return
    headers = read_headers()
    try:
        base = httpx.URL(tmdb.domain)
        api_key = tmdb.api_key
    except Exception as error:
        log.warn(f"【海报】TMDB 配置不可用：{type(error).__name__}")
        return
    proxy = (Config().get_proxies() or {}).get(base.scheme) or None
    # 同页相同条目只请求一次，电影和剧集的数字 ID 可重叠。
    unique = {}
    for _, tmdbid, movie, key in tasks:
        if str(tmdbid).isascii() and str(tmdbid).isdigit():
            unique[key] = (tmdbid, "movie" if movie else "tv")
    if not unique:
        return

    async def load(resources):
        pending = iter(unique.items())
        results = {}

        async def worker():
            for key, (tmdbid, kind) in pending:
                sequence = time.monotonic_ns()
                scope = digest("poster", base, api_key, kind, tmdbid)
                try:
                    url = base.copy_with(path=f"{base.path.rstrip('/')}/{kind}/{tmdbid}").copy_merge_params(
                        {"api_key": api_key, "language": "zh-CN"})
                    response = await resources.http.read_shared(
                        str(url), headers=headers, timeout=10, proxy=proxy, managed=True)
                    data = json.loads(response.body)
                    if str(data.get("id")) == str(tmdbid) and "poster_path" in data:
                        results[key] = {"id": tmdbid, "poster_path": data["poster_path"] or ""}
                        alerts.success("tmdb", scope, sequence)
                    else:
                        network("tmdb", scope, sequence, reason="invalid", target="TMDB 列表海报")
                except Exception as error:
                    network("tmdb", scope, sequence, error, target="TMDB 列表海报",
                            reason="invalid" if isinstance(error, (ValueError, AttributeError)) else None,
                            operation=getattr(error, "alert_request", None))
                    log.warn(f"【海报】{key} 查询失败：{type(error).__name__}")

        async with asyncio.TaskGroup() as group:
            for _ in range(min(5, len(unique))):
                group.create_task(worker())
        return results

    try:
        results = runtime.call(load, timeout=10 * ((len(unique) + 4) // 5) + 1)
    except (TimeoutError, RuntimeError):
        log.warn("【海报】批量查询超时或服务繁忙")
        return
    if results:
        try:
            MetaHelper().update_meta_data(results)
        except Exception as error:
            log.warn(f"【海报】缓存写入失败：{type(error).__name__}")
        for row, _, _, key in tasks:
            poster = results.get(key, {}).get("poster_path")
            if poster:
                row["image"] = TMDB_IMAGE_W500_URL % poster
