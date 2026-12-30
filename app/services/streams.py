"""同一应用循环内共享采集，每个 SSE 连接只保留最新快照。"""

import asyncio
import logging


class SnapshotFeed:
    def __init__(self, collect, interval):
        self._collect = collect
        self._interval = interval
        self._subscribers = {}
        self._latest = {}
        self._producer = None
        self._wake = None

    def notify(self):
        """写入线程只发送唤醒信号，订阅状态由应用循环维护。"""
        wake = self._wake
        if wake:
            loop, event = wake
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

    @staticmethod
    def _replace(mailbox, value):
        if mailbox.full():
            mailbox.get_nowait()
        mailbox.put_nowait(value)

    async def _produce(self, resources, event):
        try:
            while self._subscribers:
                event.clear()
                try:
                    values = await resources.database(self._collect, tuple(self._subscribers))
                except Exception:
                    logging.getLogger(__name__).exception("采集进度快照失败")
                    values = {}
                for key, value in values.items():
                    if key not in self._subscribers or self._latest.get(key) == value:
                        continue
                    self._latest[key] = value
                    for mailbox in self._subscribers[key]:
                        self._replace(mailbox, value)
                try:
                    await asyncio.wait_for(event.wait(), self._interval)
                except TimeoutError:
                    pass
        finally:
            for subscribers in self._subscribers.values():
                for mailbox in subscribers:
                    self._replace(mailbox, None)
            self._subscribers.clear()
            self._latest.clear()
            self._producer = self._wake = None

    async def async_stream(self, resources, key, prefix="data: ", heartbeat=15):
        mailbox = asyncio.Queue(maxsize=1)
        subscribers = self._subscribers.setdefault(key, set())
        subscribers.add(mailbox)
        if self._producer is None:
            event = asyncio.Event()
            self._wake = (asyncio.get_running_loop(), event)
            self._producer = asyncio.create_task(self._produce(resources, event))
        elif key in self._latest:
            mailbox.put_nowait(self._latest[key])
        elif len(subscribers) == 1:
            self._wake[1].set()
        try:
            previous = None
            while True:
                try:
                    snapshot = await asyncio.wait_for(mailbox.get(), heartbeat)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if snapshot is None:
                    return
                if snapshot != previous:
                    previous = snapshot
                    yield f"{prefix}{snapshot}\n\n"
        finally:
            subscribers.remove(mailbox)
            if not subscribers and self._subscribers.get(key) is subscribers:
                del self._subscribers[key]
                self._latest.pop(key, None)
                if not self._subscribers:
                    self._wake[1].set()
