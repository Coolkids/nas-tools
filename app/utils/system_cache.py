"""系统缓存管理入口，仅管理可重建的数据。"""

from decimal import Decimal, InvalidOperation, localcontext
import time
from copy import deepcopy

from app.utils import cache_manager
from app.utils.cache_memory import cache_memory_info
from app.utils.cache_policy import CACHE_GROUPS, MAX_TTL_SECONDS
from app.utils.persistent_cache import FUNCTION_CACHES, STORE
from app.utils.storage_jobs import STORAGE_JOBS


LABELS = {
    "TokenCache": "API 认证令牌", "ConfigLoadCache": "配置加载",
    "TorznabCache": "Torznab 搜索",
    "TmdbEnTitleCache": "TMDB 英文标题",
    "TmdbHotMoviesCache": "TMDB 热门电影", "TmdbHotTvsCache": "TMDB 热门电视剧",
    "TmdbNewMoviesCache": "TMDB 最新电影", "TmdbNewTvsCache": "TMDB 最新电视剧",
    "TmdbUpcomingMoviesCache": "TMDB 即将上映", "TmdbTrendingCache": "TMDB 趋势",
    "TmdbSeasonDetailCache": "TMDB 季详情",
    "bangumi": "Bangumi 番剧", "douban_api": "豆瓣 API",
    "douban_detail": "豆瓣详情", "douban_user": "豆瓣用户信息",
    "fanart": "Fanart 图片", "web_request": "图片与网页请求",
    "wallpaper": "登录壁纸", "tmdb_request": "TMDB API 请求",
}


def _caches():
    # 确保还未使用的函数缓存也出现在管理列表中。
    from app.media import bangumi, fanart  # noqa: F401
    from app.media.doubanapi import apiv2, webapi  # noqa: F401
    from app.media.tmdbv3api.tmdb import TMDb
    from web.backend import wallpaper, web_utils  # noqa: F401

    caches = {name: getattr(cache_manager, name) for name in LABELS
              if hasattr(cache_manager, name)}
    caches.update(FUNCTION_CACHES)
    caches["tmdb_request"] = TMDb._parsed_cache
    return caches


def cache_info():
    from app.helper.meta_helper import MetaHelper
    from app.media.recognition import cache

    result = []
    for name, instance in _caches().items():
        result.append({"name": name, "label": LABELS.get(name, name),
                       **cache_memory_info(instance), "max_entries": instance.maxsize,
                       "max_bytes": None, "ttl_seconds": instance.ttl,
                       "stats_at": time.time(), "stats_estimated": True})
    result.append({"name": "recognition_parse", "label": "AI 解析",
                   **cache.info("parse", include_memory=True),
                   "stats_at": time.time(), "stats_estimated": True})
    result.append({"name": "tmdb_metadata", "label": "TMDB 媒体识别",
                   **MetaHelper().cache_info(include_memory=True),
                   "max_entries": None, "max_bytes": None,
                   "stats_at": time.time(), "stats_estimated": True})
    from app.media.recognition.refresh_worker import RefreshWorker
    refresh_worker = RefreshWorker(store=STORE)
    refresh_config = refresh_worker.config()
    refresh_capabilities = refresh_worker.capabilities(refresh_config)
    for layer, label, description in [
            ("identity", "标题 → TMDB ID", "按作品标题复用已确认的 TMDB ID，同一作品各集共用；作品详情独立过期。"),
            ("search", "TMDB 搜索结果", "TMDB 原始搜索结果，独立于作品身份和详情缓存。"),
            ("detail", "TMDB 作品详情", "按 TMDB ID 缓存作品详情，缺失、过期或无效时重新获取。"),
            ("episode", "TMDB 单集详情", "按作品、季、集缓存单集详情。")]:
        name = "recognition_" + layer
        ttl = refresh_config["cache"]["ttl_seconds"][name]
        refresh_enabled = refresh_capabilities["effective_enabled"] and ttl > 0
        refresh_reason = refresh_capabilities["reason"] or ("never_expires" if ttl == 0 else None)
        result.append({"name": name, "label": label, "description": description, **STORE.memory_info(name),
                       "ttl_seconds": ttl,
                       "hot_refresh": {"supported": refresh_capabilities["hot_refresh_supported"],
                                       "enabled": refresh_enabled, "reason": refresh_reason},
                       "max_entries": None, "max_bytes": None,
                       "stats_at": time.time(), "stats_estimated": True})
    for item in result:
        if item.get("name") == "wallpaper":
            item["max_entries"] = 1
        else:
            item["max_entries"] = None
        item.setdefault("max_bytes", None)
    return result


def update_cache_ttl(name, value, unit, expected_version=None):
    """只更新有效期策略，不修改缓存连接和迁移配置。"""
    from config import CONFIG_LOCK, Config

    from app.media.recognition.cache_repository import LAYERS
    valid = set(_caches()) | set(CACHE_GROUPS) | {"recognition_" + layer for layer in LAYERS} | {
        "recognition_parse", "tmdb_metadata"}
    if not isinstance(name, str) or name not in valid:
        raise ValueError("缓存类型无效")
    factors = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
    if not isinstance(unit, str) or unit not in {*factors, "forever"}:
        raise ValueError("有效期单位无效")
    if unit == "forever":
        seconds = 0
    else:
        try:
            raw = str(value)
            if len(raw) > 128:
                raise ValueError
            # Default Decimal precision can round a long fractional second to
            # an integer before validation. Keep every accepted input digit.
            with localcontext() as context:
                context.prec = 256
                duration = Decimal(raw) * factors[unit]
            if (isinstance(value, bool) or not duration.is_finite()
                    or duration != duration.to_integral_value() or not 1 <= duration <= MAX_TTL_SECONDS):
                raise ValueError
            seconds = int(duration)
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            raise ValueError("有效期必须精确为正整数秒，且不超过 36500 天") from None
    # 兼容旧客户端按组设置，新客户端只更新指定子项。
    updates = {key: seconds for key in (name, *CACHE_GROUPS.get(name, ()))}
    with STORAGE_JOBS.maintenance_lock(exclusive=False):
        if STORE.status().get("maintenance"):
            raise ValueError("缓存迁移期间不能修改有效期")
        if expected_version is not None:
            from app.media.recognition.settings_service import save_settings
            save_settings({"cache": {"ttl_seconds": updates}}, expected_version)
            return seconds
        with CONFIG_LOCK:
            config = deepcopy(Config().get_config())
            settings = config.get("cache") or {}
            policies = dict(settings.get("ttl_seconds") or {})
            policies.update(updates)
            config["cache"] = {**settings, "ttl_seconds": policies}
            Config().save_config(config)
    return seconds


def backend_status():
    from app.utils.storage_jobs import STORAGE_JOBS

    status = STORE.status()
    tasks = STORAGE_JOBS.active("cache_migration")
    latest = STORAGE_JOBS.latest("cache_migration")
    current = next((job for job in tasks if job.get("status") not in {"CHECKING", "READY"}), None)
    if (current is None and latest and latest.get("stage") != "CHECK_FAILED"
            and latest.get("status") not in {"CHECKING", "READY"}):
        current = latest
    task_info = ({"job_id": current["job_id"], "status": current["status"],
                  "stage": current["stage"], "updated_at": current["updated_at"],
                  "error": current.get("error"),
                  "result": {key: (current.get("result") or {}).get(key)
                             for key in ("entries", "expired_during_migration",
                                         "wallpaper_entries_limited")
                             if key in (current.get("result") or {})}}
                 if current else None)
    status["current_task"] = task_info
    status["recent_task"] = task_info
    return status


def clear_cache(name):
    from app.helper.meta_helper import MetaHelper
    from app.media.recognition import cache

    with STORAGE_JOBS.maintenance_lock(exclusive=False):
        if STORE.status().get("maintenance"):
            raise ValueError("缓存迁移期间不能清理缓存")
        caches = _caches()
        from app.media.recognition.cache_repository import LAYERS
        layers = {"recognition_" + layer for layer in LAYERS}
        valid = set(caches) | layers | {"recognition_parse", "tmdb_metadata"}
        if not isinstance(name, str) or name not in valid | set(CACHE_GROUPS) | {"all"}:
            raise ValueError("缓存类型无效")
        names = sorted(valid) if name == "all" else (
            [member for member in CACHE_GROUPS[name] if member in caches]
            if name in CACHE_GROUPS else [name])
        cleared = 0
        for target in names:
            if target in layers:
                cleared += STORE.memory_info(target)["entries"]
                STORE.envelope_clear(target)
            elif target.startswith("recognition_"):
                namespace = target.removeprefix("recognition_")
                cleared += cache.info(namespace)["entries"]
                cache.clear(namespace)
            elif target == "tmdb_metadata":
                helper = MetaHelper()
                cleared += helper.cache_info()["entries"]
                helper.clear_meta_data(include_recognition=False)
            else:
                instance = caches[target]
                cleared += instance.memory_info()["entries"]
                instance.clear()
        return cleared
