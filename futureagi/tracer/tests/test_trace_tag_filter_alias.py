"""The Observe filter panel's ``tag`` leaf filters native trace tags.

The panel sends ``{column_id: "tag", col_type: "SYSTEM_METRIC", filter_type:
"text"}`` with values picked from native trace tags. Every compiler must treat
it as the canonical ``tags`` array membership filter, not as a span attribute
literally named ``tag``.
"""

from __future__ import annotations

import json
import uuid

import pytest

from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
    partition_span_filter_plans,
    partition_trace_filter_plans,
    supports_span_filters,
    supports_trace_filters,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
BUILDERS = [ClickHouseFilterBuilder, ClickHouseFilterBuilderV2]


def _leaf(column_id, filter_type, filter_op, filter_value, col_type="SYSTEM_METRIC"):
    config = {"filter_type": filter_type, "filter_op": filter_op}
    if col_type is not None:
        config["col_type"] = col_type
    if filter_value is not None:
        config["filter_value"] = filter_value
    return {"column_id": column_id, "filter_config": config}


def _tags(filter_op, filter_value):
    return _leaf("tags", "array", filter_op, filter_value)


# (panel tag leaf, equivalent canonical tags leaf)
ALIAS_CASES = [
    (_leaf("tag", "text", "equals", "qa"), _tags("contains", ["qa"])),
    (_leaf("tag", "text", "contains", "qa"), _tags("contains", ["qa"])),
    (_leaf("tag", "text", "in", ["qa", "prod"]), _tags("contains", ["qa", "prod"])),
    (_leaf("tag", "text", "not_equals", "qa"), _tags("not_contains", ["qa"])),
    (_leaf("tag", "text", "not_in", ["qa"]), _tags("not_contains", ["qa"])),
    (_leaf("tag", "text", "is_null", None), _tags("is_null", None)),
    (_leaf("tag", "text", "is_not_null", None), _tags("is_not_null", None)),
    (_leaf("tag", "text", "equals", "qa", col_type=None), _tags("contains", ["qa"])),
    (
        _leaf("tag", "text", "equals", "qa", col_type="NORMAL"),
        _tags("contains", ["qa"]),
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("tag_leaf,tags_leaf", ALIAS_CASES)
def test_tag_leaf_compiles_to_native_trace_tags_condition(
    builder_cls, tag_leaf, tags_leaf
):
    def translate(item):
        builder = builder_cls(
            project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
        )
        return builder.translate([item])

    tag_sql, tag_params = translate(tag_leaf)
    tags_sql, tags_params = translate(tags_leaf)

    assert tag_sql == tags_sql
    assert tag_params == tags_params
    table = builder_cls._TRACE_TAGS_TABLE
    assert f"FROM {table}" in tag_sql
    assert "latest_native_trace_tags" in tag_sql


@pytest.mark.unit
@pytest.mark.parametrize(
    "partition,supports",
    [
        (partition_trace_filter_plans, supports_trace_filters),
        (partition_span_filter_plans, supports_span_filters),
    ],
)
@pytest.mark.parametrize("tag_leaf,tags_leaf", ALIAS_CASES)
def test_tag_leaf_is_native_tags_residual_in_latest_planners(
    partition, supports, tag_leaf, tags_leaf
):
    plans, residual = partition([tag_leaf])

    assert plans == []
    assert len(residual) == 1
    assert residual[0]["column_id"] == "tags"
    # Same residual SQL as the canonical leaf once the candidate compiler runs.
    builder = ClickHouseFilterBuilderV2(
        project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
    )
    expected = ClickHouseFilterBuilderV2(
        project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
    )
    assert builder.translate(residual) == expected.translate([tags_leaf])
    assert supports([tag_leaf])
    # The caller's leaf is not mutated.
    assert tag_leaf["column_id"] == "tag"


@pytest.mark.unit
def test_partition_trace_filter_plans_accepts_trace_filter_builder_v2():
    plans, residual = partition_trace_filter_plans(
        [_leaf("tag", "text", "equals", "qa")],
        filter_builder_cls=ClickHouseFilterBuilderV2,
    )
    assert plans == []
    assert residual == [_tags("contains", ["qa"])]


SPELLING_CASES = [
    {
        "columnId": "tag",
        "filterConfig": {
            "colType": "SYSTEM_METRIC",
            "filterType": "text",
            "filterOp": "in",
            "filterValue": ["qa"],
        },
    },
    {
        "column_id": "tag",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filterType": "text",
            "filter_op": "equals",
            "filterOp": "equals",
            "filter_value": "qa",
            "filterValue": "qa",
        },
    },
]


@pytest.mark.unit
@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("tag_leaf", SPELLING_CASES)
def test_tag_leaf_key_spellings_compile_like_tags(builder_cls, tag_leaf):
    def translate(item):
        builder = builder_cls(
            project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
        )
        return builder.translate([item])

    assert translate(tag_leaf) == translate(_tags("contains", ["qa"]))
    plans, residual = partition_trace_filter_plans([tag_leaf])
    assert plans == []
    assert len(residual) == 1


@pytest.mark.unit
@pytest.mark.parametrize("builder_cls", BUILDERS)
def test_explicit_span_attribute_tag_keeps_raw_attribute_meaning(builder_cls):
    leaf = _leaf("tag", "text", "equals", "qa", col_type="SPAN_ATTRIBUTE")
    builder = builder_cls(
        project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
    )
    sql, params = builder.translate([leaf])

    assert "latest_native_trace_tags" not in sql
    assert "tag" in params.values()

    plans, residual = partition_trace_filter_plans([leaf])
    assert residual == []
    assert len(plans) == 1


@pytest.mark.unit
@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("value", ["", None, []])
def test_empty_tag_value_is_rejected_like_tags(builder_cls, value):
    leaf = _leaf("tag", "text", "equals", value)
    builder = builder_cls(
        project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
    )
    with pytest.raises(UnsupportedFilterShapeError):
        builder.translate([leaf])
    with pytest.raises(UnsupportedFilterShapeError):
        builder_cls(
            project_id=PROJECT_ID, candidate_ids_param="candidate_trace_ids"
        ).translate([_tags("contains", [] if value is None else [value])])


@pytest.mark.unit
@pytest.mark.parametrize(
    "tag_leaf",
    [
        _leaf("tag", "text", "equals", "prod"),
        _leaf("tag", "text", "contains", "prod"),
        _leaf("tag", "text", "in", ["prod"]),
    ],
)
def test_panel_tag_filter_matches_tagged_trace_in_clickhouse(tag_leaf):
    chdb = pytest.importorskip("chdb")

    project_id = str(uuid.uuid4())
    tagged_trace_id = str(uuid.uuid4())
    untagged_trace_id = str(uuid.uuid4())
    other_tag_trace_id = str(uuid.uuid4())
    substring_trace_id = str(uuid.uuid4())
    candidates = [
        tagged_trace_id,
        untagged_trace_id,
        other_tag_trace_id,
        substring_trace_id,
    ]

    session = chdb.session.Session()
    try:
        session.query("CREATE DATABASE IF NOT EXISTS test_trace_tag_alias")
        session.query(
            """
            CREATE TABLE test_trace_tag_alias.traces (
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
            CREATE TABLE test_trace_tag_alias.spans (
                id String,
                trace_id String,
                project_id UUID
            ) ENGINE = MergeTree
            ORDER BY (project_id, trace_id, id)
            """
        )
        session.query(
            f"""
            INSERT INTO test_trace_tag_alias.traces
                (id, project_id, tags, is_deleted, _version) VALUES
                ('{tagged_trace_id}', '{project_id}', '["prod","canary"]', 0, 100),
                ('{untagged_trace_id}', '{project_id}', '[]', 0, 100),
                ('{other_tag_trace_id}', '{project_id}', '["staging"]', 0, 100),
                ('{substring_trace_id}', '{project_id}', '["production"]', 0, 100)
            """
        )
        session.query(
            f"""
            INSERT INTO test_trace_tag_alias.spans (id, trace_id, project_id) VALUES
                ('s1', '{tagged_trace_id}', '{project_id}'),
                ('s2', '{untagged_trace_id}', '{project_id}'),
                ('s3', '{other_tag_trace_id}', '{project_id}'),
                ('s4', '{substring_trace_id}', '{project_id}')
            """
        )

        builder = ClickHouseFilterBuilderV2(
            project_id=project_id, candidate_ids_param="candidate_trace_ids"
        )
        where_sql, params = builder.translate([tag_leaf])
        assert "FROM traces" in where_sql

        def _sql_literal(v):
            if isinstance(v, (list, tuple)):
                return "(" + ", ".join(_sql_literal(x) for x in v) + ")"
            if isinstance(v, str):
                return "'" + v.replace("'", "''") + "'"
            return str(v)

        all_params = {
            **params,
            "project_id": project_id,
            "candidate_trace_ids": candidates,
        }
        rendered_where = where_sql.replace(
            "FROM traces", "FROM test_trace_tag_alias.traces"
        )
        for key, val in all_params.items():
            rendered_where = rendered_where.replace(f"%({key})s", _sql_literal(val))

        result = session.query(
            f"""
            SELECT trace_id
            FROM test_trace_tag_alias.spans
            WHERE project_id = toUUID('{project_id}')
              AND ({rendered_where})
            """,
            "JSONCompact",
        )
        matched_ids = [row[0] for row in json.loads(result.bytes())["data"]]
        assert matched_ids == [tagged_trace_id]
    finally:
        session.cleanup()


@pytest.mark.parametrize(
    "native_leaf",
    [
        _leaf("tag", "text", "equals", "prod"),
        _leaf("tags", "array", "contains", ["prod"]),
    ],
)
def test_eval_task_witness_descriptors_skip_native_tag_residual(native_leaf):
    """Trace classifiers project no any-span witness for native tags.

    The eval-task witness matrix must use the same ordinals, otherwise a
    tagged trace task fails closed with a read-budget error.
    """

    from tracer.selectors.eval_tasks.row_resolver import (
        _trace_any_span_filter_descriptors,
    )

    raw = _leaf("customer.tier", "text", "equals", "gold", "SPAN_ATTRIBUTE")
    plans, _ = partition_trace_filter_plans([native_leaf, raw])

    assert _trace_any_span_filter_descriptors([native_leaf]) == ()
    assert _trace_any_span_filter_descriptors([native_leaf, raw]) == (
        ("customer.tier", "SPAN_ATTRIBUTE"),
    )
    assert sum(plan.scope == "any" for plan in plans) == 1
