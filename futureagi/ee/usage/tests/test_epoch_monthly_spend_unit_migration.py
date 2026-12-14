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


def _rows(feature):
    return {
        (row.plan, row.organization_id): row.value_int
        for row in PlanEntitlement._base_manager.filter(feature=feature, deleted=False)
    }


@pytest.mark.django_db
def test_a_rerun_does_not_divide_again_and_marks_each_row_in_dollars():
    org = Organization.objects.create(name="Epoch Cap Rerun Org")
    PlanEntitlement.objects.update_or_create(
        feature=FEATURE,
        plan="free",
        organization=None,
        defaults={"value_int": 1500, "value_bool": None, "deleted": False},
    )
    PlanEntitlement.objects.create(
        feature=FEATURE, plan="payg", organization=org, value_int=4250
    )

    with patch.object(migration, "_bust_redis_cache"):
        migration.forwards(apps, None)
        migration.forwards(apps, None)

    assert _rows(FEATURE) == {("free", None): 15, ("payg", org.id): 42}
    assert _rows(migration.USD_FEATURE) == {("free", None): 15, ("payg", org.id): 42}


@pytest.mark.django_db
def test_rows_already_in_dollars_are_left_alone():
    """The dollar billing.yaml sync writes both keys; a staff cap set on the newer
    key marks the org's row as dollars. Neither is divided."""
    org = Organization.objects.create(name="Epoch Cap Dollar Org")
    other = Organization.objects.create(name="Epoch Cap Cent Org")
    for feature in (FEATURE, migration.USD_FEATURE):
        PlanEntitlement.objects.update_or_create(
            feature=feature,
            plan="free",
            organization=None,
            defaults={"value_int": 15, "value_bool": None, "deleted": False},
        )
        PlanEntitlement.objects.create(
            feature=feature, plan="payg", organization=org, value_int=40
        )
    PlanEntitlement.objects.create(
        feature=FEATURE, plan="payg", organization=other, value_int=4000
    )

    with patch.object(migration, "_bust_redis_cache"):
        migration.forwards(apps, None)

    assert _rows(FEATURE) == {
        ("free", None): 15,
        ("payg", org.id): 40,
        ("payg", other.id): 40,
    }
    assert _rows(migration.USD_FEATURE)[("payg", other.id)] == 40


@pytest.mark.django_db
def test_a_soft_deleted_marker_is_revived_not_duplicated():
    org = Organization.objects.create(name="Epoch Cap Deleted Marker Org")
    PlanEntitlement.objects.create(
        feature=FEATURE, plan="payg", organization=org, value_int=2500
    )
    PlanEntitlement.objects.create(
        feature=migration.USD_FEATURE,
        plan="payg",
        organization=org,
        value_int=99,
        deleted=True,
    )

    with patch.object(migration, "_bust_redis_cache"):
        migration.forwards(apps, None)

    markers = PlanEntitlement._base_manager.filter(
        feature=migration.USD_FEATURE, organization=org
    )
    assert [(m.value_int, m.deleted) for m in markers] == [(25, False)]
    assert _rows(FEATURE) == {("payg", org.id): 25}


@pytest.mark.django_db
def test_forward_reverse_forward_converts_once_each_way():
    org = Organization.objects.create(name="Epoch Cap Cycle Org")
    PlanEntitlement.objects.update_or_create(
        feature=FEATURE,
        plan="scale",
        organization=None,
        defaults={"value_int": 250000, "value_bool": None, "deleted": False},
    )
    PlanEntitlement.objects.create(
        feature=FEATURE, plan="payg", organization=org, value_int=0
    )
    staff_usd_only = Organization.objects.create(name="Epoch Cap Usd Only Org")
    PlanEntitlement.objects.create(
        feature=migration.USD_FEATURE,
        plan="payg",
        organization=staff_usd_only,
        value_int=70,
    )

    with patch.object(migration, "_bust_redis_cache"):
        migration.forwards(apps, None)
        first = (_rows(FEATURE), _rows(migration.USD_FEATURE))
        migration.backwards(apps, None)
        assert _rows(FEATURE) == {("scale", None): 250000, ("payg", org.id): 0}
        # Only the markers this conversion owns are removed.
        assert _rows(migration.USD_FEATURE) == {("payg", staff_usd_only.id): 70}
        migration.forwards(apps, None)

    assert (_rows(FEATURE), _rows(migration.USD_FEATURE)) == first
    assert first[0] == {("scale", None): 2500, ("payg", org.id): 0}
