from datetime import timedelta

import structlog
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from tfc.utils.api_contracts import read_only_post, validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.bulk_export import BulkExportJob
from tracer.serializers.bulk_export import (
    BulkExportCreateSerializer,
    BulkExportListResponseSerializer,
    BulkExportStatusSerializer,
    ExportColumnsQuerySerializer,
    get_export_columns,
)
from tracer.services.bulk_export import (
    EXPORT_CAP_CODE,
    JOB_TIMEOUT_SECONDS,
    enforce_one_shot_export_cap,
    expire_queued_export,
    fail_export,
)
from tracer.services.bulk_export_topic import (
    EXPORT_TOPIC_MAX_IDS,
    TopicFilterUnavailable,
    TopicOverCap,
    effective_window,
    resolve_topic_filter_within_cap,
    topic_too_large_message,
)
from tracer.services.export_destination import ExportConfigurationError
from tracer.services.export_storage import (
    EXPORT_STORAGE_UNAVAILABLE_CODE,
    get_export_destination,
    private_export_storage_refusal,
)
from tracer.tasks.bulk_export import process_bulk_export
from tracer.utils.workspace_scope import project_queryset_for_request

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404), ApiErrorResponseSerializer)
RECENT_EXPORTS_LIMIT = 50
logger = structlog.get_logger(__name__)


def _settle_stale_job(job):
    """Lazily settle a one-shot job whose worker timed out or never ran."""
    if job.status == "queued" and job.schedule_id is None:
        expire_queued_export(job.id)
        job.refresh_from_db()
    if (
        job.status == "running"
        and job.started_at
        and timezone.now() - job.started_at
        > timedelta(seconds=JOB_TIMEOUT_SECONDS + 300)
    ):
        fail_export(job.id, "Export timed out. Please retry.")
        job.refresh_from_db()
    return job


def _status(job, *, include_download=False):
    payload = dict(BulkExportStatusSerializer(job).data)
    payload["download_url"] = None
    if include_download and job.status == "completed":
        try:
            payload["download_url"] = get_export_destination(job).url(job.file_location)
        except ExportConfigurationError as exc:
            payload["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - status response must not leak credentials or vendor diagnostics
            # A removed encryption key/unavailable customer endpoint must not
            # leak credentials or vendor diagnostics from a status response.
            logger.warning(
                "bulk_export_download_url_failed",
                job_id=str(job.id),
                error_class=type(exc).__name__,
            )
    return payload


def _enqueue(job_id):
    try:
        process_bulk_export.delay(job_id)
    except Exception:  # noqa: BLE001 - broker enqueue boundary; mark job failed cleanly
        fail_export(job_id, "Export could not be queued. Please retry.")


class BulkExportCreateView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ExportColumnsQuerySerializer,
        responses={200: BulkExportListResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        data = request.validated_query_data
        project = get_object_or_404(
            project_queryset_for_request(request), pk=data["project_id"]
        )
        if data.get("row_type"):
            return Response(
                {
                    "fields": get_export_columns(
                        data["row_type"], project.pk, data["filters"]
                    )
                }
            )
        # Downloads lists only the exports the caller started.
        jobs = list(
            BulkExportJob.objects.filter(
                project=project,
                created_by=request.user,
                schedule__isnull=True,
                destination={},
            ).order_by("-created_at")[:RECENT_EXPORTS_LIMIT]
        )
        return Response({"jobs": [_status(_settle_stale_job(job)) for job in jobs]})

    # One-off exports read rows the caller can already view and record only the
    # caller's own job, so workspace Viewers may start them.
    @read_only_post
    @validated_request(
        request_serializer=BulkExportCreateSerializer,
        responses={
            202: BulkExportStatusSerializer,
            **ERROR_RESPONSES,
            429: ApiErrorResponseSerializer,
        },
    )
    def post(self, request):
        data = request.validated_data
        project = get_object_or_404(
            project_queryset_for_request(request), pk=data["project_id"]
        )
        # Refused before a job exists: the job would read every row first and
        # only then find that it has nowhere to store the file.
        refusal = private_export_storage_refusal()
        if refusal is not None:
            return Response(
                build_error_envelope(refusal, code=EXPORT_STORAGE_UNAVAILABLE_CODE),
                status=400,
            )
        raw_topic = (data["filters"] or {}).get("topic")
        topic = (
            raw_topic.strip()
            if isinstance(raw_topic, str) and raw_topic.strip()
            else None
        )
        if topic and data["row_type"] in EXPORT_TOPIC_MAX_IDS:
            cap = EXPORT_TOPIC_MAX_IDS[data["row_type"]]
            try:
                resolve_topic_filter_within_cap(
                    request,
                    str(project.pk),
                    topic,
                    effective_window((data["filters"] or {}).get("filters") or []),
                    cap,
                )
            except TopicOverCap as exc:
                raise ValidationError(
                    {"filters": [topic_too_large_message(exc.cap)]},
                    code="topic_too_large",
                ) from exc
            except TopicFilterUnavailable as exc:
                raise ValidationError(
                    {"filters": ["This topic is not available for export."]},
                    code="topic_unavailable",
                ) from exc
        with transaction.atomic():
            if msg := enforce_one_shot_export_cap(project):
                return GeneralMethods().custom_error_response(
                    status.HTTP_429_TOO_MANY_REQUESTS, msg, code=EXPORT_CAP_CODE
                )
            job = BulkExportJob.objects.create(
                project=project,
                created_by=request.user,
                row_type=data["row_type"],
                filters=data["filters"],
                format=data["format"],
                fields=data["fields"],
                compression=data["compression"],
            )
            transaction.on_commit(lambda: _enqueue(str(job.id)))
        job.refresh_from_db()
        return Response(_status(job), status=202)


class BulkExportDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(responses={200: BulkExportStatusSerializer, **ERROR_RESPONSES})
    def get(self, request, job_id):
        # Only the member who started an export reads its status and link.
        job = get_object_or_404(
            BulkExportJob.objects.filter(
                project__in=project_queryset_for_request(request),
                created_by=request.user,
            ),
            pk=job_id,
        )
        # Activity timeouts/process termination cannot execute a Python finally.
        # Bound both worker execution and the queue wait for one-shot jobs.
        _settle_stale_job(job)
        return Response(_status(job, include_download=True))
