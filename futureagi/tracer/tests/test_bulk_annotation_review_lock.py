"""Bulk annotation follows the review lock of a span's default queue item."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.tests.legacy_org_helpers import key_headers, user_key
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemReviewThread,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import create_workspace_member
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observation_span import ObservationSpan
from tracer.models.span_notes import SpanNotes

URL = "/tracer/bulk-annotation/"
WAITING = "This item is waiting for review."


@pytest.fixture
def env(organization, workspace, user, project, trace, observation_span):
    """A default queue that requires review, with ``observation_span`` in it."""
    labels = [
        AnnotationsLabels.objects.create(
            name=name,
            type=kind.value,
            settings=settings,
            organization=organization,
            workspace=workspace,
            project=project,
        )
        for name, kind, settings in (
            ("Quality", AnnotationTypeChoices.STAR, {"no_of_stars": 5}),
            ("Useful", AnnotationTypeChoices.THUMBS_UP_DOWN, {}),
        )
    ]
    env = SimpleNamespace(
        organization=organization,
        workspace=workspace,
        owner=user,
        project=project,
        trace=trace,
        span=observation_span,
        star=labels[0],
        thumbs=labels[1],
    )
    env.queue = _queue(env, "Default", project=project)
    env.item = _item(env, env.queue, project)
    return env


def _queue(env, name, *, project, is_default=True):
    queue = AnnotationQueue.objects.create(
        name=name,
        organization=env.organization,
        workspace=env.workspace,
        project=project,
        created_by=env.owner,
        is_default=is_default,
        requires_review=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )
    for order, label in enumerate((env.star, env.thumbs)):
        AnnotationQueueLabel.objects.create(
            queue=queue, label=label, order=order, required=order == 0
        )
    return queue


def _item(env, queue, project, review_status="pending_review"):
    return QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span=env.span,
        organization=env.organization,
        workspace=env.workspace,
        project=project,
        status=QueueItemStatus.IN_PROGRESS.value,
        review_status=review_status,
    )


def _member(env, prefix):
    member = create_workspace_member(
        env.organization, env.workspace, email_prefix=prefix
    )
    AnnotationQueueAnnotator.objects.create(
        queue=env.queue,
        user=member,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )
    return member


@pytest.fixture
def anna(env):
    return _member(env, "anna")


@pytest.fixture
def ben(env):
    return _member(env, "ben")


@pytest.fixture
def anna_client(env, anna):
    """The API client of ``anna``, an annotator of the queue."""
    client = APIClient()
    client.credentials(**key_headers(user_key(anna, env.organization, env.workspace)))
    yield client
    clear_workspace_context()


@pytest.fixture
def other_span(env):
    """A span that is in no queue yet."""
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=env.project,
        trace=env.trace,
        name="Other Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        status="OK",
    )


def _answer(env, annotator, rating=2, item=None):
    """A stored answer of ``annotator`` to the star label."""
    return Score.objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span=env.span,
        label=env.star,
        annotator=annotator,
        queue_item=item or env.item,
        value={"rating": float(rating)},
        score_source="human",
        organization=env.organization,
        workspace=env.workspace,
        tracer_project_id=env.project.id,
    )


def _ask_for_changes(env, target=None):
    QueueItemReviewThread.objects.create(
        queue_item=env.item,
        created_by=env.owner,
        target_annotator=target,
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status=QueueItemReviewThread.STATUS_OPEN,
        organization=env.organization,
        workspace=env.workspace,
    )


def _rating(env, value=5):
    return {"annotation_label_id": str(env.star.id), "value_float": value}


def _record(span, *annotations, note=None):
    return {
        "observation_span_id": span.id,
        "annotations": list(annotations),
        "notes": [{"text": note}] if note else [],
    }


def _annotate(client, *records):
    response = client.post(URL, {"records": list(records)}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data["result"]


def _stored(span):
    """All that is saved on ``span`` and on its queue items."""
    return (
        list(
            Score.no_workspace_objects.filter(observation_span_id=span.id)
            .order_by("pk")
            .values("pk", "value", "value_history", "queue_item_id", "updated_at")
        ),
        list(
            SpanNotes.no_workspace_objects.filter(span_id=span.id)
            .order_by("pk")
            .values("pk", "notes")
        ),
        list(
            QueueItem.no_workspace_objects.filter(observation_span_id=span.id)
            .order_by("pk")
            .values("pk", "status", "review_status", "updated_at")
        ),
    )


def _assert_refused(result, record_index=1):
    assert [
        (error["record_index"], error["error"][: len(WAITING)])
        for error in result["errors"]
    ] == [(record_index, WAITING)]
    assert result["errors_count"] == 1


def _assert_saved(result, *, created=0, updated=0, notes=0):
    assert (
        result["annotations_created"],
        result["annotations_updated"],
        result["notes_created"],
    ) == (created, updated, notes), result


@pytest.mark.django_db
class TestRefusedDuringReview:
    @pytest.mark.parametrize("change", ["overwrite", "add", "note", "all"])
    def test_an_annotator_changes_nothing(self, env, anna, anna_client, change):
        _answer(env, anna)
        thumbs = {"annotation_label_id": str(env.thumbs.id), "value_bool": True}
        record = {
            "overwrite": _record(env.span, _rating(env)),
            "add": _record(env.span, thumbs),
            "note": _record(env.span, note="Changed my mind"),
            "all": _record(env.span, _rating(env), thumbs, note="Changed my mind"),
        }[change]
        stored = _stored(env.span)

        result = _annotate(anna_client, record)

        _assert_refused(result)
        _assert_saved(result)
        assert result["errors"][0]["span_id"] == env.span.id
        assert result["succeeded_count"] == 0
        assert result["warnings"] is None
        assert _stored(env.span) == stored

    def test_the_owner_of_the_organization_is_held_to_it_too(self, env, auth_client):
        _answer(env, env.owner)
        stored = _stored(env.span)

        result = _annotate(auth_client, _record(env.span, _rating(env)))

        _assert_refused(result)
        assert _stored(env.span) == stored

    def test_an_item_with_no_answers_takes_none(self, env, anna_client):
        stored = _stored(env.span)

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        _assert_refused(result)
        assert _stored(env.span) == stored

    def test_an_item_with_no_project_is_locked(self, env, anna, anna_client):
        _answer(env, anna)
        QueueItem.no_workspace_objects.filter(pk=env.item.pk).update(project=None)
        stored = _stored(env.span)

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        _assert_refused(result)
        assert _stored(env.span) == stored

    def test_changes_requested_from_somebody_else(self, env, anna, ben, anna_client):
        _answer(env, anna)
        _ask_for_changes(env, target=ben)
        stored = _stored(env.span)

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        _assert_refused(result)
        assert _stored(env.span) == stored

    def test_no_first_answer_while_somebody_else_reworks(self, env, ben, anna_client):
        _answer(env, ben)
        _ask_for_changes(env, target=ben)
        stored = _stored(env.span)

        result = _annotate(
            anna_client, _record(env.span, _rating(env), note="My first answer")
        )

        _assert_refused(result)
        _assert_saved(result)
        assert result["succeeded_count"] == 0
        assert _stored(env.span) == stored

    @pytest.mark.parametrize("locked_first", [True, False])
    def test_the_other_records_are_saved(
        self, env, anna, anna_client, other_span, locked_first
    ):
        _answer(env, anna)
        stored = _stored(env.span)
        records = [
            _record(env.span, _rating(env), note="On the locked span"),
            _record(other_span, _rating(env), note="On the other span"),
        ]
        if not locked_first:
            records.reverse()

        result = _annotate(anna_client, *records)

        _assert_refused(result, record_index=1 if locked_first else 2)
        _assert_saved(result, created=1, notes=1)
        assert _stored(env.span) == stored
        score = Score.no_workspace_objects.get(observation_span_id=other_span.id)
        assert score.value == {"rating": 5.0}
        assert score.annotator_id == anna.id
        note = SpanNotes.no_workspace_objects.get(span_id=other_span.id)
        assert note.notes == "On the other span"


@pytest.mark.django_db
class TestSavedAsUsual:
    @pytest.mark.parametrize("for_anna", [True, False])
    def test_requested_changes_lift_the_lock(self, env, anna, anna_client, for_anna):
        score = _answer(env, anna)
        _ask_for_changes(env, target=anna if for_anna else None)

        result = _annotate(
            anna_client, _record(env.span, _rating(env), note="Fixed it")
        )

        assert result["errors"] is None
        _assert_saved(result, updated=1, notes=1)
        assert result["warnings_count"] == 1
        score = Score.no_workspace_objects.get(pk=score.pk)
        assert score.value == {"rating": 5.0}
        assert score.queue_item_id == env.item.id

    def test_a_second_annotator_gives_a_first_answer(self, env, anna, ben, anna_client):
        bens = _answer(env, ben)

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        assert result["errors"] is None
        _assert_saved(result, created=1)
        annas = Score.no_workspace_objects.get(
            observation_span_id=env.span.id, annotator=anna
        )
        assert annas.queue_item_id == env.item.id
        bens = Score.no_workspace_objects.get(pk=bens.pk)
        assert bens.value == {"rating": 2.0}

    def test_a_manager_gives_a_first_answer_while_somebody_else_reworks(
        self, env, ben, auth_client
    ):
        _answer(env, ben)
        _ask_for_changes(env, target=ben)

        result = _annotate(auth_client, _record(env.span, _rating(env)))

        assert result["errors"] is None
        _assert_saved(result, created=1)
        given = Score.no_workspace_objects.get(
            observation_span_id=env.span.id, annotator=env.owner
        )
        assert given.value == {"rating": 5.0}
        assert given.queue_item_id == env.item.id

    @pytest.mark.parametrize("review_status", [None, "rejected"])
    def test_an_item_that_is_not_waiting_for_review(
        self, env, anna, anna_client, review_status
    ):
        score = _answer(env, anna)
        QueueItem.no_workspace_objects.filter(pk=env.item.pk).update(
            review_status=review_status
        )

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        assert result["errors"] is None
        _assert_saved(result, updated=1)
        score = Score.no_workspace_objects.get(pk=score.pk)
        assert score.value == {"rating": 5.0}

    def test_a_queue_that_requires_no_review(self, env, anna, anna_client):
        score = _answer(env, anna)
        AnnotationQueue.no_workspace_objects.filter(pk=env.queue.pk).update(
            requires_review=False
        )

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        assert result["errors"] is None
        _assert_saved(result, updated=1)
        score = Score.no_workspace_objects.get(pk=score.pk)
        assert score.value == {"rating": 5.0}

    def test_a_review_in_a_custom_queue_keeps_its_own_answers(
        self, env, anna, anna_client
    ):
        QueueItem.no_workspace_objects.filter(pk=env.item.pk).update(review_status=None)
        custom = _queue(env, "Custom", project=env.project, is_default=False)
        custom_item = _item(env, custom, env.project)
        reviewed = _answer(env, anna, item=custom_item)

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        assert result["errors"] is None
        _assert_saved(result, created=1)
        given = Score.no_workspace_objects.get(queue_item=env.item)
        assert given.value == {"rating": 5.0}
        reviewed = Score.no_workspace_objects.get(pk=reviewed.pk)
        assert reviewed.value == {"rating": 2.0}
        assert reviewed.queue_item_id == custom_item.id

    def test_a_review_of_another_projects_copy_of_the_span(
        self, env, anna_client, observe_project
    ):
        QueueItem.no_workspace_objects.filter(pk=env.item.pk).update(review_status=None)
        copy_queue = _queue(env, "Copy", project=observe_project)
        copy_item = _item(env, copy_queue, observe_project)

        result = _annotate(anna_client, _record(env.span, _rating(env)))

        assert result["errors"] is None
        _assert_saved(result, created=1)
        score = Score.no_workspace_objects.get(observation_span_id=env.span.id)
        assert score.queue_item_id == env.item.id
        assert not Score.no_workspace_objects.filter(queue_item=copy_item).exists()


@pytest.mark.django_db
def test_the_item_is_held_when_an_answer_is_written(env, anna, anna_client):
    """A review that starts during the save waits for it."""
    _answer(env, anna)
    QueueItem.no_workspace_objects.filter(pk=env.item.pk).update(review_status=None)

    with CaptureQueriesContext(connection) as asked:
        result = _annotate(anna_client, _record(env.span, _rating(env)))

    _assert_saved(result, updated=1)
    statements = [query["sql"] for query in asked]
    held = [
        at
        for at, sql in enumerate(statements)
        if f'FROM "{QueueItem._meta.db_table}"' in sql and "FOR NO KEY UPDATE" in sql
    ]
    written = [
        at
        for at, sql in enumerate(statements)
        if sql.startswith(f'UPDATE "{Score._meta.db_table}"')
    ]
    assert held and written
    assert held[0] < written[0]
