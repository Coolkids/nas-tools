import asyncio
from contextlib import asynccontextmanager
import os
import multiprocessing
import signal
import sys
import time
import threading
import warnings

# PyInstaller 子进程（例如 multiprocessing 资源跟踪器）必须先处理冻结启动参数，
# 否则会重新执行完整应用入口并递归创建子进程。
if getattr(sys, 'frozen', False):
    multiprocessing.freeze_support()

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
warnings.filterwarnings('ignore')

# Windows 打包版使用可执行文件旁的配置目录；托盘界面已移除。
is_windows_exe = getattr(sys, 'frozen', False) and os.name == "nt"
if is_windows_exe:
    config_dir = os.path.join(os.path.dirname(sys.executable), "config").replace("\\", "/")
    os.environ["NASTOOL_CONFIG"] = os.path.join(config_dir, "config.yaml")
    os.environ["NASTOOL_LOG"] = os.path.join(config_dir, "logs")
    os.makedirs(config_dir, exist_ok=True)

if multiprocessing.current_process().name == "MainProcess":
    from config import Config
    import log
    from app.utils import SystemUtils, ConfigLoadCache, Torrent
    from app.utils.commons import INSTANCES
    from app.db import init_db
    from app.helper import DisplayHelper, ChromeHelper
    from app.rsschecker import RssChecker
    from app.runtime.lifecycle import runtime as async_runtime
    from app.scheduler import run_scheduler, restart_scheduler
    from app.sync import run_monitor, stop_monitor
    from app.torrentremover import TorrentRemover
    from app.speedlimiter import SpeedLimiter
    from check_config import update_config, check_config
    from version import APP_VERSION


_asgi_stop = threading.Event()
_restart_requested = threading.Event()
_auxiliary_schedulers = []


def signal_handler(num, stack):
    """
    信号处理
    """
    log.warn('捕捉到退出信号：%s，开始退出...' % num)
    _asgi_stop.set()


def shutdown_services():
    from app.scheduler import stop_scheduler
    from app.media.recognition.refresh_worker import stop_refresh_service
    from app.media.recognition.tasks import shutdown_task_services
    if async_runtime.running:
        stop_monitor()
        stop_scheduler()
        RssChecker().stop_scheduler()
        while _auxiliary_schedulers:
            _auxiliary_schedulers.pop().stop_scheduler()
    stop_refresh_service()
    shutdown_task_services()
    if SystemUtils.is_docker():
        # 停止虚拟显示
        DisplayHelper().quit()


def get_run_config():
    """
    获取运行配置
    """
    _web_host = "::"
    _web_port = 3000
    _ssl_cert = None
    _ssl_key = None
    _debug = False

    app_conf = Config().get_config('app')
    if app_conf:
        if app_conf.get("web_host"):
            _web_host = app_conf.get("web_host").replace('[', '').replace(']', '')
        _web_port = int(app_conf.get('web_port')) if str(app_conf.get('web_port', '')).isdigit() else 3000
        _ssl_cert = app_conf.get('ssl_cert')
        _ssl_key = app_conf.get('ssl_key')
        _debug = True if app_conf.get("debug") else False

    app_arg = dict(host=_web_host, port=_web_port, debug=_debug)
    if _ssl_cert:
        app_arg['ssl_context'] = (_ssl_cert, _ssl_key)
    return app_arg


# 退出事件
if multiprocessing.current_process().name == "MainProcess":
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)


def init_system():
    # 配置
    log.console('NAStool 当前版本号：%s' % APP_VERSION)
    init_db()
    update_config()
    check_config()
    # 清理上次运行遗留在配置 temp 目录中的种子文件
    Torrent().clean_temp_torrent_files()
    # 数据库结构就绪后回放未完成的全量识别记录暂存。
    try:
        from app.media.recognition.records import replay_recognition_spool
        replay_recognition_spool()
        from app.media.recognition.admission import recover_gate
        from app.media.recognition.tasks import recover_tasks
        recover_gate()
        recover_tasks()
    except Exception as e:
        log.error(f"恢复识别记录暂存失败：{e}")
    from app.utils.cache_backend import STORE
    STORE.initialize()
    # 恢复异常中断的搜索任务
    try:
        from web.backend.search_task import SearchTaskPool
        SearchTaskPool.recover_crashed_tasks()
    except Exception as e:
        log.error(f"恢复搜索任务失败：{e}")
    from app.media.recognition.runtime import get_runtime
    runtime = get_runtime()
    for name in ("parser", "tmdb"):
        runtime.pools[name].prewarm()


def start_service():
    log.console("开始启动服务...")
    from app.media.recognition.tasks import get_task_service
    get_task_service()
    # 启动虚拟显示
    DisplayHelper()
    # 启动定时服务
    run_scheduler()
    # 启动监控服务
    run_monitor()
    # 启动自定义订阅服务
    RssChecker()
    # 启动自动删种服务
    _auxiliary_schedulers.append(TorrentRemover())
    # 启动播放限速服务
    _auxiliary_schedulers.append(SpeedLimiter())
    # 初始化浏览器
    if not is_windows_exe:
        ChromeHelper().init_driver()


def monitor_config():
    class _ConfigHandler(FileSystemEventHandler):
        """
        配置文件变化响应
        """

        def __init__(self):
            FileSystemEventHandler.__init__(self)

        @staticmethod
        def _reload_config(path):
            if os.path.basename(path) != "config.yaml":
                return
            # 10秒内只能加载一次；原子替换会产生 moved/created 等不同事件。
            if ConfigLoadCache.get(path):
                return
            ConfigLoadCache.set(path, True)
            log.console("进程 %s 检测到配置文件已修改，正在重新加载..." % os.getpid())
            time.sleep(1)
            Config().init_config()
            for instance in INSTANCES.values():
                if hasattr(instance, "init_config"):
                    instance.init_config()
            restart_scheduler()

        def on_modified(self, event):
            if not event.is_directory:
                self._reload_config(event.src_path)

        def on_created(self, event):
            if not event.is_directory:
                self._reload_config(event.src_path)

        def on_moved(self, event):
            if not event.is_directory:
                self._reload_config(event.dest_path)

    # 配置文件监听
    _observer = Observer(timeout=10)
    _observer.schedule(_ConfigHandler(), path=Config().get_config_path(), recursive=False)
    _observer.daemon = True
    _observer.start()
    return _observer


def initialize_services():
    from app.transfer_tasks import recover_startup
    init_system()
    recover_startup()
    start_service()
    return monitor_config()


@asynccontextmanager
async def lifespan(app):
    # Uvicorn 将启动异常转为退出码，保留原始异常供主进程报告。
    app.state.startup_error = None
    started = False
    try:
        async with application_lifespan(app):
            started = True
            yield
    except Exception as error:
        if not started:
            app.state.startup_error = error
        raise


@asynccontextmanager
async def application_lifespan(app):
    import hmac
    from app.mcp.server import lifespan as mcp_lifespan
    from app.subscribe import recover_subscription_searches
    async with async_runtime.lifespan() as resources:
        app.state.resources = resources
        app.state.streams = set()
        # 恢复或更换业务库后，旧登录会话不能继续使用。
        app.state.secret_key = hmac.digest(app.state.signing_key.encode(), resources.storage.instance.encode(),
                                           "sha256").hex()
        observer = None
        try:
            await recover_subscription_searches(resources)
            observer = await asyncio.to_thread(initialize_services)
            async with mcp_lifespan():
                yield
        finally:
            if observer:
                observer.stop()
                await asyncio.to_thread(observer.join)
            await asyncio.to_thread(shutdown_services)


if __name__ == '__main__':
    from web.main import create_app
    from web.asgi import serve
    from app.db.maintenance import set_restart_callback

    options = get_run_config()
    app = create_app(lifespan, debug=options.pop("debug"))

    def request_restart():
        _restart_requested.set()
        _asgi_stop.set()

    set_restart_callback(request_restart)
    try:
        asyncio.run(serve(app, options, _asgi_stop))
    finally:
        from app.media.recognition.runtime import shutdown_runtime
        shutdown_runtime()
    if _restart_requested.is_set():
        args = sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv
        os.execv(sys.executable, [sys.executable, *args])
