"""
Phase 2: Metering (check_usage) Tests

Tests the pre-check function that gates billable actions.
Unit tests mock Redis. Integration tests need real Redis.
"""

import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings as _settings
from ee.usage.schemas.events import CheckResult
from ee.usage.services.config import BillingConfig
from ee.usage.services.metering import _get_current_period

# billing.yaml ships only with the private cloud overlay; these tests
# resolve real call types/plans from it. Missing-file behavior is covered
# by test_billing_config_missing.py.
pytestmark = pytest.mark.skipif(
    not os.path.exists(
        getattr(
            _settings,
            "BILLING_CONFIG_PATH",
            os.path.join(_settings.BASE_DIR, "billing.yaml"),
        )
    ),
    reason="billing.yaml ships only with the private cloud overlay",
)

# ---------------------------------------------------------------------------
# Unit tests (no Redis needed — mocked)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCheckUsageUnit:
    """Unit tests for check_usage logic. Redis is mocked.

    The free-plan cases test the Redis quota check of an install without the
    Cloud V2 billing package. With that package, Cloud's V2 admission answers
    for a hard-cap plan instead (tested in ee), so its hop is switched off.
    """

    @pytest.fixture(autouse=True)
    def _active_billing_status(self):
        with (
            patch(
                "ee.usage.services.metering._get_cached_billing_status",
                return_value="active",
            ),
            patch(
                "ee.usage.services.metering._check_cloud_v2_usage_admission",
                return_value=None,
            ),
        ):
            yield

    def test_returns_check_result(self):
        """check_usage always returns a CheckResult."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = None  # no pause flag

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert isinstance(result, CheckResult)

    def test_paid_plan_always_allowed(self):
        """PAYG+ plans always pass (soft cap)."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="boost"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = None  # no pause

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.allowed is True

    def test_free_plan_under_limit_allowed(self):
        """Free plan under the limit → allowed."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="free"),
            patch("ee.usage.services.metering._get_lua_sha", return_value="fake_sha"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.evalsha.return_value = 500  # current usage = 500
            mock_r.get.return_value = None  # no pause

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.allowed is True

    def test_free_plan_over_limit_denied(self):
        """Free plan over limit → denied with FREE_TIER_LIMIT."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="free"),
            patch("ee.usage.services.metering._get_lua_sha", return_value="fake_sha"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.evalsha.return_value = -1  # over limit
            mock_r.get.side_effect = lambda k: (
                b"2500" if k.startswith("usage:") else None
            )

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.allowed is False
            assert result.error_code == "FREE_TIER_LIMIT"

    def test_denied_has_upgrade_cta(self):
        """Redis quota denial on a legacy free plan offers Pay-as-you-go (OME-2292)."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="free"),
            patch("ee.usage.services.metering._get_lua_sha", return_value="fake_sha"),
            patch(
                "ee.usage.services.balance_cache.admission_refusal", return_value=None
            ),
            patch(
                "ee.usage.services.metering._check_cloud_v2_usage_admission",
                return_value=None,
            ),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.evalsha.return_value = -1
            mock_r.get.side_effect = lambda k: (
                b"2500" if k.startswith("usage:") else None
            )

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            mock_r.evalsha.assert_called_once()
            assert result.allowed is False
            assert result.error_code == "FREE_TIER_LIMIT"
            assert result.upgrade_cta is not None
            assert result.upgrade_cta.plan == "payg"
            assert result.upgrade_cta.text == "Upgrade to Pay-as-you-go"

    def test_denied_has_dimension(self):
        """Denied result includes the dimension that was checked."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="free"),
            patch("ee.usage.services.metering._get_lua_sha", return_value="fake_sha"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.evalsha.return_value = -1
            mock_r.get.side_effect = lambda k: (
                b"2500" if k.startswith("usage:") else None
            )

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.dimension == "ai_credits"

    def test_budget_pause_blocks_usage(self):
        """Budget pause flag → BUDGET_PAUSED."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            # pause flag is set for ai_credits
            mock_r.get.side_effect = lambda k: (
                "1" if "pause:" in k and "ai_credits" in k else None
            )

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.allowed is False
            assert result.error_code == "BUDGET_PAUSED"

    def test_budget_pause_only_affects_paused_dimension(self):
        """Pause on ai_credits doesn't block gateway_requests."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            # Only ai_credits is paused, not gateway_requests
            mock_r.get.side_effect = lambda k: (
                "1" if "pause:" in k and "ai_credits" in k else None
            )

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "gateway_request")
            assert result.allowed is True

    @pytest.mark.parametrize(
        ("event_type", "counted_under"),
        [
            ("turing_large_evaluator", "eval_judge_runs"),
            ("code_evaluator", "eval_code_checks"),
            ("protect_evaluator", "protect_ai_checks"),
            ("trace_error_analysis", "error_feed_traces"),
            ("falcon_ai_chat", "ai_feature_usd"),
            ("text_call", "simulate_text_tokens"),
        ],
    )
    def test_budget_pause_under_the_pricing_v2_name_blocks_usage(
        self, event_type, counted_under
    ):
        """On a Pricing V2 plan the event is counted, and so paused, under
        another name than its legacy dimension."""
        pytest.importorskip("ee.cloud.billing.pricing_v2")
        paused = {f"pause:org-1:{counted_under}": _get_current_period()}
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_redis.return_value.get.side_effect = paused.get

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", event_type)
            assert result.allowed is False
            assert result.error_code == "BUDGET_PAUSED"
            assert result.dimension == counted_under
            assert check_usage("org-1", "gateway_request").allowed is True

    @pytest.mark.parametrize("scope", ["ai_credits", "eval_judge_runs", "total_spend"])
    @pytest.mark.parametrize("flag", ["2020-01", b"2020-01"])
    def test_a_pause_of_an_earlier_month_refuses_nothing(self, scope, flag):
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_redis.return_value.get.side_effect = {f"pause:org-1:{scope}": flag}.get

            from ee.usage.services.metering import check_usage

            assert check_usage("org-1", "turing_large_evaluator").allowed is True

    def test_the_check_keeps_the_catalog_that_the_admission_reads(self, settings):
        """Cloud V2 names the file by the setting. The check took the default
        path, so each of the two dropped the other's cached catalog."""
        pv2 = pytest.importorskip("ee.cloud.billing.pricing_v2")
        from ee.usage.services import metering

        folder, name = os.path.split(settings.BILLING_CONFIG_PATH)
        settings.BILLING_CONFIG_PATH = os.path.join(folder, ".", name)
        catalog = pv2.load_catalog(settings.BILLING_CONFIG_PATH)

        metering._resolve_v2_call_type_fallback("turing_large_evaluator")
        metering._is_v2_voice_per_minute_retired()

        assert pv2.load_catalog(settings.BILLING_CONFIG_PATH) is catalog

    @pytest.mark.parametrize(
        "event_type", ["turing_large_evaluator", "gateway_request"]
    )
    def test_total_spend_pause_blocks_every_dimension(self, event_type):
        """A total_spend Pause budget writes pause:{org}:total_spend; it must
        block usage on every billable dimension, not just a dimension named
        total_spend (which no event is ever metered under)."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.side_effect = lambda k: (
                "1" if k == "pause:org-1:total_spend" else None
            )

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", event_type)
            assert result.allowed is False
            assert result.error_code == "BUDGET_PAUSED"

    def test_resolves_turing_large_to_ai_credits(self):
        """Event type resolution from billing.yaml."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = None

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.dimension == "ai_credits"

    def test_resolves_observe_add_to_storage(self):
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = None

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "observe_add", amount=1024)
            assert result.dimension == "storage"

    def test_unknown_event_type_allows(self):
        """Unknown event types are allowed (logged for investigation)."""
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = None

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "nonexistent_type_xyz")
            assert result.allowed is True


@pytest.mark.unit
class TestBillingStatusGate:
    """Unpaid (Stripe retries exhausted) blocks billable usage; past_due stays soft."""

    def test_unpaid_status_blocks_usage(self):
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch(
                "ee.usage.services.metering._get_cached_billing_status",
                return_value="unpaid",
            ),
        ):
            mock_redis.return_value = MagicMock()

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.allowed is False
            assert result.error_code == "PAYMENT_REQUIRED"

    def test_past_due_status_does_not_block(self):
        with (
            patch("ee.usage.services.metering.get_redis") as mock_redis,
            patch(
                "ee.usage.services.metering._get_cached_billing_status",
                return_value="past_due",
            ),
            patch("ee.usage.services.metering.get_cached_plan", return_value="payg"),
        ):
            mock_r = MagicMock()
            mock_redis.return_value = mock_r
            mock_r.get.return_value = None

            from ee.usage.services.metering import check_usage

            result = check_usage("org-1", "turing_large_evaluator")
            assert result.allowed is True


@pytest.mark.unit
def test_v2_denied_has_upgrade_cta(monkeypatch):
    """Cloud V2 quota denial offers the upgrade to Team.

    Kept out of TestCheckUsageUnit, whose autouse fixture switches the V2 hop off.
    """
    monkeypatch.setattr(
        "ee.usage.services.metering._get_cached_billing_status", lambda org_id: "active"
    )
    v2 = MagicMock()
    v2.check_v2_usage_admission.return_value = {"allowed": False}
    monkeypatch.setitem(sys.modules, "ee.cloud.billing.entitlements_v2", v2)

    with (
        patch("ee.usage.services.metering.get_redis") as mock_redis,
        patch("ee.usage.services.metering.get_cached_plan", return_value="free"),
        patch("ee.usage.services.balance_cache.admission_refusal", return_value=None),
        patch("accounts.models.organization.Organization.objects.filter") as lookup,
    ):
        mock_redis.return_value.get.return_value = None
        lookup.return_value.first.return_value = None

        from ee.usage.services.metering import check_usage

        result = check_usage("org-1", "turing_large_evaluator")
        v2.check_v2_usage_admission.assert_called_once()
        mock_redis.return_value.evalsha.assert_not_called()
        assert result.allowed is False
        assert result.error_code == "FREE_TIER_LIMIT"
        assert result.upgrade_cta is not None
        assert result.upgrade_cta.plan == "team"
        assert result.upgrade_cta.text == "Upgrade to Team for pay-as-you-go usage"
