"""同步业务入口的只读 HTTP 适配。仅用于无需登录态的 GET。"""

import asyncio

import requests

import log
from app.runtime.lifecycle import runtime
from config import Config


def response_from_read(result):
    if isinstance(result, BaseException):
        # 在入口线程记录失败，地址和异常正文可能包含访问令牌。
        log.warn(f"【异步读取】请求失败：{type(result).__name__}")
        return None
    # 每个调用者独立设置编码，兼容 RSS 的 apparent_encoding 和旧版缓存。
    response = requests.Response()
    response.status_code = result.status
    response._content = result.body
    response._content_consumed = True
    response.headers["Content-Type"] = result.content_type
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response


def read_headers():
    return {"User-Agent": Config().get_ua(), "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}


def read_many(urls, timeout=5, *, with_errors=False):
    """并发读取一组独立的资源，返回顺序与输入相同，单项异常不影响其他项。"""
    headers = read_headers()

    async def load(resources):
        reads = [resources.http.read_shared(url, headers=headers, timeout=timeout, managed=with_errors) for url in urls]
        return await asyncio.gather(*reads, return_exceptions=True)

    try:
        results = runtime.call(load, timeout=timeout + 1)
    except (TimeoutError, RuntimeError) as exc:
        log.warn(f"【异步读取】任务未完成：{type(exc).__name__}")
        from app.alerts import alerts, digest
        alerts.fail("system", digest("read_many"), "READ_BATCH", "批量读取未完成")
        exc.alert_local = True
        return [exc if with_errors else None] * len(urls)
    return [result if with_errors and isinstance(result, BaseException) else response_from_read(result)
            for result in results]


def read_external(url, *, timeout=5):
    return read_many([url], timeout)[0]
