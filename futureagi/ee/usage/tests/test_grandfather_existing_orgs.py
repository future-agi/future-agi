"""Usage migration 0044: organizations that exist before the pricing change keep
the security features they have and, on the free plan, 30-day retention.

The migration functions run against the live app registry here; they only use
model APIs the historical models also have.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps

from accounts.models import Organization
from ee.usage.models.usage import (
    OrganizationSubscription,
    PlanChoices,
    PlanEntitlement,
    SubscriptionTier,
)
from ee.usage.services import entitlements
from ee.usage.services.entitlements import GRANDFATHERED_PLAN, Entitlements

migration = importlib.import_module(
    "ee.usage.migrations.0044_grandfather_existing_org_security_and_retention"
)

SECURITY = migration.SECURITY_FEATURES
RETENTION = migration.RETENTION_FEATURES


def _org(name: str, plan: str | None) -> Organization:
    org = Organization.objects.create(name=name)
    if plan is not None:
        tier, _ = SubscriptionTier.objects.get_or_create(name="free")
        OrganizationSubscription.objects.create(
            organization=org, subscription_tier=tier, plan=plan, status="active"
        )
    return org


def _gf_rows(org: Organization) -> dict[str, object]:
    return {
        row.feature: (row.value_int if row.value_int is not None else row.value_bool)
        for row in PlanEntitlement.objects.filter(
            organization=org, plan=GRANDFATHERED_PLAN, deleted=False
        )
    }


def _run_forward():
    with patch.object(migration, "_bust_redis_cache"):
        migration.grandfather_existing_orgs(apps, None)


def _run_backward():
    with patch.object(migration, "_bust_redis_cache"):
        migration.remove_grandfather_rows(apps, None)


@pytest.mark.django_db
def test_free_org_keeps_security_features_and_30_day_retention():
    org = _org("GF Free Org", PlanChoices.FREE)
    _run_forward()
    rows = _gf_rows(org)
    assert {f: rows[f] for f in SECURITY} == dict.fromkeys(SECURITY, True)
    assert {f: rows[f] for f in RETENTION} == dict.fromkeys(RETENTION, 30)


@pytest.mark.django_db
def test_org_without_subscription_counts_as_free():
    org = _org("GF No Sub Org", None)
    _run_forward()
    rows = _gf_rows(org)
    assert set(rows) == set(SECURITY) | set(RETENTION)


@pytest.mark.django_db
def test_paid_org_gets_security_rows_but_keeps_its_plan_retention():
    org = _org("GF Scale Org", PlanChoices.SCALE)
    _run_forward()
    rows = _gf_rows(org)
    assert set(rows) == set(SECURITY)


@pytest.mark.django_db
def test_explicit_org_row_is_never_changed():
    org = _org("GF Explicit Off Org", PlanChoices.FREE)
    PlanEntitlement.objects.create(
        organization=org, feature="has_scim", plan="custom", value_bool=False
    )
    PlanEntitlement.objects.create(
        organization=org,
        feature="retention_traces_days",
        plan="custom",
        value_int=90,
    )
    _run_forward()
    rows = _gf_rows(org)
    assert "has_scim" not in rows
    assert "retention_traces_days" not in rows
    assert (
        PlanEntitlement.objects.get(organization=org, feature="has_scim").value_bool
        is False
    )


@pytest.mark.django_db
def test_plan_default_already_turned_off_still_grandfathers():
    # The new billing.yaml sync may run before this migration on some deploys.
    org = _org("GF Plan Off Org", PlanChoices.PAYG)
    PlanEntitlement.objects.update_or_create(
        feature="has_data_masking",
        plan=PlanChoices.PAYG,
        organization=None,
        defaults={"value_bool": False, "value_int": None, "deleted": False},
    )
    _run_forward()
    assert _gf_rows(org)["has_data_masking"] is True
    assert (
        Entitlements.get_entitlement(str(org.id), "has_data_masking", use_cache=False)
        is True
    )


@pytest.mark.django_db
def test_rerun_is_idempotent_and_reverse_removes_only_grandfather_rows():
    org = _org("GF Rerun Org", PlanChoices.FREE)
    PlanEntitlement.objects.create(
        organization=org, feature="has_audit_logs", plan="custom", value_bool=True
    )
    _run_forward()
    first = PlanEntitlement.objects.filter(organization=org).count()
    _run_forward()
    assert PlanEntitlement.objects.filter(organization=org).count() == first

    _run_backward()
    assert _gf_rows(org) == {}
    # The explicit row stays.
    assert PlanEntitlement.objects.filter(
        organization=org, feature="has_audit_logs", plan="custom"
    ).exists()

    _run_forward()
    assert set(_gf_rows(org)) == (set(SECURITY) - {"has_audit_logs"}) | set(RETENTION)


@pytest.mark.django_db
def test_org_created_after_the_migration_is_not_grandfathered():
    _org("GF Before Org", PlanChoices.FREE)
    _run_forward()
    later = _org("GF After Org", PlanChoices.FREE)
    assert _gf_rows(later) == {}


@pytest.mark.django_db
def test_explicit_row_wins_over_grandfathered_row_in_entitlement_reads():
    org = _org("GF Precedence Org", PlanChoices.FREE)
    _run_forward()
    org_id = str(org.id)
    assert Entitlements.get_entitlement(org_id, "has_scim", use_cache=False) is True
    assert (
        Entitlements.get_entitlement(org_id, "retention_traces_days", use_cache=False)
        == 30
    )

    # A later explicit choice (a contract window, a Security Pack removal)
    # beats the grandfather row whatever the row order.
    PlanEntitlement.objects.create(
        organization=org, feature="has_scim", plan="custom", value_bool=False
    )
    PlanEntitlement.objects.create(
        organization=org,
        feature="retention_traces_days",
        plan="custom",
        value_int=365,
    )
    assert Entitlements.get_entitlement(org_id, "has_scim", use_cache=False) is False
    assert (
        Entitlements.get_entitlement(org_id, "retention_traces_days", use_cache=False)
        == 365
    )


def _set_plan_retention(plan: str, days: int) -> None:
    for feature in RETENTION:
        PlanEntitlement.objects.update_or_create(
            feature=feature,
            plan=plan,
            organization=None,
            defaults={"value_int": days, "value_bool": None, "deleted": False},
        )


@pytest.mark.django_db
def test_grandfathered_retention_is_a_floor_when_the_org_changes_plan():
    org = _org("GF Upgraded Org", PlanChoices.FREE)
    _run_forward()
    for plan, days in (
        (PlanChoices.FREE, 14),
        (PlanChoices.BOOST, 90),
        (PlanChoices.SCALE, 365),
        (PlanChoices.ENTERPRISE, -1),
    ):
        _set_plan_retention(plan, days)

    for plan, expected in (
        (PlanChoices.FREE, 30),
        (PlanChoices.BOOST, 90),
        (PlanChoices.SCALE, 365),
        (PlanChoices.ENTERPRISE, -1),
        (PlanChoices.FREE, 30),
    ):
        OrganizationSubscription.objects.filter(organization=org).update(plan=plan)
        windows = {
            feature: Entitlements.get_entitlement(str(org.id), feature, use_cache=False)
            for feature in RETENTION
        }
        assert windows == dict.fromkeys(RETENTION, expected), plan


@pytest.mark.django_db
def test_grandfathered_retention_is_a_floor_for_the_days_of_billing_yaml():
    org = _org("GF File Org", PlanChoices.BOOST)
    PlanEntitlement.objects.create(
        organization=org,
        feature="retention_traces_days",
        plan=GRANDFATHERED_PLAN,
        value_int=30,
    )
    PlanEntitlement.objects.filter(
        feature="retention_traces_days", organization=None
    ).delete()

    for in_file, expected in ((90, 90), (14, 30), (-1, -1), (None, 30)):
        config = SimpleNamespace(
            get_entitlement_default=lambda _feature, _plan, days=in_file: days
        )
        with patch.object(entitlements.BillingConfig, "get", return_value=config):
            assert (
                Entitlements.get_entitlement(
                    str(org.id), "retention_traces_days", use_cache=False
                )
                == expected
            )


@pytest.mark.django_db
def test_the_longer_retention_window_is_the_one_cached():
    org = _org("GF Cached Org", PlanChoices.FREE)
    _run_forward()
    _set_plan_retention(PlanChoices.BOOST, 90)

    with (
        patch.object(entitlements, "_cache_get", return_value=entitlements.CACHE_MISS),
        patch.object(entitlements, "_cache_setex") as store,
        patch.object(entitlements, "get_cached_plan", return_value="boost"),
    ):
        days = Entitlements.get_entitlement(str(org.id), "retention_traces_days")

    assert days == 90
    store.assert_called_once_with(
        f"ent:{org.id}:retention_traces_days", entitlements.CACHE_TTL, "90"
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("plan", "plan_days", "expected"),
    [
        (PlanChoices.FREE, 14, 30),
        (PlanChoices.SCALE, 365, 365),
        (PlanChoices.ENTERPRISE, -1, -1),
    ],
)
def test_grandfathered_window_is_a_floor_for_the_plan_the_org_is_on(
    plan, plan_days, expected
):
    org = _org(f"GF Floor {plan} Org", PlanChoices.FREE)
    _run_forward()
    for feature in RETENTION:
        PlanEntitlement.objects.update_or_create(
            feature=feature,
            plan=plan,
            organization=None,
            defaults={"value_int": plan_days, "value_bool": None, "deleted": False},
        )
    OrganizationSubscription.objects.filter(organization=org).update(plan=plan)

    for feature in RETENTION:
        assert (
            Entitlements.get_entitlement(str(org.id), feature, use_cache=False)
            == expected
        )



@pytest.mark.django_db
def test_grandfathered_free_org_has_30_included_days_and_no_extension_cost():
    from django.utils import timezone

    from ee.usage.services.retention_policy import (
        PLAN_RETENTION_CONFIGS,
        _effective_days_for_row,
        _resolve_stream_included_days,
        compute_incremental_retention_cost,
    )

    developer = PLAN_RETENTION_CONFIGS["developer"]
    old = _org("GF Retention Old Org", PlanChoices.FREE)
    _run_forward()
    new = _org("GF Retention New Org", PlanChoices.FREE)

    for stream in ("traces", "gateway_logs", "eval_results", "simulation_recordings"):
        included = _resolve_stream_included_days(old, stream, developer)
        assert included == 30
        days = _effective_days_for_row(
            None, developer, timezone.now(), included_days=included
        )
        assert days == 30
        cost = compute_incremental_retention_cost(
            target_days=days,
            included_days=included,
            stored_gb_30d=10,
            rate_usd_per_gb_month=developer.extension_rate_usd_per_gb_month,
        )
        assert cost["extra_days"] == 0
        assert _resolve_stream_included_days(new, stream, developer) == 14
