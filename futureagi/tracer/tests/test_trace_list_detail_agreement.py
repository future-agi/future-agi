"""Trace list (Postgres) and trace detail (ClickHouse) must agree after deletes
and retention expiry.

Covers both ClickHouse-only delete/expiry paths fixed in this repository:
1. ClickHouse-only session deletion (``DELETE /tracer/trace-session/<id>/`` and
   ``tombstone_session_spans_task``), including remapped alias sessions and
   traces linked to the session only via ClickHouse spans.
2. ClickHouse trace retention (``tracer.services.clickhouse.v2.retention``),
   across policy partition drops, partial deletes, fixed-window drops,
   imported old-start/recent-created traces, traces spanning kept partitions,
   ``traces``-only actions, Postgres failure recovery on rerun, refusals,
   batching, and dropped legacy span tables.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest import mock

import pytest
from django.db import OperationalError, ProgrammingError
from django.db.models.query import QuerySet
from django.utils import timezone
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import RetentionPendingTrace, Trace
from tracer.models.trace_annotation import TraceAnnotation
from tracer.services import trace_delete
from tracer.services.clickhouse.v2 import (
    collector_tombstones,
    retention,
    span_writer,
    trace_detail_reads,
)
from tracer.services.clickhouse.v2.retention import (
    TABLES_BY_NAME,
    PartitionAction,
    RetentionRefused,
    drain_pending_pg_traces,
    stage_pending_pg_traces,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailRead,
)
from tracer.tasks import span_tombstones
from tracer.tests.test_ch_trace_retention_plan import FakeCH
from tracer.tests.test_simulation_call_recordings import span_row

pytestmark = pytest.mark.django_db

RETENTION_NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
SPANS = TABLES_BY_NAME["spans"]
TRACES = TABLES_BY_NAME["traces"]


class _LiveClickHouseStore:
    """In-memory ClickHouse span store driving both trace-list recording checks
    and trace-detail reads so list and detail always observe the same state."""

    def __init__(self, monkeypatch):
        self.live_spans: dict[tuple[str, str], list[dict]] = {}
        self.tombstoned_traces: list[tuple[str, str]] = []
        store = self

        class _Client:
            def execute_read(
                self, query, params=None, timeout_ms=None, settings=None
            ):
                return [], [], 0.0

            def execute_read_with_progress(
                self,
                query,
                params=None,
                timeout_ms=None,
                settings=None,
                *,
                retained_until=None,
            ):
                return [], [], 0.0, 0, 0

        def read_detail(**kwargs):
            project_ids = [str(project_id) for project_id in kwargs["project_ids"]]
            trace_id = str(kwargs["trace_id"])
            for project_id in project_ids:
                spans = store.live_spans.get((project_id, trace_id))
                if spans:
                    kwargs["eval_config_ids_resolver"](project_id)
                    return TraceDetailRead(
                        project_id=project_id,
                        spans=tuple(spans),
                        eval_config_ids=(),
                        evals=(),
                        annotations=(),
                        query_count=1,
                        elapsed_ms=1.0,
                    )
            raise TraceDetailNotFound

        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
            _Client,
        )
        monkeypatch.setattr(trace_detail_reads, "read_trace_detail", read_detail)

    def add_trace(
        self,
        project,
        trace,
        *,
        session_id: str | None = None,
        partition_id: str | None = None,
    ):
        row = span_row(project, {}, trace_id=str(trace.id))
        row["trace_session_id"] = session_id
        row["_partition_id"] = partition_id
        self.live_spans.setdefault((str(project.id), str(trace.id)), []).append(row)

    def remove_trace(self, project_id, trace_id) -> int:
        key = (str(project_id), str(trace_id))
        removed = self.live_spans.pop(key, [])
        if removed:
            self.tombstoned_traces.append(key)
        return len(removed)

    def remove_partition(
        self,
        partition_id: str,
        *,
        project_ids: set[str] | None = None,
    ) -> int:
        removed = 0
        for key in list(self.live_spans):
            project_key, _trace_key = key
            if project_ids is not None and project_key not in project_ids:
                continue
            kept = [
                span
                for span in self.live_spans[key]
                if span.get("_partition_id") != partition_id
            ]
            removed += len(self.live_spans[key]) - len(kept)
            if kept:
                self.live_spans[key] = kept
            else:
                self.live_spans.pop(key, None)
        return removed

    def span_traces_for_params(self, params: dict) -> list[tuple[str, str]]:
        partition_id = str(params["pid"])
        allowed_projects: set[str] = set()
        index = 0
        while f"p{index}" in params:
            allowed_projects.update(
                str(project_id) for project_id in params[f"p{index}"]
            )
            index += 1
        pairs: list[tuple[str, str]] = []
        for (project_key, trace_key), spans in sorted(self.live_spans.items()):
            if index > 0 and project_key not in allowed_projects:
                continue
            if any(span.get("_partition_id") == partition_id for span in spans):
                pairs.append((project_key, trace_key))
        return pairs

    def live_trace_ids(self, project_id: str, trace_ids: list[str]) -> list[str]:
        project_key = str(project_id)
        return [
            trace_id
            for trace_id in trace_ids
            if self.live_spans.get((project_key, str(trace_id)))
        ]

    def trace_ids_for_session(self, project_id, session_id: str, limit: int) -> list[str]:
        project_key = str(project_id)
        found = [
            trace_id
            for (stored_project_id, trace_id), spans in self.live_spans.items()
            if stored_project_id == project_key
            and any(span.get("trace_session_id") == session_id for span in spans)
        ]
        return sorted(found)[:limit]


@pytest.fixture
def live_ch_store(monkeypatch):
    return _LiveClickHouseStore(monkeypatch)


def _list_traces(auth_client, project):
    response = auth_client.get(
        "/tracer/trace/",
        {"project_id": str(project.id), "limit": 50},
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _create_pg_span(project, trace):
    return ObservationSpan.no_workspace_objects.create(
        id=uuid.uuid4().hex,
        project=project,
        trace=trace,
        name="root",
        observation_type="llm",
        start_time=timezone.now(),
    )


def _create_project(organization, workspace, name: str) -> Project:
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _set_created_at(trace: Trace, created_at: datetime) -> None:
    Trace.no_workspace_objects.filter(pk=trace.pk).update(created_at=created_at)


def test_ch_only_session_delete_removes_pg_trace_from_list_and_detail(
    auth_client,
    observe_project,
    organization,
    workspace,
    eval_template,
    live_ch_store,
    django_capture_on_commit_callbacks,
    monkeypatch,
):
    from tracer.services.attachments import session_deletion

    session_id = uuid.uuid4()
    other_project = _create_project(organization, workspace, "Other Project")

    session_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        session_id=session_id,
        name="session-trace",
    )
    kept_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        name="kept-trace",
    )
    other_project_trace = Trace.no_workspace_objects.create(
        project=other_project,
        session_id=session_id,
        name="other-project-trace",
    )

    session_span = _create_pg_span(observe_project, session_trace)
    eval_config = CustomEvalConfig.no_workspace_objects.create(
        project=observe_project,
        eval_template=eval_template,
        name="session-eval",
    )
    eval_result = EvalLogger.no_workspace_objects.create(
        trace=session_trace,
        observation_span=session_span,
        custom_eval_config=eval_config,
    )
    annotation_label = AnnotationsLabels.no_workspace_objects.create(
        name="quality",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=organization,
        project=observe_project,
    )
    trace_annotation = TraceAnnotation.no_workspace_objects.create(
        trace=session_trace,
        annotation_label=annotation_label,
        observation_span=session_span,
        annotation_value="good",
    )

    live_ch_store.add_trace(observe_project, session_trace, session_id=str(session_id))
    live_ch_store.add_trace(observe_project, kept_trace)
    live_ch_store.add_trace(
        other_project, other_project_trace, session_id=str(session_id)
    )

    before_list = _list_traces(auth_client, observe_project)
    assert before_list["count"] == 2
    assert {row["id"] for row in before_list["results"]} == {
        str(session_trace.id),
        str(kept_trace.id),
    }
    assert (
        auth_client.get(f"/tracer/trace/{session_trace.id}/").status_code
        == status.HTTP_200_OK
    )

    class _FakeReader:
        def remap_groups(self, table, ids):
            return {sid: sid for sid in ids}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(session_deletion, "sweep_deleted_sessions", lambda **kw: 0)
    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: True)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        _FakeReader,
    )
    monkeypatch.setattr(
        "tracer.services.public_query.session_traces.clickhouse_session_trace_ids",
        live_ch_store.trace_ids_for_session,
    )
    monkeypatch.setattr(
        span_writer,
        "tombstone_trace_spans",
        lambda project_id, trace_ids: sum(
            live_ch_store.remove_trace(project_id, trace_id) for trace_id in trace_ids
        ),
    )
    monkeypatch.setattr(
        span_tombstones.tombstone_trace_spans_task,
        "apply_async",
        lambda args, **kwargs: span_tombstones.tombstone_trace_spans_task._original_func(
            *args
        ),
    )
    monkeypatch.setattr(
        span_tombstones.tombstone_session_spans_task,
        "apply_async",
        lambda args, **kwargs: span_tombstones.tombstone_session_spans_task._original_func(
            *args
        ),
    )

    with (
        mock.patch(
            "tracer.views.trace_session._resolve_ch_session_fields",
            return_value={
                "project_id": observe_project.id,
                "canonical_session_id": str(session_id),
                "external_session_id": "ext-session",
                "first_seen": timezone.now(),
                "bookmarked": False,
                "display_name": None,
            },
        ),
        mock.patch(
            "tracer.services.clickhouse.v2.curated_writer._get_client",
            return_value=mock.Mock(),
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        delete_response = auth_client.delete(f"/tracer/trace-session/{session_id}/")

    assert delete_response.status_code == status.HTTP_204_NO_CONTENT

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 1
    assert [row["id"] for row in after_list["results"]] == [str(kept_trace.id)]
    assert (
        auth_client.get(f"/tracer/trace/{session_trace.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        auth_client.get(f"/tracer/trace/{kept_trace.id}/").status_code
        == status.HTTP_200_OK
    )

    assert Trace.all_objects.get(pk=session_trace.pk).deleted is True
    assert ObservationSpan.all_objects.get(pk=session_span.pk).deleted is True
    assert EvalLogger.all_objects.get(pk=eval_result.pk).deleted is True
    assert TraceAnnotation.all_objects.get(pk=trace_annotation.pk).deleted is True
    assert Trace.all_objects.get(pk=other_project_trace.pk).deleted is False


def test_tombstone_session_spans_retires_alias_and_ch_linked_pg_traces(
    auth_client,
    observe_project,
    live_ch_store,
    monkeypatch,
):
    survivor_id = uuid.uuid4()
    alias_id = uuid.uuid4()

    alias_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        session_id=alias_id,
        name="alias-trace",
    )
    ch_linked_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        session_id=None,
        name="ch-linked-trace",
    )
    pg_only_alias_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        session_id=alias_id,
        name="pg-only-alias-trace",
    )
    kept_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        name="kept-trace",
    )

    live_ch_store.add_trace(observe_project, alias_trace, session_id=str(alias_id))
    live_ch_store.add_trace(
        observe_project, ch_linked_trace, session_id=str(survivor_id)
    )
    live_ch_store.add_trace(observe_project, kept_trace)

    class _RemapReader:
        def remap_groups(self, table, ids):
            return {
                str(alias_id): str(survivor_id),
                str(survivor_id): str(survivor_id),
            }

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _RemapReader)
    monkeypatch.setattr(
        "tracer.services.public_query.session_traces.clickhouse_session_trace_ids",
        live_ch_store.trace_ids_for_session,
    )
    monkeypatch.setattr(
        span_writer,
        "tombstone_trace_spans",
        lambda project_id, trace_ids: sum(
            live_ch_store.remove_trace(project_id, trace_id) for trace_id in trace_ids
        ),
    )

    written = span_tombstones.tombstone_session_spans_task._original_func(
        str(observe_project.id), [str(survivor_id)]
    )
    assert written == 2

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 1
    assert [row["id"] for row in after_list["results"]] == [str(kept_trace.id)]
    for deleted_trace in (alias_trace, ch_linked_trace, pg_only_alias_trace):
        assert Trace.all_objects.get(pk=deleted_trace.pk).deleted is True
        assert (
            auth_client.get(f"/tracer/trace/{deleted_trace.id}/").status_code
            == status.HTTP_404_NOT_FOUND
        )
    assert (
        auth_client.get(f"/tracer/trace/{kept_trace.id}/").status_code
        == status.HTTP_200_OK
    )

    # Re-running the task is idempotent.
    assert (
        span_tombstones.tombstone_session_spans_task._original_func(
            str(observe_project.id), [str(survivor_id)]
        )
        == 0
    )


def test_tombstone_session_spans_pg_failure_aborts_before_ch_tombstone(
    observe_project,
    live_ch_store,
    monkeypatch,
):
    session_id = uuid.uuid4()
    session_trace = Trace.no_workspace_objects.create(
        project=observe_project,
        session_id=session_id,
        name="retry-trace",
    )
    live_ch_store.add_trace(observe_project, session_trace, session_id=str(session_id))

    class _FakeReader:
        def remap_groups(self, table, ids):
            return {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    tombstone_calls: list[list[str]] = []

    def fail_pg(*args, **kwargs):
        raise OperationalError("sensitive postgres detail")

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _FakeReader)
    monkeypatch.setattr(
        "tracer.services.public_query.session_traces.clickhouse_session_trace_ids",
        live_ch_store.trace_ids_for_session,
    )
    monkeypatch.setattr(trace_delete, "soft_delete_project_traces", fail_pg)
    monkeypatch.setattr(
        span_writer,
        "tombstone_trace_spans",
        lambda project_id, trace_ids: tombstone_calls.append(list(trace_ids)) or 0,
    )

    with capture_logs() as logs, pytest.raises(RuntimeError) as raised:
        span_tombstones.tombstone_session_spans_task._original_func(
            str(observe_project.id), [str(session_id)]
        )

    assert tombstone_calls == []
    assert "sensitive" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert (str(observe_project.id), str(session_trace.id)) in live_ch_store.live_spans
    (event,) = [
        entry for entry in logs if entry["event"] == "session_span_tombstone_failed"
    ]
    assert event["error_type"] == "OperationalError"


def _execute_and_evict_spans(live_ch_store: _LiveClickHouseStore):
    def _executor(client: FakeCH, action: PartitionAction, **kwargs):
        retention.execute(client, action, sleep=lambda _: None, **kwargs)
        if action.table.name != "spans":
            if action.kind == "drop":
                client.partitions[action.table.name] = [
                    entry
                    for entry in client.partitions.get(action.table.name, [])
                    if entry[0] != action.partition_id
                ]
            return
        if action.kind == "drop":
            live_ch_store.remove_partition(action.partition_id)
            client.partitions["spans"] = [
                entry
                for entry in client.partitions.get("spans", [])
                if entry[0] != action.partition_id
            ]
            client.projects.pop(("spans", action.partition_id), None)
            return
        removed_projects: set[str] = set()
        index = 0
        while f"p{index}" in action.params:
            removed_projects.update(
                str(project_id) for project_id in action.params[f"p{index}"]
            )
            index += 1
        live_ch_store.remove_partition(
            action.partition_id, project_ids=removed_projects
        )
        remaining_projects = [
            project_id
            for project_id in client.projects.get(("spans", action.partition_id), [])
            if str(project_id) not in removed_projects
        ]
        client.projects[("spans", action.partition_id)] = remaining_projects

    return _executor


def test_ch_trace_retention_policy_apply_removes_expired_traces_from_list_and_detail(
    auth_client,
    observe_project,
    organization,
    workspace,
    live_ch_store,
    settings,
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    long_org = Organization.objects.create(name="Long Retention Org")
    long_project = _create_project(long_org, workspace, "Long Project")

    dropped_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="dropped-trace"
    )
    deleted_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="deleted-trace"
    )
    fresh_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="fresh-trace"
    )
    long_org_trace = Trace.no_workspace_objects.create(
        project=long_project, name="long-org-trace"
    )

    dropped_span = _create_pg_span(observe_project, dropped_trace)
    deleted_span = _create_pg_span(observe_project, deleted_trace)

    live_ch_store.add_trace(observe_project, dropped_trace, partition_id="20261101")
    live_ch_store.add_trace(observe_project, deleted_trace, partition_id="20261102")
    live_ch_store.add_trace(observe_project, fresh_trace, partition_id="20261210")
    live_ch_store.add_trace(long_project, long_org_trace, partition_id="20261102")

    fake_ch = FakeCH(
        partitions={
            "spans": [("20261101", 100), ("20261102", 100), ("20261210", 100)]
        },
        projects={
            ("spans", "20261101"): [str(observe_project.id)],
            ("spans", "20261102"): [str(observe_project.id), str(long_project.id)],
            ("spans", "20261210"): [str(observe_project.id)],
        },
        span_traces=live_ch_store.span_traces_for_params,
        live_traces=live_ch_store.live_trace_ids,
    )
    windows = {str(organization.id): 30, str(long_org.id): 365}
    orgs = {
        str(observe_project.id): str(organization.id),
        str(long_project.id): str(long_org.id),
    }

    before_list = _list_traces(auth_client, observe_project)
    assert before_list["count"] == 3

    dry_run = retention.run(
        apply=False,
        max_bytes=1024**3,
        tables=[SPANS],
        client=fake_ch,
        now=RETENTION_NOW,
        mode="policy",
        resolver=windows.__getitem__,
        project_orgs=lambda ids: {pid: orgs[pid] for pid in ids if pid in orgs},
        cluster="",
    )
    assert dry_run["pg_traces_deleted"] == 0
    assert _list_traces(auth_client, observe_project)["count"] == 3
    assert RetentionPendingTrace.objects.count() == 0

    applied = retention.run(
        apply=True,
        max_bytes=1024**3,
        tables=[SPANS],
        client=fake_ch,
        now=RETENTION_NOW,
        mode="policy",
        resolver=windows.__getitem__,
        project_orgs=lambda ids: {pid: orgs[pid] for pid in ids if pid in orgs},
        cluster="",
        executor=_execute_and_evict_spans(live_ch_store),
    )
    assert applied["applied"] == 2
    assert applied["pg_traces_deleted"] == 2
    assert RetentionPendingTrace.objects.count() == 0

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 1
    assert [row["id"] for row in after_list["results"]] == [str(fresh_trace.id)]

    for expired_trace in (dropped_trace, deleted_trace):
        assert Trace.all_objects.get(pk=expired_trace.pk).deleted is True
        assert (
            auth_client.get(f"/tracer/trace/{expired_trace.id}/").status_code
            == status.HTTP_404_NOT_FOUND
        )
    assert ObservationSpan.all_objects.get(pk=dropped_span.pk).deleted is True
    assert ObservationSpan.all_objects.get(pk=deleted_span.pk).deleted is True
    assert Trace.all_objects.get(pk=long_org_trace.pk).deleted is False
    assert (
        auth_client.get(f"/tracer/trace/{fresh_trace.id}/").status_code
        == status.HTTP_200_OK
    )


def test_ch_trace_retention_retires_imported_trace_with_old_start_time_and_recent_created_at(
    auth_client,
    observe_project,
    organization,
    live_ch_store,
    settings,
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    imported_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="imported-backfill"
    )
    kept_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="fresh"
    )
    # Arrival time (created_at) is recent, while span start_time is in an expired partition.
    _set_created_at(imported_trace, datetime(2026, 12, 14, 18, tzinfo=UTC))
    _set_created_at(kept_trace, datetime(2026, 12, 14, 18, tzinfo=UTC))

    live_ch_store.add_trace(observe_project, imported_trace, partition_id="20261101")
    live_ch_store.add_trace(observe_project, kept_trace, partition_id="20261214")

    fake_ch = FakeCH(
        partitions={"spans": [("20261101", 100), ("20261214", 100)]},
        projects={
            ("spans", "20261101"): [str(observe_project.id)],
            ("spans", "20261214"): [str(observe_project.id)],
        },
        span_traces=live_ch_store.span_traces_for_params,
        live_traces=live_ch_store.live_trace_ids,
    )

    summary = retention.run(
        apply=True,
        max_bytes=1024**3,
        tables=[SPANS],
        client=fake_ch,
        now=RETENTION_NOW,
        mode="policy",
        resolver=lambda _org: 30,
        project_orgs=lambda ids: dict.fromkeys(ids, str(organization.id)),
        cluster="",
        executor=_execute_and_evict_spans(live_ch_store),
    )
    assert summary["applied"] == 1
    assert summary["pg_traces_deleted"] == 1

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 1
    assert [row["id"] for row in after_list["results"]] == [str(kept_trace.id)]
    assert (
        auth_client.get(f"/tracer/trace/{imported_trace.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        auth_client.get(f"/tracer/trace/{kept_trace.id}/").status_code
        == status.HTTP_200_OK
    )


def test_ch_trace_retention_keeps_trace_with_span_in_kept_partition_and_ignores_traces_table(
    auth_client,
    observe_project,
    organization,
    live_ch_store,
    settings,
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    spanning_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="spans-two-partitions"
    )
    dropped_only_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="dropped-only"
    )
    _set_created_at(spanning_trace, datetime(2026, 11, 1, 23, 59, tzinfo=UTC))
    _set_created_at(dropped_only_trace, datetime(2026, 11, 1, 10, tzinfo=UTC))

    # spanning_trace has one span in the dropped partition and one in a kept partition.
    live_ch_store.add_trace(observe_project, spanning_trace, partition_id="20261101")
    live_ch_store.add_trace(observe_project, spanning_trace, partition_id="20261210")
    live_ch_store.add_trace(
        observe_project, dropped_only_trace, partition_id="20261101"
    )

    fake_ch = FakeCH(
        partitions={
            "spans": [("20261101", 100), ("20261210", 100)],
            "traces": [("202610", 100)],
        },
        projects={
            ("spans", "20261101"): [str(observe_project.id)],
            ("spans", "20261210"): [str(observe_project.id)],
            ("traces", "202610"): [str(observe_project.id)],
        },
        span_traces=live_ch_store.span_traces_for_params,
        live_traces=live_ch_store.live_trace_ids,
    )
    common = {
        "max_bytes": 1024**3,
        "client": fake_ch,
        "now": RETENTION_NOW,
        "mode": "policy",
        "resolver": lambda _org: 30,
        "project_orgs": lambda ids: dict.fromkeys(ids, str(organization.id)),
        "cluster": "",
        "executor": _execute_and_evict_spans(live_ch_store),
    }

    # Dropping from the traces table alone leaves Postgres traces untouched.
    traces_only = retention.run(apply=True, tables=[TRACES], **common)
    assert traces_only["applied"] == 1
    assert traces_only["pg_traces_deleted"] == 0
    assert _list_traces(auth_client, observe_project)["count"] == 2

    # Dropping the expired spans partition retires dropped_only_trace but keeps spanning_trace.
    spans_run = retention.run(apply=True, tables=[SPANS], **common)
    assert spans_run["applied"] == 1
    assert spans_run["pg_traces_deleted"] == 1
    assert RetentionPendingTrace.objects.count() == 0

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 1
    assert [row["id"] for row in after_list["results"]] == [str(spanning_trace.id)]
    assert Trace.all_objects.get(pk=spanning_trace.pk).deleted is False
    assert (
        auth_client.get(f"/tracer/trace/{spanning_trace.id}/").status_code
        == status.HTTP_200_OK
    )
    assert Trace.all_objects.get(pk=dropped_only_trace.pk).deleted is True
    assert (
        auth_client.get(f"/tracer/trace/{dropped_only_trace.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_ch_trace_retention_recovers_after_postgres_failure_on_next_apply(
    auth_client,
    observe_project,
    organization,
    live_ch_store,
    settings,
    monkeypatch,
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    expired_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="pg-fail-then-recover"
    )
    kept_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="kept-trace"
    )
    expired_span = _create_pg_span(observe_project, expired_trace)

    live_ch_store.add_trace(observe_project, expired_trace, partition_id="20261101")
    live_ch_store.add_trace(observe_project, kept_trace, partition_id="20261210")

    fake_ch = FakeCH(
        partitions={"spans": [("20261101", 100), ("20261210", 100)]},
        projects={
            ("spans", "20261101"): [str(observe_project.id)],
            ("spans", "20261210"): [str(observe_project.id)],
        },
        span_traces=live_ch_store.span_traces_for_params,
        live_traces=live_ch_store.live_trace_ids,
    )
    common = {
        "max_bytes": 1024**3,
        "tables": [SPANS],
        "client": fake_ch,
        "now": RETENTION_NOW,
        "mode": "policy",
        "resolver": lambda _org: 30,
        "project_orgs": lambda ids: dict.fromkeys(ids, str(organization.id)),
        "cluster": "",
        "executor": _execute_and_evict_spans(live_ch_store),
    }

    assert _list_traces(auth_client, observe_project)["count"] == 2
    assert (
        auth_client.get(f"/tracer/trace/{expired_trace.id}/").status_code
        == status.HTTP_200_OK
    )

    original_update = QuerySet.update
    failed_once = {"triggered": False}

    def fail_trace_update_once(queryset, **kwargs):
        if queryset.model is Trace and not failed_once["triggered"]:
            failed_once["triggered"] = True
            raise OperationalError("connection dropped")
        return original_update(queryset, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(QuerySet, "update", fail_trace_update_once)
        with pytest.raises(OperationalError, match="connection dropped"):
            retention.run(apply=True, **common)

    # ClickHouse dropped the partition, Postgres rolled back, pending row survived.
    assert (
        auth_client.get(f"/tracer/trace/{expired_trace.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert Trace.all_objects.get(pk=expired_trace.pk).deleted is False
    assert RetentionPendingTrace.objects.filter(
        project_id=observe_project.id, trace_id=expired_trace.id
    ).exists()

    # Second --apply plans nothing new in ClickHouse, drains pending, restores agreement.
    recovered = retention.run(apply=True, **common)
    assert recovered["actions"] == []
    assert recovered["applied"] == 0
    assert recovered["pg_traces_deleted"] == 1
    assert RetentionPendingTrace.objects.count() == 0

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 1
    assert [row["id"] for row in after_list["results"]] == [str(kept_trace.id)]
    assert Trace.all_objects.get(pk=expired_trace.pk).deleted is True
    assert ObservationSpan.all_objects.get(pk=expired_span.pk).deleted is True
    assert (
        auth_client.get(f"/tracer/trace/{expired_trace.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        auth_client.get(f"/tracer/trace/{kept_trace.id}/").status_code
        == status.HTTP_200_OK
    )


def test_ch_trace_retention_fixed_drop_and_partition_scope(
    auth_client,
    observe_project,
    live_ch_store,
    settings,
):
    settings.TRACE_RETENTION_DAYS = 30
    settings.TRACE_RETENTION_GRACE_DAYS = 0

    in_partition_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="in-partition"
    )
    other_partition_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="other-partition"
    )
    fresh_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="fresh"
    )

    live_ch_store.add_trace(observe_project, in_partition_trace, partition_id="20260102")
    live_ch_store.add_trace(
        observe_project, other_partition_trace, partition_id="20260101"
    )
    live_ch_store.add_trace(observe_project, fresh_trace, partition_id="20261210")

    fake_ch = FakeCH(
        partitions={
            "spans": [("20260101", 10), ("20260102", 10), ("20261210", 10)]
        },
        span_traces=live_ch_store.span_traces_for_params,
        live_traces=live_ch_store.live_trace_ids,
    )

    summary = retention.run(
        apply=True,
        max_bytes=1024**3,
        tables=[SPANS],
        partition="20260102",
        client=fake_ch,
        now=RETENTION_NOW,
        mode="fixed",
        cluster="",
        executor=_execute_and_evict_spans(live_ch_store),
    )
    assert summary["applied"] == 1
    assert summary["pg_traces_deleted"] == 1

    after_list = _list_traces(auth_client, observe_project)
    assert after_list["count"] == 2
    assert {row["id"] for row in after_list["results"]} == {
        str(other_partition_trace.id),
        str(fresh_trace.id),
    }
    assert (
        auth_client.get(f"/tracer/trace/{in_partition_trace.id}/").status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert Trace.all_objects.get(pk=other_partition_trace.pk).deleted is False


def test_ch_trace_retention_refusal_leaves_pg_traces_untouched_and_preserves_pending_while_mutating(
    observe_project,
    live_ch_store,
    settings,
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    expired_trace = Trace.no_workspace_objects.create(
        project=observe_project, name="refused-trace"
    )
    live_ch_store.add_trace(observe_project, expired_trace, partition_id="20260101")

    fake_ch = FakeCH(
        partitions={"spans": [("20260101", 10)]},
        projects={("spans", "20260101"): [str(observe_project.id)]},
        pending=((1, 0),),
        span_traces=live_ch_store.span_traces_for_params,
        live_traces=live_ch_store.live_trace_ids,
    )
    summary = retention.run(
        apply=True,
        max_bytes=1024**3,
        tables=[SPANS],
        client=fake_ch,
        now=RETENTION_NOW,
        mode="policy",
        resolver=lambda _org: 30,
        project_orgs=lambda ids: dict.fromkeys(ids, "org-1"),
        cluster="",
        executor=mock.Mock(side_effect=RetentionRefused("pending mutation")),
    )
    assert summary["stopped"] == "pending mutation"
    assert summary["pg_traces_deleted"] == 0
    assert Trace.all_objects.get(pk=expired_trace.pk).deleted is False

    # While a spans mutation is still running, startup drain keeps still-live rows pending.
    assert drain_pending_pg_traces(fake_ch, check_mutations=True) == 0
    assert RetentionPendingTrace.objects.filter(
        project_id=observe_project.id, trace_id=expired_trace.id
    ).exists()

    # Once the mutation finishes and the span is gone, startup drain retires the trace.
    fake_ch.pending = [(0, 0)]
    live_ch_store.remove_partition("20260101")
    assert drain_pending_pg_traces(fake_ch, check_mutations=True) == 1
    assert Trace.all_objects.get(pk=expired_trace.pk).deleted is True
    assert RetentionPendingTrace.objects.count() == 0


def test_stage_and_drain_pending_pg_traces_batches_and_tolerates_missing_span_table(
    observe_project,
    monkeypatch,
):
    traces = [
        Trace.no_workspace_objects.create(
            project=observe_project, name=f"expired-{index}"
        )
        for index in range(5)
    ]

    action = PartitionAction(
        SPANS,
        "20260105",
        "drop",
        10,
        1,
        projects=frozenset({str(observe_project.id)}),
    )
    fake_ch = FakeCH(
        span_traces={
            "20260105": [
                (str(observe_project.id), str(trace_obj.id)) for trace_obj in traces
            ]
        },
        live_traces=set(),
    )

    staged = stage_pending_pg_traces(fake_ch, action, batch_size=2)
    assert staged == 5
    assert RetentionPendingTrace.objects.count() == 5

    original_update = QuerySet.update

    def fail_span_table(queryset, **kwargs):
        if queryset.model is ObservationSpan:
            raise ProgrammingError('relation "tracer_observation_span" does not exist')
        return original_update(queryset, **kwargs)

    monkeypatch.setattr(QuerySet, "update", fail_span_table)

    with capture_logs() as logs:
        deleted_count = drain_pending_pg_traces(fake_ch, batch_size=2)

    assert deleted_count == 5
    assert RetentionPendingTrace.objects.count() == 0
    for trace_obj in traces:
        assert Trace.all_objects.get(pk=trace_obj.pk).deleted is True
    span_warnings = [
        entry
        for entry in logs
        if entry["event"] == "ch_trace_retention_pg_spans_skipped"
    ]
    assert len(span_warnings) == 1
