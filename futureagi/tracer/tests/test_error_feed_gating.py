"""Error-feed license gating + opened-gate regressions.

Error feed is the license-reserved feature: the code is public, but the
API denies (HTTP 402) without an entitlement. Scenarios, optimization
endpoints, and TTS voice creation ship open — the gates the licensing PR
added to them must stay out.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
    LicenseType,
)
from tracer.views.feed._permissions import ErrorFeedLicenseRequired

preserve_capability_service = capability_testing.preserve_capability_service

pytestmark = pytest.mark.usefixtures("preserve_capability_service")


class _FakeResolver:
    def __init__(self, snapshot: LicenseSnapshot):
        self._snapshot = snapshot

    def get_snapshot(self) -> LicenseSnapshot:
        return self._snapshot


def _snapshot(state: LicenseState, features: frozenset[str]) -> LicenseSnapshot:
    return LicenseSnapshot(
        state=state,
        license_type=LicenseType.PRODUCTION,
        license_id="lic_test",
        band="enterprise",
        features=features,
        validated_at=datetime(2025, 6, 1, tzinfo=UTC),
    )


def _configure_ee(snapshot: LicenseSnapshot) -> None:
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_FakeResolver(snapshot),
    )


def _configure_oss() -> None:
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
    )


class TestErrorFeedGate:
    def test_oss_denies_error_feed(self):
        _configure_oss()
        with pytest.raises(FeatureUnavailable):
            check_ee_feature(EEFeature.ERROR_FEED, org_id="org_1")

    def test_ee_license_without_error_feed_denies(self):
        _configure_ee(
            _snapshot(LicenseState.ACTIVE, frozenset({"voice_sim", "falcon_ai"}))
        )
        with pytest.raises(FeatureUnavailable):
            check_ee_feature(EEFeature.ERROR_FEED, org_id="org_1")

    def test_ee_expired_license_denies(self):
        _configure_ee(_snapshot(LicenseState.EXPIRED, frozenset({"error_feed"})))
        with pytest.raises(FeatureUnavailable):
            check_ee_feature(EEFeature.ERROR_FEED, org_id="org_1")

    def test_ee_active_license_with_error_feed_allows(self):
        _configure_ee(_snapshot(LicenseState.ACTIVE, frozenset({"error_feed"})))
        check_ee_feature(EEFeature.ERROR_FEED, org_id="org_1")

    def test_every_feed_view_carries_the_license_mixin(self):
        from tracer.views.feed.detail_view import FeedDetailView
        from tracer.views.feed.linear_issue_view import (
            CreateLinearIssueView,
            LinearTeamsView,
        )
        from tracer.views.feed.list_view import FeedListView, FeedStatsView
        from tracer.views.feed.tab_views import (
            FeedDeepAnalysisView,
            FeedOverviewView,
            FeedRcaTraceView,
            FeedRootCauseView,
            FeedSidebarView,
            FeedTracesView,
            FeedTrendsView,
        )

        for view in (
            FeedListView,
            FeedStatsView,
            FeedDetailView,
            FeedOverviewView,
            FeedTracesView,
            FeedTrendsView,
            FeedSidebarView,
            FeedRootCauseView,
            FeedRcaTraceView,
            FeedDeepAnalysisView,
            CreateLinearIssueView,
            LinearTeamsView,
        ):
            assert issubclass(view, ErrorFeedLicenseRequired), (
                f"{view.__name__} lost the error-feed license gate"
            )


class TestOpenedGates:
    """The licensing PR gated surfaces that ship open."""

    def test_scenarios_open_on_oss(self):
        _configure_oss()
        check_ee_feature(EEFeature.SCENARIOS, org_id="org_1")  # must not raise

    def test_scenarios_open_on_unlicensed_ee(self):
        _configure_ee(_snapshot(LicenseState.EXPIRED, frozenset()))
        check_ee_feature(EEFeature.SCENARIOS, org_id="org_1")  # must not raise


class TestTwoTierGating:
    """Paid features are cloud-plan products; only oss_locked features
    require a license off-cloud."""

    @pytest.mark.parametrize(
        "feature",
        ["optimization", "synthetic_data", "jev_models", "scenarios"],
    )
    def test_unlocked_paid_features_open_on_oss(self, feature):
        _configure_oss()
        check_ee_feature(feature, org_id="org_1")  # must not raise

    @pytest.mark.parametrize("feature", ["optimization", "agentic_eval", "jev_models"])
    def test_unlocked_paid_features_open_on_unlicensed_ee(self, feature):
        _configure_ee(_snapshot(LicenseState.EXPIRED, frozenset()))
        check_ee_feature(feature, org_id="org_1")  # must not raise

    @pytest.mark.parametrize(
        "feature",
        [
            "turing_models",
            "falcon_ai",
            "protect",
            "instant_eval",
            "insights",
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
        ],
    )
    def test_locked_features_deny_on_oss(self, feature):
        _configure_oss()
        with pytest.raises(FeatureUnavailable):
            check_ee_feature(feature, org_id="org_1")

    def test_locked_set_is_exactly_the_reserved_features(self):
        from tfc.capabilities.registry import OSS_LOCKED_FEATURES, PAID_FEATURES

        # Jev is Community (open off-cloud); Error Feed, Instant eval,
        # Insights, Epoch, managed AI, and Enterprise security/governance/
        # privacy/retention features are Enterprise-only off-cloud. Topics is
        # entitled as part of Insights, so it is Enterprise-only too: unlocked,
        # it would run free off-cloud while the Insights grant that opens it
        # stays locked.
        assert OSS_LOCKED_FEATURES == frozenset(
            {
                "falcon_ai",
                "turing_models",
                "protect",
                "error_feed",
                "instant_eval",
                "insights",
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
        assert OSS_LOCKED_FEATURES <= PAID_FEATURES


class TestCanCreateSelfHostedUncapped:
    """Count limits are a cloud-plan concept; self-hosted is uncapped."""

    def test_self_hosted_allows_over_any_limit(self):
        from tfc.ee_gating import check_ee_can_create

        # test env is self-hosted (no cloud secret) → no raise at any count
        check_ee_can_create("monitors", org_id="org_1", current_count=10_000)

    def test_cloud_still_enforces_limits(self):
        from unittest.mock import patch

        from tfc.ee_gating import check_ee_can_create

        class _Deny:
            allowed = False
            reason = "limit reached"
            upgrade_cta = None
            error_code = "ENTITLEMENT_DENIED"

        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch(
                "ee.usage.services.entitlements.Entitlements.can_create",
                return_value=_Deny(),
            ),
        ):
            with pytest.raises(FeatureUnavailable):
                check_ee_can_create("monitors", org_id="org_1", current_count=3)
