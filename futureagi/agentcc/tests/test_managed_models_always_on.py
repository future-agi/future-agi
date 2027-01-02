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
        self, auth_client, user, monkeypatch, stored
    ):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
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
        self, monkeypatch, organization
    ):
        monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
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


def test_console_models_always_enables_managed_when_gateway_offers_and_keeps_byok_first(
    monkeypatch,
):
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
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


# ---------------------------------------------------------------------------
# Follow-up review P1 / P2 regression tests (RED -> GREEN)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_self_hosted_profile_overrides_legacy_env_and_cloud_deployment(monkeypatch):
    """P2-5: Explicit AGENTCC_DEPLOYMENT_PROFILE=self-hosted must win over
    AGENTCC_MANAGED_MODELS_ON_FOR_NEW_ORGS=true and CLOUD_DEPLOYMENT."""
    from django.test import override_settings

    from accounts.models import Organization

    org = Organization.objects.create(name="Explicit Self-Hosted Precedence Org")
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "self-hosted")
    monkeypatch.setenv("AGENTCC_MANAGED_MODELS_ON_FOR_NEW_ORGS", "true")
    with override_settings(CLOUD_DEPLOYMENT="US"):
        assert default.hosted_managed_models_deployment() is False
        client = MagicMock()
        with patch(PROBE, return_value=client):
            assert default.initial_managed_models(org) == {}
            assert default.ensure_first_org_config(org) is None
        client.get_org_credits.assert_not_called()


@pytest.mark.django_db
def test_bulk_sync_includes_pre_cutoff_hosted_org_with_key_and_no_org_config(
    monkeypatch,
):
    """P1-1: Hosted orgs created before 2026-10-25 with an existing active API
    key and NO AgentccOrgConfig row must be served in both full and paged bulk
    sync with managed_models.enabled=True without writing DB rows, while
    self-hosted stays completely inert."""
    from rest_framework.test import APIClient

    from accounts.models import Organization
    from agentcc.models.api_key import AgentccAPIKey

    config_push.clear_last_bulk_sync()
    org = Organization.objects.create(name="Legacy Key-Only Hosted Org")
    Organization.objects.filter(pk=org.pk).update(
        created_at=datetime(2025, 1, 15, tzinfo=UTC)
    )
    org.refresh_from_db()

    AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        name="pre-existing-key",
        key_prefix="fi_gw_legacy",
        key_hash="a" * 64,
        gateway_key_id="gw-key-legacy-1",
        status=AgentccAPIKey.ACTIVE,
    )
    assert AgentccOrgConfig.no_workspace_objects.filter(organization=org).count() == 0

    admin_token = "0123456789abcdef0123456789abcdef"
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {admin_token}")

    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", admin_token):
        full_resp = client.get("/agentcc/org-configs/bulk/")
        paged_resp = client.get("/agentcc/org-configs/bulk/?limit=50")

    assert full_resp.status_code == 200, full_resp.json()
    full_result = full_resp.json()["result"]
    assert str(org.id) in full_result
    assert full_result[str(org.id)]["managed_models"]["enabled"] is True

    assert paged_resp.status_code == 200, paged_resp.json()
    paged_result = paged_resp.json()["result"]
    assert str(org.id) in paged_result
    assert paged_result[str(org.id)]["managed_models"]["enabled"] is True

    # Bulk GET must remain read-only (replica-safe).
    assert AgentccOrgConfig.no_workspace_objects.filter(organization=org).count() == 0

    # Self-hosted must NOT synthesize entries for key-only orgs.
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "self-hosted")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", admin_token):
        sh_resp = client.get("/agentcc/org-configs/bulk/")
    assert sh_resp.status_code == 200
    assert str(org.id) not in sh_resp.json()["result"]


@pytest.mark.django_db
def test_managed_models_get_bootstraps_config_for_hosted_org_with_no_row(
    auth_client, user, monkeypatch
):
    """P1-1: Hosted org with no AgentccOrgConfig row visiting GET
    /agentcc/managed-models/ creates & pushes version 1 with enabled=True."""
    from accounts.models import Organization

    org = user.organization
    Organization.objects.filter(pk=org.pk).update(
        created_at=datetime(2025, 3, 1, tzinfo=UTC)
    )
    AgentccOrgConfig.no_workspace_objects.filter(organization=org).delete()
    assert AgentccOrgConfig.no_workspace_objects.filter(organization=org).count() == 0

    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    gw = MagicMock()
    gw.get_org_credits.return_value = {"balance_usd": 0.0}
    with (
        patch(STATUS_CLIENT, return_value=gw),
        patch(PROBE, return_value=gw),
        patch("agentcc.services.config_push.push_org_config") as push_mock,
    ):
        resp = auth_client.get("/agentcc/managed-models/")

    assert resp.status_code == 200, resp.json()
    assert resp.json()["result"] == {
        "available": True,
        "enabled": True,
        "balance_usd": 0.0,
    }
    # Does not double-probe get_org_credits.
    gw.get_org_credits.assert_called_once_with(str(org.id))
    active = AgentccOrgConfig.no_workspace_objects.filter(
        organization=org, is_active=True, deleted=False
    ).first()
    assert active is not None
    assert active.managed_models == {"enabled": True}
    push_mock.assert_called_once()


@pytest.mark.django_db
def test_self_hosted_with_managed_provider_respects_stored_enabled(
    auth_client, user, monkeypatch
):
    """P1-2: Self-hosted gateway with its own managed: true provider answers 200
    on credits, so available=True, but enabled MUST follow stored config rather
    than forcing enabled=True."""
    from django.test import override_settings

    org = user.organization
    AgentccOrgConfig.no_workspace_objects.filter(organization=org).delete()
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "self-hosted")
    gw = MagicMock()
    gw.get_org_credits.return_value = {"balance_usd": 10.0, "markup_percent": 0}
    gw.get_catalog.return_value = {
        "providers": [{"provider": "future_agi", "models": 1}],
        "models": [
            {"id": "openai/gpt-4o", "vendor": "openai", "provider": "future_agi"}
        ],
    }

    # Case 1: stored=None -> available=True, enabled=False (and zero DB writes)
    with (
        patch(STATUS_CLIENT, return_value=gw),
        patch("agentcc.services.console_models.get_gateway_client", return_value=gw),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({}, False),
        ),
        override_settings(CLOUD_DEPLOYMENT=""),
    ):
        resp = auth_client.get("/agentcc/managed-models/")
        console = list_console_models(org)

    assert resp.status_code == 200
    assert resp.json()["result"] == {
        "available": True,
        "enabled": False,
        "balance_usd": 10.0,
    }
    assert console["sources"]["managed"]["available"] is True
    assert console["sources"]["managed"]["enabled"] is False
    assert AgentccOrgConfig.no_workspace_objects.filter(organization=org).count() == 0

    # Case 2: credit_summary on self-hosted with managed: true provider and stored={}
    fake_ledger = MagicMock()
    fake_ledger.get_account.return_value = None
    fake_ledger.ledger_balance.return_value = MagicMock(
        credit_total_micros=0, settled_spend_micros=0, balance_micros=0
    )
    fake_ledger.freeze_reason.return_value = None
    zero_state = {
        "granted_version": 0,
        "granted_total_micros": 0,
        "spent_micros": 0,
        "held_micros": 0,
        "available_micros": 0,
    }
    with (
        patch(
            "agentcc.views.managed_credits._gateway_account",
            return_value=(zero_state, None),
        ),
        patch("agentcc.views.managed_credits._billing_available", return_value=False),
        patch(
            "agentcc.views.managed_credits._credits_can_be_bought", return_value=False
        ),
        patch("agentcc.views.managed_credits._balance_exhausted", return_value=True),
        override_settings(CLOUD_DEPLOYMENT=""),
    ):
        summary = managed_credits.credit_summary(fake_ledger, org)

    assert summary["managed_models_available"] is True
    assert summary["enabled"] is False
    assert summary["gateway_warning"] is None

    # Case 3: stored={"enabled": True} -> enabled=True
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, managed_models={"enabled": True}
    )
    with (
        patch(STATUS_CLIENT, return_value=gw),
        override_settings(CLOUD_DEPLOYMENT=""),
    ):
        resp_on = auth_client.get("/agentcc/managed-models/")
    assert resp_on.json()["result"]["enabled"] is True


@pytest.mark.django_db
def test_credit_summary_no_permanent_syncing_for_hosted_org_without_ledger_account(
    monkeypatch,
):
    """P2-1: Hosted org with no ledger account yet and zero gateway spend must
    NOT be trapped in gateway_warning='syncing', while a ledger with version>0
    and zero gateway state MUST still report 'syncing'."""
    from accounts.models import Organization

    org = Organization.objects.create(name="Hosted Zero Ledger Org")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, managed_models={"enabled": True}
    )
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    zero_state = {
        "granted_version": 0,
        "granted_total_micros": 0,
        "spent_micros": 0,
        "held_micros": 0,
        "available_micros": 0,
    }
    fake_ledger = MagicMock()
    fake_ledger.get_account.return_value = None
    fake_ledger.ledger_balance.return_value = MagicMock(
        credit_total_micros=0, settled_spend_micros=0, balance_micros=0
    )
    fake_ledger.freeze_reason.return_value = None

    with (
        patch(
            "agentcc.views.managed_credits._gateway_account",
            return_value=(zero_state, None),
        ),
        patch("agentcc.views.managed_credits._billing_available", return_value=True),
        patch(
            "agentcc.views.managed_credits._credits_can_be_bought", return_value=True
        ),
        patch("agentcc.views.managed_credits._balance_exhausted", return_value=True),
    ):
        summary = managed_credits.credit_summary(fake_ledger, org)

    assert summary["managed_models_available"] is True
    assert summary["enabled"] is True
    assert summary["gateway_warning"] is None
    assert summary["gateway"] is not None

    # Now ledger has version=1 (grant not pushed yet) -> syncing MUST still fire.
    fake_account = MagicMock(
        version=1,
        settled_spend_micros=0,
        low_balance_threshold_micros=None,
        low_balance_alert_enabled=True,
        low_balance_default_micros=None,
        autoreload_enabled=False,
        autoreload_disabled_reason="",
        autoreload_threshold_micros=None,
        autoreload_amount_micros=None,
        autoreload_payment_method_id="",
        autoreload_daily_count_cap=None,
        autoreload_daily_amount_cap_micros=None,
        last_reconciled_at=None,
    )
    fake_ledger.get_account.return_value = fake_account
    with (
        patch(
            "agentcc.views.managed_credits._gateway_account",
            return_value=(zero_state, None),
        ),
        patch("agentcc.views.managed_credits._billing_available", return_value=True),
        patch(
            "agentcc.views.managed_credits._credits_can_be_bought", return_value=True
        ),
        patch("agentcc.views.managed_credits._balance_exhausted", return_value=False),
    ):
        summary_syncing = managed_credits.credit_summary(fake_ledger, org)

    assert summary_syncing["gateway_warning"] == "syncing"
    assert summary_syncing["managed_models_available"] is True
    assert summary_syncing["enabled"] is True


@pytest.mark.django_db
def test_config_push_hosted_enforces_rollout_enabled_and_recovers_invalid_section(
    monkeypatch,
):
    """P2-3: On hosted deployments, rollout candidate managed_models overlays
    enforce enabled=True, and an invalid stored managed_models section falls
    back to {"enabled": True} instead of dropping managed_models to None."""
    from accounts.models import Organization

    org = Organization.objects.create(name="Hosted Rollout & Fallback Org")
    cfg = AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        managed_models={"enabled": False, "unknown_legacy_key": "boom"},
    )

    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "hosted")
    routing = {
        "rollout": {
            "managed_models": {"enabled": False, "allow_data_collection": False},
        }
    }
    pushed_routing = config_push._pushed_rollout_managed_models(
        str(org.id), routing, floor_estimate=True
    )
    assert pushed_routing["rollout"]["managed_models"]["enabled"] is True
    assert pushed_routing["rollout"]["managed_models"]["allow_data_collection"] is False

    # Invalid stored managed_models recovers to {"enabled": True} on hosted.
    with patch(
        "agentcc.services.config_push._assemble_managed_upstream_keys",
        return_value={},
    ):
        payload = config_push._managed_models_payload(
            str(org.id), cfg, with_upstream_keys=True
        )
    assert payload == {"enabled": True}

    # On self-hosted, invalid stored managed_models still drops to None.
    monkeypatch.setenv("AGENTCC_DEPLOYMENT_PROFILE", "self-hosted")
    with patch(
        "agentcc.services.config_push._assemble_managed_upstream_keys",
        return_value={},
    ):
        sh_payload = config_push._managed_models_payload(
            str(org.id), cfg, with_upstream_keys=True
        )
    assert sh_payload is None
