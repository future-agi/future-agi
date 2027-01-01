"""The nightly jobs delete nothing of a company whose plan cannot be read.

A window longer than the included days holds only as far as the plan allows it. When the
billing state could not be read, an older and smaller plan stood in, its ceiling cut the
window, and gateway logs, eval results and recordings were gone for good. Only the days
that a company entered itself hold without the plan: the shortest of all days counts.
One company that fails must not stop the others either.
"""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import (
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccSavedLogRetention,
)
from agentcc.services import retention as gw_retention
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services import data_retention_enforcement as dre
from ee.usage.services import retention_policy as rp
from ee.usage.tests.test_data_retention_enforcement_db import (
    _make_eval_row,
    _make_org_context,
    _make_sim_call_and_snapshot,
)

pytestmark = pytest.mark.django_db

AGES = (20, 200, 400)


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off: test_retention_counts_before_it_deletes."""
    settings.RETENTION_DELETES_DATA = True


@pytest.fixture
def billing():
    """The billing state of Cloud: everybody is on Business. For the organizations in
    ``away`` it cannot be read, and names the smaller plan of before."""
    away: set[str] = set()

    def state_for(org, *_args):
        if str(org.pk) in away:
            return {"plan": "team", "state_unverified": True}
        return {"plan": "business"}

    views = ModuleType("ee.cloud.billing.billing_v2_views")
    views._subscription = lambda _org: None  # type: ignore[attr-defined]
    views.catalog = dict  # type: ignore[attr-defined]
    views.state_for = state_for  # type: ignore[attr-defined]
    modules = {
        "ee.cloud": ModuleType("ee.cloud"),
        "ee.cloud.billing": ModuleType("ee.cloud.billing"),
        "ee.cloud.billing.billing_v2_views": views,
    }
    with (
        patch.dict("sys.modules", modules),
        override_settings(RETENTION_ENFORCE_PLAN_WINDOWS=True),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        patch.object(rp, "saved_retention_is_enforced", return_value=True),
        patch.object(dre, "saved_retention_is_enforced", return_value=True),
    ):
        yield away


def _company(name: str):
    """A Business company that keeps logs, eval results and recordings for a year."""
    org, workspace, user = _make_org_context(name)
    for data_type in ("gateway_logs", "eval_results", "simulation_recordings"):
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type=data_type,
            retention_days=365,
            days_saved_at=timezone.now(),
        )
    # The days of gateway logs are bought: their row above only holds a storage mode.
    PlanEntitlement.objects.create(
        organization=org,
        plan="custom",
        feature="retention_gateway_logs_days",
        value_int=365,
    )
    now = timezone.now()
    for age in AGES:
        AgentccRequestLog.no_workspace_objects.create(
            organization=org,
            request_id=f"req-{age}",
            started_at=now - timedelta(days=age),
        )
    evals = {
        age: _make_eval_row(org, workspace, created_at=now - timedelta(days=age))
        for age in AGES
    }
    calls = {
        age: _make_sim_call_and_snapshot(
            org, workspace, user, created_at=now - timedelta(days=age)
        )[0]
        for age in AGES
    }
    return org, evals, calls


def _enter_days(org, days: int) -> None:
    """The days for gateway logs, as somebody saves them in the gateway's settings."""
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": days}},
    )
    AgentccSavedLogRetention.objects.create(organization=org, request_log_days=days)


def _ages_left(company) -> tuple[list[int], list[int], list[int]]:
    """The ages of the logs, eval results and recordings that are still there."""
    org, evals, calls = company
    logs = AgentccRequestLog._base_manager.filter(organization=org).values_list(
        "request_id", flat=True
    )
    for row in (*evals.values(), *calls.values()):
        row.refresh_from_db()
    return (
        sorted(int(request_id.removeprefix("req-")) for request_id in logs),
        [age for age, row in evals.items() if not row.deleted],
        [age for age, call in calls.items() if call.recording_url],
    )


def _night() -> tuple[bool, bool, list[str]]:
    """Both nightly jobs: whether each ended with an error, and the files it deleted."""
    delete_object = MagicMock(return_value=True)
    failed = []
    for job, error in (
        (gw_retention.purge_expired_request_logs, gw_retention.RetentionPurgeError),
        (
            lambda: dre.enforce_org_data_retention(delete_object_fn=delete_object),
            dre.RetentionLookupError,
        ),
    ):
        try:
            job()
            failed.append(False)
        except error:
            failed.append(True)
    return (*failed, [call.args[0] for call in delete_object.call_args_list])


def test_a_company_with_an_unknown_plan_is_left_alone_and_the_others_are_not(billing):
    companies = [_company(name) for name in ("first", "second", "third")]
    unknown = str(companies[1][0].pk)
    billing.add(unknown)

    logs_failed, data_failed, files = _night()

    kept = [20, 200]
    assert _ages_left(companies[0]) == (kept, kept, kept)
    assert _ages_left(companies[2]) == (kept, kept, kept)
    # Recordings expire only by the org's chosen window, without consulting the plan.
    assert _ages_left(companies[1]) == (list(AGES), list(AGES), kept)
    assert files
    assert (logs_failed, data_failed) == (True, True)


def test_the_next_night_with_a_known_plan_makes_it_good(billing):
    company = _company("again")
    billing.add(str(company[0].pk))
    _night()
    billing.clear()

    logs_failed, data_failed, _files = _night()

    assert (logs_failed, data_failed) == (False, False)
    assert _ages_left(company) == ([20, 200],) * 3


def test_entered_days_hold_while_the_plan_is_unknown(billing):
    company = _company("entered")
    org = company[0]
    _enter_days(org, 100)
    billing.add(str(org.pk))

    assert _night()[0] is True  # still told as failed

    # Recordings expire only by the org's chosen window, without consulting the plan.
    assert _ages_left(company) == ([20], list(AGES), [20, 200])
    late = timezone.now() - timedelta(days=200)
    assert gw_retention.request_log_expired(org, late)

    with pytest.raises(gw_retention.RetentionPurgeError):
        gw_retention.purge_expired_request_records()

    billing.clear()
    _night()
    assert _ages_left(company) == ([20], [20, 200], [20, 200])


def test_a_late_log_is_kept_while_only_the_plan_could_tell(billing):
    org = _company("late")[0]
    billing.add(str(org.pk))
    late = timezone.now() - timedelta(days=400)
    assert not gw_retention.request_log_expired(org, late)
    billing.clear()
    assert gw_retention.request_log_expired(org, late)


def test_an_unknown_plan_does_not_matter_without_saved_days(billing):
    """Then only the days somebody entered count, and no plan can cut those."""
    org = Organization.objects.create(name="Entered Only")
    billing.add(str(org.pk))
    _enter_days(org, 100)
    AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        request_id="req-200",
        started_at=timezone.now() - timedelta(days=200),
    )

    assert gw_retention.purge_expired_request_logs()[str(org.pk)] == {"request_logs": 1}


def test_a_company_whose_deletion_fails_does_not_stop_the_others(billing):
    first, second = _company("breaks"), _company("goes-on")
    delete = gw_retention._delete_expired_request_logs_for_org

    def flaky(org_id, *args, **kwargs):
        if org_id == str(first[0].pk):
            raise RuntimeError("the connection was lost")
        return delete(org_id, *args, **kwargs)

    with patch.object(
        gw_retention, "_delete_expired_request_logs_for_org", side_effect=flaky
    ):
        assert _night()[0] is True

    assert _ages_left(first)[0] == list(AGES)
    assert _ages_left(second)[0] == [20, 200]


@pytest.mark.parametrize("kind", ["eval results", "recordings"])
def test_a_deletion_that_fails_stops_no_other_company_and_no_other_job(billing, kind):
    first, second = _company("breaks"), _company("goes-on")
    if kind == "eval results":
        target, name = "tracer.services.eval_tasks.entries", "soft_delete_eval_results"
        broken = {row.pk for row in first[1].values()}
    else:
        target, name = dre.__name__, "scrub_expired_recording_urls"
        broken = {row.pk for row in first[2].values()}
    real = getattr(import_module(target), name)

    def flaky(rows, *args, **kwargs):
        if any(row.pk in broken for row in rows):
            raise RuntimeError("deadlock detected")
        return real(rows, *args, **kwargs)

    with patch(f"{target}.{name}", side_effect=flaky):
        assert _night()[1] is True

    kept, all_kept = [20, 200], list(AGES)
    assert _ages_left(second) == (kept, kept, kept)
    assert _ages_left(first) == (
        (kept, all_kept, kept) if kind == "eval results" else (kept, kept, all_kept)
    )
    # What is left of it goes in the next night.
    assert _night()[1] is False
    assert _ages_left(first) == (kept, kept, kept)


@pytest.mark.parametrize(
    "contract",
    [
        {"plan_key": "business", "extra_limits": {"retention_days": "two years"}},
        {"plan_key": "business", "extra_limits": {"observe_retention_days": "a year"}},
        {"plan_key": "bussiness"},
        {"plan_key": ""},
    ],
    ids=["days for all kinds", "days for traces", "a misspelt plan", "no plan"],
)
def test_a_contract_that_cannot_be_read_cuts_nothing(billing, contract):
    company = _company("contract")
    limits = contract.get("extra_limits", {})
    if limits.get("retention_days") is not None:
        kinds = ("gateway_logs", "eval_results", "simulation_recordings")
        limits = {"retention_days": dict.fromkeys(kinds, limits["retention_days"])}
    row = OrganizationBillingContract.objects.create(
        organization=company[0],
        plan_key=contract["plan_key"],
        status=ContractStatusChoices.ACTIVE,
        contract_start_date=timezone.now().date() - timedelta(days=30),
        extra_limits=limits,
    )

    # An unreadable contract override must fail closed for both logs and evals
    # so a malformed per-stream value can never shorten a purge cutoff.
    assert _night()[:2] == (True, True)
    # Recordings expire only by the org's chosen window, never cut by a contract.
    assert _ages_left(company) == (list(AGES), list(AGES), [20, 200])

    # Somebody corrects it.
    row.plan_key, row.extra_limits = "business", {}
    row.save(update_fields=["plan_key", "extra_limits"])
    assert _night()[:2] == (False, False)
    assert _ages_left(company) == ([20, 200],) * 3


def test_a_malformed_contract_override_never_shortens_a_longer_saved_window(billing):
    """A 730-day saved policy under a malformed contract override fails closed
    instead of falling back to the plan ceiling (365d) and deleting 400d data."""
    company = _company("long-saved-malformed-contract")
    org = company[0]
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type="eval_results"
    ).update(retention_days=730)
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="business",
        status=ContractStatusChoices.ACTIVE,
        contract_start_date=timezone.now().date() - timedelta(days=30),
        extra_limits={"retention_days": {"eval_results": "two years"}},
    )

    with pytest.raises((TypeError, ValueError)):
        rp.get_effective_retention_days(str(org.pk), "eval_results", strict=True)

    assert _night()[1] is True
    assert _ages_left(company)[1] == list(AGES)
