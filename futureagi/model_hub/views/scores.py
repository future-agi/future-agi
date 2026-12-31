import uuid
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any, cast

import structlog
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from model_hub.models.annotation_queues import (
    QueueItem,
    user_has_annotation_queue_admin_access,
)
from model_hub.models.choices import (
    AnnotationTypeChoices,
    AnnotatorRole,
    QueueItemStatus,
    ScoreSource,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import SCORE_SOURCE_FK_MAP, Score
from model_hub.serializers.scores import (
    BulkCreateScoresResponseSerializer,
    BulkCreateScoresSerializer,
    CreateScoreSerializer,
    FeedbackAcceptedResponseSerializer,
    FeedbackTokenResponseSerializer,
    FeedbackTokenSerializer,
    ScoreDeleteResponseSerializer,
    ScoreForSourceQuerySerializer,
    ScoreForSourceResponseSerializer,
    ScoreListQuerySerializer,
    ScoreResponseSerializer,
    ScoreSerializer,
    SubmitFeedbackSerializer,
    UpdateScoreSerializer,
)
from model_hub.utils.annotation_queue_helpers import (
    DEFAULT_QUEUE_ARCHIVED_MESSAGE,
    MADE_BY_ANSWER,
    DefaultQueueArchived,
    attach_unlinked_scores,
    get_or_create_source_queue_item,
    hold_queue_item,
    keep_added_items,
    pinned_source_project_ids,
    resolve_default_queue_item_for_source,
    resolve_source_object,
    resolve_source_organization_and_workspace,
    source_project,
    source_read_project_ids,
    span_source_trace_id,
    tracer_project_id_for_source,
)
from model_hub.utils.score_recording_gate import ScoreRecordingGate, ScoreTarget
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import workspace_context
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tracer.models.span_notes import SpanNotes
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

logger = structlog.get_logger(__name__)

FEEDBACK_TOKEN_SALT = "model_hub.scores.end_user_feedback.v1"
FEEDBACK_TOKEN_MAX_AGE = 7 * 24 * 60 * 60
FEEDBACK_TOKEN_ERROR = "Invalid or expired feedback token."

ERROR_RESPONSES = {
    400: ApiTextErrorResponseSerializer,
    403: ApiTextErrorResponseSerializer,
    404: ApiTextErrorResponseSerializer,
    409: ApiTextErrorResponseSerializer,
    500: ApiTextErrorResponseSerializer,
}


def _span_source_trace_id(source_type, source_obj):
    """Valid-UUID trace_id of an observation_span source, else None."""
    return span_source_trace_id(source_type, source_obj)


def _own_values(stored: tuple[Any, Any] | None) -> list[Any]:
    """The caller's current value and every earlier one, from ``(value, history)``."""
    if stored is None:
        return []
    value, history = stored
    return [
        value,
        *(entry.get("value") for entry in history or [] if isinstance(entry, dict)),
    ]


def _changed_value_error(
    label: AnnotationsLabels, value: Any, own_values: list[Any]
) -> str | None:
    """Why ``value`` breaks ``label``'s rules, or None.

    Only a new answer is checked: a value this score holds or held before
    (``own_values``) may be saved again, so a later label change does not block
    resaving it or taking back a newer answer.
    """
    from model_hub.views.annotation_queues import _validate_annotation_value_for_label

    if value in own_values:
        return None
    try:
        _validate_annotation_value_for_label(label, value)
    except ValueError as exc:
        return str(exc)
    return None


def _single_score_value_error(
    label: AnnotationsLabels, value: Any, own_values: list[Any]
) -> str | None:
    """Why ``value`` cannot be written to one score of ``label``, or None.

    ``own_values`` are that score's current and earlier values (see _own_values).
    """
    from model_hub.views.annotation_queues import _annotation_value_is_blank

    if _annotation_value_is_blank(value):
        return "value is required; delete the score instead."
    return _changed_value_error(label, value, own_values)


class QueueItemAccessError(Exception):
    """Raised when the caller cannot record a score on the requested queue item."""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)


def _check_explicit_queue_item_access(queue_item, user) -> None:
    """Enforce queue role and rework checks on explicit items.

    An item takes scores in every status of its queue, and also while the
    queue is archived; the queue then keeps its status and stays archived.
    """
    from model_hub.views.annotation_queues import (
        _has_queue_role,
        _targeted_rework_denies_user,
    )

    queue = queue_item.queue
    if queue.is_default:
        return

    # Admins count as managers of the queue. Asked on the loaded row, because
    # _has_queue_role knows them only while the queue is not archived.
    if user_has_annotation_queue_admin_access(queue, user):
        return

    if not _has_queue_role(
        queue.id,
        user,
        AnnotatorRole.ANNOTATOR.value,
        AnnotatorRole.MANAGER.value,
    ):
        raise QueueItemAccessError(
            status.HTTP_403_FORBIDDEN,
            "Only queue annotators or managers can annotate items.",
        )

    if _targeted_rework_denies_user(
        queue_item,
        user,
        allow_reviewer_override=True,
    ):
        raise QueueItemAccessError(
            status.HTTP_403_FORBIDDEN,
            "This item was sent back to a different annotator.",
        )


def _check_review_lock(queue_item, annotator, *, may_start: bool) -> None:
    """Refuse a change of ``annotator``'s answers while the item is under review.

    Open rework for them lifts the lock. With ``may_start``, so does having no
    answer yet on an item that others answered: they can still add theirs.
    """
    from model_hub.views.annotation_queues import (
        _has_open_rework_for_user,
        _scores_for_queue_item,
    )

    if (
        not queue_item.queue.requires_review
        or queue_item.review_status != "pending_review"
        or _has_open_rework_for_user(queue_item, annotator)
    ):
        return
    if may_start:
        item_scores = _scores_for_queue_item(queue_item)
        if (
            item_scores.exists()
            and not item_scores.filter(annotator=annotator).exists()
        ):
            return
    raise QueueItemAccessError(
        status.HTTP_400_BAD_REQUEST,
        "This item is waiting for review. It can be edited after a "
        "reviewer requests changes.",
    )


def _check_item_assignment(queue_item, *users) -> None:
    """Refuse the item unless its assignment admits one of ``users``.

    A default queue takes answers from everybody who can open the source.
    """
    from model_hub.views.annotation_queues import _manual_assignment_denial_reason

    queue = queue_item.queue
    if queue.is_default:
        return
    reason = None
    for user in users:
        reason = _manual_assignment_denial_reason(queue, queue_item, user)
        if not reason:
            return
    if reason:
        raise QueueItemAccessError(status.HTTP_403_FORBIDDEN, reason)


def _check_new_answers(queue_item, user, *, takes_back: bool = False) -> None:
    """The review and assignment rules of ``annotations/submit`` for a POST.

    ``takes_back`` is a save that only clears answers. As with DELETE, that is
    open during a review, and the item goes back to work.
    """
    if not takes_back:
        _check_review_lock(queue_item, user, may_start=True)
    _check_item_assignment(queue_item, user)


def _check_score_edit(score: Score, user) -> None:
    """The rules of ``annotations/submit`` for a PUT or PATCH of one score.

    An organization admin can edit another person's score. The item's review
    and rework are then those of the score's annotator, and the assignment may
    admit either of the two.
    """
    from model_hub.views.annotation_queues import _targeted_rework_denies_user

    queue_item = score.queue_item
    if queue_item is None:
        return
    annotator = score.annotator
    is_own = score.annotator_id == user.pk
    if not queue_item.queue.is_default:
        _check_explicit_queue_item_access(queue_item, user)
        if not is_own and _targeted_rework_denies_user(queue_item, annotator):
            raise QueueItemAccessError(
                status.HTTP_403_FORBIDDEN,
                "This item was sent back to a different annotator.",
            )
    _check_review_lock(queue_item, annotator, may_start=False)
    if is_own or annotator is None:
        _check_item_assignment(queue_item, user)
    else:
        _check_item_assignment(queue_item, annotator, user)


def _is_changed_answer(own_values: list[Any], value: Any) -> bool:
    """Whether ``value`` differs from the current one (see _own_values)."""
    if not own_values:
        return True
    current = own_values[0]
    return bool(current != value) or type(current) is not type(value)


def _resolve_queue_item(
    queue_item_id, source_type, source_obj, organization, user, *, request=None
):
    """Return a ``QueueItem`` to attribute a score to.

    If the request includes ``queue_item_id``, validate and return it.
    Otherwise fall back to the source's default queue, creating both the
    queue and the item if necessary, or restoring an archived default queue
    when *request* comes from a workspace writer.
    """
    if queue_item_id:
        try:
            # Held until the save is done, so that a review that starts or ends
            # meanwhile waits. Only the item, not the queue joined to it.
            queue_item = (
                QueueItem.objects.select_related("queue")
                .select_for_update(of=("self",), no_key=True)
                .get(
                    pk=queue_item_id,
                    organization=organization,
                    deleted=False,
                )
            )
        except QueueItem.DoesNotExist:
            # An item that an answer made goes with that answer. Whoever gives
            # it again names the item it stood on: it gets a new one.
            if not QueueItem.all_objects.filter(
                pk=queue_item_id,
                organization=organization,
                queue__is_default=True,
                metadata=MADE_BY_ANSWER,
            ).exists():
                return None
            return resolve_default_queue_item_for_source(
                source_type, source_obj, organization, user, request=request
            )
        fk_field = SCORE_SOURCE_FK_MAP.get(source_type)
        queue_item_source_id = (
            getattr(queue_item, f"{fk_field}_id", None) if fk_field else None
        )
        if queue_item.source_type != source_type or str(queue_item_source_id) != str(
            source_obj.pk
        ):
            logger.warning(
                "score_queue_item_source_mismatch",
                queue_item_id=str(queue_item_id),
                requested_source_type=source_type,
                requested_source_id=str(source_obj.pk),
                queue_item_source_type=queue_item.source_type,
                queue_item_source_id=str(queue_item_source_id),
            )
            return None
        _check_explicit_queue_item_access(queue_item, user)
        return queue_item
    return resolve_default_queue_item_for_source(
        source_type, source_obj, organization, user, request=request
    )


def _resolve_and_hold_queue_item(
    queue_item_id, source_type, source_obj, organization, user, *, request=None
):
    """``_resolve_queue_item`` for a save, inside its transaction.

    Taking the last answer back deletes an item that answers made. A default
    queue's item is held, so that it stays until the save is done; one that
    went before it was held is resolved again.
    """
    while True:
        queue_item = _resolve_queue_item(
            queue_item_id,
            source_type,
            source_obj,
            organization,
            user,
            request=request,
        )
        if queue_item is None or not queue_item.queue.is_default:
            return queue_item
        if hold_queue_item(queue_item.pk):
            # It was read before it was held.
            queue_item.refresh_from_db(fields=["status", "review_status"])
            return queue_item


def _score_project_conflict(
    queue_item, tracer_project_id, *, source_lookup, label_ids, annotator_id
):
    """Why saving on *queue_item* as *tracer_project_id* would move a score to
    another project, or ``None``.

    A trace / span id can exist in several projects, and each copy's default
    queue holds its own item for it. The upsert keys on the queue item and
    writes the resolved copy's project, so a save through another copy's item
    found that copy's score and re-attributed it to this one. A queue item
    belongs to ``QueueItem.project``, else to its project-scoped queue; an item
    attributed to neither is shared, but each of its scores stays with the copy
    that wrote it.
    """
    if not tracer_project_id:
        return None
    item_project_id = queue_item.project_id or queue_item.queue.project_id
    if item_project_id and str(item_project_id) != str(tracer_project_id):
        return get_error_message("SCORE_PROJECT_MISMATCH")
    moved = (
        Score.no_workspace_objects.filter(
            **source_lookup,
            label_id__in=label_ids,
            annotator_id=annotator_id,
            queue_item=queue_item,
            tracer_project_id__isnull=False,
            deleted=False,
        )
        .exclude(tracer_project_id=tracer_project_id)
        .exists()
    )
    if moved:
        return get_error_message("SCORE_PROJECT_MISMATCH_EXISTING_SCORE")
    return None


def _labels_of_other_projects(labels, tracer_project_id, queue_item):
    """The ids of those *labels* that cannot be used on a source of
    *tracer_project_id*, because they belong to another project.

    A label with no project is for all of them. A queue may hold labels of any
    project of its workspace: the label pickers offer them all, and the answers
    to them are saved here. So one that *queue_item*'s queue holds is fine. A
    source with no tracer project (a dataset row, a call) takes any label.
    """
    from model_hub.models.annotation_queues import AnnotationQueueLabel

    if not tracer_project_id:
        return set()
    others = {
        label.pk
        for label in labels
        if label.project_id and str(label.project_id) != str(tracer_project_id)
    }
    if not others:
        return others
    held = AnnotationQueueLabel.no_workspace_objects.filter(
        queue_id=queue_item.queue_id, label_id__in=others
    ).values_list("label_id", flat=True)
    return others.difference(held)


def _safe_auto_create_queue_items_for_default_queues(*args, **kwargs):
    """Wrap ``_auto_create_queue_items_for_default_queues`` so a failure
    inside an ``on_commit`` hook can't bubble (hooks have no error path)."""
    try:
        _auto_create_queue_items_for_default_queues(*args, **kwargs)
    except Exception:
        logger.exception("auto_create_queue_items_failed", args=str(args))


def _safe_auto_complete_queue_items(*args, **kwargs):
    """Wrap ``_auto_complete_queue_items`` for use inside ``on_commit`` hooks."""
    try:
        _auto_complete_queue_items(*args, **kwargs)
    except Exception:
        logger.exception("auto_complete_queue_items_failed", args=str(args))


def _bulk_scores_result(
    # ``ScoreSerializer(many=True).data``: a ReturnList the stubs type as ReturnDict.
    scores: Any = None,
    errors: list[str] | None = None,
    failed_reasons: dict[str, str] | None = None,
    success_labels: list[str] | None = None,
) -> dict[str, Any]:
    """Bulk-create response; ``failed_reasons`` owns the per-label failures."""
    failed_reasons = failed_reasons or {}
    return {
        "scores": scores or [],
        "errors": errors or [],
        "failed_labels": list(failed_reasons),
        "failed_reasons": failed_reasons,
        "success_labels": success_labels or [],
    }


def _auto_complete_queue_items(source_type, source_obj, annotator):
    """
    Check if any QueueItem references this source and auto-complete if
    all required labels are now scored *in that queue's context*.

    Scores are now per-queue (Score.queue_item is non-null), so a score
    filled in Queue A no longer auto-completes Queue B's item even if
    both have the same required labels — each queue is its own review
    context. We fetch scored label IDs per queue_item rather than across
    the whole source.
    """
    from collections import defaultdict

    from model_hub.models.annotation_queues import AnnotationQueueLabel

    fk_field = SCORE_SOURCE_FK_MAP.get(source_type)
    if not fk_field:
        return

    # Write the FK id, not the object: a CHSpan isn't an ObservationSpan instance,
    # so passing the object raises. .pk/.id is the str id for both PG models and CHSpan.
    source_pk = getattr(source_obj, "pk", None) or getattr(source_obj, "id", None)
    if source_pk is None:
        return

    # Find queue items pointing to this source that are not yet completed.
    # Items of an archived queue count too, so they are up to date when the
    # queue is restored.
    queue_items = QueueItem.objects.filter(
        **{f"{fk_field}_id": source_pk},
        deleted=False,
        status__in=[QueueItemStatus.PENDING.value, QueueItemStatus.IN_PROGRESS.value],
    ).select_related("queue")

    queue_items = list(queue_items)
    if not queue_items:
        return

    # Batch: collect scored label IDs per queue_item in one query
    queue_item_ids = [qi.id for qi in queue_items]
    scored_by_item = defaultdict(set)
    for label_id, queue_item_id in Score.objects.filter(
        **{f"{fk_field}_id": source_pk},
        annotator=annotator,
        queue_item_id__in=queue_item_ids,
        deleted=False,
    ).values_list("label_id", "queue_item_id"):
        scored_by_item[queue_item_id].add(label_id)

    # Batch-fetch required labels for all relevant queues upfront (avoids N+1)
    queue_ids = {qi.queue_id for qi in queue_items}
    required_by_queue = defaultdict(set)
    for ql in AnnotationQueueLabel.objects.filter(
        queue_id__in=queue_ids, deleted=False, required=True
    ):
        required_by_queue[ql.queue_id].add(ql.label_id)

    from model_hub.views.annotation_queues import (
        _has_queue_role,
        _item_has_required_label_coverage,
        _scores_for_queue_item,
    )

    role_cache: dict[Any, bool] = {}
    for qi in queue_items:
        required_label_ids = required_by_queue.get(qi.queue_id, set())
        if not required_label_ids:
            continue
        if not qi.queue.is_default:
            if annotator is None:
                continue
            can_annotate = role_cache.get(qi.queue_id)
            if can_annotate is None:
                can_annotate = _has_queue_role(
                    qi.queue_id,
                    annotator,
                    AnnotatorRole.ANNOTATOR.value,
                    AnnotatorRole.MANAGER.value,
                ) or user_has_annotation_queue_admin_access(qi.queue, annotator)
                role_cache[qi.queue_id] = can_annotate
            if not can_annotate:
                continue

        # If all required labels are scored *for this queue_item*, evaluate
        # the queue's annotations_required and requires_review settings before
        # transitioning status.
        if required_label_ids <= scored_by_item.get(qi.id, set()):
            required_count = max(int(qi.queue.annotations_required or 1), 1)
            annotation_count = (
                _scores_for_queue_item(qi).values("annotator").distinct().count()
            )
            has_coverage = _item_has_required_label_coverage(qi, required_label_ids)
            if annotation_count >= required_count and has_coverage:
                if qi.queue.requires_review:
                    qi.status = QueueItemStatus.IN_PROGRESS.value
                    qi.review_status = "pending_review"
                    qi.save(update_fields=["status", "review_status", "updated_at"])
                else:
                    qi.status = QueueItemStatus.COMPLETED.value
                    qi.save(update_fields=["status", "updated_at"])
                    logger.info(
                        "queue_item_auto_completed",
                        queue_item_id=str(qi.id),
                        source_type=source_type,
                        annotator_id=str(annotator.id) if annotator else None,
                    )
            elif qi.status != QueueItemStatus.IN_PROGRESS.value:
                qi.status = QueueItemStatus.IN_PROGRESS.value
                qi.save(update_fields=["status", "updated_at"])


def _settle_queue_item(queue_item_id):
    """Bring a queue item in line with an answer taken back, by DELETE or a clear.

    A default queue's item that only an answer had made goes with its last one,
    unless somebody was assigned to it, has it open to answer or wrote on it.
    Any other one is work to do again, as far as its required labels lack an
    answer now.
    """
    from model_hub.models.annotation_queues import (
        QueueItemNote,
        QueueItemReviewThread,
    )
    from model_hub.views.annotation_queues import (
        _item_has_required_label_coverage,
        _queue_item_has_assignments,
    )

    item = (
        QueueItem.no_workspace_objects.select_for_update(of=("self",), no_key=True)
        .select_related("queue")
        .filter(pk=queue_item_id, deleted=False)
        .first()
    )
    if item is None:
        return
    here = {"queue_item_id": item.pk, "deleted": False}
    is_answered = Score.no_workspace_objects.filter(**here).exists()
    now = timezone.now()
    is_reserved = item.reserved_by_id is not None and (
        item.reservation_expires_at is None or item.reservation_expires_at > now
    )
    if (
        not is_answered
        and item.queue.is_default
        and item.metadata == MADE_BY_ANSWER
        and not is_reserved
        and not _queue_item_has_assignments(item)
        and not QueueItemNote.no_workspace_objects.filter(**here).exists()
        and not QueueItemReviewThread.no_workspace_objects.filter(**here).exists()
    ):
        item.deleted = True
        item.deleted_at = now
        item.save(update_fields=["deleted", "deleted_at", "updated_at"])
        return
    if item.status not in (
        QueueItemStatus.COMPLETED.value,
        QueueItemStatus.IN_PROGRESS.value,
    ):
        return
    if is_answered and _item_has_required_label_coverage(item):
        return
    # What was up for review, or reviewed, is not there any more; a reviewer's
    # request for changes still stands.
    clears_review = (
        item.status == QueueItemStatus.COMPLETED.value
        or item.review_status == "pending_review"
    )
    item.status = (
        QueueItemStatus.IN_PROGRESS.value
        if is_answered
        else QueueItemStatus.PENDING.value
    )
    update_fields = ["status", "updated_at"]
    if clears_review:
        item.review_status = None
        item.reviewed_by = None
        item.reviewed_at = None
        update_fields += ["review_status", "reviewed_by", "reviewed_at"]
    item.save(update_fields=update_fields)


def _reopen_approved_item(queue_item) -> None:
    """Take back an approval once an answer it covered has changed.

    The item goes to the reviewers again if it still has all its answers, as
    when an annotator completes it. Else it is work to do, as after a DELETE.
    """
    from model_hub.views.annotation_queues import (
        _item_has_required_label_coverage,
        _scores_for_queue_item,
    )

    if queue_item.review_status != "approved":
        return
    queue = queue_item.queue
    annotators = (
        _scores_for_queue_item(queue_item).values("annotator").distinct().count()
    )
    required = max(int(queue.annotations_required or 1), 1)
    has_coverage = _item_has_required_label_coverage(queue_item)
    is_answered = annotators >= required and has_coverage
    if queue.requires_review or not is_answered:
        queue_item.status = QueueItemStatus.IN_PROGRESS.value
    queue_item.review_status = (
        "pending_review" if queue.requires_review and is_answered else None
    )
    queue_item.reviewed_by = None
    queue_item.reviewed_at = None
    queue_item.save(
        update_fields=[
            "status",
            "review_status",
            "reviewed_by",
            "reviewed_at",
            "updated_at",
        ]
    )


def _auto_create_queue_items_for_default_queues(
    source_type, source_obj, label_ids, organization=None, *, score_project_id=None
):
    """
    For default queues: auto-create a QueueItem when someone annotates a source
    that belongs to the queue's scope (project, dataset, or agent_definition).
    This enables lazy queue item creation — labels show up for all sources in
    the scope, but queue items are only created when someone actually annotates.

    ``score_project_id`` limits the scores attached to the item to those stored
    for that tracer project (or with none), for a span id that has a copy in
    several projects.
    """
    from model_hub.models.annotation_queues import (
        PROJECT_SCOPED_QUEUE_FKS,
        SOURCE_TYPE_FK_MAP,
        AnnotationQueue,
    )
    from model_hub.models.choices import AnnotationQueueStatusChoices

    if organization is None:
        return

    fk_field = SOURCE_TYPE_FK_MAP.get(source_type)
    if not fk_field:
        return

    source_org, source_workspace = resolve_source_organization_and_workspace(
        source_type, source_obj, organization=organization
    )
    if source_org is None:
        return
    if source_org.pk != organization.pk:
        logger.warning(
            "auto_create_queue_items_source_org_mismatch",
            source_type=source_type,
            expected_org=str(organization.pk),
            actual_org=str(source_org.pk),
        )
        return
    if source_workspace is not None:
        source_ws_org_id = getattr(source_workspace, "organization_id", None)
        if source_ws_org_id != source_org.pk:
            return

    # Build scope filters for default queues this source belongs to
    scope_q = Q()

    # Project-scoped: trace, observation_span, trace_session. Their CH duck-typed
    # sources carry only ``project_id`` (no ``.project`` relation), so resolve the
    # Project row org-scoped rather than reading a relation that's always None.
    project = source_project(source_obj, source_org)
    if project:
        scope_q |= Q(project=project)

    # Dataset-scoped: dataset_row has dataset FK
    dataset = getattr(source_obj, "dataset", None)
    if dataset and getattr(dataset, "organization_id", None) == source_org.pk:
        scope_q |= Q(dataset=dataset)

    # Agent-definition-scoped: call_execution → test_execution → agent_definition
    if source_type == "call_execution":
        test_execution = getattr(source_obj, "test_execution", None)
        if test_execution:
            agent_definition = getattr(test_execution, "agent_definition", None)
            if agent_definition:
                agent_org_id = getattr(agent_definition, "organization_id", None)
                if agent_org_id == source_org.pk:
                    scope_q |= Q(agent_definition=agent_definition)

    # Agent-definition-scoped via voice observability:
    # trace/span → project → observability_provider → agent_definition
    if source_type in ("trace", "observation_span", "trace_session") and project:
        try:
            from simulate.models.agent_definition import AgentDefinition

            agent_def_ids = list(
                AgentDefinition.no_workspace_objects.filter(
                    observability_provider__project=project,
                    organization=source_org,
                    deleted=False,
                ).values_list("id", flat=True)
            )
            if agent_def_ids:
                scope_q |= Q(agent_definition_id__in=agent_def_ids)
        except Exception:
            logger.exception(
                "auto_create_agent_def_lookup_failed",
                source_type=source_type,
            )

    if not scope_q:
        return

    if source_workspace is not None:
        workspace_q = Q(workspace=source_workspace)
        if getattr(source_workspace, "is_default", False):
            workspace_q |= Q(workspace__isnull=True)
    else:
        default_ws_q = Q(
            workspace__is_default=True,
            workspace__organization=source_org,
        )
        workspace_q = Q(workspace__isnull=True) | default_ws_q

    # Find default queues for this scope that include any of these labels
    default_queues = AnnotationQueue.no_workspace_objects.filter(
        scope_q,
        workspace_q,
        organization=source_org,
        is_default=True,
        deleted=False,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        queue_labels__label_id__in=label_ids,
        queue_labels__deleted=False,
    ).distinct()

    for queue in default_queues:
        # A tracer default queue is over the source's project; the item
        # records it, as resolve_default_queue_item_for_source does. Other
        # default queues have no project. A queue can hold a stamped and a
        # legacy unknown-project row for one collector ID; the shared lookup
        # picks one instead of raising MultipleObjectsReturned.
        project_id = queue.project_id
        if not project_id and fk_field in PROJECT_SCOPED_QUEUE_FKS:
            project_id = getattr(project, "id", None) or getattr(
                source_obj, "project_id", None
            )
        with cooperative_pg_response_writer(), transaction.atomic():
            # As for a save: an item that went before it was held is made again.
            while True:
                item, _ = get_or_create_source_queue_item(
                    queue,
                    source_type,
                    source_obj.pk,
                    project_id=project_id,
                    defaults={
                        "organization": source_org,
                        "workspace": queue.workspace,
                        "status": QueueItemStatus.PENDING.value,
                        "metadata": dict(MADE_BY_ANSWER),
                    },
                    manager=QueueItem.no_workspace_objects,
                )
                if hold_queue_item(item.pk):
                    break
            attach_unlinked_scores(
                item,
                queue.queue_labels.filter(deleted=False).values_list(
                    "label_id", flat=True
                ),
                project_id=score_project_id,
            )


class _ScorePagination(ExtendedPageNumberPagination):
    """``ScoreListQuerySerializer`` accepts ``limit`` or ``page_size`` up to 1000."""

    max_page_size = 1000

    def get_page_size(self, request):
        if self.page_size_query_param in request.query_params:
            return super().get_page_size(request)

        page_size = getattr(request, "validated_query_data", {}).get("page_size")
        if page_size is not None:
            return min(page_size, self.max_page_size)

        return super().get_page_size(request)


class ScoreViewSet(viewsets.ModelViewSet):
    """
    Universal Score CRUD.

    GET    /model-hub/scores/?source_type=trace&source_id=<uuid>
    POST   /model-hub/scores/                 (single score)
    POST   /model-hub/scores/bulk/            (multiple scores on one source)
    DELETE /model-hub/scores/<id>/
    """

    permission_classes = [IsAuthenticated]
    serializer_class = ScoreSerializer
    pagination_class = _ScorePagination
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=FeedbackTokenSerializer,
        responses={200: FeedbackTokenResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"], url_path="feedback-token")
    def feedback_token(self, request):
        """Mint a write-only, single-use capability for a trace/span feedback key.

        Keys reuse an unambiguous project label by name. New keys get a numeric
        label (ratings/thumbs can be numbers); structured values remain JSON.
        Neither the API key nor any trace content is included in the token.
        """
        data = request.validated_data
        organization = getattr(request, "organization", None)
        if organization is None:
            return self._gm.bad_request("Invalid feedback source or key.")
        source_type = "observation_span" if data["source_type"] == "span" else "trace"
        source = resolve_source_object(
            source_type,
            data["source_id"],
            organization=organization,
            workspace=getattr(request, "workspace", None),
        )
        if source is None:
            return self._gm.bad_request("Invalid feedback source or key.")
        project = source_project(source, organization)
        if project is None:
            return self._gm.bad_request("Invalid feedback source or key.")

        try:
            with cooperative_pg_response_writer(), transaction.atomic():
                # Serialize our key provisioning within the project, avoiding
                # competing get_or_create/full_clean calls for a brand-new key.
                # The lock leaves foreign key checks free: a save that holds the
                # item this waits for may add a note of the project.
                type(project).no_workspace_objects.select_for_update(no_key=True).get(
                    pk=project.pk
                )
                labels = list(
                    AnnotationsLabels.objects.filter(
                        organization=organization,
                        project=project,
                        name=data["key"],
                        deleted=False,
                    )[:2]
                )
                if len(labels) > 1:
                    return self._gm.bad_request("Invalid feedback source or key.")
                label = (
                    labels[0]
                    if labels
                    else AnnotationsLabels.objects.create(
                        name=data["key"],
                        type=AnnotationTypeChoices.NUMERIC.value,
                        settings={},
                        allow_notes=True,
                        organization=organization,
                        workspace=project.workspace
                        or getattr(request, "workspace", None),
                        project=project,
                    )
                )
                item = _resolve_and_hold_queue_item(
                    None,
                    source_type,
                    source,
                    organization,
                    request.user,
                    request=request,
                )
                if item is None or str(item.project_id) != str(project.pk):
                    raise ValidationError("No feedback queue for this project.")
                # The token names this item: it does not go with an answer that
                # somebody takes back before the feedback is given.
                keep_added_items(item.queue, pk=item.pk)
                payload = {
                    "source_type": source_type,
                    "source_id": str(getattr(source, "pk", None) or source.id),
                    "key": data["key"],
                    "label_id": str(label.pk),
                    "organization_id": str(organization.pk),
                    "workspace_id": (
                        str(item.workspace_id) if item.workspace_id else None
                    ),
                    "project_id": str(project.pk),
                    "queue_item_id": str(item.pk),
                    "score_id": str(uuid.uuid4()),
                    "expires_in": data["expires_in"],
                }
                token = signing.dumps(payload, salt=FEEDBACK_TOKEN_SALT)
        except (ValidationError, IntegrityError, DefaultQueueArchived):
            return self._gm.bad_request("Invalid feedback source or key.")
        response = self._gm.success_response(
            {
                "token": token,
                "url_path": reverse("scores-feedback"),
                "expires_at": (
                    timezone.now().replace(microsecond=0)
                    + timedelta(seconds=data["expires_in"])
                ).isoformat(),
            }
        )
        response["Cache-Control"] = "no-store"
        return response

    @validated_request(
        request_serializer=SubmitFeedbackSerializer,
        responses={200: FeedbackAcceptedResponseSerializer, **ERROR_RESPONSES},
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="feedback",
        authentication_classes=[],
        permission_classes=[AllowAny],
    )
    def feedback(self, request):
        """Accept only the signed capability; never return source or score data."""
        data = request.validated_data
        try:
            payload = signing.loads(
                data["token"], salt=FEEDBACK_TOKEN_SALT, max_age=FEEDBACK_TOKEN_MAX_AGE
            )
            # The shorter, per-token lifetime is itself signature-protected.
            signing.loads(
                data["token"], salt=FEEDBACK_TOKEN_SALT, max_age=payload["expires_in"]
            )
        except (signing.BadSignature, ValueError, TypeError, KeyError):
            return self._gm.bad_request(FEEDBACK_TOKEN_ERROR)

        source_type = payload["source_type"]
        fk_field = SCORE_SOURCE_FK_MAP[source_type]
        item = (
            QueueItem.no_workspace_objects.select_related(
                "organization", "workspace", "queue"
            )
            .filter(
                pk=payload["queue_item_id"],
                organization_id=payload["organization_id"],
                workspace_id=payload["workspace_id"],
                project_id=payload["project_id"],
                queue__organization_id=payload["organization_id"],
                queue__project_id=payload["project_id"],
                queue__deleted=False,
                source_type=source_type,
                **{f"{fk_field}_id": payload["source_id"]},
                deleted=False,
            )
            .first()
        )
        label = AnnotationsLabels.no_workspace_objects.filter(
            pk=payload["label_id"],
            name=payload["key"],
            organization_id=payload["organization_id"],
            project_id=payload["project_id"],
            deleted=False,
        ).first()
        if item is None or label is None:
            return self._gm.bad_request(FEEDBACK_TOKEN_ERROR)

        # Scope all resolver/model hooks to the capability, not browser headers,
        # cookies or an ambient authenticated workspace.
        with workspace_context(item.workspace, organization=item.organization):
            source = resolve_source_object(
                source_type,
                payload["source_id"],
                organization=item.organization,
                workspace=item.workspace,
                project_id=payload["project_id"],
            )
            if source is None or str(source.project_id) != payload["project_id"]:
                return self._gm.bad_request(FEEDBACK_TOKEN_ERROR)
            value: Any
            if "score" in data and "value" in data:
                value = {"score": data["score"], "value": data["value"]}
            else:
                value = data.get("value", data.get("score"))
                if not isinstance(value, dict):
                    value = {"value": value}
            trace_id = _span_source_trace_id(source_type, source)
            try:
                with cooperative_pg_response_writer(), transaction.atomic():
                    # The item can have been removed since it was read.
                    if not hold_queue_item(item.pk):
                        return self._gm.bad_request(FEEDBACK_TOKEN_ERROR)
                    # A token's random Score PK makes retries single-use, even
                    # concurrently or after soft deletion. Different tokens can
                    # collect independent anonymous feedback on the same key.
                    Score.no_workspace_objects.create(
                        id=payload["score_id"],
                        source_type=source_type,
                        **{f"{fk_field}_id": payload["source_id"]},
                        **({"trace_id": trace_id} if trace_id else {}),
                        label=label,
                        queue_item=item,
                        annotator=None,
                        score_source=ScoreSource.END_USER.value,
                        value=value,
                        notes=data.get("comment", ""),
                        organization=item.organization,
                        workspace=item.workspace,
                        tracer_project_id=payload["project_id"],
                    )
            except IntegrityError:
                return self._gm.bad_request(FEEDBACK_TOKEN_ERROR)
        return self._gm.success_response({"accepted": True})

    def get_queryset(self):
        qs = Score.objects.filter(
            organization=self.request.organization,
            deleted=False,
        ).select_related("label", "annotator", "queue_item__queue")

        query_params = getattr(self, "_validated_score_list_query", {})
        # Filter by source
        source_type = query_params.get("source_type")
        source_id = query_params.get("source_id")
        if source_type and source_id:
            fk_field = SCORE_SOURCE_FK_MAP.get(source_type)
            if fk_field:
                # Pin source_type too: span Scores now carry a denormalized trace_id
                # (for the trace-detail rollup), so a trace_id= filter alone would also match them.
                qs = qs.filter(source_type=source_type, **{f"{fk_field}_id": source_id})

        # Filter by label
        label_id = query_params.get("label_id")
        if label_id:
            qs = qs.filter(label_id=label_id)

        # Filter by annotator
        annotator_id = query_params.get("annotator_id")
        if annotator_id:
            qs = qs.filter(annotator_id=annotator_id)

        return qs.order_by("-created_at")

    @validated_request(
        query_serializer=ScoreListQuerySerializer,
        auto_schema=ExplicitQueryAutoSchema,
        framework_query_params=("page", "limit"),
    )
    def list(self, request, *args, **kwargs):
        self._validated_score_list_query = request.validated_query_data
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        scores = list(page) if page is not None else list(queryset)
        serializer = self.get_serializer(scores, many=True)
        gate = ScoreRecordingGate.for_request(request)
        served = gate.serve_scores(scores, serializer.data)
        if page is not None:
            return self.get_paginated_response(served)
        return Response(served)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        gate = ScoreRecordingGate.for_request(request)
        return Response(gate.serve_score(instance, serializer.data))

    @validated_request(
        request_serializer=CreateScoreSerializer,
        responses={200: ScoreResponseSerializer, **ERROR_RESPONSES},
    )
    def create(self, request, *args, **kwargs):
        """Create a single score."""
        data = request.validated_data

        source_type = data["source_type"]
        source_id = data["source_id"]
        label_id = data["label_id"]

        fk_field = SCORE_SOURCE_FK_MAP.get(source_type)
        if not fk_field:
            return self._gm.bad_request(f"Invalid source_type: {source_type}")

        # Tracer sources (trace / observation_span / trace_session) resolve
        # CH-native via the single boundary — the PG tracer tables are dropped.
        # project_id pins the trace / span to the project it was opened from.
        source_obj = resolve_source_object(
            source_type,
            source_id,
            organization=request.organization,
            workspace=getattr(request, "workspace", None),
            project_id=data.get("project_id"),
        )
        if not source_obj:
            return self._gm.not_found(f"Source not found: {source_type}={source_id}")

        try:
            label = AnnotationsLabels.objects.get(
                pk=label_id, organization=request.organization, deleted=False
            )
        except AnnotationsLabels.DoesNotExist:
            return self._gm.not_found(f"Label not found: {label_id}")

        tracer_project_id = tracer_project_id_for_source(source_type, source_obj)
        source_trace_id = _span_source_trace_id(source_type, source_obj)
        with cooperative_pg_response_writer(), transaction.atomic():
            # Resolve the queue context the score belongs to. Every Score must
            # have a non-null queue_item — caller may pass an explicit one
            # (queue-flow annotation), otherwise we attribute it to the source's
            # default queue (auto-created if missing). Per product decision:
            # there is no truly "inline" score; everything lives in a queue.
            try:
                queue_item = _resolve_and_hold_queue_item(
                    data.get("queue_item_id"),
                    source_type,
                    source_obj,
                    request.organization,
                    request.user,
                    request=request,
                )
                if queue_item is not None:
                    _check_new_answers(queue_item, request.user)
            except DefaultQueueArchived:
                return self._gm.bad_request(DEFAULT_QUEUE_ARCHIVED_MESSAGE)
            except QueueItemAccessError as exc:
                return self._gm.custom_error_response(exc.status_code, exc.message)
            if queue_item is None:
                return self._gm.bad_request(
                    "Cannot resolve a default annotation queue for this source. "
                    "Pass an explicit queue_item_id or score from a queue flow."
                )
            if _labels_of_other_projects([label], tracer_project_id, queue_item):
                # Leave no item behind that was made for this score.
                transaction.set_rollback(True)
                return self._gm.not_found(f"Label not found: {label_id}")
            conflict = _score_project_conflict(
                queue_item,
                tracer_project_id,
                source_lookup={f"{fk_field}_id": source_obj.pk},
                label_ids=[label.pk],
                annotator_id=request.user.pk,
            )
            if conflict:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    conflict,
                    code=ApiErrorCode.SCORE_PROJECT_MISMATCH,
                )

            if queue_item.queue.is_default:
                # The answer this one replaces may belong to no item yet.
                attach_unlinked_scores(
                    queue_item, [label.pk], project_id=tracer_project_id
                )
            own_score_lookup = {
                f"{fk_field}_id": source_obj.pk,
                "label_id": label.pk,
                "annotator_id": request.user.pk,
                "queue_item": queue_item,
                "deleted": False,
            }
            own_values = _own_values(
                Score.no_workspace_objects.filter(**own_score_lookup)
                .values_list("value", "value_history")
                .first()
            )
            value_error = _single_score_value_error(label, data["value"], own_values)
            if value_error:
                # Drop the default queue item this request may have made.
                transaction.set_rollback(True)
                return self._gm.bad_request(value_error)
            # Upsert: update if exists, create if not.
            #
            # WHY no_workspace_objects is used here:
            # The default manager adds a LEFT JOIN on the nullable workspace FK
            # for workspace-scoped filtering.  PostgreSQL's SELECT … FOR UPDATE
            # (used internally by update_or_create) cannot be applied to the
            # nullable side of an outer join, causing
            # "FOR UPDATE cannot be applied to the nullable side of an outer join".
            # Using no_workspace_objects bypasses that LEFT JOIN.  The workspace
            # field is still populated automatically via the post-save signal
            # (set_workspace_from_organization), so workspace-scoped reads
            # continue to work correctly.
            score, created = Score.no_workspace_objects.update_or_create(
                **own_score_lookup,
                defaults={
                    "source_type": source_type,
                    "value": data["value"],
                    "score_source": data.get("score_source", "human"),
                    "notes": data.get("notes", ""),
                    "organization": request.organization,
                    "workspace": getattr(request, "workspace", None)
                    or getattr(queue_item, "workspace", None),
                    # Denormalized trace locator so a span Score (incl. CH-only spans
                    # with no PG row to join) rolls up to its trace in the trace-detail map.
                    **({"trace_id": source_trace_id} if source_trace_id else {}),
                    # Denormalized tracer project id for cheap label discovery.
                    **(
                        {"tracer_project_id": tracer_project_id}
                        if tracer_project_id
                        else {}
                    ),
                },
            )
            if _is_changed_answer(own_values, data["value"]):
                _reopen_approved_item(queue_item)

            # Run queue side-effects AFTER the transaction commits — see
            # https://docs.djangoproject.com/en/5.1/topics/db/transactions/#django.db.transaction.on_commit
            # Bare ``except Exception`` inside ``atomic()`` would catch the
            # error but leave the transaction in a "needs rollback" state;
            # the Score would commit, the response would say success, but
            # subsequent ORM calls in the same request would raise
            # ``TransactionManagementError``. ``on_commit`` runs the work
            # outside the transaction, so a failure there can't poison the
            # write that already happened.
            # A trace / span id can have a copy in several projects: attach
            # only the resolved copy's scores (or unattributed ones) to its
            # project's default queue items.
            transaction.on_commit(
                lambda: _safe_auto_create_queue_items_for_default_queues(
                    source_type,
                    source_obj,
                    [label_id],
                    request.organization,
                    score_project_id=tracer_project_id or None,
                )
            )
            transaction.on_commit(
                lambda: _safe_auto_complete_queue_items(
                    source_type, source_obj, request.user
                )
            )

        result = ScoreSerializer(score).data
        return self._gm.success_response(result)

    @validated_request(
        request_serializer=BulkCreateScoresSerializer,
        responses={200: BulkCreateScoresResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"], url_path="bulk")
    def bulk_create(self, request):
        """Create multiple scores on a single source (e.g. from inline annotator)."""
        from model_hub.views.annotation_queues import _annotation_value_is_blank

        data = request.validated_data

        source_type = data["source_type"]
        source_id = data["source_id"]
        span_notes = data.get("span_notes")  # None when field was not sent
        span_notes_source_id = data.get("span_notes_source_id")
        project_id = data.get("project_id")

        fk_field = SCORE_SOURCE_FK_MAP.get(source_type)
        if not fk_field:
            return self._gm.bad_request(f"Invalid source_type: {source_type}")

        # Tracer sources resolve CH-native via the single boundary (see create()).
        # project_id pins the trace / span to the project it was opened from.
        source_obj = resolve_source_object(
            source_type,
            source_id,
            organization=request.organization,
            workspace=getattr(request, "workspace", None),
            project_id=project_id,
        )
        if not source_obj:
            return self._gm.not_found(f"Source not found: {source_type}={source_id}")

        span_notes_target = None
        if span_notes is not None:
            if source_type == "observation_span":
                span_notes_target = source_obj
            elif span_notes_source_id:
                span_notes_target = resolve_source_object(
                    "observation_span",
                    span_notes_source_id,
                    organization=request.organization,
                    workspace=getattr(request, "workspace", None),
                    project_id=project_id,
                )
                if not span_notes_target:
                    return self._gm.not_found(
                        f"Span notes source not found: {span_notes_source_id}"
                    )

        label_ids = {score_data["label_id"] for score_data in data["scores"]}
        tracer_project_id = tracer_project_id_for_source(source_type, source_obj)
        created_scores = []
        errors = []
        source_trace_id = _span_source_trace_id(source_type, source_obj)
        # SpanNotes.span (db_constraint=False FK) rejects a CHSpan object on assignment;
        # write the id form so collector-only spans work.
        span_notes_pk = (
            getattr(span_notes_target, "pk", None)
            or getattr(span_notes_target, "id", None)
            if span_notes_target is not None
            else None
        )

        with cooperative_pg_response_writer(), transaction.atomic():
            # Match archive/restore lock order: revision writer, then label rows
            # in PK order. Only lock labels, not their workspaces.
            locked_labels = (
                AnnotationsLabels.all_objects.filter(
                    organization=request.organization, pk__in=label_ids
                )
                .order_by("pk")
                .select_for_update(of=("self",), no_key=True)
            )
            labels = {label.pk: label for label in locked_labels}
            active_label_ids = [
                label.pk for label in labels.values() if not label.deleted
            ]
            # Don't start a review for a stale form with nothing left to save.
            if (
                not active_label_ids
                and label_ids == labels.keys()
                and span_notes is None
                and not data.get("queue_item_id")
            ):
                return self._gm.success_response(_bulk_scores_result())

            try:
                queue_item = _resolve_and_hold_queue_item(
                    data.get("queue_item_id"),
                    source_type,
                    source_obj,
                    request.organization,
                    request.user,
                    request=request,
                )
                if queue_item is not None:
                    _check_new_answers(
                        queue_item,
                        request.user,
                        takes_back=span_notes is None
                        and all(
                            _annotation_value_is_blank(score_data["value"])
                            for score_data in data["scores"]
                        ),
                    )
            except DefaultQueueArchived:
                return self._gm.bad_request(DEFAULT_QUEUE_ARCHIVED_MESSAGE)
            except QueueItemAccessError as exc:
                return self._gm.custom_error_response(exc.status_code, exc.message)
            if queue_item is None:
                return self._gm.bad_request(
                    "Cannot resolve a default annotation queue for this source. "
                    "Pass an explicit queue_item_id or score from a queue flow."
                )
            # Answered like a label that is not there, as in create().
            for other_id in _labels_of_other_projects(
                labels.values(), tracer_project_id, queue_item
            ):
                del labels[other_id]
            active_label_ids = [
                label.pk for label in labels.values() if not label.deleted
            ]
            conflict = _score_project_conflict(
                queue_item,
                tracer_project_id,
                source_lookup={f"{fk_field}_id": source_obj.pk},
                label_ids=active_label_ids,
                annotator_id=request.user.pk,
            )
            if conflict:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    conflict,
                    code=ApiErrorCode.SCORE_PROJECT_MISMATCH,
                )

            if active_label_ids and queue_item.queue.is_default:
                # As in create(): the answers these replace may have no item.
                attach_unlinked_scores(
                    queue_item, active_label_ids, project_id=tracer_project_id
                )

            written_label_ids: list[uuid.UUID] = []
            failed_reasons: dict[str, str] = {}
            cleared_any = False
            changed_any = False
            for score_data in data["scores"]:
                label_id = score_data["label_id"]
                value = score_data["value"]

                label = labels.get(label_id)
                if label is None:
                    errors.append(f"Label not found: {label_id}")
                    failed_reasons[str(label_id)] = "Annotation label not found"
                    continue
                if label.deleted:
                    continue

                own_score_lookup = {
                    f"{fk_field}_id": source_obj.pk,
                    "label_id": label.pk,
                    "annotator_id": request.user.pk,
                    "queue_item": queue_item,
                    "deleted": False,
                }
                # The blank check must run first: the label validator accepts
                # blanks, so a blank value reaching update_or_create would be
                # stored as an empty score. A blank value clears the caller's
                # own score in this queue context.
                if _annotation_value_is_blank(value):
                    now = timezone.now()
                    if Score.no_workspace_objects.filter(**own_score_lookup).update(
                        deleted=True, deleted_at=now, updated_at=now
                    ):
                        cleared_any = True
                    continue
                own_values = _own_values(
                    Score.no_workspace_objects.filter(**own_score_lookup)
                    .values_list("value", "value_history")
                    .first()
                )
                value_error = _changed_value_error(label, value, own_values)
                if value_error:
                    failed_reasons[str(label.pk)] = value_error
                    errors.append(f"{label.name}: {value_error}")
                    continue

                # Per-score notes: only saved if the label has allow_notes=True.
                per_score_notes = (
                    score_data.get("notes", "") if label.allow_notes else ""
                )

                # See comment in create() for why no_workspace_objects is used:
                # avoids FOR UPDATE + nullable LEFT JOIN issue; workspace is
                # assigned via post-save signal.
                score, _ = Score.no_workspace_objects.update_or_create(
                    **own_score_lookup,
                    defaults={
                        "source_type": source_type,
                        "value": value,
                        "score_source": score_data.get("score_source", "human"),
                        "notes": per_score_notes,
                        "organization": request.organization,
                        "workspace": getattr(request, "workspace", None)
                        or getattr(queue_item, "workspace", None),
                        # Denormalized trace locator (see create()).
                        **({"trace_id": source_trace_id} if source_trace_id else {}),
                        # Denormalized tracer project id (see create()).
                        **(
                            {"tracer_project_id": tracer_project_id}
                            if tracer_project_id
                            else {}
                        ),
                    },
                )
                created_scores.append(score)
                written_label_ids.append(label.pk)
                changed_any = changed_any or _is_changed_answer(own_values, value)

            if changed_any:
                _reopen_approved_item(queue_item)

            # span_notes is None when the field was omitted from the request.
            # For call annotations, labels save on the trace while item notes
            # still belong to the root observation span.
            #
            # We also mirror the note into ``QueueItemNote`` for this
            # queue_item. The drawer's editable ``existing_notes`` box is
            # strictly per-queue (reads QueueItemNote), so without this
            # mirror the voice/trace-call note wouldn't reload on reopen.
            # The SpanNote stays as legacy/cross-queue context.
            from model_hub.models.annotation_queues import QueueItemNote
            from model_hub.views.annotation_queues import _user_exclusively_in_org

            if (
                span_notes_target is not None
                and span_notes_pk is not None
                and _user_exclusively_in_org(request.user, request.organization)
            ):
                note_project_id = (
                    getattr(span_notes_target, "project_id", None) or tracer_project_id
                )
                existing_qs = SpanNotes.objects.filter(
                    Q(organization=request.organization) | Q(organization__isnull=True),
                    span_id=span_notes_pk,
                    created_by_user=request.user,
                )
                if note_project_id is not None:
                    existing_qs = existing_qs.filter(
                        Q(project_id=note_project_id) | Q(project_id__isnull=True)
                    )
                if span_notes:
                    span_note = existing_qs.first()
                    if span_note is not None:
                        span_note.notes = span_notes
                        span_note.created_by_annotator = request.user.email
                        update_fields = ["notes", "created_by_annotator"]
                        if span_note.organization_id is None:
                            span_note.organization = request.organization
                            update_fields.append("organization")
                        if span_note.project_id is None and note_project_id is not None:
                            span_note.project_id = note_project_id
                            update_fields.append("project")
                        span_note.save(update_fields=update_fields)
                    else:
                        SpanNotes.objects.create(
                            span_id=span_notes_pk,
                            created_by_user=request.user,
                            organization=request.organization,
                            project_id=note_project_id,
                            notes=span_notes,
                            created_by_annotator=request.user.email,
                        )
                else:
                    # User explicitly cleared the notes field — delete the SpanNote
                    existing_qs.delete()

            if span_notes is not None and queue_item is not None:
                if span_notes:
                    QueueItemNote.no_workspace_objects.update_or_create(
                        queue_item=queue_item,
                        annotator=request.user,
                        deleted=False,
                        defaults={
                            "notes": span_notes,
                            "organization": request.organization,
                            "workspace": getattr(request, "workspace", None)
                            or queue_item.workspace,
                        },
                    )
                else:
                    # User explicitly cleared — soft-delete the QueueItemNote.
                    QueueItemNote.no_workspace_objects.filter(
                        queue_item=queue_item,
                        annotator=request.user,
                        deleted=False,
                    ).update(deleted=True, deleted_at=timezone.now())

            # No label could be saved: leave no item behind that was made for
            # this request, unless a note was kept on it.
            if (
                not created_scores
                and queue_item.metadata == MADE_BY_ANSWER
                and queue_item.status == QueueItemStatus.PENDING.value
                and not Score.no_workspace_objects.filter(
                    queue_item=queue_item
                ).exists()
            ):
                _settle_queue_item(queue_item.pk)

            # Same rationale as in ``create()``: run side-effects after commit
            # so a failure can't poison the transaction that just wrote the
            # Score rows. Single hooks per side-effect (not N) since both
            # operate on the source object, not per-score.
            if written_label_ids:
                # Only the resolved copy's scores; see create().
                transaction.on_commit(
                    lambda: _safe_auto_create_queue_items_for_default_queues(
                        source_type,
                        source_obj,
                        written_label_ids,
                        request.organization,
                        score_project_id=tracer_project_id or None,
                    )
                )
                transaction.on_commit(
                    lambda: _safe_auto_complete_queue_items(
                        source_type, source_obj, request.user
                    )
                )
            if cleared_any:
                # As DELETE: a cleared answer settles after the notes. An item
                # already worked on keeps its status when nothing is taken back.
                _settle_queue_item(queue_item.pk)

        return self._gm.success_response(
            _bulk_scores_result(
                scores=ScoreSerializer(created_scores, many=True).data,
                errors=errors,
                failed_reasons=failed_reasons,
                success_labels=[str(label_id) for label_id in written_label_ids],
            )
        )

    def _can_mutate_score(self, request, score):
        is_owner_or_admin = request.user.get_organization_role(
            request.organization
        ) in (OrganizationRoles.OWNER, OrganizationRoles.ADMIN)
        return score.annotator_id == request.user.pk or is_owner_or_admin

    def _get_scoped_score(self, request, pk, *, lock=False):
        scores = self.get_queryset()
        if lock:
            # Only the score, not the label, annotator and item joined to it.
            scores = scores.select_for_update(of=("self",), no_key=True)
        try:
            score = scores.get(pk=pk)
        except Score.DoesNotExist:
            return None
        if not self._can_mutate_score(request, score):
            return "forbidden"
        return score

    def _update_score(self, request, *, partial=False, pk=None):
        if not partial and "value" not in request.validated_data:
            return self._gm.bad_request({"value": ["This field is required."]})

        with cooperative_pg_response_writer(), transaction.atomic():
            score = self._get_scoped_score(request, pk)
            if isinstance(score, Score):
                # The item before its answer, as in destroy(). Then the score is
                # read again: it can have been changed or deleted meanwhile.
                item_id = score.queue_item_id
                is_item_gone = item_id is not None and not hold_queue_item(item_id)
                score = self._get_scoped_score(request, pk, lock=True)
                # An answer goes with its item. Those of a default queue's item
                # stay without one, and can still be edited.
                if (
                    is_item_gone
                    and isinstance(score, Score)
                    and score.queue_item_id == item_id
                ):
                    score = None
            if score is None:
                return self._gm.not_found("Score not found.")
            if score == "forbidden":
                return self._gm.bad_request(
                    "You do not have permission to update this score."
                )
            try:
                _check_score_edit(score, request.user)
            except QueueItemAccessError as exc:
                return self._gm.custom_error_response(exc.status_code, exc.message)
            is_changed = False
            if "value" in request.validated_data:
                value = request.validated_data["value"]
                own_values = _own_values((score.value, score.value_history))
                value_error = _single_score_value_error(score.label, value, own_values)
                if value_error:
                    return self._gm.bad_request(value_error)
                is_changed = _is_changed_answer(own_values, value)

            update_fields = []
            for field_name in ("value", "notes", "score_source"):
                if field_name in request.validated_data:
                    setattr(score, field_name, request.validated_data[field_name])
                    update_fields.append(field_name)
            score.save(update_fields=[*update_fields, "updated_at"])
            if is_changed and score.queue_item is not None:
                _reopen_approved_item(score.queue_item)
        gate = ScoreRecordingGate.for_request(request)
        return Response(gate.serve_score(score, ScoreSerializer(score).data))

    @validated_request(
        request_serializer=UpdateScoreSerializer,
        responses={200: ScoreSerializer, **ERROR_RESPONSES},
        partial_request_validation=True,
    )
    def update(self, request, *args, **kwargs):
        return self._update_score(request, partial=False, pk=kwargs.get("pk"))

    @validated_request(
        request_serializer=UpdateScoreSerializer,
        responses={200: ScoreSerializer, **ERROR_RESPONSES},
        partial_request_validation=True,
    )
    def partial_update(self, request, *args, **kwargs):
        return self._update_score(request, partial=True, pk=kwargs.get("pk"))

    @validated_request(
        query_serializer=ScoreForSourceQuerySerializer,
        responses={200: ScoreForSourceResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["get"], url_path="for-source")
    def for_source(self, request):
        """
        Get all scores for a specific source.
        GET /model-hub/scores/for-source/?source_type=trace&source_id=<uuid>
        """
        query_params = request.validated_query_data
        source_type = query_params["source_type"]
        source_id = query_params["source_id"]

        # observation_span uses CharField PK (not UUID) — skip UUID validation for it
        if source_type != "observation_span":
            try:
                uuid.UUID(source_id)
            except (ValueError, AttributeError):
                return self._gm.bad_request("source_id must be a valid UUID.")

        fk_field = SCORE_SOURCE_FK_MAP.get(source_type)
        if not fk_field:
            return self._gm.bad_request(f"Invalid source_type: {source_type}")

        # project_id pins a trace / span to the copy the drawer shows, as on the
        # score write; a pin outside the caller's scope pins to nothing. Scores
        # written before tracer_project_id was populated were never attributed
        # to a copy, so every in-scope copy keeps them.
        pinned_project_ids = pinned_source_project_ids(
            source_type,
            query_params.get("project_id"),
            organization=request.organization,
            workspace=getattr(request, "workspace", None),
        )
        project_filter = Q()
        if pinned_project_ids is not None:
            project_filter = Q(tracer_project_id__in=pinned_project_ids)
            # Guarded: an empty IN beside an OR would leave only the IS NULL arm.
            if pinned_project_ids:
                project_filter |= Q(tracer_project_id__isnull=True)

        scores = list(
            Score.objects.filter(
                project_filter,
                # Pin source_type: span Scores carry a denormalized trace_id (for the
                # trace-detail rollup), so a trace_id= filter alone would also match them.
                source_type=source_type,
                **{f"{fk_field}_id": source_id},
                organization=request.organization,
                deleted=False,
            )
            .select_related("label", "annotator", "queue_item__queue")
            .order_by("label__name", "-created_at")
        )
        serialized_scores = cast(
            Sequence[Mapping[str, Any]],
            ScoreSerializer(scores, many=True).data,
        )
        score_targets = [ScoreRecordingGate.target_for_score(s) for s in scores]

        if source_type == "observation_span":
            # The trace-detail "Span Notes" panel should show every
            # whole-item note ever written on this span, broken out per
            # (queue, annotator). Pre-revamp this used to read raw
            # ``SpanNotes`` rows, but that table is keyed on
            # ``(span, user)`` — submitting from a second queue overwrites
            # the prior note. We now read ``QueueItemNote`` rows whose
            # queue item points at this span (one row per (queue, user))
            # AND any legacy ``SpanNote`` that has no QueueItemNote
            # counterpart from the same user.
            #
            # Notes on TRACE-level queue items are surfaced here too —
            # voice projects hold most call annotations at trace level
            # (one item per call) so a note written on the root span's
            # parent trace is semantically a "note on this span" for the
            # purposes of the trace-detail panel.
            from model_hub.models.annotation_queues import QueueItemNote
            from tracer.models.project import Project
            from tracer.services.clickhouse.v2 import get_reader

            # Resolve the parent trace, scoped to the requester's organization
            # so a direct call with another org's span id can't surface this
            # org's queue notes via the trace-level filter branch. If the
            # span doesn't belong to this org, ``span_belongs_to_org`` stays
            # False and we skip note enrichment entirely.
            #
            # CH read replaces the PG path
            #   ObservationSpan.objects.filter(id=, project__organization=)
            #     .values_list("trace_id", flat=True).first()
            # Org-tenant scope is verified by checking the span's project_id
            # against the requesting org via Project (the only side of the
            # FK that's still in PG). Read the lean ``scope_by_ids`` projection
            # (project_id + trace_id only): pulling the full span row here blows
            # the shared ClickHouse memory limit (code 241) on fat voice spans.
            read_project_ids = source_read_project_ids(
                pinned_project_ids,
                organization=request.organization,
                workspace=getattr(request, "workspace", None),
            )
            with get_reader() as reader:
                span_scope = reader.scope_by_ids(
                    [str(source_id)], project_ids=read_project_ids
                ).get(str(source_id))
            span_belongs_to_org = False
            trace_id = None
            if (
                span_scope is not None
                and span_scope.project_id is not None
                and Project.objects.filter(
                    id=span_scope.project_id, organization=request.organization
                ).exists()
            ):
                span_belongs_to_org = True
                trace_id = span_scope.trace_id or None

            queue_note_filter = Q(queue_item__observation_span_id=source_id)
            if trace_id:
                queue_note_filter |= Q(queue_item__trace_id=trace_id)

            queue_notes = (
                (
                    QueueItemNote.no_workspace_objects.filter(
                        queue_note_filter,
                        organization=request.organization,
                        queue_item__organization=request.organization,
                        queue_item__deleted=False,
                        deleted=False,
                    )
                    .select_related(
                        "annotator",
                        "queue_item",
                        "queue_item__queue",
                    )
                    .order_by("-updated_at", "-created_at")
                )
                if span_belongs_to_org
                else []
            )

            payloads = []
            note_targets: list[ScoreTarget] = []
            seen_user_queue = set()
            users_with_queue_notes = set()
            for note in queue_notes:
                queue_name = (
                    note.queue_item.queue.name
                    if note.queue_item and note.queue_item.queue
                    else None
                )
                annotator_label = (
                    note.annotator.name or note.annotator.email
                    if note.annotator_id
                    else None
                )
                if note.annotator_id:
                    users_with_queue_notes.add(note.annotator_id)
                # A pinned read lists its own copy's notes and those on items
                # never attributed to a project. Another copy's note still counts
                # above: its legacy SpanNotes mirror (keyed on span + user, no
                # project) must not bring it back below.
                item_project_id = note.queue_item.project_id
                if (
                    pinned_project_ids is not None
                    and item_project_id is not None
                    and str(item_project_id) not in pinned_project_ids
                ):
                    continue
                key = (note.annotator_id, note.queue_item_id)
                if key in seen_user_queue:
                    continue
                seen_user_queue.add(key)
                note_targets.append(
                    ScoreRecordingGate.target_for_queue_item(note.queue_item)
                )
                payloads.append(
                    {
                        "id": str(note.id),
                        "notes": note.notes,
                        "annotator": annotator_label,
                        "queue_name": queue_name,
                        "created_at": note.created_at.isoformat(),
                    }
                )

            # Legacy SpanNotes (annotator never wrote a queue-scoped note
            # for this span) — keep only rows whose tenant ownership can be
            # proven for this organization (and workspace) as backward-compat
            # context until the SpanNotes schema migration/backfill runs.
            from model_hub.views.annotation_queues import _proven_org_span_notes

            legacy_notes = (
                (
                    _proven_org_span_notes(
                        source_id,
                        request.organization,
                        workspace=getattr(request, "workspace", None),
                        pinned_project_ids=pinned_project_ids,
                    )
                    .exclude(created_by_user_id__in=users_with_queue_notes)
                    .select_related("created_by_user")
                    .order_by("-created_at")
                )
                if span_belongs_to_org
                else []
            )
            for note in legacy_notes:
                payloads.append(
                    {
                        "id": str(note.id),
                        "notes": note.notes,
                        "annotator": note.created_by_annotator
                        or (
                            note.created_by_user.name
                            if note.created_by_user_id
                            else None
                        ),
                        "queue_name": None,
                        "created_at": note.created_at.isoformat(),
                    }
                )

            resolved_scope = span_scope if span_belongs_to_org else None
            legacy_target = ScoreRecordingGate.target_for_span(
                str(source_id),
                project_id=resolved_scope.project_id if resolved_scope else None,
                trace_id=trace_id,
            )
            if len(note_targets) < len(payloads):
                note_targets.extend(
                    [legacy_target] * (len(payloads) - len(note_targets))
                )

            gate = ScoreRecordingGate.for_request(
                request,
                project_ids=pinned_project_ids,
                span_scopes={str(source_id): resolved_scope},
            )
            gate.prime_targets([*score_targets, *note_targets])
            response = self._gm.success_response(
                gate.serve_serialized_scores(score_targets, serialized_scores)
            )
            for payload, target in zip(payloads, note_targets, strict=True):
                payload["notes"] = gate.serve_text(target, payload["notes"])
            response.data["span_notes"] = payloads
            return response

        gate = ScoreRecordingGate.for_request(request, project_ids=pinned_project_ids)
        gate.prime_targets(score_targets)
        return self._gm.success_response(
            gate.serve_serialized_scores(score_targets, serialized_scores)
        )

    @swagger_auto_schema(
        responses={200: ScoreDeleteResponseSerializer, **ERROR_RESPONSES}
    )
    def destroy(self, request, *args, **kwargs):
        """Soft-delete a score.

        Only the annotator who created the score or an org Owner/Admin may
        delete it.
        """
        try:
            score = Score.objects.get(
                pk=kwargs["pk"],
                organization=request.organization,
                deleted=False,
            )
        except Score.DoesNotExist:
            return self._gm.not_found("Score not found.")

        # Ownership check: annotator themselves or org admin/owner
        is_owner_or_admin = request.user.get_organization_role(
            request.organization
        ) in (OrganizationRoles.OWNER, OrganizationRoles.ADMIN)
        if score.annotator_id != request.user.pk and not is_owner_or_admin:
            return self._gm.forbidden_response(
                "You do not have permission to delete this score."
            )

        score.deleted = True
        score.deleted_at = timezone.now()
        with cooperative_pg_response_writer(), transaction.atomic():
            # The item before its answer, as every save on the item locks them.
            if score.queue_item_id is not None:
                hold_queue_item(score.queue_item_id)
            score.save(update_fields=["deleted", "deleted_at", "updated_at"])
            if score.queue_item_id is not None:
                _settle_queue_item(score.queue_item_id)
        return self._gm.success_response({"deleted": True})
