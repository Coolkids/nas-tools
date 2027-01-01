"""等待容器存储服务就绪，首次启动只初始化本机副本集。"""

import json
import os
import time
from pathlib import Path

from pymongo import MongoClient
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError, AutoReconnect
from valkey import Valkey
from valkey.exceptions import ConnectionError as ValkeyConnectionError

from app.storage.bootstrap import private_file, VERSION
from app.storage.settings import StorageSettings


def record_version(directory, mode, version):
    # 外部服务仅写本地运行记录，不更改服务端版本或特性配置。
    root = directory / "db"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_file(root / "mongodb-runtime.json", json.dumps({"mode": mode, "version": version}))
    print(f"MongoDB {mode} 运行版本 {version}", flush=True)


def initialize(directory, mongo):
    root = directory / "db"
    marker = root / "mongodb-instance.json"
    state = json.loads(marker.read_text())
    if state["phase"] == "ready":
        return
    host = "localhost:27017"
    options = dict(host=host, directConnection=True, serverSelectionTimeoutMS=2000, connectTimeoutMS=2000)
    admin = (root / ".mongodb-admin").read_text().strip()
    # 首次初始化仅利用本机引导权限。中断后优先用原凭据继续，禁止重置密码。
    with MongoClient(**options) as local:
        hello = local.admin.command("hello")
        if not hello.get("setName"):
            try:
                local.admin.command("replSetInitiate", {"_id": "rs0", "members": [{"_id": 0, "host": host}]})
            except OperationFailure as exc:
                if exc.code != 23:
                    raise
            return
        if hello["setName"] != "rs0":
            raise RuntimeError("副本集名称不符")
        if not hello.get("isWritablePrimary"):
            return
        with MongoClient(**options, username="nastools-admin", password=admin, authSource="admin") as manager:
            try:
                manager.admin.command("ping")
            except OperationFailure as exc:
                if exc.code != 18:
                    raise
                local.admin.command("createUser", "nastools-admin", pwd=admin, roles=["root"])
                return
            if manager.server_info()["version"] != VERSION:
                raise RuntimeError("MongoDB 版本不匹配")
            if not manager.admin.command("usersInfo", "nastools")["users"]:
                manager.admin.command("createUser", "nastools",
                                      pwd=mongo.client_options(directory)["password"],
                                      roles=[{"role": "readWrite", "db": mongo.database}])
    state["phase"] = "ready"
    private_file(marker, json.dumps(state))


def wait_for_storage(path):
    settings = StorageSettings.read(path)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            if settings.mongodb.mode == "internal":
                initialize(path.parent, settings.mongodb)
                state = json.loads((path.parent / "db/mongodb-instance.json").read_text())
                if state["phase"] != "ready":
                    time.sleep(1)
                    continue
            with MongoClient(**settings.mongodb.client_options(path.parent)) as client:
                hello = client.admin.command("hello")
                if not (hello.get("setName") or hello.get("msg") == "isdbgrid"):
                    raise RuntimeError("MongoDB 需要副本集或分片集群")
                client[settings.mongodb.database].command("ping")
                version = client.server_info()["version"]
                if settings.mongodb.mode == "internal" and version != VERSION:
                    raise RuntimeError("内置 MongoDB 运行版本与镜像声明不一致")
            with Valkey(**settings.valkey.client_options()) as cache:
                cache.ping()
            return
        except (AutoReconnect, ServerSelectionTimeoutError, ValkeyConnectionError):
            time.sleep(1)
    raise TimeoutError("等待存储服务就绪超时")


if __name__ == "__main__":
    try:
        wait_for_storage(Path(os.environ["NASTOOL_CONFIG"]))
    except Exception as error:
        raise SystemExit(f"存储服务未就绪，停止应用启动（{type(error).__name__}）") from None
