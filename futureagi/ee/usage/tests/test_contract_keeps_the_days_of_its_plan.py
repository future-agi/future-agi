"""A contract that agrees no days of its own keeps data for those that its plan includes.

The retention page names those days. The nightly jobs read the stored days of the
company, which are those of the plan it had before, and deleted by them.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from ee.usage.models.custom_billing import OrganizationBillingContract
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services import retention_policy as rp
from ee.usage.services.entitlements import Entitlements
from ee.usage.tests.test_retention_needs_a_known_plan import (
    AGES,
    _ages_left,
    _company,
    _night,
    billing,  # noqa: F401 - a fixture
)

pytestmark = pytest.mark.django_db

KINDS = ("traces", "gateway_logs", "eval_results", "simulation_recordings")


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off, they only count."""
    settings.RETENTION_DELETES_DATA = True


def _rows(org, days: int) -> None:
    """The stored days of the plan that the company had before its contract."""
    PlanEntitlement.objects.filter(organization=org).delete()
    for kind in ("traces", "gateway_logs", "eval_results", "sim_recordings"):
        PlanEntitlement.objects.create(
            organization=org,
            plan="custom",
            feature=f"retention_{kind}_days",
            value_int=days,
        )


def _contract(org, *, ends_in: int | None = 100, **fields):
    """``ends_in``: days until its last day, None for a contract without one."""
    today = timezone.now().date()
    return OrganizationBillingContract.objects.create(
        organization=org,
        contract_end_date=None if ends_in is None else today + timedelta(days=ends_in),
        **{"plan_key": "enterprise", "status": "active", **fields},
    )


@pytest.mark.parametrize(
    "ends_in, left",
    [(100, [20, 200]), (0, [20, 200]), (-7, [20, 200]), (-8, [20])],
    ids=["runs", "last day", "late renewal", "over"],
)
def test_the_rows_of_an_earlier_plan_delete_nothing_that_the_contract_keeps(
    billing,  # noqa: F811
    ends_in,
    left,
):
    company = _company("signed")
    org = company[0]
    OrganizationRetentionPolicy.objects.filter(organization=org).delete()
    _rows(org, 30)
    _contract(org, ends_in=ends_in)

    assert _night()[:2] == (False, False)

    # Plan windows never delete recording audio without a saved window.
    assert _ages_left(company) == (left, left, list(AGES))


def test_shorter_days_that_the_company_chose_still_count(billing):  # noqa: F811
    company = _company("chose")
    org = company[0]
    _rows(org, 30)
    _contract(org)
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=100
    )

    _night()

    assert _ages_left(company)[1:] == ([20], [20])


@pytest.mark.parametrize(
    "ends_in, fields, days",
    [
        (None, {}, 365),
        (100, {"plan_key": "custom"}, 365),
        (100, {"plan_key": "business"}, 90),
        (100, {"plan_key": "team"}, 30),
        (100, {"plan_key": "startup"}, 30),
        (100, {"plan_key": "developer"}, 14),
        (100, {"observe_retention_days": 20}, 20),
        (100, {"extra_limits": {"observe_retention_days": "50"}}, 50),
        (100, {"status": "pending_payment"}, 0),
        # Stopped today. Its last day may be far away.
        (100, {"status": "paused"}, 365),
        (None, {"status": "canceled"}, 365),
        (-3, {"status": "expired"}, 365),
        (-30, {"status": "expired"}, 0),
        # Agreed days have their grace in the stored rows.
        (-3, {"observe_retention_days": 20}, 0),
    ],
)
def test_the_days_that_a_contract_gives(ends_in, fields, days):
    org = Organization.objects.create(name="Contract")
    _contract(org, ends_in=ends_in, **fields)

    assert [rp.contract_retention_days(str(org.pk), kind) for kind in KINDS] == [
        days
    ] * 4


def test_days_agreed_for_one_kind_of_data_are_for_that_kind():
    org = Organization.objects.create(name="Logs only")
    _contract(org, extra_limits={"retention_days": {"gateway_logs": 60}})

    given = {kind: rp.contract_retention_days(str(org.pk), kind) for kind in KINDS}

    assert given == {**dict.fromkeys(KINDS, 365), "gateway_logs": 60}


def test_a_contract_that_was_stopped_long_ago_gives_nothing():
    org = Organization.objects.create(name="Stopped")
    row = _contract(org, ends_in=None, status="canceled")
    long_ago = timezone.now() - timedelta(days=30)
    OrganizationBillingContract.objects.filter(pk=row.pk).update(updated_at=long_ago)

    assert rp.contract_retention_days(str(org.pk), "traces") == 0


@pytest.mark.parametrize("stored, with_contract", [(30, 365), (400, 400), (-1, -1)])
def test_every_reader_of_the_days_gets_those_of_the_contract(stored, with_contract):
    org = Organization.objects.create(name="Reader")
    _rows(org, stored)

    def days():
        return {
            Entitlements.get_retention_days(str(org.pk), kind, use_cache=False)
            for kind in KINDS
        }

    assert days() == {stored}
    _contract(org)
    assert days() == {with_contract}


def test_a_contract_that_cannot_be_read_stops_only_whoever_deletes():
    """A page or a filter goes on with the stored days, as before."""
    org = Organization.objects.create(name="Half a contract")
    _rows(org, 30)
    _contract(org, plan_key="bussiness")

    def days(**how):
        with patch("django.apps.apps.is_installed", return_value=True):
            return Entitlements.get_retention_days(str(org.pk), "traces", **how)

    assert days() == 30
    with pytest.raises(KeyError):
        days(strict=True)


def test_whoever_deletes_gets_no_days_while_the_plan_is_unknown(billing):  # noqa: F811
    """An installation with the deletion worker and without the control plane."""
    org = _company("strict")[0]
    PlanEntitlement.objects.filter(organization=org).delete()

    def days(**how):
        return Entitlements.get_retention_days(str(org.pk), "eval_results", **how)

    with patch("django.apps.apps.is_installed", return_value=False):
        assert days(strict=True) == 365
        billing.add(str(org.pk))
        assert days() == 90  # shown, never deleted by
        with pytest.raises(LookupError):
            days(strict=True)


@pytest.mark.parametrize("on_a_new_plan", [True, False])
def test_an_older_plan_name_is_no_answer_for_a_company_on_a_new_plan(
    billing,  # noqa: F811
    on_a_new_plan,
):
    """A worker without the settings of the payment provider gets it, without a mark."""
    from ee.cloud.billing import billing_v2_views

    company = _company("no settings")
    org = company[0]
    PlanEntitlement.objects.create(
        organization=org,
        plan="custom",
        feature="pricing_v2_subscription",
        value_bool=on_a_new_plan,
    )
    sub = SimpleNamespace(organization_id=org.pk, stripe_subscription_id="sub_test")

    with (
        patch.object(billing_v2_views, "_subscription", lambda _org: sub),
        patch.object(
            billing_v2_views,
            "state_for",
            lambda *_args: {"plan": "team", "is_v2_subscription": False},
        ),
    ):
        assert _night()[1] is on_a_new_plan

    # Team keeps eval results for 90 days at the most; chosen recording windows are never clamped.
    evals_left = list(AGES) if on_a_new_plan else [20]
    assert _ages_left(company)[1:] == (evals_left, [20, 200])
