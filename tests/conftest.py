"""为集成用例启动临时副本集与 Valkey，禁止复用用户的配置和数据库。"""
import asyncio
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

import pytest


def local_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def pytest_configure(config):
    # 业务模块导入时可能读取配置，因此必须早于收集阶段完成隔离。
    with ExitStack() as stack:
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="nastool-tests-")))
        patch = stack.enter_context(pytest.MonkeyPatch.context())
        config.storage_dir = directory
        path = directory / "config.yaml"
        patch.setenv("NASTOOL_CONFIG", str(path))
        patch.setenv("NASTOOL_LOG", str(directory / "logs"))
        patch.setenv("NO_PROXY", "127.0.0.1,localhost")
        path.write_text("app: {}\npt: {}\nmedia: {}\n")
        config.add_cleanup(stack.pop_all().close)


def stop_process(child):
    child.terminate()
    try:
        child.wait(15)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


@pytest.fixture(scope="session")
def storage(request):
    from pymongo import MongoClient
    from valkey import Valkey
    from valkey.exceptions import ConnectionError
    from ruamel.yaml import YAML
    root = request.config.storage_dir
    with ExitStack() as stack:
        def start(*args):
            log = stack.enter_context((root / (args[0] + ".log")).open("w"))
            proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
            stack.callback(stop_process, proc)
            return proc

        port = local_port()
        data = root / "mongo"
        data.mkdir()
        start("mongod", "--bind_ip", "127.0.0.1", "--port", str(port), "--replSet", "qa",
              "--dbpath", str(data), "--nounixsocket", "--wiredTigerCacheSizeGB", "0.25")
        with MongoClient("127.0.0.1", port, directConnection=True) as client:
            client.admin.command("replSetInitiate", {"_id": "qa", "members": [{"_id": 0, "host": f"localhost:{port}"}]})
        cache_port = local_port()
        start("valkey-server", "--bind", "127.0.0.1", "--port", str(cache_port), "--dir", str(root))
        with Valkey(host="127.0.0.1", port=cache_port) as cache:
            for _ in range(100):
                try:
                    if cache.ping():
                        break
                except ConnectionError:
                    time.sleep(.05)
            else:
                pytest.fail("临时 Valkey 启动失败")
        yaml = YAML()
        path = root / "config.yaml"
        settings = yaml.load(Path("config/config.example.yaml"))
        settings["mongodb"] = dict(mode="external", database="isolated", uri=f"mongodb://127.0.0.1:{port}/?replicaSet=qa")
        settings["valkey"] = dict(mode="external", host="127.0.0.1", port=cache_port)
        yaml.dump(settings, path)
        from config import Config
        from app.runtime.lifecycle import runtime
        assert Path(Config().get_config_path()) == root
        assert path.resolve() == root / "config.yaml"
        Config().init_config()
        assert Config().get_config("mongodb") == settings["mongodb"]
        assert Config().get_config("valkey") == settings["valkey"]
        with asyncio.Runner() as runner:
            loop = runner.get_loop()
            thread = threading.Thread(target=loop.run_forever)
            thread.start()
            try:
                context = runtime.lifespan()
                resources = asyncio.run_coroutine_threadsafe(context.__aenter__(), loop).result(60)
                try:
                    yield resources
                finally:
                    asyncio.run_coroutine_threadsafe(context.__aexit__(None, None, None), loop).result(60)
            finally:
                loop.call_soon_threadsafe(loop.stop)
                thread.join()


@pytest.fixture
def database(storage):
    from app.storage.unit import transaction
    with transaction() as db:
        for name in ("rss_movies", "rss_tvs", "rss_tv_episodes", "download_history", "rss_history", "subscription_watch"):
            db.call(lambda mongo, session: mongo[name].delete_many({}, session=session))
    return transaction
