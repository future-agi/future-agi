"""Shorter days that were saved before the nightly jobs of Cloud went by them.

Up to release 1.68.2 no job of Cloud read a saved row, so days could stand there without
any effect. An update must not begin to delete by them, also not once the deletion is
turned on. They hold from the moment on that somebody saves them again.
"""

from __future__ import annotations

import io
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.management import call_command
from django.utils import timezone

from agentcc.services import retention as gw_retention
from ee.usage.admin import OrganizationRetentionPolicyAdmin
from ee.usage.models.custom_billing import (
    ContractStatusChoices,
    OrganizationBillingContract,
)
from ee.usage.models.retention_policy import (
    GatewayLogStorageModeChoices,
    OrganizationRetentionPolicy,
)
from ee.usage.models.usage import OrganizationSubscription, SubscriptionTier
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
from tfc.retention_switch import Expired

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


def test_they_delete_nothing_and_are_not_shown(billing, cloud):  # noqa: F811 - pytest fixture imported into module scope
    company = _company_with(100)

    assert _night()[:2] == (False, False)

    assert _others_left(company) == ALL
    assert _days_shown(company[0]) == dict.fromkeys(KINDS, 365)


def test_saved_again_they_hold_after_the_days_of_grace(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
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
    # The first chosen window expires nothing until its grace period ends.
    assert _others_left(company) == ALL

    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        pending_effective_at=timezone.now() - timedelta(minutes=1)
    )
    assert _days_shown(org) == dict.fromkeys(KINDS, 100)
    assert _night()[:2] == (False, False)
    assert _others_left(company) == ([20], [20])


def test_a_save_in_the_staff_form_counts(billing, cloud):  # noqa: F811 - pytest fixture imported into module scope
    company = _company_with(100)
    form = OrganizationRetentionPolicyAdmin(OrganizationRetentionPolicy, AdminSite())

    for row in OrganizationRetentionPolicy.objects.filter(organization=company[0]):
        form.save_model(MagicMock(), row, form=None, change=True)
    _night()

    assert _others_left(company) == ([20], [20])


def test_outside_cloud_they_hold_as_before(billing, own_server):  # noqa: F811 - pytest fixture imported into module scope
    """There a job went by them already."""
    company = _company_with(100)

    _night()

    assert _others_left(company) == ([20], [20])


def test_a_change_of_the_plan_does_not_put_them_in_force(billing, cloud):  # noqa: F811 - pytest fixture imported into module scope
    """Without an active contract, clamping cuts rows above the new plan and does
    not put them in force."""
    company = _company("before")
    OrganizationRetentionPolicy.objects.filter(organization=company[0]).update(
        retention_days=365, days_saved_at=None
    )

    assert rp.clamp_org_retention_policies_to_plan(company[0], target_plan="team")
    _night()

    assert _others_left(company) == ALL


def _report(*args: str) -> str:
    out = io.StringIO()
    call_command("retention_report", *args, stdout=out)
    return out.getvalue()


def test_ending_an_earlier_subscription_does_not_cut_a_contract_companys_saved_days(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
    monkeypatch,
):
    """Reader sequence: a company with a 730-day active contract saves 365 days
    for eval results and recordings, then its earlier self-serve subscription ends.
    The saved 365-day rows must hold (not be cut to Developer 14d), nightly jobs
    must keep everything up to 365 days, and retention_report must accurately
    report that the saved 365 days hold."""
    monkeypatch.setattr(rp, "_retention_deletion_worker_available", lambda: True)
    company = _company("contract-ended-sub")
    org = company[0]
    OrganizationRetentionPolicy.objects.filter(organization=org).delete()
    OrganizationSubscription.objects.filter(organization=org).delete()
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.create(
        organization=org, subscription_tier=tier, plan="payg"
    )
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        status=ContractStatusChoices.ACTIVE,
        observe_retention_days=730,
        contract_start_date=timezone.now().date() - timedelta(days=300),
        contract_end_date=timezone.now().date() + timedelta(days=200),
    )

    for kind in KINDS:
        rp.apply_retention_change(
            org, {"data_type": kind, "days": 365, "confirm_shortening": True}
        )
    # Grace period elapses: 365 days are now the active saved rows.
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=365, pending_days=None, pending_effective_at=None
    )

    # Simulate mirror_subscription_ended -> sync_plan_retention(..., plan="developer")
    assert rp.clamp_org_retention_policies_to_plan(org.pk, target_plan="developer") == 0

    rows = {
        row.data_type: (row.retention_days, row.days_saved_at)
        for row in OrganizationRetentionPolicy.objects.filter(organization=org)
    }
    for kind in KINDS:
        assert rows[kind][0] == 365
        assert rows[kind][1] is not None
        assert rp.get_effective_retention_days(str(org.pk), kind, strict=True) == 365
        assert rp.days_saved_in_the_product(str(org.pk), kind) == 365
    assert _days_shown(org) == dict.fromkeys(KINDS, 365)

    # Real retention_report shows 365 saved days (below 730 contract) holding, not 14 clamped days.
    report_json = [json.loads(line) for line in _report("--json").splitlines()]
    report_text = _report()
    matched = [
        row
        for row in report_json
        if row.get("organization_id") == str(org.pk) and row.get("data") in KINDS
    ]
    assert len(matched) == 2
    assert all(row["days"] == 365 and row["days_are_saved"] is True for row in matched)
    assert all(row["contract_days"] == 730 for row in matched)
    assert str(org.pk) in report_text.partition("fewer days are saved")[2]
    assert (
        str(org.pk)
        not in report_text.partition("DO NOT TURN THE DELETION ON")[2].partition("\n")[
            0
        ]
    )

    # Nightly deletion keeps 20d and 200d data and removes only 400d (> 365d).
    assert _night()[:2] == (False, False)
    assert _others_left(company) == ([20, 200], [20, 200])


def test_plan_change_does_not_cut_contract_days_or_gateway_log_mode(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
):
    """A saved 700-day window on a 730-day contract stays 700 when target_plan is
    payg (90d ceiling), and gateway_log_storage_mode stays on when target_plan is
    developer."""
    org = _company("contract-payg-clamp")[0]
    now = timezone.now()
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        status=ContractStatusChoices.ACTIVE,
        observe_retention_days=730,
        contract_start_date=now.date() - timedelta(days=90),
        contract_end_date=now.date() + timedelta(days=200),
    )
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=700,
        days_saved_at=now,
        gateway_log_storage_mode=GatewayLogStorageModeChoices.RAW_050,
    )

    assert rp.clamp_org_retention_policies_to_plan(org, target_plan="payg") == 0
    assert rp.clamp_org_retention_policies_to_plan(org, target_plan="developer") == 0

    for row in OrganizationRetentionPolicy.objects.filter(organization=org):
        assert row.retention_days == 700
        assert row.days_saved_at is not None
        assert row.gateway_log_storage_mode == GatewayLogStorageModeChoices.RAW_050


def test_clamped_rows_clear_days_saved_at_and_report_warns(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
):
    """When clamping actually cuts a row (e.g., downgrade without an active
    contract, or a row exceeding an active non-custom contract ceiling), it clears
    days_saved_at so the cut number is never treated as saved in the product."""
    org = _company("clamped-clears-saved")[0]
    now = timezone.now()
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=365, days_saved_at=now
    )

    assert rp.clamp_org_retention_policies_to_plan(org, target_plan="developer") > 0
    for kind in KINDS:
        row = OrganizationRetentionPolicy.objects.get(organization=org, data_type=kind)
        assert row.retention_days == 14
        assert row.days_saved_at is None
        assert rp.days_saved_in_the_product(str(org.pk), kind) is None

    # If the org later has a Business contract (730d promised) while an old 14d row
    # sits in the DB, retention_report must say DO NOT TURN THE DELETION ON.
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="business",
        status=ContractStatusChoices.ACTIVE,
        observe_retention_days=730,
        contract_start_date=now.date() - timedelta(days=10),
        contract_end_date=now.date() + timedelta(days=200),
    )
    line = Expired(str(org.pk), "eval_results", 14, 1, None, 0)
    with patch.object(gw_retention, "expired_request_logs", return_value=[line]):
        report_json = [json.loads(r) for r in _report("--json").splitlines()]
        report_text = _report()
    shown = next(
        r
        for r in report_json
        if (r.get("organization_id"), r.get("data")) == (str(org.pk), "eval_results")
    )
    assert shown["days_are_saved"] is False
    assert shown["contract_days"] == 730
    assert str(org.pk) in report_text.partition("DO NOT TURN THE DELETION ON")[2]

    # Even if a leftover 14d row still carried a stale days_saved_at from before,
    # a non-custom contract plan cannot have saved 14d, so days_saved_in_the_product
    # returns None and retention_report still warns.
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type="eval_results"
    ).update(days_saved_at=now)
    assert rp.days_saved_in_the_product(str(org.pk), "eval_results") is None
    with patch.object(gw_retention, "expired_request_logs", return_value=[line]):
        report_json = [json.loads(r) for r in _report("--json").splitlines()]
        report_text = _report()
    shown = next(
        r
        for r in report_json
        if (r.get("organization_id"), r.get("data")) == (str(org.pk), "eval_results")
    )
    assert shown["days_are_saved"] is False
    assert str(org.pk) in report_text.partition("DO NOT TURN THE DELETION ON")[2]


def test_non_enterprise_contract_per_stream_days_are_not_clamped(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
):
    """A Business contract with per-stream agreed retention days keeps those days
    across plan clamps, while streams above its ceiling are clamped and lose
    days_saved_at."""
    org = _company("biz-contract-per-stream")[0]
    now = timezone.now()
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="business",
        status=ContractStatusChoices.ACTIVE,
        extra_limits={"retention_days": {"eval_results": 730}},
        contract_start_date=now.date() - timedelta(days=30),
        contract_end_date=now.date() + timedelta(days=200),
    )
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type="eval_results"
    ).update(retention_days=730, days_saved_at=now)
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type="simulation_recordings"
    ).update(retention_days=730, days_saved_at=now)

    assert rp.clamp_org_retention_policies_to_plan(org, target_plan="developer") == 1

    eval_row = OrganizationRetentionPolicy.objects.get(
        organization=org, data_type="eval_results"
    )
    sim_row = OrganizationRetentionPolicy.objects.get(
        organization=org, data_type="simulation_recordings"
    )
    assert eval_row.retention_days == 730
    assert eval_row.days_saved_at is not None
    assert sim_row.retention_days == 365
    assert sim_row.days_saved_at is None


@pytest.mark.parametrize("plan_key", ["enterprise", "custom"])
def test_stale_subfloor_row_on_enterprise_or_custom_contract_warns_and_preserves_data(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
    plan_key,
):
    """An active Enterprise or Custom 730d contract carrying a stale clamped or
    pre-upgrade Developer 14d row (with days_saved_at set) must not treat 14d as
    customer-saved, must make retention_report warn DO NOT TURN THE DELETION ON
    when a 14d window is reported, and must leave 20d/200d/400d data untouched on
    a RETENTION_DELETES_DATA=true night."""
    company = _company(f"stale-14d-{plan_key}")
    org = company[0]
    now = timezone.now()
    OrganizationBillingContract.objects.create(
        organization=org,
        plan_key=plan_key,
        status=ContractStatusChoices.ACTIVE,
        observe_retention_days=730,
        contract_start_date=now.date() - timedelta(days=90),
        contract_end_date=now.date() + timedelta(days=200),
    )
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=14, days_saved_at=now
    )

    for kind in KINDS:
        assert rp.days_saved_in_the_product(str(org.pk), kind, strict=True) is None
        assert rp.get_effective_retention_days(str(org.pk), kind, strict=True) == 730
    assert _days_shown(org) == dict.fromkeys(KINDS, 730)

    lines = [Expired(str(org.pk), kind, 14, 1, None, 0) for kind in KINDS]
    with patch.object(gw_retention, "expired_request_logs", return_value=lines):
        report_json = [json.loads(r) for r in _report("--json").splitlines()]
        report_text = _report()
    matched = [
        r
        for r in report_json
        if r.get("organization_id") == str(org.pk)
        and r.get("data") in KINDS
        and r.get("days") == 14
    ]
    assert len(matched) == 2
    assert all(
        r["days_are_saved"] is False and r["contract_days"] == 730 for r in matched
    )
    do_not_line = report_text.partition("DO NOT TURN THE DELETION ON")[2].partition(
        "\n"
    )[0]
    assert str(org.pk) in do_not_line
    assert str(org.pk) not in report_text.partition("fewer days are saved")[2]

    # Nightly deletion with RETENTION_DELETES_DATA=true leaves 20d/200d/400d intact.
    assert _night()[:2] == (False, False)
    assert _others_left(company) == ALL


def test_enterprise_floor_and_bounds_for_saved_days(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
):
    """Enterprise/Custom saved-day validation rejects stale 30d and out-of-range
    >3650d rows, accepts valid >=90d rows (100d, 365d), and honors a lower
    contract-negotiated window."""
    org = _company("ent-bounds")[0]
    now = timezone.now()
    contract = OrganizationBillingContract.objects.create(
        organization=org,
        plan_key="enterprise",
        status=ContractStatusChoices.ACTIVE,
        observe_retention_days=730,
        contract_start_date=now.date() - timedelta(days=90),
        contract_end_date=now.date() + timedelta(days=200),
    )

    for bad_days in (14, 30, 89, 5000):
        OrganizationRetentionPolicy.objects.filter(
            organization=org, data_type="eval_results"
        ).update(retention_days=bad_days, days_saved_at=now)
        assert (
            rp.days_saved_in_the_product(str(org.pk), "eval_results", strict=True)
            is None
        )

    for good_days in (90, 100, 365):
        OrganizationRetentionPolicy.objects.filter(
            organization=org, data_type="eval_results"
        ).update(retention_days=good_days, days_saved_at=now)
        assert (
            rp.days_saved_in_the_product(str(org.pk), "eval_results", strict=True)
            == good_days
        )
        assert (
            rp.get_effective_retention_days(str(org.pk), "eval_results", strict=True)
            == good_days
        )

    # Explicitly negotiated shorter 30d contract lowers the floor to 30d (not 14d).
    contract.observe_retention_days = 30
    contract.save(update_fields=["observe_retention_days"])
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type="eval_results"
    ).update(retention_days=30, days_saved_at=now)
    assert rp.days_saved_in_the_product(str(org.pk), "eval_results", strict=True) == 30
    OrganizationRetentionPolicy.objects.filter(
        organization=org, data_type="eval_results"
    ).update(retention_days=14, days_saved_at=now)
    assert (
        rp.days_saved_in_the_product(str(org.pk), "eval_results", strict=True) is None
    )
    assert (
        rp.get_effective_retention_days(str(org.pk), "eval_results", strict=True) == 30
    )


def test_clamp_does_not_cut_contracted_retention_when_contract_lookup_fails(
    billing,  # noqa: F811 - pytest fixture imported into module scope
    cloud,  # noqa: F811 - pytest fixture imported into module scope
):
    company = _company_with(365)
    org = company[0]
    saved_at = timezone.now()
    OrganizationRetentionPolicy.objects.filter(organization=org).update(
        retention_days=365, days_saved_at=saved_at
    )

    with (
        patch.object(
            OrganizationBillingContract.objects,
            "filter",
            side_effect=RuntimeError("db unreachable"),
        ),
        patch.object(rp.logger, "exception") as log_exc,
        pytest.raises(RuntimeError, match="db unreachable"),
    ):
        rp.clamp_org_retention_policies_to_plan(org, target_plan="developer")

    log_exc.assert_called_once_with(
        "retention_contract_lookup_failed", org_id=str(org.pk)
    )
    rows = list(OrganizationRetentionPolicy.objects.filter(organization=org))
    assert rows
    assert all(row.retention_days == 365 for row in rows)
    assert all(row.days_saved_at == saved_at for row in rows)
