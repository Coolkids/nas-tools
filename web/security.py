import datetime
import secrets

import jwt

from app.utils import TokenCache
from config import Config


def check_api_key(header):
    parts = header.split()
    key = Config().get_config("security").get("api_key")
    if not parts or not key or not secrets.compare_digest(parts[-1].encode(), key.encode()):
        return {"code": 401, "success": False, "message": "安全认证未通过，请检查ApiKey"}


def require_auth(func):
    func.authorize = check_api_key
    return func


def generate_access_token(username: str, algorithm: str = 'HS256', exp: float = 2):
    """
    生成access_token
    :param username: 用户名(自定义部分)
    :param algorithm: 加密算法
    :param exp: 过期时间，默认2小时
    :return:token
    """

    now = datetime.datetime.utcnow()
    exp_datetime = now + datetime.timedelta(hours=exp)
    access_payload = {
        'exp': exp_datetime,
        'iat': now,
        'username': username
    }
    access_token = jwt.encode(access_payload,
                              Config().get_config("security").get("api_key"),
                              algorithm=algorithm)
    return access_token


def __decode_auth_token(token: str, algorithms='HS256'):
    """
    解密token
    :param token:token字符串
    :return: 是否有效，playload
    """
    key = Config().get_config("security").get("api_key")
    try:
        payload = jwt.decode(token,
                             key=key,
                             algorithms=algorithms)
    except jwt.ExpiredSignatureError:
        return False, jwt.decode(token,
                                 key=key,
                                 algorithms=algorithms,
                                 options={'verify_exp': False})
    except (jwt.DecodeError, jwt.InvalidTokenError, jwt.ImmatureSignatureError):
        return False, {}
    else:
        return True, payload


def identify(auth_header: str):
    """
    用户鉴权，返回是否有效、用户名
    """
    flag = False
    if auth_header:
        flag, payload = __decode_auth_token(auth_header)
        if payload:
            return flag, payload.get("username") or ""
    return flag, ""


def check_token(header):
    denied = {"code": 403, "success": False, "message": "安全认证未通过，请检查Token"}
    parts = header.split()
    if len(parts) != 1 and not (len(parts) == 2 and parts[0].lower() == "bearer"):
        return denied
    token = parts[-1]
    latest = TokenCache.get(token)
    if not latest:
        return denied
    valid, username = identify(latest)
    if not username:
        return denied
    if not valid:
        TokenCache.set(token, generate_access_token(username))


def login_required(func):
    func.authorize = check_token
    return func
