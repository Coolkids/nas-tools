"""向已登录页面推送下载进度。"""

import json
import time
from threading import Lock

from flask import Blueprint, request

import log
from app.downloader import Downloader
from app.downloader.task_metadata import download_snapshot
from app.services.streams import SnapshotFeed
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

    return stream_response(lambda resources: _feed.async_stream(resources, summary))
