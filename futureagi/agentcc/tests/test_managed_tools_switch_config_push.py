"""Tests for managed-tools switch storage, contract validation, and gateway push."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from accounts.models import Organization, User, Workspace
from agentcc.contracts.gateway_admin import OrgConfig
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import (
    _tool_policy_payload,
    _tools_payload,
    validate_org_config,
)
from agentcc.services.managed_tool_usage import (
    GatewayPushError,
    apply_settings_change,
    settings_for,
)
from agentcc.views.managed_tool_usage import ManagedToolSettingsView


class ManagedToolsSwitchConfigPushTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.objects.create(name="Managed Tools Org")
        self.workspace = Workspace.objects.create(
            name="Default",
            organization=self.org,
        )
        self.user = User.objects.create(
            email="admin@managed-tools.example",
            organization=self.org,
        )

    def test_apply_settings_change_writes_tools_column_validates_and_pushes(
        self,
    ) -> None:
        with (
            patch("agentcc.services.managed_tool_usage.push_org_config") as mock_push,
            self.captureOnCommitCallbacks(execute=True),
        ):
            cfg = apply_settings_change(
                self.org,
                self.workspace,
                {"enabled": False, "workspace_override": True},
                self.user,
            )

        assert cfg.tools == {
            "managed": {
                "enabled": False,
                "workspaces": {str(self.workspace.pk): True},
            }
        }
        assert "managed" not in (cfg.tool_policy or {})
        validate_org_config(cfg)
        mock_push.assert_called_once_with(str(self.org.pk), cfg)

        state = settings_for(self.org, self.workspace)
        assert state["org_enabled"] is False
        assert state["workspace_override"] is True
        assert state["enabled"] is True

    def test_apply_settings_change_migrates_legacy_tool_policy_managed(
        self,
    ) -> None:
        AgentccOrgConfig.no_workspace_objects.create(
            organization=self.org,
            workspace=self.workspace,
            version=1,
            tool_policy={"managed": {"enabled": False}},
            tools={},
            is_active=True,
        )
        with (
            patch("agentcc.services.managed_tool_usage.push_org_config"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            cfg = apply_settings_change(
                self.org,
                self.workspace,
                {"enabled": True},
                self.user,
            )

        assert "managed" not in (cfg.tool_policy or {})
        assert cfg.tools == {"managed": {"enabled": True}}
        validate_org_config(cfg)

    def test_tools_payload_strips_legacy_tool_policy_managed_for_gateway(
        self,
    ) -> None:
        legacy_cfg = SimpleNamespace(
            tools={},
            tool_policy={"managed": {"enabled": False}, "deny": ["shell"]},
        )
        cleaned_policy = _tool_policy_payload(legacy_cfg.tool_policy)
        tools_payload = _tools_payload(legacy_cfg)
        assert cleaned_policy == {"deny": ["shell"]}
        assert tools_payload == {"managed": {"enabled": False}}

        parsed = OrgConfig.model_validate(
            {
                "tool_policy": cleaned_policy,
                "tools": tools_payload,
            }
        )
        assert parsed.tools is not None
        assert parsed.tools.managed is not None
        assert parsed.tools.managed.enabled is False

    def test_apply_settings_change_raises_gateway_push_error_on_push_failure(
        self,
    ) -> None:
        with (
            patch(
                "agentcc.services.managed_tool_usage.push_org_config",
                return_value=False,
            ),
            patch(
                "agentcc.services.managed_tool_usage.transaction.on_commit",
                side_effect=lambda fn: fn(),
            ),
        ):
            with self.assertRaises(GatewayPushError):
                apply_settings_change(
                    self.org,
                    self.workspace,
                    {"enabled": False},
                    self.user,
                )

    def test_settings_view_returns_503_when_gateway_push_fails(self) -> None:
        from rest_framework.test import APIRequestFactory, force_authenticate

        request = APIRequestFactory().put(
            f"/agentcc/managed-tools/settings/?workspace={self.workspace.pk}",
            {"enabled": False},
            format="json",
        )
        force_authenticate(request, user=self.user)
        with (
            patch(
                "agentcc.views.managed_tool_usage._resolve_scope",
                return_value=(self.org, self.workspace),
            ),
            patch(
                "agentcc.views.managed_tool_usage.usage.apply_settings_change",
                side_effect=GatewayPushError("gateway push failed"),
            ),
            patch(
                "agentcc.views.managed_tool_usage.IsOrganizationAdminOrAbove"
                ".has_permission",
                return_value=True,
            ),
        ):
            response = ManagedToolSettingsView.as_view()(request)

        assert response.status_code == 503
        assert response.data.get("code") == "gateway_unavailable"
        assert "gateway" in str(response.data.get("message", "")).lower()
