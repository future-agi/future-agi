"""Plan keys accepted by BillingConfigSchema stay in step with PlanChoices.

Runs without the private billing.yaml: the configs here are synthetic.
"""

import pytest

from ee.usage.models.usage import PlanChoices
from ee.usage.schemas.billing_config import VALID_PLANS, BillingConfigSchema


def _config(plans: dict, entitlements: dict | None = None) -> dict:
    return {
        "plans": plans,
        "dimensions": {},
        "pricing_tiers": {},
        "entitlements": entitlements or {},
        "api_call_types": {},
        "ee_bands": {},
        "ai_credit_models": {},
    }


def _plan(name: str) -> dict:
    return {"display_name": name, "platform_fee": 0, "usage_caps": "soft"}


def test_valid_plans_match_plan_choices():
    assert VALID_PLANS == {c.value for c in PlanChoices}


def test_startup_plan_validates_with_entitlements():
    schema = BillingConfigSchema.model_validate(
        _config(
            {
                "free": {
                    "display_name": "Free",
                    "platform_fee": 0,
                    "usage_caps": "hard",
                },
                "payg": _plan("Pay-as-you-go"),
                "startup": _plan("Startup Plan"),
            },
            {
                "monitors": {"free": 3, "payg": 3, "startup": 3},
                "has_saml_sso": {"_all": False},
            },
        )
    )
    assert "startup" in schema.plans
    assert schema.entitlements["monitors"]["startup"] == 3
    # ``_all`` expands to every valid plan, startup included.
    assert schema.entitlements["has_saml_sso"]["startup"] is False


def test_unknown_plan_is_still_rejected():
    with pytest.raises(ValueError, match="not in valid plans"):
        BillingConfigSchema.model_validate(_config({"growth": _plan("Growth")}))
