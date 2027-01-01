import copy
import hashlib
import json
import random
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import requests
import structlog
from django.db import DatabaseError
from django.db import Error as DatabaseFailure
from django.db.models import Q
from django.utils import timezone

from accounts.models.organization import Organization
from simulate.temporal.utils.rehost_admission import existed_before_pricing_update
from tfc.temporal import temporal_activity
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project, ProjectSourceChoices
from tracer.models.trace import Trace
from tracer.serializers.observability_provider import ObservabilityProviderSerializer
from tracer.services.observability_providers import (
    PULL_PROVIDER_FIRST_POLL_LOOKBACK,
    RETELL_LIST_PAGE_LIMIT,
    ObservabilityService,
    ProviderFetchTruncated,
    RetellConfigurationError,
    RetellCursorRejected,
    VapiConfigurationError,
)
from tracer.services.simulation_recordings import (
    RecordingLookupUnavailable,
    recording_lookups,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    classify_provider_call_simulation,
    is_marked_span_attributes,
)
from tracer.services.simulator_phones import (
    SIMULATOR_PHONE_NUMBERS,
    all_simulator_phone_numbers,
)
from tracer.utils import pii_scrubber
from tracer.utils.bland import normalize_bland_data
from tracer.utils.eleven_labs import normalize_eleven_labs_data
from tracer.utils.otel import (
    CallAttributes,
    ConversationAttributes,
    ResourceLimitError,
    get_or_create_project,
)
from tracer.utils.pii_hide_io import (
    hide_io_in_attributes,
    hide_io_in_raw_log,
    hide_io_value,
)
from tracer.utils.pii_scrubber import (
    HIDDEN_IO,
    PIIScrubError,
    scrub_pii_in_value,
    scrub_span_attributes,
)
from tracer.utils.pii_settings import (
    get_pii_settings_for_projects,
    project_ingest_hides_io,
    project_workspace,
)
from tracer.utils.retell import PROVIDER_LOG_ISSUE_MESSAGES, normalize_retell_data
from tracer.utils.twilio_calls import normalize_twilio_data
from tracer.utils.usage_emit import emit_span_ingestion_usage
from tracer.utils.vapi import normalize_vapi_data

logger = structlog.get_logger(__name__)

RETELL_VISIBILITY_LAG = timedelta(seconds=60)
RETELL_FUTURE_WATERMARK_LOOKBACK = timedelta(hours=1)
RETELL_MIN_WINDOW = timedelta(seconds=1)
RETELL_WINDOW_HINT_MAX = timedelta(hours=6)
RETELL_WINDOW_GROW_AFTER = 3
RETELL_DIGEST_HISTORY = 8
RETELL_CHECKPOINT_WRITE_ATTEMPTS = 5
RETELL_MAX_PAGES_PER_WINDOW = 50
RETELL_BOOTSTRAP_MAX_PAGES = 10
RETELL_BEHIND_WARN = timedelta(minutes=20)
RETELL_BEHIND_ERROR = timedelta(hours=6)
RETELL_BACKOFF_BASE = timedelta(minutes=10)
RETELL_BACKOFF_MAX = timedelta(hours=6)
PROVIDER_ERROR_BACKOFF_THRESHOLD = 3
PROVIDER_ERROR_BACKOFF_BASE = timedelta(minutes=10)
PROVIDER_ERROR_BACKOFF_MAX = timedelta(hours=6)
RETELL_MAX_BACKOFF_EXPONENT = 6
RETELL_MAX_FAILED_RUNS = 3
RETELL_MAX_WINDOW_RESTARTS = 3
RETELL_MANUAL_RUN_MAX_PAGES = 5
RETELL_RUN_BUDGET = timedelta(minutes=20)
# v1.15 D. The deadline is honoured inside hydration and between stored calls,
# so an activity overruns it by roughly: the detail requests in flight when it
# passes (they run concurrently, so ~ one request of 3 x 30s + 2 x 30.5s, i.e.
# ~2.5 min), plus one list request, plus the one call still being stored. That
# last term is an estimate and NOT a ceiling: the recording download's 200s in
# the shared converter is a per-read timeout, so a server that trickles bytes
# is bounded only by the audio size cap, and the S3 upload names no timeout at
# all. Bounding a download belongs in that converter (with the async rehost)
# and is a follow-up. Only the first two terms are enforced; they cost ~5 min,
# so the 3h time_limit leaves that unbounded one most of an hour to finish in.
RETELL_ACTIVITY_BUDGET = timedelta(hours=2)


@temporal_activity(
    max_retries=0,
    time_limit=3600 * 3,
    queue="tasks_s",
)
def fetch_observability_logs(
    start_time: str | None = None,  # ISO format string
    end_time: str | None = None,  # ISO format string
    provider_id: str | None = None,
) -> None:
    """
    Fetches observability logs.

    A scheduled firing (no bounds) polls every enabled provider, or just
    ``provider_id`` when one is given. Any bound given makes this a manual,
    single-provider run that requires ``provider_id`` and ignores ``enabled``.
    """
    from tracer.services.collector_ingest import provider_import_poll_enabled

    if not provider_import_poll_enabled():
        logger.info(
            "provider_observability_poll_disabled",
            provider_id=str(provider_id) if provider_id is not None else None,
        )
        return

    scheduled = start_time is None and end_time is None

    start_dt = None
    if start_time is not None:
        start_dt = datetime.fromisoformat(start_time)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=UTC)
    end_dt = None
    if end_time is not None:
        end_dt = datetime.fromisoformat(end_time)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=UTC)

    # F1/N1: one activity-level deadline, computed once, threaded down to
    # every Retell provider's run loop so the budget bounds the whole
    # activity (and its 3h time_limit) rather than resetting per provider.
    activity_started = timezone.now()
    deadline = activity_started + RETELL_ACTIVITY_BUDGET

    provider_ids: list[Any]
    if scheduled:
        if provider_id is not None:
            provider_ids = [
                provider_id
            ]  # single-provider dispatch: unchanged, no shuffle
        else:
            # Primary, not a replica: a lagging copy can miss a committed reset
            # and raise a false stale alert below.
            enabled = ObservabilityProvider.objects.using("default").filter(
                enabled=True, project__deleted=False
            )
            rows = enabled.values_list(
                "id",
                "provider",
                "last_fetched_at",
                "created_at",
                "poll_state__retell_started_at",
                "poll_state__retell__last_terminal_error",
            )
            provider_ids = []
            for (
                pid,
                kind,
                watermark,
                created_at,
                started_at,
                terminal_error,
            ) in rows.iterator():
                provider_ids.append(pid)
                if kind == ProviderChoices.RETELL:
                    _log_watermark_age(
                        pid,
                        timezone.now(),
                        watermark,
                        created_at,
                        started_at,
                        terminal_error=terminal_error,
                    )
            random.shuffle(
                provider_ids
            )  # F1: a starved tail rotates between firings instead of always being last
    else:
        if not provider_id:
            logger.error("provider_manual_run_rejected", reason="provider_id_required")
            return
        provider_ids = [provider_id]

    success_count = 0
    failure_count = 0
    skipped_providers = 0

    for pid in provider_ids:
        if scheduled and timezone.now() >= deadline:
            skipped_providers += 1
            continue
        try:
            result = fetch_logs_for_provider(
                pid,
                scheduled=scheduled,
                start_time=start_dt,
                end_time=end_dt,
                deadline=deadline,
            )
        except Exception as exc:
            failure_count += 1
            logger.error(
                "provider_log_fetch_failed",
                provider_id=str(pid),
                error_type=type(exc).__name__,
            )
            continue
        if result is not None:
            success_count += 1
        else:
            failure_count += 1

    if skipped_providers:
        logger.warning(
            "retell_activity_budget_exhausted", skipped_providers=skipped_providers
        )

    logger.info(
        "Completed fetching observability logs",
        success_count=success_count,
        failure_count=failure_count,
    )


@dataclass(frozen=True)
class StoreOutcome:
    stored: int  # spans the collector's gRPC Export RPC acknowledged
    malformed: int  # per-call permanent failures — counted, never retried
    export_failed: int  # spans built but not acknowledged


def fetch_logs_for_provider(
    provider_id,
    *,
    scheduled: bool,
    start_time: datetime | None,
    end_time: datetime | None,
    deadline: datetime | None = None,
) -> StoreOutcome | None:
    from tracer.services.collector_ingest import provider_import_poll_enabled

    if not provider_import_poll_enabled():
        logger.info(
            "provider_observability_poll_disabled",
            provider_id=str(provider_id),
        )
        return None
    try:
        provider = ObservabilityProvider.objects.get(
            id=provider_id, project__deleted=False
        )
    except ObservabilityProvider.DoesNotExist:
        if scheduled:
            logger.error(
                "provider_log_fetch_failed",
                provider_id=str(provider_id),
                error_type="DoesNotExist",
            )
        else:
            logger.error(
                "provider_manual_run_rejected",
                provider_id=str(provider_id),
                reason="not_found",
            )
        return None
    if scheduled and _is_sync_health_in_backoff(provider, now=timezone.now()):
        logger.info(
            "provider_poll_skipped_backoff",
            provider_id=str(provider_id),
            provider_type=provider.provider,
        )
        return None
    provider.__dict__["_retell_backoff_skipped"] = False
    provider.__dict__["_retell_window_restarted"] = False
    provider.__dict__["_last_key_validation_error"] = None
    try:
        if provider.provider == ProviderChoices.RETELL:
            outcome = (
                _poll_retell_provider(provider, deadline=deadline)
                if scheduled
                else _manual_retell_run(
                    provider, start_time=start_time, end_time=end_time
                )
            )
        else:
            outcome = _poll_other_provider(
                provider,
                start_time=start_time,
                end_time=end_time,
                deadline=deadline if scheduled else None,
            )
        key_error = getattr(provider, "_last_key_validation_error", None)
        if isinstance(key_error, str) and key_error:
            _record_provider_sync_error(provider, key_error)
        elif getattr(provider, "_retell_backoff_skipped", False) or getattr(
            provider, "_retell_window_restarted", False
        ):
            pass
        elif outcome is not None:
            _record_provider_sync_success(provider)
        elif scheduled and provider.provider == ProviderChoices.RETELL:
            _record_provider_sync_error(provider, "sync_failed")
        return outcome
    except requests.HTTPError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if provider.provider == ProviderChoices.RETELL and status in (401, 403):
            if scheduled:
                _record_retell_terminal_error(provider, "auth_failed")
                _record_provider_sync_error(provider, "auth_failed")
            logger.error(
                "retell_auth_failed", provider_id=str(provider_id), status_code=status
            )
        elif provider.provider != ProviderChoices.RETELL and status in (401, 403):
            if scheduled:
                _record_provider_sync_error(provider, "auth_failed")
            logger.error(
                "authentication_failed_for_provider",
                provider_type=provider.provider,
                status_code=status,
            )
        else:
            logger.error(
                "provider_log_fetch_failed",
                provider_id=str(provider_id),
                provider_type=provider.provider,
                status_code=status,
                error_type=type(exc).__name__,
            )
        return None
    except RetellConfigurationError as exc:
        if scheduled and provider.provider == ProviderChoices.RETELL:
            _record_retell_terminal_error(provider, "configuration_error")
            _record_provider_sync_error(provider, "configuration_error")
        logger.error(
            "retell_configuration_error",
            provider_id=str(provider_id),
            error_type=type(exc).__name__,
        )
        return None
    except VapiConfigurationError as exc:
        if scheduled and "refused:" not in str(exc):
            _record_provider_sync_error(provider, "configuration_error")
        logger.error(
            "vapi_configuration_error",
            provider_id=str(provider_id),
            error_type=type(exc).__name__,
        )
        return None
    except Exception as exc:
        logger.error(
            "provider_log_fetch_failed",
            provider_id=str(provider_id),
            provider_type=provider.provider,
            error_type=type(exc).__name__,
        )
        return None


def _read_retell_state(provider) -> dict:
    raw = provider.poll_state if isinstance(provider.poll_state, dict) else {}
    retell = raw.get("retell")
    return copy.deepcopy(retell) if isinstance(retell, dict) else {}


def _write_retell_state(provider_id, retell_state: dict) -> bool:
    rows = ObservabilityProvider.all_objects.using("default").filter(id=provider_id)
    for attempt in range(RETELL_CHECKPOINT_WRITE_ATTEMPTS):
        row = rows.values_list("poll_state").first()
        if row is None:
            logger.error(
                "provider_poll_state_write_skipped", provider_id=str(provider_id)
            )
            return False
        (observed,) = row
        root = observed if isinstance(observed, dict) else {}
        if attempt == 0:
            original_retell = root.get("retell")
        elif root.get("retell") != original_retell:
            # Another checkpoint won; only sibling changes are safe to merge.
            break
        merged = {**root, "retell": retell_state}
        if rows.filter(poll_state=observed).update(poll_state=merged):
            return True

    logger.warning("provider_poll_state_write_conflict", provider_id=str(provider_id))
    return False


def _record_retell_terminal_error(provider, reason: str) -> None:
    """Persist a non-transient Retell auth/config failure so repeated cycles do not
    re-emit retell_watermark_stale errors until a poll succeeds again."""
    state = _read_retell_state(provider)
    if state.get("last_terminal_error") == reason:
        return
    state["last_terminal_error"] = reason
    _write_retell_state(provider.id, state)


def _read_sync_health(provider) -> dict[str, Any]:
    raw = provider.poll_state if isinstance(provider.poll_state, dict) else {}
    health = raw.get("sync_health")
    return copy.deepcopy(health) if isinstance(health, dict) else {}


def _update_sync_health(provider_id, build_health) -> dict[str, Any] | None:
    rows = ObservabilityProvider.all_objects.using("default").filter(id=provider_id)
    for _attempt in range(RETELL_CHECKPOINT_WRITE_ATTEMPTS):
        row = rows.values_list("poll_state").first()
        if row is None:
            logger.error(
                "provider_sync_health_write_skipped", provider_id=str(provider_id)
            )
            return None
        (observed,) = row
        root = observed if isinstance(observed, dict) else {}
        existing = root.get("sync_health")
        current_health = copy.deepcopy(existing) if isinstance(existing, dict) else {}
        updated: dict[str, Any] = dict(build_health(current_health))
        merged = {**root, "sync_health": updated}
        if rows.filter(poll_state=observed).update(poll_state=merged):
            return updated

    logger.warning("provider_sync_health_write_conflict", provider_id=str(provider_id))
    return None


def _write_sync_health(provider_id, sync_health: dict[str, Any]) -> bool:
    return _update_sync_health(provider_id, lambda _current: sync_health) is not None


def _credential_fingerprint(provider) -> str:
    agent = ObservabilityService._get_agent_definition(provider)
    if agent is None:
        material = {
            "agent_id": None,
            "provider": getattr(provider, "provider", None),
            "metadata": getattr(provider, "metadata", None),
        }
    else:
        updated_at = getattr(agent, "updated_at", None)
        version = None
        try:
            version = getattr(agent, "active_version", None) or getattr(
                agent, "latest_version", None
            )
        except Exception:  # noqa: BLE001 - best-effort fingerprint lookup
            version = None
        version_updated_at = (
            getattr(version, "updated_at", None) if version is not None else None
        )
        version_id = getattr(version, "id", None) if version is not None else None
        agent_id = getattr(agent, "id", None)
        credential_rows: list[tuple[str, str, str, str, str]] = []
        if agent_id is not None or version_id is not None:
            try:
                from django.db.models import Q

                from simulate.models.agent_definition import ProviderCredentials

                row_filter = Q()
                if agent_id is not None:
                    row_filter |= Q(agent_definition_id=agent_id)
                if version_id is not None:
                    row_filter |= Q(agent_version_id=version_id)
                for row_id, p_type, r_key, r_secret, r_updated in (
                    ProviderCredentials._base_manager.filter(row_filter, deleted=False)
                    .order_by("id")
                    .values_list(
                        "id", "provider_type", "api_key", "api_secret", "updated_at"
                    )
                ):
                    credential_rows.append(
                        (
                            str(row_id),
                            str(p_type or ""),
                            str(r_key or ""),
                            str(r_secret or ""),
                            (
                                r_updated.isoformat()
                                if r_updated is not None
                                and hasattr(r_updated, "isoformat")
                                else ""
                            ),
                        )
                    )
            except Exception:  # noqa: BLE001 - best-effort fingerprint lookup
                credential_rows = []
        material = {
            "agent_id": str(agent_id or ""),
            "api_key": getattr(agent, "api_key", None),
            "agent_provider": getattr(agent, "provider", None),
            "deleted": bool(getattr(agent, "deleted", False)),
            "updated_at": (
                updated_at.isoformat()
                if updated_at is not None and hasattr(updated_at, "isoformat")
                else ""
            ),
            "active_version_id": str(version_id or ""),
            "active_version_updated_at": (
                version_updated_at.isoformat()
                if version_updated_at is not None
                and hasattr(version_updated_at, "isoformat")
                else ""
            ),
            "provider_credentials": credential_rows,
            "metadata": getattr(provider, "metadata", None),
        }
    encoded = json.dumps(material, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _is_sync_health_in_backoff(provider, *, now: datetime | None = None) -> bool:
    health = _read_sync_health(provider)
    next_retry_raw = health.get("next_retry_at")
    if not isinstance(next_retry_raw, str) or not next_retry_raw:
        return False
    try:
        next_retry = datetime.fromisoformat(next_retry_raw)
    except ValueError:
        return False
    if next_retry.tzinfo is None:
        next_retry = next_retry.replace(tzinfo=UTC)
    current = now if now is not None else timezone.now()
    if current >= next_retry:
        return False
    stored_fp = health.get("credential_fingerprint")
    if isinstance(stored_fp, str) and stored_fp:
        current_fp = _credential_fingerprint(provider)
        if current_fp != stored_fp:

            def _clear(existing: dict[str, Any]) -> dict[str, Any]:
                return {
                    **existing,
                    "consecutive_failures": 0,
                    "next_retry_at": None,
                    "credential_fingerprint": current_fp,
                }

            persisted = _update_sync_health(provider.id, _clear)
            updated = persisted if persisted is not None else _clear(health)
            raw = provider.poll_state if isinstance(provider.poll_state, dict) else {}
            provider.poll_state = {**raw, "sync_health": updated}
            return False
    return True


def _record_provider_sync_error(
    provider, error_code: str, *, now: datetime | None = None
) -> dict[str, Any]:
    current = now if now is not None else timezone.now()
    fingerprint = _credential_fingerprint(provider)

    def _build_error(health: dict[str, Any]) -> dict[str, Any]:
        previous_failures = health.get("consecutive_failures")
        consecutive = (
            previous_failures if isinstance(previous_failures, int) else 0
        ) + 1
        next_retry_at: str | None = None
        if consecutive >= PROVIDER_ERROR_BACKOFF_THRESHOLD:
            exponent = min(
                consecutive - PROVIDER_ERROR_BACKOFF_THRESHOLD,
                RETELL_MAX_BACKOFF_EXPONENT,
            )
            delay = min(
                PROVIDER_ERROR_BACKOFF_BASE * (2**exponent),
                PROVIDER_ERROR_BACKOFF_MAX,
            )
            next_retry_at = (current + delay).isoformat()
        return {
            "status": "error",
            "last_error_code": error_code,
            "last_error_at": current.isoformat(),
            "last_success_at": health.get("last_success_at"),
            "consecutive_failures": consecutive,
            "next_retry_at": next_retry_at,
            "credential_fingerprint": fingerprint,
        }

    persisted = _update_sync_health(provider.id, _build_error)
    updated = (
        persisted
        if persisted is not None
        else _build_error(_read_sync_health(provider))
    )
    raw = provider.poll_state if isinstance(provider.poll_state, dict) else {}
    provider.poll_state = {**raw, "sync_health": updated}
    return updated


def _record_provider_sync_success(
    provider, *, now: datetime | None = None
) -> dict[str, Any]:
    current = now if now is not None else timezone.now()
    fingerprint = _credential_fingerprint(provider)

    def _build_success(_health: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "ok",
            "last_error_code": None,
            "last_error_at": None,
            "last_success_at": current.isoformat(),
            "consecutive_failures": 0,
            "next_retry_at": None,
            "credential_fingerprint": fingerprint,
        }

    persisted = _update_sync_health(provider.id, _build_success)
    updated = persisted if persisted is not None else _build_success({})
    raw = provider.poll_state if isinstance(provider.poll_state, dict) else {}
    provider.poll_state = {**raw, "sync_health": updated}
    return updated


def _advance_watermark(provider_id, new: datetime) -> int:  # monotonic
    n = ObservabilityProvider.all_objects.filter(
        Q(last_fetched_at__lt=new) | Q(last_fetched_at__isnull=True), id=provider_id
    ).update(last_fetched_at=new)
    if n == 0:
        logger.warning(
            "provider_watermark_write_skipped",
            provider_id=str(provider_id),
            attempted=new.isoformat(),
        )
    return n


def _repair_future_watermark(
    provider_id, now: datetime, new: datetime
) -> int:  # the single exception to monotonicity
    n = ObservabilityProvider.all_objects.filter(
        id=provider_id, last_fetched_at__gt=now
    ).update(last_fetched_at=new)
    if n:
        logger.warning(
            "provider_watermark_repaired",
            provider_id=str(provider_id),
            new=new.isoformat(),
        )
    return n


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(
        iso
    )  # values were written by .isoformat() on aware UTC datetimes


def _backoff_delay(total_failures: int) -> timedelta:
    return min(
        RETELL_BACKOFF_BASE
        * (2 ** min(total_failures - 1, RETELL_MAX_BACKOFF_EXPONENT)),
        RETELL_BACKOFF_MAX,
    )


def _backoff_counter(state) -> tuple[str, int]:
    if state.get("total_page_failures"):
        return "total_page_failures", state["total_page_failures"]
    # A bootstrap stall clears page_changed, but an unstable page can retain
    # an older bootstrap_stuck count. Prefer the active cause.
    if state.get("page_changed", 0) >= RETELL_MAX_FAILED_RUNS:
        cause = "page_changed"
    elif state.get("bootstrap_stuck"):
        cause = "bootstrap_stuck"
    else:
        cause = None
    if "total_page_failures" not in state and state.get("total_failures"):
        # Legacy checkpoints counted unstable pages and failed stores in one
        # total. It proves repeated failure, never which kind, so it stays
        # generic (even after a restart drops page_changed) until reset.
        known = state[cause] if cause else 0
        return "backoff_failures", max(known, state["total_failures"])
    if cause is None:
        return "total_page_failures", 0
    return cause, state[cause]


def _log_backoff(provider_id, state):
    counter, failed_runs = _backoff_counter(state)
    log = logger.error if failed_runs >= RETELL_MAX_FAILED_RUNS else logger.warning
    log(
        "retell_poll_backoff",
        provider_id=str(provider_id),
        until=state["backoff_until"],
        **{counter: failed_runs},
    )


def _hint_for(state) -> timedelta:
    return timedelta(
        seconds=state.get(
            "window_hint_seconds", int(RETELL_WINDOW_HINT_MAX.total_seconds())
        )
    )


_WINDOW_TYPES = {
    "start": (str, type(None)),  # None = bootstrap window
    "end": str,
    "opened_at_hint": bool,
    "narrowed": bool,
    "key": (str, type(None)),
    "skip": (int, type(None)),
    "pages_stored": int,
    "digests": list,
    "restarts": int,
    # v1.15 B1: how far into the CURRENT page this window has got, so a run
    # that stops mid-page resumes there instead of re-storing it.
    "progress": int,
    "page_digest": (str, type(None)),
    # [stored, malformed, export_failed, dropped_no_end, dropped_missing,
    # dropped_failed] for the current page, accumulated across runs
    "page_counts": list,
}
_PAGE_COUNT_SLOTS = 6


def _reset_page_progress(window) -> None:
    """v1.15 B1: the three page-progress keys only ever mean something about
    the page the window is pointing AT, so they are cleared together — on every
    cursor/offset advance, every restart, and every retry of the same page."""
    window["progress"] = 0
    window["page_digest"] = None
    window["page_counts"] = [0] * _PAGE_COUNT_SLOTS


def _valid_window(window) -> bool:
    if not isinstance(window, dict):
        return False
    try:
        if not all(isinstance(window[k], t) for k, t in _WINDOW_TYPES.items()):
            return False
        counts = window["page_counts"]
        # The only key whose type does not pin its shape, and the only one the
        # store loop indexes: a wrong-length list would raise on every run for
        # this provider for ever, where a discarded window just starts over.
        if len(counts) != _PAGE_COUNT_SLOTS or not all(
            isinstance(slot, int) for slot in counts
        ):
            return False
        # Same exposure: `progress` is a position in the listed page, so a
        # negative one would ask the fetcher to hydrate from behind the page's
        # end on every run until a human noticed.
        if window["progress"] < 0:
            return False
        if window["start"] is not None and _parse(window["start"]).tzinfo is None:
            return False  # bootstrap window: "start" is None, nothing to parse
        return _parse(window["end"]).tzinfo is not None
    except (KeyError, ValueError, TypeError):
        return False


def _new_window(
    start: datetime | None, end: datetime, *, opened_at_hint: bool, narrowed: bool
) -> dict:
    """F6/N6: the one place that builds a fresh window dict — bootstrap
    (``start=None``) and ordinary windows differ only in ``start``/``end``/
    ``opened_at_hint``; every other key is a shared, unconditional default."""
    return {
        "start": None if start is None else start.isoformat(),
        "end": end.isoformat(),
        "opened_at_hint": opened_at_hint,
        "narrowed": narrowed,
        "key": None,
        "skip": None,
        "pages_stored": 0,
        "digests": [],
        "restarts": 0,
        "progress": 0,
        "page_digest": None,
        "page_counts": [0] * _PAGE_COUNT_SLOTS,
    }


def _classify(counts) -> str:  # "ok" | "total" | "partial"
    """Verdict on a COMPLETE page, from its accumulated `page_counts`. It reads
    the window's slots rather than the last response because a page stored over
    several runs has its drops spread across all of them; the last response
    only covers the slice it hydrated."""
    stored, malformed, export_failed = counts[:3]
    problems = export_failed + counts[5]  # infra-shaped failures (retryable)
    if problems == 0:
        return "ok"  # malformed-only pages are "ok": permanent, counted, never retried
    if stored == 0 and problems >= malformed:
        return "total"  # nothing worked, mostly for infra reasons: wait with backoff
    return "partial"  # retry the same page up to RETELL_MAX_FAILED_RUNS, then abandon the problems


def _poll_retell_provider(
    provider, *, deadline: datetime | None = None
) -> StoreOutcome | None:
    # Every returned outcome is the CURRENT page's counts so far — one meaning
    # for the checkpoint and the completion paths, because the fan-out reads
    # only None (this run failed) versus not None.
    provider_id = provider.id
    now = timezone.now()
    run_started = now  # same call as `now`: F2's per-run budget is measured from here
    # F1: an activity-level deadline (threaded from the scheduled fan-out) caps
    # the run budget from outside; None (manual runs, direct callers) leaves
    # only the run budget in effect.
    run_deadline = run_started + RETELL_RUN_BUDGET
    if deadline is not None:
        run_deadline = min(run_deadline, deadline)
    end = now - RETELL_VISIBILITY_LAG
    state = _read_retell_state(provider)

    try:
        backoff_until = (
            _parse(state["backoff_until"])
            if isinstance(state.get("backoff_until"), str)
            else None
        )
    except ValueError:
        backoff_until = None
    if backoff_until is not None and backoff_until > now:
        _log_backoff(provider_id, state)
        provider.__dict__["_retell_backoff_skipped"] = True
        return StoreOutcome(0, 0, 0)

    if not state.get(
        "bootstrapped"
    ):  # first run under this code, whatever last_fetched_at says (D10)
        window = state.get("window")
        # v1.13 §7: a stale window is discarded when bootstrapped is falsy —
        # UNLESS it is itself a bootstrap window (start is None), which is
        # resumed rather than restarted from scratch.
        if not _valid_window(window) or window["start"] is not None:
            window = (
                None  # anything malformed, or a stale ordinary window, is discarded
            )
        if window is None:
            # A bootstrap window pages the same as an ordinary one, just with
            # "start": None; "end" is frozen here and reused by every later
            # page of this bootstrap, however many runs it takes.
            window = _new_window(None, end, opened_at_hint=False, narrowed=False)
            state["window"] = window
    else:
        wm = provider.last_fetched_at
        if wm is None:  # cannot happen after a successful bootstrap; treat like poison
            logger.warning("provider_watermark_missing", provider_id=str(provider_id))
            start = end - RETELL_FUTURE_WATERMARK_LOOKBACK
        elif wm > now:
            logger.warning("provider_watermark_in_future", provider_id=str(provider_id))
            start = end - RETELL_FUTURE_WATERMARK_LOOKBACK
            _repair_future_watermark(provider_id, now, start)
        else:
            start = wm

        window = state.get("window")
        if not _valid_window(window):
            window = None  # anything malformed is treated as "no window in progress"
        if window is None:
            if start >= end:
                return StoreOutcome(0, 0, 0)
            hint = _hint_for(state)
            opened_at_hint = (end - start) >= hint
            end = min(end, start + hint)  # a new window is never wider than the hint
            window = _new_window(
                start, end, opened_at_hint=opened_at_hint, narrowed=False
            )
            state["window"] = window

    bootstrap = window["start"] is None
    window_start = None if bootstrap else _parse(window["start"])
    window_end = _parse(window["end"])

    while True:
        # An old checkpoint with progress but no identity cannot safely resume.
        resumed = any(window[k] for k in ("key", "skip", "progress", "pages_stored"))
        expected = window.get("listing_id") or ("" if resumed else None)
        try:
            page = ObservabilityService.fetch_retell_page(
                provider,
                window_start,
                window_end,
                pagination_key=window["key"],
                skip=window["skip"],
                resume_from=window["progress"],
                resume_digest=window["page_digest"],
                deadline=run_deadline,
                expected_listing_id=expected,
            )
        except RetellCursorRejected as exc:
            return _restart_window(
                provider_id, state, cause=exc.cause, provider=provider
            )
        # Reaching Retell cleanly proves credentials and config are valid again.
        state.pop("last_terminal_error", None)
        if page.listing_id:
            window["listing_id"] = page.listing_id
        # An empty listing is a paging fault, not page instability: judge it
        # before the digest comparison so it is never scored as a mismatch. A
        # resumed first page has no completed page yet but does have progress;
        # it is just as much "already paging" as a completed one.
        if (
            (window["pages_stored"] > 0 or window["progress"] > 0)
            and page.has_more
            and page.digest is None
        ):
            return _restart_window(
                provider_id, state, cause="empty_page", provider=provider
            )
        # v1.15 B3: a resumed page that no longer hashes the same is a
        # different page — the fetcher already re-hydrated it from 0, so drop
        # the progress and re-store it (re-emits are idempotent: deterministic
        # trace ids, collector versions by receive time, usage metered once).
        page_changed = window["progress"] > 0 and page.digest != window["page_digest"]
        if page_changed:
            state["page_changed"] = state.get("page_changed", 0) + 1
            if state["page_changed"] >= RETELL_MAX_FAILED_RUNS:
                # A page that keeps coming back re-ordered, on a window whose
                # stores need more than one run, re-stores its prefix and
                # checkpoints again for ever: the cursor never moves, so the
                # frontier never ages into `retell_poll_behind` either and the
                # only signal is one warning a run. The count is per page (a
                # completed page clears it), so the third mismatch on one page
                # is treated like an outage — stop spinning the provider, and
                # say so where an operator is already listening.
                state["total_page_failures"] = 0
                state["total_failures"] = state.get("total_failures", 0) + 1
                state["backoff_until"] = (
                    timezone.now() + _backoff_delay(state["total_failures"])
                ).isoformat()
                logger.error(
                    "retell_page_unstable",
                    provider_id=str(provider_id),
                    page_changed=state["page_changed"],
                    backoff_until=state["backoff_until"],
                )
                _reset_page_progress(window)
                _write_retell_state(provider_id, state)
                return None
            logger.warning(
                "retell_page_changed",
                provider_id=str(provider_id),
                progress=window["progress"],
            )
            _reset_page_progress(window)
        if page.digest is not None and page.digest in window["digests"]:
            return _restart_window(
                provider_id, state, cause="page_repeated", provider=provider
            )
        if (
            not bootstrap
            and page.has_more
            and window["pages_stored"] + 1 >= RETELL_MAX_PAGES_PER_WINDOW
        ):  # a window that needs more than 50 pages is not being paged honestly: restart → narrow
            return _restart_window(
                provider_id, state, cause="page_cap", provider=provider
            )

        # v1.15 B5: store call by call so the deadline can be honoured INSIDE a
        # page. `counts` accumulates the page's whole fate in the window across
        # runs — the drops as well as the stores, because a resumed response
        # describes only the slice it hydrated, so drops decided before a
        # checkpoint are in no later response and a lossy page would otherwise
        # complete as "ok".
        counts = window["page_counts"]
        checkpoint = False
        recording_lookup_failed = False
        for index, call in zip(page.indices, page.calls, strict=True):
            try:
                o = process_and_store_logs([call], provider)
            except PIIScrubError as exc:
                # Nothing of this call was exported. It counts as a retryable
                # failure like a call the collector did not take: a partial page
                # is retried and then abandoned, but a page _classify reads as a
                # total failure (no call stored) backs off and is never abandoned.
                logger.warning(
                    "provider_pii_scrub_failed",
                    provider_id=str(provider_id),
                    error_type=type(exc).__name__,
                )
                o = StoreOutcome(0, 0, 1)
            except RecordingLookupUnavailable:
                # Whether this call's run keeps recordings is unknown. Nothing of
                # it was exported, and it is imported once the lookup works.
                logger.warning(
                    "provider_recording_lookup_failed", provider_id=str(provider_id)
                )
                recording_lookup_failed = True
                o = StoreOutcome(0, 0, 1)
            counts[0] += o.stored
            counts[1] += o.malformed
            counts[2] += o.export_failed
            window["progress"] = index + 1
            if timezone.now() >= run_deadline and index + 1 < page.listed:
                checkpoint = True
                break
        if not checkpoint:
            # Trailing drops are consumed too; a short `consumed` means
            # hydration itself stopped at the deadline (v1.15 A3).
            window["progress"] = page.consumed
            checkpoint = page.consumed < page.listed
        # The drops go in only now that `progress` is final, and only the ones
        # it covers: the next run re-lists from `progress` and the fetcher
        # decides the fate of every item after it again, so a drop counted here
        # while sitting past the checkpoint would be counted a second time then
        # — enough to read a merely lossy page as a total outage and back the
        # provider off for hours.
        for index, slot in page.drops:
            if index < window["progress"]:
                counts[slot] += 1
        if recording_lookup_failed:
            # Our own database could not answer, which says nothing about the
            # call: the page waits with backoff and is never abandoned. It starts
            # again from 0, also when the deadline ended this run mid-page, or
            # the next run would go on after the call that was not imported.
            _reset_page_progress(window)  # rebinds, so `counts` keeps the totals
            _on_total_failure(provider_id, state, counts)
            return None
        if checkpoint:
            if (
                window["progress"] == 0
                and window["page_digest"] is None
                and not page_changed
            ):
                # The deadline went during the list request: nothing hydrated,
                # nothing stored, no page identity to remember. A checkpoint
                # here would persist state and announce progress for a run that
                # learned nothing, and the next run starts from 0 regardless.
                # A mismatch IS something learned: its count must reach the
                # store, or an unstable page polled on a spent deadline could
                # never reach the backoff threshold.
                return StoreOutcome(0, 0, 0)
            # Whatever this response hydrated past `progress` is discarded with
            # it, so those detail requests are made again next run — at most one
            # page of Get Calls. Paying that keeps the checkpoint at the call the
            # deadline actually landed on, instead of storing on to `consumed`
            # and blowing the very bound the checkpoint exists to hold.
            window["page_digest"] = page.digest
            if not _write_retell_state(provider_id, state):
                return None
            logger.info(
                "retell_page_checkpointed",
                provider_id=str(provider_id),
                progress=window["progress"],
                listed=page.listed,
            )
            # A slow page is the one case where the frontier ages while the
            # cursor stands still, so the behind/stalled alarm must fire from
            # here too, not only on a cursor advance. Gated on the warn
            # threshold: a checkpoint forced by the shared activity deadline
            # can land on a frontier only a minute old, and that is not news.
            behind_now = timezone.now()
            if not bootstrap and (behind_now - window_end) > RETELL_BEHIND_WARN:
                _log_behind(provider_id, behind_now, window_end, window["pages_stored"])
            # no verdict, no cursor move: the same page resumes next run
            return StoreOutcome(*counts[:3])

        outcome = StoreOutcome(*counts[:3])
        _log_counts(
            provider_id,
            "bootstrap" if bootstrap else "window",
            window["pages_stored"],
            page,
            counts,
        )
        verdict = _classify(counts)
        if verdict == "total":
            # The whole page is retried next run, so its part-done progress and
            # its (all-failed) counts must go with it — kept, they would make
            # every later run re-classify the same stale totals and never
            # re-store a thing. Not spelled out in v1.15 B5, which only says
            # this for `partial`; the same reason applies here.
            _reset_page_progress(window)  # rebinds, so `counts` keeps the totals
            return _on_total_failure(provider_id, state, counts)
        state.pop("total_failures", None)
        state.pop("total_page_failures", None)
        state.pop("backoff_until", None)
        if verdict == "partial":
            state["failed_runs"] = state.get("failed_runs", 0) + 1
            if state["failed_runs"] < RETELL_MAX_FAILED_RUNS:
                _log_incomplete(provider_id, counts, state["failed_runs"])
                _reset_page_progress(window)  # v1.15 B5: the retry re-stores from 0
                _write_retell_state(provider_id, state)
                return None  # same page is retried next run (bootstrap: marker not set until it completes)
            logger.error(
                "retell_page_abandoned",
                provider_id=str(provider_id),
                abandoned=counts[2] + counts[5],
                failed_runs=state["failed_runs"],
            )
        state.pop("failed_runs", None)
        # The page is done, so whatever instability its resumes saw is behind
        # us: only repeated mismatches on one page say the listing is unusable.
        state.pop("page_changed", None)
        if outcome.stored == 0 and outcome.malformed > 0:
            logger.warning(
                "retell_page_all_malformed",
                provider_id=str(provider_id),
                malformed=outcome.malformed,
            )
        window["pages_stored"] += 1
        if page.digest is not None:
            window["digests"] = (window["digests"] + [page.digest])[
                -RETELL_DIGEST_HISTORY:
            ]

        # A page cap caught here (post-store) completes the bootstrap instead of
        # restarting it: unlike a windowed page_cap, this is not "paging isn't
        # working", just "that's enough calls for a first sync" (newest 1000).
        # v1.15 B5: measured on `pages_stored`, the CONTIGUOUS pages of one
        # attempt — a restart re-lists from page 1 and zeroes it with them, so
        # replayed pages can never spend the cap on history already covered.
        capped = (
            bootstrap
            and page.has_more
            and window["pages_stored"] >= RETELL_BOOTSTRAP_MAX_PAGES
        )
        if capped:
            logger.info(
                "retell_bootstrap_capped",
                provider_id=str(provider_id),
                pages_stored=window["pages_stored"],
            )

        # A page stored across several runs takes `has_more` and `next_key` from
        # whichever response completed it, never from the first: both are read
        # only here, once the page is done, and the cursor that follows the page
        # as Retell listed it last is the one that pages on from it correctly.
        if page.has_more and not capped:
            if window["skip"] is not None:
                window["skip"] += RETELL_LIST_PAGE_LIMIT
            else:
                window["key"] = page.next_key
            _reset_page_progress(window)  # the cursor moved: a new page starts at 0
            if not _write_retell_state(provider_id, state):
                return None
            if not bootstrap:  # the bootstrap frontier is frozen, not "behind"
                # F2/N2: a fresh clock reading, not the run-start `now` — a
                # multi-page run can span the RETELL_BEHIND_WARN threshold, and
                # window bounds (not lag reporting) are what must stay frozen.
                _log_behind(
                    provider_id, timezone.now(), window_end, window["pages_stored"]
                )
            # checkpointed: a run that dies here resumes from here, not from
            # the start. Still within the per-run wall-clock budget (and, when
            # given, the activity-level deadline): keep paging in this same
            # run instead of returning (v1.14 R1 M2; N1 F1).
            if timezone.now() < run_deadline:
                continue
            return outcome

        if bootstrap:
            if not _complete_bootstrap(provider_id, state, window_end):
                return None
            return outcome

        # Hint recovery. (1) Cursor paging just completed a multi-page window without a restart: cursors work, drop the cap entirely.
        # (2) Otherwise a streak of one-page windows opened at the hint (never narrowed) says the hint may be too small; one such window
        #     is not enough (the window right after a narrowing completes on page 1 by construction), a streak is. Any one-page window
        #     counts, whatever its size, so there is no dead band between "grow" and "narrow".
        if (
            window["pages_stored"] >= 2
            and not window["narrowed"]
            and window["restarts"] == 0
            and window["skip"] is None
        ):
            state.pop("window_hint_seconds", None)
            state.pop("one_page_streak", None)
        elif (
            window["opened_at_hint"]
            and not window["narrowed"]
            and window["pages_stored"] == 1
        ):
            state["one_page_streak"] = state.get("one_page_streak", 0) + 1
            if state["one_page_streak"] >= RETELL_WINDOW_GROW_AFTER:
                state["window_hint_seconds"] = int(
                    min(_hint_for(state) * 2, RETELL_WINDOW_HINT_MAX).total_seconds()
                )
                state["one_page_streak"] = 0
        else:
            state.pop("one_page_streak", None)
        state.pop(
            "window", None
        )  # the window is complete; the next run opens a new one from window_end
        if not _write_retell_state(provider_id, state):
            return None
        _advance_watermark(provider_id, window_end)
        # F2/N2: fresh clock here too, for the same reason as the in-loop check above.
        behind_now = timezone.now()
        if (
            (behind_now - window_end) > RETELL_BEHIND_WARN
        ):  # independent of has_more: a capped window that leaves the frontier old is also "behind"
            _log_behind(provider_id, behind_now, window_end, window["pages_stored"])
        return outcome


def _log_counts(provider_id, mode, pages_stored, page, counts):
    # Every number here is the COMPLETE page's, accumulated across however many
    # runs it took; the page argument is only for `has_more`.
    logger.info(
        "retell_poll_counts",
        provider_id=str(provider_id),
        mode=mode,
        pages_stored=pages_stored,
        stored=counts[0],
        malformed=counts[1],
        export_failed=counts[2],
        dropped_no_end=counts[3],
        dropped_missing=counts[4],
        dropped_failed=counts[5],
        has_more=page.has_more,
    )


def _log_watermark_age(
    provider_id, now, watermark, created_at, started_at, terminal_error=None
):
    if terminal_error:
        return
    baseline = created_at
    if isinstance(started_at, str):
        try:
            started = _parse(started_at)
        except ValueError:
            pass
        else:
            if timezone.is_aware(started) and created_at <= started <= now:
                baseline = started
    if now - baseline <= RETELL_BEHIND_ERROR:
        return
    age = now - (watermark or baseline)
    if age > RETELL_BEHIND_ERROR:
        logger.error(
            "retell_watermark_stale",
            provider_id=str(provider_id),
            age_seconds=int(age.total_seconds()),
            watermark_missing=watermark is None,
        )


def _log_behind(provider_id, now, window_end, pages_stored):
    age = int((now - window_end).total_seconds())
    if age > RETELL_BEHIND_ERROR.total_seconds():
        logger.error(
            "retell_poll_stalled",
            provider_id=str(provider_id),
            frontier_age_seconds=age,
            pages_stored=pages_stored,
        )
    else:
        logger.warning(
            "retell_poll_behind",
            provider_id=str(provider_id),
            frontier_age_seconds=age,
            pages_stored=pages_stored,
        )


def _log_incomplete(provider_id, counts, failed_runs):
    log = logger.error if failed_runs >= RETELL_MAX_FAILED_RUNS else logger.warning
    log(
        "retell_store_incomplete",
        provider_id=str(provider_id),
        stored=counts[0],
        export_failed=counts[2],
        dropped_failed=counts[5],
        malformed=counts[1],
        failed_runs=failed_runs,
    )


def _on_total_failure(
    provider_id, state, counts
) -> None:  # outage / misconfiguration: wait with backoff, never abandon
    counter, previous = _backoff_counter(state)
    state["total_failures"] = state.get("total_failures", 0) + 1
    state["backoff_until"] = (
        timezone.now() + _backoff_delay(state["total_failures"])
    ).isoformat()  # fresh clock: the page may have taken minutes
    if counter == "backoff_failures":
        # Keep the legacy streak generic until progress or a known cause resets it.
        _log_backoff(provider_id, state)
    else:
        failed_runs = previous + 1 if counter == "total_page_failures" else 1
        state["total_page_failures"] = failed_runs
        _log_incomplete(provider_id, counts, failed_runs)
    _write_retell_state(
        provider_id, state
    )  # a skipped write is logged by the helper; this run ends without progress either way
    return None


def _complete_bootstrap(provider_id, state, end: datetime) -> bool:
    """Finish a bootstrap: watermark repair/advance to ``end`` (the frozen
    first-run end), then replace state with just the marker — which is also
    what clears ``bootstrap_stuck``. v1.15 B6 leaves this with a single caller
    (the page loop, not has_more / capped): a bootstrap that cannot page is
    now retried behind a backoff, never completed without coverage. Returns
    whether the write succeeded.
    """
    if (
        _repair_future_watermark(provider_id, end, end) == 0
    ):  # any watermark later than the bootstrap end is invalid after a bootstrap
        _advance_watermark(provider_id, end)
    state.clear()
    state["bootstrapped"] = True  # nothing from an older layout survives the bootstrap
    return _write_retell_state(provider_id, state)


def _restart_window(provider_id, state, *, cause, provider=None) -> None:
    routine_restart = False
    window = state["window"]
    window["restarts"] += 1
    logger.warning(
        "retell_window_restarted",
        provider_id=str(provider_id),
        cause=cause,
        restarts=window["restarts"],
        pages_stored=window["pages_stored"],
    )
    window["key"] = None
    window.pop("listing_id", None)
    window["pages_stored"] = 0
    window["digests"] = []
    _reset_page_progress(window)  # v1.15 B1: a restart re-lists from page 1
    state.pop("page_changed", None)  # the page those mismatches belonged to is gone
    if window["restarts"] >= RETELL_MAX_WINDOW_RESTARTS:
        bootstrap = window["start"] is None
        width = None if bootstrap else _parse(window["end"]) - _parse(window["start"])
        if (
            not bootstrap and width > RETELL_MIN_WINDOW
        ):  # paging is not working: halve this window and remember the size for new windows
            routine_restart = True
            window_start = _parse(window["start"])
            new_end = window_start + width / 2
            window["end"] = new_end.isoformat()
            window["skip"] = None
            window["restarts"] = 0
            window["narrowed"] = True
            state["window_hint_seconds"] = max(1, int((width / 2).total_seconds()))
            state.pop("one_page_streak", None)
            logger.warning(
                "retell_window_narrowed",
                provider_id=str(provider_id),
                window_seconds=state["window_hint_seconds"],
            )
        elif (
            window["skip"] is None
        ):  # bootstrap, or ≤ 1 s and still > RETELL_LIST_PAGE_LIMIT calls: last resort, offset paging (D15)
            routine_restart = True
            window["skip"] = 0
            window["restarts"] = 0
            logger.error("retell_window_offset_mode", provider_id=str(provider_id))
        elif bootstrap:
            # v1.15 B6: a bootstrap whose offset fallback failed too must NOT
            # complete — that would advance the watermark past history it never
            # covered and exclude those calls from every later window. Keep the
            # window (frozen `end` and all), back off with escalation, and try
            # the whole attempt again in cursor mode when the backoff expires.
            state["total_page_failures"] = 0
            state["bootstrap_stuck"] = state.get("bootstrap_stuck", 0) + 1
            state["backoff_until"] = (
                timezone.now() + _backoff_delay(state["bootstrap_stuck"])
            ).isoformat()
            window["skip"] = None
            window["restarts"] = 0
            logger.error(
                "retell_bootstrap_stuck",
                provider_id=str(provider_id),
                stuck_runs=state["bootstrap_stuck"],
                backoff_until=state["backoff_until"],
            )
            _write_retell_state(provider_id, state)
            return None
        else:  # offset paging failed too: stall loudly, never advance
            logger.error("retell_window_stuck", provider_id=str(provider_id))
            window["skip"] = 0
            window["restarts"] = 0
    else:
        routine_restart = True
        window["skip"] = (
            0 if window["skip"] is not None else None
        )  # stay in the current mode, from its first page
    if routine_restart and provider is not None:
        provider.__dict__["_retell_window_restarted"] = True
    _write_retell_state(provider_id, state)
    return None


def _manual_retell_run(
    provider, *, start_time: datetime | None, end_time: datetime | None
) -> StoreOutcome | None:
    provider_id = provider.id
    if start_time is None:
        logger.error(
            "provider_manual_run_rejected",
            provider_id=str(provider_id),
            reason="start_time_required",
        )
        return None
    end = end_time or (timezone.now() - RETELL_VISIBILITY_LAG)
    if start_time >= end:
        logger.error(
            "provider_manual_run_rejected",
            provider_id=str(provider_id),
            reason="empty_range",
        )
        return None
    key, pages, calls, has_more, outcome = None, 0, 0, False, StoreOutcome(0, 0, 0)
    listing_id = None
    while pages < RETELL_MANUAL_RUN_MAX_PAGES:
        page = ObservabilityService.fetch_retell_page(
            provider,
            start_time,
            end,
            pagination_key=key,
            expected_listing_id=listing_id,
        )  # RetellCursorRejected propagates: the run fails
        listing_id = page.listing_id
        outcome = process_and_store_logs(page.calls, provider)
        # A manual run has no window to accumulate in: one response IS the
        # whole page, so its own drop counters are the page's.
        _log_counts(
            provider_id,
            "manual",
            pages,
            page,
            [
                outcome.stored,
                outcome.malformed,
                outcome.export_failed,
                page.dropped_no_end,
                page.dropped_missing,
                page.dropped_failed,
            ],
        )
        pages += 1
        calls += len(page.calls)
        has_more = page.has_more
        if not page.has_more:
            break
        key = page.next_key
    logger.info(
        "retell_manual_run_covered",
        provider_id=str(provider_id),
        pages=pages,
        calls=calls,
        has_more=has_more,
    )
    return outcome


_BOUNDED_FIRST_POLL_PROVIDERS = {
    ProviderChoices.BLAND,
    ProviderChoices.TWILIO,
    ProviderChoices.ELEVEN_LABS,
}


def _poll_other_provider(
    provider,
    *,
    start_time: datetime | None,
    end_time: datetime | None,
    deadline: datetime | None = None,
) -> StoreOutcome | None:
    provider_id = provider.id
    vapi = (
        ObservabilityService.resolve_vapi_configuration(provider)
        if provider.provider == ProviderChoices.VAPI
        else None
    )
    now = timezone.now()
    end = min(end_time or now, now)
    if provider.last_fetched_at is not None and provider.last_fetched_at > now:
        logger.warning("provider_watermark_in_future", provider_id=str(provider_id))
        _repair_future_watermark(
            provider_id, now, now - RETELL_FUTURE_WATERMARK_LOOKBACK
        )
        start = now - RETELL_FUTURE_WATERMARK_LOOKBACK
    elif start_time is not None:
        start = start_time
    elif provider.last_fetched_at is not None:
        start = provider.last_fetched_at
    elif provider.provider in _BOUNDED_FIRST_POLL_PROVIDERS:
        start = end - PULL_PROVIDER_FIRST_POLL_LOOKBACK
    else:
        start = None
    logger.info(
        "provider_log_fetch_started",
        provider_type=provider.provider,
        start_time=str(start) if start else None,
        end_time=str(end),
    )
    truncated: ProviderFetchTruncated | None = None
    try:
        logs = ObservabilityService.get_call_logs(
            provider=provider,
            start_time=start,
            end_time=end,
            vapi_configuration=vapi,
            deadline=deadline,
        )  # HTTPError propagates to fetch_logs_for_provider
    except ProviderFetchTruncated as cut:
        truncated = cut
        logs = cut.logs
    # Must run before process_and_store_logs: its own key check can reset the flag.
    if provider.__dict__.get("_last_key_validation_error"):
        # The listing was skipped: keep the watermark so the gap is fetched later.
        return None
    try:
        outcome = process_and_store_logs(
            logs, provider, api_key=vapi.api_key if vapi else None
        )
    except Exception as exc:
        logger.error(
            "provider_log_processing_failed",
            provider_type=provider.provider,
            logs_count=len(logs) if logs else 0,
            error_type=type(exc).__name__,
        )
        raise  # CHANGED from today: no advance and the run counts as failed (today it advanced before storing and reported success)
    if truncated is not None:
        if truncated.resume_at is not None:
            _advance_watermark(provider_id, truncated.resume_at)
        log_fn = logger.error if truncated.resume_at is None else logger.warning
        log_fn(
            "provider_poll_truncated",
            provider_id=str(provider_id),
            provider_type=provider.provider,
            reason=truncated.reason,
            logs_count=len(logs) if logs else 0,
            resume_at=(
                truncated.resume_at.isoformat()
                if truncated.resume_at is not None
                else None
            ),
        )
    else:
        _advance_watermark(
            provider_id, end
        )  # after the store (today it is before); not gated on the outcome counts
    logger.info(
        "Successfully fetched and stored logs for provider",
        provider_id=str(provider_id),
        provider_type=provider.provider,
        logs_count=len(logs) if logs else 0,
    )
    return outcome


def _create_observation_span(
    project, provider, normalized_data, metadata, provider_log_id=None
):
    """Build the conversation Trace + ObservationSpan in memory for a pulled call.

    CDC is off (CH25): the fi-collector export owns the CH ``spans``/``traces``
    write — there are no PG ``tracer_trace`` / ``tracer_observation_span`` tables.
    The trace id is deterministic (project id : provider : log id) so a re-poll
    upserts in place under the CH RMT sort keys (both include trace_id) instead
    of duplicating.
    """
    span_kwargs = {
        "id": uuid.uuid4(),
        "project": project,
        "name": f"{provider.provider.capitalize()} Call Log",
        "observation_type": "conversation",
        "start_time": normalized_data.get("start_time"),
        "end_time": normalized_data.get("end_time"),
        "input": normalized_data.get("input", {}),
        "output": normalized_data.get("output", {}),
        "metadata": metadata,
        "provider": provider.provider,
        "cost": normalized_data.get("cost"),
        "status": normalized_data.get("status"),
        "span_attributes": normalized_data.get("span_attributes", {}),
        "prompt_tokens": normalized_data.get("prompt_tokens"),
        "completion_tokens": normalized_data.get("completion_tokens"),
        "total_tokens": normalized_data.get("total_tokens"),
        "latency_ms": normalized_data.get("latency_ms"),
    }
    trace = Trace(
        id=_provider_collector_trace_id(project.id, provider.provider, provider_log_id),
        project=project,
        metadata=metadata,
    )
    return ObservationSpan(trace=trace, **span_kwargs)


_PROVIDER_SPAN_NS = uuid.UUID("4d61d4e2-7b3c-4a1e-9f02-2c6a5b8e1d70")
_REHOST_BILLING_NS = uuid.UUID("8de415d3-3146-47fa-b3d6-bf3c05421621")


def _rehost_billing_event_id(
    project_id: str | uuid.UUID,
    provider: str,
    call_id: str,
    artifact_type: str,
) -> str:
    """Stable billing ID for one project-scoped provider recording artifact.

    The namespace and Vapi input string intentionally match the prior Vapi-only
    helper, so already-issued Vapi event IDs remain stable across this refactor.
    """
    return str(
        uuid.uuid5(
            _REHOST_BILLING_NS,
            f"{project_id}:{provider}:{call_id}:{artifact_type}",
        )
    )


def _provider_collector_span_id(
    project_id: str | uuid.UUID, provider: str, provider_log_id: str
) -> str:
    """Deterministic id stable across re-polls so CH ``spans`` (ReplacingMergeTree) upserts in place.
    Keyed by ``project_id`` so a call shared across projects (one provider account, many
    projects) gets a distinct id per project — only the project-scoping convention matches
    deterministic_id.py; this natural key (``:``-joined, provider-call) is local to this module.
    """
    return uuid.uuid5(
        _PROVIDER_SPAN_NS, f"{str(project_id)}:{provider}:{provider_log_id}"
    ).hex[:16]


def _provider_collector_trace_id(
    project_id: str | uuid.UUID, provider: str, provider_log_id: str
) -> uuid.UUID:
    """Deterministic trace id stable across re-polls. The CH ``spans`` and ``traces`` RMT sort keys both include trace_id, so a random id per poll would duplicate; this keys both writes to the call.
    Keyed by ``project_id`` so the same provider call ingested into multiple projects yields a distinct trace per project.
    """
    return uuid.uuid5(
        _PROVIDER_SPAN_NS, f"trace:{str(project_id)}:{provider}:{provider_log_id}"
    )


# The collector stores these two as a pulled call's ``service_name`` and
# ``observation_type``, which follow the project in the ``spans`` sort key.
_PROVIDER_SERVICE_NAME = "fi-provider"
_PROVIDER_OBSERVATION_TYPE = "conversation"
# Trace ids bound to one read of the calls an earlier poll stored.
_STORED_CALLS_CHUNK = 500


def _stored_call_changes(
    project, provider: str, call_ids: list[str]
) -> tuple[set[str], dict[str, list[str]]]:
    """What people did to the traces of calls that an earlier poll stored.

    A call keeps one trace id on every poll, and each export outranks the rows
    already stored for it. So a call whose trace was deleted must not be sent
    again, and the tags saved on a trace must be sent along with it, because
    the collector writes the trace row whole. Returns the call ids whose trace
    is deleted, and the saved tag names by call id.

    A read that fails raises: the run then counts as failed and fetches the
    same calls again later, instead of bringing a deleted trace back.
    """
    from tracer.services import trace_tags
    from tracer.services.clickhouse.v2 import collector_tombstones

    if not call_ids or not collector_tombstones.clickhouse_reads_enabled():
        return set(), {}
    calls = {
        str(_provider_collector_trace_id(project.id, provider, call_id)): call_id
        for call_id in call_ids
    }
    trace_ids = list(calls)
    deleted: set[str] = set()
    tags: dict[str, list[str]] = {}
    for start in range(0, len(trace_ids), _STORED_CALLS_CHUNK):
        chunk = trace_ids[start : start + _STORED_CALLS_CHUNK]
        gone = collector_tombstones.deleted_trace_ids(
            project.id,
            chunk,
            observation_type=_PROVIDER_OBSERVATION_TYPE,
            service_name=_PROVIDER_SERVICE_NAME,
        )
        deleted.update(calls[trace_id] for trace_id in gone)
        kept = [trace_id for trace_id in chunk if trace_id not in gone]
        saved = trace_tags.collector_trace_tag_names(project.id, kept)
        tags.update({calls[trace_id]: names for trace_id, names in saved.items()})
    return deleted, tags


def _to_epoch_ns(value) -> int | None:
    """Coerce a datetime / epoch-seconds / epoch-ns value to epoch nanoseconds."""
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return int(value.timestamp() * 1e9)
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    # Heuristic: < 1e12 seconds, < 1e15 ms, else ns — normalize to ns.
    if v < 1e12:
        return int(v * 1e9)
    if v < 1e15:  # milliseconds
        return int(v * 1e6)
    return int(v)


def _export_provider_call_to_collector(
    span, provider: str, provider_log_id: str
) -> int:
    """Emit a pulled call's CONVERSATION span to the fi-collector, which writes it to CH ``spans``/``traces``.

    Returns the count `emit_spans_to_collector` acknowledged (0 on any early
    return or exception). Never raises.
    """
    try:
        from tracer.services.collector_ingest import (
            emit_spans_to_collector,
            provider_import_poll_enabled,
        )

        if not provider_import_poll_enabled():
            logger.info(
                "provider_collector_export_disabled",
                provider=provider,
            )
            return 0
        project = span.project
        organization_id = str(getattr(project, "organization_id", "") or "")
        if not organization_id:
            return 0
        # OTLP can't carry the nested raw_log dict; re-attach it as a JSON string below.
        attrs = {
            k: v for k, v in (span.span_attributes or {}).items() if k != "raw_log"
        }
        attrs["gen_ai.span.kind"] = "CONVERSATION"
        attrs["gen_ai.system"] = provider
        if span.input not in (None, "", [], {}):
            attrs["input.value"] = span.input
        if span.output not in (None, "", [], {}):
            attrs["output.value"] = span.output
        raw_log = (span.span_attributes or {}).get("raw_log") or {}
        if raw_log:
            attrs["raw_log"] = json.dumps(raw_log, default=str)
        # Stamp the normalized transcript (read path falls back to this).
        try:
            processed = ObservabilityService.process_raw_logs(
                raw_log, provider, span_attributes=span.span_attributes or {}
            )
            if processed.get("transcript"):
                attrs["fi.conversation.transcript"] = processed["transcript"]
        except Exception as exc:
            logger.warning(
                "provider_transcript_compute_failed",
                provider=provider,
                error_type=type(exc).__name__,
            )
        start_ns = _to_epoch_ns(span.start_time)
        span_dict = {
            "trace_id": span.trace.id.hex,
            "span_id": _provider_collector_span_id(
                project.id, provider, provider_log_id
            ),
            "parent_span_id": None,
            "parent_id": None,
            "name": span.name,
            "attributes": attrs,
        }
        if start_ns is not None:
            span_dict["start_time"] = start_ns
        end_ns = _to_epoch_ns(span.end_time)
        if end_ns is not None:
            span_dict["end_time"] = end_ns
        # Stamp OTLP status from call outcome so a failed call isn't recorded as completed (collector copies it into CH `spans.status`).
        _call_status = (
            str(attrs.get("call.status") or getattr(span, "status", "") or "")
            .strip()
            .lower()
        )
        if _call_status in (
            "error",
            "failed",
            "failure",
            "busy",
            "no-answer",
            "no_answer",
            "canceled",
            "cancelled",
        ):
            span_dict["status_code"] = "ERROR"

        resource_attributes = (
            {RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}
            if is_marked_span_attributes(attrs)
            else None
        )
        workspace_id = str(project.workspace_id) if project.workspace_id else None
        # Send with the project's own workspace key: the org's system key
        # can name another workspace, where the collector would file the
        # call under (or create) a project of the same name.
        if resource_attributes:
            return emit_spans_to_collector(
                [span_dict],
                project_name=project.name,
                project_type=project.trace_type,
                organization_id=organization_id,
                workspace_id=workspace_id,
                service_name=_PROVIDER_SERVICE_NAME,
                workspace_key=True,
                resource_attributes=resource_attributes,
            )
        return emit_spans_to_collector(
            [span_dict],
            project_name=project.name,
            project_type=project.trace_type,
            organization_id=organization_id,
            workspace_id=workspace_id,
            service_name=_PROVIDER_SERVICE_NAME,
            workspace_key=True,
        )
        # collectTrace is sole `traces` writer (derives it from this root span); no app-side mirror, a second row would never merge.
    except Exception as exc:
        logger.error(
            "provider_collector_export_failed",
            provider=provider,
            error_type=type(exc).__name__,
        )
        return 0


def flatten_provider_call_attributes(provider_key: str, payload: dict) -> dict:
    """Flat eval attributes for one provider call payload — the same shape the
    ingest pipeline stores on the span.

    Lets callers (e.g. the simulate call-detail drawer) render flat keys like
    ``call.duration`` / ``conversation.transcript.*`` / cost for non-VAPI
    providers instead of a single collapsed ``raw_log`` tree. VAPI is handled by
    its caller directly because it needs ``include_call_logs=False`` to skip a
    blocking log fetch. Returns ``{}`` for an unknown provider or on any
    normalizer error, so callers can fall back to raw_log.
    """
    normalizers = {
        ProviderChoices.RETELL.value: normalize_retell_data,
        ProviderChoices.ELEVEN_LABS.value: normalize_eleven_labs_data,
        ProviderChoices.BLAND.value: normalize_bland_data,
        ProviderChoices.TWILIO.value: normalize_twilio_data,
    }
    normalize_fn = normalizers.get(provider_key)
    if normalize_fn is None or not isinstance(payload, dict):
        return {}
    try:
        return normalize_fn(payload).get("span_attributes") or {}
    except Exception as exc:
        logger.warning(
            "flatten_provider_call_attributes_failed",
            provider=provider_key,
            error_type=type(exc).__name__,
        )
        return {}


# ---------------------------------------------------------------------------
# PII redaction of pulled calls. A project that turns redaction on gets the
# batch ingest path's scrubber (strict) on every value a pulled call exports.
# ---------------------------------------------------------------------------

# The batch ingest path's message for the same failure (scrub_pii_in_span_batch).
_PII_ENGINES_UNAVAILABLE = (
    "PII redaction is enabled, but its engines are unavailable. "
    "Rebuild the backend image with EXTRAS=pii."
)
# The scrubber's token for a phone number.
_PHONE_TOKEN = "<PHONE_NUMBER>"
# Span attributes that carry call content but that the scrubber's content-key
# rule skips (raw_log has its own step, _scrub_raw_log; ``metadata`` is
# scrubbed by ``scrub_span_attributes`` via ``_scrub_metadata`` so call links
# survive).
_VOICE_PII_KEYS = frozenset(
    {
        "provider_transcript",
        "call_logs",  # Vapi
        ConversationAttributes.PROVIDER_LOG_ISSUES,
    }
)
_VOICE_PII_KEY_SUFFIXES = (".function.arguments",)
# VapiRecordingService._normalise_call_log_entry cuts a call-log body to this.
_CALL_LOG_BODY_CHARS = 1024
# tracer.utils.retell cuts a provider-log issue message to this.
_PROVIDER_LOG_MESSAGE_CHARS = 200

_RawLogPath = tuple[str | int, ...]

# What a provider's raw call payload keeps through redaction: the paths that
# readers of the stored raw_log use to find, filter, cost, play and replay a
# call. Readers: voice_filter_expressions.py (call-id, status, call-type,
# ended-reason and cost filters), observability_providers.py _process_*_logs/_raw
# (call list and detail), replay_session.py (replay agent config),
# conversation_evidence.py (Retell dossier) and eval_playground_span_context.py
# (eval recording fields). Ids no reader uses are kept as ids. A URL is kept only
# at a provider-defined path that one of these readers takes it from; any other
# URL, such as one in customer data, is redacted like any other value. Phone
# numbers are masked (_RAW_LOG_PHONE_PATHS).
_VAPI_RAW_LOG_KEEP: tuple[_RawLogPath, ...] = (
    ("id",),  # call-id filter; detail call_id
    ("assistantId",),  # replay assistant_id; detail assistant_id
    ("assistant", "id"),  # replay assistant_id fallback
    ("assistant", "model", "model"),  # replay model
    ("workflowId",),
    ("squadId",),
    ("customerId",),
    ("phoneNumberId",),
    ("status",),  # status filter; detail status
    ("type",),  # call-type filter; replay inbound; detail call_type
    ("endedReason",),  # ended-reason filter; detail ended_reason
    ("createdAt",),  # detail created_at and duration
    ("startedAt",),  # detail started_at and duration
    ("endedAt",),  # detail ended_at and duration
    ("updatedAt",),
    ("cost",),  # cost filter; detail cost_cents
    ("costBreakdown",),  # detail cost_breakdown
    ("costs",),  # replay model fallback
    ("phoneCallProvider",),  # replay provider
    # The tenant's own line, not the caller's: replay writes it to the agent
    # definition's contact number, and the detail shows it as the agent phone.
    # Only the two fields they read; the rest of the object is scrubbed.
    ("phoneNumber", "id"),
    ("phoneNumber", "number"),
    ("phoneNumber", "twilioPhoneNumber"),
    # Recordings: detail recording_url (_process_vapi_logs); eval recording_url
    # (eval_playground_span_context.py).
    ("artifact", "recording", "mono", "combinedUrl"),
    ("recordingUrl",),
    # Stereo recordings: detail stereo_recording_url (_process_vapi_logs); eval
    # stereo_recording_url (eval_playground_span_context.py).
    ("artifact", "recording", "stereoUrl"),
    ("artifact", "stereoRecordingUrl"),  # _process_vapi_logs
    ("stereoRecordingUrl",),  # eval_playground_span_context.py
)
_RETELL_RAW_LOG_KEEP: tuple[_RawLogPath, ...] = (
    ("call_id",),  # call-id filter; detail call_id
    ("agent_id",),  # detail assistant_id; dossier agent
    ("agent_version",),  # dossier agent
    ("call_status",),  # status filter; detail status; dossier
    ("direction",),  # call-type filter; detail call_type; dossier
    ("disconnection_reason",),  # ended-reason filter; detail; dossier
    ("start_timestamp",),  # detail started_at
    ("end_timestamp",),  # detail ended_at
    ("duration_ms",),  # detail duration; dossier
    ("call_cost",),  # cost filter (combined_cost); detail cost_breakdown
    # Detail recording_url (_process_retell_logs); eval recording_url
    # (eval_playground_span_context.py).
    ("recording_url",),
    ("recording_multi_channel_url",),  # detail stereo_recording_url
)
_ELEVEN_LABS_RAW_LOG_KEEP: tuple[_RawLogPath, ...] = (
    ("conversation_id",),  # call-id filter; detail call_id
    ("agent_id",),  # detail call_metadata
    ("status",),  # status filter; detail status
    ("metadata", "start_time_unix_secs"),  # detail started_at
    ("metadata", "call_duration_secs"),  # detail duration
    ("metadata", "cost"),  # cost filter; detail cost_cents
)
_BLAND_RAW_LOG_KEEP: tuple[_RawLogPath, ...] = (
    ("call_id",),  # call-id filter; detail call_id
    ("c_id",),
    ("status",),  # status filter; detail status
    ("created_at",),  # detail created_at
    ("started_at",),  # detail started_at
    ("end_at",),
    ("call_length",),  # detail duration
    ("price",),  # cost filter; detail cost_cents
    # Detail recording_url (_process_bland_raw); eval recording_url
    # (eval_playground_span_context.py).
    ("recording_url",),
)
_TWILIO_RAW_LOG_KEEP: tuple[_RawLogPath, ...] = (
    ("sid",),  # call-id filter; detail call_id
    ("status",),  # status filter; detail status
    ("direction",),  # detail call_metadata
    ("start_time",),  # detail started_at
    ("end_time",),
    ("date_created",),  # detail created_at
    ("date_updated",),
    ("duration",),  # detail duration
    ("price",),  # cost filter; detail cost_cents
    ("price_unit",),
)
_RAW_LOG_KEEP: dict[str, tuple[_RawLogPath, ...]] = {
    ProviderChoices.VAPI.value: _VAPI_RAW_LOG_KEEP,
    ProviderChoices.RETELL.value: _RETELL_RAW_LOG_KEEP,
    ProviderChoices.ELEVEN_LABS.value: _ELEVEN_LABS_RAW_LOG_KEEP,
    ProviderChoices.BLAND.value: _BLAND_RAW_LOG_KEEP,
    ProviderChoices.TWILIO.value: _TWILIO_RAW_LOG_KEEP,
}
# The caller's number in a provider's raw call payload, always masked: the
# scrubber may not recognise a bare number. A simulator number is kept, as the
# Voice list's "exclude simulator calls" filter matches Vapi customer.number and
# Retell from_number against SIMULATOR_PHONE_NUMBERS.
_RAW_LOG_PHONE_PATHS: dict[str, tuple[_RawLogPath, ...]] = {
    ProviderChoices.VAPI.value: (("customer", "number"),),
    ProviderChoices.RETELL.value: (("from_number",), ("to_number",)),
    ProviderChoices.BLAND.value: (("to",), ("from",)),
    ProviderChoices.TWILIO.value: (("to",), ("from",)),
}
# What a keypad press (Retell ``role: dtmf``) holds in place of its digit.
_DTMF_TOKEN = "<DTMF>"
_MISSING = object()


class _PulledCallScrubFailed(PIIScrubError):
    """An unexpected error while redacting one pulled call. A retry would fail
    the same way, so only that call is skipped; the message carries no value."""

    def __init__(self, error_type: str) -> None:
        super().__init__(
            f"PII redaction failed ({error_type}); the value is not stored."
        )
        self.error_type = error_type


def _pii_redaction_enabled(project) -> bool:
    """Whether the pulled calls of *project* are redacted before export.

    On when the project's own flag says so, or when the lookup the batch ingest
    path uses says so. A lookup that fails, including its cache, redacts.
    """
    metadata = project.metadata
    if metadata is not None and not isinstance(metadata, dict):
        return True  # the flag cannot be read: redact
    if metadata and metadata.get("pii_redaction_enabled"):
        return True
    try:
        # The project's name in its workspace, of any trace type. A project
        # without a workspace is read among the other projects without one.
        enabled = get_pii_settings_for_projects(
            {(project.name, project.trace_type)},
            str(project.organization_id),
            project_workspace(project),
        )
    except Exception as exc:  # noqa: BLE001 - any lookup failure redacts
        logger.warning(
            "provider_pii_settings_lookup_failed", error_type=type(exc).__name__
        )
        return True
    return enabled.get(project.name, True) is True


def _masked_phone(number: str) -> str:
    return (
        number
        if number in all_simulator_phone_numbers(SIMULATOR_PHONE_NUMBERS)
        else _PHONE_TOKEN
    )


def _path_value(tree, path: _RawLogPath):
    node = tree
    for key in path:
        if isinstance(key, str) and isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(key, int) and isinstance(node, list) and key < len(node):
            node = node[key]
        else:
            return _MISSING
    return node


def _set_path(tree, path: _RawLogPath, value) -> None:
    parent = _path_value(tree, path[:-1])
    key = path[-1]
    if isinstance(key, str) and isinstance(parent, dict):
        parent[key] = value
    elif isinstance(key, int) and isinstance(parent, list) and key < len(parent):
        parent[key] = value


def _mask_keypad_digits(node) -> None:
    """Mask the digit of every keypad press (Retell ``role: dtmf``), keeping its
    role and time.

    Each press is its own item holding one digit, so a card or phone number
    typed on the keypad would never be recognised digit by digit.
    """
    if isinstance(node, dict):
        if node.get("role") == "dtmf" and "digit" in node:
            node["digit"] = _DTMF_TOKEN
        for value in node.values():
            _mask_keypad_digits(value)
    elif isinstance(node, list):
        for item in node:
            _mask_keypad_digits(item)


def _blank_words(node) -> None:
    """Blank the text of word-timing items (Retell ``words``), keeping start/end.

    Each word is scanned alone, so a number spoken across several words would
    never be recognised; the readers use only the timings.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "words" and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and "word" in item:
                        item["word"] = ""
            else:
                _blank_words(value)
    elif isinstance(node, list):
        for item in node:
            _blank_words(item)


def _mask_numbers(node, numbers: frozenset[str]):
    """*node* with every string value equal to one of *numbers* masked."""
    if isinstance(node, str):
        return _PHONE_TOKEN if node in numbers else node
    if isinstance(node, dict):
        return {key: _mask_numbers(value, numbers) for key, value in node.items()}
    if isinstance(node, list):
        return [_mask_numbers(item, numbers) for item in node]
    return node


def _scrub_raw_log(raw_log, provider: str):
    """A redacted copy of a provider's raw call payload; *raw_log* is the
    caller's own object and is left as it is."""
    if not isinstance(raw_log, dict):
        return scrub_pii_in_value(raw_log, strict=True)
    work = copy.deepcopy(raw_log)
    restore: list[tuple[_RawLogPath, object]] = []
    for path in _RAW_LOG_KEEP.get(provider, ()):
        value = _path_value(work, path)
        if value is not _MISSING:
            restore.append((path, copy.deepcopy(value)))
    numbers: set[str] = set()
    for path in _RAW_LOG_PHONE_PATHS.get(provider, ()):
        number = _path_value(work, path)
        if isinstance(number, str) and number:
            _set_path(work, path, _PHONE_TOKEN)
            restore.append((path, _masked_phone(number)))
            if number not in all_simulator_phone_numbers(SIMULATOR_PHONE_NUMBERS):
                numbers.add(number)
    if numbers:
        # Other copies of the same numbers (dynamic variables, variable values)
        # are masked too, as the scrubber may not recognise a bare number.
        work = _mask_numbers(work, frozenset(numbers))
    _blank_words(work)
    _mask_keypad_digits(work)
    scrubbed = scrub_pii_in_value(work, strict=True)
    for path, value in restore:
        _set_path(scrubbed, path, value)
    return scrubbed


_CALL_LOG_KEPT_FIELDS = ("id", "logged_at", "level", "severity_text", "category")
_CALL_LOG_PAYLOAD_KEPT_FIELDS = ("level", "severityText", "timestamp", "time")


def _masked_keypad_call_logs(entries: list) -> list:
    """The Vapi call log with every keypad event masked whole.

    Vapi logs one keypad event (``call.dtmfReceived`` / ``call.dtmfSent``) per
    key, so the scrubber, which reads each entry alone, would let a number typed
    on the keypad through in order. Any entry that mentions DTMF keeps only its
    id, time, level and category; its body is the keypad token. Matching on the
    text of the entry can only mask more than the keypad events, never less.
    """
    masked = []
    for entry in entries:
        text = json.dumps(entry, default=str) if isinstance(entry, dict) else ""
        if "dtmf" not in text.lower():
            masked.append(entry)
            continue
        payload = entry.get("payload")
        kept_payload = {
            key: payload[key]
            for key in _CALL_LOG_PAYLOAD_KEPT_FIELDS
            if isinstance(payload, dict) and key in payload
        }
        kept_payload["body"] = _DTMF_TOKEN
        kept = {key: entry[key] for key in _CALL_LOG_KEPT_FIELDS if key in entry}
        kept.update({"body": _DTMF_TOKEN, "attributes": {}, "payload": kept_payload})
        masked.append(kept)
    return masked


# Vapi adds the keys pressed to the conversation as "User's Keypad Entry: 1234",
# one message per pause, so a number typed in groups reaches the scrubber as
# short runs it cannot recognise. Everything after the marker, up to the end
# of the line or of an embedded JSON string, is masked.
_KEYPAD_ENTRY = re.compile(r'(keypad entry:[ \t]*)[^\n"\\]*', re.IGNORECASE)


def _masked_keypad_entries(value):
    """*value* with the keys of every keypad entry message masked."""
    if isinstance(value, str):
        return _KEYPAD_ENTRY.sub(lambda match: match.group(1) + _DTMF_TOKEN, value)
    if isinstance(value, dict):
        return {key: _masked_keypad_entries(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked_keypad_entries(item) for item in value]
    return value


def _rebuild_call_log_bodies(entries: list) -> None:
    """Re-cut each Vapi call-log ``body`` from its scrubbed ``payload`` body, so
    no fragment the first cut split (and the scrubber could not recognise)
    survives."""
    for entry in entries:
        if not isinstance(entry, dict) or "body" not in entry:
            continue
        payload = entry.get("payload")
        body = payload.get("body") if isinstance(payload, dict) else None
        entry["body"] = str(body or "")[:_CALL_LOG_BODY_CHARS]


def scrub_call_logs(value: object) -> object:
    """Scrub Vapi ``call_logs`` entries with the pulled-call redaction rules.

    Masks DTMF keypad events whole, redacts remaining text strictly, re-cuts
    each entry's ``body`` from its scrubbed ``payload`` body so no split PII
    fragment survives, and masks keypad-entry text markers.
    """
    if isinstance(value, list):
        masked = _masked_keypad_call_logs(value)
        scrubbed = scrub_pii_in_value(masked, strict=True)
        if isinstance(scrubbed, list):
            _rebuild_call_log_bodies(scrubbed)
        return _masked_keypad_entries(scrubbed)
    return _masked_keypad_entries(scrub_pii_in_value(value, strict=True))


def _rebuilt_provider_log_issues(issues_json, messages) -> str:
    """The Retell provider-log issues with each message cut again from its
    whole message, scrubbed, so no fragment the first cut split (and the
    scrubber could not recognise) survives. *issues_json* is the normaliser's
    own value: ``at`` is a number and ``level`` is "warn" or "error"."""
    issues = json.loads(issues_json)
    if (
        not isinstance(messages, list)
        or not isinstance(issues, list)
        or len(issues) != len(messages)
        or not all(isinstance(issue, dict) for issue in issues)
    ):
        # Not the issues the messages were read with: export none of them
        # rather than text that may hold a split value.
        raise ValueError("provider log issues do not match their messages")
    rebuilt: list[dict[str, object]] = []
    for issue, message in zip(issues, messages, strict=True):
        scrubbed = str(scrub_pii_in_value(str(message), strict=True))
        rebuilt.append(
            {
                "at": issue.get("at"),
                "level": issue.get("level"),
                "message": scrubbed[:_PROVIDER_LOG_MESSAGE_CHARS],
            }
        )
    return json.dumps(rebuilt)


def _raw_log_paths_kept_hidden(provider: str) -> frozenset[_RawLogPath]:
    """The paths of a raw call payload the ``hide_io`` mode keeps: those its
    readers find, filter, cost and replay a call by, and the phone numbers, which
    the scrub then masks. The recordings are the call's content."""
    paths = _RAW_LOG_KEEP.get(provider, ()) + _RAW_LOG_PHONE_PATHS.get(provider, ())
    return frozenset(
        path
        for path in paths
        if not any("recording" in str(part).lower() for part in path)
    )


def _hide_pulled_call_io(normalized_data: dict, provider: str) -> None:
    """Hide, in place, the content of one normalised call of a project in the
    ``hide_io`` mode; what is left is then scrubbed."""
    attrs = normalized_data.get("span_attributes")
    if attrs:
        hidden = hide_io_in_attributes(attrs)
        if "raw_log" in attrs:
            hidden["raw_log"] = hide_io_in_raw_log(
                attrs["raw_log"], _raw_log_paths_kept_hidden(provider)
            )
        normalized_data["span_attributes"] = hidden
    # The scrub cuts the provider log's issues again from their whole messages.
    messages = normalized_data.get(PROVIDER_LOG_ISSUE_MESSAGES)
    if isinstance(messages, list):
        normalized_data[PROVIDER_LOG_ISSUE_MESSAGES] = [HIDDEN_IO] * len(messages)
    for key in ("input", "output"):
        if key in normalized_data:
            normalized_data[key] = hide_io_value(normalized_data[key])


def _scrub_pulled_call(
    normalized_data: dict, provider: str, *, hide_io: bool = False
) -> None:
    """Redact one normalised call in place, before its span is built. With
    *hide_io*, its content is hidden first.

    Raises ``PIIScrubError``: the scrubber's own for a failure a retry may
    clear, ``_PulledCallScrubFailed`` for anything else. Neither carries a value.
    """
    try:
        if hide_io:
            _hide_pulled_call_io(normalized_data, provider)
        # Whole provider-log messages (Retell): read here, never exported.
        issue_messages = normalized_data.pop(PROVIDER_LOG_ISSUE_MESSAGES, None)
        attrs = normalized_data.get("span_attributes")
        if attrs:
            issues_key = ConversationAttributes.PROVIDER_LOG_ISSUES
            issues_json = attrs.get(issues_key)
            # The batch path's rule. It returns a new dict; the steps below
            # work on that one.
            attrs = scrub_span_attributes(attrs, strict=True)
            for key, value in list(attrs.items()):
                if key == "raw_log":
                    attrs[key] = _scrub_raw_log(value, provider)
                elif key == "call_logs":
                    attrs[key] = scrub_call_logs(value)
                elif key in _VOICE_PII_KEYS or key.endswith(_VOICE_PII_KEY_SUFFIXES):
                    attrs[key] = scrub_pii_in_value(value, strict=True)
            if issue_messages is not None and issues_json is not None:
                attrs[issues_key] = _rebuilt_provider_log_issues(
                    issues_json, issue_messages
                )
            phone = attrs.get(CallAttributes.PARTICIPANT_PHONE_NUMBER)
            if isinstance(phone, str) and phone:
                attrs[CallAttributes.PARTICIPANT_PHONE_NUMBER] = _masked_phone(phone)
            normalized_data["span_attributes"] = _masked_keypad_entries(attrs)
        for key in ("input", "output"):
            value = normalized_data.get(key)
            if value not in (None, "", [], {}):
                normalized_data[key] = _masked_keypad_entries(
                    scrub_pii_in_value(value, strict=True)
                )
    except PIIScrubError:
        raise
    except Exception as exc:  # noqa: BLE001 - a call that fails stays unexported
        raise _PulledCallScrubFailed(type(exc).__name__) from None


def _extract_candidate_provider_call_ids(logs: list) -> list[str]:
    """Collect distinct provider call identifiers from a raw provider poll batch."""
    ids: list[str] = []
    for log in logs:
        if not isinstance(log, dict):
            continue
        for key in ("id", "call_id", "c_id", "conversation_id", "sid"):
            raw = log.get(key)
            if isinstance(raw, str) and raw.strip():
                ids.append(raw.strip())
    return list(dict.fromkeys(ids))


def _lookup_simulated_call_executions(project, logs: list) -> dict[str, str] | None:
    """Return ``{provider_call_id: call_execution_id}`` for simulated calls in one
    query, or None when that query fails: which run a call belongs to is unknown."""
    if getattr(getattr(project, "_state", None), "adding", False):
        return {}
    organization_id = str(getattr(project, "organization_id", "") or "")
    candidate_ids = _extract_candidate_provider_call_ids(logs)
    if not organization_id or not candidate_ids:
        return {}
    try:
        org_uuid = uuid.UUID(organization_id)
    except (ValueError, TypeError, AttributeError):
        return {}
    try:
        from simulate.models.test_execution import CallExecution

        rows = (
            CallExecution.objects.filter(
                test_execution__run_test__organization_id=org_uuid,
            )
            .filter(
                Q(customer_call_id__in=candidate_ids)
                | Q(service_provider_call_id__in=candidate_ids)
            )
            .values_list("id", "customer_call_id", "service_provider_call_id")
        )
        matched: dict[str, str] = {}
        for exec_id, customer_call_id, service_provider_call_id in rows:
            exec_id_str = str(exec_id)
            if customer_call_id:
                matched[str(customer_call_id)] = exec_id_str
            if service_provider_call_id:
                matched[str(service_provider_call_id)] = exec_id_str
        return matched
    except DatabaseError as exc:
        logger.warning(
            "provider_call_execution_lookup_failed",
            organization_id=organization_id,
            error_type=type(exc).__name__,
        )
        return None


def _pulled_simulation_keeps_recordings(
    matched_call_exec_id: Any,
    organization_id: str | None,
    memo: dict[Any, Any] | None = None,
) -> bool:
    """Whether a pulled simulation call is stored with its recordings.

    Only a call matched to a run that keeps none is stored without them. A call
    not matched yet (an inbound phone test may never be) names no run that asked
    for that, and a finished call is not fetched again: it is stored whole, and
    the reads decide what they show.

    A lookup that fails raises ``RecordingLookupUnavailable``: the poll then
    fetches the same calls again later, with their recordings.
    """
    if not matched_call_exec_id:
        return True
    if not organization_id:
        return False

    from simulate.utils.recording_visibility import linked_call_recordings_kept

    with recording_lookups():
        return bool(
            linked_call_recordings_kept(matched_call_exec_id, organization_id, memo)
        )


def _withhold_pulled_simulation_recordings(normalized_data: dict[str, Any]) -> None:
    """Strip recording URLs and inline audio data URIs from a pulled simulation
    call whose run keeps no recordings, in place."""
    from simulate.utils.recording_visibility import (
        EVERY_URL_KEYS,
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )

    preserved_id = normalized_data.get("id")
    withhold_span_payload(
        normalized_data,
        urls=EVERY_URL_KEYS | recording_urls_in(normalized_data),
    )
    withhold_every_url(normalized_data)
    if preserved_id is not None:
        normalized_data["id"] = preserved_id
    if "rehost_uploads" in normalized_data:
        normalized_data["rehost_uploads"] = {}


# Their recordings are copied to our storage since the pricing update; before
# it, a call kept the provider's own link.
_RECORDINGS_COPIED_SINCE_PRICING_UPDATE = frozenset(
    {ProviderChoices.ELEVEN_LABS, ProviderChoices.TWILIO}
)


def _recording_copy_is_metered(provider: ObservabilityProvider) -> bool:
    """False for a connection that never paid for recording storage: it gets
    the copies without a charge. Every other connection pays for the bytes.

    A database that cannot tell the connection's age does not stop the poll;
    that copy is free, as the connection may be an old one."""
    if provider.provider not in _RECORDINGS_COPIED_SINCE_PRICING_UPDATE:
        return True
    try:
        return not existed_before_pricing_update(provider.created_at)
    except DatabaseFailure as exc:
        logger.warning(
            "provider_connection_age_unread",
            provider_type=provider.provider,
            error_type=type(exc).__name__,
        )
        return False


def process_and_store_logs(
    logs: list,
    provider: ObservabilityProvider,
    *,
    api_key: str | None = None,
) -> StoreOutcome:
    """
    Processes raw log data and stores it as ObservationSpan objects.

    For Vapi providers, ``api_key`` is threaded through to
    :func:`normalize_vapi_data` so the call-log download can use the
    authenticated endpoint. Without a listing key, resolve this connection only.
    """
    project = provider.project

    if provider.provider == ProviderChoices.VAPI:
        if api_key is None:
            api_key = ObservabilityService.resolve_vapi_configuration(provider).api_key
        if not api_key.strip():
            raise ValueError("Vapi API key is not configured")
    elif api_key is None and provider.provider in (
        ProviderChoices.ELEVEN_LABS,
        ProviderChoices.TWILIO,
    ):
        provider_label = (
            "ElevenLabs"
            if provider.provider == ProviderChoices.ELEVEN_LABS
            else "Twilio"
        )
        agent = ObservabilityService._get_agent_definition(provider)
        api_key = ObservabilityService._validate_agent_api_key(
            agent, provider, provider_label
        )

    raw_org_id = getattr(project, "organization_id", None)
    if not raw_org_id:
        raw_org_id = getattr(provider, "organization_id", None)
    mirror_organization_id = str(raw_org_id) if raw_org_id else None

    normalization_functions: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        ProviderChoices.VAPI: lambda log: normalize_vapi_data(
            log,
            api_key=api_key,
            project_id=str(project.id),
            organization_id=mirror_organization_id,
        ),
        ProviderChoices.RETELL: lambda log: normalize_retell_data(
            log, project_id=str(project.id)
        ),
        ProviderChoices.ELEVEN_LABS: lambda log: normalize_eleven_labs_data(
            log, project_id=str(project.id), api_key=api_key
        ),
        ProviderChoices.BLAND: lambda log: normalize_bland_data(
            log, project_id=str(project.id)
        ),
        ProviderChoices.TWILIO: lambda log: normalize_twilio_data(
            log, project_id=str(project.id), api_key=api_key
        ),
    }

    if provider.provider not in normalization_functions:
        return StoreOutcome(0, 0, 0)

    normalize_fn = normalization_functions[provider.provider]

    if not isinstance(logs, (list, tuple)):
        logger.error(
            "process_and_store_logs: logs is NOT a list/tuple",
            logs_type=type(logs).__name__,
        )
        return StoreOutcome(0, 0, 0)

    # Decided once, before any normaliser runs: without its engines a redacting
    # project stores nothing, so nothing is rehosted or fetched for it either.
    redact = bool(logs) and _pii_redaction_enabled(project)
    if redact and not pii_scrubber._ensure_engines():
        raise PIIScrubError(_PII_ENGINES_UNAVAILABLE)
    hide_io = redact and project_ingest_hides_io(project)

    # Read before any normaliser runs, so nothing of a deleted call (its
    # recording included) is fetched or stored again.
    deleted_calls, saved_tags = _stored_call_changes(
        project, provider.provider, _extract_candidate_provider_call_ids(list(logs))
    )
    if deleted_calls:
        logs = [
            log
            for log in logs
            if deleted_calls.isdisjoint(_extract_candidate_provider_call_ids([log]))
        ]
        logger.info(
            "provider_deleted_calls_not_stored_again",
            provider_type=provider.provider,
            n_calls=len(deleted_calls),
        )

    stored = 0
    malformed = 0
    export_failed = 0
    sim_call_executions = _lookup_simulated_call_executions(project, list(logs))
    recording_memo: dict[Any, Any] = {}

    for log in logs:
        provider_log_id = None
        try:
            normalized_data = normalize_fn(log)
            provider_log_id = normalized_data.get("id")
        except Exception as exc:
            logger.error(
                "provider_log_normalization_failed",
                provider_type=provider.provider,
                error_type=type(exc).__name__,
            )
            malformed += 1
            continue

        if not provider_log_id:
            logger.error(
                "provider_log_id_missing",
                provider_type=provider.provider,
            )
            malformed += 1
            continue

        # Classify simulation calls BEFORE PII redaction so phone numbers,
        # provider metadata, and CallExecution IDs are inspected intact.
        raw_log_for_sim = (
            log
            if isinstance(log, dict)
            else (normalized_data.get("span_attributes") or {}).get("raw_log")
        )
        is_simulated, matched_call_exec_id = classify_provider_call_simulation(
            raw_log_for_sim,
            provider.provider,
            matched_call_execution_id=(sim_call_executions or {}).get(
                str(provider_log_id)
            ),
            simulator_phones=SIMULATOR_PHONE_NUMBERS,
        )
        if is_simulated and sim_call_executions is None:
            # Its run may keep no recordings: the poll fetches it again later.
            raise RecordingLookupUnavailable("call execution lookup unavailable")

        if redact:
            try:
                _scrub_pulled_call(normalized_data, provider.provider, hide_io=hide_io)
            except _PulledCallScrubFailed as exc:
                # A retry would fail the same way: skip this call like one that
                # cannot be normalised. Nothing of it is exported. The
                # scrubber's own PIIScrubError propagates to the caller.
                logger.error(
                    "provider_pii_scrub_failed",
                    provider_type=provider.provider,
                    error_type=exc.error_type,
                )
                malformed += 1
                continue

        if is_simulated:
            if not _pulled_simulation_keeps_recordings(
                matched_call_exec_id, mirror_organization_id, recording_memo
            ):
                _withhold_pulled_simulation_recordings(normalized_data)
            span_attrs = normalized_data.get("span_attributes")
            if not isinstance(span_attrs, dict):
                span_attrs = {}
                normalized_data["span_attributes"] = span_attrs
            span_attrs[RESOURCE_MARK_KEY] = SIMULATION_ORIGIN_VALUE
            if matched_call_exec_id:
                span_attrs[SIMULATION_MARK_KEY] = matched_call_exec_id

        metadata = {
            "provider": provider.provider,
            "provider_log_id": provider_log_id,
        }
        call_tags = saved_tags.get(str(provider_log_id))
        if call_tags:
            tagged = dict(normalized_data.get("span_attributes") or {})
            # The attribute the collector fills the trace's tags from.
            tagged["tag.tags"] = json.dumps(call_tags, ensure_ascii=False)
            normalized_data["span_attributes"] = tagged

        try:
            # CH25: no PG span/trace store; the fi-collector owns CH `spans` and
            # the deterministic span/trace ids upsert re-polls in CH (RMT), so
            # build the span in memory for the collector export below.
            span = _create_observation_span(
                project, provider, normalized_data, metadata, provider_log_id
            )
        except Exception as exc:
            logger.error(
                "provider_observation_span_creation_failed",
                provider_type=provider.provider,
                error_type=type(exc).__name__,
            )
            malformed += 1
            continue

        # Emit to the fi-collector: it writes CH `spans`/`traces` (the read store)
        # AND meters ingestion usage, so there is no app-side CH write or usage emit.
        exported = _export_provider_call_to_collector(
            span, provider.provider, provider_log_id
        )
        if exported and exported > 0:
            stored += 1
        else:
            export_failed += 1

        # Emit one idempotent ledger event per rehosted provider recording type.
        # Provider polls repeat raw URLs, so UUID5 is the durable
        # dedupe key; this deployment has no ProviderLog model to persist on.
        rehost_uploads = normalized_data.get("rehost_uploads") or {}
        if rehost_uploads and _recording_copy_is_metered(provider):
            organization_id = str(getattr(project, "organization_id", "") or "")
            if organization_id:
                for artifact_type, payload_bytes in rehost_uploads.items():
                    emit_span_ingestion_usage(
                        organization_id=organization_id,
                        num_traces=0,
                        num_spans=0,
                        payload_bytes=payload_bytes,
                        source="voice_recording_rehost",
                        event_id=_rehost_billing_event_id(
                            project.id,
                            provider.provider,
                            provider_log_id,
                            artifact_type,
                        ),
                    )

    return StoreOutcome(stored, malformed, export_failed)


def create_observability_provider(
    enabled: bool,
    user_id: str,
    organization: Organization,
    workspace: str,
    project_name: str,
    provider: str,
    project: Project | None = None,
):
    try:
        if not enabled:
            return None

        from accounts.models.workspace import Workspace as WorkspaceModel

        # Resolve workspace to a model instance — callers may pass either
        # a string UUID (MCP tools) or a Workspace instance (REST views).
        if workspace and isinstance(workspace, str):
            workspace_instance = WorkspaceModel.objects.get(id=workspace)
            workspace_id = workspace
        elif workspace:
            workspace_instance = workspace
            workspace_id = str(workspace.id)
        else:
            workspace_instance = None
            workspace_id = None

        if project is None:
            project = get_or_create_project(
                project_name=project_name,
                organization_id=organization.id,
                project_type="observe",
                user_id=user_id,
                workspace_id=workspace_id,
                source=ProjectSourceChoices.SIMULATOR.value,
            )

        serializer = ObservabilityProviderSerializer(
            data={
                "project": project.id if project else None,
                "provider": provider,
                "enabled": True,
                "organization": organization.id,
                "workspace": workspace_id,
            }
        )
        if not serializer.is_valid():
            return serializer.errors

        obj = serializer.save(
            project=project,
            organization=organization,
            workspace=workspace_instance,
        )
        return obj
    except ResourceLimitError:
        raise
    except Exception as e:
        return {"error": "Invalid data", "details": e}
