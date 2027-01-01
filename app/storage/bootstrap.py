"""容器启动前选择服务。未登记的 MongoDB 数据卷一律不打开。"""

import argparse
import base64
import configparser
import json
import os
from io import StringIO
from pathlib import Path
import secrets
import shlex
import tempfile

from app.storage.settings import StorageSettings

VERSION = "9.0.9"
ENGINE = Path("/opt/mongodb")


def private_file(path, content):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)
    if os.name != "posix":
        return
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def mongo_command(directory, settings):
    root = directory / "db"
    data = root / "mongodb"
    marker = root / "mongodb-instance.json"
    key = root / ".replica-key"
    admin = root / ".mongodb-admin"
    user = directory / ".mongodb-password"
    if not all((ENGINE / name).is_file() for name in ("loader", "mongod")):
        raise RuntimeError("镜像缺少内置 MongoDB 组件")
    if marker.exists():
        current = json.loads(marker.read_text())
        if current.get("phase") not in {"initializing", "ready"}:
            raise RuntimeError("MongoDB 数据卷初始化状态异常")
        if current.get("database") != settings.database:
            raise RuntimeError("数据库名称与已登记的卷不匹配")
        if not all(path.is_file() and path.stat().st_size for path in (user, admin, key)):
            raise RuntimeError("MongoDB 卷凭据丢失，请从备份恢复")
        if current.get("version") != VERSION:
            raise RuntimeError("数据卷与内置 MongoDB 版本不匹配，未启用自动升级")
        if current["phase"] == "ready" and not (data / "WiredTiger").is_file():
            raise RuntimeError("MongoDB 数据文件缺失")
    else:
        data.mkdir(mode=0o700, exist_ok=True)
        if any(data.iterdir()) or any(p.exists() for p in (key, admin, user)):
            raise RuntimeError("发现未登记的 MongoDB 卷或凭据，请先核实实例身份")
        private_file(key, base64.b64encode(secrets.token_bytes(512)).decode())
        private_file(admin, secrets.token_urlsafe(48))
        private_file(user, secrets.token_urlsafe(48))
        private_file(marker, json.dumps(dict(version=VERSION, phase="initializing",
                                             database=settings.database, instance=secrets.token_hex(16))))
    return shlex.join([str(ENGINE / "loader"), "--library-path", str(ENGINE / "lib"), str(ENGINE / "mongod"),
                       "--bind_ip", "127.0.0.1", "--port", "27017", "--dbpath", str(data),
                       "--keyFile", str(key), "--replSet", "rs0", "--nounixsocket"])


def prepare(path, *, storage_only=False):
    import fcntl
    if storage_only and not path.is_file():
        raise RuntimeError("离线迁移需要明确指定新版存储配置文件")
    settings = StorageSettings.read(path)
    config = configparser.RawConfigParser()
    with open("/etc/supervisor/conf.d/supervisord.conf") as template:
        config.read_file(template)
    if settings.mongodb.mode == "internal":
        root = path.parent / "db"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (root / ".bootstrap.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            config["program:mongodb"]["command"] = mongo_command(path.parent, settings.mongodb)
    else:
        config.remove_section("program:mongodb")
    if settings.valkey.mode == "external":
        config.remove_section("program:valkey")
    else:
        directory = path.parent / "cache/valkey"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        password = os.environ.get("VALKEY_PASSWORD")
        if password and any(c in password for c in "\r\n"):
            raise ValueError("VALKEY_PASSWORD 不允许包含换行")
        content = Path("docker/valkey.conf").read_text()
        content += f"dir {json.dumps(str(directory), ensure_ascii=False)}\n"
        if password:
            content += f"requirepass {json.dumps(password, ensure_ascii=False)}\n"
        private_file(Path("/tmp/nastool-valkey.conf"), content)
    if storage_only:
        for program in ("nginx", "nas-tools", "logrotate"):
            config.remove_section("program:" + program)
    buffer = StringIO()
    config.write(buffer)
    private_file(Path("/tmp/nastool-supervisord.conf"), buffer.getvalue())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--storage-only", action="store_true")
    args = parser.parse_args()
    try:
        prepare(Path(os.environ["NASTOOL_CONFIG"]), storage_only=args.storage_only)
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"存储配置或初始化失败（{type(error).__name__}）") from None
