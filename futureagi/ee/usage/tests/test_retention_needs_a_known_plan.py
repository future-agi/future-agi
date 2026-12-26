"""The nightly jobs delete nothing of a company whose plan cannot be read.

A window longer than the included days holds only as far as the plan allows it. When the
billing state could not be read, an older and smaller plan stood in, its ceiling cut the
window, and gateway logs, eval results and recordings were gone for good. One such
company must not stop the others either.
"""

from __future__ import annotations

from datetime import timedelta
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig, AgentccRequestLog
from agentcc.services import retention as gw_retention
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.services import data_retention_enforcement as dre
from ee.usage.services import retention_policy as rp
from ee.usage.tests.test_data_retention_enforcement_db import (
    _make_eval_row,
    _make_org_context,
    _make_sim_call_and_snapshot,
)

pytestmark = pytest.mark.django_db

AGES = (20, 200, 400)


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
        patch.object(rp, "saved_retention_is_enforced", return_value=True),
    ):
        yield away


def _company(name: str):
    """A Business company that keeps logs, eval results and recordings for a year."""
    org, workspace, user = _make_org_context(name)
    for data_type in ("gateway_logs", "eval_results", "simulation_recordings"):
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type=data_type, retention_days=365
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
    assert _ages_left(companies[1]) == (list(AGES),) * 3
    assert files
    assert not [url for url in files if unknown in url]
    assert (logs_failed, data_failed) == (True, True)


def test_the_next_night_with_a_known_plan_makes_it_good(billing):
    company = _company("again")
    billing.add(str(company[0].pk))
    _night()
    billing.clear()

    logs_failed, data_failed, _files = _night()

    assert (logs_failed, data_failed) == (False, False)
    assert _ages_left(company) == ([20, 200],) * 3


def test_entered_days_wait_for_the_plan_too(billing):
    company = _company("entered")
    org = company[0]
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": 100}},
    )
    billing.add(str(org.pk))
    _night()
    assert _ages_left(company)[0] == list(AGES)
    assert not gw_retention.request_log_expired(
        org, timezone.now() - timedelta(days=400)
    )

    billing.clear()
    _night()
    assert _ages_left(company)[0] == [20]
    assert gw_retention.request_log_expired(org, timezone.now() - timedelta(days=200))


def test_an_unknown_plan_does_not_matter_without_saved_days(billing):
    """Then only the days somebody entered count, and no plan can cut those."""
    org = Organization.objects.create(name="Entered Only")
    billing.add(str(org.pk))
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": 100}},
    )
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
