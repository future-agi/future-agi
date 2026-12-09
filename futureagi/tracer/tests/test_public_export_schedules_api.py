"""Public, API-key management of scheduled exports.

``GET /tracer/public/v1/projects/<project_id>/export-schedules/`` lists a
project's schedules and ``GET .../<schedule_id>/`` reads one with its recent
runs. ``POST .../<schedule_id>/pause/`` and ``.../resume/`` switch one off and
on, for a key whose user may manage schedules in the app. Creating a schedule,
which takes storage credentials, stays in the app.
"""

import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.audit_log import AuditLog
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.serializers.export_schedule import WAREHOUSE_FORMAT_ERROR
from tracer.tests.test_public_api_viewer_write import (
    _mint,
    _person,
    project,  # noqa: F401
    viewer,  # noqa: F401
)
from tracer.tests.test_public_exports_api import _sibling

BASE = "/tracer/public/v1/projects"
ACTION = "tracer.export_schedule_changed"
SECRETS = (
    "AKIAFAKEACCESSKEY0001",
    "fake-secret-access-key-value-0002",
    "arn:aws:iam::123456789012:role/fake-export-role",
    "https://fake-user:fake-pass@storage.example.test",
)

pytestmark = pytest.mark.django_db


def _make(project, user, **fields):  # noqa: F811
    values = {
        "project": project,
        "created_by": user,
        "row_type": "traces",
        "interval": "hourly",
        "destination": {
            "type": "s3",
            "bucket": "customer-bucket",
            "prefix": "observe/",
            "region": "us-east-1",
            "access_key_id": SECRETS[0],
            "secret_access_key": SECRETS[1],
            "role_arn": SECRETS[2],
            "endpoint_url": SECRETS[3],
        },
        "encrypted_credentials": SECRETS[1].encode(),
    }
    values.update(fields)
    return ExportSchedule.objects.create(**values)


@pytest.fixture
def schedule(user, project):  # noqa: F811
    return _make(project, user)


@pytest.fixture
def admin_key(user, organization, workspace):
    return _mint(user, organization, workspace)


@pytest.fixture
def read_key(user, organization, workspace):
    return _mint(user, organization, workspace, scope="observe:read")


@pytest.fixture
def member_key(organization, workspace, user):
    person = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)
    return _mint(person, organization, workspace)


@pytest.fixture
def viewer_key(viewer, organization, workspace):  # noqa: F811
    return _mint(viewer, organization, workspace)


def _list(client, project):  # noqa: F811
    return client.get(f"{BASE}/{project.id}/export-schedules/")


def _read(client, project, schedule):  # noqa: F811
    return client.get(f"{BASE}/{project.id}/export-schedules/{schedule.id}/")


def _act(client, project, schedule, verb):  # noqa: F811
    return client.post(
        f"{BASE}/{project.id}/export-schedules/{schedule.id}/{verb}/", format="json"
    )


def _assert_serves_own_schedule(client, project, user, verb):  # noqa: F811
    """Positive control: the same key gets 200 on a schedule of its own project,
    so a following 404 means refused, not a route that isn't there. The
    schedule is already in the verb's state, so the call writes no audit row."""
    own = _make(project, user, enabled=verb == "resume")
    response = _act(client, project, own, verb)
    assert response.status_code == status.HTTP_200_OK, response.content


def _audit_rows():
    return list(AuditLog.objects.filter(action=ACTION))


SCHEDULE_FIELDS = {
    "id",
    "row_type",
    "format",
    "compression",
    "cadence",
    "enabled",
    "destination",
    "last_run_at",
    "last_status",
    "next_run_at",
    "created_at",
}


class TestRead:
    def test_read_key_lists_with_exact_fields(
        self,
        read_key,
        project,  # noqa: F811
        schedule,
    ):
        response = _list(read_key.client, project)

        assert response.status_code == status.HTTP_200_OK, response.content
        (row,) = response.json()["results"]
        assert set(row) == SCHEDULE_FIELDS
        assert row["id"] == str(schedule.id)
        assert row["cadence"] == "hourly"
        assert row["enabled"] is True
        assert row["destination"] == {
            "provider": "s3",
            "bucket": "customer-bucket",
            "prefix": "observe/",
        }
        assert row["last_status"] is None
        expected = schedule.created_at + timedelta(hours=1)
        assert row["next_run_at"].startswith(expected.strftime("%Y-%m-%dT%H:%M"))

    def test_read_key_reads_one_with_runs(
        self,
        read_key,
        project,  # noqa: F811
        schedule,
        user,
    ):
        job = BulkExportJob.objects.create(
            project=project,
            created_by=user,
            schedule=schedule,
            row_type="traces",
            status="completed",
            row_count=7,
            started_at=timezone.now() - timedelta(minutes=2),
            finished_at=timezone.now() - timedelta(minutes=1),
        )

        response = _read(read_key.client, project, schedule)

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert set(body) == SCHEDULE_FIELDS | {"runs"}
        assert body["last_status"] == "completed"
        (run,) = body["runs"]
        assert set(run) == {
            "started_at",
            "finished_at",
            "status",
            "row_count",
            "error_class",
        }
        assert run["row_count"] == 7
        assert run["status"] == "completed"
        assert run["error_class"] is None
        assert str(job.id) not in response.content.decode()

    def test_runs_are_capped_at_twenty_newest_first(
        self,
        read_key,
        project,  # noqa: F811
        schedule,
        user,
    ):
        for count in range(25):
            BulkExportJob.objects.create(
                project=project,
                created_by=user,
                schedule=schedule,
                row_type="traces",
                status="completed",
                row_count=count,
            )

        runs = _read(read_key.client, project, schedule).json()["runs"]

        assert len(runs) == 20
        assert runs[0]["row_count"] == 24

    def test_no_credential_appears_in_any_response(
        self,
        admin_key,
        read_key,
        project,  # noqa: F811
        schedule,
        user,
    ):
        BulkExportJob.objects.create(
            project=project,
            created_by=user,
            schedule=schedule,
            row_type="traces",
            status="failed",
            error=f"denied for {SECRETS[0]} {SECRETS[1]}",
            destination=schedule.destination,
        )
        responses = [
            _list(read_key.client, project),
            _read(read_key.client, project, schedule),
            _act(admin_key.client, project, schedule, "pause"),
            _act(admin_key.client, project, schedule, "resume"),
        ]

        for response in responses:
            assert response.status_code == status.HTTP_200_OK, response.content
            for secret in SECRETS:
                assert secret not in response.content.decode()
            assert "credentials" not in response.content.decode()
            assert "access_key" not in response.content.decode()
            assert "role_arn" not in response.content.decode()

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            ("Export timed out. The window will be retried.", "timeout"),
            ("Export queue wait timed out. Please retry.", "timeout"),
            ("Export could not be queued. Please retry.", "queue_expired"),
            (f"boom {SECRETS[1]}", "failed"),
        ],
    )
    def test_run_error_class_is_a_fixed_enum_never_error_text(
        self,
        read_key,
        project,  # noqa: F811
        schedule,
        user,
        error,
        expected,
    ):
        BulkExportJob.objects.create(
            project=project,
            created_by=user,
            schedule=schedule,
            row_type="traces",
            status="failed",
            error=error,
        )

        response = _read(read_key.client, project, schedule)

        (run,) = response.json()["runs"]
        assert run["error_class"] == expected
        assert "error" not in run
        assert error not in response.content.decode()

    def test_other_projects_schedule_is_404(
        self,
        read_key,
        project,  # noqa: F811
        schedule,
        user,
        organization,
        workspace,
    ):
        other = _sibling(organization, workspace)
        foreign = _make(other, user)

        crossed = _read(read_key.client, project, foreign)
        missing = read_key.client.get(
            f"{BASE}/{project.id}/export-schedules/{uuid.uuid4()}/"
        )

        assert crossed.status_code == status.HTTP_404_NOT_FOUND
        assert crossed.content == missing.content
        results = _list(read_key.client, project).json()["results"]
        assert [row["id"] for row in results] == [str(schedule.id)]

    def test_unknown_project_is_404(self, read_key, project):  # noqa: F811
        own = _list(read_key.client, project)
        response = read_key.client.get(f"{BASE}/{uuid.uuid4()}/export-schedules/")

        assert own.status_code == status.HTTP_200_OK, own.content

        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestPauseResume:
    def test_admin_key_pauses_and_resumes_with_one_audit_row_each(
        self,
        admin_key,
        project,  # noqa: F811
        schedule,
    ):
        paused = _act(admin_key.client, project, schedule, "pause")

        assert paused.status_code == status.HTTP_200_OK, paused.content
        assert paused.json()["enabled"] is False
        assert paused.json()["next_run_at"] is None
        schedule.refresh_from_db()
        assert schedule.enabled is False
        (row,) = _audit_rows()
        assert row.target_id == schedule.id
        assert row.metadata["enabled"] is False
        assert row.metadata["change"] == "updated"

        resumed = _act(admin_key.client, project, schedule, "resume")

        assert resumed.status_code == status.HTTP_200_OK, resumed.content
        assert resumed.json()["enabled"] is True
        schedule.refresh_from_db()
        assert schedule.enabled is True
        assert len(_audit_rows()) == 2
        anchor = schedule.last_run_at or schedule.created_at
        assert resumed.json()["next_run_at"].startswith(
            (anchor + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        )

    def test_workspace_admin_key_may_pause(
        self,
        project,  # noqa: F811
        schedule,
        organization,
        workspace,
        user,
    ):
        person = _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_ADMIN)
        key = _mint(person, organization, workspace)

        response = _act(key.client, project, schedule, "pause")

        assert response.status_code == status.HTTP_200_OK, response.content

    @pytest.mark.parametrize("verb", ["pause", "resume"])
    def test_non_admin_member_key_is_403_and_changes_nothing(
        self,
        member_key,
        project,  # noqa: F811
        schedule,
        verb,
    ):
        if verb == "resume":
            ExportSchedule.objects.filter(pk=schedule.pk).update(enabled=False)

        response = _act(member_key.client, project, schedule, verb)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        schedule.refresh_from_db()
        assert schedule.enabled is (verb == "pause")
        assert _audit_rows() == []

    @pytest.mark.parametrize("verb", ["pause", "resume"])
    def test_viewer_key_is_403(
        self,
        viewer_key,
        project,  # noqa: F811
        schedule,
        verb,
    ):
        response = _act(viewer_key.client, project, schedule, verb)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        schedule.refresh_from_db()
        assert schedule.enabled is True

    @pytest.mark.parametrize("verb", ["pause", "resume"])
    def test_read_scoped_key_is_403(self, read_key, project, schedule, verb):  # noqa: F811
        response = _act(read_key.client, project, schedule, verb)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        schedule.refresh_from_db()
        assert schedule.enabled is True
        assert _audit_rows() == []

    @pytest.mark.parametrize("verb", ["pause", "resume"])
    def test_other_projects_schedule_is_404(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        organization,
        workspace,
        verb,
    ):
        _assert_serves_own_schedule(admin_key.client, project, user, verb)
        foreign = _make(_sibling(organization, workspace), user)

        response = _act(admin_key.client, project, foreign, verb)
        missing = admin_key.client.post(
            f"{BASE}/{project.id}/export-schedules/{uuid.uuid4()}/{verb}/",
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.content == missing.content
        foreign.refresh_from_db()
        assert foreign.enabled is True
        assert _audit_rows() == []

    def test_pausing_twice_is_idempotent(self, admin_key, project, schedule):  # noqa: F811
        first = _act(admin_key.client, project, schedule, "pause")
        second = _act(admin_key.client, project, schedule, "pause")

        assert first.status_code == second.status_code == status.HTTP_200_OK
        assert json.loads(first.content) == json.loads(second.content)
        assert len(_audit_rows()) == 1

    def test_resuming_a_running_schedule_is_unchanged(
        self,
        admin_key,
        project,  # noqa: F811
        schedule,
    ):
        response = _act(admin_key.client, project, schedule, "resume")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["enabled"] is True
        assert _audit_rows() == []

    def test_unknown_body_fields_are_rejected(self, admin_key, project, schedule):  # noqa: F811
        response = admin_key.client.post(
            f"{BASE}/{project.id}/export-schedules/{schedule.id}/pause/",
            {"enabled": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        schedule.refresh_from_db()
        assert schedule.enabled is True


# Stored settings the app's own change would refuse today, with its message.
BROKEN = {
    "unknown_field": (
        {"fields": ["no_such_column"]},
        "Unknown export field: no_such_column",
    ),
    "worker_owned_filter": (
        {"filters": {"page_size": 10}},
        "Invalid export filter options.",
    ),
    "warehouse_csv": (
        {
            "destination": {
                "type": "bigquery",
                "project_id": "example-project",
                "dataset": "observe",
                "table": "traces",
            },
            "format": "csv",
        },
        WAREHOUSE_FORMAT_ERROR,
    ),
}


class TestResumeValidation:
    @pytest.mark.parametrize("case", sorted(BROKEN))
    def test_resuming_a_schedule_the_app_would_refuse_is_400_and_stays_paused(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        case,
    ):
        stored, message = BROKEN[case]
        broken = _make(project, user, enabled=False, **stored)

        response = _act(admin_key.client, project, broken, "resume")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert message in response.content.decode()
        broken.refresh_from_db()
        assert broken.enabled is False
        assert _audit_rows() == []

    def test_resuming_a_running_broken_schedule_is_400_and_leaves_it_running(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        stored, message = BROKEN["unknown_field"]
        broken = _make(project, user, **stored)

        response = _act(admin_key.client, project, broken, "resume")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert message in response.content.decode()
        broken.refresh_from_db()
        assert broken.enabled is True
        assert _audit_rows() == []

    @pytest.mark.parametrize("case", sorted(BROKEN))
    def test_a_broken_schedule_can_still_be_paused(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        case,
    ):
        stored, _ = BROKEN[case]
        broken = _make(project, user, **stored)

        response = _act(admin_key.client, project, broken, "pause")

        assert response.status_code == status.HTTP_200_OK, response.content
        broken.refresh_from_db()
        assert broken.enabled is False
        assert len(_audit_rows()) == 1


class TestScoping:
    @pytest.mark.parametrize("verb", ["pause", "resume"])
    def test_member_key_on_another_projects_schedule_is_404_not_403(
        self,
        member_key,
        project,  # noqa: F811
        user,
        organization,
        workspace,
        verb,
    ):
        enabled = verb == "pause"
        own = _make(project, user, enabled=enabled)
        refused = _act(member_key.client, project, own, verb)
        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
        foreign = _make(_sibling(organization, workspace), user, enabled=enabled)

        response = _act(member_key.client, project, foreign, verb)
        missing = member_key.client.post(
            f"{BASE}/{project.id}/export-schedules/{uuid.uuid4()}/{verb}/",
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert response.content == missing.content
        foreign.refresh_from_db()
        assert foreign.enabled is enabled
        assert _audit_rows() == []

    @pytest.mark.parametrize("verb", ["pause", "resume"])
    def test_admin_of_a_second_workspace_is_404_on_this_projects_schedule(
        self,
        project,  # noqa: F811
        schedule,
        organization,
        user,
        verb,
    ):
        second = Workspace.no_workspace_objects.create(
            name=f"Second {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        person = _person(organization, second, Level.MEMBER, Level.WORKSPACE_ADMIN)
        key = _mint(person, organization, second, workspace_id=str(second.id))
        _assert_serves_own_schedule(
            key.client, _sibling(organization, second), user, verb
        )
        enabled = verb == "pause"
        ExportSchedule.objects.filter(pk=schedule.pk).update(enabled=enabled)

        response = _act(key.client, project, schedule, verb)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        schedule.refresh_from_db()
        assert schedule.enabled is enabled
        assert _audit_rows() == []


class TestThrottle:
    def test_switches_have_their_own_rate_limit(
        self,
        admin_key,
        project,  # noqa: F811
        schedule,
        settings,
    ):
        settings.TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_KEY_THROTTLE_RATE = "1/min"

        first = _act(admin_key.client, project, schedule, "pause")
        second = _act(admin_key.client, project, schedule, "resume")

        assert first.status_code == status.HTTP_200_OK, first.content
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        schedule.refresh_from_db()
        assert schedule.enabled is False

    def test_switches_do_not_spend_the_read_budget(
        self,
        admin_key,
        project,  # noqa: F811
        schedule,
        settings,
    ):
        settings.TRACER_PUBLIC_QUERY_KEY_THROTTLE_RATE = "1/min"
        settings.TRACER_PUBLIC_QUERY_ORG_THROTTLE_RATE = "1/min"

        first = _act(admin_key.client, project, schedule, "pause")
        second = _act(admin_key.client, project, schedule, "resume")

        assert (first.status_code, second.status_code) == (200, 200)

    def test_reads_do_not_spend_the_switch_budget(
        self,
        admin_key,
        project,  # noqa: F811
        schedule,
        settings,
    ):
        settings.TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_KEY_THROTTLE_RATE = "1/min"
        settings.TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_ORG_THROTTLE_RATE = "1/min"

        listed = _list(admin_key.client, project)
        read = _read(admin_key.client, project, schedule)
        paused = _act(admin_key.client, project, schedule, "pause")

        statuses = (listed.status_code, read.status_code, paused.status_code)
        assert statuses == (200, 200, 200)

    def test_default_switch_rates_and_reads_keep_the_query_budget(self):
        from tracer.views import public_export_schedules, public_query

        for view in (
            public_export_schedules.PublicExportSchedulePauseView,
            public_export_schedules.PublicExportScheduleResumeView,
        ):
            (throttle,) = view.throttle_classes
            assert throttle.scope_name not in (
                public_query.THROTTLE_SCOPE,
                public_query.DELETE_THROTTLE_SCOPE,
                public_query.EXPORT_THROTTLE_SCOPE,
            )
            assert throttle.org_rate == (
                "TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_ORG_THROTTLE_RATE",
                "60/min",
            )
            assert throttle.key_rate == (
                "TRACER_PUBLIC_EXPORT_SCHEDULE_WRITE_KEY_THROTTLE_RATE",
                "30/min",
            )
        for view in (
            public_export_schedules.PublicExportScheduleListView,
            public_export_schedules.PublicExportScheduleDetailView,
        ):
            assert view.throttle_classes == [public_query.PublicQueryThrottle]
