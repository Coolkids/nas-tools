"""运行时业务存储已由应用循环初始化。"""

import log
from .media_db import MediaDb


def init_db():
    for recovery in MediaDb().recover_stale_sync_jobs():
        if recovery.get("error"):
            log.error(f"媒体同步遗留代次清理待重试：{recovery['server']}：{recovery['error']}")
        else:
            log.console(f"已恢复媒体同步作业：{recovery['server']}，清理 {recovery['removed_rows']} 条未发布记录")
