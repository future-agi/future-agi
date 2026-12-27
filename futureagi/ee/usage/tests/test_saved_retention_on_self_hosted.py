"""A saved retention window deletes data only where saved windows are enforced.

A self-hosted install without the deletion worker refuses every choice of a window.
Yet it can hold rows with days: one that came with the choice of a gateway log storage
mode, one from an older version, and the 30-day ``PlanEntitlement`` rows that
migration 0044 wrote for every organization without a paid plan. The nightly jobs took
those days and deleted gateway logs, eval results and recordings for good.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from accounts.models import Organization
from agentcc.models import (
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccSavedLogRetention,
)
from agentcc.services import retention as gw_retention
from ee.usage.models.retention_policy import OrganizationRetentionPolicy
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services import data_retention_enforcement as dre
from ee.usage.services import retention_policy as rp
from ee.usage.services.entitlements import GRANDFATHERED_PLAN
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
def with_worker():
    with patch.object(rp, "_retention_deletion_worker_available", return_value=True):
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


class TestWithTheDeletionWorker:
    """Where windows are enforced, a chosen one counts and a storage mode sets none."""

    pytestmark = pytest.mark.usefixtures("with_worker")

    @pytest.mark.parametrize("grandfathered", [False, True])
    def test_the_choice_of_a_storage_mode_leaves_the_days_as_they_are(
        self, org, grandfathered
    ):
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

    @pytest.mark.parametrize(
        ("plan", "saved", "expected"),
        [
            ("team", 30, None),
            ("team", 90, 90),
            ("business", 30, None),
            ("business", 365, 365),
            ("enterprise", 365, None),
            ("enterprise", 90, 90),
        ],
    )
    def test_only_a_window_that_was_chosen_counts(self, org, plan, saved, expected):
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="gateway_logs", retention_days=saved
        )
        with patch.object(
            rp,
            "resolve_org_plan_config",
            return_value=rp.PLAN_RETENTION_CONFIGS[plan],
        ):
            assert (
                rp.get_effective_retention_days(str(org.pk), "gateway_logs") == expected
            )

    def test_without_the_plan_the_row_deletes_nothing(self, org):
        OrganizationRetentionPolicy.objects.create(
            organization=org, data_type="gateway_logs", retention_days=14
        )
        logs = _logs(org)
        with (
            patch.object(rp, "resolve_org_plan_config", side_effect=RuntimeError),
            pytest.raises(gw_retention.RetentionPurgeError),
        ):
            gw_retention.purge_expired_request_logs()

        kept = AgentccRequestLog._base_manager.filter(organization=org).count()
        assert kept == len(logs)

    def test_a_window_that_was_shortened_counts_after_its_grace(self, org):
        OrganizationRetentionPolicy.objects.create(
            organization=org,
            data_type="eval_results",
            retention_days=90,
            pending_days=30,
            days_saved_at=timezone.now(),
            pending_effective_at=timezone.now() + timedelta(days=5),
        )
        with patch.object(
            rp,
            "resolve_org_plan_config",
            return_value=rp.PLAN_RETENTION_CONFIGS["business"],
        ):
            assert dre.active_retention_days_by_org("eval_results") == {str(org.pk): 90}
            OrganizationRetentionPolicy.objects.update(
                pending_effective_at=timezone.now() - timedelta(minutes=5)
            )
            assert dre.active_retention_days_by_org("eval_results") == {str(org.pk): 30}
