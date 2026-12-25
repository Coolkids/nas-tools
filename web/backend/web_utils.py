import copy
import re
from app.utils.persistent_cache import persistent_memoize
import cn2an

from app.media import Media, Bangumi, DouBan
from app.media.meta import MetaInfo
from app.media.meta._base import MetaBase
from app.utils import StringUtils, ExceptionUtils, SystemUtils, RequestUtils
from app.utils.types import MediaType
from config import Config
from version import APP_VERSION


class WebUtils:

    @staticmethod
    def get_location(ip):
        """
        根据IP址查询真实地址
        """
        url = 'https://sp0.baidu.com/8aQDcjqpAAV3otqbppnN2DJv/api.php?co=&resource_id=6006&t=1529895387942&ie=utf8' \
              '&oe=gbk&cb=op_aladdin_callback&format=json&tn=baidu&' \
              'cb=jQuery110203920624944751099_1529894588086&_=1529894588088&query=%s' % ip
        r = RequestUtils().get_res(url)
        r.encoding = 'gbk'
        html = r.text
        try:
            c1 = html.split('location":"')[1]
            c2 = c1.split('","')[0]
            return c2
        except Exception as err:
            ExceptionUtils.exception_traceback(err)
            return ""

    @staticmethod
    def get_current_version():
        """
        获取当前版本号
        """
        return "%s" % APP_VERSION

    @staticmethod
    def get_mediainfo_from_id(mtype, mediaid):
        """
        根据TMDB/豆瓣/BANGUMI获取媒体信息
        """
        if not mediaid:
            return None
        from app.utils import WebMediaInfoCache
        cache_key = f"mediainfo:{mtype}:{mediaid}"
        cached = WebMediaInfoCache.get(cache_key)
        if cached is not None:
            return cached
        media_info = None
        if str(mediaid).startswith("DB:"):
            # 豆瓣
            doubanid = mediaid[3:]
            info = DouBan().get_douban_detail(doubanid=doubanid, mtype=mtype)
            if not info:
                return None
            title = info.get("title")
            original_title = info.get("original_title")
            year = info.get("year")
            if original_title:
                media_info = Media().get_media_info(title=f"{original_title} {year}",
                                                    mtype=mtype,
                                                    append_to_response="all")
            if not media_info or not media_info.tmdb_info:
                media_info = Media().get_media_info(title=f"{title} {year}",
                                                    mtype=mtype,
                                                    append_to_response="all")
            media_info.douban_id = doubanid
        elif str(mediaid).startswith("BG:"):
            # BANGUMI
            bangumiid = str(mediaid)[3:]
            info = Bangumi().detail(bid=bangumiid)
            if not info:
                return None
            title = info.get("name")
            title_cn = info.get("name_cn")
            year = info.get("date")[:4] if info.get("date") else ""
            media_info = Media().get_media_info(title=f"{title} {year}",
                                                mtype=MediaType.TV,
                                                append_to_response="all")
            if not media_info or not media_info.tmdb_info:
                media_info = Media().get_media_info(title=f"{title_cn} {year}",
                                                    mtype=MediaType.TV,
                                                    append_to_response="all")
        else:
            # TMDB
            info = Media().get_tmdb_info(tmdbid=mediaid,
                                         mtype=mtype,
                                         append_to_response="all")
            if not info:
                return None
            media_info = MetaInfo(
                title=info.get("title") if mtype == MediaType.MOVIE else info.get("name"),
                include_ai=False, record=False)
            media_info.set_tmdb_info(info)

        WebMediaInfoCache.set(cache_key, media_info)
        return media_info

    @staticmethod
    def search_media_infos(keyword, source=None, page=1, media_type=None, literal_title=False):
        """
        搜索TMDB或豆瓣词条
        :param: keyword 关键字
        :param: source 渠道 tmdb/douban
        :param: page 页码
        :param: media_type 用户指定的媒体类型
        :param: literal_title 将输入作为片名搜索
        """
        if not keyword:
            return []
        from app.utils import WebSearchCache
        cache_key = f"web_search:v3:{source}:{media_type}:{literal_title}:{keyword}:{page}"
        cached = WebSearchCache.get(cache_key)
        if cached is not None:
            return cached
        mtype, key_word, season_num, episode_num, year, content = StringUtils.get_keyword_from_string(keyword)
        mtype = media_type or mtype
        if source == "tmdb":
            use_douban_titles = False
        elif source == "douban":
            use_douban_titles = True
        else:
            use_douban_titles = Config().get_config("laboratory").get("use_douban_titles")
        if use_douban_titles:
            medias = DouBan().search_douban_medias(keyword=key_word,
                                                   mtype=mtype,
                                                   season=season_num,
                                                   episode=episode_num,
                                                   page=page)
        else:
            media = Media()
            series_title = re.split(r"剧场版|劇場版", key_word or "", maxsplit=1)[0].strip(" -:：")
            if mtype is None and series_title and series_title != key_word:
                mtype = MediaType.MOVIE
            if literal_title:
                title = key_word or keyword
                meta_info = MetaBase(title=title)
                tmdbinfos = media.get_tmdb_infos(title=title, year=year, mtype=mtype, page=page)
                if not tmdbinfos and mtype is None and not year:
                    # 多类型搜索无结果时，尝试独立的剧集和电影搜索。
                    tmdbinfos = media.get_tmdb_infos(title=title, mtype=MediaType.TV, page=page)
                    tmdbinfos += media.get_tmdb_infos(title=title, mtype=MediaType.MOVIE, page=page)
            elif mtype == MediaType.MOVIE:
                meta_info = MetaBase(title=content)
                tmdbinfos = media.get_tmdb_infos(title=key_word, year=year, mtype=mtype, page=page)
                if not tmdbinfos and page == 1 and series_title and series_title != key_word:
                    # 剧场版的编号和副标题可能与 TMDB 收录的译名不同。
                    tmdbinfos = media.get_tmdb_infos(title=series_title, year=year, mtype=mtype, page=page)
            else:
                meta_info = MetaInfo(title=content, mtype=mtype)
                tmdbinfos = media.get_tmdb_infos(title=meta_info.get_name(),
                                                 year=meta_info.year,
                                                 mtype=mtype,
                                                 page=page)
            medias = []
            for tmdbinfo in tmdbinfos:
                tmp_info = copy.copy(meta_info)
                tmp_info.set_tmdb_info(tmdbinfo)
                if tmp_info.type != MediaType.MOVIE and tmp_info.begin_season:
                    tmp_info.title = "%s 第%s季" % (tmp_info.title, cn2an.an2cn(meta_info.begin_season, mode='low'))
                if tmp_info.type != MediaType.MOVIE and tmp_info.begin_episode:
                    tmp_info.title = "%s 第%s集" % (tmp_info.title, meta_info.begin_episode)
                medias.append(tmp_info)
        WebSearchCache.set(cache_key, medias)
        return medias

    @staticmethod
    @persistent_memoize('web_request')
    def request_cache(url):
        """
        带缓存的请求
        """
        if 'douban' in url:
            ret = RequestUtils(referer="https://movie.douban.com").get_res(url)
        else:
            ret = RequestUtils().get_res(url)
        if ret:
            return ret.content
        return None

    @staticmethod
    def clear_request_cache():
        """显式失效图片/网页请求缓存，供配置更新和手动刷新调用。"""
        WebUtils.request_cache.cache_clear()
