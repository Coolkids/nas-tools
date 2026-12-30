"""主进程持有的应用事件循环。导入模块不启动线程。"""

import asyncio
from collections import defaultdict
import threading
from contextvars import Context
from concurrent.futures import Future, ThreadPoolExecutor, wait

from app.network_async.client import HttpPool
from app.runtime.background import LIMITS, BackgroundBusy, run_job


class Resources:
    def __init__(self, workers=8):
        self.http = HttpPool()
        self.background_slots = {name: asyncio.Semaphore(limit) for name, (limit, _) in LIMITS.items()}
        # 默认执行器最少 5 个线程，给嵌套的识别缓存操作和进程提交预留执行空间。
        self.background_sync_slots = asyncio.Semaphore(4)
        self.diagnostic_slots = asyncio.Semaphore(4)
        self.maintenance_slots = asyncio.Semaphore(2)
        self.scheduled_locks = defaultdict(asyncio.Lock)
        self.douban_lock = asyncio.Lock()
        self.subscription_lock = asyncio.Lock()
        self.subscription_slots = {True: asyncio.Semaphore(2), False: asyncio.Semaphore(5)}
        # 批量识别与热刷新共用工作池，给其他数据库操作保留名额。
        self.recognition_slots = asyncio.Semaphore(4)
        self.refresh_slots = asyncio.Semaphore(2)
        self.file_slots = asyncio.Semaphore(2)
        self.stopping = threading.Event()
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="async-worker")
        self._slots = asyncio.Semaphore(workers)

    async def blocking(self, func, *args):
        """调用方取消后仍等到工作线程真正结束才归还名额。"""
        await self._slots.acquire()
        try:
            future = asyncio.get_running_loop().run_in_executor(self._pool, func, *args)
        except BaseException:
            self._slots.release()
            raise

        def finished(result):
            self._slots.release()
            if not result.cancelled():
                result.exception()

        future.add_done_callback(finished)
        return await asyncio.shield(future)

    async def database(self, func, *args):
        def execute():
            from app.db import close_db
            try:
                return func(*args)
            finally:
                close_db()

        return await self.blocking(execute)

    async def close(self):
        try:
            await self.http.close()
        finally:
            # 此时循环已停止接单，退出阶段不能再创建默认执行器。
            self._pool.shutdown(cancel_futures=True)


class Runtime:
    def __init__(self):
        self._lock = threading.RLock()
        self._capacity = threading.BoundedSemaphore(96)
        self._writes = set()
        self._background = {name: set() for name in LIMITS}
        self._draining = False
        self._thread = None
        self._loop = None
        self._stop = None

    @property
    def running(self):
        with self._lock:
            return self._loop is not None

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                if self._loop is None:
                    raise RuntimeError("异步运行时正在关闭")
                return
            self._draining = False
            ready = Future()
            self._thread = threading.Thread(target=self._run, args=(ready,), name="app-async", daemon=True)
            self._thread.start()
            self._loop, self._stop, self._resources = ready.result()

    def _run(self, ready):
        try:
            asyncio.run(self._serve(ready))
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    async def _serve(self, ready):
        stop = asyncio.Event()
        resources = Resources()
        ready.set_result((asyncio.get_running_loop(), stop, resources))
        try:
            await stop.wait()
        finally:
            # 此循环为应用专用，先收回在途请求再关闭连接池。
            pending = asyncio.all_tasks() - {asyncio.current_task()}
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await resources.close()

    def service(self, factory):
        """已接单业务的内部控制协程不占用外部请求名额，关闭时由循环统一取消。"""
        with self._lock:
            if self._loop is None or threading.current_thread() is self._thread:
                raise RuntimeError("内部服务需要从工作线程提交到已启动的应用循环")
            return Context().run(asyncio.run_coroutine_threadsafe, factory(self._resources), self._loop)

    def submit(self, factory, *, write=False):
        """接收协程工厂，在确认运行时可用后才创建协程。"""
        with self._lock:
            if self._loop is None:
                raise RuntimeError("异步运行时未启动")
            if threading.current_thread() is self._thread:
                raise RuntimeError("应用循环内请直接 await")
            # 文件任务等待期间也要给交互请求保留接入容量。
            if write and len(self._writes) >= 64:
                raise RuntimeError("文件任务队列已满")
            if not self._capacity.acquire(blocking=False):
                raise RuntimeError("异步任务队列已满")
            try:
                # 不把请求线程的 Flask 上下文带入应用循环。
                future = Context().run(asyncio.run_coroutine_threadsafe, factory(self._resources), self._loop)
            except BaseException:
                self._capacity.release()
                raise
            future.add_done_callback(lambda _: self._capacity.release())
            if write:
                self._writes.add(future)
                future.add_done_callback(self._write_done)
            return future

    def dispatch(self, group, factory):
        """同步入口只接单，整项任务共用一个名额，拒绝时不会启动任何分支。"""
        with self._lock:
            jobs = self._background[group]
            if self._draining or len(jobs) >= LIMITS[group][1]:
                raise BackgroundBusy("后台任务繁忙，请稍后重试")
            try:
                future = self.submit(lambda resources: run_job(resources, group, factory), write=True)
            except RuntimeError as error:
                raise BackgroundBusy("后台服务暂不可用") from error
            jobs.add(future)

            def finished(done):
                with self._lock:
                    jobs.discard(done)

            future.add_done_callback(finished)
            return future

    def _write_done(self, future):
        with self._lock:
            self._writes.discard(future)

    def call(self, factory, *, timeout):
        future = self.submit(factory)
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise

    async def from_other_loop(self, factory):
        return await asyncio.wrap_future(self.submit(factory))

    def stop(self):
        with self._lock:
            thread = self._thread
            if thread is threading.current_thread():
                raise RuntimeError("不能在应用循环内等待自身退出")
            self._draining = True
            jobs = [job for group in self._background.values() for job in group]
        # 已接单的消息可能继续调用站点搜索或文件转移，先让这些任务完成。
        wait(jobs)
        with self._lock:
            loop = self._loop
            if loop is not None:
                self._loop = None
                self._resources.stopping.set()
                writes = tuple(self._writes)
        if loop is not None:
            # 禁止新提交后，先等真实文件操作写回最终状态，再关闭应用循环。
            wait(writes)
            loop.call_soon_threadsafe(self._stop.set)
        if thread:
            thread.join()


runtime = Runtime()


class BackgroundLane:
    """将同步任务提交给应用循环。独立使用模块时按需提供离线执行器。"""

    def __init__(self, group):
        self.group = group
        self._lock = threading.Lock()
        self._offline = None

    def submit(self, func, *args):
        if runtime.running:
            return runtime.dispatch(self.group, lambda resources: resources.database(func, *args))
        with self._lock:
            if self._offline is None:
                self._offline = ThreadPoolExecutor(LIMITS[self.group][0], thread_name_prefix=self.group)
            return self._offline.submit(func, *args)
