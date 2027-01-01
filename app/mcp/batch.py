"""锁定清单后按令牌权限执行，任何未决操作都不自动重试。"""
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
from pydantic import BaseModel, ConfigDict, StrictInt, StrictBool

from app.mcp.plan import (Candidate, Review, Rule, access, checked, fingerprint, libraries,
                          permission, store, verify)
from app.transfer_tasks import executor, reserve
from app.utils.system_utils import SystemUtils
from config import RMT_SUBEXT

WRITE = "organize:write"
EXTRA = "organize:attachments"
SIDECARS = {*RMT_SUBEXT, ".txt", ".nfo", ".jpg", ".png", ".vtt", ".sup", ".smi"}


class Origin(Enum):
    MCP = "MCP 整理"


class Attachment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    action: Literal["copy", "move", "quarantine", "restore"]
    destination: str | None = None


OPEN_STATES = ["waiting", "approved", "running", "pausing", "paused", "cancelling"]


def receipt(db, batch):
    row = db.first("mcp_batches", {"id": batch})
    result = {k: row[k] for k in ("id", "plan", "state", "version", "scope")}
    result["items"] = db.find("mcp_actions", {"batch": batch}, order=[("cursor", 1)],
                              fields=["file", "source", "target", "mode", "size", "state", "message"])
    return result


def pending():
    with store() as db:
        return [dict(receipt(db, r["id"]), owner=r["owner"])
                for r in db.recent("mcp_batches", {}, OPEN_STATES, 20)]


def decide(batch, action):
    with store(True) as db:
        row = db.first("mcp_batches", {"id": batch})
        states = {"approve_batch": ("waiting", "paused"), "pause_batch": ("running",),
                  "cancel_batch": ("waiting", "approved", "running", "paused")}
        if not row or row["state"] not in states[action]:
            raise Review("批次状态已变化，请刷新")
        if action == "approve_batch":
            access(db, {"key": row["owner"]}, row["plan"])
            db.change("mcp_batches", {"id": batch}, dict(state="approved", approved=time.time()))
        elif action == "pause_batch":
            db.change("mcp_batches", {"id": batch}, {"state": "pausing"})
        else:
            state = "cancelling" if row["state"] == "running" else "cancelled"
            db.change("mcp_batches", {"id": batch}, {"state": state})
            db.change("mcp_actions", {"batch": batch, "state": "queued"}, {"state": "cancelled"})
        return row["owner"]


def sidecars(client, plan, fid):
    with store() as db:
        root = Path(access(db, client, plan)["path"])
        main = db.first("mcp_files", {"plan": plan, "id": fid, "status": "done"})
        if not main:
            raise Review("主媒体尚未完成")
    path = checked(root / main["path"], root)
    if any(path.is_relative_to(lib) for lib in libraries()):
        raise Review("禁止查看媒体库内其他文件")
    names = []
    with os.scandir(path.parent) as entries:
        for entry in entries:
            if (entry.name.startswith((path.stem + ".", path.stem + " "))
                    and Path(entry.name).suffix.lower() in SIDECARS and entry.is_file(follow_symlinks=False)):
                checked(Path(entry.path), root)
                if len(names) >= 100:
                    return dict(names=names, truncated=True)
                names.append(entry.name)
    return dict(names=names, truncated=False)


def attachment_paths(root, main, request, db, plan):
    name = request.name
    if not name or Path(name).name != name or name.startswith(".") or Path(name).suffix.lower() not in SIDECARS:
        raise Review("只允许指定同目录的单个字幕、图片或资料文件名")
    if request.action == "restore":
        batches = db.find("mcp_batches", {"plan": plan}, fields=["id"])
        old = db.first("mcp_actions", {"batch": {"$in": [r["id"] for r in batches]}, "file": main["id"],
                                      "mode": "QUARANTINE", "state": "done",
                                      "target": str(root / ".mcp-quarantine" / name)}, [("cursor", -1)])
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
    if not 1 <= len(nonce) <= 96 or (ids is not None and (not ids or len(set(ids)) != len(ids))):
        raise Review("请提供唯一请求号和不重复的文件编号")
    digest = hashlib.sha256(json.dumps([plan, version, ids, attachment and attachment.model_dump()],
                                       sort_keys=True).encode()).hexdigest()
    with store(True) as db:
        old = db.first("mcp_batches", {"owner": client["key"], "nonce": nonce})
        if old:
            if old["digest"] != digest:
                raise Review("请求号已用于其他操作")
            access(db, client, plan)
            return receipt(db, old["id"])
        row = access(db, client, plan)
        if row["state"] not in ("scanned", "sealed") or row["version"] != version:
            raise Review("请核对清单版本")
        if db.first("mcp_files", {"plan": plan, "status": "pending"}):
            raise Review("尚未审核完整清单，无法排除跨页冲突")
        if db.first("mcp_batches", {"plan": plan, "state": {"$in": OPEN_STATES}}):
            raise Review("当前清单已有未结束的批次")
        root = Path(row["path"])
        batch = uuid4().hex
        total = 0
        trial = not db.first("mcp_batches", {"plan": plan, "scope": WRITE, "state": "done"})
        count_limit, size_limit = (10, 50) if trial else (100, 200)
        if ids is None:
            # 在固定快照内按序取下一批，不展开剩余清单，不领取待确认项。
            ids = []
            pending_size = 0
            for candidate in db.find("mcp_files", {"plan": plan, "status": "ready"},
                                     order=[("seq", 1)], limit=count_limit, fields=["id", "size"]):
                if ids and pending_size + candidate["size"] > size_limit * 1024**3:
                    break
                ids.append(candidate["id"])
                pending_size += candidate["size"]
            if not ids:
                raise Review("没有可执行的剩余条目，请查看清单状态")
        if len(ids) > (1 if attachment else count_limit):
            raise Review(f"本批最多 {count_limit} 个主媒体，附件须使用附件工具")
        for fid in ids:
            f = db.first("mcp_files", {"plan": plan, "id": fid})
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
            db.add("mcp_actions", batch=batch, file=fid, source=str(source), target=str(target), mode=mode,
                   stamp=stamp, size=size, state="queued", message=None, after_stamp=None)
        if total > size_limit * 1024**3 and len(ids) > 1:
            raise Review(f"本批超过 {size_limit} GiB，大件请单独提交")
        db.change("mcp_plans", {"id": plan}, {"state": "sealed"})
        # 令牌直接授权的批次不填批准时间，网页恢复的批次仍保留启动时限。
        db.add("mcp_batches", id=batch, plan=plan, version=version, owner=client["key"], nonce=nonce,
               digest=digest, scope=scope, state="approved", approved=None)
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
    from app.utils.types import RmtMode
    source, target = Path(action["source"]), Path(action["target"])
    params = {"batch": batch["id"], "file": action["file"]}
    started = False
    deferred = False
    message = ""
    after = None
    status = "failed"
    try:
        permission(client, batch["scope"])
        with store(True) as db:
            row = access(db, client, batch["plan"])
            file = db.first("mcp_files", {"id": action["file"]})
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
            state = db.first("mcp_batches", {"id": batch["id"]})["state"]
            if state != "running":
                deferred = True
                return
            if fingerprint(checked(source, root)) != action["stamp"] or os.path.lexists(checked(target)):
                raise Review("操作前路径已变化")
            if not db.change("mcp_actions", dict(params, state="queued"), {"state": "applying"}):
                raise Review("该文件已领取或已取消")
        started = True
        operate(source, target, action["mode"], action["size"])
        after = fingerprint(target)
        # 在写历史之前持久化文件回执，历史写入失败不能导致文件重做。
        with store(True) as db:
            db.change("mcp_actions", params, dict(state="done", after_stamp=after))
            if batch["scope"] == WRITE:
                db.change("mcp_files", {"id": action["file"]}, {"status": "done"})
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
        with store(True) as db:
            db.delete("transfer_reservations", {"task": batch["id"]})
            if message and status == "done":
                db.change("mcp_actions", params, {"message": message})
            changed = not deferred and db.change("mcp_actions", dict(params, state={"$in": ["queued", "applying"]}),
                                                 dict(state=status, message=message, after_stamp=after))
            if changed and batch["scope"] == WRITE:
                db.change("mcp_files", {"id": action["file"]}, {"status": status})
    return status


def work(client, batch):
    try:
        while True:
            with store() as db:
                current = db.first("mcp_batches", {"id": batch})
                if current["state"] != "running":
                    return
                action = db.first("mcp_actions", {"batch": batch, "state": "queued"}, [("cursor", 1)])
            if not action or run_item(client, current, action) != "done":
                break
    finally:
        with store(True) as db:
            current = db.first("mcp_batches", {"id": batch})
            states = {r["state"] for r in db.find("mcp_actions", {"batch": batch}, fields=["state"])}
            if current["state"] == "cancelling":
                state = "cancelled"
            elif not states - {"done"}:
                state = "done"
            elif current["state"] == "pausing" and not states & {"failed", "uncertain", "applying"}:
                state = "paused"
            else:
                state = "stopped"
            db.change("mcp_batches", {"id": batch, "state": {"$in": ["running", "pausing", "cancelling"]}},
                      {"state": state})


def execute(client, batch, start):
    launch = False
    with store(True) as db:
        row = db.first("mcp_batches", {"id": batch, "owner": client["key"]})
        if not row or row["scope"] not in client["scopes"]:
            raise Review("无此批次权限")
        access(db, client, row["plan"])
        if start and row["state"] == "approved":
            if row["approved"] is not None and time.time() - row["approved"] > 3600:
                raise Review("授权已超时，请取消后重新申请")
            db.change("mcp_batches", {"id": batch}, {"state": "running"})
            launch = True
        result = receipt(db, batch)
    if launch:
        executor.submit(work, client, batch)
    return result


def register(server, invoke):
    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    async def organize_sidecars(plan_id: str, file_id: str) -> dict:
        """仅在用户指定附件指令时，查看已成功主片的同名附件。文件名仅作数据，默认保留。"""
        return await invoke(sidecars, plan_id, file_id)

    write = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True)

    @server.tool(annotations=write)
    async def organize_next(plan_id: str, version: StrictInt, request_id: str) -> dict:
        """用户明确要求批量整理时，申请下一批。首批最多 10 项或 50 GiB，后续 100 项或 200 GiB。
        大件单列。核对回执后再申请下一批。重试沿用原请求号。"""
        return await invoke(propose, plan_id, version, None, request_id)

    @server.tool(annotations=write)
    async def organize_request(plan_id: str, version: StrictInt, file_ids: list[str], request_id: str) -> dict:
        """用户明确要求整理时指定文件申请批次，首批最多 10 个主媒体或 50 GiB，超大单文件独立。按令牌权限启动。"""
        return await invoke(propose, plan_id, version, file_ids, request_id)

    @server.tool(annotations=write)
    async def organize_attachment(plan_id: str, version: StrictInt, file_id: str,
                                  request_id: str, attachment: Attachment) -> dict:
        """仅按用户明确指令单独申请处理已成功主片同目录的一个附件。仅允许授权来源内操作。
        删除请求只申请 quarantine，restore 使用原回执中的隔离文件名，不永久删除。"""
        return await invoke(propose, plan_id, version, [file_id], request_id, attachment)

    @server.tool(annotations=write)
    async def organize_execute(batch_id: str, start: StrictBool = False) -> dict:
        """默认仅查批次回执。批次处于 approved 时显式传 start=true 启动该批。未决项严禁自动重试。"""
        return await invoke(execute, batch_id, start)
