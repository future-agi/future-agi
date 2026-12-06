"""Member-only Listen Live resolution for Vapi WebSocket and universal LiveKit audio.

Resolves ephemeral live audio listen handles strictly for actively running voice
trials. Never logs capability URLs, LiveKit viewer JWTs, or LiveKit API secrets.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict
from urllib.parse import urlsplit

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import F, Q
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import (
    AlkV14EventType,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenMode,
    LiveListenUnavailableReason,
    LiveStageType,
    LiveTrialState,
)
from simulate.models import (
    CallExecution,
    HarnessAgentVersionRuntime,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    ProviderCredentials,
    TestExecution,
)
from simulate.selectors.live_run import _resolve_agent
from simulate.services.harness_agent_versions import (
    environment_credential_values,
    pinned_credential_values,
)
from simulate.services.harness_credentials import is_names_only_ref
from simulate.services.hosted_harness_gateway import resolve_secret_reference
from simulate.services.live_listen_cache import (
    CachedLiveKitMonitor,
    get_listen_monitor,
    get_livekit_monitor,
)
from simulate.services.phone_telephony import (
    PLATFORM_LIVEKIT_NAMES,
    platform_phone_telephony,
)

logger = logging.getLogger(__name__)

LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS = 300
_LIVEKIT_VIEWER_IDENTITY_PREFIX = "live-viewer-"
_VOICE_LISTEN_CONNECTORS: frozenset[str] = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.LIVEKIT.value,
        LiveAgentConnector.PHONE.value,
    }
)
_PLATFORM_LIVEKIT_CONNECTORS: frozenset[str] = frozenset(
    {
        LiveAgentConnector.VAPI.value,
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.PHONE.value,
    }
)
_TERMINAL_OR_STOPPING_JOB_STATES: frozenset[str] = frozenset(
    {
        HostedHarnessJob.State.COMPLETED.value,
        HostedHarnessJob.State.FAILED.value,
        HostedHarnessJob.State.CANCELED.value,
        HostedHarnessJob.State.CLEANING_UP.value,
        HostedHarnessJob.State.PARKED.value,
    }
)
_TERMINAL_OR_STOPPING_ATTEMPT_STATES: frozenset[str] = frozenset(
    {
        HostedHarnessAttempt.State.FINALIZING.value,
        HostedHarnessAttempt.State.CLEANING_UP.value,
        HostedHarnessAttempt.State.SUPERSEDED.value,
        HostedHarnessAttempt.State.COMPLETED.value,
        HostedHarnessAttempt.State.FAILED.value,
        HostedHarnessAttempt.State.CANCELED.value,
    }
)
_TERMINAL_EXECUTION_STATUSES: frozenset[str] = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED.value,
        TestExecution.ExecutionStatus.FAILED.value,
        TestExecution.ExecutionStatus.CANCELLED.value,
    }
)
_TERMINAL_CALL_STATUSES: frozenset[str] = frozenset(
    {
        CallExecution.CallStatus.COMPLETED.value,
        CallExecution.CallStatus.FAILED.value,
        CallExecution.CallStatus.CANCELLED.value,
    }
)
_PRE_START_TRIAL_STATES: frozenset[LiveTrialState] = frozenset(
    {
        LiveTrialState.QUEUED,
        LiveTrialState.NOT_STARTED,
    }
)
_LIVEKIT_SCHEME_MAP: dict[str, str] = {
    "ws": "ws",
    "wss": "wss",
    "http": "ws",
    "https": "wss",
}


class LiveTrialListenPayload(TypedDict):
    available: bool
    mode: str | None
    provider: str | None
    url: str | None
    livekit_url: str | None
    livekit_token: str | None
    expires_at: str | None
    reason: str | None


@dataclass(frozen=True, repr=False)
class _LiveKitCredentials:
    url: str
    api_key: str
    api_secret: str


def _unavailable(reason: LiveListenUnavailableReason) -> LiveTrialListenPayload:
    return {
        "available": False,
        "mode": None,
        "provider": None,
        "url": None,
        "livekit_url": None,
        "livekit_token": None,
        "expires_at": None,
        "reason": reason.value,
    }


def _normalize_livekit_origin(raw_url: str) -> str | None:
    candidate = raw_url.strip()
    if (
        not candidate
        or len(candidate) > 2048
        or any(char.isspace() or ord(char) < 32 for char in candidate)
        or any(marker in candidate for marker in ("?", "#", ";", "\\", "@"))
    ):
        return None
    try:
        parsed = urlsplit(candidate)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    scheme = _LIVEKIT_SCHEME_MAP.get(parsed.scheme.lower())
    if (
        scheme is None
        or not parsed.netloc
        or not hostname
        or parsed.netloc.endswith(":")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query != ""
        or parsed.fragment != ""
        or (port is not None and not (1 <= port <= 65535))
    ):
        return None
    normalized_host = hostname.lower()
    formatted_host = (
        f"[{normalized_host}]" if ":" in normalized_host else normalized_host
    )
    default_port = 443 if scheme == "wss" else 80
    if port is not None and port != default_port:
        return f"{scheme}://{formatted_host}:{port}"
    return f"{scheme}://{formatted_host}"


def _resolve_scenario_key(
    *,
    job: HostedHarnessJob | None,
    call: CallExecution,
    explicit_scenario_key: str | None,
) -> str:
    if isinstance(explicit_scenario_key, str) and explicit_scenario_key.strip():
        return explicit_scenario_key.strip()
    try:
        harness_execution = call.hosted_harness_execution
    except ObjectDoesNotExist:
        harness_execution = None
    if harness_execution is not None and harness_execution.execution_key:
        return str(harness_execution.execution_key)
    try:
        registration = call.hosted_registration
    except ObjectDoesNotExist:
        registration = None
    if registration is not None and registration.scenario_key:
        return str(registration.scenario_key)
    metadata = call.call_metadata if isinstance(call.call_metadata, Mapping) else {}
    for key_name in ("execution_key", "scenario_key"):
        raw_key = metadata.get(key_name)
        if isinstance(raw_key, str) and raw_key.strip():
            return raw_key.strip()
    if job is not None:
        execution_key = (
            HostedHarnessExecution.no_workspace_objects.filter(
                job_id=job.id,
                call_execution_id=call.id,
            )
            .values_list("execution_key", flat=True)
            .first()
        )
        if isinstance(execution_key, str) and execution_key.strip():
            return execution_key.strip()
        scenario_key = (
            HostedHarnessScenario.no_workspace_objects.filter(
                job_id=job.id,
                call_execution_id=call.id,
            )
            .values_list("scenario_key", flat=True)
            .first()
        )
        if isinstance(scenario_key, str) and scenario_key.strip():
            return scenario_key.strip()
    return ""


def _job_or_attempt_ended(job: HostedHarnessJob) -> bool:
    if (
        job.state in _TERMINAL_OR_STOPPING_JOB_STATES
        or job.cancel_requested_at is not None
        or job.terminal_at is not None
    ):
        return True
    if job.current_attempt_number <= 0:
        return False
    return bool(
        HostedHarnessAttempt.no_workspace_objects.filter(
            job_id=job.id,
            attempt_number=job.current_attempt_number,
        )
        .filter(
            Q(terminal_event_received=True)
            | Q(state__in=_TERMINAL_OR_STOPPING_ATTEMPT_STATES)
        )
        .exists()
    )


def _trial_has_final_receipt_or_grading(
    *,
    job: HostedHarnessJob,
    call: CallExecution,
    scenario_key: str,
) -> bool:
    min_attempt = max(job.current_attempt_number, 1)
    receipt_match = Q(execution__call_execution_id=call.id) | Q(
        scenario__call_execution_id=call.id
    )
    if scenario_key:
        receipt_match |= Q(execution__execution_key=scenario_key) | Q(
            execution__isnull=True,
            scenario__scenario_key=scenario_key,
        )
    if (
        HostedHarnessReceipt.no_workspace_objects.filter(
            job_id=job.id,
            attempt_number__gte=min_attempt,
        )
        .filter(receipt_match)
        .exists()
    ):
        return True
    if not scenario_key:
        return False
    latest_lifecycle_event = (
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt__job_id=job.id,
            attempt__attempt_number__gte=min_attempt,
            event_type__in=(
                AlkV14EventType.SCENARIO_GRADING,
                "scenario_retried",
                "scenario_started",
            ),
            accepted=True,
        )
        .annotate(_payload_scenario_key=KeyTextTransform("scenario_key", "payload"))
        .filter(_payload_scenario_key=scenario_key)
        .order_by(
            "-attempt__attempt_number",
            F("live_seq").desc(nulls_last=True),
            "-sequence",
        )
        .values_list("event_type", flat=True)
        .first()
    )
    return latest_lifecycle_event == AlkV14EventType.SCENARIO_GRADING


def _is_voice_listen_supported(agent: Mapping[str, Any]) -> bool:
    return (
        agent.get("type_stage") == LiveStageType.CALL.value
        or agent.get("connector") in _VOICE_LISTEN_CONNECTORS
    )


_LIVEKIT_CONFIG_URL_KEYS: tuple[str, ...] = ("livekit_url", "LIVEKIT_URL")


def _extract_config_livekit_url(config: object) -> str:
    if not isinstance(config, Mapping):
        return ""
    for key in _LIVEKIT_CONFIG_URL_KEYS:
        raw_value = config.get(key)
        if isinstance(raw_value, str) and raw_value.strip():
            candidate = raw_value.strip()
            if _normalize_livekit_origin(candidate) is not None:
                return candidate
    return ""


def _resolve_customer_config_livekit_url(job: HostedHarnessJob) -> str:
    payload_agent = (
        (job.payload or {}).get("agent") if isinstance(job.payload, Mapping) else None
    )
    payload_config = (
        payload_agent.get("config") if isinstance(payload_agent, Mapping) else None
    )
    configured_url = _extract_config_livekit_url(payload_config)
    if configured_url:
        return configured_url
    if job.agent_version_id:
        try:
            agent_payload = (
                HarnessAgentVersionRuntime.objects.filter(
                    agent_version_id=job.agent_version_id,
                    organization_id=job.organization_id,
                )
                .values_list("agent_payload", flat=True)
                .first()
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed without leaking secrets
            logger.warning(
                "live listen customer agent_version config lookup failed job_id=%s error=%s",
                job.id,
                type(exc).__name__,
            )
            return ""
        version_config = (
            agent_payload.get("config") if isinstance(agent_payload, Mapping) else None
        )
        return _extract_config_livekit_url(version_config)
    return ""


def _merge_livekit_values(
    target: dict[str, str], source: Mapping[str, str] | None
) -> None:
    if not source:
        return
    for name in PLATFORM_LIVEKIT_NAMES:
        if not target.get(name):
            raw_value = source.get(name)
            if isinstance(raw_value, str) and raw_value.strip():
                target[name] = raw_value.strip()


def _extract_provider_row_livekit_values(
    row: ProviderCredentials | None,
) -> dict[str, str]:
    if row is None or row.provider_type != ProviderCredentials.ProviderType.LIVEKIT:
        return {}
    api_key = row.get_api_key()
    api_secret = row.get_api_secret()
    server_url = row.server_url
    return {
        "LIVEKIT_URL": str(server_url or "").strip(),
        "LIVEKIT_API_KEY": str(api_key or "").strip(),
        "LIVEKIT_API_SECRET": str(api_secret or "").strip(),
    }


def _resolve_customer_livekit_credentials(
    *,
    job: HostedHarnessJob | None,
    execution: TestExecution,
) -> _LiveKitCredentials | None:
    resolved_secrets: dict[str, str] = {}
    if job is not None:
        try:
            _merge_livekit_values(resolved_secrets, pinned_credential_values(job))
        except Exception as exc:  # noqa: BLE001 - fail-closed without leaking secrets
            logger.warning(
                "live listen customer pinned credential resolution failed job_id=%s error=%s",
                job.id,
                type(exc).__name__,
            )
        if len(resolved_secrets) < len(PLATFORM_LIVEKIT_NAMES):
            try:
                _merge_livekit_values(
                    resolved_secrets, environment_credential_values(job)
                )
            except Exception as exc:  # noqa: BLE001 - fail-closed without leaking secrets
                logger.warning(
                    "live listen customer environment credential resolution failed job_id=%s error=%s",
                    job.id,
                    type(exc).__name__,
                )
        if len(resolved_secrets) < len(PLATFORM_LIVEKIT_NAMES) and job.agent_version_id:
            try:
                version_provider_row = ProviderCredentials.objects.filter(
                    agent_version_id=job.agent_version_id,
                    provider_type=ProviderCredentials.ProviderType.LIVEKIT,
                    agent_version__agent_definition__organization_id=job.organization_id,
                ).first()
                _merge_livekit_values(
                    resolved_secrets,
                    _extract_provider_row_livekit_values(version_provider_row),
                )
            except Exception as exc:  # noqa: BLE001 - fail-closed without leaking secrets
                logger.warning(
                    "live listen customer provider row lookup failed job_id=%s error=%s",
                    job.id,
                    type(exc).__name__,
                )
        if len(resolved_secrets) < len(PLATFORM_LIVEKIT_NAMES):
            payload_agent = (
                (job.payload or {}).get("agent")
                if isinstance(job.payload, Mapping)
                else None
            )
            secret_refs = (
                payload_agent.get("secret_refs")
                if isinstance(payload_agent, Mapping)
                else None
            )
            if isinstance(secret_refs, Mapping):
                for alias in PLATFORM_LIVEKIT_NAMES:
                    if resolved_secrets.get(alias):
                        continue
                    reference = secret_refs.get(alias)
                    if not isinstance(reference, Mapping) or is_names_only_ref(
                        reference
                    ):
                        continue
                    try:
                        secret_value = resolve_secret_reference(
                            job.organization,
                            alias,
                            reference,
                            workspace=job.workspace,
                        )
                    except Exception as exc:  # noqa: BLE001 - fail-closed without leaking secrets
                        logger.warning(
                            "live listen customer secret ref resolution failed job_id=%s alias=%s error=%s",
                            job.id,
                            alias,
                            type(exc).__name__,
                        )
                        continue
                    if isinstance(secret_value, str) and secret_value.strip():
                        resolved_secrets[alias] = secret_value.strip()

    if (
        len(resolved_secrets) < len(PLATFORM_LIVEKIT_NAMES)
        and execution.agent_definition_id
    ):
        organization_id = (
            job.organization_id
            if job is not None
            else getattr(getattr(execution, "run_test", None), "organization_id", None)
        )
        if organization_id is not None:
            try:
                legacy_provider_row = ProviderCredentials.objects.filter(
                    agent_definition_id=execution.agent_definition_id,
                    provider_type=ProviderCredentials.ProviderType.LIVEKIT,
                    agent_definition__organization_id=organization_id,
                ).first()
                _merge_livekit_values(
                    resolved_secrets,
                    _extract_provider_row_livekit_values(legacy_provider_row),
                )
            except Exception as exc:  # noqa: BLE001 - fail-closed without leaking secrets
                logger.warning(
                    "live listen legacy provider row lookup failed execution_id=%s error=%s",
                    execution.id,
                    type(exc).__name__,
                )

    if not resolved_secrets.get("LIVEKIT_URL") and job is not None:
        config_url = _resolve_customer_config_livekit_url(job)
        if config_url:
            resolved_secrets["LIVEKIT_URL"] = config_url

    livekit_url = resolved_secrets.get("LIVEKIT_URL", "")
    api_key = resolved_secrets.get("LIVEKIT_API_KEY", "")
    api_secret = resolved_secrets.get("LIVEKIT_API_SECRET", "")
    if not (livekit_url and api_key and api_secret):
        return None
    return _LiveKitCredentials(
        url=livekit_url,
        api_key=api_key,
        api_secret=api_secret,
    )


def _resolve_platform_livekit_credentials() -> _LiveKitCredentials | None:
    telephony = platform_phone_telephony()
    livekit_url = str(telephony.get("LIVEKIT_URL") or "").strip()
    api_key = str(telephony.get("LIVEKIT_API_KEY") or "").strip()
    api_secret = str(telephony.get("LIVEKIT_API_SECRET") or "").strip()
    if not (livekit_url and api_key and api_secret):
        return None
    return _LiveKitCredentials(
        url=livekit_url,
        api_key=api_key,
        api_secret=api_secret,
    )


def _stored_sandbox_connector(job: HostedHarnessJob | None) -> str:
    if job is None or not isinstance(job.payload, Mapping):
        return ""
    payload_agent = job.payload.get("agent")
    if not isinstance(payload_agent, Mapping):
        return ""
    return str(payload_agent.get("connector") or "").strip().lower()


def _expected_livekit_room_prefix(
    *,
    job: HostedHarnessJob | None,
    scenario_key: str,
) -> str | None:
    if job is None or not scenario_key:
        return None
    attempt_number = job.current_attempt_number
    if not isinstance(attempt_number, int) or attempt_number <= 0:
        latest_attempt_number = (
            HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id)
            .order_by("-attempt_number")
            .values_list("attempt_number", flat=True)
            .first()
        )
        if not isinstance(latest_attempt_number, int) or latest_attempt_number <= 0:
            return None
        attempt_number = latest_attempt_number
    return f"harness-{str(job.id)[:8]}-a{attempt_number}-{scenario_key}-s"


def _resolve_livekit_credentials(
    *,
    job: HostedHarnessJob | None,
    execution: TestExecution,
    agent: Mapping[str, Any],
) -> _LiveKitCredentials | None:
    stored_connector = _stored_sandbox_connector(job)
    if stored_connector in _PLATFORM_LIVEKIT_CONNECTORS:
        return _resolve_platform_livekit_credentials()
    if stored_connector == LiveAgentConnector.LIVEKIT.value:
        return _resolve_customer_livekit_credentials(job=job, execution=execution)
    if job is None:
        connector = str(agent.get("connector") or "").strip().lower()
        if connector == LiveAgentConnector.LIVEKIT.value:
            return _resolve_customer_livekit_credentials(job=None, execution=execution)
    return None


def _parse_aware_timestamp(raw: str | None) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    parsed = parse_datetime(raw)
    if not isinstance(parsed, datetime) or timezone.is_naive(parsed):
        return None
    return parsed


def _compute_livekit_viewer_ttl_seconds(
    monitor: CachedLiveKitMonitor,
    current_time: datetime,
) -> int:
    deadlines = [
        parsed
        for parsed in (
            _parse_aware_timestamp(monitor.get("expires_at")),
            _parse_aware_timestamp(monitor.get("cache_expires_at")),
        )
        if parsed is not None
    ]
    if not deadlines:
        return LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS
    earliest_deadline = min(deadlines)
    remaining_seconds = int((earliest_deadline - current_time).total_seconds())
    if remaining_seconds <= 0:
        return 0
    return min(LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS, remaining_seconds)


def _mint_livekit_viewer_token(
    *,
    api_key: str,
    api_secret: str,
    room_name: str,
    expected_room_prefix: str,
    ttl_seconds: int,
) -> str:
    if not expected_room_prefix or not room_name.startswith(expected_room_prefix):
        raise ValueError("LiveKit room_name does not match expected harness prefix")
    from livekit import api as livekit_api

    viewer_identity = f"{_LIVEKIT_VIEWER_IDENTITY_PREFIX}{uuid.uuid4().hex[:12]}"
    grants = livekit_api.VideoGrants(
        room_join=True,
        room=room_name,
        can_subscribe=True,
        can_publish=False,
        can_publish_data=False,
        hidden=True,
    )
    return (
        livekit_api.AccessToken(api_key, api_secret)
        .with_identity(viewer_identity)
        .with_ttl(timedelta(seconds=ttl_seconds))
        .with_grants(grants)
        .to_jwt()
    )


def _format_utc_iso(timestamp: datetime) -> str:
    return (
        timestamp.astimezone(UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def resolve_trial_listen(
    job: HostedHarnessJob | None,
    call: CallExecution,
    execution: TestExecution,
    *,
    trial_is_running: bool,
    scenario_key: str | None = None,
    agent: Mapping[str, Any] | None = None,
    trial_state: LiveTrialState | None = None,
    now: datetime | None = None,
    user_id: uuid.UUID | int | str | None = None,
) -> LiveTrialListenPayload:
    """Resolve a member-only live listen handle for one trial.

    Prefers Vapi capability WebSocket URL when cached, and falls back to minting
    a short-lived subscribe-only hidden LiveKit viewer JWT for all voice providers.
    """
    resolved_scenario_key = _resolve_scenario_key(
        job=job,
        call=call,
        explicit_scenario_key=scenario_key,
    )
    is_pre_start = trial_state in _PRE_START_TRIAL_STATES

    if (
        (not trial_is_running and not is_pre_start)
        or execution.status in _TERMINAL_EXECUTION_STATUSES
        or call.status in _TERMINAL_CALL_STATUSES
        or (job is not None and _job_or_attempt_ended(job))
        or (
            job is not None
            and _trial_has_final_receipt_or_grading(
                job=job,
                call=call,
                scenario_key=resolved_scenario_key,
            )
        )
    ):
        return _unavailable(LiveListenUnavailableReason.CALL_ENDED)

    resolved_agent: Mapping[str, Any] = (
        agent
        if agent is not None
        else _resolve_agent(
            execution=execution,
            job=job,
            observed_multi_agent=False,
        )
    )
    if not _is_voice_listen_supported(resolved_agent):
        return _unavailable(LiveListenUnavailableReason.NOT_SUPPORTED_FOR_PROVIDER)

    if not trial_is_running or not resolved_scenario_key:
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    current_time = now if now is not None else timezone.now()

    vapi_monitor = get_listen_monitor(
        execution_id=execution.id,
        scenario_key=resolved_scenario_key,
        now=current_time,
    )
    if (
        vapi_monitor is not None
        and vapi_monitor["provider"] == CallMonitorProvider.VAPI.value
        and vapi_monitor["listen_url"]
    ):
        return {
            "available": True,
            "mode": LiveListenMode.VAPI_WS.value,
            "provider": CallMonitorProvider.VAPI.value,
            "url": vapi_monitor["listen_url"],
            "livekit_url": None,
            "livekit_token": None,
            "expires_at": vapi_monitor["expires_at"],
            "reason": None,
        }

    livekit_monitor = get_livekit_monitor(
        execution_id=execution.id,
        scenario_key=resolved_scenario_key,
        now=current_time,
    )
    if livekit_monitor is None:
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    token_ttl_seconds = _compute_livekit_viewer_ttl_seconds(
        livekit_monitor, current_time
    )
    if token_ttl_seconds <= 0:
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    credentials = _resolve_livekit_credentials(
        job=job,
        execution=execution,
        agent=resolved_agent,
    )
    if credentials is None:
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    cached_origin = _normalize_livekit_origin(livekit_monitor["livekit_url"])
    configured_origin = _normalize_livekit_origin(credentials.url)
    if (
        cached_origin is None
        or configured_origin is None
        or cached_origin != configured_origin
    ):
        logger.warning(
            "live listen livekit origin mismatch execution_id=%s scenario_key=%s",
            execution.id,
            resolved_scenario_key,
        )
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    expected_room_prefix = _expected_livekit_room_prefix(
        job=job,
        scenario_key=resolved_scenario_key,
    )
    if expected_room_prefix is None or not livekit_monitor["room_name"].startswith(
        expected_room_prefix
    ):
        logger.warning(
            "live listen livekit room prefix mismatch execution_id=%s scenario_key=%s",
            execution.id,
            resolved_scenario_key,
        )
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    try:
        livekit_token = _mint_livekit_viewer_token(
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
            room_name=livekit_monitor["room_name"],
            expected_room_prefix=expected_room_prefix,
            ttl_seconds=token_ttl_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed without logging secrets
        logger.warning(
            "live listen livekit token mint failed execution_id=%s scenario_key=%s error=%s",
            execution.id,
            resolved_scenario_key,
            type(exc).__name__,
        )
        return _unavailable(LiveListenUnavailableReason.NOT_READY)

    logger.info(
        "live_listen_livekit_token_minted user_id=%s execution_id=%s scenario_key=%s ttl_seconds=%d",
        str(user_id) if user_id is not None else "unknown",
        execution.id,
        resolved_scenario_key,
        token_ttl_seconds,
        extra={
            "event": "live_listen_livekit_token_minted",
            "user_id": str(user_id) if user_id is not None else None,
            "execution_id": str(execution.id),
            "scenario_key": resolved_scenario_key,
            "ttl_seconds": token_ttl_seconds,
        },
    )

    token_expires_at = _format_utc_iso(
        current_time + timedelta(seconds=token_ttl_seconds)
    )
    return {
        "available": True,
        "mode": LiveListenMode.LIVEKIT.value,
        "provider": CallMonitorProvider.LIVEKIT.value,
        "url": None,
        "livekit_url": cached_origin,
        "livekit_token": livekit_token,
        "expires_at": token_expires_at,
        "reason": None,
    }
