"""Organizations that exist when Pricing V2 arrives: usage migration 0049 marks them,
and the usage checks and the published limits go by the monthly amounts they keep."""

from __future__ import annotations

import importlib
import sys
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps

from accounts.models import Organization
from ee.usage.models.custom_billing import OrganizationBillingContract
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services import metering
from ee.usage.services.config import BillingConfig

migration = importlib.import_module(
    "ee.usage.migrations.0049_mark_organizations_from_before_pricing_v2"
)


def _marks(org) -> list[bool]:
    rows = PlanEntitlement.all_objects.filter(
        organization=org, feature=migration.FEATURE
    )
    return list(rows.values_list("value_bool", flat=True))


def _org(name: str, mark: bool | None = None) -> Organization:
    org = Organization.objects.create(name=name)
    PlanEntitlement.all_objects.filter(
        organization=org, feature=migration.FEATURE
    ).delete()
    if mark is not None:
        PlanEntitlement.objects.create(
            organization=org,
            feature=migration.FEATURE,
            plan=migration.PLAN,
            value_bool=mark,
        )
    return org


@pytest.mark.django_db
class TestTheMark:
    def test_every_organization_gets_one(self):
        orgs = [_org(f"existing {n}") for n in range(3)]

        migration.mark_organizations(apps, None)

        assert [_marks(org) for org in orgs] == [[True]] * 3

    def test_a_second_run_adds_what_is_missing_and_changes_nothing(self):
        existing = _org("existing")
        migration.mark_organizations(apps, None)
        new = _org("created under the new prices", mark=False)
        late = _org("created by the previous version meanwhile")

        migration.mark_organizations(apps, None)

        assert [_marks(org) for org in (existing, new, late)] == [
            [True],
            [False],
            [True],
        ]

    def test_it_says_where_a_contract_is_active_at_the_update(self):
        active, draft, none = (_org(f"existing {n}") for n in range(3))
        for org, status in ((active, "active"), (draft, "pending_payment")):
            OrganizationBillingContract.objects.create(
                organization=org, plan_key="enterprise", status=status
            )
            PlanEntitlement._base_manager.filter(organization=org).delete()

        migration.mark_organizations(apps, None)
        draft.billing_contract.status = "active"
        draft.billing_contract.save()
        migration.mark_organizations(apps, None)

        marks = PlanEntitlement.objects.filter(feature=migration.FEATURE)
        assert [
            marks.get(organization=org).value_int for org in (active, draft, none)
        ] == [1, None, None]

    def test_a_mark_that_was_removed_by_hand_is_not_turned_round(self):
        new = _org("created under the new prices", mark=False)
        PlanEntitlement.objects.get(
            organization=new, feature=migration.FEATURE
        ).delete()

        migration.mark_organizations(apps, None)

        assert _marks(new) == [False]


@pytest.fixture
def config():
    config = MagicMock(spec=BillingConfig)
    config.get_plan.return_value.usage_caps = "hard"
    config.get_call_type.return_value = MagicMock(dimension="ai_credits", per_call=1)
    dimension = MagicMock(
        display_name="AI Credits", native_unit="credit", native_to_display_divisor=1
    )
    config.get_dimension.return_value = dimension
    config.get_all_dimensions.return_value = {
        "ai_credits": dimension,
        "voice_sim_minutes": dimension,
        "tracing_events": dimension,
    }
    config.get_free_allowance_or_none.return_value = 0
    return config


@pytest.fixture
def cloud(monkeypatch):
    """Stand-ins for the private billing package: what an organization keeps, and an
    admission that finds no credit."""

    def install(amounts):
        modules = {
            "ee.cloud": {},
            "ee.cloud.billing": {},
            "ee.cloud.billing.existing_companies": {
                "kept_monthly_amounts": lambda _org_id: amounts
            },
            "ee.cloud.billing.pricing_v2": {
                "V2_INFORMATIONAL_DIMENSIONS": frozenset(
                    {"voice_sim_minutes", "tracing_events"}
                )
            },
        }
        for name, attributes in modules.items():
            module = ModuleType(name)
            module.__path__ = []
            module.__dict__.update(attributes)
            monkeypatch.setitem(sys.modules, name, module)

    return install


@pytest.fixture
def used(config):
    """Runs the checks with the given counters in Redis."""
    counters: dict[str, float] = {}

    def quota(key, limit, amount):
        now = counters.get(key, 0)
        return -1 if limit >= 0 and now + amount > limit else now

    refusal = metering.CheckResult(allowed=False, error_code="NO_CREDIT")
    redis = MagicMock()
    redis.get.side_effect = counters.get
    with (
        patch.object(metering.BillingConfig, "get", return_value=config),
        patch.object(metering, "get_redis", return_value=redis),
        patch.object(metering, "get_cached_plan", return_value="free"),
        patch.object(metering, "_get_cached_billing_status", return_value="active"),
        patch.object(metering, "_eval_check_quota", side_effect=quota),
        patch.object(
            metering, "_resolve_v2_admission_target", return_value=("ai_credits", 1)
        ),
        patch.object(metering, "_resolve_v2_call_type_fallback", return_value=None),
        patch.object(metering, "_check_cloud_v2_usage_admission", return_value=refusal),
        patch("ee.usage.services.balance_cache.admission_refusal", return_value=None),
    ):
        yield counters


class TestTheChecks:
    def test_the_amount_of_the_month_needs_no_credit(self, cloud, used):
        cloud({"ai_credits": 100})
        used[metering.monthly_usage_key("org", "ai_credits")] = 99

        assert metering.check_usage("org", "turing_large_evaluator", amount=1).allowed
        refused = metering.check_usage("org", "turing_large_evaluator", amount=2)

        assert (refused.allowed, refused.error_code) == (False, "FREE_TIER_LIMIT")
        assert (refused.current_usage, refused.limit) == (99, 100)
        assert refused.upgrade_cta.plan == "team"

    def test_earlier_months_do_not_count(self, cloud, used):
        cloud({"ai_credits": 100})
        used[metering.lifetime_usage_key("org", "ai_credits")] = 90_000

        assert metering.check_usage("org", "turing_large_evaluator", amount=1).allowed

    @pytest.mark.parametrize("amounts", [{}, {"storage": 3}])
    def test_everything_else_goes_by_the_credits(self, cloud, used, amounts):
        cloud(amounts)

        refused = metering.check_usage("org", "turing_large_evaluator", amount=1)

        assert refused.error_code == "NO_CREDIT"

    @pytest.mark.parametrize(
        ("amounts", "published"),
        [
            (
                {"ai_credits": 100, "voice_sim_minutes": 7},
                {"ai_credits": 100, "voice_sim_minutes": 7, "tracing_events": -1},
            ),
            ({}, {"ai_credits": 0, "voice_sim_minutes": -1, "tracing_events": -1}),
        ],
    )
    def test_the_same_amounts_are_published(self, cloud, used, amounts, published):
        cloud(amounts)

        with patch.object(metering, "publish_quota") as publish:
            metering.publish_quotas_for_org("org")

        assert {call.args[1]: call.args[2] for call in publish.call_args_list} == (
            published
        )

    @pytest.mark.parametrize(
        "missing", ["ee.cloud", "ee.cloud.billing.existing_companies"]
    )
    def test_without_the_billing_package_nothing_is_kept(
        self, monkeypatch, cloud, missing
    ):
        cloud({"ai_credits": 100})
        monkeypatch.delitem(sys.modules, "ee.cloud.billing.existing_companies")
        if missing == "ee.cloud":
            monkeypatch.setitem(sys.modules, "ee.cloud", None)

        assert metering._kept_monthly_amounts("org") == {}
