"""Request log retention budget-period floor validation."""

import uuid
from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.budget_periods import effective_budget_periods
from agentcc.services.config_push import OrgConfigRejected, validate_org_config
from agentcc.services.retention import retention_floor_days


def _config(*, budgets=None, privacy=None):
    return AgentccOrgConfig(
        organization_id=uuid.uuid4(),
        version=1,
        budgets=budgets or {},
        privacy=privacy or {},
    )


class TestRetentionFloorDays:
    def test_no_budgets_returns_zero(self):
        assert retention_floor_days({}) == 0
        assert retention_floor_days(None) == 0

    @pytest.mark.parametrize(
        "period,expected",
        [
            ("daily", 1),
            ("weekly", 7),
            ("monthly", 31),
            ("total", None),
        ],
    )
    def test_single_org_period_mapping(self, period, expected):
        budgets = {"org_limit": {"limit": 100, "period": period}}
        assert retention_floor_days(budgets) == expected

    def test_longest_period_wins_across_hierarchy(self):
        weekly_wins = {
            "org_limit": {"limit": 100, "period": "daily"},
            "teams": {"eng": {"limit": 50, "period": "weekly"}},
        }
        assert retention_floor_days(weekly_wins) == 7

        monthly_wins = {
            "org_limit": {"limit": 100, "period": "weekly"},
            "users": {"alice": {"limit": 20, "period": "monthly"}},
        }
        assert retention_floor_days(monthly_wins) == 31

        total_wins = {
            "org_limit": {"limit": 100, "period": "monthly"},
            "keys": {"k1": {"limit": 10, "period": "total"}},
        }
        assert retention_floor_days(total_wins) is None


@patch("agentcc.services.config_push._assemble_providers", return_value={})
class TestValidateOrgConfigRetentionBudgetFloor:
    def test_monthly_budget_rejects_request_log_days_below_31(self, _providers):
        budgets = {"org_limit": {"limit": 100, "period": "monthly"}}
        assert effective_budget_periods(budgets) == {("org", ""): "monthly"}

        cfg = _config(
            budgets=budgets,
            privacy={"retention": {"request_log_days": 1}},
        )
        with pytest.raises(OrgConfigRejected, match=r"request_log_days.*at least 31"):
            validate_org_config(cfg)

    def test_monthly_budget_rejects_attempt_days_below_31(self, _providers):
        budgets = {"org_limit": {"limit": 100, "period": "monthly"}}
        cfg = _config(
            budgets=budgets,
            privacy={"retention": {"request_log_days": 31, "attempt_days": 7}},
        )
        with pytest.raises(OrgConfigRejected, match=r"attempt_days.*at least 31"):
            validate_org_config(cfg)

    def test_weekly_budget_enforces_7_day_floor(self, _providers):
        budgets = {"org_limit": {"limit": 100, "period": "weekly"}}
        too_short = _config(
            budgets=budgets,
            privacy={"retention": {"request_log_days": 6}},
        )
        with pytest.raises(OrgConfigRejected, match=r"request_log_days.*at least 7"):
            validate_org_config(too_short)

        ok = _config(
            budgets=budgets,
            privacy={"retention": {"request_log_days": 7}},
        )
        validate_org_config(ok)

    def test_total_budget_refuses_any_set_ttl(self, _providers):
        budgets = {"org_limit": {"limit": 100, "period": "total"}}
        cfg = _config(
            budgets=budgets,
            privacy={"retention": {"request_log_days": 36500}},
        )
        with pytest.raises(OrgConfigRejected, match=r"request_log_days.*budget"):
            validate_org_config(cfg)

        attempt_cfg = _config(
            budgets=budgets,
            privacy={"retention": {"attempt_days": 36500}},
        )
        with pytest.raises(OrgConfigRejected, match=r"attempt_days.*budget"):
            validate_org_config(attempt_cfg)

        unset_cfg = _config(
            budgets=budgets,
            privacy={"retention": {"request_log_days": None}},
        )
        validate_org_config(unset_cfg)

    def test_controls_monthly_31_and_no_budget_1_accepted(self, _providers):
        monthly_ok = _config(
            budgets={"org_limit": {"limit": 100, "period": "monthly"}},
            privacy={"retention": {"request_log_days": 31}},
        )
        validate_org_config(monthly_ok)

        no_budget_ok = _config(
            budgets={},
            privacy={"retention": {"request_log_days": 1}},
        )
        validate_org_config(no_budget_ok)
