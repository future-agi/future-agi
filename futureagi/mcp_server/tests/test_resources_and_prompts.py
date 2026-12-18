"""E2E and isolation tests for MCP resources, templates, and prompts over /mcp."""

import json
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import sync_to_async
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from mcp_server import mcp_app
from mcp_server.models.connection import MCPConnection
from mcp_server.models.session import MCPSession
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord
from model_hub.models.run_prompt import PromptTemplate, PromptVersion

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def mcp_api_client(user, workspace, monkeypatch):
    """Connect an MCP ClientSession authenticated via OrgApiKey."""

    @asynccontextmanager
    async def connect(target_workspace=None, target_user=None):
        bound = target_workspace or workspace
        principal = target_user or user
        credentials = await sync_to_async(OrgApiKey.objects.create)(
            name="MCP resources/prompts key",
            api_key=f"mcp-rp-{uuid4().hex}",
            secret_key=uuid4().hex,
            organization_id=bound.organization_id,
            workspace=bound,
            user=principal,
            type="mcp",
        )
        monkeypatch.setattr(mcp_app, "_streamable_app", None)
        monkeypatch.setattr(mcp_app, "_session_manager", None)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
                base_url="http://localhost",
                headers={
                    "X-Api-Key": credentials.api_key,
                    "X-Secret-Key": credentials.secret_key,
                },
            ) as http_client,
            streamable_http_client(
                "http://localhost/mcp", http_client=http_client
            ) as streams,
        ):
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session

    return connect


@pytest.fixture
def mcp_oauth_client(user, workspace, monkeypatch):
    """Connect an MCP ClientSession authenticated via a scoped OAuth Bearer token."""

    @asynccontextmanager
    async def connect(scope, target_workspace=None, target_user=None):
        from mcp_server.oauth_utils import generate_oauth_token

        principal = target_user or user
        bound = target_workspace or workspace
        token, _ = await sync_to_async(generate_oauth_token)(
            principal.id,
            bound.organization_id,
            bound.id,
            "resources-prompts-client",
            scope,
            session_hash=principal.get_session_auth_hash(),
        )
        monkeypatch.setattr(mcp_app, "_streamable_app", None)
        monkeypatch.setattr(mcp_app, "_session_manager", None)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {token}"},
            ) as http_client,
            streamable_http_client(
                "http://localhost/mcp", http_client=http_client
            ) as streams,
        ):
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session

    return connect


def _create_prompt_with_versions(
    user, workspace, *, name="Summarize Trace", extra=None
):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        description="Summarize agent execution traces cleanly.",
        organization=workspace.organization,
        workspace=workspace,
        variable_names=["topic", "tone"],
        created_by=user,
    )
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_default=False,
        is_draft=False,
        prompt_config_snapshot={
            "configuration": {"model": "gpt-4o-mini"},
            "messages": [
                {"role": "system", "content": "Always respond concisely."},
                {"role": "user", "content": "Legacy summary of {{topic}}."},
            ],
        },
    )
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        is_default=True,
        is_draft=False,
        prompt_config_snapshot={
            "configuration": {"model": "gpt-4o"},
            "messages": [
                {"role": "system", "content": "Adopt a {{ tone }} engineering voice."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Analyze {{topic}} for {{audience}}."}
                    ],
                },
                {"role": "assistant", "content": "Ready to analyze {{topic}}."},
            ],
        },
        **(extra or {}),
    )
    return template


async def test_lists_and_reads_workspace_and_prompt_resources(
    mcp_api_client, user, workspace
):
    template = await sync_to_async(_create_prompt_with_versions)(user, workspace)

    async with mcp_api_client() as session:
        res_list = await session.list_resources()
        tpl_list = await session.list_resource_templates()
        ws_read = await session.read_resource("futureagi://workspace/current")
        prompt_read = await session.read_resource(f"futureagi://prompts/{template.id}")
        v1_read = await session.read_resource(
            f"futureagi://prompts/{template.id}/versions/v1"
        )

    uris = {str(r.uri) for r in res_list.resources}
    assert "futureagi://workspace/current" in uris
    assert f"futureagi://prompts/{template.id}" in uris

    tpl_uris = {t.uriTemplate for t in tpl_list.resourceTemplates}
    assert "futureagi://prompts/{template_id}" in tpl_uris
    assert "futureagi://prompts/{template_id}/versions/{version}" in tpl_uris

    ws_payload = json.loads(ws_read.contents[0].text)
    assert ws_payload["organization"]["id"] == str(workspace.organization_id)
    assert ws_payload["workspace"]["id"] == str(workspace.id)

    prompt_payload = json.loads(prompt_read.contents[0].text)
    assert prompt_payload["id"] == str(template.id)
    assert prompt_payload["version"] == "v2"
    assert prompt_payload["variables"] == ["topic", "tone", "audience"]

    v1_payload = json.loads(v1_read.contents[0].text)
    assert v1_payload["version"] == "v1"

    usage_tools = await sync_to_async(
        lambda: list(
            MCPUsageRecord.objects.filter(
                session__user=user, tool_name="mcp.read_resource"
            ).values_list("response_status", flat=True)
        )
    )()
    assert usage_tools == ["success", "success", "success"]


async def test_lists_and_renders_prompt_with_safe_substitution(
    mcp_api_client, user, workspace
):
    template = await sync_to_async(_create_prompt_with_versions)(user, workspace)

    async with mcp_api_client() as session:
        listing = await session.list_prompts()
        rendered = await session.get_prompt(
            template.name,
            arguments={"topic": "{{audience}} failures", "tone": "crisp"},
        )

    matched = [p for p in listing.prompts if p.name == template.name]
    assert len(matched) == 1
    assert [arg.name for arg in matched[0].arguments] == ["topic", "tone", "audience"]

    assert rendered.description == "Summarize agent execution traces cleanly."
    assert len(rendered.messages) == 3
    assert rendered.messages[0].role == "user"
    assert (
        rendered.messages[0].content.text
        == "[system]\nAdopt a crisp engineering voice."
    )
    assert rendered.messages[1].role == "user"
    # Single-pass substitution does not re-expand {{audience}} inserted from topic.
    assert (
        rendered.messages[1].content.text
        == "Analyze {{audience}} failures for {{audience}}."
    )
    assert rendered.messages[2].role == "assistant"
    assert (
        rendered.messages[2].content.text == "Ready to analyze {{audience}} failures."
    )

    usage = await sync_to_async(
        lambda: MCPUsageRecord.objects.filter(
            session__user=user, tool_name="mcp.get_prompt"
        ).count()
    )()
    assert usage == 1


@pytest.mark.parametrize(
    "scope, expected_ws, expected_prompt",
    [
        ("context", True, False),
        ("prompts", False, True),
        ("", False, False),
    ],
)
async def test_oauth_scopes_gate_resources_and_prompts(
    mcp_oauth_client, user, workspace, scope, expected_ws, expected_prompt
):
    template = await sync_to_async(_create_prompt_with_versions)(user, workspace)

    async with mcp_oauth_client(scope) as session:
        res_list = await session.list_resources()
        tpl_list = await session.list_resource_templates()
        prompts = await session.list_prompts()

        uris = {str(r.uri) for r in res_list.resources}
        assert ("futureagi://workspace/current" in uris) is expected_ws
        assert (f"futureagi://prompts/{template.id}" in uris) is expected_prompt
        assert bool(tpl_list.resourceTemplates) is expected_prompt
        assert bool(prompts.prompts) is expected_prompt

        if not expected_prompt:
            with patch("mcp_server.rate_limiter.check_rate_limit") as rate_limit_mock:
                with pytest.raises(McpError):
                    await session.read_resource(f"futureagi://prompts/{template.id}")
                with pytest.raises(McpError):
                    await session.get_prompt(template.name, arguments={"topic": "x"})
            rate_limit_mock.assert_not_called()

        if not expected_ws:
            with pytest.raises(McpError):
                await session.read_resource("futureagi://workspace/current")


async def test_cross_org_and_cross_workspace_prompts_remain_isolated(
    mcp_api_client, user, organization, workspace
):
    other_org = await sync_to_async(Organization.objects.create)(name="Other Org")
    other_org_ws = await sync_to_async(Workspace.objects.create)(
        name="Other Org WS", organization=other_org, is_default=False, created_by=user
    )
    other_ws = await sync_to_async(Workspace.objects.create)(
        name="Isolated Peer WS",
        organization=organization,
        is_default=False,
        created_by=user,
    )

    hidden_org_tpl = await sync_to_async(_create_prompt_with_versions)(
        user, other_org_ws, name="Hidden Org Prompt"
    )
    hidden_ws_tpl = await sync_to_async(_create_prompt_with_versions)(
        user, other_ws, name="Hidden WS Prompt"
    )
    active_non_default_ws = await sync_to_async(Workspace.objects.create)(
        name="Caller Scoped WS",
        organization=organization,
        is_default=False,
        created_by=user,
    )

    async with mcp_api_client(target_workspace=active_non_default_ws) as session:
        listed = await session.list_resources()
        prompts = await session.list_prompts()

        listed_uris = {str(r.uri) for r in listed.resources}
        assert f"futureagi://prompts/{hidden_org_tpl.id}" not in listed_uris
        assert f"futureagi://prompts/{hidden_ws_tpl.id}" not in listed_uris
        assert all(
            p.name not in {"Hidden Org Prompt", "Hidden WS Prompt"}
            for p in prompts.prompts
        )

        with pytest.raises(McpError):
            await session.read_resource(f"futureagi://prompts/{hidden_ws_tpl.id}")
        with pytest.raises(McpError):
            await session.get_prompt("Hidden Org Prompt")


async def test_disabled_prompt_group_and_invalid_uri_are_refused(
    mcp_api_client, user, workspace
):
    template = await sync_to_async(_create_prompt_with_versions)(user, workspace)

    def _disable_prompts():
        conn, _ = MCPConnection.no_workspace_objects.get_or_create(
            user=user,
            workspace=workspace,
            deleted=False,
            defaults={"organization": user.organization},
        )
        cfg, _ = MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=conn)
        cfg.enabled_groups = ["context"]
        cfg.save(update_fields=["enabled_groups"])

    await sync_to_async(_disable_prompts)()

    async with mcp_api_client() as session:
        assert (await session.list_prompts()).prompts == []
        with pytest.raises(McpError):
            await session.read_resource(f"futureagi://prompts/{template.id}")
        with pytest.raises(McpError):
            await session.read_resource("https://example.com/secret")
        with pytest.raises(McpError):
            await session.get_prompt(template.name)


async def test_revoked_session_blocks_resource_and_prompt_access(
    mcp_api_client, user, workspace
):
    def _revoke():
        conn, _ = MCPConnection.no_workspace_objects.get_or_create(
            user=user,
            workspace=workspace,
            deleted=False,
            defaults={"organization": user.organization},
        )
        MCPSession.objects.create(
            connection=conn,
            user=user,
            organization=workspace.organization,
            workspace=workspace,
            transport="streamable_http",
            status="revoked",
        )

    await sync_to_async(_revoke)()

    async with mcp_api_client() as session:
        with pytest.raises(McpError) as exc_info:
            await session.read_resource("futureagi://workspace/current")
    assert exc_info.value.error.data["code"] == "SESSION_REVOKED"
