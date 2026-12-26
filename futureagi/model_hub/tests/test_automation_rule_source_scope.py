"""Organization scoping of call_execution automation rules.

A call execution has no organization column of its own; it belongs to an
organization through its test execution (``run_test.organization`` or
``agent_definition.organization``). These tests seed two organizations and
check that a rule on a queue with no agent_definition only selects call
executions owned by the rule's organization and the queue's workspace, and
that a queue item renders its call execution only for that organization.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AutomationRuleTriggerFrequency,
)
from model_hub.tasks.annotation_automation import run_due_automation_rules
from model_hub.utils.annotation_queue_helpers import (
    evaluate_rule,
    resolve_source_content,
    resolve_source_preview,
)
from simulate.models.agent_definition import AgentDefinition, AgentTypeChoices
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimulateTestExecution
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observability_provider import ProviderChoices

pytestmark = pytest.mark.django_db


def _suffix():
    return uuid.uuid4().hex[:8]


def _create_other_org(user, name):
    org = Organization.objects.create(name=f"{name} {_suffix()}")
    workspace = Workspace.objects.create(
        organization=org,
        name=f"{name} workspace {_suffix()}",
        created_by=user,
    )
    return org, workspace


def _create_agent_definition(*, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name=f"scope agent {_suffix()}",
        agent_type=AgentTypeChoices.VOICE,
        inbound=True,
        description="Synthetic agent for automation rule scope tests",
        provider=ProviderChoices.VAPI.value,
        organization=organization,
        workspace=workspace,
    )


def _create_call_execution(
    *,
    run_test_organization,
    run_test_workspace,
    agent_definition,
):
    """One call execution whose test execution links to the given owners.

    ``run_test`` and its organization are required by the schema;
    ``agent_definition`` may be None.
    """
    run_test = RunTest.objects.create(
        name=f"scope run {_suffix()}",
        agent_definition=agent_definition,
        organization=run_test_organization,
        workspace=run_test_workspace,
    )
    test_execution = SimulateTestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent_definition,
        status=SimulateTestExecution.ExecutionStatus.COMPLETED,
        total_calls=1,
        completed_calls=1,
    )
    scenario = Scenarios.objects.create(
        name=f"scope scenario {_suffix()}",
        source="Synthetic scenario for automation rule scope tests.",
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        agent_definition=agent_definition,
        organization=run_test_organization,
        workspace=run_test_workspace,
    )
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=10,
    )


def _create_unbound_queue(*, organization, workspace, user):
    # No project, dataset or agent_definition: the rule's organization is the
    # only scope applied to call executions.
    return AnnotationQueue.objects.create(
        name=f"scope queue {_suffix()}",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )


def _created_at_window():
    now = timezone.now()
    return [
        (now - timedelta(hours=1)).isoformat(),
        (now + timedelta(hours=1)).isoformat(),
    ]


def _create_call_execution_rule(queue):
    # Legacy "rules" conditions only. A "filter"/"filters"/"scope" key would
    # route call_execution rules to the filter-mode resolver instead.
    return AutomationRule.objects.create(
        name=f"scope rule {_suffix()}",
        queue=queue,
        source_type="call_execution",
        conditions={
            "rules": [
                {
                    "field": "created_at",
                    "op": "between",
                    "value": _created_at_window(),
                }
            ]
        },
        enabled=True,
        organization=queue.organization,
        created_by=queue.created_by,
    )


def _queued_call_execution_ids(queue):
    # Read without the workspace-context manager so a wrongly created row
    # cannot be hidden by the active test workspace.
    rows = QueueItem.no_workspace_objects.filter(queue=queue)
    return {
        str(call_id) for call_id in rows.values_list("call_execution_id", flat=True)
    }


@pytest.fixture
def two_org_calls(organization, workspace, user):
    agent_a = _create_agent_definition(organization=organization, workspace=workspace)
    call_a = _create_call_execution(
        run_test_organization=organization,
        run_test_workspace=workspace,
        agent_definition=agent_a,
    )

    org_b, workspace_b = _create_other_org(user, "Second Organization")
    agent_b = _create_agent_definition(organization=org_b, workspace=workspace_b)
    call_b = _create_call_execution(
        run_test_organization=org_b,
        run_test_workspace=workspace_b,
        agent_definition=agent_b,
    )

    queue = _create_unbound_queue(
        organization=organization, workspace=workspace, user=user
    )
    assert queue.agent_definition_id is None
    return {
        "queue": queue,
        "call_a": call_a,
        "call_b": call_b,
    }


def test_call_execution_rule_adds_only_own_organization_rows(two_org_calls):
    seed = two_org_calls
    rule = _create_call_execution_rule(seed["queue"])

    result = evaluate_rule(rule, user=rule.created_by)

    assert "error" not in result, result
    assert result["matched"] == 1
    assert result["added"] == 1
    queued = _queued_call_execution_ids(seed["queue"])
    assert str(seed["call_a"].id) in queued
    assert str(seed["call_b"].id) not in queued
    assert queued == {str(seed["call_a"].id)}


def test_call_execution_rule_preview_counts_only_own_organization_rows(
    two_org_calls,
):
    seed = two_org_calls
    rule = _create_call_execution_rule(seed["queue"])

    result = evaluate_rule(rule, dry_run=True, user=rule.created_by)

    assert "error" not in result, result
    assert result["matched"] == 1
    assert result["added"] == 0
    assert "truncated" not in result
    assert _queued_call_execution_ids(seed["queue"]) == set()


def test_call_execution_rule_skips_row_whose_run_test_is_elsewhere(
    organization, workspace, user
):
    # A call execution belongs to its run test's organization. Using this
    # organization's agent definition under another organization's run test
    # does not bring the row into this organization's rules.
    org_c, workspace_c = _create_other_org(user, "Third Organization")
    agent_a = _create_agent_definition(organization=organization, workspace=workspace)
    _create_call_execution(
        run_test_organization=org_c,
        run_test_workspace=workspace_c,
        agent_definition=agent_a,
    )
    queue = _create_unbound_queue(
        organization=organization, workspace=workspace, user=user
    )
    rule = _create_call_execution_rule(queue)

    result = evaluate_rule(rule, user=rule.created_by)

    assert "error" not in result, result
    assert result["matched"] == 0
    assert result["added"] == 0
    assert _queued_call_execution_ids(queue) == set()


def test_call_execution_rule_matches_row_without_agent_definition(
    organization, workspace, user
):
    call = _create_call_execution(
        run_test_organization=organization,
        run_test_workspace=workspace,
        agent_definition=None,
    )
    queue = _create_unbound_queue(
        organization=organization, workspace=workspace, user=user
    )
    rule = _create_call_execution_rule(queue)

    result = evaluate_rule(rule, user=rule.created_by)

    assert "error" not in result, result
    assert result["matched"] == 1
    assert result["added"] == 1
    assert _queued_call_execution_ids(queue) == {str(call.id)}


def _create_workspace(*, organization, user, name):
    return Workspace.objects.create(
        organization=organization,
        name=f"{name} {_suffix()}",
        created_by=user,
    )


def _create_call_in_workspace(*, organization, workspace):
    agent = _create_agent_definition(organization=organization, workspace=workspace)
    return _create_call_execution(
        run_test_organization=organization,
        run_test_workspace=workspace,
        agent_definition=agent,
    )


def test_call_execution_rule_skips_row_in_another_workspace(
    organization, workspace, user
):
    # Same organization, another workspace: adding this call to a queue in
    # the default workspace one item at a time is refused, so the rule skips
    # it as well.
    assert workspace.is_default
    other_workspace = _create_workspace(
        organization=organization, user=user, name="Other workspace"
    )
    assert not other_workspace.is_default
    own_call = _create_call_in_workspace(organization=organization, workspace=workspace)
    _create_call_in_workspace(organization=organization, workspace=other_workspace)
    queue = _create_unbound_queue(
        organization=organization, workspace=workspace, user=user
    )
    rule = _create_call_execution_rule(queue)

    preview = evaluate_rule(rule, dry_run=True, user=rule.created_by)

    assert "error" not in preview, preview
    assert preview["matched"] == 1

    result = evaluate_rule(rule, user=rule.created_by)

    assert "error" not in result, result
    assert result["matched"] == 1
    assert result["added"] == 1
    assert _queued_call_execution_ids(queue) == {str(own_call.id)}


def test_call_execution_rule_on_non_default_workspace_matches_only_that_workspace(
    organization, workspace, user
):
    queue_workspace = _create_workspace(
        organization=organization, user=user, name="Queue workspace"
    )
    _create_call_in_workspace(organization=organization, workspace=workspace)
    _create_call_in_workspace(organization=organization, workspace=queue_workspace)
    queue = _create_unbound_queue(
        organization=organization, workspace=queue_workspace, user=user
    )
    rule = _create_call_execution_rule(queue)

    result = evaluate_rule(rule, dry_run=True, user=rule.created_by)

    assert "error" not in result, result
    assert result["matched"] == 1


def _create_call_execution_item(queue, call, order):
    return QueueItem.objects.create(
        queue=queue,
        source_type="call_execution",
        call_execution=call,
        organization=queue.organization,
        workspace=queue.workspace,
        order=order,
    )


def test_queue_item_hides_call_execution_of_another_organization(two_org_calls):
    seed = two_org_calls
    own_item = _create_call_execution_item(seed["queue"], seed["call_a"], 0)
    other_item = _create_call_execution_item(seed["queue"], seed["call_b"], 1)
    placeholder = {"type": "call_execution", "deleted": True}

    other = QueueItem.no_workspace_objects.get(pk=other_item.pk)
    assert resolve_source_preview(other) == placeholder
    assert resolve_source_content(other) == placeholder

    own = QueueItem.no_workspace_objects.get(pk=own_item.pk)
    own_preview = resolve_source_preview(own)
    assert own_preview["type"] == "call_execution"
    assert "deleted" not in own_preview
    own_content = resolve_source_content(own)
    assert "deleted" not in own_content
    assert own_content["call_id"] == str(seed["call_a"].id)


def test_call_execution_rule_excludes_soft_deleted_run_test(
    organization, workspace, user
):
    live_call = _create_call_in_workspace(
        organization=organization,
        workspace=workspace,
    )
    deleted_run_call = _create_call_in_workspace(
        organization=organization,
        workspace=workspace,
    )
    run_test_id = deleted_run_call.test_execution.run_test_id
    RunTest.no_workspace_objects.filter(pk=run_test_id).update(deleted=True)

    queue = _create_unbound_queue(
        organization=organization,
        workspace=workspace,
        user=user,
    )
    rule = _create_call_execution_rule(queue)

    preview = evaluate_rule(rule, dry_run=True, user=rule.created_by)
    assert "error" not in preview, preview
    assert preview["matched"] == 1

    result = evaluate_rule(rule, user=rule.created_by)
    assert "error" not in result, result
    assert result["matched"] == 1
    assert result["added"] == 1
    assert _queued_call_execution_ids(queue) == {str(live_call.id)}


def test_scheduled_call_execution_rule_adds_only_own_organization_rows(
    organization, workspace, two_org_calls
):
    seed = two_org_calls
    deleted_run_call = _create_call_in_workspace(
        organization=organization,
        workspace=workspace,
    )
    run_test_id = deleted_run_call.test_execution.run_test_id
    RunTest.no_workspace_objects.filter(pk=run_test_id).update(deleted=True)

    rule = _create_call_execution_rule(seed["queue"])
    rule.trigger_frequency = AutomationRuleTriggerFrequency.HOURLY.value
    rule.last_triggered_at = None
    rule.save(update_fields=["trigger_frequency", "last_triggered_at"])

    clear_workspace_context()
    summary = run_due_automation_rules()

    assert summary["errors"] == 0
    assert summary["evaluated"] >= 1
    assert _queued_call_execution_ids(seed["queue"]) == {str(seed["call_a"].id)}


def test_filter_mode_call_execution_rule_keeps_only_own_organization_rows(
    organization, workspace, user
):
    agent_a = _create_agent_definition(organization=organization, workspace=workspace)
    call_a = _create_call_execution(
        run_test_organization=organization,
        run_test_workspace=workspace,
        agent_definition=agent_a,
    )
    deleted_run_call = _create_call_execution(
        run_test_organization=organization,
        run_test_workspace=workspace,
        agent_definition=agent_a,
    )
    run_test_id = deleted_run_call.test_execution.run_test_id
    RunTest.no_workspace_objects.filter(pk=run_test_id).update(deleted=True)

    org_b, workspace_b = _create_other_org(user, "Filter Mode Org B")
    agent_b = _create_agent_definition(organization=org_b, workspace=workspace_b)
    _create_call_execution(
        run_test_organization=org_b,
        run_test_workspace=workspace_b,
        agent_definition=agent_b,
    )
    _create_call_execution(
        run_test_organization=org_b,
        run_test_workspace=workspace_b,
        agent_definition=agent_a,
    )

    queue_own = _create_unbound_queue(
        organization=organization,
        workspace=workspace,
        user=user,
    )
    rule_own = AutomationRule.objects.create(
        name=f"filter own rule {_suffix()}",
        queue=queue_own,
        source_type="call_execution",
        conditions={
            "filter": [],
            "scope": {"project_id": str(agent_a.id)},
        },
        enabled=True,
        organization=organization,
        created_by=user,
    )

    result_own = evaluate_rule(rule_own, user=user)
    assert "error" not in result_own, result_own
    assert result_own["matched"] == 1
    assert result_own["added"] == 1
    assert _queued_call_execution_ids(queue_own) == {str(call_a.id)}

    queue_other_agent = _create_unbound_queue(
        organization=organization,
        workspace=workspace,
        user=user,
    )
    rule_other_agent = AutomationRule.objects.create(
        name=f"filter other agent rule {_suffix()}",
        queue=queue_other_agent,
        source_type="call_execution",
        conditions={
            "filter": [],
            "scope": {"project_id": str(agent_b.id)},
        },
        enabled=True,
        organization=organization,
        created_by=user,
    )

    result_other = evaluate_rule(rule_other_agent, user=user)
    assert "error" not in result_other, result_other
    assert result_other["matched"] == 0
    assert result_other["added"] == 0
    assert _queued_call_execution_ids(queue_other_agent) == set()
