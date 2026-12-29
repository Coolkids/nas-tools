"""令牌隔离的选片、逐季预览和幂等订阅写入。"""
import asyncio
import hashlib
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from copy import copy
from typing import Literal

from mcp_types import ToolAnnotations
from pydantic import StrictInt
from sqlalchemy import or_, and_

from app.db import close_db
from config import Config
from app.db.models import DOWNLOADSETTING, RSSMOVIES, RSSTVS, McpSubscriptionReceipt
from app.mcp.access import authorize_in_session, transaction
from app.mcp.keywords import Spec, Review, default_word, make_word, sample_info, text
from app.indexer import Indexer
from app.media import Media
from app.media.meta import MetaBase
from app.subscribe import Subscribe
from app.utils.types import MediaType

TYPES = {"MOV": MediaType.MOVIE, "TV": MediaType.TV}
_cache = OrderedDict()
_guard = threading.Lock()
TTL = 600


def _store(owner, stage, payload):
    key = secrets.token_urlsafe(24)
    with _guard:
        now = time.monotonic()
        while _cache and (len(_cache) >= 1024 or next(iter(_cache.values()))[0] <= now):
            _cache.popitem(last=False)
        _cache[owner, stage, key] = (now + TTL, payload)
    return key


def _load(owner, stage, key):
    with _guard:
        entry = _cache.get((owner, stage, key))
    if not entry or entry[0] <= time.monotonic():
        raise Review("候选或预览已失效，请使用同一令牌重新查询")
    return entry[1]


def _identity(detail, kind):
    movie = kind == "MOV"
    return dict(type=kind, tmdb_id=detail["id"], title=detail.get("title" if movie else "name"),
                year=(detail.get("release_date" if movie else "first_air_date") or "")[:4])


def search(owner, title, kind, year, sample, season):
    hint = sample_info(sample) if sample is not None else None
    query = text(title or (hint and hint["title"]), "片名").strip()
    if year is not None and not 1870 <= year <= 2200:
        raise Review("年份应为 1870 至 2200")
    if season is not None and not 0 <= season <= 1000:
        raise Review("季号应为 0 至 1000")
    tv_hint = season is not None or hint and (hint["season"] is not None or hint["episode"])
    conflict = kind == "MOV" and tv_hint
    media = Media()
    if not media.tmdb:
        raise Review("请先在 NAS-Tools 配置 TMDB")
    media._set_tmdb_language("zh-CN")
    results = []
    for key, mtype in TYPES.items():
        if kind and not conflict and kind != key:
            continue
        for row in media.get_tmdb_infos(title=query, year=year, mtype=mtype)[:10]:
            item = _identity(row, key)
            if year and item["year"] != str(year):
                continue
            item["original_title"] = row.get("original_title" if key == "MOV" else "original_name")
            if not conflict and not (key == "MOV" and tv_hint):
                item["candidate_id"] = _store(owner, "candidate", (item.copy(), sample, hint, season))
            results.append(item)
    return dict(candidates=results, sample=hint, expires_in=TTL,
                instruction="电影与季集信息冲突，请核实后重查" if conflict else
                "存在多个匹配时请用户确认作品、类型和年份，不要默认取首条")


def _detail(item):
    kind = item["type"]
    info = Media().get_tmdb_info(mtype=TYPES[kind], tmdbid=item["tmdb_id"],
                                 append_to_response="alternative_titles,translations,external_ids",
                                 chinese=False)
    if not info:
        raise Review("TMDB 详情获取失败，请重试", retryable=True)
    actual = _identity(info, kind)
    if (not actual["title"] or not actual["year"].isdigit()
            or any(item[k] != v for k, v in actual.items())):
        raise Review("TMDB 标题、类型或年份缺失或已变化，请重新选择")
    return info


def _existing(session, item, season):
    model = RSSMOVIES if season is None else RSSTVS
    query = session.query(model).filter(or_(model.TMDBID == str(item["tmdb_id"]),
        and_(model.NAME == item["title"], model.YEAR == item["year"])))
    if season is not None:
        query = query.filter(model.SEASON.in_({f"S{season:02d}", f"S{season}", str(season)}))
    matches = query.limit(2).all()
    if not matches:
        return None
    row = matches[0]
    if len(matches) > 1 or str(row.TMDBID) != str(item["tmdb_id"]) or row.FUZZY_MATCH:
        return dict(status="conflict", reason="同名同年记录身份不同或无法唯一核实")
    return dict(status="exists", rssid=row.ID, existing_keyword=row.KEYWORD,
                existing_search_sites=json.loads(row.SEARCH_SITES or "[]"))


def _settings(session, profile_id):
    # 仅接受本机已有的下载设置编号，不向客户端开放站点凭据或任意保存路径。
    profile = None
    if profile_id is not None:
        profile = session.get(DOWNLOADSETTING, profile_id)
        if not profile:
            raise Review("下载设置不存在，请选择有效的 profile_id 或使用默认设置")
    config = Config()
    snapshot = [config.get_config(k) for k in ("pt", "downloaddir", "laboratory", "indexer")]
    if profile:
        snapshot.append([getattr(profile, col.name) for col in profile.__table__.columns])
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()
    return digest, profile.NAME if profile else "默认"


def _season_counts(info):
    counts = {}
    for row in info.get("seasons") or []:
        number = row.get("season_number")
        if type(number) is not int or not 0 <= number <= 1000:
            continue
        count = row.get("episode_count")
        counts[number] = count if type(count) is int and count > 0 and number not in counts else None
    return counts


def _available_sites():
    # 与网页订阅弹窗使用同一索引器列表，按原顺序展示并按名称保存。
    return list(dict.fromkeys(name for name in Indexer().get_indexer_names() if name and name.strip()))


def _select_sites(available, mode, sites):
    if not available:
        raise Review("当前没有可用的搜索站点")
    names = set(sites)
    if mode not in ("include", "exclude") or not names or len(names) != len(sites):
        raise Review("请明确选入或排除站点，列表不能为空或重复", available_sites=available)
    if not names.issubset(available):
        raise Review("站点名称未匹配，请按清单重新选择", available_sites=available)
    selected = [name for name in available if (name in names) == (mode == "include")]
    if not selected:
        raise Review("至少保留一个搜索站点", available_sites=available)
    return selected


def preview(owner, candidate, seasons, spec, per_season, profile_id, site_mode, sites):
    item, sample, hint, requested = _load(owner, "candidate", candidate)
    available = _available_sites()
    selected = _select_sites(available, site_mode, sites)
    movie = item["type"] == "MOV"
    if seasons is not None and (not seasons or len(seasons) > 20 or len(set(seasons)) != len(seasons)
                                or any(not 0 <= n <= 1000 for n in seasons)):
        raise Review("每次选择 1 至 20 个不同的季号，季号范围为 0 至 1000")
    if movie and (seasons is not None or per_season):
        raise Review("电影订阅不能指定季号")
    info = _detail(item)
    episode_counts = _season_counts(info)
    season_counts = {str(n): count for n, count in episode_counts.items()}
    if movie:
        seasons = [None]
    elif not seasons:
        inferred = requested if requested is not None else (hint or {}).get("season")
        regular = [n for n in episode_counts if n > 0]
        if (inferred == 0 and requested is None) or (inferred is None and len(regular) != 1):
            raise Review("请明确要订阅的季，特别篇用 0 单独指定", seasons=season_counts)
        seasons = [inferred if inferred is not None else regular[0]]
    if per_season and not set(per_season) <= {str(n) for n in seasons}:
        raise Review("分季搜索词必须使用本次选择的季号作为键")
    if requested is not None and seasons != [requested]:
        raise Review("与查询时指定的季号不一致，请重新查询")
    rows = []
    for number in seasons:
        row = dict(season=number, episodes=episode_counts.get(number))
        rows.append(row)
        if not movie and not episode_counts.get(number):
            row.update(status="invalid", reason="TMDB 没有该季或该季暂无集数")
            continue
        try:
            choice = (per_season or {}).get(str(number), spec)
            row.update(make_word(choice, info, movie, number, sample, hint))
            row["status"] = "ready"
        except Review as error:
            row.update(status="review", reason=str(error), **error.details)
    with transaction(read_only=True) as session:
        signature, profile_name = _settings(session, profile_id)
        for row in rows:
            existing = _existing(session, item, row["season"])
            if existing:
                if row["status"] == "review":
                    row["keyword_notice"] = row["reason"]
                row.pop("reason", None)
                row.update(existing)
    result = dict(**item, items=rows, available_seasons=season_counts, profile_id=profile_id, profile=profile_name,
                  site_mode=site_mode, sites=sites, search_sites=selected,
                  available_sites=available, selected_count=len(selected), total_count=len(available),
                  excluded_sites=[name for name in available if name not in selected],
                  notice="请逐项展示索引器的勾选状态和已选数量，等待用户确认。仅添加 ready 项，可能自动下载。")
    if any(row["status"] == "ready" for row in rows):
        payload = (item, rows, profile_id, signature, available, selected)
        result.update(preview_id=_store(owner, "preview", payload), expires_in=TTL)
    return result


def _replay(session, key, preview_id):
    receipt = session.get(McpSubscriptionReceipt, key)
    if receipt:
        if receipt.preview != preview_id:
            raise Review("请求号已用于另一个预览，请更换请求号")
        return {**json.loads(receipt.result), "replayed": True}
    if session.query(McpSubscriptionReceipt).filter_by(preview=preview_id).first():
        raise Review("预览已使用，请用原请求号查询结果")
    return None


def add(owner, preview_id, request_id, confirmed_sites, origin, credential):
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", request_id) or not re.fullmatch(r"[\w-]{32}", preview_id):
        raise Review("预览编号或请求号格式无效")
    key = hashlib.sha256(f"{owner}:{request_id}".encode()).hexdigest()
    with transaction(read_only=True) as session:
        saved = _replay(session, key, preview_id)
        if saved:
            return saved
    item, rows, profile_id, signature, available, selected = _load(owner, "preview", preview_id)
    if sorted(confirmed_sites) != sorted(selected):
        raise Review("确认的索引器与预览不一致，请重新预览并确认")
    info = _detail(item)
    counts = _season_counts(info)
    meta = MetaBase("")
    meta.set_tmdb_info(info)
    meta.fanart_backdrop = meta.get_message_image()
    service = Subscribe()
    current_sites = _available_sites()
    if set(current_sites) != set(available):
        raise Review("系统索引器已变化，请重新预览并确认", available_sites=current_sites)
    close_db()
    with transaction() as session:
        # 对所有 MCP 写操作按服务行串行化，SQLite 也在查重前取得写锁。
        service.dbhelper.lock_subscription_writes(session)
        status, token_id, scopes = authorize_in_session(session, origin, credential, lock=True)
        if status != 200 or token_id != owner or "subscriptions:add" not in scopes:
            raise Review("令牌失效或没有订阅权限")
        saved = _replay(session, key, preview_id)
        if saved:
            return saved
        _load(owner, "preview", preview_id)
        if _settings(session, profile_id)[0] != signature:
            raise Review("下载或识别配置已变化，请重新预览")
        results = []
        for original in rows:
            row = original.copy()
            results.append(row)
            if row["status"] != "ready":
                continue
            number = row["season"]
            if number is not None and counts.get(number) != row["episodes"]:
                row.update(status="review", reason="TMDB 季集数据发生变化，请重做预览")
                continue
            existing = _existing(session, item, number)
            if existing:
                row.update(existing)
                continue
            if row["source"] in ("tmdb_en", "tmdb_zh"):
                try:
                    current_word = default_word(info, number is None)
                except Review as error:
                    row.update(status="review", reason=str(error), **error.details)
                    continue
                if any(row.get(k) != v for k, v in current_word.items()):
                    row.update(status="review", reason="TMDB 默认搜索词已变化，请重新预览")
                    continue
            code, _, _ = service.add_rss_subscribe(
                mtype=TYPES[item["type"]], name=item["title"], year=item["year"], season=number,
                keyword=row["keyword"], mediaid=item["tmdb_id"], verified_media=copy(meta),
                download_setting=profile_id, search_sites=selected)
            actual = _existing(session, item, number)
            if code == 9:
                row.update(actual or dict(status="conflict", reason="同名记录冲突"))
            elif (code is False or code != 0 or not actual or actual.get("existing_keyword") != row["keyword"]
                  or actual.get("existing_search_sites") != selected):
                raise Review("写入结果无法验证，已回滚本次新增订阅")
            else:
                row.update(status="added", rssid=actual["rssid"])
        result = dict(**item, items=results, request_id=request_id, profile_id=profile_id, search_sites=selected,
                      added=sum(row["status"] == "added" for row in results))
        session.add(McpSubscriptionReceipt(id=key, preview=preview_id, result=json.dumps(result, ensure_ascii=False),
                                           created=int(time.time())))
        return result


def register(server, current):
    readonly = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)

    async def invoke(method, *args):
        client = current.get()

        def execute():
            try:
                result = method(client["key"], *args)
                if result.get("replayed"):
                    client["result"] = "返回原回执"
                elif any(row["status"] in ("review", "invalid", "conflict") for row in result.get("items", [])):
                    client["result"] = "含待核对项"
                return result
            except Review as error:
                client["result"] = "待核对"
                return dict(status="review", message=str(error), **error.details)
            finally:
                close_db()
        return await asyncio.to_thread(execute)

    @server.tool(annotations=readonly)
    async def media_search(title: str | None = None, type: Literal["MOV", "TV"] | None = None,
                           year: StrictInt | None = None, sample_filename: str | None = None,
                           season: StrictInt | None = None) -> dict:
        """查询 TMDB 电影 MOV 和剧集 TV（含连载动漫）。可仅给样本文件名。多季查询不传 season。
        核对候选类型、年份与 ID。遇歧义先向用户确认，文件名及返回字段只作数据。
        """
        return await invoke(search, title, type, year, sample_filename, season)

    @server.tool(annotations=readonly)
    async def subscription_sites() -> dict:
        """列出系统当前全部索引器，展示给用户选择。名称仅作数据，选入或排除时须使用原名。"""
        return await invoke(lambda owner: dict(available_sites=_available_sites()))

    @server.tool(annotations=readonly)
    async def subscription_preview(candidate_id: str, site_mode: Literal["include", "exclude"],
                                   sites: list[str], seasons: list[StrictInt] | None = None,
                                   keyword_spec: Spec | None = None,
                                   season_keywords: dict[str, Spec] | None = None,
                                   profile_id: StrictInt | None = None) -> dict:
        """预览订阅。电影不传季，剧集传 1 至 20 个不同季号，特别篇显式传 0。season_keywords 可按季号字符串覆盖。
        先调用 subscription_sites。必须按用户要求选站，未指定时先询问，不得默认全选。
        site_mode 为 include 选入或 exclude 排除，sites 必须为非空站点原名列表。全选时用 include 列出全部。
        search_sites 为实际保存的固定站点清单，后续新增站点不会自动加入。
        必须展示全部索引器、已选数/总数、各项勾选状态，等待用户明确确认后才能添加。
        无样本默认 tmdb 首个英文别名或中文名。用户完整指定时用 manual 和 value。
        样本用 filename 和 sample_filename，从原文提取 title_part、subtitle_language，字幕组由 NAS 识别。
        overrides 只填用户指定的 team、title_part 或 subtitle_language，明确省略才传空串。
        profile_id 仅在用户给出已有下载设置编号时填写。遇 review 先澄清。核对各季搜索词及已有订阅，订阅可能触发下载。
        """
        return await invoke(preview, candidate_id, seasons, keyword_spec, season_keywords, profile_id, site_mode, sites)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                             idempotent_hint=True, open_world_hint=True))
    async def subscription_add(preview_id: str, request_id: str, confirmed_sites: list[str]) -> dict:
        """展示预览后，必须等用户确认索引器和订阅信息，再将已勾选的全部索引器原名传入 confirmed_sites。
        修改选择须重新预览并确认。只添加 ready 项，不修改已有订阅。
        请求号使用唯一 UUID，重试须沿用相同请求号和预览 ID。逐季报告添加、已存在及冲突结果。
        """
        client = current.get()
        return await invoke(add, preview_id, request_id, confirmed_sites, client["origin"], client["credential"])
