"""同步识别入口到应用循环的桥接，批量请求共用一次提交。"""

import asyncio

from app.media.recognition.cache_repository import cache_hit_scope, current_cache_hits
from app.media.recognition.runtime import ResourceBusy
from app.runtime.lifecycle import Resources, runtime


def run_batch(operation, *args, **kwargs):
    async def invoke(resources):
        return await operation(resources, *args, **kwargs)

    async def offline():
        resources = Resources()
        try:
            return await invoke(resources)
        finally:
            await resources.close()

    if not runtime.running:
        return asyncio.run(offline())
    try:
        future = runtime.submit(invoke, write=True)
    except RuntimeError as error:
        raise ResourceBusy("识别批次调度不可用") from error
    return future.result()


async def batch_step(resources, slots, operation, *args):
    # 取消时等待已领取的同步工作退出，避免提前释放扫描锁或并发名额。
    async with slots:
        task = asyncio.create_task(resources.database(operation, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise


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
            # 外层取消已由 gather 转发，重复取消会打断正在等待同步操作结束的协程。
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    return results
