import re
from urllib.parse import urlencode

import log
from config import Config
from app.mediaserver.client._base import (_HttpMediaClient, MEDIA_SYNC_PAGE_SIZE,
                                          _get_media_sync_page)
from app.utils.types import MediaServerType
from app.utils import RequestUtils, SystemUtils, ExceptionUtils


class Jellyfin(_HttpMediaClient):
    schema = "jellyfin"
    _counts_path = "Items/Counts"
    _users_path = "Users"
    server_type = MediaServerType.JELLYFIN.value
    _client_config = {}

    _apikey = None
    _host = None
    _user = None
    _libraries = []

    def __init__(self, config=None):
        self._candidate = bool(config)
        if config:
            self._client_config = config
        else:
            self._client_config = Config().get_config('jellyfin')
        self.init_config()

    def init_config(self):
        if self._client_config:
            self._host = self._client_config.get('host')
            if self._host:
                if not self._host.startswith('http'):
                    self._host = "http://" + self._host
                if not self._host.endswith('/'):
                    self._host = self._host + "/"
            self._apikey = self._client_config.get('api_key')
            if self._host and self._apikey:
                self._user = self.get_admin_user()

    @classmethod
    def match(cls, ctype):
        return True if ctype in [cls.schema, cls.server_type] else False

    def get_status(self):
        """
        测试连通性
        """
        return True if self.get_medias_count() else False

    def __get_jellyfin_librarys(self):
        """
        获取Jellyfin媒体库的信息
        """
        if not self._host or not self._apikey:
            return []
        req_url = "%sLibrary/VirtualFolders?api_key=%s" % (self._host, self._apikey)
        try:
            res = self._read_json(req_url)
            if res:
                return res.json()
            else:
                log.error(f"【{self.server_type}】Library/VirtualFolders 未获取到返回数据", handled=True)
                return []
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Library/VirtualFolders 出错：" + str(e))
            return []

    @staticmethod
    def _parse_user_count(data):
        return len(data)

    def get_user_count(self):
        """
        获得用户数量
        """
        if not self._host or not self._apikey:
            return 0
        req_url = self._stats_url(self._users_path)
        try:
            res = self._read_json(req_url)
            if res:
                return self._parse_user_count(res.json())
            else:
                log.error(f"【{self.server_type}】Users 未获取到返回数据", handled=True)
                return 0
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Users出错：" + str(e))
            return 0

    def get_admin_user(self):
        """
        获得管理员用户
        """
        if not self._host or not self._apikey:
            return None
        req_url = self._stats_url(self._users_path)
        try:
            res = self._read_json(req_url)
            if res:
                users = res.json()
                for user in users:
                    if user.get("Policy", {}).get("IsAdministrator"):
                        return user.get("Id")
            else:
                log.error(f"【{self.server_type}】Users 未获取到返回数据", handled=True)
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Users出错：" + str(e))
        return None

    def get_activity_log(self, num):
        """
        获取Jellyfin活动记录
        """
        if not self._host or not self._apikey:
            return []
        req_url = "%sSystem/ActivityLog/Entries?api_key=%s&Limit=%s" % (self._host, self._apikey, num)
        ret_array = []
        try:
            res = self._read_json(req_url)
            if res:
                ret_json = res.json()
                items = ret_json.get('Items')
                for item in items:
                    if item.get("Type") == "SessionStarted":
                        event_type = "LG"
                        event_date = re.sub(r'\dZ', 'Z', item.get("Date"))
                        event_str = "%s, %s" % (item.get("Name"), item.get("ShortOverview"))
                        activity = {"type": event_type, "event": event_str,
                                    "date": SystemUtils.get_local_time(event_date)}
                        ret_array.append(activity)
                    if item.get("Type") == "VideoPlayback":
                        event_type = "PL"
                        event_date = re.sub(r'\dZ', 'Z', item.get("Date"))
                        activity = {"type": event_type, "event": item.get("Name"),
                                    "date": SystemUtils.get_local_time(event_date)}
                        ret_array.append(activity)
            else:
                log.error(f"【{self.server_type}】System/ActivityLog/Entries 未获取到返回数据", handled=True)
                return []
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接System/ActivityLog/Entries出错：" + str(e))
            return []
        return ret_array

    def get_medias_count(self):
        """
        获得电影、电视剧、动漫媒体数量
        :return: MovieCount SeriesCount SongCount
        """
        if not self._host or not self._apikey:
            return None
        req_url = self._stats_url(self._counts_path)
        try:
            res = self._read_json(req_url)
            if res:
                return res.json()
            else:
                log.error(f"【{self.server_type}】Items/Counts 未获取到返回数据", handled=True)
                return {}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Items/Counts出错：" + str(e))
            return {}

    def __get_jellyfin_series_id_by_name(self, name, year):
        """
        根据名称查询Jellyfin中剧集的SeriesId
        """
        if not self._host or not self._apikey or not self._user:
            return None
        req_url = "%sUsers/%s/Items?api_key=%s&searchTerm=%s&IncludeItemTypes=Series&Limit=10&Recursive=true" % (
            self._host, self._user, self._apikey, name)
        try:
            res = self._read_json(req_url)
            if res:
                res_items = res.json().get("Items")
                if res_items:
                    for res_item in res_items:
                        if res_item.get('Name') == name and (
                                not year or str(res_item.get('ProductionYear')) == str(year)):
                            return res_item.get('Id')
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Items出错：" + str(e))
            return None
        return ""

    def __get_jellyfin_season_id_by_name(self, name, year, season):
        """
        根据名称查询Jellyfin中剧集和季对应季的Id
        """
        if not self._host or not self._apikey or not self._user:
            return None, None
        series_id = self.__get_jellyfin_series_id_by_name(name, year)
        if series_id is None:
            return None, None
        if not series_id:
            return "", ""
        if not season:
            season = 1
        req_url = "%sShows/%s/Seasons?api_key=%s&userId=%s" % (
            self._host, series_id, self._apikey, self._user)
        try:
            res = self._read_json(req_url)
            if res:
                res_items = res.json().get("Items")
                if res_items:
                    for res_item in res_items:
                        if int(res_item.get('IndexNumber')) == int(season):
                            return series_id, res_item.get('Id')
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Shows/Id/Seasons出错：" + str(e))
            return None, None
        return "", ""

    def get_movies(self, title, year=None):
        """
        根据标题和年份，检查电影是否在Jellyfin中存在，存在则返回列表
        :param title: 标题
        :param year: 年份，为空则不过滤
        :return: 含title、year属性的字典列表
        """
        if not self._host or not self._apikey or not self._user:
            return None
        req_url = "%sUsers/%s/Items?api_key=%s&searchTerm=%s&IncludeItemTypes=Movie&Limit=10&Recursive=true" % (
            self._host, self._user, self._apikey, title)
        try:
            res = self._read_json(req_url)
            if res:
                res_items = res.json().get("Items")
                if res_items:
                    ret_movies = []
                    for res_item in res_items:
                        if res_item.get('Name') == title and (
                                not year or str(res_item.get('ProductionYear')) == str(year)):
                            ret_movies.append(
                                {'title': res_item.get('Name'), 'year': str(res_item.get('ProductionYear'))})
                            return ret_movies
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Items出错：" + str(e))
            return None
        return []

    def __get_jellyfin_tv_episodes(self, title, year=None, tmdb_id=None, season=None):
        """
        根据标题和年份和季，返回Jellyfin中的剧集列表
        :param title: 标题
        :param year: 年份，可以为空，为空时不按年份过滤
        :param tmdb_id: TMDBID
        :param season: 季
        :return: 集号的列表
        """
        if not self._host or not self._apikey or not self._user:
            return None
        # 电视剧
        series_id, season_id = self.__get_jellyfin_season_id_by_name(title, year, season)
        if series_id is None or season_id is None:
            return None
        if not series_id or not season_id:
            return []
        # 验证tmdbid是否相同
        item_tmdbid = self.get_iteminfo(series_id).get("ProviderIds", {}).get("Tmdb")
        if tmdb_id and item_tmdbid:
            if str(tmdb_id) != str(item_tmdbid):
                return []
        req_url = "%sShows/%s/Episodes?seasonId=%s&&userId=%s&isMissing=false&api_key=%s" % (
            self._host, series_id, season_id, self._user, self._apikey)
        try:
            res_json = self._read_json(req_url)
            if res_json:
                res_items = res_json.json().get("Items")
                exists_episodes = []
                for res_item in res_items:
                    exists_episodes.append(int(res_item.get("IndexNumber")))
                return exists_episodes
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Shows/Id/Episodes出错：" + str(e))
            return None
        return []

    def get_no_exists_episodes(self, meta_info, season, total_num):
        """
        根据标题、年份、季、总集数，查询Jellyfin中缺少哪几集
        :param meta_info: 已识别的需要查询的媒体信息
        :param season: 季号，数字
        :param total_num: 该季的总集数
        :return: 该季不存在的集号列表
        """
        if not self._host or not self._apikey:
            return None
        exists_episodes = self.__get_jellyfin_tv_episodes(meta_info.title, meta_info.year, meta_info.tmdb_id, season)
        if not isinstance(exists_episodes, list):
            return None
        total_episodes = [episode for episode in range(1, total_num + 1)]
        return list(set(total_episodes).difference(set(exists_episodes)))

    def get_image_by_id(self, item_id, image_type):
        """
        根据ItemId从Jellyfin查询图片地址
        :param item_id: 在Emby中的ID
        :param image_type: 图片的类弄地，poster或者backdrop等
        :return: 图片对应在TMDB中的URL
        """
        if not self._host or not self._apikey:
            return None
        req_url = "%sItems/%s/RemoteImages?api_key=%s" % (self._host, item_id, self._apikey)
        try:
            res = self._read_json(req_url)
            if res:
                images = res.json().get("Images")
                for image in images:
                    if image.get("ProviderName") == "TheMovieDb" and image.get("Type") == image_type:
                        return image.get("Url")
            else:
                log.error(f"【{self.server_type}】Items/RemoteImages 未获取到返回数据", handled=True)
                return None
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Items/Id/RemoteImages出错：" + str(e))
            return None
        return None

    def refresh_root_library(self):
        """
        通知Jellyfin刷新整个媒体库
        """
        if not self._host or not self._apikey:
            return False
        req_url = "%sLibrary/Refresh?api_key=%s" % (self._host, self._apikey)
        try:
            res = RequestUtils().post_res(req_url)
            if res:
                return True
            else:
                log.info(f"【{self.server_type}】刷新媒体库失败，无法连接Jellyfin！")
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Library/Refresh出错：" + str(e))
            return False

    def refresh_library_by_items(self, items):
        """
        按类型、名称、年份来刷新媒体库，Jellyfin没有刷单个项目的API，这里直接刷新整库
        :param items: 已识别的需要刷新媒体库的媒体信息列表
        """
        # 没找到单项目刷新的对应的API，先按全库刷新
        if not items:
            return False
        if not self._host or not self._apikey:
            return False
        return self.refresh_root_library()

    def get_libraries(self):
        """
        获取媒体服务器所有媒体库列表
        """
        if self._host and self._apikey:
            self._libraries = self.__get_jellyfin_librarys()
        libraries = []
        for library in self._libraries:
            libraries.append({"id": library.get("ItemId"), "name": library.get("Name")})
        return libraries

    def get_iteminfo(self, itemid):
        """
        获取单个项目详情
        """
        if not itemid:
            return {}
        if not self._host or not self._apikey:
            return {}
        req_url = "%sUsers/%s/Items/%s?api_key=%s" % (
            self._host, self._user, itemid, self._apikey)
        try:
            res = self._read_json(req_url)
            if res and res.status_code == 200:
                return res.json()
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return {}

    def get_items(self, parent):
        """
        分页读取媒体库条目；媒体详情字段直接从分页响应提取。
        """
        if not parent:
            raise ValueError("Jellyfin 媒体库标识为空")
        if not self._host or not self._apikey:
            raise RuntimeError("Jellyfin 连接配置不完整")
        page_size = MEDIA_SYNC_PAGE_SIZE
        start_index = 0
        total_count = None
        try:
            while total_count is None or start_index < total_count:
                params = urlencode({
                    "ParentId": parent,
                    "UserId": self._user,
                    "api_key": self._apikey,
                    "StartIndex": start_index,
                    "Limit": page_size,
                    "Fields": "Path,ProviderIds,OriginalTitle",
                })
                req_url = "%sUsers/%s/Items?%s" % (self._host, self._user, params)
                res = _get_media_sync_page(req_url, "Jellyfin", RequestUtils)
                if not res or res.status_code != 200:
                    raise RuntimeError("Jellyfin 条目分页请求失败")
                payload = res.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
                    raise ValueError("Jellyfin 条目分页响应格式无效")
                raw_total = payload.get("TotalRecordCount")
                if raw_total is not None:
                    if isinstance(raw_total, bool):
                        raise ValueError("Jellyfin 条目分页总数格式无效")
                    page_total = int(raw_total)
                    if page_total < 0 or str(raw_total).strip() != str(page_total):
                        raise ValueError("Jellyfin 条目分页总数格式无效")
                    if total_count is not None and page_total != total_count:
                        raise RuntimeError("Jellyfin 条目分页期间总数发生变化")
                    total_count = page_total

                results = payload["Items"]
                if len(results) > page_size:
                    raise ValueError("Jellyfin 返回条数超过请求的分页上限")
                if total_count is not None and start_index + len(results) > total_count:
                    raise ValueError("Jellyfin 分页条数超过服务器报告的总数")
                for result in results:
                    if not isinstance(result, dict):
                        raise ValueError("Jellyfin 返回了无效的媒体条目")
                    item_type = result.get("Type") or ""
                    if item_type in ("Movie", "Series"):
                        provider_ids = result.get("ProviderIds") or {}
                        yield {"id": result.get("Id"),
                               "library": result.get("ParentId") or parent,
                               "type": item_type,
                               "title": result.get("Name"),
                               "originalTitle": result.get("OriginalTitle"),
                               "year": result.get("ProductionYear"),
                               "tmdbid": provider_ids.get("Tmdb"),
                               "imdbid": provider_ids.get("Imdb"),
                               "path": result.get("Path")}
                    elif "Folder" in item_type:
                        yield from self.get_items(result.get("Id"))

                start_index += len(results)
                if total_count is not None:
                    if start_index >= total_count:
                        break
                    if not results:
                        raise RuntimeError("Jellyfin 媒体条目分页提前结束")
                elif len(results) < page_size:
                    break
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error(f"【{self.server_type}】连接Users/Items出错：" + str(e))
            raise

    def get_playing_sessions(self):
        """
        获取正在播放的会话
        """
        pass
