"""Recurring runs of a named suite: API, idempotent tick, skips and regression alerts."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from rest_framework.test import APIClient

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import (
    HarnessNamedSuite,
    HarnessNamedSuiteMember,
    RunTest,
    SuiteSchedule,
    SuiteScheduleRun,
    TestExecution,
)
from simulate.services import suite_schedules as services
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.suite_schedule_alerts import alert_regression
from simulate.tests.test_harness_named_suites import _other_workspace, _outsider
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.evaluation_denials import EvaluationDenied

pytestmark = pytest.mark.django_db


@pytest.fixture
def environment(user, workspace):
    return _job(user, workspace, SUITE)


@pytest.fixture
def suite(environment, user):
    named = HarnessNamedSuite.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        name="Nightly",
        created_by=user,
    )
    for key in ("one", "two"):
        HarnessNamedSuiteMember.no_workspace_objects.create(
            named_suite=named, scenario_key=key
        )
    return named


def _client(user, environment):
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(environment.workspace_id))
    return client


def _base(environment):
    return f"/simulate/api/harness-environments/{environment.id}/suite-schedules/"


def _schedule(environment, suite, user, **fields):
    schedule = SuiteSchedule.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        named_suite=suite,
        cadence=fields.pop("cadence", "daily"),
        hour_utc=fields.pop("hour_utc", 6),
        created_by=user,
        **fields,
    )
    # A schedule made well before the slots the tests launch.
    SuiteSchedule.no_workspace_objects.filter(id=schedule.id).update(
        created_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    schedule.refresh_from_db()
    return schedule


def _execution(environment, status, completed=True):
    run_test = RunTest.no_workspace_objects.create(
        name="scheduled",
        organization=environment.organization,
        workspace=environment.workspace,
    )
    return TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=status,
        total_scenarios=2,
        total_calls=2,
        completed_calls=2 if completed else 0,
    )


class TestSlots:
    def test_daily_slot_is_today_after_the_hour_and_yesterday_before(self):
        schedule = SuiteSchedule(cadence="daily", hour_utc=6, weekday=None)
        after = datetime(2026, 3, 4, 7, 30, tzinfo=UTC)
        before = datetime(2026, 3, 4, 5, 0, tzinfo=UTC)
        assert services.latest_slot(schedule, after) == datetime(
            2026, 3, 4, 6, tzinfo=UTC
        )
        assert services.latest_slot(schedule, before) == datetime(
            2026, 3, 3, 6, tzinfo=UTC
        )

    def test_weekly_slot_lands_on_its_weekday(self):
        # 2026-03-04 is a Wednesday (2); the schedule is Monday (0) at 09:00.
        schedule = SuiteSchedule(cadence="weekly", hour_utc=9, weekday=0)
        now = datetime(2026, 3, 4, 12, tzinfo=UTC)
        assert services.latest_slot(schedule, now) == datetime(
            2026, 3, 2, 9, tzinfo=UTC
        )
        assert services.next_slot(schedule, now) == datetime(2026, 3, 9, 9, tzinfo=UTC)
        on_day_before_hour = datetime(2026, 3, 2, 8, tzinfo=UTC)
        assert services.latest_slot(schedule, on_day_before_hour) == datetime(
            2026, 2, 23, 9, tzinfo=UTC
        )

    def test_due_slot_skips_attempted_paused_and_stale(self, environment, suite, user):
        schedule = _schedule(environment, suite, user)
        now = datetime(2026, 3, 4, 6, 5, tzinfo=UTC)
        slot = datetime(2026, 3, 4, 6, tzinfo=UTC)
        assert services.due_slot(schedule, now) == slot
        schedule.last_slot_at = slot
        assert services.due_slot(schedule, now) is None
        schedule.last_slot_at = None
        assert services.due_slot(schedule, now + timedelta(hours=12)) is None
        schedule.paused = True
        assert services.due_slot(schedule, now) is None


class TestApi:
    def test_create_list_get_update_pause_resume_delete(self, user, environment, suite):
        client = _client(user, environment)
        created = client.post(
            _base(environment),
            {
                "named_suite_id": str(suite.id),
                "cadence": "daily",
                "hour_utc": 4,
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        body = created.json()
        assert body["named_suite_name"] == "Nightly"
        assert body["regression_threshold_pts"] == 10
        assert body["paused"] is False
        assert body["next_run_at"] is not None
        schedule_id = body["id"]

        listed = client.get(_base(environment)).json()
        assert [one["id"] for one in listed["schedules"]] == [schedule_id]
        detail = f"{_base(environment)}{schedule_id}/"
        assert client.get(detail).json()["hour_utc"] == 4

        updated = client.patch(
            detail,
            {"cadence": "weekly", "weekday": 2, "regression_threshold_pts": 5},
            format="json",
        )
        assert updated.status_code == 200, updated.content
        assert (updated.json()["cadence"], updated.json()["weekday"]) == ("weekly", 2)

        paused = client.post(f"{detail}pause/")
        assert paused.status_code == 200
        assert paused.json()["paused"] is True
        assert paused.json()["next_run_at"] is None
        resumed = client.post(f"{detail}resume/")
        assert resumed.json()["paused"] is False
        # Resuming does not start the slot missed while paused.
        assert SuiteSchedule.no_workspace_objects.get(id=schedule_id).last_slot_at

        history = client.get(f"{detail}history/")
        assert history.status_code == 200
        assert history.json()["runs"] == []

        assert client.delete(detail).status_code == 204
        assert client.get(detail).status_code == 404
        assert client.get(_base(environment)).json()["schedules"] == []

    def test_weekly_needs_a_weekday(self, user, environment, suite):
        response = _client(user, environment).post(
            _base(environment),
            {"named_suite_id": str(suite.id), "cadence": "weekly", "hour_utc": 4},
            format="json",
        )
        assert response.status_code == 400

    def test_a_suite_of_another_environment_is_refused(
        self, user, workspace, environment, suite
    ):
        other = _job(user, workspace, SUITE)
        response = _client(user, other).post(
            _base(other),
            {"named_suite_id": str(suite.id), "cadence": "daily", "hour_utc": 4},
            format="json",
        )
        assert response.status_code == 404

    def test_history_shows_results_and_skips(self, user, environment, suite):
        schedule = _schedule(environment, suite, user)
        SuiteScheduleRun.no_workspace_objects.create(
            schedule=schedule,
            slot_at=datetime(2026, 3, 3, 6, tzinfo=UTC),
            status="completed",
            pass_rate=90,
        )
        SuiteScheduleRun.no_workspace_objects.create(
            schedule=schedule,
            slot_at=datetime(2026, 3, 4, 6, tzinfo=UTC),
            status="skipped",
            skip_code="run_limit_over_policy",
            skip_reason="Over the workspace maximum",
        )
        runs = (
            _client(user, environment)
            .get(f"{_base(environment)}{schedule.id}/history/")
            .json()["runs"]
        )
        assert [(r["status"], r["pass_rate"]) for r in runs] == [
            ("skipped", None),
            ("completed", 90),
        ]
        assert runs[0]["skip_reason"] == "Over the workspace maximum"

    @pytest.mark.parametrize("outside", ["organization", "workspace"])
    def test_another_organization_or_workspace_is_refused(
        self, user, environment, suite, outside
    ):
        schedule = _schedule(environment, suite, user)
        client = (
            _outsider()
            if outside == "organization"
            else _other_workspace(user, environment)
        )
        detail = f"{_base(environment)}{schedule.id}/"
        assert client.get(_base(environment)).status_code == 404
        assert (
            client.post(
                _base(environment),
                {"named_suite_id": str(suite.id), "cadence": "daily", "hour_utc": 1},
                format="json",
            ).status_code
            == 404
        )
        assert client.get(detail).status_code == 404
        assert client.patch(detail, {"hour_utc": 2}, format="json").status_code == 404
        assert client.post(f"{detail}pause/").status_code == 404
        assert client.post(f"{detail}resume/").status_code == 404
        assert client.get(f"{detail}history/").status_code == 404
        assert client.delete(detail).status_code == 404
        schedule.refresh_from_db()
        assert (schedule.deleted, schedule.paused, schedule.hour_utc) == (
            False,
            False,
            6,
        )
        assert SuiteSchedule.no_workspace_objects.count() == 1


class TestTick:
    NOW = datetime(2026, 3, 4, 6, 3, tzinfo=UTC)
    SLOT = datetime(2026, 3, 4, 6, tzinfo=UTC)

    def test_a_retried_tick_launches_one_run_per_slot(
        self, user, workspace, environment, suite
    ):
        schedule = _schedule(environment, suite, user)
        launched = _job(user, workspace, SUITE)
        with mock.patch.object(
            services, "start_scheduled_run", return_value=launched
        ) as start:
            first = services.tick(now=self.NOW)
            second = services.tick(now=self.NOW)
            # Even a launch called directly for the same slot again starts nothing.
            again = services.launch_slot(schedule.id, self.SLOT)
        assert start.call_count == 1
        assert first["launched"] == 1
        assert second["launched"] == 0
        rows = SuiteScheduleRun.no_workspace_objects.filter(schedule=schedule)
        assert rows.count() == 1
        assert again is not None
        assert again.id == rows.get().id
        assert rows.get().run_id == launched.id

    def test_paused_schedule_is_not_launched(self, user, environment, suite):
        _schedule(environment, suite, user, paused=True)
        with mock.patch.object(services, "start_scheduled_run") as start:
            services.tick(now=self.NOW)
        start.assert_not_called()

    def test_the_run_goes_through_the_run_start_service_with_policy(
        self, user, workspace, environment, suite
    ):
        schedule = _schedule(environment, suite, user, trials=3)
        launched = _job(user, workspace, SUITE)
        with (
            mock.patch(
                "simulate.services.harness_usage.require_harness_call_usage"
            ) as usage,
            mock.patch(
                "simulate.services.hosted_harness.create_selected_harness_run",
                return_value=(launched, False),
            ) as create,
        ):
            services.launch_slot(schedule.id, self.SLOT)
        usage.assert_called_once()
        kwargs = create.call_args.kwargs
        assert kwargs["scenario_keys"] == ["one", "two"]
        assert kwargs["trials"] == 3
        assert kwargs["apply_policy"] is True
        assert kwargs["idempotency_key"].startswith(f"suite-schedule:{schedule.id}:")
        assert kwargs["picks"].environment_version_id == schedule.environment_version_id

    @pytest.mark.parametrize(
        "refusal",
        [
            HostedHarnessError(
                "run_limit_over_policy",
                "Run limit cannot exceed the workspace maximum of 5 credits.",
                status_code=422,
            ),
            EvaluationDenied("Out of credits", code="usage_limit_exceeded"),
        ],
    )
    def test_a_refused_run_is_skipped_once_with_its_reason(
        self, user, environment, suite, refusal
    ):
        schedule = _schedule(environment, suite, user)
        with mock.patch.object(
            services, "start_scheduled_run", side_effect=refusal
        ) as start:
            first = services.tick(now=self.NOW)
            services.tick(now=self.NOW + timedelta(minutes=5))
        assert start.call_count == 1
        assert first["skipped"] == 1
        entry = SuiteScheduleRun.no_workspace_objects.get(schedule=schedule)
        assert entry.status == "skipped"
        assert entry.skip_code == refusal.code
        assert str(refusal) in entry.skip_reason
        assert entry.run_id is None


class TestResults:
    def _entry(self, schedule, environment, slot, status, pass_rate=None):
        execution = _execution(environment, status)
        return SuiteScheduleRun.no_workspace_objects.create(
            schedule=schedule,
            slot_at=slot,
            test_execution_id=execution.id,
            status="running",
        ), pass_rate

    def test_regression_is_flagged_and_alerted_once(self, user, environment, suite):
        schedule = _schedule(environment, suite, user, regression_threshold_pts=10)
        SuiteScheduleRun.no_workspace_objects.create(
            schedule=schedule,
            slot_at=datetime(2026, 3, 3, 6, tzinfo=UTC),
            status="completed",
            pass_rate=90,
        )
        entry, _ = self._entry(
            schedule,
            environment,
            datetime(2026, 3, 4, 6, tzinfo=UTC),
            TestExecution.ExecutionStatus.COMPLETED,
        )
        with (
            mock.patch.object(services, "run_pass_rate", return_value=75),
            mock.patch("simulate.services.suite_schedule_alerts.email_helper") as email,
        ):
            assert services.sync_outstanding_runs() == 1
            services.sync_outstanding_runs()
        entry.refresh_from_db()
        assert (entry.status, entry.pass_rate, entry.previous_pass_rate) == (
            "completed",
            75,
            90,
        )
        assert entry.regression is True
        assert entry.alerted_at is not None
        email.assert_called_once()
        call = email.call_args.kwargs
        assert call["to_email_list"] == [user.email]
        assert call["template_name"] == "alert_user.html"
        assert "75%" in call["template_data"]["alert_message"]
        assert call["template_data"]["alert_url"].endswith(
            f"/dashboard/simulate/environments/{environment.id}"
        )
        assert call["template_data"]["alert_action"] == "Open environment"

    def test_regression_email_links_to_the_environment(self, user, environment, suite):
        from django.conf import settings
        from django.template.loader import render_to_string

        schedule = _schedule(environment, suite, user, regression_threshold_pts=10)
        SuiteScheduleRun.no_workspace_objects.create(
            schedule=schedule,
            slot_at=datetime(2026, 3, 3, 6, tzinfo=UTC),
            status="completed",
            pass_rate=90,
        )
        self._entry(
            schedule,
            environment,
            datetime(2026, 3, 4, 6, tzinfo=UTC),
            TestExecution.ExecutionStatus.COMPLETED,
        )
        with (
            mock.patch.object(services, "run_pass_rate", return_value=75),
            mock.patch("simulate.services.suite_schedule_alerts.email_helper") as email,
        ):
            assert services.sync_outstanding_runs() == 1
        email.assert_called_once()
        template_data = email.call_args.kwargs["template_data"]
        html_body = render_to_string(
            "alert_user.html", {"base_url": settings.APP_BASE_URL, **template_data}
        )
        assert (
            f'href="{settings.APP_BASE_URL}/dashboard/simulate/environments/'
            f'{environment.id}"' in html_body
        )
        assert "Open environment" in html_body
        assert "Open the environment to see the scheduled run" in html_body
        assert "Open monitor" not in html_body
        assert "adjust thresholds" not in html_body

    def test_a_drop_under_the_threshold_is_not_a_regression(
        self, user, environment, suite
    ):
        schedule = _schedule(environment, suite, user, regression_threshold_pts=10)
        SuiteScheduleRun.no_workspace_objects.create(
            schedule=schedule,
            slot_at=datetime(2026, 3, 3, 6, tzinfo=UTC),
            status="completed",
            pass_rate=90,
        )
        entry, _ = self._entry(
            schedule,
            environment,
            datetime(2026, 3, 4, 6, tzinfo=UTC),
            TestExecution.ExecutionStatus.COMPLETED,
        )
        with (
            mock.patch.object(services, "run_pass_rate", return_value=81),
            mock.patch("simulate.services.suite_schedule_alerts.email_helper") as email,
        ):
            services.sync_outstanding_runs()
        entry.refresh_from_db()
        assert entry.regression is False
        email.assert_not_called()

    def _emailed(self, entry):
        entry = SuiteScheduleRun.no_workspace_objects.get(id=entry.id)
        with mock.patch(
            "simulate.services.suite_schedule_alerts.email_helper"
        ) as email:
            alert_regression(entry)
        return email.call_args.kwargs["to_email_list"] if email.called else []

    def _regressed(self, environment, suite, creator):
        return SuiteScheduleRun.no_workspace_objects.create(
            schedule=_schedule(environment, suite, creator),
            slot_at=datetime(2026, 3, 4, 6, tzinfo=UTC),
            status="completed",
            pass_rate=75,
            previous_pass_rate=90,
            regression=True,
        )

    @pytest.mark.parametrize("change", ["removed", "deactivated"])
    def test_a_creator_is_alerted_while_a_member_of_the_workspace(
        self, change, user, environment, suite
    ):
        organization = environment.organization
        creator = User.objects.create_user(
            email=f"creator-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Suite Creator",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            user=creator,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )
        other = Workspace.objects.create(
            name="Second Workspace", organization=organization, created_by=user
        )
        seat, _ = (
            WorkspaceMembership.no_workspace_objects.create(
                user=creator,
                workspace=workspace,
                role=OrganizationRoles.WORKSPACE_MEMBER,
                level=Level.WORKSPACE_MEMBER,
                organization_membership=membership,
                is_active=True,
            )
            for workspace in (environment.workspace, other)
        )
        entry = self._regressed(environment, suite, creator)
        assert self._emailed(entry) == [creator.email]

        if change == "removed":
            seat.delete()
        else:
            seat.is_active = False
            seat.save(update_fields=["is_active"])

        assert self._emailed(entry) == []

    def test_an_owner_is_alerted_without_a_seat_and_without_a_workspace(
        self, user, environment, suite
    ):
        entry = self._regressed(environment, suite, user)
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=environment.workspace
        ).delete()
        assert self._emailed(entry) == [user.email]

        SuiteSchedule.no_workspace_objects.filter(id=entry.schedule_id).update(
            workspace=None
        )
        assert self._emailed(entry) == [user.email]

        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=environment.organization
        ).update(is_active=False)
        assert self._emailed(entry) == []

    def test_running_runs_stay_running_and_failed_ones_record_failed(
        self, user, environment, suite
    ):
        schedule = _schedule(environment, suite, user)
        running, _ = self._entry(
            schedule,
            environment,
            datetime(2026, 3, 3, 6, tzinfo=UTC),
            TestExecution.ExecutionStatus.RUNNING,
        )
        failed, _ = self._entry(
            schedule,
            environment,
            datetime(2026, 3, 4, 6, tzinfo=UTC),
            TestExecution.ExecutionStatus.FAILED,
        )
        services.sync_outstanding_runs()
        running.refresh_from_db()
        failed.refresh_from_db()
        assert running.status == "running"
        assert failed.status == "failed"
        assert failed.regression is False

    def test_is_regression_threshold_is_inclusive(self):
        assert services.is_regression(90, 80, 10) is True
        assert services.is_regression(90, 81, 10) is False
        assert services.is_regression(None, 10, 10) is False


def test_the_tick_is_scheduled_on_the_default_queue():
    from simulate.tasks.suite_schedules import tick_suite_schedules
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    [config] = [
        one for one in SIMULATE_SCHEDULES if one.schedule_id == "tick-suite-schedules"
    ]
    assert (config.activity_name, config.queue) == ("tick_suite_schedules", "default")
    default_activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS[tick_suite_schedules.name] in default_activities
