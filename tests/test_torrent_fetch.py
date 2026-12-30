"""在独立进程中验证搜索、下载及旧库升级，禁止访问真实服务。"""
import os
import subprocess
import sys
from pathlib import Path


def test_delayed_fetch(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("app: {}\npt: {}\nmedia: {}\njackett:\n  host: https://index.test\n")
    subprocess.run([sys.executable, "-m", "tests.test_torrent_fetch"],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=40,
                   env={**os.environ, "NASTOOL_CONFIG": str(config)})


def run_checks():
    import asyncio
    import base64
    import hashlib
    import inspect
    from io import BytesIO
    from unittest.mock import AsyncMock, Mock, patch
    import requests
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from fastbencode import bencode
    from urllib3.response import HTTPResponse
    from app.db import DATABASE
    from app.db.models import Base
    from app.downloader import Downloader
    from app.helper import DbHelper
    from app.indexer.client._base import _IIndexClient
    from app.services.search import search_sites
    from app.media.meta import MetaBase
    from app.utils import RequestUtils, Torrent, TorznabCache
    from app.utils.types import DownloaderType, MediaType
    from db_scripts.versions import a2718f901234_search_result_infohash as migration

    engine = DATABASE.engine
    assert engine.dialect.name == "sqlite"
    assert Path(engine.url.database).is_relative_to(Path(os.environ["NASTOOL_CONFIG"]).parent)
    with sa.create_engine("sqlite://").begin() as conn:
        conn.exec_driver_sql("CREATE TABLE SEARCH_RESULT_INFO (ID INTEGER PRIMARY KEY, ENCLOSURE TEXT)")
        conn.exec_driver_sql("INSERT INTO SEARCH_RESULT_INFO VALUES (1, 'old')")
        with patch.object(migration, "op", Operations(MigrationContext.configure(conn))):
            migration.upgrade()
            migration.upgrade()
        assert conn.exec_driver_sql("SELECT ENCLOSURE, INFOHASH FROM SEARCH_RESULT_INFO").one() == ("old", None)
    Base.metadata.create_all(engine)

    info = {b"name": b"Example.S01E02.MKV", b"length": 1, b"piece length": 16384, b"pieces": bytes(20)}
    payload = bencode({b"announce": b"https://example.org", b"info": info})
    digest = hashlib.sha1(bencode(info)).hexdigest()
    encoded = base64.b32encode(bytes.fromhex(digest)).decode()
    magnet = "magnet:?xt=urn:btih:" + encoded + "&dn=&tr=udp%3A%2F%2Fexample.org"
    url = "https://index.test/file"
    xml = '<rss xmlns:torznab="urn:test"><channel>'
    for i in range(11):
        link = url + str(i) if i < 6 else magnet.replace("&", "&amp;")
        xml += (f'<item><title>Example {i}</title><enclosure url="{link}"/>'
                f'<torznab:attr name="infohash" value="{encoded}"/>'
                '<torznab:attr name="downloadvolumefactor" value="invalid"/>'
                '<torznab:attr name="seeders" value="0"/></item>')
    # 真实解析索引响应，验证异步搜索阶段只读索引，不提前下载种子。
    api = AsyncMock(return_value=xml + "</channel></rss>")
    invoke = AsyncMock(side_effect=lambda func, *args: func(*args))
    resources = Mock(blocking=invoke, database=invoke)
    resources.http.get_text = api
    source = Mock(domain="https://index.test/", pri=1)
    index = Mock(parse_and_cache=_IIndexClient.parse_and_cache)
    index.search_url.return_value = "https://index.test/api"
    index.finish_search.side_effect = lambda rows, *args: rows
    with patch.object(TorznabCache, "get", return_value=None), patch.object(TorznabCache, "set"), \
            patch.object(RequestUtils, "get_limited", return_value=(None, payload)) as fetch:
        rows = asyncio.run(search_sites(resources, index, [source], 1, "Example", {}, None, Mock(), "test"))
        assert len(rows) == 11 and rows[0]["seeders"] == 0
        api.assert_awaited_once()
        fetch.assert_not_called()
        assert rows[0]["infohash"] == digest
        assert Torrent.fetch_url(rows[6]["enclosure"], infohash=digest) == (magnet, "")
        fetch.assert_not_called()
        item = MetaBase("Example S01E02")
        item.title, item.type = "Example", MediaType.TV
        item.infohash = rows[0]["infohash"]
        item.set_torrent_info(enclosure=rows[0]["enclosure"], seeders=0, size=1)
        db = DbHelper()
        assert db.insert_search_results([item], keyword="example")
        db.release_session()
        saved = db.get_search_results_by_keyword("example")[0]
        assert saved.INFOHASH == digest and saved.SEEDERS == 0
        d = object.__new__(inspect.getclosurevars(Downloader).nonlocals["cls"])
        eps, obj = d.get_torrent_episodes(saved.ENCLOSURE, infohash=saved.INFOHASH)
        assert eps == [2] and obj.content == payload
        d._default_client_type = DownloaderType.QB
        client = Mock()
        d.clients = {DownloaderType.QB.value: client}
        d.get_download_setting = Mock(return_value={"is_paused": "1"})
        d.dbhelper = Mock()
        d.dbhelper.insert_download_history.side_effect = RuntimeError()
        assert d.download(item, download_dir="/tmp", download_setting=1, torrent_file=obj)[0]
        assert client.add_torrent.call_args.args[0] == payload
        fetch.assert_called_once()
        client.add_torrent.assert_called_once()

    # 备用包需要独立预检，不能把首选包的内容或检查结果套给另一条。
    def candidate(link, media_type=MediaType.TV):
        media = MetaBase("Example")
        media.title, media.type, media.tmdb_id = "Example", media_type, 123
        media.enclosure, media.save_path, media.download_setting = link, "/tmp", 1
        return media

    a, b = candidate(url), candidate(url + "2")
    d.message = Mock()
    d.dbhelper = Mock()
    client.reset_mock()
    with patch.object(RequestUtils, "get_limited", side_effect=[(None, b"invalid"), (None, payload)]) as fetch:
        accepted, left = d.batch_download(None, [a, b], {123: [{"season": 1, "total_episodes": 1}]})
        assert accepted == [b] and not left
        assert fetch.call_count == 2
        client.add_torrent.assert_called_once()
        assert client.add_torrent.call_args.args[0] == payload

    # 挑选部分剧集失败时，不得消掉缺集或尝试第二次提交。
    for download_type in (DownloaderType.QB, DownloaderType.TR):
        d._default_client_type = download_type
        d.clients = {download_type.value: client}
        for success in (False, True):
            client.reset_mock()
            with patch.object(RequestUtils, "get_limited", return_value=(None, payload)) as fetch, \
                    patch.object(d, "set_files_status", return_value=[2] if success else []):
                accepted, left = d.batch_download(None, [a, b], {123: [{"season": 1, "episodes": [2]}]})
                assert bool(left) != success
                client.add_torrent.assert_called_once()
                assert client.add_torrent.call_args.kwargs["is_paused"]
                assert client.start_torrents.called == success
                fetch.assert_called_once()

    # 首次提交结果不明时，不能向另一个来源重复下单。
    client.reset_mock()
    client.add_torrent.return_value = None
    with patch.object(RequestUtils, "get_limited", return_value=(None, payload)) as fetch:
        movies = [candidate(url, MediaType.MOVIE), candidate(url + "2", MediaType.MOVIE)]
        accepted, _ = d.batch_download(None, movies)
        assert not accepted
        fetch.assert_called_once()
        client.add_torrent.assert_called_once()

    def response(body=b"", status=200, location=None):
        r = requests.Response()
        r.status_code, r.url = status, url
        r.request = requests.Request("GET", url).prepare()
        r.raw = HTTPResponse(body=BytesIO(body), preload_content=False)
        if location:
            r.headers["Location"] = location
        return r

    def resolve(*replies, expected=digest):
        with patch("requests.adapters.HTTPAdapter.send", side_effect=replies) as send:
            result, error = Torrent.fetch_url(url, infohash=expected)
            assert send.call_count == len(replies)
            assert all(call.kwargs["verify"] for call in send.call_args_list)
            assert bool(result) != bool(error)
            return result

    assert resolve(response(status=302, location="/next"), response(payload)).content == payload
    assert resolve(response(status=302, location=magnet)) == magnet
    assert resolve(response(magnet.encode())) == magnet
    for error in [response(status=404), requests.ConnectTimeout()]:
        assert resolve(error) == "magnet:?xt=urn:btih:" + digest
    assert resolve(response(status=404), expected="bad") is None
    for error in [response(status=code) for code in (401, 403, 429, 500)] + [
            requests.ReadTimeout(), requests.exceptions.SSLError(), response(b"<html>"),
            response(), response(payload + b"tail"), response(b"magnet:?xt=urn:btih:broken"),
            response((magnet + "\n" + magnet).encode()), response(status=302, location="file:///tmp/test")]:
        assert resolve(error) is None
    assert resolve(response(payload), expected="0" * 40) is None
    assert resolve(response(magnet.encode()), expected="0" * 40) is None
    assert resolve(*(response(status=302, location="/loop") for _ in range(6))) is None
    assert Torrent.fetch_url("magnet:?xt=urn:btmh:1220" + "a" * 64)[0]
    assert not Torrent.fetch_url("magnet:?xt=urn:btih:")[0]


if __name__ == "__main__":
    from unittest.mock import patch
    with patch("socket.socket.connect", side_effect=AssertionError("测试禁止联网")):
        run_checks()
