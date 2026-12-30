"""Unit tests for bounded ids-only root span lookups in dataset add flows."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import NotFound, ValidationError

from model_hub.services import dataset_imports
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.span_reader import (
    TrajectDbSpanReader as CHSpanReader,
    UnscopedSpanReadError,
)
from tracer.views import dataset as dataset_views


class _RecordingClient:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.calls: list[dict] = []

    def query(self, sql, parameters=None, settings=None):
        self.calls.append({"sql": sql, "parameters": parameters, "settings": settings})
        return SimpleNamespace(result_rows=self.rows)


def _reader_with(client) -> CHSpanReader:
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = client
    return reader


def test_all_root_ids_by_trace_ids_selects_ids_only_and_requires_scope():
    client = _RecordingClient(
        [
            ("s1", "t1", "p1"),
            ("s2", "t1", "p1"),
            ("s3", "t2", "p1"),
        ]
    )
    reader = _reader_with(client)

    with pytest.raises(UnscopedSpanReadError):
        reader.all_root_ids_by_trace_ids(["t1"])

    deadline = ReadDeadline.start(3_000)
    rows = reader.all_root_ids_by_trace_ids(
        ["t1", "t2"], org_id="org-1", deadline=deadline
    )
    assert rows == [("s1", "p1"), ("s2", "p1"), ("s3", "p1")]
    call = client.calls[0]
    sql = call["sql"]
    assert sql.startswith(
        "SELECT id, toString(trace_id) AS trace_id_str, "
        "toString(project_id) AS project_id_str FROM spans FINAL"
    )
    assert "input" not in sql.lower()
    assert "output" not in sql.lower()
    assert "org_id = %(oid)s" in sql
    assert call["parameters"]["oid"] == "org-1"
    assert call["settings"]["use_skip_indexes_if_final"] == 1
    assert "max_execution_time" in call["settings"]
    assert "max_threads" not in call["settings"]
    assert "max_memory_usage" not in call["settings"]


def test_filtered_select_all_splits_wall_between_resolve_and_root_lookup(monkeypatch):
    captured: dict = {}

    def fake_resolve(**kwargs):
        captured["resolve_deadline"] = kwargs["deadline"]
        return SimpleNamespace(ids=["t2", "t1"], continuation=None)

    class _FakeReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def root_ids_by_trace_ids(self, trace_ids, *, project_ids=None, deadline=None):
            captured["root_trace_ids"] = trace_ids
            captured["root_project_ids"] = project_ids
            captured["root_deadline"] = deadline
            return {"t1": ("s1", "proj-1"), "t2": ("s2", "proj-1")}

    monkeypatch.setattr(dataset_views, "get_reader", lambda: _FakeReader())
    monkeypatch.setattr(
        dataset_views, "_request_organization", lambda _req: SimpleNamespace(id="org-1")
    )
    monkeypatch.setattr(dataset_views, "_request_workspace", lambda _req: None)

    with patch(
        "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
        side_effect=fake_resolve,
    ):
        span_ids = dataset_views._span_ids_for_filtered_select_all(
            SimpleNamespace(user=MagicMock()),
            "proj-1",
            filters=[],
            trace_ids=[],
            span_ids=None,
        )

    assert span_ids == ["s2", "s1"]
    assert captured["root_project_ids"] == ["proj-1"]
    assert (
        captured["resolve_deadline"].total_ms
        == dataset_views._FILTERED_SELECT_ALL_WALL_MS
        - dataset_views._FILTERED_SELECT_ALL_ROOT_RESERVE_MS
    )
    assert (
        captured["root_deadline"].total_ms == dataset_views._FILTERED_SELECT_ALL_WALL_MS
    )
    assert captured["resolve_deadline"].started == captured["root_deadline"].started


def test_filtered_select_all_propagates_non_budget_root_errors(monkeypatch):
    class _BrokenReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def root_ids_by_trace_ids(self, _trace_ids, **_kwargs):
            raise RuntimeError("unexpected failure")

    monkeypatch.setattr(dataset_views, "get_reader", lambda: _BrokenReader())
    monkeypatch.setattr(
        dataset_views, "_request_organization", lambda _req: SimpleNamespace(id="org-1")
    )
    monkeypatch.setattr(dataset_views, "_request_workspace", lambda _req: None)

    with (
        patch(
            "model_hub.services.bulk_selection.resolve_filtered_trace_ids",
            return_value=SimpleNamespace(ids=["t1"], continuation=None),
        ),
        pytest.raises(RuntimeError, match="unexpected failure"),
    ):
        dataset_views._span_ids_for_filtered_select_all(
            SimpleNamespace(user=MagicMock()),
            "proj-1",
            filters=[],
            trace_ids=[],
            span_ids=None,
        )


def test_explicit_trace_ids_preserves_multi_root_order_and_shares_wall(monkeypatch):
    seen_deadlines: list[ReadDeadline | None] = []

    class _FakeReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def all_root_ids_by_trace_ids(self, _trace_ids, *, deadline=None, **_kwargs):
            seen_deadlines.append(deadline)
            return [("s1a", "proj-1"), ("s1b", "proj-1"), ("s2", "proj-1")]

    monkeypatch.setattr(dataset_views, "get_reader", lambda: _FakeReader())
    monkeypatch.setattr(
        dataset_views, "_single_allowed_project_id", lambda pids, _org, _ws: pids[0]
    )
    monkeypatch.setattr(
        dataset_views, "_request_organization", lambda _req: SimpleNamespace(id="org-1")
    )
    monkeypatch.setattr(dataset_views, "_request_workspace", lambda _req: None)

    shared_deadline = ReadDeadline.start(dataset_views._FILTERED_SELECT_ALL_WALL_MS)
    org = SimpleNamespace(id="org-1")
    project_id = dataset_views._project_id_from_selected_ids(
        ["t2", "t1"], None, org, None, deadline=shared_deadline
    )
    span_ids = dataset_views._root_span_ids_for_trace_ids(
        SimpleNamespace(), ["t2", "t1"], project_id=project_id, deadline=shared_deadline
    )

    assert project_id == "proj-1"
    assert span_ids == ["s1a", "s1b", "s2"]
    assert seen_deadlines == [shared_deadline, shared_deadline]
    assert seen_deadlines[0] is seen_deadlines[1]


def test_dataset_imports_maps_selection_read_too_slow_to_validation_error():
    project = SimpleNamespace(id="proj-1", organization_id="org-1", pk="proj-1")
    with (
        patch(
            "tracer.views.dataset._root_span_ids_for_trace_ids",
            side_effect=dataset_views.SelectionReadTooSlow(
                "The selection took too long to read. Pick fewer traces and try again."
            ),
        ),
        pytest.raises(ValidationError, match="Pick fewer traces and try again"),
    ):
        dataset_imports.trace_rows(SimpleNamespace(), project, {"trace_ids": ["t1"]})

    with (
        patch(
            "tracer.views.dataset._root_span_ids_for_trace_ids",
            side_effect=ValueError("bad"),
        ),
        pytest.raises(NotFound, match="Traces not found"),
    ):
        dataset_imports.trace_rows(SimpleNamespace(), project, {"trace_ids": ["t1"]})
