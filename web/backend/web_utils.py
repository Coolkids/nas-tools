import copy
import re
from urllib.parse import quote_plus
from app.utils.persistent_cache import persistent_memoize
import cn2an

from app.media import Media, Bangumi, DouBan
from app.media.meta import MetaInfo
from app.media.meta._base import MetaBase
from app.utils import StringUtils, SystemUtils, RequestUtils
from app.utils.types import MediaType
from config import Config
from version import APP_VERSION


class WebUtils:

    @staticmethod
    async def get_location(resources, ip):
        """
        根据IP址查询真实地址
        """
        url = 'https://sp0.baidu.com/8aQDcjqpAAV3otqbppnN2DJv/api.php?co=&resource_id=6006&t=1529895387942&ie=utf8' \
              '&oe=gbk&cb=op_aladdin_callback&format=json&tn=baidu&' \
              'cb=jQuery110203920624944751099_1529894588086&_=1529894588088&query=%s' % quote_plus(str(ip))
        try:
            response = await resources.http.read_shared(url, headers={"User-Agent": Config().get_ua()},
                                                        timeout=5, max_bytes=256 * 1024)
            html = response.body.decode("gbk", errors="replace")
            return html.split('location":"', 1)[1].split('"', 1)[0]
        except Exception:
            # 定位是可选信息，网络故障或格式变化不应阻止播放通知。
            return ""

    @staticmethod
    def get_current_version():
        """
        获取当前版本号
        """
        return "%s" % APP_VERSION

    @staticmethod
    def match_douban_media(info, doubanid, mtype):
        """依次用豆瓣原名和中文名匹配 TMDB。"""
        year = info.get("year") or ""
        media_info = None
        for title in dict.fromkeys([info.get("original_title"), info.get("title")]):
            if not title:
                continue
            media_info = Media().get_media_info(title=f"{title} {year}".strip(),
                                                mtype=mtype, append_to_response="all")
            if media_info:
                media_info.douban_id = doubanid
                if media_info.tmdb_info:
                    break
        return media_info

    @staticmethod
    def search_douban_movie(info, doubanid):
        """跳过文件名识别，直接按豆瓣片名搜索 TMDB 电影。"""
        titles = dict.fromkeys(name.strip() for name in (info.get("title"), info.get("original_title"))
                               if name and name.strip())
        names = {name.casefold() for name in titles}
        year = str(info.get("year") or "").strip()
        candidates = set()
        for title in titles:
            for movie in Media().get_tmdb_infos(title=title, mtype=MediaType.MOVIE):
                if not movie.get("id"):
                    continue
                if year and (movie.get("release_date") or "")[:4] != year:
                    continue
                if any((movie.get(key) or "").strip().casefold() in names
                       for key in ("title", "original_title")):
                    candidates.add(movie["id"])

        # 同名电影无法唯一确定时保留豆瓣详情。
        if len(candidates) != 1:
            return None
        media = WebUtils.get_mediainfo_from_id(MediaType.MOVIE, candidates.pop())
        if media:
            media.douban_id = doubanid
        return media

    @staticmethod
    def get_mediainfo_from_id(mtype, mediaid):
        """
        根据TMDB/豆瓣/BANGUMI获取媒体信息
        """
        if not mediaid:
            return None
        media_info = None
        if str(mediaid).startswith("DB:"):
            # 豆瓣
            doubanid = mediaid[3:]
            info = DouBan().get_douban_detail(doubanid=doubanid, mtype=mtype)
            if not info:
                return None
            return WebUtils.match_douban_media(info, doubanid, mtype)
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
        return medias

    @staticmethod
    @persistent_memoize('web_request')
    def request_cache(url):
        """
        带缓存的请求
        """
        from app.alerts import HttpOutcome, digest
        with HttpOutcome("artwork", digest("proxy", url), "图片代理") as outcome:
            if 'douban' in url:
                ret = RequestUtils(referer="https://movie.douban.com").get_res(url)
            else:
                ret = RequestUtils().get_res(url)
            if ret and ret.content:
                outcome.valid = True
                return ret.content
            outcome.ignore = ret is not None and ret.status_code in (304, 404)
            return None

    @staticmethod
    def clear_request_cache():
        """显式失效图片/网页请求缓存，供配置更新和手动刷新调用。"""
        WebUtils.request_cache.cache_clear()
