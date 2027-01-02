import os.path
from io import BytesIO
from PIL import Image
from app.alerts import alerts, digest, network
import time
from functools import cache
from itertools import batched
from urllib.parse import urlsplit
from xml.dom import minidom

import log
from app.helper import FfmpegHelper
from app.media.douban import DouBan
from config import TMDB_IMAGE_W500_URL
from app.services.reads import read_many
from app.utils import DomUtils
from app.utils.types import MediaType
from app.media import Media


class Scraper:
    media = None

    def __init__(self):
        self.media = Media()
        self.douban = DouBan()

    def __gen_common_nfo(self,
                         tmdbinfo: dict,
                         doubaninfo: dict,
                         scraper_nfo: dict,
                         doc,
                         root,
                         chinese=False):
        if scraper_nfo.get("basic"):
            # 添加时间
            DomUtils.add_node(doc, root, "dateadded", time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time())))
            # TMDB
            DomUtils.add_node(doc, root, "tmdbid", tmdbinfo.get("id") or "")
            uniqueid_tmdb = DomUtils.add_node(doc, root, "uniqueid", tmdbinfo.get("id") or "")
            uniqueid_tmdb.setAttribute("type", "tmdb")
            uniqueid_tmdb.setAttribute("default", "true")
            # TVDB IMDB
            if tmdbinfo.get("external_ids"):
                tvdbid = tmdbinfo.get("external_ids", {}).get("tvdb_id", 0)
                if tvdbid:
                    DomUtils.add_node(doc, root, "tvdbid", tvdbid)
                    uniqueid_tvdb = DomUtils.add_node(doc, root, "uniqueid", tvdbid)
                    uniqueid_tvdb.setAttribute("type", "tvdb")
                imdbid = tmdbinfo.get("external_ids", {}).get("imdb_id", "")
                if imdbid:
                    DomUtils.add_node(doc, root, "imdbid", imdbid)
                    uniqueid_imdb = DomUtils.add_node(doc, root, "uniqueid", imdbid)
                    uniqueid_imdb.setAttribute("type", "imdb")
                    uniqueid_imdb.setAttribute("default", "true")
                    uniqueid_tmdb.setAttribute("default", "false")

            # 简介
            xplot = DomUtils.add_node(doc, root, "plot")
            xplot.appendChild(doc.createCDATASection(tmdbinfo.get("overview") or ""))
            xoutline = DomUtils.add_node(doc, root, "outline")
            xoutline.appendChild(doc.createCDATASection(tmdbinfo.get("overview") or ""))
        if scraper_nfo.get("credits"):
            # 导演
            directors, actors = self.media.get_tmdb_directors_actors(tmdbinfo=tmdbinfo)
            if chinese:
                directors, actors = self.__gen_people_chinese_info(directors, actors, doubaninfo)
            for director in directors:
                xdirector = DomUtils.add_node(doc, root, "director", director.get("name") or "")
                xdirector.setAttribute("tmdbid", str(director.get("id") or ""))
            # 演员
            for actor in actors:
                xactor = DomUtils.add_node(doc, root, "actor")
                DomUtils.add_node(doc, xactor, "name", actor.get("name") or "")
                DomUtils.add_node(doc, xactor, "type", "Actor")
                DomUtils.add_node(doc, xactor, "role", actor.get("role") or "")
                DomUtils.add_node(doc, xactor, "order", actor.get("order") if actor.get("order") is not None else "")
                DomUtils.add_node(doc, xactor, "tmdbid", actor.get("id") or "")
                DomUtils.add_node(doc, xactor, "thumb", actor.get('image'))
                DomUtils.add_node(doc, xactor, "profile", actor.get('profile'))
        if scraper_nfo.get("basic"):
            # 风格
            genres = tmdbinfo.get("genres") or []
            for genre in genres:
                DomUtils.add_node(doc, root, "genre", genre.get("name") or "")
            # 评分
            DomUtils.add_node(doc, root, "rating", tmdbinfo.get("vote_average") or "0")
        return doc

    def gen_movie_nfo_file(self,
                           tmdbinfo: dict,
                           doubaninfo: dict,
                           scraper_movie_nfo: dict,
                           out_path,
                           file_name):
        """
        生成电影的NFO描述文件
        :param tmdbinfo: TMDB元数据
        :param doubaninfo: 豆瓣元数据
        :param scraper_movie_nfo: 刮削配置
        :param out_path: 电影根目录
        :param file_name: 电影文件名，不含后缀
        """
        # 开始生成XML
        log.info("【Scraper】正在生成电影NFO文件：%s" % file_name)
        doc = minidom.Document()
        root = DomUtils.add_node(doc, doc, "movie")
        # 公共部分
        doc = self.__gen_common_nfo(tmdbinfo=tmdbinfo,
                                    doubaninfo=doubaninfo,
                                    scraper_nfo=scraper_movie_nfo,
                                    doc=doc,
                                    root=root,
                                    chinese=scraper_movie_nfo.get("credits_chinese"))
        # 基础部分
        if scraper_movie_nfo.get("basic"):
            # 标题
            DomUtils.add_node(doc, root, "title", tmdbinfo.get("title") or "")
            DomUtils.add_node(doc, root, "originaltitle", tmdbinfo.get("original_title") or "")
            # 发布日期
            DomUtils.add_node(doc, root, "premiered", tmdbinfo.get("release_date") or "")
            # 年份
            DomUtils.add_node(doc, root, "year",
                              tmdbinfo.get("release_date")[:4] if tmdbinfo.get("release_date") else "")
        # 保存
        self.__save_nfo(doc, os.path.join(out_path, "%s.nfo" % file_name))

    def gen_tv_nfo_file(self,
                        tmdbinfo: dict,
                        doubaninfo: dict,
                        scraper_tv_nfo: dict,
                        out_path):
        """
        生成电视剧的NFO描述文件
        :param tmdbinfo: TMDB元数据
        :param doubaninfo: 豆瓣元数据
        :param scraper_tv_nfo: 刮削配置
        :param out_path: 电视剧根目录
        """
        # 开始生成XML
        log.info("【Scraper】正在生成电视剧NFO文件：%s" % out_path)
        doc = minidom.Document()
        root = DomUtils.add_node(doc, doc, "tvshow")
        # 公共部分
        doc = self.__gen_common_nfo(tmdbinfo=tmdbinfo,
                                    doubaninfo=doubaninfo,
                                    scraper_nfo=scraper_tv_nfo,
                                    doc=doc,
                                    root=root,
                                    chinese=scraper_tv_nfo.get("credits_chinese"))
        if scraper_tv_nfo.get("basic"):
            # 标题
            DomUtils.add_node(doc, root, "title", tmdbinfo.get("name") or "")
            DomUtils.add_node(doc, root, "originaltitle", tmdbinfo.get("original_name") or "")
            # 发布日期
            DomUtils.add_node(doc, root, "premiered", tmdbinfo.get("first_air_date") or "")
            # 年份
            DomUtils.add_node(doc, root, "year",
                              tmdbinfo.get("first_air_date")[:4] if tmdbinfo.get("first_air_date") else "")
            DomUtils.add_node(doc, root, "season", "-1")
            DomUtils.add_node(doc, root, "episode", "-1")
        # 保存
        self.__save_nfo(doc, os.path.join(out_path, "tvshow.nfo"))

    def gen_tv_season_nfo_file(self, tmdbinfo: dict, season, out_path):
        """
        生成电视剧季的NFO描述文件
        :param tmdbinfo: TMDB季媒体信息
        :param season: 季号
        :param out_path: 电视剧季的目录
        """
        log.info("【Scraper】正在生成季NFO文件：%s" % out_path)
        doc = minidom.Document()
        root = DomUtils.add_node(doc, doc, "season")
        # 添加时间
        DomUtils.add_node(doc, root, "dateadded", time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time())))
        # 简介
        xplot = DomUtils.add_node(doc, root, "plot")
        xplot.appendChild(doc.createCDATASection(tmdbinfo.get("overview") or ""))
        xoutline = DomUtils.add_node(doc, root, "outline")
        xoutline.appendChild(doc.createCDATASection(tmdbinfo.get("overview") or ""))
        # 标题
        DomUtils.add_node(doc, root, "title", "季 %s" % season)
        # 发行日期
        DomUtils.add_node(doc, root, "premiered", tmdbinfo.get("air_date") or "")
        DomUtils.add_node(doc, root, "releasedate", tmdbinfo.get("air_date") or "")
        # 发行年份
        DomUtils.add_node(doc, root, "year", tmdbinfo.get("air_date")[:4] if tmdbinfo.get("air_date") else "")
        # seasonnumber
        DomUtils.add_node(doc, root, "seasonnumber", season)
        # 保存
        self.__save_nfo(doc, os.path.join(out_path, "season.nfo"))

    def gen_tv_episode_nfo_file(self,
                                tmdbinfo: dict,
                                scraper_tv_nfo,
                                season: int,
                                episode: int,
                                out_path,
                                file_name):
        """
        生成电视剧集的NFO描述文件
        :param tmdbinfo: TMDB元数据
        :param scraper_tv_nfo: 刮削配置
        :param season: 季号
        :param episode: 集号
        :param out_path: 电视剧季的目录
        :param file_name: 电视剧文件名，不含后缀
        """
        # 开始生成集的信息
        log.info("【Scraper】正在生成剧集NFO文件：%s" % file_name)
        # 集的信息
        episode_detail = {}
        for episode_info in tmdbinfo.get("episodes") or []:
            if int(episode_info.get("episode_number")) == int(episode):
                episode_detail = episode_info
        if not episode_detail:
            raise ValueError("missing_episode")
        doc = minidom.Document()
        root = DomUtils.add_node(doc, doc, "episodedetails")
        if scraper_tv_nfo.get("episode_basic"):
            # 添加时间
            DomUtils.add_node(doc, root, "dateadded", time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time())))
            # TMDBID
            uniqueid = DomUtils.add_node(doc, root, "uniqueid", tmdbinfo.get("id") or "")
            uniqueid.setAttribute("type", "tmdb")
            uniqueid.setAttribute("default", "true")
            # tmdbid
            DomUtils.add_node(doc, root, "tmdbid", tmdbinfo.get("id") or "")
            # 标题
            DomUtils.add_node(doc, root, "title", episode_detail.get("name") or "第 %s 集" % episode)
            # 简介
            xplot = DomUtils.add_node(doc, root, "plot")
            xplot.appendChild(doc.createCDATASection(episode_detail.get("overview") or ""))
            xoutline = DomUtils.add_node(doc, root, "outline")
            xoutline.appendChild(doc.createCDATASection(episode_detail.get("overview") or ""))
            # 发布日期
            DomUtils.add_node(doc, root, "aired", episode_detail.get("air_date") or "")
            # 年份
            DomUtils.add_node(doc, root, "year",
                              episode_detail.get("air_date")[:4] if episode_detail.get("air_date") else "")
            # 季
            DomUtils.add_node(doc, root, "season", season)
            # 集
            DomUtils.add_node(doc, root, "episode", episode)
            # 评分
            DomUtils.add_node(doc, root, "rating", episode_detail.get("vote_average") or "0")
        if scraper_tv_nfo.get("episode_credits"):
            # 导演
            directors = episode_detail.get("crew") or []
            for director in directors:
                if director.get("known_for_department") == "Directing":
                    xdirector = DomUtils.add_node(doc, root, "director", director.get("name") or "")
                    xdirector.setAttribute("tmdbid", str(director.get("id") or ""))
            # 演员
            actors = episode_detail.get("guest_stars") or []
            for actor in actors:
                if actor.get("known_for_department") == "Acting":
                    xactor = DomUtils.add_node(doc, root, "actor")
                    DomUtils.add_node(doc, xactor, "name", actor.get("name") or "")
                    DomUtils.add_node(doc, xactor, "type", "Actor")
                    DomUtils.add_node(doc, xactor, "tmdbid", actor.get("id") or "")
        # 保存文件
        self.__save_nfo(doc, os.path.join(out_path, os.path.join(out_path, "%s.nfo" % file_name)))

    @staticmethod
    def __download_images(images):
        # 限制每轮驻留内存的图片数量。网络并发和同站限流由应用的异步 HTTP 池管理。
        for batch in batched(images.items(), 5):
            sequence = time.monotonic_ns()
            results = read_many([url for _, url in batch], timeout=30, with_errors=True)
            for (path, _), response in zip(batch, results):
                scope = digest(os.path.abspath(path))
                stem = os.path.splitext(os.path.basename(path))[0].lower()
                label = {"poster": "海报", "fanart": "背景图", "logo": "标志", "banner": "横幅",
                         "disc": "碟面", "clearart": "透明艺术图", "thumb": "缩略图"}.get(stem, "图片")
                if stem.startswith("season"):
                    label = {"poster": "季海报", "banner": "季横幅", "landscape": "季横图"}.get(stem.split("-")[-1], "季图片")
                elif stem.endswith("-thumb"):
                    label = "单集缩略图"
                target = label + " · " + scope[:8]
                advice = "检查图片来源及目录权限，重新刮削同一图片。写入并校验通过后自动恢复。"
                if response is None:
                    network("artwork", scope, sequence, target=target, title=label + "下载失败",
                            stage="download", advice=advice)
                    continue
                if isinstance(response, BaseException):
                    if isinstance(response, Exception) and not getattr(response, "alert_local", False):
                        network("artwork", scope, sequence, response, target=target, title=label + "下载失败",
                                stage="download", operation=getattr(response, "alert_request", None), advice=advice)
                    continue
                try:
                    with Image.open(BytesIO(response.content)) as decoded:
                        if decoded.width * decoded.height > 40000000:
                            raise ValueError("oversize")
                        decoded.load()
                except Exception:
                    network("artwork", scope, sequence, status=200, target=target, title=label + "内容无效",
                            reason="invalid", stage="decode", advice=advice)
                    continue
                created = False
                try:
                    with open(path, "xb") as image:
                        created = True
                        image.write(response.content)
                    if os.path.getsize(path) != len(response.content):
                        raise OSError("incomplete")
                    alerts.success("artwork", scope, sequence)
                    log.info(f"【Scraper】图片已保存：{path}")
                except FileExistsError:
                    continue
                except OSError:
                    leftover = False
                    if created:
                        try:
                            os.unlink(path)
                        except OSError:
                            leftover = True
                    alerts.fail("artwork", scope, "ARTWORK_WRITE", label + "写入失败",
                                target=target, stage="write", started=sequence, needed=0 if leftover else 1,
                                advice="请先核对并处理残缺文件，再重新刮削。" if leftover else advice)

    @staticmethod
    def __save_nfo(doc, out_file):
        sequence = time.monotonic_ns()
        scope = digest(os.path.abspath(out_file))
        try:
            xml_str = doc.toprettyxml(indent="  ", encoding="utf-8")
            with open(out_file, "wb") as xml_file:
                xml_file.write(xml_str)
            if os.path.getsize(out_file) != len(xml_str):
                raise OSError("incomplete")
        except OSError as error:
            alerts.fail("scraper", scope, "NFO_WRITE", "NFO 写入失败", stage="write",
                        target="NFO · " + scope[:8], started=sequence,
                        needed=0 if os.path.exists(out_file) else 1,
                        description="媒体资料文件未完整保存，主文件转移结果不受此告警影响。",
                        advice="检查磁盘空间、目录权限和残缺文件，核对后重新刮削。")
            error._nastool_reported = True
            raise
        alerts.success("scraper", scope, sequence)

    def gen_scraper_files(self, media, scraper_nfo, scraper_pic, dir_path, file_name, file_ext):
        """文件转移线程负责元数据与落盘，图片统一交给应用循环并发下载。"""
        movie = media.type == MediaType.MOVIE
        kind = "movie" if movie else "tv"
        nfo = (scraper_nfo or {}).get(kind) or {}
        pictures = (scraper_pic or {}).get(kind) or {}
        root = dir_path if movie else os.path.dirname(dir_path)
        images = {}

        def collect(url, directory, name):
            if not url:
                return
            extension = os.path.splitext(urlsplit(url).path)[1]
            path = os.path.join(directory, name + (extension or ".jpg"))
            if not os.path.exists(path):
                images[path] = url

        def generate_nfo():
            if not (nfo.get("basic") or nfo.get("credits")):
                return
            if os.path.exists(os.path.join(root, "movie.nfo" if movie else "tvshow.nfo")):
                return
            if movie and os.path.exists(os.path.join(root, file_name + ".nfo")):
                return
            douban = None
            if nfo.get("credits") and nfo.get("credits_chinese"):
                douban = self.douban.get_douban_info(media)
            if movie:
                self.gen_movie_nfo_file(media.tmdb_info, douban, nfo, root, file_name)
            else:
                self.gen_tv_nfo_file(media.tmdb_info, douban, nfo, root)

        def run_task(func, *args):
            try:
                func(*args)
            except Exception as error:
                if not getattr(error, "_nastool_reported", False):
                    picture = func.__name__ in ("artwork", "season_artwork", "episode_thumb", "__download_images")
                    scope = digest(root, file_name, func.__name__, args[:1] if picture else ())
                    alerts.fail("artwork" if picture else "scraper", scope, "SCRAPE_TASK",
                                "图片处理失败" if picture else "媒体资料生成失败",
                                target="刮削任务 · " + scope[:8], warning=picture)
                log.error(f"【Scraper】刮削子任务 {func.__name__} 失败：{type(error).__name__}", handled=True)

        def artwork(key, name, method):
            if key == "poster":
                collect(media.get_poster_image(original=True), root, name)
            elif key == "backdrop":
                collect(media.get_backdrop_image(default=False, original=True), root, name)
            else:
                queryid = media.tmdb_id if movie else media.tvdb_id
                url = getattr(media.fanart, method)(media_type=media.type, queryid=queryid)
                collect(url, dir_path, name)

        run_task(generate_nfo)
        # 保持已有电影、剧集目录和图片命名规则。
        for key, name, method in (
            ("poster", "poster", None),
            ("backdrop", "fanart", None),
            ("background", "background" if movie else "show", "get_background"),
            ("logo", "logo", "get_logo"),
            ("disc", "disc", "get_disc") if movie else ("clearart", "clearart", "get_disc"),
            ("banner", "banner", "get_banner"),
            ("thumb", "thumb", "get_thumb"),
        ):
            if pictures.get(key):
                run_task(artwork, key, name, method)

        if not movie:
            @cache
            def season_detail():
                details = self.media.get_tmdb_tv_season_detail(
                    tmdbid=media.tmdb_id, season=int(media.get_season_seq()))
                if not details:
                    raise ValueError("missing_season")
                return details

            def season_nfo():
                if not os.path.exists(os.path.join(dir_path, "season.nfo")) and season_detail():
                    self.gen_tv_season_nfo_file(season_detail(), int(media.get_season_seq()), dir_path)

            def episode_nfo():
                if not os.path.exists(os.path.join(dir_path, file_name + ".nfo")) and season_detail():
                    self.gen_tv_episode_nfo_file(season_detail(), nfo, int(media.get_season_seq()),
                                                 int(media.get_episode_seq()), dir_path, file_name)

            def season_artwork(key, suffix):
                season = media.get_season_seq()
                lookup = getattr(media.fanart, "get_season" + key)
                url = lookup(media_type=media.type, queryid=media.tvdb_id, season=season)
                if not url and key == "poster":
                    poster = (season_detail() or {}).get("poster_path")
                    if poster:
                        url = TMDB_IMAGE_W500_URL % poster
                collect(url, root, f"season{season.zfill(2)}-{suffix}")

            def episode_thumb():
                path = os.path.join(dir_path, file_name + "-thumb.jpg")
                if os.path.exists(path):
                    return
                url = self.media.get_episode_images(tv_id=media.tmdb_id, season_id=media.get_season_seq(),
                                                    episode_id=media.get_episode_seq(), orginal=True)
                if url:
                    images[path] = url
                else:
                    video = os.path.join(dir_path, file_name + file_ext)
                    if not FfmpegHelper.get_thumb_image_from_video(video_path=video, image_path=path):
                        alerts.fail("artwork", digest(path), "THUMBNAIL", "单集缩略图生成失败",
                                    stage="generate", warning=True)
                        log.warn(f"【Scraper】无法从视频生成缩略图：{video}")

            if nfo.get("season_basic"):
                run_task(season_nfo)
            if nfo.get("episode_basic") or nfo.get("episode_credits"):
                run_task(episode_nfo)
            for key, suffix in (("poster", "poster"), ("banner", "banner"), ("thumb", "landscape")):
                if pictures.get("season_" + key):
                    run_task(season_artwork, key, suffix)
            if pictures.get("episode_thumb"):
                run_task(episode_thumb)

        run_task(self.__download_images, images)

    def __gen_people_chinese_info(self, directors, actors, doubaninfo):
        """
        匹配豆瓣演职人员中文名
        """
        if doubaninfo:
            directors_douban = doubaninfo.get("directors") or []
            actors_douban = doubaninfo.get("actors") or []
            # douban英文名姓和名分开匹配，（豆瓣中名前姓后，TMDB中不确定）
            for director_douban in directors_douban:
                if director_douban["latin_name"]:
                    director_douban["latin_name"] = director_douban.get("latin_name", "").lower().split(" ")
                else:
                    director_douban["latin_name"] = director_douban.get("name", "").lower().split(" ")
            for actor_douban in actors_douban:
                if actor_douban["latin_name"]:
                    actor_douban["latin_name"] = actor_douban.get("latin_name", "").lower().split(" ")
                else:
                    actor_douban["latin_name"] = actor_douban.get("name", "").lower().split(" ")
            # 导演
            if directors:
                for director in directors:
                    director_douban = self.__match_people_in_douban(director, directors_douban)
                    if director_douban:
                        director["name"] = director_douban.get("name")
                    else:
                        log.info("【Scraper】豆瓣该影片或剧集无导演 %s 信息" % director.get("name"))
            # 演员
            if actors:
                for actor in actors:
                    actor_douban = self.__match_people_in_douban(actor, actors_douban)
                    if actor_douban:
                        actor["name"] = actor_douban.get("name")
                        if actor_douban.get("character") != "演员":
                            actor["character"] = actor_douban.get("character")[2:]
                    else:
                        log.info("【Scraper】豆瓣该影片或剧集无演员 %s 信息" % actor.get("name"))
        else:
            log.info("【Scraper】豆瓣无该影片或剧集信息")
        return directors, actors

    def __match_people_in_douban(self, people, peoples_douban):
        """
        名字加又名构成匹配列表
        """
        people_aka_names = self.media.get_tmdbperson_aka_names(people.get("id")) or []
        people_aka_names.append(people.get("name"))
        for people_aka_name in people_aka_names:
            for people_douban in peoples_douban:
                latin_match_res = True
                #  姓和名分开匹配
                for latin_name in people_douban.get("latin_name"):
                    latin_match_res = latin_match_res and (latin_name in people_aka_name.lower())
                if latin_match_res or (people_douban.get("name") == people_aka_name):
                    return people_douban
        return None
