"""End-to-end Community OSS vs Enterprise feature-gating parity tests.

Proves the canonical Error Feed Enterprise gating contract across all
OSS-baseline, Community-open, and Enterprise-locked features:

1. In Community OSS mode (``EE_LICENSE_KEY=""``, both OSS image and
   unlicensed self-hosted EE image), every OSS-baseline & Community-open
   feature is allowed (``allowed=True`` in ``/api/capabilities/`` and no
   denial on ``check_ee_feature``).
2. Every Enterprise ``OSS_LOCKED_FEATURES`` entry fails closed in Community
   OSS with HTTP 402 ``FeatureUnavailable`` / ``CapabilityDenied`` (never a
   raw 500 or un-gated pass-through), across ``/api/capabilities/``, DRF
   view license mixins, middleware, SAML SSO, and AI Gateway Enterprise
   controls (Data Masking & Protect Guardrails).
3. When an active Enterprise license IS present, every licensed Enterprise
   feature unlocks cleanly, while features omitted from a partial license
   remain denied with ``LICENSE_FEATURE_MISSING``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.http import JsonResponse
from rest_framework.test import APIRequestFactory

from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.capabilities.registry import (
    FEATURE_REGISTRY,
    OSS_BASELINE_FEATURES,
    OSS_LOCKED_FEATURES,
    PAID_FEATURES,
)
from tfc.capabilities.views import CapabilitiesView
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.licensing.types import (
    DenialReason,
    DeploymentFlavor,
    DeploymentLocation,
    DisplayMode,
    LicenseSnapshot,
    LicenseState,
    LicenseType,
)

preserve_capability_service = capability_testing.preserve_capability_service
pytestmark = pytest.mark.usefixtures("preserve_capability_service")


class _StaticResolver:
    def __init__(self, snapshot: LicenseSnapshot):
        self._snapshot = snapshot

    def get_snapshot(self) -> LicenseSnapshot:
        return self._snapshot


def _snapshot(
    state: LicenseState = LicenseState.ACTIVE,
    features: frozenset[str] = frozenset(),
) -> LicenseSnapshot:
    return LicenseSnapshot(
        state=state,
        license_type=LicenseType.PRODUCTION,
        license_id="lic_oss_ee_parity",
        issued_to="Parity Test Org",
        band="enterprise",
        features=features,
        validated_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )


def _configure_oss_image() -> None:
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
    )


def _configure_self_hosted_ee(snapshot: LicenseSnapshot) -> None:
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_StaticResolver(snapshot),
    )


def _configure_cloud() -> None:
    class _AllCloudPlan:
        def has_feature(self, org_id: str, feature_id: str) -> bool:
            return True

        def get_upgrade_cta(self, org_id: str, feature_id: str) -> dict | None:
            return None

    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        cloud_plan_resolver=_AllCloudPlan(),
    )


EXPECTED_ENTERPRISE_LOCKED = frozenset(
    {
        "error_feed",
        "optimization",
        "falcon_ai",
        "turing_models",
        "protect",
        "instant_eval",
        "insights",
        # Granted with Insights, so Enterprise-only like it.
        "topics",
        "fix_my_agent",
        "audit_logs",
        "scim",
        "project_rbac",
        "custom_roles",
        "data_masking",
        "extended_retention",
        "custom_brand",
        "dedicated_support",
    }
)


class TestCapabilitiesEndpointOSSvsEnterprise:
    """/api/capabilities/ reports the exact OSS vs Enterprise feature matrix."""

    def _fetch_capabilities(self, *, is_staff: bool = True):
        request = APIRequestFactory().get("/api/capabilities/")
        request.user = SimpleNamespace(is_authenticated=True, is_staff=is_staff)
        response = CapabilitiesView().get(request)
        assert response.status_code == 200
        return response.data

    def test_oss_locked_registry_matches_expected_enterprise_set(self):
        assert OSS_LOCKED_FEATURES == EXPECTED_ENTERPRISE_LOCKED
        assert OSS_LOCKED_FEATURES <= PAID_FEATURES
        assert OSS_BASELINE_FEATURES.isdisjoint(OSS_LOCKED_FEATURES)

    def test_community_oss_image_denies_all_enterprise_and_allows_oss(self):
        _configure_oss_image()
        data = self._fetch_capabilities()

        assert data["deployment_flavor"] == DeploymentFlavor.OSS.value
        assert data["display_mode"] == DisplayMode.OSS.value

        features = data["features"]
        assert set(FEATURE_REGISTRY).issubset(set(features))

        for fid in OSS_BASELINE_FEATURES:
            assert features[fid]["allowed"] is True, f"{fid} should be open in OSS"
            assert features[fid]["oss_baseline"] is True

        for fid in PAID_FEATURES - OSS_LOCKED_FEATURES:
            assert features[fid]["allowed"] is True, f"{fid} should be open off-cloud"

        for fid in OSS_LOCKED_FEATURES:
            assert features[fid]["allowed"] is False, f"{fid} must be gated in OSS"
            assert (
                features[fid]["reason_code"] == DenialReason.EE_CODE_UNAVAILABLE.value
            )

    @pytest.mark.parametrize(
        "state,expected_reason",
        [
            (LicenseState.MISSING, DenialReason.LICENSE_MISSING.value),
            (LicenseState.INVALID, DenialReason.LICENSE_INVALID.value),
            (LicenseState.EXPIRED, DenialReason.LICENSE_EXPIRED.value),
            (LicenseState.TRIAL_EXPIRED, DenialReason.LICENSE_TRIAL_EXPIRED.value),
        ],
    )
    def test_self_hosted_without_valid_license_gates_all_enterprise_features(
        self, state, expected_reason
    ):
        _configure_self_hosted_ee(_snapshot(state=state, features=OSS_LOCKED_FEATURES))
        data = self._fetch_capabilities()

        assert data["display_mode"] == DisplayMode.OSS_LOCKED.value
        features = data["features"]

        for fid in OSS_BASELINE_FEATURES:
            assert features[fid]["allowed"] is True
        for fid in OSS_LOCKED_FEATURES:
            assert features[fid]["allowed"] is False
            assert features[fid]["reason_code"] == expected_reason

    def test_active_enterprise_license_unlocks_every_licensed_feature(self):
        _configure_self_hosted_ee(
            _snapshot(state=LicenseState.ACTIVE, features=OSS_LOCKED_FEATURES)
        )
        data = self._fetch_capabilities()

        assert data["display_mode"] == DisplayMode.ENTERPRISE.value
        features = data["features"]
        for fid, fdef in FEATURE_REGISTRY.items():
            # Rollout products, readiness parts and flag-gated (dark launched)
            # features follow their own switch, not the license.
            if (
                fdef.rollout_product is not None
                or fdef.readiness_part is not None
                or fdef.flag_setting is not None
            ):
                continue
            assert features[fid]["allowed"] is True, f"{fid} should unlock with EE key"

    def test_partial_enterprise_license_unlocks_only_included_features(self):
        included = frozenset({"error_feed", "fix_my_agent", "audit_logs"})
        _configure_self_hosted_ee(
            _snapshot(state=LicenseState.ACTIVE, features=included)
        )
        data = self._fetch_capabilities()

        features = data["features"]
        for fid in included:
            assert features[fid]["allowed"] is True
        for fid in OSS_LOCKED_FEATURES - included:
            assert features[fid]["allowed"] is False
            assert (
                features[fid]["reason_code"]
                == DenialReason.LICENSE_FEATURE_MISSING.value
            )


class TestBackendViewAndMiddlewareEnforcement:
    """Every Enterprise endpoint fails closed with HTTP 402 in OSS and unlocks with EE."""

    def test_every_falcon_ai_authenticated_view_carries_license_mixin(self):
        import ast
        from pathlib import Path

        from django.apps import apps

        from ee.falcon_ai._permissions import FalconAILicenseRequired

        expected_by_file = {
            "views.py": {
                "StreamStatusView",
                "ConversationListView",
                "ConversationDetailView",
                "MessageFeedbackView",
                "FileUploadView",
            },
            "views_skills.py": {"SkillListView", "SkillDetailView"},
            "views_memory.py": {"MemoryListView", "MemoryDeleteView"},
            "views_connectors.py": {
                "MCPConnectorListView",
                "MCPConnectorDetailView",
                "MCPConnectorDiscoverView",
                "MCPConnectorTestView",
                "MCPConnectorAuthenticateView",
                "MCPConnectorToolsView",
            },
        }
        falcon_dir = Path(__file__).resolve().parents[3] / "ee" / "falcon_ai"
        for filename, expected_classes in expected_by_file.items():
            tree = ast.parse((falcon_dir / filename).read_text())
            classes = {
                node.name: {
                    getattr(base, "id", getattr(base, "attr", None))
                    for base in node.bases
                }
                for node in tree.body
                if isinstance(node, ast.ClassDef)
            }
            for cls_name in expected_classes:
                assert cls_name in classes, f"{cls_name} missing from {filename}"
                assert "FalconAILicenseRequired" in classes[cls_name], (
                    f"{cls_name} in {filename} missing FalconAILicenseRequired"
                )

        if apps.is_installed("ee.falcon_ai"):
            from ee.falcon_ai.views import ConversationListView

            assert issubclass(ConversationListView, FalconAILicenseRequired)

    def test_falcon_ai_license_mixin_denies_402_in_oss_and_allows_when_licensed(self):
        from rest_framework.views import APIView

        from accounts.authentication import custom_exception_handler
        from ee.falcon_ai._permissions import FalconAILicenseRequired
        from tfc.ee_stub import EEFeatureNotAvailableView

        class _StubFalconView(FalconAILicenseRequired, APIView):
            pass

        req = MagicMock()
        req.organization = SimpleNamespace(id="org-1")
        req.user = SimpleNamespace(is_authenticated=True, organization=req.organization)

        _configure_oss_image()
        view = _StubFalconView()
        with patch("rest_framework.views.APIView.initial", return_value=None):
            with pytest.raises(FeatureUnavailable) as exc_info:
                view.initial(req)
        response = custom_exception_handler(exc_info.value, context={})
        assert response.status_code == 402
        assert response.data["upgrade_required"] is True

        # In Community OSS mode (ee.falcon_ai uninstalled), /falcon-ai/* mounts
        # EEFeatureNotAvailableView, returning clean HTTP 402 (never 404/500).
        stub_resp = EEFeatureNotAvailableView.as_view()(
            APIRequestFactory().get("/falcon-ai/conversations/")
        )
        assert stub_resp.status_code == 402
        assert stub_resp.data["upgrade_required"] is True

        _configure_self_hosted_ee(
            _snapshot(state=LicenseState.ACTIVE, features=frozenset({"falcon_ai"}))
        )
        with patch("rest_framework.views.APIView.initial", return_value=None):
            view.initial(req)  # must not raise

    @pytest.mark.parametrize(
        "path",
        ["/api/audit-logs/", "/api/scim/v2/Users", "/falcon-ai/conversations/"],
    )
    def test_ee_feature_middleware_blocks_402_in_oss_and_allows_when_licensed(
        self, path
    ):
        from ee.usage.middleware.ee import EEFeatureMiddleware

        middleware = EEFeatureMiddleware(lambda req: JsonResponse({"ok": True}))
        request = APIRequestFactory().get(path)

        _configure_self_hosted_ee(_snapshot(state=LicenseState.MISSING))
        with (
            patch("ee.usage.middleware.ee.DeploymentMode.is_cloud", return_value=False),
            patch("ee.usage.middleware.ee.DeploymentMode.is_ee", return_value=False),
            patch("ee.usage.middleware.ee.DeploymentMode.get_mode", return_value="oss"),
        ):
            denied = middleware(request)
        assert denied.status_code == 402

        _configure_self_hosted_ee(
            _snapshot(
                state=LicenseState.ACTIVE,
                features=frozenset({"audit_logs", "scim", "falcon_ai"}),
            )
        )
        with (
            patch("ee.usage.middleware.ee.DeploymentMode.is_cloud", return_value=False),
            patch("ee.usage.middleware.ee.DeploymentMode.is_ee", return_value=True),
            patch("ee.usage.middleware.ee.DeploymentMode.get_mode", return_value="ee"),
        ):
            allowed = middleware(request)
        assert allowed.status_code == 200

    def test_epoch_fix_my_agent_denies_402_in_oss_and_unlocks_with_license(self):
        from accounts.authentication import custom_exception_handler
        from simulate.views.agent_fix import AgentFixRunViewSet

        req = MagicMock()
        org = SimpleNamespace(id="org-1")

        _configure_oss_image()
        view = AgentFixRunViewSet()
        view.action = "list"
        with (
            patch("rest_framework.views.APIView.initial", return_value=None),
            patch("simulate.views.agent_fix.request_organization", return_value=org),
            patch("simulate.views.agent_fix.check_ee_feature", check_ee_feature),
        ):
            with pytest.raises(FeatureUnavailable) as exc_info:
                view.initial(req)
        response = custom_exception_handler(exc_info.value, context={})
        assert response.status_code == 402
        assert response.data["upgrade_required"] is True

        _configure_self_hosted_ee(
            _snapshot(state=LicenseState.ACTIVE, features=frozenset({"fix_my_agent"}))
        )
        with (
            patch("rest_framework.views.APIView.initial", return_value=None),
            patch("simulate.views.agent_fix.request_organization", return_value=org),
            patch("simulate.views.agent_fix.check_ee_feature", check_ee_feature),
        ):
            view.initial(req)  # must not raise

    def test_saml_sso_denies_402_in_oss_and_unlocks_on_ee_and_cloud(self):
        from accounts.authentication import custom_exception_handler
        from saml2_auth.views import IDPUploadViews, _saml_sso_entitled

        _configure_oss_image()
        assert _saml_sso_entitled() is False
        view = IDPUploadViews()
        with patch("rest_framework.views.APIView.initial", return_value=None):
            with pytest.raises(FeatureUnavailable) as exc_info:
                view.initial(MagicMock())
        response = custom_exception_handler(exc_info.value, context={})
        assert response.status_code == 402
        assert response.data["error"]["detail"]["feature"] == "saml_sso"
        assert response.data["upgrade_required"] is True

        _configure_self_hosted_ee(_snapshot(state=LicenseState.MISSING))
        assert _saml_sso_entitled() is False

        _configure_self_hosted_ee(_snapshot(state=LicenseState.EXPIRED))
        assert _saml_sso_entitled() is False

        _configure_self_hosted_ee(
            _snapshot(state=LicenseState.ACTIVE, features=frozenset({"scim"}))
        )
        assert _saml_sso_entitled() is True
        with patch("rest_framework.views.APIView.initial", return_value=None):
            view.initial(MagicMock())  # must not raise

        _configure_cloud()
        assert _saml_sso_entitled() is True

    def test_gateway_data_masking_and_protect_helpers_distinguish_oss_vs_ee(self):
        from agentcc.views.org_config import (
            _has_active_data_masking,
            _has_enabled_protect_guardrail,
        )

        # Basic OSS gateway saves (empty/disabled privacy & BYOK guardrails)
        assert _has_active_data_masking(None) is False
        assert _has_active_data_masking({}) is False
        assert _has_active_data_masking({"enabled": False}) is False
        assert _has_active_data_masking({"enabled": False, "mode": "none"}) is False
        assert (
            _has_enabled_protect_guardrail(
                {
                    "checks": {
                        "llama-guard": {"enabled": True, "provider": "llama_guard"}
                    }
                }
            )
            is False
        )
        assert (
            _has_enabled_protect_guardrail(
                {
                    "checks": {
                        "futureagi-eval": {"enabled": False, "provider": "futureagi"}
                    }
                }
            )
            is False
        )

        # Enterprise Data Masking & Protect guardrails
        assert _has_active_data_masking({"enabled": True}) is True
        assert _has_active_data_masking({"masking": {"enabled": True}}) is True
        assert (
            _has_active_data_masking(
                {"redact_patterns": [{"name": "ssn", "pattern": r"\d{3}-\d{2}-\d{4}"}]}
            )
            is True
        )
        assert (
            _has_enabled_protect_guardrail(
                {
                    "checks": {
                        "futureagi-eval": {"enabled": True, "provider": "futureagi"}
                    }
                }
            )
            is True
        )
        assert (
            _has_enabled_protect_guardrail(
                {"rules": [{"name": "futureagi-eval", "enabled": True}]}
            )
            is True
        )

    def test_gateway_audit_export_helper_distinguishes_oss_vs_ee(self):
        from agentcc.views.org_config import _has_active_audit_export

        assert _has_active_audit_export(None) is False
        assert _has_active_audit_export({}) is False
        assert _has_active_audit_export({"enabled": False, "sinks": []}) is False
        assert _has_active_audit_export({"enabled": True}) is True
        assert (
            _has_active_audit_export(
                {"sinks": [{"type": "webhook", "url": "https://siem.example.test"}]}
            )
            is True
        )

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "feature,sections",
        [
            (EEFeature.DATA_MASKING, {"privacy": {"enabled": True}}),
            (
                EEFeature.PROTECT,
                {
                    "guardrails": {
                        "checks": {
                            "futureagi-eval": {"enabled": True, "provider": "futureagi"}
                        }
                    }
                },
            ),
            (
                EEFeature.AUDIT_LOGS,
                {"audit": {"enabled": True, "sinks": [{"type": "stdout"}]}},
            ),
        ],
        ids=lambda value: getattr(value, "value", ""),
    )
    def test_gateway_settings_deny_402_in_oss_and_unlock_with_ee(
        self, feature, sections
    ):
        from accounts.authentication import custom_exception_handler
        from agentcc.models import AgentccOrgConfig
        from agentcc.services.config_licence import require_licence_to_turn_on

        config = AgentccOrgConfig(organization_id=uuid4(), **sections)

        _configure_oss_image()
        with pytest.raises(FeatureUnavailable) as exc_info:
            require_licence_to_turn_on(None, config, self_hosted=[feature])
        response = custom_exception_handler(exc_info.value, context={})
        assert response.status_code == 402
        assert response.data["error"]["detail"]["feature"] == feature.value
        # A version that already runs it is kept. Other routes of a self-hosted
        # install check audit export only.
        require_licence_to_turn_on(config, config, self_hosted=[feature])
        if feature is EEFeature.AUDIT_LOGS:
            with pytest.raises(FeatureUnavailable):
                require_licence_to_turn_on(None, config)
        else:
            require_licence_to_turn_on(None, config)

        _configure_self_hosted_ee(
            _snapshot(state=LicenseState.ACTIVE, features=frozenset({feature.value}))
        )
        require_licence_to_turn_on(None, config, self_hosted=[feature])


class TestOptimizationPolicy:
    def test_rest_editor_preserves_job_binding_and_cloud_plan(self) -> None:
        from model_hub.views.prompt_template import PromptTemplateViewSet

        request = SimpleNamespace(organization=SimpleNamespace(id="org-a"))
        view: Any = PromptTemplateViewSet()
        _configure_oss_image()
        # Only the socket binds live jobs. REST must keep its existing refusal.
        for action in (view.generate_prompt, view.improve_prompt):
            response = action(request)
            assert response.status_code == 503
            assert response.data["code"] == "prompt_job_unavailable"

        plan = MagicMock()
        plan.has_feature.return_value = False
        plan.get_upgrade_cta.return_value = None
        service.configure(
            flavor=DeploymentFlavor.CLOUD,
            location=DeploymentLocation.CLOUD,
            cloud_plan_resolver=plan,
        )
        with pytest.raises(FeatureUnavailable):
            view.improve_prompt(request)
        plan.has_feature.assert_called_once_with("org-a", "optimization")
        assert view.generate_prompt(request).status_code == 503

    def test_cloud_history_keeps_its_plan_check(self) -> None:
        from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
        from tfc.capabilities.optimization import check_self_hosted_optimization

        plan = MagicMock()
        plan.has_feature.return_value = False
        plan.get_upgrade_cta.return_value = None
        service.configure(
            flavor=DeploymentFlavor.CLOUD,
            location=DeploymentLocation.CLOUD,
            cloud_plan_resolver=plan,
        )
        # Simulation never had a Cloud optimization plan gate.
        check_self_hosted_optimization()
        check_self_hosted_optimization(activity=True)
        plan.has_feature.assert_not_called()
        view = DatasetOptimizationViewSet()
        view.action = "list"
        request = SimpleNamespace(organization=SimpleNamespace(id="org-a"))
        with (
            patch("rest_framework.views.APIView.initial"),
            pytest.raises(FeatureUnavailable),
        ):
            view.initial(request)
        plan.has_feature.assert_called_once_with("org-a", "optimization")
