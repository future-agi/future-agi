"""Exact, fail-closed navigation over the direct-write ClickHouse lists."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import pytest

from tracer.selectors.trace_filter_reads import BoundedFilterNeighbors


def _complete_neighbors(rows):
    newer, current, older = rows
    return BoundedFilterNeighbors(
        newer=newer,
        current=current,
        older=older,
        complete=True,
        error_code=None,
        query_count=1,
        rows_scanned=len(rows),
    )


def _incomplete_neighbors(error_code):
    return BoundedFilterNeighbors(
        newer=None,
        current=None,
        older=None,
        complete=False,
        error_code=error_code,
        query_count=1,
        rows_scanned=0,
    )


def _ordered_rows(*, span=False):
    started = datetime(2026, 7, 31, tzinfo=UTC)
    rows = []
    for offset, label in enumerate(("newer", "current", "older")):
        row = {
            "trace_id": f"trace-{label}",
            "start_time": started - timedelta(seconds=offset),
        }
        if span:
            row.update(
                {
                    "project_id": "project-1",
                    "id": f"span-{label}",
                }
            )
        rows.append(row)
    return rows


@pytest.mark.unit
def test_observation_span_export_uses_bounded_list_page():
    from tracer.views.observation_span import ObservationSpanView

    request = SimpleNamespace(
        query_params={},
        validated_query_data={"project_id": "project-1", "filters": []},
        organization=SimpleNamespace(id="org-1"),
    )
    view = ObservationSpanView()
    view.request = request
    project = SimpleNamespace(name="project")
    project_queryset = MagicMock()
    project_queryset.first.return_value = project
    page = MagicMock(status_code=200)
    page.data = {"result": {"table": [], "metadata": {"has_more": False}}}

    with (
        patch(
            "tracer.views.observation_span.Project.objects.filter",
            return_value=project_queryset,
        ),
        patch.object(view, "list_spans_observe", return_value=page) as list_spans,
    ):
        response = view.get_spans_export_data.__wrapped__(view, request)

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    list_spans.assert_called_once_with(
        request,
        bounded_export=True,
        read_deadline=ANY,
        export_cursor=None,
    )


@pytest.mark.unit
def test_trace_export_uses_bounded_list_page():
    from tracer.views.trace import TraceView

    request = SimpleNamespace(
        query_params={},
        validated_query_data={"project_id": "project-1", "filters": []},
    )
    view = TraceView()
    view.request = request
    project = SimpleNamespace(name="project")
    project_queryset = MagicMock()
    project_queryset.filter.return_value.first.return_value = project
    page = MagicMock(status_code=200)
    page.data = {"result": {"table": [], "metadata": {"has_more": False}}}

    with (
        patch(
            "tracer.views.trace._project_queryset_for_request",
            return_value=project_queryset,
        ),
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=False),
        patch.object(view, "list_traces_of_session", return_value=page) as list_traces,
    ):
        response = view.get_trace_export_data.__wrapped__(view, request)

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    list_traces.assert_called_once_with(
        request,
        bounded_export=True,
        read_deadline=ANY,
    )
