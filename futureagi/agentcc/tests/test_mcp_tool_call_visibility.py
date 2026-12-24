"""Who reads whose MCP tool calls: a row can hold a call's arguments and result."""

import csv
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccToolCall
from agentcc.views.mcp_tool_calls import (
    MCPToolCallDetailView,
    MCPToolCallExportView,
    MCPToolCallListView,
)
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

LIST_URL = "/agentcc/mcp/tool-calls/"


def _person(org, slug, level):
    user = User.objects.create_user(
        email=f"{slug}@example.com", password="test-password-123", organization=org
    )
    OrganizationMembership.objects.create(organization=org, user=user, level=level)
    return user


def _call(org, event_id, user_id):
    return AgentccToolCall.objects.create(
        organization=org,
        event_id=event_id,
        tool_call_id=f"tc-{event_id}",
        user_id=user_id,
        server_id="srv-1",
        tool=f"tool-{event_id}",
        outcome="success",
        dispatched=True,
        content_mode="full",
        arguments={"query": f"arguments of {event_id}"},
        result={"text": f"result of {event_id}"},
        started_at=datetime.now(UTC),
    )


@pytest.fixture
def calls():
    org = Organization.objects.create(name="Org tool call visibility")
    member = _person(org, "tcv-member", Level.MEMBER)
    colleague = _person(org, "tcv-colleague", Level.MEMBER)
    return SimpleNamespace(
        org=org,
        member=member,
        own=_call(org, "own", str(member.pk)),
        colleagues=_call(org, "colleague", str(colleague.pk)),
        # A key that acts for no person carries the platform's marker instead.
        service=_call(org, "service", f"platform:{org.pk}"),
    )


def _get(view, org, user, query="", *, org_api_key=None, **kwargs):
    request = APIRequestFactory().get(f"{LIST_URL}{query}")
    request.organization = org
    if org_api_key is not None:
        request.org_api_key = org_api_key
    force_authenticate(request, user=user)
    return view.as_view()(request, **kwargs)


def _listed(calls, user, query="", **kwargs):
    response = _get(MCPToolCallListView, calls.org, user, query, **kwargs)
    assert response.status_code == 200
    return {row["id"] for row in response.data["results"]}


@pytest.mark.parametrize("level", [Level.VIEWER, Level.MEMBER])
def test_a_member_lists_and_opens_only_their_own_calls(calls, level):
    OrganizationMembership.objects.filter(
        organization=calls.org, user=calls.member
    ).update(level=level)

    assert _listed(calls, calls.member) == {calls.own.pk}
    # Naming a colleague in the filter does not widen the read.
    colleague = calls.colleagues.user_id
    assert _listed(calls, calls.member, f"?user_id={colleague}") == set()

    own = _get(MCPToolCallDetailView, calls.org, calls.member, pk=calls.own.pk)
    assert own.status_code == 200
    assert own.data["result"]["arguments"] == {"query": "arguments of own"}
    for other in (calls.colleagues, calls.service):
        refused = _get(MCPToolCallDetailView, calls.org, calls.member, pk=other.pk)
        assert refused.status_code == 404


def test_a_member_exports_only_their_own_calls(calls):
    with patch(
        "agentcc.services.mcp_tool_call_export.audit.log_audit", return_value=object()
    ) as log_audit:
        response = _get(MCPToolCallExportView, calls.org, calls.member)
        body = b"".join(response.streaming_content).decode()
    assert response.status_code == 200
    assert [row["tool"] for row in csv.DictReader(io.StringIO(body))] == ["tool-own"]
    # The audited count is of the rows the member was given.
    assert log_audit.call_args.kwargs["metadata"]["row_count"] == 1


@pytest.mark.parametrize("level", [Level.ADMIN, Level.OWNER])
def test_an_admin_or_owner_reads_every_call(calls, level):
    admin = _person(calls.org, "tcv-admin", level)
    everything = {calls.own.pk, calls.colleagues.pk, calls.service.pk}

    assert _listed(calls, admin) == everything
    for row in (calls.own, calls.colleagues, calls.service):
        opened = _get(MCPToolCallDetailView, calls.org, admin, pk=row.pk)
        assert opened.status_code == 200
        assert opened.data["result"]["arguments"] == row.arguments


def test_a_workspace_bound_key_does_not_read_with_its_owners_role(calls):
    admin = _person(calls.org, "tcv-key-admin", Level.ADMIN)
    admins = _call(calls.org, "admins", str(admin.pk))
    bound = SimpleNamespace(type="user", workspace_id="ws-1")

    assert _listed(calls, admin, org_api_key=bound) == {admins.pk}
    refused = _get(
        MCPToolCallDetailView,
        calls.org,
        admin,
        org_api_key=bound,
        pk=calls.colleagues.pk,
    )
    assert refused.status_code == 404

    # An organization-wide key keeps its owner's reading right.
    for wide in (
        SimpleNamespace(type="user", workspace_id=None),
        SimpleNamespace(type="system", workspace_id="ws-1"),
    ):
        assert calls.colleagues.pk in _listed(calls, admin, org_api_key=wide)
