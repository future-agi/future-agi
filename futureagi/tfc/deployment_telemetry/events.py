"""Actor-aware customer analytics for self-hosted deployments.

The event API is intentionally small and content-free.  Events are written to
a durable local outbox before a best-effort background flush.  The existing
six-hour aggregate heartbeat remains the reconciliation/liveness signal.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import structlog
from django.db import close_old_connections
from django.utils import timezone

from tfc.deployment_telemetry.buffer import _refuse, _trusted
from tfc.deployment_telemetry.config import (
    detect_deployment_type,
    get_telemetry_buffer_dir,
    get_version,
    is_self_hosted_deployment,
    telemetry_is_disabled,
)
from tfc.deployment_telemetry.event_buffer import (
    delete_event,
    event_flush_lock,
    load_event,
    pending_events,
    prune_events,
    store_event,
)
from tfc.deployment_telemetry.models import DeploymentTelemetryState
from tfc.deployment_telemetry.state import get_or_create_telemetry_state
from tfc.deployment_telemetry.transport import TelemetryClient

logger = structlog.get_logger(__name__)

EVENT_ENDPOINT = "/telemetry/events/"
EVENT_BATCH_SIZE = 50
EVENT_SCHEMA_VERSION = 1
EVENT_NAMES = frozenset(
    {
        "deployment_booted",
        "telemetry_registered",
        "user_created",
        "user_logged_in",
        "api_key_created",
        "actor_request_completed",
        "first_project_created",
        "first_trace_received",
    }
)
ACTOR_TYPES = frozenset(
    {
        "human_user",
        "api_key",
        "service_account",
        "agent",
        "mcp_client",
        "anonymous",
        "system_worker",
    }
)
EVENT_SOURCES = frozenset(
    {"web", "api", "cli", "mcp", "sdk", "agent", "system", "unknown"}
)
EVENT_PROPERTY_KEYS = frozenset(
    {
        "method",
        "route",
        "status_code",
        "auth_method",
        "feature",
        "deployment_type",
        "version",
    }
)
_GONE_PAUSE_SECONDS = 6 * 3600
_CLIENT_BACKOFF = (60, 6 * 3600)
_SERVER_BACKOFF = (30, 3600)
# The receiver answered and called the batch itself invalid; resending the same
# bytes can never succeed, so the batch is dropped instead of retried.
_DROP_STATUSES = frozenset({400, 413, 422})
# An endpoint or proxy that rejects every batch must not empty the outbox: after
# this many consecutive drops the next rejected batch is kept and delivery
# pauses for _GONE_PAUSE_SECONDS, which allows at most this many drops per pause
# window. Any 2xx resets the count.
MAX_CONSECUTIVE_DROPS = 3
PRUNE_WHILE_PAUSED_SECONDS = 600
_COOLDOWN_CACHE_TTL = 30.0
_cooldown_cache: tuple[str, float, datetime | None] | None = None
_last_paused_flush: float | None = None
_flush_lock = threading.Lock()
_flush_thread_lock = threading.Lock()
_flush_thread: threading.Thread | None = None
_instance_id_cache_lock = threading.Lock()
_instance_id_cache: tuple[str, UUID] | None = None


def pseudonymous_id(
    value: Any, prefix: str, instance_id: UUID | str | None = None
) -> str:
    """Return a stable, install-local actor identifier without secrets/PII."""
    scope = str(instance_id) if instance_id is not None else "unregistered"
    digest = hashlib.sha256(f"{scope}:{value}".encode()).hexdigest()[:24]
    return f"{prefix}:{digest}"


def build_event(
    event_name: str,
    *,
    instance_id: UUID,
    actor_type: str = "system_worker",
    actor_id: str | None = None,
    source: str = "system",
    organization_id: str | int | None = None,
    workspace_id: str | int | None = None,
    operation_id: str | None = None,
    outcome: str = "success",
    duration_ms: float | None = None,
    properties: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> dict:
    if event_name not in EVENT_NAMES:
        raise ValueError(f"unsupported deployment telemetry event: {event_name}")
    if actor_type not in ACTOR_TYPES:
        raise ValueError(f"unsupported actor_type: {actor_type}")
    if source not in EVENT_SOURCES:
        raise ValueError(f"unsupported event source: {source}")
    if not actor_id and actor_type != "anonymous":
        raise ValueError("actor_id is required for identified actors")

    safe_properties = properties or {}
    unknown = set(safe_properties) - EVENT_PROPERTY_KEYS
    if unknown:
        raise ValueError(f"unsupported event properties: {', '.join(sorted(unknown))}")
    for key, value in safe_properties.items():
        if isinstance(value, (dict, list, tuple, bytes)):
            raise ValueError(f"event property {key} must be scalar")
        if isinstance(value, str) and len(value) > 200:
            raise ValueError(f"event property {key} is too long")

    return {
        "schema_version": EVENT_SCHEMA_VERSION,
        "event_id": str(uuid4()),
        "instance_id": str(instance_id),
        "event_name": event_name,
        "occurred_at": (occurred_at or datetime.now(UTC))
        .astimezone(UTC)
        .isoformat()
        .replace("+00:00", "Z"),
        "actor_type": actor_type,
        "actor_id": actor_id,
        "source": source,
        "organization_id": (
            str(organization_id)
            if isinstance(organization_id, str) and organization_id.startswith("org:")
            else pseudonymous_id(str(organization_id), "org", instance_id=instance_id)
        )
        if organization_id is not None
        else None,
        "workspace_id": (
            str(workspace_id)
            if isinstance(workspace_id, str) and workspace_id.startswith("ws:")
            else pseudonymous_id(str(workspace_id), "ws", instance_id=instance_id)
        )
        if workspace_id is not None
        else None,
        "operation_id": operation_id,
        "version": get_version(),
        "deployment_type": detect_deployment_type(),
        "outcome": outcome,
        "duration_ms": duration_ms,
        "properties": safe_properties,
    }


def _store_event(event: dict) -> bool:
    try:
        store_event(event)
        return True
    except Exception:
        logger.warning("deployment_telemetry_event_enqueue_failed", exc_info=True)
        return False


def _now() -> datetime:
    return datetime.now(UTC)


def _cooldown_dir():
    """The ownership-checked events directory, or None when it is not trusted."""
    directory = get_telemetry_buffer_dir() / "events"
    if not _trusted(directory):
        _refuse(directory)
        return None
    return directory


def _cooldown_name(instance_id) -> str:
    # Per install: two installs may share one buffer directory.
    return f"events-cooldown-{instance_id}.json"


def _cooldown_path(instance_id):
    return get_telemetry_buffer_dir() / "events" / _cooldown_name(instance_id)


def _max_window(status) -> int:
    client_error = isinstance(status, int) and 400 <= status < 500
    return _GONE_PAUSE_SECONDS if client_error else _SERVER_BACKOFF[1]


def _read_cooldown(instance_id) -> dict | None:
    """Read the pause file; None if absent, bad, or not a regular file."""
    directory = _cooldown_dir()
    if directory is None:
        return None
    try:
        fd = os.open(
            directory / _cooldown_name(instance_id),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
        with os.fdopen(fd, encoding="utf-8") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            state = json.loads(file.read(4096))
        datetime.fromisoformat(state["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return state if isinstance(state, dict) else None


def _parse_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _cooldown_until(instance_id, fresh: bool = False) -> datetime | None:
    """Cooldown end, cached ~30s per process unless ``fresh`` is set.

    Each file carries the ``written_at`` it was created with.  A file whose
    ``until`` is further than one window past ``written_at`` (or that has no
    ``written_at``, or one in the future) is treated as expired, so a stale or
    tampered file can never pause delivery longer than one window.
    """
    global _cooldown_cache
    key = str(_cooldown_path(instance_id))
    cached = _cooldown_cache
    in_date = cached and time.monotonic() - cached[1] < _COOLDOWN_CACHE_TTL
    if cached and in_date and cached[0] == key and not fresh:
        return cached[2]
    until = None
    state = _read_cooldown(instance_id)
    if state is not None:
        until = _parse_time(state["until"])
        written_at = _parse_time(state.get("written_at"))
        window = timedelta(seconds=_max_window(state.get("last_status")))
        if (
            until is None
            or written_at is None
            or written_at > _now() + timedelta(seconds=60)
            or until > written_at + window
        ):
            until = None
    _cooldown_cache = (key, time.monotonic(), until)
    return until


def _events_paused(instance_id, fresh: bool = False) -> bool:
    until = _cooldown_until(instance_id, fresh)
    return until is not None and _now() < until


def _clear_cooldown(instance_id) -> None:
    global _cooldown_cache
    _cooldown_cache = None
    try:
        directory = _cooldown_dir()
        if directory is not None:
            (directory / _cooldown_name(instance_id)).unlink(missing_ok=True)
    except OSError:
        logger.warning("deployment_telemetry_cooldown_clear_failed", exc_info=True)


def _cooldown_seconds(status: int | None, retry_after: float | None, failures: int):
    if status in (404, 410):
        return _GONE_PAUSE_SECONDS
    if status == 429:
        seconds = retry_after if retry_after and retry_after > 0 else 60
        return min(seconds, _GONE_PAUSE_SECONDS)
    client_error = status is not None and 400 <= status < 500
    base, cap = _CLIENT_BACKOFF if client_error else _SERVER_BACKOFF
    return min(base * 2 ** min(failures - 1, 20), cap)


def _drop_count(state: dict) -> int:
    try:
        return min(max(int(state.get("drops", 0)), 0), MAX_CONSECUTIVE_DROPS)
    except (TypeError, ValueError, OverflowError):
        return 0


def _write_cooldown(
    instance_id, *, seconds: float, failures: int, drops: int, status
) -> None:
    """Persist the per-install delivery state. Caller holds the flush lock."""
    global _cooldown_cache
    directory = _cooldown_dir()
    if directory is None:
        _cooldown_cache = None
        return
    # One clock read: until must be exactly written_at + seconds, or a pause as
    # long as its window would read as over-window and expire at once.
    now = _now()
    state = {
        "written_at": now.isoformat(),
        "until": (now + timedelta(seconds=seconds)).isoformat(),
        "failures": failures,
        "drops": drops,
        "last_status": status,
    }
    path = directory / _cooldown_name(instance_id)
    tmp = directory / f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(json.dumps(state))
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        logger.warning("deployment_telemetry_cooldown_write_failed", exc_info=True)
    _cooldown_cache = None


def _start_cooldown(instance_id, response) -> None:
    """Persist a pause after a failed POST. Caller holds the flush lock."""
    previous = _read_cooldown(instance_id) or {}
    try:
        failures = min(max(int(previous.get("failures", 0)), 0), 32) + 1
    except (TypeError, ValueError, OverflowError):
        failures = 1
    seconds = _cooldown_seconds(response.status_code, response.retry_after, failures)
    _write_cooldown(
        instance_id,
        seconds=seconds,
        failures=failures,
        drops=_drop_count(previous),
        status=response.status_code,
    )


def _handle_rejected_batch(instance_id, response, paths) -> None:
    """The receiver called the batch invalid: drop it, but only a bounded number
    of times in a row. Caller holds the flush lock."""
    drops = _drop_count(_read_cooldown(instance_id) or {})
    if drops >= MAX_CONSECUTIVE_DROPS:
        # Keep the batch. The count restarts, so the next window drops at most
        # MAX_CONSECUTIVE_DROPS batches before pausing again.
        _write_cooldown(
            instance_id,
            seconds=_GONE_PAUSE_SECONDS,
            failures=0,
            drops=0,
            status=response.status_code,
        )
        logger.warning(
            "deployment_telemetry_events_drop_limit_reached",
            status_code=response.status_code,
            count=len(paths),
        )
        return
    for path in paths:
        delete_event(path)
    # Not a pause (until is now): only the failure count resets and the drop
    # count advances.
    _write_cooldown(
        instance_id,
        seconds=0,
        failures=0,
        drops=drops + 1,
        status=response.status_code,
    )
    logger.warning(
        "deployment_telemetry_events_dropped",
        status_code=response.status_code,
        count=len(paths),
    )


def _flush_events() -> int:
    if telemetry_is_disabled() or not is_self_hosted_deployment():
        return 0
    with _flush_lock:
        with event_flush_lock() as acquired:
            if not acquired:
                return 0
            state = DeploymentTelemetryState.objects.values(
                "instance_id", "instance_secret"
            ).first()
            if not state:
                return 0
            instance_id = str(state["instance_id"])
            # Cap and age out the outbox even for an install with no secret.
            prune_events(instance_id=instance_id)
            if not state["instance_secret"]:
                return 0
            # Re-read the file under the lock: another process may have just
            # recorded a pause that this process's cache has not seen.
            if _events_paused(instance_id, fresh=True):
                return 0
            events = []
            paths = []
            for path in pending_events(EVENT_BATCH_SIZE, instance_id=instance_id):
                event = load_event(path)
                if event is None:
                    delete_event(path)
                    continue
                if str(event.get("instance_id")) != instance_id:
                    logger.warning(
                        "deployment_telemetry_event_instance_mismatch",
                        path=str(path),
                        instance_id=str(event.get("instance_id")),
                    )
                    delete_event(path)
                    continue
                events.append(event)
                paths.append(path)
            if not events:
                return 0
            payload = {
                "schema_version": EVENT_SCHEMA_VERSION,
                "instance_id": instance_id,
                "events": events,
            }
            response = TelemetryClient(secret=state["instance_secret"]).post(
                EVENT_ENDPOINT, payload, retry_rate_limit=False
            )
            if not response.ok and response.status_code in _DROP_STATUSES:
                _handle_rejected_batch(instance_id, response, paths)
                return 0
            if not response.ok:
                _start_cooldown(instance_id, response)
                return 0
            _clear_cooldown(instance_id)
            for path in paths:
                delete_event(path)
            return len(paths)


def flush_events() -> int:
    """Flush pending events synchronously; useful for workers and tests."""
    if not pending_events(limit=1):
        return 0
    close_old_connections()
    try:
        return _flush_events()
    except Exception:
        logger.warning("deployment_telemetry_event_flush_failed", exc_info=True)
        return 0
    finally:
        close_old_connections()


def _background_flush() -> None:
    global _flush_thread
    try:
        # Drain the current outbox so a registration event and the immediately
        # following signup event cannot strand one another behind one batch.
        for _ in range(10):
            if flush_events() == 0:
                break
        close_old_connections()
        try:
            from tfc.deployment_telemetry.sender import (
                maybe_trigger_fallback_heartbeat,
            )

            maybe_trigger_fallback_heartbeat()
        except Exception:
            logger.debug(
                "deployment_telemetry_heartbeat_fallback_hook_failed", exc_info=True
            )
        finally:
            close_old_connections()
    finally:
        with _flush_thread_lock:
            _flush_thread = None


def _schedule_flush(instance_id) -> None:
    global _flush_thread, _last_paused_flush
    paused = _events_paused(instance_id)
    with _flush_thread_lock:
        if _flush_thread and _flush_thread.is_alive():
            return
        if paused:
            # Still run a flush now and then so the outbox keeps being pruned.
            now = time.monotonic()
            last = _last_paused_flush
            if last is not None and now - last < PRUNE_WHILE_PAUSED_SECONDS:
                return
            _last_paused_flush = now
        _flush_thread = threading.Thread(
            target=_background_flush,
            name="deployment-telemetry-events",
            daemon=True,
        )
        _flush_thread.start()


def _get_cached_instance_id() -> UUID:
    """Resolve the install ID once per process instead of locking the DB per request."""
    global _instance_id_cache
    scope = str(get_telemetry_buffer_dir())
    cached = _instance_id_cache
    if cached is not None and cached[0] == scope:
        return cached[1]
    with _instance_id_cache_lock:
        cached = _instance_id_cache
        if cached is not None and cached[0] == scope:
            return cached[1]
        instance_id = get_or_create_telemetry_state().instance_id
        _instance_id_cache = (scope, instance_id)
        return instance_id


def record_event(event_name: str, **kwargs) -> bool:
    """Enqueue one event and trigger a non-blocking best-effort flush."""
    if telemetry_is_disabled() or not is_self_hosted_deployment():
        return False
    instance_id = _get_cached_instance_id()
    if kwargs.get("actor_id") and kwargs.get("actor_type") != "anonymous":
        # Callers provide the stable source identifier (user/API-key id), not
        # an email or credential. Scope it to this install before it leaves.
        kwargs["actor_id"] = pseudonymous_id(
            kwargs["actor_id"], kwargs.get("actor_type", "actor"), instance_id
        )
    event = build_event(event_name, instance_id=instance_id, **kwargs)
    stored = _store_event(event)
    if stored:
        _schedule_flush(instance_id)
    return stored


def record_event_for_instance(instance_id: UUID, event_name: str, **kwargs) -> bool:
    """Queue lifecycle events during registration without recursive registration."""
    if telemetry_is_disabled() or not is_self_hosted_deployment():
        return False
    if kwargs.get("actor_id") and kwargs.get("actor_type") != "anonymous":
        kwargs["actor_id"] = pseudonymous_id(
            kwargs["actor_id"], kwargs.get("actor_type", "actor"), instance_id
        )
    stored = _store_event(build_event(event_name, instance_id=instance_id, **kwargs))
    if stored:
        _schedule_flush(instance_id)
    return stored


def record_request_event(request, response, duration_ms: float) -> bool:
    """Record an authenticated/anonymous request without reading its body."""
    if telemetry_is_disabled() or not is_self_hosted_deployment():
        return False
    path = getattr(request, "path", "") or ""
    if path.startswith(
        ("/telemetry/", "/health", "/ready", "/static/", "/admin/", "/favicon.ico")
    ):
        return False

    api_key = getattr(request, "org_api_key", None)
    user = getattr(request, "user", None)
    is_authenticated = bool(user and getattr(user, "is_authenticated", False))
    agent_header = (getattr(request, "META", {}) or {}).get("HTTP_X_AGENT_ID")
    mcp_client_header = (getattr(request, "META", {}) or {}).get("HTTP_X_MCP_CLIENT")
    if agent_header:
        actor_type = "agent"
        actor_value = agent_header
        auth_method = "agent_header"
    elif mcp_client_header:
        actor_type = "mcp_client"
        actor_value = mcp_client_header
        auth_method = "mcp_client_header"
    elif api_key is not None:
        actor_type = "api_key"
        actor_value = getattr(api_key, "id", None) or "unknown"
        auth_method = "api_key"
    elif is_authenticated:
        actor_type = "human_user"
        actor_value = getattr(user, "id", "unknown")
        auth_method = "session_or_token"
    else:
        actor_type = "anonymous"
        actor_value = None
        auth_method = "anonymous"

    # Anonymous page loads and health/static traffic are not useful sales
    # signals and would turn every browser visit into an fsync. Authenticated
    # API/CLI/MCP requests remain losslessly queued.
    if actor_type == "anonymous":
        return False

    source = "api"
    user_agent = (getattr(request, "META", {}) or {}).get("HTTP_USER_AGENT", "").lower()
    if path.startswith("/mcp") or "mcp" in user_agent:
        source = "mcp"
    elif "cli" in user_agent:
        source = "cli"

    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    resolver_match = getattr(request, "resolver_match", None)
    route = (
        getattr(resolver_match, "route", None)
        or getattr(resolver_match, "url_name", None)
        or "unresolved"
    )
    return record_event(
        "actor_request_completed",
        actor_type=actor_type,
        actor_id=actor_value if actor_value else None,
        source=source,
        organization_id=getattr(organization, "id", None),
        workspace_id=getattr(workspace, "id", None),
        outcome="success" if getattr(response, "status_code", 500) < 400 else "error",
        duration_ms=duration_ms,
        properties={
            "method": getattr(request, "method", ""),
            "route": str(route)[:200],
            "status_code": getattr(response, "status_code", None),
            "auth_method": auth_method,
        },
    )


def queue_boot_event() -> bool:
    """Queue the first boot marker even before the first account exists."""
    if telemetry_is_disabled() or not is_self_hosted_deployment():
        return False
    return _queue_boot_event_for_instance(get_or_create_telemetry_state().instance_id)


def _queue_boot_event_for_instance(instance_id: UUID) -> bool:
    """Persist the boot event before marking it complete.

    The outbox write can fail independently of the database (for example when
    a mounted volume is read-only). Marking the database first would then make
    the one-time boot event unrecoverable. Holding the row lock across the
    outbox write keeps concurrent schedules from duplicating it while allowing
    a later attempt to retry after an outbox failure.
    """
    from django.db import transaction

    with transaction.atomic():
        state = DeploymentTelemetryState.objects.select_for_update().get(
            instance_id=instance_id
        )
        if state.boot_event_at is not None:
            return False
        if not record_event_for_instance(
            instance_id,
            "deployment_booted",
            actor_type="system_worker",
            actor_id=f"instance:{instance_id}",
            source="system",
        ):
            return False
        state.boot_event_at = timezone.now()
        state.save(update_fields=["boot_event_at", "updated_at"])
        return True
