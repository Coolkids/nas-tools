"""从定时订阅入口验证下载历史，隔离应用的全局配置和数据库。"""
import inspect
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest


HASH = "5c0d3700e9defd22f597d466422864dc5724d89b"
MAGNET = "magnet:?xt=urn:btih:" + HASH


@pytest.mark.parametrize("response", ["metadata", "Ok.", "Fails."])
def test_scheduled_download_history(database, response):
    run_subscription(response)


def run_subscription(response):
    from qbittorrentapi.torrents import TorrentsAddedMetadata
    from app.downloader.client.qbittorrent import Qbittorrent
    from app.downloader.downloader import Downloader, DownloaderType
    from app.media.meta import MetaBase
    from app.searcher import Searcher
    from app.runtime.lifecycle import runtime
    from app.subscribe import DbHelper, MediaType, Subscribe
    from web.action import WebAction

    root = Path(os.environ["NASTOOL_CONFIG"]).parent
    save_path = str(root)
    title = "订阅测试动漫"
    from app.storage.unit import transaction
    rid = 1
    with transaction() as db:
        db.insert("rss_tvs", id=rid, name=title, keyword=title, tmdbid="12345", season="S01",
                  total=3, total_ep=3, lack=2, state="R", save_path=save_path,
                  **dict.fromkeys("year image search_sites over_edition filter_order filter_restype filter_pix filter_rule filter_team download_setting fuzzy_match current_ep desc note".split()))
        db.insert("rss_tv_episodes", rssid=str(rid), episodes="2,3")
        db.insert("download_history", title=title, type="动漫", tmdbid="12345",
                  torrent=title + " S01E01", date="2020-01-01 00:00:00",
                  **dict.fromkeys("year vote poster overview enclosure site desc".split()))

    # 模拟索引器只找到第二集，第三集仍需继续订阅。
    episode = MetaBase(title + " S01E02")
    episode.title, episode.tmdb_id, episode.type = title, 12345, MediaType.ANIME
    episode.begin_season, episode.begin_episode = 1, 2
    episode.poster_path = "/poster.jpg"
    episode.set_torrent_info(site="测试站", enclosure=MAGNET)
    episode.set_download_info(save_path=save_path)
    qb = object.__new__(Qbittorrent)
    qb.qbc = Mock()
    qb.qbc.torrents_add.return_value = TorrentsAddedMetadata({
        "added_torrent_ids": [HASH], "failure_count": 0, "pending_count": 0, "success_count": 1
    }) if response == "metadata" else response

    # 绕开单例的外部连接初始化，保留真实批量选集和下载逻辑。
    downloader = object.__new__(inspect.getclosurevars(Downloader).nonlocals["cls"])
    downloader._default_client_type = DownloaderType.QB
    downloader.clients = {DownloaderType.QB.value: qb}
    downloader.dbhelper = DbHelper()
    downloader.message = Mock()
    downloader.get_default_download_setting = Mock(return_value=None)
    downloader.get_download_setting = Mock(return_value={"is_paused": "1"})
    downloader.check_exists_medias = Mock(return_value=(False, {}, []))
    searcher = object.__new__(Searcher)
    searcher.downloader = downloader
    searcher.indexer = Mock()
    searcher.indexer.search_async = AsyncMock(return_value=[episode])
    searcher.progress = searcher.message = Mock()
    searcher.message.get_search_types.return_value = []
    sub = object.__new__(Subscribe)
    sub.dbhelper, sub.downloader, sub.searcher = downloader.dbhelper, downloader, searcher
    info = MetaBase(title)
    info.title, info.tmdb_id, info.type = title, 12345, MediaType.ANIME
    info.tmdb_info = {"id": 12345}
    with patch.object(sub, "_Subscribe__get_media_info", return_value=info):
        sub.subscribe_search_all()
        searcher.indexer.search_async.assert_awaited_once()

    qb.qbc.torrents_add.assert_called_once()
    assert qb.qbc.torrents_add.call_args.kwargs["urls"] == MAGNET
    success = response != "Fails."
    rows, _ = sub.dbhelper.get_download_history_page()
    print("下载历史", [(r.ID, r.TORRENT, r.DATE, r.ENCLOSURE) for r in rows])
    assert len(rows) == (2 if success else 1)
    assert rows[-1].TORRENT == title + " S01E01"
    if success:
        assert rows[0].ENCLOSURE == MAGNET and rows[0].TYPE == "动漫"
    assert sub.dbhelper.get_rss_tv_episodes(rid) == ([3] if success else [2, 3])
    action = object.__new__(WebAction)
    action.dbhelper = sub.dbhelper
    with patch("web.action.FileTransfer") as transfer:
        transfer.return_value.get_media_exists_flag.return_value = False, None
        page = action.get_recommend({"type": "DOWNLOADED", "cursor": None})
    assert page["code"] == 0
    assert [item["history_id"] for item in page["Items"]] == [row.ID for row in rows]
    if success:
        assert page["Items"][0]["resource"] == episode.org_string
    print(response, "最近下载：", [item["resource"] for item in page["Items"]])
