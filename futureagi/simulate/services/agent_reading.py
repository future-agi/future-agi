import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import structlog

from simulate.credential_validation import user_agent_env_names, user_env_choices
from simulate.serializers.agent_reading import AgentScanSerializer
from simulate.services.agent_setup import AGENT_MAX_BYTES
from simulate.services.hosted_harness_gateway import (
    FAILURE_FILE_UNREADABLE,
    read_failure_file,
    refusal_failure,
)
from simulate.services.hosted_sandbox import (
    SandboxFileNotFoundError,
    SandboxNotFoundError,
    SandboxProviderError,
)

logger = structlog.get_logger(__name__)

READING_DIR = "/work/reading"
AGENTS_FILE = f"{READING_DIR}/agents.json"
CONTRACT_FILE = f"{READING_DIR}/contract.json"
AGENT_FILE = f"{READING_DIR}/agent.json"
FAILURE_FILE = f"{READING_DIR}/failure.json"
AGENTS_MAX_BYTES = 1_048_576
CONTRACT_MAX_BYTES = 5 * 1_048_576
_READ_TIMEOUT_SECONDS = 30
MODEL_ERROR = "agent_reading_model_error"


class GatewayFailureKind(StrEnum):
    PROVIDER_BUSY = "provider_busy"
    PROVIDER_REFUSED = "provider_refused"
    GATEWAY_DENIED = "gateway_denied"


_GATEWAY_RETRY_STATUSES = frozenset({401, 403, 429})
_GATEWAY_REFUSED_STATUSES = frozenset({401, 403})
_GATEWAY_KEY_DENIAL_CODES = frozenset(
    {
        "invalid_api_key",
        "permission_denied",
        "model_not_permitted",
        "provider_not_permitted",
        "key_scope_denied",
        "org_mismatch",
        "future_agi_credits_off",
        "authentication_required",
        "authentication_invalid",
        "authentication_expired",
        "reading_model_not_allowed",
        "gateway_refused",
    }
)
_UPSTREAM_REFUSAL_PREFIXES = ("provider_", "upstream_")
PROVIDER_BUSY = GatewayFailureKind.PROVIDER_BUSY.value
PROVIDER_REFUSED = GatewayFailureKind.PROVIDER_REFUSED.value
GATEWAY_DENIED = GatewayFailureKind.GATEWAY_DENIED.value


class ReadingResultInvalid(Exception):
    """The sandbox exited without the agreed result files; the reading can be retried."""

    def __init__(self, code: str, path: str):
        super().__init__(f"{code}: {path}")
        self.code = code
        self.path = path


@dataclass(frozen=True)
class AgentScan:
    failure: dict[str, Any] | None
    scan: dict[str, Any] | None


@dataclass(frozen=True)
class AgentReading:
    failure: dict[str, Any] | None
    contract: dict[str, Any] | None
    agent: dict[str, Any] | None


def collect_scan(sandbox) -> AgentScan:
    """What "find the agents" left in the sandbox: its failure, else its agent list."""
    failure = _failure(sandbox)
    if failure is not None:
        return AgentScan(failure=failure, scan=None)
    serializer = AgentScanSerializer(
        data=_json_object(sandbox, AGENTS_FILE, AGENTS_MAX_BYTES)
    )
    if not serializer.is_valid():
        logger.warning(
            "agent_scan_invalid", path=AGENTS_FILE, errors=str(serializer.errors)[:2000]
        )
        raise ReadingResultInvalid("reading_file_invalid", AGENTS_FILE)
    data = dict(serializer.validated_data)
    cleaned_agents = []
    for agent in data.get("agents") or ():
        env_names, required_env_names = user_agent_env_names(
            agent.get("env_names") or (), agent.get("required_env_names") or ()
        )
        cleaned_agents.append(
            {
                **agent,
                "env_names": env_names,
                "required_env_names": required_env_names,
                "required_env_choices": user_env_choices(
                    agent.get("required_env_choices") or (), required_env_names
                ),
            }
        )
    data["agents"] = cleaned_agents
    return AgentScan(failure=None, scan=data)


def collect_reading(sandbox) -> AgentReading:
    """What "read an agent" left in the sandbox: its failure, else the raw contract and
    the agent document. The document is checked when it is stored."""
    failure = _failure(sandbox)
    if failure is not None:
        return AgentReading(failure=failure, contract=None, agent=None)
    return AgentReading(
        failure=None,
        contract=_json_object(sandbox, CONTRACT_FILE, CONTRACT_MAX_BYTES),
        agent=_json_object(sandbox, AGENT_FILE, AGENT_MAX_BYTES),
    )


def _failure(sandbox) -> dict[str, Any] | None:
    found = read_failure_file(sandbox, FAILURE_FILE)
    if found is None:
        return None
    if found == FAILURE_FILE_UNREADABLE:
        raise ReadingResultInvalid("reading_file_unreadable", FAILURE_FILE)
    failure = refusal_failure({"refusal_file": found})
    if failure is None:
        raise ReadingResultInvalid("reading_file_invalid", FAILURE_FILE)
    if _our_gateway_failed(failure):
        return {**failure, "retryable": True}
    return failure


def _is_upstream_provider_refusal(details: Mapping[str, Any] | None) -> bool:
    if not isinstance(details, Mapping):
        return False
    dispatched = details.get("dispatched")
    if dispatched is False or (
        isinstance(dispatched, str) and dispatched.strip().lower() == "false"
    ):
        return False
    for field_name in ("code", "reason"):
        value = details.get(field_name)
        if (
            isinstance(value, str)
            and value.strip().lower() in _GATEWAY_KEY_DENIAL_CODES
        ):
            return False
    upstream_status = details.get("upstream_status")
    if (
        isinstance(upstream_status, int)
        and not isinstance(upstream_status, bool)
        and upstream_status > 0
    ):
        return True
    if dispatched is True or (
        isinstance(dispatched, str) and dispatched.strip().lower() == "true"
    ):
        return True
    provider = details.get("provider")
    if isinstance(provider, str) and provider.strip():
        return True
    for field_name in ("code", "reason"):
        value = details.get(field_name)
        if isinstance(value, str) and value.strip().lower().startswith(
            _UPSTREAM_REFUSAL_PREFIXES
        ):
            return True
    return False


def gateway_failure_kind(
    status: Any, *, details: Mapping[str, Any] | None = None
) -> str | None:
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    if status in _GATEWAY_REFUSED_STATUSES:
        if _is_upstream_provider_refusal(details):
            return PROVIDER_REFUSED
        return GATEWAY_DENIED
    if status in _GATEWAY_RETRY_STATUSES or 500 <= status < 600:
        return PROVIDER_BUSY
    return None


def _our_gateway_failed(failure: dict[str, Any]) -> bool:
    if failure.get("code") != MODEL_ERROR:
        return False
    raw_details = failure.get("details")
    details = raw_details if isinstance(raw_details, Mapping) else None
    status = details.get("status") if details is not None else None
    return gateway_failure_kind(status, details=details) is not None


def _download(sandbox, path: str, max_bytes: int) -> bytes:
    """The file's bytes, read in chunks so an oversized file is refused before it
    is held in memory."""
    body = bytearray()
    try:
        for chunk in sandbox.fs.download_file_stream(path, _READ_TIMEOUT_SECONDS):
            body.extend(chunk)
            if len(body) > max_bytes:
                raise ReadingResultInvalid("reading_file_too_large", path)
    except (SandboxNotFoundError, SandboxFileNotFoundError, FileNotFoundError) as error:
        raise ReadingResultInvalid("reading_file_missing", path) from error
    except SandboxProviderError as error:
        raise ReadingResultInvalid("reading_file_unreadable", path) from error
    return bytes(body)


def _json_object(sandbox, path: str, max_bytes: int) -> dict[str, Any]:
    body = _download(sandbox, path, max_bytes)
    if not body:
        raise ReadingResultInvalid("reading_file_missing", path)
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ReadingResultInvalid("reading_file_invalid", path) from error
    if not isinstance(value, dict):
        raise ReadingResultInvalid("reading_file_invalid", path)
    return value
