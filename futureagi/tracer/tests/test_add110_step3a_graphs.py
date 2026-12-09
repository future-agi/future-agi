"""ADD110 step 3a: GraphEngine eval readers exclude late-span evals.

A late span (span_attributes {"fi.trial.after_deadline": true}) is left out of
every score and counted in ``not_assessed_count``; a non-late scored eval still
scores. Real Postgres models; the read-side only.
"""

import uuid
from datetime import datetime, timedelta

import pytest
from django.utils import timezone

from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.utils.graphs import GraphEngine

pytestmark = pytest.mark.django_db

KEY = "fi.trial.after_deadline"


def _span(project, trace, attrs):
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="s",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        span_attributes=attrs,
    )


def _eval(span, config, value):
    return EvalLogger.objects.create(
        trace=span.trace,
        observation_span=span,
        target_type="span",
        custom_eval_config=config,
        eval_type_id="CustomPromptEvaluator",
        output_float=value,
        output_metadata={},
        results_tags=[],
        results_explanation={},
        eval_tags=[],
        eval_explanation="",
        output_str_list=[],
        status="completed",
        error=False,
    )


@pytest.fixture
def world(project, trace, custom_eval_config):
    ok = _span(project, trace, {})
    late = _span(project, trace, {KEY: True})
    ok_eval = _eval(ok, custom_eval_config, 0.8)
    late_eval = _eval(late, custom_eval_config, 0.2)
    return ok, late, ok_eval, late_eval, custom_eval_config


def _engine(spans, prop="average"):
    engine = GraphEngine.__new__(GraphEngine)
    engine.property = prop
    engine.interval = "day"
    now = datetime.utcnow()
    engine.timestamps = [
        {"start": now - timedelta(days=2), "end": now + timedelta(days=2)}
    ]
    engine.objects = spans
    engine.primary_traffic = {}
    return engine


def test_process_eval_config_excludes_late_and_counts_it(world):
    ok, late, _ok_eval, _late_eval, config = world
    engine = _engine([ok, late])
    loggers = engine._truncate_timestamp(
        EvalLogger.objects.select_related("custom_eval_config", "trace").filter(
            observation_span_id__in=[ok.id, late.id]
        )
    )
    out = engine._process_eval_config(
        config_id=config.id, loggers=loggers, metric=None, config_map={}
    )
    point = out["data"][0]
    assert point["value"] == 80.0 or point["value"] == 0.8
    assert point["count"] == 1
    assert point["not_assessed_count"] == 1


def test_process_eval_config_all_late_is_not_a_zero(world):
    _ok, late, _ok_eval, _late_eval, config = world
    engine = _engine([late])
    loggers = engine._truncate_timestamp(
        EvalLogger.objects.filter(observation_span_id=late.id)
    )
    out = engine._process_eval_config(
        config_id=config.id, loggers=loggers, metric=None, config_map={}
    )
    point = out["data"][0]
    assert point["value"] is None
    assert point["count"] == 0
    assert point["not_assessed_count"] == 1


def test_primary_traffic_excludes_late_eval_rows(world):
    ok, late, ok_eval, late_eval, _config = world
    engine = _engine([ok_eval, late_eval])
    traffic = engine.get_primary_traffic(
        observe_type="span", req_data_config={"type": "EVAL"}
    )
    ids = [i for logs in traffic.values() for i in logs]
    assert ok_eval.id in ids
    assert late_eval.id not in ids
