from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.models import CallExecution
from simulate.services import alk_simulate_ingestion, hosted_harness_ingestion

_UNPINNED_JOB = SimpleNamespace(suite_version_id=None, environment_version_id=None)
_ATTEMPT_ONE = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
_ATTEMPT_TWO = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)


class _Rows(list):
    def order_by(self, *_):
        return _Rows(sorted(self, key=lambda row: row.created_at))

    def last(self):
        return self[-1] if self else None


def _trace(label, created_at):
    return SimpleNamespace(
        id=label,
        kind="tool_trace",
        sha256=label,
        object_key=f"traces/{label}.json",
        content_type="application/json",
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.fixture
def trace_store(monkeypatch):
    traces = []

    def fake_filter(**kwargs):
        if kwargs.get("kind") != "tool_trace":
            return _Rows()
        since = kwargs.get("updated_at__gte")
        return _Rows(row for row in traces if since is None or row.updated_at >= since)

    monkeypatch.setattr(
        hosted_harness_ingestion.HostedHarnessArtifact.no_workspace_objects,
        "filter",
        fake_filter,
    )
    monkeypatch.setattr(
        hosted_harness_ingestion,
        "_resolve_scenario_modality",
        lambda *_: CallExecution.SimulationCallType.TEXT,
    )
    monkeypatch.setattr(
        hosted_harness_ingestion,
        "_read_hosted_tool_trace",
        lambda artifact, _base_time: [artifact.id],
    )
    monkeypatch.setattr(
        hosted_harness_ingestion, "_ingest_hosted_visual_artifacts", lambda *_: None
    )
    monkeypatch.setattr(
        hosted_harness_ingestion, "get_object_url", lambda _bucket, key: key
    )
    monkeypatch.setattr(
        alk_simulate_ingestion, "_apply_harness_evaluation_outputs", lambda _: None
    )
    monkeypatch.setattr(
        hosted_harness_ingestion.transaction, "on_commit", lambda *_, **__: None
    )
    return traces


@pytest.fixture
def rerun_call():
    return SimpleNamespace(
        call_metadata={},
        conversation_metrics_data={},
        ended_reason="",
        completed_at=None,
        agent_version=None,
        provider_call_data={"livekit": {"tool_calls": ["old"], "room": "r1"}},
        test_execution=SimpleNamespace(
            run_test_id=None, agent_version=None, agent_definition=None
        ),
        id="call-id",
        save=MagicMock(),
    )


def _apply(call, **kwargs):
    body = {
        "digest": "d",
        "status": "passed",
        "call": {
            "started_at": "2026-12-01T11:00:00Z",
            "ended_at": "2026-12-01T11:01:00Z",
            "duration_ms": 60000,
        },
    }
    hosted_harness_ingestion._apply_receipt_to_call(
        SimpleNamespace(call_execution=call, job=_UNPINNED_JOB, scenario_key="s"),
        body,
        **kwargs,
    )


def test_rerun_without_tool_calls_drops_earlier_attempt_trace(trace_store, rerun_call):
    trace_store.append(_trace("old", _ATTEMPT_ONE))

    _apply(rerun_call, attempt_started_at=_ATTEMPT_TWO)

    assert "tool_calls" not in rerun_call.provider_call_data["livekit"]
    assert rerun_call.provider_call_data["livekit"]["room"] == "r1"
    assert "tool_trace" not in rerun_call.call_metadata["hosted_harness_artifacts"]
    assert "provider_call_data" in rerun_call.save.call_args.kwargs["update_fields"]


def test_rerun_with_tool_calls_uses_this_attempts_trace(trace_store, rerun_call):
    trace_store.append(_trace("old", _ATTEMPT_ONE))
    uploaded = datetime(2026, 12, 1, 11, 5, tzinfo=timezone.utc)
    trace_store.append(_trace("new", uploaded))

    _apply(rerun_call, attempt_started_at=_ATTEMPT_TWO)

    assert rerun_call.provider_call_data["livekit"]["tool_calls"] == ["new"]
    assert "tool_trace" in rerun_call.call_metadata["hosted_harness_artifacts"]
