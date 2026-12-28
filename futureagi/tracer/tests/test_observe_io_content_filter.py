"""Observe's Input/Output filter on the bounded and usage-sorted trace lists.

The UI sends Output "equals" as a SYSTEM_METRIC leaf with op ``in``. The
bounded (latest-state) compiler used to send it to the typed-map fallback,
which compares ``span_attr_str['output']`` instead of the stored ``output``
column, so the list said "No traces found" for traces that have that exact
output. The usage-sorted list rejected the leaf outright.
"""

from __future__ import annotations

import pytest

from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
    compile_span_filter_plans,
    compile_trace_filter_plans,
    partition_trace_filter_plans,
    supports_span_filters,
    supports_trace_filters,
)
from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    pinned_read_state,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
READY = TrajectoryReadState.READY
NOT_READY = TrajectoryReadState.NOT_READY
VALUE = "lighthouse-birch"


@pytest.fixture(autouse=True)
def _reset_compacted_scope_cache():
    trajectory_sql.reset_compacted_scope_cache()
    yield
    trajectory_sql.reset_compacted_scope_cache()


def _content_filter(column, op="in", value=(VALUE,), *, filter_type="text"):
    if isinstance(value, tuple):
        value = list(value)
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _unwrapped(value):
    return (
        f"if(startsWith({value}, '\"') AND endsWith({value}, '\"') "
        f"AND JSONType({value}) = 'String', JSONExtractString({value}), {value})"
    )


def _trace_plan(item, state=NOT_READY):
    with pinned_read_state(state):
        (plan,) = compile_trace_filter_plans(
            [item],
            filter_builder_cls=ClickHouseFilterBuilderV2,
            project_ids=PROJECT_ID,
        )
    return plan


# --------------------------------------------------------------------------- #
# Bounded (latest-state) trace and span plans
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("column", ["input", "output"])
def test_trace_plan_compares_the_unwrapped_stored_column(column):
    plan = _trace_plan(_content_filter(column))

    alias = "latest_content_value_0"
    assert plan.aggregates == (f"argMax({column}, _peerdb_version) AS {alias}",)
    assert plan.predicate == f"{_unwrapped(alias)} IN %(latest_filter_param_0)s"
    assert plan.seed_predicate == f"{_unwrapped(column)} IN %(latest_filter_param_0)s"
    assert plan.params == {"latest_filter_param_0": (VALUE,)}
    # Any latest live span of the trace may carry the content.
    assert plan.scope == "any"
    assert plan.raw_witness_predicate == plan.seed_predicate
    rendered = " ".join([*plan.aggregates, plan.predicate, plan.seed_predicate])
    assert "span_attr_str" not in rendered
    assert "attrs_string" not in rendered


def test_trace_plan_is_case_sensitive():
    """Output "equals" is the exact stored text, as in the filter builder."""
    plan = _trace_plan(_content_filter("output", "equals", "Lighthouse-Birch"))

    assert "lowerUTF8" not in plan.predicate
    assert "lowerUTF8" not in plan.seed_predicate
    assert plan.params == {"latest_filter_param_0": "Lighthouse-Birch"}


def test_trace_plan_is_the_same_for_the_legacy_trace_reader():
    with pinned_read_state(NOT_READY):
        (legacy,) = compile_trace_filter_plans(
            [_content_filter("output")], project_ids=PROJECT_ID
        )
    assert legacy == _trace_plan(_content_filter("output"))


def test_contains_uses_the_unwrapped_value():
    plan = _trace_plan(_content_filter("output", "contains", "birch"))

    assert _unwrapped("latest_content_value_0") in plan.predicate
    assert _unwrapped("output") in plan.seed_predicate
    assert plan.params == {"latest_filter_param_0": "birch"}


@pytest.mark.parametrize("column", ["input", "output"])
def test_span_plan_uses_the_same_comparison_per_span(column):
    with pinned_read_state(NOT_READY):
        (plan,) = compile_span_filter_plans(
            [_content_filter(column)], project_ids=PROJECT_ID
        )

    assert plan.scope == "span"
    assert plan.aggregates == (
        f"argMax({column}, _peerdb_version) AS latest_content_value_0",
    )
    assert plan.predicate == (
        f"{_unwrapped('latest_content_value_0')} IN %(latest_filter_param_0)s"
    )


def test_emptiness_matches_the_filter_builder():
    is_null = _trace_plan(_content_filter("output", "is_null", None))
    assert is_null.predicate == (
        "(latest_content_value_0 IS NULL OR latest_content_value_0 = '' "
        "OR latest_content_value_0 = '\"\"')"
    )
    assert is_null.seed_predicate == (
        "(output IS NULL OR output = '' OR output = '\"\"')"
    )
    assert is_null.params == {}

    is_not_null = _trace_plan(_content_filter("input", "is_not_null", None))
    assert is_not_null.predicate == (
        "(latest_content_value_0 IS NOT NULL AND latest_content_value_0 != '' "
        "AND latest_content_value_0 != '\"\"')"
    )
    assert is_not_null.params == {}


def test_number_filter_type_is_rejected():
    with pytest.raises(UnsupportedFilterShapeError):
        _trace_plan(_content_filter("output", "equals", "1", filter_type="number"))


def test_list_routing_accepts_the_leaf():
    item = _content_filter("output")
    with pinned_read_state(NOT_READY):
        assert supports_trace_filters([item], project_ids=PROJECT_ID)
        assert supports_span_filters([item], project_ids=PROJECT_ID)
        plans, residual = partition_trace_filter_plans(
            [item],
            filter_builder_cls=ClickHouseFilterBuilderV2,
            project_ids=PROJECT_ID,
        )
    assert residual == []
    assert len(plans) == 1


# --------------------------------------------------------------------------- #
# Trajectory store: a compacted side stores a preview, not the content
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("column", ["input", "output"])
def test_comparison_refuses_in_a_compacted_scope(column):
    with trajectory_sql.pinned_compacted_scope(True):
        with pytest.raises(TrajectoryHydrationUnavailable) as caught:
            _trace_plan(_content_filter(column), state=READY)
        assert caught.value.code == "logical_system_metric_content_unsupported"
        # The list's routing probe must not swallow the refusal and fall
        # back to another reader.
        with pinned_read_state(READY):
            with pytest.raises(TrajectoryHydrationUnavailable):
                supports_trace_filters(
                    [_content_filter(column)], project_ids=PROJECT_ID
                )


def _search_leaf(value=VALUE):
    return {
        "column_id": "input_output",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "contains",
            "filter_value": value,
        },
    }


def test_toolbar_search_refuses_in_a_compacted_scope():
    with trajectory_sql.pinned_compacted_scope(True):
        with pytest.raises(TrajectoryHydrationUnavailable) as caught:
            _trace_plan(_search_leaf(), state=READY)
        assert caught.value.code == "logical_system_metric_content_unsupported"
        with pinned_read_state(READY):
            with pytest.raises(TrajectoryHydrationUnavailable):
                supports_trace_filters([_search_leaf()], project_ids=PROJECT_ID)
            with pytest.raises(TrajectoryHydrationUnavailable):
                ClickHouseFilterBuilderV2(
                    query_mode="trace", project_id=PROJECT_ID
                ).translate([_search_leaf()])


def test_toolbar_search_compiles_in_an_inline_scope():
    with trajectory_sql.pinned_compacted_scope(False):
        ready = _trace_plan(_search_leaf(), state=READY)
    assert ready == _trace_plan(_search_leaf())


def test_comparison_compiles_in_an_inline_scope():
    with trajectory_sql.pinned_compacted_scope(False):
        ready = _trace_plan(_content_filter("output"), state=READY)
    assert ready == _trace_plan(_content_filter("output"))


def test_emptiness_never_refuses():
    with trajectory_sql.pinned_compacted_scope(True):
        for op in ("is_null", "is_not_null"):
            ready = _trace_plan(_content_filter("output", op, None), state=READY)
            assert ready == _trace_plan(_content_filter("output", op, None))


def test_not_ready_reads_no_scope_state(monkeypatch):
    def no_scope_read(*_args, **_kwargs):
        raise AssertionError("NOT_READY must not read the compacted scope")

    monkeypatch.setattr(trajectory_sql, "require_logical_reads_for", no_scope_read)
    _trace_plan(_content_filter("output"))


# --------------------------------------------------------------------------- #
# Usage-sorted list (cost / token sort)
# --------------------------------------------------------------------------- #
def _usage_builder(*filters):
    return ObserveTraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=list(filters),
        page_number=0,
        page_size=10,
    )


COST_SORT = [{"column_id": "cost", "direction": "desc"}]


def test_usage_sort_accepts_an_output_filter():
    with pinned_read_state(NOT_READY):
        sql, params = _usage_builder(
            _content_filter("output")
        ).build_usage_sorted_query(COST_SORT, include_total=True)

    assert "AS is_content_match" in sql
    assert "countIf(live.is_content_match = 1) > 0" in sql
    assert "JSONExtractString(output)" in sql
    content_params = {k: v for k, v in params.items() if k.startswith("content_")}
    assert content_params
    assert VALUE in str(list(content_params.values()))
    # Every reference the fragment adds is bound.
    for name in content_params:
        assert f"%({name})s" in sql


def test_usage_sort_keeps_usage_and_content_params_apart():
    usage_leaf = {
        "column_id": "cost",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": 0,
        },
    }
    with pinned_read_state(NOT_READY):
        sql, params = _usage_builder(
            usage_leaf, _content_filter("output", "equals", VALUE)
        ).build_usage_sorted_query(COST_SORT)
        count_sql, count_params = _usage_builder(
            usage_leaf, _content_filter("output", "equals", VALUE)
        ).build_usage_sorted_query(COST_SORT, count_only=True)

    content_values = [v for k, v in params.items() if k.startswith("content_")]
    other_values = [v for k, v in params.items() if not k.startswith("content_")]
    assert VALUE in str(content_values)
    assert VALUE not in str(other_values)
    assert "countIf(live.is_content_match = 1) > 0" in count_sql
    assert {k for k in count_params if k.startswith("content_")} == {
        k for k in params if k.startswith("content_")
    }


def test_usage_sort_without_content_filter_is_unchanged():
    with pinned_read_state(NOT_READY):
        sql, params = _usage_builder().build_usage_sorted_query(COST_SORT)
    assert "is_content_match" not in sql
    assert not any(k.startswith("content_") for k in params)


def test_usage_sort_still_rejects_other_filters():
    other = {
        "column_id": "model",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "gpt-4o",
        },
    }
    with pytest.raises(UnsupportedFilterShapeError, match="trace id filters"):
        _usage_builder(other).build_usage_sorted_query(COST_SORT)


TRACE_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TRACE_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _trace_id_leaf(op="in", value=(TRACE_A, TRACE_B), *, col_type="NORMAL"):
    config = {"filter_type": "text", "filter_op": op, "filter_value": list(value)}
    if col_type is not None:
        config["col_type"] = col_type
    return {"column_id": "trace_id", "filter_config": config}


def _id_params(params):
    return {k: v for k, v in params.items() if k.startswith("ids_")}


@pytest.mark.parametrize(
    "op,sql_op", [("in", "trace_id IN %("), ("not_in", "trace_id NOT IN %(")]
)
def test_usage_sort_applies_a_bookmark_trace_id_list(op, sql_op):
    with pinned_read_state(NOT_READY):
        sql, params = _usage_builder(_trace_id_leaf(op)).build_usage_sorted_query(
            COST_SORT, include_total=True
        )
        count_sql, count_params = _usage_builder(
            _trace_id_leaf(op)
        ).build_usage_sorted_query(COST_SORT, count_only=True)

    ids = _id_params(params)
    assert list(ids.values()) == [(TRACE_A, TRACE_B)]
    (name,) = ids
    assert f"{sql_op}{name})s" in sql
    # The id list narrows the spans read, not only the final rows.
    prewhere = sql.split("FROM spans FINAL", 1)[1].split("WHERE is_deleted", 1)[0]
    assert f"%({name})s" in prewhere
    assert _id_params(count_params) == ids
    assert f"%({name})s" in count_sql


def test_usage_sort_applies_a_topic_trace_id_list_without_col_type():
    with pinned_read_state(NOT_READY):
        sql, params = _usage_builder(
            _trace_id_leaf(col_type=None)
        ).build_usage_sorted_query(COST_SORT)

    assert list(_id_params(params).values()) == [(TRACE_A, TRACE_B)]


def test_usage_sort_empty_trace_id_list_uses_compiler_empty_set_rules():
    with pinned_read_state(NOT_READY):
        in_sql, in_params = _usage_builder(
            _trace_id_leaf("in", ())
        ).build_usage_sorted_query(COST_SORT)
        not_in_sql, _ = _usage_builder(
            _trace_id_leaf("not_in", ())
        ).build_usage_sorted_query(COST_SORT)

    def id_prewhere(sql):
        # The span PREWHERE up to the time bounds: where the id list lands.
        return sql.split("FROM spans FINAL", 1)[1].split(
            "AND start_time >= fromUnixTimestamp64Micro", 1
        )[0]

    assert "AND (0 = 1)" in id_prewhere(in_sql)
    assert not _id_params(in_params)
    # An empty NOT IN must keep every trace, never collapse to match nothing.
    assert "0 = 1" not in id_prewhere(not_in_sql)


@pytest.mark.parametrize(
    "leaf",
    [
        {
            "column_id": "trace_id",
            "filter_config": {
                "col_type": "NORMAL",
                "filter_type": "text",
                "filter_op": "contains",
                "filter_value": TRACE_A,
            },
        },
        _trace_id_leaf(col_type="SPAN_ATTRIBUTE"),
    ],
)
def test_usage_sort_still_rejects_other_trace_id_leaves(leaf):
    with pytest.raises(UnsupportedFilterShapeError, match="trace id filters"):
        _usage_builder(leaf).build_usage_sorted_query(COST_SORT)


def test_usage_sort_refuses_a_session_id_list_as_a_filter_shape_error():
    # Sessions-unit topic scope; the view maps this error to 400, not 500.
    leaf = {
        "column_id": "session_id",
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": [TRACE_A],
        },
    }
    with pytest.raises(UnsupportedFilterShapeError, match="trace id filters"):
        _usage_builder(leaf).build_usage_sorted_query(COST_SORT)


def test_usage_sort_content_filter_refuses_in_a_compacted_scope():
    with trajectory_sql.pinned_compacted_scope(True), pinned_read_state(READY):
        with pytest.raises(TrajectoryHydrationUnavailable):
            _usage_builder(_content_filter("output")).build_usage_sorted_query(
                COST_SORT
            )
