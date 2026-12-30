"""多订阅者共用一次采集，同步和异步 SSE 都只保留每个连接的最新快照。"""

import asyncio
import logging
import time
from contextlib import contextmanager
from queue import Empty, Queue
from threading import Lock

from app.runtime.lifecycle import runtime


class FeedUnavailable(RuntimeError):
    pass


class SnapshotFeed:
    def __init__(self, collect, interval):
        self._collect = collect
        self._interval = interval
        self._lock = Lock()
        self._subscribers = {}
        self._latest = {}
        self._running = False
        self._producer = None
        self._wake = None

    def notify(self):
        """写入线程只发送唤醒信号，实际读取和分发由应用循环完成。"""
        with self._lock:
            if self._wake:
                loop, event = self._wake
                loop.call_soon_threadsafe(event.set)

    @staticmethod
    def _replace(mailbox, value):
        try:
            mailbox.get_nowait()
        except (Empty, asyncio.QueueEmpty):
            pass
        mailbox.put_nowait(value)

    async def _produce(self, resources):
        event = asyncio.Event()
        try:
            with self._lock:
                self._wake = (asyncio.get_running_loop(), event)
            while True:
                event.clear()
                with self._lock:
                    keys = tuple(self._subscribers)
                    if not keys:
                        self._running = False
                        self._wake = None
                        return
                try:
                    values = await resources.database(self._collect, keys)
                except Exception:
                    logging.getLogger(__name__).exception("采集进度快照失败")
                    values = {}
                with self._lock:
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
            with self._lock:
                if self._wake and self._wake[1] is event:
                    for subscribers in self._subscribers.values():
                        for mailbox in subscribers:
                            self._replace(mailbox, None)
                    self._subscribers.clear()
                    self._latest.clear()
                    self._running = False
                    self._wake = None

    @contextmanager
    def _subscribe(self, key, mailbox, resources=None):
        with self._lock:
            if not self._running:
                try:
                    if resources is None:
                        runtime.submit(self._produce)
                    else:
                        # ASGI 服务与采集器运行在同一应用循环，保留生产任务引用。
                        self._producer = asyncio.create_task(self._produce(resources))
                except RuntimeError as error:
                    raise FeedUnavailable(str(error)) from error
                self._running = True
            self._subscribers.setdefault(key, set()).add(mailbox)
            if key in self._latest:
                mailbox.put_nowait(self._latest[key])
            elif self._wake:
                self._wake[0].call_soon_threadsafe(self._wake[1].set)
        try:
            yield mailbox
        finally:
            with self._lock:
                subscribers = self._subscribers.get(key)
                if subscribers and mailbox in subscribers:
                    subscribers.remove(mailbox)
                    if not subscribers:
                        del self._subscribers[key]
                        self._latest.pop(key, None)
                    if not self._subscribers and self._wake:
                        self._wake[0].call_soon_threadsafe(self._wake[1].set)

    def stream(self, key, prefix="data: ", heartbeat=15):
        with self._subscribe(key, Queue(maxsize=1)) as mailbox:
            previous = None
            deadline = time.monotonic() + heartbeat
            while True:
                try:
                    snapshot = mailbox.get(timeout=max(0, deadline - time.monotonic()))
                except Empty:
                    yield ": heartbeat\n\n"
                else:
                    if snapshot is None:
                        return
                    if snapshot == previous:
                        continue
                    previous = snapshot
                    yield f"{prefix}{snapshot}\n\n"
                deadline = time.monotonic() + heartbeat

    async def async_stream(self, resources, key, prefix="data: ", heartbeat=15):
        with self._subscribe(key, asyncio.Queue(maxsize=1), resources) as mailbox:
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
