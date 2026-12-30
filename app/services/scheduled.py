"""保留 APScheduler 持久化入口，只在执行时选择原生协程。"""

import asyncio
from concurrent.futures import wait as wait_futures
from copy import copy
from functools import partial

from apscheduler.executors.base import run_coroutine_job
from apscheduler.executors.pool import ThreadPoolExecutor

from app.runtime.lifecycle import runtime


async def _rss(resources, worker, taskid):
    from app.rsschecker import RssChecker

    checker = await worker(RssChecker)
    await checker.check_task_async(resources, worker, taskid)


async def _transfer(resources, worker):
    from app.downloader import Downloader
    from app.services.transfers import scheduled_async

    await scheduled_async(resources, lambda: Downloader()._transfer_files())


async def _subscriptions(resources, worker, state="D"):
    from app.subscribe import Subscribe

    service = await worker(Subscribe)
    await service.search_async(resources, state)


async def _hot_refresh(resources, worker):
    from app.media.recognition.refresh_worker import run_hot_refresh_async

    return await run_hot_refresh_async(resources)


_HANDLERS = {
    "app.media.recognition.refresh_worker:run_hot_refresh": _hot_refresh,
    "app.subscribe:Subscribe.subscribe_search": _subscriptions,
    "app.subscribe:Subscribe.subscribe_search_all": partial(_subscriptions, state="R"),
    "app.rsschecker:RssChecker.check_task_rss": _rss,
    "app.downloader:Downloader.transfer": _transfer,
}


class HybridExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers):
        super().__init__(max_workers)
        self._slots = asyncio.Semaphore(max_workers)
        self._pending = set()

    async def _worker(self, func, *args):
        def invoke():
            from app.db import close_db
            try:
                return func(*args)
            finally:
                close_db()

        # RSS 后处理还可能同步调用搜索，不能与搜索解析共用一个线程池。
        return await asyncio.get_running_loop().run_in_executor(self._pool, invoke)

    async def _execute(self, resources, job, run_times, handler):
        try:
            async with self._slots:
                # 只改执行副本，持久化引用、下次触发时间和执行器别名保持原样。
                invocation = copy(job)
                invocation.func = partial(handler, resources, self._worker)
                _, invocation.args, invocation.kwargs = job.args
                events = await run_coroutine_job(invocation, job._jobstore_alias, run_times, self._logger.name)
        except BaseException as error:
            await asyncio.to_thread(self._run_job_error, job.id, error, error.__traceback__)
        else:
            await asyncio.to_thread(self._run_job_success, job.id, events)

    def _do_submit_job(self, job, run_times):
        from app.db.scheduler import run_persistent_job
        handler = _HANDLERS.get(job.args[0]) if job.func is run_persistent_job and job.args else None
        if handler is None:
            return super()._do_submit_job(job, run_times)
        future = runtime.submit(
            lambda resources: self._execute(resources, job, run_times, handler), write=True)
        self._pending.add(future)
        future.add_done_callback(self._finished)

    def _finished(self, future):
        with self._lock:
            self._pending.discard(future)

    def shutdown(self, wait=True):
        with self._lock:
            pending = tuple(self._pending)
        if wait:
            wait_futures(pending)
        super().shutdown(wait)
