import asyncio
from urllib.parse import urlencode

import httpx
import requests

import log
from app.runtime.lifecycle import runtime
from app.message.client._base import _IMessageClient
from app.utils import RequestUtils, ExceptionUtils
from config import Config


class Telegram(_IMessageClient):
    schema = "telegram"

    _telegram_token = None
    _telegram_chat_id = None
    _webhook = None
    _webhook_url = None
    _telegram_user_ids = []
    _telegram_admin_ids = []
    _domain = None
    _receiver = None
    _client_config = {}
    _interactive = False

    def __init__(self, config):
        self._client_config = config
        self._interactive = config.get("interactive")
        self._domain = Config().get_domain()
        if self._domain and self._domain.endswith("/"):
            self._domain = self._domain[:-1]
        self.init_config()

    def init_config(self):
        if self._client_config:
            self._telegram_token = self._client_config.get('token')
            self._telegram_chat_id = self._client_config.get('chat_id')
            self._webhook = self._client_config.get('webhook')
            telegram_admin_ids = self._client_config.get('admin_ids')
            self._telegram_admin_ids = telegram_admin_ids.split(",") if telegram_admin_ids else []
            self._telegram_user_ids = self._telegram_admin_ids.copy()
            telegram_user_ids = self._client_config.get('user_ids')
            if telegram_user_ids:
                self._telegram_user_ids.extend(telegram_user_ids.split(","))
            if self._webhook and self._domain:
                self._webhook_url = f"{self._domain}/telegram"

    @classmethod
    def match(cls, ctype):
        return True if ctype == cls.schema else False

    def get_admin(self):
        """
        获取允许使用远程命令的user_id列表
        """
        return self._telegram_admin_ids

    def get_users(self):
        """
        获取允许使用telegram机器人的user_id列表
        """
        return self._telegram_user_ids

    def send_msg(self, title, text="", image="", url="", user_id=""):
        """
        发送Telegram消息
        :param title: 消息标题
        :param text: 消息内容
        :param image: 消息图片地址
        :param url: 点击消息转转的URL
        :param user_id: 用户ID，如有则只发消息给该用户
        :user_id: 发送消息的目标用户ID，为空则发给管理员
        """
        if not title and not text:
            return False, "标题和内容不能同时为空"
        try:
            if not self._telegram_token or not self._telegram_chat_id:
                return False, "参数未配置"

            # text中的Markdown特殊字符转义
            text = text.replace("[", r"\[").replace("_", r"\_").replace("*", r"\*").replace("`", r"\`")
            # 拼装消息内容
            titles = str(title).split('\n')
            if len(titles) > 1:
                title = titles[0]
                if not text:
                    text = "\n".join(titles[1:])
                else:
                    text = "%s\n%s" % ("\n".join(titles[1:]), text)
            if text:
                caption = "*%s*\n%s" % (title, text.replace("\n\n", "\n"))
            else:
                caption = title
            if image and url:
                caption = "%s\n\n[查看详情](%s)" % (caption, url)
            if user_id:
                chat_id = user_id
            else:
                chat_id = self._telegram_chat_id

            return self.__send_request(chat_id=chat_id, image=image, caption=caption)

        except Exception as msg_e:
            ExceptionUtils.exception_traceback(msg_e)
            return False, str(msg_e)

    def send_list_msg(self, medias: list, user_id="", title="", **kwargs):
        """
        发送列表类消息
        """
        try:
            if not self._telegram_token or not self._telegram_chat_id:
                return False, "参数未配置"
            if not title or not isinstance(medias, list):
                return False, "数据错误"
            index, image, caption = 1, "", "*%s*" % title
            for media in medias:
                if not image:
                    image = media.get_message_image()
                if media.get_vote_string():
                    caption = "%s\n%s. [%s](%s)\n%s，%s" % (caption,
                                                           index,
                                                           media.get_title_string(),
                                                           media.get_detail_url(),
                                                           media.get_type_string(),
                                                           media.get_vote_string())
                else:
                    caption = "%s\n%s. [%s](%s)\n%s" % (caption,
                                                        index,
                                                        media.get_title_string(),
                                                        media.get_detail_url(),
                                                        media.get_type_string())
                index += 1

            if user_id:
                chat_id = user_id
            else:
                chat_id = self._telegram_chat_id

            return self.__send_request(chat_id=chat_id, image=image, caption=caption)

        except Exception as msg_e:
            ExceptionUtils.exception_traceback(msg_e)
            return False, str(msg_e)

    def __send_request(self, chat_id="", image="", caption=""):
        """
        向Telegram发送报文
        """
        def _res_parse(result):
            if result:
                ret_json = result.json()
                status = ret_json.get("ok")
                if status:
                    return True, ""
                else:
                    return False, ret_json.get("description")
            else:
                return False, "未获取到返回信息"

        proxies = Config().get_proxies()
        if image:
            # 发送图文消息
            values = {"chat_id": chat_id, "photo": image, "caption": caption, "parse_mode": "Markdown"}
            sc_url = "https://api.telegram.org/bot%s/sendPhoto?" % self._telegram_token
            res = RequestUtils(proxies=proxies).get_res(sc_url + urlencode(values))
            flag, msg = _res_parse(res)
            if flag:
                return flag, msg
            else:
                photo_req = RequestUtils(proxies=proxies).get_res(image)
                if photo_req and photo_req.content:
                    sc_url = "https://api.telegram.org/bot%s/sendPhoto" % self._telegram_token
                    data = {"chat_id": chat_id, "caption": caption, "parse_mode": "Markdown"}
                    files = {"photo": photo_req.content}
                    res = requests.post(sc_url, proxies=proxies, data=data, files=files, timeout=20)
                    flag, msg = _res_parse(res)
                    if flag:
                        return flag, msg
        # 发送文本消息
        values = {"chat_id": chat_id, "text": caption, "parse_mode": "Markdown"}
        sc_url = "https://api.telegram.org/bot%s/sendMessage?" % self._telegram_token
        res = RequestUtils(proxies=proxies).get_res(sc_url + urlencode(values))
        flag, msg = _res_parse(res)
        return flag, msg

    def start_service(self):
        """仅在消息服务选定交互客户端后启动，测试配置不启动监听。"""
        if not self._interactive or not self._telegram_token or not self._telegram_chat_id:
            return
        if self._receiver and not self._receiver.done():
            return
        proxy = (Config().get_proxies() or {}).get("https") or None
        port = Config().get_config("app").get("web_port") or 3000
        try:
            self._receiver = runtime.submit(lambda _: self._receive(proxy, port))
        except RuntimeError:
            log.warn("【Telegram】异步服务不可用，未启动消息接收")

    async def _receive(self, proxy, port):
        base = f"https://api.telegram.org/bot{self._telegram_token}/"
        try:
            async with httpx.AsyncClient(base_url=base, proxy=proxy, timeout=15) as api:
                if self._webhook:
                    if not self._webhook_url:
                        log.warn("【Telegram】未配置 Webhook 域名")
                        return
                    status = await api.get("getWebhookInfo")
                    status.raise_for_status()
                    if status.json().get("result", {}).get("url") != self._webhook_url:
                        response = await api.post("setWebhook", json={
                            "url": self._webhook_url, "allowed_updates": ["message"]})
                        response.raise_for_status()
                        if not response.json().get("ok"):
                            log.error("【Telegram】Webhook 设置失败")
                    return
                async with httpx.AsyncClient(trust_env=False, timeout=10) as local:
                    await self._poll(api, local, f"http://127.0.0.1:{port}/telegram")
        except Exception as error:
            # Telegram 接口地址含令牌，不记录 URL、报文或异常正文。
            log.error(f"【Telegram】消息接收服务失败：{type(error).__name__}")

    @staticmethod
    async def _poll(api, local, destination):
        offset = 0
        configured = False
        delay = 1
        while True:
            try:
                if not configured:
                    response = await api.post("deleteWebhook")
                    response.raise_for_status()
                    if not response.json().get("ok"):
                        raise ValueError("注销 Webhook 失败")
                    configured = True
                response = await api.get("getUpdates", params={"timeout": 5, "offset": offset})
                response.raise_for_status()
                data = response.json()
                if not data.get("ok"):
                    raise ValueError("读取消息失败")
                for message in data["result"]:
                    # 保留原有最多一次转发语义，本地请求超时不重复执行命令。
                    offset = message["update_id"] + 1
                    result = await local.post(destination, json=message)
                    result.raise_for_status()
                delay = 1
            except Exception as error:
                log.warn(f"【Telegram】接收消息失败：{type(error).__name__}，{delay} 秒后重试")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    def stop_service(self):
        if self._receiver:
            self._receiver.cancel()
            self._receiver = None
