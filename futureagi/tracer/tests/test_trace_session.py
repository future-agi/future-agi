"""
TraceSession API Tests

Tests for /tracer/trace-session/ endpoints.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from clickhouse_driver.errors import NetworkError, ServerException
from django.conf import settings as django_settings
from django.test import override_settings
from django.utils import timezone
from rest_framework import status

from tracer.models.observation_span import EvalLogger, EvalTargetType, ObservationSpan
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession, TraceSessionOverlay
from tracer.services.attachments import session_deletion
from tracer.services.clickhouse.bounded_graph_reads import (
    BoundedGraphReadError,
    GraphCandidateSample,
)
from tracer.services.clickhouse.filter_value_reads import FilterValueRead
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.session_graph import fetch_session_graph_ch
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.views.trace_session import SESSION_LIST_QUERY_TIMEOUT_MS, TraceSessionView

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


@pytest.fixture
def session_detail_aliases(observe_project):
    from tracer.tests._ch_seed import _get_ch_client
    from tracer.tests.test_session_trace_ids_prefilter import _remap, _span

    project = str(observe_project.id)
    other_project = str(uuid.uuid4())
    members = [
        str(TraceSession.objects.create(project=observe_project, name=name).id)
        for name in ("old-a", "old-b", "new", "plain")
    ]
    a, b, new, plain = members
    traces = [str(uuid.uuid4()) for _ in members]
    now = timezone.now()
    with _get_ch_client() as client:
        try:
            _remap(client, a, new)
            _remap(client, b, new)
            for sid, tid in zip(members, traces, strict=True):
                _span(client, project, sid, tid, start_time=now, total_tokens=10)
            _span(client, other_project, new, str(uuid.uuid4()), start_time=now)
            yield {a: traces[:3], b: traces[:3], new: traces[:3], plain: traces[3:]}
        finally:
            client.command(
                "ALTER TABLE spans DELETE WHERE project_id IN %(ids)s "
                "SETTINGS mutations_sync=2",
                parameters={"ids": (project, other_project)},
            )
            client.command(
                "ALTER TABLE trace_session_id_remap DELETE WHERE old_id IN %(ids)s "
                "SETTINGS mutations_sync=2",
                parameters={"ids": (a, b)},
            )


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

    def test_query_reads_session_aliases_once(
        self, auth_client, session_detail_aliases, monkeypatch
    ):
        from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

        analytics = mock.Mock(wraps=V2AnalyticsQueryService())
        monkeypatch.setattr(
            "tracer.views.trace_session.V2AnalyticsQueryService", lambda: analytics
        )
        for sid, traces in session_detail_aliases.items():
            ordered = sorted(traces)
            for offset in range(0, len(ordered), 2):
                analytics.reset_mock()
                response = auth_client.post(
                    f"/tracer/trace-session/{sid}/query/",
                    {"page_number": offset // 2, "page_size": 2},
                    format="json",
                )
                assert response.status_code == status.HTTP_200_OK
                queries = [c.args[0] for c in analytics.execute_ch_query.call_args_list]
                assert sum("trace_session_id_remap" in q for q in queries) == 1
                result = get_result(response)
                metadata = result["session_metadata"]
                assert metadata["session_id"] == sid
                assert metadata["total_traces"] == len(ordered)
                assert metadata["total_tokens"] == 10 * len(ordered)
                page = [r["trace_id"] for r in result["response"]]
                assert page == ordered[offset : offset + 2]
                assert result["next"] == (offset + 2 < len(ordered))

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

    def test_retrieve_ch_only_session_requires_accessible_project(
        self, auth_client, observe_project
    ):
        session_id = uuid.uuid4()
        inaccessible_project_id = uuid.uuid4()

        with mock.patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader."
            "resolve_session_fields",
            return_value={
                str(session_id): {"project_id": str(inaccessible_project_id)}
            },
        ):
            response = auth_client.get(f"/tracer/trace-session/{session_id}/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize(
        "stored,served", [("Refund flow", "Refund flow"), ("", None)]
    )
    def test_retrieve_session_carries_its_name(
        self, auth_client, trace_session, stored, served
    ):
        """The session window names a session reached with Next or Prev, which
        is not the row it was opened from."""
        TraceSession.objects.filter(id=trace_session.id).update(name=stored)
        response = auth_client.get(f"/tracer/trace-session/{trace_session.id}/")
        assert get_result(response)["session_metadata"]["name"] == served

    @pytest.mark.parametrize(
        "display_name,external,served",
        [
            ("Renamed here", "sess-7", "Renamed here"),
            (None, "sess-7", "sess-7"),
            (None, None, None),
        ],
    )
    def test_retrieve_ch_only_session_carries_its_name(
        self, auth_client, observe_project, display_name, external, served
    ):
        with mock.patch(
            "tracer.views.trace_session._resolve_ch_session_fields",
            return_value={
                "project_id": str(observe_project.id),
                "external_session_id": external,
                "display_name": display_name,
            },
        ):
            response = auth_client.get(f"/tracer/trace-session/{uuid.uuid4()}/")
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["session_metadata"]["name"] == served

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

    def test_retrieve_session_navigation_middle_session(
        self, auth_client, observe_project, monkeypatch
    ):
        """Middle session should have both prev and next."""
        base = timezone.now()
        s1 = _create_session_with_span(
            observe_project, "First", base - timedelta(minutes=2)
        )
        s2 = _create_session_with_span(
            observe_project, "Middle", base - timedelta(minutes=1)
        )
        s3 = _create_session_with_span(observe_project, "Last", base)

        from tracer.utils import session as session_utils

        monkeypatch.setattr(
            session_utils,
            "_try_session_navigation_ch",
            lambda req, pid, sid, query_data=None, deadline=None: (
                str(s1.id),
                str(s3.id),
            ),
        )

        response = auth_client.get(f"/tracer/trace-session/{s2.id}/")
        assert response.status_code == status.HTTP_200_OK
        metadata = get_result(response)["session_metadata"]
        assert metadata["previous_session_id"] == str(s3.id)
        assert metadata["next_session_id"] == str(s1.id)

    def test_retrieve_session_navigation_first_session(
        self, auth_client, observe_project, monkeypatch
    ):
        """First session (newest) should have next but no previous."""
        base = timezone.now()
        s1 = _create_session_with_span(
            observe_project, "Older", base - timedelta(minutes=1)
        )
        s2 = _create_session_with_span(observe_project, "Newest", base)

        from tracer.utils import session as session_utils

        monkeypatch.setattr(
            session_utils,
            "_try_session_navigation_ch",
            lambda req, pid, sid, query_data=None, deadline=None: (str(s1.id), None),
        )

        response = auth_client.get(f"/tracer/trace-session/{s2.id}/")
        assert response.status_code == status.HTTP_200_OK
        metadata = get_result(response)["session_metadata"]
        assert metadata["previous_session_id"] is None
        assert metadata["next_session_id"] == str(s1.id)

    def test_retrieve_session_navigation_last_session(
        self, auth_client, observe_project, monkeypatch
    ):
        """Last session (oldest) should have previous but no next."""
        base = timezone.now()
        s1 = _create_session_with_span(
            observe_project, "Oldest", base - timedelta(minutes=1)
        )
        s2 = _create_session_with_span(observe_project, "Newer", base)

        from tracer.utils import session as session_utils

        monkeypatch.setattr(
            session_utils,
            "_try_session_navigation_ch",
            lambda req, pid, sid, query_data=None, deadline=None: (None, str(s2.id)),
        )

        response = auth_client.get(f"/tracer/trace-session/{s1.id}/")
        assert response.status_code == status.HTTP_200_OK
        metadata = get_result(response)["session_metadata"]
        assert metadata["previous_session_id"] == str(s2.id)
        assert metadata["next_session_id"] is None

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

    def test_the_neighbours_alone_read_no_words(self, auth_client, trace_session):
        """'only' looks for the neighbours in the same context and reads no trace."""
        before, after = str(uuid.uuid4()), str(uuid.uuid4())
        context = {"project_id": None, "filters": []}
        with (
            mock.patch(
                "tracer.views.trace_session.get_session_navigation",
                return_value=(after, before),
            ) as search,
            mock.patch(
                "tracer.views.trace_session.build_session_detail_aggregate_query"
            ) as totals,
            mock.patch(
                "tracer.views.trace_session.build_session_detail_traces_query"
            ) as words,
        ):
            response = auth_client.post(
                f"/tracer/trace-session/{trace_session.id}/query/",
                {"navigation": "only", "navigation_context": json.dumps(context)},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response) == {
            "session_metadata": {
                "session_id": str(trace_session.id),
                "next_session_id": after,
                "previous_session_id": before,
            },
            "response": [],
            "next": False,
        }
        totals.assert_not_called()
        words.assert_not_called()
        assert search.call_args.args[3]["navigation_context"] == context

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
            "tracer.views.trace_session.V2AnalyticsQueryService"
        ) as analytics_cls:
            response = auth_client.get("/tracer/trace-session/list_sessions/")

        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["metadata"]["total_rows"] == 0
        analytics_cls.assert_not_called()

    def test_list_sessions_success(
        self, auth_client, observe_project, trace_session, session_trace
    ):
        """List sessions for a project."""
        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                wraps=V2AnalyticsQueryService,
            ) as v2_service,
            mock.patch(
                "tracer.services.clickhouse.query_service.AnalyticsQueryService"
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

    def test_deep_filtered_page_is_non_retryable_422_before_clickhouse(
        self, auth_client, observe_project
    ):
        filters = [
            {
                "column_id": "final_status",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "Rejected",
                },
            }
        ]

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService"
        ) as analytics_cls:
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {
                    "project_id": str(observe_project.id),
                    "filters": json.dumps(filters),
                    "page_number": 159,
                    "page_size": 30,
                },
            )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.data["type"] == "client_error"
        assert response.data["code"] == "page_depth_exceeded"
        assert "earlier page" in response.data["message"]
        analytics_cls.assert_not_called()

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
        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                wraps=V2AnalyticsQueryService,
            ) as v2_service,
            mock.patch(
                "tracer.services.clickhouse.query_service.AnalyticsQueryService"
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

    def test_session_graph_uses_configured_wall_without_row_read_cap(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.clickhouse.session_graph import (
            SESSION_GRAPH_QUERY_TIMEOUT_MS,
            SESSION_GRAPH_WALL_DEADLINE_MS,
            _DeadlineBoundAnalytics,
        )

        delegate = mock.Mock()
        delegate.execute_ch_query.return_value = mock.Mock(data=[])
        analytics = _DeadlineBoundAnalytics(
            delegate,
            ReadDeadline.start(SESSION_GRAPH_WALL_DEADLINE_MS),
        )

        analytics.execute_ch_query(
            "SELECT 1",
            timeout_ms=60_000,
            settings={"max_rows_to_read": 1, "max_threads": 8},
        )

        call = delegate.execute_ch_query.call_args
        assert (
            SESSION_GRAPH_WALL_DEADLINE_MS
            == django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        assert (
            SESSION_GRAPH_QUERY_TIMEOUT_MS
            == django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        assert (
            0
            < call.kwargs["timeout_ms"]
            <= django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        settings = call.kwargs["settings"]
        assert "max_rows_to_read" not in settings
        assert settings["max_threads"] == 4
        assert (
            settings["max_bytes_to_read"]
            == django_settings.OBSERVABILITY_LIST_MAX_BYTES
        )
        assert (
            settings["max_memory_usage"]
            == django_settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES
        )
        assert settings["max_result_rows"] == 10_001
        assert settings["max_result_bytes"] == 32 * 1024 * 1024

    def test_session_filter_uses_clickhouse_graph(self, auth_client, observe_project):
        session_id = "003b76f1-2b4a-4af5-b0dc-224d687374d4"
        graph = {
            "metric_name": "session_count",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

        with (
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch",
                return_value=graph,
            ) as graph_read,
            mock.patch.object(Trace, "objects") as pg_trace_manager,
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "session_count",
                        "type": "SYSTEM_METRIC",
                    },
                    "filters": [
                        {
                            "column_id": "created_at",
                            "filter_config": {
                                "filter_type": "datetime",
                                "filter_op": "between",
                                "filter_value": [
                                    "2026-06-18T00:00:00Z",
                                    "2026-06-19T00:00:00Z",
                                ],
                            },
                        },
                        {
                            "column_id": "session",
                            "display_name": "Session",
                            "filter_config": {
                                "filter_type": "text",
                                "filter_op": "in",
                                "filter_value": [session_id],
                                "col_type": "SYSTEM_METRIC",
                            },
                        },
                    ],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        payload = get_result(response)
        assert payload["metric_name"] == "session_count"
        assert payload["query_complete"] is True
        assert payload["query_status"] == "complete"
        assert payload["query_sampled"] is False
        filters = graph_read.call_args.kwargs["filters"]
        assert filters[-1]["column_id"] == "session"
        assert filters[-1]["filter_config"]["filter_value"] == [session_id]
        pg_trace_manager.assert_not_called()

    def test_session_latency_response_names_the_mean(
        self, auth_client, observe_project
    ):
        # Unmarked, so only the stamp can name the statistic.
        snapshot = {
            "metric_name": "latency",
            "data": [{"timestamp": "2026-06-18T00:00:00", "value": 120.0}],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(supports_per_query_read_settings=True),
            ),
            # Below the stamped public entry point, so the real stamp runs.
            # An unfiltered latency graph is an exact snapshot (here, a
            # cached one), never the rollup.
            mock.patch(
                "tracer.services.clickhouse.session_graph."
                "read_or_schedule_exact_snapshot",
                return_value=snapshot,
            ),
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        payload = get_result(response)
        assert payload["metric_statistic"] == "mean"
        assert payload["data"][0]["value"] == 120.0

    def test_session_system_graph_dispatches_exact_snapshot(self):
        project_id = str(uuid.uuid4())
        analytics = mock.Mock()
        filters = [
            {
                "column_id": "model",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "gpt-4.1",
                },
            }
        ]
        exact_graph = {
            "metric_name": "cost",
            "data": [{"timestamp": "2026-01-01T00:00:00Z", "value": 6}],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

        with mock.patch(
            "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot",
            return_value=exact_graph,
        ) as exact_read:
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=project_id,
                filters=filters,
                interval="day",
                req_data_config={"id": "cost", "type": "SYSTEM_METRIC"},
                organization_id=GRAPH_ORGANIZATION_ID,
                workspace_id=GRAPH_WORKSPACE_ID,
            )

        assert graph == {**exact_graph, "metric_statistic": "mean"}
        namespace, identity = exact_read.call_args.args
        assert namespace == "observe-session-system-graph"
        assert identity == {
            "project_id": project_id,
            "filters": filters,
            "interval": "day",
            "metric_id": "cost",
            # 3 retired snapshots without latest-live monetary coverage; 4
            # retires those read with whole-second window bounds; 5 retires
            # root-only session cost and token sums; 6 retires weekly-bucketed
            # Month snapshots on windows over 90 days; 9 retires session
            # snapshots where first/last message in/not_in compiled to 0 = 1;
            # 10 retires snapshots where time_to_first_token and
            # agent_talk_percentage fell back to latency.
            "payload_version": 10,
            "organization_id": GRAPH_ORGANIZATION_ID,
            "workspace_id": GRAPH_WORKSPACE_ID,
        }
        assert exact_read.call_args.kwargs["refresh"] is False
        pending = exact_read.call_args.kwargs["pending_payload"]
        assert pending == {
            "metric_name": "cost",
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        }
        analytics.execute_ch_query.assert_not_called()

    @pytest.mark.parametrize(
        "metric_id",
        [
            # Not latency, cost or tokens: those unfiltered graphs are exact
            # snapshots (test_session_date_only_latency_is_an_exact_snapshot,
            # test_session_date_only_sum_metrics_are_exact_snapshots).
            "traffic",
            "session_count",
            "error_rate",
            "avg_duration",
        ],
    )
    def test_session_system_graph_dispatches_date_only_metrics_to_rollup(
        self, metric_id
    ):
        project_id = str(uuid.uuid4())
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[], columns=SESSION_ROLLUP_RESULT_COLUMNS
        )

        with mock.patch(
            "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot",
        ) as exact_read:
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=project_id,
                filters=[],
                interval="day",
                req_data_config={"id": metric_id, "type": "SYSTEM_METRIC"},
            )

        assert graph["metric_name"] == metric_id
        assert graph["query_complete"] is True
        assert graph["query_status"] == "complete"
        assert graph["query_sampled"] is False
        assert graph["query_exact"] is False
        assert graph["query_provenance"] == "materialized_rollup"
        exact_read.assert_not_called()
        assert analytics.execute_ch_query.call_count == 2
        candidate_call = analytics.execute_ch_query.call_args_list[0]
        assert "FROM spans" in candidate_call.args[0]
        assert "is_deleted = 1" in candidate_call.args[0]
        query_call = analytics.execute_ch_query.call_args
        assert "FROM spans_per_session AS sps" in query_call.args[0]
        assert "FROM spans\n" not in query_call.args[0]
        assert "trace_session_id_remap" not in query_call.args[0]
        assert (
            0
            < query_call.kwargs["timeout_ms"]
            <= django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        assert query_call.kwargs["settings"]["max_threads"] == 4
        assert "max_rows_to_read" not in query_call.kwargs["settings"]

    def test_session_date_only_latency_is_an_exact_snapshot(self):
        """The rollup holds per-session t-digest states and no latency sum, so
        an unfiltered session latency graph takes the exact snapshot with its
        empty filter set and publishes the same mean as a filtered one."""

        analytics = mock.Mock()
        pending = {
            "metric_name": "latency",
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        }
        # Inline off: an affordable scope is otherwise computed inline from the
        # same exact statement (test_session_graph_inline); this pins the
        # background snapshot's identity.
        with (
            override_settings(SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS=0),
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot",
                return_value=pending,
            ) as exact_read,
        ):
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=str(uuid.uuid4()),
                filters=[],
                interval="day",
                req_data_config={"id": "latency", "type": "SYSTEM_METRIC"},
                organization_id=GRAPH_ORGANIZATION_ID,
                workspace_id=GRAPH_WORKSPACE_ID,
            )

        analytics.execute_ch_query.assert_not_called()
        namespace, identity = exact_read.call_args.args
        assert namespace == "observe-session-system-graph"
        assert identity["filters"] == []
        assert identity["metric_id"] == "latency"
        assert graph == {**pending, "metric_statistic": "mean"}

    @pytest.mark.parametrize(
        ("metric_id", "statistic"),
        [("cost", "mean"), ("tokens", "sum"), ("total_cost", "sum")],
    )
    def test_session_date_only_sum_metrics_are_exact_snapshots(
        self, metric_id, statistic
    ):
        """The rollup's cost and token sum states count every delivery of a
        span, so unfiltered session cost and token graphs read the exact
        snapshot, which counts each span's latest version once."""

        analytics = mock.Mock()
        pending = {
            "metric_name": metric_id,
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        }
        with mock.patch(
            "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot",
            return_value=pending,
        ) as exact_read:
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=str(uuid.uuid4()),
                filters=[],
                interval="day",
                req_data_config={"id": metric_id, "type": "SYSTEM_METRIC"},
                organization_id=GRAPH_ORGANIZATION_ID,
                workspace_id=GRAPH_WORKSPACE_ID,
            )

        analytics.execute_ch_query.assert_not_called()
        exact_read.assert_called_once()
        namespace, identity = exact_read.call_args.args
        assert namespace == "observe-session-system-graph"
        assert identity["filters"] == []
        assert identity["metric_id"] == metric_id
        assert graph == {**pending, "metric_statistic": statistic}

    def test_session_avg_traces_uses_bounded_candidates_without_pending(self):
        project_id = str(uuid.uuid4())
        analytics = mock.Mock()
        start = datetime(2026, 8, 1)
        sample = GraphCandidateSample(
            rows=(
                {
                    "trace_id": "trace-1",
                    "trace_session_id": "session-1",
                    "start_time": start + timedelta(hours=1),
                },
            ),
            query_complete=True,
            query_status="complete",
            query_error_code=None,
            window_start=start,
            window_end=start + timedelta(days=1),
            elapsed_ms=5,
            query_count=1,
            rows_returned=1,
            result_payload_bytes=100,
            total_rows_lower_bound=1,
        )
        analytics.execute_ch_query.return_value = mock.Mock(data=[])

        with (
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot"
            ) as exact_read,
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_graph_candidates",
                return_value=sample,
            ) as candidate_read,
        ):
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=project_id,
                filters=[],
                interval="day",
                req_data_config={
                    "id": "avg_traces_per_session",
                    "type": "SYSTEM_METRIC",
                },
            )

        assert graph["query_status"] == "complete"
        assert graph["query_exact"] is False
        assert graph["query_provenance"] == "bounded_candidates"
        assert graph["data"][0]["value"] == 1
        assert "query_refreshing" not in graph
        exact_read.assert_not_called()
        assert (
            candidate_read.call_args.kwargs["deadline_ms"]
            == django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )

    def test_session_avg_traces_budget_failure_preserves_sample_progress(self):
        start = datetime(2025, 8, 12)
        sample = GraphCandidateSample(
            rows=(
                {
                    "trace_id": "trace-1",
                    "trace_session_id": "session-1",
                    "start_time": start,
                },
            ),
            query_complete=False,
            query_status="degraded",
            query_error_code="read_budget_exceeded",
            window_start=start,
            window_end=start + timedelta(days=365),
            elapsed_ms=9_475,
            query_count=3,
            rows_returned=4,
            result_payload_bytes=400,
            total_rows_lower_bound=4,
            sampling_strategy="time_stratified_latest_state",
            sampling_strata=8,
            sampling_strata_completed=3,
        )

        with (
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_graph_candidates",
                return_value=sample,
            ),
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot"
            ) as exact_read,
        ):
            graph = fetch_session_graph_ch(
                analytics=mock.Mock(),
                project_id=str(uuid.uuid4()),
                filters=[],
                interval="month",
                req_data_config={
                    "id": "avg_traces_per_session",
                    "type": "SYSTEM_METRIC",
                },
            )

        assert graph["data"] == []
        assert graph["query_status"] == "degraded"
        assert graph["query_error_code"] == "read_budget_exceeded"
        assert graph["query_sampling_strata"] == 8
        assert graph["query_sampling_strata_completed"] == 3
        assert graph["query_exact"] is False
        assert graph["query_provenance"] == "bounded_candidates"
        assert "query_refreshing" not in graph
        exact_read.assert_not_called()

    def test_session_system_candidate_sql_replays_v2_updates_and_tombstones(self):
        builder = TraceListQueryBuilderV2(
            project_id=str(uuid.uuid4()),
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            "2026-01-01T00:00:00Z",
                            "2026-01-02T00:00:00Z",
                        ],
                    },
                },
                {
                    "column_id": "trace_session_id",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "is_not_null",
                        "filter_value": None,
                    },
                },
            ],
        )

        query, _ = builder.build_filter_match_query(["trace-1"])

        assert "argMax(" in query
        assert "_physical_winner.3 AS latest_is_deleted" in query
        assert "tuple(trace_session_id)" in query
        assert "_physical_winner" in query
        assert "WHERE latest_is_deleted = 0" in query
        assert "HAVING countIf" in query

    def test_session_system_graph_cold_snapshot_returns_publishable_pending_state(
        self,
        auth_client,
        observe_project,
    ):
        pending_graph = {
            "metric_name": "session_count",
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        }
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch",
                return_value=pending_graph,
            ),
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "session_count",
                        "type": "SYSTEM_METRIC",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        payload = get_result(response)
        assert payload["query_complete"] is False
        assert payload["query_status"] == "pending"
        assert payload["query_sampled"] is False
        assert payload["query_refreshing"] is True
        assert payload["data"] == []

    @pytest.mark.parametrize(
        ("error_code", "expected_status", "error_type"),
        [
            (
                "unsupported_filter_shape",
                status.HTTP_400_BAD_REQUEST,
                "validation_error",
            ),
            (
                "query_failed",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "server_error",
            ),
        ],
    )
    def test_session_graph_bounded_failures_preserve_http_taxonomy(
        self,
        auth_client,
        observe_project,
        error_code,
        expected_status,
        error_type,
    ):
        with mock.patch(
            "tracer.views.trace_session.fetch_session_graph_ch",
            side_effect=BoundedGraphReadError(error_code),
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "session_count",
                        "type": "SYSTEM_METRIC",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == expected_status
        assert response.data["type"] == error_type
        assert error_code not in str(response.data)
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert "configuration is invalid" in response.data["message"]
        else:
            assert response.data["code"] == "server_error"
            assert "could not be loaded" in response.data["message"]

    def test_session_date_only_graph_does_not_read_bounded_candidates(self):
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[], columns=SESSION_ROLLUP_RESULT_COLUMNS
        )

        with (
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot"
            ) as exact_read,
            mock.patch(
                "tracer.services.clickhouse.session_graph.read_graph_candidates"
            ) as candidate_read,
        ):
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=str(uuid.uuid4()),
                filters=[],
                interval="day",
                req_data_config={"id": "session_count", "type": "SYSTEM_METRIC"},
            )

        assert graph["query_provenance"] == "materialized_rollup"
        exact_read.assert_not_called()
        candidate_read.assert_not_called()
        assert analytics.execute_ch_query.call_count == 2
        exclusion_sql = analytics.execute_ch_query.call_args_list[0].args[0]
        rollup_sql = analytics.execute_ch_query.call_args_list[1].args[0]
        assert "FROM spans" in exclusion_sql
        assert "is_deleted = 1" in exclusion_sql
        assert "FROM spans_per_session" in rollup_sql

    def test_session_system_graph_forwards_explicit_refresh(self):
        analytics = mock.Mock()
        filters = [
            {
                "column_id": "model",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "gpt-4.1",
                },
            }
        ]
        pending = {
            "metric_name": "session_count",
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
        }

        with mock.patch(
            "tracer.services.clickhouse.session_graph.read_or_schedule_exact_snapshot",
            return_value=pending,
        ) as exact_read:
            graph = fetch_session_graph_ch(
                analytics=analytics,
                project_id=str(uuid.uuid4()),
                filters=filters,
                interval="day",
                req_data_config={"id": "session_count", "type": "SYSTEM_METRIC"},
                refresh=True,
                organization_id=GRAPH_ORGANIZATION_ID,
                workspace_id=GRAPH_WORKSPACE_ID,
            )

        assert graph == {**pending, "metric_statistic": "count"}
        assert exact_read.call_args.kwargs["refresh"] is True
        analytics.execute_ch_query.assert_not_called()

    @pytest.mark.parametrize(
        ("failure", "error_code"),
        [
            (
                ServerException("secret SQL and internal CH stack", 159),
                "read_budget_exceeded",
            ),
            (ServerException("secret memory context", 241), "read_budget_exceeded"),
            (ServerException("secret overflow context", 307), "read_budget_exceeded"),
            (ServerException("secret type context", 386), "query_failed"),
            (NetworkError("secret network context"), "query_failed"),
            (ReadDeadlineExceeded("secret deadline context"), "read_budget_exceeded"),
        ],
    )
    def test_session_graph_failure_is_sanitized_typed_503_without_pg_fallback(
        self,
        auth_client,
        observe_project,
        failure,
        error_code,
    ):
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch",
                side_effect=failure,
            ),
            mock.patch.object(Trace, "objects") as pg_trace_manager,
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "session_count",
                        "type": "SYSTEM_METRIC",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.data["type"] == "service_unavailable"
        assert response.data["code"] == "service_unavailable"
        payload = get_result(response)
        assert payload["query_complete"] is False
        assert payload["query_status"] == "degraded"
        assert payload["query_error_code"] == error_code
        # The view builds this envelope itself; it still names its statistic.
        assert payload["metric_statistic"] == "count"
        rendered = str(response.data)
        assert "secret" not in rendered
        assert "secret SQL" not in rendered
        assert "internal CH stack" not in rendered
        assert "secret deadline context" not in rendered
        pg_trace_manager.assert_not_called()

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

    @pytest.mark.parametrize("metric_id", ["duration", "total_traces_count"])
    def test_session_catalog_metrics_are_graphable(
        self, auth_client, observe_project, metric_id
    ):
        graph = {
            "metric_name": metric_id,
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch",
                return_value=graph,
            ) as graph_read,
        ):
            response = self._post_session_catalog_metric(
                auth_client, observe_project, metric_id
            )

        assert response.status_code == status.HTTP_200_OK
        sent = graph_read.call_args.kwargs["req_data_config"]
        assert sent["id"] == metric_id
        assert sent["property_id"] == f"system_attribute:sessions:{metric_id}"

    @pytest.mark.parametrize(
        ("metric_id", "metric_name", "statistic"),
        [
            ("duration", "avg_duration", "mean"),
            ("total_traces_count", "total_traces_count", "sum"),
        ],
    )
    def test_degraded_session_catalog_metric_names_the_computed_series(
        self, auth_client, observe_project, metric_id, metric_name, statistic
    ):
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch",
                side_effect=NetworkError("network down"),
            ),
        ):
            response = self._post_session_catalog_metric(
                auth_client, observe_project, metric_id
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        payload = get_result(response)
        assert payload["query_status"] == "degraded"
        assert payload["metric_name"] == metric_name
        assert payload["metric_statistic"] == statistic

    def test_unknown_session_system_metric_is_refused(
        self, auth_client, observe_project
    ):
        with mock.patch(
            "tracer.views.trace_session.fetch_session_graph_ch"
        ) as graph_read:
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {"id": "bogus", "type": "SYSTEM_METRIC"},
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Session graph metric is not valid" in str(response.data)
        graph_read.assert_not_called()

    @pytest.mark.parametrize(
        "failure",
        [
            ServerException("secret unknown identifier", 47),
            ServerException("secret unknown table", 60),
            ServerException("secret syntax error", 62),
            RuntimeError("secret compiler state"),
        ],
    )
    def test_session_graph_query_defects_are_sanitized_500_without_pg_fallback(
        self,
        auth_client,
        observe_project,
        failure,
    ):
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.views.trace_session.fetch_session_graph_ch",
                side_effect=failure,
            ),
            mock.patch.object(Trace, "objects") as pg_trace_manager,
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "session_count",
                        "type": "SYSTEM_METRIC",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data["type"] == "server_error"
        assert response.data["code"] == "server_error"
        rendered = str(response.data)
        assert "secret" not in rendered
        assert "unknown identifier" not in rendered
        assert "unknown table" not in rendered
        assert "syntax error" not in rendered
        assert "compiler state" not in rendered
        pg_trace_manager.assert_not_called()

    def test_session_eval_graph_forwards_exact_session_scope(
        self,
        auth_client,
        observe_project,
        eval_template,
    ):
        from tracer.models.custom_eval_config import CustomEvalConfig

        eval_config = CustomEvalConfig.objects.create(
            name=f"Session graph eval {uuid.uuid4()}",
            project=observe_project,
            eval_template=eval_template,
        )
        helper_calls = []

        def fake_eval_graph(**kwargs):
            helper_calls.append(kwargs)
            return {
                "metric_name": str(eval_config.id),
                "data": [],
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            }

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.services.clickhouse.session_graph.fetch_eval_graph_ch",
                side_effect=fake_eval_graph,
            ),
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": str(eval_config.id),
                        "type": "EVAL",
                        "output_type": "SCORE",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["query_complete"] is True
        session_filter = helper_calls[0]["filters"][-1]
        assert session_filter["column_id"] == "trace_session_id"
        assert session_filter["filter_config"]["filter_op"] == "is_not_null"
        assert helper_calls[0]["observe_type"] == "trace"
        assert helper_calls[0]["aggregation_context"] == "session"
        assert helper_calls[0]["refresh"] is False

    def test_session_annotation_incomplete_graph_is_typed_503(
        self,
        auth_client,
        observe_project,
    ):
        helper_calls = []

        def incomplete_annotation(**kwargs):
            helper_calls.append(kwargs)
            return {
                "metric_name": "annotation-id",
                "data": [
                    {
                        "timestamp": "2026-08-03T00:00:00Z",
                        "value": 999,
                        "primary_traffic": 999,
                    }
                ],
                "query_complete": False,
                "query_status": "degraded",
                "query_error_code": "sample_limit",
            }

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.services.clickhouse.session_graph.fetch_annotation_graph_ch",
                side_effect=incomplete_annotation,
            ),
        ):
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                {
                    "project_id": str(observe_project.id),
                    "interval": "day",
                    "property": "average",
                    "req_data_config": {
                        "id": "annotation-id",
                        "type": "ANNOTATION",
                        "output_type": "SCORE",
                    },
                    "filters": [],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        payload = get_result(response)
        assert payload["data"] == []
        assert payload["query_complete"] is False
        assert payload["query_error_code"] == "sample_limit"
        assert helper_calls[0]["filters"][-1]["column_id"] == "trace_session_id"

    def test_session_annotation_rejects_sample_even_with_legacy_opt_in(
        self,
        auth_client,
        observe_project,
    ):
        sampled_annotation = {
            "metric_name": "annotation-id",
            "data": [
                {
                    "timestamp": "2026-08-03T00:00:00Z",
                    "value": 50,
                    "primary_traffic": 1,
                }
            ],
            "query_complete": False,
            "query_status": "sampled",
            "query_sampled": True,
            "query_error_code": "sample_limit",
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 8,
        }
        request_body = {
            "project_id": str(observe_project.id),
            "interval": "day",
            "property": "average",
            "req_data_config": {
                "id": "annotation-id",
                "type": "ANNOTATION",
                "output_type": "SCORE",
            },
            "filters": [],
        }

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.services.clickhouse.session_graph.fetch_annotation_graph_ch",
                return_value=sampled_annotation,
            ),
        ):
            legacy_response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/",
                request_body,
                format="json",
            )
            response = auth_client.post(
                "/tracer/trace-session/get_session_graph_data/?allow_sampled=true",
                request_body,
                format="json",
            )

        assert legacy_response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        legacy_payload = get_result(legacy_response)
        assert legacy_payload["data"] == []
        assert legacy_payload["query_status"] == "degraded"
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        payload = get_result(response)
        assert payload["data"] == []
        assert payload["query_complete"] is False
        assert payload["query_status"] == "degraded"
        assert payload["query_sampled"] is False

    def test_session_graph_rejects_unsupported_type_without_any_ch_read(
        self,
        auth_client,
        observe_project,
    ):
        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService"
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
            "tracer.views.trace_session.V2AnalyticsQueryService"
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
            "tracer.views.trace_session.V2AnalyticsQueryService"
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

    def test_user_filter_values_return_external_user_ids(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": "alice"}, {"val": "bob"}]
        )

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=analytics,
            ) as v2_service,
            mock.patch(
                "tracer.services.clickhouse.query_service.AnalyticsQueryService"
            ) as legacy_service,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "user_id"},
            )

        assert response.status_code == status.HTTP_200_OK
        v2_service.assert_called_once_with()
        legacy_service.assert_not_called()
        payload = get_result(response)
        assert payload["values"] == ["alice", "bob"]
        assert payload["next"] is False
        query = analytics.execute_ch_query.call_args.args[0]
        assert "FROM end_users FINAL" in query
        assert "user_id AS val" in query
        call = analytics.execute_ch_query.call_args
        assert call.args[1]["limit"] == 51
        assert (
            0
            < call.kwargs["timeout_ms"]
            <= django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        assert call.kwargs["settings"]["max_result_rows"] == 51

    @pytest.mark.parametrize("column", ["user_id", "session_id"])
    def test_identity_filter_values_share_one_deadline_and_publish_exact_read_more(
        self, auth_client, observe_project, column
    ):
        if column == "session_id":
            raw_values = [str(uuid.uuid4()) for _index in range(51)]
        else:
            raw_values = [f"user-{index:03d}" for index in range(51)]
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": value, "label": value} for value in raw_values]
        )
        request_deadline = mock.Mock()
        request_deadline.remaining_ms.return_value = 8_250

        with (
            mock.patch(
                "tracer.views.trace_session.ReadDeadline.start",
                return_value=request_deadline,
            ) as start_deadline,
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.trace_session_dict_reader."
                "resolve_session_fields",
                return_value={},
            ) as resolve_session_fields,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {
                    "project_id": str(observe_project.id),
                    "column": column,
                    "page": 2,
                    "page_size": 50,
                },
            )

        assert response.status_code == status.HTTP_200_OK
        payload = get_result(response)
        assert len(payload["values"]) == 50
        assert payload["next"] is True
        start_deadline.assert_called_once_with(
            django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        call = analytics.execute_ch_query.call_args
        assert call.args[1]["limit"] == 51
        assert call.args[1]["offset"] == 100
        assert call.kwargs["timeout_ms"] == 8_250
        assert call.kwargs["settings"]["max_result_rows"] == 51
        if column == "session_id":
            assert (
                resolve_session_fields.call_args.kwargs["deadline"] is request_deadline
            )
            assert resolve_session_fields.call_args.args[0] == raw_values[:50]
        else:
            resolve_session_fields.assert_not_called()

    def test_session_id_filter_values_leave_out_deleted_sessions(
        self, auth_client, observe_project, monkeypatch
    ):
        # ClickHouse still holds a live row of all three: a Postgres delete
        # does not mark it, and one more span makes a collector row live again.
        kept = str(uuid.uuid4())
        deleted_in_postgres = TraceSession.objects.create(
            project=observe_project, name="deleted in Postgres"
        )
        TraceSession.objects.filter(id=deleted_in_postgres.id).update(deleted=True)
        deleted_collector_session = uuid.uuid4()
        TraceSessionOverlay._base_manager.create(
            trace_session_id=deleted_collector_session,
            project_id=observe_project.id,
            deleted=True,
        )
        stored = [str(deleted_in_postgres.id), kept, str(deleted_collector_session)]
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": value, "label": value} for value in stored]
        )
        monkeypatch.setattr(
            session_deletion, "deleted_survivor_ids", deleted_survivor_ids
        )
        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.trace_session_dict_reader."
                "resolve_session_fields",
                return_value={},
            ),
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "session_id"},
            )

        assert response.status_code == status.HTTP_200_OK
        payload = get_result(response)
        assert payload["values"] == [{"value": kept, "label": kept}]
        assert payload["next"] is False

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
                "tracer.views.trace_session.V2AnalyticsQueryService",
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
        analytics.execute_ch_query.assert_not_called()

    @pytest.mark.parametrize(
        ("column", "expected_aggregate"),
        [
            ("first_message", "argMin(latest_input, start_time) AS val"),
            ("last_message", "argMax(latest_input, start_time) AS val"),
        ],
    )
    def test_session_message_filter_values_are_finite_and_latest_state_safe(
        self,
        auth_client,
        observe_project,
        column,
        expected_aggregate,
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": "Needle message"}]
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ) as v2_service:
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {
                    "project_id": str(observe_project.id),
                    "column": column,
                    "search": "Needle",
                },
            )

        assert response.status_code == status.HTTP_200_OK
        v2_service.assert_called_once_with()
        payload = get_result(response)
        assert payload["values"] == ["Needle message"]
        assert payload["next"] is False
        assert payload["query_complete"] is True
        assert payload["query_status"] == "complete"

        call = analytics.execute_ch_query.call_args
        query, params = call.args[:2]
        assert "latest_roots AS" in query
        assert "start_time >= %(window_start)s" in query
        assert "start_time < %(window_end)s" in query
        assert params["window_end"] - params["window_start"] == timedelta(days=30)
        assert "argMax(is_deleted, _version) AS latest_is_deleted" in query
        assert (
            "argMax(tuple(parent_span_id), _version).1 "
            "AS latest_parent_span_id" in query
        )
        assert "argMax(tuple(trace_session_id), _version).1" in query
        assert "AS latest_trace_session_id" in query
        assert "argMax(tuple(input), _version).1 AS latest_input" in query
        assert "WHERE latest_is_deleted = 0" in query
        assert expected_aggregate in query
        assert "trace_session_id_remap" in query
        assert "positionCaseInsensitiveUTF8(val, %(filter_value_search)s)" in query
        assert params["filter_value_search"] == "Needle"
        assert params["result_limit"] == 51
        assert (
            call.kwargs["timeout_ms"]
            == django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        settings = call.kwargs["settings"]
        assert "max_rows_to_read" not in settings
        assert (
            settings["max_bytes_to_read"]
            == django_settings.OBSERVABILITY_LIST_MAX_BYTES
        )
        assert (
            settings["max_memory_usage"]
            == django_settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES
        )
        assert settings["timeout_overflow_mode"] == "throw"
        assert settings["read_overflow_mode"] == "throw"

    def test_dense_session_message_page_uses_exact_has_more_sentinel(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": f"message-{index:03d}"} for index in range(501)]
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {
                    "project_id": str(observe_project.id),
                    "column": "first_message",
                    "page": 2,
                    "page_size": 500,
                },
            )

        assert response.status_code == status.HTTP_200_OK
        payload = get_result(response)
        assert len(payload["values"]) == 500
        assert payload["next"] is True
        # A numbered page with a sentinel is exact even though another page exists.
        assert payload["query_complete"] is True
        assert payload["query_status"] == "complete"
        _query, params = analytics.execute_ch_query.call_args.args[:2]
        assert params["result_limit"] == 501
        assert params["result_offset"] == 1_000
        settings = analytics.execute_ch_query.call_args.kwargs["settings"]
        assert settings["max_result_rows"] == 501

    def test_session_message_filter_budget_returns_sanitized_503(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = ServerException(
            "DB::Exception private dense-project query", 159
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {
                    "project_id": str(observe_project.id),
                    "column": "last_message",
                },
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "temporarily unavailable" in str(response.data)
        assert "private dense-project query" not in str(response.data)
        settings = analytics.execute_ch_query.call_args.kwargs["settings"]
        assert settings["timeout_overflow_mode"] == "throw"
        assert settings["read_overflow_mode"] == "throw"

    @pytest.mark.parametrize(
        ("error_code", "values", "expected_status"),
        [
            (
                "read_budget_exceeded",
                ("sample message",),
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            ("sample_limit", ("sample message",), status.HTTP_200_OK),
            ("sample_limit", (), status.HTTP_503_SERVICE_UNAVAILABLE),
        ],
    )
    def test_session_message_filter_only_publishes_labelled_samples(
        self, auth_client, observe_project, error_code, values, expected_status
    ):
        window_end = datetime.now(UTC)
        value_read = FilterValueRead(
            values,
            False,
            error_code,
            window_end - timedelta(days=30),
            window_end,
        )

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=mock.Mock(),
            ),
            mock.patch(
                "tracer.views.trace_session.read_session_message_filter_values",
                return_value=value_read,
            ),
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {
                    "project_id": str(observe_project.id),
                    "column": "first_message",
                },
            )

        assert response.status_code == expected_status
        if expected_status == status.HTTP_200_OK:
            payload = get_result(response)
            assert payload["values"] == ["sample message"]
            assert payload["query_complete"] is False
            assert payload["query_status"] == "sampled"
            assert payload["query_error_code"] == "sample_limit"
            assert "query_window_start" in payload
            assert "query_window_end" in payload
        else:
            assert "temporarily unavailable" in str(response.data)

    def test_session_message_filter_query_defect_is_sanitized_500(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = ServerException(
            "DB::Exception secret unknown identifier", 47
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {
                    "project_id": str(observe_project.id),
                    "column": "first_message",
                },
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        rendered = str(response.data)
        assert "secret unknown identifier" not in rendered
        assert "DB::Exception" not in rendered

    def test_session_filter_values_sanitize_clickhouse_failure(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = ServerException(
            "DB::Exception secret-internal-query", 159
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "user_id"},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        payload = str(get_result(response))
        assert "secret-internal-query" not in payload
        assert "DB::Exception" not in payload
        call = analytics.execute_ch_query.call_args
        assert (
            0
            < call.kwargs["timeout_ms"]
            <= django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        settings = call.kwargs["settings"]
        assert "max_rows_to_read" not in settings
        assert (
            settings["max_bytes_to_read"]
            == django_settings.OBSERVABILITY_LIST_MAX_BYTES
        )
        assert (
            settings["max_memory_usage"]
            == django_settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES
        )
        assert settings["max_result_rows"] == 51
        assert settings["max_result_bytes"] == 32 * 1024 * 1024
        assert settings["max_threads"] == 2
        assert settings["timeout_overflow_mode"] == "throw"

    @pytest.mark.parametrize(
        "failure",
        [
            ServerException("secret unknown identifier", 47),
            ServerException("secret unknown table", 60),
            ServerException("secret syntax error", 62),
            RuntimeError("secret session filter compiler state"),
        ],
    )
    def test_session_filter_values_query_defects_are_sanitized_500(
        self,
        auth_client,
        observe_project,
        failure,
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = failure

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "user_id"},
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        rendered = str(response.data)
        assert "secret" not in rendered
        assert "unknown identifier" not in rendered
        assert "unknown table" not in rendered
        assert "syntax error" not in rendered
        assert "compiler state" not in rendered

    def test_session_metric_filter_uses_narrow_candidate_and_exact_count(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = [
            mock.Mock(data=[]),
            mock.Mock(data=[{"total": 0}]),
        ]
        filters = json.dumps(
            [
                {
                    "column_id": "total_tokens",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 10,
                    },
                }
            ]
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {
                    "project_id": str(observe_project.id),
                    "filters": filters,
                },
            )

        assert response.status_code == status.HTTP_200_OK
        assert analytics.execute_ch_query.call_count == 2
        page_sql = analytics.execute_ch_query.call_args_list[0].args[0]
        count_sql = analytics.execute_ch_query.call_args_list[1].args[0]
        for sql in (page_sql, count_sql):
            assert "candidate_root_identities AS" in sql
            assert "latest_roots AS" in sql
            assert "sum(usage_total_tokens) AS member_total_tokens" in sql
            assert "LEFT JOIN session_usage USING (project_id, session_id)" in sql
            assert "max(member_total_tokens) AS total_tokens" in sql
            assert "HAVING total_tokens >" in sql
        for call in analytics.execute_ch_query.call_args_list:
            assert (
                SESSION_LIST_QUERY_TIMEOUT_MS
                == django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
            )
            assert 0 < call.kwargs["timeout_ms"] <= SESSION_LIST_QUERY_TIMEOUT_MS
            settings = call.kwargs["settings"]
            assert "max_rows_to_read" not in settings
            assert (
                settings["max_bytes_to_read"]
                == django_settings.OBSERVABILITY_LIST_MAX_BYTES
            )
            assert (
                settings["max_memory_usage"]
                == django_settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES
            )
            assert settings["max_result_rows"] > 0
            assert settings["max_result_bytes"] == 32 * 1024 * 1024
            assert settings["result_overflow_mode"] == "throw"

    def test_session_list_sanitizes_typed_clickhouse_failure(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = ServerException(
            "secret SQL and internal stack", 159
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        payload = str(get_result(response))
        assert "secret SQL" not in payload
        assert "internal stack" not in payload

    def test_session_list_unsupported_filter_shape_is_sanitized_400(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        builder = mock.Mock()
        builder.supports_candidate_first_page.return_value = False
        builder.supports_bounded_filter_scan.return_value = False
        builder.bounded_filter_degraded_error_code.return_value = (
            "unsupported_filter_shape"
        )

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            mock.patch(
                "tracer.views.trace_session.SessionListQueryBuilderV2",
                return_value=builder,
            ),
        ):
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data["type"] == "validation_error"
        assert "configuration is invalid" in response.data["message"]
        assert "unsupported_filter_shape" not in str(response.data)
        analytics.execute_ch_query.assert_not_called()

    @pytest.mark.parametrize(
        "failure",
        [
            ServerException("secret unknown identifier", 47),
            ServerException("secret unknown table", 60),
            ServerException("secret syntax error", 62),
            RuntimeError("secret session compiler invariant failed"),
        ],
    )
    def test_session_list_query_defects_are_sanitized_500(
        self,
        auth_client,
        observe_project,
        failure,
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.side_effect = failure

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/list_sessions/",
                {"project_id": str(observe_project.id)},
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data["type"] == "server_error"
        assert response.data["code"] == "server_error"
        rendered = str(response.data)
        assert "secret" not in rendered
        assert "unknown identifier" not in rendered
        assert "unknown table" not in rendered
        assert "syntax error" not in rendered
        assert "compiler invariant" not in rendered

    def test_session_filter_values_use_external_id_as_label(
        self, auth_client, observe_project
    ):
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": str(uuid.uuid4()), "label": "session-alpha"}]
        )
        session_id = analytics.execute_ch_query.return_value.data[0]["val"]

        with (
            mock.patch(
                "tracer.views.trace_session.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.trace_session_dict_reader."
                "resolve_session_fields",
                return_value={
                    session_id: {
                        "external_session_id": "session-alpha",
                        "display_name": None,
                    }
                },
            ),
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "session_id"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["values"] == [
            {"value": session_id, "label": "session-alpha"}
        ]
        assert get_result(response)["next"] is False
        call = analytics.execute_ch_query.call_args
        assert (
            0
            < call.kwargs["timeout_ms"]
            <= django_settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        )
        settings = call.kwargs["settings"]
        assert "max_rows_to_read" not in settings
        assert settings["max_result_rows"] == 51
        assert (
            settings["max_bytes_to_read"]
            == django_settings.OBSERVABILITY_LIST_MAX_BYTES
        )
        assert (
            settings["max_memory_usage"]
            == django_settings.OBSERVABILITY_LIST_MAX_MEMORY_BYTES
        )
        assert settings["max_threads"] == 2

    def test_session_filter_values_dedupe_straddlers_through_remap(
        self, auth_client, observe_project
    ):
        survivor_id = str(uuid.uuid4())
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"val": survivor_id, "label": "session-alpha"}]
        )

        with mock.patch(
            "tracer.views.trace_session.V2AnalyticsQueryService",
            return_value=analytics,
        ):
            response = auth_client.get(
                "/tracer/trace-session/get_session_filter_values/",
                {"project_id": str(observe_project.id), "column": "session_id"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["values"] == [
            {"value": survivor_id, "label": "session-alpha"}
        ]
        query = analytics.execute_ch_query.call_args.args[0]
        assert "trace_session_id_remap" in query
        assert "GROUP BY val_id" in query
        assert "toString(val_id) AS val" in query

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

    def test_bookmark_filter_canonicalizes_overlay_ids_for_clickhouse(
        self, observe_project
    ):
        raw_id = str(uuid.uuid4())
        survivor_id = str(uuid.uuid4())
        TraceSessionOverlay.objects.create(
            trace_session_id=raw_id,
            project_id=observe_project.id,
            bookmarked=True,
        )
        analytics = mock.Mock()
        analytics.execute_ch_query.return_value = mock.Mock(
            data=[{"any_id": raw_id, "survivor_id": survivor_id}]
        )

        bookmark_filter = TraceSessionView._build_bookmark_filter(
            True, [str(observe_project.id)], analytics=analytics
        )

        assert bookmark_filter["filter_config"]["filter_op"] == "in"
        assert bookmark_filter["filter_config"]["filter_value"] == [survivor_id]
        sql = analytics.execute_ch_query.call_args.args[0]
        assert "trace_session_id_remap" in sql
        assert "WHERE any_id IN %(ids)s" in sql

    def test_retrieve_clickhouse_scans_spans_scoped_to_session_group(
        self, observe_project
    ):
        """A by-id session-detail retrieve scans spans scoped to the session
        group (``trace_session_id IN session_group_ids``), not clipped to the
        request's created_at window — the detail view shows the whole session.
        """
        requested_id = str(uuid.uuid4())
        captured_span_scan_params = []
        analytics = mock.Mock()

        def execute_ch_query(query, params, timeout_ms):
            # No aliases: the requested ID stands alone.
            if "FROM trace_session_id_remap" in query:
                return mock.Mock(data=[])
            if "FROM spans" in query and (
                "count(DISTINCT trace_id)" in query or "GROUP BY trace_id" in query
            ):
                # Both span scans are scoped to the session group
                # (partition/bloom-pruned by the id set), not the request's
                # created_at window — the detail view shows the whole session.
                # NB: we pin the positive scoping only. We deliberately do NOT
                # assert the *absence* of a time bound: `spans` is partitioned
                # by month, so a future fix that re-adds a date bound for
                # partition pruning (cf. TH-6237's 3.6 GiB OOM) must not be
                # forced red by this test.
                assert "trace_session_id IN %(session_group_ids)s" in query
                captured_span_scan_params.append(params)
                if "count(DISTINCT trace_id)" in query:
                    return mock.Mock(
                        data=[
                            {
                                "session_start": None,
                                "session_end": None,
                                "total_cost": 0,
                                "total_tokens": 0,
                                "total_traces": 0,
                                "end_user_id": "",
                            }
                        ]
                    )
                return mock.Mock(data=[])
            raise AssertionError(f"unexpected ClickHouse query: {query}")

        analytics.execute_ch_query.side_effect = execute_ch_query

        query_data = {
            "page_number": 0,
            "page_size": 10,
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [
                            "2026-01-01T00:00:00Z",
                            "2026-01-31T23:59:59Z",
                        ],
                    },
                }
            ],
        }

        with mock.patch(
            "tracer.views.trace_session.get_session_navigation",
            return_value=(None, None),
        ):
            response = TraceSessionView()._retrieve_clickhouse(
                mock.Mock(),
                requested_id,
                observe_project.id,
                analytics,
                query_data,
            )

        assert response.status_code == status.HTTP_200_OK
        # Both the session-aggregate and the paginated-trace span scans ran.
        assert len(captured_span_scan_params) == 2
        for params in captured_span_scan_params:
            assert params["session_group_ids"] == (requested_id,)

    def test_overlay_write_composes_with_slice_2a_name_read(
        self, auth_client, observe_project, trace_session
    ):
        """End-to-end: the 2b rename surfaces through slice 2a's name COALESCE.

        ``_fetch_session_names`` resolves ``external_session_id`` from CH FIRST
        (``resolve_external_session_ids``, which re-raises on error and is
        unreachable from host pytest), THEN overlays ``display_name``. We mock the
        CH half to ``{}`` and assert the PG overlay override wins:
        ``COALESCE(overlay.display_name, external)`` → the new label.
        """
        sid = str(trace_session.id)
        proj_ids = [str(observe_project.id)]

        response = auth_client.patch(
            f"/tracer/trace-session/{trace_session.id}/",
            {"name": "renamed-via-2b"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        with mock.patch(
            "tracer.services.clickhouse.v2.trace_session_dict_reader."
            "resolve_external_session_ids",
            return_value={},
        ):
            name_map = TraceSessionView._fetch_session_names([sid], proj_ids)

        assert name_map[sid] == "renamed-via-2b"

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

    def test_delete_ch_only_session_returns_204(self, auth_client, observe_project):
        session_id = uuid.uuid4()
        assert not TraceSession.objects.filter(id=session_id).exists()

        with (
            mock.patch(
                "tracer.views.trace_session._resolve_ch_session_fields",
                return_value={
                    "project_id": observe_project.id,
                    "external_session_id": "ext-session-1",
                    "first_seen": timezone.now(),
                    "bookmarked": False,
                    "display_name": None,
                },
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.curated_writer._get_client"
            ) as mock_ch_client,
        ):
            mock_ch_client.return_value = mock.Mock()
            response = auth_client.delete(
                f"/tracer/trace-session/{session_id}/",
            )

        assert response.status_code == status.HTTP_204_NO_CONTENT

    def test_delete_ch_only_session_removes_overlay(self, auth_client, observe_project):
        session_id = uuid.uuid4()
        TraceSessionOverlay.objects.create(
            trace_session_id=session_id,
            project_id=observe_project.id,
            bookmarked=True,
            display_name="bookmarked-session",
        )

        with (
            mock.patch(
                "tracer.views.trace_session._resolve_ch_session_fields",
                return_value={
                    "project_id": observe_project.id,
                    "external_session_id": "ext-session-1",
                    "first_seen": timezone.now(),
                    "bookmarked": True,
                    "display_name": "bookmarked-session",
                },
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.curated_writer._get_client"
            ) as mock_ch_client,
        ):
            mock_ch_client.return_value = mock.Mock()
            response = auth_client.delete(
                f"/tracer/trace-session/{session_id}/",
            )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not TraceSessionOverlay.objects.filter(
            trace_session_id=session_id
        ).exists()

    def test_delete_ch_only_session_inserts_deletion_marker(
        self, auth_client, observe_project
    ):
        session_id = uuid.uuid4()

        with (
            mock.patch(
                "tracer.views.trace_session._resolve_ch_session_fields",
                return_value={
                    "project_id": observe_project.id,
                    "external_session_id": "ext-session-1",
                    "first_seen": timezone.now(),
                    "bookmarked": False,
                    "display_name": None,
                },
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.curated_writer._get_client"
            ) as mock_ch_client,
        ):
            ch_client = mock.Mock()
            mock_ch_client.return_value = ch_client
            auth_client.delete(f"/tracer/trace-session/{session_id}/")

        ch_client.insert.assert_called_once()
        call_args = ch_client.insert.call_args
        assert call_args.args[0] == "trace_sessions"
        row = call_args.args[1][0]
        is_deleted_col_idx = 5
        assert row[is_deleted_col_idx] == 1

    def test_delete_ch_only_session_retires_its_collector_spans(
        self, auth_client, observe_project
    ):
        """The list, count and export aggregate live spans, so the
        delete must tombstone the session's collector traces (keyed by the
        survivor id), as the public thread delete does."""
        session_id = uuid.uuid4()
        survivor_id = str(uuid.uuid4())

        with (
            mock.patch(
                "tracer.views.trace_session._resolve_ch_session_fields",
                return_value={
                    "project_id": observe_project.id,
                    "canonical_session_id": survivor_id,
                    "external_session_id": "ext-session-1",
                    "first_seen": timezone.now(),
                    "bookmarked": False,
                    "display_name": None,
                },
            ),
            mock.patch(
                "tracer.services.clickhouse.v2.curated_writer._get_client"
            ) as mock_ch_client,
            mock.patch(
                "tracer.services.clickhouse.v2.span_writer."
                "retire_session_spans_on_commit"
            ) as retire,
        ):
            mock_ch_client.return_value = mock.Mock()
            response = auth_client.delete(f"/tracer/trace-session/{session_id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        retire.assert_called_once_with(observe_project.id, [survivor_id])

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


@pytest.mark.benchmark
class TestSessionListLatency:
    """Wall-time benchmarks for /tracer/trace-session/list_sessions/.

    These tests hit the real ClickHouse instance and measure end-to-end
    latency for common filter combinations. They skip automatically when
    CH is not reachable.

    Run with: pytest -m benchmark futureagi/tracer/tests/test_trace_session.py -v
    """

    @staticmethod
    def _ch_available():
        try:
            from tracer.services.clickhouse.client import (
                ClickHouseClient,
                is_clickhouse_enabled,
            )

            if not is_clickhouse_enabled():
                return False
            client = ClickHouseClient()
            client.execute_read("SELECT 1", {})
            return True
        except Exception:
            return False

    @staticmethod
    def _get_test_project_id():
        from tracer.services.clickhouse.client import ClickHouseClient

        client = ClickHouseClient()
        rows, _, _ = client.execute_read(
            "SELECT toString(project_id), count() AS n "
            "FROM spans WHERE is_deleted = 0 "
            "GROUP BY project_id ORDER BY n DESC LIMIT 1",
            {},
        )
        if rows:
            return (
                rows[0][0]
                if isinstance(rows[0], (list, tuple))
                else rows[0].get("project_id")
            )
        return None

    @pytest.fixture(autouse=True)
    def skip_if_no_ch(self):
        if not self._ch_available():
            pytest.skip("ClickHouse not reachable for benchmark")
        self.project_id = self._get_test_project_id()
        if not self.project_id:
            pytest.skip("No spans data in ClickHouse for benchmark")

    @pytest.fixture(autouse=True)
    def seed_benchmark_spans(self, skip_if_no_ch):
        """Seed 1000 sessions × 5 spans = 5000 spans, 30-day spread, 200 end_users."""
        from datetime import timedelta

        from tracer.services.clickhouse.client import ClickHouseClient

        client = ClickHouseClient()
        rows, _, _ = client.execute_read(
            "SELECT count() FROM spans WHERE is_deleted = 0 "
            "AND project_id = %(pid)s "
            "AND trace_session_id IS NOT NULL "
            "AND (parent_span_id IS NULL OR parent_span_id = '')",
            {"pid": self.project_id},
        )
        row_count = (
            rows[0][0]
            if rows and isinstance(rows[0], (list, tuple))
            else (rows[0].get("count()", 0) if rows else 0)
        )

        eu_rows, _, _ = client.execute_read(
            "SELECT count() FROM end_users WHERE project_id = %(pid)s AND is_deleted = 0",
            {"pid": self.project_id},
        )
        eu_count = (
            eu_rows[0][0]
            if eu_rows and isinstance(eu_rows[0], (list, tuple))
            else (eu_rows[0].get("count()", 0) if eu_rows else 0)
        )

        if row_count >= 1000 and eu_count >= 100:
            return

        now = (
            datetime.now(timezone.utc)
            if hasattr(timezone, "utc")
            else datetime.utcnow()
        )
        import os

        import clickhouse_connect
        from django.conf import settings

        ch_settings = getattr(settings, "CLICKHOUSE", {})
        ch = clickhouse_connect.get_client(
            host=ch_settings.get("CH_HOST", "localhost"),
            port=int(os.environ.get("CH_HTTP_PORT", 8123)),
            username=ch_settings.get("CH_USERNAME", "default"),
            password=ch_settings.get("CH_PASSWORD", "") or "",
            database=ch_settings.get("CH_DATABASE", "test_tfc"),
        )

        num_sessions = 1000
        spans_per_session = 5
        session_ids = [str(uuid.uuid4()) for _ in range(num_sessions)]
        end_user_ids = [str(uuid.uuid4()) for _ in range(200)]

        batch_values = []
        for s_idx, sid in enumerate(session_ids):
            trace_id = str(uuid.uuid4())
            session_start = now - timedelta(days=s_idx % 30, hours=s_idx % 24)

            for sp_idx in range(spans_per_session):
                span_id = f"bench_{uuid.uuid4().hex[:16]}"
                start = session_start + timedelta(seconds=sp_idx * 3)
                end = start + timedelta(seconds=2)
                is_root = sp_idx == 0
                euid = end_user_ids[s_idx % len(end_user_ids)]

                batch_values.append(
                    f"('{span_id}', '{trace_id}', '{self.project_id}', '{sid}', "
                    f"'{euid}', 'llm', "
                    f"'{start.strftime('%Y-%m-%d %H:%M:%S')}', "
                    f"'{end.strftime('%Y-%m-%d %H:%M:%S')}', "
                    f"{100 + sp_idx * 50}, {0.001 * (sp_idx + 1)}, "
                    f"{10 * (sp_idx + 1)}, {5 * (sp_idx + 1)}, {5 * (sp_idx + 1)}, "
                    f"'{'ERROR' if s_idx % 20 == 0 else 'OK'}', 0, "
                    f"{'NULL' if is_root else repr(span_id + '_parent')}, "
                    f"'bench_span_{s_idx}_{sp_idx}', "
                    f"'hello session {s_idx}', 'response {s_idx}')"
                )

                if len(batch_values) >= 500:
                    ch.command(
                        "INSERT INTO spans "
                        "(id, trace_id, project_id, trace_session_id, end_user_id, "
                        "observation_type, start_time, end_time, latency_ms, cost, "
                        "total_tokens, prompt_tokens, completion_tokens, status, "
                        "is_deleted, parent_span_id, name, input, output) VALUES "
                        + ", ".join(batch_values)
                    )
                    batch_values = []

        if batch_values:
            ch.command(
                "INSERT INTO spans "
                "(id, trace_id, project_id, trace_session_id, end_user_id, "
                "observation_type, start_time, end_time, latency_ms, cost, "
                "total_tokens, prompt_tokens, completion_tokens, status, "
                "is_deleted, parent_span_id, name, input, output) VALUES "
                + ", ".join(batch_values)
            )

        org_id = "00000000-0000-0000-0000-000000000001"
        eu_values = []
        for i, euid in enumerate(end_user_ids):
            eu_values.append(
                f"('{self.project_id}', '{euid}', '{org_id}', "
                f"'bench_user_{i}', 'email', '', '{{}}', "
                f"'{now.strftime('%Y-%m-%d %H:%M:%S')}', "
                f"'{now.strftime('%Y-%m-%d %H:%M:%S')}', 0)"
            )
        ch.command(
            "INSERT INTO end_users "
            "(project_id, end_user_id, organization_id, user_id, "
            "user_id_type, user_id_hash, metadata, first_seen, version, is_deleted) "
            "VALUES " + ", ".join(eu_values)
        )

    def _run_session_list_query(
        self, filters, project_id=None, sort_params=None, page_number=0, page_size=30
    ):
        import time

        from tracer.services.clickhouse.query_service import AnalyticsQueryService
        from tracer.services.clickhouse.v2.dispatch import get_query_builder_class

        _Cls = get_query_builder_class("SESSION_LIST")
        builder = _Cls(
            project_id=project_id or self.project_id,
            page_number=page_number,
            page_size=page_size,
            filters=filters,
            sort_params=sort_params or [],
        )
        analytics = AnalyticsQueryService()
        query, params = builder.build()

        t0 = time.time()
        result = analytics.execute_ch_query(query, params, timeout_ms=15000)
        main_ms = (time.time() - t0) * 1000

        session_ids = [str(row.get("session_id", "")) for row in result.data[:30]]

        enrichment_ms = 0
        if session_ids:
            from concurrent.futures import ThreadPoolExecutor

            def _hydrate():
                hq, hp = builder.build_page_hydration_query(session_ids)
                if hq:
                    analytics.execute_ch_query(hq, hp, timeout_ms=10000)

            t1 = time.time()
            with ThreadPoolExecutor(max_workers=3) as pool:
                pool.submit(_hydrate)
            enrichment_ms = (time.time() - t1) * 1000

        return main_ms, enrichment_ms, len(session_ids)

    def test_latency_with_project_id_and_time_filter(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(filters)
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] project_id + time: main={main_ms:.0f}ms enrich={enrich_ms:.0f}ms total={total:.0f}ms sessions={count}"
        )
        assert count >= 30, (
            f"Benchmark should find seeded sessions (got {count}, expected >=30)"
        )
        assert total < 3000, (
            f"Session list with project_id took {total:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_with_project_id_and_cost_filter(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            },
            {
                "column_id": "total_cost",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 0,
                },
            },
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(filters)
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] project_id + time + cost>0: main={main_ms:.0f}ms enrich={enrich_ms:.0f}ms total={total:.0f}ms sessions={count}"
        )
        assert total < 3000, (
            f"Session list with cost filter took {total:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_without_project_id(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(
            filters, project_id=None
        )
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] no project_id + time: main={main_ms:.0f}ms enrich={enrich_ms:.0f}ms total={total:.0f}ms sessions={count}"
        )
        assert total < 3000, (
            f"Session list without project_id took {total:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_with_sort_by_duration(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(
            filters, sort_params=[{"column_id": "duration", "direction": "desc"}]
        )
        total = main_ms + enrich_ms
        print(f"\n  [BENCHMARK] sort by duration DESC: {total:.0f}ms sessions={count}")
        assert total < 2000, (
            f"Session list sorted by duration took {total:.0f}ms (threshold: 2000ms)"
        )

    def test_latency_with_tokens_having_filter(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            },
            {
                "column_id": "total_tokens",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 0,
                },
            },
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(filters)
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] tokens>0 HAVING: main={main_ms:.0f}ms enrich={enrich_ms:.0f}ms total={total:.0f}ms sessions={count}"
        )
        assert total < 3000, (
            f"Session list with tokens HAVING took {total:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_with_traces_count_filter(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            },
            {
                "column_id": "traces_count",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than_or_equal",
                    "filter_value": 1,
                },
            },
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(filters)
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] traces_count>=1 HAVING: main={main_ms:.0f}ms enrich={enrich_ms:.0f}ms total={total:.0f}ms sessions={count}"
        )
        assert total < 3000, (
            f"Session list with traces_count HAVING took {total:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_sort_by_cost_asc(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(
            filters, sort_params=[{"column_id": "total_cost", "direction": "asc"}]
        )
        total = main_ms + enrich_ms
        print(f"\n  [BENCHMARK] sort by cost ASC: {total:.0f}ms sessions={count}")
        assert total < 2000, (
            f"Session list sorted by cost took {total:.0f}ms (threshold: 2000ms)"
        )

    def test_latency_narrow_time_range_24h(self):
        from datetime import timedelta

        now = datetime.utcnow()
        start = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        end = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [start, end],
                },
            }
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(filters)
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] 24h window: main={main_ms:.0f}ms enrich={enrich_ms:.0f}ms total={total:.0f}ms sessions={count}"
        )
        assert total < 1500, (
            f"Session list with 24h window took {total:.0f}ms (threshold: 1500ms)"
        )

    def test_latency_combined_filters_and_sort(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            },
            {
                "column_id": "total_tokens",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 5,
                },
            },
            {
                "column_id": "total_cost",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 0,
                },
            },
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(
            filters, sort_params=[{"column_id": "duration", "direction": "desc"}]
        )
        total = main_ms + enrich_ms
        print(
            f"\n  [BENCHMARK] tokens+cost+sort_duration: {total:.0f}ms sessions={count}"
        )
        assert total < 3000, (
            f"Combined filters + sort took {total:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_page_2(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        main_ms, enrich_ms, count = self._run_session_list_query(
            filters, page_number=1, page_size=10
        )
        total = main_ms + enrich_ms
        print(f"\n  [BENCHMARK] page 2 (offset 10): {total:.0f}ms sessions={count}")
        assert total < 2000, (
            f"Session list page 2 took {total:.0f}ms (threshold: 2000ms)"
        )


@pytest.mark.benchmark
class TestUserListLatency:
    @staticmethod
    def _ch_available():
        try:
            from tracer.services.clickhouse.client import (
                ClickHouseClient,
                is_clickhouse_enabled,
            )

            if not is_clickhouse_enabled():
                return False
            client = ClickHouseClient()
            client.execute_read("SELECT 1", {})
            return True
        except Exception:
            return False

    @staticmethod
    def _get_test_project_id():
        from tracer.services.clickhouse.client import ClickHouseClient

        client = ClickHouseClient()
        rows, _, _ = client.execute_read(
            "SELECT toString(project_id), count() AS n "
            "FROM spans WHERE is_deleted = 0 "
            "AND end_user_id IS NOT NULL "
            "GROUP BY project_id ORDER BY n DESC LIMIT 1",
            {},
        )
        if rows:
            return (
                rows[0][0]
                if isinstance(rows[0], (list, tuple))
                else rows[0].get("project_id")
            )
        return None

    @pytest.fixture(autouse=True)
    def skip_if_no_ch(self):
        if not self._ch_available():
            pytest.skip("ClickHouse not reachable for benchmark")
        self.project_id = self._get_test_project_id()
        if not self.project_id:
            pytest.skip("No spans with end_user_id in ClickHouse for benchmark")

    def _run_user_list_query(self, filters, sort_params=None):
        import time

        from tracer.services.clickhouse.query_service import AnalyticsQueryService
        from tracer.services.clickhouse.v2.query_builders.user_list import (
            UserListQueryBuilderV2,
        )

        builder = UserListQueryBuilderV2(
            organization_id="00000000-0000-0000-0000-000000000001",
            project_ids=[self.project_id],
            filters=filters,
            sort_params=sort_params or [],
            limit=30,
            offset=0,
        )
        analytics = AnalyticsQueryService()
        query, params = builder.build()

        t0 = time.time()
        result = analytics.execute_ch_query(query, params, timeout_ms=15000)
        total_ms = (time.time() - t0) * 1000

        return total_ms, len(result.data)

    def test_latency_default_time_range(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        ms, count = self._run_user_list_query(filters)
        print(f"\n  [BENCHMARK] users default: {ms:.0f}ms users={count}")
        assert count > 0, f"Expected users, got {count}"
        assert ms < 3000, f"User list took {ms:.0f}ms (threshold: 3000ms)"

    def test_latency_sort_by_cost(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        ms, count = self._run_user_list_query(
            filters, sort_params=[{"column_id": "total_cost", "direction": "desc"}]
        )
        print(f"\n  [BENCHMARK] users sort by cost: {ms:.0f}ms users={count}")
        assert ms < 3000, (
            f"User list sorted by cost took {ms:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_sort_by_tokens(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        ms, count = self._run_user_list_query(
            filters, sort_params=[{"column_id": "total_tokens", "direction": "desc"}]
        )
        print(f"\n  [BENCHMARK] users sort by tokens: {ms:.0f}ms users={count}")
        assert ms < 3000, (
            f"User list sorted by tokens took {ms:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_sort_by_trace_count(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        ms, count = self._run_user_list_query(
            filters, sort_params=[{"column_id": "trace_count", "direction": "desc"}]
        )
        print(f"\n  [BENCHMARK] users sort by trace_count: {ms:.0f}ms users={count}")
        assert ms < 3000, (
            f"User list sorted by trace_count took {ms:.0f}ms (threshold: 3000ms)"
        )

    def test_latency_narrow_24h_window(self):
        from datetime import timedelta

        now = datetime.utcnow()
        start = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        end = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [start, end],
                },
            }
        ]
        ms, count = self._run_user_list_query(filters)
        print(f"\n  [BENCHMARK] users 24h window: {ms:.0f}ms users={count}")
        assert ms < 2000, f"User list 24h took {ms:.0f}ms (threshold: 2000ms)"

    def test_latency_page_2(self):
        import time

        from tracer.services.clickhouse.query_service import AnalyticsQueryService
        from tracer.services.clickhouse.v2.query_builders.user_list import (
            UserListQueryBuilderV2,
        )

        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-01-01T00:00:00.000Z",
                        "2026-12-31T23:59:59.000Z",
                    ],
                },
            }
        ]
        builder = UserListQueryBuilderV2(
            organization_id="00000000-0000-0000-0000-000000000001",
            project_ids=[self.project_id],
            filters=filters,
            sort_params=[],
            limit=10,
            offset=10,
        )
        analytics = AnalyticsQueryService()
        query, params = builder.build()

        t0 = time.time()
        result = analytics.execute_ch_query(query, params, timeout_ms=15000)
        ms = (time.time() - t0) * 1000
        print(f"\n  [BENCHMARK] users page 2: {ms:.0f}ms users={len(result.data)}")
        assert ms < 3000, f"User list page 2 took {ms:.0f}ms (threshold: 3000ms)"

    def test_latency_wide_6_month_range(self):
        filters = [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2025-12-01T00:00:00.000Z",
                        "2026-06-30T23:59:59.000Z",
                    ],
                },
            }
        ]
        ms, count = self._run_user_list_query(filters)
        print(f"\n  [BENCHMARK] users 6-month range: {ms:.0f}ms users={count}")
        assert ms < 5000, f"User list 6-month took {ms:.0f}ms (threshold: 5000ms)"
