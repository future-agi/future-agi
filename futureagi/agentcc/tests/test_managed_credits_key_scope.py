"""Credential scope for credits, auto-reload, managed models and agent-key budgets."""

from typing import Any
from unittest.mock import patch

import pytest
from django.urls import resolve
from rest_framework.response import Response

from accounts.models import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models import (
    AgentccEEWorkspacePolicy,
    AgentccOrgConfig,
    AgentccRoutingPolicy,
)
from agentcc.permissions import GATEWAY_ADMIN_MESSAGE, check_managed_tools_access
from agentcc.tests.test_mcp_credentials_support_session import _support_client
from tfc.constants.levels import Level
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

SIGN_IN = "Sign in as an organization Owner or Admin."
CREDITS = "/agentcc/managed-credits/"
CREDIT_ROUTES = (
    ("get", ""),
    ("get", "settings/"),
    ("patch", "settings/"),
    ("put", "settings/"),
    ("post", "checkout/"),
    ("get", "checkout/cs_test_" + "a" * 24 + "/"),
    ("get", "entries/?format=json"),
    ("get", "entries/?format=csv"),
    ("get", "statement/?month=2026-01&format=json"),
    ("get", "statement/?month=2026-01&format=csv"),
    ("post", "auto-reload/trigger/"),
)
BUDGET = {"budget_usd": "42.50", "budget_period": "weekly"}
GATEWAY = "/agentcc/gateways/default/"
UPDATE = f"{GATEWAY}update-config/"
CONFIGS = "/agentcc/org-configs/"
POLICIES = "/agentcc/routing-policies/"
DENIED_TOOL_CALLERS = ("workspace", "bound-mcp", "unbound-mcp", "member", "support")
TOOL_FIELDS = ("managed_tools", "managedTools")
ROLLOUT: dict[str, Any] = {
    "version": "candidate",
    "percent": 100,
    "sticky_by": "request",
    "routing": {},
}
STORED = {"enabled": False, "topup": {"min_usd": 25}}
MANAGED = {"enabled": True, "topup": {"min_usd": 33}}


def _participant(workspace, level):
    # Even an organization Viewer has a writable seat here, so the view decides.
    seat = Level.WORKSPACE_ADMIN if level == Level.ADMIN else Level.WORKSPACE_MEMBER
    return _make_workspace_user(
        workspace.organization,
        workspace,
        prefix="credit-scope",
        org_role=Level.LEVEL_TO_ORG_STRING[level],
        org_level=level,
        ws_role=Level.to_ws_role(seat),
        ws_level=seat,
    )


@pytest.fixture(params=[Level.OWNER, Level.ADMIN], ids=["owner", "admin"])
def admin(request, user, workspace):
    if request.param == Level.OWNER:
        return user
    return _participant(workspace, Level.ADMIN)


@pytest.fixture
def policy_url(settings, workspace):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    return f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-key-policy/"


def _key_client(person, workspace, *, kind="user", bound=True):
    key = OrgApiKey.no_workspace_objects.create(
        organization=workspace.organization, workspace=workspace, type=kind, user=person
    )
    if not bound:
        # Clear the binding after save, keeping the same workspace selected.
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
        key.refresh_from_db()
    assert key.workspace_id == (workspace.pk if bound else None)
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )
    return client


def _dispatch(client, method, url, *, action=None):
    """Run real authentication and permissions without billing or gateway I/O."""
    if method == "patch":
        # Settings has no PATCH handler. Permissions run before the real 405.
        return client.patch(url, {}, format="json")

    callback = resolve(url.partition("?")[0]).func
    view = getattr(callback, "cls", None)
    assert view is not None
    stub = Response(status=204)
    with patch.object(view, action or method, return_value=stub) as body:
        response = getattr(client, method)(url)
    if response.status_code == 403:
        body.assert_not_called()
    else:
        body.assert_called_once()
    return response


def _assert_refused(response, detail, code=None):
    assert response.status_code == 403, response.content
    assert response.json()["detail"] == detail
    if code is not None:
        assert response.json()["code"] == code


def _assert_denied(client, workspace, policy_url, detail, code=None):
    for method, suffix in CREDIT_ROUTES:
        response = _dispatch(client, method, CREDITS + suffix)
        _assert_refused(response, detail, code)

    _assert_refused(client.get(policy_url), detail, code)
    update = client.put(policy_url, BUDGET, format="json")
    _assert_refused(update, detail, code)
    assert not AgentccEEWorkspacePolicy.objects.filter(workspace=workspace).exists()


def test_workspace_key_cannot_access_credits_or_budget(admin, workspace, policy_url):
    client = _key_client(admin, workspace)
    _assert_denied(client, workspace, policy_url, SIGN_IN)


@pytest.mark.parametrize("bound", [True, False], ids=["workspace", "unbound"])
def test_mcp_key_cannot_access_credits_or_budget(admin, workspace, policy_url, bound):
    client = _key_client(admin, workspace, kind="mcp", bound=bound)
    # Unbound keys reach the dedicated MCP check.
    code = None if bound else "mcp_key_route_refused"
    _assert_denied(client, workspace, policy_url, SIGN_IN, code)


@pytest.mark.parametrize("level", [Level.MEMBER, Level.VIEWER])
def test_credit_and_budget_access_requires_admin(workspace, policy_url, level):
    client = sign_in(_participant(workspace, level), workspace=workspace)
    _assert_denied(client, workspace, policy_url, GATEWAY_ADMIN_MESSAGE)


def test_support_cannot_change_credits_or_budget(admin, workspace, policy_url):
    client = _support_client(admin, workspace)
    for method, suffix in CREDIT_ROUTES:
        if method != "get":
            response = _dispatch(client, method, CREDITS + suffix)
            _assert_refused(response, RefusesSupportSession.message, "support_session")

    assert client.get(policy_url).status_code == 200
    update = client.put(policy_url, BUDGET, format="json")
    _assert_refused(update, RefusesSupportSession.message, "support_session")
    assert not AgentccEEWorkspacePolicy.objects.filter(workspace=workspace).exists()


@pytest.mark.parametrize("credential", ["session", "organization-key"])
def test_admin_can_manage_credits_and_budget(admin, workspace, policy_url, credential):
    if credential == "session":
        client = sign_in(admin, workspace=workspace)
    else:
        client = _key_client(admin, workspace, bound=False)

    for method, suffix in CREDIT_ROUTES:
        response = _dispatch(client, method, CREDITS + suffix)
        assert response.status_code == (405 if method == "patch" else 204), suffix

    read = client.get(policy_url)
    assert read.status_code == 200, read.content
    assert read.json()["result"]["default"] is True
    update = client.put(policy_url, BUDGET, format="json")
    assert update.status_code == 200, update.content
    assert update.json()["result"]["budget_usd"] == BUDGET["budget_usd"]
    row = AgentccEEWorkspacePolicy.objects.get(workspace=workspace)
    assert row.updated_by_id == admin.pk
    assert row.budget_period == BUDGET["budget_period"]


@pytest.fixture
def configs(workspace):
    versions = AgentccOrgConfig.no_workspace_objects
    versions.create(
        organization=workspace.organization,
        workspace=workspace,
        version=2,
        is_active=True,
        managed_models=STORED,
        cache={"enabled": False},
    )
    return versions.filter(organization=workspace.organization, deleted=False)


@pytest.fixture
def push_config():
    # Keep the config handlers and their database transactions real.
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True) as push,
        patch("agentcc.services.config_push.push_org_config", push),
    ):
        yield push


@pytest.fixture(
    params=[("user", True), ("mcp", True), ("mcp", False)],
    ids=["workspace", "bound-mcp", "unbound-mcp"],
)
def restricted_key(request, admin, workspace):
    kind, bound = request.param
    client = _key_client(admin, workspace, kind=kind, bound=bound)
    code = "permission_denied" if bound else "mcp_key_route_refused"
    return client, code


def test_restricted_key_cannot_patch_managed_models(
    restricted_key, configs, push_config
):
    client, code = restricted_key
    bodies: tuple[dict[str, Any], ...] = (
        {"managed_models": {"enabled": True}},
        {"managed_models": {"topup": MANAGED["topup"]}},
        {"managed_models": MANAGED},
        {"cache": {"enabled": True}, "managed_models": MANAGED},
        {"managed_models": {}},
    )
    for body in bodies:
        response = client.post(UPDATE, body, format="json")
        _assert_refused(response, SIGN_IN, code)
        assert configs.count() == 1
        active = configs.get(is_active=True)
        assert active.managed_models == STORED
        assert active.cache == {"enabled": False}
    push_config.assert_not_called()


def _denied_tool_client(admin, workspace, caller):
    if caller == "support":
        return _support_client(admin, workspace), "support_session"
    if caller == "member":
        member = _participant(workspace, Level.MEMBER)
        return sign_in(member, workspace=workspace), "permission_denied"
    if caller == "workspace":
        return _key_client(admin, workspace), "permission_denied"
    bound = caller == "bound-mcp"
    client = _key_client(admin, workspace, kind="mcp", bound=bound)
    return client, "permission_denied" if bound else "mcp_key_route_refused"


def _assert_tool_write_refused(client, url, body, code, configs, push_config):
    versions = configs.order_by("version")
    before = list(versions.values())
    response = client.post(url, body, format="json")
    assert response.status_code == 403, response.content
    assert response.json()["code"] == code
    assert list(versions.values()) == before
    push_config.assert_not_called()


def _tool_version(workspace, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        version=1,
        is_active=False,
        managed_models=STORED,
        **sections,
    )


@pytest.mark.parametrize("caller", DENIED_TOOL_CALLERS)
@pytest.mark.parametrize("field", TOOL_FIELDS)
def test_managed_tool_policy_changes_require_credit_admin(
    admin, workspace, configs, push_config, caller, field
):
    client, code = _denied_tool_client(admin, workspace, caller)
    policy = {"enabled": True, "allow": ["fagi.web/search"]}
    configs.update(mcp={field: policy})
    changed = {field: {**policy, "allow": ["fagi.web/*"]}}
    older = _tool_version(workspace, mcp=changed)

    def refused(url: str, body: dict[str, Any]) -> None:
        _assert_tool_write_refused(client, url, body, code, configs, push_config)

    for url in (UPDATE, CONFIGS):
        refused(url, {"mcp": changed})
        refused(url, {"mcp": {field: {"enabled": False}}})
    refused(UPDATE, {"mcp": {field: None}, "cache": {"enabled": True}})
    refused(CONFIGS, {"mcp": {"enabled": False}})
    refused(CONFIGS, {"cache": {"enabled": True}})
    refused(f"{CONFIGS}{older.pk}/activate/", {})
    configs.filter(pk=older.pk).update(mcp={})
    refused(f"{CONFIGS}{older.pk}/activate/", {})


@pytest.mark.parametrize("field", TOOL_FIELDS)
def test_tool_policy_checks_merged_credentials_and_both_spellings(
    restricted_key, configs, push_config, field
):
    client, code = restricted_key
    other = "managedTools" if field == "managed_tools" else "managed_tools"
    configs.update(mcp={field: {"enabled": True}})
    changes: tuple[dict[str, Any], ...] = (
        {field: {"enabled": 1}},
        {field: {"credentials": {"fagi.web": {"mode": "shared"}}}},
        {other: {"enabled": False}},
        {field: None, other: {"enabled": True}},
    )
    for change in changes:
        _assert_tool_write_refused(
            client, UPDATE, {"mcp": change}, code, configs, push_config
        )


@pytest.mark.parametrize("field", TOOL_FIELDS)
def test_key_can_keep_a_tool_policy_and_edit_other_mcp_settings(
    restricted_key, configs, push_config, field
):
    client, _ = restricted_key
    policy = {"enabled": False, "allow": ["fagi.web/search"]}
    configs.update(mcp={field: policy})
    original = configs.get()

    updated = client.post(UPDATE, {"mcp": {"enabled": False}}, format="json")
    assert updated.status_code == 200, updated.content
    mcp = configs.get(is_active=True).mcp
    assert mcp[field] == policy
    assert mcp["enabled"] is False

    body = {"mcp": {field: policy, "servers": {}}}
    created = client.post(CONFIGS, body, format="json")
    assert created.status_code == 200, created.content
    assert configs.get(is_active=True).mcp[field] == policy

    restored = client.post(f"{CONFIGS}{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert configs.get(is_active=True) == original


@pytest.mark.parametrize("missing", [None, [], ""])
def test_tool_policy_comparison_distinguishes_null_and_missing(missing):
    with patch("agentcc.permissions.require_credit_admin") as check:
        check_managed_tools_access(None, None, missing, {})
        check.assert_not_called()
        check_managed_tools_access(None, None, {"managedTools": None}, missing)
        check.assert_called_once_with(None, None)


@pytest.mark.parametrize("url", [UPDATE, CONFIGS])
def test_first_config_requires_credit_access_only_for_an_explicit_tool_policy(
    restricted_key, workspace, push_config, url
):
    client, code = restricted_key
    configs = AgentccOrgConfig.no_workspace_objects.filter(
        organization=workspace.organization
    )
    assert not configs.exists()
    for field in TOOL_FIELDS:
        for block in ({"enabled": True}, {}):
            body = {"mcp": {field: block}}
            _assert_tool_write_refused(client, url, body, code, configs, push_config)

    created = client.post(url, {"cache": {"enabled": True}}, format="json")
    assert created.status_code == 200, created.content
    assert not set(TOOL_FIELDS).intersection(configs.get(is_active=True).mcp)


@pytest.mark.parametrize("field", TOOL_FIELDS)
def test_activation_checks_tool_policy_without_an_active_config(
    restricted_key, workspace, configs, push_config, field
):
    client, code = restricted_key
    configs.update(is_active=False, managed_models={}, mcp={field: {"enabled": True}})
    url = f"{CONFIGS}{configs.get().pk}/activate/"
    _assert_tool_write_refused(client, url, {}, code, configs, push_config)


@pytest.mark.parametrize("credential", ["session", "system"])
@pytest.mark.parametrize("field", TOOL_FIELDS)
def test_credit_admin_can_save_change_and_restore_a_tool_policy(
    admin, workspace, configs, push_config, credential, field
):
    if credential == "session":
        client = sign_in(admin, workspace=workspace)
    else:
        client = _key_client(None, workspace, kind="system")

    policy = {"enabled": True, "allow": ["fagi.web/search"]}
    saved = client.post(CONFIGS, {"mcp": {field: policy}}, format="json")
    assert saved.status_code == 200, saved.content
    original = configs.get(is_active=True)
    assert original.mcp[field] == policy

    change = {"mcp": {field: {"enabled": False}}}
    updated = client.post(UPDATE, change, format="json")
    assert updated.status_code == 200, updated.content
    assert configs.get(is_active=True).mcp[field] == {**policy, "enabled": False}

    restored = client.post(f"{CONFIGS}{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert configs.get(is_active=True) == original
    removed = client.post(CONFIGS, {"cache": {"enabled": True}}, format="json")
    assert removed.status_code == 200, removed.content
    assert field not in configs.get(is_active=True).mcp


def test_restricted_key_cannot_restore_a_switch_or_remove_a_legacy_one(
    restricted_key, workspace, configs, push_config
):
    client, code = restricted_key
    configs.update(tool_policy={"managed": {"enabled": False}})
    older = _tool_version(workspace, tools={"managed": {"enabled": True}})
    attempts: tuple[tuple[str, dict[str, Any]], ...] = (
        (UPDATE, {"tool_policy": {"managed": None}}),
        (CONFIGS, {"cache": {"enabled": True}}),
        (f"{CONFIGS}{older.pk}/activate/", {}),
    )
    for url, body in attempts:
        _assert_tool_write_refused(client, url, body, code, configs, push_config)


def _managed_routing(field="managed_models", *, percent=100):
    settings = {"enabled": True, "max_call_cost_usd": 2}
    return {"rollout": {**ROLLOUT, "percent": percent, field: settings}}


@pytest.mark.parametrize("field", ["managed_models", "managedModels"])
def test_restricted_key_cannot_add_managed_settings_to_a_rollout(
    restricted_key, configs, workspace, push_config, field
):
    client, code = restricted_key
    configs.update(routing={"rollout": ROLLOUT})
    original = configs.get(is_active=True)
    routing = _managed_routing(field)
    for url in (UPDATE, CONFIGS):
        response = client.post(url, {"routing": routing}, format="json")
        _assert_refused(response, SIGN_IN, code)
        assert configs.count() == 1

    older = AgentccOrgConfig.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        version=1,
        is_active=False,
        managed_models=STORED,
        routing=routing,
        cache=original.cache,
    )
    restored = client.post(f"{CONFIGS}{older.pk}/activate/")
    _assert_refused(restored, SIGN_IN, code)
    active = configs.get(is_active=True)
    assert active == original
    assert active.updated_at == original.updated_at
    assert active.routing == {"rollout": ROLLOUT}
    assert active.managed_models == STORED
    assert configs.count() == 2
    push_config.assert_not_called()


def test_restricted_key_cannot_redirect_or_remove_a_managed_rollout(
    restricted_key, configs, push_config
):
    client, code = restricted_key
    configs.update(routing=_managed_routing(percent=0))
    original = configs.get(is_active=True)
    for change in ({"percent": 100}, {"managed_models": None}, None):
        body = {"routing": {"rollout": change}, "cache": {"enabled": True}}
        _assert_refused(client.post(UPDATE, body, format="json"), SIGN_IN, code)

    # Creating a version without routing would also remove the rollout.
    response = client.post(CONFIGS, {"cache": {"enabled": True}}, format="json")
    _assert_refused(response, SIGN_IN, code)
    active = configs.get()
    assert active.is_active and active.updated_at == original.updated_at
    assert active.routing == original.routing
    assert active.cache == original.cache
    push_config.assert_not_called()


def test_restricted_key_can_keep_a_managed_rollout_and_edit_other_routing(
    restricted_key, configs, push_config
):
    client, _ = restricted_key
    routing = _managed_routing()
    configs.update(routing=routing)
    original = configs.get()
    for url in (UPDATE, CONFIGS):
        body = {"routing": {**routing, "strategy": "round_robin"}}
        response = client.post(url, body, format="json")
        assert response.status_code == 200, response.content
        assert configs.get(is_active=True).routing == body["routing"]

    restored = client.post(f"{CONFIGS}{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert configs.get(is_active=True) == original


def test_restricted_key_cannot_change_a_managed_routing_policy(
    restricted_key, configs, workspace, push_config
):
    client, code = restricted_key
    policies = AgentccRoutingPolicy.no_workspace_objects.filter(
        organization=workspace.organization
    )
    body: dict[str, Any] = {
        "name": "candidate",
        "config": _managed_routing("managedModels"),
    }
    _assert_refused(client.post(POLICIES, body, format="json"), SIGN_IN, code)
    assert not policies.exists()

    policy = policies.create(organization=workspace.organization, **body)
    replacement = {"name": policy.name, "config": {"strategy": "round_robin"}}
    response = client.post(POLICIES, replacement, format="json")
    _assert_refused(response, SIGN_IN, code)
    _assert_refused(client.delete(f"{POLICIES}{policy.pk}/"), SIGN_IN, code)
    assert policies.filter(deleted=False, is_active=True).get() == policy

    policies.update(is_active=False)
    restored = client.post(f"{POLICIES}{policy.pk}/activate/")
    _assert_refused(restored, SIGN_IN, code)
    assert not policies.get().is_active
    assert configs.get().version == 2
    push_config.assert_not_called()


def test_member_cannot_set_managed_models_in_a_policy(workspace, configs, push_config):
    client = sign_in(_participant(workspace, Level.MEMBER), workspace=workspace)
    body = {"name": "candidate", "config": _managed_routing()}
    response = client.post(POLICIES, body, format="json")
    _assert_refused(response, GATEWAY_ADMIN_MESSAGE)
    assert not AgentccRoutingPolicy.no_workspace_objects.filter(
        organization=workspace.organization
    ).exists()
    assert configs.get().version == 2
    push_config.assert_not_called()


def test_plain_policy_cannot_hide_or_reveal_a_managed_rollout(
    restricted_key, configs, workspace, push_config
):
    client, code = restricted_key
    configs.update(routing=_managed_routing())
    body: dict[str, Any] = {"name": "plain", "config": {"rollout": ROLLOUT}}
    response = client.post(POLICIES, body, format="json")
    _assert_refused(response, SIGN_IN, code)
    policies = AgentccRoutingPolicy.no_workspace_objects.filter(
        organization=workspace.organization
    )
    assert not policies.exists()

    policy = policies.create(
        organization=workspace.organization, is_active=False, **body
    )
    restored = client.post(f"{POLICIES}{policy.pk}/activate/")
    _assert_refused(restored, SIGN_IN, code)
    assert not policies.get().is_active

    policies.update(is_active=True)
    _assert_refused(client.delete(f"{POLICIES}{policy.pk}/"), SIGN_IN, code)
    assert policies.filter(deleted=False, is_active=True).get() == policy
    assert configs.get().routing == _managed_routing()
    push_config.assert_not_called()


def test_restricted_key_can_manage_plain_rollouts(restricted_key, configs, push_config):
    client, _ = restricted_key
    routing = {"rollout": ROLLOUT}
    update = client.post(UPDATE, {"routing": routing}, format="json")
    assert update.status_code == 200, update.content
    assert configs.get(is_active=True).routing == routing
    body = {"name": "plain", "config": {"rollout": {**ROLLOUT, "percent": 10}}}
    response = client.post(POLICIES, body, format="json")
    assert response.status_code == 200, response.content
    removed = client.delete(f"{POLICIES}{response.json()['result']['id']}/")
    assert removed.status_code == 200, removed.content


def test_restricted_key_cannot_restore_another_topup(
    restricted_key, configs, workspace, push_config
):
    client, code = restricted_key
    older = AgentccOrgConfig.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        version=1,
        is_active=False,
        managed_models={**STORED, "topup": MANAGED["topup"]},
    )
    response = client.post(f"/agentcc/org-configs/{older.pk}/activate/")
    _assert_refused(response, SIGN_IN, code)
    active = configs.get(is_active=True)
    assert active.version == 2
    assert active.managed_models == STORED
    push_config.assert_not_called()


def test_org_config_create_keeps_managed_models_and_allows_unrelated_rollback(
    restricted_key, configs, push_config
):
    client, _ = restricted_key
    original = configs.get(is_active=True)
    body = {"cache": {"enabled": True}, "managed_models": MANAGED}
    created = client.post("/agentcc/org-configs/", body, format="json")
    assert created.status_code == 200, created.content
    active = configs.get(is_active=True)
    assert active.cache["enabled"] is True
    assert active.managed_models == STORED

    restored = client.post(f"/agentcc/org-configs/{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert configs.get(is_active=True) == original


@pytest.fixture(params=["session", "organization-key"])
def credit_admin(request, admin, workspace):
    if request.param == "session":
        return sign_in(admin, workspace=workspace)
    return _key_client(admin, workspace, bound=False)


def test_admin_can_toggle_enabled_and_restore_it(credit_admin, configs, push_config):
    original = configs.get()
    body = {"managed_models": {"enabled": True}}
    response = credit_admin.post(UPDATE, body, format="json")
    assert response.status_code == 200, response.content
    active = configs.get(is_active=True)
    assert active.managed_models == {**STORED, "enabled": True}
    assert active.routing == original.routing
    assert active.cache == original.cache

    restored = credit_admin.post(f"{CONFIGS}{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    active = configs.get(is_active=True)
    assert active == original
    assert active.managed_models == STORED


def test_admin_can_mix_managed_models_and_routing(credit_admin, configs, push_config):
    body = {"managed_models": MANAGED, "routing": {"strategy": "round_robin"}}
    response = credit_admin.post(UPDATE, body, format="json")
    assert response.status_code == 200, response.content
    active = configs.get(is_active=True)
    assert active.managed_models == MANAGED
    assert active.routing == body["routing"]


def test_admin_can_change_and_restore_a_managed_rollout(
    credit_admin, configs, push_config
):
    body = {"routing": _managed_routing(percent=0)}
    created = credit_admin.post(CONFIGS, body, format="json")
    assert created.status_code == 200, created.content
    original = configs.get(is_active=True)
    assert original.routing == body["routing"]

    change = {"routing": {"rollout": {"percent": 100}}}
    updated = credit_admin.post(UPDATE, change, format="json")
    assert updated.status_code == 200, updated.content
    assert configs.get(is_active=True).routing == _managed_routing()

    restored = credit_admin.post(f"{CONFIGS}{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert configs.get(is_active=True).routing == original.routing

    policy = {"name": "candidate", "config": _managed_routing()}
    response = credit_admin.post(POLICIES, policy, format="json")
    assert response.status_code == 200, response.content
    removed = credit_admin.delete(f"{POLICIES}{response.json()['result']['id']}/")
    assert removed.status_code == 200, removed.content


@pytest.mark.parametrize("credential", ["session", "organization-key", "system"])
def test_admin_can_patch_and_restore_managed_models(
    admin, workspace, configs, push_config, credential
):
    if credential == "session":
        client = sign_in(admin, workspace=workspace)
    elif credential == "system":
        client = _key_client(None, workspace, kind="system")
    else:
        client = _key_client(admin, workspace, bound=False)

    original = configs.get(is_active=True)
    body = {"managed_models": MANAGED, "cache": {"enabled": True}}
    response = client.post(UPDATE, body, format="json")
    assert response.status_code == 200, response.content
    active = configs.get(is_active=True)
    assert active.managed_models == MANAGED
    assert active.cache["enabled"] is True

    restored = client.post(f"/agentcc/org-configs/{original.pk}/activate/")
    assert restored.status_code == 200, restored.content
    assert configs.get(is_active=True).managed_models == STORED


def test_workspace_key_can_edit_gateway_and_budgets(
    admin, workspace, configs, push_config
):
    client = _key_client(admin, workspace)
    body = {
        "cache": {"enabled": True},
        "budgets": {"enabled": True, "org_limit": {"limit": 50}},
        "routing": {"strategy": "round_robin"},
    }
    response = client.post(UPDATE, body, format="json")
    assert response.status_code == 200, response.content
    active = configs.get(is_active=True)
    assert active.cache["enabled"] is True
    assert active.budgets["org_limit"]["limit"] == 50
    assert active.routing == body["routing"]
    assert active.managed_models == STORED

    budget = {"level": "org_limit", "config": {"limit": 100}}
    updated = client.post(f"{GATEWAY}set-budget/", budget, format="json")
    assert updated.status_code == 200, updated.content
    assert configs.get(is_active=True).budgets["org_limit"]["limit"] == 100
    removed = client.post(
        f"{GATEWAY}remove-budget/", {"level": "org_limit"}, format="json"
    )
    assert removed.status_code == 200, removed.content
    active = configs.get(is_active=True)
    assert "org_limit" not in active.budgets
    assert active.managed_models == STORED


def test_workspace_owner_key_can_administer_gateway_but_not_siem(
    user, workspace, settings
):
    settings.AGENTCC_SIEM_EXPORT_ENABLED = True
    client = _key_client(user, workspace)
    for suffix, action in (
        ("org-configs/", "create"),
        ("provider-credentials/", "create"),
        ("mcp-registry/", "post"),
        ("gateways/default/reload/", "reload"),
        ("api-keys/sync/", "sync"),
        ("connectors/virtual-bundles/", "post"),
    ):
        response = _dispatch(client, "post", f"/agentcc/{suffix}", action=action)
        assert response.status_code == 204, suffix

    for suffix in ("destinations/", "destinations/test-connection/"):
        response = _dispatch(client, "post", f"/agentcc/siem/{suffix}")
        assert response.status_code == 403, suffix
