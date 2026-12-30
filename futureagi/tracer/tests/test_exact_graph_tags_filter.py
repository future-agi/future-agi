"""Exact graph compilation and execution tests for native trace tag filters."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.query_builders.agent_graph import AgentGraphQueryBuilder
from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
    compile_exact_graph_row_predicates,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_builders.time_series import (
    TimeSeriesQueryBuilder,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
START = datetime(2026, 12, 28, 0, 0, 0)
END = datetime(2026, 12, 30, 0, 0, 0)


def _time_filter() -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                "2026-12-28T00:00:00Z",
                "2026-12-30T00:00:00Z",
            ],
        },
    }


def _tag_filter(
    *,
    column_id: str = "tag",
    filter_type: str = "text",
    filter_op: str = "equals",
    filter_value: object = "qa-1229",
    col_type: str | None = "SYSTEM_METRIC",
    property_id: str | None = "system_attribute:traces:tag",
) -> dict:
    config: dict[str, object] = {
        "filter_type": filter_type,
        "filter_op": filter_op,
    }
    if col_type is not None:
        config["col_type"] = col_type
    if filter_value is not None:
        config["filter_value"] = filter_value
    leaf: dict[str, object] = {"column_id": column_id, "filter_config": config}
    if property_id is not None:
        leaf["property_id"] = property_id
    return leaf


def _bound_placeholders(sql: str) -> set[str]:
    return set(re.findall(r"%\((\w+)\)s", sql))


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize(
    ("leaf", "expected_required", "expected_values"),
    [
        (_tag_filter(filter_op="equals", filter_value="qa-1229"), True, ("qa-1229",)),
        (_tag_filter(filter_op="contains", filter_value="qa-1229"), True, ("qa-1229",)),
        (
            _tag_filter(filter_op="in", filter_value=["qa-1229", "guardrail"]),
            True,
            ("qa-1229", "guardrail"),
        ),
        (
            _tag_filter(filter_op="not_equals", filter_value="qa-1229"),
            False,
            ("qa-1229",),
        ),
        (
            _tag_filter(filter_op="not_in", filter_value=["qa-1229"]),
            False,
            ("qa-1229",),
        ),
        (
            _tag_filter(filter_op="not_contains", filter_value="qa-1229"),
            False,
            ("qa-1229",),
        ),
        (_tag_filter(filter_op="is_not_null", filter_value=None), True, None),
        (_tag_filter(filter_op="is_null", filter_value=None), False, None),
        (
            _tag_filter(
                filter_op="equals",
                filter_value="qa-1229",
                col_type="NORMAL",
                property_id=None,
            ),
            True,
            ("qa-1229",),
        ),
        (
            _tag_filter(
                filter_op="equals",
                filter_value="qa-1229",
                col_type=None,
                property_id=None,
            ),
            True,
            ("qa-1229",),
        ),
        (
            _tag_filter(
                column_id="tags",
                filter_type="array",
                filter_op="contains",
                filter_value=["guardrail"],
                property_id="system_attribute:traces:tags",
            ),
            True,
            ("guardrail",),
        ),
        (
            _tag_filter(
                column_id="tags",
                filter_type="array",
                filter_op="not_contains",
                filter_value=["guardrail"],
                property_id="system_attribute:traces:tags",
            ),
            False,
            ("guardrail",),
        ),
        (
            _tag_filter(
                column_id="tags",
                filter_type="array",
                filter_op="is_not_null",
                filter_value=None,
                property_id="system_attribute:traces:tags",
            ),
            True,
            None,
        ),
        (
            _tag_filter(
                column_id="tags",
                filter_type="array",
                filter_op="is_null",
                filter_value=None,
                property_id="system_attribute:traces:tags",
            ),
            False,
            None,
        ),
    ],
)
def test_native_trace_tag_filters_compile_against_traces_relation(
    observe_type,
    leaf,
    expected_required,
    expected_values,
):
    with patch(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        return_value=False,
    ):
        plan = compile_exact_graph_row_predicates(
            [_time_filter(), leaf],
            project_id=PROJECT_ID,
            observe_type=observe_type,
        )

    assert len(plan.predicates) == 1
    predicate = plan.predicates[0]
    assert "toString(trace_id) IN (" in predicate
    assert "NOT IN" not in predicate
    assert "FROM traces" in predicate
    assert "FROM spans" not in predicate
    assert "latest_native_trace_tags" in predicate
    assert plan.required_matches == (expected_required,)
    assert plan.match_condition_groups == (((0, expected_required),),)
    assert plan.output_window_only == (False,)
    assert _bound_placeholders(predicate) <= plan.params.keys()
    assert plan.params["graph_filter_1_project_id"] == PROJECT_ID
    if expected_values is not None:
        assert expected_values in plan.params.values()


@pytest.mark.unit
def test_camel_case_tag_leaf_compiles_for_exact_graph():
    camel_leaf = {
        "columnId": "tag",
        "filterConfig": {
            "colType": "SYSTEM_METRIC",
            "filterType": "text",
            "filterOp": "equals",
            "filterValue": "qa-1229",
        },
    }
    with patch(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        return_value=False,
    ):
        plan = compile_exact_graph_row_predicates(
            [_time_filter(), camel_leaf],
            project_id=PROJECT_ID,
            observe_type="trace",
        )

    assert len(plan.predicates) == 1
    assert "FROM traces" in plan.predicates[0]
    assert plan.required_matches == (True,)
    assert ("qa-1229",) in plan.params.values()


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize(
    ("filter_op", "expected_flag"),
    [("equals", 1), ("not_equals", 0), ("is_not_null", 1), ("is_null", 0)],
)
def test_time_series_exact_graph_uses_single_spans_scan_for_tag_filter(
    observe_type,
    filter_op,
    expected_flag,
):
    value = None if filter_op in {"is_null", "is_not_null"} else "guardrail"
    with patch(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        return_value=False,
    ):
        query, params = TimeSeriesQueryBuilder(
            project_id=PROJECT_ID,
            filters=[
                _time_filter(),
                _tag_filter(filter_op=filter_op, filter_value=value),
            ],
            interval="day",
            exact_snapshot=True,
            observe_type=observe_type,
            start_date=START,
            end_date=END,
        ).build()

    assert query.count("FROM spans") == 1
    assert "FROM traces" in query
    assert _bound_placeholders(query) <= params.keys()
    if observe_type == "trace":
        assert f"HAVING graph_match_0 = {expected_flag}" in query
    else:
        assert f"graph_row_match_0 = {expected_flag}" in query


@pytest.mark.unit
def test_agent_graph_and_trace_contribution_batch_accept_tag_filter():
    filters = [_time_filter(), _tag_filter(filter_op="equals", filter_value="qa-1229")]
    with patch(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        return_value=False,
    ):
        agent_query, agent_params = AgentGraphQueryBuilder(
            project_id=PROJECT_ID,
            filters=filters,
        ).build()
        contribution_query, contribution_params = TimeSeriesQueryBuilder(
            project_id=PROJECT_ID,
            filters=filters,
            interval="day",
            exact_snapshot=True,
            observe_type="trace",
            start_date=START,
            end_date=END,
        ).build_exact_trace_contribution_batch([str(uuid.uuid4())])

    assert "FROM traces" in agent_query
    assert _bound_placeholders(agent_query) <= agent_params.keys()
    assert contribution_query
    assert _bound_placeholders(contribution_query) <= contribution_params.keys()


@pytest.mark.unit
def test_native_trace_tag_exact_graph_joins_saved_tags_when_enabled():
    with patch(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        return_value=True,
    ):
        plan = compile_exact_graph_row_predicates(
            [_time_filter(), _tag_filter(filter_op="equals", filter_value="qa-1229")],
            project_id=PROJECT_ID,
            observe_type="trace",
        )

    predicate = plan.predicates[0]
    assert "FROM traces" in predicate
    assert "FROM saved_tags" in predicate
    assert "entity_type = 'trace'" in predicate
    assert "FROM spans" not in predicate
    assert _bound_placeholders(predicate) <= plan.params.keys()


@pytest.mark.unit
def test_multiple_native_tag_filters_keep_distinct_bound_params():
    filters = [
        _time_filter(),
        _tag_filter(filter_op="equals", filter_value="qa-1229"),
        _tag_filter(filter_op="not_equals", filter_value="deprecated"),
    ]
    with patch(
        "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
        return_value=False,
    ):
        plan = compile_exact_graph_row_predicates(
            filters,
            project_id=PROJECT_ID,
            observe_type="trace",
        )

    assert len(plan.predicates) == 2
    assert plan.required_matches == (True, False)
    assert plan.match_condition_groups == (((0, True),), ((1, False),))
    assert ("qa-1229",) in plan.params.values()
    assert ("deprecated",) in plan.params.values()
    for predicate in plan.predicates:
        assert _bound_placeholders(predicate) <= plan.params.keys()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("column_id", "filter_type", "filter_op", "filter_value"),
    [
        ("tag", "text", "equals", "qa-1229"),
        ("tags", "array", "contains", ["qa-1229"]),
    ],
)
def test_explicit_span_attribute_tag_and_tags_stay_on_attribute_path(
    column_id,
    filter_type,
    filter_op,
    filter_value,
):
    leaf = _tag_filter(
        column_id=column_id,
        filter_type=filter_type,
        filter_op=filter_op,
        filter_value=filter_value,
        col_type="SPAN_ATTRIBUTE",
        property_id=f"custom_attribute:{column_id}",
    )
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), leaf],
        project_id=PROJECT_ID,
        observe_type="trace",
    )

    assert len(plan.predicates) == 1
    assert "FROM traces" not in plan.predicates[0]
    assert "latest_native_trace_tags" not in plan.predicates[0]


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_leaf",
    [
        _tag_filter(filter_op="equals", filter_value=""),
        _tag_filter(filter_op="equals", filter_value=None),
        _tag_filter(filter_op="equals", filter_value=[]),
        _tag_filter(filter_op="starts_with", filter_value="qa"),
        _tag_filter(
            column_id="tags",
            filter_type="text",
            filter_op="equals",
            filter_value="qa-1229",
            property_id="system_attribute:traces:tags",
        ),
    ],
)
def test_invalid_native_tag_filter_shapes_raise_unsupported_filter_shape(bad_leaf):
    with pytest.raises(UnsupportedFilterShapeError):
        compile_exact_graph_row_predicates(
            [_time_filter(), bad_leaf],
            project_id=PROJECT_ID,
            observe_type="trace",
        )


@pytest.mark.unit
def test_native_tag_exact_graph_rejects_non_uuid_project_id():
    with pytest.raises(UnsupportedFilterShapeError):
        compile_exact_graph_row_predicates(
            [_time_filter(), _tag_filter()],
            project_id="not-a-uuid",
            observe_type="trace",
        )


@pytest.mark.unit
def test_native_tag_exact_graph_predicate_executes_in_clickhouse():
    chdb = pytest.importorskip("chdb")

    project_id = str(uuid.uuid4())
    tagged_trace_id = str(uuid.uuid4())
    untagged_trace_id = str(uuid.uuid4())
    substring_trace_id = str(uuid.uuid4())
    retagged_trace_id = str(uuid.uuid4())
    deleted_trace_id = str(uuid.uuid4())

    session = chdb.session.Session()
    try:
        session.query("CREATE DATABASE IF NOT EXISTS test_exact_graph_tags")
        session.query(
            """
            CREATE TABLE test_exact_graph_tags.traces (
                id UUID,
                project_id UUID,
                tags String DEFAULT '[]',
                is_deleted UInt8 DEFAULT 0,
                _version UInt64
            ) ENGINE = ReplacingMergeTree(_version, is_deleted)
            ORDER BY (project_id, id)
            """
        )
        session.query(
            """
            CREATE TABLE test_exact_graph_tags.spans (
                id String,
                trace_id String,
                project_id UUID
            ) ENGINE = MergeTree
            ORDER BY (project_id, trace_id, id)
            """
        )
        session.query(
            f"""
            INSERT INTO test_exact_graph_tags.traces
                (id, project_id, tags, is_deleted, _version) VALUES
                ('{tagged_trace_id}', '{project_id}', '["qa-1229","guardrail"]', 0, 100),
                ('{untagged_trace_id}', '{project_id}', '[]', 0, 100),
                ('{substring_trace_id}', '{project_id}', '["guardrail-v2"]', 0, 100),
                ('{retagged_trace_id}', '{project_id}', '["guardrail"]', 0, 100),
                ('{retagged_trace_id}', '{project_id}', '["other"]', 0, 200),
                ('{deleted_trace_id}', '{project_id}', '["guardrail"]', 0, 100),
                ('{deleted_trace_id}', '{project_id}', '["guardrail"]', 1, 200)
            """
        )
        session.query(
            f"""
            INSERT INTO test_exact_graph_tags.spans (id, trace_id, project_id) VALUES
                ('s1', '{tagged_trace_id}', '{project_id}'),
                ('s2', '{untagged_trace_id}', '{project_id}'),
                ('s3', '{substring_trace_id}', '{project_id}'),
                ('s4', '{retagged_trace_id}', '{project_id}'),
                ('s5', '{deleted_trace_id}', '{project_id}')
            """
        )

        def _sql_literal(value):
            if isinstance(value, (list, tuple)):
                return "(" + ", ".join(_sql_literal(item) for item in value) + ")"
            if isinstance(value, str):
                return "'" + value.replace("'", "''") + "'"
            return str(value)

        def _matched(leaf):
            with patch(
                "tracer.services.clickhouse.v2.query_builders.filters.saved_tags_joinable",
                return_value=False,
            ):
                plan = compile_exact_graph_row_predicates(
                    [_time_filter(), leaf],
                    project_id=project_id,
                    observe_type="trace",
                )
            predicate = plan.predicates[0].replace(
                "FROM traces", "FROM test_exact_graph_tags.traces"
            )
            for key, value in plan.params.items():
                predicate = predicate.replace(f"%({key})s", _sql_literal(value))
            required = 1 if plan.required_matches[0] else 0
            result = session.query(
                f"""
                SELECT trace_id
                FROM test_exact_graph_tags.spans
                WHERE project_id = toUUID('{project_id}')
                GROUP BY trace_id
                HAVING max(toUInt8(ifNull(({predicate}), 0))) = {required}
                """,
                "JSONCompact",
            )
            return {row[0] for row in json.loads(result.bytes())["data"]}

        assert _matched(_tag_filter(filter_op="equals", filter_value="guardrail")) == {
            tagged_trace_id
        }
        assert _matched(
            _tag_filter(filter_op="not_equals", filter_value="guardrail")
        ) == {
            untagged_trace_id,
            substring_trace_id,
            retagged_trace_id,
            deleted_trace_id,
        }
        assert _matched(_tag_filter(filter_op="is_not_null", filter_value=None)) == {
            tagged_trace_id,
            substring_trace_id,
            retagged_trace_id,
        }
        assert _matched(_tag_filter(filter_op="is_null", filter_value=None)) == {
            untagged_trace_id,
            deleted_trace_id,
        }
    finally:
        session.cleanup()
