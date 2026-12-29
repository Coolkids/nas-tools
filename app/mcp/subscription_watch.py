"""按订阅实例记录可获取时间和已确认入库的集数。"""
import json
import time
import uuid
from datetime import date

from app.db import DATABASE, close_db
from app.db.models import RSSMOVIES, RSSTVS, RSSTVEPISODES, SubscriptionWatch
from app.utils.types import MediaType

DAY = 86400
MODELS = {"MOV": RSSMOVIES, "TV": RSSTVS}


def season_of(row):
    value = str(getattr(row, "SEASON", "") or "").upper().removeprefix("S")
    return int(value) if value.isdecimal() and len(value) <= 4 else None


def watch_row(session, row, previous=None):
    kind = "MOV" if isinstance(row, RSSMOVIES) else "TV"
    season = season_of(row)
    if not (previous and row.TMDBID and previous.tmdb == row.TMDBID and previous.season == season):
        previous = SubscriptionWatch(id=uuid.uuid4().hex, kind=kind, since=int(time.time()))
        session.add(previous)
    previous.rss_id, previous.ended = row.ID, None
    previous.tmdb, previous.season = row.TMDBID, season
    return previous


def retire(session, kind, ids):
    matches = session.query(SubscriptionWatch).filter(
        SubscriptionWatch.kind == kind, SubscriptionWatch.rss_id.in_(ids),
        SubscriptionWatch.ended.is_(None)).all()
    for item in matches:
        item.ended = int(time.time())
    return matches[0] if len(matches) == 1 else None


def observe_transfer(media):
    with DATABASE.transaction() as session:
        _record_transfer(session, media)


def _record_transfer(session, media):
    if not media.tmdb_id or media.type not in (MediaType.MOVIE, MediaType.TV, MediaType.ANIME):
        return
    movie = media.type == MediaType.MOVIE
    seasons = [] if movie else media.get_season_list()
    if not movie and len(seasons) != 1:
        return
    matches = session.query(SubscriptionWatch).filter_by(
        kind="MOV" if movie else "TV", tmdb=str(media.tmdb_id),
        season=None if movie else seasons[0], ended=None).with_for_update().all()
    if len(matches) != 1:
        return
    item = matches[0]
    row = session.get(MODELS[item.kind], item.rss_id)
    if not row or row.OVER_EDITION or row.FUZZY_MATCH:
        return
    received = set(json.loads(item.received or "[]"))
    episodes = {0} if movie else {n for n in media.get_episode_list()
                                  if (row.CURRENT_EP or 1) <= n <= (row.TOTAL_EP or row.TOTAL or 0)}
    # 提交下载可能提前改写缺集表。按真实入库集号去重，避免丢掉刚补齐的一集。
    if episodes - received:
        item.received = json.dumps(sorted(received | episodes))
        item.progress = int(time.time())


def _calendar(kind, tmdb, season):
    from app.media.media import Media
    if not str(tmdb).isdigit():
        return {}
    if kind == "MOV":
        detail = Media().get_tmdb_info(mtype=MediaType.MOVIE, tmdbid=tmdb, chinese=False)
        if not detail:
            raise ValueError
        dates = {0: detail.get("release_date")}
    elif season is not None:
        episodes = Media().get_tmdb_season_episodes(tmdbid=tmdb, season=season)
        if not episodes:
            raise ValueError
        dates = {e["episode_number"]: e.get("air_date") for e in episodes
                 if e.get("season_number") == season and e.get("episode_number")}
    else:
        return {}
    return {str(n): (date.fromisoformat(value) - date(1970, 1, 1)).days * DAY
            for n, value in dates.items() if value}


def refresh(stop, force=False):
    """获取 TMDB 时不占用观测写事务。每轮只刷新到期数据。"""
    pending = []
    try:
        with DATABASE.transaction() as session:
            for kind, model in MODELS.items():
                current = {w.rss_id: w for w in session.query(SubscriptionWatch).filter_by(kind=kind, ended=None)}
                for row in session.query(model):
                    item = current.pop(row.ID, None)
                    if item is None:
                        item = watch_row(session, row)
                    elif (item.tmdb, item.season) != (row.TMDBID, season_of(row)):
                        item.ended = int(time.time())
                        item = watch_row(session, row)
                    interval = 60 if force else (1800 if item.error else 21600)
                    if not row.FUZZY_MATCH and (item.checked or 0) + interval <= time.time():
                        pending.append((item.id, kind, item.tmdb, item.season))
                for old in current.values():
                    old.ended = int(time.time())
    finally:
        close_db()
    for key, kind, tmdb, season in pending:
        if stop.wait(0.25):
            break
        try:
            dates = _calendar(kind, tmdb, season)
        except Exception:
            dates = None
        finally:
            close_db()
        try:
            with DATABASE.transaction() as session:
                item = session.get(SubscriptionWatch, key)
                if item and not item.ended:
                    item.checked = int(time.time())
                    if dates is None:
                        item.error = "TMDB 查询失败"
                    else:
                        item.error = None
                        item.succeeded = item.checked
                        item.schedule = json.dumps(dates)
        finally:
            close_db()


def _classify(row, watch, missing, now, days, evidence):
    if row.FUZZY_MATCH or not str(row.TMDBID).isdigit():
        return "unknown", "缺少确定的 TMDB 作品"
    if row.OVER_EDITION:
        return "edition", "洗版需核对版次，单独列出"
    if not watch or not watch.checked:
        return "unknown", "正在建立观测基线"
    if watch.error or now - watch.checked > DAY:
        return "error", watch.error or "观测数据已过期"
    schedule = json.loads(watch.schedule or "{}")
    received = set(json.loads(watch.received or "[]"))
    if watch.kind == "TV":
        start, end = row.CURRENT_EP or 1, row.TOTAL_EP or row.TOTAL
        if not end or not 1 <= start <= end <= 10000:
            return "unknown", "集数范围不明确"
        required = set(range(start, end + 1))
        if missing is not None:
            values = [v for v in missing.split(",") if v]
            if not all(v.isdecimal() and len(v) <= 6 for v in values):
                return "unknown", "缺集记录异常"
            required &= {int(v) for v in values}
        elif not row.CURRENT_EP and row.LACK != len(required) and not required <= received:
            return "unknown", "缺集数量无法定位到具体集"
    else:
        required = {0}
    outstanding = required - received
    if not outstanding:
        if required and required <= received:
            return "complete", "已确认入库"
        return "unknown", "无明确缺集，尚未核实入库"
    dates = [schedule[str(n)] for n in outstanding if str(n) in schedule]
    if watch.kind == "TV":
        evidence["aired_missing"] = sorted(n for n in outstanding
                                            if str(n) in schedule and schedule[str(n)] <= now)[:20]
        evidence["missing_count"] = len(outstanding)
    if not dates or (min(dates) > now and len(dates) != len(outstanding)):
        return "unknown", "上映或播出时间不详"
    if min(dates) > now:
        return "waiting", "尚未上映或等待播出"
    start = max(watch.since, watch.progress or 0, min(dates))
    elapsed = (now - start) // DAY
    evidence.update(days=elapsed, available=min(dates), baseline=start)
    status = "stale" if elapsed >= days else ("recent" if watch.progress else "baseline")
    if status == "baseline":
        return status, "有效观测期尚未达到阈值"
    return status, "入库后仍有缺口" if watch.progress else "观测期内未见入库"


def report(days=30, kind=None, season=None, cursor=0, limit=50, group=None):
    now = int(time.time())
    rows, counts = [], {}
    with DATABASE.read_transaction() as session:
        missing = dict(session.query(RSSTVEPISODES.RSSID, RSSTVEPISODES.EPISODES).all())
        for key, model in MODELS.items():
            if kind and kind != key:
                continue
            watches = {w.rss_id: w for w in session.query(SubscriptionWatch).filter_by(kind=key, ended=None)}
            for row in session.query(model).filter(model.STATE.in_(("D", "R", "S"))):
                number = season_of(row)
                if season is not None and season != number:
                    continue
                w = watches.get(row.ID)
                if w and (w.tmdb != row.TMDBID or w.season != number):
                    w = None
                evidence = {"days": None}
                state, reason = _classify(row, w, missing.get(str(row.ID)), now, days, evidence)
                counts[state] = counts.get(state, 0) + 1
                if group and state != group:
                    continue
                rows.append(dict(id=row.ID, type=key, title=(row.NAME or "")[:180], season=number,
                                 state=state, reason=reason, **evidence, since=w and w.since,
                                 last_progress=w and w.progress, checked=w and w.checked,
                                 last_success=w and w.succeeded, evidence="TMDB 播出日与 NAS-Tools 转移回执"))
    rows.sort(key=lambda x: (-(x["days"] if x["days"] is not None else -1), x["type"], x["id"]))
    return dict(as_of=now, threshold=days, counts=counts, total=len(rows), items=rows[cursor:cursor+limit],
                next_cursor=cursor+limit if cursor+limit < len(rows) else None)
