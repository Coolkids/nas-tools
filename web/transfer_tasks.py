"""文件整理任务的会话接口。"""

import json
import os
import re
import time

from flask import Blueprint, Response, request, stream_with_context
from flask_login import current_user

from app import transfer_tasks
from app.services import transfers
from app.services.streams import FeedUnavailable, SnapshotFeed
from app.conf import ModuleConf
from web.action import WebAction
from web.asgi import stream_response
from web.browser_security import BrowserAPIError, session_route

routes = Blueprint("transfer_tasks", __name__)
FIELD_LABELS = {
    "inpath": "来源路径", "outpath": "目标目录", "syncmod": "转移方式", "type": "媒体类型",
    "tmdb": "TMDB ID", "season": "季数", "min_filesize": "最小文件大小",
    "episode_format": "集数定位格式", "episode_details": "起始集和终止集",
    "episode_offset": "集数偏移", "client_request_id": "请求编号",
}
INTEGER_FIELDS = {"tmdb", "season", "min_filesize", "episode_details", "episode_offset"}


def invalid(field, reason):
    return BrowserAPIError("INVALID_TRANSFER_PARAMETER", f"{FIELD_LABELS.get(field, field)}{reason}",
                           400, details={"field": field})


def validate_params(value):
    if not isinstance(value, dict):
        raise BrowserAPIError("INVALID_TRANSFER_PARAMETER", "请求正文必须为 JSON 对象", 400)
    params = {}
    for field, item in value.items():
        if field not in FIELD_LABELS:
            raise invalid(field, "不是支持的整理字段")
        if type(item) is int and field in INTEGER_FIELDS:
            item = str(item)
        if not isinstance(item, str):
            raise invalid(field, "必须是文本" if field not in INTEGER_FIELDS else "必须是文本或整数")
        params[field] = item if field in {"inpath", "outpath"} else item.strip()

    nonce = params.pop("client_request_id", "")
    if not nonce or len(nonce) > 80:
        raise invalid("client_request_id", "不能为空且长度不能超过 80 个字符")
    if params.get("syncmod") not in ModuleConf.RMT_MODES:
        raise invalid("syncmod", "缺失或不受支持")
    if params.get("type") not in {"MOV", "TV", "ANIME", "电影", "电视剧", "动漫"}:
        raise invalid("type", "必须为电影、电视剧或动漫")
    for field, pattern, description in (
        ("tmdb", r"[0-9]{1,19}", "必须为正整数"),
        ("season", r"[0-9]{1,5}", "必须为非负整数"),
        ("min_filesize", r"[0-9]{1,12}", "必须为非负整数，单位为 MB"),
        ("episode_details", r"[0-9]{1,5}([,-][0-9]{1,5})?", "必须为单集号或集数范围，例如 1-12"),
        ("episode_offset", r"-?[0-9]{1,5}", "必须为整数，例如 -2"),
    ):
        item = params.get(field)
        if item and (not re.fullmatch(pattern, item) or (field == "tmdb" and int(item) == 0)):
            raise invalid(field, description)
    if (params.get("episode_details") or params.get("episode_offset")) and "{ep}" not in params.get("episode_format", ""):
        raise invalid("episode_format", "必须包含 {ep} 才能设置集数范围或偏移")

    for field in ("inpath", "outpath"):
        path = params.get(field, "")
        if field == "outpath" and not path:
            continue
        if not os.path.isabs(path) or "\x00" in path:
            raise invalid(field, "必须为有效的绝对路径")
        try:
            params[field] = transfer_tasks.canonical(path)
            os.stat(params[field])
        except FileNotFoundError:
            raise invalid(field, "不存在") from None
        except PermissionError:
            raise invalid(field, "无访问权限") from None
        except OSError:
            raise invalid(field, "无法访问或解析") from None
    if params.get("outpath") and not os.path.isdir(params["outpath"]):
        raise invalid("outpath", "必须是目录")
    return nonce, params


@routes.errorhandler(BrowserAPIError)
def browser_error(error):
    return {"code": error.code, "message": error.message, "details": error.details}, error.status


@routes.route("", methods=["POST"])
@session_route()
def submit():
    nonce, params = validate_params(request.get_json(silent=True))
    try:
        task = transfer_tasks.submit(str(current_user.get_id()), nonce, params,
                                     lambda payload: WebAction().action("rename_udf", payload))
    except transfers.QueueUnavailable as error:
        return {"code": "TRANSFER_BUSY", "message": str(error)}, 503
    except transfer_tasks.PathConflict as error:
        return {"code": "PATH_CONFLICT", "message": str(error)}, 409
    return {"task_id": task}, 202


@routes.route("/<task_id>/cancel", methods=["POST"])
@session_route()
def cancel(task_id):
    if not transfer_tasks.request_stop(str(current_user.get_id()), task_id):
        return {"code": "NOT_ACTIVE", "message": "未找到可停止的任务"}, 409
    return {"task_id": task_id}, 202


@routes.route("/stream")
@session_route()
def stream():
    actor = str(current_user.get_id())

    feed = transfer_tasks.feed if transfers.enabled() else SnapshotFeed(transfer_tasks._snapshots, interval=.5)
    response = stream_response(lambda resources: feed.async_stream(resources, actor, prefix="event: snapshot\ndata: "))
    if response is not None:
        return response

    @stream_with_context
    def generate():
        if transfers.enabled():
            try:
                yield from transfer_tasks.feed.stream(actor, prefix="event: snapshot\ndata: ")
                return
            except FeedUnavailable:
                # 运行时切换或满载时，本次连接沿用同步推送。
                pass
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
