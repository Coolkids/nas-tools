"""同步识别入口到应用循环的桥接，批量请求共用一次提交。"""

import asyncio

from app.media.recognition.cache_repository import cache_hit_scope, current_cache_hits
from app.media.recognition.runtime import ResourceBusy
from app.runtime.lifecycle import runtime


def run_tmdb(operation, *args, **kwargs):
    # 离线识别也走同一套协程，不启动应用服务。
    if not runtime.running:
        return asyncio.run(operation(*args, **kwargs))

    hits = current_cache_hits()

    async def invoke(_):
        # 不传播请求和 ORM 上下文，只保留同一次识别的命中统计。
        with cache_hit_scope(hits):
            return await operation(*args, **kwargs)

    try:
        future = runtime.submit(invoke)
    except RuntimeError as error:
        raise ResourceBusy("TMDB 调度不可用") from error
    return future.result()


async def bounded_map(items, limit, operation):
    """按输入顺序返回结果，固定数量的协程按需领取任务。"""
    pending = iter(enumerate(items))
    results = [None] * len(items)

    async def worker():
        for index, item in pending:
            results[index] = await operation(item)

    workers = [asyncio.create_task(worker()) for _ in range(min(len(items), max(1, limit)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        # 保留原始预算或取消异常，等待同批任务清理租约和进程请求。
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    return results
