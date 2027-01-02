"""A stored group of agent evals keeps one kind of grading.

Real rows in Postgres, the real settings and, where a judge runs, the real evaluator
and loop. Only the model's replies and the billing calls are scripted.
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, connections, models
from django.test.utils import CaptureQueriesContext

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from accounts.models import Organization, User, Workspace
from ee.agent_runtime.contracts import ENGINE_GROUP, EngineChoice
from ee.falcon_ai.llm_client import FalconLLMClient
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.models.choices import CellStatus, OwnerChoices, SourceChoices
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiment_summary import (
    ExperimentSummaryBinding,
    ExperimentSummaryResult,
)
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.services import agent_engine_groups
from model_hub.services.agent_engine_groups import (
    GroupUndecided,
    engine_for_eval,
    engine_group,
)
from model_hub.services.dag_eval_adapter import DecisionTreeEvaluator
from model_hub.tests import test_native_run_binding as native_helpers
from model_hub.tests import test_native_run_recording as native_recording
from model_hub.views import eval_runner
from model_hub.views.eval_runner import EvaluationRunner, NativeEvaluationRunner
from tfc.middleware.workspace_context import workspace_context
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401 -- fixture
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project

native_world = native_helpers.native_world

AGENT = {"eval_type_id": "AgentEvaluator", "output": "Pass/Fail"}
LLM = {"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"}
LEGACY = EngineChoice(name="python", reason="group")


@pytest.fixture
def engine(settings):
    """Sets what the operator sets. ``omega`` needs both files of the engine."""

    def use(name, *, look=False):
        settings.AGENT_ENGINE_ORGS = ""
        settings.AGENT_ENGINE_EVAL = name
        settings.AGENT_ENGINE_SECOND_LOOK = look
        settings.OMEGA_ENGINE_NODE = settings.OMEGA_ENGINE_BUNDLE = sys.executable

    use("python")
    return use


def ask(kind, object_id, organization):
    with engine_group(kind, object_id):
        return engine_for_eval(organization.id)


def template_of(organization, workspace, config=AGENT, **fields):
    return EvalTemplate.objects.create(
        name=f"judge-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(config),
        **fields,
    )


def composite_of(organization, workspace, child_config):
    parent = template_of(organization, workspace, {}, template_type="composite")
    child = template_of(organization, workspace, child_config)
    CompositeEvalChild.objects.create(parent=parent, child=child)
    return parent


@pytest.fixture
def dataset_eval(organization, workspace, user):
    """A dataset with one row and an agent judge that never ran on it."""
    dataset = Dataset.objects.create(
        name="answers", organization=organization, workspace=workspace, user=user
    )
    metric = UserEvalMetric.objects.create(
        name="polite",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template_of(organization, workspace),
        config={"mapping": {}},
        user=user,
    )
    row = Row.objects.create(dataset=dataset, order=0)

    def cell(
        *,
        source=SourceChoices.EVALUATION,
        source_id="{metric}",
        status=CellStatus.PASS,
        value="Passed",
        row=row,
    ):
        column = Column.objects.create(
            name="score",
            dataset=dataset,
            data_type="text",
            source=source.value,
            source_id=source_id.format(metric=metric.id),
        )
        return Cell.objects.create(
            dataset=dataset, column=column, row=row, value=value, status=status.value
        )

    return SimpleNamespace(dataset=dataset, metric=metric, row=row, cell=cell)


@pytest.fixture
def task_eval(organization, workspace):
    """An eval task, and a way to store results of its evals."""
    project = Project.objects.create(
        name="p",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    task = EvalTask.objects.create(project=project, name="t")

    def result(template, eval_type_id, **fields):
        config = CustomEvalConfig.objects.create(
            name="c", project=project, eval_template=template
        )
        task.evals.add(config)
        EvalLogger.objects.bulk_create(
            [
                EvalLogger(
                    trace_id=uuid.uuid4(),
                    observation_span_id=uuid.uuid4().hex[:16],
                    eval_task_id=str(task.id),
                    custom_eval_config=config,
                    eval_type_id=eval_type_id,
                    **{"status": "completed", "output_float": 0.5, **fields},
                )
            ]
        )

    return SimpleNamespace(task=task, result=result)


# --- the switch -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["eval_task", "eval_column"])
def test_with_the_switch_off_nothing_is_asked(engine, organization, dataset_eval, kind):
    dataset_eval.cell()
    AgentEngineGroup.objects.create(
        kind=kind,
        object_id=dataset_eval.metric.id,
        organization=organization,
        profile="v2",
    )
    with CaptureQueriesContext(connection) as queries:
        assert ask(kind, dataset_eval.metric.id, organization) == EngineChoice()
    assert len(queries) == 0


@pytest.mark.django_db
def test_a_run_outside_a_group_follows_the_setting(engine, organization):
    engine("python_v2")
    with CaptureQueriesContext(connection) as queries:
        choice = engine_for_eval(organization.id)
    assert (choice.name, choice.reason, len(queries)) == ("python_v2", "default", 0)


@pytest.mark.django_db
def test_a_group_keeps_its_profile_when_the_setting_changes(
    engine, organization, dataset_eval
):
    metric_id = dataset_eval.metric.id
    engine("python_v2")
    first = ask("eval_column", metric_id, organization)
    engine("omega", look=True)
    second = ask("eval_column", metric_id, organization)

    # The engine follows the setting. What can change a verdict does not.
    assert (first.name, first.profile) == ("python_v2", "v2")
    assert (second.name, second.profile) == ("omega", "v2")
    assert first.reason == second.reason == "group"
    assert AgentEngineGroup.objects.get().profile == "v2"

    # The emergency switch reaches a group too.
    engine("python")
    assert not ask("eval_column", metric_id, organization).v2


@pytest.mark.django_db
def test_a_second_look_stays_and_is_never_claimed_by_an_engine_without_it(
    engine, settings, organization, dataset_eval
):
    metric_id = dataset_eval.metric.id
    engine("omega", look=True)
    assert ask("eval_column", metric_id, organization).second_look
    engine("omega", look=False)
    assert ask("eval_column", metric_id, organization).profile == "v2+look"

    engine("python_v2")
    assert ask("eval_column", metric_id, organization).profile == "v2"
    engine("omega", look=True)
    settings.OMEGA_ENGINE_NODE = "/nowhere/node"
    fallen_back = ask("eval_column", metric_id, organization)
    assert (fallen_back.name, fallen_back.reason, fallen_back.profile) == (
        "python_v2",
        "engine_not_installed",
        "v2",
    )
    assert AgentEngineGroup.objects.get().profile == "v2+look"


# --- old results --------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("cell", "profile"),
    [
        ({}, "legacy"),
        (
            {
                "source": SourceChoices.EXPERIMENT_EVALUATION,
                "source_id": "variant-output-sourceid-{metric}",
            },
            "legacy",
        ),
        (
            {
                "source": SourceChoices.OPTIMISATION_EVALUATION,
                "source_id": "optimize-sourceid-{metric}",
            },
            "legacy",
        ),
        # A row refused before its judge started: limit, mapping, bad input.
        ({"status": CellStatus.ERROR, "value": "error"}, "v2"),
        ({"status": CellStatus.RUNNING, "value": ""}, "v2"),
        ({"value": ""}, "v2"),
        ({"source_id": str(uuid.uuid4())}, "v2"),
        (
            {
                "source": SourceChoices.EVALUATION_REASON,
                "source_id": "column-sourceid-{metric}",
            },
            "v2",
        ),
    ],
    ids=[
        "verdict",
        "experiment-verdict",
        "optimization-verdict",
        "refused-row",
        "running-row",
        "empty-cell",
        "another-eval",
        "reason-only",
    ],
)
def test_only_a_verdict_keeps_a_dataset_eval_on_legacy(
    engine, organization, dataset_eval, cell, profile
):
    dataset_eval.cell(**cell)
    engine("python_v2")

    assert ask("eval_column", dataset_eval.metric.id, organization).profile == profile
    assert AgentEngineGroup.objects.get().profile == profile


@pytest.mark.django_db
def test_a_verdict_on_a_deleted_row_does_not_count(engine, organization, dataset_eval):
    dataset_eval.cell()
    Row.objects.filter(id=dataset_eval.row.id).update(deleted=True)
    engine("python_v2")
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == "v2"


@pytest.mark.django_db
def test_a_composite_with_old_scores_stays_legacy(
    engine, organization, workspace, dataset_eval
):
    dataset_eval.metric.template = composite_of(organization, workspace, AGENT)
    dataset_eval.metric.save()
    dataset_eval.cell(value="0.4")
    engine("python_v2")
    assert ask("eval_column", dataset_eval.metric.id, organization) == LEGACY


@pytest.fixture
def recorded(dataset_eval):
    """A recorded run that names the evaluation, with one row and no cell."""

    def record(*refs, metric_id=None, dataset=None, **run_fields):
        metric_id = str(metric_id or dataset_eval.metric.id)
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version=DatasetVersion.objects.create(
                dataset=dataset or dataset_eval.dataset
            ),
            evaluator_versions=[
                {"metric_id": metric_id, "evaluator_version_id": str(uuid.uuid4())}
            ],
            **run_fields,
        )
        return ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=uuid.uuid4(),
            status="completed",
            score_refs=[{"metric_id": metric_id, **ref} for ref in refs],
        )

    return record


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("refs", "profile"),
    [
        ([{"status": "assessed", "value": 0}], "legacy"),
        ([{"status": "error"}, {"status": "assessed", "value": 1.0}], "legacy"),
        # The judge answered with a label that has no number.
        ([{"status": "not_assessed", "explanation": "It is blue."}], "legacy"),
        (
            [{"status": "not_assessed", "reason": "non_numeric_evaluator_output"}],
            "legacy",
        ),
        ([], "v2"),
        ([{"status": "error", "explanation": "The provider is down."}], "v2"),
        ([{"status": "not_assessed", "reason": "execution_stopped"}], "v2"),
        ([{"status": "not_assessed", "reason": "evaluator_stopped"}], "v2"),
        # Of another evaluation in the same run.
        (
            [{"metric_id": str(uuid.uuid4()), "status": "assessed", "value": 1}],
            "v2",
        ),
    ],
    ids=[
        "zero-is-a-score",
        "after-a-failure",
        "label",
        "native-label",
        "running",
        "failed",
        "run-stopped",
        "evaluator-stopped",
        "another-eval",
    ],
)
def test_a_result_without_a_cell_keeps_an_evaluation_on_legacy(
    engine, organization, dataset_eval, recorded, refs, profile
):
    recorded(*refs)
    engine("python_v2")
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == profile
    assert AgentEngineGroup.objects.get().profile == profile


@pytest.mark.django_db
@pytest.mark.parametrize("gone", ["run", "item", "of another organization"])
def test_a_recorded_result_that_is_gone_or_not_ours_does_not_count(
    engine, organization, user, dataset_eval, recorded, gone
):
    dataset = dataset_eval.dataset
    if gone == "of another organization":
        other = Organization.objects.create(name="other")
        dataset = Dataset.no_workspace_objects.create(
            name="theirs", organization=other, user=user
        )
        Dataset.no_workspace_objects.filter(id=dataset.id).update(organization=other)
    item = recorded({"status": "assessed", "value": 1}, dataset=dataset)
    if gone == "run":
        ExperimentRun.no_workspace_objects.filter(id=item.run_id).update(deleted=True)
    elif gone == "item":
        ExperimentRunItem.no_workspace_objects.filter(id=item.id).update(deleted=True)
    engine("python_v2")
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == "v2"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "profile"), [("completed", "legacy"), ("failed", "v2")]
)
def test_an_evaluator_of_whole_runs_keeps_its_grading_and_can_be_moved(
    engine, organization, workspace, user, dataset_eval, recorded, status, profile
):
    """Its scores are in a table of their own, under the id of its binding."""
    version = EvalTemplateVersion.objects.create(
        eval_template=template_of(organization, workspace), version_number=1
    )
    binding = ExperimentSummaryBinding.objects.create(
        experiment=ExperimentsTable.no_workspace_objects.create(
            name="e", dataset=dataset_eval.dataset, user=user
        ),
        name="whole run",
        version=version,
        definition={},
    )
    ExperimentSummaryResult.objects.create(
        run=recorded().run, binding=binding, version=version, status=status, score=0.5
    )
    engine("python_v2")
    other = Organization.objects.create(name="other")
    assert ask("eval_column", binding.id, other).reason == "default"
    assert ask("eval_column", binding.id, organization).profile == profile

    assert f"{profile} -> v2" in move("eval_column", binding.id)
    assert ask("eval_column", binding.id, organization).profile == "v2"


@pytest.mark.django_db
def test_old_results_are_looked_for_once_in_one_query(
    engine, organization, dataset_eval, recorded
):
    recorded({"status": "error"})
    dataset_eval.cell(status=CellStatus.ERROR, value="error")
    engine("python_v2")

    def searches():
        with CaptureQueriesContext(connection) as queries:
            ask("eval_column", dataset_eval.metric.id, organization)
        places = ("model_hub_cell", "experimentrunitem", "experimentsummaryresult")
        return [
            query["sql"]
            for query in queries
            if any(place in query["sql"] for place in places)
        ]

    [search] = searches()
    assert search.count("UNION ALL") == 2 and search.endswith("LIMIT 1")
    assert searches() == []  # the row answers from now on


@pytest.mark.django_db
@pytest.mark.parametrize(
    "place", ["cell", "recorded run", "task", "composite in a task", "tree in a task"]
)
def test_old_results_are_seen_from_every_workspace(
    engine, organization, workspace, user, dataset_eval, task_eval, recorded, place
):
    """A worker can have another workspace in its context than the results have."""
    kind, object_id = "eval_column", dataset_eval.metric.id
    if place == "cell":
        dataset_eval.cell()
    elif place == "recorded run":
        recorded({"status": "assessed", "value": 1})
    else:
        kind, object_id = "eval_task", task_eval.task.id
        make, eval_type_id = {
            "task": (template_of, "AgentEvaluator"),
            "composite in a task": (composite_of, None),
            "tree in a task": (_tree_of, "DecisionTreeEvaluator"),
        }[place]
        task_eval.result(make(organization, workspace, AGENT), eval_type_id)
    elsewhere = Workspace.objects.create(
        name="elsewhere", organization=organization, created_by=user
    )
    engine("python_v2")
    with workspace_context(elsewhere, organization=organization):
        assert ask(kind, object_id, organization) == LEGACY


def _record(profile, reason="It is polite."):
    """What the cell of an agent judge stores: JSON in JSON, as the judge writes it."""
    agent = {"model_used": "m", **({"profile": profile} if profile else {})}
    metadata = {"explanation": reason, "agent_metadata": agent}
    return json.dumps({"reason": reason, "metadata": json.dumps(metadata)})


V2, LOOK, OLD = _record("v2"), _record("v2+look"), _record(None)


@pytest.mark.django_db
@pytest.mark.parametrize("many", [False, True])
@pytest.mark.parametrize(
    ("records", "profile"),
    [
        ([V2, V2], "v2"),
        ([LOOK, LOOK], "v2+look"),
        ([json.loads(V2), V2], "v2"),  # not every writer nests the JSON
        ([V2, OLD], "legacy"),
        ([OLD, V2], "legacy"),
        # Not every engine can take the second look: both can stand in one group.
        ([V2, LOOK], "v2"),
        ([LOOK, V2, LOOK], "v2"),
        ([LOOK, V2, OLD], "legacy"),
        ([V2, json.dumps({})], "legacy"),  # what an edit by a person leaves
        ([V2, "{cut off"], "legacy"),
        ([V2, None], "legacy"),
        ([_record("v3")], "legacy"),
        # A judge or a customer who writes it does not make it a record.
        ([_record(None, reason=V2)], "legacy"),
        ([json.dumps({"reason": V2, "agent_metadata": {"profile": "v2"}})], "legacy"),
    ],
)
def test_results_without_a_row_go_on_with_the_grading_they_name(
    engine, monkeypatch, organization, dataset_eval, records, profile, many
):
    """v2 stores the row before its first result, so these are copies."""
    if many:  # one result for each query
        monkeypatch.setattr(agent_engine_groups, "_RECORDS_PER_QUERY", 1)
    column = dataset_eval.cell(status=CellStatus.ERROR, value="error").column
    for order, stored in enumerate(records, start=1):
        row = Row.objects.create(dataset=dataset_eval.dataset, order=order)
        Cell.objects.create(
            dataset=dataset_eval.dataset,
            column=column,
            row=row,
            value="Passed",
            value_infos=stored,
        )
    engine("omega", look=True)
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == profile
    assert AgentEngineGroup.objects.get().profile == profile


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("carried", "profile"), [(True, "v2"), (False, "legacy"), (None, "legacy")]
)
def test_a_score_beside_its_carried_cell_needs_no_record_of_its_own(
    engine, organization, dataset_eval, recorded, carried, profile
):
    cell = dataset_eval.cell()
    Cell.objects.filter(id=cell.id).update(value_infos=V2)
    item = recorded({"status": "assessed", "value": 1})
    item.metadata = {} if carried is None else {"carried": carried}
    item.save()
    engine("python_v2")
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == profile


@pytest.mark.django_db
def test_a_run_summary_among_copies_has_no_record_and_keeps_legacy(
    engine, organization, workspace, user, dataset_eval, recorded
):
    """Summaries are never copied, so somebody has graded one here."""
    cell = dataset_eval.cell()
    Cell.objects.filter(id=cell.id).update(value_infos=V2)
    version = EvalTemplateVersion.objects.create(
        eval_template=dataset_eval.metric.template, version_number=1
    )
    binding = ExperimentSummaryBinding.objects.create(
        id=dataset_eval.metric.id,
        experiment=ExperimentsTable.no_workspace_objects.create(
            name="e", dataset=dataset_eval.dataset, user=user
        ),
        name="whole run",
        version=version,
        definition={},
    )
    ExperimentSummaryResult.objects.create(
        run=recorded().run, binding=binding, version=version, status="completed"
    )
    engine("python_v2")
    assert ask("eval_column", dataset_eval.metric.id, organization) == LEGACY


@pytest.mark.django_db
def test_a_copy_of_a_composite_goes_on_with_the_grading_of_its_judges(
    engine, monkeypatch, organization, workspace, user, dataset_eval
):
    from model_hub.tasks import composite_runner
    from model_hub.utils.composite_execution import CompositeRunOutcome

    metric = dataset_eval.metric
    metric.template = composite_of(organization, workspace, AGENT)
    metric.save()
    monkeypatch.setattr(
        composite_runner,
        "execute_composite_children_sync",
        lambda **_: CompositeRunOutcome([], 0.5, True, "fine", None),
    )

    def graded_by(name):
        engine(name)
        cell = dataset_eval.cell(status=CellStatus.RUNNING, value="")
        runner = composite_runner.CompositeEvaluationRunner(metric.id)
        runner._run_single_row(dataset_eval.row, cell.column, None)
        cell.refresh_from_db()
        assert cell.status == CellStatus.PASS.value
        return cell

    old = graded_by("python")
    assert "metadata" not in json.loads(old.value_infos)
    old.delete()
    new = graded_by("python_v2")

    copy = UserEvalMetric.objects.create(
        name="copy",
        organization=organization,
        workspace=workspace,
        dataset=dataset_eval.dataset,
        template=metric.template,
        config=metric.config,
        user=user,
    )
    Column.objects.filter(id=new.column_id).update(source_id=str(copy.id))
    assert ask("eval_column", copy.id, organization).profile == "v2"


def _tree_of(organization, workspace, child_config):
    child = template_of(organization, workspace, child_config)
    dag = {"nodes": [{"kind": "judge"}, {"kind": "eval", "template_id": str(child.id)}]}
    return template_of(organization, workspace, {"dag": dag}, eval_type="dag")


def _pinned_composite(organization, workspace, _config):
    """Its child is an LLM judge today, and pinned to a version that was an agent."""
    parent = composite_of(organization, workspace, LLM)
    link = CompositeEvalChild.objects.get(parent=parent)
    link.pinned_version = EvalTemplateVersion.objects.create(
        eval_template=link.child, version_number=1, config_snapshot=AGENT
    )
    link.save()
    return parent


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("make_template", "config", "eval_type_id", "fields", "profile"),
    [
        (template_of, AGENT, "AgentEvaluator", {}, "legacy"),
        (template_of, AGENT, "AgentEvaluator", {"status": "errored"}, "v2"),
        (template_of, AGENT, "AgentEvaluator", {"status": "pending"}, "v2"),
        (template_of, AGENT, "AgentEvaluator", {"error": True}, "v2"),
        (template_of, LLM, "CustomPromptEvaluator", {}, "v2"),
        # These results do not say which evals are inside.
        (composite_of, AGENT, None, {}, "legacy"),
        (composite_of, LLM, None, {}, "v2"),
        (_pinned_composite, None, None, {}, "legacy"),
        (_tree_of, AGENT, "DecisionTreeEvaluator", {}, "legacy"),
        (_tree_of, LLM, "DecisionTreeEvaluator", {}, "v2"),
    ],
)
def test_only_an_agent_verdict_keeps_a_task_on_legacy(
    engine,
    organization,
    workspace,
    task_eval,
    make_template,
    config,
    eval_type_id,
    fields,
    profile,
):
    template = make_template(organization, workspace, config)
    task_eval.result(template, eval_type_id, **fields)
    engine("python_v2")
    assert ask("eval_task", task_eval.task.id, organization).profile == profile


@pytest.mark.django_db
@pytest.mark.parametrize("graded", [True, False])
def test_the_last_runs_of_a_deleted_task_still_belong_to_its_group(
    engine, organization, workspace, task_eval, graded
):
    """Nobody owns it any more. That is not the same as somebody else."""
    if graded:
        task_eval.result(template_of(organization, workspace), "AgentEvaluator")
    EvalTask.objects.filter(id=task_eval.task.id).update(deleted=True)
    engine("python_v2")
    profile = "legacy" if graded else "v2"
    assert ask("eval_task", task_eval.task.id, organization).profile == profile
    row = AgentEngineGroup.objects.get()
    assert (row.profile, row.organization) == (profile, organization)


@pytest.mark.django_db(transaction=True)
def test_a_replica_that_lags_does_not_hide_the_newest_verdict(
    engine,
    organization,
    workspace,
    task_eval,
    lagging_replica,  # noqa: F811
):
    lagging_replica.freeze()
    template = template_of(organization, workspace)
    task_eval.result(template, "AgentEvaluator")
    assert not EvalLogger.objects.filter(eval_task_id=str(task_eval.task.id)).exists()
    engine("python_v2")
    assert ask("eval_task", task_eval.task.id, organization) == LEGACY


def _statement_timeout(*_args, **_kwargs):
    """What a search that takes too long ends with, from Postgres itself."""
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = 20")
        cursor.execute("SELECT pg_sleep(5)")


@pytest.mark.django_db
@pytest.mark.parametrize("profile", ["legacy", "v2"])
def test_a_group_that_cannot_be_decided_fails_the_run_and_is_never_guessed(
    engine, monkeypatch, organization, dataset_eval, profile
):
    if profile == "legacy":
        dataset_eval.cell()
    engine("python_v2")
    broken_once = []

    def times_out_once(*args):
        if not broken_once:
            broken_once.append(args)
            _statement_timeout()
        return real(*args)

    real = agent_engine_groups._has_verdicts
    monkeypatch.setattr(agent_engine_groups, "_has_verdicts", times_out_once)
    with engine_group("eval_column", dataset_eval.metric.id):
        # Evidence, examples and judge each ask in one run. The database is back for
        # the second one, but the first has already had no answer.
        for _ in range(3):
            with pytest.raises(GroupUndecided):
                engine_for_eval(organization.id)
    assert not AgentEngineGroup.objects.exists()

    # The next run looks again.
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == profile
    assert AgentEngineGroup.objects.get().profile == profile


@pytest.mark.django_db
@pytest.mark.parametrize("meanwhile", ["moved", "row gone", "database down"])
def test_the_first_answer_holds_for_the_whole_run(
    engine, monkeypatch, organization, dataset_eval, meanwhile
):
    metric_id = dataset_eval.metric.id
    dataset_eval.cell()
    engine("python_v2")
    with engine_group("eval_column", metric_id):
        assert engine_for_eval(organization.id) == LEGACY
        if meanwhile == "moved":
            move("eval_column", metric_id)
        elif meanwhile == "row gone":
            AgentEngineGroup.objects.all().delete()
            Cell.objects.all().delete()
        with monkeypatch.context() as broken:
            if meanwhile == "database down":
                broken.setattr(agent_engine_groups, "stored_group", _statement_timeout)
            with CaptureQueriesContext(connection) as queries:
                assert engine_for_eval(str(organization.id)) == LEGACY
        assert len(queries) == 0
        # Another organization is not told what this one was.
        other = Organization.objects.create(name="other")
        if meanwhile == "moved":
            assert engine_for_eval(other.id).reason == "default"

    # The next run asks again.
    profile = "legacy" if meanwhile == "database down" else "v2"
    assert ask("eval_column", metric_id, organization).profile == profile


@pytest.mark.django_db
def test_a_profile_that_cannot_be_read_is_not_guessed(
    engine, monkeypatch, organization, dataset_eval
):
    engine("python_v2")
    monkeypatch.setattr(
        type(AgentEngineGroup.objects), "get_or_create", _statement_timeout
    )
    with pytest.raises(DatabaseError):
        ask("eval_column", dataset_eval.metric.id, organization)


# --- tenants ------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["eval_task", "eval_column"])
def test_a_group_never_serves_another_organization(
    engine, organization, user, dataset_eval, task_eval, kind
):
    owned = {"eval_task": task_eval.task, "eval_column": dataset_eval.metric}[kind]
    other = Organization.objects.create(name="other")
    engine("python_v2")

    # No row yet: a stranger's run must not store one for the owner's group. It has a
    # workspace of its own in its context, where the owner's evaluation is not found.
    theirs = Workspace.objects.create(name="w", organization=other, created_by=user)
    with workspace_context(theirs, organization=other):
        assert ask(kind, owned.id, other).reason == "default"
    assert not AgentEngineGroup.objects.exists()

    dataset_eval.cell()
    task_eval.result(dataset_eval.metric.template, "AgentEvaluator")
    assert ask(kind, owned.id, organization) == LEGACY
    # And it does not get the owner's profile.
    assert ask(kind, owned.id, other).v2
    assert AgentEngineGroup.objects.get().organization == organization


# --- many workers ---------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_ten_workers_that_start_together_store_one_row(
    engine, monkeypatch, organization, dataset_eval
):
    """Each thread has its own database connection, as each worker has. All ten have
    found no row before the first one inserts, and half of them would store legacy."""
    engine("python_v2")
    together = threading.Barrier(10)

    def look(*_args):
        return together.wait(60) % 2 == 0

    monkeypatch.setattr(agent_engine_groups, "_has_verdicts", look)

    def work(_number):
        try:
            return ask("eval_column", dataset_eval.metric.id, organization)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(10) as pool:
        answers = list(pool.map(work, range(10)))

    row = AgentEngineGroup.objects.get()
    assert {answer.profile for answer in answers} == {row.profile}


# --- where the group is set ---------------------------------------------------------


@pytest.fixture
def seen(monkeypatch):
    """What each judge finds as its group. ``seen.fails`` makes the judge raise."""
    found = SimpleNamespace(groups=[], fails=False)

    def judge(self, row, mappings, *, selected_row=False):
        found.groups.append(ENGINE_GROUP.get())
        if found.fails:
            raise RuntimeError("the judge broke")
        return {"reason": "r", "failure": False}, CellStatus.PASS.value, "Passed"

    monkeypatch.setattr(EvaluationRunner, "_process_eval_result", judge)
    # It would drop the connection of the test's transaction.
    monkeypatch.setattr(eval_runner, "close_old_connections", lambda: None)
    return found


def _runner(metric):
    return EvaluationRunner(user_eval_metric_id=metric.id, is_only_eval=True)


def _run_row(world):
    world.cell(status=CellStatus.RUNNING, value="")
    _runner(world.metric).run_evaluation_for_row(world.row.id)


def _run_batch_row(world):
    column = world.cell(status=CellStatus.RUNNING, value="").column
    runner = _runner(world.metric)
    runner.load_user_eval_metric()
    runner._process_and_create_cell(world.row, {}, world.dataset, column)


@pytest.mark.django_db
@pytest.mark.parametrize("run", [_run_row, _run_batch_row])
@pytest.mark.parametrize("fails", [False, True])
def test_a_dataset_run_is_in_its_group_and_leaves_it(seen, dataset_eval, run, fails):
    seen.fails = fails
    try:
        run(dataset_eval)
    except RuntimeError:
        assert fails
    assert seen.groups == [("eval_column", str(dataset_eval.metric.id))]
    assert ENGINE_GROUP.get() is None


@pytest.mark.django_db
@pytest.mark.parametrize("fails", [False, True])
def test_a_recorded_experiment_row_is_in_its_group_and_leaves_it(
    seen, monkeypatch, native_world, fails
):
    metric, _pin = native_helpers.add_native_eval(native_world)
    run = native_recording.prepared(native_world)
    link = native_recording.rows(native_world)[0]
    native_recording.start(native_world, run, link)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *a, **k: SimpleNamespace(allowed=True),
    )

    def evaluate(*, preview=False):
        runner = NativeEvaluationRunner(
            dataset=native_world["dataset"],
            run=run,
            binding=run.native_binding,
            pin=run.evaluator_versions[0],
        )
        runner._native_preview = preview
        monkeypatch.setattr(runner, "_preview_response", lambda *a: {}, raising=False)
        runner.evaluate_native_row(
            link.snapshot_row_id, values={}, columns=[], output="Paris", messages=[]
        )

    seen.fails = fails
    evaluate()
    assert seen.groups == [("eval_column", str(metric.id))]
    assert ENGINE_GROUP.get() is None

    seen.fails = False
    evaluate(preview=True)
    assert seen.groups[1:] == [None]


def test_a_reused_worker_thread_does_not_keep_the_group_of_a_failed_run():
    def run(object_id):
        before = ENGINE_GROUP.get()
        try:
            with engine_group("eval_column", object_id):
                assert ENGINE_GROUP.get() == ("eval_column", object_id)
                raise RuntimeError
        except RuntimeError:
            return before, ENGINE_GROUP.get()

    with ThreadPoolExecutor(1) as pool:
        assert list(pool.map(run, ["a", "b"])) == [(None, None), (None, None)]


def test_a_run_without_an_id_has_no_group():
    with engine_group("eval_column", "outer"), engine_group("eval_column", None):
        assert ENGINE_GROUP.get() is None


@pytest.mark.django_db
@pytest.mark.parametrize("run", [_run_row, _run_batch_row])
def test_a_build_without_ee_stores_what_it_always_stored(
    monkeypatch, organization, dataset_eval, run
):
    monkeypatch.setattr(eval_runner, "close_old_connections", lambda: None)
    refusal = {"reason": "Agent evals are not part of this build."}
    monkeypatch.setattr(
        EvaluationRunner,
        "_process_eval_result",
        lambda self, row, mappings: (refusal, CellStatus.ERROR.value, "error"),
    )
    with monkeypatch.context() as build:
        # Not patch.dict: it would also drop every module that is imported in here,
        # and later tests would then patch a copy that nobody uses.
        for name in ("", ".contracts", ".selection"):
            build.setitem(sys.modules, f"ee.agent_runtime{name}", None)
        run(dataset_eval)
        assert agent_engine_groups.agent_judge_is_v2(organization.id) is False
    assert json.loads(Cell.objects.get().value_infos) == refusal


# --- a real judge ---------------------------------------------------------------------


def script_the_judge(monkeypatch):
    """The model of every agent judge answers Pass, and nobody is charged. Returns the
    requests it was sent."""
    requests: list[str] = []

    async def upstream(client, messages, tools=None, *, tool_choice=None):
        requests.append(json.dumps(messages))
        text = '{"explanation": "It is.", "result": "Pass"}'
        yield {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}

    monkeypatch.setattr(FalconLLMClient, "stream_completion", upstream)
    monkeypatch.setattr(eval_runner, "close_old_connections", lambda: None)
    monkeypatch.setattr(
        eval_runner,
        "log_and_deduct_cost_for_api_request",
        lambda *a, **k: SimpleNamespace(
            status="processing", config="{}", log_id=uuid.uuid4(), save=lambda **k: None
        ),
    )
    monkeypatch.setattr(EvaluationRunner, "_emit_cell_usage", lambda *a: None)
    return requests


@pytest.fixture
def judged_dataset(monkeypatch, organization, workspace, user):
    """Rows of a dataset, a real agent judge and everything its model was sent."""
    requests = script_the_judge(monkeypatch)
    dataset = Dataset.objects.create(
        name="answers", organization=organization, workspace=workspace, user=user
    )
    answers = Column.objects.create(
        dataset=dataset,
        name="answer",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    template = template_of(
        organization,
        workspace,
        {
            **AGENT,
            "custom_eval": True,
            "required_keys": ["answer"],
            "rule_prompt": "Is this answer polite? {{answer}}",
            "model": "turing_large",
        },
        eval_type="agent",
        model="turing_large",
    )
    metric = UserEvalMetric.objects.create(
        name="polite",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        template=template,
        user=user,
        model="turing_large",
        config={"mapping": {"answer": str(answers.id)}, "config": {}},
    )
    column = Column.objects.create(
        dataset=dataset,
        name=metric.name,
        data_type="text",
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )

    def grade(answer="Of course, with pleasure."):
        """One more row, graded. Returns the record of the run and its requests."""
        row = Row.objects.create(dataset=dataset, order=Row.objects.count())
        Cell.objects.create(dataset=dataset, column=answers, row=row, value=answer)
        sent = len(requests)
        _runner(metric).run_evaluation_for_row(row.id)
        cell = Cell.objects.get(column=column, row=row)
        assert cell.status == CellStatus.PASS.value, cell.value_infos
        metadata = json.loads(cell.value_infos)["metadata"]
        metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
        return metadata["agent_metadata"], "\n".join(requests[sent:])

    return SimpleNamespace(
        dataset=dataset,
        metric=metric,
        template=template,
        answers=answers,
        grade=grade,
        requests=requests,
    )


@pytest.mark.django_db
@pytest.mark.integration
def test_rows_graded_before_and_after_a_change_of_the_setting_are_graded_alike(
    engine, judged_dataset
):
    old, _ = judged_dataset.grade()
    assert "engine" not in old
    engine("python_v2")
    new, _ = judged_dataset.grade()
    assert "engine" not in new  # the column has a legacy score

    call_command(
        "move_agent_evals",
        f"--id={judged_dataset.metric.id}",
        "--kind=eval_column",
        stdout=StringIO(),
    )
    moved, _ = judged_dataset.grade()
    assert (moved["engine"], moved["profile"]) == ("python_v2", "v2")


@pytest.mark.django_db
@pytest.mark.integration
def test_with_the_switch_off_a_judged_row_never_reads_the_new_tables(
    engine, judged_dataset
):
    with CaptureQueriesContext(connection) as queries:
        record, _ = judged_dataset.grade()
    assert "engine" not in record
    assert len(queries) > 0
    tables = ("agentenginegroup", "evalcalibrationset")
    assert not [q for q in queries if any(name in q["sql"] for name in tables)]


@pytest.mark.django_db
@pytest.mark.integration
def test_a_row_whose_group_cannot_be_decided_fails_and_can_be_tried_again(
    engine, monkeypatch, judged_dataset
):
    """Before, that row was graded the old way, and the rows after it by v2."""
    engine("python_v2")
    metric = judged_dataset.metric
    row = Row.objects.create(dataset=judged_dataset.dataset, order=0)
    Cell.objects.create(
        dataset=judged_dataset.dataset,
        column=judged_dataset.answers,
        row=row,
        value="Of course.",
    )

    def result():
        _runner(metric).run_evaluation_for_row(row.id)
        cell = Cell.objects.get(column__source_id=str(metric.id), row=row)
        return cell.status, cell.value_infos

    with monkeypatch.context() as broken:
        broken.setattr(agent_engine_groups, "_has_verdicts", _statement_timeout)
        status, said = result()
    assert status == CellStatus.ERROR.value and "Please retry" in said
    assert judged_dataset.requests == []  # no model was asked
    assert not AgentEngineGroup.objects.exists()

    status, said = result()
    assert status == CellStatus.PASS.value and "python_v2" in said
    assert AgentEngineGroup.objects.get().profile == "v2"


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.parametrize("target", ["v2", "legacy"])
def test_a_judge_under_way_is_not_split_by_a_move(
    engine, monkeypatch, judged_dataset, target
):
    """Before, its examples came from one kind of grading and its verdict from the
    other, and the record did not say so."""
    from model_hub.services import eval_calibration

    if target == "v2":
        judged_dataset.grade()
    engine("python_v2")
    real, examples = eval_calibration.frozen_few_shots, []

    def then_moved(**kwargs):
        examples.append(real(**kwargs))
        move("eval_column", judged_dataset.metric.id, f"--profile={target}")
        return examples[-1]

    with monkeypatch.context() as moving:
        moving.setattr(eval_calibration, "frozen_few_shots", then_moved)
        record, _ = judged_dataset.grade()
    if target == "v2":  # it began as legacy, and ends as legacy
        assert set(examples) == {None} and "profile" not in record
    else:
        # No set is published, so its examples came from the live search.
        assert set(examples) == {None} and record["profile"] == "v2"
        assert "calibration" in record

    assert AgentEngineGroup.objects.get().profile == target
    record, _ = judged_dataset.grade()
    assert record.get("profile") == (None if target == "legacy" else "v2")


# --- composites, juries and decision trees ------------------------------------------------


def _tree(organization, workspace, *configs, version=None):
    """The evaluator of a tree that asks one eval after the other."""
    evals = [template_of(organization, workspace, config) for config in configs]
    if version is not None:
        EvalTemplateVersion.objects.create(
            eval_template=evals[0],
            version_number=1,
            is_default=True,
            config_snapshot=version,
        )
    nodes = [
        {
            "id": f"ask{n}",
            "kind": "eval",
            "template_id": str(one.id),
            "answers": [
                {"label": "Pass", "next": f"ask{n + 1}" if n + 1 < len(evals) else "a"},
                {"label": "Fail", "next": "b"},
            ],
        }
        for n, one in enumerate(evals)
    ]
    leaves = [
        {"id": "a", "kind": "leaf", "label": "Good", "score": 1},
        {"id": "b", "kind": "leaf", "label": "Bad", "score": 0},
    ]
    return DecisionTreeEvaluator(
        dag={"root": "ask0", "output_type": "pass_fail", "nodes": nodes + leaves},
        organization_id=organization.id,
        workspace_id=workspace.id,
    )


@pytest.fixture
def tree_calls(monkeypatch):
    """The evals that a tree asks. An agent judge asks for its engine, as it does."""
    calls = []

    def run_eval(config, mapping, template, org, **_kwargs):
        kind = template.config["eval_type_id"]
        calls.append(
            engine_for_eval(org.id).profile if kind == "AgentEvaluator" else kind
        )
        return {"output": True, "reason": "r"}

    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", run_eval)
    return calls


def _run_tree(tree, metric):
    with engine_group("eval_column", metric.id):
        [result] = tree.run(output="x").eval_results
    return result["metadata"], result["metrics"]


@pytest.mark.django_db
def test_a_tree_with_an_agent_says_how_it_was_graded(
    engine, organization, workspace, dataset_eval, tree_calls
):
    tree = _tree(organization, workspace, AGENT, AGENT)
    metadata, metrics = _run_tree(tree, dataset_eval.metric)
    assert "agent_metadata" not in metadata and metrics[0]["value"] == 1
    engine("python_v2")
    metadata, metrics = _run_tree(tree, dataset_eval.metric)
    assert metadata["agent_metadata"] == {"profile": "v2"}
    assert metrics[0]["value"] == 1 and tree_calls == ["legacy"] * 2 + ["v2"] * 2
    # Where the cell of the row has it, a copy is recognized by it.
    stored = json.dumps({"metadata": metadata})
    assert agent_engine_groups._recorded_profile(stored) == "v2"


@pytest.mark.django_db
def test_a_tree_asks_once_before_its_first_eval(
    engine, monkeypatch, organization, workspace, dataset_eval, tree_calls
):
    engine("python_v2")
    tree = _tree(organization, workspace, AGENT, AGENT)
    real, fails_at, asked = agent_engine_groups.stored_group, 1, []

    def sometimes(*args):
        asked.append(args)
        if len(asked) == fails_at:
            raise DatabaseError("canceling statement due to statement timeout")
        return real(*args)

    monkeypatch.setattr(agent_engine_groups, "stored_group", sometimes)
    with pytest.raises(GroupUndecided):
        _run_tree(tree, dataset_eval.metric)
    assert tree_calls == []  # and no judge was paid

    fails_at = 3  # the question of its first eval, if it asked one
    metadata, metrics = _run_tree(tree, dataset_eval.metric)
    assert (len(asked), tree_calls) == (2, ["v2", "v2"])
    assert metadata["agent_metadata"] == {"profile": "v2"} and metrics


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["tree", "composite"])
def test_without_an_agent_inside_no_group_is_asked_for(
    engine, monkeypatch, organization, workspace, dataset_eval, tree_calls, kind
):
    from model_hub.tasks import composite_runner

    engine("python_v2")
    monkeypatch.setattr(agent_engine_groups, "stored_group", _statement_timeout)
    metric = dataset_eval.metric
    if kind == "tree":
        metadata, metrics = _run_tree(_tree(organization, workspace, LLM), metric)
        assert "agent_metadata" not in metadata and metrics[0]["value"] == 1
    else:
        metric.template = composite_of(organization, workspace, LLM)
        metric.save()
        column = dataset_eval.cell(status=CellStatus.RUNNING, value="").column
        runner = composite_runner.CompositeEvaluationRunner(metric.id)
        runner._run_single_row(dataset_eval.row, column, None)
        cell = Cell.objects.get(column=column)
        assert cell.status == CellStatus.PASS.value
        assert "metadata" not in json.loads(cell.value_infos)
    assert tree_calls == [LLM["eval_type_id"]]


@pytest.mark.django_db
def test_an_agent_is_found_wherever_it_can_stand(organization, workspace):
    def holds(*configs, pinned=None, default=None):
        parent = template_of(organization, workspace, {}, template_type="composite")
        for config in configs:
            child = template_of(organization, workspace, config)
            versions = [
                EvalTemplateVersion.objects.create(
                    eval_template=child,
                    version_number=number,
                    is_default=number == 1,
                    config_snapshot=snapshot,
                )
                for number, snapshot in ((1, default or config), (2, pinned))
                if snapshot is not None
            ]
            CompositeEvalChild.objects.create(
                parent=parent,
                child=child,
                pinned_version=versions[-1] if pinned else None,
            )
        links = CompositeEvalChild.objects.filter(parent=parent)
        return agent_engine_groups._holds_agent(
            agent_engine_groups.settings_of_children(links)
        )

    tree = _tree(organization, workspace, AGENT).dag
    assert holds(LLM, AGENT) and holds(LLM, pinned=AGENT) and holds(LLM, default=AGENT)
    assert holds(LLM, {"eval_type_id": "DecisionTreeEvaluator", "dag": tree})
    llm_tree = _tree(organization, workspace, LLM).dag
    assert not holds(LLM, {"eval_type_id": "DecisionTreeEvaluator", "dag": llm_tree})
    assert not holds(LLM, LLM) and not holds()


@pytest.mark.django_db
@pytest.mark.parametrize("inside", ["composite", "tree"])
@pytest.mark.parametrize(
    ("versions", "agent_runs"),
    [
        # Each is (settings, flagged as default, deleted), the oldest first.
        ([(AGENT, True, False), (LLM, False, False)], True),
        ([(LLM, True, False), (AGENT, False, False)], False),
        # Without a flagged one that is alive, the product runs the highest.
        ([(LLM, False, False), (AGENT, False, False)], True),
        ([(AGENT, False, False), (LLM, False, False)], False),
        ([(LLM, True, True), (AGENT, False, False)], True),
        ([(AGENT, True, True), (LLM, False, False)], False),
    ],
)
def test_only_the_version_that_runs_makes_an_eval_an_agent(
    organization, workspace, inside, versions, agent_runs
):
    if inside == "tree":
        dag = _tree(organization, workspace, LLM).dag
        child = EvalTemplate.objects.get(id=dag["nodes"][0]["template_id"])
        evals = [{"dag": dag}]
    else:
        parent = composite_of(organization, workspace, LLM)
        links = CompositeEvalChild.objects.filter(parent=parent)
        links = links.select_related("child", "pinned_version")  # as every caller
        child, evals = (
            links.get().child,
            agent_engine_groups.settings_of_children(links),
        )
    for number, (config, flagged, deleted) in enumerate(versions, start=1):
        version = EvalTemplateVersion.objects.create(
            eval_template=child, version_number=number, config_snapshot=config
        )
        EvalTemplateVersion.objects.filter(id=version.id).update(
            is_default=flagged, deleted=deleted
        )
    runs = EvalTemplateVersion.objects.get_default(child).config_snapshot
    assert (runs == AGENT) is agent_runs  # what the product says

    with CaptureQueriesContext(connection) as queries:
        assert agent_engine_groups._holds_agent(evals) is agent_runs
    assert len(queries) <= 3  # the children, the evals, their versions


@pytest.mark.django_db
def test_a_skipped_tree_says_how_it_was_graded_too(
    engine, monkeypatch, organization, workspace, dataset_eval
):
    """It is stored as a result, so a copy of it has to be recognized."""
    failing = Mock(side_effect=RuntimeError("the provider is down"))
    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", failing)
    tree = _tree(organization, workspace, AGENT)
    for name, record in (("python", None), ("python_v2", {"profile": "v2"})):
        engine(name)
        metadata, metrics = _run_tree(tree, dataset_eval.metric)
        assert (metadata["status"], metrics) == ("skipped", [])
        assert metadata.get("agent_metadata") == record
    assert failing.call_count == 2


@pytest.mark.django_db
@pytest.mark.parametrize("inner_fails", [False, True])
def test_a_run_inside_another_one_leaves_the_outer_answer(
    engine, organization, dataset_eval, task_eval, inner_fails
):
    metric_id = dataset_eval.metric.id
    dataset_eval.cell()
    engine("python_v2")
    with engine_group("eval_column", metric_id):
        assert engine_for_eval(organization.id) == LEGACY
        try:
            with engine_group("eval_task", task_eval.task.id):
                assert engine_for_eval(organization.id).profile == "v2"
                move("eval_column", metric_id)
                if inner_fails:
                    raise RuntimeError
        except RuntimeError:
            assert inner_fails
        with CaptureQueriesContext(connection) as queries:
            assert engine_for_eval(organization.id) == LEGACY
        assert len(queries) == 0
    assert ask("eval_column", metric_id, organization).profile == "v2"


# --- the command ------------------------------------------------------------------------


def move(kind, object_id, *options):
    out = StringIO()
    call_command(
        "move_agent_evals", f"--kind={kind}", f"--id={object_id}", *options, stdout=out
    )
    return out.getvalue()


@pytest.mark.django_db
@pytest.mark.parametrize("asked_before", [True, False])
def test_an_old_task_is_legacy_until_somebody_moves_it(
    engine, organization, workspace, user, task_eval, asked_before
):
    task = task_eval.task
    task_eval.result(template_of(organization, workspace), "AgentEvaluator")
    engine("python_v2")
    if asked_before:
        assert ask("eval_task", task.id, organization) == LEGACY

    before = "legacy" if asked_before else "undecided"
    said = move("eval_task", task.id, f"--by={user.email.upper()}")
    assert f"{before} -> v2" in said

    assert ask("eval_task", task.id, organization).profile == "v2"
    row = AgentEngineGroup.objects.get()
    assert (row.organization, row.moved_by) == (organization, user)
    moved_at = row.moved_at
    assert moved_at is not None
    # Nothing to do is not a move.
    assert "v2 -> v2" in move("eval_task", task.id)
    row.refresh_from_db()
    assert (row.moved_at, row.moved_by) == (moved_at, user)


@pytest.mark.django_db
def test_a_moved_group_outlives_the_person_who_moved_it(
    engine, organization, dataset_eval
):
    person = User.objects.create_user(
        email="mover@example.com", password="x", organization=organization
    )
    dataset_eval.cell()
    engine("python_v2")
    move("eval_column", dataset_eval.metric.id, f"--by={person.email}")
    moved_at = AgentEngineGroup.objects.get(moved_by=person).moved_at

    models.QuerySet(User).filter(pk=person.pk).delete()

    row = AgentEngineGroup.objects.get()
    assert (row.profile, row.moved_at, row.moved_by) == ("v2", moved_at, None)
    # Without the row its old scores would put it back on legacy.
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == "v2"


@pytest.mark.django_db
def test_a_group_goes_back_to_legacy_only_when_that_is_asked_for(
    engine, organization, dataset_eval
):
    metric_id = dataset_eval.metric.id
    engine("python_v2")
    assert ask("eval_column", metric_id, organization).v2

    engine("python")  # also what a one-shot container without the settings sees
    with pytest.raises(CommandError, match="--profile legacy"):
        move("eval_column", metric_id)
    assert AgentEngineGroup.objects.get().profile == "v2"

    assert "v2 -> legacy" in move("eval_column", metric_id, "--profile=legacy")
    engine("python_v2")
    assert ask("eval_column", metric_id, organization) == LEGACY


@pytest.mark.django_db
def test_the_command_refuses_what_it_cannot_do(engine, dataset_eval):
    engine("python_v2")
    with pytest.raises(CommandError, match="There is no eval_task"):
        move("eval_task", uuid.uuid4())
    with pytest.raises(CommandError, match="invalid UUID"):
        move("eval_task", "not-a-uuid")
    with pytest.raises(CommandError, match="names nobody"):
        move("eval_column", dataset_eval.metric.id, "--by=nobody@example.com")
    assert not AgentEngineGroup.objects.exists()


@pytest.mark.django_db
def test_a_group_whose_old_results_take_too_long_to_read_can_be_moved(
    engine, monkeypatch, organization, dataset_eval
):
    """Its rows fail for as long as that lasts, so the command is its way out."""
    monkeypatch.setattr(agent_engine_groups, "_has_verdicts", _statement_timeout)
    engine("python_v2")
    metric_id = dataset_eval.metric.id
    with pytest.raises(GroupUndecided):
        ask("eval_column", metric_id, organization)

    assert "undecided -> v2" in move("eval_column", metric_id)
    assert ask("eval_column", metric_id, organization).profile == "v2"


def test_an_operator_may_run_both_commands():
    """manage.py refuses every command that is on neither of these two lists."""
    from model_hub.apps import (
        OPERATOR_STARTUP_MUTATION_COMMANDS,
        STARTUP_SAFE_MANAGEMENT_COMMANDS,
    )

    commands = {"move_agent_evals", "build_calibration_set"}
    assert commands <= OPERATOR_STARTUP_MUTATION_COMMANDS
    # They write, so they are not for every process of an installed product.
    assert not commands & STARTUP_SAFE_MANAGEMENT_COMMANDS


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status,expected", [(CellStatus.PASS, "legacy"), (CellStatus.ERROR, "v2")]
)
def test_profile_before_first_full_reset(
    engine, organization, dataset_eval, status, expected
):
    cell = dataset_eval.cell(
        status=status,
        value="Passed" if status == CellStatus.PASS else "Provider unavailable",
    )
    engine("python_v2")
    runner = EvaluationRunner(
        dataset_eval.metric.id, format_output=True, is_only_eval=True
    )
    runner.eval_template = dataset_eval.metric.template
    runner.user_eval_metric = dataset_eval.metric
    runner.replace_column_id = cell.column_id
    runner._create_or_update_column(dataset_eval.dataset, {})
    cell.refresh_from_db()
    assert cell.status == CellStatus.RUNNING.value
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source",
    [SourceChoices.EXPERIMENT_EVALUATION, SourceChoices.OPTIMISATION_EVALUATION],
)
def test_batch_reset_keeps_grade_before_clearing_the_cell(
    engine, organization, dataset_eval, source
):
    cell = dataset_eval.cell(source=source, source_id="variant-sourceid-{metric}")
    engine("python_v2")
    eval_runner.bulk_update_or_create_cells(
        [cell.row_id],
        cell.column_id,
        cell.dataset_id,
        {"value": "", "value_infos": "{}", "status": "running"},
    )
    cell.refresh_from_db()
    assert cell.value == ""
    assert ask("eval_column", dataset_eval.metric.id, organization).profile == "legacy"
