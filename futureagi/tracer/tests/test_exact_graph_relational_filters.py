"""Exact system-graph relation and complement compiler contracts.

These tests pin SQL shape only. They make no ClickHouse calls and are not
performance benchmarks.
"""

from __future__ import annotations

from datetime import datetime
from unittest import mock

import pytest

from tracer.services.clickhouse.query_builders.agent_graph import AgentGraphQueryBuilder
from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
    compile_exact_graph_row_predicates,
    strip_bounded_eval_late_span_lookups,
)
from tracer.services.clickhouse.query_builders.time_series import (
    TimeSeriesQueryBuilder,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-4222-8222-222222222222"
ANNOTATION_LABEL_ID = "33333333-3333-4333-8333-333333333333"
SECOND_ANNOTATION_LABEL_ID = "55555555-5555-4555-8555-555555555555"
ANNOTATOR_ID = "44444444-4444-4444-8444-444444444444"
START = datetime(2026, 1, 1)
END = datetime(2026, 2, 1)


def _time_filter() -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"],
        },
    }


def _eval_filter() -> dict:
    return {
        "column_id": EVAL_CONFIG_ID,
        "filter_config": {
            "col_type": "EVAL_METRIC",
            "filter_type": "number",
            "filter_op": "greater_than_or_equal",
            "filter_value": 80,
        },
    }


def _annotation_filter() -> dict:
    return {
        "column_id": ANNOTATION_LABEL_ID,
        "filter_config": {
            "col_type": "ANNOTATION",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "approved",
        },
    }


def _end_user_filter() -> dict:
    return {
        "column_id": "user_id",
        "filter_config": {
            "col_type": "TRACE_END_USER",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "customer-42",
        },
    }


def _patch_eval_resolution():
    values = mock.MagicMock()
    values.__iter__ = lambda self: iter([EVAL_CONFIG_ID])
    values.first.return_value = None
    query = mock.MagicMock()
    query.exists.return_value = True
    query.filter.return_value = query
    query.values_list.return_value = values
    objects = mock.MagicMock()
    objects.filter.return_value = query
    templates = mock.MagicMock()
    templates.filter.return_value.values.return_value.first.return_value = None
    return (
        mock.patch(
            "tracer.models.custom_eval_config.CustomEvalConfig.objects",
            objects,
        ),
        mock.patch(
            "model_hub.models.evals_metric.EvalTemplate.no_workspace_objects",
            templates,
        ),
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("observe_type", "identity_sql"),
    [
        ("trace", "trace_id IN ("),
        ("span", "tuple(trace_id, id) IN ("),
    ],
)
def test_eval_metric_filter_reads_only_eval_relation(observe_type, identity_sql):
    patch_configs, patch_templates = _patch_eval_resolution()
    with patch_configs, patch_templates:
        plan = compile_exact_graph_row_predicates(
            [_time_filter(), _eval_filter()],
            project_id=PROJECT_ID,
            observe_type=observe_type,
        )

    assert len(plan.predicates) == 1
    predicate = plan.predicates[0]
    assert identity_sql in predicate
    assert "FROM tracer_eval_logger" in predicate
    assert "AS eval_scan" in predicate
    assert "LIMIT 1 BY eval_scan.id" in predicate
    # The late rule adds one bounded, project-scoped spans lookup on purpose.
    assert predicate.count("FROM spans") == 1
    assert predicate.count("FROM spans FINAL WHERE project_id = toUUID(") == 1
    assert "%(graph_filter_1_eval_scope_project_id)s" in predicate
    assert plan.params["graph_filter_1_eval_scope_project_id"] == PROJECT_ID
    assert plan.required_matches == (True,)
    assert plan.output_window_only == (False,)
    assert plan.params["graph_filter_1_eval_cfg_1"] == (EVAL_CONFIG_ID,)


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_annotation_filter_uses_one_strictly_project_scoped_score_read(observe_type):
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), _annotation_filter()],
        project_id=PROJECT_ID,
        observe_type=observe_type,
    )

    predicate = plan.predicates[0]
    assert predicate.count("FROM model_hub_score AS s FINAL") == 1
    assert "s.tracer_project_id = toUUID(" in predicate
    assert "s._peerdb_is_deleted = 0" in predicate
    assert "graph_relation_entity_key" in predicate
    assert "FROM spans" not in predicate
    assert plan.params["graph_filter_1_relation_project_id"] == PROJECT_ID
    assert plan.params["graph_filter_1_ann_1"] == "approved"


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("wants_complete", [True, False])
def test_has_annotation_uses_all_configured_labels_with_correct_boolean_algebra(
    observe_type,
    wants_complete,
):
    has_annotation = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": wants_complete,
        },
    }
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), has_annotation],
        project_id=PROJECT_ID,
        observe_type=observe_type,
        annotation_label_ids=[ANNOTATION_LABEL_ID, SECOND_ANNOTATION_LABEL_ID],
    )

    assert len(plan.predicates) == 2
    assert all("s.label_id = toUUID(" in predicate for predicate in plan.predicates)
    assert all("s._peerdb_is_deleted = 0" in predicate for predicate in plan.predicates)
    assert plan.required_matches == (wants_complete, wants_complete)
    if wants_complete:
        assert plan.match_condition_groups == (((0, True),), ((1, True),))
    else:
        # Incomplete means at least one configured label is missing, not that
        # every label must be missing.
        assert plan.match_condition_groups == (((0, False), (1, False)),)
    assert plan.params["graph_filter_1_annotation_label_1"] == ANNOTATION_LABEL_ID
    assert (
        plan.params["graph_filter_1_requirement_1_annotation_label_1"]
        == SECOND_ANNOTATION_LABEL_ID
    )


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@pytest.mark.parametrize("wants_complete", [True, False])
def test_has_annotation_with_no_configured_labels_is_exact(
    observe_type,
    wants_complete,
):
    has_annotation = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": wants_complete,
        },
    }
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), has_annotation],
        project_id=PROJECT_ID,
        observe_type=observe_type,
        annotation_label_ids=[],
    )

    assert plan.predicates == ("1 = 1",)
    assert plan.required_matches == (wants_complete,)
    assert plan.match_condition_groups == (((0, wants_complete),),)
    assert plan.params == {}


@pytest.mark.unit
@pytest.mark.parametrize("column_id", ["has_eval", "has_annotation", "my_annotations"])
@pytest.mark.parametrize(
    ("filter_op", "expected"), [("is_null", "0 = 1"), ("is_not_null", "1 = 1")]
)
def test_boolean_meta_presence_operators_compile_a_total_flag(
    column_id,
    filter_op,
    expected,
):
    # These flags are derived per row and never NULL, so the graph compiles a
    # constant instead of rejecting the leaf as an unsupported shape.
    leaf = {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": filter_op,
            "filter_value": None,
        },
    }
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), leaf],
        project_id=PROJECT_ID,
        observe_type="trace",
        annotation_label_ids=[ANNOTATION_LABEL_ID, SECOND_ANNOTATION_LABEL_ID],
    )

    assert plan.predicates == (expected,)
    assert plan.match_condition_groups == (((0, True),),)


@pytest.mark.unit
@pytest.mark.parametrize("wants_complete", [True, False])
def test_has_annotation_not_equals_negates_the_requested_completeness(wants_complete):
    leaf = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "not_equals",
            "filter_value": wants_complete,
        },
    }
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), leaf],
        project_id=PROJECT_ID,
        observe_type="trace",
        annotation_label_ids=[ANNOTATION_LABEL_ID, SECOND_ANNOTATION_LABEL_ID],
    )

    negated = not wants_complete
    assert plan.required_matches == (negated, negated)
    if negated:
        assert plan.match_condition_groups == (((0, True),), ((1, True),))
    else:
        assert plan.match_condition_groups == (((0, False), (1, False)),)


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_has_annotation_incomplete_renders_or_of_missing_labels(observe_type):
    has_annotation = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": False,
        },
    }
    query, _params = TimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=[_time_filter(), has_annotation],
        interval="day",
        exact_snapshot=True,
        observe_type=observe_type,
        start_date=START,
        end_date=END,
        annotation_label_ids=[ANNOTATION_LABEL_ID, SECOND_ANNOTATION_LABEL_ID],
    ).build()

    if observe_type == "trace":
        assert "(graph_match_0 = 0 OR graph_match_1 = 0)" in query
    else:
        assert "(graph_row_match_0 = 0 OR graph_row_match_1 = 0)" in query


@pytest.mark.unit
def test_agent_graph_uses_the_same_missing_label_or_contract():
    has_annotation = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": False,
        },
    }
    query, _params = AgentGraphQueryBuilder(
        project_id=PROJECT_ID,
        filters=[_time_filter(), has_annotation],
        annotation_label_ids=[ANNOTATION_LABEL_ID, SECOND_ANNOTATION_LABEL_ID],
    ).build()

    assert "(graph_match_0 = 0 OR graph_match_1 = 0)" in query


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_score_identity_prefers_the_view_authoritative_key(observe_type):
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), _annotation_filter()],
        project_id=PROJECT_ID,
        observe_type=observe_type,
    )

    predicate = plan.predicates[0]
    has_span = "notEmpty(ifNull(s.observation_span_id, ''))"
    valid_trace = "NOT isNull(s.trace_id)"
    if observe_type == "span":
        assert f"if({has_span}, concat('span:'" in predicate
        assert f"if(NOT ({has_span}) AND ({valid_trace}" in predicate
    else:
        assert f"if({valid_trace}" in predicate
        assert "if(NOT (NOT isNull(s.trace_id)" in predicate
        assert f"AND ({has_span}), concat('span:'" in predicate


@pytest.mark.unit
def test_end_user_filter_expands_curated_and_remapped_ids_without_spans_subquery():
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), _end_user_filter()],
        project_id=PROJECT_ID,
        observe_type="trace",
    )

    predicate = plan.predicates[0]
    assert predicate.count("FROM end_users AS eu FINAL") == 1
    assert predicate.count("FROM end_user_id_remap FINAL") == 1
    assert "eu.project_id = toUUID(" in predicate
    assert "graph_relation_end_user_id" in predicate
    assert "FROM spans" not in predicate
    assert plan.params["graph_filter_1_relation_project_id"] == PROJECT_ID


@pytest.mark.unit
def test_negative_end_user_filter_requires_no_matching_sibling():
    negative_filter = _end_user_filter()
    negative_filter["filter_config"]["filter_op"] = "not_equals"

    plan = compile_exact_graph_row_predicates(
        [_time_filter(), negative_filter],
        project_id=PROJECT_ID,
        observe_type="trace",
    )

    assert len(plan.predicates) == 1
    assert plan.required_matches == (False,)
    assert "end_user_id IN (" in plan.predicates[0]
    assert "NOT (" not in plan.predicates[0]


@pytest.mark.unit
def test_null_end_user_filter_uses_direct_presence_without_relation_scan():
    null_filter = _end_user_filter()
    null_filter["filter_config"].update(
        filter_op="is_null",
        filter_value=None,
    )

    plan = compile_exact_graph_row_predicates(
        [_time_filter(), null_filter],
        project_id=PROJECT_ID,
        observe_type="trace",
    )

    assert plan.required_matches == (False,)
    assert "NOT isNull(end_user_id)" in plan.predicates[0]
    assert "FROM end_users" not in plan.predicates[0]


@pytest.mark.unit
def test_negative_global_annotator_is_existence_and_no_match_requirements():
    annotator_filter = {
        "column_id": "annotator",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "annotator",
            "filter_op": "not_in",
            "filter_value": [ANNOTATOR_ID],
        },
    }

    plan = compile_exact_graph_row_predicates(
        [_time_filter(), annotator_filter],
        project_id=PROJECT_ID,
        observe_type="trace",
    )

    assert len(plan.predicates) == 2
    assert plan.required_matches == (True, False)
    assert all("FROM model_hub_score AS s FINAL" in p for p in plan.predicates)
    assert "s.annotator_id IN" not in plan.predicates[0]
    assert "s.annotator_id IN" in plan.predicates[1]
    assert plan.params["graph_filter_1_requirement_1_annotators_1"] == (ANNOTATOR_ID,)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("operator", "value", "expected_ranges"),
    [
        ("not_equals", "2026-01-10T12:34:56.123456Z", 1),
        (
            "not_between",
            ["2026-01-10T00:00:00Z", "2026-01-12T00:00:00Z"],
            1,
        ),
    ],
)
def test_datetime_complements_are_contribution_predicates_not_trace_flags(
    operator,
    value,
    expected_ranges,
):
    complement = {
        "column_id": "start_time",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": operator,
            "filter_value": value,
        },
    }
    plan = compile_exact_graph_row_predicates(
        [_time_filter(), complement],
        project_id=PROJECT_ID,
        observe_type="trace",
    )

    assert plan.predicates == ()
    assert len(plan.contribution_predicates) == expected_ranges
    assert "fromUnixTimestamp64Micro" in plan.contribution_predicates[0]
    assert set(plan.params) == {
        "graph_datetime_0_start",
        "graph_datetime_0_end",
    }


@pytest.mark.unit
def test_combined_relations_and_attributes_keep_one_compact_spans_source():
    scalar_filter = {
        "column_id": "final_status",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["Rechazado", "Aprobado"],
        },
    }
    patch_configs, patch_templates = _patch_eval_resolution()
    with patch_configs, patch_templates:
        query, params = TimeSeriesQueryBuilder(
            project_id=PROJECT_ID,
            filters=[
                _time_filter(),
                _eval_filter(),
                _annotation_filter(),
                _end_user_filter(),
                scalar_filter,
            ],
            interval="day",
            exact_snapshot=True,
            observe_type="trace",
            start_date=START,
            end_date=END,
        ).build()

    # One compact graph source, plus the eval late rule's bounded,
    # project-scoped lookup (added on purpose); nothing else reads spans.
    assert query.count("FROM spans") == 2
    assert query.count("FROM spans FINAL") == 1
    assert "FROM spans FINAL WHERE project_id = toUUID(" in query
    assert "argMax(" in query
    assert "AS graph_physical_versions" in query
    # The bounded late-span lookup reads the eval rows' own ids a second time;
    # outside that one lookup the eval relation is read exactly once.
    unbounded, eval_lookups = strip_bounded_eval_late_span_lookups(
        query, scope_param="graph_filter_1_eval_scope_project_id"
    )
    assert eval_lookups == 1
    assert unbounded.count("FROM tracer_eval_logger") == 1
    assert unbounded.count("AS eval_scan") == 1
    assert query.count("FROM model_hub_score AS s FINAL") == 1
    assert query.count("FROM end_users AS eu FINAL") == 1
    assert "additional_table_filters" not in query
    assert "SAMPLE" not in query.upper()
    assert "OVER (PARTITION BY trace_id) AS graph_match_" not in query
    assert "GROUP BY trace_id, graph_bucket, graph_in_output_window" in query
    assert "groupArrayIf(" in query
    assert "ARRAY JOIN graph_output_buckets" in query
    assert "sum(tupleElement(graph_output_bucket, 2))" in query
    assert "greatest(sum(tupleElement(graph_output_bucket, 5)), 1)" in query

    prewhere = query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0]
    assert "project_id" in prewhere and "start_time" in prewhere
    assert "attrs_" not in prewhere
    # The attribute checks read the query with the one bounded lookup removed.
    compact_suffix = unbounded.split(") AS graph_physical_versions", 1)[1]
    assert "attrs_string" not in compact_suffix
    assert "attrs_number" not in compact_suffix
    assert "attrs_bool" not in compact_suffix
    assert "attributes_extra" not in compact_suffix
    assert params["graph_witness_start_date"] < START
    assert params["graph_witness_end_date"] > END


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_negative_relation_requirement_is_applied_at_the_correct_scope(observe_type):
    no_annotations = {
        "column_id": "has_annotation",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": False,
        },
    }
    query, _params = TimeSeriesQueryBuilder(
        project_id=PROJECT_ID,
        filters=[_time_filter(), no_annotations],
        interval="day",
        exact_snapshot=True,
        observe_type=observe_type,
        start_date=START,
        end_date=END,
    ).build()

    if observe_type == "trace":
        assert "max(graph_bucket_match_0) AS graph_match_0" in query
        assert "HAVING graph_match_0 = 0" in query
        assert "max(toUInt8(ifNull((NOT" not in query
    else:
        assert "graph_bucket_match_0" not in query
        assert "toUInt8(ifNull((arrayExists(" in query
        assert "graph_row_match_0 = 0" in query


@pytest.mark.unit
@pytest.mark.parametrize(
    "kind,op,value,proven",
    [
        ("number", "equals", 2, True),
        ("number", "equals", 0, False),
        ("text", "in", [0, 2], True),
        ("number", "not_equals", 2, False),
        ("number", "is_null", None, False),
        ("boolean", "equals", False, False),
    ],
)
def test_span_witness_keeps_relation_siblings_and_requires_value_proof(
    kind, op, value, proven
):
    scalar = {
        "column_id": "score",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }
    if op == "in":
        scalar["filter_config"]["attribute_value_types"] = ["number", "number"]
    patches = _patch_eval_resolution()
    with patches[0], patches[1]:
        builder = TimeSeriesQueryBuilder(
            project_id=PROJECT_ID,
            interval="day",
            filters=[scalar, _eval_filter(), _annotation_filter()],
            observe_type="span",
            exact_snapshot=True,
            start_date=START,
            end_date=END,
        )
        plan = builder._exact_span_candidate_plan()
        assert (plan is not None) == proven
        if op == "in":
            # Typed zero permits a key-only superset, not raw value narrowing.
            assert (
                plan.raw_graph_value_witness_predicate == plan.raw_key_witness_predicate
            )
            assert "span_attr_num[" not in plan.raw_graph_value_witness_predicate
        sql, _ = builder.build_exact_span_partition(
            partition_start=START, partition_end=END
        )
    assert ("graph_filter_span_seed_" in sql) == proven
    assert "FROM tracer_eval_logger" in sql and "FROM model_hub_score" in sql
    assert all(f"graph_row_match_{i} = 1" in sql for i in range(3))


_EVAL_WINDOW_SQL = (
    "SELECT toString(eval_scan.trace_id), ifNull(eval_scan.observation_span_id, '') "
    "FROM tracer_eval_logger AS eval_scan WHERE eval_scan.custom_eval_config_id "
    "IN %(eval_cfg_1)s"
)


def _eval_like_predicate(*, window_sql=_EVAL_WINDOW_SQL, extra="", **scope):
    from tracer.services.eval_quality import ch_eval_not_assessed_expr

    not_assessed, params = ch_eval_not_assessed_expr(
        "latest_eval", window_sql, **(scope or {"project_param": "project_id"})
    )
    return (
        "trace_id IN (SELECT toString(latest_eval.trace_id) "
        "FROM tracer_eval_logger AS latest_eval "
        f"WHERE NOT {not_assessed}{extra})",
        {**params, "eval_cfg_1": (EVAL_CONFIG_ID,)},
    )


def _compile_with_translated(predicate, params):
    from tracer.services.clickhouse.v2.query_builders.filters import (
        ClickHouseFilterBuilderV2,
    )

    with mock.patch.object(
        ClickHouseFilterBuilderV2, "translate", return_value=(predicate, params)
    ):
        return compile_exact_graph_row_predicates(
            [_time_filter(), _eval_filter()],
            project_id=PROJECT_ID,
            observe_type="trace",
        )


@pytest.mark.unit
def test_guard_allows_exactly_the_bounded_project_scoped_eval_lookup():
    plan = _compile_with_translated(*_eval_like_predicate())

    predicate = plan.predicates[0]
    assert predicate.count("FROM spans FINAL") == 1
    assert "project_id = toUUID(%(graph_filter_1_eval_scope_project_id)s)" in predicate
    assert "%(project_id)s" not in predicate
    assert plan.params["graph_filter_1_eval_scope_project_id"] == PROJECT_ID


@pytest.mark.unit
@pytest.mark.parametrize(
    "predicate_factory",
    [
        # A second, unbounded spans read next to the allowed lookup.
        lambda: _eval_like_predicate(
            extra=" AND trace_id IN (SELECT trace_id FROM spans WHERE 1)"
        ),
        # The lookup's own window reads spans instead of the eval rows.
        lambda: _eval_like_predicate(
            window_sql="SELECT toString(trace_id), id FROM spans"
        ),
        # An org-wide scope is not the eval's own project scope.
        lambda: _eval_like_predicate(project_ids_param="project_ids"),
    ],
    ids=["extra-spans-read", "window-reads-spans", "not-project-scoped"],
)
def test_guard_refuses_eval_predicates_beyond_the_bounded_lookup(predicate_factory):
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
    )

    with pytest.raises(UnsupportedFilterShapeError, match="another spans read"):
        _compile_with_translated(*predicate_factory())


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_eval_value_filter_applies_the_late_rule_in_the_graph(observe_type):
    from tracer.utils.late_span import LATE_SPAN_KEY

    patch_configs, patch_templates = _patch_eval_resolution()
    with patch_configs, patch_templates:
        plan = compile_exact_graph_row_predicates(
            [_time_filter(), _eval_filter()],
            project_id=PROJECT_ID,
            observe_type=observe_type,
        )

    predicate = plan.predicates[0]
    # A matching eval row is kept only when it is NOT "not assessed": an eval
    # whose span carries the late marker is excluded, a scored one matches.
    assert "AND NOT ifNull((latest_eval.target_type = 'span'" in predicate
    assert "late_span.is_deleted = 0" in predicate
    assert plan.params["graph_filter_1_late_key"] == LATE_SPAN_KEY
    # The marker lookup covers only the eval rows' own (trace, span) ids.
    assert (
        "(toString(trace_id), id) IN (SELECT toString(eval_scan.trace_id), "
        "ifNull(eval_scan.observation_span_id, '') FROM tracer_eval_logger AS eval_scan"
    ) in predicate


def _has_eval_leaf() -> dict:
    return {
        "column_id": "has_eval",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }


def _compile_has_eval_with(predicate, params):
    with mock.patch(
        "tracer.services.clickhouse.query_builders.exact_graph_predicates."
        "_compile_has_eval_filter",
        return_value=(predicate, True, params),
    ):
        return compile_exact_graph_row_predicates(
            [_time_filter(), _has_eval_leaf()],
            project_id=PROJECT_ID,
            observe_type="trace",
        )


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_has_eval_leaf_keeps_exactly_its_bounded_lookup(observe_type):
    patch_configs, patch_templates = _patch_eval_resolution()
    with patch_configs, patch_templates:
        plan = compile_exact_graph_row_predicates(
            [_time_filter(), _has_eval_leaf()],
            project_id=PROJECT_ID,
            observe_type=observe_type,
        )

    predicate = plan.predicates[0]
    assert predicate.count("FROM spans FINAL") == 1
    assert "%(project_id)s" not in predicate
    assert plan.params["graph_filter_1_eval_scope_project_id"] == PROJECT_ID
    unbounded, lookups = strip_bounded_eval_late_span_lookups(
        predicate, scope_param="graph_filter_1_eval_scope_project_id"
    )
    assert lookups == 1
    assert "FROM spans" not in unbounded


@pytest.mark.unit
def test_has_eval_guard_allows_the_bounded_eval_scoped_lookup():
    predicate, params = _eval_like_predicate(project_param="eval_scope_project_id")
    plan = _compile_has_eval_with(
        predicate, {**params, "eval_scope_project_id": PROJECT_ID}
    )

    predicate = plan.predicates[0]
    assert predicate.count("FROM spans FINAL") == 1
    assert "project_id = toUUID(%(graph_filter_1_eval_scope_project_id)s)" in predicate
    assert plan.params["graph_filter_1_eval_scope_project_id"] == PROJECT_ID


@pytest.mark.unit
@pytest.mark.parametrize(
    "predicate_factory",
    [
        # A second, unbounded spans read next to the allowed lookup.
        lambda: _eval_like_predicate(
            extra=" AND trace_id IN (SELECT trace_id FROM spans WHERE 1)",
            project_param="eval_scope_project_id",
        ),
        # The lookup's own window reads spans instead of the eval rows.
        lambda: _eval_like_predicate(
            window_sql="SELECT toString(trace_id), id FROM spans",
            project_param="eval_scope_project_id",
        ),
        # An org-wide scope is not the leaf's own project scope.
        lambda: _eval_like_predicate(project_ids_param="eval_scope_project_ids"),
        # A scope bound under a name the leaf does not own.
        lambda: _eval_like_predicate(project_param="project_id"),
    ],
    ids=[
        "extra-spans-read",
        "window-reads-spans",
        "not-project-scoped",
        "foreign-scope-param",
    ],
)
def test_has_eval_guard_refuses_spans_reads_beyond_the_bounded_lookup(
    predicate_factory,
):
    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
    )

    with pytest.raises(UnsupportedFilterShapeError, match="another spans read"):
        _compile_has_eval_with(*predicate_factory())
