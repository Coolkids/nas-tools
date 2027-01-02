"""验证维护任务的 Linux Cron 语义、持久化与周期兼容性。"""
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.cron import linux_cron


@pytest.mark.parametrize("expression, expected", [
    ("*/15 8-9 * JAN MON-FRI", "2027-01-01 08:15"),
    ("0 3 * * 0", "2027-01-03 03:00"),
    ("0 3 * * 7", "2027-01-03 03:00"),
    ("0 3 10 * 1", "2027-01-04 03:00"),
    ("0 3 2 * 1", "2027-01-02 03:00"),
])
def test_linux_cron(expression, expected):
    start = datetime(2027, 1, 1, 8, 1, tzinfo=timezone.utc)
    trigger = linux_cron(expression, timezone.utc)
    assert trigger.get_next_fire_time(None, start).strftime("%Y-%m-%d %H:%M") == expected


@pytest.mark.parametrize("cron", ["60 3 * * *", "0 3 * * 8", "*/0 * * * *", "0 3 * *", "0 0 0 * * *"])
def test_invalid_cron(cron):
    from app.db.statistics import database_statistics_schedule
    from app.media.recognition.configuration import recognition_v3_defaults, validate_recognition_v3

    with pytest.raises(ValueError, match="Cron"):
        database_statistics_schedule({"cron": cron})
    config = recognition_v3_defaults()
    config["recognition"]["records"]["cleanup"]["cron"] = cron
    with pytest.raises(ValueError, match="Cron"):
        validate_recognition_v3(config)


def test_maintenance_schedules(monkeypatch):
    from app import scheduler
    from app.utils import commons
    from app.db import scheduler as jobs
    from app.media.recognition import refresh_worker

    # 使用真实的暂停调度器，隔离数据库和后台工作线程。
    monkeypatch.setattr(commons, "INSTANCES", {})
    saved = {}
    monkeypatch.setattr(jobs, "_call", lambda operation: saved.copy())
    monkeypatch.setattr(jobs.PersistentBackgroundScheduler, "resume", lambda self: None)
    monkeypatch.setattr(refresh_worker, "start_refresh_service", lambda: None)
    monkeypatch.setattr(refresh_worker, "sync_schedule", lambda instance: None)
    monkeypatch.setattr(scheduler, "latest_maintenance_job", lambda key: None)
    history = ("transfer_history", "subscription_history", "download_history")
    ids = ["recognition_record_cleanup", "database_statistics", *(f"{key}_cleanup" for key in history)]
    policy = {"enabled": True, "interval_hours": 17}
    statistics = {"interval_value": 2, "interval_unit": "day"}
    config = {"recognition": {"records": {"cleanup": policy}},
              "history": {"cleanup": {key: policy for key in history}},
              "scheduler": {"database_statistics": statistics}, "douban": {"interval": 2}}
    settings = Mock()
    settings.get_config.side_effect = config.get
    settings.get_timezone.return_value = "Asia/Shanghai"
    monkeypatch.setattr(scheduler, "Config", lambda: settings)
    service = scheduler.Scheduler()
    monkeypatch.setattr(service, "SCHEDULER", None)
    for cron in ("", "17 4 * * *", "22 5 * * *", ""):
        policy["cron"] = statistics["cron"] = cron
        service.run_service()
        instance = service.SCHEDULER
        try:
            assert instance.get_job("douban") is None
            for key in ids:
                job = instance.get_job(key)
                if cron:
                    assert isinstance(job.trigger, CronTrigger)
                    assert (job.next_run_time.minute, job.next_run_time.hour) == tuple(map(int, cron.split()[:2]))
                else:
                    assert isinstance(job.trigger, IntervalTrigger)
                    assert job.trigger.interval.total_seconds() == (48 if key == "database_statistics" else 17) * 3600
                saved[key] = {"trigger": str(job.trigger), "timezone": str(instance.timezone),
                              "next_run_time": job.next_run_time.timestamp()}
        finally:
            instance.shutdown()


@pytest.mark.parametrize("path", [
    "scheduler.database_statistics", "recognition.records.cleanup", "history.cleanup.transfer_history",
    "history.cleanup.subscription_history", "history.cleanup.download_history",
])
def test_schedule_settings(monkeypatch, path):
    from web import action

    settings = Mock()
    settings.get_config.return_value = {}
    monkeypatch.setattr(action, "Config", lambda: settings)
    restart = Mock()
    monkeypatch.setattr(action, "restart_scheduler", restart)
    update = object.__new__(action.WebAction)._WebAction__update_config
    key = f"{path}.cron"
    assert update({key: "60 * * * *"})["code"] != 0
    settings.save_config.assert_not_called()
    restart.assert_not_called()
    for value in ("0 3 * * MON-FRI", ""):
        assert update({key: value})["code"] == 0
        saved = settings.save_config.call_args.args[0]
        for part in key.split("."):
            saved = saved[part]
        assert saved == value
    assert restart.call_count == 2
