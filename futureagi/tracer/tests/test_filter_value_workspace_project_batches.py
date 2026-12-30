"""Workspace-scale filter-value cursor coverage without an unbounded project list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from tracer.services.annotation_label_source import (
    AnnotationLabelScoresProjectPG,
)
from tracer.services.read_deadlines.attribute_cursor_state import (
    AttributeCursorSeenState,
)
from tracer.services.trajectdb import attribute_reads
from tracer.services.trajectdb.attribute_reads import (
    ATTRIBUTE_READ_MAX_PROJECTS,
)
from tracer.views import dashboard as dashboard_view

_REAL_RETAINED_WINDOW_START = attribute_reads.AttributeReadSelector.__dict__[
    "retained_window_start"
]


def _uuid(index: int) -> str:
    return str(UUID(int=index))


class _BoundedRows:
    def __init__(self, rows, slice_limits):
        self.rows = list(rows)
        self.slice_limits = slice_limits

    def __getitem__(self, item):
        if isinstance(item, slice):
            self.slice_limits.append(item.stop)
        return self.rows[item]

    def __iter__(self):
        return iter(self.rows)


class _ProjectQuery:
    """Small immutable QuerySet double with a shared mutable live-id source."""

    def __init__(self, live_ids, slice_limits, *, id_in=None, id_gt=None):
        self.live_ids = live_ids
        self.slice_limits = slice_limits
        self.id_in = None if id_in is None else set(id_in)
        self.id_gt = id_gt

    def _clone(self, *, id_in=None, id_gt=None):
        return _ProjectQuery(
            self.live_ids,
            self.slice_limits,
            id_in=self.id_in if id_in is None else id_in,
            id_gt=self.id_gt if id_gt is None else id_gt,
        )

    def filter(self, **kwargs):
        return self._clone(
            id_in=(
                {str(value) for value in kwargs["id__in"]}
                if "id__in" in kwargs
                else None
            ),
            id_gt=str(kwargs["id__gt"]) if "id__gt" in kwargs else None,
        )

    def order_by(self, *_args):
        return self

    def values_list(self, *_args, **_kwargs):
        rows = sorted(str(value) for value in self.live_ids)
        if self.id_in is not None:
            rows = [value for value in rows if value in self.id_in]
        if self.id_gt is not None:
            rows = [value for value in rows if value > self.id_gt]
        return _BoundedRows(rows, self.slice_limits)


def _request(params):
    organization = SimpleNamespace(pk=_uuid(10_001))
    workspace = SimpleNamespace(pk=_uuid(10_002), id=_uuid(10_002))
    return SimpleNamespace(
        validated_query_data=params,
        user=SimpleNamespace(pk=_uuid(10_003), organization=organization),
        organization=organization,
        workspace=workspace,
        auth=None,
    )


RETAINED_SPAN_AGE = timedelta(days=3)


def _install_scope_and_seen_state(monkeypatch, projects: _ProjectQuery):
    monkeypatch.setattr(
        dashboard_view,
        "project_queryset_for_request",
        lambda _request: projects._clone(),
    )
    # The span_system lane bounds a first workspace page at the retained
    # spans boundary (ClickHouse part metadata); keep these tests storage-free.
    monkeypatch.setattr(
        dashboard_view.AttributeReadSelector,
        "retained_window_start",
        lambda _self, _project_ids, *, window_end: window_end - RETAINED_SPAN_AGE,
    )
    monkeypatch.setattr(
        dashboard_view,
        "_run_filter_value_pg_read",
        lambda _deadline, read: read(),
    )

    def load_seen(reference, **_kwargs):
        return AttributeCursorSeenState(tuple(reference), state_id=None)

    def persist_seen(prior, appended, **_kwargs):
        return (*prior.digests, *tuple(appended))

    monkeypatch.setattr(
        dashboard_view,
        "load_attribute_cursor_seen_state",
        load_seen,
    )
    monkeypatch.setattr(
        dashboard_view,
        "persist_attribute_cursor_seen_state",
        persist_seen,
    )


def _invoke(params):
    return dashboard_view.DashboardViewSet.filter_values.__wrapped__(
        dashboard_view.DashboardViewSet(),
        _request(params),
    )


def _result(response):
    assert response.status_code == 200
    return response.data["result"]


@pytest.mark.unit
def test_workspace_annotators_deduplicate_across_project_batches(monkeypatch):
    project_ids = [_uuid(index) for index in range(1, 66)]
    slice_limits = []
    projects = _ProjectQuery(project_ids, slice_limits)
    _install_scope_and_seen_state(monkeypatch, projects)
    common_id = _uuid(20_001)
    later_id = _uuid(20_002)
    observed_batches = []

    def read_annotators(_self, batch, **_kwargs):
        observed_batches.append(tuple(batch))
        users = [{"id": common_id, "name": "Common", "email": ""}]
        if project_ids[-1] in batch:
            users.append({"id": later_id, "name": "Later", "email": ""})
        return users, False

    monkeypatch.setattr(
        AnnotationLabelScoresProjectPG,
        "annotator_page_for_projects",
        read_annotators,
    )
    params = {
        "metric_name": "annotator",
        "metric_type": "annotation_metric",
        "source": "traces",
        "project_ids": [],
        "search": "",
        "page_size": 10,
    }

    first = _result(_invoke(params))
    second = _result(_invoke({**params, "cursor": first["next_cursor"]}))

    assert [item["value"] for item in first["values"]] == [common_id]
    assert [item["value"] for item in second["values"]] == [later_id]
    assert [len(batch) for batch in observed_batches] == [64, 1]
    assert all(limit <= ATTRIBUTE_READ_MAX_PROJECTS + 1 for limit in slice_limits)


@pytest.mark.unit
def test_large_explicit_scope_authorizes_bounded_order_independent_batches(
    monkeypatch,
):
    requested = [_uuid(index) for index in range(1, 71)]
    foreign_id = requested[5]
    live_ids = [project_id for project_id in requested if project_id != foreign_id]
    slice_limits = []
    projects = _ProjectQuery(live_ids, slice_limits)
    _install_scope_and_seen_state(monkeypatch, projects)

    scope = dashboard_view._prepare_filter_value_project_scope(
        _request({}),
        list(reversed(requested)),
        deadline=SimpleNamespace(),
        cursor_token=None,
    )

    assert scope.mode == "explicit"
    assert len(scope.project_ids) == ATTRIBUTE_READ_MAX_PROJECTS - 1
    assert foreign_id not in scope.project_ids
    assert scope.has_later_projects is True
    assert scope.requested_project_ids == tuple(sorted(requested))
    assert all(limit <= ATTRIBUTE_READ_MAX_PROJECTS + 1 for limit in slice_limits)


class _FirstQuery:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def filter(self, *args, **kwargs):
        self.calls.append(("filter", args, kwargs))
        return self

    def select_related(self, *_args):
        return self

    def first(self):
        return self.result


class _ConditionalQuery:
    def __init__(self, resolver, calls, filters=None):
        self.resolver = resolver
        self.calls = calls
        self.filters = dict(filters or {})

    def filter(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return _ConditionalQuery(
            self.resolver,
            self.calls,
            {**self.filters, **kwargs},
        )

    def select_related(self, *_args):
        return self

    def first(self):
        return self.resolver(self.filters)


@pytest.mark.unit
def test_workspace_configured_eval_authorizes_target_beyond_first_batch(monkeypatch):
    project_ids = [_uuid(index) for index in range(1, 66)]
    slice_limits = []
    projects = _ProjectQuery(project_ids, slice_limits)
    _install_scope_and_seen_state(monkeypatch, projects)
    eval_template = SimpleNamespace(
        config={"output": "choices"},
        choices=["Later choice"],
    )
    eval_config = SimpleNamespace(
        project_id=project_ids[-1],
        eval_template=eval_template,
    )
    query = _FirstQuery(eval_config)
    monkeypatch.setattr(
        dashboard_view.CustomEvalConfig,
        "no_workspace_objects",
        query,
    )
    params = {
        "metric_name": _uuid(30_001),
        "metric_type": "eval_metric",
        "source": "traces",
        "project_ids": [],
        "search": "later",
        "page_size": 10,
    }

    result = _result(_invoke(params))

    assert result["values"] == [{"value": "Later choice", "label": "Later choice"}]
    assert result["query_complete"] is True
    assert any(
        kwargs.get("project__deleted") is False
        for name, _args, kwargs in query.calls
        if name == "filter"
    )


@pytest.mark.unit
def test_large_explicit_template_eval_reaches_config_in_later_project_batch(
    monkeypatch,
):
    requested = [_uuid(index) for index in range(1, 66)]
    later_project_id = requested[-1]
    slice_limits = []
    projects = _ProjectQuery([later_project_id], slice_limits)
    _install_scope_and_seen_state(monkeypatch, projects)
    template_id = _uuid(32_001)
    eval_template = SimpleNamespace(
        config={"output": "choices"},
        choices=["Later template choice"],
    )
    eval_config = SimpleNamespace(
        project_id=later_project_id,
        eval_template=eval_template,
    )
    query_calls = []

    def resolve(filters):
        if filters.get("id") == template_id:
            return None
        if filters.get("eval_template_id") != template_id:
            return None
        if later_project_id in {
            str(value) for value in filters.get("project_id__in", ())
        }:
            return eval_config
        return None

    monkeypatch.setattr(
        dashboard_view.CustomEvalConfig,
        "no_workspace_objects",
        _ConditionalQuery(resolve, query_calls),
    )
    params = {
        "metric_name": template_id,
        "metric_type": "eval_metric",
        "source": "traces",
        "project_ids": requested,
        "search": "later",
        "page_size": 10,
    }

    first = _result(_invoke(params))
    second = _result(_invoke({**params, "cursor": first["next_cursor"]}))

    assert first["values"] == []
    assert first["has_more"] is True
    assert second["values"] == [
        {"value": "Later template choice", "label": "Later template choice"}
    ]
    assert second["has_more"] is False
    template_batches = [
        kwargs["project_id__in"]
        for _args, kwargs in query_calls
        if kwargs.get("eval_template_id") == template_id and "project_id__in" in kwargs
    ]
    assert template_batches == [[later_project_id]]
    assert all(len(batch) <= ATTRIBUTE_READ_MAX_PROJECTS for batch in template_batches)


@pytest.mark.unit
def test_workspace_configured_annotation_authorizes_target_beyond_first_batch(
    monkeypatch,
):
    from model_hub.models.develop_annotations import AnnotationsLabels

    project_ids = [_uuid(index) for index in range(1, 66)]
    slice_limits = []
    projects = _ProjectQuery(project_ids, slice_limits)
    _install_scope_and_seen_state(monkeypatch, projects)
    label = SimpleNamespace(
        id=_uuid(31_001),
        project_id=project_ids[-1],
        type="star",
        settings={"no_of_stars": 2},
    )
    query = _FirstQuery(label)
    monkeypatch.setattr(
        AnnotationsLabels,
        "no_workspace_objects",
        query,
    )
    params = {
        "metric_name": str(label.id),
        "metric_type": "annotation_metric",
        "source": "traces",
        "project_ids": [],
        "search": "",
        "page_size": 10,
    }

    result = _result(_invoke(params))

    assert [option["value"] for option in result["values"]] == ["1", "2"]
    assert result["query_complete"] is True
    assert any(
        kwargs.get("deleted") is False
        for name, _args, kwargs in query.calls
        if name == "filter"
    )


@pytest.mark.unit
def test_workspace_categorical_annotation_uses_only_configured_values(monkeypatch):
    from model_hub.models.develop_annotations import AnnotationsLabels

    project_ids = [_uuid(index) for index in range(1, 66)]
    projects = _ProjectQuery(project_ids, [])
    _install_scope_and_seen_state(monkeypatch, projects)
    label = SimpleNamespace(
        id=_uuid(33_001),
        project_id=project_ids[-1],
        type="categorical",
        settings={"options": ["Configured", "Second"]},
    )
    monkeypatch.setattr(
        AnnotationsLabels,
        "no_workspace_objects",
        _FirstQuery(label),
    )
    monkeypatch.setattr(
        AnnotationLabelScoresProjectPG,
        "categorical_values_for_label",
        lambda *_args, **_kwargs: pytest.fail("configured values must not scan Score"),
        raising=False,
    )

    result = _result(
        _invoke(
            {
                "metric_name": str(label.id),
                "metric_type": "annotation_metric",
                "source": "traces",
                "project_ids": [],
                "search": "",
                "page_size": 10,
            }
        )
    )

    assert result["values"] == [
        {"value": "Configured", "label": "Configured"},
        {"value": "Second", "label": "Second"},
    ]
    assert result["query_complete"] is True
    assert result["browse_status"] == "exhausted"
    assert result["has_more"] is False


# Text a ClickHouse error may echo back; it must never reach the logs.
_LEAKY_DETAIL = "SELECT min(min_time) FROM system.parts WHERE secret-value-42"


def _executor_raising(exc):
    class _Executor:
        def __init__(self, *_args, **_kwargs):
            pass

        def execute(self, *_args, **_kwargs):
            raise exc

    return _Executor


class _EmptyResultExecutor:
    """Returns an envelope the selector rejects as IncompleteLatestStateReplay."""

    def __init__(self, *_args, **_kwargs):
        pass

    def execute(self, *_args, **_kwargs):
        return None


class _PickerDriver:
    """Expose the leased native send boundary without a server."""

    def __init__(self):
        self.connection = SimpleNamespace(
            connected=True,
            socket=Mock(gettimeout=Mock(return_value=30.0)),
            connect_timeout=3.0,
            sync_request_timeout=5.0,
            send_receive_timeout=30.0,
            context=SimpleNamespace(),
            send_query=self.send_query,
        )

    def execute(self, query, params, *, settings, with_column_types):
        self.connection.context.settings = settings
        return self.connection.send_query(query, params)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _wait_for_idle_retained_slot():
    from time import monotonic, sleep

    stop = monotonic() + 5
    while monotonic() < stop:
        if dashboard_view._RETAINED_LOOKUP_SLOT.acquire(blocking=False):
            dashboard_view._RETAINED_LOOKUP_SLOT.release()
            return
        sleep(0.01)
    raise AssertionError("retained lookup worker did not release its slot")


def _lookup_events(logs):
    return [
        entry
        for entry in logs
        if entry["log_level"] in {"info", "warning"}
        and "retained_window" in entry["event"]
    ]


