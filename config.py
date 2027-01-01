import os
import shutil
import sys
import tempfile
import json
from copy import deepcopy
from threading import Lock, RLock
import ruamel.yaml

# 种子名/文件名要素分隔字符
SPLIT_CHARS = r"\.|\s+|\(|\)|\[|]|-|\+|【|】|/|～|;|&|\||#|_|「|」|（|）|~"
# 默认User-Agent
DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
# 收藏了的媒体的目录名，名字可以改，在Emby中点击红星则会自动将电影转移到此分类下，需要在Emby Webhook中配置用户行为通知
RMT_FAVTYPE = '精选'
# 支持的媒体文件后缀格式
RMT_MEDIAEXT = ['.mp4', '.mkv', '.ts', '.iso',
                '.rmvb', '.avi', '.mov', '.mpeg',
                '.mpg', '.wmv', '.3gp', '.asf',
                '.m4v', '.flv', '.m2ts', '.strm']
# 支持的字幕文件后缀格式
RMT_SUBEXT = ['.srt', '.ass', '.ssa']
# 电视剧动漫的分类genre_ids
ANIME_GENREIDS = ['16']
# 默认过滤的文件大小，150M
RMT_MIN_FILESIZE = 150 * 1024 * 1024
# 删种检查时间间隔
AUTO_REMOVE_TORRENTS_INTERVAL = 1800
# 下载文件转移检查时间间隔，
PT_TRANSFER_INTERVAL = 300
# TMDB信息缓存定时保存时间
METAINFO_SAVE_INTERVAL = 600
# SYNC目录同步聚合转移时间
SYNC_TRANSFER_INTERVAL = 60
# RSS队列中处理时间间隔
RSS_CHECK_INTERVAL = 300
# 刷新订阅TMDB数据的时间间隔（小时）
RSS_REFRESH_TMDB_INTERVAL = 6
# 刷流删除的检查时间间隔
BRUSH_REMOVE_TORRENTS_INTERVAL = 300
# 定时清除未识别的缓存时间间隔（小时）
META_DELETE_UNKNOWN_INTERVAL = 12
# 定时刷新壁纸的间隔（小时）
REFRESH_WALLPAPER_INTERVAL = 1
# fanart的api，用于拉取封面图片
FANART_MOVIE_API_URL = 'https://webservice.fanart.tv/v3/movies/%s?api_key=d2d31f9ecabea050fc7d68aa3146015f'
FANART_TV_API_URL = 'https://webservice.fanart.tv/v3/tv/%s?api_key=d2d31f9ecabea050fc7d68aa3146015f'
# 默认背景图地址
DEFAULT_TMDB_IMAGE = 'https://s3.bmp.ovh/imgs/2022/07/10/77ef9500c851935b.webp'
# 默认微信消息代理服务器地址
DEFAULT_WECHAT_PROXY = 'https://wechat.nastool.cn'
# 默认OCR识别服务地址
DEFAULT_OCR_SERVER = 'https://nastool.cn'
# 默认TMDB代理服务地址
DEFAULT_TMDB_PROXY = 'https://tmdb.nastool.cn'
# TMDB图片地址
TMDB_IMAGE_W500_URL = 'https://image.tmdb.org/t/p/w500%s'
TMDB_IMAGE_W1280_URL = 'https://image.tmdb.org/t/p/w1280%s'
TMDB_IMAGE_ORIGINAL_URL = 'https://image.tmdb.org/t/p/original%s'
TMDB_IMAGE_FACE_URL = 'https://image.tmdb.org/t/p/h632%s'
TMDB_PEOPLE_PROFILE_URL = 'https://www.themoviedb.org/person/%s'
# 添加下载时增加的标签，开始只监控NASTool添加的下载时有效
PT_TAG = "NASTOOL"
# 电影默认命名格式
DEFAULT_MOVIE_FORMAT = '{title} ({year})/{title} ({year})-{part} - {videoFormat}'
# 电视剧默认命名格式
DEFAULT_TV_FORMAT = '{title} ({year})/Season {season}/{title} - {season_episode}-{part} - 第 {episode} 集'
# WebDriver路径
WEBDRIVER_PATH = {
    "Docker": "/usr/lib/chromium/chromedriver"
}

# Xvfb虚拟显示路程
XVFB_PATH = [
    "/usr/bin/Xvfb",
    "/usr/local/bin/Xvfb"
]

# 线程锁
lock = Lock()
CONFIG_LOCK = RLock()

# 全局实例
_CONFIG = None


def singleconfig(cls):
    def _singleconfig(*args, **kwargs):
        global _CONFIG
        if not _CONFIG:
            with lock:
                _CONFIG = cls(*args, **kwargs)
        return _CONFIG

    return _singleconfig


@singleconfig
class Config(object):
    _config = {}
    _config_path = None

    def __init__(self):
        self._config_path = os.environ.get('NASTOOL_CONFIG')
        if not os.environ.get('TZ'):
            os.environ['TZ'] = 'Asia/Shanghai'
        self.init_syspath()
        self.init_config()

    def init_config(self):
        try:
            if not self._config_path:
                print("【Config】NASTOOL_CONFIG 环境变量未设置，程序无法工作，正在退出...")
                quit()
            if not os.path.exists(self._config_path):
                template = os.path.join(self.get_inner_config_path(), "config.example.yaml")
                os.makedirs(os.path.dirname(os.path.abspath(self._config_path)), exist_ok=True)
                # 独占创建，避免覆盖已有配置。容器即使使用 UMASK=000 也只允许所有者读写。
                def open_private(path, flags):
                    return os.open(path, flags, 0o600)

                try:
                    with open(template, "rb") as src, open(self._config_path, "xb", opener=open_private) as dst:
                        shutil.copyfileobj(src, dst)
                except FileExistsError:
                    pass
                else:
                    print("【Config】已从 config.example.yaml 创建初始配置")
            with open(self._config_path, mode='r', encoding='utf-8') as cf:
                try:
                    # 读取配置
                    print("正在加载配置：%s" % self._config_path)
                    self._config = ruamel.yaml.YAML().load(cf)
                except Exception as e:
                    print("【Config】配置文件 config.yaml 格式出现严重错误！请检查：%s" % str(e))
                    self._config = {}
        except Exception as err:
            print("【Config】加载 config.yaml 配置出错：%s" % str(err))
            return False

    def init_syspath(self):
        with open(os.path.join(self.get_root_path(),
                               "third_party.txt"), "r") as f:
            for third_party_lib in f.readlines():
                module_path = os.path.join(self.get_root_path(),
                                           "third_party",
                                           third_party_lib.strip()).replace("\\", "/")
                if module_path not in sys.path:
                    sys.path.append(module_path)

    def get_proxies(self):
        return self.get_config('app').get("proxies")

    def get_ua(self):
        return self.get_config('app').get("user_agent") or DEFAULT_UA

    def get_config(self, node=None):
        if not node:
            return self._config
        return self._config.get(node, {})

    def get_config_for_api(self):
        """返回前端配置快照；缓存口令只报告是否已设置。"""
        config = deepcopy(self._config)
        # 连接串中可能误填凭据，通用配置接口只公开非敏感状态。
        for key in ("mongodb", "valkey"):
            section = config.get(key)
            if isinstance(section, dict):
                config[key] = {k: section[k] for k in ("mode", "database", "port", "db", "tls",
                                                        "connect_timeout_seconds") if k in section}
                config[key]["password_set"] = bool(section.get("password") or section.get("password_file"))
        cache = config.get("cache")
        if isinstance(cache, dict):
            cache["password_set"] = bool(cache.get("password"))
            cache["username_set"] = bool(cache.get("username"))
            cache["password"] = ""
            cache["username"] = ""
        config.pop("database", None)
        providers = (config.get("recognition") or {}).get("providers") or {}
        if isinstance(providers, dict):
            from app.media.recognition.trace import redact
            for name, options in list(providers.items()):
                if isinstance(options, dict):
                    sanitized = redact(json.loads(json.dumps(options)))
                    for field in ("api_key", "authorization", "password", "token", "secret"):
                        sanitized.pop(field, None)
                    if name == "openai":
                        from app.media.recognition.secrets import SecretManager
                        sanitized.update(SecretManager().metadata())
                    providers[name] = sanitized
        return config

    def save_config(self, new_cfg, *, private=False):
        with CONFIG_LOCK:
            return self._save_config(new_cfg, private=private)

    def _save_config(self, new_cfg, *, private=False):
        config_dir = os.path.dirname(os.path.abspath(self._config_path))
        os.makedirs(config_dir, exist_ok=True)
        old_mode = None
        try:
            old_mode = os.stat(self._config_path).st_mode & 0o777
        except OSError:
            pass
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config_dir,
                                             prefix=".config.", suffix=".tmp", delete=False) as sf:
                temporary_path = sf.name
                yaml = ruamel.yaml.YAML()
                yaml.dump(new_cfg, sf)
                sf.flush()
                os.fsync(sf.fileno())
            if old_mode is not None and not private:
                os.chmod(temporary_path, old_mode)
            os.replace(temporary_path, self._config_path)
            try:
                directory_fd = os.open(config_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
        except Exception:
            if temporary_path and os.path.exists(temporary_path):
                os.remove(temporary_path)
            raise
        # Publish the new in-memory snapshot only after the atomic disk swap.
        self._config = new_cfg
        return True

    def get_config_path(self):
        return os.path.dirname(self._config_path)

    def get_temp_path(self):
        return os.path.join(self.get_config_path(), "temp")

    @staticmethod
    def get_root_path():
        return os.path.dirname(os.path.realpath(__file__))

    def get_inner_config_path(self):
        return os.path.join(self.get_root_path(), "config")

    def get_domain(self):
        domain = (self.get_config('app') or {}).get('domain')
        if domain and not domain.startswith('http'):
            domain = "http://" + domain
        return domain

    @staticmethod
    def get_timezone():
        return os.environ.get('TZ')
