"""下载任务只共享展示信息，媒体匹配和持久化缓存仍由识别引擎负责。"""

import time
from threading import Lock

import log
from app.db import close_db
from app.runtime.background import BackgroundBusy
from app.runtime.lifecycle import BackgroundLane
from app.utils.torrent import Torrent

_lock = Lock()
_workers = BackgroundLane("download-info")
_results = {}
_pending = {}
_KEEP_SECONDS = 300


def _prune(now):
    for name, (expires, _) in list(_results.items()):
        if expires <= now:
            del _results[name]


def _display(media, name, poster):
    title = media.get_title_string() or name
    return {"title": f"{title} {media.get_season_episode_string() or ''}".strip(),
            "image": poster or ""}


def remember_download(media):
    """复用添加下载时已确认的媒体信息，不在添加路径上发起额外查询。"""
    try:
        name = media.org_string
        if not Torrent.has_media_title(name) or not media.tmdb_info:
            return
        result = _display(media, name, media.poster_path or media.fanart_poster)
        with _lock:
            now = time.monotonic()
            _prune(now)
            _results[name] = (now + _KEEP_SECONDS, result)
    except Exception as error:
        log.warn(f"保留下载任务展示信息失败：{error}")


def _resolve(name):
    """只在后台线程调用识别引擎，失败后短暂等待再重试。"""
    result = {}
    try:
        from app.media import Media
        media = Media().get_media_info(title=name)
        if media:
            result = _display(media, name, media.poster_path or media.fanart_poster)
            if not result["image"]:
                result["image"] = media.get_poster_image() or ""
    except Exception as error:
        log.error(f"识别下载任务失败：{error}")
    finally:
        close_db()
        with _lock:
            _pending.pop(name, None)
            # 保留识别期间下载入口传入的已确认结果。
            ttl = _KEEP_SECONDS if result else 30
            _results.setdefault(name, (time.monotonic() + ttl, result))


def download_snapshot(tasks, *, summary=False, wait=False):
    """同一进程内首页和详情页共享全部任务的识别结果，只有旧版同步接口等待识别。"""
    if tasks is None:
        return {"code": -1, "msg": "无法读取下载任务"}
    # 保留任务和进度，直到下一次快照出现真实标题才提交识别。
    names = dict.fromkeys(task["name"] for task in tasks if Torrent.has_media_title(task.get("name")))
    remaining = iter(names)
    with _lock:
        now = time.monotonic()
        _prune(now)
        for name in names:
            if name in _results and _results[name][1]:
                # 活跃任务持续复用，离开列表后再过期。
                _results[name] = (now + _KEEP_SECONDS, _results[name][1])

    name = next(remaining, None)
    while name is not None:
        pending = []
        with _lock:
            while name is not None:
                if name not in _results:
                    if name not in _pending:
                        try:
                            _pending[name] = _workers.submit(_resolve, name)
                        except BackgroundBusy:
                            # 推送下次补齐，旧接口等已有任务释放容量后从当前标题继续。
                            if not pending and _pending:
                                pending.append(next(iter(_pending.values())))
                            break
                    pending.append(_pending[name])
                name = next(remaining, None)
        if not wait or not pending:
            break
        for future in pending:
            future.result()

    # 概览只减少传输条数，不限制后台识别范围。
    visible = tasks[:3] if summary else tasks
    with _lock:
        items = [{**task, **_results.get(task.get("name"), (0, {}))[1]} for task in visible]
    return {"code": 0, "total": len(tasks), "result": items}
