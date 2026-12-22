"""Fail-closed authenticated request organization checks for monitor, project, and observation_span views."""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tfc.utils.base_viewset import no_rows_q
from tracer.views.monitor import UserAlertMonitorLogView, UserAlertMonitorView
from tracer.views.observation_span import (
    ObservationSpanView,
    _get_request_organization,
    _project_workspace_scope_q,
)
from tracer.views.project import ProjectView

pytestmark = pytest.mark.unit


def _unbound_request(**extra):
    attrs = {
        "organization": None,
        "workspace": None,
        "user": SimpleNamespace(
            id="user-1",
            is_authenticated=True,
            organization=SimpleNamespace(id="legacy-org"),
        ),
        "data": {},
        "query_params": {},
        "validated_data": {"id": "mon-1"},
    }
    attrs.update(extra)
    return SimpleNamespace(**attrs)


def test_monitor_views_ignore_legacy_user_organization():
    request = _unbound_request()

    monitor_view = UserAlertMonitorView()
    monitor_view.request = request
    assert monitor_view._current_organization() is None
    assert (
        inspect.unwrap(UserAlertMonitorView.create)(monitor_view, request).status_code
        == 403
    )
    assert (
        inspect.unwrap(UserAlertMonitorView.duplicate)(
            monitor_view, request
        ).status_code
        == 403
    )
    assert monitor_view.metric_options(request).status_code == 403
    assert (
        inspect.unwrap(UserAlertMonitorView.preview_graph)(
            monitor_view, request
        ).status_code
        == 403
    )

    log_view = UserAlertMonitorLogView()
    log_view.request = request
    assert log_view._current_organization() is None
    with patch(
        "tracer.views.monitor.UserAlertMonitor.objects.none",
        return_value="EMPTY_ALERTS",
    ) as mock_none:
        assert log_view._visible_alert_queryset() == "EMPTY_ALERTS"
        mock_none.assert_called_once()

    base_qs = MagicMock()
    base_qs.none.return_value = "EMPTY_LOGS"
    with patch(
        "rest_framework.viewsets.ModelViewSet.get_queryset", return_value=base_qs
    ):
        assert log_view.get_queryset() == "EMPTY_LOGS"


def test_project_view_fails_closed_without_request_organization():
    request = _unbound_request()
    view = ProjectView()
    view.request = request

    assert view._request_organization() is None
    with patch(
        "tracer.views.project.Project.no_workspace_objects.none",
        return_value="EMPTY_PROJECTS",
    ) as mock_none:
        assert view._project_scope_queryset() == "EMPTY_PROJECTS"
        mock_none.assert_called_once()

    serializer = MagicMock()
    serializer.is_valid.return_value = True
    serializer.validated_data = {"name": "proj-a", "trace_type": "observe"}
    with patch.object(view, "get_serializer", return_value=serializer):
        resp = view.create(request)
    assert resp.status_code == 403
    serializer.save.assert_not_called()


def test_observation_span_fails_closed_without_request_organization():
    request = _unbound_request(
        validated_data={
            "observation_span_id": "span-1",
            "annotation_values": {"lbl-1": "ok"},
        }
    )
    assert _get_request_organization(request) is None
    assert _project_workspace_scope_q(request) == no_rows_q()

    view = ObservationSpanView()
    view.request = request
    view.kwargs = {}

    base_qs = MagicMock()
    base_qs.none.return_value = "EMPTY_SPANS"
    with patch(
        "rest_framework.viewsets.ModelViewSet.get_queryset", return_value=base_qs
    ):
        assert view.get_queryset() == "EMPTY_SPANS"

    assert view.create_otel_span(request).status_code == 403
    assert (
        inspect.unwrap(ObservationSpanView.add_annotations)(view, request).status_code
        == 403
    )
