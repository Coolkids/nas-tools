"""停写后从旧 SQL 库导出只读快照，不加载应用或执行序列化任务。"""

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from ruamel.yaml import YAML
from sqlalchemy import Integer, MetaData, Table, URL, create_engine, inspect, select, text
from sqlalchemy.pool import NullPool

SCHEMA = json.loads(Path(__file__).with_name("schema.json").read_text())
DIALECTS = {"mysql": "mysql+pymysql", "mariadb": "mariadb+pymysql", "postgresql": "postgresql+psycopg"}
AUXILIARY = {
    "transfer-tasks.sqlite3": {"tasks", "reservations", "transfer_stops", "mcp_batches", "mcp_actions",
                               "mcp_roots", "mcp_plans", "mcp_files"},
    ".maintenance/storage-jobs.sqlite3": {"storage_jobs", "storage_job_events"},
}


class SourceError(Exception):
    """只包含允许向管理员显示的错误。"""


@contextmanager
def sqlite_snapshot(path, directory):
    if not path.is_file():
        raise SourceError("缺少源 SQLite 文件")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        copy = Path(tmp) / "snapshot.db"
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
                closing(sqlite3.connect(copy)) as dst:
            src.backup(dst, pages=1024)
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise SourceError("SQLite 快照完整性检查失败")
        engine = create_engine(URL.create("sqlite", database=str(copy)), poolclass=NullPool)
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA query_only=ON")
            yield conn


@contextmanager
def remote_snapshot(kind, cfg):
    pg = kind == "postgresql"
    if kind not in DIALECTS or not cfg.get("host") or not cfg.get("name"):
        raise SourceError("源库类型或地址无效")
    ssl = cfg.get("ssl") or {}
    options = {"connect_timeout": int(cfg.get("connect_timeout", 5))}
    if ssl:
        if pg:
            if not ssl.get("mode"):
                raise SourceError("缺少 PostgreSQL SSL 模式")
            options["sslmode"] = ssl["mode"]
        else:
            options["ssl"] = ssl
    url = URL.create(DIALECTS[kind], username=cfg.get("username") or None, password=cfg.get("password") or None,
                     host=cfg["host"], port=int(cfg.get("port") or (5432 if pg else 3306)),
                     database=cfg["name"], query={} if pg else {"charset": "utf8mb4"})
    engine = create_engine(url, connect_args=options, poolclass=NullPool, isolation_level="REPEATABLE READ")
    with engine.connect() as conn:
        try:
            if pg:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            else:
                conn.exec_driver_sql("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                version = conn.exec_driver_sql("SELECT VERSION()").scalar_one()
                if ("mariadb" in version.lower()) != (kind == "mariadb"):
                    raise SourceError("配置的数据库类型与服务端不一致")
                engines = conn.execute(text("SELECT ENGINE FROM information_schema.TABLES "
                                            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE'"))
                if any(str(row[0]).lower() not in {"innodb", "xtradb"} for row in engines):
                    raise SourceError("存在非事务表，请先离线恢复到独立事务库")
            yield conn
        finally:
            conn.rollback()


def encode(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"binary": base64.b64encode(value).decode("ascii")}
    raise SourceError("发现未定义的字段类型，请先补充无损转换规则")


def high_water(conn, table):
    """保留已分配过但可能已删除的数字主键。"""
    keys = list(table.primary_key.columns)
    if len(keys) != 1 or not isinstance(keys[0].type, Integer):
        return 0
    if conn.dialect.name == "sqlite":
        if not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").first():
            return 0
        return conn.execute(text("SELECT seq FROM sqlite_sequence WHERE name=:name"),
                            {"name": table.name}).scalar_one_or_none() or 0
    if conn.dialect.name in {"mysql", "mariadb"}:
        following = conn.execute(text("SELECT AUTO_INCREMENT FROM information_schema.TABLES "
                                      "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:name"),
                                 {"name": table.name}).scalar_one()
        return int(following or 1) - 1
    qualified = conn.dialect.identifier_preparer.format_table(table)
    sequence = conn.execute(text("SELECT pg_get_serial_sequence(:relation, :field)"),
                            {"relation": qualified, "field": keys[0].name}).scalar_one()
    if sequence is None:
        return 0
    # PostgreSQL 没有读取序列权限时不能把未知位置当成零。
    value = conn.execute(text("SELECT pg_sequence_last_value(CAST(:seq AS regclass))"),
                         {"seq": sequence}).scalar_one()
    if value is None:
        readable = conn.execute(text("SELECT has_sequence_privilege(CAST(:seq AS regclass), 'SELECT')"),
                                {"seq": sequence}).scalar_one()
        if not readable:
            raise SourceError("迁移账号缺少源序列读取权限")
    return value or 0


def write_table(conn, table, dest):
    keys = list(table.primary_key.columns)
    if not keys and table.name != "reservations":
        raise SourceError("源表缺少主键")
    digest = hashlib.sha256()
    count = 0
    # 旧版路径预留表无主键，按全部字段稳定排序并保留重复记录。
    if table.name in {"tasks", "mcp_actions", "mcp_plans", "mcp_batches"} and conn.dialect.name == "sqlite":
        # 旧版按隐式行号领取动作、翻页和展示最近任务，导出时保留相对顺序。
        query = select(table).order_by(text("rowid"))
    else:
        query = select(table).order_by(*(keys or list(table.columns)))
    with dest.open("xb") as file, conn.execute(query.execution_options(yield_per=500)) as rows:
        for row in rows:
            line = (json.dumps(dict(row._mapping), ensure_ascii=False, sort_keys=True, allow_nan=False,
                               default=encode, separators=(",", ":")) + "\n").encode()
            file.write(line)
            digest.update(line)
            count += 1
        file.flush()
        os.fsync(file.fileno())
    return {"file": dest.name, "rows": count, "high_water": high_water(conn, table), "sha256": digest.hexdigest(),
            "primary_key": [c.name for c in keys], "columns": list(table.columns.keys())}


def extract(conn, output, auxiliary=None):
    inspector = inspect(conn)
    names = set(inspector.get_table_names())
    if auxiliary:
        if names - AUXILIARY[auxiliary]:
            raise SourceError("辅助库含有未登记的表")
        if "storage_jobs" in names:
            states = conn.exec_driver_sql("SELECT DISTINCT status FROM storage_jobs").scalars()
            if set(states) - {"SUCCEEDED", "FAILED", "CANCELLED"}:
                raise SourceError("存在未处理的旧维护任务")
    else:
        names -= {"__nastools_database_layout", "alembic_version"}
        if names != SCHEMA.keys():
            raise SourceError("源库与冻结版本表清单不一致，请先在副本上完成旧版升级")
    result = {}
    for name in sorted(names):
        table = Table(name, MetaData(), autoload_with=conn, resolve_fks=False)
        if not auxiliary:
            expected = SCHEMA[name]
            if set(table.columns.keys()) != set(expected["columns"]) or list(table.primary_key.columns.keys()) != expected["primary_key"]:
                raise SourceError(f"{name} 字段或主键不匹配")
        result[name] = write_table(conn, table, output / f"{name}.jsonl")
    return result


def export(config, output, *, legacy_sqlite=False):
    cfg = YAML(typ="safe").load(config.read_text())
    if not isinstance(cfg, dict) or ("mongodb" in cfg and "database" not in cfg and not legacy_sqlite):
        raise SourceError("请提供原版配置文件")
    source = cfg.get("database")
    if source is None:
        source = {}
    if not isinstance(source, dict):
        raise SourceError("旧版数据库配置无效")
    kind = str(source.get("type") or "sqlite").strip().lower()
    if legacy_sqlite and kind != "sqlite":
        raise SourceError("按 SQLite 迁移时不能指定其他旧数据库")
    root = config.parent
    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    snapshot = (sqlite_snapshot(root / "db/nastools.db", output) if kind == "sqlite"
                else remote_snapshot(kind, source))
    with snapshot as conn:
        tables = extract(conn, output)
    manifest = {"format": 1, "source": kind, "tables": tables, "auxiliary": {}}
    for relative in AUXILIARY:
        if (root / relative).exists():
            with sqlite_snapshot(root / relative, output) as conn:
                manifest["auxiliary"][relative] = extract(conn, output, relative)
    # 只有数据和清单完整落盘后才发布，未完成目录不得导入。
    pending = output / "manifest.pending"
    with pending.open("x") as file:
        json.dump(manifest, file, sort_keys=True, indent=2)
        file.flush()
        os.fsync(file.fileno())
    pending.rename(output / "manifest.json")
    fd = os.open(output, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--offline", action="store_true", required=True, help="确认所有旧业务实例已停写")
    parser.add_argument("--legacy-sqlite", action="store_true", help="使用原配置目录下的 SQLite 文件")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        export(args.config, args.output, legacy_sqlite=args.legacy_sqlite)
    except SourceError as exc:
        parser.exit(1, f"{exc}\n")
    except Exception as exc:
        parser.exit(1, f"导出失败（{type(exc).__name__}），请检查源库和输出目录\n")
