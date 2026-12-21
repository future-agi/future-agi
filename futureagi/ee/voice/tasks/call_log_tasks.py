from __future__ import annotations

import traceback
from collections import Counter
from datetime import UTC, datetime

import structlog
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from ee.voice.services.voice_service_manager import VoiceServiceManager
from simulate.models import (
    AgentVersion,
    CallExecution,
    CallLogEntry,
    ProviderCredentials,
    RunTest,
    TestExecution,
)
from tfc.temporal.drop_in import temporal_activity
from tracer.models.observability_provider import ProviderChoices

logger = structlog.get_logger(__name__)
CHUNK_SIZE = 100


def _close_old_connections_if_safe() -> None:
    if not connection.in_atomic_block:
        close_old_connections()


def _coerce_datetime(payload: dict) -> datetime | None:
    """
    Convert Vapi log timestamp fields to timezone-aware datetime.
    Prefers `time` (milliseconds since epoch), falls back to `timestamp`
    (nanoseconds since epoch). Returns None if conversion fails.
    """
    time_value = payload.get("time")
    if isinstance(time_value, (int, float)):
        try:
            return datetime.fromtimestamp(time_value / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            logger.warning("Failed to convert log time to datetime")

    timestamp_value = payload.get("timestamp")
    if isinstance(timestamp_value, (int, float)):
        try:
            return datetime.fromtimestamp(timestamp_value / 1_000_000_000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            logger.warning("Failed to convert log timestamp to datetime")

    iso_value = payload.get("ts")
    if isinstance(iso_value, str):
        try:
            return datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Failed to parse ISO timestamp for log entry")

    return None


def _pin_in_run_scope(version: AgentVersion, run: RunTest) -> bool:
    agent = version.agent_definition
    if not (run.organization_id == version.organization_id == agent.organization_id):
        return False
    workspaces = (run.workspace, version.workspace, agent.workspace)
    if any(
        ws is not None and ws.organization_id != run.organization_id
        for ws in workspaces
    ):
        return False
    # Legacy rows with no workspace belong to the organization's default scope.
    if run.workspace is None or run.workspace.is_default:
        return all(ws is None or ws.is_default for ws in workspaces)
    return run.workspace_id == version.workspace_id == agent.workspace_id


def _vapi_log_key(execution: TestExecution, version: AgentVersion) -> str | None:
    """Read a key saved before bindings for this pin, never the definition's key."""
    from simulate.services.voice_binding import MARKER

    if version is None or version.deleted:
        return None
    agent = version.agent_definition
    if agent.deleted or execution.agent_definition_id not in (None, agent.pk):
        return None
    run = execution.run_test
    if not _pin_in_run_scope(version, run):
        return None
    snapshot = version.configuration_snapshot
    vapi = ProviderCredentials.ProviderType.VAPI
    if not isinstance(snapshot, dict):
        return None
    # A pin with a binding is read only through the resolver.
    if MARKER in snapshot:
        return None
    if (snapshot.get("provider") or agent.provider) != vapi:
        return None

    row: ProviderCredentials | None = getattr(version, "credentials", None)
    if row is None:
        row = getattr(agent, "credentials_legacy", None)
    if row is not None:
        if (
            row.deleted
            or row.provider_type != vapi
            or row.agent_definition_id not in (None, agent.pk)
        ):
            return None
        # A migrated row can have both owner links. Its storage label alone
        # does not distinguish Vapi from other historical voice providers.
        owner = row.agent_version
        if owner is None:
            if (
                snapshot.get("provider") != vapi
                or not row.assistant_id.strip()
                or row.assistant_id != snapshot.get("assistant_id")
            ):
                return None
        else:
            owner_snapshot = owner.configuration_snapshot
            if (
                owner.deleted
                or owner.agent_definition_id != agent.pk
                or not isinstance(owner_snapshot, dict)
                or owner_snapshot.get("provider") != vapi
                # A key bound to a sibling version is never read for this pin.
                or (owner.pk != version.pk and MARKER in owner_snapshot)
                or (owner.pk != version.pk and not _pin_in_run_scope(owner, run))
            ):
                return None
        if row.api_key:
            try:
                return row.get_api_key().strip() or None
            except (ValueError, AttributeError):
                logger.warning("call_log_credential_unreadable")
                return None
    return None


_LOG_PROVIDERS = {
    "vapi": ProviderChoices.VAPI,
    "retell": ProviderChoices.RETELL,
}


def _configured_agent_provider(call_execution: CallExecution) -> str:
    """Voice provider configured on the agent this execution tested.

    The execution's pinned version wins over the definition, so a run keeps
    the provider it was started with after the agent is edited.
    """
    execution = call_execution.test_execution
    version = execution.agent_version or call_execution.agent_version
    snapshot = getattr(version, "configuration_snapshot", None)
    if isinstance(snapshot, dict) and snapshot.get("provider"):
        return str(snapshot["provider"]).strip().lower()
    definition = execution.agent_definition
    return str(getattr(definition, "provider", "") or "").strip().lower()


def _resolve_log_provider(
    call_execution: CallExecution,
    provider: str | None = None,
    log_url: str | None = None,
) -> ProviderChoices:
    """Resolve which provider's log format ``log_url`` is in (defaults to Vapi).

    Order: an explicit provider; the provider whose call data holds this exact
    URL; the agent's configured provider; Retell-only call data.
    """
    explicit = _LOG_PROVIDERS.get((provider or "").strip().lower())
    if explicit is not None:
        return explicit
    pcd = call_execution.provider_call_data or {}
    if not isinstance(pcd, dict):
        pcd = {}
    vapi = pcd.get("vapi")
    retell = pcd.get("retell")
    if log_url:
        vapi_artifact = vapi.get("artifact") if isinstance(vapi, dict) else None
        if isinstance(vapi_artifact, dict) and vapi_artifact.get("logUrl") == log_url:
            return ProviderChoices.VAPI
        if isinstance(retell, dict) and retell.get("public_log_url") == log_url:
            return ProviderChoices.RETELL
    configured = _LOG_PROVIDERS.get(_configured_agent_provider(call_execution))
    if configured is not None:
        return configured
    if retell and not vapi:
        return ProviderChoices.RETELL
    return ProviderChoices.VAPI


def _persist_call_log_error(
    call_execution: CallExecution,
    *,
    source: str,
    error_message: str,
) -> None:
    """Record a sanitized provider-fetch error on the execution summary."""
    summary = {
        "total_entries": 0,
        "level_counts": {},
        "category_counts": {},
        "last_logged_at": None,
        "error": error_message,
    }
    is_customer = source == CallLogEntry.LogSource.CUSTOMER
    field_name = "customer_logs_summary" if is_customer else "logs_summary"
    setattr(call_execution, field_name, summary)
    call_execution.logs_ingested_at = timezone.now()
    call_execution.save(update_fields=[field_name, "logs_ingested_at"])


def _call_log_key(
    call_execution: CallExecution, *, expected_provider: str = "vapi"
) -> str | None:
    """Key for the authenticated call-log fetch, resolved once for the run's
    tenant and the execution's exact version."""
    from simulate.services.voice_binding import (
        Bound,
        Reason,
        Refused,
        resolve_voice_binding,
        scope_workspace,
    )
    from simulate.services.voice_binding_writer import reentry_enforced

    execution = call_execution.test_execution
    version = execution.agent_version or call_execution.agent_version
    if version is None or call_execution.agent_version_id not in (None, version.pk):
        return None
    run = execution.run_test
    definition_id = execution.agent_definition_id or run.agent_definition_id
    if definition_id is None:
        return None
    binding = resolve_voice_binding(
        organization_id=run.organization_id,
        workspace=scope_workspace(run.workspace, run.organization_id),
        definition_id=definition_id,
        expected_provider=expected_provider,
        purpose="call_logs",
        selection=version.pk,
    )
    if isinstance(binding, Bound):
        return binding.api_key
    # Until re-entry is enforced, a key saved before bindings is read as it was
    # before; a key bound to another provider, version or scope never is.
    if (
        reentry_enforced()
        or not isinstance(binding, Refused)
        or binding.reason not in {Reason.AMBIGUOUS, Reason.KEY}
    ):
        return None
    if expected_provider != "vapi":
        return None
    return _vapi_log_key(execution, version)


def _ingest_call_logs(
    call_execution_id: str,
    log_url: str,
    *,
    source: str = CallLogEntry.LogSource.AGENT,
    verify_ssl: bool = False,
    call_id: str | None = None,
    provider: str | None = None,
) -> bool:
    """Download call logs, persist entries, and derive latency metrics."""
    try:
        _close_old_connections_if_safe()
        logger.info("Ingesting call logs")
        try:
            calls = CallExecution.objects.all()
            if call_id:
                calls = calls.select_related(
                    "test_execution__run_test__workspace",
                    "test_execution__agent_version__workspace",
                    "test_execution__agent_version__agent_definition__workspace",
                    "test_execution__agent_version__credentials",
                    "test_execution__agent_version__agent_definition__credentials_legacy__agent_version",
                    "agent_version__agent_definition",
                )
            call_execution = calls.get(id=call_execution_id)
        except CallExecution.DoesNotExist:
            logger.warning("Skipping call log ingestion: call execution not found")
            return False

        if source not in CallLogEntry.LogSource.values:
            source = CallLogEntry.LogSource.AGENT

        from tracer.utils.vapi_recording import CallLogFetchError

        resolved_provider = _resolve_log_provider(call_execution, provider, log_url)
        provider_slug = str(
            getattr(resolved_provider, "value", resolved_provider)
        ).lower()
        # Without a usable key the fetch uses only the bearer-free legacy URL.
        # Retell's public log URL is read without a key, so none is resolved.
        api_key = (
            _call_log_key(call_execution, expected_provider=provider_slug)
            if call_id and resolved_provider == ProviderChoices.VAPI
            else None
        )
        entry_provider = (
            CallLogEntry.Provider.RETELL
            if resolved_provider == ProviderChoices.RETELL
            else CallLogEntry.Provider.VAPI
        )

        voice_service_manager = VoiceServiceManager(
            system_voice_provider=resolved_provider
        )
        try:
            entries_iter = list(
                voice_service_manager.iter_call_logs(
                    url=log_url,
                    verify_ssl=verify_ssl,
                    call_id=call_id,
                    api_key=api_key,
                    raise_on_error=True,
                )
            )
        except CallLogFetchError as fetch_exc:
            logger.warning(
                "call_log_provider_fetch_failed",
                call_execution_id=str(call_execution.id),
                provider=provider_slug,
                status_code=fetch_exc.status_code,
            )
            _persist_call_log_error(
                call_execution,
                source=source,
                error_message=fetch_exc.user_message,
            )
            return False

        now = timezone.now()
        total_entries = 0
        level_counts: Counter[str] = Counter()
        category_counts: Counter[str] = Counter()
        latest_logged_at: datetime | None = None

        def update_latest(dt_value: datetime | None) -> None:
            nonlocal latest_logged_at
            if dt_value is None:
                return
            if latest_logged_at is None or dt_value > latest_logged_at:
                latest_logged_at = dt_value

        with transaction.atomic():
            buffer: list[CallLogEntry] = []

            for payload in entries_iter:
                if not isinstance(payload, dict):
                    payload = {"raw_line": payload}

                total_entries += 1

                logged_at = _coerce_datetime(payload) or now
                update_latest(logged_at)

                level_value = payload.get("level")
                try:
                    level = int(level_value) if level_value is not None else 0
                except (TypeError, ValueError):
                    level = 0
                level_counts[str(level)] += 1

                severity_text = payload.get("severityText") or ""
                body = payload.get("body") or ""

                attributes = payload.get("attributes") or {}
                if not isinstance(attributes, dict):
                    attributes = {}

                category = attributes.get("category") or ""
                category_counts[str(category)] += 1

                entry = CallLogEntry(
                    call_execution=call_execution,
                    source=source,
                    provider=entry_provider,
                    logged_at=logged_at,
                    level=level,
                    severity_text=str(severity_text)[:32],
                    category=str(category)[:128],
                    body=str(body)[:1024],
                    attributes=attributes,
                    payload=payload,
                )
                buffer.append(entry)

                if len(buffer) >= CHUNK_SIZE:
                    CallLogEntry.objects.bulk_create(buffer, batch_size=CHUNK_SIZE)
                    buffer.clear()

            if buffer:
                CallLogEntry.objects.bulk_create(buffer, batch_size=CHUNK_SIZE)

            summary = {
                "total_entries": total_entries,
                "level_counts": dict(level_counts),
                "category_counts": dict(category_counts),
                "last_logged_at": (
                    latest_logged_at.isoformat() if latest_logged_at else None
                ),
            }

            is_customer = source == CallLogEntry.LogSource.CUSTOMER
            update_fields: list[str] = []

            if is_customer:
                call_execution.customer_logs_summary = summary
                update_fields.extend(["customer_logs_summary"])
            else:
                call_execution.logs_summary = summary
                update_fields.extend(["logs_summary"])

            call_execution.logs_ingested_at = timezone.now()
            update_fields.append("logs_ingested_at")

            if update_fields:
                call_execution.save(update_fields=update_fields)

        logger.info("Call log ingestion completed")
        return True

    except Exception as exc:
        print(exc)  # noqa: BLE001
        traceback.print_exc()
        logger.error("Failed to ingest call logs")
        raise
    finally:
        _close_old_connections_if_safe()


@temporal_activity(
    time_limit=900,
    max_retries=3,
    retry_delay=120,
    queue="tasks_l",
)
def ingest_call_logs_task(
    call_execution_id: str,
    log_url: str,
    verify_ssl: bool = False,
    source: str = CallLogEntry.LogSource.AGENT,
    call_id: str | None = None,
    api_key: str | None = None,
    provider: str | None = None,
):
    """Temporal-activity wrapper around _ingest_call_logs."""
    if api_key:
        # Jobs queued before this change may still carry a key; it is not used.
        logger.warning("call_log_payload_key_ignored")
    return _ingest_call_logs(
        call_execution_id=call_execution_id,
        log_url=log_url,
        source=source,
        verify_ssl=verify_ssl,
        call_id=call_id,
        provider=provider,
    )
