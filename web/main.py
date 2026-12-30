import asyncio
import base64
import datetime
import hashlib
import io
import os.path
import re
import secrets
import stat
import time
import traceback
import urllib
import uuid
import xml.dom.minidom
import zipfile
from functools import wraps
from math import floor
from pathlib import Path
from threading import Lock
from urllib import parse

from flask import Flask, request, json, make_response, session, send_from_directory, send_file, Response, stream_with_context
from flask_compress import Compress
from flask_login import LoginManager, login_user, login_required, current_user, logout_user

import log
from app.conf import ModuleConf
from app.db import close_db
from app.helper import SecurityHelper
from app.runtime.background import BackgroundBusy
from app.runtime.lifecycle import runtime
from app.media.meta import MetaInfo
from app.mediaserver import WebhookEvent
from app.message import Message
from app.speedlimiter import SpeedLimiter
from app.subscribe import Subscribe
from app.utils import DomUtils, SystemUtils, ExceptionUtils, StringUtils
from app.utils.types import *
from config import PT_TRANSFER_INTERVAL, Config
from web.action import WebAction
from web.apiv1 import apiv1_bp
from web.backend.WXBizMsgCrypt3 import WXBizMsgCrypt
from web.backend.user import User
from web.backend.wallpaper import get_login_wallpaper
from web.backend.web_utils import WebUtils
from web.security import require_auth

# 配置文件锁
ConfigLock = Lock()
DATABASE_BACKUP_UPLOAD_LIMIT = 100 * 1024 * 1024 * 1024


def get_session_secret_key():
    """Return a stable Flask signing key, creating one beside the config file."""
    configured_key = os.environ.get('NASTOOL_SECRET_KEY')
    if configured_key:
        return configured_key

    config_path = os.environ.get('NASTOOL_CONFIG')
    if config_path:
        secret_path = Path(config_path).expanduser().resolve().parent / '.secret_key'
        try:
            secret_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                secret = secret_path.read_text(encoding='utf-8').strip()
                if secret:
                    return secret
            except FileNotFoundError:
                pass
            secret = secrets.token_hex(32)
            try:
                fd = os.open(str(secret_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as secret_file:
                    secret_file.write(secret)
                return secret
            except FileExistsError:
                # 读取和原子创建之间，其他工作进程可能已经创建了该密钥。
                secret = secret_path.read_text(encoding='utf-8').strip()
                if secret:
                    return secret
        except OSError:
            # 兼容只读或测试环境。在正常安装中 NASTOOL_CONFIG 可写，
            # 因此不会进入此分支，密钥也会在重启后保持不变。
            pass

    return secrets.token_hex(32)


# Flask 应用
App = Flask(__name__)
App.config['JSON_AS_ASCII'] = False
# 数据库归档采用流式写入磁盘，并单独设置 100 GiB 的应用层大小限制。
App.config['MAX_CONTENT_LENGTH'] = DATABASE_BACKUP_UPLOAD_LIMIT + 1024 * 1024
# 服务重启后仍须能够验证会话 Cookie。
App.secret_key = get_session_secret_key()
App.permanent_session_lifetime = datetime.timedelta(days=30)

# 启用压缩
Compress(App)

# 登录管理模块
LoginManager = LoginManager()
LoginManager.login_view = "login"
LoginManager.init_app(App)

# API注册
App.register_blueprint(apiv1_bp, url_prefix="/api/v1")


@App.after_request
def add_header(r):
    """
    统一添加Http头，标用缓存，避免Flask多线程+Chrome内核会发生的静态资源加载出错的问题
    r.headers["Cache-Control"] = "no-cache, no-store, max-age=0"
    r.headers["Pragma"] = "no-cache"
    r.headers["Expires"] = "0"
    """
    return r


@App.teardown_request
def shutdown_session(exception=None):
    """
    请求结束时释放 scoped_session，及时归还连接，避免 SQLite 小连接池耗尽。
    """
    close_db()


# 定义获取登录用户的方法
@LoginManager.user_loader
def load_user(user_id):
    return User().get(user_id)

def action_login_check(func):
    """
    Action安全认证
    """

    @wraps(func)
    def login_check(*args, **kwargs):
        if not current_user.is_authenticated:
            return {"code": -1, "msg": "用户未登录"}
        return func(*args, **kwargs)

    return login_check



# 主页面 - SPA 前端已分离至 nas-tools-web，后端仅提供 JSON API
@App.route("/", methods=["GET"])
def index_root():
    return {"code": 0, "message": "NAStool API is running. Frontend should be served separately."}


@App.route("/index", methods=["GET"])
def index_health():
    return {"code": 0, "message": "ok"}



# 壁纸接口（供 Vue 前端使用，无登录要求）
@App.route('/wallpaper', methods=['GET'])
def get_wallpaper():
    from web.backend.wallpaper import get_login_wallpaper
    try:
        wallpaper = get_login_wallpaper() or ""
    except Exception as err:
        ExceptionUtils.exception_traceback(err)
        wallpaper = ""
    return {"code": 0, "wallpaper": wallpaper}


# JSON 登录接口（供 Vue 前端使用，前后端分离）
@App.route('/login_json', methods=['POST'])
def login_json():
    username = request.form.get('username')
    password = request.form.get('password')
    remember = request.form.get('remember') == '1'
    if not username or not password:
        return {"code": 1, "success": False, "message": "请输入用户名和密码"}
    user_info = User().get_user(username)
    if not user_info or not user_info.verify_password(password):
        return {"code": 1, "success": False, "message": "用户名或密码错误"}
    login_user(user_info, remember=remember)
    session.permanent = remember
    if not remember:
        # 清除之前“记住我”登录留下的 Cookie。
        session['_remember'] = 'clear'
    return {
        "code": 0,
        "success": True,
        "message": "登录成功",
        "data": {
            "userid": user_info.id,
            "username": user_info.username,
            "userpris": str(user_info.pris).split(",")
        }
    }


# JSON 登出接口
@App.route('/logout_json', methods=['POST'])
def logout_json():
    logout_user()
    return {"code": 0, "success": True, "message": "已退出登录"}


# CORS 支持（前后端分离开发模式备用，生产环境由 nginx 同源处理）
@App.after_request
def add_cors_headers(r):
    if request.path.startswith("/api/v1/mcp-admin"):
        return r
    origin = request.headers.get('Origin')
    if origin:
        r.headers['Access-Control-Allow-Origin'] = origin
        r.headers['Access-Control-Allow-Credentials'] = 'true'
        r.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        r.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Requested-With'
    return r


# 事件响应
@App.route('/do', methods=['POST'])
@action_login_check
def do():
    try:
        cmd = request.form.get("cmd")
        data = request.form.get("data")
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return {"code": -1, "msg": str(e)}
    if cmd in WebAction._storage_admin_actions and not _is_same_origin_request():
        return {"code": 403, "msg": "存储管理请求缺少有效的同源来源信息"}
    if data:
        data = json.loads(data)
    return WebAction().action(cmd, data)


from web.browser_security import is_same_origin_request as _is_same_origin_request


from web.recognition_v3 import register_recognition_foundation
register_recognition_foundation(App, _is_same_origin_request)
from web.recognition import register_recognition
register_recognition(App)
from app.mcp.admin import routes as mcp_admin_routes
App.register_blueprint(mcp_admin_routes, url_prefix="/api/v1/mcp-admin")
from web.download_stream import routes as download_routes
App.register_blueprint(download_routes, url_prefix="/api/v1/downloads")

from web.transfer_tasks import routes as transfer_task_routes
App.register_blueprint(transfer_task_routes, url_prefix="/api/v1/transfer-tasks")


@App.route('/api/v1/database/backups/upload', methods=['POST'])
@login_required
def upload_database_backup():
    if str(current_user.get_id()) != "0":
        return {"code": 403, "msg": "仅管理员可以上传数据库备份"}, 403
    if not _is_same_origin_request():
        return {"code": 403, "msg": "数据库管理请求缺少有效的同源来源信息"}, 403
    if request.content_length and request.content_length > DATABASE_BACKUP_UPLOAD_LIMIT + 1024 * 1024:
        return {"code": 1, "msg": "上传备份超过服务器允许大小"}, 413
    uploaded = request.files.get('file')
    if not uploaded or not uploaded.filename:
        return {"code": 1, "msg": "请选择 ZIP 数据库备份"}, 400
    if os.path.splitext(uploaded.filename)[1].lower() != ".zip":
        return {"code": 1, "msg": "数据库备份必须是 ZIP 文件"}, 400
    from app.db.maintenance import upload_database_backup as save_database_backup
    result = save_database_backup(uploaded.stream)
    return (result, 201) if result.get("code") == 0 else (result, 400)


@App.route('/api/v1/database/backups/<backup_id>/download', methods=['GET'])
@login_required
def download_database_backup(backup_id):
    if str(current_user.get_id()) != "0":
        return {"code": 403, "msg": "仅管理员可以下载数据库备份"}, 403
    from app.db.maintenance import database_backup_path
    from app.utils.storage_jobs import STORAGE_JOBS

    lock = STORAGE_JOBS.maintenance_lock(exclusive=False)
    lock.__enter__()
    try:
        artifact = database_backup_path(backup_id)
        if not artifact:
            lock.__exit__(None, None, None)
            return {"code": 404, "msg": "完整数据库备份不存在或已过期"}, 404
        path, filename = artifact
        response = send_file(path, as_attachment=True, download_name=filename,
                             mimetype='application/zip', conditional=True)
        response.call_on_close(lambda: lock.__exit__(None, None, None))
        return response
    except Exception:
        lock.__exit__(None, None, None)
        raise


# 目录事件响应
@App.route('/dirlist', methods=['POST'])
@login_required
def dirlist():
    r = ['<ul class="jqueryFileTree" style="display: none;">']
    try:
        r = ['<ul class="jqueryFileTree" style="display: none;">']
        in_dir = request.form.get('dir')
        ft = request.form.get("filter")
        if not in_dir or in_dir == "/":
            if SystemUtils.get_system() == OsType.WINDOWS:
                partitions = SystemUtils.get_windows_drives()
                if partitions:
                    dirs = partitions
                else:
                    dirs = [os.path.join("C:/", f) for f in os.listdir("C:/")]
            else:
                dirs = [os.path.join("/", f) for f in os.listdir("/")]
        else:
            d = os.path.normpath(urllib.parse.unquote(in_dir))
            if not os.path.isdir(d):
                d = os.path.dirname(d)
            dirs = [os.path.join(d, f) for f in os.listdir(d)]
        dirs.sort()
        for ff in dirs:
            f = os.path.basename(ff)
            if not f:
                f = ff
            if os.path.isdir(ff):
                r.append('<li class="directory collapsed"><a rel="%s/">%s</a></li>' % (
                    ff.replace("\\", "/"), f.replace("\\", "/")))
            else:
                if ft != "HIDE_FILES_FILTER":
                    e = os.path.splitext(f)[1][1:]
                    r.append('<li class="file ext_%s"><a rel="%s">%s</a></li>' % (
                        e, ff.replace("\\", "/"), f.replace("\\", "/")))
        r.append('</ul>')
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        r.append('加载路径失败: %s' % str(e))
    r.append('</ul>')
    return make_response(''.join(r), 200)


# 禁止搜索引擎
@App.route('/robots.txt', methods=['GET', 'POST'])
def robots():
    return send_from_directory("", "robots.txt")


# 响应企业微信消息
@App.route('/wechat', methods=['GET', 'POST'])
def wechat():
    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.WX)
    if not interactive_client:
        return make_response("NAStool没有启用微信交互", 200)
    conf = interactive_client.get("config")
    sToken = conf.get('token')
    sEncodingAESKey = conf.get('encodingAESKey')
    sCorpID = conf.get('corpid')
    if not sToken or not sEncodingAESKey or not sCorpID:
        return
    wxcpt = WXBizMsgCrypt(sToken, sEncodingAESKey, sCorpID)
    sVerifyMsgSig = request.args.get("msg_signature")
    sVerifyTimeStamp = request.args.get("timestamp")
    sVerifyNonce = request.args.get("nonce")

    if request.method == 'GET':
        if not sVerifyMsgSig and not sVerifyTimeStamp and not sVerifyNonce:
            return "NAStool微信交互服务正常！<br>微信回调配置步聚：<br>1、在微信企业应用接收消息设置页面生成Token和EncodingAESKey并填入设置->消息通知->微信对应项，打开微信交互开关。<br>2、保存配置，并通过进程或容器管理工具重启本工具。<br>3、在微信企业应用接收消息设置页面输入此地址：http(s)://IP:PORT/wechat（IP、PORT替换为本工具的外网访问地址及端口，需要有公网IP并做好端口转发，最好有域名）。"
        sVerifyEchoStr = request.args.get("echostr")
        log.debug("收到微信验证请求: echostr= %s" % sVerifyEchoStr)
        ret, sEchoStr = wxcpt.VerifyURL(sVerifyMsgSig, sVerifyTimeStamp, sVerifyNonce, sVerifyEchoStr)
        if ret != 0:
            log.error("微信请求验证失败 VerifyURL ret: %s" % str(ret))
        # 验证URL成功，将sEchoStr返回给企业号
        return sEchoStr
    else:
        try:
            sReqData = request.data
            log.debug("收到微信消息：%s" % str(sReqData))
            ret, sMsg = wxcpt.DecryptMsg(sReqData, sVerifyMsgSig, sVerifyTimeStamp, sVerifyNonce)
            if ret != 0:
                log.error("解密微信消息失败 DecryptMsg ret = %s" % str(ret))
                return make_response("ok", 200)
            # 解析XML报文
            """
            1、消息格式：
            <xml>
               <ToUserName><![CDATA[toUser]]></ToUserName>
               <FromUserName><![CDATA[fromUser]]></FromUserName> 
               <CreateTime>1348831860</CreateTime>
               <MsgType><![CDATA[text]]></MsgType>
               <Content><![CDATA[this is a test]]></Content>
               <MsgId>1234567890123456</MsgId>
               <AgentID>1</AgentID>
            </xml>
            2、事件格式：
            <xml>
                <ToUserName><![CDATA[toUser]]></ToUserName>
                <FromUserName><![CDATA[UserID]]></FromUserName>
                <CreateTime>1348831860</CreateTime>
                <MsgType><![CDATA[event]]></MsgType>
                <Event><![CDATA[subscribe]]></Event>
                <AgentID>1</AgentID>
            </xml>            
            """
            dom_tree = xml.dom.minidom.parseString(sMsg.decode('UTF-8'))
            root_node = dom_tree.documentElement
            # 消息类型
            msg_type = DomUtils.tag_value(root_node, "MsgType")
            # 用户ID
            user_id = DomUtils.tag_value(root_node, "FromUserName")
            # 没的消息类型和用户ID的消息不要
            if not msg_type or not user_id:
                log.info("收到微信心跳报文...")
                return make_response("ok", 200)
            # 解析消息内容
            content = ""
            if msg_type == "event":
                # 事件消息
                event_key = DomUtils.tag_value(root_node, "EventKey")
                if event_key:
                    log.info("点击菜单：%s" % event_key)
                    keys = event_key.split('#')
                    if len(keys) > 2:
                        content = ModuleConf.WECHAT_MENU.get(keys[2])
            elif msg_type == "text":
                # 文本消息
                content = DomUtils.tag_value(root_node, "Content", default="")
            if content:
                # 处理消息内容
                WebAction().handle_message_job(msg=content,
                                               in_from=SearchType.WX,
                                               user_id=user_id,
                                               user_name=user_id)
            return make_response(content, 200)
        except BackgroundBusy:
            raise
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            log.error("微信消息处理发生错误：%s - %s" % (str(err), traceback.format_exc()))
            return make_response("ok", 200)


@App.errorhandler(BackgroundBusy)
def background_busy(error):
    return str(error), 503, {"Retry-After": "5"}


async def _handle_webhook(resources, channel, payload):
    # 两个动作独立执行，单方失败不能中断另一方，也不能重放已成功的动作。
    async def notify():
        service = await resources.database(WebhookEvent)
        await service.handle(resources, channel, payload)

    def limit():
        getattr(SpeedLimiter(), channel + "_action")(payload)

    results = await asyncio.gather(notify(), resources.database(limit), return_exceptions=True)
    for action, result in zip(("通知", "限速"), results):
        if isinstance(result, Exception):
            log.error(f"【Webhook】{channel} {action}处理失败：{type(result).__name__}")


def _media_webhook(channel, field=None):
    if not SecurityHelper().check_mediaserver_ip(request.remote_addr):
        log.warn(f"非法IP地址的媒体服务器消息通知：{request.remote_addr}")
        return '不允许的IP地址请求'
    try:
        payload = json.loads(request.form.get(field, "")) if field else request.get_json()
    except ValueError:
        return "无效的 Webhook 数据", 400
    if not isinstance(payload, dict):
        return "无效的 Webhook 数据", 400
    runtime.dispatch(channel, lambda resources: _handle_webhook(resources, channel, payload))
    return 'Ok'


@App.route('/plex', methods=['POST'])
def plex_webhook():
    return _media_webhook("plex", "payload")


@App.route('/jellyfin', methods=['POST'])
def jellyfin_webhook():
    return _media_webhook("jellyfin")


@App.route('/emby', methods=['POST'])
def emby_webhook():
    return _media_webhook("emby", "data")


# Telegram消息响应
@App.route('/telegram', methods=['POST', 'GET'])
def telegram():
    """
    {
        'update_id': ,
        'message': {
            'message_id': ,
            'from': {
                'id': ,
                'is_bot': False,
                'first_name': '',
                'username': '',
                'language_code': 'zh-hans'
            },
            'chat': {
                'id': ,
                'first_name': '',
                'username': '',
                'type': 'private'
            },
            'date': ,
            'text': ''
        }
    }
    """
    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.TG)
    if not interactive_client:
        return 'NAStool未启用Telegram交互'
    msg_json = request.get_json()
    if not SecurityHelper().check_telegram_ip(request.remote_addr):
        log.error("收到来自 %s 的非法Telegram消息：%s" % (request.remote_addr, msg_json))
        return '不允许的IP地址请求'
    if msg_json:
        message = msg_json.get("message", {})
        text = message.get("text")
        user_id = message.get("from", {}).get("id")
        log.info("收到Telegram消息：from=%s, text=%s" % (user_id, text))
        # 获取用户名
        user_name = message.get("from", {}).get("username")
        if text:
            # 检查权限
            if text.startswith("/"):
                if str(user_id) not in interactive_client.get("client").get_admin():
                    Message().send_channel_msg(channel=SearchType.TG,
                                               title="只有管理员才有权限执行此命令",
                                               user_id=user_id)
                    return '只有管理员才有权限执行此命令'
            else:
                if not str(user_id) in interactive_client.get("client").get_users():
                    Message().send_channel_msg(channel=SearchType.TG,
                                             title="你不在用户白名单中，无法使用此机器人",
                                             user_id=user_id)
                    return '你不在用户白名单中，无法使用此机器人'
            WebAction().handle_message_job(msg=text,
                                           in_from=SearchType.TG,
                                           user_id=user_id,
                                           user_name=user_name)
    return 'Ok'


# Synology Chat 消息响应
@App.route('/synology', methods=['POST', 'GET'])
def synology():
    """Synology Chat消息回调。"""
    interactive_client = Message().get_interactive_client(SearchType.SYNOLOGY)
    if not interactive_client:
        return 'NAStool未启用Synology Chat交互'
    msg_data = request.form
    if not SecurityHelper().check_synology_ip(request.remote_addr):
        log.error("收到来自 %s 的非法Synology Chat消息：%s" % (request.remote_addr, msg_data))
        return '不允许的IP地址请求'
    if msg_data:
        token = msg_data.get("token")
        if not interactive_client.get("client").check_token(token):
            log.error("收到来自 %s 的非法Synology Chat消息：token校验不通过！" % request.remote_addr)
            return 'token校验不通过'
        text = msg_data.get("text")
        user_id = int(msg_data.get("user_id"))
        log.info("收到Synology Chat消息：from=%s, text=%s" % (user_id, text))
        user_name = msg_data.get("username")
        if text:
            WebAction().handle_message_job(msg=text,
                                           in_from=SearchType.SYNOLOGY,
                                           user_id=user_id,
                                           user_name=user_name)
    return 'Ok'


# Slack 消息响应
@App.route('/slack', methods=['POST'])
def slack():
    """
    # 消息
    {
        'client_msg_id': '',
        'type': 'message',
        'text': 'hello',
        'user': '',
        'ts': '1670143568.444289',
        'blocks': [{
            'type': 'rich_text',
            'block_id': 'i2j+',
            'elements': [{
                'type': 'rich_text_section',
                'elements': [{
                    'type': 'text',
                    'text': 'hello'
                }]
            }]
        }],
        'team': '',
        'client': '',
        'event_ts': '1670143568.444289',
        'channel_type': 'im'
    }
    # 快捷方式
    {
      "type": "shortcut",
      "token": "XXXXXXXXXXXXX",
      "action_ts": "1581106241.371594",
      "team": {
        "id": "TXXXXXXXX",
        "domain": "shortcuts-test"
      },
      "user": {
        "id": "UXXXXXXXXX",
        "username": "aman",
        "team_id": "TXXXXXXXX"
      },
      "callback_id": "shortcut_create_task",
      "trigger_id": "944799105734.773906753841.38b5894552bdd4a780554ee59d1f3638"
    }
    # 按钮点击
    {
      "type": "block_actions",
      "team": {
        "id": "T9TK3CUKW",
        "domain": "example"
      },
      "user": {
        "id": "UA8RXUSPL",
        "username": "jtorrance",
        "team_id": "T9TK3CUKW"
      },
      "api_app_id": "AABA1ABCD",
      "token": "9s8d9as89d8as9d8as989",
      "container": {
        "type": "message_attachment",
        "message_ts": "1548261231.000200",
        "attachment_id": 1,
        "channel_id": "CBR2V3XEX",
        "is_ephemeral": false,
        "is_app_unfurl": false
      },
      "trigger_id": "12321423423.333649436676.d8c1bb837935619ccad0f624c448ffb3",
      "client": {
        "id": "CBR2V3XEX",
        "name": "review-updates"
      },
      "message": {
        "bot_id": "BAH5CA16Z",
        "type": "message",
        "text": "This content can't be displayed.",
        "user": "UAJ2RU415",
        "ts": "1548261231.000200",
        ...
      },
      "response_url": "https://hooks.slack.com/actions/AABA1ABCD/1232321423432/D09sSasdasdAS9091209",
      "actions": [
        {
          "action_id": "WaXA",
          "block_id": "=qXel",
          "text": {
            "type": "plain_text",
            "text": "View",
            "emoji": true
          },
          "value": "click_me_123",
          "type": "button",
          "action_ts": "1548426417.840180"
        }
      ]
    }
    """
    # 只有本地转发请求能访问
    if not SecurityHelper().check_slack_ip(request.remote_addr):
        log.warn(f"非法IP地址的Slack消息通知：{request.remote_addr}")
        return '不允许的IP地址请求'

    # 当前在用的交互渠道
    interactive_client = Message().get_interactive_client(SearchType.SLACK)
    if not interactive_client:
        return 'NAStool未启用Slack交互'
    msg_json = request.get_json()
    if msg_json:
        if msg_json.get("type") == "message":
            channel = msg_json.get("client")
            text = msg_json.get("text")
            username = ""
        elif msg_json.get("type") == "block_actions":
            channel = msg_json.get("client", {}).get("id")
            text = msg_json.get("actions")[0].get("value")
            username = msg_json.get("user", {}).get("name")
        elif msg_json.get("type") == "event_callback":
            channel = msg_json.get("event", {}).get("client")
            text = re.sub(r"<@[0-9A-Z]+>", "", msg_json.get("event", {}).get("text"), flags=re.IGNORECASE).strip()
            username = ""
        elif msg_json.get("type") == "shortcut":
            channel = ""
            text = msg_json.get("callback_id")
            username = msg_json.get("user", {}).get("username")
        else:
            return "Error"
        WebAction().handle_message_job(msg=text,
                                       in_from=SearchType.SLACK,
                                       user_id=channel,
                                       user_name=username)
    return "Ok"


# Jellyseerr、Overseerr 订阅接口
@App.route('/subscribe', methods=['POST', 'GET'])
@require_auth
def subscribe():
    """
    {
        "notification_type": "{{notification_type}}",
        "event": "{{event}}",
        "subject": "{{subject}}",
        "message": "{{message}}",
        "image": "{{image}}",
        "{{media}}": {
            "media_type": "{{media_type}}",
            "tmdbId": "{{media_tmdbid}}",
            "tvdbId": "{{media_tvdbid}}",
            "status": "{{media_status}}",
            "status4k": "{{media_status4k}}"
        },
        "{{request}}": {
            "request_id": "{{request_id}}",
            "requestedBy_email": "{{requestedBy_email}}",
            "requestedBy_username": "{{requestedBy_username}}",
            "requestedBy_avatar": "{{requestedBy_avatar}}"
        },
        "{{issue}}": {
            "issue_id": "{{issue_id}}",
            "issue_type": "{{issue_type}}",
            "issue_status": "{{issue_status}}",
            "reportedBy_email": "{{reportedBy_email}}",
            "reportedBy_username": "{{reportedBy_username}}",
            "reportedBy_avatar": "{{reportedBy_avatar}}"
        },
        "{{comment}}": {
            "comment_message": "{{comment_message}}",
            "commentedBy_email": "{{commentedBy_email}}",
            "commentedBy_username": "{{commentedBy_username}}",
            "commentedBy_avatar": "{{commentedBy_avatar}}"
        },
        "{{extra}}": []
    }
    """
    req_json = request.get_json()
    if not req_json:
        return make_response("非法请求！", 400)
    notification_type = req_json.get("notification_type")
    if notification_type not in ["MEDIA_APPROVED", "MEDIA_AUTO_APPROVED"]:
        return make_response("ok", 200)
    subject = req_json.get("subject")
    media_type = MediaType.MOVIE if req_json.get("media", {}).get("media_type") == "movie" else MediaType.TV
    tmdbId = req_json.get("media", {}).get("tmdbId")
    if not media_type or not tmdbId or not subject:
        return make_response("请求参数不正确！", 500)
    # 添加订阅
    code = 0
    msg = "ok"
    meta_info = MetaInfo(title=subject, mtype=media_type)
    if media_type == MediaType.MOVIE:
        code, msg, meta_info = Subscribe().add_rss_subscribe(mtype=media_type,
                                                             name=meta_info.get_name(),
                                                             year=meta_info.year,
                                                             mediaid=tmdbId)
        meta_info.user_name = req_json.get("request", {}).get("requestedBy_username")
        Message().send_rss_success_message(in_from=SearchType.API,
                                           media_info=meta_info)
    else:
        seasons = []
        for extra in req_json.get("extra", []):
            if extra.get("name") == "Requested Seasons":
                seasons = [int(str(sea).strip()) for sea in extra.get("value").split(", ") if str(sea).isdigit()]
                break
        for season in seasons:
            code, msg, meta_info = Subscribe().add_rss_subscribe(mtype=media_type,
                                                                 name=meta_info.get_name(),
                                                                 year=meta_info.year,
                                                                 mediaid=tmdbId,
                                                                 season=season)
            Message().send_rss_success_message(in_from=SearchType.API,
                                               media_info=meta_info)
    if code == 0:
        return make_response("ok", 200)
    else:
        return make_response(msg, 500)


# 备份配置文件
@App.route('/backup', methods=['POST'])
@login_required
def backup():
    """旧端点只导出设置；完整业务数据库必须使用 /api/v1/database/backups。"""
    if str(current_user.get_id()) != "0":
        return make_response("仅管理员可以备份设置", 403)
    if not _is_same_origin_request():
        return make_response("备份请求缺少有效的同源来源信息", 403)
    try:
        config_path = Path(Config().get_config_path())
        archive_data = io.BytesIO()
        with zipfile.ZipFile(archive_data, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(config_path / 'config.yaml', 'config.yaml')
            category_path = config_path / 'default-category.yaml'
            if category_path.is_file():
                archive.write(category_path, 'default-category.yaml')
            archive.writestr('backup-format.json', json.dumps({
                'format': 'nastools-settings-only', 'format_version': 1,
                'database_included': False,
            }, ensure_ascii=False, sort_keys=True))
        archive_data.seek(0)
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        return make_response("创建备份失败", 400)
    return send_file(archive_data, mimetype='application/zip', as_attachment=True,
                     download_name=f"nastools-settings-{time.strftime('%Y%m%d%H%M%S')}.zip")


# 上传文件到服务器
@App.route('/upload', methods=['POST'])
@login_required
def upload():
    file_path = None
    try:
        files = request.files.get('file')
        if not files or not files.filename:
            return {"code": 1, "msg": "请选择文件", "filepath": ""}, 400
        filename = files.filename
        if (filename != os.path.basename(filename) or filename in {".", ".."}
                or any(char in filename for char in ("/", "\\", "\x00"))):
            return {"code": 1, "msg": "文件名无效", "filepath": ""}, 400
        if request.content_length and request.content_length > 100 * 1024 * 1024:
            return {"code": 1, "msg": "上传文件不能超过 100 MiB", "filepath": ""}, 413
        temp_path = Path(Config().get_temp_path())
        temp_path.mkdir(parents=True, exist_ok=True)
        file_path = temp_path / filename
        if os.path.lexists(file_path):
            if not stat.S_ISREG(os.lstat(file_path).st_mode):
                return {"code": 1, "msg": "目标文件已存在且不是普通文件", "filepath": ""}, 400
            os.unlink(file_path)
        size = 0
        with file_path.open('xb') as destination:
            while True:
                chunk = files.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 100 * 1024 * 1024:
                    raise ValueError("上传文件不能超过 100 MiB")
                destination.write(chunk)
            destination.flush()
            os.fsync(destination.fileno())
        return {"code": 0, "filepath": str(file_path)}
    except Exception as e:
        ExceptionUtils.exception_traceback(e)
        if file_path is not None:
            try:
                os.unlink(file_path)
            except OSError:
                pass
        return {"code": 1, "msg": str(e), "filepath": ""}


@App.route('/rss_import_upload', methods=['POST'])
@login_required
def rss_import_upload():
    """上传订阅导入文件；与通用上传接口隔离，避免使用用户提供的文件名。"""
    file = request.files.get('file')
    if not file or not file.filename:
        return {"code": 1, "msg": "请选择 Excel 文件"}
    if not file.filename.lower().endswith('.xlsx'):
        return {"code": 1, "msg": "仅支持 .xlsx 格式的 Excel 文件"}
    if request.content_length and request.content_length > 15 * 1024 * 1024:
        return {"code": 1, "msg": "Excel 文件不能超过 15 MB"}
    try:
        temp_path = Path(Config().get_temp_path())
        temp_path.mkdir(parents=True, exist_ok=True)
        file_path = temp_path / ('rss-import-%s.xlsx' % uuid.uuid4().hex)
        file.save(str(file_path))
        return {"code": 0, "filepath": str(file_path)}
    except Exception as error:
        ExceptionUtils.exception_traceback(error)
        return {"code": 1, "msg": "上传 Excel 文件失败"}


@App.route('/rss_import_template', methods=['GET'])
@login_required
def rss_import_template():
    rss_type = request.args.get('type', 'MOV')
    if rss_type not in ('MOV', 'TV'):
        return make_response('订阅类型无效', 400)
    filename = '电视剧订阅导入模板.xlsx' if rss_type == 'TV' else '电影订阅导入模板.xlsx'
    return send_file(
        io.BytesIO(WebAction.get_rss_import_template(rss_type)),
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@App.route('/rss_import_errors/<job_id>.xlsx', methods=['GET'])
@login_required
def rss_import_errors(job_id):
    workbook = WebAction.get_rss_import_error_xlsx(job_id)
    if not workbook:
        return make_response('没有可导出的错误数据，任务可能已过期', 404)
    return send_file(
        io.BytesIO(workbook),
        as_attachment=True,
        download_name='订阅导入错误数据.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@App.route('/ai_recognition_export.xlsx', methods=['GET'])
@login_required
def ai_recognition_export():
    """导出 AI 识别核对记录。"""
    workbook = WebAction.get_ai_recognition_xlsx(request.args.get('title', ''))
    return send_file(
        io.BytesIO(workbook),
        as_attachment=True,
        download_name='AI识别核对记录.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


def _recognition_export_extra_filters():
    """Validate native UI filters before opening a streaming export response."""
    from app.media.recognition.query_service import HistoryQuery
    values = {}
    if "type" in request.args:
        values["type"] = request.args["type"]
    if "cache_hit" in request.args:
        raw = request.args["cache_hit"]
        if raw not in {"true", "false"}:
            raise ValueError("缓存筛选必须为 true 或 false")
        values["cache_hit"] = raw == "true"
    for key in ("duration_min_ms", "duration_max_ms"):
        if key in request.args:
            values[key] = float(request.args[key])
    HistoryQuery().conditions("0", values)
    return values


@App.route('/recognition_export.jsonl', methods=['GET'])
@login_required
def recognition_export_jsonl():
    """Stream the complete five-part recognition records as JSONL."""
    created_from = request.args.get("created_from", "")
    created_to = request.args.get("created_to", "")
    try:
        if created_from:
            datetime.datetime.strptime(created_from, "%Y-%m-%d")
        if created_to:
            datetime.datetime.strptime(created_to, "%Y-%m-%d")
    except ValueError:
        return make_response("日期筛选格式应为 YYYY-MM-DD", 400)
    data = {
        "title": request.args.get("title", ""),
        "source": request.args.get("source", ""),
        "status": request.args.get("status", ""),
        "provider_id": request.args.get("provider_id", ""),
        "action_type": request.args.get("action_type", ""),
        "reason": request.args.get("reason", ""),
        "created_from": created_from,
        "created_to": created_to,
    }
    try:
        data.update(_recognition_export_extra_filters())
    except ValueError:
        return make_response("识别导出筛选条件无效", 400)
    response = Response(
        stream_with_context(WebAction.iter_recognition_jsonl(**data)),
        mimetype="application/x-ndjson",
    )
    response.headers["Content-Disposition"] = "attachment; filename=recognition-records.jsonl"
    return response


@App.route('/recognition_export.xlsx', methods=['GET'])
@login_required
def recognition_export_xlsx():
    """Export the same filtered recognition snapshot in a disk-backed workbook."""
    created_from = request.args.get("created_from", "")
    created_to = request.args.get("created_to", "")
    try:
        if created_from:
            datetime.datetime.strptime(created_from, "%Y-%m-%d")
        if created_to:
            datetime.datetime.strptime(created_to, "%Y-%m-%d")
    except ValueError:
        return make_response("日期筛选格式应为 YYYY-MM-DD", 400)
    data = {
        "title": request.args.get("title", ""),
        "source": request.args.get("source", ""),
        "status": request.args.get("status", ""),
        "provider_id": request.args.get("provider_id", ""),
        "action_type": request.args.get("action_type", ""),
        "reason": request.args.get("reason", ""),
        "created_from": created_from,
        "created_to": created_to,
    }
    try:
        data.update(_recognition_export_extra_filters())
    except ValueError:
        return make_response("识别导出筛选条件无效", 400)
    return send_file(
        WebAction.get_recognition_xlsx(**data),
        as_attachment=True,
        download_name="媒体识别记录.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# base64 模板过滤器
@App.template_filter('b64encode')
def b64encode(s):
    return base64.b64encode(s.encode()).decode()


# split 模板过滤器
@App.template_filter('split')
def split(string, char, pos):
    return string.split(char)[pos]


@App.route('/img')
@login_required
def Img():
    """
    图片中换服务
    """
    url = request.args.get('url')
    if not url:
        return make_response("参数错误", 400)
    # 计算Etag
    etag = hashlib.sha256(url.encode('utf-8')).hexdigest()
    # 检查协商缓存
    if_none_match = request.headers.get('If-None-Match')
    if if_none_match and if_none_match == etag:
        return make_response('', 304)
    # 获取图片数据
    response = Response(
        WebUtils.request_cache(url),
        mimetype='image/jpeg'
    )
    response.headers.set('Cache-Control', 'max-age=604800')
    response.headers.set('Etag', etag)
    return response
