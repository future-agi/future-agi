"""Configure Langfuse evaluations with built-in evaluators across workspaces."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.legacy_org_helpers import (
    key_headers,
    org_with_workspace,
    user_key,
)
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.external_eval_config import (
    ExternalEvalConfig,
    PlatformChoices,
    StatusChoices,
)

CONFIGURE_URL = "/sdk/api/v1/configure-evaluations/"


def _add_membership(user, org, workspace) -> OrganizationMembership:
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return org_membership


def _builtin_template(name: str = "builtin_langfuse_eval") -> EvalTemplate:
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        description="Built-in system evaluator",
        eval_id=91001,
        eval_tags=["test"],
        config={
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input", "output"],
            "optional_keys": [],
            "models": ["turing_large"],
        },
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
    )
    # Clear any ambient organization/workspace auto-assigned on model save.
    EvalTemplate.all_objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    return template


def _configure_payload(
    template_name: str, custom_eval_name: str | None = "my-langfuse-eval"
):
    payload = {
        "eval_config": {
            "eval_templates": template_name,
            "inputs": {"input": "query", "output": "answer"},
            "model_name": "turing_large",
            "config": {},
        },
        "platform": PlatformChoices.LANGFUSE,
        "langfuse_secret_key": "sk-lf-test-secret",
        "langfuse_public_key": "pk-lf-test-public",
        "langfuse_host": "https://cloud.langfuse.com",
    }
    if custom_eval_name is not None:
        payload["custom_eval_name"] = custom_eval_name
    return payload


@pytest.mark.django_db
@pytest.mark.parametrize("use_non_default_workspace", [False, True])
def test_configure_langfuse_builtin_evaluator_saves_in_selected_workspace(
    user, use_non_default_workspace
):
    org, default_ws = org_with_workspace("Langfuse Builtin Org")
    _add_membership(user, org, default_ws)
    if use_non_default_workspace:
        target_ws = Workspace.objects.create(
            name="Secondary Workspace",
            organization=org,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        _add_membership(user, org, target_ws)
    else:
        target_ws = default_ws

    template = _builtin_template()
    api_key = user_key(user, org, target_ws)
    client = APIClient()
    fernet_key = Fernet.generate_key().decode()

    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=fernet_key,
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        response = client.post(
            CONFIGURE_URL,
            data=_configure_payload(template.name),
            format="json",
            **key_headers(api_key),
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    configs = list(
        ExternalEvalConfig.no_workspace_objects.filter(
            organization=org,
            eval_template=template,
        )
    )
    assert len(configs) == 1
    assert configs[0].workspace_id == target_ws.id
    assert configs[0].status == StatusChoices.PENDING
    assert configs[0].platform == PlatformChoices.LANGFUSE


@pytest.mark.django_db
def test_configure_langfuse_omitted_custom_eval_name_defaults_to_template_name(
    user,
):
    org, default_ws = org_with_workspace("Langfuse Default Name Org")
    _add_membership(user, org, default_ws)
    template = _builtin_template(name="builtin_default_name_eval")
    api_key = user_key(user, org, default_ws)
    client = APIClient()
    fernet_key = Fernet.generate_key().decode()

    with override_settings(
        INTEGRATION_ENCRYPTION_KEY=fernet_key,
        INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
    ):
        response = client.post(
            CONFIGURE_URL,
            data=_configure_payload(template.name, custom_eval_name=None),
            format="json",
            **key_headers(api_key),
        )

    assert response.status_code == status.HTTP_200_OK, response.data
    configs = list(
        ExternalEvalConfig.no_workspace_objects.filter(
            organization=org,
            eval_template=template,
        )
    )
    assert len(configs) == 1
    assert configs[0].name == template.name
    assert configs[0].workspace_id == default_ws.id


@pytest.mark.django_db
def test_configure_langfuse_unknown_evaluator_returns_400_without_creating_config(
    user,
):
    org, default_ws = org_with_workspace("Langfuse Unknown Org")
    _add_membership(user, org, default_ws)
    api_key = user_key(user, org, default_ws)
    client = APIClient()

    response = client.post(
        CONFIGURE_URL,
        data=_configure_payload("nonexistent_builtin_eval"),
        format="json",
        **key_headers(api_key),
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not ExternalEvalConfig.no_workspace_objects.filter(organization=org).exists()
