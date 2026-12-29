"""向已登录页面推送下载进度。"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from flask import Blueprint, Response, request, stream_with_context

import log
from app.db import close_db
from app.downloader import Downloader
from web.action import WebAction
from web.browser_security import session_route

routes = Blueprint("download_stream", __name__)
_lock = Lock()
_tasks = None
_expires = 0
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="download-info")


def describe_tasks(names):
    """在后台补充标题和海报，识别失败时保留原始任务信息。"""
    items = [{"name": name} for name in names]
    try:
        WebAction.describe_downloads(items)
    except Exception as error:
        log.error(f"识别下载任务失败：{error}")
    finally:
        close_db()
    return {item["name"]: item for item in items}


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


@routes.route("/stream")
@session_route()
def stream():
    summary = request.args.get("summary") == "1"

    @stream_with_context
    def generate():
        previous = None
        heartbeat = time.monotonic()
        metadata = {}
        pending = None
        while True:
            try:
                tasks = current_tasks()
                if tasks is None:
                    payload = {"code": -1}
                elif summary:
                    payload = {"code": 0, "total": len(tasks), "result": tasks[:3]}
                else:
                    # 只识别新增或改名的任务，进度变化时复用标题和海报。
                    names = {task["name"] for task in tasks}
                    if pending is not None and pending.done():
                        metadata.update(pending.result())
                        pending = None
                    metadata = {name: info for name, info in metadata.items() if name in names}
                    # 每个连接只保留一批后台识别任务，首帧和进度推送均不等待识别。
                    missing = names - metadata.keys()
                    if missing and pending is None:
                        pending = _workers.submit(describe_tasks, missing)
                    payload = {"code": 0, "result": [
                        {**task, **metadata.get(task["name"], {})} for task in tasks
                    ]}
                snapshot = json.dumps(payload, ensure_ascii=False)
            except Exception as error:
                log.error(f"生成下载进度失败：{error}")
                snapshot = '{"code":-1}'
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
