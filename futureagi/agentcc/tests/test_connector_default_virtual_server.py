"""Tests for org-default virtual server handling when adding or removing
catalog connectors in ``connector_catalog``."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.org_config_defaults import default_cost_tracking_config
from agentcc.views import connector_catalog
from tfc.constants.levels import Level


def _create_org_and_owner(tag: str | None = None):
    suffix = tag or uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"ConnectorDefaultVS-{suffix}")
    user = User.objects.create_user(
        email=f"owner-vs-{suffix}@futureagi.com",
        password="test-password-123!",
        name=f"Owner {suffix}",
        organization=org,
    )
    OrganizationMembership.objects.create(
        organization=org,
        user=user,
        level=Level.OWNER,
    )
    return org, user


def _seed_active_mcp(org, user, mcp: dict) -> AgentccOrgConfig:
    return AgentccOrgConfig.objects.create(
        organization=org,
        version=1,
        is_active=True,
        cost_tracking=default_cost_tracking_config(),
        mcp=mcp,
        created_by=user,
        change_description="seed mcp config",
    )


def _tavily_entry() -> dict:
    return {
        "url": "https://mcp.tavily.com/mcp/",
        "catalog_ref": "tavily/managed",
    }


@pytest.mark.django_db
def test_add_connector_with_allow_policy_preserves_own_servers_on_default():
    """When mcp.access.default is 'allow' and no org-default virtual server
    exists, adding a connector creates 'default' containing existing enabled
    own servers plus the connector (excluding disabled and catalog servers)."""
    org, user = _create_org_and_owner("allow-own")
    _seed_active_mcp(
        org,
        user,
        {
            "enabled": True,
            "access": {"default": "allow"},
            "servers": {
                "own-api": {"url": "https://mcp.internal.example/v1"},
                "own-disabled": {
                    "url": "https://mcp.internal.example/disabled",
                    "enabled": False,
                },
                "other-catalog": {
                    "url": "https://mcp.github.example/mcp",
                    "catalog_ref": "github/oauth",
                },
            },
        },
    )

    with patch.object(connector_catalog, "push_org_config", return_value=True):
        cfg, synced = connector_catalog._persist_org_mcp_server(
            org,
            server_id="tavily",
            server_entry=_tavily_entry(),
            actor=user,
            change_description="Add connector tavily",
        )
        assert synced is True
        assert cfg.mcp["access"] == {"default": "allow"}
        default_vs = cfg.mcp["virtual_servers"]["default"]
        assert default_vs["access"] == {"default_for_org": True}
        assert default_vs["members"] == ["own-api", "tavily"]

        after_del, synced_del, removed_s, removed_vs, _ = (
            connector_catalog._remove_org_mcp_servers(
                org,
                canonical_app_id="tavily",
                raw_app_id="tavily",
                actor=user,
            )
        )
        assert synced_del is True
        assert removed_s == ["tavily"]
        assert removed_vs == []
        assert after_del.mcp["virtual_servers"]["default"]["members"] == ["own-api"]


@pytest.mark.django_db
def test_add_connector_does_not_modify_scoped_default_virtual_server():
    """An existing virtual server named 'default' without default_for_org is
    left untouched; the connector receives its own org-default virtual server
    under 'connectors-default'."""
    org, user = _create_org_and_owner("scoped-default")
    scoped_default = {
        "members": ["private-mcp"],
        "access": {"keys": ["key-only-1"]},
    }
    _seed_active_mcp(
        org,
        user,
        {
            "enabled": True,
            "access": {"default": "deny"},
            "servers": {
                "private-mcp": {"url": "https://mcp.private.example/v1"},
            },
            "virtual_servers": {
                "default": scoped_default,
            },
        },
    )

    with patch.object(connector_catalog, "push_org_config", return_value=True):
        cfg, _ = connector_catalog._persist_org_mcp_server(
            org,
            server_id="tavily",
            server_entry=_tavily_entry(),
            actor=user,
            change_description="Add connector tavily",
        )
        assert cfg.mcp["virtual_servers"]["default"] == scoped_default
        assert cfg.mcp["virtual_servers"]["connectors-default"] == {
            "members": ["tavily"],
            "access": {"default_for_org": True},
        }
        assert cfg.mcp["access"] == {"default": "deny"}

        after_del, _, removed_s, removed_vs, _ = (
            connector_catalog._remove_org_mcp_servers(
                org,
                canonical_app_id="tavily",
                raw_app_id="tavily",
                actor=user,
            )
        )
        assert removed_s == ["tavily"]
        assert removed_vs == ["connectors-default"]
        assert "connectors-default" not in after_del.mcp["virtual_servers"]
        assert after_del.mcp["virtual_servers"]["default"] == scoped_default


@pytest.mark.django_db
def test_add_connector_joins_existing_org_default_under_custom_slug():
    """When an org already designates a non-'default' virtual server with
    default_for_org=True, the connector joins that virtual server and its
    access settings are preserved."""
    org, user = _create_org_and_owner("custom-slug")
    _seed_active_mcp(
        org,
        user,
        {
            "enabled": True,
            "access": {"default": "allow"},
            "servers": {
                "own-1": {"url": "https://mcp.internal.example/1"},
            },
            "virtual_servers": {
                "alpha": {
                    "members": ["own-1"],
                    "access": {"default_for_org": True, "users": ["u-1"]},
                },
            },
        },
    )

    with patch.object(connector_catalog, "push_org_config", return_value=True):
        cfg, _ = connector_catalog._persist_org_mcp_server(
            org,
            server_id="tavily",
            server_entry=_tavily_entry(),
            actor=user,
            change_description="Add connector tavily",
        )
        assert "default" not in cfg.mcp["virtual_servers"]
        assert cfg.mcp["virtual_servers"]["alpha"] == {
            "members": ["own-1", "tavily"],
            "access": {"default_for_org": True, "users": ["u-1"]},
        }

        after_del, _, _, removed_vs, _ = connector_catalog._remove_org_mcp_servers(
            org,
            canonical_app_id="tavily",
            raw_app_id="tavily",
            actor=user,
        )
        assert removed_vs == []
        assert after_del.mcp["virtual_servers"]["alpha"]["members"] == ["own-1"]


@pytest.mark.django_db
def test_remove_last_connector_deletes_empty_default_virtual_server():
    """Removing the sole member from the 'default' virtual server removes
    'default' rather than leaving an empty org-default virtual server."""
    org, user = _create_org_and_owner("remove-last")

    with patch.object(connector_catalog, "push_org_config", return_value=True):
        cfg, _ = connector_catalog._persist_org_mcp_server(
            org,
            server_id="tavily",
            server_entry=_tavily_entry(),
            actor=user,
            change_description="Add connector tavily",
        )
        assert cfg.mcp["virtual_servers"]["default"]["members"] == ["tavily"]

        after_del, _, removed_s, removed_vs, _ = (
            connector_catalog._remove_org_mcp_servers(
                org,
                canonical_app_id="tavily",
                raw_app_id="tavily",
                actor=user,
            )
        )
        assert removed_s == ["tavily"]
        assert removed_vs == ["default"]
        assert "default" not in after_del.mcp.get("virtual_servers", {})


@pytest.mark.django_db
@pytest.mark.parametrize("initial_access", [None, {"default": "deny"}])
def test_add_connector_without_allow_policy_leaves_access_and_own_servers_alone(
    initial_access,
):
    """When mcp.access is absent or defaults to 'deny', adding a connector
    does not write mcp.access and includes only the connector in the new
    org-default virtual server."""
    org, user = _create_org_and_owner("no-allow")
    mcp_seed: dict = {
        "enabled": True,
        "servers": {
            "own-private": {"url": "https://mcp.internal.example/private"},
        },
    }
    if initial_access is not None:
        mcp_seed["access"] = initial_access
    _seed_active_mcp(org, user, mcp_seed)

    with patch.object(connector_catalog, "push_org_config", return_value=True):
        cfg, _ = connector_catalog._persist_org_mcp_server(
            org,
            server_id="tavily",
            server_entry=_tavily_entry(),
            actor=user,
            change_description="Add connector tavily",
        )
        if initial_access is None:
            assert "access" not in cfg.mcp
        else:
            assert cfg.mcp["access"] == initial_access
        assert cfg.mcp["virtual_servers"]["default"] == {
            "members": ["tavily"],
            "access": {"default_for_org": True},
        }
