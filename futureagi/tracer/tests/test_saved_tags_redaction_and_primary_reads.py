"""Unit tests for post-redaction saved-tag clamping and collector primary reads."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from tracer.services.clickhouse.v2.saved_tags_writer import (
    ENTITY_SPAN,
    MAX_TAG_NAME,
    build_saved_tags_row,
    clamp_redacted_tag_items,
    normalize_tag_items,
)
from tracer.views.observation_span import ObservationSpanView, _collector_span_project
from tracer.views.trace import TraceView, _collector_trace_project

OBS_MOD = "tracer.views.observation_span"
TRACE_MOD = "tracer.views.trace"


class _ReplicaAwareProjectQS:
    """Fake queryset that returns rows only when routed to the ``default`` primary."""

    def __init__(self, projects: list[SimpleNamespace], *, db: str = "replica") -> None:
        self._projects = projects
        self._db = db

    def using(self, alias: str) -> _ReplicaAwareProjectQS:
        return _ReplicaAwareProjectQS(self._projects, db=alias)

    def filter(self, *args, **kwargs) -> _ReplicaAwareProjectQS:
        rows = self._projects if self._db == "default" else []
        if "id" in kwargs:
            target = str(kwargs["id"])
            rows = [p for p in rows if str(p.id) == target]
        return _ReplicaAwareProjectQS(rows, db=self._db)

    def values_list(self, field: str, flat: bool = False) -> list[object]:
        rows = self._projects if self._db == "default" else []
        return [getattr(p, field) for p in rows]

    def first(self) -> SimpleNamespace | None:
        rows = self._projects if self._db == "default" else []
        return rows[0] if rows else None


def test_clamp_redacted_tag_items_bounds_string_and_object_names_and_roundtrips() -> (
    None
):
    expanded_str = "prefix-" + "[REDACTED_EMAIL_ADDRESS]" * 5
    expanded_obj = {
        "name": "owner-" + "[REDACTED_PHONE_NUMBER]" * 5,
        "color": "#7857FC",
    }
    unchanged = "short-tag"
    assert len(expanded_str) > MAX_TAG_NAME
    assert len(expanded_obj["name"]) > MAX_TAG_NAME

    clamped = clamp_redacted_tag_items([expanded_str, expanded_obj, unchanged])

    assert isinstance(clamped[0], str)
    assert len(clamped[0]) <= MAX_TAG_NAME
    assert isinstance(clamped[1], dict)
    assert len(clamped[1]["name"]) <= MAX_TAG_NAME
    assert clamped[1]["color"] == "#7857FC"
    assert clamped[2] == unchanged
    # Stored redacted tags must pass normalize_tag_items on later edits.
    assert normalize_tag_items(clamped) == clamped


def test_build_saved_tags_row_clamps_oversized_redacted_tag_names() -> None:
    oversized = "a" * (MAX_TAG_NAME - 4) + "[REDACTED_EMAIL_ADDRESS]"
    row = build_saved_tags_row(
        project_id=uuid4(),
        entity_type=ENTITY_SPAN,
        entity_id="span-1",
        tags=[oversized, {"name": oversized, "color": "#3B82F6"}],
        organization_id=uuid4(),
        version=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )
    stored = json.loads(row[3])
    assert len(stored[0]) == MAX_TAG_NAME
    assert len(stored[1]["name"]) == MAX_TAG_NAME
    assert stored[1]["color"] == "#3B82F6"
    assert normalize_tag_items(stored) == stored


def test_span_update_tags_clamps_post_redaction_names_and_allows_resubmission() -> None:
    project = SimpleNamespace(id=uuid4(), organization_id=uuid4(), workspace_id=None)
    raw_name = ("x" * (MAX_TAG_NAME - 6)) + "a@b.co"
    assert len(raw_name) == MAX_TAG_NAME
    request = SimpleNamespace(
        data={"span_id": "span-123", "tags": [raw_name, {"name": raw_name}]},
        user=SimpleNamespace(id=uuid4()),
    )

    def fake_scrub(rows: list[dict[str, object]]) -> None:
        expanded = raw_name.replace("a@b.co", "[REDACTED_EMAIL_ADDRESS]")
        rows[0]["tags"] = [expanded, {"name": expanded}]

    empty_spans = MagicMock()
    empty_chain = empty_spans.using.return_value.select_related.return_value
    empty_chain.filter.return_value.first.return_value = None
    fake_span_model = SimpleNamespace(objects=empty_spans)
    writer = MagicMock()

    with (
        patch(f"{OBS_MOD}.saved_tags_enabled", return_value=True),
        patch(f"{OBS_MOD}.ObservationSpan", fake_span_model),
        patch(f"{OBS_MOD}._project_workspace_scope_q", return_value=MagicMock()),
        patch(f"{OBS_MOD}._get_request_organization", return_value=MagicMock()),
        patch(f"{OBS_MOD}._collector_span_project", return_value=project),
        patch(f"{OBS_MOD}.scrub_pii_in_span_rows", side_effect=fake_scrub),
        patch(f"{OBS_MOD}.write_saved_tags", writer),
    ):
        response = ObservationSpanView().update_tags(request)

    assert response.status_code == 200
    saved_tags = writer.call_args.kwargs["tags"]
    assert len(saved_tags[0]) == MAX_TAG_NAME
    assert len(saved_tags[1]["name"]) == MAX_TAG_NAME
    assert normalize_tag_items(saved_tags) == saved_tags


def test_trace_update_tags_clamps_post_redaction_names_and_allows_resubmission() -> (
    None
):
    project = SimpleNamespace(id=uuid4(), organization_id=uuid4(), workspace_id=None)
    trace_id = str(uuid4())
    raw_name = ("y" * (MAX_TAG_NAME - 6)) + "a@b.co"
    assert len(raw_name) == MAX_TAG_NAME
    wsgi_req = APIRequestFactory().patch(
        f"/tracer/trace/{trace_id}/update-tags/",
        {"tags": [raw_name, {"name": raw_name}]},
        format="json",
    )
    request = Request(wsgi_req, parsers=[JSONParser()])
    request._user = SimpleNamespace(id=uuid4())

    def fake_scrub(rows: list[dict[str, object]]) -> None:
        expanded = raw_name.replace("a@b.co", "[REDACTED_EMAIL_ADDRESS]")
        rows[0]["tags"] = [expanded, {"name": expanded}]

    empty_qs = MagicMock()
    empty_chain = empty_qs.using.return_value.select_related.return_value
    empty_chain.filter.return_value.first.return_value = None
    writer = MagicMock()
    view = TraceView()

    with (
        patch(f"{TRACE_MOD}.saved_tags_enabled", return_value=True),
        patch.object(TraceView, "get_queryset", return_value=empty_qs),
        patch(f"{TRACE_MOD}._collector_trace_project", return_value=project),
        patch(f"{TRACE_MOD}.scrub_pii_in_trace_rows", side_effect=fake_scrub),
        patch(f"{TRACE_MOD}.write_saved_tags", writer),
    ):
        response = view.update_tags(request, pk=trace_id)

    assert response.status_code == 200
    saved_tags = writer.call_args.kwargs["tags"]
    assert len(saved_tags[0]) == MAX_TAG_NAME
    assert len(saved_tags[1]["name"]) == MAX_TAG_NAME
    assert normalize_tag_items(saved_tags) == saved_tags


def test_collector_span_project_reads_projects_from_primary_default_db() -> None:
    project = SimpleNamespace(id=uuid4())
    # Lagging replica returns no projects unless .using("default") is requested.
    lagging_mgr = _ReplicaAwareProjectQS([project], db="replica")
    fake_project_model = SimpleNamespace(
        no_workspace_objects=lagging_mgr, objects=lagging_mgr
    )

    def fake_scope(span_id: str, project_ids: list[object]) -> str | None:
        ids = list(project_ids)
        return str(project.id) if project.id in ids else None

    with (
        patch(f"{OBS_MOD}.Project", fake_project_model),
        patch(f"{OBS_MOD}._project_workspace_scope_q", return_value=MagicMock()),
        patch(f"{OBS_MOD}.span_project_in_scope", side_effect=fake_scope),
    ):
        resolved = _collector_span_project(SimpleNamespace(), "span-1")

    assert resolved is project


def test_collector_trace_project_reads_projects_from_primary_default_db() -> None:
    project = SimpleNamespace(id=uuid4())
    # Lagging replica returns no projects unless .using("default") is requested.
    lagging_qs = _ReplicaAwareProjectQS([project], db="replica")

    def fake_scope(trace_id: str, project_ids: list[object]) -> str | None:
        ids = list(project_ids)
        return str(project.id) if project.id in ids else None

    with (
        patch(f"{TRACE_MOD}._project_queryset_for_request", return_value=lagging_qs),
        patch(f"{TRACE_MOD}.trace_project_in_scope", side_effect=fake_scope),
    ):
        resolved = _collector_trace_project(SimpleNamespace(), str(uuid4()))

    assert resolved is project
