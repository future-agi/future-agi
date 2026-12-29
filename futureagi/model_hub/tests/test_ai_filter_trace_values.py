"""Direct-write CH25 value discovery used by the smart trace filter."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.views import ai_filter
from model_hub.views.ai_filter import (
    SmartFilterGroundingError,
    _authorize_smart_property_schema,
    _fetch_trace_field_values,
    _run_smart_agent,
    _trace_row_groundable,
)
from tracer.services.clickhouse import filter_value_reads
from tracer.services.clickhouse.attribute_reads import (
    AttributeReadMetadata,
    AttributeValueRead,
    AttributeValueRow,
)
from tracer.services.clickhouse.filter_value_reads import (
    EndUserFilterValueCursorPageRead,
    FilterValueRead,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.utils.property_registry import (
    parse_property_registry_id,
    property_row_binding_source,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
NOW = datetime(2026, 8, 3, tzinfo=UTC)


def _attribute_metadata(*, complete: bool, error_code: str | None = None):
    return AttributeReadMetadata(
        query_complete=complete,
        query_status=(
            "complete"
            if complete
            else "sampled"
            if error_code == "sample_limit"
            else "degraded"
        ),
        query_error_code=error_code,
        query_window_start=NOW,
        query_window_end=NOW,
        query_count=2,
    )


def test_final_status_uses_bounded_typed_attribute_reader(monkeypatch):
    capture = {}

    class _Selector:
        def __init__(self, **kwargs):
            capture["selector_kwargs"] = kwargs

        def read_values(self, project_ids, key, **kwargs):
            capture.update(
                project_ids=project_ids,
                key=key,
                read_kwargs=kwargs,
            )
            return AttributeValueRead(
                rows=(
                    AttributeValueRow("Rechazado", "string", 12),
                    AttributeValueRow("Aprobado", "string", 7),
                    AttributeValueRow("Rechazado", "string", 1),
                ),
                metadata=_attribute_metadata(complete=True),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID],
        "final_status",
        "custom_attribute",
        search_query="rech",
    ) == ["Rechazado", "Aprobado"]
    assert capture["selector_kwargs"]["typed_only"] is True
    assert capture["selector_kwargs"]["json_attribute_mode"] == "arrays"
    assert 0 < capture["selector_kwargs"]["wall_timeout_ms"] <= 4_000
    # No caller wall was given: the recording check keeps the selector's own
    # wall (see the test of a given deadline below).
    assert "recording_check_deadline" not in capture["selector_kwargs"]
    assert "recording_check_reserve_ms" not in capture["selector_kwargs"]
    assert capture["project_ids"] == [PROJECT_ID]
    assert capture["key"] == "final_status"
    assert capture["read_kwargs"] == {
        "search": "rech",
        "max_values": 100,
        "horizon_days": 365,
    }


def test_callers_deadline_is_lent_to_the_recording_check_with_the_reserve(
    monkeypatch,
):
    # Fails where the deadline is not passed on as given (or not passed on),
    # or the reserve is not the module's.
    capture = {}

    class _Selector:
        def __init__(self, **kwargs):
            capture["selector_kwargs"] = kwargs

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=(AttributeValueRow("Aprobado", "string", 7),),
                metadata=_attribute_metadata(complete=True),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )
    sentinel = ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS)

    assert _fetch_trace_field_values(
        [PROJECT_ID],
        "final_status",
        "custom_attribute",
        search_query="apro",
        deadline=sentinel,
    ) == ["Aprobado"]
    assert capture["selector_kwargs"]["recording_check_deadline"] is sentinel
    assert (
        capture["selector_kwargs"]["recording_check_reserve_ms"]
        == ai_filter.SMART_FILTER_RECORDING_CHECK_RESERVE_MS
    )
    # The attribute statements keep the value read wall.
    wall_ms = capture["selector_kwargs"]["wall_timeout_ms"]
    assert 0 < wall_ms <= ai_filter.SMART_FILTER_VALUE_READ_WALL_MS


def test_one_recording_memo_is_passed_to_every_fields_selector(monkeypatch):
    # Fails where a field's selector is built without the request's memo (each
    # then keeps its own and the evidence of a shared trace is read twice).
    selectors = []

    class _Selector:
        def __init__(self, **kwargs):
            selectors.append(kwargs)

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=(AttributeValueRow("Aprobado", "string", 7),),
                metadata=_attribute_metadata(complete=True),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )
    memo: dict = {}
    request_deadline = ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS)

    for field in ("final_status", "review_status"):
        assert _fetch_trace_field_values(
            [PROJECT_ID],
            field,
            "custom_attribute",
            search_query="apro",
            deadline=request_deadline,
            recording_memo=memo,
        ) == ["Aprobado"]

    first, second = selectors
    # The same (empty) object, not equal ones.
    assert first["recording_memo"] is memo
    assert second["recording_memo"] is memo


def test_recording_memo_is_passed_only_with_the_callers_deadline(monkeypatch):
    # The path with no caller wall is unchanged: no memo reaches the selector.
    capture = {}

    class _Selector:
        def __init__(self, **kwargs):
            capture["selector_kwargs"] = kwargs

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=(AttributeValueRow("Aprobado", "string", 7),),
                metadata=_attribute_metadata(complete=True),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID],
        "final_status",
        "custom_attribute",
        search_query="apro",
        recording_memo={},
    ) == ["Aprobado"]
    assert "recording_memo" not in capture["selector_kwargs"]


@pytest.mark.parametrize(
    ("request_wall_ms", "value_wall_ms", "reserve_ms"),
    [(9_000, 4_000, 1_500), (5_000, 4_000, 1_000), (4_000, 4_000, 0)],
)
def test_recording_check_reserve_never_exceeds_what_the_value_wall_leaves(
    request_wall_ms, value_wall_ms, reserve_ms
):
    # The reserve is 1500 ms, held to what the request wall leaves after the
    # value read wall: a fixed 1500 fails the two narrower walls.
    assert (
        ai_filter._recording_check_reserve_ms(request_wall_ms, value_wall_ms)
        == reserve_ms
    )
    expected = ai_filter._recording_check_reserve_ms(
        ai_filter.SMART_FILTER_REQUEST_WALL_MS,
        ai_filter.SMART_FILTER_VALUE_READ_WALL_MS,
    )
    assert ai_filter.SMART_FILTER_RECORDING_CHECK_RESERVE_MS == expected


def test_custom_attribute_sample_is_typed_too_broad_refusal(monkeypatch):
    class _Selector:
        def __init__(self, **kwargs):
            pass

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=(AttributeValueRow(("one", "two", True, False), "array", 3),),
                metadata=_attribute_metadata(
                    complete=False,
                    error_code="sample_limit",
                ),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID],
            "structured_result",
            "custom_attribute",
            search_query="one",
        )
    assert error.value.status_code == 422
    assert error.value.code == "ai_filter_grounding_too_broad"
    assert error.value.public_message == (
        "AI value grounding needs a more specific value. Refine the query and retry."
    )


def test_custom_attribute_100_matches_succeeds_and_101_matches_gives_field_message(
    monkeypatch,
):
    rows_to_return = []

    class _Selector:
        def __init__(self, **kwargs):
            pass

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=tuple(rows_to_return),
                metadata=_attribute_metadata(complete=True),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )

    expected_100 = [f"value-{index}" for index in range(100)]
    rows_to_return[:] = [AttributeValueRow(tuple(expected_100), "array", 1)]
    assert (
        _fetch_trace_field_values(
            [PROJECT_ID],
            "structured_result",
            "custom_attribute",
            search_query="value",
        )
        == expected_100
    )

    rows_to_return[:] = [
        AttributeValueRow(tuple(f"value-{index}" for index in range(101)), "array", 1)
    ]
    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID],
            "structured_result",
            "custom_attribute",
            search_query="value",
        )
    assert error.value.status_code == 422
    assert error.value.code == "ai_filter_grounding_too_broad"
    assert error.value.public_message == (
        "More than 100 values match for 'structured_result'. "
        "Use a more specific name and retry."
    )


def test_custom_attribute_degraded_read_fails_closed(monkeypatch):
    class _Selector:
        def __init__(self, **kwargs):
            pass

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=(AttributeValueRow("must-not-escape", "string", 1),),
                metadata=_attribute_metadata(
                    complete=False,
                    error_code="read_budget_exceeded",
                ),
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID],
            "final_status",
            "custom_attribute",
            search_query="reject",
        )
    assert error.value.status_code == 503
    assert error.value.code == "ai_filter_grounding_unavailable"


def test_system_metric_uses_v2_service_and_exact_bounded_reader(monkeypatch):
    capture = {}
    analytics = object()

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: analytics,
    )

    def _read(service, **kwargs):
        capture.update(service=service, **kwargs)
        return FilterValueRead(
            values=("gpt-4o", "gpt-4o-mini"),
            query_complete=True,
            query_error_code=None,
            query_window_start=NOW,
            query_window_end=NOW,
            has_more=True,
        )

    monkeypatch.setattr(
        "tracer.services.clickhouse.filter_value_reads.read_span_system_filter_values",
        _read,
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID], "model", "system_metric", search_query="gpt-4"
    ) == [
        "gpt-4o",
        "gpt-4o-mini",
    ]
    assert capture == {
        "service": analytics,
        "project_ids": [PROJECT_ID],
        "metric_name": "model",
        "search": "gpt-4",
        "limit": 100,
        "lookback_days": 365,
        "deadline": capture["deadline"],
    }


def test_system_metric_sample_is_typed_too_broad_refusal(monkeypatch):
    monkeypatch.setattr(
        "tracer.services.clickhouse.filter_value_reads.read_span_system_filter_values",
        lambda *args, **kwargs: FilterValueRead(
            values=("gpt-4o",),
            query_complete=False,
            query_error_code="sample_limit",
            query_window_start=NOW,
            query_window_end=NOW,
            has_more=True,
        ),
    )

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID], "model", "system_metric", search_query="gpt"
        )
    assert error.value.status_code == 422
    assert error.value.code == "ai_filter_grounding_too_broad"
    assert error.value.public_message == (
        "More than 100 values match for 'model'. Use a more specific name and retry."
    )


def test_system_metric_100_matches_succeeds_and_101_matches_gives_field_message(
    monkeypatch,
):
    rows_to_return = []

    class _Analytics:
        def execute_ch_query(self, query, params, **kwargs):
            return SimpleNamespace(data=list(rows_to_return))

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        _Analytics,
    )

    expected_100 = [f"trace-{index}" for index in range(100)]
    rows_to_return[:] = [{"val": value} for value in expected_100]
    assert (
        _fetch_trace_field_values(
            [PROJECT_ID], "trace_name", "system_metric", search_query="trace"
        )
        == expected_100
    )

    rows_to_return[:] = [{"val": f"trace-{index}"} for index in range(101)]
    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID], "trace_name", "system_metric", search_query="trace"
        )
    assert error.value.status_code == 422
    assert error.value.code == "ai_filter_grounding_too_broad"
    assert error.value.public_message == (
        "More than 100 values match for 'trace_name'. "
        "Use a more specific name and retry."
    )


def test_unknown_system_metric_does_not_construct_service(monkeypatch):
    construct = SimpleNamespace(called=False)

    def _service():
        construct.called = True
        return object()

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        _service,
    )

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID],
            "untrusted-column-name",
            "system_metric",
            search_query="secret",
        )
    assert error.value.status_code == 422
    assert error.value.code == "ai_filter_grounding_too_broad"
    assert error.value.public_message == (
        "AI value grounding needs a more specific value. Refine the query and retry."
    )
    assert construct.called is False


def _end_user_page(values, *, has_more=False, complete=True):
    values = tuple(values)
    return EndUserFilterValueCursorPageRead(
        values,
        has_more,
        values[-1] if has_more and values else None,
        "continuation" if has_more else "exhausted",
        complete=complete,
    )


def _patch_end_user_reads(monkeypatch, pages):
    """Serve ``pages`` in order from the end-user reader and record the calls
    of both it and the span reader."""
    reads = SimpleNamespace(calls=[], span_calls=[])
    analytics = object()
    remaining = iter(pages)

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: analytics,
    )

    def _read(service, **kwargs):
        assert service is analytics
        reads.calls.append(kwargs)
        return next(remaining)

    def _span_read(*args, **kwargs):
        reads.span_calls.append(kwargs)
        raise AssertionError("end-user fields are not read from spans")

    monkeypatch.setattr(
        filter_value_reads, "read_end_user_filter_value_cursor_page", _read
    )
    monkeypatch.setattr(
        filter_value_reads, "read_span_system_filter_values", _span_read
    )
    return reads


@pytest.mark.parametrize("name", ["user", "user_id", "user_id_type"])
def test_end_user_fields_ground_on_the_column_the_compiler_filters(monkeypatch, name):
    # Fails where grounding reads span end_user_id UUIDs, or a column other
    # than the one the compiler matches.
    reads = _patch_end_user_reads(
        monkeypatch, [_end_user_page(["user-9281", "user-9282"])]
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID], name, "system_metric", search_query="user-92"
    ) == ["user-9281", "user-9282"]
    (call,) = reads.calls
    assert (
        call["source_column"] == ClickHouseFilterBuilder._ENDUSER_STRING_COLUMNS[name]
    )
    assert call["search"] == "user-92"
    assert call["project_ids"] == [PROJECT_ID]
    assert call["value_after"] is None
    assert call["page_size"] == min(
        filter_value_reads.FILTER_VALUE_MAX_PAGE_SIZE,
        ai_filter.SMART_FILTER_VALUE_LIMIT + 1,
    )
    assert call["organization"] is None
    assert reads.span_calls == []


def test_end_user_grounding_passes_the_callers_organization_and_deadline(
    monkeypatch,
):
    # The reader gates URL-bearing ids in the request's organization and wall.
    reads = _patch_end_user_reads(monkeypatch, [_end_user_page(["user-9281"])])
    organization = SimpleNamespace(id="organization")
    deadline = ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS)

    assert _fetch_trace_field_values(
        [PROJECT_ID],
        "user_id",
        "system_metric",
        search_query="user-92",
        deadline=deadline,
        organization=organization,
    ) == ["user-9281"]
    (call,) = reads.calls
    assert call["organization"] is organization
    assert call["deadline"] is deadline


def test_end_user_grounding_walks_the_pages_in_order(monkeypatch):
    reads = _patch_end_user_reads(
        monkeypatch,
        [_end_user_page(["a", "b"], has_more=True), _end_user_page(["c"])],
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID], "user_id", "system_metric", search_query="x"
    ) == ["a", "b", "c"]
    first, second = reads.calls
    assert first["value_after"] is None
    assert second["value_after"] == "b"


def test_end_user_grounding_over_the_limit_is_too_broad(monkeypatch):
    monkeypatch.setattr(ai_filter, "SMART_FILTER_VALUE_LIMIT", 2)
    reads = _patch_end_user_reads(
        monkeypatch,
        [_end_user_page(["a", "b"], has_more=True), _end_user_page(["c"])],
    )

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID], "user_id", "system_metric", search_query="x"
        )
    assert error.value.status_code == 422
    assert error.value.code == "ai_filter_grounding_too_broad"
    # At the limit the next page asks for the one value over it, never 0.
    assert reads.calls[-1]["page_size"] == 1


def test_end_user_grounding_at_the_limit_with_nothing_more_returns_values(
    monkeypatch,
):
    monkeypatch.setattr(ai_filter, "SMART_FILTER_VALUE_LIMIT", 2)
    reads = _patch_end_user_reads(
        monkeypatch,
        [_end_user_page(["a", "b"], has_more=True), _end_user_page([])],
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID], "user_id", "system_metric", search_query="x"
    ) == ["a", "b"]
    assert reads.calls[-1]["page_size"] == 1


def test_end_user_grounding_incomplete_page_is_unavailable(monkeypatch):
    _patch_end_user_reads(monkeypatch, [_end_user_page([], complete=False)])

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID], "user_id", "system_metric", search_query="x"
        )
    assert error.value.status_code == 503
    assert error.value.code == "ai_filter_grounding_unavailable"


def test_user_id_hash_is_still_refused_without_a_read(monkeypatch):
    reads = _patch_end_user_reads(monkeypatch, [])

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID], "user_id_hash", "system_metric", search_query="x"
        )
    assert error.value.status_code == 422
    assert reads.calls == []
    assert reads.span_calls == []


@pytest.mark.parametrize("cursor", [False, True])
@pytest.mark.parametrize(
    "name", sorted(ClickHouseFilterBuilder._ENDUSER_STRING_COLUMNS)
)
def test_span_readers_refuse_end_user_names(name, cursor):
    # Fails where a span reader still serves an end-user name (from span
    # end_user_id UUIDs) instead of leaving it to the end-user dimension.
    class _Analytics:
        def execute_ch_query(self, *args, **kwargs):
            raise AssertionError("no span query for an end-user name")

    assert name not in filter_value_reads.SYSTEM_FILTER_VALUE_METRICS
    with pytest.raises(ValueError):
        if cursor:
            filter_value_reads.read_span_system_filter_value_cursor_page(
                _Analytics(),
                project_ids=[PROJECT_ID],
                metric_name=name,
                page_size=1,
                window_start=datetime(2026, 8, 1, tzinfo=UTC),
                window_end=NOW,
            )
        else:
            filter_value_reads.read_span_system_filter_values(
                _Analytics(), project_ids=[PROJECT_ID], metric_name=name, now=NOW
            )


def test_end_user_rows_are_groundable_from_the_compiler_map():
    groundable = (
        ClickHouseFilterBuilder._ENDUSER_STRING_COLUMNS.keys()
        - ai_filter._UNGROUNDED_END_USER_COLUMNS
    )
    assert groundable == {"user", "user_id", "user_id_type"}
    for name in groundable:
        assert _trace_row_groundable({"category": "system"}, name) is True
    assert _trace_row_groundable({"category": "system"}, "user_id_type") is True
    assert _trace_row_groundable({"category": "system"}, "user_id_hash") is False
    assert (
        _trace_row_groundable({"category": "system"}, "untrusted-column-name") is False
    )


@pytest.mark.parametrize("name", ["user", "user_id", "user_id_type"])
@pytest.mark.parametrize("filter_op", ["equals", "in"])
def test_a_grounded_end_user_value_compiles_to_the_end_user_column(
    monkeypatch, name, filter_op
):
    # The value grounding returns is the one the compiled filter binds against
    # the end-user column it reads.
    _patch_end_user_reads(monkeypatch, [_end_user_page(["user-9281"])])
    (value,) = _fetch_trace_field_values(
        [PROJECT_ID], name, "system_metric", search_query="user-9281"
    )

    sql, params = ClickHouseFilterBuilderV2(table="spans").translate(
        [
            {
                "column_id": name,
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": filter_op,
                    "filter_value": value if filter_op == "equals" else [value],
                },
            }
        ]
    )

    column = ClickHouseFilterBuilder._ENDUSER_STRING_COLUMNS[name]
    bound = value if filter_op == "equals" else (value,)
    sql_op = "=" if filter_op == "equals" else "IN"
    (key,) = [key for key, param in params.items() if param == bound]
    assert "FROM end_users AS eu FINAL" in sql
    assert re.search(rf"(?<![\w.]){column}\s*{sql_op}\s*%\({key}\)s", sql)


def test_reader_exception_returns_sanitized_typed_unavailable(monkeypatch):
    secret = "SELECT secret FROM private_table"

    class _Selector:
        def __init__(self, **kwargs):
            pass

        def read_values(self, *args, **kwargs):
            raise RuntimeError(secret)

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )

    with pytest.raises(SmartFilterGroundingError) as error:
        _fetch_trace_field_values(
            [PROJECT_ID],
            "final_status",
            "custom_attribute",
            search_query="reject",
        )
    assert error.value.status_code == 503
    assert secret not in error.value.public_message


def test_smart_schema_keeps_logical_source_separate_from_native_transport():
    schema = [
        {
            "field": "model",
            "property_id": "system_attribute:voice_calls:model",
            "label": "Model",
            "category": "system",
            "type": "string",
        }
    ]

    assert (
        _authorize_smart_property_schema(
            schema,
            source="traces",
            workspace=SimpleNamespace(),
            project_ids=(PROJECT_ID,),
        )
        == schema
    )


def test_smart_schema_accepts_session_native_alias_but_rejects_wrong_source():
    schema = [
        {
            "field": "session_id",
            "property_id": "system_attribute:sessions:session",
            "label": "Session ID",
            "category": "system",
            "type": "string",
        }
    ]

    assert (
        _authorize_smart_property_schema(
            schema,
            source="sessions",
            workspace=SimpleNamespace(),
            project_ids=(PROJECT_ID,),
        )
        == schema
    )
    with pytest.raises(SmartFilterGroundingError):
        _authorize_smart_property_schema(
            schema,
            source="traces",
            workspace=SimpleNamespace(),
            project_ids=(PROJECT_ID,),
        )


SESSIONS_PANEL_SCHEMA = [
    {
        "field": "name",
        "property_id": "system_attribute:sessions:name",
        "label": "Name",
        "category": "system",
        "type": "string",
    },
    {
        "field": "latency",
        "property_id": "system_attribute:traces:latency",
        "label": "Latency",
        "category": "system",
        "type": "number",
    },
    {
        "field": "cost",
        "property_id": "system_attribute:traces:cost",
        "label": "Cost",
        "category": "system",
        "type": "number",
    },
    {
        "field": "total_cost",
        "property_id": "system_attribute:sessions:total_cost",
        "label": "Total cost",
        "category": "system",
        "type": "number",
    },
    {
        "field": "annotator",
        "property_id": "annotation:annotator",
        "label": "Annotator",
        "category": "annotation",
        "type": "string",
    },
]


def test_smart_schema_authorizes_the_sessions_panel_schema():
    # annotation:annotator has no value reader or static choices, so it is
    # filtered out as ungroundable rather than failing the request.
    expected = [
        row
        for row in SESSIONS_PANEL_SCHEMA
        if row["property_id"] != "annotation:annotator"
    ]
    assert (
        _authorize_smart_property_schema(
            SESSIONS_PANEL_SCHEMA,
            source="sessions",
            workspace=SimpleNamespace(),
            project_ids=(PROJECT_ID,),
        )
        == expected
    )


def test_smart_schema_authorizes_custom_attribute_on_sessions():
    schema = [
        {
            "field": "llm.model_name",
            "property_id": "custom_attribute:llm.model_name",
            "label": "llm.model_name",
            "category": "attribute",
            "type": "string",
        }
    ]

    assert (
        _authorize_smart_property_schema(
            schema,
            source="sessions",
            workspace=SimpleNamespace(),
            project_ids=(PROJECT_ID,),
        )
        == schema
    )


@pytest.mark.parametrize(
    "property_id",
    [
        "system_attribute:spans:latency",
        "system_attribute:voice_calls:latency",
        "system_attribute:datasets:latency",
    ],
)
def test_smart_schema_still_refuses_non_trace_rows_on_sessions(property_id):
    schema = [
        {
            "field": "latency",
            "property_id": property_id,
            "label": "Latency",
            "category": "system",
            "type": "number",
        }
    ]

    with pytest.raises(SmartFilterGroundingError):
        _authorize_smart_property_schema(
            schema,
            source="sessions",
            workspace=SimpleNamespace(),
            project_ids=(PROJECT_ID,),
        )


# Mirrors filterValueTransportSource; keep these cases in step with
# usersFilterCapabilities.test.jsx.
@pytest.mark.parametrize(
    ("property_id", "source", "expected"),
    [
        ("system_attribute:traces:model", "sessions", "traces"),
        ("system_attribute:traces:model", "users", "traces"),
        ("system_attribute:sessions:cost", "sessions", "sessions"),
        ("system_attribute:users:user_id_type", "sessions", "sessions"),
        ("custom_attribute:env", "users", "traces"),
        ("system_attribute:traces:latency", "sessions", "traces"),
        ("system_attribute:traces:latency", "users", "traces"),
        ("custom_attribute:llm.model_name", "sessions", "traces"),
        ("custom_attribute:llm.model_name", "users", "traces"),
        ("system_attribute:sessions:total_cost", "sessions", "sessions"),
        ("system_attribute:spans:latency", "sessions", "sessions"),
        ("system_attribute:voice_calls:model", "users", "users"),
        ("system_attribute:datasets:latency", "sessions", "sessions"),
        ("annotation:annotator", "sessions", "sessions"),
        ("system_attribute:traces:latency", "traces", "traces"),
        ("system_attribute:sessions:session", "traces", "traces"),
        ("custom_attribute:llm.model_name", "spans", "spans"),
        ("system_attribute:traces:latency", None, None),
    ],
)
def test_property_row_binding_source(property_id, source, expected):
    decoded = parse_property_registry_id(property_id)

    assert property_row_binding_source(decoded, source) == expected


def test_smart_view_does_not_refuse_trace_rows_on_sessions():
    schema = [SESSIONS_PANEL_SCHEMA[0], SESSIONS_PANEL_SCHEMA[1]]
    request = APIRequestFactory().post(
        "/model-hub/ai-filter/",
        {
            "mode": "smart",
            "query": "sessions slower than 500ms",
            "source": "sessions",
            "schema": schema,
        },
        format="json",
    )
    request.workspace = mock.Mock()
    force_authenticate(request, user=SimpleNamespace(is_authenticated=True))

    with (
        mock.patch.object(ai_filter, "_resolve_project_ids", return_value=[PROJECT_ID]),
        mock.patch.object(ai_filter, "_run_smart_agent", return_value=[]) as run_agent,
    ):
        response = ai_filter.AIFilterView.as_view()(request)

    assert response.status_code == 200
    run_agent.assert_called_once()


def test_smart_agent_does_not_alias_same_native_field_across_properties(monkeypatch):
    schema = [
        {
            "field": "status",
            "property_id": "system_attribute:traces:status",
            "label": "Status",
            "category": "system",
            "type": "string",
            "choices": ["OK"],
        },
        {
            "field": "status",
            "property_id": "annotation:status",
            "label": "Review status",
            "category": "annotation",
            "type": "string",
            "choices": ["Approved"],
        },
    ]
    submit = SimpleNamespace(
        id="submit",
        function=SimpleNamespace(
            name="submit_filter",
            arguments=(
                '{"filters":[{"field":"annotation:status",'
                '"operator":"is","value":"Approved"}]}'
            ),
        ),
    )
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[submit]))
        ]
    )

    class _LLM:
        def __init__(self, **kwargs):
            pass

        def _get_completion_with_tools(self, *args, **kwargs):
            return response

    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", _LLM)

    assert _run_smart_agent("approved reviews", schema, lambda *a, **k: []) == [
        {
            "field": "status",
            "property_id": "annotation:status",
            "operator": "is",
            "value": "Approved",
        }
    ]


# --- One evidence read for the fields of a turn --------------------------------------


def _selector_capturing(monkeypatch, *, metadata):
    """Stand in for the selector: records each construction's kwargs and
    returns a read with ``metadata`` that holds one value."""
    built = []

    class _Selector:
        def __init__(self, **kwargs):
            built.append(kwargs)

        def read_values(self, *args, **kwargs):
            return AttributeValueRead(
                rows=(AttributeValueRow("Aprobado", "string", 7),),
                metadata=metadata,
            )

    monkeypatch.setattr(
        "tracer.services.clickhouse.attribute_reads.AttributeReadSelector",
        _Selector,
    )
    return built


def test_a_collecting_fetch_hands_the_selector_the_sink_and_refuses_nothing(
    monkeypatch,
):
    # Fails where the sink is not handed to the selector, or where an
    # incomplete read is refused in the collecting pass (the read that follows
    # says so).
    built = _selector_capturing(
        monkeypatch,
        metadata=_attribute_metadata(complete=False, error_code="sample_limit"),
    )
    sink: set = set()

    values = _fetch_trace_field_values(
        [PROJECT_ID],
        "final_status",
        "custom_attribute",
        search_query="apro",
        deadline=ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS),
        recording_memo={},
        recording_keys_sink=sink,
    )

    assert values == []
    (kwargs,) = built
    assert kwargs["recording_keys_sink"] is sink


def test_a_collecting_fetch_reads_nothing_without_the_callers_wall_and_memo(
    monkeypatch,
):
    # The union pass is only with a caller deadline (and the request's memo):
    # no selector is built on the path with none, nor for a system metric.
    built = _selector_capturing(
        monkeypatch, metadata=_attribute_metadata(complete=True)
    )
    deadline = ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS)

    for kwargs in (
        {"recording_memo": {}},
        {"deadline": deadline},
        {"deadline": deadline, "recording_memo": {}, "metric_type": "system_metric"},
    ):
        metric_type = kwargs.pop("metric_type", "custom_attribute")
        assert (
            _fetch_trace_field_values(
                [PROJECT_ID],
                "final_status",
                metric_type,
                search_query="apro",
                recording_keys_sink=set(),
                **kwargs,
            )
            == []
        )

    assert built == []


def test_a_fetch_with_no_sink_hands_the_selector_none(monkeypatch):
    # The read that follows the union read is the one it was: no sink.
    built = _selector_capturing(
        monkeypatch, metadata=_attribute_metadata(complete=True)
    )

    assert _fetch_trace_field_values(
        [PROJECT_ID],
        "final_status",
        "custom_attribute",
        search_query="apro",
        deadline=ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS),
        recording_memo={},
    ) == ["Aprobado"]
    (kwargs,) = built
    assert "recording_keys_sink" not in kwargs


class _UnionRead:
    """Stands in for the collecting fetch and the evidence read of the union
    read. Each field adds its keys to the sink; ``evidence`` records what the
    one evidence read was asked."""

    def __init__(self, monkeypatch, keys_by_field, *, error=None):
        from tracer.services import simulation_recordings

        self.fetched = []
        self.evidence = []
        self.memo: dict = {}
        keys_by_field = dict(keys_by_field)

        def fetch(project_ids, metric_name, metric_type, **kwargs):
            self.fetched.append((metric_name, metric_type, kwargs["search_query"]))
            kwargs["recording_keys_sink"].update(keys_by_field.get(metric_name, ()))
            return []

        def read_trace_evidence(keys, *, execute, deadline, memo):
            self.evidence.append(
                {
                    "keys": list(keys),
                    "execute": execute,
                    "deadline": deadline,
                    "memo": memo,
                }
            )
            if error is not None:
                raise error

        monkeypatch.setattr(ai_filter, "_fetch_trace_field_values", fetch)
        monkeypatch.setattr(
            simulation_recordings, "read_trace_evidence", read_trace_evidence
        )
        self.recordings = simulation_recordings


def _union(reads, *, deadline, memo, monkeypatch, keys_by_field, error=None):
    fake = _UnionRead(monkeypatch, keys_by_field, error=error)
    ai_filter._read_union_recording_evidence(
        [PROJECT_ID],
        reads,
        deadline=deadline,
        organization=None,
        recording_memo=memo,
    )
    return fake


TWO_ATTRIBUTES = [
    ("final_status", "custom_attribute", "apro"),
    ("review_status", "custom_attribute", "apro"),
]
KEYS = {
    "final_status": {("p", "t1"), ("p", "t2")},
    "review_status": {("p", "t2"), ("p", "t3")},
}


def test_the_union_read_sends_one_evidence_read_over_every_fields_keys(monkeypatch):
    # Fails where each field reads its own keys (two reads), or the union is not
    # read into the request's memo with the evidence executor.
    memo: dict = {}
    deadline = ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS)

    fake = _union(
        TWO_ATTRIBUTES,
        deadline=deadline,
        memo=memo,
        monkeypatch=monkeypatch,
        keys_by_field=KEYS,
    )

    assert [read[0] for read in fake.fetched] == ["final_status", "review_status"]
    (read,) = fake.evidence
    assert read["keys"] == [("p", "t1"), ("p", "t2"), ("p", "t3")]
    assert read["memo"] is memo
    assert read["execute"] is fake.recordings.evidence_execute
    # What is left of the request wall less the reserve, never more.
    assert (
        0
        < read["deadline"].total_ms
        <= ai_filter.SMART_FILTER_REQUEST_WALL_MS
        - ai_filter.SMART_FILTER_RECORDING_CHECK_RESERVE_MS
    )


def test_a_failed_union_read_refuses_the_request_as_unavailable(monkeypatch):
    from tracer.services import simulation_recordings

    for error in (
        simulation_recordings.TraceEvidenceUnavailable("unavailable"),
        simulation_recordings.RecordingLookupUnavailable("lookup"),
    ):
        with pytest.raises(SmartFilterGroundingError) as refusal:
            _union(
                TWO_ATTRIBUTES,
                deadline=ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS),
                memo={},
                monkeypatch=monkeypatch,
                keys_by_field=KEYS,
                error=error,
            )
        assert refusal.value.status_code == 503
        assert refusal.value.code == "ai_filter_grounding_unavailable"


def test_the_union_read_is_unavailable_where_the_wall_leaves_less_than_the_floor(
    monkeypatch,
):
    # The request wall is spent but for the reserve and a few ms: no read.
    reserve = ai_filter.SMART_FILTER_RECORDING_CHECK_RESERVE_MS
    deadline = ReadDeadline.start(reserve + 5)
    fake = _UnionRead(monkeypatch, KEYS)

    with pytest.raises(SmartFilterGroundingError) as refusal:
        ai_filter._read_union_recording_evidence(
            [PROJECT_ID],
            TWO_ATTRIBUTES,
            deadline=deadline,
            organization=None,
            recording_memo={},
        )
    assert refusal.value.code == "ai_filter_grounding_unavailable"
    assert fake.evidence == []


def test_the_union_read_is_left_out_where_it_would_not_save_a_statement(monkeypatch):
    deadline = ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS)
    cases = {
        # One custom attribute, the same one twice, or one beside a system
        # metric: no second statement to save.
        "one": [TWO_ATTRIBUTES[0]],
        "same": [TWO_ATTRIBUTES[0], TWO_ATTRIBUTES[0]],
        "system": [TWO_ATTRIBUTES[0], ("model", "system_metric", "gpt")],
    }
    for name, reads in cases.items():
        fake = _union(
            reads,
            deadline=deadline,
            memo={},
            monkeypatch=monkeypatch,
            keys_by_field=KEYS,
        )
        assert fake.fetched == [], name
        assert fake.evidence == [], name
    # No caller wall, or no memo: the path of the stub, unchanged.
    for wall, memo in ((None, {}), (deadline, None)):
        fake = _union(
            TWO_ATTRIBUTES,
            deadline=wall,
            memo=memo,
            monkeypatch=monkeypatch,
            keys_by_field=KEYS,
        )
        assert fake.fetched == []
        assert fake.evidence == []


def test_the_union_read_reads_nothing_where_no_field_would_read_evidence(
    monkeypatch,
):
    fake = _union(
        TWO_ATTRIBUTES,
        deadline=ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS),
        memo={},
        monkeypatch=monkeypatch,
        keys_by_field={},
    )

    assert len(fake.fetched) == 2
    assert fake.evidence == []


def _union_in_organization(monkeypatch, organization_has_calls):
    from simulate.utils import recording_visibility

    monkeypatch.setattr(
        recording_visibility, "organization_has_calls", organization_has_calls
    )
    fake = _UnionRead(monkeypatch, KEYS)
    ai_filter._read_union_recording_evidence(
        [PROJECT_ID],
        TWO_ATTRIBUTES,
        deadline=ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS),
        organization=SimpleNamespace(id="organization"),
        recording_memo=fake.memo,
    )
    return fake


def test_the_union_read_collects_nothing_in_an_organization_with_no_run(
    monkeypatch,
):
    # Fails where the fields are collected whatever the organization holds:
    # with no run or hosted job a field's check reads evidence only where a
    # value names a link, so each field reads its own, none twice.
    asked = []

    def no_run(organization, memo=None):
        asked.append(memo)
        return False

    fake = _union_in_organization(monkeypatch, no_run)

    assert fake.fetched == []
    assert fake.evidence == []
    # Asked once, with the request's memo, where a field's own check finds it.
    (memo,) = asked
    assert memo is fake.memo


def test_the_union_read_collects_where_the_organization_has_a_run(monkeypatch):
    # Fails where the collecting is left out for an organization with a run:
    # its fields are collected and their evidence read in one statement.
    fake = _union_in_organization(monkeypatch, lambda organization, memo=None: True)

    assert [read[0] for read in fake.fetched] == ["final_status", "review_status"]
    (read,) = fake.evidence
    assert read["keys"] == [("p", "t1"), ("p", "t2"), ("p", "t3")]


def test_the_union_read_is_left_out_where_the_organization_lookup_fails(
    monkeypatch,
):
    # A failed lookup refuses nothing here: the union is left out, and each
    # field's own check asks it again and refuses where it needs a verdict.
    from tracer.services import simulation_recordings

    def lookup_fails(organization, memo=None):
        raise simulation_recordings.RecordingLookupUnavailable("lookup")

    fake = _union_in_organization(monkeypatch, lookup_fails)

    assert fake.fetched == []
    assert fake.evidence == []


def test_a_collecting_read_that_fails_is_left_to_the_read_that_follows(monkeypatch):
    # A field whose collecting read raises adds no keys and refuses nothing
    # here; the other field's keys are still read.
    from tracer.services import simulation_recordings

    evidence = []

    def fetch(project_ids, metric_name, metric_type, **kwargs):
        if metric_name == "final_status":
            raise SmartFilterGroundingError(
                status_code=503,
                code="ai_filter_grounding_unavailable",
                public_message="unavailable",
            )
        kwargs["recording_keys_sink"].update(KEYS[metric_name])
        return []

    monkeypatch.setattr(ai_filter, "_fetch_trace_field_values", fetch)
    monkeypatch.setattr(
        simulation_recordings,
        "read_trace_evidence",
        lambda keys, **kwargs: evidence.append(list(keys)),
    )

    ai_filter._read_union_recording_evidence(
        [PROJECT_ID],
        TWO_ATTRIBUTES,
        deadline=ReadDeadline.start(ai_filter.SMART_FILTER_REQUEST_WALL_MS),
        organization=None,
        recording_memo={},
    )

    assert evidence == [[("p", "t2"), ("p", "t3")]]


def _tool_call(call_id, name, **arguments):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


def _lookup(call_id, field_id, search_query):
    return _tool_call(
        call_id, "get_field_values", field_id=field_id, search_query=search_query
    )


def _turn(*tool_calls):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="", tool_calls=tool_calls))
        ]
    )


class _Recorded(ai_filter._ValueFetcher):
    """A fetcher that records the order of its prepare and fetches."""

    def __init__(self, events):
        self.events = events
        super().__init__(self._fetch_one, self._prepare_all)

    def _fetch_one(self, property_id, *, search_query):
        self.events.append(("fetch", property_id, search_query))
        return ["v"]

    def _prepare_all(self, asked):
        self.events.append(("prepare", list(asked)))


def _run_agent_over(monkeypatch, turns, fetch_values):
    class _LLM:
        def __init__(self, **kwargs):
            self.turns = iter(turns)

        def _get_completion_with_tools(self, *args, **kwargs):
            return next(self.turns)

    monkeypatch.setattr("agentic_eval.core.llm.llm.LLM", _LLM)
    schema = [
        {"field": "alpha", "type": "string"},
        {"field": "beta", "type": "string"},
        {"field": "gamma", "type": "string", "choices": ["x"]},
    ]
    return _run_smart_agent("find it", schema, fetch_values)


SUBMIT = _tool_call("submit", "submit_filter", filters=[])


def test_the_agent_prepares_the_lookups_of_a_turn_together_before_reading_them(
    monkeypatch,
):
    # Fails where the agent never prepares (the fields are read one by one, each
    # sending its own evidence statement), or prepares after a read.
    events: list = []

    _run_agent_over(
        monkeypatch,
        [
            _turn(
                _lookup("1", "alpha", "a"),
                _lookup("2", "beta", "b"),
                # The same lookup again, and one answered from the field's
                # configured choices: neither is prepared.
                _lookup("3", "alpha", "a"),
                _lookup("4", "gamma", "x"),
            ),
            _turn(SUBMIT),
        ],
        _Recorded(events),
    )

    assert events[0] == ("prepare", [("alpha", "a"), ("beta", "b")])
    assert [event[0] for event in events] == ["prepare", "fetch", "fetch", "fetch"]


def test_the_agent_prepares_nothing_for_a_turn_that_asks_for_one_lookup(
    monkeypatch,
):
    events: list = []

    _run_agent_over(
        monkeypatch,
        [_turn(_lookup("1", "alpha", "a")), _turn(SUBMIT)],
        _Recorded(events),
    )

    assert events == [("fetch", "alpha", "a")]


def test_the_agent_reads_with_a_plain_fetcher_as_before(monkeypatch):
    fetched: list = []

    def fetch(property_id, *, search_query):
        fetched.append((property_id, search_query))
        return ["v"]

    _run_agent_over(
        monkeypatch,
        [_turn(_lookup("1", "alpha", "a"), _lookup("2", "beta", "b")), _turn(SUBMIT)],
        fetch,
    )

    assert fetched == [("alpha", "a"), ("beta", "b")]
