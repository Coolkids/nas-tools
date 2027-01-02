"""TMDB 元数据缓存，沿用业务接口，存储统一交给 CacheLib。"""

import time
from enum import Enum
from threading import RLock

from app.utils.cache_memory import cache_memory_info
from app.utils.cache_policy import cache_ttl
from app.utils.commons import singleton
from app.utils.persistent_cache import PersistentCache
from config import Config

lock = RLock()
CACHE_EXPIRE_TIMESTAMP_STR = "cache_expire_timestamp"
EXPIRE_TIMESTAMP = 7 * 24 * 3600


@singleton
class MetaHelper:
    def __init__(self):
        self._cache = PersistentCache("tmdb_metadata", maxsize=0)
        self.init_config()

    def init_config(self):
        laboratory = Config().get_config("laboratory") or {}
        self._tmdb_cache_expire = bool(laboratory.get("tmdb_cache_expire"))

    def _ttl_seconds(self):
        return cache_ttl("tmdb_metadata", EXPIRE_TIMESTAMP if self._tmdb_cache_expire else 0)

    def _save_entry(self, key, value):
        ttl = self._ttl_seconds()
        value[CACHE_EXPIRE_TIMESTAMP_STR] = int(time.time()) + ttl if ttl else None
        self._cache.set(key, value, ttl=ttl)

    @staticmethod
    def _recognition_cache():
        from app.media.recognition.tmdb_cache_view import RecognitionTmdbCache
        return RecognitionTmdbCache()

    def clear_meta_data(self, include_recognition=True):
        with lock:
            self._cache.clear()
            if include_recognition:
                self._recognition_cache().clear()

    def cache_metadata(self):
        return {"ttl_seconds": self._ttl_seconds()}

    def cache_info(self, include_memory=False):
        with lock:
            info = cache_memory_info(self._cache) if include_memory else {"entries": len(self._cache)}
            return {**info, "ttl_seconds": self._ttl_seconds()}

    def get_meta_data_by_key(self, key):
        with lock:
            info = self._cache.get(key) or {}
            expires = info.get(CACHE_EXPIRE_TIMESTAMP_STR)
            if expires and expires <= time.time() and self._ttl_seconds():
                self._cache.delete(key)
                return {}
            if info:
                self._save_entry(key, info)
            return info

    def dump_meta_data(self, search, page, num):
        with lock:
            values = [(key, {"id": value.get("id"), "title": value.get("title"),
                             "year": value.get("year"),
                             "media_type": value.get("type").value if isinstance(value.get("type"), Enum)
                             else value.get("type"), "poster_path": value.get("poster_path"),
                             "backdrop_path": value.get("backdrop_path")},
                       str(key).replace("[电影]", "").replace("[电视剧]", "")
                       .replace("[未知]", "").replace("-None", ""))
                      for key, value in self._cache.copy().items()
                      if search.casefold() in f"{key} {value.get('title', '')} {value.get('id', '')}".casefold()
                      and str(value.get("id")) != "0"]
            values.extend(self._recognition_cache().entries(search))
            values.sort(key=lambda item: (item[2].casefold(), item[0]))
            start = max(0, page - 1) * num
            return len(values), values[start:start + num]

    def delete_meta_data(self, key):
        with lock:
            recognition = self._recognition_cache()
            if recognition.parse_key(key):
                return recognition.delete(key)
            return self._cache.pop(key)

    def delete_meta_data_by_tmdbid(self, tmdbid):
        with lock:
            for key, value in self._cache.copy().items():
                if str(value.get("id")) == str(tmdbid):
                    self._cache.delete(key)
            self._recognition_cache().delete_by_tmdb_id(tmdbid)

    def delete_unknown_meta(self):
        with lock:
            for key, value in self._cache.copy().items():
                if str(value.get("id")) == "0":
                    self._cache.delete(key)

    def modify_meta_data(self, key, title):
        with lock:
            if not isinstance(title, str) or not title.strip():
                return False
            recognition = self._recognition_cache()
            if recognition.parse_key(key):
                return recognition.modify(key, title.strip())
            value = self._cache.get(key)
            if value:
                value["title"] = title
                self._save_entry(key, value)
            return value

    def update_meta_data(self, meta_data):
        with lock:
            for key, value in (meta_data or {}).items():
                if not self._cache.get(key):
                    value = dict(value)
                    self._save_entry(key, value)

    def save_meta_data(self, force=False):
        # 保留旧的定时任务和 WebAction 入口；CacheLib 写入时已经保存。
        with lock:
            if self._ttl_seconds():
                for key, value in self._cache.copy().items():
                    expires = value.get(CACHE_EXPIRE_TIMESTAMP_STR)
                    if expires is not None and expires <= time.time():
                        self._cache.delete(key)

    def get_cache_title(self, key):
        value = self._cache.get(key) or {}
        return value.get("title") if value.get("id") else None

    def set_cache_title(self, key, cn_title):
        with lock:
            value = self._cache.get(key)
            if value:
                value["title"] = cn_title
                self._save_entry(key, value)
