"""Opt-in nightly live-provider E2E lane for Simulation Live View (LIVE_VIEW_LIVE=1).

Every live-provider run requires both raw persisted `HostedHarnessEvent`
inspection (via read-only PostgreSQL `LIVE_VIEW_RAW_EVENTS_DB_URL` or Django
ORM `LIVE_VIEW_VERIFY_RAW_DB_EVENTS=1`) and platform/worker log inspection
(via `LIVE_VIEW_SERVER_LOG_QUERY_URL` or `LIVE_VIEW_SERVER_LOG_PATHS`), and
fails fast before starting any live provider call if either source is missing
or unreachable.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

import jwt
import requests
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as websocket_connect

from simulate.constants.live_view import (
    TERMINAL_LIVE_RUN_STATUSES,
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
    RunSubmitOutcomeCode,
)

logger = logging.getLogger(__name__)

LIVE_VIEW_LIVE_ENV_VAR = "LIVE_VIEW_LIVE"
LIVE_VIEW_BASE_URL_ENV_VAR = "LIVE_VIEW_BASE_URL"
LIVE_VIEW_AUTH_TOKEN_ENV_VAR = "LIVE_VIEW_AUTH_TOKEN"
LIVE_VIEW_WORKSPACE_ID_ENV_VAR = "LIVE_VIEW_WORKSPACE_ID"
LIVE_VIEW_PROVIDERS_ENV_VAR = "LIVE_VIEW_PROVIDERS"
LIVE_VIEW_SCENARIO_COUNT_ENV_VAR = "LIVE_VIEW_SCENARIO_COUNT"
LIVE_VIEW_POLL_INTERVAL_ENV_VAR = "LIVE_VIEW_POLL_INTERVAL_SECONDS"
LIVE_VIEW_RUN_TIMEOUT_ENV_VAR = "LIVE_VIEW_RUN_TIMEOUT_SECONDS"
LIVE_VIEW_STOP_TIMEOUT_ENV_VAR = "LIVE_VIEW_STOP_TIMEOUT_SECONDS"
LIVE_VIEW_HTTP_TIMEOUT_ENV_VAR = "LIVE_VIEW_HTTP_TIMEOUT_SECONDS"
LIVE_VIEW_WS_TIMEOUT_ENV_VAR = "LIVE_VIEW_WS_TIMEOUT_SECONDS"
LIVE_VIEW_CHECK_SHARE_ENV_VAR = "LIVE_VIEW_CHECK_SHARE"
LIVE_VIEW_REQUIRE_LIVEKIT_LISTEN_ENV_VAR = "LIVE_VIEW_REQUIRE_LIVEKIT_LISTEN"
LIVE_VIEW_VERIFY_RAW_DB_EVENTS_ENV_VAR = "LIVE_VIEW_VERIFY_RAW_DB_EVENTS"
LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR = "LIVE_VIEW_RAW_EVENTS_DB_URL"
LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR = "LIVE_VIEW_SERVER_LOG_PATHS"
LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR = "LIVE_VIEW_SERVER_LOG_QUERY_URL"
LIVE_VIEW_SERVER_LOG_AUTH_TOKEN_ENV_VAR = "LIVE_VIEW_SERVER_LOG_AUTH_TOKEN"

LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR = "LIVE_VIEW_VAPI_ENVIRONMENT_ID"
LIVE_VIEW_VAPI_API_KEY_ENV_VAR = "LIVE_VIEW_VAPI_API_KEY"
LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR = "LIVE_VIEW_VAPI_ASSISTANT_ID"
LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR = "LIVE_VIEW_VAPI_SCENARIO_IDS"

LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR = "LIVE_VIEW_RETELL_ENVIRONMENT_ID"
LIVE_VIEW_RETELL_API_KEY_ENV_VAR = "LIVE_VIEW_RETELL_API_KEY"
LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR = "LIVE_VIEW_RETELL_AGENT_ID"
LIVE_VIEW_RETELL_SCENARIO_IDS_ENV_VAR = "LIVE_VIEW_RETELL_SCENARIO_IDS"

VAPI_API_BASE_URL = "https://api.vapi.ai"
RETELL_API_BASE_URL = "https://api.retellai.com"

DEFAULT_SCENARIO_COUNT = 3
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
DEFAULT_RUN_TIMEOUT_SECONDS = 300.0
DEFAULT_STOP_TIMEOUT_SECONDS = 180.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_WS_TIMEOUT_SECONDS = 15.0
MAX_LIVEKIT_TOKEN_TTL_SECONDS = 3600
MAX_EVENT_PAGES_PER_DRAIN = 20

FORBIDDEN_SHARE_KEYS = frozenset(
    {
        "listen",
        "listen_live",
        "listen_url",
        "livekit_token",
        "livekit_url",
    }
)
FORBIDDEN_EVENT_LISTEN_KEYS = frozenset(
    {
        "listen_url",
        "livekit_token",
        "room_name",
        "livekit_url",
    }
)
_PRE_B14_UNSUPPORTED_LISTEN_REASONS = frozenset(
    {
        "provider_unsupported",
        "not_supported_for_provider",
    }
)
_CONFIRMED_STOP_BY_VALUES = frozenset(
    {
        "sandbox_absent",
        "provider_call_ended",
    }
)
_ACTIVE_TRIAL_STATES = frozenset(
    {
        LiveTrialState.QUEUED.value,
        LiveTrialState.RUNNING.value,
        LiveTrialState.GRADING.value,
    }
)
_UNFINISHED_TRIAL_STATES = frozenset(
    {
        LiveTrialState.INTERRUPTED.value,
        LiveTrialState.NOT_STARTED.value,
    }
)
_TERMINAL_RUN_STATUS_VALUES = frozenset(
    status.value for status in TERMINAL_LIVE_RUN_STATUSES
)
_VALID_TURN_ROLE_VALUES = frozenset(role.value for role in LiveTurnRole)
_VALID_TRIAL_VERDICT_VALUES = frozenset(verdict.value for verdict in LiveTrialVerdict)


class LiveProviderName(StrEnum):
    VAPI = "vapi"
    RETELL = "retell"


class LiveListenTransportMode(StrEnum):
    VAPI_WS = "vapi_ws"
    LIVEKIT = "livekit"


class RunStopStatus(StrEnum):
    REQUESTED = "requested"
    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"
    CLEANUP_FAILED = "cleanup_failed"


class ListenCheckOutcome(StrEnum):
    VAPI_WS_VERIFIED = "vapi_ws_verified"
    LIVEKIT_TOKEN_VERIFIED = "livekit_token_verified"
    NOT_AVAILABLE_PRE_B14 = "not_available_pre_b14"


class LiveProviderLaneError(RuntimeError):
    """Base error for the opt-in live-provider E2E lane."""


class LiveProviderConfigError(LiveProviderLaneError):
    """Raised when LIVE_VIEW_LIVE=1 has missing or invalid configuration."""


class ProviderPreflightError(LiveProviderLaneError):
    """Raised when provider API credential or target agent preflight fails."""


class SnapshotInvariantError(LiveProviderLaneError):
    """Raised when a live snapshot violates count or state/verdict invariants."""


class LiveTurnsAssertionError(LiveProviderLaneError):
    """Raised when live turns fail to arrive while a call is running before receipt."""


class StopConfirmationError(LiveProviderLaneError):
    """Raised when mid-run stop fails to confirm with finished-only results."""


class ListenLiveError(LiveProviderLaneError):
    """Raised when Vapi Listen Live or LiveKit viewer token validation fails."""


class ListenLeakError(LiveProviderLaneError):
    """Raised when a listen URL, token, or secret leaks into events, logs, or share."""


@dataclass(frozen=True)
class ProviderEnvSpec:
    provider: LiveProviderName
    environment_id_var: str
    api_key_var: str
    target_id_var: str
    scenario_ids_var: str


PROVIDER_ENV_SPECS: dict[LiveProviderName, ProviderEnvSpec] = {
    LiveProviderName.VAPI: ProviderEnvSpec(
        provider=LiveProviderName.VAPI,
        environment_id_var=LIVE_VIEW_VAPI_ENVIRONMENT_ID_ENV_VAR,
        api_key_var=LIVE_VIEW_VAPI_API_KEY_ENV_VAR,
        target_id_var=LIVE_VIEW_VAPI_ASSISTANT_ID_ENV_VAR,
        scenario_ids_var=LIVE_VIEW_VAPI_SCENARIO_IDS_ENV_VAR,
    ),
    LiveProviderName.RETELL: ProviderEnvSpec(
        provider=LiveProviderName.RETELL,
        environment_id_var=LIVE_VIEW_RETELL_ENVIRONMENT_ID_ENV_VAR,
        api_key_var=LIVE_VIEW_RETELL_API_KEY_ENV_VAR,
        target_id_var=LIVE_VIEW_RETELL_AGENT_ID_ENV_VAR,
        scenario_ids_var=LIVE_VIEW_RETELL_SCENARIO_IDS_ENV_VAR,
    ),
}


@dataclass(frozen=True)
class ProviderTargetConfig:
    provider: LiveProviderName
    environment_id: str
    api_key: str
    target_id: str
    scenario_ids: tuple[str, ...] | None = None


@dataclass(frozen=True)
class LiveProviderLaneConfig:
    base_url: str
    auth_token: str
    workspace_id: str | None
    providers: dict[LiveProviderName, ProviderTargetConfig]
    scenario_count: int = DEFAULT_SCENARIO_COUNT
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    run_timeout_seconds: float = DEFAULT_RUN_TIMEOUT_SECONDS
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS
    http_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS
    ws_timeout_seconds: float = DEFAULT_WS_TIMEOUT_SECONDS
    check_share: bool = True
    require_livekit_listen: bool = False
    verify_raw_db_events: bool = True
    raw_events_db_url: str | None = None
    server_log_paths: tuple[str, ...] = ()
    server_log_query_url: str | None = None
    server_log_auth_token: str | None = None


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    body: Any
    text: str


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> HttpResponse: ...


@dataclass(frozen=True)
class WebSocketHandshakeResult:
    connected: bool
    subprotocol: str | None = None
    error: str | None = None


class WebSocketProbe(Protocol):
    def verify_handshake(
        self,
        url: str,
        *,
        timeout_seconds: float = DEFAULT_WS_TIMEOUT_SECONDS,
    ) -> WebSocketHandshakeResult: ...


class RawEventInspector(Protocol):
    def check_available(self) -> None: ...

    def load_raw_events(
        self, test_execution_id: str
    ) -> Sequence[Mapping[str, Any]]: ...


class ServerLogReader(Protocol):
    def check_available(self) -> None: ...

    def read_log_lines(self, test_execution_id: str) -> Sequence[str]: ...


@dataclass(frozen=True)
class LiveKitTokenClaims:
    room: str
    subject: str | None
    hidden: bool
    can_subscribe: bool
    can_publish: bool
    can_publish_data: bool
    room_join: bool
    expires_at_epoch: float


@dataclass(frozen=True)
class LiveTurnsObservation:
    call_execution_id: str
    scenario_key: str
    trial_turns_count: int
    event_turns_count: int
    observed_while_running: bool
    final_was_false: bool


@dataclass(frozen=True)
class ListenLiveObservation:
    outcome: ListenCheckOutcome
    mode: str | None
    redacted_url: str | None
    ws_handshake_ok: bool
    livekit_room: str | None = None
    livekit_hidden: bool | None = None
    livekit_subscribe_only: bool | None = None


@dataclass(frozen=True)
class StopVerificationResult:
    observed_stop_requested: bool
    confirmed: bool
    final_status: str
    stop_status: str | None
    stop_kind: str | None
    confirmed_by: str | None
    finished_trial_count: int
    unfinished_trial_count: int
    verified_final_receipt_count: int = 0


@dataclass(frozen=True)
class T17AuditSummary:
    events_checked_count: int
    share_checked: bool
    raw_db_events_checked: bool
    server_logs_checked: bool


@dataclass(frozen=True)
class LiveProviderRunResult:
    provider: LiveProviderName
    test_execution_id: str
    scenario_count: int
    turns: LiveTurnsObservation
    listen: ListenLiveObservation
    stop: StopVerificationResult
    t17: T17AuditSummary

    @property
    def share_checked(self) -> bool:
        return self.t17.share_checked

    @property
    def events_checked_count(self) -> int:
        return self.t17.events_checked_count

    @property
    def raw_db_events_checked(self) -> bool:
        return self.t17.raw_db_events_checked

    @property
    def server_logs_checked(self) -> bool:
        return self.t17.server_logs_checked


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


def is_live_provider_lane_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(LIVE_VIEW_LIVE_ENV_VAR, "")).strip() == "1"


def redact_capability_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/<redacted>"
    return "<redacted-url>"


def _listen_url_secrets(listen_url: str) -> tuple[str, ...]:
    parsed = urlsplit(listen_url)
    # Root-logger WebSocket redaction strips only query strings while
    # capability URLs also embed secrets in their path.
    if parsed.scheme and parsed.netloc and parsed.path not in ("", "/", "/<redacted>"):
        path_only = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if path_only != listen_url:
            return (listen_url, path_only)
    return (listen_url,)


def _parse_positive_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    errors: list[str],
) -> int:
    raw = str(env.get(name, "")).strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        errors.append(f"{name} must be a positive integer")
        return default
    if parsed < 1:
        errors.append(f"{name} must be >= 1")
        return default
    return parsed


def _parse_positive_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    errors: list[str],
) -> float:
    raw = str(env.get(name, "")).strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        errors.append(f"{name} must be a positive number")
        return default
    if parsed <= 0:
        errors.append(f"{name} must be > 0")
        return default
    return parsed


def _parse_bool_flag(
    env: Mapping[str, str],
    name: str,
    default: bool,
    errors: list[str],
) -> bool:
    raw = str(env.get(name, "")).strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    errors.append(f"{name} must be one of 1/0/true/false")
    return default


def _parse_uuid(raw_value: str, name: str, errors: list[str]) -> str:
    try:
        return str(uuid.UUID(raw_value))
    except ValueError:
        errors.append(f"{name} must be a valid UUID")
        return raw_value


def _parse_requested_providers(
    env: Mapping[str, str],
    errors: list[str],
) -> list[LiveProviderName]:
    raw = str(env.get(LIVE_VIEW_PROVIDERS_ENV_VAR, "")).strip()
    if not raw:
        return [LiveProviderName.VAPI, LiveProviderName.RETELL]
    valid_names = {member.value: member for member in LiveProviderName}
    selected: list[LiveProviderName] = []
    for raw_item in raw.split(","):
        item = raw_item.strip().lower()
        if not item:
            continue
        provider = valid_names.get(item)
        if provider is None:
            allowed = ", ".join(sorted(valid_names))
            errors.append(
                f"{LIVE_VIEW_PROVIDERS_ENV_VAR} contains unsupported provider "
                f"{item!r} (allowed: {allowed})"
            )
            continue
        if provider not in selected:
            selected.append(provider)
    if not selected and not errors:
        errors.append(f"{LIVE_VIEW_PROVIDERS_ENV_VAR} must name at least one provider")
    return selected


def _parse_server_log_paths(
    env: Mapping[str, str],
    errors: list[str],
) -> tuple[str, ...]:
    raw = str(env.get(LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR, "")).strip()
    if not raw:
        return ()
    paths: list[str] = []
    for raw_item in raw.split(","):
        item = raw_item.strip()
        if not item:
            continue
        if not Path(item).is_file():
            errors.append(
                f"{LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR} path does not exist or is "
                f"not a file: {item}"
            )
            continue
        if item not in paths:
            paths.append(item)
    return tuple(paths)


def _load_provider_config(
    env: Mapping[str, str],
    spec: ProviderEnvSpec,
    *,
    scenario_count: int,
    required: bool,
    errors: list[str],
) -> ProviderTargetConfig | None:
    environment_id = str(env.get(spec.environment_id_var, "")).strip()
    api_key = str(env.get(spec.api_key_var, "")).strip()
    target_id = str(env.get(spec.target_id_var, "")).strip()
    raw_scenario_ids = str(env.get(spec.scenario_ids_var, "")).strip()

    any_set = bool(environment_id or api_key or target_id or raw_scenario_ids)
    if not required and not any_set:
        return None

    missing: list[str] = []
    if not environment_id:
        missing.append(spec.environment_id_var)
    if not api_key:
        missing.append(spec.api_key_var)
    if not target_id:
        missing.append(spec.target_id_var)
    if missing:
        missing_joined = ", ".join(missing)
        errors.append(
            f"{spec.provider.value} is missing required env var(s): {missing_joined}"
        )
        return None

    validated_env_id = _parse_uuid(environment_id, spec.environment_id_var, errors)
    scenario_ids: tuple[str, ...] | None = None
    if raw_scenario_ids:
        parsed_ids = tuple(
            item.strip() for item in raw_scenario_ids.split(",") if item.strip()
        )
        if len(set(parsed_ids)) != len(parsed_ids):
            errors.append(f"{spec.scenario_ids_var} must contain distinct scenario IDs")
        elif len(parsed_ids) != scenario_count:
            errors.append(
                f"{spec.scenario_ids_var} must contain exactly {scenario_count} "
                f"distinct scenario ID(s), got {len(parsed_ids)}"
            )
        else:
            scenario_ids = parsed_ids

    return ProviderTargetConfig(
        provider=spec.provider,
        environment_id=validated_env_id,
        api_key=api_key,
        target_id=target_id,
        scenario_ids=scenario_ids,
    )


def load_live_provider_lane_config(
    environ: Mapping[str, str] | None = None,
) -> LiveProviderLaneConfig | None:
    """Return validated live-provider config when LIVE_VIEW_LIVE=1, else None."""
    env = os.environ if environ is None else environ
    if not is_live_provider_lane_enabled(env):
        return None

    errors: list[str] = []
    base_url = str(env.get(LIVE_VIEW_BASE_URL_ENV_VAR, "")).strip().rstrip("/")
    if not base_url:
        errors.append(f"{LIVE_VIEW_BASE_URL_ENV_VAR} is required")
    else:
        parsed_base = urlsplit(base_url)
        if parsed_base.scheme not in {"http", "https"} or not parsed_base.netloc:
            errors.append(f"{LIVE_VIEW_BASE_URL_ENV_VAR} must be a valid http(s) URL")

    auth_token = str(env.get(LIVE_VIEW_AUTH_TOKEN_ENV_VAR, "")).strip()
    if not auth_token:
        errors.append(f"{LIVE_VIEW_AUTH_TOKEN_ENV_VAR} is required")

    workspace_id_raw = str(env.get(LIVE_VIEW_WORKSPACE_ID_ENV_VAR, "")).strip()
    workspace_id = (
        _parse_uuid(workspace_id_raw, LIVE_VIEW_WORKSPACE_ID_ENV_VAR, errors)
        if workspace_id_raw
        else None
    )

    scenario_count = _parse_positive_int(
        env, LIVE_VIEW_SCENARIO_COUNT_ENV_VAR, DEFAULT_SCENARIO_COUNT, errors
    )
    poll_interval_seconds = _parse_positive_float(
        env,
        LIVE_VIEW_POLL_INTERVAL_ENV_VAR,
        DEFAULT_POLL_INTERVAL_SECONDS,
        errors,
    )
    run_timeout_seconds = _parse_positive_float(
        env, LIVE_VIEW_RUN_TIMEOUT_ENV_VAR, DEFAULT_RUN_TIMEOUT_SECONDS, errors
    )
    stop_timeout_seconds = _parse_positive_float(
        env, LIVE_VIEW_STOP_TIMEOUT_ENV_VAR, DEFAULT_STOP_TIMEOUT_SECONDS, errors
    )
    http_timeout_seconds = _parse_positive_float(
        env, LIVE_VIEW_HTTP_TIMEOUT_ENV_VAR, DEFAULT_HTTP_TIMEOUT_SECONDS, errors
    )
    ws_timeout_seconds = _parse_positive_float(
        env, LIVE_VIEW_WS_TIMEOUT_ENV_VAR, DEFAULT_WS_TIMEOUT_SECONDS, errors
    )
    check_share = _parse_bool_flag(env, LIVE_VIEW_CHECK_SHARE_ENV_VAR, True, errors)
    require_livekit_listen = _parse_bool_flag(
        env, LIVE_VIEW_REQUIRE_LIVEKIT_LISTEN_ENV_VAR, False, errors
    )
    verify_raw_db_events = _parse_bool_flag(
        env, LIVE_VIEW_VERIFY_RAW_DB_EVENTS_ENV_VAR, False, errors
    )
    raw_events_db_url_raw = str(
        env.get(LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR, "")
    ).strip()
    raw_events_db_url: str | None = None
    if raw_events_db_url_raw:
        parsed_db = urlsplit(raw_events_db_url_raw)
        if (
            parsed_db.scheme not in {"postgres", "postgresql"}
            or not parsed_db.hostname
            or not parsed_db.path.strip("/")
        ):
            errors.append(
                f"{LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR} must be a valid "
                "postgres:// or postgresql:// DSN with host and database name"
            )
        else:
            raw_events_db_url = raw_events_db_url_raw

    if not verify_raw_db_events and raw_events_db_url is None:
        errors.append(
            "Raw persisted event T17 inspection is required: set "
            f"{LIVE_VIEW_RAW_EVENTS_DB_URL_ENV_VAR} or "
            f"{LIVE_VIEW_VERIFY_RAW_DB_EVENTS_ENV_VAR}=1"
        )

    server_log_paths = _parse_server_log_paths(env, errors)
    server_log_query_url_raw = str(
        env.get(LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR, "")
    ).strip()
    server_log_query_url: str | None = None
    if server_log_query_url_raw:
        parsed_log_url = urlsplit(server_log_query_url_raw)
        if parsed_log_url.scheme not in {"http", "https"} or not parsed_log_url.netloc:
            errors.append(
                f"{LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR} must be a valid http(s) URL"
            )
        else:
            server_log_query_url = server_log_query_url_raw

    server_log_auth_token_raw = str(
        env.get(LIVE_VIEW_SERVER_LOG_AUTH_TOKEN_ENV_VAR, "")
    ).strip()
    server_log_auth_token = server_log_auth_token_raw or None

    has_server_log_path_error = any(
        LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR in err for err in errors
    )
    has_server_log_url_error = any(
        LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR in err for err in errors
    )
    if (
        not server_log_paths
        and server_log_query_url is None
        and not has_server_log_path_error
        and not has_server_log_url_error
    ):
        errors.append(
            "Server/worker log T17 inspection is required: set "
            f"{LIVE_VIEW_SERVER_LOG_QUERY_URL_ENV_VAR} or "
            f"{LIVE_VIEW_SERVER_LOG_PATHS_ENV_VAR}"
        )

    requested_providers = _parse_requested_providers(env, errors)
    providers: dict[LiveProviderName, ProviderTargetConfig] = {}

    for provider_name in requested_providers:
        target = _load_provider_config(
            env,
            PROVIDER_ENV_SPECS[provider_name],
            scenario_count=scenario_count,
            required=True,
            errors=errors,
        )
        if target is not None:
            providers[provider_name] = target

    if errors:
        joined = "; ".join(errors)
        raise LiveProviderConfigError(
            f"{LIVE_VIEW_LIVE_ENV_VAR}=1 configuration invalid: {joined}"
        )

    return LiveProviderLaneConfig(
        base_url=base_url,
        auth_token=auth_token,
        workspace_id=workspace_id,
        providers=providers,
        scenario_count=scenario_count,
        poll_interval_seconds=poll_interval_seconds,
        run_timeout_seconds=run_timeout_seconds,
        stop_timeout_seconds=stop_timeout_seconds,
        http_timeout_seconds=http_timeout_seconds,
        ws_timeout_seconds=ws_timeout_seconds,
        check_share=check_share,
        require_livekit_listen=require_livekit_listen,
        verify_raw_db_events=verify_raw_db_events or raw_events_db_url is not None,
        raw_events_db_url=raw_events_db_url,
        server_log_paths=server_log_paths,
        server_log_query_url=server_log_query_url,
        server_log_auth_token=server_log_auth_token,
    )


class RequestsHttpTransport:
    """Live HTTP transport backed by requests.Session with explicit timeouts."""

    def __init__(self, session: requests.Session | None = None) -> None:
        self._session = session or requests.Session()

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> HttpResponse:
        response = self._session.request(
            method=method.upper(),
            url=url,
            headers=dict(headers) if headers is not None else None,
            json=dict(json_body) if json_body is not None else None,
            params=dict(params) if params is not None else None,
            timeout=timeout_seconds,
        )
        parsed_body: Any = None
        if response.text:
            try:
                parsed_body = response.json()
            except ValueError:
                parsed_body = None
        return HttpResponse(
            status_code=response.status_code,
            body=parsed_body,
            text=response.text,
        )


class DefaultWebSocketProbe:
    """Verifies a real TLS WebSocket handshake without logging capability URLs."""

    def verify_handshake(
        self,
        url: str,
        *,
        timeout_seconds: float = DEFAULT_WS_TIMEOUT_SECONDS,
    ) -> WebSocketHandshakeResult:
        try:
            validated_url = validate_wss_url(url, field_name="listen.url")
        except ListenLiveError as exc:
            return WebSocketHandshakeResult(connected=False, error=str(exc))

        try:
            with websocket_connect(
                validated_url,
                open_timeout=timeout_seconds,
                close_timeout=min(timeout_seconds, 5.0),
            ) as connection:
                return WebSocketHandshakeResult(
                    connected=True,
                    subprotocol=connection.subprotocol,
                )
        except (OSError, TimeoutError, ValueError, WebSocketException) as exc:
            redacted = redact_capability_url(validated_url)
            return WebSocketHandshakeResult(
                connected=False,
                error=f"{type(exc).__name__} connecting to {redacted}",
            )


_RAW_EVENTS_SELECT_SQL = (
    "SELECT e.event_id, e.event_type, e.payload, e.rejection_message "
    "FROM simulate_hosted_harness_event e "
    "INNER JOIN simulate_hosted_harness_attempt a ON a.id = e.attempt_id "
    "INNER JOIN simulate_hosted_harness_job j ON j.id = a.job_id "
    "WHERE j.test_execution_id = %s "
    "ORDER BY e.sequence ASC"
)
_RAW_EVENTS_PREFLIGHT_SQL = f"{_RAW_EVENTS_SELECT_SQL} LIMIT 0"


class PsycopgRawEventInspector:
    """Reads raw persisted HostedHarnessEvent rows over a read-only PostgreSQL DSN."""

    def __init__(self, db_url: str, *, connect_timeout_seconds: int = 10) -> None:
        self._db_url = db_url
        self._connect_timeout_seconds = connect_timeout_seconds

    def _connect(self) -> Any:
        import psycopg

        return psycopg.connect(
            self._db_url,
            connect_timeout=self._connect_timeout_seconds,
            options="-c default_transaction_read_only=on",
        )

    def check_available(self) -> None:
        import psycopg

        try:
            with self._connect() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(_RAW_EVENTS_PREFLIGHT_SQL, (uuid.UUID(int=0),))
                    cursor.fetchall()
        except (psycopg.Error, OSError) as exc:
            raise LiveProviderLaneError(
                "Raw DB T17 inspector failed table/permission preflight "
                f"({type(exc).__name__})"
            ) from None

    def load_raw_events(self, test_execution_id: str) -> Sequence[Mapping[str, Any]]:
        import psycopg

        execution_uuid = uuid.UUID(test_execution_id)
        try:
            with self._connect() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(_RAW_EVENTS_SELECT_SQL, (execution_uuid,))
                    rows = cursor.fetchall()
        except (psycopg.Error, OSError) as exc:
            raise LiveProviderLaneError(
                "Raw DB T17 inspector failed querying HostedHarnessEvent rows "
                f"({type(exc).__name__})"
            ) from None
        return [
            {
                "event_id": row[0],
                "event_type": row[1],
                "payload": row[2],
                "rejection_message": row[3],
            }
            for row in rows
        ]


class DjangoOrmRawEventInspector:
    """Reads raw persisted HostedHarnessEvent rows directly from PostgreSQL."""

    def check_available(self) -> None:
        from django.db import DatabaseError

        from simulate.models.hosted_harness import HostedHarnessEvent

        try:
            list(
                HostedHarnessEvent.no_workspace_objects.filter(
                    attempt__job__test_execution_id=uuid.UUID(int=0)
                ).values("event_id", "event_type", "payload", "rejection_message")[:1]
            )
        except DatabaseError as exc:
            raise LiveProviderLaneError(
                "Django ORM raw DB T17 inspector failed table/permission preflight "
                f"({type(exc).__name__})"
            ) from None

    def load_raw_events(self, test_execution_id: str) -> Sequence[Mapping[str, Any]]:
        from simulate.models.hosted_harness import HostedHarnessEvent

        execution_uuid = uuid.UUID(test_execution_id)
        return list(
            HostedHarnessEvent.no_workspace_objects.filter(
                attempt__job__test_execution_id=execution_uuid
            )
            .order_by("sequence")
            .values("event_id", "event_type", "payload", "rejection_message")
        )


class FileServerLogReader:
    """Reads configured platform/worker log files for T17 leak inspection."""

    def __init__(self, paths: Sequence[str]) -> None:
        self._paths = tuple(paths)

    def check_available(self) -> None:
        if not self._paths:
            raise LiveProviderLaneError(
                "Server log T17 reader has no configured log paths"
            )
        for log_path in self._paths:
            if not Path(log_path).is_file():
                raise LiveProviderLaneError(
                    f"Server log T17 path is missing or unreadable: {log_path}"
                )

    def read_log_lines(self, test_execution_id: str) -> Sequence[str]:
        del test_execution_id
        lines: list[str] = []
        for log_path in self._paths:
            content = Path(log_path).read_text(encoding="utf-8", errors="replace")
            lines.extend(content.splitlines())
        return lines


class HttpServerLogReader:
    """Queries a remote HTTP JSON log endpoint returning {'lines': [...]} for T17."""

    def __init__(
        self,
        query_url: str,
        *,
        http_transport: HttpTransport,
        auth_token: str | None = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._query_url = query_url
        self._http = http_transport
        self._auth_token = auth_token
        self._timeout_seconds = timeout_seconds

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self._auth_token:
            headers["Authorization"] = f"Bearer {self._auth_token}"
        return headers

    @staticmethod
    def _parse_log_lines_payload(response: HttpResponse, *, stage: str) -> list[str]:
        if response.status_code != 200:
            raise LiveProviderLaneError(
                f"Server log T17 query endpoint {stage} failed with HTTP "
                f"{response.status_code}"
            )
        if not isinstance(response.body, Mapping):
            raise LiveProviderLaneError(
                f"Server log T17 query endpoint {stage} must return a JSON object "
                "with a 'lines' list"
            )
        raw_lines = response.body.get("lines")
        if not isinstance(raw_lines, list) or not all(
            isinstance(item, str) for item in raw_lines
        ):
            raise LiveProviderLaneError(
                f"Server log T17 query endpoint {stage} response field 'lines' "
                "must be a list of strings"
            )
        return list(raw_lines)

    def check_available(self) -> None:
        response = self._http.request(
            "GET",
            self._query_url,
            headers=self._headers(),
            params={"execution_id": "preflight"},
            timeout_seconds=self._timeout_seconds,
        )
        self._parse_log_lines_payload(response, stage="preflight")

    def read_log_lines(self, test_execution_id: str) -> Sequence[str]:
        response = self._http.request(
            "GET",
            self._query_url,
            headers=self._headers(),
            params={"execution_id": test_execution_id},
            timeout_seconds=self._timeout_seconds,
        )
        return self._parse_log_lines_payload(response, stage="query")


def validate_wss_url(url: Any, *, field_name: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ListenLiveError(f"{field_name} must be a non-empty wss:// URL")
    candidate = url.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme != "wss" or not parsed.netloc:
        raise ListenLiveError(
            f"{field_name} must use wss:// with a valid host "
            f"(got scheme={parsed.scheme!r})"
        )
    return candidate


def validate_livekit_listen_payload(
    listen: Mapping[str, Any],
    *,
    now_epoch: float | None = None,
) -> LiveKitTokenClaims:
    """Validate universal LiveKit Listen Live payload (mode == 'livekit')."""
    if listen.get("available") is not True:
        raise ListenLiveError(
            f"LiveKit listen must have available=True, got {listen.get('available')!r}"
        )
    if listen.get("mode") != LiveListenTransportMode.LIVEKIT.value:
        raise ListenLiveError(
            f"LiveKit listen must have mode={LiveListenTransportMode.LIVEKIT.value!r}, "
            f"got {listen.get('mode')!r}"
        )
    validate_wss_url(listen.get("livekit_url"), field_name="listen.livekit_url")

    token = listen.get("livekit_token")
    if not isinstance(token, str) or not token.strip():
        raise ListenLiveError("listen.livekit_token must be a non-empty JWT string")

    try:
        claims = jwt.decode(
            token.strip(),
            options={"verify_signature": False, "verify_exp": False},
        )
    except jwt.InvalidTokenError as exc:
        raise ListenLiveError("listen.livekit_token is not a valid JWT") from exc

    if not isinstance(claims, Mapping):
        raise ListenLiveError("listen.livekit_token payload must be a JSON object")

    video = claims.get("video")
    if not isinstance(video, Mapping):
        raise ListenLiveError("listen.livekit_token is missing video grants")

    room_join = video.get("roomJoin")
    room = video.get("room")
    can_subscribe = video.get("canSubscribe")
    can_publish = video.get("canPublish")
    can_publish_data = video.get("canPublishData")
    hidden = video.get("hidden")

    if room_join is not True:
        raise ListenLiveError("LiveKit viewer JWT must grant video.roomJoin=True")
    if not isinstance(room, str) or not room.strip():
        raise ListenLiveError("LiveKit viewer JWT must specify a non-empty video.room")
    if can_subscribe is not True:
        raise ListenLiveError("LiveKit viewer JWT must grant video.canSubscribe=True")
    if can_publish is not False:
        raise ListenLiveError("LiveKit viewer JWT must enforce video.canPublish=False")
    if can_publish_data is not False:
        raise ListenLiveError(
            "LiveKit viewer JWT must enforce video.canPublishData=False"
        )
    if hidden is not True:
        raise ListenLiveError("LiveKit viewer JWT must enforce video.hidden=True")

    exp_raw = claims.get("exp")
    if not isinstance(exp_raw, (int, float)) or isinstance(exp_raw, bool):
        raise ListenLiveError("LiveKit viewer JWT must include a numeric exp claim")
    exp_epoch = float(exp_raw)
    current_epoch = time.time() if now_epoch is None else now_epoch
    if exp_epoch <= current_epoch:
        raise ListenLiveError("LiveKit viewer JWT is already expired")

    issued_raw = claims.get("nbf") if "nbf" in claims else claims.get("iat")
    if isinstance(issued_raw, (int, float)) and not isinstance(issued_raw, bool):
        ttl_seconds = exp_epoch - float(issued_raw)
        if ttl_seconds <= 0 or ttl_seconds > MAX_LIVEKIT_TOKEN_TTL_SECONDS:
            raise ListenLiveError(
                "LiveKit viewer JWT TTL must be in "
                f"(0, {MAX_LIVEKIT_TOKEN_TTL_SECONDS}]s, got {ttl_seconds:.1f}s"
            )

    subject_raw = claims.get("sub")
    subject = str(subject_raw) if isinstance(subject_raw, str) else None
    return LiveKitTokenClaims(
        room=room.strip(),
        subject=subject,
        hidden=True,
        can_subscribe=True,
        can_publish=False,
        can_publish_data=False,
        room_join=True,
        expires_at_epoch=exp_epoch,
    )


def validate_snapshot_invariants(snapshot: Mapping[str, Any]) -> None:
    """Enforce frozen Live View count and state/verdict invariants."""
    run = snapshot.get("run")
    trials = snapshot.get("trials")
    if not isinstance(run, Mapping) or not isinstance(trials, list):
        raise SnapshotInvariantError(
            "Snapshot must contain object 'run' and list 'trials'"
        )

    counts = run.get("counts")
    critical = run.get("critical")
    if not isinstance(counts, Mapping) or not isinstance(critical, Mapping):
        raise SnapshotInvariantError(
            "Snapshot run must contain 'counts' and 'critical'"
        )

    done = int(counts["done"])
    passed = int(counts["passed"])
    failed = int(counts["failed"])
    not_scored = int(counts["not_scored"])
    total = int(counts["total"])
    queued = int(counts["queued"])
    running = int(counts["running"])
    grading = int(counts["grading"])
    interrupted = int(counts["interrupted"])
    not_started = int(counts["not_started"])

    if done != passed + failed + not_scored:
        raise SnapshotInvariantError(
            f"Count invariant violated: done={done} != passed({passed}) + "
            f"failed({failed}) + not_scored({not_scored})"
        )
    summed_total = queued + running + grading + done + interrupted + not_started
    if total != summed_total:
        raise SnapshotInvariantError(
            f"Count invariant violated: total={total} != summed({summed_total})"
        )

    critical_total = int(critical["total"])
    critical_passed = int(critical["passed"])
    critical_failed = int(critical["failed"])
    if critical_passed + critical_failed > critical_total:
        raise SnapshotInvariantError(
            f"Critical count invariant violated: passed({critical_passed}) + "
            f"failed({critical_failed}) > total({critical_total})"
        )

    for trial in trials:
        if not isinstance(trial, Mapping):
            raise SnapshotInvariantError("Snapshot trial row must be an object")
        state = trial.get("state")
        verdict = trial.get("verdict")
        scenario_key = trial.get("scenario_key")
        if state == LiveTrialState.DONE.value:
            if verdict not in _VALID_TRIAL_VERDICT_VALUES:
                raise SnapshotInvariantError(
                    f"Done trial {scenario_key!r} must have valid verdict, "
                    f"got {verdict!r}"
                )
        elif verdict is not None:
            raise SnapshotInvariantError(
                f"Non-done trial {scenario_key!r} (state={state!r}) "
                f"must have verdict=None, got {verdict!r}"
            )


def validate_finished_only_results(snapshot: Mapping[str, Any]) -> tuple[int, int]:
    """Assert stopped runs expose finished trials as done and unfinished cleanly."""
    validate_snapshot_invariants(snapshot)
    trials = snapshot["trials"]
    finished_count = 0
    unfinished_count = 0

    for trial in trials:
        state = trial.get("state")
        scenario_key = trial.get("scenario_key")
        if state in _ACTIVE_TRIAL_STATES:
            raise StopConfirmationError(
                f"Stopped run still has active trial {scenario_key!r} in state={state!r}"
            )
        if state == LiveTrialState.DONE.value:
            finished_count += 1
        elif state in _UNFINISHED_TRIAL_STATES:
            if trial.get("verdict") is not None:
                raise StopConfirmationError(
                    f"Unfinished trial {scenario_key!r} must not carry a verdict"
                )
            unfinished_count += 1
        else:
            raise StopConfirmationError(
                f"Unexpected trial state {state!r} in stopped run"
            )

    return finished_count, unfinished_count


def _validate_turn_entries(turns: Any) -> int:
    if not isinstance(turns, list) or not turns:
        return 0
    previous_turn_index = -1
    for entry in turns:
        if not isinstance(entry, Mapping):
            raise LiveTurnsAssertionError("Live turn entry must be an object")
        turn_index = entry.get("turn")
        if (
            not isinstance(turn_index, int)
            or isinstance(turn_index, bool)
            or turn_index < 0
            or turn_index < previous_turn_index
        ):
            raise LiveTurnsAssertionError(
                "Live turn index must be non-negative and monotonic, "
                f"got {turn_index!r}"
            )
        previous_turn_index = turn_index
        role = entry.get("role")
        if role not in _VALID_TURN_ROLE_VALUES:
            raise LiveTurnsAssertionError(f"Invalid live turn role {role!r}")
        text = entry.get("text")
        tool_calls = entry.get("tool_calls")
        has_text = isinstance(text, str) and bool(text.strip())
        has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
        if not has_text and not has_tools:
            raise LiveTurnsAssertionError(
                f"Live turn {turn_index} must carry non-empty text or tool_calls"
            )
    return len(turns)


def _find_forbidden_keys(
    value: Any,
    *,
    forbidden_keys: frozenset[str],
    path: str = "",
) -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, nested in value.items():
            key_str = str(key)
            current_path = f"{path}.{key_str}" if path else key_str
            if key_str in forbidden_keys:
                found.append(current_path)
            found.extend(
                _find_forbidden_keys(
                    nested, forbidden_keys=forbidden_keys, path=current_path
                )
            )
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(
                _find_forbidden_keys(
                    item, forbidden_keys=forbidden_keys, path=f"{path}[{index}]"
                )
            )
    return found


def _assert_no_secret_substring(
    haystack: str,
    *,
    forbidden_secrets: Sequence[str],
    surface: str,
) -> None:
    for index, secret in enumerate(forbidden_secrets):
        if secret and secret in haystack:
            raise ListenLeakError(
                f"Secret #{index + 1} leaked into {surface} (value redacted)"
            )


def assert_no_secret_leak_in_events(
    events: Sequence[Mapping[str, Any]],
    *,
    forbidden_secrets: Sequence[str],
) -> None:
    """Assert T17 containment across all /live/events/ records."""
    for event in events:
        event_type = event.get("type")
        if event_type == "log":
            raise SnapshotInvariantError(
                "Internal 'log' event must never appear in /live/events/"
            )
        if event_type == LiveViewEventType.CALL_MONITOR.value:
            payload = event.get("payload")
            if not isinstance(payload, Mapping) or payload.get("redacted") is not True:
                raise ListenLeakError(
                    "call_monitor event in /live/events/ must have payload.redacted=True"
                )
            leaked_keys = sorted(
                key
                for key in FORBIDDEN_EVENT_LISTEN_KEYS
                if payload.get(key) not in (None, "")
            )
            if leaked_keys:
                joined_keys = ", ".join(leaked_keys)
                raise ListenLeakError(
                    "call_monitor event in /live/events/ exposed unredacted key(s): "
                    f"{joined_keys}"
                )
        serialized = json.dumps(event, sort_keys=True, default=str)
        _assert_no_secret_substring(
            serialized,
            forbidden_secrets=forbidden_secrets,
            surface=f"/live/events/ (seq={event.get('seq')!r}, type={event_type!r})",
        )


def assert_no_secret_leak_in_share_payload(
    share_payload: Mapping[str, Any],
    *,
    forbidden_secrets: Sequence[str],
) -> None:
    """Assert T17 containment and finished-only results on public share report."""
    forbidden_paths = sorted(
        _find_forbidden_keys(share_payload, forbidden_keys=FORBIDDEN_SHARE_KEYS)
    )
    if forbidden_paths:
        joined_paths = ", ".join(forbidden_paths)
        raise ListenLeakError(
            f"Public share payload exposed forbidden listen key(s): {joined_paths}"
        )
    serialized = json.dumps(share_payload, sort_keys=True, default=str)
    _assert_no_secret_substring(
        serialized,
        forbidden_secrets=forbidden_secrets,
        surface="public share payload",
    )

    trials = share_payload.get("trials")
    if isinstance(trials, list):
        for trial in trials:
            if not isinstance(trial, Mapping):
                continue
            state = trial.get("state")
            if state in _ACTIVE_TRIAL_STATES:
                raise ListenLeakError(
                    f"Public share payload included active trial in state={state!r}"
                )
            if state in _UNFINISHED_TRIAL_STATES and trial.get("verdict") is not None:
                raise ListenLeakError(
                    "Public share payload included a verdict on an unfinished trial"
                )


def assert_no_secret_leak_in_raw_persisted_events(
    raw_events: Sequence[Mapping[str, Any]],
    *,
    forbidden_secrets: Sequence[str],
) -> None:
    """Assert T17 containment across raw persisted HostedHarnessEvent DB rows."""
    for row in raw_events:
        event_id = row.get("event_id")
        event_type = row.get("event_type")
        payload = row.get("payload")
        if event_type == LiveViewEventType.CALL_MONITOR.value:
            if not isinstance(payload, Mapping) or payload.get("redacted") is not True:
                raise ListenLeakError(
                    "Persisted call_monitor HostedHarnessEvent must store "
                    f"payload.redacted=True (event_id={event_id!r})"
                )
            leaked_keys = sorted(
                key
                for key in FORBIDDEN_EVENT_LISTEN_KEYS
                if payload.get(key) not in (None, "")
            )
            if leaked_keys:
                joined_keys = ", ".join(leaked_keys)
                raise ListenLeakError(
                    "Persisted call_monitor HostedHarnessEvent exposed unredacted "
                    f"key(s): {joined_keys}"
                )
        serialized = json.dumps(
            {
                "payload": payload,
                "rejection_message": row.get("rejection_message"),
            },
            sort_keys=True,
            default=str,
        )
        _assert_no_secret_substring(
            serialized,
            forbidden_secrets=forbidden_secrets,
            surface=(
                "persisted HostedHarnessEvent "
                f"(event_id={event_id!r}, event_type={event_type!r})"
            ),
        )


def assert_no_secret_leak_in_logs(
    log_messages: Sequence[str],
    *,
    forbidden_secrets: Sequence[str],
    surface: str = "runner logs",
) -> None:
    """Assert T17 containment across captured client or server/worker logs."""
    joined_logs = "\n".join(log_messages)
    _assert_no_secret_substring(
        joined_logs,
        forbidden_secrets=forbidden_secrets,
        surface=surface,
    )


class LiveProviderLaneRunner:
    """Executes a 3-scenario live-provider verification run against the platform API."""

    def __init__(
        self,
        config: LiveProviderLaneConfig,
        *,
        http_transport: HttpTransport | None = None,
        ws_probe: WebSocketProbe | None = None,
        raw_event_inspector: RawEventInspector | None = None,
        server_log_reader: ServerLogReader | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        now_epoch_fn: Callable[[], float] = time.time,
        preflight_provider: bool = True,
    ) -> None:
        self._config = config
        self._http = http_transport or RequestsHttpTransport()
        self._ws_probe = ws_probe or DefaultWebSocketProbe()
        if raw_event_inspector is not None:
            self._raw_event_inspector: RawEventInspector | None = raw_event_inspector
        elif config.raw_events_db_url is not None:
            self._raw_event_inspector = PsycopgRawEventInspector(
                config.raw_events_db_url,
                connect_timeout_seconds=max(1, int(config.http_timeout_seconds)),
            )
        elif config.verify_raw_db_events:
            self._raw_event_inspector = DjangoOrmRawEventInspector()
        else:
            self._raw_event_inspector = None

        if server_log_reader is not None:
            self._server_log_reader: ServerLogReader | None = server_log_reader
        elif config.server_log_query_url is not None:
            self._server_log_reader = HttpServerLogReader(
                config.server_log_query_url,
                http_transport=self._http,
                auth_token=config.server_log_auth_token,
                timeout_seconds=config.http_timeout_seconds,
            )
        elif config.server_log_paths:
            self._server_log_reader = FileServerLogReader(config.server_log_paths)
        else:
            self._server_log_reader = None
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._now_epoch = now_epoch_fn
        self._preflight_provider = preflight_provider

    def _platform_headers(
        self,
        *,
        authenticated: bool = True,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if authenticated:
            headers["Authorization"] = f"Bearer {self._config.auth_token}"
            if self._config.workspace_id:
                headers["X-Workspace-Id"] = self._config.workspace_id
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _platform_url(self, path: str) -> str:
        return f"{self._config.base_url}/{path.lstrip('/')}"

    def _preflight_target_provider(self, target: ProviderTargetConfig) -> None:
        encoded_target_id = quote(target.target_id, safe="")
        if target.provider == LiveProviderName.VAPI:
            url = f"{VAPI_API_BASE_URL}/assistant/{encoded_target_id}"
        else:
            url = f"{RETELL_API_BASE_URL}/get-agent/{encoded_target_id}"

        response = self._http.request(
            "GET",
            url,
            headers={
                "Authorization": f"Bearer {target.api_key}",
                "Accept": "application/json",
            },
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if response.status_code != 200:
            raise ProviderPreflightError(
                f"{target.provider.value} provider preflight failed with HTTP "
                f"{response.status_code} for target={target.target_id!r}"
            )
        logger.info(
            "Live provider preflight succeeded for provider=%s target=%s",
            target.provider.value,
            target.target_id,
        )

    def _resolve_scenario_ids(self, target: ProviderTargetConfig) -> list[str]:
        expected_count = self._config.scenario_count
        if target.scenario_ids is not None:
            distinct_ids = list(dict.fromkeys(target.scenario_ids))
            if len(distinct_ids) != len(target.scenario_ids):
                raise LiveProviderConfigError(
                    f"{target.provider.value} scenario_ids must be distinct"
                )
            if len(distinct_ids) != expected_count:
                raise LiveProviderConfigError(
                    f"{target.provider.value} requires exactly {expected_count} "
                    f"distinct scenario ID(s), got {len(distinct_ids)}"
                )
            return distinct_ids

        response = self._http.request(
            "GET",
            self._platform_url(
                f"/simulate/api/harness-environments/{target.environment_id}/"
            ),
            headers=self._platform_headers(),
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if response.status_code != 200 or not isinstance(response.body, Mapping):
            raise LiveProviderLaneError(
                f"Failed to fetch environment {target.environment_id} to select "
                f"{expected_count} scenarios: HTTP {response.status_code}"
            )
        scenarios = response.body.get("scenarios")
        if not isinstance(scenarios, list):
            raise LiveProviderLaneError(
                f"Environment {target.environment_id} detail missing scenarios list"
            )

        selected: list[str] = []
        seen: set[str] = set()
        for entry in scenarios:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("status") or "").strip().lower() == "archived":
                continue
            scenario_key = entry.get("scenario_key")
            if not isinstance(scenario_key, str) or not scenario_key.strip():
                continue
            normalized_key = scenario_key.strip()
            if normalized_key in seen:
                continue
            seen.add(normalized_key)
            selected.append(normalized_key)
            if len(selected) == expected_count:
                break

        if len(selected) != expected_count:
            raise LiveProviderLaneError(
                f"Environment {target.environment_id} has only {len(selected)} "
                f"distinct runnable scenario(s); need exactly {expected_count}"
            )
        return selected

    def _submit_run(
        self,
        target: ProviderTargetConfig,
        selected_scenario_ids: Sequence[str],
    ) -> tuple[str, Mapping[str, Any]]:
        payload: dict[str, Any] = {
            "trials": 1,
            "scenario_ids": list(selected_scenario_ids),
        }

        response = self._http.request(
            "POST",
            self._platform_url(
                f"/simulate/api/harness-environments/{target.environment_id}/run/"
            ),
            headers=self._platform_headers(idempotency_key=str(uuid.uuid4())),
            json_body=payload,
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if response.status_code != 202 or not isinstance(response.body, Mapping):
            raise LiveProviderLaneError(
                f"Failed to start {target.provider.value} run: "
                f"HTTP {response.status_code}"
            )
        if (
            response.body.get("code")
            == RunSubmitOutcomeCode.RUN_SUBMIT_UNCONFIRMED.value
        ):
            raise LiveProviderLaneError(
                f"{target.provider.value} run submit returned run_submit_unconfirmed"
            )

        test_execution_id = response.body.get("test_execution_id")
        if not isinstance(test_execution_id, str) or not test_execution_id.strip():
            raise LiveProviderLaneError("Run start response missing test_execution_id")
        return test_execution_id.strip(), response.body

    def _validate_started_run(
        self,
        target: ProviderTargetConfig,
        test_execution_id: str,
        body: Mapping[str, Any],
    ) -> int:
        scenario_count = body.get("scenario_count")
        if (
            not isinstance(scenario_count, int)
            or isinstance(scenario_count, bool)
            or scenario_count != self._config.scenario_count
        ):
            raise LiveProviderLaneError(
                f"Expected exact scenario_count={self._config.scenario_count} for "
                f"{target.provider.value}, got scenario_count={scenario_count!r}"
            )
        total_calls = body.get("total_calls")
        if (
            not isinstance(total_calls, int)
            or isinstance(total_calls, bool)
            or total_calls != self._config.scenario_count
        ):
            raise LiveProviderLaneError(
                f"Expected exact total_calls={self._config.scenario_count} for "
                f"{target.provider.value}, got total_calls={total_calls!r}"
            )
        logger.info(
            "Started live provider run provider=%s execution_id=%s scenarios=%d",
            target.provider.value,
            test_execution_id,
            scenario_count,
        )
        return scenario_count

    def _fetch_snapshot(self, test_execution_id: str) -> Mapping[str, Any]:
        response = self._http.request(
            "GET",
            self._platform_url(
                f"/simulate/v3/test-executions/{test_execution_id}/live/"
            ),
            headers=self._platform_headers(),
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if response.status_code != 200 or not isinstance(response.body, Mapping):
            raise LiveProviderLaneError(
                f"GET /live/ failed with HTTP {response.status_code}"
            )
        validate_snapshot_invariants(response.body)
        return response.body

    def _drain_events(
        self,
        test_execution_id: str,
        *,
        cursor: str,
        last_seq: int,
    ) -> tuple[list[Mapping[str, Any]], str, int]:
        collected: list[Mapping[str, Any]] = []
        current_cursor = cursor
        highest_seq = last_seq

        for _ in range(MAX_EVENT_PAGES_PER_DRAIN):
            params: dict[str, str] = {"limit": "200"}
            if current_cursor:
                params["after"] = current_cursor
            response = self._http.request(
                "GET",
                self._platform_url(
                    f"/simulate/v3/test-executions/{test_execution_id}/live/events/"
                ),
                headers=self._platform_headers(),
                params=params,
                timeout_seconds=self._config.http_timeout_seconds,
            )
            if response.status_code != 200 or not isinstance(response.body, Mapping):
                raise LiveProviderLaneError(
                    f"GET /live/events/ failed with HTTP {response.status_code}"
                )
            events = response.body.get("events")
            if not isinstance(events, list):
                raise SnapshotInvariantError(
                    "/live/events/ response must contain a list 'events'"
                )
            for event in events:
                if not isinstance(event, Mapping):
                    raise SnapshotInvariantError("Event entry must be an object")
                seq = event.get("seq")
                if (
                    not isinstance(seq, int)
                    or isinstance(seq, bool)
                    or seq <= highest_seq
                ):
                    raise SnapshotInvariantError(
                        "/live/events/ seq must strictly increase: "
                        f"got {seq!r} after {highest_seq}"
                    )
                highest_seq = seq
                collected.append(event)

            next_cursor = response.body.get("cursor")
            if isinstance(next_cursor, str) and next_cursor:
                current_cursor = next_cursor
            if not response.body.get("has_more"):
                break

        return collected, current_cursor, highest_seq

    def _fetch_trial_evidence(
        self,
        test_execution_id: str,
        call_execution_id: str,
    ) -> Mapping[str, Any]:
        response = self._http.request(
            "GET",
            self._platform_url(
                f"/simulate/v3/test-executions/{test_execution_id}"
                f"/live/trials/{call_execution_id}/"
            ),
            headers=self._platform_headers(),
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if response.status_code != 200 or not isinstance(response.body, Mapping):
            raise LiveProviderLaneError(
                f"GET /live/trials/{call_execution_id}/ failed with HTTP "
                f"{response.status_code}"
            )
        return response.body

    def _cancel_run(self, test_execution_id: str) -> None:
        response = self._http.request(
            "POST",
            self._platform_url(
                f"/simulate/test-executions/{test_execution_id}/cancel/"
            ),
            headers=self._platform_headers(),
            json_body={},
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if response.status_code != 200 or not isinstance(response.body, Mapping):
            raise StopConfirmationError(
                f"POST /cancel/ failed with HTTP {response.status_code}"
            )
        if response.body.get("success") is not True:
            raise StopConfirmationError(
                f"POST /cancel/ returned success={response.body.get('success')!r}"
            )
        logger.info("Requested mid-run stop for execution_id=%s", test_execution_id)

    def _best_effort_cancel(self, test_execution_id: str) -> None:
        try:
            self._cancel_run(test_execution_id)
        except (OSError, requests.RequestException, LiveProviderLaneError) as exc:
            logger.warning(
                "Best-effort cleanup cancel failed for execution_id=%s (%s)",
                test_execution_id,
                type(exc).__name__,
            )

    def _verify_livekit_listen(
        self,
        *,
        provider: LiveProviderName,
        listen: Mapping[str, Any],
        observed_secrets: list[str],
    ) -> ListenLiveObservation:
        claims = validate_livekit_listen_payload(listen, now_epoch=self._now_epoch())
        token = str(listen["livekit_token"]).strip()
        observed_secrets.append(token)
        redacted = redact_capability_url(str(listen["livekit_url"]))
        logger.info(
            "Verified LiveKit Listen Live token for provider=%s room=%s host=%s",
            provider.value,
            claims.room,
            redacted,
        )
        return ListenLiveObservation(
            outcome=ListenCheckOutcome.LIVEKIT_TOKEN_VERIFIED,
            mode=LiveListenTransportMode.LIVEKIT.value,
            redacted_url=redacted,
            ws_handshake_ok=False,
            livekit_room=claims.room,
            livekit_hidden=claims.hidden,
            livekit_subscribe_only=(
                claims.can_subscribe
                and not claims.can_publish
                and not claims.can_publish_data
            ),
        )

    def _verify_listen_on_running_trial(
        self,
        *,
        provider: LiveProviderName,
        listen: Mapping[str, Any],
        observed_secrets: list[str],
    ) -> ListenLiveObservation | None:
        available = listen.get("available")
        mode = listen.get("mode")

        if provider == LiveProviderName.VAPI:
            if available is not True:
                return None
            if mode == LiveListenTransportMode.LIVEKIT.value:
                return self._verify_livekit_listen(
                    provider=provider,
                    listen=listen,
                    observed_secrets=observed_secrets,
                )
            if mode not in (None, LiveListenTransportMode.VAPI_WS.value):
                raise ListenLiveError(f"Unexpected Vapi listen mode {mode!r}")
            listen_url = validate_wss_url(listen.get("url"), field_name="listen.url")
            observed_secrets.extend(_listen_url_secrets(listen_url))
            redacted = redact_capability_url(listen_url)
            handshake = self._ws_probe.verify_handshake(
                listen_url, timeout_seconds=self._config.ws_timeout_seconds
            )
            if not handshake.connected:
                reason_text = handshake.error or "connection rejected"
                raise ListenLiveError(
                    f"Vapi Listen Live WebSocket handshake failed for {redacted}: "
                    f"{reason_text}"
                )
            logger.info("Verified Vapi Listen Live WebSocket handshake at %s", redacted)
            resolved_mode = (
                mode if isinstance(mode, str) else LiveListenTransportMode.VAPI_WS.value
            )
            return ListenLiveObservation(
                outcome=ListenCheckOutcome.VAPI_WS_VERIFIED,
                mode=resolved_mode,
                redacted_url=redacted,
                ws_handshake_ok=True,
            )

        if mode == LiveListenTransportMode.LIVEKIT.value or available is True:
            return self._verify_livekit_listen(
                provider=provider,
                listen=listen,
                observed_secrets=observed_secrets,
            )

        reason = listen.get("reason")
        if reason in _PRE_B14_UNSUPPORTED_LISTEN_REASONS:
            if self._config.require_livekit_listen:
                raise ListenLiveError(
                    f"LiveKit Listen Live required for {provider.value}, "
                    f"but platform returned unavailable (reason={reason!r})"
                )
            return ListenLiveObservation(
                outcome=ListenCheckOutcome.NOT_AVAILABLE_PRE_B14,
                mode=None,
                redacted_url=None,
                ws_handshake_ok=False,
            )
        return None

    def _observe_running_turns_and_listen(
        self,
        *,
        provider: LiveProviderName,
        test_execution_id: str,
        all_events: list[Mapping[str, Any]],
        observed_secrets: list[str],
    ) -> tuple[LiveTurnsObservation, ListenLiveObservation, str, int]:
        cursor = ""
        last_seq = 0
        event_turns_while_running: dict[str, int] = {}
        trial_turns_while_running: dict[str, tuple[str, int]] = {}
        turns_observation: LiveTurnsObservation | None = None
        listen_observation: ListenLiveObservation | None = None
        deadline = self._monotonic() + self._config.run_timeout_seconds

        while True:
            snapshot = self._fetch_snapshot(test_execution_id)
            run_status = str(snapshot["run"]["status"])
            running_trials = [
                trial
                for trial in snapshot["trials"]
                if trial.get("state") == LiveTrialState.RUNNING.value
            ]
            running_keys = {
                str(trial["scenario_key"])
                for trial in running_trials
                if isinstance(trial.get("scenario_key"), str)
            }

            new_events, cursor, last_seq = self._drain_events(
                test_execution_id, cursor=cursor, last_seq=last_seq
            )
            all_events.extend(new_events)
            for event in new_events:
                if event.get("type") == LiveViewEventType.SCENARIO_TURN.value:
                    scenario_key = event.get("scenario_key")
                    if isinstance(scenario_key, str) and scenario_key in running_keys:
                        event_turns_while_running[scenario_key] = (
                            event_turns_while_running.get(scenario_key, 0) + 1
                        )

            for trial in running_trials:
                call_execution_id = str(trial["call_execution_id"])
                scenario_key = str(trial["scenario_key"])
                evidence = self._fetch_trial_evidence(
                    test_execution_id, call_execution_id
                )
                is_final = evidence.get("final")
                if is_final is True:
                    continue

                if turns_observation is None:
                    turn_count = _validate_turn_entries(evidence.get("turns"))
                    if turn_count > 0:
                        trial_turns_while_running[scenario_key] = (
                            call_execution_id,
                            turn_count,
                        )
                        if event_turns_while_running.get(scenario_key, 0) == 0:
                            catchup_events, cursor, last_seq = self._drain_events(
                                test_execution_id, cursor=cursor, last_seq=last_seq
                            )
                            all_events.extend(catchup_events)
                            for event in catchup_events:
                                if (
                                    event.get("type")
                                    == LiveViewEventType.SCENARIO_TURN.value
                                    and event.get("scenario_key") == scenario_key
                                ):
                                    event_turns_while_running[scenario_key] = (
                                        event_turns_while_running.get(scenario_key, 0)
                                        + 1
                                    )
                        if event_turns_while_running.get(scenario_key, 0) > 0:
                            turns_observation = LiveTurnsObservation(
                                call_execution_id=call_execution_id,
                                scenario_key=scenario_key,
                                trial_turns_count=turn_count,
                                event_turns_count=event_turns_while_running[
                                    scenario_key
                                ],
                                observed_while_running=True,
                                final_was_false=is_final is False,
                            )

                if listen_observation is None:
                    listen_payload = evidence.get("listen")
                    if isinstance(listen_payload, Mapping):
                        listen_observation = self._verify_listen_on_running_trial(
                            provider=provider,
                            listen=listen_payload,
                            observed_secrets=observed_secrets,
                        )

            if turns_observation is not None and listen_observation is not None:
                return turns_observation, listen_observation, cursor, last_seq

            if run_status in _TERMINAL_RUN_STATUS_VALUES:
                if turns_observation is None:
                    raise LiveTurnsAssertionError(
                        f"{provider.value} run reached terminal status={run_status!r} "
                        "before live turns arrived in both /live/trials/ and "
                        "/live/events/ while a call was running"
                    )
                raise ListenLiveError(
                    f"{provider.value} run reached terminal status={run_status!r} "
                    "before Listen Live became available on a running call"
                )

            if self._monotonic() >= deadline:
                if turns_observation is None:
                    raise LiveTurnsAssertionError(
                        f"Timed out after {self._config.run_timeout_seconds}s waiting "
                        f"for live turns while running on {provider.value} "
                        f"(trial_turns={bool(trial_turns_while_running)}, "
                        f"event_turns={bool(event_turns_while_running)})"
                    )
                raise ListenLiveError(
                    f"Timed out after {self._config.run_timeout_seconds}s waiting "
                    f"for Listen Live on {provider.value}"
                )

            self._sleep(self._config.poll_interval_seconds)

    def _wait_for_stop_confirmation(
        self,
        test_execution_id: str,
    ) -> StopVerificationResult:
        observed_stop_requested = False
        deadline = self._monotonic() + self._config.stop_timeout_seconds

        while True:
            snapshot = self._fetch_snapshot(test_execution_id)
            run = snapshot["run"]
            run_status = str(run["status"])
            stop_payload = run.get("stop")

            if run_status == LiveRunStatus.STOP_REQUESTED.value or (
                isinstance(stop_payload, Mapping)
                and stop_payload.get("status") == RunStopStatus.REQUESTED.value
            ):
                observed_stop_requested = True

            if run_status in _TERMINAL_RUN_STATUS_VALUES:
                if run_status != LiveRunStatus.STOPPED.value:
                    raise StopConfirmationError(
                        f"Expected terminal status={LiveRunStatus.STOPPED.value!r} "
                        f"after cancel, got {run_status!r}"
                    )
                if not isinstance(stop_payload, Mapping):
                    raise StopConfirmationError(
                        "Stopped run snapshot is missing run.stop confirmation record"
                    )
                stop_status = stop_payload.get("status")
                confirmed_at = stop_payload.get("confirmed_at")
                requested_at = stop_payload.get("requested_at")
                confirmed_by = stop_payload.get("confirmed_by")
                if stop_status != RunStopStatus.CONFIRMED.value:
                    raise StopConfirmationError(
                        f"Expected run.stop.status={RunStopStatus.CONFIRMED.value!r}, "
                        f"got {stop_status!r}"
                    )
                if not isinstance(requested_at, str) or not requested_at.strip():
                    raise StopConfirmationError("run.stop.requested_at must be set")
                if not isinstance(confirmed_at, str) or not confirmed_at.strip():
                    raise StopConfirmationError("run.stop.confirmed_at must be set")
                if confirmed_by not in _CONFIRMED_STOP_BY_VALUES:
                    raise StopConfirmationError(
                        "Expected confirmed run.stop.confirmed_by in "
                        f"{sorted(_CONFIRMED_STOP_BY_VALUES)}, got {confirmed_by!r}"
                    )

                finished_count, unfinished_count = validate_finished_only_results(
                    snapshot
                )
                if finished_count + unfinished_count != self._config.scenario_count:
                    raise StopConfirmationError(
                        "Stopped run trial total mismatch: "
                        f"finished({finished_count}) + unfinished({unfinished_count}) "
                        f"!= expected({self._config.scenario_count})"
                    )
                verified_final_receipt_count = 0
                for trial in snapshot["trials"]:
                    state = trial.get("state")
                    call_execution_id = str(trial["call_execution_id"])
                    if state == LiveTrialState.DONE.value:
                        evidence = self._fetch_trial_evidence(
                            test_execution_id, call_execution_id
                        )
                        if evidence.get("final") is not True:
                            raise StopConfirmationError(
                                f"Done trial {call_execution_id} in stopped run must "
                                f"report final=True receipt evidence, got "
                                f"{evidence.get('final')!r}"
                            )
                        listen_after = evidence.get("listen")
                        if (
                            isinstance(listen_after, Mapping)
                            and listen_after.get("available") is True
                        ):
                            raise StopConfirmationError(
                                f"Done trial {call_execution_id} in stopped run must "
                                "not keep listen.available=True"
                            )
                        verified_final_receipt_count += 1
                    elif state in _UNFINISHED_TRIAL_STATES:
                        if trial.get("verdict") is not None:
                            raise StopConfirmationError(
                                f"Unfinished trial {call_execution_id} must keep "
                                "verdict=None"
                            )

                stop_kind_raw = stop_payload.get("kind")
                return StopVerificationResult(
                    observed_stop_requested=observed_stop_requested,
                    confirmed=True,
                    final_status=run_status,
                    stop_status=str(stop_status),
                    stop_kind=(
                        str(stop_kind_raw) if isinstance(stop_kind_raw, str) else None
                    ),
                    confirmed_by=str(confirmed_by),
                    finished_trial_count=finished_count,
                    unfinished_trial_count=unfinished_count,
                    verified_final_receipt_count=verified_final_receipt_count,
                )

            if self._monotonic() >= deadline:
                raise StopConfirmationError(
                    f"Timed out after {self._config.stop_timeout_seconds}s waiting "
                    f"for stop confirmation (last status={run_status!r})"
                )
            self._sleep(self._config.poll_interval_seconds)

    def _verify_share_non_leak(
        self,
        test_execution_id: str,
        *,
        forbidden_secrets: Sequence[str],
    ) -> None:
        create_response = self._http.request(
            "POST",
            self._platform_url(
                f"/simulate/v3/test-executions/{test_execution_id}/share/"
            ),
            headers=self._platform_headers(),
            json_body={"expires_in_days": 1},
            timeout_seconds=self._config.http_timeout_seconds,
        )
        if create_response.status_code != 201 or not isinstance(
            create_response.body, Mapping
        ):
            raise LiveProviderLaneError(
                f"POST /share/ failed with HTTP {create_response.status_code}"
            )
        token = create_response.body.get("token")
        if not isinstance(token, str) or not token.strip():
            raise LiveProviderLaneError("POST /share/ response missing token")

        try:
            encoded_token = quote(token.strip(), safe="")
            public_response = self._http.request(
                "GET",
                self._platform_url(f"/simulate/v3/shared-runs/{encoded_token}/"),
                headers=self._platform_headers(authenticated=False),
                timeout_seconds=self._config.http_timeout_seconds,
            )
            if public_response.status_code != 200 or not isinstance(
                public_response.body, Mapping
            ):
                raise LiveProviderLaneError(
                    "GET /shared-runs/{token}/ failed with HTTP "
                    f"{public_response.status_code}"
                )
            assert_no_secret_leak_in_share_payload(
                public_response.body,
                forbidden_secrets=forbidden_secrets,
            )
        finally:
            try:
                self._http.request(
                    "DELETE",
                    self._platform_url(
                        f"/simulate/v3/test-executions/{test_execution_id}/share/"
                    ),
                    headers=self._platform_headers(),
                    timeout_seconds=self._config.http_timeout_seconds,
                )
            except (OSError, requests.RequestException) as exc:
                logger.warning(
                    "Failed to revoke temporary share link for execution_id=%s (%s)",
                    test_execution_id,
                    type(exc).__name__,
                )

    def _preflight_t17_sources(self) -> None:
        if self._raw_event_inspector is None:
            raise LiveProviderConfigError(
                "Raw DB event T17 inspector is required before starting a live run"
            )
        if self._server_log_reader is None:
            raise LiveProviderConfigError(
                "Server/worker log T17 reader is required before starting a live run"
            )
        self._raw_event_inspector.check_available()
        self._server_log_reader.check_available()

    def run_provider(self, target: ProviderTargetConfig) -> LiveProviderRunResult:
        log_handler = _ListLogHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(log_handler)
        observed_secrets: list[str] = [self._config.auth_token, target.api_key]
        if self._config.raw_events_db_url:
            observed_secrets.append(self._config.raw_events_db_url)
        if self._config.server_log_auth_token:
            observed_secrets.append(self._config.server_log_auth_token)
        all_events: list[Mapping[str, Any]] = []
        test_execution_id: str | None = None
        cancel_requested = False
        completed = False

        try:
            self._preflight_t17_sources()
            if self._preflight_provider:
                self._preflight_target_provider(target)

            selected_scenario_ids = self._resolve_scenario_ids(target)
            test_execution_id, start_body = self._submit_run(
                target, selected_scenario_ids
            )
            scenario_count = self._validate_started_run(
                target, test_execution_id, start_body
            )

            (
                turns_observation,
                listen_observation,
                cursor,
                last_seq,
            ) = self._observe_running_turns_and_listen(
                provider=target.provider,
                test_execution_id=test_execution_id,
                all_events=all_events,
                observed_secrets=observed_secrets,
            )

            self._cancel_run(test_execution_id)
            cancel_requested = True
            stop_result = self._wait_for_stop_confirmation(test_execution_id)

            trailing_events, _, _ = self._drain_events(
                test_execution_id, cursor=cursor, last_seq=last_seq
            )
            all_events.extend(trailing_events)
            assert_no_secret_leak_in_events(
                all_events, forbidden_secrets=observed_secrets
            )

            assert self._raw_event_inspector is not None
            raw_events = self._raw_event_inspector.load_raw_events(test_execution_id)
            if not raw_events and all_events:
                raise SnapshotInvariantError(
                    "Raw DB event inspection returned zero HostedHarnessEvent "
                    f"rows for execution_id={test_execution_id}"
                )
            assert_no_secret_leak_in_raw_persisted_events(
                raw_events, forbidden_secrets=observed_secrets
            )
            raw_db_events_checked = True

            share_checked = False
            if self._config.check_share:
                self._verify_share_non_leak(
                    test_execution_id, forbidden_secrets=observed_secrets
                )
                share_checked = True

            assert_no_secret_leak_in_logs(
                log_handler.messages,
                forbidden_secrets=observed_secrets,
                surface="runner logs",
            )

            assert self._server_log_reader is not None
            server_log_lines = self._server_log_reader.read_log_lines(test_execution_id)
            non_empty_server_logs = [
                line
                for line in server_log_lines
                if isinstance(line, str) and line.strip()
            ]
            if not non_empty_server_logs or not any(
                test_execution_id in line for line in non_empty_server_logs
            ):
                raise LiveProviderLaneError(
                    "Server/worker log T17 inspection returned no log lines "
                    f"correlated with execution_id={test_execution_id}"
                )
            assert_no_secret_leak_in_logs(
                non_empty_server_logs,
                forbidden_secrets=observed_secrets,
                surface="server/worker logs",
            )
            server_logs_checked = True

            completed = True
            return LiveProviderRunResult(
                provider=target.provider,
                test_execution_id=test_execution_id,
                scenario_count=scenario_count,
                turns=turns_observation,
                listen=listen_observation,
                stop=stop_result,
                t17=T17AuditSummary(
                    events_checked_count=len(all_events),
                    share_checked=share_checked,
                    raw_db_events_checked=raw_db_events_checked,
                    server_logs_checked=server_logs_checked,
                ),
            )
        finally:
            if not completed and test_execution_id is not None and not cancel_requested:
                self._best_effort_cancel(test_execution_id)
            root_logger.removeHandler(log_handler)
