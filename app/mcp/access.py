"""内置 MCP 的认证、授权和审计，独立于浏览器与旧 API 密钥。"""
import hashlib
import hmac
import re
import secrets
import time
import uuid
from contextlib import contextmanager

from app.db import DATABASE, close_db
from app.db.models import McpService, McpToken, McpAudit

SCOPES = {"organize:write": "执行媒体整理", "organize:attachments": "处理同名附件",
          "organize:preview": "扫描授权目录和审核整理清单", "status:read": "查看服务状态", "subscriptions:read": "查询作品及订阅、预览搜索词",
          "subscriptions:add": "添加电影和剧集订阅"}

TOOL_SCOPES = {
    "organize_plans": "organize:preview",
    "organize_sidecars": "organize:attachments",
    "organize_next": "organize:write",
    "organize_request": "organize:write",
    "organize_execute": "organize:write",
    "organize_attachment": "organize:attachments",
    "organize_roots": "organize:preview",
    "organize_scan": "organize:preview",
    "organize_page": "organize:preview",
    "organize_review": "organize:preview",
    "service_status": "status:read",
    "subscription_stale": "subscriptions:read",
    "media_search": "subscriptions:read",
    "subscription_sites": "subscriptions:read",
    "subscription_preview": "subscriptions:read",
    "subscription_add": "subscriptions:add",
}


@contextmanager
def transaction(*, read_only=False):
    try:
        context = DATABASE.read_transaction if read_only else DATABASE.transaction
        with context() as session:
            yield session
    finally:
        close_db()


def audit(session, action, result, token_id=None, request_id=None):
    session.add(McpAudit(request_id=request_id or uuid.uuid4().hex, action=action,
                         token_id=token_id, result=result, created=int(time.time())))
    # 只保留最近约两千条事件。
    if secrets.randbelow(64) == 0:
        oldest = session.query(McpAudit.id).order_by(McpAudit.id.desc()).offset(1999).first()
        if oldest:
            session.query(McpAudit).filter(McpAudit.id < oldest[0]).delete()


def active(token):
    # 到期时间为 0 表示长期有效，撤销和轮换仍立即生效。
    return bool(token and token.owner == "0" and not token.revoked
                and (token.expires == 0 or token.expires > time.time()))


def public(token):
    return dict(id=token.id, name=token.name, scopes=token.scopes.split(","),
                expires=token.expires, created=token.created, last_used=token.last_used,
                revoked=token.revoked)


def validate_scopes(scopes):
    if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) and s in SCOPES for s in scopes):
        raise ValueError("请至少选择一项有效权限")
    if "organize:attachments" in scopes and "organize:write" not in scopes:
        raise ValueError("附件操作需要整理写入权限")
    if "organize:write" in scopes and "organize:preview" not in scopes:
        raise ValueError("整理写入需要预览权限")
    if "subscriptions:add" in scopes and "subscriptions:read" not in scopes:
        raise ValueError("添加订阅需要同时授权查询及预览")


def issue(session, name, scopes, expires):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
        raise ValueError("令牌名称应为 1 至 60 个字符")
    validate_scopes(scopes)
    key = secrets.token_hex(10)
    value = f"nt_{key}.{secrets.token_urlsafe(32)}"
    token = McpToken(id=key, name=name.strip(), owner="0", created=int(time.time()), expires=expires,
                     scopes=",".join(sorted(set(scopes))), digest=hashlib.sha256(value.encode()).hexdigest())
    session.add(token)
    audit(session, "签发令牌", "成功", key)
    return key, value


def authorize(origin, credential):
    with transaction(read_only=True) as session:
        return authorize_in_session(session, origin, credential)


def authorize_in_session(session, origin, credential, lock=False):
    """写入时在同一事务内复核服务、令牌及权限，避免嵌套事务。"""
    service = session.get(McpService, 1)
    if not service or not service.enabled:
        return 404, None, ()
    if service.origin != origin:
        return 403, None, ()
    match = re.fullmatch(r"Bearer (nt_([a-f0-9]{20})\.[a-zA-Z0-9_-]{43})", credential)
    token = session.get(McpToken, match[2], with_for_update=lock) if match else None
    if not active(token) or not hmac.compare_digest(
            token.digest, hashlib.sha256(match[1].encode()).hexdigest()):
        return 401, None, ()
    scopes = (token.scopes or "").split(",")
    try:
        validate_scopes(scopes)
    except ValueError:
        return 403, None, ()
    return 200, token.id, scopes
