"""The catalog tools that close the gaps people asked for most.

Every tool runs through ``DjangoAPIExecutor`` against real rows: once as the owner
of the rows, once as somebody from another organization, and, when it writes, once
as a viewer of the workspace. Only what leaves the process is replaced: stopping a
workflow, and dispatching a paid analysis.

``MCP_TOOL_MANIFEST`` runs the same tests against another manifest than the
committed one, such as the output of ``scripts/generate-mcp-tools.py --output``.
"""

import json
import os
import time
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.response_formatter import (
    ResponseFormatter,
)
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import DEFAULT_MANIFEST_PATH, GeneratedToolRegistry
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import AgentDefinition, RunTest
from simulate.models.test_execution import TestExecution
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.feed_alert import ErrorFeedAlertRule
from tracer.models.monitor import UserAlertMonitor
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    FeedIssueStatus,
    Priority,
    TraceErrorAnalysis,
    TraceErrorGroup,
)
from tracer.models.trace_session import TraceSession
from tracer.tests._ch_seed import (
    seed_ch_spans,
    seed_ch_trace_sessions,
    truncate_ch_spans,
)

pytestmark = pytest.mark.django_db

EMAIL = "dev@example.com"


@pytest.fixture(scope="module")
def tools():
    path = os.environ.get("MCP_TOOL_MANIFEST")
    return GeneratedToolRegistry.from_manifest(
        Path(path) if path else DEFAULT_MANIFEST_PATH
    )


@pytest.fixture
def call(tools):
    def run(name, arguments, context):
        tool = tools.get(name)
        assert tool is not None, f"{name} is not in the manifest"
        return executor.execute_sync(tool, arguments, context)

    return run


@pytest.fixture(autouse=True)
def outside(monkeypatch):
    """What the tools start or stop in other processes, and the plan gates."""
    calls = SimpleNamespace(
        experiment=Mock(return_value={"main_cancelled": True, "rerun_cancelled": 0}),
        optimization=Mock(return_value=True),
        run=Mock(return_value=True),
        analysis=Mock(),
    )
    monkeypatch.setattr(
        "tfc.temporal.experiments.cancel_all_experiment_workflows", calls.experiment
    )
    monkeypatch.setattr(
        "model_hub.views.dataset_optimization.cancel_dataset_optimization",
        calls.optimization,
    )
    monkeypatch.setattr("simulate.temporal.client.cancel_test_execution", calls.run)
    monkeypatch.setattr(
        "simulate.temporal.client.cancel_simulation_runner_workflow",
        Mock(return_value=False),
    )
    monkeypatch.setattr("tracer.tasks.run_deep_analysis_on_demand", calls.analysis)
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_, **__: None)
    monkeypatch.setattr(
        "tracer.services.feed_alerts.rules.check_ee_feature", lambda *_, **__: None
    )
    return calls


@pytest.fixture
def owner(user, workspace):
    return MCPRequestContext(user, user.organization, workspace)


@pytest.fixture
def viewer(organization, workspace):
    account = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="viewer",
    )
    return MCPRequestContext(account, organization, workspace)


@pytest.fixture
def world(owner):
    """One row of everything the tools act on, in the owner's workspace."""
    tenant = {"organization": owner.organization, "workspace": owner.workspace}
    set_workspace_context(user=owner.user, **tenant)
    now = timezone.now()

    project = Project.objects.create(
        name="support-bot",
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
        **tenant,
    )
    trace = Trace.objects.create(project=project, name="chat")
    span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="chat",
        observation_type="llm",
        start_time=now - timedelta(seconds=2),
        end_time=now,
        latency_ms=2000,
        model="gpt-4o-mini",
        provider="openai",
        total_tokens=15,
        input="Where is my refund?",
        output="It arrives tomorrow.",
        status="OK",
    )
    seed_ch_spans([span])

    dataset = Dataset.objects.create(name="golden", source="build", **tenant)
    question = Column.objects.create(
        name="question", dataset=dataset, data_type="text", source="OTHERS"
    )
    score = Column.objects.create(
        name="score", dataset=dataset, data_type="float", source="OTHERS"
    )
    rows = [Row.objects.create(dataset=dataset, order=order) for order in range(2)]
    for row, text, number in zip(rows, ("a", "b"), ("1.7", "n/a"), strict=True):
        Cell.objects.create(dataset=dataset, row=row, column=question, value=text)
        Cell.objects.create(dataset=dataset, row=row, column=score, value=number)
    dataset.column_order = [str(question.id), str(score.id)]
    dataset.column_config = {key: {"is_visible": True} for key in dataset.column_order}
    dataset.save()

    template = EvalTemplate.objects.create(
        name="one-line",
        owner="user",
        eval_type="code",
        config={
            "eval_type_id": "OneLine",
            "required_keys": ["text"],
            "output": "Pass/Fail",
            "config": {},
        },
        **tenant,
    )
    metric = UserEvalMetric.objects.create(
        name="one-line",
        dataset=dataset,
        template=template,
        status="Running",
        config={},
        **tenant,
    )
    verdicts = Column.objects.create(
        name="one-line",
        dataset=dataset,
        data_type="text",
        source="evaluation",
        source_id=str(metric.id),
    )
    waiting = Cell.objects.create(
        dataset=dataset, row=rows[0], column=verdicts, value="", status="running"
    )
    config = CustomEvalConfig.objects.create(
        name="one-line",
        project=project,
        eval_template=template,
        config={},
        mapping={"text": "output"},
        filters={},
    )
    task = EvalTask.objects.create(
        project=project,
        name="online one-line",
        filters={},
        sampling_rate=100.0,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.PAUSED,
        spans_limit=100,
    )
    task.evals.add(config)

    snapshot = Dataset.objects.create(
        name="golden snapshot", source="experiment_snapshot", **tenant
    )
    experiment = ExperimentsTable.objects.create(
        name="models", dataset=dataset, snapshot_dataset=snapshot, status="Running"
    )
    experiment.user_eval_template_ids.add(metric)
    row = Row.objects.create(dataset=snapshot, order=0)
    for name, verdict in (("big model", "Passed"), ("small model", "Failed")):
        variant = ExperimentDatasetTable.objects.create(
            name=name, experiment=experiment, status="Completed"
        )
        answers = Column.objects.create(
            name=name,
            dataset=snapshot,
            data_type="text",
            source="experiment",
            source_id=str(variant.id),
        )
        results = Column.objects.create(
            name=f"one-line-{name}",
            dataset=snapshot,
            data_type="text",
            source="experiment_evaluation",
            source_id=f"{variant.id}-sourceid-{metric.id}",
        )
        variant.columns.add(answers, results)
        usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
        Cell.objects.create(
            dataset=snapshot,
            row=row,
            column=answers,
            value="an answer",
            status="pass",
            value_infos=json.dumps({"metadata": {"usage": usage, "response_time": 2}}),
        )
        Cell.objects.create(
            dataset=snapshot, row=row, column=results, value=verdict, status="pass"
        )

    optimization = OptimizeDataset.objects.create(
        name="shorter prompt",
        column=question,
        optimizer_algorithm="random_search",
        optimizer_config={},
        status=OptimizeDataset.StatusType.RUNNING,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
    )

    prompt = PromptTemplate.objects.create(name="refund-agent", **tenant)
    for number in (1, 2):
        PromptVersion.objects.create(
            original_template=prompt,
            template_version=f"v{number}",
            prompt_config_snapshot={
                "messages": [{"role": "user", "content": f"text {number}"}]
            },
            variable_names={},
            is_draft=False,
            is_default=number == 2,
        )
    PromptLabel.no_workspace_objects.create(name="canary", type="custom", **tenant)

    monitor = UserAlertMonitor.objects.create(
        project=project,
        name="errors",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=20,
        notification_emails=[EMAIL],
        **tenant,
    )
    issue = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="SUP-1",
        error_type="tool_failure",
        source=ClusterSource.SCANNER,
        issue_group="Tool failures",
        issue_category="Timeout",
        title="Refund API timed out",
        error_count=1,
        total_events=1,
        unique_traces=1,
        priority=Priority.HIGH,
        status=FeedIssueStatus.ESCALATING,
    )
    ErrorClusterTraces.objects.create(cluster=issue, trace=trace)

    label = AnnotationsLabels.objects.create(
        name="Correct?", type="thumbs_up_down", settings={}, **tenant
    )
    queue = AnnotationQueue.objects.create(
        name="Refund review", created_by=owner.user, **tenant
    )

    agent = AgentDefinition.objects.create(
        agent_name="bot", agent_type="text", inbound=True, languages=["en"], **tenant
    )
    suite = RunTest.objects.create(name="nightly", agent_definition=agent, **tenant)
    run = TestExecution.objects.create(run_test=suite, status="running", started_at=now)
    clear_workspace_context()

    yield SimpleNamespace(
        project=project,
        trace=trace,
        span=span,
        dataset=dataset,
        question=question,
        score=score,
        rows=rows,
        template=template,
        metric=metric,
        waiting=waiting,
        task=task,
        experiment=experiment,
        optimization=optimization,
        prompt=prompt,
        monitor=monitor,
        issue=issue,
        label=label,
        queue=queue,
        run=run,
    )
    truncate_ch_spans()


@pytest.fixture
def stranger(world):
    """The owner of another organization. Made last: it must not get the rows above."""
    organization = Organization.objects.create(name="Somebody else")
    workspace = Workspace.objects.create(
        name="Theirs", organization=organization, is_default=True, is_active=True
    )
    account = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="stranger",
    )
    clear_workspace_context()
    return MCPRequestContext(account, organization, workspace)


@pytest.fixture
def neighbour(world, owner):
    """An admin of another workspace of the same organization."""
    workspace = Workspace.objects.create(
        name="Next door",
        organization=owner.organization,
        is_default=False,
        is_active=True,
    )
    account = _make_workspace_user(
        owner.organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="neighbour",
    )
    clear_workspace_context()
    return MCPRequestContext(account, owner.organization, workspace)


# Arguments that work for the owner of ``world``.
READS = {
    "get_experiment_results": lambda w: {"experiment_id": str(w.experiment.id)},
    "list_annotation_labels": lambda w: {},
    "list_eval_task_errors": lambda w: {"eval_task_id": str(w.task.id)},
    "list_prompt_labels": lambda w: {},
}
WRITES = {
    "add_annotation_queue_items": lambda w: {
        "queue_id": str(w.queue.id),
        "project_id": str(w.project.id),
        "items": [{"source_type": "trace", "source_id": str(w.trace.id)}],
    },
    "add_traces_to_dataset": lambda w: {
        "dataset_id": str(w.dataset.id),
        "trace_ids": [str(w.trace.id)],
        "mapping_config": [{"col_name": "question", "span_field": "input"}],
        "new_mapping_config": [
            {"col_name": "answer", "span_field": "output", "data_type": "text"}
        ],
        "bulk_sync": True,
    },
    "change_dataset_column_type": lambda w: {
        "dataset_id": str(w.dataset.id),
        "column_id": str(w.score.id),
        "new_column_type": "integer",
        "preview": False,
    },
    "create_alert_rule": lambda w: {
        "kind": "metric",
        "name": "LLM errors above 5%",
        "project": str(w.project.id),
        "metric_type": "llm_api_failure_rates",
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "critical_threshold_value": 0.05,
        "warning_threshold_value": 0.02,
        "alert_frequency": 15,
        "notification_emails": [EMAIL],
    },
    "create_annotation_queue": lambda w: {
        "name": "Second review",
        "label_ids": [str(w.label.id)],
        "instructions": "Is the answer correct and polite?",
    },
    "create_dataset_with_columns": lambda w: {
        "dataset_name": "refund-golden-set",
        "number_of_rows": 0,
        "columns": [
            {"name": "input", "type": "text", "role": "input"},
            {"name": "expected", "type": "text", "role": "expected"},
        ],
    },
    "create_prompt_with_text": lambda w: {
        "name": "returns-agent",
        "is_draft": False,
        "prompt_config": [
            {
                "messages": [
                    {"role": "system", "content": "You help with refunds."},
                    {"role": "user", "content": "Help {{name}}"},
                ],
                "configuration": {"model": "gpt-4o-mini", "temperature": 0.2},
            }
        ],
        "variable_names": {"name": ["Ada", "Lin"]},
    },
    "delete_dataset_column": lambda w: {
        "dataset_id": str(w.dataset.id),
        "column_id": str(w.score.id),
    },
    "delete_dataset_rows": lambda w: {
        "dataset_id": str(w.dataset.id),
        "row_ids": [str(w.rows[0].id)],
    },
    "delete_eval_task": lambda w: {"eval_task_ids": [str(w.task.id)]},
    "delete_eval_template": lambda w: {"eval_template_id": str(w.template.id)},
    "delete_prompt_template": lambda w: {"id": str(w.prompt.id)},
    "run_evaluation": lambda w: {
        "template_id": str(w.template.id),
        "mapping": {"text": "It arrives tomorrow."},
    },
    "set_default_prompt_version": lambda w: {
        "id": str(w.prompt.id),
        "version_name": "v1",
    },
    "start_error_cluster_analysis": lambda w: {
        "cluster_id": "SUP-1",
        "trace_id": str(w.trace.id),
    },
    "stop_dataset_evaluation": lambda w: {
        "dataset_id": str(w.dataset.id),
        "eval_id": str(w.metric.id),
    },
    "stop_experiment": lambda w: {"experiment_id": str(w.experiment.id)},
    "stop_optimization_run": lambda w: {"id": str(w.optimization.id)},
    "stop_simulation_run": lambda w: {"test_execution_id": str(w.run.id)},
    "update_alert_rule": lambda w: {
        "alert_kind": "metric",
        "alert_id": str(w.monitor.id),
        "enabled": False,
    },
    "update_error_cluster": lambda w: {"cluster_id": "SUP-1", "status": "resolved"},
}
DELETES = {
    "change_dataset_column_type",
    "delete_dataset_column",
    "delete_dataset_rows",
    "delete_eval_task",
    "delete_eval_template",
    "delete_prompt_template",
}
SPENDS_OR_SENDS = {
    "create_alert_rule",
    "run_evaluation",
    "start_error_cluster_analysis",
    "update_alert_rule",
}
# These make something new in the caller's own workspace and name no row of anybody.
SELF_CONTAINED = {"create_dataset_with_columns", "create_prompt_with_text"}

STATE = (
    AnnotationQueue,
    AnnotationsLabels,
    Cell,
    Column,
    Dataset,
    ErrorFeedAlertRule,
    EvalTask,
    EvalTemplate,
    ExperimentsTable,
    OptimizeDataset,
    PromptTemplate,
    PromptVersion,
    QueueItem,
    Row,
    TestExecution,
    TraceErrorGroup,
    UserAlertMonitor,
    UserEvalMetric,
)


def state():
    """Every stored field of every row the tools can touch."""
    return {
        model.__name__: {
            row.pop("id"): row for row in model._base_manager.order_by("pk").values()
        }
        for model in STATE
    }


def test_the_marks_a_client_asks_before_running(tools):
    for name in READS:
        assert tools.get(name).annotations["readOnlyHint"] is True, name
    for name in WRITES:
        marks = tools.get(name).annotations
        assert marks["readOnlyHint"] is False, name
        assert marks["destructiveHint"] is (name in DELETES), name
        assert marks["openWorldHint"] is (name in SPENDS_OR_SENDS), name


def reaches_nothing(name, call, world, outsider, outside):
    arguments = (READS | WRITES)[name](world)
    before = state()

    if name in SELF_CONTAINED or name.startswith("list_") and not arguments:
        answer = json.dumps(call(name, arguments, outsider), default=str)
        assert "Correct?" not in answer and "canary" not in answer
    else:
        with pytest.raises(APIExecutionError) as refused:
            call(name, arguments, outsider)
        assert refused.value.status_code in (400, 403, 404), refused.value

    after = state()
    for model, rows in before.items():
        assert {key: after[model].get(key) for key in rows} == rows, model
        for key in after[model].keys() - rows.keys():
            made = after[model][key]
            for scope in ("organization", "workspace"):
                own = getattr(outsider, scope).id
                assert made.get(f"{scope}_id", own) == own, model
    outside.experiment.assert_not_called()
    outside.optimization.assert_not_called()
    outside.run.assert_not_called()
    outside.analysis.delay.assert_not_called()


@pytest.mark.parametrize("name", sorted(READS | WRITES))
def test_another_organization_reaches_nothing(name, call, world, stranger, outside):
    reaches_nothing(name, call, world, stranger, outside)


@pytest.mark.parametrize("name", sorted(READS | WRITES))
def test_another_workspace_reaches_nothing(name, call, world, neighbour, outside):
    reaches_nothing(name, call, world, neighbour, outside)


@pytest.mark.parametrize("name", sorted(WRITES))
def test_a_viewer_changes_nothing(name, call, world, viewer, outside):
    before = state()

    with pytest.raises(APIExecutionError) as refused:
        call(name, WRITES[name](world), viewer)

    assert refused.value.status_code == 403
    assert state() == before
    outside.analysis.delay.assert_not_called()


def rows_of_their_own(outsider, call):
    """What an outsider needs to get past the check on the outer row of a tool."""
    tenant = {"organization": outsider.organization, "workspace": outsider.workspace}
    set_workspace_context(user=outsider.user, **tenant)
    project = Project.objects.create(
        name="mine",
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
        **tenant,
    )
    trace = Trace.objects.create(project=project, name="mine")
    dataset = Dataset.objects.create(name="mine", source="build", **tenant)
    column = Column.objects.create(
        name="question", dataset=dataset, data_type="text", source="OTHERS"
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, row=row, column=column, value="mine")
    template = EvalTemplate.objects.create(
        name="mine",
        owner="user",
        eval_type="code",
        config={
            "eval_type_id": "OneLine",
            "required_keys": ["text"],
            "output": "Pass/Fail",
            "config": {},
        },
        **tenant,
    )
    label = AnnotationsLabels.objects.create(
        name="mine", type="thumbs_up_down", settings={}, **tenant
    )
    task = EvalTask.objects.create(
        project=project,
        name="mine",
        filters={},
        sampling_rate=100.0,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.PAUSED,
        spans_limit=1,
    )
    issue = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="MINE-1",
        error_type="tool_failure",
        source=ClusterSource.SCANNER,
        issue_group="Tool failures",
        issue_category="Timeout",
        title="mine",
        error_count=1,
        total_events=1,
        unique_traces=1,
        priority=Priority.HIGH,
        status=FeedIssueStatus.ESCALATING,
    )
    ErrorClusterTraces.objects.create(cluster=issue, trace=trace)
    clear_workspace_context()
    queue = call(
        "create_annotation_queue",
        {"name": "mine", "label_ids": [str(label.id)]},
        outsider,
    )
    return SimpleNamespace(
        project=str(project.id),
        dataset=str(dataset.id),
        row=str(row.id),
        template=str(template.id),
        task=task,
        queue=str(queue["id"]),
    )


@pytest.mark.parametrize("who", ["stranger", "neighbour"])
def test_their_own_row_does_not_open_somebody_elses_parts(
    who, request, call, world, owner, outside, monkeypatch
):
    """The outer ID is the caller's, the inner one is not: every tool refuses it."""
    outsider = request.getfixturevalue(who)
    mine = rows_of_their_own(outsider, call)
    folder = PromptFolder.no_workspace_objects.create(
        name="theirs", organization=owner.organization, workspace=owner.workspace
    )
    config = CustomEvalConfig.no_workspace_objects.get(project=world.project)
    run = Mock(return_value={"output": "Passed", "reason": "ok"})
    monkeypatch.setattr("model_hub.views.separate_evals.run_eval_func", run)
    evaluation = {"template_id": mine.template, "mapping": {"text": "one line"}}
    trace_id, span_id = str(world.trace.id), world.span.id
    copy = {
        "dataset_id": mine.dataset,
        "mapping_config": [{"col_name": "question", "span_field": "input"}],
    }
    their_column = {"dataset_id": mine.dataset, "column_id": str(world.score.id)}
    before = state()

    attempts = [
        *(
            (
                "add_annotation_queue_items",
                {
                    "queue_id": mine.queue,
                    "items": [{"source_type": kind, "source_id": str(source)}],
                    **project,
                },
            )
            for kind, source in (
                ("trace", trace_id),
                ("observation_span", span_id),
                ("dataset_row", world.rows[0].id),
            )
            for project in (
                {},
                {"project_id": mine.project},
                {"project_id": str(world.project.id)},
            )
        ),
        (
            "add_annotation_queue_items",
            {
                "queue_id": mine.queue,
                "selection": {
                    "mode": "filter",
                    "source_type": "trace",
                    "project_id": str(world.project.id),
                    "filter": [],
                },
            },
        ),
        *(
            ("add_traces_to_dataset", {**copy, **ids, "bulk_sync": now})
            for ids in ({"trace_ids": [trace_id]}, {"span_ids": [span_id]})
            for now in (True, False)
        ),
        ("change_dataset_column_type", {**their_column, "new_column_type": "text"}),
        ("delete_dataset_column", their_column),
        (
            "delete_dataset_rows",
            {
                "dataset_id": mine.dataset,
                "row_ids": [mine.row, str(world.rows[0].id)],
            },
        ),
        (
            "stop_dataset_evaluation",
            {"dataset_id": mine.dataset, "eval_id": str(world.metric.id)},
        ),
        (
            "create_annotation_queue",
            {"name": "second", "label_ids": [str(world.label.id)]},
        ),
        (
            "create_prompt_with_text",
            {
                **WRITES["create_prompt_with_text"](world),
                "prompt_folder": str(folder.id),
            },
        ),
        (
            "create_alert_rule",
            {
                "kind": "metric",
                "name": "their evaluation",
                "project": mine.project,
                "metric_type": "evaluation_metrics",
                "metric": str(config.id),
                "threshold_type": "static",
                "threshold_operator": "greater_than",
                "critical_threshold_value": 0.5,
            },
        ),
        (
            "create_alert_rule",
            {
                "kind": "error_feed",
                "name": "their issues",
                "project_id": str(world.project.id),
                "trigger_type": "new_issue",
                "email_enabled": True,
                "email_recipients": [EMAIL],
            },
        ),
        (
            "start_error_cluster_analysis",
            {"cluster_id": "MINE-1", "trace_id": trace_id},
        ),
        ("run_evaluation", {**evaluation, "trace_id": trace_id}),
        ("run_evaluation", {**evaluation, "span_id": span_id}),
        ("run_evaluation", {**evaluation, "project_id": str(world.project.id)}),
        (
            "run_evaluation",
            {**evaluation, "trace_id": trace_id, "project_id": mine.project},
        ),
    ]
    if who == "stranger":
        attempts.append(
            (
                "update_error_cluster",
                {"cluster_id": "MINE-1", "assignee": owner.user.email},
            )
        )
    for name, arguments in attempts:
        with pytest.raises(APIExecutionError) as refused:
            call(name, arguments, outsider)
        assert refused.value.status_code in (400, 404), (name, arguments)
        assert not str(refused.value).startswith("Invalid tool arguments"), name

    assert state() == before
    run.assert_not_called()
    outside.analysis.delay.assert_not_called()

    # Unknown IDs are ignored here, so theirs goes and the other one stays.
    call(
        "delete_eval_task",
        {"eval_task_ids": [str(mine.task.id), str(world.task.id)]},
        outsider,
    )
    left = EvalTask.no_workspace_objects.values_list("id", flat=True)
    assert world.task.id in left and mine.task.id not in left


# --- what each tool does for the owner ---------------------------------------


def test_run_evaluation_returns_the_verdict_and_the_reason(call, world, owner):
    arguments = WRITES["run_evaluation"](world)
    passed = call("run_evaluation", arguments, owner)
    assert passed["output"] == "Passed"
    assert passed["reason"]
    assert passed["log_id"]

    failed = call(
        "run_evaluation", {**arguments, "mapping": {"text": "one\ntwo"}}, owner
    )
    assert failed["output"] == "Failed"


def test_run_evaluation_hands_over_the_trace_and_the_span(
    call, world, owner, monkeypatch
):
    run = Mock(return_value={"output": "Passed", "reason": "ok"})
    monkeypatch.setattr("model_hub.views.separate_evals.run_eval_func", run)

    call(
        "run_evaluation",
        {
            **WRITES["run_evaluation"](world),
            "trace_id": str(world.trace.id),
            "span_id": world.span.id,
            "project_id": str(world.project.id),
        },
        owner,
    )

    sent = run.call_args.kwargs
    assert sent["trace_context"]["id"] == str(world.trace.id)
    assert sent["span_context"]["id"] == world.span.id


def test_run_evaluation_does_not_bill_for_a_trace_it_cannot_read(
    call, world, owner, monkeypatch
):
    run = Mock()
    monkeypatch.setattr("model_hub.views.separate_evals.run_eval_func", run)

    with pytest.raises(APIExecutionError, match="trace_id.*Nothing was run"):
        call(
            "run_evaluation",
            {**WRITES["run_evaluation"](world), "trace_id": str(uuid.uuid4())},
            owner,
        )
    run.assert_not_called()


def test_run_evaluation_offers_only_what_an_agent_can_fill(tools):
    assert set(tools.get("run_evaluation").input_schema["properties"]) == {
        "template_id",
        "mapping",
        "model",
        "params",
        "trace_id",
        "span_id",
        "session_id",
        "project_id",
    }


@pytest.mark.parametrize(
    ("template_type", "model"), [("Futureagi", "turing_large"), ("Llm", "gpt-4o-mini")]
)
def test_test_evaluation_tries_a_judge_that_is_not_saved(
    call, world, owner, monkeypatch, template_type, model
):
    monkeypatch.setattr(
        "tfc.ee_gates.ee_model_gate_for_template", lambda *_, **__: None
    )
    run = Mock(return_value={"output": "Passed", "reason": "polite"})
    monkeypatch.setattr("model_hub.views.separate_evals.run_eval_func", run)
    before = state()

    call(
        "test_evaluation",
        {
            "name": "refund-test",
            "template_type": template_type,
            "model": model,
            "output_type": "Pass/Fail",
            "criteria": "Pass if {{output}} is polite.",
            "required_keys": ["output"],
            "config": {"mapping": {"output": "Thanks, happy to help!"}},
        },
        owner,
    )

    config, inputs = run.call_args.args[:2]
    assert config["config"]["rule_prompt"] == "Pass if {{output}} is polite."
    assert inputs == {"output": "Thanks, happy to help!"}
    assert state() == before


def test_create_dataset_with_columns_makes_typed_columns_and_no_row(call, world, owner):
    made = call(
        "create_dataset_with_columns",
        WRITES["create_dataset_with_columns"](world),
        owner,
    )

    assert (made["rows_created"], made["columns_created"]) == (0, 2)
    dataset = Dataset.no_workspace_objects.get(id=made["dataset_id"])
    assert dataset.workspace_id == owner.workspace.id
    columns = Column.no_workspace_objects.filter(dataset=dataset)
    assert {(column.name, column.data_type) for column in columns} == {
        ("input", "text"),
        ("expected", "text"),
    }
    # The next call an agent makes, with the same column names.
    call(
        "add_dataset_rows",
        {
            "dataset_id": made["dataset_id"],
            "rows": [
                {
                    "cells": [
                        {"column_name": "input", "value": "Where is my refund?"},
                        {"column_name": "expected", "value": "Tomorrow."},
                    ]
                }
            ],
        },
        owner,
    )
    assert Row.no_workspace_objects.filter(dataset=dataset).count() == 1


def test_get_experiment_results_compares_the_variants(call, world, owner):
    result = call(
        "get_experiment_results", READS["get_experiment_results"](world), owner
    )

    variants = {row["experiment_dataset_name"]: row for row in result["table_data"]}
    assert variants["big model"]["one-line"] == 100
    assert variants["small model"]["one-line"] == 0
    assert variants["big model"]["total_token"] == 150
    assert variants["big model"]["average_response_time"] == 2
    assert variants["big model"]["rank"] is None
    # What tells an average of 0 from an evaluator without results.
    assert variants["small model"]["scored_rows"] == {"one-line": 1}
    assert variants["small model"]["rows"] == 1


def test_the_time_of_a_variant_is_in_milliseconds(tools):
    """The average is taken over what a prompt run stores, which is milliseconds."""
    answer = SimpleNamespace(
        model="gpt-4o",
        choices=[SimpleNamespace(message=SimpleNamespace(content="Hi"))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    _, stored = ResponseFormatter.format_llm_response(
        answer, "gpt-4o", start_time=time.time() - 2
    )

    assert 2_000 <= stored["metadata"]["response_time"] < 60_000
    description = tools.get("get_experiment_results").description
    assert "average_response_time in milliseconds" in description


def test_add_traces_to_dataset_copies_once(call, world, owner):
    arguments = WRITES["add_traces_to_dataset"](world)
    first = call("add_traces_to_dataset", arguments, owner)
    again = call("add_traces_to_dataset", arguments, owner)

    assert (first["added"], first["skipped"]) == (1, 0)
    assert (again["added"], again["skipped"]) == (0, 1)
    copied = Row.no_workspace_objects.filter(dataset=world.dataset).latest("order")
    values = dict(
        Cell.no_workspace_objects.filter(row=copied).values_list(
            "column__name", "value"
        )
    )
    assert values["question"] == "Where is my refund?"
    assert values["answer"] == "It arrives tomorrow."


def test_add_traces_to_dataset_fills_every_field_the_guide_names(call, world, owner):
    fields = {
        "input": "Where is my refund?",
        "output": "It arrives tomorrow.",
        "model": "gpt-4o-mini",
        "name": "chat",
        "status": "OK",
        "latency_ms": "2000",
        "total_tokens": "15",
        "trace_id": str(world.trace.id),
    }
    present = ["cost", "metadata", "span_attributes", "start_time"]
    call(
        "add_traces_to_dataset",
        {
            "dataset_id": str(world.dataset.id),
            "span_ids": [world.span.id],
            "new_mapping_config": [
                {"col_name": f"new {field}", "span_field": field, "data_type": "text"}
                for field in [*fields, *present]
            ],
            "bulk_sync": True,
        },
        owner,
    )
    copied = Row.no_workspace_objects.filter(dataset=world.dataset).latest("order")
    values = dict(
        Cell.no_workspace_objects.filter(row=copied).values_list(
            "column__name", "value"
        )
    )
    assert {field: values[f"new {field}"] for field in fields} == fields
    assert all(values[f"new {field}"] for field in present)


def test_add_traces_to_dataset_copies_each_trace_of_a_session(call, world, owner):
    session = TraceSession.objects.create(project=world.project, name="visit")
    later = Trace.objects.create(project=world.project, name="chat", session=session)
    Trace.objects.filter(id=world.trace.id).update(session=session)
    first = ObservationSpan.objects.get(id=world.span.id)
    second = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=world.project,
        trace=later,
        name="chat",
        observation_type="llm",
        start_time=timezone.now(),
        end_time=timezone.now(),
        input="And my voucher?",
        output="Sent.",
        status="OK",
    )
    truncate_ch_spans()
    seed_ch_spans([first, second])
    seed_ch_trace_sessions([session])
    arguments = WRITES["add_traces_to_dataset"](world)
    del arguments["trace_ids"]
    arguments["session_ids"] = [str(session.id)]

    added = call("add_traces_to_dataset", arguments, owner)
    again = call("add_traces_to_dataset", arguments, owner)

    assert (added["added"], again["added"], again["skipped"]) == (2, 0, 2)
    answers = Cell.no_workspace_objects.filter(
        row__dataset=world.dataset, column__name="answer"
    ).exclude(value=None)
    assert {"It arrives tomorrow.", "Sent."} <= {cell.value for cell in answers}


def test_add_traces_to_dataset_leaves_out_an_unknown_trace(call, world, owner):
    """The guide says to compare the counts: nothing else tells about the gap."""
    arguments = WRITES["add_traces_to_dataset"](world)
    arguments["trace_ids"].append(str(uuid.uuid4()))
    added = call("add_traces_to_dataset", arguments, owner)
    assert (added["added"], added["skipped"]) == (1, 0)


def test_add_traces_to_dataset_takes_a_span(call, world, owner):
    arguments = WRITES["add_traces_to_dataset"](world)
    del arguments["trace_ids"]
    added = call(
        "add_traces_to_dataset", {**arguments, "span_ids": [world.span.id]}, owner
    )
    assert added["added"] == 1


def test_create_alert_rule_on_a_metric(call, world, owner):
    rule = call("create_alert_rule", WRITES["create_alert_rule"](world), owner)

    saved = UserAlertMonitor.no_workspace_objects.get(id=rule["id"])
    assert saved.workspace_id == owner.workspace.id
    assert saved.critical_threshold_value == 0.05
    assert saved.notification_emails == [EMAIL]
    assert saved.is_mute is False


@pytest.mark.parametrize(
    "rule",
    [
        {"metric_type": "daily_cost", "critical_threshold_value": 40},
        {
            "metric_type": "daily_tokens_spent",
            "threshold_type": "percentage_change",
            "critical_threshold_value": 30,
            "auto_threshold_time_window": 10080,
        },
        {
            "metric_type": "span_response_time",
            "critical_threshold_value": 3000,
            "filters": {"observation_type": ["tool"]},
        },
        {"metric_type": "token_usage", "threshold_type": "anomaly_detection"},
        {
            "metric_type": "daily_cost",
            "critical_threshold_value": 40,
            "slack_webhook_url": "https://hooks.slack.com/services/T000/B000/fixture",
        },
    ],
    ids=["cost", "percentage", "latency-of-tools", "anomaly", "slack"],
)
def test_the_alert_examples_in_the_guide_are_accepted(call, world, owner, rule):
    made = call(
        "create_alert_rule",
        {
            "kind": "metric",
            "name": "example",
            "project": str(world.project.id),
            "threshold_type": "static",
            "threshold_operator": "greater_than",
            **rule,
        },
        owner,
    )
    assert made["enabled"] is True
    # The webhook is a credential: the answer shows it masked.
    assert "fixture" not in json.dumps(made, default=str)


@pytest.mark.parametrize("choices", [None, ["Passed", "Failed"]])
def test_an_alert_on_an_evaluation_names_a_stored_choice(call, world, owner, choices):
    EvalTemplate.no_workspace_objects.filter(id=world.template.id).update(
        choices=choices
    )
    config = CustomEvalConfig.no_workspace_objects.get(project=world.project)
    rule = {
        "kind": "metric",
        "name": "too many failures",
        "project": str(world.project.id),
        "metric_type": "evaluation_metrics",
        "metric": str(config.id),
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "critical_threshold_value": 0.2,
    }
    choice = {"threshold_metric_value": "Failed"}
    accepted, refused = (rule | choice, rule) if choices else (rule, rule | choice)

    with pytest.raises(APIExecutionError, match="threshold_metric_value"):
        call("create_alert_rule", refused, owner)
    made = call("create_alert_rule", accepted, owner)
    assert made["metric"] == str(config.id)


@pytest.mark.parametrize(
    "trigger",
    [
        {"trigger_type": "new_issue"},
        {"trigger_type": "occurrences_crossed", "occurrence_threshold": 20},
        {
            "trigger_type": "severity_reached",
            "severity_threshold": "high",
            "filters": {"sources": ["eval"], "severities": ["high"]},
        },
        {"trigger_type": "escalating", "cooldown_seconds": 3600},
    ],
    ids=lambda trigger: trigger["trigger_type"],
)
def test_an_alert_on_error_issues_can_be_made_and_muted(call, world, owner, trigger):
    rule = call(
        "create_alert_rule",
        {
            "kind": "error_feed",
            "name": "Refund errors",
            "project_id": str(world.project.id),
            "email_enabled": True,
            "email_recipients": [EMAIL],
            **trigger,
        },
        owner,
    )
    assert ErrorFeedAlertRule.no_workspace_objects.get(id=rule["id"]).enabled

    muted = call(
        "update_alert_rule",
        {"alert_kind": "error_feed", "alert_id": rule["id"], "enabled": False},
        owner,
    )
    assert muted["enabled"] is False
    assert not ErrorFeedAlertRule.no_workspace_objects.get(id=rule["id"]).enabled


def test_update_alert_rule_mutes_changes_and_unmutes(call, world, owner):
    rule = {"alert_kind": "metric", "alert_id": str(world.monitor.id)}

    call("update_alert_rule", {**rule, "enabled": False}, owner)
    world.monitor.refresh_from_db()
    assert world.monitor.is_mute is True

    call(
        "update_alert_rule",
        {**rule, "enabled": True, "critical_threshold_value": 50},
        owner,
    )
    world.monitor.refresh_from_db()
    assert world.monitor.is_mute is False
    assert world.monitor.critical_threshold_value == 50
    assert world.monitor.notification_emails == [EMAIL]


def test_update_alert_rule_keeps_and_hides_the_webhook(call, world, owner):
    webhook = "https://hooks.slack.com/services/T000/B000/fixture"
    UserAlertMonitor.no_workspace_objects.filter(id=world.monitor.id).update(
        slack_webhook_url=webhook
    )
    answer = call("update_alert_rule", WRITES["update_alert_rule"](world), owner)

    assert answer["slack_configured"] is True
    assert "fixture" not in json.dumps(answer, default=str)
    world.monitor.refresh_from_db()
    assert world.monitor.slack_webhook_url == webhook


def test_stop_experiment_leaves_a_finished_one_alone(call, world, owner, outside):
    ExperimentsTable.no_workspace_objects.filter(id=world.experiment.id).update(
        status="Completed"
    )
    with pytest.raises(APIExecutionError, match="not running"):
        call("stop_experiment", WRITES["stop_experiment"](world), owner)
    world.experiment.refresh_from_db()
    assert world.experiment.status == "Completed"
    outside.experiment.assert_not_called()


def test_stop_experiment_keeps_the_results(call, world, owner, outside):
    call("stop_experiment", WRITES["stop_experiment"](world), owner)

    outside.experiment.assert_called_once_with(str(world.experiment.id))
    world.experiment.refresh_from_db()
    assert world.experiment.status == "Cancelled"
    left = call("get_experiment_results", READS["get_experiment_results"](world), owner)
    assert len(left["table_data"]) == 2


def test_stop_optimization_run(call, world, owner, outside):
    call("stop_optimization_run", WRITES["stop_optimization_run"](world), owner)

    outside.optimization.assert_called_once_with(str(world.optimization.id))
    world.optimization.refresh_from_db()
    assert world.optimization.status == OptimizeDataset.StatusType.CANCELLED
    with pytest.raises(APIExecutionError, match="Cannot stop"):
        call("stop_optimization_run", WRITES["stop_optimization_run"](world), owner)


def test_stop_simulation_run_leaves_a_finished_run_alone(call, world, owner, outside):
    arguments = WRITES["stop_simulation_run"](world)
    assert call("stop_simulation_run", arguments, owner)["success"] is True
    outside.run.assert_called_once_with(str(world.run.id))
    world.run.refresh_from_db()
    assert world.run.status == TestExecution.ExecutionStatus.CANCELLING

    TestExecution.no_workspace_objects.filter(id=world.run.id).update(
        status=TestExecution.ExecutionStatus.COMPLETED
    )
    with pytest.raises(APIExecutionError, match="already finished"):
        call("stop_simulation_run", arguments, owner)


def test_stop_dataset_evaluation_marks_the_unfinished_cells(call, world, owner):
    call("stop_dataset_evaluation", WRITES["stop_dataset_evaluation"](world), owner)

    world.metric.refresh_from_db()
    world.waiting.refresh_from_db()
    assert world.metric.status == "Error"
    assert world.waiting.status == "error"
    assert "stopped by user" in world.waiting.value_infos


def test_set_default_prompt_version_moves_the_default(call, world, owner):
    call(
        "set_default_prompt_version", WRITES["set_default_prompt_version"](world), owner
    )

    defaults = PromptVersion.no_workspace_objects.filter(
        original_template=world.prompt, is_default=True
    )
    assert [version.template_version for version in defaults] == ["v1"]


def test_list_prompt_labels(call, world, owner):
    labels = call("list_prompt_labels", {}, owner)
    assert "canary" in {label["name"] for label in labels["results"]}


def test_create_prompt_with_text_saves_the_text(call, world, owner):
    made = call(
        "create_prompt_with_text", WRITES["create_prompt_with_text"](world), owner
    )

    version = PromptVersion.no_workspace_objects.get(original_template_id=made["id"])
    assert version.template_version == "v1"
    assert version.is_draft is False
    assert version.prompt_config_snapshot["messages"][1]["content"] == "Help {{name}}"
    assert version.original_template.workspace_id == owner.workspace.id


def test_update_error_cluster_sets_status_and_assignee(call, world, owner):
    call(
        "update_error_cluster",
        {
            "cluster_id": "SUP-1",
            "status": "acknowledged",
            "assignee": owner.user.email,
        },
        owner,
    )
    world.issue.refresh_from_db()
    assert world.issue.status == FeedIssueStatus.ACKNOWLEDGED
    assert world.issue.assignee_id == owner.user.id

    call("update_error_cluster", {"cluster_id": "SUP-1", "assignee": None}, owner)
    world.issue.refresh_from_db()
    assert world.issue.assignee_id is None
    assert world.issue.status == FeedIssueStatus.ACKNOWLEDGED


def test_start_error_cluster_analysis_is_paid_for_once(call, world, owner, outside):
    arguments = WRITES["start_error_cluster_analysis"](world)
    first = call("start_error_cluster_analysis", arguments, owner)
    again = call("start_error_cluster_analysis", arguments, owner)

    assert first["status"] == again["status"] == "running"
    outside.analysis.delay.assert_called_once_with(
        str(world.trace.id), False, project_id=str(world.project.id)
    )
    # The tool that reads the result, which the description names.
    result = call(
        "get_trace_error_analysis", {"trace_id": arguments["trace_id"]}, owner
    )
    assert result["analysis_exists"] is False


def test_start_error_cluster_analysis_does_not_pay_for_a_known_answer(
    call, world, owner, outside
):
    TraceErrorAnalysis.objects.create(trace=world.trace, project=world.project)
    answer = call(
        "start_error_cluster_analysis",
        WRITES["start_error_cluster_analysis"](world),
        owner,
    )
    assert answer["status"] == "done"
    outside.analysis.delay.assert_not_called()


def test_delete_dataset_rows_keeps_the_others(call, world, owner):
    call("delete_dataset_rows", WRITES["delete_dataset_rows"](world), owner)

    left = Row.no_workspace_objects.filter(dataset=world.dataset)
    assert [row.id for row in left] == [world.rows[1].id]


def test_delete_dataset_rows_is_all_or_nothing(call, world, owner):
    with pytest.raises(APIExecutionError, match="not found"):
        call(
            "delete_dataset_rows",
            {
                "dataset_id": str(world.dataset.id),
                "row_ids": [str(world.rows[0].id), str(uuid.uuid4())],
            },
            owner,
        )
    assert Row.no_workspace_objects.filter(dataset=world.dataset).count() == 2


@pytest.mark.parametrize("nothing", [[], None])
def test_delete_dataset_rows_without_ids_deletes_nothing(call, world, owner, nothing):
    with pytest.raises(APIExecutionError, match="Row IDs are required"):
        call(
            "delete_dataset_rows",
            {"dataset_id": str(world.dataset.id), "row_ids": nothing},
            owner,
        )
    assert Row.no_workspace_objects.filter(dataset=world.dataset).count() == 2


def test_delete_dataset_rows_cannot_empty_a_dataset_by_a_flag(tools):
    schema = tools.get("delete_dataset_rows").input_schema
    assert set(schema["properties"]) == {"dataset_id", "row_ids"}
    assert "row_ids" in schema["required"]


def test_delete_dataset_column(call, world, owner):
    call("delete_dataset_column", WRITES["delete_dataset_column"](world), owner)

    assert not Column.no_workspace_objects.filter(id=world.score.id).exists()
    assert Column.no_workspace_objects.filter(id=world.question.id).exists()
    assert Row.no_workspace_objects.filter(dataset=world.dataset).count() == 2


def test_change_dataset_column_type_checks_first_and_then_converts(call, world, owner):
    arguments = WRITES["change_dataset_column_type"](world)
    before = state()
    with pytest.raises(APIExecutionError, match="1 invalid") as preview:
        call(
            "change_dataset_column_type",
            {key: arguments[key] for key in arguments if key != "preview"},
            owner,
        )
    assert preview.value.data["result"]["invalid_values"] == ["n/a"]
    assert state() == before

    call("change_dataset_column_type", arguments, owner)
    world.score.refresh_from_db()
    assert world.score.data_type == "integer"
    cells = Cell.no_workspace_objects.filter(column=world.score).order_by("row__order")
    # A value that does not fit is kept and marked, as the description says.
    assert [(cell.value, cell.status) for cell in cells] == [
        ("1", "pass"),
        ("n/a", "error"),
    ]


def test_change_dataset_column_type_counts_an_empty_cell_as_a_misfit(
    call, world, owner
):
    Cell.no_workspace_objects.filter(column=world.score, value="n/a").update(value="")
    arguments = WRITES["change_dataset_column_type"](world)
    with pytest.raises(APIExecutionError, match="1 invalid"):
        call("change_dataset_column_type", {**arguments, "preview": True}, owner)

    call("change_dataset_column_type", arguments, owner)
    cells = Cell.no_workspace_objects.filter(column=world.score).order_by("row__order")
    assert [(cell.value, cell.status) for cell in cells] == [
        ("1", "pass"),
        ("", "error"),
    ]


def scores(world):
    """One good, two failed and one skipped result of the online evaluation."""
    config = CustomEvalConfig.no_workspace_objects.get(project=world.project)
    failed = {
        "status": EvalEntryStatus.ERRORED,
        "error": True,
        "error_message": "Error during evaluation: model not found",
    }
    for result in (
        {"status": EvalEntryStatus.COMPLETED, "output_bool": True},
        failed,
        failed,
        {"status": EvalEntryStatus.SKIPPED, "skipped_reason": "no output"},
    ):
        span = ObservationSpan.objects.create(
            id=uuid.uuid4().hex[:16],
            project=world.project,
            trace=world.trace,
            name="chat",
            observation_type="llm",
        )
        EvalLogger.objects.create(
            trace=world.trace,
            observation_span=span,
            custom_eval_config=config,
            eval_task_id=str(world.task.id),
            **result,
        )
    return EvalLogger.objects.filter(eval_task_id=str(world.task.id), deleted=False)


def test_delete_eval_template_takes_it_off_everything(call, world, owner):
    results = scores(world)
    assert results.count() == 4
    call("delete_eval_template", WRITES["delete_eval_template"](world), owner)

    assert not results.exists()
    assert not EvalTemplate.no_workspace_objects.filter(id=world.template.id).exists()
    assert not UserEvalMetric.no_workspace_objects.filter(id=world.metric.id).exists()
    assert not CustomEvalConfig.no_workspace_objects.filter(
        eval_template=world.template
    ).exists()


def test_delete_prompt_template_takes_its_versions(call, world, owner):
    call("delete_prompt_template", WRITES["delete_prompt_template"](world), owner)

    assert not PromptTemplate.no_workspace_objects.filter(id=world.prompt.id).exists()
    assert not PromptVersion.no_workspace_objects.filter(
        original_template=world.prompt
    ).exists()


def test_delete_eval_task_wants_a_paused_task(call, world, owner):
    arguments = WRITES["delete_eval_task"](world)
    tasks = EvalTask.no_workspace_objects.filter(id=world.task.id)
    tasks.update(status=EvalTaskStatus.RUNNING)
    with pytest.raises(APIExecutionError, match="Pause them first"):
        call("delete_eval_task", arguments, owner)
    assert tasks.exists()

    results = scores(world)
    assert results.count() == 4
    tasks.update(status=EvalTaskStatus.PAUSED)
    call("delete_eval_task", arguments, owner)
    assert not tasks.exists()
    assert not results.exists()


def test_list_eval_task_errors_counts_what_happened(call, world, owner):
    answer = call("list_eval_task_errors", READS["list_eval_task_errors"](world), owner)
    assert answer["status"] == "paused"
    assert (answer["total_count"], answer["error_groups"]) == (0, [])

    scores(world)
    answer = call("list_eval_task_errors", READS["list_eval_task_errors"](world), owner)
    counts = ("total_count", "success_count", "errors_count", "skipped_count")
    assert [answer[name] for name in counts] == [4, 1, 2, 1]
    (group,) = answer["error_groups"]
    assert group["count"] == 2
    assert "model not found" in group["sample"]


def test_list_annotation_labels(call, world, owner):
    labels = call("list_annotation_labels", {"search": "correct"}, owner)["results"]
    assert [label["id"] for label in labels] == [str(world.label.id)]


def test_a_new_annotation_queue_can_be_filled(call, world, owner):
    queue = call(
        "create_annotation_queue", WRITES["create_annotation_queue"](world), owner
    )
    assert queue["status"] == "draft"
    assert [label["name"] for label in queue["labels"]] == ["Correct?"]

    arguments = {
        **WRITES["add_annotation_queue_items"](world),
        "queue_id": str(queue["id"]),
    }
    added = call("add_annotation_queue_items", arguments, owner)
    again = call("add_annotation_queue_items", arguments, owner)
    assert (added["added"], again["duplicates"]) == (1, 1)
    assert QueueItem.no_workspace_objects.filter(queue_id=queue["id"]).count() == 1


def test_add_annotation_queue_items_takes_a_filter(call, world, owner):
    day = "%Y-%m-%dT00:00:00Z"
    queue = call(
        "create_annotation_queue", WRITES["create_annotation_queue"](world), owner
    )
    added = call(
        "add_annotation_queue_items",
        {
            "queue_id": str(queue["id"]),
            "selection": {
                "mode": "filter",
                "source_type": "observation_span",
                "project_id": str(world.project.id),
                "filter": [
                    {
                        "column_id": "created_at",
                        "filter_config": {
                            "filter_type": "datetime",
                            "filter_op": "between",
                            "filter_value": [
                                (timezone.now() - timedelta(days=2)).strftime(day),
                                (timezone.now() + timedelta(days=2)).strftime(day),
                            ],
                        },
                    }
                ],
            },
        },
        owner,
    )
    assert (added["added"], added["has_more"]) == (1, False)
