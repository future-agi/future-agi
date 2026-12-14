"""Usage migration 0045: stored epoch_monthly_spend_credits rows move from
$0.01 credits to $1.00 credits, the unit Simulate and billing.yaml now use."""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest
from django.apps import apps

from accounts.models import Organization
from ee.usage.models.usage import PlanEntitlement

migration = importlib.import_module(
    "ee.usage.migrations.0045_epoch_monthly_spend_to_usd_credits"
)
FEATURE = migration.FEATURE


@pytest.mark.parametrize(
    ("cents", "credits"),
    [(1500, 15), (25000, 250), (4250, 42), (50, 1), (0, 0), (-1, -1)],
)
def test_cents_round_down_but_keep_a_positive_cap(cents, credits):
    assert migration._to_usd_credits(cents) == credits


@pytest.mark.django_db
def test_plan_and_org_rows_convert_and_reverse():
    org = Organization.objects.create(name="Epoch Cap Unit Org")
    PlanEntitlement.objects.update_or_create(
        feature=FEATURE,
        plan="free",
        organization=None,
        defaults={"value_int": 1500, "value_bool": None, "deleted": False},
    )
    PlanEntitlement.objects.update_or_create(
        feature=FEATURE,
        plan="enterprise",
        organization=None,
        defaults={"value_int": -1, "value_bool": None, "deleted": False},
    )
    PlanEntitlement.objects.create(
        feature=FEATURE, plan="payg", organization=org, value_int=4250
    )

    def values():
        return {
            (row.plan, row.organization_id): row.value_int
            for row in PlanEntitlement.objects.filter(feature=FEATURE)
        }

    with patch.object(migration, "_bust_redis_cache"):
        migration.forwards(apps, None)
        after = values()
        assert after[("free", None)] == 15
        assert after[("enterprise", None)] == -1
        assert after[("payg", org.id)] == 42

        migration.backwards(apps, None)
        back = values()
        assert back[("free", None)] == 1500
        assert back[("enterprise", None)] == -1
        assert back[("payg", org.id)] == 4200  # 4250 was rounded down to $42
