# -*- coding: utf-8 -*-
import time

from app.utils.persistent_cache import PersistentCache

TokenCache = PersistentCache('TokenCache', ttl=4*3600)

ConfigLoadCache = PersistentCache('ConfigLoadCache', ttl=10)

# T2: Torznab搜索结果缓存 300s
TorznabCache = PersistentCache('TorznabCache', ttl=300, timer=time.time, default=None)

# T6: TMDB英文标题缓存 43200s (12小时)
TmdbEnTitleCache = PersistentCache('TmdbEnTitleCache', ttl=43200, timer=time.time, default=None)

# T7: TMDB热门/最新/即将上映/趋势缓存 43200s (12小时)
TmdbHotMoviesCache = PersistentCache('TmdbHotMoviesCache', ttl=43200, timer=time.time, default=None)
TmdbHotTvsCache = PersistentCache('TmdbHotTvsCache', ttl=43200, timer=time.time, default=None)
TmdbNewMoviesCache = PersistentCache('TmdbNewMoviesCache', ttl=43200, timer=time.time, default=None)
TmdbNewTvsCache = PersistentCache('TmdbNewTvsCache', ttl=43200, timer=time.time, default=None)
TmdbUpcomingMoviesCache = PersistentCache('TmdbUpcomingMoviesCache', ttl=43200, timer=time.time, default=None)
TmdbTrendingCache = PersistentCache('TmdbTrendingCache', ttl=43200, timer=time.time, default=None)

# T11: TMDB季详情缓存 3600s (1小时)
TmdbSeasonDetailCache = PersistentCache('TmdbSeasonDetailCache', ttl=3600, timer=time.time, default=None)
