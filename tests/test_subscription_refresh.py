"""用独立临时数据库验证订阅检索顺序和进度。"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.subscribe import Subscribe, DbHelper, Media, MediaType


@pytest.fixture
def service(database):
    sub = object.__new__(Subscribe)
    sub.dbhelper = DbHelper()
    sub.media = Mock()
    sub.media.get_tmdb_season_episodes_num = Media.get_tmdb_season_episodes_num
    sub.metahelper = Mock()
    sub.downloader = Mock()
    sub.searcher = Mock()
    yield sub


@pytest.mark.parametrize("total,manual,missing,expected", [
    (72, None, [59, 60], list(range(59, 73))),
    (72, None, [30, 59, 60], [30, *range(59, 73)]),
    (58, None, [30, 59, 60], [30]),
    (72, 60, [59, 60], [59, 60]),
    (60, None, [59, 60], [59, 60]),
    (0, 60, [59, 60], [59, 60]),
    (0, None, [59, 60], None),
])
def test_refresh_before_search(service, monkeypatch, total, manual, missing, expected):
    from app import subscribe
    from app.runtime.lifecycle import runtime
    from unittest.mock import AsyncMock
    from app.storage.unit import transaction
    rid = 1
    with transaction() as db:
        db.insert("rss_tvs", id=rid, name="药屋少女的呢喃", tmdbid="220542", season="S01",
                  total=60, total_ep=manual, lack=len(missing), state="R",
                  **dict.fromkeys("year keyword image search_sites over_edition filter_order filter_restype filter_pix filter_rule filter_team save_path download_setting fuzzy_match current_ep desc note".split()))
        db.insert("rss_tv_episodes", rssid=str(rid), episodes=",".join(map(str, missing)))
    info = Mock(title="药屋少女的呢喃", tmdb_id=220542, year=2023, overview="", release_date="", vote_average=8)
    info.get_poster_image.return_value = info.get_message_image.return_value = ""
    info.get_season_seq.return_value = "1"
    monkeypatch.setattr(subscribe, "MetaInfo", lambda **kwargs: info)
    info.tmdb_info = {"seasons": [{"season_number": 1, "episode_count": total}]}
    service.media.get_tmdb_info.return_value = info.tmdb_info
    service.downloader.check_exists_medias.return_value = False, {}, []
    service.searcher.search_one_async = AsyncMock(side_effect=lambda resources, **kw: (False, kw["no_exists"], None, None))
    service.subscribe_search_tv(rssid=rid)
    service.media.get_tmdb_info.assert_called_once_with(mtype=MediaType.TV, tmdbid="220542", cache=False)
    saved = service.dbhelper.get_rss_tvs(rssid=rid)[0]
    assert saved.STATE == "R"
    assert saved.TOTAL_EP == manual
    if expected is None:
        service.downloader.check_exists_medias.assert_not_called()
        service.searcher.search_one_async.assert_not_awaited()
        assert saved.TOTAL == 60 and saved.LACK == 2
        return
    effective = manual or total
    assert saved.TOTAL == effective and saved.LACK == len(expected)
    assert service.dbhelper.get_rss_tv_episodes(rid) == expected
    service.downloader.check_exists_medias.assert_called_once_with(
        meta_info=info, total_ep={1: effective}, tv_info=info.tmdb_info)
    assert service.searcher.search_one_async.await_args.kwargs["no_exists"][220542][0]["episodes"] == expected


def test_history_identity_and_cursor(service):
    media = Mock(type=MediaType.TV, title="同名剧", year=2025, vote_average=8, overview="",
                 org_string="第一集", enclosure="", description="", site="测试")
    media.get_poster_image.return_value = ""
    for media.tmdb_id, media.title, media.org_string in [
        (1, "同名剧", "第一集"), (2, "同名剧", "第一集"), (1, "修改剧名", "第二集")
    ]:
        assert service.dbhelper.insert_download_history(media)
    first, cursor = service.dbhelper.get_download_history_page(page_size=1)
    assert cursor
    second, cursor = service.dbhelper.get_download_history_page(page_size=1, cursor=cursor)
    assert cursor
    third, end = service.dbhelper.get_download_history_page(page_size=1, cursor=cursor)
    assert end is None
    rows = first + second + third
    assert len({row.ID for row in rows}) == 3
    assert [(row.TMDBID, row.TITLE, row.TORRENT) for row in rows] == [
        ("1", "修改剧名", "第二集"), ("2", "同名剧", "第一集"), ("1", "同名剧", "第一集")
    ]
    matches, end = service.dbhelper.get_download_history_page(keyword="第一集")
    assert end is None
    assert [row.ID for row in matches] == [row.ID for row in second + third]


@pytest.mark.parametrize("summary", [True, False])
def test_download_events(service, monkeypatch, summary):
    import json
    from web.http import _context, RequestData
    from starlette.requests import Request
    from web import download_stream as stream
    tasks = [dict(id=i, name=str(i), progress=0) for i in range(4)]
    changed = [dict(tasks[0], progress=50), *tasks[1:]]
    monkeypatch.setattr(stream, "current_tasks", Mock(side_effect=[tasks, tasks, changed, []]))
    monkeypatch.setattr(stream._feed, "_interval", .05)
    from app.downloader import task_metadata as metadata
    from threading import Event
    from concurrent.futures import wait
    import app.media
    monkeypatch.setattr(metadata, "_results", {})
    monkeypatch.setattr(metadata, "_pending", {})
    release = Event()
    def recognize(title):
        assert release.wait(5)
        item = Mock(poster_path="/poster.jpg")
        item.get_title_string.return_value = "标题" + title
        item.get_season_episode_string.return_value = "S01E01"
        return item
    engine = Mock()
    engine.get_media_info.side_effect = recognize
    monkeypatch.setattr(app.media, "Media", lambda: engine)
    import asyncio
    from unittest.mock import AsyncMock

    async def check_stream():
        resources = Mock(database=AsyncMock(side_effect=lambda func, *args: func(*args)))
        scope = dict(type="http", method="GET", path="/", headers=[], query_string=f"summary={int(summary)}".encode())
        token = _context.set(RequestData(Request(scope)))
        try:
            response = stream.stream.__wrapped__()
        finally:
            _context.reset(token)
        events = response.factory(resources)

        async def packet():
            frame = await asyncio.wait_for(anext(events), 2)
            return json.loads(frame.removeprefix("data: "))

        try:
            first = await packet()
            assert response.media_type == "text/event-stream"
            assert first["total"] == 4 and len(first["result"]) == (3 if summary else 4)
            assert "title" not in first["result"][0]
            # 识别阻塞时仍能推送进度，同时打开另一页不能重复提交。
            assert (await packet())["result"][0]["progress"] == 50
            metadata.download_snapshot(tasks, summary=not summary)
            assert len(metadata._pending) == 4
            futures = list(metadata._pending.values())
            release.set()
            assert not wait(futures, timeout=5).not_done
            full = metadata.download_snapshot(changed)
            assert full["result"][3]["title"] == "标题3 S01E01"
            assert full["result"][0]["progress"] == 50
            assert full["result"][0]["image"] == "/poster.jpg"
            assert engine.get_media_info.call_count == 4
            assert (await packet())["result"] == []
        finally:
            release.set()
            await events.aclose()

    asyncio.run(check_stream())


@pytest.mark.parametrize("existing", [False, True])
def test_history_upgrade(service, existing):
    from migration.convert import document
    row = {"ID": 1, "NAME": "旧记录"}
    if existing:
        row["KEYWORD"] = "已有词"
    value = document({"_id": 1, "row": row}, ["ID"], "RSS_HISTORY")
    assert (value["name"], value.get("keyword")) == ("旧记录", "已有词" if existing else None)


@pytest.mark.parametrize("rtype", ["MOV", "TV"])
@pytest.mark.parametrize("keyword", ["[字幕组] 药屋 & Maomao + 1080p", "", None])
def test_history_keyword(service, monkeypatch, rtype, keyword):
    from app.storage.unit import transaction
    from web import action
    model = "rss_movies" if rtype == "MOV" else "rss_tvs"
    with transaction() as db:
        rid = 8100 + [None, "", "other"].index(keyword if not keyword else "other")
        row = dict(id=rid, name="历史回填", tmdbid="123", year="2025", keyword=keyword)
        if rtype == "TV":
            row.update(season="S02", total=12, current_ep=3)
        db.insert(model, **row)
    service.message = Mock()
    media = Mock(type=MediaType.MOVIE if rtype == "MOV" else MediaType.TV, overview="简介")
    media.get_poster_image.return_value = ""
    service.finish_rss_subscribe(rid, media)
    api = object.__new__(action.WebAction)
    api.dbhelper = service.dbhelper
    result = api.get_rss_history({"type": rtype, "keyword": "历史回填"})
    item = next(x for x in result["result"] if x["RSSID"] == str(rid))
    assert item["KEYWORD"] == keyword
    with transaction(read_only=True) as db:
        assert db.get(model, rid) is None
    add = Mock(return_value=(0, "", None))
    monkeypatch.setattr(action, "Subscribe", lambda: Mock(add_rss_subscribe=add))
    assert api._WebAction__re_rss_history({"rssid": item["ID"], "type": rtype})["code"] == 0
    assert add.call_args.kwargs["keyword"] == keyword
    assert add.call_args.kwargs["mtype"] == media.type
    if rtype == "TV":
        assert add.call_args.kwargs["season"] == 2
        assert add.call_args.kwargs["current_ep"] == 3


BT_HASH = "5c0d3700e9defd22f597d466422864dc5724d89b"
MAGNET = "magnet:?xt=urn:btih:" + BT_HASH


@pytest.mark.parametrize("placeholder", [
    BT_HASH, " " + BT_HASH.upper() + " ", "urn:btih:" + BT_HASH,
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", "a2" * 32, "urn:btmh:1220" + "ab" * 32,
    MAGNET, MAGNET.upper(), "", None, "   ",
])
def test_download_waits_for_title(service, monkeypatch, placeholder):
    import app.media
    from app.downloader import task_metadata as metadata
    monkeypatch.setattr(metadata, "_results", {})
    monkeypatch.setattr(metadata, "_pending", {})
    engine = Mock()
    media = engine.get_media_info.return_value
    media.get_title_string.return_value = "测试动漫"
    media.get_season_episode_string.return_value = "S01E02"
    media.poster_path = "/poster.jpg"
    monkeypatch.setattr(app.media, "Media", lambda: engine)
    task = dict(id=BT_HASH, name=placeholder, progress=0)
    metadata.remember_download(Mock(org_string=placeholder, tmdb_info={"id": 1}))
    for summary in (True, False):
        task["progress"] += 1
        snapshot = metadata.download_snapshot([task], summary=summary, wait=True)
        assert snapshot == {"code": 0, "total": 1, "result": [task]}
    engine.get_media_info.assert_not_called()
    assert not metadata._pending and not metadata._results

    # 同一任务有了真实标题后才识别，文件名中的哈希不应导致误过滤。
    task["name"] = f"测试动漫 S01E02 [{BT_HASH}].mkv"
    for summary in (False, True):
        task["progress"] += 1
        result = metadata.download_snapshot([task], summary=summary, wait=True)["result"][0]
        assert result["title"] == "测试动漫 S01E02"
        assert result["progress"] == task["progress"]
    engine.get_media_info.assert_called_once_with(title=task["name"])


@pytest.mark.parametrize("suffix,expected", [
    ("", ""), ("&dn=", ""), ("&dn=" + BT_HASH + "&tr=udp://tracker", ""),
    ("&dn=%E5%8A%A8%E6%BC%AB+S01E02&tr=udp://tracker", "动漫 S01E02"),
    ("&tr=udp://tracker&dn=A%26B%2BC&xl=500", "A&B+C"),
    ("&dn=magnet%3A%3Fxt%3Durn%3Abtih%3A" + BT_HASH, ""),
])
def test_magnet_display_name(suffix, expected):
    from app.utils.torrent import Torrent
    assert Torrent.get_magnet_title(MAGNET + suffix) == expected


@pytest.mark.parametrize("movie", [True, False])
def test_interrupted_subscription_search(service, movie):
    import asyncio
    from unittest.mock import AsyncMock
    from app.runtime.lifecycle import runtime
    from app.subscribe import recover_subscription_searches

    helper = service.dbhelper
    load = helper.get_rss_movies if movie else helper.get_rss_tvs
    for index, state in enumerate(("S", "D", "R"), 1):
        media = Mock(title=f"恢复订阅{index}", year=2025, tmdb_id=index)
        media.get_message_image.return_value = ""
        media.get_season_string.return_value = "S01"
        if movie:
            assert helper.insert_rss_movie(media, state=state) == 0
        else:
            assert helper.insert_rss_tv(media, total=10, state=state) == 0
    rid = load(state="S")[0].ID
    queued = load(state="D")[0].ID
    runtime.service(recover_subscription_searches).result(10)
    assert load(rssid=rid)[0].STATE == "R"
    assert load(rssid=queued)[0].STATE == "D"
    assert len(load(state="R")) == 2

    async def exercise(resources):
        started = asyncio.Event()

        async def wait_for_cancel(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        prepare = Mock(return_value={"media_info": media})
        if movie:
            service._prepare_movie = prepare
        else:
            service._prepare_tv = prepare
        service.searcher.search_one_async = AsyncMock(side_effect=wait_for_cancel)
        search = asyncio.create_task(service.search_async(resources, movie=movie, rssid=rid))
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert (await resources.database(load, None, rid))[0].STATE == "S"
            await service.search_async(resources, movie=movie, rssid=rid)
            service.searcher.search_one_async.assert_awaited_once()
        finally:
            search.cancel()
            with pytest.raises(asyncio.CancelledError):
                await search
        assert (await resources.database(load, None, rid))[0].STATE == "R"
        # 取消后应能再次手动刷新，搜索报错也应恢复状态。
        service.searcher.search_one_async.side_effect = RuntimeError("模拟搜索失败")
        await service.search_async(resources, movie=movie, rssid=rid)
        assert service.searcher.search_one_async.await_count == 2

    runtime.service(exercise).result(15)
    assert load(rssid=rid)[0].STATE == "R"
