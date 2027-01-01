"""Public annotation queue routes for API-key clients.

Under ``/tracer/public/v1/projects/<project_id>/annotation-queues/``: list the
project's queues, list a queue's items, add traces, spans and sessions of the
project to a queue, and complete an item. Reads need an ``observe:read`` or
full key; the two POSTs need a full key whose person may write in the
workspace. Adding and completing run the in-app code, so queue roles, source
checks, duplicates, required counts and review rules are the app's own. A
project, queue or item outside the caller's scope answers one 404. Their
ClickHouse reads carry the public read deadline, and a failed read answers 503
with nothing added, never "not found".
"""

from __future__ import annotations

from typing import Any, cast

import structlog
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.serializers.public_annotation_queues import (
    PublicAnnotationQueueListQuerySerializer,
    PublicAnnotationQueueListResponseSerializer,
    PublicQueueItemCompleteRequestSerializer,
    PublicQueueItemCompleteResponseSerializer,
    PublicQueueItemListQuerySerializer,
    PublicQueueItemListResponseSerializer,
    PublicQueueItemsAddRequestSerializer,
    PublicQueueItemsAddResponseSerializer,
)
from tracer.services.clickhouse.application_read_policy import application_read_context
from tracer.services.public_query.annotation_queues import (
    OBJECT_TYPES,
    list_items,
    list_queues,
    project_items,
    project_queue,
)
from tracer.services.public_query.service import _timeout_ms
from tracer.views.public_query import (
    _LIST_ERRORS,
    PublicApiWriteScope,
    PublicQueryThrottle,
    _project_before_validation,
    _PublicQueryView,
)

logger = structlog.get_logger(__name__)

WRITE_ORG_RATE_SETTING = "TRACER_PUBLIC_QUEUE_WRITE_ORG_THROTTLE_RATE"
WRITE_KEY_RATE_SETTING = "TRACER_PUBLIC_QUEUE_WRITE_KEY_THROTTLE_RATE"

_PUBLIC_TYPE_OF_SOURCE = {source: name for name, (source, _) in OBJECT_TYPES.items()}
_UNAVAILABLE_MESSAGE = "Annotation queues are temporarily unavailable."

_WRITE_ERRORS = {
    **_LIST_ERRORS,
    403: ApiErrorResponseSerializer,
}


class PublicQueueWriteThrottle(PublicQueryThrottle):
    """Queue writes spend their own budget, apart from reads."""

    scope_name = "tracer_public_queue_write"
    org_rate = (WRITE_ORG_RATE_SETTING, "120/min")
    key_rate = (WRITE_KEY_RATE_SETTING, "60/min")


class _QueueView(_PublicQueryView):
    resource = "annotation_queues"

    def _queue_or_404(self, request, queue_id):
        queue = project_queue(request.public_project, queue_id)
        return queue, (None if queue else self._not_found("Queue"))

    def _unavailable(self, event, exc):
        logger.warning(event, error_class=type(exc).__name__)
        return self._gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            _UNAVAILABLE_MESSAGE,
            code="service_unavailable",
        )


class PublicAnnotationQueueListView(_QueueView):
    @_project_before_validation
    @validated_request(
        query_serializer=PublicAnnotationQueueListQuerySerializer,
        responses={200: PublicAnnotationQueueListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_annotation_queues_list",
        operation_summary="List the annotation queues of a project",
        operation_description=(
            "The project's queues, oldest first, with their item counts by "
            "status. Page with `limit` and the returned `next_cursor`."
        ),
    )
    def get(self, request, project_id):
        data = request.validated_query_data
        try:
            page = list_queues(
                request,
                request.public_project,
                limit=data["limit"],
                cursor=data.get("cursor"),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        return Response(
            {
                "data": page.data,
                "next_cursor": page.next_cursor,
                "has_more": page.has_more,
            }
        )


class PublicQueueItemsView(_QueueView):
    """``GET`` lists a queue's items; ``POST`` adds objects of the project."""

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated(), PublicApiWriteScope()]
        return super().get_permissions()

    def get_throttles(self):
        if self.request.method == "POST":
            return [PublicQueueWriteThrottle()]
        return super().get_throttles()

    @_project_before_validation
    @validated_request(
        query_serializer=PublicQueueItemListQuerySerializer,
        responses={200: PublicQueueItemListResponseSerializer, **_LIST_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_annotation_queue_items_list",
        operation_summary="List the items of an annotation queue",
        operation_description=(
            "The queue's trace, span and session items, oldest first; filter "
            "by `status`. Page with `limit` and the returned `next_cursor`."
        ),
    )
    def get(self, request, project_id, queue_id):
        queue, missing = self._queue_or_404(request, queue_id)
        if missing is not None:
            return missing
        data = request.validated_query_data
        try:
            page = list_items(
                request,
                request.public_project,
                queue,
                status=data.get("status"),
                limit=data["limit"],
                cursor=data.get("cursor"),
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        return Response(
            {
                "data": page.data,
                "next_cursor": page.next_cursor,
                "has_more": page.has_more,
            }
        )

    @_project_before_validation
    @validated_request(
        request_serializer=PublicQueueItemsAddRequestSerializer,
        responses={
            200: PublicQueueItemsAddResponseSerializer,
            400: ApiErrorResponseSerializer,
            **_WRITE_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_annotation_queue_items_add",
        operation_summary="Add traces, spans or sessions to an annotation queue",
        operation_description=(
            "Queues up to 500 objects of the project, or fewer when the "
            "deployment sets a lower add limit. An object that is not in the "
            "project is listed in `not_found` and never added; one that is "
            "already queued counts in `unchanged`; one that cannot be queued "
            "yet (a trace still in progress) is listed in `unavailable` with "
            "the reason. The caller must manage the queue, as in the app."
        ),
    )
    def post(self, request, project_id, queue_id):
        # Imported here: the in-app views module is large and loads models
        # the query routes do not need.
        from model_hub.views import annotation_queues as app_queues

        project = request.public_project
        queue, missing = self._queue_or_404(request, queue_id)
        if missing is not None:
            return missing
        if queue.mode == "pairwise":
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                "This queue does not take single items.",
                code="invalid_queue_mode",
            )
        viewset = app_queues.QueueItemViewSet()
        # The app's own manager check, before any source is read.
        denied = viewset._require_queue_manager(queue, request)
        if denied is not None:
            return denied
        refs = request.validated_data["items"]
        items_data = [
            {
                "source_type": OBJECT_TYPES[ref["object_type"]][0],
                "source_id": ref["object_id"],
            }
            for ref in refs
        ]
        try:
            with application_read_context(execution_cap_ms=_timeout_ms()):
                # Raise mode: a failed ClickHouse read must not read as absent.
                resolved = cast(Any, app_queues).resolve_source_objects_bulk(
                    items_data,
                    project_id=str(project.pk),
                    organization=request.organization,
                    workspace=getattr(request, "workspace", None),
                    raise_on_error=True,
                )
                response = cast(Any, viewset)._add_items_enumerated(
                    request,
                    queue,
                    items_data,
                    project_id=str(project.pk),
                    resolved=resolved,
                )
        except Exception as exc:  # noqa: BLE001 - mapped to a fixed 503
            return self._unavailable("public_queue_add_failed", exc)
        # The app answers 400 with the same result when nothing was added.
        result = (
            response.data.get("result")
            if response.status_code in (status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST)
            else None
        )
        if not isinstance(result, dict) or "added" not in result:
            return response
        not_found: list[dict[str, str]] = []
        unavailable: list[dict[str, str]] = []
        for error in result["errors"]:
            kind = _PUBLIC_TYPE_OF_SOURCE.get(error.get("source_type"))
            if kind is None:
                continue
            ref = {"object_type": kind, "object_id": error["source_id"]}
            if error.get("code") == "not_found":
                not_found.append(ref)
            elif error.get("code") == "unavailable":
                unavailable.append({**ref, "reason": error["error"]})
        return Response(
            {
                "added": result["added"],
                "unchanged": result["duplicates"],
                "not_found": not_found,
                "unavailable": unavailable,
            }
        )


def _reserved_by_another_user(item, user):
    """Whether someone else holds the item now; no expiry time never lapses."""
    if not item.reserved_by_id or item.reserved_by_id == user.pk:
        return False
    expires_at = item.reservation_expires_at
    return expires_at is None or expires_at > timezone.now()


def _item_assignment_denial_reason(queue, item, user):
    """Why the item's current assignment refuses this user, or None."""
    from model_hub.views import annotation_queues as aq_views

    reason = aq_views._manual_assignment_denial_reason(queue, item, user)
    if reason:
        return reason
    # The shared check accepts any prior score in a manual queue. An item that
    # now belongs to someone else also needs a manager, or rework that a
    # reviewer addressed to this user.
    if (
        aq_views._queue_item_has_assignments(item)
        and not aq_views._queue_item_is_assigned_to_user(item, user)
        and not aq_views._is_queue_manager(queue, user)
        and not aq_views._open_blocking_rework_threads(item)
        .filter(target_annotator=user)
        .exists()
    ):
        return "This item is assigned to another annotator."
    return None


def _complete_locked_item(item_viewset, request, item_id):
    """Lock the item, check the caller's current access and save its new state.

    Call it inside a transaction. Every check runs after the lock, so a
    reservation taken meanwhile is seen and never cleared.
    """
    from model_hub.models.annotation_queues import (
        QueueItem,
        is_current_queue_scope_member,
    )
    from model_hub.models.choices import (
        AnnotationQueueStatusChoices,
        AnnotatorRole,
        QueueItemStatus,
    )
    from model_hub.views import annotation_queues as aq_views

    gm = item_viewset._gm
    user = request.user
    item = QueueItem.no_workspace_objects.select_for_update().filter(pk=item_id).first()
    if item is None or item.queue.deleted:
        return gm.custom_error_response(
            status.HTTP_404_NOT_FOUND, "Item not found.", code="not_found"
        )
    queue = item.queue

    # A prior score is not authorization: the caller must hold an annotating
    # role now and still belong to the queue's own workspace, which can differ
    # from the workspace of the key.
    has_role = aq_views._has_queue_role(
        queue.pk,
        user,
        AnnotatorRole.ANNOTATOR.value,
        AnnotatorRole.MANAGER.value,
    )
    if not (has_role and is_current_queue_scope_member(queue, user)):
        return gm.forbidden_response(
            "Only queue annotators or managers can complete items."
        )

    # A completed queue still takes an edit to an item that is completed.
    is_completed_item_edit = (
        queue.status == AnnotationQueueStatusChoices.COMPLETED.value
        and item.status == QueueItemStatus.COMPLETED.value
    )
    if (
        queue.status != AnnotationQueueStatusChoices.ACTIVE.value
        and not is_completed_item_edit
    ):
        return gm.bad_request("Items can only be completed when the queue is active.")

    if aq_views._targeted_rework_denies_user(item, user, allow_reviewer_override=True):
        return gm.forbidden_response(
            "This item was sent back to a different annotator."
        )
    assignment_denial_reason = _item_assignment_denial_reason(queue, item, user)
    if assignment_denial_reason:
        return gm.forbidden_response(assignment_denial_reason)

    item_scores = aq_views._scores_for_queue_item(item)
    if not item_scores.filter(annotator=user).exists():
        return gm.bad_request("You must submit annotations before completing.")
    if _reserved_by_another_user(item, user):
        return gm.custom_error_response(
            status.HTTP_409_CONFLICT,
            "Item is reserved by another annotator.",
            code="item_reserved",
        )

    annotation_count = item_scores.values("annotator").distinct().count()
    has_required_label_coverage = aq_views._item_has_required_label_coverage(item)
    if annotation_count >= queue.annotations_required and has_required_label_coverage:
        if queue.requires_review:
            if aq_views._has_open_rework_for_user(item, user):
                aq_views._mark_review_threads_addressed(
                    item,
                    user,
                    request.organization,
                    getattr(request, "workspace", None),
                )
            item.status = QueueItemStatus.IN_PROGRESS.value
            item.review_status = "pending_review"
        else:
            item.status = QueueItemStatus.COMPLETED.value
    else:
        item.status = QueueItemStatus.IN_PROGRESS.value
    item_viewset._clear_reservation(item)
    item.save(
        update_fields=[
            "status",
            "review_status",
            "reserved_by",
            "reserved_at",
            "reservation_expires_at",
            "updated_at",
        ]
    )
    return None


def _fallback_complete_item_state(item_viewset, request, item):
    """Complete the item as the app does; the refusal response, or None."""
    with transaction.atomic():
        denied = _complete_locked_item(item_viewset, request, item.pk)
    if denied is None:
        # After the commit, so two last items completed at once both count.
        item_viewset._maybe_auto_complete_queue(item.queue_id)
    return denied


class PublicQueueItemCompleteView(_QueueView):
    """``POST .../items/<item_id>/complete/``, in-app complete, as the key's person."""

    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    throttle_classes = [PublicQueueWriteThrottle]

    @_project_before_validation
    @validated_request(
        request_serializer=PublicQueueItemCompleteRequestSerializer,
        reject_unknown_fields=True,
        responses={
            200: PublicQueueItemCompleteResponseSerializer,
            400: ApiErrorResponseSerializer,
            **_WRITE_ERRORS,
        },
        operation_id="tracer_public_v1_annotation_queue_item_complete",
        operation_summary="Complete an annotation queue item",
        operation_description=(
            "Completes the item the way the app does, as the key's person: "
            "they must be an annotator or manager of the queue and have "
            "submitted their annotations, and the queue's required count, "
            "labels and review rules apply. The item may stay `in_progress` "
            "when more work or a review is still due."
        ),
    )
    def post(self, request, project_id, queue_id, item_id):
        from model_hub.views.annotation_queues import QueueItemViewSet

        queue, missing = self._queue_or_404(request, queue_id)
        if missing is not None:
            return missing
        # Only the project's trace, span and session items, like the list.
        item = project_items(request.public_project, queue).filter(pk=item_id).first()
        if item is None:
            return self._not_found("Item")
        try:
            with application_read_context(execution_cap_ms=_timeout_ms()):
                # The app's checks and saved state, without the next item
                # the app's screen moves on to.
                item_viewset = cast(Any, QueueItemViewSet())
                complete_item_state = getattr(
                    item_viewset, "_complete_item_state", None
                )
                if complete_item_state is not None:
                    denied = complete_item_state(request, item)
                else:
                    denied = _fallback_complete_item_state(item_viewset, request, item)
        except Exception as exc:  # noqa: BLE001 - mapped to a fixed 503
            return self._unavailable("public_queue_complete_failed", exc)
        if denied is not None:
            return denied
        item.refresh_from_db()
        return Response(
            {
                "id": str(item.id),
                "status": item.status,
                "review_status": item.review_status,
            }
        )
