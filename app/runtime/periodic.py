"""通过应用循环安排续租，阻塞的存储调用在循环外执行。"""

import asyncio
import logging
from concurrent.futures import CancelledError
from threading import Event, Thread

from app.runtime.lifecycle import runtime


class Periodic:
    def __init__(self, interval, callback):
        self.interval = interval
        self.callback = callback
        self._stopped = Event()
        self._loop = None
        self._wake = None
        self._thread = None
        self._future = None
        if runtime.running:
            self._future = runtime.service(self._run)
        else:
            # 独立脚本和识别子进程没有应用循环。
            self._thread = Thread(target=self._offline, daemon=True, name="offline-heartbeat")
            self._thread.start()

    def _tick(self):
        if self._stopped.is_set():
            return False
        try:
            return self.callback() is not False
        except Exception:
            logging.getLogger(__name__).exception("后台心跳执行失败")
            return True

    def _offline(self):
        while not self._stopped.wait(self.interval):
            if not self._tick():
                return

    async def _run(self, resources):
        self._wake = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        while not self._stopped.is_set():
            try:
                await asyncio.wait_for(self._wake.wait(), self.interval)
                return
            except TimeoutError:
                # 识别工作线程可能正等待租约，续期不能排在同一工作池中。
                if not await asyncio.to_thread(self._tick):
                    return

    def stop(self, timeout=1):
        self._stopped.set()
        if self._thread:
            self._thread.join(timeout)
        elif not self._future.done():
            try:
                if self._loop is not None:
                    self._loop.call_soon_threadsafe(self._wake.set)
                self._future.result(timeout)
            except (TimeoutError, CancelledError):
                pass  # 同步后端仍可能在返回途中，最终发布由所有者和栅栏校验。

    def done(self):
        return not self._thread.is_alive() if self._thread else self._future.done()
