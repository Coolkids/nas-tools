"""在隔离目录中验证业务服务。"""
import asyncio
import inspect
import json
import os
from pathlib import Path
from queue import Queue
from threading import Event
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

import pytest


def test_watchdog(tmp_path):
    from app.services.monitor import DirectoryMonitor
    events = Queue()
    monitor = DirectoryMonitor([str(tmp_path)], False, lambda *event: events.put(event))
    try:
        assert monitor.running() and monitor.process.pid != os.getpid()
        path = tmp_path / "episode.mkv"
        path.touch()
        assert events.get(timeout=5) == ("创建", str(path))
        target = path.with_name("renamed.mkv")
        path.rename(target)
        assert events.get(timeout=5) == ("移动", str(target))
    finally:
        monitor.stop()


def test_cache_isolation(storage, monkeypatch):
    from app.utils.cache_backend import CacheStore
    from config import Config
    config = Config()
    settings = config.get_config("valkey")
    first, second = CacheStore(), CacheStore()
    try:
        for store, prefix in [(first, "one:"), (second, "two:")]:
            monkeypatch.setitem(settings, "prefix", prefix)
            assert store.put("TorznabCache", "same", prefix)
        first.clear("TorznabCache")
        assert first.get("TorznabCache", "same") is None
        assert second.get("TorznabCache", "same")[1] == "two:"
    finally:
        first.close()
        second.close()


def test_rss_builtin_parsers(storage):
    from requests import Response
    from app.rsschecker import RssChecker
    parser = inspect.getclosurevars(RssChecker).nonlocals["cls"]._parse_feed
    response = Response()
    response.status_code = 200
    for item in json.loads(Path("config/rss_parsers.json").read_text()):
        rule = json.loads(item["format"])
        if item["type"] == "JSON":
            response._content = b'{"items":[{"name":"Example","title":"Example"}]}'
            assert parser({}, item, rule, response)[0]["type"] == rule["item"]["type"]["value"]
        elif "namespaces" in rule["item"].get("size", {}):
            response._content = (b'<rss xmlns:n="https://nyaa.si/xmlns/nyaa"><channel>'
                                 b'<item><n:size>12</n:size></item><item><n:size>34</n:size></item>'
                                 b'</channel></rss>')
            assert [r["size"] for r in parser({}, item, rule, response)] == ["12", "34"]


def test_scrape(storage, tmp_path):
    from app.media.scraper import Scraper
    scraper = object.__new__(Scraper)
    scraper.gen_tv_season_nfo_file({"overview": "测试", "air_date": "2026-01-01"}, 2, tmp_path)
    assert ElementTree.parse(tmp_path / "season.nfo").findtext("seasonnumber") == "2"
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from io import BytesIO
    from PIL import Image

    images = {}
    for n in range(7):
        buffer = BytesIO()
        Image.new("RGB", (2, 2), (n * 30, 0, 0)).save(buffer, format="JPEG")
        images[f"/{n}"] = buffer.getvalue()

    class ImageHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(images[self.path])

    with ThreadingHTTPServer(("127.0.0.1", 0), ImageHandler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            files = {tmp_path / f"{n}.jpg": f"http://127.0.0.1:{server.server_port}/{n}" for n in range(7)}
            (tmp_path / "0.jpg").write_bytes(b"keep")
            scraper._Scraper__download_images(files)
            assert [f.read_bytes() for f in files] == [b"keep"] + [images[f"/{n}"] for n in range(1, 7)]
        finally:
            server.shutdown()
            thread.join()


def test_sdk_isolation(storage):
    from app.runtime.lifecycle import runtime
    release = Event()

    async def probe(resources):
        task = asyncio.create_task(resources.blocking(release.wait, 3))
        await asyncio.sleep(.05)
        try:
            assert not task.done()
            assert await resources.storage.cache.ping()
        finally:
            release.set()
            await task

    runtime.service(probe).result(5)


@pytest.mark.parametrize("mode,seconds", [("WEB", 1800), ("DEFAULT", 120)])
def test_search_timeout(storage, mode, seconds):
    from app.services.search import search_sites, SearchMode, IndexerResponseTimeout
    resources = Mock()
    resources.blocking = AsyncMock(side_effect=lambda f, *args: f(*args))
    resources.storage.read_cache = AsyncMock(return_value=None)
    resources.http.get_text = AsyncMock(side_effect=TimeoutError)
    client = Mock()
    with pytest.raises(IndexerResponseTimeout):
        asyncio.run(search_sites(resources, client, [Mock()], 1, "Example", {}, None, Mock(),
                                 "test", mode=SearchMode[mode]))
    assert resources.http.get_text.await_args.kwargs["timeout"] == seconds
    client.parse_results.assert_not_called()
