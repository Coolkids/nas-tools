import json
import time
import traceback

import jsonpath
from lxml import etree

import log
from app.downloader import Downloader
from app.db.scheduler import PersistentBackgroundScheduler
from app.filter import Filter
from app.helper import DbHelper
from app.media import Media
from app.media.meta import MetaInfo
from app.media.recognition.records import (
    annotate_business_short_circuit, record_business_short_circuit,
    record_deferred_parse_result,
)
from app.message import Message
from app.searcher import Searcher
from app.services.reads import read_many, read_headers, response_from_read
from app.alerts import digest, network
from app.subscribe import Subscribe
from app.services.scheduled import HybridExecutor
from app.utils import StringUtils, ExceptionUtils
from app.utils.commons import singleton
from app.utils.types import MediaType, SearchType
from config import Config


@singleton
class RssChecker(object):
    message = None
    searcher = None
    filter = None
    media = None
    filterrule = None
    downloader = None
    subscribe = None
    dbhelper = None

    _scheduler = None
    _rss_tasks = []
    _rss_parsers = []
    _rss_uses = {
        "D": "下载",
        "R": "订阅",
        "S": "搜索"
    }

    def __init__(self):
        self.init_config()

    def init_config(self):
        self.dbhelper = DbHelper()
        self.message = Message()
        self.searcher = Searcher()
        self.filter = Filter()
        self.media = Media()
        self.downloader = Downloader()
        self.subscribe = Subscribe()
        # 停止旧调度器，保留数据库中的下一次执行时间。
        try:
            self.stop_scheduler()
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
        # 读取解析器列表
        rss_parsers = self.dbhelper.get_userrss_parser()
        self._rss_parsers = []
        for rss_parser in rss_parsers:
            self._rss_parsers.append(
                {
                    "id": rss_parser.ID,
                    "name": rss_parser.NAME,
                    "type": rss_parser.TYPE,
                    "format": rss_parser.FORMAT,
                    "params": rss_parser.PARAMS,
                    "note": rss_parser.NOTE
                }
            )
        # 读取任务任务列表
        rsstasks = self.dbhelper.get_userrss_tasks()
        self._rss_tasks = []
        for task in rsstasks:
            parser = self.get_userrss_parser(task.PARSER)
            if task.FILTER:
                filterrule = self.filter.get_rule_groups(groupid=task.FILTER)
            else:
                filterrule = {}
            # 解析属性
            note = {}
            if task.NOTE:
                try:
                    note = json.loads(task.NOTE)
                except Exception as e:
                    print(str(e))
                    note = {}
            save_path = note.get("save_path") or ""
            recognization = note.get("recognization") or "Y"
            try:
                task_sites = json.loads(task.SITES) if task.SITES else {}
            except (TypeError, ValueError):
                task_sites = {}
            indexers = task_sites.get("search_sites", []) if isinstance(task_sites, dict) else []
            self._rss_tasks.append({
                "id": task.ID,
                "name": task.NAME,
                "address": task.ADDRESS,
                "parser": task.PARSER,
                "parser_name": parser.get("name") if parser else "",
                "interval": task.INTERVAL,
                "uses": task.USES if task.USES != "S" else "R",
                "uses_text": self._rss_uses.get(task.USES),
                "include": task.INCLUDE,
                "exclude": task.EXCLUDE,
                "filter": task.FILTER,
                "filter_name": filterrule.get("name") if filterrule else "",
                "update_time": task.UPDATE_TIME,
                "counter": task.PROCESS_COUNT,
                "state": task.STATE,
                "save_path": task.SAVE_PATH or save_path,
                "download_setting": task.DOWNLOAD_SETTING or "",
                "recognization": task.RECOGNIZATION or recognization,
                "over_edition": task.OVER_EDITION or 0,
                "sites": {"search_sites": indexers if isinstance(indexers, list) else []},
                "filter_args": json.loads(task.FILTER_ARGS)
                if task.FILTER_ARGS else {"restype": "", "pix": "", "team": ""},
            })
        # 启动RSS任务
        try:
            rss_workers = max(1, int((Config().get_config("pt") or {}).get("rss_concurrency", 10)))
        except (TypeError, ValueError):
            rss_workers = 10
        self._scheduler = PersistentBackgroundScheduler(namespace='rss', timezone=Config().get_timezone(),
                                              executors={
                                                  'default': HybridExecutor(rss_workers)
                                              },
                                              job_defaults={
                                                  'max_instances': 1,
                                                  'coalesce': True,
                                                  'misfire_grace_time': 300
                                              })
        self._scheduler.start(paused=True)
        rss_flag = False
        for task in self._rss_tasks:
            if (task.get("state") == "Y" and str(task.get("interval")).isdigit()
                    and int(task["interval"]) > 0):
                rss_flag = True
                self._scheduler.add_interval_job('app.rsschecker:RssChecker.check_task_rss',
                                                 id=f'rss_task_{task["id"]}',
                                                 args=[task.get("id")],
                                                 minutes=int(task["interval"]))
        self._scheduler.reconcile_jobs()
        if rss_flag:
            self._scheduler.print_jobs()
            self._scheduler.resume()
            log.info("自定义订阅服务启动")
        else:
            self._scheduler.shutdown()
            self._scheduler = None

    def stop_scheduler(self):
        if self._scheduler and self._scheduler.running:
            self._scheduler.shutdown()
        self._scheduler = None

    def get_rsstask_info(self, taskid=None):
        """
        获取单个RSS任务详细信息
        """
        if taskid:
            if str(taskid).isdigit():
                taskid = int(taskid)
                for task in self._rss_tasks:
                    if task.get("id") == taskid:
                        return task
            else:
                return {}
        return self._rss_tasks

    def check_task_rss(self, taskid):
        """
        处理自定义RSS任务，由定时服务调用
        :param taskid: 自定义RSS的ID
        """
        if not taskid:
            return
        started_at = time.perf_counter()
        # 任务信息
        taskinfo = self.get_rsstask_info(taskid)
        if not taskinfo:
            return
        rss_result = self.__parse_userrss_result(taskinfo)
        return self._process_articles(taskid, taskinfo, rss_result, started_at)

    async def check_task_async(self, resources, worker, taskid):
        started_at = time.perf_counter()
        taskinfo = self.get_rsstask_info(taskid) if taskid else None
        if not taskinfo:
            return
        prepared = await worker(self._prepare_feed, taskinfo)
        if not prepared:
            return
        url, parser, rules = prepared
        scope = digest("rss", taskinfo.get("id"), url)
        sequence = time.monotonic_ns()
        try:
            result = await resources.http.read_shared(url, headers=read_headers(), managed=True)
        except Exception as error:
            network("integration", scope, sequence, error, target="RSS 订阅", operation=getattr(error, "alert_request", None))
            failure = RuntimeError(f"订阅抓取失败：{type(error).__name__}")
            failure._nastool_reported = True
            raise failure from None

        def process():
            articles = self._parse_feed(taskinfo, parser, rules, response_from_read(result), scope, sequence)
            return self._process_articles(taskid, taskinfo, articles, started_at)

        return await worker(process)

    def _process_articles(self, taskid, taskinfo, rss_result, started_at):
        # 需要下载的项目
        rss_download_torrents = []
        # 需要订阅的项目
        rss_subscribe_torrents = []
        # 需要搜索的项目
        rss_search_torrents = []
        if len(rss_result) == 0:
            log.warn("【RssChecker】%s 未下载到数据" % taskinfo.get("name"))
            return
        else:
            log.info("【RssChecker】%s 获取数据：%s" % (taskinfo.get("name"), len(rss_result)))
        # 处理RSS结果
        res_num = 0
        no_exists = {}
        for res in rss_result:
            title = res.get("title")
            media_info = None
            try:
                # 种子名
                if not title:
                    record_business_short_circuit(
                        "", "rss", "prefilter_rejected", "rsschecker_title_missing",
                        {"task_id": taskid, "enclosure": res.get("enclosure")},
                        business_status="error")
                    continue
                # 种子链接
                enclosure = res.get('enclosure')
                # 种子页面
                page_url = res.get('link')
                # 种子大小
                size = StringUtils.str_filesize(res.get('size'))
                # 年份
                year = res.get('year')
                if year and len(year) > 4:
                    year = year[:4]
                # 类型
                mediatype = res.get('type')
                if mediatype:
                    mediatype = MediaType.MOVIE if mediatype == "movie" else MediaType.TV

                log.info("【RssChecker】开始处理：%s" % title)

                # 检查是不是处理过
                meta_name = "%s %s" % (title, year) if year else title
                if self.dbhelper.is_userrss_finished(meta_name, enclosure):
                    log.info("【RssChecker】%s 已处理过" % title)
                    record_business_short_circuit(
                        meta_name, "rss", "prefilter_rejected", "rsschecker_already_processed",
                        {"task_id": taskid, "enclosure": enclosure})
                    continue

                if taskinfo.get("uses") == "D":
                    # 先做本地解析供缓存键和规则使用，确认缓存分支后再决定是否调用 AI。
                    media_info = MetaInfo(title=meta_name, mtype=mediatype,
                                          include_ai=False, record=False)
                    cache_info = (self.media.get_cache_info(media_info)
                                  if taskinfo.get("recognization") == "Y" else {})
                    if taskinfo.get("recognization") == "Y":
                        if cache_info.get("id"):
                            # 有缓存，直接使用缓存
                            record_deferred_parse_result(
                                media_info, meta_name, "rss", "media_cache_hit",
                                "rsschecker_media_cache_hit",
                                {"task_id": taskid, "cache_entity_id": cache_info.get("id"),
                                 "cache_entity_type": cache_info.get("type"),
                                 "cache_title": cache_info.get("title")},
                                business_status="reused", overall_status="success")
                            media_info.tmdb_id = cache_info.get("id")
                            media_info.type = cache_info.get("type")
                            media_info.title = cache_info.get("title")
                            media_info.year = cache_info.get("year")
                        else:
                            media_info = self.media.get_media_info(
                                title=meta_name, mtype=mediatype, pre_parsed=media_info)
                            if not media_info:
                                log.warn("【RssChecker】%s 识别媒体信息出错！" % title)
                                continue
                            if not media_info.tmdb_info:
                                log.info("【RssChecker】%s 识别为 %s 未匹配到媒体信息" % (title, media_info.get_name()))
                                continue
                        # 检查是否已存在
                        if media_info.type == MediaType.MOVIE:
                            exist_flag, no_exists, _ = self.downloader.check_exists_medias(meta_info=media_info,
                                                                                           no_exists=no_exists)
                            if exist_flag:
                                annotate_business_short_circuit(
                                    media_info, "media_library_hit", "rsschecker_media_exists",
                                    {"tmdb_id": media_info.tmdb_id, "task_id": taskid},
                                    business_status="reused")
                                log.info("【RssChecker】电影 %s 已存在" % media_info.get_title_string())
                                continue
                        else:
                            exist_flag, no_exists, _ = self.downloader.check_exists_medias(meta_info=media_info,
                                                                                           no_exists=no_exists)
                            # 当前剧集已存在，跳过
                            if exist_flag:
                                # 已全部存在
                                if not no_exists or not no_exists.get(
                                        media_info.tmdb_id):
                                    log.info("【RssChecker】电视剧 %s %s 已存在" % (
                                        media_info.get_title_string(), media_info.get_season_episode_string()))
                                annotate_business_short_circuit(
                                    media_info, "media_library_hit", "rsschecker_media_exists",
                                    {"tmdb_id": media_info.tmdb_id, "task_id": taskid},
                                    business_status="reused")
                                continue
                            if no_exists.get(media_info.tmdb_id):
                                log.info("【RssChecker】%s 缺失季集：%s"
                                         % (media_info.get_title_string(), no_exists.get(media_info.tmdb_id)))
                    # 大小及种子页面
                    media_info.set_torrent_info(size=size,
                                                page_url=page_url,
                                                site=taskinfo.get("name"),
                                                enclosure=enclosure)
                    # 检查种子是否匹配过滤条件
                    filter_args = {
                        "include": taskinfo.get("include"),
                        "exclude": taskinfo.get("exclude"),
                        "rule": taskinfo.get("filter")
                    }
                    match_flag, res_order, match_msg = self.filter.check_torrent_filter(meta_info=media_info,
                                                                                        filter_args=filter_args)
                    # 未匹配
                    if not match_flag:
                        log.info(f"【RssChecker】{match_msg}")
                        if getattr(media_info, "recognition_request_id", None):
                            annotate_business_short_circuit(
                                media_info, "prefilter_rejected", "rsschecker_filter_rejected",
                                {"filter_message": match_msg, "task_id": taskid})
                        else:
                            record_deferred_parse_result(
                                media_info, meta_name, "rss", "prefilter_rejected",
                                "rsschecker_filter_rejected",
                                {"filter_message": match_msg, "task_id": taskid})
                        continue
                    else:
                        if taskinfo.get("recognization") != "Y" \
                                and not getattr(media_info, "recognition_request_id", None):
                            record_deferred_parse_result(
                                media_info, meta_name, "rss", "recognition_skipped",
                                "rsschecker_recognition_disabled",
                                {"task_id": taskid}, business_status="skipped",
                                overall_status="success")
                        # 匹配优先级
                        media_info.set_torrent_info(res_order=res_order)
                        if taskinfo.get("recognization") == "Y":
                            log.info("【RssChecker】%s 识别为 %s %s 匹配成功" % (
                                title,
                                media_info.get_title_string(),
                                media_info.get_season_episode_string()))
                            # 补充TMDB完整信息
                            if not media_info.tmdb_info:
                                media_info.set_tmdb_info(self.media.get_tmdb_info(mtype=media_info.type,
                                                                                  tmdbid=media_info.tmdb_id))
                            # TMDB信息插入订阅任务
                            if media_info.type != MediaType.MOVIE:
                                self.dbhelper.insert_userrss_mediainfos(taskid, media_info)
                        else:
                            log.info(f"【RssChecker】{title}  匹配成功")
                    # 添加下载列表
                    if not enclosure:
                        log.warn("【RssChecker】%s RSS报文中没有enclosure种子链接" % taskinfo.get("name"))
                        annotate_business_short_circuit(
                            media_info, "prefilter_rejected", "rsschecker_enclosure_missing",
                            {"task_id": taskid}, business_status="error")
                        continue
                    if media_info not in rss_download_torrents:
                        rss_download_torrents.append(media_info)
                        res_num = res_num + 1
                elif taskinfo.get("uses") == "R":
                    # 订阅规则只依赖本地标题/季集；预解析结果随后传给订阅 resolve 继续 AI。
                    media_info = MetaInfo(title=meta_name, mtype=mediatype,
                                          include_ai=False, record=False)
                    # 检查种子是否匹配过滤条件
                    filter_args = {
                        "include": taskinfo.get("include"),
                        "exclude": taskinfo.get("exclude"),
                        "rule": -1

                    }
                    match_flag, _, match_msg = self.filter.check_torrent_filter(meta_info=media_info,
                                                                                filter_args=filter_args)
                    # 未匹配
                    if not match_flag:
                        log.info(f"【RssChecker】{match_msg}")
                        record_deferred_parse_result(
                            media_info, meta_name, "rss", "prefilter_rejected",
                            "rsschecker_filter_rejected",
                            {"filter_message": match_msg, "task_id": taskid})
                        continue
                    # 添加订阅列表
                    if media_info not in rss_subscribe_torrents:
                        rss_subscribe_torrents.append(media_info)
                        res_num = res_num + 1
                else:
                    continue
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
                log.error("【RssChecker】处理RSS发生错误：%s - %s" % (str(e), traceback.format_exc()))
                if media_info and getattr(media_info, "recognition_request_id", None):
                    annotate_business_short_circuit(
                        media_info, "processing_error", "rsschecker_processing_exception",
                        {"error": str(e), "task_id": taskid}, business_status="error")
                elif title:
                    record_business_short_circuit(
                        title, "rss", "processing_error", "rsschecker_processing_exception",
                        {"error": str(e), "task_id": taskid}, business_status="error")
                continue
        log.info("【RssChecker】%s 处理结束，匹配到 %s 个有效资源" % (taskinfo.get("name"), res_num))
        self.dbhelper.insert_rss_torrents_many(rss_download_torrents + rss_subscribe_torrents)
        # 添加下载
        if rss_download_torrents:
            for media in rss_download_torrents:
                ret, ret_msg = self.downloader.download(media_info=media,
                                                        download_dir=taskinfo.get("save_path"),
                                                        download_setting=taskinfo.get("download_setting"))
                if ret:
                    self.message.send_download_message(in_from=SearchType.USERRSS,
                                                       can_item=media)
                    # 下载类型的 这里下载成功了 插入数据库
                    self.dbhelper.insert_rss_torrents(media)
                    # 登记自定义RSS任务下载记录
                    downloader = self.downloader.get_default_client_type().value
                    if media.download_setting:
                        download_attr = self.downloader.get_download_setting(media.download_setting)
                        if download_attr.get("downloader"):
                            downloader = download_attr.get("downloader")
                    self.dbhelper.insert_userrss_task_history(taskid, media.org_string, downloader)
                else:
                    log.error("【RssChecker】添加下载任务 %s 失败：%s" % (
                        media.get_title_string(), ret_msg or "请检查下载任务是否已存在"))
                    if ret_msg:
                        self.message.send_download_fail_message(media, ret_msg)
        # 添加订阅
        if rss_subscribe_torrents:
            for media in rss_subscribe_torrents:
                code, msg, rss_media = self.subscribe.add_rss_subscribe(
                    mtype=media.type,
                    name=media.get_name(),
                    year=media.year,
                    season=media.begin_season,
                    search_sites=taskinfo.get("sites", {}).get("search_sites"),
                    over_edition=True if taskinfo.get("over_edition") else False,
                    filter_restype=taskinfo.get("filter_args", {}).get("restype"),
                    filter_pix=taskinfo.get("filter_args", {}).get("pix"),
                    filter_team=taskinfo.get("filter_args", {}).get("team"),
                    filter_rule=taskinfo.get("filter"),
                    save_path=taskinfo.get("save_path"),
                    download_setting=taskinfo.get("download_setting"),
                    pre_parsed=media,
                )
                if rss_media and code == 0:
                    self.message.send_rss_success_message(in_from=SearchType.USERRSS, media_info=rss_media)
                else:
                    log.warn("【RssChecker】%s 添加订阅失败：%s" % (media.get_name(), msg))

        # 更新状态
        counter = len(rss_download_torrents) + len(rss_subscribe_torrents) + len(rss_search_torrents)
        if counter:
            self.dbhelper.update_userrss_task_info(taskid, counter)
        elapsed = time.perf_counter() - started_at
        log.info("【RssChecker】阶段耗时：拉取/解析/识别/数据库/下载总计 %.3fs，处理 %s 条，平均 %.6fs"
                 % (elapsed, counter, elapsed / counter if counter else 0))

    def _prepare_feed(self, taskinfo):
        """
        获取RSS链接数据，根据PARSER进行解析获取返回结果
        """
        rss_parser = self.get_userrss_parser(taskinfo.get("parser"))
        if not rss_parser:
            log.error("【RssChecker】任务 %s 的解析配置不存在" % taskinfo.get("name"))
            return []
        if not rss_parser.get("format"):
            log.error("【RssChecker】任务 %s 的解析配置不正确" % taskinfo.get("name"))
            return []
        try:
            rss_parser_format = json.loads(rss_parser.get("format"))
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error("【RssChecker】任务 %s 的解析配置不是合法的Json格式" % taskinfo.get("name"))
            return []
        # 拼装链接
        rss_url = taskinfo.get("address")
        if not rss_url:
            return []
        if rss_parser.get("params"):
            _dict = {
                "TMDBKEY": Config().get_config("app").get("rmt_tmdbkey")
            }
            try:
                param_url = rss_parser.get("params").format(**_dict)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
                log.error("【RssChecker】任务 %s 的解析配置附加参数不合法" % taskinfo.get("name"))
                return []
            rss_url = "%s?%s" % (rss_url, param_url) if rss_url.find("?") == -1 else "%s&%s" % (rss_url, param_url)
        return rss_url, rss_parser, rss_parser_format

    def __parse_userrss_result(self, taskinfo):
        prepared = self._prepare_feed(taskinfo)
        if not prepared:
            return []
        rss_url, parser, rules = prepared
        scope = digest("rss", taskinfo.get("id"), rss_url)
        sequence = time.monotonic_ns()
        ret = read_many([rss_url], with_errors=True)[0]
        if isinstance(ret, BaseException):
            if isinstance(ret, Exception):
                network("integration", scope, sequence, ret, target="RSS 订阅", operation=getattr(ret, "alert_request", None))
            return []
        return self._parse_feed(taskinfo, parser, rules, ret, scope, sequence)

    @classmethod
    def _parse_feed(cls, taskinfo, rss_parser, rss_parser_format, ret, scope=None, sequence=None):
        from app.alerts import HttpOutcome
        with HttpOutcome("integration", scope, "RSS 订阅") as outcome:
            outcome.ignore = not scope
            outcome.started = sequence
            outcome.status = getattr(ret, "status_code", None)
            articles = cls._parse_articles(taskinfo, rss_parser, rss_parser_format, ret)
            outcome.valid = articles is not None
            return articles or []

    @staticmethod
    def _parse_articles(taskinfo, rss_parser, rss_parser_format, ret):
        try:
            if not ret:
                return None
            ret.encoding = ret.apparent_encoding
        except Exception as e2:
            ExceptionUtils.exception_traceback(e2)
            return None
        # 解析数据 XPATH
        rss_result = []
        if rss_parser.get("type") == "XML":
            try:
                result_tree = etree.XML(ret.text.encode("utf-8"))
                item_list = result_tree.xpath(rss_parser_format.get("list")) or []
                for item in item_list:
                    rss_item = {}
                    for key, attr in rss_parser_format.get("item", {}).items():
                        if attr.get("path"):
                            if attr.get("namespaces"):
                                value = item.xpath(".//ns:%s" % attr.get("path"),
                                                   namespaces={"ns": attr.get("namespaces")})
                            else:
                                value = item.xpath(attr.get("path"))
                        elif attr.get("value"):
                            value = [attr["value"]]
                        else:
                            continue
                        if value:
                            rss_item.update({key: value[0]})
                    rss_result.append(rss_item)
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error("【RssChecker】任务 %s 获取的订阅报文无法解析：%s" % (taskinfo.get("name"), str(err)))
                return None
        elif rss_parser.get("type") == "JSON":
            try:
                result_json = json.loads(ret.text)
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error("【RssChecker】任务 %s 获取的订阅报文不是合法的Json格式：%s" % (taskinfo.get("name"), str(err)))
                return None
            matches = jsonpath.jsonpath(result_json, rss_parser_format.get("list"))
            item_list = matches[0] if matches else None
            if not isinstance(item_list, list):
                log.error("【RssChecker】任务 %s 获取的订阅报文list后不是列表" % taskinfo.get("name"))
                return None
            for item in item_list:
                rss_item = {}
                for key, attr in rss_parser_format.get("item", {}).items():
                    if attr.get("path"):
                        value = jsonpath.jsonpath(item, attr.get("path"))
                    elif attr.get("value"):
                        value = [attr["value"]]
                    else:
                        continue
                    if value:
                        rss_item.update({key: value[0]})
                rss_result.append(rss_item)
        return rss_result

    def get_userrss_parser(self, pid=None):
        if pid:
            for rss_parser in self._rss_parsers:
                if rss_parser.get("id") == int(pid):
                    return rss_parser
            return {}
        else:
            return self._rss_parsers

    def get_rss_articles(self, taskid):
        """
        查看自定义RSS报文
        :param taskid: 自定义RSS的ID
        """
        if not taskid:
            return
        # 下载订阅的文章列表
        rss_articles = []
        # 任务信息
        taskinfo = self.get_rsstask_info(taskid)
        if not taskinfo:
            return
        rss_result = self.__parse_userrss_result(taskinfo)
        if len(rss_result) == 0:
            return []
        for res in rss_result:
            try:
                # 种子名
                title = res.get('title')
                if not title:
                    continue
                # 种子链接
                enclosure = res.get('enclosure')
                # 种子页面
                link = res.get('link')
                # 副标题
                description = res.get('description')
                # 种子大小
                size = StringUtils.str_filesize(res.get('size'))
                # 发布日期
                date = StringUtils.unify_datetime_str(res.get('date'))
                # 年份
                year = res.get('year')
                if year and len(year) > 4:
                    year = year[:4]
                # 检查是不是处理过
                meta_name = "%s %s" % (title, year) if year else title
                finish_flag = self.dbhelper.is_userrss_finished(meta_name, enclosure)
                # 信息聚合
                params = {
                    "title": title,
                    "link": link,
                    "enclosure": enclosure,
                    "size": size,
                    "description": description,
                    "date": date,
                    "finish_flag": finish_flag,
                }
                if params not in rss_articles:
                    rss_articles.append(params)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
                log.error("【RssChecker】获取RSS报文发生错误：%s - %s" % (str(e), traceback.format_exc()))
        return rss_articles

    def test_rss_articles(self, taskid, title):
        """
        测试RSS报文
        :param taskid: 自定义RSS的ID
        :param title: RSS报文title
        """
        # 任务信息
        taskinfo = self.get_rsstask_info(taskid)
        if not taskinfo:
            return
        # 识别种子名称，开始检索TMDB
        media_info = MetaInfo(title=title, include_ai=False, record=False)
        cache_info = self.media.get_cache_info(media_info)
        if cache_info.get("id"):
            # 有缓存，直接使用缓存
            record_deferred_parse_result(
                media_info, title, "rss", "media_cache_hit", "rsschecker_media_cache_hit",
                {"task_id": taskid, "cache_entity_id": cache_info.get("id"),
                 "cache_entity_type": cache_info.get("type"),
                 "cache_title": cache_info.get("title")},
                business_status="reused", overall_status="success")
            media_info.tmdb_id = cache_info.get("id")
            media_info.type = cache_info.get("type")
            media_info.title = cache_info.get("title")
            media_info.year = cache_info.get("year")
        else:
            media_info = self.media.get_media_info(title=title, pre_parsed=media_info)
            if not media_info:
                log.warn("【RssChecker】%s 识别媒体信息出错！" % title)
        # 检查是否匹配
        filter_args = {
            "include": taskinfo.get("include"),
            "exclude": taskinfo.get("exclude"),
            "rule": taskinfo.get("filter") if taskinfo.get("uses") == "D" else None
        }
        match_flag, res_order, match_msg = self.filter.check_torrent_filter(meta_info=media_info,
                                                                            filter_args=filter_args)
        # 未匹配
        if not match_flag:
            log.info(f"【RssChecker】{match_msg}")
            annotate_business_short_circuit(
                media_info, "prefilter_rejected", "rsschecker_filter_rejected",
                {"filter_message": match_msg, "task_id": taskid})
        else:
            log.info("【RssChecker】%s 识别为 %s %s 匹配成功" % (
                title,
                media_info.get_title_string(),
                media_info.get_season_episode_string()))
        media_info.set_torrent_info(res_order=res_order)
        # 检查是否已存在
        no_exists = {}
        exist_flag = False
        if not media_info.tmdb_id:
            log.info("【RssChecker】%s 识别为 %s 未匹配到媒体信息" % (title, media_info.get_name()))
        else:
            if media_info.type == MediaType.MOVIE:
                exist_flag, no_exists, _ = self.downloader.check_exists_medias(meta_info=media_info,
                                                                               no_exists=no_exists)
                if exist_flag:
                    log.info("【RssChecker】电影 %s 已存在" % media_info.get_title_string())
            else:
                exist_flag, no_exists, _ = self.downloader.check_exists_medias(meta_info=media_info,
                                                                               no_exists=no_exists)
                if exist_flag:
                    # 已全部存在
                    if not no_exists or not no_exists.get(
                            media_info.tmdb_id):
                        log.info("【RssChecker】电视剧 %s %s 已存在" % (
                            media_info.get_title_string(), media_info.get_season_episode_string()))
                if no_exists.get(media_info.tmdb_id):
                    log.info("【RssChecker】%s 缺失季集：%s"
                             % (media_info.get_title_string(), no_exists.get(media_info.tmdb_id)))
        return media_info, match_flag, exist_flag

    def check_rss_articles(self, flag, articles):
        """
        RSS报文处理设置
        :param flag: set_finished/set_unfinish
        :param articles: 报文(title/enclosure)
        """
        try:
            if flag == "set_finished":
                for article in articles:
                    title = article.get("title")
                    enclosure = article.get("enclosure")
                    if not self.dbhelper.is_userrss_finished(title, enclosure):
                        self.dbhelper.simple_insert_rss_torrents(title, enclosure)
            elif flag == "set_unfinish":
                for article in articles:
                    self.dbhelper.simple_delete_rss_torrents(article.get("title"), article.get("enclosure"))
            else:
                return False
            return True
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error("【RssChecker】设置RSS报文状态时发生错误：%s - %s" % (str(e), traceback.format_exc()))
            return False

    def download_rss_articles(self, taskid, articles):
        """
        RSS报文下载
        :param taskid: 自定义RSS的ID
        :param articles: 报文(title/enclosure)
        """
        if not taskid:
            return
        # 任务信息
        taskinfo = self.get_rsstask_info(taskid)
        if not taskinfo:
            return
        for article in articles:
            media = self.media.get_media_info(title=article.get("title"))
            media.set_torrent_info(enclosure=article.get("enclosure"))
            ret, ret_msg = self.downloader.download(media_info=media,
                                                    download_dir=taskinfo.get("save_path"),
                                                    download_setting=taskinfo.get("download_setting"))
            if ret:
                self.message.send_download_message(in_from=SearchType.USERRSS,
                                                   can_item=media)
                # 插入数据库
                self.dbhelper.insert_rss_torrents(media)
                # 登记自定义RSS任务下载记录
                downloader = self.downloader.get_default_client_type().value
                if taskinfo.get("download_setting"):
                    download_attr = self.downloader.get_download_setting(taskinfo.get("download_setting"))
                    if download_attr.get("downloader"):
                        downloader = download_attr.get("downloader")
                self.dbhelper.insert_userrss_task_history(taskid, media.org_string, downloader)
            else:
                log.error("【RssChecker】添加下载任务 %s 失败：%s" % (
                    media.get_title_string(), ret_msg or "请检查下载任务是否已存在"))
                if ret_msg:
                    self.message.send_download_fail_message(media, ret_msg)
                return False
        return True

    def get_userrss_mediainfos(self):
        taskinfos = self.dbhelper.get_userrss_tasks()
        mediainfos_all = []
        for taskinfo in taskinfos:
            mediainfos = json.loads(taskinfo.MEDIAINFOS) if taskinfo.MEDIAINFOS else []
            if mediainfos:
                mediainfos_all += mediainfos
        return mediainfos_all
