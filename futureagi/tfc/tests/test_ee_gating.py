"""Tests for the EE gating layer in `tfc.ee_gating`.

Covers:
- `FeatureUnavailable` surfaces as HTTP 402 via `custom_exception_handler`.
- `is_oss()` probes via `has_ee("ee.usage")`.
- `require_ee_feature` denies when ee is absent.
- `_ee_stub` and `_ee_activity_stub` raise the right exception types.
- `EEFeature` enum mirrors the canonical paid capability registry.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status as drf_status

from tfc.capabilities import testing as capability_testing
from tfc.capabilities.registry import PAID_FEATURES
from tfc.ee_gating import (
    EE_FEATURES_OSS,
    EEFeature,
    EEResource,
    FeatureUnavailable,
    check_ee_can_create,
    check_ee_feature,
    is_oss,
    require_ee_feature,
)
from tfc.ee_loader import has_ee

check_capability_isolation = capability_testing.check_capability_isolation

# ── FeatureUnavailable ────────────────────────────────────────────────────


class TestFeatureUnavailable:
    def test_status_code_is_402(self):
        exc = FeatureUnavailable(EEFeature.SCIM)
        assert exc.status_code == drf_status.HTTP_402_PAYMENT_REQUIRED

    def test_carries_feature_name(self):
        exc = FeatureUnavailable(EEFeature.CUSTOM_ROLES)
        assert exc.feature == "custom_roles"

    def test_accepts_plain_string(self):
        exc = FeatureUnavailable("ad_hoc_feature")
        assert exc.feature == "ad_hoc_feature"

    def test_default_code_is_entitlement_denied(self):
        exc = FeatureUnavailable(EEFeature.SCIM)
        assert exc.default_code == "ENTITLEMENT_DENIED"

    def test_custom_exception_handler_returns_402(self):
        """FeatureUnavailable should reach custom_exception_handler as 402
        with the structured payload the frontend expects."""
        from accounts.authentication import custom_exception_handler

        exc = FeatureUnavailable(EEFeature.AUDIT_LOGS)
        response = custom_exception_handler(exc, context={})

        assert response.status_code == 402
        assert response.data["status"] is False
        assert response.data["error"]["code"] == "ENTITLEMENT_DENIED"
        assert response.data["error"]["detail"]["feature"] == "audit_logs"
        assert response.data["upgrade_required"] is True
        # upgrade_cta should not appear unless explicitly provided.
        assert "upgrade_cta" not in response.data

    def test_upgrade_cta_threaded_through_to_response(self):
        """Cloud denials carry upgrade_cta — the exception handler must
        surface it so the FE upsell banner can render targeted copy."""
        from accounts.authentication import custom_exception_handler

        cta = {"plan": "scale", "url": "/billing/upgrade", "text": "Upgrade to Scale"}
        exc = FeatureUnavailable(EEFeature.OPTIMIZATION, upgrade_cta=cta)
        response = custom_exception_handler(exc, context={})

        assert response.status_code == 402
        assert response.data["upgrade_cta"] == cta

    def test_custom_exception_handler_uses_instance_code_and_metadata(self):
        from accounts.authentication import custom_exception_handler

        exc = FeatureUnavailable(
            EEResource.ANNOTATION_QUEUES,
            detail="You've reached the 10 annotation queues limit (11 existing).",
            code="ENTITLEMENT_LIMIT",
            metadata={"current_usage": 11, "limit": 10, "resource": "queues"},
        )
        response = custom_exception_handler(exc, context={})

        assert response.status_code == 402
        assert response.data["error"]["code"] == "ENTITLEMENT_LIMIT"
        assert response.data["error"]["detail"] == {
            "feature": "queues",
            "resource": "queues",
            "current_usage": 11,
            "limit": 10,
        }


# ── is_oss ────────────────────────────────────────────────────────────────


class TestIsOss:
    def setup_method(self):
        is_oss.cache_clear()

    def teardown_method(self):
        is_oss.cache_clear()

    def test_oss_when_ee_not_installed(self):
        with patch("tfc.ee_gating.has_ee", return_value=False):
            assert is_oss() is True

    def test_delegates_to_deployment_mode_when_ee_present(self):
        """When ee/ is installed, is_oss() must defer to DeploymentMode."""
        if not has_ee("ee.usage"):
            pytest.skip("ee/ not present — only meaningful with ee/ installed")

        DeploymentMode = pytest.importorskip("ee.usage.deployment").DeploymentMode

        # Force DeploymentMode.is_oss() to return True; is_oss() should too.
        with patch.object(DeploymentMode, "is_oss", return_value=True):
            assert is_oss() is True

        is_oss.cache_clear()
        with patch.object(DeploymentMode, "is_oss", return_value=False):
            assert is_oss() is False


# ── check_ee_feature / require_ee_feature ─────────────────────────────────


class TestCheckEEFeature:
    def setup_method(self):
        is_oss.cache_clear()

    def test_oss_denies_locked_feature(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=True),
        ):
            with pytest.raises(FeatureUnavailable) as exc_info:
                check_ee_feature(EEFeature.PROTECT)
            assert exc_info.value.feature == "protect"

    def test_oss_allows_unlocked_paid_feature(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=True),
        ):
            check_ee_feature(EEFeature.AGENTIC_EVAL)  # unlocked → free off-cloud

    @pytest.mark.parametrize(
        "feature",
        [
            EEFeature.ERROR_FEED,
            EEFeature.SCIM,
            EEFeature.AUDIT_LOGS,
            EEFeature.CUSTOM_ROLES,
            EEFeature.PROJECT_RBAC,
            EEFeature.DATA_MASKING,
            EEFeature.EXTENDED_RETENTION,
            EEFeature.FIX_MY_AGENT,
            EEFeature.OPTIMIZATION,
        ],
    )
    def test_oss_denies_enterprise_locked_features_in_fallback(self, feature):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=True),
        ):
            with pytest.raises(FeatureUnavailable) as exc_info:
                check_ee_feature(feature)
            assert exc_info.value.feature == feature.value

    def test_oss_denies_with_activity_flag(self):
        """activity=True must raise a Temporal ApplicationError (non-retryable)."""
        from temporalio.exceptions import ApplicationError

        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=True),
        ):
            with pytest.raises(ApplicationError) as exc_info:
                check_ee_feature(EEFeature.PROTECT, activity=True)
            assert exc_info.value.non_retryable is True
            assert exc_info.value.type == "FeatureUnavailable"

    def test_non_oss_without_org_id_uses_global_license(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
            patch(
                "ee.usage.services.entitlements.Entitlements.has_feature_unified",
                return_value=True,
            ) as has_feature,
        ):
            check_ee_feature(EEFeature.SCIM)

        has_feature.assert_called_once_with("", "scim")

    def test_cloud_without_org_id_denies(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_feature(EEFeature.SCIM)

    def test_malformed_entitlement_result_denies(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch(
                "ee.usage.services.entitlements.Entitlements.has_feature_unified",
                return_value="yes",
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_feature(EEFeature.SCIM, org_id="org-1")

    def test_entitlement_resolver_failure_denies(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch(
                "ee.usage.services.entitlements.Entitlements.has_feature_unified",
                side_effect=RuntimeError("resolver unavailable"),
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_feature(EEFeature.SCIM, org_id="org-1")

    def test_entitlement_import_failure_denies(self):
        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch.dict(
                sys.modules,
                {"ee.usage.services.entitlements": None},
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_feature(EEFeature.SCIM, org_id="org-1")

    def test_non_ee_feature_passes_in_oss(self):
        """A string that isn't in EE_FEATURES_OSS must not be denied.
        Prevents footgun where a typo (e.g. 'tracing') would 402 users on
        deployments without ee/.
        """
        with patch("tfc.ee_gating.is_oss", return_value=True):
            check_ee_feature("tracing")  # must not raise
            check_ee_feature("datasets")  # core feature, not EE
            check_ee_feature("knowledge_base")
            check_ee_feature("review_workflow")


class TestRaiseDeniedLogs:
    def test_denial_emits_structured_log(self, caplog):
        """Ops/analytics need visibility into which EE features users are
        hitting. _raise_denied must emit a structured log on every deny.
        """
        import logging

        from tfc.ee_gating import _raise_denied

        caplog.set_level(logging.INFO, logger="tfc.ee_gating")
        with pytest.raises(FeatureUnavailable):
            _raise_denied("knowledge_base", activity=False)

        matches = [r for r in caplog.records if r.message == "ee_feature_denied"]
        assert matches, "expected ee_feature_denied log record"
        assert matches[0].feature == "knowledge_base"
        assert matches[0].activity is False


class TestRequireEEFeatureDecorator:
    def setup_method(self):
        is_oss.cache_clear()

    def test_sync_fn_denied_in_oss(self):
        @require_ee_feature(EEFeature.ERROR_FEED)
        def endpoint():
            return "ok"

        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=True),
        ):
            with pytest.raises(FeatureUnavailable):
                endpoint()

    def test_sync_fn_passes_in_ee(self):
        @require_ee_feature(EEFeature.OPTIMIZATION)
        def endpoint():
            return "ok"

        with (
            patch("tfc.ee_gating._try_capability_service", return_value=False),
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
            patch(
                "ee.usage.services.entitlements.Entitlements.has_feature_unified",
                return_value=True,
            ) as has_feature,
        ):
            assert endpoint() == "ok"
        has_feature.assert_called_once_with("", "optimization")


# ── Stubs ─────────────────────────────────────────────────────────────────


class TestEEStub:
    def test_ee_stub_raises_feature_unavailable(self):
        from tfc.ee_stub import _ee_stub

        Stub = _ee_stub("FakeThing")
        with pytest.raises(FeatureUnavailable) as exc_info:
            Stub(1, 2, keyword="x")
        assert exc_info.value.feature == "FakeThing"

    def test_ee_activity_stub_raises_application_error(self):
        from temporalio.exceptions import ApplicationError

        from tfc.ee_stub import _ee_activity_stub

        Stub = _ee_activity_stub("FakeActivity")
        with pytest.raises(ApplicationError) as exc_info:
            Stub()
        assert exc_info.value.non_retryable is True


# ── EEFeature enum <-> EE_FEATURES parity ────────────────────────────────


class TestEEFeatureMirror:
    def test_ee_features_oss_mirror_matches_enum(self):
        assert EE_FEATURES_OSS == frozenset(f.value for f in EEFeature)
        assert EE_FEATURES_OSS == PAID_FEATURES

    def test_ee_features_oss_matches_ee_source_when_present(self):
        """The EE compatibility alias must use the canonical paid registry."""
        if not has_ee("ee.usage"):
            pytest.skip("ee/ not present")

        EE_FEATURES_SOURCE = pytest.importorskip("ee.usage.deployment").EE_FEATURES

        assert EE_FEATURES_OSS == EE_FEATURES_SOURCE, (
            "tfc.ee_gating.EEFeature has drifted from ee.usage.deployment."
            "EE_FEATURES. Add/remove members to keep them in sync."
        )


# ── check_ee_can_create ───────────────────────────────────────────────────


class TestCheckEECanCreate:
    def setup_method(self):
        is_oss.cache_clear()

    def test_self_hosted_uncapped(self):
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False):
            check_ee_can_create(
                EEResource.GATEWAY_WEBHOOKS, org_id="org-1", current_count=10_000
            )  # count limits are cloud-only — must not raise

    def test_missing_org_id_denies(self):
        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            with pytest.raises(FeatureUnavailable):
                check_ee_can_create(
                    EEResource.GATEWAY_WEBHOOKS,
                    org_id=None,
                    current_count=0,
                )

    def test_entitlement_import_failure_denies(self):
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch.dict(
                sys.modules,
                {"ee.usage.services.entitlements": None},
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_can_create(
                    EEResource.GATEWAY_WEBHOOKS,
                    org_id="org-1",
                    current_count=0,
                )

    def test_entitlement_resolver_failure_denies(self):
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                side_effect=RuntimeError("resolver unavailable"),
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_can_create(
                    EEResource.GATEWAY_WEBHOOKS,
                    org_id="org-1",
                    current_count=0,
                )

    def test_missing_allowed_result_denies(self):
        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                return_value=SimpleNamespace(),
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_can_create(
                    EEResource.GATEWAY_WEBHOOKS,
                    org_id="org-1",
                    current_count=0,
                )

    def test_entitlement_limit_metadata_threads_to_exception(self):
        result = SimpleNamespace(
            allowed=False,
            reason="You've reached the 10 annotation queues limit (11 existing).",
            error_code="ENTITLEMENT_LIMIT",
            current_usage=11,
            limit=10,
            upgrade_cta=None,
        )

        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                return_value=result,
            ) as can_create,
        ):
            with pytest.raises(FeatureUnavailable) as exc_info:
                check_ee_can_create(
                    EEResource.ANNOTATION_QUEUES,
                    org_id="org-1",
                    current_count=11,
                )

        can_create.assert_called_once_with("org-1", "queues", 11)
        assert exc_info.value.error_code == "ENTITLEMENT_LIMIT"
        assert exc_info.value.metadata == {
            "resource": "queues",
            "current_usage": 11,
            "limit": 10,
        }


class TestCloudBillingBoundaryPorts:
    def test_oss_defaults_without_cloud_billing(self):
        from tfc.ee_gating import (
            org_has_simulation_time_free,
            org_stores_logs_as_before,
            org_uses_v2_first,
        )

        with patch("tfc.ee_gating.is_oss", return_value=True):
            assert org_stores_logs_as_before("org-1") is False
            assert org_uses_v2_first("org-1") is True
            assert org_has_simulation_time_free("org-1", "2026-12") is False

    def test_delegates_to_cloud_billing_when_present(self):
        import sys
        from types import SimpleNamespace

        from tfc.ee_gating import (
            org_has_simulation_time_free,
            org_stores_logs_as_before,
            org_uses_v2_first,
        )

        class FakeCompanies:
            def __init__(self, org_ids):
                self.org_ids = org_ids

            def has_simulation_time_free(self, org_id, month, *, on_new_names):
                return (
                    org_id == "org-legacy" and month == "2026-12" and not on_new_names
                )

        fake_existing = SimpleNamespace(
            stores_logs_as_before=lambda oid: oid == "org-legacy",
            Companies=FakeCompanies,
        )
        fake_consumer = SimpleNamespace(
            org_uses_v2_first=lambda oid, _cache=None, _companies=None: (
                oid != "org-legacy"
            )
        )
        fake_billing = SimpleNamespace(
            consumer=fake_consumer, existing_companies=fake_existing
        )
        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch.dict(
                sys.modules,
                {
                    "ee.cloud": SimpleNamespace(billing=fake_billing),
                    "ee.cloud.billing": fake_billing,
                    "ee.cloud.billing.consumer": fake_consumer,
                    "ee.cloud.billing.existing_companies": fake_existing,
                },
            ),
        ):
            assert org_stores_logs_as_before("org-legacy") is True
            assert org_stores_logs_as_before("org-v2") is False
            assert org_uses_v2_first("org-legacy") is False
            assert org_uses_v2_first("org-v2") is True
            assert org_has_simulation_time_free("org-legacy", "2026-12") is True
            assert org_has_simulation_time_free("org-v2", "2026-12") is False

    def test_falls_back_to_private_port_on_pinned_ee_and_propagates_runtime_errors(
        self,
    ):
        import sys
        from types import SimpleNamespace

        from simulate.services.harness_usage import _org_uses_v2_pricing
        from tfc.ee_gating import org_uses_v2_first

        legacy_consumer = SimpleNamespace(
            _org_uses_v2_first=lambda oid, _cache=None, _companies=None: (
                oid != "org-legacy"
            )
        )
        legacy_billing = SimpleNamespace(consumer=legacy_consumer)
        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch.dict(
                sys.modules,
                {
                    "ee.cloud": SimpleNamespace(billing=legacy_billing),
                    "ee.cloud.billing": legacy_billing,
                    "ee.cloud.billing.consumer": legacy_consumer,
                },
            ),
        ):
            assert org_uses_v2_first("org-legacy") is False
            assert _org_uses_v2_pricing("org-legacy") is False

        def _boom(_oid, _cache=None, _companies=None):
            raise RuntimeError("billing database unavailable")

        broken_consumer = SimpleNamespace(org_uses_v2_first=_boom)
        broken_billing = SimpleNamespace(consumer=broken_consumer)
        with (
            patch("tfc.ee_gating.is_oss", return_value=False),
            patch.dict(
                sys.modules,
                {
                    "ee.cloud": SimpleNamespace(billing=broken_billing),
                    "ee.cloud.billing": broken_billing,
                    "ee.cloud.billing.consumer": broken_consumer,
                },
            ),
        ):
            with pytest.raises(RuntimeError, match="billing database unavailable"):
                org_uses_v2_first("org-1")
            with pytest.raises(RuntimeError, match="billing database unavailable"):
                _org_uses_v2_pricing("org-1")

        # OSS mode still returns True without importing Cloud billing.
        with patch("tfc.ee_gating.is_oss", return_value=True):
            assert _org_uses_v2_pricing("org-1") is True
