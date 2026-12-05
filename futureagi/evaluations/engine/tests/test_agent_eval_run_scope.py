"""An agent evaluator's tools read in the organization and workspace of the run.

The template only supplies the evaluation itself. When the run names an
organization or workspace, those are what the agent's tools (traces,
knowledge bases, connectors) are scoped to, and a template that belongs to
another organization is refused.
"""

import uuid
from unittest.mock import Mock, patch

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from evaluations.engine.instance import (
    ForeignTemplateRefused,
    create_eval_instance,
    prepare_eval_config,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = pytest.mark.django_db


def _agent_template(organization, workspace, owner=OwnerChoices.USER.value):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"agent-scope-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=owner,
        config={
            "eval_type_id": "AgentEvaluator",
            "rule_prompt": "Judge {{input}}",
            "output": "Pass/Fail",
            "required_keys": ["input"],
        },
    )
    # Saving under the user fixture's context fills in its organization and
    # workspace; an organization-wide template has no workspace, and a
    # built-in one has neither.
    cleared = {}
    if organization is None:
        cleared["organization"] = None
    if workspace is None:
        cleared["workspace"] = None
    if cleared:
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(**cleared)
        template.refresh_from_db()
    assert template.organization_id == (organization.id if organization else None)
    assert template.workspace_id == (workspace.id if workspace else None)
    return template


def _other_workspace(organization, user):
    return Workspace.objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _prepare(template, **ids):
    config, _ = prepare_eval_config(template, {}, model="turing_large", **ids)
    return config


def test_the_agent_reads_in_the_runs_workspace_not_the_templates(
    organization, workspace, user
):
    elsewhere = _other_workspace(organization, user)
    template = _agent_template(organization, elsewhere)

    config = _prepare(
        template,
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )

    assert config["organization_id"] == str(organization.id)
    assert config["workspace_id"] == str(workspace.id)


def test_an_organization_wide_template_reads_in_the_runs_workspace(
    organization, workspace
):
    template = _agent_template(organization, None)

    config = _prepare(
        template,
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )

    assert config["organization_id"] == str(organization.id)
    assert config["workspace_id"] == str(workspace.id)


def test_a_built_in_template_reads_in_the_runs_scope(organization, workspace):
    template = _agent_template(None, None, owner=OwnerChoices.SYSTEM.value)

    config = _prepare(
        template,
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )

    assert config["organization_id"] == str(organization.id)
    assert config["workspace_id"] == str(workspace.id)


def test_a_run_without_a_workspace_does_not_take_the_templates(
    organization, workspace, user
):
    elsewhere = _other_workspace(organization, user)
    template = _agent_template(organization, elsewhere)

    config = _prepare(template, organization_id=str(organization.id))

    assert config["organization_id"] == str(organization.id)
    assert config["workspace_id"] is None


def test_another_organizations_template_is_refused(organization, workspace):
    other_organization = Organization.objects.create(name="Other Organization")
    template = _agent_template(other_organization, None)

    with pytest.raises(ValueError, match="not available to this organization"):
        _prepare(
            template,
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )


def test_a_user_named_by_a_stored_config_is_dropped(organization, workspace):
    template = _agent_template(organization, workspace)

    config, _ = prepare_eval_config(
        template,
        {"user_id": str(uuid.uuid4())},
        model="turing_large",
        organization_id=str(organization.id),
        workspace_id=str(workspace.id),
    )

    assert "user_id" not in config
    assert config["organization_id"] == str(organization.id)
    assert config["workspace_id"] == str(workspace.id)


def test_without_run_ids_the_templates_scope_is_kept(organization, workspace):
    template = _agent_template(organization, workspace)

    config = _prepare(template)

    assert config["organization_id"] == str(organization.id)
    assert config["workspace_id"] == str(workspace.id)


def test_another_organizations_judge_template_is_refused(organization, workspace):
    other_organization = Organization.objects.create(name="Other Organization")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"judge-scope-{uuid.uuid4().hex[:8]}",
        organization=other_organization,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Judge {{output}}",
            "output": "Pass/Fail",
            "required_keys": ["output"],
        },
    )

    with pytest.raises(ValueError, match="not available to this organization"):
        _prepare(
            template,
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )


# --- create_eval_instance ----------------------------------------------------
#
# The decision branch returns its evaluator before prepare_eval_config, so the
# check at the top of create_eval_instance is the only one on that path. Each
# test builds through create_eval_instance itself; no key is looked up and no
# evaluator is built.


def _foreign_template(other_organization, eval_type, model):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"foreign-{eval_type.lower()}-{uuid.uuid4().hex[:8]}",
        organization=other_organization,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": eval_type,
            "rule_prompt": "Judge {{input}}",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "model": model,
        },
    )
    assert template.organization_id == other_organization.id
    return template


def _refused_before_any_key_lookup(template, organization, workspace, model):
    eval_class = Mock(name="evaluator class")
    with (
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            side_effect=AssertionError("a Jev key was looked up"),
        ),
        patch(
            "evaluations.engine.instance._get_decision_api_key",
            side_effect=AssertionError("a decision key was looked up"),
        ),
        patch(
            "evaluations.engine.instance._get_credentials",
            side_effect=AssertionError("provider credentials were looked up"),
        ),
        pytest.raises(
            ForeignTemplateRefused, match="not available to this organization"
        ),
    ):
        create_eval_instance(
            eval_class,
            template,
            model=model,
            runtime_config={"run_config": {"model": model}},
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
    eval_class.assert_not_called()


@pytest.mark.requires_ee
@pytest.mark.parametrize(
    "model", ["jev-1.14.0", "decision/openai/gpt-6-luna"], ids=["jev", "decision"]
)
def test_another_organizations_template_on_a_decision_model_is_refused(
    organization, workspace, model
):
    other_organization = Organization.objects.create(name="Other Organization")
    template = _foreign_template(other_organization, "CustomPromptEvaluator", model)

    _refused_before_any_key_lookup(template, organization, workspace, model)


@pytest.mark.parametrize("eval_type", ["AgentEvaluator", "CustomPromptEvaluator"])
def test_another_organizations_template_on_an_ordinary_model_is_refused(
    organization, workspace, eval_type
):
    other_organization = Organization.objects.create(name="Other Organization")
    template = _foreign_template(other_organization, eval_type, "gpt-4o")

    _refused_before_any_key_lookup(template, organization, workspace, "gpt-4o")


def test_the_refusal_is_a_value_error():
    # Callers that report a ValueError as a refused configuration keep doing so.
    assert issubclass(ForeignTemplateRefused, ValueError)


# --- a stored config that names a scope ---------------------------------------
#
# An own-organization template whose stored config names another
# organization, workspace and user. Whatever branch builds the evaluator, it
# is given the run's organization and workspace and no user.


def _foreign_scope(other_organization):
    return {
        "organization_id": str(other_organization.id),
        "workspace_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
    }


def _built_with(template, organization, workspace, **kwargs):
    eval_class = Mock(name="evaluator class")
    with patch(
        "evaluations.engine.instance._get_credentials",
        side_effect=AssertionError("provider credentials were looked up"),
    ):
        create_eval_instance(
            eval_class,
            template,
            model="turing_large",
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
            **kwargs,
        )
    eval_class.assert_called_once()
    return eval_class.call_args.kwargs


def _assert_run_scope(built_with, organization, workspace):
    assert built_with["organization_id"] == str(organization.id)
    assert built_with["workspace_id"] == str(workspace.id)
    assert "user_id" not in built_with


def test_a_function_eval_config_naming_another_scope_gets_the_runs(
    organization, workspace
):
    other_organization = Organization.objects.create(name="Other Organization")
    template = _agent_template(organization, workspace)
    template.config = {
        **template.config,
        "function_eval": True,
        "config": {
            "rule_prompt": "Judge {{input}}",
            **_foreign_scope(other_organization),
        },
    }
    template.save(update_fields=["config"])

    built_with = _built_with(template, organization, workspace)

    _assert_run_scope(built_with, organization, workspace)
    # The stored template config itself is left as it was.
    template.refresh_from_db()
    stored = template.config["config"]
    assert stored["organization_id"] == str(other_organization.id)


def test_a_binding_config_naming_another_scope_gets_the_runs_instead(
    organization, workspace
):
    other_organization = Organization.objects.create(name="Other Organization")
    template = _agent_template(organization, workspace)

    built_with = _built_with(
        template,
        organization,
        workspace,
        config=_foreign_scope(other_organization),
    )

    _assert_run_scope(built_with, organization, workspace)


def test_a_judge_evaluator_is_given_no_scope_from_a_function_eval_config(
    organization, workspace
):
    other_organization = Organization.objects.create(name="Other Organization")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"judge-function-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "LlmEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "function_eval": True,
            "config": {"threshold": 1, **_foreign_scope(other_organization)},
        },
    )

    built_with = _built_with(template, organization, workspace)

    assert built_with == {"threshold": 1}
