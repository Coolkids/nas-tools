"""主进程持有的应用事件循环。导入模块不启动线程。"""

import asyncio
from collections import defaultdict
import threading
from contextvars import Context
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from app.network_async.client import HttpPool
from app.runtime.background import LIMITS, BackgroundBusy, run_job


class Resources:
    def __init__(self, workers=8):
        self.http = HttpPool()
        self.storage = None
        self.background_slots = {name: asyncio.Semaphore(limit) for name, (limit, _) in LIMITS.items()}
        # 默认执行器最少 5 个线程，给嵌套的识别缓存操作和进程提交预留执行空间。
        self.background_sync_slots = asyncio.Semaphore(4)
        self.diagnostic_slots = asyncio.Semaphore(4)
        self.maintenance_slots = asyncio.Semaphore(2)
        self.scheduled_locks = defaultdict(asyncio.Lock)
        self.subscription_lock = asyncio.Lock()
        self.active_subscription_searches = set()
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
        return await self.blocking(func, *args)

    async def open_storage(self):
        from pathlib import Path
        from config import Config
        from app.storage.clients import StorageClients
        from app.storage.documents import prepare_business_database
        from app.storage.settings import StorageSettings
        from app.storage.ready import record_version
        from app.storage.switch import apply_pending

        cfg = Config()
        directory = Path(cfg.get_config_path())
        config = cfg.get_config()
        if not config.get("mongodb") and ("database" in config or (directory / "db/nastools.db").exists()):
            raise RuntimeError("检测到旧版数据库配置，请先按 docs/database-storage.md 迁移到 MongoDB，"
                               "保留原配置和原库。直接运行 run.py 需配置外部 MongoDB 副本集和 Valkey。")
        settings = StorageSettings.model_validate(config)
        if settings.mongodb.mode == "internal" and not (directory / ".mongodb-password").is_file():
            raise RuntimeError("缺少内置 MongoDB 凭据。直接运行 run.py 请配置 mongodb.mode 为 external "
                               "并指定支持事务的副本集。容器部署请检查启动入口和配置卷。")
        self.storage = StorageClients(settings, directory)
        version = await self.storage.open()
        instance = await prepare_business_database(self.storage.database, directory, config)
        switched = await apply_pending(self.storage, directory)
        if switched:
            old = self.storage
            self.storage, settings, version = switched
            await old.close()
        await self.blocking(record_version, directory, settings.mongodb.mode, version)
        from app.db.maintenance import initialize_maintenance
        self.storage.mode = settings.mongodb.mode
        self.storage.version = version
        self.storage.instance = await initialize_maintenance(self.storage.database, directory, instance)
        from app.storage.bootstrap import private_file
        await self.blocking(private_file, directory / "db" / "cache-generation", self.storage.instance)
        from app.utils.cache_backend import STORE
        STORE.close()
        from app.alerts import alerts, digest, install_hooks
        alerts.start(directory, {name: digest(getattr(settings, name).model_dump(mode="json"))
                                 for name in ("mongodb", "valkey")})
        self.remove_alert_hooks = install_hooks(asyncio.get_running_loop())
        self.storage.metrics.start()
        from app.download_alerts import monitor
        self.download_monitor = asyncio.create_task(monitor(), name="downloader-monitor")

    async def close(self):
        try:
            try:
                if hasattr(self, "download_monitor"):
                    self.download_monitor.cancel()
                    await asyncio.gather(self.download_monitor, return_exceptions=True)
                if self.storage is not None:
                    await self.storage.close()
            finally:
                await self.http.close()
        finally:
            # 此时循环已停止接单，退出阶段不能再创建默认执行器。
            self._pool.shutdown(cancel_futures=True)
            if hasattr(self, "remove_alert_hooks"):
                from app.alerts import alerts
                self.remove_alert_hooks()
                await asyncio.to_thread(alerts.stop)


class Runtime:
    def __init__(self):
        self._lock = threading.RLock()
        self._capacity = threading.BoundedSemaphore(96)
        self._writes = set()
        self._background = {name: set() for name in LIMITS}
        self._draining = False
        self._thread = None
        self._loop = None
        self._tasks = set()

    @property
    def running(self):
        with self._lock:
            return self._loop is not None

    @property
    def database_instance(self):
        with self._lock:
            if self._loop is None:
                raise RuntimeError("业务数据库尚未就绪")
            return self._resources.storage.instance

    @asynccontextmanager
    async def lifespan(self):
        resources = Resources()
        try:
            await resources.open_storage()
            with self._lock:
                self._thread = threading.current_thread()
                self._loop = asyncio.get_running_loop()
                self._resources = resources
                self._draining = False
            try:
                yield resources
            finally:
                await self._drain()
        finally:
            await resources.close()

    async def _execute(self, factory):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            return await factory(self._resources)
        finally:
            self._tasks.discard(task)

    def service(self, factory):
        """已接单业务的内部控制协程不占用外部请求名额，关闭时由循环统一取消。"""
        with self._lock:
            if self._loop is None or threading.current_thread() is self._thread:
                raise RuntimeError("内部服务需要从工作线程提交到已启动的应用循环")
            return Context().run(asyncio.run_coroutine_threadsafe, self._execute(factory), self._loop)

    def submit(self, factory, *, write=False):
        """接收协程工厂，在确认运行时可用后才创建协程。"""
        with self._lock:
            if self._loop is None or self._resources.stopping.is_set():
                raise RuntimeError("异步运行时未启动或正在关闭")
            if threading.current_thread() is self._thread:
                raise RuntimeError("应用循环内请直接 await")
            # 文件任务等待期间也要给交互请求保留接入容量。
            if write and len(self._writes) >= 64:
                raise RuntimeError("文件任务队列已满")
            if not self._capacity.acquire(blocking=False):
                raise RuntimeError("异步任务队列已满")
            try:
                # 不把请求线程的请求上下文带入应用循环。
                future = Context().run(asyncio.run_coroutine_threadsafe, self._execute(factory), self._loop)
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

    async def run_async(self, factory):
        # MCP 与业务服务可以共用应用循环。同一循环直接执行，其他循环才提交。
        if asyncio.get_running_loop() is self._loop:
            if self._resources.stopping.is_set():
                raise RuntimeError("异步运行时正在关闭")
            return await self._execute(factory)
        return await asyncio.wrap_future(self.submit(factory))

    async def _drain(self):
        with self._lock:
            self._draining = True
            jobs = [job for group in self._background.values() for job in group]
        # 后台任务执行期间仍可提交文件操作，写回最终状态后才关闭内部服务。
        await asyncio.gather(*(asyncio.wrap_future(job) for job in jobs), return_exceptions=True)
        with self._lock:
            self._resources.stopping.set()
            writes = tuple(self._writes)
        await asyncio.gather(*(asyncio.wrap_future(job) for job in writes), return_exceptions=True)
        with self._lock:
            self._loop = None
            self._thread = None
        # 跨线程回调先创建任务，再由同一循环执行屏障，避免取消服务器自身的生命周期协程。
        loop = asyncio.get_running_loop()
        barrier = loop.create_future()
        loop.call_soon(loop.call_soon, barrier.set_result, None)
        await barrier
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        from app.db.maintenance import drain_maintenance
        await drain_maintenance()
        from app.utils.cache_backend import STORE
        await asyncio.to_thread(STORE.close)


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
