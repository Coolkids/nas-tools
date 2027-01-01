"""容器首次启动时迁移旧库，完成校验并切换配置后才允许启动业务。"""

import asyncio
import fcntl
import hashlib
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile

from pymongo import MongoClient
from ruamel.yaml import YAML

from app.storage.bootstrap import private_file
from app.storage.settings import StorageSettings


def updated_config(content):
    yaml = YAML()
    config = yaml.load(content)
    config.pop("database", None)
    cache = config.get("cache") or {}
    config["cache"] = {k: v for k, v in cache.items() if k == "ttl_seconds"}
    config.setdefault("mongodb", {"mode": "internal", "database": "nastools"})
    config.setdefault("valkey", {"mode": "internal", "db": 0, "prefix": "nastool:cache:v2:"})
    StorageSettings.model_validate(config)
    output = StringIO()
    yaml.dump(config, output)
    return output.getvalue()


def export_snapshot(path, folder, *, legacy_sqlite):
    if (folder / "manifest.json").is_file():
        return
    print("正在离线导出旧数据库，请勿同时运行旧版服务", flush=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        package = Path(tmp) / "export"
        command = ["/opt/nastools-export/bin/python", "-I", "migration/legacy/export.py",
                   "--offline", "--config", str(path), "--output", str(package)]
        if legacy_sqlite:
            command.append("--legacy-sqlite")
        subprocess.run(command, check=True)
        package.rename(folder)


def migrate(path, candidate, folder):
    from migration import activate, convert, stage

    settings = StorageSettings.read(candidate).mongodb
    package = hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()
    with MongoClient(**settings.client_options(path.parent)) as client:
        db = client[settings.database]
        marker = db.migration_control.find_one({"_id": "manifest"})
    if marker and marker.get("package") != package:
        raise RuntimeError("目标库已关联其他迁移包")
    phase = marker["phase"] if marker else "staging"
    if phase == "activated" and path.read_bytes() == candidate.read_bytes():
        return
    if phase == "staging":
        print("正在暂存并校验旧库数据", flush=True)
        asyncio.run(stage.stage(candidate, folder))
        phase = "verified"
    if phase in ("verified", "converting"):
        print("正在转换 MongoDB 业务集合", flush=True)
        asyncio.run(convert.main(candidate, folder))
    print("正在核对迁移结果并切换配置", flush=True)
    asyncio.run(activate.main(candidate, folder, path))


def initialize(path):
    if not path.exists():
        # 空卷由应用按模板创建配置。
        return
    root = path.parent / "db"
    root.mkdir(mode=0o700, exist_ok=True)
    with (root / ".upgrade.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        content = path.read_text(encoding="utf-8")
        config = YAML(typ="safe").load(content)
        candidate = path.with_name("." + path.name + ".upgrading")
        bound = (root / "business-instance").exists()
        legacy = "database" in config or (not bound and (root / "nastools.db").is_file())
        if not legacy and not candidate.exists() and "mongodb" in config and "valkey" in config:
            return
        if path.is_symlink() or candidate.is_symlink():
            raise RuntimeError("不能通过符号链接切换配置")
        digest = hashlib.sha256(content.encode()).hexdigest()
        if not legacy and not candidate.exists():
            updated = updated_config(content)
            private_file(root / f"before-storage-{digest}.yaml", content)
            private_file(path, updated)
            return

        # 断电后以原始配置和已发布的导出包续传，不重新读取已变动的源库。
        work = root / "upgrade-v1"
        work.mkdir(mode=0o700, exist_ok=True)
        original = work / "source.yaml"
        if not original.exists():
            private_file(original, content)
        source = original.read_text(encoding="utf-8")
        if candidate.exists():
            pending = candidate.read_text(encoding="utf-8")
            if content not in (source, pending) or pending != updated_config(source):
                raise RuntimeError("迁移期间配置发生变化")
        else:
            if bound or source != content:
                raise RuntimeError("已有实例绑定或配置与迁移来源不一致")
            private_file(candidate, updated_config(content))
        if (path.parent / ".recognition-master.key").exists():
            from app.media.recognition.secrets import SecretManager
            # 仅修复当前用户拥有且无其他硬链接的主密钥权限，不生成或替换密钥。
            SecretManager(root=path.parent)._key(repair=True)
        folder = work / "export"
        export_snapshot(path, folder, legacy_sqlite="database" not in config and legacy)
        migrate(path, candidate, folder)
        candidate.unlink()
        print("旧数据库迁移完成，原库和配置备份已保留", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        initialize(Path(os.environ["NASTOOL_CONFIG"]))
    except Exception as error:
        raise SystemExit(f"自动升级失败（{type(error).__name__}），未启动业务，请检查 docs/database-storage.md") from None
