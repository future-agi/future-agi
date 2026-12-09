"""``has_eval`` presence counts scored (assessed) evals only.

A span, trace or session whose only evaluation is a late one (the span is
tagged ``fi.trial.after_deadline`` or the row is a persisted late skip) is
"not assessed" and must not match ``has_eval``: the same rule the scores and
pass rates already follow (``tracer.services.eval_quality``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from unittest import mock

import pytest
from django.test import override_settings

from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.services.eval_quality import LATE_SPAN_KEY, SKIP_REASON
from tracer.utils.filters import FilterEngine

HAS_EVAL = [
    {
        "column_id": "has_eval",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }
]


def _span(project, trace, *, late: bool) -> ObservationSpan:
    return ObservationSpan.objects.create(
        id=f"late_presence_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="span",
        observation_type="llm",
        status="OK",
        span_attributes={LATE_SPAN_KEY: True} if late else {},
    )


def _trace(project, project_version) -> Trace:
    return Trace.objects.create(
        project=project,
        project_version=project_version,
        name="trace",
        input={"p": 1},
        output={"r": 1},
    )


def _eval(trace, span, config, *, skipped: bool = False) -> EvalLogger:
    extra = {"status": "skipped", "skipped_reason": SKIP_REASON} if skipped else {}
    return EvalLogger.objects.create(
        trace=trace,
        observation_span=span,
        custom_eval_config=config,
        output_bool=True,
        output_float=0.9,
        **extra,
    )


def _matching(model, ids, observe_type):
    cond = FilterEngine.get_filter_conditions_for_has_eval(
        HAS_EVAL, observe_type=observe_type
    )
    return set(model.objects.filter(id__in=ids).filter(cond).values_list("id", flat=True))


@pytest.mark.integration
class TestPostgresHasEvalIgnoresLateEvals:
    @pytest.mark.parametrize("observe_type", ["span", "trace"])
    @pytest.mark.parametrize("how", ["late_span", "late_skip"])
    def test_only_late_eval_does_not_match(
        self, db, project, project_version, custom_eval_config, observe_type, how
    ):
        trace = _trace(project, project_version)
        span = _span(project, trace, late=how == "late_span")
        _eval(trace, span, custom_eval_config, skipped=how == "late_skip")
        if observe_type == "span":
            assert _matching(ObservationSpan, [span.id], "span") == set()
        else:
            assert _matching(Trace, [trace.id], "trace") == set()

    @pytest.mark.parametrize("observe_type", ["span", "trace"])
    def test_scored_eval_still_matches(
        self, db, project, project_version, custom_eval_config, observe_type
    ):
        trace = _trace(project, project_version)
        span = _span(project, trace, late=False)
        _eval(trace, span, custom_eval_config)
        if observe_type == "span":
            assert _matching(ObservationSpan, [span.id], "span") == {span.id}
        else:
            assert _matching(Trace, [trace.id], "trace") == {trace.id}

    def test_mixed_late_and_scored_matches_once(
        self, db, project, project_version, custom_eval_config
    ):
        trace = _trace(project, project_version)
        scored = _span(project, trace, late=False)
        late = _span(project, trace, late=True)
        _eval(trace, scored, custom_eval_config)
        _eval(trace, late, custom_eval_config)
        _eval(trace, scored, custom_eval_config, skipped=True)
        assert _matching(ObservationSpan, [scored.id, late.id], "span") == {
            scored.id
        }
        cond = FilterEngine.get_filter_conditions_for_has_eval(
            HAS_EVAL, observe_type="trace"
        )
        assert list(Trace.objects.filter(id=trace.id).filter(cond)) == [trace]


def test_postgres_presence_routes_through_the_scored_projection():
    cond = FilterEngine.get_filter_conditions_for_has_eval(
        HAS_EVAL, observe_type="span"
    )
    sql = str(ObservationSpan.objects.filter(cond).query)
    assert "fi.trial.after_deadline" in sql
    assert "skipped_reason" in sql


# ---------------------------------------------------------------------------
# ClickHouse: exact graph predicate and session list membership
# ---------------------------------------------------------------------------

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
CONFIG_ID = "22222222-2222-4222-8222-222222222222"


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@override_settings(CH25_EVAL_LOGGER_TABLE="tracer_eval_logger")
def test_exact_graph_has_eval_leaves_out_late_evals(observe_type):
    from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
        _compile_has_eval_filter,
    )

    query = mock.MagicMock()
    query.values_list.return_value = [CONFIG_ID]
    objects = mock.MagicMock()
    objects.filter.return_value = query
    with mock.patch(
        "tracer.models.custom_eval_config.CustomEvalConfig.objects", objects
    ):
        predicate, required, params = _compile_has_eval_filter(
            config={"filter_op": "equals", "filter_value": True},
            project_id=PROJECT_ID,
            observe_type=observe_type,
        )
    assert required is True
    assert "late_skip_reason" in predicate
    assert "late_span" in predicate
    assert params["late_skip_reason"] == SKIP_REASON
    assert params["eval_scope_project_id"] == PROJECT_ID
    assert params["project_eval_config_ids"] == (CONFIG_ID,)


@pytest.mark.unit
@pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_session_list_has_eval_membership_leaves_out_late_evals(table):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SessionListQueryBuilderV2,
    )

    now = datetime(2026, 7, 31, 12, 0)
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (now - timedelta(days=1)).isoformat(),
                (now + timedelta(days=1)).isoformat(),
            ],
        },
    }
    leaf = {
        "column_id": "has_eval",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    }
    with override_settings(CH25_EVAL_LOGGER_TABLE=table):
        builder = SessionListQueryBuilderV2(
            project_id=PROJECT_ID,
            filters=[window, leaf],
            eval_config_ids=[CONFIG_ID],
            bounded_internal_scan=True,
        )
        sql, params = builder.build_filter_match_query([str(uuid.uuid4())])
    members = sql.split("live_candidate_eval_trace_ids AS (", 1)[1]
    assert "late_skip_reason" in members
    assert "late_span" in members
    assert params["late_skip_reason"] == SKIP_REASON


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
@override_settings(CH25_EVAL_LOGGER_TABLE="tracer_eval_logger")
def test_exact_graph_plan_accepts_the_scored_has_eval_leaf(observe_type):
    from tracer.services.clickhouse.query_builders.exact_graph_predicates import (
        compile_exact_graph_row_predicates,
    )

    query = mock.MagicMock()
    query.values_list.return_value = [CONFIG_ID]
    objects = mock.MagicMock()
    objects.filter.return_value = query
    time_leaf = {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"],
        },
    }
    with mock.patch(
        "tracer.models.custom_eval_config.CustomEvalConfig.objects", objects
    ):
        plan = compile_exact_graph_row_predicates(
            [time_leaf, HAS_EVAL[0]],
            project_id=PROJECT_ID,
            observe_type=observe_type,
        )
    assert "late_skip_reason" in plan.predicates[0]
    assert SKIP_REASON in plan.params.values()
