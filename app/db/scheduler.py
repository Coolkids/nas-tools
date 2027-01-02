"""从可信配置注册任务，MongoDB 只保存调度快照，不反序列化旧任务。"""

from datetime import datetime, timezone
from enum import Enum
from importlib import import_module

from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_RUNNING, STATE_STOPPED
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.util import undefined
from pymongo import DeleteOne, ReplaceOne

from app.runtime.lifecycle import runtime


ARCHIVES = {
    "main": "archive_scheduler_jobs",
    "rss": "archive_rss_scheduler_jobs",
    "torrent_remover": "archive_torrent_remover_jobs",
    "speed_limiter": "archive_speed_limiter_jobs",
}


def _call(operation):
    return runtime.service(lambda resources: operation(resources.storage.database)).result()


def get_persistent_job_schedules():
    async def read(db):
        rows = db.job_schedules.find({}, {"namespace": 1, "id": 1, "next_run_time": 1, "_id": 0})
        return await rows.sort([("namespace", 1), ("id", 1)]).to_list()

    schedules = _call(read)
    for row in schedules:
        timestamp = row["next_run_time"]
        if timestamp is not None:
            row["next_run_time"] = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    return schedules


def run_persistent_job(reference, args=(), kwargs=None):
    """入口和参数仅来自本进程注册的任务。"""
    module_name, path = reference.split(":", 1)
    module = import_module(module_name)
    if "." in path:
        factory_name, method_name = path.split(".", 1)
        function = getattr(getattr(module, factory_name)(), method_name)
    else:
        function = getattr(module, path)
    return function(*args, **(kwargs or {}))


class ScheduleStore(MemoryJobStore):
    """调度线程只执行内存中的任务，持久化失败时保留待写变更。"""

    def __init__(self, namespace):
        super().__init__()
        self.namespace = namespace
        self.saved = {}
        self.pending = {}

    async def load(self, db):
        rows = db.job_schedules.find({"namespace": self.namespace})
        saved = {row["id"]: row async for row in rows}
        if not await db.schedule_namespaces.find_one({"_id": self.namespace}):
            # 仅首次重建使用归档时间，避免已删除任务再次启用时恢复过期时间。
            archive = db[ARCHIVES[self.namespace]]
            async for row in archive.find({}, {"id": 1, "next_run_time": 1}):
                saved.setdefault(row["id"], row)
        return saved

    def remember(self, job):
        reference, args, kwargs = job.args
        self.pending[job.id] = dict(
            namespace=self.namespace, id=job.id, reference=reference,
            args=[v.value if isinstance(v, Enum) else v for v in args], kwargs=kwargs,
            trigger=str(job.trigger), timezone=str(self._scheduler.timezone),
            next_run_time=job.next_run_time.timestamp() if job.next_run_time else None,
        )

    def add_job(self, job):
        super().add_job(job)
        self.remember(job)

    def update_job(self, job):
        super().update_job(job)
        self.remember(job)

    def remove_job(self, job_id):
        super().remove_job(job_id)
        self.pending[job_id] = None

    def remove_all_jobs(self):
        for job in self.get_all_jobs():
            self.pending[job.id] = None
        super().remove_all_jobs()

    def flush(self, reconcile=False):
        if not self.pending and not reconcile:
            return

        async def save(db):
            ops = []
            for key, row in self.pending.items():
                query = {"_id": {"namespace": self.namespace, "id": key}}
                ops.append(DeleteOne(query) if row is None else ReplaceOne(query, row, upsert=True))
            if ops:
                await db.job_schedules.bulk_write(ops)
            if reconcile:
                await db.schedule_namespaces.update_one({"_id": self.namespace}, {"$set": {"ready": True}}, upsert=True)

        _call(save)
        self.pending.clear()


class PersistentBackgroundScheduler(BackgroundScheduler):
    def __init__(self, namespace, **options):
        defaults = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 300}
        defaults.update(options.pop("job_defaults", {}))
        self.store = ScheduleStore(namespace)
        super().__init__(jobstores={"default": self.store}, job_defaults=defaults, **options)

    def start(self, paused=True):
        self.store.saved = _call(self.store.load)
        super().start(paused=paused)

    def _process_jobs(self):
        if self.state != STATE_RUNNING:
            return None
        delay = super()._process_jobs()
        with self._jobstores_lock:
            try:
                self.store.flush()
            except Exception as error:
                self._logger.warning("保存定时任务失败，将重试：%s", type(error).__name__)
                return min(delay, self.jobstore_retry_interval) if delay is not None else self.jobstore_retry_interval
        return delay

    def add_interval_job(self, reference, *, id, args=(), kwargs=None,
                         next_run_time=undefined, reschedule_on_change=False, **interval):
        trigger = IntervalTrigger(timezone=self.timezone, **interval)
        return self.add_persistent_job(reference, trigger, id=id, args=args, kwargs=kwargs,
                                       next_run_time=next_run_time, reschedule_on_change=reschedule_on_change,
                                       _implicit_start=interval.get("start_date") is None)

    def add_persistent_job(self, reference, trigger, *, id, args=(), kwargs=None,
                           next_run_time=undefined, reschedule_on_change=False, _implicit_start=False):
        if self.state == STATE_STOPPED:
            raise RuntimeError("请先以暂停状态启动调度器")
        arguments = (reference, tuple(args), dict(kwargs or {}))
        with self._jobstores_lock:
            existing = self.get_job(id)
            saved = self.store.saved.get(id)
            if existing:
                # 间隔触发器默认从当前时间起算，周期性同步时忽略自动生成的起点。
                current = existing.trigger.__getstate__()
                desired = trigger.__getstate__()
                if _implicit_start and isinstance(existing.trigger, IntervalTrigger):
                    current.pop("start_date", None)
                    desired.pop("start_date", None)
                changed = type(existing.trigger) is not type(trigger) or current != desired
                if not changed and existing.func is run_persistent_job and existing.args == arguments:
                    return existing
                changes = dict(func=run_persistent_job, args=arguments, kwargs={})
                if changed:
                    changes["trigger"] = trigger
                    if reschedule_on_change and existing.next_run_time is not None:
                        changes["next_run_time"] = trigger.get_next_fire_time(None, datetime.now(self.timezone))
                return self.modify_job(id, **changes)
            if saved:
                previous = saved.get("trigger")
                stamp = saved["next_run_time"]
                next_run_time = datetime.fromtimestamp(stamp, self.timezone) if stamp is not None else None
            else:
                previous = None
            if (reschedule_on_change and saved and next_run_time is not None
                    and (previous != str(trigger) or saved.get("timezone") != str(self.timezone))):
                next_run_time = trigger.get_next_fire_time(None, datetime.now(self.timezone))
            return self.add_job(run_persistent_job, trigger, id=id, name=id, args=arguments,
                                next_run_time=next_run_time)

    def reconcile_jobs(self):
        with self._jobstores_lock:
            for key in self.store.saved:
                if self.get_job(key) is None:
                    self.store.pending[key] = None
            self.store.flush(reconcile=True)
            self.store.saved.clear()
