import concurrent.futures
import hashlib
import math
import random
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import requests
import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models.agent_definition import AgentDefinition, ProviderCredentials
from simulate.services.agent_definition import (
    VapiConfiguration,
    VapiConfigurationError,
    resolve_vapi_configuration_for_version,
)
from tracer.constants.external_endpoints import ObservabilityRoutes
from tracer.models.observability_provider import (
    VOICE_CALL_PROVIDERS,
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import VoiceCallLogs
from tracer.utils.attribute_accessor import vapi_customer

logger = structlog.get_logger(__name__)

VAPI_PAGE_LIMIT = 100
VAPI_MAX_PAGES = 10
PULL_PROVIDER_PAGE_LIMIT = 100
PULL_PROVIDER_MAX_PAGES = 10
TWILIO_PAGE_SIZE = 1000
PULL_PROVIDER_FIRST_POLL_LOOKBACK = timedelta(days=7)
OBSERVABILITY_VERIFY_TIMEOUT_SECONDS = 30
RETELL_LIST_PAGE_LIMIT = 100
RETELL_REQUEST_TIMEOUT_SECONDS = 30
RETELL_MAX_ATTEMPTS = 3
RETELL_HYDRATION_WORKERS = 4
RETELL_RETRY_AFTER_CAP_SECONDS = 30


def _oldest_vapi_timestamp(batch: list[Any], field: str) -> tuple[str, datetime] | None:
    oldest_raw: str | None = None
    oldest_dt: datetime | None = None
    for log in batch:
        if not isinstance(log, dict):
            continue
        raw = log.get(field)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        if oldest_dt is None or parsed < oldest_dt:
            oldest_dt = parsed
            oldest_raw = raw
    if oldest_raw is None or oldest_dt is None:
        return None
    return oldest_raw, oldest_dt


VAPI_MAX_ATTEMPTS = 3
VAPI_RETRY_AFTER_CAP_SECONDS = 30
VAPI_DETAIL_TIMEOUT_SECONDS = 30
VAPI_DETAIL_RETRY_ATTEMPTS = 2
VAPI_DETAIL_RETRY_DELAYS_SECONDS = (1.0, 2.0)
VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH = 25
VAPI_DETAIL_RETRY_BUDGET_SECONDS = 30.0
_UNSAFE_VAPI_CALL_ID_CHARS = frozenset("/\\?#")

# Module-level so it stays patchable.
_sleep = time.sleep


def _retry_after_seconds(
    response: requests.Response, *, cap_seconds: float
) -> float | None:
    """Parse a 429's ``Retry-After`` header (seconds only), capped at
    ``cap_seconds``. Returns None when absent, malformed, negative, or
    non-finite (``nan`` or ``inf``; an HTTP-date string is also non-numeric
    and treated as absent — date parsing is intentionally not implemented)."""
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, cap_seconds)


def _retell_retry_after_seconds(response: requests.Response) -> float | None:
    """Parse a 429's ``Retry-After`` header (seconds only), capped at
    RETELL_RETRY_AFTER_CAP_SECONDS."""
    return _retry_after_seconds(response, cap_seconds=RETELL_RETRY_AFTER_CAP_SECONDS)


def _vapi_retry_after_seconds(response: requests.Response) -> float | None:
    """Parse a Vapi 429's ``Retry-After`` header (seconds only), capped at
    VAPI_RETRY_AFTER_CAP_SECONDS."""
    return _retry_after_seconds(response, cap_seconds=VAPI_RETRY_AFTER_CAP_SECONDS)


def _parse_duration_seconds(
    value: Any,
    *,
    scale: float = 1.0,
    divisor: float = 1.0,
    round_result: bool = False,
) -> int | None:
    """Safely parse a duration (int, float, or numeric string) into whole seconds.

    Handles decimal strings such as ``"45.5"`` and whitespace-padded strings, and
    returns ``None`` for missing, empty, boolean, invalid, or non-finite
    (NaN/Inf) inputs instead of raising.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    scaled = (numeric * scale) / divisor
    if not math.isfinite(scaled):
        return None
    return int(round(scaled)) if round_result else int(scaled)


def _is_safe_vapi_call_id(call_id: Any) -> bool:
    """Return True when ``call_id`` is a safe single URL path segment."""
    if not isinstance(call_id, str) or not call_id or call_id in {".", ".."}:
        return False
    for ch in call_id:
        code = ord(ch)
        if ch in _UNSAFE_VAPI_CALL_ID_CHARS or ch.isspace() or code < 32 or code == 127:
            return False
    return True


def _vapi_call_missing_attributes(log: Any) -> bool:
    """Return True when an ended Vapi call log is missing finalized call attributes.

    Only ended calls with a safe single-segment string ``id`` are eligible for a
    detail retry; in-progress calls and partial payloads without
    ``status == 'ended'`` are left untouched.
    """
    if not isinstance(log, dict):
        return False
    call_id = log.get("id")
    if not _is_safe_vapi_call_id(call_id):
        return False
    if str(log.get("status") or "").strip().lower() != "ended":
        return False
    raw_artifact = log.get("artifact")
    artifact: dict[str, Any] = raw_artifact if isinstance(raw_artifact, dict) else {}
    raw_recording = artifact.get("recording")
    recording: dict[str, Any] = raw_recording if isinstance(raw_recording, dict) else {}
    has_messages = bool(
        log.get("messages") or artifact.get("messages") or artifact.get("transcript")
    )
    has_recording = bool(
        artifact.get("recordingUrl")
        or artifact.get("stereoRecordingUrl")
        or recording.get("mono")
        or recording.get("stereoUrl")
        or log.get("recordingUrl")
        or log.get("stereoRecordingUrl")
    )
    has_costs_or_metrics = bool(log.get("costs") or artifact.get("performanceMetrics"))
    return not (has_messages or has_recording or has_costs_or_metrics)


def _retell_page_digest(items: list[Any]) -> str | None:
    """sha256 over the call ids of a page in the order Retell listed them —
    before hydration, before any drop; None for a page with no items.

    v1.15 A1: the digest identifies the LISTED page, so one value serves both
    purposes — the orchestrator detects a repeated page with it AND validates
    that a resumed page is still the same list its earlier run stored from.
    Order belongs to that identity because a resume skips a PREFIX by
    position: a page with the same members in a new order would otherwise be
    resumed over calls that had moved out of the prefix, storing those twice
    and never storing the ones that moved in. A literal repeat comes back in
    the same order, so `page_repeated` still sees it.
    """
    if not items:
        return None
    ids = [str(item.get("call_id")) if isinstance(item, dict) else "" for item in items]
    return hashlib.sha256(",".join(ids).encode()).hexdigest()


# Which slot of the orchestrator's per-page counts each kind of drop belongs
# to. A drop is reported with the list index it happened at (`RetellPage.drops`)
# because a page is stored over several runs: the run that resumes it re-decides
# the fate of everything from its resume point on, so the caller can only count
# a drop once it knows the index is behind the point it will resume from.
_DROP_SLOT_NO_END = 3
_DROP_SLOT_MISSING = 4
_DROP_SLOT_FAILED = 5


@dataclass(frozen=True)
class RetellPage:
    calls: list[dict]
    has_more: bool
    next_key: str | None
    dropped_no_end: int
    dropped_missing: int
    dropped_failed: int
    digest: str | None
    listed: int
    consumed: int
    indices: tuple[int, ...]
    drops: tuple[tuple[int, int], ...]
    # Non-secret identity of the credential source and the provider agent.
    listing_id: str | None = None


class RetellConfigurationError(Exception):
    """Agent/credential setup prevents a Retell fetch; message never carries key material or provider values."""


class RetellCursorRejected(Exception):
    """Retell rejected the pagination cursor or offset; the orchestrator restarts the window."""

    def __init__(self, *, cause: str):
        super().__init__(cause)
        self.cause = cause


class ProviderFetchTruncated(Exception):
    """A pull provider poll stopped at the page cap or deadline with rows remaining."""

    def __init__(
        self,
        logs: list[dict],
        *,
        resume_at: datetime | None,
        reason: str = "page_cap",
    ):
        super().__init__(reason)
        self.logs = logs
        self.resume_at = resume_at
        self.reason = reason


def _parse_pull_timestamp(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return None
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    return None


def _monotonic_resume_at(rows: list[Any], field: str) -> datetime | None:
    """Return ``max(start time) - 1s`` when read rows are non-decreasing, else None."""
    timestamps: list[datetime] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        parsed = _parse_pull_timestamp(row.get(field))
        if parsed is None:
            return None
        timestamps.append(parsed)
    if not timestamps:
        return None
    for prev, curr in zip(timestamps, timestamps[1:], strict=False):
        if curr < prev:
            return None
    return timestamps[-1] - timedelta(seconds=1)


def _normalize_voice_call_status(value: object) -> str | None:
    """Return the canonical lifecycle value rendered by voice-call rows."""

    if value is None:
        return None
    token = str(value).strip().lower()
    if token in {
        "ended",
        "done",
        "complete",
        "completed",
        "success",
        "succeeded",
        "ok",
    }:
        return "completed"
    if token in {
        "in-progress",
        "in_progress",
        "ongoing",
        "started",
        "initiated",
        "processing",
        "scheduled",
        "created",
        "dialing",
        "connecting",
        "ringing",
        "queued",
        "pending",
    }:
        return "in-progress"
    if token in {"failed", "failure", "error", "errored"}:
        return "failed"
    if token in {
        "dropped",
        "cancelled",
        "canceled",
        "aborted",
        "hung-up",
        "hung_up",
    }:
        return "dropped"
    if token in {
        "not-connected",
        "not_connected",
        "no-answer",
        "no_answer",
        "unanswered",
        "busy",
    }:
        return "not-connected"
    # The public voice status is a closed five-value vocabulary. Unknown
    # non-empty provider states are safest as transitional/in-progress; raw
    # SPAN_ATTRIBUTE filters still expose the provider token unchanged.
    return "in-progress" if token else None


def _binding_stamped(agent: AgentDefinition, version) -> bool:
    """Whether the version, or the owner of its own row (else of the definition's
    legacy row), carries a binding marker. Such a key is never read as a
    pre-binding one. An earlier version's row is not checked here: that read
    skips a marked owner in its own query."""
    from simulate.services.voice_binding import MARKER

    def stamped(owner) -> bool:
        snapshot = getattr(owner, "configuration_snapshot", None)
        return isinstance(snapshot, dict) and MARKER in snapshot

    if stamped(version):
        return True
    row = getattr(version, "credentials", None) if version is not None else None
    if row is None:
        row = getattr(agent, "credentials_legacy", None)
    return (
        row is not None
        and row.agent_version_id is not None
        and stamped(row.agent_version)
    )


def _retell_refused(reason):
    return RetellConfigurationError(f"Retell import credentials refused: {reason}")


def _retell_listing_id(source_id, revision, target):
    # Changes of credential row, its revision, or the agent invalidate a cursor.
    # Neither key material nor a digest of a key belongs in a checkpoint.
    return hashlib.sha256(f"{source_id}:{revision}:{target}".encode()).hexdigest()


def _retell_version_row(agent, version, scope, rows):
    """Find a legacy version row without decrypting or crossing an owner."""
    from simulate.models import AgentVersion, HarnessAgentVersionRuntime
    from simulate.services.voice_binding import (
        MARKER,
        RETELL_COPY_BASE,
        Reason,
        logical,
        scope_matches,
    )

    versions = (
        AgentVersion.no_workspace_objects.using("default")
        .select_for_update()
        .filter(agent_definition=agent)
    )
    preflight = HarnessAgentVersionRuntime.PreflightStatus
    while version is not None:
        if version.deleted:
            raise _retell_refused(Reason.SOURCE)
        if not scope_matches(version, agent.organization_id, scope):
            raise _retell_refused(Reason.OWNER)
        snapshot = version.configuration_snapshot or {}
        if not isinstance(snapshot, dict) or MARKER in snapshot:
            raise _retell_refused(Reason.AMBIGUOUS)
        if logical(snapshot.get("provider") or agent.provider) != "retell":
            raise _retell_refused(Reason.MOVED)
        row = rows.filter(agent_version=version).first()
        if row:
            if row.agent_definition_id not in (None, agent.pk):
                raise _retell_refused(Reason.OWNER)
            return row, row.assistant_id or snapshot.get("assistant_id")

        if RETELL_COPY_BASE in snapshot:
            base = snapshot[RETELL_COPY_BASE]
            if (
                not isinstance(base, int)
                or isinstance(base, bool)
                or not 0 <= base < version.version_number
            ):
                raise _retell_refused(Reason.SOURCE)
            if base == 0:  # Copied from the definition before its first version.
                break
            version = versions.filter(version_number=base).first()
            if version is None or _retell_ineligible(version):
                raise _retell_refused(Reason.SOURCE)
            continue

        # Old copies have no recorded base. Activation archives drafts AND
        # production, so count possible owners, including those with no row.
        possible = (
            AgentVersion._base_manager.using("default")
            .filter(
                agent_definition=agent,
                status__in=["archived", "active"],
                version_number__lt=version.version_number,
            )
            .exclude(
                harness_runtime__preflight_status__in=[
                    preflight.PENDING,
                    preflight.FAILED,
                    preflight.DISCARDED,
                ]
            )
        )
        eligible = possible.filter(
            Q(harness_runtime__isnull=True)
            | Q(harness_runtime__preflight_status=preflight.LEGACY),
            status="archived",
            deleted=False,
        ).exclude(configuration_snapshot__has_key=MARKER)
        if not rows.filter(agent_version__in=eligible).exists():
            break
        # A passed or marked sibling could have been production even though
        # its row would never be read as an unstamped legacy credential.
        candidates = list(possible.select_for_update(of=("self",))[:2])
        if len(candidates) != 1:
            raise _retell_refused(Reason.AMBIGUOUS)
        version = candidates[0]
    return None, None


def _retell_ineligible(version):
    from simulate.models import HarnessAgentVersionRuntime

    status = HarnessAgentVersionRuntime.PreflightStatus
    return version.status == "deprecated" or (
        HarnessAgentVersionRuntime.no_workspace_objects.using("default")
        .filter(
            agent_version=version,
            preflight_status__in=[status.DISCARDED, status.FAILED],
        )
        .exists()
    )


def _api_key_matches_provider(agent: Any, provider: ObservabilityProvider) -> bool:
    """Whether ``agent`` and its active binding/credentials belong to ``provider``."""
    from simulate.models import AgentVersion
    from simulate.services.voice_binding import MARKER, STORAGE, logical

    raw_expected: object = getattr(provider, "provider", None)
    if not isinstance(raw_expected, str):
        return True
    expected = logical(raw_expected)
    if not expected:
        return False
    raw_agent_provider: object = getattr(agent, "provider", None)
    if not isinstance(agent, AgentDefinition):
        if isinstance(raw_agent_provider, str):
            return logical(raw_agent_provider) == expected
        return True
    if logical(raw_agent_provider) != expected:
        return False
    if agent._state.adding:
        return True
    versions = AgentVersion.no_workspace_objects.filter(agent_definition_id=agent.pk)
    version = (
        versions.filter(status="active").order_by("-version_number").first()
        or versions.order_by("-version_number").first()
    )
    if version is not None:
        snapshot: object = version.configuration_snapshot
        if isinstance(snapshot, dict):
            snap_provider = logical(snapshot.get("provider"))
            if snap_provider and snap_provider != expected:
                return False
            binding: object = snapshot.get(MARKER)
            if isinstance(binding, dict):
                bound_provider = logical(binding.get("provider"))
                if bound_provider and bound_provider != expected:
                    return False
    row_filter = Q(agent_definition_id=agent.pk)
    if version is not None:
        row_filter |= Q(agent_version_id=version.pk)
    expected_storage = STORAGE.get(expected)
    rows = ProviderCredentials._base_manager.filter(row_filter, deleted=False)
    for row in rows:
        if not (row.api_key or row.api_secret):
            continue
        if (
            row.provider_type in {"retell", "livekit"}
            and row.provider_type != expected_storage
        ):
            return False
    return True


class ObservabilityService:
    """
    A global service class to fetch data from different observability providers.
    """

    @staticmethod
    def verify_api_key(
        provider: str,
        api_key: str,
    ):
        if provider == ProviderChoices.VAPI:
            api_endpoint = f"{ObservabilityRoutes.VAPI_CALL_URL.value}?limit=0"
        elif provider == ProviderChoices.RETELL:
            api_endpoint = ObservabilityRoutes.RETELL_LIST_AGENTS_URL.value
        elif provider == ProviderChoices.BLAND:
            # Bland validates via its read-only account endpoint and takes the
            # raw key in the authorization header (no Bearer prefix).
            response = requests.get(
                ObservabilityRoutes.BLAND_ME_URL.value,
                headers={"authorization": api_key},
                timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            )
            return response.status_code
        else:
            raise ValueError(f"Invalid choice for provider: {provider}")

        headers = {"Authorization": f"Bearer {api_key}"}
        if provider == ProviderChoices.RETELL:
            response = requests.post(
                api_endpoint,
                params={"limit": 1},
                headers=headers,
                json={
                    "filter_criteria": {
                        "channel": {
                            "type": "string",
                            "op": "eq",
                            "value": "voice",
                        }
                    }
                },
                timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            )
        else:
            response = requests.get(
                api_endpoint,
                headers=headers,
                timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            )
        return response.status_code

    @staticmethod
    def verify_assistant_id(
        provider: str,
        assistant_id: str,
        api_key: str,
    ):
        endpoint = None
        if provider == ProviderChoices.VAPI:
            endpoint = f"{ObservabilityRoutes.VAPI_ASSISTANT_URL.value}/{assistant_id}"
        elif provider == ProviderChoices.RETELL:
            endpoint = (
                f"{ObservabilityRoutes.RETELL_GET_ASSISTANT_URL.value}/{assistant_id}"
            )
        elif provider == ProviderChoices.BLAND:
            # Bland's "assistant" is a pathway; the raw key goes in authorization.
            response = requests.get(
                f"{ObservabilityRoutes.BLAND_PATHWAY_URL.value}/{assistant_id}",
                headers={"authorization": api_key},
                timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            )
            return response.status_code
        else:
            raise ValueError(f"Invalid choice for provider: {provider}")

        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        response = requests.get(
            endpoint,
            headers=headers,
            timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
        )
        return response.status_code

    @staticmethod
    def resolve_vapi_configuration(
        provider: ObservabilityProvider,
    ) -> VapiConfiguration:
        """The one pair a Vapi import run lists, fetches call logs and rehosts with.

        Resolved for the connection's organization and workspace and the linked
        agent's current version, as a Vapi destination. A connection saved
        without a workspace reads its agent in the agent's own workspace, as Sync
        does; the agent must still be in the connection's organization. Until
        re-entry is enforced, a key saved before bindings is read as before; any
        other refusal, and a keyless agent, stops the run before anything is
        listed.
        """
        from simulate.services.voice_binding import (
            CURRENT,
            Bound,
            Reason,
            Refused,
            resolve_voice_binding,
            scope_workspace,
        )
        from simulate.services.voice_binding_writer import reentry_enforced

        try:
            agent = provider.agent_definition
        except AgentDefinition.DoesNotExist:
            raise VapiConfigurationError("Vapi import needs a linked agent") from None
        if agent.deleted:
            raise VapiConfigurationError("Vapi import needs a non-deleted agent")
        # Selected once, so a refusal and a pre-binding read concern one version.
        version = agent.active_version or agent.latest_version
        # Older connections were saved without a workspace whatever their agent's
        # was; such a connection names no workspace to hold the agent to.
        workspace = provider.workspace
        if workspace is None:
            workspace = agent.workspace
        binding = resolve_voice_binding(
            organization_id=provider.organization_id,
            workspace=scope_workspace(workspace, provider.organization_id),
            definition_id=agent.pk,
            expected_provider=ProviderChoices.VAPI.value,
            purpose="import",
            selection=version.pk if version is not None else CURRENT,
        )
        if isinstance(binding, Bound):
            if not binding.api_key.strip():
                raise VapiConfigurationError("Vapi API key is not configured")
            return VapiConfiguration(
                binding.api_key,
                binding.target,
                "version" if binding.source == "version" else "legacy",
            )
        if (
            isinstance(binding, Refused)
            and binding.reason in (Reason.AMBIGUOUS, Reason.KEY)
            and not reentry_enforced()
            and not _binding_stamped(agent, version)
        ):
            return resolve_vapi_configuration_for_version(agent, version)
        reason = binding.reason.value if isinstance(binding, Refused) else "keyless"
        raise VapiConfigurationError(f"Vapi import credentials refused: {reason}")

    @staticmethod
    def get_call_logs(
        provider: ObservabilityProvider,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        *,
        vapi_configuration: VapiConfiguration | None = None,
        deadline: datetime | None = None,
    ):
        """
        Fetches call logs from the specified provider.
        """
        if provider.provider == ProviderChoices.VAPI:
            if vapi_configuration is None:
                vapi_configuration = ObservabilityService.resolve_vapi_configuration(
                    provider
                )
            return ObservabilityService._fetch_vapi_logs(
                provider, vapi_configuration, start_time, end_time
            )
        elif provider.provider == ProviderChoices.ELEVEN_LABS:
            return ObservabilityService._fetch_eleven_labs_logs(
                provider, start_time, end_time, deadline=deadline
            )
        elif provider.provider == ProviderChoices.BLAND:
            return ObservabilityService._fetch_bland_logs(
                provider, start_time, end_time, deadline=deadline
            )
        elif provider.provider == ProviderChoices.TWILIO:
            return ObservabilityService._fetch_twilio_logs(
                provider, start_time, end_time, deadline=deadline
            )
        elif provider.provider == ProviderChoices.LIVEKIT:
            # LiveKit has no hosted call history; [] avoids a crash-loop.
            return []
        elif provider.provider == ProviderChoices.OTHERS:
            # A code agent's row has no hosted call history either.
            return []
        else:
            raise NotImplementedError(f"Provider {provider.provider} not implemented.")

    @staticmethod
    def _vapi_get(
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any],
        timeout: int = 120,
    ) -> requests.Response:
        """GET a Vapi call-log page, honouring ``Retry-After`` on 429 responses."""
        attempt = 0
        while True:
            attempt += 1
            response = requests.get(
                url,
                headers=headers,
                params=params,
                timeout=timeout,
            )
            if response.status_code == 429 and attempt < VAPI_MAX_ATTEMPTS:
                retry_after = _vapi_retry_after_seconds(response)
                delay = (
                    retry_after
                    if retry_after is not None
                    else (1 if attempt == 1 else 2)
                )
                _sleep(delay)
                continue
            response.raise_for_status()
            return response

    @staticmethod
    def _fetch_vapi_logs(
        provider: ObservabilityProvider,
        configuration: VapiConfiguration,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ):
        """
        Fetches call logs from Vapi using backwards time-based pagination.

        Vapi ``GET /call`` returns newest calls first (ordered by ``createdAt``
        descending). Keep the ``updatedAtGt`` / ``updatedAtLe`` poll window
        fixed and walk backwards using the oldest ``createdAt`` (``createdAtLt``)
        from each batch, falling back to ``updatedAtLt`` when ``createdAt`` is
        absent. Stops when a batch returns fewer results than the limit, the
        cursor stops advancing, or after VAPI_MAX_PAGES.
        """
        headers = {"Authorization": f"Bearer {configuration.api_key}"}
        all_logs: list[dict] = []
        seen_ids: set[str] = set()
        cursor_param: str | None = None
        cursor_value: str | None = None

        for page in range(VAPI_MAX_PAGES):
            params: dict[str, Any] = {
                "assistantId": configuration.assistant_id,
                "limit": VAPI_PAGE_LIMIT,
            }
            if start_time:
                params["updatedAtGt"] = start_time.isoformat()
            if end_time and cursor_param != "updatedAtLt":
                params["updatedAtLe"] = end_time.isoformat()
            if cursor_param and cursor_value:
                params[cursor_param] = cursor_value

            response = ObservabilityService._vapi_get(
                ObservabilityRoutes.VAPI_CALL_URL.value,
                headers=headers,
                params=params,
                timeout=120,
            )
            batch = response.json()
            for log in batch:
                call_id = log.get("id") if isinstance(log, dict) else None
                if call_id is not None:
                    call_id_str = str(call_id)
                    if call_id_str in seen_ids:
                        continue
                    seen_ids.add(call_id_str)
                all_logs.append(log)

            if len(batch) < VAPI_PAGE_LIMIT:
                break

            oldest_created = _oldest_vapi_timestamp(batch, "createdAt")
            if oldest_created is not None:
                next_param, next_value = "createdAtLt", oldest_created[0]
            else:
                oldest_updated = _oldest_vapi_timestamp(batch, "updatedAt")
                if oldest_updated is None:
                    break
                next_param, next_value = "updatedAtLt", oldest_updated[0]

            if next_param == cursor_param and next_value == cursor_value:
                break
            cursor_param, cursor_value = next_param, next_value

            logger.debug(
                "vapi_pagination_progress",
                provider_id=str(provider.id),
                page=page + 1,
                batch_size=len(batch),
                total_fetched=len(all_logs),
            )

        return ObservabilityService._retry_missing_vapi_call_attributes(
            all_logs,
            headers=headers,
            provider_id=str(provider.id),
        )

    @staticmethod
    def _fetch_vapi_call_detail(
        call_id: str,
        *,
        headers: dict[str, str],
        timeout: int = VAPI_DETAIL_TIMEOUT_SECONDS,
    ) -> dict[str, Any] | None:
        """Fetch a single Vapi call by id via ``GET /call/{call_id}``."""
        if not _is_safe_vapi_call_id(call_id):
            logger.warning("vapi_call_detail_unsafe_call_id")
            return None
        url = f"{ObservabilityRoutes.VAPI_CALL_URL.value}/{quote(call_id, safe='')}"
        try:
            response = ObservabilityService._vapi_get(
                url,
                headers=headers,
                params={},
                timeout=timeout,
            )
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.warning(
                "vapi_call_detail_retry_failed",
                call_id=call_id,
                error_type=type(exc).__name__,
            )
            return None
        if not isinstance(payload, dict) or payload.get("id") != call_id:
            logger.warning(
                "vapi_call_detail_identity_mismatch",
                call_id=call_id,
            )
            return None
        return payload

    @staticmethod
    def _retry_missing_vapi_call_attributes(
        logs: list[dict[str, Any]],
        *,
        headers: dict[str, str],
        provider_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Bounded retry fetch for ended Vapi calls missing call attributes."""
        hydrated: list[dict[str, Any]] = []
        retried_calls = 0
        deadline = time.monotonic() + VAPI_DETAIL_RETRY_BUDGET_SECONDS
        budget_exhausted = False

        for log in logs:
            if (
                budget_exhausted
                or not _vapi_call_missing_attributes(log)
                or retried_calls >= VAPI_DETAIL_RETRY_MAX_CALLS_PER_BATCH
            ):
                hydrated.append(log)
                continue

            retried_calls += 1
            call_id = str(log["id"])
            current = log

            for attempt_idx in range(VAPI_DETAIL_RETRY_ATTEMPTS):
                delay = VAPI_DETAIL_RETRY_DELAYS_SECONDS[
                    min(attempt_idx, len(VAPI_DETAIL_RETRY_DELAYS_SECONDS) - 1)
                ]
                remaining = deadline - time.monotonic()
                if remaining <= 0 or delay >= remaining:
                    budget_exhausted = True
                    break
                _sleep(delay)
                if time.monotonic() >= deadline:
                    budget_exhausted = True
                    break
                refreshed = ObservabilityService._fetch_vapi_call_detail(
                    call_id,
                    headers=headers,
                )
                if refreshed is not None:
                    current = refreshed
                    if not _vapi_call_missing_attributes(current):
                        logger.info(
                            "vapi_call_attributes_recovered",
                            provider_id=provider_id,
                            call_id=call_id,
                            attempt=attempt_idx + 1,
                        )
                        break

            hydrated.append(current)

        return hydrated

    @staticmethod
    def _retell_request(method: str, url: str, **kwargs: Any) -> requests.Response:
        """One retry helper for every Retell HTTP call.

        429 / 5xx / connection or timeout errors retry up to RETELL_MAX_ATTEMPTS.
        The base backoff is 1s then 2s; a 429 honours the response's
        ``Retry-After`` header (seconds, capped at RETELL_RETRY_AFTER_CAP_SECONDS)
        instead when present. Every retry sleep adds ``random.uniform(0, 0.5)``
        jitter (avoids a thundering herd across the hydration pool's workers),
        via the module-level ``_sleep``. 401/403 raise at once. Every other
        non-2xx raises via ``raise_for_status`` (so any ``requests.HTTPError``
        this raises carries ``.response``).
        """
        request_fn = requests.post if method == "post" else requests.get
        attempt = 0
        while True:
            attempt += 1
            try:
                response = request_fn(
                    url, timeout=RETELL_REQUEST_TIMEOUT_SECONDS, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout):
                if attempt >= RETELL_MAX_ATTEMPTS:
                    raise
                _sleep((1 if attempt == 1 else 2) + random.uniform(0, 0.5))
                continue

            if response.status_code in (401, 403):
                response.raise_for_status()

            retryable = response.status_code == 429 or response.status_code >= 500
            if retryable and attempt < RETELL_MAX_ATTEMPTS:
                base_delay = 1 if attempt == 1 else 2
                if response.status_code == 429:
                    retry_after = _retell_retry_after_seconds(response)
                    if retry_after is not None:
                        base_delay = retry_after
                _sleep(base_delay + random.uniform(0, 0.5))
                continue

            response.raise_for_status()
            return response

    @staticmethod
    def _fetch_retell_call_detail(
        call: dict[str, Any], headers: dict[str, str]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Hydrate one list item via Get Call. Caller guarantees ``call["call_id"]``.

        Never raises for a single call except 401/403 (propagated so the page
        fails loudly on an auth problem). Returns ``(merged_call, None)`` on
        success, or ``(None, "missing")`` for a 400/404/422 (bad or unknown
        call id — permanent), or ``(None, "failed")`` for anything else after
        retries, including a body that isn't JSON or doesn't parse to a dict.
        """
        call_id = call.get("call_id")
        try:
            response = ObservabilityService._retell_request(
                "get",
                f"{ObservabilityRoutes.RETELL_GET_CALL_URL.value}/{call_id}",
                headers=headers,
            )
            detail = response.json()
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if status in (401, 403):
                raise
            if status in (400, 404, 422):
                return None, "missing"
            return None, "failed"
        except (requests.RequestException, ValueError):
            # Covers ConnectionError/Timeout after retries and a non-JSON body
            # (requests.JSONDecodeError subclasses both RequestException and ValueError).
            return None, "failed"

        if not isinstance(detail, dict):
            return None, "failed"

        merged = dict(call)
        for key, value in detail.items():
            if value is not None:
                merged[key] = value
        return merged, None

    @staticmethod
    def _hydrate_retell_calls(
        items: list[dict[str, Any]],
        headers: dict[str, str],
        *,
        start: int = 0,
        deadline: datetime | None = None,
    ) -> tuple[
        list[dict[str, Any]],
        tuple[int, ...],
        int,
        int,
        int,
        int,
        tuple[tuple[int, int], ...],
    ]:
        """Hydrate ``items[start:]`` in list order; drop and count items that
        never yield a usable call. Returns ``(calls, indices, dropped_no_end,
        dropped_missing, dropped_failed, consumed, drops)``, where ``drops``
        pairs each dropped item's LIST INDEX with its count slot and the three
        scalars are just its totals.

        Detail requests for one page run through a bounded thread pool
        (RETELL_HYDRATION_WORKERS) so a large page's serial Get Call calls
        cannot alone exhaust the activity deadline. A 401/403 from any item
        still fails the whole page, but only once every submitted request has
        finished (the pool is never cancelled early).

        v1.15 A3: with a ``deadline``, a candidate is submitted only while the
        clock is still short of it, and the first candidate NOT submitted ends
        consumption — ``consumed`` is its index, and drops after it are not
        counted, so the orchestrator can resume the same listed page there.
        At most RETELL_HYDRATION_WORKERS requests are outstanding at any time
        (submission waits for the oldest instead of queueing the whole page),
        which is what makes the deadline check bite and bounds the overrun to
        those few in flight.
        """
        listed = len(items)
        drops: list[tuple[int, int]] = []
        consumed = listed
        # call_id -> (list index, merged call); a repeated id keeps the LAST
        # occurrence and that occurrence's index.
        hydrated: dict[str, tuple[int, dict[str, Any]]] = {}

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=RETELL_HYDRATION_WORKERS
        ) as executor:
            in_flight: deque[tuple[int, str, concurrent.futures.Future]] = deque()

            def collect() -> None:
                index, call_id, future = in_flight.popleft()
                merged, reason = future.result()
                if reason == "missing":
                    drops.append((index, _DROP_SLOT_MISSING))
                elif reason == "failed":
                    drops.append((index, _DROP_SLOT_FAILED))
                else:
                    # Key off the list item's own id, not the merged one: a
                    # detail body can only ever add fields, never replace an
                    # already-hashable key.
                    hydrated[call_id] = (index, merged)

            for index in range(start, listed):
                item = items[index]
                if not isinstance(item, dict):
                    # A malformed envelope entry, not a per-call HTTP outcome.
                    drops.append((index, _DROP_SLOT_FAILED))
                    continue
                if item.get("end_timestamp") is None:
                    drops.append((index, _DROP_SLOT_NO_END))
                    continue
                call_id = item.get("call_id")
                if not isinstance(call_id, str) or not call_id:
                    # No request can be made without a usable id; same bucket as a
                    # Retell-confirmed unknown id, since retrying never helps either.
                    drops.append((index, _DROP_SLOT_MISSING))
                    continue
                while len(in_flight) >= RETELL_HYDRATION_WORKERS:
                    collect()
                if deadline is not None and timezone.now() >= deadline:
                    consumed = index
                    break
                in_flight.append(
                    (
                        index,
                        call_id,
                        executor.submit(
                            ObservabilityService._fetch_retell_call_detail,
                            item,
                            headers,
                        ),
                    )
                )
            while in_flight:
                collect()

        ordered = sorted(hydrated.values(), key=lambda pair: pair[0])
        # Drops are appended as they are decided, and a pooled one is decided
        # when its request is collected, not when it was submitted; sort so the
        # tuple reads in list order like `indices` does.
        by_index = sorted(drops)
        return (
            [merged for _index, merged in ordered],
            tuple(index for index, _merged in ordered),
            sum(1 for _index, slot in by_index if slot == _DROP_SLOT_NO_END),
            sum(1 for _index, slot in by_index if slot == _DROP_SLOT_MISSING),
            sum(1 for _index, slot in by_index if slot == _DROP_SLOT_FAILED),
            consumed,
            tuple(by_index),
        )

    @staticmethod
    @transaction.atomic
    def _resolve_retell_key(provider: ObservabilityProvider) -> tuple[str, str, str]:
        """Resolve one page on the primary in the destination project's scope.

        Prefer a binding. Where legacy reads are allowed, use the selected
        version's own row, its copy source, then the Retell definition. Return
        the target and a checkpoint identity from the same source as the key.
        """
        from simulate.services.voice_binding import (
            CURRENT,
            MARKER,
            Bound,
            Reason,
            Refused,
            locked_version,
            logical,
            resolve_voice_binding,
            revision,
            scope_matches,
        )
        from simulate.services.voice_binding_writer import reentry_enforced

        agent = (
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update()
            .filter(observability_provider_id=provider.pk)
            .first()
        )
        if agent is None:
            raise RetellConfigurationError("Retell observability needs a linked agent")
        # This poll will export to its original project. Never authorize from
        # the source agent's workspace or a cached connection relation.
        connection = (
            ObservabilityProvider.no_workspace_objects.using("default")
            .select_related("project__workspace")
            .filter(
                pk=provider.pk,
                provider=ProviderChoices.RETELL,
                project_id=provider.project_id,
                project__deleted=False,
                organization_id=provider.organization_id,
            )
            .first()
        )
        if connection is None:
            raise _retell_refused(Reason.OWNER)
        org = connection.project.organization_id
        scope = connection.project.workspace
        if (
            scope is None
            or scope.deleted
            or scope.organization_id != org
            or connection.organization_id != org
            or connection.workspace_id not in (None, scope.pk)
            or not scope_matches(agent, org, scope)
        ):
            raise _retell_refused(Reason.OWNER)
        # The downstream exporter uses provider.project. Keep that relation on
        # the same primary-side project we just authorized (no database write).
        provider.project = connection.project
        version = locked_version(agent)
        if version and not scope_matches(version, org, scope):
            raise _retell_refused(Reason.OWNER)
        if version and _retell_ineligible(version):
            raise _retell_refused(Reason.SOURCE)
        enforced = reentry_enforced()
        binding = resolve_voice_binding(
            organization_id=org,
            workspace=scope,
            definition_id=agent.pk,
            expected_provider=ProviderChoices.RETELL,
            purpose="import",
            selection=version.pk if version else CURRENT,
            defer_definition_key=not enforced,
        )
        if isinstance(binding, Bound):
            if binding.source == "legacy" and (
                logical(agent.provider) != "retell"
                or agent.assistant_id != binding.target
            ):
                raise _retell_refused(Reason.MOVED)
            return (
                binding.api_key,
                binding.target,
                _retell_listing_id(binding.row_id, binding.revision, binding.target),
            )
        if isinstance(binding, Refused) and binding.reason == Reason.UNREADABLE:
            raise RetellConfigurationError("Retell credential could not be decrypted")
        snapshot = version.configuration_snapshot if version else {}
        if not (
            isinstance(binding, Refused)
            and binding.reason in (Reason.AMBIGUOUS, Reason.KEY)
            and not enforced
            and isinstance(snapshot, dict)
            and MARKER not in snapshot
        ):
            reason = binding.reason if isinstance(binding, Refused) else "keyless"
            raise _retell_refused(reason)

        rows = (
            ProviderCredentials.objects.using("default")
            .select_for_update()
            .filter(provider_type=ProviderCredentials.ProviderType.RETELL)
            .exclude(api_key="")
        )
        chosen, target = _retell_version_row(agent, version, scope, rows)
        if chosen is None:
            if logical(agent.provider) != "retell":
                raise _retell_refused(Reason.MOVED)
            own = rows.filter(agent_definition=agent, agent_version__isnull=True)
            chosen = own.first()
            target = agent.assistant_id
            if chosen and chosen.assistant_id and chosen.assistant_id != target:
                raise _retell_refused(Reason.MOVED)
        if not target:
            raise RetellConfigurationError(
                "Retell agent id is not configured for this agent"
            )
        try:
            key = chosen.get_api_key() if chosen else agent.api_key
        except ValueError as exc:
            raise RetellConfigurationError(
                "Retell credential could not be decrypted"
            ) from exc
        if not key:
            raise RetellConfigurationError(
                "Retell API key is not configured for this agent"
            )
        owner = chosen or agent
        return key, target, _retell_listing_id(owner.pk, revision(owner), target)

    @staticmethod
    def fetch_retell_page(
        provider: ObservabilityProvider,
        start_time: datetime | None,
        end_time: datetime,
        *,
        pagination_key: str | None = None,
        skip: int | None = None,
        resume_from: int = 0,
        resume_digest: str | None = None,
        deadline: datetime | None = None,
        expected_listing_id: str | None = None,
    ) -> RetellPage:
        """Fetch exactly ONE Retell list-calls page, hydrated up to the deadline.

        Modes are defined by request shape, independent of bootstrap vs
        windowed: offset mode = ``skip is not None``; cursor mode =
        everything else (bootstrap or windowed, page 1 included). Bootstrap
        mode (``start_time is None``) pages the same as windowed mode, under
        the same one-of ``pagination_key``/``skip`` rule. Knows nothing about
        watermarks or storage; never writes provider state.

        v1.15 A2: ``resume_from``/``resume_digest`` continue a page an earlier
        run stored only part of — the leading items are skipped only when the
        page still hashes to ``resume_digest``, so a page that changed under us
        is re-listed from 0 and the caller sees the mismatch on ``digest``.
        ``deadline`` bounds hydration itself; ``None`` (manual runs, existing
        callers) means unbounded, exactly as before.

        ``expected_listing_id`` pins a saved position to its credential source
        and agent. A mismatch rejects it before listing or hydrating any calls.
        """
        if end_time is None or end_time.tzinfo is None:
            raise RetellConfigurationError("Retell fetch needs an aware end_time")
        if start_time is not None and start_time.tzinfo is None:
            raise RetellConfigurationError("Retell fetch needs an aware start_time")
        if start_time is not None and start_time >= end_time:
            raise RetellConfigurationError("Retell fetch window is empty")
        bootstrap = start_time is None
        if pagination_key is not None and skip is not None:
            raise RetellConfigurationError(
                "Retell fetch cannot use both a pagination cursor and an offset"
            )

        key, assistant_id, listing_id = ObservabilityService._resolve_retell_key(
            provider
        )
        if expected_listing_id is not None and listing_id != expected_listing_id:
            raise RetellCursorRejected(cause="target_changed")
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

        end_ms = int(end_time.timestamp() * 1000)
        if bootstrap:
            body: dict[str, Any] = {
                "sort_order": "descending",
                "limit": RETELL_LIST_PAGE_LIMIT,
                "filter_criteria": {
                    "agent": [{"agent_id": assistant_id}],
                    "call_status": {
                        "type": "enum",
                        "op": "in",
                        "value": ["ended", "error"],
                    },
                    "end_timestamp": {
                        "type": "range",
                        "op": "bt",
                        "value": [0, end_ms],
                    },
                },
            }
        else:
            start_ms = int(start_time.timestamp() * 1000)
            body = {
                "sort_order": "ascending",
                "limit": RETELL_LIST_PAGE_LIMIT,
                "filter_criteria": {
                    "agent": [{"agent_id": assistant_id}],
                    "call_status": {
                        "type": "enum",
                        "op": "in",
                        "value": ["ended", "error"],
                    },
                    "end_timestamp": {
                        "type": "range",
                        "op": "bt",
                        "value": [start_ms - 1, end_ms],
                    },
                },
            }
        # Literal placement is the same in every mode, bootstrap included: at
        # most one of the two optional top-level keys is ever present.
        if pagination_key is not None:
            body["pagination_key"] = pagination_key
        elif skip is not None:
            body["skip"] = skip

        has_cursor_or_offset = pagination_key is not None or skip is not None
        try:
            response = ObservabilityService._retell_request(
                "post",
                ObservabilityRoutes.RETELL_LIST_CALLS_URL.value,
                headers=headers,
                json=body,
            )
        except requests.HTTPError as exc:
            status = getattr(exc.response, "status_code", None)
            if has_cursor_or_offset and status in (400, 404, 422):
                raise RetellCursorRejected(cause=f"http_{status}") from exc
            raise

        payload = response.json()
        has_more = bool(payload.get("has_more"))
        raw_key = payload.get("pagination_key")

        # Offset mode (any mode, bootstrap included) never yields a cursor.
        # Everything else is cursor mode, bootstrap page 1 included: a
        # missing/empty key on a has_more response is a rejected cursor.
        offset_mode = skip is not None
        if offset_mode:
            next_key = None
        else:
            if has_more and not raw_key:
                raise RetellCursorRejected(cause="missing_key")
            next_key = raw_key if has_more else None

        items = payload.get("items") or []
        digest = _retell_page_digest(items)
        listed = len(items)
        # A resume is honoured only against the identical listed page; a
        # different digest (or none remembered) re-hydrates from 0 and the
        # orchestrator reconciles what it already stored (v1.15 A2/B3).
        resume_start = (
            resume_from
            if resume_from > 0 and resume_digest is not None and digest == resume_digest
            else 0
        )
        (
            calls,
            indices,
            dropped_no_end,
            dropped_missing,
            dropped_failed,
            consumed,
            drops,
        ) = ObservabilityService._hydrate_retell_calls(
            items, headers, start=resume_start, deadline=deadline
        )
        if dropped_missing:
            logger.warning(
                "retell_call_detail_missing",
                provider_id=str(provider.id),
                count=dropped_missing,
            )
        if dropped_failed:
            logger.warning(
                "retell_call_detail_failed",
                provider_id=str(provider.id),
                count=dropped_failed,
            )

        return RetellPage(
            calls=calls,
            has_more=has_more,
            next_key=next_key,
            dropped_no_end=dropped_no_end,
            dropped_missing=dropped_missing,
            dropped_failed=dropped_failed,
            digest=digest,
            listed=listed,
            consumed=consumed,
            indices=indices,
            drops=drops,
            listing_id=listing_id,
        )

    @staticmethod
    def _list_eleven_labs_conversations(
        provider: ObservabilityProvider,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        *,
        deadline: datetime | None = None,
    ):
        """
        Lists all conversations for a given ElevenLabs agent.

        Returns:
            List of conversations, or empty list if API key is missing.
        """
        agent = ObservabilityService._get_agent_definition(provider)
        api_key = ObservabilityService._validate_agent_api_key(
            agent, provider, "ElevenLabs"
        )
        if not api_key:
            return []

        headers = {"xi-api-key": api_key}
        base_params: dict[str, Any] = {
            # Using assistant_id as the agent identifier
            "agent_id": getattr(agent, "assistant_id", None),
            "page_size": PULL_PROVIDER_PAGE_LIMIT,
            "summary_mode": "include",
            "sort_direction": "asc",
        }
        if start_time:
            base_params["call_start_after_unix"] = int(start_time.timestamp())
        if end_time:
            base_params["call_start_before_unix"] = int(end_time.timestamp())

        conversations: list[dict] = []
        cursor: str | None = None
        for _page in range(PULL_PROVIDER_MAX_PAGES):
            if deadline is not None and timezone.now() >= deadline:
                raise ProviderFetchTruncated(
                    conversations,
                    resume_at=_monotonic_resume_at(
                        conversations, "start_time_unix_secs"
                    ),
                    reason="deadline",
                )
            params = dict(base_params)
            if cursor:
                params["cursor"] = cursor
            response = requests.get(
                ObservabilityRoutes.ELEVEN_LABS_CONVERSATIONS_URL.value,
                headers=headers,
                params=params,
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            batch = payload.get("conversations", []) or []
            conversations.extend(batch)
            has_more = bool(payload.get("has_more"))
            next_cursor = payload.get("next_cursor")
            if not has_more or not next_cursor:
                return conversations
            cursor = next_cursor

        raise ProviderFetchTruncated(
            conversations,
            resume_at=_monotonic_resume_at(conversations, "start_time_unix_secs"),
            reason="page_cap",
        )

    @staticmethod
    def _fetch_eleven_labs_conversation_details(
        provider: ObservabilityProvider, conversation_id: str
    ):
        """
        Fetches the detailed log for a single ElevenLabs conversation.

        Returns:
            Conversation details dict, or None if API key is missing.
        """
        agent = ObservabilityService._get_agent_definition(provider)
        api_key = ObservabilityService._validate_agent_api_key(
            agent, provider, "ElevenLabs"
        )
        if not api_key:
            return None

        headers = {"xi-api-key": api_key}
        detail_url = f"{ObservabilityRoutes.ELEVEN_LABS_CONVERSATIONS_URL.value}/{conversation_id}"
        response = requests.get(detail_url, headers=headers, timeout=30)
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _fetch_bland_logs(
        provider: ObservabilityProvider,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        *,
        deadline: datetime | None = None,
    ):
        """Pull Bland.ai calls + per-call detail. Auth: ``authorization: <api_key>`` (no Bearer)."""
        agent = ObservabilityService._get_agent_definition(provider)
        api_key = ObservabilityService._validate_agent_api_key(agent, provider, "Bland")
        if not api_key:
            return []
        pathway_id = getattr(agent, "assistant_id", None)
        if not pathway_id:
            return []

        headers = {"authorization": api_key}
        base_params: dict[str, Any] = {
            "limit": PULL_PROVIDER_PAGE_LIMIT,
            "ascending": True,
        }
        if start_time:
            start_utc = (
                start_time.replace(tzinfo=UTC)
                if start_time.tzinfo is None
                else start_time.astimezone(UTC)
            )
            base_params["start_date"] = start_utc.isoformat()
        if end_time:
            # end_date is date-granular and exclusive; send day+1 to keep same-day calls.
            base_params["end_date"] = (end_time + timedelta(days=1)).strftime(
                "%Y-%m-%d"
            )

        unique_calls: list[dict] = []
        seen_ids: set[str] = set()
        truncated = False
        truncate_reason = "page_cap"
        for page in range(PULL_PROVIDER_MAX_PAGES):
            if deadline is not None and timezone.now() >= deadline:
                truncated = True
                truncate_reason = "deadline"
                break
            offset = page * PULL_PROVIDER_PAGE_LIMIT
            params = {
                **base_params,
                "from": offset,
                "to": offset + PULL_PROVIDER_PAGE_LIMIT,
            }
            response = requests.get(
                ObservabilityRoutes.BLAND_CALLS_URL.value,
                headers=headers,
                params=params,
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            batch = payload.get("calls", []) or []
            for call in batch:
                call_id = call.get("call_id") or call.get("c_id")
                if not call_id:
                    continue
                call_id_str = str(call_id)
                if call_id_str in seen_ids:
                    continue
                seen_ids.add(call_id_str)
                unique_calls.append(call)

            total_count = payload.get("total_count")
            next_offset = offset + len(batch)
            if len(batch) < PULL_PROVIDER_PAGE_LIMIT:
                break
            if isinstance(total_count, int) and next_offset >= total_count:
                break
            if page == PULL_PROVIDER_MAX_PAGES - 1:
                truncated = True
                truncate_reason = "page_cap"

        detailed_logs: list[dict] = []
        fetched_rows: list[dict] = []
        for call in unique_calls:
            call_id = call.get("call_id") or call.get("c_id")
            if not call_id:
                continue
            listed_pathway = call.get("pathway_id")
            if listed_pathway and listed_pathway != pathway_id:
                continue
            if deadline is not None and timezone.now() >= deadline:
                raise ProviderFetchTruncated(
                    detailed_logs,
                    resume_at=_monotonic_resume_at(fetched_rows, "created_at"),
                    reason="deadline",
                )
            detail_resp = requests.get(
                f"{ObservabilityRoutes.BLAND_CALLS_URL.value}/{call_id}",
                headers=headers,
                timeout=30,
            )
            if detail_resp.status_code != 200:
                logger.warning(
                    "bland_call_detail_fetch_failed",
                    provider_id=str(provider.id),
                    call_id=call_id,
                    status_code=detail_resp.status_code,
                )
                # Fall back to the listing row only when its pathway matches.
                if listed_pathway == pathway_id:
                    detailed_logs.append(call)
                    fetched_rows.append(call)
                continue
            detail = detail_resp.json()
            fetched_rows.append(
                detail if detail.get("created_at") is not None else call
            )
            if detail.get("pathway_id") != pathway_id:
                continue
            detailed_logs.append(detail)

        if truncated:
            raise ProviderFetchTruncated(
                detailed_logs,
                resume_at=_monotonic_resume_at(fetched_rows, "created_at"),
                reason=truncate_reason,
            )
        return detailed_logs

    @staticmethod
    def _fetch_twilio_logs(
        provider: ObservabilityProvider,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        *,
        deadline: datetime | None = None,
    ):
        """Pull Twilio Call resources (metadata only). ``api_key`` is ``"<AccountSid>:<AuthToken>"`` for basic auth."""
        agent = ObservabilityService._get_agent_definition(provider)
        api_key = ObservabilityService._validate_agent_api_key(
            agent, provider, "Twilio"
        )
        if not api_key:
            return []
        if ":" not in api_key:
            provider.__dict__["_last_key_validation_error"] = "configuration_error"
            logger.warning(
                "twilio_api_key_format_invalid",
                provider_id=str(provider.id),
                message=(
                    "Twilio observability needs api_key formatted as "
                    "'<AccountSid>:<AuthToken>'. Skipping log fetch."
                ),
            )
            return []

        account_sid, auth_token = api_key.split(":", 1)
        base_url = ObservabilityRoutes.TWILIO_CALLS_URL.value.format(
            account_sid=account_sid
        )
        parsed_base = urlsplit(base_url)
        origin = f"{parsed_base.scheme}://{parsed_base.netloc}"
        params: dict[str, Any] = {"PageSize": TWILIO_PAGE_SIZE}
        if start_time:
            params["StartTime>"] = start_time.strftime("%Y-%m-%d")
        if end_time:
            # StartTime< is date-granular and exclusive; send day+1 to keep same-day calls.
            params["StartTime<"] = (end_time + timedelta(days=1)).strftime("%Y-%m-%d")

        all_calls: list[dict] = []
        next_url: str | None = None
        for page in range(PULL_PROVIDER_MAX_PAGES):
            if deadline is not None and timezone.now() >= deadline:
                raise ProviderFetchTruncated(
                    all_calls,
                    resume_at=None,
                    reason="deadline",
                )
            if page == 0:
                response = requests.get(
                    base_url,
                    auth=(account_sid, auth_token),
                    params=params,
                    timeout=30,
                )
            else:
                response = requests.get(
                    next_url or base_url,
                    auth=(account_sid, auth_token),
                    timeout=30,
                )
            response.raise_for_status()
            payload = response.json()
            all_calls.extend(payload.get("calls", []) or [])
            next_page_uri = payload.get("next_page_uri")
            if not next_page_uri:
                return all_calls
            invalid_uri = (
                not isinstance(next_page_uri, str)
                or not next_page_uri.startswith("/")
                or next_page_uri.startswith("//")
                or "\\" in next_page_uri
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in next_page_uri)
            )
            candidate_url = "" if invalid_uri else urljoin(origin, next_page_uri)
            parsed_next = urlsplit(candidate_url) if candidate_url else None
            if (
                invalid_uri
                or parsed_next is None
                or (parsed_next.scheme, parsed_next.netloc)
                != (parsed_base.scheme, parsed_base.netloc)
            ):
                logger.warning(
                    "twilio_next_page_uri_rejected",
                    provider_id=str(provider.id),
                )
                raise ProviderFetchTruncated(
                    all_calls,
                    resume_at=None,
                    reason="invalid_next_page_uri",
                )
            next_url = candidate_url

        raise ProviderFetchTruncated(
            all_calls,
            resume_at=None,
            reason="page_cap",
        )

    @staticmethod
    def _fetch_eleven_labs_logs(
        provider: ObservabilityProvider,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        *,
        deadline: datetime | None = None,
    ):
        """
        Fetches call logs from ElevenLabs by first listing conversations
        and then fetching details for each one.

        Returns:
            List of detailed logs, or empty list if API key is missing.
        """
        truncated = False
        truncate_reason = "page_cap"
        list_resume_at: datetime | None = None
        try:
            conversations = ObservabilityService._list_eleven_labs_conversations(
                provider, start_time, end_time, deadline=deadline
            )
        except ProviderFetchTruncated as cut:
            truncated = True
            truncate_reason = cut.reason
            list_resume_at = cut.resume_at
            conversations = cut.logs

        detailed_logs: list[dict] = []
        hydrated_convs: list[dict] = []
        for conv in conversations:
            if deadline is not None and timezone.now() >= deadline:
                raise ProviderFetchTruncated(
                    detailed_logs,
                    resume_at=_monotonic_resume_at(
                        hydrated_convs, "start_time_unix_secs"
                    ),
                    reason="deadline",
                )
            details = ObservabilityService._fetch_eleven_labs_conversation_details(
                provider, conv["conversation_id"]
            )
            hydrated_convs.append(conv)
            if details:  # Skip None results
                detailed_logs.append(details)

        if truncated:
            raise ProviderFetchTruncated(
                detailed_logs,
                resume_at=list_resume_at,
                reason=truncate_reason,
            )
        return detailed_logs

    @staticmethod
    def _validate_agent_api_key(
        agent, provider: ObservabilityProvider, provider_name: str
    ) -> str | None:
        """
        Validates that the agent and API key exist and match the provider.

        Args:
            agent: The agent definition object
            provider: The ObservabilityProvider instance
            provider_name: Human-readable provider name for error messages

        Returns:
            The API key if valid, None if missing or mismatched (logs a warning)
        """
        if not agent or getattr(agent, "deleted", False) is True:
            provider.__dict__["_last_key_validation_error"] = "missing_api_key"
            logger.warning(
                "missing_api_key_for_provider",
                provider_name=provider_name,
            )
            return None
        api_key: object = getattr(agent, "api_key", None)
        if not isinstance(api_key, str) or not api_key.strip():
            provider.__dict__["_last_key_validation_error"] = "missing_api_key"
            logger.warning(
                "missing_api_key_for_provider",
                provider_name=provider_name,
            )
            return None
        if not _api_key_matches_provider(agent, provider):
            provider.__dict__["_last_key_validation_error"] = "provider_mismatch"
            logger.warning(
                "provider_mismatch_for_api_key",
                provider_name=provider_name,
            )
            return None
        provider.__dict__["_last_key_validation_error"] = None
        return api_key

    @staticmethod
    def _get_agent_definition(provider: ObservabilityProvider):
        """
        Access the related AgentDefinition via reverse foreign key.
        Returns the first associated AgentDefinition if multiple exist.
        """
        # related_name on AgentDefinition is "agent_definitions"
        try:
            return provider.agent_definition
        except Exception:
            return None

    @staticmethod
    def _process_vapi_logs(
        raw_log: dict,
        span_attributes: dict | None = None,
    ) -> VoiceCallLogs:

        sa = span_attributes or {}

        def raw_log_get(key: str) -> Any:
            return raw_log.get(key)

        call_id = raw_log_get("id")
        customer = vapi_customer(raw_log)
        call_type = (
            "inbound" if raw_log_get("type") == "inboundPhoneCall" else "outbound"
        )
        started_at = raw_log_get("startedAt")
        created_at = raw_log_get("createdAt")
        ended_at = raw_log_get("endedAt")
        status = "completed" if raw_log_get("status") == "ended" else "in-progress"
        recording_url = (
            sa.get("recording_url")
            or sa.get("conversation.recording.mono.combined")
            or (raw_log.get("artifact") or {})
            .get("recording", {})
            .get("mono", {})
            .get("combinedUrl")
            or raw_log.get("recordingUrl")
        )
        stereo_recording_url = (
            sa.get("stereo_recording_url")
            or sa.get("conversation.recording.stereo")
            or (raw_log.get("artifact") or {}).get("recording", {}).get("stereoUrl")
            or (raw_log.get("artifact") or {}).get("stereoRecordingUrl")
        )

        recording_available = bool(recording_url)
        summary = raw_log_get("summary")
        ended_reason = raw_log_get("endedReason")
        messages = raw_log_get("messages") or []
        transcript_available = len(messages) > 0
        cost = raw_log_get("cost")
        assistant_id = raw_log_get("assistantId")
        duration_seconds = None
        analysis_data = raw_log_get("analysis") or None

        # Cost breakdown (STT/LLM/TTS)
        raw_cost_breakdown = raw_log_get("costBreakdown") or {}
        cost_breakdown = (
            {
                "stt": raw_cost_breakdown.get("stt"),
                "llm": raw_cost_breakdown.get("llm"),
                "tts": raw_cost_breakdown.get("tts"),
                "vapi": raw_cost_breakdown.get("vapi"),
                "transport": raw_cost_breakdown.get("transport"),
                "total": raw_cost_breakdown.get("total") or cost,
            }
            if raw_cost_breakdown
            else None
        )

        # Assistant phone number
        phone_number_obj = raw_log_get("phoneNumber") or {}
        assistant_phone = (
            phone_number_obj.get("number")
            if isinstance(phone_number_obj, dict)
            else None
        )
        # Prefer startedAt (actual call start), fall back to createdAt
        # (always present) if startedAt is missing (queued/scheduled calls).
        effective_start = started_at or created_at
        if effective_start and ended_at:
            start_datetime = datetime.fromisoformat(effective_start)
            ended_at_datetime = datetime.fromisoformat(ended_at)
            duration_seconds = int((ended_at_datetime - start_datetime).total_seconds())

        transcripts = []
        for i in range(len(messages)):
            message = messages[i]
            start_time = (
                message.get("secondsFromStart")
                if message.get("secondsFromStart")
                else None
            )
            duration = (
                message.get("duration") / 1000 if message.get("duration") else None
            )
            end_time = (
                timedelta(seconds=start_time + duration)
                if start_time and duration
                else None
            )
            new_message_dict = {
                **message,
                "time": start_time,
                "end_time": end_time.total_seconds() if end_time else None,
                "duration": round(duration, 2) if duration else None,
                "seconds_from_start": start_time,
            }
            messages[i] = new_message_dict
            if i > 0:
                if message.get("role") in ["user", "bot"]:
                    transcripts.append(
                        {
                            "id": str(uuid.uuid4()),
                            "role": message.get("role"),
                            "content": message.get("message"),
                            "time": datetime.fromtimestamp(
                                message.get("time") / 1000, tz=UTC
                            ).isoformat(),
                            "duration": round(duration, 2) if duration else None,
                        }
                    )

        # Compute talk ratio from messages
        user_talk_seconds = 0
        bot_talk_seconds = 0
        for msg in messages:
            dur = msg.get("duration") or 0
            role = msg.get("role", "")
            if role == "user":
                user_talk_seconds += dur
            elif role in ("bot", "assistant"):
                bot_talk_seconds += dur
        total_talk = user_talk_seconds + bot_talk_seconds
        talk_ratio = (
            {
                "user": round(user_talk_seconds, 1),
                "bot": round(bot_talk_seconds, 1),
                "user_pct": (
                    round((user_talk_seconds / total_talk) * 100)
                    if total_talk > 0
                    else 0
                ),
                "bot_pct": (
                    round((bot_talk_seconds / total_talk) * 100)
                    if total_talk > 0
                    else 0
                ),
            }
            if total_talk > 0
            else None
        )

        processed_log = {
            "id": None,
            "phone_number": customer.get("number"),
            "customer_name": customer.get("number"),
            "call_id": call_id,
            "status": status,
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_seconds": duration_seconds,
            "recording_url": recording_url,
            "cost_cents": cost * 100 if cost is not None else None,
            "cost_breakdown": cost_breakdown,
            "call_metadata": raw_log_get("callMetadata"),
            "error_message": raw_log_get("errorMessage"),
            "transcript": transcripts,
            "created_at": created_at,
            "recording": {},
            "stereo_recording_url": stereo_recording_url,
            "call_summary": summary,
            "ended_reason": ended_reason,
            "overall_score": raw_log_get("overallScore"),
            "response_time_ms": raw_log_get("responseTimeMs"),
            "response_time_seconds": raw_log_get("responseTimeSeconds"),
            "messages": messages,
            "assistant_id": assistant_id,
            "assistant_phone_number": assistant_phone,
            "call_type": call_type,
            "analysis_data": analysis_data,
            "evaluation_data": None,
            "message_count": len(messages),
            "transcript_available": transcript_available,
            "recording_available": recording_available,
            "observation_span": None,
            "talk_ratio": talk_ratio,
        }

        return VoiceCallLogs(**processed_log).model_dump()

    @staticmethod
    def _process_retell_logs(raw_log: dict) -> VoiceCallLogs:

        def raw_log_get(key: str) -> Any:
            return raw_log.get(key)

        call_id = raw_log_get("call_id")
        call_type = raw_log_get("direction")
        assistant_id = raw_log_get("agent_id")
        status = (
            _normalize_voice_call_status(raw_log_get("call_status")) or "in-progress"
        )
        started_at_timestamp = (
            raw_log_get("start_timestamp") / 1000
            if raw_log_get("start_timestamp")
            else None
        )
        ended_at_timestamp = (
            raw_log_get("end_timestamp") / 1000
            if raw_log_get("end_timestamp")
            else None
        )
        started_at = (
            datetime.fromtimestamp(started_at_timestamp, tz=UTC).isoformat()
            if started_at_timestamp
            else None
        )
        ended_at = (
            datetime.fromtimestamp(ended_at_timestamp, tz=UTC).isoformat()
            if ended_at_timestamp
            else None
        )
        recording_url = raw_log_get("recording_url")
        transcripts = raw_log_get("transcript_with_tool_calls") or []
        call_cost_object = raw_log_get("call_cost") or {}
        duration_seconds = _parse_duration_seconds(
            raw_log_get("duration_ms"), divisor=1000.0
        )
        cost_cents = call_cost_object.get("combined_cost")
        phone_number = raw_log_get("to_number")
        metadata = raw_log_get("metadata") or {}
        call_analysis = raw_log_get("call_analysis") or {}
        ended_reason = raw_log_get("disconnection_reason")
        stereo_recording_url = raw_log_get("recording_multi_channel_url")
        customer_name = raw_log_get("agent_name")
        messages = []
        processed_transcripts = []
        for transcript in transcripts:
            transcript_exists = (
                transcript.get("words") and len(transcript.get("words")) > 0
            )
            seconds_from_start = None
            end_time = None
            duration = None
            if transcript_exists:
                words = transcript.get("words")
                seconds_from_start = words[0].get("start")
                end_time = words[-1].get("end")
                start_timedelta = timedelta(seconds=seconds_from_start)
                end_timedelta = timedelta(seconds=end_time)
                duration = end_timedelta - start_timedelta

            duration = round(duration.total_seconds(), 2) if duration else None
            seconds_from_start = (
                round(seconds_from_start, 2) if seconds_from_start else None
            )
            role = transcript.get("role")
            messages.append(
                {
                    "role": role,
                    "message": transcript.get("content"),
                    "duration": duration,
                    "time": seconds_from_start,
                    "source": None,
                    "end_time": round(end_time, 2) if end_time else None,
                    "seconds_from_start": seconds_from_start,
                    "metadata": transcript.get("metadata"),
                }
            )
            if transcript.get("role") in ["user", "agent"]:
                if started_at and seconds_from_start is not None:
                    abs_time = (
                        datetime.fromisoformat(started_at)
                        + timedelta(seconds=seconds_from_start)
                    ).isoformat()
                else:
                    abs_time = None
                processed_transcripts.append(
                    {
                        "id": str(uuid.uuid4()),
                        "role": role,
                        "content": transcript.get("content"),
                        "time": abs_time,
                        "duration": duration,
                    }
                )

        # Compute talk ratio from messages
        user_talk_secs = 0
        bot_talk_secs = 0
        for msg in messages:
            dur = msg.get("duration") or 0
            role = msg.get("role", "")
            if role == "user":
                user_talk_secs += dur
            elif role in ("agent", "assistant", "bot"):
                bot_talk_secs += dur
        total_talk_secs = user_talk_secs + bot_talk_secs
        talk_ratio = (
            {
                "user": round(user_talk_secs, 1),
                "bot": round(bot_talk_secs, 1),
                "user_pct": (
                    round((user_talk_secs / total_talk_secs) * 100)
                    if total_talk_secs > 0
                    else 0
                ),
                "bot_pct": (
                    round((bot_talk_secs / total_talk_secs) * 100)
                    if total_talk_secs > 0
                    else 0
                ),
            }
            if total_talk_secs > 0
            else None
        )

        # Retell cost breakdown from call_cost
        retell_cost_breakdown = None
        if call_cost_object:
            retell_cost_breakdown = {
                "stt": call_cost_object.get("stt_cost"),
                "llm": call_cost_object.get("llm_cost"),
                "tts": call_cost_object.get("tts_cost"),
                "total": call_cost_object.get("combined_cost"),
            }

        processed_log = {
            "id": None,
            "phone_number": phone_number,
            "customer_name": customer_name,
            "call_id": call_id,
            "status": status,
            "started_at": started_at,
            "completed_at": ended_at,
            "duration_seconds": duration_seconds,
            "recording_url": recording_url,
            "recording_available": bool(recording_url),
            "cost_cents": cost_cents,
            "cost_breakdown": retell_cost_breakdown,
            "call_metadata": metadata,
            "error_message": raw_log.get("error_message"),
            "transcript": processed_transcripts,
            "transcript_available": len(transcripts) > 0,
            "created_at": started_at,
            "recording": {},
            "stereo_recording_url": stereo_recording_url,
            "call_summary": call_analysis.get("call_summary"),
            "ended_reason": ended_reason,
            "overall_score": raw_log.get("overallScore"),
            "response_time_ms": raw_log.get("responseTimeMs"),
            "response_time_seconds": raw_log.get("responseTimeSeconds"),
            "messages": messages,
            "assistant_id": assistant_id,
            "assistant_phone_number": raw_log.get("from_number"),
            "call_type": call_type,
            "ended_at": ended_at,
            "analysis_data": call_analysis,
            "message_count": len(messages),
            "evaluation_data": None,
            "observation_span": None,
            "talk_ratio": talk_ratio,
        }

        return VoiceCallLogs(**processed_log).model_dump()

    @staticmethod
    def resolve_voice_provider(
        provider: str | None, span_attributes: dict | None
    ) -> str:
        """The voice provider of a call root, from its provider and attributes.

        The ``provider`` hot column can carry the LLM provider (e.g. 'openai')
        for a voice span whose assistant runs an OpenAI model — the collector
        ranks gen_ai.provider.name above gen_ai.system. A label that names no
        voice provider falls back to gen_ai.system, then to vapi (the dominant
        provider) rather than 400 the whole voice list on an unrecognized
        label. ``voice_provider_expression`` is the ClickHouse side of this
        rule.
        """
        labels = (provider, (span_attributes or {}).get("gen_ai.system"))
        for label in (str(value or "").lower() for value in labels):
            if label in VOICE_CALL_PROVIDERS:
                return label
        return ProviderChoices.VAPI

    @staticmethod
    def process_raw_logs(
        raw_log: dict,
        provider: str,
        span_attributes: dict | None = None,
    ) -> VoiceCallLogs:
        """
        Processes a raw log from a voice provider into a structured format.

        Args:
            raw_log: Raw call log from the provider
            provider: The call root's provider label. It is resolved with
                ``resolve_voice_provider``, so an LLM provider or an unknown
                label falls back to ``gen_ai.system``, then to Vapi.
            span_attributes: Optional ObservationSpan.span_attributes. When
                provided, the canonical recording URLs from the span (which
                may be FAGI-S3-rehosted) override the provider URLs read from
                ``raw_log``.

        Returns:
            VoiceCallLogs object containing processed call logs
        """
        if not raw_log:
            # OTLP export drops raw_log; rebuild the call-log shape from the span's call.* attrs.
            attrs = span_attributes or {}
            sim_meta = (
                (attrs.get("metadata") or {})
                if isinstance(attrs.get("metadata"), dict)
                else {}
            )
            duration = attrs.get("call.duration")
            combined_cost = attrs.get("combined_cost")
            total_cost = attrs.get("cost_breakdown.total")
            cost_cents = (
                combined_cost
                if combined_cost is not None
                else total_cost * 100
                if total_cost is not None
                else None
            )
            return {
                "call_id": sim_meta.get("call_execution_id"),
                "status": _normalize_voice_call_status(attrs.get("call.status"))
                or "completed",
                "call_type": attrs.get("call_type"),
                "ended_reason": attrs.get("ended_reason"),
                "cost_cents": cost_cents,
                "started_at": None,  # span start_time is authoritative
                "duration_seconds": _parse_duration_seconds(duration),
                "recording_url": attrs.get("conversation.recording.mono.combined"),
                "stereo_recording_url": attrs.get("conversation.recording.stereo"),
                "call_metadata": sim_meta,
            }

        provider = ObservabilityService.resolve_voice_provider(
            provider, span_attributes
        )

        if provider == ProviderChoices.RETELL:
            processed = ObservabilityService._process_retell_logs(raw_log)
        elif provider == ProviderChoices.ELEVEN_LABS:
            processed = ObservabilityService._process_eleven_labs_raw(raw_log)
        elif provider == ProviderChoices.BLAND:
            processed = ObservabilityService._process_bland_raw(raw_log)
        elif provider == ProviderChoices.TWILIO:
            processed = ObservabilityService._process_twilio_raw(raw_log)
        else:  # VAPI, and the default for any still-unrecognized label
            processed = ObservabilityService._process_vapi_logs(
                raw_log, span_attributes
            )

        if span_attributes:
            if not processed.get("ended_reason"):
                processed["ended_reason"] = span_attributes.get("ended_reason")

            from tracer.utils.vapi_recording import VapiRecordingService

            mono_s3 = span_attributes.get("recording_url") or span_attributes.get(
                "conversation.recording.mono.combined"
            )
            stereo_s3 = span_attributes.get(
                "stereo_recording_url"
            ) or span_attributes.get("conversation.recording.stereo")
            if (
                mono_s3
                and VapiRecordingService.is_fagi_s3_url(mono_s3)
                and not VapiRecordingService.is_fagi_s3_url(
                    processed.get("recording_url")
                )
            ):
                processed["recording_url"] = mono_s3
            if (
                stereo_s3
                and VapiRecordingService.is_fagi_s3_url(stereo_s3)
                and not VapiRecordingService.is_fagi_s3_url(
                    processed.get("stereo_recording_url")
                )
            ):
                processed["stereo_recording_url"] = stereo_s3

        return processed

    @staticmethod
    def _process_eleven_labs_raw(raw_log: dict) -> dict:
        """ElevenLabs ConvAI conversation raw_log -> VoiceCallLogs dump."""
        metadata = raw_log.get("metadata") or {}
        started_at = None
        if start_unix := metadata.get("start_time_unix_secs"):
            started_at = datetime.fromtimestamp(start_unix, tz=UTC).isoformat()

        transcripts = [
            {
                "id": str(uuid.uuid4()),
                "role": msg.get("role"),
                "content": msg.get("message"),
                "time": (
                    str(msg["time_in_call_secs"])
                    if msg.get("time_in_call_secs") is not None
                    else None
                ),
                "duration": None,
            }
            for msg in (raw_log.get("transcript") or [])
            if isinstance(msg, dict) and msg.get("message")
        ]
        cost = metadata.get("cost")
        processed_log: dict[str, Any] = {
            "id": None,
            "call_id": raw_log.get("conversation_id"),
            "phone_number": None,
            "status": _normalize_voice_call_status(raw_log.get("status")),
            "started_at": started_at,
            "created_at": started_at,
            "duration_seconds": _parse_duration_seconds(
                metadata.get("call_duration_secs")
            ),
            "recording_url": None,
            "cost_cents": cost if cost is not None else None,
            "transcript": transcripts,
            "call_metadata": {"agent_id": raw_log.get("agent_id")},
        }
        return VoiceCallLogs(**processed_log).model_dump()

    @staticmethod
    def _process_bland_raw(raw_log: dict) -> dict:
        """Bland.ai call raw_log -> VoiceCallLogs dump (call_length in minutes)."""
        duration_seconds = _parse_duration_seconds(
            raw_log.get("call_length"), scale=60.0, round_result=True
        )
        transcripts = [
            {
                "id": str(uuid.uuid4()),
                "role": row.get("user"),
                "content": row.get("text"),
                "time": None,
                "duration": None,
            }
            for row in (raw_log.get("transcripts") or [])
            if isinstance(row, dict) and row.get("text")
        ]
        price = raw_log.get("price")
        processed_log = {
            "id": None,
            "call_id": raw_log.get("call_id"),
            "phone_number": raw_log.get("to"),
            "status": _normalize_voice_call_status(raw_log.get("status")),
            "started_at": raw_log.get("started_at") or raw_log.get("created_at"),
            # The list's date column binds created_at.
            "created_at": raw_log.get("created_at") or raw_log.get("started_at"),
            "duration_seconds": duration_seconds,
            "recording_url": raw_log.get("recording_url"),
            "cost_cents": float(price) * 100 if price not in (None, "") else None,
            "transcript": transcripts,
            "error_message": raw_log.get("error_message"),
            "call_metadata": {
                "from": raw_log.get("from"),
                "summary": raw_log.get("summary"),
            },
        }
        return VoiceCallLogs(**processed_log).model_dump()

    @staticmethod
    def _process_twilio_raw(raw_log: dict) -> dict:
        """Twilio Call resource raw_log -> VoiceCallLogs dump (no transcript)."""
        duration = raw_log.get("duration")
        price = raw_log.get("price")
        processed_log = {
            "id": None,
            "call_id": raw_log.get("sid"),
            "phone_number": raw_log.get("to"),
            "status": _normalize_voice_call_status(raw_log.get("status")),
            "started_at": raw_log.get("start_time"),
            # The list's date column binds created_at.
            "created_at": raw_log.get("start_time") or raw_log.get("date_created"),
            "duration_seconds": _parse_duration_seconds(duration),
            "recording_url": None,
            "cost_cents": abs(float(price)) * 100 if price not in (None, "") else None,
            "transcript": [],
            "call_metadata": {
                "from": raw_log.get("from"),
                "direction": raw_log.get("direction"),
            },
        }
        return VoiceCallLogs(**processed_log).model_dump()
