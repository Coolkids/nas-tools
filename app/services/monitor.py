"""独立进程只运行 Watchdog，文件转移与数据库操作留在应用进程。"""

import logging
import multiprocessing
import threading

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver


class _Events(FileSystemEventHandler):
    def __init__(self, channel):
        super().__init__()
        self.channel = channel
        self.lock = threading.Lock()

    def send(self, kind, path):
        # 多个目录的分发线程共用管道，不能交叉写入。
        with self.lock:
            self.channel.send((kind, path))

    def on_created(self, event):
        if not event.is_directory:
            self.send("创建", event.src_path)

    def on_moved(self, event):
        if not event.is_directory:
            self.send("移动", event.dest_path)


def _watch(paths, polling, channel):
    handler = _Events(channel)
    observers = []
    try:
        for path in paths:
            observer = (PollingObserver if polling else Observer)(timeout=10)
            try:
                observer.schedule(handler, path=path, recursive=True)
                observer.start()
            except Exception as error:
                observer.stop()
                handler.send("error", (path, type(error).__name__))
            else:
                observers.append(observer)
        handler.send("ready", len(observers))
        # 主进程关闭管道时也要退出，避免留下孤儿进程。
        channel.recv()
    except (EOFError, OSError):
        pass
    finally:
        for observer in observers:
            observer.stop()
        for observer in observers:
            observer.join()
        channel.close()


class DirectoryMonitor:
    def __init__(self, paths, polling, receive):
        self.receive = receive
        self.ready = threading.Event()
        self.stopping = False
        self.active = 0
        ctx = multiprocessing.get_context("spawn")
        self.channel, child = ctx.Pipe()
        self.process = ctx.Process(target=_watch, args=(paths, polling, child),
                                   name="directory-watchdog", daemon=True)
        try:
            self.process.start()
        except BaseException:
            self.channel.close()
            raise
        finally:
            child.close()
        # 管道读取不能占用事件循环或业务线程池。
        self.reader = threading.Thread(target=self._read, name="watchdog-events", daemon=True)
        self.reader.start()
        if not self.ready.wait(30):
            self.stop()
            raise TimeoutError("目录监听进程启动超时")

        if not self.active:
            self.stop()
            raise RuntimeError("没有成功启动的目录监听器")

    def running(self):
        return self.reader.is_alive() and self.process.is_alive()

    def _read(self):
        logger = logging.getLogger(__name__)
        try:
            while True:
                kind, value = self.channel.recv()
                if kind == "ready":
                    self.active = value
                    logger.info("目录监听进程 %s 已启动，监听 %s 个目录", self.process.pid, value)
                    self.ready.set()
                elif kind == "error":
                    logger.error("目录 %s 启动监听失败：%s", *value)
                else:
                    self.receive(kind, value)
        except (EOFError, OSError):
            if not self.stopping:
                logger.error("目录监听进程意外断开")
        finally:
            self.ready.set()

    def stop(self):
        self.stopping = True
        try:
            self.channel.send(None)
        except (EOFError, OSError):
            pass
        self.process.join(5)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join()
        self.reader.join()
        self.channel.close()
        self.process.close()
