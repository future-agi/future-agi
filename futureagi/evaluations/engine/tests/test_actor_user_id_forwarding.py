"""Tests for explicit actor_user_id forwarding into AgentEvaluator instances."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from evaluations.engine.instance import create_eval_instance
from evaluations.engine.runner import EvalRequest, run_eval
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils.evals import (
    build_eval_instance,
    process_eval_for_single_row,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _fake_agent_template(
    owner_id: str | None = None,
    *,
    organization=None,
    workspace=None,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner="user" if organization is not None else "system",
        name="agent-eval-template",
        eval_type="agent",
        criteria="Check accuracy",
        user_id=owner_id or str(uuid.uuid4()),
        organization=organization,
        organization_id=organization.id if organization is not None else None,
        workspace=workspace,
        workspace_id=workspace.id if workspace is not None else None,
        choices=None,
        choice_scores=None,
        pass_threshold=0.5,
        multi_choice=False,
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Check accuracy",
            "output": "Pass/Fail",
            "required_keys": ["conversation"],
        },
    )


def _fake_non_agent_template():
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner="system",
        name="heuristic-eval-template",
        eval_type="heuristic",
        criteria="Check substring",
        user_id=str(uuid.uuid4()),
        organization=None,
        organization_id=None,
        workspace=None,
        workspace_id=None,
        choices=None,
        choice_scores=None,
        pass_threshold=0.5,
        multi_choice=False,
        config={
            "eval_type_id": "Contains",
            "keyword": "ok",
        },
    )


class _DummyEvaluator:
    def __init__(self, **config):
        self.config = dict(config)


@pytest.mark.unit
def test_create_eval_instance_strips_untrusted_user_id_and_forwards_actor():
    template_owner_id = str(uuid.uuid4())
    forged_user_id = str(uuid.uuid4())
    actor_id = uuid.uuid4()
    template = _fake_agent_template(owner_id=template_owner_id)

    instance, _ = create_eval_instance(
        eval_template=template,
        config={"user_id": forged_user_id, "rule_prompt": "Check"},
        eval_class=_DummyEvaluator,
        runtime_config={"user_id": forged_user_id},
        model="gpt-4o",
        actor_user_id=actor_id,
    )

    assert instance.config["user_id"] == str(actor_id)
    assert instance.config["user_id"] != forged_user_id
    assert instance.config["user_id"] != template_owner_id


@pytest.mark.unit
def test_create_eval_instance_does_not_forward_actor_to_non_agent_evaluator():
    forged_user_id = str(uuid.uuid4())
    actor_id = str(uuid.uuid4())
    template = _fake_non_agent_template()

    instance, _ = create_eval_instance(
        eval_template=template,
        config={"user_id": forged_user_id},
        eval_class=_DummyEvaluator,
        runtime_config={"user_id": forged_user_id},
        model="gpt-4o",
        actor_user_id=actor_id,
    )

    assert "user_id" not in instance.config


@pytest.mark.unit
def test_run_eval_forwards_eval_request_actor_user_id():
    actor_id = str(uuid.uuid4())
    template = _fake_agent_template()
    captured = {}

    class _RunDummy:
        def run(self, **kwargs):
            return SimpleNamespace(eval_results=[{"output": "Passed", "reason": "ok"}])

    def _fake_create_eval_instance(*args, **kwargs):
        captured.update(kwargs)
        return _RunDummy(), "criteria"

    with patch(
        "evaluations.engine.runner.create_eval_instance",
        side_effect=_fake_create_eval_instance,
    ):
        request = EvalRequest(
            eval_template=template,
            inputs={"conversation": "hi"},
            model="gpt-4o",
            actor_user_id=actor_id,
        )
        run_eval(request)

    assert captured["actor_user_id"] == actor_id


@pytest.mark.unit
def test_evaluation_runner_forwards_actor_user_id_and_explicit_override():
    runner_actor_id = str(uuid.uuid4())
    override_actor_id = str(uuid.uuid4())
    template = _fake_agent_template()
    captured_calls = []

    def _fake_create_eval_instance(*args, **kwargs):
        captured_calls.append(kwargs)
        return _DummyEvaluator(), "criteria"

    with patch.object(EvaluationRunner, "_initialize_eval_metric"):
        runner = EvaluationRunner(
            user_eval_metric_id=None,
            is_only_eval=True,
            actor_user_id=runner_actor_id,
        )
    runner.eval_template = template

    with patch(
        "evaluations.engine.instance.create_eval_instance",
        side_effect=_fake_create_eval_instance,
    ):
        runner._create_eval_instance(config={}, model="gpt-4o")
        runner._create_eval_instance(
            config={},
            model="gpt-4o",
            actor_user_id=override_actor_id,
        )

    assert captured_calls[0]["actor_user_id"] == runner_actor_id
    assert captured_calls[1]["actor_user_id"] == override_actor_id


@pytest.mark.unit
def test_build_eval_instance_forwards_actor_user_id():
    actor_id = str(uuid.uuid4())
    template = _fake_agent_template()
    captured = {}

    def _fake_create_eval_instance(*args, **kwargs):
        captured.update(kwargs)
        return _DummyEvaluator(), "criteria"

    org = SimpleNamespace(id=uuid.uuid4())
    with (
        patch(
            "evaluations.engine.instance.create_eval_instance",
            side_effect=_fake_create_eval_instance,
        ),
        patch(
            "model_hub.views.utils.evals._prepare_eval_template_for_call",
            return_value=(template, None, False),
        ),
    ):
        build_eval_instance(
            config={},
            template=template,
            org=org,
            model="gpt-4o",
            actor_user_id=actor_id,
        )

    assert captured["actor_user_id"] == actor_id


@pytest.mark.unit
def test_process_eval_for_single_row_forwards_user_id_as_actor():
    actor_id = uuid.uuid4()
    user = SimpleNamespace(id=actor_id)
    template = _fake_agent_template()
    row = SimpleNamespace(id=uuid.uuid4())
    captured = {}

    class _StopAfterCreate(Exception):
        pass

    runner = MagicMock()
    runner._prepare_template.return_value = template

    def _capture_create(**kwargs):
        captured.update(kwargs)
        raise _StopAfterCreate()

    runner._create_eval_instance.side_effect = _capture_create

    with (
        patch("model_hub.views.utils.evals.close_old_connections"),
        patch(
            "model_hub.views.utils.evals.read_evaluation_column_types",
            return_value={},
        ),
        patch(
            "model_hub.views.utils.evals.read_evaluation_workspace",
            return_value=None,
        ),
        patch(
            "model_hub.views.utils.evals._resolve_preview_scope",
            return_value=(None, None, None),
        ),
    ):
        process_eval_for_single_row(
            runner,
            user,
            row,
            {},
            {},
            None,
            "agent",
            template,
            SimpleNamespace(name="agent"),
            "dataset",
            uuid.uuid4(),
        )

    assert captured["actor_user_id"] == actor_id


@pytest.mark.django_db
def test_agent_evaluator_rechecks_actor_org_and_workspace_access_at_runtime():
    org = Organization.objects.create(name="Actor Check Org")
    workspace = Workspace.objects.create(name="Actor Check WS", organization=org)

    active_member = User.objects.create(
        email=f"member-{uuid.uuid4().hex[:8]}@example.com",
        is_active=True,
    )
    OrganizationMembership.objects.create(
        user=active_member,
        organization=org,
        role=OrganizationRoles.MEMBER.value,
    )
    WorkspaceMembership.objects.create(
        user=active_member,
        workspace=workspace,
        level=Level.ADMIN,
    )

    outsider = User.objects.create(
        email=f"outsider-{uuid.uuid4().hex[:8]}@example.com",
        is_active=True,
    )

    deactivated_member = User.objects.create(
        email=f"inactive-{uuid.uuid4().hex[:8]}@example.com",
        is_active=False,
    )
    OrganizationMembership.objects.create(
        user=deactivated_member,
        organization=org,
        role=OrganizationRoles.MEMBER.value,
    )
    WorkspaceMembership.objects.create(
        user=deactivated_member,
        workspace=workspace,
        level=Level.ADMIN,
    )

    template = _fake_agent_template(
        owner_id=str(active_member.id),
        organization=org,
        workspace=workspace,
    )

    allowed_eval, _ = create_eval_instance(
        eval_template=template,
        config={"user_id": str(outsider.id)},
        eval_class=AgentEvaluator,
        model="gpt-4o",
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        actor_user_id=str(active_member.id),
    )
    outsider_eval, _ = create_eval_instance(
        eval_template=template,
        config={"user_id": str(active_member.id)},
        eval_class=AgentEvaluator,
        model="gpt-4o",
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        actor_user_id=str(outsider.id),
    )
    inactive_eval, _ = create_eval_instance(
        eval_template=template,
        config={"user_id": str(active_member.id)},
        eval_class=AgentEvaluator,
        model="gpt-4o",
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        actor_user_id=str(deactivated_member.id),
    )

    allowed_ctx = allowed_eval._build_tool_context()
    assert allowed_ctx is not None
    assert allowed_ctx.user.id == active_member.id
    assert allowed_ctx.organization.id == org.id
    assert allowed_ctx.workspace.id == workspace.id

    outsider_ctx = outsider_eval._build_tool_context()
    assert outsider_ctx.user is None
    assert outsider_ctx.organization is None
    assert outsider_ctx.workspace is None

    inactive_ctx = inactive_eval._build_tool_context()
    assert inactive_ctx.user is None
    assert inactive_ctx.organization is None
    assert inactive_ctx.workspace is None
