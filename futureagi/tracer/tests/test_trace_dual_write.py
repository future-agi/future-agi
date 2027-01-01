"""Postgres trace writes mirrored to ClickHouse ``traces`` (trace_writer).

The trace list, the tag filter and the public API read a trace's tags from
ClickHouse ``traces``, so every product path that writes a Postgres trace or its
tags also writes that row after commit. ClickHouse is faked: the tests read the
rows each path hands the insert.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from structlog.testing import capture_logs

from tracer.models.trace import Trace
from tracer.services import trace_tags
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    curated_writer,
    trace_writer,
)
from tracer.services.clickhouse.v2.saved_tags_writer import SavedTagsError
from tracer.tests.test_span_dual_write import _create_single, _otel_span
from tracer.views import trace as trace_views

TRACE_URL = "/tracer/trace/"
UI_TAGS = [{"name": "vip", "color": "#7857FC"}, "beta"]


class _FakeCHClient:
    """Records inserts, or fails with a message that quotes what it was sent."""

    def __init__(self):
        self.fail = False
        self.attempts = 0
        self.inserts: list[tuple[str, list[dict]]] = []

    def insert(self, table, rows, column_names=None, **_kwargs):
        self.attempts += 1
        if self.fail:
            raise RuntimeError(f"cannot parse {rows}")
        named = [dict(zip(column_names, row, strict=True)) for row in rows]
        self.inserts.append((table, named))

    def close(self):
        pass


@pytest.fixture
def trace_ch(monkeypatch):
    """The trace mirror on and the span mirror off, with a faked ClickHouse."""
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "true")
    monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "false")
    fake = _FakeCHClient()
    monkeypatch.setattr(trace_writer, "_get_client", lambda: fake)
    monkeypatch.setattr(curated_writer, "_get_client", lambda: fake)
    return fake


def _trace_inserts(fake):
    return [rows for table, rows in fake.inserts if table == "traces"]


def _tags(row):
    return json.loads(row["tags"])


# ── tag edits ───────────────────────────────────────────────────────────────


@pytest.mark.django_db
@pytest.mark.parametrize("saved_tags", [False, True])
def test_a_tags_edit_reaches_clickhouse_as_names(
    auth_client,
    observe_project,
    trace_ch,
    django_capture_on_commit_callbacks,
    settings,
    monkeypatch,
    saved_tags,
):
    settings.FI_SAVED_TAGS_ENABLED = saved_tags
    monkeypatch.setattr(trace_views, "write_saved_tags", lambda **kwargs: None)
    trace = Trace.objects.create(project=observe_project, name="t", tags=["old"])
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            f"{TRACE_URL}{trace.id}/tags/", {"tags": UI_TAGS}, format="json"
        )
    assert response.status_code == 200, response.content
    trace.refresh_from_db()
    # Postgres keeps the colour only with saved tags on. The ClickHouse filter
    # matches names, so that row holds names either way.
    assert trace.tags == (UI_TAGS if saved_tags else ["vip", "beta"])
    ((row,),) = _trace_inserts(trace_ch)
    assert (row["id"], row["is_deleted"]) == (str(trace.id), 0)
    assert row["project_id"] == str(observe_project.id)
    assert _tags(row) == ["vip", "beta"]


@pytest.mark.django_db
def test_a_public_tag_call_mirrors_the_traces_it_changed(
    observe_project,
    trace_ch,
    django_capture_on_commit_callbacks,
    settings,
    monkeypatch,
):
    settings.FI_SAVED_TAGS_ENABLED = False
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)
    changed = Trace.objects.create(project=observe_project, tags=UI_TAGS)
    same = Trace.objects.create(project=observe_project, tags=["billing"])
    with django_capture_on_commit_callbacks(execute=True):
        result = trace_tags.tag_traces(
            observe_project,
            [str(changed.id), str(same.id)],
            add=["billing"],
            remove=["beta"],
        )
    assert (result.updated, result.unchanged) == ([str(changed.id)], [str(same.id)])
    ((row,),) = _trace_inserts(trace_ch)
    assert row["id"] == str(changed.id)
    assert _tags(row) == ["vip", "billing"]


@pytest.mark.django_db
def test_a_public_tag_call_that_was_rolled_back_mirrors_nothing(
    observe_project,
    trace_ch,
    django_capture_on_commit_callbacks,
    settings,
    monkeypatch,
):
    settings.FI_SAVED_TAGS_ENABLED = True
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)
    monkeypatch.setattr(trace_tags, "_saved_trace_tags", lambda project_id, ids: {})
    refuse = mock.Mock(side_effect=SavedTagsError("saved tags could not be written"))
    monkeypatch.setattr(trace_tags, "write_saved_tags_batch", refuse)
    trace = Trace.objects.create(project=observe_project, tags=["beta"])
    with django_capture_on_commit_callbacks(execute=True):
        result = trace_tags.tag_traces(
            observe_project, [str(trace.id)], add=["billing"], remove=[]
        )
    refuse.assert_called_once()
    assert (result.updated, result.failed) == ([], [str(trace.id)])
    assert _trace_inserts(trace_ch) == []


@pytest.mark.django_db
def test_automation_add_trace_tags_mirrors_postgres_trace_as_names(
    observe_project, trace_ch, django_capture_on_commit_callbacks
):
    from model_hub.services import automation_actions

    changed = Trace.objects.create(project=observe_project, tags=UI_TAGS)
    same = Trace.objects.create(project=observe_project, tags=["billing"])
    with django_capture_on_commit_callbacks(execute=True):
        automation_actions.add_trace_tags(observe_project, str(changed.id), ["billing"])
        automation_actions.add_trace_tags(observe_project, str(same.id), ["billing"])

    changed.refresh_from_db()
    assert changed.tags == [*UI_TAGS, "billing"]
    ((row,),) = _trace_inserts(trace_ch)
    assert row["id"] == str(changed.id)
    assert row["project_id"] == str(observe_project.id)
    assert _tags(row) == ["vip", "beta", "billing"]


# ── REST create and edit ────────────────────────────────────────────────────


@pytest.mark.django_db
def test_rest_create_and_edit_mirror_the_trace(
    trace_write_client, observe_project, trace_ch, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = trace_write_client.post(
            TRACE_URL,
            {"project": str(observe_project.id), "name": "one", "tags": ["a"]},
            format="json",
        )
    assert response.status_code == 201, response.content
    trace = Trace.objects.get(project=observe_project, name="one")
    with django_capture_on_commit_callbacks(execute=True):
        response = trace_write_client.patch(
            f"{TRACE_URL}{trace.id}/", {"name": "two"}, format="json"
        )
    assert response.status_code == 200, response.content
    (created,), (edited,) = _trace_inserts(trace_ch)
    assert created["id"] == edited["id"] == str(trace.id)
    assert (created["name"], edited["name"]) == ("one", "two")
    assert _tags(created) == _tags(edited) == ["a"]
    assert created["_version"] < edited["_version"]


@pytest.mark.django_db
def test_bulk_create_mirrors_its_traces_in_one_insert(
    trace_write_client, observe_project, trace_ch, django_capture_on_commit_callbacks
):
    sent = [
        {"project": str(observe_project.id), "name": f"bulk-{n}", "tags": [f"t{n}"]}
        for n in range(2)
    ]
    with django_capture_on_commit_callbacks(execute=True):
        response = trace_write_client.post(
            f"{TRACE_URL}bulk_create/", {"traces": sent}, format="json"
        )
    assert response.status_code == 200, response.content
    (rows,) = _trace_inserts(trace_ch)
    assert {row["name"]: _tags(row) for row in rows} == {
        "bulk-0": ["t0"],
        "bulk-1": ["t1"],
    }


@pytest.mark.django_db
def test_nothing_is_scheduled_while_the_mirror_is_off(
    auth_client,
    observe_project,
    trace_ch,
    django_capture_on_commit_callbacks,
    settings,
    monkeypatch,
):
    settings.FI_SAVED_TAGS_ENABLED = False
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")
    mirror = mock.Mock()
    monkeypatch.setattr(trace_writer, "mirror_traces_to_clickhouse", mirror)
    trace = Trace.objects.create(project=observe_project, tags=[])
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.patch(
            f"{TRACE_URL}{trace.id}/tags/", {"tags": ["a"]}, format="json"
        )
    assert response.status_code == 200, response.content
    mirror.assert_not_called()


# ── OTel create (REST single span) ──────────────────────────────────────────


@pytest.mark.django_db
def test_a_child_span_mirrors_the_trace_only_when_it_changed_it(
    observe_project,
    organization,
    workspace,
    trace_ch,
    django_capture_on_commit_callbacks,
):
    trace_id = uuid.uuid4().hex

    def store(parent_id=None, tags=None, session_name=None):
        data = _otel_span(
            observe_project,
            trace_id=trace_id,
            span_id=uuid.uuid4().hex,
            parent_id=parent_id,
            session_name=session_name,
        )
        if tags is not None:
            data["attributes"]["tag.tags"] = tags
        trace_ch.inserts.clear()
        with django_capture_on_commit_callbacks(execute=True):
            span = _create_single(data, organization, workspace)
        return span, _trace_inserts(trace_ch)

    root, ((row,),) = store(tags=["prod"])
    assert _tags(row) == ["prod"]
    # The root was mirrored before this tag arrived.
    _, ((row,),) = store(parent_id=root.id, tags=["prod", "canary"])
    assert _tags(row) == ["prod", "canary"]
    # The same tags again, or none, change nothing.
    assert store(parent_id=root.id, tags=["canary"])[1] == []
    assert store(parent_id=root.id)[1] == []
    _, ((row,),) = store(parent_id=root.id, session_name="late-session")
    trace = Trace.objects.get(id=root.trace_id)
    assert row["session_id"] == str(trace.session_id)


# ── the mirror itself ───────────────────────────────────────────────────────


@pytest.mark.django_db
def test_the_mirror_reads_and_inserts_in_chunks(observe_project, trace_ch, monkeypatch):
    monkeypatch.setattr(trace_writer, "_MIRROR_CHUNK", 2)
    ids = [str(Trace.objects.create(project=observe_project).id) for _ in range(3)]
    trace_writer.mirror_traces_to_clickhouse(ids)
    first, second = _trace_inserts(trace_ch)
    assert {row["id"] for row in first} == set(ids[:2])
    assert [row["id"] for row in second] == ids[2:]


@pytest.mark.django_db
def test_a_failed_mirror_stops_and_logs_no_content(
    observe_project, trace_ch, monkeypatch
):
    monkeypatch.setattr(trace_writer, "_MIRROR_CHUNK", 1)
    monkeypatch.setattr(trace_writer, "_reset_client", lambda: None)
    ids = [
        Trace.objects.create(project=observe_project, input="private prompt").id
        for _ in range(3)
    ]
    trace_ch.fail = True
    with capture_logs() as logs:
        trace_writer.mirror_traces_to_clickhouse(ids)
    # One attempt, not one timeout per chunk.
    assert trace_ch.attempts == 1
    (event,) = [e for e in logs if e["event"] == "trace_dual_write_failed"]
    assert (event["error_type"], event["n"]) == ("RuntimeError", 3)
    assert "private prompt" not in json.dumps(logs, default=str)


@pytest.mark.django_db
def test_the_mirror_takes_its_version_before_it_reads_the_row(
    observe_project, trace_ch, monkeypatch
):
    from django.db import connection

    trace = Trace.objects.create(project=observe_project)
    order: list[str] = []

    def clock():
        order.append("version")
        return 7

    def watch(execute, sql, params, many, context):
        if "tracer_trace" in sql:
            order.append("read")
        return execute(sql, params, many, context)

    monkeypatch.setattr(trace_writer, "time", SimpleNamespace(time_ns=clock))
    with connection.execute_wrapper(watch):
        trace_writer.mirror_traces_to_clickhouse([trace.id])
    assert order[:2] == ["version", "read"]
    ((row,),) = _trace_inserts(trace_ch)
    assert row["_version"] == 7


def test_a_failed_curated_mirror_logs_no_user_data(trace_ch, monkeypatch):
    monkeypatch.setattr(curated_writer, "_reset_client", lambda: None)
    trace_ch.fail = True
    user = curated_writer.CuratedEndUser(
        project_id=uuid.uuid4(),
        end_user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        user_id="private-user",
    )
    with capture_logs() as logs:
        curated_writer.mirror_curated_dimensions_to_clickhouse([user])
    (event,) = [e for e in logs if e["event"] == "curated_dual_write_failed"]
    assert (event["error_type"], event["n_end_users"]) == ("RuntimeError", 1)
    assert "private-user" not in json.dumps(logs, default=str)
