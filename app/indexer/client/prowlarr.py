from app.utils import ExceptionUtils
from app.utils.types import IndexerType
from config import Config
from app.indexer.client._base import _IIndexClient
from app.services.reads import read_external
from app.helper import IndexerConf


class Prowlarr(_IIndexClient):
    schema = "prowlarr"
    _client_config = {}
    index_type = IndexerType.PROWLARR.value

    def __init__(self, config=None):
        super().__init__()
        if config:
            self._client_config = config
        else:
            self._client_config = Config().get_config('prowlarr')
        self.init_config()

    def init_config(self):
        if self._client_config:
            self.api_key = self._client_config.get('api_key')
            self.host = self._client_config.get('host')
            if self.host:
                if not self.host.startswith('http'):
                    self.host = "http://" + self.host
                if not self.host.endswith('/'):
                    self.host = self.host + "/"

    @classmethod
    def match(cls, ctype):
        return True if ctype in [cls.schema, cls.index_type] else False

    def get_status(self):
        """
        检查连通性
        :return: True、False
        """
        if not self.api_key or not self.host:
            return False
        return True if self.get_indexers() else False

    def get_indexers(self):
        """
        获取配置的prowlarr indexer
        :return: indexer 信息 [(indexerId, indexerName, url)]
        """
        if not self.api_key or not self.host:
            return []
        indexer_query_url = f"{self.host}api/v1/indexer?apikey={self.api_key}"
        try:
            ret = read_external(indexer_query_url, timeout=15, feature="async_search")
        except Exception as e2:
            ExceptionUtils.exception_traceback(e2)
            return []
        if not ret:
            return []
        indexers = ret.json()
        return [IndexerConf({"id": v["id"],
                             "name": v["name"],
                             "domain": f'{self.host}{v["id"]}/api'})
                for v in indexers]

    def search(self, *kwargs):
        return super().search(*kwargs)
