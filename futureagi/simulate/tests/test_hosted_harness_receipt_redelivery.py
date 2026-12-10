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
