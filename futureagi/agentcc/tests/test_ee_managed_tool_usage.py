"""T9: the service routes the EE Console reads managed tool usage and the
managed-tools switch from.

``GET /agentcc/managed-tools/usage/`` lists the org's managed tool calls of
one workspace, each row ``pending`` until a ledger hook says it is booked.
``GET /agentcc/managed-tools/settings/`` reads the org's ``tools.managed.enabled``
(default ON) and the workspace override. Both are EE service routes: only EE's
per-org service credential reaches them, behind the provisioning boundary.
Every key, secret and value here is generated at run time.
"""

import base64
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models import Organization, User
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.models.mcp_tool_call import AgentccToolCall
from agentcc.services import mcp_service_provisioning as provisioning
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

USAGE = "/agentcc/managed-tools/usage/"
SETTINGS = "/agentcc/managed-tools/settings/"
ROW_KEYS = {
    "occurred_at",
    "idempotency_key",
    "workspace_id",
    "capability",
    "vendor",
    "sku",
    "units",
    "unit",
    "cost_usd",
    "cost_source",
    "charge_state",
    "credential_type",
    "status",
}
OPTIONAL_KEYS = {"agent_run_id", "conversation_id", "deployment_id"}
T0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _enabled(settings, monkeypatch):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    # Issuing EE's credential is behind the 733 broker switch (cn22 task #7810
    # splits it); these routes only need an issued credential to authenticate.


def _org(name="T9 Org"):
    org = Organization.objects.create(name=name)
    owner = User.objects.create_user(
        email=f"t9-{secrets.token_hex(4)}@futureagi.com",
        password=secrets.token_urlsafe(16),
        name="T9 Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Engineering",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=workspace,
        role="workspace_admin",
        level=Level.OWNER,
        organization_membership=membership,
        is_active=True,
    )
    return org, owner, workspace


def _ee(org, owner):
    issued = provisioning.issue_credential(org, owner)
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=issued.credential.api_key, HTTP_X_SECRET_KEY=issued.secret
    )
    return client


def _bearer(person):
    access = AuthToken.objects.create(
        user=person,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message(
        {"user_id": str(person.id), "id": str(access.id)}
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def _key(org, workspace):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        gateway_key_id=f"gk-{secrets.token_hex(6)}",
        name="agent key",
        key_hash=secrets.token_hex(32),
    )


def _call(org, key, n, **fields):
    """One metered managed tool call, ``n`` seconds after T0."""
    event = fields.pop("event_id", f"evt-{secrets.token_hex(6)}")
    values = {
        "organization": org,
        "event_id": event,
        "tool_call_id": event,
        "api_key_id": key.gateway_key_id,
        "started_at": T0 + timedelta(seconds=n),
        "server_id": "exa",
        "tool": "search",
        "billing_mode": "managed",
        "credential_type": "managed",
        "billed_cost_micros": 12_500,
        "upstream_cost_micros": 10_000,
        "cost_source": "price_table",
    }
    values.update(fields)
    return AgentccToolCall.objects.create(**values)


def _usage(client, workspace, **query):
    query = {"workspace": str(workspace.pk), **query}
    return client.get(USAGE, query)


# --- Auth -------------------------------------------------------------------


@pytest.mark.parametrize("url", [USAGE, SETTINGS])
def test_no_credential_is_401(url):
    org, owner, workspace = _org()
    response = APIClient().get(url, {"workspace": str(workspace.pk)})
    assert response.status_code == 401


@pytest.mark.parametrize("url", [USAGE, SETTINGS])
def test_a_person_session_is_403(url):
    org, owner, workspace = _org()
    response = _bearer(owner).get(url, {"workspace": str(workspace.pk)})
    assert response.status_code == 403


@pytest.mark.parametrize("url", [USAGE, SETTINGS])
def test_another_orgs_workspace_is_404(url):
    org, owner, workspace = _org("A")
    _, _, other_workspace = _org("B")
    response = _ee(org, owner).get(url, {"workspace": str(other_workspace.pk)})
    assert response.status_code == 404


@pytest.mark.parametrize("url", [USAGE, SETTINGS])
def test_a_malformed_workspace_is_400(url):
    org, owner, _ = _org()
    client = _ee(org, owner)
    assert client.get(url, {"workspace": "nope"}).status_code == 400
    assert client.get(url).status_code == 400


def test_the_routes_are_dark_while_provisioning_is_off(settings):
    org, owner, workspace = _org()
    client = _ee(org, owner)
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    for url in (USAGE, SETTINGS):
        assert client.get(url, {"workspace": str(workspace.pk)}).status_code == 503


def test_only_a_get_is_allowed_on_usage():
    org, owner, workspace = _org()
    response = _ee(org, owner).post(USAGE + f"?workspace={workspace.pk}", {})
    assert response.status_code == 405


# --- Usage rows -------------------------------------------------------------


def test_a_row_has_exactly_the_contract_keys():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    _call(
        org,
        key,
        1,
        event_id="evt-1",
        agent_run_id="run-1",
        session_id="conv-1",
    )
    _call(org, key, 2, event_id="evt-2")
    body = _usage(_ee(org, owner), workspace).json()
    rows = body["result"]["results"]
    assert [r["idempotency_key"] for r in rows] == ["evt-1", "evt-2"]
    assert set(rows[0]) == ROW_KEYS | {"agent_run_id", "conversation_id"}
    assert set(rows[1]) == ROW_KEYS
    assert rows[0]["agent_run_id"] == "run-1"
    assert rows[0]["conversation_id"] == "conv-1"
    assert rows[0]["workspace_id"] == str(workspace.pk)
    assert rows[0]["capability"] == "search"
    assert rows[0]["vendor"] == "exa"
    assert rows[0]["cost_usd"] == "0.012500"
    assert rows[0]["cost_source"] == "price_table"
    assert rows[0]["charge_state"] == "priced"
    assert rows[0]["credential_type"] == "managed"
    assert rows[0]["occurred_at"].startswith("2026-11-01T12:00:01")
    assert OPTIONAL_KEYS >= set(rows[0]) - ROW_KEYS


def test_a_row_carries_no_key_payload_or_query_string():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    planted = f"planted-{secrets.token_hex(8)}"
    _call(
        org,
        key,
        1,
        arguments={"q": planted},
        result={"hit": planted},
        error_message=planted,
        content_mode="full",
        evidence={"account_label": planted},
        session_hash=planted,
    )
    text = _usage(_ee(org, owner), workspace).content.decode()
    assert planted not in text
    assert key.gateway_key_id not in text
    assert key.key_hash not in text


def test_every_row_is_pending_by_default():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    for n in range(3):
        _call(org, key, n)
    rows = _usage(_ee(org, owner), workspace).json()["result"]["results"]
    assert [r["status"] for r in rows] == ["pending"] * 3


def test_a_row_is_booked_when_the_ledger_hook_says_so(monkeypatch):
    org, owner, workspace = _org()
    key = _key(org, workspace)
    _call(org, key, 1, event_id="evt-a")
    _call(org, key, 2, event_id="evt-b")
    seen = []

    def hook(keys):
        seen.append(set(keys))
        return {"evt-b"}

    from agentcc.services import managed_tool_usage

    monkeypatch.setattr(managed_tool_usage, "is_booked", hook)
    rows = _usage(_ee(org, owner), workspace).json()["result"]["results"]
    assert {r["idempotency_key"]: r["status"] for r in rows} == {
        "evt-a": "pending",
        "evt-b": "booked",
    }
    assert seen == [{"evt-a", "evt-b"}]


def test_the_default_hook_books_nothing():
    from agentcc.services import managed_tool_usage

    assert managed_tool_usage.is_booked({"evt-a", "evt-b"}) == set()


def test_charge_state_and_credential_type():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    _call(org, key, 1, event_id="priced")
    _call(org, key, 2, event_id="unknown", cost_source="unpriced", billed_cost_micros=0)
    _call(
        org,
        key,
        3,
        event_id="byo",
        credential_type="byok",
        billed_cost_micros=0,
        upstream_cost_micros=0,
        cost_source="",
    )
    rows = {
        r["idempotency_key"]: r
        for r in _usage(_ee(org, owner), workspace).json()["result"]["results"]
    }
    assert rows["priced"]["charge_state"] == "priced"
    assert rows["unknown"]["charge_state"] == "price_unknown"
    assert rows["byo"]["charge_state"] == "byo"
    assert rows["byo"]["credential_type"] == "byok"


def test_only_this_workspaces_managed_calls_are_listed():
    org, owner, workspace = _org()
    other = Workspace.no_workspace_objects.create(
        name="Other", organization=org, is_active=True, created_by=owner
    )
    mine, theirs = _key(org, workspace), _key(org, other)
    _call(org, mine, 1, event_id="mine")
    _call(org, theirs, 2, event_id="other-workspace")
    _call(org, mine, 3, event_id="not-managed", billing_mode="byok")
    stranger_org, stranger_owner, stranger_ws = _org("B")
    _call(stranger_org, _key(stranger_org, stranger_ws), 4, event_id="other-org")
    rows = _usage(_ee(org, owner), workspace).json()["result"]["results"]
    assert [r["idempotency_key"] for r in rows] == ["mine"]


def test_the_window_is_from_inclusive_to_exclusive():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    for n in range(5):
        _call(org, key, n, event_id=f"e{n}")
    client = _ee(org, owner)
    rows = _usage(
        client,
        workspace,
        **{
            "from": (T0 + timedelta(seconds=1)).isoformat(),
            "to": (T0 + timedelta(seconds=4)).isoformat(),
        },
    ).json()["result"]["results"]
    assert [r["idempotency_key"] for r in rows] == ["e1", "e2", "e3"]
    assert _usage(client, workspace, **{"from": "yesterday"}).status_code == 400
    assert _usage(client, workspace, to="2026-13-45").status_code == 400


def test_paging_is_stable_over_equal_timestamps_and_new_rows():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    for n in range(5):  # five rows share one instant: event_id breaks the tie
        _call(org, key, 0, event_id=f"same-{n}")
    _call(org, key, 1, event_id="later")
    client = _ee(org, owner)
    seen, cursor = [], None
    for page in range(10):
        query = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        result = _usage(client, workspace, **query).json()["result"]
        seen += [r["idempotency_key"] for r in result["results"]]
        if page == 0:  # a row arriving mid-walk is neither repeated nor lost
            _call(org, key, 2, event_id="arrived-late")
        cursor = result["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"same-{n}" for n in range(5)] + ["later", "arrived-late"]
    assert len(seen) == len(set(seen))


def test_the_cursor_is_opaque_and_a_bad_one_is_400():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    for n in range(3):
        _call(org, key, n)
    client = _ee(org, owner)
    cursor = _usage(client, workspace, limit=1).json()["result"]["next_cursor"]
    assert cursor and "evt-" not in cursor and "2026" not in cursor
    for bad in ("x", "!!!", base64.urlsafe_b64encode(b"{}").decode(), cursor + "A"):
        assert _usage(client, workspace, cursor=bad).status_code == 400


@pytest.mark.parametrize("limit", ["0", "201", "-1", "x", "1.5", ""])
def test_limit_outside_1_to_200_is_400(limit):
    org, owner, workspace = _org()
    assert _usage(_ee(org, owner), workspace, limit=limit).status_code == 400


def test_limit_bounds_are_accepted():
    org, owner, workspace = _org()
    key = _key(org, workspace)
    for n in range(3):
        _call(org, key, n)
    client = _ee(org, owner)
    assert len(_usage(client, workspace, limit=1).json()["result"]["results"]) == 1
    assert _usage(client, workspace, limit=200).status_code == 200


# --- Settings ---------------------------------------------------------------


def _config(org, tools):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, tools=tools
    )


def test_settings_default_to_on():
    org, owner, workspace = _org()
    result = (
        _ee(org, owner).get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    )
    assert result == {
        "workspace_id": str(workspace.pk),
        "org_enabled": True,
        "workspace_override": None,
        "enabled": True,
    }


def test_settings_default_to_on_with_a_config_that_names_nothing():
    org, owner, workspace = _org()
    _config(org, {"capabilities": {"search": {"enabled": True}}})
    result = (
        _ee(org, owner).get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    )
    assert result["org_enabled"] is True and result["enabled"] is True


def test_the_org_switch_and_the_workspace_override():
    org, owner, workspace = _org()
    other = Workspace.no_workspace_objects.create(
        name="Other", organization=org, is_active=True, created_by=owner
    )
    _config(
        org,
        {"managed": {"enabled": False, "workspaces": {str(other.pk): True}}},
    )
    client = _ee(org, owner)
    mine = client.get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    assert (mine["org_enabled"], mine["workspace_override"], mine["enabled"]) == (
        False,
        None,
        False,
    )
    theirs = client.get(SETTINGS, {"workspace": str(other.pk)}).json()["result"]
    assert (theirs["org_enabled"], theirs["workspace_override"], theirs["enabled"]) == (
        False,
        True,
        True,
    )


def test_a_workspace_override_can_turn_it_off():
    org, owner, workspace = _org()
    _config(org, {"managed": {"workspaces": {str(workspace.pk): False}}})
    result = (
        _ee(org, owner).get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    )
    assert (result["org_enabled"], result["enabled"]) == (True, False)


def test_a_write_is_refused_without_the_admin_attestation():
    org, owner, workspace = _org()
    client = _ee(org, owner)
    before = AgentccOrgConfig.no_workspace_objects.filter(organization=org).count()
    response = client.put(
        SETTINGS + f"?workspace={workspace.pk}",
        {"enabled": False},
        format="json",
    )
    assert response.status_code == 403
    assert response.json()["code"] == "admin_attestation_required"
    assert AgentccOrgConfig.no_workspace_objects.filter(organization=org).count() == (
        before
    )
    result = client.get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    assert result["enabled"] is True
