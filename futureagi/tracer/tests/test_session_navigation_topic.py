"""Topic-narrowed session drawer navigation tests."""

import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from tracer.serializers.trace_session import (
    TOPIC_PARAM_CHARS,
    SessionNavigationContextSerializer,
)
from tracer.services.topics import observe_filter
from tracer.utils import session as session_utils
from tracer.views import trace_session as trace_session_views


def _base_context(project_id, workspace_id, **extra):
    return {
        "project_id": str(project_id) if project_id is not None else None,
        "workspace_id": str(workspace_id),
        "filters": [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        "2026-12-01T00:00:00Z",
                        "2026-12-23T00:00:00Z",
                    ],
                },
            }
        ],
        "sort_params": [],
        "cursor_mode": True,
        **extra,
    }


def test_navigation_context_serializer_validates_topic_and_rejects_unknown_keys():
    pid = uuid.uuid4()
    wid = uuid.uuid4()
    topic = f"want:{uuid.uuid4()}"

    ok = SessionNavigationContextSerializer(data=_base_context(pid, wid, topic=topic))
    assert ok.is_valid(), ok.errors
    assert ok.validated_data["topic"] == topic

    blank = SessionNavigationContextSerializer(data=_base_context(pid, wid, topic=""))
    assert blank.is_valid(), blank.errors

    too_long = SessionNavigationContextSerializer(
        data=_base_context(pid, wid, topic="a" * (TOPIC_PARAM_CHARS + 1))
    )
    assert not too_long.is_valid()
    assert "topic" in too_long.errors

    unknown = SessionNavigationContextSerializer(
        data=_base_context(pid, wid, topic=topic, unexpected="x")
    )
    assert not unknown.is_valid()


def test_topic_id_entries_skips_list_metadata_counts(monkeypatch):
    from tracer.models.topics import Topic
    from tracer.services.topics import store

    pid = str(uuid.uuid4())
    tid = uuid.uuid4()
    fake_topic = SimpleNamespace(pk=tid)

    monkeypatch.setattr(
        Topic.no_workspace_objects,
        "filter",
        lambda **_kw: SimpleNamespace(first=lambda: fake_topic),
    )
    monkeypatch.setattr(store, "resolve_topic", lambda t: t)
    monkeypatch.setattr(
        store, "unit_ids_for_topic", lambda *_a, **_kw: (["s1", "s3"], False)
    )

    def _forbid(*_a, **_kw):
        raise AssertionError("navigation must not run list metadata counts")

    monkeypatch.setattr(store, "facts", _forbid)
    monkeypatch.setattr(store, "assignments", _forbid)

    entries = observe_filter.topic_id_entries(pid, f"want:{tid}", "sessions")
    assert entries == [
        {
            "column_id": "session_id",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["s1", "s3"],
            },
        }
    ]


def test_topic_navigation_entries_returns_empty_without_project_or_topics(monkeypatch):
    req = SimpleNamespace()
    monkeypatch.setattr("tracer.services.topics.gate.topics_enabled", lambda _r: False)
    assert (
        observe_filter.topic_navigation_entries(
            req, str(uuid.uuid4()), f"want:{uuid.uuid4()}", []
        )
        == []
    )
    monkeypatch.setattr("tracer.services.topics.gate.topics_enabled", lambda _r: True)
    assert (
        observe_filter.topic_navigation_entries(req, None, f"want:{uuid.uuid4()}", [])
        == []
    )


def test_relational_navigation_appends_topic_entries_to_every_page_read(monkeypatch):
    pid = uuid.uuid4()
    wid = uuid.uuid4()
    topic = f"want:{uuid.uuid4()}"
    topic_entry = {
        "column_id": "session_id",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": ["s1", "s3"],
        },
    }
    recorded_filters = []

    monkeypatch.setattr(
        observe_filter,
        "topic_navigation_entries",
        lambda _req, _pid, param, _filters: [topic_entry] if param else [],
    )
    monkeypatch.setattr(
        trace_session_views,
        "_bounded_session_list_postgres_reads",
        lambda _deadline: nullcontext(),
    )
    monkeypatch.setattr(
        trace_session_views,
        "_resolve_session_ids_to_canonical",
        lambda _svc, ids, **_kw: {i: i for i in ids},
    )
    monkeypatch.setattr(
        trace_session_views, "_session_page_depth_exceeded", lambda _q: False
    )

    def _fake_select_page(self, _req, _pid, _u, _svc, query, **_kw):
        recorded_filters.append(list(query["filters"]))
        return trace_session_views.SessionPageSelection(
            session_ids=["s1", "s3"],
            has_more=False,
            next_cursor=None,
            next_page_request=None,
        )

    monkeypatch.setattr(
        trace_session_views.TraceSessionView, "_select_session_page", _fake_select_page
    )

    deadline = SimpleNamespace(remaining_ms=lambda: 5000)
    req = SimpleNamespace(user=SimpleNamespace(id=uuid.uuid4()))

    ctx = _base_context(pid, wid, topic=topic)
    prev_id, next_id = session_utils._relational_list_context_navigation(
        req, None, [str(pid)], "s1", ctx, deadline=deadline
    )
    assert (prev_id, next_id) == (None, "s3")
    assert recorded_filters and all(topic_entry in f for f in recorded_filters)

    recorded_filters.clear()
    ctx_plain = _base_context(pid, wid)
    session_utils._relational_list_context_navigation(
        req, None, [str(pid)], "s1", ctx_plain, deadline=deadline
    )
    assert recorded_filters and all(topic_entry not in f for f in recorded_filters)


def test_relational_navigation_rejects_topic_with_page_request(monkeypatch):
    pid = uuid.uuid4()
    wid = uuid.uuid4()
    topic = f"want:{uuid.uuid4()}"
    called = []

    monkeypatch.setattr(
        trace_session_views.TraceSessionView,
        "_select_session_page",
        lambda *_a, **_kw: called.append(True),
    )

    deadline = SimpleNamespace(remaining_ms=lambda: 5000)
    req = SimpleNamespace(user=SimpleNamespace(id=uuid.uuid4()))
    ctx = _base_context(pid, wid, topic=topic, page_request={"project_id": str(pid)})

    with pytest.raises(ValueError, match="unsupported"):
        session_utils._relational_list_context_navigation(
            req, None, [str(pid)], "s1", ctx, deadline=deadline
        )
    assert not called


def test_relational_navigation_fails_closed_when_topic_resolution_raises(monkeypatch):
    pid = uuid.uuid4()
    wid = uuid.uuid4()
    topic = f"want:{uuid.uuid4()}"

    monkeypatch.setattr(
        trace_session_views,
        "_bounded_session_list_postgres_reads",
        lambda _deadline: nullcontext(),
    )

    def _boom(*_a, **_kw):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(observe_filter, "topic_navigation_entries", _boom)

    deadline = SimpleNamespace(remaining_ms=lambda: 5000)
    req = SimpleNamespace(user=SimpleNamespace(id=uuid.uuid4()))
    ctx = _base_context(pid, wid, topic=topic)

    with pytest.raises(RuntimeError, match="db unavailable"):
        session_utils._relational_list_context_navigation(
            req, None, [str(pid)], "s1", ctx, deadline=deadline
        )
