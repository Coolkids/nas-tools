"""文件整理任务的会话接口。"""

import json
import os
import time

from flask import Blueprint, Response, request, stream_with_context
from flask_login import current_user

from app import transfer_tasks
from web.action import WebAction
from web.browser_security import BrowserAPIError, session_route

routes = Blueprint("transfer_tasks", __name__)
FIELDS = {"inpath", "outpath", "syncmod", "type", "tmdb", "season", "min_filesize",
          "episode_format", "episode_details", "episode_offset", "client_request_id"}


@routes.errorhandler(BrowserAPIError)
def browser_error(error):
    return {"code": error.code, "message": error.message}, error.status


@routes.route("", methods=["POST"])
@session_route()
def submit():
    params = request.get_json(silent=True)
    if not isinstance(params, dict) or set(params) - FIELDS or any(
            not isinstance(value, str) for value in params.values()):
        return {"message": "整理参数无效"}, 400
    nonce = params.pop("client_request_id", "")
    if not nonce or len(nonce) > 80:
        return {"message": "缺少有效请求编号"}, 400
    for field in ("inpath", "outpath"):
        if field == "outpath" and not params.get(field):
            continue
        path = params.get(field, "")
        if not os.path.isabs(path) or "\x00" in path:
            return {"message": "整理路径无效"}, 400
        try:
            params[field] = transfer_tasks.canonical(path)
        except OSError:
            return {"message": "无法解析整理路径"}, 400
    if not os.path.exists(params["inpath"]):
        return {"message": "来源路径不存在"}, 400
    try:
        task = transfer_tasks.submit(str(current_user.get_id()), nonce, params,
                                     lambda payload: WebAction().action("rename_udf", payload))
    except (transfer_tasks.PathConflict, OSError) as error:
        return {"code": "PATH_CONFLICT", "message": str(error)}, 409
    return {"task_id": task}, 202


@routes.route("/stream")
@session_route()
def stream():
    actor = str(current_user.get_id())

    @stream_with_context
    def generate():
        previous = None
        heartbeat = time.monotonic()
        while True:
            snapshot = json.dumps(list(transfer_tasks.tasks(actor)), ensure_ascii=False)
            if snapshot != previous:
                yield f"event: snapshot\ndata: {snapshot}\n\n"
                previous = snapshot
            if time.monotonic() - heartbeat >= 15:
                yield ": heartbeat\n\n"
                heartbeat = time.monotonic()
            time.sleep(0.5)

    return Response(generate(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no", "Vary": "Cookie"
    })
