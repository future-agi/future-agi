"""Tests for organization/workspace tenant resolution in evaluator config preparation."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _agent_template(*, organization=None, workspace=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner="system" if organization is None else "user",
        name="conversation_hallucination",
        eval_type="agent",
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
            "rule_prompt": "Check hallucination",
            "output": "Pass/Fail",
            "required_keys": ["conversation"],
        },
    )


def _custom_prompt_template(*, organization=None, workspace=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner="user" if organization is not None else "system",
        name="custom_judge",
        eval_type="llm",
        organization=organization,
        organization_id=organization.id if organization is not None else None,
        workspace=workspace,
        workspace_id=workspace.id if workspace is not None else None,
        choices=None,
        choice_scores=None,
        pass_threshold=0.5,
        multi_choice=False,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Score response",
            "output": "Pass/Fail",
            "model": "gpt-4o",
        },
    )


@pytest.mark.unit
def test_system_agent_template_inherits_caller_organization_and_workspace():
    from evaluations.engine.instance import prepare_eval_config

    org_id = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())
    template = _agent_template(organization=None, workspace=None)

    config, _ = prepare_eval_config(
        template,
        {},
        model="gpt-4o",
        organization_id=org_id,
        workspace_id=ws_id,
    )

    assert config["organization_id"] == org_id
    assert config["workspace_id"] == ws_id


@pytest.mark.unit
def test_org_scoped_agent_template_inherits_caller_workspace():
    from evaluations.engine.instance import prepare_eval_config

    org = SimpleNamespace(id=uuid.uuid4())
    ws_id = str(uuid.uuid4())
    template = _agent_template(organization=org, workspace=None)

    config, _ = prepare_eval_config(
        template,
        {},
        model="gpt-4o",
        organization_id=str(org.id),
        workspace_id=ws_id,
    )

    assert config["organization_id"] == str(org.id)
    assert config["workspace_id"] == ws_id


@pytest.mark.unit
def test_caller_workspace_wins_over_template_workspace_within_same_org():
    from evaluations.engine.instance import prepare_eval_config

    org = SimpleNamespace(id=uuid.uuid4())
    ws_a = SimpleNamespace(id=uuid.uuid4())
    ws_b = str(uuid.uuid4())
    template = _agent_template(organization=org, workspace=ws_a)

    config, _ = prepare_eval_config(
        template,
        {},
        model="gpt-4o",
        organization_id=str(org.id),
        workspace_id=ws_b,
    )

    assert config["organization_id"] == str(org.id)
    assert config["workspace_id"] == ws_b


@pytest.mark.unit
@pytest.mark.parametrize("eval_type", ["AgentEvaluator", "CustomPromptEvaluator"])
def test_cross_org_caller_with_no_workspace_never_inherits_template_workspace(
    eval_type,
):
    from evaluations.engine import instance

    org_a = SimpleNamespace(id=uuid.uuid4())
    ws_a = SimpleNamespace(id=uuid.uuid4())
    org_b = str(uuid.uuid4())

    if eval_type == "AgentEvaluator":
        template = _agent_template(organization=org_a, workspace=ws_a)
        org_b_default_ws = str(uuid.uuid4())
        with patch.object(
            instance, "_default_workspace_id", return_value=org_b_default_ws
        ):
            config, _ = instance.prepare_eval_config(
                template,
                {},
                model="gpt-4o",
                organization_id=org_b,
                workspace_id=None,
            )
        assert config["organization_id"] == org_b
        assert config["workspace_id"] == org_b_default_ws
        assert config["workspace_id"] != str(ws_a.id)
    else:
        template = _custom_prompt_template(organization=org_a, workspace=ws_a)
        captured = {}

        def _fake_creds(raw_model, org_id, ws_id):
            captured["org_id"] = org_id
            captured["ws_id"] = ws_id
            return "sk-test", "openai", raw_model

        with patch.object(
            instance, "_get_credentials_and_model", side_effect=_fake_creds
        ):
            instance.prepare_eval_config(
                template,
                {},
                model="gpt-4o",
                organization_id=org_b,
                workspace_id=None,
            )
        assert captured == {"org_id": org_b, "ws_id": None}


@pytest.mark.unit
def test_direct_call_without_caller_ids_falls_back_to_template_org_and_workspace():
    from evaluations.engine.instance import prepare_eval_config

    org = SimpleNamespace(id=uuid.uuid4())
    ws = SimpleNamespace(id=uuid.uuid4())
    template = _agent_template(organization=org, workspace=ws)

    config, _ = prepare_eval_config(
        template,
        {},
        model="gpt-4o",
        organization_id=None,
        workspace_id=None,
    )

    assert config["organization_id"] == str(org.id)
    assert config["workspace_id"] == str(ws.id)


@pytest.mark.django_db
def test_build_eval_setup_threads_org_and_workspace_to_system_agent_evaluator(
    organization, workspace, monkeypatch
):
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.views.utils import evals as evals_mod

    template = EvalTemplate.objects.create(
        name=f"system_agent_eval_{uuid.uuid4().hex[:8]}",
        owner="system",
        organization=None,
        workspace=None,
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Check identity verification compliance.",
            "output": "Pass/Fail",
            "required_keys": ["conversation"],
        },
    )
    # Bypass post_save auto-assignment signal so the row matches seeded system templates.
    EvalTemplate.objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    assert template.organization_id is None
    assert template.workspace_id is None
    recorded = {}

    class _FakeAgentEvaluator:
        def __init__(self, **kwargs):
            recorded.update(kwargs)

    monkeypatch.delattr(evals_mod, "AgentEvaluator", raising=False)
    with patch(
        "evaluations.engine.registry.get_eval_class",
        return_value=_FakeAgentEvaluator,
    ):
        _, eval_instance, eval_id, _ = evals_mod._build_eval_setup(
            config={},
            template=template,
            org=organization,
            model="gpt-4o",
            workspace=workspace,
            source="simulate",
        )

    assert isinstance(eval_instance, _FakeAgentEvaluator)
    assert eval_id == "AgentEvaluator"
    assert recorded["organization_id"] == str(organization.id)
    assert recorded["workspace_id"] == str(workspace.id)


@pytest.mark.django_db
def test_user_id_in_the_request_configuration_never_reaches_the_agent_evaluator(
    organization, workspace, monkeypatch
):
    """A user id sent in an eval run's configuration does not become the
    member the agent evaluator acts as; the evaluator is built without one."""
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.views.utils import evals as evals_mod

    template = EvalTemplate.objects.create(
        name=f"agent_eval_user_scope_{uuid.uuid4().hex[:8]}",
        owner="system",
        organization=None,
        workspace=None,
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Check identity verification compliance.",
            "output": "Pass/Fail",
            "required_keys": ["conversation"],
        },
    )
    # Undo the post_save auto-assignment, as for seeded system templates.
    EvalTemplate.objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    recorded = {}

    class _FakeAgentEvaluator:
        def __init__(self, **kwargs):
            recorded.update(kwargs)

    named_member = str(uuid.uuid4())
    monkeypatch.delattr(evals_mod, "AgentEvaluator", raising=False)
    with patch(
        "evaluations.engine.registry.get_eval_class",
        return_value=_FakeAgentEvaluator,
    ):
        _, eval_instance, eval_id, _ = evals_mod._build_eval_setup(
            config={"config": {"user_id": named_member}},
            template=template,
            org=organization,
            model="gpt-4o",
            workspace=workspace,
            source="simulate",
        )

    assert isinstance(eval_instance, _FakeAgentEvaluator)
    assert eval_id == "AgentEvaluator"
    assert "user_id" not in recorded
    assert recorded["organization_id"] == str(organization.id)
    assert recorded["workspace_id"] == str(workspace.id)
