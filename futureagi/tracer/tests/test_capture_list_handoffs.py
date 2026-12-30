"""Bounded source witnesses and response companions, not capture certification."""

import pytest

from tracer.serializers.trace import TraceObserveListResultSerializer

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-0000-0000-000000000001"
SESSION = "00000000-0000-0000-0000-000000000002"


def capture(count):
    return {
        "scope": "observed_requests",
        "source_summary_present": True,
        "request_count": count,
        "coverage_unknown": True,
    }


def _assert_rows_preserved(actual, expected):
    # Typed core cells serialize as null when absent; every sent cell survives.
    assert len(actual) == len(expected)
    for got, sent in zip(actual, expected, strict=True):
        assert {key: got[key] for key in sent} == sent


def test_typed_trace_sidecar_retains_dynamic_cells_and_project_coordinates():
    payload = {
        "metadata": {"total_rows": 2},
        "config": [],
        "table": [
            {
                "project_id": PROJECT,
                "trace_id": "same",
                "cost": 0,
                "eval-id": {"pass": 3},
            },
            {
                "project_id": "other",
                "trace_id": "same",
                "cost": None,
                "custom": ["value"],
            },
        ],
    }
    old = TraceObserveListResultSerializer(data=payload)
    assert old.is_valid(), old.errors
    metadata = {
        "total_rows": 2,
        "total_rows_exact": None,
        "next_cursor": None,
        "next_cursor_fingerprint": None,
        "query_error_code": None,
    }
    assert {k: v for k, v in old.data.items() if k != "table"} == {
        **{k: v for k, v in payload.items() if k != "table"},
        "metadata": metadata,
    }
    _assert_rows_preserved(old.data["table"], payload["table"])
    typed = {PROJECT: {"same": capture(0)}, "other": {"same": capture(3)}}
    new = TraceObserveListResultSerializer(
        data={**payload, "trace_capture_coverage": typed}
    )
    assert new.is_valid(), new.errors
    _assert_rows_preserved(new.data["table"], payload["table"])
    assert new.data["metadata"] == metadata
    assert new.data["trace_capture_coverage"] == typed
    invalid = TraceObserveListResultSerializer(
        data={
            **payload,
            "trace_capture_coverage": {
                PROJECT: {"same": {**capture(0), "request_count": -1}}
            },
        }
    )
    assert not invalid.is_valid()


