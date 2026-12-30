"""向已登录页面推送下载进度。"""

import json
import time
from threading import Lock

from flask import Blueprint, Response, request, stream_with_context

import log
from app.db import close_db
from app.downloader import Downloader
from app.downloader.task_metadata import download_snapshot
from app.runtime.lifecycle import runtime
from app.services.streams import FeedUnavailable, SnapshotFeed
from config import Config
from web.asgi import stream_response
from web.browser_security import BrowserAPIError, session_route

routes = Blueprint("download_stream", __name__)
_lock = Lock()
_tasks = None
_expires = 0


@routes.errorhandler(BrowserAPIError)
def browser_error(error):
    return {"code": error.code, "message": error.message}, error.status


def current_tasks():
    """同一进程内的订阅者共用下载器快照，没有订阅者时停止读取。"""
    global _tasks, _expires
    with _lock:
        if time.monotonic() >= _expires:
            try:
                _tasks = Downloader().get_downloading_progress()
            except Exception as error:
                log.error(f"读取下载进度失败：{error}")
                _tasks = None
            _expires = time.monotonic() + 2
        return _tasks


def _snapshot(tasks, summary):
    try:
        return json.dumps(download_snapshot(tasks, summary=summary), ensure_ascii=False)
    except Exception as error:
        log.error(f"生成下载进度失败：{error}")
        return '{"code":-1}'


def _collect(views):
    tasks = current_tasks()
    return {summary: _snapshot(tasks, summary) for summary in views}


_feed = SnapshotFeed(_collect, interval=2)


@routes.route("/stream")
@session_route()
def stream():
    summary = request.args.get("summary") == "1"

    enabled = Config().get_config("pt").get("async_downloads", True)
    feed = _feed if enabled else SnapshotFeed(_collect, interval=2)
    response = stream_response(lambda resources: feed.async_stream(resources, summary))
    if response is not None:
        return response

    @stream_with_context
    def generate():
        if runtime.running and enabled:
            try:
                yield from _feed.stream(summary)
                return
            except FeedUnavailable:
                # 运行时切换或满载时，本次连接沿用同步推送。
                pass
        previous = None
        heartbeat = time.monotonic()
        while True:
            try:
                snapshot = _snapshot(current_tasks(), summary)
            finally:
                close_db()
            if snapshot != previous:
                yield f"data: {snapshot}\n\n"
                previous = snapshot
                heartbeat = time.monotonic()
            elif time.monotonic() - heartbeat >= 15:
                yield ": heartbeat\n\n"
                heartbeat = time.monotonic()
            time.sleep(2)

    return Response(generate(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no", "Vary": "Cookie"
    })
