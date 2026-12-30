"""Offline public-wire routing regressions; no DB execution or performance claim.

Explicit SPAN_ATTRIBUTE is a property identity, not a native-metric alias.
Native/omitted-family controls deliberately retain the legacy alias contract.
"""

import json
from datetime import datetime
from unittest.mock import patch

import pytest

from tracer.serializers.filters import FilterListField
from tracer.serializers.trace import TraceObserveListQuerySerializer
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.services.trajectdb.query_builders.filters import ClickHouseFilterBuilderV2

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000002"
COLLISIONS = (
    "span_id",
    "id",
    "trace_id",
    "project_id",
    "name",
    "trace_name",
    "session",
    "session_id",
    "trace_session_id",
    "span_name",
    "model",
    "provider",
    "status",
    "cost",
    "total_tokens",
    "latency",
    "observation_type",
    "user",
    "user_id",
    "end_user_id",
    "user_id_type",
    "created_at",
    "start_time",
    "end_time",
    "has_eval",
    "has_annotation",
    "annotator",
    "my_annotations",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.prompt_tokens",
    "gen_ai.usage.completion_tokens",
    "gen_ai.usage.total_tokens",
    "llm.token_count.total",
    "llm.token_count.prompt",
    "llm.token_count.completion",
)


# These compilers bind the attribute key as a parameter instead of inlining it,
# so a key assertion against the raw SQL text no longer bites. Rendering with
# the caller-owned scope params the builder expects (project/window) lets the
# same assertion check the statement the database actually receives.
_CALLER_SCOPE = {
    "project_id": PROJECT,
    "start_date": datetime(2026, 9, 1),
    "end_date": datetime(2026, 9, 5),
    "snapshot_start_date": datetime(2026, 9, 1),
    "snapshot_end_date": datetime(2026, 9, 5),
}


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


def leaf(
    key, kind="number", operation="greater_than", value=0.01, family="SPAN_ATTRIBUTE"
):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": family,
            "filter_type": kind,
            "filter_op": operation,
            "filter_value": value,
        },
    }


def public(items):
    # The real public serializer does not rename a raw key to its native alias.
    return FilterListField().run_validation(items)


@pytest.mark.parametrize("family", ["SYSTEM_METRIC", "NORMAL", "TRACE_END_USER"])
@pytest.mark.parametrize("key", ["user", "user_id", "user_id_type", "end_user_id"])
def test_structural_user_aliases_still_use_dimension_or_native_column(family, key):
    # ``end_user_id`` is a UUID column: a non-UUID literal compiles to a
    # no-match fold that mentions no column at all, so the routing this test
    # is about is only observable with a well-formed value.
    value = "00000000-0000-4000-8000-00000000000a"
    sql, params = ClickHouseFilterBuilderV2(project_id=PROJECT).translate(
        [
            leaf(key, "text", "equals", value, family),
        ]
    )
    assert key not in params.values()
    assert "attrs_string" not in sql
    assert "end_user" in sql


@pytest.mark.parametrize("family", ["SYSTEM_METRIC", "NORMAL"])
def test_native_date_type_validation_is_not_bypassed(family):
    with pytest.raises(ValueError, match="datetime filter type"):
        BaseQueryBuilder.parse_time_range(
            [leaf("created_at", family=family)], strict=True
        )


@pytest.mark.parametrize("key", ["created_at", "start_time"])
def test_bounded_public_wire_accepts_raw_dates_without_replacing_native_window(key):
    items = [
        leaf(
            "created_at",
            "datetime",
            "between",
            ["2026-09-01T00:00:00Z", "2026-09-05T00:00:00Z"],
            "SYSTEM_METRIC",
        ),
        leaf(key, "text", "equals", "customer-clock"),
    ]
    serializer = TraceObserveListQuerySerializer(
        data={"project_id": PROJECT, "filters": json.dumps(items)}
    )
    assert serializer.is_valid(), serializer.errors
    filters = serializer.validated_data["filters"]
    assert filters[1]["column_id"] == key
    assert filters[1]["filter_config"]["col_type"] == "SPAN_ATTRIBUTE"
    assert BaseQueryBuilder.parse_time_range(filters, strict=True) == (
        datetime(2026, 9, 1),
        datetime(2026, 9, 5),
    )


@pytest.mark.parametrize("key", ["created_at", "start_time"])
def test_raw_only_dates_retain_finite_default_window(key):
    with patch("tracer.services.trajectdb.query_builders.base.datetime") as clock:
        clock.utcnow.return_value = datetime(2026, 9, 5)
        assert BaseQueryBuilder.parse_time_range([leaf(key)], strict=True) == (
            datetime(2026, 8, 6),
            datetime(2026, 9, 5),
        )
