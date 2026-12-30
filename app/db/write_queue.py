"""兼容原有的写队列导入路径。"""

from app.db.sqlite_queue import SQLiteWriteQueue, SQLiteQueueError

__all__ = ["SQLiteWriteQueue", "SQLiteQueueError"]
