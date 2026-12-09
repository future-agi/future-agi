"""ADD110 step 3a: exports and gates leave late-span evals out of quality.

A late span (``fi.trial.after_deadline`` true) has its eval excluded from the
dataset-source failure scan, the bulk dataset eval export and the upstream
gate, and is counted as not assessed. A non-late scored eval still scores.
"""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observation_span import EvalLogger, ObservationSpan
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


@pytest.fixture
def world(project):
    trace = Trace.no_workspace_objects.create(project=project, name="s3a")
    return SimpleNamespace(
        project=project,
        trace=trace,
        late=_span(project, trace, late=True),
        ok=_span(project, trace, late=False),
    )


# ---- dataset_sources._eval_results / _failing_sources -----------------------


def _fail(world, span, **extra):
    return EvalLogger.no_workspace_objects.create(
        trace=world.trace,
        observation_span=span,
        status="completed",
        output_bool=False,
        custom_eval_config=extra.pop("config", None),
        **extra,
    )


def test_eval_results_leave_out_a_late_spans_eval(world):
    from tracer.services.dataset_sources import _eval_results

    late = _fail(world, world.late)
    scored = _fail(world, world.ok)
    ids = set(_eval_results(world.project, None).values_list("id", flat=True))
    assert scored.id in ids
    assert late.id not in ids


def test_failing_sources_ignore_a_late_only_failure(world):
    from tracer.services.dataset_sources import _failing_sources

    _fail(world, world.late)
    traces, _sessions = _failing_sources(world.project, None)
    assert traces == set()


def test_failing_sources_keep_a_scored_failure(world):
    from tracer.services.dataset_sources import _failing_sources

    _fail(world, world.late)
    _fail(world, world.ok)
    traces, _sessions = _failing_sources(world.project, None)
    assert traces == {str(world.trace.id)}


# ---- tracer.tasks.dataset eval_metrics export --------------------------------


@pytest.fixture
def dataset(world, user):
    return Dataset.objects.create(
        id=uuid.uuid4(),
        name="s3a",
        organization=world.project.organization,
        workspace=world.project.workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user=user,
    )


def _eval_cell(world, dataset, span):
    column = Column.objects.create(
        id=uuid.uuid4(),
        name="eval_metrics",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    mapping = [
        {
            "column_id": str(column.id),
            "column_name": "eval_metrics",
            "span_field": "eval_metrics",
        }
    ]
    from tracer.tasks.dataset import write_spans_to_dataset

    clear_workspace_context()
    row = {"id": span.id, "project_id": str(world.project.id)}
    with (
        patch("tracer.tasks.dataset._export_span_rows", return_value={span.id: row}),
        patch("tracer.services.clickhouse.v2.get_reader", return_value=MagicMock()),
    ):
        write_spans_to_dataset(
            [span.id],
            str(dataset.id),
            mapping,
            project_id=str(world.project.id),
            org_id=str(world.project.organization_id),
        )
    return json.loads(Cell.objects.get(dataset=dataset, column=column).value)


def _score(world, span, key, value):
    return EvalLogger.no_workspace_objects.create(
        trace=world.trace,
        observation_span=span,
        eval_type_id=key,
        output_float=value,
        status="completed",
    )


def test_dataset_export_omits_a_late_spans_score_and_counts_it(world, dataset):
    _score(world, world.late, "quality", 0.9)
    cell = _eval_cell(world, dataset, world.late)
    entry = cell["quality"]
    assert entry["score"] is None
    assert entry["not_assessed_count"] == 1
    assert entry["skipped_reason"] == KEY


def test_dataset_export_still_scores_a_non_late_span(world, dataset):
    _score(world, world.ok, "quality", 0.9)
    cell = _eval_cell(world, dataset, world.ok)
    assert cell["quality"]["score"] == 0.9
    assert "not_assessed_count" not in cell["quality"]


# ---- eval_tasks.gates.upstream_gate ------------------------------------------


def _gate_case(world, span, config):
    task_id = str(uuid.uuid4())
    EvalLogger.no_workspace_objects.create(
        trace=world.trace,
        observation_span=span,
        target_type="span",
        eval_task_id=task_id,
        custom_eval_config=config,
        status="completed",
        output_bool=True,
    )
    task = SimpleNamespace(
        run_condition={
            "task_id": task_id,
            "eval_config_id": str(config.id),
            "operator": "eq",
            "value": True,
        }
    )
    entry = SimpleNamespace(
        target_type="span",
        observation_span_id=span.id,
        trace_id=world.trace.id,
        trace_session_id=None,
    )
    return task, entry


def test_upstream_gate_does_not_pass_on_a_late_spans_result(world, custom_eval_config):
    from tracer.services.eval_tasks import gates

    task, entry = _gate_case(world, world.late, custom_eval_config)
    assert (
        gates.upstream_gate(task, entry, attempt=gates.MAX_UPSTREAM_ATTEMPTS)
        == gates.UPSTREAM_MISSING
    )
    with pytest.raises(gates.UpstreamPending):
        gates.upstream_gate(task, entry, attempt=1)


def test_upstream_gate_passes_on_a_non_late_spans_result(world, custom_eval_config):
    from tracer.services.eval_tasks import gates

    task, entry = _gate_case(world, world.ok, custom_eval_config)
    assert gates.upstream_gate(task, entry) is None
