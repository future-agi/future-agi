import hashlib
import json
import time
from datetime import UTC, datetime, timedelta

import structlog
from django.db import DatabaseError, transaction
from django.db.models import F, Q
from django.db.models.expressions import RawSQL

from integrations.models.integration_connection import EXPORT_PLATFORMS
from integrations.services.diagnostic_projection import PAUSED_DURING_SYNC
from integrations.services.export_failures import (
    NOT_FOUND,
    REQUEST_REFUSED,
    UNSUPPORTED_SINCE,
    UNSUPPORTED_VERSION,
    describe_export_failure,
    exception_fields,
)
from tfc.temporal.drop_in.decorator import temporal_activity
from tracer.utils import langfuse_upsert as _langfuse_upsert_mod
from tracer.utils.langfuse_upsert import (
    LangfuseIdCollisionError,
    langfuse_pii_redaction_enabled,
    redact_langfuse_traces,
    upsert_langfuse_trace,
)
from tracer.utils.pii_scrubber import PIIScrubError


class _FallbackSpanIdCheckUnavailable(Exception):
    """ClickHouse could not be asked which span ids another project holds."""


SpanIdCheckUnavailable: type[Exception] = getattr(
    _langfuse_upsert_mod, "SpanIdCheckUnavailable", _FallbackSpanIdCheckUnavailable
)

logger = structlog.get_logger(__name__)

# Datadog's log intake accepts a log dated up to 18 hours in the past and
# drops older ones while answering 2xx
# (https://docs.datadoghq.com/api/latest/logs/#send-logs), so an export never
# sends one older than that and never counts it as exported.
DATADOG_LOG_MAX_AGE = timedelta(hours=18)
# The window a Datadog sync sends from, measured back from the sync's own
# time: the intake's 18 hours less a minute for the request to reach it.
DATADOG_LOG_WINDOW = DATADOG_LOG_MAX_AGE - timedelta(minutes=1)

# A SYNCING or BACKFILLING row that has not been saved for this long is offered
# to Temporal again by the poller. If its workflow is still queued or running
# the start is refused and nothing changes; if the dispatch was lost (the
# process stopped between the claim and the start, or the workflow timed out
# in the queue), the start runs the sync and the worker clears the row.
STALE_SYNC_CLAIM_SECONDS = 10 * 60

# A running sync saves its row only when it ends, so while it runs it moves the
# row's updated_at: after every page or export batch, and in the per-trace
# passes at most this often. The poller then never sees a live run as stale.
_SYNC_HEARTBEAT_SECONDS = 60

# A run with a new trace that failed PII redaction keeps the sync window so the
# next run fetches that trace again. At most this many runs in a row fetch a
# held window; the last of them moves it on. The poller dispatches a held
# connection on its next tick, so the retries span a few minutes. The count of
# held runs lives in sync_cursor under this key.
_REDACTION_MAX_RUNS = 3
_REDACTION_HELD_RUNS_KEY = "redaction_held_runs"

# A Datadog run records each log batch Datadog accepts under this key of
# sync_cursor["request_logs"]: the last row of the batch, how many logs the
# accepted batches held, and per-run segments of (created_at, id, window_start)
# recording each failed run's intake window. When a later batch or the series
# call fails, the next run sends the logs after the last acknowledged row only,
# counts each segment's rows that fell inside that segment's intake window in
# its series, and adds their count to the logs it reports. A success removes
# the key. The record commits with the run's handled failure; a worker lost in
# the middle of a run rolls it back, and the next run sends those logs again.
_DATADOG_LOGS_ACKNOWLEDGED = "datadog_logs_acknowledged"

# Short trailing window behind the saved Datadog request-log watermark that
# incremental forward scans also check for rows whose created_at was set before
# a slow commit completed. Seen row IDs inside this window are recorded under
# _DATADOG_RESCAN_SEEN_IDS in sync_cursor["request_logs"] on each successful
# run so previously exported or skipped rows are not processed again.
DATADOG_LATE_COMMIT_RESCAN_WINDOW = timedelta(minutes=2)
_DATADOG_RESCAN_SEEN_IDS = "datadog_rescan_seen_ids"

# Resumable import cursor stored in sync_cursor so large backfills and
# interrupted multi-page syncs continue from the next unread page with the
# same [sync_from, sync_to] window instead of restarting from page 1 or
# advancing last_synced_at past unread history.
IMPORT_RESUME_KEY = "import_resume"
IMPORT_RUN_TIME_BUDGET_SECONDS = 2400
# A run that stopped at its time budget tries its failed traces again until this
# time, and leaves the rest to the next run.
IMPORT_RETRY_TIME_BUDGET_SECONDS = 3000

# Traces that a run could not import, by id, with how many runs in a row failed
# on each. They live in sync_cursor under this key, so the sync time can move on
# while later runs try them again. A trace that failed in FAILED_TRACE_MAX_RUNS
# runs is skipped. At most MAX_FAILED_TRACES are kept, and an import with that
# many outstanding stops at its saved page until the next run.
IMPORT_FAILED_TRACES_KEY = "import_failed_traces"
FAILED_TRACE_MAX_RUNS = 5
MAX_FAILED_TRACES = 1000
# The length of Trace.external_id: a longer id can never be stored.
_MAX_TRACE_ID_LENGTH = 255


def _serialize_import_page(page):
    from integrations.services.langfuse_service import _ObservationsPage

    if isinstance(page, _ObservationsPage):
        return {
            "kind": "observations_v2",
            "number": page.number,
            "params": dict(page.params),
            "cursor": page.cursor,
            "listed": sorted(page.listed),
        }
    return {"kind": "int", "page": int(page)}


def _deserialize_import_page(data):
    from integrations.services.langfuse_service import _ObservationsPage

    if not isinstance(data, dict):
        return 1
    if data.get("kind") == "observations_v2":
        return _ObservationsPage(
            number=int(data.get("number", 1)),
            params=dict(data.get("params") or {}),
            cursor=data.get("cursor"),
            listed=set(data.get("listed") or ()),
        )
    try:
        page_num = int(data.get("page", 1))
    except (TypeError, ValueError):
        return 1
    return page_num if page_num >= 1 else 1


def _import_source(connection) -> str:
    """Names the listing a saved page belongs to: its host and its keys."""
    return hashlib.sha256(
        f"{connection.host_url}\n".encode() + bytes(connection.encrypted_credentials)
    ).hexdigest()


def _load_import_resume(connection):
    cursor = connection.sync_cursor if isinstance(connection.sync_cursor, dict) else {}
    state = cursor.get(IMPORT_RESUME_KEY)
    # A page saved for another host or other keys is not used: the import starts
    # at the first page of its window.
    if not isinstance(state, dict) or state.get("source") != _import_source(connection):
        return None
    raw_from = state.get("sync_from")
    raw_to = state.get("sync_to")
    if not isinstance(raw_from, str) or not isinstance(raw_to, str):
        return None
    try:
        sync_from = datetime.fromisoformat(raw_from)
        sync_to = datetime.fromisoformat(raw_to)
    except ValueError:
        return None
    next_page = _deserialize_import_page(state.get("next_page"))
    try:
        pages_completed = max(0, int(state.get("pages_completed", 0)))
    except (TypeError, ValueError):
        pages_completed = 0
    return sync_from, sync_to, next_page, pages_completed


def _save_import_resume(
    connection, *, sync_from, sync_to, next_page, pages_completed, failed_trace_ids
) -> None:
    cursor = connection.sync_cursor if isinstance(connection.sync_cursor, dict) else {}
    connection.sync_cursor = {
        **cursor,
        IMPORT_RESUME_KEY: {
            "source": _import_source(connection),
            "sync_from": sync_from.isoformat(),
            "sync_to": sync_to.isoformat(),
            "next_page": _serialize_import_page(next_page),
            "pages_completed": pages_completed,
            # Traces of the completed pages that are still to be tried again.
            "failed_trace_ids": list(failed_trace_ids),
        },
    }
    connection.backfill_progress = {
        "sync_from": sync_from.isoformat(),
        "sync_to": sync_to.isoformat(),
        "pages_completed": pages_completed,
        "next_page": str(next_page),
    }
    connection.save(update_fields=["sync_cursor", "backfill_progress", "updated_at"])


def _load_failed_traces(connection) -> tuple[dict[str, int], int]:
    """The traces earlier runs could not import, and how many no longer apply.

    Ids kept for another host are not asked of this one; the caller reports them
    as skipped. New keys for the same host keep the ids: rotating or
    re-encrypting them changes nothing about the traces.
    """
    cursor = connection.sync_cursor if isinstance(connection.sync_cursor, dict) else {}
    state = cursor.get(IMPORT_FAILED_TRACES_KEY)
    if not isinstance(state, dict) or not isinstance(state.get("traces"), dict):
        return {}, 0
    traces = {
        trace_id: runs
        for trace_id, runs in state["traces"].items()
        if type(runs) is int and runs > 0
    }
    if state.get("host_url") != connection.host_url:
        return {}, len(traces)
    return traces, 0


def _keep_failed_traces(connection, traces, *, left_behind=(), skipped=0) -> str:
    """Keep *traces* for the next run and return the notice about them.

    Writes ``connection.sync_cursor``, which the caller saves. A trace that is
    out of runs is skipped. When more than MAX_FAILED_TRACES remain, those that
    failed in the most runs are skipped too. The notice counts every skipped
    trace, with the *skipped* ones the caller already knows of, and every trace
    the next run tries: the kept ones and those *left_behind* a saved page.
    """
    eligible = [
        (trace_id, runs)
        for trace_id, runs in traces.items()
        if runs < FAILED_TRACE_MAX_RUNS
        and isinstance(trace_id, str)
        and len(trace_id) <= _MAX_TRACE_ID_LENGTH
    ]
    eligible.sort(key=lambda item: item[1])
    kept = dict(eligible[:MAX_FAILED_TRACES])
    skipped += len(traces) - len(kept)
    cursor = connection.sync_cursor if isinstance(connection.sync_cursor, dict) else {}
    cursor = {k: v for k, v in cursor.items() if k != IMPORT_FAILED_TRACES_KEY}
    if kept:
        cursor[IMPORT_FAILED_TRACES_KEY] = {
            "host_url": connection.host_url,
            "traces": kept,
        }
    connection.sync_cursor = cursor
    retried = len(kept.keys() | set(left_behind))
    if retried or skipped:
        logger.warning(
            "langfuse_sync_traces_not_imported",
            connection_id=str(connection.id),
            retried=retried,
            skipped=skipped,
        )
    return _failed_traces_message(retried, skipped)


def _failed_traces_message(retried: int, skipped: int) -> str:
    """The fixed sentences for traces a sync could not import, by count only.

    The public projection lets exactly these sentences through
    (diagnostic_projection.RETRIED_TRACES_NOTE and SKIPPED_TRACES_NOTE).
    """
    parts = []
    if retried == 1:
        parts.append("1 trace was not imported. The next sync tries it again.")
    elif retried:
        parts.append(
            f"{retried} traces were not imported. The next sync tries them again."
        )
    if skipped == 1:
        parts.append("1 trace could not be imported and is skipped.")
    elif skipped:
        parts.append(f"{skipped} traces could not be imported and are skipped.")
    return " ".join(parts)


def _trace_to_store(full_trace: dict, redact: bool, project_pk: object = None) -> dict:
    """The fetched trace as it is stored: its redacted copy when *redact* is on.

    Always delegates to ``redact_langfuse_traces(..., redact=redact)`` so
    reserved-token and ambiguous-id checks still run when redaction is off.
    Raises ``PIIScrubError``, which never carries a value, when the engines are
    unavailable or a value cannot be scrubbed; the caller then stores nothing of
    the trace.
    """
    return redact_langfuse_traces([full_trace], project_pk, redact=redact)[0]


def _unpack_upsert_result(upserted, *, is_backfill: bool = False):
    """Normalize 3-tuple (dev) and 6-tuple (release) upsert_langfuse_trace results."""
    if len(upserted) == 3:
        created, spans_count, scores_count = upserted
        new_spans = spans_count if (created or is_backfill) else 0
        new_scores = scores_count if (created or is_backfill) else 0
        return created, spans_count, scores_count, new_spans, new_scores, 0
    created, spans_count, scores_count, new_spans, new_scores, refused = upserted
    refused_count = getattr(refused, "count", refused or 0)
    return created, spans_count, scores_count, new_spans, new_scores, refused_count


def _hold_for_redaction(connection, redaction_failed: int) -> bool:
    """Whether this run keeps the sync window for traces that failed redaction.

    Records the run in ``connection.sync_cursor``, which the caller saves. At
    most ``_REDACTION_MAX_RUNS`` runs in a row fetch a held window: the last of
    them moves it on and clears the count, as does a run without such a trace.
    A failure that recurs on every attempt therefore cannot pin the window; the
    traces it hits are skipped.
    """
    cursor = connection.sync_cursor if isinstance(connection.sync_cursor, dict) else {}
    held = cursor.get(_REDACTION_HELD_RUNS_KEY)
    if not isinstance(held, int) or isinstance(held, bool):
        held = 0
    cursor = {k: v for k, v in cursor.items() if k != _REDACTION_HELD_RUNS_KEY}
    hold = bool(redaction_failed) and held + 1 < _REDACTION_MAX_RUNS
    if hold:
        cursor[_REDACTION_HELD_RUNS_KEY] = held + 1
    connection.sync_cursor = cursor
    return hold


def _redaction_failure_message(
    redaction_failed: int,
    backfill_redaction_failed: int,
    id_refusals: int = 0,
    *,
    skipped: bool,
) -> str:
    """The notice for traces not stored because redaction failed.

    *skipped* says the window moved past the new traces that failed, so no later
    sync fetches them again. A backfilled trace is always fetched again.
    """
    retried = backfill_redaction_failed + (0 if skipped else redaction_failed)
    parts = []
    if id_refusals:
        parts.append(
            "Observation ids are reserved, ambiguous, or would change without a key; "
            f"{id_refusals} trace(s) not stored."
        )
    if retried:
        parts.append(
            f"PII redaction failed for {retried} trace(s); they were not stored. "
            "The next sync tries them again."
        )
    if skipped and redaction_failed:
        parts.append(
            f"PII redaction failed for {redaction_failed} trace(s) on "
            f"{_REDACTION_MAX_RUNS} syncs in a row; they were not stored and "
            "are skipped."
        )
    return " ".join(parts)


def _log_redaction_failure(connection_id, trace_id, exc, *, stage):
    # The error type only, without a traceback: nothing of the trace is logged.
    logger.warning(
        "langfuse_sync_trace_redaction_failed",
        connection_id=connection_id,
        trace_id=trace_id,
        stage=stage,
        error_type=type(exc).__name__,
    )


def _heartbeat_sync_claim(connection_id) -> None:
    """Move ``updated_at`` of a row this run holds as SYNCING to now.

    One UPDATE of ``updated_at`` alone, limited to the row while it is still
    SYNCING and not deleted, so a pause, delete or other write made meanwhile
    is left as it is. A failed update is logged and the sync goes on.
    """
    from integrations.models import ConnectionStatus, IntegrationConnection

    try:
        IntegrationConnection.no_workspace_objects.filter(
            id=connection_id, status=ConnectionStatus.SYNCING, deleted=False
        ).update(updated_at=datetime.now(UTC))
    except DatabaseError:
        logger.warning(
            "Failed to refresh sync claim",
            connection_id=str(connection_id),
            exc_info=True,
        )


def _lock_connection(connection_id):
    """The connection's row, locked until the transaction ends.

    None once the connection is deleted. Call it inside ``transaction.atomic()``
    and ahead of any write to the row's sync log: every path locks the
    connection first, so two of them cannot deadlock.
    """
    from integrations.models import IntegrationConnection

    return (
        IntegrationConnection.no_workspace_objects.select_for_update()
        .filter(id=connection_id, deleted=False)
        .first()
    )


def _claim_import(connection_id, syncable):
    """Move the connection to SYNCING and return its row as it is now.

    Returns None, and starts nothing, when the row was deleted or left its
    syncable state since the caller read it, or when its project is gone. The
    lock ends with the claim, so a pause never waits for the import.
    """
    from integrations.models import ConnectionStatus

    with transaction.atomic():
        connection = _lock_connection(connection_id)
        if connection is None or connection.status not in syncable:
            logger.info(
                "Connection left its syncable state, sync not started",
                connection_id=connection_id,
            )
            return None
        if not connection.project_id:
            logger.warning(
                "Connection project deleted, pausing",
                connection_id=connection_id,
            )
            connection.status = ConnectionStatus.PAUSED
            connection.status_message = (
                "Target project was deleted. Please reconfigure."
            )
            connection.save(update_fields=["status", "status_message", "updated_at"])
            return None
        connection.status = ConnectionStatus.SYNCING
        connection.save(update_fields=["status", "updated_at"])
    return connection


class _SyncPaused(Exception):
    """The connection was paused while its import runs."""


def _stop_if_paused(connection_id) -> None:
    """Raise ``_SyncPaused`` once the connection is paused.

    Reads on primary, where the pause was written: a replica could lag it.
    """
    from integrations.models import ConnectionStatus, IntegrationConnection

    if (
        IntegrationConnection.no_workspace_objects.using("default")
        .filter(id=connection_id, status=ConnectionStatus.PAUSED)
        .exists()
    ):
        raise _SyncPaused


def _save_import_outcome(connection, update_fields) -> None:
    """Save how an import run ended, without undoing a pause or a delete.

    The row is locked while its status is read and the outcome is saved, so a
    pause lands either ahead of this save, which then keeps the row's status
    and message and saves the import's progress only, or after it. Nothing is
    saved on a deleted connection.
    """
    from integrations.models import ConnectionStatus

    with transaction.atomic():
        current = _lock_connection(connection.id)
        if current is None:
            return
        if current.status == ConnectionStatus.PAUSED:
            update_fields = [
                field
                for field in update_fields
                if field not in ("status", "status_message")
            ]
        connection.save(update_fields=update_fields)


class _SyncHeartbeat:
    """Keeps a running sync's row fresh for the poller's stale-claim check."""

    def __init__(self, connection_id):
        self._connection_id = connection_id
        self._last_beat = time.monotonic()

    def beat(self) -> None:
        _heartbeat_sync_claim(self._connection_id)
        self._last_beat = time.monotonic()

    def beat_if_due(self) -> None:
        if time.monotonic() - self._last_beat >= _SYNC_HEARTBEAT_SECONDS:
            self.beat()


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


# Budgets are checked between connections; one dispatch may run past them. The
# thread cannot be stopped once Temporal gives up on it, and a retry would run
# beside it, so these passes do not retry: the next tick reads what is still due.
POLL_BUDGET_SECONDS = 90
POLL_TIME_LIMIT_SECONDS = 180
ERROR_ALERT_BUDGET_SECONDS = 90
ERROR_ALERT_TIME_LIMIT_SECONDS = 180


@temporal_activity(time_limit=POLL_TIME_LIMIT_SECONDS, queue="tasks_s", max_retries=0)
def poll_active_integrations():
    """Dispatch a sync for every connection that is due: an active one once
    its sync interval has passed, one in Error once its retry delay has passed
    (integrations/services/sync_retry.py)."""
    from integrations.models import (
        ACTION_ONLY_PLATFORMS,
        ConnectionStatus,
        IntegrationConnection,
    )
    from integrations.services.sync_retry import retry_due

    now = datetime.now(UTC)
    started = time.monotonic()

    # Slack and Linear receive alerts and issues; they have nothing to sync.
    scheduled = IntegrationConnection.no_workspace_objects.filter(
        deleted=False
    ).exclude(platform__in=sorted(ACTION_ONLY_PLATFORMS))
    connections = (
        scheduled.filter(status=ConnectionStatus.ACTIVE)
        .filter(
            Q(last_synced_at__isnull=True)
            | Q(last_synced_at__lte=now - timedelta(seconds=60))
        )
        # Never-synced first, then least recently synced, so a pass cut short by
        # its budget does not starve the same connections every tick.
        .order_by(F("last_synced_at").asc(nulls_first=True), "id")
    )

    from temporalio.exceptions import WorkflowAlreadyStartedError

    def dispatch(conn, **kwargs):
        try:
            dispatch_connection_sync(str(conn.id), **kwargs)
            return 1
        except WorkflowAlreadyStartedError:
            return 0
        except Exception as e:  # noqa: BLE001 - scheduler dispatch boundary logs and continues remaining connections
            logger.warning(
                "Failed to dispatch sync for connection",
                connection_id=str(conn.id),
                **exception_fields(e),
            )
            return 0

    dispatched = 0
    for conn in connections:
        if time.monotonic() - started >= POLL_BUDGET_SECONDS:
            logger.warning(
                "poll_active_integrations_budget_reached", dispatched=dispatched
            )
            break
        # Check if enough time has passed since last sync
        if conn.last_synced_at:
            elapsed = (now - conn.last_synced_at).total_seconds()
            if elapsed < conn.sync_interval_seconds:
                continue
        dispatched += dispatch(conn)

    stale_cutoff = now - timedelta(seconds=STALE_SYNC_CLAIM_SECONDS)
    stale_claims = scheduled.filter(
        status__in=(ConnectionStatus.SYNCING, ConnectionStatus.BACKFILLING),
        updated_at__lte=stale_cutoff,
    )
    redispatched = 0
    for conn in stale_claims:
        redispatched += dispatch(conn)

    retried = 0
    for conn in scheduled.filter(status=ConnectionStatus.ERROR):
        if retry_due(conn, now):
            retried += dispatch(conn, retry=True)

    logger.info(
        "poll_active_integrations_complete",
        dispatched=dispatched,
        redispatched=redispatched,
        retried=retried,
    )


@temporal_activity(time_limit=3600, queue="tasks_l", max_retries=2, retry_delay=60)
def sync_integration_connection(connection_id: str, retry: bool = False):
    """Sync one connection. With `retry`, a connection in Error is synced
    too: the scheduler's retry and Sync now's Retry; a sync that succeeds makes
    it active again."""
    # Ensure service/transformer modules are loaded
    import integrations.services.langfuse_service  # noqa: F401
    import integrations.transformers.langfuse_transformer  # noqa: F401
    from integrations.models import (
        ACTION_ONLY_PLATFORMS,
        ConnectionStatus,
        IntegrationConnection,
        SyncLog,
        SyncStatus,
    )
    from integrations.services.base import get_integration_service
    from integrations.services.credentials import CredentialManager
    from integrations.transformers.base import get_transformer

    try:
        # Read on primary: Sync Now writes its SYNCING claim there just before
        # starting this workflow, and a lagging replica could still show the
        # ERROR row, which the check below would skip while the claim stays.
        connection = IntegrationConnection.no_workspace_objects.using("default").get(
            id=connection_id,
            deleted=False,
        )
    except IntegrationConnection.DoesNotExist:
        logger.warning("Connection not found or deleted", connection_id=connection_id)
        return

    syncable = {
        ConnectionStatus.ACTIVE,
        ConnectionStatus.SYNCING,
        ConnectionStatus.BACKFILLING,
    }
    if retry:
        syncable.add(ConnectionStatus.ERROR)
    if connection.status not in syncable:
        logger.info(
            "Connection not in syncable state",
            connection_id=connection_id,
            status=connection.status,
        )
        return

    # Slack and Linear are action-only destinations. They have no project to
    # import into and stay active for alert and issue delivery instead of
    # entering the sync path.
    if connection.platform in ACTION_ONLY_PLATFORMS:
        return

    # Route push-based export platforms to their own handler.
    if connection.platform in EXPORT_PLATFORMS:
        _sync_export_integration(connection, retry=retry)
        return

    connection = _claim_import(connection_id, syncable)
    if connection is None:
        return

    run_started = time.monotonic()
    now = datetime.now(UTC)
    resumed = _load_import_resume(connection)
    if resumed is not None:
        sync_from, sync_to, start_page, pages_completed = resumed
    else:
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
        start_page = 1
        pages_completed = 0

    has_more = True
    budget_reached = False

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
    # Traces of which nothing was written: every span id is held by another
    # project.  Counted as neither created nor updated.
    total_traces_skipped = 0
    total_spans = 0
    total_scores = 0
    # Spans and scores stored for the first time. The connection's totals add
    # only these and the traces created: a row re-read in the overlap window
    # was counted when it was first imported.
    total_spans_created = 0
    total_scores_created = 0
    # Rows the upsert did not store because their ids are already stored in
    # another project; the sync log records how many.
    total_refused = 0
    # Traces to try again after the last page this run reads: its own, and those
    # that an interrupted run left behind its saved page. An id leaves once it was
    # tried again.
    failed_trace_ids: dict[str, None] = {}
    if resumed is not None:
        failed_trace_ids.update(
            dict.fromkeys(
                connection.sync_cursor[IMPORT_RESUME_KEY].get("failed_trace_ids") or ()
            )
        )
    # Traces that failed again, with their number of failed runs. It starts with
    # those of earlier runs, whose window has moved on. sync_cursor keeps the
    # earlier state until this run completes: one that is paused or fails loses
    # none of them.
    pending_traces, skipped_traces = _load_failed_traces(connection)
    # Traces not stored because a value in them could not be redacted. Redaction
    # masks the values it knows to be unscannable; any other error raises, and a
    # later attempt may or may not hit it again. A run with such a trace keeps
    # the sync time and the backfill flag so the next run pulls the window again,
    # until _REDACTION_MAX_RUNS runs in a row have tried (see _hold_for_redaction).
    redaction_failed = 0
    # Their ids go with the saved page, so a run that goes on behind them tries
    # them again.
    unredacted_trace_ids: list = []
    # The same for traces the backfill pass fetched again. Such a trace stays
    # without spans, so the next backfill pass fetches it again whatever the
    # window: it neither holds the window nor decides the status.
    backfill_redaction_failed = 0
    # Traces refused because an observation id is reserved, ambiguous, or would
    # change without an ID_TOKEN_SECRET key.
    id_refusals = 0

    try:
        # Decrypt credentials
        credentials = CredentialManager.decrypt(bytes(connection.encrypted_credentials))
        ca_cert = connection.ca_certificate or None

        # Get service and transformer
        service = get_integration_service(connection.platform)
        transformer = get_transformer(connection.platform)

        # Read once per run. With redaction on, every trace is stored only as its
        # redacted copy; a settings lookup that fails turns redaction on.
        redact_pii = langfuse_pii_redaction_enabled(connection.project)
        if redact_pii:
            try:
                # With no traces this only checks that the engines are ready.
                redact_langfuse_traces([], connection.project_id)
            except PIIScrubError as e:
                # Nothing is fetched or stored. The connection stays active and
                # keeps its last sync time, so the next run pulls this window.
                logger.warning(
                    "langfuse_sync_pii_engines_unavailable",
                    connection_id=connection_id,
                    error_type=type(e).__name__,
                )
                connection.status = ConnectionStatus.ACTIVE
                connection.status_message = (
                    "PII redaction is on, but its engines are unavailable; "
                    "nothing was synced. The next sync retries this time range."
                )
                _save_import_outcome(
                    connection, ["status", "status_message", "updated_at"]
                )
                sync_log.status = SyncStatus.FAILED
                sync_log.error_message = str(e)[:1000]
                sync_log.completed_at = datetime.now(UTC)
                sync_log.save()
                return

        heartbeat = _SyncHeartbeat(connection_id)
        page = start_page
        has_more = True

        while has_more:
            # Check if project was deleted mid-sync (FK is SET_NULL on delete)
            still_linked = IntegrationConnection.no_workspace_objects.filter(
                id=connection_id, project__isnull=False, deleted=False
            ).exists()
            if not still_linked:
                with transaction.atomic():
                    # Decided on the locked row: the read above can be behind.
                    current = _lock_connection(connection_id)
                    stopped = current is None or not current.project_id
                    if stopped:
                        # Nothing is written on a deleted connection.
                        if current is not None:
                            current.status = ConnectionStatus.PAUSED
                            current.status_message = (
                                "Target project was deleted during sync. "
                                "Please reconfigure."
                            )
                            current.save(
                                update_fields=[
                                    "status",
                                    "status_message",
                                    "updated_at",
                                ]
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
                        sync_log.error_message = (
                            "Connection deleted during sync"
                            if current is None
                            else "Project deleted during sync"
                        )
                        _note_refused_rows(sync_log, total_refused)
                        sync_log.save()
                if stopped:
                    logger.warning(
                        "connection_deleted_during_sync"
                        if current is None
                        else "project_deleted_during_sync",
                        connection_id=connection_id,
                        traces_synced_before_abort=total_traces_fetched,
                    )
                    return

            # The page saved after the last one read is where a resumed
            # connection goes on.
            _stop_if_paused(connection_id)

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
            has_more = bool(result.get("has_more", False))
            next_page = result.get("next_page", page + 1)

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
                    full_trace = _trace_to_store(
                        full_trace, redact_pii, connection.project_id
                    )

                    # Transform and upsert
                    from tracer.models.observation_span import ObservationSpan

                    _had_spans_before = (
                        ObservationSpan.no_workspace_objects.using("default")
                        .filter(
                            project=connection.project,
                            trace__external_id=trace_summary["id"],
                        )
                        .exists()
                    )
                    upserted = upsert_langfuse_trace(
                        assembled_trace=full_trace,
                        transformer=transformer,
                        project_id=str(connection.project_id),
                        org=connection.organization,
                        workspace=connection.workspace,
                        org_id=connection.organization_id,
                        source_origin=connection.host_url,
                        source_project_id=full_trace.get("projectId"),
                    )
                    (
                        created,
                        spans_count,
                        scores_count,
                        new_spans,
                        new_scores,
                        refused_count,
                    ) = _unpack_upsert_result(
                        upserted, is_backfill=not _had_spans_before
                    )

                    total_traces_fetched += 1
                    if created is None:
                        total_traces_skipped += 1
                    elif created:
                        total_traces_created += 1
                    else:
                        total_traces_updated += 1
                    total_spans += spans_count
                    total_scores += scores_count
                    total_spans_created += new_spans
                    total_scores_created += new_scores
                    total_refused += refused_count
                    pending_traces.pop(trace_summary["id"], None)

                except LangfuseIdCollisionError:
                    id_refusals += 1
                    pending_traces.pop(trace_summary["id"], None)
                except PIIScrubError as e:
                    # Not stored and not queued for the rate-limit retry below.
                    redaction_failed += 1
                    pending_traces.pop(trace_summary["id"], None)
                    unredacted_trace_ids.append(trace_summary["id"])
                    _log_redaction_failure(
                        connection_id, trace_summary.get("id"), e, stage="sync"
                    )
                except SpanIdCheckUnavailable:
                    # Nothing of this trace was stored. Stop the sync: it is
                    # not a success and keeps its window (see the handler
                    # below), and each later trace would wait on the same read.
                    raise
                except Exception as e:  # noqa: BLE001 - per-trace sync boundary records failure and continues batch
                    failed_trace_ids[trace_summary["id"]] = None
                    logger.warning(
                        "Failed to sync individual trace",
                        connection_id=connection_id,
                        trace_id=trace_summary.get("id"),
                        **exception_fields(e),
                    )

                # Rate limit courtesy: 500ms between trace detail fetches
                time.sleep(0.5)
                heartbeat.beat_if_due()

            pages_completed += 1
            page = next_page
            heartbeat.beat()

            if has_more:
                _save_import_resume(
                    connection,
                    sync_from=sync_from,
                    sync_to=sync_to,
                    next_page=next_page,
                    pages_completed=pages_completed,
                    failed_trace_ids=[*failed_trace_ids, *unredacted_trace_ids],
                )
                elapsed = time.monotonic() - run_started
                outstanding = len(failed_trace_ids.keys() | pending_traces.keys())
                if (
                    elapsed >= IMPORT_RUN_TIME_BUDGET_SECONDS
                    or outstanding >= MAX_FAILED_TRACES
                ):
                    budget_reached = True
                    break
                # Rate limit courtesy: 1s between pages
                time.sleep(1)

        # Retry failed traces with longer backoff (rate limits should have reset)
        # and after them the traces that failed in earlier runs, least tried first.
        earlier_ids = [i for i in pending_traces if i not in failed_trace_ids]
        earlier_ids.sort(key=lambda trace_id: pending_traces[trace_id])
        retry_ids = [*failed_trace_ids, *earlier_ids]
        if retry_ids:
            logger.info(
                "retrying_failed_traces",
                connection_id=connection_id,
                count=len(retry_ids),
            )
            time.sleep(5)  # Wait for rate limit window to reset
            for trace_id in retry_ids:
                _stop_if_paused(connection_id)
                # What is not tried in time stays for the next run. A run that
                # moves its window on tries all the traces of that window.
                in_window = trace_id in failed_trace_ids
                must_try = in_window and not budget_reached
                elapsed = time.monotonic() - run_started
                if not must_try and elapsed >= IMPORT_RETRY_TIME_BUDGET_SECONDS:
                    break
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
                    full_trace = _trace_to_store(
                        full_trace, redact_pii, connection.project_id
                    )
                    upserted = upsert_langfuse_trace(
                        assembled_trace=full_trace,
                        transformer=transformer,
                        project_id=str(connection.project_id),
                        org=connection.organization,
                        workspace=connection.workspace,
                        org_id=connection.organization_id,
                        source_origin=connection.host_url,
                        source_project_id=full_trace.get("projectId"),
                    )
                    (
                        created,
                        spans_count,
                        scores_count,
                        new_spans,
                        new_scores,
                        refused_count,
                    ) = _unpack_upsert_result(upserted)
                    total_traces_fetched += 1
                    if created is None:
                        total_traces_skipped += 1
                    elif created:
                        total_traces_created += 1
                    else:
                        total_traces_updated += 1
                    total_spans += spans_count
                    total_scores += scores_count
                    total_spans_created += new_spans
                    total_scores_created += new_scores
                    total_refused += refused_count
                    pending_traces.pop(trace_id, None)
                except LangfuseIdCollisionError:
                    id_refusals += 1
                    pending_traces.pop(trace_id, None)
                except PIIScrubError as e:
                    if in_window:
                        redaction_failed += 1
                        unredacted_trace_ids.append(trace_id)
                        pending_traces.pop(trace_id, None)
                    else:
                        # Holding the window would not list this trace again.
                        pending_traces[trace_id] += 1
                    _log_redaction_failure(connection_id, trace_id, e, stage="retry")
                except SpanIdCheckUnavailable:
                    # Stops the sync, as above.
                    raise
                except Exception as e:
                    pending_traces[trace_id] = pending_traces.get(trace_id, 0) + 1
                    logger.warning(
                        "retry_also_failed",
                        trace_id=trace_id,
                        **exception_fields(e),
                    )
                failed_trace_ids.pop(trace_id, None)
                time.sleep(1)  # 1s between retries
                heartbeat.beat_if_due()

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
        # A run that stopped at its time budget leaves them to the run that
        # reads the last page.
        incomplete_traces = (
            []
            if budget_reached
            else list(
                Trace.no_workspace_objects.using("default")
                .filter(project_id=_project_id, external_id__isnull=False)
                .exclude(external_id="")
                .exclude(id__in=traces_with_spans)
            )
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
                _stop_if_paused(connection_id)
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
                        full_trace = _trace_to_store(
                            full_trace, redact_pii, connection.project_id
                        )
                        upserted = upsert_langfuse_trace(
                            assembled_trace=full_trace,
                            transformer=transformer,
                            project_id=str(connection.project_id),
                            org=connection.organization,
                            workspace=connection.workspace,
                            org_id=connection.organization_id,
                            source_origin=connection.host_url,
                            source_project_id=full_trace.get("projectId"),
                        )
                        (
                            _,
                            spans_count,
                            scores_count,
                            new_spans,
                            new_scores,
                            refused_count,
                        ) = _unpack_upsert_result(upserted, is_backfill=True)
                        total_spans += spans_count
                        total_scores += scores_count
                        total_spans_created += new_spans
                        total_scores_created += new_scores
                        total_refused += refused_count
                    else:
                        logger.info(
                            "backfill_still_empty",
                            trace_id=inc_trace.external_id,
                        )
                    time.sleep(1)
                except LangfuseIdCollisionError:
                    id_refusals += 1
                except PIIScrubError as e:
                    backfill_redaction_failed += 1
                    _log_redaction_failure(
                        connection_id, inc_trace.external_id, e, stage="backfill"
                    )
                except SpanIdCheckUnavailable:
                    # Stops the sync, as above.
                    raise
                except Exception as e:
                    logger.warning(
                        "Failed to backfill incomplete trace",
                        trace_id=inc_trace.external_id,
                        **exception_fields(e),
                    )
                heartbeat.beat_if_due()

        if budget_reached:
            connection.sync_cursor[IMPORT_RESUME_KEY]["failed_trace_ids"] = [
                *failed_trace_ids,
                *unredacted_trace_ids,
            ]
            failed_traces_message = _keep_failed_traces(
                connection,
                pending_traces,
                left_behind=failed_trace_ids,
                skipped=skipped_traces,
            )
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = (
                f"Backfill in progress: {pages_completed} page(s) completed, "
                "continuing on next sync."
            )
            if failed_traces_message:
                connection.status_message += f" {failed_traces_message}"
            _save_import_outcome(
                connection,
                [
                    "status",
                    "status_message",
                    "sync_cursor",
                    "backfill_progress",
                    "updated_at",
                ],
            )
            IntegrationConnection.no_workspace_objects.filter(id=connection_id).update(
                total_traces_synced=F("total_traces_synced") + total_traces_created,
                total_spans_synced=F("total_spans_synced") + total_spans_created,
                total_scores_synced=F("total_scores_synced") + total_scores_created,
            )
            sync_log.status = SyncStatus.PARTIAL
            sync_log.completed_at = datetime.now(UTC)
            sync_log.traces_fetched = total_traces_fetched
            sync_log.traces_created = total_traces_created
            sync_log.traces_updated = total_traces_updated
            sync_log.spans_synced = total_spans
            sync_log.scores_synced = total_scores
            _note_refused_rows(sync_log, total_refused)
            sync_log.error_message = connection.status_message
            sync_log.save()
            logger.info(
                "sync_chunk_complete",
                connection_id=connection_id,
                pages_completed=pages_completed,
                traces=total_traces_fetched,
                spans=total_spans,
                scores=total_scores,
            )
            return

        # A new trace that failed redaction keeps the sync time and the backfill
        # flag, so the next run pulls this window again; upserts are idempotent.
        # The _REDACTION_MAX_RUNS-th such run in a row moves the window on and
        # those traces are skipped. A backfilled one stays without spans, so the
        # next backfill pass fetches it again whatever the window.
        hold_window = _hold_for_redaction(connection, redaction_failed)
        redaction_message = _redaction_failure_message(
            redaction_failed,
            backfill_redaction_failed,
            id_refusals,
            skipped=not hold_window,
        )
        # The window moves on past a trace that could not be fetched or stored:
        # its id is kept, and the next runs try it again.
        failed_traces_message = _keep_failed_traces(
            connection, pending_traces, skipped=skipped_traces
        )
        messages = [m for m in (redaction_message, failed_traces_message) if m]

        # Success: update connection state
        update_fields = ["status", "status_message", "sync_cursor", "updated_at"]
        connection.status = ConnectionStatus.ACTIVE
        connection.status_message = " ".join(messages)
        if not hold_window:
            connection.last_synced_at = sync_to
            update_fields.append("last_synced_at")
            # Mark backfill complete if this was a backfill run
            if not connection.backfill_completed:
                connection.backfill_completed = True
                update_fields.append("backfill_completed")
        # A sync that completes the full window clears any saved resume cursor,
        # unsupported-version stop, and pending error-alert retries.
        cursor = connection.sync_cursor or {}
        clear_keys = (
            IMPORT_RESUME_KEY,
            UNSUPPORTED_SINCE,
            PENDING_ERROR_ALERT_RECIPIENTS_KEY,
        )
        if any(key in cursor for key in clear_keys):
            connection.sync_cursor = {
                key: value for key, value in cursor.items() if key not in clear_keys
            }
        if connection.backfill_progress:
            connection.backfill_progress = {}
            update_fields.append("backfill_progress")
        _save_import_outcome(connection, update_fields)

        # Atomically update counters. They count each row once, when it was
        # first stored: a trace re-read in the overlap adds nothing.
        IntegrationConnection.no_workspace_objects.filter(id=connection_id).update(
            total_traces_synced=F("total_traces_synced") + total_traces_created,
            total_spans_synced=F("total_spans_synced") + total_spans_created,
            total_scores_synced=F("total_scores_synced") + total_scores_created,
        )

        # Finalize sync log
        sync_log.status = (
            SyncStatus.SUCCESS if total_traces_fetched > 0 else SyncStatus.NO_NEW_DATA
        )
        if redaction_failed or id_refusals:
            sync_log.status = (
                SyncStatus.PARTIAL if total_traces_fetched > 0 else SyncStatus.FAILED
            )
        elif failed_traces_message:
            sync_log.status = SyncStatus.PARTIAL
        sync_log.completed_at = datetime.now(UTC)
        sync_log.traces_fetched = total_traces_fetched
        sync_log.traces_created = total_traces_created
        sync_log.traces_updated = total_traces_updated
        sync_log.spans_synced = total_spans
        sync_log.scores_synced = total_scores
        _note_refused_rows(sync_log, total_refused)
        if total_refused:
            # Sync History shows the log's message: say there how many rows
            # this sync did not store.
            messages.append(_refused_rows_sentence(total_refused))
        if messages:
            sync_log.error_message = " ".join(messages)
        sync_log.save()

        logger.info(
            "sync_complete",
            connection_id=connection_id,
            traces=total_traces_fetched,
            traces_skipped=total_traces_skipped,
            spans=total_spans,
            scores=total_scores,
            refused_rows=total_refused,
            id_refusals=id_refusals,
            redaction_failed=redaction_failed,
            backfill_redaction_failed=backfill_redaction_failed,
        )

    except _SyncPaused:
        # The row keeps its status, its sync time and the page saved last: once
        # resumed, the next sync goes on from there. A trace read again is
        # updated in place. The totals and the log are saved together, whether
        # the connection is still paused or was resumed since; a deleted one
        # gets the log only.
        with transaction.atomic():
            if _lock_connection(connection_id) is not None:
                IntegrationConnection.no_workspace_objects.filter(
                    id=connection_id
                ).update(
                    total_traces_synced=F("total_traces_synced") + total_traces_created,
                    total_spans_synced=F("total_spans_synced") + total_spans_created,
                    total_scores_synced=F("total_scores_synced") + total_scores_created,
                )
            sync_log.status = SyncStatus.PARTIAL
            sync_log.completed_at = datetime.now(UTC)
            sync_log.traces_fetched = total_traces_fetched
            sync_log.traces_created = total_traces_created
            sync_log.traces_updated = total_traces_updated
            sync_log.spans_synced = total_spans
            sync_log.scores_synced = total_scores
            sync_log.error_message = PAUSED_DURING_SYNC
            _note_refused_rows(sync_log, total_refused)
            sync_log.save()
        logger.info(
            "sync_stopped_by_pause",
            connection_id=connection_id,
            pages_completed=pages_completed,
            traces=total_traces_fetched,
        )

    except Exception as e:
        failure = describe_export_failure(connection, e)
        logger.warning(
            "sync_failed",
            connection_id=connection_id,
            traces_ingested_before_failure=total_traces_fetched,
            **exception_fields(e),
        )
        connection.status = (
            ConnectionStatus.ACTIVE if failure.rate_limited else ConnectionStatus.ERROR
        )
        connection.status_message = "" if failure.rate_limited else failure.message
        sync_log.status = (
            SyncStatus.RATE_LIMITED if failure.rate_limited else SyncStatus.FAILED
        )

        # With no trace stored the window stays where it was, and so does the
        # count of runs held for redaction.
        redaction_skipped = False
        # Credit traces that were already ingested before the failure.
        # Data was upserted per-trace, so the DB has them even if sync didn't complete.
        if total_traces_fetched > 0:
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = (
                f"Partial sync: {total_traces_fetched} traces ingested before error. "
                f"{failure.message}"
            )
            # Keep last_synced_at unchanged when unread pages remain in this
            # window, when a span-id check failed or redaction holds the
            # window, or when a trace is still to be imported, so the next sync
            # resumes from the saved page cursor without skipping older history.
            unimported = bool(failed_trace_ids or pending_traces)
            if (
                not has_more
                and not unimported
                and not isinstance(e, SpanIdCheckUnavailable)
            ):
                if not _hold_for_redaction(connection, redaction_failed):
                    connection.last_synced_at = datetime.now(UTC)
                    redaction_skipped = True
            sync_log.status = SyncStatus.PARTIAL
            IntegrationConnection.no_workspace_objects.filter(id=connection_id).update(
                total_traces_synced=F("total_traces_synced") + total_traces_created,
                total_spans_synced=F("total_spans_synced") + total_spans_created,
                total_scores_synced=F("total_scores_synced") + total_scores_created,
            )

        redaction_message = _redaction_failure_message(
            redaction_failed,
            backfill_redaction_failed,
            id_refusals,
            skipped=redaction_skipped,
        )
        if redaction_message:
            connection.status_message = " ".join(
                filter(None, [redaction_message, connection.status_message])
            )

        update_fields = [
            "status",
            "status_message",
            "last_synced_at",
            "sync_cursor",
            "updated_at",
        ]
        # A saved page that the source refuses is dropped, so the next sync lists
        # the window from its first page. One that only could not be read stays.
        if (
            resumed is not None
            and pages_completed == resumed[3]
            and failure.kind in (UNSUPPORTED_VERSION, NOT_FOUND, REQUEST_REFUSED)
        ):
            connection.sync_cursor = {
                key: value
                for key, value in connection.sync_cursor.items()
                if key != IMPORT_RESUME_KEY
            }
            connection.backfill_progress = {}
            update_fields.append("backfill_progress")
        # The connection's page and row say since when its Langfuse stopped
        # serving the list API: keep the first such failure until a sync
        # succeeds.
        stopped_since = (connection.sync_cursor or {}).get(UNSUPPORTED_SINCE)
        if failure.kind == UNSUPPORTED_VERSION and not stopped_since:
            connection.sync_cursor = {
                **(connection.sync_cursor or {}),
                UNSUPPORTED_SINCE: sync_log.started_at.isoformat(),
            }
        _save_import_outcome(connection, update_fields)

        sync_log.error_message = " ".join(
            filter(None, [redaction_message, failure.message])
        )[:1000]
        sync_log.error_details = failure.details(e)
        _note_refused_rows(sync_log, total_refused)
        sync_log.completed_at = datetime.now(UTC)
        sync_log.traces_fetched = total_traces_fetched
        sync_log.traces_created = total_traces_created
        sync_log.traces_updated = total_traces_updated
        sync_log.spans_synced = total_spans
        sync_log.scores_synced = total_scores
        sync_log.save()


def _note_refused_rows(sync_log, refused_rows):
    """Record on the sync log how many rows the sync did not store because
    their ids are already stored in another project."""
    if refused_rows:
        sync_log.error_details = {
            **(sync_log.error_details or {}),
            "refused_rows": refused_rows,
        }


def _refused_rows_sentence(refused_rows):
    """The fixed sentence a sync log shows for rows it did not store. It
    names no id, project or organization; the public projection lets exactly
    this sentence through (diagnostic_projection.REFUSED_NOTE)."""
    if refused_rows == 1:
        return "1 row was not imported: its id is already used in another project."
    return (
        f"{refused_rows} rows were not imported: their ids are already used in "
        "another project."
    )


def _sync_export_integration(connection, *, retry=False):
    """Own a fresh connection row through delivery and cursor acknowledgement."""
    from integrations.models import ConnectionStatus, IntegrationConnection

    # Dispatch is deliberately cheap; ownership is taken here, before reading
    # the cursor. A competing dispatch yields without sending or logging a
    # second success. The transaction releases ownership even on worker loss.
    with transaction.atomic():
        connection = (
            IntegrationConnection.no_workspace_objects.select_for_update(
                skip_locked=True
            )
            .filter(pk=connection.pk, deleted=False)
            .first()
        )
        if connection is None or connection.platform not in EXPORT_PLATFORMS:
            return
        syncable = {
            ConnectionStatus.ACTIVE,
            ConnectionStatus.SYNCING,
            ConnectionStatus.BACKFILLING,
        }
        if retry:
            syncable.add(ConnectionStatus.ERROR)
        if connection.status not in syncable:
            return
        _sync_locked_export_integration(connection)


def _sync_locked_export_integration(connection):
    """Export with the connection row locked until its acknowledgement commits."""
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

    connection.status = ConnectionStatus.SYNCING
    connection.save(update_fields=["status", "updated_at"])

    now = datetime.now(UTC)

    # last_synced_at schedules attempts; delivery follows the ingestion cursor.
    # Bootstrap legacy connections from their last success, then never move an
    # empty window's lower bound forward: a running request may arrive later.
    cursor = connection.sync_cursor.get("request_logs", {})
    if cursor:
        sync_from = datetime.fromisoformat(cursor.get("created_at") or cursor["from"])
    elif connection.last_synced_at:
        sync_from = connection.last_synced_at
    else:
        recent = (
            DATADOG_LOG_WINDOW
            if connection.platform == "datadog"
            else timedelta(hours=24)
        )
        sync_from = connection.backfill_from or (now - recent)
    sync_to = now
    if not cursor:
        connection.sync_cursor = {
            **connection.sync_cursor,
            "request_logs": {"from": sync_from.isoformat()},
        }
        connection.save(update_fields=["sync_cursor", "updated_at"])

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
            "datadog": _export_datadog,
            "posthog": _export_posthog,
            "mixpanel": _export_mixpanel,
            "cloud_storage": _export_cloud_storage,
            "message_queue": _export_message_queue,
        }

        exporter = _platform_exporters.get(connection.platform)
        if exporter:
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
        # Request logs in the window the destination does not accept (Datadog's
        # older than 18 hours): not sent, not counted, and said in the sync log.
        logs_skipped = exported.get("logs_skipped", 0)
        skipped_note = exported.get("skipped_note", "")

        # Acknowledge only the rows covered by this successful export, not
        # the wall clock. Failed exports retain their cursor for retry. The
        # connection lock spans the fresh cursor read through this save, so
        # an older concurrent exporter cannot overwrite a newer position.
        update_fields = [
            "status",
            "last_synced_at",
            "status_message",
            "total_traces_synced",
            "updated_at",
        ]
        connection.status = ConnectionStatus.ACTIVE
        connection.last_synced_at = sync_to
        connection.status_message = ""
        connection.total_traces_synced = F("total_traces_synced") + logs_sent
        watermark = exported.get("watermark")
        request_logs = connection.sync_cursor["request_logs"]
        if watermark or _DATADOG_LOGS_ACKNOWLEDGED in request_logs:
            # The run's success covers any log batches an earlier failed run
            # had delivered, so their record ends here.
            request_logs = {
                key: value
                for key, value in request_logs.items()
                if key != _DATADOG_LOGS_ACKNOWLEDGED
            }
            connection.sync_cursor = {
                **connection.sync_cursor,
                "request_logs": {**request_logs, **(watermark or {})},
            }
            update_fields.append("sync_cursor")
        if not connection.backfill_completed:
            connection.backfill_completed = True
            update_fields.append("backfill_completed")
        connection.save(update_fields=update_fields)
        connection.refresh_from_db(fields=["total_traces_synced"])

        # Use traces_fetched to store total items exported.
        if logs_skipped:
            sync_log.status = SyncStatus.PARTIAL
            sync_log.error_message = skipped_note
        else:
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
        from integrations.services.export_failures import (
            describe_export_failure,
            raised_at,
        )

        failure = describe_export_failure(connection, e)
        details = failure.details(e)
        # The exception's text and traceback name the address the export
        # called, which can carry credentials (userinfo or a token in its
        # query), so the log line holds what error_details holds and where
        # the exception was raised, never the exception itself.
        logger.warning(
            "export_failed",
            connection_id=connection_id,
            platform=connection.platform,
            kind=details["kind"],
            error_type=details["type"],
            http_status=details["http_status"],
            vendor_code=details["vendor_code"],
            raised_at=raised_at(e),
        )

        if failure.rate_limited:
            # The connection stays active; the next sync sends this window.
            connection.status = ConnectionStatus.ACTIVE
            connection.status_message = ""
            sync_log.status = SyncStatus.RATE_LIMITED
        else:
            connection.status = ConnectionStatus.ERROR
            connection.status_message = failure.message
            sync_log.status = SyncStatus.FAILED

        connection.save(update_fields=["status", "status_message", "updated_at"])
        # The page and Sync History show the sentence. error_details keeps the
        # failure's kind, type and HTTP status or vendor code, never the
        # exception's text, which names the address called.
        sync_log.error_message = failure.message
        sync_log.error_details = details
        sync_log.completed_at = datetime.now(UTC)
        sync_log.save()


def _export_datadog(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to Datadog as logs + metrics.

    Only request logs inside Datadog's intake window (the last 18 hours) are
    sent, counted and summed into the series; older ones in the sync window
    are reported as not sent."""
    from django.db.models import Avg, Count, Sum

    BATCH_SIZE = 500

    # Select new ingestions first; event time only determines whether Datadog
    # will retain the log. A late-completed request can still be within its
    # intake window even though it started before the last export.
    prior_cursor = dict(connection.sync_cursor.get("request_logs", {}))
    candidates, watermark, seed_seen_entries = _get_datadog_export_queryset(
        connection, sync_from, sync_to
    )
    window_start = sync_to - DATADOG_LOG_WINDOW
    accepted_age = _within_datadog_window(window_start)
    # Log batches an earlier failed run delivered are not sent again, but their
    # rows stay in this run's series, whatever their age now: the series of
    # that run never reached Datadog. Rows that were already outside the failed
    # run's 18-hour intake window were never sent and stay skipped.
    acknowledged = prior_cursor.get(_DATADOG_LOGS_ACKNOWLEDGED)
    if acknowledged:
        logs_delivered = _delivered_datadog_logs_q(acknowledged, window_start)
        unsent_eligible = accepted_age & _after_request_log_watermark(acknowledged)
        counted = candidates.filter(unsent_eligible | logs_delivered)
        qs = candidates.filter(unsent_eligible)
        skipped_qs = candidates.exclude(unsent_eligible | logs_delivered)
        delivered_qs = candidates.filter(logs_delivered)
        carried_logs = int(acknowledged.get("count", 0))
    else:
        counted = qs = candidates.filter(accepted_age)
        skipped_qs = candidates.exclude(accepted_age)
        delivered_qs = None
        carried_logs = 0
    skipped = skipped_qs.count()

    processed_seen = list(seed_seen_entries)
    total_logs_sent = 0
    offset = 0

    while True:
        batch = list(qs[offset : offset + BATCH_SIZE])
        if not batch:
            break

        dd_logs = []
        for log in batch:
            processed_seen.append((log.id, log.created_at))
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
        if result.get("sent", 0) != len(dd_logs):
            raise RuntimeError(
                "Destination did not acknowledge the complete log batch."
            )
        total_logs_sent += len(dd_logs)
        offset += BATCH_SIZE
        # Also moves updated_at, which keeps the poller's stale-claim check off.
        _acknowledge_datadog_logs(
            connection,
            batch[-1],
            carried_logs + total_logs_sent,
            window_start=window_start,
        )

        logger.debug(
            "datadog_batch_sent",
            batch_size=len(dd_logs),
            total_sent=total_logs_sent,
        )

    # The series covers exactly the eligible ingestions sent above, including
    # late completions and the created_at fallback for a missing event date,
    # plus the rows whose logs an earlier failed run delivered.
    metrics_sent = 0
    agg = counted.aggregate(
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
        result = service.export_metrics(credentials, series)
        metrics_sent = result.get("sent", 0)

    if watermark is not None:
        rescan_cutoff = (
            datetime.fromisoformat(watermark["created_at"])
            - DATADOG_LATE_COMMIT_RESCAN_WINDOW
        )
        if skipped:
            processed_seen.extend(
                skipped_qs.filter(created_at__gte=rescan_cutoff).values_list(
                    "id", "created_at"
                )
            )
        if delivered_qs is not None:
            processed_seen.extend(
                delivered_qs.filter(created_at__gte=rescan_cutoff).values_list(
                    "id", "created_at"
                )
            )
        watermark = {
            **watermark,
            _DATADOG_RESCAN_SEEN_IDS: _updated_datadog_rescan_seen(
                prior_cursor, processed_seen, watermark
            ),
        }

    exported = {
        "logs_sent": carried_logs + total_logs_sent,
        "metrics_sent": metrics_sent,
        # Expired rows are explicitly reported below, not silently retried
        # forever. The watermark is not acknowledged if a destination call
        # failed; only the accepted log batches are, through
        # _acknowledge_datadog_logs.
        "watermark": watermark,
    }
    if skipped:
        exported["logs_skipped"] = skipped
        many = skipped != 1
        exported["skipped_note"] = (
            f"{skipped} request log{'s' if many else ''} from before Datadog's "
            f"18-hour window {'were' if many else 'was'} not sent: Datadog "
            "accepts logs from the last 18 hours."
        )
    return exported


def _within_datadog_window(window_start):
    return Q(started_at__gte=window_start) | Q(
        started_at__isnull=True, created_at__gte=window_start
    )


def _delivered_datadog_logs_q(acknowledged, default_window_start):
    """Build the Q filter for rows already delivered by earlier failed runs.

    Each segment covers rows strictly after the preceding segment's watermark
    (or from the start of the candidate set for the first segment), at or before
    its own watermark, and inside the intake window of the run that sent it.
    Falls back to a single segment if an older single-record shape is read.
    """
    segments = acknowledged.get("segments")
    if not segments:
        segments = [
            {
                "created_at": acknowledged["created_at"],
                "id": acknowledged["id"],
                "window_start": acknowledged.get("window_start"),
            }
        ]
    delivered = None
    prev_segment = None
    for segment in segments:
        seg_window_raw = segment.get("window_start")
        seg_window_start = (
            datetime.fromisoformat(seg_window_raw)
            if seg_window_raw
            else default_window_start
        )
        in_range = ~_after_request_log_watermark(segment)
        if prev_segment is not None:
            in_range &= _after_request_log_watermark(prev_segment)
        seg_q = in_range & _within_datadog_window(seg_window_start)
        delivered = seg_q if delivered is None else (delivered | seg_q)
        prev_segment = segment
    return delivered


def _acknowledge_datadog_logs(connection, last_log, count, *, window_start):
    """Record that Datadog accepted the logs through *last_log* in this run.

    Each failed run that delivers logs gets its own segment with the run's
    ``window_start`` so rows accepted in an earlier run stay counted on retry
    even if they later age past 18 hours, while rows that aged out between two
    failed runs and were never sent remain skipped.
    """
    request_logs = connection.sync_cursor.get("request_logs", {})
    existing = request_logs.get(_DATADOG_LOGS_ACKNOWLEDGED) or {}
    window_start_iso = window_start.isoformat()
    watermark = _request_log_watermark(last_log)

    segments = list(existing.get("segments") or [])
    if not segments and existing.get("created_at") and existing.get("id"):
        segments = [
            {
                "created_at": existing["created_at"],
                "id": existing["id"],
                "window_start": existing.get("window_start") or window_start_iso,
            }
        ]
    new_segment = {**watermark, "window_start": window_start_iso}
    if segments and segments[-1].get("window_start") == window_start_iso:
        segments[-1] = new_segment
    else:
        segments.append(new_segment)

    connection.sync_cursor = {
        **connection.sync_cursor,
        "request_logs": {
            **request_logs,
            _DATADOG_LOGS_ACKNOWLEDGED: {
                **watermark,
                "count": count,
                "segments": segments,
            },
        },
    }
    connection.save(update_fields=["sync_cursor", "updated_at"])


def _request_log_watermark(log):
    if log is None:
        return None
    return {"created_at": log.created_at.isoformat(), "id": str(log.id)}


def _after_request_log_watermark(watermark):
    return Q(created_at__gt=watermark["created_at"]) | Q(
        created_at=watermark["created_at"], id__gt=watermark["id"]
    )


def _bound_export_queryset(qs):
    # READ COMMITTED can expose another ingestion between this query and the
    # batch/metric queries. Never deliver past the position we will save.
    watermark = _request_log_watermark(qs.last())
    if watermark is None:
        return qs.none(), None
    return qs.filter(~_after_request_log_watermark(watermark)), watermark


def _get_export_queryset(connection, sync_from, sync_to):
    """Bound new ingestions before applying the first export's event-time limit."""
    from agentcc.models import AgentccRequestLog

    cursor = connection.sync_cursor.get("request_logs", {})
    qs = AgentccRequestLog.no_workspace_objects.filter(
        organization=connection.organization,
        deleted=False,
        created_at__lt=sync_to,
    ).order_by("created_at", "id")
    if cursor.get("created_at"):
        qs = qs.filter(_after_request_log_watermark(cursor))
    else:
        qs = qs.filter(created_at__gte=cursor.get("from", sync_from))
    qs, watermark = _bound_export_queryset(
        _scope_to_connection_workspace(qs, connection)
    )
    if not cursor.get("created_at") and not connection.last_synced_at:
        # Pre-existing rows outside the chosen start are intentionally excluded,
        # not deferred to the next sync. Include them in this acknowledgement
        # even when no rows are eligible to send; never capture a second bound.
        qs = qs.filter(Q(started_at__gte=sync_from) | Q(started_at__isnull=True))
    return qs, watermark


def _updated_datadog_rescan_seen(cursor, seen_entries, watermark):
    """Build the pruned seen-ID map covering the trailing rescan window."""
    cutoff = (
        datetime.fromisoformat(watermark["created_at"])
        - DATADOG_LATE_COMMIT_RESCAN_WINDOW
    )
    seen = {}
    for row_id, ts_iso in (cursor.get(_DATADOG_RESCAN_SEEN_IDS) or {}).items():
        if datetime.fromisoformat(ts_iso) >= cutoff:
            seen[row_id] = ts_iso
    for row_id, created_at in seen_entries:
        if created_at >= cutoff:
            seen[str(row_id)] = created_at.isoformat()
    return seen


def _get_datadog_export_queryset(connection, sync_from, sync_to):
    """Select bounded forward ingestions plus late-committing trailing rows.

    On incremental runs (when a watermark and seen-ID map exist), also inspect
    a short trailing window behind the saved watermark for rows that committed
    after the previous snapshot. The forward upper bound and the trailing ID
    set are frozen here; the caller records every row actually read or skipped
    during the run so rows committed mid-run are never exported twice.
    """
    from agentcc.models import AgentccRequestLog

    cursor = connection.sync_cursor.get("request_logs", {})
    base_qs = _scope_to_connection_workspace(
        AgentccRequestLog.no_workspace_objects.filter(
            organization=connection.organization,
            deleted=False,
            created_at__lt=sync_to,
        ).order_by("created_at", "id"),
        connection,
    )
    if not cursor.get("created_at"):
        candidates, watermark = _get_export_queryset(connection, sync_from, sync_to)
        if watermark is None:
            return candidates, None, []
        cutoff = (
            datetime.fromisoformat(watermark["created_at"])
            - DATADOG_LATE_COMMIT_RESCAN_WINDOW
        )
        seed_seen = list(
            base_qs.filter(
                ~_after_request_log_watermark(watermark),
                created_at__gte=cutoff,
            ).values_list("id", "created_at")
        )
        return candidates, watermark, seed_seen

    forward_qs, forward_watermark = _bound_export_queryset(
        base_qs.filter(_after_request_log_watermark(cursor))
    )

    has_seen_key = _DATADOG_RESCAN_SEEN_IDS in cursor
    trailing_ids = []
    if has_seen_key:
        cursor_created_at = datetime.fromisoformat(cursor["created_at"])
        rescan_start = cursor_created_at - DATADOG_LATE_COMMIT_RESCAN_WINDOW
        seen_ids = list((cursor.get(_DATADOG_RESCAN_SEEN_IDS) or {}).keys())
        trailing_q = Q(created_at__gte=rescan_start) & ~_after_request_log_watermark(
            cursor
        )
        if seen_ids:
            trailing_q &= ~Q(id__in=seen_ids)
        trailing_ids = list(base_qs.filter(trailing_q).values_list("id", flat=True))

    if trailing_ids and forward_watermark is not None:
        candidates = base_qs.filter(
            Q(id__in=trailing_ids)
            | (
                _after_request_log_watermark(cursor)
                & ~_after_request_log_watermark(forward_watermark)
            )
        )
        effective_watermark = forward_watermark
    elif trailing_ids:
        candidates = base_qs.filter(id__in=trailing_ids)
        effective_watermark = {
            "created_at": cursor["created_at"],
            "id": cursor["id"],
        }
    else:
        candidates = forward_qs
        effective_watermark = forward_watermark

    if effective_watermark is None:
        return candidates, None, []

    seed_seen = []
    if not has_seen_key:
        # Upgrade path: a cursor saved before trailing rescan existed has no
        # seen-ID map yet. Seed it with all rows at or before the prior cursor
        # inside the trailing window so already-exported rows are not resent.
        cutoff = (
            datetime.fromisoformat(effective_watermark["created_at"])
            - DATADOG_LATE_COMMIT_RESCAN_WINDOW
        )
        seed_seen = list(
            base_qs.filter(
                ~_after_request_log_watermark(cursor),
                created_at__gte=cutoff,
            ).values_list("id", "created_at")
        )

    return candidates, effective_watermark, seed_seen


def _scope_to_connection_workspace(qs, connection):
    """The request logs Request Logs shows in the connection's workspace.

    The querysets start from no_workspace_objects, so this scope, the
    connection's, is the only one: never the workspace of whatever context the
    sync happens to run in.

    Gateway request logs belong to the organization and carry no workspace, so,
    as on the Request Logs page (tfc.utils.base_viewset.request_workspace_q), a
    connection in the default workspace exports the logs with no workspace, the
    default workspace's and its own; one in another workspace exports that
    workspace's own logs.
    """
    workspace = connection.workspace if connection.workspace_id else None
    if workspace is None:
        return qs
    if workspace.is_default:
        return qs.filter(
            Q(workspace=workspace)
            | Q(
                workspace__is_default=True,
                workspace__organization_id=connection.organization_id,
            )
            | Q(workspace__isnull=True)
        )
    return qs.filter(workspace=workspace)


def _batch_export(qs, transform_fn, send_fn, batch_size=500, *, watermark):
    """Deliver through the captured bound, including intentional exclusions."""
    total_sent = 0

    while True:
        batch = list(qs[:batch_size])
        if not batch:
            break

        payload = [transform_fn(log) for log in batch]
        result = send_fn(payload)
        if result.get("sent", 0) != len(payload):
            raise RuntimeError(
                "Destination did not acknowledge the complete log batch."
            )
        total_sent += len(payload)
        qs = qs.filter(_after_request_log_watermark(_request_log_watermark(batch[-1])))

    return {"logs_sent": total_sent, "metrics_sent": 0, "watermark": watermark}


def _export_posthog(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to PostHog as events."""
    from integrations.schemas import ExportEvent

    qs, watermark = _get_export_queryset(connection, sync_from, sync_to)
    return _batch_export(
        qs,
        lambda log: ExportEvent.from_request_log(log).model_dump(),
        lambda events: service.export_events(connection.host_url, credentials, events),
        watermark=watermark,
    )


def _export_mixpanel(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to Mixpanel as events."""
    from integrations.schemas import ExportEvent

    qs, watermark = _get_export_queryset(connection, sync_from, sync_to)
    return _batch_export(
        qs,
        lambda log: ExportEvent.from_request_log(log).model_dump(),
        lambda events: service.export_events(credentials, events),
        watermark=watermark,
    )


def _export_cloud_storage(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to cloud object storage as gzip JSONL."""
    from integrations.schemas import ExportLogRecord

    qs, watermark = _get_export_queryset(connection, sync_from, sync_to)
    return _batch_export(
        qs,
        lambda log: ExportLogRecord.from_request_log(log).model_dump(),
        lambda logs: service.export_logs(credentials, logs),
        watermark=watermark,
    )


def _export_message_queue(connection, credentials, service, sync_from, sync_to):
    """Export AgentccRequestLog entries to a message queue (SQS / Pub/Sub)."""
    from integrations.schemas import ExportLogRecord

    qs, watermark = _get_export_queryset(connection, sync_from, sync_to)
    return _batch_export(
        qs,
        lambda log: ExportLogRecord.from_request_log(log).model_dump(),
        lambda logs: service.publish_logs(credentials, logs),
        watermark=watermark,
    )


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


PENDING_ERROR_ALERT_RECIPIENTS_KEY = "pending_error_alert_recipients"


def _set_pending_error_alert_recipients(conn, failed_recipients: list[str]) -> None:
    """Atomically set or clear only the pending-alert key in sync_cursor.

    Uses a single-key PostgreSQL JSONB expression so concurrent sync/export
    watermark updates on other keys in ``sync_cursor`` are never overwritten.
    """
    from integrations.models import IntegrationConnection

    try:
        if failed_recipients:
            unique_failed = list(dict.fromkeys(failed_recipients))
            IntegrationConnection.no_workspace_objects.filter(id=conn.id).update(
                sync_cursor=RawSQL(
                    "COALESCE(sync_cursor, '{}'::jsonb) || jsonb_build_object(%s, %s::jsonb)",
                    (PENDING_ERROR_ALERT_RECIPIENTS_KEY, json.dumps(unique_failed)),
                )
            )
        else:
            IntegrationConnection.no_workspace_objects.filter(
                id=conn.id,
                sync_cursor__has_key=PENDING_ERROR_ALERT_RECIPIENTS_KEY,
            ).update(
                sync_cursor=RawSQL(
                    "sync_cursor - %s",
                    (PENDING_ERROR_ALERT_RECIPIENTS_KEY,),
                )
            )
    except DatabaseError:
        logger.warning(
            "Failed to update pending error alert recipients",
            connection_id=str(conn.id),
            exc_info=True,
        )


@temporal_activity(
    time_limit=ERROR_ALERT_TIME_LIMIT_SECONDS, queue="tasks_s", max_retries=0
)
def check_integration_error_alerts():
    """Send email alerts for connections that have been in error state > 1 hour.

    The hour counts from the first failed sync in the connection's current run
    of failures, so the scheduler's retries never postpone the alert. When some
    admins' emails fail while others succeed, the failed addresses are recorded
    and retried on subsequent passes without re-emailing reached admins."""
    from integrations.models import ConnectionStatus, IntegrationConnection
    from integrations.services.sync_retry import in_error_since

    started = time.monotonic()
    one_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    twenty_four_hours_ago = datetime.now(UTC) - timedelta(hours=24)

    connections_in_error = IntegrationConnection.no_workspace_objects.filter(
        status=ConnectionStatus.ERROR,
        deleted=False,
    ).filter(
        Q(last_error_notified_at__isnull=True)
        | Q(last_error_notified_at__lte=twenty_four_hours_ago)
        | Q(sync_cursor__has_key=PENDING_ERROR_ALERT_RECIPIENTS_KEY)
    )

    for conn in connections_in_error:
        if time.monotonic() - started >= ERROR_ALERT_BUDGET_SECONDS:
            logger.warning("integration_error_alert_budget_reached")
            break
        if in_error_since(conn) > one_hour_ago:
            continue
        recipients = _reachable_admin_emails(conn)
        is_fresh_cycle = (
            conn.last_error_notified_at is None
            or conn.last_error_notified_at <= twenty_four_hours_ago
        )
        if not recipients:
            if not is_fresh_cycle:
                _set_pending_error_alert_recipients(conn, [])
            logger.info(
                "integration_error_alert_no_recipients", connection_id=str(conn.id)
            )
            continue

        if is_fresh_cycle:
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
                send_result = _send_error_notification(conn, recipients)
                failed = (
                    list(send_result)
                    if isinstance(send_result, (list, tuple, set))
                    else []
                )
                _set_pending_error_alert_recipients(conn, failed)
            except Exception as e:  # noqa: BLE001 - email delivery boundary; release stamp for retry
                # _send_error_notification raises when no admin was reached, so
                # the stamp is given back below and a later pass retries.
                logger.warning(
                    "Failed to send error notification",
                    connection_id=str(conn.id),
                    **exception_fields(e),
                )
                if claimed:
                    _release_error_notified_at(conn, notified_at)
        else:
            cursor = conn.sync_cursor if isinstance(conn.sync_cursor, dict) else {}
            pending = cursor.get(PENDING_ERROR_ALERT_RECIPIENTS_KEY)
            pending_set = set(pending) if isinstance(pending, list) else set()
            retry_recipients = [e for e in recipients if e in pending_set]
            claimed = bool(
                IntegrationConnection.no_workspace_objects.filter(
                    id=conn.id,
                    sync_cursor__has_key=PENDING_ERROR_ALERT_RECIPIENTS_KEY,
                ).update(
                    sync_cursor=RawSQL(
                        "sync_cursor - %s",
                        (PENDING_ERROR_ALERT_RECIPIENTS_KEY,),
                    )
                )
            )
            if not claimed or not retry_recipients:
                continue
            try:
                send_result = _send_error_notification(conn, retry_recipients)
                still_failed = (
                    list(send_result)
                    if isinstance(send_result, (list, tuple, set))
                    else []
                )
                if still_failed:
                    _set_pending_error_alert_recipients(conn, still_failed)
            except Exception as e:
                logger.warning(
                    "Failed to resend error notification",
                    connection_id=str(conn.id),
                    **exception_fields(e),
                )
                _set_pending_error_alert_recipients(conn, retry_recipients)


def _admin_emails(connection) -> list[str]:
    """The org's active owners and admins, who get integration error alerts.

    Read from active memberships, so a removed member is not emailed. An
    account with no membership row here is read from its legacy role.
    """
    from django.db.models import Exists, OuterRef

    from accounts.models.organization_membership import (
        OrganizationMembership,
        org_admin_q,
    )
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    member_emails = OrganizationMembership.no_workspace_objects.filter(
        org_admin_q(),
        organization=connection.organization,
        is_active=True,
        user__is_active=True,
    ).values_list("user__email", flat=True)
    legacy_emails = (
        User.objects.filter(
            organization=connection.organization,
            organization_role__in=[OrganizationRoles.OWNER, OrganizationRoles.ADMIN],
            is_active=True,
        )
        .exclude(
            Exists(
                OrganizationMembership._base_manager.filter(
                    user_id=OuterRef("pk"), organization=connection.organization
                )
            )
        )
        .values_list("email", flat=True)
    )
    return list(dict.fromkeys([*member_emails, *legacy_emails]))


def _reachable_admin_emails(connection) -> list[str]:
    """Admin addresses still subscribed to integration error emails."""
    from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS, recipient_links

    return [
        link.email
        for link in recipient_links(_admin_emails(connection), INTEGRATION_ERRORS)
    ]


def _send_error_notification(connection, recipient_emails=None) -> list[str]:
    """Send email notification per admin recipient and return any failed addresses.

    Raises if every recipient failed so the caller can release its 24h claim."""
    from integrations.services.diagnostic_projection import public_status_message
    from tfc.utils.email import email_helper
    from tfc.utils.email_unsubscribe import INTEGRATION_ERRORS

    if recipient_emails is None:
        recipient_emails = _admin_emails(connection)
    if not recipient_emails:
        return []

    subject = f"Integration Error: {connection.display_name}"
    template_data = {
        "connection_name": connection.display_name,
        "platform": connection.get_platform_display(),
        "error_message": public_status_message(connection) or "Unknown error",
    }
    failed: list[str] = []
    reached = 0
    last_exc: Exception | None = None
    for email in recipient_emails:
        try:
            email_helper(
                subject,
                "integration_error.html",
                template_data,
                [email],
                notification_category=INTEGRATION_ERRORS,
            )
            reached += 1
        except Exception as exc:  # noqa: BLE001 - per-recipient delivery boundary; record failure for retry
            failed.append(email)
            last_exc = exc
            logger.warning(
                "Failed to send error notification to admin recipient",
                connection_id=str(connection.id),
                **exception_fields(exc),
            )
    if reached == 0 and last_exc is not None:
        raise last_exc
    return failed


def dispatch_connection_sync(connection_id: str, *, retry: bool = False):
    """Start the sync workflow for a connection, at most one at a time.

    Manual sync, the scheduled poller and the initial backfill all use the
    fixed ``integration-sync-{connection_id}`` workflow id. Temporal's default
    reuse policy lets a new run start once the previous one has closed, and
    the FAIL conflict policy makes a start raise ``WorkflowAlreadyStartedError``
    while one is still running, so overlapping dispatches cannot run twice.
    """
    from temporalio.common import WorkflowIDConflictPolicy

    if retry:
        return sync_integration_connection.apply_async(
            args=(connection_id,),
            kwargs={"retry": True},
            task_id=f"integration-sync-{connection_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
        )
    return sync_integration_connection.apply_async(
        args=(connection_id,),
        task_id=f"integration-sync-{connection_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
    )


def start_backfill_workflow(connection_id: str):
    """Start a backfill by dispatching the sync activity for the full time range."""
    # For v1, we reuse the sync activity for backfill.
    # A proper Temporal workflow with chunked processing can be added later.
    dispatch_connection_sync(connection_id)
