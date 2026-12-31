"""Tests for the 0117 QueueItem.project backfill (RunPython).

The migration resolves each NULL-project tracer source's project from TrajectDB.
Tests call the migration's backfill function directly with the live app registry,
over spans stored for them.
"""

from __future__ import annotations

import importlib
import os
import uuid
from datetime import UTC, datetime

import pytest
from django.apps import apps as django_apps

from accounts.models.organization import Organization
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueStatusChoices,
    QueueItem,
)
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus
from tracer.models.project import Project
from tracer.services.trajectdb.apply_schema import TrajectDBHTTP
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.django_db

_migration = importlib.import_module(
    "model_hub.migrations.0117_backfill_queueitem_project"
)
START = datetime(2026, 12, 1, 9, tzinfo=UTC)


@pytest.fixture(autouse=True)
def statements(monkeypatch):
    """The store the migration is pointed at: each (SQL, answer) of it."""
    monkeypatch.setenv(
        "TRAJECTDB_URL", os.getenv("TRAJECTDB_URL") or get_trajectdb_client().base_url
    )
    sent: list[tuple[str, str]] = []
    execute = TrajectDBHTTP.execute

    def recorded(self, sql):
        answer = execute(self, sql)
        sent.append((sql, answer))
        return answer

    monkeypatch.setattr(TrajectDBHTTP, "execute", recorded)
    return sent


def _run_backfill():
    _migration.backfill_queueitem_project(django_apps, None)


def _make_project(*, organization, workspace, name="backfill-proj"):
    return Project.objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def item(organization, workspace, user):
    """Adds an item of a queue, without a project."""
    queue = AnnotationQueue.objects.create(
        name=f"q-{uuid.uuid4().hex[:8]}",
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )

    def add(source_type, **source):
        return QueueItem.objects.create(
            queue=queue,
            source_type=source_type.value,
            organization=organization,
            workspace=workspace,
            status=QueueItemStatus.PENDING.value,
            **source,
        )

    return add


def _store_span(project, *, span_id=None, trace_id=None, session_id=None):
    seed_spans(
        [
            {
                "project_id": str(project.id),
                "trace_id": trace_id or str(uuid.uuid4()),
                "id": span_id or f"span-{uuid.uuid4().hex[:12]}",
                "trace_session_id": session_id,
                "name": "root",
                "observation_type": "llm",
                "status": "OK",
                "start_time": START,
                "end_time": START,
            }
        ]
    )


def _project_of(queue_item):
    queue_item.refresh_from_db()
    return queue_item.project_id


def _span_item(item, span_id):
    return item(QueueItemSourceType.OBSERVATION_SPAN, observation_span_id=span_id)


def test_stamps_all_tracer_kinds_from_the_store(organization, workspace, item):
    """span / trace / session items resolve their project and get stamped."""
    project = _make_project(organization=organization, workspace=workspace)
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    trace_id, session_id = str(uuid.uuid4()), str(uuid.uuid4())
    _store_span(project, span_id=span_id)
    _store_span(project, trace_id=trace_id)
    _store_span(project, session_id=session_id)
    items = [
        _span_item(item, span_id),
        item(QueueItemSourceType.TRACE, trace_id=trace_id),
        item(QueueItemSourceType.TRACE_SESSION, trace_session_id=session_id),
    ]

    _run_backfill()

    assert [_project_of(one) for one in items] == [project.id] * 3


def test_unresolvable_source_left_null(item):
    unknown = _span_item(item, f"span-{uuid.uuid4().hex[:12]}")
    _run_backfill()
    assert _project_of(unknown) is None


def test_project_in_other_org_left_null(workspace, item):
    """Fail-closed org guard: a resolved project in a DIFFERENT org is never
    stamped — a wrong project would make the scoped read miss the source."""
    other_org = Organization.objects.create(name="Other Org")
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    _store_span(
        _make_project(organization=other_org, workspace=workspace), span_id=span_id
    )
    foreign = _span_item(item, span_id)
    _run_backfill()
    assert _project_of(foreign) is None


def test_store_outage_is_fail_open(organization, workspace, item, monkeypatch):
    """An outage during migrate must not raise (it would block the deploy);
    the row simply stays NULL for a later run."""
    project = _make_project(organization=organization, workspace=workspace)
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    _store_span(project, span_id=span_id)
    waiting = _span_item(item, span_id)

    def down(self, sql):
        raise RuntimeError("store unreachable")

    with monkeypatch.context() as patched:
        patched.setattr(TrajectDBHTTP, "execute", down)
        _run_backfill()  # must not raise
    assert _project_of(waiting) is None

    _run_backfill()
    assert _project_of(waiting) == project.id


def test_rerun_is_idempotent(organization, workspace, item, statements):
    """After the first run stamps a row, a second run finds nothing to do."""
    project = _make_project(organization=organization, workspace=workspace)
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    _store_span(project, span_id=span_id)
    stamped = _span_item(item, span_id)

    _run_backfill()
    assert len(statements) == 1
    _run_backfill()  # row is scoped now → filter matches nothing → no read
    assert len(statements) == 1
    assert _project_of(stamped) == project.id


@pytest.mark.parametrize(
    "hostile", ["x\\", "x\\') OR (1=1) --", "x') OR (1=1) --", "x'"]
)
def test_an_id_of_a_sender_stays_a_text(
    organization, workspace, item, statements, hostile
):
    """A hostile id neither breaks the batch nor reaches another row."""
    project = _make_project(organization=organization, workspace=workspace)
    span_id = f"span-{uuid.uuid4().hex[:12]}"
    _store_span(project, span_id=span_id)
    odd = _span_item(item, hostile)

    # Nothing has this id. A statement it changed would return other rows.
    assert _migration._resolve_projects_via_trajectdb({hostile: [odd]}, {}, {}) == {}
    ((_, answer),) = statements
    assert answer.strip() == ""

    plain = _span_item(item, span_id)
    _run_backfill()
    assert _project_of(plain) == project.id
    assert _project_of(odd) is None
