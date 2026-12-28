"""Tool calls read through a real sign-in and a real API key, from any workspace.

A tool call row has no workspace, so the workspace a person selected, or the
one a key is bound to, must not decide whose calls they read.
"""

import csv
import io
from datetime import UTC, datetime

import pytest

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccToolCall
from agentcc.tests import mcp_oauth_helpers as h
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

CALLS = "/agentcc/mcp/tool-calls/"
ANALYTICS = "/agentcc/mcp/analytics/"


def _call(org, event_id, user):
    return AgentccToolCall.objects.create(
        organization=org,
        event_id=event_id,
        tool_call_id=f"tc-{event_id}",
        user_id=str(user.pk),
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
def org():
    return h.new_org("Tool call readers")


@pytest.fixture
def other_workspace(org):
    return Workspace.no_workspace_objects.create(
        name="Another workspace", organization=org, is_default=False
    )


def _person(org, workspace, name, level):
    """A person of ``org`` who belongs only to ``workspace``."""
    person, _ = h.member(org, name=name, level=level)
    memberships = WorkspaceMembership.no_workspace_objects.filter(user=person)
    organization_membership = memberships.get().organization_membership
    memberships.delete()
    WorkspaceMembership.no_workspace_objects.create(
        user=person,
        workspace=workspace,
        organization_membership=organization_membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    return person


def _listed(client):
    response = client.get(CALLS)
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()["results"]}


def _exported(client):
    response = client.get(f"{CALLS}export/")
    assert response.status_code == 200, response.content
    body = b"".join(response.streaming_content).decode()
    return {row["tool"] for row in csv.DictReader(io.StringIO(body))}


def _counted(client):
    response = client.get(ANALYTICS, {"range": "24h"})
    assert response.status_code == 200, response.content
    return response.json()["summary"]["total_calls"]


@pytest.mark.parametrize("level", [Level.VIEWER, Level.MEMBER])
def test_a_person_of_another_workspace_reads_only_their_own_calls(
    org, other_workspace, level
):
    admin, _ = h.member(org, name="Admin", level=Level.ADMIN)
    reader = _person(org, other_workspace, "Reader", level)
    own, admins = _call(org, "own", reader), _call(org, "admins", admin)
    client = sign_in(reader, workspace=other_workspace)

    assert _listed(client) == {own.pk}
    assert _exported(client) == {"tool-own"}
    assert _counted(client) == 1
    opened = client.get(f"{CALLS}{own.pk}/")
    assert opened.json()["result"]["arguments"] == {"query": "arguments of own"}
    assert client.get(f"{CALLS}{admins.pk}/").status_code == 404


@pytest.mark.parametrize("level", [Level.ADMIN, Level.OWNER])
def test_an_admin_reads_every_call_from_any_workspace(org, other_workspace, level):
    colleague, _ = h.member(org, name="Colleague")
    admin = _person(org, other_workspace, "Admin", level)
    own, colleagues = _call(org, "own", admin), _call(org, "colleagues", colleague)
    client = sign_in(admin, workspace=other_workspace)

    assert _listed(client) == {own.pk, colleagues.pk}
    assert _exported(client) == {"tool-own", "tool-colleagues"}
    assert _counted(client) == 2
    opened = client.get(f"{CALLS}{colleagues.pk}/")
    assert opened.json()["result"]["result"] == {"text": "result of colleagues"}


def test_a_workspace_key_of_an_admin_reads_only_the_admins_calls(org, other_workspace):
    colleague, _ = h.member(org, name="Colleague")
    admin = _person(org, other_workspace, "Admin", Level.ADMIN)
    own, colleagues = _call(org, "own", admin), _call(org, "colleagues", colleague)
    key = OrgApiKey.no_workspace_objects.create(
        name="admin-key",
        organization=org,
        workspace=other_workspace,
        type="user",
        user=admin,
        enabled=True,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    assert _listed(client) == {own.pk}
    assert _exported(client) == {"tool-own"}
    assert _counted(client) == 1
    assert client.get(f"{CALLS}{colleagues.pk}/").status_code == 404
