"""Connected Accounts analytics read with an API key bound to a workspace.

Request logs have no workspace, so a key bound to one reads its own user's calls
only, whatever that user's organization role. Every request signs in for real or
sends a real key pair, because a forced user carries no key for the view to check.
"""

from dataclasses import dataclass
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from accounts.models import Organization, OrgApiKey, User
from accounts.models.workspace import Workspace
from accounts.services.sos_service import start_sos_session
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.tests import mcp_oauth_helpers as h
from tfc.constants.levels import Level
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

URL = "/agentcc/account-pools/analytics/"


@dataclass
class Team:
    """An organization Admin or Owner and a colleague, with one call each."""

    organization: Organization
    workspace: Workspace
    reader: User
    role: str
    colleague: User
    own_call: str
    colleague_call: str


def _call(organization, person, name):
    """A call ``person`` made with their own gateway key and shared account."""
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gw-{name}",
        key_prefix=f"sk-{name}",
        key_hash=f"hash-{name}",
        name=f"Key of {name}",
    )
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        model="test-model",
        provider="test-provider",
        status_code=200,
        total_tokens=100,
        user_id=str(person.pk),
        api_key_id=f"gw-{name}",
        started_at=timezone.now(),
        metadata={
            "account_pool_id": f"acct-{name}",
            "account_pool_scope": "workspace_pool",
        },
    )
    return str(log.pk)


@pytest.fixture(params=["admin", "owner"])
def team(request):
    level = {"admin": Level.ADMIN, "owner": Level.OWNER}[request.param]
    organization = h.new_org("Account analytics readers")
    # The earliest user, so the organization's system key acts as this person.
    reader, _ = h.member(organization, name="Reader", level=level)
    colleague, _ = h.member(organization, name="Colleague")
    return Team(
        organization=organization,
        workspace=Workspace.no_workspace_objects.get(
            organization=organization, is_default=True
        ),
        reader=reader,
        role=request.param,
        colleague=colleague,
        own_call=_call(organization, reader, "reader"),
        colleague_call=_call(organization, colleague, "colleague"),
    )


@pytest.fixture(autouse=True)
def gateway():
    """A gateway that lists both shared accounts to any caller."""
    accounts = [
        {
            "id": f"acct-{name}",
            "label": f"Account of {name}",
            "provider": "test-provider",
            "scope": "workspace_pool",
        }
        for name in ("reader", "colleague")
    ]
    client = Mock()
    client.account_pools_request.return_value = (200, {"accounts": accounts})
    with patch(
        "agentcc.views.account_pool_analytics.gateway_client.get_gateway_client",
        return_value=client,
    ):
        yield client


def _key_client(team, *, workspace, key_type="user"):
    key = OrgApiKey.no_workspace_objects.create(
        name=f"{key_type} key",
        organization=team.organization,
        workspace=workspace,
        type=key_type,
        user=team.reader if key_type == "user" else None,
    )
    assert key.workspace_id == (workspace.pk if workspace else None)
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _bound_key(team):
    return _key_client(team, workspace=team.workspace)


def _session(team):
    return sign_in(team.reader, workspace=team.workspace)


def _support_session(team):
    access = start_sos_session(team.reader, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(team.organization.pk),
        HTTP_X_WORKSPACE_ID=str(team.workspace.pk),
    )
    return client


def _organization_key(team):
    return _key_client(team, workspace=None)


def _system_key(team):
    # Its workspace is a default, not a limit.
    return _key_client(team, workspace=team.workspace, key_type="system")


def _read(client, **params):
    response = client.get(URL, params)
    assert response.status_code == 200, response.content
    return response.json()


def _role_sent_to(gateway):
    gateway.account_pools_request.assert_called_once()
    return gateway.account_pools_request.call_args.kwargs["headers"]["X-User-Role"]


def test_a_workspace_bound_key_reads_only_its_own_users_calls(team, gateway):
    answer = _read(_bound_key(team))

    assert answer["summary"]["total_requests"] == 1
    assert answer["summary"]["unique_users"] == 1
    assert [row["id"] for row in answer["recent_logs"]] == [team.own_call]
    assert [row["email"] for row in answer["by_user"]] == [team.reader.email]
    assert [row["name"] for row in answer["by_api_key"]] == ["Key of reader"]
    assert [row["label"] for row in answer["by_account"]] == ["Account of reader"]
    body = str(answer)
    for hidden in (
        team.colleague_call,
        str(team.colleague.pk),
        team.colleague.email,
        "Colleague",
        "Key of colleague",
        "sk-colleague",
        "acct-colleague",
    ):
        assert hidden not in body
    assert _role_sent_to(gateway) == "member"


@pytest.mark.parametrize("parameter", ["user_id", "api_key_id", "account_pool_id"])
def test_a_workspace_bound_key_cannot_filter_to_a_colleagues_calls(team, parameter):
    value = {
        "user_id": str(team.colleague.pk),
        "api_key_id": "gw-colleague",
        "account_pool_id": "acct-colleague",
    }[parameter]

    answer = _read(_bound_key(team), **{parameter: value})

    assert answer["summary"]["total_requests"] == 0
    for table in ("by_account", "by_user", "by_api_key", "recent_logs"):
        assert answer[table] == []


@pytest.mark.parametrize(
    "client_for",
    [_session, _support_session, _organization_key, _system_key],
    ids=["session", "support-session", "organization-key", "system-key"],
)
def test_organization_wide_callers_read_every_call(team, gateway, client_for):
    answer = _read(client_for(team))

    assert answer["summary"]["total_requests"] == 2
    assert {row["id"] for row in answer["recent_logs"]} == {
        team.own_call,
        team.colleague_call,
    }
    assert {row["email"] for row in answer["by_user"]} == {
        team.reader.email,
        team.colleague.email,
    }
    assert {(row["name"], row["key_prefix"]) for row in answer["by_api_key"]} == {
        ("Key of reader", "sk-reader"),
        ("Key of colleague", "sk-colleague"),
    }
    assert {row["label"] for row in answer["by_account"]} == {
        "Account of reader",
        "Account of colleague",
    }
    assert _role_sent_to(gateway) == team.role
