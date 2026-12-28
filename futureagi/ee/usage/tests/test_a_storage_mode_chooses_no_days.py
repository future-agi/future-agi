"""Whoever chooses only how gateway logs are stored has chosen no days.

The saved row needs a number, so it gets the days that the plan or the contract includes
at that moment. When the plan or the contract changed later, that number was taken for a
choice, and logs were deleted for good by it.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.services import retention_policy as rp
from ee.usage.tests.test_saved_retention_on_self_hosted import (
    _ages_left_after_the_night,
    _deletion_is_turned_on,  # noqa: F401 - a fixture
    org,  # noqa: F401 - a fixture
    worker_without_cloud,  # noqa: F401 - a fixture
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("worker_without_cloud"),
]

ALL = [2, 20, 400]


def _on(plan: str):
    return patch.object(
        rp, "resolve_org_plan_config", return_value=rp.PLAN_RETENTION_CONFIGS[plan]
    )


def _days(org) -> int | None:  # noqa: F811
    return rp.get_effective_retention_days(str(org.pk), "gateway_logs", strict=True)


def _choose_a_mode(org) -> None:  # noqa: F811
    rp.apply_retention_change(
        org, {"gateway_log_storage_mode": "raw_050"}, self_hosted=True
    )


@pytest.mark.parametrize(
    ("agreed_then", "agreed_now", "days"), [(180, 730, 730), (180, None, None)]
)
def test_the_days_of_the_new_contract_hold(org, agreed_then, agreed_now, days):  # noqa: F811
    contract = OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        status=ContractStatusChoices.ACTIVE,
        extra_limits={"retention_days": {"gateway_logs": agreed_then}},
    )
    _choose_a_mode(org)
    contract.extra_limits = (
        {"retention_days": {"gateway_logs": agreed_now}} if agreed_now else {}
    )
    contract.save()

    assert _days(org) == days
    assert _ages_left_after_the_night(org) == ALL


@pytest.mark.parametrize("clamped", [False, True])
@pytest.mark.parametrize(
    ("before", "after"),
    [("enterprise", "team"), ("enterprise", "business"), ("business", "team")],
)
def test_a_smaller_plan_makes_no_choice_of_it(org, before, after, clamped):  # noqa: F811
    with _on(before):
        _choose_a_mode(org)
    with _on(after):
        if clamped:
            rp.clamp_org_retention_policies_to_plan(org, target_plan=after)

        assert _days(org) is None
        assert _ages_left_after_the_night(org) == ALL


def test_days_that_somebody_chose_hold_also_after_a_mode(org):  # noqa: F811
    with _on("team"):
        rp.apply_retention_change(org, {"data_type": "gateway_logs", "days": 90})
        _choose_a_mode(org)

        assert _days(org) == 90
        assert _ages_left_after_the_night(org) == [2, 20]


def test_a_confirmed_shortening_to_the_included_days_deletes(org):  # noqa: F811
    with _on("team"):
        rp.apply_retention_change(org, {"data_type": "gateway_logs", "days": 90})
        rp.apply_retention_change(
            org, {"data_type": "gateway_logs", "days": 30, "confirm_shortening": True}
        )
        assert _days(org) == 90

        # Also one that was confirmed before the moment of a save was stored.
        OrganizationRetentionPolicy.objects.filter(organization=org).update(
            pending_effective_at=timezone.now() - timedelta(minutes=1),
            days_saved_at=None,
        )
        assert _days(org) == 30
        assert _ages_left_after_the_night(org) == [2, 20]
