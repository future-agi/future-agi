"""Plan limit enforcement for ``mcp_servers_limit`` across gateway MCP write routes."""

from __future__ import annotations

import builtins
import sys
import types
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.mcp_plan_limit import (
    _limit_reached_message,
    enabled_mcp_server_ids,
    enforce_mcp_server_limit,
)
from tfc.ee_gating import FeatureUnavailable

pytestmark = [pytest.mark.django_db, pytest.mark.api]

GATEWAY = "/agentcc/gateways/default"


def _server_cfg(idx: int, *, enabled: bool = True) -> dict:
    cfg = {
        "url": f"https://mcp-{idx}.example.test/mcp",
        "transport": "http",
    }
    if not enabled:
        cfg["enabled"] = False
    return cfg


def _mcp_payload(count: int, *, disabled: int = 0, prefix: str = "srv") -> dict:
    servers = {
        f"{prefix}-{i}": _server_cfg(i, enabled=True) for i in range(1, count + 1)
    }
    for j in range(1, disabled + 1):
        servers[f"{prefix}-off-{j}"] = _server_cfg(count + j, enabled=False)
    return {"enabled": True, "servers": servers}


def _saved_active_count(org) -> int:
    """The enabled servers of the saved active version, as the plan check of the
    cloud package counts them (``_count_enabled_mcp_servers``)."""
    saved = AgentccOrgConfig.no_workspace_objects.filter(
        organization_id=org.id, is_active=True, deleted=False
    ).first()
    return len(enabled_mcp_server_ids(saved.mcp)) if saved is not None else 0


def _fake_ev2_module(limit: int, *, plan: str = "developer"):
    """Build a stub ``ee.cloud.billing.entitlements_v2`` module enforcing ``limit``.

    Like the real one, it counts from the saved servers when they are more than
    the caller says."""
    mod = types.ModuleType("ee.cloud.billing.entitlements_v2")

    def check_v2_limit(
        org, resource, current_or_requested=None, *, increment=0, **kwargs
    ):
        assert resource == "mcp_servers_limit"
        current = max(current_or_requested or 0, _saved_active_count(org))
        proposed = current + increment
        if limit == -1 or proposed <= limit:
            return {
                "allowed": True,
                "resource": resource,
                "limit": limit,
                "current": current,
                "requested": proposed,
                "plan": plan,
            }
        upgrade_plan = "team" if plan == "developer" else "business"
        return {
            "allowed": False,
            "error_code": "PLAN_LIMIT_EXCEEDED",
            "resource": resource,
            "limit": limit,
            "current": current,
            "requested": proposed,
            "plan": plan,
            "upgrade_plan": upgrade_plan,
            "upgrade_url": "/dashboard/settings/pricing",
            "reason": (
                f"Mcp Servers Limit limit reached ({proposed} exceeds "
                f"{plan.title()} plan limit of {limit}). "
                f"Upgrade to {upgrade_plan.title()} at /dashboard/settings/pricing."
            ),
        }

    mod.check_v2_limit = check_v2_limit
    return mod


def _install_fake_ev2(monkeypatch, limit: int, *, plan: str = "developer"):
    ee_cloud = sys.modules.get("ee.cloud") or types.ModuleType("ee.cloud")
    ee_billing = sys.modules.get("ee.cloud.billing") or types.ModuleType(
        "ee.cloud.billing"
    )
    ev2_mod = _fake_ev2_module(limit, plan=plan)
    monkeypatch.setitem(sys.modules, "ee.cloud", ee_cloud)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", ee_billing)
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", ev2_mod)
    monkeypatch.setattr(ee_billing, "entitlements_v2", ev2_mod, raising=False)
    monkeypatch.setattr(ee_cloud, "billing", ee_billing, raising=False)
    return ev2_mod


@pytest.fixture
def mock_gateway_push():
    client = MagicMock()
    client.push_org_config.return_value = True
    with (
        patch("agentcc.services.config_push.get_gateway_client", return_value=client),
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.services.mcp_credentials.vault_sent_tokens",
            side_effect=lambda org, mcp, saved, **kwargs: mcp,
        ),
        patch(
            "agentcc.views.org_config.vault_sent_tokens",
            side_effect=lambda org, mcp, saved, **kwargs: mcp,
        ),
        patch(
            "agentcc.views.gateway.vault_sent_tokens",
            side_effect=lambda org, mcp, saved, **kwargs: mcp,
        ),
    ):
        yield client


def testenabled_mcp_server_ids_counts_only_enabled_entries():
    mcp = {
        "enabled": True,
        "servers": {
            "a": {"url": "https://a.example.test/mcp"},
            "b": {"url": "https://b.example.test/mcp", "enabled": True},
            "c": {"url": "https://c.example.test/mcp", "enabled": False},
            "d": None,
        },
    }
    assert enabled_mcp_server_ids(mcp) == {"a", "b"}


def test_org_configs_enforces_developer_limit_of_5(
    monkeypatch, auth_client, organization, mock_gateway_push
):
    _install_fake_ev2(monkeypatch, limit=5, plan="developer")
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        ok = auth_client.post(
            "/agentcc/org-configs/",
            {"mcp": _mcp_payload(5, disabled=2)},
            format="json",
        )
        assert ok.status_code == 200, ok.content

        denied = auth_client.post(
            "/agentcc/org-configs/",
            {"mcp": _mcp_payload(6)},
            format="json",
        )
        assert denied.status_code == 402, denied.content
        assert denied.json()["code"] == "PLAN_LIMIT_EXCEEDED"
        assert "Mcp Servers Limit" not in denied.content.decode()
        assert (
            "MCP server limit reached for your plan. Your Developer plan allows 5 "
            "MCP servers, and this change would enable 6. Upgrade to Team to "
            "enable more."
        ) in denied.content.decode()

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )
    assert len(enabled_mcp_server_ids(active.mcp)) == 5


@pytest.mark.parametrize(
    ("before", "after", "allowed"),
    [(0, 3, True), (0, 5, True), (4, 5, True), (4, 6, False), (0, 6, False)],
)
def test_org_configs_counts_each_new_server_once(
    monkeypatch,
    auth_client,
    organization,
    mock_gateway_push,
    before,
    after,
    allowed,
):
    """The plan check reads the saved active version too, so the new one must not
    be saved yet when it runs."""
    if before:
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            mcp=_mcp_payload(before),
        )
    _install_fake_ev2(monkeypatch, limit=5, plan="developer")

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        response = auth_client.post(
            "/agentcc/org-configs/", {"mcp": _mcp_payload(after)}, format="json"
        )

    versions = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, deleted=False
    )
    active = versions.filter(is_active=True)
    if allowed:
        assert response.status_code == 200, response.content
        assert versions.count() == (2 if before else 1)
        assert len(enabled_mcp_server_ids(active.get().mcp)) == after
        return
    assert response.status_code == 402, response.content
    assert response.json()["code"] == "PLAN_LIMIT_EXCEEDED"
    assert f"this change would enable {after}." in response.content.decode()
    # Nothing was saved, and the version before still runs.
    assert versions.count() == active.count() == (1 if before else 0)
    if before:
        assert len(enabled_mcp_server_ids(active.get().mcp)) == before


def test_org_configs_allows_disable_remove_and_edit_when_already_over_limit(
    monkeypatch, auth_client, organization, mock_gateway_push
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp=_mcp_payload(6),
    )
    _install_fake_ev2(monkeypatch, limit=5, plan="developer")

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        # Editing an existing enabled server without adding a new one -> allowed
        edited = _mcp_payload(6)
        edited["servers"]["srv-1"]["url"] = "https://mcp-1-updated.example.test/mcp"
        resp_edit = auth_client.post(
            "/agentcc/org-configs/", {"mcp": edited}, format="json"
        )
        assert resp_edit.status_code == 200, resp_edit.content

        # Disabling one server -> allowed
        disabled_one = _mcp_payload(6)
        disabled_one["servers"]["srv-6"]["enabled"] = False
        resp_disable = auth_client.post(
            "/agentcc/org-configs/", {"mcp": disabled_one}, format="json"
        )
        assert resp_disable.status_code == 200, resp_disable.content

        # Re-enabling a 6th server -> refused with 402
        resp_reenable = auth_client.post(
            "/agentcc/org-configs/", {"mcp": _mcp_payload(6)}, format="json"
        )
        assert resp_reenable.status_code == 402, resp_reenable.content
        assert resp_reenable.json()["code"] == "PLAN_LIMIT_EXCEEDED"

        # Removing down to 4 -> allowed
        resp_remove = auth_client.post(
            "/agentcc/org-configs/", {"mcp": _mcp_payload(4)}, format="json"
        )
        assert resp_remove.status_code == 200, resp_remove.content


def test_update_and_remove_mcp_server_enforce_limit_and_allow_cleanup(
    monkeypatch, auth_client, organization, mock_gateway_push
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp=_mcp_payload(5),
    )
    _install_fake_ev2(monkeypatch, limit=5, plan="developer")

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        # Adding a 6th enabled server -> 402 PLAN_LIMIT_EXCEEDED
        resp_add = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "srv-6", "config": _server_cfg(6, enabled=True)},
            format="json",
        )
        assert resp_add.status_code == 402, resp_add.content
        assert resp_add.json()["code"] == "PLAN_LIMIT_EXCEEDED"

        # Adding a 6th server that is disabled -> 200 allowed
        resp_disabled = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "srv-6", "config": _server_cfg(6, enabled=False)},
            format="json",
        )
        assert resp_disabled.status_code == 200, resp_disabled.content

        # Editing an existing enabled server -> 200 allowed
        resp_edit = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {
                "server_id": "srv-1",
                "config": {
                    "url": "https://mcp-1-edited.example.test/mcp",
                    "transport": "http",
                },
            },
            format="json",
        )
        assert resp_edit.status_code == 200, resp_edit.content

        # Removing a server -> 200 allowed
        resp_remove = auth_client.post(
            f"{GATEWAY}/remove-mcp-server/",
            {"server_id": "srv-5"},
            format="json",
        )
        assert resp_remove.status_code == 200, resp_remove.content

        # Now at 4 enabled servers: enabling srv-6 (bringing count to 5) -> 200
        resp_enable = auth_client.post(
            f"{GATEWAY}/update-mcp-server/",
            {"server_id": "srv-6", "config": _server_cfg(6, enabled=True)},
            format="json",
        )
        assert resp_enable.status_code == 200, resp_enable.content


def test_update_config_patch_and_activate_enforce_mcp_servers_limit(
    monkeypatch, auth_client, organization, mock_gateway_push
):
    over_limit = AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=False,
        mcp=_mcp_payload(6),
    )
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=2,
        is_active=True,
        mcp=_mcp_payload(5),
    )
    _install_fake_ev2(monkeypatch, limit=5, plan="developer")

    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        # update-config adding a 6th enabled server -> 402
        resp_patch = auth_client.post(
            f"{GATEWAY}/update-config/",
            {
                "mcp": {
                    "servers": {
                        "srv-6": _server_cfg(6, enabled=True),
                    }
                }
            },
            format="json",
        )
        assert resp_patch.status_code == 402, resp_patch.content
        assert resp_patch.json()["code"] == "PLAN_LIMIT_EXCEEDED"

        # Activating an older config version with 6 enabled servers -> 402
        resp_activate = auth_client.post(
            f"/agentcc/org-configs/{over_limit.id}/activate/",
            {},
            format="json",
        )
        assert resp_activate.status_code == 402, resp_activate.content
        assert resp_activate.json()["code"] == "PLAN_LIMIT_EXCEEDED"


def test_team_limit_25_and_business_unlimited(
    monkeypatch, auth_client, organization, mock_gateway_push
):
    _install_fake_ev2(monkeypatch, limit=25, plan="team")
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        resp_ok = auth_client.post(
            "/agentcc/org-configs/",
            {"mcp": _mcp_payload(6)},
            format="json",
        )
        assert resp_ok.status_code == 200, resp_ok.content

        resp_over = auth_client.post(
            "/agentcc/org-configs/",
            {"mcp": _mcp_payload(26)},
            format="json",
        )
        assert resp_over.status_code == 402, resp_over.content
        assert resp_over.json()["code"] == "PLAN_LIMIT_EXCEEDED"

    _install_fake_ev2(monkeypatch, limit=-1, plan="business")
    with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
        resp_biz = auth_client.post(
            "/agentcc/org-configs/",
            {"mcp": _mcp_payload(26)},
            format="json",
        )
        assert resp_biz.status_code == 200, resp_biz.content


def test_entitlements_fallback_when_ee_cloud_absent(monkeypatch, organization):
    monkeypatch.delitem(sys.modules, "ee.cloud.billing.entitlements_v2", raising=False)
    real_import = builtins.__import__

    def _block_ee_cloud(name, *args, **kwargs):
        if name == "ee.cloud.billing" or name.startswith("ee.cloud.billing."):
            raise ImportError("no ee.cloud")
        return real_import(name, *args, **kwargs)

    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch("builtins.__import__", side_effect=_block_ee_cloud),
        patch(
            "ee.usage.services.entitlements.Entitlements.get_entitlement",
            return_value=5,
        ),
    ):
        # 5 enabled -> allowed
        enforce_mcp_server_limit(
            AgentccOrgConfig(organization=organization, mcp={}),
            AgentccOrgConfig(organization=organization, mcp=_mcp_payload(5)),
            org=organization,
        )
        # 6 enabled -> 402 PLAN_LIMIT_EXCEEDED
        with pytest.raises(FeatureUnavailable) as exc_info:
            enforce_mcp_server_limit(
                AgentccOrgConfig(organization=organization, mcp={}),
                AgentccOrgConfig(organization=organization, mcp=_mcp_payload(6)),
                org=organization,
            )
        assert exc_info.value.status_code == 402
        assert exc_info.value.error_code == "PLAN_LIMIT_EXCEEDED"
        assert str(exc_info.value.detail) == (
            "MCP server limit reached for your plan. Your plan allows 5 MCP "
            "servers, and this change would enable 6. Upgrade your plan to "
            "enable more."
        )


@pytest.mark.parametrize(
    ("limit", "names", "sentence"),
    [
        (
            1,
            {"plan": "developer", "upgrade_plan": "team"},
            "Your Developer plan allows 1 MCP server, and this change would "
            "enable 2. Upgrade to Team to enable more.",
        ),
        (
            1,
            {"plan": "enterprise", "upgrade_plan": "enterprise"},
            "Your Enterprise plan allows 1 MCP server, and this change would "
            "enable 2. Contact us to raise this limit.",
        ),
    ],
    ids=["one-server", "contract-on-the-top-plan"],
)
def test_limit_message(limit, names, sentence):
    assert _limit_reached_message(limit, 2, **names) == (
        f"MCP server limit reached for your plan. {sentence}"
    )


# The plans companies bought before Pricing V2, by the name their subscription stores.
UNCAPPED_LEGACY_PLANS = ["boost", "scale", "enterprise", "custom"]


@pytest.mark.parametrize("stored_plan", UNCAPPED_LEGACY_PLANS)
def test_the_price_list_leaves_legacy_plans_uncapped(stored_plan):
    pricing = pytest.importorskip(
        "ee.cloud.billing.pricing_v2", reason="needs the private cloud overlay"
    )
    catalog = pricing.load_catalog()

    plan = catalog.plan(catalog.v2_plan_for_legacy(stored_plan))

    assert plan.ladder_limits()["mcp_servers_limit"] == -1


@pytest.mark.parametrize(
    ("stored_plan", "limit", "refused"),
    [("free", 5, True), *((plan, -1, False) for plan in UNCAPPED_LEGACY_PLANS)],
)
def test_legacy_plans_are_uncapped_without_the_v2_check(
    monkeypatch, organization, stored_plan, limit, refused
):
    """The saved plan rows alone: only the subscription's plan name is given."""
    from ee.usage.models.usage import PlanEntitlement

    PlanEntitlement.objects.update_or_create(
        organization=None,
        plan=stored_plan,
        feature="mcp_servers_limit",
        defaults={"value_int": limit, "deleted": False},
    )
    # None makes the import fail, as in an install without the package.
    monkeypatch.setitem(sys.modules, "ee.cloud.billing", None)
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch(
            "ee.usage.services.entitlements.get_cached_plan", return_value=stored_plan
        ),
        pytest.raises(FeatureUnavailable) if refused else nullcontext(),
    ):
        enforce_mcp_server_limit(
            None,
            AgentccOrgConfig(organization=organization, mcp=_mcp_payload(30)),
            org=organization,
        )


def test_self_hosted_and_oss_without_ee_are_uncapped(
    monkeypatch, auth_client, organization, mock_gateway_push
):
    # 1. Self-hosted EE (is_cloud() == False): 10 servers allowed
    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
        patch(
            "agentcc.services.mcp_plan_limit.capability_service.get_deployment_location",
            return_value="self_hosted",
        ),
    ):
        resp = auth_client.post(
            "/agentcc/org-configs/",
            {"mcp": _mcp_payload(10)},
            format="json",
        )
        assert resp.status_code == 200, resp.content

    # 2. Pure OSS (ee.usage.deployment cannot be imported): uncapped
    real_import = builtins.__import__

    def _block_ee_usage(name, *args, **kwargs):
        if name == "ee.usage.deployment" or name.startswith("ee.usage."):
            raise ImportError("no ee")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=_block_ee_usage):
        enforce_mcp_server_limit(
            AgentccOrgConfig(organization=organization, mcp={}),
            AgentccOrgConfig(organization=organization, mcp=_mcp_payload(12)),
            org=organization,
        )


def test_mcp_revisions_writer_enforces_mcp_servers_limit(
    monkeypatch, organization, user, mock_gateway_push
):
    from agentcc.services import mcp_revisions

    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp=_mcp_payload(5),
    )
    _install_fake_ev2(monkeypatch, limit=5, plan="developer")

    def _add_sixth(cfg):
        mcp = dict(cfg.mcp or {})
        servers = dict(mcp.get("servers") or {})
        servers["srv-6"] = _server_cfg(6, enabled=True)
        cfg.mcp = {**mcp, "servers": servers}

    with (
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        pytest.raises(FeatureUnavailable) as exc_info,
    ):
        mcp_revisions.write_config_version_with(
            organization,
            _add_sixth,
            description="add 6th via revisions writer",
            user=user,
        )
    assert exc_info.value.status_code == 402
    assert exc_info.value.error_code == "PLAN_LIMIT_EXCEEDED"
