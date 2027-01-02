"""MCP OAuth consent disclosure and observability eval-write scope isolation.

Observability read tools remain in the read-only ``observability`` scope while
online evaluation write/destructive tools require explicit consent to the
separate ``observability_eval_writes`` scope. Both OAuth consent endpoints
render explicit write/destructive disclosures backed by structured group
metadata verified at catalog generation time.
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from rest_framework.response import Response
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from mcp_server import mcp_app
from mcp_server.constants import (
    DEFAULT_TOOL_GROUPS,
    TOOL_GROUPS,
    build_oauth_consent_groups,
    validate_tool_group_consent,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.oauth_provider import APPROVE_PREFIX, FutureAGIOAuthProvider
from mcp_server.oauth_utils import decrypt_oauth_token, hash_client_secret
from mcp_server.tool_generation import ToolGenerationError, generate_tool_manifest
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import password_sign_in
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.project import Project

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT_PATH = REPO_ROOT / "api_contracts/openapi/swagger.json"
CATALOG_PATH = Path(__file__).resolve().parents[1] / "catalog/tools.yaml"

EVAL_WRITE_TOOLS = frozenset(
    {
        "create_eval_task",
        "update_eval_task",
        "create_eval_config",
        "pause_eval_task",
        "resume_eval_task",
    }
)
# The other writes that need the same consent.
OBSERVABILITY_WRITE_TOOLS = EVAL_WRITE_TOOLS | {
    "delete_eval_task",
    "create_alert_rule",
    "update_alert_rule",
    "update_error_cluster",
    "start_error_cluster_analysis",
}


async def findable_names(session):
    """The tools that search_tools offers this token for the names of the writes."""
    found = set()
    for name in sorted(OBSERVABILITY_WRITE_TOOLS):
        answer = await session.call_tool("search_tools", {"query": name, "limit": 10})
        assert answer.isError is False, answer
        content = answer.structuredContent
        found |= {tool["name"] for tool in content["tools"]} | set(
            content.get("more", ())
        )
    return found


WRITE_DISCLOSURE_VERBS = (
    "create",
    "modify",
    "update",
    "delete",
    "discard",
    "archive",
    "edit",
    "run",
    "rerun",
    "submit",
    "complete",
    "start",
    "publish",
    "promote",
    "pause",
    "resume",
    "ship",
)
DESTRUCTIVE_DISCLOSURE_VERBS = ("delete", "discard", "archive", "remove")


def _create_write_member(organization, workspace):
    account = User.objects.create_user(
        email=f"mcp-obs-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Observability Scope Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=account,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=account,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return account


def _assert_consent_groups_for_observability(groups: list[dict]) -> None:
    by_slug = {group["slug"]: group for group in groups}
    assert "observability" in by_slug
    assert "observability_eval_writes" in by_slug

    obs = by_slug["observability"]
    assert obs["checked"] is True
    assert "search traces" in obs["description"].lower()

    eval_writes = by_slug["observability_eval_writes"]
    assert eval_writes["checked"] is False
    desc_lower = eval_writes["description"].lower()
    for term in ("create", "pause", "resume", "rerun", "delete", "charge"):
        assert term in desc_lower, eval_writes["description"]


@asynccontextmanager
async def _mcp_session(access_token: str, monkeypatch):
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with (
        mcp_app._session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {access_token}"},
        ) as http_client,
        streamable_http_client(
            "http://localhost/mcp", http_client=http_client
        ) as streams,
    ):
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            yield session


def test_committed_catalog_passes_explicit_consent_disclosure_check():
    registry = GeneratedToolRegistry.from_manifest()
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)

    assert validate_tool_group_consent(manifest["tools"], TOOL_GROUPS) == []
    assert "observability_eval_writes" in TOOL_GROUPS
    assert "observability_eval_writes" in DEFAULT_TOOL_GROUPS
    assert TOOL_GROUPS["observability"]["access"] == "read"
    assert TOOL_GROUPS["observability"]["consent_disclosure"] is None
    assert TOOL_GROUPS["observability_eval_writes"]["access"] == "destructive"

    obs_tools = registry.list_by_groups(["observability"])
    assert obs_tools
    assert all(tool.annotations["readOnlyHint"] is True for tool in obs_tools)
    assert all(tool.annotations["destructiveHint"] is False for tool in obs_tools)

    eval_write_tools = registry.list_by_groups(["observability_eval_writes"])
    assert {tool.name for tool in eval_write_tools} == OBSERVABILITY_WRITE_TOOLS
    update_tool = registry.get("update_eval_task")
    assert update_tool is not None
    assert update_tool.annotations["destructiveHint"] is True


def test_catalog_consent_check_rejects_missing_explicit_disclosure(tmp_path):
    write_in_read_group = [
        {
            "name": "create_eval_task",
            "group": "observability",
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        }
    ]
    read_errors = validate_tool_group_consent(write_in_read_group, TOOL_GROUPS)
    assert any("create_eval_task" in err for err in read_errors)

    destructive_in_write_group = [
        {
            "name": "update_eval_task",
            "group": "experiments",
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        }
    ]
    destructive_errors = validate_tool_group_consent(
        destructive_in_write_group, TOOL_GROUPS
    )
    assert any("update_eval_task" in err for err in destructive_errors)

    missing_disclosure_groups = {
        "writes": {
            "name": "Writes",
            "description": "Search items",
            "access": "write",
            "consent_disclosure": "",
        }
    }
    disclosure_errors = validate_tool_group_consent(
        [
            {
                "name": "mutate_item",
                "group": "writes",
                "annotations": {"readOnlyHint": False, "destructiveHint": False},
            }
        ],
        missing_disclosure_groups,
    )
    assert any("consent_disclosure" in err for err in disclosure_errors)

    bad_catalog = {
        "expected_tool_count": 1,
        "tools": [
            {
                "name": "create_eval_task",
                "group": "observability",
                "description": "Create an online evaluation task.",
                "operation": {"method": "POST", "path": "/tracer/eval-task/"},
                "access": "write",
            }
        ],
    }
    catalog_path = tmp_path / "bad_tools.json"
    catalog_path.write_text(json.dumps(bad_catalog), encoding="utf-8")
    with pytest.raises(ToolGenerationError, match="create_eval_task"):
        generate_tool_manifest(CONTRACT_PATH, catalog_path)


def test_every_non_readonly_group_consent_text_discloses_writes_and_deletions():
    registry = GeneratedToolRegistry.from_manifest()
    rendered = {
        group["slug"]: group["description"].lower()
        for group in build_oauth_consent_groups([])
    }

    for slug in TOOL_GROUPS:
        tools = registry.list_by_groups([slug])
        has_write = any(tool.annotations["readOnlyHint"] is False for tool in tools)
        has_destructive = any(
            tool.annotations["destructiveHint"] is True for tool in tools
        )
        text = rendered[slug]
        if has_write:
            assert any(verb in text for verb in WRITE_DISCLOSURE_VERBS), (slug, text)
        if has_destructive:
            assert any(verb in text for verb in DESTRUCTIVE_DISCLOSURE_VERBS), (
                slug,
                text,
            )


@pytest.mark.django_db(transaction=True)
async def test_member_observability_grant_allows_reads_and_blocks_eval_writes(
    organization, workspace, monkeypatch
):
    """End-to-end Member OAuth consent + Streamable HTTP enforcement.

    A write-capable Member approving only ``scope=observability`` sees a
    read-only Observability description and a separate unchecked Online
    Evaluation Writes scope with deletion/charge disclosures. The resulting
    token can read projects and search traces, while eval writes fail with
    ``FORBIDDEN`` and ``required_scope='observability_eval_writes'`` before
    rate limiting, usage bookkeeping, or dispatch.
    """
    await sync_to_async(cache.clear)()
    await sync_to_async(clear_workspace_context)()

    member = await sync_to_async(_create_write_member)(organization, workspace)
    project = await sync_to_async(Project.objects.create)(
        name="OAuth Scope Observe Project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    task = await sync_to_async(EvalTask.objects.create)(
        project=project,
        name="Existing Online Eval Task",
        filters={},
        sampling_rate=100,
        spans_limit=100,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.PAUSED,
    )

    raw_secret = f"mcp-obs-secret-{uuid.uuid4().hex}"
    redirect_uri = "http://localhost:3000/callback"
    oauth_client = await sync_to_async(MCPOAuthClient.objects.create)(
        client_id=f"mcp-obs-client-{uuid.uuid4().hex[:8]}",
        client_secret_hash=hash_client_secret(raw_secret),
        name="Observability MCP Client",
        redirect_uris=[redirect_uri],
        is_active=True,
    )

    def _run_direct_consent_and_token_flow(selected_groups: list[str]) -> str:
        member_client = password_sign_in(member, workspace)
        authz = member_client.get(
            "/mcp/oauth/authorize/",
            {
                "client_id": oauth_client.client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "observability",
                "state": "state-1",
            },
        )
        assert authz.status_code == 200, authz.content
        _assert_consent_groups_for_observability(
            authz.json()["result"]["available_groups"]
        )

        consented = member_client.post(
            "/mcp/oauth/consent/",
            {
                "client_id": oauth_client.client_id,
                "redirect_uri": redirect_uri,
                "state": "state-1",
                "approved": True,
                "selected_groups": selected_groups,
            },
            format="json",
        )
        assert consented.status_code == 200, consented.content
        redirect_url = consented.json()["result"]["redirect_url"]
        code = parse_qs(urlparse(redirect_url).query)["code"][0]

        anon = APIClient()
        token_resp = anon.post(
            "/mcp/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": oauth_client.client_id,
                "client_secret": raw_secret,
                "redirect_uri": redirect_uri,
            },
            format="json",
        )
        assert token_resp.status_code == 200, token_resp.content
        return str(token_resp.json()["access_token"])

    obs_only_token = await sync_to_async(_run_direct_consent_and_token_flow)(
        ["observability"]
    )
    payload = decrypt_oauth_token(obs_only_token)
    assert payload is not None
    assert payload["scope"] == ["observability"]

    dispatched: list[str] = []
    real_execute = mcp_app.executor.execute

    async def spy_execute(tool, arguments, context):
        dispatched.append(tool.name)
        return await real_execute(tool, arguments, context)

    monkeypatch.setattr(mcp_app.executor, "execute", spy_execute)

    async with _mcp_session(obs_only_token, monkeypatch) as session:
        listed_names = {tool.name for tool in (await session.list_tools()).tools}
        assert "search_traces" in listed_names
        assert "list_projects" in listed_names
        # Not in the short default list, and not offered by the search either.
        assert not (EVAL_WRITE_TOOLS & listed_names)
        assert not (OBSERVABILITY_WRITE_TOOLS & await findable_names(session))

        projects_result = await session.call_tool("list_projects", {})
        assert projects_result.isError is False, projects_result

        stub_trace_view = Mock(
            return_value=Response({"result": {"traces": [], "total": 0}})
        )
        stub_match = SimpleNamespace(func=stub_trace_view, args=(), kwargs={})
        with patch("mcp_server.api_executor.resolve", return_value=stub_match):
            traces_result = await session.call_tool("search_traces", {})
        assert traces_result.isError is False, traces_result
        assert dispatched == ["list_projects", "search_traces"]

        usage_before = await sync_to_async(
            MCPUsageRecord.objects.filter(session__user=member).count
        )()
        dispatched.clear()

        expected_details = {"required_scope": "observability_eval_writes"}
        with patch("mcp_server.rate_limiter.check_rate_limit") as mock_rate_limit:
            blocked_calls = [
                (
                    "update_eval_task",
                    {"eval_task_id": str(task.id), "edit_type": "fresh_run"},
                ),
                ("create_eval_task", {"name": "Blocked Task"}),
                ("create_eval_config", {"name": "Blocked Config"}),
                ("pause_eval_task", {"eval_task_id": str(task.id)}),
                ("resume_eval_task", {"eval_task_id": str(task.id)}),
            ]
            for tool_name, arguments in blocked_calls:
                result = await session.call_tool(tool_name, arguments)
                assert result.isError is True, (tool_name, result)
                err = result.structuredContent["error"]
                assert err["code"] == "FORBIDDEN", (tool_name, err)
                assert err["details"] == expected_details, (tool_name, err)

        mock_rate_limit.assert_not_called()
        assert dispatched == []
        usage_after = await sync_to_async(
            MCPUsageRecord.objects.filter(session__user=member).count
        )()
        assert usage_after == usage_before

    saved = await sync_to_async(EvalTask.no_workspace_objects.get)(pk=task.pk)
    assert saved.name == "Existing Online Eval Task"
    assert saved.status == EvalTaskStatus.PAUSED

    # Positive control: when the Member explicitly consents to the separate
    # observability_eval_writes scope, update_eval_task is listed and executes.
    with_writes_token = await sync_to_async(_run_direct_consent_and_token_flow)(
        ["observability", "observability_eval_writes"]
    )
    async with _mcp_session(with_writes_token, monkeypatch) as session:
        assert EVAL_WRITE_TOOLS <= await findable_names(session)
        with patch(
            "tracer.views.eval_task.start_eval_task_workflow_sync"
        ) as mock_start:
            rerun = await session.call_tool(
                "update_eval_task",
                {
                    "eval_task_id": str(task.id),
                    "edit_type": "fresh_run",
                    "name": "Consented Fresh Run",
                },
            )
        assert rerun.isError is False, rerun
        mock_start.assert_called_once()

    saved = await sync_to_async(EvalTask.no_workspace_objects.get)(pk=task.pk)
    assert saved.name == "Consented Fresh Run"
    assert saved.status == EvalTaskStatus.PENDING


@pytest.mark.django_db(transaction=True)
async def test_sdk_oauth_approve_flow_discloses_and_isolates_eval_writes(
    organization, workspace
):
    """Production SDK OAuth approval endpoints expose the split scope and
    issue an ``observability``-only token without eval writes."""
    await sync_to_async(cache.clear)()
    await sync_to_async(clear_workspace_context)()

    member = await sync_to_async(_create_write_member)(organization, workspace)
    request_id = f"req-{uuid.uuid4().hex}"
    client_id = f"sdk-client-{uuid.uuid4().hex[:8]}"
    redirect_uri = "http://localhost:3000/callback"
    await sync_to_async(cache.set)(
        f"{APPROVE_PREFIX}{request_id}",
        {
            "client_id": client_id,
            "client_name": "SDK MCP Client",
            "redirect_uri": redirect_uri,
            "redirect_uri_provided_explicitly": True,
            "code_challenge": "challenge-value",
            "scopes": ["observability"],
            "state": "sdk-state-1",
            "resource": None,
            "created_at": time.time(),
        },
        300,
    )

    def _approve_observability_only() -> str:
        anon = APIClient()
        info = anon.get("/mcp/oauth/approve-info/", {"request_id": request_id})
        assert info.status_code == 200, info.content
        _assert_consent_groups_for_observability(
            info.json()["result"]["available_groups"]
        )

        member_client = password_sign_in(member, workspace)
        approved = member_client.post(
            "/mcp/oauth/approve/",
            {
                "request_id": request_id,
                "approved": True,
                "selected_groups": ["observability"],
            },
            format="json",
        )
        assert approved.status_code == 200, approved.content
        redirect_url = approved.json()["result"]["redirect_url"]
        return parse_qs(urlparse(redirect_url).query)["code"][0]

    code = await sync_to_async(_approve_observability_only)()
    provider = FutureAGIOAuthProvider()
    client_info = OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl(redirect_uri)],
    )
    await provider.register_client(client_info)
    auth_code = await provider.load_authorization_code(client_info, code)
    assert auth_code is not None
    assert auth_code.scopes == ["observability"]

    token = await provider.exchange_authorization_code(client_info, auth_code)
    assert token.scope == "observability"
    payload = decrypt_oauth_token(token.access_token)
    assert payload is not None
    assert payload["scope"] == ["observability"]
