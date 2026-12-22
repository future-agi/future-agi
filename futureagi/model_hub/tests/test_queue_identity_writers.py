"""Every queue-item writer agrees on project-scoped telemetry identity.

Collector IDs are unique only within a project, so a queue may hold one row per
(project, id) plus one legacy row whose project is unknown. add-items already
dedups on (project, id); these cases cover the other writers: the single-item
POST, the default-queue get-or-create used by score writes, and automation rules.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import serializers
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    AutomationRule,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.serializers import annotation_queues as queue_serializers
from model_hub.tests.test_automation_rules_e2e import (
    _allow_automation_rule_entitlements_if_available,
    _create_project,
    _create_queue,
    _create_trace,
    _rules_url,
)
from model_hub.tests.test_queue_add_items_postgresql import (
    TELEMETRY,
    add,
)
from model_hub.tests.test_queue_add_items_postgresql import (
    queue as queue,  # noqa: F401
)
from model_hub.tests.test_queue_add_items_postgresql import (
    source_id as source_id,  # noqa: F401
)
from model_hub.utils import annotation_queue_helpers as helpers
from model_hub.views import annotation_queues as views
from model_hub.views.scores import _auto_create_queue_items_for_default_queues
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)


def _item(target_queue, kind, source, project, order=1):
    return QueueItem.objects.create(
        queue=target_queue,
        organization=target_queue.organization,
        workspace=target_queue.workspace,
        source_type=kind,
        project_id=project,
        order=order,
        **{f"{kind}_id": source},
    )


def _star_label(organization, workspace, project):
    return AnnotationsLabels.objects.create(
        name="Quality Rating",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )


def _default_queue(organization, workspace, project, user, label):
    default_queue = AnnotationQueue.no_workspace_objects.create(
        name=f"Default - {project.name}",
        is_default=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        project=project,
        created_by=user,
    )
    AnnotationQueueLabel.objects.create(queue=default_queue, label=label)
    return default_queue


def _single_create(target_queue, user, kind, source, monkeypatch, project):
    """POST queues/<id>/items/ through the viewset, the source store faked."""
    monkeypatch.setattr(
        queue_serializers,
        "resolve_source_object",
        lambda source_type, sid, **kw: SimpleNamespace(id=sid, project_id=project),
    )
    raw = APIRequestFactory().post(
        "/items/", {"source_type": kind, "source_id": source}, format="json"
    )
    request = Request(raw, parsers=[JSONParser()])
    request.user, request.organization, request.workspace = (
        user,
        target_queue.organization,
        target_queue.workspace,
    )
    view = views.QueueItemViewSet(
        request=request,
        kwargs={"queue_id": target_queue.pk},
        format_kwarg=None,
        action="create",
    )
    return view.create(request, queue_id=target_queue.pk)


# --- P1: single-item POST ---------------------------------------------------


@pytest.mark.parametrize("kind", TELEMETRY)
def test_single_create_stamps_project_and_add_items_sees_it(
    queue,  # noqa: F811
    user,
    source_id,  # noqa: F811
    kind,
    monkeypatch,
):
    project = uuid4()
    response = _single_create(queue, user, kind, source_id, monkeypatch, project)
    assert response.status_code == 201, response.data
    item = QueueItem.objects.get(queue=queue, deleted=False)
    assert item.project_id == project

    # The same (project, id) is a duplicate for both add-items modes.
    assert add(queue, user, kind, project, source_id, "explicit") == (0, 1)
    assert add(queue, user, kind, project, source_id, "filter") == (0, 1)
    assert QueueItem.objects.filter(queue=queue, deleted=False).count() == 1


@pytest.mark.parametrize("kind", TELEMETRY)
def test_single_create_dedups_on_project_not_bare_id(
    queue,  # noqa: F811
    user,
    source_id,  # noqa: F811
    kind,
    monkeypatch,
):
    a, b = uuid4(), uuid4()
    _item(queue, kind, source_id, a)

    response = _single_create(queue, user, kind, source_id, monkeypatch, b)
    assert response.status_code == 201, response.data
    with pytest.raises(serializers.ValidationError):
        _single_create(queue, user, kind, source_id, monkeypatch, a)
    rows = QueueItem.objects.filter(queue=queue, deleted=False)
    assert set(rows.values_list("project_id", flat=True)) == {a, b}


@pytest.mark.parametrize("kind", TELEMETRY)
def test_single_create_refuses_a_source_without_a_project(
    queue,  # noqa: F811
    user,
    source_id,  # noqa: F811
    kind,
    monkeypatch,
):
    with pytest.raises(serializers.ValidationError):
        _single_create(queue, user, kind, source_id, monkeypatch, None)
    assert not QueueItem.objects.filter(queue=queue).exists()


# --- P1: default-queue get-or-create ----------------------------------------


@pytest.mark.parametrize("kind", TELEMETRY)
def test_default_queue_item_prefers_stamped_row_then_legacy_row(
    queue,  # noqa: F811
    source_id,  # noqa: F811
    kind,
    monkeypatch,
):
    project = _create_project(queue.organization, queue.workspace, name="Primary")
    other_project = _create_project(queue.organization, queue.workspace, name="Other")
    legacy = _item(queue, kind, source_id, None, order=1)
    stamped = _item(queue, kind, source_id, project.id, order=2)
    monkeypatch.setattr(
        helpers, "resolve_default_queue_for_source", lambda *a, **kw: queue
    )
    source = SimpleNamespace(id=source_id, project_id=project.id, project=project)

    def resolve():
        return helpers.resolve_default_queue_item_for_source(
            kind, source, queue.organization, None
        )

    assert resolve().pk == stamped.pk
    stamped.deleted = True
    stamped.save(update_fields=["deleted"])
    assert resolve().pk == legacy.pk
    legacy.deleted = True
    legacy.save(update_fields=["deleted"])
    created = resolve()
    assert created.pk not in {legacy.pk, stamped.pk}
    assert created.project_id == project.id
    # Another project's copy of the id never resolves to this row.
    other = SimpleNamespace(
        id=source_id, project_id=other_project.id, project=other_project
    )
    assert (
        helpers.resolve_default_queue_item_for_source(
            kind, other, queue.organization, None
        ).project_id
        == other_project.id
    )


def test_score_default_queue_item_tolerates_legacy_and_stamped_rows(
    user, organization, workspace
):
    project = _create_project(organization, workspace, name="Scoped")
    span_id = f"span_{uuid4().hex[:16]}"
    span = SimpleNamespace(
        id=span_id, pk=span_id, project_id=project.id, project=project
    )
    label = _star_label(organization, workspace, project)
    clear_workspace_context()
    default = _default_queue(organization, workspace, project, user, label)
    _item(default, "observation_span", span.id, None, order=1)
    stamped = _item(default, "observation_span", span.id, project.id, order=2)

    # Before: get_or_create(queue, source, id) matched both rows and raised
    # MultipleObjectsReturned, failing the score write with a 500.
    _auto_create_queue_items_for_default_queues(
        "observation_span", span, [label.id], organization
    )
    rows = QueueItem.no_workspace_objects.filter(queue=default, deleted=False)
    assert rows.count() == 2
    assert stamped.pk in set(rows.values_list("pk", flat=True))


# --- P2: automation-rule writers --------------------------------------------


@pytest.mark.parametrize("kind", TELEMETRY)
def test_filter_mode_rule_dedups_and_rereads_by_project(
    queue,  # noqa: F811
    source_id,  # noqa: F811
    kind,
    monkeypatch,
):
    a, b = uuid4(), uuid4()
    _item(queue, kind, source_id, a)
    rule = SimpleNamespace(
        pk=uuid4(),
        source_type=kind,
        queue=queue,
        queue_id=queue.pk,
        organization=queue.organization,
        conditions={},
        sampling_rate=100,
    )
    finalized = []
    monkeypatch.setattr(
        helpers,
        "_finalize_automation_items",
        lambda rule, items: finalized.extend(items),
    )
    monkeypatch.setattr(helpers, "_update_rule_stats", lambda rule, added=0: None)

    def run(project):
        return helpers._add_source_ids_to_queue(
            rule, [source_id], 1, project_id=str(project)
        )

    result = run(b)
    assert (result["added"], result["duplicates"]) == (1, 0), result
    assert [item.project_id for item in finalized] == [b]
    result = run(a)
    assert (result["added"], result["duplicates"]) == (0, 1), result
    assert [item.project_id for item in finalized] == [b]
    rows = QueueItem.objects.filter(queue=queue, deleted=False).order_by("order")
    assert list(rows.values_list("project_id", "order")) == [(a, 1), (b, 2)]


def test_legacy_condition_rule_dedups_by_project_under_the_queue_lock(
    auth_client, organization, workspace, user
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks and partial unique indexes")
    project = _create_project(organization, workspace, name="Scoped rule project")
    trace = _create_trace(project, name="alpha trace")
    queue_id = _create_queue(auth_client, name="Scoped rule queue")
    AnnotationQueue.objects.filter(pk=queue_id).update(project=project)
    target_queue = AnnotationQueue.objects.get(pk=queue_id)
    other_project = uuid4()
    _item(target_queue, "trace", trace.id, other_project)

    with _allow_automation_rule_entitlements_if_available():
        response = auth_client.post(
            _rules_url(queue_id),
            {
                "name": "Scoped legacy rule",
                "source_type": "trace",
                "conditions": {
                    "rules": [{"field": "name", "op": "equals", "value": "alpha trace"}]
                },
                "enabled": True,
            },
            format="json",
        )
        assert response.status_code == 201, response.data
        rule = AutomationRule.objects.get(pk=response.data["id"])
        with CaptureQueriesContext(connection) as queries:
            result = helpers.evaluate_rule(rule, user=user)
    assert (result["added"], result["duplicates"]) == (1, 0), result
    rows = QueueItem.objects.filter(queue=target_queue, deleted=False)
    assert set(rows.values_list("project_id", flat=True)) == {other_project, project.id}

    # The same-rule lock covers only the rule row; queue identity is enforced
    # by the (queue, project, id) partial unique index, and the generated-pk
    # re-read keeps `added` exact under a lost race. The lock still precedes
    # every queue-item read.
    sql = [q["sql"] for q in queries.captured_queries]
    lock = next(i for i, s in enumerate(sql) if "FOR UPDATE" in s)
    item_reads = [
        i
        for i, s in enumerate(sql)
        if s.lstrip().startswith("SELECT") and "model_hub_queueitem" in s
    ]
    assert item_reads and min(item_reads) > lock
