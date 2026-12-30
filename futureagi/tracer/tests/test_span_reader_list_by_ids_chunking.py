"""How the dataset views read span ids: narrow columns and bounded statements."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock


def test_dataset_project_resolution_uses_a_lightweight_column_read(monkeypatch):
    from tracer.views import dataset as dataset_views

    captured: dict = {}

    class _FakeReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def list_by_ids(self, span_ids, **kwargs):
            captured["span_ids"] = span_ids
            captured["kwargs"] = kwargs
            return [{"project_id": "proj-123"}]

    monkeypatch.setattr(dataset_views, "get_reader", lambda: _FakeReader())
    monkeypatch.setattr(
        dataset_views,
        "_single_allowed_project_id",
        lambda pids, _org, _ws: pids[0] if pids else None,
    )

    resolved = dataset_views._project_id_from_selected_ids(
        None,
        ["s1", "s2"],
        SimpleNamespace(id="org-1"),
        MagicMock(),
    )

    assert resolved == "proj-123"
    assert captured["span_ids"] == ["s1", "s2"]
    assert captured["kwargs"] == {
        "org_id": "org-1",
        "include_heavy": False,
        "dedup_via_limit_by": True,
        "columns": ["project_id"],
    }


def test_dataset_trace_ids_are_read_in_bounded_statements(monkeypatch):
    from tracer.services.read_deadlines import ReadDeadline
    from tracer.views import dataset as dataset_views

    reads: list[tuple[list[str], dict]] = []

    class _FakeReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def all_root_ids_by_trace_ids(self, trace_ids, **scope):
            reads.append((trace_ids, scope))
            return [(f"root-{trace_id}", "proj-1") for trace_id in trace_ids]

    monkeypatch.setattr(dataset_views, "get_reader", lambda: _FakeReader())
    monkeypatch.setattr(
        dataset_views, "_single_allowed_project_id", lambda pids, _org, _ws: pids[0]
    )
    chunk = dataset_views._ROOT_SPAN_LOOKUP_CHUNK_SIZE
    trace_ids = [f"trace-{i:05d}" for i in range(chunk + 1)]
    # A repeated id must not add its rows twice when it falls in two chunks.
    asked = [*reversed(trace_ids), trace_ids[-1]]
    chunks = [trace_ids[:chunk], trace_ids[chunk:]]

    project_id = dataset_views._project_id_from_selected_ids(
        asked, None, SimpleNamespace(id="org-1"), MagicMock()
    )
    assert project_id == "proj-1"
    assert [ids for ids, _scope in reads] == chunks
    assert all(
        scope["project_id"] is None
        and scope["org_id"] == "org-1"
        and isinstance(scope["deadline"], ReadDeadline)
        for _ids, scope in reads
    )

    reads.clear()
    span_ids = dataset_views._root_span_ids_for_trace_ids(
        MagicMock(), asked, project_id="proj-1"
    )
    assert span_ids == [f"root-{trace_id}" for trace_id in trace_ids]
    assert [ids for ids, _scope in reads] == chunks
    assert all(
        scope["project_id"] == "proj-1"
        and scope["org_id"] is None
        and isinstance(scope["deadline"], ReadDeadline)
        for _ids, scope in reads
    )


def test_span_ids_for_span_ids_uses_a_lightweight_read(monkeypatch):
    from tracer.views import dataset as dataset_views

    captured: list[dict] = []

    class _FakeReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def list_by_ids(self, span_ids, **kwargs):
            captured.append({"span_ids": span_ids, "kwargs": kwargs})
            return [{"id": sid, "project_id": "proj-1"} for sid in span_ids]

    monkeypatch.setattr(dataset_views, "get_reader", lambda: _FakeReader())
    monkeypatch.setattr(
        dataset_views, "_request_organization", lambda _req: SimpleNamespace(id="org-1")
    )
    monkeypatch.setattr(dataset_views, "_request_workspace", lambda _req: MagicMock())
    monkeypatch.setattr(
        dataset_views,
        "_allowed_project_id_strings",
        lambda pids, _org, _ws: {str(p) for p in pids},
    )

    with_proj = dataset_views._span_ids_for_span_ids(
        MagicMock(), ["s1", "s2"], project_id="proj-1"
    )
    without_proj = dataset_views._span_ids_for_span_ids(
        MagicMock(), ["s1", "s2"], project_id=None
    )

    assert with_proj == ["s1", "s2"]
    assert without_proj == ["s1", "s2"]
    assert captured[0]["kwargs"] == {
        "project_id": "proj-1",
        "org_id": None,
        "include_heavy": False,
        "dedup_via_limit_by": True,
        "columns": ["id", "project_id"],
    }
    assert captured[1]["kwargs"] == {
        "project_id": None,
        "org_id": "org-1",
        "include_heavy": False,
        "dedup_via_limit_by": True,
        "columns": ["id", "project_id"],
    }
