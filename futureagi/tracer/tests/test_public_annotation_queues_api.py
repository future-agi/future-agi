# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Endpoint tests for the public annotation queue API.

Under ``/tracer/public/v1/projects/<project_id>/annotation-queues/``: list the
project's queues, list a queue's items, add traces, spans and sessions, and
complete an item. Adding and completing run the in-app code, so these tests
fake only the ClickHouse source lookup (``resolve_source_objects_bulk``) and
keep the app's own scoping, duplicate and role rules real.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from model_hub.utils.annotation_queue_helpers import TRACE_IN_PROGRESS_ADD_ERROR
from tfc.constants.levels import Level
from tracer.models.trace import Trace
from tracer.services.clickhouse.application_read_policy import (
    application_read_settings,
    is_application_read,
)
from tracer.services.public_query.service import _timeout_ms
from tracer.tests.test_public_api_viewer_write import _mint, _person

# Fixtures and helpers shared with the rest of the public query API tests.
from tracer.tests.test_public_query_api import (  # noqa: F401
    _project,
    api_key,
    key_client,
)

BASE = "/tracer/public/v1/projects"
RESOLVE = "model_hub.views.annotation_queues.resolve_source_objects_bulk"
PREVIEW = "model_hub.views.annotation_queues.preview_payload_for_source"
COVERAGE = "model_hub.views.annotation_queues._item_has_required_label_coverage"
NEXT_ITEM = "model_hub.views.annotation_queues.QueueItemViewSet._get_next_pending_item"
CH_READER = "tracer.services.clickhouse.v2.get_reader"
UNAVAILABLE = "Annotation queues are temporarily unavailable."
WORKSPACE_WRITE_DENIED = "Write access denied to this workspace"


def _queues_url(project):
    return f"{BASE}/{project.id}/annotation-queues/"


def _items_url(project, queue):
    queue_id = getattr(queue, "id", queue)
    return f"{BASE}/{project.id}/annotation-queues/{queue_id}/items/"


def _complete_url(project, queue, item):
    return f"{_items_url(project, queue)}{item.id}/complete/"


def _queue(project, name="Queue", **extra):
    return AnnotationQueue.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:6]}",
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        status=extra.pop("status", AnnotationQueueStatusChoices.ACTIVE.value),
        **extra,
    )


def _member(queue, person, role):
    return AnnotationQueueAnnotator.objects.create(
        queue=queue, user=person, role=role, roles=[role]
    )


def _item(queue, span_id=None, **extra):
    project = queue.project
    span_id = span_id or uuid.uuid4().hex[:16]
    return QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span_id=span_id,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        **extra,
    )


def _resolver(project, *known):
    """A source lookup that knows only ``known`` (type, id) of ``project``."""
    objects = {
        (source_type, str(source_id)): SimpleNamespace(
            pk=source_id, id=source_id, project_id=project.id, root_span=None
        )
        for source_type, source_id in known
    }

    def resolve(items_data, **kwargs):
        return {
            (item["source_type"], str(item["source_id"])): objects[
                (item["source_type"], str(item["source_id"]))
            ]
            for item in items_data
            if (item["source_type"], str(item["source_id"])) in objects
        }

    return patch(RESOLVE, side_effect=resolve)


def _read_cap():
    """Whether a ClickHouse read now is an application read, and its server cap."""
    return is_application_read(), application_read_settings({})["max_execution_time"]


def _assert_completes_own_item(client, queue, person, project):
    """Positive control: the same key completes an item of its own on this route,
    so a following 404 means refused, not a route that isn't there."""
    own = _annotated(queue, person, project)
    response = client.post(_complete_url(project, queue, own))
    assert response.status_code == status.HTTP_200_OK, response.content


def _annotated(queue, person, project):
    """A trace item of ``queue`` that ``person`` has scored on a required label."""
    label = AnnotationsLabels.objects.create(
        name=f"label-{uuid.uuid4().hex[:6]}",
        type="thumbs_up_down",
        settings={},
        organization=project.organization,
        workspace=project.workspace,
        project=project,
    )
    AnnotationQueueLabel.objects.create(
        queue=queue, label=label, order=0, required=True
    )
    trace = Trace.no_workspace_objects.create(project=project, name="t")
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        trace=trace,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
    )
    Score.objects.create(
        source_type=QueueItemSourceType.TRACE.value,
        trace=trace,
        label=label,
        annotator=person,
        value={"value": "up"},
        score_source="human",
        queue_item=item,
        organization=project.organization,
        workspace=project.workspace,
    )
    return item


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace, "Queues")


@pytest.fixture
def sibling(organization, workspace):
    return _project(organization, workspace, "Sibling")


@pytest.fixture
def foreign(user):
    org = Organization.objects.create(name="Other Org")
    ws = Workspace.no_workspace_objects.create(
        name="Other WS",
        organization=org,
        created_by=user,
        is_default=True,
        is_active=True,
    )
    return _project(org, ws, "Foreign")


@pytest.fixture
def member(organization, workspace, user):
    return _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)


@pytest.fixture
def manager_queue(project, user):
    queue = _queue(project)
    _member(queue, user, AnnotatorRole.MANAGER.value)
    return queue


class TestReads:
    def test_observe_read_key_lists_queues_with_counts(
        self, member, organization, workspace, project, sibling
    ):
        key = _mint(member, organization, workspace, scope="observe:read")
        queue = _queue(project, description="d")
        _item(queue)
        done = _item(queue)
        QueueItem.no_workspace_objects.filter(pk=done.pk).update(
            status=QueueItemStatus.COMPLETED.value
        )
        _queue(sibling)
        response = key.client.get(_queues_url(project))
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert [row["id"] for row in body["data"]] == [str(queue.id)]
        row = body["data"][0]
        assert row["name"] == queue.name
        assert row["description"] == "d"
        assert row["status"] == "active"
        assert row["item_counts"] == {
            "pending": 1,
            "in_progress": 0,
            "completed": 1,
            "skipped": 0,
        }
        assert row["created_at"]
        assert body["has_more"] is False

    def test_queue_list_pages_with_a_cursor(self, key_client, project):
        queues = [_queue(project, name=f"Q{i}") for i in range(3)]
        first = key_client.get(_queues_url(project), {"limit": 2}).json()
        assert first["has_more"] is True and first["next_cursor"]
        second = key_client.get(
            _queues_url(project), {"limit": 2, "cursor": first["next_cursor"]}
        ).json()
        ids = [r["id"] for r in first["data"]] + [r["id"] for r in second["data"]]
        assert ids == [str(q.id) for q in queues]
        assert second["has_more"] is False

    def test_observe_read_key_lists_items_and_filters_by_status(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace, scope="observe:read")
        queue = _queue(project)
        pending, other = _item(queue, "span-a"), _item(queue, "span-b")
        QueueItem.no_workspace_objects.filter(pk=other.pk).update(
            status=QueueItemStatus.COMPLETED.value
        )
        everything = key.client.get(_items_url(project, queue)).json()
        assert {r["id"] for r in everything["data"]} == {
            str(pending.id),
            str(other.id),
        }
        row = next(r for r in everything["data"] if r["id"] == str(pending.id))
        assert row["object_type"] == "span"
        assert row["object_id"] == "span-a"
        assert row["status"] == "pending"
        assert row["created_at"]
        done = key.client.get(
            _items_url(project, queue), {"status": "completed"}
        ).json()
        assert [r["id"] for r in done["data"]] == [str(other.id)]

    def test_items_of_another_project_in_the_queue_are_not_listed(
        self, key_client, project, sibling
    ):
        queue = _queue(project)
        mine = _item(queue, "span-mine")
        QueueItem.no_workspace_objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id="span-theirs",
            project=sibling,
            organization=sibling.organization,
            workspace=sibling.workspace,
        )
        response = key_client.get(_items_url(project, queue))
        assert response.status_code == status.HTTP_200_OK, response.content
        assert [r["id"] for r in response.json()["data"]] == [str(mine.id)]

    def test_bad_status_filter_is_400(self, key_client, project):
        queue = _queue(project)
        response = key_client.get(_items_url(project, queue), {"status": "nope"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_cross_org_project_is_404_on_every_route(
        self, key_client, foreign, project
    ):
        own_queue = _queue(project)
        assert key_client.get(_queues_url(project)).status_code == status.HTTP_200_OK
        assert (
            key_client.get(_items_url(project, own_queue)).status_code
            == status.HTTP_200_OK
        )
        queue = _queue(foreign)
        item = _item(queue)
        assert (
            key_client.get(_queues_url(foreign)).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            key_client.get(_items_url(foreign, queue)).status_code
            == status.HTTP_404_NOT_FOUND
        )
        body = {"items": [{"object_type": "span", "object_id": "x"}]}
        assert (
            key_client.post(_items_url(foreign, queue), body, format="json").status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            key_client.post(_complete_url(foreign, queue, item)).status_code
            == status.HTTP_404_NOT_FOUND
        )

    def test_queue_of_another_project_is_404(self, key_client, project, sibling):
        queue = _queue(sibling)
        item = _item(queue)
        missing = key_client.get(_items_url(project, uuid.uuid4()))
        hidden = key_client.get(_items_url(project, queue))
        assert missing.status_code == hidden.status_code == status.HTTP_404_NOT_FOUND
        assert missing.json() == hidden.json()
        posted = key_client.post(
            _items_url(project, queue),
            {"items": [{"object_type": "span", "object_id": "x"}]},
            format="json",
        )
        assert posted.status_code == status.HTTP_404_NOT_FOUND
        done = key_client.post(_complete_url(project, queue, item))
        assert done.status_code == status.HTTP_404_NOT_FOUND


class TestAddItems:
    def test_full_key_adds_trace_span_and_session(
        self, key_client, project, manager_queue
    ):
        trace, span, session = (uuid.uuid4(), "span-1", uuid.uuid4())
        body = {
            "items": [
                {"object_type": "trace", "object_id": str(trace)},
                {"object_type": "span", "object_id": span},
                {"object_type": "session", "object_id": str(session)},
            ]
        }
        with (
            _resolver(
                project,
                ("trace", trace),
                ("observation_span", span),
                ("trace_session", session),
            ) as resolve,
            patch(PREVIEW, return_value=None),
        ):
            response = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()
        assert result["added"] == 3
        assert result["unchanged"] == 0
        assert result["not_found"] == []
        assert resolve.call_args.kwargs["project_id"] == str(project.id)
        listed = key_client.get(_items_url(project, manager_queue)).json()["data"]
        assert {(r["object_type"], r["object_id"]) for r in listed} == {
            ("trace", str(trace)),
            ("span", span),
            ("session", str(session)),
        }

    def test_foreign_and_unknown_ids_are_reported_and_not_added(
        self, key_client, project, sibling, manager_queue
    ):
        mine, theirs = uuid.uuid4(), uuid.uuid4()
        body = {
            "items": [
                {"object_type": "trace", "object_id": str(mine)},
                {"object_type": "trace", "object_id": str(theirs)},
                {"object_type": "trace", "object_id": str(uuid.uuid4())},
            ]
        }
        # The lookup finds the other project's trace too; the app's own project
        # check must still refuse it.
        other = SimpleNamespace(pk=theirs, id=theirs, project_id=sibling.id)
        found = SimpleNamespace(pk=mine, id=mine, project_id=project.id, root_span=None)
        with (
            patch(
                RESOLVE,
                return_value={
                    ("trace", str(mine)): found,
                    ("trace", str(theirs)): other,
                },
            ),
            patch(PREVIEW, return_value=None),
        ):
            response = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()
        assert result["added"] == 1
        assert {r["object_id"] for r in result["not_found"]} == {
            str(theirs),
            body["items"][2]["object_id"],
        }
        assert all(r["object_type"] == "trace" for r in result["not_found"])
        assert QueueItem.no_workspace_objects.filter(queue=manager_queue).count() == 1

    def test_adding_twice_is_unchanged(self, key_client, project, manager_queue):
        trace = uuid.uuid4()
        body = {"items": [{"object_type": "trace", "object_id": str(trace)}]}
        with _resolver(project, ("trace", trace)), patch(PREVIEW, return_value=None):
            first = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            ).json()
            second = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            ).json()
        assert (first["added"], first["unchanged"]) == (1, 0)
        assert (second["added"], second["unchanged"]) == (0, 1)
        assert QueueItem.no_workspace_objects.filter(queue=manager_queue).count() == 1

    def test_501_items_is_400_and_nothing_resolves(
        self, key_client, project, manager_queue
    ):
        body = {
            "items": [{"object_type": "span", "object_id": f"s{i}"} for i in range(501)]
        }
        with patch(RESOLVE) as resolve:
            response = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        resolve.assert_not_called()

    def test_empty_items_unknown_type_and_extra_fields_are_400(
        self, key_client, project, manager_queue
    ):
        url = _items_url(project, manager_queue)
        for body in (
            {"items": []},
            {"items": [{"object_type": "dataset_row", "object_id": "x"}]},
            {"items": [{"object_type": "span", "object_id": "x"}], "extra": 1},
        ):
            response = key_client.post(url, body, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST, body

    def test_observe_read_key_is_refused(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace, scope="observe:read")
        queue = _queue(project)
        _member(queue, member, AnnotatorRole.MANAGER.value)
        response = key.client.post(
            _items_url(project, queue),
            {"items": [{"object_type": "span", "object_id": "x"}]},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert QueueItem.no_workspace_objects.filter(queue=queue).count() == 0

    def test_person_who_does_not_manage_the_queue_is_403_before_any_read(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace)
        queue = _queue(project)
        _member(queue, member, AnnotatorRole.ANNOTATOR.value)
        span = "span-9"
        with (
            _resolver(project, ("observation_span", span)) as resolve,
            patch(PREVIEW, return_value=None),
        ):
            response = key.client.post(
                _items_url(project, queue),
                {"items": [{"object_type": "span", "object_id": span}]},
                format="json",
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        resolve.assert_not_called()
        assert QueueItem.no_workspace_objects.filter(queue=queue).count() == 0

    def test_source_reads_carry_the_public_read_deadline(
        self, key_client, project, manager_queue
    ):
        span = "span-cap"
        seen = []

        def resolve(items_data, **kwargs):
            seen.append(_read_cap())
            return {}

        with patch(RESOLVE, side_effect=resolve):
            response = key_client.post(
                _items_url(project, manager_queue),
                {"items": [{"object_type": "span", "object_id": span}]},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert seen == [(True, _timeout_ms() / 1000.0)]

    def test_clickhouse_failure_is_503_and_adds_nothing(
        self, key_client, project, manager_queue
    ):
        body = {
            "items": [
                {"object_type": "span", "object_id": "span-down"},
                {"object_type": "trace", "object_id": str(uuid.uuid4())},
            ]
        }
        with patch(CH_READER, side_effect=RuntimeError("clickhouse is down")):
            response = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            )
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.content
        )
        assert UNAVAILABLE in response.content.decode()
        assert "clickhouse is down" not in response.content.decode()
        assert QueueItem.no_workspace_objects.filter(queue=manager_queue).count() == 0

    def test_malformed_trace_and_session_ids_are_400_and_nothing_resolves(
        self, key_client, project, manager_queue
    ):
        url = _items_url(project, manager_queue)
        for ref in (
            {"object_type": "trace", "object_id": "not-a-uuid"},
            {"object_type": "session", "object_id": "x" * 40},
            {"object_type": "span", "object_id": ""},
        ):
            with patch(RESOLVE, return_value={}) as resolve:
                response = key_client.post(url, {"items": [ref]}, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST, ref
            resolve.assert_not_called()

    def test_in_progress_trace_is_unavailable_with_its_type_and_id(
        self, key_client, project, manager_queue
    ):
        trace = uuid.uuid4()
        running = SimpleNamespace(
            pk=trace,
            id=trace,
            project_id=project.id,
            root_span=SimpleNamespace(status="UNSET"),
        )
        with (
            patch(RESOLVE, return_value={("trace", str(trace)): running}),
            patch(PREVIEW, return_value=None),
        ):
            response = key_client.post(
                _items_url(project, manager_queue),
                {"items": [{"object_type": "trace", "object_id": str(trace)}]},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()
        assert result["added"] == 0
        assert result["not_found"] == []
        assert result["unavailable"] == [
            {
                "object_type": "trace",
                "object_id": str(trace),
                "reason": TRACE_IN_PROGRESS_ADD_ERROR,
            }
        ]

    def test_add_cap_follows_the_sync_max_setting(
        self, key_client, project, manager_queue, settings
    ):
        settings.ANNOTATION_QUEUE_ADD_ITEMS_SYNC_MAX = 3
        body = {
            "items": [{"object_type": "span", "object_id": f"s{i}"} for i in range(4)]
        }
        with patch(RESOLVE, return_value={}) as resolve:
            response = key_client.post(
                _items_url(project, manager_queue), body, format="json"
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        resolve.assert_not_called()


class TestCompleteItem:
    def test_full_key_completes_an_annotated_item(
        self, key_client, user, project, manager_queue
    ):
        item = _annotated(manager_queue, user, project)
        response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["id"] == str(item.id)
        assert body["status"] == "completed"
        item.refresh_from_db()
        assert item.status == QueueItemStatus.COMPLETED.value

    def test_unknown_body_fields_are_400_and_nothing_completes(
        self, key_client, user, project, manager_queue
    ):
        item = _annotated(manager_queue, user, project)
        response = key_client.post(
            _complete_url(project, manager_queue, item),
            {"status": "completed"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        item.refresh_from_db()
        assert item.status != QueueItemStatus.COMPLETED.value

    def test_item_without_the_persons_annotation_is_400(
        self, key_client, project, manager_queue
    ):
        item = _item(manager_queue)
        response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

    def test_person_who_may_not_annotate_the_queue_is_403(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace)
        queue = _queue(project)
        item = _annotated(queue, member, project)
        response = key.client.post(_complete_url(project, queue, item))
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

    def test_observe_read_key_is_refused(
        self, member, organization, workspace, project
    ):
        key = _mint(member, organization, workspace, scope="observe:read")
        queue = _queue(project)
        _member(queue, member, AnnotatorRole.MANAGER.value)
        item = _annotated(queue, member, project)
        response = key.client.post(_complete_url(project, queue, item))
        assert response.status_code == status.HTTP_403_FORBIDDEN
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

    def test_item_of_another_queue_of_the_project_is_404(
        self, key_client, user, project, manager_queue
    ):
        _assert_completes_own_item(key_client, manager_queue, user, project)
        other_queue = _queue(project)
        item = _item(other_queue)
        response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_item_of_another_source_type_is_404(
        self, key_client, user, project, manager_queue
    ):
        _assert_completes_own_item(key_client, manager_queue, user, project)
        dataset = Dataset.no_workspace_objects.create(
            name=f"Queue rows {uuid.uuid4().hex[:6]}",
            organization=project.organization,
            workspace=project.workspace,
        )
        item = QueueItem.no_workspace_objects.create(
            queue=manager_queue,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=Row.objects.create(dataset=dataset, order=1),
            project=project,
            organization=project.organization,
            workspace=project.workspace,
        )
        response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

    def test_item_of_another_project_in_the_queue_is_404(
        self, key_client, user, project, sibling, manager_queue
    ):
        _assert_completes_own_item(key_client, manager_queue, user, project)
        item = _annotated(manager_queue, user, project)
        QueueItem.no_workspace_objects.filter(pk=item.pk).update(project=sibling)
        response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value

    def test_completion_runs_under_the_public_read_deadline(
        self, key_client, user, project, manager_queue
    ):
        import model_hub.views.annotation_queues as queue_views

        item = _annotated(manager_queue, user, project)
        coverage = queue_views._item_has_required_label_coverage
        seen = []

        def spy(*args, **kwargs):
            seen.append(_read_cap())
            return coverage(*args, **kwargs)

        with patch(COVERAGE, side_effect=spy):
            response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_200_OK, response.content
        assert seen
        assert set(seen) == {(True, _timeout_ms() / 1000.0)}

    def test_saved_completion_answers_success_when_the_next_item_fails(
        self, key_client, user, project, manager_queue
    ):
        item = _annotated(manager_queue, user, project)
        with patch(NEXT_ITEM, side_effect=RuntimeError("next item read failed")):
            response = key_client.post(_complete_url(project, manager_queue, item))
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["status"] == "completed"
        item.refresh_from_db()
        assert item.status == QueueItemStatus.COMPLETED.value


class TestViewerKeys:
    def test_viewer_key_reads_but_cannot_write(
        self, user, organization, workspace, project
    ):
        viewer = _person(organization, workspace, Level.VIEWER, Level.WORKSPACE_VIEWER)
        key = _mint(viewer, organization, workspace)
        queue = _queue(project)
        # A queue manager with a submitted score: the app's own queue checks
        # would let them add and complete, so only the workspace rule refuses.
        _member(queue, viewer, AnnotatorRole.MANAGER.value)
        item = _annotated(queue, viewer, project)
        assert key.client.get(_queues_url(project)).status_code == status.HTTP_200_OK
        assert (
            key.client.get(_items_url(project, queue)).status_code == status.HTTP_200_OK
        )
        span = "span-viewer"
        with (
            _resolver(project, ("observation_span", span)) as resolve,
            patch(PREVIEW, return_value=None),
        ):
            added = key.client.post(
                _items_url(project, queue),
                {"items": [{"object_type": "span", "object_id": span}]},
                format="json",
            )
        done = key.client.post(_complete_url(project, queue, item))
        assert added.status_code == status.HTTP_403_FORBIDDEN, added.content
        assert done.status_code == status.HTTP_403_FORBIDDEN, done.content
        assert WORKSPACE_WRITE_DENIED in added.content.decode()
        assert WORKSPACE_WRITE_DENIED in done.content.decode()
        resolve.assert_not_called()
        assert QueueItem.no_workspace_objects.filter(queue=queue).count() == 1
        item.refresh_from_db()
        assert item.status == QueueItemStatus.PENDING.value
