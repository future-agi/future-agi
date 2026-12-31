"""Data is deleted only by days that somebody chose, bought, agreed or entered.

An install can hold rows with days that nobody chose: one that came with the choice of
a gateway log storage mode, and the 30-day ``PlanEntitlement`` rows that migration 0044
wrote for every organization without a paid plan. The nightly jobs took those days and
deleted gateway logs, eval results and recordings for good.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps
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
from ee.usage.services.entitlements import GRANDFATHERED_PLAN, Entitlements
from ee.usage.tests.test_data_retention_enforcement_db import (
    _make_eval_row,
    _make_org_context,
    _make_sim_call_and_snapshot,
)

pytestmark = pytest.mark.django_db

MODES = ("off", "raw_050", "observe_100")


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off: test_retention_counts_before_it_deletes."""
    settings.RETENTION_DELETES_DATA = True


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(name="Saved Retention Org")


@pytest.fixture
def self_hosted():
    with (
        patch.object(rp, "_retention_deletion_worker_available", return_value=False),
        patch.object(rp.apps, "is_installed", return_value=False),
    ):
        yield


@pytest.fixture
def cloud():
    is_installed = rp.apps.is_installed
    with (
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
        patch.object(
            rp.apps,
            "is_installed",
            side_effect=lambda name: (
                name == "ee.cloud.control_plane" or is_installed(name)
            ),
        ),
    ):
        yield


@pytest.fixture
def worker_without_cloud():
    """The deletion jobs are there, Cloud's control plane is not."""
    with (
        patch.object(rp, "_retention_deletion_worker_available", return_value=True),
        patch.object(rp.apps, "is_installed", return_value=False),
    ):
        yield


def _logs(org: Organization) -> dict[int, AgentccRequestLog]:
    """One request log for each age in days."""
    now = timezone.now()
    return {
        age: AgentccRequestLog.no_workspace_objects.create(
            organization=org,
            request_id=f"req-{age}",
            started_at=now - timedelta(days=age),
        )
        for age in (2, 20, 400)
    }


def _ages_left_after_the_night(org: Organization) -> list[int]:
    logs = _logs(org)
    gw_retention.purge_expired_request_logs()
    left = AgentccRequestLog._base_manager.filter(
        pk__in=[log.pk for log in logs.values()]
    ).values_list("request_id", flat=True)
    ages = sorted(int(request_id.removeprefix("req-")) for request_id in left)
    AgentccRequestLog._base_manager.filter(organization=org).delete()
    return ages


def _enter_days(org: Organization, days: int) -> None:
    """ "Request log retention (days)" on the gateway page."""
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        privacy={"retention": {"request_log_days": days}},
    )
    AgentccSavedLogRetention.objects.create(organization=org, request_log_days=days)


def _choose(org: Organization, mode: str) -> None:
    """The log storage mode. Who has observe_100 keeps it, but nobody can choose it
    any more, so its row is made as an older version made it."""
    if mode == "observe_100":
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="gateway_logs",
            retention_days=14,
            gateway_log_storage_mode=mode,
        )
        return
    rp.apply_retention_change(org, {"gateway_log_storage_mode": mode}, self_hosted=True)


def _buy(org: Organization, days: int) -> None:
    PlanEntitlement.objects.create(
        organization=org,
        plan="custom",
        feature="retention_gateway_logs_days",
        value_int=days,
    )


def _migration_0044(org: Organization) -> None:
    for stream in ("traces", "gateway_logs", "eval_results", "sim_recordings"):
        PlanEntitlement.objects.create(
            organization=org,
            plan=GRANDFATHERED_PLAN,
            feature=f"retention_{stream}_days",
            value_int=30,
        )


class TestSelfHosted:
    pytestmark = pytest.mark.usefixtures("self_hosted")

    @pytest.mark.parametrize("mode", MODES)
    def test_the_choice_of_a_storage_mode_deletes_no_log(self, org, mode):
        assert _ages_left_after_the_night(org) == [2, 20, 400]

        _choose(org, mode)

        row = OrganizationRetentionPolicy.objects.get(organization=org)
        assert row.gateway_log_storage_mode == mode
        assert _ages_left_after_the_night(org) == [2, 20, 400]
        assert not gw_retention.request_log_expired(
            org, timezone.now() - timedelta(days=400)
        )

    @pytest.mark.parametrize("mode", MODES)
    def test_entered_days_go_on_to_count_as_they_are(self, org, mode):
        _enter_days(org, 365)
        assert _ages_left_after_the_night(org) == [2, 20]

        _choose(org, mode)

        assert _ages_left_after_the_night(org) == [2, 20]

    def test_a_row_that_is_there_already_deletes_no_log(self, org):
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="gateway_logs", retention_days=14
        )
        shortened = Organization.objects.create(name="Shortened Org")
        OrganizationRetentionPolicy.objects.create(
            organization=shortened,
            data_type="gateway_logs",
            retention_days=90,
            pending_days=14,
            pending_effective_at=timezone.now() - timedelta(days=1),
        )

        assert _ages_left_after_the_night(org) == [2, 20, 400]
        assert _ages_left_after_the_night(shortened) == [2, 20, 400]

    def test_the_rows_of_migration_0044_delete_nothing(self):
        org, workspace, user = _make_org_context("migrated")
        _migration_0044(org)

        self._nothing_is_deleted(org, workspace, user)

    def test_saved_rows_of_the_other_kinds_of_data_delete_nothing(self):
        org, workspace, user = _make_org_context("other-kinds")
        for data_type in ("eval_results", "simulation_recordings"):
            OrganizationRetentionPolicy.objects.create(
                organization=org, data_type=data_type, retention_days=14
            )

        self._nothing_is_deleted(org, workspace, user)

    @staticmethod
    def _nothing_is_deleted(org, workspace, user):
        old = timezone.now() - timedelta(days=400)
        eval_row = _make_eval_row(org, workspace, created_at=old)
        call, snapshot = _make_sim_call_and_snapshot(
            org, workspace, user, created_at=old
        )
        urls = (call.recording_url, call.stereo_recording_url, snapshot.recording_url)
        delete_object = MagicMock(return_value=True)

        result = dre.enforce_org_data_retention(delete_object_fn=delete_object)

        assert result == {"eval_results": {}, "simulation_recordings": {}}
        delete_object.assert_not_called()
        for row in (eval_row, call, snapshot):
            row.refresh_from_db()
        assert eval_row.deleted is False
        assert urls == (
            call.recording_url,
            call.stereo_recording_url,
            snapshot.recording_url,
        )
        assert _ages_left_after_the_night(org) == [2, 20, 400]


class TestTheDeletionWorkerWithoutCloud:
    pytestmark = pytest.mark.usefixtures("worker_without_cloud")

    @pytest.mark.parametrize("mode", [None, *MODES])
    def test_the_rows_of_migration_0044_delete_nothing(self, mode):
        org, workspace, user = _make_org_context("worker-only")
        _migration_0044(org)
        if mode is not None:
            _choose(org, mode)

        TestSelfHosted._nothing_is_deleted(org, workspace, user)

    def test_entered_days_and_the_days_of_a_plan_entitlement_count(self, org):
        _migration_0044(org)
        _enter_days(org, 365)
        assert _ages_left_after_the_night(org) == [2, 20]

        _buy(org, 10)
        assert _ages_left_after_the_night(org) == [2, 20]
        with (
            override_settings(RETENTION_ENFORCE_PLAN_WINDOWS=True),
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
        ):
            assert _ages_left_after_the_night(org) == [2]

    @pytest.mark.parametrize(
        ("plan", "saved", "shortened_to", "expected"),
        [
            pytest.param("team", 30, None, None, id="a mode on Team"),
            pytest.param("team", 90, None, 90, id="longer than the plan"),
            pytest.param("business", 30, None, None, id="a mode, then Business"),
            pytest.param("business", 365, 90, 90, id="back to the included days"),
            pytest.param("business", 90, 30, None, id="shortened on a smaller plan"),
            pytest.param("enterprise", 30, None, None, id="a mode on Team, then more"),
            pytest.param("enterprise", 90, None, None, id="a mode on Business"),
            pytest.param("enterprise", 365, 90, 90, id="shortened and confirmed"),
            pytest.param("enterprise", 180, None, 180, id="lengthened after that"),
            pytest.param("enterprise", 365, None, None, id="a mode on Enterprise"),
        ],
    )
    def test_a_row_counts_only_by_days_that_somebody_chose(
        self, org, plan, saved, shortened_to, expected
    ):
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="gateway_logs",
            retention_days=saved,
            days_saved_at=timezone.now(),
            pending_days=shortened_to,
            pending_effective_at=(
                timezone.now() - timedelta(days=1) if shortened_to else None
            ),
        )
        with patch.object(
            rp,
            "resolve_org_plan_config",
            return_value=rp.PLAN_RETENTION_CONFIGS[plan],
        ):
            assert (
                rp.get_effective_retention_days(str(org.pk), "gateway_logs") == expected
            )

    @pytest.mark.parametrize(
        ("plan_gives", "row_days", "expected"),
        [
            (14, 90, 365),
            (14, 30, 365),
            (400, 30, 400),
            (-1, 30, -1),
            (14, None, 365),
        ],
    )
    def test_a_row_that_nobody_chose_hides_no_log_earlier_than_before(
        self, org, plan_gives, row_days, expected
    ):
        """The job that hides logs asks here. A contract without a stored plan got the
        smallest plan's days. Neither those nor the row cut what the contract includes."""
        OrganizationBillingContract.objects.create(
            organization=org,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
        )
        if row_days is not None:
            OrganizationRetentionPolicy.objects.create(
                organization=org, data_type="gateway_logs", retention_days=row_days
            )
        with patch.object(Entitlements, "get_limit", return_value=plan_gives):
            days = Entitlements.get_retention_days(
                str(org.pk), "gateway_logs", use_cache=False
            )
        assert days == expected

    @pytest.mark.skipif(
        apps.is_installed("ee.cloud.control_plane"),
        reason="beside the private part of Cloud, that part answers this address",
    )
    def test_what_an_owner_shortens_is_deleted_and_the_answer_says_the_same(
        self, auth_client, organization
    ):
        """Through the address of the API, from the answer to the nightly job."""
        OrganizationBillingContract.objects.create(
            organization=organization,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
            observe_retention_days=730,
        )

        def ask(days):
            return auth_client.post(
                "/usage/v2/retention/update/",
                {
                    "data_type": "gateway_logs",
                    "days": days,
                    "confirm_shortening": True,
                },
                format="json",
            )

        def shown():
            answer = auth_client.get("/usage/v2/retention/")
            return answer.json()["result"]["retention_days"]["gateway_logs"]

        def used():
            return gw_retention.resolve_org_gateway_log_retention_days(
                str(organization.pk)
            )

        assert (shown(), used()) == (730, None)
        assert _ages_left_after_the_night(organization) == [2, 20, 400]

        answer = ask(90)
        assert answer.status_code == 200, answer.content
        # Nothing goes while the seven days run.
        assert (shown(), used()) == (730, None)
        assert _ages_left_after_the_night(organization) == [2, 20, 400]

        row = OrganizationRetentionPolicy.objects.filter(organization=organization)
        row.update(pending_effective_at=timezone.now() - timedelta(minutes=1))
        assert (shown(), used()) == (90, 90)
        assert _ages_left_after_the_night(organization) == [2, 20]

        # Longer again, and still shorter than the contract.
        assert ask(180).status_code == 200
        assert (shown(), used()) == (180, 180)
        assert _ages_left_after_the_night(organization) == [2, 20]

        assert ask(730).status_code == 200
        assert (shown(), used()) == (730, None)
        assert _ages_left_after_the_night(organization) == [2, 20, 400]


@contextmanager
def _plan_windows(enabled: bool):
    with (
        override_settings(RETENTION_ENFORCE_PLAN_WINDOWS=enabled),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
    ):
        yield


class TestCloud:
    """Plan, purchase, contract and entered days count. The row of the storage mode
    holds the days of the plan on which the mode was chosen, and shortens nothing."""

    pytestmark = pytest.mark.usefixtures("cloud")

    # Two plans, and the days that a contract agreed for gateway logs. The sync of a
    # purchase or a contract writes them as a plan entitlement.
    @pytest.mark.parametrize(
        ("mode_chosen_with", "given", "left"),
        [
            pytest.param(30, 90, [2, 20], id="Team, then Business"),
            pytest.param(30, 730, [2, 20, 400], id="Team, then a contract"),
            pytest.param(90, 730, [2, 20, 400], id="Business, then a contract"),
            pytest.param(30, 30, [2, 20], id="Team, and stays there"),
            pytest.param(730, 10, [2], id="a contract, then a smaller plan"),
        ],
    )
    def test_a_storage_mode_that_was_chosen_on_another_plan_changes_no_days(
        self, org, mode_chosen_with, given, left
    ):
        with _plan_windows(True):
            _buy(org, given)
            assert _ages_left_after_the_night(org) == left

            OrganizationRetentionPolicy.objects.create(
                organization=org,
                data_type="gateway_logs",
                retention_days=mode_chosen_with,
                gateway_log_storage_mode="raw_050",
            )

            assert _ages_left_after_the_night(org) == left

    @pytest.mark.parametrize("plan_windows", [False, True])
    @pytest.mark.parametrize("saved", [14, 30, 90, 500])
    def test_a_row_counts_only_when_it_is_longer_than_the_contract(
        self, org, plan_windows, saved
    ):
        OrganizationBillingContract.objects.create(
            organization=org,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=timezone.now().date() - timedelta(days=30),
            extra_limits={"retention_days": {"gateway_logs": 180}},
        )
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="gateway_logs", retention_days=saved
        )

        with _plan_windows(plan_windows):
            days = rp.get_effective_retention_days(str(org.pk), "gateway_logs")
            assert days == max(180, saved)
            if not plan_windows and saved == 14:
                left = [2, 20, 400]
            else:
                left = [2, 20, 400] if saved == 500 else [2, 20]
            assert _ages_left_after_the_night(org) == left

    @pytest.mark.parametrize("plan_windows", [False, True])
    @pytest.mark.parametrize(
        ("saved", "shortened_to"),
        [
            pytest.param(365, None, id="enterprise-mode-row-365d"),
            pytest.param(365, 90, id="matured-shortening-90d"),
        ],
    )
    def test_a_365_day_row_does_not_delete_logs_under_a_730_day_contract(
        self, org, plan_windows, saved, shortened_to
    ):
        """A storage-mode 365-day row (or matured shortening) never cuts gateway
        logs below a 730-day contract on Cloud, whether plan windows are off or on."""
        OrganizationBillingContract.objects.create(
            organization=org,
            plan_key="enterprise",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=timezone.now().date() - timedelta(days=30),
            extra_limits={"retention_days": {"gateway_logs": 730}},
        )
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="gateway_logs",
            retention_days=saved,
            pending_days=shortened_to,
            pending_effective_at=(
                timezone.now() - timedelta(days=1) if shortened_to else None
            ),
            gateway_log_storage_mode="raw_050",
        )

        with _plan_windows(plan_windows):
            assert gw_retention.resolve_org_gateway_log_policy_days(str(org.pk)) == 730
            assert _ages_left_after_the_night(org) == [2, 20, 400]

    @pytest.mark.parametrize("plan_windows", [False, True])
    def test_a_business_contract_above_plan_max_is_not_shortened(
        self, org, plan_windows
    ):
        """A Business contract agreeing 730 gateway_logs days keeps 400-day logs
        even beside an older 90-day gateway_logs row (never clamped to Business 365d)."""
        OrganizationBillingContract.objects.create(
            organization=org,
            plan_key="business",
            status=ContractStatusChoices.ACTIVE,
            contract_start_date=timezone.now().date() - timedelta(days=30),
            extra_limits={"retention_days": {"gateway_logs": 730}},
        )
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="gateway_logs",
            retention_days=90,
            gateway_log_storage_mode="raw_050",
        )

        with _plan_windows(plan_windows):
            assert rp.days_promised_by_contract(str(org.pk), "gateway_logs") == 730
            assert gw_retention.resolve_org_gateway_log_policy_days(str(org.pk)) == 730
            assert _ages_left_after_the_night(org) == [2, 20, 400]

    @pytest.mark.parametrize("grandfathered", [False, True])
    def test_the_choice_of_a_storage_mode_leaves_the_days_as_they_are(
        self, org, grandfathered
    ):
        with _plan_windows(True):
            if grandfathered:
                _migration_0044(org)

            def days():
                return (
                    gw_retention.resolve_org_gateway_log_retention_days(str(org.pk)),
                    rp.get_effective_retention_days(str(org.pk), "gateway_logs"),
                    rp.get_org_retention_summary(org)["retention_days"],
                )

            before = days()
            rp.apply_retention_change(
                org, {"gateway_log_storage_mode": "raw_050"}, self_hosted=True
            )

            assert before[0] == (30 if grandfathered else None)
            assert days() == before

    @pytest.mark.parametrize("plan_windows", [False, True])
    @pytest.mark.parametrize(
        ("plan", "saved"),
        [
            ("team", 30),
            ("team", 90),
            ("business", 30),
            ("business", 365),
            ("enterprise", 365),
            ("enterprise", 30),
            ("enterprise", 90),
        ],
    )
    def test_a_row_is_no_window_on_any_plan(self, org, plan_windows, plan, saved):
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="gateway_logs", retention_days=saved
        )
        with (
            _plan_windows(plan_windows),
            patch.object(
                rp,
                "resolve_org_plan_config",
                return_value=rp.PLAN_RETENTION_CONFIGS[plan],
            ),
        ):
            assert rp.get_effective_retention_days(str(org.pk), "gateway_logs") is None
            assert gw_retention.resolve_org_gateway_log_policy_days(str(org.pk)) is None
            assert _ages_left_after_the_night(org) == [2, 20, 400]

    @pytest.mark.parametrize("plan_windows", [False, True])
    def test_without_the_plan_the_row_deletes_nothing(self, org, plan_windows):
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="gateway_logs", retention_days=30
        )
        logs = _logs(org)
        with (
            _plan_windows(plan_windows),
            patch.object(rp, "resolve_org_plan_config", side_effect=RuntimeError),
            pytest.raises(gw_retention.RetentionPurgeError),
        ):
            gw_retention.purge_expired_request_logs()

        kept = AgentccRequestLog._base_manager.filter(organization=org).count()
        assert kept == len(logs)

    @pytest.mark.parametrize("plan_windows", [False, True])
    def test_a_window_that_was_shortened_counts_after_its_grace(
        self, org, plan_windows
    ):
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="eval_results",
            retention_days=90,
            pending_days=30,
            days_saved_at=timezone.now(),
            pending_effective_at=timezone.now() + timedelta(days=5),
        )
        with (
            _plan_windows(plan_windows),
            patch.object(
                rp,
                "resolve_org_plan_config",
                return_value=rp.PLAN_RETENTION_CONFIGS["business"],
            ),
        ):
            assert dre.active_retention_days_by_org("eval_results") == {str(org.pk): 90}
            OrganizationRetentionPolicy.objects.update(
                pending_effective_at=timezone.now() - timedelta(minutes=5)
            )
            assert dre.active_retention_days_by_org("eval_results") == {str(org.pk): 30}
