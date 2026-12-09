"""ADD110 step 3a: the annotation queue export leaves late-span evals out.

A queue item over a late span exports no score for that span's eval; the entry
is a not-assessed marker with a null score and a count. A non-late span's eval
still exports its score.
"""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from model_hub.views.annotation_queues import _eval_metrics_for_queue_items
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

KEY = "fi.trial.after_deadline"

pytestmark = pytest.mark.django_db


def _span(project, trace, *, late):
    now = timezone.now()
    return ObservationSpan.no_workspace_objects.create(
        id=f"s3a_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="s3a span",
        observation_type="llm",
        start_time=now - timedelta(seconds=5),
        end_time=now,
        status="OK",
        span_attributes={KEY: True} if late else {},
    )


class _Cache:
    def __init__(self, project):
        self._project = project

    def span(self, _span_id):
        return SimpleNamespace(project_id=self._project.id)


def _export(project, span):
    item = SimpleNamespace(
        id=uuid.uuid4(),
        source_type="observation_span",
        observation_span_id=span.id,
        trace_id=None,
        call_execution_id=None,
    )
    clear_workspace_context()
    with patch(
        "model_hub.views.annotation_queues.queue_item_source_is_available",
        return_value=True,
    ):
        out = _eval_metrics_for_queue_items([item], ch_cache=_Cache(project))
    return out[item.id]


def _eval(span, value):
    return EvalLogger.no_workspace_objects.create(
        trace=span.trace,
        observation_span=span,
        eval_type_id="quality",
        output_float=value,
        status="completed",
    )


@pytest.fixture
def project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"s3a {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def trace(project):
    return Trace.no_workspace_objects.create(project=project, name="s3a")


def test_export_omits_a_late_spans_score_and_counts_it(project, trace):
    late = _span(project, trace, late=True)
    _eval(late, 0.9)
    metrics = _export(project, late)
    [entry] = metrics["quality"]
    assert entry["score"] is None
    assert entry["not_assessed_count"] == 1
    assert entry["skipped_reason"] == KEY


def test_export_still_scores_a_non_late_span(project, trace):
    ok = _span(project, trace, late=False)
    _eval(ok, 0.9)
    [entry] = _export(project, ok)["quality"]
    assert entry["score"] == 0.9
    assert "not_assessed_count" not in entry
