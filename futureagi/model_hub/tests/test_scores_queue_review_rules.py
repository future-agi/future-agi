"""The score endpoints follow the review and assignment rules of a queue."""

from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemAssignment,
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
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)

SCORE_URL = "/model-hub/scores/"
ANNOTATOR = AnnotatorRole.ANNOTATOR.value
REVIEWER = AnnotatorRole.REVIEWER.value
CREATES = ["single", "bulk"]
UPDATES = ["put", "patch"]
WAITING = "This item is waiting for review."
ASSIGNED_TO_ANOTHER = "This item is assigned to another annotator."
SENT_BACK = "This item was sent back to a different annotator."


@pytest.fixture
def env(organization, workspace, user):
    """An active review queue with one dataset row, managed by ``user``."""
    dataset = Dataset.objects.create(
        name="Review Rules", organization=organization, workspace=workspace
    )
    row = Row.objects.create(dataset=dataset, order=0)
    labels = [
        AnnotationsLabels.objects.create(
            name=name,
            type=kind.value,
            settings=settings,
            organization=organization,
            workspace=workspace,
        )
        for name, kind, settings in (
            ("Quality", AnnotationTypeChoices.STAR, {"no_of_stars": 5}),
            ("Useful", AnnotationTypeChoices.THUMBS_UP_DOWN, {}),
        )
    ]
    queue = AnnotationQueue.objects.create(
        name="Review Rules Queue",
        organization=organization,
        workspace=workspace,
        created_by=user,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        requires_review=True,
    )
    for order, label in enumerate(labels):
        AnnotationQueueLabel.objects.create(
            queue=queue, label=label, order=order, required=order == 0
        )
    item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        organization=organization,
        workspace=workspace,
        status=QueueItemStatus.PENDING.value,
    )
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        manager=user,
        row=row,
        star=labels[0],
        thumbs=labels[1],
        queue=queue,
        item=item,
    )


def _member(env, prefix, *roles):
    """A workspace member, in the queue with ``roles`` if there are any."""
    member = create_workspace_member(
        env.organization, env.workspace, email_prefix=prefix
    )
    if roles:
        AnnotationQueueAnnotator.objects.create(
            queue=env.queue, user=member, role=roles[0], roles=list(roles)
        )
    return member


@pytest.fixture
def anna(env):
    return _member(env, "anna", ANNOTATOR)


@pytest.fixture
def ben(env):
    return _member(env, "ben", ANNOTATOR)


def _client(env, member):
    return jwt_workspace_client(member, env.organization, env.workspace)


def _answer(env, annotator, rating=3):
    """A stored answer of ``annotator`` to the star label."""
    return Score.objects.create(
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=env.row,
        label=env.star,
        annotator=annotator,
        queue_item=env.item,
        value={"rating": rating},
        organization=env.organization,
        workspace=env.workspace,
    )


def _set(instance, **changes):
    type(instance).objects.filter(pk=instance.pk).update(**changes)
    instance.refresh_from_db()


def _start_review(env):
    _set(
        env.item,
        status=QueueItemStatus.IN_PROGRESS.value,
        review_status="pending_review",
    )


def _approve(env):
    """The last item is approved, which completes the queue too."""
    _set(
        env.item,
        status=QueueItemStatus.COMPLETED.value,
        review_status="approved",
        reviewed_by=env.manager,
        reviewed_at=timezone.now(),
    )
    _set(env.queue, status=AnnotationQueueStatusChoices.COMPLETED.value)


def _ask_for_changes(env, target=None):
    return QueueItemReviewThread.objects.create(
        queue_item=env.item,
        created_by=env.manager,
        target_annotator=target,
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status=QueueItemReviewThread.STATUS_OPEN,
        organization=env.organization,
        workspace=env.workspace,
    )


def _save(client, env, route, rating=5, *, score=None, in_queue=True, **extra):
    """Give ``rating`` through one of the four write routes."""
    value = {"rating": rating}
    if route in UPDATES:
        return getattr(client, route)(
            f"{SCORE_URL}{score.pk}/", {"value": value, **extra}, format="json"
        )
    given = {"label_id": str(env.star.pk), "value": value}
    body = {
        "source_type": QueueItemSourceType.DATASET_ROW.value,
        "source_id": str(env.row.pk),
        **({"queue_item_id": str(env.item.pk)} if in_queue else {}),
        **({"scores": [given]} if route == "bulk" else given),
        **extra,
    }
    url = f"{SCORE_URL}bulk/" if route == "bulk" else SCORE_URL
    return client.post(url, body, format="json")


def _assert_refused(response, code, message):
    assert response.status_code == code, response.data
    assert message in str(response.data)


def _assert_saved(response, score, rating=5):
    assert response.status_code == status.HTTP_200_OK, response.data
    score.refresh_from_db()
    assert score.value == {"rating": rating}


def _review_state(item):
    item.refresh_from_db()
    return item.status, item.review_status, item.reviewed_by_id, item.reviewed_at


@pytest.mark.django_db
@pytest.mark.parametrize("route", CREATES + UPDATES)
class TestReviewLock:
    @pytest.mark.parametrize("by_manager", [False, True])
    def test_an_answer_under_review_is_not_changed(self, env, anna, route, by_manager):
        """The lock holds for a manager's own answer too, as in the queue."""
        annotator = env.manager if by_manager else anna
        score = _answer(env, annotator)
        _start_review(env)
        before = _review_state(env.item)

        response = _save(_client(env, annotator), env, route, score=score)

        _assert_refused(response, status.HTTP_400_BAD_REQUEST, WAITING)
        score.refresh_from_db()
        assert score.value == {"rating": 3}
        assert _review_state(env.item) == before

    @pytest.mark.parametrize("targeted", [False, True])
    def test_requested_changes_lift_the_lock(self, env, anna, route, targeted):
        score = _answer(env, anna)
        _start_review(env)
        _ask_for_changes(env, anna if targeted else None)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_saved(response, score)
        assert _review_state(env.item)[1] == "pending_review"

    def test_changes_requested_from_somebody_else_do_not(self, env, anna, ben, route):
        score = _answer(env, anna)
        _answer(env, ben)
        _start_review(env)
        _ask_for_changes(env, ben)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_refused(response, status.HTTP_403_FORBIDDEN, SENT_BACK)
        score.refresh_from_db()
        assert score.value == {"rating": 3}


@pytest.mark.django_db
@pytest.mark.parametrize("route", CREATES)
class TestAnswersDuringReview:
    def test_another_annotator_can_add_a_first_answer(self, env, anna, ben, route):
        _answer(env, anna)
        _start_review(env)
        QueueItemAssignment.objects.create(queue_item=env.item, user=ben)

        response = _save(_client(env, ben), env, route)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert Score.objects.filter(annotator=ben, deleted=False).count() == 1
        assert _review_state(env.item)[1] == "pending_review"

    def test_a_default_queue_that_requires_review_is_locked_too(self, env, anna, route):
        client = _client(env, anna)
        first = _save(client, env, route, rating=3, in_queue=False)
        assert first.status_code == status.HTTP_200_OK, first.data
        score = Score.objects.get(annotator=anna, deleted=False)
        assert score.queue_item.queue.is_default is True
        _set(score.queue_item.queue, requires_review=True)
        _set(score.queue_item, review_status="pending_review")

        for in_queue in (False, True):
            env.item = score.queue_item
            response = _save(client, env, route, in_queue=in_queue)
            _assert_refused(response, status.HTTP_400_BAD_REQUEST, WAITING)
        score.refresh_from_db()
        assert score.value == {"rating": 3}


@pytest.mark.django_db
class TestClearingDuringReview:
    def test_an_answer_can_be_taken_back_as_by_delete(self, env, anna):
        score = _answer(env, anna)
        _start_review(env)

        response = _save(_client(env, anna), env, "bulk", rating=0)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert Score.all_objects.get(pk=score.pk).deleted is True
        assert _review_state(env.item) == (
            QueueItemStatus.PENDING.value,
            None,
            None,
            None,
        )

    @pytest.mark.parametrize("also", ["answer", "note"])
    def test_nothing_else_is_saved_with_it(self, env, anna, also):
        score = _answer(env, anna)
        _start_review(env)
        cleared = {"label_id": str(env.star.pk), "value": {"rating": 0}}
        given = {"label_id": str(env.thumbs.pk), "value": {"value": "up"}}
        extra = (
            {"scores": [cleared, given]}
            if also == "answer"
            else {"span_notes": "a note"}
        )

        response = _save(_client(env, anna), env, "bulk", rating=0, **extra)

        _assert_refused(response, status.HTTP_400_BAD_REQUEST, WAITING)
        assert list(Score.objects.filter(deleted=False)) == [score]


@pytest.mark.django_db
@pytest.mark.parametrize("route", CREATES)
class TestAssignmentOfNewAnswers:
    @pytest.mark.parametrize("auto_assign", [False, True])
    @pytest.mark.parametrize("legacy", [False, True])
    def test_an_item_of_another_annotator_is_refused(
        self, env, anna, ben, route, auto_assign, legacy
    ):
        _set(env.queue, auto_assign=auto_assign)
        if legacy:
            _set(env.item, assigned_to=ben)
        else:
            QueueItemAssignment.objects.create(queue_item=env.item, user=ben)

        refused = _save(_client(env, anna), env, route)

        _assert_refused(refused, status.HTTP_403_FORBIDDEN, ASSIGNED_TO_ANOTHER)
        assert not Score.objects.filter(queue_item=env.item).exists()

        saved = _save(_client(env, ben), env, route)
        assert saved.status_code == status.HTTP_200_OK, saved.data

    @pytest.mark.parametrize("auto_assign", [False, True])
    def test_an_item_of_nobody(self, env, anna, route, auto_assign):
        """Only a queue that lets everybody answer has it open to annotators."""
        _set(env.queue, auto_assign=auto_assign)

        response = _save(_client(env, anna), env, route)

        if auto_assign:
            assert response.status_code == status.HTTP_200_OK, response.data
        else:
            _assert_refused(
                response, status.HTTP_403_FORBIDDEN, "must be assigned before"
            )
        # A manager may take it in both kinds of queue.
        taken = _save(_client(env, env.manager), env, route)
        assert taken.status_code == status.HTTP_200_OK, taken.data

    @pytest.mark.parametrize("auto_assign", [False, True])
    def test_a_manager_on_an_assigned_item(self, env, anna, route, auto_assign):
        _set(env.queue, auto_assign=auto_assign)
        QueueItemAssignment.objects.create(queue_item=env.item, user=anna)

        response = _save(_client(env, env.manager), env, route)

        if auto_assign:
            assert response.status_code == status.HTTP_200_OK, response.data
        else:
            _assert_refused(response, status.HTTP_403_FORBIDDEN, ASSIGNED_TO_ANOTHER)

    def test_reviewers_need_the_annotator_role_too(self, env, route):
        _set(env.queue, auto_assign=True)

        only_reviews = _save(_client(env, _member(env, "rae", REVIEWER)), env, route)
        does_both = _save(
            _client(env, _member(env, "bo", ANNOTATOR, REVIEWER)), env, route
        )

        assert only_reviews.status_code == status.HTTP_403_FORBIDDEN
        assert does_both.status_code == status.HTTP_200_OK, does_both.data

    def test_a_reviewing_annotator_may_answer_what_was_sent_back(
        self, env, anna, ben, route
    ):
        _set(env.queue, auto_assign=True)
        _set(env.item, review_status="rejected")
        _ask_for_changes(env, anna)

        refused = _save(_client(env, ben), env, route)
        both = _member(env, "bo", ANNOTATOR, REVIEWER)
        saved = _save(_client(env, both), env, route)

        _assert_refused(refused, status.HTTP_403_FORBIDDEN, SENT_BACK)
        assert saved.status_code == status.HTTP_200_OK, saved.data


@pytest.mark.django_db
@pytest.mark.parametrize("route", UPDATES)
class TestScoreEdits:
    def test_own_answer_on_an_item_given_to_somebody_else(self, env, anna, ben, route):
        score = _answer(env, anna)
        QueueItemAssignment.objects.create(queue_item=env.item, user=ben)
        client = _client(env, anna)

        # Whoever answered an item of a manual queue may correct that.
        _assert_saved(_save(client, env, route, score=score), score)

        _set(env.queue, auto_assign=True)
        response = _save(client, env, route, rating=2, score=score)
        _assert_refused(response, status.HTTP_403_FORBIDDEN, ASSIGNED_TO_ANOTHER)
        score.refresh_from_db()
        assert score.value == {"rating": 5}

    @pytest.mark.parametrize("auto_assign", [False, True])
    def test_an_admin_corrects_the_answer_of_another_person(
        self, env, anna, ben, route, auto_assign
    ):
        _set(env.queue, auto_assign=auto_assign)
        score = _answer(env, anna)
        QueueItemAssignment.objects.create(queue_item=env.item, user=ben)

        response = _save(_client(env, env.manager), env, route, score=score)

        _assert_saved(response, score)
        assert score.annotator_id == anna.pk

    def test_an_admin_follows_the_review_of_that_person(self, env, anna, route):
        score = _answer(env, anna)
        _start_review(env)
        client = _client(env, env.manager)

        response = _save(client, env, route, score=score)
        _assert_refused(response, status.HTTP_400_BAD_REQUEST, WAITING)

        _ask_for_changes(env, anna)
        _assert_saved(_save(client, env, route, score=score), score)

    def test_an_admin_leaves_answers_that_were_not_sent_back(
        self, env, anna, ben, route
    ):
        score = _answer(env, anna)
        _set(env.item, review_status="rejected")
        _ask_for_changes(env, ben)

        response = _save(_client(env, env.manager), env, route, score=score)

        _assert_refused(response, status.HTTP_403_FORBIDDEN, SENT_BACK)

    def test_a_former_queue_member_is_refused(self, env, anna, route):
        score = _answer(env, anna)
        AnnotationQueueAnnotator.objects.filter(user=anna).update(deleted=True)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_refused(
            response, status.HTTP_403_FORBIDDEN, "Only queue annotators or managers"
        )

    def test_a_paused_queue_is_refused(self, env, anna, route):
        score = _answer(env, anna)
        _set(env.queue, status=AnnotationQueueStatusChoices.PAUSED.value)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_refused(
            response, status.HTTP_400_BAD_REQUEST, "when the queue is active"
        )

    def test_a_score_without_an_item_can_be_edited(self, env, anna, route):
        score = _answer(env, anna)
        _set(score, queue_item=None)

        _assert_saved(_save(_client(env, anna), env, route, score=score), score)


@pytest.mark.django_db
@pytest.mark.parametrize("route", CREATES + UPDATES)
class TestApprovedItem:
    def test_a_changed_answer_goes_to_review_again(self, env, anna, route):
        score = _answer(env, anna)
        _approve(env)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_saved(response, score)
        assert _review_state(env.item) == (
            QueueItemStatus.IN_PROGRESS.value,
            "pending_review",
            None,
            None,
        )

    def test_the_same_answer_keeps_the_approval(self, env, anna, route):
        score = _answer(env, anna)
        _approve(env)
        before = _review_state(env.item)

        response = _save(_client(env, anna), env, route, rating=3, score=score)

        _assert_saved(response, score, rating=3)
        assert _review_state(env.item) == before

    def test_an_item_short_of_answers_is_work_to_do(self, env, anna, route):
        """A label that became required after the approval has no answer yet."""
        score = _answer(env, anna)
        _approve(env)
        AnnotationQueueLabel.objects.filter(queue=env.queue).update(required=True)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_saved(response, score)
        assert _review_state(env.item) == (
            QueueItemStatus.IN_PROGRESS.value,
            None,
            None,
            None,
        )

    def test_a_queue_without_review_only_drops_the_approval(self, env, anna, route):
        score = _answer(env, anna)
        _approve(env)
        _set(env.queue, requires_review=False)

        response = _save(_client(env, anna), env, route, score=score)

        _assert_saved(response, score)
        assert _review_state(env.item) == (
            QueueItemStatus.COMPLETED.value,
            None,
            None,
            None,
        )


@pytest.mark.django_db
def test_a_changed_note_keeps_the_approval(env, anna):
    score = _answer(env, anna)
    _approve(env)

    response = _client(env, anna).patch(
        f"{SCORE_URL}{score.pk}/", {"notes": "clearer"}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _review_state(env.item)[1] == "approved"
