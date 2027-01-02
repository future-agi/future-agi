"""Two-org scoping for default-queue auto-attach, helpers, and score backfill."""

from __future__ import annotations

import uuid
from io import StringIO
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    QueueItemSourceType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from model_hub.utils.annotation_queue_helpers import (
    resolve_default_queue_for_source,
    resolve_default_queue_item_for_source,
)
from model_hub.views.scores import _auto_create_queue_items_for_default_queues
from simulate.models.agent_definition import AgentDefinition, AgentTypeChoices
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulateTestExecution
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observability_provider import ProviderChoices
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

pytestmark = pytest.mark.django_db


def _suffix() -> str:
    return uuid.uuid4().hex[:8]


def _create_other_org(user, name: str):
    clear_workspace_context()
    org = Organization.objects.create(name=f"{name} {_suffix()}")
    ws = Workspace.no_workspace_objects.create(
        organization=org,
        name=f"{name} WS {_suffix()}",
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return org, ws


def _create_agent(*, organization, workspace):
    clear_workspace_context()
    return AgentDefinition.no_workspace_objects.create(
        agent_name=f"Queue Scope Agent {_suffix()}",
        agent_type=AgentTypeChoices.VOICE,
        inbound=True,
        description="Synthetic agent for queue scope tests",
        provider=ProviderChoices.VAPI.value,
        organization=organization,
        workspace=workspace,
    )


def _create_call(*, run_test_org, run_test_ws, agent_definition):
    clear_workspace_context()
    run_test = RunTest.no_workspace_objects.create(
        name=f"Queue Scope Run {_suffix()}",
        agent_definition=agent_definition,
        organization=run_test_org,
        workspace=run_test_ws,
    )
    test_exec = SimulateTestExecution.no_workspace_objects.create(
        run_test=run_test,
        agent_definition=agent_definition,
        status=SimulateTestExecution.ExecutionStatus.COMPLETED,
        total_calls=1,
        completed_calls=1,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"Queue Scope Scenario {_suffix()}",
        source="Synthetic scenario",
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent_definition,
        organization=run_test_org,
        workspace=run_test_ws,
    )
    return CallExecution.no_workspace_objects.create(
        test_execution=test_exec,
        scenario=scenario,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=10,
    )


def _create_label(*, organization, workspace, project=None):
    clear_workspace_context()
    return AnnotationsLabels.no_workspace_objects.create(
        name=f"Scope Label {_suffix()}",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )


def _create_default_queue(
    *,
    organization,
    workspace,
    user,
    label,
    agent_definition=None,
    project=None,
):
    clear_workspace_context()
    queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Default Queue {_suffix()}",
        is_default=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        project=project,
        created_by=user,
    )
    AnnotationQueueLabel.no_workspace_objects.create(queue=queue, label=label)
    return queue


def _create_project(*, organization, workspace):
    clear_workspace_context()
    return Project.no_workspace_objects.create(
        name=f"Queue Scope Project {_suffix()}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def test_auto_create_default_queue_items_scopes_by_org_and_workspace(
    organization, workspace, user
):
    org_b, ws_b = _create_other_org(user, "Default Queue Org B")
    sibling_ws = Workspace.no_workspace_objects.create(
        organization=organization,
        name=f"Default Queue Sibling {_suffix()}",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    label_a = _create_label(organization=organization, workspace=workspace)

    # 1. Default queue in another organization pointing at Org A's agent is skipped.
    agent_cross_org = _create_agent(organization=organization, workspace=workspace)
    queue_other_org = _create_default_queue(
        organization=org_b,
        workspace=ws_b,
        user=user,
        label=label_a,
        agent_definition=agent_cross_org,
    )
    call_a = _create_call(
        run_test_org=organization,
        run_test_ws=workspace,
        agent_definition=agent_cross_org,
    )
    clear_workspace_context()
    _auto_create_queue_items_for_default_queues(
        "call_execution",
        call_a,
        [label_a.id],
        organization=organization,
    )
    assert not QueueItem.no_workspace_objects.filter(queue=queue_other_org).exists()

    # 2. Default queue in a sibling workspace of Org A is skipped.
    agent_sibling = _create_agent(organization=organization, workspace=workspace)
    queue_sibling = _create_default_queue(
        organization=organization,
        workspace=sibling_ws,
        user=user,
        label=label_a,
        agent_definition=agent_sibling,
    )
    call_default_ws = _create_call(
        run_test_org=organization,
        run_test_ws=workspace,
        agent_definition=agent_sibling,
    )
    clear_workspace_context()
    _auto_create_queue_items_for_default_queues(
        "call_execution",
        call_default_ws,
        [label_a.id],
        organization=organization,
    )
    assert not QueueItem.no_workspace_objects.filter(queue=queue_sibling).exists()

    # 3. Call owned by Org B under Org A's agent never enters Org A's queue.
    agent_shared = _create_agent(organization=organization, workspace=workspace)
    queue_org_a = _create_default_queue(
        organization=organization,
        workspace=workspace,
        user=user,
        label=label_a,
        agent_definition=agent_shared,
    )
    call_from_org_b = _create_call(
        run_test_org=org_b,
        run_test_ws=ws_b,
        agent_definition=agent_shared,
    )
    clear_workspace_context()
    _auto_create_queue_items_for_default_queues(
        "call_execution",
        call_from_org_b,
        [label_a.id],
        organization=organization,
    )
    assert not QueueItem.no_workspace_objects.filter(queue=queue_org_a).exists()

    # 4. Omitting organization is a no-op; passing Org A attaches to Org A's queue.
    call_own = _create_call(
        run_test_org=organization,
        run_test_ws=workspace,
        agent_definition=agent_shared,
    )
    clear_workspace_context()
    _auto_create_queue_items_for_default_queues(
        "call_execution",
        call_own,
        [label_a.id],
        organization=None,
    )
    assert not QueueItem.no_workspace_objects.filter(queue=queue_org_a).exists()

    _auto_create_queue_items_for_default_queues(
        "call_execution",
        call_own,
        [label_a.id],
        organization=organization,
    )
    item = QueueItem.no_workspace_objects.get(
        queue=queue_org_a,
        call_execution_id=call_own.pk,
    )
    assert item.organization_id == organization.id
    assert item.workspace_id == workspace.id


def test_auto_create_default_queue_items_supports_ch_duck_typed_span(
    organization, workspace, user
):
    org_b, _ = _create_other_org(user, "CH Span Org B")
    project_a = _create_project(organization=organization, workspace=workspace)
    label_a = _create_label(
        organization=organization,
        workspace=workspace,
        project=project_a,
    )
    queue_a = _create_default_queue(
        organization=organization,
        workspace=workspace,
        user=user,
        label=label_a,
        project=project_a,
    )

    span_id = f"ch_span_{_suffix()}"
    ch_span = SimpleNamespace(pk=span_id, id=span_id, project_id=project_a.id)

    clear_workspace_context()
    _auto_create_queue_items_for_default_queues(
        "observation_span",
        ch_span,
        [label_a.id],
        organization=org_b,
    )
    assert not QueueItem.no_workspace_objects.filter(queue=queue_a).exists()

    _auto_create_queue_items_for_default_queues(
        "observation_span",
        ch_span,
        [label_a.id],
        organization=organization,
    )
    item = QueueItem.no_workspace_objects.get(
        queue=queue_a,
        observation_span_id=span_id,
    )
    assert item.organization_id == organization.id


def test_resolve_default_queue_item_verifies_source_organization(
    organization, workspace, user
):
    org_b, ws_b = _create_other_org(user, "Helper Scope Org B")
    agent_a = _create_agent(organization=organization, workspace=workspace)

    # CallExecution owned by Org B (even referencing Org A's agent).
    call_b = _create_call(
        run_test_org=org_b,
        run_test_ws=ws_b,
        agent_definition=agent_a,
    )
    clear_workspace_context()
    call_item_b = resolve_default_queue_item_for_source(
        "call_execution",
        call_b,
        organization,
        user,
    )
    assert call_item_b is None
    agent_queues = AnnotationQueue.no_workspace_objects.filter(
        organization=organization,
        agent_definition=agent_a,
    )
    assert not agent_queues.exists()

    # ObservationSpan belonging to Org B's project.
    project_b = _create_project(organization=org_b, workspace=ws_b)
    trace_b = Trace.no_workspace_objects.create(
        project=project_b,
        name=f"Org B Trace {_suffix()}",
    )
    span_b = ObservationSpan.no_workspace_objects.create(
        id=f"span_b_{_suffix()}",
        project=project_b,
        trace=trace_b,
        name="Org B Span",
        observation_type="llm",
    )
    span_item_b = resolve_default_queue_item_for_source(
        "observation_span",
        span_b,
        organization,
        user,
    )
    assert span_item_b is None
    project_queues = AnnotationQueue.no_workspace_objects.filter(
        organization=organization,
        project=project_b,
    )
    assert not project_queues.exists()

    # Dataset Row belonging to Org B's dataset.
    dataset_b = Dataset.no_workspace_objects.create(
        name=f"Org B Dataset {_suffix()}",
        organization=org_b,
        workspace=ws_b,
        user=user,
        column_order=[],
        column_config={},
    )
    row_b = Row.no_workspace_objects.create(dataset=dataset_b, order=0)
    row_item_b = resolve_default_queue_item_for_source(
        "dataset_row",
        row_b,
        organization,
        user,
    )
    assert row_item_b is None
    dataset_queues = AnnotationQueue.no_workspace_objects.filter(
        organization=organization,
        dataset=dataset_b,
    )
    assert not dataset_queues.exists()

    # Valid own-org CallExecution still resolves cleanly.
    call_a = _create_call(
        run_test_org=organization,
        run_test_ws=workspace,
        agent_definition=agent_a,
    )
    item = resolve_default_queue_item_for_source(
        "call_execution",
        call_a,
        organization,
        user,
    )
    assert item is not None
    assert item.organization_id == organization.id
    assert item.queue.organization_id == organization.id


def test_backfill_orphan_scores_skips_and_counts_org_mismatch(
    organization, workspace, user
):
    org_b, ws_b = _create_other_org(user, "Backfill Org B")
    project_a = _create_project(organization=organization, workspace=workspace)
    project_b = _create_project(organization=org_b, workspace=ws_b)
    trace_a = Trace.no_workspace_objects.create(
        project=project_a,
        name=f"Backfill Trace A {_suffix()}",
    )
    trace_b = Trace.no_workspace_objects.create(
        project=project_b,
        name=f"Backfill Trace B {_suffix()}",
    )
    label_a = _create_label(
        organization=organization,
        workspace=workspace,
        project=project_a,
    )
    label_b = _create_label(organization=org_b, workspace=ws_b, project=project_b)

    mismatched_score = Score.no_workspace_objects.create(
        trace=trace_b,
        label=label_a,
        annotator=user,
        source_type=QueueItemSourceType.TRACE.value,
        value={"rating": 5},
        organization=organization,
        workspace=workspace,
        queue_item=None,
    )
    mismatched_same_source = Score.no_workspace_objects.create(
        trace=trace_a,
        label=label_b,
        annotator=user,
        source_type=QueueItemSourceType.TRACE.value,
        value={"rating": 2},
        organization=org_b,
        workspace=ws_b,
        queue_item=None,
    )
    valid_score = Score.no_workspace_objects.create(
        trace=trace_a,
        label=label_a,
        annotator=user,
        source_type=QueueItemSourceType.TRACE.value,
        value={"rating": 4},
        organization=organization,
        workspace=workspace,
        queue_item=None,
    )

    out = StringIO()
    clear_workspace_context()
    call_command("backfill_orphan_score_queue_items", stdout=out)

    mismatched_score.refresh_from_db()
    mismatched_same_source.refresh_from_db()
    valid_score.refresh_from_db()

    assert mismatched_score.queue_item_id is None
    assert mismatched_same_source.queue_item_id is None
    assert valid_score.queue_item_id is not None
    assert valid_score.queue_item.organization_id == organization.id
    cross_org_queues = AnnotationQueue.no_workspace_objects.filter(
        organization=organization,
        project=project_b,
    )
    assert not cross_org_queues.exists()

    summary = out.getvalue()
    assert "Attached to default queue item:  1" in summary
    assert "Skipped (org mismatch):          2" in summary
    assert str(mismatched_score.id) in summary
    assert str(mismatched_same_source.id) in summary


def test_resolve_default_queue_uses_scope_workspace_over_source_workspace(
    organization, user
):
    clear_workspace_context()
    ws_w1 = Workspace.no_workspace_objects.create(
        organization=organization,
        name=f"Run Test WS {_suffix()}",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_w2 = Workspace.no_workspace_objects.create(
        organization=organization,
        name=f"Agent Scope WS {_suffix()}",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    agent = _create_agent(organization=organization, workspace=ws_w2)
    call = _create_call(
        run_test_org=organization,
        run_test_ws=ws_w1,
        agent_definition=agent,
    )

    clear_workspace_context()
    queue = resolve_default_queue_for_source(
        "call_execution",
        call,
        organization,
        user,
    )
    assert queue is not None
    assert queue.organization_id == organization.id
    assert queue.workspace_id == ws_w2.id


def test_backfill_orphan_scores_continues_after_conflicting_default_queue(
    organization, workspace, user
):
    org_b, ws_b = _create_other_org(user, "Conflict Queue Org B")
    agent_a = _create_agent(organization=organization, workspace=workspace)
    label_a = _create_label(organization=organization, workspace=workspace)
    conflicting_queue = _create_default_queue(
        organization=org_b,
        workspace=ws_b,
        user=user,
        label=label_a,
        agent_definition=agent_a,
    )
    call_a = _create_call(
        run_test_org=organization,
        run_test_ws=workspace,
        agent_definition=agent_a,
    )
    conflict_score = Score.no_workspace_objects.create(
        call_execution=call_a,
        label=label_a,
        annotator=user,
        source_type=QueueItemSourceType.CALL_EXECUTION.value,
        value={"rating": 3},
        organization=organization,
        workspace=workspace,
        queue_item=None,
    )

    project_a = _create_project(organization=organization, workspace=workspace)
    trace_a = Trace.no_workspace_objects.create(
        project=project_a,
        name=f"Valid Trace {_suffix()}",
    )
    project_label = _create_label(
        organization=organization,
        workspace=workspace,
        project=project_a,
    )
    valid_score = Score.no_workspace_objects.create(
        trace=trace_a,
        label=project_label,
        annotator=user,
        source_type=QueueItemSourceType.TRACE.value,
        value={"rating": 5},
        organization=organization,
        workspace=workspace,
        queue_item=None,
    )

    out = StringIO()
    clear_workspace_context()
    call_command("backfill_orphan_score_queue_items", stdout=out)

    conflict_score.refresh_from_db()
    valid_score.refresh_from_db()

    assert conflict_score.queue_item_id is None
    assert valid_score.queue_item_id is not None
    assert valid_score.queue_item.organization_id == organization.id

    summary = out.getvalue()
    assert "Attached to default queue item:  1" in summary
    assert "Skipped (conflict):              1" in summary
    assert str(conflicting_queue.id) in summary


def test_backfill_orphan_scores_skips_workspace_mismatch_without_granting_role(
    organization, user
):
    clear_workspace_context()
    ws_w1 = Workspace.no_workspace_objects.create(
        organization=organization,
        name=f"Backfill Sibling W1 {_suffix()}",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_w2 = Workspace.no_workspace_objects.create(
        organization=organization,
        name=f"Backfill Sibling W2 {_suffix()}",
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_annotator = get_user_model().objects.create_user(
        email=f"annotator-{_suffix()}@futureagi.com",
        password="testpassword123",
        name="Sibling Annotator",
        organization=organization,
    )
    project_w2 = _create_project(organization=organization, workspace=ws_w2)
    label_w2 = _create_label(
        organization=organization,
        workspace=ws_w2,
        project=project_w2,
    )
    queue_w2 = _create_default_queue(
        organization=organization,
        workspace=ws_w2,
        user=user,
        label=label_w2,
        project=project_w2,
    )
    trace_w2 = Trace.no_workspace_objects.create(
        project=project_w2,
        name=f"Sibling W2 Trace {_suffix()}",
    )
    score_w1 = Score.no_workspace_objects.create(
        trace=trace_w2,
        label=label_w2,
        annotator=other_annotator,
        source_type=QueueItemSourceType.TRACE.value,
        value={"rating": 4},
        organization=organization,
        workspace=ws_w1,
        queue_item=None,
    )

    out = StringIO()
    clear_workspace_context()
    call_command("backfill_orphan_score_queue_items", stdout=out)

    score_w1.refresh_from_db()
    assert score_w1.queue_item_id is None
    assert not AnnotationQueueAnnotator.objects.filter(
        queue=queue_w2,
        user=other_annotator,
    ).exists()

    summary = out.getvalue()
    assert "Skipped (workspace mismatch):    1" in summary
    assert str(score_w1.id) in summary
