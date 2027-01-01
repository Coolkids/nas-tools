"""验证订阅识别的排队、引擎隔离和失败去重。"""
from datetime import datetime
from unittest.mock import Mock

import pytest


def test_queue_budget():
    from app.media.recognition.runtime import RecognitionRuntime, indexer_foreground
    from app.media.recognition.budget import RecognitionBudget, BudgetExceeded
    runtime = RecognitionRuntime(foreground_limit=1)
    budget = RecognitionBudget(30000)
    deadline = budget.total_deadline_ns
    metrics = {}
    with runtime.foreground():
        with pytest.raises(BudgetExceeded, match="queue_deadline_exceeded"):
            with indexer_foreground(runtime, budget, {"queue_ms": 10}, metrics):
                pytest.fail("占满时不应获得名额")
    assert metrics["active"] == 1 and metrics["wait_ms"] >= 9
    assert budget.total_deadline_ns > deadline
    with indexer_foreground(runtime, budget, {}, metrics):
        assert metrics["waiting"] == 0 and budget.remaining_seconds() > 29


@pytest.mark.parametrize("failure", ["timeout", "submit", "worker"])
def test_remote_failure_keeps_local(failure, monkeypatch):
    from app.media.recognition.runtime import RecognitionRuntime, WorkResult
    from app.media.recognition.budget import RecognitionBudget
    from app.media.recognition.parser_manager import ParserManager
    from app.media.recognition.configuration import recognition_v3_defaults
    from app.media.recognition.preprocessor import preprocess_with_details
    settings = recognition_v3_defaults()
    settings["recognition"]["providers"]["anitopy_ml"]["enabled"] = True
    runtime = RecognitionRuntime(parser_workers=1)
    remote = Mock()
    if failure == "submit":
        remote.side_effect = RuntimeError()
    elif failure == "worker":
        remote.return_value.result.side_effect = RuntimeError()
    else:
        remote.return_value.result.return_value = WorkResult("ml", "timeout", reason="anitopy_ml_deadline_exceeded")
    monkeypatch.setattr(runtime.pools["parser"], "submit", remote)
    prepared, _, _ = preprocess_with_details("[Group] Sample Show - 02 [1080p]")
    budget = RecognitionBudget(30000)
    try:
        batch = ParserManager(settings, runtime=runtime, budget=budget).run(prepared, cache=False)
        assert batch.results[0].status == "success", batch.results
        assert batch.results[0].title
        assert batch.results[1].status == ("timeout" if failure == "timeout" else "error")
        assert 0 < remote.call_args.args[0].payload["options"]["timeout"] <= 15
        budget.check()
    finally:
        runtime.shutdown()


def test_no_duplicate(monkeypatch):
    from app.indexer.client import _base
    client = Mock(_reverse_title_sites=[])
    client.filter.check_torrent_filter.return_value = True, 0, ""
    client.media.get_cache_info.return_value = {}
    client.media.get_media_info.return_value = None
    monkeypatch.setattr(_base, "MetaInfo", Mock(return_value=Mock(imdb_id=None)))
    record = Mock()
    monkeypatch.setattr(_base, "record_deferred_parse_result", record)
    results = _base._IIndexClient.filter_search_results(client, [{"title": "Sample Show"}], 1,
        Mock(id="site"), {}, Mock(tmdb_id=1), datetime.now())
    assert results == []
    client.media.get_media_info.assert_called_once()
    record.assert_not_called()


def test_title_conflict_does_not_merge(monkeypatch):
    from app.media.meta import metainfo
    recorder = Mock(context={})
    monkeypatch.setattr(metainfo, "current_recorder", lambda: recorder)
    local = Mock(alternative_names=[], year=None)
    local.get_name.return_value = "Sample Show"
    remote = Mock(alternative_names=[], year=2025)
    remote.get_name.return_value = "Other Show"
    rejected = set()
    selected, provider = metainfo._merge_parse_results(
        [("anitopy", local), ("anitopy_ml", remote)], rejected_titles=rejected)
    assert selected is local and provider == "anitopy"
    assert selected.year is None and rejected == {"anitopy_ml"}
    assert "decision_reason" not in recorder.context


def test_queue_wait_excluded_from_execution():
    from contextlib import contextmanager
    from app.media.recognition.runtime import indexer_foreground
    from app.media.recognition.budget import RecognitionBudget
    clock = Mock(return_value=0)
    budget = RecognitionBudget(30000, clock_ns=clock)
    metrics = {}

    @contextmanager
    def wait(**kwargs):
        clock.return_value = 29_000_000_000
        yield

    with indexer_foreground(Mock(foreground=wait), budget, {}, metrics):
        assert metrics["wait_ms"] == 29000
        assert budget.remaining_seconds() == 30
        clock.return_value += 2_000_000_000
        assert budget.remaining_seconds() == 28
