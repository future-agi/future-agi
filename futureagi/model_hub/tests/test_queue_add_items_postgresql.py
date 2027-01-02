"""PostgreSQL queue identity and writer serialization, without ClickHouse I/O."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.services.bulk_selection import ResolveResult
from model_hub.views import annotation_queues as views
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

TELEMETRY = ("trace", "observation_span", "trace_session")
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def queue(organization, workspace):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks and partial unique indexes")
    return AnnotationQueue.objects.create(
        name="Shared queue", organization=organization, workspace=workspace
    )


@pytest.fixture
def source_id(monkeypatch):
    # These IDs are soft references; fake the source store only. Both endpoint
    # writers, identity queries, ordering, DB constraints and commits are real.
    selected_id = str(uuid4())

    def resolve_items(items, *, project_id, **kwargs):
        return {
            (item["source_type"], item["source_id"]): SimpleNamespace(
                id=item["source_id"], project_id=project_id
            )
            for item in items
        }

    def resolve_filter(**kwargs):
        return ResolveResult(ids=[selected_id], total_matching=1, truncated=False)

    for kind in TELEMETRY:
        monkeypatch.setitem(views.FILTER_MODE_RESOLVERS, kind, resolve_filter)
    monkeypatch.setattr(views, "resolve_source_objects_bulk", resolve_items)
    monkeypatch.setattr(
        views,
        "filter_available_source_ids_for_annotation",
        lambda kind, ids, **kw: (ids, 0, None, {}),
    )
    return selected_id


def add(queue, user, kind, project, source_id, mode):
    if mode == "explicit":
        payload = {
            "items": [{"source_type": kind, "source_id": source_id}],
            "project_id": str(project),
        }
    else:
        payload = {
            "selection": {
                "mode": "filter",
                "source_type": kind,
                "project_id": str(project),
            }
        }
    raw = APIRequestFactory().post("/add-items/", payload, format="json")
    request = Request(raw, parsers=[JSONParser()])
    request.user, request.organization, request.workspace = (
        user,
        queue.organization,
        queue.workspace,
    )
    response = views.QueueItemViewSet().add_items(request, queue_id=queue.pk)
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["errors"] == []
    return result["added"], result["duplicates"]


@pytest.mark.parametrize("kind", TELEMETRY)
@pytest.mark.parametrize("second", ["filter", "explicit"])
def test_project_is_part_of_telemetry_identity(queue, user, source_id, kind, second):
    first = "explicit" if second == "filter" else "filter"
    a, b = uuid4(), uuid4()
    assert add(queue, user, kind, a, source_id, first) == (1, 0)
    assert add(queue, user, kind, b, source_id, second) == (1, 0)
    assert add(queue, user, kind, a, source_id, second) == (0, 1)
    assert add(queue, user, kind, b, source_id, first) == (0, 1)
    items = QueueItem.objects.filter(queue=queue).order_by("order")
    assert list(items.values_list("project_id", "order")) == [(a, 1), (b, 2)]


@pytest.mark.parametrize("kind", TELEMETRY)
def test_legacy_unknown_project_has_separate_unique_namespace(
    queue, user, source_id, kind
):
    fields = {
        "queue": queue,
        "organization": queue.organization,
        "workspace": queue.workspace,
        "source_type": kind,
        f"{kind}_id": source_id,
    }
    legacy = QueueItem.objects.create(**fields)
    project = uuid4()
    assert add(queue, user, kind, project, source_id, "explicit") == (1, 0)
    for scope in (None, project):
        with pytest.raises(IntegrityError), transaction.atomic():
            QueueItem.objects.create(**fields, project_id=scope)
    legacy.refresh_from_db()
    assert legacy.project_id is None and not legacy.deleted
    QueueItem.objects.filter(**fields, project_id=project).update(deleted=True)
    assert add(queue, user, kind, project, source_id, "filter") == (1, 0)


@pytest.mark.parametrize("first_mode", ["filter", "explicit"])
@pytest.mark.parametrize("overlap", [False, True], ids=["disjoint", "overlapping"])
def test_racing_explicit_writer_rechecks_committed_suffix(
    queue, user, source_id, monkeypatch, first_mode, overlap
):
    project = uuid4()
    second_id = source_id if overlap else str(uuid4())
    first_at_insert, second_at_lock_or_insert = Event(), Event()
    original = views._finalize_bulk_add

    def finalize(*args, **kwargs):
        if not first_at_insert.is_set():
            first_at_insert.set()
            assert second_at_lock_or_insert.wait(10)
        else:
            # Unlocked regression path: both writers have now allocated order 1.
            second_at_lock_or_insert.set()
        return original(*args, **kwargs)

    def write(mode, value, second=False):
        def notice_lock(execute, sql, params, many, context):
            if (
                second
                and "FOR UPDATE" in sql.upper()
                and "model_hub_annotationqueue" in sql
            ):
                second_at_lock_or_insert.set()
            return execute(sql, params, many, context)

        set_workspace_context(
            workspace=queue.workspace, organization=queue.organization, user=user
        )
        try:
            with connection.execute_wrapper(notice_lock):
                return add(queue, user, "trace", project, value, mode)
        finally:
            clear_workspace_context()
            connections.close_all()

    monkeypatch.setattr(views, "_finalize_bulk_add", finalize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write, first_mode, source_id)
        assert first_at_insert.wait(10)
        second = pool.submit(write, "explicit", second_id, True)
        assert first.result(timeout=20) == (1, 0)
        assert second.result(timeout=20) == ((0, 1) if overlap else (1, 0))

    stored = (
        QueueItem.objects.filter(queue=queue)
        .order_by("order")
        .values_list("order", "trace_id")
    )
    expected = [(1, source_id)] if overlap else [(1, source_id), (2, second_id)]
    assert [(order, str(pk)) for order, pk in stored] == expected


def test_explicit_assignment_failure_rolls_back_insert(
    queue, user, source_id, monkeypatch
):
    queue.auto_assign = True
    queue.save(update_fields=["auto_assign"])

    def fail_after_insert(*args):
        assert QueueItem.objects.filter(queue=queue).exists()
        raise RuntimeError("assignment failed")

    monkeypatch.setattr(views, "assign_items_to_all_annotators", fail_after_insert)
    with pytest.raises(RuntimeError, match="assignment failed"):
        add(queue, user, "trace", uuid4(), source_id, "explicit")
    assert not QueueItem.objects.filter(queue=queue).exists()
