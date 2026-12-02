import time
import traceback as tb_module
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import structlog
from django.db import DatabaseError, Error
from django.db.models import F, Q

from tfc.temporal.drop_in.decorator import temporal_activity
from tracer.utils.langfuse_upsert import upsert_langfuse_trace

logger = structlog.get_logger(__name__)

# Platforms that export data FROM Agentcc (push-based).
# Contrast with pull-based platforms that import data INTO Agentcc.
EXPORT_PLATFORMS = {"datadog", "posthog", "mixpanel", "cloud_storage", "message_queue"}

# Datadog neither deduplicates logs nor count metrics, so each request log is
# exported in exactly one half-open created_at window. The window ends this far
# before "now" so rows whose insert is still committing are picked up next run.
DATADOG_SETTLE_SECONDS = 60
# Exclusive upper bound of the last exported Datadog window (ISO-8601 string),
# stored in IntegrationConnection.sync_cursor.
DATADOG_EXPORTED_UNTIL_KEY = "datadog_exported_until"
# Window a failed run left unfinished: {sync_from, sync_to, after_created_at,
# after_id}, where (after_created_at, after_id) is the last row Datadog
# accepted. The next run resumes that window after that row.
DATADOG_PENDING_KEY = "datadog_export_pending"
# Coarse started_at bounds so the window scan can use the
# (organization, started_at) index. A row whose started_at is more than this
# far before the window start, or after the window end, is never exported.
DATADOG_STARTED_AT_SLACK = timedelta(hours=1)
DATADOG_BATCH_SIZE = 500
# Only the columns the Datadog payload uses; skips the request/response bodies.
DATADOG_LOG_FIELDS = (
    "id",
    "created_at",
    "started_at",
    "request_id",
    "model",
    "provider",
    "resolved_model",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost",
    "status_code",
    "is_stream",
    "is_error",
    "error_message",
    "cache_hit",
    "fallback_used",
    "guardrail_triggered",
    "routing_strategy",
)


@temporal_activity(time_limit=120, queue="tasks_s")
def poll_active_integrations():
    """Find integration connections due for sync and dispatch sync activities."""
    from integrations.models import (
        ConnectionStatus,
        IntegrationConnection,
        IntegrationPlatform,
    )

    now = datetime.now(UTC)

    connections = (
        IntegrationConnection.no_workspace_objects.filter(
            status=ConnectionStatus.ACTIVE,
            deleted=False,
        )
        .exclude(platform__in=[IntegrationPlatform.SLACK, IntegrationPlatform.GITHUB])
        .filter(
            Q(last_synced_at__isnull=True)
            | Q(last_synced_at__lte=now - timedelta(seconds=60))
        )
    )

    dispatched = 0
    for conn in connections:
        # Check if enough time has passed since last sync
        if conn.last_synced_at:
            elapsed = (now - conn.last_synced_at).total_seconds()
            if elapsed < conn.sync_interval_seconds:
                continue

        try:
            sync_integration_connection.delay(str(conn.id))
            dispatched += 1
        except Exception as e:
            logger.warning(
                "Failed to dispatch sync for connection",
                connection_id=str(conn.id),
                error=str(e),
            )

    logger.info("poll_active_integrations_complete", dispatched=dispatched)


@temporal_activity(time_limit=3600, queue="tasks_l", max_retries=2, retry_delay=60)
def sync_integration_connection(connection_id: str):
    """Sync traces from an external platform for a single connection."""
    # Ensure service/transformer modules are loaded
    import integrations.services.langfuse_service  # noqa: F401
    import integrations.transformers.langfuse_transformer  # noqa: F401
    from integrations.models import (
        ConnectionStatus,
        IntegrationConnection,
        IntegrationPlatform,
        SyncLog,
        SyncStatus,
    )
    from integrations.services.base import get_integration_service
    from integrations.services.credentials import CredentialManager
    from integrations.transformers.base import get_transformer

    try:
        connection = IntegrationConnection.no_workspace_objects.get(
            id=connection_id,
            deleted=False,
        )
    except IntegrationConnection.DoesNotExist:
        logger.warning("Connection not found or deleted", connection_id=connection_id)
        return

    if connection.status not in (
        ConnectionStatus.ACTIVE,
        ConnectionStatus.SYNCING,
        ConnectionStatus.BACKFILLING,
    ):
        logger.info(
            "Connection not in syncable state",
            connection_id=connection_id,
            status=connection.status,
        )
        return

    # Slack is an action-only destination. It has no project to import into and
    # must remain active for alert delivery instead of entering the sync path.
    if connection.platform == IntegrationPlatform.SLACK:
        return

    # Route push-based export platforms to their own handler.
    if connection.platform in EXPORT_PLATFORMS:
        _sync_export_integration(connection)
        return

    if not connection.project_id:
        logger.warning(
            "Connection project deleted, pausing",
            connection_id=connection_id,
        )
        connection.status = ConnectionStatus.PAUSED
        connection.status_message = "Target project was deleted. Please reconfigure."
        connection.save(update_fields=["status", "status_message", "updated_at"])
        return

    # Set status to syncing
    connection.status = ConnectionStatus.SYNCING
    connection.save(update_fields=["status", "updated_at"])

    now = datetime.now(UTC)
    # For backfill: use backfill_from date if set, otherwise sync from epoch
    # For incremental: use last_synced_at with overlap buffer
    if not connection.last_synced_at:
        sync_from = connection.backfill_from or datetime(2020, 1, 1, tzinfo=UTC)
    else:
        # Overlap buffer: re-scan the last 5 minutes to catch traces that
        # were in-flight during the previous sync (some sources index async,
        # so traces may not appear in the list API immediately).
        # Upsert (update_or_create) makes this idempotent.
        sync_from = connection.last_synced_at - timedelta(minutes=5)
    sync_to = now

    # Create sync log (SyncLog extends BaseModel but has no org/workspace fields)
    sync_log = SyncLog.objects.create(
        connection=connection,
        started_at=now,
        sync_from=sync_from,
        sync_to=sync_to,
    )

    total_traces_fetched = 0
    total_traces_created = 0
    total_traces_updated = 0
    total_spans = 0
    total_scores = 0
    failed_trace_ids: list = []  # Track rate-limited traces for retry

    try:
        # Decrypt credentials
        credentials = CredentialManager.decrypt(bytes(connection.encrypted_credentials))
        ca_cert = connection.ca_certificate or None

        # Get service and transformer
        service = get_integration_service(connection.platform)
        transformer = get_transformer(connection.platform)

        page = 1
        has_more = True

        while has_more:
            # Check if project was deleted mid-sync (FK is SET_NULL on delete)
            still_linked = IntegrationConnection.no_workspace_objects.filter(
                id=connection_id, project__isnull=False, deleted=False
            ).exists()
            if not still_linked:
                logger.warning(
                    "project_deleted_during_sync",
                    connection_id=connection_id,
                    traces_synced_before_abort=total_traces_fetched,
                )
                connection.refresh_from_db()
                connection.status = ConnectionStatus.PAUSED
                connection.status_message = (
                    "Target project was deleted during sync. Please reconfigure."
                )
                connection.save(
                    update_fields=["status", "status_message", "updated_at"]
                )
                sync_log.status = (
                    SyncStatus.PARTIAL
                    if total_traces_fetched > 0
                    else SyncStatus.FAILED
                )
                sync_log.completed_at = datetime.now(UTC)
                sync_log.traces_fetched = total_traces_fetched
                sync_log.traces_created = total_traces_created
                sync_log.traces_updated = total_traces_updated
                sync_log.spans_synced = total_spans
                sync_log.scores_synced = total_scores
                sync_log.error_message = "Project deleted during sync"
                sync_log.save()
                return

            # Fetch page of traces (with 429 retry)
            result = _retry_on_429(
                service.fetch_traces,
                host_url=connection.host_url,
                credentials=credentials,
                from_timestamp=sync_from.isoformat(),
                to_timestamp=sync_to.isoformat(),
                page=page,
                limit=100,
                ca_certificate=ca_cert,
                label=f"fetch_traces_page_{page}",
            )

            traces = result.get("traces", [])
            has_more = result.get("has_more", False)
            page = result.get("next_page", page + 1)

            for trace_summary in traces:
                try:
                    # Fetch full trace detail with retry on rate limit
                    full_trace = _retry_on_429(
                        service.fetch_trace_detail,
                        host_url=connection.host_url,
                        credentials=credentials,
                        trace_id=trace_summary["id"],
                        ca_certificate=ca_cert,
                        label=f"trace_detail_{trace_summary['id'][:8]}",
                    )

                    # Transform and upsert
                    created, spans_count, scores_count = upsert_langfuse_trace(
                        assembled_trace=full_trace,
                        transformer=transformer,
                        project_id=str(connection.project_id),
                        org=connection.organization,
                        workspace=connection.workspace,
                        org_id=connection.organization_id,
                        source_origin=connection.host_url,
                        source_project_id=full_trace.get("projectId"),
                    )

                    total_traces_fetched += 1
                    if created:
                        total_traces_created += 1
                    else:
                        total_traces_updated += 1
                    total_spans += spans_count
                    total_scores += scores_count

                except Exception as e:
                    failed_trace_ids.append(trace_summary["id"])
                    logger.warning(
                        "Failed to sync individual trace",
                        connection_id=connection_id,
                        trace_id=trace_summary.get("id"),
                        error=str(e),
                    )

                # Rate limit courtesy: 500ms between trace detail fetches
                time.sleep(0.5)

            # Rate limit courtesy: 1s between pages
            if has_more:
                time.sleep(1)

        # Retry failed traces with longer backoff (rate limits should have reset)
        if failed_trace_ids:
            logger.info(
                "retrying_failed_traces",
                connection_id=connection_id,
                count=len(failed_trace_ids),
            )
            time.sleep(5)  # Wait for rate limit window to reset
            for trace_id in failed_trace_ids:
                try:
                    full_trace = _retry_on_429(
                        service.fetch_trace_detail,
                        host_url=connection.host_url,
                        credentials=credentials,
                        trace_id=trace_id,
                        ca_certificate=ca_cert,
                        label=f"retry_{trace_id[:8]}",
                        max_retries=5,
                    )
                    created, spans_count, scores_count = upsert_langfuse_trace(
                        assembled_trace=full_trace,
                        transformer=transformer,
                        project_id=str(connection.project_id),
                        org=connection.organization,
                        workspace=connection.workspace,
                        org_id=connection.organization_id,
                        source_origin=connection.host_url,
                        source_project_id=full_trace.get("projectId"),
                    )
                    total_traces_fetched += 1
                    if created:
                        total_traces_created += 1
                    else:
                        total_traces_updated += 1
                    total_spans += spans_count
                    total_scores += scores_count
                except Exception as e:
                    logger.warning(
                        "retry_also_failed",
                        trace_id=trace_id,
                        error=str(e),
                    )
                time.sleep(1)  # 1s between retries

        # Backfill incomplete traces (detail fetched before observations were ready)
        from tracer.models.observation_span import ObservationSpan as ObsSpan
        from tracer.models.trace import Trace

        _project_id = str(connection.project_id)
        traces_with_spans = (
            ObsSpan.no_workspace_objects.filter(trace__project_id=_project_id)
            .values_list("trace_id", flat=True)
            .distinct()
        )
        # Read the repairs above on primary; the unevaluated span subquery
        # inherits this connection as part of the same SQL statement.
        incomplete_traces = list(
            Trace.no_workspace_objects.using("default")
            .filter(project_id=_project_id, external_id__isnull=False)
            .exclude(external_id="")
            .exclude(id__in=traces_with_spans)
        )
        if incomplete_traces:
            logger.info(
                "backfilling_incomplete_traces",
                connection_id=connection_id,
                count=len(incomplete_traces),
            )
            # Wait for Langfuse to finish processing observations
            time.sleep(5)
            for inc_trace in incomplete_traces:
                try:
                    full_trace = _retry_on_429(
                        service.fetch_trace_detail,
                        host_url=connection.host_url,
                        credentials=credentials,
                        trace_id=inc_trace.external_id,
                        ca_certificate=ca_cert,
                        label=f"backfill_{inc_trace.external_id[:8]}",
                        max_retries=5,
                    )
                    if full_trace.get("observations"):
                        _, spans_count, scores_count = upsert_langfuse_trace(
                            assembled_trace=full_trace,
                            transformer=transformer,
                            project_id=str(connection.project_id),
                            org=connection.organization,
                            workspace=connection.workspace,
                            org_id=connection.organization_id,
                            source_origin=connection.host_url,
                            source_project_id=full_trace.get("projectId"),
                        )
                        total_spans += spans_count
                        total_scores += scores_count
                    else:
                        logger.info(
                            "backfill_still_empty",
                            trace_id=inc_trace.external_id,
                        )
                    time.sleep(1)
                except Exception as e:
                    logger.warning(
                        "Failed to backfill incomplete trace",
                        trace_id=inc_trace.external_id,
                        error=str(e),
                    )

        # Success: update connection state
        update_fields = ["status", "last_synced_at", "status_message", "updated_at"]
        connection.status = ConnectionStatus.ACTIVE
        connection.last_synced_at = sync_to
        connection.status_message = ""
        # Mark backfill complete if this was a backfill run
        if not connection.backfill_completed:
            connection.backfill_completed = True
            update_fields.append("backfill_completed")
        connection.save(update_fields=update_fields)

        # Atomically update counters
        IntegrationConnection.no_workspace_objects.filter(id=connection_id).update(
            total_traces_synced=F("total_traces_synced")
            + total_traces_created
            + total_traces_updated,
            total_spans_synced=F("total_spans_synced") + total_spans,
            total_scores_synced=F("total_scores_synced") + total_scores,
        )

        # Finalize sync log
        sync_log.status = (
            SyncStatus.SUCCESS if total_traces_fetched > 0 else SyncStatus.NO_NEW_DATA
        )
        sync_log.completed_at = datetime.now(UTC)
        sync_log.traces_fetched = total_traces_fetched
        sync_log.traces_created = total_traces_created
        sync_log.traces_updated = total_traces_updated
        sync_log.spans_synced = total_spans
        sync_log.scores_synced = total_scores
        sync_log.save()

        logger.info(
            "sync_complete",
            connection_id=connection_id,
            traces=total_traces_fetched,
            spans=total_spans,
            scores=total_scores,
        )

    except Exception as e:
        logger.warning(
            "sync_failed",
            connection_id=connection_id,
            error=str(e),
            traces_ingested_before_failure=total_traces_fetched,
            exc_info=True,
        )

        error_msg = str(e)

        # Determine error type — prefer HTTP status code when available
        import requests as requests_lib

        http_status = None
        if isinstance(e, requests_lib.exceptions.HTTPError) and e.response is not None:
            http_status = e.response.status_code

        if http_status == 401 or (
            http_status is None and ("401" in error_msg or "Unauthorized" in error_msg)
        ):
            connection.status = ConnectionStatus.ERROR
            connection.status_message = (
                "Authentication failed. Your API keys may have been rotated or revoked."
            )
            sync_log.status = SyncStatus.FAILED
        elif http_status == 429 or (http_status is None and "429" in error_msg):
            # Restore to active for rate limits — next cycle will retry
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = ""
            sync_log.status = SyncStatus.RATE_LIMITED
        elif http_status == 404 or (http_status is None and "404" in error_msg):
            connection.status = ConnectionStatus.ERROR
            connection.status_message = (
                "Langfuse project not found. It may have been deleted."
            )
            sync_log.status = SyncStatus.FAILED
        else:
            connection.status = ConnectionStatus.ERROR
            connection.status_message = f"Sync failed: {error_msg[:500]}"
            sync_log.status = SyncStatus.FAILED

        # Credit traces that were already ingested before the failure.
        # Data was upserted per-trace, so the DB has them even if sync didn't complete.
        if total_traces_fetched > 0:
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = (
                f"Partial sync: {total_traces_fetched} traces ingested before error. "
                f"{error_msg[:200]}"
            )
            connection.last_synced_at = datetime.now(UTC)
            sync_log.status = SyncStatus.PARTIAL
            IntegrationConnection.no_workspace_objects.filter(id=connection_id).update(
                total_traces_synced=F("total_traces_synced")
                + total_traces_created
                + total_traces_updated,
                total_spans_synced=F("total_spans_synced") + total_spans,
                total_scores_synced=F("total_scores_synced") + total_scores,
            )

        connection.save(
            update_fields=["status", "status_message", "last_synced_at", "updated_at"]
        )

        sync_log.error_message = error_msg[:1000]
        sync_log.error_details = {
            "error": error_msg,
            "type": type(e).__name__,
            "traceback": tb_module.format_exc(),
        }
        sync_log.completed_at = datetime.now(UTC)
        sync_log.traces_fetched = total_traces_fetched
        sync_log.traces_created = total_traces_created
        sync_log.traces_updated = total_traces_updated
        sync_log.spans_synced = total_spans
        sync_log.scores_synced = total_scores
        sync_log.save()


class ExportLockLost(RuntimeError):
    """The per-connection export lock ended before the run finished."""


class _ExportLock:
    """Result of _export_run_lock; truthy when this worker holds the lock."""

    def __init__(self, db, acquired):
        self._db = db
        self.acquired = acquired

    def __bool__(self):
        return self.acquired

    def is_held(self):
        """Whether the lock session is still alive and still holds the lock.

        Asks pg_locks instead of running a bare query: if the session was
        ended and Django reconnected, the new session holds no lock. The query
        also keeps the lock transaction from sitting idle between batches.
        """
        if not self.acquired:
            return False
        try:
            with self._db.cursor() as cursor:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks"
                    " WHERE locktype = 'advisory' AND granted"
                    " AND pid = pg_backend_pid())"
                )
                return bool(cursor.fetchone()[0])
        except Error:
            return False

    def ensure_held(self):
        if not self.is_held():
            raise ExportLockLost(
                "Export lock was lost; stopped without moving the export window."
            )


@contextmanager
def _export_run_lock(connection):
    """Yield an _ExportLock that is truthy when this worker is the only exporter.

    The transaction-scoped advisory lock lives on a dedicated connection that
    keeps its transaction open for the whole run, so it stays pinned even behind
    a transaction-pooling PgBouncer. Closing that connection ends the
    transaction and releases the lock on success, failure or cancellation.
    """
    from django.db import connections

    lock_db = connections["default"].copy()
    try:
        lock_db.set_autocommit(False)
        with lock_db.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                [f"integration_export:{connection.pk}"],
            )
            acquired = bool(cursor.fetchone()[0])
        yield _ExportLock(lock_db, acquired)
    finally:
        lock_db.close()


def _reload_syncable(connection):
    """Reload the connection from the primary and report whether it may sync."""
    from integrations.models import ConnectionStatus, IntegrationConnection

    try:
        connection.refresh_from_db(using="default")
    except IntegrationConnection.DoesNotExist:
        return False
    return not connection.deleted and connection.status in (
        ConnectionStatus.ACTIVE,
        ConnectionStatus.SYNCING,
        ConnectionStatus.BACKFILLING,
    )


def _sync_export_integration(connection):
    """Export Agentcc request logs to a push-based integration (Datadog, PostHog, etc.).

    Datadog runs hold a per-connection lock, so overlapping dispatches (poller,
    sync now, activity retries) never export the same window twice.
    """
    if connection.platform != "datadog":
        _run_export_integration(connection)
        return

    with _export_run_lock(connection) as lock:
        if not lock:
            logger.info(
                "export_already_running",
                connection_id=str(connection.id),
                platform=connection.platform,
            )
            return
        # The caller may hold a copy loaded before the previous run committed its
        # watermark; only the state read under the lock decides the next window.
        if not _reload_syncable(connection):
            logger.info(
                "Connection not in syncable state",
                connection_id=str(connection.id),
                status=connection.status,
            )
            return
        _run_export_integration(connection, lock=lock)


def _cursor_dict(connection):
    cursor = connection.sync_cursor
    return dict(cursor) if isinstance(cursor, dict) else {}


def _cursor_time(value):
    """Parse a timestamp this module wrote into sync_cursor."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"cursor time has no timezone: {value!r}")
    return parsed


def _datadog_export_window(connection, now):
    """Return (sync_from, sync_to, resume_after) for the next Datadog export.

    The window is the half-open created_at range [sync_from, sync_to). When a
    failed run left a window unfinished, that window is returned unchanged with
    resume_after set to the (created_at, id) of the last row Datadog accepted.
    """
    cursor = connection.sync_cursor
    invalid = not isinstance(cursor, dict)
    if invalid:
        cursor = {}

    pending = cursor.get(DATADOG_PENDING_KEY)
    if pending:
        try:
            return (
                _cursor_time(pending["sync_from"]),
                _cursor_time(pending["sync_to"]),
                (
                    _cursor_time(pending["after_created_at"]),
                    uuid.UUID(pending["after_id"]),
                ),
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            invalid = True

    exported_until = None
    if cursor.get(DATADOG_EXPORTED_UNTIL_KEY):
        try:
            exported_until = _cursor_time(cursor[DATADOG_EXPORTED_UNTIL_KEY])
        except (TypeError, ValueError):
            invalid = True

    if invalid:
        logger.warning(
            "datadog_export_cursor_invalid",
            connection_id=str(connection.id),
        )

    if exported_until:
        sync_from = exported_until
    elif invalid and connection.last_synced_at:
        # Best effort: a run that starts a fresh window ends it this far before
        # the run time it stores in last_synced_at. After a resumed window the
        # real end can be earlier, so a few rows may be skipped.
        sync_from = connection.last_synced_at - timedelta(
            seconds=DATADOG_SETTLE_SECONDS
        )
    elif connection.last_synced_at:
        sync_from = connection.last_synced_at
    else:
        sync_from = connection.backfill_from or (now - timedelta(hours=24))
    # Never let the bound move backwards, even if the clock does.
    sync_to = max(now - timedelta(seconds=DATADOG_SETTLE_SECONDS), sync_from)
    return sync_from, sync_to, None


def _run_export_integration(connection, lock=None):
    """Run one export for a push-based integration.

    lock is the _ExportLock a Datadog run holds; it is checked before anything
    that moves the export window.
    """
    from integrations.models import (
        ConnectionStatus,
        SyncLog,
        SyncStatus,
    )
    from integrations.services.base import get_integration_service
    from integrations.services.credentials import CredentialManager
    from integrations.services.registry import ensure_services_loaded

    ensure_services_loaded()

    connection_id = str(connection.id)

    now = datetime.now(UTC)
    resume_after = None

    # Determine time window for log export (before SYNCING is saved, so an
    # unreadable cursor cannot leave the connection stuck in SYNCING).
    if connection.platform == "datadog":
        # Contiguous, non-overlapping windows: Datadog does not deduplicate.
        sync_from, sync_to, resume_after = _datadog_export_window(connection, now)
    elif not connection.last_synced_at:
        # First sync: export logs from the last 24 hours (or backfill_from).
        sync_from = connection.backfill_from or (now - timedelta(hours=24))
        sync_to = now
    else:
        # Incremental: overlap by 1 minute for safety (target deduplicates).
        sync_from = connection.last_synced_at - timedelta(minutes=1)
        sync_to = now

    connection.status = ConnectionStatus.SYNCING
    connection.save(update_fields=["status", "updated_at"])

    sync_log = SyncLog.objects.create(
        connection=connection,
        started_at=now,
        sync_from=sync_from,
        sync_to=sync_to,
    )

    try:
        credentials = CredentialManager.decrypt(bytes(connection.encrypted_credentials))
        service = get_integration_service(connection.platform)

        _platform_exporters = {
            "posthog": _export_posthog,
            "mixpanel": _export_mixpanel,
            "cloud_storage": _export_cloud_storage,
            "message_queue": _export_message_queue,
        }

        exporter = _platform_exporters.get(connection.platform)
        if connection.platform == "datadog":
            exported = _export_datadog(
                connection,
                credentials,
                service,
                sync_from,
                sync_to,
                resume_after=resume_after,
                lock=lock,
            )
        elif exporter:
            exported = exporter(connection, credentials, service, sync_from, sync_to)
        else:
            logger.warning(
                "export_platform_not_implemented",
                platform=connection.platform,
                connection_id=connection_id,
            )
            exported = {"logs_sent": 0, "metrics_sent": 0}

        logs_sent = exported.get("logs_sent", 0)
        metrics_sent = exported.get("metrics_sent", 0)

        if lock is not None:
            lock.ensure_held()

        # Success: update connection state.
        update_fields = ["status", "last_synced_at", "status_message", "updated_at"]
        connection.status = ConnectionStatus.ACTIVE
        # Run time: the poller and the sync-now cooldown read last_synced_at.
        connection.last_synced_at = now
        connection.status_message = ""
        if connection.platform == "datadog":
            cursor = _cursor_dict(connection)
            cursor.pop(DATADOG_PENDING_KEY, None)
            cursor[DATADOG_EXPORTED_UNTIL_KEY] = sync_to.isoformat()
            connection.sync_cursor = cursor
            update_fields.append("sync_cursor")
        if not connection.backfill_completed:
            connection.backfill_completed = True
            update_fields.append("backfill_completed")
        connection.save(update_fields=update_fields)

        # Use traces_fetched to store total items exported.
        sync_log.status = (
            SyncStatus.SUCCESS if logs_sent > 0 else SyncStatus.NO_NEW_DATA
        )
        sync_log.completed_at = datetime.now(UTC)
        sync_log.traces_fetched = logs_sent
        sync_log.traces_created = logs_sent
        sync_log.spans_synced = metrics_sent
        sync_log.save()

        logger.info(
            "export_complete",
            connection_id=connection_id,
            platform=connection.platform,
            logs_sent=logs_sent,
            metrics_sent=metrics_sent,
        )

    except Exception as e:
        logger.warning(
            "export_failed",
            connection_id=connection_id,
            platform=connection.platform,
            error=str(e),
            exc_info=True,
        )

        import requests as requests_lib

        error_msg = str(e)
        http_status = None
        if isinstance(e, requests_lib.exceptions.HTTPError) and e.response is not None:
            http_status = e.response.status_code

        if isinstance(e, ExportLockLost):
            # Another exporter may own the window now; leave the cursor alone
            # and stay pollable.
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = ""
            sync_log.status = SyncStatus.FAILED
        elif http_status in (401, 403) or (
            http_status is None and ("401" in error_msg or "403" in error_msg)
        ):
            connection.status = ConnectionStatus.ERROR
            connection.status_message = "Authentication failed. Check your API key."
            sync_log.status = SyncStatus.FAILED
        elif http_status == 429 or (http_status is None and "429" in error_msg):
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = ""
            sync_log.status = SyncStatus.RATE_LIMITED
        else:
            connection.status = ConnectionStatus.ERROR
            connection.status_message = f"Export failed: {error_msg[:500]}"
            sync_log.status = SyncStatus.FAILED

        connection.save(update_fields=["status", "status_message", "updated_at"])
        sync_log.error_message = error_msg[:1000]
        sync_log.error_details = {
            "error": error_msg,
            "type": type(e).__name__,
            "traceback": tb_module.format_exc(),
        }
        sync_log.completed_at = datetime.now(UTC)
        sync_log.save()


def _save_datadog_progress(connection, lock, sync_from, sync_to, after):
    """Record the last row Datadog accepted, so a failed run resumes after it."""
    if lock is not None:
        lock.ensure_held()
    after_created_at, after_id = after
    cursor = _cursor_dict(connection)
    cursor[DATADOG_PENDING_KEY] = {
        "sync_from": sync_from.isoformat(),
        "sync_to": sync_to.isoformat(),
        "after_created_at": after_created_at.isoformat(),
        "after_id": str(after_id),
    }
    connection.sync_cursor = cursor
    connection.save(update_fields=["sync_cursor", "updated_at"])


def _export_datadog(
    connection,
    credentials,
    service,
    sync_from,
    sync_to,
    resume_after=None,
    lock=None,
):
    """Export AgentccRequestLog entries to Datadog as logs + metrics.

    Logs and metrics cover the same rows: those whose created_at falls in the
    half-open window [sync_from, sync_to). Successive windows are contiguous, so
    each row is sent and counted once. After each accepted log batch the
    position is saved, so a failed run resumes after it (resume_after) instead
    of sending the accepted batches again.
    """
    from django.db.models import Avg, Count, Sum

    from agentcc.models import AgentccRequestLog

    # Read the primary: a lagging replica could hide rows inside the window,
    # and the next window starts after it.
    qs = (
        AgentccRequestLog.objects.using("default")
        .filter(
            organization_id=connection.organization_id,
            deleted=False,
            created_at__gte=sync_from,
            created_at__lt=sync_to,
        )
        .filter(
            Q(started_at__isnull=True)
            | Q(
                started_at__gte=sync_from - DATADOG_STARTED_AT_SLACK,
                started_at__lt=sync_to + DATADOG_STARTED_AT_SLACK,
            )
        )
        .order_by("created_at", "id")
    )

    # If workspace is set on the connection, scope to that workspace.
    if connection.workspace_id:
        qs = qs.filter(workspace_id=connection.workspace_id)

    total_logs_sent = 0
    after = resume_after

    while True:
        # Keyset pagination: rows committed mid-run cannot shift later pages.
        page = qs
        if after is not None:
            after_created_at, after_id = after
            page = page.filter(
                Q(created_at__gt=after_created_at)
                | Q(created_at=after_created_at, id__gt=after_id)
            )
        batch = list(page.only(*DATADOG_LOG_FIELDS)[:DATADOG_BATCH_SIZE])
        if not batch:
            break

        dd_logs = []
        for log in batch:
            tags = [
                f"model:{log.model}",
                f"provider:{log.provider}",
                f"status_code:{log.status_code}",
            ]
            if log.is_error:
                tags.append("error:true")
            if log.cache_hit:
                tags.append("cache:hit")
            if log.guardrail_triggered:
                tags.append("guardrail:triggered")
            if log.routing_strategy:
                tags.append(f"routing:{log.routing_strategy}")

            status = "error" if log.is_error else "info"
            message = (
                f"[{log.provider}] {log.model} "
                f"status={log.status_code} "
                f"latency={log.latency_ms}ms "
                f"tokens={log.total_tokens} "
                f"cost=${log.cost}"
            )
            if log.error_message:
                message += f" error={log.error_message[:200]}"

            # ISO-8601 date for log timestamp.
            log_date = ""
            if log.started_at:
                log_date = log.started_at.isoformat()
            elif log.created_at:
                log_date = log.created_at.isoformat()

            dd_log = {
                "message": message,
                "ddtags": ",".join(tags),
                "status": status,
                "date": log_date,
                "attributes": {
                    "request_id": log.request_id,
                    "model": log.model,
                    "provider": log.provider,
                    "resolved_model": log.resolved_model,
                    "latency_ms": log.latency_ms,
                    "input_tokens": log.input_tokens,
                    "output_tokens": log.output_tokens,
                    "total_tokens": log.total_tokens,
                    "cost": float(log.cost) if log.cost else 0,
                    "status_code": log.status_code,
                    "is_stream": log.is_stream,
                    "is_error": log.is_error,
                    "cache_hit": log.cache_hit,
                    "fallback_used": log.fallback_used,
                    "guardrail_triggered": log.guardrail_triggered,
                    "started_at": log.started_at.isoformat() if log.started_at else "",
                },
            }
            dd_logs.append(dd_log)

        result = service.export_logs(credentials, dd_logs)
        total_logs_sent += result.get("sent", 0)
        after = (batch[-1].created_at, batch[-1].id)
        _save_datadog_progress(connection, lock, sync_from, sync_to, after)

        logger.debug(
            "datadog_batch_sent",
            batch_size=len(dd_logs),
            total_sent=total_logs_sent,
        )

    # Export aggregated metrics over the same rows as the logs above.
    metrics_sent = 0
    agg = qs.aggregate(
        total_requests=Count("id"),
        total_errors=Count("id", filter=Q(is_error=True)),
        avg_latency=Avg("latency_ms"),
        total_input_tokens=Sum("input_tokens"),
        total_output_tokens=Sum("output_tokens"),
        total_cost=Sum("cost"),
    )

    ts = int(sync_to.timestamp())
    series = []
    metric_prefix = "agentcc.gateway"

    if agg["total_requests"]:
        series.append(
            {
                "metric": f"{metric_prefix}.requests",
                "type": 1,  # count
                "points": [{"timestamp": ts, "value": agg["total_requests"]}],
                "tags": [f"org:{connection.organization_id}"],
            }
        )
    if agg["total_errors"]:
        series.append(
            {
                "metric": f"{metric_prefix}.errors",
                "type": 1,
                "points": [{"timestamp": ts, "value": agg["total_errors"]}],
                "tags": [f"org:{connection.organization_id}"],
            }
        )
    if agg["avg_latency"] is not None:
        series.append(
            {
                "metric": f"{metric_prefix}.latency_ms",
                "type": 3,  # gauge
                "points": [{"timestamp": ts, "value": float(agg["avg_latency"])}],
                "tags": [f"org:{connection.organization_id}"],
            }
        )
    if agg["total_input_tokens"]:
        series.append(
            {
                "metric": f"{metric_prefix}.input_tokens",
                "type": 1,
                "points": [{"timestamp": ts, "value": agg["total_input_tokens"]}],
                "tags": [f"org:{connection.organization_id}"],
            }
        )
    if agg["total_output_tokens"]:
        series.append(
            {
                "metric": f"{metric_prefix}.output_tokens",
                "type": 1,
                "points": [{"timestamp": ts, "value": agg["total_output_tokens"]}],
                "tags": [f"org:{connection.organization_id}"],
            }
        )
    if agg["total_cost"]:
        series.append(
            {
                "metric": f"{metric_prefix}.cost",
                "type": 1,
                "points": [{"timestamp": ts, "value": float(agg["total_cost"])}],
                "tags": [f"org:{connection.organization_id}"],
            }
        )

    if series:
        if lock is not None:
            lock.ensure_held()
        result = service.export_metrics(credentials, series)
        metrics_sent = result.get("sent", 0)

    return {"logs_sent": total_logs_sent, "metrics_sent": metrics_sent}


def _get_export_queryset(connection, sync_from, sync_to):
    """Build the shared AgentccRequestLog queryset for export platforms."""
    from agentcc.models import AgentccRequestLog

    qs = (
        AgentccRequestLog.objects.filter(
            organization=connection.organization,
            deleted=False,
        )
        .filter(
            Q(started_at__gte=sync_from, started_at__lt=sync_to)
            | Q(
                started_at__isnull=True,
                created_at__gte=sync_from,
                created_at__lt=sync_to,
            )
        )
        .order_by("started_at", "created_at")
    )
    if connection.workspace_id:
        qs = qs.filter(workspace=connection.workspace)
    return qs


def _batch_export(qs, transform_fn, send_fn, batch_size=500):
    """Generic batched export loop. Returns total items sent."""
    total_sent = 0
    offset = 0

    while True:
        batch = list(qs[offset : offset + batch_size])
        if not batch:
            break

        payload = [transform_fn(log) for log in batch]
        result = send_fn(payload)
        total_sent += result.get("sent", 0)
        offset += batch_size

    return total_sent


def _export_posthog(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to PostHog as events."""
    from integrations.schemas import ExportEvent

    qs = _get_export_queryset(connection, sync_from, sync_to)
    total = _batch_export(
        qs,
        lambda log: ExportEvent.from_request_log(log).model_dump(),
        lambda events: service.export_events(connection.host_url, credentials, events),
    )
    return {"logs_sent": total, "metrics_sent": 0}


def _export_mixpanel(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to Mixpanel as events."""
    from integrations.schemas import ExportEvent

    qs = _get_export_queryset(connection, sync_from, sync_to)
    total = _batch_export(
        qs,
        lambda log: ExportEvent.from_request_log(log).model_dump(),
        lambda events: service.export_events(credentials, events),
    )
    return {"logs_sent": total, "metrics_sent": 0}


def _export_cloud_storage(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to cloud object storage as gzip JSONL."""
    from integrations.schemas import ExportLogRecord

    qs = _get_export_queryset(connection, sync_from, sync_to)
    total = _batch_export(
        qs,
        lambda log: ExportLogRecord.from_request_log(log).model_dump(),
        lambda logs: service.export_logs(credentials, logs),
    )
    return {"logs_sent": total, "metrics_sent": 0}


def _export_message_queue(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to a message queue (SQS / Pub/Sub)."""
    from integrations.schemas import ExportLogRecord

    qs = _get_export_queryset(connection, sync_from, sync_to)
    total = _batch_export(
        qs,
        lambda log: ExportLogRecord.from_request_log(log).model_dump(),
        lambda logs: service.publish_logs(credentials, logs),
    )
    return {"logs_sent": total, "metrics_sent": 0}


_RETRYABLE_STATUS_CODES = {429, 502, 503, 504}


def _retry_on_429(fn, *args, max_retries=3, label="api_call", **kwargs):
    """Call *fn* with exponential backoff on transient HTTP errors (429/502/503/504)."""
    import requests as requests_lib

    for attempt in range(max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except requests_lib.exceptions.HTTPError as e:
            if (
                e.response is not None
                and e.response.status_code in _RETRYABLE_STATUS_CODES
                and attempt < max_retries
            ):
                wait = 2**attempt  # 1s, 2s, 4s
                logger.info(
                    "retryable_http_error_retrying",
                    label=label,
                    status_code=e.response.status_code,
                    attempt=attempt + 1,
                    wait_seconds=wait,
                )
                time.sleep(wait)
            else:
                raise


@temporal_activity(time_limit=120, queue="tasks_s")
def check_integration_error_alerts():
    """Send email alerts for connections that have been in error state > 1 hour."""
    from integrations.models import ConnectionStatus, IntegrationConnection

    one_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    twenty_four_hours_ago = datetime.now(UTC) - timedelta(hours=24)

    connections_in_error = IntegrationConnection.no_workspace_objects.filter(
        status=ConnectionStatus.ERROR,
        deleted=False,
        updated_at__lte=one_hour_ago,
    ).filter(
        Q(last_error_notified_at__isnull=True)
        | Q(last_error_notified_at__lte=twenty_four_hours_ago)
    )

    for conn in connections_in_error:
        recipients = _reachable_admin_emails(conn)
        if not recipients:
            # Nobody to tell: no owner or admin, or every one of them has
            # unsubscribed from integration error emails. Leave the
            # connection out of this run instead of claiming a send that
            # goes nowhere; a later run alerts whoever opts back in.
            logger.info(
                "integration_error_alert_no_recipients", connection_id=str(conn.id)
            )
            continue
        # Stamp the connection before sending. A pass that outlives its time
        # limit keeps working through the list it read while the next pass
        # lists the connections it has not reached yet; only the pass whose
        # update stamps the connection sends its email.
        notified_at = datetime.now(UTC)
        claimed = False
        try:
            claimed = bool(
                IntegrationConnection.no_workspace_objects.filter(id=conn.id)
                .filter(
                    Q(last_error_notified_at__isnull=True)
                    | Q(last_error_notified_at__lte=twenty_four_hours_ago)
                )
                .update(last_error_notified_at=notified_at)
            )
            if not claimed:
                continue
            _send_error_notification(conn, recipients)
        except Exception as e:
            # email_helper raises only when no admin was reached, so the stamp
            # is given back below and a later pass retries.
            logger.warning(
                "Failed to send error notification",
                connection_id=str(conn.id),
                error=str(e),
            )
            if claimed:
                _release_error_notified_at(conn, notified_at)


def _release_error_notified_at(conn, notified_at):
    """Give back a stamp whose email was not sent, so a later pass retries.

    Left alone if another pass has stamped the connection since.
    """
    from integrations.models import IntegrationConnection

    try:
        IntegrationConnection.no_workspace_objects.filter(
            id=conn.id, last_error_notified_at=notified_at
        ).update(last_error_notified_at=conn.last_error_notified_at)
    except DatabaseError:
        logger.warning(
            "Failed to release error notification stamp",
            connection_id=str(conn.id),
            exc_info=True,
        )


def _admin_emails(connection) -> list[str]:
    """The org's active owners and admins, who get integration error alerts."""
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    return list(
        User.objects.filter(
            organization=connection.organization,
            organization_role__in=[OrganizationRoles.OWNER, OrganizationRoles.ADMIN],
            is_active=True,
        ).values_list("email", flat=True)
    )


def _reachable_admin_emails(connection) -> list[str]:
    """Admin addresses still subscribed to integration error emails."""
    from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS, recipient_links

    return [
        link.email
        for link in recipient_links(_admin_emails(connection), INTEGRATION_ERRORS)
    ]


def _send_error_notification(connection, recipient_emails=None):
    """Send email notification for a connection in error state, to the admin
    addresses already resolved by the caller, else to every admin."""
    from tfc.utils.email import email_helper
    from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS

    if recipient_emails is None:
        recipient_emails = _admin_emails(connection)
    if not recipient_emails:
        return

    subject = f"Integration Error: {connection.display_name}"

    email_helper(
        subject,
        "integration_error.html",
        {
            "connection_name": connection.display_name,
            "platform": connection.get_platform_display(),
            "error_message": connection.status_message or "Unknown error",
        },
        recipient_emails,
        notification_category=INTEGRATION_ERRORS,
    )


def start_backfill_workflow(connection_id: str):
    """Start a backfill by dispatching the sync activity for the full time range."""
    # For v1, we reuse the sync activity for backfill.
    # A proper Temporal workflow with chunked processing can be added later.
    sync_integration_connection.delay(connection_id)
