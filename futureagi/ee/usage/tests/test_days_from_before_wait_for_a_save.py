"""Shorter days that were saved before the nightly jobs of Cloud went by them.

Up to release 1.68.2 no job of Cloud read a saved row, so days could stand there without
any effect. An update must not begin to delete by them, also not once the deletion is
turned on. They hold from the moment on that somebody saves them again.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.contrib.admin.sites import AdminSite
from django.utils import timezone

from ee.usage.admin import OrganizationRetentionPolicyAdmin
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.services import retention_policy as rp
from ee.usage.tests.test_retention_counts_before_it_deletes import (
    ALL,
    _others_left,
    cloud,  # noqa: F401 - a fixture
    own_server,  # noqa: F401 - a fixture
)
from ee.usage.tests.test_retention_needs_a_known_plan import (
    _company,
    _night,
    billing,  # noqa: F401 - a fixture
)

pytestmark = pytest.mark.django_db

KINDS = ("eval_results", "simulation_recordings")


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    settings.RETENTION_DELETES_DATA = True


def _company_with(days: int):
    """A company with an Enterprise contract, which includes 365 days and takes days of
    one's own, and with ``days`` that were saved before the update."""
    company = _company("before")
    org = company[0]
    OrganizationBillingContract.objects.create(
        organization=org, plan_key="enterprise", status=ContractStatusChoices.ACTIVE
    )
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=days, days_saved_at=None
    )
    return company


def _days_shown(org) -> dict[str, int]:
    shown = rp.get_org_retention_summary(org)["retention_days"]
    return {kind: shown[kind] for kind in KINDS}


def test_they_delete_nothing_and_are_not_shown(billing, cloud):  # noqa: F811
    company = _company_with(100)

    assert _night()[:2] == (False, False)

    assert _others_left(company) == ALL
    assert _days_shown(company[0]) == dict.fromkeys(KINDS, 365)


def test_saved_again_they_hold_after_the_days_of_grace(
    billing,  # noqa: F811
    cloud,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(rp, "_retention_deletion_worker_available", lambda: True)
    company = _company_with(100)
    org = company[0]
    for kind in KINDS:
        # The same number. It is shorter than what holds, so it has to be confirmed.
        with pytest.raises(rp.RetentionPolicyError):
            rp.apply_retention_change(org, {"data_type": kind, "days": 100})
        rp.apply_retention_change(
            org, {"data_type": kind, "days": 100, "confirm_shortening": True}
        )
    assert _days_shown(org) == dict.fromkeys(KINDS, 365)
    assert _night()[:2] == (False, False)
    assert _others_left(company) == ([20, 200], [20, 200])

    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        pending_effective_at=timezone.now() - timedelta(minutes=1)
    )
    assert _days_shown(org) == dict.fromkeys(KINDS, 100)
    assert _night()[:2] == (False, False)
    assert _others_left(company) == ([20], [20])


def test_a_save_in_the_staff_form_counts(billing, cloud):  # noqa: F811
    company = _company_with(100)
    form = OrganizationRetentionPolicyAdmin(OrganizationRetentionPolicy, AdminSite())

    for row in OrganizationRetentionPolicy.objects.filter(organization=company[0]):
        form.save_model(MagicMock(), row, form=None, change=True)
    _night()

    assert _others_left(company) == ([20], [20])


def test_outside_cloud_they_hold_as_before(billing, own_server):  # noqa: F811
    """There a job went by them already."""
    company = _company_with(100)

    _night()

    assert _others_left(company) == ([20], [20])


def test_a_change_of_the_plan_does_not_put_them_in_force(billing, cloud):  # noqa: F811
    """It cuts rows that are above the new plan, and nobody has saved those."""
    company = _company_with(365)

    assert rp.clamp_org_retention_policies_to_plan(company[0], target_plan="team")
    _night()

    assert _others_left(company) == ALL
