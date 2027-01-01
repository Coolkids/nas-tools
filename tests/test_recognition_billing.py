"""验证北京时间和人民币七位小数计费。"""
import pytest

from app.media.recognition.billing import charge, period_at, totals


@pytest.mark.parametrize("clock,expected", [
    ("08:59", "idle"), ("09:00", "peak"), ("11:59", "peak"), ("12:00", "idle"),
    ("13:59", "idle"), ("14:00", "peak"), ("17:59", "peak"), ("18:00", "idle"),
])
def test_peak_boundaries(clock, expected):
    assert period_at(f"2026-12-28T{clock}:00+08:00") == expected


def test_calendar():
    assert period_at("2026-12-28T01:00:00+00:00") == "peak"
    assert period_at("2026-12-26T01:00:00+00:00") == "idle"
    assert period_at("2026-10-01T01:00:00+00:00") == "idle"


def test_cache_and_output():
    usage = dict(prompt_tokens=1024, completion_tokens=262, reasoning_tokens=100,
                 prompt_cache_hit_tokens=640, prompt_cache_miss_tokens=384)
    charge(usage, "2026-12-28T09:00:00+08:00",
           dict(peak_hit="0.5", peak_miss="2", peak_output="8"))
    assert usage["cost"] == "0.0031840"
    assert totals([usage] * 1000)["cost"] == "3.1840000"


@pytest.mark.parametrize("price,expected", [("0.0500000", "0.0000001"), ("0.0499999", "0.0000000"), (None, None)])
def test_idle_rounding(price, expected):
    usage = dict(prompt_tokens=0, completion_tokens=1, prompt_cache_hit_tokens=None,
                 prompt_cache_miss_tokens=None)
    charge(usage, "2026-12-28T20:00:00+08:00", dict(idle_output=price))
    assert usage.get("cost") == expected


def test_daily_summary(tmp_path, monkeypatch):
    import json
    from unittest.mock import Mock

    config = tmp_path / "config.yaml"
    config.write_text("app: {}\npt: {}\nmedia: {}\n")
    monkeypatch.setenv("NASTOOL_CONFIG", str(config))
    from app.media.recognition.query_service import UsageRow, usage_summary

    session = Mock()
    rows = []
    for i, hour in enumerate(("01", "04", "05")):
        timestamp = f"2026-12-28T{hour}:00:00+00:00"
        data = dict(api_calls=1, usage_complete=True, prompt_tokens=0, completion_tokens=1,
                    prompt_cache_hit_tokens=None, prompt_cache_miss_tokens=None)
        if i < 2:
            charge(data, timestamp, dict(peak_output="0.2", idle_output="0.1"))
        rows.append(dict(_id=str(i), recorded_at=timestamp, usage_data=json.dumps(data)))
    session.documents.side_effect = [rows, []]
    summary, trend, _ = usage_summary(session, {}, dict(
        date_from="2026-12-28T00:00:00+08:00", date_to="2026-12-29T00:00:00+08:00"))
    assert summary["api_calls"] == 3
    assert summary["unpriced"] == 1
    assert summary["cost"] == "0.0000003"
    assert trend[0]["label"] == "2026-12-28 09:00"
    assert trend[0]["peak"] == "0.0000002"
    assert trend[1]["idle"] == "0.0000001"
    assert trend[2]["cost"] is None
    assert session.documents.call_args.args == (UsageRow, {"_id": {"$gt": "2"}})
