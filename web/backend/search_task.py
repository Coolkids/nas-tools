import asyncio
import datetime
import threading
from concurrent.futures import Future

import log
from app.helper import DbHelper
from app.runtime.lifecycle import runtime
from web.backend.search_torrents import search_medias_for_web, save_web_results

_MAX_RESULTS = 20
_MAX_WORKERS = 2
_MAX_QUEUE = 10
# 大结果集允许充分解析，仍保留手动取消和最终兜底。
_TASK_TIMEOUT = 60 * 60


class SearchTaskPool:
    _lock = threading.Lock()
    _running = {}
    _queue = []

    @classmethod
    def submit(cls, keyword, ident_flag, filters, tmdbid, media_type):
        db = DbHelper()
        with cls._lock:
            task = db.get_search_task(keyword)
            if task:
                if task.STATUS == 'running':
                    db.release_session()
                    return {"code": 0, "status": "running", "keyword": keyword}
                if task.STATUS == 'success' and task.END_TIME:
                    try:
                        end = datetime.datetime.strptime(task.END_TIME, "%Y-%m-%d %H:%M:%S")
                        if datetime.datetime.now() - end < datetime.timedelta(hours=6):
                            db.release_session()
                            return {"code": 0, "status": "cached", "keyword": keyword}
                    except Exception:
                        pass

            if keyword in cls._running:
                db.release_session()
                return {"code": 0, "status": "running", "keyword": keyword}
            for qk, _, _, _, _ in cls._queue:
                if qk == keyword:
                    db.release_session()
                    return {"code": 0, "status": "queued", "keyword": keyword}

            if len(cls._running) >= _MAX_WORKERS and len(cls._queue) >= _MAX_QUEUE:
                db.release_session()
                return {"code": -1, "status": "queue_full", "msg": "队列已满，请稍后再试"}
            db.save_search_task(keyword=keyword, status="pending",
                                start_time=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                message="等待执行")
            db.release_session()
            item = (keyword, ident_flag, filters, tmdbid, media_type)
            if len(cls._running) >= _MAX_WORKERS:
                cls._queue.append(item)
                return {"code": 0, "status": "queued", "keyword": keyword}
            cancel = Future()
            cls._running[keyword] = cancel
            try:
                runtime.submit(lambda resources: cls._drain(resources, item, cancel), write=True)
            except RuntimeError:
                cls._running.pop(keyword)
                cls._save_status(keyword, "failed", "搜索服务繁忙")
                return {"code": -1, "status": "queue_full", "msg": "搜索服务繁忙"}
            return {"code": 0, "status": "running", "keyword": keyword}

    @staticmethod
    def _save_status(keyword, status, message):
        db = DbHelper()
        try:
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            timing = {"start_time": now} if status == "running" else {"end_time": now}
            db.save_search_task(keyword=keyword, status=status, message=message, **timing)
            if status == "success":
                db.cleanup_search_tasks(_MAX_RESULTS)
        finally:
            db.release_session()

    @classmethod
    def _advance(cls, keyword):
        # 与提交、取消共用同一把锁，避免空队列和释放执行名额之间丢失任务。
        with cls._lock:
            cls._running.pop(keyword, None)
            if not cls._queue:
                return None, None
            item = cls._queue.pop(0)
            cancel = Future()
            cls._running[item[0]] = cancel
            return item, cancel

    @classmethod
    async def _run_task(cls, resources, item, cancel):
        keyword = item[0]
        await resources.database(cls._save_status, keyword, "running", "搜索中...")
        signal = asyncio.wrap_future(cancel)
        search = asyncio.create_task(search_medias_for_web(resources, *item))
        try:
            done, _ = await asyncio.wait((search, signal), timeout=_TASK_TIMEOUT,
                                         return_when=asyncio.FIRST_COMPLETED)
            # 原子结束可取消阶段，写入结果后才释放名额。
            if not cancel.set_running_or_notify_cancel():
                return "failed", "任务已取消"
            if search not in done:
                return "failed", "搜索超时"
            code, message = await resources.database(save_web_results, keyword, *search.result())
            return ("failed", message or "搜索失败") if code else ("success", "搜索完成")
        finally:
            search.cancel()
            await asyncio.gather(search, return_exceptions=True)
            if cancel.running():
                cancel.set_result(None)

    @classmethod
    async def _drain(cls, resources, item, cancel):
        while item:
            keyword = item[0]
            try:
                if resources.stopping.is_set():
                    status, message = "failed", "服务停止"
                else:
                    status, message = await cls._run_task(resources, item, cancel)
            except TimeoutError:
                status, message = "failed", "搜索超时"
            except Exception as error:
                status, message = "failed", f"搜索异常：{type(error).__name__}"
            try:
                await resources.database(cls._save_status, keyword, status, message)
            except Exception as error:
                log.error(f"【资源搜索】任务状态写入失败：{type(error).__name__}")
            # 锁也由同步请求持有，不能在应用循环上等待数据库操作。
            item, cancel = await asyncio.to_thread(cls._advance, keyword)

    @classmethod
    def cancel_task(cls, keyword):
        with cls._lock:
            cancel = cls._running.get(keyword)
            if cancel:
                return cancel.cancel()
            for item in cls._queue:
                if item[0] == keyword:
                    cls._save_status(keyword, "failed", "任务已取消")
                    cls._queue.remove(item)
                    return True
            return False

    @classmethod
    def get_status(cls, keyword):
        db = DbHelper()
        with cls._lock:
            if keyword in cls._running:
                db.release_session()
                return "running"
            for qk, _, _, _, _ in cls._queue:
                if qk == keyword:
                    db.release_session()
                    return "queued"
        task = db.get_search_task(keyword)
        db.release_session()
        return task.STATUS if task else None

    @classmethod
    def get_task_list(cls):
        db = DbHelper()
        tasks = db.get_search_tasks(_MAX_RESULTS)
        db.release_session()
        queue_keywords = {q[0] for q in cls._queue}
        result = []
        for t in tasks:
            with cls._lock:
                if t.KEYWORD in cls._running:
                    status = 'running'
                elif t.KEYWORD in queue_keywords:
                    status = 'queued'
                else:
                    status = t.STATUS
            result.append({
                "keyword": t.KEYWORD,
                "status": status,
                "start_time": t.START_TIME,
                "end_time": t.END_TIME,
                "message": t.MESSAGE
            })
        return result

    @classmethod
    def get_task_result(cls, keyword):
        db = DbHelper()
        task = db.get_search_task(keyword)
        if not task:
            db.release_session()
            return None
        raw_results = db.get_search_results_by_keyword(keyword)
        db.release_session()
        results = []
        for r in raw_results:
            results.append({
                "id": r.ID,
                "torrent_name": r.TORRENT_NAME,
                "enclosure": r.ENCLOSURE,
                "description": r.DESCRIPTION,
                "type": r.TYPE,
                "title": r.TITLE,
                "year": r.YEAR,
                "season": r.SEASON,
                "episode": r.EPISODE,
                "es_string": r.ES_STRING,
                "vote": r.VOTE,
                "image": r.IMAGE,
                "poster": r.POSTER,
                "tmdbid": r.TMDBID,
                "overview": r.OVERVIEW,
                "res_type": r.RES_TYPE,
                "res_order": r.RES_ORDER,
                "size": r.SIZE,
                "seeders": r.SEEDERS,
                "peers": r.PEERS,
                "site": r.SITE,
                "site_order": r.SITE_ORDER,
                "pageurl": r.PAGEURL,
                "otherinfo": r.OTHERINFO,
                "note": r.NOTE,
            })
        return {
            "task": {
                "keyword": task.KEYWORD,
                "status": task.STATUS,
                "start_time": task.START_TIME,
                "end_time": task.END_TIME,
                "message": task.MESSAGE
            },
            "results": results
        }

    @classmethod
    def delete_task(cls, keyword):
        """
        删除已完成的任务及其结果
        """
        db = DbHelper()
        with cls._lock:
            if keyword in cls._running:
                db.release_session()
                return {"code": -1, "msg": "任务正在运行，无法删除"}
            for qk, _, _, _, _ in cls._queue:
                if qk == keyword:
                    db.release_session()
                    return {"code": -1, "msg": "任务正在排队，无法删除"}
            task = db.get_search_task(keyword)
            if not task:
                db.release_session()
                return {"code": 1, "msg": "任务不存在"}
            if task.STATUS not in ('success', 'failed'):
                db.release_session()
                return {"code": -1, "msg": "只能删除已完成或已失败的任务"}
            db.delete_search_task(keyword)
            db.release_session()
            return {"code": 0, "msg": "任务已删除"}

    @classmethod
    def clear_history(cls):
        """与任务提交互斥，避免清理时删除新提交任务的记录。"""
        db = DbHelper()
        try:
            with cls._lock:
                active_keywords = set(cls._running) | {q[0] for q in cls._queue}
                counts = db.clear_search_history(active_keywords)
            if counts is False:
                return {"code": -1, "msg": "资源搜索记录清理失败，请稍后重试"}
            message = (f"已清理 {counts['deleted_tasks']} 条搜索任务、"
                       f"{counts['deleted_results']} 条搜索结果")
            if counts['skipped_tasks']:
                message += f"，保留 {counts['skipped_tasks']} 个运行中或排队中的任务"
            log.info(f"【资源搜索】{message}")
            return {"code": 0, "msg": message, **counts}
        finally:
            db.release_session()

    @classmethod
    def recover_crashed_tasks(cls):
        db = DbHelper()
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        running = db.get_running_tasks()
        for task in running:
            db.save_search_task(keyword=task.KEYWORD, status='failed',
                                end_time=now_str, message='进程异常退出')
        db.release_session()
        if running:
            log.info(f"【Task】已恢复 {len(running)} 个异常中断的搜索任务")
