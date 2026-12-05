"""A saved eval template config never names the scope an evaluator acts in.

The run that uses a template sets the organization, workspace and user the
evaluator acts for. Creating or updating a template with a config that sets
any of them, at the top level or in its nested ``config``, returns a 400 and
saves nothing.
"""

import uuid

import pytest
from rest_framework import status

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = pytest.mark.django_db

MESSAGE = "The run that uses the template sets them."


def _scope_keys(*keys):
    """Each named key set to an id of no row in this test's organization."""
    return {key: str(uuid.uuid4()) for key in keys}


@pytest.mark.parametrize(
    "config",
    [
        {"eval_type_id": "AgentEvaluator", **_scope_keys("organization_id")},
        {"eval_type_id": "AgentEvaluator", **_scope_keys("workspace_id")},
        {
            "eval_type_id": "AgentEvaluator",
            "function_eval": True,
            "config": {"rule_prompt": "Judge", **_scope_keys("user_id")},
        },
    ],
    ids=["organization", "workspace", "nested-user"],
)
def test_creating_a_template_whose_config_names_a_scope_is_refused(
    auth_client, organization, config
):
    response = auth_client.post(
        "/model-hub/eval-template/create/",
        {"name": "scope-keys-create", "config": config, "eval_tags": ["api"]},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert MESSAGE in response.content.decode()
    assert not EvalTemplate.no_workspace_objects.filter(
        name="scope-keys-create", organization=organization
    ).exists()


def test_creating_a_custom_template_whose_config_names_a_scope_is_refused(
    auth_client, organization
):
    response = auth_client.post(
        "/model-hub/create_custom_evals/",
        {
            "name": "scope-keys-custom",
            "template_type": "Futureagi",
            "output_type": "Pass/Fail",
            "required_keys": ["response"],
            "criteria": "Check {{response}} quality",
            "config": _scope_keys("organization_id", "workspace_id"),
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    # This endpoint's serializer already allows only a few top-level config
    # keys, so it can refuse the scope keys before the run-scope check does.
    body = response.content.decode()
    assert MESSAGE in body or "Invalid keys in config" in body, body
    assert not EvalTemplate.no_workspace_objects.filter(
        name="scope-keys-custom", organization=organization
    ).exists()


def test_creating_a_template_without_scope_keys_still_works(auth_client, organization):
    response = auth_client.post(
        "/model-hub/eval-template/create/",
        {
            "name": "scope-keys-none",
            "config": {"eval_type_id": "OutputEvaluator", "required_keys": ["x"]},
            "eval_tags": ["api"],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert EvalTemplate.no_workspace_objects.filter(
        name="scope-keys-none", organization=organization
    ).exists()


@pytest.mark.parametrize(
    "request_config",
    [
        {"config": _scope_keys("organization_id", "user_id")},
        _scope_keys("workspace_id"),
    ],
    ids=["nested", "top-level"],
)
def test_updating_a_template_with_a_config_that_names_a_scope_is_refused(
    auth_client, organization, workspace, request_config
):
    stored = {
        "eval_type_id": "AgentEvaluator",
        "rule_prompt": "Judge {{input}}",
        "required_keys": ["input"],
        "output": "Pass/Fail",
    }
    template = EvalTemplate.no_workspace_objects.create(
        name="scope_keys_update",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config=dict(stored),
    )

    response = auth_client.post(
        "/model-hub/update-eval-template/",
        {
            "eval_template_id": str(template.id),
            "function_eval": True,
            "config": request_config,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert MESSAGE in response.content.decode()
    template.refresh_from_db()
    assert template.config == stored
