"""PR B tests: Model Usage Balance always-enabled on hosted/cloud, inert on self-hosted."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import config_push
from agentcc.services import managed_models_default as default
from agentcc.services.console_models import list_console_models
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_writer import MERGE, write_config_version
from agentcc.views import managed_credits

PROBE = "agentcc.services.managed_models_default.get_gateway_client"
STATUS_CLIENT = "agentcc.views.managed_models.get_gateway_client"
CREDITS_GW = "agentcc.views.managed_credits.gateway_credits"


def _offering_gateway():
    client = MagicMock()
    client.get_org_credits.return_value = {"balance_usd": 0, "markup_percent": 0}
    return client


def _refusing_gateway():
    client = MagicMock()
    client.get_org_credits.side_effect = GatewayClientError(
        "no managed providers", 404, error_code="managed_models_disabled"
    )
    return client


class TestHostedDeploymentDetection:
    def test_self_hosted_by_default_and_never_probes_gateway(self, monkeypatch):
        monkeypatch.delenv("AGENTCC_DEPLOYMENT_PROFILE", raising=False)
        monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
        monkeypatch.delenv(default.SETTING, raising=False)
        monkeypatch.setattr("django.conf.settings.CLOUD_DEPLOYMENT", "")

        assert default.hosted_managed_models_deployment() is False
        org = SimpleNamespace(
            id="org-selfhost", created_at=datetime(2027, 1, 1, tzinfo=UTC)
        )
        client = _offering_gateway()
        with patch(PROBE, return_value=client):
            assert default.initial_managed_models(org) == {}
        client.get_org_credits.assert_not_called()

    @pytest.mark.parametrize(
        ("profile", "cloud", "legacy_flag"),
        [
            ("hosted", "", ""),
            ("", "US", ""),
            ("", "eu", ""),
            ("", "DEV", ""),
            ("", "", "true"),
        ],
    )
    def test_hosted_or_cloud_enables_for_both_new_and_pre_cutoff_orgs(
        self, monkeypatch, profile, cloud, legacy_flag
    ):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", profile)
        monkeypatch.setattr("django.conf.settings.CLOUD_DEPLOYMENT", cloud)
        if legacy_flag:
            monkeypatch.setenv(default.SETTING, legacy_flag)
        else:
            monkeypatch.delenv(default.SETTING, raising=False)

        assert default.hosted_managed_models_deployment() is True
        old_org = SimpleNamespace(
            id="org-2024", created_at=datetime(2024, 1, 1, tzinfo=UTC)
        )
        with patch(PROBE, return_value=_offering_gateway()):
            assert default.initial_managed_models(old_org) == {"enabled": True}

    def test_explicit_self_hosted_profile_stays_inert(self, monkeypatch):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "self-hosted")
        monkeypatch.setattr("django.conf.settings.CLOUD_DEPLOYMENT", "")
        monkeypatch.delenv(default.SETTING, raising=False)
        assert default.hosted_managed_models_deployment() is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestManagedModelsStatusAlwaysEnabledWhenOffered:
    @pytest.mark.parametrize(
        "stored",
        [
            None,
            {},
            {"enabled": False},
            {"enabled": False, "allow_data_collection": True},
        ],
    )
    def test_status_reports_enabled_true_when_gateway_offers_managed_models(
        self, auth_client, user, stored
    ):
        if stored is not None:
            AgentccOrgConfig.no_workspace_objects.create(
                organization=user.organization,
                version=1,
                is_active=True,
                managed_models=stored,
            )
        client = MagicMock()
        client.get_org_credits.return_value = {"balance_usd": 0}
        with patch(STATUS_CLIENT, return_value=client):
            response = auth_client.get("/agentcc/managed-models/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()["result"]
        assert body["available"] is True
        assert body["enabled"] is True
        assert body["balance_usd"] == 0
        if isinstance(stored, dict) and "allow_data_collection" in stored:
            assert body["allow_data_collection"] is True

    def test_status_reports_unavailable_and_disabled_on_self_hosted(
        self, auth_client, user
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=1,
            is_active=True,
            managed_models={"enabled": True},
        )
        with patch(STATUS_CLIENT, return_value=_refusing_gateway()):
            response = auth_client.get("/agentcc/managed-models/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == {
            "available": False,
            "enabled": False,
            "balance_usd": None,
        }


@pytest.mark.integration
@pytest.mark.django_db
class TestCreditSummaryAlwaysEnabledWhenOffered:
    def test_credit_summary_enabled_true_when_gateway_offers_even_if_config_off(
        self, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            managed_models={"enabled": False},
        )
        ledger = MagicMock()
        ledger.get_account.return_value = None
        ledger.ledger_balance.return_value = SimpleNamespace(
            credit_total_micros=0, settled_spend_micros=0, balance_micros=0
        )
        ledger.freeze_reason.return_value = ""
        gw_state = {
            "granted_version": 1,
            "granted_total_micros": 0,
            "spent_micros": 0,
            "held_micros": 0,
            "available_micros": 0,
        }
        with (
            patch(f"{CREDITS_GW}.get_credits", return_value=gw_state),
            patch(
                "agentcc.views.managed_credits._balance_exhausted", return_value=True
            ),
            patch(
                "agentcc.views.managed_credits.wallet_after_current_month",
                return_value=None,
            ),
        ):
            summary = managed_credits.credit_summary(ledger, organization)

        assert summary["managed_models_available"] is True
        assert summary["enabled"] is True
        assert summary["wallet_enabled"] is True

    def test_credit_summary_disabled_on_self_hosted_404(self, organization):
        ledger = MagicMock()
        ledger.get_account.return_value = None
        ledger.ledger_balance.return_value = SimpleNamespace(
            credit_total_micros=0, settled_spend_micros=0, balance_micros=0
        )
        ledger.freeze_reason.return_value = ""
        with (
            patch(
                f"{CREDITS_GW}.get_credits",
                side_effect=GatewayClientError(
                    "off", 404, error_code="managed_models_disabled"
                ),
            ),
            patch(
                "agentcc.views.managed_credits._balance_exhausted", return_value=False
            ),
            patch(
                "agentcc.views.managed_credits.wallet_after_current_month",
                return_value=None,
            ),
            patch(
                "agentcc.views.managed_credits._billing_available", return_value=False
            ),
            patch(
                "agentcc.views.managed_credits._credits_can_be_bought",
                return_value=False,
            ),
        ):
            summary = managed_credits.credit_summary(ledger, organization)

        assert summary["managed_models_available"] is False
        assert summary["enabled"] is False
        assert summary["gateway_warning"] == "managed_models_disabled"


def test_console_models_always_enables_managed_when_gateway_offers_and_keeps_byok_first():
    org = SimpleNamespace(id="org-always-on")
    active_cfg = AgentccOrgConfig(
        model_map={}, managed_models={"enabled": False}, is_active=True
    )
    mock_qs = MagicMock()
    mock_qs.first.return_value = active_cfg

    mock_client = MagicMock()
    mock_client.get_org_credits.return_value = {"balance_usd": 0, "markup_percent": 0}
    mock_client.get_catalog.return_value = {
        "models": [
            {
                "id": "openai/gpt-4o",
                "name": "GPT-4o",
                "provider": "vercel-managed",
                "vendor": "openai",
                "input_per_mtok": 2.5,
                "output_per_mtok": 10.0,
            },
            {
                "id": "anthropic/claude-sonnet-4-5",
                "name": "Claude Sonnet 4.5",
                "provider": "vercel-managed",
                "vendor": "anthropic",
                "input_per_mtok": 3.0,
                "output_per_mtok": 15.0,
                "billed_input_per_mtok": 3.0,
                "billed_output_per_mtok": 15.0,
            },
        ]
    }

    with (
        patch(
            "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects"
        ) as mock_mgr,
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=mock_client,
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"openai": ["gpt-4o"]}, set()),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        mock_mgr.filter.return_value = mock_qs
        result = list_console_models(org)

    assert result["sources"]["managed"]["available"] is True
    assert result["sources"]["managed"]["enabled"] is True
    by_id = {m["model"]: m for m in result["models"]}
    # BYOK-first preserved for openai/gpt-4o (listed as gpt-4o by openai provider)
    assert by_id["gpt-4o"]["billing_mode"] == "byok"
    # Managed model available and white-labeled to future_agi (zero vercel)
    assert by_id["anthropic/claude-sonnet-4-5"]["billing_mode"] == "managed"
    assert by_id["anthropic/claude-sonnet-4-5"]["provider"] == "future_agi"
    assert "vercel" not in str(result).lower()


@pytest.mark.integration
@pytest.mark.django_db
class TestHostedConfigPushAndWriteIgnoreDisable:
    def test_hosted_push_forces_enabled_true_for_legacy_rows_without_migration(
        self, monkeypatch, organization
    ):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
        for legacy in (
            {},
            {"enabled": False},
            {"enabled": False, "allow_data_collection": True},
        ):
            cfg = AgentccOrgConfig(organization=organization, managed_models=legacy)
            with patch(
                "agentcc.services.config_push._assemble_providers", return_value={}
            ):
                payload = config_push._build_payload(str(organization.id), cfg)
            assert payload["managed_models"]["enabled"] is True
            if "allow_data_collection" in legacy:
                assert payload["managed_models"]["allow_data_collection"] is True

    def test_hosted_write_ignores_disable_patch_and_preserves_other_fields(
        self, monkeypatch, organization
    ):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
        with patch(PROBE, return_value=_offering_gateway()):
            cfg, _ = write_config_version(
                organization,
                {"managed_models": {"enabled": False, "allow_data_collection": True}},
                mode=MERGE,
                push=lambda _c: True,
            )
        assert cfg.managed_models["enabled"] is True
        assert cfg.managed_models["allow_data_collection"] is True
