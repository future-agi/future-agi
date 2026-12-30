from datetime import datetime, timedelta

import pytest

from tracer.services.trajectdb.query_builders.session_list import (
    SessionListQueryBuilder,
)
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilder
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.trajectdb.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)

PROJECT_ID = "00000000-0000-0000-0000-000000000001"
START = datetime(2025, 1, 1)


def _attribute_filter(operation: str) -> dict:
    return {
        "column_id": "coupon",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": operation,
            "filter_value": None,
        },
    }


def _bounded_surface_query(surface: str, operation: str) -> str:
    builder_cls = {
        "trace": TraceListQueryBuilder,
        "voice": VoiceCallListQueryBuilder,
        "session": SessionListQueryBuilder,
        "span": SpanListQueryBuilder,
    }[surface]
    filters = [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [
                    START.isoformat(),
                    (START + timedelta(days=1)).isoformat(),
                ],
            },
        },
        _attribute_filter(operation),
    ]
    candidate_id = (
        "00000000-0000-4000-8000-000000000010"
        if surface == "session"
        else f"{surface}-candidate"
    )
    query, _ = builder_cls(
        project_id=PROJECT_ID,
        filters=filters,
    ).build_filter_match_query([candidate_id])
    return query


@pytest.mark.unit
@pytest.mark.parametrize(
    "surface,operation,expected",
    [
        ("sessions", "is_null", 1),
        ("sessions", "is_not_null", 1),
        ("traces", "is_null", 2),
        ("traces", "is_not_null", 1),
    ],
)
def test_independent_null_oracle_groups_at_displayed_entity(
    surface, operation, expected
):
    from types import SimpleNamespace

    from tracer.tests.integration.test_list_endpoints_filter_count import (
        _expected_count,
    )

    rows = [
        SimpleNamespace(trace_id="a", session_id="one", has_key=True),
        SimpleNamespace(trace_id="b", session_id="one", has_key=False),
        SimpleNamespace(trace_id="c", session_id="two", has_key=False),
    ]
    case = SimpleNamespace(
        meta_kind=None,
        aggregate_predicate=None,
        col_type="SPAN_ATTRIBUTE",
        filter_op=operation,
        target_type=surface,
        expected_predicate=lambda row: (
            row.has_key if operation == "is_not_null" else not row.has_key
        ),
    )
    assert _expected_count(case, rows) == expected
