"""
Error Analysis API Tests

Tests for trace error analysis endpoints.
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.db import connections
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.utils.api_errors import ApiErrorCode
from tracer.models.project import Project
from tracer.models.trace import Trace, TraceErrorAnalysisStatus
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    FeedIssueStatus,
    Priority,
    TraceErrorAnalysis,
    TraceErrorGroup,
)
from tracer.models.trace_error_analysis_task import (
    TraceErrorAnalysisTask,
    TraceErrorTaskStatus,
)
from tracer.queries.error_analysis import TraceErrorAnalysisDB

AUTH_REQUIRED_STATUS_CODES = (
    status.HTTP_401_UNAUTHORIZED,
    status.HTTP_403_FORBIDDEN,
)


@pytest.fixture(autouse=True)
def _error_feed_entitled(monkeypatch):
    """error_feed is EE-gated: without a valid license the mixin raises
    FeatureUnavailable (402) before the view body runs. These tests cover
    the API behavior, not the license gate, so stub the gate open.
    """
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


def make_feed_group(project, cluster_id, *, priority=Priority.MEDIUM):
    now = timezone.now()
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        error_type=f"{cluster_id}-error",
        source=ClusterSource.SCANNER,
        issue_group="Tool Failures",
        issue_category="Language-only",
        fix_layer="Tools",
        title=f"{cluster_id} test issue",
        status=FeedIssueStatus.ESCALATING,
        priority=priority,
        first_seen=now,
        last_seen=now,
        error_count=1,
        unique_traces=1,
    )


@pytest.mark.integration
@pytest.mark.api
class TestTraceErrorAnalysisAPI:
    """Tests for GET /tracer/trace-error-analysis/{trace_id}/ endpoint."""

    def test_get_error_analysis_unauthenticated(self, api_client, trace):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(f"/tracer/trace-error-analysis/{trace.id}/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_error_analysis_success(self, auth_client, trace):
        """Get error analysis for a trace."""
        response = auth_client.get(f"/tracer/trace-error-analysis/{trace.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # Should return analysis data or empty if not analyzed
        assert isinstance(data, dict)

    def test_get_error_analysis_not_found(self, auth_client):
        """Get error analysis for non-existent trace."""
        fake_id = uuid.uuid4()
        response = auth_client.get(f"/tracer/trace-error-analysis/{fake_id}/")
        assert response.status_code in [
            status.HTTP_200_OK,  # May return empty analysis
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]


@pytest.mark.integration
@pytest.mark.api
class TestErrorClusterFeedAPI:
    """Tests for GET /tracer/feed/issues/ endpoint."""

    url = "/tracer/feed/issues/"

    def test_get_cluster_feed_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            self.url,
            {"project_id": str(project.id)},
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_cluster_feed_missing_project(self, auth_client):
        """Get cluster feed without project ID returns empty or default."""
        response = auth_client.get(self.url)
        # Org-scoped feed requires the user to have accessible projects.
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_get_cluster_feed_success(self, auth_client, project):
        """Get error cluster feed for a project."""
        response = auth_client.get(
            self.url,
            {"project_id": str(project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "data" in data and "total" in data

    def test_get_cluster_feed_with_pagination(self, auth_client, project):
        """Get cluster feed with pagination."""
        response = auth_client.get(
            self.url,
            {
                "project_id": str(project.id),
                "offset": 0,
                "limit": 10,
            },
        )
        assert response.status_code == status.HTTP_200_OK

    def test_get_cluster_feed_filters_by_severity(self, auth_client, project):
        """Severity filter should map frontend severity to backend priority."""
        make_feed_group(project, "TEST-HIGH", priority=Priority.HIGH)
        make_feed_group(project, "TEST-LOW", priority=Priority.LOW)

        response = auth_client.get(
            self.url,
            {"project_id": str(project.id), "severity": "high"},
        )

        assert response.status_code == status.HTTP_200_OK
        rows = get_result(response)["data"]
        assert {row["cluster_id"] for row in rows} == {"TEST-HIGH"}

    def test_get_cluster_feed_sorts_by_severity(self, auth_client, project):
        """Severity sort should not silently fall back to last_seen."""
        make_feed_group(project, "TEST-LOW", priority=Priority.LOW)
        make_feed_group(project, "TEST-HIGH", priority=Priority.HIGH)
        make_feed_group(project, "TEST-CRITICAL", priority=Priority.URGENT)

        response = auth_client.get(
            self.url,
            {
                "project_id": str(project.id),
                "sort_by": "severity",
                "sort_dir": "desc",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        rows = get_result(response)["data"]
        assert [row["cluster_id"] for row in rows[:3]] == [
            "TEST-CRITICAL",
            "TEST-HIGH",
            "TEST-LOW",
        ]


@pytest.mark.integration
@pytest.mark.api
class TestErrorClusterDetailAPI:
    """Tests for GET /tracer/feed/issues/{cluster_id}/ endpoint."""

    def test_get_cluster_detail_unauthenticated(self, api_client):
        """Unauthenticated requests should be rejected."""
        fake_cluster_id = "cluster_123"
        response = api_client.get(f"/tracer/feed/issues/{fake_cluster_id}/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_cluster_detail_not_found(self, auth_client):
        """Get cluster detail for non-existent cluster."""
        fake_cluster_id = "nonexistent_cluster"
        response = auth_client.get(f"/tracer/feed/issues/{fake_cluster_id}/")
        assert response.status_code in [
            status.HTTP_200_OK,  # May return empty
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_404_NOT_FOUND,
        ]

    def test_detail_tabs_do_not_expose_other_workspace_clusters(
        self, auth_client, user, project
    ):
        """Tab endpoints must use the same workspace scope as list/detail."""
        other_org = Organization.objects.create(name="Other Feed Org")
        other_workspace = Workspace.objects.create(
            name="Other Feed Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_project = Project.objects.create(
            name="Other Feed Project",
            organization=other_org,
            workspace=other_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_cluster = make_feed_group(other_project, "OTHER-FEED")
        other_trace = Trace.objects.create(
            project=other_project,
            name="Other Trace",
            input={"prompt": "hidden"},
            output={"response": "hidden"},
        )
        ErrorClusterTraces.objects.create(
            cluster=other_cluster,
            trace=other_trace,
        )

        paths = [
            f"/tracer/feed/issues/{other_cluster.cluster_id}/overview/",
            f"/tracer/feed/issues/{other_cluster.cluster_id}/traces/",
            f"/tracer/feed/issues/{other_cluster.cluster_id}/trends/",
            f"/tracer/feed/issues/{other_cluster.cluster_id}/sidebar/",
            (
                f"/tracer/feed/issues/{other_cluster.cluster_id}/root-cause/"
                f"?trace_id={other_trace.id}"
            ),
        ]

        for path in paths:
            response = auth_client.get(path)
            assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_patch_cluster_updates_and_clears_assignee(
        self, auth_client, project, user
    ):
        """PATCH should persist status/severity and treat assignee=null as clear."""
        cluster = make_feed_group(project, "PATCH-FEED", priority=Priority.MEDIUM)

        response = auth_client.patch(
            f"/tracer/feed/issues/{cluster.cluster_id}/",
            {
                "status": FeedIssueStatus.ACKNOWLEDGED,
                "severity": "low",
                "assignee": user.email,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["row"]["status"] == FeedIssueStatus.ACKNOWLEDGED
        assert result["row"]["severity"] == "low"
        assert user.email in result["row"]["assignees"]
        cluster.refresh_from_db()
        assert cluster.status == FeedIssueStatus.ACKNOWLEDGED
        assert cluster.priority == Priority.LOW
        assert cluster.assignee_id == user.id

        response = auth_client.patch(
            f"/tracer/feed/issues/{cluster.cluster_id}/",
            {"assignee": None},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        cluster.refresh_from_db()
        assert cluster.assignee_id is None

    @pytest.mark.parametrize("user_exists", [True, False], ids=["foreign", "unknown"])
    def test_patch_cluster_rejects_other_org_assignee(
        self, auth_client, project, mocker, user_exists
    ):
        """Foreign and unknown assignees get the same validation error."""
        logger = mocker.patch("tracer.views.feed.detail_view.logger")
        feed_logger = mocker.patch("tracer.utils.feed.logger")
        cluster = make_feed_group(project, "PATCH-FOREIGN", priority=Priority.MEDIUM)
        email = f"other-assignee-{uuid.uuid4()}@example.com"
        if user_exists:
            other_org = Organization.objects.create(name="Other Assignee Org")
            other_user = User.objects.create_user(
                email=email,
                password="test",
                name="Other Assignee",
                organization=other_org,
                organization_role="Member",
            )
            OrganizationMembership.no_workspace_objects.create(
                user=other_user,
                organization=other_org,
                role="Member",
                level=Level.MEMBER,
                is_active=True,
            )

        response = auth_client.patch(
            f"/tracer/feed/issues/{cluster.cluster_id}/",
            {"assignee": email},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = "Assignee is not an active member of this organization"
        assert get_result(response) == message
        assert response.json()["code"] == ApiErrorCode.INVALID.value
        logger.exception.assert_not_called()
        logger.error.assert_not_called()
        feed_logger.info.assert_not_called()
        cluster.refresh_from_db()
        assert cluster.assignee_id is None

    def test_patch_cluster_rejects_removed_member_assignee(
        self, auth_client, project, mocker
    ):
        """A removed member keeps the legacy org FK but must not be assignable."""
        feed_logger = mocker.patch("tracer.utils.feed.logger")
        cluster = make_feed_group(project, "PATCH-REMOVED", priority=Priority.MEDIUM)
        org = project.organization
        members = {}
        for label in ("active", "removed"):
            member = User.objects.create_user(
                email=f"{label}-assignee-{uuid.uuid4()}@example.com",
                password="test",
                name=f"{label.title()} Assignee",
                organization=org,
                organization_role="Member",
            )
            membership = OrganizationMembership.no_workspace_objects.create(
                user=member,
                organization=org,
                role="Member",
                level=Level.MEMBER,
                is_active=True,
            )
            members[label] = (member, membership)
        active, _ = members["active"]
        removed, removed_membership = members["removed"]
        url = f"/tracer/feed/issues/{cluster.cluster_id}/"

        response = auth_client.patch(url, {"assignee": active.email}, format="json")
        assert response.status_code == status.HTTP_200_OK
        cluster.refresh_from_db()
        assert cluster.assignee_id == active.id
        # The update log is written, but never names the assignee or the email.
        feed_logger.info.assert_called_once()
        for logged in feed_logger.mock_calls:
            assert "assignee" not in repr(logged)
            assert active.email not in repr(logged)

        # Member removal only deactivates the membership row (rbac_views).
        removed_membership.is_active = False
        removed_membership.save(update_fields=["is_active"])
        removed.refresh_from_db()
        assert removed.is_active and removed.organization_id == org.id

        response = auth_client.patch(url, {"assignee": removed.email}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = "Assignee is not an active member of this organization"
        assert get_result(response) == message
        assert response.json()["code"] == ApiErrorCode.INVALID.value
        feed_logger.info.assert_called_once()
        cluster.refresh_from_db()
        assert cluster.assignee_id == active.id

    def test_patch_cluster_keeps_unexpected_value_error_private(
        self, auth_client, project, mocker
    ):
        cluster = make_feed_group(project, "PATCH-FAILURE")
        mocker.patch(
            "tracer.queries.feed.update_cluster", side_effect=ValueError("internal")
        )
        logger = mocker.patch("tracer.views.feed.detail_view.logger")

        response = auth_client.patch(
            f"/tracer/feed/issues/{cluster.cluster_id}/",
            {"assignee": None},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert get_result(response) == "Failed to update feed issue"
        logger.exception.assert_called_once_with(
            "feed_update_failed", cluster_id=cluster.cluster_id
        )

    def test_deep_analysis_cached_dispatch_does_not_start_task(
        self, auth_client, project, mocker
    ):
        """Cached analysis POST should return done without queueing a new task."""
        cluster = make_feed_group(project, "DEEP-CACHED", priority=Priority.HIGH)
        trace = Trace.objects.create(project=project, name="Cached analysis trace")
        ErrorClusterTraces.objects.create(cluster=cluster, trace=trace)
        TraceErrorAnalysis.objects.create(trace=trace, project=project)
        trace.error_analysis_status = TraceErrorAnalysisStatus.COMPLETED
        trace.save(update_fields=["error_analysis_status"])
        delay = mocker.patch("tracer.tasks.run_deep_analysis_on_demand.delay")

        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/deep-analysis/",
            {"trace_id": str(trace.id), "force": False},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["status"] == "done"
        assert result["trace_id"] == str(trace.id)
        delay.assert_not_called()

    def test_create_linear_issue_without_connection_does_not_mutate_cluster(
        self, auth_client, project
    ):
        """Without Linear integration, create-linear-issue must fail closed."""
        cluster = make_feed_group(project, "LINEAR-NONE", priority=Priority.MEDIUM)

        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-local-test"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        cluster.refresh_from_db()
        assert not cluster.external_issue_url
        assert not cluster.external_issue_id


@pytest.mark.integration
@pytest.mark.api
class TestTraceErrorTaskAPI:
    """Tests for /tracer/trace-error-task/{project_id}/ endpoint."""

    def test_get_error_task_unauthenticated(self, api_client, project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(f"/tracer/trace-error-task/{project.id}/")
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_get_error_task_success(self, auth_client, project):
        """Get error task status for a project."""
        response = auth_client.get(f"/tracer/trace-error-task/{project.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        # Should return task status info
        assert isinstance(data, dict)

    def test_get_error_task_reactivates_soft_deleted_task(self, auth_client, project):
        """Soft-deleted one-to-one task rows should not make GET return 500."""
        task = TraceErrorAnalysisTask.objects.create(
            project=project,
            sampling_rate=0.42,
            status=TraceErrorTaskStatus.PAUSED,
        )
        task.delete()

        response = auth_client.get(f"/tracer/trace-error-task/{project.id}/")

        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["project_id"] == str(project.id)
        assert result["sampling_rate"] == 0.01
        assert result["status"] == TraceErrorTaskStatus.WAITING
        task.refresh_from_db()
        assert task.deleted is False
        assert task.deleted_at is None

    def test_create_error_task_unauthenticated(self, api_client, project):
        """Unauthenticated POST requests should be rejected."""
        response = api_client.post(
            f"/tracer/trace-error-task/{project.id}/",
            {"sampling_rate": 0.5},
            format="json",
        )
        assert response.status_code in AUTH_REQUIRED_STATUS_CODES

    def test_create_error_task_success(self, auth_client, project):
        """Create or update error task for a project."""
        response = auth_client.post(
            f"/tracer/trace-error-task/{project.id}/",
            {"sampling_rate": 0.5},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_create_error_task_invalid_sampling_rate(self, auth_client, project):
        """Create error task with invalid sampling rate fails."""
        # Sampling rate > 1
        response = auth_client.post(
            f"/tracer/trace-error-task/{project.id}/",
            {"sampling_rate": 1.5},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_error_task_not_found(self, auth_client):
        """Get error task for non-existent project."""
        fake_id = uuid.uuid4()
        response = auth_client.get(f"/tracer/trace-error-task/{fake_id}/")
        assert response.status_code in [
            status.HTTP_200_OK,  # May return default
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]


def _lose_first_lookup(monkeypatch):
    """Make the pre-read miss once, as when another request inserts right after."""
    real = TraceErrorAnalysisDB._task_row_for_project
    calls = []

    def lookup(project):
        calls.append(project.id)
        return None if len(calls) == 1 else real(project)

    monkeypatch.setattr(
        TraceErrorAnalysisDB, "_task_row_for_project", staticmethod(lookup)
    )
    return calls


@pytest.mark.integration
class TestTraceErrorTaskCreateRace:
    """A lost insert race returns the row the winner made, never None."""

    def test_lost_race_returns_existing_task(self, monkeypatch, project):
        existing = TraceErrorAnalysisTask.objects.create(
            project=project,
            sampling_rate=0.3,
            status=TraceErrorTaskStatus.PAUSED,
        )
        calls = _lose_first_lookup(monkeypatch)

        task, created = TraceErrorAnalysisDB().get_or_create_task_for_project(project)

        assert len(calls) == 2
        assert task is not None and task.id == existing.id
        assert created is False
        assert task.sampling_rate == 0.3
        assert TraceErrorAnalysisTask.all_objects.filter(project=project).count() == 1

    def test_lost_race_to_soft_deleted_row_restores_it(self, monkeypatch, project):
        existing = TraceErrorAnalysisTask.objects.create(
            project=project,
            sampling_rate=0.3,
            status=TraceErrorTaskStatus.PAUSED,
        )
        existing.delete()
        _lose_first_lookup(monkeypatch)

        task, created = TraceErrorAnalysisDB().get_or_create_task_for_project(project)

        assert task is not None and task.id == existing.id
        assert created is True
        task.refresh_from_db()
        assert task.deleted is False
        assert task.sampling_rate == 0.01
        assert task.status == TraceErrorTaskStatus.WAITING

    @pytest.mark.api
    def test_get_and_post_return_200_when_lookup_loses_race(
        self, monkeypatch, auth_client, project
    ):
        TraceErrorAnalysisTask.objects.create(
            project=project,
            sampling_rate=0.3,
            status=TraceErrorTaskStatus.WAITING,
        )
        _lose_first_lookup(monkeypatch)
        response = auth_client.get(f"/tracer/trace-error-task/{project.id}/")
        assert response.status_code == status.HTTP_200_OK
        result = get_result(response)
        assert result["sampling_rate"] == 0.3
        assert result["created"] is False

        _lose_first_lookup(monkeypatch)
        response = auth_client.post(
            f"/tracer/trace-error-task/{project.id}/",
            {"sampling_rate": 0.5},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        saved = TraceErrorAnalysisTask.all_objects.get(project=project)
        assert saved.sampling_rate == 0.5


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_concurrent_get_or_create_makes_one_task(project):
    """Concurrent first calls for a project all get the same single row."""
    workers = 8
    barrier = Barrier(workers)

    def call():
        try:
            barrier.wait(timeout=10)
            task, _created = TraceErrorAnalysisDB().get_or_create_task_for_project(
                project
            )
            return task.id if task is not None else None
        finally:
            connections["default"].close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        ids = [
            f.result(timeout=30) for f in [pool.submit(call) for _ in range(workers)]
        ]

    assert None not in ids
    assert len(set(ids)) == 1
    assert TraceErrorAnalysisTask.all_objects.filter(project=project).count() == 1
