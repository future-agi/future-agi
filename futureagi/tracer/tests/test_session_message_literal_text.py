"""Unit tests ensuring session message filters compile literal needles, not LIKE."""

from __future__ import annotations

import pytest

from tracer.services.clickhouse.exact_graph_reads import _session_having_clause
from tracer.services.clickhouse.query_builders.session_list import (
    SessionListQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)

_NEEDLES = ("100%", "a_b", r"a\b", "Equipe_50%")
_OPS = (
    ("contains", "positionUTF8", "> 0"),
    ("not_contains", "positionUTF8", "= 0"),
    ("starts_with", "startsWith", None),
    ("ends_with", "endsWith", None),
)


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["first_message", "last_message"])
@pytest.mark.parametrize("filter_op,expected_fn,expected_cmp", _OPS)
@pytest.mark.parametrize("needle", _NEEDLES)
def test_session_list_message_filters_compile_literal_needles(
    column_id, filter_op, expected_fn, expected_cmp, needle
):
    filters = [
        {
            "column_id": column_id,
            "filter_config": {"filter_op": filter_op, "filter_value": needle},
        }
    ]
    b1 = SessionListQueryBuilder(project_id="proj-1", filters=filters)
    b2 = SessionListQueryBuilderV2(project_id="proj-1", filters=filters)
    with pinned_read_state(TrajectoryReadState.NOT_READY):
        queries = [
            b1.build(),
            b1.build_count_query(),
            b2.build_candidate_page_query(),
        ]
    for sql, params in queries:
        assert "ILIKE" not in sql
        assert "LIKE" not in sql
        assert needle not in sql
        assert needle in params.values()
        assert expected_fn in sql
        assert "lowerUTF8" in sql
        if expected_cmp is not None:
            assert expected_cmp in sql


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["first_message", "last_message"])
@pytest.mark.parametrize("filter_op,expected_fn,expected_cmp", _OPS)
@pytest.mark.parametrize("needle", _NEEDLES)
def test_session_graph_having_message_filters_compile_literal_needles(
    column_id, filter_op, expected_fn, expected_cmp, needle
):
    item = {
        "column_id": column_id,
        "filter_config": {"filter_op": filter_op, "filter_value": needle},
    }
    params: dict = {"project_id": "proj-1"}
    with pinned_read_state(TrajectoryReadState.NOT_READY):
        clause = _session_having_clause([item], params)
    assert "ILIKE" not in clause
    assert "LIKE" not in clause
    assert needle not in clause
    assert needle in params.values()
    assert expected_fn in clause
    assert "lowerUTF8" in clause
    if expected_cmp is not None:
        assert expected_cmp in clause
