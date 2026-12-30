import datetime
import logging
import traceback
import re

from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from apscheduler.executors.pool import ThreadPoolExecutor
import log
from app.db.scheduler import PersistentBackgroundScheduler
from app.db.statistics import database_statistics_schedule
from app.helper import DbHelper
from app.helper.db_helper import DEFAULT_HISTORY_LIMITS, history_record_limit
from app.utils import ExceptionUtils
from app.utils.commons import singleton
from app.utils.storage_jobs import STORAGE_JOBS
from config import PT_TRANSFER_INTERVAL, METAINFO_SAVE_INTERVAL, \
    SYNC_TRANSFER_INTERVAL, RSS_CHECK_INTERVAL, \
    RSS_REFRESH_TMDB_INTERVAL, META_DELETE_UNKNOWN_INTERVAL, REFRESH_WALLPAPER_INTERVAL, Config


def _filter_hot_refresh_control_log(record):
    """过滤短间隔时间定时任务的执行开始和成功日志。"""
    return not (
        record.levelno == logging.INFO
        and isinstance(record.args, tuple)
        and record.args
        and getattr(record.args[0], "id", None) in ["recognition_hot_refresh_control", "recognition_hot_refresh",
                                                    "sync_transfer", "pttransfer", "metadata_save", "rss_search"]
        and (record.msg.startswith('Running job "') or record.msg.endswith(" executed successfully"))
    )


def subscription_cron(expression, timezone=None):
    """将 Linux 五字段数字表达式转换成调度器触发器。"""
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("订阅搜索 Cron 需要五项：分 时 日 月 星期")
    values = []
    for index, (field, low, high, label) in enumerate(zip(
            fields, (0, 0, 1, 1, 0), (59, 23, 31, 12, 7), "分时日月周")):
        numbers = set()
        for part in field.split(","):
            match = re.fullmatch(r"(?:[*]|([0-9]{1,2})(?:-([0-9]{1,2}))?)(?:/([0-9]{1,2}))?", part)
            error = f"订阅搜索 Cron 的{label}字段无效，请使用 {low}–{high} 范围内的数字、*、列表、范围或步长"
            if not match:
                raise ValueError(error)
            first, last, step = match.groups()
            start = int(first) if first else low
            end = int(last) if last else start if first else high
            if not low <= start <= end <= high or (first and not last and step):
                raise ValueError(error)
            stride = int(step or 1)
            if stride < 1:
                raise ValueError(error)
            numbers.update(range(start, end + 1, stride))
        if index == 4:
            # Linux 从周日开始，APScheduler 从周一开始。
            numbers = {(day - 1) % 7 for day in numbers}
        values.append("*" if field == "*" else ",".join(map(str, sorted(numbers))))
    minute, hour, day, month, weekday = values
    common = dict(minute=minute, hour=hour, month=month, timezone=timezone)
    # 日和星期均指定具体范围时，Linux 在任一字段匹配时执行。
    if not fields[2].startswith("*") and not fields[4].startswith("*"):
        return OrTrigger([CronTrigger(day=day, **common), CronTrigger(day_of_week=weekday, **common)])
    return CronTrigger(day=day, day_of_week=weekday, **common)


def _cleanup_options(config, default_retention=30, legacy_retention_key=None, default_max_records=200):
    """读取并检查历史清理周期、保留时间与记录上限。"""
    config = config or {}
    try:
        interval_hours = int(config.get('interval_hours', 24))
        retention_value = config.get('retention_value')
        if retention_value is None and legacy_retention_key:
            retention_value = config.get(legacy_retention_key)
        retention_value = int(retention_value if retention_value is not None else default_retention)
        max_records = history_record_limit(config.get('max_records', default_max_records))
    except (TypeError, ValueError):
        return None
    retention_unit = config.get('retention_unit', 'day')
    max_retention = 36500 if retention_unit == 'day' else 1200 if retention_unit == 'month' else 0
    if not 1 <= interval_hours <= 8760 or not 1 <= retention_value <= max_retention:
        return None
    return interval_hours, retention_value, retention_unit, max_records


def _retention_label(value, unit):
    return f"{value} {'天' if unit == 'day' else '个月'}"


@singleton
class Scheduler:
    SCHEDULER = None
    _pt = None
    _douban = None
    _media = None
    _recognition = None
    _history = None

    def __init__(self):
        self.init_config()

    def init_config(self):
        self._pt = Config().get_config('pt')
        self._media = Config().get_config('media')
        self._douban = Config().get_config('douban')
        self._recognition = Config().get_config('recognition')
        self._history = Config().get_config('history')

    def run_service(self):
        """
        读取配置，启动定时服务
        """
        # Scheduler 是单例；配置更新后重启时需重新读取，避免沿用旧的识别清理开关。
        self.init_config()
        from app.media.recognition.refresh_worker import start_refresh_service
        start_refresh_service()
        logging.getLogger("apscheduler.executors.default").addFilter(_filter_hot_refresh_control_log)
        self.SCHEDULER = PersistentBackgroundScheduler(namespace='main', timezone=Config().get_timezone(),
                                             executors={
                                                 'default': ThreadPoolExecutor(20)
                                             },
                                             job_defaults={
                                                 'max_instances': 1,
                                                 'coalesce': True,
                                                 'misfire_grace_time': 300
                                             })
        if not self.SCHEDULER:
            return
        self.SCHEDULER.start(paused=True)
        if self._pt:
            # 下载文件转移
            pt_monitor = self._pt.get('pt_monitor')
            if pt_monitor:
                self.SCHEDULER.add_interval_job('app.downloader:Downloader.transfer',
                                                id='pttransfer', seconds=PT_TRANSFER_INTERVAL)
                log.info("下载文件转移服务启动")

            # RSS订阅定时检索
            schedule = self._pt.get('search_rss_interval')
            if schedule:
                zone = self.SCHEDULER.timezone
                try:
                    if isinstance(schedule, str) and len(schedule.split()) > 1:
                        trigger = subscription_cron(schedule, zone)
                    else:
                        hours = round(float(schedule))
                        trigger = IntervalTrigger(hours=max(6, hours), timezone=zone) if hours else None
                except (ValueError, TypeError, OverflowError) as error:
                    log.error("订阅定时搜索周期配置错误：%s" % error)
                else:
                    if trigger:
                        self.SCHEDULER.add_persistent_job('app.subscribe:Subscribe.subscribe_search_all',
                                                          trigger, id='subscribe_search_all',
                                                          reschedule_on_change=True)
                        log.info("订阅定时搜索服务启动")

        # 豆瓣电影同步
        if self._douban:
            douban_interval = self._douban.get('interval')
            if douban_interval:
                if isinstance(douban_interval, str):
                    if douban_interval.isdigit():
                        douban_interval = int(douban_interval)
                    else:
                        try:
                            douban_interval = float(douban_interval)
                        except Exception as e:
                            log.info("豆瓣同步服务启动失败：%s" % str(e))
                            douban_interval = 0
                if douban_interval:
                    self.SCHEDULER.add_interval_job('app.doubansync:DoubanSync.sync',
                                                    id='douban', hours=douban_interval)
                    log.info("豆瓣同步服务启动")

        # 媒体库同步
        if self._media:
            mediasync_interval = self._media.get("mediasync_interval")
            if mediasync_interval:
                if isinstance(mediasync_interval, str):
                    if mediasync_interval.isdigit():
                        mediasync_interval = int(mediasync_interval)
                    else:
                        try:
                            mediasync_interval = round(float(mediasync_interval))
                        except Exception as e:
                            log.info("豆瓣同步服务启动失败：%s" % str(e))
                            mediasync_interval = 0
                if mediasync_interval:
                    self.SCHEDULER.add_interval_job('app.mediaserver:MediaServer.sync_mediaserver',
                                                    id='media_sync', hours=mediasync_interval)
                    log.info("媒体库同步服务启动")

        # 元数据定时保存
        self.SCHEDULER.add_interval_job('app.helper.meta_helper:MetaHelper.save_meta_data',
                                       id='metadata_save', seconds=METAINFO_SAVE_INTERVAL)

        # 定时把队列中的监控文件转移走
        self.SCHEDULER.add_interval_job('app.sync:Sync.transfer_mon_files',
                                       id='sync_transfer', seconds=SYNC_TRANSFER_INTERVAL)

        # RSS队列中检索
        self.SCHEDULER.add_interval_job('app.subscribe:Subscribe.subscribe_search',
                                       id='rss_search', seconds=RSS_CHECK_INTERVAL)

        # 豆瓣RSS转TMDB，定时更新TMDB数据
        self.SCHEDULER.add_interval_job('app.subscribe:Subscribe.refresh_rss_metainfo',
                                       id='rss_refresh_metainfo', hours=RSS_REFRESH_TMDB_INTERVAL)

        # 定时清除未识别的缓存
        self.SCHEDULER.add_interval_job('app.helper.meta_helper:MetaHelper.delete_unknown_meta',
                                       id='unknown_metadata_cleanup', hours=META_DELETE_UNKNOWN_INTERVAL)

        # 定时刷新壁纸
        self.SCHEDULER.add_interval_job('web.backend.wallpaper:get_login_wallpaper', id='wallpaper_refresh',
                                       hours=REFRESH_WALLPAPER_INTERVAL,
                                       next_run_time=datetime.datetime.now())

        # 定时 WAL checkpoint，防止 WAL 文件过度膨胀
        self.SCHEDULER.add_interval_job('app.db.main_db:MainDb.wal_checkpoint', id='wal_checkpoint', hours=6)

        self._schedule_database_statistics()
        from app.media.recognition.refresh_worker import sync_schedule
        sync_schedule(self.SCHEDULER)

        # 定时清理超过保留期限的媒体识别记录。
        record_cleanup = (((self._recognition or {}).get('records') or {}).get('cleanup') or {})
        if record_cleanup.get('enabled'):
            cleanup_options = _cleanup_options(
                record_cleanup, default_retention=30, legacy_retention_key='retention_days')
            if cleanup_options:
                interval_hours, retention_value, retention_unit, max_records = cleanup_options
                self.SCHEDULER.add_interval_job(
                    'app.scheduler:Scheduler.cleanup_expired_recognition_records', hours=interval_hours,
                    id='recognition_record_cleanup',
                    next_run_time=datetime.datetime.now())
                log.info("媒体识别记录过期清理服务启动，每 %s 小时执行，保留 %s，记录上限 %s 条" % (
                    interval_hours, _retention_label(retention_value, retention_unit), max_records))

        history_config = (self._history or {}).get('cleanup') or {}
        history_jobs = (
            ('transfer_history', 'transfer_history_cleanup',
             self.cleanup_expired_transfer_history, '转移历史'),
            ('subscription_history', 'subscription_history_cleanup',
             self.cleanup_expired_subscription_history, '订阅历史'),
            ('download_history', 'download_history_cleanup',
             self.cleanup_expired_download_history, '最近下载'),
        )
        for config_key, job_id, cleanup_func, label in history_jobs:
            cleanup_config = history_config.get(config_key) or {}
            if not cleanup_config.get('enabled'):
                continue
            cleanup_options = _cleanup_options(cleanup_config, default_max_records=DEFAULT_HISTORY_LIMITS[config_key])
            if not cleanup_options:
                log.error("%s过期清理配置无效，任务未启动" % label)
                continue
            interval_hours, retention_value, retention_unit, max_records = cleanup_options
            self.SCHEDULER.add_interval_job(
                f'app.scheduler:Scheduler.{cleanup_func.__name__}', hours=interval_hours,
                id=job_id,
                next_run_time=datetime.datetime.now())
            log.info("%s过期清理服务启动，每 %s 小时执行，保留 %s，记录上限 %s 条" % (
                label, interval_hours, _retention_label(retention_value, retention_unit), max_records))

        self.SCHEDULER.reconcile_jobs()
        self.SCHEDULER.print_jobs()
        self.SCHEDULER.resume()

    def stop_service(self):
        """
        停止定时服务
        """
        try:
            from app.media.recognition.refresh_worker import stop_refresh_service
            stop_refresh_service()
            if self.SCHEDULER:
                self.SCHEDULER.shutdown()
                self.SCHEDULER = None
        except Exception as e:
            ExceptionUtils.exception_traceback(e)

    def _schedule_database_statistics(self):
        """重载后沿用最近统计时间，避免配置保存频繁触发全表统计。"""
        scheduler_config = Config().get_config('scheduler') or {}
        try:
            options = database_statistics_schedule(scheduler_config.get('database_statistics'))
        except ValueError as error:
            log.error("数据库精确统计定时任务未启动：%s" % error)
            return
        if not options['enabled']:
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        next_run = now
        latest = STORAGE_JOBS.latest('database_statistics')
        if latest and latest.get('created_at'):
            last_started = datetime.datetime.fromtimestamp(float(latest['created_at']), datetime.timezone.utc)
            next_run = max(now, last_started + datetime.timedelta(hours=options['interval_hours']))
        self.SCHEDULER.add_interval_job(
            'app.scheduler:Scheduler.refresh_database_statistics', hours=options['interval_hours'],
            id='database_statistics', next_run_time=next_run)
        log.info("数据库精确统计定时任务启动，每 %s %s执行" % (
            options['interval_value'], '小时' if options['interval_unit'] == 'hour' else '天'))

    @staticmethod
    def refresh_database_statistics():
        """立即提交统计，手动执行不受定时开关和 12 小时间隔限制。

        间隔限制仅在注册定时任务时使用；正在执行的统计仍由后台入口复用。
        """
        from app.db.maintenance import start_database_statistics_refresh

        result = start_database_statistics_refresh({'idempotency_key': 'scheduled-database-statistics'})
        if result.get('code') != 0:
            log.warn("【数据库统计】精确统计未启动：%s" % result.get('msg', '未知原因'))
        else:
            log.info("【数据库统计】精确统计任务已提交：%s" % result.get('job_id'))
        return result

    @staticmethod
    def cleanup_expired_recognition_records():
        """按当前保留期限和条数上限清理识别记录及其解析器明细。"""
        recognition = Config().get_config('recognition') or {}
        cleanup = ((recognition.get('records') or {}).get('cleanup') or {})
        options = _cleanup_options(cleanup, default_retention=30,
                                   legacy_retention_key='retention_days')
        if not options:
            log.error("媒体识别记录过期清理配置无效")
            return 0
        _, retention_value, retention_unit, max_records = options
        deleted_count = DbHelper().delete_expired_recognition_records(
            retention_unit=retention_unit, retention_value=retention_value, max_records=max_records)
        if deleted_count is False:
            raise RuntimeError("媒体识别记录清理失败，请查看数据库错误日志")
        return deleted_count

    @staticmethod
    def _cleanup_expired_history(config_key, delete_method, label):
        history = Config().get_config('history') or {}
        cleanup = ((history.get('cleanup') or {}).get(config_key) or {})
        options = _cleanup_options(cleanup, default_max_records=DEFAULT_HISTORY_LIMITS[config_key])
        if not options:
            log.error("%s过期清理配置无效" % label)
            return 0
        _, retention_value, retention_unit, max_records = options
        deleted_count = delete_method(retention_value, retention_unit=retention_unit, max_records=max_records)
        if deleted_count is False:
            raise RuntimeError("%s过期清理失败，请查看数据库错误日志" % label)
        return deleted_count

    def cleanup_expired_transfer_history(self):
        return self._cleanup_expired_history(
            'transfer_history', DbHelper().delete_expired_transfer_history, '转移历史')

    def cleanup_expired_subscription_history(self):
        return self._cleanup_expired_history(
            'subscription_history', DbHelper().delete_expired_subscription_history, '订阅历史')

    def cleanup_expired_download_history(self):
        return self._cleanup_expired_history(
            'download_history', DbHelper().delete_expired_download_history, '最近下载')


def run_scheduler():
    """
    启动定时服务
    """
    try:
        Scheduler().run_service()
    except Exception as err:
        log.error("启动定时服务失败：%s - %s" % (str(err), traceback.format_exc()))


def stop_scheduler():
    """
    停止定时服务
    """
    try:
        Scheduler().stop_service()
    except Exception as err:
        log.debug("停止定时服务失败：%s" % str(err))


def restart_scheduler():
    """
    重启定时服务
    """
    stop_scheduler()
    run_scheduler()
