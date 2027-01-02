import base64
import ipaddress
import os.path
import re
import socket
import tempfile
import time
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests

import log

from app.utils.http_utils import RequestUtils, TorrentNotFound
from app.utils.torrent_parser import ParsedTorrent, TorrentParser
from config import Config

# Trackers列表
trackers = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://9.rarbg.com:2810/announce",
    "udp://opentracker.i2p.rocks:6969/announce",
    "https://opentracker.i2p.rocks:443/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker1.bt.moack.co.kr:80/announce",
    "udp://tracker.pomf.se:80/announce",
    "udp://tracker.moeking.me:6969/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://p4p.arenabg.com:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://movies.zsw.ca:6969/announce",
    "udp://ipv4.tracker.harry.lu:80/announce",
    "udp://explodie.org:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "https://tracker.nanoha.org:443/announce",
    "https://tracker.lilithraws.org:443/announce",
    "https://tr.burnabyhighstar.com:443/announce",
    "http://tracker.mywaifu.best:6969/announce",
    "http://bt.okmp3.ru:2710/announce"
]


class Torrent:
    _torrent_temp_path = None

    def __init__(self):
        self._torrent_temp_path = Config().get_temp_path()
        os.makedirs(self._torrent_temp_path, exist_ok=True)

    def remove_torrent_file(self, file_path):
        """删除配置 temp 目录下已用完的种子文件。"""
        if not file_path:
            return
        temp_path = os.path.abspath(self._torrent_temp_path)
        file_path = os.path.abspath(file_path)
        if os.path.dirname(file_path) != temp_path:
            return
        try:
            os.remove(file_path)
        except FileNotFoundError:
            pass
        except OSError as err:
            log.warn("【Torrent】删除临时种子文件失败：%s，%s" % (file_path, err))

    def clean_temp_torrent_files(self):
        """清理上次运行遗留在配置 temp 目录中的种子文件。"""
        try:
            with os.scandir(self._torrent_temp_path) as entries:
                for item in entries:
                    if item.is_file(follow_symlinks=False) and item.name.lower().endswith(".torrent"):
                        self.remove_torrent_file(item.path)
        except OSError as err:
            log.warn("【Torrent】清理临时种子文件失败：%s" % err)

    @staticmethod
    def normalize_btih(value):
        """索引器可能返回十六进制或 Base32 格式的 v1 标识。"""
        if not isinstance(value, str):
            return None
        if re.fullmatch(r"[a-fA-F0-9]{40}", value):
            return value.lower()
        if re.fullmatch(r"[A-Za-z2-7]{32}", value):
            return base64.b32decode(value.upper()).hex()
        return None

    @staticmethod
    def _magnet(url, expected):
        """仅接受单条具备有效资源标识的磁力链接，原样保留参数。"""
        if len(url) > 65536 or not url.startswith("magnet:?") or re.search(r"[\x00-\x1f\x7f]", url):
            raise ValueError("磁力链接格式无效")
        params = parse_qs(urlsplit(url).query, max_num_fields=1024)
        hashes = {}
        for xt in params.get("xt", []):
            xt = xt.lower()
            if xt.startswith("urn:btih:"):
                kind, value = "btih", Torrent.normalize_btih(xt[9:])
            elif xt.startswith("urn:btmh:"):
                kind, value = "btmh", xt[9:] if re.fullmatch(r"1220[0-9a-f]{64}", xt[9:]) else None
            else:
                continue
            if not value or hashes.setdefault(kind, value) != value:
                raise ValueError("磁力链接标识无效或冲突")
        if not hashes or (expected and hashes.get("btih") != expected):
            raise ValueError("磁力链接缺少有效标识或与索引结果不符")
        return url

    @staticmethod
    def _check_target(url):
        """只允许公开 HTTP 地址及管理员已配置的本地索引器。"""
        if "\\" in url or re.search(r"[\x00-\x1f\x7f]", url):
            raise ValueError("种子下载地址无效")
        target = urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname or target.username is not None:
            raise ValueError("不支持的种子下载地址")
        for name in ("jackett", "prowlarr"):
            host = (Config().get_config(name) or {}).get("host")
            if host:
                configured = urlsplit(host if "://" in host else "http://" + host)
                if target[:2] == configured[:2]:
                    return
        addresses = socket.getaddrinfo(target.hostname, target.port, type=socket.SOCK_STREAM)
        for address in addresses:
            ip = ipaddress.ip_address(address[4][0])
            if not ip.is_global or ip.is_multicast:
                raise ValueError("不允许访问未配置的内网下载地址")

    @staticmethod
    def fetch(request, url, expected=None, proxy=False):
        """每一跳独立校验，只有明确的链接不可用才允许回退。"""
        deadline = time.monotonic() + 45
        for _ in range(6):
            if url.startswith("magnet:"):
                return Torrent._magnet(url, expected)
            Torrent._check_target(url)
            try:
                location, data = request.get_limited(url, TorrentParser.MAX_SIZE, deadline=deadline)
            except (requests.ConnectTimeout, TorrentNotFound):
                if expected:
                    return f"magnet:?xt=urn:btih:{expected}"
                raise
            if location is not None:
                if re.search(r"[\x00-\x1f\x7f]", location):
                    raise ValueError("种子跳转地址无效")
                previous = urlsplit(url)
                url = urljoin(url, location)
                if urlsplit(url)[:2] != previous[:2]:
                    request = RequestUtils(proxies=Config().get_proxies() if proxy else None)
                continue
            if len(data) <= 65536 and data.lstrip().startswith(b"magnet:"):
                return Torrent._magnet(data.decode("utf-8").strip(), expected)
            return ParsedTorrent(data, expected)
        raise ValueError("种子链接重定向次数过多")

    @staticmethod
    def fetch_url(url, cookie=None, ua=None, referer=None, proxy=False, infohash=None):
        """返回已验证的种子或磁力链接，不把含有密钥的请求异常传给用户。"""
        if not url:
            return None, "URL为空"
        try:
            expected = Torrent.normalize_btih(infohash)
            if url.startswith("magnet:"):
                return Torrent._magnet(url, expected), ""
            request = RequestUtils(headers=ua, cookies=cookie, referer=referer,
                                   proxies=Config().get_proxies() if proxy else None, timeout=15)
            from app.alerts import HttpOutcome, digest
            with HttpOutcome("integration", digest(url, cookie), "种子下载") as outcome:
                try:
                    result = Torrent.fetch(request, url, expected=expected, proxy=proxy)
                except TorrentNotFound:
                    outcome.ignore = True
                    raise
                outcome.ignore = isinstance(result, str)
                outcome.valid = True
                return result, ""
        except TorrentNotFound:
            return None, "种子链接已失效（404）"
        except (requests.RequestException, OSError, UnicodeError) as err:
            return None, f"种子请求或响应异常（{type(err).__name__}）"
        except ValueError as err:
            return None, str(err)

    def get_torrent_info(self, url, cookie=None, ua=None, referer=None, proxy=False):
        """为需要本地路径的调用方保存已校验的种子。"""
        result, error = self.fetch_url(url, cookie, ua, referer, proxy)
        if not isinstance(result, ParsedTorrent):
            return None, result, "", [], error or "磁力链接"
        file_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=self._torrent_temp_path, suffix=".torrent",
                                             delete=False) as target:
                file_path = target.name
                target.write(result.content)
            return file_path, result.content, result.folder, result.files, ""
        except Exception as err:
            self.remove_torrent_file(file_path)
            return None, None, "", [], f"下载种子文件出现异常：{err}"

    def save_torrent_file(self, url, cookie=None, ua=None, referer=None, proxy=False):
        """保留仅需临时路径和内容的调用接口。"""
        path, content, _, _, error = self.get_torrent_info(url, cookie, ua, referer, proxy)
        return path, content, error

    @staticmethod
    def convert_hash_to_magnet(hash_text, title):
        """
        根据hash值，转换为磁力链，自动添加tracker
        :param hash_text: 种子Hash值
        :param title: 种子标题
        """
        if not hash_text or not title:
            return None
        hash_text = re.search(r'[0-9a-z]+', hash_text, re.IGNORECASE)
        if not hash_text:
            return None
        hash_text = hash_text.group(0)
        ret_magnet = f'magnet:?xt=urn:btih:{hash_text}&dn={quote(title)}'
        for tracker in trackers:
            ret_magnet = f'{ret_magnet}&tr={quote(tracker)}'
        return ret_magnet

    @staticmethod
    def add_trackers_to_magnet(url, title=None):
        """
        添加tracker和标题到磁力链接
        """
        if not url or not title:
            return None
        ret_magnet = url
        if title and url.find("&dn=") == -1:
            ret_magnet = f'{ret_magnet}&dn={quote(title)}'
        for tracker in trackers:
            ret_magnet = f'{ret_magnet}&tr={quote(tracker)}'
        return ret_magnet

    @staticmethod
    def get_torrent_files(path):
        """获取本地种子的主目录和文件清单。"""
        _, folder, files, error = Torrent.read_torrent_content(path)
        return folder, files, error

    @staticmethod
    def read_torrent_content(path):
        """从同一份有大小限制的数据读取种子内容和文件清单。"""
        if not path or not os.path.isfile(path):
            return None, "", [], f"种子文件不存在：{path}"
        try:
            with open(path, "rb") as source:
                content = source.read(TorrentParser.MAX_SIZE + 1)
            folder, files = TorrentParser.parse(content)
            return content, folder, files, ""
        except Exception as err:
            return None, "", [], f"读取种子文件出错：{err}"

    @staticmethod
    def has_media_title(name):
        """下载器获取元数据前可能只返回磁力链接或 BT 哈希。"""
        if not isinstance(name, str):
            return False
        name = name.strip()
        if not name or name.lower().startswith("magnet:"):
            return False
        # 只匹配完整的哈希占位名，保留带校验码的正常资源标题。
        return not re.fullmatch(
            r"(?:(?:urn:)?btih:)?(?:[0-9a-f]{40}|[a-z2-7]{32})"
            r"|(?:(?:urn:)?btmh:)?(?:1220)?[0-9a-f]{64}",
            name, re.IGNORECASE | re.ASCII)

    @staticmethod
    def get_magnet_title(url):
        """
        从磁力链接中获取标题
        """
        if not url:
            return ""
        title = parse_qs(urlsplit(url).query).get("dn", [""])[0].strip()
        return title if Torrent.has_media_title(title) else ""

    @staticmethod
    def get_intersection_episodes(target, source, title):
        """
        对两个季集字典进行判重，有相同项目的取集的交集
        """
        if not source or not title:
            return target
        if not source.get(title):
            return target
        if not target.get(title):
            target[title] = source.get(title)
            return target
        index = -1
        for target_info in target.get(title):
            index += 1
            source_info = None
            for info in source.get(title):
                if info.get("season") == target_info.get("season"):
                    source_info = info
                    break
            if not source_info:
                continue
            if not source_info.get("episodes"):
                continue
            if not target_info.get("episodes"):
                target_episodes = source_info.get("episodes")
                target[title][index]["episodes"] = target_episodes
                continue
            target_episodes = list(set(target_info.get("episodes")).intersection(set(source_info.get("episodes"))))
            target[title][index]["episodes"] = target_episodes
        return target
