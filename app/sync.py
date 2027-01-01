import os
import re
import stat
import threading
import traceback
from xml.etree import ElementTree

import log
from pymongo.errors import PyMongoError
from app.conf import ModuleConf
from app.runtime.lifecycle import runtime
from app.runtime.background import BackgroundBusy
from app.services.monitor import DirectoryMonitor
from app.services.transfers import monitor_async
from app.transfer_tasks import PathConflict, canonical, occupy
from app.helper import DbHelper
from config import RMT_MEDIAEXT, Config
from app.filetransfer import FileTransfer
from app.utils.commons import singleton
from app.utils import PathUtils, ExceptionUtils
from app.utils.types import SyncType, OsType, RmtMode

lock = threading.Lock()
_DIRECTORY_METADATA = {".ds_store", "thumbs.db", "desktop.ini", "movie.nfo", "tvshow.nfo", "season.nfo"}
_DIRECTORY_ART = {
    "folder", "poster", "fanart", "banner", "clearart", "clearlogo", "logo", "landscape",
    "disc", "background", "show", "thumb", "backdrop",
}
_ART_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tbn"}
_SEASON_ART = re.compile(r"season[0-9]{1,3}-(?:poster|banner|landscape|thumb)")
_EPISODE_NAME = re.compile(r"(?<![a-z0-9])s[0-9]{1,3}[ ._-]*e[0-9]{1,4}(?![0-9])")


def _removable_metadata(path, info):
    name = os.path.basename(path)
    name = name.casefold()
    stem, extension = os.path.splitext(name)
    if name in _DIRECTORY_METADATA:
        return True
    if extension in _ART_EXTENSIONS:
        return stem in _DIRECTORY_ART or _SEASON_ART.fullmatch(stem) is not None
    if extension != ".nfo":
        return False
    if name == "episode.nfo" or _EPISODE_NAME.search(stem):
        return True
    # 无季集标记的文件也可能是剧集 NFO，只读取有限的文件头确认根元素。
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            current = os.fstat(stream.fileno())
            if not stat.S_ISREG(current.st_mode) or not os.path.samestat(current, info):
                return False
            header = stream.read(16 * 1024)
        parser = ElementTree.XMLPullParser(events=("start",))
        parser.feed(header)
        return next((element.tag == "episodedetails" for _, element in parser.read_events()), False)
    except (OSError, ElementTree.ParseError, UnicodeError, LookupError):
        return False


def _remove_metadata_directory(path, blocked):
    """先核对整个目录树，再逐个删除确认过的目录级元数据和空目录。"""
    folders, files = [], []
    remaining = [path]
    while remaining:
        current = remaining.pop()
        if blocked(current) or PathUtils.is_invalid_path(current) or os.path.ismount(current):
            return False
        folder_stat = os.lstat(current)
        if not stat.S_ISDIR(folder_stat.st_mode) or canonical(current) != current:
            return False
        folders.append((current, folder_stat))
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = os.path.normcase(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    remaining.append(entry_path)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or not _removable_metadata(entry_path, info):
                        return False
                    files.append((entry_path, info))
                else:
                    return False

    def unchanged(location, expected):
        current = os.lstat(location)
        return canonical(location) == location and os.path.samestat(current, expected)

    if not all(unchanged(folder, info) for folder, info in folders):
        return False
    for file, info in files:
        current = os.lstat(file)
        if (canonical(file) != file or current.st_mode != info.st_mode or not os.path.samestat(current, info)
                or current.st_mtime_ns != info.st_mtime_ns or current.st_size != info.st_size):
            return False
        os.unlink(file)
    for folder, info in reversed(folders):
        if not unchanged(folder, info):
            return False
        os.rmdir(folder)
    return True


@singleton
class Sync(object):
    filetransfer = None
    dbhelper = None

    sync_dir_config = {}
    _sync_paths = []
    _sync_sys = OsType.LINUX
    _synced_files = set()
    _need_sync_paths = {}
    _immediate = {}

    def __init__(self):
        self._service_lock = threading.RLock()
        self._watching = False
        self._monitor = None
        self._history_pending = set()
        self.init_config()

    def init_config(self):
        self.dbhelper = DbHelper()
        self.filetransfer = FileTransfer()
        sync = Config().get_config('sync')
        sync_paths = self.dbhelper.get_config_sync_paths()
        with self._service_lock:
            previous = set(self.sync_dir_config), self._sync_sys
            self._sync_sys = OsType.WINDOWS if sync and sync.get('nas_sys') == "windows" else OsType.LINUX
            self._sync_paths = sync_paths if sync else []
            self.init_sync_dirs()
            if self._watching and previous != (set(self.sync_dir_config), self._sync_sys):
                self.run_service()

    def init_sync_dirs(self):
        """
        初始化监控文件配置
        """
        directories = {}
        if self._sync_paths:
            for sync_item in self._sync_paths:
                if not sync_item:
                    continue
                # ID
                sync_id = sync_item.ID
                # 启用标志
                enabled = True if sync_item.ENABLED else False
                # 仅硬链接标志
                only_link = False if sync_item.RENAME else True
                # 转移方式
                path_syncmode = ModuleConf.RMT_MODES.get(sync_item.MODE)
                # 源目录|目的目录|未知目录
                monpath = sync_item.SOURCE
                target_path = sync_item.DEST
                unknown_path = sync_item.UNKNOWN
                if target_path and unknown_path:
                    log.info("【Sync】读取到监控目录：%s，目的目录：%s，未识别目录：%s，转移方式：%s" % (
                        monpath, target_path, unknown_path, path_syncmode.value))
                elif target_path:
                    log.info(
                        "【Sync】读取到监控目录：%s，目的目录：%s，转移方式：%s" % (monpath, target_path, path_syncmode.value))
                else:
                    log.info("【Sync】读取到监控目录：%s，转移方式：%s" % (monpath, path_syncmode.value))
                if not enabled:
                    log.info("【Sync】%s 不进行监控和同步：手动关闭" % monpath)
                    continue
                if only_link:
                    log.info("【Sync】%s 不进行识别和重命名" % monpath)
                if target_path and not os.path.exists(target_path):
                    log.info("【Sync】目的目录不存在，正在创建：%s" % target_path)
                    os.makedirs(target_path)
                if unknown_path and not os.path.exists(unknown_path):
                    log.info("【Sync】未识别目录不存在，正在创建：%s" % unknown_path)
                    os.makedirs(unknown_path)
                # 登记关系
                if os.path.exists(monpath):
                    directories[monpath] = {
                        'id': sync_id,
                        'target': target_path,
                        'unknown': unknown_path,
                        'onlylink': only_link,
                        'syncmod': path_syncmode
                    }
                else:
                    log.error("【Sync】%s 目录不存在！" % monpath)

        self.sync_dir_config = directories

    def get_sync_dirs(self):
        """
        返回所有的同步监控目录
        """
        if not self.sync_dir_config:
            return []
        return [os.path.normpath(key) for key in self.sync_dir_config.keys()]

    def _cleanup_moved_directory(self, folder, monitor):
        if not folder or not monitor:
            return
        root = canonical(monitor)
        current = os.path.normcase(os.path.abspath(folder))
        directories = self.sync_dir_config
        watched = {canonical(path) for path in directories}
        if root not in watched:
            return
        protected = {
            canonical(path) for item in directories.values()
            for path in (item.get("target"), item.get("unknown")) if path
        }

        def blocked(path):
            return (any(PathUtils.is_path_in_path(path, watch) for watch in watched)
                    or any(PathUtils.is_path_in_path(path, target) or PathUtils.is_path_in_path(target, path)
                           for target in protected)
                    or self.filetransfer.is_target_dir_path(path))

        while (current != root and PathUtils.is_path_in_path(root, current)
               and canonical(current) == current and not blocked(current)):
            try:
                with occupy(current):
                    if not _remove_metadata_directory(current, blocked):
                        break
                log.info("【Sync】已清理移动后的源目录：%s" % current)
            except (OSError, PathConflict, PyMongoError, RuntimeError):
                # 新文件到达、目录被占用或权限不足时保留目录。
                break
            current = os.path.dirname(current)

    def file_change_handler(self, text, event_path):
        """接收监听进程发来的文件事件。"""
        try:
            if not os.path.exists(event_path):
                return
            log.debug("【Sync】文件%s：%s" % (text, event_path))
            directories = self.sync_dir_config
            # 不是监控目录下的文件不处理
            is_monitor_file = False
            for tpath in directories.keys():
                if PathUtils.is_path_in_path(tpath, event_path):
                    is_monitor_file = True
                    break
            if not is_monitor_file:
                return
            # 目的目录的子文件不处理
            for tpath in directories.values():
                if not tpath:
                    continue
                if PathUtils.is_path_in_path(tpath.get('target'), event_path):
                    return
                if PathUtils.is_path_in_path(tpath.get('unknown'), event_path):
                    return
            # 媒体库目录及子目录不处理
            if self.filetransfer.is_target_dir_path(event_path):
                return
            # 回收站及隐藏的文件不处理
            if PathUtils.is_invalid_path(event_path):
                return
            # 上级目录
            from_dir = os.path.dirname(event_path)
            # 找到是哪个监控目录下的
            monitor_dir = event_path
            is_root_path = False
            for m_path in directories.keys():
                if PathUtils.is_path_in_path(m_path, event_path):
                    monitor_dir = m_path
                if os.path.normpath(m_path) == os.path.normpath(from_dir):
                    is_root_path = True

            # 查找目的目录
            target_dirs = directories.get(monitor_dir)
            if not target_dirs:
                return
            with lock:
                if event_path in self._synced_files:
                    return
                self._synced_files.add(event_path)
            target_path = target_dirs.get('target')
            unknown_path = target_dirs.get('unknown')
            onlylink = target_dirs.get('onlylink')
            sync_mode = target_dirs.get('syncmod')

            if not onlylink:
                name = os.path.basename(event_path)
                if not name or (name.lower() != "index.bdmv" and os.path.splitext(name)[-1].lower() not in RMT_MEDIAEXT):
                    return
                if not is_root_path:
                    with lock:
                        info = self._need_sync_paths.setdefault(from_dir, {
                            'target': target_path, 'unknown': unknown_path, 'syncmod': sync_mode,
                            'monitor': monitor_dir, 'files': []})
                        if event_path not in info['files']:
                            info['files'].append(event_path)
                    return

            # 根目录和纯链接事件立即调度，拥塞时由下一次定时扫描补领。
            with lock:
                self._immediate[event_path] = (monitor_dir, target_path, unknown_path, sync_mode, onlylink)
            if not runtime.running:
                self._flush_immediate()
            else:
                try:
                    runtime.dispatch("monitor", lambda resources: monitor_async(resources, self._flush_immediate))
                except BackgroundBusy:
                    pass
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            log.error("【Sync】发生错误：%s - %s" % (str(e), traceback.format_exc()))

    def _flush_immediate(self):
        with lock:
            paths = list(self._immediate)
        for path in paths:
            with lock:
                item = self._immediate.pop(path, None)
            if item is None:
                continue
            monitor, target, unknown, mode, onlylink = item
            try:
                if onlylink:
                    if self.dbhelper.is_sync_in_history(path, target):
                        continue
                    ret, msg = self.filetransfer.link_sync_file(src_path=monitor, in_file=path,
                        target_dir=target, sync_transfer_mode=mode)
                    if ret != 0:
                        log.warn("【Sync】%s 同步失败，错误码：%s" % (path, ret))
                    elif not msg:
                        if not self.dbhelper.insert_sync_history(path, monitor, target):
                            # 文件已写入，只补写历史，不能再次转移。
                            with lock:
                                self._history_pending.add((path, monitor, target))
                        if mode == RmtMode.MOVE:
                            self._cleanup_moved_directory(os.path.dirname(path), monitor)
                else:
                    ret, msg = self.filetransfer.transfer_media(in_from=SyncType.MON, in_path=path,
                        target_dir=target, unknown_dir=unknown, rmt_mode=mode)
                    if not ret:
                        log.warn("【Sync】%s 转移失败：%s" % (path, msg))
                    elif mode == RmtMode.MOVE:
                        self._cleanup_moved_directory(os.path.dirname(path), monitor)
            except Exception as error:
                ExceptionUtils.exception_traceback(error)

    def transfer_mon_files(self):
        """只持锁领取当前目录，转移期间的新事件留给下次调度。"""
        # 子进程异常退出时由下一轮调度恢复，显式停服后不再拉起。
        with self._service_lock:
            if self._watching and self.sync_dir_config and not (self._monitor and self._monitor.running()):
                try:
                    self.run_service()
                except Exception as error:
                    log.error("【Sync】恢复目录监听失败：%s" % error)
        with lock:
            pending = list(self._history_pending)
        for record in pending:
            if self.dbhelper.insert_sync_history(*record):
                with lock:
                    self._history_pending.discard(record)
        self._flush_immediate()
        with lock:
            paths = list(self._need_sync_paths)
        finished = set()
        for path in paths:
            with lock:
                info = self._need_sync_paths.pop(path, None)
            if not info:
                continue
            try:
                if PathUtils.is_invalid_path(path) or not os.path.exists(path):
                    continue
                bluray = PathUtils.get_bluray_dir(path)
                src = bluray or path
                if src in finished:
                    continue
                finished.add(src)
                root = any(os.path.normpath(m) == os.path.normpath(src) for m in self.sync_dir_config)
                ret, msg = self.filetransfer.transfer_media(in_from=SyncType.MON, in_path=src,
                    files=None if bluray else info['files'], target_dir=info['target'],
                    unknown_dir=info['unknown'], rmt_mode=info['syncmod'], root_path=root)
                if not ret:
                    log.warn("【Sync】%s 转移失败：%s" % (path, msg))
                elif info['syncmod'] == RmtMode.MOVE:
                    self._cleanup_moved_directory(src, info.get('monitor'))
            except Exception:
                # 保留失败批次，并合并转移期间新到的文件。
                with lock:
                    current = self._need_sync_paths.setdefault(path, info)
                    current['files'] = list(dict.fromkeys(info['files'] + current['files']))
                raise

    def run_service(self):
        with self._service_lock:
            self.stop_service()
            self._watching = True
            if self.sync_dir_config:
                self._monitor = DirectoryMonitor(
                    tuple(self.sync_dir_config), self._sync_sys == OsType.WINDOWS, self.file_change_handler
                )

    def stop_service(self):
        with self._service_lock:
            self._watching = False
            if self._monitor:
                self._monitor.stop()
                self._monitor = None

    def transfer_all_sync(self, sid=None):
        """
        全量转移Sync目录下的文件，WEB界面点击目录同步时获发
        """
        for monpath, target_dirs in self.sync_dir_config.items():
            if not monpath:
                continue
            if sid and sid != target_dirs.get('id'):
                continue
            target_path = target_dirs.get('target')
            unknown_path = target_dirs.get('unknown')
            onlylink = target_dirs.get('onlylink')
            sync_mode = target_dirs.get('syncmod')
            # 只做硬链接，不做识别重命名
            if onlylink:
                synced_paths = self.dbhelper.get_sync_history_set(target_path)
                pending_history = []
                for link_file in PathUtils.get_dir_files(monpath):
                    normalized_file = os.path.normpath(link_file)
                    if normalized_file in synced_paths:
                        continue
                    log.info("【Sync】开始同步 %s" % link_file)
                    ret, msg = self.filetransfer.link_sync_file(src_path=monpath,
                                                                in_file=link_file,
                                                                target_dir=target_path,
                                                                sync_transfer_mode=sync_mode)
                    if ret != 0:
                        log.warn("【Sync】%s 同步失败，错误码：%s" % (link_file, ret))
                    elif not msg:
                        synced_paths.add(normalized_file)
                        pending_history.append((link_file, monpath, target_path))
                        log.info("【Sync】%s 同步完成" % link_file)
                if pending_history:
                    self.dbhelper.insert_sync_history_many(pending_history)
                    if sync_mode == RmtMode.MOVE:
                        moved_dirs = {os.path.dirname(path) for path, _, _ in pending_history}
                        for folder in sorted(moved_dirs, key=lambda path: -path.count(os.path.sep)):
                            self._cleanup_moved_directory(folder, monpath)
            else:
                for path in PathUtils.get_dir_level1_medias(monpath, RMT_MEDIAEXT):
                    if PathUtils.is_invalid_path(path):
                        continue
                    ret, ret_msg = self.filetransfer.transfer_media(in_from=SyncType.MON,
                                                                    in_path=path,
                                                                    target_dir=target_path,
                                                                    unknown_dir=unknown_path,
                                                                    rmt_mode=sync_mode)
                    if not ret:
                        log.error("【Sync】%s 处理失败：%s" % (monpath, ret_msg))
                    elif sync_mode == RmtMode.MOVE:
                        folder = path if os.path.isdir(path) else os.path.dirname(path)
                        self._cleanup_moved_directory(folder, monpath)


def run_monitor():
    """
    启动监控
    """
    try:
        Sync().run_service()
    except Exception as err:
        ExceptionUtils.exception_traceback(err)
        log.error("启动目录同步服务失败：%s" % str(err))


def stop_monitor():
    """
    停止监控
    """
    try:
        Sync().stop_service()
    except Exception as err:
        ExceptionUtils.exception_traceback(err)
        log.error("停止目录同步服务失败：%s" % str(err))
