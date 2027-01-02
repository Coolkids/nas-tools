import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from html import escape
from logging.handlers import RotatingFileHandler
import json
from config import Config

logging.getLogger('werkzeug').setLevel(logging.ERROR)
# HTTPX 的请求日志包含索引器 API 密钥及搜索关键词。
logging.getLogger("httpx").setLevel(logging.WARNING)
lock = threading.Lock()
LOG_QUEUE = deque(maxlen=2000)
LOG_INDEX = 0
LOG_SEQUENCE = 0
LOG_STREAM_ID = uuid.uuid4().hex


class Logger:
    logger = None
    __instance = {}
    __config = None

    __loglevels = {
        "info": logging.INFO,
        "debug": logging.DEBUG,
        "error": logging.ERROR
    }

    def __init__(self, module):
        self.logger = logging.getLogger(module)
        self.__config = Config()
        logtype = self.__config.get_config('app').get('logtype') or "console"
        loglevel = self.__config.get_config('app').get('loglevel') or "info"
        self.logger.setLevel(level=self.__loglevels.get(loglevel))
        if logtype == "server":
            logserver = self.__config.get_config('app').get('logserver', '').split(':')
            if logserver:
                logip = logserver[0]
                if len(logserver) > 1:
                    logport = int(logserver[1] or '514')
                else:
                    logport = 514
                log_server_handler = logging.handlers.SysLogHandler((logip, logport),
                                                                    logging.handlers.SysLogHandler.LOG_USER)
                log_server_handler.setFormatter(logging.Formatter('%(filename)s: %(message)s'))
                self.logger.addHandler(log_server_handler)
        elif logtype == "file":
            # 记录日志到文件
            logpath = os.environ.get('NASTOOL_LOG') or self.__config.get_config('app').get('logpath') or ""
            if logpath:
                if not os.path.exists(logpath):
                    os.makedirs(logpath)
                log_file_handler = RotatingFileHandler(filename=os.path.join(logpath, module + ".txt"),
                                                       maxBytes=5 * 1024 * 1024,
                                                       backupCount=3,
                                                       encoding='utf-8')
                log_file_handler.setFormatter(logging.Formatter('%(asctime)s\t%(levelname)s: %(message)s'))
                self.logger.addHandler(log_file_handler)
        # 记录日志到终端
        log_console_handler = logging.StreamHandler()
        log_console_handler.setFormatter(logging.Formatter('%(asctime)s\t%(levelname)s: %(message)s'))
        self.logger.addHandler(log_console_handler)

    @staticmethod
    def get_instance(module):
        if not module:
            module = "run"
        if Logger.__instance.get(module):
            return Logger.__instance.get(module)
        with lock:
            Logger.__instance[module] = Logger(module)
        return Logger.__instance.get(module)


def __append_log_queue(level, text):
    global LOG_INDEX, LOG_QUEUE, LOG_SEQUENCE
    with lock:
        if type(text) is str:
            text = escape(text)
            if text.startswith("【"):
                source = re.findall(r"(?<=【).*?(?=】)", text)[0]
                text = text.replace(f"【{source}】", "")
            else:
                source = "System"
        else:
            text = json.dumps(text)
            source = "Object"

        LOG_SEQUENCE += 1
        LOG_QUEUE.append({
            "id": LOG_SEQUENCE,
            "time": time.strftime('%H:%M:%S', time.localtime(time.time())),
            "level": level,
            "source": source,
            "text": text})
        LOG_INDEX += 1
        return {"id": LOG_SEQUENCE, "stream_id": LOG_STREAM_ID}


def debug(text, module=None):
    return Logger.get_instance(module).logger.debug(text)


def info(text, module=None):
    __append_log_queue("INFO", text)
    return Logger.get_instance(module).logger.info(text)


def error(text, module=None, *, handled=False):
    import sys
    from app.alerts import internal
    ref = __append_log_queue("ERROR", text)
    if not handled:
        caller = sys._getframe(1)
        internal(caller.f_globals.get("__name__"), caller.f_lineno, sys.exception(), ref)
    return Logger.get_instance(module).logger.error(text, extra={"alert_handled": True})


def warn(text, module=None):
    __append_log_queue("WARN", text)
    return Logger.get_instance(module).logger.warning(text)


def console(text):
    __append_log_queue("INFO", text)
    print(text)
