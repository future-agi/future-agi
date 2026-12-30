"""Direct-write session analytics routing and latest-row contracts."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.services.trajectdb.query_builders.session_analytics import (
    SessionAnalyticsQueryBuilderV2,
)

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-1111-1111-111111111111"
SESSION_ID = "22222222-2222-2222-2222-222222222222"
USER_ID = "33333333-3333-3333-3333-333333333333"


def _assert_latest_direct_sql(query: str) -> None:
    assert "FROM spans" in query
    assert "argMax(is_deleted, _version)" in query
    assert "latest_is_deleted = 0" in query
    assert "_peerdb_" not in query
    assert "tracer_observation_span" not in query


WORKSPACE_ID = "55555555-5555-5555-5555-555555555555"
OTHER_PROJECT_ID = "66666666-6666-6666-6666-666666666666"


def _navigation_context(**changes):
    return {
        "project_id": None,
        "workspace_id": WORKSPACE_ID,
        "cursor_mode": True,
        "filters": [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": ["2026-07-01T00:00:00Z", "2026-08-01T00:00:00Z"],
                },
            }
        ],
        "sort_params": [],
        **changes,
    }


@pytest.fixture
def navigation_context_call():
    from tracer.utils.session import get_session_navigation

    org = SimpleNamespace(id=PROJECT_ID, pk=PROJECT_ID)
    request = SimpleNamespace(
        query_params={},
        organization=org,
        workspace=SimpleNamespace(pk=WORKSPACE_ID),
        user=SimpleNamespace(organization=org),
    )
    service = mock.MagicMock()
    service.execute_ch_query.return_value = SimpleNamespace(
        data=[
            {
                "session_id": session_id,
                "project_id": PROJECT_ID,
                "start_time": datetime(2026, 7, 3 - index),
                "session_start": datetime(2026, 7, 3 - index),
                "max_project_count": 1,
                "project_count": 1,
                "total_count": 2,
                "remaining_count": 2,
            }
            for index, session_id in enumerate((SESSION_ID, OTHER_PROJECT_ID))
        ]
    )
    projects = mock.MagicMock()
    projects.filter.return_value = projects
    projects.exclude.return_value = projects
    projects.values_list.return_value = [PROJECT_ID, OTHER_PROJECT_ID]
    with (
        mock.patch(
            "tracer.services.trajectdb.query_service.V2AnalyticsQueryService",
            return_value=service,
        ),
        mock.patch(
            "tracer.views.trace_session._project_queryset_for_request",
            return_value=projects,
        ),
        mock.patch("tracer.views.trace_session._bounded_session_list_postgres_reads"),
        mock.patch(
            "tracer.views.trace_session.EndUser.objects.filter"
        ) as display_users,
        mock.patch(
            "tracer.services.trajectdb.end_user_dict_reader.resolve_end_user_ids_by_user_id",
            return_value=[USER_ID],
        ) as users,
        mock.patch.object(
            SessionAnalyticsQueryBuilderV2,
            "build_session_navigation_query",
            side_effect=AssertionError("context cannot use legacy navigation"),
        ) as legacy,
        # The reads are mocked, so the wall deadline must not see a slow runner.
        mock.patch(
            "tracer.services.read_deadlines.time",
            SimpleNamespace(monotonic=lambda: 0.0),
        ),
        mock.patch("tracer.selectors.trace_filter_reads.monotonic", return_value=0.0),
    ):
        display_users.return_value.filter.return_value = display_users.return_value
        display_users.return_value.values.return_value.first.return_value = None

        def call(context, current=SESSION_ID):
            result = get_session_navigation(
                request, PROJECT_ID, current, query_data={"navigation_context": context}
            )
            legacy.assert_not_called()
            return result

        yield call, service, projects, users


def test_retrieve_serializer_accepts_json_context_without_stripping_filter_provenance():
    import json

    from django.http import QueryDict

    from tracer.serializers.trace_session import TraceSessionRetrieveQuerySerializer

    context = _navigation_context()
    data = QueryDict(mutable=True)
    data["navigation_context"] = json.dumps(context)
    serializer = TraceSessionRetrieveQuerySerializer(data=data)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["navigation_context"] == context


