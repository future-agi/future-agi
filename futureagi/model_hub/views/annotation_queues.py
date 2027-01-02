import json
import re
import threading
import unicodedata
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from types import SimpleNamespace
from typing import Any

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.paginator import EmptyPage, InvalidPage
from django.db import (
    DatabaseError,
    IntegrityError,
    connection,
    connections,
    transaction,
)
from django.db.models import (
    Count,
    Exists,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce, Lower, TruncDate
from django.db.utils import OperationalError
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.models.user import User
from accounts.permissions import RefusesMcpKey
from model_hub.models.annotation_queues import (
    FULL_ACCESS_QUEUE_ROLES,
    PROJECT_SCOPED_QUEUE_FKS,
    SOURCE_TYPE_FK_MAP,
    VALID_STATUS_TRANSITIONS,
    AnnotationExportJob,
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    AutomationRule,
    PairwiseAnnotation,
    QueueItem,
    QueueItemAssignment,
    QueueItemNote,
    QueueItemReviewComment,
    QueueItemReviewThread,
    active_queue_annotators,
    annotation_queue_effective_roles,
    annotation_queue_role_q,
    annotation_queue_scope_users,
    is_current_queue_scope_member,
    user_has_annotation_queue_admin_access,
)
from model_hub.models.choices import (
    AnnotationExportFormat,
    AnnotationExportJobStatus,
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    AnnotatorRole,
    CellStatus,
    DataTypeChoices,
    QueueItemSourceType,
    QueueItemStatus,
    ScoreSource,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import SCORE_SOURCE_FK_MAP, Score
from model_hub.serializers.annotation_queues import (
    AddItemsSerializer,
    AddPairsSerializer,
    AnnotateDetailSerializer,
    AnnotationQueueListQuerySerializer,
    AnnotationQueueSerializer,
    AssignItemsSerializer,
    AutomationRuleEvaluateAcceptedResponseSerializer,
    AutomationRuleEvaluateResponseSerializer,
    AutomationRuleSerializer,
    BulkRemoveItemsSerializer,
    BulkReviewItemsRequestSerializer,
    DiscussionCommentRequestSerializer,
    DiscussionReactionRequestSerializer,
    DiscussionThreadStatusRequestSerializer,
    ImportAnnotationsSerializer,
    PairwiseResultsQuerySerializer,
    QueueAddItemsResponseSerializer,
    QueueAddLabelResponseSerializer,
    QueueAddPairsResponseSerializer,
    QueueAgreementResponseSerializer,
    QueueAnalyticsResponseSerializer,
    QueueAnnotateDetailResponseSerializer,
    QueueArchiveResponseSerializer,
    QueueAssignItemsResponseSerializer,
    QueueBulkRemoveItemsResponseSerializer,
    QueueBulkReviewItemsResponseSerializer,
    QueueDefaultRequestSerializer,
    QueueDefaultResponseSerializer,
    QueueDiscussionResponseSerializer,
    QueueExportAnnotationsResponseSerializer,
    QueueExportDownloadQuerySerializer,
    QueueExportFieldsResponseSerializer,
    QueueExportJobResponseSerializer,
    QueueExportQuerySerializer,
    QueueExportScheduledResponseSerializer,
    QueueExportToDatasetRequestSerializer,
    QueueExportToDatasetResponseSerializer,
    QueueForSourceQuerySerializer,
    QueueForSourceResponseSerializer,
    QueueHardDeleteRequestSerializer,
    QueueHardDeleteResponseSerializer,
    QueueImportAnnotationsResponseSerializer,
    QueueItemAnnotateDetailQuerySerializer,
    QueueItemAnnotationsResponseSerializer,
    QueueItemListQuerySerializer,
    QueueItemNavigationRequestSerializer,
    QueueItemNextQuerySerializer,
    QueueItemReviewCommentSerializer,
    QueueItemReviewThreadSerializer,
    QueueItemSerializer,
    QueueLabelRequestSerializer,
    QueueNavigationResponseSerializer,
    QueueNextItemResponseSerializer,
    QueuePairwiseResultsResponseSerializer,
    QueueProgressResponseSerializer,
    QueueReleaseReservationResponseSerializer,
    QueueRemoveLabelResponseSerializer,
    QueueRemoveMemberRequestSerializer,
    QueueRemoveMemberResponseSerializer,
    QueueReviewItemResponseSerializer,
    QueueStatusRequestSerializer,
    QueueStatusResponseSerializer,
    QueueSubmitAnnotationsResponseSerializer,
    QueueSubmitPairwiseResponseSerializer,
    ReviewItemRequestSerializer,
    SubmitAnnotationsSerializer,
    SubmitPairwiseSerializer,
)
from model_hub.serializers.scores import ScoreSerializer
from model_hub.services.annotation_review_reopen import (
    is_changed_answer,
    reopen_approved_item,
)
from model_hub.services.bulk_selection import (
    resolve_filtered_call_execution_ids,
    resolve_filtered_session_ids,
    resolve_filtered_span_ids,
    resolve_filtered_trace_ids,
)
from model_hub.services.dataset_updated_time import mark_dataset_updated
from model_hub.services.score_projects import score_project_write
from model_hub.utils.annotation_queue_experiment_results import (
    resolve_source_content,
)
from model_hub.utils.annotation_queue_helpers import (
    DEFAULT_QUEUE_ARCHIVED_MESSAGE,
    PAIRWISE_CHOICE_LABEL,
    PAIRWISE_NO_LABELS_ERROR,
    PAIRWISE_SIDES,
    PAIRWISE_SINGLE_ITEM_ERROR,
    PAIRWISE_SOURCE_TYPE,
    PAIRWISE_VOTE_ONLY_ERROR,
    CollectorSourceCache,
    PairwiseVoteScore,
    QueueExportSourceUnavailable,
    SourceProjectScopeTooLarge,
    SourceRecordingGate,
    SourceRecordingsUnavailable,
    _ensure_default_queue_annotator,
    _ensure_default_queue_member_can_manage,
    _queue_item_source_project_ids,
    assign_items_to_all_annotators,
    attach_unlinked_scores,
    auto_assign_items,
    automation_rule_entitlement_check,
    calculate_agreement,
    canonical_score_value,
    create_default_queue_atomic,
    dataset_cells_by_row,
    eval_metrics_from_call_execution,
    eval_output_value,
    evaluate_rule,
    filter_available_source_ids_for_annotation,
    get_fk_field_name,
    hold_queue_item,
    is_pairwise_queue,
    is_source_available_for_annotation,
    keep_added_items,
    pinned_source_project_ids,
    preview_payload_for_source,
    resolve_source_object,
    resolve_source_objects_bulk,
    source_belongs_to_item_organization,
    source_read_project_ids,
)
from model_hub.utils.score_recording_gate import ScoreRecordingGate
from model_hub.utils.utils import send_message_to_channel
from simulate.models.test_execution import CallTranscript
from simulate.selectors.call_transcripts import with_speakers
from simulate.utils.stored_transcript_roles import get_displayable_transcript_roles
from tfc.routers import primary_required
from tfc.services.csv_export import sanitize_csv_cell, wants_exact_csv_values
from tfc.utils import email_unsubscribe
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    ApiTooLargeErrorSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    for_request_organization,
    reads_every_workspace_of,
    reads_no_workspace_rows,
    withholds_workspace_rows,
    workspace_q,
)
from tfc.utils.email import email_helper
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes
from tracer.models.trace import Trace
from tracer.services.clickhouse.application_read_policy import application_read_context
from tracer.services.clickhouse.list_cursor import (
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
    list_cursor_boundary_fingerprint,
)
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = {
    400: ApiTextErrorResponseSerializer,
    403: ApiTextErrorResponseSerializer,
    404: ApiTextErrorResponseSerializer,
    409: ApiTextErrorResponseSerializer,
    500: ApiTextErrorResponseSerializer,
}

# Queue-item fields owned by the review, completion and reservation actions.
# Generic item updates reject them so those actions stay the only writers.
QUEUE_ITEM_WORKFLOW_FIELDS = frozenset(
    {
        "review_status",
        "reviewed_by",
        "reviewed_at",
        "review_notes",
        "reserved_by",
        "reservation_expires_at",
    }
)

# Queue-item fields that hold a user. Generic item create/update accept a user
# here only when they are an active member of the queue's organization (and of
# its workspace when the queue has one).
QUEUE_ITEM_USER_FIELDS = ("assigned_to", "reserved_by", "reviewed_by")
# One message for every refused id (malformed, unknown, inactive or a member
# of another organization), so the response does not say which case applied.
QUEUE_ITEM_USER_NOT_MEMBER = (
    "One or more users are not active members of this queue's workspace."
)

# Shared per-request batch cap for filter-mode bulk add. Larger exact selections
# continue through an opaque signed cursor instead of being rejected.
MAX_SELECTION_CAP = settings.BULK_SELECTION_MAX_CAP

# Finish the request-owned backend transaction before the separately configured
# browser transport wall, leaving response/network headroom.
ADD_ITEMS_FILTER_MODE_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
ADD_ITEMS_DEADLINE_CHECK_INTERVAL = settings.ANNOTATION_QUEUE_DEADLINE_CHECK_INTERVAL
_ADD_ITEMS_FILTER_DEADLINE_ATTR = "_annotation_queue_add_items_filter_deadline"


def _with_add_items_filter_deadline(view_func):
    """Inject the filter request wall before ``validated_request`` runs.

    ``wraps`` deliberately preserves DRF ``@action`` and drf-yasg metadata on
    the outermost callable. Enumerated payloads never receive or enforce this
    deadline, so their existing request path is unchanged.
    """

    @wraps(view_func)
    def wrapper(self, request, *args, **kwargs):
        raw_data = request.data
        if isinstance(raw_data, Mapping) and "selection" in raw_data:
            setattr(
                request,
                _ADD_ITEMS_FILTER_DEADLINE_ATTR,
                ReadDeadline.start(ADD_ITEMS_FILTER_MODE_WALL_MS),
            )
        return view_func(self, request, *args, **kwargs)

    return wrapper


def _add_items_deadline_checkpoint(
    deadline: ReadDeadline | None,
    *,
    index: int | None = None,
) -> None:
    if deadline is not None and (
        index is None or index % ADD_ITEMS_DEADLINE_CHECK_INTERVAL == 0
    ):
        deadline.remaining_ms(floor_ms=1)


@contextmanager
def _bounded_add_items_postgres(deadline: ReadDeadline):
    """Give every filter-mode PostgreSQL statement the shrinking request wall."""

    if connection.vendor != "postgresql":
        yield
        deadline.remaining_ms(floor_ms=1)
        return

    def execute_with_remaining_timeout(execute, sql, params, many, context):
        remaining_ms = deadline.remaining_ms(floor_ms=1)
        try:
            # Use the underlying DB cursor so this SET LOCAL does not recurse
            # through the execute wrapper. The caller owns one outer atomic
            # block, so every subsequent statement inherits only its current
            # remaining request budget and any timeout rolls back all writes.
            context["cursor"].cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(remaining_ms),),
            )
            result = execute(sql, params, many, context)
        except OperationalError as exc:
            raise ReadDeadlineExceeded(
                "Annotation queue add-items PostgreSQL deadline exceeded"
            ) from exc
        deadline.remaining_ms(floor_ms=1)
        return result

    with connection.execute_wrapper(execute_with_remaining_timeout):
        yield
        deadline.remaining_ms(floor_ms=1)


# Enumerated add-items is synchronous: the whole payload is resolved (one CH
# IN-list per kind) and inserted in one request. The FE chunks at 500, so cap the
# raw payload at 2x that — an SDK/API caller can otherwise POST a pathological
# list that becomes one giant CH IN(...) plus a long sequential INSERT run under
# the gateway timeout. Filter-mode has its own MAX_SELECTION_CAP.
ADD_ITEMS_SYNC_MAX = settings.ANNOTATION_QUEUE_ADD_ITEMS_SYNC_MAX

# Synchronous export materializes and resolves full content for every item in one
# HTTP request. Past this size it can't reliably finish under the gateway timeout,
# and the ClickHouse content reads over very wide (voice) rows risk OOM-ing the
# shared cluster, so cap it and let the caller narrow the set (a background export
# lifts the ceiling). Conservative default; override via settings to tune in prod.
EXPORT_SYNC_MAX_ITEMS = settings.ANNOTATION_QUEUE_EXPORT_SYNC_MAX_ITEMS


def _queue_item_export_prefetches():
    # Tracer sources (trace / observation_span) render CH-native via
    # CollectorSourceCache, so there is no PG trace-span prefetch here — a
    # ``trace__observation_spans`` Prefetch would query the dropped tracer tables.
    # call_execution is a simulate model (not tracer), so its transcript prefetch
    # stays.
    return (
        Prefetch(
            "call_execution__transcripts",
            queryset=with_speakers(
                CallTranscript.objects.filter(
                    speaker_role__in=get_displayable_transcript_roles(),
                    deleted=False,
                )
            ).order_by("start_time_ms"),
            to_attr="_displayable_transcripts",
        ),
    )


SOURCE_TYPE_EXPORT_LABELS = {
    QueueItemSourceType.DATASET_ROW.value: "dataset row",
    QueueItemSourceType.TRACE.value: "trace",
    QueueItemSourceType.OBSERVATION_SPAN.value: "span",
    QueueItemSourceType.PROTOTYPE_RUN.value: "prototype run",
    QueueItemSourceType.CALL_EXECUTION.value: "voice call",
    QueueItemSourceType.TRACE_SESSION.value: "session",
}

ANNOTATION_SLOT_FIELDS = (
    ("value", "score", None),
    ("annotator_name", "annotator name", DataTypeChoices.TEXT.value),
    ("annotator_email", "annotator email", DataTypeChoices.TEXT.value),
    ("annotator_id", "annotator ID", DataTypeChoices.TEXT.value),
    ("notes", "notes", DataTypeChoices.TEXT.value),
    ("score_source", "score source", DataTypeChoices.TEXT.value),
    ("created_at", "annotated at", DataTypeChoices.DATETIME.value),
    ("updated_at", "updated at", DataTypeChoices.DATETIME.value),
    ("annotation", "annotation record", DataTypeChoices.JSON.value),
)

OPEN_REVIEW_THREAD_STATUSES = (
    QueueItemReviewThread.STATUS_OPEN,
    QueueItemReviewThread.STATUS_REOPENED,
)
VISIBLE_REVIEW_COMMENT_ACTIONS = (
    QueueItemReviewComment.ACTION_COMMENT,
    QueueItemReviewComment.ACTION_APPROVE,
    QueueItemReviewComment.ACTION_REQUEST_CHANGES,
)
MAX_MENTIONED_USERS_PER_COMMENT = 50
USER_MENTION_RE = re.compile(
    r"user:([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
EMAIL_ADDRESS_RE = re.compile(
    r"^[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}$",
    re.IGNORECASE,
)
EMAIL_MENTION_RE = re.compile(
    r"(?<![\w.+-])@"
    r"([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})"
    r"(?=$|[\s,;:!?\)\]}]|\.(?=$|\s))",
    re.IGNORECASE,
)
MAX_DISCUSSION_REACTION_LENGTH = 16
DEFAULT_QUEUE_FULL_ACCESS_ROLES = list(FULL_ACCESS_QUEUE_ROLES)


def _is_supported_discussion_reaction(value):
    emoji = str(value or "").strip()
    if not emoji or len(emoji) > MAX_DISCUSSION_REACTION_LENGTH:
        return False

    has_symbol = False
    for char in emoji:
        category = unicodedata.category(char)
        if char.isspace() or char.isalpha() or char.isdigit():
            return False
        if char.isascii() and char not in ("\u200d", "\ufe0f", "\u20e3"):
            return False
        if category[0] in ("S", "M") or char in ("\u200d", "\ufe0f", "\u20e3"):
            has_symbol = True
            continue
        return False
    return has_symbol


def _queue_item_user_scope(queryset, user, *, include_unassigned):
    """Apply legacy and multi-assignment ownership rules for queue items."""
    user_id = getattr(user, "id", user)
    assigned_to_user = Q(assigned_to_id=user_id) | Q(
        assignments__user_id=user_id,
        assignments__deleted=False,
    )
    if include_unassigned:
        assigned_to_user |= Q(assigned_to__isnull=True) & ~Q(assignments__deleted=False)
    return queryset.filter(assigned_to_user).distinct()


def _queue_item_has_assignments(item):
    return (
        bool(getattr(item, "assigned_to_id", None))
        or QueueItemAssignment.objects.filter(
            queue_item=item,
            deleted=False,
        ).exists()
    )


def _queue_has_any_item_assignments(queue_id):
    return (
        QueueItem.objects.filter(
            queue_id=queue_id,
            deleted=False,
            assigned_to__isnull=False,
        ).exists()
        or QueueItemAssignment.objects.filter(
            queue_item__queue_id=queue_id,
            queue_item__deleted=False,
            deleted=False,
        ).exists()
    )


def _queue_item_is_assigned_to_user(item, user):
    user_id = getattr(user, "id", user)
    if not user_id:
        return False
    return (
        item.assigned_to_id == user_id
        or QueueItemAssignment.objects.filter(
            queue_item=item,
            user_id=user_id,
            deleted=False,
        ).exists()
    )


def _can_take_unassigned_default_items(queue, user):
    """Annotators and managers of a default queue may work on unassigned items.

    Default queue items are created unassigned and people join as annotators
    from the source page. Users without a current queue role get nothing here.
    """
    if not getattr(queue, "is_default", False):
        return False
    if not is_current_queue_scope_member(queue, user):
        return False
    allowed = {AnnotatorRole.ANNOTATOR.value, AnnotatorRole.MANAGER.value}
    return bool(allowed.intersection(annotation_queue_effective_roles(queue, user)))


def _manual_assignment_denial_reason(queue, item, user):
    if getattr(queue, "auto_assign", False):
        if not _queue_item_has_assignments(item):
            return None
        if _queue_item_is_assigned_to_user(item, user):
            return None
        if _is_queue_manager(queue, user):
            return None
        return "This item is assigned to another annotator."
    if _submissions_for_queue_item(item).filter(annotator=user).exists():
        return None
    if _has_open_rework_for_user(item, user):
        return None
    if _queue_item_is_assigned_to_user(item, user):
        return None
    if _queue_item_has_assignments(item):
        return "This item is assigned to another annotator."
    # Managers/admins may claim any unassigned item. Checked after the
    # "assigned to another" guard so we never steal someone else's item, and no
    # longer gated on the queue being assignment-free.
    if _is_queue_manager(queue, user):
        return None
    if _can_take_unassigned_default_items(queue, user):
        return None
    return "This item must be assigned before it can be annotated."


def _can_user_discuss_queue_item(item, user, *, is_reviewer):
    """Return whether the viewer may write discussion comments on this item."""
    if is_reviewer:
        return True
    if not item or not user:
        return False
    if _targeted_rework_denies_user(item, user):
        return False
    queue = item.queue
    if getattr(queue, "auto_assign", False):
        if not _queue_item_has_assignments(item):
            return True
        return _queue_item_is_assigned_to_user(item, user) or _is_queue_manager(
            queue,
            user,
        )
    return _queue_item_user_scope(
        QueueItem.objects.filter(pk=item.pk, queue_id=item.queue_id, deleted=False),
        user,
        include_unassigned=True,
    ).exists()


def _scope_targeted_rework_items(queryset, user):
    """Only route targeted review rework back to the targeted annotator."""
    if not user:
        return queryset

    global_rework_threads = QueueItemReviewThread.objects.filter(
        queue_item_id=OuterRef("pk"),
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status__in=OPEN_REVIEW_THREAD_STATUSES,
        target_annotator__isnull=True,
        deleted=False,
    )
    targeted_rework_threads = QueueItemReviewThread.objects.filter(
        queue_item_id=OuterRef("pk"),
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status__in=OPEN_REVIEW_THREAD_STATUSES,
        target_annotator__isnull=False,
        deleted=False,
    )
    targeted_threads_to_user = targeted_rework_threads.filter(
        target_annotator_id=user.id
    )
    targeted_rework = QueueItemReviewComment.objects.filter(
        queue_item_id=OuterRef("pk"),
        thread__isnull=True,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator__isnull=False,
        deleted=False,
    )
    global_rework = QueueItemReviewComment.objects.filter(
        queue_item_id=OuterRef("pk"),
        thread__isnull=True,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator__isnull=True,
        deleted=False,
    )
    targeted_to_user = targeted_rework.filter(target_annotator_id=user.id)
    return queryset.annotate(
        _has_global_rework_thread=Exists(global_rework_threads),
        _has_targeted_rework_thread=Exists(targeted_rework_threads),
        _targeted_thread_to_requester=Exists(targeted_threads_to_user),
        _has_global_rework=Exists(global_rework),
        _has_targeted_rework=Exists(targeted_rework),
        _targeted_to_requester=Exists(targeted_to_user),
    ).filter(
        (Q(_has_targeted_rework_thread=False) & Q(_has_targeted_rework=False))
        | Q(_has_global_rework_thread=True)
        | Q(_has_global_rework=True)
        | Q(_targeted_thread_to_requester=True)
        | Q(_targeted_to_requester=True)
    )


def _open_blocking_rework_threads(item):
    return QueueItemReviewThread.objects.filter(
        queue_item=item,
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status__in=OPEN_REVIEW_THREAD_STATUSES,
        deleted=False,
    )


def _has_open_rework_for_user(item, user):
    """Whether this user can edit an item that is otherwise pending review."""
    if not user:
        return False
    threads = _open_blocking_rework_threads(item)
    if threads.filter(target_annotator__isnull=True).exists():
        return True
    if threads.filter(target_annotator=user).exists():
        return True

    # Legacy safety for pre-thread request-change comments.
    return (
        QueueItemReviewComment.objects.filter(
            queue_item=item,
            thread__isnull=True,
            action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
            deleted=False,
        )
        .filter(Q(target_annotator__isnull=True) | Q(target_annotator=user))
        .exists()
    )


def _apply_review_status_filters_for_user(
    queryset,
    *,
    review_status=None,
    exclude_review_status=None,
    user=None,
    is_reviewer=False,
):
    """Apply review filters without hiding targeted rework from its annotator."""
    if review_status:
        return queryset.filter(review_status=review_status)

    if not exclude_review_status:
        return queryset

    if exclude_review_status != "pending_review" or not user or is_reviewer:
        return queryset.exclude(review_status=exclude_review_status)

    targeted_threads_to_user = QueueItemReviewThread.objects.filter(
        queue_item_id=OuterRef("pk"),
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status__in=OPEN_REVIEW_THREAD_STATUSES,
        target_annotator_id=user.id,
        deleted=False,
    )
    global_rework_threads = QueueItemReviewThread.objects.filter(
        queue_item_id=OuterRef("pk"),
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        blocking=True,
        status__in=OPEN_REVIEW_THREAD_STATUSES,
        target_annotator__isnull=True,
        deleted=False,
    )
    targeted_legacy_to_user = QueueItemReviewComment.objects.filter(
        queue_item_id=OuterRef("pk"),
        thread__isnull=True,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator_id=user.id,
        deleted=False,
    )
    global_legacy_rework = QueueItemReviewComment.objects.filter(
        queue_item_id=OuterRef("pk"),
        thread__isnull=True,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator__isnull=True,
        deleted=False,
    )
    requester_scores = Score.objects.filter(
        queue_item_id=OuterRef("pk"),
        annotator_id=user.id,
        deleted=False,
    )
    item_scores = Score.objects.filter(
        queue_item_id=OuterRef("pk"),
        deleted=False,
    )
    return queryset.annotate(
        _pending_rework_thread_to_requester=Exists(targeted_threads_to_user),
        _pending_global_rework_thread=Exists(global_rework_threads),
        _pending_legacy_rework_to_requester=Exists(targeted_legacy_to_user),
        _pending_global_legacy_rework=Exists(global_legacy_rework),
        _requester_has_queue_score=Exists(requester_scores),
        _item_has_queue_score=Exists(item_scores),
    ).exclude(
        Q(review_status=exclude_review_status)
        & (Q(_requester_has_queue_score=True) | Q(_item_has_queue_score=False))
        & Q(_pending_rework_thread_to_requester=False)
        & Q(_pending_global_rework_thread=False)
        & Q(_pending_legacy_rework_to_requester=False)
        & Q(_pending_global_legacy_rework=False)
    )


def _targeted_rework_denies_user(item, user, *, allow_reviewer_override=False):
    if not user:
        return False
    if allow_reviewer_override and _has_queue_role(
        item.queue_id,
        user,
        AnnotatorRole.REVIEWER.value,
        AnnotatorRole.MANAGER.value,
    ):
        return False

    global_threads = _open_blocking_rework_threads(item).filter(
        target_annotator__isnull=True
    )
    if global_threads.exists():
        return False

    targeted_threads = _open_blocking_rework_threads(item).filter(
        target_annotator__isnull=False
    )
    if targeted_threads.exists():
        return not targeted_threads.filter(target_annotator=user).exists()

    global_rework = QueueItemReviewComment.objects.filter(
        queue_item=item,
        thread__isnull=True,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator__isnull=True,
        deleted=False,
    )
    if global_rework.exists():
        return False

    targeted_rework = QueueItemReviewComment.objects.filter(
        queue_item=item,
        thread__isnull=True,
        action=QueueItemReviewComment.ACTION_REQUEST_CHANGES,
        target_annotator__isnull=False,
        deleted=False,
    )
    return (
        targeted_rework.exists()
        and not targeted_rework.filter(target_annotator=user).exists()
    )


def _review_thread_scope(label=None, target_annotator=None):
    if label and target_annotator:
        return QueueItemReviewThread.SCOPE_SCORE
    if label:
        return QueueItemReviewThread.SCOPE_LABEL
    return QueueItemReviewThread.SCOPE_ITEM


def _create_review_thread_comment(
    *,
    item,
    reviewer,
    action,
    comment,
    organization,
    workspace,
    label=None,
    target_annotator=None,
    mentioned_users=None,
    blocking=False,
    status=None,
):
    thread = QueueItemReviewThread.objects.create(
        queue_item=item,
        created_by=reviewer,
        label=label,
        target_annotator=target_annotator,
        action=action,
        scope=_review_thread_scope(label, target_annotator),
        blocking=blocking,
        status=status or QueueItemReviewThread.STATUS_OPEN,
        organization=organization,
        workspace=workspace,
    )
    review_comment = QueueItemReviewComment.objects.create(
        thread=thread,
        queue_item=item,
        reviewer=reviewer,
        label=label,
        target_annotator=target_annotator,
        action=action,
        comment=comment,
        organization=organization,
        workspace=workspace,
    )
    if mentioned_users:
        review_comment.mentioned_users.set(mentioned_users)
    return review_comment


def _visible_review_threads(item, user, *, is_reviewer):
    threads = (
        item.review_threads.filter(deleted=False)
        .select_related("created_by", "label", "target_annotator")
        .prefetch_related(
            Prefetch(
                "comments",
                queryset=QueueItemReviewComment.objects.filter(deleted=False)
                .select_related("reviewer", "label", "target_annotator", "thread")
                .prefetch_related("mentioned_users")
                .order_by("created_at"),
            )
        )
        .order_by("created_at")
    )
    if not is_reviewer:
        threads = threads.filter(
            Q(target_annotator__isnull=True) | Q(target_annotator=user)
        )
    return threads


def _visible_review_comments(item, user, *, is_reviewer):
    comments = (
        item.review_comments.filter(
            deleted=False,
            action__in=VISIBLE_REVIEW_COMMENT_ACTIONS,
        )
        .select_related("thread", "reviewer", "label", "target_annotator")
        .prefetch_related("mentioned_users")
        .order_by("created_at")
    )
    if not is_reviewer:
        comments = comments.filter(
            Q(target_annotator__isnull=True) | Q(target_annotator=user)
        )
    return comments


def _can_manage_discussion_thread(thread, user, *, is_reviewer):
    return is_reviewer or str(thread.created_by_id or "") == str(user.id)


def _open_blocking_review_threads(item):
    return QueueItemReviewThread.objects.filter(
        queue_item=item,
        blocking=True,
        status__in=OPEN_REVIEW_THREAD_STATUSES,
        deleted=False,
    )


def _discussion_payload(item, request, *, is_reviewer, comment=None, thread=None):
    comments = _visible_review_comments(
        item,
        request.user,
        is_reviewer=is_reviewer,
    )
    threads = _visible_review_threads(item, request.user, is_reviewer=is_reviewer)
    context = {"request": request}
    payload = {
        "review_comments": QueueItemReviewCommentSerializer(
            comments,
            many=True,
            context=context,
        ).data,
        "review_threads": QueueItemReviewThreadSerializer(
            threads,
            many=True,
            context=context,
        ).data,
    }
    if comment is not None:
        payload["comment"] = QueueItemReviewCommentSerializer(
            comment,
            context=context,
        ).data
    if thread is not None:
        payload["thread"] = QueueItemReviewThreadSerializer(
            thread,
            context=context,
        ).data
    return payload


def _queue_member_user_ids(item):
    return set(active_queue_annotators(item.queue).values_list("user_id", flat=True))


def _queue_member_user_ids_for_roles(item, *roles):
    return set(
        active_queue_annotators(item.queue)
        .filter(annotation_queue_role_q(*roles))
        .values_list("user_id", flat=True)
    )


def _queue_reviewer_manager_user_ids(item):
    return _queue_member_user_ids_for_roles(
        item,
        AnnotatorRole.REVIEWER.value,
        AnnotatorRole.MANAGER.value,
    )


def _queue_item_annotation_owner_user_ids(item):
    """Users whose work this item-level review/comment is about."""
    recipient_ids = set(
        _submissions_for_queue_item(item)
        .filter(annotator__is_active=True)
        .values_list("annotator_id", flat=True)
        .distinct()
    )
    recipient_ids.update(
        item.assigned_users.filter(is_active=True).values_list("id", flat=True)
    )
    if (
        item.assigned_to_id
        and User.objects.filter(
            id=item.assigned_to_id,
            is_active=True,
        ).exists()
    ):
        recipient_ids.add(item.assigned_to_id)
    return recipient_ids


def _discussion_thread_participant_user_ids(thread, *, exclude_comment_id=None):
    """Users already participating in a discussion thread."""
    if thread is None:
        return set()

    participant_ids = set()
    if thread.created_by_id:
        participant_ids.add(thread.created_by_id)
    if thread.target_annotator_id:
        participant_ids.add(thread.target_annotator_id)

    comments = QueueItemReviewComment.objects.filter(
        thread=thread,
        deleted=False,
    ).prefetch_related("mentioned_users")
    if exclude_comment_id:
        comments = comments.exclude(id=exclude_comment_id)

    for thread_comment in comments:
        if thread_comment.reviewer_id:
            participant_ids.add(thread_comment.reviewer_id)
        if thread_comment.target_annotator_id:
            participant_ids.add(thread_comment.target_annotator_id)
        participant_ids.update(
            thread_comment.mentioned_users.values_list("id", flat=True)
        )
    return participant_ids


def _annotation_discussion_url(item):
    # The same UI every other email links to, with its scheme (http for a
    # loopback UI), unlike APP_URL.
    app_url = settings.FRONTEND_BASE_URL
    path = f"/dashboard/annotations/queues/{item.queue_id}/annotate?itemId={item.id}"
    return f"{app_url}{path}" if app_url else path


def _source_label(item):
    source_type = (item.source_type or "item").replace("_", " ")
    return f"{source_type} {str(item.id)[:8]}"


def _notification_event_label(comment):
    if comment.action == QueueItemReviewComment.ACTION_RESOLVE:
        return "resolved a discussion thread"
    if comment.action == QueueItemReviewComment.ACTION_REOPEN:
        return "reopened a discussion thread"
    return "added a comment"


def _discussion_notification_recipient_ids(item, comment, thread):
    """Return users who should receive email for a discussion update.

    Email is intentionally narrower than realtime/in-app updates: notify
    explicit mentions, targeted annotators, and people already participating in
    the thread. For brand-new unscoped item comments, notify reviewers/managers
    rather than every queue member.
    """
    mentioned_user_ids = set(comment.mentioned_users.values_list("id", flat=True))
    recipient_ids = set(mentioned_user_ids)
    actor_id = comment.reviewer_id
    if comment.target_annotator_id:
        recipient_ids.add(comment.target_annotator_id)

    if comment.action == QueueItemReviewComment.ACTION_RESOLVE:
        if actor_id:
            recipient_ids.discard(actor_id)
        return recipient_ids

    is_root_comment = (
        thread
        and thread.action == QueueItemReviewThread.ACTION_COMMENT
        and thread.comments.filter(deleted=False).count() <= 1
    )

    if thread and not is_root_comment:
        recipient_ids.update(
            _discussion_thread_participant_user_ids(
                thread,
                exclude_comment_id=comment.id,
            )
        )
    elif comment.action in (
        QueueItemReviewComment.ACTION_APPROVE,
        QueueItemReviewComment.ACTION_REQUEST_CHANGES,
    ):
        if not comment.target_annotator_id:
            recipient_ids.update(_queue_item_annotation_owner_user_ids(item))
    else:
        has_explicit_other_recipient = mentioned_user_ids - {actor_id}
        if comment.target_annotator_id and comment.target_annotator_id != actor_id:
            has_explicit_other_recipient.add(comment.target_annotator_id)
        if not has_explicit_other_recipient:
            recipient_ids.update(_queue_reviewer_manager_user_ids(item))

    if actor_id:
        recipient_ids.discard(actor_id)
    return recipient_ids


def _send_annotation_discussion_email(*, item, comment, thread, recipient_ids):
    try:
        recipient_emails = _discussion_recipient_emails(item.queue, recipient_ids)
        if not recipient_emails:
            return
        actor_name = comment.reviewer.name if comment.reviewer else "Someone"
        queue_name = item.queue.name if item.queue_id else "an annotation queue"
        subject = f"{actor_name} {_notification_event_label(comment)} in {queue_name}"
        email_helper(
            subject,
            "annotation_discussion_notification.html",
            {
                "actor_name": actor_name,
                "event_label": _notification_event_label(comment),
                "queue_name": queue_name,
                "item_label": _source_label(item),
                "label_name": comment.label.name if comment.label_id else None,
                "target_annotator_name": (
                    comment.target_annotator.name
                    if comment.target_annotator_id
                    else None
                ),
                "comment": comment.comment,
                "thread_status": thread.status if thread else None,
                "item_url": _annotation_discussion_url(item),
            },
            recipient_emails,
            notification_category=email_unsubscribe.ANNOTATION_DISCUSSION,
        )
        logger.info(
            "annotation_discussion_email_sent",
            queue_id=str(item.queue_id),
            item_id=str(item.id),
            comment_id=str(comment.id),
            recipient_count=len(recipient_emails),
        )
    except Exception:
        logger.exception(
            "annotation_discussion_email_failed",
            queue_id=str(item.queue_id),
            item_id=str(item.id),
            comment_id=str(comment.id),
        )


def _discussion_notifications_are_async():
    return getattr(
        settings,
        "ANNOTATION_DISCUSSION_NOTIFICATIONS_ASYNC",
        settings.EMAIL_BACKEND != "django.core.mail.backends.locmem.EmailBackend",
    )


def _run_annotation_discussion_notification_after_commit(
    callback, *, name, force_async=False
):
    def _send():
        should_run_async = _discussion_notifications_are_async()
        if force_async and not should_run_async:
            if getattr(settings, "TESTING", False):
                return
            should_run_async = True

        if not should_run_async:
            callback()
            return

        def run_in_thread():
            try:
                callback()
            finally:
                # Delivery can query current membership outside the request.
                connections.close_all()

        threading.Thread(target=run_in_thread, name=name, daemon=True).start()

    transaction.on_commit(_send)


def _broadcast_annotation_discussion_update(item, comment, thread=None):
    if not item.organization_id:
        return

    workspace_id = item.workspace_id
    if workspace_id is None and item.queue_id:
        workspace_id = item.queue.workspace_id

    payload = {
        "type": "annotation_discussion_updated",
        "data": {
            "queue_id": str(item.queue_id),
            "item_id": str(item.id),
            "comment_id": str(comment.id),
            "thread_id": str(thread.id) if thread else None,
            "action": comment.action,
            "thread_status": thread.status if thread else None,
            "created_at": (
                comment.created_at.isoformat() if comment.created_at else None
            ),
        },
    }

    def _send():
        try:
            send_message_to_channel(
                item.organization_id,
                payload,
                workspace_id=workspace_id,
                workspace_scoped=True,
            )
        except Exception:
            logger.exception(
                "annotation_discussion_websocket_broadcast_failed",
                queue_id=str(item.queue_id),
                item_id=str(item.id),
                comment_id=str(comment.id),
            )

    _run_annotation_discussion_notification_after_commit(
        _send,
        name=f"annotation-discussion-broadcast-{comment.id}",
        force_async=True,
    )


@primary_required
def _discussion_recipient_emails(queue, recipient_ids):
    """Thread history selects candidates, not permission to receive new replies."""
    membership = AnnotationQueueAnnotator.objects.filter(
        annotation_queue_role_q(*FULL_ACCESS_QUEUE_ROLES),
        queue=queue,
        user_id=OuterRef("pk"),
        deleted=False,
    )
    # Thread participants, score owners and earlier mentions can include
    # someone since removed from the organization or workspace; mail only
    # users still in the queue's scope.
    candidates = (
        annotation_queue_scope_users(queue)
        .filter(pk__in=recipient_ids, is_active=True, email__isnull=False)
        .exclude(email="")
        .only("email", "is_active", "organization_id", "organization_role")
        .annotate(is_queue_member=Exists(membership))
    )
    return [
        user.email
        for user in candidates
        if user.is_queue_member or user_has_annotation_queue_admin_access(queue, user)
    ]


def _notify_annotation_discussion(item, comment, thread=None):
    thread = thread or comment.thread
    _broadcast_annotation_discussion_update(item, comment, thread)
    recipient_ids = _discussion_notification_recipient_ids(item, comment, thread)
    if not recipient_ids:
        return

    logger.info(
        "annotation_discussion_email_queued",
        queue_id=str(item.queue_id),
        item_id=str(item.id),
        comment_id=str(comment.id),
        candidate_count=len(recipient_ids),
        async_delivery=_discussion_notifications_are_async(),
    )

    _run_annotation_discussion_notification_after_commit(
        lambda: _send_annotation_discussion_email(
            item=item, comment=comment, thread=thread, recipient_ids=recipient_ids
        ),
        name=f"annotation-discussion-email-{comment.id}",
    )


def _mark_review_threads_addressed(item, user, organization, workspace):
    """Mark visible blocking feedback as addressed when the annotator resubmits."""
    threads = list(
        _open_blocking_review_threads(item)
        .filter(Q(target_annotator__isnull=True) | Q(target_annotator=user))
        .select_related("label", "target_annotator")
    )
    now = timezone.now()
    for thread in threads:
        thread.status = QueueItemReviewThread.STATUS_ADDRESSED
        thread.addressed_by = user
        thread.addressed_at = now
        thread.save(
            update_fields=[
                "status",
                "addressed_by",
                "addressed_at",
                "updated_at",
            ]
        )
        QueueItemReviewComment.objects.create(
            thread=thread,
            queue_item=item,
            reviewer=user,
            label=thread.label,
            target_annotator=thread.target_annotator,
            action=QueueItemReviewComment.ACTION_ADDRESSED,
            comment="Resubmitted for review.",
            organization=organization,
            workspace=workspace,
        )
    return len(threads)


def _scores_for_queue_item(item):
    """Return the scores attributed to this queue item.

    Strictly per-queue: with the new ``(source, label, annotator, queue_item)``
    uniqueness, every Score belongs to exactly one queue's review
    context. Cross-queue scores must never leak into this queue's history
    or completion gating.

    Orphan scores (``queue_item IS NULL``) are not surfaced here — they
    are handled by the on_commit auto-attach hook in
    ``model_hub.views.scores._auto_create_queue_items_for_default_queues``,
    which migrates orphans onto a default-queue item asynchronously. If
    an orphan score actually belongs to *this* queue's item, the hook
    will eventually attach it and a refetch will pick it up.
    """
    label_ids = list(
        item.queue.queue_labels.filter(deleted=False).values_list("label_id", flat=True)
    )
    if not label_ids:
        return Score.objects.none()

    return Score.objects.filter(queue_item=item, label_id__in=label_ids, deleted=False)


def _submissions_for_queue_item(item):
    """What annotators handed in for *item*: the votes on a pair, else the label
    scores. Both name their ``annotator``, so review and assignment rules read
    them alike."""
    if item.source_type == PAIRWISE_SOURCE_TYPE:
        return PairwiseAnnotation.no_workspace_objects.filter(
            queue_item=item, deleted=False
        )
    return _scores_for_queue_item(item)


def _pairwise_vote_refusal(queue, item, user):
    """Why *user* cannot vote on this pair now, or ``None``. The workspace shows
    it and the vote itself is refused with it."""
    votes = _submissions_for_queue_item(item)
    voted = votes.filter(annotator=user).exists()
    skipped_in_completed_queue = (
        queue.status == AnnotationQueueStatusChoices.COMPLETED.value
        and item.status == QueueItemStatus.SKIPPED.value
    )
    if (
        queue.status != AnnotationQueueStatusChoices.ACTIVE.value
        and not skipped_in_completed_queue
        and not (queue.status == AnnotationQueueStatusChoices.COMPLETED.value and voted)
    ):
        return "Reviews can only be submitted when the queue is active."
    if not voted and votes.count() >= max(queue.annotations_required, 1):
        return "This pair already has the required number of reviews."
    if queue.requires_review and item.review_status == "pending_review" and voted:
        return "This item is waiting for review."
    return None


def _without_full_pairs(queryset, queue, user):
    """Leave out the pairs that have all their votes and none from *user*: a
    pair sent back for changes goes to the people who voted on it."""
    if not user or not is_pairwise_queue(queue):
        return queryset
    own_votes = PairwiseAnnotation.no_workspace_objects.filter(
        queue_item_id=OuterRef("pk"), annotator=user
    )
    return queryset.annotate(
        _pair_votes=_related_count_subquery(
            PairwiseAnnotation.no_workspace_objects, "queue_item"
        ),
        _has_own_vote=Exists(own_votes),
    ).filter(
        Q(_has_own_vote=True) | Q(_pair_votes__lt=max(queue.annotations_required, 1))
    )


def _submission_model_for_queue(queue):
    """The rows that hold the work of a queue's annotators."""
    return PairwiseAnnotation if is_pairwise_queue(queue) else Score


def _required_label_ids_for_queue(queue):
    return list(
        queue.queue_labels.filter(deleted=False, required=True).values_list(
            "label_id", flat=True
        )
    )


def _item_has_required_label_coverage(item, required_label_ids=None):
    """Return whether every required queue label has enough annotator scores."""
    if required_label_ids is None:
        required_label_ids = _required_label_ids_for_queue(item.queue)
    if not required_label_ids:
        return True

    required_count = max(int(item.queue.annotations_required or 1), 1)
    counts = {
        row["label_id"]: row["annotator_count"]
        for row in (
            _scores_for_queue_item(item)
            .filter(label_id__in=required_label_ids)
            .values("label_id")
            .annotate(annotator_count=Count("annotator", distinct=True))
        )
    }
    return all(
        counts.get(label_id, 0) >= required_count for label_id in required_label_ids
    )


def _annotation_value_is_blank(value):
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0
    if isinstance(value, dict):
        if "selected" in value:
            selected = value.get("selected")
            return selected is None or selected == []
        if "text" in value:
            return value.get("text") in (None, "")
        if "rating" in value:
            return value.get("rating") in (None, "", 0)
        if "value" in value:
            return value.get("value") in (None, "")
    return False


def _decimal_from_value(value, field_name):
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a number.") from exc
    if not decimal_value.is_finite():
        raise ValueError(f"{field_name} must be a finite number.")
    return decimal_value


def _validate_numeric_annotation_value(label, value):
    raw_value = value.get("value") if isinstance(value, dict) else value
    numeric_value = _decimal_from_value(raw_value, label.name)
    settings = label.settings or {}
    min_value = _decimal_from_value(settings.get("min", 0), "min")
    max_value = _decimal_from_value(settings.get("max", 0), "max")
    step_size = _decimal_from_value(settings.get("step_size", 1), "step_size")

    if numeric_value < min_value or numeric_value > max_value:
        raise ValueError(f"{label.name} must be between {min_value} and {max_value}.")
    if step_size <= 0:
        raise ValueError(f"{label.name} has an invalid step size.")
    if numeric_value != max_value and (numeric_value - min_value) % step_size != 0:
        raise ValueError(f"{label.name} must match the configured step size.")


def _validate_text_annotation_value(label, value):
    raw_value = value.get("text") if isinstance(value, dict) else value
    if not isinstance(raw_value, str):
        raise ValueError(f"{label.name} must be text.")
    settings = label.settings or {}
    min_length = settings.get("min_length", 0)
    max_length = settings.get("max_length")
    if min_length is not None and len(raw_value) < int(min_length):
        raise ValueError(f"{label.name} must be at least {min_length} characters.")
    if max_length is not None and len(raw_value) > int(max_length):
        raise ValueError(f"{label.name} must be at most {max_length} characters.")


def _categorical_option_values(label):
    values = set()
    for option in (label.settings or {}).get("options") or []:
        if isinstance(option, str):
            values.add(option)
        elif isinstance(option, dict):
            option_label = option.get("label")
            option_value = option.get("value")
            if option_label is not None:
                values.add(str(option_label))
            if option_value is not None:
                values.add(str(option_value))
    return values


def _selected_options(value):
    """The options chosen in an answer; one option may come without its list."""
    selected = value.get("selected") if isinstance(value, dict) else value
    return [selected] if isinstance(selected, str) else selected


def _validate_categorical_annotation_value(label, value):
    selected = _selected_options(value)
    if not isinstance(selected, list):
        raise ValueError(f"{label.name} must select one of the configured options.")
    selected = [str(item) for item in selected]
    settings = label.settings or {}
    if not settings.get("multi_choice", False) and len(selected) > 1:
        raise ValueError(f"{label.name} allows only one selected option.")
    allowed_values = _categorical_option_values(label)
    unknown_values = [item for item in selected if item not in allowed_values]
    if unknown_values:
        raise ValueError(f"{label.name} contains an option that is not configured.")


def _validate_star_annotation_value(label, value):
    raw_value = value.get("rating") if isinstance(value, dict) else value
    rating = _decimal_from_value(raw_value, label.name)
    max_rating = int((label.settings or {}).get("no_of_stars") or 5)
    if rating != rating.to_integral_value():
        raise ValueError(f"{label.name} must be a whole-star rating.")
    if rating < 1 or rating > max_rating:
        raise ValueError(f"{label.name} must be between 1 and {max_rating}.")


def _validate_thumbs_annotation_value(label, value):
    raw_value = value.get("value") if isinstance(value, dict) else value
    if not isinstance(raw_value, str) or raw_value not in {"up", "down"}:
        raise ValueError(f"{label.name} must be thumbs up or thumbs down.")


def _validate_annotation_value_for_label(label, value):
    if _annotation_value_is_blank(value):
        return

    validators = {
        AnnotationTypeChoices.NUMERIC.value: _validate_numeric_annotation_value,
        AnnotationTypeChoices.TEXT.value: _validate_text_annotation_value,
        AnnotationTypeChoices.CATEGORICAL.value: _validate_categorical_annotation_value,
        AnnotationTypeChoices.STAR.value: _validate_star_annotation_value,
        AnnotationTypeChoices.THUMBS_UP_DOWN.value: _validate_thumbs_annotation_value,
    }
    validator = validators.get(label.type)
    if validator:
        validator(label, value)


def _expected_annotation_value(label):
    """What ``value`` must look like for a label, for a caller that has no form."""
    settings = label.settings or {}
    if label.type == AnnotationTypeChoices.NUMERIC.value:
        return (
            f'{{"value": <number from {settings.get("min", 0)} to '
            f"{settings.get('max', 0)} in steps of {settings.get('step_size', 1)}>}}"
        )
    if label.type == AnnotationTypeChoices.STAR.value:
        return (
            f'{{"rating": <whole number from 1 to {settings.get("no_of_stars") or 5}>}}'
        )
    if label.type == AnnotationTypeChoices.CATEGORICAL.value:
        options = ", ".join(sorted(_categorical_option_values(label))[:20])
        many = "one or more" if settings.get("multi_choice", False) else "one"
        return f'{{"selected": [<{many} of: {options}>]}}'
    if label.type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        return '{"value": "up"} or {"value": "down"}'
    return '{"text": "<your text>"}'


def _agent_annotation_refusal(queue_labels, annotations, *, has_item_note):
    """Why an MCP call would save less than it says, or None.

    The web form skips an unknown or empty answer and reports how many it saved. A
    model reads that 200 as done, so its call is refused before anything is saved,
    with the ids and the value format it needs. An empty value stays allowed beside
    an item note, because a note alone cannot be sent.
    """
    labels = {row.label_id: row.label for row in queue_labels if not row.label.deleted}
    unknown = [a["label_id"] for a in annotations if a["label_id"] not in labels]
    if unknown:
        known = "; ".join(
            f"{label.name} ({label.type}): label_id {label_id}, "
            f"value {_expected_annotation_value(label)}"
            for label_id, label in list(labels.items())[:20]
        )
        return (
            f"Nothing was saved. Not a label_id of this queue: "
            f"{', '.join(map(str, unknown[:10]))}. "
            + (f"Its labels are: {known}." if known else "The queue has no labels.")
        )
    empty = next(
        (a for a in annotations if _annotation_value_is_blank(a["value"])), None
    )
    if empty and not has_item_note:
        label = labels[empty["label_id"]]
        return (
            f"Nothing was saved: the value for {label.name} is empty. "
            f"Send {_expected_annotation_value(label)}."
        )
    return None


# The status filter also takes these review states (see QueueItemViewSet.get_queryset).
_QUEUE_ITEM_REVIEW_FILTERS = ("in_review", "resubmitted", "needs_changes")


def _unknown_item_filter(filters):
    """Why an MCP call's item filter can match nothing, or None.

    An unknown value gives an empty list, which a model reports as "nothing left to
    review". The web app keeps that empty list.
    """
    allowed = {
        "status": [s.value for s in QueueItemStatus] + [*_QUEUE_ITEM_REVIEW_FILTERS],
        "source_type": [s.value for s in QueueItemSourceType],
    }
    for name, values in allowed.items():
        unknown = [v for v in filters.get(name) or [] if v not in values]
        if unknown:
            return f"Unknown {name}: {', '.join(unknown)}. Use {', '.join(values)}."
    return None


QUEUE_ITEM_WORK_ORDERING = ("-created_at", "-id")
QUEUE_ITEM_REVERSE_WORK_ORDERING = ("created_at", "id")


def _queue_items_after_work_cursor(queryset, current_item):
    """Items after the current one in the default newest-first work order."""
    return (
        queryset.filter(
            Q(created_at__lt=current_item.created_at)
            | Q(created_at=current_item.created_at, id__lt=current_item.id)
        )
        .exclude(pk=current_item.pk)
        .order_by(*QUEUE_ITEM_WORK_ORDERING)
    )


def _queue_items_before_work_cursor(queryset, current_item):
    """Items before the current one in the default newest-first work order."""
    return (
        queryset.filter(
            Q(created_at__gt=current_item.created_at)
            | Q(created_at=current_item.created_at, id__gt=current_item.id)
        )
        .exclude(pk=current_item.pk)
        .order_by(*QUEUE_ITEM_REVERSE_WORK_ORDERING)
    )


def _reopen_items_missing_required_labels(queue):
    """Move completed items back to work when queue labels become incomplete."""
    required_label_ids = _required_label_ids_for_queue(queue)
    if not required_label_ids:
        return 0
    required_label_set = set(required_label_ids)
    required_count = max(int(queue.annotations_required or 1), 1)

    completed_items = list(
        QueueItem.objects.filter(
            queue=queue,
            status=QueueItemStatus.COMPLETED.value,
            deleted=False,
        ).select_related("queue")
    )
    scores_by_item = _scores_for_queue_items(completed_items, required_label_ids)
    reopen_ids = []
    for item in completed_items:
        annotators_by_label = {label_id: set() for label_id in required_label_ids}
        for score in scores_by_item.get(item.id, []):
            if score.label_id in required_label_set and score.annotator_id:
                annotators_by_label.setdefault(score.label_id, set()).add(
                    score.annotator_id
                )
        if any(
            len(annotator_ids) < required_count
            for annotator_ids in annotators_by_label.values()
        ):
            reopen_ids.append(item.id)
    if not reopen_ids:
        return 0

    return QueueItem.objects.filter(id__in=reopen_ids).update(
        status=QueueItemStatus.IN_PROGRESS.value,
        review_status=None,
        reviewed_by=None,
        reviewed_at=None,
        updated_at=timezone.now(),
    )


def _span_notes_target_for_queue_item(item, *, ch_cache=None):
    """Return the span that stores whole-item notes for queue annotation.

    CH-native: span-source items resolve the span from CH by its soft id;
    trace-source items pick the trace's root span from CH (lean) — preference
    order ``observation_type="conversation"`` root (voice) → first root span →
    ``None``. Downstream only reads ``.id``. Never query PG (tables are dropped).

    ``ch_cache`` (opt-in :class:`CollectorSourceCache`): reads the already-resolved
    source off the page/item cache — same root-pick rule, so the same span — instead
    of its own CH read. Callers that resolve the item's source anyway should pass
    it; without one, a one-item cache reads the item's own copy (a trace / span id
    can exist in several tenants' projects, and the notes land on this span).

    That uncached read backs the SpanNotes write in submit, so it FAILS CLOSED: a CH
    error raises (the submit fails and can be retried) instead of reading as "no
    target" and silently dropping the note. ``None`` means the id is not live in
    the item's scope.
    """
    if item.source_type not in ("observation_span", "trace"):
        return None
    if ch_cache is None:
        ch_cache = CollectorSourceCache.for_items(
            [item], caller="notes_target", raise_on_error=True
        )
    if item.source_type == "observation_span":
        return ch_cache.span(item.observation_span_id)
    return ch_cache.trace_root(item.trace_id)


def _serialize_queue_item_note(note):
    return {
        "id": str(note.id),
        "notes": note.notes,
        "annotator": (
            note.annotator.email if note.annotator_id and note.annotator else None
        ),
        "annotator_id": str(note.annotator_id) if note.annotator_id else None,
        "created_at": note.created_at.isoformat(),
    }


def _serialize_span_note(note):
    return {
        "id": str(note.id),
        "notes": note.notes,
        "annotator": note.created_by_annotator
        or (note.created_by_user.name if note.created_by_user_id else None),
        "annotator_id": (
            str(note.created_by_user_id) if note.created_by_user_id else None
        ),
        "created_at": note.created_at.isoformat(),
    }


def _item_note_rows(item):
    return list(
        QueueItemNote.no_workspace_objects.filter(queue_item=item, deleted=False)
        .select_related("annotator")
        .order_by("-updated_at", "-created_at")
    )


def _user_exclusively_in_org(user, organization) -> bool:
    """True when *user* belongs exclusively to *organization* (no membership
    in any other organization and no differing legacy ``user.organization_id``).

    Multi-org users persist and clear queue-scoped ``QueueItemNote`` rows
    without overwriting or deleting the unscoped legacy ``SpanNotes`` mirror
    keyed on ``(span_id, user)``.

    Every membership row in another organization counts, including removed,
    inactive and not-yet-accepted ones: ``SpanNotes`` has no organization
    column, so a user who belongs, or belonged, to any other organization is
    not mirrored.
    """
    user_id = getattr(user, "pk", None)
    org_id = getattr(organization, "pk", None) or organization
    if user_id is None or org_id is None:
        return False
    user_org_id = getattr(user, "organization_id", None)
    if user_org_id is not None and str(user_org_id) != str(org_id):
        return False
    from accounts.models.organization_membership import OrganizationMembership

    has_other_org = (
        OrganizationMembership._base_manager.filter(user_id=user_id)
        .exclude(organization_id=org_id)
        .exists()
    )
    return not has_other_org


def _proven_org_span_notes(
    span_id,
    organization,
    *,
    workspace=None,
    pinned_project_ids=None,
):
    """Return legacy ``SpanNotes`` rows on *span_id* whose tenant ownership can
    be proven for *organization* (and *workspace* when provided).

    ``SpanNotes`` carries no organization, workspace, or project column and the
    same ``span_id`` can exist across multiple tenants and projects. A legacy
    row is returned only when its author has positive membership evidence in
    *organization* (active membership, legacy primary org, or accepted invite)
    and has never held a membership in any other organization (failing closed
    on foreign or multi-org authors). When *workspace* is given, non-admin
    authors with workspace memberships must be exclusively compatible with
    *workspace*.

    Legacy notes are shown only when their author belongs, or belonged, to
    the caller's organization alone: membership rows in other organizations
    count whether they are active, removed or still waiting on an invite.
    """
    org_id = getattr(organization, "pk", None) or organization
    if not span_id or org_id is None:
        return SpanNotes.objects.none()
    if pinned_project_ids is not None and not pinned_project_ids:
        return SpanNotes.objects.none()

    from accounts.models.organization_invite import InviteStatus, OrganizationInvite
    from accounts.models.organization_membership import (
        OrganizationMembership,
        org_admin_q,
    )

    accepted_invite = OrganizationInvite._base_manager.filter(
        organization_id=OuterRef("organization_id"),
        accepted_by_id=OuterRef("user_id"),
        status=InviteStatus.ACCEPTED,
        deleted=False,
    )
    in_org_membership = Exists(
        OrganizationMembership.no_workspace_objects.filter(
            Q(is_active=True)
            | Q(user__organization_id=org_id)
            | Q(Exists(accepted_invite)),
            user_id=OuterRef("created_by_user_id"),
            organization_id=org_id,
            deleted=False,
        )
    )
    any_membership = Exists(
        OrganizationMembership._base_manager.filter(
            user_id=OuterRef("created_by_user_id"),
        )
    )
    other_org_membership = Exists(
        OrganizationMembership._base_manager.filter(
            user_id=OuterRef("created_by_user_id"),
        ).exclude(organization_id=org_id)
    )
    legacy_author_q = (
        (
            Q(in_org_membership)
            | (Q(created_by_user__organization_id=org_id) & ~Q(any_membership))
        )
        & (
            Q(created_by_user__organization_id__isnull=True)
            | Q(created_by_user__organization_id=org_id)
        )
        & ~Q(other_org_membership)
    )
    qs = SpanNotes.objects.filter(
        Q(organization_id=org_id) | (Q(organization_id__isnull=True) & legacy_author_q),
        span_id=span_id,
    )
    if pinned_project_ids is not None:
        qs = qs.filter(
            Q(project_id__isnull=True) | Q(project_id__in=pinned_project_ids)
        )

    if workspace is not None:
        from accounts.models.workspace import WorkspaceMembership

        is_org_admin = Exists(
            OrganizationMembership.no_workspace_objects.filter(
                org_admin_q(),
                user_id=OuterRef("created_by_user_id"),
                organization_id=org_id,
                is_active=True,
                deleted=False,
            )
        )
        any_ws_membership = Exists(
            WorkspaceMembership._base_manager.filter(
                user_id=OuterRef("created_by_user_id"),
                workspace__organization_id=org_id,
            )
        )
        if getattr(workspace, "is_default", False):
            in_target_ws = Exists(
                WorkspaceMembership.no_workspace_objects.filter(
                    user_id=OuterRef("created_by_user_id"),
                    workspace__organization_id=org_id,
                    workspace__is_default=True,
                    deleted=False,
                )
            )
            in_other_ws = Exists(
                WorkspaceMembership._base_manager.filter(
                    user_id=OuterRef("created_by_user_id"),
                    workspace__organization_id=org_id,
                    workspace__is_default=False,
                )
            )
        else:
            in_target_ws = Exists(
                WorkspaceMembership.no_workspace_objects.filter(
                    user_id=OuterRef("created_by_user_id"),
                    workspace_id=workspace.pk,
                    deleted=False,
                )
            )
            in_other_ws = Exists(
                WorkspaceMembership._base_manager.filter(
                    user_id=OuterRef("created_by_user_id"),
                    workspace__organization_id=org_id,
                ).exclude(workspace_id=workspace.pk)
            )
        qs = qs.filter(
            Q(is_org_admin)
            | ~Q(any_ws_membership)
            | (Q(in_target_ws) & ~Q(in_other_ws))
        )

    return qs


def _other_project_note_author_ids(
    organization_id,
    span_id,
    *,
    trace_id=None,
    allowed_project_ids=None,
):
    """Annotator IDs who wrote a ``QueueItemNote`` on this span/trace in a
    project outside *allowed_project_ids*, so their mirrored ``SpanNotes`` row
    does not surface on another project's copy of the same span ID.
    """
    if organization_id is None or not allowed_project_ids:
        return set()
    source_q = Q(queue_item__observation_span_id=str(span_id))
    if trace_id:
        source_q |= Q(queue_item__trace_id=str(trace_id))
    other_item_project = Q(queue_item__project_id__isnull=False)
    other_item_project &= ~Q(queue_item__project_id__in=allowed_project_ids)
    other_queue_project = Q(
        queue_item__project_id__isnull=True,
        queue_item__queue__project_id__isnull=False,
    )
    other_queue_project &= ~Q(queue_item__queue__project_id__in=allowed_project_ids)
    project_q = other_item_project | other_queue_project
    return set(
        QueueItemNote.no_workspace_objects.filter(
            source_q,
            project_q,
            organization_id=organization_id,
            queue_item__organization_id=organization_id,
            queue_item__deleted=False,
            deleted=False,
            annotator_id__isnull=False,
        ).values_list("annotator_id", flat=True)
    )


def _span_note_rows(
    span, *, organization=None, workspace=None, pinned_project_ids=None
):
    """Return proven-tenant SpanNotes for the given span.

    *span* is a ``CHSpan`` resolved from CH via
    ``_span_notes_target_for_queue_item`` (or a Django ``ObservationSpan`` on the
    legacy path); both expose a string ``.id`` that the ``SpanNotes.span`` FK
    accepts as a ``span_id=`` filter value.
    """
    if span is None or organization is None:
        return []
    return list(
        _proven_org_span_notes(
            span.id,
            organization,
            workspace=workspace,
            pinned_project_ids=pinned_project_ids,
        )
        .select_related("created_by_user")
        .order_by("-created_at")
    )


def _item_note_payloads(item, span_notes_target=None, viewer_user_id=None):
    """Return whole-item notes from queue storage plus proven legacy span notes.

    When ``viewer_user_id`` is provided, the requester's own SpanNote is
    filtered out — they shouldn't see "their" note in a read-only list
    when the editable field above it is per-queue and empty (the
    SpanNote was written via another queue or the legacy inline endpoint
    and is not associated with this queue). Other annotators' SpanNotes
    remain visible only when their author belongs exclusively to this
    item's organization (and compatible workspace) and has no queue note
    on another project's copy of the same span.
    """
    queue_notes = _item_note_rows(item)
    seen_user_ids = {note.annotator_id for note in queue_notes if note.annotator_id}
    payloads = [_serialize_queue_item_note(note) for note in queue_notes]
    reading_org_id = item.queue.organization_id or item.organization_id
    reading_workspace = item.workspace or item.queue.workspace
    target_project_id = item.project_id or item.queue.project_id
    if span_notes_target is not None and target_project_id is not None:
        seen_user_ids |= _other_project_note_author_ids(
            reading_org_id,
            span_notes_target.id,
            trace_id=item.trace_id,
            allowed_project_ids=[str(target_project_id)],
        )
    for span_note in _span_note_rows(
        span_notes_target,
        organization=reading_org_id,
        workspace=reading_workspace,
        pinned_project_ids={target_project_id}
        if target_project_id is not None
        else None,
    ):
        if span_note.created_by_user_id in seen_user_ids:
            continue
        if viewer_user_id and span_note.created_by_user_id == viewer_user_id:
            continue
        payloads.append(_serialize_span_note(span_note))
    return payloads


def _existing_item_note_for_user(item, user_id):
    """Return this user's whole-item note for this queue's item.

    Strictly queue-scoped via ``QueueItemNote``. Pre-revamp this used to
    fall back to a span-level ``SpanNote``, which leaked notes written
    via Queue A (or the legacy inline endpoint) into every other queue
    containing the same span. SpanNotes now surface only as read-only
    context via ``_item_note_payloads``.
    """
    if not user_id:
        return ""
    queue_note = (
        QueueItemNote.no_workspace_objects.filter(
            queue_item=item,
            annotator_id=user_id,
            deleted=False,
        )
        .order_by("-updated_at", "-created_at")
        .first()
    )
    return queue_note.notes if queue_note else ""


def _source_id_for_queue_item(item):
    fk_field = SOURCE_TYPE_FK_MAP.get(item.source_type)
    return str(getattr(item, f"{fk_field}_id", "") or "") if fk_field else ""


def _to_cell_str(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return json.dumps(value, default=str)


def _extract_input_output(content):
    source_type = content.get("type", "")
    if source_type == "dataset_row":
        fields = content.get("fields", {})
        return _to_cell_str(fields.get("input", "")), _to_cell_str(
            fields.get("output", "")
        )
    if source_type == "prototype_run":
        return _to_cell_str(content.get("prompt")), _to_cell_str(
            content.get("response")
        )
    return _to_cell_str(content.get("input")), _to_cell_str(content.get("output"))


def _first_existing(content, *keys):
    for key in keys:
        if content.get(key) is not None:
            return content.get(key)
    return None


def _latest_item_note(item):
    """Latest whole-item note for this queue's item — queue-scoped only.

    Pre-revamp this fell back to the most recent ``SpanNote`` on the
    item's source span, leaking notes from other queues. Now strictly
    reads ``QueueItemNote`` attached to this ``queue_item``.
    """
    queue_note = (
        QueueItemNote.no_workspace_objects.filter(queue_item=item, deleted=False)
        .order_by("-updated_at", "-created_at")
        .first()
    )
    return queue_note.notes if queue_note else ""


def _latest_item_notes_for_queue_items(items):
    """Bulk version of ``_latest_item_note`` — queue-scoped only.

    Pre-revamp this filled missing entries from span-level ``SpanNotes``
    on the item's root span, which leaked one queue's note into every
    other queue containing the same source on export. Now strictly
    reads ``QueueItemNote`` attached to each ``queue_item``.
    """
    item_ids = [item.id for item in items]
    notes_by_item = {}
    for note in (
        QueueItemNote.no_workspace_objects.filter(
            queue_item_id__in=item_ids,
            deleted=False,
        )
        .order_by("queue_item_id", "-updated_at", "-created_at")
        .values("queue_item_id", "notes")
    ):
        notes_by_item.setdefault(note["queue_item_id"], note["notes"])
    return notes_by_item


def _normalize_query_filter_value(filter_value):
    if filter_value is None:
        return None
    normalized = str(filter_value).strip()
    if not normalized or normalized.lower() == "all":
        return None
    return normalized


def _scores_for_queue_items(items, queue_label_ids):
    """Bulk variant of ``_scores_for_queue_item`` — same per-queue scoping.

    Strictly returns scores attributed to one of *items* via ``queue_item``.
    No cross-queue, no orphan, no queue-member fallback — those would leak
    a sibling queue's value into this queue's export/dataset payload, which
    contradicts the per-queue Score uniqueness contract.

    A pair has votes in place of scores: they are returned as scores too.
    """
    votes_by_item = _votes_for_queue_items(items)
    if not items or not queue_label_ids:
        return votes_by_item

    item_ids = [item.id for item in items]
    scores_by_item = {item_id: [] for item_id in item_ids}
    scores = (
        Score.objects.filter(
            queue_item_id__in=item_ids,
            label_id__in=queue_label_ids,
            deleted=False,
        )
        .select_related("label", "annotator")
        .order_by("created_at")
    )
    for score in scores:
        if score.queue_item_id in scores_by_item:
            scores_by_item[score.queue_item_id].append(score)

    for item_scores in scores_by_item.values():
        item_scores.sort(
            key=lambda score: (
                score.created_at.isoformat() if score.created_at else "",
                str(score.id),
            )
        )

    return {**scores_by_item, **votes_by_item}


def _votes_for_queue_items(items):
    """The votes on the pairs in *items*, oldest first, by item id."""
    votes_by_item: dict[uuid.UUID, list[PairwiseVoteScore]] = {
        item.id: [] for item in items or () if item.source_type == PAIRWISE_SOURCE_TYPE
    }
    if not votes_by_item:
        return {}
    votes = (
        PairwiseAnnotation.no_workspace_objects.filter(
            queue_item_id__in=list(votes_by_item), deleted=False
        )
        .select_related("annotator")
        .order_by("created_at", "id")
    )
    for vote in votes:
        votes_by_item[vote.queue_item_id].append(PairwiseVoteScore(vote))
    return votes_by_item


def _infer_dataset_type(value):
    if isinstance(value, bool):
        return DataTypeChoices.BOOLEAN.value
    if isinstance(value, int) and not isinstance(value, bool):
        return DataTypeChoices.INTEGER.value
    if isinstance(value, float):
        return DataTypeChoices.FLOAT.value
    if isinstance(value, (date, datetime)):
        return DataTypeChoices.DATETIME.value
    if isinstance(value, list):
        return DataTypeChoices.ARRAY.value
    if isinstance(value, dict):
        return DataTypeChoices.JSON.value
    return DataTypeChoices.TEXT.value


def _source_export_label(source_type):
    return SOURCE_TYPE_EXPORT_LABELS.get(
        source_type, str(source_type).replace("_", " ")
    )


def _parse_attribute_field_id(field_id):
    if not field_id.startswith("attr:"):
        return None, ""

    path = field_id.removeprefix("attr:").strip()
    known_source_types = {choice.value for choice in QueueItemSourceType}
    source_type, separator, scoped_path = path.partition(":")
    if separator and source_type in known_source_types:
        return source_type, scoped_path.strip()
    return None, path


def _flatten_export_attributes(value, prefix="", depth=0):
    if value is None or depth > 3:
        return []
    if not isinstance(value, dict):
        return [(prefix, value)] if prefix else []

    flattened = []
    for key, child in value.items():
        key_str = str(key)
        path = f"{prefix}.{key_str}" if prefix else key_str
        if isinstance(child, dict) and depth < 3:
            flattened.extend(_flatten_export_attributes(child, path, depth + 1))
        else:
            flattened.append((path, child))
    return flattened


def _nested_get(value, dotted_path):
    current = value
    for part in dotted_path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            return None
    return current


def _single_or_list(values):
    present = [value for value in values if value is not None and value != ""]
    if not present:
        return ""
    if len(present) == 1:
        return present[0]
    return present


def _score_created_at(score):
    created_at = getattr(score, "created_at", None)
    return created_at.isoformat() if created_at else None


def _score_updated_at(score):
    updated_at = getattr(score, "updated_at", None)
    return updated_at.isoformat() if updated_at else None


def _score_annotator(score):
    return getattr(score, "annotator", None) if score.annotator_id else None


def _score_annotator_name(score):
    annotator = _score_annotator(score)
    return annotator.name if annotator else None


def _score_annotator_email(score):
    annotator = _score_annotator(score)
    return annotator.email if annotator else None


def _serialize_score_for_export(score):
    annotator = _score_annotator(score)
    return {
        "label_id": str(score.label_id),
        "label_name": score.label.name if score.label else None,
        "value": canonical_score_value(score.label, score.value),
        "notes": score.notes,
        "annotator_id": str(score.annotator_id) if score.annotator_id else None,
        "annotator_name": annotator.name if annotator else None,
        "annotator_email": annotator.email if annotator else None,
        "score_source": score.score_source,
        "created_at": _score_created_at(score),
        "updated_at": _score_updated_at(score),
    }


def _serialize_item_review(item, recording_gate=None):
    """The review of ``item`` as an export writes it; with ``recording_gate``,
    its notes (free text that may quote the item's content) are served as the
    item's content is (``SourceRecordingGate.served_text``)."""
    reviewer = getattr(item, "reviewed_by", None)
    notes = item.review_notes
    if recording_gate is not None:
        notes = recording_gate.served_text(item, notes)
    return {
        "requires_review": bool(getattr(item.queue, "requires_review", False)),
        "status": item.review_status,
        "notes": notes,
        "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
        "reviewed_by_id": str(item.reviewed_by_id) if item.reviewed_by_id else None,
        "reviewed_by_name": reviewer.name if reviewer else None,
        "reviewed_by_email": reviewer.email if reviewer else None,
    }


def _label_scores(scores, label_id):
    return [score for score in scores if str(score.label_id) == str(label_id)]


def _label_export_value(scores, label_id, kind):
    label_scores = _label_scores(scores, label_id)
    if kind == "annotation":
        return [_serialize_score_for_export(score) for score in label_scores]

    value_getters = {
        "value": lambda score: canonical_score_value(score.label, score.value),
        "notes": lambda score: score.notes,
        "annotator_id": lambda score: (
            str(score.annotator_id) if score.annotator_id else None
        ),
        "annotator_name": _score_annotator_name,
        "annotator_email": _score_annotator_email,
        "score_source": lambda score: score.score_source,
        "created_at": _score_created_at,
        "updated_at": _score_updated_at,
    }
    getter = value_getters.get(kind)
    if getter is None:
        return ""
    return _single_or_list([getter(score) for score in label_scores])


def _label_slot_export_value(scores, label_id, slot, kind):
    label_scores = _label_scores(scores, label_id)
    index = max(int(slot or 1) - 1, 0)
    if index >= len(label_scores):
        return ""

    score = label_scores[index]
    if kind == "annotation":
        return _serialize_score_for_export(score)
    return _label_export_value([score], label_id, kind)


def _annotation_metrics_for_scores(scores):
    metrics = {}
    for score in scores:
        if not score.label:
            continue
        metrics.setdefault(score.label.name, []).append(
            _serialize_score_for_export(score)
        )
    return {
        label_name: entries[0] if len(entries) == 1 else entries
        for label_name, entries in metrics.items()
    }


def _eval_metric_key(log):
    if log.custom_eval_config_id and getattr(log.custom_eval_config, "name", None):
        return log.custom_eval_config.name
    return log.eval_type_id or log.eval_id or str(log.id)


def _serialize_eval_log(log):
    return {
        "score": eval_output_value(log),
        "explanation": log.results_explanation or log.eval_explanation,
        "tags": log.results_tags or log.eval_tags,
        "error": log.error,
        "error_message": log.error_message if log.error else None,
        "created_at": log.created_at.isoformat() if log.created_at else None,
    }


# Item ids keyed by owner (project id, organization id), then by span or trace id.
_ItemIdsByOwner = dict[tuple[uuid.UUID, uuid.UUID], dict[str, list[object]]]


def _eval_metrics_for_queue_items(
    items, *, ch_cache=None, organization=None, workspace=None
):
    from collections import defaultdict

    from accounts.models.workspace import Workspace
    from model_hub.utils.annotation_queue_helpers import project_accessible_in_scope

    if not items:
        return {}

    metrics_by_item = {item.id: {} for item in items}

    pinned_project_ids = {
        item.project_id
        for item in items
        if item.project_id
        and (
            (
                item.source_type == QueueItemSourceType.OBSERVATION_SPAN.value
                and item.observation_span_id
            )
            or (item.source_type == QueueItemSourceType.TRACE.value and item.trace_id)
        )
    }
    live_projects: dict[object, object] = {}
    workspaces_by_id: dict[object, object] = {}
    if pinned_project_ids:
        uncached_project_ids: set[object] = set()
        for item in items:
            pid = item.project_id
            if pid not in pinned_project_ids or pid in live_projects:
                continue
            fields_cache = getattr(getattr(item, "_state", None), "fields_cache", None)
            if isinstance(fields_cache, dict) and "project" in fields_cache:
                cached = fields_cache["project"]
                if cached is not None and not getattr(cached, "deleted", False):
                    live_projects[pid] = cached
            else:
                uncached_project_ids.add(pid)
        missing_project_ids = uncached_project_ids - set(live_projects)
        if missing_project_ids:
            live_project_rows = Project.no_workspace_objects.filter(
                id__in=missing_project_ids, deleted=False
            ).select_related("workspace")
            for project in live_project_rows:
                live_projects[project.id] = project
        if workspace is not None:
            workspaces_by_id[workspace.pk] = workspace
        missing_ws_ids = {
            ws_id
            for item in items
            if item.project_id in pinned_project_ids
            and (ws_id := getattr(item, "workspace_id", None)) is not None
            and ws_id not in workspaces_by_id
        }
        if missing_ws_ids:
            for ws in Workspace.no_workspace_objects.filter(
                id__in=missing_ws_ids, deleted=False
            ):
                workspaces_by_id[ws.pk] = ws

    def _pin_accessible(item):
        project = live_projects.get(item.project_id)
        if project is None:
            return False
        item_ws_id = getattr(item, "workspace_id", None)
        item_ws = None
        if item_ws_id is not None:
            item_ws = workspaces_by_id.get(item_ws_id)
            if item_ws is None:
                return False
        if not project_accessible_in_scope(
            project, organization_id=item.organization_id, workspace=item_ws
        ):
            return False
        if organization is not None or workspace is not None:
            caller_org_id = (
                organization.pk
                if organization is not None
                else getattr(workspace, "organization_id", None) or item.organization_id
            )
            if not project_accessible_in_scope(
                project, organization_id=caller_org_id, workspace=workspace
            ):
                return False
        return True

    # Span and trace items are grouped by owner (project, organization). A
    # result is attached only to an item of the owner that holds it, so each
    # owner is one query and a span or trace id shared across owners never
    # crosses them. An item with no project or a revoked project pin has no
    # owner evidence.
    span_item_ids_by_owner: _ItemIdsByOwner = defaultdict(lambda: defaultdict(list))
    trace_item_ids_by_owner: _ItemIdsByOwner = defaultdict(lambda: defaultdict(list))
    expected_trace_by_item: dict[object, str] = {}
    ch_verified_items: set[object] = set()
    for item in items:
        owner = (item.project_id, item.organization_id)
        if (
            item.source_type == QueueItemSourceType.OBSERVATION_SPAN.value
            and item.observation_span_id
        ):
            if item.project_id and _pin_accessible(item):
                if ch_cache is not None:
                    ch_span = ch_cache.span(item.observation_span_id)
                    if ch_span is not None:
                        span_pid = str(getattr(ch_span, "project_id", ""))
                        if span_pid != str(item.project_id):
                            continue
                        ch_verified_items.add(item.id)
                        ch_trace_id = getattr(ch_span, "trace_id", None)
                        if ch_trace_id:
                            expected_trace_by_item[item.id] = str(ch_trace_id)
                span_item_ids_by_owner[owner][str(item.observation_span_id)].append(
                    item.id
                )
        elif item.source_type == QueueItemSourceType.TRACE.value and item.trace_id:
            if item.project_id and _pin_accessible(item):
                if ch_cache is not None:
                    ch_root = ch_cache.trace_root(item.trace_id)
                    if ch_root is not None:
                        root_pid = str(getattr(ch_root, "project_id", ""))
                        if root_pid != str(item.project_id):
                            continue
                        ch_verified_items.add(item.id)
                        expected_trace_by_item[item.id] = str(item.trace_id)
                trace_item_ids_by_owner[owner][str(item.trace_id)].append(item.id)
        elif (
            item.source_type == QueueItemSourceType.CALL_EXECUTION.value
            and item.call_execution_id
            and source_belongs_to_item_organization(item, item.call_execution)
        ):
            metrics_by_item[item.id] = eval_metrics_from_call_execution(
                item.call_execution
            )

    seen_by_item = {item.id: set() for item in items}
    owners = set(span_item_ids_by_owner) | set(trace_item_ids_by_owner)
    for owner in owners:
        project_id, org_id = owner
        span_item_ids = span_item_ids_by_owner.get(owner, {})
        trace_item_ids = trace_item_ids_by_owner.get(owner, {})
        eval_filter = Q()
        if span_item_ids:
            eval_filter |= Q(observation_span_id__in=list(span_item_ids))
        if trace_item_ids:
            eval_filter |= Q(trace_id__in=list(trace_item_ids))

        # A result is owned by the item's project and organization through its
        # eval config or, with no eval config, through the live Trace row its
        # own trace id names. That is a subquery on the result's trace id, not
        # a join through the trace relation, which would drop a config-backed
        # result whose trace has no Trace row.
        owned_trace_ids = Trace.no_workspace_objects.using("default").filter(
            project_id=project_id,
            project__organization_id=org_id,
        )
        owned_by = Q(
            custom_eval_config__project_id=project_id,
            custom_eval_config__project__organization_id=org_id,
        ) | Q(
            custom_eval_config__isnull=True,
            trace_id__in=owned_trace_ids.values("id"),
        )
        eval_logs = list(
            EvalLogger.objects.using("default")
            .filter(owned_by, eval_filter, deleted=False)
            .select_related("custom_eval_config")
            .order_by("created_at")
        )
        config_trace_uuids: set[uuid.UUID] = set()
        for log in eval_logs:
            if log.custom_eval_config_id is not None and log.trace_id:
                try:
                    config_trace_uuids.add(uuid.UUID(str(log.trace_id)))
                except (TypeError, ValueError, AttributeError):
                    pass
        trace_owners: dict[str, tuple[object, object]] = {}
        if config_trace_uuids:
            for tid, t_proj_id, t_org_id in (
                Trace.no_workspace_objects.using("default")
                .filter(id__in=config_trace_uuids)
                .values_list("id", "project_id", "project__organization_id")
            ):
                trace_owners[str(tid)] = (t_proj_id, t_org_id)

        for log in eval_logs:
            log_trace_id = str(log.trace_id) if log.trace_id else ""
            if log.custom_eval_config_id is not None and log_trace_id:
                pg_owner = trace_owners.get(log_trace_id)
                if pg_owner is not None and pg_owner != owner:
                    continue

            matched_item_ids: list[object] = []
            if log.observation_span_id:
                matched_item_ids.extend(
                    span_item_ids.get(str(log.observation_span_id), [])
                )
            if log.trace_id:
                matched_item_ids.extend(trace_item_ids.get(str(log.trace_id), []))

            for item_id in matched_item_ids:
                if log.custom_eval_config_id is not None:
                    expected_trace = expected_trace_by_item.get(item_id)
                    if (
                        expected_trace
                        and log_trace_id
                        and log_trace_id != expected_trace
                    ):
                        continue
                    pg_confirmed = (
                        bool(log_trace_id) and trace_owners.get(log_trace_id) == owner
                    )
                    if (
                        ch_cache is not None
                        and item_id not in ch_verified_items
                        and not pg_confirmed
                    ):
                        continue
                if log.id in seen_by_item[item_id]:
                    continue
                seen_by_item[item_id].add(log.id)
                key = _eval_metric_key(log)
                metrics_by_item[item_id].setdefault(key, []).append(
                    _serialize_eval_log(log)
                )

    return metrics_by_item


def _eval_metrics_export_value(metrics_by_key):
    return {
        key: entries[0] if len(entries) == 1 else entries
        for key, entries in metrics_by_key.items()
    }


def _eval_export_value(metrics_by_key, eval_key, kind):
    entries = metrics_by_key.get(eval_key, [])
    return _single_or_list([entry.get(kind) for entry in entries])


LABEL_TYPE_TO_DATA_TYPE = {
    AnnotationTypeChoices.NUMERIC.value: DataTypeChoices.FLOAT.value,
    AnnotationTypeChoices.TEXT.value: DataTypeChoices.TEXT.value,
    AnnotationTypeChoices.CATEGORICAL.value: DataTypeChoices.ARRAY.value,
    AnnotationTypeChoices.STAR.value: DataTypeChoices.FLOAT.value,
    AnnotationTypeChoices.THUMBS_UP_DOWN.value: DataTypeChoices.TEXT.value,
}


def _unique_export_column_name(name, used):
    base = (name or "column").strip() or "column"
    candidate = base
    suffix = 2
    while candidate.lower() in used:
        candidate = f"{base} {suffix}"
        suffix += 1
    used.add(candidate.lower())
    return candidate


def _export_field(
    field_id,
    label,
    column,
    data_type=DataTypeChoices.TEXT.value,
    group="Source",
    default=False,
    *,
    path=None,
    kind=None,
    label_id=None,
    eval_key=None,
    slot=None,
    source_type=None,
    expand_fields=None,
):
    field = {
        "id": field_id,
        "label": label,
        "column": column,
        "data_type": data_type,
        "group": group,
        "default": default,
    }
    if path:
        field["path"] = path
    if kind:
        field["kind"] = kind
    if label_id:
        field["label_id"] = str(label_id)
    if eval_key:
        field["eval_key"] = eval_key
    if slot:
        field["slot"] = int(slot)
    if source_type:
        field["source_type"] = source_type
    if expand_fields:
        field["expand_fields"] = expand_fields
    return field


def _base_export_field_defs():
    return [
        _export_field("source_type", "Source type", "source_type", default=True),
        _export_field("source_id", "Source ID", "source_id", default=True),
        _export_field(
            "source_name", "Source name", "source_name", default=True, path="name"
        ),
        _export_field(
            "source_status",
            "Source status",
            "source_status",
            default=True,
            path="status",
        ),
        _export_field(
            "project_id", "Project ID", "project_id", default=True, path="project_id"
        ),
        _export_field(
            "item_status",
            "Queue item status",
            "item_status",
            group="Queue item",
            default=True,
        ),
        _export_field(
            "item_order",
            "Queue item order",
            "item_order",
            DataTypeChoices.INTEGER.value,
            "Queue item",
            True,
        ),
        _export_field(
            "queue_requires_review",
            "Requires review",
            "requires_review",
            DataTypeChoices.BOOLEAN.value,
            "Review",
            True,
        ),
        _export_field(
            "review_status",
            "Review status",
            "review_status",
            group="Review",
            default=True,
        ),
        _export_field(
            "reviewed_by_name",
            "Reviewer name",
            "reviewer_name",
            group="Review",
            default=True,
        ),
        _export_field(
            "reviewed_by_email",
            "Reviewer email",
            "reviewer_email",
            group="Review",
            default=True,
        ),
        _export_field(
            "reviewed_by_id",
            "Reviewer ID",
            "reviewer_id",
            group="Review",
            default=True,
        ),
        _export_field(
            "reviewed_at",
            "Reviewed at",
            "reviewed_at",
            DataTypeChoices.DATETIME.value,
            "Review",
            True,
        ),
        _export_field(
            "review_notes",
            "Review notes",
            "review_notes",
            group="Review",
            default=True,
        ),
        _export_field("input", "Input", "input", default=True),
        _export_field("output", "Output", "output", default=True),
        _export_field(
            "latency_ms",
            "Latency (ms)",
            "latency_ms",
            DataTypeChoices.FLOAT.value,
            "Metrics",
            True,
        ),
        _export_field(
            "response_time_ms",
            "Response time (ms)",
            "response_time_ms",
            DataTypeChoices.FLOAT.value,
            "Metrics",
            True,
        ),
        _export_field(
            "duration_seconds",
            "Duration (seconds)",
            "duration_seconds",
            DataTypeChoices.FLOAT.value,
            "Metrics",
            True,
        ),
        _export_field(
            "eval_metrics",
            "Eval metrics",
            "eval_metrics",
            DataTypeChoices.JSON.value,
            "Evals",
            True,
            kind="eval_metrics",
        ),
        _export_field(
            "annotation_metrics",
            "Annotation metrics",
            "annotation_metrics",
            DataTypeChoices.JSON.value,
            "Annotations",
            True,
            kind="annotation_metrics",
        ),
        _export_field(
            "item_notes",
            "Item notes",
            "item_notes",
            group="Annotations",
            default=True,
        ),
        _export_field("trace_id", "Trace ID", "trace_id", path="trace_id"),
        _export_field("span_id", "Span ID", "span_id", path="span_id"),
        _export_field("call_id", "Call ID", "call_id", path="call_id"),
        _export_field("session_id", "Session ID", "session_id", path="session_id"),
        _export_field(
            "project_source", "Project source", "project_source", path="project_source"
        ),
        _export_field(
            "observation_type", "Span type", "observation_type", path="observation_type"
        ),
        _export_field("model", "Model", "model", path="model"),
        _export_field("provider", "Provider", "provider", path="provider"),
        _export_field(
            "cost", "Cost", "cost", DataTypeChoices.FLOAT.value, "Metrics", path="cost"
        ),
        _export_field(
            "prompt_tokens",
            "Prompt tokens",
            "prompt_tokens",
            DataTypeChoices.INTEGER.value,
            "Metrics",
            path="prompt_tokens",
        ),
        _export_field(
            "completion_tokens",
            "Completion tokens",
            "completion_tokens",
            DataTypeChoices.INTEGER.value,
            "Metrics",
            path="completion_tokens",
        ),
        _export_field(
            "total_tokens",
            "Total tokens",
            "total_tokens",
            DataTypeChoices.INTEGER.value,
            "Metrics",
            path="total_tokens",
        ),
        _export_field(
            "start_time",
            "Start time",
            "start_time",
            DataTypeChoices.DATETIME.value,
            "Source",
            path="start_time",
        ),
        _export_field(
            "end_time",
            "End time",
            "end_time",
            DataTypeChoices.DATETIME.value,
            "Source",
            path="end_time",
        ),
        _export_field(
            "created_at",
            "Source created at",
            "source_created_at",
            DataTypeChoices.DATETIME.value,
            "Source",
            path="created_at",
        ),
        _export_field(
            "call_type", "Call type", "call_type", group="Voice", path="call_type"
        ),
        _export_field(
            "phone_number",
            "Phone number",
            "phone_number",
            group="Voice",
            path="phone_number",
        ),
        _export_field(
            "customer_number",
            "Customer number",
            "customer_number",
            group="Voice",
            path="customer_number",
        ),
        _export_field(
            "ended_reason",
            "Ended reason",
            "ended_reason",
            group="Voice",
            path="ended_reason",
        ),
        _export_field(
            "message_count",
            "Message count",
            "message_count",
            DataTypeChoices.INTEGER.value,
            "Voice",
            path="message_count",
        ),
        _export_field(
            "user_wpm",
            "User WPM",
            "user_wpm",
            DataTypeChoices.FLOAT.value,
            "Voice",
            path="user_wpm",
        ),
        _export_field(
            "agent_wpm",
            "Agent WPM",
            "agent_wpm",
            DataTypeChoices.FLOAT.value,
            "Voice",
            path="agent_wpm",
        ),
        _export_field(
            "talk_ratio",
            "Talk ratio",
            "talk_ratio",
            DataTypeChoices.FLOAT.value,
            "Voice",
            path="talk_ratio",
        ),
        _export_field(
            "call_summary",
            "Call summary",
            "call_summary",
            group="Voice",
            path="call_summary",
        ),
    ]


# The fields of a single item that mean the same for a pair. Every other one
# describes one source, and a pair has two.
_PAIRWISE_ITEM_EXPORT_FIELD_IDS = frozenset(
    {
        "source_type",
        "item_status",
        "item_order",
        "queue_requires_review",
        "review_status",
        "reviewed_by_name",
        "reviewed_by_email",
        "reviewed_by_id",
        "reviewed_at",
        "review_notes",
        "annotation_metrics",
        "item_notes",
    }
)


def _pairwise_export_field_defs():
    fields = [
        field
        for field in _base_export_field_defs()
        if field["id"] in _PAIRWISE_ITEM_EXPORT_FIELD_IDS
    ]
    for side, letter in zip(PAIRWISE_SIDES, ("A", "B"), strict=True):
        for key, text, kind in (
            ("source_type", "type", None),
            ("source_id", "ID", None),
            ("name", "name", None),
            ("input", "input", "pair_input"),
            ("output", "output", "pair_output"),
        ):
            fields.append(
                _export_field(
                    f"{side}.{key}",
                    f"Source {letter} {text}",
                    f"{side}_{text.lower()}",
                    default=True,
                    path=side if kind else f"{side}.{key}",
                    kind=kind,
                )
            )
    for choice in ("A", "B", "tie"):
        fields.append(
            _export_field(
                f"pairwise_votes_{choice.lower()}",
                f"Votes for {choice}",
                f"votes_{choice.lower()}",
                DataTypeChoices.INTEGER.value,
                "Annotations",
                True,
                kind=f"pair_votes:{choice}",
            )
        )
    return fields


def _build_annotation_queue_export_fields(
    queue,
    sample_items=None,
    recording_gate=None,
    *,
    organization=None,
    workspace=None,
    ch_cache=None,
):
    if organization is None:
        organization = queue.organization
    if workspace is None:
        workspace = queue.workspace
    fields = []
    used_columns = set()
    pairwise = is_pairwise_queue(queue)

    for field in (
        _pairwise_export_field_defs() if pairwise else _base_export_field_defs()
    ):
        field = dict(field)
        field["column"] = _unique_export_column_name(field["column"], used_columns)
        fields.append(field)

    if sample_items is None:
        # Tracer sources (trace / observation_span / trace_session) resolve
        # CH-native via CollectorSourceCache below — no PG select_related on them
        # (a join to the dropped tracer tables would 500). dataset_row /
        # prototype_run / call_execution stay PG-backed.
        sample_items = (
            QueueItem.objects.filter(queue=queue, deleted=False)
            .select_related(
                "organization",
                "workspace",
                "project",
                "dataset_row",
                "prototype_run",
                "call_execution__test_execution__run_test__organization",
            )
            .prefetch_related(*_queue_item_export_prefetches())
            .order_by("order", "created_at")[:100]
        )
    sample_items = list(sample_items)

    labels = list(
        queue.queue_labels.filter(deleted=False)
        .select_related("label")
        .order_by("order", "created_at")
    )
    label_ids = [queue_label.label_id for queue_label in labels if queue_label.label_id]
    scores_by_item = _scores_for_queue_items(sample_items, label_ids)
    if pairwise:
        # The vote takes the place of the labels, which a pairwise queue lacks.
        labels = [
            SimpleNamespace(
                label_id=PAIRWISE_CHOICE_LABEL.id, label=PAIRWISE_CHOICE_LABEL
            )
        ]
        label_ids = [PAIRWISE_CHOICE_LABEL.id]
    slot_counts_by_label = {
        str(label_id): max(int(queue.annotations_required or 1), 1)
        for label_id in label_ids
    }
    for item_scores in scores_by_item.values():
        for label_id in label_ids:
            label_key = str(label_id)
            slot_counts_by_label[label_key] = max(
                slot_counts_by_label.get(label_key, 1),
                len(_label_scores(item_scores, label_id)),
            )

    for queue_label in labels:
        label = queue_label.label
        if not label:
            continue
        value_column = _unique_export_column_name(f"{label.name} values", used_columns)
        fields.append(
            _export_field(
                f"label:{label.id}:value",
                f"{label.name} all scores",
                value_column,
                LABEL_TYPE_TO_DATA_TYPE.get(label.type, DataTypeChoices.TEXT.value),
                "Annotations",
                False,
                kind="value",
                label_id=label.id,
            )
        )
        label_fanout_fields = [
            ("notes", f"{label.name} notes", DataTypeChoices.TEXT.value),
            ("annotator_id", f"{label.name} annotator ID", DataTypeChoices.TEXT.value),
            ("annotator_name", f"{label.name} annotator", DataTypeChoices.TEXT.value),
            (
                "annotator_email",
                f"{label.name} annotator email",
                DataTypeChoices.TEXT.value,
            ),
            ("score_source", f"{label.name} score source", DataTypeChoices.TEXT.value),
            (
                "created_at",
                f"{label.name} annotated at",
                DataTypeChoices.DATETIME.value,
            ),
            (
                "annotation",
                f"{label.name} annotation record",
                DataTypeChoices.JSON.value,
            ),
        ]
        for kind, label_text, data_type in label_fanout_fields:
            fields.append(
                _export_field(
                    f"label:{label.id}:{kind}",
                    label_text,
                    _unique_export_column_name(label_text, used_columns),
                    data_type,
                    "Annotations",
                    False,
                    kind=kind,
                    label_id=label.id,
                )
            )
        slot_field_ids = []
        for slot in range(1, slot_counts_by_label.get(str(label.id), 1) + 1):
            for kind, slot_label, explicit_data_type in ANNOTATION_SLOT_FIELDS:
                data_type = explicit_data_type or LABEL_TYPE_TO_DATA_TYPE.get(
                    label.type, DataTypeChoices.TEXT.value
                )
                label_text = f"{label.name} annotation {slot} {slot_label}"
                field_id = f"label:{label.id}:slot:{slot}:{kind}"
                slot_field_ids.append(field_id)
                fields.append(
                    _export_field(
                        field_id,
                        label_text,
                        _unique_export_column_name(label_text, used_columns),
                        data_type,
                        "Annotations",
                        True,
                        kind=kind,
                        label_id=label.id,
                        slot=slot,
                    )
                )
        if slot_field_ids:
            fields.append(
                _export_field(
                    f"label:{label.id}:annotation_columns",
                    f"{label.name} annotation columns",
                    f"{label.name} annotation columns",
                    DataTypeChoices.JSON.value,
                    "Annotations",
                    False,
                    kind="annotation_bundle",
                    label_id=label.id,
                    expand_fields=slot_field_ids,
                )
            )

    attribute_roots = (
        "fields",
        "metadata",
        "span_attributes",
        "resource_attributes",
        "eval_attributes",
        "call_metadata",
        "provider_call_data",
        "monitor_call_data",
        "analysis_data",
        "evaluation_data",
        "customer_latency_metrics",
    )
    if ch_cache is None:
        ch_cache = CollectorSourceCache.for_items(
            sample_items, organization=organization, workspace=workspace
        )
    # The samples only name the attribute paths: an item whose recording verdict
    # is not reached is read withheld, so the field list is still built.
    if recording_gate is None:
        recording_gate = SourceRecordingGate(unavailable="withhold")
        # The samples' traces are read once for the samples, not per sample.
        recording_gate.prime(sample_items, ch_cache)
    sample_contents = [
        (
            item,
            resolve_source_content(
                item, ch_cache=ch_cache, recording_gate=recording_gate
            ),
        )
        for item in sample_items
    ]
    source_types = {
        content.get("type") or item.source_type
        for item, content in sample_contents
        if content.get("type") or item.source_type
    }
    has_multiple_source_types = len(source_types) > 1
    seen_attr_ids = set()
    for item, content in sample_contents:
        source_type = content.get("type") or item.source_type
        # A pair holds the attributes of its two sources, each under its side.
        roots = (
            [
                (f"{side}.{root}", (content.get(side) or {}).get(root))
                for side in PAIRWISE_SIDES
                for root in attribute_roots
            ]
            if item.source_type == PAIRWISE_SOURCE_TYPE
            else [(root, content.get(root)) for root in attribute_roots]
        )
        for root, root_value in roots:
            for path, value in _flatten_export_attributes(root_value, root):
                field_id = (
                    f"attr:{source_type}:{path}"
                    if has_multiple_source_types
                    else f"attr:{path}"
                )
                if field_id in seen_attr_ids:
                    continue
                seen_attr_ids.add(field_id)
                fields.append(
                    {
                        "id": field_id,
                        "label": path.replace("_", " "),
                        "column": _unique_export_column_name(path, used_columns),
                        "data_type": _infer_dataset_type(value),
                        "group": (
                            f"From {_source_export_label(source_type)}"
                            if has_multiple_source_types
                            else "Attributes"
                        ),
                        "default": False,
                        "path": path,
                        **(
                            {"source_type": source_type}
                            if has_multiple_source_types
                            else {}
                        ),
                    }
                )

    eval_metrics_by_item = _eval_metrics_for_queue_items(
        sample_items,
        ch_cache=ch_cache,
        organization=organization,
        workspace=workspace,
    )
    seen_eval_ids = set()
    for metrics_by_key in eval_metrics_by_item.values():
        for eval_key, entries in metrics_by_key.items():
            if not entries:
                continue
            first_score = next(
                (
                    entry.get("score")
                    for entry in entries
                    if entry.get("score") is not None
                ),
                None,
            )
            eval_field_defs = [
                ("score", f"{eval_key} eval score", _infer_dataset_type(first_score)),
                (
                    "explanation",
                    f"{eval_key} eval explanation",
                    DataTypeChoices.JSON.value,
                ),
                ("error", f"{eval_key} eval error", DataTypeChoices.BOOLEAN.value),
            ]
            for kind, label_text, data_type in eval_field_defs:
                field_id = f"eval:{eval_key}:{kind}"
                if field_id in seen_eval_ids:
                    continue
                seen_eval_ids.add(field_id)
                fields.append(
                    _export_field(
                        field_id,
                        label_text,
                        _unique_export_column_name(label_text, used_columns),
                        data_type,
                        "Evals",
                        False,
                        kind=kind,
                        eval_key=eval_key,
                    )
                )

    return {
        "fields": fields,
        "default_mapping": [
            {
                "field": field["id"],
                "column": field["column"],
                "enabled": True,
            }
            for field in fields
            if field.get("default")
        ],
    }


def _infer_attribute_field_data_type(
    field_id, sample_items, ch_cache=None, recording_gate=None
):
    source_type, path = _parse_attribute_field_id(field_id)
    if not path:
        return DataTypeChoices.TEXT.value

    if recording_gate is None:
        recording_gate = SourceRecordingGate(unavailable="withhold")
    for item in sample_items or []:
        if source_type and item.source_type != source_type:
            continue
        value = _nested_get(
            resolve_source_content(
                item, ch_cache=ch_cache, recording_gate=recording_gate
            ),
            path,
        )
        if value not in (None, ""):
            return _infer_dataset_type(value)
    return DataTypeChoices.TEXT.value


def _custom_attribute_export_field(
    field_id, sample_items=None, ch_cache=None, recording_gate=None
):
    if not field_id.startswith("attr:"):
        return None
    source_type, path = _parse_attribute_field_id(field_id)
    if not path:
        return None
    return _export_field(
        field_id,
        path.replace("_", " "),
        path,
        _infer_attribute_field_data_type(
            field_id, sample_items, ch_cache=ch_cache, recording_gate=recording_gate
        ),
        f"From {_source_export_label(source_type)}" if source_type else "Attributes",
        False,
        path=path,
        source_type=source_type,
    )


def _export_column_source(field_def):
    if field_def["id"].startswith("label:"):
        return SourceChoices.ANNOTATION_LABEL.value
    if field_def["id"].startswith("eval:") or field_def["id"] == "eval_metrics":
        return SourceChoices.EVALUATION.value
    return SourceChoices.OTHERS.value


def _resolve_export_field_value(item, content, runtime, mapping):
    field_id = mapping["field"]
    field_def = mapping.get("field_def") or {}
    if field_id == "source_type":
        return item.source_type or ""
    if field_id == "source_id":
        return _source_id_for_queue_item(item)
    if field_id == "item_status":
        return item.status
    if field_id == "item_order":
        return item.order
    if field_id == "input":
        return runtime["input_value"]
    if field_id == "output":
        return runtime["output_value"]
    if field_id == "latency_ms":
        return _first_existing(content, "latency_ms", "latency")
    if field_id == "response_time_ms":
        return content.get("response_time_ms")
    if field_id == "duration_seconds":
        return content.get("duration_seconds")
    if field_id == "item_notes":
        return runtime["item_notes"]
    if field_id == "review_notes":
        return runtime["review_notes"]
    if field_id == "queue_requires_review":
        return bool(getattr(item.queue, "requires_review", False))
    if field_id == "review_status":
        return item.review_status or ""
    if field_id == "reviewed_by_name":
        reviewer = getattr(item, "reviewed_by", None)
        return reviewer.name if reviewer else ""
    if field_id == "reviewed_by_email":
        reviewer = getattr(item, "reviewed_by", None)
        return reviewer.email if reviewer else ""
    if field_id == "reviewed_by_id":
        return str(item.reviewed_by_id) if item.reviewed_by_id else ""
    if field_id == "reviewed_at":
        return item.reviewed_at
    if field_id == "annotation_metrics":
        return _annotation_metrics_for_scores(runtime["scores"])
    if field_id == "eval_metrics":
        return _eval_metrics_export_value(runtime["eval_metrics"])
    if field_id.startswith("label:"):
        if field_def.get("slot"):
            return _label_slot_export_value(
                runtime["scores"],
                field_def.get("label_id"),
                field_def.get("slot"),
                field_def.get("kind"),
            )
        return _label_export_value(
            runtime["scores"], field_def.get("label_id"), field_def.get("kind")
        )
    if field_id.startswith("eval:"):
        return _eval_export_value(
            runtime["eval_metrics"], field_def.get("eval_key"), field_def.get("kind")
        )
    if field_id.startswith("attr:"):
        source_type = field_def.get("source_type")
        if source_type and item.source_type != source_type:
            return ""
        path = field_def.get("path") or _parse_attribute_field_id(field_id)[1]
        return _nested_get(content, path)
    kind = field_def.get("kind") or ""
    if kind in ("pair_input", "pair_output"):
        pair_input, pair_output = _extract_input_output(
            content.get(field_def["path"]) or {}
        )
        return pair_input if kind == "pair_input" else pair_output
    if kind.startswith("pair_votes:"):
        choice = kind.removeprefix("pair_votes:")
        return sum(1 for vote in runtime["scores"] if vote.value == choice)
    if field_def.get("path"):
        return _nested_get(content, field_def["path"])
    return ""


# Dispatch table for filter-mode resolvers. Later phases (6, 8) extend this
# with ``trace_session`` / ``call_execution`` entries alongside their own
# sibling resolver functions in ``model_hub.services.bulk_selection``.
FILTER_MODE_RESOLVERS = {
    "trace": resolve_filtered_trace_ids,
    "observation_span": resolve_filtered_span_ids,
    "trace_session": resolve_filtered_session_ids,
    "call_execution": resolve_filtered_call_execution_ids,
}


def _is_queue_manager(queue, user):
    return AnnotatorRole.MANAGER.value in annotation_queue_effective_roles(queue, user)


def _should_scope_navigation_by_assignment(queue, user) -> bool:
    """Whether Next/Prev for ``user`` is limited to items assigned to them."""
    is_manager = _is_queue_manager(queue, user)
    has_assignments = _queue_has_any_item_assignments(queue.pk)
    if queue.auto_assign:
        return has_assignments and not is_manager
    return not is_manager or has_assignments


def _can_configure_queue(queue, request):
    """Org/workspace admins, or queue managers who can write to the workspace.

    Changing a queue's settings, labels or other members needs workspace write
    access too. Default queues give every active requester a manager row, so
    the role alone would let a workspace viewer change them.
    """
    user = request.user
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        return user.has_global_workspace_access(queue.organization)
    if not user.can_write_to_workspace(workspace):
        return False
    if (
        queue.workspace_id
        and queue.workspace_id != workspace.pk
        and not user.can_write_to_workspace(queue.workspace)
    ):
        return False
    return _is_queue_manager(queue, user)


def _can_pick_default_queue_labels(queue, request):
    """Workspace writers on a default queue may add or remove its labels.

    The inline "Add label" drawer edits the default queue of a project,
    dataset or agent. Joining an existing default queue only grants the
    annotator role, so without this a writer who did not create the queue
    could not pick its labels. This grants nothing else: archive, restore,
    delete, settings, rules and the required flag stay with queue managers.
    """
    if not getattr(queue, "is_default", False):
        return False
    user = request.user
    workspace = getattr(request, "workspace", None)
    if workspace is None or not user.can_write_to_workspace(workspace):
        return False
    if (
        queue.workspace_id
        and queue.workspace_id != workspace.pk
        and not user.can_write_to_workspace(queue.workspace)
    ):
        return False
    if not is_current_queue_scope_member(queue, user):
        return False
    return bool(annotation_queue_effective_roles(queue, user))


def _can_skip_on_default_queue(queue, request) -> bool:
    """Workspace writers (or org admins when no workspace resolves) may skip."""
    user = request.user
    workspace = getattr(request, "workspace", None) or queue.workspace
    if workspace is None:
        return bool(user.has_global_workspace_access(queue.organization))
    if not user.can_write_to_workspace(workspace):
        return False
    return not (
        queue.workspace_id
        and queue.workspace_id != workspace.pk
        and not user.can_write_to_workspace(queue.workspace)
    )


def _can_restore_default_queue(queue, request) -> bool:
    """Workspace writers bring an archived default queue back by using it.

    Opening "Add label" on the project, dataset or agent, or scoring one of
    its sources, restores the queue. The restore endpoint, archive, delete
    and settings stay with queue managers.
    """
    return bool(
        getattr(queue, "is_default", False)
        and is_current_queue_scope_member(queue, request.user)
        and _can_skip_on_default_queue(queue, request)
    )


def _has_queue_role(queue_id, user, *roles):
    normalized_roles = set(roles)
    if not normalized_roles:
        return False

    if AnnotationQueueAnnotator.objects.filter(
        annotation_queue_role_q(*roles),
        queue_id=queue_id,
        user=user,
        deleted=False,
    ).exists():
        return True

    queue = (
        AnnotationQueue.objects.select_related("organization", "workspace")
        .filter(pk=queue_id, deleted=False)
        .first()
    )
    return bool(
        normalized_roles.intersection(FULL_ACCESS_QUEUE_ROLES)
        and user_has_annotation_queue_admin_access(queue, user)
    )


def _has_explicit_queue_role(queue_id, user, *roles):
    if not roles:
        return False
    return AnnotationQueueAnnotator.objects.filter(
        annotation_queue_role_q(*roles),
        queue_id=queue_id,
        user=user,
        deleted=False,
    ).exists()


def _queue_member_ids(queue):
    """Ids of queue members who are still active in the queue's scope."""
    return {
        str(user_id)
        for user_id in active_queue_annotators(queue).values_list("user_id", flat=True)
    }


def _extract_mentioned_user_ids(comment):
    """Support rich-text mention payloads that embed ids as user:<uuid>."""
    return {match.group(1) for match in USER_MENTION_RE.finditer(comment or "")}


def _extract_mentioned_emails(comment):
    """Support typed @email mentions when the frontend did not send user ids."""
    return {
        match.group(1).strip().lower()
        for match in EMAIL_MENTION_RE.finditer(comment or "")
    }


def _split_mention_references(raw_mentions):
    mention_ids = set()
    mention_emails = set()

    for mention in raw_mentions:
        normalized = str(mention).strip()
        if not normalized:
            continue

        rich_match = USER_MENTION_RE.fullmatch(normalized)
        if rich_match:
            mention_ids.add(rich_match.group(1))
            continue

        try:
            mention_ids.add(str(uuid.UUID(normalized)))
            continue
        except (TypeError, ValueError):
            pass

        email = normalized[1:] if normalized.startswith("@") else normalized
        if EMAIL_ADDRESS_RE.fullmatch(email):
            mention_emails.add(email.lower())
            continue

        mention_ids.add(normalized)

    return mention_ids, mention_emails


def _queue_member_ids_from_emails(queue, emails):
    normalized_emails = {
        str(email).strip().lower() for email in emails if str(email).strip()
    }
    if not normalized_emails:
        return set()

    return {
        str(user_id)
        for user_id in active_queue_annotators(queue)
        .annotate(user_email_lower=Lower("user__email"))
        .filter(user_email_lower__in=normalized_emails)
        .values_list("user_id", flat=True)
    }


def _queue_members_from_ids(queue, user_ids):
    if not user_ids:
        return []

    member_ids = _queue_member_ids(queue)
    normalized_ids = []
    seen = set()
    for user_id in user_ids:
        try:
            normalized = str(uuid.UUID(str(user_id)))
        except (TypeError, ValueError):
            raise ValueError("Invalid mentioned user.") from None
        if normalized not in member_ids:
            raise ValueError("Mentioned users must be members of this queue.")
        if normalized not in seen:
            normalized_ids.append(normalized)
            seen.add(normalized)
        if len(normalized_ids) > MAX_MENTIONED_USERS_PER_COMMENT:
            raise ValueError(
                f"At most {MAX_MENTIONED_USERS_PER_COMMENT} users can be mentioned."
            )

    users_by_id = {
        str(user.id): user for user in User.objects.filter(id__in=normalized_ids)
    }
    return [
        users_by_id[user_id] for user_id in normalized_ids if user_id in users_by_id
    ]


def _queue_active_member_user_ids(queue, user_ids):
    """Return the ids in ``user_ids`` that are active members of the queue's
    organization and, for a workspace-scoped queue, of its workspace, with
    organization Admins/Owners counted through their global workspace access.

    Same rule as ``annotation_queue_scope_users``, which ``/assign`` and the
    other queue-member paths use too.
    """
    if not user_ids:
        return set()
    users = annotation_queue_scope_users(queue).filter(id__in=user_ids)
    return {str(user_id) for user_id in users.values_list("id", flat=True)}


def _queue_item_user_fields_error(queue, data):
    """Return an error message when ``data`` sets a queue-item user field to
    someone who is not an active member of the queue, else ``None``.

    Runs before the serializer resolves the ids, so a malformed id, an unknown
    id and a user of another organization all get the same message. Null or
    blank values still clear the field.
    """
    if not isinstance(data, Mapping):
        return None
    requested = set()
    for field in QUEUE_ITEM_USER_FIELDS:
        value = data.get(field)
        if value is None or value == "":
            continue
        try:
            requested.add(str(uuid.UUID(str(value))))
        except (TypeError, ValueError, AttributeError):
            return QUEUE_ITEM_USER_NOT_MEMBER
    if requested - _queue_active_member_user_ids(queue, requested):
        return QUEUE_ITEM_USER_NOT_MEMBER
    return None


def _restore_archived_default_queue(queue):
    """Un-soft-delete a previously archived default queue and reset its
    automation rules so they don't all fire at once on first scheduler tick.

    A queue can be archived (soft-deleted) by a user clicking "Delete" in
    the UI. Default queue identity is per-scope, so when the user lands
    back on the project/dataset/agent's annotation page we restore the
    archived queue rather than create a new sibling. Rules + items + label
    bindings come back too — that's the whole point.

    Edge case the cadence-reset addresses: if the queue was archived for
    a long time, every attached rule's ``last_triggered_at`` is now stale
    enough that the scheduler thinks they're all immediately due — leading
    to a flood of evaluations on the first tick after restore. Bumping
    ``last_triggered_at`` to "now" defers them by their normal cadence
    (hourly/daily/etc) so the user sees a smooth ramp-back-up.
    """
    from django.utils import timezone as tz

    from model_hub.models.annotation_queues import AutomationRule

    queue.deleted = False
    queue.deleted_at = None
    queue.save(update_fields=["deleted", "deleted_at", "updated_at"])

    AutomationRule.objects.filter(queue=queue, deleted=False).update(
        last_triggered_at=tz.now()
    )


# Cap the rows per INSERT / UPDATE round-trip so a large add (thousands of items) can't
# build one oversized statement — the FE already chunks add-items requests at 500.
_BULK_ADD_BATCH_SIZE = settings.ANNOTATION_QUEUE_DEADLINE_BULK_BATCH_SIZE


def _finalize_bulk_add(queue, items_to_create, *, deadline=None):
    """Bulk-create QueueItems, run auto-assign, flip queue status if needed.

    Shared by both the enumerated ``items`` branch and the filter-mode
    ``selection`` branch of the ``add-items`` action. Keeping the
    post-create logic in one place prevents auto-assign semantics from
    drifting between the two paths.

    Returns (added_count, new_queue_status).
    """
    from django.db import transaction

    created = []
    if items_to_create:
        with transaction.atomic():
            if deadline is None:
                created = QueueItem.objects.bulk_create(
                    items_to_create, batch_size=_BULK_ADD_BATCH_SIZE
                )
            else:
                # Resetting the PostgreSQL timeout happens in the outer execute
                # wrapper for every INSERT. Chunk explicitly so Python work and
                # each database round-trip receive a fresh remaining-wall check.
                for start in range(0, len(items_to_create), _BULK_ADD_BATCH_SIZE):
                    _add_items_deadline_checkpoint(deadline)
                    created.extend(
                        QueueItem.objects.bulk_create(
                            items_to_create[start : start + _BULK_ADD_BATCH_SIZE],
                            batch_size=_BULK_ADD_BATCH_SIZE,
                        )
                    )
                _add_items_deadline_checkpoint(deadline)

    # Auto-assign: when auto_assign is True, assign all items to all annotators
    # (each item gets no specific assigned_to — all members can work on any
    # item). When using round-robin/load-balanced strategy, distribute items.
    if created and queue.assignment_strategy != "manual":
        _add_items_deadline_checkpoint(deadline)
        if deadline is None:
            auto_assign_items(queue, created)
        else:
            auto_assign_items(
                queue,
                created,
                deadline_check=lambda: _add_items_deadline_checkpoint(deadline),
            )
        _add_items_deadline_checkpoint(deadline)
        if deadline is None:
            QueueItem.objects.bulk_update(
                created, ["assigned_to"], batch_size=_BULK_ADD_BATCH_SIZE
            )
        else:
            for start in range(0, len(created), _BULK_ADD_BATCH_SIZE):
                _add_items_deadline_checkpoint(deadline)
                QueueItem.objects.bulk_update(
                    created[start : start + _BULK_ADD_BATCH_SIZE],
                    ["assigned_to"],
                    batch_size=_BULK_ADD_BATCH_SIZE,
                )
        _add_items_deadline_checkpoint(deadline)
    elif created and queue.auto_assign:
        _add_items_deadline_checkpoint(deadline)
        if deadline is None:
            assign_items_to_all_annotators(queue, created)
        else:
            assign_items_to_all_annotators(
                queue,
                created,
                deadline_check=lambda: _add_items_deadline_checkpoint(deadline),
            )
        _add_items_deadline_checkpoint(deadline)

    # Re-activate the queue if it was completed and new items were added
    new_status = queue.status
    if (
        len(created) > 0
        and queue.status == AnnotationQueueStatusChoices.COMPLETED.value
    ):
        _add_items_deadline_checkpoint(deadline)
        queue.status = AnnotationQueueStatusChoices.ACTIVE.value
        queue.save()
        new_status = queue.status

    _add_items_deadline_checkpoint(deadline)

    return len(created), new_status


def _flatten_validation_errors(detail) -> str:
    """Extract the first human-readable message from DRF ValidationError detail."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return str(detail[0]) if detail else "Validation error."
    if isinstance(detail, dict):
        for value in detail.values():
            if isinstance(value, list) and value:
                return str(value[0])
            if isinstance(value, str):
                return value
    return "Validation error."


def _is_truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _is_review_workspace_request(
    request,
    *,
    is_reviewer,
    review_status=None,
    query_params=None,
) -> bool:
    """Whether annotate/next-item should use manager/reviewer comparison scope."""
    if not is_reviewer:
        return False
    query_params = query_params or {}
    view_mode = query_params.get("view_mode") or ""
    return (
        review_status == "pending_review"
        or str(view_mode).strip().lower() in {"review", "comparison", "submissions"}
        or _is_truthy(query_params.get("include_all_annotations"))
    )


def _workspace_visible_queue_count(org, workspace):
    queryset = AnnotationQueue.no_workspace_objects.filter(organization=org)
    if not workspace:
        return queryset.count()
    if getattr(workspace, "is_default", False):
        return queryset.filter(
            Q(workspace=workspace)
            | Q(workspace__is_default=True, workspace__organization=org)
            | Q(workspace__isnull=True)
        ).count()
    return queryset.filter(workspace=workspace).count()


def _check_annotation_queue_create_limit(org, workspace=None):
    """Enforce Cloud plan limits before activating a new annotation queue."""
    from tfc.ee_gating import (
        EEResource,
        FeatureUnavailable,
        check_ee_can_create,
        is_oss,
    )

    # Annotation queues are a core self-hosted/local feature. Pricing limits
    # only apply when the EE/Cloud entitlement service is available.
    if is_oss():
        return

    # Queue pricing limits are org-level entitlements. Do not use the default
    # manager here because it applies the current workspace context and would
    # under-count queues that exist in other workspaces in the same org.
    current_count = AnnotationQueue.no_workspace_objects.filter(
        organization=org,
    ).count()
    try:
        check_ee_can_create(
            EEResource.ANNOTATION_QUEUES,
            org_id=str(org.id),
            current_count=current_count,
        )
    except FeatureUnavailable as exc:
        workspace_count = _workspace_visible_queue_count(org, workspace)
        if workspace and workspace_count != current_count:
            metadata = dict(getattr(exc, "metadata", {}) or {})
            metadata["workspace_usage"] = workspace_count
            metadata["other_workspace_usage"] = max(current_count - workspace_count, 0)
            limit = metadata.get("limit")
            limit_text = f"{limit} " if limit is not None else ""
            detail = (
                f"You've reached the {limit_text}annotation queues limit across "
                f"this organization ({current_count} existing queues; "
                f"{workspace_count} in the current workspace and "
                f"{metadata['other_workspace_usage']} in other workspaces). "
                "Archive unused queues in another workspace or upgrade your plan."
            )
            raise FeatureUnavailable(
                EEResource.ANNOTATION_QUEUES,
                detail=detail,
                code=getattr(exc, "error_code", None),
                upgrade_cta=getattr(exc, "upgrade_cta", None),
                metadata=metadata,
            ) from exc
        raise


def _related_count_subquery(manager, fk_field, **filters):
    """Live rows of *manager* pointing at the outer row, as a correlated scalar
    subquery: one indexed aggregate on ``fk_field``, never a join the outer
    GROUP BY has to de-duplicate, and never a query per rendered row.

    The CALLER picks the manager, because the correct one differs by call site
    and the difference is invisible in tests:

    * ``no_workspace_objects`` reproduces a joined ``Count()`` — a JOIN carries
      no workspace predicate, so the aggregate it replaces never had one.
    * ``objects`` reproduces a per-object ``Model.objects.filter(...).count()``
      — ``BaseModelManager`` folds the ambient thread-local workspace in, so
      that count always did have one.

    Picking the wrong one changes counts only under a non-default workspace,
    which neither the API test client nor ``manage.py`` ever sets — so it will
    not fail a test, it will just be wrong in production.
    """
    lookups = {fk_field: OuterRef("pk"), "deleted": False, **filters}
    return Coalesce(
        Subquery(
            manager.filter(**lookups)
            .values(fk_field)
            .annotate(count=Count("id"))
            .values("count")[:1]
        ),
        Value(0),
    )


class AnnotationQueuePagination(ExtendedPageNumberPagination):
    def get_page_size(self, request):
        if self.page_size_query_param in request.query_params:
            return super().get_page_size(request)

        page_size = getattr(request, "validated_query_data", {}).get("page_size")
        if page_size is not None:
            # The same cap as ``limit`` (clamped, not refused).
            return min(page_size, self.max_page_size)

        return super().get_page_size(request)

    def paginate_queryset(self, queryset, request, view=None):
        page_size = self.get_page_size(request)
        if not page_size:
            return None

        paginator = self.django_paginator_class(queryset, page_size)
        page_number = self.get_page_number(request, paginator)

        try:
            self.page = paginator.page(page_number)
        except InvalidPage as exc:
            # Clamp stale positive out-of-range pages (e.g. after the last row
            # on the final page is archived or changes status) to the last
            # valid page instead of failing with 404 "Invalid page.".
            if isinstance(exc, EmptyPage) and self._is_positive_page_number(
                page_number
            ):
                self.page = paginator.page(paginator.num_pages)
            else:
                msg = self.invalid_page_message.format(
                    page_number=page_number, message=str(exc)
                )
                raise NotFound(msg) from exc

        if paginator.num_pages > 1 and self.template is not None:
            self.display_page_controls = True

        self.request = request
        return list(self.page)

    @staticmethod
    def _is_positive_page_number(page_number) -> bool:
        try:
            return int(page_number) >= 1
        except (TypeError, ValueError):
            return False


QUEUE_EXPORT_CSV_HEADER = [
    "item_id",
    "source_type",
    "status",
    "order",
    "requires_review",
    "review_status",
    "reviewer_name",
    "reviewer_email",
    "reviewer_id",
    "reviewed_at",
    "review_notes",
    "label_id",
    "label_name",
    "value",
    "score_source",
    "notes",
    "annotator_name",
    "created_at",
    "source_id",
    "source",
]


def queue_export_items_queryset(queue, status_filter=None):
    """Queue items in export order, with the reads the export needs.

    Tracer sources resolve CH-native via CollectorSourceCache, so no PG
    select_related on trace / observation_span / trace_session (a join to the
    dropped tracer tables would 500).
    """
    items_qs = (
        QueueItem.objects.filter(queue=queue, deleted=False)
        .select_related(
            "queue",
            "organization",
            "workspace",
            "reviewed_by",
            "project",
            "project__workspace",
            "dataset_row",
            "prototype_run",
            "call_execution__test_execution__run_test__organization",
        )
        .prefetch_related(*_queue_item_export_prefetches())
    )

    normalized_status = _normalize_query_filter_value(status_filter)
    if normalized_status:
        items_qs = items_qs.filter(status=normalized_status)

    return items_qs.order_by("order", "created_at", "pk")


QUEUE_EXPORT_RETRY_MESSAGE = "Export is temporarily unavailable. Please retry."
QUEUE_EXPORT_SCOPE_TOO_LARGE_MESSAGE = (
    "This queue contains items that cannot be scoped within the "
    "project limit. Assign those items to a project before exporting."
)


def _queue_export_workspace(request, queue):
    """The workspace an export of ``queue`` is scoped to, as the download is."""
    return getattr(request, "workspace", None) or queue.workspace


class QueueExportUnavailable(Exception):
    """The export cannot be served whole and gated, so it is not served at all.

    The synchronous download answers 503 with ``message``; the background
    export fails its job with it and stores no file.
    """

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _queue_export_source_cache(items, organization, workspace):
    # A successful read with no source is a legitimate miss. A failed
    # read cannot establish ownership of collector-only eval results.
    try:
        return CollectorSourceCache.for_items(
            items,
            caller="export",
            organization=organization,
            workspace=workspace,
            raise_on_error=True,
            raise_on_scope_too_large=True,
        )
    except SourceProjectScopeTooLarge as exc:
        raise QueueExportUnavailable(QUEUE_EXPORT_SCOPE_TOO_LARGE_MESSAGE) from exc
    except QueueExportSourceUnavailable as exc:
        logger.exception("queue_export_source_read_failed")
        raise QueueExportUnavailable(QUEUE_EXPORT_RETRY_MESSAGE) from exc


def build_queue_export_rows(queue, items_list, *, organization, workspace, call_gate):
    """Serialize a batch of queue items with annotations and source content.

    Shared by the synchronous download and the background export activity so
    both produce the same rows under the same guards: the source cache and
    eval metrics are scoped to ``organization``/``workspace``, span, trace and
    call content passes the recording gates, and a stored-preview-only source
    is marked unavailable. ``call_gate`` is a ``ScoreRecordingGate`` for the
    caller's organization. Build a fresh one (and call this again) per batch:
    the gates' wall budgets are per batch.

    Raises ``QueueExportUnavailable`` where no recording or scope verdict was
    reached; nothing of the batch may be served then. Every per-item read is
    batched over ``items_list``, which is what makes chunking safe on the
    async path.
    """
    queue_label_ids = list(
        queue.queue_labels.filter(deleted=False).values_list("label_id", flat=True)
    )
    scores_by_item = _scores_for_queue_items(items_list, queue_label_ids)
    item_notes_by_id = _latest_item_notes_for_queue_items(items_list)
    ch_source_cache = _queue_export_source_cache(items_list, organization, workspace)
    eval_metrics_by_item = _eval_metrics_for_queue_items(
        items_list,
        ch_cache=ch_source_cache,
        organization=organization,
        workspace=workspace,
    )
    cell_cache = dataset_cells_by_row(items_list)
    # The evidence of the traces the items name is read once, not per item.
    recording_gate = SourceRecordingGate()
    recording_gate.prime(items_list, ch_source_cache)
    call_gate.prime_targets(
        call_gate.target_for_queue_item(item)
        for item in items_list
        if item.source_type == QueueItemSourceType.CALL_EXECUTION.value
    )

    rows = []
    for item in items_list:
        try:
            content = resolve_source_content(
                item,
                ch_cache=ch_source_cache,
                cell_cache=cell_cache,
                recording_gate=recording_gate,
            )
        except SourceRecordingsUnavailable as exc:
            # No recording verdict was reached for an item's span, trace or
            # call: the export is unavailable, as the span export is, never
            # served with that item's recordings.
            raise QueueExportUnavailable(QUEUE_EXPORT_RETRY_MESSAGE) from exc
        # The scores' notes and values, the item notes and the review notes
        # quote what the annotator read, as eval text does: served as the
        # item's content is.
        scores = recording_gate.served_scores(item, scores_by_item.get(item.id, []))
        annotations = [_serialize_score_for_export(score) for score in scores]
        evals = recording_gate.evals(
            item, _eval_metrics_export_value(eval_metrics_by_item.get(item.id, {}))
        )
        rows.append(
            {
                "item_id": str(item.id),
                "source_type": item.source_type,
                "source_id": _source_id_for_queue_item(item),
                "status": item.status,
                "order": item.order,
                "review": _serialize_item_review(item, recording_gate),
                "item_notes": recording_gate.served_text(
                    item, item_notes_by_id.get(item.id, "")
                ),
                "annotations": annotations,
                "annotation_metrics": _annotation_metrics_for_scores(scores),
                "evals": evals,
                "source": content,
            }
        )
        if item.source_type == QueueItemSourceType.CALL_EXECUTION.value:
            # Both the CSV and JSON renderers consume this same projection.
            call_gate.serve_queue_fields(
                item,
                rows[-1],
                "annotations",
                "annotation_metrics",
                "review",
                "item_notes",
                "evals",
                "source",
            )
    return rows


def write_queue_export_csv_rows(writer, rows, *, sanitize=True):
    """Write export rows onto an open csv writer, one line per annotation.

    An item with no annotations still gets a line, with the annotation columns
    blank, so the file accounts for every item in the queue. ``sanitize`` off
    writes every value as it is, for a program.
    """
    from rest_framework.utils.encoders import JSONEncoder

    def cell(value):
        return sanitize_csv_cell(value) if sanitize else value

    for item_data in rows:
        review = item_data.get("review") or {}
        source_columns = [
            cell(item_data["source_id"]),
            json.dumps(item_data["source"], cls=JSONEncoder),
        ]
        item_columns = [
            item_data["item_id"],
            item_data["source_type"],
            item_data["status"],
            item_data["order"],
            review.get("requires_review"),
            review.get("status") or "",
            cell(review.get("reviewed_by_name") or ""),
            cell(review.get("reviewed_by_email") or ""),
            review.get("reviewed_by_id") or "",
            review.get("reviewed_at") or "",
            cell(review.get("notes") or ""),
        ]
        if not item_data["annotations"]:
            writer.writerow(
                [
                    *item_columns,
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    *source_columns,
                ]
            )
        for ann in item_data["annotations"]:
            value = ann["value"]
            value_cell = cell(value) if isinstance(value, str) else _to_cell_str(value)
            writer.writerow(
                [
                    *item_columns,
                    ann["label_id"],
                    cell(ann["label_name"]),
                    value_cell,
                    ann["score_source"],
                    cell(ann["notes"] or ""),
                    cell(ann["annotator_name"]),
                    ann["created_at"],
                    *source_columns,
                ]
            )


def render_queue_export_csv(rows, *, sanitize=True):
    """Full CSV document (header + rows) as a string; ``sanitize`` as above."""
    import csv
    import io

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(QUEUE_EXPORT_CSV_HEADER)
    write_queue_export_csv_rows(writer, rows, sanitize=sanitize)
    return output.getvalue()


def _annotation_queue_integrity_error_message(exc: IntegrityError) -> str | None:
    """Map AnnotationQueue uniqueness violations to a 400 message, else None."""
    cause = getattr(exc, "__cause__", None)
    diag = getattr(cause, "diag", None)
    constraint = getattr(diag, "constraint_name", None) or str(exc)
    pgcode = getattr(cause, "pgcode", None)
    if "unique_default_queue_per_" in constraint:
        return "A default queue already exists for this scope."
    if "unique_active_queue_name_" in constraint or pgcode == "23505":
        return "A queue with this name already exists."
    return None


class AnnotationQueueViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    serializer_class = AnnotationQueueSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = AnnotationQueuePagination
    queryset = AnnotationQueue.no_workspace_objects.all()
    _gm = GeneralMethods()

    def _scope_all_objects_to_request(self, queryset):
        """Scope an ``AnnotationQueue.all_objects`` queryset to the request's
        workspace and organization.

        ``all_objects`` only applies the workspace filter when the workspace
        context var is set, so actions that must reach archived queues apply
        the request scope here (the same scope ``list?archived=true`` uses).
        """
        request = getattr(self, "request", None)
        org = getattr(request, "organization", None)
        if request is None or org is None or not hasattr(request, "workspace"):
            return queryset.none()
        workspace = getattr(request, "workspace", None)
        if workspace:
            if workspace.organization_id != org.pk:
                return queryset.none()
            if getattr(workspace, "is_default", False):
                queryset = queryset.filter(
                    Q(workspace=workspace)
                    | Q(
                        workspace__is_default=True,
                        workspace__organization=workspace.organization,
                    )
                    | Q(
                        workspace__isnull=True,
                        organization=workspace.organization,
                    )
                )
            else:
                queryset = queryset.filter(workspace=workspace)
        elif not reads_every_workspace_of(request, org):
            return queryset.none()

        return queryset.filter(organization=org)

    def get_queryset(self):
        is_list_action = getattr(self, "action", None) == "list"
        query_params = getattr(self, "_validated_queue_list_query", {})
        archived = bool(query_params.get("archived")) if is_list_action else False
        if archived:
            queryset = self._scope_all_objects_to_request(
                AnnotationQueue.all_objects.filter(deleted=True)
            )
        else:
            queryset = super().get_queryset()

        queue_labels = AnnotationQueueLabel.objects.select_related("label")
        if getattr(self, "action", None) in {"list", "retrieve"}:
            queue_labels = queue_labels.filter(label__deleted=False)
        queryset = queryset.select_related(
            "created_by", "organization", "workspace"
        ).prefetch_related(
            Prefetch("queue_labels", queryset=queue_labels),
            Prefetch(
                "queue_annotators",
                queryset=AnnotationQueueAnnotator.objects.filter(
                    deleted=False
                ).select_related("user"),
            ),
        )

        status = query_params.get("status") if is_list_action else None
        search = query_params.get("search") if is_list_action else None
        include_counts = (
            bool(query_params.get("include_counts")) if is_list_action else False
        )

        if status:
            queryset = queryset.filter(status=status)
        if search:
            queryset = queryset.filter(name__icontains=search)

        if include_counts:
            # Correlated subqueries, NOT Count() over joins. Counting three
            # multi-valued relations in one GROUP BY multiplies them into a
            # labels x annotators x items cartesian the COUNT(DISTINCT)s then
            # have to sort back down — a voice queue's item count is the
            # multiplier, so the page spills to disk and takes seconds
            # (TH-7104). Each subquery is an indexed aggregate on queue_id.
            queryset = queryset.annotate(
                label_count=_related_count_subquery(
                    AnnotationQueueLabel.no_workspace_objects,
                    "queue",
                    label__deleted=False,
                ),
                annotator_count=_related_count_subquery(
                    AnnotationQueueAnnotator.no_workspace_objects, "queue"
                ),
                item_count=_related_count_subquery(
                    QueueItem.no_workspace_objects, "queue"
                ),
                completed_count=_related_count_subquery(
                    QueueItem.no_workspace_objects,
                    "queue",
                    status=QueueItemStatus.COMPLETED.value,
                ),
            )

        return queryset.order_by("-created_at")

    @validated_request(
        query_serializer=AnnotationQueueListQuerySerializer,
        framework_query_params=("page", "limit"),
    )
    def list(self, request, *args, **kwargs):
        self._validated_queue_list_query = request.validated_query_data
        return super().list(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        org = getattr(request, "organization", None) or request.user.organization
        try:
            serializer.is_valid(raise_exception=True)

            requires_review = _is_truthy(
                serializer.validated_data.get("requires_review", False)
            )
            if requires_review:
                from tfc.ee_gating import check_ee_feature

                check_ee_feature("review_workflow", org_id=str(org.id))
            _check_annotation_queue_create_limit(
                org, getattr(request, "workspace", None)
            )
        except serializers.ValidationError as exc:
            msg = _flatten_validation_errors(exc.detail)
            return self._gm.custom_error_response(status_code=400, result=msg)

        try:
            with transaction.atomic():
                self.perform_create(serializer)
        except IntegrityError as exc:
            integrity_msg = _annotation_queue_integrity_error_message(exc)
            if integrity_msg is None:
                raise
            return self._gm.custom_error_response(status_code=400, result=integrity_msg)
        headers = self.get_success_headers(serializer.data)

        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )

    def perform_create(self, serializer):
        serializer.save(
            organization=self.request.organization,
            workspace=getattr(self.request, "workspace", None),
            created_by=self.request.user,
        )

    def update(self, request, *args, **kwargs):
        """Only managers of the queue may update queue settings."""
        instance = self.get_object()
        if not _can_configure_queue(instance, request):
            return self._gm.forbidden_response(
                "Only queue managers can update queue settings."
            )

        requires_review_requested = request.data.get("requires_review")
        if requires_review_requested is not None and _is_truthy(
            requires_review_requested
        ):
            from tfc.ee_gating import check_ee_feature

            org = getattr(request, "organization", None) or request.user.organization
            check_ee_feature("review_workflow", org_id=str(org.id))

        try:
            with transaction.atomic():
                return super().update(request, *args, **kwargs)
        except serializers.ValidationError as exc:
            msg = _flatten_validation_errors(exc.detail)
            return self._gm.custom_error_response(status_code=400, result=msg)
        except IntegrityError as exc:
            integrity_msg = _annotation_queue_integrity_error_message(exc)
            if integrity_msg is None:
                raise
            return self._gm.custom_error_response(status_code=400, result=integrity_msg)

    def perform_update(self, serializer):
        old_strategy = serializer.instance.assignment_strategy
        instance = serializer.save()

        # Keep existing items in sync with the source-of-truth queue assignment
        # mode when managers toggle auto-assign or add annotators.
        if instance.auto_assign and instance.assignment_strategy == "manual":
            assign_items_to_all_annotators(
                instance,
                QueueItem.objects.filter(queue=instance, deleted=False),
            )

        # Auto-assign existing unassigned items when switching to an auto strategy
        new_strategy = instance.assignment_strategy
        if old_strategy == "manual" and new_strategy in (
            "round_robin",
            "load_balanced",
        ):
            unassigned = list(
                QueueItem.objects.filter(
                    queue=instance,
                    deleted=False,
                    assigned_to__isnull=True,
                    status="pending",
                ).only("assigned_to")
            )
            if unassigned:
                auto_assign_items(instance, unassigned)
                QueueItem.objects.bulk_update(
                    unassigned, ["assigned_to"], batch_size=_BULK_ADD_BATCH_SIZE
                )

    @swagger_auto_schema(
        responses={200: QueueArchiveResponseSerializer, **ERROR_RESPONSES},
    )
    def destroy(self, request, *args, **kwargs):
        """Archive a queue (soft delete).

        ``BaseModel.delete()`` flips ``deleted=True`` instead of removing
        the row. Attached automation rules go dormant (the scheduler
        filters ``queue__deleted=False``), items stay invisible but
        recoverable, label bindings preserved.

        For truly destructive removal, use the ``hard-delete`` action
        below.
        """
        instance = self.get_object()
        if not _can_configure_queue(instance, request):
            return self._gm.forbidden_response(
                "Only queue managers can archive a queue."
            )
        self.perform_destroy(instance)
        return self._gm.success_response(
            {"deleted": True, "archived": True, "queue_id": str(instance.pk)}
        )

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: QueueStatusResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        try:
            queue = self._scope_all_objects_to_request(
                AnnotationQueue.all_objects.filter(deleted=True)
            ).get(pk=pk)
        except AnnotationQueue.DoesNotExist:
            return self._gm.not_found("Queue not found or not archived.")

        if not _can_configure_queue(queue, request):
            return self._gm.forbidden_response(
                "Only queue managers can restore a queue."
            )

        # Resets rule cadence so users don't get a flood of fires on the
        # first scheduler tick after restoring a long-archived queue.
        _restore_archived_default_queue(queue)
        serializer = self.get_serializer(queue)
        return self._gm.success_response(serializer.data)

    @validated_request(
        request_serializer=QueueHardDeleteRequestSerializer,
        responses={200: QueueHardDeleteResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="hard-delete")
    def hard_delete(self, request, pk=None):
        """Permanently remove a queue + everything attached.

        Hard delete cascades through the FK graph (rules, items,
        assignments, scores) via ``on_delete=CASCADE``. There is no
        recovery — callers must pass ``force=true`` AND the queue's
        exact name as ``confirm_name`` so the action can't fire from
        a typo'd request.
        """
        queue = self.get_object()
        if not _can_configure_queue(queue, request):
            return self._gm.forbidden_response(
                "Only queue managers can permanently delete a queue."
            )
        data = request.validated_data
        if data.get("force") is not True:
            return self._gm.bad_request(
                "Hard delete requires force=true. Use the archive endpoint "
                "(DELETE /annotation-queues/<id>/) for soft-delete with "
                "restore."
            )
        confirm_name = data.get("confirm_name") or ""
        if confirm_name != queue.name:
            return self._gm.bad_request(
                "confirm_name must match the queue's exact name to hard-delete it."
            )
        queue_id = str(queue.pk)
        # Real DB delete — not BaseModel.delete() which only flips deleted=True.
        # The Manager delete() uses queryset semantics, which Django routes to
        # SQL DELETE rather than per-row .delete() — that's what we want here.
        with transaction.atomic():
            # The items before the scores on them, as every save on an item
            # locks them: the cascade would take the scores first.
            list(
                QueueItem.no_workspace_objects.select_for_update(of=("self",))
                .filter(queue=queue)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            AnnotationQueue.all_objects.filter(pk=queue.pk).delete()
        return self._gm.success_response(
            {"deleted": True, "hard_deleted": True, "queue_id": queue_id}
        )

    @swagger_auto_schema(
        responses={200: QueueProgressResponseSerializer, **ERROR_RESPONSES}
    )
    @action(detail=True, methods=["get"], url_path="progress")
    def progress(self, request, pk=None):
        queue = self.get_object()
        items_qs = QueueItem.objects.filter(queue=queue, deleted=False)
        total = items_qs.count()

        status_counts = {}
        for row in items_qs.values("status").annotate(cnt=Count("id")):
            status_counts[row["status"]] = row["cnt"]

        in_review = items_qs.filter(review_status="pending_review").count()
        in_progress = max(
            status_counts.get(QueueItemStatus.IN_PROGRESS.value, 0) - in_review,
            0,
        )
        completed = status_counts.get("completed", 0)
        progress_pct = round((completed / total) * 100, 1) if total > 0 else 0

        # Per-annotator stats: combine assignment-based + actual annotation work
        assigned_stats = {}
        for row in (
            items_qs.exclude(assigned_to__isnull=True)
            .values("assigned_to", "assigned_to__name")
            .annotate(
                completed_cnt=Count("id", filter=Q(status="completed")),
                pending_cnt=Count("id", filter=Q(status="pending")),
                in_progress_cnt=Count(
                    "id",
                    filter=Q(status="in_progress") & ~Q(review_status="pending_review"),
                ),
                in_review_cnt=Count("id", filter=Q(review_status="pending_review")),
            )
        ):
            uid = str(row["assigned_to"])
            assigned_stats[uid] = {
                "user_id": uid,
                "name": row["assigned_to__name"],
                "completed": row["completed_cnt"],
                "pending": row["pending_cnt"],
                "in_progress": row["in_progress_cnt"],
                "in_review": row["in_review_cnt"],
                "annotations_count": 0,
            }

        # Supplement with the actual work: label scores, or votes on pairs
        actual_work = (
            _submission_model_for_queue(queue)
            .objects.filter(queue_item__queue=queue, deleted=False)
            .values("annotator", "annotator__name")
            .annotate(annotations_count=Count("id"))
        )
        for row in actual_work:
            uid = str(row["annotator"])
            if uid in assigned_stats:
                assigned_stats[uid]["annotations_count"] = row["annotations_count"]
            else:
                assigned_stats[uid] = {
                    "user_id": uid,
                    "name": row["annotator__name"],
                    "completed": 0,
                    "pending": 0,
                    "in_progress": 0,
                    "in_review": 0,
                    "annotations_count": row["annotations_count"],
                }

        user_items = _queue_item_user_scope(
            items_qs,
            request.user,
            include_unassigned=False,
        )
        user_total = user_items.count()
        user_status_counts = {}
        for row in user_items.values("status").annotate(cnt=Count("id", distinct=True)):
            user_status_counts[row["status"]] = row["cnt"]
        user_in_review = user_items.filter(review_status="pending_review").count()
        user_in_progress = max(
            user_status_counts.get(QueueItemStatus.IN_PROGRESS.value, 0)
            - user_in_review,
            0,
        )
        # For an annotator's own progress, pending review means their work is
        # submitted even though the queue item is not finally approved yet.
        user_completed = (
            user_status_counts.get(QueueItemStatus.COMPLETED.value, 0) + user_in_review
        )
        user_progress_pct = (
            round((user_completed / user_total) * 100, 1) if user_total > 0 else 0
        )

        return self._gm.success_response(
            {
                "total": total,
                "pending": status_counts.get("pending", 0),
                "in_progress": in_progress,
                "in_review": in_review,
                "completed": completed,
                "skipped": status_counts.get("skipped", 0),
                "progress_pct": progress_pct,
                "annotator_stats": list(assigned_stats.values()),
                "user_progress": {
                    "total": user_total,
                    "completed": user_completed,
                    "pending": user_status_counts.get(QueueItemStatus.PENDING.value, 0),
                    "in_progress": user_in_progress,
                    "in_review": user_in_review,
                    "skipped": user_status_counts.get(QueueItemStatus.SKIPPED.value, 0),
                    "progress_pct": user_progress_pct,
                },
            }
        )

    @validated_request(
        request_serializer=QueueStatusRequestSerializer,
        responses={200: QueueStatusResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="update-status")
    def update_status(self, request, pk=None):
        queue = self.get_object()
        if not _can_configure_queue(queue, request):
            return self._gm.forbidden_response(
                "Only queue managers can change queue status."
            )
        new_status = request.validated_data.get("status")

        allowed = VALID_STATUS_TRANSITIONS.get(queue.status, set())
        if new_status not in allowed:
            return self._gm.bad_request(
                f"Cannot transition from '{queue.status}' to '{new_status}'."
            )

        queue.status = new_status
        queue.save(update_fields=["status", "updated_at"])
        serializer = self.get_serializer(queue)
        return self._gm.success_response(serializer.data)

    def _export_source_cache(self, items, organization, workspace):
        try:
            return _queue_export_source_cache(items, organization, workspace)
        except QueueExportUnavailable as exc:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                exc.message,
                code=ApiErrorCode.SERVICE_UNAVAILABLE.value,
            )

    @validated_request(
        query_serializer=QueueExportQuerySerializer,
        responses={
            200: QueueExportAnnotationsResponseSerializer,
            202: QueueExportScheduledResponseSerializer,
            413: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    @action(detail=True, methods=["get"], url_path="export")
    def export_annotations(self, request, pk=None):
        """Export all items with their annotations."""
        query_params = request.validated_query_data

        from model_hub.services.annotation_export_storage import can_download_export

        queue = self.get_object()
        if not can_download_export(request, queue):
            return self._gm.not_found("Queue not found.")
        items_qs = queue_export_items_queryset(queue, query_params.get("status"))

        # Fetch one past the cap so an oversize queue is caught before any of the
        # expensive per-item batch reads below, and without materializing the whole
        # queryset (the slice bounds the row count fetched).
        export_max = getattr(
            settings, "ANNOTATION_EXPORT_SYNC_MAX", EXPORT_SYNC_MAX_ITEMS
        )
        items_list = list(items_qs[: export_max + 1])
        if len(items_list) > export_max:
            if getattr(request, "org_api_key", None) is not None and not (
                query_params.get("background")
            ):
                # Released SDKs read any 2xx body as the annotations, so an API
                # key caller gets the background job only when it asks for it.
                return self._gm.custom_error_response(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    result=(
                        f"This queue has more than {export_max} items, which is too "
                        "large to export in a single download. Filter to a smaller set "
                        "of items and try again."
                    ),
                    code=ApiErrorCode.EXPORT_TOO_LARGE.value,
                )
            # Oversize: hand it to a worker and return 202. Nothing about item
            # content has been resolved at this point — only cap+1 rows were
            # fetched — so the expensive per-item reads all happen off-request.
            return self._schedule_async_export(request, queue, query_params)

        try:
            result = build_queue_export_rows(
                queue,
                items_list,
                organization=request.organization,
                workspace=_queue_export_workspace(request, queue),
                call_gate=ScoreRecordingGate.for_request(request),
            )
        except QueueExportUnavailable as exc:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                exc.message,
                code=ApiErrorCode.SERVICE_UNAVAILABLE.value,
            )

        fmt = query_params.get("export_format") or "json"
        if fmt == "csv":
            from urllib.parse import quote

            from django.http import HttpResponse

            response = HttpResponse(
                render_queue_export_csv(
                    result, sanitize=not wants_exact_csv_values(request)
                ),
                content_type="text/csv",
            )
            safe_pk = quote(str(pk), safe="")
            response["Content-Disposition"] = (
                f'attachment; filename="queue_{safe_pk}_annotations.csv"'
            )
            return response

        return self._gm.success_response(result)

    def _schedule_async_export(self, request, queue, query_params):
        """Create an export job, hand it to Temporal and answer 202."""
        from tfc.temporal.drop_in.runner import start_activity_sync

        requested_format = (
            query_params.get("export_format") or AnnotationExportFormat.JSON.value
        )
        job = AnnotationExportJob.objects.create(
            queue=queue,
            organization=request.organization,
            workspace=_queue_export_workspace(request, queue),
            created_by=(
                request.user if request.user and request.user.is_authenticated else None
            ),
            export_format=requested_format,
            status_filter=_normalize_query_filter_value(query_params.get("status"))
            or None,
        )

        activity_kwargs: dict[str, Any] = {"job_id": str(job.id)}
        if (
            requested_format == AnnotationExportFormat.CSV.value
            and wants_exact_csv_values(request)
        ):
            activity_kwargs["sanitize"] = False

        try:
            workflow_id = start_activity_sync(
                activity_name="export_annotation_queue_async",
                kwargs=activity_kwargs,
                queue="tasks_l",
                task_id=f"annotation-export-{job.pk}",
            )
        except Exception as exc:
            # The row is the only place the user can see why nothing arrived,
            # so a scheduling failure is recorded rather than left pending.
            logger.exception(
                "annotation_export_schedule_failed",
                job_id=str(job.pk),
                queue_id=str(queue.pk),
                error=str(exc),
            )
            job.status = AnnotationExportJobStatus.FAILED.value
            job.error = f"Failed to schedule export: {exc}"
            job.finished_at = timezone.now()
            job.save(update_fields=["status", "error", "finished_at", "updated_at"])
            return self._gm.internal_server_error_response(
                f"Failed to schedule export: {exc}"
            )

        job.workflow_id = workflow_id
        job.save(update_fields=["workflow_id", "updated_at"])

        serializer = QueueExportScheduledResponseSerializer(
            {
                "status": "scheduled",
                "job_id": str(job.id),
                "workflow_id": workflow_id,
                "export_format": job.export_format,
                "message": (
                    "This queue is too large to download in one request. "
                    "We're preparing the file — poll this job for the link."
                ),
            }
        )
        return Response(serializer.data, status=status.HTTP_202_ACCEPTED)

    @validated_request(
        responses={200: QueueExportJobResponseSerializer, **ERROR_RESPONSES}
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"export-jobs/(?P<job_id>[^/.]+)",
    )
    @primary_required
    def export_job(self, request, pk=None, job_id=None):
        """Status of a background export, carrying the link once it is ready."""
        from model_hub.services.annotation_export_storage import can_download_export

        queue = self.get_object()
        if not can_download_export(request, queue):
            return self._gm.not_found("Export job not found.")
        try:
            job = AnnotationExportJob.objects.get(
                pk=job_id,
                queue=queue,
                organization_id=queue.organization_id,
                workspace_id=_queue_export_workspace(request, queue).pk,
                deleted=False,
            )
        except (AnnotationExportJob.DoesNotExist, ValidationError, ValueError):
            return self._gm.not_found("Export job not found.")

        from model_hub.selectors.annotation_exports import resolve_export_job_state
        from model_hub.services.annotation_export_storage import (
            download_url,
            export_is_available,
        )

        job_status, job_error = resolve_export_job_state(job)
        file_url = download_url(job) if export_is_available(job) else None
        if job_status == AnnotationExportJobStatus.SUCCEEDED.value and file_url is None:
            job_status = AnnotationExportJobStatus.FAILED.value
            job_error = "This export has expired. Please export the queue again."
        serializer = QueueExportJobResponseSerializer(
            {
                "result": {
                    "job_id": job.id,
                    "queue_id": job.queue_id,
                    "status": job_status,
                    "export_format": job.export_format,
                    "item_count": job.item_count,
                    "file_url": file_url,
                    "file_name": job.file_name,
                    "error": job_error,
                    "created_at": job.created_at,
                    "started_at": job.started_at,
                    "finished_at": job.finished_at,
                }
            }
        )
        return Response(serializer.data)

    @validated_request(
        query_serializer=QueueExportDownloadQuerySerializer,
        responses={
            200: openapi.Response(
                "Export file", openapi.Schema(type=openapi.TYPE_FILE)
            ),
            **ERROR_RESPONSES,
        },
    )
    @action(
        detail=True,
        methods=["get"],
        url_path=r"export-jobs/(?P<job_id>[^/.]+)/download",
        permission_classes=[IsAuthenticated, RefusesMcpKey],
    )
    @primary_required
    def export_download(self, request, pk=None, job_id=None):
        """Stream a private export only while this user can still read its queue."""
        from django.http import FileResponse
        from minio.error import S3Error

        from model_hub.services.annotation_export_storage import (
            ExportFile,
            can_download_export,
            export_bucket_name,
            export_is_available,
            valid_download_token,
        )
        from tfc.utils.storage_client import get_storage_client

        queue = self.get_object()
        if not can_download_export(request, queue):
            return self._gm.not_found("Export job not found.")
        try:
            job = AnnotationExportJob.objects.get(
                pk=job_id,
                queue=queue,
                organization_id=queue.organization_id,
                workspace_id=_queue_export_workspace(request, queue).pk,
                deleted=False,
            )
        except (AnnotationExportJob.DoesNotExist, ValidationError, ValueError):
            return self._gm.not_found("Export job not found.")
        if not export_is_available(job) or not valid_download_token(
            job, request.validated_query_data.get("token", "")
        ):
            return self._gm.not_found("Export download is unavailable or expired.")
        try:
            stored_file = get_storage_client().get_object(
                export_bucket_name(), job.storage_key
            )
        except S3Error as exc:
            if exc.code in {"NoSuchKey", "NoSuchBucket"}:
                return self._gm.not_found("Export file not found.")
            raise
        extension = "csv" if job.export_format == "csv" else "json"
        export_file = ExportFile(stored_file)
        response = FileResponse(
            export_file,
            as_attachment=True,
            filename=f"queue_{queue.pk}_annotations.{extension}",
            content_type="text/csv" if extension == "csv" else "application/json",
        )
        if hasattr(request._request, "scope"):
            response.streaming_content = export_file.chunks()
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    @swagger_auto_schema(
        responses={200: QueueAnalyticsResponseSerializer, **ERROR_RESPONSES}
    )
    @action(detail=True, methods=["get"], url_path="analytics")
    def analytics(self, request, pk=None):
        """Queue analytics: throughput, annotator performance, label distribution."""
        queue = self.get_object()
        items_qs = QueueItem.objects.filter(queue=queue, deleted=False)

        # Status breakdown mirrors the workflow statuses exposed by the item
        # list and progress endpoint so partly annotated items are counted as
        # in_progress rather than in_review.
        addressed_review_items = set(
            QueueItemReviewThread.objects.filter(
                queue_item__queue=queue,
                blocking=True,
                status=QueueItemReviewThread.STATUS_ADDRESSED,
                deleted=False,
            ).values_list("queue_item_id", flat=True)
        )
        status_counts = {
            "pending": 0,
            "in_progress": 0,
            "in_review": 0,
            "needs_changes": 0,
            "resubmitted": 0,
            "completed": 0,
            "skipped": 0,
        }
        for item in items_qs.only("id", "status", "review_status"):
            if item.review_status == "pending_review":
                if item.id in addressed_review_items:
                    status_counts["resubmitted"] += 1
                else:
                    status_counts["in_review"] += 1
            elif item.review_status == "rejected":
                status_counts["needs_changes"] += 1
            elif item.status in status_counts:
                status_counts[item.status] += 1
            else:
                status_counts["pending"] += 1

        total = sum(status_counts.values())
        completed = status_counts.get("completed", 0)

        # Throughput: completed items by date (last 30 days)
        thirty_days_ago = timezone.now() - timedelta(days=30)
        daily_throughput = list(
            items_qs.filter(
                status="completed",
                updated_at__gte=thirty_days_ago,
            )
            .annotate(date=TruncDate("updated_at"))
            .values("date")
            .annotate(count=Count("id"))
            .order_by("date")
        )

        completed_in_window = items_qs.filter(
            status="completed", updated_at__gte=thirty_days_ago
        ).count()
        avg_per_day = round(completed_in_window / 30, 1)

        # Annotator performance
        annotator_perf = list(
            _submission_model_for_queue(queue)
            .objects.filter(
                queue_item__queue=queue,
                queue_item__deleted=False,
                deleted=False,
            )
            .values("annotator", "annotator__name")
            .annotate(
                completed=Count(
                    "queue_item",
                    filter=Q(queue_item__status=QueueItemStatus.COMPLETED.value),
                    distinct=True,
                ),
                last_active=Max("created_at"),
            )
            .order_by("-completed", "-last_active")
        )

        # Label distribution
        label_dist_rows = list(
            Score.objects.filter(queue_item__queue=queue, deleted=False).values(
                "label__id",
                "label__name",
                "label__type",
                "label__settings__kind",
                "value",
                "source_type",
                "observation_span_id",
                "trace_id",
                "call_execution_id",
                "tracer_project_id",
                "queue_item__source_type",
                "queue_item__observation_span_id",
                "queue_item__trace_id",
                "queue_item__call_execution_id",
                "queue_item__project_id",
            )
        )
        label_dist = ScoreRecordingGate.for_request(request).label_distribution(
            label_dist_rows
        )

        return self._gm.success_response(
            {
                "throughput": {
                    "daily": [
                        {"date": str(d["date"]), "count": d["count"]}
                        for d in daily_throughput
                    ],
                    "total_completed": completed,
                    "avg_per_day": avg_per_day,
                },
                "annotator_performance": [
                    {
                        "user_id": str(a["annotator"]),
                        "name": a["annotator__name"],
                        "completed": a["completed"],
                        "last_active": (
                            a["last_active"].isoformat() if a["last_active"] else None
                        ),
                    }
                    for a in annotator_perf
                ],
                "label_distribution": label_dist,
                "status_breakdown": status_counts,
                "total": total,
            }
        )

    @swagger_auto_schema(
        responses={200: QueueExportFieldsResponseSerializer, **ERROR_RESPONSES}
    )
    @action(detail=True, methods=["get"], url_path="export-fields")
    def export_fields(self, request, pk=None):
        """Return source/label/attribute fields available for dataset export."""
        queue = self.get_object()
        fields = _build_annotation_queue_export_fields(
            queue,
            organization=request.organization,
            workspace=getattr(request, "workspace", None) or queue.workspace,
        )
        return self._gm.success_response(fields)

    @validated_request(
        request_serializer=QueueExportToDatasetRequestSerializer,
        responses={200: QueueExportToDatasetResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="export-to-dataset")
    def export_to_dataset(self, request, pk=None):
        """Export queue items to a dataset using a user-editable column mapping."""
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

        queue = self.get_object()
        data = request.validated_data
        dataset_id = data.get("dataset_id")
        dataset_name = data.get("dataset_name")
        status_filter = _normalize_query_filter_value(
            data.get("status_filter", "completed")
        )

        if not dataset_id and not dataset_name:
            return self._gm.bad_request(
                "Either dataset_id or dataset_name is required."
            )

        # Tracer sources resolve CH-native via CollectorSourceCache below — no PG
        # select_related on trace / observation_span / trace_session (a join to the
        # dropped tracer tables would 500).
        items_qs = (
            QueueItem.objects.filter(queue=queue, deleted=False)
            .select_related(
                "queue",
                "organization",
                "workspace",
                "reviewed_by",
                "project",
                "project__workspace",
                "dataset_row",
                "prototype_run",
                "call_execution__test_execution__run_test__organization",
            )
            .prefetch_related(*_queue_item_export_prefetches())
        )
        if status_filter:
            items_qs = items_qs.filter(status=status_filter)
        items_list = list(items_qs.order_by("order", "created_at"))
        export_workspace = getattr(request, "workspace", None) or queue.workspace
        ch_source_cache = self._export_source_cache(
            items_list, request.organization, export_workspace
        )
        if isinstance(ch_source_cache, Response):
            return ch_source_cache
        # A failed cell holds an error, not data: its copy stays empty. Every row
        # keeps its key, as a row without one is read again with all its cells.
        cell_cache = {
            row_id: [cell for cell in cells if cell.status != CellStatus.ERROR.value]
            for row_id, cells in dataset_cells_by_row(items_list).items()
        }
        # Source items are read before any dataset write, and an item whose
        # recording verdict is not reached is exported withheld rather than
        # stopping the export half way.
        recording_gate = SourceRecordingGate(unavailable="withhold")
        recording_gate.prime(items_list, ch_source_cache)

        if dataset_id:
            try:
                dataset = Dataset.objects.get(
                    pk=dataset_id,
                    organization=request.organization,
                    deleted=False,
                )
            except Dataset.DoesNotExist:
                return self._gm.not_found("Dataset not found.")
            from model_hub.services.dataset_schema import unchecked_rows_refusal

            schema_refusal = unchecked_rows_refusal(dataset)
            if schema_refusal is not None:
                return schema_refusal

        export_field_defs = _build_annotation_queue_export_fields(
            queue,
            sample_items=items_list[:100],
            recording_gate=recording_gate,
            organization=request.organization,
            workspace=export_workspace,
            ch_cache=ch_source_cache,
        )
        fields_by_id = {field["id"]: field for field in export_field_defs["fields"]}
        requested_mapping = data.get("column_mapping") or []
        if not requested_mapping:
            requested_mapping = export_field_defs["default_mapping"]

        column_mapping = []
        used_columns = set()
        for entry in requested_mapping:
            if entry.get("enabled") is False:
                continue
            field_id = entry.get("field") or entry.get("id")
            field_def = fields_by_id.get(field_id) or _custom_attribute_export_field(
                field_id or "",
                items_list[:100],
                ch_cache=ch_source_cache,
                recording_gate=recording_gate,
            )
            if not field_def:
                continue
            if field_def.get("expand_fields"):
                continue
            column_name = (entry.get("column") or field_def["column"] or "").strip()
            if not column_name:
                continue
            if column_name.lower() in used_columns:
                return self._gm.bad_request(
                    f"Duplicate export column name: {column_name}"
                )
            used_columns.add(column_name.lower())
            column_mapping.append(
                {
                    "field": field_id,
                    "field_def": field_def,
                    "column": column_name,
                    "data_type": field_def["data_type"],
                    "source": _export_column_source(field_def),
                }
            )

        if not column_mapping:
            return self._gm.bad_request("Select at least one export column.")

        from typing import Any

        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError

        from model_hub.validators.dataset_validators import (
            validate_dataset_name_unique,
        )
        from model_hub.views.utils.dataset_limit import (
            dataset_add_refusal,
            dataset_row_limit_reached_response,
        )
        from tfc.constants.api_calls import (
            APICallStatusChoices,
            APICallTypeChoices,
        )

        row_limit_message: str | None = None
        log_resource_request: Any = None
        try:
            from ee.usage.utils.usage_entries import (
                ROW_LIMIT_REACHED_MESSAGE,
                log_and_deduct_cost_for_resource_request,
            )

            row_limit_message = ROW_LIMIT_REACHED_MESSAGE
            log_resource_request = log_and_deduct_cost_for_resource_request
        except ImportError:
            pass

        max_column_name_len = 255
        for mapping in column_mapping:
            col_name = mapping.get("column")
            if (
                not isinstance(col_name, str)
                or not col_name.strip()
                or len(col_name) > max_column_name_len
            ):
                return self._gm.bad_request(
                    f"Mapped column name must be a non-empty string up to {max_column_name_len} characters."
                )

        if not dataset_id:
            try:
                validate_dataset_name_unique(dataset_name, request.organization)
            except (DjangoValidationError, DRFValidationError, ValueError) as err:
                detail = getattr(err, "detail", None)
                msg = (
                    str(detail[0])
                    if isinstance(detail, (list, tuple)) and detail
                    else str(err)
                )
                return self._gm.bad_request(msg)

        existing_row_count = (
            Row.objects.filter(dataset=dataset, deleted=False).count()
            if dataset_id
            else 0
        )
        total_rows_after_export = existing_row_count + len(items_list)

        call_log_dataset_add = None
        call_log_row_add = None
        if (
            log_resource_request is not None
            and APICallTypeChoices is not None
            and APICallStatusChoices is not None
        ):
            if not dataset_id:
                call_log_dataset_add = log_resource_request(
                    organization=request.organization,
                    api_call_type=APICallTypeChoices.DATASET_ADD.value,
                    workspace=export_workspace,
                )
                refusal = dataset_add_refusal(call_log_dataset_add)
                if refusal is not None:
                    return refusal

            if items_list:
                call_log_row_add = log_resource_request(
                    organization=request.organization,
                    api_call_type=APICallTypeChoices.ROW_ADD.value,
                    config={"total_rows": total_rows_after_export},
                    workspace=export_workspace,
                )
                if call_log_row_add is None:
                    return self._gm.internal_server_error_response(
                        "Unable to verify dataset row limit right now."
                    )
                if call_log_row_add.status == APICallStatusChoices.RESOURCE_LIMIT.value:
                    return dataset_row_limit_reached_response(row_limit_message)

        queue_label_ids = list(
            queue.queue_labels.filter(deleted=False).values_list("label_id", flat=True)
        )
        contents_by_item = {
            item.id: resolve_source_content(
                item,
                ch_cache=ch_source_cache,
                cell_cache=cell_cache,
                recording_gate=recording_gate,
            )
            for item in items_list
        }

        scores_by_item = _scores_for_queue_items(items_list, queue_label_ids)
        item_notes_by_id = _latest_item_notes_for_queue_items(items_list)
        eval_metrics_by_item = _eval_metrics_for_queue_items(
            items_list,
            ch_cache=ch_source_cache,
            organization=request.organization,
            workspace=export_workspace,
        )

        with transaction.atomic():
            if not dataset_id:
                dataset = Dataset.objects.create(
                    name=dataset_name,
                    organization=request.organization,
                    workspace=queue.workspace,
                    user=request.user,
                )

            if call_log_dataset_add is not None and APICallStatusChoices is not None:
                call_log_dataset_add.status = APICallStatusChoices.SUCCESS.value
                call_log_dataset_add.save()

            existing_columns = {
                col.name.lower(): col
                for col in Column.objects.filter(dataset=dataset, deleted=False)
            }
            columns = {}
            new_columns = []
            for mapping in column_mapping:
                column_name = mapping["column"]
                existing_column = existing_columns.get(column_name.lower())
                if existing_column:
                    columns[column_name] = existing_column
                    continue
                column = Column(
                    name=column_name,
                    data_type=mapping["data_type"],
                    source=mapping["source"],
                    dataset=dataset,
                    status=StatusType.COMPLETED.value,
                )
                new_columns.append(column)
                columns[column_name] = column

            if new_columns:
                Column.objects.bulk_create(new_columns)
                column_order = list(dataset.column_order or [])
                column_config = dict(dataset.column_config or {})
                for column in new_columns:
                    column_id = str(column.id)
                    if column_id not in column_order:
                        column_order.append(column_id)
                    column_config[column_id] = {
                        "is_frozen": False,
                        "is_visible": True,
                    }
                dataset.column_order = column_order
                dataset.column_config = column_config
                dataset.save(update_fields=["column_order", "column_config"])

            # Rows are counted from 0; the page shows order 0 as row 1.
            last_order = Row.objects.filter(dataset=dataset, deleted=False).aggregate(
                last=Max("order")
            )["last"]
            next_order = 0 if last_order is None else last_order + 1

            rows_to_create = []
            item_runtime = {}
            for i, item in enumerate(items_list):
                # Sources were already read once above through the recording gate.
                content = contents_by_item[item.id]
                # The scores' notes and values, the item notes and the review
                # notes quote what the annotator read, as eval text does:
                # written as the item's content is.
                scores = recording_gate.served_scores(
                    item, scores_by_item.get(item.id, [])
                )
                annotations_metadata = {}
                for score in scores:
                    label_id = str(score.label_id)
                    annotations_metadata.setdefault(label_id, []).append(
                        _serialize_score_for_export(score)
                    )

                rows_to_create.append(
                    Row(
                        dataset=dataset,
                        order=next_order + i,
                        metadata={
                            "queue_id": str(queue.id),
                            "queue_item_id": str(item.id),
                            "source_type": item.source_type,
                            "source_id": _source_id_for_queue_item(item),
                            **(
                                {side: getattr(item, side) for side in PAIRWISE_SIDES}
                                if item.source_type == PAIRWISE_SOURCE_TYPE
                                else {}
                            ),
                            "annotations": annotations_metadata,
                            "review": _serialize_item_review(item, recording_gate),
                        },
                    )
                )
                item_runtime[item.id] = {
                    "content": content,
                    "scores": scores,
                    "item_notes": recording_gate.served_text(
                        item, item_notes_by_id.get(item.id, "")
                    ),
                    "review_notes": recording_gate.served_text(
                        item, item.review_notes or ""
                    ),
                    # Eval text quotes what it read: written as the content is.
                    "eval_metrics": recording_gate.evals(
                        item, eval_metrics_by_item.get(item.id, {})
                    ),
                }

            if rows_to_create:
                Row.objects.bulk_create(rows_to_create, batch_size=500)

            cells_to_create = []
            mapped_column_ids = {
                columns[mapping["column"]].id for mapping in column_mapping
            }
            unmapped_existing_columns = [
                column
                for column in existing_columns.values()
                if column.id not in mapped_column_ids
            ]
            for row, item in zip(rows_to_create, items_list, strict=False):
                runtime = item_runtime[item.id]
                content = runtime["content"]
                input_value, output_value = _extract_input_output(content)
                runtime["input_value"] = input_value
                runtime["output_value"] = output_value

                for mapping in column_mapping:
                    value = _resolve_export_field_value(item, content, runtime, mapping)

                    cells_to_create.append(
                        Cell(
                            dataset=dataset,
                            row=row,
                            column=columns[mapping["column"]],
                            value=_to_cell_str(value),
                        )
                    )
                cells_to_create.extend(
                    Cell(dataset=dataset, row=row, column=column, value="")
                    for column in unmapped_existing_columns
                )

            if cells_to_create:
                Cell.objects.bulk_create(cells_to_create, batch_size=500)

            if new_columns:
                pre_existing_rows = Row.objects.filter(
                    dataset=dataset, deleted=False
                ).exclude(id__in=[row.id for row in rows_to_create])
                backfill_cells = [
                    Cell(dataset=dataset, row=row, column=column, value="")
                    for row in pre_existing_rows
                    for column in new_columns
                ]
                if backfill_cells:
                    Cell.objects.bulk_create(backfill_cells, batch_size=500)

            if rows_to_create:
                mark_dataset_updated(dataset.pk)

            if call_log_row_add is not None and APICallStatusChoices is not None:
                call_log_row_add.status = APICallStatusChoices.SUCCESS.value
                call_log_row_add.save()

        return self._gm.success_response(
            {
                "dataset_id": str(dataset.id),
                "dataset_name": dataset.name,
                "rows_created": len(rows_to_create),
                "columns": [mapping["column"] for mapping in column_mapping],
            }
        )

    @swagger_auto_schema(
        responses={200: QueueAgreementResponseSerializer, **ERROR_RESPONSES}
    )
    @action(detail=True, methods=["get"], url_path="agreement")
    def agreement(self, request, pk=None):
        """Calculate inter-annotator agreement metrics."""
        try:
            try:
                from ee.usage.services.entitlements import Entitlements
            except ImportError:
                Entitlements = None

            org = getattr(request, "organization", None) or request.user.organization
            if Entitlements is not None:
                feat_check = Entitlements.check_feature(
                    str(org.id), "has_agreement_metrics"
                )
                if not feat_check.allowed:
                    return self._gm.forbidden_response(feat_check.reason)
        except ImportError:
            pass

        queue = self.get_object()
        result = calculate_agreement(queue)
        return self._gm.success_response(result)

    @validated_request(
        request_serializer=QueueDefaultRequestSerializer,
        responses={200: QueueDefaultResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"], url_path="get-or-create-default")
    def get_or_create_default(self, request):
        """
        Get or create the default annotation queue for a project, dataset, or agent definition.
        Default queues are open to all org members (no annotator restriction).

        Body params (one of):
          - project_id
          - dataset_id
          - agent_definition_id
        """
        from model_hub.models.develop_dataset import Dataset
        from simulate.models.agent_definition import AgentDefinition
        from tracer.models.project import Project

        data = request.validated_data
        project_id = data.get("project_id")
        dataset_id = data.get("dataset_id")
        agent_definition_id = data.get("agent_definition_id")

        org = request.organization

        if project_id:
            try:
                entity = Project.objects.get(
                    id=project_id, organization=org, deleted=False
                )
            except Project.DoesNotExist:
                return self._gm.not_found("Project not found.")
            lookup = {"project": entity}
            defaults_extra = {"workspace": entity.workspace}
        elif dataset_id:
            try:
                entity = Dataset.objects.get(
                    id=dataset_id, organization=org, deleted=False
                )
            except Dataset.DoesNotExist:
                return self._gm.not_found("Dataset not found.")
            lookup = {"dataset": entity}
            defaults_extra = {"workspace": entity.workspace}
        elif agent_definition_id:
            try:
                entity = AgentDefinition.objects.get(
                    id=agent_definition_id, organization=org, deleted=False
                )
            except AgentDefinition.DoesNotExist:
                return self._gm.not_found("Agent definition not found.")
            lookup = {"agent_definition": entity}
            defaults_extra = {"workspace": getattr(entity, "workspace", None)}
        else:
            return self._gm.bad_request(
                "project_id, dataset_id, or agent_definition_id is required."
            )

        # Default-queue identity is per-scope (project/dataset/agent), not
        # per-row. The flow is:
        #   1. If an active default already exists, return it.
        #   2. Else if an archived default exists for this scope, restore
        #      it (preserves its rules + items + history) — surfacing
        #      restore=True in the response so the UI can tell the user.
        #   3. Else create a new one.
        # The user-facing "Delete" button only archives, never hard-deletes,
        # so this path is the natural recovery for an accidental archive.
        queue = AnnotationQueue.objects.filter(
            **lookup, is_default=True, deleted=False, organization=org
        ).first()
        action = "fetched"
        if not queue:
            archived = (
                AnnotationQueue.all_objects.filter(
                    **lookup, is_default=True, deleted=True, organization=org
                )
                .order_by("-deleted_at")
                .first()
            )
            if archived:
                # Restoring re-arms the queue's automation rules, so it needs
                # write access to the workspace.
                if not _can_restore_default_queue(archived, request):
                    return self._gm.custom_error_response(
                        status_code=status.HTTP_409_CONFLICT,
                        result=DEFAULT_QUEUE_ARCHIVED_MESSAGE,
                    )
                _check_annotation_queue_create_limit(
                    org, getattr(request, "workspace", None)
                )
                _restore_archived_default_queue(archived)
                queue = archived
                action = "restored"
            else:
                _check_annotation_queue_create_limit(
                    org, getattr(request, "workspace", None)
                )
                scope_name = getattr(entity, "name", None) or getattr(
                    entity, "agent_name", str(entity)
                )
                queue, created = create_default_queue_atomic(
                    lookup=lookup,
                    organization=org,
                    workspace=defaults_extra.get("workspace"),
                    scope_name=scope_name,
                    created_by=request.user,
                )
                action = "created" if created else "fetched"

        if action == "created":
            _ensure_default_queue_member_can_manage(queue, request.user)
        else:
            _ensure_default_queue_annotator(queue, request.user)

        queue_labels = (
            queue.queue_labels.filter(deleted=False, label__deleted=False)
            .select_related("label")
            .order_by("order")
        )
        labels = [
            {
                "id": str(ql.label.id),
                "name": ql.label.name,
                "type": ql.label.type,
                "settings": ql.label.settings or {},
                "description": ql.label.description or "",
                "allow_notes": ql.label.allow_notes,
                "required": ql.required,
                "order": ql.order,
            }
            for ql in queue_labels
        ]

        return self._gm.success_response(
            {
                "queue": {
                    "id": str(queue.id),
                    "name": queue.name,
                    "description": queue.description or "",
                    "instructions": queue.instructions or "",
                    "status": queue.status,
                    "is_default": queue.is_default,
                },
                "labels": labels,
                # `created` retained for backwards compat; new clients should
                # check `action` (one of "created" | "restored" | "fetched")
                # so they can surface restore-from-archive in the UI.
                "created": action == "created",
                "action": action,
            }
        )

    @validated_request(
        request_serializer=QueueLabelRequestSerializer,
        responses={200: QueueAddLabelResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="add-label")
    def add_label(self, request, pk=None):
        """
        Add a label to an annotation queue.
        Labels apply to all sources in the queue's project (for default queues).
        Queue items are created lazily when someone actually annotates.
        """
        queue = self.get_object()
        data = request.validated_data
        label_id = data.get("label_id")
        required = _is_truthy(data.get("required", False))
        can_configure = _can_configure_queue(queue, request)
        # Writers may pick default-queue labels; only managers set "required".
        if not can_configure and (
            required or not _can_pick_default_queue_labels(queue, request)
        ):
            return self._gm.forbidden_response("Only queue managers can change labels.")
        if is_pairwise_queue(queue):
            return self._gm.bad_request(PAIRWISE_NO_LABELS_ERROR)

        # Only marking a label *required* is the gated feature; a plain add
        # (required omitted/false) must never trip the entitlement gate.
        if required:
            from tfc.ee_gating import EEFeature, check_ee_feature

            org = getattr(request, "organization", None) or request.user.organization
            check_ee_feature(EEFeature.REQUIRED_LABELS, org_id=str(org.id))

        try:
            label = AnnotationsLabels.objects.get(id=label_id, deleted=False)
        except AnnotationsLabels.DoesNotExist:
            return self._gm.not_found("Label not found.")

        # Add label to queue if not already there
        max_order = (
            queue.queue_labels.filter(deleted=False)
            .aggregate(max_order=Max("order"))
            .get("max_order")
            or 0
        )
        ql, label_created = AnnotationQueueLabel.objects.get_or_create(
            queue=queue,
            label=label,
            deleted=False,
            defaults={"order": max_order + 1, "required": required},
        )
        if can_configure and not label_created and ql.required != required:
            ql.required = required
            ql.save(update_fields=["required", "updated_at"])

        reopened_items = 0
        if required:
            reopened_items = _reopen_items_missing_required_labels(queue)
            if (
                reopened_items
                and queue.status == AnnotationQueueStatusChoices.COMPLETED.value
            ):
                queue.status = AnnotationQueueStatusChoices.ACTIVE.value
                queue.save(update_fields=["status", "updated_at"])

        return self._gm.success_response(
            {
                "label": {
                    "id": str(label.id),
                    "name": label.name,
                    "type": label.type,
                    "settings": label.settings or {},
                    "description": label.description or "",
                    "allow_notes": label.allow_notes,
                    "required": ql.required,
                    "order": ql.order,
                },
                "created": label_created,
                "reopened_items": reopened_items,
                "queue_status": queue.status,
            }
        )

    @validated_request(
        request_serializer=QueueLabelRequestSerializer,
        responses={200: QueueRemoveLabelResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="remove-label")
    def remove_label(self, request, pk=None):
        """Remove a label from an annotation queue."""
        queue = self.get_object()
        label_id = request.validated_data.get("label_id")
        bindings = AnnotationQueueLabel.objects.filter(
            queue=queue, label_id=label_id, deleted=False
        )
        # Writers may unpick default-queue labels, but not a required one.
        if not _can_configure_queue(queue, request) and (
            not _can_pick_default_queue_labels(queue, request)
            or bindings.filter(required=True).exists()
        ):
            return self._gm.forbidden_response("Only queue managers can change labels.")

        deleted_count = bindings.update(deleted=True, deleted_at=timezone.now())

        if deleted_count == 0:
            return self._gm.not_found("Label not found in this queue.")

        return self._gm.success_response({"removed": True})

    @validated_request(
        request_serializer=QueueRemoveMemberRequestSerializer,
        responses={200: QueueRemoveMemberResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="remove-member")
    @primary_required
    @transaction.atomic
    def remove_member(self, request, pk=None):
        """Remove one queue membership by its exact id.

        Works on active and archived queues: the queue is resolved through
        ``all_objects`` scoped to the request's workspace and organization,
        not ``get_object()`` (which only sees active queues). Any member may
        remove their own membership. Removing someone else takes org or
        workspace admin access, or the queue manager role plus write access
        to the workspace.

        The membership is soft-deleted (``deleted`` + ``deleted_at``). Item
        assignments to the removed user are left as they are, and a manager
        can still unassign them. Score writes that resolve the default queue
        (no explicit queue item), get-or-create-default and item assignment
        on a default queue add the writer back as a manager.
        """
        try:
            queue_pk = uuid.UUID(str(pk))
        except (TypeError, ValueError):
            return self._gm.not_found("Queue not found.")

        # Serialize remove-member requests before checking the caller's role.
        queue = (
            self._scope_all_objects_to_request(
                AnnotationQueue.all_objects.filter(pk=queue_pk)
            )
            .select_related("organization", "workspace")
            .select_for_update(of=("self",))
            .first()
        )
        if queue is None:
            return self._gm.not_found("Queue not found.")

        member_id = request.validated_data["member_id"]
        member = AnnotationQueueAnnotator.objects.filter(
            pk=member_id, queue=queue, deleted=False
        ).first()
        if member is None:
            return self._gm.not_found("Member not found in this queue.")

        if member.user_id != request.user.id and not _can_configure_queue(
            queue, request
        ):
            return self._gm.forbidden_response(
                "Only queue managers with write access can remove other members."
            )

        removed_count = AnnotationQueueAnnotator.objects.filter(
            pk=member.pk, queue=queue, deleted=False
        ).update(deleted=True, deleted_at=timezone.now())
        if removed_count == 0:
            return self._gm.not_found("Member not found in this queue.")

        return self._gm.success_response({"removed": True, "member_id": str(member.pk)})

    @validated_request(
        query_serializer=QueueForSourceQuerySerializer,
        responses={200: QueueForSourceResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["get"], url_path="for-source")
    def for_source(self, request):
        """
        Find annotation queues for a given source that the current user can annotate.
        Includes queues where:
        - The source is a queue item AND the user is an annotator in that queue
          (regardless of whether the item is explicitly assigned to them)

        Query params:
          - source_type, source_id  (single source)
          - OR sources (JSON array of {source_type, source_id} objects for multi-source lookup)
          - project_id (optional): the project a trace / span drawer shows
        """
        query_params = request.validated_query_data
        sources = query_params["sources"]

        # Validate all sources
        span_notes_source_ids = {}
        for src in sources:
            st = src.get("source_type")
            sid = src.get("source_id")
            span_notes_source_id = src.get("span_notes_source_id")
            if span_notes_source_id:
                # A collector root span lives only in CH (no PG row), so the PG
                # resolve misses; fall back to the CH resolver (matches scores.py)
                # so the trace-detail annotate panel loads instead of 404ing.
                span_notes_source = resolve_source_object(
                    "observation_span",
                    span_notes_source_id,
                    organization=request.organization,
                    workspace=getattr(request, "workspace", None),
                    project_id=query_params.get("project_id"),
                )
                if not span_notes_source:
                    return self._gm.not_found(
                        f"Span notes source not found: {span_notes_source_id}"
                    )
                span_notes_source_ids[(st, str(sid))] = span_notes_source_id

        # Get all queue IDs where the current user is an annotator
        user_queue_ids = set(
            AnnotationQueueAnnotator.objects.filter(
                user=request.user,
                deleted=False,
                queue__deleted=False,
                queue__organization=request.organization,
            ).values_list("queue_id", flat=True)
        )

        # Also include default queues (open to all org members). The session
        # window asks for a session alone and names its project: that project's
        # default queue is listed in any state, as a score saved there goes to it
        # in any state (resolve_default_queue_for_source).
        default_queue_state = Q(status=AnnotationQueueStatusChoices.ACTIVE.value)
        session_project_id = query_params.get("project_id")
        if session_project_id and all(
            src["source_type"] == "trace_session" for src in sources
        ):
            default_queue_state |= Q(project_id=session_project_id)
        default_queue_ids = set(
            AnnotationQueue.objects.filter(
                default_queue_state,
                is_default=True,
                deleted=False,
                organization=request.organization,
            ).values_list("id", flat=True)
        )

        # Also include queues created by the current user
        created_queue_ids = set(
            AnnotationQueue.objects.filter(
                created_by=request.user,
                deleted=False,
                organization=request.organization,
                status=AnnotationQueueStatusChoices.ACTIVE.value,
            ).values_list("id", flat=True)
        )

        accessible_queue_ids = user_queue_ids | default_queue_ids | created_queue_ids

        # project_id pins a trace / span to the copy the drawer shows, under the
        # gate scores/for-source applies: another copy's queue items (and so its
        # scores) stay out of this drawer. An item belongs to QueueItem.project,
        # else to its project-scoped queue; one attributed to no project is
        # shared by every in-scope copy. A pin outside the caller's scope lists
        # nothing. Session and non-tracer ids never repeat across projects.
        pinned_by_type = {
            source_type: pinned_source_project_ids(
                source_type,
                query_params.get("project_id"),
                organization=request.organization,
                workspace=getattr(request, "workspace", None),
            )
            for source_type in {src["source_type"] for src in sources}
        }

        # Find queue items across all sources
        item_q = Q()
        for src in sources:
            fk_field = SOURCE_TYPE_FK_MAP[src["source_type"]]
            source_q = Q(
                **{f"{fk_field}_id": src["source_id"]},
                source_type=src["source_type"],
            )
            pinned = pinned_by_type[src["source_type"]]
            if pinned is not None:
                # Guarded: an empty IN beside an OR would leave the NULL arms.
                source_q &= (
                    (
                        Q(project_id__in=pinned)
                        | Q(project_id__isnull=True, queue__project_id__in=pinned)
                        | Q(project_id__isnull=True, queue__project_id__isnull=True)
                    )
                    if pinned
                    else Q(pk__in=[])
                )
            item_q |= source_q

        items = (
            QueueItem.objects.filter(item_q)
            .filter(
                queue_id__in=accessible_queue_ids,
                status__in=[
                    QueueItemStatus.PENDING.value,
                    QueueItemStatus.IN_PROGRESS.value,
                    QueueItemStatus.COMPLETED.value,
                ],
                deleted=False,
            )
            .select_related("queue", "assigned_to")
            .order_by("queue__name", "order")
        )

        score_gate = ScoreRecordingGate.for_request(request)
        score_gate.prime_targets(
            score_gate.target_for_queue_item(item) for item in items
        )

        # Helper to build labels list and existing scores for a queue
        def _build_queue_entry(
            queue,
            item,
            source_type_for_scores,
            source_id_for_scores,
            span_notes_source_id=None,
        ):
            queue_labels = (
                queue.queue_labels.filter(deleted=False, label__deleted=False)
                .select_related("label")
                .order_by("order")
            )
            labels = [
                {
                    "id": str(ql.label.id),
                    "name": ql.label.name,
                    "type": ql.label.type,
                    "settings": ql.label.settings or {},
                    "description": ql.label.description or "",
                    "allow_notes": ql.label.allow_notes,
                    "required": ql.required,
                    "order": ql.order,
                }
                for ql in queue_labels
            ]

            # Fetch existing scores by this user for these labels on this
            # source, scoped strictly to *this* queue's review context.
            # Score uniqueness now includes queue_item, so each queue keeps
            # its own value for the same (source, label, annotator); a
            # value filled in queue A must not surface as a prefill in
            # queue B. Queues without their own score yet show empty.
            existing_scores = {}
            existing_notes = ""
            existing_label_notes = {}
            fk_field = SCORE_SOURCE_FK_MAP.get(source_type_for_scores)
            if fk_field and source_id_for_scores and item is not None:
                label_ids = [ql.label_id for ql in queue_labels]
                user_scores = Score.objects.filter(
                    **{f"{fk_field}_id": source_id_for_scores},
                    source_type=source_type_for_scores,
                    label_id__in=label_ids,
                    annotator=request.user,
                    queue_item=item,
                    deleted=False,
                )
                for sc in user_scores:
                    existing_scores[str(sc.label_id)] = sc.value
                    if sc.notes:
                        existing_label_notes[str(sc.label_id)] = sc.notes

            # Include whole-item notes saved through queue annotation. Trace/span
            # items may also have legacy SpanNotes, so keep those as fallback.
            span_notes = []
            queue_note_rows = []
            if item is not None:
                queue_note_rows = _item_note_rows(item)
                span_notes = [
                    _serialize_queue_item_note(note) for note in queue_note_rows
                ]
                user_queue_note = next(
                    (
                        note
                        for note in queue_note_rows
                        if note.annotator_id == request.user.pk
                    ),
                    None,
                )
                if user_queue_note:
                    existing_notes = user_queue_note.notes

            span_notes_lookup_id = (
                source_id_for_scores
                if source_type_for_scores == "observation_span"
                else span_notes_source_id
            )
            if span_notes_lookup_id:
                source_pin = pinned_by_type.get(source_type_for_scores)
                entry_workspace = queue.workspace or getattr(request, "workspace", None)
                db_notes = list(
                    _proven_org_span_notes(
                        span_notes_lookup_id,
                        queue.organization_id,
                        workspace=entry_workspace,
                        pinned_project_ids=source_pin,
                    )
                    .select_related("created_by_user")
                    .order_by("-created_at")
                )
                seen_user_ids = {
                    note.annotator_id for note in queue_note_rows if note.annotator_id
                }
                item_project_id = item.project_id if item is not None else None
                entry_project_id = item_project_id or queue.project_id
                allowed_projects = (
                    [str(entry_project_id)]
                    if entry_project_id is not None
                    else source_pin
                )
                item_trace_id = item.trace_id if item is not None else None
                entry_trace_id = (
                    source_id_for_scores
                    if source_type_for_scores == "trace"
                    else item_trace_id
                )
                if allowed_projects:
                    seen_user_ids |= _other_project_note_author_ids(
                        queue.organization_id,
                        span_notes_lookup_id,
                        trace_id=entry_trace_id,
                        allowed_project_ids=allowed_projects,
                    )
                # SpanNotes is span-level, independent of any queue. We
                # surface proven-tenant notes as read-only context but:
                #   1. Don't prefill the editable existing_notes box —
                #      that previously leaked a note written via Queue A
                #      into every other queue containing the same span.
                #   2. Filter out the **requesting user's own** SpanNote.
                #      Showing it here would mean "you see your own note
                #      from another queue but can't edit it from this
                #      queue" — visually confusing. After the notes
                #      backfill runs, the user's legacy SpanNote will
                #      appear in the default queue's editable field.
                span_notes.extend(
                    _serialize_span_note(note)
                    for note in db_notes
                    if note.created_by_user_id not in seen_user_ids
                    and note.created_by_user_id != request.user.pk
                )

            entry = {
                "queue": {
                    "id": str(queue.id),
                    "name": queue.name,
                    "instructions": queue.instructions or "",
                    "is_default": queue.is_default,
                },
                "item": (
                    {
                        "id": str(item.id),
                        "status": item.status,
                        "source_type": item.source_type,
                        "source_id": (
                            str(source_id_for_scores) if source_id_for_scores else None
                        ),
                    }
                    if item
                    else None
                ),
                "labels": labels,
                "existing_scores": existing_scores,
                "existing_notes": existing_notes,
                "existing_label_notes": existing_label_notes,
                "span_notes": span_notes,
                "span_notes_source_id": span_notes_lookup_id,
            }
            score_gate.serve_queue_fields(
                item,
                entry,
                "existing_scores",
                "existing_label_notes",
                "existing_notes",
                "span_notes",
            )
            return entry

        # Group by queue and include labels + source info
        results = []
        preferred: dict[Any, QueueItem] = {}
        for item in items:
            previous = preferred.get(item.queue_id)
            # Keep queue order and its first eligible item, except when an
            # exact project stamp supersedes a legacy fallback in a pinned drawer.
            if previous is None or (
                pinned_by_type.get(item.source_type)
                and item.project_id
                and not previous.project_id
            ):
                preferred[item.queue_id] = item
        seen_queues = set(preferred)
        for item in preferred.values():
            queue = item.queue

            source_fk_id = getattr(
                item, f"{SOURCE_TYPE_FK_MAP[item.source_type]}_id", None
            )
            results.append(
                _build_queue_entry(
                    queue,
                    item,
                    item.source_type,
                    source_fk_id,
                    span_notes_source_id=span_notes_source_ids.get(
                        (item.source_type, str(source_fk_id))
                    ),
                )
            )

        # For default queues that DON'T have queue items for these sources,
        # still return them so labels are available project-wide
        missing_default_ids = default_queue_ids - seen_queues
        if missing_default_ids:
            missing_defaults = AnnotationQueue.objects.filter(
                id__in=missing_default_ids,
            ).select_related("project", "dataset", "agent_definition")

            # Codex consolidated review P2 (2026-05-26): the original loop
            # called `get_reader().get(sid)` inside both the project- and
            # agent-definition-scope branches for every queue × source
            # combination, producing N×M CH round-trips. Precompute the
            # span lookup once; the inner branches now consult an in-memory dict.
            #
            # These branches only need each span's project_id (a scope check),
            # so read the lean ``scope_by_ids`` projection — pulling the full
            # span row here blows the shared ClickHouse memory limit (code 241)
            # on fat voice spans whose ``attributes_extra`` carries a whole raw
            # log.
            _ch_scope_by_span: dict[str, object] = {}
            _span_source_ids = [
                str(src["source_id"])
                for src in sources
                if src["source_type"] == "observation_span"
            ]
            # Same N×M / OOM rationale for traces: a trace's project is a lean CH
            # read of its root span (``root_ids_by_trace_ids``), precomputed once so
            # the scope branches below do an in-memory dict lookup instead of a PG
            # ``Trace.objects`` join — the PG tracer tables are dropped.
            _ch_project_by_trace: dict[str, str | None] = {}
            _trace_source_ids = [
                str(src["source_id"])
                for src in sources
                if src["source_type"] == "trace"
            ]
            if _span_source_ids or _trace_source_ids:
                from tracer.services.clickhouse.v2 import get_reader as _gr_bulk

                # A pin reads only the drawer's copy, so the default queue
                # offered is that copy's project's, not an arbitrary copy's.
                # Without one, only the caller's projects can answer. Both
                # types take the request's one pin, so either stands for it.
                _source_projects = source_read_project_ids(
                    pinned_by_type.get(
                        "observation_span" if _span_source_ids else "trace"
                    ),
                    organization=request.organization,
                    workspace=getattr(request, "workspace", None),
                )
                with _gr_bulk() as _reader_bulk:
                    if _span_source_ids:
                        _ch_scope_by_span = _reader_bulk.scope_by_ids(
                            _span_source_ids, project_ids=_source_projects
                        )
                    # root_ids_by_trace_ids reads an empty project list unscoped.
                    if _trace_source_ids and _source_projects != []:
                        _ch_project_by_trace = {
                            tid: pid
                            for tid, (
                                _root_id,
                                pid,
                            ) in _reader_bulk.root_ids_by_trace_ids(
                                _trace_source_ids, project_ids=_source_projects
                            ).items()
                        }

            # A session lives in one project. When the drawer names it, the
            # other projects' default queues cost no ClickHouse read each.
            _session_pin = query_params.get("project_id")

            for dq in missing_defaults:
                if dq.id in seen_queues:
                    continue

                # Check if any source belongs to this default queue's scope
                matched_source = None
                for src in sources:
                    st = src["source_type"]
                    sid = src["source_id"]

                    # Project-scoped default queues
                    if dq.project_id and st in (
                        "trace",
                        "observation_span",
                        "trace_session",
                    ):
                        if st == "trace":
                            # CH-only: the trace's project (lean 2-column read,
                            # prefetched above) must match this project-scoped
                            # default queue. No PG ``Trace`` row exists to join.
                            exists = _ch_project_by_trace.get(str(sid)) == str(
                                dq.project_id
                            )
                        elif st == "observation_span":
                            # Bulk-prefetched above; in-memory dict lookup
                            # (avoids N×M CH round-trips per codex P2).
                            _scope = _ch_scope_by_span.get(str(sid))
                            exists = _scope is not None and _scope.project_id == str(
                                dq.project_id
                            )
                        elif st == "trace_session":
                            # CH session existence (mirrors the obs_span branch
                            # above): post-flip a net-new session has NO PG
                            # ``TraceSession`` row, so a PG ``.exists()`` wrongly
                            # rejects it. ``session_exists`` reads the CH
                            # ``trace_sessions`` RMT (FINAL), is project-scoped,
                            # remap-aware (straddler by old OR new id), and sees
                            # the collector's net-new dual-write row. Its
                            # ``is_deleted=0`` filter preserves ``deleted=False``.
                            from tracer.services.clickhouse.v2.trace_session_dict_reader import (  # noqa: E501
                                session_exists,
                            )

                            exists = _session_pin in (
                                None,
                                dq.project_id,
                            ) and session_exists(dq.project_id, sid)
                        else:
                            exists = False

                        if exists:
                            matched_source = src
                            break

                    # Dataset-scoped default queues
                    if dq.dataset_id and st == "dataset_row":
                        from model_hub.models.develop_dataset import Row

                        exists = Row.objects.filter(
                            id=sid, dataset_id=dq.dataset_id, deleted=False
                        ).exists()
                        if exists:
                            matched_source = src
                            break

                    # Agent-definition-scoped default queues
                    if dq.agent_definition_id and st == "call_execution":
                        from simulate.models import CallExecution

                        exists = CallExecution.objects.filter(
                            id=sid,
                            test_execution__agent_definition_id=dq.agent_definition_id,
                            deleted=False,
                        ).exists()
                        if exists:
                            matched_source = src
                            break

                    # Agent-definition-scoped default queues for traces/spans
                    # (voice observability: Trace → Project → ObservabilityProvider → AgentDefinition)
                    if dq.agent_definition_id and st in (
                        "trace",
                        "observation_span",
                        "trace_session",
                    ):
                        if st == "trace":
                            # CH-only: read the trace's project from CH (prefetched)
                            # then verify the agent-definition linkage in PG
                            # (Project → ObservabilityProvider → AgentDefinition),
                            # mirroring the observation_span branch below.
                            _pid = _ch_project_by_trace.get(str(sid))
                            exists = (
                                _pid is not None
                                and Project.objects.filter(
                                    id=_pid,
                                    observability_providers__agent_definition=dq.agent_definition_id,
                                ).exists()
                            )
                        elif st == "observation_span":
                            # Bulk-prefetched above. FK traversal
                            # `project__observability_providers__agent_definition`
                            # isn't on the CH span row, so verify the project
                            # linkage via PG after the in-memory CH lookup.
                            _scope = _ch_scope_by_span.get(str(sid))
                            exists = (
                                _scope is not None
                                and _scope.project_id is not None
                                and Project.objects.filter(
                                    id=_scope.project_id,
                                    observability_providers__agent_definition=dq.agent_definition_id,
                                ).exists()
                            )
                        elif st == "trace_session":
                            # CH session existence under an agent-definition scope.
                            # ``session_exists`` is project-scoped, so — unlike the
                            # obs_span branch above which reads the span's project
                            # off the CH row then PG-verifies the agent-definition
                            # link — we INVERT the order: resolve the
                            # agent-definition's project(s) in PG first (the same
                            # ``project__observability_providers__agent_definition``
                            # traversal the old PG ``.exists()`` used), then ask CH
                            # whether the session lives in any of them. (No shipped
                            # helper returns a session's project_id, so the CH-first
                            # order obs_span uses isn't available here.) Remap-aware
                            # + net-new-aware + ``is_deleted=0`` == ``deleted=False``.
                            from tracer.services.clickhouse.v2.trace_session_dict_reader import (  # noqa: E501
                                session_exists,
                            )

                            _ad_project_ids = Project.objects.filter(
                                observability_providers__agent_definition=dq.agent_definition_id,
                            ).values_list("id", flat=True)
                            exists = any(
                                session_exists(_pid, sid)
                                for _pid in _ad_project_ids
                                if _session_pin in (None, _pid)
                            )
                        else:
                            exists = False

                        if exists:
                            matched_source = src
                            break

                if matched_source:
                    seen_queues.add(dq.id)
                    results.append(
                        _build_queue_entry(
                            dq,
                            None,
                            matched_source["source_type"],
                            matched_source["source_id"],
                            span_notes_source_id=matched_source.get(
                                "span_notes_source_id"
                            ),
                        )
                    )

        return self._gm.success_response(results)


class QueueItemViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    serializer_class = QueueItemSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = AnnotationQueuePagination
    queryset = QueueItem.no_workspace_objects.all()
    _gm = GeneralMethods()

    def _get_queue_for_management(self, queue_id, request):
        try:
            queue = AnnotationQueue.objects.get(
                pk=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except AnnotationQueue.DoesNotExist:
            return None
        return queue

    def _require_queue_manager(self, queue, request):
        if not _is_queue_manager(queue, request.user):
            return self._gm.forbidden_response(
                "Only queue managers can manage queue items."
            )
        return None

    def _refuse_single_items(self, queue):
        """A pairwise queue holds pairs only: nobody could vote on one source."""
        if is_pairwise_queue(queue):
            return self._gm.bad_request(PAIRWISE_SINGLE_ITEM_ERROR)
        return None

    def get_queryset(self):
        queryset = (
            super()
            .get_queryset()
            .select_related(
                "assigned_to",
                "reserved_by",
                "reviewed_by",
            )
            .prefetch_related(
                # Tracer sources (trace / observation_span / trace_session) render
                # CH-native via the serializer's CollectorSourceCache — no PG
                # prefetch on them (a SELECT from the dropped tracer tables would 500).
                "dataset_row",
                "prototype_run",
                "call_execution__test_execution__run_test__organization",
                Prefetch(
                    "assignments",
                    queryset=QueueItemAssignment.objects.filter(
                        deleted=False
                    ).select_related("user"),
                    to_attr="active_assignments",
                ),
            )
            # comment_count / open_feedback_count were a .count() per rendered
            # item — two extra queries per row, so a page cost 2N+12 queries and
            # ?limit=1000 cost 2012 (TH-7104). Annotated here they cost nothing
            # extra. ``objects``, not ``no_workspace_objects``: the per-object
            # counts these replace went through the workspace-filtering manager,
            # so keeping it preserves their semantics exactly.
            .annotate(
                annotated_comment_count=_related_count_subquery(
                    QueueItemReviewComment.objects,
                    "queue_item",
                    action=QueueItemReviewComment.ACTION_COMMENT,
                ),
                annotated_open_feedback_count=_related_count_subquery(
                    QueueItemReviewThread.objects,
                    "queue_item",
                    blocking=True,
                    status__in=[
                        QueueItemReviewThread.STATUS_OPEN,
                        QueueItemReviewThread.STATUS_REOPENED,
                    ],
                ),
                # workflow_status and workflow_status_label each resolved this same
                # lookup per rendered item, so a page of items awaiting review cost
                # 2 extra queries per row on top of the base — 55 queries for 25
                # items vs 15 for 5 (TH-7211). It was already annotated below, but
                # only when the caller filtered by in_review/resubmitted, and the
                # serializer never read it. Annotating unconditionally makes the
                # status flat for every page and for a single-item retrieve; the
                # status filters below read this same alias.
                _has_addressed_review=Exists(
                    QueueItemReviewThread.objects.filter(
                        queue_item_id=OuterRef("pk"),
                        blocking=True,
                        status=QueueItemReviewThread.STATUS_ADDRESSED,
                        deleted=False,
                    )
                ),
            )
        )
        queue_id = self.kwargs.get("queue_id")
        if queue_id:
            queryset = queryset.filter(queue_id=queue_id)
            if not _has_queue_role(
                queue_id,
                self.request.user,
                AnnotatorRole.REVIEWER.value,
                AnnotatorRole.MANAGER.value,
            ):
                queryset = _scope_targeted_rework_items(queryset, self.request.user)

        query_params = getattr(self, "_validated_queue_item_list_query", {})
        statuses = query_params.get("status") or []
        source_types = query_params.get("source_type") or []
        assigned_to = query_params.get("assigned_to")

        if statuses:
            status_q = Q()
            for item_status in statuses:
                if item_status == "in_review":
                    status_q |= Q(
                        review_status="pending_review",
                        _has_addressed_review=False,
                    )
                elif item_status == "resubmitted":
                    status_q |= Q(
                        review_status="pending_review",
                        _has_addressed_review=True,
                    )
                elif item_status == "needs_changes":
                    status_q |= Q(review_status="rejected")
                else:
                    status_q |= Q(status=item_status)

            queryset = queryset.filter(status_q)

        if source_types:
            queryset = queryset.filter(source_type__in=source_types)
        if assigned_to == "me":
            queryset = _queue_item_user_scope(
                queryset,
                self.request.user,
                include_unassigned=False,
            )

        review_status = _normalize_query_filter_value(query_params.get("review_status"))
        if review_status:
            queryset = queryset.filter(review_status=review_status)

        ordering = query_params.get("ordering") or "-created_at"
        queue_item_ordering = {
            "created_at": ("created_at", "id"),
            "-created_at": ("-created_at", "-id"),
        }
        return queryset.order_by(
            *queue_item_ordering.get(ordering, queue_item_ordering["-created_at"])
        )

    @validated_request(
        query_serializer=QueueItemListQuerySerializer,
        framework_query_params=("page", "limit"),
    )
    def list(self, request, *args, **kwargs):
        self._validated_queue_item_list_query = request.validated_query_data
        if getattr(request, "mcp_response", False) and (
            refusal := _unknown_item_filter(request.validated_query_data)
        ):
            return self._gm.bad_request(refusal)
        return super().list(request, *args, **kwargs)

    def perform_create(self, serializer):
        queue_id = self.kwargs.get("queue_id")
        queue = AnnotationQueue.objects.get(
            pk=queue_id,
            organization=self.request.organization,
            deleted=False,
        )
        serializer.save(
            queue=queue,
            organization=self.request.organization,
            workspace=getattr(self.request, "workspace", None) or queue.workspace,
        )

    def create(self, request, *args, **kwargs):
        queue_id = kwargs.get("queue_id") or self.kwargs.get("queue_id")
        queue = self._get_queue_for_management(queue_id, request)
        if queue is None:
            return self._gm.not_found("Queue not found.")
        denied = self._require_queue_manager(
            queue, request
        ) or self._refuse_single_items(queue)
        if denied is not None:
            return denied
        user_field_error = _queue_item_user_fields_error(queue, request.data)
        if user_field_error:
            return self._gm.bad_request(user_field_error)
        return super().create(request, *args, **kwargs)

    @validated_request(
        request_serializer=AddPairsSerializer,
        responses={
            200: QueueAddPairsResponseSerializer,
            503: ApiTextErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    @action(detail=False, methods=["post"], url_path="add-pairs")
    def add_pairs(self, request, queue_id=None):
        """Add ordered pairs atomically, validating both sources in this tenant."""
        queue = self._get_queue_for_management(queue_id, request)
        if queue is None:
            return self._gm.not_found("Queue not found.")
        denied = self._require_queue_manager(queue, request)
        if denied is not None:
            return denied
        if queue.mode != "pairwise":
            return self._gm.bad_request("This endpoint requires a pairwise queue.")

        pairs = request.validated_data["pairs"]

        def missing(number, side):
            name = "Source A" if side == "source_a" else "Source B"
            if len(pairs) > 1:
                name = f"{name} of pair {number}"
            return self._gm.bad_request(f"{name} is missing or not accessible.")

        # One batched read for each project the sources name, as add-items does:
        # a full request names 200 sources.
        sources_by_project: dict = {}
        for number, pair in enumerate(pairs, start=1):
            for side in PAIRWISE_SIDES:
                source = pair[side]
                if source["source_type"] not in ("trace", "observation_span"):
                    # Every other id is a UUID. One that is not would fail the read
                    # of all the others, and the answer is keyed by its usual form.
                    source_id = _parse_uuid_or_none(source["source_id"])
                    if source_id is None:
                        return missing(number, side)
                    source["source_id"] = str(source_id)
                sources_by_project.setdefault(source.get("project_id"), []).append(
                    source
                )
        resolved: dict = {}
        failed_types: set[str] = set()
        for project_id, named in sources_by_project.items():
            resolved[project_id] = resolve_source_objects_bulk(
                named,
                project_id=project_id,
                organization=request.organization,
                workspace=getattr(request, "workspace", None) or queue.workspace,
                failed_types=failed_types,
            )
        if failed_types:
            return self._gm.custom_error_response(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                result=(
                    "Could not read the sources right now, so no pair was added. "
                    "Please retry."
                ),
                code="source_resolve_unavailable",
            )

        candidates = []
        for number, pair in enumerate(pairs, start=1):
            sources, previews = {}, {}
            for side in PAIRWISE_SIDES:
                source = pair[side]
                source_type = source["source_type"]
                project_id = source.get("project_id")
                obj = resolved[project_id].get((source_type, source["source_id"]))
                traced = source_type in ("trace", "observation_span", "trace_session")
                if (
                    obj is not None
                    and traced
                    and project_id
                    and str(obj.project_id) != str(project_id)
                ):
                    # Found, but not in the project the caller named.
                    obj = None
                if obj is None:
                    return missing(number, side)
                available, reason = is_source_available_for_annotation(source_type, obj)
                if not available:
                    return self._gm.bad_request(reason)
                reference = {
                    "source_type": source_type,
                    "source_id": str(getattr(obj, "pk", None) or obj.id),
                }
                if traced:
                    reference["project_id"] = str(obj.project_id)
                sources[side] = reference
                previews[side] = preview_payload_for_source(source_type, obj)
            if sources["source_a"] == sources["source_b"]:
                return self._gm.bad_request(
                    "A pair must contain two different sources."
                )
            candidates.append((sources, previews))

        with transaction.atomic():
            queue = AnnotationQueue.no_workspace_objects.select_for_update().get(
                pk=queue.pk
            )
            max_order = queue.items.aggregate(value=Max("order"))["value"] or 0
            items, seen, duplicates = [], set(), 0
            for sources, previews in candidates:
                key = json.dumps(sources, sort_keys=True)
                if (
                    key in seen
                    or QueueItem.objects.filter(queue=queue, **sources).exists()
                ):
                    duplicates += 1
                    continue
                seen.add(key)
                max_order += 1
                items.append(
                    QueueItem(
                        queue=queue,
                        source_type="pairwise",
                        **sources,
                        source_preview={"type": "pairwise", **previews},
                        order=max_order,
                        organization=request.organization,
                        workspace=getattr(request, "workspace", None)
                        or queue.workspace,
                    )
                )
            added, queue_status = _finalize_bulk_add(queue, items)
        return self._gm.success_response(
            {
                "added": added,
                "duplicates": duplicates,
                "queue_status": queue_status,
                "items": [
                    {
                        "id": str(item.pk),
                        "source_a": item.source_a,
                        "source_b": item.source_b,
                    }
                    for item in items
                ],
            }
        )

    @validated_request(
        request_serializer=SubmitPairwiseSerializer,
        responses={200: QueueSubmitPairwiseResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="pairwise/submit")
    def submit_pairwise(self, request, queue_id=None, pk=None):
        queue = self._get_queue_for_management(queue_id, request)
        if queue is None:
            return self._gm.not_found("Queue not found.")
        if queue.mode != "pairwise":
            return self._gm.bad_request("This endpoint requires a pairwise queue.")
        # The same roles as for submitting annotations: a reviewer approves work.
        if not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only queue annotators or managers can annotate items."
            )
        data = request.validated_data

        with transaction.atomic():
            queue = AnnotationQueue.no_workspace_objects.select_for_update().get(
                pk=queue.pk
            )
            item = (
                QueueItem.no_workspace_objects.select_for_update()
                .filter(
                    pk=pk,
                    queue=queue,
                    organization=request.organization,
                    source_type="pairwise",
                    deleted=False,
                )
                .first()
            )
            if item is None:
                return self._gm.not_found("Queue item not found.")
            is_completed_skipped_retry = (
                queue.status == AnnotationQueueStatusChoices.COMPLETED.value
                and item.status == QueueItemStatus.SKIPPED.value
            )
            refusal = _pairwise_vote_refusal(queue, item, request.user)
            if refusal:
                return self._gm.bad_request(refusal)
            if _targeted_rework_denies_user(
                item, request.user, allow_reviewer_override=True
            ):
                return self._gm.forbidden_response(
                    "This item was sent back to a different annotator."
                )
            denial = _manual_assignment_denial_reason(queue, item, request.user)
            if denial:
                return self._gm.forbidden_response(denial)
            if (
                item.reserved_by_id
                and item.reserved_by_id != request.user.pk
                and (
                    item.reservation_expires_at is None
                    or item.reservation_expires_at > timezone.now()
                )
            ):
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "Item is reserved by another annotator.",
                    code="item_reserved",
                )
            vote, _ = PairwiseAnnotation.no_workspace_objects.update_or_create(
                queue_item=item,
                annotator=request.user,
                deleted=False,
                defaults={
                    "choice": data["choice"],
                    "comment": data["comment"],
                    "organization": request.organization,
                    "workspace_id": item.workspace_id,
                },
            )
            count = _submissions_for_queue_item(item).count()
            item.status = QueueItemStatus.IN_PROGRESS.value
            if count >= max(queue.annotations_required, 1):
                if queue.requires_review:
                    if _has_open_rework_for_user(item, request.user):
                        _mark_review_threads_addressed(
                            item,
                            request.user,
                            request.organization,
                            getattr(request, "workspace", None),
                        )
                    item.review_status = "pending_review"
                else:
                    item.status = QueueItemStatus.COMPLETED.value
            self._clear_reservation(item)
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
            if is_completed_skipped_retry:
                queue.status = AnnotationQueueStatusChoices.ACTIVE.value
                queue.save(update_fields=["status", "updated_at"])
            self._maybe_auto_complete_queue(queue.pk)
        # A vote submits and completes in one request, so it names the next item
        # as the complete action does.
        next_item = self._get_next_pending_item(
            queue_id,
            exclude_ids=self._parse_exclude_ids(data["exclude"], current_pk=pk),
            user=request.user,
            exclude_review_status=data.get("exclude_review_status"),
            include_completed=data["include_completed"],
        )
        return self._gm.success_response(
            {
                "id": str(vote.pk),
                "choice": vote.choice,
                "comment": vote.comment,
                "review_count": count,
                "status": item.status,
                "next_item": QueueItemSerializer(next_item).data if next_item else None,
            }
        )

    @validated_request(
        query_serializer=PairwiseResultsQuerySerializer,
        responses={200: QueuePairwiseResultsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="pairwise-results",
        pagination_class=None,
        filter_backends=[],
    )
    def pairwise_results(self, request, queue_id=None):
        """Win rates are vote shares, including ties in the denominator (0..1)."""
        queue = self._get_queue_for_management(queue_id, request)
        if queue is None:
            return self._gm.not_found("Queue not found.")
        if queue.mode != "pairwise":
            return self._gm.bad_request("This endpoint requires a pairwise queue.")
        if not _has_queue_role(queue_id, request.user, *FULL_ACCESS_QUEUE_ROLES):
            return self._gm.forbidden_response(
                "Only queue members can read pairwise results."
            )
        page = request.validated_query_data["page"]
        limit = request.validated_query_data["limit"]
        items = QueueItem.objects.filter(
            queue=queue, source_type="pairwise", deleted=False
        )
        totals = PairwiseAnnotation.objects.filter(
            queue_item__in=items,
            deleted=False,
        ).aggregate(
            **{
                choice: Count("pk", filter=Q(choice=choice))
                for choice in ("A", "B", "tie")
            }
        )
        count = items.count()
        offset = (page - 1) * limit
        rows = (
            items.only("id", "source_a", "source_b", "status", "order")
            .annotate(
                **{
                    f"votes_{choice}": Count(
                        "pairwise_annotations",
                        filter=Q(
                            pairwise_annotations__choice=choice,
                            pairwise_annotations__deleted=False,
                        ),
                    )
                    for choice in ("A", "B", "tie")
                }
            )
            .order_by("order", "id")[offset : offset + limit]
        )
        pairs = []
        for item in rows:
            tallies = {choice: getattr(item, f"votes_{choice}") for choice in totals}
            pairs.append(
                {
                    "id": str(item.pk),
                    "source_a": item.source_a,
                    "source_b": item.source_b,
                    "status": item.status,
                    "tallies": tallies,
                    "total_votes": sum(tallies.values()),
                }
            )
        total = sum(totals.values())
        return self._gm.success_response(
            {
                "pairs": pairs,
                "count": count,
                "page": page,
                "limit": limit,
                "overall": {
                    "total_votes": total,
                    "tallies": totals,
                    "win_rates": {
                        choice: c / total if total else 0.0
                        for choice, c in totals.items()
                    },
                },
            }
        )

    def _soft_delete_items_and_children(self, items_qs, queue, *, dry_run=False):
        """Removes the items with everything given on them. Returns how many
        items and answers that takes, and how many answers stay; ``dry_run``
        only counts.

        A default queue's items also hold the answers people gave in the trace
        and session screens, and older ones that belonged to no item. Nothing
        on them tells which of them came from the queue, so all of them stay,
        without an item.
        """
        item_ids = list(items_qs.values_list("id", flat=True))
        scores = Score.no_workspace_objects.filter(
            queue_item_id__in=item_ids, deleted=False
        )
        votes = PairwiseAnnotation.no_workspace_objects.filter(
            queue_item_id__in=item_ids, deleted=False
        )
        answers = scores.count()
        counts = {
            "removed": len(item_ids),
            "answers_removed": votes.count() + (0 if queue.is_default else answers),
            "answers_kept": answers if queue.is_default else 0,
        }
        if dry_run or not item_ids:
            return counts

        now = timezone.now()
        with cooperative_pg_response_writer(), transaction.atomic():
            counts["removed"] = QueueItem.objects.filter(
                id__in=item_ids,
                deleted=False,
            ).update(
                deleted=True,
                deleted_at=now,
                assigned_to_id=None,
                reserved_by_id=None,
                reserved_at=None,
                reservation_expires_at=None,
            )
            QueueItemAssignment.objects.filter(
                queue_item_id__in=item_ids,
                deleted=False,
            ).update(deleted=True, deleted_at=now)
            QueueItemNote.no_workspace_objects.filter(
                queue_item_id__in=item_ids,
                deleted=False,
            ).update(deleted=True, deleted_at=now)
            votes.update(deleted=True, deleted_at=now)
            if queue.is_default:
                scores.update(queue_item=None)
            else:
                scores.update(deleted=True, deleted_at=now)
            QueueItemReviewComment.no_workspace_objects.filter(
                queue_item_id__in=item_ids,
                deleted=False,
            ).update(deleted=True, deleted_at=now)
            QueueItemReviewThread.no_workspace_objects.filter(
                queue_item_id__in=item_ids,
                deleted=False,
            ).update(deleted=True, deleted_at=now)

        return counts

    def update(self, request, *args, **kwargs):
        # partial_update delegates here, so PUT and PATCH share these checks.
        item = self.get_object()
        denied = self._require_queue_manager(item.queue, request)
        if denied is not None:
            return denied
        if isinstance(request.data, Mapping):
            workflow_fields = sorted(set(request.data) & QUEUE_ITEM_WORKFLOW_FIELDS)
            if workflow_fields:
                return self._gm.bad_request(
                    "Review and reservation fields cannot be edited directly: "
                    f"{', '.join(workflow_fields)}. Use the review, complete or "
                    "release actions instead."
                )
        user_field_error = _queue_item_user_fields_error(item.queue, request.data)
        if user_field_error:
            return self._gm.bad_request(user_field_error)
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        item = self.get_object()
        denied = self._require_queue_manager(item.queue, request)
        if denied is not None:
            return denied
        self._soft_delete_items_and_children(
            QueueItem.objects.filter(
                pk=item.pk,
                queue=item.queue,
                organization=request.organization,
                deleted=False,
            ),
            item.queue,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @_with_add_items_filter_deadline
    @validated_request(
        request_serializer=AddItemsSerializer,
        responses={
            200: QueueAddItemsResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            403: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            413: ApiTooLargeErrorSerializer,
            503: ApiTextErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["post"], url_path="add-items")
    def add_items(self, request, queue_id=None):
        data = request.validated_data
        selection = data.get("selection")
        if selection:
            return self._add_items_filter_mode_request(
                request,
                queue_id,
                selection,
                deadline=getattr(request, _ADD_ITEMS_FILTER_DEADLINE_ATTR),
            )

        try:
            queue = AnnotationQueue.objects.get(
                pk=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except AnnotationQueue.DoesNotExist:
            return self._gm.not_found("Queue not found.")

        denied = self._require_queue_manager(
            queue, request
        ) or self._refuse_single_items(queue)
        if denied is not None:
            return denied

        items = data["items"]
        if len(items) > ADD_ITEMS_SYNC_MAX:
            return self._gm.custom_error_response(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                result=(
                    f"This request has {len(items)} items, over the "
                    f"{ADD_ITEMS_SYNC_MAX}-item cap for a single add. "
                    "Split it into smaller batches."
                ),
                code=ApiErrorCode.ITEMS_TOO_LARGE.value,
            )

        return self._add_items_enumerated(
            request, queue, items, project_id=data.get("project_id")
        )

    @staticmethod
    def _lock_queue_for_add(queue_id, request):
        # All add-items writers lock before reading duplicates or allocating order,
        # and keep the lock through assignment, status updates and commit. The
        # workspace-aware manager can add nullable joins: lock only the queue.
        return AnnotationQueue.objects.select_for_update(of=("self",)).get(
            pk=queue_id, organization=request.organization, deleted=False
        )

    def _add_items_filter_mode_request(
        self,
        request,
        queue_id,
        selection,
        *,
        deadline,
    ):
        """Own one deadline and atomic commit for a filter-mode add request."""

        try:
            with transaction.atomic(), _bounded_add_items_postgres(deadline):
                queue = self._lock_queue_for_add(queue_id, request)
                denied = self._require_queue_manager(
                    queue, request
                ) or self._refuse_single_items(queue)
                if denied is not None:
                    return denied
                response = self._add_items_filter_mode(
                    request,
                    queue,
                    selection,
                    deadline=deadline,
                )
                deadline.remaining_ms(floor_ms=1)
                return response
        except AnnotationQueue.DoesNotExist:
            return self._gm.not_found("Queue not found.")
        except ReadDeadlineExceeded as exc:
            logger.warning(
                "queue_add_items_filter_mode_deadline_exceeded",
                queue_id=str(queue_id),
                source_type=str(selection.get("source_type") or ""),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                result=(
                    "Adding matching items took too long. Nothing was added. "
                    "Please retry."
                ),
                code="add_items_deadline_exceeded",
            )

    def _add_items_enumerated(
        self, request, queue, items_data, project_id=None, resolved=None
    ):
        """Add QueueItems from an explicit list of (source_type, source_id) dicts.

        Resolves every source in one batched read per kind — scoped by *project_id* for
        the CH-native kinds — then bulk-creates, replacing the former per-item N+1 (a
        fresh CH client + point read + ``.exists()`` dup-check per item) that blew the
        30s gateway on large adds. *project_id* is the payload's project (the add dialog
        is project-scoped, like filter mode); without it the CH kinds resolve per item,
        bounded but unscoped."""
        from collections import defaultdict

        organization = request.organization
        workspace = getattr(request, "workspace", None)

        failed_types: set[str] = set()
        if resolved is None:
            resolved = resolve_source_objects_bulk(
                items_data,
                project_id=project_id,
                organization=organization,
                workspace=workspace,
                failed_types=failed_types,
            )

        if failed_types:
            return self._gm.custom_error_response(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                result=(
                    "Could not resolve the selection right now — the source store "
                    "is temporarily unavailable. Please retry."
                ),
                code="source_resolve_unavailable",
            )

        # Source resolution (potentially many CH reads for unpinned legacy
        # callers) does not need to hold the queue lock. Recheck the queue and
        # permissions after acquiring it; do not reuse stale status/assignment.
        with transaction.atomic():
            try:
                queue = self._lock_queue_for_add(queue.pk, request)
            except AnnotationQueue.DoesNotExist:
                return self._gm.not_found("Queue not found.")
            denied = self._require_queue_manager(
                queue, request
            ) or self._refuse_single_items(queue)
            if denied is not None:
                return denied

            duplicates = 0
            errors = []
            # (source_type, fk_field, key, source_obj, orig_source_id, item_metadata),
            # deduped within the payload so a repeated (project, id) can't create two
            # rows. Collector IDs are unique only within a project.
            candidates = []
            keys_by_fk: defaultdict[str, set[tuple[str | None, str]]] = defaultdict(set)
            for item_data in items_data:
                source_type = item_data["source_type"]
                source_id = str(item_data["source_id"])
                fk_field = get_fk_field_name(source_type)

                if not fk_field:
                    errors.append(
                        {
                            "source_type": source_type,
                            "source_id": source_id,
                            "code": "invalid_source_type",
                            "error": f"Invalid source_type: {source_type}",
                        }
                    )
                    continue

                source_obj = resolved.get((source_type, source_id))
                if not source_obj:
                    errors.append(
                        {
                            "source_type": source_type,
                            "source_id": source_id,
                            "code": "not_found",
                            "error": f"Not found: {source_type}={source_id}",
                        }
                    )
                    continue

                is_available, unavailable_reason = is_source_available_for_annotation(
                    source_type, source_obj
                )
                if not is_available:
                    errors.append(
                        {
                            "source_type": source_type,
                            "source_id": source_id,
                            "code": "unavailable",
                            "error": unavailable_reason
                            or "Source is unavailable for annotation.",
                        }
                    )
                    continue

                # Soft id, not the FK object (CH source isn't a Django instance;
                # QueueItem FKs are db_constraint=False). Mirrors the serializer.
                source_pk = str(
                    getattr(source_obj, "pk", None) or getattr(source_obj, "id", None)
                )

                scope = None
                if fk_field in PROJECT_SCOPED_QUEUE_FKS:
                    # Only a verified source project is authoritative. Unpinned
                    # callers can resolve items from different projects in one add.
                    resolved_project = getattr(source_obj, "project_id", None)
                    if not resolved_project or (
                        project_id and str(resolved_project) != str(project_id)
                    ):
                        errors.append(
                            {
                                "source_type": source_type,
                                "source_id": source_id,
                                "code": "not_found",
                                "error": f"Not found: {source_type}={source_id}",
                            }
                        )
                        continue
                    scope = str(resolved_project)
                key = (scope, source_pk)
                if key in keys_by_fk[fk_field]:
                    duplicates += 1
                    continue
                keys_by_fk[fk_field].add(key)
                raw_meta = item_data.get("metadata")
                item_metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
                candidates.append(
                    (
                        source_type,
                        fk_field,
                        key,
                        source_obj,
                        source_id,
                        item_metadata,
                    )
                )

            # One dup-check per FK even when unpinned IDs span many projects.
            existing_by_fk = {}
            for fk_field, keys in keys_by_fk.items():
                scoped = fk_field in PROJECT_SCOPED_QUEUE_FKS
                lookup = {f"{fk_field}_id__in": {pk for _, pk in keys}}
                if scoped:
                    lookup["project_id__in"] = {
                        scope for scope, _ in keys if scope is not None
                    }
                keep_added_items(queue, **lookup)
                existing_by_fk[fk_field] = {
                    (str(pid) if scoped else None, str(pk))
                    for pid, pk in QueueItem.objects.filter(
                        queue=queue, deleted=False, **lookup
                    ).values_list("project_id", f"{fk_field}_id")
                }

            max_order = (
                QueueItem.objects.filter(queue=queue, deleted=False)
                .order_by("-order")
                .values_list("order", flat=True)
                .first()
                or 0
            )
            items_to_create = []
            for (
                source_type,
                fk_field,
                key,
                source_obj,
                orig_source_id,
                item_metadata,
            ) in candidates:
                if key in existing_by_fk.get(fk_field, ()):
                    duplicates += 1
                    continue
                scope, source_pk = key
                max_order += 1
                preview = preview_payload_for_source(source_type, source_obj)
                qi_metadata = dict(item_metadata) if item_metadata else {}
                if source_type == QueueItemSourceType.DATASET_ROW.value:
                    exp_payload = _enrich_experiment_result_metadata(
                        organization=organization,
                        workspace=workspace or queue.workspace,
                        row_obj=source_obj,
                        orig_source_id=orig_source_id,
                        item_meta=qi_metadata,
                    )
                    if exp_payload:
                        qi_metadata = {"kind": "experiment_result", **exp_payload}
                        base_preview = (
                            preview
                            if isinstance(preview, dict)
                            else {
                                "type": QueueItemSourceType.DATASET_ROW.value,
                                "dataset_id": str(source_obj.dataset_id),
                                "dataset_name": getattr(
                                    getattr(source_obj, "dataset", None), "name", ""
                                ),
                                "row_order": getattr(source_obj, "order", None),
                            }
                        )
                        preview = {
                            **base_preview,
                            "experiment_result": qi_metadata,
                            "input": exp_payload.get("input"),
                            "output": exp_payload.get("output"),
                            "scores": exp_payload.get("scores", {}),
                        }
                    elif qi_metadata:
                        qi_metadata = _strip_unverified_experiment_metadata(qi_metadata)
                items_to_create.append(
                    QueueItem(
                        queue=queue,
                        source_type=source_type,
                        organization=organization,
                        workspace=workspace or queue.workspace,
                        project_id=(
                            scope
                            if scope is not None
                            else getattr(source_obj, "project_id", None)
                        ),
                        metadata=qi_metadata,
                        # Captured from the source we already resolved above, so the
                        # items grid never re-reads CH to render this row (TH-7211).
                        source_preview=preview,
                        order=max_order,
                        **{f"{fk_field}_id": source_pk},
                    )
                )

            added, new_status = _finalize_bulk_add(queue, items_to_create)

        result_payload = {
            "added": added,
            "duplicates": duplicates,
            "errors": errors,
            "queue_status": new_status,
        }
        if added == 0 and duplicates == 0 and errors:
            first = errors[0]
            body = self._gm._error_response_body(
                first.get("error", "") if isinstance(first, dict) else first,
                status_code=status.HTTP_400_BAD_REQUEST,
                code=first.get("code") if isinstance(first, dict) else None,
            )
            body["result"] = result_payload
            return Response(body, status=status.HTTP_400_BAD_REQUEST)

        return self._gm.success_response(result_payload)

    def _add_items_filter_mode(self, request, queue, selection, *, deadline=None):
        """Add QueueItems for every source row matching ``selection.filter``
        in ``selection.project_id``, minus ``selection.exclude_ids``.
        """
        source_type = selection["source_type"]
        project_id = selection["project_id"]
        filter_payload = selection.get("filter", [])
        exclude_ids = set(selection.get("exclude_ids", []))
        cursor_token = selection.get("cursor")
        cursor_scope = cursor_scope_for_request(
            request,
            project_ids=[str(project_id)],
        )
        cursor_query = {
            "queue_id": str(queue.id),
            "mode": selection["mode"],
            "source_type": source_type,
            "project_id": str(project_id),
            "filters": filter_payload,
            "exclude_ids": sorted(str(value) for value in exclude_ids),
            "is_voice_call": bool(selection.get("is_voice_call", False)),
            "remove_simulation_calls": bool(
                selection.get("remove_simulation_calls", False)
            ),
        }

        resolver = FILTER_MODE_RESOLVERS.get(source_type)
        if resolver is None:
            # Serializer already restricts source_type to the supported set,
            # but defense-in-depth if the constant is widened elsewhere.
            return self._gm.bad_request(
                f"selection.source_type={source_type!r} is not supported yet."
            )

        try:
            cursor_state = None
            if cursor_token:
                cursor_state = decode_list_cursor(
                    cursor_token,
                    resource=f"annotation_queue_bulk_{source_type}",
                    scope=cursor_scope,
                    query=cursor_query,
                    page_size=MAX_SELECTION_CAP,
                )
            resolver_kwargs = {
                "project_id": project_id,
                "filters": filter_payload,
                "exclude_ids": exclude_ids,
                "organization": request.organization,
                "workspace": getattr(request, "workspace", None),
                "cap": MAX_SELECTION_CAP,
                "user": request.user,
                "cursor": cursor_state,
                "resumable": True,
                "deadline": deadline,
            }
            # Voice-call flags are only honored by the trace resolver.
            # Other resolvers don't accept these kwargs, so gate on
            # source_type to avoid TypeError.
            if source_type == "trace":
                resolver_kwargs["is_voice_call"] = bool(
                    selection.get("is_voice_call", False)
                )
                resolver_kwargs["remove_simulation_calls"] = bool(
                    selection.get("remove_simulation_calls", False)
                )
            result = resolver(**resolver_kwargs)
            _add_items_deadline_checkpoint(deadline)
        except Project.DoesNotExist:
            return self._gm.not_found("Project not found in organization.")
        except ListCursorError as exc:
            return self._gm.custom_error_response(
                status_code=status.HTTP_400_BAD_REQUEST,
                result=str(exc),
                code=exc.code,
            )
        except ValueError as e:
            return self._gm.bad_request(str(e))
        except ReadDeadlineExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 — CH driver raises many subclasses
            # The filter-mode resolvers are ClickHouse-only (no PG fallback), so a
            # CH outage/timeout propagates here. Return a structured, retryable 503
            # the FE can surface instead of a raw 500. logger.exception (ERROR →
            # Sentry) keeps a genuine bug from hiding behind the 503 — the resolver
            # only breadcrumbs the CH-query failure itself at WARNING.
            logger.exception(
                "queue_add_items_filter_mode_resolve_failed",
                queue_id=str(queue.id),
                source_type=source_type,
                project_id=str(project_id),
                error=str(exc),
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                result=(
                    "Could not resolve the selection right now — the source store "
                    "is temporarily unavailable. Please retry."
                ),
                code="source_resolve_unavailable",
            )

        next_cursor = None
        next_cursor_fingerprint = None
        if result.continuation is not None:
            continuation = result.continuation
            next_cursor = encode_list_cursor(
                resource=f"annotation_queue_bulk_{source_type}",
                scope=cursor_scope,
                query=cursor_query,
                page_size=MAX_SELECTION_CAP,
                window_start=continuation.window_start,
                window_end=continuation.window_end,
                order=continuation.order,
                seen_rows=continuation.seen_rows,
                scan_slice_start=continuation.scan_slice_start,
                scan_slice_end=continuation.scan_slice_end,
                scan_before_start_time=continuation.scan_before_start_time,
                scan_before_id=continuation.scan_before_id,
            )
            next_cursor_fingerprint = list_cursor_boundary_fingerprint(next_cursor)
        elif result.truncated:
            # Every endpoint-owned resolver supports resumable mode. Refuse a
            # silent partial write if a future resolver forgets that contract.
            logger.error(
                "queue_add_items_filter_mode_missing_continuation",
                queue_id=str(queue.id),
                source_type=source_type,
            )
            return self._gm.custom_error_response(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                result="Could not continue the selection safely. Nothing was added.",
                code="source_resolve_unavailable",
            )

        resolved_ids = result.ids
        fk_field = get_fk_field_name(source_type)
        _add_items_deadline_checkpoint(deadline)
        # The read policy zeroes a max_execution_time query setting; only this
        # context makes ClickHouse stop a statement at the request deadline.
        with application_read_context(
            execution_cap_ms=(
                deadline.remaining_ms(floor_ms=1) if deadline is not None else None
            )
        ):
            (
                available_ids,
                unavailable_count,
                unavailable_error,
                previews_by_id,
            ) = filter_available_source_ids_for_annotation(
                source_type,
                resolved_ids,
                organization=request.organization,
                workspace=getattr(request, "workspace", None),
                project_id=project_id,
                deadline=deadline,
            )
        _add_items_deadline_checkpoint(deadline)
        errors = (
            [
                {
                    "source_type": source_type,
                    "code": "unavailable",
                    "error": unavailable_error,
                }
            ]
            if unavailable_error
            else []
        )

        # Duplicate detection in a single IN query — cheaper than per-row
        # .exists() checks for large resolved sets.
        source_lookup = {f"{fk_field}_id__in": available_ids}
        if fk_field in PROJECT_SCOPED_QUEUE_FKS:
            source_lookup["project_id"] = project_id
        keep_added_items(queue, **source_lookup)
        existing_ids = {
            str(source_id)
            for source_id in QueueItem.objects.filter(
                queue=queue,
                deleted=False,
                **source_lookup,
            ).values_list(f"{fk_field}_id", flat=True)
        }
        _add_items_deadline_checkpoint(deadline)
        fresh_ids = [tid for tid in available_ids if tid not in existing_ids]
        duplicates = len(existing_ids)

        max_order = (
            QueueItem.objects.filter(queue=queue, deleted=False)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
            or 0
        )
        _add_items_deadline_checkpoint(deadline)
        items_to_create = []
        for i, tid in enumerate(fresh_ids, start=1):
            _add_items_deadline_checkpoint(deadline, index=i)
            items_to_create.append(
                QueueItem(
                    queue=queue,
                    source_type=source_type,
                    organization=request.organization,
                    workspace=(getattr(request, "workspace", None) or queue.workspace),
                    project_id=project_id,
                    # Built from roots the availability check already read, so
                    # the grid never re-reads CH to render this row (TH-7211).
                    source_preview=previews_by_id.get(tid),
                    order=max_order + i,
                    **{f"{fk_field}_id": tid},
                )
            )
        _add_items_deadline_checkpoint(deadline)

        added, new_status = _finalize_bulk_add(
            queue,
            items_to_create,
            deadline=deadline,
        )
        _add_items_deadline_checkpoint(deadline)

        logger.info(
            "queue_add_items_filter_mode",
            queue_id=str(queue.id),
            project_id=str(project_id),
            source_type=source_type,
            total_matching=result.total_matching,
            has_more=result.continuation is not None,
            exclude_count=len(exclude_ids),
            unavailable_count=unavailable_count,
            added=added,
            duplicates=duplicates,
        )

        return self._gm.success_response(
            {
                "added": added,
                "duplicates": duplicates,
                "errors": errors,
                "queue_status": new_status,
                "total_matching": result.total_matching,
                "total_matching_is_lower_bound": result.truncated,
                "has_more": result.continuation is not None,
                "next_cursor": next_cursor,
                "next_cursor_fingerprint": next_cursor_fingerprint,
            }
        )

    @validated_request(
        request_serializer=BulkRemoveItemsSerializer,
        responses={200: QueueBulkRemoveItemsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"], url_path="bulk-remove")
    def bulk_remove(self, request, queue_id=None):
        queue = self._get_queue_for_management(queue_id, request)
        if queue is None:
            return self._gm.not_found("Queue not found.")
        denied = self._require_queue_manager(queue, request)
        if denied is not None:
            return denied

        item_ids = request.validated_data["item_ids"]

        items_qs = QueueItem.objects.filter(
            id__in=item_ids,
            queue_id=queue_id,
            organization=request.organization,
            deleted=False,
        )
        return self._gm.success_response(
            self._soft_delete_items_and_children(
                items_qs, queue, dry_run=request.validated_data["dry_run"]
            )
        )

    # ------------------------------------------------------------------
    # Phase 3A: Annotation actions
    # ------------------------------------------------------------------

    def _get_next_pending_item(
        self,
        queue_id,
        exclude_id=None,
        exclude_ids=None,
        user=None,
        review_status=None,
        exclude_review_status=None,
        include_completed=False,
        review_view=False,
    ):
        """Return the next work item, keeping queue order stable.

        Older clients send the entire local history as ``exclude``. Treat the
        last ID in that list as the current cursor instead of removing every
        visited item; otherwise Submit/Next can jump over skipped or pending
        rows until the page is refreshed.
        """
        now = timezone.now()
        current_item = None
        cursor_id = exclude_id
        if exclude_ids:
            cursor_id = exclude_ids[-1]
        if cursor_id:
            current_item = (
                QueueItem.objects.filter(
                    queue_id=queue_id,
                    pk=cursor_id,
                    deleted=False,
                )
                .only("id", "created_at")
                .first()
            )

        work_statuses = [
            QueueItemStatus.SKIPPED.value,
            QueueItemStatus.PENDING.value,
            QueueItemStatus.IN_PROGRESS.value,
        ]
        if include_completed:
            work_statuses.append(QueueItemStatus.COMPLETED.value)

        base_qs = QueueItem.objects.filter(
            queue_id=queue_id,
            status__in=work_statuses,
            deleted=False,
        )
        queue = AnnotationQueue.objects.filter(pk=queue_id).first()
        is_reviewer = user and _has_queue_role(
            queue_id,
            user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        is_review_mode = is_reviewer and (
            review_status == "pending_review" or review_view
        )
        if user and is_review_mode and not include_completed:
            requester_scores = _submission_model_for_queue(queue).objects.filter(
                queue_item_id=OuterRef("pk"),
                annotator=user,
                deleted=False,
            )
            base_qs = base_qs.annotate(
                _requester_has_review_score=Exists(requester_scores)
            ).filter(_requester_has_review_score=False)
        base_qs = _apply_review_status_filters_for_user(
            base_qs,
            review_status=review_status,
            exclude_review_status=exclude_review_status,
            user=user,
            is_reviewer=is_review_mode,
        )
        if (
            user
            and queue
            and not is_review_mode
            and _should_scope_navigation_by_assignment(queue, user)
        ):
            base_qs = _queue_item_user_scope(
                base_qs,
                user,
                include_unassigned=_can_take_unassigned_default_items(queue, user),
            )
        if user and not is_reviewer and review_status != "pending_review":
            base_qs = _scope_targeted_rework_items(base_qs, user)
        if not is_review_mode and not include_completed:
            base_qs = _without_full_pairs(base_qs, queue, user)

        # Exclude items reserved by others (unless expired)
        available_qs = base_qs.filter(
            Q(reserved_by__isnull=True)
            | Q(reserved_by=user)
            | Q(reservation_expires_at__lt=now)
        )

        if current_item:
            return _queue_items_after_work_cursor(available_qs, current_item).first()

        rework_item = (
            available_qs.filter(review_status="rejected")
            .order_by(*QUEUE_ITEM_WORK_ORDERING)
            .first()
        )
        if rework_item:
            return rework_item

        return available_qs.order_by(*QUEUE_ITEM_WORK_ORDERING).first()

    @validated_request(
        request_serializer=SubmitAnnotationsSerializer,
        responses={200: QueueSubmitAnnotationsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="annotations/submit")
    def submit_annotations(self, request, queue_id=None, pk=None):
        """Submit or update annotations for a queue item."""
        # Only allow annotation when queue is active
        try:
            queue = AnnotationQueue.objects.get(
                pk=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except AnnotationQueue.DoesNotExist:
            return self._gm.not_found("Queue not found.")

        try:
            item = QueueItem.objects.select_related(
                "queue", "organization", "workspace"
            ).get(
                pk=pk,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            return self._gm.bad_request(PAIRWISE_VOTE_ONLY_ERROR)

        is_completed_skipped_retry = (
            queue.status == AnnotationQueueStatusChoices.COMPLETED.value
            and item.status == QueueItemStatus.SKIPPED.value
        )
        is_completed_item_edit = (
            queue.status == AnnotationQueueStatusChoices.COMPLETED.value
            and item.status == QueueItemStatus.COMPLETED.value
        )
        if (
            queue.status != AnnotationQueueStatusChoices.ACTIVE.value
            and not is_completed_skipped_retry
            and not is_completed_item_edit
        ):
            return self._gm.bad_request(
                "Annotations can only be submitted when the queue is active."
            )

        # _has_queue_role (not _has_explicit_queue_role): org/workspace admins
        # are manager-equivalent, so they can annotate without an explicit role.
        if not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only queue annotators or managers can annotate items."
            )

        if _targeted_rework_denies_user(
            item,
            request.user,
            allow_reviewer_override=True,
        ):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )

        item_scores = _scores_for_queue_item(item)
        item_has_submitted_scores = item_scores.exists()
        user_has_submitted_score = item_scores.filter(annotator=request.user).exists()
        user_is_assigned_to_item = (
            item.assigned_to_id == request.user.id
            or QueueItemAssignment.objects.filter(
                queue_item=item,
                user=request.user,
                deleted=False,
            ).exists()
        )
        user_can_start_missing_review_annotation = (
            item_has_submitted_scores
            and not user_has_submitted_score
            and (
                user_is_assigned_to_item
                or _has_queue_role(
                    queue_id,
                    request.user,
                    AnnotatorRole.ANNOTATOR.value,
                    AnnotatorRole.MANAGER.value,
                )
            )
        )
        if (
            queue.requires_review
            and item.review_status == "pending_review"
            and not _has_open_rework_for_user(item, request.user)
            and not user_can_start_missing_review_annotation
        ):
            return self._gm.bad_request(
                "This item is waiting for review. It can be edited after a "
                "reviewer requests changes."
            )

        assignment_denial_reason = _manual_assignment_denial_reason(
            queue,
            item,
            request.user,
        )
        if assignment_denial_reason:
            return self._gm.forbidden_response(assignment_denial_reason)

        data = request.validated_data
        annotations_data = data["annotations"]
        legacy_notes = data.get("notes", "")
        item_notes = data.get("item_notes")
        submitted = 0

        # Score FK soft id: read the raw FK id column, NOT the related object —
        # collector trace/span/session FKs (db_constraint=False) have no PG row,
        # so getattr(item, source_fk_field) would raise DoesNotExist. The Score
        # FK is db_constraint=False too, so the bare id persists.
        source_fk_field = SCORE_SOURCE_FK_MAP.get(item.source_type)
        source_id = (
            getattr(item, f"{source_fk_field}_id", None) if source_fk_field else None
        )
        # Never stamp a stale project on a submitted score. Check the same
        # item and caller scopes used for collector-source exports.
        if item.project_id and not _queue_item_source_project_ids(
            item,
            organization=request.organization,
            workspace=getattr(request, "workspace", None) or queue.workspace,
        ):
            return self._gm.bad_request("The item's project is no longer available.")
        try:
            span_notes_target = _span_notes_target_for_queue_item(item)
        except SourceProjectScopeTooLarge:
            # A legacy item without a pin can still carry label notes. Keep
            # genuine collector read failures strict so a retry is possible.
            span_notes_target = None
        # Older clients sent one top-level `notes` field. For trace/span items that
        # can store whole-item notes, treat that legacy field as the item note so it
        # never gets copied into every label note by accident.
        if item_notes is None and legacy_notes and span_notes_target is not None:
            item_notes = legacy_notes
            label_notes_fallback = ""
        else:
            label_notes_fallback = legacy_notes

        # Pre-fetch valid label IDs for this queue
        queue_label_ids = set(
            item.queue.queue_labels.filter(deleted=False).values_list(
                "label_id", flat=True
            )
        )

        # One read for every label in the payload; this was a .get() per label
        # in the annotator's inner loop (TH-7211).
        labels_by_id = {
            label.pk: label
            for label in AnnotationsLabels.objects.filter(
                pk__in=[ann["label_id"] for ann in annotations_data], deleted=False
            )
        }

        from_agent = getattr(request, "mcp_response", False)
        if from_agent:
            refusal = _agent_annotation_refusal(
                item.queue.queue_labels.filter(deleted=False).select_related("label"),
                annotations_data,
                has_item_note=item_notes is not None,
            )
            if refusal:
                return self._gm.bad_request(refusal)

        annotations_to_save = []
        for ann_data in annotations_data:
            label_id = ann_data["label_id"]
            value = ann_data["value"]

            label = labels_by_id.get(label_id)
            if label is None:
                continue

            # Validate label belongs to this queue
            if label.pk not in queue_label_ids:
                continue

            if _annotation_value_is_blank(value):
                continue
            try:
                _validate_annotation_value_for_label(label, value)
            except ValueError as exc:
                expected = (
                    f" Send {_expected_annotation_value(label)}." if from_agent else ""
                )
                return self._gm.bad_request(f"{exc}{expected}")
            if from_agent and label.type == AnnotationTypeChoices.CATEGORICAL.value:
                # The form that the app writes and every reader expects.
                value = {"selected": _selected_options(value)}
            annotations_to_save.append((ann_data, label, value))

        # A payload may repeat a label_id. The sequential update_or_create this
        # replaces created then updated the same row, so the LAST entry won;
        # bulk_create(ignore_conflicts) would keep the FIRST and drop the rest.
        # Collapse to the last entry per label to preserve that.
        if len({label.pk for _, label, _ in annotations_to_save}) != len(
            annotations_to_save
        ):
            deduped = {}
            for ann_data, label, value in annotations_to_save:
                deduped[label.pk] = (ann_data, label, value)
            annotations_to_save = list(deduped.values())

        # Upsert every Score in three statements instead of update_or_create per
        # label, which cost a SELECT, an INSERT/UPDATE and its own savepoint each
        # — ~8 queries per label in the annotator's inner loop (TH-7211).
        #
        # Use no_workspace_objects + _id fields to avoid the LEFT JOIN on the
        # nullable workspace FK that triggers PostgreSQL's "FOR UPDATE cannot be
        # applied to the nullable side of an outer join".
        if source_id and source_fk_field and annotations_to_save:
            request_workspace = getattr(request, "workspace", None)
            # _id, not the object: item.workspace would lazy-load the FK.
            score_workspace_id = (
                request_workspace.id if request_workspace else item.workspace_id
            )
            from model_hub.utils.annotation_queue_helpers import (
                span_locators_for_queue_item,
            )

            span_trace_id, tracer_project_id = span_locators_for_queue_item(
                item,
                source_obj=span_notes_target,
                organization=request.organization,
                workspace=request_workspace,
            )
            with score_project_write(
                item.source_type,
                [tracer_project_id],
                request.organization.pk,
                workspace=request_workspace or queue.workspace,
                item=item,
            ) as using:
                if using is None:
                    return self._gm.bad_request(
                        "The item's project is no longer available."
                    )
                if queue.is_default:
                    if not hold_queue_item(item.pk):
                        return self._gm.not_found("Queue item not found.")
                    # The answers these replace may belong to no item yet.
                    attach_unlinked_scores(
                        item,
                        [label.pk for _, label, _ in annotations_to_save],
                        project_id=tracer_project_id,
                    )
                scores = Score.no_workspace_objects.using(using)
                # Scoped by queue_item so each queue review context owns its own Score
                # row even when the same annotator scores the same label across queues.
                existing_by_label = {
                    score.label_id: score
                    for score in scores.filter(
                        **{f"{source_fk_field}_id": source_id},
                        label_id__in=[label.pk for _, label, _ in annotations_to_save],
                        annotator_id=request.user.pk,
                        queue_item=item,
                        deleted=False,
                    )
                }
                now = timezone.now()
                to_create, to_update = [], []
                changed_any = False
                for ann_data, label, value in annotations_to_save:
                    per_label_notes = (
                        ann_data.get("notes", label_notes_fallback)
                        if label.allow_notes
                        else ""
                    )
                    score = existing_by_label.get(label.pk)
                    if score is None:
                        changed_any = True
                        to_create.append(
                            Score(
                                **{f"{source_fk_field}_id": source_id},
                                label_id=label.pk,
                                annotator_id=request.user.pk,
                                queue_item=item,
                                source_type=item.source_type,
                                value=value,
                                score_source="human",
                                notes=per_label_notes,
                                organization=request.organization,
                                # bulk_create skips the post_save tenancy backfill.
                                # With a request workspace this is the value that
                                # backfill would have written; with none it writes
                                # item.workspace_id where the old path left NULL —
                                # a deliberate improvement, not an equivalence, and
                                # the same expression QueueItemNote uses below.
                                workspace_id=score_workspace_id,
                                # The locator rolls a span score up to its trace.
                                **(
                                    {"trace_id": span_trace_id} if span_trace_id else {}
                                ),
                                # Denormalized tracer project id (QueueItem.project is
                                # the tracer.Project; null for non-tracer sources).
                                tracer_project_id=tracer_project_id or None,
                            )
                        )
                    else:
                        needs_trace_backfill = bool(
                            span_trace_id and not score.trace_id
                        )
                        needs_project_update = bool(
                            tracer_project_id
                            and str(score.tracer_project_id or "")
                            != str(tracer_project_id)
                        )
                        value_changed = is_changed_answer([score.value], value)
                        unchanged = (
                            not value_changed
                            and (score.notes or "") == (per_label_notes or "")
                            and score.source_type == item.source_type
                            and score.score_source == "human"
                            and score.organization_id == request.organization.pk
                            and not needs_trace_backfill
                            and not needs_project_update
                        )
                        if unchanged:
                            continue
                        # Score.save() writes value_history and bulk_update skips
                        # it. The row just read IS the previous version, so the entry
                        # is built here rather than re-reading it as save() must.
                        if value_changed:
                            changed_any = True
                            score.value_history = Score.appended_value_history(
                                score.value,
                                score.value_history,
                                score.updated_at or score.created_at,
                            )
                        score.source_type = item.source_type
                        score.value = value
                        score.score_source = "human"
                        score.notes = per_label_notes
                        score.organization = request.organization
                        if span_trace_id and not score.trace_id:
                            score.trace_id = span_trace_id
                        if tracer_project_id:
                            score.tracer_project_id = tracer_project_id
                        # bulk_update does not honour auto_now.
                        score.updated_at = now
                        to_update.append(score)

                # Preserve the workspace-independent scope for both bulk writes.
                if to_create:
                    # A concurrent submit of the same label can win the race; the
                    # partial unique index on (source, label, annotator,
                    # queue_item) WHERE NOT deleted makes that a no-op, not a 500.
                    scores.bulk_create(to_create, ignore_conflicts=True)
                if to_update:
                    scores.bulk_update(
                        to_update,
                        [
                            "source_type",
                            "value",
                            "value_history",
                            "score_source",
                            "notes",
                            "organization",
                            "trace_id",
                            "tracer_project_id",
                            "updated_at",
                        ],
                    )
                if changed_any:
                    reopen_approved_item(item)
            # Labels accepted for this item. Every one of them ends up with a
            # live Score row, so this is not inflated by the ignore_conflicts
            # drop above — but in that race the surviving row holds the
            # concurrent request's value, not this one's. Deliberately not
            # verified with a COUNT: that would add a query to the inner loop
            # this change exists to shrink, to correct a number only a
            # self-conflicting double-submit can skew.
            submitted = len(annotations_to_save)

        if item_notes is not None:
            if item_notes:
                QueueItemNote.no_workspace_objects.update_or_create(
                    queue_item=item,
                    annotator=request.user,
                    deleted=False,
                    defaults={
                        "notes": item_notes,
                        "organization": request.organization,
                        "workspace": getattr(request, "workspace", None)
                        or item.workspace,
                    },
                )
            else:
                now = timezone.now()
                QueueItemNote.no_workspace_objects.filter(
                    queue_item=item,
                    annotator=request.user,
                    deleted=False,
                ).update(deleted=True, deleted_at=now, updated_at=now)

        if (
            span_notes_target is not None
            and item_notes is not None
            and _user_exclusively_in_org(request.user, request.organization)
        ):
            # `span_notes_target` is a Django ObservationSpan (span-source items)
            # or a CHSpan (trace-source items, root loaded from CH); both expose a
            # string `.id`. SpanNotes.span is a db_constraint=False soft FK, so the
            # write must NOT gate on a PG ObservationSpan lookup — a CH-only
            # collector span has no PG row, and the PG tracer tables are dropped.
            # Write the soft id directly; the try/except stays defensive.
            from django.db import IntegrityError

            target_id = span_notes_target.id
            target_project_id = (
                getattr(span_notes_target, "project_id", None)
                or item.project_id
                or item.queue.project_id
            )
            existing_qs = SpanNotes.objects.filter(
                Q(organization=request.organization) | Q(organization__isnull=True),
                span_id=target_id,
                created_by_user=request.user,
            )
            if target_project_id is not None:
                existing_qs = existing_qs.filter(
                    Q(project_id=target_project_id) | Q(project_id__isnull=True)
                )
            if item_notes:
                try:
                    span_note = existing_qs.first()
                    if span_note is not None:
                        span_note.notes = item_notes
                        span_note.created_by_annotator = request.user.email
                        update_fields = ["notes", "created_by_annotator"]
                        if span_note.organization_id is None:
                            span_note.organization = request.organization
                            update_fields.append("organization")
                        if (
                            span_note.project_id is None
                            and target_project_id is not None
                        ):
                            span_note.project_id = target_project_id
                            update_fields.append("project")
                        span_note.save(update_fields=update_fields)
                    else:
                        SpanNotes.objects.create(
                            span_id=target_id,
                            created_by_user=request.user,
                            organization=request.organization,
                            project_id=target_project_id,
                            notes=item_notes,
                            created_by_annotator=request.user.email,
                        )
                except IntegrityError as e:
                    logger.warning(
                        "span_notes_integrity_error",
                        span_id=str(target_id),
                        queue_item_id=str(item.id),
                        error=str(e),
                    )
            else:
                existing_qs.delete()

        # Update item status to in_progress if pending
        if item.status == QueueItemStatus.PENDING.value:
            item.status = QueueItemStatus.IN_PROGRESS.value
            item.save(update_fields=["status", "updated_at"])

        # A refusal or failed notes read must leave a completed queue closed.
        if is_completed_skipped_retry:
            queue.status = AnnotationQueueStatusChoices.ACTIVE.value
            queue.save(update_fields=["status", "updated_at"])

        return self._gm.success_response({"submitted": submitted})

    def _maybe_auto_complete_queue(self, queue_id):
        """Auto-complete queue if all items are done (not for default queues)."""
        remaining_count = (
            QueueItem.objects.filter(queue_id=queue_id, deleted=False)
            .exclude(status=QueueItemStatus.COMPLETED.value)
            .count()
        )
        if remaining_count == 0:
            AnnotationQueue.objects.filter(
                pk=queue_id,
                status=AnnotationQueueStatusChoices.ACTIVE.value,
                is_default=False,
            ).update(status=AnnotationQueueStatusChoices.COMPLETED.value)

    @staticmethod
    def _parse_exclude_ids(raw, current_pk=None):
        """Parse exclude IDs from request data (list or comma-separated string)."""
        if isinstance(raw, list):
            exclude_ids = [str(eid).strip() for eid in raw if str(eid).strip()]
        elif isinstance(raw, str) and raw:
            exclude_ids = [eid.strip() for eid in raw.split(",") if eid.strip()]
        else:
            exclude_ids = []
        if current_pk:
            current_id = str(current_pk)
            # Complete/skip uses the last parsed ID as the cursor. Browser
            # history can contain items visited after the current item when a
            # user navigates back, so force the submitted item to be last.
            exclude_ids = [eid for eid in exclude_ids if eid != current_id]
            exclude_ids.append(current_id)
        return exclude_ids

    def _clear_reservation(self, item):
        """Clear reservation fields on an item."""
        item.reserved_by = None
        item.reserved_at = None
        item.reservation_expires_at = None

    @validated_request(
        request_serializer=QueueItemNavigationRequestSerializer,
        responses={200: QueueNavigationResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="complete")
    def complete_item(self, request, queue_id=None, pk=None):
        """Mark item as completed and return next pending item."""
        data = request.validated_data
        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")

        queue = item.queue

        if _targeted_rework_denies_user(
            item,
            request.user,
            allow_reviewer_override=True,
        ):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )

        # Verify the requesting user has actually annotated this item.
        item_scores = _scores_for_queue_item(item)
        user_has_annotated = item_scores.filter(annotator=request.user).exists()
        if not user_has_annotated:
            return self._gm.bad_request(
                "You must submit annotations before completing."
            )

        # Multi-annotator: every required label must have enough annotator
        # submissions. This keeps reopened items incomplete when a manager adds
        # a new required label after earlier work was already marked complete.
        annotation_count = item_scores.values("annotator").distinct().count()
        has_required_label_coverage = _item_has_required_label_coverage(item)
        if (
            annotation_count >= queue.annotations_required
            and has_required_label_coverage
        ):
            if queue.requires_review:
                if _has_open_rework_for_user(item, request.user):
                    _mark_review_threads_addressed(
                        item,
                        request.user,
                        request.organization,
                        getattr(request, "workspace", None),
                    )
                item.status = QueueItemStatus.IN_PROGRESS.value
                item.review_status = "pending_review"
            else:
                item.status = QueueItemStatus.COMPLETED.value
        else:
            item.status = QueueItemStatus.IN_PROGRESS.value

        # Clear reservation
        self._clear_reservation(item)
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

        self._maybe_auto_complete_queue(queue_id)

        exclude_ids = self._parse_exclude_ids(data.get("exclude", []), current_pk=pk)

        next_item = self._get_next_pending_item(
            queue_id,
            exclude_ids=exclude_ids or None,
            user=request.user,
            exclude_review_status=data.get("exclude_review_status"),
            include_completed=_is_truthy(data.get("include_completed")),
        )
        next_item_data = QueueItemSerializer(next_item).data if next_item else None

        return self._gm.success_response(
            {
                "completed_item_id": str(pk),
                "next_item": next_item_data,
            }
        )

    @validated_request(
        request_serializer=QueueItemNavigationRequestSerializer,
        responses={200: QueueNavigationResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="skip")
    def skip_item(self, request, queue_id=None, pk=None):
        """Mark item as skipped and return next pending item."""
        data = request.validated_data
        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")

        if _targeted_rework_denies_user(
            item,
            request.user,
            allow_reviewer_override=True,
        ):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )

        if getattr(item.queue, "is_default", False):
            if not _can_skip_on_default_queue(item.queue, request):
                return self._gm.forbidden_response(
                    "You need write access to this workspace to skip items."
                )
        elif not _has_explicit_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only queue members can skip items in this queue."
            )

        # Queue managers may skip an item whoever it is assigned to. On a
        # default queue that is everyone with a manager row there.
        if (
            _queue_item_has_assignments(item)
            and not _queue_item_is_assigned_to_user(item, request.user)
            and not _is_queue_manager(item.queue, request.user)
        ):
            return self._gm.forbidden_response(
                "This item is assigned to another annotator."
            )

        now = timezone.now()
        if (
            item.reserved_by_id
            and item.reserved_by_id != request.user.pk
            and (
                item.reservation_expires_at is None or item.reservation_expires_at > now
            )
        ):
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "Item is reserved by another annotator.",
                code="item_reserved",
            )

        if item.status == QueueItemStatus.COMPLETED.value:
            return self._gm.bad_request("Completed items cannot be skipped.")

        if item.queue.requires_review and item.review_status == "pending_review":
            return self._gm.bad_request(
                "This item is waiting for review and cannot be skipped."
            )

        updated = (
            QueueItem.no_workspace_objects.filter(
                pk=item.pk,
                queue_id=item.queue_id,
                organization_id=item.organization_id,
                deleted=False,
            )
            .filter(
                Q(reserved_by__isnull=True)
                | Q(reserved_by=request.user)
                | Q(reservation_expires_at__lte=now)
            )
            .update(
                status=QueueItemStatus.SKIPPED.value,
                reserved_by=None,
                reserved_at=None,
                reservation_expires_at=None,
                updated_at=now,
            )
        )
        if not updated:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "Item is reserved by another annotator.",
                code="item_reserved",
            )

        exclude_ids = self._parse_exclude_ids(data.get("exclude", []), current_pk=pk)

        next_item = self._get_next_pending_item(
            queue_id,
            exclude_ids=exclude_ids or None,
            user=request.user,
            exclude_review_status=data.get("exclude_review_status"),
            include_completed=_is_truthy(data.get("include_completed")),
        )
        next_item_data = QueueItemSerializer(next_item).data if next_item else None

        return self._gm.success_response(
            {
                "skipped_item_id": str(pk),
                "next_item": next_item_data,
            }
        )

    @validated_request(
        query_serializer=QueueItemNextQuerySerializer,
        responses={200: QueueNextItemResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["get"], url_path="next-item")
    def next_item(self, request, queue_id=None):
        """Get the next or previous item in the queue.

        Query params:
          exclude: comma-separated item IDs to skip
          before:  item ID — returns the item immediately before this one in order
          review_status: optional review status filter (for reviewer queues)
          exclude_review_status: optional review status to omit (for annotator queues)
          include_completed: when true, navigation can visit completed items too
        """
        query_params = request.validated_query_data

        review_status = query_params.get("review_status")
        exclude_review_status = query_params.get("exclude_review_status")
        queue = AnnotationQueue.objects.filter(
            pk=queue_id,
            organization=request.organization,
            deleted=False,
        ).first()
        if queue is None:
            return self._gm.not_found("Queue not found.")
        include_completed = _is_truthy(query_params.get("include_completed")) or (
            queue.status == AnnotationQueueStatusChoices.COMPLETED.value
        )
        is_reviewer = _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        is_review_navigation = _is_review_workspace_request(
            request,
            is_reviewer=is_reviewer,
            review_status=review_status,
            query_params=query_params,
        )
        before_id = query_params.get("before")
        if before_id:
            try:
                current = QueueItem.objects.get(
                    pk=before_id, queue_id=queue_id, deleted=False
                )
            except QueueItem.DoesNotExist:
                return self._gm.success_response({"item": None})
            prev_qs = QueueItem.objects.filter(queue_id=queue_id, deleted=False)
            if not include_completed:
                prev_qs = prev_qs.filter(
                    status__in=[
                        QueueItemStatus.SKIPPED.value,
                        QueueItemStatus.PENDING.value,
                        QueueItemStatus.IN_PROGRESS.value,
                    ]
                )
            prev_qs = _apply_review_status_filters_for_user(
                prev_qs,
                review_status=review_status,
                exclude_review_status=exclude_review_status,
                user=request.user,
                is_reviewer=is_review_navigation,
            )
            if not is_review_navigation and _should_scope_navigation_by_assignment(
                queue, request.user
            ):
                prev_qs = _queue_item_user_scope(
                    prev_qs,
                    request.user,
                    include_unassigned=_can_take_unassigned_default_items(
                        queue, request.user
                    ),
                )
            if not is_reviewer and review_status != "pending_review":
                prev_qs = _scope_targeted_rework_items(prev_qs, request.user)
            if not is_review_navigation and not include_completed:
                prev_qs = _without_full_pairs(prev_qs, queue, request.user)
            prev_qs = prev_qs.filter(
                Q(reserved_by__isnull=True)
                | Q(reserved_by=request.user)
                | Q(reservation_expires_at__lt=timezone.now())
            )
            prev_item = _queue_items_before_work_cursor(prev_qs, current).first()
            item_data = QueueItemSerializer(prev_item).data if prev_item else None
            return self._gm.success_response({"item": item_data})

        exclude_ids = self._parse_exclude_ids(query_params.get("exclude") or "")
        item = self._get_next_pending_item(
            queue_id,
            exclude_ids=exclude_ids or None,
            user=request.user,
            review_status=review_status,
            exclude_review_status=exclude_review_status,
            include_completed=include_completed,
            review_view=is_review_navigation,
        )
        if not item:
            return self._gm.success_response({"item": None})

        item_data = QueueItemSerializer(item).data
        return self._gm.success_response({"item": item_data})

    def _scoped_annotate_detail_items(self, request, queue_id):
        """Queue items in ``queue_id`` visible in ``request``'s org and workspace."""
        queryset = QueueItem.no_workspace_objects.filter(
            queue_id=queue_id,
            queue__deleted=False,
            deleted=False,
        )
        if (
            request is None
            or withholds_workspace_rows(request)
            or reads_no_workspace_rows(request)
        ):
            return queryset.none()
        queryset = for_request_organization(queryset, request)
        org = getattr(request, "organization", None)
        user = getattr(request, "user", None)
        if org is None:
            if not getattr(user, "is_authenticated", False):
                return queryset.none()
            from accounts.utils import get_user_organization

            org = get_user_organization(user)
            if org is None:
                return queryset.none()
        queryset = queryset.filter(queue__organization=org)
        workspace = getattr(request, "workspace", None)
        if workspace is not None:
            if workspace.organization_id != org.pk:
                return queryset.none()
            return queryset.filter(
                organization_id=workspace.organization_id,
                queue__organization_id=workspace.organization_id,
            ).filter(
                workspace_q(workspace, "workspace", QueueItem),
                workspace_q(workspace, "queue__workspace", QueueItem),
            )
        if not self._no_workspace_read_allowed(request):
            return queryset.none()
        if user is None or not user.can_access_organization(org):
            return queryset.none()
        return queryset

    @validated_request(
        query_serializer=QueueItemAnnotateDetailQuerySerializer,
        responses={
            200: QueueAnnotateDetailResponseSerializer,
            503: ApiTextErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    @action(detail=True, methods=["get"], url_path="annotate-detail")
    def annotate_detail(self, request, queue_id=None, pk=None):
        """Get full annotation workspace data for an item."""
        query_params = request.validated_query_data
        scoped_items = self._scoped_annotate_detail_items(request, queue_id)

        try:
            # Tracer sources (trace / observation_span) resolve CH-native — no PG
            # select_related on them (a join to the dropped tracer tables would 500).
            item = scoped_items.select_related(
                "queue",
                "project",
                "dataset_row__dataset",
                "prototype_run",
                "call_execution__test_execution__run_test__organization",
                "assigned_to",
            ).get(pk=pk)
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")

        queue = item.queue
        now = timezone.now()
        include_completed = _is_truthy(query_params.get("include_completed")) or (
            queue.status == AnnotationQueueStatusChoices.COMPLETED.value
        )
        review_status = query_params.get("review_status")
        exclude_review_status = query_params.get("exclude_review_status")
        is_reviewer = _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        is_review_detail = _is_review_workspace_request(
            request,
            is_reviewer=is_reviewer,
            review_status=review_status,
            query_params=query_params,
        )
        if not is_reviewer and _targeted_rework_denies_user(item, request.user):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )
        if not is_review_detail and not is_reviewer:
            assignment_denial_reason = _manual_assignment_denial_reason(
                queue,
                item,
                request.user,
            )
            if assignment_denial_reason:
                return self._gm.forbidden_response(assignment_denial_reason)

        # Reservation logic: opt-in via ?reserve=true query param.
        reserve = _is_truthy(query_params.get("reserve"))
        # The reservation is an editing lock for the user annotating their own
        # draft. A reviewer/manager opening the review workspace, or re-opening
        # an item that already carries a review decision (reviewed_by set — e.g.
        # after request-changes), is acting as a reviewer, not the editor.
        # Granting them the lock strands the annotator who must rework the item
        # until the reservation expires. Don't reserve in those review contexts.
        if reserve and (
            is_review_detail or (is_reviewer and item.reviewed_by_id is not None)
        ):
            reserve = False
        pairwise_vote_refusal = None
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            pairwise_vote_refusal = _pairwise_vote_refusal(queue, item, request.user)
            # Whoever cannot vote on a pair must not hold it back from those who
            # can: the vote asks for the same role and assignment.
            if reserve and (
                pairwise_vote_refusal
                or not _has_queue_role(
                    queue_id,
                    request.user,
                    AnnotatorRole.ANNOTATOR.value,
                    AnnotatorRole.MANAGER.value,
                )
                or _manual_assignment_denial_reason(queue, item, request.user)
            ):
                reserve = False
        if reserve:
            reservation_expires_at = now + timedelta(
                minutes=queue.reservation_timeout_minutes or 60
            )
            # Atomic reservation to prevent race condition
            updated = (
                QueueItem.no_workspace_objects.filter(
                    pk=item.pk,
                    queue_id=item.queue_id,
                    organization_id=item.organization_id,
                    workspace_id=item.workspace_id,
                    deleted=False,
                )
                .filter(
                    Q(reserved_by__isnull=True)
                    | Q(reserved_by=request.user)
                    | Q(reservation_expires_at__lt=now)
                )
                .update(
                    reserved_by=request.user,
                    reserved_at=now,
                    reservation_expires_at=reservation_expires_at,
                    updated_at=now,
                )
            )
            if not updated:
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT,
                    "Item is reserved by another annotator.",
                    code="item_reserved",
                )
            item.reserved_by = request.user
            item.reserved_at = now
            item.reservation_expires_at = reservation_expires_at
            item.updated_at = now

        labels = (
            queue.queue_labels.filter(deleted=False)
            .select_related("label")
            .order_by("order")
        )
        # Review mode compares every annotator's scores. Outside review mode,
        # even reviewer/manager users get their own annotation draft so a
        # multi-role user can still annotate an assigned item.
        annotations_qs = _scores_for_queue_item(item).select_related(
            "label", "annotator"
        )
        raw_annotator_id = query_params.get("annotator_id") or None
        viewing_annotator_id = None
        if raw_annotator_id and is_reviewer:
            viewing_annotator_id = raw_annotator_id

        if viewing_annotator_id:
            annotations_qs = annotations_qs.filter(annotator_id=viewing_annotator_id)
        elif not is_review_detail:
            annotations_qs = annotations_qs.filter(annotator=request.user)
        annotations = annotations_qs
        # The votes on a pair are shown to the same people as scores are.
        pairwise_votes = None
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            pairwise_votes = (
                _submissions_for_queue_item(item)
                .select_related("annotator")
                .order_by("created_at", "id")
            )
            if viewing_annotator_id:
                pairwise_votes = pairwise_votes.filter(
                    annotator_id=viewing_annotator_id
                )
            elif not is_review_detail:
                pairwise_votes = pairwise_votes.filter(annotator=request.user)
        review_comments = _visible_review_comments(
            item,
            request.user,
            is_reviewer=is_reviewer,
        )
        review_threads = _visible_review_threads(
            item,
            request.user,
            is_reviewer=is_reviewer,
        )

        # One CH read for the whole workspace. The notes target, the rendered
        # content and the preview all resolve the SAME tracer source, and each
        # used to do its own point-read — three unscoped `spans FINAL` scans per
        # open on a voice trace (TH-7104). The cache reads once, pruned to the
        # item's denormalized project_id, and the serializer reuses it.
        ch_cache = CollectorSourceCache.for_items([item])

        existing_notes = ""
        span_notes = []
        span_notes_source_id = None
        span_notes_target = _span_notes_target_for_queue_item(item, ch_cache=ch_cache)
        if span_notes_target is not None:
            span_notes_source_id = span_notes_target.id
        span_notes = _item_note_payloads(
            item, span_notes_target, viewer_user_id=request.user.pk
        )
        notes_user_id = viewing_annotator_id or request.user.pk
        existing_notes = _existing_item_note_for_user(item, notes_user_id)

        # Use assigned workload when the viewer has one. Managers and default
        # queue members without one keep the full queue view.
        takes_unassigned = _can_take_unassigned_default_items(queue, request.user)
        progress_qs = scoped_items
        scoped_progress_qs = _queue_item_user_scope(
            progress_qs,
            viewing_annotator_id or request.user,
            include_unassigned=False,
        )
        if (
            viewing_annotator_id
            or scoped_progress_qs.exists()
            or not (takes_unassigned or _is_queue_manager(queue, request.user))
        ):
            progress_qs = scoped_progress_qs
        agg = progress_qs.aggregate(
            total=Count("id"),
            completed=Count("id", filter=Q(status=QueueItemStatus.COMPLETED.value)),
            before_current=Count(
                "id",
                filter=Q(created_at__gt=item.created_at)
                | Q(created_at=item.created_at, id__gt=item.id),
            ),
        )
        total = agg["total"]
        completed = agg["completed"]
        current_position = (agg["before_current"] or 0) + 1

        user_items = _queue_item_user_scope(
            scoped_items,
            viewing_annotator_id or request.user,
            include_unassigned=False,
        )
        user_current_position = None
        if user_items.filter(pk=item.pk).exists():
            user_current_position = (
                user_items.filter(
                    Q(created_at__gt=item.created_at)
                    | Q(created_at=item.created_at, id__gt=item.id)
                ).count()
                + 1
            )
        user_agg = user_items.aggregate(
            user_total=Count("id", distinct=True),
            user_completed=Count(
                "id",
                distinct=True,
                # Same annotator-facing progress semantics as /progress/.
                filter=Q(status=QueueItemStatus.COMPLETED.value)
                | Q(review_status="pending_review"),
            ),
        )

        # Adjacent items for prefetching — items the user can annotate
        # (assigned to them, or unassigned). Reviewers/managers also get
        # items assigned to others, so they can navigate the full queue
        # in view-only mode.
        if (
            is_review_detail
            or _is_queue_manager(queue, request.user)
            or (
                (queue.auto_assign or takes_unassigned)
                and not _queue_has_any_item_assignments(queue_id)
            )
        ):
            annotatable_qs = scoped_items
        else:
            annotatable_qs = _queue_item_user_scope(
                scoped_items,
                request.user,
                include_unassigned=takes_unassigned,
            )
        if not include_completed:
            annotatable_qs = annotatable_qs.filter(
                status__in=[
                    QueueItemStatus.SKIPPED.value,
                    QueueItemStatus.PENDING.value,
                    QueueItemStatus.IN_PROGRESS.value,
                ]
            )
        annotatable_qs = _apply_review_status_filters_for_user(
            annotatable_qs,
            review_status=review_status,
            exclude_review_status=exclude_review_status,
            user=request.user,
            is_reviewer=is_review_detail,
        )
        if not is_reviewer and review_status != "pending_review":
            annotatable_qs = _scope_targeted_rework_items(
                annotatable_qs,
                request.user,
            )
        if not is_review_detail and not include_completed:
            annotatable_qs = _without_full_pairs(annotatable_qs, queue, request.user)
        next_item = (
            _queue_items_after_work_cursor(annotatable_qs, item)
            .values_list("id", flat=True)
            .first()
        )
        prev_item = (
            _queue_items_before_work_cursor(annotatable_qs, item)
            .values_list("id", flat=True)
            .first()
        )

        data = {
            "item": item,
            "queue": queue,
            "labels": labels,
            "annotations": annotations,
            "pairwise_votes": pairwise_votes,
            "pairwise_vote_refusal": pairwise_vote_refusal,
            "review_comments": review_comments,
            "review_threads": review_threads,
            "existing_notes": existing_notes,
            "span_notes": span_notes,
            "span_notes_source_id": span_notes_source_id,
            "progress": {
                "total": total,
                "completed": completed,
                "current_position": current_position,
                "user_progress": {
                    "total": user_agg["user_total"],
                    "completed": user_agg["user_completed"],
                    "current_position": user_current_position,
                },
            },
            "next_item_id": str(next_item) if next_item else None,
            "prev_item_id": str(prev_item) if prev_item else None,
        }

        serializer = AnnotateDetailSerializer(
            data,
            context={
                "request": request,
                "ch_source_cache": ch_cache,
                "recording_gate": SourceRecordingGate(),
            },
        )
        try:
            payload = serializer.data
        except SourceRecordingsUnavailable:
            # No recording verdict was reached for the item's span, trace or
            # call: it is unavailable, not served without one.
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Item details are temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        score_gate = ScoreRecordingGate.for_request(request)
        score_gate.serve_queue_fields(
            item, payload, "annotations", "existing_notes", "span_notes"
        )
        score_gate.serve_queue_fields(item, payload["item"], "review_notes")
        return self._gm.success_response(payload)

    @validated_request(
        request_serializer=AssignItemsSerializer,
        responses={200: QueueAssignItemsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"], url_path="assign")
    def assign_items(self, request, queue_id=None):
        """Assign items to one or more annotators.

        Accepts:
          item_ids: list of item UUIDs (required)
          user_ids: list of user UUIDs to assign
          action:   "add" (default) | "set" | "remove"
                    add    — add users to existing assignments
                    set    — replace all assignments with the given users
                    remove — remove given users from assignments
                    If user_ids is empty with action="set", clears assignments.
        """
        queue = self._get_queue_for_management(queue_id, request)
        if queue is None:
            return self._gm.not_found("Queue not found.")

        data = request.validated_data
        item_ids = data["item_ids"]
        user_ids = data.get("user_ids", [])
        action = data.get("action", "add")

        # _has_queue_role (not _has_explicit_queue_role): org/workspace admins
        # are manager-equivalent, so they can assign without an explicit role.
        if not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only queue managers can manage queue item assignments."
            )

        if not user_ids and action == "set":
            # Clear all assignments for these items
            items = QueueItem.objects.filter(
                id__in=item_ids,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
            QueueItemAssignment.objects.filter(
                queue_item__in=items, deleted=False
            ).update(deleted=True)
            # Also clear legacy FK
            items.update(assigned_to_id=None)
            return self._gm.success_response({"assigned": 0})

        # Validate all user_ids
        user_ids_as_strings = {str(uid) for uid in user_ids}
        if (
            str(request.user.id) in user_ids_as_strings
            and getattr(queue, "is_default", False)
            and _has_queue_role(
                queue_id,
                request.user,
                AnnotatorRole.ANNOTATOR.value,
                AnnotatorRole.MANAGER.value,
            )
        ):
            _ensure_default_queue_annotator(queue, request.user)

        items = QueueItem.objects.filter(
            id__in=item_ids,
            queue_id=queue_id,
            organization=request.organization,
            deleted=False,
        )
        queue_members = AnnotationQueueAnnotator.objects.filter(
            queue=queue, user_id__in=user_ids, deleted=False
        )
        if action != "remove":
            queue_members = active_queue_annotators(queue, queue_members)
        eligible_ids = set(queue_members.values_list("user_id", flat=True))
        if action == "remove" and (former_ids := set(user_ids) - eligible_ids):
            # A former member can be removed only from work in this selection.
            eligible_ids.update(
                QueueItemAssignment.objects.filter(
                    queue_item__in=items, user_id__in=former_ids, deleted=False
                ).values_list("user_id", flat=True)
            )
            eligible_ids.update(
                items.filter(assigned_to_id__in=former_ids).values_list(
                    "assigned_to_id", flat=True
                )
            )
        for uid in user_ids:
            if uid not in eligible_ids:
                return self._gm.bad_request(
                    f"User {uid} is not an annotator in this queue."
                )

        assigned_to_by_item = dict(items.values_list("pk", "assigned_to_id"))
        item_pks = list(assigned_to_by_item)

        if action == "set":
            # Soft-delete existing assignments not in new set
            QueueItemAssignment.objects.filter(
                queue_item_id__in=item_pks, deleted=False
            ).exclude(user_id__in=user_ids).update(deleted=True)

        if action == "remove":
            QueueItemAssignment.objects.filter(
                queue_item_id__in=item_pks,
                user_id__in=user_ids,
                deleted=False,
            ).update(deleted=True)
        else:
            # add or set — create assignments
            wanted = {(item_pk, uid) for item_pk in item_pks for uid in user_ids}
            if action == "add":
                # Round robin and load balancing set only assigned_to: that
                # person gets a row too, or the step below would replace them.
                wanted.update(pair for pair in assigned_to_by_item.items() if pair[1])
            existing = set(
                QueueItemAssignment.objects.filter(
                    queue_item_id__in=item_pks,
                    user_id__in={uid for _, uid in wanted},
                    deleted=False,
                ).values_list("queue_item_id", "user_id")
            )
            to_create = [
                QueueItemAssignment(queue_item_id=item_pk, user_id=uid)
                for item_pk, uid in wanted - existing
            ]
            if to_create:
                QueueItemAssignment.objects.bulk_create(
                    to_create, ignore_conflicts=True
                )
            # Also restore any soft-deleted assignments
            QueueItemAssignment.objects.filter(
                queue_item_id__in=item_pks,
                user_id__in=user_ids,
                deleted=True,
            ).update(deleted=False, deleted_at=None)

        # Update legacy FK to first assigned user (backward compat).
        # Was a SELECT plus an UPDATE per item — the whole N+1 on this endpoint.
        # Now one SELECT for the batch, then one UPDATE per distinct assignee.
        # order_by("pk") is load-bearing, not tidiness: the per-item .first() it
        # replaces ran on an unordered queryset, and QuerySet.first() falls back
        # to order_by("pk") in that case, so the old code deterministically
        # picked the lowest-pk assignment. Reading the batch in the same order
        # and keeping the first row per item reproduces that exactly; without it
        # assigned_to would follow scan order and could differ between two
        # identical calls.
        first_by_item = {}
        for qi_id, user_id in (
            QueueItemAssignment.objects.filter(
                queue_item_id__in=item_pks, deleted=False
            )
            .order_by("pk")
            .values_list("queue_item_id", "user_id")
        ):
            first_by_item.setdefault(qi_id, user_id)

        pks_by_assignee = {}
        for item_pk in item_pks:
            pks_by_assignee.setdefault(first_by_item.get(item_pk), []).append(item_pk)
        for user_id, assignee_pks in pks_by_assignee.items():
            batch = QueueItem.objects.filter(pk__in=assignee_pks)
            if action == "remove" and user_id is None:
                # A legacy-only assignment to someone else is not being removed.
                batch = batch.filter(assigned_to_id__in=user_ids)
            batch.update(assigned_to_id=user_id)

        return self._gm.success_response({"assigned": len(item_pks) * len(user_ids)})

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: QueueReleaseReservationResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="release")
    def release_reservation(self, request, queue_id=None, pk=None):
        """Release reservation on an item."""
        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                queue__deleted=False,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")

        if not getattr(item.queue, "is_default", False) and not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only queue members can release item reservations in this queue."
            )

        if item.reserved_by and item.reserved_by != request.user:
            return self._gm.bad_request("You can only release your own reservation.")

        self._clear_reservation(item)
        item.save(
            update_fields=[
                "reserved_by",
                "reserved_at",
                "reservation_expires_at",
                "updated_at",
            ]
        )
        return self._gm.success_response({"released": True})

    @swagger_auto_schema(
        responses={200: QueueItemAnnotationsResponseSerializer, **ERROR_RESPONSES}
    )
    @action(detail=True, methods=["get"], url_path="annotations")
    def annotations_list(self, request, queue_id=None, pk=None):
        """List all annotations for a queue item (across all annotators)."""
        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                queue__deleted=False,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")

        is_queue_member = _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        if not is_queue_member:
            return self._gm.forbidden_response(
                "Only queue members can view annotations for this item."
            )

        is_reviewer = _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        if not is_reviewer and _targeted_rework_denies_user(item, request.user):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )
        if not is_reviewer:
            assignment_denial_reason = _manual_assignment_denial_reason(
                item.queue,
                item,
                request.user,
            )
            if assignment_denial_reason:
                return self._gm.forbidden_response(assignment_denial_reason)

        annotations = (
            _scores_for_queue_item(item)
            .select_related("annotator", "label")
            .order_by("-created_at")
        )
        if not is_reviewer:
            annotations = annotations.filter(annotator=request.user)
        annotations = list(annotations)
        serializer = ScoreSerializer(annotations, many=True)
        gate = ScoreRecordingGate.for_request(request)
        served = gate.serve_scores(annotations, list(serializer.data))
        return self._gm.success_response(served)

    def _discussion_item_and_role(self, request, queue_id, pk):
        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return None, False, self._gm.not_found("Queue item not found.")

        is_queue_member = _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        if not is_queue_member:
            return (
                None,
                False,
                self._gm.forbidden_response(
                    "Only queue members can discuss this item."
                ),
            )

        is_reviewer = _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        )
        if not _can_user_discuss_queue_item(
            item,
            request.user,
            is_reviewer=is_reviewer,
        ):
            return (
                None,
                is_reviewer,
                self._gm.forbidden_response(
                    "Only assigned annotators, reviewers, or managers can discuss this item."
                ),
            )
        return item, is_reviewer, None

    def _set_discussion_thread_status(
        self,
        request,
        *,
        queue_id,
        pk,
        thread_id,
        next_status,
    ):
        item, is_reviewer, error = self._discussion_item_and_role(
            request,
            queue_id,
            pk,
        )
        if error:
            return error

        try:
            thread_uuid = uuid.UUID(str(thread_id))
        except (TypeError, ValueError):
            return self._gm.bad_request("Invalid discussion thread.")

        thread = (
            _visible_review_threads(item, request.user, is_reviewer=is_reviewer)
            .filter(id=thread_uuid)
            .first()
        )
        if thread is None:
            return self._gm.not_found("Discussion thread not found.")
        if thread.blocking and not is_reviewer:
            return self._gm.forbidden_response(
                "Only reviewers or managers can resolve blocking review threads."
            )
        if not thread.blocking and not _can_manage_discussion_thread(
            thread,
            request.user,
            is_reviewer=is_reviewer,
        ):
            return self._gm.forbidden_response(
                "Only reviewers, managers, or the thread creator can resolve or reopen this thread."
            )

        now = timezone.now()
        update_fields = ["status", "updated_at"]
        if next_status == QueueItemReviewThread.STATUS_RESOLVED:
            thread.status = QueueItemReviewThread.STATUS_RESOLVED
            thread.resolved_by = request.user
            thread.resolved_at = now
            action = QueueItemReviewComment.ACTION_RESOLVE
            default_comment = "Resolved."
            update_fields.extend(["resolved_by", "resolved_at"])
        else:
            thread.status = QueueItemReviewThread.STATUS_REOPENED
            thread.reopened_by = request.user
            thread.reopened_at = now
            action = QueueItemReviewComment.ACTION_REOPEN
            default_comment = "Reopened."
            update_fields.extend(["reopened_by", "reopened_at"])
        thread.save(update_fields=update_fields)

        data = getattr(request, "validated_data", request.data)
        status_comment = QueueItemReviewComment.objects.create(
            thread=thread,
            queue_item=item,
            reviewer=request.user,
            label=thread.label,
            target_annotator=thread.target_annotator,
            action=action,
            comment=str(data.get("comment") or default_comment).strip()
            or default_comment,
            organization=request.organization,
            workspace=getattr(request, "workspace", None),
        )
        _notify_annotation_discussion(item, status_comment, thread)

        return self._gm.success_response(
            _discussion_payload(
                item,
                request,
                is_reviewer=is_reviewer,
                comment=status_comment,
                thread=thread,
            )
        )

    @swagger_auto_schema(
        method="get",
        responses={200: QueueDiscussionResponseSerializer, **ERROR_RESPONSES},
    )
    @validated_request(
        method="post",
        request_serializer=DiscussionCommentRequestSerializer,
        request_methods=["POST"],
        responses={200: QueueDiscussionResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["get", "post"], url_path="discussion")
    def discussion(self, request, queue_id=None, pk=None):
        """List or create non-blocking discussion comments for a queue item."""
        item, is_reviewer, error = self._discussion_item_and_role(
            request,
            queue_id,
            pk,
        )
        if error:
            return error

        if request.method == "GET":
            payload = _discussion_payload(item, request, is_reviewer=is_reviewer)
            search = (request.query_params.get("search") or "").strip()
            if search:
                comments = _visible_review_comments(
                    item,
                    request.user,
                    is_reviewer=is_reviewer,
                ).filter(action=QueueItemReviewComment.ACTION_COMMENT)
                comments = comments.filter(
                    Q(comment__icontains=search)
                    | Q(reviewer__name__icontains=search)
                    | Q(reviewer__email__icontains=search)
                    | Q(target_annotator__name__icontains=search)
                    | Q(target_annotator__email__icontains=search)
                    | Q(label__name__icontains=search)
                )
                payload["review_comments"] = QueueItemReviewCommentSerializer(
                    comments,
                    many=True,
                    context={"request": request},
                ).data
            return self._gm.success_response(payload)

        data = request.validated_data

        comment = str(data.get("comment") or "").strip()
        if not comment:
            return self._gm.bad_request("Comment text is required.")

        queue_labels = {
            str(queue_label.label_id): queue_label.label
            for queue_label in item.queue.queue_labels.filter(
                deleted=False
            ).select_related("label")
        }
        label = None
        label_id = data.get("label_id")
        if label_id:
            label = queue_labels.get(str(label_id))
            if not label:
                return self._gm.bad_request(
                    f"Label {label_id} is not part of this queue."
                )

        member_ids = _queue_member_ids(item.queue)
        target_annotator = None
        target_annotator_id = data.get("target_annotator_id")
        if target_annotator_id:
            try:
                target_uuid = uuid.UUID(str(target_annotator_id))
            except (TypeError, ValueError):
                return self._gm.bad_request("Invalid target annotator.")
            if str(target_uuid) not in member_ids:
                return self._gm.bad_request(
                    "Target annotator must be a member of this queue."
                )
            if not is_reviewer and str(target_uuid) != str(request.user.id):
                return self._gm.forbidden_response(
                    "Only reviewers or managers can target comments to another annotator."
                )
            target_annotator = User.objects.filter(pk=target_uuid).first()
            if target_annotator is None:
                return self._gm.bad_request("Target annotator not found.")

        thread = None
        thread_id = data.get("thread_id")
        if thread_id:
            try:
                thread_uuid = uuid.UUID(str(thread_id))
            except (TypeError, ValueError):
                return self._gm.bad_request("Invalid discussion thread.")
            thread = (
                _visible_review_threads(item, request.user, is_reviewer=is_reviewer)
                .filter(id=thread_uuid)
                .first()
            )
            if thread is None:
                return self._gm.not_found("Discussion thread not found.")
            if thread.blocking and not is_reviewer:
                return self._gm.forbidden_response(
                    "Only reviewers or managers can reply to blocking review threads."
                )
            label = thread.label
            target_annotator = thread.target_annotator

        raw_mentions = data.get("mentioned_user_ids", [])

        mention_ids, mention_emails = _split_mention_references(raw_mentions)
        mention_ids.update(_extract_mentioned_user_ids(comment))
        mention_emails.update(_extract_mentioned_emails(comment))
        mention_ids.update(_queue_member_ids_from_emails(item.queue, mention_emails))
        # A reply inherits the thread's target. Mention it only while that
        # user is still an active member, so a reply on a thread whose target
        # has left is not refused.
        if target_annotator is not None and str(target_annotator.id) in member_ids:
            mention_ids.add(str(target_annotator.id))
        try:
            mentioned_users = _queue_members_from_ids(item.queue, mention_ids)
        except ValueError as exc:
            return self._gm.bad_request(str(exc))

        if thread is not None:
            if thread.status == QueueItemReviewThread.STATUS_RESOLVED:
                if not _can_manage_discussion_thread(
                    thread,
                    request.user,
                    is_reviewer=is_reviewer,
                ):
                    return self._gm.forbidden_response(
                        "Only reviewers, managers, or the thread creator can reopen this thread."
                    )
                reopened_at = timezone.now()
                thread.status = QueueItemReviewThread.STATUS_REOPENED
                thread.reopened_by = request.user
                thread.reopened_at = reopened_at
                thread.save(
                    update_fields=[
                        "status",
                        "reopened_by",
                        "reopened_at",
                        "updated_at",
                    ]
                )
                QueueItemReviewComment.objects.create(
                    thread=thread,
                    queue_item=item,
                    reviewer=request.user,
                    label=label,
                    target_annotator=target_annotator,
                    action=QueueItemReviewComment.ACTION_REOPEN,
                    comment="Reopened by reply.",
                    organization=request.organization,
                    workspace=getattr(request, "workspace", None),
                )
            created_comment = QueueItemReviewComment.objects.create(
                thread=thread,
                queue_item=item,
                reviewer=request.user,
                label=label,
                target_annotator=target_annotator,
                action=QueueItemReviewComment.ACTION_COMMENT,
                comment=comment,
                organization=request.organization,
                workspace=getattr(request, "workspace", None),
            )
            if mentioned_users:
                created_comment.mentioned_users.set(mentioned_users)
        else:
            created_comment = _create_review_thread_comment(
                item=item,
                reviewer=request.user,
                label=label,
                target_annotator=target_annotator,
                action=QueueItemReviewComment.ACTION_COMMENT,
                comment=comment,
                organization=request.organization,
                workspace=getattr(request, "workspace", None),
                mentioned_users=mentioned_users,
                blocking=False,
                status=QueueItemReviewThread.STATUS_OPEN,
            )
            thread = created_comment.thread

        _notify_annotation_discussion(item, created_comment, thread)

        return self._gm.success_response(
            _discussion_payload(
                item,
                request,
                is_reviewer=is_reviewer,
                comment=created_comment,
                thread=thread,
            )
        )

    @validated_request(
        method="patch",
        request_serializer=DiscussionCommentRequestSerializer,
        request_methods=["PATCH"],
        responses={200: QueueDiscussionResponseSerializer, **ERROR_RESPONSES},
    )
    @action(
        detail=True,
        methods=["patch", "delete"],
        url_path=r"discussion/comments/(?P<comment_id>[^/.]+)",
    )
    def discussion_comment(self, request, queue_id=None, pk=None, comment_id=None):
        """Edit or delete a non-blocking discussion comment."""
        item, is_reviewer, error = self._discussion_item_and_role(
            request,
            queue_id,
            pk,
        )
        if error:
            return error

        try:
            comment_uuid = uuid.UUID(str(comment_id))
        except (TypeError, ValueError):
            return self._gm.bad_request("Invalid discussion comment.")

        comment = (
            _visible_review_comments(item, request.user, is_reviewer=is_reviewer)
            .filter(id=comment_uuid, action=QueueItemReviewComment.ACTION_COMMENT)
            .first()
        )
        if comment is None:
            return self._gm.not_found("Discussion comment not found.")
        if str(comment.reviewer_id or "") != str(request.user.id):
            return self._gm.forbidden_response(
                "Only the comment author can edit or delete this comment."
            )

        if request.method == "DELETE":
            now = timezone.now()
            comment.deleted = True
            comment.deleted_at = now
            comment.save(update_fields=["deleted", "deleted_at", "updated_at"])
            if (
                comment.thread_id
                and not QueueItemReviewComment.objects.filter(
                    thread_id=comment.thread_id,
                    deleted=False,
                ).exists()
            ):
                QueueItemReviewThread.objects.filter(pk=comment.thread_id).update(
                    deleted=True,
                    deleted_at=now,
                    updated_at=now,
                )
            return self._gm.success_response(
                _discussion_payload(item, request, is_reviewer=is_reviewer)
            )

        next_comment = str(request.validated_data.get("comment") or "").strip()
        if not next_comment:
            return self._gm.bad_request("Comment text is required.")

        raw_mentions = request.validated_data.get("mentioned_user_ids", [])
        mention_ids, mention_emails = _split_mention_references(raw_mentions)
        mention_ids.update(_extract_mentioned_user_ids(next_comment))
        mention_emails.update(_extract_mentioned_emails(next_comment))
        mention_ids.update(_queue_member_ids_from_emails(item.queue, mention_emails))
        # Keep the comment's target mentioned only while that user is still
        # an active member, so editing a comment whose target has left works.
        target_id = comment.target_annotator_id
        if target_id and str(target_id) in _queue_member_ids(item.queue):
            mention_ids.add(str(target_id))
        try:
            mentioned_users = _queue_members_from_ids(item.queue, mention_ids)
        except ValueError as exc:
            return self._gm.bad_request(str(exc))

        comment.comment = next_comment
        comment.save(update_fields=["comment", "updated_at"])
        comment.mentioned_users.set(mentioned_users)
        return self._gm.success_response(
            _discussion_payload(
                item,
                request,
                is_reviewer=is_reviewer,
                comment=comment,
                thread=comment.thread,
            )
        )

    @validated_request(
        request_serializer=DiscussionThreadStatusRequestSerializer,
        responses={200: QueueDiscussionResponseSerializer, **ERROR_RESPONSES},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"discussion/(?P<thread_id>[^/.]+)/resolve",
    )
    def resolve_discussion_thread(
        self, request, queue_id=None, pk=None, thread_id=None
    ):
        return self._set_discussion_thread_status(
            request,
            queue_id=queue_id,
            pk=pk,
            thread_id=thread_id,
            next_status=QueueItemReviewThread.STATUS_RESOLVED,
        )

    @validated_request(
        request_serializer=DiscussionThreadStatusRequestSerializer,
        responses={200: QueueDiscussionResponseSerializer, **ERROR_RESPONSES},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"discussion/(?P<thread_id>[^/.]+)/reopen",
    )
    def reopen_discussion_thread(self, request, queue_id=None, pk=None, thread_id=None):
        return self._set_discussion_thread_status(
            request,
            queue_id=queue_id,
            pk=pk,
            thread_id=thread_id,
            next_status=QueueItemReviewThread.STATUS_REOPENED,
        )

    @validated_request(
        request_serializer=DiscussionReactionRequestSerializer,
        responses={200: QueueDiscussionResponseSerializer, **ERROR_RESPONSES},
    )
    @action(
        detail=True,
        methods=["post"],
        url_path=r"discussion/comments/(?P<comment_id>[^/.]+)/reaction",
    )
    def discussion_comment_reaction(
        self,
        request,
        queue_id=None,
        pk=None,
        comment_id=None,
    ):
        """Toggle the current user's reaction on a discussion comment."""
        item, is_reviewer, error = self._discussion_item_and_role(
            request,
            queue_id,
            pk,
        )
        if error:
            return error

        try:
            comment_uuid = uuid.UUID(str(comment_id))
        except (TypeError, ValueError):
            return self._gm.bad_request("Invalid discussion comment.")

        emoji = str(request.validated_data.get("emoji") or "")
        if not _is_supported_discussion_reaction(emoji):
            return self._gm.bad_request("Unsupported reaction emoji.")

        user_id = str(request.user.id)
        with transaction.atomic():
            comment = (
                _visible_review_comments(item, request.user, is_reviewer=is_reviewer)
                .filter(id=comment_uuid, action=QueueItemReviewComment.ACTION_COMMENT)
                .select_for_update(of=("self",))
                .first()
            )
            if comment is None:
                return self._gm.not_found("Discussion comment not found.")

            reactions = dict(comment.reactions or {})
            user_ids = {str(value) for value in reactions.get(emoji, [])}
            if user_id in user_ids:
                user_ids.remove(user_id)
            else:
                user_ids.add(user_id)
            if user_ids:
                reactions[emoji] = sorted(user_ids)
            else:
                reactions.pop(emoji, None)
            comment.reactions = reactions
            comment.save(update_fields=["reactions", "updated_at"])

        return self._gm.success_response(
            _discussion_payload(
                item,
                request,
                is_reviewer=is_reviewer,
                comment=comment,
                thread=comment.thread,
            )
        )

    @validated_request(
        request_serializer=BulkReviewItemsRequestSerializer,
        responses={200: QueueBulkReviewItemsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["post"], url_path="bulk-review")
    def bulk_review(self, request, queue_id=None):
        """Approve or send back multiple pending-review items."""
        if not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only reviewers or managers can review items."
            )

        data = request.validated_data
        requested_action = data["action"]
        review_action = (
            QueueItemReviewComment.ACTION_APPROVE
            if requested_action == "approve"
            else QueueItemReviewComment.ACTION_REQUEST_CHANGES
        )
        notes = str(data.get("notes") or "").strip()
        item_ids = [str(item_id) for item_id in data["item_ids"]]
        items = list(
            QueueItem.objects.select_related("queue")
            .filter(
                id__in=item_ids,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
            .order_by("order", "created_at")
        )
        found_ids = {str(item.id) for item in items}
        errors = [
            {"item_id": item_id, "error": "Queue item not found."}
            for item_id in item_ids
            if item_id not in found_ids
        ]
        reviewed = []
        now = timezone.now()
        workspace = getattr(request, "workspace", None)
        is_approve = review_action == QueueItemReviewComment.ACTION_APPROVE

        # Validation was 4 queries per item (label set refetched per row despite
        # being one queue, two score .exists(), a blocking-thread .exists()).
        # Three queries for the whole request now (TH-7211).
        item_pks = [item.id for item in items]
        label_ids = (
            list(
                items[0]
                .queue.queue_labels.filter(deleted=False)
                .values_list("label_id", flat=True)
            )
            if items
            else []
        )
        # {queue_item_id: {annotator_id}} — same per-queue scoping as
        # _scores_for_queue_item, which this replaces for the bulk path.
        annotators_by_item: dict = {}
        if label_ids and item_pks:
            for qi_id, annotator_id in Score.objects.filter(
                queue_item_id__in=item_pks,
                label_id__in=label_ids,
                deleted=False,
            ).values_list("queue_item_id", "annotator_id"):
                annotators_by_item.setdefault(qi_id, set()).add(annotator_id)
        for qi_id, votes in _votes_for_queue_items(items).items():
            annotators_by_item[qi_id] = {vote.annotator_id for vote in votes}
        blocked_pks = (
            set(
                QueueItemReviewThread.objects.filter(
                    queue_item_id__in=item_pks,
                    blocking=True,
                    status__in=OPEN_REVIEW_THREAD_STATUSES,
                    deleted=False,
                ).values_list("queue_item_id", flat=True)
            )
            if item_pks
            else set()
        )

        eligible = []
        for item in items:
            if item.review_status != "pending_review":
                errors.append(
                    {
                        "item_id": str(item.id),
                        "error": "Only items pending review can be bulk reviewed.",
                    }
                )
                continue
            item_annotators = annotators_by_item.get(item.id, set())
            if not item_annotators:
                errors.append(
                    {
                        "item_id": str(item.id),
                        "error": "Review requires at least one submitted annotation.",
                    }
                )
                continue
            if request.user.pk in item_annotators:
                errors.append(
                    {
                        "item_id": str(item.id),
                        "error": "You cannot review your own annotation.",
                    }
                )
                continue
            if is_approve and item.id in blocked_pks:
                errors.append(
                    {
                        "item_id": str(item.id),
                        "error": "All requested changes must be addressed before approval.",
                    }
                )
                continue
            eligible.append(item)

        # Resolve prior threads for every approved item in one statement, before
        # any new thread exists — the replacement threads are created RESOLVED
        # and would not match this filter anyway, but doing it first keeps that
        # independent of the new thread's status.
        if is_approve and eligible:
            QueueItemReviewThread.objects.filter(
                queue_item_id__in=[item.id for item in eligible],
                status__in=[
                    QueueItemReviewThread.STATUS_OPEN,
                    QueueItemReviewThread.STATUS_REOPENED,
                    QueueItemReviewThread.STATUS_ADDRESSED,
                ],
                deleted=False,
            ).update(
                status=QueueItemReviewThread.STATUS_RESOLVED,
                resolved_by=request.user,
                resolved_at=now,
                updated_at=now,
            )

        # Two bulk_creates instead of two INSERTs per item; client-generated
        # UUID pks let a comment reference its thread before either is written.
        # workspace/organization passed explicitly because bulk_create skips the
        # post_save backfill in tfc/utils/signals.py — same values either way.
        new_threads, new_comments = [], []
        for item in eligible:
            if is_approve:
                item.status = QueueItemStatus.COMPLETED.value
                item.review_status = "approved"
                comment_text = notes or "Approved."
                thread_status = QueueItemReviewThread.STATUS_RESOLVED
            else:
                item.status = QueueItemStatus.IN_PROGRESS.value
                item.review_status = "rejected"
                comment_text = notes
                thread_status = QueueItemReviewThread.STATUS_OPEN

            thread = QueueItemReviewThread(
                queue_item=item,
                created_by=request.user,
                action=review_action,
                scope=_review_thread_scope(None, None),
                blocking=review_action == QueueItemReviewComment.ACTION_REQUEST_CHANGES,
                status=thread_status,
                organization=request.organization,
                workspace=workspace,
            )
            new_threads.append(thread)
            new_comments.append(
                QueueItemReviewComment(
                    thread=thread,
                    queue_item=item,
                    reviewer=request.user,
                    action=review_action,
                    comment=comment_text,
                    organization=request.organization,
                    workspace=workspace,
                )
            )
            item.reviewed_by = request.user
            item.reviewed_at = now
            item.review_notes = comment_text
            self._clear_reservation(item)
            # bulk_update does not honour auto_now, so updated_at is set here to
            # match what save() would have written.
            item.updated_at = now
            reviewed.append(str(item.id))

        if new_threads:
            QueueItemReviewThread.objects.bulk_create(new_threads, batch_size=500)
            QueueItemReviewComment.objects.bulk_create(new_comments, batch_size=500)

        if eligible:
            QueueItem.objects.bulk_update(
                eligible,
                [
                    "status",
                    "review_status",
                    "reviewed_by",
                    "reviewed_at",
                    "review_notes",
                    "reserved_by",
                    "reserved_at",
                    "reservation_expires_at",
                    "updated_at",
                ],
            )

        # Broadcast only, deliberately. _notify_annotation_discussion's email
        # step is unreachable here — no mentions, and the just-created thread's
        # only participant is the actor — so it spent two queries per item
        # proving recipients were empty. If that path is ever made to fire for
        # approve/request-changes, wiring it in should be a deliberate call
        # about one mail per item, not inherited silently.
        for item, comment in zip(eligible, new_comments, strict=True):
            _broadcast_annotation_discussion_update(item, comment, comment.thread)

        if reviewed:
            self._maybe_auto_complete_queue(queue_id)

        return self._gm.success_response(
            {
                "reviewed": len(reviewed),
                "reviewed_item_ids": reviewed,
                "errors": errors,
                "action": requested_action,
            }
        )

    @validated_request(
        request_serializer=ReviewItemRequestSerializer,
        responses={200: QueueReviewItemResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="review")
    def review_item(self, request, queue_id=None, pk=None):
        """Approve, request changes, or leave reviewer feedback on an item."""
        # Verify requesting user has reviewer or manager role
        if not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.REVIEWER.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only reviewers or managers can review items."
            )

        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")

        data = request.validated_data

        requested_action = data.get("action")
        action_aliases = {
            "approve": QueueItemReviewComment.ACTION_APPROVE,
            "reject": QueueItemReviewComment.ACTION_REQUEST_CHANGES,
            "request_changes": QueueItemReviewComment.ACTION_REQUEST_CHANGES,
            "comment": QueueItemReviewComment.ACTION_COMMENT,
        }
        review_action = action_aliases.get(requested_action)
        if review_action is None:
            return self._gm.bad_request(
                "action must be 'approve', 'request_changes', 'reject', or 'comment'."
            )
        if (
            review_action
            in (
                QueueItemReviewComment.ACTION_APPROVE,
                QueueItemReviewComment.ACTION_REQUEST_CHANGES,
            )
            and item.review_status != "pending_review"
        ):
            return self._gm.bad_request(
                "Only items pending review can be approved or sent back."
            )

        if (
            review_action
            in (
                QueueItemReviewComment.ACTION_APPROVE,
                QueueItemReviewComment.ACTION_REQUEST_CHANGES,
            )
            and _submissions_for_queue_item(item)
            .filter(annotator=request.user)
            .exists()
        ):
            return self._gm.forbidden_response("You cannot review your own annotation.")

        notes = str(data.get("notes") or "").strip()
        raw_label_comments = data.get("label_comments") or []
        if not isinstance(raw_label_comments, list):
            return self._gm.bad_request("label_comments must be a list.")

        queue_labels = {
            str(queue_label.label_id): queue_label.label
            for queue_label in item.queue.queue_labels.filter(
                deleted=False
            ).select_related("label")
        }
        queue_member_ids = _queue_member_ids(item.queue)
        item_scores = _scores_for_queue_item(item)

        label_comments = []
        for raw_comment in raw_label_comments:
            if not isinstance(raw_comment, dict):
                return self._gm.bad_request("Each label comment must be an object.")

            comment = str(raw_comment.get("comment") or "").strip()
            if not comment:
                continue

            label_id = raw_comment.get("label_id")
            if not label_id:
                return self._gm.bad_request("label_id is required for label comments.")
            label = queue_labels.get(str(label_id))
            if not label:
                return self._gm.bad_request(
                    f"Label {label_id} is not part of this queue."
                )

            target_annotator = None
            target_annotator_id = raw_comment.get("target_annotator_id")
            if not target_annotator_id:
                return self._gm.bad_request(
                    "target_annotator_id is required for label feedback."
                )
            try:
                target_uuid = uuid.UUID(str(target_annotator_id))
            except (TypeError, ValueError):
                return self._gm.bad_request("Invalid target annotator.")
            if str(target_uuid) not in queue_member_ids:
                return self._gm.bad_request(
                    "Target annotator must be a member of this queue."
                )
            target_annotator = User.objects.filter(pk=target_uuid).first()
            if target_annotator is None:
                return self._gm.bad_request("Target annotator not found.")
            if not item_scores.filter(
                label=label,
                annotator=target_annotator,
            ).exists():
                return self._gm.bad_request(
                    "Target annotator has not submitted this label."
                )

            label_comments.append(
                {
                    "label": label,
                    "target_annotator": target_annotator,
                    "comment": comment,
                }
            )

        has_feedback = bool(notes or label_comments)
        if (
            review_action == QueueItemReviewComment.ACTION_REQUEST_CHANGES
            and not has_feedback
        ):
            return self._gm.bad_request("Feedback is required when requesting changes.")
        if review_action == QueueItemReviewComment.ACTION_COMMENT and not has_feedback:
            return self._gm.bad_request("Comment text is required.")
        if not _submissions_for_queue_item(item).exists():
            return self._gm.bad_request(
                "Review requires at least one submitted annotation."
            )

        now = timezone.now()
        workspace = getattr(request, "workspace", None)
        comments_to_notify = []

        if review_action == QueueItemReviewComment.ACTION_APPROVE:
            open_blocking_threads = _open_blocking_review_threads(item)
            if open_blocking_threads.exists():
                return self._gm.bad_request(
                    "All requested changes must be addressed before approval."
                )
            item.status = QueueItemStatus.COMPLETED.value
            item.review_status = "approved"
            QueueItemReviewThread.objects.filter(
                queue_item=item,
                status__in=[
                    QueueItemReviewThread.STATUS_OPEN,
                    QueueItemReviewThread.STATUS_REOPENED,
                    QueueItemReviewThread.STATUS_ADDRESSED,
                ],
                deleted=False,
            ).update(
                status=QueueItemReviewThread.STATUS_RESOLVED,
                resolved_by=request.user,
                resolved_at=now,
                updated_at=now,
            )
        elif review_action == QueueItemReviewComment.ACTION_REQUEST_CHANGES:
            # Score-specific feedback should only route work back to the target
            # annotator. Whole-item feedback keeps the legacy rejected status.
            item.status = QueueItemStatus.IN_PROGRESS.value
            item.review_status = "pending_review" if label_comments else "rejected"

        if notes:
            overall_comment = _create_review_thread_comment(
                item=item,
                reviewer=request.user,
                action=review_action,
                comment=notes,
                organization=request.organization,
                workspace=workspace,
                # If score-specific feedback exists, the overall note is context.
                # Otherwise it is the blocking review issue for the whole item.
                blocking=(
                    review_action == QueueItemReviewComment.ACTION_REQUEST_CHANGES
                    and not label_comments
                ),
                status=(
                    QueueItemReviewThread.STATUS_RESOLVED
                    if review_action == QueueItemReviewComment.ACTION_APPROVE
                    else QueueItemReviewThread.STATUS_OPEN
                ),
            )
            if not label_comments:
                comments_to_notify.append(overall_comment)
        elif review_action == QueueItemReviewComment.ACTION_APPROVE:
            approve_comment = _create_review_thread_comment(
                item=item,
                reviewer=request.user,
                action=review_action,
                comment="Approved.",
                organization=request.organization,
                workspace=workspace,
                blocking=False,
                status=QueueItemReviewThread.STATUS_RESOLVED,
            )
            comments_to_notify.append(approve_comment)

        for label_comment in label_comments:
            created_label_comment = _create_review_thread_comment(
                item=item,
                reviewer=request.user,
                label=label_comment["label"],
                target_annotator=label_comment["target_annotator"],
                action=review_action,
                comment=label_comment["comment"],
                organization=request.organization,
                workspace=workspace,
                blocking=(
                    review_action == QueueItemReviewComment.ACTION_REQUEST_CHANGES
                ),
                status=(
                    QueueItemReviewThread.STATUS_OPEN
                    if review_action == QueueItemReviewComment.ACTION_REQUEST_CHANGES
                    else QueueItemReviewThread.STATUS_RESOLVED
                ),
            )
            comments_to_notify.append(created_label_comment)

        if review_action != QueueItemReviewComment.ACTION_COMMENT:
            item.reviewed_by = request.user
            item.reviewed_at = now
            if notes:
                item.review_notes = notes
            elif label_comments:
                count = len(label_comments)
                suffix = "score" if count == 1 else "scores"
                item.review_notes = (
                    f"Reviewer requested changes on {count} annotation {suffix}."
                )
            else:
                item.review_notes = ""
            self._clear_reservation(item)
            item.save(
                update_fields=[
                    "status",
                    "review_status",
                    "reviewed_by",
                    "reviewed_at",
                    "review_notes",
                    "reserved_by",
                    "reserved_at",
                    "reservation_expires_at",
                    "updated_at",
                ]
            )

        for created_comment in comments_to_notify:
            _notify_annotation_discussion(
                item,
                created_comment,
                created_comment.thread,
            )

        # Auto-complete queue check
        if review_action == QueueItemReviewComment.ACTION_APPROVE:
            self._maybe_auto_complete_queue(queue_id)

        next_review_status = "pending_review" if item.queue.requires_review else None
        next_item = self._get_next_pending_item(
            queue_id,
            exclude_id=pk,
            user=request.user,
            review_status=next_review_status,
        )
        next_item_data = QueueItemSerializer(next_item).data if next_item else None
        review_comments = _visible_review_comments(
            item,
            request.user,
            is_reviewer=True,
        )
        review_threads = _visible_review_threads(
            item,
            request.user,
            is_reviewer=True,
        )

        return self._gm.success_response(
            {
                "reviewed_item_id": str(pk),
                "action": review_action,
                "next_item": next_item_data,
                "review_comments": QueueItemReviewCommentSerializer(
                    review_comments,
                    many=True,
                    context={"request": request},
                ).data,
                "review_threads": QueueItemReviewThreadSerializer(
                    review_threads,
                    many=True,
                    context={"request": request},
                ).data,
            }
        )

    @validated_request(
        request_serializer=ImportAnnotationsSerializer,
        responses={200: QueueImportAnnotationsResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="annotations/import")
    def import_annotations(self, request, queue_id=None, pk=None):
        """Import annotations from external sources."""
        try:
            queue = AnnotationQueue.objects.get(
                pk=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except AnnotationQueue.DoesNotExist:
            return self._gm.not_found("Queue not found.")

        try:
            item = QueueItem.objects.select_related("queue").get(
                pk=pk,
                queue_id=queue_id,
                organization=request.organization,
                deleted=False,
            )
        except QueueItem.DoesNotExist:
            return self._gm.not_found("Queue item not found.")
        if item.source_type == PAIRWISE_SOURCE_TYPE:
            return self._gm.bad_request(PAIRWISE_VOTE_ONLY_ERROR)

        # Same status rule as submit, minus the skipped-item retry: an import
        # never reactivates a completed queue.
        is_completed_item_edit = (
            queue.status == AnnotationQueueStatusChoices.COMPLETED.value
            and item.status == QueueItemStatus.COMPLETED.value
        )
        if (
            queue.status != AnnotationQueueStatusChoices.ACTIVE.value
            and not is_completed_item_edit
        ):
            return self._gm.bad_request(
                "Annotations can only be imported when the queue is active."
            )

        # _has_queue_role: org/workspace admins count as managers, as in submit.
        if not _has_queue_role(
            queue_id,
            request.user,
            AnnotatorRole.ANNOTATOR.value,
            AnnotatorRole.MANAGER.value,
        ):
            return self._gm.forbidden_response(
                "Only queue annotators or managers can import annotations."
            )

        if _targeted_rework_denies_user(
            item,
            request.user,
            allow_reviewer_override=True,
        ):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )

        data = request.validated_data
        annotations_data = data["annotations"]
        annotator_id = data.get("annotator_id")

        # Imports are always recorded as imported scores. Checked for every
        # entry before any write so a mixed payload writes nothing.
        for ann_data in annotations_data:
            requested_source = ann_data.get("score_source")
            if requested_source and requested_source != ScoreSource.IMPORTED.value:
                return self._gm.bad_request(
                    "score_source must be 'imported' for imported annotations."
                )

        annotator = request.user
        if annotator_id and str(annotator_id) == str(request.user.pk):
            annotator_id = None
        if annotator_id:
            if not _is_queue_manager(item.queue, request.user):
                return self._gm.forbidden_response(
                    "Only queue managers can import annotations for another annotator."
                )
            try:
                # Same scope rule as the other queue paths, which includes
                # organization admins with global workspace access.
                annotator = annotation_queue_scope_users(item.queue).get(
                    pk=annotator_id
                )
            except User.DoesNotExist:
                return self._gm.bad_request("Annotator not found in this workspace.")
            if not _has_queue_role(
                queue_id,
                annotator,
                AnnotatorRole.ANNOTATOR.value,
                AnnotatorRole.MANAGER.value,
            ):
                return self._gm.bad_request("Annotator is not a member of this queue.")

        delegated = annotator.pk != request.user.pk
        # Only rework open for the annotator the scores are written for
        # (request.user unless delegated) lifts the review hold.
        if (
            queue.requires_review
            and item.review_status == "pending_review"
            and not _has_open_rework_for_user(item, annotator)
        ):
            return self._gm.bad_request(
                "This item is waiting for review. It can be edited after a "
                "reviewer requests changes."
            )

        # A delegated import writes scores as the target annotator, so targeted
        # rework still applies to that annotator without a reviewer override.
        if delegated and _targeted_rework_denies_user(item, annotator):
            return self._gm.forbidden_response(
                "This item was sent back to a different annotator."
            )

        reason = _manual_assignment_denial_reason(queue, item, annotator)
        if reason and delegated and not _queue_item_has_assignments(item):
            # The importing manager can claim an unassigned item for the annotator.
            reason = _manual_assignment_denial_reason(queue, item, request.user)
        if reason:
            return self._gm.forbidden_response(reason)

        delegation_log_fields = {
            "importer_id": str(request.user.pk),
            "annotator_id": str(annotator.pk),
            "queue_id": str(item.queue_id),
            "queue_item_id": str(item.pk),
        }
        if delegated:
            # Logged once delegation is authorised and before any score is
            # written, so every delegated import is recorded whatever its
            # outcome.
            logger.info(
                "annotation_import_delegated",
                **delegation_log_fields,
                requested=len(annotations_data),
            )

        # Score FK soft id: read the raw FK id column, NOT the related object —
        # collector trace/span/session FKs (db_constraint=False) have no PG row,
        # so getattr(item, source_fk_field) would raise DoesNotExist. The Score
        # FK is db_constraint=False too, so the bare id persists.
        source_fk_field = SCORE_SOURCE_FK_MAP.get(item.source_type)
        source_id = (
            getattr(item, f"{source_fk_field}_id", None) if source_fk_field else None
        )
        queue_label_ids = set(
            item.queue.queue_labels.filter(deleted=False).values_list(
                "label_id",
                flat=True,
            )
        )

        from model_hub.utils.annotation_queue_helpers import (
            span_locators_for_queue_item,
        )

        span_trace_id, import_tracer_project_id = (
            span_locators_for_queue_item(
                item,
                organization=request.organization,
                workspace=getattr(request, "workspace", None),
            )
            if source_id and source_fk_field
            else (None, item.project_id)
        )
        imported = 0
        try:
            validated_entries = []
            for ann_data in annotations_data:
                label_id = ann_data.get("label_id")
                value = ann_data.get("value")
                notes = ann_data.get("notes", "")

                if not label_id or value is None:
                    continue

                try:
                    label = AnnotationsLabels.objects.get(pk=label_id, deleted=False)
                except AnnotationsLabels.DoesNotExist:
                    continue

                if label.pk not in queue_label_ids:
                    continue
                if _annotation_value_is_blank(value):
                    continue
                try:
                    _validate_annotation_value_for_label(label, value)
                except ValueError as exc:
                    return self._gm.bad_request(str(exc))

                validated_entries.append((label, value, notes))

            if validated_entries and source_id and source_fk_field:
                score_workspace = getattr(request, "workspace", None) or item.workspace
                with score_project_write(
                    item.source_type,
                    [import_tracer_project_id],
                    request.organization.pk,
                    workspace=getattr(request, "workspace", None) or queue.workspace,
                    item=item,
                ) as using:
                    if using is None:
                        return self._gm.bad_request(
                            "The item's project is no longer available."
                        )
                    scores = Score.no_workspace_objects.using(using)
                    if queue.is_default:
                        if not hold_queue_item(item.pk):
                            return self._gm.not_found("Queue item not found.")
                        # The answers these replace may belong to no item yet.
                        attach_unlinked_scores(
                            item,
                            [label.pk for label, _, _ in validated_entries],
                            project_id=import_tracer_project_id,
                        )
                    original_values_by_label: dict[Any, Any] = (
                        dict(
                            scores.filter(
                                **{f"{source_fk_field}_id": source_id},
                                label_id__in=[
                                    label.pk for label, _, _ in validated_entries
                                ],
                                annotator_id=annotator.pk,
                                queue_item=item,
                                deleted=False,
                            ).values_list("label_id", "value")
                        )
                        if item.review_status == "approved"
                        else {}
                    )
                    final_values_by_label: dict[Any, Any] = {}
                    for label, value, notes in validated_entries:
                        final_values_by_label[label.pk] = value
                        # Scope the upsert by queue_item so an import lands in this
                        # queue's review context. Without queue_item in the lookup
                        # we'd hit the per-queue uniqueness constraint as soon as
                        # the same (source, label, annotator) is imported into a
                        # second queue.
                        scores.update_or_create(
                            **{f"{source_fk_field}_id": source_id},
                            label_id=label.pk,
                            annotator_id=annotator.pk,
                            queue_item=item,
                            deleted=False,
                            defaults={
                                "source_type": item.source_type,
                                "value": value,
                                "score_source": ScoreSource.IMPORTED.value,
                                "notes": notes,
                                "organization": request.organization,
                                "workspace": score_workspace,
                                # Denormalized trace locator for observation_span scores.
                                **(
                                    {"trace_id": span_trace_id} if span_trace_id else {}
                                ),
                                # Denormalized tracer project id (QueueItem.project
                                # is the tracer.Project; null for non-tracer
                                # sources).
                                **(
                                    {"tracer_project_id": import_tracer_project_id}
                                    if import_tracer_project_id
                                    else {}
                                ),
                            },
                        )
                    if item.review_status == "approved" and any(
                        is_changed_answer(
                            [original_values_by_label[label_id]]
                            if label_id in original_values_by_label
                            else [],
                            final_value,
                        )
                        for label_id, final_value in final_values_by_label.items()
                    ):
                        reopen_approved_item(item)
                    if item.status == QueueItemStatus.PENDING.value:
                        item.status = QueueItemStatus.IN_PROGRESS.value
                        item.save(update_fields=["status", "updated_at"])
                imported = len(validated_entries)
        finally:
            if delegated:
                # Records how many scores were written for the other
                # annotator on every exit, including a 400 before writes.
                logger.info(
                    "annotation_import_delegated_finished",
                    **delegation_log_fields,
                    imported=imported,
                )

        return self._gm.success_response({"imported": imported})


class AutomationRulePagination(ExtendedPageNumberPagination):
    """Bound one automation-rule page without changing shared pagination."""

    page_size = settings.ANNOTATION_QUEUE_AUTOMATION_DEFAULT_PAGE_SIZE
    max_page_size = settings.ANNOTATION_QUEUE_AUTOMATION_MAX_PAGE_SIZE


_AUTOMATION_RULE_READ_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
_AUTOMATION_RULE_READ_MAX_RESPONSE_UNITS = (
    settings.ANNOTATION_QUEUE_AUTOMATION_MAX_RESPONSE_UNITS
)


class AutomationRuleReadLimitExceeded(RuntimeError):
    """A rule page/detail cannot fit inside one interactive response."""


def _ensure_automation_rule_response_bounded(value):
    remaining = _AUTOMATION_RULE_READ_MAX_RESPONSE_UNITS
    stack = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, bool):
            remaining -= 4
        elif isinstance(item, str):
            remaining -= 4 * len(item) + 2
        elif isinstance(item, int | float):
            remaining -= 32
        elif isinstance(item, dict):
            remaining -= 2 + 2 * len(item)
            for key, child in item.items():
                remaining -= 4 * len(str(key)) + 2
                stack.append(child)
        elif isinstance(item, list | tuple):
            remaining -= 2 + len(item)
            stack.extend(item)
        else:
            remaining -= 4 * len(str(item)) + 2
        if remaining < 0:
            raise AutomationRuleReadLimitExceeded


def _execute_automation_rule_query_with_deadline(
    deadline, execute, sql, params, many, context
):
    remaining_ms = deadline.remaining_ms(floor_ms=1)
    context["cursor"].cursor.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (str(remaining_ms),),
    )
    result = execute(sql, params, many, context)
    deadline.remaining_ms(floor_ms=1)
    return result


@contextmanager
def _bounded_automation_rule_postgres(deadline):
    """Apply one shrinking wall to count, page, prefetch, and detail reads."""

    if connection.vendor != "postgresql":
        yield
        deadline.remaining_ms(floor_ms=1)
        return

    def execute_with_remaining_timeout(execute, sql, params, many, context):
        return _execute_automation_rule_query_with_deadline(
            deadline, execute, sql, params, many, context
        )

    with transaction.atomic():
        with connection.execute_wrapper(execute_with_remaining_timeout):
            yield
            deadline.remaining_ms(floor_ms=1)


def _bounded_automation_rule_read(view_method):
    @wraps(view_method)
    def wrapped(view, request, *args, **kwargs):
        deadline = ReadDeadline.start(_AUTOMATION_RULE_READ_WALL_MS)
        try:
            with _bounded_automation_rule_postgres(deadline):
                response = view_method(view, request, *args, **kwargs)
                if getattr(response, "status_code", 500) < 400:
                    _ensure_automation_rule_response_bounded(response.data)
            deadline.remaining_ms(floor_ms=1)
            return response
        except (
            ReadDeadlineExceeded,
            DatabaseError,
            AutomationRuleReadLimitExceeded,
        ) as exc:
            logger.warning(
                "automation_rule_read_unavailable",
                action=view_method.__name__,
                error_type=type(exc).__name__,
            )
            return view._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Automation rules are temporarily unavailable. Please retry.",
                code="automation_rule_read_unavailable",
            )

    return wrapped


class AutomationRuleViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    serializer_class = AutomationRuleSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = AutomationRulePagination
    queryset = AutomationRule.no_workspace_objects.all()
    _gm = GeneralMethods()

    def _scoped_queues(self, request):
        """Queues visible in ``request``'s organization and workspace."""
        queryset = AnnotationQueue.no_workspace_objects.filter(deleted=False)
        if (
            request is None
            or withholds_workspace_rows(request)
            or reads_no_workspace_rows(request)
        ):
            return queryset.none()
        queryset = for_request_organization(queryset, request)
        workspace = getattr(request, "workspace", None)
        if workspace is not None:
            org = getattr(request, "organization", None)
            if org is not None and workspace.organization_id != org.pk:
                return queryset.none()
            scope_q = workspace_q(workspace, "workspace", AnnotationQueue)
            queryset = queryset.filter(organization_id=workspace.organization_id)
            return queryset.filter(scope_q)
        if not self._no_workspace_read_allowed(request):
            return queryset.none()
        org = getattr(request, "organization", None)
        user = getattr(request, "user", None)
        if org is not None:
            if user is None or not user.can_access_organization(org):
                return queryset.none()
        return queryset

    def _queue_manager_error(self, request, queue_id=None):
        target_queue_id = queue_id or self.kwargs.get("queue_id")
        if not target_queue_id:
            return self._gm.not_found("Queue not found.")
        try:
            queue = self._scoped_queues(request).get(pk=target_queue_id)
        except AnnotationQueue.DoesNotExist:
            return self._gm.not_found("Queue not found.")

        if not _is_queue_manager(queue, request.user):
            return self._gm.forbidden_response(
                "Only queue managers can manage automation rules."
            )

        return None

    def get_queryset(self):
        request = getattr(self, "request", None)
        queryset = AutomationRule.no_workspace_objects.filter(
            deleted=False
        ).select_related("created_by")
        queryset = queryset.filter(queue__in=self._scoped_queues(request))
        queue_id = self.kwargs.get("queue_id")
        if queue_id:
            queryset = queryset.filter(queue_id=queue_id)
        return queryset.order_by("-created_at", "-id")

    @_bounded_automation_rule_read
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @_bounded_automation_rule_read
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        manager_error = self._queue_manager_error(request)
        if manager_error:
            return manager_error

        # Entitlement check: can this org create more automation rules?
        try:
            try:
                from ee.usage.services.entitlements import Entitlements
            except ImportError:
                Entitlements = None

            org = getattr(request, "organization", None) or request.user.organization
            current_count = AutomationRule.objects.filter(
                organization=org, deleted=False
            ).count()
            if Entitlements is not None:
                check = Entitlements.can_create(
                    str(org.id), "automation_rules", current_count
                )
                if not check.allowed:
                    return self._gm.forbidden_response(check.reason)
        except ImportError:
            pass

        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        manager_error = self._queue_manager_error(request)
        if manager_error:
            return manager_error
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.refuse_items_for_pairwise_queue(  # type: ignore[attr-defined]  # AutomationRuleSerializer
            instance.queue, serializer.validated_data
        )
        # The limit applies when a rule is switched on, not to edits of one already on.
        if not instance.enabled and serializer.validated_data.get("enabled", False):
            check = automation_rule_entitlement_check(instance)
            if check is not None and not check.allowed:
                return self._gm.forbidden_response(check.reason)
        self.perform_update(serializer)
        if getattr(instance, "_prefetched_objects_cache", None):
            instance._prefetched_objects_cache = {}
        return Response(serializer.data)

    def partial_update(self, request, *args, **kwargs):
        manager_error = self._queue_manager_error(request)
        if manager_error:
            return manager_error
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        manager_error = self._queue_manager_error(request)
        if manager_error:
            return manager_error
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        queue_id = self.kwargs.get("queue_id")
        queue = self._scoped_queues(self.request).get(pk=queue_id)
        serializer.refuse_items_for_pairwise_queue(queue, serializer.validated_data)
        serializer.save(
            queue=queue,
            organization=queue.organization,
            created_by=self.request.user,
        )

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AutomationRuleEvaluateResponseSerializer,
            202: AutomationRuleEvaluateAcceptedResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    @action(detail=True, methods=["post"], url_path="evaluate")
    def evaluate(self, request, queue_id=None, pk=None):
        """Trigger a manual rule run with a sync-or-async branch.

        Small runs (filter resolves to ≤ ``RULE_RUN_SYNC_THRESHOLD``) finish
        in the HTTP request and return 200 with the result — fast feedback
        for the common case. Large runs (mostly first-ever runs on backlogs
        or rules with wide filters) hand the work to a Temporal activity and
        return 202 immediately. The activity emails creator + queue managers
        on completion.

        The peek is a cheap dry-run (``[:cap+1]`` LIMIT, no COUNT(*)) — sub-
        100ms even on 10M+ row trace tables — so this branch costs little
        even when it ends up taking the sync path.
        """
        manager_error = self._queue_manager_error(request, queue_id=queue_id)
        if manager_error:
            return manager_error

        rules = self.get_queryset()
        if queue_id is not None:
            rules = rules.filter(queue_id=queue_id)
        try:
            rule = rules.get(pk=pk)
        except AutomationRule.DoesNotExist:
            return self._gm.not_found("Rule not found.")

        # The scheduled evaluator already filters out archived queues,
        # but the manual endpoint hadn't — would silently add orphan
        # items to a queue marked deleted. Block here with a 409 so
        # the user sees a clear error and either restores the queue
        # or moves the rule.
        if getattr(rule.queue, "deleted", False):
            return self._gm.custom_error_response(
                status_code=status.HTTP_409_CONFLICT,
                result=(
                    "Queue is archived. Restore the queue (POST "
                    "/annotation-queues/<id>/restore/) before evaluating "
                    "rules attached to it."
                ),
            )

        # The scheduled evaluator only runs switched-on rules; a manual run of
        # a switched-off rule would add items its owner turned off.
        if not rule.enabled:
            return self._gm.custom_error_response(
                status_code=status.HTTP_409_CONFLICT,
                result="This rule is switched off. Switch it on before running it.",
            )

        from model_hub.utils.annotation_queue_helpers import (
            AUTOMATION_RULE_MATCH_LIMIT,
            RULE_RUN_SYNC_THRESHOLD,
        )

        # Cheap peek: dry_run with cap=SYNC_THRESHOLD. Returns ≤ cap+1 ids
        # without doing the bulk_create/finalize work, then we branch.
        # If the peek itself errors out, fall back to the async path so
        # the user gets a clean response rather than a 500.
        try:
            peek = evaluate_rule(
                rule,
                dry_run=True,
                user=request.user,
                cap=RULE_RUN_SYNC_THRESHOLD,
            )
        except Exception as exc:
            logger.warning(
                "automation_rule_manual_peek_failed",
                rule_id=str(rule.pk),
                error=str(exc),
            )
            peek = {"truncated": True}

        if not peek.get("truncated"):
            # Small enough to handle inline — user sees the result
            # immediately, no email overhead.
            result = evaluate_rule(
                rule,
                user=request.user,
                cap=AUTOMATION_RULE_MATCH_LIMIT,
                run_now=True,
            )
            return self._gm.success_response(result)

        # Large run — hand off to Temporal. The workflow id is stable per rule,
        # so Temporal itself rejects a second "Run" click while a run for this
        # rule is still open (its default id-conflict behaviour raises
        # WorkflowAlreadyStartedError), which we surface as a 409 — no duplicate
        # workflow, no duplicate completion email. A run that has already
        # finished (closed workflow) never blocks a fresh one, so a re-run after
        # completion still works. Concurrency within a run is handled at the
        # activity: ``evaluate_rule`` holds a ``select_for_update`` on the rule
        # row and ``QueueItem`` unique constraints make the bulk_create
        # idempotent.
        from temporalio.exceptions import WorkflowAlreadyStartedError

        from tfc.temporal.drop_in.runner import start_activity_sync

        task_id = f"automation-rule-eval-{rule.pk}"

        try:
            workflow_id = start_activity_sync(
                activity_name="evaluate_rule_manual_async",
                kwargs={
                    "rule_id": str(rule.pk),
                    "triggered_by_user_id": (
                        str(request.user.id) if request.user else None
                    ),
                },
                queue="tasks_l",
                task_id=task_id,
            )
        except WorkflowAlreadyStartedError:
            # A run for this rule is already open on Temporal — refuse the
            # duplicate rather than spawning a second workflow + second email.
            return self._gm.custom_error_response(
                status_code=status.HTTP_409_CONFLICT,
                result=(
                    "A run is already in progress for this rule. "
                    "Please wait for it to finish before starting another."
                ),
            )
        except Exception as exc:
            logger.exception(
                "automation_rule_manual_run_schedule_failed",
                rule_id=str(rule.pk),
                error=str(exc),
            )
            return self._gm.internal_server_error_response(
                "Failed to schedule rule run. Please retry."
            )

        return Response(
            {
                "status": "scheduled",
                "workflow_id": workflow_id,
                "message": (
                    "Run scheduled. One run adds up to 10,000 new items. If more "
                    "are waiting, the completion email will say so and the next "
                    "run continues with them."
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @swagger_auto_schema(
        responses={200: AutomationRuleEvaluateResponseSerializer, **ERROR_RESPONSES}
    )
    @action(detail=True, methods=["get"], url_path="preview")
    def preview(self, request, queue_id=None, pk=None):
        """Preview how many items match a rule (dry run)."""
        manager_error = self._queue_manager_error(request, queue_id=queue_id)
        if manager_error:
            return manager_error

        rules = self.get_queryset()
        if queue_id is not None:
            rules = rules.filter(queue_id=queue_id)
        try:
            rule = rules.get(pk=pk)
        except AutomationRule.DoesNotExist:
            return self._gm.not_found("Rule not found.")

        result = evaluate_rule(rule, dry_run=True, user=request.user)
        return self._gm.success_response(result)


def _parse_uuid_or_none(value):
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


_EXPERIMENT_RESULT_RESERVED_KEYS = frozenset(
    {"example_id", "run_id", "experiment_id", "input", "output", "scores"}
)


def _strip_unverified_experiment_metadata(item_meta):
    """Drop unverified experiment-result fields while preserving opaque caller metadata.

    Callers may attach their own metadata to plain dataset rows, also under the
    reserved names. When a ``kind="experiment_result"`` payload fails
    tenant-scoped enrichment, strip all reserved experiment keys. Otherwise drop
    only a ``run_id`` or ``example_id`` of an existing record that did not
    resolve for this tenant/row, so cross-tenant references are never persisted.
    """
    if not isinstance(item_meta, dict) or not item_meta:
        return {}

    if item_meta.get("kind") == "experiment_result":
        cleaned = {
            k: v
            for k, v in item_meta.items()
            if k not in _EXPERIMENT_RESULT_RESERVED_KEYS
        }
        cleaned.pop("kind", None)
        return cleaned

    cleaned = dict(item_meta)
    run_uuid = _parse_uuid_or_none(cleaned.get("run_id"))
    if run_uuid is not None:
        from model_hub.models.experiments import ExperimentRun

        if ExperimentRun.no_workspace_objects.filter(pk=run_uuid).exists():
            cleaned.pop("run_id", None)
    example_uuid = _parse_uuid_or_none(cleaned.get("example_id"))
    if example_uuid is not None:
        from model_hub.models.dataset_versions import DatasetVersionItem

        if DatasetVersionItem.no_workspace_objects.filter(
            example_id=example_uuid
        ).exists():
            cleaned.pop("example_id", None)
    return cleaned


def _enrich_experiment_result_metadata(
    *, organization, workspace=None, row_obj, orig_source_id, item_meta
):
    """Capture authoritative experiment input, output, and scores for a tenant-scoped dataset row."""
    from model_hub.models.dataset_versions import DatasetVersionItem
    from model_hub.models.experiments import ExperimentRunItem

    row_pk = getattr(row_obj, "pk", None)
    row_dataset_id = getattr(row_obj, "dataset_id", None)
    if row_pk is None or row_dataset_id is None:
        return None

    # ``input``, ``output`` and ``scores`` alone are the caller's own values.
    has_explicit = item_meta.get("kind") == "experiment_result" or bool(
        item_meta.get("example_id") or item_meta.get("run_id")
    )
    alias_example_id = orig_source_id if str(orig_source_id) != str(row_pk) else None
    requested_example_id = item_meta.get("example_id") or alias_example_id
    requested_run_id = item_meta.get("run_id")
    if not has_explicit and not alias_example_id:
        return None

    # Scope strictly to the caller workspace and the already-verified row dataset.
    row_dataset = getattr(row_obj, "dataset", None)
    effective_ws_id = getattr(workspace, "pk", workspace)
    row_ws_id = (
        getattr(row_dataset, "workspace_id", None) if row_dataset is not None else None
    )
    if effective_ws_id is not None:
        if row_dataset is not None and row_ws_id != effective_ws_id:
            return None
        dvi_ws_filters = {
            "dataset_version__workspace_id": effective_ws_id,
            "dataset_version__dataset__workspace_id": effective_ws_id,
        }
        run_ws_filters = {
            "run__dataset_version__workspace_id": effective_ws_id,
            "run__dataset_version__dataset__workspace_id": effective_ws_id,
        }
    elif row_ws_id is not None:
        dvi_ws_filters = {
            "dataset_version__workspace_id": row_ws_id,
            "dataset_version__dataset__workspace_id": row_ws_id,
        }
        run_ws_filters = {
            "run__dataset_version__workspace_id": row_ws_id,
            "run__dataset_version__dataset__workspace_id": row_ws_id,
        }
    else:
        dvi_ws_filters = {
            "dataset_version__workspace__isnull": True,
            "dataset_version__dataset__workspace__isnull": True,
        }
        run_ws_filters = {
            "run__dataset_version__workspace__isnull": True,
            "run__dataset_version__dataset__workspace__isnull": True,
        }

    example_uuid = None
    if requested_example_id not in (None, ""):
        example_uuid = _parse_uuid_or_none(requested_example_id)
        if example_uuid is None:
            return None

    run_uuid = None
    if requested_run_id not in (None, ""):
        run_uuid = _parse_uuid_or_none(requested_run_id)
        if run_uuid is None:
            return None

    base_dvi_qs = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version__dataset_id=row_dataset_id,
        dataset_version__organization=organization,
        dataset_version__dataset__organization=organization,
        dataset_version__deleted=False,
        deleted=False,
        **dvi_ws_filters,
    )
    if example_uuid is not None:
        base_dvi_qs = base_dvi_qs.filter(example_id=example_uuid)

    matched_dvis = list(
        base_dvi_qs.filter(legacy_row_id=row_pk).order_by("-created_at")
    )
    if not matched_dvis:
        matched_dvis = list(
            base_dvi_qs.filter(
                legacy_row__isnull=True,
                metadata__legacy_row_id=str(row_pk),
            ).order_by("-created_at")
        )
    if not matched_dvis:
        return None

    pair_q = Q()
    dvi_by_pair = {}
    for candidate_dvi in matched_dvis:
        pair = (candidate_dvi.dataset_version_id, candidate_dvi.example_id)
        if pair not in dvi_by_pair:
            dvi_by_pair[pair] = candidate_dvi
            pair_q |= Q(
                run__dataset_version_id=candidate_dvi.dataset_version_id,
                example_id=candidate_dvi.example_id,
            )

    run_item_qs = ExperimentRunItem.no_workspace_objects.filter(
        pair_q,
        run__dataset_version__dataset_id=row_dataset_id,
        run__dataset_version__organization=organization,
        run__dataset_version__dataset__organization=organization,
        run__dataset_version__deleted=False,
        run__deleted=False,
        deleted=False,
        **run_ws_filters,
    ).select_related("run")
    if run_uuid is not None:
        run_item_qs = run_item_qs.filter(run_id=run_uuid)

    run_item = run_item_qs.order_by("-updated_at", "-created_at").first()
    if run_item is None:
        return None

    dvi = dvi_by_pair.get(
        (run_item.run.dataset_version_id, run_item.example_id),
        matched_dvis[0],
    )

    server_scores = {}
    for ref in run_item.score_refs or []:
        if isinstance(ref, dict):
            key = str(
                ref.get("metric_id")
                or ref.get("name")
                or ref.get("evaluator_version_id")
                or "score"
            )
            server_scores[key] = {
                "value": ref.get("value"),
                "status": ref.get("status"),
                "reason": ref.get("reason"),
            }

    exp_payload = {
        k: v
        for k, v in item_meta.items()
        if k not in _EXPERIMENT_RESULT_RESERVED_KEYS and k != "kind"
    }
    exp_payload["example_id"] = str(dvi.example_id)
    exp_payload["run_id"] = str(run_item.run_id)
    if getattr(run_item.run, "experiment_id", None):
        exp_payload["experiment_id"] = str(run_item.run.experiment_id)
    exp_payload["input"] = run_item.input if run_item.input is not None else dvi.input
    exp_payload["output"] = run_item.output
    exp_payload["scores"] = server_scores
    return exp_payload
