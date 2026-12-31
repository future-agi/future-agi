"""Cursor-walk Observe rows to disk, then stream a stable-schema export.

Memory is bounded by a single list page/Parquet row group. A disk JSONL spool
allows columns first seen on later pages to appear in the header without keeping
all rows in memory. Parquet uses nullable UTF-8 columns (nested values are JSON),
matching the display-oriented CSV projection rather than raw OTLP types.
"""

import csv
import gzip
import html
import json
from dataclasses import dataclass, field
from datetime import timedelta
from inspect import unwrap
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import structlog
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.utils import timezone

from accounts.models.organization import Organization
from tracer.models.bulk_export import BulkExportJob
from tracer.services.export_destination import (
    PRIVATE_EXPORT_PREFIX,
    WAREHOUSE_TYPES,
    ExportConfigurationError,
    StorageExportDestination,
)
from tracer.services.export_storage import get_export_destination
from tracer.services.gcs_export_destination import GcsExportDestination
from tracer.services.private_boundary_log import PrivateBoundaryLogger
from tracer.utils.bounded_csv import _format_csv_cell
from tracer.utils.media_offload import (
    MAX_RESPONSE_RESOLVED_BYTES,
    ResolveBudget,
    resolve_media,
)

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from tracer.models.project import Project

logger = structlog.get_logger(__name__)
# Logs the error class only, never the message, which can name private data.
private_logger = PrivateBoundaryLogger(__name__)

# Every page repeats the list's fixed reads, so fewer, larger pages finish
# sooner. A session page stays within the candidates one session read examines.
PAGE_SIZE = {"traces": 200, "spans": 200, "sessions": 100}
# Rows that share one budget of inlined media.
MEDIA_BUDGET_ROWS = 100
PARQUET_ROW_GROUP_SIZE = 500
JOB_TIMEOUT_SECONDS = 3600
QUEUED_JOB_TIMEOUT_SECONDS = 30 * 60

# Queued or running one-shot exports to the default storage (started in the
# app or through the public API) that one project, and one organization across
# all its projects, may have at once.
MAX_CONCURRENT_EXPORTS = 3
MAX_ORG_CONCURRENT_EXPORTS = 10
EXPORT_CAP_MESSAGE = (
    "This project already has the most exports running at once. Wait for one to finish."
)
EXPORT_ORG_CAP_MESSAGE = (
    "This organization already has the most exports running at once. "
    "Wait for one to finish."
)
EXPORT_CAP_CODE = "export_limit"

# The export schedules' retry rule and the public API read these texts, so a
# job that stopped at a limit is told apart from one that only needs a retry.
EXPORT_TIMED_OUT_MESSAGE = (
    "Export timed out before every row was read. Choose a shorter time range "
    "or add a filter."
)
EXPORT_BOOKMARKS_MESSAGE = (
    "This project has more bookmarked traces than an export can filter by. "
    "Export without the bookmark filter."
)
EXPORT_LIMIT_MESSAGES = frozenset({EXPORT_TIMED_OUT_MESSAGE, EXPORT_BOOKMARKS_MESSAGE})
# A schedule outlives its author's membership; only a new one can run.
EXPORT_AUTHOR_MESSAGE = (
    "The person who created this export no longer has access to the project. "
    "Create it again."
)
EXPORT_WORKSPACE_MESSAGE = (
    "Export workspace is no longer available to the person who created this "
    "export. Create it again."
)

# A cancelled export is stored as failed with this text.
EXPORT_CANCELLED_MESSAGE = "Cancelled by user."


class ExportLimitReached(Exception):
    """A limit stopped the export; repeating the same export stops again. The
    message is one of ``EXPORT_LIMIT_MESSAGES``."""


@dataclass
class ExportPage:
    rows: list[dict]
    fields: list[str] = field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    complete: bool = True


def read_observe_page(job, cursor):
    """Reuse authoritative CH25 filtering, principal binding and signed cursors.

    Do not call the bounded CSV endpoint: it deliberately resets pagination.
    Sorting is presentation only; use the list's stable default keyset ordering.
    """
    from accounts.models.workspace import Workspace
    from tfc.middleware.workspace_context import workspace_context
    from tracer.serializers.bulk_export import validate_export_query
    from tracer.services.bulk_export_topic import (
        EXPORT_TOPIC_MAX_IDS,
        TopicFilterUnavailable,
        TopicOverCap,
        effective_window,
        resolve_topic_filter_within_cap,
        topic_too_large_message,
    )
    from tracer.services.clickhouse.list_cursor import list_cursor_boundary_fingerprint
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.export_destination import ExportConfigurationError
    from tracer.utils.workspace_scope import project_queryset_for_request
    from tracer.views.observation_span import ObservationSpanView
    from tracer.views.trace import TraceView
    from tracer.views.trace_session import TraceSessionView

    project = job.project
    user = job.created_by
    if (
        user is None
        or not user.is_active
        or not user.can_access_organization(project.organization)
    ):
        raise ExportConfigurationError(EXPORT_AUTHOR_MESSAGE)
    workspace = project.workspace
    if workspace is not None:
        if (
            workspace.deleted
            or not workspace.is_active
            or workspace.organization_id != project.organization_id
            or not user.can_access_workspace(workspace)
        ):
            raise ExportConfigurationError(EXPORT_WORKSPACE_MESSAGE)
    else:
        default_ws = (
            Workspace.no_workspace_objects.filter(
                organization_id=project.organization_id,
                is_default=True,
                is_active=True,
                deleted=False,
            )
            .select_related("organization")
            .first()
        )
        if default_ws is not None:
            if not user.can_access_workspace(default_ws):
                raise ExportConfigurationError(EXPORT_WORKSPACE_MESSAGE)
            workspace = default_ws
        elif not user.has_global_workspace_access(project.organization):
            raise ExportConfigurationError(EXPORT_WORKSPACE_MESSAGE)
    options = validate_export_query(job.row_type, job.filters, job.project_id)
    raw_topic = options.pop("topic", None)
    topic = (
        raw_topic.strip() if isinstance(raw_topic, str) and raw_topic.strip() else None
    )
    options.update(
        page_number=0,
        page_size=PAGE_SIZE[job.row_type],
        cursor_mode=True,
        page_wall=False,
    )
    options.pop("sort_params", None)
    if cursor:
        options["cursor"] = cursor
    request_obj: Any = SimpleNamespace(
        user=user,
        organization=project.organization,
        workspace=workspace,
        validated_query_data=options,
        query_params={},
        data={},
        method="GET",
        auth=None,
    )
    if not project_queryset_for_request(request_obj).filter(pk=project.pk).exists():
        raise ValueError("Export project is no longer available")
    view_class, method = {
        "traces": (TraceView, "list_traces_of_session"),
        "spans": (ObservationSpanView, "list_spans_observe"),
        "sessions": (TraceSessionView, "list_sessions"),
    }[job.row_type]
    view = view_class()
    view.request = request_obj
    view.action = method
    view.kwargs = {}
    with workspace_context(workspace, organization=project.organization, user=user):
        if topic:
            entries = getattr(job, "_topic_entries", None)
            if entries is None:
                cap = EXPORT_TOPIC_MAX_IDS[job.row_type]
                try:
                    entries = resolve_topic_filter_within_cap(
                        request_obj,
                        str(project.pk),
                        topic,
                        effective_window(options.get("filters") or []),
                        cap,
                    )
                except TopicOverCap as exc:
                    raise ExportConfigurationError(
                        topic_too_large_message(exc.cap)
                    ) from exc
                except TopicFilterUnavailable as exc:
                    raise ExportConfigurationError(
                        "This topic can no longer be exported."
                    ) from exc
                job._topic_entries = entries
            options["filters"] = [*(options.get("filters") or []), *entries]
        # Background pages are not bound by the interactive header's wall,
        # but still have a finite per-page deadline inside the job deadline.
        deadline_key = (
            "_session_list_read_deadline"
            if job.row_type == "sessions"
            else "read_deadline"
        )
        response = unwrap(getattr(view_class, method))(
            view,
            request_obj,
            **{deadline_key: ReadDeadline.start(60_000)},
        )
    if response.status_code != 200:
        raise ValueError("Observe page could not be read")
    result = response.data.get("result", {})
    metadata = result.get("metadata", {})
    rows = result.get("table", [])
    fields = [
        column["id"]
        for column in result.get("config", [])
        if isinstance(column, dict) and column.get("id")
    ]
    if metadata.get("bookmark_filter_truncated"):
        # The list filtered by the newest bookmarks only, and says so; a file
        # cannot, so it would look like all of them.
        raise ExportLimitReached(EXPORT_BOOKMARKS_MESSAGE)
    next_cursor = metadata.get("next_cursor")
    # A page that stopped at its own time limit is not a complete answer, but
    # its rows are exact and its cursor resumes the scan where it stopped, so
    # the export reads on. A cursor that did not move would repeat for ever.
    resumable = bool(
        metadata.get("query_complete") is False
        and metadata.get("has_more")
        and next_cursor
        and "query_provenance" not in metadata
        and list_cursor_boundary_fingerprint(next_cursor)
        != list_cursor_boundary_fingerprint(cursor)
    )
    # Require explicit completeness, including membership and ordering. A
    # lower-bound total is fine between pages, never at the end of the chain.
    exact_empty = (
        not rows
        and metadata.get("total_rows") == 0
        and "query_complete" not in metadata
        and not metadata.get("has_more")
    )
    complete = resumable or (
        (metadata.get("query_complete") is True or exact_empty)
        and metadata.get("query_exact") is not False
        and metadata.get("ordering_exact") is not False
        and not (
            not metadata.get("has_more") and metadata.get("total_rows_is_lower_bound")
        )
    )
    return ExportPage(
        rows=rows,
        fields=fields,
        next_cursor=next_cursor,
        has_more=bool(metadata.get("has_more")),
        complete=complete,
    )


def _text(value):
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def export_extension(file_format, compression="none"):
    return file_format + (".gz" if compression == "gzip" else "")


def _write_file(spool, output, fields, file_format, compression="none"):
    # Compression is the file envelope, not Parquet's internal column codec.
    # Keep the legacy Snappy Parquet encoding for both envelope choices.
    if compression not in ("none", "gzip"):
        raise ValueError("Invalid export compression")
    open_output = gzip.open if compression == "gzip" else open
    with spool.open(encoding="utf-8") as source:
        if file_format == "csv":
            with open_output(output, "wt", newline="", encoding="utf-8") as target:
                writer = csv.writer(target)
                writer.writerow([_format_csv_cell(key) for key in fields])
                for line in source:
                    row = json.loads(line)
                    writer.writerow([_format_csv_cell(row.get(key)) for key in fields])
            return
        import pyarrow as pa
        import pyarrow.parquet as pq

        schema = pa.schema([(key, pa.string()) for key in fields])
        with (
            open_output(output, "wb") as parquet_target,
            pq.ParquetWriter(parquet_target, schema) as writer,
        ):
            batch = []
            batch_bytes = 0
            for line in source:
                row = json.loads(line)
                batch.append({key: _text(row.get(key)) for key in fields})
                batch_bytes += len(line)
                # Rows can carry resolved media: a row group is also capped by size.
                if (
                    len(batch) == PARQUET_ROW_GROUP_SIZE
                    or batch_bytes >= MAX_RESPONSE_RESOLVED_BYTES
                ):
                    writer.write_table(pa.Table.from_pylist(batch, schema=schema))
                    batch.clear()
                    batch_bytes = 0
            if batch:
                writer.write_table(pa.Table.from_pylist(batch, schema=schema))


def forget_warehouse_credentials(job_id):
    """Clear stored credentials once a job will never need them again.

    Failed jobs of any destination type and completed warehouse jobs have no
    download URL and never read ``encrypted_credentials`` again; clearing them
    prevents stale credential copies from accumulating on old job rows.
    """
    BulkExportJob.objects.filter(
        Q(status="failed")
        | Q(status="completed", destination__type__in=WAREHOUSE_TYPES),
        pk=job_id,
    ).update(encrypted_credentials=None)


def fail_export(job_id, message="Export could not be completed. Please retry."):
    """Fail a queued or running job. True when this call failed it."""
    now = timezone.now()
    failed = BulkExportJob.objects.filter(
        pk=job_id, status__in=["queued", "running"]
    ).update(
        status="failed",
        error=message,
        finished_at=now,
        updated_at=now,
    )
    forget_warehouse_credentials(job_id)
    return bool(failed)


def expire_queued_export(job_id, *, now=None):
    """Atomically settle a lost/late one-shot enqueue without failing a worker
    that already claimed it. Scheduled windows have their own recovery path.
    """
    now = now or timezone.now()
    return BulkExportJob.objects.filter(
        pk=job_id,
        schedule__isnull=True,
        status="queued",
        created_at__lte=now - timedelta(seconds=QUEUED_JOB_TIMEOUT_SECONDS),
    ).update(
        status="failed",
        error="Export queue wait timed out. Please retry.",
        finished_at=now,
        updated_at=now,
    )


def default_storage_exports(organization_id: Any) -> "QuerySet[BulkExportJob]":
    """The organization's one-shot exports to the default storage.

    These are the only jobs the public routes read or count. A scheduled job
    or one bound for a customer destination is never one, so a key never
    reaches a customer's bucket or its credentials. One-shot jobs started in
    the app hold the same project's traces on the same storage, so they are
    read and counted too.
    """
    return BulkExportJob.objects.filter(
        project__organization_id=organization_id,
        schedule__isnull=True,
        destination={},
    )


def enforce_one_shot_export_cap(project: "Project") -> str | None:
    """The cap message when the project or its organization has the most
    one-shot exports running, else None. Run inside ``transaction.atomic()``
    before the job is created, so the org lock covers the count and the create.
    """
    organization_id = project.organization_id
    # One count-and-create at a time per organization, so the
    # project and the organization caps hold under concurrent starts.
    Organization.objects.select_for_update(no_key=True).only("pk").get(
        pk=organization_id
    )
    now = timezone.now()
    horizon = now - timedelta(seconds=JOB_TIMEOUT_SECONDS + QUEUED_JOB_TIMEOUT_SECONDS)
    jobs = default_storage_exports(organization_id)
    recent = jobs.filter(created_at__gte=horizon)
    # A queued job past its queue wait is failed first, as a poll
    # would, so a lost enqueue does not hold the cap.
    stale = recent.filter(
        status="queued",
        created_at__lte=now - timedelta(seconds=QUEUED_JOB_TIMEOUT_SECONDS),
    )
    for job_id in stale.values_list("pk", flat=True):
        expire_queued_export(job_id, now=now)
    running = recent.filter(status__in=("queued", "running"))
    active = list(running.values_list("project_id", flat=True))
    if active.count(project.pk) >= MAX_CONCURRENT_EXPORTS:
        return EXPORT_CAP_MESSAGE
    if len(active) >= MAX_ORG_CONCURRENT_EXPORTS:
        return EXPORT_ORG_CAP_MESSAGE
    return None


def _notify_export_completed(job, *, row_count):
    """Best-effort completion email to the requesting user for one-off exports.

    Failures are logged and never fail or roll back the completed export job.
    Contains only safe job metadata (never filter values, trace payloads,
    credentials, or signed storage URLs).
    """
    user = getattr(job, "created_by", None)
    recipient = (getattr(user, "email", "") or "").strip()
    if not recipient:
        return
    try:
        from tfc.utils.email import _default_from_email, _default_reply_to

        project_name = (getattr(job.project, "name", "") or "Observe project").strip()
        row_label = dict(BulkExportJob.ROW_TYPES).get(job.row_type, job.row_type)
        fmt_label = dict(BulkExportJob.FORMATS).get(job.format, job.format.upper())
        base_url = (getattr(settings, "APP_BASE_URL", "") or "").rstrip("/")
        downloads_url = f"{base_url}/dashboard/observe/{job.project_id}/downloads"
        subject = f"Your {row_label.lower()} export is ready ({project_name})"
        text_body = (
            f"Your {fmt_label} export of {row_count:,} {row_label.lower()} rows "
            f"for {project_name} is ready.\n\n"
            f"Download it from your project's Downloads tab:\n{downloads_url}\n"
        )
        safe_project = html.escape(project_name)
        safe_row = html.escape(row_label.lower())
        safe_fmt = html.escape(fmt_label)
        safe_url = html.escape(downloads_url, quote=True)
        html_body = (
            f"<p>Your {safe_fmt} export of <strong>{row_count:,}</strong> "
            f"{safe_row} rows for <strong>{safe_project}</strong> is ready.</p>"
            f'<p><a href="{safe_url}">Open project Downloads</a></p>'
        )
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=_default_from_email(),
            to=[recipient],
            reply_to=_default_reply_to(),
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
    except Exception as exc:
        # Best-effort notification boundary.
        private_logger.exception(
            "bulk_export_email_notification_failed", exc, job_id=str(job.id)
        )
        logger.warning(
            "bulk_export_email_notification_failed",
            job_id=str(job.id),
            error_class=type(exc).__name__,
        )


def _notify_export_failed(job_id):
    """Best-effort failure email to the requesting user for one-off exports.

    Covers one-shot exports to the default storage, for a requester who can
    still open the project. The reason is included only when it is one of
    ``EXPORT_LIMIT_MESSAGES``; the email otherwise carries the same safe job
    metadata as the completion email. Errors are logged and leave the job as is.
    """
    try:
        from tfc.utils.email import _default_from_email, _default_reply_to
        from tracer.utils.workspace_scope import project_for_member

        job = (
            BulkExportJob.objects.select_related(
                "project__organization",
                "created_by",
            )
            .filter(
                pk=job_id,
                status="failed",
                schedule__isnull=True,
                destination={},
            )
            .first()
        )
        if job is None or job.created_by is None:
            return
        user = job.created_by
        organization = job.project.organization
        recipient = (user.email or "").strip()
        if not recipient or not user.can_access_organization(organization):
            return
        # The same project and workspace access an export page read needs.
        project = project_for_member(user, organization.id, job.project_id)
        if project is None:
            return
        project_name = (project.name or "Observe project").strip()
        row_label = dict(BulkExportJob.ROW_TYPES).get(job.row_type, job.row_type)
        fmt_label = dict(BulkExportJob.FORMATS).get(job.format, job.format.upper())
        base_url = (getattr(settings, "APP_BASE_URL", "") or "").rstrip("/")
        downloads_url = f"{base_url}/dashboard/observe/{job.project_id}/downloads"
        next_step = (
            job.error
            if job.error in EXPORT_LIMIT_MESSAGES
            else "Please start the export again."
        )
        subject = f"Your {row_label.lower()} export failed ({project_name})"
        text_body = (
            f"Your {fmt_label} export of {row_label.lower()} for {project_name} "
            f"could not be completed.\n\n{next_step}\n\n"
            f"See your exports in the project's Downloads tab:\n{downloads_url}\n"
        )
        safe_project = html.escape(project_name)
        safe_row = html.escape(row_label.lower())
        safe_fmt = html.escape(fmt_label)
        safe_url = html.escape(downloads_url, quote=True)
        html_body = (
            f"<p>Your {safe_fmt} export of {safe_row} for "
            f"<strong>{safe_project}</strong> could not be completed.</p>"
            f"<p>{html.escape(next_step)}</p>"
            f'<p><a href="{safe_url}">Open project Downloads</a></p>'
        )
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=_default_from_email(),
            to=[recipient],
            reply_to=_default_reply_to(),
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
    except Exception as exc:
        # Best-effort notification boundary.
        private_logger.exception(
            "bulk_export_email_notification_failed", exc, job_id=str(job_id)
        )
        logger.warning(
            "bulk_export_email_notification_failed",
            job_id=str(job_id),
            error_class=type(exc).__name__,
        )


def _remove_unused_upload(job_id, destination, location):
    """Best-effort removal of a file whose job ended while it was uploaded.

    Only for the private export storage, where the key belongs to this job
    alone; nothing is ever deleted from a customer's bucket or warehouse.
    """
    if not isinstance(destination, (StorageExportDestination, GcsExportDestination)):
        return
    from tfc.utils.storage_client import get_storage_client

    try:
        get_storage_client().remove_object(destination._bucket(location), location)
    except Exception as exc:
        # The error class only: provider messages can name buckets or keys.
        private_logger.exception(
            "bulk_export_unused_upload_not_removed", exc, job_id=str(job_id)
        )
        logger.warning(
            "bulk_export_unused_upload_not_removed",
            job_id=str(job_id),
            error_class=type(exc).__name__,
        )


def run_export(job_id, *, destination=None, read_page=None):
    """Claim once; expose no file until every page and upload has succeeded."""
    now = timezone.now()
    if expire_queued_export(job_id, now=now):
        _notify_export_failed(job_id)
        return
    if not BulkExportJob.objects.filter(pk=job_id, status="queued").update(
        status="running",
        started_at=now,
        updated_at=now,
    ):
        return
    try:
        job = BulkExportJob.objects.select_related(
            "project__organization",
            "project__workspace",
            "created_by",
        ).get(pk=job_id)
        destination = destination or get_export_destination(job)
        read_page = read_page or read_observe_page
        cursor = None
        row_count = 0
        fields = {}
        with TemporaryDirectory(prefix="observe-export-") as directory:
            spool = Path(directory) / "rows.jsonl"
            with spool.open("w", encoding="utf-8") as target:
                while True:
                    if (timezone.now() - now).total_seconds() >= JOB_TIMEOUT_SECONDS:
                        raise ExportLimitReached(EXPORT_TIMED_OUT_MESSAGE)
                    page = read_page(job, cursor)
                    if not page.complete or (
                        page.has_more
                        and (not page.next_cursor or page.next_cursor == cursor)
                    ):
                        raise ValueError("Export page is incomplete or cannot continue")
                    if page.next_cursor and not page.has_more:
                        raise ValueError("Export continuation is inconsistent")
                    fields.update(dict.fromkeys(page.fields))
                    media_budget = ResolveBudget()
                    for index, row in enumerate(page.rows):
                        if index and index % MEDIA_BUDGET_ROWS == 0:
                            media_budget = ResolveBudget()
                        fields.update(dict.fromkeys(row))
                        # Offloaded media is exported as a data URI, never as
                        # a token; the job's project scopes the lookup. Media
                        # past the budget is a placeholder.
                        row = resolve_media(row, job.project_id, budget=media_budget)
                        target.write(
                            json.dumps(row, default=str, ensure_ascii=False) + "\n"
                        )
                    row_count += len(page.rows)
                    if not BulkExportJob.objects.filter(
                        pk=job_id, status="running"
                    ).update(row_count=row_count, updated_at=timezone.now()):
                        # Cancelled or timed out meanwhile: stop reading, since
                        # the job no longer counts against the export cap.
                        return
                    if not page.has_more:
                        break
                    cursor = page.next_cursor
            if not fields:
                fields[
                    {
                        "traces": "trace_id",
                        "spans": "span_id",
                        "sessions": "session_id",
                    }[job.row_type]
                ] = None
            extension = export_extension(job.format, job.compression)
            output = Path(directory) / f"export.{extension}"
            _write_file(
                spool, output, job.fields or list(fields), job.format, job.compression
            )
            prefix = "observe-exports/" if job.destination else PRIVATE_EXPORT_PREFIX
            # A warehouse window keeps one run key across its retries.
            run_key = (job.destination or {}).get("run_key") or job.id
            location = (
                f"{prefix}{job.project.organization_id}/{job.project_id}/"
                f"{run_key}.{extension}"
            )
            # A job that ended while its file was written uploads nothing.
            if not BulkExportJob.objects.filter(pk=job_id, status="running").exists():
                return
            # The destination stops at the same deadline as the page loop.
            destination.deadline = now.timestamp() + JOB_TIMEOUT_SECONDS
            with output.open("rb") as stream:
                destination.write(location, stream)
            from tracer.services.export_schedule import complete_scheduled_export

            completed = complete_scheduled_export(
                job, location=location, row_count=row_count
            )
            if not completed:
                # Cancelled or timed out during the upload: that result stands.
                _remove_unused_upload(job_id, destination, location)
            if completed and job.schedule_id is None and not job.destination:
                _notify_export_completed(job, row_count=row_count)
    except (ExportConfigurationError, ExportLimitReached) as exc:
        if fail_export(job_id, str(exc)):
            _notify_export_failed(job_id)
    except Exception as exc:
        # Top-level export job boundary: mark the job failed.
        # Never persist vendor errors, filter values or credentials in status.
        private_logger.exception("bulk_export_failed", exc, job_id=str(job_id))
        if fail_export(job_id):
            _notify_export_failed(job_id)
