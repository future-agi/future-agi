"""Unit tests verifying run_entry dispatches continuous eval result webhooks."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.models.observation_span import EvalEntryStatus
from tracer.services.eval_tasks import run_entry as run_entry_module


def _build_entry_fakes(*, error=False):
    fresh = SimpleNamespace(
        id="entry-1",
        status=EvalEntryStatus.RUNNING,
        updated_at="t0",
        custom_eval_config_id="cfg-1",
        eval_task_id="task-1",
        error=error,
        skipped_reason=None,
        refresh_from_db=MagicMock(),
    )
    entries = MagicMock()
    entries.using.return_value.filter.return_value.first.return_value = fresh
    entries.filter.return_value.update.return_value = 1

    config = SimpleNamespace(id="cfg-1", project_id="proj-1", name="Helpfulness")
    configs = MagicMock()
    configs.using.return_value.select_related.return_value.get.return_value = config

    task = SimpleNamespace(
        id="task-1",
        project=SimpleNamespace(id="proj-1"),
        webhook_url="https://example.com/eval-hook",
        webhook_condition={"eval_config_id": "cfg-1", "operator": "fail"},
    )
    tasks = MagicMock()
    tasks.select_related.return_value.get.return_value = task
    return fresh, config, task, entries, configs, tasks


@pytest.mark.unit
class TestRunEntryEvalTaskWebhookWiring:
    def test_calls_notify_eval_task_result_on_completed_entry(self, monkeypatch):
        fresh, config, task, entries, configs, tasks = _build_entry_fakes(error=False)
        observed = {}

        def fake_notify(called_task, called_entry, called_config):
            observed["task"] = called_task
            observed["entry"] = called_entry
            observed["status"] = called_entry.status
            observed["config"] = called_config

        monkeypatch.setattr(
            run_entry_module, "EvalLogger", SimpleNamespace(objects=entries)
        )
        monkeypatch.setattr(
            run_entry_module, "CustomEvalConfig", SimpleNamespace(objects=configs)
        )
        monkeypatch.setattr(
            run_entry_module, "EvalTask", SimpleNamespace(objects=tasks)
        )
        monkeypatch.setattr(
            run_entry_module, "resolved_config_hash", lambda _c: "cfg-hash"
        )
        monkeypatch.setattr(run_entry_module, "_usage_refusal", lambda _c, _p: None)
        monkeypatch.setattr(
            run_entry_module, "_run_for_target", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(run_entry_module, "mark_terminal", lambda *_a, **_kw: True)
        monkeypatch.setattr(run_entry_module, "notify_eval_task_result", fake_notify)
        monkeypatch.setattr(
            run_entry_module, "_reseed_eval_clustering", lambda *_a, **_kw: None
        )

        with patch("tracer.services.eval_tasks.gates.spend_gate", return_value=None):
            result = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

        assert result == EvalEntryStatus.COMPLETED
        assert observed["task"] is task
        assert observed["entry"] is fresh
        assert observed["status"] == EvalEntryStatus.COMPLETED
        assert observed["config"] is config

    def test_skips_notify_eval_task_result_when_entry_errored(self, monkeypatch):
        _fresh, _config, _task, entries, configs, tasks = _build_entry_fakes(error=True)
        notify_mock = MagicMock()

        monkeypatch.setattr(
            run_entry_module, "EvalLogger", SimpleNamespace(objects=entries)
        )
        monkeypatch.setattr(
            run_entry_module, "CustomEvalConfig", SimpleNamespace(objects=configs)
        )
        monkeypatch.setattr(
            run_entry_module, "EvalTask", SimpleNamespace(objects=tasks)
        )
        monkeypatch.setattr(
            run_entry_module, "resolved_config_hash", lambda _c: "cfg-hash"
        )
        monkeypatch.setattr(run_entry_module, "_usage_refusal", lambda _c, _p: None)
        monkeypatch.setattr(
            run_entry_module, "_run_for_target", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(run_entry_module, "mark_terminal", lambda *_a, **_kw: True)
        monkeypatch.setattr(run_entry_module, "notify_eval_task_result", notify_mock)
        monkeypatch.setattr(
            run_entry_module, "_reseed_eval_clustering", lambda *_a, **_kw: None
        )

        with patch("tracer.services.eval_tasks.gates.spend_gate", return_value=None):
            result = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

        assert result == EvalEntryStatus.ERRORED
        notify_mock.assert_not_called()

    def test_skips_notify_eval_task_result_when_reclaimed(self, monkeypatch):
        _fresh, _config, _task, entries, configs, tasks = _build_entry_fakes(
            error=False
        )
        notify_mock = MagicMock()

        monkeypatch.setattr(
            run_entry_module, "EvalLogger", SimpleNamespace(objects=entries)
        )
        monkeypatch.setattr(
            run_entry_module, "CustomEvalConfig", SimpleNamespace(objects=configs)
        )
        monkeypatch.setattr(
            run_entry_module, "EvalTask", SimpleNamespace(objects=tasks)
        )
        monkeypatch.setattr(
            run_entry_module, "resolved_config_hash", lambda _c: "cfg-hash"
        )
        monkeypatch.setattr(run_entry_module, "_usage_refusal", lambda _c, _p: None)
        monkeypatch.setattr(
            run_entry_module, "_run_for_target", lambda *_a, **_kw: None
        )
        monkeypatch.setattr(run_entry_module, "mark_terminal", lambda *_a, **_kw: False)
        monkeypatch.setattr(run_entry_module, "notify_eval_task_result", notify_mock)

        with patch("tracer.services.eval_tasks.gates.spend_gate", return_value=None):
            result = run_entry_module.run_entry(SimpleNamespace(id="entry-1"))

        assert result == run_entry_module.RECLAIMED
        notify_mock.assert_not_called()
