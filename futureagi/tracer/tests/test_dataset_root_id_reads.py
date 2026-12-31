"""Unit tests for bounded ids-only root span lookups in dataset add flows."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from rest_framework.exceptions import NotFound, ValidationError

from model_hub.services import dataset_imports
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.span_reader import (
    TrajectDbSpanReader as CHSpanReader,
    UnscopedSpanReadError,
)
from tracer.tests._tdb_doubles import RecordingClient
from tracer.tests._tdb_seed import seed_spans
from tracer.views import dataset as dataset_views


@pytest.mark.integration
def test_all_root_ids_by_trace_ids_selects_ids_only_and_requires_scope():
    org, other_org = str(uuid4()), str(uuid4())
    project, other_project = str(uuid4()), str(uuid4())
    first, second = sorted(str(uuid4()) for _ in range(2))
    at = datetime(2026, 12, 1, 9, tzinfo=UTC)

    def span(span_id, trace, *, owner=(project, org), parent=None, second=0):
        return {
            "id": span_id,
            "project_id": owner[0],
            "org_id": owner[1],
            "trace_id": trace,
            "parent_span_id": parent,
            "observation_type": "chain",
            "start_time": at + timedelta(seconds=second),
            "input": "content",
        }

    seed_spans(
        [
            span("s2", first, second=2),
            span("s1", first, second=1),
            span("child", first, parent="s1"),
            span("s3", second),
            span("foreign", first, owner=(other_project, other_org)),
        ]
    )
    client = RecordingClient()
    reader = CHSpanReader(client)

    with pytest.raises(UnscopedSpanReadError):
        reader.all_root_ids_by_trace_ids([first])
    assert client.calls == []

    rows = reader.all_root_ids_by_trace_ids(
        [first, second], org_id=org, deadline=ReadDeadline.start(3_000)
    )
    assert rows == [("s1", project), ("s2", project), ("s3", project)]
    for sql, params in client.calls:
        assert "input" not in sql.lower() and "output" not in sql.lower()
        assert org in params.values() and org not in sql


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
