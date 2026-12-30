"""
TraceSession API Tests

Tests for /tracer/trace-session/ endpoints.
"""

import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.conf import settings as django_settings
from django.utils import timezone
from rest_framework import status

from tracer.models.observation_span import EvalLogger, EvalTargetType, ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession, TraceSessionOverlay
from tracer.services.attachments import session_deletion
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.views.trace_session import TraceSessionView

SESSION_ROLLUP_RESULT_COLUMNS = [
    "time_bucket",
    "avg_latency",
    "total_tokens",
    "avg_cost",
    "traffic_count",
    "prompt_tokens",
    "completion_tokens",
    "error_rate",
    "session_count",
    "avg_duration",
    "avg_traces_per_session",
    "total_cost_sum",
]

# The session graph view passes the request's organization and workspace; a
# direct dispatcher call that reads or schedules a snapshot passes both too.
GRAPH_ORGANIZATION_ID = str(uuid.uuid4())
GRAPH_WORKSPACE_ID = str(uuid.uuid4())

# Bound at import, before the suite's autouse stub replaces it.
deleted_survivor_ids = session_deletion.deleted_survivor_ids


def _create_session_with_span(project, name, created_at=None):
    """Helper to create a session with a trace and span so get_session_navigation can find it."""
    session = TraceSession.objects.create(project=project, name=name)
    if created_at:
        TraceSession.objects.filter(id=session.id).update(created_at=created_at)
        session.refresh_from_db()
    trace = Trace.objects.create(
        project=project,
        session=session,
        name=f"Trace for {name}",
        input={"prompt": "test"},
        output={"response": "test"},
    )
    ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="ChatCompletion",
        observation_type="llm",
        start_time=session.created_at or timezone.now(),
        end_time=(session.created_at or timezone.now()) + timedelta(seconds=1),
        input="test",
        output="test",
        total_tokens=10,
        prompt_tokens=5,
        completion_tokens=5,
        cost=0.0001,
        latency_ms=500,
        status="OK",
    )
    return session


def _create_other_workspace_session(organization, user):
    from accounts.models.workspace import Workspace
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {uuid.uuid4()}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_project = Project.objects.create(
        name=f"Other Workspace Observe {uuid.uuid4()}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    session = _create_session_with_span(other_project, "Other Workspace Session")
    EvalLogger.objects.create(
        trace_session=session,
        target_type=EvalTargetType.SESSION,
        output_bool=True,
        eval_explanation="other workspace session eval",
    )
    return other_project, session


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionRetrieveAPI:
    """Tests for GET /tracer/trace-session/{id}/ endpoint."""

    def test_retrieve_session_unauthenticated(self, api_client, trace_session):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(f"/tracer/trace-session/{trace_session.id}/")
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_retrieve_session_success(self, auth_client, trace_session):
        """Retrieve a trace session by ID."""
        response = auth_client.get(f"/tracer/trace-session/{trace_session.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "session_metadata" in data
        assert data["session_metadata"]["session_id"] == str(trace_session.id)
        assert data["session_metadata"]["session_name"] == trace_session.name

    @pytest.mark.parametrize(
        ("renamed", "name"), [(None, "wc-604d983dc769"), ("Refund talk", "Refund talk")]
    )
    def test_retrieve_names_a_collected_session_as_the_list_does(
        self, auth_client, observe_project, monkeypatch, renamed, name
    ):
        """The ID the customer's app sent, or what a person renamed it to, from
        the read that finds the session: nothing more is asked for it."""
        monkeypatch.setattr(
            "tracer.views.trace_session._resolve_ch_session_fields",
            lambda *args: {
                "project_id": observe_project.id,
                "display_name": renamed,
                "external_session_id": "wc-604d983dc769",
            },
        )
        response = auth_client.get(f"/tracer/trace-session/{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["session_metadata"]["session_name"] == name


    def test_retrieve_session_not_found(self, auth_client):
        """Retrieve non-existent session returns error."""
        fake_id = uuid.uuid4()
        response = auth_client.get(f"/tracer/trace-session/{fake_id}/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_retrieve_session_from_different_org(self, auth_client, organization):
        """
        Test retrieving session from different organization.

        The API now enforces organization-level access control on session
        retrieval and rejects sessions outside the request organization.
        """
        from accounts.models.organization import Organization
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        # Create another organization and session
        other_org = Organization.objects.create(name="Other Org")
        other_project = Project.objects.create(
            name="Other Project",
            organization=other_org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_session = TraceSession.objects.create(
            project=other_project,
            name="Other Session",
        )

        response = auth_client.get(f"/tracer/trace-session/{other_session.id}/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


    def test_retrieve_session_has_navigation_fields(self, auth_client, trace_session):
        """Session detail response includes previous/next session IDs in session_metadata."""
        response = auth_client.get(f"/tracer/trace-session/{trace_session.id}/")
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        metadata = data["session_metadata"]
        assert "previous_session_id" in metadata
        assert "next_session_id" in metadata

    def test_retrieve_session_navigation_single_session(
        self, auth_client, observe_project, trace_session
    ):
        """With only one session, both prev and next should be None."""
        TraceSession.objects.filter(project=observe_project).exclude(
            id=trace_session.id
        ).delete()

        response = auth_client.get(f"/tracer/trace-session/{trace_session.id}/")
        assert response.status_code == status.HTTP_200_OK
        metadata = get_result(response)["session_metadata"]
        assert metadata["previous_session_id"] is None
        assert metadata["next_session_id"] is None

    # The test env routes CH_ROUTE_SESSION_ANALYTICS to postgres and does
    # not seed ClickHouse, so the navigation tests below monkeypatch
    # _try_session_navigation_ch to simulate CH returning known
    # neighbours.


    def test_a_reader_with_neighbours_of_its_own_gets_the_words_alone(
        self, auth_client, trace_session
    ):
        """'none' neither looks for the neighbours nor says there are none."""
        with mock.patch("tracer.views.trace_session.get_session_navigation") as search:
            response = auth_client.post(
                f"/tracer/trace-session/{trace_session.id}/query/",
                {"page_number": 0, "page_size": 10, "navigation": "none"},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        search.assert_not_called()
        metadata = get_result(response)["session_metadata"]
        assert metadata["session_id"] == str(trace_session.id)
        assert "total_traces" in metadata
        assert "next_session_id" not in metadata
        assert "previous_session_id" not in metadata


    def test_a_session_of_another_organization_has_no_neighbours(
        self, auth_client, trace_session
    ):
        with mock.patch("tracer.views.trace_session.get_session_navigation") as search:
            response = auth_client.post(
                f"/tracer/trace-session/{uuid.uuid4()}/query/",
                {"navigation": "only"},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        search.assert_not_called()

    def test_retrieve_session_rejects_an_unknown_navigation(
        self, auth_client, trace_session
    ):
        response = auth_client.post(
            f"/tracer/trace-session/{trace_session.id}/query/",
            {"navigation": "all"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_retrieve_session_rejects_legacy_navigation_aliases(
        self, auth_client, trace_session
    ):
        response = auth_client.get(
            f"/tracer/trace-session/{trace_session.id}/",
            {
                "userId": "customer-1",
                "sortParams": "[]",
                "pageNumber": "1",
                "pageSize": "10",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionListAPI:
    """Tests for GET /tracer/trace-session/list_sessions/ endpoint."""

    def test_list_sessions_unauthenticated(self, api_client, observe_project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/trace-session/list_sessions/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_list_sessions_missing_project(self, auth_client):
        """List sessions supports org-scoped listing without project ID."""
        with mock.patch(
            "tracer.views.trace_session.TrajectDbQueryService"
        ) as analytics_cls:
            response = auth_client.get("/tracer/trace-session/list_sessions/")

        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["metadata"]["total_rows"] == 0
        analytics_cls.assert_not_called()

    def test_list_sessions_success(
        self, auth_client, observe_project, trace_session, session_trace
    ):
        """List sessions for a project."""
        from tracer.services.trajectdb.query_service import TrajectDbQueryService

        with (
            mock.patch(
                "tracer.views.trace_session.TrajectDbQueryService",
                wraps=TrajectDbQueryService,
            ) as v2_service,
            mock.patch(
                "tracer.services.trajectdb.query_service.TrajectDbQueryService"
            ) as legacy_service,
        ):
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_200_OK
        v2_service.assert_called_once_with()
        legacy_service.assert_not_called()
        data = get_result(response)
        assert "metadata" in data or "table" in data

    def test_list_sessions_with_pagination(self, auth_client, observe_project):
        """List sessions with pagination."""
        # Create multiple sessions
        for i in range(15):
            TraceSession.objects.create(
                project=observe_project,
                name=f"Session {i}",
            )

        response = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {
                "project_id": str(observe_project.id),
                "page_number": 0,
                "page_size": 10,
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "metadata" in data


    def test_list_sessions_empty(self, auth_client, observe_project):
        """List returns empty when no sessions exist."""
        # Delete existing sessions
        TraceSession.objects.filter(project=observe_project).delete()

        response = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_sessions_filter_bookmarked(self, auth_client, observe_project):
        """Filter sessions by bookmarked status."""
        # Create bookmarked session
        TraceSession.objects.create(
            project=observe_project,
            name="Bookmarked Session",
            bookmarked=True,
        )

        response = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {
                "project_id": str(observe_project.id),
                "bookmarked": "true",
            },
        )
        assert response.status_code == status.HTTP_200_OK


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionExportAPI:
    """Tests for GET /tracer/trace-session/get_trace_session_export_data/ endpoint."""

    def test_export_sessions_unauthenticated(self, api_client, observe_project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/trace-session/get_trace_session_export_data/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_export_sessions_missing_project(self, auth_client):
        """Export sessions fails without project ID."""
        response = auth_client.get(
            "/tracer/trace-session/get_trace_session_export_data/"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_export_sessions_unexpected_csv_defect_is_sanitized_500(
        self, auth_client, observe_project
    ):
        list_response = mock.Mock(
            status_code=status.HTTP_200_OK,
            data={"result": {"table": []}},
        )
        with (
            mock.patch.object(
                TraceSessionView,
                "list_sessions",
                return_value=list_response,
            ),
            mock.patch(
                "tracer.views.trace_session.bounded_page_csv_response",
                side_effect=RuntimeError("secret CSV implementation detail"),
            ),
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_trace_session_export_data/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data["type"] == "server_error"
        assert response.data["code"] == "server_error"
        assert "Sessions could not be exported" in response.data["message"]
        assert "secret" not in str(response.data)
        assert "implementation detail" not in str(response.data)

    def test_export_sessions_success(
        self, auth_client, observe_project, trace_session, session_trace
    ):
        """Export sessions for a project."""
        from tracer.services.trajectdb.query_service import TrajectDbQueryService

        with (
            mock.patch(
                "tracer.views.trace_session.TrajectDbQueryService",
                wraps=TrajectDbQueryService,
            ) as v2_service,
            mock.patch(
                "tracer.services.trajectdb.query_service.TrajectDbQueryService"
            ) as legacy_service,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_trace_session_export_data/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_200_OK
        v2_service.assert_called_once_with()
        legacy_service.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionGraphAPI:
    """Tests for POST /tracer/trace-session/get_session_graph_data/ endpoint."""


    @staticmethod
    def _post_session_catalog_metric(auth_client, project, metric_id):
        return auth_client.post(
            "/tracer/trace-session/get_session_graph_data/",
            {
                "project_id": str(project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": {
                    "id": metric_id,
                    "type": "SYSTEM_METRIC",
                    "property_id": f"system_attribute:sessions:{metric_id}",
                    "source": "sessions",
                },
                "filters": [],
            },
            format="json",
        )


    def test_session_graph_rejects_unsupported_type_without_any_ch_read(
        self,
        auth_client,
        observe_project,
    ):
        with mock.patch(
            "tracer.views.trace_session.TrajectDbQueryService"
        ) as v2_service:
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "session_count",
                        "type": "UNSUPPORTED",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        v2_service.assert_not_called()

    def test_session_graph_rejects_unknown_system_metric_without_any_ch_read(
        self,
        auth_client,
        observe_project,
    ):
        with mock.patch(
            "tracer.views.trace_session.TrajectDbQueryService"
        ) as v2_service:
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "not_a_session_metric",
                        "type": "SYSTEM_METRIC",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        v2_service.assert_not_called()

    def test_session_graph_rejects_foreign_eval_config_before_ch_read(
        self,
        auth_client,
        observe_project,
        project,
        eval_template,
    ):
        from tracer.models.custom_eval_config import CustomEvalConfig

        foreign_config = CustomEvalConfig.objects.create(
            name=f"Foreign session eval {uuid.uuid4()}",
            project=project,
            eval_template=eval_template,
        )
        with mock.patch(
            "tracer.views.trace_session.TrajectDbQueryService"
        ) as v2_service:
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": str(foreign_config.id),
                        "type": "EVAL",
                        "output_type": "SCORE",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        v2_service.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionWorkspaceScopeAPI:
    def test_create_rejects_same_org_other_workspace_project(
        self, auth_client, organization, user
    ):
        other_project, _session = _create_other_workspace_session(organization, user)

        response = auth_client.post(
            "/tracer/trace-session/",
            {
                "project": str(other_project.id),
                "name": "Forbidden Session",
                "bookmarked": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not TraceSession.all_objects.filter(
            project=other_project,
            name="Forbidden Session",
        ).exists()

    def test_patch_rejects_same_org_other_workspace_project(
        self, auth_client, trace_session, organization, user
    ):
        other_project, _session = _create_other_workspace_session(organization, user)

        response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"project": str(other_project.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        trace_session.refresh_from_db()
        assert trace_session.project_id != other_project.id

    def test_custom_actions_reject_same_org_other_workspace_project_or_session(
        self, auth_client, organization, user
    ):
        other_project, other_session = _create_other_workspace_session(
            organization,
            user,
        )

        detail = auth_client.get(f"/tracer/trace-session/{other_session.id}/")
        assert detail.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        )

        eval_logs = auth_client.get(
            f"/tracer/trace-session/{other_session.id}/eval_logs/"
        )
        assert eval_logs.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        )

        list_response = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {"project_id": str(other_project.id)},
        )
        assert list_response.status_code == status.HTTP_400_BAD_REQUEST

        export = auth_client.get(
            "/tracer/trace-session/get_trace_session_export_data/",
            {"project_id": str(other_project.id)},
        )
        assert export.status_code == status.HTTP_400_BAD_REQUEST

        filter_values = auth_client.get(
            "/tracer/trace-session/get_session_filter_values/",
            {"project_id": str(other_project.id), "column": "session_id"},
        )
        assert filter_values.status_code == status.HTTP_400_BAD_REQUEST

        graph = auth_client.post(
            "/tracer/trace-session/get_session_graph_data/",
            {
                "project_id": str(other_project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": {"id": "session_count", "type": "SYSTEM_METRIC"},
                "filters": [],
            },
            format="json",
        )
        assert graph.status_code == status.HTTP_400_BAD_REQUEST


    def test_identity_filter_deadline_exhaustion_is_a_typed_sanitized_503(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        request_deadline = mock.Mock()

        def remaining_ms(cap_ms=None, *, floor_ms=25):
            if cap_ms == django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS:
                raise ReadDeadlineExceeded("private request timing")
            return 8_000

        request_deadline.remaining_ms.side_effect = remaining_ms
        with (
            mock.patch(
                "tracer.views.trace_session.ReadDeadline.start",
                return_value=request_deadline,
            ),
            mock.patch(
                "tracer.views.trace_session.TrajectDbQueryService",
                return_value=analytics,
            ),
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "user_id"},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "read_budget_exceeded"
        assert "private request timing" not in str(response.data)
        analytics.execute.assert_not_called()


    def test_generic_delete_cascades_session_traces_spans_and_eval_logs(
        self, auth_client, observe_project
    ):
        session = _create_session_with_span(observe_project, "Delete Cascade Session")
        trace = Trace.objects.get(session=session)
        span = ObservationSpan.objects.get(trace=trace)
        session_eval_log = EvalLogger.objects.create(
            trace_session=session,
            target_type=EvalTargetType.SESSION,
            output_bool=True,
            eval_explanation="session eval",
        )
        trace_eval_log = EvalLogger.objects.create(
            trace=trace,
            observation_span=span,
            target_type=EvalTargetType.TRACE,
            output_bool=True,
            eval_explanation="trace eval",
        )

        response = auth_client.delete(f"/tracer/trace-session/{session.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert TraceSession.all_objects.get(id=session.id).deleted is True
        assert Trace.all_objects.get(id=trace.id).deleted is True
        assert ObservationSpan.all_objects.get(id=span.id).deleted is True
        assert EvalLogger.all_objects.get(id=session_eval_log.id).deleted is True
        assert EvalLogger.all_objects.get(id=trace_eval_log.id).deleted is True


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionOverlayWritePath:
    """Slice 2b — the bookmark/rename WRITE path mirrors the PG overlay.

    Drives the REAL update path (DRF ``PATCH`` → ``TraceSessionView.perform_update``
    → ``TraceSessionSerializer.save``) and asserts the PG ``TraceSessionOverlay``
    is upserted so slice 2a's overlay-backed reads stay fresh, the legacy
    ``TraceSession`` write is preserved, and the two PG writes share one
    transaction (DESIGN §5 / §5.1).
    """

    def test_patch_bookmark_upserts_overlay(self, auth_client, trace_session):
        """PATCH bookmarked=True → overlay row created with bookmarked=True.

        Also asserts the legacy ``TraceSession.bookmarked`` write is preserved
        (additive cutover) and the overlay carries project_id + the current name
        as display_name.
        """
        assert not TraceSessionOverlay.objects.filter(
            trace_session_id=trace_session.id
        ).exists()

        response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"bookmarked": True},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        # Legacy TraceSession write preserved (PG-fallback path still reads it).
        trace_session.refresh_from_db()
        assert trace_session.bookmarked is True

        # Overlay upserted, mirroring the post-save instance state.
        overlay = TraceSessionOverlay.objects.get(trace_session_id=trace_session.id)
        assert overlay.bookmarked is True
        assert overlay.project_id == trace_session.project_id
        # display_name mirrors current name (the fixture session's name).
        assert overlay.display_name == trace_session.name

    def test_patch_bookmark_writes_overlay_for_ch_only_session(
        self, auth_client, observe_project
    ):
        session_id = uuid.uuid4()
        assert not TraceSession.objects.filter(id=session_id).exists()

        with mock.patch(
            "tracer.views.trace_session._resolve_ch_session_fields",
            return_value={
                "project_id": observe_project.id,
                "bookmarked": False,
                "display_name": "collector-session",
                "first_seen": None,
            },
        ):
            response = auth_client.patch(
                f"/tracer/trace-session/{session_id}/",
                {"bookmarked": True},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert not TraceSession.objects.filter(id=session_id).exists()
        overlay = TraceSessionOverlay.objects.get(trace_session_id=session_id)
        assert overlay.project_id == observe_project.id
        assert overlay.bookmarked is True
        assert overlay.display_name == "collector-session"

    def test_patch_rename_sets_overlay_display_name(self, auth_client, trace_session):
        """PATCH name='renamed-via-2b' → overlay.display_name reflects the rename."""
        response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"name": "renamed-via-2b"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        # Legacy name write preserved.
        trace_session.refresh_from_db()
        assert trace_session.name == "renamed-via-2b"

        # Overlay carries the new label as the display_name override.
        overlay = TraceSessionOverlay.objects.get(trace_session_id=trace_session.id)
        assert overlay.display_name == "renamed-via-2b"

    def test_partial_patch_does_not_clobber_other_overlay_field(
        self, auth_client, trace_session
    ):
        """A later partial PATCH must keep the previously-set overlay field.

        Reading the overlay defaults from the POST-SAVE instance (not
        ``validated_data``) means a ``{"bookmarked": ...}``-only PATCH still
        carries the existing ``name`` into ``display_name`` (and vice-versa).
        """
        # 1) rename
        auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"name": "renamed-via-2b"},
            format="json",
        )
        # 2) bookmark-only PATCH (no name in the body)
        auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"bookmarked": True},
            format="json",
        )

        overlay = TraceSessionOverlay.objects.get(trace_session_id=trace_session.id)
        # bookmarked applied AND the earlier rename survived (not clobbered to None).
        assert overlay.bookmarked is True
        assert overlay.display_name == "renamed-via-2b"

    def test_overlay_write_composes_with_slice_2a_bookmark_read(
        self, auth_client, observe_project, trace_session
    ):
        """End-to-end: the 2b write makes slice 2a's bookmark filter include it.

        ``_build_bookmark_filter`` is pure PG (overlay → ids), so it is exercised
        for real. Before the write the new session must NOT be in the bookmarked
        id set; after the PATCH it MUST be.
        """
        sid = str(trace_session.id)
        proj_ids = [str(observe_project.id)]

        before = TraceSessionView._build_bookmark_filter(True, proj_ids)
        assert sid not in before["filter_config"]["filter_value"]

        response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"bookmarked": True},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        after = TraceSessionView._build_bookmark_filter(True, proj_ids)
        assert after["filter_config"]["filter_op"] == "in"
        assert sid in after["filter_config"]["filter_value"]


    @pytest.mark.parametrize("existing_overlay", [False, True])
    def test_overlay_upsert_failure_rolls_back_trace_session(
        self, trace_session, existing_overlay
    ):
        """Atomicity: a failing overlay upsert rolls back the TraceSession write.

        The overlay is PG (same DB as TraceSession), so ``perform_update`` wraps
        ``save()`` + the locked overlay ``get_or_create``/``save`` in ONE
        ``transaction.atomic()`` — both-or-neither. We drive ``perform_update``
        directly (the exact code under test) so the assertion targets the
        transactional guarantee, not DRF's exception-to-status mapping: a raw
        ``RuntimeError`` is not an ``APIException`` and would otherwise propagate
        through the test client unconverted. Force the overlay upsert to raise,
        then assert the legacy TraceSession row is UNCHANGED (the save did not
        stick), and the overlay was neither created nor changed.
        """
        from tracer.serializers.trace_session import TraceSessionSerializer

        original_name = trace_session.name
        original_bookmarked = trace_session.bookmarked
        assert original_name != "renamed-via-2b"
        overlay = None
        if existing_overlay:
            overlay = TraceSessionOverlay.objects.create(
                trace_session_id=trace_session.id,
                project_id=trace_session.project_id,
                display_name="previous rename",
                bookmarked=True,
            )

        view = TraceSessionView()
        serializer = TraceSessionSerializer(
            instance=trace_session,
            data={"name": "renamed-via-2b"},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors

        save_overlay = TraceSessionOverlay.save
        writes = []

        def fail_overlay_save(instance, *args, **kwargs):
            # Let get_or_create and the actual update persist first, then fail
            # inside the transaction. This targets the shared save edge rather
            # than a manager method the production path no longer calls.
            save_overlay(instance, *args, **kwargs)
            if "display_name" in (kwargs.get("update_fields") or ()):
                writes.append(instance.pk)
                assert (
                    TraceSession.objects.get(pk=trace_session.pk).name
                    == "renamed-via-2b"
                )
                assert (
                    TraceSessionOverlay._base_manager.get(pk=instance.pk).display_name
                    == "renamed-via-2b"
                )
                raise RuntimeError("overlay write boom")

        with mock.patch.object(
            TraceSessionOverlay, "save", autospec=True, side_effect=fail_overlay_save
        ):
            with pytest.raises(RuntimeError, match="overlay write boom"):
                view.perform_update(serializer)
        assert len(writes) == 1

        # The atomic() block rolled both writes back — re-read from the DB.
        fresh = TraceSession.objects.get(id=trace_session.id)
        assert fresh.name == original_name
        assert fresh.bookmarked == original_bookmarked
        if overlay is None:
            assert not TraceSessionOverlay._base_manager.filter(
                trace_session_id=trace_session.id
            ).exists()
        else:
            overlay.refresh_from_db()
            assert overlay.display_name == "previous rename"
            assert overlay.bookmarked is True
            assert overlay.deleted is False


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionCHOnlyDestroyPath:
    """CH-only sessions (no PG row) must be deletable via the same endpoint."""


    def test_delete_ch_only_session_not_found_returns_404(
        self, auth_client, observe_project
    ):
        session_id = uuid.uuid4()

        with mock.patch(
            "tracer.views.trace_session._resolve_ch_session_fields",
            return_value=None,
        ):
            response = auth_client.delete(
                f"/tracer/trace-session/{session_id}/",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_pg_session_still_works(self, auth_client, trace_session):
        response = auth_client.delete(
            f"/tracer/trace-session/{trace_session.id}/",
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT
        trace_session.refresh_from_db()
        assert trace_session.deleted is True


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionResponseContract:
    """Both PG and CH-only PATCH paths must return the same response shape."""

    EXPECTED_KEYS = {"id", "project", "bookmarked", "name", "created_at"}

    def test_pg_patch_response_shape(self, auth_client, trace_session):
        response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"bookmarked": True},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert self.EXPECTED_KEYS == set(data.keys())

    def test_ch_only_patch_response_shape(self, auth_client, observe_project):
        session_id = uuid.uuid4()

        with mock.patch(
            "tracer.views.trace_session._resolve_ch_session_fields",
            return_value={
                "project_id": observe_project.id,
                "bookmarked": False,
                "display_name": "ch-session",
                "first_seen": timezone.now(),
            },
        ):
            response = auth_client.patch(
                f"/tracer/trace-session/{session_id}/",
                {"bookmarked": True},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert self.EXPECTED_KEYS == set(data.keys())
        assert data["id"] == str(session_id)
        assert data["project"] == str(observe_project.id)
        assert data["bookmarked"] is True
        assert data["name"] == "ch-session"
        assert data["created_at"] is not None

    def test_pg_and_ch_created_at_use_same_format(
        self, auth_client, observe_project, trace_session
    ):
        """Both paths must serialize created_at to the same ISO format (Z suffix)."""
        first_seen = trace_session.created_at

        pg_response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"bookmarked": True},
            format="json",
        )
        pg_created_at = pg_response.json()["created_at"]

        ch_session_id = uuid.uuid4()
        with mock.patch(
            "tracer.views.trace_session._resolve_ch_session_fields",
            return_value={
                "project_id": observe_project.id,
                "bookmarked": False,
                "display_name": "ch-session",
                "first_seen": first_seen,
            },
        ):
            ch_response = auth_client.patch(
                f"/tracer/trace-session/{ch_session_id}/",
                {"bookmarked": True},
                format="json",
            )
        ch_created_at = ch_response.json()["created_at"]

        assert pg_created_at == ch_created_at


@pytest.mark.integration
@pytest.mark.api
class TestTraceSessionUserIdFilterValidation:
    """Unsupported user_id filter operators must be rejected, not silently matched."""

    def test_contains_op_rejected(self, auth_client, observe_project):
        import json

        filters = json.dumps(
            [
                {
                    "column_id": "user_id",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "contains",
                        "filter_value": "alice",
                    },
                }
            ]
        )
        response = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {"project_id": str(observe_project.id), "filters": filters},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_starts_with_op_rejected(self, auth_client, observe_project):
        import json

        filters = json.dumps(
            [
                {
                    "column_id": "user_id",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "starts_with",
                        "filter_value": "ali",
                    },
                }
            ]
        )
        response = auth_client.get(
            "/tracer/trace-session/list_sessions/",
            {"project_id": str(observe_project.id), "filters": filters},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_equals_op_accepted(self, auth_client, observe_project):
        import json

        filters = json.dumps(
            [
                {
                    "column_id": "user_id",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "alice",
                    },
                }
            ]
        )
        with mock.patch(
            "tracer.views.trace_session._resolve_end_user_ids_for_user_id",
            return_value=([], None),
        ):
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {"project_id": str(observe_project.id), "filters": filters},
            )
        assert response.status_code != status.HTTP_400_BAD_REQUEST


# ===========================================================================
# Benchmark: Session List Query Latency (requires running ClickHouse)
# ===========================================================================


