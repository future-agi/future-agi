"""Readings in the sandbox: find the agents in a source, or read one version's agent
into its document and raw contract, with agent-learning-kit's hosted authoring entry
point and no build. The sandbox writes files and exits; the platform reads them."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tarfile
import threading
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, quote_plus, urlparse
from uuid import UUID, uuid4

import structlog
from django.conf import settings
from django.db import DatabaseError, InterfaceError, transaction
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentScan,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_setup import AgentVersionSetup
from simulate.serializers.agent_reading import AGENT_SCAN_SCHEMA
from simulate.serializers.harness_job import HarnessJobCreateSerializer, source_entry
from simulate.services.agent_contracts import store_version_contract
from simulate.services.agent_reading import (
    READING_DIR,
    ReadingResultInvalid,
    collect_reading,
    collect_scan,
)
from simulate.services.agent_setup import (
    AgentStoreError,
    store_agent,
    store_setup_failure,
)
from simulate.services.connected_agent_config import runtime_connection
from simulate.services.harness_credentials import agent_version_secret_ref
from simulate.services.harness_usage import (
    record_agent_reading_usage,
    require_harness_authoring,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_diagnostics import (
    persist_ephemeral_diagnostics,
    redaction_values,
)
from simulate.services.hosted_harness_gateway import (
    _CHAT_RUNTIME_PATH,
    _PRIVATE_HOST_PATTERNS,
    _alk_source_overlay,
    _authoring_egress_domains,
    _hostname_from_url,
    _normalize_egress_domains,
    _platform_egress_hosts,
    _platform_simulator_material,
    _validate_egress_host,
    _validate_resolved_egress_domains,
    acquire_source_archive,
    detect_source_prebuild_gate,
    stored_upload_name,
)
from simulate.services.hosted_sandbox import (
    E2BSandboxRuntimeProvider,
    SandboxCommandRequest,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderError,
    SandboxRuntimeProvider,
    get_sandbox_provider,
)
from simulate.services.reading_archive import scope_archive_to_subfolder
from simulate.services.reading_model_credentials import (
    EXPIRY_GRACE_SECONDS,
    MAX_LIFETIME_SECONDS,
    mark_direct_route,
    sandbox_model_material,
    spend_cap_micro,
)
from simulate.services.reading_model_credentials import (
    revoke as revoke_model_token,
)
from simulate.services.sandbox_ephemeral_key import (
    issue_platform_sandbox_key,
    revoke_ephemeral_sandbox_key,
)
from simulate.services.sandbox_stop_watch import stop_when_unwanted
from simulate.temporal.constants import READING_ACTIVITY_TIMEOUT_SECONDS

logger = structlog.get_logger(__name__)

Status = HarnessAgentVersionRuntime.PreflightStatus
Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind

ENTRYPOINT = (
    "python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json "
    f"--source /work/source --output {READING_DIR}"
)
READ_ARGS = "--read-agent-only"
# The "find the agents" command is settled on the agent-learning-kit side after the
# reading; this is the one place it changes.
SCAN_ARGS = "--find-agents"
PROFILE_PATH = "/work/provider-import-profile.json"
PROFILE_ARGS = f"--provider-profile-cache {PROFILE_PATH}"
PROFILE_KINDS = (SourceKind.PROVIDER, SourceKind.PHONE, SourceKind.LIVEKIT)
SECRETS_PATH = "/run/futureagi/secrets.json"
SIMULATOR_SECRETS_PATH = "/run/futureagi/simulator-secrets.json"
COST_FILE = f"{READING_DIR}/cost.json"
COST_MAX_BYTES = 1_048_576
_OUTPUT_TAIL = 2000
_PREPARE_TIMEOUT = 120
_SANDBOX_OVERHEAD_SECONDS = 600
_ALK_READING_MARGIN_SECONDS = 300
_COLLECT_SECONDS = 120
READING_SESSION = "agent-reading"
_POLL_INTERVAL_SECONDS = 2.0
_LIVE_DIAGNOSTICS_INTERVAL_SECONDS = 5.0
_PROVIDER_REQUEST_TIMEOUT_SECONDS = 30
_MAX_CONSECUTIVE_POLL_ERRORS = 5
_COMMAND_DISAPPEARED = "disappeared without an exit marker"
# A reading whose sandbox command did not exit before its timeout; retried on the next attempt.
_READING_TIMED_OUT = "agent_reading_timed_out"
# A crashed reading that left no failure file; the next attempt may succeed.
CRASHED = "agent_reading_crashed"
# The reading finished but not with the files agreed on; retried as well.
INVALID = "agent_reading_invalid"
READING_STOPPED = "reading_stopped"
_READING_MATERIAL = frozenset(
    {
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "ALK_HARNESS_WORKERS_AT_ONCE",
        "CLAUDE_CODE_USE_VERTEX",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "AGENTCC_BASE_URL",
        "AGENTCC_API_KEY",
    }
)
# Written to SIMULATOR_SECRETS_PATH only, never to command env or command strings.
ALK_READING_DIRECT_GATEWAY_URL = "ALK_READING_DIRECT_GATEWAY_URL"
ALK_READING_DIRECT_GATEWAY_API_KEY = "ALK_READING_DIRECT_GATEWAY_API_KEY"


@dataclass(frozen=True)
class ReadOutcome:
    """What one reading left on the version: its document stored, or why not."""

    status: str
    code: str = ""
    message: str = ""
    retryable: bool = False
    spend: dict[str, Any] | None = None
    commit_sha: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SandboxRun:
    exit_code: int
    output: str
    sandbox_id: str
    sandbox: Any = field(repr=False)
    full_output: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    secret_values: tuple[str, ...] = ()


_PREBUILD_SHORT_CIRCUIT_CODES = frozenset(
    {
        "no_agent",
        "empty_source",
        "unsupported_runtime",
        "source_too_large",
        "security_violation",
        "subfolder_not_found",
        "source_inaccessible",
    }
)
_PREBUILD_ERROR_CODES = frozenset(
    {
        "source_too_large",
        "security_violation",
        "subfolder_not_found",
        "unsupported_runtime",
        "source_inaccessible",
    }
)
_PREBUILD_GATE_FAULT_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    LookupError,
    AttributeError,
    ArithmeticError,
    RuntimeError,
    ImportError,
    SyntaxError,
    UnicodeError,
    subprocess.SubprocessError,
    tarfile.TarError,
    zipfile.BadZipFile,
    zlib.error,
)


def _has_prebuild_block(gate: Mapping[str, Any], code: str) -> bool:
    for item in gate.get("blocks") or ():
        if isinstance(item, Mapping) and str(item.get("code") or "") == code:
            return True
    return False


def _effective_prebuild_block(
    gate: Mapping[str, Any], *, bypass_no_agent: bool
) -> tuple[str, dict[str, Any]]:
    for item in gate.get("blocks") or ():
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("code") or "")
        if bypass_no_agent and code == "no_agent":
            continue
        if code in _PREBUILD_SHORT_CIRCUIT_CODES:
            return code, dict(item)
    return "", {}


def _picked_entry(
    runtime: HarnessAgentVersionRuntime,
    job_document: Mapping[str, Any] | None = None,
) -> str:
    payload = runtime.agent_payload or {}
    raw_config = payload.get("config")
    payload_config = raw_config if isinstance(raw_config, Mapping) else {}
    source = runtime.source or {}
    raw_doc_source = (
        job_document.get("source") if isinstance(job_document, Mapping) else None
    )
    doc_source = raw_doc_source if isinstance(raw_doc_source, Mapping) else {}
    raw_doc_agent = (
        job_document.get("agent") if isinstance(job_document, Mapping) else None
    )
    raw_doc_agent_config = (
        raw_doc_agent.get("config") if isinstance(raw_doc_agent, Mapping) else None
    )
    doc_agent_config: Mapping[str, Any] = (
        raw_doc_agent_config if isinstance(raw_doc_agent_config, Mapping) else {}
    )
    raw_doc_meta = (
        job_document.get("metadata") if isinstance(job_document, Mapping) else None
    )
    doc_meta = raw_doc_meta if isinstance(raw_doc_meta, Mapping) else {}
    for raw in (
        payload.get("entry"),
        payload_config.get("entry"),
        source.get("entry"),
        doc_source.get("entry"),
        doc_agent_config.get("entry"),
        doc_meta.get("agent_entry"),
    ):
        cleaned = source_entry(raw)
        if cleaned:
            return cleaned
    return ""


def _is_low_confidence_gate(gate: Mapping[str, Any]) -> bool:
    agent_conf = str(gate.get("agent_confidence") or "").strip().lower()
    if agent_conf == "low":
        return True
    conf = gate.get("confidence")
    if isinstance(conf, Mapping):
        return str(conf.get("overall") or "").strip().lower() == "low"
    if isinstance(conf, str):
        return conf.strip().lower() == "low"
    return False


def _safe_prebuild_gate(
    source_archive: bytes,
    *,
    subfolder: str = "",
    entry: str | None = None,
    log_context: str = "",
) -> dict[str, Any] | None:
    try:
        result = detect_source_prebuild_gate(
            source_archive,
            subfolder=subfolder,
            entry=entry,
        )
    except _PREBUILD_GATE_FAULT_ERRORS as exc:
        logger.warning(
            "agent_reading_prebuild_gate_failed",
            context=log_context,
            error_type=type(exc).__name__,
        )
        return None
    return dict(result) if isinstance(result, Mapping) else None


@dataclass(frozen=True)
class ReadingProgress:
    sandbox_id: str
    output: str
    command_status: str
    started_at: datetime
    finished_at: datetime | None = None
    exit_code: int | None = None
    secret_values: tuple[str, ...] = ()


def _provider() -> SandboxRuntimeProvider:
    return get_sandbox_provider()


@dataclass(frozen=True)
class _ReadingLaunch:
    spec: SandboxLaunchSpec
    env: dict[str, str]
    material: dict[str, str]
    direct_gateway_url: str | None = None
    direct_fallback_reason: str | None = None


@dataclass(frozen=True)
class _ReadingLaunchSpec:
    spec: SandboxLaunchSpec
    env: dict[str, str]
    material: dict[str, str]
    timeout_seconds: int
    token: str
    direct_gateway_url: str | None = None
    direct_fallback_reason: str | None = None


@dataclass(frozen=True)
class _ReadyReadingSandbox:
    sandbox: Any
    env: dict[str, str]
    timeout_seconds: int
    secrets_material: dict[str, str]


def _resolve_direct_gateway_egress(
    domains: set[str],
    direct_gateway_url: str | None,
    *,
    max_domains: int | None,
) -> tuple[set[str], str | None, str | None]:
    """Screen the gateway host against egress rules without ever refusing a launch."""
    url = direct_gateway_url.strip() if isinstance(direct_gateway_url, str) else ""
    if not url:
        return domains, None, "missing_gateway_url"
    try:
        parsed = urlparse(url)
        raw_host = parsed.hostname if parsed.scheme in ("http", "https") else None
    except ValueError:
        raw_host = None
    gateway_host = raw_host.strip().lower().rstrip(".") if raw_host else ""
    if not gateway_host or any(ch.isspace() for ch in gateway_host):
        logger.info(
            "agent_reading_direct_gateway_host_skipped",
            reason="invalid_gateway_url",
        )
        return domains, None, "invalid_gateway_url"
    # Screen private/reserved hosts before _platform_egress_hosts, which keeps them so
    # callers fail closed; a reading degrades to the backend route instead.
    is_private = False
    try:
        _validate_egress_host(gateway_host)
    except HostedHarnessError as exc:
        if exc.code == "egress_domain_private" or _PRIVATE_HOST_PATTERNS.match(
            gateway_host
        ):
            is_private = True
    if is_private:
        logger.info(
            "agent_reading_direct_gateway_host_skipped",
            host=gateway_host,
            reason="private_host",
        )
        return domains, None, "private_host"
    platform_hosts = _platform_egress_hosts([gateway_host])
    if not platform_hosts:
        return domains, url, None
    candidate = domains | platform_hosts
    normalized_candidate = _normalize_egress_domains(candidate)
    if max_domains is not None and len(normalized_candidate) > max_domains:
        logger.info(
            "agent_reading_direct_gateway_host_skipped",
            host=gateway_host,
            reason="egress_cap",
            max_domains=max_domains,
        )
        return domains, None, "egress_cap"
    if normalized_candidate == _normalize_egress_domains(domains):
        return domains, url, None
    return candidate, url, None


def _launch_spec(
    provider: SandboxRuntimeProvider,
    labels: dict[str, str],
    organization_id: Any = None,
) -> _ReadingLaunchSpec:
    """The sandbox's spec, environment, private simulator file and timeout, and the run's
    model token. A reading's launch makes a temporary gateway key and passes it in the
    secrets file. The caller revokes the token."""
    timeout = min(
        int(getattr(settings, "ALK_HOSTED_READING_TIMEOUT", 2400)),
        READING_ACTIVITY_TIMEOUT_SECONDS - _SANDBOX_OVERHEAD_SECONDS,
    )
    platform_material = _platform_simulator_material()
    direct_gateway_url = (
        str(
            platform_material.get("AGENTCC_BASE_URL")
            or platform_material.get("ALK_CLAUDE_GATEWAY_URL")
            or ""
        )
        .strip()
        .rstrip("/")
    )
    simulator_env, token = sandbox_model_material(
        platform_material,
        organization_id=organization_id,
        run_seconds=timeout,
        label=",".join(f"{k}={v}" for k, v in sorted(labels.items())) or "reading",
    )
    try:
        launch = _reading_launch(
            provider,
            labels,
            simulator_env,
            timeout,
            direct_gateway_url=direct_gateway_url or None,
        )
    except BaseException:
        revoke_model_token(token)
        raise
    return _ReadingLaunchSpec(
        spec=launch.spec,
        env=launch.env,
        material=launch.material,
        timeout_seconds=timeout,
        token=token,
        direct_gateway_url=launch.direct_gateway_url,
        direct_fallback_reason=launch.direct_fallback_reason,
    )


def _reading_launch(
    provider: SandboxRuntimeProvider,
    labels: dict[str, str],
    simulator_env: Mapping[str, str],
    timeout: int,
    *,
    direct_gateway_url: str | None = None,
) -> _ReadingLaunch:
    domains = set(_authoring_egress_domains(simulator_env, "", provider_profile=False))
    # The model endpoint is on the platform; a configured domain list may not name it.
    platform_host = _hostname_from_url(simulator_env["AGENTCC_BASE_URL"])
    if platform_host:
        domains.add(platform_host)
    domains, active_gateway_url, fallback_reason = _resolve_direct_gateway_egress(
        domains,
        direct_gateway_url,
        max_domains=provider.max_egress_domains,
    )
    resolved = _validate_resolved_egress_domains(
        domains, max_domains=provider.max_egress_domains
    )
    allowed_domains = tuple(sorted(resolved if resolved is not None else domains))
    if provider.name == "e2b":
        cpu_units, memory_mb, disk_gb = E2BSandboxRuntimeProvider.configured_resources()
    else:
        cpu_units, memory_mb, disk_gb = 2, 4096, 10
    ttl_seconds = max(600, timeout + 300)
    spec = SandboxLaunchSpec(
        cpu_units=cpu_units,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        ttl_seconds=ttl_seconds,
        os_user=str(getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")),
        labels=labels,
        allowed_domains=allowed_domains,
    )
    material = {
        **{
            name: value
            for name, value in simulator_env.items()
            if name in _READING_MATERIAL
        },
        "HARNESS_OBSERVABILITY": "off",
    }
    env = {
        **material,
        "PATH": _CHAT_RUNTIME_PATH,
        "PYTHONUNBUFFERED": "1",
        "ALK_READING_MAX_DURATION_SECONDS": str(
            max(60, timeout - _ALK_READING_MARGIN_SECONDS - _COLLECT_SECONDS)
        ),
        "ALK_READING_MAX_MODEL_CALLS": str(
            int(getattr(settings, "ALK_HOSTED_READING_MAX_MODEL_CALLS", 60))
        ),
    }
    return _ReadingLaunch(
        spec=spec,
        env=env,
        material=material,
        direct_gateway_url=active_gateway_url,
        direct_fallback_reason=fallback_reason,
    )


_CAPACITY_WAIT_STATE = threading.local()


def _capacity_wait_locals() -> threading.local:
    return _CAPACITY_WAIT_STATE


@contextmanager
def capacity_wait_mode(
    *,
    yield_on_capacity: bool = False,
    environment_id: str | None = None,
    deadline_monotonic: float | None = None,
    caller_enqueued_at: datetime | None = None,
):
    """``caller_enqueued_at`` is when the reading first began to wait, carried by
    the workflow across turns; the launch loop uses it as its place in the queue."""
    state = _capacity_wait_locals()
    prev = getattr(state, "config", None)
    state.config = (
        yield_on_capacity,
        environment_id,
        deadline_monotonic,
        caller_enqueued_at,
    )
    try:
        yield
    finally:
        state.config = prev


def _heartbeat_if_in_activity() -> None:
    try:
        from temporalio import activity
    except ImportError:
        return
    if not activity.in_activity():
        return
    try:
        activity.heartbeat("waiting_for_sandbox_capacity")
    except RuntimeError:
        logger.debug("agent_reading_activity_heartbeat_skipped", exc_info=True)


def _reading_stopped() -> HostedHarnessError:
    return HostedHarnessError(
        READING_STOPPED,
        "The build was stopped, so reading the agent stopped too.",
        status_code=409,
        retryable=False,
    )


@contextmanager
def _sandbox(
    source_archive: bytes,
    job_document: Mapping[str, Any],
    labels,
    files: Mapping[str, bytes] | None = None,
    on_created: Callable[[Any], None] | None = None,
    still_wanted: Callable[[], bool] | None = None,
    *,
    organization_id: Any = None,
) -> Iterator[_ReadyReadingSandbox]:
    """A sandbox with the source and job document in place, deleted on the way out.
    With ``still_wanted``, it is deleted as soon as that answers False, and the
    reading ends with ``reading_stopped``. The run's model token is revoked on the
    way out too."""
    import random
    import time
    import uuid as uuid_mod

    from simulate.models import SandboxSlot
    from simulate.services.hosted_sandbox import (
        SandboxCapacityError,
        SandboxNotFoundError,
    )
    from simulate.services.sandbox_admission import (
        ACQUIRING_LEASE_SECONDS,
        AgentReadingCapacityDeferred,
        SandboxCapacityDeferred,
        acquire_platform_slot,
        activate_slot,
        refresh_acquiring_lease,
        release_slot,
        release_slot_by_provider_ref,
        release_waiting_slots_by_prefix,
        set_provider_cooldown,
        slot_lease_heartbeat,
        upsert_waiting_slot,
    )

    if still_wanted is not None and not still_wanted():
        raise _reading_stopped()

    provider = _provider()
    launch = _launch_spec(provider, labels, organization_id)
    spec = launch.spec
    env = launch.env
    material = launch.material
    timeout = launch.timeout_seconds
    token = launch.token
    direct_gateway_url = launch.direct_gateway_url
    direct_fallback_reason = launch.direct_fallback_reason
    ephemeral_run_id: str | None = None
    ephemeral_key_id: str | None = None
    (
        yield_on_capacity,
        environment_id,
        deadline_monotonic,
        carried_wait_started_at,
    ) = getattr(_capacity_wait_locals(), "config", None) or (False, None, None, None)

    call_hex = uuid_mod.uuid4().hex[:12]
    owner_id = (
        f"design:{environment_id}:{call_hex}"
        if environment_id
        else str(uuid_mod.uuid4())
    )
    loop_started_at = timezone.now()
    # Keep the first wait's place across workflow turns; never a time in the future.
    wait_started_at = (
        min(carried_wait_started_at, loop_started_at)
        if carried_wait_started_at is not None
        else loop_started_at
    )
    attempt_wait = 0
    sandbox = None
    slot = None

    try:
        while True:
            if still_wanted is not None and not still_wanted():
                raise _reading_stopped()
            slot = acquire_platform_slot(
                SandboxSlot.Kind.AGENT_READING,
                owner_id,
                organization_id=None,
                lease_seconds=ACQUIRING_LEASE_SECONDS,
                caller_enqueued_at=wait_started_at,
            )
            if slot is None:
                if yield_on_capacity:
                    raise SandboxCapacityDeferred(
                        "agent reading waiting for platform capacity",
                        retry_after_seconds=10.0,
                    )
                if deadline_monotonic is not None and (
                    deadline_monotonic - time.monotonic() < 300.0
                ):
                    if environment_id:
                        upsert_waiting_slot(
                            SandboxSlot.Kind.AGENT_READING,
                            owner_id,
                            retry_after_seconds=15.0,
                        )
                    raise AgentReadingCapacityDeferred(retry_after_seconds=15.0)
                if environment_id:
                    upsert_waiting_slot(SandboxSlot.Kind.AGENT_READING, owner_id)
                attempt_wait += 1
                floor = min(5.0 * (2 ** min(attempt_wait - 1, 3)), 15.0)
                _heartbeat_if_in_activity()
                time.sleep(random.uniform(floor * 0.5, floor))
                continue

            if environment_id:
                release_waiting_slots_by_prefix(
                    SandboxSlot.Kind.AGENT_READING,
                    f"design:{environment_id}:",
                    reason="admitted",
                )
            refresh_acquiring_lease(slot.id, ttl_seconds=ACQUIRING_LEASE_SECONDS)
            try:
                with slot_lease_heartbeat(
                    slot.id, acquiring=True, lease_seconds=ACQUIRING_LEASE_SECONDS
                ):
                    sandbox = provider.create(
                        spec, timeout=provider.create_timeout_seconds
                    )
                break
            except SandboxCapacityError as exc:
                retry_after = float(exc.retry_after_seconds or 5.0)
                if exc.unverified_sandbox_id:
                    activate_slot(
                        slot.id,
                        provider_ref=exc.unverified_sandbox_id,
                        ttl_seconds=spec.ttl_seconds,
                        kind=SandboxSlot.Kind.AGENT_READING,
                        owner_id=owner_id,
                    )
                else:
                    release_slot(slot.id, reason="rate_limited")
                set_provider_cooldown(retry_after)
                if yield_on_capacity:
                    raise SandboxCapacityDeferred(
                        str(exc), retry_after_seconds=retry_after
                    ) from exc
                if deadline_monotonic is not None and (
                    deadline_monotonic - time.monotonic() < 300.0
                ):
                    if environment_id:
                        upsert_waiting_slot(
                            SandboxSlot.Kind.AGENT_READING,
                            owner_id,
                            wait_reason=SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED,
                            retry_after_seconds=retry_after,
                        )
                    raise AgentReadingCapacityDeferred(
                        retry_after_seconds=retry_after
                    ) from exc
                if environment_id:
                    upsert_waiting_slot(
                        SandboxSlot.Kind.AGENT_READING,
                        owner_id,
                        wait_reason=SandboxSlot.WaitReason.PROVIDER_RATE_LIMITED,
                    )
                attempt_wait += 1
                floor = max(
                    min(5.0 * (2 ** min(attempt_wait - 1, 3)), 60.0), retry_after
                )
                _heartbeat_if_in_activity()
                time.sleep(random.uniform(floor * 0.5, floor))
                continue
            except Exception as exc:
                unverified_id = getattr(exc, "unverified_sandbox_id", None)
                if unverified_id:
                    activate_slot(
                        slot.id,
                        provider_ref=unverified_id,
                        ttl_seconds=spec.ttl_seconds,
                        kind=SandboxSlot.Kind.AGENT_READING,
                        owner_id=owner_id,
                    )
                else:
                    release_slot(slot.id, reason="create_failed")
                raise

        assert sandbox is not None and slot is not None
        activate_slot(
            slot.id,
            provider_ref=str(sandbox.id),
            ttl_seconds=spec.ttl_seconds,
            kind=SandboxSlot.Kind.AGENT_READING,
            owner_id=owner_id,
        )
        with stop_when_unwanted(provider, sandbox, still_wanted) as stopped:
            try:
                if on_created is not None:
                    on_created(sandbox)
                if stopped.is_set():
                    raise _reading_stopped()
                if still_wanted is not None:
                    try:
                        wanted = bool(still_wanted())
                    except Exception as exc:  # noqa: BLE001 - carry on past transient stop-check errors
                        logger.warning(
                            "agent_reading_stop_check_failed",
                            sandbox_id=str(sandbox.id),
                            error_type=type(exc).__name__,
                        )
                        wanted = True
                    if not wanted:
                        raise _reading_stopped()
                upload_material = dict(material)
                fallback_reason = direct_fallback_reason
                ephemeral = None
                if direct_gateway_url is not None:
                    reading_model = str(material.get("ALK_HARNESS_MODEL") or "").strip()
                    if not reading_model or reading_model == "*":
                        fallback_reason = "missing_model"
                    else:
                        base_run_id = (
                            str(job_document.get("run_id") or "").strip() or owner_id
                        )
                        candidate_run_id = f"{uuid_mod.uuid4().hex[:8]}-{base_run_id}"
                        key_ttl = min(
                            max(0, int(timeout)) + EXPIRY_GRACE_SECONDS,
                            MAX_LIFETIME_SECONDS,
                        )
                        try:
                            ephemeral = issue_platform_sandbox_key(
                                run_id=candidate_run_id,
                                models=[reading_model],
                                customer_organization_id=organization_id,
                                max_spend_usd=spend_cap_micro() / 1_000_000,
                                ttl_seconds=key_ttl,
                                speech_relay=False,
                            )
                        except Exception as exc:  # noqa: BLE001 - readings degrade to backend route
                            fallback_reason = (
                                getattr(exc, "code", None) or "key_issue_failed"
                            )
                            logger.warning(
                                "agent_reading_direct_key_issue_failed",
                                run_id=candidate_run_id,
                                reason=fallback_reason,
                                error_type=type(exc).__name__,
                            )
                            ephemeral = None
                        else:
                            if (
                                ephemeral is None
                                or not str(
                                    getattr(ephemeral, "api_key", "") or ""
                                ).strip()
                                or not str(
                                    getattr(ephemeral, "key_id", "") or ""
                                ).strip()
                            ):
                                fallback_reason = "no_key_returned"
                                ephemeral = None
                            else:
                                ephemeral_run_id = candidate_run_id
                                ephemeral_key_id = ephemeral.key_id
                reading_kind = (
                    labels.get("futureagi.reading")
                    if isinstance(labels, Mapping)
                    else None
                )
                if ephemeral is not None and direct_gateway_url is not None:
                    upload_material[ALK_READING_DIRECT_GATEWAY_URL] = direct_gateway_url
                    upload_material[ALK_READING_DIRECT_GATEWAY_API_KEY] = (
                        ephemeral.api_key
                    )
                    mark_direct_route(token)
                    logger.info(
                        "agent_reading_model_route_selected",
                        route="direct",
                        sandbox_id=str(sandbox.id),
                        run_id=ephemeral_run_id,
                        reading=reading_kind,
                    )
                else:
                    logger.info(
                        "agent_reading_model_route_selected",
                        route="backend",
                        reason=fallback_reason or "no_key_returned",
                        sandbox_id=str(sandbox.id),
                        reading=reading_kind,
                    )
                with slot_lease_heartbeat(slot.id, acquiring=False):
                    ready, ready_env = _prepared(
                        sandbox,
                        source_archive,
                        job_document,
                        upload_material,
                        files,
                        env,
                    )
                    yield _ReadyReadingSandbox(
                        sandbox=ready,
                        env=ready_env,
                        timeout_seconds=timeout,
                        secrets_material=upload_material,
                    )
                if stopped.is_set():
                    raise _reading_stopped()
            except Exception:
                if stopped.is_set():
                    raise _reading_stopped() from None
                raise
            finally:
                absent = False
                try:
                    absent = (
                        provider.delete(sandbox, timeout=120, wait=True) is not False
                    )
                except SandboxNotFoundError:
                    absent = True
                except Exception:  # noqa: BLE001 - the lease deletes a sandbox left behind
                    logger.warning(
                        "reading_sandbox_not_deleted",
                        sandbox=str(sandbox.id),
                        exc_info=True,
                    )
                if absent:
                    release_slot_by_provider_ref(str(sandbox.id), reason="deleted")
    finally:
        try:
            revoke_model_token(token)
        except Exception:  # noqa: BLE001 - token still expires on its own
            logger.warning(
                "agent_reading_model_token_revoke_failed",
                exc_info=True,
            )
        if ephemeral_key_id is not None and ephemeral_run_id is not None:
            try:
                revoke_ephemeral_sandbox_key(ephemeral_run_id, key_id=ephemeral_key_id)
            except Exception:  # noqa: BLE001 - failed revokes are retried by sweep
                logger.warning(
                    "agent_reading_direct_key_revoke_failed",
                    run_id=ephemeral_run_id,
                    key_id=ephemeral_key_id,
                    exc_info=True,
                )


def _prepared(sandbox, source_archive, job_document, material, files, env):
    sandbox.fs.upload_file(source_archive, "/work/source.tar.gz")
    sandbox.fs.upload_file(
        json.dumps(job_document, sort_keys=True, separators=(",", ":")).encode(),
        "/work/job.json",
    )
    sandbox.fs.upload_file(b"{}", SECRETS_PATH)
    sandbox.fs.upload_file(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode(),
        SIMULATOR_SECRETS_PATH,
    )
    for path, body in (files or {}).items():
        sandbox.fs.upload_file(body, path)
    overlay = _alk_source_overlay()
    if overlay is not None:
        sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
        env = {**env, "PYTHONPATH": "/work/alk-src"}
    prepared = sandbox.process.exec(
        (
            "mkdir -p /work/alk-src && tar -xzf /work/alk-src.tar.gz -C /work/alk-src"
            " && rm /work/alk-src.tar.gz && "
            if overlay is not None
            else ""
        )
        + "tar -xzf /work/source.tar.gz -C /work && rm /work/source.tar.gz && "
        "chown -R svc-control:svc-control /work/source && "
        "chmod -R a-w /work/source && "
        f"chmod 0600 /work/job.json {SECRETS_PATH} {SIMULATOR_SECRETS_PATH}",
        timeout=_PREPARE_TIMEOUT,
    )
    if prepared.exit_code:
        logger.warning(
            "reading_source_prepare_failed",
            exit_code=prepared.exit_code,
            output_tail=str(prepared.result or "")[-500:],
        )
        raise HostedHarnessError(
            "reading_source_prepare_failed",
            "The source couldn't be prepared for reading. Try again.",
            status_code=502,
            retryable=True,
        )
    return sandbox, env


def _supports_async_session(process: Any) -> bool:
    return all(
        callable(getattr(process, method, None))
        for method in (
            "create_session",
            "execute_session_command",
            "get_session_command",
            "get_session_command_logs",
        )
    )


def _emit_reading_progress(
    on_progress: Callable[[ReadingProgress], None] | None,
    progress: ReadingProgress,
    *,
    command_id: str = "",
) -> bool:
    if on_progress is None:
        return False
    try:
        on_progress(progress)
        return True
    except Exception:  # noqa: BLE001 - diagnostics must never break reading/scan
        logger.warning(
            "reading_live_diagnostics_failed",
            sandbox_id=progress.sandbox_id,
            command_id=command_id,
            command_status=progress.command_status,
            exc_info=True,
        )
        return False


def _run_async_reading(
    sandbox: Any,
    *,
    command: str,
    env: dict[str, str],
    timeout: int,
    started_at: datetime,
    secret_values: tuple[str, ...],
    on_progress: Callable[[ReadingProgress], None] | None,
) -> tuple[int, str, datetime]:
    """Start a reading command in a sandbox session, streaming live logs until exit."""
    sandbox_id = str(sandbox.id)
    sandbox.process.create_session(READING_SESSION)
    delete_session = getattr(sandbox.process, "delete_session", None)
    cmd_id = ""
    last_output = ""
    last_flushed_output: str | None = None
    last_flush_monotonic = 0.0
    last_log_check_monotonic = 0.0
    deadline = time.monotonic() + max(0, timeout)

    def _read_logs() -> str:
        nonlocal last_output
        if not cmd_id:
            return last_output
        try:
            logs = sandbox.process.get_session_command_logs(
                READING_SESSION,
                cmd_id,
                request_timeout=_PROVIDER_REQUEST_TIMEOUT_SECONDS,
            )
            output = str(getattr(logs, "output", "") or "")
            if output:
                last_output = output
            return output or last_output
        except Exception:  # noqa: BLE001 - transient log read failure must not abort polling
            logger.warning(
                "reading_live_logs_read_failed",
                sandbox_id=sandbox_id,
                command_id=cmd_id,
                exc_info=True,
            )
            return last_output

    def _flush(
        output: str,
        *,
        command_status: str,
        finished_at: datetime | None = None,
        exit_code: int | None = None,
        force: bool = False,
    ) -> None:
        nonlocal last_flushed_output, last_flush_monotonic
        if not force and output == last_flushed_output:
            return
        succeeded = _emit_reading_progress(
            on_progress,
            ReadingProgress(
                sandbox_id=sandbox_id,
                output=output,
                command_status=command_status,
                started_at=started_at,
                finished_at=finished_at,
                exit_code=exit_code,
                secret_values=secret_values,
            ),
            command_id=cmd_id,
        )
        last_flush_monotonic = time.monotonic()
        if succeeded:
            last_flushed_output = output

    final_flushed = False
    consecutive_poll_errors = 0
    try:
        started_cmd = sandbox.process.execute_session_command(
            READING_SESSION,
            SandboxCommandRequest(
                command=command,
                env=env,
                run_async=True,
                suppress_input_echo=True,
            ),
        )
        cmd_id = str(started_cmd.cmd_id)
        first_poll = True

        while True:
            if first_poll and getattr(started_cmd, "exit_code", None) is not None:
                status: Any = started_cmd
                first_poll = False
            else:
                first_poll = False
                try:
                    status = sandbox.process.get_session_command(
                        READING_SESSION,
                        cmd_id,
                        request_timeout=_PROVIDER_REQUEST_TIMEOUT_SECONDS,
                    )
                except SandboxNotFoundError:
                    raise
                except Exception as exc:  # noqa: BLE001 - retry bounded transient status poll glitches
                    if isinstance(
                        exc, SandboxProviderError
                    ) and _COMMAND_DISAPPEARED in str(exc):
                        raise
                    consecutive_poll_errors += 1
                    logger.warning(
                        "reading_status_poll_failed",
                        sandbox_id=sandbox_id,
                        command_id=cmd_id,
                        consecutive_errors=consecutive_poll_errors,
                        exc_info=True,
                    )
                    if consecutive_poll_errors >= _MAX_CONSECUTIVE_POLL_ERRORS:
                        raise
                    status = None
                else:
                    consecutive_poll_errors = 0

            if status is not None and status.exit_code is not None:
                exit_code = int(status.exit_code)
                finished_at = timezone.now()
                raw_output = _read_logs()
                _flush(
                    raw_output,
                    command_status="finished" if exit_code == 0 else "failed",
                    finished_at=finished_at,
                    exit_code=exit_code,
                    force=True,
                )
                final_flushed = True
                return exit_code, raw_output, finished_at

            now = time.monotonic()
            if now >= deadline:
                finished_at = timezone.now()
                raw_output = _read_logs()
                _flush(
                    raw_output,
                    command_status="timed_out",
                    finished_at=finished_at,
                    exit_code=None,
                    force=True,
                )
                final_flushed = True
                raise HostedHarnessError(
                    _READING_TIMED_OUT,
                    "Reading the agent timed out. Try again.",
                    status_code=504,
                    retryable=True,
                )

            if status is not None and on_progress is not None:
                interval_elapsed = (
                    last_flushed_output is None
                    or now - last_log_check_monotonic
                    >= _LIVE_DIAGNOSTICS_INTERVAL_SECONDS
                )
                if interval_elapsed or not last_flushed_output:
                    current_output = _read_logs()
                    last_log_check_monotonic = now
                    if (
                        last_flushed_output is None
                        or (not last_flushed_output and bool(current_output))
                        or now - last_flush_monotonic
                        >= _LIVE_DIAGNOSTICS_INTERVAL_SECONDS
                    ):
                        _flush(
                            current_output,
                            command_status="running",
                            force=last_flushed_output is None,
                        )

            remaining = deadline - time.monotonic()
            if remaining > 0 and _POLL_INTERVAL_SECONDS > 0:
                time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))
    except Exception:
        if not final_flushed:
            raw_output = _read_logs()
            _flush(
                raw_output,
                command_status="failed",
                finished_at=timezone.now(),
                exit_code=None,
                force=True,
            )
        raise
    except BaseException:
        if not final_flushed:
            # Cancellation / KeyboardInterrupt: avoid blocking on a remote log RPC.
            _flush(
                last_output,
                command_status="failed",
                finished_at=timezone.now(),
                exit_code=None,
                force=True,
            )
        raise
    finally:
        if callable(delete_session):
            try:
                delete_session(READING_SESSION)
            except Exception:  # noqa: BLE001 - sandbox deletion cleans up regardless
                logger.debug(
                    "reading_session_delete_failed",
                    sandbox_id=sandbox_id,
                    session_id=READING_SESSION,
                    exc_info=True,
                )


def run_reading(
    source_archive: bytes,
    job_document: Mapping[str, Any],
    *,
    args: str,
    labels: dict[str, str],
    collect: Callable[[SandboxRun], Any],
    files: Mapping[str, bytes] | None = None,
    on_created: Callable[[Any], None] | None = None,
    still_wanted: Callable[[], bool] | None = None,
    on_progress: Callable[[ReadingProgress], None] | None = None,
    organization_id: Any = None,
) -> Any:
    """Run one reading command in a fresh sandbox and hand its files to ``collect``
    before the sandbox goes away. The sandbox reaches models on a token of its own,
    bound to ``organization_id``; without one the reading is refused."""
    with _sandbox(
        source_archive,
        job_document,
        labels,
        files,
        on_created,
        still_wanted=still_wanted,
        organization_id=organization_id,
    ) as ready:
        sandbox = ready.sandbox
        env = ready.env
        timeout = ready.timeout_seconds
        secrets_material = ready.secrets_material
        started_at = timezone.now()
        command = f"rm -rf {READING_DIR} && {ENTRYPOINT} {args}"
        secret_values = redaction_values(env, secrets_material)
        if _supports_async_session(sandbox.process):
            exit_code, raw_output, finished_at = _run_async_reading(
                sandbox,
                command=command,
                env=env,
                timeout=timeout,
                started_at=started_at,
                secret_values=secret_values,
                on_progress=on_progress,
            )
        else:
            try:
                run = sandbox.process.exec(command, env=env, timeout=timeout)
            except BaseException:
                _emit_reading_progress(
                    on_progress,
                    ReadingProgress(
                        sandbox_id=str(sandbox.id),
                        output="",
                        command_status="failed",
                        started_at=started_at,
                        finished_at=timezone.now(),
                        exit_code=None,
                        secret_values=secret_values,
                    ),
                )
                raise
            finished_at = timezone.now()
            exit_code = int(run.exit_code or 0)
            raw_output = str(run.result or "")
            _emit_reading_progress(
                on_progress,
                ReadingProgress(
                    sandbox_id=str(sandbox.id),
                    output=raw_output,
                    command_status="finished" if exit_code == 0 else "failed",
                    started_at=started_at,
                    finished_at=finished_at,
                    exit_code=exit_code,
                    secret_values=secret_values,
                ),
            )
        return collect(
            SandboxRun(
                exit_code=exit_code,
                output=raw_output[-_OUTPUT_TAIL:],
                sandbox_id=str(sandbox.id),
                sandbox=sandbox,
                full_output=raw_output,
                started_at=started_at,
                finished_at=finished_at,
                secret_values=secret_values,
            )
        )


def _persist_live_diagnostics(
    progress: ReadingProgress,
    *,
    scope: str,
    organization_id: Any,
    resource_id: Any,
) -> dict[str, Any] | None:
    """Best-effort redacted S3 capture for an in-flight or finished reading/scan."""
    try:
        return persist_ephemeral_diagnostics(
            scope=scope,
            organization_id=organization_id,
            resource_id=resource_id,
            sandbox_id=progress.sandbox_id,
            entrypoint_log=progress.output,
            exit_code=progress.exit_code,
            command_status=progress.command_status,
            started_at=progress.started_at,
            finished_at=progress.finished_at,
            cleaned_at=None,
            secret_values=progress.secret_values,
        )
    except Exception:  # noqa: BLE001 - diagnostics must never break reading/scan
        logger.warning(
            "reading_diagnostics_not_persisted",
            scope=scope,
            resource_id=str(resource_id),
            exc_info=True,
        )
        return None


def _persist_reading_diagnostics(
    run: SandboxRun,
    *,
    scope: str,
    organization_id: Any,
    resource_id: Any,
) -> dict[str, Any] | None:
    """Best-effort redacted S3 capture of an ephemeral reading/scan sandbox run."""
    return _persist_live_diagnostics(
        ReadingProgress(
            sandbox_id=run.sandbox_id,
            output=run.full_output or run.output or "",
            command_status="finished" if run.exit_code == 0 else "failed",
            started_at=run.started_at or timezone.now(),
            finished_at=run.finished_at,
            exit_code=run.exit_code,
            secret_values=run.secret_values,
        ),
        scope=scope,
        organization_id=organization_id,
        resource_id=resource_id,
    )


def _save_runtime_diagnostics(
    runtime_id: UUID, diagnostics_meta: dict[str, Any] | None
) -> None:
    if not diagnostics_meta:
        return
    try:
        with transaction.atomic():
            locked = (
                HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
                .only("id", "preflight_report")
                .filter(id=runtime_id)
                .first()
            )
            if locked is None:
                return
            report = dict(locked.preflight_report or {})
            report["_diagnostics"] = diagnostics_meta
            HarnessAgentVersionRuntime.no_workspace_objects.filter(id=locked.id).update(
                preflight_report=report, updated_at=timezone.now()
            )
    except Exception:  # noqa: BLE001 - diagnostics metadata save is fail-open
        logger.warning(
            "runtime_diagnostics_metadata_not_saved",
            runtime_id=str(runtime_id),
            exc_info=True,
        )


class _DiagnosticsRecorder:
    """Persists live reading/scan progress and retries terminal capture inside ``collect``
    if the final flush transiently failed."""

    def __init__(
        self,
        *,
        scope: str,
        organization_id: Any,
        resource_id: Any,
        save_meta: Callable[[dict[str, Any] | None], None],
    ) -> None:
        self.scope = scope
        self.organization_id = organization_id
        self.resource_id = resource_id
        self._save_meta = save_meta
        self.meta: dict[str, Any] | None = None
        self.terminal_saved = False

    def on_progress(self, progress: ReadingProgress) -> None:
        meta = _persist_live_diagnostics(
            progress,
            scope=self.scope,
            organization_id=self.organization_id,
            resource_id=self.resource_id,
        )
        if meta is None:
            return
        self.meta = meta
        self._save_meta(meta)
        if progress.finished_at is not None or progress.command_status != "running":
            self.terminal_saved = True

    def ensure_final(self, run: SandboxRun) -> dict[str, Any] | None:
        if not self.terminal_saved:
            meta = _persist_reading_diagnostics(
                run,
                scope=self.scope,
                organization_id=self.organization_id,
                resource_id=self.resource_id,
            )
            if meta is not None:
                self.meta = meta
                self._save_meta(meta)
                self.terminal_saved = True
        return self.meta


def _runtime_diagnostics_recorder(
    runtime: HarnessAgentVersionRuntime,
) -> _DiagnosticsRecorder:
    return _DiagnosticsRecorder(
        scope="connect",
        organization_id=runtime.organization_id,
        resource_id=runtime.agent_version_id,
        save_meta=lambda meta: _save_runtime_diagnostics(runtime.id, meta),
    )


def _runtime_progress_saver(
    runtime: HarnessAgentVersionRuntime,
) -> Callable[[ReadingProgress], None]:
    return _runtime_diagnostics_recorder(runtime).on_progress


def _save_scan_diagnostics(
    scan_id: UUID, diagnostics_meta: dict[str, Any] | None
) -> None:
    if not diagnostics_meta:
        return
    try:
        with transaction.atomic():
            locked = (
                AgentScan.no_workspace_objects.select_for_update()
                .only("id", "status", "report")
                .filter(id=scan_id)
                .first()
            )
            if locked is None or locked.status not in (
                AgentScan.Status.PENDING,
                AgentScan.Status.RUNNING,
            ):
                return
            report = dict(locked.report or {})
            report["_diagnostics"] = diagnostics_meta
            AgentScan.no_workspace_objects.filter(id=locked.id).update(
                report=report, updated_at=timezone.now()
            )
    except Exception:  # noqa: BLE001 - diagnostics metadata save is fail-open
        logger.warning(
            "scan_diagnostics_metadata_not_saved",
            scan_id=str(scan_id),
            exc_info=True,
        )


def _save_runtime_prebuild_gate(
    runtime: HarnessAgentVersionRuntime,
    gate: Mapping[str, Any] | None,
    *,
    picked_entry: str = "",
    bypassed_no_agent: bool = False,
) -> None:
    from simulate.services.harness_agent_versions import prebuild_gate_tiers_payload

    tiers = prebuild_gate_tiers_payload(
        prebuild_gate=gate,
        picked_entry=picked_entry,
        bypassed_no_agent=bypassed_no_agent,
        secret_values=_process_reading_secrets(),
    )
    if not tiers:
        return
    try:
        with transaction.atomic():
            locked = (
                HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
                .only("id", "preflight_report")
                .filter(id=runtime.id)
                .first()
            )
            if locked is None:
                return
            report = {**(locked.preflight_report or {}), **tiers}
            HarnessAgentVersionRuntime.no_workspace_objects.filter(id=locked.id).update(
                preflight_report=report, updated_at=timezone.now()
            )
            runtime.preflight_report = report
    except (DatabaseError, InterfaceError):
        logger.warning(
            "runtime_prebuild_gate_not_saved",
            runtime_id=str(runtime.id),
            exc_info=True,
        )


def _spend(sandbox) -> dict[str, Any] | None:
    from simulate.services.agent_reading import _json_object

    try:
        return _json_object(sandbox, COST_FILE, COST_MAX_BYTES)
    except ReadingResultInvalid as exc:
        if exc.code != "reading_file_missing":
            logger.warning(
                "agent_reading_spend_unreadable",
                sandbox_id=str(sandbox.id),
                code=exc.code,
                exc_info=True,
            )
        return None


def _crashed(run: SandboxRun) -> dict[str, Any]:
    logger.warning(
        "agent_reading_crashed",
        exit_code=run.exit_code,
        output_chars=len(run.output or ""),
    )
    return {
        "domain": "agent",
        "stage": "understanding_agent",
        "code": CRASHED,
        "message": "Reading the agent stopped before it finished. Try again.",
        "retryable": True,
        "details": {"exit_code": run.exit_code},
    }


def _invalid(error: ReadingResultInvalid) -> dict[str, Any]:
    return {
        "domain": "agent",
        "stage": "understanding_agent",
        "code": INVALID,
        "message": f"{error.code}: {error.path}",
        "retryable": True,
        "details": {"file": error.path, "reason": error.code},
    }


def _job_defaults() -> dict[str, Any]:
    fields = HarnessJobCreateSerializer().fields
    return {
        name: fields[name].run_validation({})
        for name in ("runtime", "security", "retry")
    }


def _source_document(
    kind: str,
    source: Mapping[str, Any],
    access: Mapping[str, Any],
    entry: str = "",
):
    if kind in PROFILE_KINDS:
        return {"kind": "provider", "visibility": "public"}
    if kind == SourceKind.ARCHIVE:
        document = {
            "kind": "archive",
            "archive_artifact_id": source.get("archive_artifact_id"),
        }
    else:
        document = {
            "kind": "github",
            "repository": source.get("repository"),
            "visibility": access.get("visibility") or "public",
        }
        for name in ("ref", "commit_sha", "subfolder"):
            if source.get(name):
                document[name] = source[name]
        if access.get("installation_id"):
            document["installation_id"] = str(access["installation_id"])
    if entry:
        document["entry"] = entry
    return document


def reading_job_document(
    definition: AgentDefinition, runtime: HarnessAgentVersionRuntime
) -> dict[str, Any]:
    """The job a reading runs on: the version's source and settings, credential
    names only, the same shape a build's job carries."""
    from simulate.services.harness_agent_versions import version_credential_names

    payload = runtime.agent_payload or {}
    names = version_credential_names(runtime)
    agent = {
        "connector": str(payload.get("connector") or "auto"),
        "config": dict(payload.get("config") or {}),
        "secret_refs": {name: agent_version_secret_ref(name) for name in names},
    }
    for name in ("mode", "call_direction"):
        if payload.get(name):
            agent[name] = payload[name]
    agent = hosted_reading_agent(runtime, agent)
    metadata = {
        "name": definition.agent_name,
        "agent_name": definition.agent_name,
        "authoring_key": definition.agent_name,
        "generic_harness_v1": True,
        "environment_value_names": sorted(name.upper() for name in names),
        "agent_definition_id": str(definition.id),
        "agent_version_id": str(runtime.agent_version_id),
        "reading": "agent",
    }
    offered = _offered_evals(runtime)
    if offered:
        metadata["available_evals"] = offered
    return {
        "schema_version": "futureagi.harness-job.v1",
        "job_id": str(runtime.agent_version_id),
        "run_id": str(uuid4()),
        "execution": "hosted",
        "source": _source_document(
            runtime.source_kind,
            runtime.source or {},
            payload.get("source_access") or {},
            source_entry(payload.get("entry")),
        ),
        "agent": agent,
        "scenario_count": 1,
        **_job_defaults(),
        "metadata": metadata,
    }


def _offered_evals(runtime: HarnessAgentVersionRuntime) -> list[dict[str, Any]]:
    """The evals a fresh build of this version is offered, so the reading it seeds
    from was made from the same list."""
    from simulate.services.harness_evals import briefing_evals

    try:
        return briefing_evals(runtime.organization, runtime.workspace)
    except Exception:  # noqa: BLE001 - a catalogue never fails a reading
        logger.exception(
            "agent_reading_eval_catalogue_failed",
            agent_version_id=str(runtime.agent_version_id),
        )
        return []


def scan_job_document(scan: AgentScan) -> dict[str, Any]:
    source = scan.source or {}
    kind = SourceKind.ARCHIVE if source.get("kind") == "archive" else SourceKind.GITHUB
    folder = (
        stored_upload_name(scan.organization_id, source.get("archive_artifact_id"))
        if kind == SourceKind.ARCHIVE
        else None
    )
    name = str(source.get("repository") or folder or "upload")
    return {
        "schema_version": "futureagi.harness-job.v1",
        "job_id": str(scan.id),
        "run_id": str(uuid4()),
        "execution": "hosted",
        "source": _source_document(kind, source, source),
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
        **_job_defaults(),
        "metadata": {
            "name": name,
            **({"agent_name": folder} if folder else {}),
            "generic_harness_v1": True,
            "environment_value_names": [],
            "reading": "scan",
        },
    }


def version_source(runtime: HarnessAgentVersionRuntime) -> dict[str, Any]:
    """The source as the acquirer reads it: identity plus how it is reached."""
    access = (runtime.agent_payload or {}).get("source_access") or {}
    return {
        "kind": str(runtime.source_kind),
        **{name: value for name, value in (runtime.source or {}).items() if value},
        **{
            name: access[name]
            for name in ("visibility", "installation_id")
            if access.get(name)
        },
    }


def _channel(document: Mapping[str, Any]) -> str:
    Types = AgentDefinition.AgentTypeChoices
    return Types.VOICE if document.get("type") == "voice" else Types.TEXT


def _first_reading(runtime: HarnessAgentVersionRuntime) -> bool:
    return runtime.trigger == Trigger.CONNECT or runtime.parent_id is None


def read_version(
    version_id: UUID | str,
    *,
    document_only: bool = False,
    check_id: str | None = None,
) -> ReadOutcome:
    """Read one version's agent in the sandbox and store what it found. A refusal
    or a channel change fails the version for good; anything the next attempt may
    outlive is raised for the caller to retry. With ``document_only`` the reading
    only stores the document of a version that has none, whatever its check says,
    and decides nothing about the version; it gives a connected agent its type unless
    a document of another type is stored for it or it has run calls. ``check_id`` names the
    check the reading is part of, the same on every attempt of it; the charge is
    keyed by it. A call without one is a check of its own, under a new id, so a
    reading is never charged by its version alone."""
    check_id = check_id or str(uuid4())
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.select_related(
            "agent_definition", "organization", "workspace"
        )
        .defer("credential_blob")
        .filter(agent_version__id=version_id)
        .first()
    )
    if runtime is None:
        return ReadOutcome("skipped", code="not_pending")
    if document_only:
        if _has_document(runtime.agent_version_id):
            return ReadOutcome("skipped", code="already_stored")
    elif runtime.preflight_status != Status.PENDING:
        return ReadOutcome("skipped", code="not_pending")
    definition = runtime.agent_definition
    try:
        require_harness_authoring(str(runtime.organization_id))
        job_document = reading_job_document(runtime.agent_definition, runtime)
    except HostedHarnessError as exc:
        return ReadOutcome("failed", code=exc.code, message=exc.message)
    source_archive, _commit = acquire_source_archive(
        runtime.organization_id,
        runtime.workspace_id,
        version_source(runtime),
        label=str(version_id),
    )
    subfolder = str((runtime.source or {}).get("subfolder") or "").strip()
    picked_entry = _picked_entry(runtime, job_document)
    if not document_only and runtime.source_kind in (
        SourceKind.GITHUB,
        SourceKind.ARCHIVE,
    ):
        gate = _safe_prebuild_gate(
            source_archive,
            subfolder=subfolder,
            entry=picked_entry or None,
            log_context=f"version:{version_id}",
        )
        if gate is not None:
            can_bypass_no_agent = (
                bool(picked_entry)
                or bool(gate.get("picked_entry_exists"))
                or _is_low_confidence_gate(gate)
            )
            inspected_block = (
                bool(gate.get("archive_inspected")) and gate.get("verdict") == "block"
            )
            bypassed_no_agent = (
                inspected_block
                and can_bypass_no_agent
                and _has_prebuild_block(gate, "no_agent")
            )
            block_code, first_block = (
                _effective_prebuild_block(gate, bypass_no_agent=bypassed_no_agent)
                if inspected_block
                else ("", {})
            )
            _save_runtime_prebuild_gate(
                runtime,
                gate,
                picked_entry=picked_entry,
                bypassed_no_agent=bypassed_no_agent,
            )
            if bypassed_no_agent:
                logger.info(
                    "agent_reading_prebuild_gate_bypassed_no_agent",
                    agent_version_id=str(version_id),
                    entry=picked_entry or None,
                    picked_entry_exists=gate.get("picked_entry_exists"),
                )
            if block_code:
                logger.info(
                    "agent_reading_prebuild_gate_skipped_sandbox",
                    agent_version_id=str(version_id),
                    prebuild_gate_skipped_sandbox=True,
                    block_code=block_code,
                    verdict="block",
                    estimated_compute_saved=gate.get("estimated_compute_saved"),
                    elapsed_ms=gate.get("elapsed_ms"),
                )
                effective_blocks = [
                    item
                    for item in (gate.get("blocks") or ())
                    if not (
                        bypassed_no_agent
                        and isinstance(item, Mapping)
                        and str(item.get("code") or "") == "no_agent"
                    )
                ]
                details: dict[str, Any] = {
                    "prebuild_gate_skipped_sandbox": True,
                    "estimated_compute_saved": gate.get("estimated_compute_saved"),
                    "blocks": effective_blocks,
                    "warnings": gate.get("warnings") or [],
                    "info_notes": gate.get("info_notes") or [],
                    "verdict": "block",
                }
                if first_block.get("fix_suggestion"):
                    details["fix_suggestion"] = str(first_block["fix_suggestion"])
                return ReadOutcome(
                    "failed",
                    code=block_code,
                    message=str(
                        first_block.get("message")
                        or "Source blocked by pre-build static check."
                    )[:2000],
                    retryable=False,
                    details=details,
                )
    if subfolder:
        source_archive = scope_archive_to_subfolder(source_archive, subfolder)
    labels = {
        "futureagi.agent_version": str(version_id),
        "futureagi.reading": "agent",
    }

    diagnostics = _runtime_diagnostics_recorder(runtime)

    def _collect_with_diagnostics(run: SandboxRun):
        diagnostics.ensure_final(run)
        return _collected(run)

    failure, agent, contract, spend = run_reading(
        source_archive,
        job_document,
        args=READ_ARGS,
        labels=labels,
        collect=_collect_with_diagnostics,
        on_progress=diagnostics.on_progress,
        organization_id=runtime.organization_id,
    )
    _bill(runtime, job_document["run_id"], spend, check_id=check_id)
    if failure is not None:
        return ReadOutcome(
            "failed",
            code=str(failure["code"]),
            message=str(failure["message"])[:2000],
            retryable=bool(failure["retryable"]),
            spend=spend,
            details=dict(failure.get("details") or {}),
        )
    return _store_reading(
        runtime, definition, agent, contract, spend, document_only=document_only
    )


def _secret_variants(secrets: Iterable[str]) -> list[str]:
    """Expand raw secrets into raw, base64, URL-encoded, hex, and JSON-escaped variants."""
    variants: set[str] = set()
    for secret in secrets:
        if not isinstance(secret, str) or len(secret) < 6:
            continue
        raw_bytes = secret.encode("utf-8")
        std_b64 = base64.b64encode(raw_bytes).decode("ascii")
        url_b64 = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
        hex_lower = raw_bytes.hex()
        json_escaped = json.dumps(secret)[1:-1]
        json_ascii = json.dumps(secret, ensure_ascii=True)[1:-1]
        json_double = json.dumps(json_escaped)[1:-1]
        candidates = (
            secret,
            std_b64,
            std_b64.rstrip("="),
            url_b64,
            url_b64.rstrip("="),
            quote(secret, safe=""),
            quote_plus(secret),
            hex_lower,
            hex_lower.upper(),
            json_escaped,
            json_ascii,
            json_double,
        )
        for candidate in candidates:
            if len(candidate) >= 6:
                variants.add(candidate)
    # Longest first so encoded/escaped forms match cleanly before shorter substrings.
    return sorted(variants, key=len, reverse=True)


def _scrub_with_variants(value: Any, variants: list[str]) -> Any:
    if isinstance(value, str):
        scrubbed = value
        for token in variants:
            if token in scrubbed:
                scrubbed = scrubbed.replace(token, "[REDACTED]")
        return scrubbed
    if isinstance(value, list):
        return [_scrub_with_variants(item, variants) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_with_variants(item, variants) for item in value)
    if isinstance(value, dict):
        return {
            (
                _scrub_with_variants(k, variants) if isinstance(k, str) else k
            ): _scrub_with_variants(v, variants)
            for k, v in value.items()
        }
    return value


def _scrub_reading_value(value: Any, secrets: Iterable[str]) -> Any:
    """Recursively redact raw and encoded sandbox/platform secrets from keys and values."""
    variants = _secret_variants(secrets)
    if not variants:
        return value
    return _scrub_with_variants(value, variants)


def _process_reading_secrets() -> tuple[str, ...]:
    vals: list[str] = []
    for env_key in (
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_API_KEY",
        "ALK_CLAUDE_GATEWAY_API_KEY",
    ):
        v = str(os.environ.get(env_key) or "").strip()
        if v and v not in vals:
            vals.append(v)
    return tuple(vals)


def _all_reading_secrets(run: SandboxRun) -> tuple[str, ...]:
    vals = list(run.secret_values or ())
    for v in _process_reading_secrets():
        if v not in vals:
            vals.append(v)
    return tuple(vals)


def _collected(
    run: SandboxRun,
) -> tuple[dict | None, dict | None, dict | None, dict | None]:
    secrets = _all_reading_secrets(run)
    try:
        reading = collect_reading(run.sandbox)
    except ReadingResultInvalid as error:
        failure = _crashed(run) if run.exit_code else _invalid(error)
        return _scrub_reading_value(failure, secrets), None, None, _spend(run.sandbox)
    if reading.failure is not None:
        return (
            _scrub_reading_value(reading.failure, secrets),
            None,
            None,
            _spend(run.sandbox),
        )
    if run.exit_code:
        return (
            _scrub_reading_value(_crashed(run), secrets),
            None,
            None,
            _spend(run.sandbox),
        )
    return (
        None,
        _scrub_reading_value(reading.agent, secrets),
        _scrub_reading_value(reading.contract, secrets),
        _spend(run.sandbox),
    )


def hosted_reading_agent(
    runtime: HarnessAgentVersionRuntime, agent: dict[str, Any]
) -> dict[str, Any]:
    agent = runtime_connection(runtime, agent, hosted=True)
    if runtime.source_kind != SourceKind.PROVIDER or agent.get("connector") in (
        "phone",
        "livekit",
    ):
        return agent
    config = dict(agent.get("config") or {})
    source = runtime.source or {}
    connector = str(agent.get("connector") or "")
    if connector in ("", "auto"):
        connector = str(source.get("provider") or runtime.source_kind)
    key = "assistant_id" if connector == "vapi" else "agent_id"
    config[key] = str(
        config.get(key)
        or config.get("assistant_id")
        or source.get("assistant_id")
        or ""
    )
    return {
        **agent,
        "connector": connector,
        "mode": agent.get("mode") or "connect_only",
        "config": config,
    }


def _pinned_profile(runtime: HarnessAgentVersionRuntime) -> bytes | None:
    from simulate.services.configured_agent import (
        CONFIGURED_KINDS,
        ensure_configured_document,
    )
    from simulate.services.provider_profile import (
        PLATFORM_SDK_VERSION,
        profile_bytes_for_version,
        profile_document,
        profile_for_version,
    )

    version = runtime.agent_version
    if runtime.source_kind in CONFIGURED_KINDS:
        ensure_configured_document(version.id)
        return None
    if not _has_document(version.id):
        profile = profile_for_version(version, raise_unreadable=True)
        if profile is None:
            return None
        try:
            store_agent(
                agent_version_id=version.id,
                agent=profile_document(
                    str(profile.get("provider") or ""),
                    str(profile.get("source_target_id") or ""),
                    profile,
                    modality=str(profile.get("modality") or "voice"),
                ),
                sdk_version=PLATFORM_SDK_VERSION,
                origin=AgentVersionSetup.Origin.READING,
            )
        except AgentStoreError as exc:
            logger.warning(
                "provider_profile_not_pinned",
                agent_version_id=str(version.id),
                code=exc.code,
            )
    return profile_bytes_for_version(version)


def _of_environment(environment_id: UUID | str, version_id: UUID | str) -> bool:
    from simulate.services.harness_versioning.read import version_in_scope

    job = (
        HostedHarnessJob.no_workspace_objects.filter(id=environment_id)
        .only("organization", "workspace")
        .first()
    )
    return job is not None and version_in_scope(job, version_id)


def read_version_contract(
    version_id: UUID | str,
    *,
    check_id: str | None = None,
    environment_id: UUID | str | None = None,
    still_wanted: Callable[[], bool] | None = None,
) -> ReadOutcome:
    """Read a version's agent into its stored contract. With ``environment_id``, only
    a version of that environment's organization and workspace is read; with
    ``still_wanted``, the reading stops once that answers False."""
    from simulate.services.agent_contracts import (
        has_reading_record,
        read_contract,
        version_contract_key,
    )

    if environment_id is not None and not _of_environment(environment_id, version_id):
        return ReadOutcome("skipped", code="not_found")
    check_id = check_id or str(uuid4())
    stored_key = version_contract_key(UUID(str(version_id)))
    if stored_key and has_reading_record(read_contract(stored_key)):
        return ReadOutcome("skipped", code="already_stored")
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.select_related(
            "agent_definition", "agent_version", "organization", "workspace"
        )
        .defer("credential_blob")
        .filter(agent_version__id=version_id)
        .first()
    )
    if runtime is None:
        return ReadOutcome("skipped", code="not_found")
    try:
        require_harness_authoring(str(runtime.organization_id))
        job_document = reading_job_document(runtime.agent_definition, runtime)
    except HostedHarnessError as exc:
        return ReadOutcome("failed", code=exc.code, message=exc.message)
    hosted = runtime.source_kind in PROFILE_KINDS
    files: dict[str, bytes] = {}
    args = READ_ARGS
    if hosted:
        try:
            profile = _pinned_profile(runtime)
        except HostedHarnessError as exc:
            return ReadOutcome(
                "failed",
                code=exc.code,
                message=exc.message,
                retryable=exc.retryable,
            )
        if runtime.source_kind == SourceKind.PROVIDER:
            if profile is None:
                return ReadOutcome(
                    "failed",
                    code="provider_profile_unavailable",
                    message="The provider's definition of this agent couldn't be read. Try again.",
                    retryable=True,
                )
            files[PROFILE_PATH] = profile
            args = f"{READ_ARGS} {PROFILE_ARGS}"
    source_archive, commit_sha = acquire_source_archive(
        runtime.organization_id,
        runtime.workspace_id,
        {"kind": "provider"} if hosted else version_source(runtime),
        label=str(version_id),
    )
    source = job_document["source"]
    if not hosted and source.get("subfolder"):
        source_archive = scope_archive_to_subfolder(
            source_archive, str(source["subfolder"])
        )
    if commit_sha and source["kind"] == "github" and not source.get("commit_sha"):
        job_document["source"] = {**source, "commit_sha": commit_sha}

    diagnostics = _runtime_diagnostics_recorder(runtime)

    def _collect_contract_with_diagnostics(run: SandboxRun):
        diagnostics.ensure_final(run)
        return _collected(run)

    failure, agent, contract, spend = run_reading(
        source_archive,
        job_document,
        args=args,
        labels={
            "futureagi.agent_version": str(version_id),
            "futureagi.reading": "design",
        },
        collect=_collect_contract_with_diagnostics,
        files=files,
        still_wanted=still_wanted,
        on_progress=diagnostics.on_progress,
        organization_id=runtime.organization_id,
    )
    _bill(runtime, job_document["run_id"], spend, check_id=check_id)
    if failure is not None:
        return ReadOutcome(
            "failed",
            code=str(failure["code"]),
            message=str(failure["message"])[:2000],
            retryable=bool(failure["retryable"]),
            spend=spend,
            details=dict(failure.get("details") or {}),
        )
    outcome = _store_contract_reading(
        runtime, runtime.agent_definition, agent, contract, spend
    )
    return replace(outcome, commit_sha=commit_sha or "")


def _store_contract_reading(
    runtime: HarnessAgentVersionRuntime,
    definition: AgentDefinition,
    agent: dict[str, Any],
    contract: dict[str, Any],
    spend: dict[str, Any] | None,
) -> ReadOutcome:
    if runtime.source_kind not in PROFILE_KINDS and not _has_document(
        runtime.agent_version_id
    ):
        return _store_reading(
            runtime, definition, agent, contract, spend, document_only=True
        )
    from simulate.services.agent_contracts import stored_read_contract

    with transaction.atomic():
        list(
            HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
            .filter(id=runtime.id)
            .values_list("id", flat=True)
        )
        if stored_read_contract(runtime.agent_version_id) is not None:
            logger.info(
                "agent_contract_kept",
                agent_version_id=str(runtime.agent_version_id),
                source_kind=str(runtime.source_kind),
            )
            return ReadOutcome("stored", spend=spend)
        if not store_version_contract(
            organization_id=runtime.organization_id,
            agent_version_id=runtime.agent_version_id,
            contract=contract,
            replace=True,
        ):
            return _contract_not_stored(spend)
    logger.info(
        "agent_contract_read",
        agent_version_id=str(runtime.agent_version_id),
        source_kind=str(runtime.source_kind),
    )
    return ReadOutcome("stored", spend=spend)


def _contract_not_stored(spend: dict[str, Any] | None) -> ReadOutcome:
    return ReadOutcome(
        "failed",
        code="agent_contract_not_stored",
        message="The agent's design couldn't be kept. Try again.",
        retryable=True,
        spend=spend,
    )


def _bill(
    runtime: HarnessAgentVersionRuntime,
    run_id: str,
    spend: dict[str, Any] | None,
    *,
    check_id: str | None = None,
) -> None:
    if not spend:
        return
    try:
        record_agent_reading_usage(
            organization_id=runtime.organization_id,
            workspace_id=runtime.workspace_id,
            subject_id=runtime.agent_version_id,
            run_id=run_id,
            purpose="agent",
            spend=spend,
            check_id=check_id,
        )
    except Exception:  # noqa: BLE001 - a pricing gap never loses the reading
        logger.exception(
            "agent_reading_not_billed", agent_version_id=str(runtime.agent_version_id)
        )


def _unwrap(agent: Mapping[str, Any]) -> tuple[dict[str, Any], str] | None:
    """The document and SDK version from ``agent.json``, in the callback's shape."""
    document, sdk_version = agent.get("agent"), agent.get("sdk_version")
    if isinstance(document, dict) and isinstance(sdk_version, str) and sdk_version:
        return document, sdk_version
    return None


def _store_reading(
    runtime: HarnessAgentVersionRuntime,
    definition: AgentDefinition,
    agent: dict[str, Any],
    contract: dict[str, Any],
    spend: dict[str, Any] | None,
    *,
    document_only: bool = False,
) -> ReadOutcome:
    from simulate.services.harness_agent_versions import (
        agent_type_fixed,
        set_agent_type,
    )

    unwrapped = _unwrap(agent)
    if unwrapped is None:
        return ReadOutcome(
            "failed",
            code=INVALID,
            message="agent.json is not {sdk_version, agent}",
            retryable=True,
            spend=spend,
        )
    document, sdk_version = unwrapped
    expected = str((runtime.source or {}).get("subfolder") or "")
    echoed = ((document.get("extension") or {}).get("source") or {}).get(
        "subfolder"
    ) or ""
    if echoed != expected:
        return ReadOutcome(
            "failed",
            code="subfolder_ignored",
            message=(
                f"the reading was asked for folder {expected!r} but read "
                + (repr(echoed) if echoed else "the repository root")
            ),
            spend=spend,
        )
    channel = _channel(document)
    with transaction.atomic():
        # The agent before its version's row, the order a bind takes them in:
        # the reading may write the agent's type below.
        list(
            AgentDefinition._base_manager.select_for_update()
            .filter(id=definition.id)
            .values_list("id", flat=True)
        )
        locked = (
            HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
            .defer("credential_blob")
            .get(id=runtime.id)
        )
        if not document_only and locked.preflight_status != Status.PENDING:
            return ReadOutcome("skipped", code="not_pending", spend=spend)
        current = AgentDefinition.no_workspace_objects.get(id=definition.id)
        if document_only:
            if _connected(locked) and not agent_type_fixed(definition.id, channel):
                set_agent_type(definition.id, channel, [locked.agent_version_id])
        elif _first_reading(locked) or not _agent_read_before(definition.id):
            set_agent_type(definition.id, channel, [locked.agent_version_id])
        elif current.agent_type != channel:
            message = (
                "This version is a "
                f"{'voice' if channel == AgentDefinition.AgentTypeChoices.VOICE else 'chat'}"
                " agent; the agent was connected as "
                f"{'voice' if current.agent_type == AgentDefinition.AgentTypeChoices.VOICE else 'chat'}"
            )
            store_setup_failure(
                agent_version_id=locked.agent_version_id,
                code="channel_changed",
                message=message,
            )
            return ReadOutcome(
                "failed", code="channel_changed", message=message, spend=spend
            )
        try:
            store_agent(
                agent_version_id=locked.agent_version_id,
                agent=document,
                sdk_version=sdk_version,
                origin=AgentVersionSetup.Origin.READING,
            )
        except AgentStoreError as exc:
            return ReadOutcome(
                "failed",
                code=exc.code,
                message="the reading's document could not be stored",
                retryable=exc.code not in ("agent_invalid", "agent_too_large"),
                spend=spend,
            )
        _store_required_names(locked, contract)
    if not _keep_contract(runtime, contract) and document_only:
        return _contract_not_stored(spend)
    logger.info(
        "agent_reading_stored",
        agent_version_id=str(runtime.agent_version_id),
        agent_definition_id=str(definition.id),
        channel=channel,
        tools=len(document.get("tools") or []),
    )
    return ReadOutcome("stored", spend=spend)


def _keep_contract(
    runtime: HarnessAgentVersionRuntime, contract: dict[str, Any]
) -> bool:
    from simulate.services.agent_contracts import version_contract_key

    if store_version_contract(
        organization_id=runtime.organization_id,
        agent_version_id=runtime.agent_version_id,
        contract=contract,
    ) or version_contract_key(runtime.agent_version_id):
        return True
    logger.warning(
        "agent_reading_contract_not_stored",
        agent_version_id=str(runtime.agent_version_id),
    )
    return False


def _store_required_names(
    locked: HarnessAgentVersionRuntime, contract: dict[str, Any]
) -> None:
    """Write the names the reading says the agent needs onto its version, on the row the
    store step holds locked, so a run warns of each one that has no value."""
    from simulate.services.harness_agent_versions import (
        NoAnswer,
        merge_required_names,
        reading_required_names,
        replacing_parent_choices,
    )

    # Storing the document may have saved the payload (the prompt's own mark comes off),
    # so it is read again under the lock already held.
    locked.refresh_from_db(
        fields=[
            "agent_payload",
            "parent_id",
            "required_variable_names",
            "required_variable_choices",
            "preflight_status",
        ]
    )
    names = reading_required_names(contract, locked.agent_payload or {})
    if isinstance(names, NoAnswer):
        # No answer writes nothing: null stays null, a parent's copy stays marked as one.
        log = logger.warning if names is NoAnswer.UNREADABLE else logger.info
        log(
            f"required_names_{names.value}",
            agent_version_id=str(locked.agent_version_id),
        )
        return
    pending = locked.preflight_status == Status.PENDING
    replacing_parent = replacing_parent_choices(
        locked,
        locked.agent_payload,
        pending=pending,
    )
    required, own_payload = merge_required_names(
        locked.required_variable_names,
        locked.agent_payload,
        names,
        pending=pending,
    )
    changes: dict[str, Any] = {
        "required_variable_names": required,
        "updated_at": timezone.now(),
    }
    if replacing_parent:
        changes["required_variable_choices"] = []
    if own_payload is not None:
        changes["agent_payload"] = own_payload
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=locked.id).update(
        **changes
    )


def _has_document(agent_version_id: UUID) -> bool:
    return AgentVersionSetup.no_workspace_objects.filter(
        agent_version_id=agent_version_id,
        status=AgentVersionSetup.Status.STORED,
    ).exists()


def _connected(runtime: HarnessAgentVersionRuntime) -> bool:
    from simulate.services.harness_agent_versions import CONNECTED_OWNER

    return (runtime.agent_payload or {}).get("definition_owner") == CONNECTED_OWNER


def _agent_read_before(definition_id: UUID) -> bool:
    return AgentVersionSetup.no_workspace_objects.filter(
        agent_version__agent_definition_id=definition_id,
        status=AgentVersionSetup.Status.STORED,
    ).exists()


def scan_source(scan_id: UUID | str) -> None:
    """Find the agents in a scan's source and keep the list on the scan. Anything the
    next attempt may outlive is raised for the caller to retry."""
    scan = AgentScan.no_workspace_objects.select_related("organization").get(id=scan_id)
    if scan.status not in (AgentScan.Status.PENDING, AgentScan.Status.RUNNING):
        return
    if not AgentScan.no_workspace_objects.filter(
        id=scan.id,
        status__in=(AgentScan.Status.PENDING, AgentScan.Status.RUNNING),
    ).update(status=AgentScan.Status.RUNNING, started_at=timezone.now()):
        return
    try:
        require_harness_authoring(str(scan.organization_id))
        source = dict(scan.source or {})
        if source.get("kind") == "github" and not source.get("commit_sha"):
            from simulate.services.agent_versions import branch_head_of

            source["commit_sha"] = branch_head_of(
                scan.organization_id, scan.workspace_id, source
            )
        source_archive, commit = acquire_source_archive(
            scan.organization_id, scan.workspace_id, source, label=f"scan-{scan.id}"
        )
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        _finish_scan(scan, AgentScan.Status.FAILED, failure=_platform_failure(exc))
        return
    if commit:
        source["commit_sha"] = commit
        AgentScan.no_workspace_objects.filter(id=scan.id).update(source=source)
    scan.source = source

    if getattr(settings, "HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED", False):
        from simulate.services.harness_source_inspection import (
            blocker_error,
            inspect_source,
        )

        inspection = inspect_source(source_archive, subfolder=source.get("subfolder"))
        blocker = inspection.first_blocker
        if blocker is not None:
            _finish_scan(
                scan,
                AgentScan.Status.FAILED,
                failure=_platform_failure(blocker_error(blocker)),
            )
            return

    scan_entry = source_entry(source.get("entry"))
    gate = _safe_prebuild_gate(
        source_archive,
        subfolder=str(source.get("subfolder") or ""),
        entry=scan_entry or None,
        log_context=f"scan:{scan.id}",
    )
    if (
        gate is not None
        and gate.get("archive_inspected")
        and gate.get("verdict") == "block"
    ):
        bypass_scan_no_agent = (
            bool(scan_entry)
            or bool(gate.get("picked_entry_exists"))
            or _is_low_confidence_gate(gate)
        )
        block_code, first_block = _effective_prebuild_block(
            gate, bypass_no_agent=bypass_scan_no_agent
        )
        if block_code:
            from simulate.serializers.agent_reading import AgentScanSerializer
            from simulate.services.harness_agent_versions import summarize_prebuild_gate

            logger.info(
                "agent_scan_prebuild_gate_skipped_sandbox",
                scan_id=str(scan.id),
                prebuild_gate_skipped_sandbox=True,
                block_code=block_code,
                verdict="block",
                estimated_compute_saved=gate.get("estimated_compute_saved"),
                elapsed_ms=gate.get("elapsed_ms"),
            )
            is_error = block_code in _PREBUILD_ERROR_CODES
            scan_status = AgentScan.Status.ERROR if is_error else AgentScan.Status.NONE
            gate_summary = summarize_prebuild_gate(
                gate,
                picked_entry=scan_entry,
                bypassed_no_agent=(
                    bypass_scan_no_agent and _has_prebuild_block(gate, "no_agent")
                ),
                secret_values=_process_reading_secrets(),
            )
            report_error = (
                {
                    "code": block_code,
                    "message": str(
                        first_block.get("message")
                        or "Source exceeded pre-build limits or could not be scanned."
                    )[:2000],
                }
                if is_error
                else None
            )
            raw_commit = str(commit or source.get("commit_sha") or "").strip().lower()
            valid_commit = (
                raw_commit
                if len(raw_commit) == 40
                and all(ch in "0123456789abcdef" for ch in raw_commit)
                else None
            )
            short_report: dict[str, Any] = {
                "schema_version": AGENT_SCAN_SCHEMA,
                "status": "error" if is_error else "none",
                "commit_sha": valid_commit,
                "agents": [],
                "truncated": bool(gate.get("truncated")),
                "error": report_error,
                "verdict": "block",
                "blocks": (
                    list(gate_summary["blocks"])[:20]
                    if gate_summary is not None
                    else []
                ),
                "warnings": (
                    list(gate_summary["warnings"])[:50]
                    if gate_summary is not None
                    else []
                ),
                "confidence": gate.get("confidence") or {},
                "evidence": gate.get("evidence") or [],
                "prebuild_gate": gate_summary,
                "prebuild_gate_skipped_sandbox": True,
                "estimated_compute_saved": (
                    gate_summary.get("estimated_compute_saved")
                    if gate_summary is not None
                    else None
                ),
            }
            serializer = AgentScanSerializer(data=short_report)
            if serializer.is_valid():
                _finish_scan(scan, scan_status, report=dict(serializer.validated_data))
                return
            logger.warning(
                "agent_scan_prebuild_short_report_invalid",
                scan_id=str(scan.id),
                block_code=block_code,
                errors=str(serializer.errors)[:2000],
            )

    diagnostics = _DiagnosticsRecorder(
        scope="scan",
        organization_id=scan.organization_id,
        resource_id=scan.id,
        save_meta=lambda meta: _save_scan_diagnostics(scan.id, meta),
    )

    def collect(run: SandboxRun):
        secrets = _all_reading_secrets(run)
        diagnostics.ensure_final(run)
        try:
            found = collect_scan(run.sandbox)
        except ReadingResultInvalid as error:
            failure = _crashed(run) if run.exit_code else _invalid(error)
            return (
                _scrub_reading_value(failure, secrets),
                None,
                _spend(run.sandbox),
            )
        if found.failure is not None:
            return (
                _scrub_reading_value(found.failure, secrets),
                None,
                _spend(run.sandbox),
            )
        if run.exit_code:
            return (
                _scrub_reading_value(_crashed(run), secrets),
                None,
                _spend(run.sandbox),
            )
        return None, _scrub_reading_value(found.scan, secrets), _spend(run.sandbox)

    def keep_sandbox_id(sandbox) -> None:
        kept = AgentScan.no_workspace_objects.filter(
            id=scan.id, status=AgentScan.Status.RUNNING
        ).update(source={**source, SCAN_SANDBOX_KEY: str(sandbox.id)})
        if not kept:
            raise ScanStopped(str(scan.id))

    job_document = scan_job_document(scan)
    try:
        failure, report, spend = run_reading(
            source_archive,
            job_document,
            args=SCAN_ARGS,
            labels={"futureagi.agent_scan": str(scan.id), "futureagi.reading": "scan"},
            collect=collect,
            on_created=keep_sandbox_id,
            on_progress=diagnostics.on_progress,
            organization_id=scan.organization_id,
        )
    except Exception:
        if _scan_stopped(scan.id):
            logger.info("agent_scan_stopped_while_reading", scan_id=str(scan.id))
            return
        raise
    diagnostics_meta = diagnostics.meta
    if spend:
        try:
            record_agent_reading_usage(
                organization_id=scan.organization_id,
                workspace_id=scan.workspace_id,
                subject_id=scan.id,
                run_id=job_document["run_id"],
                purpose="scan",
                spend=spend,
            )
        except Exception:  # noqa: BLE001 - a pricing gap never loses the scan
            logger.exception("agent_scan_not_billed", scan_id=str(scan.id))
    if failure is not None:
        failed_report = (
            {"_diagnostics": diagnostics_meta} if diagnostics_meta is not None else None
        )
        _finish_scan(
            scan, AgentScan.Status.FAILED, report=failed_report, failure=failure
        )
        return
    status = {
        "found": AgentScan.Status.FOUND,
        "none": AgentScan.Status.NONE,
        "error": AgentScan.Status.ERROR,
    }[str(report["status"])]
    stored_report = (
        {**report, "_diagnostics": diagnostics_meta}
        if diagnostics_meta is not None
        else report
    )
    _finish_scan(scan, status, report=stored_report)


SCAN_UNAVAILABLE = "scan_unavailable"
SCAN_TIMED_OUT = "scan_timed_out"
SCAN_STOPPED = "scan_stopped"
SCAN_SANDBOX_KEY = "sandbox_id"


class ScanStopped(Exception):
    """The scan was stopped while its sandbox was starting."""


def _scan_stopped(scan_id: UUID | str) -> bool:
    return not AgentScan.no_workspace_objects.filter(
        id=scan_id, status=AgentScan.Status.RUNNING
    ).exists()


def stop_scan(scan: AgentScan) -> bool:
    """Stop a scan still looking, and delete its sandbox if one is up. A finished
    scan is left alone. Returns whether this call stopped it."""
    now = timezone.now()
    stopped = AgentScan.no_workspace_objects.filter(
        id=scan.id,
        status__in=(AgentScan.Status.PENDING, AgentScan.Status.RUNNING),
    ).update(
        status=AgentScan.Status.FAILED,
        failure={
            "domain": "environment",
            "stage": "reading",
            "code": SCAN_STOPPED,
            "message": "This scan was stopped.",
            "retryable": True,
            "details": {},
        },
        finished_at=now,
        updated_at=now,
    )
    if not stopped:
        return False
    source = (
        AgentScan.no_workspace_objects.filter(id=scan.id)
        .values_list("source", flat=True)
        .first()
        or {}
    )
    sandbox_id = str(source.get(SCAN_SANDBOX_KEY) or "")
    logger.info("agent_scan_stopped", scan_id=str(scan.id), sandbox=sandbox_id or None)
    if sandbox_id:
        try:
            provider = _provider()
            provider.delete(
                provider.get(sandbox_id, request_timeout=30), timeout=30, wait=False
            )
        except Exception:  # noqa: BLE001 - the lease deletes a sandbox left behind
            logger.warning(
                "agent_scan_sandbox_not_deleted",
                scan_id=str(scan.id),
                sandbox=sandbox_id,
                exc_info=True,
            )
    return True


def fail_scan(
    scan_id: UUID | str,
    *,
    code: str = SCAN_UNAVAILABLE,
    error: HostedHarnessError | None = None,
) -> bool:
    """Mark a scan that can no longer finish as failed, saying why when the last
    attempt's ``error`` does. A finished scan is left alone. Returns whether this
    call failed it."""
    now = timezone.now()
    failure = (
        _platform_failure(error)
        if error is not None
        else {
            "domain": "environment",
            "stage": "acquiring_source",
            "code": code,
            "message": "We couldn't read this source. Try again.",
            "retryable": True,
            "details": {},
        }
    )
    failed = AgentScan.no_workspace_objects.filter(
        id=scan_id,
        status__in=(AgentScan.Status.PENDING, AgentScan.Status.RUNNING),
    ).update(
        status=AgentScan.Status.FAILED,
        failure=failure,
        finished_at=now,
        updated_at=now,
    )
    if failed:
        logger.warning(
            "agent_scan_abandoned", scan_id=str(scan_id), code=failure["code"]
        )
    return bool(failed)


def expire_stale_scan(scan: AgentScan) -> AgentScan:
    """The scan as it stands, failed when it has run past every attempt it has, as
    a worker that died never finishes it."""
    from simulate.tasks.agent_scans import SCAN_DEADLINE_SECONDS

    if scan.status not in (
        AgentScan.Status.PENDING,
        AgentScan.Status.RUNNING,
    ) or scan.created_at > timezone.now() - timedelta(seconds=SCAN_DEADLINE_SECONDS):
        return scan
    if fail_scan(scan.id, code=SCAN_TIMED_OUT):
        scan.refresh_from_db()
    return scan


def _platform_failure(exc: HostedHarnessError) -> dict[str, Any]:
    return {
        "domain": "environment",
        "stage": "acquiring_source",
        "code": exc.code,
        "message": exc.message,
        "retryable": exc.retryable,
        "details": dict(exc.details or {}),
    }


def _finish_scan(scan: AgentScan, status: str, *, report=None, failure=None) -> None:
    process_secrets = _process_reading_secrets()
    if process_secrets:
        if report is not None:
            report = _scrub_reading_value(report, process_secrets)
        if failure is not None:
            failure = _scrub_reading_value(failure, process_secrets)
    finished = AgentScan.no_workspace_objects.filter(
        id=scan.id,
        status__in=(AgentScan.Status.PENDING, AgentScan.Status.RUNNING),
    ).update(
        status=status,
        report=report,
        failure=failure,
        finished_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if not finished:
        return
    logger.info(
        "agent_scan_finished",
        scan_id=str(scan.id),
        status=status,
        agents=len((report or {}).get("agents") or []),
        code=(failure or {}).get("code"),
    )
