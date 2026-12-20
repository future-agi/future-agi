"""The Observe toolbar search: one reserved ``input_output`` contains leaf.

The leaf matches a span whose input OR output contains the text, literally
(``%`` and ``_`` are not wildcards) and case-insensitively, over the same
JSON-string-unwrapped value the input/output filters compare. It is bounded
to 1,024 UTF-8 bytes before any compiler sees it.
"""

from datetime import datetime, timedelta

import pytest
from rest_framework.exceptions import ValidationError

from tracer.serializers.filters import FilterItemField
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.utils.input_output_search import validate_input_output_search

PROJECT = "11111111-1111-1111-1111-111111111111"
START = datetime(2026, 8, 8, 12)
UNWRAPPED_INPUT = (
    "if(startsWith(input, '\"') AND endsWith(input, '\"') "
    "AND JSONType(input) = 'String', JSONExtractString(input), input)"
)
UNWRAPPED_OUTPUT = UNWRAPPED_INPUT.replace("input", "output")


def search_filter(value="needle", **config):
    return {
        "column_id": "input_output",
        "display_name": "Input or output",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "contains",
            "filter_value": value,
            **config,
        },
    }


def window():
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                START.isoformat(),
                (START + timedelta(hours=1)).isoformat(),
            ],
        },
    }


# ── the request contract ────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize("value", ["", " \t\n", None, 42, [], "a" * 1025, "é" * 513])
def test_search_rejects_blank_non_string_and_oversized_values(value):
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(search_filter(value))


@pytest.mark.unit
@pytest.mark.parametrize(
    "config",
    [
        {"filter_type": "number"},
        {"filter_op": "equals"},
        {"filter_op": "not_contains"},
        {"filter_op": "is_null"},
    ],
)
def test_search_only_accepts_text_contains(config):
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(search_filter(**config))


@pytest.mark.unit
@pytest.mark.parametrize("value", ["é" * 512, "a" * 1024, " A_%'\\文 "])
def test_search_keeps_the_literal_needle_up_to_the_utf8_cap(value):
    item = search_filter(value)
    validated = FilterItemField().run_validation(item)
    assert validated["filter_config"]["filter_value"] == value


@pytest.mark.unit
def test_a_span_attribute_named_input_output_is_not_the_search():
    item = search_filter("", col_type="SPAN_ATTRIBUTE", filter_op="is_null")
    FilterItemField().run_validation(item)


@pytest.mark.unit
def test_validator_is_the_shared_bound():
    assert validate_input_output_search("text", "contains", "x" * 1024) == "x" * 1024
    with pytest.raises(ValueError):
        validate_input_output_search("text", "contains", "x" * 1025)


# ── the direct compilers ────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_class", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
)
@pytest.mark.parametrize("mode", ["trace", "span"])
def test_direct_compilers_or_input_and_output_as_a_literal_needle(builder_class, mode):
    needle = "É_%'\\literal"
    builder = builder_class(query_mode=mode, project_id=PROJECT)
    sql, params = builder.translate([search_filter(needle)])

    assert f"lowerUTF8(toString({UNWRAPPED_INPUT}))" in sql
    assert f"lowerUTF8(toString({UNWRAPPED_OUTPUT}))" in sql
    assert " OR " in sql
    assert sql.count("positionUTF8(") == 2
    # Literal, never a LIKE pattern, and never the span attribute of that name.
    assert "LIKE " not in sql.upper()
    assert "input_output" not in sql
    assert needle not in sql
    assert list(params.values()).count(needle) == 1
    if mode == "trace":
        # Any span of the trace may match, not only the root.
        assert "trace_id IN" in sql
        assert "parent_span_id IS NULL" not in sql


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_class", [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]
)
@pytest.mark.parametrize(
    "config",
    [{"filter_op": "equals"}, {"filter_value": "x" * 1025}, {"filter_value": " "}],
)
def test_direct_compilers_refuse_an_unbounded_or_reshaped_leaf(builder_class, config):
    builder = builder_class(query_mode="trace", project_id=PROJECT)
    with pytest.raises(UnsupportedFilterShapeError):
        builder.translate([search_filter(**config)])


@pytest.mark.unit
def test_search_composes_with_sibling_filters():
    builder = ClickHouseFilterBuilder(query_mode="span", project_id=PROJECT)
    sql, params = builder.translate(
        [
            search_filter("first"),
            {
                "column_id": "model",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "model-a",
                },
            },
        ]
    )
    assert " AND " in sql
    assert "first" in params.values() and "model-a" in params.values()


# ── the latest-state plans the bounded list path uses ───────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    "compiler,scope",
    [(compile_span_filter_plans, "span"), (compile_trace_filter_plans, "any")],
)
@pytest.mark.parametrize("needle", ["Needle", "É文_%'\\", "x" * 1024])
def test_plan_is_one_or_leaf_over_latest_input_and_output(compiler, scope, needle):
    plans = compiler([search_filter(needle)])
    assert len(plans) == 1
    plan = plans[0]
    assert plan.scope == scope
    aggregates = " ".join(plan.aggregates)
    assert len(plan.aggregates) == 2
    assert "argMax(input, _peerdb_version)" in aggregates
    assert "argMax(output, _peerdb_version)" in aggregates
    assert set(plan.params.values()) == {needle}
    for sql in (plan.predicate, plan.seed_predicate):
        assert sql.startswith("(") and sql.endswith(")")
        assert " OR " in sql
        assert sql.count("positionUTF8(") == 2
        assert sql.count("lowerUTF8(") == 4
        assert "JSONExtractString(" in sql
        assert "concat" not in sql and "LIKE" not in sql
        assert needle not in sql
    assert UNWRAPPED_INPUT in plan.seed_predicate
    assert UNWRAPPED_OUTPUT in plan.seed_predicate
    assert plan.raw_witness_predicate == plan.seed_predicate
    assert "countIf(" in plan.grouped_match_predicate()


@pytest.mark.unit
def test_plans_keep_sibling_parameters_separate():
    plans = compile_span_filter_plans(
        [
            search_filter("first"),
            {
                "column_id": "model",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "model-a",
                },
            },
            search_filter("second"),
        ]
    )
    assert len(plans) == 3
    assert set(plans[0].params).isdisjoint(plans[2].params)
    assert set(plans[0].params.values()) == {"first"}
    assert set(plans[2].params.values()) == {"second"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "compiler", [compile_span_filter_plans, compile_trace_filter_plans]
)
def test_plans_refuse_a_reshaped_leaf(compiler):
    with pytest.raises(UnsupportedFilterShapeError):
        compiler([search_filter(filter_op="equals")])


@pytest.mark.unit
def test_trace_list_match_query_carries_the_search():
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT, filters=[window(), search_filter("needle")]
    )
    sql, params = builder.build_filter_match_query(["trace"])
    assert "countIf(" in sql and " OR " in sql
    assert "positionUTF8(" in sql
    assert "needle" in params.values()
