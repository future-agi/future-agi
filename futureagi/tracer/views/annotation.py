import json
from typing import Any

import structlog
from clickhouse_driver.errors import NetworkError, SocketTimeoutError
from django.contrib.auth import get_user_model
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from accounts.authentication import APIKeyAuthentication
from accounts.permissions import RefusesSupportSession
from model_hub.models.annotation_queues import QueueItem
from model_hub.models.choices import AnnotationTypeChoices, QueueItemSourceType
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.services.score_projects import score_project_write
from model_hub.utils.annotation_queue_helpers import (
    _CH_TRACE_ID_BATCH,
    _org_workspace_project_scope,
)
from model_hub.views.scores import (
    _auto_complete_queue_items,
    _auto_create_queue_items_for_default_queues,
)
from tfc.routers import force_primary
from tfc.utils.api_contracts import (
    hide_swagger_schema_for_actions,
    validated_request,
)
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.base_viewset import (
    no_rows_q,
    reads_every_workspace,
    withholds_workspace_rows,
)
from tfc.utils.general_methods import GeneralMethods
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.span_notes import SpanNotes, span_notes_readable_in
from tracer.serializers.annotation import (
    BulkAnnotationRequestSerializer,
    BulkAnnotationResponseSerializer,
    GetAnnotationLabelsQuerySerializer,
    GetAnnotationLabelsResponseSerializer,
    GetTraceAnnotationSerializer,
    GetTraceAnnotationValuesResponseSerializer,
)
from tracer.services.clickhouse.query_service import (
    AnalyticsQueryService,
)
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

logger = structlog.get_logger(__name__)

User = get_user_model()

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}

# Point read on model_hub_score FINAL: the bloom index on
# observation_span_id is off under FINAL by default. deleted and
# _peerdb_is_deleted have no skip index and stay out of PREWHERE so they
# are applied after the FINAL merge.
_ANNOTATION_POINT_READ_SETTINGS = {
    "use_skip_indexes_if_final": 1,
    "optimize_move_to_prewhere_if_final": 0,
}
_ANNOTATION_READ_CAP_MS = 5000


def _build_annotation_score_query(
    *,
    organization_id: str,
    workspace: Any,
    observation_span_id: str | None,
    root_span_ids: tuple[str, ...] = (),
    annotators_list: list[str] | None = None,
    exclude_annotators_list: list[str] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    conditions = [
        "_peerdb_is_deleted = 0",
        "deleted = 0",
        "organization_id = toUUID(%(organization_id)s)",
    ]
    params: dict[str, Any] = {"organization_id": str(organization_id)}

    if workspace:
        params["workspace_id"] = str(workspace.id)
        if getattr(workspace, "is_default", False):
            conditions.append(
                "(workspace_id = toUUID(%(workspace_id)s) OR isNull(workspace_id))"
            )
        else:
            conditions.append("workspace_id = toUUID(%(workspace_id)s)")

    if observation_span_id:
        conditions.append("observation_span_id = %(span_id)s")
        params["span_id"] = str(observation_span_id)
    elif root_span_ids:
        conditions.append("observation_span_id IN %(root_span_ids)s")
        params["root_span_ids"] = tuple(root_span_ids)
    else:
        return None

    if annotators_list:
        conditions.append("annotator_id IN %(annotator_ids)s")
        params["annotator_ids"] = tuple(annotators_list)

    if exclude_annotators_list:
        conditions.append("annotator_id NOT IN %(exclude_ids)s")
        params["exclude_ids"] = tuple(exclude_annotators_list)

    where = " AND ".join(conditions)
    query = f"""
        SELECT
            toString(id) AS id,
            toString(label_id) AS label_id,
            value,
            toString(annotator_id) AS annotator_id,
            score_source,
            created_at,
            updated_at
        FROM model_hub_score FINAL
        WHERE {where}
        ORDER BY updated_at DESC, created_at DESC
        LIMIT 500
    """
    return query, params


def _get_request_organization(request):
    return getattr(request, "organization", None) or request.user.organization


def _project_workspace_scope_q(request, project_prefix="project__"):
    workspace = getattr(request, "workspace", None)
    organization = _get_request_organization(request)
    scope = Q(**{f"{project_prefix}organization": organization})

    if not workspace and withholds_workspace_rows(request):
        # A request that reads no workspace rows reads no project.
        return no_rows_q()
    if workspace:
        workspace_field = f"{project_prefix}workspace"
        if getattr(workspace, "is_default", False):
            scope &= (
                Q(**{workspace_field: workspace})
                | Q(
                    **{
                        f"{workspace_field}__is_default": True,
                        f"{workspace_field}__organization": organization,
                    }
                )
                | Q(**{f"{workspace_field}__isnull": True})
            )
        else:
            scope &= Q(**{workspace_field: workspace})

    return scope


def _annotation_label_workspace_scope_q(request):
    workspace = getattr(request, "workspace", None)
    organization = _get_request_organization(request)
    scope = Q(organization=organization)

    if not workspace and withholds_workspace_rows(request):
        # A request that reads no workspace rows reads no label.
        return no_rows_q()
    if workspace:
        if getattr(workspace, "is_default", False):
            scope &= (
                Q(workspace=workspace)
                | Q(workspace__is_default=True, workspace__organization=organization)
                | Q(workspace__isnull=True)
            )
        else:
            scope &= Q(workspace=workspace)
    elif not reads_every_workspace(request):
        # No workspace resolved: only an organization Admin or Owner reads
        # the organization's labels; anyone else matches nothing.
        scope &= Q(pk__in=[])

    return scope


class _CollectorSpan:
    """A span that exists only in ClickHouse, with its verified project.

    Carries the fields the bulk annotation path reads off an ObservationSpan.
    It is not a model, so writes store the span id instead of a relation.
    """

    __slots__ = ("id", "pk", "project", "project_id", "trace_id")

    def __init__(self, span_id, project, trace_id):
        self.id = str(span_id)
        self.pk = self.id
        self.project = project
        self.project_id = project.id
        self.trace_id = trace_id


_SPAN_SCOPE_TOO_LARGE_ERROR = (
    "Span not found: this workspace has too many projects to look up spans"
    " recorded only by the collector"
)


_UNDER_REVIEW_ERROR = (
    "This item is waiting for review. It can be edited after a "
    "reviewer requests changes."
)


def _hold_spans_under_review(spans_by_pk: dict[str, Any], user) -> set[str]:
    """The ids of the spans whose review keeps ``user`` from annotating them.

    Bulk annotations belong to the default queue, so the review of a span's
    item there counts. As in ``annotations/submit``, an item sent back to
    another annotator takes nothing from the user, unless they review or manage
    the queue. Otherwise open rework for the user lifts the lock, and so does
    having no answer yet on an item that others answered.
    The items are held until the transaction ends: a review that starts
    meanwhile waits for the save.
    """
    from model_hub.views.annotation_queues import (
        _has_open_rework_for_user,
        _scores_for_queue_item,
        _targeted_rework_denies_user,
    )

    under_review: set[str] = set()
    items = (
        QueueItem.no_workspace_objects.select_related("queue")
        .select_for_update(of=("self",), no_key=True)
        .filter(
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id__in=list(spans_by_pk),
            organization_id__in={
                span.project.organization_id for span in spans_by_pk.values()
            },
            queue__is_default=True,
            queue__deleted=False,
            deleted=False,
        )
        .order_by("pk")
    )
    with force_primary():
        for item in items:
            span_id = str(item.observation_span_id)
            # Another project's copy of the span has a review of its own.
            project_id = item.project_id or item.queue.project_id
            if project_id and project_id != spans_by_pk[span_id].project_id:
                continue
            if not item.queue.requires_review or item.review_status != "pending_review":
                continue
            # Ahead of the rules that lift the lock: neither applies to somebody
            # the item was not sent back to.
            if _targeted_rework_denies_user(item, user, allow_reviewer_override=True):
                under_review.add(span_id)
                continue
            if _has_open_rework_for_user(item, user):
                continue
            answers = _scores_for_queue_item(item)
            if answers.exists() and not answers.filter(annotator=user).exists():
                continue
            under_review.add(span_id)
    return under_review


def _newest_copy(rows):
    """One project's copy of a span id when that project holds several (rare):
    the copy the collector wrote last. list_by_ids rows carry no ``_version``;
    ``created_at`` is the ingestion time of the row's newest version, so the
    latest of it wins. A row without it ranks below one with it. Ties fall to
    the latest start time, then the highest trace id, so the pick is fixed."""

    def freshness(row):
        arrived = row.created_at
        return (
            arrived is not None,
            arrived if arrived is not None else 0,
            row.start_time,
            str(row.trace_id),
        )

    return max(rows, key=freshness)


def _current_per_label_annotator(rows: list[dict]) -> list[dict]:
    """Keep the most recently updated row per (label, annotator)."""
    seen: set[tuple[str, str]] = set()
    current = []
    for row in rows:
        annotator_id = row.get("annotator_id")
        if annotator_id is not None:
            key = (row["annotation_label_id"], annotator_id)
            if key in seen:
                continue
            seen.add(key)
        current.append(row)
    return current


@hide_swagger_schema_for_actions(
    "list",
    "create",
    "retrieve",
    "update",
    "partial_update",
    "destroy",
)
class TraceAnnotationView(ModelViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = GetTraceAnnotationSerializer

    def _unsupported_crud_response(self):
        return Response(
            {
                "status": False,
                "detail": (
                    "TraceAnnotation CRUD is deprecated. Use "
                    "/tracer/bulk-annotation/ to write annotations and "
                    "/tracer/trace-annotation/get_annotation_values/ to read values."
                ),
            },
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def list(self, request, *args, **kwargs):
        return self._unsupported_crud_response()

    def create(self, request, *args, **kwargs):
        return self._unsupported_crud_response()

    def retrieve(self, request, *args, **kwargs):
        return self._unsupported_crud_response()

    def update(self, request, *args, **kwargs):
        return self._unsupported_crud_response()

    def partial_update(self, request, *args, **kwargs):
        return self._unsupported_crud_response()

    def destroy(self, request, *args, **kwargs):
        return self._unsupported_crud_response()

    # ------------------------------------------------------------------
    # ClickHouse helpers
    # ------------------------------------------------------------------

    def _get_annotations_from_clickhouse(
        self,
        request,
        observation_span_id,
        trace_id,
        annotators_list,
        exclude_annotators_list,
    ):
        """Fetch annotation rows from ClickHouse and format them to match
        the PG-based response.  Annotation label metadata and user emails
        are still resolved via PG because those tables are not replicated
        to ClickHouse.

        Returns a list of annotation dicts (same shape as PG path) or
        raises on failure so the caller can fall back.
        """
        analytics = AnalyticsQueryService()

        # -- Build the CH query ------------------------------------------------
        organization = _get_request_organization(request)
        workspace = getattr(request, "workspace", None)
        if not workspace and withholds_workspace_rows(request):
            # A request that reads no workspace rows reads no annotation.
            return []

        root_span_ids: tuple[str, ...] = ()
        if not observation_span_id and trace_id:
            # Match the Postgres read and trace save path: scope trace-level
            # reads to the trace's root observation span(s).
            root_span_ids = tuple(
                str(span_id)
                for span_id in ObservationSpan.objects.filter(
                    _project_workspace_scope_q(request),
                    trace_id=trace_id,
                    parent_span_id__isnull=True,
                ).values_list("id", flat=True)
            )
            if not root_span_ids:
                return []

        built = _build_annotation_score_query(
            organization_id=str(organization.id),
            workspace=workspace,
            observation_span_id=observation_span_id,
            root_span_ids=root_span_ids,
            annotators_list=annotators_list,
            exclude_annotators_list=exclude_annotators_list,
        )
        if built is None:
            return []
        query, params = built

        result = analytics.execute_ch_query(
            query,
            params,
            timeout_ms=None,
            settings=_ANNOTATION_POINT_READ_SETTINGS,
            server_execution_cap_ms=_ANNOTATION_READ_CAP_MS,
        )
        rows = result.data

        if not rows:
            return []

        # -- Resolve annotation labels and users from PG --------------------
        label_ids = {row["label_id"] for row in rows}
        labels_map = {
            str(lbl.id): lbl
            for lbl in AnnotationsLabels.objects.filter(id__in=label_ids)
        }

        user_ids = {
            row["annotator_id"]
            for row in rows
            if row.get("annotator_id")
            and row["annotator_id"] != "00000000-0000-0000-0000-000000000000"
        }
        users_map = {}
        if user_ids:
            users_map = {str(u.id): u for u in User.objects.filter(id__in=user_ids)}

        # -- Format rows ----------------------------------------------------
        annotations = []
        for row in rows:
            label = labels_map.get(row["label_id"])
            if not label:
                continue  # orphaned annotation, skip

            # Parse the value JSON from model_hub_score
            raw_val = row.get("value", "{}")
            if isinstance(raw_val, str):
                try:
                    val = json.loads(raw_val)
                except (json.JSONDecodeError, TypeError):
                    val = {}
            else:
                val = raw_val if isinstance(raw_val, dict) else {}

            # Determine the final annotation value based on label type
            final_annotation_value = None
            if label.type == AnnotationTypeChoices.CATEGORICAL.value:
                selected = val.get("selected", []) if isinstance(val, dict) else val
                final_annotation_value = selected if isinstance(selected, list) else []
            elif label.type == AnnotationTypeChoices.TEXT.value:
                final_annotation_value = (
                    val.get("text", val) if isinstance(val, dict) else val
                )
            elif label.type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
                thumb_val = val.get("value") if isinstance(val, dict) else val
                if thumb_val is not None:
                    final_annotation_value = (
                        "up" if thumb_val in (True, "up", 1, "true") else "down"
                    )
            elif label.type in [
                AnnotationTypeChoices.NUMERIC.value,
                AnnotationTypeChoices.STAR.value,
            ]:
                value_key = (
                    "value"
                    if label.type == AnnotationTypeChoices.NUMERIC.value
                    else "rating"
                )
                final_annotation_value = (
                    val.get(value_key) if isinstance(val, dict) else val
                )

            annotator_id = row.get("annotator_id")
            if annotator_id == "00000000-0000-0000-0000-000000000000":
                annotator_id = None
            user_obj = users_map.get(annotator_id) if annotator_id else None
            annotations.append(
                {
                    "id": row["id"],
                    "annotation_label_name": label.name,
                    "annotation_value": final_annotation_value,
                    "annotation_label_id": row["label_id"],
                    "annotator": user_obj.email if user_obj else None,
                    "annotator_id": str(user_obj.id) if user_obj else None,
                    "updated_by": row.get("score_source"),
                    "updated_at": row.get("updated_at"),
                    "annotation_type": label.type,
                    "settings": label.settings,
                }
            )

        return annotations

    def _get_annotations_from_postgres(
        self,
        request,
        observation_span_id,
        trace_id,
        annotators_list,
        exclude_annotators_list,
    ):
        query_params = {
            "deleted": False,
            "organization": _get_request_organization(request),
        }
        if observation_span_id:
            query_params["observation_span_id"] = observation_span_id
        elif trace_id:
            query_params["observation_span__trace_id"] = trace_id
            query_params["observation_span__parent_span_id__isnull"] = True
        else:
            return []

        queryset = Score.objects.filter(
            _project_workspace_scope_q(request, "observation_span__project__"),
            Q(tracer_project_id__isnull=True)
            | Q(tracer_project_id=F("observation_span__project_id")),
            **query_params,
        )

        if annotators_list:
            queryset = queryset.filter(annotator__in=annotators_list)

        if exclude_annotators_list:
            queryset = queryset.exclude(annotator__in=exclude_annotators_list)

        queryset = queryset.select_related("annotator", "label").order_by(
            "-updated_at", "-created_at"
        )[:500]
        result = []

        for score in queryset:
            final_annotation_value = self._extract_display_value(score)

            result.append(
                {
                    "id": str(score.id),
                    "annotation_label_name": score.label.name,
                    "annotation_value": final_annotation_value,
                    "annotation_label_id": str(score.label.id),
                    "annotator": score.annotator.email if score.annotator else None,
                    "annotator_id": str(score.annotator.id)
                    if score.annotator
                    else None,
                    "updated_by": str(score.annotator.id) if score.annotator else None,
                    "updated_at": score.updated_at,
                    "annotation_type": score.label.type,
                    "settings": score.label.settings,
                }
            )

        return result

    # ------------------------------------------------------------------
    # Main endpoint
    # ------------------------------------------------------------------

    @validated_request(
        query_serializer=GetTraceAnnotationSerializer,
        responses={200: GetTraceAnnotationValuesResponseSerializer, **ERROR_RESPONSES},
    )
    @action(detail=False, methods=["get"])
    def get_annotation_values(self, request, *args, **kwargs):
        try:
            query_params = request.validated_query_data
            observation_span_id = query_params.get("observation_span_id")
            trace_id = query_params.get("trace_id")
            annotators_list = [
                str(annotator) for annotator in query_params.get("annotators", [])
            ]
            exclude_annotators_list = [
                str(annotator)
                for annotator in query_params.get("exclude_annotators", [])
            ]
            observation_span_id = (
                str(observation_span_id) if observation_span_id else None
            )
            trace_id = str(trace_id) if trace_id else None

            own_answers_only = (
                bool(observation_span_id)
                and annotators_list == [str(request.user.id)]
                and not exclude_annotators_list
            )
            if own_answers_only:
                ch_annotations = []
            else:
                try:
                    ch_annotations = self._get_annotations_from_clickhouse(
                        request,
                        observation_span_id,
                        trace_id,
                        annotators_list,
                        exclude_annotators_list,
                    )
                except (ReadDeadlineExceeded, NetworkError, SocketTimeoutError):
                    logger.warning("annotation_values_ch_read_failed", exc_info=True)
                    ch_annotations = []
            if not ch_annotations:
                ch_annotations = self._get_annotations_from_postgres(
                    request,
                    observation_span_id,
                    trace_id,
                    annotators_list,
                    exclude_annotators_list,
                )
            notes_details = self._get_notes_from_pg(
                request,
                observation_span_id,
                annotators=annotators_list,
                exclude_annotators=exclude_annotators_list,
            )
            ch_annotations = _current_per_label_annotator(ch_annotations)
            return self._gm.success_response(
                {"annotations": ch_annotations, "notes": notes_details}
            )
        except Exception as e:
            logger.exception(f"Error in getting annotation values: {str(e)}")
            return self._gm.bad_request(f"error getting the annotation values {str(e)}")

    @staticmethod
    def _get_notes_from_pg(
        request,
        observation_span_id,
        *,
        annotators=None,
        exclude_annotators=None,
    ):
        """Fetch span notes from PostgreSQL.

        Stamped notes carry ``organization`` and ``project`` directly so both
        relational and collector-only spans stay scoped to the caller's
        organization and workspace. Legacy unstamped rows fall back to the
        relational span's project scope and ``span_notes_readable_in``.
        """

        notes_details: list[dict[str, Any]] = []
        if not observation_span_id:
            return notes_details

        organization = _get_request_organization(request)
        legacy_pg_span = ObservationSpan._base_manager.filter(
            _project_workspace_scope_q(request, "project__"),
            pk=OuterRef("span_id"),
        )
        stamped_scope = _project_workspace_scope_q(request, "project__") & Q(
            organization=organization
        )
        legacy_scope = (
            Q(project_id__isnull=True)
            & Q(Exists(legacy_pg_span))
            & span_notes_readable_in(organization)
        )
        notes = (
            SpanNotes.objects.filter(
                stamped_scope | legacy_scope,
                span_id=observation_span_id,
            )
            .select_related("created_by_user")
            .order_by("-created_at")
        )
        if annotators:
            notes = notes.filter(created_by_user_id__in=annotators)
        if exclude_annotators:
            notes = notes.exclude(created_by_user_id__in=exclude_annotators)
        for note in notes:
            notes_details.append(
                {
                    "id": str(note.id),
                    "notes": note.notes,
                    "created_by_annotator": note.created_by_annotator,
                    "created_by_user": (
                        note.created_by_user.name
                        if note.created_by_user.name
                        else note.created_by_user.email
                    ),
                    "created_by_user_id": str(note.created_by_user.id),
                    "updated_at": note.updated_at,
                }
            )
        return notes_details

    @staticmethod
    def _extract_display_value(score):
        """Extract a display-friendly value from Score's JSON value field."""
        val = score.value or {}
        label_type = score.label.type

        if label_type == AnnotationTypeChoices.CATEGORICAL.value:
            return val.get("selected", [])
        elif label_type == AnnotationTypeChoices.TEXT.value:
            return val.get("text")
        elif label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
            return val.get("value")  # "up" or "down"
        elif label_type in (
            AnnotationTypeChoices.NUMERIC.value,
            AnnotationTypeChoices.STAR.value,
        ):
            return (
                val.get("rating")
                if label_type == AnnotationTypeChoices.STAR.value
                else val.get("value")
            )
        return None


class BulkAnnotationView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated, RefusesSupportSession]

    @validated_request(
        request_serializer=BulkAnnotationRequestSerializer,
        responses={200: BulkAnnotationResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        try:
            # Initial validation
            validated_data = self._validate_request_data(request)
            if isinstance(validated_data, Response):  # Error response
                return validated_data

            records = validated_data["records"]

            # Pre-fetch all required data
            prefetch_data = self._prefetch_data(request, records)

            # Process all records
            results = self._process_records(request, records, prefetch_data)

            # Save all data in bulk
            save_results = self._save_data(
                results["annotations_to_create"],
                results["annotations_to_update"],
                results["notes_to_create"],
                request.user,
                prefetch_data["span_map"],
                organization_id=_get_request_organization(request).pk,
                workspace=getattr(request, "workspace", None),
            )
            if save_results is None:
                return self._gm.bad_request("A source project is no longer available.")

            # A span under review takes nothing of its records.
            under_review = save_results["spans_under_review"]
            errors = results["errors"] + [
                {
                    "record_index": idx,
                    "span_id": record["observation_span_id"],
                    "error": _UNDER_REVIEW_ERROR,
                }
                for idx, record in enumerate(records, start=1)
                if record["observation_span_id"] in under_review
            ]
            warnings = [
                warning
                for warning in results["warnings"]
                if warning["span_id"] not in under_review
            ]

            # Format and return response
            return self._format_response(
                annotations_created=save_results["annotations_created"],
                annotations_updated=save_results["annotations_updated"],
                notes_created=save_results["notes_created"],
                errors=errors,
                warnings=warnings,
            )

        except Exception as e:
            logger.exception(f"Error in bulk annotation processing: {str(e)}")
            return self._gm.bad_request(f"Error processing bulk annotations: {str(e)}")

    def _validate_request_data(self, request):
        """Validate the incoming request data and check global limits."""
        MAX_RECORDS = 1000

        validated_data = request.validated_data
        records = validated_data["records"]

        # Global validation: Reject if the entire payload is too large
        if len(records) > MAX_RECORDS:
            return self._gm.bad_request(
                f"Too many records. Maximum allowed: {MAX_RECORDS}"
            )

        return validated_data

    def _prefetch_data(self, request, records):
        """Pre-fetch all spans, annotation labels, and existing duplicates to avoid repeated DB hits."""
        organization = _get_request_organization(request)

        # Pre-fetch all spans
        span_ids = [
            record.get("observation_span_id")
            for record in records
            if record.get("observation_span_id")
        ]
        # Primary: SDK clients annotate spans they exported a moment ago, which
        # a lagging replica may not have yet ("Span not found" drops the record).
        span_map = {
            str(span.id): span
            for span in ObservationSpan.objects.using("default")
            .select_related("project", "project__workspace")
            .filter(
                _project_workspace_scope_q(request),
                id__in=span_ids,
            )
        }
        # Spans exported through the collector live only in ClickHouse.
        missing_span_ids = list(
            dict.fromkeys(str(s) for s in span_ids if str(s) not in span_map)
        )
        span_not_found_error = "Span not found"
        if missing_span_ids:
            ch_span_map, scope_too_large = self._resolve_collector_spans(
                request, missing_span_ids
            )
            span_map.update(ch_span_map)
            if scope_too_large:
                span_not_found_error = _SPAN_SCOPE_TOO_LARGE_ERROR
        collector_spans = [
            span for span in span_map.values() if isinstance(span, _CollectorSpan)
        ]
        relational_spans = [
            span for span in span_map.values() if not isinstance(span, _CollectorSpan)
        ]

        # Prefetch all annotation labels used in the request
        label_ids = {
            str(ann["annotation_label_id"])
            for rec in records
            for ann in rec.get("annotations", [])
        }
        annotation_label_map = {
            str(lbl.id): lbl
            for lbl in AnnotationsLabels.objects.select_related(
                "project", "workspace"
            ).filter(
                _annotation_label_workspace_scope_q(request),
                id__in=label_ids,
                deleted=False,
            )
        }

        # Collect (span, label, current_user) keys appearing in request for duplicate detection
        current_user_id = str(request.user.id)
        request_keys = {
            (
                str(rec["observation_span_id"]),
                str(ann["annotation_label_id"]),
                current_user_id,
            )
            for rec in records
            for ann in rec.get("annotations", [])
        }

        # Tuple-precise duplicate prefetch. Using ``span_id__in × label_id__in``
        # would over-fetch the cartesian product — N spans × M labels rows
        # per request, even when the user only submitted N (span, label) pairs.
        # We OR the exact (span, label) tuples instead so the query returns
        # at most ``len(request_keys)`` rows.
        if request_keys:
            tuple_filter = Q()
            for span_id, label_id, _ in request_keys:
                tuple_filter |= Q(
                    observation_span_id=span_id,
                    label_id=label_id,
                )
            # Only scores in the default review context match: ones not yet
            # attached to a queue item, or attached to a default queue's item.
            # A score on another queue's item belongs to that queue's review.
            default_review_q = Q(queue_item__isnull=True) | Q(
                queue_item__queue__is_default=True
            )
            existing_duplicates = []
            # A relational span's scores must also be of its own project: a
            # score on another project's collector-only copy of the same span
            # id stores that id too, so the join to the span alone matches it.
            # A score with no project (written before it was recorded) still
            # counts, as when scores are attached to a default queue item.
            if relational_spans:
                relational_scope = Q()
                for span in relational_spans:
                    relational_scope |= Q(
                        Q(tracer_project_id=span.project_id)
                        | Q(tracer_project_id__isnull=True),
                        observation_span_id=span.id,
                    )
                span_project_scope = _project_workspace_scope_q(
                    request, "observation_span__project__"
                )
                existing_duplicates += list(
                    Score.objects.filter(
                        span_project_scope,
                        relational_scope,
                        tuple_filter,
                        default_review_q,
                        annotator_id=request.user.id,
                        organization=organization,
                        deleted=False,
                    )
                )
            # Collector spans have no Postgres row to join: match their scores
            # on the stored span id and the verified project of the copy being
            # annotated: each project's copy of a span id has its own scores.
            if collector_spans:
                collector_scope = Q()
                for span in collector_spans:
                    collector_scope |= Q(
                        observation_span_id=span.id,
                        tracer_project_id=span.project_id,
                    )
                existing_duplicates += list(
                    Score.objects.filter(
                        collector_scope,
                        tuple_filter,
                        default_review_q,
                        annotator_id=request.user.id,
                        organization=organization,
                        deleted=False,
                    )
                )
        else:
            existing_duplicates = []

        existing_key_map = {
            (str(s.observation_span_id), str(s.label_id), str(s.annotator_id)): s
            for s in existing_duplicates
        }

        # Collect keys for note duplicate detection. We now rely exclusively on the currently
        # authenticated user's id instead of any `annotator_id` field in the payload.
        note_keys = {
            (str(rec["observation_span_id"]), current_user_id, note["text"])
            for rec in records
            for note in rec.get("notes", [])
        }

        existing_notes_set = set()
        if note_keys:
            legacy_pg_span = ObservationSpan._base_manager.filter(
                _project_workspace_scope_q(request, "project__"),
                pk=OuterRef("span_id"),
            )
            note_scope = (
                _project_workspace_scope_q(request, "project__")
                & Q(organization=organization)
            ) | (
                Q(project_id__isnull=True)
                & Q(Exists(legacy_pg_span))
                & span_notes_readable_in(organization)
            )
            existing_notes = list(
                SpanNotes.objects.filter(
                    note_scope,
                    span_id__in=[k[0] for k in note_keys],
                    created_by_annotator=current_user_id,
                    notes__in=[k[2] for k in note_keys],
                )
            )
            existing_notes_set = {
                (
                    str(n.span_id),
                    str(n.project_id) if n.project_id is not None else None,
                    n.created_by_annotator,
                    n.notes,
                )
                for n in existing_notes
            }

        return {
            "span_map": span_map,
            "annotation_label_map": annotation_label_map,
            "existing_key_map": existing_key_map,
            "existing_key_set": set(existing_key_map.keys()),
            "existing_notes_set": existing_notes_set,
            "span_not_found_error": span_not_found_error,
        }

    def _resolve_collector_spans(self, request, span_ids):
        """Resolve spans with no Postgres row from ClickHouse, scoped to the
        caller's organization and workspace. Returns ``(spans, scope_too_large)``:
        the spans keyed by the requested id, and whether the caller has more
        projects than ClickHouse lookups cover (then no span is resolved).

        Batch reads of up to ``_CH_TRACE_ID_BATCH`` ids each cover every id; a
        deleted span is absent from them, so it reads as "Span not found". For
        ids held by more than one of the caller's projects, one key-columns read
        per batch (``newest_span_projects``) names the project whose copy is
        newest, as in the single-source resolver; an id it does not return
        reads as "Span not found"."""
        from tracer.services.clickhouse.v2 import get_reader
        from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

        organization = _get_request_organization(request)
        project_ids, scope_too_large = _org_workspace_project_scope(
            organization=organization, workspace=getattr(request, "workspace", None)
        )
        if not project_ids:
            return {}, scope_too_large

        ch_spans = {}
        try:
            with get_reader() as reader:
                copies: dict[str, list[Any]] = {}
                for start in range(0, len(span_ids), _CH_TRACE_ID_BATCH):
                    for ch_span in reader.list_by_ids(
                        span_ids[start : start + _CH_TRACE_ID_BATCH],
                        project_ids=project_ids,
                        include_heavy=False,
                        dedup_via_limit_by=True,
                    ):
                        copies.setdefault(str(ch_span.id), []).append(ch_span)
                ambiguous_ids = []
                for span_id, rows in copies.items():
                    if len({str(row.project_id) for row in rows}) > 1:
                        ambiguous_ids.append(span_id)
                    else:
                        ch_spans[span_id] = _newest_copy(rows)
                newest_projects = {}
                for start in range(0, len(ambiguous_ids), _CH_TRACE_ID_BATCH):
                    newest_projects.update(
                        reader.newest_span_projects(
                            ambiguous_ids[start : start + _CH_TRACE_ID_BATCH],
                            project_ids,
                        )
                    )
            for span_id in ambiguous_ids:
                rows = [
                    row
                    for row in copies[span_id]
                    if str(row.project_id) == newest_projects.get(span_id)
                ]
                if rows:  # none: no live copy left, or one written since the read
                    ch_spans[span_id] = _newest_copy(rows)
        except UnscopedSpanReadError:
            raise  # a missing org/workspace scope is a bug, never a missing span
        except Exception as exc:  # any CH read failure: deny  # noqa: BLE001
            logger.warning(
                "bulk_annotation_ch_resolve_error",
                count=len(span_ids),
                error=str(exc),
            )
            return {}, False
        if not ch_spans:
            return {}, False

        projects = {
            str(project.id): project
            for project in Project.objects.select_related("workspace").filter(
                organization=organization,
                id__in={str(span.project_id) for span in ch_spans.values()},
            )
        }
        collector_spans = {}
        for span_id, ch_span in ch_spans.items():
            project = projects.get(str(ch_span.project_id))
            if project is None:
                continue
            collector_spans[span_id] = _CollectorSpan(
                ch_span.id, project, ch_span.trace_id
            )
        return collector_spans, False

    def _process_records(self, request, records, prefetch_data):
        """Process all records and collect annotations/notes to create and any errors."""
        annotations_to_create = []
        notes_to_create: list[SpanNotes] = []
        annotations_to_update = []
        errors = []
        warnings = []
        seen_keys: set[tuple[str, str, str]] = set()
        note_seen: set[tuple[str, str | None, str, Any]] = set()

        # The organization authentication resolved for this request, which is
        # the one spans and labels were scoped to in the prefetch.
        caller_org = _get_request_organization(request)

        with transaction.atomic():
            for idx, record in enumerate(records, start=1):
                # Validate individual record
                record_validation = self._validate_record(
                    record,
                    prefetch_data["span_map"],
                    caller_org,
                    idx,
                    not_found_error=prefetch_data["span_not_found_error"],
                )

                if record_validation["errors"]:
                    errors.extend(record_validation["errors"])
                    continue

                span = record_validation["span"]

                # Process annotations for this record
                annotation_results = self._process_annotations(
                    request, record, span, prefetch_data, caller_org, seen_keys, idx
                )

                annotations_to_create.extend(annotation_results["to_create"])
                annotations_to_update.extend(annotation_results["to_update"])
                errors.extend(annotation_results["errors"])
                warnings.extend(annotation_results["warnings"])

                # Process notes for this record
                note_results = self._process_notes(
                    request,
                    record,
                    span,
                    note_seen,
                    prefetch_data["existing_notes_set"],
                    idx,
                )

                notes_to_create.extend(note_results["to_create"])
                errors.extend(note_results["errors"])

        return {
            "annotations_to_create": annotations_to_create,
            "annotations_to_update": annotations_to_update,
            "notes_to_create": notes_to_create,
            "errors": errors,
            "warnings": warnings,
        }

    def _validate_record(
        self, record, span_map, caller_org, idx, *, not_found_error="Span not found"
    ):
        """Validate a single record and return the span if valid."""
        PER_RECORD_LIMIT = 20
        MAX_NOTE_LENGTH = 5000
        errors = []

        annotations_list = record.get("annotations", []) or []
        notes_list = record.get("notes", []) or []

        if not annotations_list and not notes_list:
            errors.append(
                {
                    "record_index": idx,
                    "error": "Record must include either annotations or notes",
                }
            )
            return {"errors": errors, "span": None}

        if len(annotations_list) > PER_RECORD_LIMIT:
            errors.append(
                {
                    "record_index": idx,
                    "error": f"Exceeded annotation limit of {PER_RECORD_LIMIT}",
                }
            )
            return {"errors": errors, "span": None}

        if len(notes_list) > PER_RECORD_LIMIT:
            errors.append(
                {
                    "record_index": idx,
                    "error": f"Exceeded note limit of {PER_RECORD_LIMIT}",
                }
            )
            return {"errors": errors, "span": None}

        # Check note lengths
        for note_idx, note_obj in enumerate(notes_list, start=1):
            note_text = note_obj.get("text", "") or ""
            if len(note_text) > MAX_NOTE_LENGTH:
                errors.append(
                    {
                        "record_index": idx,
                        "note_index": note_idx,
                        "error": f"Note exceeds max length of {MAX_NOTE_LENGTH}",
                    }
                )
                return {"errors": errors, "span": None}

        span_id = record.get("observation_span_id")
        if not span_id:
            errors.append(
                {"record_index": idx, "error": "observation_span_id is required"}
            )
            return {"errors": errors, "span": None}

        span = span_map.get(str(span_id))
        if not span:
            errors.append(
                {"record_index": idx, "span_id": span_id, "error": not_found_error}
            )
            return {"errors": errors, "span": None}

        # Organization access guard
        if caller_org and span.project.organization_id != caller_org.id:
            errors.append(
                {
                    "record_index": idx,
                    "span_id": span_id,
                    "annotation_error": "Access denied: span ID is Invalid",
                }
            )
            return {"errors": errors, "span": None}

        return {"errors": [], "span": span}

    def _process_annotations(
        self, request, record, span, prefetch_data, caller_org, seen_keys, idx
    ):
        """Process all annotations for a single record."""
        annotations_to_create = []
        annotations_to_update = []
        errors = []
        warnings = []

        annotation_label_map = prefetch_data["annotation_label_map"]
        existing_key_set = prefetch_data["existing_key_set"]
        existing_key_map = prefetch_data["existing_key_map"]

        for ann_data in record.get("annotations", []):
            try:
                annotation_result = self._process_single_annotation(
                    request,
                    ann_data,
                    span,
                    annotation_label_map,
                    caller_org,
                    existing_key_set,
                    existing_key_map,
                    seen_keys,
                    idx,
                )

                if annotation_result.get("error"):
                    errors.append(annotation_result["error"])
                if annotation_result.get("warning"):
                    warnings.append(annotation_result["warning"])
                if annotation_result.get("to_create"):
                    annotations_to_create.append(annotation_result["to_create"])
                if annotation_result.get("to_update"):
                    annotations_to_update.append(annotation_result["to_update"])

            except Exception as e:
                errors.append(
                    {
                        "record_index": idx,
                        "span_id": span.id,
                        "annotation_error": str(e),
                    }
                )

        return {
            "to_create": annotations_to_create,
            "to_update": annotations_to_update,
            "errors": errors,
            "warnings": warnings,
        }

    def _process_single_annotation(
        self,
        request,
        ann_data,
        span,
        annotation_label_map,
        caller_org,
        existing_key_set,
        existing_key_map,
        seen_keys,
        idx,
    ):
        """Process a single annotation and return the result."""
        annotation_label = annotation_label_map.get(
            str(ann_data["annotation_label_id"])
        )
        if not annotation_label:
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span.id,
                    "annotation_error": "Annotation label not found",
                },
                "to_create": None,
                "to_update": None,
            }

        # Check if annotation label belongs to the same project as the span
        if annotation_label.project and annotation_label.project != span.project:
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span.id,
                    "annotation_error": f'Annotation label "{annotation_label.name}" does not belong to span\'s project',
                },
                "to_create": None,
                "to_update": None,
            }

        # Org check for annotation label
        if caller_org and annotation_label.organization_id != caller_org.id:
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span.id,
                    "annotation_error": "Access denied: annotation label ID is Invalid",
                },
                "to_create": None,
                "to_update": None,
            }

        # Validate annotation type and value fields
        validation_result = self._validate_annotation_value(
            ann_data, annotation_label, idx, span.id
        )
        if validation_result["error"]:
            return {
                "error": validation_result["error"],
                "to_create": None,
                "to_update": None,
            }

        value_fields = validation_result["value_fields"]

        # Duplicate detection (authenticated user only)
        duplicate_key = (str(span.id), str(annotation_label.id), str(request.user.id))
        if duplicate_key in seen_keys:
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span.id,
                    "annotation_error": "Duplicate annotation in same request for this annotator",
                },
                "to_create": None,
                "to_update": None,
            }
        seen_keys.add(duplicate_key)

        # Check duplicates already in DB
        if duplicate_key in existing_key_set:
            # Update existing Score
            existing_obj = existing_key_map[duplicate_key]
            if existing_obj.value != value_fields:
                # Keep the superseded value, stamped with when it was last set.
                existing_obj.value_history = Score.appended_value_history(
                    existing_obj.value,
                    existing_obj.value_history,
                    existing_obj.updated_at or existing_obj.created_at,
                )
            from model_hub.utils.annotation_queue_helpers import (
                span_source_trace_id,
                tracer_project_id_for_source,
            )

            span_trace_id = span_source_trace_id("observation_span", span)
            tracer_project_id = tracer_project_id_for_source("observation_span", span)
            existing_obj.value = value_fields
            if span_trace_id and not existing_obj.trace_id:
                existing_obj.trace_id = span_trace_id
            if tracer_project_id and not existing_obj.tracer_project_id:
                existing_obj.tracer_project_id = tracer_project_id
            # The span loaded from the primary above: the save's queue
            # step reads score.observation_span, and a lazy load would go
            # to a replica that may not have a span exported moments ago.
            if not isinstance(span, _CollectorSpan):
                existing_obj.observation_span = span
            warning = {
                "record_index": idx,
                "span_id": str(span.id),
                "label_id": str(annotation_label.id),
                "warning": "Existing annotation updated instead of created",
            }
            return {
                "error": None,
                "to_create": None,
                "to_update": existing_obj,
                "warning": warning,
            }

        # Create new Score.
        # NOTE: ``Score.project`` is a FK to ``model_hub.DevelopAI``, NOT
        # to ``tracer.Project``. Earlier code set ``project=span.project``
        # which raised ``ValueError`` at .save() time and silently dropped
        # every record into the response's ``errors`` list. The Score model
        # already filters by ``organization`` for tenancy, and the
        # ``project`` FK is only used for DevelopAI scoping (which doesn't
        # apply to tracer-side annotations), so it's safe to leave NULL.
        from model_hub.utils.annotation_queue_helpers import (
            span_source_trace_id,
            tracer_project_id_for_source,
        )

        span_trace_id = span_source_trace_id("observation_span", span)
        tracer_project_id = tracer_project_id_for_source("observation_span", span)
        score = Score(
            observation_span_id=span.pk,
            label=annotation_label,
            annotator=request.user,
            source_type="observation_span",
            value=value_fields,
            score_source="human",
            organization=span.project.organization,
            workspace=getattr(request, "workspace", None) or span.project.workspace,
            **({"trace_id": span_trace_id} if span_trace_id else {}),
            tracer_project_id=tracer_project_id,
        )
        return {
            "error": None,
            "to_create": score,
            "to_update": None,
            "warning": None,
        }

    def _validate_annotation_value(self, ann_data, annotation_label, idx, span_id):
        """Validate annotation value based on its type.

        Returns {"error": ..., "value_fields": dict} where value_fields is a
        Score-compatible JSON dict (e.g. {"value": 5}, {"rating": 3},
        {"text": "..."}, {"selected": [...]}, {"value": "up"/"down"}).
        """
        annotation_type = annotation_label.type

        if annotation_type == AnnotationTypeChoices.TEXT.value:
            if "value" not in ann_data:
                return {
                    "error": {
                        "record_index": idx,
                        "span_id": span_id,
                        "annotation_error": 'TEXT annotation requires "value" field',
                    },
                    "value_fields": None,
                }

        elif annotation_type in [
            AnnotationTypeChoices.NUMERIC.value,
            AnnotationTypeChoices.STAR.value,
        ]:
            if "value_float" not in ann_data:
                return {
                    "error": {
                        "record_index": idx,
                        "span_id": span_id,
                        "annotation_error": f'{annotation_type.upper()} annotation requires "value_float" field',
                    },
                    "value_fields": None,
                }

            # Additional validation against label settings (min/max for numeric, star count, etc.)
            if annotation_label.settings:
                try:
                    numeric_value = float(ann_data["value_float"])
                except (TypeError, ValueError):
                    return {
                        "error": {
                            "record_index": idx,
                            "span_id": span_id,
                            "annotation_error": "value_float must be a number",
                        },
                        "value_fields": None,
                    }

                if annotation_type == AnnotationTypeChoices.NUMERIC.value:
                    min_val = annotation_label.settings.get("min")
                    max_val = annotation_label.settings.get("max")
                    if min_val is not None and numeric_value < min_val:
                        return {
                            "error": {
                                "record_index": idx,
                                "span_id": span_id,
                                "annotation_error": f"value_float {numeric_value} is below minimum {min_val}",
                            },
                            "value_fields": None,
                        }
                    if max_val is not None and numeric_value > max_val:
                        return {
                            "error": {
                                "record_index": idx,
                                "span_id": span_id,
                                "annotation_error": f"value_float {numeric_value} exceeds maximum {max_val}",
                            },
                            "value_fields": None,
                        }

                    # Optional step_size validation
                    step_size = annotation_label.settings.get("step_size")
                    if step_size:
                        remainder = (numeric_value - (min_val or 0)) % step_size
                        # Allow some floating point tolerance
                        if (
                            remainder not in (0, step_size)
                            and remainder > 1e-6
                            and (step_size - remainder) > 1e-6
                        ):
                            return {
                                "error": {
                                    "record_index": idx,
                                    "span_id": span_id,
                                    "annotation_error": f"value_float must align with step_size {step_size}",
                                },
                                "value_fields": None,
                            }

                elif annotation_type == AnnotationTypeChoices.STAR.value:
                    max_stars = annotation_label.settings.get("no_of_stars")
                    if max_stars is not None and (
                        numeric_value < 1 or numeric_value > max_stars
                    ):
                        return {
                            "error": {
                                "record_index": idx,
                                "span_id": span_id,
                                "annotation_error": f"value_float must be between 1 and {max_stars}",
                            },
                            "value_fields": None,
                        }

        elif annotation_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
            if "value_bool" not in ann_data:
                return {
                    "error": {
                        "record_index": idx,
                        "span_id": span_id,
                        "annotation_error": 'THUMBS_UP_DOWN annotation requires "value_bool" field',
                    },
                    "value_fields": None,
                }

        elif annotation_type == AnnotationTypeChoices.CATEGORICAL.value:
            if "value_str_list" not in ann_data:
                return {
                    "error": {
                        "record_index": idx,
                        "span_id": span_id,
                        "annotation_error": 'CATEGORICAL annotation requires "value_str_list" field',
                    },
                    "value_fields": None,
                }

            # Validate categorical value against allowed options
            if annotation_label.settings and "options" in annotation_label.settings:
                allowed_options = [
                    opt["label"] for opt in annotation_label.settings["options"]
                ]
                invalid_values = [
                    val
                    for val in ann_data["value_str_list"]
                    if val not in allowed_options
                ]
                if invalid_values:
                    return {
                        "error": {
                            "record_index": idx,
                            "span_id": span_id,
                            "annotation_error": f"Invalid categorical values: {', '.join(invalid_values)}. Allowed options: {', '.join(allowed_options)}",
                        },
                        "value_fields": None,
                    }

            # If multi_choice is False, ensure only one value provided
            if annotation_label.settings and not annotation_label.settings.get(
                "multi_choice", True
            ):
                if len(ann_data["value_str_list"]) != 1:
                    return {
                        "error": {
                            "record_index": idx,
                            "span_id": span_id,
                            "annotation_error": "Multiple values provided but this label does not allow multi_selection",
                        },
                        "value_fields": None,
                    }

        else:
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span_id,
                    "annotation_error": f"Unsupported annotation type: {annotation_type}",
                },
                "value_fields": None,
            }

        # Ensure exactly one value field is provided in the payload
        value_keys_provided = [
            k
            for k in ["value", "value_float", "value_bool", "value_str_list"]
            if ann_data.get(k) is not None
        ]
        if len(value_keys_provided) != 1:
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span_id,
                    "annotation_error": "Provide exactly one value field per annotation. Found: "
                    + ", ".join(value_keys_provided),
                },
                "value_fields": None,
            }

        # Extra check: categorical value must be a list
        if (
            annotation_type == AnnotationTypeChoices.CATEGORICAL.value
            and not isinstance(ann_data["value_str_list"], list)
        ):
            return {
                "error": {
                    "record_index": idx,
                    "span_id": span_id,
                    "annotation_error": 'For CATEGORICAL annotations "value_str_list" must be an array.',
                },
                "value_fields": None,
            }

        # TEXT length validations
        if (
            annotation_type == AnnotationTypeChoices.TEXT.value
            and annotation_label.settings
        ):
            min_len = annotation_label.settings.get("min_length")
            max_len = annotation_label.settings.get("max_length")
            value_length = len(ann_data["value"])
            if min_len is not None and value_length < min_len:
                return {
                    "error": {
                        "record_index": idx,
                        "span_id": span_id,
                        "annotation_error": f"Text too short. Minimum length is {min_len} characters.",
                    },
                    "value_fields": None,
                }
            if max_len is not None and value_length > max_len:
                return {
                    "error": {
                        "record_index": idx,
                        "span_id": span_id,
                        "annotation_error": f"Text too long. Maximum length is {max_len} characters.",
                    },
                    "value_fields": None,
                }

        # ── Convert validated input to Score JSON value format ──
        value_fields = self._build_score_value(ann_data, annotation_type)

        return {"error": None, "value_fields": value_fields}

    @staticmethod
    def _build_score_value(ann_data, annotation_type):
        """Convert validated annotation input fields to Score JSON value dict."""
        if annotation_type == AnnotationTypeChoices.TEXT.value:
            return {"text": ann_data["value"]}

        if annotation_type == AnnotationTypeChoices.NUMERIC.value:
            return {"value": float(ann_data["value_float"])}

        if annotation_type == AnnotationTypeChoices.STAR.value:
            return {"rating": float(ann_data["value_float"])}

        if annotation_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
            return {"value": "up" if ann_data["value_bool"] else "down"}

        if annotation_type == AnnotationTypeChoices.CATEGORICAL.value:
            return {"selected": ann_data["value_str_list"]}

        return {}

    def _process_notes(self, request, record, span, note_seen, existing_notes_set, idx):
        """Process all notes for a single record."""
        notes_to_create: list[SpanNotes] = []
        errors = []

        span_project_id = (
            str(span.project_id)
            if getattr(span, "project_id", None) is not None
            else None
        )
        for note_data in record.get("notes", []):
            try:
                note_key = (
                    str(span.id),
                    span_project_id,
                    str(request.user.id),
                    note_data["text"],
                )
                if note_key in note_seen:
                    continue  # skip duplicate in same payload
                note_seen.add(note_key)

                # skip if identical note already exists in DB (using prefetched data)
                legacy_note_key = (
                    str(span.id),
                    None,
                    str(request.user.id),
                    note_data["text"],
                )
                if (
                    note_key in existing_notes_set
                    or legacy_note_key in existing_notes_set
                ):
                    continue

                note_org = _get_request_organization(request) or getattr(
                    span.project, "organization", None
                )
                note = SpanNotes(
                    span_id=span.pk,
                    organization=note_org,
                    project=getattr(span, "project", None),
                    notes=note_data["text"],
                    created_by_user=request.user,
                    created_by_annotator=request.user.id,
                )
                notes_to_create.append(note)
            except Exception as e:
                errors.append(
                    {"record_index": idx, "span_id": span.id, "note_error": str(e)}
                )

        return {"to_create": notes_to_create, "errors": errors}

    def _save_data(
        self,
        annotations_to_create,
        annotations_to_update,
        notes_to_create,
        user,
        span_map,
        *,
        organization_id=None,
        workspace=None,
    ):
        """Perform bulk operations to save Score objects and notes."""
        annotations_created = 0
        annotations_updated = 0
        notes_created = 0

        # Serialize score writes per (organization, span, label, annotator) so
        # concurrent or retried bulk-annotation requests collapse onto one live
        # default-review score instead of inserting duplicate NULL-queue rows.
        to_create = list(annotations_to_create)
        to_update = list(annotations_to_update)
        under_review: set[str] = set()
        # Read spans from the prefetch, not score.observation_span: a lazy
        # load would go to a replica that may not have a span exported
        # moments ago, and a collector span has no Postgres row at all.
        spans_by_pk = {str(span.pk): span for span in span_map.values()}
        if to_create or to_update or notes_to_create:
            pending_span_ids = {
                str(score.observation_span_id) for score in to_create + to_update
            } | {str(note.span_id) for note in notes_to_create}
            projects = {spans_by_pk[span_id].project_id for span_id in pending_span_ids}
            projects.update(score.tracer_project_id for score in to_create + to_update)
            with score_project_write(
                "observation_span",
                projects,
                organization_id or user.organization_id,
                workspace=workspace,
            ) as using:
                if using is None:
                    return None
                under_review = _hold_spans_under_review(
                    {span_id: spans_by_pk[span_id] for span_id in pending_span_ids},
                    user,
                )
                if under_review:
                    to_create = [
                        score
                        for score in to_create
                        if str(score.observation_span_id) not in under_review
                    ]
                    to_update = [
                        score
                        for score in to_update
                        if str(score.observation_span_id) not in under_review
                    ]
                    notes_to_create = [
                        note
                        for note in notes_to_create
                        if str(note.span_id) not in under_review
                    ]

                connection = connections[using]
                if connection.vendor == "postgresql":
                    lock_keys = sorted(
                        {
                            (
                                f"bulk_ann_score:{score.organization_id}:"
                                f"{score.observation_span_id}:"
                                f"{score.label_id}:{score.annotator_id}"
                            )
                            for score in to_create + to_update
                        }
                    )
                    with connection.cursor() as cursor:
                        for lock_key in lock_keys:
                            cursor.execute(
                                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                                [lock_key],
                            )

                if to_create:
                    default_review_q = Q(queue_item__isnull=True) | Q(
                        queue_item__queue__is_default=True
                    )
                    recheck_q = Q()
                    for score in to_create:
                        pair_q = Q(
                            organization_id=score.organization_id,
                            observation_span_id=score.observation_span_id,
                            label_id=score.label_id,
                            annotator_id=score.annotator_id,
                        )
                        if score.tracer_project_id is not None:
                            pair_q &= Q(tracer_project_id=score.tracer_project_id) | Q(
                                tracer_project_id__isnull=True
                            )
                        recheck_q |= pair_q

                    locked_existing = list(
                        Score.objects.using(using)
                        .select_for_update(of=("self",))
                        .filter(
                            recheck_q,
                            default_review_q,
                            deleted=False,
                        )
                        .order_by("created_at", "id")
                    )
                    existing_by_key: dict[tuple[str, str, str, str], Score] = {}
                    for existing in locked_existing:
                        score_key = (
                            str(existing.organization_id),
                            str(existing.observation_span_id),
                            str(existing.label_id),
                            str(existing.annotator_id),
                        )
                        existing_by_key.setdefault(score_key, existing)

                    updated_by_pk = {obj.pk: obj for obj in to_update}
                    remaining_by_key: dict[tuple[str, str, str, str], Score] = {}
                    for score in to_create:
                        score_key = (
                            str(score.organization_id),
                            str(score.observation_span_id),
                            str(score.label_id),
                            str(score.annotator_id),
                        )
                        locked_match = existing_by_key.get(score_key)
                        if locked_match is not None:
                            target = updated_by_pk.get(locked_match.pk, locked_match)
                            if target.value != score.value:
                                target.value_history = Score.appended_value_history(
                                    target.value,
                                    target.value_history,
                                    target.updated_at or target.created_at,
                                )
                            target.value = score.value
                            if score.trace_id and not target.trace_id:
                                target.trace_id = score.trace_id
                            if score.tracer_project_id and not target.tracer_project_id:
                                target.tracer_project_id = score.tracer_project_id
                            if target.pk not in updated_by_pk:
                                updated_by_pk[target.pk] = target
                                to_update.append(target)
                        elif score_key in remaining_by_key:
                            pending = remaining_by_key[score_key]
                            pending.value = score.value
                            if score.trace_id and not pending.trace_id:
                                pending.trace_id = score.trace_id
                            if (
                                score.tracer_project_id
                                and not pending.tracer_project_id
                            ):
                                pending.tracer_project_id = score.tracer_project_id
                        else:
                            remaining_by_key[score_key] = score
                    to_create = list(remaining_by_key.values())

                if to_create:
                    Score.objects.using(using).bulk_create(to_create)
                    annotations_created = len(to_create)

                if to_update:
                    now = timezone.now()
                    for obj in to_update:
                        obj.updated_at = now
                    Score.objects.using(using).bulk_update(
                        to_update,
                        [
                            "value",
                            "value_history",
                            "trace_id",
                            "tracer_project_id",
                            "updated_at",
                        ],
                    )
                    annotations_updated = len(to_update)

                # Bulk create notes
                if notes_to_create:
                    SpanNotes.objects.using(using).bulk_create(notes_to_create)
                    notes_created = len(notes_to_create)

        # Auto-create queue items for default queues and auto-complete
        all_scores = list(to_create) + list(to_update)
        if all_scores:
            # Group scores by (source_type, source_obj) for batched queue operations
            source_groups = {}
            for score in all_scores:
                source_type = score.source_type
                # BulkAnnotationView only handles observation_span
                source_obj = spans_by_pk.get(str(score.observation_span_id))
                key = (source_type, source_obj.pk if source_obj else None)
                if key not in source_groups:
                    source_groups[key] = {
                        "source_obj": source_obj,
                        "label_ids": [],
                        "organization": score.organization,
                    }
                source_groups[key]["label_ids"].append(score.label_id)

            for (source_type, _), group in source_groups.items():
                source_obj = group["source_obj"]
                # A span id can have a copy in several projects: attach only
                # the scores of the copy annotated here (or unattributed ones).
                # Both collector and relational spans stamp their project on
                # the score, and the default queues are that project's.
                score_project_id = getattr(source_obj, "project_id", None)
                try:
                    _auto_create_queue_items_for_default_queues(
                        source_type,
                        source_obj,
                        group["label_ids"],
                        organization=group["organization"],
                        score_project_id=score_project_id,
                    )
                    _auto_complete_queue_items(source_type, group["source_obj"], user)
                except Exception:
                    logger.exception(
                        "Error in queue operations during bulk annotation save"
                    )

        return {
            "annotations_created": annotations_created,
            "annotations_updated": annotations_updated,
            "notes_created": notes_created,
            "spans_under_review": under_review,
        }

    def _format_response(
        self, annotations_created, annotations_updated, notes_created, errors, warnings
    ):
        """Format the final response with results and errors."""
        response_data = {
            "message": "Bulk annotation completed",
            "annotations_created": annotations_created,
            "annotations_updated": annotations_updated,
            "notes_created": notes_created,
            "succeeded_count": annotations_created
            + annotations_updated
            + notes_created,
            "errors_count": len(errors),
            "warnings_count": len(warnings),
            "warnings": warnings if warnings else None,
            "errors": errors if errors else None,
        }

        return self._gm.success_response(response_data)


class GetAnnotationLabelsView(APIView):
    _gm = GeneralMethods()
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=GetAnnotationLabelsQuerySerializer,
        responses={
            200: GetAnnotationLabelsResponseSerializer,
            404: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        try:
            query_params = request.validated_query_data

            queryset = AnnotationsLabels.no_workspace_objects.filter(
                _annotation_label_workspace_scope_q(request),
                deleted=False,
            )

            project_id = query_params.get("project_id")
            if project_id:
                project_exists = Project.no_workspace_objects.filter(
                    _project_workspace_scope_q(request, project_prefix=""),
                    id=project_id,
                    deleted=False,
                ).exists()
                if not project_exists:
                    return self._gm.not_found("Project not found")
                queryset = queryset.filter(project_id=project_id)

            labels_list = list(
                queryset.values("id", "name", "type", "description", "settings")
            )

            return self._gm.success_response(labels_list)
        except Exception as e:
            logger.exception(f"Error in getting annotation labels: {str(e)}")
            return self._gm.bad_request(f"Error getting annotation labels: {str(e)}")
