from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services.hosted_harness_ingestion import _apply_receipt_to_call

_MODULE = "simulate.services.hosted_harness_ingestion"
_STALE_CALL = {"name": "stale_lookup", "ok": True}


def _registration(provider_call_data):
    registration = MagicMock()
    # A run pinned to no suite and environment version: no proof to read.
    registration.job.suite_version_id = registration.job.environment_version_id = None
    call = registration.call_execution
    call.call_metadata = {}
    call.provider_call_data = provider_call_data
    return registration, call


def _body(call_data):
    return {
        "status": "errored",
        "call": call_data,
        "sub_goals": [],
        "evaluations": [],
    }


def _call_data():
    return {
        "started_at": "2026-08-27T10:00:00Z",
        "ended_at": "2026-08-27T10:01:22Z",
        "duration_ms": 82_000,
        "recording_artifacts": [],
        "stop_reason": "simulator_end_call",
    }


def _apply(registration, body, tool_trace=None, receipt_calls=None):
    with (
        patch(f"{_MODULE}.HostedHarnessArtifact.no_workspace_objects") as artifacts,
        patch(f"{_MODULE}.transaction.on_commit"),
        patch(f"{_MODULE}.get_object_url", return_value="https://example.test/x"),
        patch(f"{_MODULE}._read_hosted_tool_trace", return_value=receipt_calls),
    ):
        artifacts.filter.return_value.order_by.return_value.last.return_value = (
            tool_trace
        )
        _apply_receipt_to_call(registration, body)


@pytest.mark.parametrize("call_data", [_call_data(), None])
def test_redelivered_receipt_without_a_trace_drops_earlier_tool_calls(call_data):
    registration, call = _registration(
        {"livekit": {"tool_calls": [_STALE_CALL], "room": "r1"}, "other": 1}
    )

    _apply(registration, _body(call_data))

    assert call.provider_call_data == {"livekit": {"room": "r1"}, "other": 1}
    assert "provider_call_data" in call.save.call_args.kwargs["update_fields"]


def test_redelivered_receipt_without_a_trace_drops_an_otherwise_empty_livekit():
    registration, call = _registration({"livekit": {"tool_calls": [_STALE_CALL]}})

    _apply(registration, _body(_call_data()))

    assert call.provider_call_data == {}


def test_redelivered_receipt_keeps_exactly_its_own_tool_calls():
    receipt_calls = [{"name": "book", "ok": False}]
    registration, call = _registration({"livekit": {"tool_calls": [_STALE_CALL]}})
    trace = SimpleNamespace(
        id=1,
        kind="tool_trace",
        sha256="abc",
        object_key="alk-harness/job/tool-trace",
        content_type="application/jsonl",
    )

    _apply(
        registration, _body(_call_data()), tool_trace=trace, receipt_calls=receipt_calls
    )

    assert call.provider_call_data == {"livekit": {"tool_calls": receipt_calls}}


def test_receipt_without_any_stored_tool_calls_leaves_provider_data_alone():
    registration, call = _registration({"other": 1})

    _apply(registration, _body(_call_data()))

    assert call.provider_call_data == {"other": 1}
    assert "provider_call_data" not in call.save.call_args.kwargs["update_fields"]


def _apply_with_lookup(registration, body, *, conclusive):
    def _select(*_args, lookup=None, **_kwargs):
        if lookup is not None and not conclusive:
            lookup.conclusive = False
        return None, None

    with (
        patch(f"{_MODULE}.HostedHarnessArtifact.no_workspace_objects"),
        patch(f"{_MODULE}.transaction.on_commit"),
        patch(f"{_MODULE}.get_object_url", return_value="https://example.test/x"),
        patch(f"{_MODULE}._select_and_read_hosted_tool_trace", side_effect=_select),
    ):
        _apply_receipt_to_call(registration, body)


def test_redelivery_keeps_stored_tool_calls_when_the_trace_lookup_is_inconclusive():
    stored = {"livekit": {"tool_calls": [_STALE_CALL], "room": "r1"}}
    registration, call = _registration({"livekit": dict(stored["livekit"])})

    _apply_with_lookup(registration, _body(_call_data()), conclusive=False)

    assert call.provider_call_data == stored


def test_redelivery_drops_stored_tool_calls_when_the_trace_lookup_is_conclusive():
    registration, call = _registration(
        {"livekit": {"tool_calls": [_STALE_CALL], "room": "r1"}}
    )

    _apply_with_lookup(registration, _body(_call_data()), conclusive=True)

    assert call.provider_call_data == {"livekit": {"room": "r1"}}


def _sibling_lookup(sibling_rows):
    """Run the selector over sibling traces only: no own trace and no manifest."""
    from simulate.services import hosted_harness_ingestion as ingestion

    by_scenario = MagicMock()
    by_scenario.order_by.return_value.last.return_value = None
    siblings = MagicMock()
    siblings.order_by.return_value = [
        SimpleNamespace(id=idx, object_key=f"tool_trace-{idx}")
        for idx in range(len(sibling_rows))
    ]
    queryset = MagicMock()
    queryset.filter.side_effect = lambda **kw: (
        by_scenario if "scenario_key" in kw else siblings
    )

    def _parse(artifact, *, prefetched_bytes=None):
        rows = sibling_rows[artifact.id]
        if isinstance(rows, Exception):
            raise rows
        return rows

    lookup = ingestion._ToolTraceLookup()
    with (
        patch(f"{_MODULE}.HostedHarnessArtifact.no_workspace_objects") as artifacts,
        patch(f"{_MODULE}.manifest_tool_trace_artifact", return_value=(None, False)),
        patch(f"{_MODULE}._rerun_started_at", return_value=None),
        patch(f"{_MODULE}.parse_hosted_tool_trace_rows", side_effect=_parse),
        patch(f"{_MODULE}.filter_tool_calls_for_call", return_value=[]),
    ):
        artifacts.filter.return_value = queryset
        result = ingestion._select_and_read_hosted_tool_trace(
            MagicMock(), "scenario-a", None, "call-1", lookup=lookup
        )
    return result, lookup


def test_sibling_scan_marks_an_unreadable_trace_inconclusive():
    from simulate.services.hosted_harness import HostedHarnessError

    result, lookup = _sibling_lookup(
        [[], HostedHarnessError("artifact_unreadable", "unreadable")]
    )

    assert result == (None, None)
    assert lookup.conclusive is False


def test_sibling_scan_that_hits_its_cap_is_inconclusive():
    from simulate.services import hosted_harness_ingestion as ingestion

    result, lookup = _sibling_lookup(
        [[] for _ in range(ingestion.MAX_DEDUP_SIBLING_TOOL_TRACE_SCANS)]
    )

    assert result == (None, None)
    assert lookup.conclusive is False


def test_sibling_scan_that_reads_every_trace_is_conclusive():
    result, lookup = _sibling_lookup([[], []])

    assert result == (None, None)
    assert lookup.conclusive is True
