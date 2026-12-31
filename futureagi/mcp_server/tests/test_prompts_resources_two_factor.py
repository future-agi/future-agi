"""MCP prompts and resources follow the organization's second-factor policy,
as MCP tool calls and the REST API do."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone
from mcp.shared.exceptions import McpError

from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import OrgApiKey
from mcp_server import mcp_app
from mcp_server.api_executor import MCPRequestContext
from mcp_server.resources_and_prompts import (
    build_prompt_list,
    build_resource_list,
    build_resource_templates,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion

pytestmark = pytest.mark.django_db


@pytest.fixture
def template(user, workspace):
    template = PromptTemplate.no_workspace_objects.create(
        name="Summarize",
        organization=workspace.organization,
        workspace=workspace,
        variable_names=[],
        created_by=user,
    )
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_default=True,
        is_draft=False,
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": "Summarize the synthetic text."}]
        },
    )
    return template


def _require_second_factor(organization, *, days_ago=30, grace_days=0):
    organization.require_2fa = True
    organization.require_2fa_grace_period_days = grace_days
    organization.require_2fa_enforced_at = timezone.now() - timedelta(days=days_ago)
    organization.save()


def _context(user, workspace, credential):
    """The caller as MCP signs them in: with a key of that type, or a token."""
    caller = {
        "user": user,
        "organization": workspace.organization,
        "workspace": workspace,
    }
    if credential == "token":
        return MCPRequestContext(
            **caller, oauth_scopes=frozenset({"context", "prompts"})
        )
    key = OrgApiKey.no_workspace_objects.create(
        name="Synthetic MCP key", type=credential, **caller
    )
    return MCPRequestContext(**caller, api_key=key)


def _listed(context):
    return [
        len(build(context)) > 0
        for build in (build_prompt_list, build_resource_list, build_resource_templates)
    ]


@pytest.mark.parametrize("credential", ["user", "mcp", "token"])
def test_a_person_without_the_required_second_factor_gets_nothing(
    user, workspace, template, credential
):
    _require_second_factor(workspace.organization)
    context = _context(user, workspace, credential)

    assert _listed(context) == [False, False, False]
    refused = "is disabled for this MCP connection"
    with patch.object(mcp_app, "_current_context", return_value=context):
        with pytest.raises(McpError, match=refused):
            async_to_sync(mcp_app.get_mcp_prompt)(str(template.id))
        for uri in (
            "futureagi://workspace/current",
            f"futureagi://prompts/{template.id}",
        ):
            with pytest.raises(McpError, match=refused):
                async_to_sync(mcp_app.read_mcp_resource)(uri)


@pytest.mark.parametrize("credential", ["user", "mcp", "token"])
def test_a_person_with_a_second_factor_reads_as_before(
    user, workspace, template, credential
):
    _require_second_factor(workspace.organization)
    UserTOTPDevice.objects.create(
        user=user, secret_encrypted="synthetic-secret", confirmed=True
    )
    assert _listed(_context(user, workspace, credential)) == [True, True, True]


def test_the_grace_period_and_the_system_key_read_as_before(user, workspace, template):
    _require_second_factor(workspace.organization, days_ago=1, grace_days=7)
    assert _listed(_context(user, workspace, "mcp")) == [True, True, True]

    _require_second_factor(workspace.organization)
    assert _listed(_context(user, workspace, "system")) == [True, True, True]


def test_an_organization_without_the_policy_reads_as_before(user, workspace, template):
    assert _listed(_context(user, workspace, "user")) == [True, True, True]
