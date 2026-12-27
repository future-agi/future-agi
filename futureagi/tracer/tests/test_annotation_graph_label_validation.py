"""Regression tests for ANNOTATION graph label validation across views and readers."""

from __future__ import annotations

from contextlib import nullcontext
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.core.exceptions import ObjectDoesNotExist

from tracer.services.clickhouse import exact_graph_reads, graph_dispatch
from tracer.services.clickhouse.exact_graph_reads import (
    AnnotationLabelNotAvailableError,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
VALID_LABEL_ID = "22222222-2222-4222-8222-222222222222"
UNKNOWN_LABEL_ID = "33333333-3333-4333-8333-333333333333"
ORG_ID = "44444444-4444-4444-8444-444444444444"


def _complete_annotation_graph(metric_name: str = VALID_LABEL_ID) -> dict:
    return {
        "metric_name": metric_name,
        "name": "Quality",
        "data": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "query_exact": True,
        "query_provenance": "exact_snapshot",
    }


@pytest.mark.unit
@pytest.mark.parametrize("bad_id", ["", "not-a-uuid", "12345", "null"])
def test_read_exact_annotation_graph_rejects_non_uuid_before_postgres(
    monkeypatch, bad_id
):
    pg_called = []

    def unexpected_labels(_project_id):
        pg_called.append(_project_id)
        raise AssertionError("Postgres should not be queried for a non-UUID label id")

    monkeypatch.setattr(
        exact_graph_reads, "get_annotation_labels_for_project", unexpected_labels
    )

    with pytest.raises(
        AnnotationLabelNotAvailableError,
        match="Annotation label is not available for this project",
    ):
        exact_graph_reads.read_exact_annotation_graph(
            analytics=MagicMock(),
            project_id=PROJECT_ID,
            filters=[],
            interval="day",
            req_data_config={"id": bad_id, "type": "ANNOTATION"},
            observe_type="trace",
        )

    assert pg_called == []


@pytest.mark.unit
def test_read_exact_annotation_graph_maps_missing_label_to_typed_error(monkeypatch):
    class _MissingLabelQuerySet:
        def get(self, **_kwargs):
            raise ObjectDoesNotExist("AnnotationsLabels matching query does not exist.")

    monkeypatch.setattr(
        exact_graph_reads,
        "application_postgres_reads",
        lambda **_kwargs: nullcontext(),
    )
    monkeypatch.setattr(
        exact_graph_reads,
        "get_annotation_labels_for_project",
        lambda _project_id: _MissingLabelQuerySet(),
    )

    with pytest.raises(
        AnnotationLabelNotAvailableError,
        match="Annotation label is not available for this project",
    ):
        exact_graph_reads.read_exact_annotation_graph(
            analytics=MagicMock(),
            project_id=PROJECT_ID,
            filters=[],
            interval="day",
            req_data_config={"id": UNKNOWN_LABEL_ID, "type": "ANNOTATION"},
            observe_type="trace",
        )


@pytest.mark.unit
@pytest.mark.parametrize("bad_id", ["", "not-a-uuid"])
def test_fetch_annotation_graph_ch_rejects_non_uuid_before_raw_log_cost_gate(
    monkeypatch, bad_id
):
    cost_gate_called = []

    def unexpected_cost_gate(**_kwargs):
        cost_gate_called.append(True)
        raise AssertionError("Cost gate should not run for a non-UUID label id")

    monkeypatch.setattr(
        graph_dispatch, "_affordable_raw_log_membership_read", unexpected_cost_gate
    )

    with pytest.raises(
        AnnotationLabelNotAvailableError,
        match="Annotation label is not available for this project",
    ):
        graph_dispatch.fetch_annotation_graph_ch(
            analytics=MagicMock(),
            project_id=PROJECT_ID,
            filters=[],
            interval="day",
            req_data_config={"id": bad_id, "type": "ANNOTATION"},
            observe_type="trace",
        )

    assert cost_gate_called == []


def _call_trace_or_span_graph(
    monkeypatch,
    view_kind: str,
    *,
    label_id: str,
    label_exists: bool,
    observe_type: str = "trace",
    simulation_filter: str | None = None,
    fetch_side_effect=None,
):
    project = SimpleNamespace(
        id=PROJECT_ID,
        organization_id=ORG_ID,
        trace_type="observe",
    )
    if view_kind == "trace":
        from tracer.views import trace as graph_view

        project_scope = MagicMock()
        project_scope.filter.return_value.first.return_value = project
        monkeypatch.setattr(
            graph_view, "_project_queryset_for_request", lambda _request: project_scope
        )
        view_cls = graph_view.TraceView
    else:
        from tracer.views import observation_span as graph_view

        monkeypatch.setattr(
            graph_view.Project.objects, "get", lambda *_args, **_kwargs: project
        )
        monkeypatch.setattr(
            graph_view,
            "_project_workspace_scope_q",
            lambda *_args, **_kwargs: object(),
        )
        monkeypatch.setattr(
            graph_view,
            "_get_request_organization",
            lambda _request: object(),
        )
        view_cls = graph_view.ObservationSpanView
    monkeypatch.setattr(
        graph_view,
        "graph_action_postgres_budget",
        lambda _deadline: nullcontext(),
    )
    monkeypatch.setattr(graph_view, "graph_execution_filters", lambda filters: filters)
    monkeypatch.setattr(graph_view, "graph_query_evidence", lambda **_kwargs: {})
    monkeypatch.setattr(
        graph_view,
        "validate_property_graph_namespace",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        graph_view,
        "bind_request_my_annotations_principal",
        lambda _request, value: value,
    )
    monkeypatch.setattr(graph_view, "V2AnalyticsQueryService", MagicMock)

    label_lookups = []
    label_scope = MagicMock()
    label_scope.filter.return_value.exists.return_value = label_exists

    def fake_labels(project_id):
        label_lookups.append(project_id)
        return label_scope

    monkeypatch.setattr(graph_view, "get_annotation_labels_for_project", fake_labels)

    dispatched = []

    def fake_fetch(**kwargs):
        dispatched.append(kwargs)
        if fetch_side_effect is not None:
            raise fetch_side_effect
        return _complete_annotation_graph(label_id)

    monkeypatch.setattr(graph_view, "fetch_annotation_graph_ch", fake_fetch)

    body = {
        "project_id": PROJECT_ID,
        "filters": [],
        "property": "average",
        "interval": "day",
        "req_data_config": {"id": label_id, "type": "ANNOTATION"},
    }
    if view_kind == "trace":
        body["observe_type"] = observe_type
        if simulation_filter is not None:
            body["simulation_filter"] = simulation_filter

    request = SimpleNamespace(
        validated_query_data={"allow_sampled": False},
        validated_data=body,
        workspace=None,
    )
    view = view_cls()
    view.request = request
    response = unwrap(view_cls.get_graph_methods)(view, request)
    return response, label_lookups, dispatched


@pytest.mark.unit
@pytest.mark.parametrize("view_kind", ["trace", "span"])
@pytest.mark.parametrize("bad_id", ["", "not-a-uuid", "123"])
def test_graph_views_return_400_for_non_uuid_annotation_label(
    monkeypatch, view_kind, bad_id
):
    response, label_lookups, dispatched = _call_trace_or_span_graph(
        monkeypatch,
        view_kind,
        label_id=bad_id,
        label_exists=True,
    )

    assert response.status_code == 400
    assert "Annotation label is not available for this project" in str(response.data)
    assert label_lookups == []
    assert dispatched == []


@pytest.mark.unit
@pytest.mark.parametrize("view_kind", ["trace", "span"])
def test_graph_views_return_400_for_unknown_or_deleted_annotation_label(
    monkeypatch, view_kind
):
    response, label_lookups, dispatched = _call_trace_or_span_graph(
        monkeypatch,
        view_kind,
        label_id=UNKNOWN_LABEL_ID,
        label_exists=False,
    )

    assert response.status_code == 400
    assert "Annotation label is not available for this project" in str(response.data)
    assert label_lookups == [PROJECT_ID]
    assert dispatched == []


@pytest.mark.unit
def test_trace_graph_voice_raw_log_path_returns_400_for_unknown_annotation_label(
    monkeypatch,
):
    response, label_lookups, dispatched = _call_trace_or_span_graph(
        monkeypatch,
        "trace",
        label_id=UNKNOWN_LABEL_ID,
        label_exists=False,
        observe_type="voice",
        simulation_filter="exclude",
    )

    assert response.status_code == 400
    assert "Annotation label is not available for this project" in str(response.data)
    assert label_lookups == [PROJECT_ID]
    assert dispatched == []


@pytest.mark.unit
@pytest.mark.parametrize("view_kind", ["trace", "span"])
def test_graph_views_map_reader_annotation_label_error_to_400(monkeypatch, view_kind):
    response, _label_lookups, dispatched = _call_trace_or_span_graph(
        monkeypatch,
        view_kind,
        label_id=VALID_LABEL_ID,
        label_exists=True,
        fetch_side_effect=AnnotationLabelNotAvailableError(
            "Annotation label is not available for this project"
        ),
    )

    assert response.status_code == 400
    assert "Annotation label is not available for this project" in str(response.data)
    assert len(dispatched) == 1


@pytest.mark.unit
@pytest.mark.parametrize("view_kind", ["trace", "span"])
def test_graph_views_succeed_for_valid_annotation_label(monkeypatch, view_kind):
    response, label_lookups, dispatched = _call_trace_or_span_graph(
        monkeypatch,
        view_kind,
        label_id=VALID_LABEL_ID,
        label_exists=True,
    )

    assert response.status_code == 200
    assert label_lookups == [PROJECT_ID]
    assert len(dispatched) == 1


@pytest.mark.unit
def test_session_graph_view_maps_annotation_label_error_to_400(monkeypatch):
    from tracer.views import trace_session as session_view

    project_scope = MagicMock()
    project_scope.get.return_value = SimpleNamespace(
        trace_type="observe", organization_id=ORG_ID
    )
    monkeypatch.setattr(
        session_view, "_project_queryset_for_request", lambda _request: project_scope
    )
    monkeypatch.setattr(session_view, "V2AnalyticsQueryService", MagicMock)
    monkeypatch.setattr(
        session_view, "graph_action_postgres_budget", lambda _deadline: nullcontext()
    )
    monkeypatch.setattr(
        session_view,
        "fetch_session_graph_ch",
        MagicMock(
            side_effect=AnnotationLabelNotAvailableError(
                "Annotation label is not available for this project"
            )
        ),
    )
    request = SimpleNamespace(
        validated_query_data={},
        validated_data={
            "project_id": PROJECT_ID,
            "filters": [],
            "interval": "day",
            "req_data_config": {"id": UNKNOWN_LABEL_ID, "type": "ANNOTATION"},
        },
    )
    view = session_view.TraceSessionView()
    view.request = request
    response = unwrap(session_view.TraceSessionView.get_session_graph_data)(
        view, request
    )

    assert response.status_code == 400
    assert "Annotation label is not available for this project" in str(response.data)


@pytest.mark.unit
def test_users_graph_view_maps_annotation_label_error_to_400(monkeypatch):
    from tracer.views import project as project_view

    monkeypatch.setattr(project_view, "V2AnalyticsQueryService", MagicMock)
    monkeypatch.setattr(
        project_view,
        "graph_action_postgres_budget",
        lambda _deadline: nullcontext(),
    )
    monkeypatch.setattr(
        project_view,
        "bind_request_my_annotations_principal",
        lambda _request, value: value,
    )
    monkeypatch.setattr(
        project_view,
        "fetch_annotation_graph_ch",
        MagicMock(
            side_effect=AnnotationLabelNotAvailableError(
                "Annotation label is not available for this project"
            )
        ),
    )
    view = project_view.ProjectView()
    monkeypatch.setattr(
        view,
        "_get_project_in_scope",
        lambda _project_id: SimpleNamespace(organization_id=ORG_ID),
    )
    request = SimpleNamespace(
        validated_query_data={},
        validated_data={
            "project_id": PROJECT_ID,
            "filters": [],
            "interval": "day",
            "property": "average",
            "req_data_config": {"id": UNKNOWN_LABEL_ID, "type": "ANNOTATION"},
        },
    )
    view.request = request
    response = unwrap(project_view.ProjectView.get_users_aggregate_graph_data)(
        view, request
    )

    assert response.status_code == 400
    assert "Annotation label is not available for this project" in str(response.data)
