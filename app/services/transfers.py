"""文件任务在应用循环排队，实际读写沿用与 MCP 共享的专用线程池。"""

import asyncio
import logging

from app.runtime.lifecycle import runtime


class QueueUnavailable(RuntimeError):
    pass


async def _dispatch(resources, operation, *args):
    from app.transfer_tasks import executor

    async with resources.file_slots:
        return await asyncio.get_running_loop().run_in_executor(executor, operation, *args)


async def _organize(resources, task, execute):
    from app.transfer_tasks import run_once, interrupt_queued

    while not resources.stopping.is_set():
        try:
            if await _dispatch(resources, run_once, task, execute, resources.stopping):
                return
        except Exception:
            # 仅撤回尚未领取的任务，不能提前释放运行中任务的路径。
            await resources.blocking(interrupt_queued, task)
            raise
        # 只有其他进程占满名额时才需要补偿等待，本进程由信号量直接唤醒。
        await asyncio.sleep(1)
    await resources.blocking(interrupt_queued, task)


def enqueue(task, execute):
    def completed(future):
        try:
            future.result()
        except Exception:
            logging.getLogger(__name__).exception("文件整理任务调度异常：%s", task)

    try:
        future = runtime.submit(lambda resources: _organize(resources, task, execute), write=True)
    except RuntimeError as error:
        raise QueueUnavailable(str(error)) from error
    future.add_done_callback(completed)


async def scheduled_async(resources, operation):
    def execute(stopping):
        from app.db import close_db
        try:
            if not stopping.is_set():
                operation()
        finally:
            close_db()

    return await _dispatch(resources, execute, resources.stopping)


async def monitor_async(resources, operation):
    """即时和定时转移共用同一把锁。忙时跳过本轮，文件仍在监控队列中。"""
    lock = resources.scheduled_locks["sync_transfer"]
    if lock.locked():
        return
    async with lock:
        # 取消协程无法中止文件系统调用，实际退出后才能接收下一轮。
        task = asyncio.create_task(scheduled_async(resources, operation))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise


def scheduled(operation):
    # 调度器必须等到文件操作结束，才能正确执行同一任务的防重策略。
    runtime.submit(lambda resources: scheduled_async(resources, operation), write=True).result()
