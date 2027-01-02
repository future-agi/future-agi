"""Managed tool usage and settings with a workspace-bound API key.

Every request authenticates with a real key pair or access token, because a
forced user carries no key for the views to check.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from accounts.services.token_service import issue_tokens
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from agentcc.models import AgentccAPIKey, AgentccOrgConfig, AgentccToolCall
from agentcc.tests.test_managed_credits_key_scope import SIGN_IN
from tfc.constants.levels import Level
from tfc.permissions.rbac import BOUND_KEY_OTHER_WORKSPACE

pytestmark = pytest.mark.django_db

USAGE_URL = "/agentcc/managed-tools/usage/"
SETTINGS_URL = "/agentcc/managed-tools/settings/"

OWN_EVENT = "evt-own-workspace"
OTHER_EVENT = "evt-other-workspace"
OTHER_COST = "0.007000"

SPELLINGS: dict[str, Callable[[UUID], str]] = {
    "canonical": str,
    "uppercase": lambda pk: str(pk).upper(),
    "dashless": lambda pk: pk.hex,
}
any_spelling = pytest.mark.parametrize("spell", SPELLINGS.values(), ids=list(SPELLINGS))


@dataclass
class Tenant:
    """An Admin, and a Member with a seat in both workspaces of one organization.

    ``member_key`` and ``admin_key`` are bound to ``own``.
    """

    organization: Organization
    admin: User
    own: Workspace
    other: Workspace
    member_key: OrgApiKey
    admin_key: OrgApiKey


def _seat(user: User, workspace: Workspace) -> None:
    create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )


def _add_workspace(organization: Organization, creator: User, name: str) -> Workspace:
    workspace: Workspace = Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=creator,
        is_active=True,
        is_default=False,
    )
    return workspace


def _add_key(tenant_key: OrgApiKey, *, key_type: str, user: User | None) -> OrgApiKey:
    """Another key of the organization and workspace of ``tenant_key``."""
    key: OrgApiKey = OrgApiKey.no_workspace_objects.create(
        name=f"Second {key_type} key",
        organization=tenant_key.organization,
        workspace=tenant_key.workspace,
        type=key_type,
        user=user,
    )
    return key


def _record_call(workspace: Workspace, event_id: str, cost_micros: int) -> None:
    gateway_key = AgentccAPIKey.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        name=f"key-{event_id}",
        key_prefix="sk-t",
        key_hash=f"hash-{uuid4().hex}",
        gateway_key_id=f"gw-{event_id}",
    )
    AgentccToolCall.objects.create(
        organization=workspace.organization,
        event_id=event_id,
        tool_call_id=f"tc-{event_id}",
        api_key_id=gateway_key.gateway_key_id,
        server_id="exa",
        tool="web_search",
        billing_mode=AgentccToolCall.BillingMode.MANAGED,
        credential_type="managed",
        billed_cost_micros=cost_micros,
        cost_source="price_card",
        started_at=datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC),
    )


@pytest.fixture
def tenant() -> Tenant:
    organization = make_organization()
    # The earliest user, so the organization's system key acts as this Admin.
    admin = add_user(organization, level=Level.ADMIN, days_old=1)
    member = add_user(organization, level=Level.MEMBER)
    member_key = make_key(organization, admin, key_type="user", user=member)
    own = member_key.workspace
    assert own is not None
    other = _add_workspace(organization, admin, "Second workspace")
    _seat(member, own)
    _seat(member, other)
    _record_call(own, OWN_EVENT, 4_000)
    _record_call(other, OTHER_EVENT, 7_000)
    return Tenant(
        organization=organization,
        admin=admin,
        own=own,
        other=other,
        member_key=member_key,
        admin_key=_add_key(member_key, key_type="user", user=admin),
    )


def _key_client(key: OrgApiKey) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _session_client(user: User) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return client


def _config_versions(organization: Organization) -> list[tuple]:
    return list(
        AgentccOrgConfig.no_workspace_objects.filter(organization=organization)
        .order_by("version")
        .values_list("pk", "version", "is_active", "tools")
    )


def _managed_switch(organization: Organization) -> dict:
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    managed: dict = config.tools["managed"]
    return managed


def _assert_refused(
    response, other: Workspace, detail: str = BOUND_KEY_OTHER_WORKSPACE
) -> None:
    assert response.status_code == 403, response.content
    assert response.json()["code"] == "permission_denied"
    assert response.json()["detail"] == detail
    body = response.content.decode().lower()
    for leaked in (str(other.pk), other.pk.hex, other.name.lower()):
        assert leaked not in body
    assert OTHER_EVENT not in body
    assert OTHER_COST not in body


@any_spelling
@pytest.mark.parametrize("url", [USAGE_URL, SETTINGS_URL], ids=["usage", "settings"])
def test_bound_key_cannot_read_another_workspace(tenant, url, spell):
    # The key's user has a seat there, so only the key's binding refuses it.
    assert tenant.member_key.user.can_access_workspace(tenant.other)

    response = _key_client(tenant.member_key).get(
        url, {"workspace": spell(tenant.other.pk)}
    )

    _assert_refused(response, tenant.other)


@any_spelling
def test_bound_key_reads_its_own_workspace_in_any_uuid_spelling(tenant, spell):
    client = _key_client(tenant.member_key)
    query = {"workspace": spell(tenant.own.pk)}

    usage = client.get(USAGE_URL, query)
    settings = client.get(SETTINGS_URL, query)

    assert usage.status_code == 200, usage.content
    assert [r["idempotency_key"] for r in usage.json()["results"]] == [OWN_EVENT]
    assert settings.status_code == 200, settings.content
    assert settings.json()["workspace_id"] == str(tenant.own.pk)


def test_bound_key_without_the_parameter_reads_its_own_workspace(tenant):
    client = _key_client(tenant.member_key)

    usage = client.get(USAGE_URL)
    settings = client.get(SETTINGS_URL)

    assert usage.status_code == 200, usage.content
    assert [r["idempotency_key"] for r in usage.json()["results"]] == [OWN_EVENT]
    assert settings.status_code == 200, settings.content
    assert settings.json()["workspace_id"] == str(tenant.own.pk)


@pytest.mark.parametrize("url", [USAGE_URL, SETTINGS_URL], ids=["usage", "settings"])
def test_workspace_the_keys_user_cannot_access_stays_not_found(tenant, url):
    unseated = _add_workspace(tenant.organization, tenant.admin, "Third workspace")

    response = _key_client(tenant.member_key).get(url, {"workspace": str(unseated.pk)})

    assert response.status_code == 404, response.content
    assert BOUND_KEY_OTHER_WORKSPACE not in response.content.decode()


@any_spelling
@pytest.mark.parametrize(
    "change",
    [
        {"workspace_override": False},
        {"enabled": False, "workspace_override": False},
        {"enabled": False},
    ],
    ids=["override", "both", "enabled"],
)
def test_bound_admin_key_cannot_change_any_workspace(tenant, change, spell):
    client = _key_client(tenant.admin_key)
    saved = _session_client(tenant.admin).put(
        f"{SETTINGS_URL}?workspace={tenant.own.pk}",
        {"workspace_override": True},
        format="json",
    )
    assert saved.status_code == 200, saved.content
    before = _config_versions(tenant.organization)
    assert len(before) == 1

    for target in (tenant.own, tenant.other):
        response = client.put(
            f"{SETTINGS_URL}?workspace={spell(target.pk)}", change, format="json"
        )
        _assert_refused(response, target, SIGN_IN)
        assert _config_versions(tenant.organization) == before


def test_signed_in_admin_changes_workspace_and_organization(tenant):
    response = _session_client(tenant.admin).put(
        f"{SETTINGS_URL}?workspace={tenant.own.pk}",
        {"enabled": False, "workspace_override": True},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert response.json() == {
        "workspace_id": str(tenant.own.pk),
        "org_enabled": False,
        "workspace_override": True,
        "enabled": True,
    }
    switch = _managed_switch(tenant.organization)
    assert switch["enabled"] is False
    assert switch["workspaces"] == {str(tenant.own.pk): True}


def _system_key_client(tenant: Tenant) -> APIClient:
    return _key_client(_add_key(tenant.admin_key, key_type="system", user=None))


def _unbound_key_client(tenant: Tenant) -> APIClient:
    key = tenant.admin_key
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()
    assert key.workspace_id is None
    return _key_client(key)


def _signed_in_client(tenant: Tenant) -> APIClient:
    return _session_client(tenant.admin)


@pytest.mark.parametrize(
    "make_client",
    [_system_key_client, _unbound_key_client, _signed_in_client],
    ids=["system-key", "unbound-key", "signed-in"],
)
def test_callers_without_a_bound_key_use_any_workspace(tenant, make_client):
    client = make_client(tenant)
    query = {"workspace": str(tenant.other.pk)}

    usage = client.get(USAGE_URL, query)
    changed = client.put(
        f"{SETTINGS_URL}?workspace={tenant.other.pk}",
        {"workspace_override": False},
        format="json",
    )
    settings = client.get(SETTINGS_URL, query)

    assert usage.status_code == 200, usage.content
    rows = usage.json()["results"]
    assert [(r["idempotency_key"], r["cost_usd"]) for r in rows] == [
        (OTHER_EVENT, OTHER_COST)
    ]
    assert changed.status_code == 200, changed.content
    assert _managed_switch(tenant.organization)["workspaces"] == {
        str(tenant.other.pk): False
    }
    assert settings.status_code == 200, settings.content
    assert settings.json()["workspace_id"] == str(tenant.other.pk)
    assert settings.json()["workspace_override"] is False
