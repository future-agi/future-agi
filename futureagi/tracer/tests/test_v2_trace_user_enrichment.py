"""Dictionary-free, page-scoped V2 trace user enrichment contracts."""

from __future__ import annotations

from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilderV2
from tracer.services.trajectdb.span_selectors import merge_content_rows
from tracer.views.trace import _collect_trace_enrichment_futures

PROJECT_A = "10000000-0000-0000-0000-000000000001"
PROJECT_B = "20000000-0000-0000-0000-000000000002"


@pytest.mark.unit
def test_user_enrichment_phase_one_bounds_remap_to_page_user_ids() -> None:
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT_A,
        page_number=0,
        page_size=3,
    )

    query, params = builder.build_user_id_query(
        ["trace-a", "", "trace-a", "trace-b", "trace-c"]
    )

    assert params["user_trace_ids"] == ("trace-a", "trace-b", "trace-c")
    assert query.count("FROM spans AS sp") == 1
    assert query.count("end_user_id_remap") == 2
    assert "AS page_trace_user_rows" in query
    assert "page_end_user_group_ids AS" in query
    assert "WHERE new_id IN (SELECT new_id FROM page_end_user_group_ids)" in query
    assert "remap_lookup AS (" in query
    assert "ARRAY JOIN all_physical_end_user_ids AS any_id" in query
    assert "GROUP BY any_id" in query
    assert "LEFT ANY JOIN remap_lookup AS remap" in query
    assert (
        query.count("groupArray(tuple(project_id, trace_id, selected_end_user_id))")
        == 1
    )
    assert "arrayFirst(" not in query
    assert "OVER (PARTITION BY new_id)" not in query
    assert "end_users" not in query
    assert "end_users_dict" not in query
    assert "dictGet" not in query


@pytest.mark.unit
def test_user_enrichment_keeps_project_in_every_identity_join() -> None:
    builder = TraceListQueryBuilderV2(
        project_ids=[PROJECT_A, PROJECT_B],
        page_number=0,
        page_size=2,
    )

    identities = (
        (PROJECT_A, "shared-trace"),
        (PROJECT_B, "shared-trace"),
    )
    query, params = builder.build_user_id_query(
        ["shared-trace", "shared-trace"], trace_identities=identities
    )

    assert params["project_ids"] == (PROJECT_A, PROJECT_B)
    assert params["user_trace_identities"] == identities
    assert "(sp.project_id, sp.trace_id) IN %(user_trace_identities)s" in query
    assert "user_trace_ids" not in params


@pytest.mark.unit
def test_user_enrichment_rejects_more_targets_than_the_page_contract() -> None:
    builder = TraceListQueryBuilderV2(project_id=PROJECT_A, page_size=2)

    with pytest.raises(ValueError, match="bounded page size"):
        builder.build_user_id_query(["trace-a", "trace-b", "trace-c"])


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


