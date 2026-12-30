import datetime

import log
from app.conf import ModuleConf
from app.runtime.lifecycle import runtime
from app.services.search import SearchMode, search_sites
from app.helper import ProgressHelper, SubmoduleHelper
from app.utils import ExceptionUtils
from app.utils.commons import singleton
from app.utils.types import SearchType, IndexerType
from config import Config


@singleton
class Indexer(object):
    _indexer_schemas = []
    _client = None
    _client_type = None
    progress = None

    def __init__(self):
        self._indexer_schemas = SubmoduleHelper.import_submodules(
            'app.indexer.client',
            filter_func=lambda _, obj: hasattr(obj, 'schema')
        )
        log.debug(f"【Indexer】: 已经加载的索引器：{self._indexer_schemas}")
        self.init_config()

    def init_config(self):
        self.progress = ProgressHelper()
        configured_indexer = Config().get_config("pt").get('search_indexer') or 'jackett'
        self._client_type = ModuleConf.INDEXER_DICT.get(configured_indexer)
        if not self._client_type:
            log.error("配置的索引器类型 %s 不受支持，默认使用 Jackett" % configured_indexer)
            self._client_type = ModuleConf.INDEXER_DICT.get('jackett')
        self._client = self.__get_client(self._client_type)

    def __build_class(self, ctype, conf):
        for indexer_schema in self._indexer_schemas:
            try:
                if indexer_schema.match(ctype):
                    return indexer_schema(conf)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        return None

    def get_indexers(self):
        """
        获取当前索引器的索引站点
        """
        if not self._client:
            return []
        return self._client.get_indexers()

    def get_indexer_dict(self):
        """
        获取索引器字典
        """
        return [
            {
                "id": index.id,
                "name": index.name
            } for index in self.get_indexers()
        ]

    def get_indexer_names(self):
        """
        获取当前索引器的索引站点名称
        """
        return [indexer.name for indexer in self.get_indexers()]

    def __get_client(self, ctype: IndexerType, conf=None):
        return self.__build_class(ctype=ctype.value, conf=conf)

    def get_client(self):
        """
        获取当前索引器
        """
        return self._client

    def get_client_type(self):
        """
        获取当前索引器类型
        """
        return self._client_type

    def search_by_keyword(self,
                          key_word: [str, list],
                          filter_args: dict,
                          match_media=None,
                          in_from: SearchType = None):
        """
        根据关键字调用 Index API 检索
        :param key_word: 检索的关键字，不能为空
        :param filter_args: 过滤条件，对应属性为空则不过滤，{"season":季, "episode":集, "year":年, "type":类型, "site":站点,
                            "restype":质量, "pix":分辨率, "key":其它关键字}
        :param match_media: 需要匹配的媒体信息
        :param in_from: 搜索渠道
        :return: 命中的资源媒体信息列表
        """
        return runtime.submit(lambda resources: self.search_async(
            resources, key_word, filter_args, match_media, in_from=in_from)).result()

    def _prepare_search(self, key_word, filter_args):
        if not key_word:
            return None

        # 配置重载时，同一轮搜索始终使用发现站点时的客户端。
        client = self._client
        indexers = client.get_indexers() if client else []
        if not indexers:
            log.error(f"【{self._client_type.value}】没有有效的索引器配置！")
            return None
        # 计算耗时
        start_time = datetime.datetime.now()
        if filter_args and filter_args.get("site"):
            log.info(f"【{self._client_type.value}】开始检索 %s，站点：%s ..." % (key_word, filter_args.get("site")))
            self.progress.update(ptype='search', text="开始检索 %s，站点：%s ..." % (key_word, filter_args.get("site")))
        else:
            log.info(f"【{self._client_type.value}】开始并行检索 %s，站点数：%s ..." % (key_word, len(indexers)))
            self.progress.update(ptype='search', text="开始并行检索 %s，站点数：%s ..." % (key_word, len(indexers)))
        configured_workers = Config().get_config("pt").get("search_concurrency", 8)
        try:
            configured_workers = max(1, int(configured_workers))
        except (TypeError, ValueError):
            configured_workers = 8
        worker_count = min(len(indexers), configured_workers)
        ua = Config().get_ua()
        return client, indexers, worker_count, ua, start_time

    async def search_async(self, resources, key_word, filter_args, match_media=None, *,
                           in_from=None):
        plan = await resources.database(self._prepare_search, key_word, filter_args)
        if not plan:
            return []
        client, indexers, worker_count, ua, start_time = plan
        # 索引器是单例，超时策略只能属于当前请求，不能写入共享客户端。
        mode = SearchMode.WEB if in_from == SearchType.WEB else SearchMode.DEFAULT
        try:
            ret_array = await search_sites(resources, client, indexers, worker_count, key_word,
                                           filter_args, match_media, self.progress, ua, mode=mode)
        except Exception as exc:
            log.error(f"【Indexer】异步搜索未完成：{type(exc).__name__}")
            raise
        # 计算耗时
        end_time = datetime.datetime.now()
        log.info(f"【{self._client_type.value}】所有站点检索完成，有效资源数：%s，总耗时 %s 秒"
                 % (len(ret_array), (end_time - start_time).seconds))
        self.progress.update(ptype='search', text="所有站点检索完成，有效资源数：%s，总耗时 %s 秒"
                                                  % (len(ret_array), (end_time - start_time).seconds),
                             value=100)
        return ret_array
