"""仅供管理员网页会话使用的管理接口。"""
import re
import secrets
import time
from flask import Blueprint, request, session
from app.mcp.access import SCOPES, TOOL_SCOPES, active, audit, issue, public, transaction, validate_scopes
from app.db.models import McpService, McpToken, McpAudit
from web.browser_security import BrowserAPIError, session_route

routes = Blueprint("mcp_admin", __name__)


def expiration(days, now):
    if type(days) is not int or not 0 <= days <= 365:
        raise ValueError("有效期为 1 至 365 天或长期（0）")
    return now + days * 86400 if days else 0


@routes.after_request
def no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@routes.errorhandler(BrowserAPIError)
def denied(error):
    return {"message": error.message}, error.status


@routes.route("", methods=["GET", "POST"], strict_slashes=False)
@session_route(administrator=True)
def manage():
    from app.mcp import plan as mcp_plan, batch as mcp_batch
    from app.mcp.server import running, refresh_now
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    local = request.host.split(":")[0] in ("localhost", "127.0.0.1")
    if scheme != "https" and not (local and scheme == "http"):
        return {"message": "请通过 HTTPS 站点管理 MCP。反向代理需传递原始 Host 和 X-Forwarded-Proto。"}, 403
    if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]{1,5})?", request.host):
        return {"message": "请使用有效的站点域名"}, 400
    origin = f"{scheme}://{request.host.lower()}"
    if request.method == "GET":
        csrf = session.setdefault("mcp_csrf", secrets.token_hex(24))
        with transaction(read_only=True) as db:
            service = db.get(McpService, 1)
            tokens = db.query(McpToken).order_by(McpToken.created.desc()).all()
            logs = db.query(McpAudit).order_by(McpAudit.id.desc()).limit(50)
            return dict(enabled=bool(service and service.enabled), running=running(),
                        origin=service.origin if service else origin, current=origin,
                        csrf=csrf, roots=mcp_plan.roots(), batches=mcp_batch.pending(), scopes=SCOPES, tools=TOOL_SCOPES, tokens=[public(t) for t in tokens],
                        logs=[dict(id=e.request_id, token=e.token_id, action=e.action,
                                   result=e.result, time=e.created) for e in logs])
    if not session.get("mcp_csrf") or not secrets.compare_digest(
            request.headers.get("X-MCP-CSRF", ""), session["mcp_csrf"]):
        return {"message": "会话已变化，请刷新页面"}, 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"message": "请求格式无效"}, 400
    action = data.get("action")
    now = int(time.time())
    try:
        with transaction() as db:
            if action in ("enable", "disable"):
                db.merge(McpService(id=1, origin=origin, enabled=int(action == "enable")))
                audit(db, "启用服务" if action == "enable" else "停用服务", "成功")
            elif action in ("approve_batch", "cancel_batch", "pause_batch"):
                owner = mcp_batch.decide(data.get("id"), action)
                verb = {"approve_batch": "批准", "cancel_batch": "取消", "pause_batch": "暂停"}[action]
                audit(db, verb + "整理批次", "成功", owner)
            elif action == "grant_root":
                key = data.get("owner")
                token = db.get(McpToken, key) if isinstance(key, str) else None
                if (not active(token)
                        or "organize:preview" not in token.scopes.split(",")):
                    raise ValueError("请选择有整理预览权限的有效令牌")
                mcp_plan.grant_paths(key, [data.get("path")], "organize:write" in token.scopes.split(","))
                audit(db, "授权整理来源", "成功", key)
            elif action == "revoke_root":
                with mcp_plan.store(True) as plans:
                    plans.execute("DELETE FROM mcp_roots WHERE id=?", (data.get("id"),))
                audit(db, "取消目录授权", "成功")
            elif action == "create":
                scopes = data.get("scopes")
                expires = expiration(data.get("days", 30), now)
                key, secret = issue(db, data.get("name"), scopes, expires)
                if "organize:preview" in scopes:
                    mcp_plan.grant_paths(key, data.get("paths"), "organize:write" in scopes)
                return {"secret": secret}
            elif action in ("rotate", "revoke", "restrict", "update"):
                key = data.get("id")
                if not isinstance(key, str):
                    raise ValueError("令牌编号无效")
                token = db.get(McpToken, key, with_for_update=True)
                if not token or token.owner != "0" or token.revoked:
                    raise ValueError("该令牌已撤销或不存在")
                if not active(token) and action != "revoke" and not (action == "update" and "days" in data):
                    raise ValueError("该令牌已失效")
                scopes = token.scopes.split(",")
                if action in ("update", "restrict"):
                    new = data.get("scopes", scopes)
                    validate_scopes(new)
                    if action == "restrict" and not set(new).issubset(scopes):
                        raise ValueError("旧版接口只能收窄权限")
                    expires = token.expires
                    if action == "update" and "days" in data:
                        expires = expiration(data["days"], now)
                    changed = db.query(McpToken).filter_by(
                        id=key, revoked=None, scopes=token.scopes, expires=token.expires
                    ).update({"scopes": ",".join(sorted(set(new))), "expires": expires})
                    if not changed:
                        raise ValueError("令牌已变化，请刷新页面")
                    if "organize:preview" in new:
                        roots = mcp_plan.roots(key)
                        writable = "organize:write" in new
                        if not roots and ("organize:preview" not in scopes or data.get("paths") or writable):
                            mcp_plan.grant_paths(key, data.get("paths"), writable)
                        elif roots and writable and "organize:write" not in scopes:
                            mcp_plan.check_writable(key)
                    audit(db, "修改令牌", "成功", key)
                else:
                    changed = db.query(McpToken).filter_by(id=key, revoked=None, scopes=token.scopes).update({"revoked": now})
                    if not changed:
                        raise ValueError("令牌已失效")
                    audit(db, "轮换令牌" if action == "rotate" else "撤销令牌", "成功", key)
                    if action == "rotate":
                        new_key, secret = issue(db, token.name, scopes, token.expires)
                        if "organize:preview" in scopes:
                            mcp_plan.copy_roots(key, new_key)
                        return {"secret": secret}
            elif action == "refresh":
                refresh_now()
            elif action == "report":
                from app.mcp.subscription_watch import report
                days, cursor = data.get("days", 30), data.get("cursor", 0)
                if type(days) is not int or not 1 <= days <= 3650 or type(cursor) is not int or cursor < 0:
                    raise ValueError("天数或分页参数无效")
                return report(days=days, cursor=cursor, group=data.get("group"))
            else:
                raise ValueError("不支持的操作")
        return {"ok": True}
    except ValueError as error:
        return {"message": str(error)}, 400
