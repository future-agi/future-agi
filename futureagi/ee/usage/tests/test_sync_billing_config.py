"""The database job's billing sync against plan defaults that staff changed."""

from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command

from ee.usage.models.usage import PlanEntitlement
from ee.usage.services.config import BillingConfig

pytestmark = pytest.mark.django_db


@pytest.fixture
def sync(monkeypatch):
    """Run the sync with one line of billing.yaml; returns what it printed."""

    def run(feature, plan_map, *flags):
        config = SimpleNamespace(
            _schema=SimpleNamespace(entitlements={feature: plan_map})
        )
        monkeypatch.setattr(BillingConfig, "reload", classmethod(lambda cls: config))
        out = StringIO()
        call_command("sync_billing_config", *flags, stdout=out)
        return out.getvalue()

    return run


def _store(feature, plan, value, *, deleted=False):
    rows = PlanEntitlement._base_manager
    rows.filter(feature=feature, plan=plan, organization=None).delete()
    is_flag = isinstance(value, bool)
    return rows.create(
        feature=feature,
        plan=plan,
        value_int=None if is_flag else value,
        value_bool=value if is_flag else None,
        deleted=deleted,
    )


def _stored(feature, plan):
    row = PlanEntitlement._base_manager.filter(
        feature=feature, plan=plan, organization=None, deleted=False
    ).first()
    if row is None:
        return None
    return row.value_int if row.value_int is not None else row.value_bool


@pytest.mark.parametrize(
    ("feature", "plan", "stored", "in_file"),
    [
        ("queues", "payg", 10, 3),
        ("queues", "payg", -1, 3),
        # Above what organizations from before Pricing V2 keep by their own rows or other means.
        ("free_ai_credits", "free", 5000, 0),
        ("retention_traces_days", "free", 60, 14),
        ("retention_traces_days", "payg", 60, 30),
        # Only the free plan lowers retention windows on purpose.
        ("retention_traces_days", "payg", 30, 14),
        ("retention_traces_days", "startup", 30, 14),
    ],
)
def test_a_limit_that_staff_raised_stays(sync, feature, plan, stored, in_file):
    _store(feature, plan, stored)
    line = f"KEEP: {feature}/{plan}: {stored} (billing.yaml: {in_file})"

    assert line in sync(feature, {plan: in_file}, "--dry-run")
    assert line in sync(feature, {plan: in_file})
    assert _stored(feature, plan) == stored


@pytest.mark.parametrize(
    ("feature", "plan", "stored", "in_file"),
    [
        ("queues", "payg", 2, 3),
        ("queues", "payg", 10, -1),
        ("has_topics", "payg", False, True),
        # What the new plans lower on purpose.
        ("free_storage_gb", "free", 9, 1),
        ("free_ai_credits", "free", 2000, 0),
        ("retention_traces_days", "free", 30, 14),
        ("has_scim", "payg", True, False),
    ],
)
def test_any_other_change_is_made_and_names_the_old_value(
    sync, feature, plan, stored, in_file
):
    _store(feature, plan, stored)
    line = f"UPDATE: {feature}/{plan}: {stored} → {in_file}"

    assert line in sync(feature, {plan: in_file}, "--dry-run")
    assert _stored(feature, plan) == stored
    assert line in sync(feature, {plan: in_file})
    assert _stored(feature, plan) == in_file


def test_an_equal_value_is_not_written_again(sync):
    row = _store("queues", "payg", 3)

    assert "0 updated, 1 unchanged, 0 kept" in sync("queues", {"payg": 3})
    assert PlanEntitlement.objects.get(pk=row.pk).updated_at == row.updated_at


def test_a_deleted_default_follows_the_file(sync):
    """Without a live row customers read billing.yaml, so nothing is lost."""
    _store("queues", "payg", 10, deleted=True)

    assert "UPDATE: queues/payg: 10 (deleted) → 3" in sync("queues", {"payg": 3})
    assert _stored("queues", "payg") == 3


@pytest.mark.parametrize(
    ("feature", "payg", "startup", "expected"),
    [
        ("queues", 3, 3, 3),
        # Startup reads the raised Pay-as-you-go row as long as it has none.
        ("queues", 10, 3, None),
        # Startup has soft caps: these rows refuse nothing.
        ("free_ai_credits", 2000, 0, 0),
        ("free_gateway_requests", 100000, 0, 0),
    ],
)
def test_startup_keeps_a_limit_that_it_reads_from_pay_as_you_go(
    sync, feature, payg, startup, expected
):
    _store(feature, "payg", payg)
    PlanEntitlement._base_manager.filter(
        feature=feature, plan="startup", organization=None
    ).delete()

    sync(feature, {"startup": startup})

    assert _stored(feature, "startup") == expected
