import logging
import time

import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from config import Config
from app.alerts import observed_request, http_response, exhausted


logger = logging.getLogger(__name__)

class TorrentNotFound(ValueError):
    """下载地址明确返回 404。"""


class RequestUtils:
    _headers = None
    _cookies = None
    _proxies = None
    _timeout = 5
    _session = None
    _shared_session = requests.Session()

    def __init__(self,
                 headers=None,
                 cookies=None,
                 proxies=False,
                 session=None,
                 timeout=None,
                 referer=None,
                 content_type=None,
                 allow_unlimited_timeout=False):
        if not content_type:
            content_type = "application/x-www-form-urlencoded; charset=UTF-8"
        if headers:
            if isinstance(headers, str):
                self._headers = {
                    "Content-Type": content_type,
                    "User-Agent": f"{headers}"
                }
            else:
                self._headers = headers
        else:
            self._headers = {
                "Content-Type": content_type,
                "User-Agent": Config().get_ua()
            }
        if referer:
            self._headers.update({
                "referer": referer
            })
        if cookies:
            if isinstance(cookies, str):
                self._cookies = self.cookie_parse(cookies)
            else:
                self._cookies = cookies
        if proxies:
            self._proxies = proxies
        if session:
            self._session = session
        if timeout is None and allow_unlimited_timeout:
            self._timeout = None
        elif timeout:
            self._timeout = timeout

    @property
    def session(self):
        """优先使用显式传入的会话，否则使用进程级连接池。"""
        return self._session or self._shared_session

    def _retry_callback(self, retry_state):
        """重试失败后的回调函数，返回None而不是抛出异常,避免修改后续逻辑"""
        logger.warning(f"所有重试都失败了，最后异常: {retry_state.outcome.exception()}")
        return None

    def get_limited(self, url, max_size, *, deadline):
        """限制实际读取的响应大小，重定向只读取响应头。"""
        def close_redirect(response, **kwargs):
            # requests 即使关闭自动跳转，也会预读重定向响应体。
            if response.is_redirect:
                response.close()

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("种子下载已超时")
        with self.session.get(
            url, verify=True, headers={**self._headers, "Accept-Encoding": "identity"},
            proxies=self._proxies, cookies=self._cookies, timeout=min(self._timeout, remaining),
            allow_redirects=False, stream=True, hooks={"response": close_redirect}
        ) as response:
            http_response(response)
            if response.is_redirect:
                return response.headers["Location"], None
            if response.status_code == 404:
                raise TorrentNotFound()
            if response.status_code != 200:
                raise ValueError(f"下载失败，状态码 {response.status_code}")
            if int(response.headers.get("Content-Length", 0)) > max_size:
                raise ValueError("下载内容超过大小限制")
            data = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                if time.monotonic() >= deadline:
                    raise ValueError("种子下载已超时")
                if len(data) + len(chunk) > max_size:
                    raise ValueError("下载内容超过大小限制")
                data.extend(chunk)
            return None, bytes(data)

    @observed_request
    @retry(
        stop=stop_after_attempt(1),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(
            (requests.exceptions.Timeout,
             requests.exceptions.ConnectionError,
             requests.exceptions.ConnectTimeout)
        ),
        retry_error_callback=exhausted
    )
    def post(self, url, params=None, json=None):
        if json is None:
            json = {}
        try:
            if self.session:
                response = self.session.post(url,
                                          data=params,
                                          verify=True,
                                          headers=self._headers,
                                          proxies=self._proxies,
                                          timeout=self._timeout,
                                          json=json)
            else:
                response = requests.post(url, data=params, verify=True,
                                         headers=self._headers, proxies=self._proxies,
                                         timeout=self._timeout, json=json)
            http_response(response)
            if response.status_code >= 500:
                response.raise_for_status()
            return response
        except requests.exceptions.RequestException as e:
            logger.warning(f"post请求失败: {e}")
            raise

    @observed_request
    @retry(
        stop=stop_after_attempt(1),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(
            (requests.exceptions.Timeout,
             requests.exceptions.ConnectionError,
             requests.exceptions.ConnectTimeout)
        ),
        retry_error_callback=exhausted
    )
    def get(self, url, params=None):
        try:
            if self.session:
                r = self.session.get(url,
                                      verify=True,
                                      headers=self._headers,
                                      proxies=self._proxies,
                                      timeout=self._timeout,
                                      params=params)
            else:
                r = requests.get(url, verify=True, headers=self._headers,
                                 proxies=self._proxies, timeout=self._timeout,
                                 params=params)
            http_response(r)
            if r.status_code >= 500:
                r.raise_for_status()
            return str(r.content, 'utf-8')
        except requests.exceptions.RequestException as e:
            logger.warning(f"get请求失败: {e}")
            raise

    @observed_request
    @retry(
        stop=stop_after_attempt(1),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(
            (requests.exceptions.Timeout,
             requests.exceptions.ConnectionError,
             requests.exceptions.ConnectTimeout)
        ),
        retry_error_callback=exhausted
    )
    def get_res(self, url, params=None, allow_redirects=True):
        try:
            response = self.session.get(
                url,
                params=params,
                verify=True,
                headers=self._headers,
                proxies=self._proxies,
                cookies=self._cookies,
                timeout=self._timeout,
                allow_redirects=allow_redirects)
            http_response(response)
            if response.status_code >= 500:
                response.raise_for_status()
            return response
        except requests.exceptions.RequestException as e:
            logger.warning(f"get_res请求失败: {e}")
            raise

    @observed_request
    @retry(
        stop=stop_after_attempt(1),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type(
            (requests.exceptions.Timeout,
             requests.exceptions.ConnectionError,
             requests.exceptions.ConnectTimeout)
        ),
        retry_error_callback=exhausted
    )
    def post_res(self, url, params=None, allow_redirects=True, files=None, json=None):
        try:
            if self._session:
                response = self._session.post(url,
                                          data=params,
                                          verify=True,
                                          headers=self._headers,
                                          proxies=self._proxies,
                                          cookies=self._cookies,
                                          timeout=self._timeout,
                                          allow_redirects=allow_redirects,
                                          files=files,
                                          json=json)
            else:
                response = requests.post(url,
                                     data=params,
                                     verify=True,
                                     headers=self._headers,
                                     proxies=self._proxies,
                                     cookies=self._cookies,
                                     timeout=self._timeout,
                                     allow_redirects=allow_redirects,
                                     files=files,
                                     json=json)
            http_response(response)
            if response.status_code >= 500:
                response.raise_for_status()
            return response
        except requests.exceptions.RequestException as e:
            logger.warning(f"post_res请求失败: {e}")
            raise

    @staticmethod
    def cookie_parse(cookies_str, array=False):
        if not cookies_str:
            return {}
        cookie_dict = {}
        cookies = cookies_str.split(';')
        for cookie in cookies:
            cstr = cookie.split('=')
            if len(cstr) > 1:
                cookie_dict[cstr[0].strip()] = cstr[1].strip()
        if array:
            cookiesList = []
            for cookieName, cookieValue in cookie_dict.items():
                cookies = {'name': cookieName, 'value': cookieValue}
                cookiesList.append(cookies)
            return cookiesList
        return cookie_dict
