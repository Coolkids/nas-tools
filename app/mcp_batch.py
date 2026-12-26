"""锁定清单后按管理员批准的具体文件执行，任何未决操作都不自动重试。"""
import hashlib
import json
import os
import shutil
import time
from enum import Enum
from pathlib import Path
from typing import Literal
from uuid import uuid4

from mcp_types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, StrictInt

from app.mcp_plan import (Candidate, Review, Rule, access, checked, fingerprint, libraries,
                          permission, store, verify)
from app.transfer_tasks import executor, reserve
from app.utils.system_utils import SystemUtils
from config import RMT_SUBEXT

WRITE = "organize:write"
EXTRA = "organize:attachments"


class Origin(Enum):
    MCP = "MCP 整理"


class Attachment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    action: Literal["copy", "move", "quarantine", "restore"]
    destination: str | None = None


def receipt(db, batch):
    row = db.execute("SELECT id,plan,state,version,scope FROM mcp_batches WHERE id=?", (batch,)).fetchone()
    return dict(**dict(row), items=[dict(r) for r in db.execute(
        "SELECT file,source,target,mode,size,state,message FROM mcp_actions WHERE batch=? ORDER BY rowid", (batch,))])


def pending():
    with store() as db:
        return [dict(**receipt(db, r["id"]), owner=r["owner"]) for r in db.execute(
            """SELECT id,owner FROM mcp_batches WHERE state IN ('waiting','approved','running')
               ORDER BY rowid LIMIT 20""")]


def decide(batch, approve):
    with store(True) as db:
        row = db.execute("SELECT * FROM mcp_batches WHERE id=?", (batch,)).fetchone()
        if not row or row["state"] not in (("waiting",) if approve else ("waiting", "approved", "running")):
            raise Review("批次状态已变化，请刷新")
        if approve:
            access(db, {"key": row["owner"]}, row["plan"])
            db.execute("UPDATE mcp_batches SET state='approved',approved=? WHERE id=?", (time.time(), batch))
        else:
            db.execute("UPDATE mcp_batches SET state='cancelled' WHERE id=?", (batch,))
            db.execute("UPDATE mcp_actions SET state='cancelled' WHERE batch=? AND state='queued'", (batch,))


def attachment_paths(root, main, request, db, plan):
    name = request.name
    allowed = {*RMT_SUBEXT, ".txt", ".nfo", ".jpg", ".png", ".vtt", ".sup", ".smi"}
    if not name or Path(name).name != name or name.startswith(".") or Path(name).suffix.lower() not in allowed:
        raise Review("只允许指定同目录的单个字幕、图片或资料文件名")
    if request.action == "restore":
        old = db.execute("""SELECT a.* FROM mcp_actions a JOIN mcp_batches b ON b.id=a.batch
            WHERE b.plan=? AND a.file=? AND a.mode='QUARANTINE' AND a.state='done' AND a.target=?""",
            (plan, main["id"], str(root / ".mcp-quarantine" / name))).fetchone()
        if not old:
            raise Review("未找到对应的隔离回执")
        source, target = Path(old["target"]), Path(old["source"])
        if fingerprint(source) != old["after_stamp"]:
            raise Review("隔离文件发生变化")
    else:
        main_path = root / main["path"]
        if not (name.startswith(main_path.stem + ".") or name.startswith(main_path.stem + " ")):
            raise Review("仅允许与已完成主片同名的关联附件")
        source = main_path.with_name(name)
        if request.action == "quarantine":
            target = root / ".mcp-quarantine" / (uuid4().hex + source.suffix)
        else:
            if not request.destination or Path(request.destination).is_absolute():
                raise Review("请指定授权目录内的相对目标文件名")
            target = root / request.destination
            if target.suffix.lower() != source.suffix.lower() or any(
                    p.startswith(".") for p in Path(request.destination).parts):
                raise Review("禁止变更附件类型或指定隐藏目录")
    check_extra(root, source, target)
    return source, target, request.action.upper()


def check_extra(root, source, target):
    for path in (source, target):
        checked(path, root)
        if any(path.is_relative_to(lib) for lib in libraries()):
            raise Review("禁止操作媒体库内的其他文件")
    if not source.is_file() or source.stat().st_nlink != 1:
        raise Review("附件不可用或存在其他硬链接")


def propose(client, plan, version, ids, nonce, attachment=None):
    scope = EXTRA if attachment else WRITE
    permission(client, scope)
    if not 1 <= len(nonce) <= 96 or not ids or len(set(ids)) != len(ids):
        raise Review("请提供唯一请求号和不重复的文件编号")
    digest = hashlib.sha256(json.dumps([plan, version, ids, attachment and attachment.model_dump()],
                                       sort_keys=True).encode()).hexdigest()
    with store(True) as db:
        old = db.execute("SELECT * FROM mcp_batches WHERE owner=? AND nonce=?", (client["key"], nonce)).fetchone()
        if old:
            if old["digest"] != digest:
                raise Review("请求号已用于其他操作")
            access(db, client, plan)
            return receipt(db, old["id"])
        row = access(db, client, plan)
        if row["state"] not in ("scanned", "sealed") or row["version"] != version:
            raise Review("请核对清单版本")
        if db.execute("SELECT 1 FROM mcp_files WHERE plan=? AND status='pending'", (plan,)).fetchone():
            raise Review("尚未审核完整清单，无法排除跨页冲突")
        if db.execute("""SELECT 1 FROM mcp_batches WHERE plan=? AND state IN ('waiting','approved','running')""",
                      (plan,)).fetchone():
            raise Review("当前清单已有未结束的批次")
        root = Path(row["path"])
        batch = uuid4().hex
        total = 0
        if len(ids) > (1 if attachment else 10):
            raise Review("试批最多 10 个主媒体，附件须单独授权")
        for fid in ids:
            f = db.execute("SELECT * FROM mcp_files WHERE plan=? AND id=?", (plan, fid)).fetchone()
            if not f or f["status"] != ("done" if attachment else "ready"):
                raise Review("主媒体状态不符合要求")
            if attachment:
                source, target, mode = attachment_paths(root, f, attachment, db, plan)
                stamp = fingerprint(source)
            else:
                evidence = json.loads(f["evidence"])
                source = checked(root / f["path"], root)
                target = Path(evidence["target"])
                mode, stamp = evidence["mode"], f["stamp"]
            if fingerprint(source) != stamp or os.path.lexists(target):
                raise Review("来源或目标已变化")
            size = source.stat().st_size
            total += size
            db.execute("""INSERT INTO mcp_actions(batch,file,source,target,mode,stamp,size,state)
                          VALUES(?,?,?,?,?,?,?,'queued')""", (batch, fid, str(source), str(target), mode, stamp, size))
        if total > 50 * 1024**3 and len(ids) > 1:
            raise Review("试批超过 50 GiB，大件请单独提交")
        db.execute("UPDATE mcp_plans SET state='sealed' WHERE id=?", (plan,))
        db.execute("""INSERT INTO mcp_batches(id,plan,version,owner,nonce,digest,scope,state)
                      VALUES(?,?,?,?,?,?,?,'waiting')""", (batch, plan, version, client["key"], nonce, digest, scope))
        return receipt(db, batch)


def operate(source, target, mode, size):
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode in ("MOVE", "QUARANTINE", "RESTORE"):
        code, _ = SystemUtils.move(str(source), str(target))
        if code:
            raise Review("系统拒绝防覆盖移动，未改用其他方式")
    elif mode == "LINK":
        os.link(source, target)
    elif mode == "SOFTLINK":
        os.symlink(source, target)
    elif mode == "COPY":
        if shutil.disk_usage(target.parent).free < size:
            raise Review("目标空间不足")
        with source.open("rb") as inp, target.open("xb") as out:
            shutil.copyfileobj(inp, out, 1024 * 1024)
    else:
        raise Review("不支持该模式")
    if target.stat().st_size != size:
        raise Review("目标大小不符，需要人工核对")


def run_item(client, batch, action):
    from app.db import close_db
    from app.utils.types import RmtMode
    source, target = Path(action["source"]), Path(action["target"])
    params = (batch["id"], action["file"])
    started = False
    message = ""
    after = None
    status = "failed"
    try:
        permission(client, batch["scope"])
        with store(True) as db:
            row = access(db, client, batch["plan"])
            file = db.execute("SELECT * FROM mcp_files WHERE id=?", (action["file"],)).fetchone()
            root = Path(row["path"])
            checked(source, root)
            for path in (source, target):
                reserve(db, batch["id"], str(path), False)
        if fingerprint(source) != action["stamp"]:
            raise Review("来源发生变化")
        if batch["scope"] == WRITE:
            if file["status"] != "ready":
                raise Review("清单条目不再可执行")
            old = json.loads(file["evidence"])
            fresh, transfer, meta = verify(source, Path(file["path"]), Candidate(**old["input"]),
                                           Rule(**old["rule"]) if old["rule"] else None, execution=True)
            if any(old.get(k) != v for k, v in fresh.items() if k != "reviewed"):
                raise Review("配置或审核结果变化，请重新预览")
        else:
            check_extra(root, source, target)
        permission(client, batch["scope"])
        with store(True) as db:
            access(db, client, batch["plan"])
            state = db.execute("SELECT state FROM mcp_batches WHERE id=?", (batch["id"],)).fetchone()[0]
            if state != "running":
                return
            if fingerprint(checked(source, root)) != action["stamp"] or os.path.lexists(checked(target)):
                raise Review("操作前路径已变化")
            db.execute("UPDATE mcp_actions SET state='applying' WHERE batch=? AND file=?", params)
        started = True
        operate(source, target, action["mode"], action["size"])
        after = fingerprint(target)
        status = "done"
        if batch["scope"] == WRITE:
            try:
                transfer.dbhelper.insert_transfer_history(Origin.MCP, RmtMode[action["mode"]], str(source),
                                                          str(target), fresh["library"], meta)
            except Exception:
                message = "转移成功，历史记录需核对"
    except Exception as error:
        status = "uncertain" if started else "failed"
        message = str(error) if isinstance(error, Review) else "操作未确认，请核对来源和目标"
    finally:
        close_db()
        with store(True) as db:
            db.execute("DELETE FROM reservations WHERE task=?", (batch["id"],))
            changed = db.execute("""UPDATE mcp_actions SET state=?,message=?,after_stamp=? WHERE batch=? AND file=?
                                 AND state IN ('queued','applying')""", (status, message, after, *params)).rowcount
            if changed and batch["scope"] == WRITE:
                db.execute("UPDATE mcp_files SET status=? WHERE id=?", (status, action["file"]))
    return status


def work(client, batch):
    try:
        while True:
            with store() as db:
                current = db.execute("SELECT * FROM mcp_batches WHERE id=?", (batch,)).fetchone()
                if current["state"] != "running":
                    return
                action = db.execute("SELECT * FROM mcp_actions WHERE batch=? AND state='queued' ORDER BY rowid LIMIT 1",
                                    (batch,)).fetchone()
            if not action or run_item(client, current, action) != "done":
                break
    finally:
        with store(True) as db:
            remaining = db.execute("SELECT 1 FROM mcp_actions WHERE batch=? AND state!='done'", (batch,)).fetchone()
            db.execute("UPDATE mcp_batches SET state=? WHERE id=? AND state='running'",
                       ("stopped" if remaining else "done", batch))


def execute(client, batch, start):
    with store(True) as db:
        row = db.execute("SELECT * FROM mcp_batches WHERE id=? AND owner=?", (batch, client["key"])).fetchone()
        if not row or row["scope"] not in client["scopes"]:
            raise Review("无此批次权限")
        access(db, client, row["plan"])
        if start and row["state"] == "approved":
            if time.time() - row["approved"] > 3600:
                raise Review("授权已超时，请取消后重新申请")
            db.execute("UPDATE mcp_batches SET state='running' WHERE id=?", (batch,))
            executor.submit(work, client, batch)
        return receipt(db, batch)


def register(server, invoke):
    write = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True)

    @server.tool(annotations=write)
    async def organize_request(plan_id: str, version: StrictInt, file_ids: list[str], request_id: str) -> dict:
        """用户明确要求整理时申请试批，最多 10 个主媒体或 50 GiB，超大单文件独立。等待管理员网页批准。"""
        return await invoke(propose, plan_id, version, file_ids, request_id)

    @server.tool(annotations=write)
    async def organize_attachment(plan_id: str, version: StrictInt, file_id: str,
                                  request_id: str, attachment: Attachment) -> dict:
        """仅按用户明确指令单独申请处理已成功主片同目录的一个附件。仅允许授权来源内操作。
        删除请求只申请 quarantine，restore 使用原回执中的隔离文件名，不永久删除。"""
        return await invoke(propose, plan_id, version, [file_id], request_id, attachment)

    @server.tool(annotations=write)
    async def organize_execute(batch_id: str, start: bool = False) -> dict:
        """默认仅查批次回执。取得网页批准后显式传 start=true 启动该批。未决项严禁自动重试。"""
        return await invoke(execute, batch_id, start)
