"""A span is named by its trace and its id.

Two traces can hold the same span id. An eval or an annotation of one of the
two spans must not make a filter of the span list keep the other.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from model_hub.models.score import Score
from tracer.models.observation_span import EvalLogger
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    SpanViewListBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.tests._tdb_seed import seed_eval_loggers, seed_scores, seed_spans

pytestmark = pytest.mark.django_db

START = datetime(2026, 12, 1, 9, tzinfo=UTC)
SPAN = "same-span-id"


@pytest.fixture
def traces(project):
    """The traces ``judged`` and ``plain``, each with a span of the same id."""
    judged, plain = str(uuid.uuid4()), str(uuid.uuid4())
    seed_spans(
        {
            "project_id": str(project.id),
            "trace_id": trace,
            "id": SPAN,
            "name": "answer",
            "observation_type": "llm",
            "status": "OK",
            "start_time": START,
            "end_time": START + timedelta(seconds=1),
        }
        for trace in (judged, plain)
    )
    return judged, plain


def _listed(project, *filters, **options):
    """The spans the list shows, as (trace, span)."""
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (START - timedelta(hours=1)).isoformat(),
                (START + timedelta(hours=1)).isoformat(),
            ],
        },
    }
    builder = SpanViewListBuilder(
        project_id=str(project.id), filters=[window, *filters], **options
    )
    rows = TrajectDbQueryService().execute(*builder.build()).as_dicts()
    return {(row["trace_id"], row["span_id"]) for row in rows}


def _item(column, op, value, kind, source):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": source,
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


def test_an_eval_filter_keeps_the_pair_that_was_evaluated(
    project, traces, custom_eval_config
):
    judged, plain = traces
    seed_eval_loggers(
        [
            EvalLogger(
                trace_id=judged,
                observation_span_id=SPAN,
                custom_eval_config_id=custom_eval_config.id,
                output_float=0.9,
            )
        ]
    )
    config = str(custom_eval_config.id)
    options = {"eval_config_ids": [config]}

    above = _item(config, "greater_than", 50, "number", "EVAL_METRIC")
    assert _listed(project, above, **options) == {(judged, SPAN)}

    for wanted, trace in ((True, judged), (False, plain)):
        has_eval = _item("has_eval", "equals", wanted, "boolean", "SYSTEM_METRIC")
        assert _listed(project, has_eval, **options) == {(trace, SPAN)}


def _score(project, trace_id, label_id):
    return Score(
        source_type="observation_span",
        trace_id=trace_id,
        observation_span_id=SPAN,
        label_id=label_id,
        value={"rating": 4},
        organization_id=project.organization_id,
        tracer_project_id=project.id,
    )


def test_an_annotation_filter_keeps_the_pair_that_was_annotated(project, traces):
    judged, plain = traces
    label = str(uuid.uuid4())
    seed_scores([_score(project, judged, label)])

    for wanted, trace in ((True, judged), (False, plain)):
        item = _item("has_annotation", "equals", wanted, "boolean", "ANNOTATION")
        listed = _listed(project, item, annotation_label_ids=[label])
        assert listed == {(trace, SPAN)}
    for op, trace in (("is_not_null", judged), ("is_null", plain)):
        assert _listed(project, _item(label, op, None, "number", "ANNOTATION")) == {
            (trace, SPAN)
        }


def test_an_annotation_that_names_no_trace_is_of_every_holder(project, traces):
    judged, _ = traces
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    seed_scores([_score(project, None, first), _score(project, judged, second)])

    item = _item(first, "is_not_null", None, "number", "ANNOTATION")
    assert _listed(project, item) == {(trace, SPAN) for trace in traces}
    # Both labels together are only on the span the second one names.
    item = _item("has_annotation", "equals", True, "boolean", "ANNOTATION")
    listed = _listed(project, item, annotation_label_ids=[first, second])
    assert listed == {(judged, SPAN)}
