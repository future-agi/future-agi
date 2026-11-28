"""Unit proof of the logical-content SQL wiring (RD-6, RD-7, RD-11, RD-13).

Each case pins the read state, so nothing here probes ClickHouse:

- NOT_READY compiles exactly the dev SQL (frozen literals, not SQL produced
  by the code under test);
- READY substitutes the logical text and lengths, and refuses what has no
  exact logical SQL (session message filters, content sorts, promoted
  attribute values) instead of comparing previews;
- KILLED refuses content but still reads lengths from the envelope;
- the promoted-attribute readers restore and hide only the exact sentinels.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import Error as ClickHouseError
from clickhouse_driver.errors import ServerException

from tracer.services.clickhouse.query_builders import latest_filter_predicates
from tracer.services.clickhouse.v2 import span_reader, trajectory_sql
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
    rewrite_v1_sql_to_v2,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    SENTINEL_PROMOTED_INPUT_JSON,
    SENTINEL_PROMOTED_INPUT_KEY,
    SENTINEL_PROMOTED_OUTPUT_KEY,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    pinned_read_state,
    restore_promoted_attributes,
    restore_promoted_in_attributes_extra,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY
KILLED = TrajectoryReadState.KILLED


def _filter(column, op, value, *, kind="text"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _translate(state, *filters, project_id=PROJECT_ID):
    with pinned_read_state(state):
        builder = ClickHouseFilterBuilderV2(
            project_id=project_id,
            query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
        )
        return builder.translate(list(filters))


def _sort(state, column):
    with pinned_read_state(state):
        return ClickHouseFilterBuilderV2(project_id=PROJECT_ID).translate_sort(
            [{"column_id": column, "direction": "desc"}]
        )


# --------------------------------------------------------------------------- #
# NOT_READY: the dev SQL, byte for byte
# --------------------------------------------------------------------------- #
def test_flag_off_filter_sql_unchanged():
    frozen = {
        ("input", "contains", "abc", "text"): (
            "positionUTF8(toString(input), toString(%(col_1)s)) > 0"
        ),
        ("output", "not_contains", "abc", "text"): (
            "positionUTF8(toString(output), toString(%(col_1)s)) = 0"
        ),
        ("input", "equals", "abc", "text"): "input = %(col_1)s",
        ("output", "starts_with", "abc", "text"): (
            "startsWith(toString(output), toString(%(col_1)s))"
        ),
        ("first_message", "contains", "abc", "text"): (
            "positionUTF8(toString(first_message), toString(%(col_1)s)) > 0"
        ),
        ("input_length", "greater_than", 5, "number"): "input_length > %(col_1)s",
        ("output_length", "less_than", 5, "number"): "output_length < %(col_1)s",
    }
    for (column, op, value, kind), sql in frozen.items():
        where, params = _translate(NOT_READY, _filter(column, op, value, kind=kind))
        assert where == sql, column
        assert params == {"col_1": value}
    assert _sort(NOT_READY, "input_length") == "ORDER BY input_length DESC"
    assert _sort(NOT_READY, "input") == "ORDER BY input DESC"


# --------------------------------------------------------------------------- #
# READY: logical text and lengths
# --------------------------------------------------------------------------- #
def test_ready_content_filter_reads_logical_relation():
    where, params = _translate(READY, _filter("input", "contains", "abc"))
    # One predicate: the inline column for inline rows, the rebuilt text for
    # compacted rows, both with the same literal operation.
    assert where.startswith("if(")
    assert "positionUTF8(toString(input), toString(%(col_1)s)) > 0" in where
    assert "positionUTF8(toString(lc_text), toString(%(col_2)s)) > 0" in where
    assert params == {"col_1": "abc", "col_2": "abc"}
    assert "FROM trajectory_items" in where
    assert "argMax(content, persisted_at)" in where
    assert "PREWHERE project_id = %(project_id)s" in where
    assert trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE in where
    assert trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE in where
    # The key is the row's own pointer data, never its span id or version.
    assert "JSONExtractString(payload_envelope, 'in', 'x'))" in where
    assert "_version" not in where


def test_ready_output_filter_uses_output_template_without_tools():
    where, _params = _translate(READY, _filter("output", "equals", "abc"))
    assert "output_item_hashes AS lc_hashes" in where
    assert "emptyArrayString() AS lc_tools" in where
    assert "'out', 'x'" in where


@pytest.mark.parametrize("state", [READY, KILLED])
def test_length_filter_and_sort_read_envelope_il(state):
    where, params = _translate(
        state, _filter("input_length", "greater_than", 5, kind="number")
    )
    assert "JSONExtractUInt(payload_envelope, 'in', 'il')" in where
    assert "toUInt64(input_length)" in where
    assert where.endswith("> %(col_1)s")
    assert params == {"col_1": 5}
    order = _sort(state, "output_length")
    assert order.startswith("ORDER BY (if(")
    assert "JSONExtractUInt(payload_envelope, 'out', 'il')" in order
    assert order.endswith(" DESC")


def test_emptiness_filters_stay_on_the_stored_column():
    for op, sql in (
        ("is_null", "(input IS NULL OR input = '')"),
        ("is_not_null", "(input IS NOT NULL AND input != '')"),
    ):
        assert _translate(READY, _filter("input", op, None))[0] == sql


def test_killed_content_filter_refuses():
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _translate(KILLED, _filter("input", "contains", "abc"))
    assert caught.value.code == "kill_switch"


def test_ready_refuses_what_has_no_logical_sql():
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _translate(READY, _filter("first_message", "contains", "abc"))
    assert caught.value.code == "logical_session_message_unsupported"
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _sort(READY, "input")
    assert caught.value.code == "logical_sort_unsupported"
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _translate(READY, _filter("input", "contains", "abc"), project_id=None)
    assert caught.value.code == "logical_content_unscoped"


def test_logical_sql_survives_the_v2_rewrite():
    """The v2 compiler rewrites legacy names in every fragment it returns;
    the logical SQL names only CH25 columns, so the rewrite is a no-op."""
    predicate = trajectory_sql.logical_text_predicate(
        trajectory_sql.INPUT_SIDE,
        lambda e: f"{e} = %(col_1)s",
        project_sql="project_id = %(project_id)s",
    )
    for sql in (
        predicate,
        trajectory_sql.logical_length_sql(trajectory_sql.OUTPUT_SIDE),
        trajectory_sql.logical_extra_keys_sql(),
    ):
        assert rewrite_v1_sql_to_v2(sql) == sql


# --------------------------------------------------------------------------- #
# Failure mapping
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("marker", "code"),
    sorted(trajectory_sql.LOGICAL_CONTENT_ERROR_CODES.items()),
)
def test_query_service_maps_logical_content_marker_to_typed_503(marker, code):
    from tracer.services.clickhouse.query_service import AnalyticsQueryService

    class _Client:
        server_enforced_readonly = False
        server_profile_locked = False

        def execute_read_with_progress(self, *_args, **_kwargs):
            raise ServerException(f"{marker}: while executing throwIf", code=395)

    service = AnalyticsQueryService(ch_client=_Client())
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        service.execute_ch_query("SELECT 1", {})
    assert caught.value.code == code


def test_other_clickhouse_errors_are_not_reinterpreted():
    assert trajectory_sql.logical_content_error(ClickHouseError("boom")) is None


# --------------------------------------------------------------------------- #
# RD-13: promoted attributes
# --------------------------------------------------------------------------- #
def test_refuse_promoted_attribute_sql_only_for_promoted_or_sentinel_keys():
    for key in ("input.value", "gen_ai.output.messages", SENTINEL_PROMOTED_INPUT_KEY):
        with pytest.raises(TrajectoryHydrationUnavailable):
            trajectory_sql.refuse_promoted_attribute_sql(key, surface="t", state=READY)
        with pytest.raises(TrajectoryHydrationUnavailable):
            trajectory_sql.refuse_promoted_attribute_sql(
                ["custom.key", key], surface="t", state=KILLED
            )
        trajectory_sql.refuse_promoted_attribute_sql(key, surface="t", state=NOT_READY)
    trajectory_sql.refuse_promoted_attribute_sql("custom.key", surface="t", state=READY)


@pytest.mark.parametrize("kind,value", [("array", ["a"]), ("map", {"k": "v"})])
def test_json_attribute_filter_on_promoted_key_refuses_while_ready(kind, value):
    item = {
        "column_id": "input.value",
        "property_id": "custom_attribute:input.value",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": "contains",
            "filter_value": value,
        },
    }
    with pinned_read_state(NOT_READY):
        sql, _params = latest_filter_predicates.compile_span_attribute_row_predicate(
            item
        )
        assert "JSON" in sql
    with pinned_read_state(READY), pytest.raises(TrajectoryHydrationUnavailable):
        latest_filter_predicates.compile_span_attribute_row_predicate(item)
    # Any other key compiles without consulting the read state.
    other = {**item, "column_id": "company_id"}
    with pinned_read_state(READY):
        latest_filter_predicates.compile_span_attribute_row_predicate(other)


def _compacted_extra():
    return {
        "keep": 1,
        SENTINEL_PROMOTED_INPUT_KEY: "input.value",
        SENTINEL_PROMOTED_INPUT_JSON: True,
        SENTINEL_PROMOTED_OUTPUT_KEY: "output.value",
    }


def test_items_v1_row_hides_exact_four_and_restores_from_content():
    attrs = restore_promoted_attributes(
        _compacted_extra(),
        span_input='{"a":1}',
        span_output="answer",
        enabled=True,
        payload_encoding="items_v1",
    )
    assert attrs == {"keep": 1, "input.value": {"a": 1}, "output.value": "answer"}


def test_inline_row_with_phase0_sentinels_restores_input_value():
    """A collector started with FI_COMPACT_SPAN_ATTRS before the store wrote
    sentinels on inline rows; the inline column is the full content."""
    attrs = restore_promoted_attributes(
        _compacted_extra(),
        span_input='{"a":1}',
        span_output="answer",
        enabled=True,
        payload_encoding="inline",
    )
    assert attrs == {"keep": 1, "input.value": {"a": 1}, "output.value": "answer"}


@pytest.mark.parametrize(
    "customer",
    [
        {SENTINEL_PROMOTED_INPUT_KEY: "my own value"},
        {SENTINEL_PROMOTED_INPUT_KEY: "input.value", "input.value": "kept"},
        {SENTINEL_PROMOTED_INPUT_JSON: "yes"},
        {SENTINEL_PROMOTED_OUTPUT_KEY: "input.value"},
    ],
)
def test_legacy_row_customer_sentinel_key_kept(customer):
    raw = json.dumps({"other": "x", **customer})
    for encoding in ("inline", None):
        assert (
            restore_promoted_in_attributes_extra(
                raw,
                span_input="in",
                span_output="out",
                enabled=True,
                payload_encoding=encoding,
            )
            is raw
        )


def test_unknown_encoding_hides_collector_sentinels_and_restores_nothing():
    """A caller that did not read the encoding may hold a preview: the
    promoted attribute is left absent rather than rebuilt from it."""
    with pinned_read_state(READY):
        attrs = span_reader.merge_span_attributes(
            {}, {}, {}, json.dumps(_compacted_extra()), span_input="preview"
        )
    assert attrs == {"keep": 1}


def test_chspan_attribute_helpers_pass_the_row_encoding():
    span = SimpleNamespace(
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        attributes_extra=json.dumps(_compacted_extra()),
        input='{"a":1}',
        output="answer",
        payload_encoding="items_v1",
    )
    with pinned_read_state(READY):
        assert span_reader._ch_span_attributes(span) == {
            "keep": 1,
            "input.value": {"a": 1},
            "output.value": "answer",
        }


# --------------------------------------------------------------------------- #
# RD-11 / RD-13: Insights evidence and the voice call list
# --------------------------------------------------------------------------- #
def test_evidence_identity_chars_use_logical_lengths_only_once_readable():
    from ee.agenthub.insights.evidence import EvidenceQueryBuilder

    builder = EvidenceQueryBuilder(project_id=PROJECT_ID)
    with pinned_read_state(NOT_READY):
        dev, _ = builder.identity_query(["t1"], limit=10)
    assert "argMax(input_length, _version) AS input_chars" in dev
    assert "argMax(output_length, _version) AS output_chars" in dev
    assert "payload_envelope" not in dev
    for state in (READY, KILLED):
        with pinned_read_state(state):
            sql, _ = builder.identity_query(["t1"], limit=10)
        assert "JSONExtractUInt(payload_envelope, 'in', 'il')" in sql
        assert "JSONExtractUInt(payload_envelope, 'out', 'il')" in sql
        assert f"'{SENTINEL_PROMOTED_INPUT_KEY}') = 'input.value'" in sql
        assert "argMax(input_length, _version) AS input_chars" not in sql


def test_evidence_extra_rest_hides_sentinels_only_with_pointers():
    from ee.agenthub.insights.evidence import EvidenceQueryBuilder
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        PhysicalSpanIdentity,
    )

    identity = PhysicalSpanIdentity(
        project_id=PROJECT_ID,
        trace_id="t1",
        span_id="s1",
        start_time=datetime(2026, 11, 20, tzinfo=UTC),
    )
    builder = EvidenceQueryBuilder(project_id=PROJECT_ID)
    with pinned_read_state(NOT_READY):
        dev, _ = builder.content_query([identity], heavy_chars=100, status_chars=10)
    assert SENTINEL_PROMOTED_INPUT_KEY not in dev
    with pinned_read_state(READY):
        sql, _ = builder.content_query([identity], heavy_chars=100, status_chars=10)
    assert f"AND kv.1 IN ('{SENTINEL_PROMOTED_INPUT_KEY}'" in sql
    assert "latest_payload_encoding = 'items_v1'" in sql


def test_voice_call_list_hides_sentinels_only_on_items_v1_rows():
    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
        _VoiceTraceReplayBuilder,
    )

    builder = _VoiceTraceReplayBuilder.__new__(_VoiceTraceReplayBuilder)
    with pinned_read_state(NOT_READY):
        dev = {alias: expr for expr, alias in builder._root_replay_content_fields()}[
            "span_attributes"
        ]
    assert "arrayFilter(kv -> kv.1 != 'call_logs', " in dev
    with pinned_read_state(READY):
        ready = {alias: expr for expr, alias in builder._root_replay_content_fields()}[
            "span_attributes"
        ]
    assert "payload_encoding = 'items_v1'" in ready
    assert SENTINEL_PROMOTED_OUTPUT_KEY in ready


# --------------------------------------------------------------------------- #
# Each refusal site refuses a promoted key or sentinel only while readable,
# before any statement runs, and the API answers it with the typed 503.
# --------------------------------------------------------------------------- #
def _refusal_sites():
    from unittest.mock import MagicMock

    from tracer.services.clickhouse.attribute_reads import AttributeReadSelector
    from tracer.services.clickhouse.exact_attribute_detail import (
        read_exact_attribute_detail,
    )
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )
    from tracer.services.eval_tasks.sampling.query import SamplingQuery
    from tracer.services.users_list_manager import _users_attr_enrichment_query

    executor = MagicMock()
    return executor, {
        "attribute_values": lambda key: AttributeReadSelector(executor).read_values(
            [PROJECT_ID], key
        ),
        "attribute_value_cursor": lambda key: AttributeReadSelector(
            executor
        ).read_value_cursor_page(
            [PROJECT_ID],
            key,
            page_size=10,
            window_start=datetime(2026, 11, 1, tzinfo=UTC),
            window_end=datetime(2026, 11, 2, tzinfo=UTC),
        ),
        "exact_attribute_detail": lambda key: read_exact_attribute_detail(
            project_id=PROJECT_ID, attribute_key=key, executor=executor
        ),
        "trace_attribute_columns": lambda key: TraceListQueryBuilderV2(
            project_id=PROJECT_ID
        ).build_span_attributes_query(["t1"], [key]),
        "users_attribute_columns": lambda key: _users_attr_enrichment_query(
            project_id=PROJECT_ID, attribute_keys=[key]
        ),
        "eval_task_sampling": lambda key: SamplingQuery.__new__(
            SamplingQuery
        ).attribute({"key": key, "source": "span"}),
    }


@pytest.mark.parametrize(
    "site",
    [
        "attribute_values",
        "attribute_value_cursor",
        "exact_attribute_detail",
        "trace_attribute_columns",
        "users_attribute_columns",
        "eval_task_sampling",
    ],
)
@pytest.mark.parametrize("key", ["input.value", SENTINEL_PROMOTED_OUTPUT_KEY])
def test_promoted_attribute_refusal_sites(site, key):
    executor, sites = _refusal_sites()
    with (
        pinned_read_state(READY),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        sites[site](key)
    assert caught.value.code == f"logical_attribute_unsupported:{site}"
    executor.execute.assert_not_called()


def test_trajectory_read_unavailable_is_a_typed_503():
    from rest_framework import status

    from accounts.authentication import custom_exception_handler

    response = custom_exception_handler(
        TrajectoryHydrationUnavailable("logical_content_unavailable"), context={}
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["code"] == "service_unavailable"


def test_dashboard_maps_trajectory_refusals_to_read_unavailable():
    from tracer.views.dashboard import _dashboard_api_read_unavailable

    assert _dashboard_api_read_unavailable(
        TrajectoryHydrationUnavailable("logical_attribute_unsupported:x")
    )


@pytest.mark.parametrize("op", ["contains", "equals"])
def test_graph_session_message_filter_refuses_while_ready(op):
    from tracer.services.clickhouse.exact_graph_reads import _session_having_clause

    item = _filter("first_message", op, "abc")
    with pinned_read_state(NOT_READY):
        assert "first_message" in _session_having_clause([item], {})
    with pinned_read_state(READY), pytest.raises(TrajectoryHydrationUnavailable):
        _session_having_clause([item], {})
    with pinned_read_state(READY):
        empty = _filter("first_message", "is_not_null", None)
        assert _session_having_clause([empty], {}) == (
            "(first_message IS NOT NULL AND first_message != '')"
        )
