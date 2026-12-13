"""Unit proof of the logical-content SQL wiring (RD-6, RD-7, RD-11, RD-13).

Each case pins the read state, so nothing here probes ClickHouse:

- NOT_READY compiles exactly the dev SQL (frozen literals, not SQL produced
  by the code under test);
- READY substitutes the logical text and lengths, and refuses what has no
  exact logical SQL (session message filters, content sorts, promoted
  attribute values) instead of comparing previews;
- KILLED refuses content but still reads lengths from the envelope;
- the promoted-attribute readers restore and hide only the exact sentinels;
- a project scope with no compacted row keeps the dev SQL in every state.

The scope probe is pinned too (``pinned_compacted_scope``): compacted unless
a case pins it otherwise or drives the probe itself.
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


@pytest.fixture(autouse=True)
def _compacted_scope():
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_sql.reset_compacted_scope_cache()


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
    assert where.startswith("((if(")
    assert "positionUTF8(toString(input), toString(%(col_1)s)) > 0" in where
    assert "positionUTF8(toString(lc_text), toString(%(col_2)s)) > 0" in where
    assert params == {"col_1": "abc", "col_2": "abc"}
    assert "FROM trajectory_items" in where
    assert "argMax(content, persisted_at)" in where
    assert (
        "PREWHERE (project_id = %(project_id)s) AND payload_encoding = 'items_v1'"
        in where
    )
    assert trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE in where
    assert trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE in where
    # The key is the row's own pointer data, never its span id or version.
    assert (
        "(project_id, JSONExtractString(payload_envelope, 'in', 'x'), toUInt8(0))"
        in (where)
    )
    assert "_version" not in where


def test_ready_content_filter_fails_per_row_not_per_scope():
    """The relation labels keys and never throws; the two markers are raised
    by ``throwIf`` terms on the outer row, so a compacted row outside the
    statement's scan cannot fail it. Every membership test reuses one
    identical subquery (one set)."""
    where, _params = _translate(READY, _filter("input", "contains", "abc"))
    assert where.count("throwIf(") == 2
    codes = where[where.index(" IN (SELECT ") + 4 :]
    subquery = codes[: codes.index(")) + throwIf(")]
    assert "throwIf(" not in subquery
    assert where.count(subquery) == 5
    # A non-v2 or otherwise unrebuildable key is code 3; a key the set does
    # not hold is unavailable too, never a silent non-match.
    assert "lc_status = 1, 2, 3)) AS lc_code" in where
    assert where.endswith(f"'{trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE}')) != 0)")


def test_relation_status_only_lag_is_not_yet_visible():
    """Only a valid template that misses items on a fresh span is "not yet
    visible"; an invalid template or a checksum mismatch is unavailable at
    once, as the Python hydrator decides. The length ``il`` is not part of
    the check (``reconstruct_payload`` does not check it either)."""
    sql = trajectory_sql.logical_content_relation_sql(
        trajectory_sql.INPUT_SIDE, project_sql="project_id = %(project_id)s"
    )
    assert "max(lc_pending) = 1, 1, 2) AS lc_status" in sql
    assert (
        "toUInt8(lc_valid = 1 AND lc_missing > 0 AND lc_fresh = 1) AS lc_pending" in sql
    )
    assert "lengthUTF8(lc_rebuilt)" not in sql
    assert "max(lc_fresh) = 1, 1, 2" not in sql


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


def test_non_throwif_error_printing_both_markers_is_not_a_marker():
    """An analyzer error (UNKNOWN_IDENTIFIER, code 47) prints the scope's SQL,
    which holds both marker literals; it must stay a plain error."""
    nyv = trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE
    unavailable = trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE
    text = (
        "DB::Exception: Unknown expression identifier `lc_bogus` in scope "
        f"SELECT ... throwIf(a, '{nyv}') + throwIf(b, '{unavailable}')"
    )
    assert trajectory_sql.logical_content_error(ServerException(text, code=47)) is None
    assert (
        trajectory_sql.logical_content_error(ClickHouseError(f"Code: 47. {text}"))
        is None
    )


def test_marker_is_the_thrown_message_not_a_quoted_literal():
    nyv = trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE
    unavailable = trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE
    text = (
        f"DB::Exception: {unavailable}: while executing 'FUNCTION "
        f"throwIf(and(x, y) :: 3, '{nyv}'_String :: 5) -> throwIf(...)'"
    )
    typed = trajectory_sql.logical_content_error(ServerException(text, code=395))
    assert typed is not None and typed.code == "logical_content_unavailable"
    typed = trajectory_sql.logical_content_error(ClickHouseError(f"Code: 395. {text}"))
    assert typed is not None and typed.code == "logical_content_unavailable"
    # A throwIf error that is not one of ours (only a quoted literal).
    assert (
        trajectory_sql.logical_content_error(
            ServerException(f"DB::Exception: other: '{nyv}'", code=395)
        )
        is None
    )


def test_query_service_reports_marker_failures_with_their_scope(monkeypatch):
    from tracer.services.clickhouse.query_service import AnalyticsQueryService
    from tracer.services.clickhouse.v2 import trajectory_hydration

    reports = []
    monkeypatch.setattr(
        trajectory_hydration,
        "_report_content_unavailable",
        lambda reason, **kw: reports.append((reason, kw)),
    )

    class _Client:
        server_enforced_readonly = False
        server_profile_locked = False

        def execute_read_with_progress(self, *_args, **_kwargs):
            raise ServerException(
                f"{trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE}: while executing",
                code=395,
            )

    service = AnalyticsQueryService(ch_client=_Client())
    with pytest.raises(TrajectoryHydrationUnavailable):
        service.execute_ch_query("SELECT 1", {"project_id": PROJECT_ID})
    assert reports == [
        (
            "logical_content_unavailable",
            {
                "surface": "analytics_query",
                "project_id": PROJECT_ID,
                "span_id": "",
                "side": "",
            },
        )
    ]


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


JSON_FILTER_REFUSAL = "logical_attribute_unsupported:json_attribute_filter"


def _promoted_json_filter(kind="array", value=None):
    return {
        "column_id": "input.value",
        "property_id": "custom_attribute:input.value",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": "contains",
            "filter_value": ["a"] if value is None else value,
        },
    }


def _inline_only_gate(monkeypatch):
    """Answer the scope gate with "no stored items", recording each scope."""
    asked = []

    def _gate(project_ids, *, state=None, probe=None):
        asked.append(trajectory_sql.scope_project_ids(project_ids))
        return False

    monkeypatch.setattr(trajectory_sql, "scope_has_compacted_content", _gate)
    return asked


@pytest.mark.parametrize("kind,value", [("array", ["a"]), ("map", {"k": "v"})])
def test_json_attribute_filter_on_promoted_key_refuses_only_in_a_compacted_scope(
    kind, value, monkeypatch
):
    """The refusal asks about the caller's own project scope: a scope that
    can hold compacted rows refuses, a scope whose projects have no stored
    items keeps the dev SQL, and a missing or empty scope still refuses."""
    compile_row = latest_filter_predicates.compile_span_attribute_row_predicate
    item = _promoted_json_filter(kind, value)
    with pinned_read_state(NOT_READY):
        dev = compile_row(item, project_ids=PROJECT_ID)
    assert "JSON" in dev[0]

    # The module fixture pins the scope gate to "compacted".
    with (
        pinned_read_state(READY),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        compile_row(item, project_ids=PROJECT_ID)
    assert caught.value.code == JSON_FILTER_REFUSAL

    asked = _inline_only_gate(monkeypatch)
    with pinned_read_state(READY):
        assert compile_row(item, project_ids=PROJECT_ID) == dev
        assert compile_row(item, project_ids=[PROJECT_ID]) == dev
        for missing in (None, [], ""):
            with pytest.raises(TrajectoryHydrationUnavailable) as caught:
                compile_row(item, project_ids=missing)
            assert caught.value.code == JSON_FILTER_REFUSAL
        with pytest.raises(TrajectoryHydrationUnavailable):
            compile_row(item)
    assert asked == [frozenset({PROJECT_ID}), frozenset({PROJECT_ID})]

    # Any other key compiles without consulting the read state.
    other = {**item, "column_id": "company_id"}
    with pinned_read_state(READY):
        compile_row(other)


def _json_filter_sites():
    from tracer.selectors.eval_tasks.row_resolver import (
        _trace_any_span_filter_descriptors,
    )
    from tracer.services.clickhouse.list_cursor import snapshot_cursor_supported
    from tracer.services.clickhouse.v2.query_builders.span_list import (
        SpanListQueryBuilderV2,
    )
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )

    compile_graph = latest_filter_predicates.compile_exact_graph_filter_predicates

    def filters():
        return [_promoted_json_filter()]

    return {
        "trace_list": lambda: TraceListQueryBuilderV2(
            project_id=PROJECT_ID, filters=filters()
        ).supports_bounded_filter_scan(),
        "span_list": lambda: SpanListQueryBuilderV2(
            project_id=PROJECT_ID, filters=filters()
        ).supports_bounded_filter_scan(),
        "eval_task_trace_witnesses": lambda: _trace_any_span_filter_descriptors(
            filters(), project_id=PROJECT_ID
        ),
        "list_cursor": lambda: snapshot_cursor_supported(
            filters(), resource="observe_spans", project_ids=PROJECT_ID
        ),
        "exact_graph": lambda: compile_graph(
            filters(), project_id=PROJECT_ID, observe_type="span"
        ),
    }


@pytest.mark.parametrize(
    "site",
    [
        "trace_list",
        "span_list",
        "eval_task_trace_witnesses",
        "list_cursor",
        "exact_graph",
    ],
)
def test_json_attribute_filter_sites_pass_their_project_scope(site, monkeypatch):
    """Each compiler entry point hands its own project scope to the gate, so
    a project without stored items is not refused because another project
    has some."""
    with (
        pinned_read_state(READY),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        _json_filter_sites()[site]()
    assert caught.value.code == JSON_FILTER_REFUSAL

    asked = _inline_only_gate(monkeypatch)
    with pinned_read_state(READY):
        _json_filter_sites()[site]()
    assert asked
    assert set(asked) == {frozenset({PROJECT_ID})}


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
        "eval_task_sampling": lambda key: _sampling_query(SamplingQuery).attribute(
            {"key": key, "source": "span"}
        ),
    }


def _sampling_query(cls):
    query = cls.__new__(cls)
    query.task = SimpleNamespace(project_id=PROJECT_ID)
    # Legacy attribute semantics; __init__ is skipped, so set it here.
    query._span_attrs = None
    return query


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
def test_promoted_attribute_refusal_sites_ask_about_their_own_scope(site, monkeypatch):
    """Each site passes its project scope to the gate, so a project without
    compacted rows is not refused because another project has some."""
    asked = []

    def _gate(project_ids, *, state=None, probe=None):
        asked.append(trajectory_sql.scope_project_ids(project_ids))
        return True

    monkeypatch.setattr(trajectory_sql, "scope_has_compacted_content", _gate)
    _executor, sites = _refusal_sites()
    with (
        pinned_read_state(READY),
        pytest.raises(TrajectoryHydrationUnavailable),
    ):
        sites[site]("input.value")
    assert asked == [frozenset({PROJECT_ID})]


@pytest.mark.parametrize("key", ["input.value", SENTINEL_PROMOTED_OUTPUT_KEY])
def test_sampling_overflow_semantics_refuse_before_resolving(key):
    """Overflow-v1 policies resolve span attributes from attributes_extra
    too, so the refusal must run first: a promoted key or sentinel never
    reaches the overflow expressions while the store is readable."""
    from unittest.mock import MagicMock

    from tracer.services.eval_tasks.sampling.query import SamplingQuery

    query = _sampling_query(SamplingQuery)
    query._span_attrs = MagicMock()
    with (
        pinned_read_state(READY),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        query.attribute({"key": key, "source": "span"})
    assert caught.value.code == "logical_attribute_unsupported:eval_task_sampling"
    query._span_attrs.resolve.assert_not_called()


def test_sampling_overflow_semantics_resolve_other_keys():
    from unittest.mock import MagicMock

    from tracer.services.eval_tasks.sampling.query import SamplingQuery

    query = _sampling_query(SamplingQuery)
    query._span_attrs = MagicMock()
    query._span_attrs.resolve.return_value = ("present", "value")
    with pinned_read_state(READY):
        assert query.attribute({"key": "user.tier", "source": "span"}) == (
            "present",
            "value",
        )
    query._span_attrs.resolve.assert_called_once_with("user.tier")


@pytest.mark.parametrize(
    ("code", "api_code", "retry_after"),
    [
        ("logical_content_not_yet_visible", "service_unavailable", "5"),
        ("items_not_yet_visible", "service_unavailable", "5"),
        ("items_query_failed", "service_unavailable", "30"),
        ("kill_switch", "service_unavailable", "30"),
        ("read_state_probe_failed", "service_unavailable", "30"),
        ("logical_content_unavailable", "trace_content_unsupported", None),
        ("logical_sort_unsupported", "trace_content_unsupported", None),
        ("logical_attribute_unsupported:x", "trace_content_unsupported", None),
        ("logical_content_unscoped", "trace_content_unsupported", None),
        ("items_query_row_cap", "trace_content_unsupported", None),
    ],
)
def test_trajectory_read_unavailable_is_a_typed_503(code, api_code, retry_after):
    """Retryable failures carry Retry-After; deterministic refusals carry a
    code of their own and none, so clients do not retry them."""
    from rest_framework import status

    from accounts.authentication import custom_exception_handler

    response = custom_exception_handler(
        TrajectoryHydrationUnavailable(code), context={}
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["code"] == api_code
    assert response.headers.get("Retry-After") == retry_after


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


# --------------------------------------------------------------------------- #
# Scope gate: a project without compacted rows keeps the dev SQL
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("state", [READY, KILLED])
def test_inline_only_scope_keeps_dev_sql_in_every_state(state):
    """READY is one state for the whole endpoint; a project with no item
    (inline rows only) gets exactly the dev SQL for content filters, sorts
    and session messages, the kill switch included, and no refusal."""
    with trajectory_sql.pinned_compacted_scope(False):
        where, params = _translate(state, _filter("input", "contains", "abc"))
        # The dev predicate, plus a row-local guard that fails a compacted row
        # the gate could not see instead of matching its preview.
        dev = "positionUTF8(toString(input), toString(%(col_1)s)) > 0"
        assert where == trajectory_sql.inline_scope_guard_sql(
            trajectory_sql.INPUT_SIDE, dev
        )
        assert where.startswith(f"((({dev}) + throwIf(")
        assert "trajectory_items" not in where
        assert params == {"col_1": "abc"}
        where, _params = _translate(state, _filter("first_message", "contains", "a"))
        assert where == (
            "positionUTF8(toString(first_message), toString(%(col_1)s)) > 0"
        )
        assert _sort(state, "input") == "ORDER BY input DESC"
        trajectory_sql.refuse_promoted_attribute_sql(
            "input.value", surface="t", state=state, project_ids=[PROJECT_ID]
        )


def test_inline_scope_guard_tells_replica_lag_from_content_that_is_gone():
    """A compacted row in a scope the gate found without items fails the
    statement either way. One with a v2 template written within the fresh
    window (the relation's own lag test) can still be waiting for its items
    on this replica: not yet visible, which is retried. Any other is
    unavailable, which is not. A NULL write time is not fresh, so every
    compacted row meets exactly one of the two markers."""
    side = trajectory_sql.INPUT_SIDE
    window = int(trajectory_sql.FRESH_MISSING_WINDOW.total_seconds())
    compacted = f"(NOT {trajectory_sql.side_is_inline_sql(side, 's')})"
    lagging = (
        "ifNull(toUInt8(isValidJSON(s.payload_envelope) "
        "AND JSONType(s.payload_envelope) = 'Object' "
        "AND JSONExtractInt(s.payload_envelope, 'v') = 2 "
        "AND JSONType(s.payload_envelope, 'in') = 'Object' "
        "AND JSONType(s.payload_envelope, 'in', 'g') = 'Array' "
        f"AND s.created_at >= now64(6, 'UTC') - INTERVAL {window} SECOND), 0)"
    )
    nyv = trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE
    unavailable = trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE

    guard = trajectory_sql.inline_scope_guard_sql(side, "s.input = %(q)s", "s")

    assert guard == (
        "(((s.input = %(q)s)"
        f" + throwIf({compacted} AND {lagging}, '{nyv}')"
        f" + throwIf({compacted} AND NOT {lagging}, '{unavailable}')) != 0)"
    )
    # The window is the one the logical relation uses for lag.
    relation = trajectory_sql.logical_content_relation_sql(
        side, project_sql="project_id = %(project_id)s"
    )
    assert f"INTERVAL {window} SECOND" in relation
    # The guard names only CH25 columns, so the v2 rewrite leaves it alone.
    assert rewrite_v1_sql_to_v2(guard) == guard
    # The value form (session first/last messages) tells the two apart the
    # same way, and its value is the stored column.
    text = trajectory_sql.inline_scope_guard_text_sql(side, "s")
    assert text == (
        f"if((throwIf({compacted} AND {lagging}, '{nyv}')"
        f" + throwIf({compacted} AND NOT {lagging}, '{unavailable}')) = 0,"
        " s.input, '')"
    )
    assert rewrite_v1_sql_to_v2(text) == text
    # Unaliased (the session list's root scan), it reads the row's own write
    # time.
    bare = trajectory_sql.inline_scope_guard_text_sql(side)
    assert f"AND created_at >= now64(6, 'UTC') - INTERVAL {window} SECOND" in bare
    assert bare.endswith(" = 0, input, '')")


def test_killed_compacted_scope_still_refuses_content():
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _translate(KILLED, _filter("input", "contains", "abc"))
    assert caught.value.code == "kill_switch"


def test_filter_builder_gates_on_its_own_project_ids(monkeypatch):
    asked = []

    def _gate(project_ids, *, state=None, probe=None):
        asked.append(trajectory_sql.scope_project_ids(project_ids))
        return False

    monkeypatch.setattr(trajectory_sql, "scope_has_compacted_content", _gate)
    with pinned_read_state(READY):
        builder = ClickHouseFilterBuilderV2(
            project_ids=[PROJECT_ID, "22222222-2222-4222-8222-222222222222"],
            query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
        )
        where, _params = builder.translate([_filter("output", "equals", "x")])
    assert where.startswith("(((output = %(col_1)s) + throwIf((NOT ")
    assert "trajectory_items" not in where
    assert asked == [frozenset({PROJECT_ID, "22222222-2222-4222-8222-222222222222"})]


def test_graph_session_message_filter_gates_on_its_project():
    from tracer.services.clickhouse.exact_graph_reads import _session_having_clause

    item = _filter("first_message", "contains", "abc")
    with pinned_read_state(READY), trajectory_sql.pinned_compacted_scope(False):
        assert "first_message" in _session_having_clause(
            [item], {"project_id": PROJECT_ID}
        )


_DEV_GRAPH_MESSAGES = (
    "argMin(rs.input, rs.start_time) AS first_message",
    "argMax(rs.input, rs.start_time) AS last_message",
)


def _graph_source(state, *filters):
    from tracer.services.clickhouse.exact_graph_reads import (
        _session_aggregate_source_sql,
    )

    with pinned_read_state(state):
        source, _params = _session_aggregate_source_sql(
            project_id=PROJECT_ID,
            filters=list(filters),
            start_date=datetime(2026, 1, 1, tzinfo=UTC),
            end_date=datetime(2026, 1, 2, tzinfo=UTC),
            include_trace_ids=False,
            anchor_by_session_start=True,
        )
    return source


@pytest.mark.parametrize("op", ["contains", "equals", "in"])
def test_graph_session_message_aggregates_not_ready_are_the_dev_sql(op):
    source = _graph_source(NOT_READY, _filter("first_message", op, "abc"))
    for aggregate in _DEV_GRAPH_MESSAGES:
        assert aggregate in source
    assert "payload_encoding" not in source
    assert "payload_envelope" not in source
    assert "throwIf" not in source


@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize("op", ["contains", "not_equals"])
def test_graph_session_message_aggregates_guard_outside_a_compacted_scope(state, op):
    """A message text filter in a scope the gate found without items keeps
    the stored input, but each root the aggregates read fails the statement
    when it is compacted all the same, instead of supplying its preview."""
    guard = trajectory_sql.inline_scope_guard_text_sql(trajectory_sql.INPUT_SIDE, "rs")
    with trajectory_sql.pinned_compacted_scope(False):
        source = _graph_source(state, _filter("last_message", op, "abc"))
    assert f"argMin({guard}, rs.start_time) AS first_message" in source
    assert f"argMax({guard}, rs.start_time) AS last_message" in source
    assert "rs.payload_envelope" in source
    # A root written within the fresh window can be replica lag (retried);
    # an older one is content that is gone.
    assert "rs.created_at >= now64(6, 'UTC')" in source
    assert f"'{trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE}'" in source
    assert f"'{trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE}'" in source
    assert "trajectory_items" not in source
    for aggregate in _DEV_GRAPH_MESSAGES:
        assert aggregate not in source


def test_graph_session_message_emptiness_filter_keeps_the_dev_aggregates():
    """An emptiness check reads a preview exactly; it is never refused and
    never guarded, even in a compacted scope."""
    empty = _filter("first_message", "is_not_null", None)
    for compacted in (True, False):
        with trajectory_sql.pinned_compacted_scope(compacted):
            source = _graph_source(READY, empty)
        for aggregate in _DEV_GRAPH_MESSAGES:
            assert aggregate in source
        assert "throwIf" not in source


def test_graph_session_message_filter_in_a_compacted_scope_still_refuses():
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _graph_source(READY, _filter("first_message", "contains", "abc"))
    assert caught.value.code == "logical_session_message_unsupported"


def _message_filter(op="contains", value="needle"):
    return {
        "column_id": "first_message",
        "filter_config": {
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _session_list_statements(state, *, filters, sort_params=()):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    def builder():
        return SessionListQueryBuilderV2(
            project_id=PROJECT_ID,
            filters=list(filters),
            sort_params=list(sort_params),
            page_number=0,
            page_size=10,
        )

    with pinned_read_state(state):
        return {
            "build": builder().build()[0],
            "count": builder().build_count_query()[0],
            "ids": builder().build_id_query()[0],
            "candidate": builder().build_candidate_page_query()[0],
        }


_FIRST_MESSAGE_SORT = ({"column_id": "first_message", "direction": "asc"},)


@pytest.mark.parametrize(
    ("filters", "sort_params"),
    [((_message_filter(),), ()), ((), _FIRST_MESSAGE_SORT)],
    ids=["filter", "sort"],
)
def test_session_list_message_aggregates_not_ready_are_the_dev_sql(
    filters, sort_params
):
    statements = _session_list_statements(
        NOT_READY, filters=filters, sort_params=sort_params
    )
    for name, sql in statements.items():
        assert "payload_encoding" not in sql, name
        assert "payload_envelope" not in sql, name
        assert "throwIf" not in sql, name
    assert "argMin(input, start_time) AS first_message" in statements["build"]
    assert "argMax(input, start_time) AS last_message" in statements["build"]
    assert "argMax(tuple(input), _version).1 AS latest_input" in statements["candidate"]
    if filters:
        for name in ("count", "ids"):
            assert "argMin(input, start_time) AS first_message" in statements[name]


@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(
    ("filters", "sort_params"),
    [((_message_filter(),), ()), ((), _FIRST_MESSAGE_SORT)],
    ids=["filter", "sort"],
)
def test_session_list_message_aggregates_guard_outside_a_compacted_scope(
    state, filters, sort_params
):
    """A message filter or sort in a scope the gate found without items keeps
    the stored input, guarded on every root the aggregates read: a compacted
    root the gate could not see fails the statement."""
    guard = trajectory_sql.inline_scope_guard_text_sql(trajectory_sql.INPUT_SIDE)
    with trajectory_sql.pinned_compacted_scope(False):
        statements = _session_list_statements(
            state, filters=filters, sort_params=sort_params
        )
    assert f"argMin({guard}, start_time) AS first_message" in statements["build"]
    assert f"argMax({guard}, start_time) AS last_message" in statements["build"]
    assert "rs.payload_encoding AS payload_encoding" in statements["build"]
    assert "rs.payload_envelope AS payload_envelope" in statements["build"]
    # Each root carries its write time, which tells replica lag (retried)
    # from content that is gone.
    assert "rs.created_at AS created_at" in statements["build"]
    nyv = f"'{trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE}'"
    for name in ("build", "candidate"):
        assert nyv in statements[name], name
    assert (
        f"argMax(tuple({guard}), _version).1 AS latest_input" in statements["candidate"]
    )
    # The candidate statement aggregates the latest root's guarded input.
    assert "argMax(tuple(input), _version).1" not in statements["candidate"]
    assert "latest_input AS input" in statements["candidate"]
    if filters:
        for name in ("count", "ids"):
            assert f"argMin({guard}, start_time) AS first_message" in statements[name]
    for name, sql in statements.items():
        assert "trajectory_items" not in sql, name
        if name != "candidate":
            assert "argMin(input, start_time) AS first_message" not in sql, name


def test_session_list_message_emptiness_filter_keeps_the_dev_aggregates():
    empty = _message_filter("is_not_null", None)
    for compacted in (True, False):
        with trajectory_sql.pinned_compacted_scope(compacted):
            statements = _session_list_statements(READY, filters=(empty,))
        assert "argMin(input, start_time) AS first_message" in statements["build"]
        for sql in statements.values():
            assert "throwIf" not in sql


def test_session_list_message_sort_in_a_compacted_scope_still_refuses():
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _session_list_statements(READY, filters=(), sort_params=_FIRST_MESSAGE_SORT)
    assert caught.value.code == "logical_session_message_unsupported"


def _probe(rows=None, error=None):
    from tracer.services.clickhouse.v2.trajectory_hydration import ReadStateProbe

    calls = []

    def run(sql, params, names):
        calls.append((sql, params, names))
        if error is not None:
            raise error
        return list(rows or [])

    return ReadStateProbe("unit", run), calls


def test_scope_probe_never_runs_while_not_ready():
    probe, calls = _probe(error=AssertionError("probed while NOT_READY"))
    token = trajectory_sql._pinned_compacted.set(None)
    try:
        assert not trajectory_sql.scope_has_compacted_content(
            [PROJECT_ID], state=NOT_READY, probe=probe
        )
        assert not trajectory_sql.require_logical_reads_for(
            [PROJECT_ID], state=NOT_READY
        )
    finally:
        trajectory_sql._pinned_compacted.reset(token)
    assert calls == []


def test_scope_probe_reads_trajectory_items_and_caches_positives_only():
    token = trajectory_sql._pinned_compacted.set(None)
    try:
        empty, empty_calls = _probe(rows=[])
        for _ in range(2):
            assert not trajectory_sql.scope_has_compacted_content(
                [PROJECT_ID], state=READY, probe=empty
            )
        assert len(empty_calls) == 2  # negatives are never cached
        sql, params, _names = empty_calls[0]
        assert "FROM trajectory_items" in sql and "LIMIT 1" in sql
        assert params == {"traj_scope_project_ids": (PROJECT_ID,)}

        present, present_calls = _probe(rows=[(1,)])
        for _ in range(2):
            assert trajectory_sql.scope_has_compacted_content(
                PROJECT_ID, state=KILLED, probe=present
            )
        assert len(present_calls) == 1  # positives are cached

        failing, _calls = _probe(error=RuntimeError("down"))
        assert trajectory_sql.scope_has_compacted_content(
            ["33333333-3333-4333-8333-333333333333"], state=READY, probe=failing
        )
        # No scope at all counts as compacted (refuse rather than guess).
        assert trajectory_sql.scope_has_compacted_content(
            None, state=READY, probe=failing
        )
        assert trajectory_sql.scope_has_compacted_content(
            [], state=READY, probe=failing
        )
    finally:
        trajectory_sql._pinned_compacted.reset(token)


# --------------------------------------------------------------------------- #
# Insights evidence: the stored attributes of a compacted span are charged
# --------------------------------------------------------------------------- #
def test_evidence_identity_extra_bytes_add_back_the_promoted_value():
    from ee.agenthub.insights.evidence import EvidenceQueryBuilder

    builder = EvidenceQueryBuilder(project_id=PROJECT_ID)
    with pinned_read_state(NOT_READY):
        dev, _ = builder.identity_query(["t1"], limit=10)
    assert "argMax(length(attributes_extra), _version) AS extra_bytes" in dev
    with pinned_read_state(READY):
        sql, _ = builder.identity_query(["t1"], limit=10)
    assert "argMax(length(attributes_extra) + if(" in sql
    assert f"""+ {len('"input.value":"",')}, 0) + if(""" in sql


def test_evidence_cost_of_compacted_span_keeps_its_stored_attributes():
    """The identity query adds the promoted value back to ``extra_bytes``;
    ``_cost_parts`` takes it out again and charges what is stored."""
    from ee.agenthub.insights.evidence import _cost_parts

    stored, value = 900, 5000
    overhead = len('"input.value":"",')
    compacted = {
        "input_chars": value,
        "input_value_chars": value,
        "output_chars": 10,
        "extra_bytes": stored + value + overhead,
    }
    _fixed, columns, _status, sizes = _cost_parts(compacted)
    assert columns[0] == value
    assert stored in columns
    assert sizes["attributes"] >= stored
    # Before the fix the stored row length alone was sent: nothing charged.
    _fixed, before, _status, before_sizes = _cost_parts(
        {**compacted, "extra_bytes": stored}
    )
    assert 0 in before and stored not in before


def test_evidence_heavy_sql_replacements_fail_loudly_on_drift():
    from ee.agenthub.insights import evidence

    with pytest.raises(RuntimeError):
        evidence._replace_once("SELECT 1", "absent anchor", "x")
    assert "latest_payload_encoding = 'items_v1'" in (
        evidence._CONTENT_HEAVY_DERIVED_TRAJ
    )


def test_voice_call_list_refuses_when_state_unknown(monkeypatch):
    """An unknown read state is not read as NOT_READY: the dev expression
    would show a compacted root's sentinel keys as call attributes and drop
    its promoted input/output with no marker. The probe failure reaches the
    view, which answers 503."""
    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
        _VoiceTraceReplayBuilder,
    )

    def _unknown(*_args, **_kwargs):
        raise TrajectoryHydrationUnavailable("read_state_probe_failed")

    monkeypatch.setattr(trajectory_sql, "logical_lengths_readable", _unknown)
    builder = _VoiceTraceReplayBuilder.__new__(_VoiceTraceReplayBuilder)
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        builder._root_replay_content_fields()
    assert caught.value.code == "read_state_probe_failed"


# --------------------------------------------------------------------------- #
# v1 compiler: no logical rewrite, so content comparisons refuse
# --------------------------------------------------------------------------- #
_V1_CONTENT_FILTERS = (
    ("input", "contains", "abc", "text"),
    ("output", "not_contains", "abc", "text"),
    ("input", "equals", "abc", "text"),
    ("input_length", "greater_than", 5, "number"),
    ("output_length", "less_than", 5, "number"),
)


def _translate_v1(state, *filters, project_id=PROJECT_ID):
    from tracer.services.clickhouse.query_builders.filters import (
        ClickHouseFilterBuilder,
    )

    with pinned_read_state(state):
        builder = ClickHouseFilterBuilder(
            project_id=project_id,
            query_mode=ClickHouseFilterBuilder.QUERY_MODE_SPAN,
        )
        return builder.translate(list(filters))


def test_v1_content_filter_not_ready_is_the_dev_sql_without_a_state_read(
    monkeypatch,
):
    def no_scope_read(*_args, **_kwargs):
        raise AssertionError("NOT_READY must not read the compacted scope")

    monkeypatch.setattr(trajectory_sql, "require_logical_reads_for", no_scope_read)
    frozen = {
        ("input", "contains", "abc", "text"): (
            "positionUTF8(toString(input), toString(%(col_1)s)) > 0"
        ),
        ("output", "not_contains", "abc", "text"): (
            "positionUTF8(toString(output), toString(%(col_1)s)) = 0"
        ),
        ("input", "equals", "abc", "text"): "input = %(col_1)s",
        ("input_length", "greater_than", 5, "number"): "input_length > %(col_1)s",
        ("output_length", "less_than", 5, "number"): "output_length < %(col_1)s",
    }
    for (column, op, value, kind), sql in frozen.items():
        where, params = _translate_v1(NOT_READY, _filter(column, op, value, kind=kind))
        assert where == sql, column
        assert params == {"col_1": value}


@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(("column", "op", "value", "kind"), _V1_CONTENT_FILTERS)
def test_v1_content_filter_in_a_compacted_scope_refuses(state, column, op, value, kind):
    """ "input contains X" through a v1 compiler (RCA cluster filters, the v1
    voice builder's id and count queries) would match the stored preview, the last
    turn of a long conversation: it refuses instead, deterministically."""
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _translate_v1(state, _filter(column, op, value, kind=kind))
    if state is READY:
        assert caught.value.code == "logical_v1_content_filter_unsupported"
        assert not caught.value.retryable
    else:
        # The kill switch serves no item: the same refusal V2 gives.
        assert caught.value.code == "kill_switch"


@pytest.mark.parametrize("column", ["input", "output"])
@pytest.mark.parametrize("op", ["is_null", "is_not_null"])
def test_v1_emptiness_filters_stay_on_the_stored_column(column, op):
    dev = _translate_v1(NOT_READY, _filter(column, op, None))
    assert _translate_v1(READY, _filter(column, op, None)) == dev


@pytest.mark.parametrize(("column", "op", "value", "kind"), _V1_CONTENT_FILTERS)
def test_v1_content_filter_in_an_inline_scope_keeps_the_dev_sql(
    column, op, value, kind
):
    dev = _translate_v1(NOT_READY, _filter(column, op, value, kind=kind))
    with trajectory_sql.pinned_compacted_scope(False):
        assert _translate_v1(READY, _filter(column, op, value, kind=kind)) == dev


def test_v2_compiler_rewrites_instead_of_taking_the_v1_refusal():
    where, _params = _translate(READY, _filter("input", "contains", "abc"))
    assert "payload_envelope" in where


def test_scoped_trace_ids_reports_a_refused_content_filter_as_unavailable(
    monkeypatch,
):
    """The RCA agent turns None into "filter evaluation unavailable"; a
    refused filter must never come back as the unfiltered trace set."""
    from tracer.services.clickhouse import span_attribute_lookups

    monkeypatch.setattr(span_attribute_lookups, "is_clickhouse_enabled", lambda: True)

    def no_client(*_args, **_kwargs):
        raise AssertionError("a refused filter must not query ClickHouse")

    monkeypatch.setattr(span_attribute_lookups, "ClickHouseClient", no_client)
    with pinned_read_state(READY):
        assert (
            span_attribute_lookups.scoped_trace_ids(
                PROJECT_ID, ["t1", "t2"], [_filter("input", "contains", "abc")]
            )
            is None
        )


# --------------------------------------------------------------------------- #
# Raw attributes text: no logical rewrite in either compiler
# --------------------------------------------------------------------------- #
_RAW_ATTRIBUTE_CODE = "logical_attribute_unsupported:raw_attributes_filter"
_RAW_ATTRIBUTE_FILTERS = (
    ("attributes_extra", "contains", "abc"),
    ("span_attributes_raw", "contains", "abc"),
    ("span_attributes_raw", "not_contains", "abc"),
    ("attributes_extra", "equals", "{}"),
)


def _compile(compiler, state, *filters):
    translate = _translate_v1 if compiler == "v1" else _translate
    return translate(state, *filters)


@pytest.mark.parametrize("compiler", ["v1", "v2"])
@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(("column", "op", "value"), _RAW_ATTRIBUTE_FILTERS)
def test_raw_attributes_filter_in_a_compacted_scope_refuses(
    compiler, state, column, op, value
):
    """On an items_v1 row the promoted content keys are moved out of
    ``attributes_extra`` and sentinel keys are written in their place, so a
    comparison over its text would match the sentinels and miss the content.
    Neither compiler rebuilds that text: it refuses instead."""
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _compile(compiler, state, _filter(column, op, value))
    if state is READY:
        assert caught.value.code == _RAW_ATTRIBUTE_CODE
        assert not caught.value.retryable
    else:
        assert caught.value.code == "kill_switch"


@pytest.mark.parametrize("compiler", ["v1", "v2"])
@pytest.mark.parametrize("column", ["attributes_extra", "span_attributes_raw"])
@pytest.mark.parametrize("op", ["is_null", "is_not_null"])
def test_raw_attributes_emptiness_filters_stay_on_the_stored_column(
    compiler, column, op
):
    dev = _compile(compiler, NOT_READY, _filter(column, op, None))
    assert _compile(compiler, READY, _filter(column, op, None)) == dev


@pytest.mark.parametrize("compiler", ["v1", "v2"])
@pytest.mark.parametrize(("column", "op", "value"), _RAW_ATTRIBUTE_FILTERS)
def test_raw_attributes_filter_outside_a_compacted_scope_keeps_the_dev_sql(
    compiler, column, op, value, monkeypatch
):
    def no_scope_read(*_args, **_kwargs):
        raise AssertionError("NOT_READY must not read the compacted scope")

    item = _filter(column, op, value)
    with monkeypatch.context() as patched:
        patched.setattr(trajectory_sql, "require_logical_reads_for", no_scope_read)
        dev = _compile(compiler, NOT_READY, item)
    assert column in dev[0]
    with trajectory_sql.pinned_compacted_scope(False):
        assert _compile(compiler, READY, item) == dev
        assert _compile(compiler, KILLED, item) == dev


@pytest.mark.parametrize("column", ["attributes_extra", "span_attributes_raw"])
def test_monitor_raw_attributes_filter_refuses_in_a_compacted_scope(column):
    """The legacy monitor builder compiles its filters with the v1 compiler
    and the CH25 builder with the v2 compiler; neither rebuilds the raw
    attributes text. A NORMAL filter on it would count rows by their sentinel
    keys; it refuses instead, and outside a compacted scope it keeps its
    predicate."""
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilder,
    )
    from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilderV2,
    )

    filters = {"span_attributes_filters": [_filter(column, "contains", "abc")]}
    for builder_cls in (MonitorMetricsQueryBuilder, MonitorMetricsQueryBuilderV2):
        with (
            pinned_read_state(READY),
            pytest.raises(TrajectoryHydrationUnavailable) as caught,
        ):
            builder_cls(project_id=PROJECT_ID, filters=filters)
        assert caught.value.code == _RAW_ATTRIBUTE_CODE
        with pinned_read_state(READY), trajectory_sql.pinned_compacted_scope(False):
            builder = builder_cls(project_id=PROJECT_ID, filters=filters)
        assert column in builder._filter_clause


# --------------------------------------------------------------------------- #
# Monitors: the CH25 builder compiles with the v2 compiler
# --------------------------------------------------------------------------- #
_MONITOR_START = datetime(2026, 8, 1, tzinfo=UTC)
_MONITOR_END = datetime(2026, 8, 2, tzinfo=UTC)


def _v2_monitor(*filters):
    from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilderV2,
    )

    return MonitorMetricsQueryBuilderV2(
        project_id=PROJECT_ID, filters={"span_attributes_filters": list(filters)}
    )


def _monitor_statements(builder):
    return (
        builder.build_metric_value_query(
            "count_of_errors", _MONITOR_START, _MONITOR_END
        ),
        builder.build_historical_stats_query(
            "count_of_errors", _MONITOR_START, _MONITOR_END
        ),
        builder.build_time_series_query(
            "count_of_errors", _MONITOR_START, _MONITOR_END, 3600
        ),
    )


def test_v2_monitor_content_filter_reads_the_logical_text():
    """A stored "input contains X" filter is answered on the logical text, as
    in the span and trace lists, instead of being refused. The legacy builder
    keeps the v1 compiler, which still refuses it."""
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilder,
    )

    item = _filter("input", "contains", "abc")
    with pinned_read_state(READY):
        builder = _v2_monitor(item)
    for sql, params in _monitor_statements(builder):
        assert "FROM trajectory_items" in sql
        assert "positionUTF8(toString(lc_text), toString(%(col_2)s)) > 0" in sql
        assert trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE in sql
        assert params["col_1"] == params["col_2"] == "abc"
    with (
        pinned_read_state(READY),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        MonitorMetricsQueryBuilder(
            project_id=PROJECT_ID, filters={"span_attributes_filters": [item]}
        )
    assert caught.value.code == "logical_v1_content_filter_unsupported"


@pytest.mark.parametrize("state", [READY, KILLED])
def test_v2_monitor_length_filter_reads_the_envelope_length(state):
    with pinned_read_state(state):
        builder = _v2_monitor(_filter("input_length", "greater_than", 5, kind="number"))
    assert "JSONExtractUInt(payload_envelope, 'in', 'il')" in builder._filter_clause


def test_v2_monitor_statements_bind_every_placeholder_and_rewrite_once():
    """The v2 compiler bounds score and span membership by both window ends,
    so every monitor statement binds the end of the window too. Each
    statement is rewritten to the CH25 schema once, at the builder boundary:
    a second pass would alias a legacy column name twice."""
    import re

    annotator = {
        "column_id": "annotator",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "22222222-2222-4222-8222-222222222222",
        },
    }
    raw = _filter("span_attributes_raw", "contains", "abc")
    with pinned_read_state(READY), trajectory_sql.pinned_compacted_scope(False):
        builder = _v2_monitor(annotator, raw)
    for sql, params in _monitor_statements(builder):
        assert "%(end_date)s" in sql
        assert set(re.findall(r"%\((\w+)\)s", sql)) <= set(params)
        assert params["end_date"] == params["end_time"]
        assert "attributes_extra AS span_attributes_raw" in sql
        assert "AS attributes_extra AS" not in sql


# --------------------------------------------------------------------------- #
# SYSTEM_METRIC input/output: the stored column, guarded or refused
# --------------------------------------------------------------------------- #
_SYSTEM_METRIC_CONTENT = (
    ("output", "equals", "lighthouse-birch"),
    ("input", "contains", "abc"),
    ("output", "not_contains", "abc"),
)
_SYSTEM_METRIC_EMPTINESS = (
    ("input", "is_null", None),
    ("output", "is_not_null", None),
)
_MODES = (
    ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
    ClickHouseFilterBuilderV2.QUERY_MODE_TRACE,
)


def _system_metric(column, op, value):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _system_metric_builder(compiler, mode):
    from tracer.services.clickhouse.query_builders.filters import (
        ClickHouseFilterBuilder,
    )

    cls = ClickHouseFilterBuilder if compiler == "v1" else ClickHouseFilterBuilderV2
    return cls(project_id=PROJECT_ID, query_mode=mode)


def _translate_system_metric(compiler, state, mode, column, op, value):
    with pinned_read_state(state):
        return _system_metric_builder(compiler, mode).translate(
            [_system_metric(column, op, value)]
        )


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    ("column", "op", "value"), _SYSTEM_METRIC_CONTENT + _SYSTEM_METRIC_EMPTINESS
)
def test_v2_system_metric_content_not_ready_is_the_dev_sql(
    mode, column, op, value, monkeypatch
):
    """NOT_READY: the v2 compiler returns exactly what the shared base method
    builds for the same builder, and never asks about the project scope."""
    from tracer.services.clickhouse.query_builders.filters import (
        ClickHouseFilterBuilder,
    )

    def no_scope_read(*_args, **_kwargs):
        raise AssertionError("NOT_READY must not read the compacted scope")

    monkeypatch.setattr(trajectory_sql, "require_logical_reads_for", no_scope_read)
    with pinned_read_state(NOT_READY):
        dev_builder = _system_metric_builder("v2", mode)
        # The oracle skips the content hook, so it is the base text alone.
        dev_builder._system_metric_content_inner = lambda _col, _op, inner: inner
        dev = ClickHouseFilterBuilder._build_system_metric_condition(
            dev_builder, column, "text", op, value
        )
        builder = _system_metric_builder("v2", mode)
        sql = builder._build_system_metric_condition(column, "text", op, value)
    assert sql == dev
    assert builder._params == dev_builder._params
    assert "throwIf(" not in sql
    assert "payload_envelope" not in sql
    if op not in ("is_null", "is_not_null"):
        assert f"JSONExtractString({column})" in sql


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    ("column", "op", "value"), _SYSTEM_METRIC_CONTENT + _SYSTEM_METRIC_EMPTINESS
)
def test_v1_system_metric_content_outside_a_compacted_scope_keeps_the_dev_sql(
    mode, column, op, value, monkeypatch
):
    def no_scope_read(*_args, **_kwargs):
        raise AssertionError("NOT_READY must not read the compacted scope")

    with monkeypatch.context() as patched:
        patched.setattr(trajectory_sql, "require_logical_reads_for", no_scope_read)
        dev = _translate_system_metric("v1", NOT_READY, mode, column, op, value)
    assert column in dev[0]
    with trajectory_sql.pinned_compacted_scope(False):
        for state in (READY, KILLED):
            assert (
                _translate_system_metric("v1", state, mode, column, op, value) == dev
            )


@pytest.mark.parametrize("compiler", ["v1", "v2"])
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(("column", "op", "value"), _SYSTEM_METRIC_EMPTINESS)
def test_system_metric_emptiness_stays_on_the_stored_column(
    compiler, mode, state, column, op, value
):
    """A compacted side keeps a non-empty preview exactly when its content is
    non-empty, so emptiness keeps the dev SQL in a compacted scope too."""
    dev = _translate_system_metric(compiler, NOT_READY, mode, column, op, value)
    assert _translate_system_metric(compiler, state, mode, column, op, value) == dev


@pytest.mark.parametrize("compiler", ["v1", "v2"])
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(("column", "op", "value"), _SYSTEM_METRIC_CONTENT)
def test_system_metric_content_in_a_compacted_scope_refuses(
    compiler, mode, state, column, op, value
):
    """The SYSTEM_METRIC comparison reads the stored column, a preview on a
    compacted side, and has no logical rewrite in either compiler: it refuses
    instead of matching the preview."""
    with pytest.raises(TrajectoryHydrationUnavailable) as caught:
        _translate_system_metric(compiler, state, mode, column, op, value)
    if state is READY:
        assert caught.value.code == (
            "logical_v1_content_filter_unsupported"
            if compiler == "v1"
            else "logical_system_metric_content_unsupported"
        )
        assert not caught.value.retryable
    else:
        assert caught.value.code == "kill_switch"


@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(("column", "op", "value"), _SYSTEM_METRIC_CONTENT)
def test_v2_system_metric_content_in_an_inline_scope_guards_the_span_predicate(
    state, column, op, value
):
    """In a scope the item gate found without items the span-mode predicate
    is the dev SQL under the row-local guard, so a compacted row the gate
    could not see fails the statement instead of matching its preview."""
    span = ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
    dev, dev_params = _translate_system_metric("v2", NOT_READY, span, column, op, value)
    with trajectory_sql.pinned_compacted_scope(False):
        where, params = _translate_system_metric("v2", state, span, column, op, value)
    assert where == trajectory_sql.inline_scope_guard_sql(
        trajectory_sql.CONTENT_SIDES[column], dev
    )
    assert where.startswith(f"((({dev}) + throwIf(")
    assert "trajectory_items" not in where
    assert params == dev_params


@pytest.mark.parametrize("state", [READY, KILLED])
@pytest.mark.parametrize(("column", "op", "value"), _SYSTEM_METRIC_CONTENT)
def test_v2_system_metric_content_in_trace_mode_guards_inside_the_subquery(
    state, column, op, value
):
    """Trace mode (the builder default) does not refuse in a scope the item
    gate found without items: the row-level predicate carries the row-local
    guard inside the membership subquery, and the rest of the dev SQL is
    unchanged."""
    span = ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
    trace = ClickHouseFilterBuilderV2.QUERY_MODE_TRACE
    inner, _ = _translate_system_metric("v2", NOT_READY, span, column, op, value)
    dev, dev_params = _translate_system_metric(
        "v2", NOT_READY, trace, column, op, value
    )
    assert dev.startswith("trace_id IN (SELECT trace_id FROM ")
    assert dev.count(f"AND {inner})") == 1
    assert dev.endswith(f"AND {inner})")
    guarded = trajectory_sql.inline_scope_guard_sql(
        trajectory_sql.CONTENT_SIDES[column], inner
    )
    with trajectory_sql.pinned_compacted_scope(False):
        where, params = _translate_system_metric("v2", state, trace, column, op, value)
    assert where == dev.replace(f"AND {inner})", f"AND {guarded})")
    assert where != dev
    assert where.startswith("trace_id IN (SELECT trace_id FROM ")
    assert where.index("SELECT trace_id FROM ") < where.index("throwIf(")
    assert "trajectory_items" not in where
    assert params == dev_params
