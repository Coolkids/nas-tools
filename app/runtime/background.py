"""后台任务分类限流。容量包含正在执行和等待执行的任务。"""

import asyncio
import logging


# 每类分别限制执行数和接单总数。播放事件按来源串行，避免后到的停止事件先执行。
LIMITS = {
    "plex": (1, 8),
    "jellyfin": (1, 8),
    "emby": (1, 8),
    "message": (3, 12),
    "command": (2, 8),
    "monitor": (1, 1),
    "mediasync": (1, 1),
    "download-info": (2, 12),
    "rss-import": (1, 4),
    "mcp-scan": (1, 4),
    "recognition-cleanup": (1, 2),
}


class BackgroundBusy(RuntimeError):
    pass


async def run_sync(resources, func, *args):
    """同步业务可能再提交搜索，不能占用搜索解析所依赖的工作池。"""
    def invoke():
        return func(*args)

    async with resources.background_sync_slots:
        return await asyncio.to_thread(invoke)


async def run_job(resources, group, factory):
    async with resources.background_slots[group]:
        try:
            await factory(resources)
        except Exception as error:
            # 消息内容、接口地址和异常正文均可能含有敏感信息。
            from app.alerts import internal
            internal(__name__, group, error)
            logging.getLogger(__name__).error("后台任务 %s 失败：%s", group, type(error).__name__,
                                              extra={"alert_handled": True})
