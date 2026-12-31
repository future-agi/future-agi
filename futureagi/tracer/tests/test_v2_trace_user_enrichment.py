"""What a trace page does when one of its parallel reads fails or stalls."""

from __future__ import annotations

from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from tracer.services.trajectdb.span_selectors import merge_content_rows
from tracer.views.trace import _collect_trace_enrichment_futures

PROJECT_A = "10000000-0000-0000-0000-000000000001"
PROJECT_B = "20000000-0000-0000-0000-000000000002"


@pytest.mark.unit
def test_only_stalled_optional_user_future_degrades() -> None:
    required = Future()
    required.set_result(SimpleNamespace(data=[{"trace_id": "trace-a"}]))
    stalled_user = Future()

    results, degradation = _collect_trace_enrichment_futures(
        {required: "content", stalled_user: "users"}, timeout_seconds=0.001
    )

    assert results["content"].data == [{"trace_id": "trace-a"}]
    assert results["users"] is None
    assert degradation == ("TimeoutError", None)


@pytest.mark.unit
def test_stalled_required_future_is_never_masked_by_optional_user() -> None:
    required = Future()
    stalled_user = Future()

    with pytest.raises(TimeoutError):
        _collect_trace_enrichment_futures(
            {required: "content", stalled_user: "users"}, timeout_seconds=0.001
        )


@pytest.mark.unit
def test_optional_user_access_failure_degrades_but_programming_error_surfaces() -> None:
    class AccessDenied(Exception):
        code = 497

    denied_user = Future()
    denied_user.set_exception(AccessDenied("private server detail"))

    results, degradation = _collect_trace_enrichment_futures(
        {denied_user: "users"}, timeout_seconds=0.1
    )

    assert results == {"users": None}
    assert degradation == ("AccessDenied", 497)

    broken_user = Future()
    broken_user.set_exception(ValueError("compiler bug"))
    with pytest.raises(ValueError, match="compiler bug"):
        _collect_trace_enrichment_futures({broken_user: "users"}, timeout_seconds=0.1)


@pytest.mark.unit
def test_org_content_merge_keys_same_trace_by_project() -> None:
    rows = [
        {"project_id": PROJECT_A, "trace_id": "shared"},
        {"project_id": PROJECT_B, "trace_id": "shared"},
    ]
    content_rows = [
        {"project_id": PROJECT_A, "trace_id": "shared", "input": "tenant-a"},
        {"project_id": PROJECT_B, "trace_id": "shared", "input": "tenant-b"},
    ]

    merge_content_rows(
        rows,
        content_rows,
        id_key=("project_id", "trace_id"),
        keys=("input",),
    )

    assert [row["input"] for row in rows] == ["tenant-a", "tenant-b"]


