import calendar
from types import SimpleNamespace
import datetime
import os
import os.path
import tempfile
import time
import json
import uuid
from enum import Enum

import log
from app.utils import StringUtils
from app.utils.types import MediaType, RmtMode


DEFAULT_HISTORY_LIMITS = {
    "transfer_history": 200,
    "subscription_history": 100,
    "download_history": 100,
    "recognition": 200,
}


def history_record_limit(value):
    """记录上限必须为正整数，不能将小数或布尔值静默转换为条数。"""
    if not str(value).strip().isdigit() or int(value) < 1:
        raise ValueError("记录上限必须为大于 0 的整数")
    return int(value)


class BusinessRow(SimpleNamespace):
    def as_dict(self):
        return vars(self).copy()


class DbHelper:
    subscription_unit = None

    @staticmethod
    def _identifier_string(value):
        return None if value is None else str(value)

    @staticmethod
    def _optional_integer(value):
        if value is None or not str(value).strip():
            return None
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _history_retention_cutoff(retention_value, retention_unit, now=None):
        """计算历史数据保留期限的字符串时间边界。"""
        try:
            retention_value = int(retention_value)
        except (TypeError, ValueError) as error:
            raise ValueError("历史记录保留时间无效") from error
        if retention_value < 1:
            raise ValueError("历史记录保留时间必须大于 0")
        if retention_unit == "day":
            if retention_value > 36500:
                raise ValueError("历史记录保留天数不能超过 36500 天")
            cutoff = (now or datetime.datetime.now()) - datetime.timedelta(days=retention_value)
        elif retention_unit == "month":
            if retention_value > 1200:
                raise ValueError("历史记录保留月数不能超过 1200 个月")
            now = now or datetime.datetime.now()
            month_index = now.year * 12 + now.month - 1 - retention_value
            year, month_index = divmod(month_index, 12)
            month = month_index + 1
            day = min(now.day, calendar.monthrange(year, month)[1])
            cutoff = now.replace(year=year, month=month, day=day)
        else:
            raise ValueError("历史记录保留单位无效")
        return cutoff.strftime("%Y-%m-%d %H:%M:%S.%f")

    @staticmethod
    def _history(operation, *, write=False):
        from app.runtime.lifecycle import runtime
        return runtime.submit(lambda r: operation(r.storage.history), write=write).result()

    def _delete_expired_history(self, name, field, retention_value, retention_unit,
                                now=None, batch_size=500, max_records=200):
        cutoff = self._history_retention_cutoff(retention_value, retention_unit, now=now)
        maximum = history_record_limit(max_records)
        batch = min(max(int(batch_size or 500), 1), 2000)
        total = self._history(lambda repo: repo.prune(name, field, cutoff, maximum, batch), write=True)
        log.info(f"【历史清理】{name} 已删除 {total} 条，保留上限 {maximum} 条")
        return total

    @staticmethod
    def _search(operation, *, write=False):
        from app.runtime.lifecycle import runtime
        return runtime.submit(lambda r: operation(r.storage.search), write=write).result()

    @staticmethod
    def _json_default(value):
        """将 TMDB 的 AsObj 等对象转换为可持久化的 JSON 结构。"""
        if isinstance(value, Enum):
            return value.value
        if hasattr(value, "__dict__"):
            return value.__dict__
        return str(value)

    @classmethod
    def _json_dumps(cls, value):
        return json.dumps({} if value is None else value, ensure_ascii=False,
                          default=cls._json_default)

    @staticmethod
    def recognition_summary(payload):
        from app.media.recognition.compatibility import summary
        return summary(payload)

    def insert_search_results(self, media_items: list, title=None, ident_flag=True, keyword=None):
        rows = self.search_documents(media_items, title, ident_flag, keyword)
        return self._search(lambda repo: repo.replace_results(keyword, rows), write=True)

    @classmethod
    def search_documents(cls, media_items, title=None, ident_flag=True, keyword=None):
        data_list = []
        for media_item in media_items:
            if media_item.type == MediaType.TV:
                mtype = "TV"
            elif media_item.type == MediaType.MOVIE:
                mtype = "MOV"
            else:
                mtype = "ANI"
            data_list.append(
                dict(note=None, upload_volume_factor=None, download_volume_factor=None,
                    torrent_name=media_item.org_string,
                    enclosure=media_item.enclosure,
                    infohash=getattr(media_item, "infohash", None),
                    description=media_item.description,
                    type=mtype if ident_flag else '',
                    title=media_item.title if ident_flag else title,
                    year=cls._identifier_string(media_item.year) if ident_flag else '',
                    season=media_item.get_season_string() if ident_flag else '',
                    episode=media_item.get_episode_string() if ident_flag else '',
                    es_string=media_item.get_season_episode_string() if ident_flag else '',
                    vote=media_item.vote_average or "0",
                    image=media_item.get_backdrop_image(default=False, original=True),
                    poster=media_item.get_poster_image(),
                    tmdbid=cls._identifier_string(media_item.tmdb_id),
                    overview=media_item.overview,
                    res_type=json.dumps({
                        "respix": media_item.resource_pix,
                        "restype": media_item.resource_type,
                        "reseffect": media_item.resource_effect,
                        "video_encode": media_item.video_encode
                    }),
                    res_order=media_item.res_order,
                    size=StringUtils.str_filesize(int(media_item.size)),
                    seeders=cls._optional_integer(media_item.seeders),
                    peers=cls._optional_integer(media_item.peers),
                    site=media_item.site,
                    site_order=media_item.site_order,
                    pageurl=media_item.page_url,
                    otherinfo=media_item.resource_team,
                    keyword=keyword
                ))
        return data_list

    def get_search_result_by_id(self, dl_id):
        return self._config_rows("search_result_info", {"_id": int(dl_id)})

    def get_search_results(self):
        return self._config_rows("search_result_info")

    def get_search_results_by_keyword(self, keyword):
        return self._config_rows("search_result_info", {"keyword": str(keyword)})

    def is_torrent_rssd(self, enclosure):
        return self.is_userrss_finished(None, enclosure)

    def is_userrss_finished(self, torrent_name, enclosure):
        if not torrent_name and not enclosure:
            return True
        from app.storage.search import digest
        query = ({"enclosure": str(enclosure), "enclosure_hash": digest(enclosure)} if enclosure
                 else {"torrent_name": str(torrent_name)})
        return self._configuration(lambda repo: repo.exists("rss_torrents", query))

    def delete_all_search_torrents(self):
        self._search(lambda repo: repo.results.delete_many({}), write=True)
        return True

    def save_search_task(self, keyword, status, start_time=None, end_time=None, message=None):
        return self._search(lambda repo: repo.save_task(keyword, status, start_time, end_time, message), write=True)

    def get_search_task(self, keyword):
        rows = self._config_rows("search_task", {"keyword": str(keyword)})
        return rows[0] if rows else None

    def get_search_tasks(self, limit=20):
        return self._rows(self._search(lambda repo: repo.list_tasks(int(limit))))

    def _recognition_history(self):
        from app.media.recognition.compatibility import LegacyHistory
        from app.media.recognition.repository import RecognitionRepository
        return LegacyHistory(RecognitionRepository())

    def insert_ai_recognition_record(self, title, anitopy_result, ai_result,
                                     anitopy_tmdb, ai_tmdb, status):
        identity = uuid.uuid4().hex
        self.insert_recognition_record({"request_id": identity, "original_name": title,
            "source": "ai_compatibility", "stage": "resolve", "actions": [],
            "provider_results": [{"provider_id": "local_rules", "normalized_result": anitopy_result},
                {"provider_id": "anitopy_ml", "normalized_result": ai_result}],
            "tmdb_results": [{"provider_id": "local_rules", "result": anitopy_tmdb},
                {"provider_id": "anitopy_ml", "result": ai_tmdb}], "overall_result": {"status": status}})
        return identity

    def get_ai_recognition_records(self, title=None, page=1, page_size=20,
                                   before_id=None, snapshot_id=None, include_total=True, actor="0"):
        from types import SimpleNamespace
        history = self._recognition_history()
        total, rows = history.listing(title=title, source="ai_compatibility", page=page, page_size=page_size,
            include_total=include_total, actor=actor,
            before_cursor=before_id if isinstance(before_id, tuple) else None)
        result = []
        for row in rows:
            detail, _ = history.detail(row.REQUEST_ID, actor)
            if detail is None:
                continue
            providers = {item.get("provider_id"): item.get("normalized_result") for item in json.loads(detail.PROVIDER_RESULTS)}
            tmdb = {item.get("provider_id"): item.get("result") for item in json.loads(detail.TMDB_RESULTS)}
            result.append(SimpleNamespace(ID=row.REQUEST_ID, CURSOR=(row.CREATED_AT,row.REQUEST_ID), TITLE=row.ORIGINAL_NAME,
                STATUS=json.loads(detail.OVERALL_RESULT).get("status"), ADD_TIME=row.CREATED_AT,
                ANITOPY_RESULT=self._json_dumps(providers.get("local_rules")), AI_RESULT=self._json_dumps(providers.get("anitopy_ml")),
                ANITOPY_TMDB=self._json_dumps(tmdb.get("local_rules")), AI_TMDB=self._json_dumps(tmdb.get("anitopy_ml"))))
        return total, result

    def insert_recognition_record(self, payload):
        return self._recognition_history().insert(payload)

    def append_recognition_business_action(self, request_id, action_type, reason,
                                           details=None, business_status="skipped"):
        return self._recognition_history().append(str(request_id), action_type, reason, details, business_status)

    def get_recognition_records(self, **filters):
        return self._recognition_history().listing(**filters)

    def get_recognition_record(self, request_id, actor="0"):
        return self._recognition_history().detail(str(request_id), actor)

    def delete_expired_transfer_history(self, retention_value, retention_unit="day",
                                        now=None, batch_size=500, max_records=200):
        """清理过期或超出条数上限的文件转移历史。"""
        return self._delete_expired_history(
            "transfer_history", "date", retention_value,
            retention_unit, now=now, batch_size=batch_size, max_records=max_records)

    def delete_expired_subscription_history(self, retention_value, retention_unit="day",
                                            now=None, batch_size=500, max_records=100):
        """清理过期或超出条数上限的订阅历史。"""
        return self._delete_expired_history(
            "rss_history", "finish_time", retention_value,
            retention_unit, now=now, batch_size=batch_size, max_records=max_records)

    def delete_expired_download_history(self, retention_value, retention_unit="day",
                                        now=None, batch_size=500, max_records=100):
        """清理过期或超出条数上限的最近下载记录。"""
        return self._delete_expired_history(
            "download_history", "date", retention_value,
            retention_unit, now=now, batch_size=batch_size, max_records=max_records)

    def delete_expired_recognition_records(self, retention_days=None, now=None, batch_size=500,
                                           retention_unit="day", retention_value=None, max_records=200):
        from app.media.recognition.cleanup import CleanupService, CleanupBusy
        try:
            return CleanupService(self._recognition_history().repository,
                batch_size=min(max(int(batch_size or 500), 1), 2000)).expired(
                retention_value=int(retention_value if retention_value is not None else retention_days or 30),
                retention_unit=retention_unit, max_records=history_record_limit(max_records), now=now)
        except CleanupBusy:
            return 0

    def archive_recognition_records(self, older_than, archive_path, delete_archived=False, batch_size=500):
        return self._recognition_history().archive(older_than, archive_path, delete_archived, batch_size)

    def get_running_tasks(self):
        return self._config_rows("search_task", {"status": "running"})

    def cleanup_search_tasks(self, max_tasks=20):
        self._search(lambda repo: repo.cleanup(limit=max_tasks), write=True)
        return True

    def delete_search_task(self, keyword):
        self._search(lambda repo: repo.cleanup(keyword=keyword), write=True)
        return True

    def clear_search_history(self, active_keywords):
        return self._search(lambda repo: repo.cleanup(active=active_keywords), write=True)

    def insert_rss_torrents(self, media_info):
        return bool(self.insert_rss_torrents_many([media_info]))

    def insert_rss_torrents_many(self, media_infos):
        rows = []
        seen = set()
        for info in media_infos or []:
            if not info:
                continue
            key = info.enclosure or info.org_string
            if not key or key in seen:
                continue
            seen.add(key)
            rows.append(dict(torrent_name=info.org_string, enclosure=info.enclosure, type=info.type.value,
                             title=info.title, year=self._identifier_string(info.year),
                             season=info.get_season_string(), episode=info.get_episode_string()))
        return self._search(lambda repo: repo.mark_torrents(rows), write=True)

    def simple_insert_rss_torrents(self, title, enclosure):
        rows = [dict(torrent_name=title, enclosure=enclosure)]
        return bool(self._search(lambda repo: repo.mark_torrents(rows), write=True))

    def simple_delete_rss_torrents(self, title, enclosure):
        where = {"enclosure": str(enclosure)} if enclosure else {"torrent_name": str(title)}
        self._search(lambda repo: repo.db.rss_torrents.delete_many(where), write=True)
        return True

    def is_douban_media_exists(self, media):
        return not media or self._configuration(lambda repo: repo.exists("douban_medias", {"name": media.get_name()}))

    def insert_douban_media_state(self, media, state):
        if not media or not state:
            return False
        fields = dict(name=media.get_name(), year=self._identifier_string(media.year), type=media.type.value,
                      rating=self._identifier_string(media.vote_average), image=media.get_poster_image(),
                      state=state, add_time=time.strftime("%Y-%m-%d %H:%M:%S"))
        return self._search(lambda repo: repo.add_douban(fields), write=True)

    def update_douban_media_state(self, media, state):
        where = {"name": media.get_name(), "year": self._identifier_string(media.year)}
        self._search(lambda repo: repo.db.douban_medias.update_many(where, {"$set": {"state": state}}), write=True)
        return True

    def get_douban_search_state(self, title, year=None):
        where = {"name": str(title)}
        if year:
            where["year"] = str(year)
        row = self._search(lambda repo: repo.db.douban_medias.find_one(where, {"state": 1}))
        return (row["state"],) if row else None

    def is_transfer_history_exists(self, source_path, source_filename, dest_path, dest_filename):
        """
        查询识别转移记录
        """
        if not source_path or not source_filename or not dest_path or not dest_filename:
            return False
        query = dict(source_path=source_path, source_filename=source_filename,
                     dest_path=dest_path, dest_filename=dest_filename)
        return self._configuration(lambda repo: repo.exists("transfer_history", query))

    def insert_transfer_history(self, in_from: Enum, rmt_mode: RmtMode, in_path, out_path, dest, media_info):
        """
        插入识别转移记录
        """
        if not media_info or not media_info.tmdb_info:
            return
        if in_path:
            in_path = os.path.normpath(in_path)
            source_path = os.path.dirname(in_path)
            source_filename = os.path.basename(in_path)
        else:
            return
        if out_path:
            outpath = os.path.normpath(out_path)
            dest_path = os.path.dirname(outpath)
            dest_filename = os.path.basename(outpath)
            season_episode = media_info.get_season_episode_string()
        else:
            dest_path = ""
            dest_filename = ""
            season_episode = media_info.get_season_string()
        title = media_info.title
        key = dict(source_path=source_path, source_filename=source_filename,
                   dest_path=dest_path, dest_filename=dest_filename)
        fields = dict(mode=str(rmt_mode.value), type=media_info.type.value, category=media_info.category,
                      tmdbid=int(media_info.tmdb_id), title=title, year=self._identifier_string(media_info.year),
                      season_episode=season_episode, source=str(in_from.value), dest=dest or "",
                      date=time.strftime("%Y-%m-%d %H:%M:%S"))
        if not dest_filename:
            return self._config_save("transfer_history", {**key, **fields})
        return self._history(lambda repo: repo.remember("transfer_history", key, fields), write=True)

    def get_transfer_history(self, search, page, rownum):
        count, rows = self._history(lambda repo: repo.transfers(search, max(1, int(page)), max(1, int(rownum))))
        return count, self._rows(rows)

    def get_transfer_path_by_id(self, logid):
        return self._config_rows("transfer_history", {"_id": int(logid)})

    def is_transfer_history_exists_by_source_full_path(self, source_full_path):
        query = dict(source_path=os.path.dirname(source_full_path), source_filename=os.path.basename(source_full_path))
        return self._configuration(lambda repo: repo.exists("transfer_history", query))

    def delete_transfer_log_by_id(self, logid):
        return self._config_remove("transfer_history", logid)

    def get_transfer_unknown_paths(self):
        return self._config_rows("transfer_unknown", {"state": "N"})

    def update_transfer_unknown_state(self, path):
        if not path:
            return False
        self._history(lambda repo: repo.db.transfer_unknown.update_many(
            {"path": os.path.normpath(path)}, {"$set": {"state": "Y"}}), write=True)
        return True

    def delete_transfer_unknown(self, tid):
        return self._config_remove("transfer_unknown", tid)

    def get_unknown_path_by_id(self, tid):
        return self._config_rows("transfer_unknown", {"_id": int(tid)}) if tid else []

    def get_transfer_unknown_by_path(self, path):
        return self._config_rows("transfer_unknown", {"path": os.path.normpath(path)}) if path else []

    def is_transfer_unknown_exists(self, path):
        return bool(path) and self._configuration(
            lambda repo: repo.exists("transfer_unknown", {"path": os.path.normpath(path)}))

    def is_need_insert_transfer_unknown(self, path):
        """
        检查是否需要插入未识别记录
        """
        if not path:
            return False

        """
        1) 如果不存在未识别，则插入
        2) 如果存在未处理的未识别，则插入（并不会真正的插入，insert_transfer_unknown里会挡住，主要是标记进行消息推送）
        3) 如果未识别已经全部处理完并且存在转移记录，则不插入
        4) 如果未识别已经全部处理完并且不存在转移记录，则删除并重新插入
        """
        unknowns = self.get_transfer_unknown_by_path(path)
        if unknowns:
            is_all_proceed = True
            for unknown in unknowns:
                if unknown.STATE == 'N':
                    is_all_proceed = False
                    break

            if is_all_proceed:
                is_transfer_history_exists = self.is_transfer_history_exists_by_source_full_path(path)
                if is_transfer_history_exists:
                    # 对应 3)
                    return False
                else:
                    # 对应 4)
                    for unknown in unknowns:
                        self.delete_transfer_unknown(unknown.ID)
                    return True
            else:
                # 对应 2)
                return True
        else:
            # 对应 1)
            return True

    def insert_transfer_unknown(self, path, dest, rmt_mode):
        if not path:
            return False
        fields = dict(dest=os.path.normpath(dest) if dest else "", mode=str(rmt_mode.value), state="N")
        return self._history(lambda repo: repo.remember("transfer_unknown",
            {"path": os.path.normpath(path)}, fields), write=True)

    def is_transfer_in_blacklist(self, path):
        return bool(path) and self._configuration(
            lambda repo: repo.exists("transfer_blacklist", {"path": os.path.normpath(path)}))

    def is_transfer_notin_blacklist(self, path):
        return not self.is_transfer_in_blacklist(path)

    def insert_transfer_blacklist(self, path):
        return bool(path) and self._history(lambda repo: repo.remember(
            "transfer_blacklist", {"path": os.path.normpath(path)}, {}), write=True)

    def truncate_transfer_blacklist(self):
        return self._history(lambda repo: repo.clear_blacklist(), write=True)

    def truncate_rss_history(self):
        self._search(lambda repo: repo.db.rss_torrents.delete_many({}), write=True)
        return True

    def truncate_rss_episodes(self):
        self._subscription(lambda repo: repo.detail.delete_many({}), write=True)
        return True

    def _config_rows(self, name, where=None, order=None):
        return self._rows(self._configuration(lambda repo: repo.records(name, where, order)))

    def _config_save(self, name, fields, identity=None):
        return self._configuration(lambda repo: repo.save(name, fields, identity), write=True)

    def _config_remove(self, name, identity):
        return self._configuration(lambda repo: repo.remove(name, identity), write=True)

    def get_config_filter_group(self, gid=None):
        return self._config_rows("config_filter_group", {"_id": int(gid)} if gid else {})

    def get_config_filter_rule(self, groupid=None):
        rows = self._config_rows("config_filter_rules", {"group_id": str(groupid)} if groupid else {})
        # 旧版仅含促销条件的规则不能变成无条件匹配。
        rules = [rule for rule in rows
                 if not self.is_legacy_promotion_only(rule.NOTE, rule.INCLUDE, rule.EXCLUDE, rule.SIZE_LIMIT)]

        def priority_key(value):
            normalized = str(value or "").strip()
            if not normalized:
                return 0, 0
            try:
                return 0, int(normalized)
            except (TypeError, ValueError):
                return 1, normalized.casefold()

        return sorted(rules, key=lambda rule: (
            str(rule.GROUP_ID or ""), priority_key(rule.PRIORITY), rule.ID))

    @staticmethod
    def _subscription(operation, *, write=False):
        from app.runtime.lifecycle import runtime
        return runtime.submit(lambda r: operation(r.storage.subscriptions), write=write).result()

    def get_rss_movies(self, state=None, rssid=None):
        query = {"_id": int(rssid)} if rssid else ({"state": str(state)} if state else {})
        return self._config_rows("rss_movies", query)

    def get_rss_tvs(self, state=None, rssid=None):
        query = {"_id": int(rssid)} if rssid else ({"state": str(state)} if state else {})
        return self._config_rows("rss_tvs", query)

    def get_rss_movie_id(self, title, year=None, tmdbid=None):
        return self._subscription(lambda repo: repo.find_id("MOV", title, year, tmdbid=tmdbid))

    def get_rss_tv_id(self, title, year=None, season=None, tmdbid=None):
        return self._subscription(lambda repo: repo.find_id("TV", title, year, season, tmdbid))

    def get_subscription_seasons(self, tmdbid, title, year):
        fallback = {"name": str(title), "tmdbid": {"$in": [None, ""]}}
        if year:
            fallback["year"] = str(year)
        query = {"$or": [{"tmdbid": str(tmdbid)}, fallback]} if tmdbid else fallback
        result = {}
        for row in self._config_rows("rss_tvs", query):
            if row.SEASON and (row.TMDBID or row.SEASON not in result):
                result[row.SEASON] = row.ID
        return result

    def is_exists_rss_movie(self, title, year, rssid=None):
        query = {"name": str(title), "year": self._identifier_string(year)}
        if rssid:
            query["_id"] = {"$ne": int(rssid)}
        return bool(title) and self._configuration(lambda repo: repo.exists("rss_movies", query))

    def is_exists_rss_tv(self, title, year, season=None, rssid=None):
        query = {"name": str(title), "year": self._identifier_string(year)}
        if season:
            query["season"] = str(season)
        if rssid:
            query["_id"] = {"$ne": int(rssid)}
        return bool(title) and self._configuration(lambda repo: repo.exists("rss_tvs", query))

    def _save_subscription(self, kind, fields, rssid):
        unit = self.subscription_unit
        if unit is not None:
            return unit.call(lambda db, tx: unit.storage.subscriptions.save(kind, fields, rssid, session=tx))
        return self._subscription(lambda repo: repo.save(kind, fields, rssid), write=True)

    def insert_rss_movie(self, media_info, *args, **kwargs):
        if not media_info or not media_info.title:
            return -1
        # 图片可能需要请求外部服务，必须在排队前准备，重试时复用结果。
        image = media_info.get_message_image()
        return self._insert_rss_movie(media_info, image, *args, **kwargs)

    def _insert_rss_movie(self, media_info, image,
                         state='D',
                         search_sites=None,
                         over_edition=0,
                         filter_restype=None,
                         filter_pix=None,
                         filter_team=None,
                         filter_rule=None,
                         save_path=None,
                         download_setting=-1,
                         fuzzy_match=0,
                         desc=None,
                         note=None,
                         keyword=None, rssid=None):
        """
        新增RSS电影
        """
        if search_sites is None:
            search_sites = []
        row = dict(
            name=media_info.title,
            year=str(media_info.year) if media_info.year is not None else None,
            tmdbid=self._identifier_string(media_info.tmdb_id),
            image=image,
            search_sites=json.dumps(search_sites),
            over_edition=self._optional_integer(over_edition) or 0,
            filter_restype=filter_restype,
            filter_pix=filter_pix,
            filter_rule=self._optional_integer(filter_rule),
            filter_team=filter_team,
            save_path=save_path,
            download_setting=self._optional_integer(download_setting),
            fuzzy_match=self._optional_integer(fuzzy_match) or 0,
            state=state,
            desc=desc,
            note=note,
            keyword=keyword
        )
        return self._save_subscription("MOV", row, rssid)

    def insert_rss_tv(self, media_info, *args, **kwargs):
        if not media_info or not media_info.title:
            return -1
        # 图片可能需要请求外部服务，必须在排队前准备，重试时复用结果。
        image = media_info.get_message_image()
        return self._insert_rss_tv(media_info, image, *args, **kwargs)

    def _insert_rss_tv(self, media_info, image,
                      total,
                      lack=0,
                      state="D",
                      search_sites=None,
                      over_edition=0,
                      filter_restype=None,
                      filter_pix=None,
                      filter_team=None,
                      filter_rule=None,
                      save_path=None,
                      download_setting=-1,
                      total_ep=None,
                      current_ep=None,
                      fuzzy_match=0,
                      desc=None,
                      note=None,
                      keyword=None,
                      rssid=None):
        """
        新增RSS电视剧
        """
        if search_sites is None:
            search_sites = []
        if fuzzy_match and media_info.begin_season is None:
            season_str = ""
        else:
            season_str = media_info.get_season_string()
        row = dict(
            name=media_info.title,
            year=str(media_info.year) if media_info.year is not None else None,
            season=season_str,
            tmdbid=self._identifier_string(media_info.tmdb_id),
            image=image,
            search_sites=json.dumps(search_sites),
            over_edition=self._optional_integer(over_edition) or 0,
            filter_restype=filter_restype,
            filter_pix=filter_pix,
            filter_rule=self._optional_integer(filter_rule),
            filter_team=filter_team,
            save_path=save_path,
            download_setting=self._optional_integer(download_setting),
            fuzzy_match=self._optional_integer(fuzzy_match) or 0,
            total_ep=self._optional_integer(total_ep),
            current_ep=self._optional_integer(current_ep),
            total=self._optional_integer(total),
            lack=self._optional_integer(lack),
            state=state,
            desc=desc,
            note=note,
            keyword=keyword
        )
        return self._save_subscription("TV", row, rssid)

    def update_rss_movie_tmdb(self, rid, tmdbid, title, year, image, desc, note):
        if not rid or not tmdbid:
            return False
        return self._config_save("rss_movies", dict(tmdbid=str(tmdbid), name=title,
            year=self._identifier_string(year), image=image, desc=desc, note=note), rid)

    def update_rss_tv_tmdb(self, rid, tmdbid, title, year, total, image, desc, note):
        if not rid or not tmdbid:
            return False
        fields = dict(tmdbid=str(tmdbid), name=title, year=self._identifier_string(year),
                      total=int(total), image=image, desc=desc, note=note)
        return self._subscription(lambda repo: repo.update_tv(rid, fields), write=True)

    def update_rss_movie_desc(self, rid, desc):
        return bool(rid) and self._config_save("rss_movies", {"desc": desc}, rid)

    def update_rss_tv_desc(self, rid, desc):
        return bool(rid) and self._config_save("rss_tvs", {"desc": desc}, rid)

    def update_rss_filter_order(self, rtype, rssid, res_order):
        name = "rss_movies" if rtype == MediaType.MOVIE else "rss_tvs"
        return bool(rssid) and self._config_save(name, {"filter_order": self._optional_integer(res_order)}, rssid)

    def get_rss_overedition_order(self, rtype, rssid):
        name = "rss_movies" if rtype == MediaType.MOVIE else "rss_tvs"
        rows = self._config_rows(name, {"_id": int(rssid)})
        return int(rows[0].FILTER_ORDER or 0) if rows else 0

    def delete_rss_movie(self, title=None, year=None, rssid=None, tmdbid=None):
        if not title and not rssid:
            return False
        query = {"_id": int(rssid)} if rssid else ({"tmdbid": str(tmdbid)} if tmdbid else
            {"name": str(title), "year": self._identifier_string(year)})
        return self._subscription(lambda repo: repo.remove("MOV", query), write=True)

    def delete_rss_tv(self, title=None, season=None, rssid=None, tmdbid=None):
        rid = rssid or self.get_rss_tv_id(title, season=season, tmdbid=tmdbid)
        return bool(rid) and self._subscription(lambda repo: repo.remove("TV", {"_id": int(rid)}), write=True)

    def update_rss_movie_state(self, title=None, year=None, rssid=None, state="R"):
        if not title and not rssid:
            return False
        query = {"_id": int(rssid)} if rssid else {"name": str(title), "year": self._identifier_string(year)}
        result = self._subscription(lambda repo: repo.db.rss_movies.update_many(query, {"$set": {"state": state}}),
                                    write=True)
        return bool(result.matched_count)

    def update_rss_tv_state(self, title=None, year=None, season=None, rssid=None, state="R"):
        if not title and not rssid:
            return False
        query = {"_id": int(rssid)} if rssid else dict(name=str(title), year=self._identifier_string(year),
                                                       season=str(season))
        result = self._subscription(lambda repo: repo.db.rss_tvs.update_many(query, {"$set": {"state": state}}),
                                    write=True)
        return bool(result.matched_count)

    def update_rss_tv_lack(self, title=None, year=None, season=None, rssid=None, lack_episodes=None):
        missing = list(lack_episodes or [])
        if rssid:
            return self._subscription(lambda repo: repo.update_tv(rssid, {"state": "R"}, missing), write=True)
        if not title:
            return False
        query = dict(name=str(title), year=self._identifier_string(year), season=str(season))
        result = self._subscription(lambda repo: repo.db.rss_tvs.update_many(
            query, {"$set": {"lack": len(missing)}}), write=True)
        return bool(result.matched_count)

    def is_exists_rss_tv_episodes(self, rid):
        return bool(rid) and self.get_rss_tv_episodes(rid) is not None

    def update_rss_tv_episodes(self, rid, episodes):
        return bool(rid) and self._subscription(lambda repo: repo.write_episodes(rid, episodes), write=True)

    def get_rss_tv_episodes(self, rid):
        return self._subscription(lambda repo: repo.episodes(rid)) if rid else []

    def delete_rss_tv_episodes(self, rid):
        if not rid:
            return False
        self._subscription(lambda repo: repo.detail.delete_many({"rssid": str(rid)}), write=True)
        return True

    def is_sync_in_history(self, path, dest):
        if not path or not dest:
            return False
        from app.storage.search import digest
        path, dest = os.path.normpath(path), os.path.normpath(dest)
        where = dict(path=path, dest=dest, path_dest_hash=digest(path, dest))
        return self._configuration(lambda repo: repo.exists("sync_history", where))

    def insert_sync_history(self, path, src, dest):
        return bool(self.insert_sync_history_many([(path, src, dest)]))

    def get_sync_history_set(self, dest):
        if not dest:
            return set()
        paths = self._history(lambda repo: repo.sync_paths(os.path.normpath(dest)))
        return {os.path.normpath(path) for path in paths}

    def insert_sync_history_many(self, records):
        normalized = {}
        for path, src, dest in records or []:
            if path and dest:
                normalized.setdefault((os.path.normpath(path), os.path.normpath(dest)), os.path.normpath(src))
        try:
            return self._history(lambda repo: repo.sync_batch(normalized), write=True)
        except Exception as error:
            # 返回失败让监控队列只补写记录，不能再次执行文件转移。
            log.error(f"【Sync】写入同步记录失败：{type(error).__name__}")
            return False

    @staticmethod
    def _configuration(operation, *, write=False):
        from app.runtime.lifecycle import runtime
        return runtime.submit(lambda r: operation(r.storage.configuration), write=write).result()

    @staticmethod
    def _rows(documents):
        return [BusinessRow(**{k.upper(): v for k, v in doc.items() if k != "_id"}) for doc in documents]

    def get_users(self):
        return self._rows(self._configuration(lambda repo: repo.list_users()))

    def get_user(self, *, uid=None, name=None):
        return self._configuration(lambda repo: repo.get_user(uid=uid, name=name))

    def insert_user(self, name, password, pris):
        return self._configuration(lambda repo: repo.create_user(name, password, pris), write=True)

    def delete_user(self, name):
        return self._configuration(lambda repo: repo.delete_user(name), write=True)

    def get_transfer_statistics(self, days=30):
        begin = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        return self._history(lambda repo: repo.statistics(begin))

    def is_exists_download_history(self, title, tmdbid, mtype=None):
        if not title or not tmdbid:
            return False
        query = {"$or": [{"title": str(title)}, {"tmdbid": str(tmdbid)}]}
        if mtype:
            query["type"] = str(mtype)
        return self._configuration(lambda repo: repo.exists("download_history", query))

    def insert_download_history(self, media_info):
        """
        新增下载历史
        """
        if not media_info:
            return False
        try:
            poster = media_info.get_poster_image() if media_info.tmdb_id else ""
        except Exception as err:
            log.warn(f"【Downloader】获取海报失败，继续登记下载历史：{type(err).__name__}")
            poster = ""
        # 每次成功添加任务都保留独立记录，同一作品的不同集或版本不能相互覆盖。
        values = dict(
            TITLE=media_info.title or media_info.org_string or "未命名资源",
            YEAR=self._identifier_string(media_info.year),
            TYPE=(media_info.type or MediaType.UNKNOWN).value,
            TMDBID=self._identifier_string(media_info.tmdb_id),
            VOTE=media_info.vote_average,
            POSTER=poster,
            OVERVIEW=media_info.overview,
            TORRENT=media_info.org_string,
            ENCLOSURE=media_info.enclosure,
            DESC=media_info.description,
            DATE=time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time())),
            SITE=media_info.site
        )
        return self._save_download_history(values)

    def _save_download_history(self, values):
        return self._config_save("download_history", {k.lower(): v for k, v in values.items()})

    def get_download_history(self, date=None, hid=None, num=30, page=1):
        if hid:
            return self._config_rows("download_history", {"_id": int(hid)})
        if date:
            return self._config_rows("download_history", {"date": {"$gt": date}}, [("date", -1), ("_id", -1)])
        limit = max(1, int(num))
        return self._rows(self._history(lambda repo: repo.downloads(limit, max(0, int(page) - 1) * limit)))

    def get_download_history_page(self, page_size=30, cursor=None, keyword=None):
        """先筛选下载历史，再按下载时间和记录编号倒序翻页。"""
        try:
            page_size = int(page_size)
        except (TypeError, ValueError) as error:
            raise ValueError("下载历史分页大小无效") from error
        if not 1 <= page_size <= 200:
            raise ValueError("下载历史分页大小必须介于 1 和 200 之间")

        if cursor is not None:
            if not isinstance(cursor, dict) or set(cursor) != {"date", "id"}:
                raise ValueError("下载历史游标无效")
            if cursor["date"] is not None and not isinstance(cursor["date"], str):
                raise ValueError("下载历史游标日期无效")
            if type(cursor["id"]) is not int or cursor["id"] < 1:
                raise ValueError("下载历史游标编号无效")
        term = str(keyword or "").strip()
        records = self._rows(self._history(lambda repo: repo.downloads(page_size + 1, keyword=term, cursor=cursor)))
        has_more = len(records) > page_size
        records = records[:page_size]
        next_cursor = None
        if has_more and records:
            next_cursor = {"date": records[-1].DATE, "id": int(records[-1].ID)}
        return records, next_cursor

    def is_media_downloaded(self, title, tmdbid):
        """
        根据标题和年份检查是否下载过
        """
        if self.is_exists_download_history(title, tmdbid):
            return True
        return self._configuration(lambda repo: repo.exists("transfer_history", {"title": str(title)}))

    def add_filter_group(self, name, default="N"):
        return self._configuration(lambda repo: repo.add_filter(name, default), write=True)

    def get_filter_groupid_by_name(self, name):
        return self._configuration(lambda repo: repo.filter_id(name))

    def set_default_filtergroup(self, groupid):
        return self._configuration(lambda repo: repo.default_filter(int(groupid)), write=True)

    def delete_filtergroup(self, groupid):
        return self._configuration(lambda repo: repo.delete_group(groupid), write=True)

    def restore_filter_groups(self, groups):
        return self._configuration(lambda repo: repo.restore_filters(groups), write=True)

    def delete_filterrule(self, ruleid):
        return self._config_remove("config_filter_rules", ruleid)

    @staticmethod
    def is_legacy_promotion_only(legacy, include, exclude, size):
        return bool(legacy) and not any(str(value or "").strip() for value in (include, exclude, size))

    def insert_filter_rule(self, item, ruleid=None):
        fields = dict(role_name=item.get("name"), priority=self._identifier_string(item.get("pri")),
                      include=item.get("include"), exclude=item.get("exclude"), size_limit=item.get("size"), note=None)
        if not ruleid:
            fields["group_id"] = self._identifier_string(item.get("group"))
        return self._config_save("config_filter_rules", fields, ruleid)

    def get_userrss_tasks(self, tid=None):
        return self._config_rows("config_user_rss", {"_id": int(tid)} if tid else {}, [("state", -1), ("_id", 1)])

    def delete_userrss_task(self, tid):
        return self._config_remove("config_user_rss", tid)

    def update_userrss_task_info(self, tid, count):
        updated = time.strftime("%Y-%m-%d %H:%M:%S")
        return bool(tid) and self._configuration(lambda repo: repo.advance_rss(tid, count, updated), write=True)

    def update_userrss_task(self, item):
        tid = item.get("id")
        fields = {key: self._identifier_string(item.get(key)) for key in
                  ("name", "address", "parser", "interval", "uses", "include", "exclude", "state", "save_path")}
        fields.update(filter=self._identifier_string(item.get("filter_rule")), update_time=time.strftime("%Y-%m-%d %H:%M:%S"),
                      download_setting=self._optional_integer(item.get("download_setting")),
                      recognization=item.get("recognization"), over_edition=self._optional_integer(item.get("over_edition")) or 0,
                      sites=json.dumps({"search_sites": (item.get("sites") or {}).get("search_sites", [])}),
                      filter_args=json.dumps(item.get("filter_args")), note="")
        if not tid:
            fields.update(process_count="0", mediainfos=None)
        return self._config_save("config_user_rss", fields, tid)

    def insert_userrss_mediainfos(self, tid=None, mediainfo=None):
        if not tid or not mediainfo:
            return False
        media = dict(id=str(mediainfo.tmdb_id), rssid="", season=int(mediainfo.get_season_seq()), name=mediainfo.title)
        return self._configuration(lambda repo: repo.append_rss_media(tid, media), write=True)

    def get_userrss_parser(self, pid=None):
        rows = self._config_rows("config_rss_parser", {"_id": int(pid)} if pid else {})
        if pid:
            return rows[0] if rows else None
        return rows

    def delete_userrss_parser(self, pid):
        return self._config_remove("config_rss_parser", pid)

    def update_userrss_parser(self, item):
        if not item:
            return False
        fields = {key: item.get(key) for key in ("name", "type", "format", "params")}
        if not item.get("id"):
            fields.update(note=None, sysdef=None)
        return self._config_save("config_rss_parser", fields, item.get("id"))

    def insert_userrss_task_history(self, task_id, title, downloader):
        return self._config_save("userrss_task_history", dict(task_id=self._identifier_string(task_id), title=title,
            downloader=downloader, date=time.strftime("%Y-%m-%d %H:%M:%S")))

    def get_userrss_task_history(self, task_id):
        if not task_id:
            return []
        return self._config_rows("userrss_task_history", {"task_id": str(task_id)}, [("date", -1), ("_id", -1)])

    def get_rss_history(self, rtype=None, rid=None, page=1, page_size=30, keyword=None):
        rows, total = self._subscription(lambda repo: repo.history(
            rtype, rid, max(1, int(page)), max(1, int(page_size)), keyword))
        return self._rows(rows), total

    def is_exists_rss_history(self, rssid, rtype=None):
        where = {"rssid": str(rssid)}
        if rtype:
            where["type"] = str(rtype)
        return bool(rssid) and self._configuration(lambda repo: repo.exists("rss_history", where))

    def finish_rss_subscription(self, rssid, rtype, image, desc):
        try:
            return self._subscription(lambda repo: repo.finish(rssid, rtype, image, desc), write=True)
        except Exception as exc:
            log.error(f"【Subscribe】订阅完成事务失败：{type(exc).__name__}")
            return False

    def insert_rss_history(self, rssid, rtype, name, year, tmdbid, image, desc,
                           season=None, total=None, start=None, keyword=None):
        fields = dict(type=rtype, rssid=str(rssid), name=name, keyword=keyword, year=self._identifier_string(year),
                      tmdbid=self._identifier_string(tmdbid), season=season, image=image, desc=desc,
                      total=self._optional_integer(total), start=self._optional_integer(start))
        return self._subscription(lambda repo: repo.archive(fields), write=True)

    def delete_rss_history(self, rssid):
        return self._config_remove("rss_history", rssid)

    def insert_custom_word(self, replaced, replace, front, back, offset, wtype, gid, season, enabled, regex, whelp,
                           note=None, wid=None):
        fields = dict(replaced=replaced, replace=replace, front=front, back=back, offset=offset,
                      type=int(wtype), group_id=int(gid), season=int(season), enabled=int(enabled),
                      regex=int(regex), help=whelp, note=note)
        return self._config_save("custom_words", fields, wid)

    def delete_custom_word(self, wid):
        return self._config_remove("custom_words", wid)

    def check_custom_word(self, wid, enabled):
        return bool(wid) and self._config_save("custom_words", {"enabled": int(enabled)}, wid)

    def get_custom_words(self, wid=None, gid=None, enabled=None, wtype=None, regex=None):
        if wid:
            where = {"_id": int(wid)}
        elif gid:
            where = {"group_id": int(gid)}
        elif wtype and enabled is not None and regex is not None:
            where = {"enabled": int(enabled), "type": int(wtype), "regex": int(regex)}
        else:
            where = {}
        return self._config_rows("custom_words", where, [("group_id", 1), ("_id", 1)])

    def is_custom_words_existed(self, replaced=None, front=None, back=None, exclude=None):
        if not replaced and not (front and back):
            return False
        where = {"replaced": str(replaced)} if replaced else {"front": str(front), "back": str(back)}
        if exclude:
            where["_id"] = {"$ne": int(exclude)}
        return self._configuration(lambda repo: repo.exists("custom_words", where))

    def insert_custom_word_groups(self, title, year, gtype, tmdbid, season_count, note=None):
        return self._config_save("custom_word_groups", dict(title=title, year=self._identifier_string(year),
            type=int(gtype), tmdbid=int(tmdbid), season_count=int(season_count), note=note))

    def update_custom_word_group(self, gid, title, year, tmdbid, season_count):
        return bool(gid) and self._config_save("custom_word_groups", dict(title=title,
            year=self._identifier_string(year), tmdbid=int(tmdbid), season_count=int(season_count)), gid)

    def delete_custom_word_group(self, gid):
        return bool(gid) and self._configuration(lambda repo: repo.delete_group(gid, words=True), write=True)

    def get_custom_word_groups(self, gid=None, tmdbid=None, gtype=None):
        where = {}
        if gid:
            where = {"_id": int(gid)}
        elif tmdbid and gtype:
            where = {"tmdbid": int(tmdbid), "type": int(gtype)}
        return self._config_rows("custom_word_groups", where)

    def is_custom_word_group_existed(self, tmdbid=None, gtype=None):
        return bool(tmdbid and gtype) and self._configuration(
            lambda repo: repo.exists("custom_word_groups", {"tmdbid": int(tmdbid), "type": int(gtype)}))

    def insert_config_sync_path(self, source, dest, unknown, mode, rename, enabled, note=None, sid=None):
        return self._configuration(lambda repo: repo.save_path(source, dest, unknown, mode, rename,
                                                              enabled, note, sid), write=True)

    def delete_config_sync_path(self, sid):
        return self._configuration(lambda repo: repo.delete_path(sid), write=True)

    def get_config_sync_paths(self, sid=None):
        return self._rows(self._configuration(lambda repo: repo.list_paths(sid)))

    def check_config_sync_paths(self, sid, rename=None, enabled=None):
        return self._configuration(lambda repo: repo.toggle_path(sid, rename, enabled), write=True)

    def delete_download_setting(self, sid):
        return self._config_remove("download_setting", sid)

    def get_download_setting(self, sid=None):
        return self._config_rows("download_setting", {"_id": int(sid)} if sid else {})

    def update_download_setting(self, sid, name, category, tags, content_layout, is_paused, upload_limit,
                                download_limit, ratio_limit, seeding_time_limit, downloader):
        fields = dict(name=name, category=category, tags=tags, content_layout=int(content_layout),
                      is_paused=int(is_paused), upload_limit=int(float(upload_limit)),
                      download_limit=int(float(download_limit)), ratio_limit=int(round(float(ratio_limit), 2) * 100),
                      seeding_time_limit=int(float(seeding_time_limit)), downloader=downloader)
        if not sid:
            fields["note"] = None
        return self._config_save("download_setting", fields, sid)

    def delete_message_client(self, cid):
        return self._config_remove("message_client", cid)

    def get_message_client(self, cid=None):
        return self._config_rows("message_client", {"_id": int(cid)} if cid else {}, [("type", 1), ("_id", 1)])

    def remove_message_client_switch(self, switch_name):
        return self._configuration(lambda repo: repo.retire_switch(switch_name), write=True)

    def insert_message_client(self, name, ctype, config, switchs, interactive, enabled, note="", cid=None):
        fields = dict(name=name, type=str(ctype), config=config, switchs=json.dumps(switchs),
                      interactive=int(interactive), enabled=int(enabled), note=note)
        return self._configuration(lambda repo: repo.message(fields, cid), write=True)

    def check_message_client(self, cid=None, interactive=None, enabled=None, ctype=None):
        if not cid or (interactive is None and enabled is None):
            return False
        fields = {"interactive": int(interactive)} if interactive is not None else {"enabled": int(enabled)}
        return self._configuration(lambda repo: repo.message(fields, cid), write=True)

    def delete_torrent_remove_task(self, tid):
        return self._config_remove("torrent_remove_task", tid)

    def get_torrent_remove_tasks(self, tid=None):
        return self._config_rows("torrent_remove_task", {"_id": int(tid)} if tid else {}, [("name", 1), ("_id", 1)])

    def insert_torrent_remove_task(self, name, action, interval, enabled, samedata, onlynastool,
                                   downloader, config, note=None, tid=None):
        fields = dict(name=name, action=int(action), interval=int(interval), enabled=int(enabled),
                      samedata=int(samedata), onlynastool=int(onlynastool), downloader=downloader,
                      config=json.dumps(config), note=note)
        return self._config_save("torrent_remove_task", fields, tid)

    def delete_douban_history(self, hid):
        return self._config_remove("douban_medias", hid)

    def get_douban_history(self):
        return self._config_rows("douban_medias", order=[("add_time", -1), ("_id", -1)])
