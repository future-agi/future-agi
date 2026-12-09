"""The eval task engine records each composite child's run once.

An Observe eval task runs a composite on a span entry through the engine's
span call. Each child of the composite (each seat of a jury) records one row in
the task's usage ledger, under the id of the usage event it emits. A worker
that runs the entry again records nothing new and emits the ids it emitted
before. Two entries are recorded apart, including the new entry a Delete &
rerun makes for the same span and eval. A child whose step cannot be read is
still recorded, under a fresh id.

The composite, its children, the span, the eval config, the task and its entry
are real rows; the config is read as the engine reads it. Only the evaluator's
model call, the runner's field mapping of its inputs and the usage service (its
check, its call log, its emitter and its price settings) are replaced.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from django.utils import timezone

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle for test-time imports.
import model_hub.tasks  # noqa: F401
from agentic_eval.core_evals.fi_utils.evals_result import BatchRunResult
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tfc.constants.api_calls import APICallStatusChoices
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTaskCost
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.services.eval_tasks.config_hash import resolved_config_hash
from tracer.services.eval_tasks.entries import soft_delete_live, writing_onto_entry

pytest_plugins = ["evaluations.tests.usage_step_support"]
pytestmark = [
    pytest.mark.requires_ee,
    pytest.mark.django_db,
    pytest.mark.usefixtures("billing_config"),
]

# What each child's run comes to: the judge's reported 0.002 plus the 0.0005
# per-run fee of the billing_config fixture.
CHILD_RUN_AMOUNT = Decimal("0.0025")


class _Judge:
    """The judge model behind a child: it answers 0.7 without a call."""

    cost = {"total_cost": 0.002}
    token_usage = {}

    def run(self, **_kwargs):
        return BatchRunResult(
            eval_results=[
                {
                    "data": {"input": "hello world"},
                    "failure": None,
                    "reason": "ok",
                    "runtime": 0.01,
                    "model": "turing_large",
                    "metrics": [{"id": "score", "value": 0.7}],
                    "metadata": {},
                }
            ]
        )


class _CallLog:
    """The usage service's log of one evaluator call, as it hands it back."""

    def __init__(self, config):
        self.log_id = uuid4()
        self.config = config if isinstance(config, str) else "{}"
        self.status = APICallStatusChoices.PROCESSING.value
        self.input_token_count = 0

    def save(self):
        return None


class _Allowed:
    allowed = True
    reason = ""


@pytest.fixture
def usage_events(monkeypatch):
    """The usage events the children emit, as the usage service receives
    them. The judge model, the runner's field mapping and the usage service
    are replaced; everything else runs."""
    events = []
    monkeypatch.setattr(
        "model_hub.views.utils.evals.log_and_deduct_cost_for_api_request",
        lambda **_kwargs: _CallLog(None),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: _Allowed(),
    )
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner._create_eval_instance",
        lambda *_args, **_kwargs: _Judge(),
    )
    # The runner's field mapping (required keys and few-shot examples from
    # saved feedback); the inputs pass through as given.
    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner.map_fields",
        lambda *_args, **_kwargs: {"input": "hello world"},
    )
    return events


@dataclass
class Composite:
    """A composite on the task, and the child templates one run of it runs."""

    kind: str
    template: EvalTemplate
    config: CustomEvalConfig
    runs: list[EvalTemplate] = field(default_factory=list)


def _child(organization, workspace, name):
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "score", "eval_type_id": "DeterministicEvaluator"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )


@pytest.fixture(params=["children", "jury"])
def composite(request, organization, workspace, project, eval_task):
    """A composite of two children on the eval task, or the same composite
    judged by a jury whose two seats share the first child."""
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"usage-composite-{request.param}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="avg",
        config={},
    )
    children = [
        _child(organization, workspace, f"usage-{request.param}-child-{name}")
        for name in ("a", "b")
    ]
    for order, child in enumerate(children):
        CompositeEvalChild.objects.create(
            parent=parent, child=child, order=order, weight=1.0
        )
    runs = children
    if request.param == "jury":
        parent.config = {
            "jury": {
                "seats": [
                    {
                        "id": seat,
                        "kind": "eval",
                        "child_id": str(children[0].id),
                        "level": "row",
                        "weight": 1,
                    }
                    for seat in ("judge-a", "judge-b")
                ]
            }
        }
        parent.save(update_fields=["config"])
        runs = [children[0], children[0]]
    config = CustomEvalConfig.objects.create(
        name=f"Composite on spans ({request.param})",
        project=project,
        eval_template=parent,
        config={},
        mapping={"input": "input"},
        filters={},
    )
    eval_task.evals.add(config)
    return Composite(kind=request.param, template=parent, config=config, runs=runs)


def _span(project, trace):
    return ObservationSpan.objects.create(
        id=f"span_{uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Composite span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "hello world"}]},
        output={"choices": [{"message": {"content": "hi"}}]},
        status="OK",
    )


def _entry(eval_task, composite, span):
    """A claimed entry of the task, created the way the materializer does."""
    entry = EvalLogger(
        target_type=EvalTargetType.SPAN,
        observation_span=span,
        trace=span.trace,
        custom_eval_config=composite.config,
        eval_task_id=str(eval_task.id),
        status=EvalEntryStatus.RUNNING,
    )
    EvalLogger.objects.bulk_create([entry])
    return entry


def _run_entry(entry, composite, span):
    """One attempt of the engine at the entry: the span call it makes for a
    span target, under the entry and the config hash it runs the entry with."""
    from tracer.utils.eval import OBSERVE, _execute_evaluation

    with writing_onto_entry(
        entry.id,
        task_id=entry.eval_task_id,
        output_metadata=entry.output_metadata,
        config_hash=resolved_config_hash(composite.config),
    ):
        result = _execute_evaluation(
            observation_span_id=span.id,
            custom_eval_config_id=composite.config.id,
            eval_task_id=entry.eval_task_id,
            type=OBSERVE,
            run_params={"input": "hello world"},
            observation_span=span,
            project_id=span.project_id,
        )
    assert not result.get("error"), result
    children = result["output_metadata"]["children"]
    assert len(children) == len(composite.runs), result
    assert all(child["status"] == "completed" for child in children), result
    assert result["output_metadata"]["composite_id"] == str(composite.template.id)
    return result


def _ledger(eval_task, entry=None):
    """The task's usage ledger rows, as (row, event id, amount, time)."""
    rows = EvalTaskCost.objects.filter(task_id=eval_task.id)
    if entry is not None:
        rows = rows.filter(entry_id=entry.id)
    return sorted(
        (row.id, row.billable_run_id, row.cost, row.incurred_at) for row in rows
    )


def _event_ids(events):
    return [UUID(event.event_id) for event in events]


def test_each_child_run_is_recorded_once_under_its_event_id(
    composite, eval_task, project, trace, organization, workspace, usage_events
):
    span = _span(project, trace)
    entry = _entry(eval_task, composite, span)

    _run_entry(entry, composite, span)

    rows = _ledger(eval_task, entry)
    assert len(rows) == 2
    assert len(usage_events) == 2
    assert len(set(_event_ids(usage_events))) == 2
    assert {event_id for _, event_id, _, _ in rows} == set(_event_ids(usage_events))
    assert all(amount == CHILD_RUN_AMOUNT for _, _, amount, _ in rows)
    assert sorted(event.properties["source_id"] for event in usage_events) == sorted(
        str(template.id) for template in composite.runs
    )
    assert {event.properties["source"] for event in usage_events} == {
        "tracer_composite"
    }
    assert {event.org_id for event in usage_events} == {str(organization.id)}


def test_a_retried_entry_records_nothing_new_and_emits_the_same_ids(
    composite, eval_task, project, trace, organization, workspace, usage_events
):
    span = _span(project, trace)
    entry = _entry(eval_task, composite, span)

    _run_entry(entry, composite, span)
    first_rows = _ledger(eval_task, entry)
    first_ids = _event_ids(usage_events)
    _run_entry(entry, composite, span)

    assert _ledger(eval_task, entry) == first_rows
    assert len(first_rows) == 2
    assert len(usage_events) == 4
    assert sorted(_event_ids(usage_events[2:])) == sorted(first_ids)
    assert len(set(_event_ids(usage_events))) == 2


def test_two_entries_are_recorded_apart(
    composite, eval_task, project, trace, organization, workspace, usage_events
):
    spans = [_span(project, trace) for _ in range(2)]
    entries = [_entry(eval_task, composite, span) for span in spans]

    for _attempt in range(2):
        for entry, span in zip(entries, spans, strict=True):
            _run_entry(entry, composite, span)

    per_entry = [_ledger(eval_task, entry) for entry in entries]
    assert [len(rows) for rows in per_entry] == [2, 2]
    recorded = {event_id for rows in per_entry for _, event_id, _, _ in rows}
    assert len(recorded) == 4
    assert len(_ledger(eval_task)) == 4
    assert len(usage_events) == 8
    assert set(_event_ids(usage_events)) == recorded


def test_a_deleted_and_rerun_entry_on_the_same_span_is_recorded_apart(
    composite, eval_task, project, trace, organization, workspace, usage_events
):
    """Delete & rerun wipes the task's live entry and makes a new one for the
    same span and the same eval config, so only the entry tells the two runs
    apart. The new entry's children are recorded under new ids, the first
    entry's rows stay as they were, and each entry's retry records nothing."""
    span = _span(project, trace)
    first = _entry(eval_task, composite, span)
    for _attempt in range(2):
        _run_entry(first, composite, span)
    first_rows = _ledger(eval_task, first)

    assert soft_delete_live(eval_task) == 1
    rerun = _entry(eval_task, composite, span)
    for _attempt in range(2):
        _run_entry(rerun, composite, span)

    rerun_rows = _ledger(eval_task, rerun)
    assert _ledger(eval_task, first) == first_rows
    assert [len(first_rows), len(rerun_rows)] == [2, 2]
    first_ids = {event_id for _, event_id, _, _ in first_rows}
    rerun_ids = {event_id for _, event_id, _, _ in rerun_rows}
    assert len(first_ids) == 2
    assert len(rerun_ids) == 2
    assert first_ids.isdisjoint(rerun_ids)
    assert len(_ledger(eval_task)) == 4
    assert len(usage_events) == 8
    assert set(_event_ids(usage_events[:4])) == first_ids
    assert set(_event_ids(usage_events[4:])) == rerun_ids


def test_a_child_whose_step_id_cannot_be_derived_is_still_recorded(
    composite,
    eval_task,
    project,
    trace,
    organization,
    workspace,
    usage_events,
    unreadable_step,
):
    """Each child records one row under a fresh id when its step id cannot be
    derived, and the failed derivation is logged with its stack."""
    span = _span(project, trace)
    entry = _entry(eval_task, composite, span)

    _run_entry(entry, composite, span)

    rows = _ledger(eval_task, entry)
    assert len(rows) == 2
    assert len(usage_events) == 2
    assert {event_id for _, event_id, _, _ in rows} == set(_event_ids(usage_events))
    assert all(event_id.version == 4 for _, event_id, _, _ in rows)
    assert unreadable_step.warnings() == unreadable_step.expected_warnings(lookups=2)


def test_each_child_is_recorded_when_the_entry_step_cannot_be_read(
    composite,
    eval_task,
    project,
    trace,
    organization,
    workspace,
    usage_events,
    failed_step_read,
):
    """The entry the engine runs cannot be read for the composite's step:
    each child still records one row under a fresh id, and the failed read is
    logged with its stack once."""
    span = _span(project, trace)
    entry = _entry(eval_task, composite, span)

    with patch(
        "tracer.utils.eval.engine_entry_run",
        side_effect=RuntimeError("entry run unreadable"),
    ):
        _run_entry(entry, composite, span)

    rows = _ledger(eval_task, entry)
    assert len(rows) == 2
    assert len(usage_events) == 2
    assert {event_id for _, event_id, _, _ in rows} == set(_event_ids(usage_events))
    assert all(event_id.version == 4 for _, event_id, _, _ in rows)
    assert failed_step_read.warnings() == failed_step_read.expected_warnings(lookups=1)
