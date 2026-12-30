from __future__ import annotations

import ast
import base64
import bisect
import copy
import dataclasses
import gzip
import hashlib
import inspect
import io
import ipaddress
import itertools
import json
import logging
import math
import os
import posixpath
import queue
import random
import re
import secrets
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import tokenize
import uuid
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import IO, Any, NamedTuple, NoReturn, cast
from urllib.parse import quote, unquote, urlparse
from xml.etree.ElementTree import ParseError

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, InterfaceError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from httpx import TransportError
from minio.error import MinioException, S3Error
from urllib3.exceptions import HTTPError

from agentcc.services.url_safety import ensure_public_http_url
from integrations.services.github_app import (
    GitHubAppError,
    installation_credential,
)
from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    blocked_hosts_from,
    protected_evidence_bytes,
)
from simulate.constants.remote_browser import remote_browser_egress_domains
from simulate.credential_validation import is_sensitive_environment_name
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessSecret,
    SandboxSlot,
    TestExecution,
)
from simulate.models.hosted_harness import MAX_SCENARIOS_PER_JOB
from simulate.services import harness_capacity, url_gym
from simulate.services import harness_reviewed_builds as reviewed_builds
from simulate.services.agent_contracts import (
    CONTRACT_MAX_BYTES,
    approved_design_ignored,
    store_build_contract,
)
from simulate.services.agent_fix_tree_counts import (
    TreeSize,
    checkout_size_key,
    keep_size,
)
from simulate.services.browser_sites import browser_sites_at_pin
from simulate.services.chat_sandbox_cleanup import stop_detached_sandbox
from simulate.services.code_archives import (
    store_commit_archive,
    stored_commit_archive,
)
from simulate.services.harness_alk_features import alk_features
from simulate.services.harness_build_overrides import NATIVE_PYTHONS
from simulate.services.harness_credential_probes import (
    AGENTCC_BASE_ALIASES,
    AGENTCC_DEFAULT_HOST,
    ANTHROPIC_BASE_ALIASES,
    GEMINI_BASE_ALIASES,
    GOOGLE_GENERATIVE_AI_BASE_ALIASES,
    MODEL_PROVIDER_API_KEYS,
    OPENAI_BASE_ALIASES,
    configured_base,
    number_spelled_host,
)
from simulate.services.harness_credentials import (
    ANY_WORKSPACE,
    staged_file_in_workspace,
)
from simulate.services.harness_environment_evidence import (
    INTERNAL_TABLES,
    _secret_safe,
    has_verified_system_prompt,
)
from simulate.services.harness_versioning.hashing import INDEX_ONLY_FIELDS
from simulate.services.hosted_harness import (
    APPROVED_DESIGN_NOT_USED,
    APPROVED_DESIGN_NOT_USED_MESSAGE,
    DISPATCH_FOLLOW_UP,
    LAUNCH_GENERATION,
    AlreadyLaunched,
    HostedHarnessError,
    LaunchStopped,
    NothingToLaunch,
    activate_attempt_capability,
    authored_contract_data,
    build_lost,
    claim_dispatch,
    current_run_receipts,
    design_ignored,
    execution_manifest_for_job,
    executions_without_result,
    fail_build_request_not_sent,
    fail_ignored_design,
    fail_lost_attempt,
    fail_seed_not_accepted,
    finish_deferred_delete,
    follow_up_delivered,
    hash_secret,
    keep_delivered_attempt,
    launch_cycle,
    launched_attempt,
    pending_follow_up,
    platform_set_failure,
    prepare_launch_before_sandbox,
    record_cleanup,
    register_attempt,
    request_cancellation,
    scope_dispatch_to_registered,
    scope_dispatch_to_rerun,
    stage_output_data,
)
from simulate.services.hosted_harness_conversation import (
    _unacked_commands,
    ensure_conversation,
    issue_conversation_capability,
    load_workspace_archive,
    record_runtime_started,
    retire_without_saved_workspace,
    runtime_is_live,
    runtime_start_pending,
    settle_interrupted_turn,
)
from simulate.services.hosted_harness_diagnostics import (
    _ENTRYPOINT_COMMAND_ID_FILE,
    SandboxDiagnostics,
    cache_attempt_redaction_values,
    cached_attempt_redaction_values,
    entrypoint_command_id,
    forget_attempt_redaction_values,
    poll_sandbox_diagnostics,
    redaction_values,
)
from simulate.services.hosted_sandbox import (
    SANDBOX_ISOLATION_UNAVAILABLE,
    SandboxCapacityError,
    SandboxCommandNotSentError,
    SandboxCommandRequest,
    SandboxCommandStep,
    SandboxConflictError,
    SandboxFileNotFoundError,
    SandboxFileTooLargeError,
    SandboxIsolationUnavailable,
    SandboxLaunchSpec,
    SandboxNotFoundError,
    SandboxProviderConfigurationError,
    SandboxProviderError,
    SandboxProviderUnavailableError,
    SandboxUnsafePathError,
    effective_e2b_lease_ttl,
    get_sandbox_provider,
    read_confined_file_head,
    read_event_window,
    read_file_head,
    renew_active_sandbox_lease,
)
from simulate.services.hosted_sandbox.base import SandboxProviderRetryableError
from simulate.services.hosted_sandbox.e2b import (
    configured_e2b_lease_ttl,
    get_sandbox_lease_expiry,
    import_oci_image_template,
)
from simulate.services.hosted_sandbox.guest_files import (
    AUTHORING_ARCHIVE_MAX_BYTES,
    capped_file_head,
    file_probe,
    probe_reports_absence,
    read_archive_bytes,
)
from simulate.services.prebuild_gate import (
    _ANALYZER_FAULT_ERRORS,
    PREBUILD_MAX_FILE_BYTES,
    PREBUILD_MAX_FILES,
    evaluate_prebuild_gate,
)
from simulate.services.sandbox_admission import (
    ACQUIRING_LEASE_SECONDS,
    SandboxCapacityDeferred,
    acquire_platform_slot,
    activate_slot,
    defer_slot_for_rate_limit,
    delete_provider_sandbox_confirm_gone,
    get_slot_wait_metadata,
    get_waiting_slot_enqueued_at,
    is_slot_superseded,
    refresh_acquiring_lease,
    release_slot,
    release_slot_by_provider_ref,
    renew_slot_lease,
    set_provider_cooldown,
    slot_lease_heartbeat,
    touch_active_slot_heartbeat_by_provider_ref,
    try_acquire_hosted_job_slot,
    upsert_waiting_slot,
)
from simulate.services.source_fingerprint import SourceFingerprint, path_order
from tfc.utils.private_storage import (
    get_private_object,
    put_private_object,
    stat_private_object,
)
from tfc.utils.storage_client import get_storage_client

logger = logging.getLogger("simulate.hosted_harness_gateway")


def _postgres_json_safe(value: Any) -> Any:
    """Remove NUL bytes PostgreSQL cannot store in JSON text values."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_postgres_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_postgres_json_safe(item) for item in value)
    if isinstance(value, dict):
        return {
            (key.replace("\x00", "") if isinstance(key, str) else key): (
                _postgres_json_safe(item)
            )
            for key, item in value.items()
        }
    return value


structlog_logger = structlog.get_logger(__name__)

HOSTED_ENGINE_CATALOG = {
    "postgres": {
        "version": "16",
        "role": "harness",
        "database": "w<N>",
        "strategies": ["template_database", "datadir_copy"],
    },
    "redis": {
        "version": "7",
        "role": None,
        "database": None,
        "strategies": ["datadir_copy", "empty"],
    },
    "rabbitmq": {
        "version": "3.13",
        "role": "harness",
        "database": None,
        "strategies": ["datadir_copy"],
    },
}
HOSTED_RUNTIME_CATALOG = {
    "python": ["3.11", "3.12", "3.13"],
    "node": ["20", "22"],
    "binaries": ["git", "ffmpeg"],
}
_ENTRYPOINT_SESSION = "alk-harness"
_CHAT_SESSION = "alk-chat"
_CHAT_CAPABILITIES_PATH = "/run/futureagi/conversation.json"
_CHAT_COMMAND_ID_FILE = "/run/futureagi/chat-command-id"
_CHAT_POLICY = (
    b"schema_version: 1\n"
    b"harness_chat:\n"
    b"  enabled: true\n"
    b"  stages:\n"
    b"    reception: {enabled: true}\n"
    b"    understand: {enabled: true}\n"
    b"    build: {enabled: true}\n"
    b"    scenarios: {enabled: true}\n"
    b"    run: {enabled: true}\n"
    b"    builder: {enabled: true}\n"
    b"  lifecycle:\n"
    b"    request_user_input: true\n"
    b"    interrupt_response: true\n"
)
_CHAT_RUNTIME_PATH = (
    "/opt/alk-venv/bin:/usr/lib/postgresql/16/bin:/opt/erlang/bin:"
    "/opt/rabbitmq/sbin:/opt/node22/bin:/usr/local/sbin:/usr/local/bin:"
    "/usr/sbin:/usr/bin:/sbin:/bin"
)
_CHAT_POLICY_PATH = "/run/futureagi/chat-capabilities.yaml"
# The execution-scoped authoring key (harness_authoring_meter.bind_authoring_key). Only
# authoring processes receive it; ALK uses it only while keeping an authoring ledger.
AUTHORING_KEY_ENV = "ALK_AUTHORING_GATEWAY_API_KEY"
# The platform model routing a long-lived ALK process in a sandbox runs with.
MODEL_ROUTING_EXPORTS = frozenset(
    {
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "ALK_AUTHORING_GATEWAY_API_KEY",
        "AGENTCC_BASE_URL",
        "AGENTCC_API_KEY",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "CLAUDE_CODE_USE_VERTEX",
    }
)
# Where the builder chat keeps its spend ledger (ALK reads ALK_SPEND_JOURNAL); a build runs
# as a chat turn, so its spend is here. Outside /work/authoring: a chat beside a CLI build
# would otherwise overwrite that build's cost.json, and checkpoints of that directory would
# carry one sandbox's ledger into the next.
_BUILDER_SPEND_PATH = "/work/builder-cost.json"
_AUTHORING_SPEND_PATH = "/work/authoring/cost.json"
_SCENARIO_DIRECTORY_COUNT_COMMAND = (
    "find /work/authoring/scenarios -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l"
)
_ADJUSTMENTS_PATH = "/run/futureagi/adjustments.jsonl"
_ADJUSTMENT_STATUS_PATH = "/run/futureagi/adjustment-status.jsonl"
_SIMULATOR_SECRETS_PATH = "/run/futureagi/simulator-secrets.json"
# Written by the guest after exit 78: v1 {"cause": ...} or v2 C1 failure record (max 8 KiB).
_FAILURE_CAUSE_PATH = "/run/futureagi/failure-cause.json"
_FAILURE_CAUSE_MAX_BYTES = 8192
_FAILURE_CAUSE_READ_BYTES = _FAILURE_CAUSE_MAX_BYTES + 1
# The raw contract a version was read into, handed to a build so it starts at the
# world stage instead of reading the agent again.
_SEED_CONTRACT_PATH = "/work/seed/contract.json"
# The build command marks the handed reading accepted only after its cold start and checks,
# and the builder decides on the reading once, at its first opening: it is asked to build
# only once the mark is there. Only a build from an approved design waits for it; any
# other build is asked at once. Bounded so a command that never marks it ends the
# attempt instead of holding the launch. The bound runs from the command's submission
# and is strict: it is checked before every provider call, and no call is given longer
# than what is left of it. A command poll, which E2B answers with two calls, gives each
# half of what is left.
_SEED_ACCEPTED_PATH = "/work/authoring/.futureagi-seed-accepted"
_SEED_ACCEPT_WAIT_SECONDS = 60
_SEED_ACCEPT_POLL_SECONDS = 0.5
# Until then chat does not start in the build's sandbox, so no message opens the builder
# first. The hold is stored with its own end, past the bound by this margin.
_CHAT_HELD_UNTIL = "chat_held_until"
_CHAT_HOLD_MARGIN_SECONDS = 30
# The build's dispatch, kept on the attempt from before the command is submitted until
# it is decided, with the base URL the build request is sent with. While it waits, chat
# stays out even past the hold's end; a launch that did not get as far as deciding it,
# or whose wait could not tell, leaves it to the next poll, which decides it as the
# launch would have, and times the wait out only once the hold's end has passed, from
# a pass that found the mark, the refusal and the receipt absent; a pass that could not
# tell leaves it waiting, until the hold's end and the grace below have passed. A
# decision to build keeps it as a request still owed, which no longer holds chat, until
# the request is sent. A request that cannot be sent ends the attempt with its own
# failure.
_SEED_DISPATCH = "seed_dispatch"
# How long past the hold's end a dispatch whose probes still cannot tell keeps waiting;
# then its poll times the wait out, naming the probes as unknown.
_SEED_UNKNOWN_GRACE_SECONDS = 600
_DISPATCH_WAITING = "waiting"
_DISPATCH_ASK_OWED = "ask_owed"
# What a seeded build's sandbox held when the wait ended, as booleans and the wait's
# outcome only: which kind of job the builder would open as, and which of its files
# were there. Read within this many seconds, inside the hold's margin.
_BUILD_START = "build_start"
_BUILD_START_READ_SECONDS = 10
# The outcome of a receipt a poll read as unreadable while the dispatch waits, kept for
# the poll that times the wait out.
_SEED_LAST_RECEIPT = "seed_last_receipt"
_COMPOSITION_PATH = "/work/authoring/composition.json"
_WORLD_SAVED_PATH = "/work/authoring/manifest.json"
_AUTHORING_CONTRACT_PATH = "/work/authoring/contract.json"
# What the builder did with the handed reading: {"seed": <outcome>, "differs": [<names>]}.
_SEED_RESULT_PATH = "/work/authoring/generic-harness/seed-result.json"
_SEED_RESULT_MAX_BYTES = 4096
# The outcomes the builder writes there, and the only names it can list as differing.
_SEED_OUTCOMES = frozenset(
    {
        "used",
        "mismatch",
        "rejected",
        "unreadable",
        "setup_failed",
        "error",
        "not_accepted",
    }
)
_SEED_DIFFERS = frozenset(
    {
        "reading_inputs",
        "version",
        "source",
        "subfolder",
        "evals_sha256",
        "generic_harness_v1",
        "contract_subfolder",
    }
)
# The provider's definition of a Vapi or Retell agent, as the sandbox's
# agent-learning-kit caches it; a rebuild onto a version reads that version's.
_PROVIDER_PROFILE_PATH = "/work/provider-import-profile.json"
_PROVIDER_POLL_TIMEOUT_SECONDS = 15
_DIAGNOSTICS_POLL_INTERVAL_SECONDS = 10
_SIM_DIAGNOSTICS_POLL_INTERVAL_SECONDS = 300
_PROGRESS_FILE_TIMEOUT_SECONDS = 5
_PROVIDER_UNREACHABLE_GRACE_SECONDS = 180
# The guest can write the files the poller reads, so each read stops at a size that
# comfortably holds what the file is for; a larger file is read as unreadable.
# Spend ledgers and failure records: a few stage totals or one failure.
_GUEST_RECORD_MAX_BYTES = 1024 * 1024
# The usage journal: up to 10,000 call records of a few hundred bytes each.
_USAGE_JOURNAL_MAX_BYTES = 16 * 1024 * 1024
# Authoring documents: the limit a sealed authoring archive applies to each of them.
_AUTHORING_DOCUMENT_MAX_BYTES = 8 * 1024 * 1024
# The scenario index alone grows with the suite, up to 5,000 scenarios.
_SCENARIO_INDEX_MAX_BYTES = 64 * 1024 * 1024
_HARNESS_EVENTS_PATH = "/work/authoring/harness-events.jsonl"
# Only the latest events are shown, so only the file's end is read.
_HARNESS_EVENTS_TAIL_BYTES = 256 * 1024
# The one stage-started event looked up in the whole file.
_HARNESS_EVENT_MAX_BYTES = 64 * 1024
# How long a claimed dispatch may stay unconfirmed (no command id saved, none found in
# the session) before the attempt is treated as lost. Measured from heartbeat_at, which
# only the claim and the guest's own events write while the dispatch is unconfirmed.
_DISPATCH_UNCONFIRMED_GRACE_SECONDS = 180


class _DispatchUnconfirmedError(SandboxProviderError):
    """A claimed dispatch past its grace (or its attempt's expiry) with no command found.
    The attempt is lost now; it gets no further provider-outage grace."""


class _LaunchCancelled(Exception):
    """Raised at safe launch checkpoints when Temporal cancels the launch activity."""


def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _LaunchCancelled()


def _store_entrypoint_command_id(
    attempt: HostedHarnessAttempt, command_id: str
) -> None:
    if not command_id:
        return
    with transaction.atomic():
        locked = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
            id=attempt.id
        )
        runtime = dict(locked.sandbox_runtime or {})
        runtime["entrypoint_command_id"] = command_id
        locked.sandbox_runtime = runtime
        locked.save(update_fields=["sandbox_runtime", "updated_at"])
    attempt.sandbox_runtime = locked.sandbox_runtime


def _entrypoint_command_id(attempt: HostedHarnessAttempt, sandbox: Any) -> str:
    cached = (attempt.sandbox_runtime or {}).get("entrypoint_command_id")
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    return entrypoint_command_id(sandbox, _PROVIDER_POLL_TIMEOUT_SECONDS)


def is_fast_simulation_poll_job(job: HostedHarnessJob | None) -> bool:
    """Whether a job is a preallocated simulation-only run eligible for the fast poll path.

    Requires ``simulation_only`` and a non-empty ``execution_manifest``, and excludes
    authoring-freeze modes (``provided_bundle``, ``scenario_extend``): ALK skips
    authoring and ``provision``/``begin`` control calls only under those conditions.
    """
    if job is None:
        return False
    metadata = (job.payload or {}).get("metadata") or {}
    if (
        not metadata.get("simulation_only")
        or metadata.get("provided_bundle")
        or metadata.get("scenario_extend")
    ):
        return False
    return bool(metadata.get("execution_manifest")) or (
        getattr(job, "id", None) is not None
        and HostedHarnessExecution.no_workspace_objects.filter(job_id=job.id).exists()
    )


def _sim_diagnostics_poll_interval_seconds() -> int:
    return int(
        getattr(
            settings,
            "HOSTED_HARNESS_SIM_DIAGNOSTICS_INTERVAL_SECONDS",
            _SIM_DIAGNOSTICS_POLL_INTERVAL_SECONDS,
        )
    )


_ENDED_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
_ENDED_ATTEMPT_STATES = frozenset(
    {
        HostedHarnessAttempt.State.COMPLETED,
        HostedHarnessAttempt.State.FAILED,
        HostedHarnessAttempt.State.CANCELED,
    }
)
# The attempt fields a poll decides its ending from, read afresh after provider calls.
_ATTEMPT_ENDING_FIELDS = (
    "terminal_event_received",
    "manifest_acked",
    "terminal_stage",
    "terminal_reason",
    "terminal_failure",
    "failure_attribution",
    "failure_signature",
    "incident_ref",
    "state",
)
# The seal is one step of the cancel activity (6-minute start_to_close_timeout, up to
# 3 attempts). The activity's bounded steps, in order:
# - guest signal exec, 10 s; then the guest's shutdown window, 120 s from the first
#   SIGTERM: the seal (up to 45 s of it) and then the wait for the guest to exit, each
#   provider call of which gets at most what is left of the window. For a completed
#   guest the seal includes the spool recovery, whose lookup, tar and download each
#   get at most what is left of the seal's part;
# - the delete: sandbox lookup 15 s; the final diagnostics, only when not already
#   final (command-id download, command status, command logs and two execs, up to
#   30 s each: at most 150 s; some failures skip later calls); usage read 5 s;
#   delete 120 s; a second lookup 15 s when the delete does not confirm absence;
# - after every delete, the conversation-runtime cleanup when a chat lease is live:
#   lookup 15 s, delete 120 s, lookup 15 s;
# - for platform phone telephony, a phone-room cleanup before and after the delete:
#   each is a room list, one delete per matching room and a second list, 10 s per
#   request, so at least 20 s each.
# Provider defaults only: the first sandbox lookup, the cancel-file upload and the
# two spend-ledger downloads. Not sized here: the diagnostics' secret lookup and
# storage write. Not bounded: a spool entry whose replay started before the seal
# ended (an artifact can be up to the job's byte budget) and the reading of the
# archive's file list.
# Worst case of the bounded steps: 285 s with neither diagnostics, a chat lease nor
# phone telephony (75 s spare for everything else); phone telephony alone adds at
# least 40 s and still fits, while diagnostics or a chat lease add 150 s each, so
# either takes the activity past the 6-minute timeout.
# A timed-out activity is retried. The retry signals the guest again but keeps the
# first SIGTERM's time, so it waits only for what is left of that window (nothing
# once it has ended) and then deletes; a spool recovery with under a second of the
# seal's part left is skipped, and a result kept only in the spool is then lost, and
# the Run ends canceled.
_CANCEL_SEAL_CAP_SECONDS = 45
_CANCEL_SEAL_POLL_SECONDS = 2
_CANCEL_SIGNAL_TIMEOUT_SECONDS = 10
# The guest's flush window after SIGTERM: the gateway must not delete the sandbox
# before the guest exits or this window ends (api_contracts/harness/
# hosted-execution-seams.md, cancel step 7). The guest starts the same window when it
# sees the signal, and deletes the provider clones it made (Vapi, Retell) in it.
_GUEST_SHUTDOWN_WINDOW_SECONDS = 120


def _wall_clock() -> float:
    """Seconds since the epoch: the time a stop signaled its guest is kept by this, so
    a retried activity on another worker reads the same window."""
    return time.time()


def _cancel_seal_seconds() -> float:
    """How long a stop waits for the guest to seal the call in flight, as configured and capped."""
    return max(
        0.0, min(float(settings.HARNESS_CANCEL_SEAL_SECONDS), _CANCEL_SEAL_CAP_SECONDS)
    )


def _chunks_until(chunks: Iterator[bytes], stop_at: float) -> Iterator[bytes]:
    """Yield ``chunks``, raising ``TimeoutError`` if one is not ready by ``stop_at``.

    The provider's read timeout is fixed when the stream opens, so a stall between
    chunks could outlast the deadline. A worker thread owns the stream (a generator
    cannot be closed from another thread while it runs) and hands chunks over one at
    a time; an abandoned worker ends when the provider's own read gives up.
    """
    items: queue.Queue = queue.Queue(maxsize=1)
    abandoned = threading.Event()

    def hand_over(item: tuple[bytes | None, Exception | None]) -> bool:
        while not abandoned.is_set():
            try:
                items.put(item, timeout=1)
                return True
            except queue.Full:
                continue
        return False

    def pull() -> None:
        try:
            for chunk in chunks:
                if not hand_over((chunk, None)):
                    return
            hand_over((None, None))
        except Exception as exc:  # noqa: BLE001 - re-raised on the reading thread
            hand_over((None, exc))
        finally:
            close = getattr(chunks, "close", None)
            if close is not None:
                close()

    threading.Thread(target=pull, daemon=True).start()
    try:
        while True:
            try:
                chunk, error = items.get(timeout=max(0.0, stop_at - time.monotonic()))
            except queue.Empty:
                raise TimeoutError("offline delivery recovery window ended") from None
            if error is not None:
                raise error
            if chunk is None:
                return
            yield chunk
    finally:
        abandoned.set()


def _retire_stale_chat_lease(lease: HostedHarnessConversationLease | None) -> str:
    """Under the conversation's lock: expire a chat sandbox of its own that is no
    longer live or wanted. Returns the provider ref to delete, or "" for none."""
    state = HostedHarnessConversationLease.State
    if (
        lease is None
        or lease.attempt_id is not None
        or lease.state not in (state.ACTIVE, state.STARTING)
    ):
        return ""
    lease.state = state.EXPIRED
    lease.save(update_fields=["state", "updated_at"])
    ref = str(lease.provider_ref or "")
    return "" if ref.startswith("pending:") else ref


def _empty_workspace_archive() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz"):
        pass
    return stream.getvalue()


_AUTHORING_DURATION_EXPORT = "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS"


def _authoring_duration_export() -> str:
    # The setting holds the duration derived to fit the provider's lifetime limit; the
    # copied operator variable can be raw or absent.
    return str(int(getattr(settings, _AUTHORING_DURATION_EXPORT, 3600)))


def _authoring_ttl_seconds(provider_name: str | None = None) -> int:
    if provider_name == "daytona":
        return max(
            60,
            int(getattr(settings, "ALK_HOSTED_AUTHORING_TTL_MINUTES", 40)) * 60,
        )
    return max(60, int(getattr(settings, "ALK_HOSTED_AUTHORING_TIMEOUT", 3900)))


def _current_chat_workspace(job: HostedHarnessJob, checkpoint: bytes) -> bytes | None:
    """The environment's current files, with the chat's own state from its checkpoint.

    A new sandbox always starts from what the environment holds now. Every finished turn saves
    its changes, so anything in the checkpoint the environment lacks is left over from a turn
    that never finished; publishing it later would apply changes nobody confirmed. Only the
    chat's own state (its root dot files: sessions, journal, kept notes) carries over.
    """
    from simulate.services.harness_releases import composition_of

    environment = job.environment or job
    current: bytes | None
    if composition_of(environment) is not None:
        from simulate.services.harness_composition_edits import (
            composition_revision,
            composition_workspace_archive,
        )

        revision = composition_revision(environment)
        current = composition_workspace_archive(environment)
    else:
        revision = str(
            ((environment.payload or {}).get("metadata") or {}).get(
                "authoring_revision"
            )
            or ""
        )
        if not revision:
            return checkpoint
        current = _authoring_archive_for(environment)
        if current is None:
            return checkpoint
    return with_authoring_basis(_with_chat_state(current, checkpoint), revision)


def _with_chat_state(current: bytes, checkpoint: bytes | None) -> bytes:
    """The environment's files with the chat's own state (its root dot files) from its
    checkpoint; the basis files are stamped afresh."""
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(current), mode="r:gz") as accepted,
        tarfile.open(fileobj=out, mode="w:gz") as target,
    ):
        for member in accepted.getmembers():
            parts = _archive_parts(member.name)
            if parts and not parts[0].startswith("."):
                target.addfile(
                    member, accepted.extractfile(member) if member.isfile() else None
                )
        if checkpoint is not None:
            with tarfile.open(fileobj=io.BytesIO(checkpoint), mode="r:gz") as chat:
                for member in chat.getmembers():
                    parts = _archive_parts(member.name)
                    if (
                        parts
                        and parts[0].startswith(".")
                        and parts[0] not in _STAMPED_FILES
                    ):
                        target.addfile(
                            member,
                            chat.extractfile(member) if member.isfile() else None,
                        )
    return out.getvalue()


def chat_workspace_for(
    job: HostedHarnessJob,
    conversation: HostedHarnessConversation,
    *,
    chat_state: bytes | None,
) -> bytes | None:
    """The files a chat sandbox starts from: the environment's unsaved changes over its
    defaults where drafts apply, else the environment's current files, with the chat's
    own state from ``chat_state`` (its latest checkpoint)."""
    from simulate.services.harness_releases import composition_of
    from simulate.services.harness_versioning import archives, drafts

    environment = job.environment or job
    if composition_of(environment) is not None:
        from simulate.services.harness_composition_edits import (
            composition_revision,
            composition_workspace_archive,
        )

        return with_authoring_basis(
            _with_chat_state(composition_workspace_archive(environment), chat_state),
            composition_revision(environment),
        )
    revision = str(
        ((environment.payload or {}).get("metadata") or {}).get("authoring_revision")
        or ""
    )
    composed = None
    if drafts.drafts_apply(environment):
        from simulate.services.harness_versioning.rebuild import nudge_composition

        composed = drafts.compose_workspace(
            environment,
            conversation,
            only_draft=nudge_composition(environment, conversation),
        )
    if composed is not None:
        body = _with_chat_state(archives.pack_archive(composed.files), chat_state)
        return with_draft_basis(with_authoring_basis(body, revision), composed.token)
    if chat_state is not None:
        return _current_chat_workspace(job, chat_state)
    from simulate.services.harness_releases import composition_of

    if composition_of(environment) is not None:
        # A composition's chat edits its suite on the releases it was composed from.
        from simulate.services.harness_composition_edits import (
            composition_revision,
            composition_workspace_archive,
        )

        return with_authoring_basis(
            composition_workspace_archive(environment),
            composition_revision(environment),
        )
    body = _authoring_archive_for(environment)
    if body is not None and revision:
        body = with_authoring_basis(body, revision)
    return body


def _submission_rejected(exc: BaseException) -> bool:
    """Whether ``exc`` proves the entrypoint command never started.

    A failure before the command was sent counts, as does a definitive 4xx answer
    (including a 429, which the launch failure path still retries). A timeout, a
    transport error after the send, a 5xx (with or without a body), a 408 and a 409
    (the command may already exist) leave it unknown whether the command was
    accepted, and are polled for rather than treated as a refusal.
    """
    if isinstance(exc, SandboxCommandNotSentError):
        return True
    status = getattr(exc, "status_code", None)
    return (
        isinstance(status, int)
        and not isinstance(status, bool)
        and 400 <= status < 500
        and status not in {408, 409}
    )


def _build_request_id(attempt: HostedHarnessAttempt) -> str:
    return f"build-{attempt.id}"


def _ask_harness_to_build(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    endpoint_base_url: str,
    *,
    wake_on_commit: bool = False,
    expected_revision: str | None = None,
    resume_stage: str | None = None,
) -> None:
    """Put the build request into the environment's conversation; its harness does
    the build. ``expected_revision`` is the environment revision read before the
    caller's locks."""
    from simulate.services.hosted_harness_conversation import send_to_harness

    website_message = url_gym.build_website_authoring_message(job)
    if resume_stage == "world":
        if website_message:
            content = (
                f"{website_message} Resume from the world stage, keeping the existing "
                "capture artifacts and contract.json on disk and continuing from where "
                "the previous attempt stopped."
            )
        else:
            content = (
                f"Resume building the test environment for this agent from the world stage, "
                f"with {job.scenario_count} scenarios. Keep the existing contract.json on disk "
                "and continue from where the previous attempt stopped."
            )
    elif resume_stage == "scenarios":
        if website_message:
            content = (
                f"{website_message} Resume from the scenarios stage, keeping the existing "
                "contract and world on disk and continuing scenario generation from where "
                "the previous attempt stopped."
            )
        else:
            content = (
                f"Resume building the test environment for this agent from the scenarios stage, "
                f"with {job.scenario_count} scenarios. Keep the existing contract and world on disk "
                "and continue generating scenarios from where the previous attempt stopped."
            )
    else:
        content = (
            website_message
            or f"Build the test environment for this agent, with {job.scenario_count} scenarios."
        )
    if focus := ((job.payload or {}).get("metadata") or {}).get("test_focus"):
        content += f"\nRequested testing focus:\n{focus}"
    send_to_harness(
        job,
        content=content,
        client_request_id=_build_request_id(attempt),
        endpoint_base_url=endpoint_base_url,
        wake_on_commit=wake_on_commit,
        expected_revision=expected_revision,
    )


_SEED_ACCEPTED = "accepted"
_SEED_REFUSED = "refused"
# The command ended, or the sandbox or the command in it is gone.
_SEED_ENDED = "ended"
_SEED_TIMED_OUT = "timed_out"
# An opening already decided on the reading: it used it, or it did not.
_SEED_DECIDED_USED = "decided_used"
_SEED_DECIDED_OTHER = "decided_other"
# The job was asked to stop: its cancel ends the attempt, and nothing is asked.
_SEED_CANCELED = "canceled"
# A wait that could not tell whether a file is there: it decides nothing, and the
# dispatch keeps waiting for the next poll.
_SEED_UNKNOWN = "unknown"
# How E2B reports a command that ended without writing its exit code.
_COMMAND_DISAPPEARED = "disappeared without an exit marker"


def _seed_hold_end() -> datetime:
    return timezone.now() + timedelta(
        seconds=_SEED_ACCEPT_WAIT_SECONDS + _CHAT_HOLD_MARGIN_SECONDS
    )


def _hold_chat(
    attempt: HostedHarnessAttempt, until: datetime, *, dispatch_to: str | None = None
) -> None:
    """Keep chat out of the attempt's sandbox until ``until``. With ``dispatch_to``, the
    build's dispatch is kept pending too, in the same write, to be sent there once it is
    decided; without it, a dispatch already pending is left as it is."""
    with transaction.atomic():
        current = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
            id=attempt.id
        )
        runtime = dict(current.sandbox_runtime or {})
        runtime[_CHAT_HELD_UNTIL] = until.isoformat()
        if dispatch_to is not None:
            runtime[_SEED_DISPATCH] = {
                "state": _DISPATCH_WAITING,
                "endpoint_base_url": dispatch_to,
            }
        current.sandbox_runtime = runtime
        current.save(update_fields=["sandbox_runtime", "updated_at"])
    attempt.sandbox_runtime = runtime


def chat_held(attempt: HostedHarnessAttempt, *, now: datetime | None = None) -> bool:
    """Whether a seeded build's hold still keeps chat out of the attempt's sandbox, by
    its own end. A dispatch still waiting for its decision, or a build request decided
    on and not yet sent, keeps chat out as well: see seed_decision_pending."""
    held = (attempt.sandbox_runtime or {}).get(_CHAT_HELD_UNTIL)
    if not isinstance(held, str):
        return False
    try:
        until = datetime.fromisoformat(held)
    except ValueError:
        return False
    return until > (now or timezone.now())


def _pending_dispatch(attempt: HostedHarnessAttempt) -> dict[str, Any] | None:
    pending = (attempt.sandbox_runtime or {}).get(_SEED_DISPATCH)
    return pending if isinstance(pending, dict) else None


def seed_decision_pending(attempt: HostedHarnessAttempt) -> bool:
    """Whether a seeded build's dispatch still waits for its decision, or still owes the
    build request it decided on, which keeps chat out of the attempt's sandbox whatever
    the hold's end. The request is cleared in the write that sends it, finds it sent
    before, or drops it (see _send_owed_build); once a write that sends it or finds it
    sent commits, the harness is woken."""
    return (_pending_dispatch(attempt) or {}).get("state") in (
        _DISPATCH_WAITING,
        _DISPATCH_ASK_OWED,
    )


def _take_seed_dispatch(
    attempt: HostedHarnessAttempt,
    *,
    fail: Callable[[HostedHarnessAttempt], None] | None = None,
    ask: bool = False,
    let_chat_in: bool = True,
    end_attempt: bool = False,
    build_start: dict[str, Any] | None = None,
) -> bool:
    """Take a seeded build's waiting dispatch, so it is decided once: by the launch, or
    by a poll when the launch did not get that far. False when it was taken already,
    the platform has already failed the attempt, a later attempt has replaced it, or
    the job is stopping. ``fail`` records the attempt's failure in the same
    transaction. With ``ask``, the dispatch is kept as a build request still owed,
    until _send_owed_build sends it. Without ``let_chat_in``, chat stays out a little
    longer: see _keep_chat_out_briefly. With ``end_attempt``, for a command seen to
    refuse the reading or end, the attempt's terminal stage is set to failed in the
    same write, unless the guest's own ending is in already: chat never starts in it
    whatever the hold's end, and its next poll records how it ended. ``build_start``
    is kept on the attempt by the write that takes the dispatch, unless one is there
    already: the first one written stands."""
    with transaction.atomic():
        current = _lock_job_and_attempt(attempt)
        runtime = dict(current.sandbox_runtime or {})
        pending = runtime.get(_SEED_DISPATCH)
        if not isinstance(pending, dict) or pending.get("state") != _DISPATCH_WAITING:
            return False
        # Read under the attempt's lock and the job's: a cancel committed before this
        # decision is seen here, and the dispatch is taken with no request and no
        # failure over it; one requested after it waits for this write.
        stopping = _job_stopping(current.job_id)
        taken = (
            not stopping
            and not _superseded(current)
            and platform_set_failure(current) is None
        )
        if taken and ask:
            runtime[_SEED_DISPATCH] = {**pending, "state": _DISPATCH_ASK_OWED}
        else:
            runtime.pop(_SEED_DISPATCH)
        runtime.pop(_SEED_LAST_RECEIPT, None)
        if build_start is not None and not isinstance(runtime.get(_BUILD_START), dict):
            runtime[_BUILD_START] = build_start
        if stopping or not let_chat_in:
            _keep_chat_out_briefly(runtime)
        else:
            runtime.pop(_CHAT_HELD_UNTIL, None)
        current.sandbox_runtime = runtime
        fields = ["sandbox_runtime", "updated_at"]
        if (
            taken
            and end_attempt
            and not current.terminal_stage
            and not current.terminal_event_received
        ):
            current.terminal_stage = "failed"
            fields.append("terminal_stage")
        current.save(update_fields=fields)
        if taken and fail is not None:
            fail(current)
    attempt.sandbox_runtime = runtime
    attempt.terminal_stage = current.terminal_stage
    attempt.terminal_failure = current.terminal_failure
    return taken


def _keep_chat_out_briefly(runtime: dict[str, Any]) -> None:
    """Hold chat until at least the margin from now, in a write already under the
    attempt's lock; a later end already there stands. A job that is stopping is ended
    by its cancel, and chat is not started into its sandbox before then. A command
    seen to refuse or end is ended by its next poll; its terminal stage keeps chat out
    past this hold (see _take_seed_dispatch)."""
    until = timezone.now() + timedelta(seconds=_CHAT_HOLD_MARGIN_SECONDS)
    held = runtime.get(_CHAT_HELD_UNTIL)
    try:
        current = datetime.fromisoformat(held) if isinstance(held, str) else None
    except ValueError:
        current = None
    if current is None or current < until:
        runtime[_CHAT_HELD_UNTIL] = until.isoformat()


def _lock_job_and_attempt(attempt: HostedHarnessAttempt) -> HostedHarnessAttempt:
    """The attempt, read under its own lock and then its job's, in the caller's
    transaction: attempt first, then job, the order record_cleanup takes them in. A
    cancel requested meanwhile waits for the caller's write, so what the write reads of
    the job once both are locked holds until it commits; callers read it only then."""
    current = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
        id=attempt.id
    )
    HostedHarnessJob.no_workspace_objects.select_for_update().only("id").get(
        id=current.job_id
    )
    return current


def _superseded(attempt: HostedHarnessAttempt) -> bool:
    """Whether a later attempt of the job has replaced ``attempt``: it was marked
    superseded, or the job's current attempt number has moved past it. Read under the
    job's lock, under which registration moves the number."""
    return (
        attempt.state == HostedHarnessAttempt.State.SUPERSEDED
        or HostedHarnessJob.no_workspace_objects.filter(
            id=attempt.job_id, current_attempt_number__gt=attempt.attempt_number
        ).exists()
    )


def _claim_stands_after_submission(
    attempt: HostedHarnessAttempt, *, hold: bool
) -> bool:
    """Whether the launch's dispatch claim still stands once the build command is
    submitted and its id kept, read under the attempt's lock and then its job's. The
    claim marked the attempt running before the submission; a state the guest's own
    events wrote since stands. With ``hold``, the hold is renewed from now in the same
    write. False when the attempt has ended, a later attempt has replaced it, or its
    claim was taken back: the launch then asks nothing more of its sandbox."""
    with transaction.atomic():
        current = _lock_job_and_attempt(attempt)
        live = (
            current.state not in _ENDED_ATTEMPT_STATES
            and current.state != HostedHarnessAttempt.State.PROVISIONING
            and not _superseded(current)
        )
        if live and hold:
            _hold_chat(current, _seed_hold_end())
    attempt.state = current.state
    attempt.heartbeat_at = current.heartbeat_at
    attempt.sandbox_runtime = current.sandbox_runtime
    return live


def _seed_dispatch_left_to_poll(attempt: HostedHarnessAttempt) -> bool:
    """Whether a seeded build whose launch raised while it settled the dispatch is left
    to the poll and to the cancel instead of being ended by the launch, read under the
    attempt's lock and then its job's: its dispatch is still pending (the poll decides
    or sends it), its request is in the conversation already, the job is stopping, a
    later attempt has replaced it, or the attempt has its terminal stage already. A
    launch ends the attempt itself only otherwise."""
    with transaction.atomic():
        current = _lock_job_and_attempt(attempt)
        left = (
            seed_decision_pending(current)
            or bool(current.terminal_stage)
            or _job_stopping(current.job_id)
            or _superseded(current)
            or _build_request_sent(current)
        )
    for name in _ATTEMPT_ENDING_FIELDS:
        setattr(attempt, name, getattr(current, name))
    attempt.sandbox_runtime = current.sandbox_runtime
    return left


def _keep_unreadable_receipt(
    attempt: HostedHarnessAttempt, receipt: dict[str, Any]
) -> None:
    """Keep on the attempt the outcome of a receipt read as unreadable, while its
    dispatch still waits, so the poll that times the wait out names it even when that
    poll could not read it. Only the outcome word is kept."""
    with transaction.atomic():
        current = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
            id=attempt.id
        )
        runtime = dict(current.sandbox_runtime or {})
        pending = runtime.get(_SEED_DISPATCH)
        if not isinstance(pending, dict) or pending.get("state") != _DISPATCH_WAITING:
            return
        runtime[_SEED_LAST_RECEIPT] = receipt["seed_outcome"]
        current.sandbox_runtime = runtime
        current.save(update_fields=["sandbox_runtime", "updated_at"])
    attempt.sandbox_runtime = runtime


def _mark_running_once_submitted(attempt: HostedHarnessAttempt, *, hold: bool) -> bool:
    """Mark running an attempt still provisioning whose build command was submitted and
    its id kept: a worker from before the dispatch claim marked it running only then,
    and stopped before its own write. With ``hold``, the hold is renewed from now in
    the same write. An attempt in any other state, one the platform has failed, one a
    later attempt has replaced, or one whose job was asked to stop is left as it is,
    for its own end. True when the attempt is running now."""
    with transaction.atomic():
        current = _lock_job_and_attempt(attempt)
        if (
            current.state == HostedHarnessAttempt.State.PROVISIONING
            and platform_set_failure(current) is None
            and not _job_stopping(current.job_id)
            and not _superseded(current)
        ):
            current.state = HostedHarnessAttempt.State.RUNNING
            current.heartbeat_at = timezone.now()
            current.save(update_fields=["state", "heartbeat_at", "updated_at"])
            if hold:
                _hold_chat(current, _seed_hold_end())
    attempt.state = current.state
    attempt.heartbeat_at = current.heartbeat_at
    attempt.sandbox_runtime = current.sandbox_runtime
    return current.state == HostedHarnessAttempt.State.RUNNING


def _build_request_sent(attempt: HostedHarnessAttempt) -> bool:
    """Whether the job's conversation already holds the attempt's build request: a
    message the platform sent (see send_to_harness) under the attempt's request id. A
    message under that id that the platform did not send is not the request."""
    return HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job_id=attempt.job_id,
        client_request_id=_build_request_id(attempt),
        payload__from_platform=True,
    ).exists()


def _send_owed_build(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    endpoint_base_url: str,
    *,
    fail_unsent: bool = False,
) -> bool:
    """Send the build request a seeded build owes and clear it, in one transaction
    under the attempt's lock and the job's: it is never cleared unsent, and never sent
    and left owed. A request the platform already put into the conversation under the
    attempt's request id was sent before, whatever its content: it is cleared and not
    asked again. For a job that is stopping, or an attempt that has ended, that the
    platform has failed or that a later attempt has replaced, it is dropped and nothing
    is asked or recorded; chat is held briefly for a job that is stopping. An attempt
    that is not running yet, or no longer, is sent nothing and the request stays owed,
    for the poll that marks the attempt running (see _finish_seed_dispatch) or ends it.
    A request that cannot be put into the conversation raises and stays owed; with
    ``fail_unsent``, it is dropped and the attempt failed in the same write instead.
    Once a write that sends the request, or finds it sent before, commits, the harness
    is woken. False when no request was owed, or when it stays owed for an attempt that
    is not running. The environment's revision, which may read an archive, is read
    before the locks are taken, and the request is queued with it."""
    from simulate.services.hosted_harness_conversation import (
        environment_authoring_revision,
    )

    revision = environment_authoring_revision(job)
    error: HostedHarnessError | None = None
    with transaction.atomic():
        current = _lock_job_and_attempt(attempt)
        runtime = dict(current.sandbox_runtime or {})
        pending = runtime.get(_SEED_DISPATCH)
        if not isinstance(pending, dict) or pending.get("state") != _DISPATCH_ASK_OWED:
            return False
        ended = (
            current.state in _ENDED_ATTEMPT_STATES
            or platform_set_failure(current) is not None
            or _superseded(current)
        )
        stopping = _job_stopping(current.job_id)
        if (
            not stopping
            and not ended
            and current.state != HostedHarnessAttempt.State.RUNNING
        ):
            # Chat starts only in a running attempt: the request is kept as it is,
            # for the poll that marks the attempt running or ends it.
            return False
        runtime.pop(_SEED_DISPATCH)
        if stopping:
            _keep_chat_out_briefly(runtime)
        elif not ended and _build_request_sent(current):
            # Sent before: chat was kept out while it was owed, so the harness is
            # woken for what waits in the conversation once this write commits.
            _wake_harness_on_commit(current.job_id, endpoint_base_url)
        elif not ended:
            try:
                with transaction.atomic():
                    _ask_harness_to_build(
                        job,
                        current,
                        endpoint_base_url,
                        wake_on_commit=True,
                        expected_revision=revision,
                    )
            except HostedHarnessError as exc:
                if not fail_unsent:
                    raise
                error = exc
        current.sandbox_runtime = runtime
        current.save(update_fields=["sandbox_runtime", "updated_at"])
        if error is not None:
            fail_build_request_not_sent(current, error)
    attempt.sandbox_runtime = runtime
    attempt.terminal_stage = current.terminal_stage
    attempt.terminal_failure = current.terminal_failure
    if error is not None:
        structlog_logger.warning(
            "hosted_build_request_not_sent", job_id=str(job.id), cause=error.code
        )
    return True


def _wake_harness_on_commit(job_id: Any, endpoint_base_url: str) -> None:
    """Wake the job's harness once the caller's transaction commits, as a build request
    sent in it would; a wake that fails leaves what is queued to the conversation
    recovery."""
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    conversation_id = str(
        HostedHarnessConversation.no_workspace_objects.only("id").get(job_id=job_id).id
    )

    def wake() -> None:
        try:
            schedule_conversation_runtime(conversation_id, endpoint_base_url)
        except Exception:  # noqa: BLE001 - the queued messages wait for recovery
            logger.exception(
                "could not wake the harness conversation=%s", conversation_id
            )

    transaction.on_commit(wake)


def _job_stopping(job_id: Any) -> bool:
    """Whether the job was asked to stop or is already cleaning up, read inside the
    write that decides a dispatch, under the job's lock."""
    return HostedHarnessJob.no_workspace_objects.filter(
        Q(cancel_requested_at__isnull=False)
        | Q(state=HostedHarnessJob.State.CLEANING_UP),
        id=job_id,
    ).exists()


def _cancel_requested(job_id: Any) -> bool:
    """Whether the job was asked to stop, read afresh: a cancel can land while a launch
    waits for the seed."""
    return HostedHarnessJob.no_workspace_objects.filter(
        id=job_id, cancel_requested_at__isnull=False
    ).exists()


def _time_left(deadline: float, cap: int) -> int:
    """Whole seconds left before ``deadline``, at most ``cap``; 0 once less than one is."""
    return max(0, min(cap, int(deadline - time.monotonic())))


def _sandbox_has_file(sandbox: Any, path: str, timeout: int) -> bool | None:
    """Whether ``path`` is a file in the sandbox, asked of its metadata only: nothing
    of the file is read. True when a regular file is there, False when the probe
    reports nothing there, and None when that is not known: something other than a
    regular file is there, the probe failed, ran out of time, or did not report
    absence plainly (see file_probe). None is never taken for absent. Never raises."""
    try:
        probe = sandbox.process.exec(file_probe(path), timeout=timeout)
    except Exception:  # noqa: BLE001 - not known yet: asked again on the next pass
        return None
    if probe.exit_code == 0:
        return True
    if probe_reports_absence(probe):
        return False
    return None


def _command_ended(sandbox: Any, command_id: str, timeout: int) -> bool:
    """Raises SandboxNotFoundError once the sandbox, or the command in it, is gone.
    Takes at most ``timeout``: E2B asks its provider twice, so each call gets half."""
    try:
        command = sandbox.process.get_session_command(
            _ENTRYPOINT_SESSION,
            command_id,
            request_timeout=max(1, timeout // 2),
        )
    except SandboxNotFoundError:
        raise
    except SandboxProviderError as exc:
        # Anything else is not known yet: asked again on the next poll.
        return _COMMAND_DISAPPEARED in str(exc)
    except Exception:  # noqa: BLE001 - not known yet: asked again on the next poll
        return False
    return command.exit_code is not None


def _seed_receipt_read(
    sandbox: Any, timeout: int
) -> tuple[bool | None, dict[str, Any] | None]:
    """The builder's receipt as read now: an opening that decided on the handed reading
    wrote it, which consumes the mark. (True, receipt) when it was read, (False, None)
    when the sandbox reports it not found, and (None, None) when the read failed for any
    other reason: not known yet, and never taken for absent. A receipt read as
    unreadable decides nothing either: it may be read while it is being written, or
    carry an outcome this code does not know, so the wait asks again and keeps it for
    its timeout's details. It is known, though, so the wait still times out at its
    bound (see _await_seed_accepted)."""
    try:
        body = capped_file_head(
            sandbox, _SEED_RESULT_PATH, timeout, _SEED_RESULT_MAX_BYTES
        )
    except (SandboxNotFoundError, SandboxFileNotFoundError, FileNotFoundError):
        return False, None
    except Exception:  # noqa: BLE001 - not known yet: asked again on the next pass
        return None, None
    return True, _parsed_seed_receipt(body)


def _await_seed_accepted(
    sandbox: Any,
    command_id: str,
    *,
    deadline: float | None = None,
    job_id: Any = None,
    once: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Wait until the build command has accepted the handed reading, refused it, or ended,
    or until ``deadline`` (by default the bound from now). An opening that already decided
    on the reading ends the wait too, with the builder's receipt. A sandbox or command
    that is gone ends it as ended, for the poll to record. With ``job_id``, a cancel of
    the job ends it as canceled, checked before every pass. With ``once``, it ends after
    one pass. A wait that ends with nothing decided times out only when its last full
    pass found the mark and the refusal absent and the receipt absent or unreadable,
    and no probe or read since came back not known; otherwise it ends as unknown, which
    decides nothing. Either comes back with the last receipt read as unreadable, if
    any. Never raises a provider error and never runs past ``deadline``."""
    if deadline is None:
        deadline = time.monotonic() + _SEED_ACCEPT_WAIT_SECONDS
    unreadable: dict[str, Any] | None = None
    seen_absent = False
    try:
        while True:
            if job_id is not None and _cancel_requested(job_id):
                return _SEED_CANCELED, None
            if not (timeout := _time_left(deadline, _PROGRESS_FILE_TIMEOUT_SECONDS)):
                break
            # Only True decides; a probe not known yet is asked again on the next pass.
            marked = _sandbox_has_file(sandbox, _SEED_ACCEPTED_PATH, timeout)
            if marked is True:
                return _SEED_ACCEPTED, None
            seen_absent = seen_absent and marked is False
            if not (timeout := _time_left(deadline, _PROGRESS_FILE_TIMEOUT_SECONDS)):
                break
            found, receipt = _seed_receipt_read(sandbox, timeout)
            if receipt is not None:
                if receipt["seed_outcome"] == "used":
                    return _SEED_DECIDED_USED, receipt
                if receipt["seed_outcome"] != "receipt_unreadable":
                    return _SEED_DECIDED_OTHER, receipt
                unreadable = receipt
            # A receipt read as unreadable on this pass is known, as one not there is:
            # neither decides, and the wait still times out at its bound.
            receipt_known = found is False or receipt is not None
            seen_absent = seen_absent and receipt_known
            if not (timeout := _time_left(deadline, _PROGRESS_FILE_TIMEOUT_SECONDS)):
                break
            refused = _sandbox_has_file(sandbox, _REFUSAL_FILE, timeout)
            if refused is True:
                return _SEED_REFUSED, None
            seen_absent = seen_absent and refused is False
            # Under two seconds, half of it is not a whole second for each E2B call.
            if (timeout := _time_left(deadline, _PROVIDER_POLL_TIMEOUT_SECONDS)) < 2:
                break
            if _command_ended(sandbox, command_id, timeout):
                return _SEED_ENDED, None
            seen_absent = marked is False and receipt_known and refused is False
            if once:
                break
            pause = min(_SEED_ACCEPT_POLL_SECONDS, deadline - time.monotonic())
            if pause > 0:
                time.sleep(pause)
    except SandboxNotFoundError:
        # Only the command poll raises it: the sandbox, or the command in it, is gone.
        return _SEED_ENDED, None
    if not seen_absent:
        return _SEED_UNKNOWN, unreadable
    return _SEED_TIMED_OUT, unreadable


def _build_start(
    sandbox: Any, dispatch_payload: dict[str, Any], wait_outcome: str
) -> dict[str, Any]:
    """What a seeded build's sandbox held when the wait ended: the kind of job the builder
    would open as and which of its files were there, as booleans, never their content.
    Each file is asked of its metadata only; a probe that failed, was not known or ran
    out of time counts as absent here, as this only describes. Without a sandbox, no
    file is asked and each counts as absent. Never raises."""
    deadline = time.monotonic() + _BUILD_START_READ_SECONDS

    def has(path: str) -> bool:
        if sandbox is None:
            return False
        timeout = _time_left(deadline, _PROGRESS_FILE_TIMEOUT_SECONDS)
        return bool(timeout) and _sandbox_has_file(sandbox, path, timeout) is True

    metadata = dispatch_payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return {
        "job_kinds": {
            "design": isinstance(metadata.get("design"), dict),
            "adaptation": isinstance(metadata.get("adaptation"), dict),
            "composition": has(_COMPOSITION_PATH),
        },
        "workspace_had": {
            "contract": has(_AUTHORING_CONTRACT_PATH),
            "world": has(_WORLD_SAVED_PATH),
            "failure": has(_REFUSAL_FILE),
        },
        "seed_mark_seen": wait_outcome == _SEED_ACCEPTED,
        "wait_outcome": wait_outcome,
    }


def _recorded_build_start(attempt: HostedHarnessAttempt) -> dict[str, Any]:
    """The snapshot taken when a seeded build's wait ended, as failure details; empty
    for a build that took none."""
    snapshot = (attempt.sandbox_runtime or {}).get(_BUILD_START)
    return {_BUILD_START: snapshot} if isinstance(snapshot, dict) else {}


def _settle_seed_wait(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    sandbox: Any,
    dispatch_payload: dict[str, Any],
    wait: str,
    receipt: dict[str, Any] | None,
    endpoint_base_url: str,
    *,
    probe_unknown: bool = False,
    fail_unsent: bool = False,
) -> None:
    """Record how a seeded build's wait ended and act on it: from the launch, or from a
    poll when the launch did not get that far. The dispatch is taken once, so only one
    of them records a failure or asks to build. Until it is taken, chat stays out. A
    wait that could not tell records nothing and leaves the dispatch waiting, for the
    next poll. ``probe_unknown`` marks a timeout recorded while the probes still could
    not tell. ``sandbox`` is None for a timeout recorded without asking the sandbox.
    ``fail_unsent`` is passed to _send_owed_build. What the sandbox held is kept by the
    write that takes the dispatch, so a wait that loses the dispatch to another writes
    nothing over it. A timeout with no receipt read names the one an earlier poll read
    as unreadable, if any (see _keep_unreadable_receipt)."""
    if wait == _SEED_UNKNOWN:
        return
    build_start = _build_start(sandbox, dispatch_payload, wait)
    # A cancel since the last pass: nothing is asked and no failure is recorded over it.
    if wait != _SEED_CANCELED and _cancel_requested(job.id):
        wait = _SEED_CANCELED
    if wait in (_SEED_ACCEPTED, _SEED_DECIDED_USED):
        # The hold goes when the request is owed, before it is sent: sending it starts
        # chat, which a hold would turn away. The owed request keeps chat out until it
        # is sent. A poll sends it again if this does not.
        if _take_seed_dispatch(attempt, ask=True, build_start=build_start):
            _send_owed_build(job, attempt, endpoint_base_url, fail_unsent=fail_unsent)
    elif wait == _SEED_TIMED_OUT:
        details: dict[str, Any] = {_BUILD_START: build_start}
        last_receipt = (
            receipt["seed_outcome"]
            if receipt is not None
            else (attempt.sandbox_runtime or {}).get(_SEED_LAST_RECEIPT)
        )
        if isinstance(last_receipt, str):
            details["last_receipt"] = last_receipt
        if probe_unknown:
            details["probe"] = "unknown"
        # Recorded in the write that lets chat in, so no message reaches an attempt
        # that is already ending.
        if _take_seed_dispatch(
            attempt,
            fail=lambda current: fail_seed_not_accepted(current, details),
            build_start=build_start,
        ):
            structlog_logger.warning(
                "hosted_build_seed_not_accepted_in_time",
                job_id=str(job.id),
                last_receipt=details.get("last_receipt"),
                probe=details.get("probe"),
            )
    elif wait == _SEED_DECIDED_OTHER and receipt is not None:
        decided = {**receipt, _BUILD_START: build_start}
        if _take_seed_dispatch(
            attempt,
            fail=lambda current: fail_ignored_design(current, decided),
            build_start=build_start,
        ):
            structlog_logger.warning(
                "hosted_build_approved_design_ignored",
                job_id=str(job.id),
                **receipt,
            )
    else:
        # A command that refused, ended or was lost is recorded by the next poll, and a
        # stopped build by its cancel. Its hold is not let go here: it is kept until at
        # least the margin from now. A command that refused or ended has its terminal
        # stage set in the same write, so chat is never started into it, even from a
        # poll that comes after the hold's own end.
        _take_seed_dispatch(
            attempt,
            let_chat_in=False,
            end_attempt=wait != _SEED_CANCELED,
            build_start=build_start,
        )


def _seed_wait_limit_passed(attempt: HostedHarnessAttempt) -> bool:
    """Whether a dispatch its probes still cannot decide has waited past the hold's own
    end and the grace after it. A hold with no readable end counts as passed."""
    grace = timedelta(seconds=_SEED_UNKNOWN_GRACE_SECONDS)
    return not chat_held(attempt, now=timezone.now() - grace)


def _seed_receipt(sandbox: Any) -> dict[str, Any]:
    """What the builder said it did with the handed reading: its outcome and the names of
    the fields that differed, never anything of the reading itself. Read capped in the
    sandbox. Never raises. A missing file reads as missing; a read that fails for
    another reason reads as unreadable."""
    try:
        body = capped_file_head(
            sandbox,
            _SEED_RESULT_PATH,
            _PROGRESS_FILE_TIMEOUT_SECONDS,
            _SEED_RESULT_MAX_BYTES,
        )
    except (SandboxNotFoundError, SandboxFileNotFoundError, FileNotFoundError):
        return {"seed_outcome": "receipt_missing", "seed_differs": []}
    except Exception:  # noqa: BLE001 - the failure is recorded without it
        return {"seed_outcome": "receipt_unreadable", "seed_differs": []}
    return _parsed_seed_receipt(body)


def _parsed_seed_receipt(body: Any) -> dict[str, Any]:
    """The receipt as read; None is one the sandbox counted past the cap."""
    try:
        if body is None or len(body) > _SEED_RESULT_MAX_BYTES:
            raise ValueError("seed result too large")
        receipt = json.loads(bytes(body).decode("utf-8"))
        seed = receipt.get("seed")
        differs = receipt.get("differs")
        if not isinstance(seed, str) or seed not in _SEED_OUTCOMES:
            raise ValueError("unknown seed outcome")
    except Exception:  # noqa: BLE001 - the failure is recorded without it
        return {"seed_outcome": "receipt_unreadable", "seed_differs": []}
    return {
        "seed_outcome": seed,
        "seed_differs": [
            name
            for name in (differs if isinstance(differs, list) else [])
            if isinstance(name, str) and name in _SEED_DIFFERS
        ],
    }


def _ask_harness_to_customize(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt, endpoint_base_url: str
) -> None:
    """Put the person's change into the job's conversation; its harness designs the copy from
    the ready world the design's control process laid out."""
    from simulate.services.hosted_harness_conversation import enqueue_message
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    metadata = (job.payload or {}).get("metadata") or {}
    if (metadata.get("design") or {}).get("resume_from"):
        # A continued copy: the design picks up from its checkpoint and asks its open
        # question again. A new message would be answered before it.
        from simulate.models import HostedHarnessConversation

        conversation = HostedHarnessConversation.no_workspace_objects.get(job=job)
        schedule_conversation_runtime(str(conversation.id), endpoint_base_url)
        return
    customization = metadata.get("customization") or {}
    source = (customization.get("source") or {}).get("environment_name") or "it"
    change = (
        customization.get("change")
        or (metadata.get("design") or {}).get("requirements")
        or ""
    )
    approved_sources = (
        " Use the approved source evidence and retain source references on the proposed rules."
        if metadata.get("design_source_pin")
        else ""
    )
    conversation, _message, _created = enqueue_message(
        job,
        content=(
            f"Make a private copy of the ready environment {source}, with this change: "
            f"{change}\n\nStart from the ready world's records, "
            "tools and rules, add the change, show me the design, and seal it once I approve."
            + approved_sources
        ),
        client_request_id=f"customize-{attempt.id}",
    )
    schedule_conversation_runtime(str(conversation.id), endpoint_base_url)


def _ask_harness_to_adapt(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt, endpoint_base_url: str
) -> None:
    """Put the adaptation request into the job's conversation; its harness binds the agent."""
    from simulate.services.hosted_harness_conversation import enqueue_message
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    pairing = (
        ((job.payload or {}).get("metadata") or {}).get("adaptation", {}).get("pairing")
    )
    reviewed = (
        " The person paired the tools (environment tool <- agent tool): "
        + "; ".join(
            f"{world} <- {agent}" for world, agent in sorted(pairing.items()) if agent
        )
        + ". Keep that pairing; an agent tool not in it is unsupported."
        if pairing
        else ""
    )
    conversation, _message, _created = enqueue_message(
        job,
        content=(
            "Bind this agent to the environment: write the binding, prove it, report where "
            "the agent's instructions conflict with the policy, then finish." + reviewed
        ),
        client_request_id=f"adapt-{attempt.id}",
    )
    schedule_conversation_runtime(str(conversation.id), endpoint_base_url)


def _ask_harness_to_design(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt, endpoint_base_url: str
) -> None:
    """Put the design request into the job's conversation; its harness designs the environment.
    A continued design is asked to carry on: its builder asks the parked question again."""
    from simulate.services.harness_designs import design_of
    from simulate.services.hosted_harness_conversation import enqueue_message
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    design = design_of(job) or {}
    conversation, _message, _created = enqueue_message(
        job,
        content=(
            "Carry on with this design from where it stopped."
            if design.get("resume_from")
            else "Customize the template to my requirements in your brief."
            if design.get("template")
            else "Design this environment from my requirements in your brief."
        ),
        client_request_id=f"design-{attempt.id}",
    )
    schedule_conversation_runtime(str(conversation.id), endpoint_base_url)


# The asks a started guest can wait for, by the name claim_dispatch keeps until one is
# sent. Each carries its attempt's own client request id, "<name>-<attempt id>".
_FOLLOW_UPS = frozenset({"build", "adapt", "design", "customize"})


def _ask_follow_up(
    ask: str,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    endpoint_base_url: str,
    *,
    resume_stage: str | None = None,
) -> None:
    if ask == "build":
        _ask_harness_to_build(
            job, attempt, endpoint_base_url, resume_stage=resume_stage
        )
    elif ask == "adapt":
        _ask_harness_to_adapt(job, attempt, endpoint_base_url)
    elif ask == "design":
        _ask_harness_to_design(job, attempt, endpoint_base_url)
    elif ask == "customize":
        _ask_harness_to_customize(job, attempt, endpoint_base_url)


def _resume_follow_up(
    attempt: HostedHarnessAttempt,
    endpoint_base_url: str,
    *,
    resume_stage: str | None = None,
) -> None:
    """Send the ask a recovered guest still waits for, when the launch that started it
    died before sending it. An ask already queued only wakes the conversation: asking
    again could be refused by the review that ask has led to."""
    from simulate.tasks.hosted_harness_conversation import schedule_conversation_runtime

    job = attempt.job
    ask = pending_follow_up(job, attempt)
    if (
        ask is None
        or ask not in _FOLLOW_UPS
        or attempt.state != HostedHarnessAttempt.State.RUNNING
        or attempt.cleanup_verified_at is not None
        or job.state in _ENDED_JOB_STATES
        or job.cancel_requested_at is not None
    ):
        return
    conversation = HostedHarnessConversation.no_workspace_objects.filter(
        job=job
    ).first()
    if (
        conversation is not None
        and conversation.messages.filter(
            client_request_id=f"{ask}-{attempt.id}"
        ).exists()
    ):
        schedule_conversation_runtime(str(conversation.id), endpoint_base_url)
    else:
        _ask_follow_up(ask, job, attempt, endpoint_base_url, resume_stage=resume_stage)
    follow_up_delivered(attempt)


# The sealed documents of an adaptation are far smaller: more is not its output.
_OFFLINE_SPOOL_CURSOR_KEY = "offline_spool_cursor"
_OFFLINE_RECOVERY_CHUNK_ENTRIES = 1000
_OFFLINE_CURSOR_FLUSH_INTERVAL = 25


class _OfflineRecoveryDeferred(Exception):
    """Signals a poll to hand offline spool replay off to the heartbeating activity."""


def _load_offline_spool_cursor(attempt: HostedHarnessAttempt) -> dict[str, Any]:
    runtime = getattr(attempt, "sandbox_runtime", None)
    raw = runtime.get(_OFFLINE_SPOOL_CURSOR_KEY) if isinstance(runtime, dict) else None
    if not isinstance(raw, dict):
        return {
            "last_artifact": None,
            "events_offset": 0,
            "last_receipt": None,
            "completed": False,
        }
    last_artifact = raw.get("last_artifact")
    last_receipt = raw.get("last_receipt")
    try:
        events_offset = max(0, int(raw.get("events_offset") or 0))
    except (TypeError, ValueError):
        events_offset = 0
    return {
        "last_artifact": last_artifact if isinstance(last_artifact, str) else None,
        "events_offset": events_offset,
        "last_receipt": last_receipt if isinstance(last_receipt, str) else None,
        "completed": bool(raw.get("completed", False)),
    }


def _cursor_has_progress(cursor: Mapping[str, Any]) -> bool:
    return bool(
        cursor.get("last_artifact")
        or int(cursor.get("events_offset") or 0) > 0
        or cursor.get("last_receipt")
    )


def _save_offline_spool_cursor(
    attempt: HostedHarnessAttempt, cursor: Mapping[str, Any]
) -> None:
    snapshot = {
        "last_artifact": cursor.get("last_artifact"),
        "events_offset": max(0, int(cursor.get("events_offset") or 0)),
        "last_receipt": cursor.get("last_receipt"),
        "completed": bool(cursor.get("completed", False)),
    }
    if isinstance(attempt, HostedHarnessAttempt) and getattr(attempt, "pk", None):
        with transaction.atomic():
            current = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
                id=attempt.id
            )
            runtime = dict(current.sandbox_runtime or {})
            runtime[_OFFLINE_SPOOL_CURSOR_KEY] = snapshot
            current.sandbox_runtime = runtime
            current.save(update_fields=["sandbox_runtime", "updated_at"])
        attempt.sandbox_runtime = runtime
    elif isinstance(getattr(attempt, "sandbox_runtime", None), dict):
        attempt.sandbox_runtime[_OFFLINE_SPOOL_CURSOR_KEY] = snapshot


_ADAPTATION_MAX_BYTES = 64 * 1024 * 1024
_ADAPTATION_TOO_LARGE_EXIT = 90


def _extract_adaptation(
    body: bytes, directory: str, *, max_bytes: int | None = None
) -> bool:
    """Unpack an adaptation's output, or say that it can't be: the builder's session writes the
    directory it is packed from."""
    limit = _ADAPTATION_MAX_BYTES if max_bytes is None else max_bytes
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            total = 0
            for member in archive:
                total += member.size
                if total > limit:
                    return False
            archive.extractall(directory, filter="data")
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        return False
    return True


def _read_packed_archive(
    attempt: HostedHarnessAttempt, sandbox: Any, path: str, limit: int
) -> bytes | None:
    """The archive packed at `path`, or None when it streams past `limit` bytes.

    The guest writes what is packed, so the archive can be larger than any size checked
    when it was packed. Reading it again stops at the same limit, so each caller ends as
    it does for an archive too large to use."""
    try:
        return read_archive_bytes(sandbox, path, limit, timeout=300)
    except SandboxFileTooLargeError:
        logger.warning(
            "hosted archive over its read limit attempt=%s path=%s limit=%s",
            attempt.id,
            path,
            limit,
        )
        return None


def _read_verified(sandbox: Any, path: str) -> dict[str, Any] | None:
    """The adaptation control process's record at `path`, or None when it left none (a failed
    adaptation, or an image that does not write one): the platform then accepts no binding from
    that sandbox. A read the provider failed is raised, to be tried again: it says nothing of
    what was verified."""
    try:
        body = capped_file_head(
            sandbox, path, _PROVIDER_POLL_TIMEOUT_SECONDS, _GUEST_RECORD_MAX_BYTES
        )
        document = json.loads(body) if body is not None else None
    except (SandboxNotFoundError, SandboxFileNotFoundError, FileNotFoundError):
        return None
    except (TypeError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _alk_source_overlay() -> bytes | None:
    """The ALK source a development chat sandbox runs instead of its image's, when configured."""
    root = str(getattr(settings, "ALK_HOSTED_SOURCE_OVERLAY", "") or "").strip()
    if not root or not Path(root, "fi").is_dir():
        return None
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        archive.add(
            Path(root, "fi"),
            arcname="fi",
            filter=lambda member: None if "__pycache__" in member.name else member,
        )
    return stream.getvalue()


def _chat_idle_seconds() -> int:
    return max(300, int(getattr(settings, "ALK_HOSTED_CHAT_TTL_SECONDS", 1800)))


def _execution_ttl_seconds(
    runtime: Mapping[str, Any], provider_name: str | None = None
) -> int:
    runtime_seconds = int(runtime["max_duration_seconds"])
    if provider_name == "e2b":
        max_ttl_seconds = int(getattr(settings, "ALK_E2B_MAX_TTL_SECONDS", 0))
        if max_ttl_seconds > 0 and runtime_seconds <= max_ttl_seconds:
            return max_ttl_seconds
        return runtime_seconds + 120
    authoring_seconds = max(
        0,
        int(
            getattr(
                settings,
                "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS",
                3600,
            )
        ),
    )
    return max(
        int(getattr(settings, "ALK_HOSTED_SANDBOX_TTL_SECONDS", 7200)),
        authoring_seconds + runtime_seconds + 120,
    )


_BACKGROUND_SOUNDS = (
    Path(__file__).resolve().parents[1] / "data" / "background_sounds.json"
)


def _background_noise_catalogue() -> str:
    """The platform's hosted ambience clips as inline JSON the harness can choose from."""
    try:
        sounds = json.loads(_BACKGROUND_SOUNDS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    clips = [
        {"environment": sound.get("environment", ""), "url": sound["url"]}
        for sound in sounds
        if isinstance(sound, dict) and sound.get("url")
    ]
    return json.dumps(clips, separators=(",", ":")) if clips else ""


def _noise_catalogue_setting() -> str:
    """The catalogue a hosted run is given: the deployment's, inlined when it is a file, else ours."""
    configured = str(os.environ.get("ALK_BACKGROUND_NOISE_CATALOG") or "").strip()
    if configured and not configured.startswith("["):
        try:
            configured = Path(configured).read_text(encoding="utf-8").strip()
        except OSError:
            configured = ""
    return configured or _background_noise_catalogue()


def _sandbox_collector_url() -> str:
    """The collector address a sandbox can reach, as configured; empty when none is."""
    explicit = str(os.environ.get("ALK_HOSTED_FI_BASE_URL") or "").strip()
    if explicit:
        return explicit
    # The harness callback URL is already required to be sandbox-reachable. It is a
    # safer fallback than FI_BASE_URL, which commonly names an internal Compose/K8s
    # service (for example ``http://backend:80``) that cannot resolve from E2B.
    raw_public = str(os.environ.get("HARNESS_PUBLIC_BASE_URL") or "").strip()
    if raw_public:
        from simulate.services.hosted_harness_ingress import public_base_url

        return public_base_url(raw=raw_public)
    return str(os.environ.get("FI_BASE_URL") or "").strip()


def _harness_observability_url() -> str:
    """Self-tracing collector URL for the harness controller only, decoupled from simulation export."""
    return (
        str(os.environ.get("HARNESS_OBSERVABILITY_URL") or "").strip()
        or _sandbox_collector_url()
    )


def platform_model_gateway(for_sandbox: bool = False) -> tuple[str, str]:
    """The sandbox-reachable AgentCC URL and the platform-owned gateway key.

    ``for_sandbox``: requires ``AGENTCC_HARNESS_API_KEY`` to be configured, never
    falling back to the platform-wide ``AGENTCC_INTERNAL_API_KEY``. Sandbox launches
    attempt to replace this shared harness key with a per-run scoped ephemeral gateway
    key (falling back to a per-run ``reading_model_credentials`` token on non-calling
    paths, or failing closed with HTTP 503 on calling paths when per-run keys are
    required: ``AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY``, which defaults to on for
    Future AGI Cloud and off for self-hosted installs).
    """
    url = str(
        os.environ.get("ALK_HOSTED_AGENTCC_BASE_URL")
        or os.environ.get("AGENTCC_BASE_URL")
        or ""
    ).strip()
    harness_key = str(os.environ.get("AGENTCC_HARNESS_API_KEY") or "").strip()
    if for_sandbox:
        key = harness_key
    else:
        key = (
            harness_key or str(os.environ.get("AGENTCC_INTERNAL_API_KEY") or "").strip()
        )
    if for_sandbox and url and not key:
        raise HostedHarnessError(
            "agentcc_not_configured",
            "sandbox runs need AGENTCC_HARNESS_API_KEY, a key scoped to the harness's models",
            status_code=503,
        )
    if not (url and key):
        raise HostedHarnessError(
            "agentcc_not_configured",
            "hosted runs reach every model through AgentCC; configure a sandbox-reachable "
            "AgentCC URL and a platform-owned harness or internal API key",
            status_code=503,
        )
    return url.rstrip("/"), key


def simulator_settings() -> dict[str, str]:
    """The simulated caller's model and speech settings from deployment configuration, as the
    sandbox receives them. Release runs freeze exactly this at submission (contract §2.5), so a
    run dispatched or retried later behaves as it did when submitted."""
    provider = str(os.environ.get("SIMULATOR_LLM_PROVIDER") or "vertex").strip()
    # Gateway model names carry the serving provider: a bare Gemini name is the Gemini API.
    model = str(
        os.environ.get("SIMULATOR_LLM_MODEL") or "vertex_ai/gemini-3.8-flash"
    ).strip()
    values = {"SIMULATOR_LLM_PROVIDER": provider, "SIMULATOR_LLM_MODEL": model}
    # Models the simulated caller tries in turn when the chosen one fails.
    fallbacks = [
        one.strip()
        for one in str(os.environ.get("SIMULATOR_LLM_FALLBACK_MODELS") or "").split(",")
        if one.strip()
    ]
    if fallbacks:
        values["SIMULATOR_LLM_FALLBACK_MODELS"] = ",".join(fallbacks)
    for name in (
        # Unset keeps ALK's per-model least deliberation; set it to go lower where a model
        # allows (e.g. "minimal" on gemini-3.5-flash-lite, which gemini-3.7-flash refuses).
        "SIMULATOR_LLM_THINKING",
        "SIMULATOR_STT_MODEL",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_MODEL",
        "SIMULATOR_TTS_PROVIDER",
        "SIMULATOR_TTS_VOICE",
    ):
        value = str(os.environ.get(name) or "").strip()
        if value:
            values[name] = value
    return values


# The harness's own settings, sent from the platform's environment to the guest: in the simulator material, and to every
# command that builds, certifies or proves in the sandbox.
ALK_GUEST_SETTINGS = (
    # Off has to travel: decided here, enforced inside the sandbox.
    "ALK_VOICEMAIL_SCENARIOS",
    "ALK_HARNESS_WORKERS_AT_ONCE",
    # Runtime instances in the one sandbox for validation and proving (a ceiling; its own limits decide), the
    # offline pass's budget, and the time and rounds a build hands held cases back to the writer.
    "ALK_VALIDATION_INSTANCES",
    "ALK_PROVE_SUITE_SECONDS",
    "ALK_HELD_CASE_REPAIR_SECONDS",
    "ALK_HELD_CASE_ROUNDS",
    # The guest waits this long for the build; unset, it falls back to its own default.
    "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS",
)


def _sandbox_model_allowlist(
    simulator_env: Mapping[str, str],
    extra_models: Iterable[str] = (),
) -> list[str]:
    fallback_models = [
        one.strip()
        for one in str(simulator_env.get("SIMULATOR_LLM_FALLBACK_MODELS") or "").split(
            ","
        )
        if one.strip()
    ]
    return [
        str(simulator_env.get("SIMULATOR_LLM_MODEL") or "").strip(),
        str(simulator_env.get("ALK_HARNESS_MODEL") or "").strip(),
        str(os.environ.get("ALK_HOSTED_AGENTCC_MODEL") or "").strip(),
        *fallback_models,
        *extra_models,
    ]


def _mint_ephemeral_sandbox_key(
    simulator_env: dict[str, str],
    *,
    run_id: str | None = None,
    organization_id: Any = None,
    workspace_id: Any = None,
    ttl_seconds: int | None = None,
    extra_models: Iterable[str] = (),
) -> tuple[dict[str, str], str | None]:
    """Mint a per-run short-lived scoped key and return ``(updated_env, key_id)``."""
    if not run_id:
        return simulator_env, None
    from simulate.services.sandbox_ephemeral_key import issue_platform_sandbox_key

    models = _sandbox_model_allowlist(simulator_env, extra_models)
    ephemeral = issue_platform_sandbox_key(
        run_id=str(run_id),
        models=models,
        customer_organization_id=organization_id,
        customer_workspace_id=workspace_id,
        ttl_seconds=ttl_seconds,
    )
    if ephemeral is None:
        return simulator_env, None
    updated = dict(simulator_env)
    updated["AGENTCC_API_KEY"] = ephemeral.api_key
    updated["ALK_CLAUDE_GATEWAY_API_KEY"] = ephemeral.api_key
    return updated, ephemeral.key_id


def _require_ephemeral_sandbox_key(
    simulator_env: dict[str, str],
    *,
    run_id: str,
    ttl_seconds: int | None,
    organization_id: Any = None,
    workspace_id: Any = None,
    extra_models: Iterable[str] = (),
) -> tuple[dict[str, str], str | None]:
    """Mint a per-run ephemeral gateway key for a launch sandbox, or fail closed when required.

    Calls ``_mint_ephemeral_sandbox_key`` whenever ``simulator_env`` carries a
    gateway key. When issuance returns ``None``, fails closed with HTTP 503
    (``sandbox_ephemeral_key_unavailable``) only if per-run keys are required
    (``_ephemeral_keys_required``: on by default for Future AGI Cloud); otherwise
    keeps the configured ``AGENTCC_HARNESS_API_KEY`` fallback in ``simulator_env``.
    """
    has_gateway_key = bool(
        str(simulator_env.get("AGENTCC_API_KEY") or "").strip()
        or str(simulator_env.get("ALK_CLAUDE_GATEWAY_API_KEY") or "").strip()
    )
    if not has_gateway_key:
        return simulator_env, None
    updated, minted_key_id = _mint_ephemeral_sandbox_key(
        simulator_env,
        run_id=run_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        ttl_seconds=ttl_seconds,
        extra_models=extra_models,
    )
    if minted_key_id is not None:
        return updated, minted_key_id

    from simulate.services.sandbox_ephemeral_key import _ephemeral_keys_required

    if _ephemeral_keys_required():
        raise HostedHarnessError(
            "sandbox_ephemeral_key_unavailable",
            "sandbox runs require a per-run ephemeral gateway key; refusing to inject the shared harness key",
            status_code=503,
            retryable=True,
        )
    return simulator_env, None


def _require_scoped_model_sandbox_env(
    simulator_env: dict[str, str],
    *,
    run_id: str,
    ttl_seconds: int | None,
    organization_id: Any,
    workspace_id: Any = None,
    extra_models: Iterable[str] = (),
    endpoint_base_url: str | None = None,
) -> tuple[dict[str, str], str | None, str | None]:
    """Ensure a reading, authoring, reviewed-build, or chat sandbox never receives
    the shared platform harness gateway key.

    Tries ``_mint_ephemeral_sandbox_key`` first (issuing a platform-owned
    per-run key with customer organization/workspace attribution); if that
    returns ``None`` (for example when gateway admin credentials or the
    platform org are unavailable or key issuance fails), switches the sandbox
    to a per-run, org-scoped, spend-capped ``reading_model_credentials`` token.
    If that token cannot be minted either, raises ``HostedHarnessError`` (503)
    so the shared gateway key is never injected.
    """
    has_gateway_key = bool(
        str(simulator_env.get("AGENTCC_API_KEY") or "").strip()
        or str(simulator_env.get("ALK_CLAUDE_GATEWAY_API_KEY") or "").strip()
    )
    if not has_gateway_key:
        return simulator_env, None, None
    updated, minted_key_id = _mint_ephemeral_sandbox_key(
        simulator_env,
        run_id=run_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        ttl_seconds=ttl_seconds,
        extra_models=extra_models,
    )
    if minted_key_id is not None:
        return updated, minted_key_id, None

    from simulate.services import reading_model_credentials

    run_seconds = int(ttl_seconds or 3600)
    replaced, reading_token = reading_model_credentials.sandbox_model_material(
        simulator_env,
        organization_id=organization_id,
        run_seconds=run_seconds,
        label=str(run_id),
        models=_sandbox_model_allowlist(simulator_env, extra_models),
        base_url=endpoint_base_url,
    )
    reading_model_credentials.remember_run_token(
        str(run_id), reading_token, run_seconds
    )
    return replaced, None, reading_token


def _revoke_sandbox_credentials(
    run_id: str,
    *,
    key_id: str | None = None,
    reading_token: str | None = None,
) -> None:
    """Revoke any per-run ephemeral gateway key or reading-model token for ``run_id``."""
    from simulate.services import reading_model_credentials
    from simulate.services.sandbox_ephemeral_key import revoke_ephemeral_sandbox_key

    revoke_ephemeral_sandbox_key(run_id, key_id=key_id)
    reading_model_credentials.revoke_run_token(run_id, expected_token=reading_token)


def _with_allowed_domain(
    spec: SandboxLaunchSpec, host: str | None
) -> SandboxLaunchSpec:
    if not host or host in spec.allowed_domains:
        return spec
    return dataclasses.replace(
        spec, allowed_domains=tuple(sorted({*spec.allowed_domains, host}))
    )


def _with_ephemeral_sandbox_key(
    simulator_env: dict[str, str],
    *,
    run_id: str | None = None,
    organization_id: Any = None,
    workspace_id: Any = None,
    ttl_seconds: int | None = None,
    extra_models: Iterable[str] = (),
) -> dict[str, str]:
    """Replace the shared harness gateway key with a per-run short-lived scoped key."""
    updated, _key_id = _mint_ephemeral_sandbox_key(
        simulator_env,
        run_id=run_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        ttl_seconds=ttl_seconds,
        extra_models=extra_models,
    )
    return updated


def _platform_simulator_material(
    *,
    run_id: str | None = None,
    organization_id: Any = None,
    workspace_id: Any = None,
    ttl_seconds: int | None = None,
    extra_models: Iterable[str] = (),
) -> dict[str, str]:
    """Return control-process-only simulator config.

    These values come from platform deployment configuration, never the customer request.  The
    returned map is uploaded on its own channel and consumed by ALK's hosted entrypoint; it is not
    added to ``secrets.json`` and therefore cannot acquire the ``target_provider`` purpose or be
    injected into an untrusted agent process.

    Every model and speech call in a hosted run (harness, simulated caller, judge) goes through
    AgentCC on its key, so no vendor's credential is placed in a sandbox. AgentCC relays speech
    for Deepgram and Cartesia only, which is why no other speech provider is accepted.

    The map holds what every hosted sandbox may receive. Platform telephony is per
    job: a launch adds :func:`sandbox_phone_telephony` for the job it runs only, and
    only when its steps may place a call.
    """
    settings = simulator_settings()
    model = settings["SIMULATOR_LLM_MODEL"]
    backend = str(os.environ.get("ALK_HARNESS") or "claude").strip()
    agentcc_url, agentcc_key = platform_model_gateway(for_sandbox=True)
    agentcc_model = str(
        os.environ.get("ALK_HOSTED_AGENTCC_MODEL") or "vertex_ai/gemini-3.7-flash"
    ).strip()
    unsupported_speech = sorted(
        {
            str(os.environ.get(name) or "").strip().lower()
            for name in ("SIMULATOR_STT_PROVIDER", "SIMULATOR_TTS_PROVIDER")
        }
        - {"", "deepgram", "cartesia"}
    )
    if unsupported_speech:
        raise HostedHarnessError(
            "simulator_speech_provider_unsupported",
            "hosted runs speak through deepgram or cartesia, not "
            + ", ".join(unsupported_speech),
            status_code=503,
        )

    default_authoring_model = (
        model
        if backend.lower()
        in {"gemini", "vertex-gemini", "vertex_gemini", "vertexai-gemini"}
        else agentcc_model
    )
    authoring_model = str(
        os.environ.get("ALK_HARNESS_MODEL") or default_authoring_model
    ).strip()
    if run_id:
        from simulate.services.sandbox_ephemeral_key import (
            issue_platform_sandbox_key,
        )

        fallback_models = [
            one.strip()
            for one in str(settings.get("SIMULATOR_LLM_FALLBACK_MODELS") or "").split(
                ","
            )
            if one.strip()
        ]
        ephemeral = issue_platform_sandbox_key(
            run_id=str(run_id),
            models=[
                model,
                authoring_model,
                agentcc_model,
                *fallback_models,
                *extra_models,
            ],
            customer_organization_id=organization_id,
            customer_workspace_id=workspace_id,
            ttl_seconds=ttl_seconds,
        )
        if ephemeral is not None:
            agentcc_key = ephemeral.api_key
    values = {
        "ALK_HARNESS": backend,
        "ALK_HARNESS_MODEL": authoring_model,
        # Explicit "0": Claude Code treats an empty value as set.
        "CLAUDE_CODE_USE_VERTEX": "0",
        **settings,
        "ALK_CLAUDE_GATEWAY_URL": agentcc_url.rstrip("/"),
        "ALK_CLAUDE_GATEWAY_API_KEY": agentcc_key,
        "AGENTCC_BASE_URL": agentcc_url.rstrip("/"),
        "AGENTCC_API_KEY": agentcc_key,
    }
    # Send only the credentials each job needs. The platform's Observe keys are not
    # among them: a hosted run grades through AgentCC and the platform, so nothing in
    # it uses them.
    observability_project = (
        str(os.environ.get("HARNESS_OBSERVABILITY_PROJECT") or "").strip()
        or str(os.environ.get("FI_HARNESS_PROJECT") or "").strip()
    )
    if observability_project:
        values["HARNESS_OBSERVABILITY_PROJECT"] = observability_project
    for name in (
        # The caller's surroundings. Without these a hosted call is always heard in the clear,
        # whatever the scenario asked for, because the simulator reads them from its environment.
        "ALK_BACKGROUND_NOISE",
        "HARNESS_BACKGROUND_NOISE_VOLUME",
        "HARNESS_CALLER_BARGE_IN_RATE",
        *ALK_GUEST_SETTINGS,
    ):
        value = str(os.environ.get(name) or "").strip()
        if value:
            values[name] = value
    # Self-tracing stays off for hosted runs: it would need the Observe keys, which no
    # sandbox receives. It returns when the collector accepts a credential scoped to one
    # run. Sent explicitly, so the guest never falls back to a default of its own.
    values["HARNESS_OBSERVABILITY"] = "off"
    catalogue = _noise_catalogue_setting()
    if catalogue:
        values["ALK_BACKGROUND_NOISE_CATALOG"] = catalogue
    # Keep harness self-tracing endpoint under HARNESS_OBSERVABILITY_URL so FI_BASE_URL stays the customer's.
    observability_url = _harness_observability_url()
    if observability_url:
        values["HARNESS_OBSERVABILITY_URL"] = observability_url
    return values


def _scenario_delta(instruction: str) -> int | None:
    number_words = {
        "one": 1,
        "two": 2,
        "three": 3,
        "four": 4,
        "five": 5,
        "six": 6,
        "seven": 7,
        "eight": 8,
        "nine": 9,
        "ten": 10,
    }
    match = re.search(
        r"\b(?:add|create|generate|write)\s+"
        r"(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:more\s+)?scenarios?\b",
        instruction,
        re.IGNORECASE,
    )
    if match is None:
        return None
    value = match.group(1).lower()
    return min(100, int(value) if value.isdigit() else number_words[value])


def _adjustment_stage(instruction: str, current_stage: str) -> str:
    lowered = instruction.lower()
    if any(word in lowered for word in ("scenario", "persona", "test case")):
        return "scenarios"
    if any(
        word in lowered
        for word in ("environment", "database", "service", "seed", "test data")
    ):
        return "environment"
    if any(word in lowered for word in ("contract", "tool", "capability")):
        return "understand"
    return {
        "understanding_agent": "understand",
        "generating_environment": "environment",
        "building_environment": "environment",
        "validating_environment": "environment",
        "generating_scenarios": "scenarios",
        "validating_scenarios": "scenarios",
    }.get(current_stage, "scenarios")


def _scenarios_cli_command(*, name: str, count: int, guidance: list[str]) -> str:
    """A non-interactive invocation of the harness's own scenario CLI against the reused
    ``/work/authoring``: reach exactly ``count`` scenarios, preserving existing ones, steered
    by ``guidance``. Uses the harness's public CLI contract (``alk-harness scenarios``) rather
    than importing its internals, matching how every other stage is launched in the sandbox.
    """
    parts = [
        "python -m fi.alk.harness.cli scenarios",
        f"--name {shlex.quote(str(name) or 'agent')}",
        "--out /work/authoring",
        f"--count {int(count)}",
        "--once",
    ]
    for item in guidance:
        text = str(item).strip()
        if text:
            parts.append(f"--guidance {shlex.quote(text)}")
    return " ".join(parts)


def _hosted_scenario_repair_command(*, name: str, expected: int, actual: int) -> str:
    """Non-interactive scenario-only repair: reach the exact ``expected`` count, preserving
    existing coverage, so Bundle V2's exact-cardinality gate is satisfied without a privileged
    in-sandbox updater."""
    delta = expected - actual
    if delta > 0:
        instruction = (
            f"Exactly {expected} scenarios are required, but {actual} are saved. "
            f"Add exactly {delta} distinct validated scenario(s) and preserve the existing ones."
        )
    else:
        instruction = (
            f"Exactly {expected} scenarios are required, but {actual} are saved. "
            f"Remove exactly {-delta} excess scenario(s), preserving the strongest coverage."
        )
    return _scenarios_cli_command(
        name=name,
        count=expected,
        guidance=[instruction],
    )


_SCENARIO_EXTEND_REPAIR_PASSES = 2


def _hosted_scenario_extend_command(
    *, name: str, target_count: int, guidance: list[str]
) -> str:
    """Chat-driven 'add N scenarios': re-run scenario generation against the reused world to
    reach ``target_count`` total, preserving existing scenarios, steered by the caller's
    natural-language guidance. The harness CLI owns the preserve/represent semantics.

    A single ``--once`` pass may stop short of the target, and Bundle V2's exact-cardinality
    gate then refuses the run. Mirror the fresh-authoring repair loop in-sandbox: after the
    guided pass, re-run the CLI up to ``_SCENARIO_EXTEND_REPAIR_PASSES`` times while the
    on-disk scenario count is still below the target. Progress accumulates in
    ``/work/authoring`` between passes, which a platform-level relaunch (fresh sandbox, original
    archive) could never do.
    """
    target = int(target_count)
    extend = _scenarios_cli_command(name=name, count=target, guidance=guidance)
    repair = _scenarios_cli_command(
        name=name,
        count=target,
        guidance=[
            f"Exactly {target} scenarios are required in total. Preserve every existing "
            f"scenario exactly and add only new distinct validated scenarios until exactly "
            f"{target} are saved."
        ],
    )
    passes = " ".join(str(i) for i in range(1, _SCENARIO_EXTEND_REPAIR_PASSES + 1))
    return (
        f"{extend}; for _ in {passes}; do "
        f'[ "$({_SCENARIO_DIRECTORY_COUNT_COMMAND})" -ge {target} ] && break; '
        f"{repair}; done"
    )


def _extend_command_for(job: HostedHarnessJob, payload: dict) -> str | None:
    """Return the reused-authoring scenario-extension CLI command when the job carries a
    pending chat-driven 'add scenarios' request (a target count), else None for a normal run.
    Guidance is optional — the count alone drives the add; guidance only steers the new ones.
    """
    extend = (payload.get("metadata") or {}).get("scenario_extend")
    if not extend:
        return None
    target_count = extend.get("target_count")
    if not target_count:
        return None
    guidance = [
        str(item) for item in (extend.get("guidance") or []) if str(item).strip()
    ]
    name = str(
        (payload.get("metadata") or {}).get("agent_name")
        or payload.get("name")
        or "agent"
    )
    return _hosted_scenario_extend_command(
        name=name,
        target_count=int(target_count),
        guidance=guidance,
    )


class GitHubAppTokenProvider:
    @classmethod
    def from_settings(cls) -> GitHubAppTokenProvider:
        return cls()

    @contextmanager
    def credential(self, installation_id: str):
        try:
            with installation_credential(installation_id) as token:
                yield token
        except GitHubAppError as exc:
            raise HostedHarnessError(
                exc.code,
                exc.message,
                status_code=exc.status_code,
                retryable=exc.retryable,
            ) from exc


# Manifests, code, config and data files are read; README and docs are not.
# ``_connectors_in`` decides which signal counts in which kind of file.
_SOURCE_SCAN_SUFFIXES = (
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".tsx",
    ".json",
    ".toml",
    ".txt",
    ".lock",
    ".yaml",
    ".yml",
    ".cfg",
    ".env.example",
)
_SOURCE_SCAN_NAMES = {"dockerfile", "pipfile", "package.json", "pyproject.toml"}
_SOURCE_SCAN_SKIP_DIRS = (
    "/node_modules/",
    "/.git/",
    "/.venv/",
    "/venv/",
    "/dist/",
    "/build/",
    "/.next/",
    "/.nuxt/",
    "/__pycache__/",
    "/target/",
    "/.tox/",
    "/.pytest_cache/",
    "/.mypy_cache/",
    "/.ruff_cache/",
    "/site-packages/",
    "/tests/",
    "/test/",
    "/__tests__/",
    "/vendor/",
)
_SOURCE_SCAN_MAX_FILE_BYTES = PREBUILD_MAX_FILE_BYTES
_SOURCE_SCAN_MAX_FILES = PREBUILD_MAX_FILES


class _ConnectorSignature(NamedTuple):
    package: re.Pattern[str]
    js_import: re.Pattern[str]
    modules: frozenset[str]
    runtime: re.Pattern[str]


def _connector_signature(
    *, names: str, prefixes: str = "", modules: set[str], host: str, env: str
) -> _ConnectorSignature:
    """A provider's real footprint: an SDK dependency (an exact package name, or a
    package prefix such as an npm scope), an import of it, its API host or an env name
    with its prefix. Each pattern is anchored on a literal or a line start, so a long
    token scans in linear time."""
    either = f"|{prefixes}" if prefixes else ""
    return _ConnectorSignature(
        # A dependency entry starts a line or follows a quote or a lock-file path slash,
        # and an exact name ends at a version, an extra, a quote, a colon or the line end.
        package=re.compile(
            rf"(?:^[ \t-]*|[\"'/])(?:(?:{names})(?=[ \t]*(?:[=<>~!;:,\[@\"']|$)){either})",
            re.MULTILINE | re.IGNORECASE,
        ),
        js_import=re.compile(
            rf"(?:\bfrom\s*|\bimport\s*(?:\(\s*)?|\brequire\s*\(\s*)[\"']"
            rf"(?:(?:{names})[\"'/]{either})"
        ),
        modules=frozenset(modules),
        runtime=re.compile(rf"{host}|(?<![A-Za-z0-9]){env}_[A-Z]"),
    )


_CONNECTOR_SIGNATURES = {
    "livekit": _connector_signature(
        names=r"livekit|livekit[-_.](?:agents|api|protocol)"
        r"|livekit-server-sdk|livekit-client",
        prefixes=r"@livekit/|livekit[-_.]plugins[-_.]",
        modules={"livekit"},
        host=r"\.livekit\.cloud\b",
        env="LIVEKIT",
    ),
    "vapi": _connector_signature(
        names=r"vapi[-_.]server[-_.]sdk|vapi[-_.]python",
        prefixes="@vapi-ai/",
        modules={"vapi", "vapi_python"},
        host=r"(?<![\w.-])api\.vapi\.ai\b",
        env="VAPI",
    ),
    "retell": _connector_signature(
        names=r"retell[-_.]sdk|retell-client-js-sdk",
        modules={"retell"},
        host=r"(?<![\w.-])api\.retellai\.com\b",
        env="RETELL",
    ),
}
# A Vapi assistant config kept as JSON: a ``firstMessage`` key beside a ``voice`` or
# ``transcriber`` key, as in Vapi's CreateAssistantDTO.
_VAPI_ASSISTANT_KEYS = (
    re.compile(r'"firstMessage"\s*:'),
    re.compile(r'"(?:voice|transcriber)"\s*:'),
)
_MANIFEST_NAMES = {"package.json", "pyproject.toml", "pipfile"}


def _is_manifest(name: str) -> bool:
    return name in _MANIFEST_NAMES or (
        name.startswith("requirements") and name.endswith(".txt")
    )


def _python_imports(text: str) -> set[str]:
    """Top-level modules a Python file imports; none when it doesn't parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.add(node.module.split(".")[0])
    return modules


def _connectors_in(name: str, text: str) -> set[str]:
    """Connectors one file shows. Packages count in manifests, imports in code,
    the host and env names in code and config, and in any other .json only a
    Vapi assistant config. Other .txt files are data and never count."""
    signatures = _CONNECTOR_SIGNATURES.items()
    if _is_manifest(name):
        return {connector for connector, sig in signatures if sig.package.search(text)}
    if name.endswith(".json"):
        is_assistant = all(key.search(text) for key in _VAPI_ASSISTANT_KEYS)
        return {"vapi"} if is_assistant else set()
    if name.endswith(".txt"):
        return set()
    code = _code_only(name, text)
    found = {connector for connector, sig in signatures if sig.runtime.search(code)}
    if name.endswith(".py"):
        imported = _python_imports(text)
        found |= {connector for connector, sig in signatures if sig.modules & imported}
    elif name.endswith(_SCRIPT_SUFFIXES):
        found |= {
            connector for connector, sig in signatures if sig.js_import.search(code)
        }
    return found


def _hard_env_reads(name_pattern: str) -> tuple[re.Pattern[str], ...]:
    """Env-var reads that raise when unset (Python ``os.environ["X"]``)."""
    return (re.compile(r"""\benviron\s*\[\s*["']""" + name_pattern + r"""["']"""),)


def _nullable_js_env_reads(name_pattern: str) -> tuple[re.Pattern[str], ...]:
    """JS/TS ``process.env`` reads (return ``undefined`` when unset)."""
    return (
        re.compile(r"""\bprocess\.env\.""" + name_pattern + r"\b"),
        re.compile(r"""\bprocess\.env\[\s*["'`]""" + name_pattern + r"""["'`]\s*\]"""),
    )


def _strict_env_reads(name_pattern: str) -> tuple[re.Pattern[str], ...]:
    """Strict env-var read patterns shared by ADC and API-key scans.

    Matches Python ``os.environ["X"]`` (not nullable ``environ.get``/``getenv``) and
    JS/TS ``process.env.X`` / ``process.env["X"]`` (deliberately treated as required
    even though JS ``process.env`` returns ``undefined``).
    """
    return (*_hard_env_reads(name_pattern), *_nullable_js_env_reads(name_pattern))


_VERTEX_FLAG_RE = re.compile(
    r"""\bGOOGLE_GENAI_USE_(?:VERTEXAI|ENTERPRISE)["']?\s*[=:]\s*["']?(?:1|true|yes)\b"""
    r"""|\bvertexai\s*[=:]\s*true\b""",
    re.IGNORECASE,
)


# Strong signals that the submitted agent expects Google Application Default
# Credentials inside its own process.  Merely importing a Google SDK or mentioning
# GOOGLE_APPLICATION_CREDENTIALS in a nullable read / provider catalog is not
# enough: many agents support multiple providers or both API-key and Vertex modes.
# These signatures intentionally match a strict code read, an explicit ADC
# constructor/call, or an explicit Vertex switch.
_VERTEX_ADC_SIGNATURES = (
    *_strict_env_reads("GOOGLE_APPLICATION_CREDENTIALS"),
    re.compile(
        r"GOOGLE_GENAI_USE_VERTEXAI\s*[=:]\s*['\"]?(?:1|true|yes)", re.IGNORECASE
    ),
    re.compile(r"google\.auth\.default\s*\(", re.IGNORECASE),
    re.compile(r"from_service_account_file\s*\(", re.IGNORECASE),
    # Any constructor switched to Vertex: genai.Client(vertexai=True), LiveKit's
    # google.LLM(vertexai=True), langchain's ChatGoogleGenerativeAI(vertexai=True).
    re.compile(r"\bvertexai\s*=\s*True\b"),
    _VERTEX_FLAG_RE,
)

# Config-file declarations (.env.example, YAML, Dockerfile, JSON/TOML/cfg) — never
# matched on Python/JS/TS source files, .txt data, or lockfiles where string literals
# may be optional provider catalogs. Use [ \t] (not \s) so a bare name in a YAML/JSON
# list cannot match across a newline, and require a same-line non-null scalar after ":".
_ADC_DECLARATION = re.compile(
    r"""(?mi)^[ \t]*(?:"""
    r"""ENV[ \t]+GOOGLE_APPLICATION_CREDENTIALS(?:[ \t]*=|[ \t]+\S)"""
    r"""|(?:export[ \t]+|-[ \t]+)?["']?GOOGLE_APPLICATION_CREDENTIALS["']?[ \t]*(?:=|:[ \t]*(?!null\b|~(?![/\w])|[{\[])\S)"""
    r""")"""
)

TARGET_GOOGLE_ADC_ALIAS = "GOOGLE_APPLICATION_CREDENTIALS_JSON"


def _in_agent_reach(member_name: str, subfolder: str | None) -> bool:
    folder = (subfolder or "").strip("/")
    if not folder:
        return True
    path = member_name.removeprefix("./").removeprefix("source/")
    if path.startswith(f"{folder}/"):
        return True
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    parts = folder.split("/")
    return parent in {"/".join(parts[:depth]) for depth in range(len(parts))}


def _relative_source_path(member_name: str) -> str:
    """Normalize a tar member name to a repo-relative POSIX path without leading
    ``/``, ``./``, or the acquirer's ``source/`` prefix. Returns ``""`` for
    unsafe traversal paths containing ``..``."""
    raw = member_name.replace("\\", "/").lstrip("/")
    while raw.startswith("./"):
        raw = raw[2:]
    if raw == "source":
        return ""
    if raw.startswith("source/"):
        raw = raw[len("source/") :]
    parts = [part for part in raw.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        return ""
    return "/".join(parts)


def _source_texts(
    archive: bytes,
    subfolder: str | None,
    *,
    relative: bool = False,
    extra_suffixes: tuple[str, ...] = (),
    extra_names: AbstractSet[str] = frozenset(),
    member_observer: Callable[[str, int], None] | None = None,
    max_elapsed_seconds: float | None = None,
    max_total_bytes: int | None = None,
    truncated_out: list[bool] | None = None,
    skip_name: Callable[[str], bool] | None = None,
    include_name: Callable[[str], bool] | None = None,
) -> Iterator[tuple[str, str]]:
    suffixes = (
        (*_SOURCE_SCAN_SUFFIXES, *extra_suffixes)
        if extra_suffixes
        else _SOURCE_SCAN_SUFFIXES
    )
    names = _SOURCE_SCAN_NAMES | extra_names if extra_names else _SOURCE_SCAN_NAMES
    deadline = (
        time.monotonic() + max_elapsed_seconds
        if max_elapsed_seconds is not None
        else None
    )
    folder = (subfolder or "").strip("/")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        scanned = 0
        total_bytes = 0
        for member in tar:
            if deadline is not None and time.monotonic() >= deadline:
                if truncated_out is not None:
                    truncated_out.append(True)
                return
            if not member.isfile():
                continue
            rel = member.name.removeprefix("./").removeprefix("source/")
            if folder:
                if rel.startswith(f"{folder}/"):
                    below = "/" + rel[len(folder) + 1 :].lower()
                    if any(skip in below for skip in _SOURCE_SCAN_SKIP_DIRS):
                        continue
            elif any(skip in ("/" + rel.lower()) for skip in _SOURCE_SCAN_SKIP_DIRS):
                continue
            path = "/" + member.name.lower()
            rel_path = _relative_source_path(member.name)
            if not rel_path:
                continue
            if member_observer is not None:
                member_observer(rel_path, member.size)
            if member.size > _SOURCE_SCAN_MAX_FILE_BYTES:
                continue
            if not _in_agent_reach(member.name, subfolder):
                continue
            name = path.rsplit("/", 1)[-1]
            if (
                name not in names
                and not name.endswith(suffixes)
                and not (include_name is not None and include_name(name))
            ):
                continue
            if skip_name is not None and skip_name(name):
                continue
            if scanned >= _SOURCE_SCAN_MAX_FILES or (
                max_total_bytes is not None and total_bytes >= max_total_bytes
            ):
                if truncated_out is not None:
                    truncated_out.append(True)
                return
            remaining = (
                max_total_bytes - total_bytes if max_total_bytes is not None else None
            )
            if remaining is not None and member.size > remaining:
                if truncated_out is not None:
                    truncated_out.append(True)
                return
            handle = tar.extractfile(member)
            if handle is None:
                continue
            raw = handle.read()
            if len(raw) > _SOURCE_SCAN_MAX_FILE_BYTES:
                continue
            if remaining is not None and len(raw) > remaining:
                if truncated_out is not None:
                    truncated_out.append(True)
                return
            total_bytes += len(raw)
            scanned += 1
            label = rel_path if relative else name
            yield label, raw.decode("utf-8", "ignore")


def detect_source_credentials(
    archive: bytes, *, subfolder: str | None = None
) -> tuple[list[str], list[str], int]:
    """Return voice connectors, required credential-file aliases, and files read,
    from the agent's folder and the files directly above it when ``subfolder`` is set."""
    found: set[str] = set()
    required_files: set[str] = set()
    scanned = 0
    try:
        for name, text in _source_texts(archive, subfolder):
            scanned += 1
            found |= _connectors_in(name, text)
            code = _code_only(name, text)
            if any(signature.search(code) for signature in _VERTEX_ADC_SIGNATURES) or (
                not name.endswith((".py", *_SCRIPT_SUFFIXES, ".txt", ".lock"))
                and _ADC_DECLARATION.search(code)
            ):
                required_files.add(TARGET_GOOGLE_ADC_ALIAS)
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        return [], [], scanned
    return sorted(found), sorted(required_files), scanned


_INPUT_MODALITY_CODE_EXTS: frozenset[str] = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx"}
)
_INPUT_MODALITY_DEP_FILES: frozenset[str] = frozenset(
    {"requirements.txt", "pyproject.toml", "setup.cfg", "setup.py"}
)
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_OCR_STRONG_PATTERNS: tuple[tuple[re.Pattern[str], float], ...] = (
    (re.compile(r"\bpytesseract\b", re.IGNORECASE), 3.5),
    (re.compile(r"\bpaddleocr\b|\bPaddleOCR\b"), 3.5),
    (re.compile(r"\beasyocr\b", re.IGNORECASE), 3.5),
    (re.compile(r"\bdoctr\b|\bpython-doctr\b"), 3.5),
    (re.compile(r"\bTrOCR\w*|\btrocr\b"), 3.5),
    (
        re.compile(
            r"\bDonutProcessor\b|\bdonut[-_]?base\b|\bnaver-clova-ix/donut\b",
            re.IGNORECASE,
        ),
        3.5,
    ),
    (re.compile(r"\bLayoutLM\w*|\blayoutlm\w*", re.IGNORECASE), 3.5),
    (
        re.compile(
            r"\bpdf2image\b|\bconvert_from_path\b|\bconvert_from_bytes\b"
        ),
        3.0,
    ),
    (
        re.compile(
            r"\bpymupdf\b|\b(?:import|from)\s+fitz\b|\bfitz\.open\b",
            re.IGNORECASE,
        ),
        3.0,
    ),
    (re.compile(r"\btesseract\b", re.IGNORECASE), 2.5),
    (
        re.compile(
            r"\b(?:ocr_cer|document_fields|latex_ocr_cer|multilingual_ocr)\b"
        ),
        3.0,
    ),
)
_IMAGE_INPUT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"""["']image_url["']|\bimage_url\b"""),
    re.compile(r"""["']input_image["']|\binput_image\b"""),
)
_OCR_DOMAIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\binvoices?\b", re.IGNORECASE),
    re.compile(r"\breceipts?\b", re.IGNORECASE),
    re.compile(r"\bkyc(?:_form)?\b|\bclaims?_form\b", re.IGNORECASE),
    re.compile(r"\bbank[_\s]+statements?\b", re.IGNORECASE),
    re.compile(r"\blatex\b|\bkatex\b|\bmath_ocr\b", re.IGNORECASE),
    re.compile(r"\bindic(?:_ocr|_letter)?\b|\bdevanagari\b", re.IGNORECASE),
)
_ASR_STRONG_PATTERNS: tuple[tuple[re.Pattern[str], float], ...] = (
    (
        re.compile(
            r"\b(?:openai[-_])?whisper\b|\bwhisper[-_](?:1|large|medium|small|tiny|turbo)\b",
            re.IGNORECASE,
        ),
        3.5,
    ),
    (re.compile(r"\bfaster[-_]whisper\b|\bWhisperModel\b", re.IGNORECASE), 3.5),
    (re.compile(r"\bdeepgram\b", re.IGNORECASE), 3.5),
    (re.compile(r"\bassemblyai\b", re.IGNORECASE), 3.5),
    (re.compile(r"audio/transcriptions|\baudio\.transcriptions\b"), 3.5),
    (re.compile(r"\bnemo\.collections\.asr\b"), 3.5),
    (re.compile(r"\bspeech_to_text\b|\bspeech-to-text\b", re.IGNORECASE), 3.0),
    (re.compile(r"\bgoogle\.cloud\.speech\b|\bSpeechClient\b"), 3.5),
    (re.compile(r"\basr_error_rate\b|\btranscribe_audio\b"), 3.0),
)
_VQA_STRONG_PATTERNS: tuple[tuple[re.Pattern[str], float], ...] = (
    (
        re.compile(
            r"\bvqa\b|\bvisual_qa\b|\bvisual[-_\s]question[-_\s]answering\b",
            re.IGNORECASE,
        ),
        3.5,
    ),
    (
        re.compile(
            r"\bui_grounding\b|\bgui_grounding\b|\bscreen_parse\b|\bomniparser\b",
            re.IGNORECASE,
        ),
        3.5,
    ),
    (
        re.compile(
            r"\bchart_?qa\b|\bplot_?qa\b|\bdashboard_?vqa\b|\bmcq_vqa\b",
            re.IGNORECASE,
        ),
        3.5,
    ),
)
_VQA_CHART_PATTERN = re.compile(
    r"\b(?:bar_?chart|line_?chart|pie_?chart|scatter_?plot|chart|plot|dashboard|histogram|graph)\b",
    re.IGNORECASE,
)
_VQA_QA_CONTEXT_PATTERN = re.compile(
    r"\b(?:question|answer|vlm|vision|image_url|input_image|analyze_chart|read_chart|chart_image)\b",
    re.IGNORECASE,
)
_VQA_UI_PATTERN = re.compile(
    r"\b(?:ui_grounding|gui_grounding|screen_parse|screenshot|ui_screen|click_element|bounding_box)\b",
    re.IGNORECASE,
)
_PROCEDURAL_STRONG_PATTERNS: tuple[tuple[re.Pattern[str], float, bool], ...] = (
    (
        re.compile(
            r"\bgymnasium\b|\b(?:import|from)\s+gym\b|\bgym\.Env\b|\bgym\.make\b"
        ),
        3.0,
        False,
    ),
    (re.compile(r"\bortools\b|\bcp_model\b|\bCpSolver\b"), 3.5, False),
    (re.compile(r"\bhighspy\b|\bHighs\b"), 3.5, False),
    (
        re.compile(r"\b(?:import|from)\s+pulp\b|\bpulp\.LpProblem\b"),
        3.0,
        False,
    ),
    (
        re.compile(
            r"\bportsim\b|\bberth(?:_?plan|_?task|_?solver|_?schedule)?\b",
            re.IGNORECASE,
        ),
        3.5,
        True,
    ),
    (
        re.compile(
            r"\bairops\b|\bstorm_day\b|\bairline_recovery\b", re.IGNORECASE
        ),
        3.5,
        True,
    ),
    (re.compile(r"\bwordle\b", re.IGNORECASE), 3.5, True),
    (
        re.compile(r"\bcard_arithmetic\b|\bcountdown_cards\b", re.IGNORECASE),
        3.5,
        True,
    ),
)
_DEP_STRONG_MODALITY_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    (
        "ocr_document",
        re.compile(
            r"\b(?:pytesseract|paddleocr|easyocr|python-doctr|pdf2image|pymupdf)\b",
            re.IGNORECASE,
        ),
        3.0,
    ),
    (
        "speech_asr",
        re.compile(
            r"\b(?:openai-whisper|faster[-_]whisper|deepgram-sdk|assemblyai|google-cloud-speech)\b",
            re.IGNORECASE,
        ),
        3.0,
    ),
    (
        "procedural_sim",
        re.compile(r"\b(?:ortools|highspy|gymnasium)\b", re.IGNORECASE),
        3.0,
    ),
)


def _normalize_identifier_text(text: str) -> str:
    return _CAMEL_BOUNDARY_RE.sub(r"\1 \2", text).replace("_", " ")


def detect_source_input_modality(
    archive: bytes, *, subfolder: str | None = None
) -> str | None:
    """Fast static input-modality heuristic over a source archive, mirroring ALK ``synth/detect.py``.

    Returns one of ``ocr_document``, ``speech_asr``, ``multimodal_vqa``, ``procedural_sim``
    when synthetic modality signals match, ``"text"`` when source files were scanned with no
    synthetic signals, or ``None`` if no scannable source files were found.
    """
    scores: dict[str, float] = {
        "ocr_document": 0.0,
        "speech_asr": 0.0,
        "multimodal_vqa": 0.0,
        "procedural_sim": 0.0,
    }
    code_files_scanned = 0
    try:
        for name, text in _source_texts(archive, subfolder):
            if not text.strip():
                continue
            base = Path(name).name.lower()
            ext = Path(name).suffix.lower()
            if base in _INPUT_MODALITY_DEP_FILES or (
                base.startswith("requirements") and ext == ".txt"
            ):
                for modality, pat, weight in _DEP_STRONG_MODALITY_PATTERNS:
                    if pat.search(text):
                        scores[modality] += weight
                continue
            if ext not in _INPUT_MODALITY_CODE_EXTS:
                continue
            code_files_scanned += 1
            norm_text = _normalize_identifier_text(text)

            file_ocr_hit = False
            file_vqa_hit = False
            file_has_image_input = False

            for pat, weight in _OCR_STRONG_PATTERNS:
                if pat.search(text):
                    scores["ocr_document"] += weight
                    file_ocr_hit = True

            for pat in _IMAGE_INPUT_PATTERNS:
                if pat.search(text):
                    file_has_image_input = True

            for pat in _OCR_DOMAIN_PATTERNS:
                if pat.search(text) or pat.search(norm_text):
                    if file_ocr_hit or file_has_image_input:
                        scores["ocr_document"] += 2.0
                        file_ocr_hit = True
                    else:
                        scores["ocr_document"] += 0.5

            for pat, weight in _ASR_STRONG_PATTERNS:
                if pat.search(text):
                    scores["speech_asr"] += weight

            for pat, weight in _VQA_STRONG_PATTERNS:
                if pat.search(text) or pat.search(norm_text):
                    scores["multimodal_vqa"] += weight
                    file_vqa_hit = True

            if (
                _VQA_CHART_PATTERN.search(text)
                or _VQA_CHART_PATTERN.search(norm_text)
            ) and (
                _VQA_QA_CONTEXT_PATTERN.search(text)
                or _VQA_QA_CONTEXT_PATTERN.search(norm_text)
                or file_has_image_input
                or file_vqa_hit
            ):
                scores["multimodal_vqa"] += 2.5
                file_vqa_hit = True

            if (
                _VQA_UI_PATTERN.search(text)
                or _VQA_UI_PATTERN.search(norm_text)
            ) and (file_has_image_input or file_vqa_hit):
                scores["multimodal_vqa"] += 2.0
                file_vqa_hit = True

            for pat, weight, check_norm in _PROCEDURAL_STRONG_PATTERNS:
                if pat.search(text) or (check_norm and pat.search(norm_text)):
                    scores["procedural_sim"] += weight

            if file_has_image_input and not file_vqa_hit:
                scores["ocr_document"] += 1.0
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        return None

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    top_modality, top_score = ranked[0]
    if top_score >= 1.0:
        return top_modality
    return "text" if code_files_scanned > 0 else None


_API_KEY = r"([A-Z][A-Z0-9_]*_API_KEY)"
# A read that raises when unset (``os.environ["X"]``), or a nullable read with no default
# passed straight to a key argument (``api_key=os.getenv("X")``): always strictly required.
_HARD_API_KEY_READS = (
    re.compile(r"""\benviron\s*\[\s*["']""" + _API_KEY + r"""["']\s*\](?!\s*=(?!=))"""),
    re.compile(
        r"""[(,]\s*(?:api_key|api_secret|secret|token)\s*=\s*(?:os\.)?"""
        r"""(?:environ\.get|getenv)\s*\(\s*["']"""
        + _API_KEY
        + r"""["']\s*\)(?=\s*[,)])"""
    ),
)
# Any other nullable Python read (``environ.get``, ``getenv``) is often a dead fallback, so
# its key is listed as optional: asked for, never required.
_OPTIONAL_API_KEY_READS = (
    re.compile(r"""\b(?:environ\.get|getenv)\s*\(\s*["']""" + _API_KEY + r"""["']"""),
)
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
_KEY_READ_SKIP_DIRS = frozenset(
    {
        "examples",
        "example",
        "docs",
        "doc",
        "cookbook",
        "cookbooks",
        "samples",
        "sample",
        "notebooks",
        "tutorials",
    }
)
_STATEMENT_STARTS = frozenset({tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT})
_STATEMENT_ENDS = frozenset({tokenize.NEWLINE, tokenize.ENDMARKER})
_LAYOUT_TOKENS = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.ENCODING})


def _code_only(name: str, text: str) -> str:
    if name.endswith(".py"):
        return _python_code_only(text)
    if name.endswith(_SCRIPT_SUFFIXES):
        return _script_code_only(text)
    if name.endswith(".json"):
        return text
    # .env, TOML, YAML, cfg, requirements and Dockerfiles comment with ``#``, on a line of its
    # own or after whitespace: a commented-out ``# GOOGLE_APPLICATION_CREDENTIALS=`` declares nothing.
    return re.sub(r"(?m)(?:^|(?<=[ \t]))#.*$", "", text)


def _python_code_only(text: str) -> str:
    lines = io.StringIO(text).readlines()
    try:
        tokens = list(tokenize.generate_tokens(iter(lines).__next__))
    except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
        return text
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    chars = list(text)

    def blank(token: tokenize.TokenInfo) -> None:
        start = offsets[token.start[0] - 1] + token.start[1]
        end = offsets[token.end[0] - 1] + token.end[1]
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "

    significant = [token for token in tokens if token.type not in _LAYOUT_TOKENS]
    for token in tokens:
        if token.type == tokenize.COMMENT:
            blank(token)
    index = 0
    while index < len(significant):
        previous = significant[index - 1].type if index else tokenize.NEWLINE
        if significant[index].type != tokenize.STRING or (
            previous not in _STATEMENT_STARTS
        ):
            index += 1
            continue
        end = index
        while end < len(significant) and significant[end].type == tokenize.STRING:
            end += 1
        if end == len(significant) or significant[end].type in _STATEMENT_ENDS:
            for token in significant[index:end]:
                blank(token)
        index = end
    return "".join(chars)


def _script_code_only(text: str) -> str:
    kept: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            kept.append(char)
            if char == "\\" and index + 1 < len(text):
                kept.append(text[index + 1])
                index += 2
                continue
            if char == quote or (char == "\n" and quote != "`"):
                quote = ""
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = len(text) if newline == -1 else newline
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            block = text[index:] if close == -1 else text[index : close + 2]
            newlines = block.count("\n")
            kept.append(" " + ("\n" * newlines) if newlines else " ")
            index = len(text) if close == -1 else close + 2
            continue
        if char in "'\"`":
            quote = char
        kept.append(char)
        index += 1
    return "".join(kept)


def _is_test_file_name(name: str) -> bool:
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
        or name == "conftest.py"
    )


def detect_source_api_keys(
    archive: bytes, *, subfolder: str | None = None
) -> list[str]:
    """The API keys the code cannot run without."""
    return detect_source_api_key_reads(archive, subfolder=subfolder)[0]


_JS_PROCESS_ENV = r"""(?:(?:globalThis|global)\.)?process\.env"""
_JS_ENV_OBJECT = rf"""(?:{_JS_PROCESS_ENV}|import\.meta\.env|Bun\.env)"""
_JS_ENV_DIRECT_KEY = re.compile(
    rf"""(?<![\w$.]){_JS_ENV_OBJECT}(?:\.([A-Z][A-Z0-9_]*_API_KEY)\b"""
    r"""|\[\s*["'`]([A-Z][A-Z0-9_]*_API_KEY)["'`]\s*\])"""
    r"""|(?<![\w$.])Deno\.env\.get\(\s*["'`]([A-Z][A-Z0-9_]*_API_KEY)["'`]\s*\)"""
)
_JS_ENV_ALIAS_BIND = re.compile(
    rf"""(?<![\w$.])([A-Za-z_$][\w$]*)\s*=\s*{_JS_ENV_OBJECT}(?![\w$.\[?])"""
)
_JS_ENV_DESTRUCT = re.compile(
    r"""(?<![\w$])(?:const|let|var)\s*\{([^{}]{1,4000})\}\s*=\s*"""
    + _JS_PROCESS_ENV
    + r"""(?![\w$.\[?])"""
)
_JS_ENV_DESTRUCT_ITEM = re.compile(
    r"""\s*([A-Z][A-Z0-9_]*_API_KEY)\s*(?::\s*[A-Za-z_$][\w$]*\s*)?(=)?"""
)
_JS_ENV_ALIAS_KEY = re.compile(
    r"""(?<![\w$.])([A-Za-z_$][\w$]*)(?:\?\.|\.)([A-Z][A-Z0-9_]*_API_KEY)(?![\w$])"""
    r"""|(?<![\w$.])([A-Za-z_$][\w$]*)(?:\?\.)?\[\s*["'`]([A-Z][A-Z0-9_]*_API_KEY)["'`]\s*\]"""
)
_JS_FALLBACK_AFTER = re.compile(r"""\s*(?:\?\?|\|\||\?(?!\?|\.))""")
_JS_ASSERT_AFTER = re.compile(r"""!(?!=)""")
_JS_NEGATED_BEFORE = re.compile(r"""!\s*\Z""")
_JS_GUARD_EXITS = r"""\)\s*(?:\{[^{}]{0,400}?)?(?:throw\b|process\.exit\s*\()"""
_JS_GUARD_SPAN = 1000
_JS_THROWS_AFTER = re.compile(r"""[^;{}&|]{0,400}?""" + _JS_GUARD_EXITS)
_JS_IF_PRESENCE_BEFORE = re.compile(r"""(?:^|[;\n{])\s*(?:else\s+)?if\s*\(\s*!?\s*\Z""")
_JS_IF_NEGATED_BEFORE = re.compile(r"""(?:^|[;\n{])\s*(?:else\s+)?if\s*\(\s*!\s*\Z""")
_JS_COMPOUND_AFTER = re.compile(r"""\s*(?:&&|\|\|)""")
_JS_TERNARY_BEFORE = re.compile(r"""(?<!\?)\?\s*\Z""")
_JS_VAR_BIND_BEFORE = re.compile(
    r"""(?<![\w$])(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\Z"""
)
_JS_VAR_GUARD = re.compile(
    r"""\bif\s*\(\s*!\s*([A-Za-z_$][\w$]*)(?![\w$])[^;{}&|]{0,120}?""" + _JS_GUARD_EXITS
)
_JS_IF_PRESENCE_BLOCK = re.compile(
    rf"""\bif\s*\(\s*{_JS_ENV_OBJECT}(?:\.([A-Z][A-Z0-9_]*_API_KEY)\b"""
    r"""|\[\s*["'`]([A-Z][A-Z0-9_]*_API_KEY)["'`]\s*\])\s*\)\s*\{"""
)
_JS_PRESENCE_BLOCKS_MAX = 64
_JS_PRESENCE_BLOCK_CHARS = 4000
_JS_ZOD_FIELD = re.compile(
    r"""(?m)^[ \t]*([A-Z][A-Z0-9_]*_API_KEY)[ \t]*:[ \t]*z\.[A-Za-z]+\([^\n]{0,160}"""
    r"""(?:\n[ \t]*\.[^\n]{0,160}){0,8}"""
)
_JS_ZOD_OPTIONAL = re.compile(r"""\.(?:optional|default|nullish)\s*\(""")
_JS_ENV_SCHEMA = re.compile(
    r"""\bcreateEnv\s*\(|\.(?:safeParse|parse)\s*\(\s*"""
    + _JS_PROCESS_ENV
    + r"""(?![\w$.\[])"""
)
_STRING_LITERAL = re.compile(
    r'''"""(?:[^"\\]|\\.|"(?!""))*"""|\'\'\'(?:[^'\\]|\\.|'(?!''))*\'\'\''''
    r"""|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`""",
    re.DOTALL,
)

_PY_SDK_IMPLIED_KEY_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(
            r"""\b(?:AsyncOpenAI|OpenAI|ChatOpenAI|OpenAIChat|OpenAIServerModel)\s*\("""
        ),
        ("OPENAI_API_KEY",),
    ),
    (
        re.compile(r"""\b(?:AsyncAnthropic|Anthropic|ChatAnthropic)\s*\("""),
        ("ANTHROPIC_API_KEY",),
    ),
    (
        re.compile(r"""\b(?:ChatGoogleGenerativeAI|GoogleGenerativeAI)\s*\("""),
        ("GOOGLE_API_KEY",),
    ),
    (
        re.compile(r"""\bgenai\.Client\s*\("""),
        ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ),
    (
        re.compile(r"""\b(?:ChatGroq|Groq)\s*\("""),
        ("GROQ_API_KEY",),
    ),
    (
        re.compile(r"""\b(?:ChatMistralAI|Mistral)\s*\("""),
        ("MISTRAL_API_KEY",),
    ),
    (
        re.compile(r"""\bChatCohere\s*\("""),
        ("CO_API_KEY",),
    ),
    (
        re.compile(r"""\bAzureChatOpenAI\s*\("""),
        ("AZURE_OPENAI_API_KEY",),
    ),
)
_JS_SDK_IMPLIED_KEY_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(r"""\b(?:new\s+OpenAI|new\s+ChatOpenAI|createOpenAI)\s*\("""),
        ("OPENAI_API_KEY",),
    ),
    (
        re.compile(
            r"""\b(?:new\s+Anthropic|new\s+ChatAnthropic|createAnthropic)\s*\("""
        ),
        ("ANTHROPIC_API_KEY",),
    ),
    (
        re.compile(r"""\bnew\s+GoogleGenAI\s*\("""),
        ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ),
    (
        re.compile(r"""\bcreateGoogleGenerativeAI\s*\("""),
        ("GOOGLE_GENERATIVE_AI_API_KEY",),
    ),
    (
        re.compile(r"""\b(?:new\s+Groq|createGroq|new\s+ChatGroq)\s*\("""),
        ("GROQ_API_KEY",),
    ),
    (
        re.compile(r"""\b(?:new\s+Mistral|createMistral|new\s+ChatMistralAI)\s*\("""),
        ("MISTRAL_API_KEY",),
    ),
)
_CALL_KEY_ARG = (
    r"""\b(?:(?:\w+_)?api_key|apiKey)\s*[=:](?!=)(?!\s*(?:None|null|undefined)\b)"""
    r"""|\bvertexai\s*[=:](?!=)(?!\s*(?:False|false)\b)"""
)
_PY_CALL_KEY_ARG_PASSED = re.compile(_CALL_KEY_ARG + r"""|(?:\A|,)\s*\*\*""")
_JS_CALL_KEY_ARG_PASSED = re.compile(_CALL_KEY_ARG + r"""|(?:\A|[,{])\s*\.\.\.""")
_CALL_ARGS_MAX_CHARS = 1000
_SDK_CALLS_MAX = 50
_SDK_DEFINITION_BEFORE = re.compile(r"""\b(?:class|def|function)\s+\Z""")
_CALL_BRACKETS = re.compile(r"""[()\[\]{}]""")
_GOOGLE_SDK_KEYS = frozenset({"GEMINI_API_KEY", "GOOGLE_API_KEY"})
# Every key one Google SDK or another reads: two of them are one vendor, not a choice.
# _GOOGLE_SDK_KEYS stays for the Vertex subtraction, since the Vercel AI SDK's Google
# provider does not switch to Vertex AI.
_GOOGLE_VENDOR_KEYS = _GOOGLE_SDK_KEYS | {"GOOGLE_GENERATIVE_AI_API_KEY"}
_PY_SDK_CTOR_KEYS: Mapping[str, str] = {
    "AsyncOpenAI": "OPENAI_API_KEY",
    "OpenAI": "OPENAI_API_KEY",
    "ChatOpenAI": "OPENAI_API_KEY",
    "OpenAIChat": "OPENAI_API_KEY",
    "OpenAIServerModel": "OPENAI_API_KEY",
    "AsyncAnthropic": "ANTHROPIC_API_KEY",
    "Anthropic": "ANTHROPIC_API_KEY",
    "ChatAnthropic": "ANTHROPIC_API_KEY",
    "ChatGoogleGenerativeAI": "GOOGLE_API_KEY",
    "GoogleGenerativeAI": "GOOGLE_API_KEY",
    "ChatGroq": "GROQ_API_KEY",
    "Groq": "GROQ_API_KEY",
    "ChatMistralAI": "MISTRAL_API_KEY",
    "Mistral": "MISTRAL_API_KEY",
    "ChatCohere": "CO_API_KEY",
    "AzureChatOpenAI": "AZURE_OPENAI_API_KEY",
}
_JS_CONTROL_TOKEN = re.compile(
    r"""(?:\b(?:if|else|switch|return|function|const|let|var|export|import|class)\b|=>|\?\?|\?\.|\?:|[?:,;{}()\[\]\n])"""
)
_PY_BASE_SETTINGS_KEY = re.compile(r"""^[A-Z][A-Z0-9_]*_API_KEY$""")
_SETTINGS_ENV_NAME_MAX = 128


def _blank_strings(code: str) -> str:
    return _STRING_LITERAL.sub(
        lambda m: m.group()[0] + " " * (len(m.group()) - 2) + m.group()[-1], code
    )


def _matching_close(code: str, start: int, limit: int) -> int | None:
    depth = 0
    for bracket in _CALL_BRACKETS.finditer(code, start, limit):
        if bracket.group() in "([{":
            depth += 1
        elif depth:
            depth -= 1
        else:
            return bracket.start()
    return None


def _js_presence_blocks(code: str) -> list[tuple[int, int, str]]:
    matches = list(
        itertools.islice(_JS_IF_PRESENCE_BLOCK.finditer(code), _JS_PRESENCE_BLOCKS_MAX)
    )
    if not matches:
        return []
    blanked = _blank_strings(code)
    blocks: list[tuple[int, int, str]] = []
    for match in matches:
        start = match.end()
        close = _matching_close(
            blanked, start, min(len(code), start + _JS_PRESENCE_BLOCK_CHARS)
        )
        if close is not None:
            blocks.append((start, close, match.group(1) or match.group(2)))
    return blocks


def _js_api_key_reads_in(code: str) -> tuple[set[str], set[str], set[str]]:
    """Classify JS/TS ``*_API_KEY`` env reads into (hard, nullable, optional)."""
    hard: set[str] = set()
    nullable: set[str] = set()
    optional: set[str] = set()
    guards: dict[str, list[int]] = {}
    for guard in _JS_VAR_GUARD.finditer(code):
        guards.setdefault(guard.group(1), []).append(guard.start())
    blocks = _js_presence_blocks(code)

    def _guarded(name: str, end: int) -> bool:
        positions = guards.get(name)
        if not positions:
            return False
        index = bisect.bisect_left(positions, end)
        return index < len(positions) and positions[index] < end + _JS_GUARD_SPAN

    def _classify(name: str, start: int, end: int) -> None:
        before = code[max(0, start - 60) : start]
        if _JS_NEGATED_BEFORE.search(code, max(0, start - 8), start):
            sole = _JS_IF_NEGATED_BEFORE.search(before) is not None
            if sole and _JS_THROWS_AFTER.match(code, end, end + _JS_GUARD_SPAN):
                hard.add(name)
            elif sole and not _JS_COMPOUND_AFTER.match(code, end, end + 64):
                optional.add(name)
            else:
                nullable.add(name)
        elif _JS_FALLBACK_AFTER.match(code, end, end + 64):
            optional.add(name)
        elif _JS_ASSERT_AFTER.match(code, end, end + 2):
            hard.add(name)
        elif (
            _JS_IF_PRESENCE_BEFORE.search(before)
            or _JS_TERNARY_BEFORE.search(before)
            or any(key == name and low <= start < high for low, high, key in blocks)
        ):
            optional.add(name)
        else:
            var_m = _JS_VAR_BIND_BEFORE.search(before)
            if var_m is not None and _guarded(var_m.group(1), end):
                hard.add(name)
            else:
                nullable.add(name)

    for match in _JS_ENV_DIRECT_KEY.finditer(code):
        name = next((g for g in match.groups() if g is not None), None)
        if name:
            _classify(name, match.start(), match.end())
    aliases = {m.group(1) for m in _JS_ENV_ALIAS_BIND.finditer(code)} - {"process"}
    if aliases:
        for match in _JS_ENV_ALIAS_KEY.finditer(code):
            alias = match.group(1) or match.group(3)
            if alias in aliases:
                _classify(match.group(2) or match.group(4), match.start(), match.end())
    for match in _JS_ENV_DESTRUCT.finditer(code):
        for item in match.group(1).split(","):
            found = _JS_ENV_DESTRUCT_ITEM.match(item)
            if found is not None:
                if found.group(2):
                    optional.add(found.group(1))
                else:
                    nullable.add(found.group(1))
    if _JS_ENV_SCHEMA.search(code):
        for match in _JS_ZOD_FIELD.finditer(code):
            z_name = match.group(1)
            if _JS_ZOD_OPTIONAL.search(match.group(0)):
                optional.add(z_name)
            else:
                hard.add(z_name)
    return hard, nullable, optional


def _sdk_implied_keys(
    code: str,
    patterns: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...],
    key_passed: re.Pattern[str],
) -> tuple[set[str], set[str]]:
    """Keys an SDK constructor reads for itself when one of its calls passes no key:
    (required, optional). A pattern's first key is required, the rest optional."""
    required: set[str] = set()
    optional: set[str] = set()
    if not any(pat.search(code) for pat, _keys in patterns):
        return required, optional
    blanked = _blank_strings(code)
    for pat, keys in patterns:
        for match in itertools.islice(pat.finditer(blanked), _SDK_CALLS_MAX):
            if _SDK_DEFINITION_BEFORE.search(
                blanked, max(0, match.start() - 12), match.start()
            ):
                continue
            start = match.end()
            limit = min(len(blanked), start + _CALL_ARGS_MAX_CHARS)
            close = _matching_close(blanked, start, limit)
            if not key_passed.search(
                blanked[start : limit if close is None else close]
            ):
                required.add(keys[0])
                optional.update(keys[1:])
                break
    return required, optional


def _ast_node_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _resolve_settings_env_prefix(
    cls: ast.ClassDef, parent_prefixes: Mapping[str, str | None]
) -> str | None:
    """Resolve a BaseSettings subclass's ``env_prefix``, or ``None`` if unresolvable."""
    found = ""
    has_explicit = False
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "model_config" for t in stmt.targets
        ):
            value = stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "model_config"
            and stmt.value is not None
        ):
            value = stmt.value
        else:
            value = None
        if value is not None:
            if isinstance(value, ast.Call):
                if _ast_node_name(value.func) not in ("SettingsConfigDict", "dict"):
                    return None
                if value.args or any(kw.arg is None for kw in value.keywords):
                    return None
                for kw in value.keywords:
                    if kw.arg == "env_prefix":
                        if isinstance(kw.value, ast.Constant) and isinstance(
                            kw.value.value, str
                        ):
                            found = kw.value.value
                            has_explicit = True
                        else:
                            return None
            elif isinstance(value, ast.Dict):
                if any(k is None for k in value.keys):
                    return None
                for k, v in zip(value.keys, value.values, strict=True):
                    if isinstance(k, ast.Constant) and k.value == "env_prefix":
                        if isinstance(v, ast.Constant) and isinstance(v.value, str):
                            found = v.value
                            has_explicit = True
                        else:
                            return None
            else:
                return None
        elif isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
            for cstmt in stmt.body:
                cval: ast.AST | None = None
                if isinstance(cstmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "env_prefix"
                    for t in cstmt.targets
                ):
                    cval = cstmt.value
                elif (
                    isinstance(cstmt, ast.AnnAssign)
                    and isinstance(cstmt.target, ast.Name)
                    and cstmt.target.id == "env_prefix"
                    and cstmt.value is not None
                ):
                    cval = cstmt.value
                if cval is not None:
                    if isinstance(cval, ast.Constant) and isinstance(cval.value, str):
                        found = cval.value
                        has_explicit = True
                    else:
                        return None
    if not has_explicit:
        for base in cls.bases:
            bname = _ast_node_name(base)
            if bname in parent_prefixes:
                parent_prefix = parent_prefixes[bname]
                if parent_prefix is None:
                    return None
                if parent_prefix:
                    return parent_prefix
    return found if len(found) <= _SETTINGS_ENV_NAME_MAX else None


def _field_call_from_ann_assign(stmt: ast.AnnAssign) -> ast.Call | None:
    if isinstance(stmt.value, ast.Call) and _ast_node_name(stmt.value.func) == "Field":
        return stmt.value
    if (
        isinstance(stmt.annotation, ast.Subscript)
        and _ast_node_name(stmt.annotation.value) == "Annotated"
        and isinstance(stmt.annotation.slice, ast.Tuple)
    ):
        for elt in stmt.annotation.slice.elts[1:]:
            if isinstance(elt, ast.Call) and _ast_node_name(elt.func) == "Field":
                return elt
    return None


def _resolve_alias_expr(expr: ast.AST) -> list[str] | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        if len(expr.value) > _SETTINGS_ENV_NAME_MAX:
            return []
        return [expr.value.upper()]
    if isinstance(expr, ast.Call) and _ast_node_name(expr.func) == "AliasChoices":
        return []
    return None


def _resolve_field_env_names(
    field_call: ast.Call | None, env_prefix: str, field_name: str
) -> list[str] | None:
    if field_call is not None:
        alias_kw = {
            kw.arg: kw.value
            for kw in field_call.keywords
            if kw.arg in ("env", "validation_alias", "alias")
            and not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
        }
        if "env" in alias_kw:
            env = alias_kw["env"]
            if isinstance(env, (ast.List, ast.Tuple)):
                return []
            return _resolve_alias_expr(env)
        if "validation_alias" in alias_kw:
            return _resolve_alias_expr(alias_kw["validation_alias"])
        if "alias" in alias_kw:
            return _resolve_alias_expr(alias_kw["alias"])
    if len(env_prefix) + len(field_name) > _SETTINGS_ENV_NAME_MAX:
        return []
    return [(env_prefix + field_name).upper()]


def _python_extra_api_key_reads_in(text: str) -> tuple[set[str], set[str]]:
    """Extract Python BaseSettings ``*_API_KEY`` reads into (hard, optional)."""
    hard: set[str] = set()
    optional: set[str] = set()
    if "BaseSettings" in text:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            tree = None
        if tree is not None:
            base_settings_names = {"BaseSettings"}
            all_classes: list[ast.ClassDef] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in (
                    "pydantic_settings",
                    "pydantic",
                    "pydantic.v1",
                ):
                    for alias in node.names:
                        if alias.name == "BaseSettings":
                            base_settings_names.add(alias.asname or alias.name)
                elif isinstance(node, ast.ClassDef):
                    all_classes.append(node)
            subclasses: dict[str, list[ast.ClassDef]] = {}
            for cls in all_classes:
                for base in cls.bases:
                    subclasses.setdefault(_ast_node_name(base), []).append(cls)
            settings_classes: list[ast.ClassDef] = []
            seen_ids: set[int] = set()
            known_bases = set(base_settings_names)
            pending = deque(base_settings_names)
            while pending:
                for cls in subclasses.get(pending.popleft(), ()):
                    if id(cls) in seen_ids:
                        continue
                    seen_ids.add(id(cls))
                    settings_classes.append(cls)
                    if cls.name not in known_bases:
                        known_bases.add(cls.name)
                        pending.append(cls.name)
            resolved_prefixes: dict[str, str | None] = {}
            for cls in settings_classes:
                env_prefix = _resolve_settings_env_prefix(cls, resolved_prefixes)
                resolved_prefixes[cls.name] = env_prefix
                if env_prefix is None:
                    continue
                for stmt in cls.body:
                    if not isinstance(stmt, ast.AnnAssign) or not isinstance(
                        stmt.target, ast.Name
                    ):
                        continue
                    field_name = stmt.target.id
                    if field_name.startswith("_") or field_name == "model_config":
                        continue
                    if any(
                        isinstance(p, ast.Name) and p.id == "ClassVar"
                        for p in ast.walk(stmt.annotation)
                    ):
                        continue
                    field_call = _field_call_from_ann_assign(stmt)
                    env_names = _resolve_field_env_names(
                        field_call, env_prefix, field_name
                    )
                    if env_names is None:
                        continue
                    matching = [
                        n for n in env_names if _PY_BASE_SETTINGS_KEY.fullmatch(n)
                    ]
                    if not matching:
                        continue
                    allows_none = any(
                        (isinstance(p, ast.Constant) and p.value is None)
                        or (isinstance(p, ast.Name) and p.id in ("Optional", "None"))
                        for p in ast.walk(stmt.annotation)
                    )
                    is_req = stmt.value is None or (
                        isinstance(stmt.value, ast.Constant)
                        and stmt.value.value is Ellipsis
                    )
                    if field_call is not None and (
                        stmt.value is None or stmt.value is field_call
                    ):
                        if field_call.args:
                            is_req = (
                                isinstance(field_call.args[0], ast.Constant)
                                and field_call.args[0].value is Ellipsis
                            )
                        else:
                            is_req = True
                            for kw in field_call.keywords:
                                if kw.arg in ("default", "default_factory"):
                                    is_req = (
                                        kw.arg == "default"
                                        and isinstance(kw.value, ast.Constant)
                                        and kw.value.value is Ellipsis
                                    )
                                    break
                    if len(env_names) == 1 and is_req and not allows_none:
                        hard.add(matching[0])
                    else:
                        optional.update(matching)
    return hard, optional


def _is_sample_folder(name: str) -> bool:
    name = name.lower()
    return name in _KEY_READ_SKIP_DIRS or "example" in name


def _is_agent_key_source(path: str, subfolder: str | None, entry: str = "") -> bool:
    folder = (subfolder or "").strip("/")
    if folder and entry and not entry.startswith(f"{folder}/"):
        entry = f"{folder}/{entry}"
    home = entry.rsplit("/", 1)[0] if "/" in entry else folder
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    if home and not path.startswith(f"{home}/"):
        if not parent or home.startswith(f"{parent}/"):
            return not (
                path.endswith((".py", *_SCRIPT_SUFFIXES))
                and _is_sample_folder(parent.rsplit("/", 1)[-1])
            )
        if folder and not path.startswith(f"{folder}/"):
            return False
        below = path[len(folder) + 1 :] if folder else path
    else:
        below = path[len(home) + 1 :] if home else path
    return not any(_is_sample_folder(part) for part in below.split("/")[:-1])


def _py_sdk_call_key(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        if func.attr == "Client" and _ast_node_name(func.value) == "genai":
            return "GEMINI_API_KEY"
        return _PY_SDK_CTOR_KEYS.get(func.attr)
    if isinstance(func, ast.Name):
        return _PY_SDK_CTOR_KEYS.get(func.id)
    return None


def _py_call_passes_key(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg is None:
            return True
        if kw.arg == "vertexai":
            if not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                return True
        elif kw.arg == "api_key" or kw.arg.endswith("_api_key"):
            if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                return True
    return False


def _split_py_sdk_implied_keys(
    text: str, sdk_required: set[str]
) -> tuple[set[str], set[str]]:
    """Split a Python file's SDK-implied required keys into ``(hard, alternatives)``.

    Only keys implied solely from conditional branches (``if``/``match``/ternary/
    ``lambda``) or guard-clause fallback ``return`` statements after a branched
    ``return`` in the same function qualify as ``alternatives`` (and only when
    2+ distinct model-provider vendors remain). Always-on constructors anywhere
    unconditional (module top level, class body, or unbranched function body)
    stay ``hard`` so preflight still fast-fails missing keys.
    """
    if (
        len(sdk_required) < 2
        or not (sdk_required <= MODEL_PROVIDER_API_KEYS)
        or sdk_required <= _GOOGLE_VENDOR_KEYS
    ):
        return set(sdk_required), set()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return set(sdk_required), set()

    unconditional_keys: set[str] = set()
    conditional_keys: set[str] = set()

    def _subtree_has_sdk_return(root: ast.AST) -> bool:
        pending: list[ast.AST] = [root]
        while pending:
            cur = pending.pop()
            if isinstance(cur, ast.Return):
                ret_pending: list[ast.AST] = [cur]
                while ret_pending:
                    sub = ret_pending.pop()
                    if isinstance(sub, ast.Call):
                        key = _py_sdk_call_key(sub)
                        if key in sdk_required and not _py_call_passes_key(sub):
                            return True
                    ret_pending.extend(ast.iter_child_nodes(sub))
                continue
            if not isinstance(
                cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                pending.extend(ast.iter_child_nodes(cur))
        return False

    def _return_sdk_keys(ret: ast.Return) -> set[str]:
        found: set[str] = set()
        pending: list[ast.AST] = [ret]
        while pending:
            cur = pending.pop()
            if isinstance(cur, ast.Call):
                key = _py_sdk_call_key(cur)
                if key in sdk_required and not _py_call_passes_key(cur):
                    found.add(key)
            if not isinstance(cur, (ast.IfExp, ast.Lambda)):
                pending.extend(ast.iter_child_nodes(cur))
        return found

    stack: list[tuple[ast.AST, bool]] = [(tree, False)]
    while stack:
        node, in_branch = stack.pop()
        if isinstance(node, ast.Call):
            key = _py_sdk_call_key(node)
            if key in sdk_required and not _py_call_passes_key(node):
                if in_branch:
                    conditional_keys.add(key)
                else:
                    unconditional_keys.add(key)
            for child in ast.iter_child_nodes(node):
                stack.append((child, in_branch))
            continue

        if isinstance(node, (ast.If, ast.IfExp)):
            stack.append((node.test, in_branch))
            for child in ast.iter_child_nodes(node):
                if child is not node.test:
                    stack.append((child, True))
            continue

        if isinstance(node, ast.Match):
            stack.append((node.subject, in_branch))
            for case in node.cases:
                stack.append((case, True))
            continue

        if isinstance(node, ast.Lambda):
            for child in ast.iter_child_nodes(node):
                stack.append((child, True))
            continue

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            saw_branch_return = False
            for stmt in node.body:
                is_fallback_return = (
                    saw_branch_return
                    and isinstance(stmt, ast.Return)
                    and len(_return_sdk_keys(stmt)) <= 1
                )
                stack.append((stmt, in_branch or is_fallback_return))
                if isinstance(stmt, (ast.If, ast.Match)) and _subtree_has_sdk_return(
                    stmt
                ):
                    saw_branch_return = True
            for dec in node.decorator_list:
                stack.append((dec, in_branch))
            for default in (
                *node.args.defaults,
                *(d for d in node.args.kw_defaults if d is not None),
            ):
                stack.append((default, in_branch))
            continue

        for child in ast.iter_child_nodes(node):
            stack.append((child, in_branch))

    alternatives = (sdk_required - unconditional_keys) & conditional_keys
    hard = sdk_required - alternatives
    if len(alternatives) < 2 or alternatives <= _GOOGLE_VENDOR_KEYS:
        return set(sdk_required), set()
    return hard, alternatives


def _split_js_sdk_implied_keys(
    code: str, sdk_required: set[str]
) -> tuple[set[str], set[str]]:
    """Split a JS/TS file's SDK-implied required keys into ``(hard, alternatives)``.

    Walks control-flow tokens linearly so only calls inside a conditional branch
    (``if``/``else``/``switch``/ternary) or a fallback ``return`` after a
    branched SDK ``return`` in the same function qualify as ``alternatives``;
    unrelated branches, ternaries, or ``export default`` never downgrade
    always-on clients.
    """
    if (
        len(sdk_required) < 2
        or not (sdk_required <= MODEL_PROVIDER_API_KEYS)
        or sdk_required <= _GOOGLE_VENDOR_KEYS
    ):
        return set(sdk_required), set()

    blanked = _blank_strings(_script_code_only(code))
    calls: list[tuple[int, str]] = []
    for pat, keys in _JS_SDK_IMPLIED_KEY_PATTERNS:
        key = keys[0]
        if key not in sdk_required:
            continue
        for match in itertools.islice(pat.finditer(blanked), _SDK_CALLS_MAX):
            if _SDK_DEFINITION_BEFORE.search(
                blanked, max(0, match.start() - 12), match.start()
            ):
                continue
            start = match.end()
            limit = min(len(blanked), start + _CALL_ARGS_MAX_CHARS)
            close = _matching_close(blanked, start, limit)
            if not _JS_CALL_KEY_ARG_PASSED.search(
                blanked[start : limit if close is None else close]
            ):
                calls.append((match.start(), key))
    if not calls:
        return set(sdk_required), set()
    calls.sort(key=lambda item: item[0])

    unconditional_keys: set[str] = set()
    conditional_keys: set[str] = set()
    # Each stack frame is [kind, has_branch_sdk_return], kind in {"branch", "fn", "other"}.
    stack: list[list[Any]] = []
    # Each ternary entry is [paren_depth, brace_depth, state, else_start].
    ternary_stack: list[list[Any]] = []
    paren_depth = 0
    pending_brace: str | None = None
    in_stmt_branch = False
    stmt_branch_start = 0
    stmt_branch_paren = 0
    stmt_branch_brace = 0
    in_return = False
    skip_until = 0
    call_idx = 0

    def _fn_has_branch_return() -> bool:
        for frame in reversed(stack):
            if frame[0] == "fn":
                return bool(frame[1])
        return False

    def _mark_fn_branch_return() -> None:
        for frame in reversed(stack):
            if frame[0] == "fn":
                frame[1] = True
                return

    def _drain_calls_before(limit_pos: int) -> None:
        nonlocal call_idx
        while call_idx < len(calls) and calls[call_idx][0] < limit_pos:
            _pos, key = calls[call_idx]
            in_branch_ctx = (
                in_stmt_branch
                or bool(ternary_stack)
                or any(frame[0] == "branch" for frame in stack)
            )
            if in_branch_ctx:
                conditional_keys.add(key)
                if in_return:
                    _mark_fn_branch_return()
            elif in_return and _fn_has_branch_return():
                conditional_keys.add(key)
            else:
                unconditional_keys.add(key)
            call_idx += 1

    for tok in _JS_CONTROL_TOKEN.finditer(blanked):
        if tok.start() < skip_until:
            continue
        _drain_calls_before(tok.start())
        token = tok.group(0)
        if token in ("if", "switch"):
            pos = tok.end()
            while pos < len(blanked) and blanked[pos].isspace():
                pos += 1
            body_start = tok.end()
            if pos < len(blanked) and blanked[pos] == "(":
                close = _matching_close(
                    blanked,
                    pos + 1,
                    min(len(blanked), pos + 1 + _CALL_ARGS_MAX_CHARS),
                )
                if close is not None:
                    skip_until = close + 1
                    body_start = close + 1
            pending_brace = "branch"
            if token == "if":
                in_stmt_branch = True
                stmt_branch_start = body_start
                stmt_branch_paren = paren_depth
                stmt_branch_brace = len(stack)
        elif token == "else":
            pending_brace = "branch"
            in_stmt_branch = True
            stmt_branch_start = tok.end()
            stmt_branch_paren = paren_depth
            stmt_branch_brace = len(stack)
        elif token in ("function", "=>"):
            pending_brace = "fn"
        elif token == "?":
            ternary_stack.append([paren_depth, len(stack), "then", -1])
        elif token == ":":
            if (
                ternary_stack
                and ternary_stack[-1][0] == paren_depth
                and ternary_stack[-1][1] == len(stack)
                and ternary_stack[-1][2] == "then"
            ):
                ternary_stack[-1][2] = "else"
                ternary_stack[-1][3] = tok.end()
        elif token == ",":
            while (
                ternary_stack
                and ternary_stack[-1][0] == paren_depth
                and ternary_stack[-1][1] == len(stack)
            ):
                ternary_stack.pop()
        elif token in ("(", "["):
            paren_depth += 1
        elif token in (")", "]"):
            paren_depth = max(0, paren_depth - 1)
            while ternary_stack and ternary_stack[-1][0] > paren_depth:
                ternary_stack.pop()
        elif token == "return":
            in_return = True
        elif token == "{":
            stack.append([pending_brace or "other", False])
            pending_brace = None
            in_stmt_branch = False
            in_return = False
        elif token == "}":
            if stack:
                stack.pop()
            while ternary_stack and ternary_stack[-1][1] > len(stack):
                ternary_stack.pop()
            pending_brace = None
            in_stmt_branch = False
            in_return = False
        elif token == "\n":
            if (
                in_stmt_branch
                and paren_depth == stmt_branch_paren
                and len(stack) == stmt_branch_brace
                and blanked[stmt_branch_start : tok.start()].strip()
            ):
                in_stmt_branch = False
                in_return = False
                pending_brace = None
            while (
                ternary_stack
                and ternary_stack[-1][2] == "else"
                and ternary_stack[-1][0] == paren_depth
                and ternary_stack[-1][1] == len(stack)
                and blanked[ternary_stack[-1][3] : tok.start()].strip()
            ):
                ternary_stack.pop()
        elif token in (";", "const", "let", "var", "export", "import", "class"):
            ternary_stack.clear()
            pending_brace = None
            in_stmt_branch = False
            in_return = False

    _drain_calls_before(len(blanked) + 1)

    alternatives = (sdk_required - unconditional_keys) & conditional_keys
    hard = sdk_required - alternatives
    if len(alternatives) < 2 or alternatives <= _GOOGLE_VENDOR_KEYS:
        return set(sdk_required), set()
    return hard, alternatives


def detect_source_api_key_reads(
    archive: bytes, *, subfolder: str | None = None, entry: str | None = None
) -> tuple[list[str], list[str], list[str]]:
    """The API keys the code reads: required ones, optional ones read only via
    Python nullable lookups or JS fallback reads, and required ones eligible for
    a multi-model OR choice (nullable JS/TS ``process.env`` lookups or a single
    source file selecting between 2+ distinct model-provider SDK constructors)."""
    hard: set[str] = set()
    nullable: set[str] = set()
    optional: set[str] = set()
    implied_hard: set[str] = set()
    implied_alt_groups: list[set[str]] = []
    implied_optional: set[str] = set()
    vertex_mode = False
    entry_path = _relative_source_path(entry or "")
    try:
        for path, text in _source_texts(
            archive, subfolder, relative=True, skip_name=_is_test_file_name
        ):
            if not _is_agent_key_source(path, subfolder, entry_path):
                continue
            name = path.rsplit("/", 1)[-1].lower()
            code = _code_only(name, text)
            if _VERTEX_FLAG_RE.search(code):
                vertex_mode = True
            if name.endswith(_SCRIPT_SUFFIXES):
                js_hard, js_null, js_opt = _js_api_key_reads_in(code)
                hard.update(js_hard)
                nullable.update(js_null)
                optional.update(js_opt)
                sdk_required, sdk_optional = _sdk_implied_keys(
                    code, _JS_SDK_IMPLIED_KEY_PATTERNS, _JS_CALL_KEY_ARG_PASSED
                )
                file_hard, file_alts = _split_js_sdk_implied_keys(code, sdk_required)
                implied_hard |= file_hard
                if file_alts:
                    implied_alt_groups.append(file_alts)
                implied_optional |= sdk_optional
            elif name.endswith(".py"):
                for read in _HARD_API_KEY_READS:
                    hard.update(read.findall(code))
                for read in _OPTIONAL_API_KEY_READS:
                    optional.update(read.findall(code))
                py_hard, py_opt = _python_extra_api_key_reads_in(text)
                hard.update(py_hard)
                optional.update(py_opt)
                sdk_required, sdk_optional = _sdk_implied_keys(
                    code, _PY_SDK_IMPLIED_KEY_PATTERNS, _PY_CALL_KEY_ARG_PASSED
                )
                file_hard, file_alts = _split_py_sdk_implied_keys(text, sdk_required)
                implied_hard |= file_hard
                if file_alts:
                    implied_alt_groups.append(file_alts)
                implied_optional |= sdk_optional
            else:
                for read in _HARD_API_KEY_READS:
                    hard.update(read.findall(code))
    except (tarfile.TarError, OSError, EOFError, zlib.error):
        return [], [], []
    if vertex_mode:
        optional -= _GOOGLE_SDK_KEYS
        implied_hard -= _GOOGLE_SDK_KEYS
        implied_alt_groups = [group - _GOOGLE_SDK_KEYS for group in implied_alt_groups]
        implied_optional -= _GOOGLE_SDK_KEYS
    for group in implied_alt_groups:
        if (
            len(group) >= 2
            and group <= MODEL_PROVIDER_API_KEYS
            and not (group <= _GOOGLE_VENDOR_KEYS)
        ):
            nullable |= group
        else:
            hard |= group
    hard |= implied_hard
    optional |= implied_optional
    required = hard | nullable
    return sorted(required), sorted(optional - required), sorted(nullable - hard)


def detect_source_connectors(archive: bytes) -> tuple[list[str], int]:
    """Voice providers the submitted source talks to, and how many files were read.

    A dependency/code grep is a heuristic, not a verdict: it exists so the platform can ask
    for the right credential family before authoring rather than after, and so preflight can
    show one family instead of every one. Explicit connectors bypass it entirely.
    """
    connectors, _required_files, scanned = detect_source_credentials(archive)
    return connectors, scanned


def _prebuild_gate_fault_result(
    *, subfolder: str = "", fault_name: str = ""
) -> dict[str, Any]:
    warning = {
        "code": "static_analyzer_fault",
        "message": "In-process static pre-build check encountered a fault; full analysis will run in the sandbox.",
        "fix_suggestion": "Continue to run full agent discovery in the hosted sandbox.",
        "evidence": [fault_name] if fault_name else [],
    }
    return {
        "verdict": "warn",
        "should_start_sandbox": True,
        "archive_inspected": False,
        "agent_found": False,
        "picked_entry_exists": False,
        "entrypoints": [],
        "framework": "unknown",
        "framework_version": None,
        "secondary_frameworks": [],
        "tools": [],
        "tool_names": [],
        "prompt": {
            "has_prompt": False,
            "text": "",
            "prompt_text": "",
            "files": [],
            "prompt_files": [],
            "prompt_source": "",
            "evidence": [],
            "confidence": "low",
        },
        "env_vars": {
            "required": [],
            "optional": [],
            "either_or_groups": [],
            "all_names": [],
            "evidence": {},
            "confidence": "low",
        },
        "run_mode": "",
        "install_command": "",
        "install_family": "none",
        "start_command": "",
        "run_mode_details": {
            "mode": "",
            "install_command": "",
            "install_family": "none",
            "start_command": "",
            "language": "unknown",
            "runtime_version": None,
            "port": None,
            "has_dockerfile": False,
            "has_compose": False,
            "runtime_supported": True,
            "runtime_warnings": [warning],
            "runtime_blocks": [],
            "confidence": "low",
        },
        "warnings": [warning],
        "blocks": [],
        "info_notes": [],
        "missing_env_prompt": {
            "required": [],
            "either_or_groups": [],
            "optional": [],
            "all_required": [],
            "all_optional": [],
            "missing_required": [],
            "unsatisfied_groups": [],
        },
        "confidence": {"overall": "low"},
        "evidence": [],
        "agents": [],
        "suggested_subfolders": [],
        "truncated": False,
        "source_stats": {
            "total_files": 0,
            "total_bytes": 0,
            "code_or_config_files": 0,
            "skipped_oversized_files": 0,
            "subfolder": subfolder,
        },
        "estimated_compute_saved": {
            "sandbox_skipped": False,
            "sandbox_seconds": 0.0,
            "estimated_credits": 0.0,
        },
        "elapsed_ms": 0.0,
        "llm_usage": None,
    }


def detect_source_prebuild_gate(
    archive: bytes,
    *,
    subfolder: str | None = None,
    entry: str | None = None,
    use_llm_fallback: bool = False,
    llm_model: str | None = None,
    probe_results: Iterable[Mapping[str, Any]] = (),
    browser_disabled: bool = False,
    provided_env_names: Iterable[str] = (),
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    clean_subfolder = str(subfolder or "")
    try:
        return dict(
            evaluate_prebuild_gate(
                archive,
                subfolder=clean_subfolder,
                entry=entry,
                use_llm_fallback=use_llm_fallback,
                llm_model=llm_model,
                probe_results=list(probe_results),
                browser_disabled=browser_disabled,
                provided_env_names=provided_env_names,
                overrides=overrides,
            )
        )
    except (*_ANALYZER_FAULT_ERRORS, tarfile.TarError, zlib.error) as exc:
        fault_name = type(exc).__name__
        logger.warning(
            "detect_source_prebuild_gate_fault error=%s",
            fault_name,
            exc_info=True,
        )
        return _prebuild_gate_fault_result(
            subfolder=clean_subfolder, fault_name=fault_name
        )


# How much of the guest's entrypoint log a failure keeps, from its end.
GUEST_LOG_CHARS = 8000
_GUEST_CAUSE_LINE = re.compile(r"(?:ProcessRuntimeError|RuntimeValidationError): (.+)$")
_GUEST_INNER_EXCEPTION = re.compile(
    r"(?:^|\\n)([A-Za-z_.]+(?:Error|Exception)): ([^\\\"\n]+)"
)


# The labels of a guest's typed failures; the stored message adds the cause it printed.
RUNTIME_VALIDATION_FAILED = "We couldn't run this agent version in its environment"
AUTHORING_FAILED = "Environment authoring failed before a runnable world was saved"
BUNDLE_SOURCE_MISMATCH = "bundle_source_mismatch"
BUNDLE_SOURCE_STALE = (
    "This environment's cached build came from older agent source, so the run was "
    "tried again. If it still fails, rebuild the environment."
)


def _bundle_source_mismatch(attempt: HostedHarnessAttempt, guest_logs: str) -> bool:
    """Whether a run that replayed a cached bundle stopped at its source check."""
    assembly = ((attempt.job.payload or {}).get("metadata") or {}).get("assembly") or {}
    replayed_hit = (
        assembly.get("outcome") == "hit"
        or (attempt.terminal_failure or {}).get("code") == BUNDLE_SOURCE_MISMATCH
    )
    return replayed_hit and (
        f"{BUNDLE_SOURCE_MISMATCH}: " in (guest_logs or "").replace("\x01", "")
    )


def _source_mismatch_retried(attempt: HostedHarnessAttempt) -> bool:
    """Whether an earlier attempt of the job already stopped at the source check."""
    return (
        HostedHarnessAttempt.no_workspace_objects.filter(
            job_id=attempt.job_id, terminal_failure__code=BUNDLE_SOURCE_MISMATCH
        )
        .exclude(id=attempt.id)
        .exists()
    )


class FailureCause(StrEnum):
    AGENT_EXITED_BEFORE_READY = "agent_exited_before_ready"
    AGENT_NOT_READY_IN_TIME = "agent_not_ready_in_time"
    DEPENDENCY_NOT_READY_IN_TIME = "dependency_not_ready_in_time"
    CHAT_TARGET_TIMEOUT = "chat_target_timeout"
    CHAT_TARGET_REFUSED = "chat_target_refused"
    CHAT_TARGET_FAILED = "chat_target_failed"
    CHAT_INGRESS_UNSUPPORTED = "chat_ingress_unsupported"
    EGRESS_BLOCKED = "egress_blocked"
    VOICE_TRANSPORT_UNSUPPORTED = "voice_transport_unsupported"
    VOICE_AGENT_NEVER_ANSWERED = "voice_agent_never_answered"
    VOICE_AGENT_NEVER_SPOKE = "voice_agent_never_spoke"
    TOOL_NOT_BOUND = "tool_not_bound"
    CAPABILITY_LOST = "capability_lost"


# Why a candidate failed real-runtime validation, as the harness names it. The only failure
# fact a coding agent's key reads beyond the label: guest text can quote a held-back case.
FAILURE_CAUSES = frozenset(FailureCause)
UNKNOWN_FAILURE_CAUSE = "unknown"


def closed_failure_cause(value: object) -> str:
    """A cause as stored or read: a value from ``FAILURE_CAUSES``, else ``unknown``."""
    return (
        value
        if isinstance(value, str) and value in FAILURE_CAUSES
        else UNKNOWN_FAILURE_CAUSE
    )


def _coerce_guest_record(value: object):
    from simulate.services.harness_failure_attribution import GuestFailureRecord

    if isinstance(value, GuestFailureRecord):
        return value
    if isinstance(value, str) and value.strip():
        return GuestFailureRecord(cause=value.strip())
    return None


def _apply_failure_attribution(
    attempt: HostedHarnessAttempt,
    *,
    exit_code: int | None,
    platform_cause: str | None = None,
    guest: object = None,
    preflight_reason: str | None = None,
):
    from simulate.services.harness_failure_attribution import (
        REASON_ATTRIBUTION,
        Attribution,
        agent_domain_failure,
        attribute,
        attribution_enabled,
        authoring_validation_log_tail,
        enrich_guest_from_failure_dict,
        harness_owned_failure,
        is_authoring_validation_code,
        new_incident_ref,
        seed_decision,
        seed_known_causes,
        strip_untrusted_public_keys,
    )

    if not attribution_enabled() or not isinstance(attempt.terminal_failure, dict):
        return None, []

    failure = attempt.terminal_failure
    raw_code = str(failure.get("code") or "").strip()
    is_authoring_validation = is_authoring_validation_code(raw_code)
    is_harness_owned = harness_owned_failure(failure)
    effective_guest = enrich_guest_from_failure_dict(
        _coerce_guest_record(guest), failure
    )
    seed_fields = seed_decision(
        failure,
        effective_guest,
        platform_cause=platform_cause,
        preflight_reason=preflight_reason,
        exit_code=exit_code,
        harness_owned=is_harness_owned,
    )
    verdict = attribute(
        exit_code=exit_code,
        platform_cause=platform_cause,
        guest=effective_guest,
        preflight_reason=preflight_reason,
        message=(
            str(failure.get("message") or "") if is_authoring_validation else None
        ),
        log_tail=(
            authoring_validation_log_tail(failure) if is_authoring_validation else None
        ),
        harness_owned=is_harness_owned,
        agent_domain=agent_domain_failure(failure),
        seed_fields=seed_fields,
    )
    attempt.failure_attribution = verdict.attribution
    attempt.failure_signature = verdict.signature
    if verdict.attribution == Attribution.PLATFORM_INTERNAL:
        attempt.incident_ref = attempt.incident_ref or new_incident_ref()
    else:
        attempt.incident_ref = None
    base_failure = strip_untrusted_public_keys(attempt.terminal_failure)
    base_failure.pop("exit_code", None)
    persisted_reason_code = (
        effective_guest.reason_code
        if effective_guest is not None
        and effective_guest.reason_code is not None
        and effective_guest.reason_code in REASON_ATTRIBUTION
        else None
    )
    guest_cause_candidate = (
        effective_guest.cause.strip()
        if effective_guest is not None and effective_guest.cause
        else ""
    )
    persisted_guest_cause = (
        guest_cause_candidate if guest_cause_candidate in seed_known_causes() else None
    )
    existing_reason = base_failure.get("reason_code")
    attempt.terminal_failure = {
        **base_failure,
        "evidence_source": verdict.evidence_source,
        "public_code": verdict.code,
        **({"public_fields": verdict.fields} if verdict.fields else {}),
        **({"public_language": verdict.language} if verdict.language else {}),
        **(
            {"exit_code": exit_code}
            if isinstance(exit_code, int) and not isinstance(exit_code, bool)
            else {}
        ),
        **(
            {"reason_code": persisted_reason_code}
            if persisted_reason_code
            and existing_reason in (None, "", "repair_exhausted")
            and persisted_reason_code != existing_reason
            else {}
        ),
        **(
            {"guest_cause": persisted_guest_cause}
            if persisted_guest_cause
            and persisted_guest_cause != base_failure.get("cause")
            and not base_failure.get("guest_cause")
            else {}
        ),
    }
    return verdict, ["failure_attribution", "failure_signature", "incident_ref"]


def _emit_attribution_side_effects(
    attempt: HostedHarnessAttempt,
    verdict: Any,
    *,
    exit_code: int | None,
) -> None:
    if verdict is None:
        return
    from simulate.services.harness_failure_attribution import (
        Attribution,
        sanitize_public_text,
    )
    from simulate.services.harness_usage import replay_harness_usage
    from tfc.logging.sentry import capture_message

    structlog.get_logger(__name__).info(
        "harness_build_attributed",
        job_id=str(attempt.job_id),
        attempt_id=str(attempt.id),
        attribution=str(verdict.attribution),
        code=verdict.code,
        evidence_source=verdict.evidence_source,
        signature=verdict.signature,
        incident_ref=attempt.incident_ref,
        exit_code=exit_code,
    )
    if verdict.attribution == Attribution.PLATFORM_INTERNAL:
        raw_message = str(
            (attempt.terminal_failure or {}).get("message") or verdict.code
        )
        sanitized = sanitize_public_text(raw_message, attempt_id=attempt.id)
        capture_message(
            sanitized or verdict.code,
            level="error",
            fingerprint=["harness-platform-internal", verdict.signature],
            tags={
                "attribution": str(verdict.attribution),
                "code": verdict.code,
                "exit_code": str(exit_code) if exit_code is not None else "none",
                "incident_ref": attempt.incident_ref,
            },
            extra={
                "job_id": str(attempt.job_id),
                "attempt_id": str(attempt.id),
            },
        )

    def _replay_usage() -> None:
        replay_harness_usage(attempt)

    transaction.on_commit(_replay_usage, robust=True)


def guest_failure_cause(tail: str) -> str:
    """The last typed failure the guest printed, with the agent's own exception when present.

    The guest tail carries the runtime's ``ProcessRuntimeError`` line and, for a crashed agent
    process, its JSON-logged traceback. A user reads "failed to connect to livekit" and knows
    which key to fix; "failed real-runtime validation" tells them nothing.
    """
    text = (tail or "").replace("\x01", "")
    cause = ""
    for line in text.splitlines():
        match = _GUEST_CAUSE_LINE.search(line)
        if match:
            cause = match.group(1).strip().rstrip(":")
    if not cause:
        # Older authoring guests printed RuntimeValidationError.detail without
        # the exception class. Preserve the most actionable deterministic
        # build blocker instead of replacing it with a generic validation label.
        actionable = (
            "no runnable shipped entrypoint was identified",
            "Cannot create a truthful test environment",
        )
        for line in text.splitlines():
            cleaned = line.strip().removeprefix("- ").strip()
            if any(marker in cleaned for marker in actionable):
                cause = cleaned
    inner = _GUEST_INNER_EXCEPTION.findall(text)
    if inner:
        name, detail = inner[-1]
        detail = detail.strip()
        if detail and detail not in cause:
            cause = (
                f"{cause}; agent: {name}: {detail}" if cause else f"{name}: {detail}"
            )
    return cause[:400]


# Where git reaches GitHub repositories.
GITHUB_GIT_URL = "https://github.com"
GIT_COMMAND_TIMEOUT_SECONDS = 300
# Credentials a URL in git's output may carry: https://user:secret@host.
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/@\s]+@")
# git's words for a source no retry can reach: a missing or unreadable repository,
# or a ref it does not have.
_GIT_REPOSITORY_REFUSED = (
    "repository not found",
    "could not read username",
    "authentication failed",
)
_GIT_REF_MISSING = (
    "couldn't find remote ref",
    "not our ref",
    "unadvertised object",
)


def _redact_git_output(detail: str, token: str) -> str:
    if token:
        detail = detail.replace(token, "[REDACTED]")
    return _URL_CREDENTIALS.sub("[REDACTED]@", detail)


def run_git(
    command: list[str], environment: Mapping[str, str], token: str
) -> tuple[int, str]:
    """Run one git command; on failure its output comes back with credentials redacted."""
    try:
        completed = subprocess.run(
            command,
            env=dict(environment),
            capture_output=True,
            text=True,
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HostedHarnessError(
            "github_clone_timed_out",
            f"git {command[3] if command[1] == '-C' else command[1]} did not finish in "
            f"{GIT_COMMAND_TIMEOUT_SECONDS // 60} minutes; GitHub may be slow or "
            "unreachable from the worker",
            status_code=504,
            retryable=True,
        ) from exc
    detail = completed.stderr or completed.stdout or "git failed"
    return completed.returncode, _redact_git_output(detail, token)


def github_checkout(
    repository: str, revision: str, checkout: Path, token: str
) -> dict[str, str]:
    """Fetch one revision of a GitHub repository into ``checkout`` and check it out. The
    installation token, when there is one, travels as a header and is never written to disk.
    Returns git's environment for further calls on the checkout."""
    if shutil.which("git") is None:
        # The default backend image ships without git (with perl it is
        # ~81 MB unpacked). futureagi/Dockerfile.oss --build-arg
        # WITH_GIT=true puts it back for GitHub sources.
        raise HostedHarnessError(
            "git_unavailable",
            "git is not installed in this backend image; rebuild it with "
            "--build-arg WITH_GIT=true to use GitHub sources",
            status_code=501,
            retryable=False,
        )
    environment = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        # A transfer stalled below 1 KB/s for a minute is dropped, not waited out.
        "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
        "GIT_HTTP_LOW_SPEED_TIME": "60",
        "GIT_CONFIG_COUNT": "1" if token else "0",
    }
    if token:
        # GitHub's git endpoint takes an installation token as Basic x-access-token; it
        # refuses Bearer, and git then reports a prompt it may not show.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        environment.update(
            {
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
        )
    commands = [
        ["git", "init", str(checkout)],
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "origin",
            f"{GITHUB_GIT_URL}/{repository}.git",
        ],
        ["git", "-C", str(checkout), "fetch", "--depth", "1", "origin", revision],
        ["git", "-C", str(checkout), "checkout", "--detach", "FETCH_HEAD"],
    ]
    for command in commands:
        returncode, detail = run_git(command, environment, token)
        if returncode:
            lowered = detail.lower()
            if any(words in lowered for words in _GIT_REPOSITORY_REFUSED):
                raise HostedHarnessError(
                    "github_repository_not_found",
                    f"repository {repository} was not found, or it is "
                    "private and the GitHub App is not installed on it",
                    status_code=422,
                )
            if any(words in lowered for words in _GIT_REF_MISSING):
                raise HostedHarnessError(
                    "github_ref_not_found",
                    f"{revision} is not a branch, tag or commit of {repository}",
                    status_code=422,
                )
            raise HostedHarnessError(
                "github_clone_failed",
                detail.strip()[:500],
                status_code=502,
                retryable=True,
            )
    return environment


_SOURCE_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SOURCE_REF = re.compile(r"^[A-Za-z0-9._/-]+$")


class _ArchiveSizeLimitExceeded(Exception):
    """Raised immediately when compressed archive output exceeds max_bytes."""


class _BoundedWriteStream:
    """Binary write wrapper that aborts as soon as written bytes exceed max_bytes."""

    def __init__(self, target: Any, max_bytes: int) -> None:
        self._target = target
        self._max_bytes = max_bytes
        self.written = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        size = len(data)
        if self.written + size > self._max_bytes:
            raise _ArchiveSizeLimitExceeded
        written = int(self._target.write(data))
        self.written += written
        return written

    def flush(self) -> None:
        self._target.flush()

    def tell(self) -> int:
        return self.written


def _fetched_ref_kind(checkout: Path, ref: str, pinned_commit: str) -> str:
    if pinned_commit:
        return "commit"
    if ref == "HEAD":
        return "branch"
    # FETCH_HEAD describes the ref selected by this fetch, even for a short
    # name. Ignore any additional tags fetched as not-for-merge.
    fetch_head = checkout / ".git" / "FETCH_HEAD"
    if not fetch_head.exists():
        return "revision"
    with fetch_head.open("rb") as fetched:
        for line in fetched:
            fields = line.split(b"\t", 2)
            if len(fields) == 3 and not fields[1]:
                if fields[2].startswith(b"branch '"):
                    return "branch"
                if fields[2].startswith(b"tag '"):
                    return "tag"
                break
    return "revision"


def _build_bounded_checkout_archive(
    checkout: Path,
    *,
    max_bytes: int,
    temp_dir: str,
    source_ref_kind: str = "",
) -> tuple[bytes, TreeSize]:
    """Compress a checkout directory into a spooled temp file, aborting at max_bytes."""
    spool_limit = min(8 * 1024 * 1024, max_bytes) if max_bytes > 0 else 0
    with tempfile.SpooledTemporaryFile(max_size=spool_limit, dir=temp_dir) as spool:
        bounded = _BoundedWriteStream(spool, max_bytes=max_bytes)
        try:
            with tarfile.open(fileobj=cast(IO[bytes], bounded), mode="w:gz") as tar:
                tar.add(
                    checkout,
                    arcname="source",
                    recursive=True,
                    filter=lambda entry: None if entry.name == "source/.git" else entry,
                )
                counts = TreeSize.from_members(tar.getmembers(), stop_at_limit=False)
        except _ArchiveSizeLimitExceeded as exc:
            details = {"source_ref_kind": source_ref_kind} if source_ref_kind else None
            raise HostedHarnessError(
                "source_archive_too_large",
                "The GitHub repository exceeds the hosted source size limit."
                " Upload only the agent's folder as an archive.",
                status_code=413,
                details=details,
            ) from exc
        spool.seek(0)
        return spool.read(), counts


def acquire_source_archive(
    organization_id: Any,
    workspace_id: Any,
    source: Mapping[str, Any],
    *,
    label: str,
    require_stored: bool = False,
) -> tuple[bytes, str]:
    """The ``source/``-rooted tar.gz of a job's or a version's source, and the commit
    it stands at (empty for an upload). A GitHub commit the workspace already stored
    is read from its archive; any other is cloned once and stored for it. With
    ``require_stored`` a clone that could not be stored is refused, to be retried."""
    kind = source["kind"]
    if kind in {"remote", "provider", "website"}:
        return _empty_source_archive(), ""
    if kind in {"archive", "bundle"}:
        return (
            load_source_archive(organization_id, source.get("archive_artifact_id")),
            "",
        )
    if kind != "github":
        raise HostedHarnessError(
            "archive_source_not_configured",
            "archive source acquisition requires a configured archive registry",
            status_code=422,
        )
    repository = str(source.get("repository") or "")
    ref = str(source.get("ref") or "HEAD")
    if not _SOURCE_REPOSITORY.fullmatch(repository):
        raise HostedHarnessError(
            "github_repository_invalid", "invalid GitHub repository"
        )
    if ".." in ref or not _SOURCE_REF.fullmatch(ref):
        raise HostedHarnessError("github_ref_invalid", "invalid GitHub ref")
    installation_id = None
    if source.get("visibility") == "private":
        from integrations.services.github_app import installation_connected

        installation_id = str(source.get("installation_id") or "")
        if not installation_connected(
            organization_id=organization_id,
            workspace_id=workspace_id,
            installation_id=installation_id,
        ):
            raise HostedHarnessError(
                "github_installation_not_connected",
                "Connect GitHub in Settings > Integrations before reading a"
                " private repository",
                status_code=422,
            )
    pinned_commit = str(source.get("commit_sha") or "").lower()
    if pinned_commit:
        stored = stored_commit_archive(
            organization_id=organization_id,
            workspace_id=workspace_id,
            repository=repository,
            commit_sha=pinned_commit,
        )
        if stored is not None:
            return stored, pinned_commit
    credential = nullcontext("")
    if installation_id is not None:
        credential = GitHubAppTokenProvider.from_settings().credential(installation_id)
    with (
        credential as token,
        tempfile.TemporaryDirectory(prefix=f"harness-source-{label}-") as temp,
    ):
        checkout = Path(temp) / "source"
        github_checkout(
            repository, str(source.get("commit_sha") or ref), checkout, token
        )
        completed = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        commit_sha = completed.stdout.strip().lower()
        expected = source.get("commit_sha")
        if expected and commit_sha != str(expected).lower():
            raise HostedHarnessError(
                "github_commit_mismatch",
                "resolved checkout does not match commit_sha",
                status_code=409,
            )
        source_ref_kind = _fetched_ref_kind(checkout, ref, pinned_commit)
        max_bytes = getattr(settings, "ALK_HOSTED_SOURCE_MAX_BYTES", 256 * 1024 * 1024)
        body, counts = _build_bounded_checkout_archive(
            checkout,
            max_bytes=max_bytes,
            temp_dir=temp,
            source_ref_kind=source_ref_kind,
        )
        keep_size(
            checkout_size_key(
                organization_id, workspace_id, installation_id, repository, commit_sha
            ),
            counts,
        )
        archived = store_commit_archive(
            organization_id=organization_id,
            workspace_id=workspace_id,
            repository=repository,
            commit_sha=commit_sha,
            body=body,
            counts=counts,
        )
        if require_stored and not archived:
            raise HostedHarnessError(
                "code_archive_not_stored",
                "The agent's code could not be stored; it is tried again",
                status_code=503,
                retryable=True,
            )
        return body, commit_sha


class HostedSourceAcquirer:
    _REPOSITORY = _SOURCE_REPOSITORY
    _REF = _SOURCE_REF

    def acquire(self, job: HostedHarnessJob) -> tuple[bytes, str]:
        return acquire_source_archive(
            job.organization_id,
            job.workspace_id,
            job.payload["source"],
            label=str(job.id),
        )


_ALLOWED_VAULT_SECRET_PURPOSES = frozenset(
    {"target_provider", "browser_provider", "target_site_login"}
)


def _check_secret_reference(alias: str, reference: Mapping[str, Any]) -> None:
    if reference["manager"] != "platform-vault":
        raise HostedHarnessError(
            "secret_manager_unsupported",
            f"unsupported secret manager for {alias}",
            status_code=422,
        )
    if reference["purpose"] not in _ALLOWED_VAULT_SECRET_PURPOSES:
        raise HostedHarnessError(
            "secret_purpose_invalid",
            f"secret {alias} has unsupported vault purpose {reference['purpose']!r}",
            status_code=422,
        )


def resolve_secret_reference(
    organization: Any,
    alias: str,
    reference: Mapping[str, Any],
    workspace: Any = ANY_WORKSPACE,
) -> str:
    """One platform-vault reference's value, read from the stored secrets.

    ``workspace``: where the value is used. A credential file staged in another
    workspace is not found there.
    """
    _check_secret_reference(alias, reference)
    if not staged_file_in_workspace(reference, workspace):
        raise HostedHarnessError(
            "secret_not_found",
            f"platform secret not found for alias {alias}",
            status_code=422,
        )
    query = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization,
        name=reference["key"],
    )
    version = reference.get("version")
    if version is not None:
        query = query.filter(version=version)
    secret = query.order_by("-created_at").first()
    if secret is None:
        raise HostedHarnessError(
            "secret_not_found",
            f"platform secret not found for alias {alias}",
            status_code=422,
        )
    return secret.get_value()


def mount_credential_files(sandbox, secret_values: dict[str, str]) -> list[str]:
    """Mount encrypted file envelopes; return only private paths, never file contents."""
    from simulate.services.harness_credentials import decode_credential_file

    paths = []
    for alias, secret_value in list(secret_values.items()):
        secret_file = decode_credential_file(secret_value)
        if secret_file is None:
            continue
        if secret_file[0] != alias:
            raise HostedHarnessError(
                "credential_file_invalid",
                "Credential file alias does not match",
                status_code=422,
            )
        path = f"/run/futureagi/credential-{alias}"
        sandbox.fs.upload_file(secret_file[1], path)
        result = sandbox.process.exec(f"chmod 0600 {shlex.quote(path)}", timeout=30)
        if result.exit_code:
            raise HostedHarnessError(
                "credential_file_mount_failed",
                "Credential file permissions could not be set",
                status_code=502,
            )
        secret_values[alias] = path
        paths.append(path)
    return paths


class PlatformSecretResolver:
    def resolve(
        self,
        job: HostedHarnessJob,
        *,
        agent_version_id: Any = None,
    ) -> dict[str, str]:
        from simulate.services.harness_agent_versions import (
            _version_values,
            environment_credential_values,
            pinned_credential_values,
        )
        from simulate.services.harness_build_questions import (
            verified_pending_agent_version,
        )
        from simulate.services.harness_credentials import is_names_only_ref

        # A job pinned to an agent version with its own credential set reads it; a
        # legacy or unpinned one reads the stored secrets its refs name.
        # If a secret build question minted a non-activated child version for relaunch,
        # resolve from that verified child version (same org + same agent_definition +
        # recorded in build_inputs) so both launch and log redaction see it.
        # Locals holding values are named for the error tracker's scrubber.
        pending_version = (
            verified_pending_agent_version(job) if agent_version_id is None else None
        )
        pinned_secrets = (
            _version_values(job.organization_id, pending_version.id)
            if pending_version is not None
            else None
        )
        if pinned_secrets is None:
            pinned_secrets = pinned_credential_values(
                job, agent_version_id=agent_version_id
            )
        secret_refs = (job.payload.get("agent") or {}).get("secret_refs") or {}
        environment_secrets = None
        if pinned_secrets is None and any(
            is_names_only_ref(reference) for reference in secret_refs.values()
        ):
            # Names-only refs no pin answers (an unpinned run, or versioning off):
            # the environment's default version holds their values.
            environment_secrets = (
                environment_credential_values(job, agent_version_id=agent_version_id)
                or {}
            )
        resolved_secrets: dict[str, str] = {}
        for alias, reference in secret_refs.items():
            if pinned_secrets is not None:
                _check_secret_reference(alias, reference)
                if alias in pinned_secrets:
                    resolved_secrets[alias] = pinned_secrets[alias]
                    continue
                if is_names_only_ref(reference):
                    raise HostedHarnessError(
                        "credential_unavailable",
                        f"the pinned agent version holds no value for {alias}",
                        status_code=422,
                    )
            elif environment_secrets is not None and is_names_only_ref(reference):
                _check_secret_reference(alias, reference)
                if alias not in environment_secrets:
                    raise HostedHarnessError(
                        "credential_unavailable",
                        f"the environment's agent version holds no value for {alias}",
                        status_code=422,
                    )
                resolved_secrets[alias] = environment_secrets[alias]
                continue
            resolved_secrets[alias] = resolve_secret_reference(
                job.organization, alias, reference, workspace=job.workspace
            )
        return resolved_secrets


def resolve_platform_simulator_secrets() -> dict[str, str]:
    """Resolve Future AGI-owned simulator credentials from process configuration.

    This deliberately has no job/request argument: callers cannot select, replace, or observe
    these values through the hosted API. The namespaced aliases prevent an agent's own provider
    key from colliding with the simulator provider key for the same vendor.
    """
    resolved: dict[str, str] = {}
    configured = getattr(settings, "ALK_HOSTED_SIMULATOR_SECRET_ENV", {})
    for alias, env_name in configured.items():
        value = str(os.getenv(str(env_name), "") or "")
        if value:
            resolved[str(alias)] = value

    adc_alias = "SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS_JSON"
    if adc_alias in configured and not resolved.get(adc_alias):
        adc_path = str(os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "") or "")
        if adc_path:
            try:
                resolved[adc_alias] = Path(adc_path).read_text(encoding="utf-8")
            except OSError as exc:
                raise HostedHarnessError(
                    "simulator_credentials_unavailable",
                    "configured platform Google credentials cannot be read",
                    status_code=500,
                ) from exc
    return resolved


def platform_dialer_status() -> dict[str, Any]:
    """Whether the platform can place an outbound PSTN call, and what is absent if not.

    A phone target is reached by dialling it over the platform's own LiveKit SIP trunk, so
    every input here is platform configuration the customer cannot supply or observe. Resolved
    through the same telephony map the launch sends to the guest, so readiness cannot claim a
    dialer the run will not find, nor deny one it will.
    """
    from simulate.services.phone_telephony import platform_phone_telephony

    missing = [name for name, value in platform_phone_telephony().items() if not value]
    return {"available": not missing, "missing": missing}


def attach_platform_simulator_secret_refs(
    payload: dict[str, Any], simulator_secrets: dict[str, str]
) -> dict[str, Any]:
    """Add value-free, internal refs only to the ephemeral sandbox job document."""
    dispatched = dict(payload)
    agent = dict(dispatched.get("agent") or {})
    refs = dict(agent.get("secret_refs") or {})
    for alias in simulator_secrets:
        refs[alias] = {
            "manager": "platform-config",
            "key": alias,
            "purpose": "simulator_provider",
        }
    agent["secret_refs"] = refs
    dispatched["agent"] = agent
    return dispatched


def _effective_metadata(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return surface-merged metadata without mutating ``payload``."""
    if (
        isinstance(payload.get("surface_overrides"), Mapping)
        and payload["surface_overrides"]
    ):
        from simulate.services.browser_surface import effective_surface_metadata

        return effective_surface_metadata(payload)
    metadata = payload.get("metadata")
    return metadata if isinstance(metadata, Mapping) else {}


def resolve_platform_browser_provider_secrets(
    payload: Mapping[str, Any],
) -> dict[str, str]:
    """Resolve Future AGI-managed cloud browser provider credentials from process config.

    Returns ``{}`` for non-remote jobs or when the job already supplies a user
    ``browser_provider`` secret ref for ``remote_browser["credential_alias"]``.
    Fails loud when a remote browser job has neither a user-supplied nor a
    platform-configured provider credential.
    """
    metadata = _effective_metadata(payload)
    remote_browser = metadata.get("remote_browser")
    if remote_browser is None:
        return {}
    if not isinstance(remote_browser, Mapping):
        raise HostedHarnessError(
            "browser_provider_config_invalid",
            "metadata.remote_browser must be an object",
            status_code=422,
        )
    provider = str(remote_browser.get("provider") or "").strip().lower()
    alias = str(remote_browser.get("credential_alias") or "").strip()
    custom_endpoint = remote_browser.get("endpoint")
    has_custom_endpoint = isinstance(custom_endpoint, str) and bool(
        custom_endpoint.strip()
    )
    if not provider:
        raise HostedHarnessError(
            "browser_provider_credentials_unavailable",
            "metadata.remote_browser requires provider",
            status_code=422,
        )
    if provider == "remote_cdp" and not alias:
        return {}
    if not alias:
        raise HostedHarnessError(
            "browser_provider_credentials_unavailable",
            "metadata.remote_browser requires provider and credential_alias",
            status_code=422,
        )
    secret_refs = (payload.get("agent") or {}).get("secret_refs") or {}
    if isinstance(secret_refs, Mapping) and alias in secret_refs:
        existing_ref = secret_refs[alias]
        if (
            isinstance(existing_ref, Mapping)
            and existing_ref.get("purpose") == "browser_provider"
        ):
            return {}
        raise HostedHarnessError(
            "browser_provider_credential_invalid",
            f"secret {alias} must have purpose 'browser_provider'",
            status_code=422,
        )
    # P0-1: NEVER send Future AGI-managed provider API keys to a customer-specified endpoint.
    if has_custom_endpoint and provider != "remote_cdp":
        raise HostedHarnessError(
            "browser_provider_endpoint_requires_customer_credential",
            (
                "A custom remote_browser.endpoint cannot use Future AGI-managed "
                "credentials; supply your own browser_provider secret ref."
            ),
            status_code=422,
        )
    configured = getattr(settings, "ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV", {}) or {}
    env_name = configured.get(provider)
    secret_value = str(os.getenv(str(env_name), "") or "") if env_name else ""
    if not secret_value:
        raise HostedHarnessError(
            "browser_provider_credentials_unavailable",
            (
                "no browser_provider credential supplied or configured for provider "
                f"{provider!r}"
            ),
            status_code=503 if env_name else 422,
        )
    return {alias: secret_value}


def attach_platform_browser_provider_secret_refs(
    payload: dict[str, Any],
    browser_provider_secrets: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Add value-free, internal browser_provider refs only to the ephemeral job document.

    When ``browser_provider_secrets`` is omitted, resolves platform-configured credentials
    from ``settings.ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV`` for ``metadata.remote_browser``
    unless the job already supplies a ``browser_provider`` secret ref for
    ``credential_alias``. Fails loud when neither user nor platform supplies the credential.
    """
    resolved = (
        resolve_platform_browser_provider_secrets(payload)
        if browser_provider_secrets is None
        else browser_provider_secrets
    )
    if not resolved:
        return dict(payload)
    dispatched = dict(payload)
    agent = dict(dispatched.get("agent") or {})
    refs = dict(agent.get("secret_refs") or {})
    for alias in resolved:
        existing = refs.get(alias)
        if (
            isinstance(existing, Mapping)
            and existing.get("purpose") == "browser_provider"
        ):
            continue
        refs[alias] = {
            "manager": "platform-config",
            "key": alias,
            "purpose": "browser_provider",
        }
    agent["secret_refs"] = refs
    dispatched["agent"] = agent
    return dispatched


# The decision whether a run exports to the agent's hidden simulation project is made once, at
# launch, and shipped in job.json; the sandbox repeats none of it. It never fails a launch.
_EXPORT_SNAPSHOTS_SETTING = "ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS"
# The listed snapshots whose hook can also measure an agent that traces nothing itself. An
# older hook would put our key on any exporter the agent aims at its own traces endpoint.
_MEASURE_SNAPSHOTS_SETTING = "ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS"
_EXPORT_SECRET_PURPOSE = "observability_export"
# Only the endpoints name where a customer's spans go; their headers are merged by the hook.
_OTEL_EXPORT_NAMES = frozenset(
    {"OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"}
)
# Customer Future AGI URLs or credentials conflict with traceAI export because
# simulation_mark.customer_code_environment sets FI_TRACES_URL and FI_BASE_URL
# to the collector host (FI_TRACES_URL for newer traceAI, FI_BASE_URL for older).
_TRACEAI_CUSTOMER_FI_EXACT = frozenset(
    {"FI_BASE_URL", "FI_TRACES_URL", "FI_API_KEY", "FI_SECRET_KEY"}
)
# The names the sandbox key ships under; no instrumenter reads them, so they never clash
# with a name the customer's own code or its libraries look up.
_INGEST_ALIAS_PREFIX = "FI_SIMULATION_INGEST_"
_INGEST_API_KEY_ALIAS = f"{_INGEST_ALIAS_PREFIX}API_KEY"
_INGEST_SECRET_KEY_ALIAS = f"{_INGEST_ALIAS_PREFIX}SECRET_KEY"
# Refusals that fire on every launch that was never meant to export: unbound, from an
# unlisted snapshot, a hosted agent, a traced agent with observability off, or an
# instrumentation the sandbox cannot measure. They log at info so the reasons someone running the
# platform can act on stand out at warning.
_QUIET_EXPORT_REASONS = frozenset(
    {
        "not_bound",
        "snapshot_unsupported",
        "not_source",
        "observability_off",
        "not_instrumented",
    }
)
_MARK_NAME = re.compile(r"(OTEL_|FI_SIMULATION_|FI_TRACES_URL$|FI_BASE_URL$)[A-Z0-9_]*")
# Credentials ride as sandbox secrets; a document that named them would put them in job.json.
_MARK_FORBIDDEN_NAMES = frozenset(
    {
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        _INGEST_API_KEY_ALIAS,
        _INGEST_SECRET_KEY_ALIAS,
    }
)
_MARK_MAX_ENTRIES = 10
_MARK_MAX_VALUE_LENGTH = 2048


class _ExportRefused(Exception):
    """The export is decided off; ``reason`` is the word the log line carries."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _ExportPlan:
    """What the launch writes once the guard has finished; the default writes nothing."""

    project_name: str | None = None
    collector_url: str | None = None
    export: str | None = None
    instrumentation: str | None = None
    # Not in the repr: a plan caught in a traceback or a frame dump must not print keys.
    secrets: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    egress_domains: frozenset[str] | None = None
    redaction_values: tuple[str, ...] = field(default=(), repr=False)


def _declares_customer_fi_for_traceai(declared: set[str]) -> bool:
    """Whether target_provider aliases declare Future AGI URLs or credentials that collide with traceAI export."""
    if declared & _TRACEAI_CUSTOMER_FI_EXACT:
        return True
    return any(
        alias.startswith("FI_")
        and not alias.startswith(_INGEST_ALIAS_PREFIX)
        and is_sensitive_environment_name(alias)
        for alias in declared
    )


def _bound_agent_definition(job: HostedHarnessJob, payload: Mapping[str, Any]):
    from django.core.exceptions import ValidationError

    from simulate.models import AgentDefinition
    from simulate.services.voice_binding import workspace_scope_q

    metadata = payload.get("metadata")
    agent_id = (
        metadata.get("agent_definition_id") if isinstance(metadata, Mapping) else None
    )
    if not agent_id:
        run_test = job.run_test
        agent_id = run_test.agent_definition_id if run_test is not None else None
    if not agent_id:
        raise _ExportRefused("not_bound")
    try:
        # The id may have come from the request, so it must belong to this job's tenant.
        agent = AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(job.workspace, job.organization_id),
            id=agent_id,
            organization=job.organization,
            deleted=False,
        ).first()
    except (ValueError, ValidationError):
        agent = None
    if agent is None:
        raise _ExportRefused("not_bound")
    return agent


def _listed_snapshots(setting: str) -> set[str]:
    return {name.strip() for name in getattr(settings, setting) if name.strip()}


def _is_code_source_payload(payload: Mapping[str, Any]) -> bool:
    source = payload.get("source")
    return isinstance(source, Mapping) and source.get("kind") in _CODE_SOURCE_KINDS


def _observability_requested(agent: Any, payload: Mapping[str, Any]) -> bool:
    metadata = payload.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get("observability_enabled") is True:
        return True
    provider = getattr(agent, "observability_provider", None)
    return bool(
        provider is not None
        and not getattr(provider, "deleted", False)
        and getattr(provider, "enabled", False)
    )


def _decide_observability_export(
    job: HostedHarnessJob,
    payload: Mapping[str, Any],
    *,
    selected_snapshot: str,
    allowed_domains: Iterable[str],
    max_egress_domains: int | None,
) -> _ExportPlan:
    if selected_snapshot not in _listed_snapshots(_EXPORT_SNAPSHOTS_SETTING):
        raise _ExportRefused("snapshot_unsupported")

    agent = _bound_agent_definition(job, payload)

    from simulate.services.agent_setup import launched_agent_summary

    # The setup of the version this run launches decides, not the newest one's: a traced
    # older version keeps its own observability switch when a newer one traces nothing.
    summary = launched_agent_summary(agent.id, agent_version_id=job.agent_version_id)
    # A code agent's first build may launch before any AgentVersionSetup row exists;
    # treat an unscanned code-source payload as a source build rather than refusing
    # silently as not_source.
    unscanned_source = summary.kind is None and _is_code_source_payload(payload)
    if summary.kind != "source" and not unscanned_source:
        raise _ExportRefused("not_source")
    # Decided before the hidden project or the key is made: on a snapshot that cannot measure,
    # an agent that traces nothing exports nothing, as before.
    if summary.instrumentation == "none" and selected_snapshot not in _listed_snapshots(
        _MEASURE_SNAPSHOTS_SETTING
    ):
        if unscanned_source and _observability_requested(agent, payload):
            raise _ExportRefused("setup_pending")
        raise _ExportRefused("not_instrumented")
    # A traced agent exports what its own setup records, prompts and replies included, so its
    # observability switch still decides. An untraced agent is measured whatever the switch
    # says: the sandbox records its models, tokens and timing only, never prompts or replies.
    if summary.instrumentation != "none":
        provider = agent.observability_provider
        if provider is None or provider.deleted or not provider.enabled:
            raise _ExportRefused("observability_off")
        # The row only gates the export: spans go to the hidden project, never to this one.
        project = provider.project
        if project.deleted or project.organization_id != job.organization_id:
            raise _ExportRefused("observability_off")
    from tracer.services.simulation_project import ensure_simulation_project

    # A failure to make the project escapes to the guard, which logs the exception's class.
    hidden = ensure_simulation_project(agent)
    if hidden.workspace_id is None:
        raise _ExportRefused("no_workspace")

    # Trailing slashes are cut so the traces path is never appended to a double slash.
    collector_url = _sandbox_collector_url().rstrip("/")
    try:
        parsed = urlparse(collector_url)
    except ValueError:
        parsed = None
    # The traces path is appended to this address, so it needs a scheme as well as a host.
    host = (parsed.hostname or "").lower().rstrip(".") if parsed else ""
    if not host or parsed.scheme not in {"http", "https"}:
        raise _ExportRefused("no_collector")
    # The address is written into job.json, so it must not carry a credential.
    if parsed.username or parsed.password:
        raise _ExportRefused("no_collector")
    # A sandbox must not reach a private host just because the operator's base URL names one.
    try:
        _validate_egress_host(host)
    except HostedHarnessError:
        raise _ExportRefused("no_collector") from None

    refs = (payload.get("agent") or {}).get("secret_refs") or {}
    declared = {
        str(alias).upper()
        for alias, ref in refs.items()
        if isinstance(ref, Mapping) and ref.get("purpose") == "target_provider"
    }
    instrumentation = summary.instrumentation
    if instrumentation == "opentelemetry":
        if declared & _OTEL_EXPORT_NAMES:
            raise _ExportRefused("customer_configuration")
    elif instrumentation == "traceai":
        if declared & _OTEL_EXPORT_NAMES or _declares_customer_fi_for_traceai(declared):
            raise _ExportRefused("customer_configuration")
    elif instrumentation != "none":
        raise _ExportRefused("not_instrumented")
    # An agent that traces nothing itself is measured by the sandbox: its model SDKs'
    # instrumentors export, through a provider of the sandbox's own, to a name no agent reads,
    # so an endpoint the agent set for its own exporters is left as it is.
    # A customer value under one of our names would be overwritten by the sandbox key.
    if any(alias.startswith(_INGEST_ALIAS_PREFIX) for alias in declared):
        raise _ExportRefused("customer_configuration")

    from tracer.services.collector_ingest import get_or_create_export_credentials

    try:
        credentials = get_or_create_export_credentials(
            organization_id=str(job.organization_id),
            workspace_id=str(hidden.workspace_id),
            agent_definition_id=str(agent.id),
        )
    except Exception:  # noqa: BLE001 - the reason word is all the log may carry
        raise _ExportRefused("no_key") from None
    if credentials is None or not (credentials.api_key and credentials.secret_key):
        raise _ExportRefused("no_key")
    # A disabled or deleted key stops the export; its pair never reaches the sandbox.
    if not credentials.enabled:
        raise _ExportRefused("key_disabled")

    # The key and the hidden project, both made on first use, may remain when the cap refuses;
    # nothing of the launch is written yet.
    egress_domains = _compact_egress_domains({*allowed_domains, host})
    if max_egress_domains is not None and len(egress_domains) > max_egress_domains:
        raise _ExportRefused("egress_cap")

    return _ExportPlan(
        project_name=hidden.name,
        collector_url=collector_url,
        export="our_keys",
        instrumentation=instrumentation,
        secrets=(
            (_INGEST_API_KEY_ALIAS, credentials.api_key),
            (_INGEST_SECRET_KEY_ALIAS, credentials.secret_key),
        ),
        egress_domains=frozenset(egress_domains),
        redaction_values=(credentials.api_key, credentials.secret_key),
    )


def _plan_observability_export(
    job: HostedHarnessJob,
    payload: Mapping[str, Any],
    *,
    selected_snapshot: str,
    allowed_domains: Iterable[str],
    max_egress_domains: int | None,
) -> _ExportPlan:
    """Decide the export without writing anything; any failure means no export."""
    try:
        return _decide_observability_export(
            job,
            payload,
            selected_snapshot=selected_snapshot,
            allowed_domains=allowed_domains,
            max_egress_domains=max_egress_domains,
        )
    except _ExportRefused as refusal:
        reason = refusal.reason
        quiet = reason in _QUIET_EXPORT_REASONS
    except Exception as exc:  # noqa: BLE001 - an export never fails a launch
        reason = type(exc).__name__
        quiet = False
    log = structlog_logger.info if quiet else structlog_logger.warning
    log("observability_export_unavailable", job_id=str(job.id), reason=reason)
    return _ExportPlan()


def _mark_is_acceptable(mark: Any) -> bool:
    if not isinstance(mark, dict) or len(mark) > _MARK_MAX_ENTRIES:
        return False
    for name, value in mark.items():
        if not isinstance(name, str) or not isinstance(value, str):
            return False
        if name in _MARK_FORBIDDEN_NAMES or not _MARK_NAME.fullmatch(name):
            return False
        if len(value) > _MARK_MAX_VALUE_LENGTH:
            return False
        if not (value.isascii() and value.isprintable()):
            return False
    return True


# A model base URL the agent declares under a provider's or an LLM name. Its host is where the
# agent's model calls go, so the sandbox counts a request there outside a measured SDK call as a
# model call it did not measure. Other URLs (a database, a tool's API) are not model hosts.
_MODEL_BASE_URL_ALIAS = re.compile(
    r"(?:[A-Z0-9]+_)*(?:OPENAI|AZURE_OPENAI|ANTHROPIC|LLM|MODEL|GEMINI|GOOGLE_GENAI"
    r"|GOOGLE_GENERATIVE_AI|MISTRAL"
    r"|GROQ|COHERE|DEEPSEEK|OPENROUTER|LITELLM|TOGETHER|FIREWORKS|XAI|PERPLEXITY)"
    r"_(?:API_)?(?:BASE_URL|BASE|ENDPOINT|URL|HOST)"
)
_EXACT_MODEL_SECRET_ALIASES = frozenset(
    {
        *AGENTCC_BASE_ALIASES,
        "AGENTCC_API_KEY",
        *OPENAI_BASE_ALIASES,
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
        "OPENAI_PROJECT",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_ENDPOINT",
        "AZURE_OPENAI_BASE_URL",
        "AZURE_OPENAI_API_BASE",
        *ANTHROPIC_BASE_ALIASES,
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        *GOOGLE_GENERATIVE_AI_BASE_ALIASES,
        "VERTEX_API_KEY",
        "VERTEX_PROJECT",
        "VERTEX_LOCATION",
        "VERTEXAI_API_KEY",
        "VERTEXAI_PROJECT",
        "VERTEXAI_LOCATION",
        "GOOGLE_CLOUD_LOCATION",
        "CLOUD_ML_REGION",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "LITELLM_API_KEY",
        "LITELLM_BASE_URL",
        "LITELLM_PROXY_API_KEY",
        "LITELLM_PROXY_URL",
        "LLM_API_KEY",
        "LLM_BASE_URL",
    }
)


def _is_target_model_secret(alias: str) -> bool:
    """True when ``alias`` is an exact model-provider credential that must not reach
    the agent on a Path B run."""
    return str(alias).upper() in _EXACT_MODEL_SECRET_ALIASES


def _model_hosts(
    secrets_map: Mapping[str, Any],
    simulator_env: Mapping[str, Any],
    payload: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """The hosts the agent's model calls go to that the sandbox would not know as model
    APIs: the platform's model gateway, and the host of any model base URL the agent
    declares, in the run's resolved secrets, its non-secret environment values or the
    agent's config.

    Only hostnames, and only for measurement: nothing here widens what the sandbox may
    reach.
    """
    payload = payload or {}
    declared = (
        secrets_map,
        (payload.get("source") or {}).get("environment_values"),
        (payload.get("agent") or {}).get("config"),
    )
    hosts = {_hostname_from_url(simulator_env.get("AGENTCC_BASE_URL"))}
    hosts.update(
        _hostname_from_url(value)
        for values in declared
        if isinstance(values, Mapping)
        for alias, value in values.items()
        if _MODEL_BASE_URL_ALIAS.fullmatch(str(alias).upper())
    )
    return tuple(
        sorted({wire for host in hosts if host and (wire := _wire_host(host))})
    )


def _wire_host(host: str) -> str | None:
    """The host as a request names it: an internationalized name as its IDNA A-label,
    since the run's mark carries ASCII only, or None when it has no such form. One host
    that cannot be written so is left out; it never costs the run its mark."""
    try:
        wire = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    return wire if wire.isascii() and wire.isprintable() else None


def _is_model_api_host(host: str) -> bool:
    """True when ``host`` is a Vertex, Gemini, or default gateway model-API host that
    must stay closed to the agent on a Path B run even if kept credentials or the
    customer egress list mention it."""
    normalized = str(host or "").strip().lower()
    return (
        normalized == "aiplatform.googleapis.com"
        or normalized.endswith("-aiplatform.googleapis.com")
        or (
            normalized.startswith("aiplatform.")
            and normalized.endswith(".rep.googleapis.com")
        )
        or normalized == "generativelanguage.googleapis.com"
        or normalized == AGENTCC_DEFAULT_HOST
    )


def _simulation_mark(
    job: Any,
    plan: _ExportPlan | None = None,
    *,
    model_hosts: Iterable[str] = (),
) -> tuple[dict[str, str], bool]:
    """The environment dictionary for this run, and whether it may be used.

    Unusable means an empty dictionary and ``False``; the launch goes on unmarked.
    """
    plan = plan or _ExportPlan()
    try:
        from tracer.services.simulation_mark import customer_code_environment

        mark = customer_code_environment(
            organization_id=str(job.organization_id),
            job_id=str(job.id),
            run_id=str(job.run_id),
            run_test_id=None if job.run_test_id is None else str(job.run_test_id),
            test_execution_id=(
                None if job.test_execution_id is None else str(job.test_execution_id)
            ),
            project_name=plan.project_name,
            collector_url=plan.collector_url,
            export=plan.export,
            instrumentation=plan.instrumentation,
            model_hosts=model_hosts,
        )
    except Exception:  # noqa: BLE001 - the mark never fails a launch
        structlog_logger.warning(
            "simulation_mark_unavailable", job_id=str(job.id), reason="raised"
        )
        return {}, False
    if not _mark_is_acceptable(mark):
        structlog_logger.warning(
            "simulation_mark_unavailable", job_id=str(job.id), reason="invalid"
        )
        return {}, False
    return mark, True


def _with_simulation_mark(
    payload: Mapping[str, Any], mark: Mapping[str, str]
) -> dict[str, Any]:
    """A copy of the document that carries the mark and the actors switch, replacing any value already there."""
    from simulate.services.harness_versioning.versions import actors_enabled

    document = dict(payload)
    metadata = dict(document.get("metadata") or {})
    metadata["customer_code_environment"] = dict(mark)
    # Every job document says whether the harness may author, play and apply actors and test conditions.
    on = actors_enabled()
    metadata["actors"] = {
        "enabled": on,
        "share": list(settings.HARNESS_ACTORS_SHARE) if on else [0.0, 0.0],
    }
    document["metadata"] = metadata
    return document


def _remote_browser_provider_hosts(
    metadata: Mapping[str, Any] | None,
) -> frozenset[str]:
    """Return normalized cloud browser provider API/WSS hostnames for sandbox egress."""
    if not isinstance(metadata, Mapping) or not metadata.get("remote_browser"):
        return frozenset()
    return frozenset(_normalize_egress_domains(remote_browser_egress_domains(metadata)))


def _agent_egress_domains(
    allowed_domains: Iterable[str],
    provider_hosts: Iterable[str],
) -> set[str]:
    """Return agent-visible egress hosts with cloud browser provider hosts excluded (K3)."""
    excluded = _normalize_egress_domains(provider_hosts)
    if not excluded:
        return set(allowed_domains)
    agent_domains: set[str] = set()
    for domain in allowed_domains:
        if domain in excluded:
            continue
        if domain.startswith("*.") and len(domain) > 2:
            suffix = f".{domain[2:]}"
            if any(host.endswith(suffix) for host in excluded):
                continue
        agent_domains.add(domain)
    return agent_domains


def _with_egress_allowed_hosts(
    payload: Mapping[str, Any], allowed_domains: Iterable[str] | None
) -> dict[str, Any]:
    """A copy of the document naming the hosts the sandbox allows, so the harness points the agent at a proxy that
    refuses and logs every other host.

    Cloud browser provider API/WSS hosts are never exposed in the agent proxy's allowlist (K3).
    Passing ``None`` explicitly sets ``metadata.egress_allowed_hosts`` to ``None`` so the guest
    harness does not fall back to ``security.allowed_egress_domains`` when egress is unrestricted.
    """
    document = dict(payload)
    metadata = dict(document.get("metadata") or {})
    if allowed_domains is None:
        metadata["egress_allowed_hosts"] = None
    else:
        provider_hosts = _remote_browser_provider_hosts(metadata)
        agent_domains = (
            _agent_egress_domains(allowed_domains, provider_hosts)
            if provider_hosts
            else allowed_domains
        )
        metadata["egress_allowed_hosts"] = sorted(agent_domains)
    document["metadata"] = metadata
    return document


def _with_browser_allowed_sites(
    payload: Mapping[str, Any], sites: Iterable[str]
) -> dict[str, Any]:
    """A copy of the document naming the sites the kit's browser may open, and only those.

    The key is the platform's to set: without sites it is removed, so a value sent in a request's
    metadata never reaches the kit.
    """
    document = dict(payload)
    metadata = dict(document.get("metadata") or {})
    metadata.pop("browser_allowed_sites", None)
    sites = list(sites)
    if sites:
        metadata["browser_allowed_sites"] = sites
    document["metadata"] = metadata
    return document


def _with_used_scenario_keys(
    payload: Mapping[str, Any], job: HostedHarnessJob
) -> dict[str, Any]:
    """A copy of the document carrying every key the environment has given a scenario, a
    dropped one's included, so the harness never gives one to a new scenario and the new
    scenario never inherits another's row and run history."""
    from simulate.models import HostedHarnessScenario

    document = dict(payload)
    if not isinstance(job, HostedHarnessJob):
        return document
    owner = job.environment or job
    rows = HostedHarnessScenario.all_objects.filter(job_id=owner.id).exclude(
        scenario_key=""
    )
    if owner.environment_id is None and owner.state != HostedHarnessJob.State.COMPLETED:
        # A build that never finished: an earlier attempt indexed these as it wrote them, and
        # nothing ran them. The attempt starting now writes the suite again, so a case it writes
        # under the same name is that case under its own key, not a copy under a numbered one.
        rows = rows.exclude(
            scenario__isnull=True,
            dataset_row__isnull=True,
            call_execution__isnull=True,
        )
    metadata = dict(document.get("metadata") or {})
    metadata["used_scenario_keys"] = sorted(
        set(rows.values_list("scenario_key", flat=True))
    )
    document["metadata"] = metadata
    return document


def attach_observability_export_secret_refs(
    payload: dict[str, Any], aliases: Iterable[str]
) -> dict[str, Any]:
    """Add value-free refs for the export's aliases to the ephemeral job document only."""
    dispatched = dict(payload)
    agent = dict(dispatched.get("agent") or {})
    refs = dict(agent.get("secret_refs") or {})
    for alias in aliases:
        refs[alias] = {
            "manager": "platform-config",
            "key": alias,
            "purpose": _EXPORT_SECRET_PURPOSE,
        }
    agent["secret_refs"] = refs
    dispatched["agent"] = agent
    return dispatched


def _with_policy_endpoint(
    payload: Mapping[str, Any],
    base_url: str,
    url_mode: str = "header",
    *,
    model: str | None = None,
) -> dict[str, Any]:
    """A copy of the document naming the trainer's endpoint and a value-free ref for its key,
    which ALK hands only to the relay in front of the agent (RL path B)."""
    from simulate.services.rl_runs import POLICY_SECRET_ALIAS, POLICY_SECRET_PURPOSE

    document = dict(payload)
    metadata = dict(document.get("metadata") or {})
    endpoint: dict[str, Any] = {"base_url": base_url}
    if url_mode and url_mode != "header":
        endpoint["url_mode"] = url_mode
    if model:
        endpoint["model"] = model
    metadata["policy_endpoint"] = endpoint
    document["metadata"] = metadata

    preserved_purposes = frozenset(
        {"simulator_provider", _EXPORT_SECRET_PURPOSE, POLICY_SECRET_PURPOSE}
    )

    def _filtered_refs(refs: Mapping[str, Any] | None) -> dict[str, Any]:
        return {
            alias: ref
            for alias, ref in (refs or {}).items()
            if (isinstance(ref, Mapping) and ref.get("purpose") in preserved_purposes)
            or not _is_target_model_secret(alias)
        }

    agent = dict(document.get("agent") or {})
    agent["secret_refs"] = {
        **_filtered_refs(agent.get("secret_refs")),
        POLICY_SECRET_ALIAS: {
            "manager": "platform-config",
            "key": POLICY_SECRET_ALIAS,
            "purpose": POLICY_SECRET_PURPOSE,
        },
    }
    document["agent"] = agent
    for container_key in ("agents", "services"):
        entries = document.get(container_key)
        if isinstance(entries, list):
            document[container_key] = [
                {
                    **entry,
                    "secret_refs": _filtered_refs(entry.get("secret_refs")),
                }
                if isinstance(entry, Mapping) and "secret_refs" in entry
                else entry
                for entry in entries
            ]
        elif isinstance(entries, Mapping):
            document[container_key] = {
                name: (
                    {
                        **entry,
                        "secret_refs": _filtered_refs(entry.get("secret_refs")),
                    }
                    if isinstance(entry, Mapping) and "secret_refs" in entry
                    else entry
                )
                for name, entry in entries.items()
            }
    return document


def _ingest_key_values(organization_id: Any) -> tuple[str, ...]:
    """Every ingest key's two values, switched off, deleted or not; read and never created."""
    from accounts.models.user import OrgApiKey

    # A key switched off or deleted mid-run may still be in a sandbox that another worker
    # polls. The base manager, because the others hide deleted rows or filter by the
    # request's workspace.
    rows = OrgApiKey._base_manager.filter(
        organization_id=organization_id, type="ingest"
    ).values_list("api_key", "secret_key")
    return tuple(value for row in rows for value in row if value)


_MAX_EGRESS_DOMAINS = 20
# RFC 1918 / loopback / link-local prefixes that must never appear in egress.
_PRIVATE_HOST_PATTERNS = re.compile(
    r"^(10\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.|127\.|0\.|"
    r"169\.254\.|localhost$|.*\.localhost$|host\.docker\.internal$|"
    r"host\.containers\.internal$|(?:.*\.)?docker\.internal$|"
    r"(?:.*\.)?containers\.internal$|metadata\.google\.internal$)"
)
_EGRESS_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
# Multi-label DNS hostnames and subdomain wildcards (`*.a.b`), excluding bare
# `*`, bare-TLD wildcards (`*.com`), commas, single-label names, and bad labels.
_EGRESS_HOSTNAME_PATTERN = re.compile(
    rf"^(?:\*\.)?(?:{_EGRESS_DNS_LABEL}\.)+{_EGRESS_DNS_LABEL}$"
)
_GOOGLE_REGION = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
# Vertex AI multi-region locations are served from their own hosts, not "{location}-aiplatform".
_VERTEX_MULTI_REGION_LOCATIONS = frozenset({"eu", "us"})


def _normalize_egress_domains(domains: Iterable[str]) -> set[str]:
    """Normalize, deduplicate, and wildcard-minimize an egress domain collection.

    Daytona treats ``*.example.com`` as a domain policy for subdomains below the
    apex, but not for the apex itself. Keep wildcard entries themselves intact
    while removing only concrete hosts covered by one of those entries.
    """
    normalized = {
        domain.strip().lower().rstrip(".")
        for domain in domains
        if isinstance(domain, str) and domain.strip().rstrip(".")
    }
    wildcard_suffixes = {
        domain[2:]
        for domain in normalized
        if domain.startswith("*.") and _EGRESS_HOSTNAME_PATTERN.fullmatch(domain)
    }
    return {
        domain
        for domain in normalized
        if domain.startswith("*.")
        or not _EGRESS_HOSTNAME_PATTERN.fullmatch(domain)
        or not any(domain.endswith(f".{suffix}") for suffix in wildcard_suffixes)
    }


_PRE_RUNTIME_STAGES = frozenset(
    {"queued", "admitted", "acquiring_source", "understanding_agent"}
)


def _mark_stage(job: HostedHarnessJob, stage: str) -> None:
    """Advance ``current_stage`` through the platform-side steps that precede guest events.

    The guest owns the stage once its event channel starts, so this only moves forward
    while the job is still in a pre-runtime stage; it never regresses a guest-reported one.
    """
    if job.current_stage == stage or job.current_stage not in _PRE_RUNTIME_STAGES:
        return
    job.current_stage = stage
    job.content_updated_at = timezone.now()
    job.save(update_fields=["current_stage", "content_updated_at", "updated_at"])


def _hostname_from_url(value: Any) -> str | None:
    """Extract a normalized hostname from an URL or host-like value."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    # ``urlparse`` only fills ``hostname`` for a netloc. The ``//`` form lets
    # us accept a host-like value while retaining normal URL parsing.
    candidate = raw if "://" in raw or raw.startswith("//") else f"//{raw}"
    try:
        hostname = urlparse(candidate).hostname
    except ValueError:
        return None
    if not hostname:
        return None
    return hostname.strip().lower().rstrip(".") or None


def _config_value(config: Mapping[str, Any], *names: str) -> str | None:
    wanted = {name.lower() for name in names}
    for key, value in config.items():
        if str(key).lower() in wanted and isinstance(value, str):
            candidate = value.strip()
            if candidate:
                return candidate
    return None


def _add_livekit_host(domains: set[str], host: str | None) -> None:
    if not host:
        return
    domains.add(host)
    if _EGRESS_HOSTNAME_PATTERN.fullmatch(host) and not host.startswith("*."):
        if host.endswith(".livekit.cloud"):
            domains.update({"*.livekit.cloud", "*.turn.livekit.cloud"})
        elif host == "livekit-eu.futureagi.com":
            # Self-hosted server: rtc.turn_servers (coturn) and built-in TURN domain.
            domains.update({"coturn.turn-eu.futureagi.com", "turn-eu.futureagi.com"})


def _runs_hosted_entrypoint(
    *, own_command: Any, release: Any, validation: bool, reviewed: Any
) -> bool:
    """Whether a launch's steps end with the hosted entrypoint: a release run's do, and
    a build's that is neither a validation nor a reviewed build. An adaptation, a design
    and a copy (``own_command``) run only their own command."""
    if own_command is not None:
        return False
    return release is not None or (not validation and not reviewed)


def _launch_may_place_calls(
    *, runs_entrypoint: bool, own_command: Any, validation: bool, reads_only: bool
) -> bool:
    """Whether a launch's steps may place a call, so its sandbox may need platform
    telephony. The hosted entrypoint places a run's calls, and a validation that
    certifies or proves may place some. A validation that only reads its agent, an
    adaptation, a design, a copy and a reviewed build place none."""
    return runs_entrypoint or (own_command is None and validation and not reads_only)


def _effective_connector(
    payload: Mapping[str, Any], secrets_map: Mapping[str, Any]
) -> str:
    """The connector a launch treats the job as: the stored one.

    ``auto`` still resolves to LiveKit from a LiveKit URL, as before. It never
    resolves to Vapi or Retell from credential names: admission stores those
    connectors (``resolve_detected_connector``), and a stored ``auto`` job that
    carries their keys is refused at launch (``_explicit_connector_refusal``).
    """
    agent = payload.get("agent") or {}
    connector = str(agent.get("connector") or "auto").strip().lower()
    if connector != "auto":
        return connector
    config = agent.get("config") or {}
    if not isinstance(config, Mapping):
        config = {}
    aliases = {str(name).upper() for name in secrets_map}
    if "LIVEKIT_URL" in aliases or _config_value(config, "livekit_url", "LIVEKIT_URL"):
        return "livekit"
    return connector


# Voice provider keys a launch once read a connector from, with the provider's name.
_VOICE_PROVIDER_KEYS = {"VAPI_API_KEY": "Vapi", "RETELL_API_KEY": "Retell"}


def _explicit_connector_refusal(
    payload: Mapping[str, Any], secrets_map: Mapping[str, Any]
) -> HostedHarnessError | None:
    """The refusal for a job stored on ``auto`` whose credentials a launch once read
    as Vapi or Retell; ``None`` for every other job.

    Such a job would get none of the telephony its calls need, so it is refused
    before any sandbox exists. A LiveKit URL still decides first, as before, and an
    ``auto`` job without these keys launches as it did.
    """
    if _effective_connector(payload, secrets_map) != "auto":
        return None
    aliases = {str(name).upper() for name in secrets_map}
    for alias, provider in _VOICE_PROVIDER_KEYS.items():
        if alias in aliases:
            return HostedHarnessError(
                "explicit_connector_required",
                f"This agent has {provider} credentials, but its connector is set "
                f"to automatic, so this run can't place {provider} calls and wasn't "
                f"started. These agents can't run {provider} calls until an upcoming "
                "update. Contact support if you need it sooner.",
                status_code=422,
                retryable=False,
            )
    return None


def _provider_egress_inputs(
    payload: Mapping[str, Any], target_secrets: Mapping[str, Any]
) -> Mapping[str, Any]:
    """The target credentials provider hosts are derived from.

    A job stored on ``auto`` opens no Vapi or Retell host for a credential's name
    alone. An explicit connector keeps every host its credentials imply.
    """
    agent = payload.get("agent") or {}
    if str(agent.get("connector") or "auto").strip().lower() != "auto":
        return target_secrets
    return {
        name: value
        for name, value in target_secrets.items()
        if str(name).upper().removeprefix("SIMULATOR_") not in _VOICE_PROVIDER_KEYS
    }


def _webrtc_egress_cidrs(
    payload: Mapping[str, Any], secrets_map: Mapping[str, Any]
) -> tuple[str, ...]:
    if _effective_connector(payload, secrets_map) not in {
        "livekit",
        "vapi",
        "retell",
        "phone",
    }:
        return ()
    return tuple(sorted(getattr(settings, "ALK_HOSTED_WEBRTC_EGRESS_CIDRS", []) or []))


def _connector_egress_domains(
    payload: Mapping[str, Any], secrets_map: Mapping[str, Any]
) -> set[str]:
    """Return connector infrastructure hosts implied by resolved run inputs.

    Provider-owned dynamic call-control hosts use the provider's domain policy;
    custom endpoints must be explicitly configured.
    """
    agent = payload.get("agent") or {}
    connector = _effective_connector(payload, secrets_map)
    config = agent.get("config") or {}
    if not isinstance(config, Mapping):
        config = {}
    domains: set[str] = set()

    if connector == "livekit":
        livekit_url = None
        for alias, value in secrets_map.items():
            if str(alias).upper() == "LIVEKIT_URL" and isinstance(value, str):
                if value.strip():
                    livekit_url = value.strip()
                    break
        if livekit_url is None:
            livekit_url = _config_value(config, "livekit_url", "LIVEKIT_URL")
        _add_livekit_host(domains, _hostname_from_url(livekit_url))
    elif connector == "vapi":
        domains.add("*.vapi.ai")
        for name in (
            "api_base_url",
            "VAPI_API_BASE_URL",
            "api_url",
            "vapi_api_url",
            "websocket_url",
            "websocket_call_url",
            "websocketcallurl",
            "websocketCallUrl",
        ):
            value = _config_value(config, name)
            host = _hostname_from_url(value)
            if host:
                domains.add(host)
    elif connector in {"retell", "retell_chat"}:
        domains.add("api.retellai.com")
        domains.add("turn.retellai.com")
        api_url = _config_value(
            config, "api_url", "api_base_url", "retell_api_url", "RETELL_API_URL"
        )
        api_host = _hostname_from_url(api_url)
        if api_host:
            domains.add(api_host)
        livekit_url = _config_value(
            config,
            "livekit_url",
            "LIVEKIT_URL",
            "retell_livekit_url",
            "RETELL_LIVEKIT_URL",
        )
        if livekit_url is None:
            livekit_url = getattr(
                settings,
                "RETELL_LIVEKIT_URL",
                "wss://retell-ai-4ihahnq7.livekit.cloud",
            )
        _add_livekit_host(domains, _hostname_from_url(livekit_url))
    elif connector == "cua_endpoint":
        source = payload.get("source") or {}
        if isinstance(source, Mapping):
            endpoint_host = _hostname_from_url(source.get("endpoint"))
            if endpoint_host:
                domains.add(endpoint_host)
    elif connector in {"http", "chat_endpoint"}:
        target_url = _config_value(
            config, "url", "endpoint", "endpoint_url", "source_target_id"
        )
        target_host = _hostname_from_url(target_url)
        if target_host:
            domains.add(target_host)
    return domains


def _validate_egress_host(domain: str) -> None:
    normalized = domain.strip().lower().rstrip(".")
    if not normalized or normalized != domain.lower().rstrip("."):
        raise HostedHarnessError(
            "egress_domain_invalid",
            f"invalid egress host {domain!r}",
            status_code=400,
        )
    is_wildcard = normalized.startswith("*.")
    host = normalized[2:] if is_wildcard else normalized
    address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if is_wildcard:
            raise HostedHarnessError(
                "egress_domain_invalid",
                f"invalid egress host {domain!r}",
                status_code=400,
            )
        mapped = (
            address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
        )
        targets: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...] = (
            (address, mapped) if mapped is not None else (address,)
        )
        if any(
            item.is_private
            or item.is_loopback
            or item.is_link_local
            or item.is_unspecified
            or item.is_reserved
            or item.is_multicast
            for item in targets
        ):
            raise HostedHarnessError(
                "egress_domain_private",
                f"private/reserved host {domain!r} is not allowed in egress",
                status_code=400,
            )
        return
    if host == "localhost":
        raise HostedHarnessError(
            "egress_domain_private",
            f"private/reserved host {domain!r} is not allowed in egress",
            status_code=400,
        )
    if (
        len(host) > 253
        or not _EGRESS_HOSTNAME_PATTERN.fullmatch(normalized)
        or host.rsplit(".", 1)[-1].isdigit()
    ):
        raise HostedHarnessError(
            "egress_domain_invalid",
            f"invalid egress host {domain!r}",
            status_code=400,
        )
    if _PRIVATE_HOST_PATTERNS.match(host):
        raise HostedHarnessError(
            "egress_domain_private",
            f"private/reserved host {domain!r} is not allowed in egress",
            status_code=400,
        )


def _validate_egress_domains(domains: list[str]) -> None:
    """Reject customer egress lists exceeding the input cap or private hosts."""
    if len(domains) > _MAX_EGRESS_DOMAINS:
        raise HostedHarnessError(
            "egress_domain_limit_exceeded",
            f"at most {_MAX_EGRESS_DOMAINS} egress domains allowed, got {len(domains)}",
            status_code=400,
        )
    for domain in _normalize_egress_domains(domains):
        _validate_egress_host(domain)


def _compact_egress_domains(domains: Iterable[str]) -> set[str]:
    """Normalize and losslessly deduplicate wildcard-covered egress subdomains."""
    return _normalize_egress_domains(domains)


def _validate_resolved_egress_domains(
    domains: Iterable[str],
    *,
    max_domains: int | None = _MAX_EGRESS_DOMAINS,
) -> set[str]:
    """Enforce the selected sandbox provider's resolved-domain limit and host rules."""
    normalized = _normalize_egress_domains(domains)
    for domain in normalized:
        _validate_egress_host(domain)
    compacted = _compact_egress_domains(normalized)
    if max_domains is not None and len(compacted) > max_domains:
        raise HostedHarnessError(
            "egress_domain_limit_exceeded",
            "resolved sandbox egress requires "
            f"{len(compacted)} domains after normalization; "
            f"the selected sandbox provider supports at most {max_domains}. "
            "Reduce security.allowed_egress_domains or browser.allowed_sites.",
            status_code=400,
        )
    return compacted


def _platform_egress_hosts(hosts: Iterable[str | None]) -> set[str]:
    """The egress entries of hosts the platform's own configuration names (its gateway).

    A host no allow list can express, such as the single-label service name a Compose
    stack reaches its gateway at, is left out with a warning rather than failing every
    launch: the list never opens it, as a refused base URL is never opened. A private or
    reserved host is kept, so the resolved list still refuses it.
    """
    kept: set[str] = set()
    for host in hosts:
        if not host:
            continue
        try:
            _validate_egress_host(host)
        except HostedHarnessError as exc:
            if exc.code == "egress_domain_invalid":
                structlog_logger.warning(
                    "platform_egress_host_not_expressible", host=host
                )
                continue
        kept.add(host)
    return kept


def _provider_egress_domains(secrets_map: Mapping[str, Any]) -> set[str]:
    """Return provider hosts implied by credential aliases and provider selectors."""
    aliases = {str(name).upper().removeprefix("SIMULATOR_") for name in secrets_map}
    values = {str(name).upper(): value for name, value in secrets_map.items()}
    raw_stt = str(values.get("SIMULATOR_STT_PROVIDER") or "").strip().lower()
    raw_tts = str(values.get("SIMULATOR_TTS_PROVIDER") or "").strip().lower()
    selected_audio_providers: set[str] = set()
    if raw_stt or raw_tts:
        # Simulator STT defaults to Deepgram when SIMULATOR_STT_PROVIDER is unset,
        # so setting only SIMULATOR_TTS_PROVIDER must not drop Deepgram egress.
        selected_audio_providers.add(raw_stt or "deepgram")
        if raw_tts:
            selected_audio_providers.add(raw_tts)
    selected_llm_provider = (
        str(values.get("SIMULATOR_LLM_PROVIDER") or "").strip().lower()
    )
    domains: set[str] = set()
    gateway_host = _hostname_from_url(values.get("ALK_CLAUDE_GATEWAY_URL"))
    if gateway_host and values.get("ALK_CLAUDE_GATEWAY_API_KEY"):
        domains.add(gateway_host)
    if aliases & {
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        "GOOGLE_APPLICATION_CREDENTIALS",
    }:
        domains.update(
            {
                "oauth2.googleapis.com",
                "us-east5-aiplatform.googleapis.com",
                "aiplatform.googleapis.com",
            }
        )
        for name in (
            "GOOGLE_CLOUD_LOCATION",
            "CLOUD_ML_REGION",
            "SIMULATOR_GOOGLE_CLOUD_LOCATION",
            "SIMULATOR_CLOUD_ML_REGION",
        ):
            region = str(values.get(name) or "").strip().lower()
            if region in _VERTEX_MULTI_REGION_LOCATIONS:
                domains.add(f"aiplatform.{region}.rep.googleapis.com")
            elif _GOOGLE_REGION.fullmatch(region):
                domains.add(f"{region}-aiplatform.googleapis.com")
    if aliases & {"GEMINI_API_KEY", "GOOGLE_API_KEY"} and (
        not selected_llm_provider
        or selected_llm_provider in {"gemini", "google", "google-ai"}
    ):
        domains.add(
            _base_url_host(values, GEMINI_BASE_ALIASES)
            or "generativelanguage.googleapis.com"
        )
    if "GOOGLE_GENERATIVE_AI_API_KEY" in aliases and (
        not selected_llm_provider
        or selected_llm_provider in {"gemini", "google", "google-ai"}
    ):
        domains.add(
            _base_url_host(values, GOOGLE_GENERATIVE_AI_BASE_ALIASES)
            or "generativelanguage.googleapis.com"
        )
    if "VAPI_API_KEY" in aliases:
        # Live control uses provider-selected regional hosts, not only api.vapi.ai.
        domains.add("*.vapi.ai")
    if "RETELL_API_KEY" in aliases:
        # Retell web calls are created through its API, then bridged through Retell's managed
        # LiveKit deployment. Keep these provider-owned hosts derived from the credential type
        # instead of asking customers to understand the managed sandbox network policy.
        domains.update(
            {
                "api.retellai.com",
                "turn.retellai.com",
                "*.livekit.cloud",
                "*.turn.livekit.cloud",
            }
        )
    if aliases & {"DEEPGRAM_API_KEY"} and (
        not selected_audio_providers or "deepgram" in selected_audio_providers
    ):
        domains.add("api.deepgram.com")
    if aliases & {"CARTESIA_API_KEY"} and (
        not selected_audio_providers or "cartesia" in selected_audio_providers
    ):
        domains.add("api.cartesia.ai")
    if aliases & {"OPENAI_API_KEY"} and (
        not selected_llm_provider or selected_llm_provider == "openai"
    ):
        domains.add(_base_url_host(values, OPENAI_BASE_ALIASES) or "api.openai.com")
    if aliases & {"ANTHROPIC_API_KEY"} and (
        not selected_llm_provider or selected_llm_provider == "anthropic"
    ):
        domains.add(
            _base_url_host(values, ANTHROPIC_BASE_ALIASES) or "api.anthropic.com"
        )
    if "AGENTCC_API_KEY" in aliases:
        base_host = _base_url_host(values, AGENTCC_BASE_ALIASES)
        if base_host:
            domains.add(base_host)
        elif not configured_base(values, AGENTCC_BASE_ALIASES)[0]:
            # A configured-but-refused base (e.g. self-hosted private URL) must fail
            # closed rather than falling back to the cloud gateway.
            domains.add(AGENTCC_DEFAULT_HOST)
    if str(values.get("FI_API_KEY") or "").strip():
        _fi_base_name, fi_base = configured_base(values, ("FI_BASE_URL",))
        if fi_base:
            base_host = _public_https_domain_host(values, "FI_BASE_URL")
            if base_host:
                domains.add(base_host)
        else:
            domains.add("api.futureagi.com")
        traces_host = _public_https_domain_host(values, "FI_TRACES_URL")
        if traces_host:
            domains.add(traces_host)
    # A base URL the agent sets under a name of its own (LLM_BASE_URL) is a host it calls. Only a
    # public https host named by a domain opens. The names above keep their own rules, and bare
    # FI_BASE_URL / FI_TRACES_URL stay closed without FI_API_KEY.
    owned = {
        *OPENAI_BASE_ALIASES,
        *ANTHROPIC_BASE_ALIASES,
        *GEMINI_BASE_ALIASES,
        *GOOGLE_GENERATIVE_AI_BASE_ALIASES,
        *AGENTCC_BASE_ALIASES,
        "FI_BASE_URL",
    }
    for name, value in values.items():
        if (
            not name.endswith("_BASE_URL")
            or name.removeprefix("SIMULATOR_") in owned
            or not str(value or "").strip().lower().startswith("https://")
        ):
            continue
        host = _base_url_host(values, (name,))
        if not host:
            continue
        try:
            ipaddress.ip_address(host)
        except ValueError:
            domains.add(host)
    return domains


def _public_https_domain_host(values: Mapping[str, Any], name: str) -> str | None:
    """Public HTTPS domain host configured under ``name``, failing closed on HTTP, IPs, or private hosts."""
    _matched, raw = configured_base(values, (name,))
    if not raw or not raw.lower().startswith("https://"):
        return None
    host = _base_url_host(values, (name,))
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    return None


def _base_url_host(values: Mapping[str, Any], names: tuple[str, ...]) -> str | None:
    """The host of the base URL the agent calls its provider at (a gateway or proxy), opened in egress in place
    of the provider's own host. ``None`` when it sets none, or when its host is private or resolves to a private
    address: egress never opens one, so the launch keeps the provider's own host as before. A host that does not
    resolve from here is still the one the agent calls, so it is kept, never swapped for the provider's."""
    _name, base = configured_base(
        {name: str(values.get(name) or "") for name in names}, names
    )
    host = _hostname_from_url(base) if base else None
    # The credential check refuses the same hosts, so the two agree.
    if not host or number_spelled_host(host):
        return None
    try:
        _validate_egress_host(host)
        ensure_public_http_url(base, "base URL", allow_unresolvable=True)
    except (HostedHarnessError, ValueError):
        return None
    return host


def _resolved_egress_domains(
    payload: Mapping[str, Any],
    target_secrets: Mapping[str, Any] | None = None,
    simulator_env: Mapping[str, Any] | None = None,
    callback_host: str | None = None,
    *,
    browser_sites: Iterable[str],
) -> set[str]:
    """Build the authoritative minimized domain union for one managed launch.

    ``browser_sites`` is the job's sites at its pin (``browser_sites_at_pin``), empty without a
    browser. It has no default, so a caller can't leave the browser's sites out of the union.
    """
    target_secrets = target_secrets or {}
    simulator_env = simulator_env or {}
    security = payload.get("security") or {}
    customer_domains = security.get("allowed_egress_domains") or []
    base_domains = getattr(settings, "ALK_HOSTED_BASE_EGRESS_DOMAINS", []) or []
    if isinstance(base_domains, str):
        base_domains = [base_domains]
    if isinstance(customer_domains, str):
        customer_domains = [customer_domains]
    if callback_host:
        callback_host = _hostname_from_url(callback_host)
    values: list[str] = [domain for domain in base_domains if isinstance(domain, str)]
    values.extend(
        _provider_egress_domains(_provider_egress_inputs(payload, target_secrets))
    )
    # The simulator material, its gateway included, is platform configuration.
    values.extend(
        _platform_egress_hosts(
            [
                *_provider_egress_domains(simulator_env),
                _hostname_from_url(simulator_env.get("AGENTCC_BASE_URL")),
            ]
        )
    )
    catalogue = str(simulator_env.get("ALK_BACKGROUND_NOISE_CATALOG") or "").strip()
    if catalogue.startswith("["):
        try:
            clips = json.loads(catalogue)
        except ValueError:
            clips = []
        for clip in clips if isinstance(clips, list) else []:
            clip_host = (
                _hostname_from_url(clip.get("url")) if isinstance(clip, dict) else None
            )
            if clip_host:
                values.append(clip_host)
    # No collector host on the harness's account: the simulator material carries no
    # Observe keys. A customer export adds its own host through its export plan.

    # The simulated caller rides the platform LiveKit server whenever the target connector does
    # not supply its own (Vapi/Retell); its signaling and TURN hosts are platform config, never
    # derivable from customer input. LiveKit targets share the customer's server, so skipping
    # them there preserves headroom under Daytona's domain cap.
    if _effective_connector(payload, target_secrets) != "livekit":
        simulator_livekit: set[str] = set()
        _add_livekit_host(
            simulator_livekit,
            _hostname_from_url(
                {str(k).upper(): v for k, v in simulator_env.items()}.get("LIVEKIT_URL")
            ),
        )
        values.extend(simulator_livekit)
    values.extend(_connector_egress_domains(payload, target_secrets))
    values.extend(domain for domain in customer_domains if isinstance(domain, str))
    # The browser's sites (always resolved via browser_sites_at_pin), so a page on one of them
    # loads through the sandbox's own list too.
    values.extend(browser_sites)
    # Cloud browser provider API and WSS hosts must be in the sandbox's egress so the
    # harness process can open and drive remote browser sessions. They are excluded when
    # populating the agent proxy's egress_allowed_hosts (K3).
    values.extend(_remote_browser_provider_hosts(_effective_metadata(payload)))
    if callback_host:
        values.append(callback_host)
    return _normalize_egress_domains(values)


_KNOWN_SIMULATOR_CONFIG_NAMES = (
    "SIMULATOR_LLM_PROVIDER",
    "SIMULATOR_STT_PROVIDER",
    "SIMULATOR_TTS_PROVIDER",
)


# Sources that are code the sandbox installs and starts, as opposed to a provider, phone or remote
# agent reached where it already runs.
_CODE_SOURCE_KINDS = frozenset({"archive", "github"})
_UNTRUSTED_CODE_SOURCE_KINDS = _CODE_SOURCE_KINDS | frozenset(
    {"upload", "source_upload", "code"}
)
_CODE_AGENT_METADATA_KEY = "code_agent"
_DEFAULT_CONTAINER_AGENT_PORT = 8080
_CONTAINER_AGENT_COMPANION_CACHE_PREFIX = "hosted_sandbox:container_agent_companion:"
_CONTAINER_AGENT_COMPANION_TTL_SECONDS = 86400


def _requires_strict_process_isolation(
    job: Any, steps: Sequence[SandboxCommandStep]
) -> bool:
    """Return True when the sandbox MUST enforce OS-level PER_USER isolation (fail closed).

    Enforced whenever:
    - ``settings.RL_SESSION_REQUIRE_ISOLATION`` is enabled and any step is a harness step, OR
    - any step is a harness step AND the job executes untrusted customer code (``code_agent``,
      source archive/upload, or GitHub repo) against a materialized / private-ground-truth /
      synthetic-modality bundle (evaluated via the shared ``is_synthetic_modality_job`` predicate).
    """
    if not any(step.harness for step in steps):
        return False
    if bool(getattr(settings, "RL_SESSION_REQUIRE_ISOLATION", False)):
        return True

    payload = getattr(job, "payload", None)
    if not isinstance(payload, Mapping):
        payload = job if isinstance(job, Mapping) else {}
    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping):
        metadata = {}
    source = payload.get("source")
    if not isinstance(source, Mapping):
        source = {}
    agent = payload.get("agent")
    if not isinstance(agent, Mapping):
        agent = {}

    source_kind = str(source.get("kind") or "").strip().lower()
    connector = str(agent.get("connector") or "").strip().lower()
    runs_untrusted_code = (
        isinstance(metadata.get(_CODE_AGENT_METADATA_KEY), Mapping)
        or source_kind in _UNTRUSTED_CODE_SOURCE_KINDS
        or connector == _CODE_AGENT_METADATA_KEY
    )
    if not runs_untrusted_code:
        return False

    from simulate.services.harness_evals import is_synthetic_modality_job

    return is_synthetic_modality_job(job, fail_closed_on_db_error=True)


@dataclass(frozen=True)
class ContainerAgentConnection:
    """Connection details for an isolated customer container agent (Sandbox B)."""

    url: str
    host: str
    traffic_access_token: str
    contract: Mapping[str, Any]
    sandbox: Any
    template_ref: str = ""

    def harness_env(self) -> dict[str, str]:
        """Controller-only harness env vars pointing Sandbox A at Sandbox B."""
        return {
            "ALK_CONTAINER_AGENT_URL": self.url,
            "ALK_CONTAINER_AGENT_TRAFFIC_TOKEN": self.traffic_access_token,
            "ALK_CONTAINER_AGENT_CONTRACT_JSON": json.dumps(
                dict(self.contract), sort_keys=True, separators=(",", ":")
            ),
        }


def _destroy_container_agent_sandbox(provider: Any, sandbox: Any) -> None:
    """Best-effort teardown of a customer container-agent sandbox (Sandbox B)."""
    if sandbox is None:
        return
    try:
        delete_fn = getattr(provider, "delete", None)
        if callable(delete_fn):
            delete_fn(sandbox, timeout=60, wait=True)
            return
        sandbox_delete = getattr(sandbox, "delete", None)
        if callable(sandbox_delete):
            sandbox_delete()
    except SandboxNotFoundError:
        return
    except Exception:  # noqa: BLE001 - teardown must never mask caller exceptions
        logger.warning(
            "container_agent_sandbox_cleanup_failed sandbox_id=%s",
            getattr(sandbox, "id", None),
            exc_info=True,
        )


def _record_container_agent_companion(attempt_or_id: Any, sandbox_id: str) -> None:
    attempt_id = getattr(attempt_or_id, "id", attempt_or_id)
    cleaned_sandbox_id = str(sandbox_id or "").strip()
    if not attempt_id or not cleaned_sandbox_id:
        return
    try:
        with transaction.atomic():
            locked = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .filter(pk=attempt_id)
                .first()
            )
            if locked is not None:
                runtime_meta = (
                    dict(locked.sandbox_runtime)
                    if isinstance(locked.sandbox_runtime, Mapping)
                    else {}
                )
                runtime_meta["container_agent_sandbox_id"] = cleaned_sandbox_id
                locked.sandbox_runtime = runtime_meta
                locked.save(update_fields=["sandbox_runtime", "updated_at"])
                if isinstance(attempt_or_id, HostedHarnessAttempt):
                    attempt_or_id.sandbox_runtime = locked.sandbox_runtime
    except Exception:  # noqa: BLE001 - best-effort durable companion record
        logger.warning(
            "container_agent_companion_db_write_failed attempt=%s sandbox_id=%s",
            attempt_id,
            cleaned_sandbox_id,
            exc_info=True,
        )
    try:
        cache.set(
            f"{_CONTAINER_AGENT_COMPANION_CACHE_PREFIX}{attempt_id}",
            cleaned_sandbox_id,
            timeout=_CONTAINER_AGENT_COMPANION_TTL_SECONDS,
        )
    except Exception:  # noqa: BLE001 - companion cache tracking is fail-open
        logger.warning(
            "container_agent_companion_cache_write_failed attempt=%s sandbox_id=%s",
            attempt_id,
            cleaned_sandbox_id,
            exc_info=True,
        )


def _get_container_agent_companion_ref(attempt_or_id: Any) -> str | None:
    attempt_id = getattr(attempt_or_id, "id", attempt_or_id)
    if not attempt_id:
        return None
    runtime_meta = getattr(attempt_or_id, "sandbox_runtime", None)
    if isinstance(runtime_meta, Mapping):
        ref = str(runtime_meta.get("container_agent_sandbox_id") or "").strip()
        if ref:
            return ref
    try:
        db_runtime = (
            HostedHarnessAttempt.no_workspace_objects.filter(pk=attempt_id)
            .values_list("sandbox_runtime", flat=True)
            .first()
        )
        if isinstance(db_runtime, Mapping):
            ref = str(db_runtime.get("container_agent_sandbox_id") or "").strip()
            if ref:
                return ref
    except Exception:  # noqa: BLE001 - fall back to cache when DB unavailable
        pass
    try:
        cached = cache.get(f"{_CONTAINER_AGENT_COMPANION_CACHE_PREFIX}{attempt_id}")
    except Exception:  # noqa: BLE001
        cached = None
    if isinstance(cached, str) and cached.strip():
        return cached.strip()
    return None


def _cleanup_container_agent_companion(provider: Any, attempt_or_id: Any) -> None:
    attempt_id = getattr(attempt_or_id, "id", attempt_or_id)
    if not attempt_id:
        return
    companion_ref = _get_container_agent_companion_ref(attempt_or_id)
    cache_key = f"{_CONTAINER_AGENT_COMPANION_CACHE_PREFIX}{attempt_id}"
    try:
        cache.delete(cache_key)
    except Exception:  # noqa: BLE001
        pass
    if not companion_ref:
        return
    try:
        companion_sandbox = provider.get(
            companion_ref,
            request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
        )
    except SandboxNotFoundError:
        return
    except Exception:  # noqa: BLE001
        logger.warning(
            "container_agent_companion_lookup_failed attempt=%s provider_ref=%s",
            attempt_id,
            companion_ref,
            exc_info=True,
        )
        return
    _destroy_container_agent_sandbox(provider, companion_sandbox)


def _extract_container_agent_launch_config(
    job_or_payload: Any,
    *,
    organization_id: Any = None,
    workspace_id: Any = None,
) -> tuple[str, dict[str, Any], Mapping[str, str] | None] | None:
    """Return ``(image_digest_ref, agent_contract, None)`` for verified agent container jobs.

    Security (P0-1 / P1-17):
    - Container-agent launch config is derived ONLY from a tenant-scoped
      ``HarnessImageWorldInspection`` database row referenced by
      ``metadata.design.container_image.inspection_id``.
    - Arbitrary client-supplied ``metadata.container_image`` / ``source`` refs and
      ``metadata.container_image_registry_auth`` credentials are NEVER read or trusted.
    - Re-validates ``validate_pinned_image_ref`` and ``_assert_registry_host_public`` on
      the DB-persisted pinned digest before launching Sandbox B.
    """
    payload = getattr(job_or_payload, "payload", None)
    if not isinstance(payload, Mapping):
        payload = job_or_payload if isinstance(job_or_payload, Mapping) else {}
    resolved_org_id = (
        organization_id
        if organization_id is not None
        else getattr(job_or_payload, "organization_id", None)
    )
    resolved_ws_id = (
        workspace_id
        if workspace_id is not None
        else getattr(job_or_payload, "workspace_id", None)
    )

    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    if metadata.get("container_image_purpose") != "agent":
        return None

    design_meta = metadata.get("design")
    design_ci = (
        design_meta.get("container_image")
        if isinstance(design_meta, Mapping)
        and isinstance(design_meta.get("container_image"), Mapping)
        else {}
    )
    raw_inspection_id = design_ci.get("inspection_id")
    try:
        inspection_uuid = uuid.UUID(str(raw_inspection_id or "").strip())
    except (TypeError, ValueError):
        raise HostedHarnessError(
            "container_agent_inspection_missing",
            "Container agent job is missing a valid container image inspection reference.",
            status_code=422,
        ) from None

    if resolved_org_id is None:
        raise HostedHarnessError(
            "container_agent_inspection_missing",
            "Container agent job is missing organization scope for image verification.",
            status_code=422,
        )

    from simulate.models import HarnessImageWorldInspection
    from simulate.selectors.agent_environments import in_scope
    from simulate.services.harness_image_worlds import (
        SUPPORTED_AGENT_CONTRACT_PROTOCOLS,
        TRUSTED_PROBE_SOURCES,
        _all_reviews_approved,
        _assert_registry_host_public,
        _inspection_used_registry_auth,
        _select_top_contract_candidate,
        extract_agent_contract_candidates,
        extract_inspection_purpose,
        extract_selected_agent_contract,
        validate_pinned_image_ref,
    )

    inspection_qs = HarnessImageWorldInspection.no_workspace_objects.filter(
        id=inspection_uuid,
        organization_id=resolved_org_id,
        deleted=False,
    )
    if resolved_ws_id is not None:
        inspection_qs = inspection_qs.filter(in_scope(resolved_ws_id))
    else:
        inspection_qs = inspection_qs.filter(workspace_id__isnull=True)
    inspection = inspection_qs.first()
    if inspection is None:
        raise HostedHarnessError(
            "container_agent_inspection_not_found",
            "Verified container image inspection not found for this organization and workspace.",
            status_code=404,
        )
    if extract_inspection_purpose(inspection) != "agent":
        raise HostedHarnessError(
            "container_agent_purpose_mismatch",
            "Container image inspection is not configured for agent execution.",
            status_code=422,
        )
    if inspection.probe_source not in TRUSTED_PROBE_SOURCES:
        raise HostedHarnessError(
            "fixture_build_refused",
            "Fixture container image inspections cannot launch isolated agent sandboxes.",
            status_code=409,
        )
    if not _all_reviews_approved(inspection):
        raise HostedHarnessError(
            "review_incomplete",
            "Container image inspection must be reviewed before launching an agent sandbox.",
            status_code=409,
        )
    if _inspection_used_registry_auth(inspection):
        raise HostedHarnessError(
            "private_registry_agent_unsupported",
            "Private-registry container images requiring registry authentication are not supported in agent mode.",
            status_code=422,
        )

    alk_meta = (
        inspection.alk_inspection
        if isinstance(inspection.alk_inspection, Mapping)
        else {}
    )
    image_digest_ref = ""
    for candidate in (
        alk_meta.get("resolved_image_digest"),
        inspection.resolved_image_digest,
        alk_meta.get("image_ref"),
        inspection.image_ref,
    ):
        if isinstance(candidate, str) and candidate.strip():
            image_digest_ref = candidate.strip()
            break
    if not image_digest_ref:
        raise HostedHarnessError(
            "container_agent_image_missing",
            "Container agent inspection is missing its pinned image reference.",
            status_code=422,
        )

    image_digest_ref = validate_pinned_image_ref(image_digest_ref, allow_tag=False)
    _assert_registry_host_public(image_digest_ref)

    selected_contract = extract_selected_agent_contract(inspection)
    if (
        selected_contract is not None
        and selected_contract.get("protocol") not in SUPPORTED_AGENT_CONTRACT_PROTOCOLS
    ):
        selected_contract = None
    if selected_contract is None:
        selected_contract = _select_top_contract_candidate(
            extract_agent_contract_candidates(inspection),
            supported_only=True,
        )
    if selected_contract is None:
        raise HostedHarnessError(
            "agent_contract_unsupported",
            (
                "Container agent inspection does not have a supported HTTP agent contract; "
                f"expected one of: {', '.join(SUPPORTED_AGENT_CONTRACT_PROTOCOLS)}."
            ),
            status_code=422,
        )

    return image_digest_ref, dict(selected_contract), None


@contextmanager
def provision_container_agent_sandbox(
    provider: Any,
    *,
    image_digest_ref: str,
    agent_contract: Mapping[str, Any],
    model_proxy_domains: Sequence[str] = (),
    registry_creds: Mapping[str, str] | None = None,
    lease_ttl: int = 1800,
    envs: Mapping[str, str] | None = None,
    template_name: str | None = None,
    cpu_count: int = 2,
    memory_mb: int = 2048,
    destroy_on_exit: bool = True,
    organization_id: Any = None,
) -> Iterator[ContainerAgentConnection]:
    """Orchestrate Sandbox B (isolated customer OCI agent) ahead of controller Sandbox A.

    1. Imports (or reuses cached) E2B template for ``image_digest_ref``.
    2. Boots Sandbox B with ``skip_alk_bootstrap=True``, ``allow_public_traffic=False``,
       and egress strictly limited to ``model_proxy_domains`` (zero open egress).
    3. Captures and validates ``agent_host`` via ``_validate_egress_host`` and
       captures ``traffic_access_token``.
    4. Yields ``ContainerAgentConnection`` so Sandbox A adds ``agent_host`` to its
       egress allowlist and injects ``ALK_CONTAINER_AGENT_*`` into controller-only env.
    5. Destroys Sandbox B in ``finally:`` so zero orphaned sandboxes leak on failure.
    """
    resolved_ref = str(image_digest_ref or "").strip()
    if not resolved_ref:
        raise HostedHarnessError(
            "container_agent_image_missing",
            "image_digest_ref is required to provision a container agent sandbox.",
            status_code=422,
        )
    if not isinstance(agent_contract, Mapping):
        raise HostedHarnessError(
            "agent_contract_invalid",
            "agent_contract must be a mapping.",
            status_code=400,
        )

    raw_port = agent_contract.get("port")
    if raw_port is None:
        port = _DEFAULT_CONTAINER_AGENT_PORT
    elif isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
        raise HostedHarnessError(
            "container_agent_port_invalid",
            f"Invalid container agent port {raw_port!r}.",
            status_code=400,
        )
    else:
        port = raw_port

    normalized_proxy_domains: list[str] = []
    seen_domains: set[str] = set()
    for raw_domain in model_proxy_domains:
        if not isinstance(raw_domain, str):
            continue
        cleaned = raw_domain.strip().lower().rstrip(".")
        if not cleaned or cleaned in seen_domains:
            continue
        _validate_egress_host(cleaned)
        seen_domains.add(cleaned)
        normalized_proxy_domains.append(cleaned)

    create_agent_sandbox = getattr(provider, "create_customer_agent_sandbox", None)
    if not callable(create_agent_sandbox):
        raise HostedHarnessError(
            "container_agent_provider_unsupported",
            "The active sandbox provider does not support isolated customer container agent sandboxes.",
            status_code=503,
        )

    username: str | None = None
    password: str | None = None
    if isinstance(registry_creds, Mapping):
        raw_user = registry_creds.get("username")
        raw_pass = registry_creds.get("password") or registry_creds.get("token")
        if isinstance(raw_user, str) and raw_user:
            username = raw_user
        if isinstance(raw_pass, str) and raw_pass:
            password = raw_pass

    template_ref = import_oci_image_template(
        resolved_ref,
        template_name=template_name,
        username=username,
        password=password,
        cpu_count=cpu_count,
        memory_mb=memory_mb,
        api_key=getattr(provider, "api_key", None),
        organization_id=organization_id,
    )

    sandbox_b, raw_agent_host, raw_traffic_token = create_agent_sandbox(
        template_ref,
        port=port,
        lease_ttl=int(lease_ttl),
        allowed_domains=tuple(normalized_proxy_domains),
        envs=envs,
    )
    failed = False
    try:
        agent_host = str(raw_agent_host or "").strip().lower().rstrip(".")
        _validate_egress_host(agent_host)
        traffic_token = str(raw_traffic_token or "").strip()
        if not traffic_token:
            raise HostedHarnessError(
                "container_agent_token_missing",
                "Customer agent sandbox did not return a traffic access token.",
                status_code=502,
            )
        yield ContainerAgentConnection(
            url=f"https://{agent_host}",
            host=agent_host,
            traffic_access_token=traffic_token,
            contract=dict(agent_contract),
            sandbox=sandbox_b,
            template_ref=template_ref,
        )
    except BaseException:
        failed = True
        raise
    finally:
        if destroy_on_exit or failed:
            _destroy_container_agent_sandbox(provider, sandbox_b)


_PYTHON_PACKAGE_EGRESS_DOMAINS: tuple[str, ...] = (
    "pypi.org",
    "files.pythonhosted.org",
)
_PYTHON_DOWNLOAD_EGRESS_DOMAINS: tuple[str, ...] = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)
_BUNDLED_PYTHON_MINORS: tuple[tuple[int, int], ...] = tuple(
    sorted(
        (int(major), int(minor))
        for major, minor in (ver.split(".", 1) for ver in NATIVE_PYTHONS)
    )
)
_PYTHON_SPEC_CLAUSE_RE = re.compile(
    r"^(==|!=|<=|>=|~=|<|>)?\s*(\d+)\.(\d+)(?:\.(\d+|\*))?$"
)
_PYTHON_RUNTIME_LANGUAGES: frozenset[str] = frozenset({"python", "python3", "py"})
_NODE_PACKAGE_EGRESS_DOMAINS: tuple[str, ...] = (
    "registry.npmjs.org",
    "registry.yarnpkg.com",
)
_NODE_RUNTIME_LANGUAGES: frozenset[str] = frozenset(
    {"node", "nodejs", "javascript", "js", "typescript", "ts"}
)


def _bundled_python_satisfies(spec: str) -> bool:
    """True when at least one bundled Python minor satisfies ``spec``.

    Comparisons are evaluated at the ``(major, minor)`` level only; patch-level
    pins (for example ``3.12.4`` or ``~=3.12.1``) match the bundled interpreter
    for that minor rather than checking the exact bundled patch release.
    """
    raw = spec.strip()
    if not raw:
        return True
    if raw.endswith("+") and not any(ch in raw for ch in "<>=!~,*"):
        raw = f">={raw[:-1].strip()}"
    clauses = [part.strip() for part in raw.split(",") if part.strip()]
    if not clauses:
        return True
    parsed: list[tuple[str, tuple[int, int], str | None]] = []
    for clause in clauses:
        match = _PYTHON_SPEC_CLAUSE_RE.fullmatch(clause)
        if not match:
            return True
        op, maj, minor, patch = match.groups()
        parsed.append((op or "==", (int(maj), int(minor)), patch))

    for candidate in _BUNDLED_PYTHON_MINORS:
        ok = True
        for op, target, patch in parsed:
            if op == "==":
                ok = candidate == target
            elif op == "~=":
                # PEP 440 compatible release: ~=X.Y means >=X.Y, ==X.*;
                # ~=X.Y.Z means >=X.Y.Z, ==X.Y.* (compared at minor level).
                if patch and patch != "*":
                    ok = candidate == target
                else:
                    ok = candidate[0] == target[0] and candidate[1] >= target[1]
            elif op == "!=":
                ok = candidate != target
            elif op == ">=":
                ok = candidate >= target
            elif op == ">":
                ok = (
                    candidate >= target
                    if patch and patch != "*"
                    else candidate > target
                )
            elif op == "<=":
                ok = candidate <= target
            elif op == "<":
                ok = (
                    candidate <= target
                    if patch and patch not in ("*", "0")
                    else candidate < target
                )
            if not ok:
                break
        if ok:
            return True
    return False


def _code_agent_requires_python_download(payload: Mapping[str, Any] | None) -> bool:
    """True when a Python agent declares a version outside bundled Python minors."""
    if not isinstance(payload, Mapping):
        return False
    if _code_agent_runtime_language(payload) not in _PYTHON_RUNTIME_LANGUAGES:
        return False
    metadata = payload.get("metadata")
    candidates: list[Any] = []
    if isinstance(metadata, Mapping):
        code_agent = metadata.get("code_agent")
        if isinstance(code_agent, Mapping):
            runtime = code_agent.get("runtime")
            if isinstance(runtime, Mapping):
                candidates.append(runtime.get("version"))
                candidates.append(runtime.get("python_version"))
        meta_runtime = metadata.get("runtime")
        if isinstance(meta_runtime, Mapping):
            candidates.append(meta_runtime.get("version"))
            candidates.append(meta_runtime.get("python_version"))
        candidates.append(metadata.get("python_version"))
    payload_runtime = payload.get("runtime")
    if isinstance(payload_runtime, Mapping):
        candidates.append(payload_runtime.get("version"))
        candidates.append(payload_runtime.get("python_version"))
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            return not _bundled_python_satisfies(raw)
    return False


def _code_agent_runtime_language(payload: Mapping[str, Any] | None) -> str:
    """Resolve the declared code-agent runtime language from a job payload."""
    if not isinstance(payload, Mapping):
        return "python"
    metadata = payload.get("metadata")
    candidates: list[Any] = []
    if isinstance(metadata, Mapping):
        code_agent = metadata.get("code_agent")
        if isinstance(code_agent, Mapping):
            runtime = code_agent.get("runtime")
            if isinstance(runtime, Mapping):
                candidates.append(runtime.get("language"))
        meta_runtime = metadata.get("runtime")
        if isinstance(meta_runtime, Mapping):
            candidates.append(meta_runtime.get("language"))
        candidates.append(metadata.get("runtime_language"))
        candidates.append(metadata.get("language"))
    payload_runtime = payload.get("runtime")
    if isinstance(payload_runtime, Mapping):
        candidates.append(payload_runtime.get("language"))
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    return "python"


def _default_package_install_egress_domains(
    language: str | None = None,
    *,
    include_python_downloads: bool = False,
) -> list[str]:
    """Return minimal package index hosts for the detected runtime language."""
    hosts = list(_PYTHON_PACKAGE_EGRESS_DOMAINS)
    normalized = (language or "python").strip().lower()
    if normalized in _NODE_RUNTIME_LANGUAGES:
        hosts.extend(_NODE_PACKAGE_EGRESS_DOMAINS)
    elif include_python_downloads and normalized in _PYTHON_RUNTIME_LANGUAGES:
        hosts.extend(_PYTHON_DOWNLOAD_EGRESS_DOMAINS)
    return hosts


def _validate_package_egress_entries(
    configured: Any,
    *,
    empty_event: str | None,
    dropped_event: str,
) -> list[str]:
    if not isinstance(configured, (list, tuple)):
        if empty_event:
            structlog_logger.warning(empty_event, dropped=1, reason="invalid_type")
        else:
            structlog_logger.warning(dropped_event, dropped=1, reason="invalid_type")
        return []
    valid: list[str] = []
    dropped = 0
    for entry in configured:
        host = entry.strip().lower().rstrip(".") if isinstance(entry, str) else ""
        if not _is_plain_dns_hostname(host):
            dropped += 1
            continue
        try:
            _validate_egress_host(host)
        except HostedHarnessError:
            dropped += 1
            continue
        valid.append(host)
    if not valid:
        if empty_event:
            structlog_logger.warning(
                empty_event, dropped=dropped, reason="no_valid_host"
            )
        elif dropped:
            structlog_logger.warning(dropped_event, dropped=dropped)
        return []
    if dropped:
        structlog_logger.warning(dropped_event, dropped=dropped)
    return list(dict.fromkeys(valid))


def _extra_package_install_egress_domains() -> list[str]:
    """Validated operator additive package-index hosts that extend defaults cleanly."""
    configured = getattr(settings, "ALK_HOSTED_EXTRA_PACKAGE_EGRESS_DOMAINS", None)
    if configured is None:
        return []
    return _validate_package_egress_entries(
        configured,
        empty_event=None,
        dropped_event="package_egress_extra_entries_dropped",
    )


def _authoring_egress_domains(
    simulator_env: Mapping[str, str],
    connector: str,
    *,
    provider_profile: bool,
    job: Any = None,
    language: str | None = None,
    include_source_hosts: bool = True,
    include_python_downloads: bool | None = None,
) -> list[str]:
    """What authoring reaches: the source host, AgentCC and package indexes.

    AgentCC serves every authoring model; real-runtime validation installs packages.
    Daytona caps the domain allow list at 20 entries, so this stays focused and excludes
    call-time media domains (LiveKit/Deepgram) that only the execution sandbox needs.
    """
    job_payload = getattr(job, "payload", None) if job is not None else None
    resolved_language = language or (
        _code_agent_runtime_language(job_payload) if job is not None else "python"
    )
    needs_python_download = (
        _code_agent_requires_python_download(job_payload)
        if include_python_downloads is None
        else bool(include_python_downloads)
    )
    source_hosts = (
        [
            "github.com",
            "codeload.github.com",
            "api.github.com",
            "objects.githubusercontent.com",
            "raw.githubusercontent.com",
        ]
        if include_source_hosts
        else []
    )
    default_authoring_egress = list(
        dict.fromkeys(
            [
                *source_hosts,
                *_default_package_install_egress_domains(
                    resolved_language,
                    include_python_downloads=needs_python_download,
                ),
            ]
        )
    )
    gateway_host = next(
        iter(
            _platform_egress_hosts(
                [_hostname_from_url(simulator_env.get("AGENTCC_BASE_URL"))]
            )
        ),
        None,
    )
    if gateway_host and gateway_host not in default_authoring_egress:
        default_authoring_egress.insert(0, gateway_host)
    configured_authoring = getattr(
        settings,
        "ALK_HOSTED_AUTHORING_EGRESS_DOMAINS",
        None,
    )
    base_domains = (
        default_authoring_egress
        if configured_authoring is None
        else list(configured_authoring)
    )
    allowed_domains = list(
        dict.fromkeys([*base_domains, *_extra_package_install_egress_domains()])
    )
    if provider_profile:
        provider_domain = {
            "vapi": "api.vapi.ai",
            "retell": "api.retellai.com",
            "retell_chat": "api.retellai.com",
        }.get(connector)
        if provider_domain and provider_domain not in allowed_domains:
            allowed_domains.insert(0, provider_domain)
    if job is not None and url_gym.is_website_job(job):
        return url_gym.authoring_egress_domains(job, gateway_host=gateway_host)
    return allowed_domains


def _package_install_egress_domains(
    *,
    language: str | None = None,
    include_python_downloads: bool = False,
) -> list[str]:
    """The package index hosts a code agent's build installs from.

    Defaults are derived from the detected runtime language (PyPI for Python; PyPI plus
    npm/yarn registries for Node/JS runtimes). ``ALK_HOSTED_PACKAGE_EGRESS_DOMAINS``
    acts as an explicit replacement override for private-mirror deployments, while
    ``ALK_HOSTED_EXTRA_PACKAGE_EGRESS_DOMAINS`` extends the resolved hosts without
    discarding defaults.
    """
    defaults = _default_package_install_egress_domains(
        language, include_python_downloads=include_python_downloads
    )
    extra = _extra_package_install_egress_domains()
    configured = getattr(settings, "ALK_HOSTED_PACKAGE_EGRESS_DOMAINS", None)
    if configured is None:
        return list(dict.fromkeys([*defaults, *extra]))
    valid = _validate_package_egress_entries(
        configured,
        empty_event="package_egress_override_empty",
        dropped_event="package_egress_override_entries_dropped",
    )
    if not valid:
        return []
    return list(dict.fromkeys([*valid, *extra]))


_DNS_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_NOT_IN_A_HOSTNAME = frozenset(":/,*@_")


def _is_plain_dns_hostname(host: str) -> bool:
    """A lower-case dotted DNS name of letters, digits and inner hyphens; not an IP."""
    if not host or len(host) > 253 or "." not in host:
        return False
    if any(ch in _NOT_IN_A_HOSTNAME or ch.isspace() for ch in host):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    labels = host.split(".")
    if not all(_DNS_LABEL.fullmatch(label) for label in labels):
        return False
    # A top-level label starts with a letter, which rules out the numeric forms of an
    # address (hex, octal, zero-padded) that parse as a host elsewhere.
    return labels[-1][0].isalpha()


def _certify_include_source_hosts(payload: Mapping[str, Any]) -> bool:
    """Include GitHub source hosts during certify only when the run source is GitHub."""
    certify_source = payload.get("source")
    source_kind = (
        str(certify_source.get("kind") or "").strip().lower()
        if isinstance(certify_source, Mapping)
        else ""
    )
    return source_kind == "github"


def _with_certify_egress(
    allowed_domains: Iterable[str],
    simulator_env: Mapping[str, str],
    *,
    max_domains: int | None,
    language: str | None = None,
    include_source_hosts: bool = True,
    include_python_downloads: bool = False,
) -> set[str]:
    """A cache miss certifies in the run sandbox, so it also needs authoring's egress."""
    authoring_hosts = _authoring_egress_domains(
        simulator_env,
        "",
        provider_profile=False,
        language=language,
        include_source_hosts=include_source_hosts,
        include_python_downloads=include_python_downloads,
    )
    merged = _compact_egress_domains([*allowed_domains, *authoring_hosts])
    if max_domains is not None and len(merged) > max_domains:
        raise HostedHarnessError(
            "bundle_cache_miss_egress",
            "this run has to rebuild its environment bundle, which needs "
            f"{len(merged)} egress domains; the sandbox provider allows {max_domains}. "
            "Reduce security.allowed_egress_domains or browser.allowed_sites.",
            status_code=422,
        )
    return merged


def _with_package_install_egress(
    allowed_domains: Iterable[str],
    *,
    max_domains: int | None,
    language: str | None = None,
    include_python_downloads: bool = False,
) -> set[str]:
    """A code agent's build installs its packages, so the run needs the index hosts."""
    package_hosts = _package_install_egress_domains(
        language=language,
        include_python_downloads=include_python_downloads,
    )
    if not package_hosts:
        # A configured override with no valid host leaves the run no index to install
        # from, so the run fails visibly rather than launching without one.
        raise HostedHarnessError(
            "agent_install_egress",
            "this run installs its agent's packages, but the configured package "
            "index setting has no valid host",
            status_code=422,
        )
    merged = _compact_egress_domains([*allowed_domains, *package_hosts])
    if max_domains is not None and len(merged) > max_domains:
        raise HostedHarnessError(
            "agent_install_egress",
            "this run installs its agent's packages, which needs "
            f"{len(merged)} egress domains; the sandbox provider allows {max_domains}. "
            "Reduce security.allowed_egress_domains or browser.allowed_sites.",
            status_code=422,
        )
    return merged


# Launch failures of the bundle cache and of the agent's package install egress, recorded
# against the environment-validation stage.
_BUNDLE_CACHE_FAILURES = frozenset(
    {
        "bundle_cache_miss_egress",
        "assembly_unavailable",
        "agent_install_egress",
        "authoring_runtime_validation_failed",
        EGRESS_BLOCKED,
    }
)


def _prepare_assembly(job: HostedHarnessJob) -> tuple[Any, HostedHarnessError | None]:
    """The run's assembly plan, or the typed failure its launch records.

    A run pinned to the environment's default pair falls back to today's path when it
    cannot be assembled; any other pin has no such path. A storage outage or active
    sibling certification wait is raised so launch retries or defers without a sandbox.
    """
    from simulate.services.harness_versioning import assembly as bundle_cache

    try:
        return bundle_cache.prepare_launch(job), None
    except bundle_cache.CertifyWaitRequired:
        raise
    except Exception as exc:
        if bundle_cache.is_transient(exc):
            raise
        if bundle_cache.falls_back(job):
            logger.warning(
                "could not assemble run=%s; it runs the default pair",
                job.id,
                exc_info=True,
            )
            return None, None
        if isinstance(exc, HostedHarnessError) and exc.code in _BUNDLE_CACHE_FAILURES:
            logger.warning("could not assemble run=%s: %s", job.id, exc.message)
            return None, exc
        logger.exception("could not assemble run=%s", job.id)
        return None, HostedHarnessError(
            "assembly_unavailable",
            "this run's pinned environment and scenario versions could not be "
            f"assembled: {type(exc).__name__}",
            status_code=422,
        )


def _known_simulator_egress_inputs() -> dict[str, str]:
    """Read deployment env presence and non-secret selectors for admission checks."""
    values: dict[str, str] = {}
    configured = getattr(settings, "ALK_HOSTED_SIMULATOR_SECRET_ENV", {}) or {}
    for alias, env_name in configured.items():
        raw = str(os.getenv(str(env_name), "") or "")
        if raw:
            upper_alias = str(alias).upper()
            values[str(alias)] = (
                raw if "LOCATION" in upper_alias or "REGION" in upper_alias else ""
            )
    for name in _KNOWN_SIMULATOR_CONFIG_NAMES:
        value = str(os.getenv(name) or "").strip()
        if value:
            values[name] = value
    catalogue = _noise_catalogue_setting()
    if catalogue:
        values["ALK_BACKGROUND_NOISE_CATALOG"] = catalogue
    return values


def _bundle_configuration_names(manifest: Mapping[str, Any]) -> list[str]:
    """Return non-empty configuration names declared on a verified bundle manifest."""
    explicit = manifest.get("configuration_names")
    if isinstance(explicit, list):
        names = [str(item).strip() for item in explicit if str(item or "").strip()]
        if names:
            return names
    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, Mapping):
        return []
    derived: list[str] = []
    seen: set[str] = set()
    for capability in capabilities.values():
        if not isinstance(capability, Mapping):
            continue
        name = str(capability.get("configuration_name") or "").strip()
        if name and name not in seen:
            seen.add(name)
            derived.append(name)
    return derived


def _persist_bundle_stage_outputs(
    job: HostedHarnessJob,
    manifest: dict,
) -> None:
    """Persist authoritative contract/environment/scenario snapshots from verified bundle."""
    from simulate.models import HostedHarnessStageOutput

    existing = set(
        HostedHarnessStageOutput.no_workspace_objects.filter(job=job).values_list(
            "kind", flat=True
        )
    )
    outputs: list[HostedHarnessStageOutput] = []
    # Contract stage output — from contract.json referenced in manifest.files.
    if "contract" not in existing:
        contract_data = _load_bundle_file(manifest, "contract.json", job)
        if contract_data is not None:
            outputs.append(
                HostedHarnessStageOutput(
                    job=job,
                    title="Contract",
                    summary=(
                        contract_data.get("one_liner", "")
                        if isinstance(contract_data, dict)
                        else ""
                    ),
                    kind="contract",
                    data=contract_data,
                )
            )
    # Environment stage output — bundle runtime/capabilities/seed.
    if "environment" not in existing:
        processes = manifest.get("processes") or []
        capabilities = manifest.get("capabilities") or {}
        outputs.append(
            HostedHarnessStageOutput(
                job=job,
                title="Environment",
                summary=manifest.get("name", ""),
                kind="environment",
                data={
                    "services": [
                        process.get("name")
                        for process in processes
                        if isinstance(process, dict) and process.get("name")
                    ],
                    "project": manifest.get("name", ""),
                    "managed": True,
                    "overrides": {
                        capability.get("configuration_name", slug): capability.get(
                            "protocol", ""
                        )
                        for slug, capability in capabilities.items()
                        if isinstance(capability, dict)
                    },
                    "runtime": manifest.get("runtime"),
                    "processes": processes,
                    "capabilities": capabilities,
                    "seed": manifest.get("seed"),
                    "readiness": manifest.get("readiness"),
                },
            )
        )
    # Scenarios stage output — from scenarios/ directories.
    if "scenarios" not in existing:
        scenario_docs = _load_bundle_scenarios(manifest, job)
        if scenario_docs:
            from simulate.services.harness_scenarios import index_scenarios

            base = getattr(settings, "ALK_HOSTED_BUNDLE_DIR", "")
            source = (job.payload or {}).get("source") or {}
            repo = source.get("repository") or ""
            bundle_dir: Path | None = None
            if base and isinstance(repo, str) and repo.strip():
                safe_repo_dir = repo.strip().replace("/", "__")
                if (
                    safe_repo_dir not in {".", ".."}
                    and "\\" not in safe_repo_dir
                    and "\x00" not in safe_repo_dir
                ):
                    try:
                        base_resolved = Path(base).resolve()
                        candidate_dir = (base_resolved / safe_repo_dir).resolve()
                        if (
                            candidate_dir.is_relative_to(base_resolved)
                            and candidate_dir != base_resolved
                        ):
                            bundle_dir = candidate_dir
                    except OSError:
                        bundle_dir = None
            indexed_bundle_scenarios = False
            try:
                scenario_docs = _index_authoring_scenario_media(
                    job,
                    scenario_docs,
                    bundle_dir=bundle_dir,
                )
                with transaction.atomic():
                    index_scenarios(job, scenario_docs)
                indexed_bundle_scenarios = True
            except Exception:  # noqa: BLE001 - indexing must not block a run
                logger.exception("could not index bundle scenarios job=%s", job.id)
            if indexed_bundle_scenarios:
                scenario_data = [
                    {
                        **doc,
                        "name": doc.get("name") or doc.get("scenario_key"),
                        "use_case": doc.get("use_case") or doc.get("tests") or "",
                    }
                    for doc in scenario_docs
                ]
                outputs.append(
                    HostedHarnessStageOutput(
                        job=job,
                        title="Scenarios",
                        summary=f"{len(scenario_data)} pre-authored scenarios",
                        kind="scenarios",
                        data=scenario_data,
                    )
                )
    if "sub_goals" not in existing:
        catalogue = _load_bundle_file(manifest, "sub_goals.json", job)
        if isinstance(catalogue, dict):
            goals = catalogue.get("sub_goals") or []
            outputs.append(
                HostedHarnessStageOutput(
                    job=job,
                    title="Sub-goal catalogue",
                    summary=f"{len(goals)} sub-goals",
                    kind="sub_goals",
                    data=catalogue,
                )
            )
    if "call_actors" not in existing:
        listing = all_actors(_load_bundle_file(manifest, "actors.json", job))
        if isinstance(listing, dict) and listing.get("call_actors"):
            outputs.append(
                HostedHarnessStageOutput(
                    job=job,
                    title="Actors",
                    summary=call_actors_summary(listing),
                    kind="call_actors",
                    data=listing,
                )
            )
    if outputs:
        HostedHarnessStageOutput.no_workspace_objects.bulk_create(outputs)


def _load_bundle_file(manifest: dict, relative_path: str, job: HostedHarnessJob):
    """Load a JSON file from the resolved bundle directory."""
    base = getattr(settings, "ALK_HOSTED_BUNDLE_DIR", "")
    if not base:
        return None
    source = (job.payload or {}).get("source") or {}
    repo = source.get("repository") or ""
    if not repo:
        return None
    file_path = Path(base) / repo.replace("/", "__") / relative_path
    if not file_path.is_file():
        return None
    return json.loads(file_path.read_text(encoding="utf-8"))


def _load_bundle_scenarios(manifest: dict, job: HostedHarnessJob) -> list[dict]:
    """Load scenario.json files from bundle directories."""
    base = getattr(settings, "ALK_HOSTED_BUNDLE_DIR", "")
    if not base:
        return []
    source = (job.payload or {}).get("source") or {}
    repo = source.get("repository") or ""
    if not repo:
        return []
    bundle_dir = Path(base) / repo.replace("/", "__")
    scenarios_dir = bundle_dir / "scenarios"
    if not scenarios_dir.is_dir():
        return []
    results = []
    for scenario_path in sorted(scenarios_dir.iterdir()):
        scenario_json = scenario_path / "scenario.json"
        if scenario_json.is_file():
            results.append(json.loads(scenario_json.read_text(encoding="utf-8")))
    return results


# The payload sections launch and authoring may change; they merge key by key.
_LAUNCH_PAYLOAD_SECTIONS = ("source", "agent", "metadata")


def _launch_payload_edits(
    base: Mapping[str, Any], payload: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """The fields set during launch, by section: only those added or changed since
    ``base``, the payload as the launch read it. Raises RuntimeError for a change the
    merge would silently drop."""
    # Anything outside the merged sections would be silently dropped, so refuse it.
    other = {
        key
        for key in set(base) | set(payload)
        if key not in _LAUNCH_PAYLOAD_SECTIONS and payload.get(key) != base.get(key)
    }
    if other:
        raise RuntimeError(f"launch changed unmerged payload keys: {sorted(other)}")
    changes: dict[str, dict[str, Any]] = {}
    for section in _LAUNCH_PAYLOAD_SECTIONS:
        before = base.get(section) or {}
        after = payload.get(section) or {}
        if after is before:
            continue
        removed = set(before) - set(after)
        if removed:
            raise RuntimeError(
                f"launch removed payload {section} keys: {sorted(removed)}"
            )
        edits = {
            key: value
            for key, value in after.items()
            if key not in before or value != before[key]
        }
        if edits:
            changes[section] = edits
    return changes


def _with_launch_edits(
    payload: Mapping[str, Any], changes: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """``payload`` with the launch's edits merged in key by key, section by section."""
    merged = dict(payload)
    for section, edits in changes.items():
        merged[section] = {**(merged.get(section) or {}), **edits}
    return merged


def _save_launch_payload(job: HostedHarnessJob, payload: dict[str, Any]) -> None:
    """Merge fields set during launch without writing back the rest of its snapshot."""
    changes = _launch_payload_edits(job.payload, payload)
    if not changes:
        return

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        locked.payload = _with_launch_edits(locked.payload, changes)
        locked.save(update_fields=["payload", "updated_at"])
    # Finish staging from the same inputs used to acquire source and prepare the launch.
    job.payload = payload
    job.updated_at = locked.updated_at


def _cli_harness_egress_policy(
    *,
    policy_host: str | None,
    platform_host: str | None,
    secrets_map: Mapping[str, str],
    egress_unrestricted: bool,
) -> tuple[set[str], set[str], dict[str, str], dict[str, str]]:
    """Enforce Track B S1-S3 egress & secret isolation for CLI harness runs:
    strict two-host allowlist (trainer + Platform), empty agent proxy allowlist,
    no simulator credentials, and fail-closed refusal when unrestricted egress is enabled.
    """
    from simulate.services.rl_runs import POLICY_SECRET_ALIAS

    if egress_unrestricted:
        raise HostedHarnessError(
            "cli_harness_unrestricted_egress_refused",
            "CLI harness runs require sandbox egress enforcement; disable "
            "ALK_HOSTED_EGRESS_UNRESTRICTED.",
            status_code=422,
        )
    allowed_domains = _normalize_egress_domains(
        [h for h in (policy_host, platform_host) if h]
    )
    simulator_only_hosts = set(allowed_domains)
    simulator_env: dict[str, str] = {}
    filtered_secrets = {
        name: value
        for name, value in secrets_map.items()
        if name == POLICY_SECRET_ALIAS
    }
    return allowed_domains, simulator_only_hosts, simulator_env, filtered_secrets


_CONTROL_PLANE_FAULT_GRACE_SECONDS = 600
_CONTROL_PLANE_TRANSIENT_STATUS_CODES = frozenset({429, 502, 503, 504})


def _is_provider_control_plane_throttle_or_5xx(exc: SandboxProviderError) -> bool:
    """Return True when a provider error reflects API rate limiting (429) or a
    transient 502/503/504 control-plane fault rather than an inside-sandbox
    toolbox outage or a generic 500 failure."""
    if "toolbox" in str(exc).lower():
        return False
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code in _CONTROL_PLANE_TRANSIENT_STATUS_CODES
    return isinstance(exc, SandboxProviderRetryableError)


class HostedHarnessGateway:
    # Set instead of a client when none is configured: raised on first sandbox use.
    _provider_error: HostedHarnessError | None = None

    def __init__(self, *, require_provider: bool = True) -> None:
        from simulate.services.hosted_harness_ingress import (
            _PUBLIC_BASE_URL_DOCS_PATH,
            _SANDBOX_NOT_CONFIGURED_MESSAGE,
            _SANDBOX_SDK_MISSING_MESSAGE,
        )

        try:
            self.client = get_sandbox_provider()
        except SandboxProviderUnavailableError as exc:
            # The provider SDK is the optional `sandbox` extra. Retrying cannot
            # install it, so this is neither a 503 nor retryable.
            logger.warning("hosted_harness_sandbox_sdk_missing detail=%s", exc)
            error = HostedHarnessError(
                "sandbox_sdk_missing",
                _SANDBOX_SDK_MISSING_MESSAGE,
                status_code=501,
                retryable=False,
                details={"docs_path": _PUBLIC_BASE_URL_DOCS_PATH},
            )
            if require_provider:
                raise error from exc
            self._provider_error = error
        except SandboxProviderConfigurationError as exc:
            logger.warning(
                "hosted_harness_sandbox_provider_not_configured detail=%s", exc
            )
            error = HostedHarnessError(
                "sandbox_provider_not_configured",
                _SANDBOX_NOT_CONFIGURED_MESSAGE,
                status_code=503,
                retryable=True,
                details={"docs_path": _PUBLIC_BASE_URL_DOCS_PATH},
            )
            if require_provider:
                raise error from exc
            # Raised on first sandbox use instead: a run whose sandbox was never created can still be cancelled.
            self._provider_error = error

    # TODO: no caller since the authoring activity was removed; delete with its
    # sandbox helpers.
    def author(self, job: HostedHarnessJob) -> bytes:
        """Run ALK authoring inside an isolated managed sandbox.

        Scenario generation is model-heavy and must run off the control-plane worker. This
        provisions a throwaway sandbox with only the authoring model credentials, runs the same
        ``authoring_entrypoint`` the local SDK uses, and returns the frozen authoring archive.
        """

        _mark_stage(job, "acquiring_source")
        source_archive, commit_sha = (
            (_empty_source_archive(), "")
            if url_gym.is_website_job(job)
            else HostedSourceAcquirer().acquire(job)
        )
        payload = dict(job.payload)
        source = dict(payload["source"])
        if source["kind"] == "github":
            source["commit_sha"] = commit_sha
            payload["source"] = source
        _save_launch_payload(job, payload)
        from simulate.services.harness_agent_versions import stamp_built_commit

        stamp_built_commit(job, commit_sha)

        # An imported provider target is part of the agent source of truth. Give the isolated
        # authoring control process only the one provider credential it needs to fetch a
        # read-only, sanitized behavioral profile. It is uploaded as a one-shot file rather than
        # put in the model environment.
        authoring_target_secrets, connector = _provider_import_authoring_material(
            job, payload
        )
        logger.info(
            "hosted authoring provider profile job=%s connector=%s credential=%s",
            job.id,
            connector or "none",
            "available" if authoring_target_secrets else "unavailable",
        )

        # Authoring reaches only the model provider and the source host - never the target
        # (LiveKit/Deepgram) media secrets, which belong to the execution sandbox alone.
        authoring_key_run_id = f"author-{job.id}"
        ttl_seconds = _authoring_ttl_seconds(self.client.name)
        simulator_env, authoring_key_id, authoring_reading_token = (
            _require_scoped_model_sandbox_env(
                _platform_simulator_material(),
                run_id=authoring_key_run_id,
                ttl_seconds=ttl_seconds,
                organization_id=getattr(job, "organization_id", None),
                workspace_id=getattr(job, "workspace_id", None),
            )
        )

        authoring_domains = _authoring_egress_domains(
            simulator_env,
            connector,
            provider_profile=bool(authoring_target_secrets),
            job=job,
        )
        allowed_domains = _validate_resolved_egress_domains(
            authoring_domains,
            max_domains=self.client.max_egress_domains,
        )
        # Authoring is never bound to an agent, so it gets the mark and no export.
        simulation_mark, _accepted = _simulation_mark(job)
        from simulate.services.phone_telephony import (
            PLATFORM_DIALER_NAMES,
            PLATFORM_LIVEKIT_NAMES,
        )

        # The shared material carries no telephony; authoring never takes any.
        authoring_env = {
            name: value
            for name, value in simulator_env.items()
            if name not in {*PLATFORM_LIVEKIT_NAMES, *PLATFORM_DIALER_NAMES}
        }

        cpu_units, memory_mb, disk_gb = (
            harness_capacity.resolve_fixed_runtime_resources(payload["runtime"])
        )
        sandbox = None
        try:
            launch_spec = SandboxLaunchSpec(
                cpu_units=cpu_units,
                memory_mb=memory_mb,
                disk_gb=disk_gb,
                ttl_seconds=ttl_seconds,
                os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
                labels={
                    "futureagi.job": str(job.id),
                    "futureagi.authoring": "1",
                    **_surface_launch_labels(
                        payload, contract=authored_contract_data(job)
                    ),
                },
                allowed_domains=tuple(sorted(allowed_domains)),
            )
            _mark_stage(job, "understanding_agent")
            sandbox = self.client.create(
                launch_spec, timeout=self.client.create_timeout_seconds
            )
            sandbox.fs.upload_file(source_archive, "/work/source.tar.gz")
            sandbox.fs.upload_file(
                json.dumps(
                    # The build reads the sites only to refuse a browser agent without them; the
                    # browser starts at a run, so the build's own egress list stays as it is.
                    _with_browser_allowed_sites(
                        _with_used_scenario_keys(
                            _with_simulation_mark(
                                guest_job_document(payload), simulation_mark
                            ),
                            job,
                        ),
                        browser_sites_at_pin(payload),
                    ),
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode(),
                "/work/job.json",
            )
            authoring_secrets_arg = ""
            if authoring_target_secrets:
                authoring_secrets_path = "/run/futureagi/authoring-target-secrets.json"
                authoring_secrets_arg = (
                    f" --target-secrets {authoring_secrets_path}"
                    " --provider-profile-cache /work/provider-import-profile.json"
                )
            prepared = sandbox.process.exec(
                "tar -xzf /work/source.tar.gz -C /work && rm /work/source.tar.gz && "
                "chown -R svc-control:svc-control /work/source",
                timeout=120,
            )
            if prepared.exit_code:
                raise HostedHarnessError(
                    "authoring_source_prepare_failed",
                    str(prepared.result or "")[-500:],
                    status_code=502,
                    retryable=True,
                )
            # The authoring model session drops intermittently; a fresh output dir plus a
            # retry clears it. Early drops fail fast, so retries stay cheap. A zero exit code is
            # not enough: the scenario stage can checkpoint a valid partial suite (for example
            # 2/3). Repair that suite in place before it becomes the frozen archive consumed by
            # Bundle V2.
            attempts = max(
                1, int(getattr(settings, "ALK_HOSTED_AUTHORING_ATTEMPTS", 3))
            )
            # Settings derives this from the authoring budget.
            run_timeout = int(
                getattr(settings, "ALK_HOSTED_AUTHORING_TIMEOUT", 0)
                or int(
                    getattr(settings, "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", 3600)
                )
                + 300
            )
            detail = "authoring produced no scenarios"
            for _ in range(attempts):
                if authoring_target_secrets:
                    # The guest consumes and deletes this credential before invoking the model.
                    # If inspection itself fails, authoring retries need a fresh one-shot copy.
                    # Once the sanitized cache exists, never upload the credential again: this
                    # keeps it out of subsequent model sessions and out of the frozen archive.
                    cached_profile = sandbox.process.exec(
                        "test -f /work/provider-import-profile.json", timeout=30
                    )
                    if cached_profile.exit_code:
                        sandbox.fs.upload_file(
                            json.dumps(
                                authoring_target_secrets,
                                sort_keys=True,
                                separators=(",", ":"),
                            ).encode(),
                            authoring_secrets_path,
                        )
                        protected = sandbox.process.exec(
                            f"chmod 600 {authoring_secrets_path}", timeout=30
                        )
                        if protected.exit_code:
                            raise HostedHarnessError(
                                "authoring_secret_prepare_failed",
                                str(protected.result or "")[-500:],
                                status_code=502,
                                retryable=True,
                            )
                run = sandbox.process.exec(
                    "rm -rf /work/authoring && "
                    "python -m fi.alk.harness.authoring_entrypoint /work/job.json "
                    "--source /work/source --output /work/authoring"
                    + authoring_secrets_arg,
                    env=authoring_env,
                    timeout=run_timeout,
                )
                check = sandbox.process.exec(
                    _SCENARIO_DIRECTORY_COUNT_COMMAND,
                    timeout=30,
                )
                try:
                    produced = int(str(check.result or "0").strip() or "0")
                except ValueError:
                    produced = 0
                if run.exit_code == 0 and produced == job.scenario_count:
                    break
                if run.exit_code == 0 and produced > 0:
                    for repair_attempt in range(1, 3):
                        repair_command = _hosted_scenario_repair_command(
                            name=str(
                                job.metadata.get("agent_name")
                                or job.payload.get("name")
                                or "agent"
                            ),
                            expected=job.scenario_count,
                            actual=produced,
                        )
                        repair = sandbox.process.exec(
                            repair_command,
                            env=authoring_env,
                            timeout=run_timeout,
                        )
                        check = sandbox.process.exec(
                            _SCENARIO_DIRECTORY_COUNT_COMMAND,
                            timeout=30,
                        )
                        try:
                            produced = int(str(check.result or "0").strip() or "0")
                        except ValueError:
                            produced = 0
                        logger.info(
                            "hosted authoring scenario repair job=%s attempt=%s "
                            "expected=%s produced=%s exit=%s",
                            job.id,
                            repair_attempt,
                            job.scenario_count,
                            produced,
                            repair.exit_code,
                        )
                        if repair.exit_code == 0 and produced == job.scenario_count:
                            break
                    if produced == job.scenario_count:
                        break
                    detail = (
                        "scenario_count_mismatch: requested "
                        f"{job.scenario_count}, produced {produced} after repair"
                    )
                else:
                    detail = str(run.result or detail)[-1000:]
            else:
                raise HostedHarnessError(
                    "authoring_failed", detail, status_code=422, retryable=False
                )
            # Preserve the validated environment bundle with the authored inputs.
            # Later simulation Runs restore this exact snapshot instead of
            # regenerating or re-authoring the environment.
            # umask 077: the archive holds every case, and /tmp is readable by every user.
            packed = sandbox.process.exec(
                "umask 077; " + _authoring_archive_command("/tmp/authoring.tar.gz"),
                timeout=180,
            )
            if packed.exit_code:
                raise HostedHarnessError(
                    "authoring_pack_failed",
                    str(packed.result or "")[-500:],
                    status_code=502,
                    retryable=True,
                )
            return read_archive_bytes(sandbox, "/tmp/authoring.tar.gz", timeout=300)
        finally:
            if sandbox is not None:
                try:
                    sandbox.delete()
                except Exception:  # noqa: BLE001 - best-effort cleanup of throwaway sandbox
                    pass
            _revoke_sandbox_credentials(
                authoring_key_run_id,
                key_id=authoring_key_id,
                reading_token=authoring_reading_token,
            )

    def _raise_for_aborted_launch(
        self,
        job_id: Any,
        *,
        supports_capacity_deferral: bool,
    ) -> NoReturn:
        live = (
            HostedHarnessJob._base_manager.filter(id=job_id)
            .values("deleted", "state", "cancel_requested_at")
            .first()
        )
        if (
            live is None
            or live["deleted"]
            or live["state"] in _ENDED_JOB_STATES
            or live["state"] == HostedHarnessJob.State.CLEANING_UP
            or live["cancel_requested_at"] is not None
        ):
            raise LaunchStopped()
        if supports_capacity_deferral:
            raise SandboxCapacityDeferred(
                "sandbox acquiring lease lost before create completed",
                retry_after_seconds=5.0,
            )
        raise HostedHarnessError(
            "sandbox_acquiring_lease_lost",
            "sandbox acquiring lease expired before launch completed",
            status_code=503,
            retryable=True,
        )

    @staticmethod
    def _owns_launch_slot(
        slot_id: str | None, abort_event: threading.Event | None
    ) -> bool:
        if abort_event is not None and abort_event.is_set():
            return False
        if slot_id and is_slot_superseded(slot_id):
            return False
        return True

    @staticmethod
    def _owns_certify_release(
        slot_id: str | None, abort_event: threading.Event | None
    ) -> bool:
        if abort_event is not None and abort_event.is_set():
            return False
        if slot_id:
            row = (
                SandboxSlot._base_manager.filter(id=slot_id)
                .values("state", "release_reason", "kind", "owner_id", "created_at")
                .first()
            )
            if row is not None and row["state"] == SandboxSlot.State.RELEASED:
                if row["release_reason"] in (
                    "pre_attempt_retry",
                    "canceled",
                    "terminal",
                    "launch_failed",
                    "launch_aborted",
                    "superseded",
                ):
                    return False
                if row["release_reason"] == "lease_expired" and is_slot_superseded(
                    slot_id, prior=row
                ):
                    return False
        return True

    def launch(
        self,
        job: HostedHarnessJob,
        *,
        endpoint_base_url: str,
        slot_id: str | None = None,
        supports_capacity_deferral: bool = False,
        abort_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> HostedHarnessAttempt:
        from simulate.services.harness_versioning import assembly as bundle_cache

        effective_abort = abort_event if abort_event is not None else threading.Event()
        slot_state: dict[str, Any] = {
            "slot_id": slot_id,
            "handled": False,
            "transitioning": False,
            "live_sandbox_unconfirmed": False,
        }
        if slot_id and (
            effective_abort.is_set()
            or not refresh_acquiring_lease(slot_id, ttl_seconds=ACQUIRING_LEASE_SECONDS)
        ):
            slot_state["handled"] = True
            self._raise_for_aborted_launch(
                job.id, supports_capacity_deferral=supports_capacity_deferral
            )
        try:
            with slot_lease_heartbeat(
                lambda: (
                    slot_state["slot_id"]
                    if not (slot_state["handled"] or slot_state["transitioning"])
                    else None
                ),
                acquiring=True,
                lease_seconds=ACQUIRING_LEASE_SECONDS,
                on_lost=effective_abort.set,
            ):
                attempt, handled = self._launch_with_slot(
                    job,
                    endpoint_base_url=endpoint_base_url,
                    slot_id=slot_id,
                    supports_capacity_deferral=supports_capacity_deferral,
                    slot_state=slot_state,
                    abort_event=effective_abort,
                    cancel_event=cancel_event,
                )
            if handled:
                slot_state["handled"] = True
            return attempt
        except bundle_cache.CertifyWaitRequired:
            active_slot_id = slot_state["slot_id"]
            if (
                active_slot_id
                and not slot_state["handled"]
                and not slot_state["live_sandbox_unconfirmed"]
            ):
                release_slot(active_slot_id, reason="certify_wait", allow_active=False)
                slot_state["handled"] = True
            raise
        except _LaunchCancelled:
            raise
        except Exception:
            if self._owns_certify_release(slot_state["slot_id"], effective_abort):
                bundle_cache.release_certify_claim_best_effort(job)
            raise
        finally:
            active_slot_id = slot_state["slot_id"]
            if (
                active_slot_id
                and not slot_state["handled"]
                and not slot_state["live_sandbox_unconfirmed"]
            ):
                release_slot(
                    active_slot_id, reason="phase_a_exited", allow_active=False
                )

    def _acquire_slot_inline_for_launch(
        self,
        job: HostedHarnessJob,
        *,
        supports_capacity_deferral: bool,
    ) -> str:
        attempts = 1 if supports_capacity_deferral else 4
        for attempt_idx in range(attempts):
            decision = try_acquire_hosted_job_slot(
                job.id, create_timeout_seconds=self.client.create_timeout_seconds
            )
            if decision.canceled:
                raise LaunchStopped()
            if decision.settled and decision.attempt_id:
                settled = HostedHarnessAttempt.no_workspace_objects.select_related(
                    "job"
                ).get(id=decision.attempt_id)
                raise AlreadyLaunched(settled)
            if decision.admitted and decision.slot_id:
                return decision.slot_id
            if supports_capacity_deferral:
                raise SandboxCapacityDeferred(
                    "sandbox capacity temporarily full",
                    retry_after_seconds=decision.retry_after_seconds or 5.0,
                )
            if attempt_idx + 1 < attempts:
                floor = max(5.0, min(15.0, decision.retry_after_seconds or 5.0))
                time.sleep(random.uniform(floor * 0.5, floor))
        raise HostedHarnessError(
            "sandbox_capacity_full",
            "Hosted sandbox capacity is temporarily full; retry shortly.",
            status_code=429,
            retryable=True,
        )

    def _record_launch_failure(
        self,
        attempt: HostedHarnessAttempt,
        exc: Exception,
        *,
        sandbox: Any = None,
        unverified_sandbox_id: str | None = None,
    ) -> HostedHarnessAttempt:
        provider_status_code = getattr(exc, "status_code", None)
        provider_reason = None
        provider_message = str(exc).lower()
        if (
            "organization is suspended" in provider_message
            and "depleted credits" in provider_message
        ):
            provider_reason = "organization_suspended_depleted_credits"
        details: dict[str, Any] = {
            "provider": self.client.name,
            "exception_type": type(exc).__name__,
        }
        if isinstance(provider_status_code, int):
            details["provider_status_code"] = provider_status_code
        if provider_reason:
            details["provider_reason"] = provider_reason
        attempt.terminal_stage = "failed"
        if isinstance(exc, HostedHarnessError):
            if exc.code == EGRESS_BLOCKED:
                hosts = blocked_hosts_from(exc.details)
                if hosts:
                    details["blocked_hosts"] = hosts
            attempt.terminal_failure = {
                "domain": "agent" if exc.code == EGRESS_BLOCKED else "environment",
                "stage": (
                    "validating_environment"
                    if exc.code in _BUNDLE_CACHE_FAILURES
                    else "acquiring_source"
                ),
                "code": exc.code,
                "message": exc.message,
                "details": details,
            }
        else:
            attempt.terminal_failure = {
                "domain": "infrastructure",
                "stage": "queued",
                "code": "sandbox_launch_failed",
                "message": (
                    "sandbox failed after guest dispatch"
                    if attempt.state == HostedHarnessAttempt.State.RUNNING
                    else "sandbox failed before the guest entrypoint started"
                ),
                "details": details,
            }
        # A follow-up (e.g. notifying the builder) can fail after dispatch.
        # Keep its claim until cleanup verifies that the sandbox is gone.
        attempt.state = (
            HostedHarnessAttempt.State.CLEANING_UP
            if attempt.state == HostedHarnessAttempt.State.RUNNING
            else HostedHarnessAttempt.State.FAILED
        )
        verdict, attr_fields = _apply_failure_attribution(
            attempt,
            exit_code=None,
            platform_cause=str((attempt.terminal_failure or {}).get("code") or "")
            or None,
        )
        attempt.save(
            update_fields=[
                "terminal_stage",
                "terminal_failure",
                "state",
                "updated_at",
                *attr_fields,
            ]
        )
        _emit_attribution_side_effects(attempt, verdict, exit_code=None)
        provider_rejects_retry = _refuses_retry(provider_status_code)
        retry_pending = (
            not provider_rejects_retry
            and (not isinstance(exc, HostedHarnessError) or exc.retryable)
            and self._should_retry(attempt, "infrastructure")
        )
        if sandbox is None and not unverified_sandbox_id:
            _revoke_sandbox_credentials(f"job-{attempt.job_id}")
            job = record_cleanup(
                attempt.id,
                provider_ref="",
                verified_absent=True,
                retry_pending=retry_pending,
                details={"provider": self.client.name, "sandbox_created": False},
            )
            if job.state in _ENDED_JOB_STATES or retry_pending:
                _release_remote_browser_semaphore_best_effort(job)
        else:
            try:
                job = self._delete_and_record(attempt, retry_pending=retry_pending)
            except Exception:  # noqa: BLE001 - the delete is asked once more below
                logger.exception(
                    "hosted failed launch could not delete sandbox "
                    "attempt=%s provider_ref=%s",
                    attempt.id,
                    attempt.provider_ref,
                )
                job = self._delete_and_record(attempt, retry_pending=retry_pending)
        forget_attempt_redaction_values(attempt.id)
        attempt.job = job
        return attempt

    def _delete_superseded_attempts_by_ids(self, attempt_ids: list[uuid.UUID]) -> None:
        if not attempt_ids:
            return
        stale = HostedHarnessAttempt.no_workspace_objects.filter(
            id__in=attempt_ids,
            provider_ref__isnull=False,
            cleanup_verified_at__isnull=True,
        ).exclude(provider_ref="")
        for attempt in stale:
            try:
                self._delete_and_record(attempt)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "superseded sandbox cleanup failed attempt=%s provider_ref=%s",
                    attempt.id,
                    attempt.provider_ref,
                )

    def _launch_with_slot(
        self,
        job: HostedHarnessJob,
        *,
        endpoint_base_url: str,
        slot_id: str | None = None,
        supports_capacity_deferral: bool = False,
        slot_state: dict[str, Any] | None = None,
        abort_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[HostedHarnessAttempt, bool]:
        with ExitStack() as container_agent_stack:
            return self._launch_with_slot_impl(
                job,
                endpoint_base_url=endpoint_base_url,
                slot_id=slot_id,
                supports_capacity_deferral=supports_capacity_deferral,
                slot_state=slot_state,
                abort_event=abort_event,
                cancel_event=cancel_event,
                container_agent_stack=container_agent_stack,
            )

    def _launch_with_slot_impl(
        self,
        job: HostedHarnessJob,
        *,
        endpoint_base_url: str,
        slot_id: str | None = None,
        supports_capacity_deferral: bool = False,
        slot_state: dict[str, Any] | None = None,
        abort_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        container_agent_stack: ExitStack | None = None,
    ) -> tuple[HostedHarnessAttempt, bool]:
        if slot_state is None:
            slot_state = {"slot_id": slot_id, "handled": False}
        effective_abort = abort_event if abort_event is not None else threading.Event()
        from simulate.services.harness_versioning import assembly as bundle_cache
        from simulate.services.harness_versioning.validation import (
            certify_only,
            check_deadline,
            proves_scenarios,
            proving_only,
            reading_only,
            reads_agent,
        )

        # A launch replayed after its response was lost (or any launch of a job that is
        # settled or already running its guest) hands back what the first one did, before
        # it acquires source, stamps a commit or touches the job.
        cycle = launch_cycle(job)
        launched = launched_attempt(job.id, expected_cycle=cycle)
        if launched is not None:
            # Its guest may be waiting for an ask the launch that started it never sent.
            self._recover_follow_up(launched, endpoint_base_url)
            return launched, False
        refused = self._finish_refused_cleanup(job)
        if refused is not None:
            return refused, False
        provided_bundle = bool(
            (job.payload.get("metadata") or {}).get("provided_bundle")
        )
        from simulate.services.phone_telephony import (
            refuse_disallowed_destination,
            refuse_while_platform_telephony_paused,
        )

        # Re-check the saved PSTN destination against current dial policy before any
        # attempt or sandbox is created, whether or not the pause is on (a permanently
        # disallowed destination gets a permanent 422 rather than a transient 503 pause).
        refuse_disallowed_destination(job.payload)
        # A job whose provider calls back into the sandbox needs public ingress; one queued
        # under a provider without it stops here, before source, attempt or sandbox.
        from simulate.services.hosted_harness_ingress import (
            refuse_callbacks_without_ingress,
        )

        refuse_callbacks_without_ingress(job.payload)
        # A run or rerun that would call over the platform LiveKit project stops while
        # it is paused, before source, attempt or sandbox. Its credential names resolve
        # `auto` as the egress policy does; resolve_authored_connector below only ever
        # turns `auto` into LiveKit, which needs no platform telephony.
        credential_names = (job.payload.get("agent") or {}).get("secret_refs") or {}
        refuse_while_platform_telephony_paused(
            job.payload, _effective_connector(job.payload, credential_names)
        )
        validation = certify_only(job)
        # A certified pairing's check only reads its agent version's tools, or only proves its scenarios.
        only_reading = validation and (reading_only(job) or proving_only(job))
        if (
            validation
            and not provided_bundle
            and not only_reading
            and bundle_cache.assembled_bundle_ready(job)
        ):
            # Certified meanwhile, by a run or another validation: nothing to launch.
            if slot_id:
                release_slot(slot_id, reason="no_sandbox_needed")
                slot_state["handled"] = True
            return self._complete_without_sandbox(job, endpoint_base_url), True
        reviewed = reviewed_builds.launch_material(job)
        _raise_if_cancelled(cancel_event)
        if not provided_bundle and not reviewed:
            certify_wait = bundle_cache.peek_certify_wait(job)
            if certify_wait is not None:
                raise certify_wait
        _mark_stage(job, "acquiring_source")
        source_archive, commit_sha = (
            (_empty_source_archive(), "")
            if url_gym.is_website_job(job)
            else HostedSourceAcquirer().acquire(job)
        )
        # A pinned run replays its assembled pair; on a cache miss it certifies it first.
        assembled, assembly_error = (
            (None, None) if provided_bundle or reviewed else _prepare_assembly(job)
        )
        if (
            validation
            and not provided_bundle
            and not only_reading
            and assembly_error is None
            and assembled is not None
            and assembled.hit
            and bundle_cache.assembled_bundle_ready(job)
        ):
            # Certified while waiting or racing: complete without starting a sandbox.
            if slot_id:
                release_slot(slot_id, reason="no_sandbox_needed")
                slot_state["handled"] = True
            return self._complete_without_sandbox(job, endpoint_base_url), True
        if (
            validation
            and not provided_bundle
            and not only_reading
            and assembly_error is None
            and (assembled is None or assembled.hit)
        ):
            assembly_error = bundle_cache.assembly_unavailable()
        certify = provided_bundle or (assembled is not None and not assembled.hit)
        authoring_archive = None if reviewed else _authoring_archive_for(job)
        from simulate.services.harness_designs import (
            design_launch_for,
            with_design_attempt,
        )
        from simulate.services.harness_releases import (
            CODE_AGENT,
            adaptation_launch_for,
            adaptation_of,
            apply_frozen_simulator,
            customization_launch_for,
            release_launch_for,
        )
        from simulate.services.public_benchmark_runtime.e2b_jobs import (
            benchmark_job_egress_domains,
            benchmark_launch_for,
        )

        # A run of a composition receives immutable releases instead of an authoring archive;
        # an adaptation receives the releases it adapts the agent to and runs nothing else; a
        # design receives its template, its documents and, continued, its checkpoint; a public
        # benchmark worker runs parity/sealing inside E2B.
        release = release_launch_for(job)
        adaptation = adaptation_launch_for(job)
        design = design_launch_for(job)
        # A copy of a ready environment receives the releases its builder starts from.
        customization = customization_launch_for(job)
        controller_design = design or customization
        benchmark_job = benchmark_launch_for(job)
        # What is staged in the sandbox: a job carries one of these at most.
        staged = release or adaptation or design or customization or benchmark_job
        from simulate.services.harness_build_checkpoint import (
            BUILD_RESUME_KEY,
            BUILD_USER_INPUTS_KEY,
            USER_INPUTS_SANDBOX_PATH,
            ResumePoint,
            build_checkpoint_of,
            fall_back_to_start,
            load_build_checkpoint,
            normalize_resume_point,
            record_checkpoint_fallback_event,
        )

        build_checkpoint_archive: bytes | None = None
        build_resume_stage = "checks" if authoring_archive is not None else "start"
        checkpoint_fallback_from: str | None = None
        if (
            authoring_archive is None
            and job.environment_id is None
            and staged is None
            and not reviewed
            and not validation
            and not provided_bundle
        ):
            raw_metadata = (job.payload or {}).get("metadata") or {}
            raw_resume = raw_metadata.get(BUILD_RESUME_KEY)
            resume_meta: dict[str, Any] = (
                raw_resume if isinstance(raw_resume, dict) else {}
            )
            checkpoint_meta = build_checkpoint_of(job) or {}
            requested_resume = resume_meta.get("resume_stage") or checkpoint_meta.get(
                "resume_stage"
            )
            candidate_stage = normalize_resume_point(requested_resume)
            if candidate_stage in ("world", "scenarios", "validation", "checks"):
                restore_stage: ResumePoint = (
                    "validation" if candidate_stage == "checks" else candidate_stage
                )
                if checkpoint_meta.get("object_key"):
                    build_checkpoint_archive = load_build_checkpoint(
                        job, resume_stage=restore_stage
                    )
                if build_checkpoint_archive is not None:
                    build_resume_stage = restore_stage
                else:
                    fall_back_to_start(job, requested_stage=candidate_stage)
                    checkpoint_fallback_from = candidate_stage
        payload = dict(job.payload)
        if authoring_archive is not None:
            # Resolve cached authoring created before connector resolution shipped as well as
            # newly-authored jobs. This must happen before network policy and job.json are built.
            payload = resolve_authored_connector(payload, authoring_archive)
        elif build_checkpoint_archive is not None:
            payload = resolve_authored_connector(payload, build_checkpoint_archive)
        hosted_agent_model = (
            str(((payload.get("agent") or {}).get("config") or {}).get("model") or "")
            if (payload.get("agent") or {}).get("connector") == "hosted_agent"
            else ""
        )
        simulator_env = _platform_simulator_material()
        if release is not None:
            # The manifest froze these at submission; a run never uses later settings.
            apply_frozen_simulator(simulator_env, release.simulator)
        # A chat-driven "add N scenarios" request replays the frozen world but re-runs
        # scenario-gen (extend) against it. The marker persists across infra retries and
        # is cleared only once the extended authoring is stored
        # (freeze_authoring_archive), so a mid-flight retry re-extends to the same total
        # instead of replaying the old set.
        extend_command = (
            _extend_command_for(job, payload) if authoring_archive is not None else None
        )
        source = dict(payload["source"])
        if source["kind"] == "github":
            source["commit_sha"] = commit_sha
        payload["source"] = source
        # A fresh build from a version already read starts from that reading; only the
        # conversation's harness takes one.
        seed_contract: bytes | None = None
        seed_error: HostedHarnessError | None = None
        if (
            authoring_archive is None
            and build_checkpoint_archive is None
            and customization is None
            and benchmark_job is None
            and not url_gym.is_website_job(job)
            and not (payload.get("metadata") or {}).get("simulation_only")
            and getattr(settings, "ALK_HOSTED_BUILDER_SESSION", True)
        ):
            try:
                seed_contract = _seed_contract_for(job)
            except HostedHarnessError as exc:
                seed_error = exc
                structlog_logger.warning(
                    "hosted_build_approved_design_not_seeded",
                    job_id=str(job.id),
                    code=exc.code,
                    exc_info=True,
                )
        if seed_contract is not None:
            payload["metadata"] = {
                **(payload.get("metadata") or {}),
                "seeded_contract": True,
            }
        from simulate.services import harness_build_questions

        if harness_build_questions.enabled(job):
            payload["metadata"] = {
                **(payload.get("metadata") or {}),
                "input_requests": harness_build_questions.capability(job),
            }
        if authoring_archive is None:
            _read_connected_profile(job)
        seed_profile = _seed_profile_for(job) if seed_contract is not None else None
        # Only the launch's own edits are published, under the registration lock
        # (accept_source). A change the merge cannot carry fails here, before anything
        # is registered.
        launch_edits = _launch_payload_edits(job.payload, payload)

        def accept_source(locked: HostedHarnessJob) -> None:
            from simulate.services.harness_agent_versions import stamp_built_commit

            # Only the worker registering the attempt can publish its resolved inputs.
            # They merge key by key into the locked row, so fields saved since the
            # launch read the job, including results accepted meanwhile, stay.
            prior_pin = locked.payload["source"].get("commit_sha")
            if commit_sha and prior_pin and prior_pin.lower() != commit_sha.lower():
                raise HostedHarnessError(
                    "source_pin_changed",
                    "An earlier launch pinned the source; retry with that commit",
                    retryable=True,
                )
            accepted = _with_launch_edits(locked.payload, launch_edits)
            if accepted != locked.payload:
                locked.payload = accepted
                locked.save(update_fields=["payload", "updated_at"])
            stamp_built_commit(locked, commit_sha)

        job.payload = payload
        # Bundle authoring is performed inside the sandbox. The platform sends source plus any
        # frozen authoring inputs; it does not select or execute a host-side bundle.
        customer_secrets = PlatformSecretResolver().resolve(job)
        secrets_map = dict(customer_secrets)
        from simulate.services.rl_runs import (
            POLICY_SECRET_ALIAS,
            policy_launch,
            policy_model,
        )

        # RL path B: the trainer's key rides secrets.json beside the agent's own, and only
        # the relay in front of the agent reads it.
        policy = policy_launch(job)
        if policy is not None:
            secrets_map = {**secrets_map, POLICY_SECRET_ALIAS: policy[1]}
        # Cloud browser provider key (Future AGI-managed account): rides secrets.json with
        # purpose=browser_provider so only the harness process can read it.
        browser_provider_secrets = resolve_platform_browser_provider_secrets(payload)
        if browser_provider_secrets:
            secrets_map = {**secrets_map, **browser_provider_secrets}
        # A job still stored on ``auto`` with Vapi or Retell keys is refused below,
        # before any sandbox exists: no launch reads a connector from key names.
        connector_error = _explicit_connector_refusal(payload, secrets_map)
        from simulate.services.phone_telephony import sandbox_phone_telephony

        # What the step list below runs, decided once here so that the telephony sent
        # and the steps that may use it cannot disagree.
        proves_only = validation and proving_only(job)
        reads_only = only_reading and not certify and not proves_only
        own_command = adaptation or design or customization
        runs_entrypoint = _runs_hosted_entrypoint(
            own_command=own_command,
            release=release,
            validation=validation,
            reviewed=reviewed,
        )
        may_call = _launch_may_place_calls(
            runs_entrypoint=runs_entrypoint,
            own_command=own_command,
            validation=validation,
            reads_only=reads_only,
        )
        if may_call:
            # Platform telephony only for a job whose simulated caller uses it, and only
            # when its steps may place a call. Added before the egress list and the job
            # document are derived from these values.
            simulator_env.update(sandbox_phone_telephony(payload))
        authoring_target_secrets, _authoring_connector = (
            _provider_import_authoring_material(job, payload)
            if authoring_archive is None
            and release is None
            and adaptation is None
            and design is None
            and customization is None
            and benchmark_job is None
            and seed_profile is None
            else ({}, "")
        )
        from simulate.services.harness_capacity import configured_capacity

        # The export decision needs the selected snapshot, so capacity comes first. A release
        # run's manifest froze the runtime its whole selection runs on, whatever it runs again.
        try:
            capacity = configured_capacity(
                payload if release is not None else scope_dispatch_to_rerun(payload)
            )
        except ValueError as exc:
            raise HostedHarnessError(
                "sandbox_capacity_unavailable",
                str(exc),
                status_code=503,
            ) from exc
        selected_snapshot = capacity.snapshot_name or self.client.runtime_name
        platform_host = _hostname_from_url(endpoint_base_url)
        allowed_domains = _resolved_egress_domains(
            payload,
            secrets_map,
            simulator_env,
            platform_host,
            browser_sites=browser_sites_at_pin(payload),
        )
        code_agent_release = release is not None and isinstance(
            (payload.get("metadata") or {}).get(CODE_AGENT), dict
        )
        installs_agent_packages = (
            (payload.get("source") or {}).get("kind") in _CODE_SOURCE_KINDS
            and bool((payload.get("metadata") or {}).get("simulation_only"))
            and not code_agent_release
        )
        if (
            (payload.get("source") or {}).get("kind") in _CODE_SOURCE_KINDS
            and not (payload.get("metadata") or {}).get("simulation_only")
        ) or code_agent_release:
            # A build of a code agent's environment installs and starts the agent's own code to
            # check what it builds, and a code agent's run starts it beside the world, so both
            # reach the package indexes and source hosts authoring does.
            # A simulation-only code-source run gains only the package index hosts it installs
            # from, added at launch with their own domain-limit failure. A cache miss adds
            # certification's hosts separately, with its own domain-limit failure handling.
            authoring_hosts = _authoring_egress_domains(
                simulator_env,
                "",
                provider_profile=False,
                job=job,
                language=_code_agent_runtime_language(payload),
            )
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *authoring_hosts]
            )
        if release is None and url_gym.is_website_job(job):
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *url_gym.authoring_egress(job)]
            )
        if benchmark_job is not None:
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *benchmark_job_egress_domains(job)]
            )
        if design is not None and design.egress_hosts:
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *design.egress_hosts]
            )
        simulator_only_hosts: set[str] = set()
        all_secrets_map = dict(secrets_map)
        is_cli_harness = bool(
            policy is not None and (payload.get("metadata") or {}).get("cli_harness")
        )
        if policy is not None:
            policy_host = _hostname_from_url(policy[0])
            if is_cli_harness:
                (
                    allowed_domains,
                    simulator_only_hosts,
                    simulator_env,
                    secrets_map,
                ) = _cli_harness_egress_policy(
                    policy_host=policy_host,
                    platform_host=platform_host,
                    secrets_map=secrets_map,
                    egress_unrestricted=bool(
                        getattr(settings, "ALK_HOSTED_EGRESS_UNRESTRICTED", False)
                    ),
                )
            else:
                # The agent's model is the trainer's: the provider hosts its own keys and model base
                # URLs would open stay closed, even when the customer lists one, so it cannot answer
                # without the trainer. A tool's base URL (CRM_BASE_URL) and any other customer-listed
                # host stay open, as do hosts the run itself needs at the sandbox firewall (the
                # trainer's, the simulator's providers and gateway, Platform).
                # The agent's own target_provider model keys are left out of secrets.json, and the
                # agent process's egress allowlist drops simulator-only provider/gateway/Vertex hosts.
                simulator_hosts = _provider_egress_domains(simulator_env)
                gateway_host = _hostname_from_url(simulator_env.get("AGENTCC_BASE_URL"))
                if gateway_host:
                    simulator_hosts.add(gateway_host)
                needed = simulator_hosts | {policy_host, platform_host}
                model_secrets = {
                    name: value
                    for name, value in secrets_map.items()
                    if _is_target_model_secret(name)
                    or _MODEL_BASE_URL_ALIAS.fullmatch(str(name).upper())
                }
                allowed_domains -= _provider_egress_domains(model_secrets) - needed
                if policy_host:
                    allowed_domains.add(policy_host)
                secrets_map = {
                    name: value
                    for name, value in secrets_map.items()
                    if name == POLICY_SECRET_ALIAS or not _is_target_model_secret(name)
                }
                kept_agent_hosts = _provider_egress_domains(
                    {
                        name: value
                        for name, value in secrets_map.items()
                        if not _MODEL_BASE_URL_ALIAS.fullmatch(str(name).upper())
                    }
                )
                customer_egress_input = (payload.get("security") or {}).get(
                    "allowed_egress_domains"
                ) or []
                if isinstance(customer_egress_input, str):
                    customer_egress_input = [customer_egress_input]
                customer_hosts = _normalize_egress_domains(customer_egress_input)
                sim_model_secrets = {
                    name: value
                    for name, value in simulator_env.items()
                    if _is_target_model_secret(
                        str(name).upper().removeprefix("SIMULATOR_")
                    )
                    or _MODEL_BASE_URL_ALIAS.fullmatch(
                        str(name).upper().removeprefix("SIMULATOR_")
                    )
                }
                protected_model_hosts = (
                    _provider_egress_domains(model_secrets)
                    | _provider_egress_domains(sim_model_secrets)
                    | set(_model_hosts(all_secrets_map, simulator_env))
                    | {
                        host
                        for host in (
                            _hostname_from_url(
                                simulator_env.get("ALK_CLAUDE_GATEWAY_URL")
                            ),
                        )
                        if host
                    }
                )
                protected_model_hosts.update(
                    host
                    for host in simulator_hosts | kept_agent_hosts | customer_hosts
                    if _is_model_api_host(host)
                )
                simulator_only_hosts = (
                    {host for host in simulator_hosts if host}
                    - (kept_agent_hosts - protected_model_hosts)
                    - (customer_hosts - protected_model_hosts)
                    - ({policy_host} if policy_host else set())
                )
        # Validate customer inputs independently so their existing API-level cap and
        # private-host protection remain fail-closed; the resolved cap is checked
        # after wildcard minimization and provider/connector additions.
        _validate_egress_domains(payload["security"]["allowed_egress_domains"])
        allowed_domains = _validate_resolved_egress_domains(
            allowed_domains,
            max_domains=self.client.max_egress_domains,
        )
        # E2B can combine domain and CIDR rules, which keeps LiveKit/WebRTC UDP media bounded.
        # Daytona deliberately ignores CIDRs to preserve its established domain-only behavior.
        unrestricted = bool(getattr(settings, "ALK_HOSTED_EGRESS_UNRESTRICTED", False))
        # The run's own install needs come before the observability export, which may drop
        # its collector host past the cap. An unrestricted provider ignores the allow list,
        # so it takes neither the package hosts nor their cap. A failure is recorded at the
        # launch stage below.
        install_egress_error: HostedHarnessError | None = None
        if (
            installs_agent_packages
            and not certify
            and not unrestricted
            and not is_cli_harness
        ):
            try:
                allowed_domains = _with_package_install_egress(
                    allowed_domains,
                    max_domains=self.client.max_egress_domains,
                    language=_code_agent_runtime_language(payload),
                    include_python_downloads=_code_agent_requires_python_download(
                        payload
                    ),
                )
            except HostedHarnessError as exc:
                install_egress_error = exc
        # Decided before the attempt is registered or a sandbox exists, and applied in one
        # step below, so a failure anywhere in it leaves the secrets, the egress list and
        # the document exactly as they were.
        # A run that fails at launch plans no export, so no hidden project or key is made
        # for it.
        if install_egress_error is not None or is_cli_harness:
            export_plan = _ExportPlan()
        else:
            export_plan = _plan_observability_export(
                job,
                payload,
                selected_snapshot=selected_snapshot,
                allowed_domains=allowed_domains,
                max_egress_domains=self.client.max_egress_domains,
            )
        simulation_mark, mark_accepted = _simulation_mark(
            job,
            export_plan,
            model_hosts=_model_hosts(all_secrets_map, simulator_env, payload),
        )
        if not mark_accepted:
            # A guest must never get our key without the dictionary that says what to do
            # with it.
            export_plan = _ExportPlan()
        secrets_map = {**secrets_map, **dict(export_plan.secrets)}
        if export_plan.egress_domains is not None:
            allowed_domains = set(export_plan.egress_domains)
        prepared_dispatch = prepare_dispatch_payload(
            payload,
            secrets_map,
            simulator_secrets=simulator_env,
            browser_provider_secrets=browser_provider_secrets,
            job=job,
        )
        ephemeral_key_run_id = f"job-{job.id}"
        minted_key_id: str | None = None
        minted_reading_token: str | None = None
        key_handed_off = False
        try:
            dispatch_payload = scope_dispatch_to_rerun(prepared_dispatch)
            if harness_build_questions.enabled(job):
                dispatch_payload["metadata"] = {
                    **(dispatch_payload.get("metadata") or {}),
                    "input_requests": harness_build_questions.capability(job),
                }
            if export_plan.secrets:
                dispatch_payload = attach_observability_export_secret_refs(
                    dispatch_payload, [alias for alias, _value in export_plan.secrets]
                )
            dispatch_payload = _with_used_scenario_keys(
                _with_simulation_mark(dispatch_payload, simulation_mark), job
            )
            if policy is not None:
                dispatch_payload = _with_policy_endpoint(
                    dispatch_payload, policy[0], policy[2], model=policy_model(job)
                )
            registered_snapshot_digest = (
                capacity.snapshot_digest or self.client.runtime_digest
            )
            if release is not None and (
                release.runtime["image_name"],
                release.runtime["image_digest"],
            ) != (selected_snapshot, registered_snapshot_digest):
                raise HostedHarnessError(
                    "run_manifest_runtime_changed",
                    "the sandbox runtime changed since this run was submitted; submit it again",
                    status_code=409,
                )
            if self.client.name != "daytona" and (
                (
                    capacity.snapshot_name
                    and capacity.snapshot_name != self.client.runtime_name
                )
                or (
                    capacity.snapshot_digest
                    and capacity.snapshot_digest != self.client.runtime_digest
                )
            ):
                raise HostedHarnessError(
                    "sandbox_capacity_unavailable",
                    "configured resource profile does not match the selected sandbox runtime",
                    status_code=503,
                )
            # Phase A: Handle pre-sandbox refusal errors before creating any provider sandbox.
            certify_egress_error: HostedHarnessError | None = None
            if certify and not (
                connector_error or assembly_error or seed_error or install_egress_error
            ):
                try:
                    allowed_domains = _with_certify_egress(
                        allowed_domains,
                        simulator_env,
                        max_domains=self.client.max_egress_domains,
                        language=_code_agent_runtime_language(payload),
                        include_source_hosts=_certify_include_source_hosts(payload),
                        include_python_downloads=_code_agent_requires_python_download(
                            payload
                        ),
                    )
                except HostedHarnessError as exc:
                    certify_egress_error = exc
            prelaunch_error = (
                connector_error
                or assembly_error
                or seed_error
                or install_egress_error
                or certify_egress_error
            )
            if prelaunch_error is not None:
                if slot_id:
                    release_slot(slot_id, reason="prelaunch_error")
                    slot_state["handled"] = True
                bundle_cache.release_certify_claim_best_effort(job)
                try:
                    prelaunch_capability = register_attempt(
                        job.id,
                        endpoint_base_url=endpoint_base_url,
                        snapshot_name=selected_snapshot,
                        snapshot_digest=registered_snapshot_digest,
                        resume_launched=True,
                        expected_cycle=cycle,
                    )
                except NothingToLaunch as settled:
                    if settled.attempt is None:
                        raise
                    self._recover_follow_up(settled.attempt, endpoint_base_url)
                    if getattr(settled.attempt.job, "state", None) in _ENDED_JOB_STATES:
                        _release_remote_browser_semaphore_best_effort(
                            settled.attempt.job
                        )
                    return settled.attempt, True
                attempt = prelaunch_capability.attempt
                if commit_sha:
                    attempt.source_digest = (
                        f"sha256:{commit_sha}" if len(commit_sha) == 64 else commit_sha
                    )
                attempt.save(
                    update_fields=["source_digest", "bundle_digest", "updated_at"]
                )
                return self._record_launch_failure(attempt, prelaunch_error), True

            try:
                prepared_job, admitted_parallelism, stale_ids = (
                    prepare_launch_before_sandbox(
                        job.id,
                        snapshot_digest=registered_snapshot_digest,
                        expected_cycle=cycle,
                        accept_source=accept_source,
                    )
                )
            except NothingToLaunch as settled:
                if settled.attempt is None:
                    raise
                self._recover_follow_up(settled.attempt, endpoint_base_url)
                if getattr(settled.attempt.job, "state", None) in _ENDED_JOB_STATES:
                    _release_remote_browser_semaphore_best_effort(settled.attempt.job)
                return settled.attempt, False

            job = prepared_job
            self._delete_superseded_attempts_by_ids(stale_ids)

            dispatch_payload = scope_dispatch_to_registered(dispatch_payload, job)
            pending_attempt_id = uuid.uuid4()
            next_attempt_number = int(job.current_attempt_number or 0) + 1
            if policy is not None:
                metadata = dict(dispatch_payload.get("metadata") or {})
                policy_endpoint = dict(metadata.get("policy_endpoint") or {})
                policy_endpoint["rl_attempt"] = next_attempt_number
                metadata["policy_endpoint"] = policy_endpoint
                metadata["rl_attempt"] = next_attempt_number
                dispatch_payload["metadata"] = metadata
            if design is not None:
                dispatch_payload["metadata"] = design.guest_metadata(
                    dispatch_payload["metadata"], pending_attempt_id
                )
            elif customization is not None:
                dispatch_payload["metadata"] = with_design_attempt(
                    dispatch_payload["metadata"], pending_attempt_id
                )
            if features := alk_features(job):
                dispatch_payload["metadata"] = {
                    **dispatch_payload["metadata"],
                    "alk_features": features,
                }

            dispatch_runtime = dict(dispatch_payload["runtime"])
            dispatch_runtime["parallelism"] = admitted_parallelism
            dispatch_runtime["cpu_units"] = capacity.cpu_units
            dispatch_runtime["memory_mb"] = capacity.memory_mb
            if "disk_gb" in dispatch_runtime:
                dispatch_runtime["disk_gb"] = capacity.disk_gb
            dispatch_payload["runtime"] = dispatch_runtime

            ttl_seconds = _execution_ttl_seconds(
                job.payload["runtime"], self.client.name
            )
            unrestricted = bool(
                getattr(settings, "ALK_HOSTED_EGRESS_UNRESTRICTED", False)
            )
            allowed_cidrs = _webrtc_egress_cidrs(payload, secrets_map)

            if not unrestricted:
                agent_allowed_domains = allowed_domains - simulator_only_hosts
                provider_hosts = _remote_browser_provider_hosts(
                    dispatch_payload.get("metadata")
                ) | url_gym.authoring_egress(job)
                dispatch_payload = _with_egress_allowed_hosts(
                    dispatch_payload,
                    _agent_egress_domains(agent_allowed_domains, provider_hosts),
                )
            else:
                dispatch_payload = _with_egress_allowed_hosts(dispatch_payload, None)
            launch_spec = SandboxLaunchSpec(
                cpu_units=capacity.cpu_units,
                memory_mb=capacity.memory_mb,
                disk_gb=capacity.disk_gb,
                ttl_seconds=ttl_seconds,
                os_user=getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control"),
                labels={
                    "futureagi.job": str(job.id),
                    "futureagi.attempt": str(pending_attempt_id),
                    **_surface_launch_labels(
                        dispatch_payload, contract=authored_contract_data(job)
                    ),
                },
                allowed_domains=tuple(sorted(allowed_domains)),
                allowed_cidrs=allowed_cidrs,
                unrestricted_egress=unrestricted,
                runtime_name=selected_snapshot,
                bounded_lease=True,
            )
            # Acquire or refresh the ACQUIRING slot immediately before provider.create().
            _raise_if_cancelled(cancel_event)
            if not slot_id:
                try:
                    slot_id = self._acquire_slot_inline_for_launch(
                        job, supports_capacity_deferral=supports_capacity_deferral
                    )
                except NothingToLaunch as settled:
                    if settled.attempt is None:
                        raise
                    if getattr(settled.attempt.job, "state", None) in _ENDED_JOB_STATES:
                        _release_remote_browser_semaphore_best_effort(
                            settled.attempt.job
                        )
                    return settled.attempt, False
                slot_state["slot_id"] = slot_id
                slot_state["handled"] = False
            if effective_abort.is_set() or not refresh_acquiring_lease(
                slot_id, ttl_seconds=ACQUIRING_LEASE_SECONDS
            ):
                slot_state["handled"] = True
                self._raise_for_aborted_launch(
                    job.id, supports_capacity_deferral=supports_capacity_deferral
                )
            live_job = (
                HostedHarnessJob._base_manager.filter(id=job.id)
                .values("deleted", "cancel_requested_at", "state")
                .first()
            )
            if (
                live_job is None
                or live_job["deleted"]
                or live_job["cancel_requested_at"] is not None
                or live_job["state"] in _ENDED_JOB_STATES
                or live_job["state"] == HostedHarnessJob.State.CLEANING_UP
            ):
                raise LaunchStopped()

            # Mint after stale-attempt cleanup and slot/stop checks so deferrals do not
            # orphan keys and superseded cleanup cannot revoke this attempt's key.
            if not is_cli_harness:
                if not may_call:
                    simulator_env, minted_key_id, minted_reading_token = (
                        _require_scoped_model_sandbox_env(
                            simulator_env,
                            run_id=ephemeral_key_run_id,
                            ttl_seconds=ttl_seconds,
                            organization_id=getattr(job, "organization_id", None),
                            workspace_id=getattr(job, "workspace_id", None),
                            extra_models=(hosted_agent_model,)
                            if hosted_agent_model
                            else (),
                            endpoint_base_url=endpoint_base_url,
                        )
                    )
                    if minted_reading_token is not None:
                        launch_spec = _with_allowed_domain(
                            launch_spec,
                            _hostname_from_url(simulator_env.get("AGENTCC_BASE_URL")),
                        )
                else:
                    simulator_env, minted_key_id = _require_ephemeral_sandbox_key(
                        simulator_env,
                        run_id=ephemeral_key_run_id,
                        ttl_seconds=ttl_seconds,
                        organization_id=getattr(job, "organization_id", None),
                        workspace_id=getattr(job, "workspace_id", None),
                        extra_models=(hosted_agent_model,)
                        if hosted_agent_model
                        else (),
                    )

            # Phase B: Create provider sandbox before registering attempt so 429 burns 0 attempts.
            container_agent_conn: ContainerAgentConnection | None = None
            container_agent_cfg = _extract_container_agent_launch_config(job)
            if container_agent_cfg is not None:
                (
                    agent_image_digest_ref,
                    agent_contract_payload,
                    agent_registry_creds,
                ) = container_agent_cfg
                agent_proxy_domains = tuple(
                    host
                    for host in (
                        _hostname_from_url(simulator_env.get("AGENTCC_BASE_URL")),
                        _hostname_from_url(simulator_env.get("ALK_CLAUDE_GATEWAY_URL")),
                    )
                    if host
                )
                with provision_container_agent_sandbox(
                    self.client,
                    image_digest_ref=agent_image_digest_ref,
                    agent_contract=agent_contract_payload,
                    model_proxy_domains=agent_proxy_domains,
                    registry_creds=agent_registry_creds,
                    lease_ttl=ttl_seconds,
                    destroy_on_exit=False,
                    organization_id=getattr(job, "organization_id", None),
                ) as provisioned_agent_conn:
                    container_agent_conn = provisioned_agent_conn
                if container_agent_stack is not None:
                    container_agent_stack.callback(
                        _destroy_container_agent_sandbox,
                        self.client,
                        container_agent_conn.sandbox,
                    )
                launch_spec = _with_allowed_domain(
                    launch_spec, container_agent_conn.host
                )

            sandbox = None
            inline_rate_limit_retries = 0 if supports_capacity_deferral else 3
            while True:
                try:
                    _raise_if_cancelled(cancel_event)
                    sandbox = self.client.create(
                        launch_spec, timeout=self.client.create_timeout_seconds
                    )
                    slot_state["live_sandbox_unconfirmed"] = True
                    break
                except _LaunchCancelled:
                    raise
                except SandboxCapacityError as exc:
                    if not self._owns_launch_slot(slot_id, effective_abort):
                        if exc.unverified_sandbox_id:
                            try:
                                delete_provider_sandbox_confirm_gone(
                                    self.client, str(exc.unverified_sandbox_id)
                                )
                            except Exception:
                                logger.exception(
                                    "aborted launch unverified sandbox cleanup failed job=%s provider_ref=%s",
                                    job.id,
                                    exc.unverified_sandbox_id,
                                )
                        slot_state["handled"] = True
                        self._raise_for_aborted_launch(
                            job.id,
                            supports_capacity_deferral=supports_capacity_deferral,
                        )
                    retry_after = float(exc.retry_after_seconds or 5.0)
                    slot_state["transitioning"] = True
                    try:
                        if exc.unverified_sandbox_id:
                            slot_state["live_sandbox_unconfirmed"] = True
                            prior_enqueued_at, prior_alerted_at = (
                                get_slot_wait_metadata(slot_id)
                            )
                            activated = activate_slot(
                                slot_id,
                                provider_ref=exc.unverified_sandbox_id,
                                ttl_seconds=ttl_seconds,
                                kind=SandboxSlot.Kind.HOSTED_JOB,
                                owner_id=str(job.id),
                                organization_id=job.organization_id,
                                is_fix_check_run=bool(job.fix_run_id),
                            )
                            slot_state["live_sandbox_unconfirmed"] = False
                            if not activated:
                                try:
                                    delete_provider_sandbox_confirm_gone(
                                        self.client, str(exc.unverified_sandbox_id)
                                    )
                                except Exception:
                                    logger.exception(
                                        "superseded launch unverified sandbox cleanup failed job=%s provider_ref=%s",
                                        job.id,
                                        exc.unverified_sandbox_id,
                                    )
                                slot_state["handled"] = True
                                self._raise_for_aborted_launch(
                                    job.id,
                                    supports_capacity_deferral=supports_capacity_deferral,
                                )
                            defer_slot_for_rate_limit(
                                None,
                                job=job,
                                retry_after_seconds=retry_after,
                                preserve_enqueued_at=prior_enqueued_at,
                                preserve_max_wait_alerted_at=prior_alerted_at,
                            )
                            slot_id = None
                            slot_state["slot_id"] = None
                            slot_state["handled"] = True
                        else:
                            defer_slot_for_rate_limit(
                                slot_id, job=job, retry_after_seconds=retry_after
                            )
                            slot_state["handled"] = True
                    finally:
                        slot_state["transitioning"] = False
                    if not supports_capacity_deferral and inline_rate_limit_retries > 0:
                        if effective_abort.is_set():
                            self._raise_for_aborted_launch(
                                job.id, supports_capacity_deferral=False
                            )
                        inline_rate_limit_retries -= 1
                        floor = max(5.0, min(15.0, retry_after))
                        time.sleep(random.uniform(floor * 0.5, floor))
                        try:
                            slot_id = self._acquire_slot_inline_for_launch(
                                job, supports_capacity_deferral=False
                            )
                        except NothingToLaunch as settled:
                            if settled.attempt is None:
                                raise
                            if (
                                getattr(settled.attempt.job, "state", None)
                                in _ENDED_JOB_STATES
                            ):
                                _release_remote_browser_semaphore_best_effort(
                                    settled.attempt.job
                                )
                            return settled.attempt, False
                        slot_state["slot_id"] = slot_id
                        slot_state["handled"] = False
                        refresh_acquiring_lease(
                            slot_id,
                            ttl_seconds=ACQUIRING_LEASE_SECONDS,
                        )
                        continue
                    raise SandboxCapacityDeferred(
                        str(exc), retry_after_seconds=retry_after
                    ) from exc
                except Exception as exc:
                    logger.exception(
                        "hosted_harness_sandbox_create_failed job=%s", job.id
                    )
                    unverified_id = getattr(exc, "unverified_sandbox_id", None)
                    if not self._owns_launch_slot(slot_id, effective_abort):
                        if unverified_id:
                            try:
                                delete_provider_sandbox_confirm_gone(
                                    self.client, str(unverified_id)
                                )
                            except Exception:
                                logger.exception(
                                    "aborted launch unverified sandbox cleanup failed job=%s provider_ref=%s",
                                    job.id,
                                    unverified_id,
                                )
                        slot_state["handled"] = True
                        self._raise_for_aborted_launch(
                            job.id,
                            supports_capacity_deferral=supports_capacity_deferral,
                        )
                    slot_state["transitioning"] = True
                    try:
                        if unverified_id:
                            slot_state["live_sandbox_unconfirmed"] = True
                            activated = activate_slot(
                                slot_id,
                                provider_ref=unverified_id,
                                ttl_seconds=ttl_seconds,
                                kind=SandboxSlot.Kind.HOSTED_JOB,
                                owner_id=str(job.id),
                                organization_id=job.organization_id,
                                is_fix_check_run=bool(job.fix_run_id),
                            )
                            slot_state["live_sandbox_unconfirmed"] = False
                            if not activated:
                                try:
                                    delete_provider_sandbox_confirm_gone(
                                        self.client, str(unverified_id)
                                    )
                                except Exception:
                                    logger.exception(
                                        "superseded launch unverified sandbox cleanup failed job=%s provider_ref=%s",
                                        job.id,
                                        unverified_id,
                                    )
                                slot_state["handled"] = True
                                self._raise_for_aborted_launch(
                                    job.id,
                                    supports_capacity_deferral=supports_capacity_deferral,
                                )
                        else:
                            release_slot(slot_id, reason="create_failed")
                        slot_state["handled"] = True
                    finally:
                        slot_state["transitioning"] = False
                    try:
                        failed_capability = register_attempt(
                            job.id,
                            endpoint_base_url=endpoint_base_url,
                            provider_ref=unverified_id,
                            snapshot_name=selected_snapshot,
                            snapshot_digest=registered_snapshot_digest,
                            resume_launched=True,
                            attempt_id=pending_attempt_id,
                        )
                    except NothingToLaunch as settled:
                        if settled.attempt is None:
                            raise
                        if (
                            getattr(settled.attempt.job, "state", None)
                            in _ENDED_JOB_STATES
                        ):
                            _release_remote_browser_semaphore_best_effort(
                                settled.attempt.job
                            )
                        return settled.attempt, True
                    attempt = failed_capability.attempt
                    if commit_sha:
                        attempt.source_digest = (
                            f"sha256:{commit_sha}"
                            if len(commit_sha) == 64
                            else commit_sha
                        )
                    attempt.save(
                        update_fields=["source_digest", "bundle_digest", "updated_at"]
                    )
                    failed_attempt = self._record_launch_failure(
                        attempt,
                        exc,
                        sandbox=None,
                        unverified_sandbox_id=unverified_id,
                    )
                    key_handed_off = True
                    return failed_attempt, True

            # Phase C: Verify ownership, activate slot, and atomically register attempt.
            if cancel_event is not None and cancel_event.is_set():
                owns_slot = self._owns_launch_slot(slot_id, effective_abort)
                gone = False
                try:
                    gone = (
                        self.client.delete(sandbox, timeout=120, wait=True) is not False
                    )
                except SandboxNotFoundError:
                    gone = True
                except Exception:  # noqa: BLE001 - best-effort cleanup on cancellation
                    logger.warning(
                        "could not delete cancelled launch sandbox job=%s provider_ref=%s",
                        job.id,
                        sandbox.id,
                        exc_info=True,
                    )
                slot_state["transitioning"] = True
                try:
                    if gone:
                        slot_state["live_sandbox_unconfirmed"] = False
                        released_now = release_slot(slot_id, reason="launch_cancelled")
                        if released_now and owns_slot:
                            _release_remote_browser_semaphore_best_effort(job)
                    else:
                        activate_slot(
                            slot_id,
                            provider_ref=str(sandbox.id),
                            ttl_seconds=ttl_seconds,
                            kind=SandboxSlot.Kind.HOSTED_JOB,
                            owner_id=str(job.id),
                            organization_id=job.organization_id,
                            is_fix_check_run=bool(job.fix_run_id),
                        )
                        slot_state["live_sandbox_unconfirmed"] = False
                    slot_state["handled"] = True
                finally:
                    slot_state["transitioning"] = False
                raise _LaunchCancelled()
            if effective_abort.is_set():
                gone = False
                try:
                    gone = delete_provider_sandbox_confirm_gone(
                        self.client, str(sandbox.id)
                    )
                except Exception:
                    logger.exception(
                        "aborted launch sandbox cleanup failed job=%s provider_ref=%s",
                        job.id,
                        sandbox.id,
                    )
                slot_state["transitioning"] = True
                try:
                    if gone:
                        slot_state["live_sandbox_unconfirmed"] = False
                        release_slot(slot_id, reason="launch_aborted")
                    else:
                        activate_slot(
                            slot_id,
                            provider_ref=str(sandbox.id),
                            ttl_seconds=ttl_seconds,
                            kind=SandboxSlot.Kind.HOSTED_JOB,
                            owner_id=str(job.id),
                            organization_id=job.organization_id,
                            is_fix_check_run=bool(job.fix_run_id),
                        )
                        slot_state["live_sandbox_unconfirmed"] = False
                    slot_state["handled"] = True
                finally:
                    slot_state["transitioning"] = False
                self._raise_for_aborted_launch(
                    job.id, supports_capacity_deferral=supports_capacity_deferral
                )
            slot_state["transitioning"] = True
            try:
                try:
                    activated = activate_slot(
                        slot_id,
                        provider_ref=str(sandbox.id),
                        ttl_seconds=ttl_seconds,
                        kind=SandboxSlot.Kind.HOSTED_JOB,
                        owner_id=str(job.id),
                        organization_id=job.organization_id,
                        is_fix_check_run=bool(job.fix_run_id),
                    )
                except Exception:
                    gone = False
                    try:
                        gone = delete_provider_sandbox_confirm_gone(
                            self.client, str(sandbox.id)
                        )
                    except Exception:
                        logger.exception(
                            "activate_slot failure sandbox cleanup failed job=%s provider_ref=%s",
                            job.id,
                            sandbox.id,
                        )
                    if gone:
                        slot_state["live_sandbox_unconfirmed"] = False
                        try:
                            release_slot(
                                slot_id,
                                reason="activate_slot_failed",
                                allow_active=False,
                            )
                        except Exception:
                            logger.exception(
                                "activate_slot failure slot release failed job=%s slot_id=%s",
                                job.id,
                                slot_id,
                            )
                    slot_state["handled"] = True
                    raise
                slot_state["live_sandbox_unconfirmed"] = False
                slot_state["handled"] = True
            finally:
                slot_state["transitioning"] = False
            if not activated:
                try:
                    delete_provider_sandbox_confirm_gone(self.client, str(sandbox.id))
                except Exception:
                    logger.exception(
                        "superseded launch sandbox cleanup failed job=%s provider_ref=%s",
                        job.id,
                        sandbox.id,
                    )
                self._raise_for_aborted_launch(
                    job.id, supports_capacity_deferral=supports_capacity_deferral
                )
            if effective_abort.is_set():
                try:
                    if delete_provider_sandbox_confirm_gone(
                        self.client, str(sandbox.id)
                    ):
                        release_slot_by_provider_ref(
                            str(sandbox.id), reason="launch_aborted"
                        )
                except Exception:
                    logger.exception(
                        "post-activate aborted launch cleanup failed job=%s provider_ref=%s",
                        job.id,
                        sandbox.id,
                    )
                self._raise_for_aborted_launch(
                    job.id, supports_capacity_deferral=supports_capacity_deferral
                )
            try:
                live_capability = register_attempt(
                    job.id,
                    endpoint_base_url=endpoint_base_url,
                    provider_ref=str(sandbox.id),
                    snapshot_name=selected_snapshot,
                    snapshot_digest=registered_snapshot_digest,
                    resume_launched=True,
                    attempt_id=pending_attempt_id,
                    initial_state=HostedHarnessAttempt.State.PROVISIONING,
                    expected_cycle=cycle,
                    accept_source=accept_source,
                )
            except LaunchStopped:
                bundle_cache.release_certify_claim_best_effort(job)
                refreshed = HostedHarnessJob._base_manager.filter(id=job.id).first()
                if (
                    refreshed is not None
                    and not refreshed.deleted
                    and refreshed.state not in _ENDED_JOB_STATES
                ):
                    from simulate.services.hosted_harness import _register_attempt

                    stopped_cap = _register_attempt(
                        job.id,
                        endpoint_base_url=endpoint_base_url,
                        provider_ref=str(sandbox.id),
                        snapshot_name=selected_snapshot,
                        snapshot_digest=registered_snapshot_digest,
                        attempt_id=pending_attempt_id,
                    )
                    stopped_attempt = self._end_stopped_launch(
                        stopped_cap.attempt,
                        sandbox,
                        ephemeral_key_id=minted_key_id,
                    )
                    key_handed_off = True
                    return stopped_attempt, True
                deleted = self._delete_stopped_sandbox_ref(pending_attempt_id, sandbox)
                if not deleted:
                    deleted = self._delete_stopped_sandbox_ref(
                        pending_attempt_id, sandbox
                    )
                if deleted:
                    release_slot_by_provider_ref(str(sandbox.id), reason="canceled")
                else:
                    ref = str(sandbox.id)
                    try:
                        stop_detached_sandbox(pending_attempt_id, ref)
                    except Exception:  # noqa: BLE001 - logged with the sandbox to find
                        logger.exception(
                            "stopped launch cleanup failed job=%s provider_ref=%s",
                            job.id,
                            ref,
                        )
                raise
            except NothingToLaunch as settled:
                try:
                    if self.client.delete(sandbox, timeout=120, wait=True):
                        release_slot_by_provider_ref(
                            str(sandbox.id), reason="superseded"
                        )
                except SandboxNotFoundError:
                    release_slot_by_provider_ref(str(sandbox.id), reason="superseded")
                except Exception:
                    logger.exception(
                        "unneeded launch sandbox cleanup failed job=%s provider_ref=%s",
                        job.id,
                        sandbox.id,
                    )
                if settled.attempt is None:
                    raise
                if getattr(settled.attempt.job, "state", None) in _ENDED_JOB_STATES:
                    _release_remote_browser_semaphore_best_effort(settled.attempt.job)
                return settled.attempt, True
            capability = live_capability
            key_handed_off = True
        except BaseException:
            if self._owns_launch_slot(slot_state["slot_id"], effective_abort):
                _release_remote_browser_semaphore_best_effort(job)
            raise
        finally:
            if (minted_key_id or minted_reading_token) and not key_handed_off:
                _revoke_sandbox_credentials(
                    ephemeral_key_run_id,
                    key_id=minted_key_id,
                    reading_token=minted_reading_token,
                )

        attempt = capability.attempt
        if checkpoint_fallback_from is not None:
            record_checkpoint_fallback_event(
                attempt, requested_stage=checkpoint_fallback_from
            )
        design_redaction = (
            dict(design.env) if (design is not None and design.env) else {}
        )
        container_agent_redaction = (
            (container_agent_conn.traffic_access_token,)
            if container_agent_conn is not None
            else ()
        )
        cache_attempt_redaction_values(
            attempt.id,
            redaction_values(
                customer_secrets,
                secrets_map,
                simulator_env,
                design_redaction,
                extra=(*export_plan.redaction_values, *container_agent_redaction),
            ),
        )
        if commit_sha:
            attempt.source_digest = (
                f"sha256:{commit_sha}" if len(commit_sha) == 64 else commit_sha
            )
        attempt.save(update_fields=["source_digest", "bundle_digest", "updated_at"])
        if certify and not provided_bundle:
            # Refresh the certification lease after sandbox creation so a slow create
            # cannot let the claim expire before uploads and the first poll complete.
            bundle_cache.renew_certify_claim(job)

        try:
            from simulate.services.harness_authoring_meter import (
                authoring_preflight,
                bind_authoring_key,
            )

            # The scoped key reaches the authoring steps only (see authoring_exports);
            # the run phase keeps the simulator key for the customer and the judge.
            bind_authoring_key(job, simulator_env, attempt=attempt)
            # Re-cache with the scoped key added; keep the customer's secrets in the set.
            cache_attempt_redaction_values(
                attempt.id,
                redaction_values(
                    customer_secrets,
                    secrets_map,
                    simulator_env,
                    design_redaction,
                    extra=(*export_plan.redaction_values, *container_agent_redaction),
                ),
            )
            conversation = ensure_conversation(job)
            # A new attempt is chat's new home. Fence out whatever process held the previous
            # lease; chat starts here on demand once this attempt is running.
            HostedHarnessConversationLease.no_workspace_objects.filter(
                conversation=conversation
            ).update(
                state=HostedHarnessConversationLease.State.EXPIRED,
                updated_at=timezone.now(),
            )
            sandbox.fs.upload_file(_CHAT_POLICY, _CHAT_POLICY_PATH)
            from simulate.services.harness_usage import record_sandbox_runtime

            record_sandbox_runtime(
                attempt,
                started=True,
                vcpus=capacity.cpu_units,
                ram_gib=Decimal(capacity.memory_mb) / Decimal(1024),
                ttl_seconds=ttl_seconds,
            )
            if reviewed:
                reviewed.stage(sandbox, dispatch_payload)
            if controller_design is not None and controller_design.receipt is not None:
                from simulate.services.harness_designs import PRIVATE_CONTROLLER_JOB

                sandbox.fs.upload_file(
                    json.dumps(
                        controller_design.controller_job(dispatch_payload),
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode(),
                    PRIVATE_CONTROLLER_JOB,
                )
            sandbox.fs.upload_file(source_archive, "/work/source.tar.gz")
            sandbox.fs.upload_file(
                json.dumps(
                    dispatch_payload, sort_keys=True, separators=(",", ":")
                ).encode(),
                "/work/job.json",
            )
            if certify:
                sandbox.fs.upload_file(
                    json.dumps(
                        bundle_cache.certify_job_payload(
                            dispatch_payload, bundle_cache.certify_scenario_count(job)
                        ),
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode(),
                    bundle_cache.CERTIFY_JOB_PATH,
                )
            for path, body in staged.uploads if staged is not None else ():
                sandbox.fs.upload_file(body, path)
            mount_credential_files(sandbox, secrets_map)
            sandbox.fs.upload_file(
                json.dumps(secrets_map, sort_keys=True, separators=(",", ":")).encode(),
                "/run/futureagi/secrets.json",
            )
            authoring_secrets_path = "/run/futureagi/authoring-target-secrets.json"
            if authoring_target_secrets:
                # Imported provider configuration is source material for authoring. Give the
                # control process only the matching provider key in a one-shot file, and only
                # when no stored profile is handed over in its place. The normal target secret
                # remains separately available to the eventual provider lifecycle process.
                sandbox.fs.upload_file(
                    json.dumps(
                        authoring_target_secrets,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode(),
                    authoring_secrets_path,
                )
            if not is_cli_harness:
                simulator_env["ALK_SIMULATOR_FUNDING"] = "platform"
            # The run phase reads this file for the customer's and the judge's model
            # credentials. The scoped authoring key stays out of it: authoring steps get
            # it from authoring_exports, the only channel it travels on.
            sandbox.fs.upload_file(
                json.dumps(
                    {
                        name: value
                        for name, value in simulator_env.items()
                        if name != AUTHORING_KEY_ENV
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode(),
                _SIMULATOR_SECRETS_PATH,
            )
            # Provider creation and uploads can consume much of the initial lease. Re-arm
            # providers with mutable leases before exposing a full-duration capability.
            rearm_ttl = (
                effective_e2b_lease_ttl(ttl_seconds)
                if getattr(self.client, "name", None) == "e2b"
                else ttl_seconds
            )
            self.client.renew_ttl(sandbox, rearm_ttl)
            renew_slot_lease(str(sandbox.id), ttl_seconds)
            # The guest has not received its token yet. Start the runnable deadline here,
            # after E2B/Daytona creation and source/secret uploads, which can consume many
            # minutes without any guest work. Never refresh it after the guest starts.
            # A Stop that landed during the uploads refuses it (LaunchStopped).
            activated_capability = activate_attempt_capability(capability)
            sandbox.fs.upload_file(
                json.dumps(
                    activated_capability.document, sort_keys=True, separators=(",", ":")
                ).encode(),
                "/run/futureagi/capabilities.json",
            )
            # Adjustments are durable job inputs, not attempt-local state.  A retry starts a
            # fresh sandbox after the previous attempt has gone away, so seed its inbox from the
            # persisted payload before authoring begins.  Without this, the durable
            # ``scenario_count`` includes an applied chat delta while the retried guest authors
            # the original number of scenarios, and platform pre-allocation correctly rejects
            # the cardinality mismatch.
            adjustments = list(
                (dispatch_payload.get("metadata") or {}).get("adjustments") or []
            )
            if adjustments:
                adjustment_body = "".join(
                    json.dumps(item, separators=(",", ":")) + "\n"
                    for item in adjustments
                ).encode("utf-8")
                sandbox.fs.upload_file(adjustment_body, _ADJUSTMENTS_PATH)
            if authoring_archive is not None:
                sandbox.fs.upload_file(authoring_archive, "/work/authoring.tar.gz")
            elif build_checkpoint_archive is not None:
                sandbox.fs.upload_file(
                    build_checkpoint_archive, "/work/authoring.tar.gz"
                )
            build_user_inputs = (dispatch_payload.get("metadata") or {}).get(
                BUILD_USER_INPUTS_KEY
            )
            user_inputs_uploaded = False
            if isinstance(build_user_inputs, dict) and (
                build_user_inputs.get("answers")
                or build_user_inputs.get("configured_env_names")
                or build_user_inputs.get("configured_file_names")
            ):
                sandbox.fs.upload_file(
                    json.dumps(
                        build_user_inputs, sort_keys=True, separators=(",", ":")
                    ).encode("utf-8"),
                    USER_INPUTS_SANDBOX_PATH,
                )
                user_inputs_uploaded = True
            agent_document = (
                bundle_cache.stored_agent_document(job.agent_version_id)
                if validation
                else None
            )
            if agent_document is not None:
                # Proving reads the version's tools from here; a reading in this sandbox replaces it.
                sandbox.fs.upload_file(agent_document, bundle_cache.AGENT_READING_PATH)
            if seed_contract is not None:
                sandbox.fs.upload_file(seed_contract, _SEED_CONTRACT_PATH)
            if seed_profile is not None:
                sandbox.fs.upload_file(seed_profile, _PROVIDER_PROFILE_PATH)
            overlay = _alk_source_overlay()
            if overlay is not None:
                sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
            prepared = sandbox.process.exec(
                (
                    "mkdir -p /work/alk-src && tar -xzf /work/alk-src.tar.gz -C /work/alk-src && "
                    "rm /work/alk-src.tar.gz && "
                    if overlay is not None
                    else ""
                )
                + "if [ -f /work/authoring.tar.gz ]; then "
                "mkdir -p /work/authoring && "
                "tar -xzf /work/authoring.tar.gz -C /work/authoring && "
                "rm /work/authoring.tar.gz; fi && "
                + (
                    f"{staged.prepare_command} && "
                    if staged is not None and staged.prepare_command
                    else ""
                )
                + (f"{reviewed_builds.PRIVATE_PERMISSIONS} && " if reviewed else "")
                + "tar -xzf /work/source.tar.gz -C /work && "
                "rm /work/source.tar.gz && "
                "chown -R svc-control:svc-control /work/source && "
                "chmod -R a-w /work/source && "
                "chmod 0600 /work/job.json /run/futureagi/secrets.json "
                "/run/futureagi/capabilities.json "
                f"{_CHAT_POLICY_PATH} "
                f"{_SIMULATOR_SECRETS_PATH} "
                + (authoring_secrets_path if authoring_target_secrets else "")
                + (f" {bundle_cache.CERTIFY_JOB_PATH}" if certify else "")
                + (f" {_SEED_CONTRACT_PATH}" if seed_contract is not None else "")
                + (f" {USER_INPUTS_SANDBOX_PATH}" if user_inputs_uploaded else ""),
                timeout=120,
            )
            if prepared.exit_code:
                raise HostedHarnessError(
                    "sandbox_upload_prepare_failed",
                    prepared.result[-500:],
                    status_code=502,
                    retryable=True,
                )
            sandbox.process.create_session(_ENTRYPOINT_SESSION)
            # The fallback authoring command precedes hosted_entrypoint. Export platform-owned
            # model routing, including the AgentCC credential needed to drive Gemini through the
            # Claude SDK. Customer target API keys remain in simulator-secrets.json.
            # The scoped authoring key rides along to the whole chain, but only a process
            # that keeps an authoring ledger uses it, and hosted_entrypoint (the run phase)
            # drops it at start: its customer and judge stay on the simulator key.
            authoring_exports = {
                name: value
                for name, value in simulator_env.items()
                if name
                in {
                    *ALK_GUEST_SETTINGS,
                    "ALK_HARNESS",
                    "ALK_SIMULATOR_FUNDING",
                    "ALK_HARNESS_MODEL",
                    "AGENTCC_BASE_URL",
                    "AGENTCC_API_KEY",
                    "ALK_CLAUDE_GATEWAY_URL",
                    "ALK_CLAUDE_GATEWAY_API_KEY",
                    "ALK_AUTHORING_GATEWAY_API_KEY",
                }
            }
            authoring_exports["PATH"] = _CHAT_RUNTIME_PATH
            # The control processes (build and adaptation) otherwise wait ALK's own 55-minute
            # default, not the authoring budget this deployment sized the sandbox for.
            authoring_exports[_AUTHORING_DURATION_EXPORT] = _authoring_duration_export()
            if overlay is not None:
                authoring_exports["PYTHONPATH"] = "/work/alk-src"
            if getattr(settings, "ALK_BUILD_INTERACTIVE_INPUT", False):
                authoring_exports["ALK_BUILD_INTERACTIVE_INPUT"] = "1"
            if design is not None and design.env:
                # Pass synthetic TTS credentials via SandboxCommandRequest.env (E2B envs=),
                # never via SandboxCommandStep.env which inlines secrets into /proc/*/cmdline
                # and is dropped on non-isolated sessions.
                for env_key, env_val in design.env:
                    authoring_exports[str(env_key)] = str(env_val)
            if container_agent_conn is not None:
                # Controller-only harness env for reaching isolated customer agent Sandbox B.
                authoring_exports.update(container_agent_conn.harness_env())
            user_inputs_args = (
                f"--user-inputs {USER_INPUTS_SANDBOX_PATH} "
                if user_inputs_uploaded
                else ""
            )
            provider_profile_args = (
                f"--target-secrets {authoring_secrets_path} "
                "--provider-profile-cache /work/provider-import-profile.json "
                if authoring_target_secrets
                else (
                    f"--provider-profile-cache {_PROVIDER_PROFILE_PATH} "
                    if seed_profile is not None
                    else ""
                )
            )
            simulation_only = bool(
                (dispatch_payload.get("metadata") or {}).get("simulation_only")
            )
            # A fresh build (or one resumed at world/scenarios) is the conversation's harness's
            # work; this command waits for it. A build resumed directly at validation skips the
            # authoring harness and runs runtime validation/certification directly.
            harness_builds = (
                authoring_archive is None
                and not (
                    build_checkpoint_archive is not None
                    and build_resume_stage == "validation"
                )
                and not simulation_only
                and not provided_bundle
                and release is None
                and adaptation is None
                and design is None
                and customization is None
                and benchmark_job is None
                and not url_gym.is_website_job(job)
                and getattr(settings, "ALK_HOSTED_BUILDER_SESSION", True)
            )
            bundle_command = (
                "rm -rf /work/bundle && "
                "cp -a /work/authoring/environment-bundle /work/bundle && "
                "if [ -f /work/authoring/runtime-validation.json ]; then "
                "cp /work/authoring/runtime-validation.json /work/runtime-validation.json; "
                "fi"
                if simulation_only
                else (
                    "python -m fi.alk.harness.bundle_author_v2 "
                    "--job /work/job.json --source /work/source "
                    "--authoring /work/authoring --output /work/bundle && "
                    "rm -rf /work/authoring/environment-bundle && "
                    "cp -a /work/bundle /work/authoring/environment-bundle"
                )
            )
            if provided_bundle:
                bundle_command = (
                    "rm -rf /work/bundle && "
                    "cp -a /work/authoring/environment-bundle /work/bundle"
                )
            # ALK stops proving before the outer stop and the check's own end, so what it proved is written and read.
            deadline_at = (
                check_deadline(job).timestamp()
                - bundle_cache.ALK_DEADLINE_MARGIN_SECONDS
                if validation
                else None
            )
            # The two agent-learning-kit entrypoints, certify and proving run the suite's customer
            # processes: only those steps may run each as its own OS user. Extend, the bundle
            # author, the agent reading and the copies between them run as the sandbox user, without that means.
            reading = SandboxCommandStep(
                bundle_cache.agent_reading_command().removesuffix("; ")
            )
            bundle_steps: list[SandboxCommandStep] = []
            if provided_bundle:
                bundle_steps.append(
                    SandboxCommandStep(
                        "rm -f /work/runtime-validation.json /work/authoring/runtime-validation.json "
                        "/work/authoring/environment-bundle/runtime-validation.json"
                    )
                )
                bundle_steps.extend(
                    bundle_cache.certify_steps(prove=False, deadline_at=deadline_at)
                )
                expected_digest = (dispatch_payload.get("metadata") or {}).get(
                    "bundle_digest"
                )
                digest_check = (
                    "import json, sys\n"
                    "from pathlib import Path\n"
                    f"expected = {expected_digest!r}\n"
                    "try:\n"
                    "    manifest = json.loads(Path('/work/bundle/manifest.json').read_text())\n"
                    "    actual = manifest.get('digest') if isinstance(manifest, dict) else None\n"
                    "except (OSError, ValueError):\n"
                    "    actual = None\n"
                    "if not expected or actual != expected:\n"
                    "    failure = {'domain': 'artifact', 'stage': 'validating_runtime', "
                    "'code': 'bundle_changed_by_certification', "
                    "'message': 'Certification changed the uploaded bundle digest', "
                    "'retryable': False, 'details': {}}\n"
                    "    Path('/work/authoring/failure.json').write_text(json.dumps(failure))\n"
                    "    sys.stderr.write('bundle_changed_by_certification\\n')\n"
                    "    sys.exit(78)\n"
                )
                bundle_steps.append(
                    SandboxCommandStep("python -c " + shlex.quote(digest_check))
                )
                source_check = bundle_cache.source_check_command(
                    (dispatch_payload.get("metadata") or {}).get("bundle_source_digest")
                )
                if not source_check:
                    raise HostedHarnessError(
                        "bundle_source_digest_missing",
                        "Provided bundle has no source digest",
                        status_code=422,
                    )
                bundle_steps.append(
                    SandboxCommandStep(source_check.removesuffix(" && "))
                )
                bundle_steps.append(SandboxCommandStep(bundle_command))
            elif certify:
                if reads_agent(job):
                    bundle_steps.append(reading)
                # A run's own certify on a cache miss never proves: its proofs would be discarded.
                bundle_steps.extend(
                    bundle_cache.certify_steps(
                        prove=validation and proves_scenarios(job),
                        deadline_at=deadline_at,
                    )
                )
            elif proves_only:
                if reads_agent(job):
                    bundle_steps.append(reading)
                bundle_steps.append(
                    SandboxCommandStep(
                        bundle_cache.prove_suite_command(
                            deadline_at=deadline_at,
                            keys=((job.payload or {}).get("metadata") or {}).get(
                                "scenario_keys"
                            ),
                        ).removesuffix("; "),
                        harness=True,
                    )
                )
            elif reads_only:
                bundle_steps.append(reading)
            else:
                source_check = (
                    bundle_cache.source_check_command(assembled.source_digest)
                    if assembled is not None
                    else ""
                )
                if source_check:
                    bundle_steps.append(
                        SandboxCommandStep(source_check.removesuffix(" && "))
                    )
                bundle_steps.append(SandboxCommandStep(bundle_command))
            entrypoint = SandboxCommandStep(
                "python -m fi.alk.harness.hosted_entrypoint /work/job.json "
                "--source /work/source --output /work/artifacts",
                harness=True,
            )
            if adaptation is not None:
                # An adaptation authors and runs nothing: its own process is the whole command.
                steps = [SandboxCommandStep(adaptation.command)]
            elif design is not None:
                steps = [SandboxCommandStep(design.command, harness=True)]
            elif customization is not None:
                # A copy is designed by the builder; the design's control process waits for it.
                steps = [SandboxCommandStep(customization.command)]
            elif benchmark_job is not None:
                # Public benchmark parity/seal runs exclusively inside E2B.
                steps = [SandboxCommandStep(benchmark_job.command)]
            elif release is not None:
                # A release run composes its bundle from the staged releases, then runs it.
                # Composing a code agent passes ALK_PROCESS_ISOLATION=required via step env
                # WITHOUT setting harness=True or granting ambient capabilities.
                compose_code_agent = isinstance(
                    (payload.get("metadata") or {}).get(CODE_AGENT), dict
                )
                steps = [
                    SandboxCommandStep(
                        release.bundle_command,
                        env=(
                            (("ALK_PROCESS_ISOLATION", "required"),)
                            if compose_code_agent
                            else ()
                        ),
                    )
                ]
            elif provided_bundle:
                # An uploaded bundle is certified as given; nothing is authored here.
                steps = list(bundle_steps)
            elif validation:
                # A validation certifies the pair and runs nothing.
                steps = list(bundle_steps)
                if certify and (
                    solvability := _solvability_step(job, dispatch_payload)
                ):
                    steps.append(solvability)
            else:
                # Read server-owned resume markers from the server payload (they are
                # stripped from ``dispatch_payload`` via ``_SERVER_ONLY_METADATA``).
                server_meta = payload.get("metadata") or {}
                resuming_build_checks = (
                    build_checkpoint_archive is None
                    and authoring_archive is not None
                    and not simulation_only
                    and not provided_bundle
                    and release is None
                    and adaptation is None
                    and design is None
                    and customization is None
                    and benchmark_job is None
                    and job.environment_id is None
                    and (
                        server_meta.get("resume_point") == "checks"
                        or bool(server_meta.get(_AUTHORING_UNCERTIFIED_KEY))
                    )
                )
                if (
                    build_checkpoint_archive is not None
                    and build_resume_stage == "validation"
                ):
                    steps = [
                        SandboxCommandStep(
                            "python -m fi.alk.harness.hosted_authoring_entrypoint "
                            f"{reviewed_builds.controller_args(job)} --source /work/source --output /work/authoring "
                            "--resume-stage validation "
                            + user_inputs_args
                            + provider_profile_args,
                            harness=True,
                        )
                    ]
                elif build_checkpoint_archive is not None and build_resume_stage in (
                    "world",
                    "scenarios",
                ):
                    steps = [
                        SandboxCommandStep(
                            "python -m fi.alk.harness.hosted_authoring_entrypoint "
                            f"{reviewed_builds.controller_args(job)} --source /work/source --output /work/authoring "
                            + (
                                "--await-harness "
                                if harness_builds
                                else f"--adjustments {_ADJUSTMENTS_PATH} "
                            )
                            + f"--resume-stage {build_resume_stage} "
                            + user_inputs_args
                            + provider_profile_args,
                            harness=True,
                        )
                    ]
                elif resuming_build_checks:
                    # A parked build archived /work/authoring (with contract.json,
                    # scenarios, and usually .futureagi-build-finished.json) BEFORE
                    # runtime validation & certification completed. Do NOT gate on
                    # missing contract.json — run hosted_authoring_entrypoint whenever
                    # runtime-validation.json is absent so runtime validation,
                    # certification, and any 2nd build question (exit 76) execute with
                    # the newly supplied build_inputs / pending child secret version.
                    steps = [
                        SandboxCommandStep(
                            "if [ ! -f /work/authoring/runtime-validation.json ]; then "
                            "rm -f /work/authoring/failure.json && "
                            "if [ -f /work/authoring/.futureagi-build-finished.json ] || "
                            "{ [ -f /work/authoring/contract.json ] && [ -f /work/authoring/scenarios.json ]; }; then "
                            "if [ ! -f /work/authoring/.futureagi-build-finished.json ]; then "
                            "printf '{}' > /work/authoring/.futureagi-build-finished.json; fi && "
                            "python -m fi.alk.harness.hosted_authoring_entrypoint "
                            f"{reviewed_builds.controller_args(job)} --source /work/source --output /work/authoring "
                            "--await-harness " + provider_profile_args + "; else "
                            "rm -rf /work/authoring && mkdir -p /work/authoring && "
                            "python -m fi.alk.harness.hosted_authoring_entrypoint "
                            f"{reviewed_builds.controller_args(job)} --source /work/source --output /work/authoring "
                            f"--adjustments {_ADJUSTMENTS_PATH} "
                            + provider_profile_args
                            + "; fi; fi",
                            harness=True,
                        )
                    ]
                else:
                    steps = [
                        SandboxCommandStep(
                            "if [ ! -f /work/authoring/contract.json ]; then "
                            "python -m fi.alk.harness.hosted_authoring_entrypoint "
                            f"{reviewed_builds.controller_args(job)} --source /work/source --output /work/authoring "
                            + (
                                "--await-harness "
                                if harness_builds
                                else f"--adjustments {_ADJUSTMENTS_PATH} "
                            )
                            + user_inputs_args
                            + provider_profile_args
                            + (
                                f"--seed-contract {_SEED_CONTRACT_PATH} "
                                if seed_contract is not None
                                else ""
                            )
                            + "; fi",
                            harness=True,
                        )
                    ]
                if extend_command:
                    steps.append(SandboxCommandStep(extend_command))
                steps.extend(bundle_steps)
                if (
                    (
                        certify
                        or bool(extend_command)
                        or authoring_archive is None
                        or resuming_build_checks
                    )
                    and not reads_only
                    and not proves_only
                    and (solvability := _solvability_step(job, dispatch_payload))
                ):
                    steps.append(solvability)
            if preflight := authoring_preflight(simulator_env):
                steps.insert(0, SandboxCommandStep(preflight.removesuffix(" && ")))
            # Decided with the telephony above: a release run and a build that is not
            # reviewed end with the entrypoint.
            if runs_entrypoint:
                steps.append(entrypoint)
            require_isolation = _requires_strict_process_isolation(job, steps)
            request = SandboxCommandRequest(
                command=" && ".join(step.command for step in steps),
                env=authoring_exports,
                run_async=True,
                suppress_input_echo=True,
                steps=tuple(steps),
                require_isolation=require_isolation,
                recovery_token=attempt.id,
            )
            sandbox.fs.upload_file(b"pending", _ENTRYPOINT_COMMAND_ID_FILE)
            from simulate.services.harness_design_review import approved_seed_key

            # Only a build from an approved design waits for its seed to be accepted;
            # any other build, seeded or not, is asked to build at once.
            seeded_build = (
                harness_builds
                and seed_contract is not None
                and bool(approved_seed_key(job))
            )
            # What the guest waits for once it starts; each ask carries this attempt's
            # own client request id. A build from an approved design is asked for by
            # its own dispatch, once decided (_settle_seed_wait).
            follow_up: str | None
            if harness_builds:
                follow_up = None if seeded_build else "build"
            elif (
                adaptation is not None
                and (adaptation_of(job) or {}).get("mode") != "run"
            ):
                # Run mode drafts in the control process; review mode is the builder's.
                follow_up = "adapt"
            elif design is not None:
                follow_up = "design"
            elif customization is not None:
                follow_up = "customize"
            else:
                follow_up = None
            if seeded_build:
                # Chat stays out of the sandbox until the build's dispatch is decided: any
                # message it delivered would open the builder before the mark. Kept on
                # the attempt before the claim marks it running, so chat never starts
                # in it first; a poll decides the dispatch when this launch does not.
                _hold_chat(attempt, _seed_hold_end(), dispatch_to=endpoint_base_url)
            # RUNNING is the dispatch claim, not an acknowledgement. Registration
            # either supersedes PROVISIONING first or sees this claim and resumes it.
            # It is the last point a Stop or cancellation can keep the guest from
            # starting at all: the claim is decided under the job's lock, which records a Stop.
            _raise_if_cancelled(cancel_event)
            if not claim_dispatch(
                attempt,
                expected_cycle=cycle,
                follow_up=follow_up,
                endpoint_base_url=endpoint_base_url,
            ):
                attempt.refresh_from_db()
                return attempt, True
            try:
                command = sandbox.process.execute_session_command(
                    _ENTRYPOINT_SESSION, request
                )
            except SandboxIsolationUnavailable as exc:
                if HostedHarnessAttempt.no_workspace_objects.filter(
                    pk=attempt.pk,
                    state=HostedHarnessAttempt.State.RUNNING,
                    cleanup_verified_at__isnull=True,
                ).update(
                    state=HostedHarnessAttempt.State.PROVISIONING,
                    updated_at=timezone.now(),
                ):
                    attempt.state = HostedHarnessAttempt.State.PROVISIONING
                raise HostedHarnessError(
                    SANDBOX_ISOLATION_UNAVAILABLE,
                    "Sandbox isolation is unavailable on this runtime.",
                    retryable=False,
                ) from exc
            except Exception as exc:
                if not _submission_rejected(exc):
                    # Submission may have succeeded. Poll this sandbox; never classify
                    # a lost reply as a pre-launch failure.
                    logger.warning(
                        "hosted dispatch unacknowledged attempt=%s", attempt.id
                    )
                    command = None
                elif HostedHarnessAttempt.no_workspace_objects.filter(
                    pk=attempt.pk,
                    state=HostedHarnessAttempt.State.RUNNING,
                    cleanup_verified_at__isnull=True,
                ).update(
                    state=HostedHarnessAttempt.State.PROVISIONING,
                    updated_at=timezone.now(),
                ):
                    # No guest started. Take the claim back and fail through the
                    # launch failure path below, which records the provider's
                    # diagnosis and does not retry a 4xx.
                    attempt.state = HostedHarnessAttempt.State.PROVISIONING
                    raise
                else:
                    # Refused, but the claim has moved on (a cancel, or the poll's
                    # loss handling): that path owns the attempt now.
                    attempt.refresh_from_db()
                    return attempt, True
            if command is not None:
                try:
                    sandbox.fs.upload_file(
                        str(command.cmd_id).encode(), _ENTRYPOINT_COMMAND_ID_FILE
                    )
                    _store_entrypoint_command_id(attempt, str(command.cmd_id))
                except (SandboxProviderError, OSError, HTTPError, TransportError):
                    # The command is running; polling recovers its id from the session.
                    logger.warning(
                        "hosted dispatch acknowledgement not saved attempt=%s",
                        attempt.id,
                    )
            # The bound and the renewed hold run from here, once the command is in and
            # its id kept, so a slow submission does not use up the bound. Until the
            # renewal, a poll that finds the command during a submission longer than
            # the hold kept from before it can end the wait.
            if seeded_build:
                seed_deadline = time.monotonic() + _SEED_ACCEPT_WAIT_SECONDS
            if not _claim_stands_after_submission(attempt, hold=seeded_build):
                # A retry replaced this attempt, or it ended, while the command was
                # submitted: that stands, and nothing more is asked of its sandbox.
                structlog_logger.warning(
                    "hosted_launch_attempt_replaced",
                    job_id=str(job.id),
                    attempt_id=str(attempt.id),
                    state=str(attempt.state),
                )
                return attempt, True
            def _handoff_container_agent() -> None:
                if container_agent_conn is not None:
                    _record_container_agent_companion(
                        attempt, str(container_agent_conn.sandbox.id)
                    )
                    if container_agent_stack is not None:
                        container_agent_stack.pop_all()

            if command is None:
                # Not confirmed: the poll finds the command, or loses the attempt,
                # before anything the guest waits for is sent.
                _handoff_container_agent()
                return attempt, True
            if seeded_build:
                seed_wait, seed_receipt = _await_seed_accepted(
                    sandbox, str(command.cmd_id), deadline=seed_deadline, job_id=job.id
                )
                try:
                    _settle_seed_wait(
                        job,
                        attempt,
                        sandbox,
                        dispatch_payload,
                        seed_wait,
                        seed_receipt,
                        endpoint_base_url,
                    )
                except Exception as exc:
                    # Read again under the attempt's lock and its job's: a request
                    # still owed is sent by the poll, one another worker sent stands,
                    # and a cancel ends the attempt; the launch fails it only when none
                    # of them can.
                    if not _seed_dispatch_left_to_poll(attempt):
                        raise
                    structlog_logger.warning(
                        "hosted_build_dispatch_left_to_poll",
                        job_id=str(job.id),
                        exception_type=type(exc).__name__,
                    )
                    _handoff_container_agent()
                    return attempt, True
            elif follow_up is not None:
                attempt.refresh_from_db()
                _resume_follow_up(
                    attempt,
                    endpoint_base_url,
                    resume_stage=(
                        build_resume_stage
                        if build_checkpoint_archive is not None
                        else None
                    ),
                )
            if certify and not provided_bundle:
                bundle_cache.renew_certify_claim(job)
            _handoff_container_agent()
            return attempt, True
        except LaunchStopped:
            # A Stop landed (or the job settled) during the uploads, before the guest
            # started: the launch ends as one stopped during creation does.
            bundle_cache.release_certify_claim_best_effort(job)
            return (
                self._end_stopped_launch(
                    attempt, sandbox, ephemeral_key_id=minted_key_id
                ),
                True,
            )
        except _LaunchCancelled:
            # Activity cancelled (e.g. heartbeat timeout): delete any local sandbox
            # handle without mutating job or attempt state so retry attempt #2 stays clean.
            if minted_key_id or minted_reading_token:
                _revoke_sandbox_credentials(
                    ephemeral_key_run_id,
                    key_id=minted_key_id,
                    reading_token=minted_reading_token,
                )
            deleted = False
            if sandbox is not None:
                try:
                    self.client.delete(sandbox, timeout=120, wait=True)
                    deleted = True
                except SandboxNotFoundError:
                    deleted = True
                except Exception:  # noqa: BLE001 - best-effort cleanup on cancellation
                    logger.warning(
                        "could not delete cancelled launch sandbox attempt=%s",
                        attempt.id,
                        exc_info=True,
                    )
            if deleted:
                now = timezone.now()
                HostedHarnessAttempt.no_workspace_objects.filter(
                    id=attempt.id, cleanup_verified_at__isnull=True
                ).update(cleanup_verified_at=now, updated_at=now)
                attempt.cleanup_verified_at = now
                if sandbox is not None:
                    release_slot_by_provider_ref(
                        str(sandbox.id), reason="launch_cancelled"
                    )
            _release_remote_browser_semaphore_best_effort(job)
            forget_attempt_redaction_values(attempt.id)
            raise
        except Exception as exc:
            bundle_cache.release_certify_claim_best_effort(job)
            return self._record_launch_failure(attempt, exc, sandbox=sandbox), True

    @staticmethod
    def _record_created_sandbox(attempt: HostedHarnessAttempt, sandbox: Any) -> bool:
        """Record a just-created sandbox on its attempt, under the attempt's and job's
        locks. The reference is always written, so a Stop whose cleanup has not run yet
        finds the sandbox, but a stopped or settled job is never moved on: the attempt
        only becomes PROVISIONING when no Stop was requested.

        Returns whether the launch may go on.
        """
        with transaction.atomic():
            locked = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .select_related("job")
                .get(id=attempt.id)
            )
            job = locked.job
            proceed = (
                job.cancel_requested_at is None
                and job.state not in _ENDED_JOB_STATES
                and locked.cleanup_verified_at is None
            )
            locked.provider_ref = sandbox.id
            fields = ["provider_ref", "updated_at"]
            if proceed and locked.state == HostedHarnessAttempt.State.REGISTERED:
                locked.state = HostedHarnessAttempt.State.PROVISIONING
                fields.append("state")
            locked.save(update_fields=fields)
        attempt.provider_ref = locked.provider_ref
        attempt.state = locked.state
        attempt.job = job
        return proceed

    def _delete_stopped_sandbox_ref(self, target_id: Any, sandbox: Any) -> bool:
        """Delete ``sandbox`` and confirm it is gone; False when cleanup must retry."""
        ref = str(sandbox.id)
        try:
            if self.client.delete(sandbox, timeout=120, wait=True):
                return True
            # Some providers return no acknowledgement even when deletion worked.
            self.client.get(ref, request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS)
            return False
        except SandboxNotFoundError:
            return True
        except Exception:  # noqa: BLE001 - logged and handed to retry/reap cleanup
            logger.exception(
                "hosted stopped launch could not delete sandbox "
                "attempt=%s provider_ref=%s",
                target_id,
                ref,
            )
            return False

    def _delete_stopped_sandbox(
        self, attempt: HostedHarnessAttempt, sandbox: Any
    ) -> bool:
        return self._delete_stopped_sandbox_ref(attempt.id, sandbox)

    def _end_stopped_launch(
        self,
        attempt: HostedHarnessAttempt,
        sandbox: Any,
        *,
        ephemeral_key_id: str | None = None,
    ) -> HostedHarnessAttempt:
        """End a launch whose job had a Stop requested (or settled) between creating its
        sandbox and starting its guest: nothing more starts in the sandbox, and it is
        deleted here. The attempt is handed back for the workflow's stop to finish.

        If the first delete fails or does not confirm removal, it is retried once here
        and, if still not confirmed gone, handed to durable detached-sandbox cleanup so
        even a launch raced by a direct fallback cancel cannot leave a sandbox behind.
        """
        _revoke_sandbox_credentials(f"job-{attempt.job_id}", key_id=ephemeral_key_id)
        deleted = self._delete_stopped_sandbox(attempt, sandbox)
        if not deleted:
            deleted = self._delete_stopped_sandbox(attempt, sandbox)
        if deleted:
            release_slot_by_provider_ref(str(sandbox.id), reason="canceled")
        else:
            ref = str(sandbox.id)
            try:
                stop_detached_sandbox(attempt.id, ref)
            except Exception:  # noqa: BLE001 - logged with the sandbox to find
                logger.exception(
                    "hosted stopped launch could not schedule sandbox cleanup "
                    "attempt=%s provider_ref=%s",
                    attempt.id,
                    ref,
                )
        attempt.job.refresh_from_db()
        return attempt

    def _finish_refused_cleanup(
        self, job: HostedHarnessJob
    ) -> HostedHarnessAttempt | None:
        """For a launch replayed after one a 4xx refused whose sandbox delete failed:
        delete that sandbox and settle the job without a retry, as the first launch
        would have. Without this the replay starts a new attempt for a refusal that is
        never retried. Returns None when the latest attempt is not such a launch."""
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id)
            .order_by("-attempt_number")
            .first()
        )
        if (
            attempt is None
            or attempt.state != HostedHarnessAttempt.State.FAILED
            or attempt.cleanup_verified_at is not None
            or not attempt.provider_ref
        ):
            return None
        details = (attempt.terminal_failure or {}).get("details") or {}
        if not _refuses_retry(details.get("provider_status_code")):
            return None
        attempt.job = self._delete_and_record(attempt)
        forget_attempt_redaction_values(attempt.id)
        return attempt

    def _complete_without_sandbox(
        self, job: HostedHarnessJob, endpoint_base_url: str
    ) -> HostedHarnessAttempt:
        """Register an attempt that completed with nothing to run, and settle the job."""
        try:
            attempt = register_attempt(
                job.id,
                endpoint_base_url=endpoint_base_url,
                snapshot_name=self.client.runtime_name,
                snapshot_digest=self.client.runtime_digest,
                resume_launched=True,
                expected_cycle=launch_cycle(job),
            ).attempt
        except NothingToLaunch as settled:
            # A stopped job with no attempt has none to hand back (LaunchStopped).
            if settled.attempt is None:
                raise
            return settled.attempt
        attempt.terminal_stage = "completed"
        attempt.save(update_fields=["terminal_stage", "updated_at"])
        attempt.job = record_cleanup(
            attempt.id,
            provider_ref="",
            verified_absent=True,
            details={"provider": self.client.name, "sandbox_created": False},
        )
        _release_remote_browser_semaphore_best_effort(attempt.job)
        return attempt

    def _start_chat_in_sandbox(
        self,
        *,
        job: HostedHarnessJob,
        conversation: HostedHarnessConversation,
        attempt: HostedHarnessAttempt,
        sandbox,
        endpoint_base_url: str,
        claim_ref: str,
        start_fence: str,
    ) -> HostedHarnessConversationLease | None:
        """Start the conversation process beside the job's existing harness process."""
        from simulate.services.harness_designs import design_of

        simulator_env, _chat_in_key_id, _chat_in_reading_token = (
            _require_scoped_model_sandbox_env(
                _platform_simulator_material(),
                run_id=f"chat-{conversation.id}",
                ttl_seconds=_execution_ttl_seconds(
                    job.payload["runtime"], self.client.name
                ),
                organization_id=(
                    getattr(conversation, "organization_id", None)
                    or getattr(job, "organization_id", None)
                ),
                workspace_id=(
                    getattr(conversation, "workspace_id", None)
                    or getattr(job, "workspace_id", None)
                ),
                endpoint_base_url=endpoint_base_url,
            )
        )
        capability = issue_conversation_capability(
            conversation,
            endpoint_base_url=endpoint_base_url,
            provider_ref=str(sandbox.id),
            attempt=attempt,
            ttl_seconds=_execution_ttl_seconds(
                job.payload["runtime"], self.client.name
            ),
            # A design's chat owns its workspace, so it checkpoints it: continuing a parked
            # design starts from there. Other attempt chats store only their own state.
            control_only=design_of(job) is None,
            runtime_name=self.client.runtime_name,
            runtime_digest=self.client.runtime_digest,
            claim_ref=claim_ref,
            start_fence=start_fence,
        )
        if capability is None:
            return None  # The attempt, not this chat, owns the shared sandbox.
        from simulate.services.harness_authoring_meter import (
            authoring_preflight,
            bind_authoring_key,
        )

        bind_authoring_key(job, simulator_env, attempt=attempt, lease=capability.lease)
        from simulate.services.harness_designs import design_tts_env_and_egress

        design_env, _design_tts_hosts = design_tts_env_and_egress(job)
        cache_attempt_redaction_values(
            attempt.id,
            (
                *(cached_attempt_redaction_values(attempt.id) or ()),
                *redaction_values(simulator_env, design_env),
            ),
        )
        sandbox.fs.upload_file(
            json.dumps(
                capability.document, sort_keys=True, separators=(",", ":")
            ).encode(),
            _CHAT_CAPABILITIES_PATH,
        )
        sandbox.fs.upload_file(_CHAT_POLICY, _CHAT_POLICY_PATH)
        environment = job.environment or job
        basis = str(
            ((environment.payload or {}).get("metadata") or {}).get(
                "authoring_revision"
            )
            or ""
        )
        if basis:
            sandbox.fs.upload_file(
                json.dumps(
                    {"authoring_revision": basis},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8"),
                f"/work/authoring/{AUTHORING_BASIS_FILE}",
            )
        overlay = _alk_source_overlay()
        if overlay is not None:
            sandbox.fs.upload_file(overlay, "/work/alk-chat-src.tar.gz")
        prepared = sandbox.process.exec(
            (
                "rm -rf /work/alk-chat-src && mkdir -p /work/alk-chat-src && "
                "tar -xzf /work/alk-chat-src.tar.gz -C /work/alk-chat-src && "
                "rm /work/alk-chat-src.tar.gz && "
                if overlay is not None
                else ""
            )
            # The builder writes held-back scenarios here, after the entrypoint's lock-down ran:
            # only the harness's own user may read them.
            + "mkdir -p /work/authoring && "
            "chown -R svc-control:svc-control /work/authoring && "
            "chmod -R go-rwx /work/authoring && "
            f"chmod 0600 {_CHAT_CAPABILITIES_PATH} {_CHAT_POLICY_PATH}",
            timeout=60,
        )
        if prepared.exit_code:
            raise HostedHarnessError(
                "conversation_workspace_prepare_failed",
                "the active hosted ALK sandbox could not prepare chat",
                status_code=502,
                retryable=True,
            )
        sandbox.process.create_session(_CHAT_SESSION)
        chat_exports = {
            name: value
            for name, value in simulator_env.items()
            if name
            in {
                *ALK_GUEST_SETTINGS,
                "ALK_HARNESS",
                "ALK_HARNESS_MODEL",
                "ALK_SIMULATOR_FUNDING",
                "AGENTCC_BASE_URL",
                "AGENTCC_API_KEY",
                "ALK_CLAUDE_GATEWAY_URL",
                "ALK_CLAUDE_GATEWAY_API_KEY",
                "ALK_AUTHORING_GATEWAY_API_KEY",
                "CLAUDE_CODE_USE_VERTEX",
            }
        }
        chat_exports["PATH"] = _CHAT_RUNTIME_PATH
        chat_exports["ALK_SPEND_JOURNAL"] = _BUILDER_SPEND_PATH
        chat_exports[_AUTHORING_DURATION_EXPORT] = _authoring_duration_export()
        for env_key, env_val in design_env.items():
            chat_exports[str(env_key)] = str(env_val)
        if overlay is not None:
            chat_exports["PYTHONPATH"] = "/work/alk-chat-src"
        command = sandbox.process.execute_session_command(
            _CHAT_SESSION,
            SandboxCommandRequest(
                # Settings go in the environment, never on the command line a process listing shows.
                env=chat_exports,
                command=(
                    "umask 077 && "
                    + authoring_preflight(simulator_env)
                    + "python -m fi.alk.harness.hosted_chat_entrypoint "
                    f"--job {reviewed_builds.controller_args(job)} --source /work/source "
                    "--workspace /work/authoring "
                    f"--capabilities {_CHAT_CAPABILITIES_PATH} "
                    f"--policy {_CHAT_POLICY_PATH}"
                ),
                run_async=True,
                suppress_input_echo=True,
            ),
        )
        sandbox.fs.upload_file(str(command.cmd_id).encode(), _CHAT_COMMAND_ID_FILE)
        record_runtime_started(conversation)
        return capability.lease

    def ensure_conversation_runtime(
        self,
        job: HostedHarnessJob,
        *,
        conversation: HostedHarnessConversation,
        endpoint_base_url: str,
        claim_again: bool = True,
        _allow_late_give_up: bool = True,
    ) -> HostedHarnessConversationLease | None:
        """Keep one live ALK conversation process for this environment, or wait for a home.

        While the job runs, chat lives beside the harness in the current attempt's sandbox;
        until that sandbox is running, messages stay queued and None is returned. Once the job
        is terminal, chat gets its own sandbox restored from the latest workspace checkpoint,
        and every call (one per user message) renews that sandbox's idle window.

        Liveness is the process's own command polling, not a provider probe, and no provider
        call is made while the conversation row is locked.
        """
        from simulate.services.harness_designs import design_of
        from simulate.services.harness_releases import customization_of

        terminal_states = {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }
        from simulate.services.harness_versioning import rebuild
        from simulate.services.hosted_harness_conversation import (
            give_up_platform_landing,
            platform_landing_pending,
            settle_stop_only_queue,
        )

        if job.state in terminal_states and (
            design_of(job) is not None or customization_of(job) is not None
        ):
            # Only a design/customization job's own attempt process answers its
            # conversation; once terminal, never start a standalone chat sandbox
            # (which has no design controller and no attempt_id in metadata.design).
            # Settle any leftover unacked command from a cut-off finish_design turn
            # so periodic recovery neither loops nor emits a spurious failure banner.
            retired_ref = ""
            with transaction.atomic():
                locked_chat = (
                    HostedHarnessConversation.no_workspace_objects.select_for_update()
                    .filter(id=conversation.id)
                    .first()
                )
                if locked_chat is not None:
                    lease = (
                        HostedHarnessConversationLease.no_workspace_objects.select_for_update()
                        .filter(conversation=locked_chat)
                        .first()
                    )
                    retired_ref = _retire_stale_chat_lease(lease)
                    waiting = _unacked_commands(locked_chat)
                    max_seq = (
                        waiting.order_by("-sequence")
                        .values_list("sequence", flat=True)
                        .first()
                    )
                    has_streaming = locked_chat.messages.filter(
                        role=HostedHarnessConversationMessage.Role.ASSISTANT,
                        state=HostedHarnessConversationMessage.State.STREAMING,
                    ).exists()
                    target_state = (
                        HostedHarnessConversation.State.RETIRED
                        if locked_chat.state
                        == HostedHarnessConversation.State.RETIRED
                        else HostedHarnessConversation.State.COLD
                    )
                    needs_chat_update = (
                        max_seq is not None
                        or locked_chat.active_invocation_id is not None
                        or locked_chat.blocking_input is not None
                        or locked_chat.state != target_state
                    )
                    if max_seq is not None:
                        waiting.update(
                            state=HostedHarnessConversationMessage.State.COMPLETED,
                            updated_at=timezone.now(),
                        )
                    if has_streaming:
                        settle_interrupted_turn(locked_chat)
                    if needs_chat_update:
                        if (
                            max_seq is not None
                            and max_seq > locked_chat.command_acked_through
                        ):
                            locked_chat.command_acked_through = max_seq
                        locked_chat.active_invocation_id = None
                        locked_chat.blocking_input = None
                        locked_chat.state = target_state
                        locked_chat.save(
                            update_fields=[
                                "command_acked_through",
                                "active_invocation_id",
                                "blocking_input",
                                "state",
                                "updated_at",
                            ]
                        )
            if retired_ref:
                self._retire_deleted_or_handoff(conversation.id, retired_ref)
            return None
        attempt = None
        wanted = None
        skipped_give_up = False
        if job.environment_id is None and job.state in terminal_states:
            if rebuild.landing_pending(job):
                # A rebuild's result is landing; chat restarts once it has.
                return None
            wanted = rebuild.wanted_agent_version(job, conversation)
            kept = HostedHarnessConversationLease.no_workspace_objects.filter(
                conversation=conversation
            ).first()
            reuses_live = (
                kept is not None
                and runtime_is_live(kept)
                and kept.attempt_id is None
                and (
                    rebuild.runs_as_wanted_agent(kept, wanted)
                    or bool(
                        HostedHarnessConversation.no_workspace_objects.filter(
                            id=conversation.id
                        )
                        .values_list("active_invocation_id", flat=True)
                        .first()
                    )
                    or _unacked_commands(conversation)
                    .filter(state=HostedHarnessConversationMessage.State.DELIVERED)
                    .exists()
                )
            )
            has_waiting = (
                False if reuses_live else _unacked_commands(conversation).exists()
            )
            skipped_give_up = reuses_live or not has_waiting
            if not skipped_give_up:
                give_up_platform_landing(job=job, conversation=conversation)
            if not reuses_live and platform_landing_pending(
                job=job, conversation=conversation
            ):
                # The build check's files are still publishing; chat starts once they settle.
                return None
        if job.state not in terminal_states:
            attempt = (
                HostedHarnessAttempt.no_workspace_objects.filter(
                    job=job,
                    attempt_number=job.current_attempt_number,
                    state=HostedHarnessAttempt.State.RUNNING,
                )
                .exclude(provider_ref__isnull=True)
                .exclude(provider_ref="")
                .first()
            )
            if attempt is None:
                return None
            if chat_held(attempt) or seed_decision_pending(attempt):
                # A seeded build's builder opens only once the build command has accepted
                # the handed design; messages stay queued until its dispatch is decided,
                # by the launch or by a later poll.
                return None
            if attempt.terminal_stage == "failed":
                # Already failed and ended by its next poll: chat waits for the attempt
                # after it, so no message is taken by this one.
                return None
        now = timezone.now()
        claim_ref = f"pending:{uuid.uuid4()}"
        # The provider ref changes when the capability is issued; the fence still
        # identifies this starter on either side of that handoff.
        start_fence = secrets.token_urlsafe(32)
        fence_hash = hash_secret(start_fence)
        retired_ref = ""
        live: HostedHarnessConversationLease | None = None
        keeps_warm = bool(attempt is not None)
        nothing_to_start = False
        gave_up_late = False
        with transaction.atomic():
            locked_chat = (
                HostedHarnessConversation.no_workspace_objects.select_for_update()
                .filter(id=conversation.id)
                .first()
            )
            if locked_chat is None:
                return None  # Cleanup retired the chat while its start was queued.
            conversation = locked_chat
            lease = (
                HostedHarnessConversationLease.no_workspace_objects.select_for_update()
                .filter(conversation=conversation)
                .first()
            )
            home = attempt.id if attempt is not None else None
            if (
                lease is not None
                and lease.attempt_id == home
                and runtime_is_live(lease, now=now)
                # A sandbox running as another agent than chat wants is retired,
                # once its turn is over.
                and (
                    rebuild.runs_as_wanted_agent(lease, wanted)
                    or bool(conversation.active_invocation_id)
                    or _unacked_commands(conversation)
                    .filter(state=HostedHarnessConversationMessage.State.DELIVERED)
                    .exists()
                )
            ):
                live = lease
            elif runtime_start_pending(lease, now=now):
                return lease
            elif (
                not keeps_warm
                and not runtime_is_live(lease, now=now)
                and settle_stop_only_queue(conversation)
            ) or (
                not keeps_warm
                and not _unacked_commands(conversation).exists()
                and conversation.messages.filter(
                    role=HostedHarnessConversationMessage.Role.USER
                ).exists()
            ):
                # Retire any stale own-chat lease without starting an idle sandbox.
                retired_ref = _retire_stale_chat_lease(lease)
                nothing_to_start = True
            elif skipped_give_up and _unacked_commands(conversation).exists():
                # Live sandbox went stale or a command arrived before this lock;
                # give up outside the lock to preserve lock order.
                gave_up_late = True
            else:
                live = None
                # A chat sandbox of its own is retired here; an attempt's sandbox belongs to
                # the attempt, whose cleanup still has to read its spend before deleting it.
                if (
                    lease is not None
                    and lease.attempt_id is None
                    and not lease.provider_ref.startswith("pending:")
                ):
                    retired_ref = lease.provider_ref
                settle_interrupted_turn(conversation)
                HostedHarnessConversationLease.no_workspace_objects.update_or_create(
                    conversation=conversation,
                    defaults={
                        "attempt": attempt,
                        "control_only": attempt is not None and design_of(job) is None,
                        "provider_ref": claim_ref,
                        "state": HostedHarnessConversationLease.State.STARTING,
                        "token_hash": hash_secret(claim_ref),
                        "fence_hash": fence_hash,
                        "expires_at": now + timedelta(minutes=10),
                        "heartbeat_at": now,
                        "command_watermark": conversation.command_acked_through,
                        "event_watermark": conversation.event_acked_through,
                        "snapshot_name": self.client.runtime_name,
                        "snapshot_digest": self.client.runtime_digest,
                    },
                )
                conversation.policy_hash = hashlib.sha256(_CHAT_POLICY).hexdigest()
                conversation.state = HostedHarnessConversation.State.STARTING
                conversation.save(
                    update_fields=[
                        "policy_hash",
                        "state",
                        "active_invocation_id",
                        "updated_at",
                    ]
                )
        if gave_up_late:
            give_up_platform_landing(job=job, conversation=conversation)
            if not _allow_late_give_up or platform_landing_pending(
                job=job, conversation=conversation
            ):
                return None
            return self.ensure_conversation_runtime(
                job,
                conversation=conversation,
                endpoint_base_url=endpoint_base_url,
                claim_again=False,
                _allow_late_give_up=False,
            )
        if nothing_to_start:
            if retired_ref:
                self._retire_deleted_or_handoff(conversation.id, retired_ref)
            return None
        if live is not None:
            if attempt is None and not self._renew_chat_idle_window(live):
                if claim_again:
                    # A close, release, or vanished sandbox ended the lease while it was
                    # renewed: start a fresh sandbox now instead of waiting for recovery.
                    return self.ensure_conversation_runtime(
                        job,
                        conversation=conversation,
                        endpoint_base_url=endpoint_base_url,
                        claim_again=False,
                    )
                return None
            return live
        if retired_ref:
            self._retire_deleted_or_handoff(conversation.id, retired_ref)
        try:
            if attempt is not None:
                return self._start_chat_in_sandbox(
                    job=job,
                    conversation=conversation,
                    attempt=attempt,
                    sandbox=self.client.get(
                        str(attempt.provider_ref),
                        request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
                    ),
                    endpoint_base_url=endpoint_base_url,
                    claim_ref=claim_ref,
                    start_fence=start_fence,
                )
            started = self._start_chat_sandbox(
                job,
                conversation=conversation,
                endpoint_base_url=endpoint_base_url,
                agent_version=wanted,
                claim_ref=claim_ref,
                start_fence=start_fence,
            )
        except SandboxCapacityDeferred:
            self._defer_chat_start(
                conversation.id,
                fence_hash,
                organization_id=job.organization_id,
            )
            return None
        except Exception as exc:
            code = getattr(exc, "code", None)
            self._fail_chat_start(
                conversation.id,
                fence_hash,
                missing_workspace=code == "authoring_artifacts_not_found",
            )
            if attempt is not None and isinstance(exc, SandboxNotFoundError):
                # The build's sandbox is gone for good: record the loss so the job ends or
                # retries, instead of recovery restarting this chat on it forever.
                self.reconcile_completed(attempt)
                raise HostedHarnessError(
                    "conversation_attempt_sandbox_gone",
                    "the build's sandbox no longer exists",
                    status_code=409,
                    retryable=False,
                ) from exc
            if isinstance(exc, HostedHarnessError):
                raise
            raise HostedHarnessError(
                "conversation_runtime_start_failed",
                "the hosted ALK conversation runtime could not be started",
                status_code=503,
                retryable=True,
            ) from exc
        if started is None and claim_again:
            # A close gave the claim up meanwhile; the restart it asked for is this one.
            return self.ensure_conversation_runtime(
                job,
                conversation=conversation,
                endpoint_base_url=endpoint_base_url,
                claim_again=False,
            )
        return started

    @staticmethod
    @transaction.atomic
    def _defer_chat_start(
        conversation_id: Any,
        fence_hash: str,
        *,
        organization_id: Any = None,
    ) -> None:
        chat = (
            HostedHarnessConversation.no_workspace_objects.select_for_update()
            .filter(id=conversation_id)
            .first()
        )
        if chat is None:
            return
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=chat,
            state=HostedHarnessConversationLease.State.STARTING,
            fence_hash=fence_hash,
        ).update(
            state=HostedHarnessConversationLease.State.EXPIRED,
            updated_at=timezone.now(),
        )
        upsert_waiting_slot(
            SandboxSlot.Kind.CHAT,
            str(chat.id),
            organization_id=organization_id,
            wait_reason=SandboxSlot.WaitReason.PLATFORM_CAPACITY,
        )

    @staticmethod
    @transaction.atomic
    def _fail_chat_start(
        conversation_id: Any, fence_hash: str, *, missing_workspace: bool
    ) -> None:
        # Take the chat lock before its lease, just as a new starter does.
        chat = (
            HostedHarnessConversation.no_workspace_objects.select_for_update()
            .filter(id=conversation_id)
            .first()
        )
        if chat is None:
            return
        failed = HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=chat,
            state=HostedHarnessConversationLease.State.STARTING,
            fence_hash=fence_hash,
        ).update(state=HostedHarnessConversationLease.State.EXPIRED)
        if failed:
            if missing_workspace:
                retire_without_saved_workspace(chat.id)
            else:
                chat.state = HostedHarnessConversation.State.DEGRADED
                chat.save(update_fields=["state", "updated_at"])

    @staticmethod
    def _has_other_live_chat_lease(conversation_id: Any, provider_ref: str) -> bool:
        try:
            return (
                HostedHarnessConversationLease.no_workspace_objects.filter(
                    conversation_id=conversation_id,
                    state__in=(
                        HostedHarnessConversationLease.State.STARTING,
                        HostedHarnessConversationLease.State.ACTIVE,
                    ),
                )
                .exclude(provider_ref=provider_ref)
                .exists()
            )
        except (DatabaseError, InterfaceError):
            structlog_logger.warning(
                "chat_sandbox_key_revoke_lease_check_failed",
                conversation_id=str(conversation_id),
                provider_ref=provider_ref,
                exc_info=True,
            )
            return True

    def _discard_unclaimed_sandbox(
        self,
        conversation: HostedHarnessConversation,
        claim_ref: str | None,
        provider_ref: str,
        *,
        slot_id: Any = None,
        ephemeral_key_id: str | None = None,
        revoke_key: bool = True,
    ) -> None:
        """Hand a late sandbox back to cleanup without changing a newer claim."""
        db_unavailable = False
        delete_kwargs: dict[str, Any] = {}
        if ephemeral_key_id is not None:
            delete_kwargs["ephemeral_key_id"] = ephemeral_key_id
        if not revoke_key:
            delete_kwargs["revoke_key"] = False
        if claim_ref is not None:
            retired = HostedHarnessConversationLease._base_manager.filter(
                conversation_id=conversation.id,
                conversation__deleted=True,
                state=HostedHarnessConversationLease.State.EXPIRED,
            )
            try:
                handed_back = retired.filter(provider_ref=claim_ref).update(
                    provider_ref=provider_ref
                )
            except (DatabaseError, InterfaceError):
                # The lease may be unavailable; cleanup by provider ID needs no DB.
                logger.exception("Could not return sandbox to its retired lease")
                handed_back = 0
                db_unavailable = True
            if handed_back:
                deleted_now = self._delete_chat_sandbox(
                    provider_ref,
                    conversation.id,
                    **delete_kwargs,
                )
                if deleted_now:
                    retired.filter(provider_ref=provider_ref).update(provider_ref="")
                    if slot_id is not None:
                        try:
                            release_slot(slot_id, reason="unclaimed_chat_sandbox")
                        except (DatabaseError, InterfaceError):
                            structlog_logger.warning(
                                "unclaimed_chat_slot_release_deferred",
                                slot_id=str(slot_id),
                                exc_info=True,
                            )
                return  # Otherwise the draft sweep still owns this retired lease.
        deleted_now = False

        def _delete_now() -> bool:
            nonlocal deleted_now
            deleted_now = self._delete_chat_sandbox(
                provider_ref,
                conversation.id,
                **delete_kwargs,
            )
            return deleted_now

        stop_detached_sandbox(
            conversation.id,
            provider_ref,
            delete_now=_delete_now,
        )
        if deleted_now and slot_id is not None and not db_unavailable:
            try:
                release_slot(slot_id, reason="unclaimed_chat_sandbox")
            except (DatabaseError, InterfaceError):
                structlog_logger.warning(
                    "unclaimed_chat_slot_release_deferred",
                    slot_id=str(slot_id),
                    exc_info=True,
                )

    def _retire_deleted_or_handoff(
        self, conversation_id: Any, retired_ref: str
    ) -> None:
        try:
            retired_deleted = self._delete_chat_sandbox(retired_ref, conversation_id)
        except Exception:
            logger.exception(
                "retired conversation sandbox deletion raised conversation=%s",
                conversation_id,
            )
            retired_deleted = False
        if not retired_deleted:
            try:
                stop_detached_sandbox(conversation_id, retired_ref)
            except Exception:
                logger.exception(
                    "retired conversation sandbox handoff failed conversation=%s",
                    conversation_id,
                )

    @staticmethod
    def _read_chat_sandbox_spend(
        conversation_id: Any,
        sandbox: Any,
        *,
        provider_ref: str | None = None,
        job: HostedHarnessJob | None = None,
        attempt: HostedHarnessAttempt | None = None,
    ) -> None:
        """Read the guest's spend ledgers from a chat sandbox before deleting it.

        Attempt-scoped leases delegate to ``_read_harness_spend`` so attempt billing
        captures the final ledger. Chat-only sandboxes (``attempt is None``) are already
        billed per turn via ``bill_builder_turn`` (``HostedHarnessBuilderTurnUsage``), so
        their guest ledgers are stored in the non-billed job-level audit map
        ``harness_spend.chat_sandbox_ledgers`` keyed by ``sandbox_ref`` rather than
        folded into billed ``attempts[N]`` totals or stages.

        Never raises: a leaked sandbox costs more than the figure it was holding.
        """
        from types import SimpleNamespace

        try:
            if attempt is not None:
                _read_harness_spend(attempt, sandbox)
                return
            target_job = job
            if target_job is None:
                conversation = (
                    HostedHarnessConversation.no_workspace_objects.select_related("job")
                    .filter(id=conversation_id)
                    .first()
                )
                target_job = getattr(conversation, "job", None)
            if target_job is None:
                return
            sandbox_ref = str(
                provider_ref or getattr(sandbox, "id", "") or ""
            ).strip() or str(conversation_id)
            target = SimpleNamespace(id=f"chat-{conversation_id}")
            cli = _read_ledger(target, sandbox, _AUTHORING_SPEND_PATH)
            builder = _read_ledger(target, sandbox, _BUILDER_SPEND_PATH)
            if cli is None and builder is None:
                logger.debug(
                    "no chat sandbox ledger to read conversation=%s sandbox=%s",
                    conversation_id,
                    sandbox_ref,
                )
                return
            _record_chat_sandbox_spend(
                target_job, sandbox_ref, cli=cli, builder=builder
            )
        except Exception:  # noqa: BLE001 - never raises; see _read_harness_spend
            logger.exception(
                "chat sandbox spend could not be read conversation=%s",
                conversation_id,
            )

    def _delete_chat_sandbox(
        self,
        provider_ref: str,
        conversation_id: Any,
        *,
        ephemeral_key_id: str | None = None,
        revoke_key: bool = True,
    ) -> bool:
        """True if the provider confirmed deletion or the sandbox was already gone."""
        if revoke_key:
            from simulate.services import reading_model_credentials
            from simulate.services.sandbox_ephemeral_key import (
                revoke_ephemeral_sandbox_key_by_ref,
            )

            revoke_ephemeral_sandbox_key_by_ref(
                conversation_id,
                provider_ref,
                key_id=ephemeral_key_id,
                has_other_live_lease=lambda: self._has_other_live_chat_lease(
                    conversation_id, provider_ref
                ),
            )
            reading_model_credentials.revoke_run_token(
                f"chat-{conversation_id}",
                has_other_live_lease=lambda: self._has_other_live_chat_lease(
                    conversation_id, provider_ref
                ),
            )
        try:
            sandbox = self.client.get(
                provider_ref, request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
            )
            self._read_chat_sandbox_spend(
                conversation_id, sandbox, provider_ref=provider_ref
            )
            deleted = bool(self.client.delete(sandbox, timeout=120, wait=True))
        except SandboxNotFoundError:
            deleted = True
        except Exception:
            logger.exception(
                "retired conversation sandbox deletion failed conversation=%s",
                conversation_id,
            )
            return False
        if deleted:
            try:
                release_slot_by_provider_ref(provider_ref, reason="deleted")
            except (DatabaseError, InterfaceError):
                structlog_logger.warning(
                    "conversation_sandbox_slot_release_deferred",
                    provider_ref=provider_ref,
                    exc_info=True,
                )
        return deleted

    def _discard_failed_chat_sandbox(
        self,
        sandbox: Any,
        conversation_id: Any,
        *,
        ephemeral_key_id: str | None = None,
        revoke_key: bool = True,
    ) -> None:
        """Dispose of a sandbox that failed setup after taking the start claim."""
        ref = str(sandbox.id)
        if revoke_key:
            from simulate.services import reading_model_credentials
            from simulate.services.sandbox_ephemeral_key import (
                revoke_ephemeral_sandbox_key_by_ref,
            )

            revoke_ephemeral_sandbox_key_by_ref(
                conversation_id,
                ref,
                key_id=ephemeral_key_id,
                has_other_live_lease=lambda: self._has_other_live_chat_lease(
                    conversation_id, ref
                ),
            )
            reading_model_credentials.revoke_run_token(
                f"chat-{conversation_id}",
                has_other_live_lease=lambda: self._has_other_live_chat_lease(
                    conversation_id, ref
                ),
            )
        try:
            if self.client.delete(sandbox, timeout=120, wait=True):
                release_slot_by_provider_ref(ref, reason="failed_chat_setup")
                return
            # Some providers return no acknowledgement even when deletion worked.
            self.client.get(ref, request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS)
        except SandboxNotFoundError:
            release_slot_by_provider_ref(ref, reason="failed_chat_setup")
            return
        except Exception:
            logger.exception(
                "Failed chat sandbox cleanup conversation=%s", conversation_id
            )
        stop_detached_sandbox(conversation_id, ref)

    @staticmethod
    def _start_still_holds_lease(
        lease: HostedHarnessConversationLease, provider_ref: str
    ) -> bool:
        """Whether the lease a finished start issued still names its sandbox and is
        starting or active."""
        state = HostedHarnessConversationLease.State
        return HostedHarnessConversationLease.no_workspace_objects.filter(
            id=lease.id,
            provider_ref=provider_ref,
            state__in=(state.STARTING, state.ACTIVE),
        ).exists()

    def _renew_chat_idle_window(self, lease: HostedHarnessConversationLease) -> bool:
        """Keep a chat sandbox for the idle window after the user's latest message.
        Whether the lease is still the one that was renewed: ``False`` when the sandbox
        is gone or a close, release, or new claim got to the row first."""
        if not getattr(self.client, "supports_lease_renewal", True):
            # The sandbox keeps its creation lifetime, so the lease must not
            # claim more; a later turn moves to a new sandbox on purpose.
            return True
        ttl_seconds = _chat_idle_seconds()
        gone = HostedHarnessConversationLease.State
        try:
            self.client.renew_ttl(
                self.client.get(
                    lease.provider_ref, request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
                ),
                ttl_seconds,
            )
        except SandboxNotFoundError:
            logger.info(
                "conversation sandbox vanished before renewal conversation=%s",
                lease.conversation_id,
            )
            HostedHarnessConversationLease.no_workspace_objects.filter(
                id=lease.id, provider_ref=lease.provider_ref
            ).exclude(state__in=(gone.EXPIRED, gone.RELEASED)).update(
                state=gone.EXPIRED,
                updated_at=timezone.now(),
            )
            return False
        except Exception:
            # The process still polls; it simply keeps its previous deadline.
            logger.exception(
                "conversation sandbox renewal failed conversation=%s",
                lease.conversation_id,
            )
            return True
        renewed = (
            # The row survives a re-claim, so the claim's own ref fences the renewal too.
            HostedHarnessConversationLease.no_workspace_objects.filter(
                id=lease.id, provider_ref=lease.provider_ref
            )
            .exclude(state__in=(gone.EXPIRED, gone.RELEASED))
            .update(
                expires_at=timezone.now() + timedelta(seconds=ttl_seconds),
                updated_at=timezone.now(),
            )
        )
        if renewed:
            renew_slot_lease(lease.provider_ref, ttl_seconds)
        else:
            # A close or a release ended the lease first; it is not revived.
            logger.info(
                "conversation sandbox renewal refused conversation=%s",
                lease.conversation_id,
            )
        return bool(renewed)

    def _start_chat_sandbox(
        self,
        job: HostedHarnessJob,
        *,
        conversation: HostedHarnessConversation,
        endpoint_base_url: str,
        agent_version: Any = None,
        claim_ref: str | None = None,
        start_fence: str | None = None,
    ) -> HostedHarnessConversationLease | None:
        """Restore the latest workspace checkpoint into a sandbox of chat's own.

        With ``agent_version`` the sandbox gets that version's agent settings and
        source; secret refs name its credentials only, never a value. ``None`` when
        ``claim_ref``'s claim was given up meanwhile, or the lease was ended before the
        start finished; the new sandbox is deleted.
        """
        workspace_archive = chat_workspace_for(
            job, conversation, chat_state=load_workspace_archive(conversation)
        )
        reviewed = reviewed_builds.chat_launch_material(job, workspace_archive)
        control_only = workspace_archive is None
        if workspace_archive is None:
            workspace_archive = _empty_workspace_archive()
        if agent_version is not None:
            from simulate.services.harness_agent_versions import (
                _side_row,
                apply_agent_version,
            )
            from simulate.services.harness_versioning.backfill import (
                effective_runtime,
            )

            payload = copy.deepcopy(job.payload)
            apply_agent_version(
                payload,
                effective_runtime(
                    job, _side_row(agent_version.id), version=agent_version
                ),
                environment_id=job.id,
            )
            job = copy.copy(job)
            job.payload = payload
        source_archive, _commit_sha = (
            (_empty_source_archive(), "")
            if url_gym.is_website_job(job)
            else HostedSourceAcquirer().acquire(job)
        )
        simulator_env = _platform_simulator_material()
        platform_host = _hostname_from_url(endpoint_base_url)
        browser_sites = browser_sites_at_pin(job.payload)
        allowed_domains = _resolved_egress_domains(
            job.payload,
            {},
            simulator_env,
            platform_host,
            browser_sites=browser_sites,
        )
        if (job.payload.get("source") or {}).get("kind") in _CODE_SOURCE_KINDS:
            # The builder installs and starts the agent's own code here to check the environment
            # it builds, so a job with code reaches the package indexes and source hosts authoring
            # does. A provider, phone or remote agent's chat keeps its own list.
            authoring_hosts = _authoring_egress_domains(
                simulator_env, "", provider_profile=False, job=job
            )
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *authoring_hosts]
            )
        elif url_gym.is_website_job(job):
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *url_gym.authoring_egress(job)]
            )
        from simulate.services.harness_designs import design_tts_env_and_egress

        chat_tts_env, chat_tts_hosts = design_tts_env_and_egress(job)
        if chat_tts_hosts:
            allowed_domains = _normalize_egress_domains(
                [*allowed_domains, *chat_tts_hosts]
            )
        allowed_domains = _validate_resolved_egress_domains(
            allowed_domains,
            max_domains=self.client.max_egress_domains,
        )
        # A chat sandbox is never bound to an agent, so it gets the mark and no export.
        simulation_mark, _accepted = _simulation_mark(job)
        ttl_seconds = _chat_idle_seconds()
        launch_spec = SandboxLaunchSpec(
            cpu_units=2,
            memory_mb=4096,
            disk_gb=10,
            ttl_seconds=ttl_seconds,
            os_user=str(getattr(settings, "ALK_HOSTED_SANDBOX_OS_USER", "svc-control")),
            labels={
                "futureagi.job": str(job.id),
                "futureagi.conversation": str(conversation.id),
                **_surface_launch_labels(
                    job.payload, contract=authored_contract_data(job)
                ),
            },
            allowed_domains=tuple(sorted(allowed_domains)),
        )

        chat_owner = str(conversation.id)
        caller_enqueued_at = get_waiting_slot_enqueued_at(
            SandboxSlot.Kind.CHAT, chat_owner
        ) or getattr(conversation, "created_at", None)
        chat_slot = acquire_platform_slot(
            SandboxSlot.Kind.CHAT,
            chat_owner,
            organization_id=job.organization_id,
            lease_seconds=ACQUIRING_LEASE_SECONDS,
            caller_enqueued_at=caller_enqueued_at,
        )
        if chat_slot is None:
            raise SandboxCapacityDeferred("chat sandbox waiting for platform capacity")
        chat_key_run_id = f"chat-{conversation.id}"
        minted_chat_key_id: str | None = None
        minted_chat_reading_token: str | None = None
        try:
            simulator_env, minted_chat_key_id, minted_chat_reading_token = (
                _require_scoped_model_sandbox_env(
                    simulator_env,
                    run_id=chat_key_run_id,
                    ttl_seconds=ttl_seconds,
                    organization_id=(
                        getattr(conversation, "organization_id", None)
                        or getattr(job, "organization_id", None)
                    ),
                    workspace_id=(
                        getattr(conversation, "workspace_id", None)
                        or getattr(job, "workspace_id", None)
                    ),
                    endpoint_base_url=endpoint_base_url,
                )
            )
            if minted_chat_reading_token is not None:
                launch_spec = _with_allowed_domain(
                    launch_spec,
                    _hostname_from_url(simulator_env.get("AGENTCC_BASE_URL")),
                )
            with slot_lease_heartbeat(
                chat_slot.id, acquiring=True, lease_seconds=ACQUIRING_LEASE_SECONDS
            ):
                sandbox = self.client.create(
                    launch_spec,
                    timeout=self.client.create_timeout_seconds,
                )
        except SandboxCapacityError as exc:
            if minted_chat_key_id or minted_chat_reading_token:
                _revoke_sandbox_credentials(
                    chat_key_run_id,
                    key_id=minted_chat_key_id,
                    reading_token=minted_chat_reading_token,
                )
            if exc.unverified_sandbox_id:
                activate_slot(
                    chat_slot.id,
                    provider_ref=exc.unverified_sandbox_id,
                    ttl_seconds=ttl_seconds,
                    kind=SandboxSlot.Kind.CHAT,
                    owner_id=chat_owner,
                    organization_id=job.organization_id,
                )
            else:
                release_slot(chat_slot.id, reason="rate_limited")
            set_provider_cooldown(float(exc.retry_after_seconds or 5.0))
            raise SandboxCapacityDeferred(
                str(exc), retry_after_seconds=float(exc.retry_after_seconds or 5.0)
            ) from exc
        except BaseException as exc:
            if minted_chat_key_id or minted_chat_reading_token:
                _revoke_sandbox_credentials(
                    chat_key_run_id,
                    key_id=minted_chat_key_id,
                    reading_token=minted_chat_reading_token,
                )
            unverified_id = getattr(exc, "unverified_sandbox_id", None)
            if unverified_id:
                activate_slot(
                    chat_slot.id,
                    provider_ref=unverified_id,
                    ttl_seconds=ttl_seconds,
                    kind=SandboxSlot.Kind.CHAT,
                    owner_id=chat_owner,
                    organization_id=job.organization_id,
                )
            else:
                release_slot(chat_slot.id, reason="create_failed")
            raise
        if minted_chat_key_id:
            from simulate.services.sandbox_ephemeral_key import (
                remember_ephemeral_sandbox_key_alias,
            )

            remember_ephemeral_sandbox_key_alias(
                str(sandbox.id),
                minted_chat_key_id,
                ttl_seconds,
            )
        capability = None
        started = False
        try:
            activate_slot(
                chat_slot.id,
                provider_ref=str(sandbox.id),
                ttl_seconds=ttl_seconds,
                kind=SandboxSlot.Kind.CHAT,
                owner_id=chat_owner,
                organization_id=job.organization_id,
            )
            capability = issue_conversation_capability(
                conversation,
                endpoint_base_url=endpoint_base_url,
                provider_ref=str(sandbox.id),
                attempt=None,
                ttl_seconds=ttl_seconds,
                control_only=control_only,
                runtime_name=self.client.runtime_name,
                runtime_digest=self.client.runtime_digest,
                agent_version=agent_version,
                claim_ref=claim_ref,
                start_fence=start_fence,
            )
            if capability is None:
                return None
            from simulate.services.harness_authoring_meter import (
                authoring_preflight,
                bind_authoring_key,
            )

            bind_authoring_key(job, simulator_env, lease=capability.lease)
            sandbox.fs.upload_file(source_archive, "/work/source.tar.gz")
            sandbox.fs.upload_file(workspace_archive, "/work/conversation.tar.gz")
            provider_hosts = _remote_browser_provider_hosts(
                _effective_metadata(job.payload)
            ) | url_gym.authoring_egress(job)
            shared = _with_used_scenario_keys(
                _with_browser_allowed_sites(
                    _with_egress_allowed_hosts(
                        _with_simulation_mark(
                            guest_job_document(job.payload), simulation_mark
                        ),
                        _agent_egress_domains(allowed_domains, provider_hosts),
                    ),
                    browser_sites,
                ),
                job,
            )
            if reviewed:
                reviewed.stage(sandbox, shared)
            sandbox.fs.upload_file(
                json.dumps(shared, sort_keys=True, separators=(",", ":")).encode(),
                "/work/job.json",
            )
            sandbox.fs.upload_file(
                json.dumps(
                    capability.document, sort_keys=True, separators=(",", ":")
                ).encode(),
                _CHAT_CAPABILITIES_PATH,
            )
            sandbox.fs.upload_file(_CHAT_POLICY, _CHAT_POLICY_PATH)
            # A rebuild onto a provider agent's version sees that version's
            # definition, not whatever the build fetched.
            profile = _provider_profile_bytes(agent_version)
            if profile is not None:
                sandbox.fs.upload_file(profile, _PROVIDER_PROFILE_PATH)
            from simulate.services import evidence_drafts

            # An evidence drafting chat reads its redacted evidence from outside the
            # workspace, so no checkpoint carries it.
            evidence = evidence_drafts.sandbox_evidence(conversation)
            if evidence is not None:
                sandbox.fs.upload_file(evidence, evidence_drafts.EVIDENCE_PATH)
            overlay = _alk_source_overlay()
            if overlay is not None:
                sandbox.fs.upload_file(overlay, "/work/alk-src.tar.gz")
            prepared = sandbox.process.exec(
                "mkdir -p /work/authoring && "
                "tar -xzf /work/conversation.tar.gz -C /work/authoring && "
                "rm /work/conversation.tar.gz && "
                "tar -xzf /work/source.tar.gz -C /work && "
                "rm /work/source.tar.gz && "
                "chown -R svc-control:svc-control /work/source /work/authoring && "
                "chmod -R a-w /work/source && "
                + (
                    "mkdir -p /work/alk-src && tar -xzf /work/alk-src.tar.gz -C /work/alk-src && "
                    "rm /work/alk-src.tar.gz && "
                    if overlay is not None
                    else ""
                )
                + (
                    f"chmod 0444 {evidence_drafts.EVIDENCE_PATH} && "
                    if evidence is not None
                    else ""
                )
                + f"chmod 0600 /work/job.json {_CHAT_CAPABILITIES_PATH} "
                f"{_CHAT_POLICY_PATH}"
                + (f" && {reviewed_builds.PRIVATE_PERMISSIONS}" if reviewed else ""),
                timeout=120,
            )
            if prepared.exit_code:
                raise HostedHarnessError(
                    "conversation_workspace_prepare_failed",
                    "the hosted ALK conversation workspace could not be prepared",
                    status_code=502,
                    retryable=True,
                )
            sandbox.process.create_session(_CHAT_SESSION)
            chat_exports = {
                name: value
                for name, value in simulator_env.items()
                if name in MODEL_ROUTING_EXPORTS
            }
            chat_exports["PATH"] = _CHAT_RUNTIME_PATH
            chat_exports["ALK_SPEND_JOURNAL"] = _BUILDER_SPEND_PATH
            chat_exports[_AUTHORING_DURATION_EXPORT] = _authoring_duration_export()
            if chat_tts_env:
                for env_key, env_val in chat_tts_env.items():
                    chat_exports[str(env_key)] = str(env_val)
            if overlay is not None:
                chat_exports["PYTHONPATH"] = "/work/alk-src"
            command = sandbox.process.execute_session_command(
                _CHAT_SESSION,
                SandboxCommandRequest(
                    # Settings go in the environment, never on the command line a process listing shows.
                    env=chat_exports,
                    command=(
                        authoring_preflight(simulator_env)
                        + "python -m fi.alk.harness.hosted_chat_entrypoint "
                        f"--job {reviewed_builds.PRIVATE_CONTROLLER_JOB if reviewed else '/work/job.json'} --source /work/source "
                        "--workspace /work/authoring "
                        f"--capabilities {_CHAT_CAPABILITIES_PATH} "
                        f"--policy {_CHAT_POLICY_PATH}"
                    ),
                    run_async=True,
                    suppress_input_echo=True,
                ),
            )
            sandbox.fs.upload_file(str(command.cmd_id).encode(), _CHAT_COMMAND_ID_FILE)
            if not self._start_still_holds_lease(capability.lease, str(sandbox.id)):
                # The lease ended while this start ran; finally discards the sandbox.
                return None
            record_runtime_started(conversation)
            started = True
            return capability.lease
        finally:
            if not started:
                if minted_chat_reading_token:
                    from simulate.services import reading_model_credentials

                    reading_model_credentials.revoke_run_token(
                        chat_key_run_id, expected_token=minted_chat_reading_token
                    )
                if capability is None:
                    self._discard_unclaimed_sandbox(
                        conversation,
                        claim_ref,
                        str(sandbox.id),
                        slot_id=chat_slot.id,
                        ephemeral_key_id=minted_chat_key_id,
                        revoke_key=bool(minted_chat_key_id),
                    )
                else:
                    self._discard_failed_chat_sandbox(
                        sandbox,
                        conversation.id,
                        ephemeral_key_id=minted_chat_key_id,
                        revoke_key=bool(minted_chat_key_id),
                    )

    @staticmethod
    def _capture_diagnostics(
        attempt: HostedHarnessAttempt,
        sandbox,
        *,
        command_id: str | None = None,
        command: Any | None = None,
        final: bool = False,
    ) -> SandboxDiagnostics | None:
        simulation_only = is_fast_simulation_poll_job(getattr(attempt, "job", None))
        if not final:
            if simulation_only:
                sim_interval = _sim_diagnostics_poll_interval_seconds()
                if sim_interval <= 0:
                    return None
                reference = attempt.diagnostics_captured_at or getattr(
                    attempt, "created_at", None
                )
                if (
                    reference is None
                    or (timezone.now() - reference).total_seconds() < sim_interval
                ):
                    return None
            elif (
                attempt.diagnostics_captured_at
                and (timezone.now() - attempt.diagnostics_captured_at).total_seconds()
                < _DIAGNOSTICS_POLL_INTERVAL_SECONDS
            ):
                return None
        secret_values = cached_attempt_redaction_values(attempt.id)
        if secret_values is None:
            try:
                from simulate.services.rl_runs import POLICY_SECRET_ALIAS, policy_launch

                target_secrets = PlatformSecretResolver().resolve(attempt.job)
                # A path-B run's trainer key is scrubbed from the sandbox's logs too.
                policy = policy_launch(attempt.job)
                policy_secrets: dict[str, str] = {}
                if policy is not None:
                    policy_secrets[POLICY_SECRET_ALIAS] = policy[1]
                simulator_secrets = resolve_platform_simulator_secrets()
                from simulate.services.phone_telephony import sandbox_phone_telephony

                telephony_secrets = sandbox_phone_telephony(attempt.job.payload or {})
                browser_provider_secrets = {
                    provider: value
                    for provider, env_name in (
                        getattr(settings, "ALK_HOSTED_BROWSER_PROVIDER_SECRET_ENV", {})
                        or {}
                    ).items()
                    if (value := str(os.getenv(str(env_name), "") or ""))
                }
                secret_values = cache_attempt_redaction_values(
                    attempt.id,
                    redaction_values(
                        target_secrets,
                        policy_secrets,
                        simulator_secrets,
                        telephony_secrets,
                        browser_provider_secrets,
                        extra=_ingest_key_values(attempt.job.organization_id),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - unsafe logs must not be persisted
                attempt.diagnostics_error = f"redaction:{type(exc).__name__}"
                attempt.save(update_fields=["diagnostics_error", "updated_at"])
                logger.exception(
                    "could not resolve diagnostics redaction inputs attempt=%s",
                    attempt.id,
                )
                return None
        try:
            return poll_sandbox_diagnostics(
                attempt,
                sandbox,
                session_id=_ENTRYPOINT_SESSION,
                command_id=command_id,
                command=command,
                final=final,
                secret_values=secret_values,
                include_authored_files=not simulation_only,
            )
        finally:
            if final:
                forget_attempt_redaction_values(attempt.id)

    @staticmethod
    def _other_commands(sandbox) -> list[str]:
        """What tells the sandbox's other commands from its entrypoint: the chat
        runtime's command line and, once saved, its command id."""
        others = ["hosted_chat_entrypoint"]
        try:
            chat = (
                sandbox.fs.download_file(
                    _CHAT_COMMAND_ID_FILE, _PROVIDER_POLL_TIMEOUT_SECONDS
                )
                .decode()
                .strip()
            )
        except (SandboxFileNotFoundError, SandboxNotFoundError):
            chat = ""
        if chat:
            others.append(chat)
        return others

    def _entrypoint_command_id(
        self, attempt: HostedHarnessAttempt, sandbox
    ) -> str | None:
        """The entrypoint's command id: the one saved at dispatch or else the one found
        in the sandbox (a lost submission reply, an acknowledgement left unsaved). None
        while neither shows it."""
        cached = (attempt.sandbox_runtime or {}).get("entrypoint_command_id")
        if isinstance(cached, str) and cached.strip() and cached.strip() != "pending":
            return cached.strip()
        legacy_others: list[str] | None = None
        try:
            command_id: str = entrypoint_command_id(
                sandbox, _PROVIDER_POLL_TIMEOUT_SECONDS
            )
        except (SandboxFileNotFoundError, SandboxNotFoundError):
            # A missing acknowledgement file is not a missing sandbox. A launch writes
            # "pending" before it claims the dispatch, so without the file the command
            # was submitted by an older worker, with no recovery token.
            command_id = "pending"
            legacy_others = self._other_commands(sandbox)
        if command_id and command_id != "pending":
            return command_id
        try:
            recovered: str | None = sandbox.process.recover_command_id(
                _ENTRYPOINT_SESSION,
                attempt.id,
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
                legacy_others=legacy_others,
            )
        except SandboxNotFoundError:
            # A missing session is not proof that the sandbox is gone.
            return None
        return recovered or None

    def _recover_follow_up(
        self, attempt: HostedHarnessAttempt, endpoint_base_url: str
    ) -> None:
        job = attempt.job
        if (
            not pending_follow_up(job, attempt)
            or attempt.state != HostedHarnessAttempt.State.RUNNING
            or attempt.cleanup_verified_at is not None
            or job.state in _ENDED_JOB_STATES
            or job.cancel_requested_at is not None
        ):
            # No live guest waits for it: the launch hands its attempt back as it is.
            return
        # A claim alone is not evidence the provider accepted the command. Leave the
        # request pending for polling if the worker died before submission, or while the
        # provider cannot answer: the hand-back never fails on it.
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            command_id = self._entrypoint_command_id(attempt, sandbox)
            if command_id is None:
                return
            command = sandbox.process.get_session_command(
                _ENTRYPOINT_SESSION,
                command_id,
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except SandboxProviderError:
            return
        if command.exit_code is None:
            _resume_follow_up(attempt, endpoint_base_url)

    def inspect(self, attempt: HostedHarnessAttempt) -> dict[str, Any]:
        sandbox = self.client.get(
            str(attempt.provider_ref),
            request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
        )
        command_id = self._entrypoint_command_id(attempt, sandbox)
        if command_id is None:
            # heartbeat_at is the claim's, or the guest's own last event: polls do
            # not refresh it while the dispatch is unconfirmed.
            claimed_at = attempt.heartbeat_at or attempt.updated_at
            deadline = claimed_at + timedelta(
                seconds=_DISPATCH_UNCONFIRMED_GRACE_SECONDS
            )
            if attempt.expires_at is not None:
                deadline = min(deadline, attempt.expires_at)
            if timezone.now() >= deadline:
                raise _DispatchUnconfirmedError("dispatch unconfirmed after its grace")
            self._sync_offline_control(attempt, sandbox)
            self._sync_authoring_progress(attempt, sandbox)
            return {"exit_code": None, "status": "dispatch_unconfirmed"}
        command = sandbox.process.get_session_command(
            _ENTRYPOINT_SESSION,
            command_id,
            request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
        )
        offline_changed = (
            False
            if is_fast_simulation_poll_job(getattr(attempt, "job", None))
            else self._sync_offline_control(attempt, sandbox)
        )
        # Probe the primary command before best-effort progress enrichment. If the provider
        # toolbox is unavailable, fail this poll promptly instead of multiplying the outage by
        # every optional artifact read below. Reconciliation applies a short grace period and
        # then replaces the unhealthy sandbox using the normal infrastructure retry budget.
        authoring_changed = self._sync_authoring_progress(attempt, sandbox)
        if command.exit_code is None:
            question_renewed = self._sync_build_questions(attempt, sandbox)
            if not question_renewed:
                renew_active_sandbox_lease(self.client, sandbox)
            self._renew_container_agent_companion_lease(attempt)
        final = command.exit_code is not None
        diagnostics_throttled = bool(
            not final
            and attempt.diagnostics_captured_at
            and (timezone.now() - attempt.diagnostics_captured_at).total_seconds()
            < _DIAGNOSTICS_POLL_INTERVAL_SECONDS
        )
        observation: dict[str, Any] = {
            "exit_code": command.exit_code,
            "status": getattr(command, "status", None),
            "logs": "",
            "process_logs": "",
            "changed": bool(offline_changed or authoring_changed),
            "diagnostics_throttled": diagnostics_throttled,
        }
        capture = self._capture_diagnostics(
            attempt,
            sandbox,
            command_id=command_id,
            command=command,
            final=final,
        )
        if capture is not None:
            observation["logs"] = capture.entrypoint_log[-GUEST_LOG_CHARS:]
            observation["process_logs"] = capture.process_logs[-16000:]
            if capture.changed:
                observation["changed"] = True
        if command.exit_code == 78:
            observation["failure_cause"] = self._guest_failure_cause(attempt, sandbox)
        if command.exit_code:
            observation["refusal_file"] = read_failure_file(sandbox)
        if command.exit_code is not None:
            # Keep the bounded failure tails in the worker log as well as the durable S3
            # snapshot so an operator can diagnose a run from either surface.
            logger.info(
                "hosted guest attempt=%s exit_code=%s\n--- entrypoint ---\n%s\n--- processes ---\n%s",
                attempt.id,
                command.exit_code,
                observation["logs"],
                observation["process_logs"],
            )
        return observation

    def _renew_container_agent_companion_lease(
        self, attempt: HostedHarnessAttempt
    ) -> bool:
        """Renew companion Sandbox B's lease alongside Sandbox A during active polls."""
        companion_ref = _get_container_agent_companion_ref(attempt)
        if not companion_ref:
            return False
        if not getattr(self.client, "supports_lease_renewal", True):
            return False
        if not callable(getattr(self.client, "renew_ttl", None)):
            return False
        lease_ttl = configured_e2b_lease_ttl()
        margin = max(1, lease_ttl // 2)
        known_expiry = get_sandbox_lease_expiry(companion_ref)
        if known_expiry is not None:
            now = timezone.now()
            remaining = (known_expiry - now).total_seconds()
            if remaining >= lease_ttl or remaining > margin:
                return False
        try:
            companion_sandbox = self.client.get(
                companion_ref,
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except SandboxNotFoundError:
            logger.warning(
                "container_agent_companion_missing_during_renewal attempt=%s provider_ref=%s",
                attempt.id,
                companion_ref,
            )
            return False
        except Exception:  # noqa: BLE001 - transient companion lookup must not fail poll
            logger.warning(
                "container_agent_companion_renewal_lookup_failed attempt=%s provider_ref=%s",
                attempt.id,
                companion_ref,
                exc_info=True,
            )
            return False
        return renew_active_sandbox_lease(
            self.client,
            companion_sandbox,
            ttl_seconds=lease_ttl,
            sandbox_lease_expires_at=known_expiry,
        )

    def _sync_build_questions(
        self, attempt: HostedHarnessAttempt, sandbox: Any
    ) -> bool:
        """Poll ``/run/futureagi/input-request.json`` while the guest is running (PLAT-3 §6.3)."""
        from simulate.services import harness_build_questions

        job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
        if not harness_build_questions.enabled(job):
            return False

        status, raw = harness_build_questions.read_input_request_status(sandbox)
        if status == "error":
            # Never clear blocking_input or mutate state on a transient sandbox read failure.
            return False

        metadata = (job.payload or {}).get("metadata") or {}
        build_questions = metadata.get("build_questions") or {}
        build_inputs = metadata.get("build_inputs") or {}

        if status == "absent" or raw is None:
            conv = HostedHarnessConversation.no_workspace_objects.filter(
                job=job
            ).first()
            blocking = (conv.blocking_input or {}) if conv else {}
            if conv is not None and blocking.get("source") == "build":
                open_qid = blocking.get("question_id")
                entry = (
                    build_inputs.get(open_qid) if isinstance(open_qid, str) else None
                )
                # Secret answers use park_now and transition through exit 76; keep the
                # question open until _reconcile_exit_76 completes the relaunch.
                if (
                    isinstance(entry, Mapping)
                    and not entry.get("secret_ref_alias")
                    and not blocking.get("secret")
                ):
                    prev_state = (build_questions.get(open_qid) or {}).get(
                        "previous_conversation_state"
                    ) or HostedHarnessConversation.State.RESPONDING
                    if prev_state == HostedHarnessConversation.State.WAITING_FOR_USER:
                        prev_state = HostedHarnessConversation.State.RESPONDING
                    conv.blocking_input = None
                    conv.state = prev_state
                    conv.save(update_fields=["blocking_input", "state", "updated_at"])
            return False

        existing_qid: str | None = None
        if len(raw) <= harness_build_questions.MAX_REQUEST_BYTES:
            try:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict) and isinstance(
                    parsed.get("question_id"), str
                ):
                    existing_qid = parsed["question_id"]
            except (UnicodeDecodeError, ValueError):
                existing_qid = None

        if existing_qid is not None and existing_qid in build_questions:
            if existing_qid in build_inputs:
                harness_build_questions.deliver_answer(job, sandbox)
                return False
            harness_build_questions.renew_warm_question_ttl(
                attempt, sandbox, sandbox_provider=self.client
            )
            return True

        # Deduplicate rejected payloads so a forged request never triggers repeated
        # source fetches or Sentry alerts on every 15-second poll.
        raw_digest = hashlib.sha256(raw).hexdigest()[:16]
        rejected_digests = list(metadata.get("rejected_input_requests") or [])
        if raw_digest in rejected_digests:
            return False

        try:
            source_archive, _commit = HostedSourceAcquirer().acquire(job)
        except (AttributeError, NameError, TypeError):
            raise
        except Exception:  # noqa: BLE001 - cannot verify without platform's own source
            logger.warning(
                "build_question_source_acquire_failed job=%s",
                job.id,
                exc_info=True,
            )
            return False

        admitted = harness_build_questions.admit_input_request(job, raw, source_archive)
        if admitted is not None:
            harness_build_questions.open_warm_question(
                job, attempt, admitted, sandbox, sandbox_provider=self.client
            )
            return True
        else:
            with transaction.atomic():
                locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                    id=job.id
                )
                locked_meta = dict((locked.payload or {}).get("metadata") or {})
                seen_rejected = list(locked_meta.get("rejected_input_requests") or [])
                if raw_digest not in seen_rejected:
                    seen_rejected = [*seen_rejected[-31:], raw_digest]
                    locked_meta["rejected_input_requests"] = seen_rejected
                    locked.payload = {
                        **(locked.payload or {}),
                        "metadata": locked_meta,
                    }
                    locked.save(update_fields=["payload", "updated_at"])
        return False

    @staticmethod
    def _guest_failure_cause(attempt: HostedHarnessAttempt, sandbox) -> object:
        """The failure record the guest wrote after exit 78 (C1 v1/v2); ``None`` when
        absent, over 8 KiB, malformed, or unreadable. The read is capped at 8 193 bytes
        so anything over 8 192 bytes counts as no record."""
        from simulate.services.harness_failure_attribution import (
            parse_guest_failure_record,
        )

        try:
            read = sandbox.process.exec(
                f"head -c {_FAILURE_CAUSE_READ_BYTES} {_FAILURE_CAUSE_PATH} 2>/dev/null",
                timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 - the cause is optional; the exit code decides
            logger.exception(
                "could not read the guest failure cause attempt=%s", attempt.id
            )
            return None
        if read.exit_code:
            return None
        raw = read.result or ""
        raw_bytes = (
            raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
        )
        record = parse_guest_failure_record(bytes(raw_bytes))
        if record is None and raw_bytes:
            # The guest wrote this file; what it holds is the guest's, not a platform fault.
            logger.warning("unreadable guest failure cause attempt=%s", attempt.id)
        return record

    @staticmethod
    def _sync_offline_control(attempt: HostedHarnessAttempt, sandbox) -> bool:
        """Serve control requests through the provider filesystem when HTTPS is blocked.

        Scenario registration is required before calls can begin, so terminal artifact recovery
        is too late for it.  This mailbox keeps the operation provider-neutral and routes the
        request through the same platform service functions as the HTTP endpoint.
        """

        listing = sandbox.process.exec(
            "find /work/outbound-spool/control -maxdepth 1 -type f "
            "-name '*.request.json' -print 2>/dev/null | sort",
            timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
        )
        if listing.exit_code:
            return False
        from simulate.services.hosted_harness import (
            begin_scenarios,
            provision_scenarios,
        )

        handled = False
        for request_path in str(listing.result or "").splitlines():
            request_path = request_path.strip()
            if not request_path:
                continue
            response_path = (
                request_path.removesuffix(".request.json") + ".response.json"
            )
            if (
                _sandbox_has_file(
                    sandbox, response_path, _PROGRESS_FILE_TIMEOUT_SECONDS
                )
                is not False
            ):
                # Process only a known-pending request. Retry an unknown on next poll.
                continue
            try:
                request = json.loads(
                    read_file_head(
                        sandbox,
                        request_path,
                        _AUTHORING_DOCUMENT_MAX_BYTES,
                        timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
                    )
                )
                if (
                    str(request.get("job_id")) != str(attempt.job_id)
                    or str(request.get("attempt_id")) != str(attempt.id)
                    or int(request.get("attempt_number", -1)) != attempt.attempt_number
                ):
                    raise HostedHarnessError(
                        "offline_control_binding_mismatch",
                        "sandbox control request does not belong to this attempt",
                        status_code=403,
                    )
                payload = request.get("payload")
                if not isinstance(payload, dict):
                    raise HostedHarnessError(
                        "offline_control_payload_invalid",
                        "sandbox control request payload must be an object",
                        status_code=400,
                    )
                operation = payload.get("operation")
                if operation in ("provision", "begin"):
                    # An earlier request in this pass or a concurrent update may
                    # have modified the job; check each mailbox operation against
                    # the job as it is now, not a stale copy.
                    attempt.job = HostedHarnessJob.no_workspace_objects.get(
                        id=attempt.job_id
                    )
                    if operation == "provision":
                        result = provision_scenarios(attempt, payload)
                    else:
                        result = begin_scenarios(attempt, payload)
                else:
                    raise HostedHarnessError(
                        "offline_control_operation_unknown",
                        "sandbox control operation is not supported",
                        status_code=400,
                    )
                response = result
            except HostedHarnessError as exc:
                error_payload: dict[str, Any] = {
                    "code": exc.code,
                    "message": exc.message,
                    "status_code": exc.status_code,
                    "retryable": exc.retryable,
                }
                if exc.details:
                    error_payload["details"] = exc.details
                response = {"error": error_payload}
            except Exception:  # noqa: BLE001 - return a bounded error to guest
                logger.exception(
                    "offline hosted control failed attempt=%s request=%s",
                    attempt.id,
                    request_path,
                )
                response = {
                    "error": {
                        "code": "offline_control_failed",
                        "message": "platform error",
                        "status_code": 500,
                        "retryable": True,
                    }
                }
            sandbox.fs.upload_file(
                json.dumps(response, separators=(",", ":")).encode("utf-8"),
                response_path,
            )
            handled = True
        return handled

    def adjust(
        self, job: HostedHarnessJob, request: dict[str, Any]
    ) -> HostedHarnessJob:
        """Deliver a user correction to the active ALK authoring process.

        The database record is the durable control-plane copy; the JSONL file is
        the attempt-local inbox consumed by ALK at stage boundaries. Keeping the
        whole inbox in metadata also makes retries and the UI deterministic.
        """
        from simulate.services.harness_build_questions import (
            enforce_build_free_text_gate,
        )

        enforce_build_free_text_gate(job, is_adjust=True)

        terminal_states = {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }
        if job.state in terminal_states:
            raise HostedHarnessError(
                "adjustment_too_late",
                "a completed run cannot be adjusted; start a follow-up run",
                status_code=409,
            )
        if job.current_stage in {
            "connecting_agent",
            "running",
            "grading",
            "uploading_artifacts",
            "cleaning_up",
        }:
            raise HostedHarnessError(
                "adjustment_too_late",
                "scenario authoring has finished; start a follow-up run to change it",
                status_code=409,
            )

        attempt = (
            HostedHarnessAttempt.no_workspace_objects.filter(
                job=job, attempt_number=job.current_attempt_number
            )
            .exclude(provider_ref__isnull=True)
            .first()
        )
        if attempt is None or not attempt.provider_ref:
            raise HostedHarnessError(
                "adjustment_not_ready",
                "the hosted sandbox is not ready for messages yet; retry in a few seconds",
                status_code=409,
                retryable=True,
            )
        if not self.client.supports_adjustments:
            raise HostedHarnessError(
                "adjustment_protocol_unavailable",
                "this run started before live messages were enabled; start a new run to use them",
                status_code=409,
            )
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except SandboxNotFoundError as exc:
            raise HostedHarnessError(
                "adjustment_sandbox_missing",
                "the active hosted sandbox no longer exists",
                status_code=409,
            ) from exc

        instruction = str(request["instruction"]).strip()
        client_request_id = str(request.get("client_request_id") or "") or None
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            payload = dict(locked.payload)
            metadata = dict(payload.get("metadata") or {})
            adjustments = list(metadata.get("adjustments") or [])
            if client_request_id:
                existing = next(
                    (
                        item
                        for item in adjustments
                        if item.get("client_request_id") == client_request_id
                    ),
                    None,
                )
                if existing is not None:
                    return locked

            delta = request.get("scenario_delta") or _scenario_delta(instruction)
            if delta and locked.scenario_count + delta > MAX_SCENARIOS_PER_JOB:
                raise HostedHarnessError(
                    "scenario_limit_exceeded",
                    f"a hosted run can contain at most {MAX_SCENARIOS_PER_JOB} scenarios",
                    status_code=422,
                )
            record = {
                "adjustment_id": str(uuid.uuid4()),
                "client_request_id": client_request_id,
                "instruction": instruction,
                "target_stage": request.get("target_stage")
                or _adjustment_stage(instruction, locked.current_stage),
                "scenario_delta": delta,
                "status": "pending",
                "created_at": timezone.now().isoformat(),
            }
            adjustments.append(record)
            metadata["adjustments"] = adjustments
            payload["metadata"] = metadata
            update_fields = ["payload", "updated_at"]
            if delta:
                locked.scenario_count += delta
                # ``scenario_count`` is duplicated in the durable dispatch document and the
                # indexed job column. Keep them atomic. The live guest updates its own job.json
                # after applying a chat adjustment, which masked this drift on attempt one; a
                # saved rerun rebuilt job.json from the stale payload, sealed only one scenario,
                # then failed platform preallocation because the job column correctly expected
                # two.
                payload["scenario_count"] = locked.scenario_count
                update_fields.append("scenario_count")
            locked.payload = payload
            locked.save(update_fields=update_fields)

            body = "".join(
                json.dumps(item, separators=(",", ":")) + "\n" for item in adjustments
            ).encode("utf-8")
            try:
                sandbox.fs.upload_file(body, _ADJUSTMENTS_PATH)
            except Exception as exc:
                raise HostedHarnessError(
                    "adjustment_delivery_failed",
                    "the message could not be delivered to the hosted run; retry",
                    status_code=503,
                    retryable=True,
                ) from exc
        return locked

    @staticmethod
    def _read_progress_json(
        sandbox, path: str, max_bytes: int = _AUTHORING_DOCUMENT_MAX_BYTES
    ):
        # The guest writes these files, so the read stops at max_bytes.
        try:
            body = read_file_head(
                sandbox, path, max_bytes, timeout=_PROGRESS_FILE_TIMEOUT_SECONDS
            )
            return json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001 - an absent/incomplete stage file is expected
            return None

    @staticmethod
    def _sync_bundle_certify_fill(
        job: HostedHarnessJob,
        attempt: HostedHarnessAttempt,
        sandbox,
        *,
        bundle: Any,
    ) -> bool:
        """Fill the shared bundle cache once validation lands, or renew the single-flight claim."""
        from simulate.services.harness_versioning import assembly as bundle_cache

        if not bundle_cache.wants_fill(job, attempt.attempt_number):
            return False
        if (
            isinstance(bundle, dict)
            and HostedHarnessGateway._read_progress_json(
                sandbox, "/work/runtime-validation.json"
            )
            is not None
        ):
            bundle_cache.fill_bundle(job, attempt, sandbox, bundle)
            job.refresh_from_db(fields=["payload"])
            return True
        bundle_cache.renew_certify_claim(job)
        return False

    @staticmethod
    def _sync_simulation_only_progress(
        job: HostedHarnessJob, attempt: HostedHarnessAttempt, sandbox
    ) -> bool:
        """Minimal poll sync for simulation-only runs with zero authoring file reads.

        Updates live sandbox runtime in Postgres without provider RPCs (full spend and
        usage ledgers are still read unconditionally before sandbox deletion). Only while
        a cache-miss leader still owes a bundle fill (``wants_fill``) does it index the
        assembled suite once and run the shared bundle certify fill/claim renewal path.
        """
        from simulate.services.harness_usage import record_sandbox_runtime
        from simulate.services.harness_versioning import assembly as bundle_cache

        record_sandbox_runtime(attempt)
        if not bundle_cache.wants_fill(job, attempt.attempt_number):
            return False

        changed = False
        # Certifying prunes /work/authoring/scenarios.json in place; index the
        # assembled suite once while this miss is certifying.
        if not HostedHarnessScenario.no_workspace_objects.filter(job=job).exists():
            scenarios = HostedHarnessGateway._read_progress_json(
                sandbox, bundle_cache.SUITE_INDEX_PATH, _SCENARIO_INDEX_MAX_BYTES
            )
            if isinstance(scenarios, list) and scenarios:
                from simulate.services.harness_scenarios import index_scenarios

                try:
                    scenarios_to_index = _index_authoring_scenario_media(
                        job, scenarios, sandbox=sandbox
                    )
                    index_scenarios(job, scenarios_to_index, prune=False)
                    changed = True
                except Exception:  # noqa: BLE001 - indexing must never stop a run
                    logger.exception(
                        "could not index authored scenarios job=%s", job.id
                    )

        bundle = HostedHarnessGateway._read_progress_json(
            sandbox, "/work/bundle/manifest.json"
        )
        if HostedHarnessGateway._sync_bundle_certify_fill(
            job, attempt, sandbox, bundle=bundle
        ):
            changed = True
        return changed

    @staticmethod
    def _sync_authoring_progress(attempt: HostedHarnessAttempt, sandbox) -> bool:
        """Expose safe in-sandbox authoring outputs while the unified command is running."""
        from simulate.services.harness_versioning import assembly as bundle_cache

        job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
        if reviewed_builds.sourced(job):
            # Snapshot-backed builds publish the suite only after the complete bundle is verified.
            return False
        if is_fast_simulation_poll_job(job):
            return HostedHarnessGateway._sync_simulation_only_progress(
                job, attempt, sandbox
            )

        metadata = (job.payload or {}).get("metadata") or {}
        if (
            metadata.get("simulation_only")
            and job.environment_id is not None
            and not bundle_cache.wants_fill(job, attempt.attempt_number)
            and not bundle_cache.certifies_here(job)
            and not metadata.get("provided_bundle")
            and not metadata.get("scenario_extend")
        ):
            changed = _read_harness_usage(attempt, sandbox)
            if metadata.get("adjustments"):
                changed = (
                    HostedHarnessGateway._sync_adjustment_progress(job, sandbox)
                    or changed
                )
            return changed

        def _json(path: str, max_bytes: int = _AUTHORING_DOCUMENT_MAX_BYTES):
            return HostedHarnessGateway._read_progress_json(sandbox, path, max_bytes)

        contract = _json(_AUTHORING_CONTRACT_PATH)
        if (
            isinstance(contract, dict)
            and approved_design_ignored(job, contract)
            and platform_set_failure(attempt) is None
        ):
            # Read now: the sandbox, and what the builder left in it, is deleted next.
            receipt = _seed_receipt(sandbox)
            structlog_logger.warning(
                "hosted_build_approved_design_ignored", job_id=str(job.id), **receipt
            )
            fail_ignored_design(attempt, {**receipt, **_recorded_build_start(attempt)})
            return True

        try:
            stage_line, events_tail = read_event_window(
                sandbox,
                _HARNESS_EVENTS_PATH,
                _HARNESS_EVENTS_TAIL_BYTES,
                _HARNESS_EVENT_MAX_BYTES,
                timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
            )
            event_lines = events_tail.decode("utf-8").splitlines()
        except Exception:  # noqa: BLE001 - no readable event window yet
            stage_line, event_lines = b"", []

        def _activity_events() -> list[dict[str, Any]]:
            events: list[dict[str, Any]] = []
            for line in event_lines[-200:]:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    events.append(
                        {
                            "event_id": item.get("event_id"),
                            "event_type": item.get("type") or item.get("event_type"),
                            "sequence": item.get("sequence"),
                            "payload": item.get("payload") or {},
                        }
                    )
            return events

        def _running_authoring_stage() -> str:
            """The stage the pipeline last started; after a rewind the files alone would say later.

            The whole file is searched, as that event can be older than the tail read
            above; only its one line comes back."""
            try:
                item = json.loads(stage_line) if stage_line else None
            except ValueError:
                return ""
            if not isinstance(item, dict):
                return ""
            return {
                "understand": "understanding_agent",
                "capturing_site": "capturing_site",
                "classifying_site": "classifying_site",
                "compiling_replay": "compiling_replay",
                "environment": "generating_environment",
                "scenarios": "generating_scenarios",
            }.get(str((item.get("payload") or {}).get("stage") or ""), "")

        environment = _json("/work/authoring/environment.json")
        # The current hosted authoring pipeline writes the deterministic environment compiler
        # output under ``environment-bundle``.  Keep reading the legacy flat artifact for cached
        # runs, but do not leave the UI stuck on Generating environment when the V2 plan already
        # exists and scenario authoring has started.
        if not isinstance(environment, dict):
            environment = _json(
                "/work/authoring/environment-bundle/environment-plan.json"
            )
        world_saved = isinstance(_json(_WORLD_SAVED_PATH), dict)
        authored_bundle = _json("/work/authoring/environment-bundle/manifest.json")
        sub_goals = _json("/work/authoring/sub_goals.json")
        call_actors = all_actors(_json("/work/authoring/actors.json"))
        bundle = _json("/work/bundle/manifest.json")
        # Written when the world is sealed, so it appears later than the authoring
        # documents above and only once a store has actually been built.
        build_output = _json("/work/artifacts/build.json")
        source_model = _json("/work/authoring/generic-harness/source-model.json")
        tool_certification = _json(
            "/work/authoring/generic-harness/tool-certification.json"
        )
        # Read on every poll, so a sandbox deleted later still leaves its last known total.
        cli_spend = _json(_AUTHORING_SPEND_PATH, _GUEST_RECORD_MAX_BYTES)
        builder_spend = _json(_BUILDER_SPEND_PATH, _GUEST_RECORD_MAX_BYTES)
        coverage = _json("/work/authoring/coverage.json")
        build_yield = _json("/work/authoring/generic-harness/yield.json")
        invariants = _json("/work/authoring/source-data-invariants.json")
        certified = _json("/work/authoring/generic-harness/certification.json")
        cua_certification = _json(
            "/work/authoring/generic-harness/cua-certification.json"
        )
        url_gym_provenance = url_gym.sync_provenance_from_sandbox(job, _json)
        procedural_coverage = _json(
            "/work/authoring/generic-harness/procedural-coverage.json"
        )
        changed = _read_harness_usage(attempt, sandbox)
        metadata = (job.payload or {}).get("metadata") or {}
        if not metadata.get("simulation_only"):
            changed = (
                _record_harness_spend(
                    job, attempt.attempt_number, cli=cli_spend, builder=builder_spend
                )
                or changed
            )
        from simulate.services.harness_versioning.archives import (
            AUTHORING_KEY_ROOTS,
            own_key,
        )

        # Certifying prunes the suite index; a run reads the suite it was assembled with.
        scenario_index = (
            bundle_cache.SUITE_INDEX_PATH
            if bundle_cache.certifies_here(job)
            else "/work/authoring/scenarios.json"
        )
        scenarios = _json(scenario_index, _SCENARIO_INDEX_MAX_BYTES)
        if HostedHarnessGateway._sync_bundle_certify_fill(
            job, attempt, sandbox, bundle=bundle
        ):
            changed = True
        authoring_complete = (
            isinstance(bundle, dict)
            and isinstance(scenarios, list)
            and len(scenarios) == scenarios_to_build(job, build_yield)
        )

        # Unified hosted execution authors the contract/world/scenarios in the same
        # sandbox that later runs the calls.  Freeze those inputs as soon as Bundle V2
        # has accepted them.  A saved rerun can then rebuild the environment while
        # using the exact same sealed scenario suite instead of asking the model to
        # author a different suite for an already-registered RunTest.
        # A chat "add scenarios" extend re-authors the SAME RunTest up to N+delta, so it must
        # re-freeze even though a key already exists — gated on its one-shot marker.
        # freeze_authoring_archive clears that marker in the same save.
        # A key not written for this job counts as none, so the build freezes its own.
        attempt_number = int(getattr(attempt, "attempt_number", None) or 1)
        frozen_key = own_key(
            job, metadata.get("authoring_object_key"), AUTHORING_KEY_ROOTS
        )
        # Validation writes the source-data invariant review and the certificate after
        # the bundle and the scenarios exist, so a snapshot frozen first lacks them and
        # a later certify-only check refuses it. Freeze again once they change. The build
        # writes rl-serve.json (which scenarios a trainer's sandbox serves) last of all.
        evidence = _late_evidence_digest(
            invariants, certified, _json("/work/authoring/rl-serve.json")
        )
        late_evidence = bool(
            frozen_key
            and job.environment_id is None
            and evidence
            and metadata.get(_FROZEN_EVIDENCE_KEY) != evidence
        )
        # The upload already has an own key, but it is not the certified snapshot.
        # Consume this marker in the same save that freezes/records the certified archive.
        certificate = (
            _json("/work/runtime-validation.json")
            if metadata.get("provided_bundle")
            else None
        )
        provided_bundle_complete = bool(
            metadata.get("provided_bundle")
            and not metadata.get("provided_bundle_recorded")
            and isinstance(bundle, dict)
            and bundle.get("digest") == job.bundle_digest
            and isinstance(certificate, dict)
            and str(certificate.get("status", "")).lower() in {"certified", "passed"}
        )
        resumed_build_freeze = bool(
            frozen_key
            and job.environment_id is None
            and not metadata.get("provided_bundle")
            and (
                metadata.get("resume_point") == "checks"
                or bool(metadata.get(_AUTHORING_UNCERTIFIED_KEY))
            )
        )
        frozen_body: bytes | None = None
        if (
            authoring_complete
            and (
                not frozen_key
                or metadata.get("scenario_extend")
                or provided_bundle_complete
                or late_evidence
                or resumed_build_freeze
            )
            and _freeze_failures(metadata, attempt_number) < FREEZE_FAILURE_LIMIT
        ):
            try:
                packed = sandbox.process.exec(
                    "umask 077; "
                    "[ -f /work/authoring/contract.json ] && "
                    "[ -d /work/authoring/scenarios ] && "
                    + _authoring_archive_command("/tmp/authoring-rerun.tar.gz"),
                )
                if packed.exit_code:
                    raise RuntimeError(str(packed.result or "authoring pack failed"))
                body = read_archive_bytes(
                    sandbox, "/tmp/authoring-rerun.tar.gz", timeout=300
                )
                frozen_body = body
                freeze_authoring_archive(
                    job,
                    body,
                    extending=bool(metadata.get("scenario_extend")),
                    proved_since=getattr(attempt, "created_at", None),
                )
                if evidence:
                    _note_frozen_evidence(job, evidence)
                if (
                    resumed_build_freeze
                    or metadata.get("resume_point") == "checks"
                    or metadata.get(_AUTHORING_UNCERTIFIED_KEY)
                ):
                    _clear_resume_point(job)
                job.refresh_from_db()
                store_build_contract(job, archive=body)
                changed = True
            except Exception:  # noqa: BLE001 - retry on the next poll; do not abort calls
                logger.exception(
                    "could not freeze unified authoring snapshot job=%s attempt=%s",
                    job.id,
                    attempt.id,
                )
                _note_freeze_failure(job, attempt_number)
                job.refresh_from_db()
        indexed_scenarios: list[dict[str, Any]] | None = (
            scenarios if isinstance(scenarios, list) and not scenarios else None
        )
        if isinstance(scenarios, list) and scenarios:
            from simulate.services.harness_scenarios import index_scenarios

            try:
                scenarios_to_index = _index_authoring_scenario_media(
                    job,
                    scenarios,
                    archive_body=frozen_body,
                    sandbox=sandbox,
                )
                with transaction.atomic():
                    index_scenarios(
                        job,
                        scenarios_to_index,
                        prune=authoring_complete
                        or isinstance(invariants, dict)
                        or isinstance(certified, dict),
                    )
                indexed_scenarios = scenarios_to_index
            except Exception:  # noqa: BLE001 - indexing must never stop a run
                logger.exception("could not index authored scenarios job=%s", job.id)
        if isinstance(procedural_coverage, Mapping) and (
            scenarios is None or indexed_scenarios is not None
        ):
            procedural_coverage = _archive_unsolvable_scenarios(
                job, indexed_scenarios, procedural_coverage
            )
        outputs = authoring_stage_outputs(
            contract,
            environment,
            indexed_scenarios,
            bundle if isinstance(bundle, dict) else authored_bundle,
            sub_goals=sub_goals,
            build_output=build_output,
            coverage=coverage,
            call_actors=call_actors,
            build_yield=build_yield,
            source_model=source_model,
            tool_certification=tool_certification,
            cua_certification=cua_certification,
            procedural_coverage=procedural_coverage,
            url_gym_provenance=url_gym_provenance,
        )
        activities = _activity_events()
        if activities:
            outputs.append({"kind": "activity", "events": activities})
        outputs = _postgres_json_safe(outputs)
        stage = "understanding_agent"
        if isinstance(contract, dict):
            stage = "generating_environment"
        if isinstance(environment, dict) or world_saved:
            stage = "generating_scenarios"
        if isinstance(scenarios, list):
            written = len(scenarios) >= (
                scenarios_to_build(job, build_yield) or len(scenarios)
            )
            world_ir = _json("/work/authoring/generic-harness/world-ir.json")
            if certified is not None:
                stage = "validating_scenarios"
            elif invariants is not None or (written and world_ir is not None):
                stage = "validating_environment"
            else:
                stage = "generating_scenarios"
        stage = _running_authoring_stage() or stage
        if stage in {
            "understanding_agent",
            "generating_environment",
            "generating_scenarios",
        }:
            from simulate.services.harness_build_checkpoint import build_checkpoint_of

            resumed_at = str((build_checkpoint_of(job) or {}).get("resume_stage") or "")
            if resumed_at in ("validation", "checks"):
                stage = "validating_environment"
        changed = (
            HostedHarnessGateway._sync_adjustment_progress(job, sandbox) or changed
        )
        if not outputs:
            return changed
        previous_stage = job.current_stage
        previous_outputs = job.stage_outputs
        # Once the guest event channel advances into runtime stages it is authoritative.
        if job.current_stage in {
            "queued",
            "admitted",
            "acquiring_source",
            "understanding_agent",
            "capturing_site",
            "classifying_site",
            "compiling_replay",
            "generating_environment",
            "generating_scenarios",
        }:
            job.current_stage = stage
        # Authoring archives use per-scenario files rather than a top-level
        # scenarios.json.  ``freeze_authoring_archive`` has already materialized
        # that snapshot, so a later heartbeat must enrich the visible stages
        # instead of deleting stages whose source file is not present here.
        merged = {
            item.get("kind"): item
            for item in (job.stage_outputs or [])
            if isinstance(item, dict) and item.get("kind")
        }
        merged.update({item["kind"]: item for item in outputs})
        order = {"contract": 0, "environment": 1, "scenarios": 2}
        job.stage_outputs = sorted(
            merged.values(), key=lambda item: order.get(item.get("kind"), 99)
        )
        # This runs on every poll tick and re-reads the same files, so the common
        # case is that nothing moved. Skip the DB save when nothing changed.
        if job.current_stage != previous_stage or job.stage_outputs != previous_outputs:
            job.content_updated_at = timezone.now()
            job.save(
                update_fields=[
                    "current_stage",
                    "stage_outputs",
                    "content_updated_at",
                    "updated_at",
                ]
            )
            changed = True
        return changed

    @staticmethod
    def _sync_adjustment_progress(job: HostedHarnessJob, sandbox) -> bool:
        try:
            raw = read_file_head(
                sandbox,
                _ADJUSTMENT_STATUS_PATH,
                _AUTHORING_DOCUMENT_MAX_BYTES,
                timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
            ).decode("utf-8")
        except Exception:  # noqa: BLE001 - status file does not exist before first boundary
            return False
        statuses: dict[str, dict[str, Any]] = {}
        for line in raw.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("adjustment_id"):
                statuses[str(value["adjustment_id"])] = value
        if not statuses:
            return False
        # Merge into the locked row's list: an adjustment appended meanwhile must survive.
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            payload = dict(locked.payload)
            metadata = dict(payload.get("metadata") or {})
            adjustments = list(metadata.get("adjustments") or [])
            merged = [
                {**item, **statuses.get(str(item.get("adjustment_id")), {})}
                for item in adjustments
            ]
            if merged == adjustments:
                return False
            metadata["adjustments"] = merged
            payload["metadata"] = metadata
            locked.payload = payload
            locked.save(update_fields=["payload", "updated_at"])
        job.payload = locked.payload
        job.updated_at = locked.updated_at
        return True

    def recover_offline_delivery_chunk(
        self,
        attempt: HostedHarnessAttempt,
        *,
        heartbeat: Callable[[dict[str, Any]], None] | None = None,
        max_entries: int | None = _OFFLINE_RECOVERY_CHUNK_ENTRIES,
        stop_event: threading.Event | None = None,
    ) -> tuple[bool, bool]:
        """Replay up to ``max_entries`` remaining entries from the offline spool.

        Returns ``(completed, has_more)`` where ``completed`` means the manifest
        was acknowledged (or was already acknowledged), and ``has_more`` means a
        chunk or cancellation boundary paused replay with additional entries left.
        """
        attempt.refresh_from_db()
        if attempt.terminal_event_received and attempt.manifest_acked:
            return True, False
        if not attempt.provider_ref:
            return False, False
        cursor = _load_offline_spool_cursor(attempt)
        if cursor.get("completed"):
            return bool(attempt.manifest_acked), False
        state: dict[str, Any] = {"truncated": False}
        finished = self._recover_offline_delivery(
            attempt,
            heartbeat=heartbeat,
            max_entries=max_entries,
            stop_event=stop_event,
            replay_state=state,
        )
        if finished:
            return True, False
        return False, bool(state.get("truncated"))

    def _recover_offline_delivery(
        self,
        attempt: HostedHarnessAttempt,
        *,
        within: float | None = None,
        heartbeat: Callable[[dict[str, Any]], None] | None = None,
        max_entries: int | None = None,
        stop_event: threading.Event | None = None,
        replay_state: dict[str, Any] | None = None,
    ) -> bool:
        """Replay the guest's durable outbound mirror through normal ingestion.

        Some Daytona organizations enforce their own outbound allow-list and reject a
        per-sandbox callback allow-list.  Provider/model traffic may still work while the guest
        cannot POST results to the platform.  Because the control plane owns the sandbox, recover
        the signed, redacted wire records before cleanup instead of converting a completed run
        into ``evidence_undeliverable``.

        ``within`` bounds recovery by that many seconds (a Stop's seal window): the
        sandbox lookup, the tar exec and the download each get a timeout of at most
        what is left, and a provider call or a downloaded chunk with under a second
        left raises ``TimeoutError``. A stall between chunks also ends at the
        window's end. Replay then stops before the next spool entry
        once the window has passed and returns ``False``; an ingestion already
        started runs to its end.
        """

        stop_at = None if within is None else time.monotonic() + within

        def bounded(cap: int) -> int:
            if stop_at is None:
                return cap
            left = int(stop_at - time.monotonic())
            if left < 1:
                raise TimeoutError("offline delivery recovery window ended")
            return min(cap, left)

        def stopped() -> bool:
            return stop_event is not None and stop_event.is_set()

        def beat(phase: str, **details: Any) -> None:
            if heartbeat is not None:
                heartbeat({"phase": phase, **details})

        if stopped():
            if replay_state is not None:
                replay_state["truncated"] = True
            return False

        sandbox = self.client.get(
            str(attempt.provider_ref),
            request_timeout=bounded(_PROVIDER_POLL_TIMEOUT_SECONDS),
        )
        beat("pack")
        prior_cursor = _load_offline_spool_cursor(attempt)
        pack_command = (
            "umask 077; test -s /tmp/offline-outbound.tar.gz || "
            "(test -d /work/outbound-spool && "
            "tar -czf /tmp/offline-outbound.tar.gz -C /work outbound-spool)"
            if _cursor_has_progress(prior_cursor)
            else "umask 077; test -d /work/outbound-spool && "
            "tar -czf /tmp/offline-outbound.tar.gz -C /work outbound-spool"
        )
        packed = sandbox.process.exec(
            pack_command,
            timeout=bounded(120),
        )
        if packed.exit_code:
            return False
        max_bytes = int(attempt.job.max_artifact_bytes * 1.1) + 16 * 1024 * 1024
        # Recordings can make the spool many GiB: keep it on disk, never in worker memory.
        # Inflate while downloading so replay can read members in any order; every backward
        # seek in a gzip stream would re-inflate it from the first byte.
        with tempfile.TemporaryFile() as tar:
            chunks = sandbox.fs.download_file_stream(
                "/tmp/offline-outbound.tar.gz", bounded(180)
            )
            if stop_at is not None:
                chunks = _chunks_until(chunks, stop_at)
            inflater = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)
            received = 0
            inflated = 0
            last_beat_bytes = 0
            try:
                for chunk in chunks:
                    if stopped():
                        if replay_state is not None:
                            replay_state["truncated"] = True
                        return False
                    bounded(1)  # A stream still running past the window stops here.
                    received += len(chunk)
                    if received - last_beat_bytes >= 1024 * 1024:
                        beat("download", received=received)
                        last_beat_bytes = received
                    if received > max_bytes:
                        raise HostedHarnessError(
                            "offline_delivery_too_large",
                            "offline outbound archive exceeds the job artifact budget",
                            status_code=413,
                            retryable=False,
                        )
                    while chunk:
                        block = inflater.decompress(chunk, 1024 * 1024)
                        chunk = inflater.unconsumed_tail
                        if inflater.unused_data:
                            # `tar -czf` writes one gzip member; anything after it would
                            # be dropped from replay and pile up in memory.
                            raise ValueError(
                                "offline outbound archive has data after its gzip stream"
                            )
                        inflated += len(block)
                        if inflated > max_bytes:
                            raise HostedHarnessError(
                                "offline_delivery_too_large",
                                "inflated offline outbound archive exceeds the job artifact budget",
                                status_code=413,
                                retryable=False,
                            )
                        tar.write(block)
            finally:
                close = getattr(chunks, "close", None)
                if close is not None:
                    close()
            if not inflater.eof:
                raise EOFError("offline outbound archive is truncated")
            tar.seek(0)
            with tarfile.open(fileobj=tar, mode="r:") as archive:
                return self._replay_offline_spool(
                    attempt,
                    archive,
                    max_bytes,
                    stop_at=stop_at,
                    heartbeat=heartbeat,
                    max_entries=max_entries,
                    stop_event=stop_event,
                    replay_state=replay_state,
                )

    def _replay_offline_spool(
        self,
        attempt: HostedHarnessAttempt,
        archive: tarfile.TarFile,
        max_bytes: int,
        *,
        stop_at: float | None = None,
        heartbeat: Callable[[dict[str, Any]], None] | None = None,
        max_entries: int | None = None,
        stop_event: threading.Event | None = None,
        replay_state: dict[str, Any] | None = None,
    ) -> bool:
        """Ingest the spool's artifacts, events, receipts and manifest, in that order.

        Progress is recorded per attempt in ``sandbox_runtime["offline_spool_cursor"]``
        so retries or chunked invocations skip entries already replayed. With
        ``stop_at``, ``max_entries`` or ``stop_event``, no further entry starts once
        the boundary is reached: what was replayed stays persisted and this returns
        ``False``.
        """
        from simulate.services.hosted_harness_ingestion import (
            ingest_artifact,
            ingest_event_batch,
            ingest_manifest,
            ingest_result_receipt,
        )

        members: dict[str, tarfile.TarInfo] = {}
        expanded = 0
        for member in archive.getmembers():
            path = Path(member.name)
            if (
                not member.isfile()
                or path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or path.parts[0] != "outbound-spool"
            ):
                continue
            expanded += member.size
            if expanded > max_bytes:
                raise HostedHarnessError(
                    "offline_delivery_too_large",
                    "expanded offline outbound archive exceeds the job artifact budget",
                    status_code=413,
                    retryable=False,
                )
            members[path.as_posix()] = member

        def read(name: str) -> bytes:
            stream = archive.extractfile(members[name])
            return stream.read() if stream is not None else b""

        def json_file(name: str) -> dict[str, Any]:
            value = json.loads(read(name).decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError(f"{name} must contain an object")
            return value

        def window_ended(entry: str) -> bool:
            if stop_at is None or time.monotonic() < stop_at:
                return False
            # The end state is decided from the persisted results: a receipt not
            # replayed leaves its result missing, and the Run canceled, only if that
            # result did not already arrive live. Cutting only the manifest leaves no
            # result missing, so the Run stays completed when every result is in.
            logger.warning(
                "hosted offline replay stopped at its window attempt=%s before=%s",
                attempt.id,
                entry,
            )
            return True

        cursor = _load_offline_spool_cursor(attempt)
        processed = 0
        since_flush = 0
        cursor_dirty = False

        def should_pause(entry: str) -> bool:
            if stop_event is not None and stop_event.is_set():
                if replay_state is not None:
                    replay_state["truncated"] = True
                logger.info(
                    "hosted offline replay paused on stop request attempt=%s before=%s",
                    attempt.id,
                    entry,
                )
                return True
            if window_ended(entry):
                return True
            if max_entries is not None and processed >= max_entries:
                if replay_state is not None:
                    replay_state["truncated"] = True
                return True
            return False

        def mark_progress(phase: str, **details: Any) -> None:
            nonlocal processed, since_flush, cursor_dirty
            processed += 1
            since_flush += 1
            cursor_dirty = True
            if heartbeat is not None:
                heartbeat({"phase": phase, "processed": processed, **details})
            if since_flush >= _OFFLINE_CURSOR_FLUSH_INTERVAL:
                _save_offline_spool_cursor(attempt, cursor)
                since_flush = 0
                cursor_dirty = False

        try:
            artifact_prefix = "outbound-spool/artifacts/"
            recovered_by_scenario: dict[str, list[str]] = {}
            last_artifact = cursor.get("last_artifact")
            for name in sorted(members):
                if not name.startswith(artifact_prefix) or not name.endswith(".json"):
                    continue
                metadata = json_file(name)
                digest = str(metadata["digest"])
                recovered_by_scenario.setdefault(
                    metadata.get("scenario_key"), []
                ).append(digest)
                if last_artifact is not None and name <= last_artifact:
                    continue
                if should_pause(name):
                    return False
                ingest_artifact(
                    attempt,
                    digest=digest,
                    kind=str(metadata["kind"]),
                    size=int(metadata["size"]),
                    content_type=str(metadata["content_type"]),
                    scenario_key=metadata.get("scenario_key"),
                    stream=archive.extractfile(
                        members[f"{artifact_prefix}{digest}.bin"]
                    ),
                )
                cursor["last_artifact"] = name
                mark_progress("artifacts", entry=name)

            events_name = "outbound-spool/events.spool.jsonl"
            events_offset = int(cursor.get("events_offset") or 0)
            if (
                events_name in members
                and events_offset == 0
                and window_ended(events_name)
            ):
                return False
            events_body = read(events_name) if events_name in members else b""
            events = [
                json.loads(line)
                for line in events_body.decode("utf-8").splitlines()
                if line.strip()
            ]
            for offset in range(events_offset, len(events), 100):
                if should_pause(f"{events_name}@{offset}"):
                    return False
                event_slice = events[offset : offset + 100]
                if "live_delivery" in inspect.signature(ingest_event_batch).parameters:
                    ingest_event_batch(attempt, event_slice, live_delivery=False)
                else:
                    ingest_event_batch(attempt, event_slice)
                cursor["events_offset"] = min(offset + 100, len(events))
                mark_progress("events", offset=cursor["events_offset"])

            receipt_prefix = "outbound-spool/receipts/"
            receipts = [
                name
                for name in sorted(members)
                if name.startswith(receipt_prefix) and name.endswith(".json")
            ]
            last_receipt = cursor.get("last_receipt")
            for name in receipts:
                if last_receipt is not None and name <= last_receipt:
                    continue
                if should_pause(name):
                    return False
                receipt = json_file(name)
                ingest_result_receipt(
                    attempt,
                    receipt,
                    digest_body=receipt,
                    recovered_artifact_ids=recovered_by_scenario.get(
                        receipt.get("scenario_key"), []
                    ),
                    replay_usage=False,
                    repair_existing=False,
                )
                cursor["last_receipt"] = name
                mark_progress("receipts", entry=name)

            manifest_name = "outbound-spool/manifest.json"
            if manifest_name not in members:
                return False
            if should_pause(manifest_name):
                return False
            manifest = json_file(manifest_name)
            ingest_manifest(attempt, manifest, digest_body=manifest)
            cursor["completed"] = True
            mark_progress("manifest", entry=manifest_name)
            logger.info(
                "recovered offline hosted delivery attempt=%s events=%s receipts=%s artifacts=%s",
                attempt.id,
                len(events),
                len(receipts),
                sum(
                    name.startswith(artifact_prefix) and name.endswith(".json")
                    for name in members
                ),
            )
            return True
        finally:
            if cursor_dirty:
                _save_offline_spool_cursor(attempt, cursor)

    @staticmethod
    def _check_stale_cancel(
        job: HostedHarnessJob, attempt_id: uuid.UUID | str
    ) -> tuple[HostedHarnessJob, bool]:
        fresh_job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
        target_attempt = HostedHarnessAttempt.no_workspace_objects.filter(
            id=attempt_id, job_id=fresh_job.id
        ).first()
        stale = target_attempt is not None and (
            target_attempt.attempt_number < fresh_job.current_attempt_number
            or (
                target_attempt.cleanup_verified_at is not None
                and fresh_job.cancel_requested_at is None
                and fresh_job.state not in _ENDED_JOB_STATES
            )
        )
        return fresh_job, stale

    def cancel(
        self,
        job: HostedHarnessJob,
        *,
        reason: str,
        await_seal: bool = False,
        attempt_id: uuid.UUID | str | None = None,
    ) -> HostedHarnessJob:
        """Stop the job and remove its sandbox; `await_seal` (the cancel activity only, never a request) first waits,
        bounded, for the guest to seal the call in flight."""
        from simulate.services.harness_cancel import (
            Confirmation,
            confirm_cancel,
            record_confirmation,
            stop_pending,
        )
        from simulate.services.harness_versioning import assembly as bundle_cache

        if attempt_id is not None:
            job, stale = self._check_stale_cancel(job, attempt_id)
            if stale:
                return job
        job, hang_up_failed = self._cancel(job, reason=reason, await_seal=await_seal)
        if job.state in _ENDED_JOB_STATES:
            _release_remote_browser_semaphore_best_effort(job)
        bundle_cache.release_certify_claim_best_effort(job)
        if not hang_up_failed:
            confirm_cancel(job)
        elif stop_pending(job):
            # The phone rooms may still be open: the stop is not confirmed as ended.
            # Record CLEANUP_FAILED and queue a background hang-up retry so a Stop
            # during RETRY_WAIT (or any post-cleanup stop) retries the hang-up.
            record_confirmation(job.id, Confirmation.CLEANUP_FAILED)
            from simulate.tasks.hosted_harness_cancel import (
                schedule_phone_hangup_retry,
            )

            schedule_phone_hangup_retry(str(job.id))
        return job

    def _cancel(
        self,
        job: HostedHarnessJob,
        *,
        reason: str,
        await_seal: bool = False,
    ) -> tuple[HostedHarnessJob, bool]:
        """Stop the job; also say whether a best-effort phone hang-up failed."""
        from simulate.services.phone_telephony import cleanup_hosted_phone_rooms

        # Read the job's active stage before request_cancellation overwrites it to
        # cleaning_up so any partial checkpoint records where the build actually stopped.
        pre_cancel_stage = (
            job.current_stage
            if job.current_stage
            not in (
                "",
                HostedHarnessJob.State.CLEANING_UP,
                HostedHarnessJob.State.CANCELED,
            )
            else None
        )
        job = request_cancellation(job, reason)
        attempt = HostedHarnessAttempt.no_workspace_objects.filter(
            job=job, attempt_number=job.current_attempt_number
        ).first()

        # Where no sandbox is left to hold the stop open, the job is settled first and
        # the phone rooms are closed best effort after, so a failing hangup can never
        # leave the job stuck in cleaning_up. A failed hangup is reported back, so the
        # stop is recorded as a failed cleanup, not as ended.
        def hang_up_best_effort() -> bool:
            try:
                cleanup_hosted_phone_rooms(job)
            except Exception:
                logger.exception(
                    "hosted phone cleanup failed after stop job=%s", job.id
                )
                return True
            return False

        if attempt is not None and attempt.cleanup_verified_at is not None:
            # Sandbox absence does not prove the phone call or the job ended. A Stop
            # during retry backoff lands here, with the last attempt already cleaned.
            if job.state not in _ENDED_JOB_STATES:
                job = record_cleanup(
                    attempt.id,
                    provider_ref=attempt.provider_ref or "",
                    verified_absent=True,
                )
            return job, hang_up_best_effort()
        if attempt is None or not attempt.provider_ref:
            if attempt is None and job.state in _ENDED_JOB_STATES:
                return job, hang_up_best_effort()
            if attempt is not None:
                self._mark_attempt_canceled(attempt, reason, clear_failure=True)
                forget_attempt_redaction_values(attempt.id)
                settled = record_cleanup(
                    attempt.id,
                    provider_ref="",
                    verified_absent=True,
                    details={
                        # No `client` when no sandbox provider is configured: a stop needs none here.
                        "provider": getattr(getattr(self, "client", None), "name", ""),
                        "sandbox_created": False,
                    },
                )
                return settled, hang_up_best_effort()
            job.state = HostedHarnessJob.State.CANCELED
            job.current_stage = HostedHarnessJob.State.CANCELED
            job.terminal_at = timezone.now()
            job.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "terminal_at",
                    "updated_at",
                    *finish_deferred_delete(job),
                ]
            )
            from simulate.services.hosted_harness_key_retirement import (
                schedule_job_sandbox_key_retirement,
            )

            schedule_job_sandbox_key_retirement(job.id)
            if job.test_execution_id:
                TestExecution.no_workspace_objects.filter(
                    id=job.test_execution_id
                ).update(
                    status=TestExecution.ExecutionStatus.CANCELLED,
                    completed_at=job.terminal_at,
                )
                CallExecution.no_workspace_objects.filter(
                    test_execution_id=job.test_execution_id,
                    status__in=(
                        CallExecution.CallStatus.PENDING,
                        CallExecution.CallStatus.REGISTERED,
                        CallExecution.CallStatus.ONGOING,
                    ),
                ).update(
                    status=CallExecution.CallStatus.CANCELLED,
                    completed_at=job.terminal_at,
                )
            from simulate.services.harness_versioning.validation import on_terminal

            on_terminal(job)
            return job, hang_up_best_effort()

        if self._provider_error is not None:
            raise self._provider_error
        # Hang up the PSTN leg before any provider call. Reconnecting to or
        # deleting a remote sandbox can take tens of seconds, while Stop must
        # disconnect the caller promptly. This pass is best effort because the
        # verified post-delete pass below also closes any room recreated during
        # the shutdown race.
        try:
            cleanup_hosted_phone_rooms(job)
        except Exception:
            logger.exception(
                "hosted phone pre-delete cleanup failed attempt=%s",
                attempt.id,
            )
        try:
            sandbox = self.client.get(str(attempt.provider_ref))
        except SandboxNotFoundError:
            # Sandbox deletion and SIP hangup are separate provider boundaries.
            # A missing sandbox therefore does not prove that the call ended.
            cleanup_hosted_phone_rooms(job)
            self._mark_attempt_canceled(attempt, reason, clear_failure=False)
            forget_attempt_redaction_values(attempt.id)
            return (
                record_cleanup(
                    attempt.id,
                    provider_ref=str(attempt.provider_ref),
                    verified_absent=True,
                    details={"provider": self.client.name, "already_absent": True},
                ),
                False,
            )
        from simulate.constants.hosted_harness import USER_CANCELED

        capture_stop_checkpoint = (
            reason == USER_CANCELED
            and job.environment_id is None
            and not ((job.payload or {}).get("metadata") or {}).get(
                "authoring_object_key"
            )
        )
        try:
            try:
                sandbox.fs.upload_file(
                    json.dumps({"reason": reason}, separators=(",", ":")).encode(),
                    "/run/futureagi/cancel.json",
                )
                # Signal the guest BEFORE tarring `/work/authoring` so the builder stops
                # writing before we snapshot its artifacts. The bracketed first character
                # matches the guest process without terminating this shell itself.
                signal_command = (
                    "pkill -TERM -f '[f]i.alk.harness.hosted_entrypoint' || true; "
                    "pkill -TERM -f '[f]i.alk.harness.hosted_authoring_entrypoint' || true; "
                    "pkill -TERM -f '[f]i.alk.harness.bundle_author_v2' || true; "
                    "sleep 1"
                    if capture_stop_checkpoint
                    else "pkill -TERM -f '[f]i.alk.harness.hosted_entrypoint' || true"
                )
                sandbox.process.exec(
                    signal_command,
                    timeout=_CANCEL_SIGNAL_TIMEOUT_SECONDS,
                )
            except Exception:  # noqa: BLE001 - guest signaling is best effort
                logger.exception(
                    "hosted guest cancellation signal failed attempt=%s",
                    attempt.id,
                )
        finally:
            # Guest signaling is best effort. Provider deletion is the cleanup
            # contract and must still run when the guest control channel is gone.
            self._mark_attempt_canceled(attempt, reason, clear_failure=True)

        # Off the request path only: the guest seals the call in flight with what it
        # kept, then deletes its provider clones and exits, before its sandbox goes.
        # Both waits share one window from the first SIGTERM, which a retry continues.
        if await_seal:
            signaled = time.monotonic() - self._since_cancel_signal(attempt)
            window_ends = signaled + _GUEST_SHUTDOWN_WINDOW_SECONDS
            self._await_guest_seal(
                attempt, deadline=min(window_ends, signaled + _cancel_seal_seconds())
            )
            self._await_guest_exit(attempt, sandbox, window_ends)
        # On user-initiated stop of a first build, capture any completed steps after the
        # guest has been signaled/sealed and before deleting the sandbox so a subsequent
        # retry can resume from where it stopped.
        if capture_stop_checkpoint:
            try:
                from simulate.services.harness_build_checkpoint import (
                    _CANCEL_DOWNLOAD_TIMEOUT_SECONDS,
                    _CANCEL_PACK_TIMEOUT_SECONDS,
                    pack_sandbox_checkpoint,
                    save_partial_failure_checkpoint,
                )

                checkpoint_bytes = pack_sandbox_checkpoint(
                    sandbox,
                    attempt,
                    pack_timeout=_CANCEL_PACK_TIMEOUT_SECONDS,
                    download_timeout=_CANCEL_DOWNLOAD_TIMEOUT_SECONDS,
                )
                if checkpoint_bytes is not None:
                    save_partial_failure_checkpoint(
                        job,
                        checkpoint_bytes,
                        failed_stage=pre_cancel_stage,
                        attempt_number=attempt.attempt_number,
                        reason="canceled",
                    )
            except Exception:  # noqa: BLE001 - best-effort snapshot must not block stop
                logger.warning(
                    "hosted cancel partial checkpoint failed attempt=%s",
                    attempt.id,
                    exc_info=True,
                )
        deleted = self._delete_and_record(
            attempt,
            # Re-run after sandbox termination to close the create/delete race. Do
            # not record cleanup complete until room absence is independently
            # verified. A transient failure is retried through SandboxNotFound.
            after_provider_cleanup=lambda: cleanup_hosted_phone_rooms(job),
        )
        return deleted, False

    @staticmethod
    def _mark_attempt_canceled(
        attempt: HostedHarnessAttempt, reason: str, *, clear_failure: bool
    ) -> None:
        """Record a Stop on an unfinished attempt. One that already reached a
        terminal stage keeps its ending, so COMPLETED and FAILED jobs preserve
        their state and failure diagnostics."""
        if attempt.terminal_stage in {"completed", "failed"}:
            return
        attempt.terminal_stage = "canceled"
        attempt.terminal_reason = reason
        fields = ["terminal_stage", "terminal_reason", "updated_at"]
        if clear_failure:
            attempt.terminal_failure = None
            fields.append("terminal_failure")
        attempt.save(update_fields=fields)

    def _since_cancel_signal(self, attempt: HostedHarnessAttempt) -> float:
        """Seconds since a stop first signaled this attempt's guest: 0 for the first
        signal, which is kept, and for any signal when the cache cannot keep it (a
        retry then gets a whole window again). Never raises."""
        key = f"hosted-cancel-signaled:{attempt.id}"
        now = _wall_clock()
        try:
            if cache.add(key, now, timeout=3600):
                return 0.0
            first = cache.get(key)
        except Exception:  # noqa: BLE001 - any cache backend's failure; the stop still gets its window
            logger.warning(
                "hosted_cancel_signal_time_unavailable attempt=%s", attempt.id
            )
            return 0.0
        try:
            since = now - float(first)
        except (TypeError, ValueError):
            return 0.0
        return min(max(0.0, since), float(_GUEST_SHUTDOWN_WINDOW_SECONDS))

    def _await_guest_exit(
        self, attempt: HostedHarnessAttempt, sandbox: Any, deadline: float
    ) -> None:
        """Wait until the guest's entrypoint command has exited, or until ``deadline``
        (time.monotonic()). Never raises.

        No call in flight, a receipt, the canceled event or the "canceled" stage the
        stop writes itself proves nothing here: the guest deletes its provider clones
        apart from its calls, and may still be deleting them after its terminal event
        (also after a completed one), until it exits."""
        command_id = ""

        def poll_timeout() -> int:
            # Each provider call gets at most what is left of the window.
            left = deadline - time.monotonic()
            return max(1, min(_PROVIDER_POLL_TIMEOUT_SECONDS, int(left)))

        try:
            while time.monotonic() < deadline:
                if not command_id:
                    try:
                        command_id = entrypoint_command_id(sandbox, poll_timeout())
                    except SandboxNotFoundError:
                        raise
                    except Exception:  # noqa: BLE001 - not known yet: asked again on the next poll
                        command_id = ""
                    if (
                        not command_id
                        and time.monotonic() < deadline
                        and _sandbox_has_file(
                            sandbox, _ENTRYPOINT_COMMAND_ID_FILE, poll_timeout()
                        )
                        is False
                    ):
                        return  # The guest was never started: nothing to wait for.
                if (
                    command_id
                    and time.monotonic() < deadline
                    and _command_ended(sandbox, command_id, poll_timeout())
                ):
                    return
                left = deadline - time.monotonic()
                if left > 0:
                    time.sleep(min(_CANCEL_SEAL_POLL_SECONDS, left))
            logger.warning("hosted_cancel_guest_exit_timeout attempt=%s", attempt.id)
        except SandboxNotFoundError:
            return  # The sandbox, or the guest's command in it, is already gone.
        except Exception:
            logger.exception("hosted cancel exit wait failed attempt=%s", attempt.id)

    def _await_guest_seal(
        self, attempt: HostedHarnessAttempt, *, deadline: float | None = None
    ) -> None:
        """Wait, bounded, until every call of this job still in flight has its receipt or the attempt's terminal
        event arrived, or until ``deadline`` (time.monotonic(); by default the seal's
        configured seconds from now). Never raises.

        A guest that completed is waited on until every result it sent is in, its
        offline spool replayed first in the same window."""

        def in_flight() -> bool:
            # Pending too: a call under way may read pending until its "scenario started" event arrives with the receipt.
            sealed = current_run_receipts(attempt.job).filter(
                execution_id=OuterRef("pk")
            )
            return HostedHarnessExecution.objects.filter(
                ~Exists(sealed),
                job_id=attempt.job_id,
                call_execution__status__in=(
                    CallExecution.CallStatus.PENDING,
                    CallExecution.CallStatus.ONGOING,
                ),
            ).exists()

        # A guest that already reported completed (a Stop during its teardown) is
        # waited on for the results it sent, not for its ending: the Run then ends
        # COMPLETED only with every result in (see record_cleanup).
        completed = attempt.terminal_stage == "completed"

        def results_missing() -> bool:
            return bool(
                executions_without_result(
                    attempt.job,
                    attempt.attempt_number,
                    platform_receipts_settle=True,
                )
            )

        try:
            if not (results_missing() if completed else in_flight()):
                return
            if deadline is None:
                deadline = time.monotonic() + _cancel_seal_seconds()
            if completed:
                self._recover_spool_on_stop(attempt, deadline)
            while time.monotonic() < deadline:
                if completed:
                    if not results_missing():
                        return
                    time.sleep(_CANCEL_SEAL_POLL_SECONDS)
                    continue
                attempt.refresh_from_db(fields=["terminal_event_received"])
                # Not `terminal_stage`: cancel itself sets it to "canceled" before this wait.
                if attempt.terminal_event_received or not in_flight():
                    return
                time.sleep(_CANCEL_SEAL_POLL_SECONDS)
            if completed and not results_missing():
                return  # The spool recovery spent the window but left nothing missing.
            logger.warning("hosted_cancel_seal_timeout attempt=%s", attempt.id)
        except Exception:
            logger.exception("hosted cancel seal wait failed attempt=%s", attempt.id)

    def _recover_spool_on_stop(
        self, attempt: HostedHarnessAttempt, deadline: float
    ) -> None:
        """Replay a completed guest's offline spool before its sandbox is deleted,
        bounded by the seal window ending at ``deadline`` as
        ``_recover_offline_delivery`` describes for ``within``. Never raises.

        A Stop signals the guest before this wait, so results it kept only in the
        spool would otherwise go with the sandbox and the Run would end canceled."""
        window = deadline - time.monotonic()
        if window < 1:
            return
        try:
            self._recover_offline_delivery(attempt, within=window)
        except Exception as error:  # noqa: BLE001 - the live wait below still runs
            # The error type only, no message or traceback: a provider or ingestion
            # error can carry a URL, a token or the guest's data.
            logger.warning(
                "hosted stop spool recovery failed attempt=%s provider_ref=%s error=%s",
                attempt.id,
                attempt.provider_ref,
                type(error).__name__,
            )

    def _should_retry(self, attempt: HostedHarnessAttempt, domain: str) -> bool:
        # An infrastructure/connectivity failure is worth a fresh attempt while
        # the domain is retryable and the whole-job attempt budget remains
        # (spine §0.6 + §1 `retry`). Exit 3 (superseded) never reaches here; exit 0
        # does only when the platform lost results the guest produced.
        retry = attempt.job.payload.get("retry", {})
        cycle_start = int(
            (attempt.job.payload.get("metadata") or {}).get("attempt_cycle_start") or 1
        )
        attempts_in_cycle = attempt.attempt_number - cycle_start + 1
        return domain in retry.get(
            "retryable_domains", []
        ) and attempts_in_cycle < retry.get("max_infrastructure_attempts", 1)

    def _keep_delivered_results(
        self,
        attempt: HostedHarnessAttempt,
        *,
        loss: dict[str, Any] | None = None,
        over_guest_ending: bool = False,
    ) -> bool:
        """Keep the Run of an attempt whose every call delivered its result, whatever
        ended the guest, and say whether it did (`keep_delivered_attempt`). The results are
        what the run page and a check run read.

        Decided under the attempt's lock from a fresh read, as a guest's ending or a last
        result can land while the provider is asked about the sandbox. When the Run is
        not kept, ``loss`` is recorded as the attempt's failure, over an ending the guest
        sent only with ``over_guest_ending``. ``attempt`` is left holding what was read
        and written.
        """
        with transaction.atomic():
            current = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .select_related("job")
                .get(id=attempt.id)
            )
            kept = executions_without_result(
                current.job, current.attempt_number
            ) == [] and keep_delivered_attempt(current)
            if (
                not kept
                and loss is not None
                and (over_guest_ending or not current.terminal_event_received)
            ):
                fail_lost_attempt(current, loss)
                verdict, attr_fields = _apply_failure_attribution(
                    current,
                    exit_code=None,
                    platform_cause=str(loss.get("code") or "") or None,
                )
                current.save(
                    update_fields=[
                        "terminal_stage",
                        "terminal_failure",
                        "state",
                        "updated_at",
                        *attr_fields,
                    ]
                )
                _emit_attribution_side_effects(current, verdict, exit_code=None)
        for name in _ATTEMPT_ENDING_FIELDS:
            setattr(attempt, name, getattr(current, name))
        return kept

    def _finish_seed_dispatch(
        self, attempt: HostedHarnessAttempt, job: HostedHarnessJob
    ) -> None:
        """Decide the dispatch a seeded build's launch left pending, as the launch would
        have, from one pass over the sandbox. While nothing decides it, it waits until
        the hold's end and then times out; a pass that could not tell whether a file is
        there decides nothing, until the hold's end and the grace after it have passed,
        when it times out too. A build request still owed is sent again, and taken as
        sent when the conversation already holds it: see _send_owed_build. A request
        that cannot be put into the conversation fails the attempt, for the poll to
        end. A read that fails is asked again on the next poll, until the hold's end
        and the grace have passed: then the wait times out without the sandbox, as it
        does while the build command is not found. An attempt still provisioning is
        marked running first, as its launch would have been: this poll found the build
        command running. One that is no longer provisioning by then is left to its own
        end."""
        pending = _pending_dispatch(attempt) or {}
        endpoint_base_url = str(pending.get("endpoint_base_url") or "")
        if (
            attempt.state == HostedHarnessAttempt.State.PROVISIONING
            and not _mark_running_once_submitted(
                attempt, hold=pending.get("state") == _DISPATCH_WAITING
            )
        ):
            return
        if pending.get("state") == _DISPATCH_ASK_OWED:
            _send_owed_build(job, attempt, endpoint_base_url, fail_unsent=True)
            return
        if pending.get("state") != _DISPATCH_WAITING:
            return
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            # The saved id, or the one found in the session while the launch's
            # acknowledgement still reads "pending".
            command_id = self._entrypoint_command_id(attempt, sandbox)
        except Exception:  # noqa: BLE001 - asked again on the next poll until the limit
            self._end_seed_wait_unseen(attempt, job)
            return
        if command_id is None:
            # Not found yet: asked again on the next poll, until the limit.
            self._end_seed_wait_unseen(attempt, job)
            return
        wait, receipt = _await_seed_accepted(
            sandbox,
            command_id,
            deadline=time.monotonic() + _PROVIDER_POLL_TIMEOUT_SECONDS,
            job_id=job.id,
            once=True,
        )
        unknown = wait == _SEED_UNKNOWN
        if unknown and _seed_wait_limit_passed(attempt):
            wait = _SEED_TIMED_OUT
        elif unknown or (wait == _SEED_TIMED_OUT and chat_held(attempt)):
            if receipt is not None:
                # Kept for the poll that times the wait out, which may not read it.
                _keep_unreadable_receipt(attempt, receipt)
            return
        _settle_seed_wait(
            job,
            attempt,
            sandbox,
            job.payload or {},
            wait,
            receipt,
            endpoint_base_url,
            # An unreadable receipt is named by itself, not as a probe unknown.
            probe_unknown=unknown and receipt is None,
            fail_unsent=True,
        )

    @staticmethod
    def _end_seed_wait_unseen(
        attempt: HostedHarnessAttempt, job: HostedHarnessJob
    ) -> None:
        """Time out a seeded build's dispatch still waiting once the hold's end and the
        grace after it have passed, without the sandbox: for a poll that could not look
        up the sandbox or the build command's id, so that the wait still ends at its
        limit."""
        pending = _pending_dispatch(attempt) or {}
        if pending.get("state") != _DISPATCH_WAITING or not _seed_wait_limit_passed(
            attempt
        ):
            return
        _settle_seed_wait(
            job,
            attempt,
            None,
            job.payload or {},
            _SEED_TIMED_OUT,
            None,
            str(pending.get("endpoint_base_url") or ""),
            probe_unknown=True,
        )

    def reconcile_completed(
        self,
        attempt: HostedHarnessAttempt,
        *,
        defer_offline_recovery: bool = False,
        skip_offline_recovery: bool = False,
    ) -> HostedHarnessJob | None:
        poll_active = [True]
        result = self._reconcile_completed(
            attempt,
            poll_active,
            defer_offline_recovery=defer_offline_recovery,
            skip_offline_recovery=skip_offline_recovery,
        )
        self._last_poll_active = poll_active[0]
        return result

    def reconcile_completed_poll(
        self,
        attempt: HostedHarnessAttempt,
        *,
        defer_offline_recovery: bool = False,
        skip_offline_recovery: bool = False,
    ) -> tuple[HostedHarnessJob | None, bool]:
        self._last_poll_active = True
        if defer_offline_recovery or skip_offline_recovery:
            params = inspect.signature(self.reconcile_completed).parameters
            if "defer_offline_recovery" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                result = self.reconcile_completed(
                    attempt,
                    defer_offline_recovery=defer_offline_recovery,
                    skip_offline_recovery=skip_offline_recovery,
                )
            else:
                result = self.reconcile_completed(attempt)
        else:
            result = self.reconcile_completed(attempt)
        return result, bool(getattr(self, "_last_poll_active", True))

    def _reconcile_completed(
        self,
        attempt: HostedHarnessAttempt,
        poll_active: list[bool],
        *,
        defer_offline_recovery: bool = False,
        skip_offline_recovery: bool = False,
    ) -> HostedHarnessJob | None:
        from simulate.services.harness_versioning.validation import (
            CHECK_TIMED_OUT,
            certify_only,
            check_deadline,
            overdue,
        )
        from simulate.temporal.constants import (
            HOSTED_HARNESS_POLL_DEADLINE_ACTIVE_WINDOW_SECONDS,
        )

        # A launch can fail before the provider returns a sandbox id. That path has already
        # recorded cleanup and projected the job into RETRY_WAIT (or terminal FAILED when the
        # attempt budget is exhausted). Do not replace that diagnosis with sandbox_disappeared.
        attempt.refresh_from_db()
        job = attempt.job
        job.refresh_from_db()
        if overdue(job):
            # A check past its deadline is stopped; ending it fails the pairing.
            logger.warning("hosted pair validation past its deadline job=%s", job.id)
            job = self.cancel(job, reason=CHECK_TIMED_OUT)
            ended = job.state in {
                HostedHarnessJob.State.COMPLETED,
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            }
            return job if ended else None
        if (
            attempt.cleanup_verified_at is not None
            and job.state in _ENDED_JOB_STATES
            and attempt.state in _ENDED_ATTEMPT_STATES
        ):
            # Already ended with its sandbox verified gone, as when a retry found every
            # result in when it registered: there is nothing left to inspect or record.
            # A guest ending that landed since puts the attempt back to finalizing, and
            # that is reconciled below as before.
            _release_remote_browser_semaphore_best_effort(job)
            return job
        # An attempt that completed without a sandbox settled its job the same way.
        if not attempt.provider_ref and (
            job.state
            in {
                HostedHarnessJob.State.COMPLETED,
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            }
            or (
                attempt.state == HostedHarnessAttempt.State.FAILED
                and job.state == HostedHarnessJob.State.RETRY_WAIT
            )
        ):
            _release_remote_browser_semaphore_best_effort(job)
            return job

        from simulate.services.harness_releases import (
            adaptation_of,
            adaptation_settled,
            complete_adaptation,
            complete_customization,
            customization_of,
            customization_settled,
        )
        from simulate.services.public_benchmark_runtime.e2b_jobs import (
            benchmark_job_of,
            benchmark_job_settled,
            complete_benchmark_job,
        )

        if adaptation_settled(job):
            # A worker died after recording it: only its run and its sandbox's end are left.
            return self._end_adaptation(attempt, complete_adaptation(job, None))
        if customization_settled(job):
            return self._end_adaptation(attempt, complete_customization(job, None))
        if benchmark_job_settled(job):
            return self._end_adaptation(attempt, complete_benchmark_job(job, None))

        try:
            observation = self.inspect(attempt)
        except SandboxNotFoundError:
            # An ending the guest sent stands; without one, the platform records the loss.
            kept = self._keep_delivered_results(
                attempt,
                loss={
                    "domain": "infrastructure",
                    "stage": "running",
                    "code": "sandbox_disappeared",
                    "message": "provider sandbox disappeared before terminal delivery",
                },
            )
            retry_pending = (
                not kept
                and not attempt.terminal_event_received
                and self._should_retry(attempt, "infrastructure")
            )
            forget_attempt_redaction_values(attempt.id)
            settled = record_cleanup(
                attempt.id,
                provider_ref=str(attempt.provider_ref),
                verified_absent=True,
                retry_pending=retry_pending,
                details={"provider": self.client.name, "already_absent": True},
            )
            if settled.state in _ENDED_JOB_STATES or retry_pending:
                _release_remote_browser_semaphore_best_effort(settled)
            return settled
        except SandboxProviderError as exc:
            # A seeded build's wait still ends at its own limit, whatever the
            # grace below.
            self._end_seed_wait_unseen(attempt, job)
            # A provider may still report the sandbox as running while its control channel is
            # unavailable. Tolerate a short wobble, then replace it using the infrastructure
            # retry budget.
            grace_seconds = int(
                getattr(
                    settings,
                    "ALK_HOSTED_PROVIDER_UNREACHABLE_GRACE_SECONDS",
                    _PROVIDER_UNREACHABLE_GRACE_SECONDS,
                )
            )
            last_seen = attempt.heartbeat_at or attempt.created_at
            # An expired unconfirmed dispatch already had its own grace (inspect).
            dispatch_lost = isinstance(exc, _DispatchUnconfirmedError)
            control_plane_grace_seconds = max(
                grace_seconds,
                int(
                    getattr(
                        settings,
                        "ALK_HOSTED_CONTROL_PLANE_FAULT_GRACE_SECONDS",
                        _CONTROL_PLANE_FAULT_GRACE_SECONDS,
                    )
                ),
            )
            if (
                not dispatch_lost
                and last_seen
                and _is_provider_control_plane_throttle_or_5xx(exc)
                and (timezone.now() - last_seen).total_seconds()
                < control_plane_grace_seconds
            ):
                logger.warning(
                    "hosted sandbox control-plane throttled or unavailable; keeping run alive attempt=%s provider_ref=%s status_code=%s",
                    attempt.id,
                    attempt.provider_ref,
                    getattr(exc, "status_code", None),
                )
                return None
            if (
                not dispatch_lost
                and last_seen
                and (timezone.now() - last_seen).total_seconds() < grace_seconds
            ):
                logger.warning(
                    "hosted sandbox temporarily unreachable attempt=%s provider_ref=%s",
                    attempt.id,
                    attempt.provider_ref,
                )
                return None
            # A completed ending the guest sent is kept in the failure, so it is the
            # attempt's again if the missing results land before the sandbox is gone.
            results_kept = self._keep_delivered_results(
                attempt,
                loss={
                    "domain": "infrastructure",
                    "stage": "running",
                    "code": "sandbox_unreachable",
                    "message": (
                        "provider sandbox toolbox remained unreachable after the "
                        "recovery grace period"
                    ),
                    "details": {
                        "provider": self.client.name,
                        "exception_type": type(exc).__name__,
                        "grace_seconds": (
                            _DISPATCH_UNCONFIRMED_GRACE_SECONDS
                            if dispatch_lost
                            else grace_seconds
                        ),
                    },
                },
                over_guest_ending=True,
            )
            try:
                return self._delete_and_record(
                    attempt,
                    retry_pending=not results_kept
                    and self._should_retry(attempt, "infrastructure"),
                )
            except SandboxConflictError:
                # The first delete request can be accepted even when its wait call ends in a
                # lifecycle 409 ("state change in progress"). Cleanup is not verified yet, so
                # let the next workflow poll observe absence instead of burning all activity
                # retries on an already-running provider transition.
                logger.info(
                    "hosted sandbox deletion still in progress attempt=%s provider_ref=%s",
                    attempt.id,
                    attempt.provider_ref,
                )
                return None
        except Exception:
            # A command id that cannot be read: a seeded build's wait still ends at
            # its own limit, and the build it failed is ended; anything else raises
            # as before.
            self._end_seed_wait_unseen(attempt, job)
            if design_ignored(attempt):
                return self._delete_and_record(attempt)
            raise
        exit_code = observation["exit_code"]
        if exit_code is None and _pending_dispatch(attempt) is not None:
            if observation.get("status") == "dispatch_unconfirmed":
                # No build command found yet: nothing is decided or sent for it, and
                # the wait still ends at its own limit.
                self._end_seed_wait_unseen(attempt, job)
            else:
                # A seeded build's launch that did not get as far as deciding its
                # dispatch.
                self._finish_seed_dispatch(attempt, job)
        if exit_code is None and (design_ignored(attempt) or build_lost(attempt)):
            return self._delete_and_record(attempt)
        if exit_code is None:
            now = timezone.now()
            # An unconfirmed dispatch is no sign of a live guest: its grace runs from
            # the claim, so the poll leaves heartbeat_at as it is.
            if observation.get("status") != "dispatch_unconfirmed":
                if pending_follow_up(job, attempt):
                    try:
                        record = job.payload["metadata"][DISPATCH_FOLLOW_UP]
                        _resume_follow_up(attempt, record["endpoint_base_url"])
                    except Exception:  # noqa: BLE001 - the next poll sends it again
                        # The request stays pending; the running guest is still seen.
                        logger.exception(
                            "hosted follow-up not delivered attempt=%s", attempt.id
                        )
                attempt.heartbeat_at = now
                attempt.save(update_fields=["heartbeat_at", "updated_at"])
                if attempt.provider_ref:
                    touch_active_slot_heartbeat_by_provider_ref(
                        str(attempt.provider_ref)
                    )
            deadlines = [
                d for d in (job.deadline_at, attempt.expires_at) if d is not None
            ]
            if certify_only(job):
                deadlines.append(check_deadline(job))
            nearest_deadline = min(deadlines) if deadlines else None
            near_deadline = (
                nearest_deadline is not None
                and (nearest_deadline - now).total_seconds()
                <= HOSTED_HARNESS_POLL_DEADLINE_ACTIVE_WINDOW_SECONDS
            )
            poll_active[0] = bool(
                observation.get("changed")
                or observation.get("diagnostics_throttled")
                or _pending_dispatch(attempt) is not None
                or near_deadline
                or job.state != HostedHarnessJob.State.RUNNING
            )
            return None
        from simulate.services.harness_designs import design_of

        if exit_code in {0, 2} and adaptation_of(job) is not None:
            return self._finish_adaptation(attempt)
        if exit_code in {0, 2} and design_of(job) is not None:
            return self._finish_design(attempt)
        if exit_code in {0, 2} and customization_of(job) is not None:
            return self._finish_customization(attempt)
        if exit_code in {0, 2} and benchmark_job_of(job) is not None:
            return self._finish_benchmark_job(attempt)
        if exit_code == 0 and reviewed_builds.sourced(job):
            from simulate.services.harness_build_checkpoint import (
                authoring_pack_command,
            )

            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            packed = sandbox.process.exec(
                authoring_pack_command("/tmp/reviewed-build.tar.gz"),
                timeout=90,
            )
            if packed.exit_code:
                raise HostedHarnessError(
                    "source_build_archive_unavailable",
                    "The reviewed workspace could not be staged.",
                    status_code=503,
                    retryable=True,
                )
            # An archive over its read limit fails the build as one too large to publish.
            job = reviewed_builds.complete(
                attempt,
                _read_packed_archive(
                    attempt,
                    sandbox,
                    "/tmp/reviewed-build.tar.gz",
                    AUTHORING_ARCHIVE_MAX_BYTES,
                ),
            )
            attempt.terminal_stage = (
                "completed"
                if job.state == HostedHarnessJob.State.COMPLETED
                else "failed"
            )
            attempt.terminal_failure = job.failure
            verdict = None
            attr_fields: list[str] = []
            if attempt.terminal_stage == "failed" and isinstance(
                attempt.terminal_failure, dict
            ):
                from simulate.services.harness_failure_attribution import (
                    GuestFailureRecord,
                )

                verdict, attr_fields = _apply_failure_attribution(
                    attempt,
                    exit_code=0,
                    platform_cause=None,
                    guest=GuestFailureRecord(
                        cause=str(attempt.terminal_failure.get("code") or "unknown")
                    ),
                )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=0)
            return self._delete_and_record(attempt)
        from simulate.services.harness_build_questions import EXIT_AWAITING_INPUT

        # Exit 76 routes exclusively to PLAT-3 typed input_requests; exit 79 remains
        # exclusively owned by #8481 harness_build_checkpoint (_try_park_build_for_input).
        if exit_code == EXIT_AWAITING_INPUT:
            return self._reconcile_exit_76(attempt, observation)
        if certify_only(job):
            self._store_agent_reading(attempt)

        # Event/manifest ingestion runs independently from the provider poll. The attempt object
        # held by the workflow may predate terminal HTTP requests even though both commits are
        # visible by the time the provider reports process exit. Refresh before classifying it.
        attempt.refresh_from_db(
            fields=[
                "terminal_event_received",
                "manifest_acked",
                "terminal_stage",
                "terminal_reason",
                "terminal_failure",
                "state",
                "updated_at",
            ]
        )
        if exit_code == 0 and certify_only(job):
            # A validation's guest certifies and exits; it never sends a terminal event.
            return self._finish_certify_only(attempt)
        # Missing user input during a first build (exit 79 or structured marker written by
        # authoring, bundle compiler, or preflight): checkpoint /work/authoring and park the
        # build so the user can supply and validate inputs and resume from the stopped step.
        if (
            job.environment_id is None
            and not certify_only(job)
            and not reviewed_builds.sourced(job)
            and adaptation_of(job) is None
            and design_of(job) is None
            and customization_of(job) is None
            and benchmark_job_of(job) is None
        ):
            parked_job = self._try_park_build_for_input(attempt, exit_code)
            if parked_job is not None:
                return parked_job
        if (
            not skip_offline_recovery
            and exit_code in {0, 4}
            and (not attempt.terminal_event_received or not attempt.manifest_acked)
        ):
            if defer_offline_recovery and not _load_offline_spool_cursor(attempt).get(
                "completed"
            ):
                raise _OfflineRecoveryDeferred()
            try:
                self._recover_offline_delivery(attempt)
            except Exception:  # noqa: BLE001 - preserve the typed delivery failure below
                logger.exception(
                    "offline hosted delivery recovery failed attempt=%s provider_ref=%s",
                    attempt.id,
                    attempt.provider_ref,
                )
            attempt.refresh_from_db(
                fields=[
                    "terminal_event_received",
                    "manifest_acked",
                    "terminal_stage",
                    "terminal_reason",
                    "terminal_failure",
                    "state",
                    "updated_at",
                ]
            )
        retry_pending = False
        refusal = None
        # Exit 3 is the chain fenced by a newer attempt: never a failure of its own.
        if exit_code not in (0, 3) and not attempt.terminal_event_received:
            refusal = refusal_failure(observation)
            if refusal is None and observation.get("refusal_file") is not None:
                logger.warning(
                    "refusal_file_invalid attempt=%s exit_code=%s",
                    attempt.id,
                    exit_code,
                )
        if refusal is not None:
            from simulate.services.harness_failure_attribution import GuestFailureRecord

            held_failure = platform_set_failure(attempt)
            attempt.terminal_stage = "failed"
            attempt.terminal_failure = held_failure or refusal
            attempt.state = HostedHarnessAttempt.State.FAILED
            # D3: refusal comes from a guest-writable file, so platform_cause comes ONLY
            # from held_failure (platform-set); the refusal itself is always guest evidence.
            refusal_guest = _coerce_guest_record(
                observation.get("failure_cause")
            ) or GuestFailureRecord(cause=str(refusal.get("code") or "unknown"))
            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=exit_code,
                platform_cause=(
                    str(held_failure.get("code") or "") or None
                    if held_failure is not None
                    else None
                ),
                guest=refusal_guest,
            )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=exit_code)
            retry_pending = (
                held_failure is None
                and refusal["retryable"]
                and self._should_retry(attempt, str(refusal["domain"]))
            )
            if (
                exit_code == 78
                and held_failure is None
                and refusal.get("code") == EGRESS_BLOCKED
            ):
                self._mark_bundle_cache_failed(attempt)
        elif exit_code == 3:
            attempt.state = HostedHarnessAttempt.State.SUPERSEDED
            attempt.save(update_fields=["state", "updated_at"])
        elif (
            not attempt.terminal_event_received or not attempt.manifest_acked
        ) and self._keep_delivered_results(attempt):
            # Every call's result is in, and the results are what a Run is: however the
            # guest ended, only its ending or its manifest was lost.
            pass
        elif exit_code == 4 and (
            not attempt.terminal_event_received or not attempt.manifest_acked
        ):
            # Spine v1.14 exit 4: terminal state reached, but the terminal
            # event could not be delivered (events channel died or the platform
            # rejected the final drain). Still an infrastructure failure — and
            # retryable once P1 lands — but labelled distinctly so operators
            # don't read an undeliverable-evidence exit as a guest crash.
            fail_lost_attempt(
                attempt,
                {
                    "domain": "infrastructure",
                    "stage": "finalizing",
                    "code": "evidence_undeliverable",
                    "message": (
                        "guest reached terminal state but could not deliver "
                        "the terminal event"
                    ),
                    "details": {
                        "guest_log_tail": observation.get("logs", ""),
                        "process_logs": observation.get("process_logs", ""),
                    },
                },
            )
            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=4,
                platform_cause="evidence_undeliverable",
            )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=4)
            retry_pending = self._should_retry(attempt, "infrastructure")
        elif exit_code not in {0, 4} and not attempt.terminal_event_received:
            guest_logs = observation.get("logs", "")
            source_mismatch = exit_code == 78 and _bundle_source_mismatch(
                attempt, guest_logs
            )
            # Older/full-pipeline guests return the stage's status directly. A failed
            # environment-authoring stage therefore exits 1, which used to be reported and
            # retried as an infrastructure crash even when the log explicitly said that no
            # world was saved. Preserve exit 78 for runtime validation and recognize the durable
            # authoring marker for backward-compatible snapshots.
            authoring_failed = any(
                marker in (guest_logs or "").replace("\x01", "")
                for marker in (
                    "automatic run stopped: environment failed",
                    "No world was saved.",
                )
            )
            authoring_invalid = exit_code == 78 or authoring_failed
            label = (
                RUNTIME_VALIDATION_FAILED
                if exit_code == 78
                else (
                    AUTHORING_FAILED
                    if authoring_failed
                    else f"guest entrypoint exited {exit_code}"
                )
            )
            # Kept as a diagnostic: the tested agent runs as the same OS user and can
            # write the record, so attribution only reads domain="agent" (never
            # domain="harness", so a guest can never self-waive its build charge).
            record = self._failure_record(attempt)
            cause = guest_failure_cause(guest_logs)
            held_failure = platform_set_failure(attempt)
            attempt.terminal_stage = "failed"
            attempt.terminal_failure = held_failure or {
                "domain": "environment" if authoring_invalid else "infrastructure",
                "stage": (
                    "validating_environment"
                    if exit_code == 78
                    else "generating_environment"
                    if authoring_failed
                    else "running"
                ),
                "code": (
                    "authoring_runtime_validation_failed"
                    if exit_code == 78
                    else "authoring_failed"
                    if authoring_failed
                    else "guest_crashed"
                ),
                "message": f"{label}: {cause}" if cause else label,
                "details": {
                    "guest_log_tail": guest_logs,
                    "process_logs": observation.get("process_logs", ""),
                    **({"harness_failure": record} if record else {}),
                },
            }
            guest_record = _coerce_guest_record(observation.get("failure_cause"))
            if source_mismatch and held_failure is None:
                attempt.terminal_failure = {
                    "domain": "environment",
                    "stage": "validating_environment",
                    "code": BUNDLE_SOURCE_MISMATCH,
                    "message": BUNDLE_SOURCE_STALE,
                    "retryable": True,
                    "details": {
                        "guest_log_tail": guest_logs,
                        "process_logs": observation.get("process_logs", ""),
                    },
                }
            if exit_code == 78 and held_failure is None and not source_mismatch:
                # The cause belongs to the guest's own failure; one the platform set stays as set.
                raw_cause_val = (
                    guest_record.cause
                    if guest_record is not None
                    else observation.get("failure_cause")
                )
                attempt.terminal_failure["cause"] = closed_failure_cause(raw_cause_val)
                if attempt.terminal_failure["cause"] == EGRESS_BLOCKED:
                    attempt.terminal_failure["code"] = EGRESS_BLOCKED
                    attempt.terminal_failure["domain"] = "agent"
                    attempt.terminal_failure["retryable"] = False
            # A failure the platform set is final: the same build would fail again.
            retry_pending = held_failure is None and (
                (source_mismatch and not _source_mismatch_retried(attempt))
                or (
                    not authoring_invalid
                    and self._should_retry(attempt, "infrastructure")
                )
            )
            if source_mismatch and held_failure is None:
                attempt.terminal_failure["retryable"] = retry_pending
            attempt.state = HostedHarnessAttempt.State.FAILED
            # D3: on exit 78 the tested agent runs as the same OS user and could remove or
            # bloat failure-cause.json; treat an absent/invalid exit-78 file as guest evidence
            # so a user agent cannot self-waive its build charge.
            effective_guest = guest_record
            if (
                exit_code == 78
                and held_failure is None
                and not source_mismatch
                and effective_guest is None
            ):
                from simulate.services.harness_failure_attribution import (
                    GuestFailureRecord,
                )

                effective_guest = GuestFailureRecord(cause="unknown")
            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=exit_code,
                platform_cause=(
                    str(held_failure.get("code") or "") or None
                    if held_failure is not None
                    else None
                ),
                guest=effective_guest,
            )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=exit_code)
            if exit_code == 78 and (
                source_mismatch
                or observation.get("refusal_file") != FAILURE_FILE_UNREADABLE
            ):
                self._mark_bundle_cache_failed(attempt)
        elif exit_code == 0 and (
            not attempt.terminal_event_received or not attempt.manifest_acked
        ):
            # Retry only results the guest produced and the platform lost: an ending the
            # guest reported as failed or canceled is its own.
            retry_pending = (
                not attempt.terminal_event_received
                or attempt.terminal_stage == "completed"
            ) and self._should_retry(attempt, "infrastructure")
            fail_lost_attempt(
                attempt,
                {
                    "domain": "platform_sync",
                    "stage": "uploading_artifacts",
                    "code": "terminal_delivery_incomplete",
                    "message": "guest exited without an acknowledged terminal stream",
                    "details": {
                        "guest_log_tail": observation.get("logs", ""),
                        "process_logs": observation.get("process_logs", ""),
                    },
                },
            )
            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=0,
                platform_cause="terminal_delivery_incomplete",
            )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=0)
        if (
            job.environment_id is None
            and attempt.terminal_stage == "failed"
            and (attempt.terminal_failure or {}).get("retryable") is not False
            and not ((job.payload or {}).get("metadata") or {}).get(
                "authoring_object_key"
            )
            and not certify_only(job)
            and not reviewed_builds.sourced(job)
            and adaptation_of(job) is None
            and design_of(job) is None
            and customization_of(job) is None
            and benchmark_job_of(job) is None
        ):
            self._capture_partial_failure_checkpoint(attempt)
        settled = self._delete_and_record(attempt, retry_pending=retry_pending)
        if settled is not None and settled.environment_id is None:
            try:
                from simulate.services.harness_build_checkpoint import (
                    delete_build_checkpoint,
                    should_delete_build_checkpoint_on_terminal,
                )

                if should_delete_build_checkpoint_on_terminal(settled):
                    delete_build_checkpoint(settled, clear_metadata=True)
            except Exception:  # noqa: BLE001 - best-effort storage cleanup
                logger.warning(
                    "build_checkpoint_cleanup_failed job=%s",
                    settled.id,
                    exc_info=True,
                )
        return settled

    def _try_park_build_for_input(
        self, attempt: HostedHarnessAttempt, exit_code: int
    ) -> HostedHarnessJob | None:
        """Detect a missing-input stop, snapshot ``/work/authoring``, park the build, and
        tear down the sandbox cleanly."""
        from simulate.services.harness_build_checkpoint import (
            EXIT_NEEDS_INPUT,
            pack_sandbox_checkpoint,
            park_build_for_input,
            parked_for_attempt,
            read_input_needed,
        )

        if (
            parked_for_attempt(attempt.job, attempt.attempt_number)
            and attempt.job.cancel_requested_at is None
        ):
            attempt.terminal_stage = "failed"
            attempt.terminal_reason = "needs_input"
            attempt.terminal_failure = None
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_reason",
                    "terminal_failure",
                    "updated_at",
                ]
            )
            return self._delete_and_record(attempt, retry_pending=False)

        failure_code = str((attempt.terminal_failure or {}).get("code") or "")
        should_probe = (
            exit_code == EXIT_NEEDS_INPUT
            or (exit_code in (1, 78) and not attempt.terminal_event_received)
            or (
                attempt.terminal_stage == "failed"
                and failure_code
                in ("target_runtime_configuration_missing", "secret_missing")
            )
        )
        if not should_probe or not attempt.provider_ref:
            return None
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except SandboxNotFoundError:
            logger.warning(
                "build_input_needed_sandbox_missing attempt=%s",
                attempt.id,
            )
            return None
        except Exception:  # noqa: BLE001 - non-79 probe degrades to standard failure path
            if exit_code == EXIT_NEEDS_INPUT:
                raise
            logger.warning(
                "build_input_needed_sandbox_get_failed attempt=%s",
                attempt.id,
                exc_info=True,
            )
            return None
        input_request = read_input_needed(sandbox)
        if input_request is None:
            return None
        checkpoint_bytes = pack_sandbox_checkpoint(sandbox, attempt)
        parked = park_build_for_input(
            attempt.job,
            checkpoint_bytes,
            input_request,
            attempt_number=attempt.attempt_number,
        )
        attempt.terminal_stage = "failed"
        attempt.terminal_reason = (
            "build_input_rounds_exceeded"
            if parked.state == HostedHarnessJob.State.FAILED
            else "needs_input"
        )
        attempt.terminal_failure = (
            parked.failure if parked.state == HostedHarnessJob.State.FAILED else None
        )
        attempt.save(
            update_fields=[
                "terminal_stage",
                "terminal_reason",
                "terminal_failure",
                "updated_at",
            ]
        )
        return self._delete_and_record(attempt, retry_pending=False)

    def _capture_partial_failure_checkpoint(
        self, attempt: HostedHarnessAttempt
    ) -> None:
        """Best-effort checkpoint of completed authoring steps on a non-input build failure."""
        from simulate.services.harness_build_checkpoint import (
            pack_sandbox_checkpoint,
            save_partial_failure_checkpoint,
        )

        if not attempt.provider_ref:
            return
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            checkpoint_bytes = pack_sandbox_checkpoint(sandbox, attempt)
            if checkpoint_bytes is None:
                return
            failed_stage = str(
                (attempt.terminal_failure or {}).get("stage")
                or attempt.job.current_stage
                or "failed"
            )
            save_partial_failure_checkpoint(
                attempt.job,
                checkpoint_bytes,
                failed_stage=failed_stage,
                attempt_number=attempt.attempt_number,
                reason="failed",
            )
        except Exception:  # noqa: BLE001 - best-effort snapshot must not block teardown
            logger.warning(
                "build_partial_failure_checkpoint_failed attempt=%s",
                attempt.id,
                exc_info=True,
            )

    def _mark_bundle_cache_failed(self, attempt: HostedHarnessAttempt) -> None:
        from simulate.services.harness_versioning import assembly as bundle_cache

        try:
            bundle_cache.mark_failed(
                attempt.job,
                attempt.terminal_failure or {},
                failed_actions=self._certify_failed_actions(attempt),
            )
        except Exception:  # noqa: BLE001 - the cache never changes the outcome
            logger.exception(
                "could not mark the bundle cache failed attempt=%s", attempt.id
            )

    def _finish_adaptation(self, attempt: HostedHarnessAttempt) -> HostedHarnessJob:
        """Settle an adaptation whose process exited 0 or 2 from what it left in its output
        directory (contract §7.5), then clean up through the normal attempt protocol."""
        from simulate.services.harness_releases import (
            ADAPTATION_OUTPUT,
            ADAPTATION_VERIFIED,
            complete_adaptation,
        )

        sandbox = self.client.get(
            str(attempt.provider_ref), request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
        )
        # Read first and on its own: the control process's record of what it verified, from the
        # folder the builder session's tools refuse. It is never taken from the output archive.
        verified = _read_verified(sandbox, ADAPTATION_VERIFIED)
        packed = sandbox.process.exec(
            f"mkdir -p {ADAPTATION_OUTPUT} && "
            f"tar -czf /tmp/adaptation.tar.gz -C {ADAPTATION_OUTPUT} . && "
            '{ test "$(stat -c %s /tmp/adaptation.tar.gz)" '
            f"-le {_ADAPTATION_MAX_BYTES} || (exit {_ADAPTATION_TOO_LARGE_EXIT}); }}",
            timeout=180,
        )
        if packed.exit_code and packed.exit_code != _ADAPTATION_TOO_LARGE_EXIT:
            raise HostedHarnessError(
                "adaptation_pack_failed",
                str(packed.result or "")[-500:],
                status_code=502,
                retryable=True,
            )
        with tempfile.TemporaryDirectory() as directory:
            output: Path | None = None
            if not packed.exit_code:
                body = _read_packed_archive(
                    attempt, sandbox, "/tmp/adaptation.tar.gz", _ADAPTATION_MAX_BYTES
                )
                if body is not None and _extract_adaptation(body, directory):
                    output = Path(directory)
            job = complete_adaptation(attempt.job, output, verified)
        return self._end_adaptation(attempt, job)

    def _finish_customization(self, attempt: HostedHarnessAttempt) -> HostedHarnessJob:
        """Settle a copy whose design process exited 0 or 2 from the releases it sealed in
        `design-output`, then clean up through the normal attempt protocol."""
        from simulate.services.harness_releases import (
            AUTHORING_WORKSPACE,
            DESIGN_OUTPUT,
            complete_customization,
            design_waiting,
            fail_customization,
            park_customization,
        )

        sandbox = self.client.get(
            str(attempt.provider_ref), request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
        )
        packed = sandbox.process.exec(
            f"mkdir -p {DESIGN_OUTPUT} && "
            f"tar -czf /tmp/design.tar.gz -C {DESIGN_OUTPUT} . && "
            '{ test "$(stat -c %s /tmp/design.tar.gz)" '
            f"-le {_ADAPTATION_MAX_BYTES} || (exit {_ADAPTATION_TOO_LARGE_EXIT}); }}",
            timeout=180,
        )
        if packed.exit_code and packed.exit_code != _ADAPTATION_TOO_LARGE_EXIT:
            raise HostedHarnessError(
                "design_pack_failed",
                str(packed.result or "")[-500:],
                status_code=502,
                retryable=True,
            )
        with tempfile.TemporaryDirectory() as directory:
            output: Path | None = None
            if not packed.exit_code:
                body = _read_packed_archive(
                    attempt, sandbox, "/tmp/design.tar.gz", _ADAPTATION_MAX_BYTES
                )
                if body is not None and _extract_adaptation(body, directory):
                    output = Path(directory)
            if design_waiting(output):
                # Paused on an unanswered question: keep the workspace so Continue resumes it.
                # Its spend file stays behind, so the next attempt doesn't count it again.
                checkpoint = sandbox.process.exec(
                    f"cd {AUTHORING_WORKSPACE} && umask 077 && "
                    "tar -czf /tmp/design-checkpoint.tar.gz --exclude=__pycache__ "
                    f"--exclude=./cost.json --exclude=./{DESIGN_OUTPUT.rsplit('/', 1)[-1]} . && "
                    '{ test "$(stat -c %s /tmp/design-checkpoint.tar.gz)" '
                    f"-le {_ADAPTATION_MAX_BYTES} || (exit {_ADAPTATION_TOO_LARGE_EXIT}); }}",
                    timeout=180,
                )
                if (
                    checkpoint.exit_code
                    and checkpoint.exit_code != _ADAPTATION_TOO_LARGE_EXIT
                ):
                    raise HostedHarnessError(
                        "design_checkpoint_failed",
                        str(checkpoint.result or "")[-500:],
                        status_code=502,
                        retryable=True,
                    )
                kept = (
                    None
                    if checkpoint.exit_code
                    else _read_packed_archive(
                        attempt,
                        sandbox,
                        "/tmp/design-checkpoint.tar.gz",
                        _ADAPTATION_MAX_BYTES,
                    )
                )
                if kept is None:
                    # Packing or reading it again would find it as large, and starting
                    # over loses the pause: the copy ends with the reason.
                    job = fail_customization(
                        attempt.job,
                        "design_checkpoint_too_large",
                        "the paused design is over "
                        f"{_ADAPTATION_MAX_BYTES // (1024 * 1024)} MiB, so it can't be kept",
                    )
                else:
                    try:
                        job = park_customization(attempt.job, kept)
                    except HostedHarnessError as exc:
                        if exc.retryable:
                            raise
                        # A checkpoint that can't be kept never will be.
                        job = fail_customization(attempt.job, exc.code, exc.message)
            else:
                job = complete_customization(attempt.job, output, attempt.id)
        return self._end_adaptation(attempt, job)

    def _finish_benchmark_job(self, attempt: HostedHarnessAttempt) -> HostedHarnessJob:
        """Settle a public benchmark parity/seal worker job from `/work/benchmark-output`,
        then clean up through the normal attempt protocol."""
        from simulate.services.public_benchmark_runtime.e2b_jobs import (
            BENCHMARK_OUTPUT,
            BENCHMARK_OUTPUT_MAX_BYTES,
            complete_benchmark_job,
        )

        sandbox = self.client.get(
            str(attempt.provider_ref), request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
        )
        packed = sandbox.process.exec(
            f"mkdir -p {BENCHMARK_OUTPUT} && "
            f"tar -czf /tmp/benchmark-output.tar.gz -C {BENCHMARK_OUTPUT} . && "
            '{ test "$(stat -c %s /tmp/benchmark-output.tar.gz)" '
            f"-le {BENCHMARK_OUTPUT_MAX_BYTES} || (exit {_ADAPTATION_TOO_LARGE_EXIT}); }}",
            timeout=180,
        )
        if packed.exit_code and packed.exit_code != _ADAPTATION_TOO_LARGE_EXIT:
            raise HostedHarnessError(
                "benchmark_output_pack_failed",
                str(packed.result or "")[-500:],
                status_code=502,
                retryable=True,
            )
        with tempfile.TemporaryDirectory() as directory:
            output: Path | None = None
            if not packed.exit_code:
                body = _read_packed_archive(
                    attempt,
                    sandbox,
                    "/tmp/benchmark-output.tar.gz",
                    BENCHMARK_OUTPUT_MAX_BYTES,
                )
                if body is not None and _extract_adaptation(
                    body, directory, max_bytes=BENCHMARK_OUTPUT_MAX_BYTES
                ):
                    output = Path(directory)
            job = complete_benchmark_job(attempt.job, output)
        return self._end_adaptation(attempt, job)

    def _end_adaptation(
        self, attempt: HostedHarnessAttempt, job: HostedHarnessJob
    ) -> HostedHarnessJob:
        """End the attempt of a settled adaptation as its job ended, and clean up. A parked
        copy's attempt ended cleanly: the job waits for Continue."""
        parked = job.state == HostedHarnessJob.State.PARKED
        attempt.terminal_stage = "completed" if parked else job.state
        attempt.terminal_failure = None if parked else job.failure
        verdict = None
        attr_fields: list[str] = []
        if attempt.terminal_stage == "failed" and isinstance(
            attempt.terminal_failure, dict
        ):
            from simulate.services.harness_failure_attribution import GuestFailureRecord

            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=None,
                platform_cause=None,
                guest=GuestFailureRecord(
                    cause=str(attempt.terminal_failure.get("code") or "unknown")
                ),
            )
        attempt.save(
            update_fields=[
                "terminal_stage",
                "terminal_failure",
                "updated_at",
                *attr_fields,
            ]
        )
        _emit_attribution_side_effects(attempt, verdict, exit_code=None)
        return self._delete_and_record(attempt)

    def _finish_design(self, attempt: HostedHarnessAttempt) -> HostedHarnessJob:
        """Settle a design whose process exited 0 or 2 from its `design-output` (contract §7.9),
        then clean up through the normal attempt protocol, which reads its spend first."""
        from simulate.services.harness_designs import (
            complete_design,
            design_output_dir_for,
            design_output_max_bytes_for,
            unpack_output,
        )

        output_dir = design_output_dir_for(attempt.job)
        max_bytes = design_output_max_bytes_for(attempt.job)
        sandbox = self.client.get(
            str(attempt.provider_ref), request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
        )
        packed = sandbox.process.exec(
            f"mkdir -p {output_dir} && "
            f"tar -czf /tmp/design.tar.gz -C {output_dir} . && "
            '{ test "$(stat -c %s /tmp/design.tar.gz)" '
            f"-le {max_bytes} || (exit {_ADAPTATION_TOO_LARGE_EXIT}); }}",
            timeout=180,
        )
        if packed.exit_code and packed.exit_code != _ADAPTATION_TOO_LARGE_EXIT:
            raise HostedHarnessError(
                "design_pack_failed",
                str(packed.result or "")[-500:],
                status_code=502,
                retryable=True,
            )
        if packed.exit_code == _ADAPTATION_TOO_LARGE_EXIT:
            logger.warning(
                "design output archive exceeded max_bytes attempt=%s output_dir=%s max_bytes=%s",
                attempt.id,
                output_dir,
                max_bytes,
            )
        body = (
            None
            if packed.exit_code
            else _read_packed_archive(
                attempt, sandbox, "/tmp/design.tar.gz", max_bytes
            )
        )
        if body is None:
            # Packing or reading it again would find it as large: the design ends
            # without an output.
            job = complete_design(attempt, None)
        else:
            try:
                scratch = unpack_output(body, max_bytes=max_bytes)
            except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
                logger.warning(
                    "design output unpack failed attempt=%s max_bytes=%s error=%s",
                    attempt.id,
                    max_bytes,
                    exc,
                )
                # Too large, or unreadable: reading it again would end the same way.
                job = complete_design(attempt, None)
            else:
                with scratch:
                    job = complete_design(attempt, Path(scratch.name))
        attempt.terminal_stage = (
            "completed" if job.state == HostedHarnessJob.State.COMPLETED else "failed"
        )
        attempt.terminal_failure = job.failure
        verdict = None
        attr_fields: list[str] = []
        if attempt.terminal_stage == "failed" and isinstance(
            attempt.terminal_failure, dict
        ):
            from simulate.services.harness_failure_attribution import GuestFailureRecord

            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=None,
                platform_cause=None,
                guest=GuestFailureRecord(
                    cause=str(attempt.terminal_failure.get("code") or "unknown")
                ),
            )
        attempt.save(
            update_fields=[
                "terminal_stage",
                "terminal_failure",
                "updated_at",
                *attr_fields,
            ]
        )
        _emit_attribution_side_effects(attempt, verdict, exit_code=None)
        return self._delete_and_record(attempt)

    def _certify_failed_actions(
        self, attempt: HostedHarnessAttempt
    ) -> list[dict[str, str]] | None:
        """The actions a rejected certify failed, read before its sandbox is deleted."""
        from simulate.services.harness_versioning import assembly as bundle_cache

        if not bundle_cache.certifies_here(attempt.job):
            return None
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except SandboxProviderError:
            logger.warning(
                "certify failed actions unread attempt=%s", attempt.id, exc_info=True
            )
            return None
        return bundle_cache.certify_failed_actions(sandbox)

    def _failure_record(self, attempt: HostedHarnessAttempt) -> dict[str, Any] | None:
        """ALK's record of why the guest failed, read before its sandbox is deleted."""
        from simulate.services.harness_versioning import assembly as bundle_cache

        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 - the failure is recorded from the log instead
            logger.warning(
                "harness failure record unread attempt=%s", attempt.id, exc_info=True
            )
            return None
        return bundle_cache.failure_record(sandbox)

    def _keep_tool_routing(self, attempt: HostedHarnessAttempt) -> None:
        """Keep on the certified bundle the tools its qualification saw reaching the
        test world, read before the sandbox is deleted. Never raises."""
        from simulate.models import HarnessAssembledBundle
        from simulate.services.harness_versioning import assembly as bundle_cache

        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            observed = bundle_cache.tool_routing_observations(sandbox)
            bundle_id = attempt.job.assembled_bundle_id
            if observed is None or bundle_id is None:
                return
            with transaction.atomic():
                bundle = (
                    HarnessAssembledBundle._base_manager.select_for_update()
                    .filter(id=bundle_id)
                    .first()
                )
                if bundle is None:
                    return
                bundle.certificate = {
                    **(bundle.certificate or {}),
                    "tool_routing": observed,
                }
                bundle.save(update_fields=["certificate", "updated_at"])
        except Exception:  # noqa: BLE001 - routing stays unobserved
            logger.warning(
                "harness tool routing not kept attempt=%s", attempt.id, exc_info=True
            )

    def _keep_scenario_proofs(self, attempt: HostedHarnessAttempt) -> None:
        """Record the proofs this validation made of every scenario, read before the sandbox is
        deleted. Never raises: without a readable file the lifecycle stays as it was."""
        from simulate.services.harness_versioning import assembly as bundle_cache
        from simulate.services.harness_versioning.validation import proves_scenarios
        from simulate.services.harness_versioning.versions import record_proofs

        job = attempt.job
        if not proves_scenarios(job):
            return
        recorded = False
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            proofs = bundle_cache.scenario_proofs(sandbox)
            if (
                proofs is not None
                and job.suite_version is not None
                and job.environment_version is not None
            ):
                record_proofs(job.suite_version, job.environment_version, proofs, job)
                recorded = True
            else:
                logger.warning(
                    "harness_scenario_proofs_unread job=%s reason=no_file", job.id
                )
        except Exception:  # noqa: BLE001 - the lifecycle stays as it was
            logger.warning(
                "harness_scenario_proofs_unread job=%s", job.id, exc_info=True
            )
        try:
            with transaction.atomic():
                locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                    id=job.id
                )
                payload = dict(locked.payload or {})
                payload["metadata"] = {
                    **(payload.get("metadata") or {}),
                    "scenario_proofs_recorded": recorded,
                }
                locked.payload = payload
                locked.save(update_fields=["payload", "updated_at"])
        except Exception:  # noqa: BLE001 - the status endpoint then reads "not recorded"
            logger.warning(
                "harness_scenario_proofs_flag_unsaved job=%s", job.id, exc_info=True
            )

    def _store_agent_reading(self, attempt: HostedHarnessAttempt) -> None:
        """Store the tools a validation read for its agent version, before its sandbox
        is deleted. Never raises: an unread version stays unread."""
        from simulate.services.agent_setup import store_agent
        from simulate.services.harness_versioning import assembly as bundle_cache
        from simulate.services.harness_versioning.validation import reads_agent

        job = attempt.job
        if not reads_agent(job) or job.agent_version_id is None:
            return
        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
            document = bundle_cache.agent_reading(sandbox)
            if document is None:
                return
            outcome = store_agent(
                agent_version_id=job.agent_version_id,
                agent=document["agent"],
                sdk_version=document["sdk_version"],
            )
            logger.info(
                "harness_agent_reading_stored job=%s agent_version=%s outcome=%s",
                job.id,
                job.agent_version_id,
                outcome,
            )
        except Exception:  # noqa: BLE001 - the check settles whatever the reading did
            logger.warning(
                "harness agent reading not stored attempt=%s", attempt.id, exc_info=True
            )

    def _finish_certify_only(self, attempt: HostedHarnessAttempt) -> HostedHarnessJob:
        """A validation's guest exited 0: completed when its bundle was filled."""
        from simulate.services.harness_versioning import assembly as bundle_cache
        from simulate.services.harness_versioning.validation import (
            proving_only,
            reading_only,
        )

        if bundle_cache.assembled_bundle_ready(attempt.job):
            # Only a job that ran the qualification wrote routing; the file in a
            # prove-only or read-only sandbox is a stale copy from the build.
            if not (proving_only(attempt.job) or reading_only(attempt.job)):
                self._keep_tool_routing(attempt)
            self._keep_scenario_proofs(attempt)
            attempt.terminal_stage = "completed"
            attempt.terminal_failure = None
            attempt.save(
                update_fields=["terminal_stage", "terminal_failure", "updated_at"]
            )
        else:
            attempt.terminal_stage = "failed"
            attempt.terminal_failure = {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "certify_incomplete",
                "message": "the pairing was certified but its bundle was not kept",
            }
            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=0,
                platform_cause="certify_incomplete",
            )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=0)
        return self._delete_and_record(attempt)

    def _cleanup_conversation_runtime(self, job: HostedHarnessJob) -> None:
        """Delete the control-only chat sandbox after the execution becomes terminal."""
        conversation = HostedHarnessConversation.no_workspace_objects.filter(
            job=job
        ).first()
        if conversation is None:
            return
        lease = (
            HostedHarnessConversationLease.no_workspace_objects.select_related(
                "attempt"
            )
            .filter(
                # A design's chat lives in its attempt's sandbox without being control-only.
                Q(control_only=True) | Q(attempt__isnull=False),
                conversation=conversation,
                state__in=(
                    HostedHarnessConversationLease.State.STARTING,
                    HostedHarnessConversationLease.State.ACTIVE,
                ),
            )
            .first()
        )
        if lease is None:
            return
        provider_ref = str(lease.provider_ref or "")
        absent = not provider_ref or provider_ref.startswith("pending:")
        if not absent:
            try:
                sandbox = self.client.get(
                    provider_ref,
                    request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
                )
            except SandboxNotFoundError:
                absent = True
            except Exception:
                logger.exception(
                    "conversation sandbox cleanup deferred conversation=%s",
                    conversation.id,
                )
                return
            else:
                try:
                    self._read_chat_sandbox_spend(
                        conversation.id,
                        sandbox,
                        provider_ref=provider_ref,
                        job=job,
                        attempt=lease.attempt,
                    )
                    absent = self.client.delete(sandbox, timeout=120, wait=True)
                    if not absent:
                        try:
                            self.client.get(
                                provider_ref,
                                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
                            )
                        except SandboxNotFoundError:
                            absent = True
                except Exception:
                    logger.exception(
                        "conversation sandbox deletion failed conversation=%s",
                        conversation.id,
                    )
                    return
        if absent:
            if provider_ref and not provider_ref.startswith("pending:"):
                release_slot_by_provider_ref(provider_ref, reason="deleted")
            lease.state = HostedHarnessConversationLease.State.EXPIRED
            lease.save(update_fields=["state", "updated_at"])

    def _delete_superseded_sandboxes(self, job_id: Any, attempt_number: int) -> None:
        """Delete the sandboxes of earlier attempts a new attempt replaced before their cleanup.

        A launch killed after its sandbox exists (a worker restart) is retried as a new attempt,
        which supersedes the old one; nothing else would ever delete the old sandbox.
        """
        stale = HostedHarnessAttempt.no_workspace_objects.filter(
            job_id=job_id,
            attempt_number__lt=attempt_number,
            state=HostedHarnessAttempt.State.SUPERSEDED,
            provider_ref__isnull=False,
            cleanup_verified_at__isnull=True,
        ).exclude(provider_ref="")
        for attempt in stale:
            try:
                self._delete_and_record(attempt)
            except Exception:  # noqa: BLE001 - the new attempt still launches; the leak is logged
                logger.exception(
                    "superseded sandbox cleanup failed attempt=%s provider_ref=%s",
                    attempt.id,
                    attempt.provider_ref,
                )

    def _reconcile_exit_76(
        self, attempt: HostedHarnessAttempt, observation: dict[str, Any]
    ) -> HostedHarnessJob:
        """Handle exit 76 (awaiting input, checkpoint at /work/authoring) per PLAT-3 §6.3."""
        from simulate.services import harness_build_questions
        from simulate.services.harness_build_retry import resume_parked_build

        job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
        if job.cancel_requested_at is not None or job.deleted:
            attempt.terminal_stage = "canceled"
            attempt.terminal_failure = None
            attempt.state = HostedHarnessAttempt.State.CANCELED
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                ]
            )
            return self._delete_and_record(attempt, retry_pending=False)
        open_qid = (
            harness_build_questions.open_build_question_id(job)
            if harness_build_questions.enabled(job)
            else None
        )
        if open_qid is None:
            # Guard: exit 76 without capability or an admitted open question is ALWAYS a
            # platform_internal failure (HX-* ref + Sentry) with evidence_source="guest"
            # (never grants free billing relief on guest-controlled exit 76) and NEVER parked.
            attempt.terminal_stage = "failed"
            attempt.terminal_failure = {
                "domain": "infrastructure",
                "stage": "running",
                "code": "unexpected_exit_76",
                "message": "guest exited 76 without an admitted build question",
                "evidence_source": "guest",
                "details": {
                    "guest_log_tail": observation.get("logs", ""),
                    "process_logs": observation.get("process_logs", ""),
                },
            }
            attempt.state = HostedHarnessAttempt.State.FAILED
            verdict, attr_fields = _apply_failure_attribution(
                attempt,
                exit_code=76,
                platform_cause="unexpected_exit_76",
            )
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                    *attr_fields,
                ]
            )
            _emit_attribution_side_effects(attempt, verdict, exit_code=76)
            return self._delete_and_record(attempt, retry_pending=False)

        sandbox = self.client.get(
            str(attempt.provider_ref),
            request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
        )
        packed = sandbox.process.exec(
            "umask 077 && tar --exclude=./cost.json --exclude=__pycache__ -czf /tmp/parked-build.tar.gz -C /work/authoring .",
            timeout=180,
        )
        if packed.exit_code:
            raise HostedHarnessError(
                "parked_build_archive_unavailable",
                "The paused build workspace could not be staged.",
                status_code=503,
                retryable=True,
            )
        body = sandbox.fs.download_file("/tmp/parked-build.tar.gz", 300)
        store_authoring_archive(job, body, advance_lifecycle=False)
        _mark_authoring_uncertified(job)
        job = harness_build_questions.park_build_for_input(job, attempt, sandbox)

        if job.state != HostedHarnessJob.State.PARKED:
            # A Stop landed while packing/downloading; settle canceled rather than
            # marking the attempt completed (which would fail on missing snapshot).
            attempt.terminal_stage = "canceled"
            attempt.terminal_failure = None
            attempt.state = HostedHarnessAttempt.State.CANCELED
            attempt.save(
                update_fields=[
                    "terminal_stage",
                    "terminal_failure",
                    "state",
                    "updated_at",
                ]
            )
            return self._delete_and_record(attempt, retry_pending=False)

        # park_build_for_input already recorded attempt.terminal_stage="completed"
        # atomically under the job lock; never overwrite a Stop that landed right after.
        job = self._delete_and_record(attempt)

        job.refresh_from_db()
        if (
            job.state == HostedHarnessJob.State.PARKED
            and harness_build_questions.has_pending_answer_for_question(job, open_qid)
        ):
            try:
                # Resumed from inside this build's own gateway workflow, the one still
                # running: asking Temporal whether it has returned would always refuse.
                return resume_parked_build(job, from_workflow=True)
            except Exception:  # noqa: BLE001 - never strand a parked build with a stale answer
                logger.warning(
                    "hosted_exit76_auto_resume_failed job=%s question_id=%s",
                    job.id,
                    open_qid,
                    exc_info=True,
                )
                with transaction.atomic():
                    locked = (
                        HostedHarnessJob.no_workspace_objects.select_for_update().get(
                            id=job.id
                        )
                    )
                    if locked.state == HostedHarnessJob.State.PARKED:
                        locked_meta = dict((locked.payload or {}).get("metadata") or {})
                        locked_inputs = dict(locked_meta.get("build_inputs") or {})
                        removed = locked_inputs.pop(open_qid, None)
                        locked_meta["build_inputs"] = locked_inputs
                        if isinstance(removed, Mapping) and removed.get(
                            "agent_version_id"
                        ):
                            remaining_ids = [
                                str(entry["agent_version_id"])
                                for entry in locked_inputs.values()
                                if isinstance(entry, Mapping)
                                and entry.get("agent_version_id")
                            ]
                            if not remaining_ids:
                                locked_meta.pop("pending_agent_version_id", None)
                            elif len(remaining_ids) == 1:
                                locked_meta["pending_agent_version_id"] = remaining_ids[
                                    0
                                ]
                            else:
                                from simulate.models import AgentVersion

                                latest_id = (
                                    AgentVersion.no_workspace_objects.filter(
                                        id__in=remaining_ids,
                                        organization_id=locked.organization_id,
                                    )
                                    .order_by("-version_number", "-created_at")
                                    .values_list("id", flat=True)
                                    .first()
                                )
                                locked_meta["pending_agent_version_id"] = (
                                    str(latest_id) if latest_id else remaining_ids[-1]
                                )
                        locked.payload = {
                            **(locked.payload or {}),
                            "metadata": locked_meta,
                        }
                        locked.save(update_fields=["payload", "updated_at"])
                        job.payload = locked.payload
        return job

    def _delete_and_record(
        self,
        attempt: HostedHarnessAttempt,
        *,
        retry_pending: bool = False,
        after_provider_cleanup: Callable[[], Any] | None = None,
    ) -> HostedHarnessJob:
        from simulate.services.harness_versioning import assembly as bundle_cache

        if attempt.provider_ref:
            touch_active_slot_heartbeat_by_provider_ref(str(attempt.provider_ref))

        try:
            sandbox = self.client.get(
                str(attempt.provider_ref),
                request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
            )
        except SandboxNotFoundError:
            absent = True
        else:
            # A terminal poll normally finalized diagnostics already. Launch failures and
            # forced cancellations can reach cleanup first, so make one last bounded attempt
            # while the sandbox is still available.
            if not attempt.diagnostics_final:
                try:
                    command_id = self._entrypoint_command_id(attempt, sandbox)
                except Exception:  # noqa: BLE001 - diagnostics never block cleanup
                    command_id = None
                # A command not identified has no log to read: an earlier snapshot then
                # keeps the entrypoint log it holds.
                if command_id is not None or attempt.diagnostics_captured_at is None:
                    self._capture_diagnostics(
                        attempt, sandbox, command_id=command_id or "", final=True
                    )
            # The last moment the ledger exists: after the delete there is nothing to ask.
            _read_harness_spend(attempt, sandbox)
            _read_harness_usage(attempt, sandbox)
            absent = self.client.delete(sandbox, timeout=120, wait=True)
            if not absent:
                try:
                    self.client.get(
                        str(attempt.provider_ref),
                        request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
                    )
                except SandboxNotFoundError:
                    absent = True
        if after_provider_cleanup is not None:
            after_provider_cleanup()
        _cleanup_container_agent_companion(self.client, attempt)
        _revoke_sandbox_credentials(f"job-{attempt.job_id}")
        job = record_cleanup(
            attempt.id,
            provider_ref=str(attempt.provider_ref),
            verified_absent=absent,
            retry_pending=retry_pending,
            details={
                "provider": self.client.name,
                "deleted_at": timezone.now().isoformat(),
            },
        )
        if getattr(job, "state", None) in _ENDED_JOB_STATES or retry_pending:
            _release_remote_browser_semaphore_best_effort(job)
        if (
            attempt.state != HostedHarnessAttempt.State.SUPERSEDED
            and attempt.attempt_number >= job.current_attempt_number
        ):
            bundle_cache.release_certify_claim_best_effort(job)
        self._cleanup_conversation_runtime(job)
        return job


def _refuses_retry(status_code: object) -> bool:
    """A 4xx other than a timeout or rate limit is a decision on the request, not
    transient infrastructure: the same launch is not retried.

    Verified against the pinned SDK exception hierarchies:
    - daytona==0.207.0: DaytonaError subclasses accept ``status_code: int | None = None``.
      HTTP error subclasses carry an integer status when raised from an HTTP response;
      transport/timeout errors (DaytonaConnectionError, DaytonaTimeoutError,
      DaytonaConnectionTimeoutError, DaytonaProcessExecutionTimeoutError) default to
      ``status_code=None`` and must stay retryable.
    - e2b==2.67.1: SandboxException subclasses (including TimeoutException,
      SandboxNotRunningException, SandboxUnreachableException) default ``status_code=None``
      when no HTTP status is present, and RateLimitException / GuestUnresponsiveException /
      ServiceBusyException define no ``status_code`` parameter at all.

    Any missing or non-integer status (including ``None``) returns ``False`` so
    status-less transport and timeout errors remain retryable.
    """
    return (
        isinstance(status_code, int)
        and not isinstance(status_code, bool)
        and 400 <= status_code < 500
        and status_code not in {408, 429}
    )


def _empty_source_archive() -> bytes:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        info = tarfile.TarInfo("source")
        info.type = tarfile.DIRTYPE
        info.mode = 0o555
        tar.addfile(info)
    return archive.getvalue()


def _source_object_key(organization_id, source_id: str) -> str:
    return f"harness-sources/{organization_id}/{source_id}.tar.gz"


def _safe_source_member(raw_path: str) -> str:
    """Return a repo-relative POSIX path, rejecting traversal/absolute paths."""
    candidate = str(raw_path).strip()
    parts = candidate.split("/")
    if (
        candidate.startswith("/")
        or "\\" in candidate
        or "\x00" in candidate
        or ".." in parts
        or parts[-1] in {"", "."}
    ):
        raise HostedHarnessError(
            "source_path_invalid",
            f"invalid source path: {raw_path!r}",
            status_code=400,
        )
    # Use the same canonical name for duplicate detection and the tar header.
    return "/".join(part for part in parts if part not in {"", "."})


def _seed_contract_for(job: HostedHarnessJob) -> bytes | None:
    """The raw contract of the version the build is tied to, when the sandbox's
    agent-learning-kit can start from one; None otherwise."""
    from simulate.services.agent_contracts import (
        SEED_MAX_BYTES,
        contract_bytes,
        read_contract,
        stored_version_contract,
    )
    from simulate.services.harness_design_review import approved_seed_key
    from simulate.services.hosted_harness import frozen_build_pin

    approved_key = approved_seed_key(job)
    if not getattr(settings, "HARNESS_SEED_CONTRACT_ENABLED", False):
        if approved_key:
            raise HostedHarnessError(
                APPROVED_DESIGN_NOT_USED,
                APPROVED_DESIGN_NOT_USED_MESSAGE,
                status_code=503,
                retryable=True,
            )
        return None
    pinned = frozen_build_pin(job)
    version_id = pinned.id if pinned is not None else job.agent_version_id
    if approved_key:
        contract = read_contract(approved_key)
        if not contract:
            raise HostedHarnessError(
                "approved_design_unreadable",
                "The approved design could not be read; try the build again",
                status_code=503,
                retryable=True,
            )
    else:
        if version_id is None:
            return None
        contract = stored_version_contract(version_id)
        if not contract:
            return None
    body = contract_bytes(contract)
    if len(body) > SEED_MAX_BYTES and approved_key:
        raise HostedHarnessError(
            "design_too_large",
            "The approved design is too large to build from",
            status_code=422,
        )
    if len(body) > SEED_MAX_BYTES:
        structlog_logger.info(
            "hosted_build_not_seeded",
            job_id=str(job.id),
            agent_version_id=str(version_id),
            reason="contract_too_large",
            size_bytes=len(body),
        )
        return None
    structlog_logger.info(
        "hosted_build_seeded",
        job_id=str(job.id),
        agent_version_id=str(version_id),
    )
    return body


def _authoring_archive_for(job: HostedHarnessJob) -> bytes | None:
    """Resolve frozen world/scenario authoring inputs for the in-sandbox v2 producer.

    The directory may be an older session or a hand-authored v2 bundle; the producer adopts only
    its schema/scenarios and deterministically derives runtime topology from the newly acquired
    source. It never trusts or forwards an old manifest.
    """
    from simulate.services.harness_versioning.archives import own_authoring_key

    metadata = (job.payload or {}).get("metadata") or {}
    named = str(metadata.get("authoring_object_key") or "").strip()
    object_key = own_authoring_key(job) if named else ""
    if named and not object_key:
        # Only an archive the platform wrote for this job or its environment is read.
        raise HostedHarnessError(
            "authoring_artifacts_not_found",
            "the frozen ALK authoring artifacts could not be loaded",
            status_code=422,
        )
    if object_key:
        response = None
        try:
            response = get_private_object(object_key, client=get_storage_client())
            return response.read()
        except S3Error as exc:
            if exc.code != "NoSuchKey":
                raise
            raise HostedHarnessError(
                "authoring_artifacts_not_found",
                "the frozen ALK authoring artifacts could not be loaded",
                status_code=422,
            ) from exc
        finally:
            if response is not None:
                response.close()
                response.release_conn()

    base = getattr(settings, "ALK_HOSTED_BUNDLE_DIR", "")
    if not base:
        return None
    payload = job.payload or {}
    source = payload.get("source") or {}
    # Uploaded folders have no repository slug. ``authoring_key`` is the stable identity of the
    # frozen contract/world/scenario output produced before dispatch; a source UUID is accepted as
    # a final fallback for callers that store those outputs alongside the uploaded archive.
    candidates = (
        metadata.get("authoring_key"),
        source.get("repository"),
        metadata.get("name"),
        source.get("archive_artifact_id"),
    )
    bundle_dir = None
    root = Path(base).resolve()
    for raw in candidates:
        key = str(raw or "").strip()
        if not key or not re.fullmatch(r"[A-Za-z0-9._/-]+", key):
            continue
        candidate = (root / key.replace("/", "__")).resolve()
        if candidate.is_relative_to(root) and (candidate / "scenarios").is_dir():
            bundle_dir = candidate
            break
    if bundle_dir is None:
        return None
    # Authoring directories are long-lived developer/platform workspaces and may also contain
    # historical recordings, database data directories, logs and prior environment builds.  None
    # of those are V2 producer inputs.  Upload only the explicit authoring contract instead of
    # recursively shipping the entire workspace to every sandbox.
    files: list[Path] = []
    for name in (
        "schema.sql",
        "store.json",
        "world.sqlite",
        "collections.json",
        "contract.json",
        "simulator_prompt.md",
        "runtime-validation.json",
    ):
        path = bundle_dir / name
        if path.is_file() and not path.is_symlink():
            files.append(path)
    for directory_name in ("scenarios", "handlers", "generic-harness"):
        directory = bundle_dir / directory_name
        if directory.is_dir() and not directory.is_symlink():
            files.extend(
                path
                for path in sorted(directory.rglob("*"))
                if path.is_file() and not path.is_symlink()
            )
    max_files = 10_000
    max_bytes = 128 * 1024 * 1024
    total_bytes = sum(path.stat().st_size for path in files)
    if len(files) > max_files or total_bytes > max_bytes:
        raise HostedHarnessError(
            "authoring_artifacts_too_large",
            (
                "frozen authoring inputs exceed the hosted limit: "
                f"files={len(files)}/{max_files}, bytes={total_bytes}/{max_bytes}"
            ),
            status_code=422,
            retryable=False,
        )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for path in sorted(files):
            tar.add(path, arcname=path.relative_to(bundle_dir).as_posix())
    return archive.getvalue()


def _bundle_archive_for(job: HostedHarnessJob) -> tuple[bytes | None, dict | None]:
    """Resolve and verify a pre-authored environment-bundle.v2 for this job's source.

    Returns (tar.gz bytes, manifest dict) or (None, None). Verifies:
    - Bundle presence (manifest.json exists)
    - provenance.repository matches source.repository
    - provenance.commit matches source.commit_sha (if provided)
    - file hashes in manifest match actual files
    """
    import hashlib as _hashlib

    base = getattr(settings, "ALK_HOSTED_BUNDLE_DIR", "")
    if not base:
        return None, None
    source = (job.payload or {}).get("source") or {}
    repo = source.get("repository") or ""
    if not repo:
        return None, None
    bundle_dir = Path(base) / repo.replace("/", "__")
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        return None, None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # Verify provenance
    provenance = manifest.get("provenance") or {}
    prov_repo = provenance.get("repository") or ""
    if prov_repo and prov_repo != repo:
        raise HostedHarnessError(
            "bundle_provenance_repository_mismatch",
            f"bundle provenance repository {prov_repo!r} does not match "
            f"source repository {repo!r}",
            status_code=409,
        )
    prov_commit = provenance.get("commit") or ""
    source_commit = source.get("commit_sha") or ""
    if prov_commit and source_commit and prov_commit != source_commit:
        raise HostedHarnessError(
            "bundle_provenance_commit_mismatch",
            f"bundle provenance commit {prov_commit[:12]} does not match "
            f"source commit {source_commit[:12]}",
            status_code=409,
        )
    # Verify file hashes
    for entry in manifest.get("files") or []:
        file_path = bundle_dir / entry["path"]
        if not file_path.is_file():
            raise HostedHarnessError(
                "bundle_file_missing",
                f"bundle file {entry['path']} declared in manifest is missing",
                status_code=422,
            )
        actual_hash = _hashlib.sha256(file_path.read_bytes()).hexdigest()
        if actual_hash != entry["sha256"]:
            raise HostedHarnessError(
                "bundle_file_hash_mismatch",
                f"bundle file {entry['path']} hash mismatch",
                status_code=409,
            )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for path in sorted(bundle_dir.rglob("*")):
            if path.is_file():
                tar.add(path, arcname=path.relative_to(bundle_dir).as_posix())
    return archive.getvalue(), manifest


def _authoring_archive_command(destination: str) -> str:
    return (
        "(if [ -f /work/artifacts/build.json ]; then "
        "set -- -C /work/artifacts build.json; else set --; fi; "
        f"tar -czf {shlex.quote(destination)} "
        '--exclude=__pycache__ --exclude=./cost.json -C /work/authoring . "$@")'
    )


def pack_authoring_archive(authoring_root: Path) -> bytes:
    """Pack only the frozen ALK outputs consumed by ``bundle_author_v2``."""
    files: list[Path] = []
    for name in (
        "schema.sql",
        "store.json",
        "world.sqlite",
        "collections.json",
        "contract.json",
        "simulator_prompt.md",
        "runtime-validation.json",
        "build.json",
        "materialization_config.json",
        "sub_goals.json",
        "scenarios.json",
        "proofs.json",
        "world_seed.sql",
        "splits.json",
        "calibration.json",
    ):
        path = authoring_root / name
        if path.is_file() and not path.is_symlink():
            files.append(path)
    for directory_name in (
        "scenarios",
        "handlers",
        "generic-harness",
        "environment-bundle",
        "private",
    ):
        directory = authoring_root / directory_name
        if directory.is_dir() and not directory.is_symlink():
            files.extend(
                path
                for path in sorted(directory.rglob("*"))
                if path.is_file() and not path.is_symlink()
            )
    if not (authoring_root / "contract.json").is_file():
        raise HostedHarnessError(
            "agent_contract_missing",
            "ALK authoring completed without an agent contract",
            status_code=422,
        )
    if not (authoring_root / "scenarios").is_dir():
        raise HostedHarnessError(
            "scenario_artifacts_missing",
            "ALK authoring completed without scenario artifacts",
            status_code=422,
        )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for path in sorted(files):
            tar.add(path, arcname=path.relative_to(authoring_root).as_posix())
    return archive.getvalue()


def authored_contract(body: bytes) -> dict[str, Any]:
    """The ``contract.json`` inside a frozen authoring archive, or ``{}`` when unreadable."""
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            member = next(
                (
                    entry
                    for entry in archive.getmembers()
                    if entry.isfile()
                    and Path(entry.name).name == "contract.json"
                    and len([part for part in Path(entry.name).parts if part != "."])
                    == 1
                ),
                None,
            )
            if member is None:
                return {}
            if member.size > CONTRACT_MAX_BYTES:
                logger.warning(
                    "authored_contract_too_large size_bytes=%d max_bytes=%d",
                    member.size,
                    CONTRACT_MAX_BYTES,
                )
                return {}
            handle = archive.extractfile(member)
            if handle is None:
                return {}
            raw = handle.read(CONTRACT_MAX_BYTES + 1)
            if len(raw) > CONTRACT_MAX_BYTES:
                logger.warning(
                    "authored_contract_too_large size_bytes=%d max_bytes=%d",
                    len(raw),
                    CONTRACT_MAX_BYTES,
                )
                return {}
            contract = json.loads(raw)
    except (tarfile.TarError, ValueError, OSError, TypeError):
        return {}
    return contract if isinstance(contract, dict) else {}


def resolve_authored_connector(payload: dict[str, Any], body: bytes) -> dict[str, Any]:
    """Resolve ``auto`` only when frozen authoring evidence is unambiguous.

    Explicit user choices remain authoritative. For the repository-hosted voice lane, require
    both a voice contract and the complete LiveKit credential triplet before selecting LiveKit.
    Bundle compilation and guest dispatch then consume the same concrete connector.
    """
    resolved = dict(payload)
    agent = dict(resolved.get("agent") or {})
    if str(agent.get("connector") or "auto").lower() != "auto":
        return resolved

    contract = authored_contract(body)
    aliases = {str(alias).upper() for alias in (agent.get("secret_refs") or {})}
    required = {"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"}
    if str(contract.get("modality") or "").lower() == "voice" and required <= aliases:
        agent["connector"] = "livekit"
        resolved["agent"] = agent
    return resolved


def resolve_detected_connector(
    payload: dict[str, Any], detected_connectors: Iterable[str]
) -> dict[str, Any]:
    """Settle ``auto`` to Vapi or Retell once, at admission, from the source scan.

    Explicit user choices remain authoritative. The connector is stored only when the
    scan detected that provider and the job carries its complete credential family
    (``settled_provider_connector``); credential names alone leave ``auto``. Every
    launch then reads the stored connector and never infers one from names.
    """
    from simulate.serializers.harness_job import settled_provider_connector

    resolved = dict(payload)
    agent = dict(resolved.get("agent") or {})
    connector = settled_provider_connector(agent, detected_connectors or ())
    if connector is not None:
        agent["connector"] = connector
        resolved["agent"] = agent
    return resolved


def _provider_import_authoring_material(
    job: HostedHarnessJob, payload: dict[str, Any]
) -> tuple[dict[str, str], str]:
    """Resolve only the provider key needed for read-only imported-target inspection."""
    agent = payload.get("agent") or {}
    connector = str(agent.get("connector") or "").strip().lower()
    mode = str(agent.get("mode") or "")
    inspect_connect_only = mode == "connect_only" and connector in {
        "vapi",
        "retell",
        "retell_chat",
    }
    if mode != "provider_import" and not inspect_connect_only:
        return {}, connector
    secret_name = {
        "vapi": "VAPI_API_KEY",
        "retell": "RETELL_API_KEY",
        "retell_chat": "RETELL_API_KEY",
    }.get(connector)
    if not secret_name:
        return {}, connector
    resolved = PlatformSecretResolver().resolve(job)
    value = str(resolved.get(secret_name) or "")
    return ({secret_name: value} if value else {}), connector


# Builder-chat state the server keeps on the job; ALK rejects its basis ``token``.
_SERVER_ONLY_METADATA = (
    "test_focus",
    "conversation_checkpoints",
    "draft_saves",
    "evidence_adds",
    "design_source_selection",
    "build_source_selection",
    "build_source_pin",
    "source_review_documents",
    "design_source_pin",
    "source_review_id",
    "source_review_basis",
    "source_review_receipt",
    "assigned_source_cases",
    # Names the stored key; the launch sends the sandbox its own view (``_with_policy_endpoint``).
    "policy_endpoint",
    # Server-owned typed build question tracking; ALK receives ``build_inputs``
    # (sanitized of server-internal IDs), ``build_overrides``, and a freshly-injected
    # ``input_requests`` capability when enabled.
    "build_questions",
    "build_parked",
    "pending_agent_version_id",
    "rejected_input_requests",
    "input_requests",
    "authoring_uncertified",
    "resume_point",
    # Platform-controlled per-org ALK feature flags; stripped from guest documents and set only by the server.
    "alk_features",
    # The platform's own launch bookkeeping.
    DISPATCH_FOLLOW_UP,
    LAUNCH_GENERATION,
)


def _surface_launch_labels(
    payload: Mapping[str, Any] | None,
    *,
    contract: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Return sandbox labels (e.g. ``environment_needs="desktop"``) for E2B template routing."""
    from simulate.services.browser_surface import environment_needs_for_job

    needs = environment_needs_for_job(payload, contract=contract)
    return {"environment_needs": ",".join(needs)} if needs else {}


def _solvability_step(
    job: HostedHarnessJob,
    payload: Mapping[str, Any] | None,
) -> SandboxCommandStep | None:
    """Post-seal pass@k solvability command for non-live CUA environments.

    Requires the matching ALK image providing ``fi.alk.harness.cli solvability``
    (deploy ALK before Platform; fails loud if the CLI command is missing).
    Controlled by ``settings.ALK_CUA_SOLVABILITY_ENABLED`` (enabled by default).
    """
    if not getattr(settings, "ALK_CUA_SOLVABILITY_ENABLED", True):
        return None
    from simulate.services.browser_surface import (
        environment_needs_for_job,
        has_live_sites,
    )

    contract = authored_contract_data(job)
    if not environment_needs_for_job(payload, contract=contract):
        return None
    if has_live_sites(payload, contract=contract, is_payload=True):
        return None
    return SandboxCommandStep(
        "python -m fi.alk.harness.cli solvability "
        "--authoring /work/authoring --source /work/source "
        "--k 4 --per-category 2 --model vertex_ai/gemini-3.7-flash "
        "--budget-seconds 1800",
        harness=True,
    )


def _solvability_suite_digest(
    job: HostedHarnessJob,
    scenarios: Any,
    procedural_coverage: Mapping[str, Any],
) -> str:
    """Stable digest identifying the suite version evaluated by ``procedural_coverage``."""
    explicit = str(procedural_coverage.get("suite_digest") or "").strip()
    if explicit:
        return explicit
    suite_version_id = getattr(job, "suite_version_id", None)
    if suite_version_id:
        suite_version = getattr(job, "suite_version", None)
        suite_hash = str(getattr(suite_version, "hash", "") or "").strip()
        return suite_hash or str(suite_version_id)
    metadata = (getattr(job, "payload", None) or {}).get("metadata") or {}
    authoring_key = str(metadata.get("authoring_object_key") or "").strip()
    if authoring_key:
        return authoring_key
    keys: list[str] = []
    if isinstance(scenarios, list):
        keys = sorted(
            str(item.get("scenario_key") or item.get("name") or "").strip()
            for item in scenarios
            if isinstance(item, Mapping)
        )
    else:
        keys = sorted(
            str(k).strip()
            for k in (procedural_coverage.get("excluded") or [])
            if str(k).strip()
        )
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(keys, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )


def _archive_unsolvable_scenarios(
    job: HostedHarnessJob,
    scenarios: Any,
    procedural_coverage: Mapping[str, Any],
) -> dict[str, Any]:
    """Archive 0%-solvable (impossible) scenarios once per suite digest, chunked by ``ARCHIVE_KEYS_MAX``."""
    from simulate.services.harness_scenario_actions import (
        ARCHIVE_KEYS_MAX,
        archive_scenarios,
    )

    data = dict(procedural_coverage)
    suite_digest = _solvability_suite_digest(job, scenarios, data)
    previous = stage_output_data(job, "procedural_coverage") or {}
    if previous.get("archived_for_digest") == suite_digest:
        data["archived_for_digest"] = suite_digest
        return data
    excluded = list(
        dict.fromkeys(
            str(key).strip() for key in (data.get("excluded") or []) if str(key).strip()
        )
    )
    if not excluded:
        data["archived_for_digest"] = suite_digest
        return data
    try:
        for idx in range(0, len(excluded), ARCHIVE_KEYS_MAX):
            chunk = excluded[idx : idx + ARCHIVE_KEYS_MAX]
            archive_scenarios(job, chunk, reason="unsolvable_pass_at_k", user=None)
    except Exception:  # noqa: BLE001 - retry on next sync; never fail progress poll
        logger.warning(
            "could not archive unsolvable pass@k scenarios job=%s",
            job.id,
            exc_info=True,
        )
        return data
    data["archived_for_digest"] = suite_digest
    return data


def guest_job_document(payload: dict[str, Any]) -> dict[str, Any]:
    """A copy of the job payload without metadata only the server reads."""
    from simulate.services.browser_surface import effective_surface_metadata

    document = dict(payload)
    if isinstance(document.get("artifacts"), Mapping):
        budget = int(document["artifacts"].get("max_artifact_bytes") or 0)
        document["artifacts"] = {
            **document["artifacts"],
            "protected_evidence_bytes": protected_evidence_bytes(budget),
        }
    if (document.get("source") or {}).get("kind") == "bundle":
        # Bundle provenance stays in the platform; the guest acquires the original archive.
        document["source"] = {
            key: value
            for key, value in document["source"].items()
            if key != "bundle_artifact_id"
        }
        document["source"]["kind"] = "archive"
    has_overrides = isinstance(document.get("surface_overrides"), Mapping) and bool(
        document["surface_overrides"]
    )
    document.pop("surface_overrides", None)
    if isinstance(document.get("metadata"), dict) or has_overrides:
        merged_metadata = (
            effective_surface_metadata(payload)
            if has_overrides
            else dict(document.get("metadata") or {})
        )
        document["metadata"] = {
            key: value
            for key, value in merged_metadata.items()
            if key not in _SERVER_ONLY_METADATA
        }
        raw_build_inputs = document["metadata"].get("build_inputs")
        if isinstance(raw_build_inputs, Mapping):
            document["metadata"]["build_inputs"] = {
                qid: {k: v for k, v in entry.items() if k != "agent_version_id"}
                if isinstance(entry, Mapping)
                else entry
                for qid, entry in raw_build_inputs.items()
            }
        from simulate.services.harness_designs import is_design

        if is_design(document["metadata"]) or (
            document["metadata"].get("customization")
            and payload["metadata"].get("design_source_selection")
        ):
            design = dict(document["metadata"]["design"])
            if (payload.get("metadata") or {}).get("design_source_selection"):
                design.pop("documents", None)
            if template := design.get("template"):
                design["template"] = {
                    "environment": [
                        {"digest": item["digest"]} for item in template["environment"]
                    ],
                    "suite": {"digest": template["suite"]["digest"]},
                }
            document["metadata"]["design"] = design
    return document


def _release_remote_browser_semaphore_best_effort(job: Any) -> None:
    """Idempotently release any remote-browser semaphore lease for a settled job."""
    if job is None:
        return
    try:
        from simulate.services.remote_browser_ops import (
            release_remote_browser_semaphore_for_job,
        )

        release_remote_browser_semaphore_for_job(job)
    except Exception:  # noqa: BLE001 - best-effort; never block terminal persistence
        logger.warning(
            "remote_browser_semaphore_release_failed job=%s",
            getattr(job, "id", ""),
            exc_info=True,
        )


def prepare_dispatch_payload(
    payload: dict[str, Any],
    secrets_map: dict[str, str],
    *,
    simulator_secrets: dict[str, str] | None = None,
    browser_provider_secrets: Mapping[str, str] | None = None,
    job: Any = None,
) -> dict[str, Any]:
    """Add non-secret connector configuration derived from run-scoped secrets.

    Hosted users supply ``LIVEKIT_URL`` beside the LiveKit key pair. The target agent needs the
    uppercase environment alias, while the ALK caller contract reads lowercase
    ``agent.config.livekit_url``. Mirror only the public endpoint into the ephemeral job document;
    API keys and secret values remain exclusively in ``secrets.json`` and the stored job payload is
    never mutated.
    """
    # The browser's own bound, kept even where the sandbox's egress is not enforced.
    dispatched = _with_browser_allowed_sites(
        guest_job_document(payload),
        browser_sites_at_pin(payload),
    )
    dispatched = attach_platform_browser_provider_secret_refs(
        dispatched,
        browser_provider_secrets=browser_provider_secrets,
    )
    agent = dict(dispatched.get("agent") or {})
    # The secret values remain exclusively in the one-shot secrets file, but ALK's
    # bundle preflight still needs to know which environment names were resolved.
    # Without this names-only declaration, alternative credential groups (notably
    # uploaded Google ADC + project) are incorrectly reported as unsatisfied.
    metadata = dict(dispatched.get("metadata") or {})
    # The generic source/world/compiler/certification path is the production contract. Agent
    # providers and transports remain adapters selected later from the submitted contract; they
    # must not select a different understanding implementation.
    metadata.setdefault("generic_harness_v1", True)
    metadata["environment_value_names"] = sorted(
        {
            *(
                str(name).upper()
                for name in metadata.get("environment_value_names", [])
            ),
            *(str(name).upper() for name in secrets_map),
        }
    )
    metadata.update(url_gym.dispatch_metadata(job if job is not None else payload))
    if (
        job is not None
        and metadata.get("simulation_only")
        and not metadata.get("execution_manifest")
    ):
        manifest = execution_manifest_for_job(job)
        if manifest:
            metadata["execution_manifest"] = manifest
    dispatched["metadata"] = metadata
    config = dict(agent.get("config") or {})
    connector = str(agent.get("connector") or "").lower()
    # LiveKit targets use the customer's signaling URL. Provider-hosted voice
    # targets are dialed by our simulator and therefore use the platform-owned
    # LiveKit URL from the isolated simulator channel.
    livekit_url = (
        secrets_map.get("LIVEKIT_URL")
        if connector == "livekit"
        else (simulator_secrets or {}).get("LIVEKIT_URL")
    )
    if (
        connector in {"livekit", "vapi", "retell"}
        # Phone targets read the platform URL from simulator secrets. Mirroring
        # it into target config would violate ALK's platform-owned dialer guard.
        and not (connector in {"vapi", "retell"} and config.get("phone_number"))
        and (connector == "livekit" or not config.get("livekit_url"))
        and livekit_url
    ):
        config["livekit_url"] = livekit_url
        agent["config"] = config
        dispatched["agent"] = agent
    if job is not None:
        offered = _offered_eval_catalogue(
            job,
            seeded=bool((payload.get("metadata") or {}).get("seeded_contract")),
        )
        if offered:
            # Offered, not required: a guest that ignores it selects nothing.
            metadata = dict(dispatched.get("metadata") or {})
            metadata["available_evals"] = offered
            dispatched["metadata"] = metadata
    if isinstance((dispatched.get("metadata") or {}).get("remote_browser"), Mapping):
        from simulate.services.remote_browser_ops import (
            acquire_remote_browser_semaphore_for_job,
            check_live_web_run_budget_for_dispatch,
        )

        check_live_web_run_budget_for_dispatch(dispatched, job=job)
        if job is not None:
            acquire_remote_browser_semaphore_for_job(dispatched, job=job)
    return dispatched


def _offered_eval_catalogue(job: Any, *, seeded: bool = False) -> list[dict[str, Any]]:
    """The platform evals this job may select, filtered to its tenant and, once a contract exists, its modality.

    A build seeded from a reading is offered what the reading was, the list for no
    contract yet, or the seed no longer matches its job and the agent is read again.

    The union-and-`any` logic moved into `harness_evals.briefing_evals`, which
    is the one place that knows the list format. What stays here is the job:
    reading the authored modality off `stage_outputs`, and never failing a
    launch over a catalogue.
    """
    from simulate.services.harness_evals import (
        briefing_evals,
        is_synthetic_modality_job,
    )

    try:
        if is_synthetic_modality_job(job):
            return []
        return briefing_evals(
            job.organization,
            job.workspace,
            "" if seeded else authored_modality(job),
            artifact_level=getattr(job, "artifact_level", None),
        )
    except Exception:  # noqa: BLE001 - a catalogue is an offer; never fail a launch over it
        structlog_logger.exception(
            "harness_eval_catalogue_failed",
            job_id=str(getattr(job, "id", "") or ""),
        )
        return []


def _contract_modalities(job: Any) -> Iterator[str]:
    """The modality each of a job's authored contracts states, lowercased as written."""
    for output in job.stage_outputs or []:
        if not isinstance(output, dict) or output.get("kind") != "contract":
            continue
        data = output.get("data")
        if isinstance(data, dict) and (authored := str(data.get("modality") or "")):
            yield authored.lower()


def contract_modality(job: Any) -> str:
    """The modality a job's authored contract states, as written (a build writes ``chat``
    for a text agent); empty where none exists yet."""
    return next(_contract_modalities(job), "")


def authored_modality(job: Any) -> str:
    """Voice or text where a contract has been authored, empty where none exists yet.

    Builds write "chat" for a chat agent; it is the same modality as "text" and reads as text.
    Empty is the ordinary case at launch on a fresh run and must stay distinguishable from a
    contract that really says text, or a voice run is filtered down to the wrong catalogue.
    """
    for authored in _contract_modalities(job):
        if authored in {"chat", "text"}:
            return "text"
        if authored == "voice":
            return authored
    return ""


_REFUSAL_FILE = "/work/authoring/failure.json"
_REFUSAL_FILE_INVALID = "invalid"
FAILURE_FILE_UNREADABLE = "unreadable"


def read_failure_file(sandbox, path: str = _REFUSAL_FILE) -> Any:
    """The failure the guest wrote before exiting: None when absent, the parsed object,
    invalid, or unreadable when the read itself failed or the file is too large."""
    try:
        body = read_file_head(
            sandbox,
            path,
            _GUEST_RECORD_MAX_BYTES,
            timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
        )
    except (SandboxNotFoundError, SandboxFileNotFoundError, FileNotFoundError):
        return None
    except Exception:  # noqa: BLE001 - unknown, so never read as "no file"
        logger.warning("refusal_file_unreadable path=%s", path, exc_info=True)
        return FAILURE_FILE_UNREADABLE
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _REFUSAL_FILE_INVALID


def refusal_failure(observation: Mapping[str, Any]) -> dict[str, Any] | None:
    """The guest's declared failure, validated; None when absent or malformed."""
    from simulate.serializers.hosted_harness import HarnessFailureSerializer

    value = observation.get("refusal_file")
    if not isinstance(value, dict):
        return None
    serializer = HarnessFailureSerializer(data=value)
    if not serializer.is_valid():
        return None
    retryable = value.get("retryable", False)
    details = value.get("details", {})
    if not isinstance(retryable, bool) or not isinstance(details, dict):
        return None
    from simulate.services.harness_failure_attribution import (
        strip_untrusted_public_keys,
    )

    return {
        **strip_untrusted_public_keys(serializer.validated_data),
        "retryable": retryable,
        "details": details,
    }


def _read_harness_usage(attempt: HostedHarnessAttempt, sandbox) -> bool:
    """Recover the structured ALK journal during polling and before teardown."""
    from simulate.serializers.harness_usage import HarnessUsageRequestSerializer
    from simulate.services.harness_usage import (
        record_harness_usage,
        record_sandbox_runtime,
    )

    # Elapsed-seconds runtime ticks are not guest activity and must not suppress poll backoff.
    record_sandbox_runtime(attempt)

    try:
        body = read_file_head(
            sandbox,
            "/work/usage.json",
            _USAGE_JOURNAL_MAX_BYTES,
            timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
        )
    except Exception:
        # Early failures and older snapshots have no usage journal; an oversized one
        # is skipped the same way.
        logger.debug("usage journal unavailable attempt=%s", attempt.id, exc_info=True)
        return False
    previous_usage = attempt.usage_report
    try:
        serializer = HarnessUsageRequestSerializer(data=json.loads(body))
        serializer.is_valid(raise_exception=True)
        record_harness_usage(attempt, serializer.validated_data, emit=False)
    except Exception:
        logger.exception("could not recover usage journal attempt=%s", attempt.id)
        return False
    return attempt.usage_report != previous_usage


def _read_harness_spend(attempt: HostedHarnessAttempt, sandbox) -> None:
    """Record the guest's ledgers from a sandbox that is about to go away.

    Never raises: a leaked sandbox costs more than the figure it was holding.
    """
    cli = _read_ledger(attempt, sandbox, _AUTHORING_SPEND_PATH)
    builder = _read_ledger(attempt, sandbox, _BUILDER_SPEND_PATH)
    if cli is None and builder is None:
        logger.debug("no harness ledger to read attempt=%s", attempt.id)
        return
    try:
        job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
        _record_harness_spend(job, attempt.attempt_number, cli=cli, builder=builder)
    except Exception:  # noqa: BLE001 - see above
        logger.exception("harness ledger could not be recorded attempt=%s", attempt.id)


def _read_ledger(attempt: Any, sandbox: Any, path: str) -> dict[str, Any] | None:
    """One spend ledger from the sandbox, or None.

    No ledger is the ordinary case (an early failure, or an attempt with no builder chat), so
    it stays quiet. Any other failure is logged: the sandbox is deleted next, and its ledger
    with it.
    """
    try:
        body = read_file_head(
            sandbox,
            path,
            _GUEST_RECORD_MAX_BYTES,
            timeout=_PROVIDER_POLL_TIMEOUT_SECONDS,
        )
    except (SandboxFileNotFoundError, SandboxNotFoundError):
        return None
    except Exception:  # noqa: BLE001 - never raises; see _read_harness_spend
        logger.exception(
            "harness ledger could not be read attempt=%s path=%s", attempt.id, path
        )
        return None
    try:
        ledger = json.loads(body.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError and JSONDecodeError are both ValueErrors
        logger.exception(
            "harness ledger is not JSON attempt=%s path=%s", attempt.id, path
        )
        return None
    if not isinstance(ledger, dict):
        logger.error(
            "harness ledger is not an object attempt=%s path=%s", attempt.id, path
        )
        return None
    return ledger


def _merge_source_ledgers(
    completed: list[dict[str, Any]], current: Any
) -> dict[str, Any] | None:
    """Sum earlier restarted-process ledgers with the active ledger for one source."""
    ledgers: list[dict[str, Any]] = [
        snap for item in completed if (snap := _ledger_snapshot(item)) is not None
    ]
    current_snap = _ledger_snapshot(current)
    if current_snap is not None:
        ledgers.append(current_snap)
    if not ledgers:
        return None
    if len(ledgers) == 1:
        return ledgers[0]
    total_usd = 0.0
    unpriced_turns = 0
    stages: list[dict[str, Any]] = []
    seen_names: set[str | None] = set()
    for idx, ledger in enumerate(ledgers):
        total_usd += float(ledger.get("total_usd") or 0.0)
        unpriced_turns += int(ledger.get("unpriced_turns") or 0)
        for stage in ledger.get("stages") or []:
            stage_name = stage.get("stage")
            if stage_name in seen_names:
                unique_name = f"{stage_name}#r{idx}"
                while unique_name in seen_names:
                    unique_name = f"{unique_name}_"
                seen_names.add(unique_name)
                stages.append({**stage, "stage": unique_name})
            else:
                seen_names.add(stage_name)
                stages.append(stage)
    return {
        "total_usd": round(total_usd, 6),
        "unpriced_turns": unpriced_turns,
        "stages": stages,
    }


def _combined_spend(cli: Any, builder: Any) -> dict[str, Any] | None:
    """One attempt's spend from the build CLI's ledger and the builder chat's.

    A stage both ledgers name keeps the chat's under a ``chat:`` prefix: billing prices each
    stage once by name. Repeated snapshots within a source retain the same name.
    """
    if not isinstance(builder, dict):
        return cli if isinstance(cli, dict) else None
    if not isinstance(cli, dict):
        return builder
    try:
        taken = {stage.get("stage") for stage in cli.get("stages") or []}
        renamed = {}
        builder_stages = []
        for stage in builder.get("stages") or []:
            name = stage.get("stage")
            # Never turn an absent/blank stage name into a billable "chat:None".
            if isinstance(name, str) and name.strip():
                if name not in renamed:
                    candidate = name
                    while candidate in taken:
                        candidate = f"chat:{candidate}"
                    renamed[name] = candidate
                    taken.add(candidate)
                stage = {**stage, "stage": renamed[name]}
            builder_stages.append(stage)
        return {
            "total_usd": float(cli.get("total_usd") or 0.0)
            + float(builder.get("total_usd") or 0.0),
            "unpriced_turns": int(cli.get("unpriced_turns") or 0)
            + int(builder.get("unpriced_turns") or 0),
            "stages": [
                *(cli.get("stages") or []),
                *builder_stages,
            ],
        }
    except (AttributeError, TypeError, ValueError):
        logger.exception("harness ledgers could not be combined")
        return cli


def _ledger_snapshot(ledger: Any) -> dict[str, Any] | None:
    """The part of a spend ledger the job keeps, or None when it is not a usable ledger."""
    if not isinstance(ledger, dict):
        return None
    try:
        total = float(ledger.get("total_usd") or 0.0)
        unpriced = int(ledger.get("unpriced_turns") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(total) or total < 0 or unpriced < 0:
        return None
    stages = ledger.get("stages") or []
    # _combined_spend reads every stage's name, so a stage it cannot read must not be kept.
    if not isinstance(stages, list):
        return None
    usable = [
        {
            **stage,
            "stage": stage["stage"].strip()
            if isinstance(stage.get("stage"), str)
            else None,
        }
        for stage in stages
        if isinstance(stage, dict) and isinstance(stage.get("stage"), (str, type(None)))
    ]
    if stages and not usable:
        return None
    stages = usable
    return {"total_usd": total, "unpriced_turns": unpriced, "stages": stages}


_STAGE_MONOTONIC_COUNTERS = (
    "tokens_in",
    "tokens_out",
    "tokens_cached",
    "usd",
    "turns",
)


def _snapshot_regressed(snapshot: dict[str, Any], kept: dict[str, Any]) -> bool:
    """Return True when a fresh ledger read shows a reset relative to ``kept``."""
    if snapshot["total_usd"] < kept["total_usd"]:
        return True
    if snapshot["unpriced_turns"] < kept["unpriced_turns"]:
        return True
    kept_stages = {
        stage.get("stage"): stage
        for stage in kept.get("stages") or []
        if isinstance(stage, dict)
    }
    fresh_stages = {
        stage.get("stage"): stage
        for stage in snapshot.get("stages") or []
        if isinstance(stage, dict)
    }
    for stage_name, kept_stage in kept_stages.items():
        fresh_stage = fresh_stages.get(stage_name)
        if fresh_stage is None:
            return True
        for counter in _STAGE_MONOTONIC_COUNTERS:
            if counter not in kept_stage:
                continue
            try:
                kept_val = float(kept_stage.get(counter) or 0)
                fresh_val = float(fresh_stage.get(counter) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if fresh_val < kept_val:
                return True
    return False


def _record_harness_spend(
    job: HostedHarnessJob,
    attempt_number: int = 1,
    *,
    cli: Any = None,
    builder: Any = None,
) -> bool:
    """Keep the harness's own cost on the job, per attempt, and total across attempts.

    Per attempt because a retry's ledger starts at zero, so attempts are summed rather than
    maxed. The build CLI's ledger and the builder chat's are kept apart (``sources``): a read
    that fails or finds no ledger leaves that ledger's last good snapshot. A snapshot with
    fewer stage tokens than the kept one is a restarted process: the kept ledger is archived
    in ``completed_sources`` and still billed. Token counts, not guest totals or prices,
    decide this, so the poll never reads the billing configuration.
    """
    from simulate.services.harness_usage import authoring_ledger_rank

    fresh = {
        name: snapshot
        for name, ledger in (("cli", cli), ("builder", builder))
        if (snapshot := _ledger_snapshot(ledger)) is not None
    }
    if not fresh:
        return False
    key = str(int(attempt_number or 1))
    # Re-read under the lock so a refusal or another attempt's entry written meanwhile is kept.
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        recorded = metadata.get("harness_spend")
        attempts = (
            dict((recorded or {}).get("attempts") or {})
            if isinstance(recorded, dict)
            else {}
        )
        existing_chat_ledgers = (
            dict(recorded["chat_sandbox_ledgers"])
            if isinstance(recorded, dict)
            and isinstance(recorded.get("chat_sandbox_ledgers"), dict)
            and recorded["chat_sandbox_ledgers"]
            else None
        )
        mine = attempts.get(key)
        mine = mine if isinstance(mine, dict) else {}
        held = mine.get("sources")
        sources = dict(held) if isinstance(held, dict) else {}
        raw_completed = mine.get("completed_sources")
        completed_sources: dict[str, list[dict[str, Any]]] = {}
        if isinstance(raw_completed, dict):
            for src_name, items in raw_completed.items():
                if isinstance(items, list):
                    valid_items = [
                        snap
                        for item in items
                        if (snap := _ledger_snapshot(item)) is not None
                    ]
                    if valid_items:
                        completed_sources[src_name] = valid_items
        for name, snapshot in fresh.items():
            kept = _ledger_snapshot(sources.get(name))
            if kept is None:
                sources[name] = snapshot
            elif authoring_ledger_rank(snapshot) < authoring_ledger_rank(
                kept
            ) or _snapshot_regressed(snapshot, kept):
                # Fewer stage tokens, a lower total, fewer unpriced turns, or regressed
                # stage counters indicate the in-sandbox process restarted with a fresh
                # ledger; archive the earlier ledger so its spend and token evidence stay
                # billed. Ranking on token counts keeps the poll pricing-free, and a forged
                # guest total cannot replace billable stages with an empty ledger.
                completed_sources.setdefault(name, []).append(kept)
                sources[name] = snapshot
            else:
                sources[name] = snapshot
        cli_merged = _merge_source_ledgers(
            completed_sources.get("cli") or [], sources.get("cli")
        )
        builder_merged = _merge_source_ledgers(
            completed_sources.get("builder") or [], sources.get("builder")
        )
        spend = _combined_spend(cli_merged, builder_merged)
        if spend is None:
            return False
        total = float(spend.get("total_usd") or 0.0)
        if not isinstance(held, dict):
            # Recorded before the ledgers were kept apart: only a combined figure to beat.
            try:
                if authoring_ledger_rank(mine) > authoring_ledger_rank(spend):
                    return False
            except (TypeError, ValueError):
                pass
        attempt_entry: dict[str, Any] = {
            "total_usd": round(total, 6),
            "unpriced_turns": int(spend.get("unpriced_turns") or 0),
            "stages": spend.get("stages") or [],
            "sources": sources,
        }
        if completed_sources:
            attempt_entry["completed_sources"] = completed_sources
        attempts[key] = attempt_entry
        updated_spend: dict[str, Any] = {
            "total_usd": round(
                sum(float(one.get("total_usd") or 0.0) for one in attempts.values()),
                6,
            ),
            "unpriced_turns": sum(
                int(one.get("unpriced_turns") or 0) for one in attempts.values()
            ),
            "attempts": attempts,
        }
        if existing_chat_ledgers:
            updated_spend["chat_sandbox_ledgers"] = existing_chat_ledgers
        if recorded == updated_spend:
            return False
        metadata["harness_spend"] = updated_spend
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    job.payload = locked.payload
    job.updated_at = locked.updated_at
    return True


def _record_chat_sandbox_spend(
    job: HostedHarnessJob,
    sandbox_ref: str,
    *,
    cli: Any = None,
    builder: Any = None,
) -> bool:
    """Persist a chat-only sandbox's guest ledgers in a non-billed job-level audit map.

    Chat-only sandbox turns are already billed once per turn by ``bill_builder_turn``
    (``HostedHarnessBuilderTurnUsage``). Storing the guest ledger under
    ``harness_spend.chat_sandbox_ledgers[sandbox_ref]`` keeps the audit snapshot
    idempotent across retries and attempt numbers without folding it into billed
    ``attempts[N]`` stages or totals.
    """
    from simulate.services.harness_usage import authoring_ledger_rank

    fresh = {
        name: snapshot
        for name, ledger in (("cli", cli), ("builder", builder))
        if (snapshot := _ledger_snapshot(ledger)) is not None
    }
    if not fresh:
        return False
    ref_key = str(sandbox_ref or "").strip()
    if not ref_key:
        return False
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        recorded = metadata.get("harness_spend")
        attempts = (
            dict((recorded or {}).get("attempts") or {})
            if isinstance(recorded, dict)
            else {}
        )
        raw_chat = (
            recorded.get("chat_sandbox_ledgers") if isinstance(recorded, dict) else None
        )
        chat_ledgers = dict(raw_chat) if isinstance(raw_chat, dict) else {}
        existing = chat_ledgers.get(ref_key)
        held = existing.get("sources") if isinstance(existing, dict) else None
        sources = dict(held) if isinstance(held, dict) else {}
        for name, snapshot in fresh.items():
            kept = _ledger_snapshot(sources.get(name))
            if kept is None:
                sources[name] = snapshot
            elif authoring_ledger_rank(snapshot) >= authoring_ledger_rank(kept):
                sources[name] = snapshot
        combined = _combined_spend(sources.get("cli"), sources.get("builder"))
        if combined is None:
            return False
        chat_ledgers[ref_key] = {
            "total_usd": round(float(combined.get("total_usd") or 0.0), 6),
            "unpriced_turns": int(combined.get("unpriced_turns") or 0),
            "stages": combined.get("stages") or [],
            "sources": sources,
        }
        updated_spend: dict[str, Any] = {
            "total_usd": round(
                sum(float(one.get("total_usd") or 0.0) for one in attempts.values()),
                6,
            ),
            "unpriced_turns": sum(
                int(one.get("unpriced_turns") or 0) for one in attempts.values()
            ),
            "attempts": attempts,
            "chat_sandbox_ledgers": chat_ledgers,
        }
        if recorded == updated_spend:
            return False
        metadata["harness_spend"] = updated_spend
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    job.payload = locked.payload
    job.updated_at = locked.updated_at
    return True


def all_actors(actors_file: Any) -> dict[str, Any] | None:
    """Every actor in the environment's one `actors.json`, speaking or acting only through the world, in the shape the
    actor list stage output keeps: the scenarios list and drawer name each one, channel or not."""
    if not isinstance(actors_file, dict):
        return None
    return {
        "call_actors": [
            one for one in actors_file.get("actors") or [] if isinstance(one, dict)
        ]
    }


def call_actors_summary(listing: dict[str, Any]) -> str:
    """The stage output's one-line summary of the environment's actor list."""
    count = len(listing.get("call_actors") or [])
    return f"{count} actor" + ("" if count == 1 else "s")


def scenarios_to_build(job: HostedHarnessJob, build_yield: Any = None) -> int:
    """What a build finishes with: the count it asked for, or fewer when its yield says the agent supports only that
    many distinct cases."""
    asked = int(job.scenario_count or 0)
    supports = build_yield.get("supports") if isinstance(build_yield, dict) else None
    try:
        cases = int((supports or {}).get("cases") or 0)
    except (AttributeError, TypeError, ValueError):
        cases = 0
    return min(asked, cases) if asked and cases > 0 else asked


def _is_empty_environment_draft(environment: Mapping[str, Any] | None) -> bool:
    """Return True when an environment snapshot has no populated runtime components yet."""
    if not isinstance(environment, Mapping):
        return True
    return all(
        environment.get(field) in (None, "", [], {})
        for field in ("services", "readiness", "capabilities", "configuration_names")
    )


def authoring_stage_outputs(
    contract: Any,
    environment: Any,
    scenarios: Any,
    bundle: Any = None,
    sub_goals: Any = None,
    build_output: Any = None,
    certification: Any = None,
    repair_history: Any = None,
    action_certification: Any = None,
    coverage: Any = None,
    call_actors: Any = None,
    build_yield: Any = None,
    source_model: Any = None,
    tool_certification: Any = None,
    cua_certification: Mapping[str, Any] | None = None,
    procedural_coverage: Mapping[str, Any] | None = None,
    url_gym_provenance: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build the complete, secret-safe snapshots shown by the hosted-run UI."""
    outputs: list[dict[str, Any]] = []
    if isinstance(contract, dict):
        tools = contract.get("tools") or []
        safe_contract = _secret_safe(contract)
        prompt = contract.get("system_prompt")
        if (
            not has_verified_system_prompt(safe_contract)
            or safe_contract.get("system_prompt") != prompt
        ):
            safe_contract.pop("system_prompt", None)
            safe_contract.pop("system_prompt_origin", None)
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "kind": "contract",
                "title": "Agent contract",
                "summary": f"{len(tools)} tools · {contract.get('modality') or 'unknown'} modality",
                "data": safe_contract,
            }
        )
    if isinstance(environment, dict) or isinstance(bundle, dict):
        was_empty_draft = _is_empty_environment_draft(environment)
        environment_data = dict(environment or {})
        if isinstance(bundle, dict):
            for key, value in bundle.items():
                current = environment_data.get(key)
                if key not in environment_data or (
                    current in (None, "", [], {}) and value not in (None, "", [], {})
                ):
                    environment_data[key] = value
            if bundle.get("runtime") and (
                not environment_data.get("runtime") or was_empty_draft
            ):
                environment_data["runtime"] = bundle["runtime"]
            if not environment_data.get("services"):
                bundle_services = [
                    process.get("name")
                    for process in (bundle.get("processes") or [])
                    if isinstance(process, dict) and process.get("name")
                ]
                if bundle_services:
                    environment_data["services"] = bundle_services
            if not environment_data.get("configuration_names"):
                bundle_config_names = _bundle_configuration_names(bundle)
                if bundle_config_names:
                    environment_data["configuration_names"] = bundle_config_names
            environment_data["bundle_manifest"] = bundle
        services = environment_data.get("services") or []
        processes = (bundle or {}).get("processes") if isinstance(bundle, dict) else []
        described = len(services) or len(processes or [])
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000002",
                "kind": "environment",
                "title": "Execution environment",
                "summary": f"{described} runtime components described",
                "data": _secret_safe(environment_data),
            }
        )
    if isinstance(scenarios, list):
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000003",
                "kind": "scenarios",
                "title": "Generated scenarios",
                "summary": f"{len(scenarios)} grounded scenarios",
                "data": _secret_safe(scenarios),
            }
        )
    if isinstance(sub_goals, dict):
        goals = sub_goals.get("sub_goals") or []
        suite = sub_goals.get("suite_evals") or []
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000004",
                "kind": "sub_goals",
                "title": "Sub-goal catalogue",
                "summary": f"{len(goals)} sub-goals · {len(suite)} suite evals",
                "data": _secret_safe(sub_goals),
            }
        )
    # Sent even when emptied, so a list read on an earlier poll does not outlive it.
    if isinstance(call_actors, dict):
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000007",
                "kind": "call_actors",
                "title": "Actors",
                "summary": call_actors_summary(call_actors),
                "data": _secret_safe(call_actors),
            }
        )
    stores = _seeded_stores(build_output)
    if stores:
        tables = sum(len(store["tables"]) for store in stores)
        rows = sum(store["total_rows"] for store in stores)
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000005",
                "kind": "stores",
                "title": "Seeded world state",
                "summary": f"{tables} tables · {rows} rows",
                "data": stores,
            }
        )
    if isinstance(coverage, dict):
        placed = coverage.get("placed")
        total = coverage.get("scenarios")
        axes = coverage.get("axes") or {}
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000006",
                "kind": "coverage",
                "title": "Coverage",
                "summary": f"{placed} of {total} placed across {len(axes)} axes",
                "data": _secret_safe(coverage),
            }
        )
    if isinstance(build_yield, dict):
        # ALK's `generic-harness/yield.json`: what the build was asked for, what runs, what is held and why,
        # and, when that is fewer than were asked for, how many distinct cases the agent supports and why.
        supports = build_yield.get("supports")
        supports = supports if isinstance(supports, dict) else {}
        summary = "; ".join(
            str(line)
            for line in (build_yield.get("line"), supports.get("line"))
            if line
        )
        if supports.get("why"):
            summary = (
                f"{summary}. {supports['why']}" if summary else str(supports["why"])
            )
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000008",
                "kind": "yield",
                "title": "Runnable cases",
                "summary": summary,
                "data": _secret_safe(
                    {
                        field: build_yield.get(field)
                        for field in (
                            "asked",
                            "runnable",
                            "cases",
                            "held",
                            "line",
                            "rounds",
                            "supports",
                        )
                    }
                ),
            }
        )
    if isinstance(certification, dict):
        status = str(certification.get("status") or "unknown")
        repairs = (
            (repair_history or {}).get("results")
            if isinstance(repair_history, dict)
            else []
        )
        actions = (
            (action_certification or {}).get("actions")
            if isinstance(action_certification, dict)
            else []
        )
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-000000000006",
                "kind": "certification",
                "title": "Environment certification",
                "summary": f"{status} · {len(repairs or [])} repairs · {len(actions or [])} action probes",
                "data": _secret_safe(
                    {
                        "certificate": certification,
                        "repair_history": repair_history or {},
                        "action_certification": action_certification or {},
                    }
                ),
            }
        )
    for kind, title, document, version, identifier in (
        (
            "source_model",
            "Source schema",
            source_model,
            "futureagi.source-model.v2",
            "a",
        ),
        (
            "tool_certification",
            "Tool certification",
            tool_certification,
            "futureagi.tool-certification.v1",
            "9",
        ),
    ):
        if not isinstance(document, dict) or document.get("schema_version") != version:
            continue
        if not isinstance(
            document.get("tables" if kind == "source_model" else "tools"), list
        ):
            continue
        content = {
            key: value for key, value in document.items() if key != "fingerprint"
        }
        encoded = json.dumps(
            content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        if (
            document.get("fingerprint")
            != "sha256:" + hashlib.sha256(encoded).hexdigest()
        ):
            continue
        outputs.append(
            {
                "id": f"00000000-0000-0000-0000-00000000000{identifier}",
                "kind": kind,
                "title": title,
                "summary": "",
                "data": _secret_safe(document),
            }
        )
    if isinstance(cua_certification, Mapping):
        from simulate.services.browser_surface import (
            is_cua_certification_passed,
            normalize_cua_certification,
        )

        normalized_cert = normalize_cua_certification(cua_certification)
        total = normalized_cert["total_checks"] if normalized_cert is not None else 0
        passed = normalized_cert["passed_count"] if normalized_cert is not None else 0
        cert_status = (
            "certified"
            if is_cua_certification_passed(cua_certification)
            else "uncertified"
        )
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-00000000000b",
                "kind": "cua_certification",
                "title": "CUA certification",
                "summary": f"{cert_status} · {passed}/{total} checks passed",
                "data": _secret_safe(dict(cua_certification)),
            }
        )
    if isinstance(procedural_coverage, Mapping):
        kept = procedural_coverage.get("kept_count")
        evaluated = (
            procedural_coverage.get("total_evaluated")
            if procedural_coverage.get("total_evaluated") is not None
            else procedural_coverage.get("total_variants")
        )
        skipped = procedural_coverage.get("skipped")
        proc_summary = (
            f"skipped ({skipped})" if skipped else f"{kept or 0}/{evaluated or 0} kept"
        )
        outputs.append(
            {
                "id": "00000000-0000-0000-0000-00000000000c",
                "kind": "procedural_coverage",
                "title": "Solvability coverage",
                "summary": proc_summary,
                "data": _secret_safe(dict(procedural_coverage)),
            }
        )
    if block := url_gym.build_stage_output_block(url_gym_provenance):
        outputs.append(block)
    return outputs


def _seeded_stores(build_output: Any) -> list[dict[str, Any]]:
    """The tables each built store holds, from the sealed build output.

    ``build.json`` records a baseline per store, and ``row_counts`` is populated
    for postgres stores only, so a store backed by anything else contributes no
    tables rather than a row of zeroes. Only identifiers and counts are carried;
    the digests and baseline references stay in the artifact, since nothing in
    the UI reads them and they say where the sealed data lives.
    """
    records = build_output.get("stores") if isinstance(build_output, dict) else None
    stores: list[dict[str, Any]] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        counts = record.get("row_counts")
        tables = [
            {"name": str(name), "rows": rows, "internal": name in INTERNAL_TABLES}
            for name, rows in sorted((counts or {}).items())
            if type(rows) is int and rows >= 0
        ]
        if not tables:
            continue
        stores.append(
            {
                "capability": str(record.get("capability") or ""),
                "engine": str(record.get("engine") or ""),
                "strategy": str(record.get("strategy") or ""),
                "tables": tables,
                "total_rows": sum(table["rows"] for table in tables),
            }
        )
    return stores


def authoring_stage_outputs_from_archive(
    body: bytes, *, scenario_limit: int | None = None, job: Any = None
) -> list[dict[str, Any]]:
    """Read only the bounded JSON snapshots from a sealed authoring archive."""
    from simulate.constants.url_gym import URL_GYM_PROVENANCE_FILENAME

    documents: dict[str, Any] = {}
    scenario_documents: list[dict[str, Any]] = []
    wanted = {
        "contract.json",
        "environment.json",
        "scenarios.json",
        "sub_goals.json",
        "actors.json",
        "certification.json",
        "repair-history.json",
        "action-certification.json",
        "coverage.json",
        "yield.json",
        "source-model.json",
        "tool-certification.json",
        "cua-certification.json",
        "procedural-coverage.json",
        URL_GYM_PROVENANCE_FILENAME,
        "build.json",
    }
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive.getmembers():
            path = Path(member.name)
            name = path.name
            is_scenario = (
                name == "scenario.json"
                and len(path.parts) >= 3
                and path.parts[-3] == "scenarios"
            )
            evidence_paths = {
                "source-model.json": {("generic-harness", name), (name,)},
                "tool-certification.json": {("generic-harness", name), (name,)},
                "cua-certification.json": {("generic-harness", name), (name,)},
                "procedural-coverage.json": {("generic-harness", name), (name,)},
                URL_GYM_PROVENANCE_FILENAME: {("generic-harness", name), (name,)},
                "build.json": {("artifacts", name), (name,)},
            }
            if (
                (name not in wanted and not is_scenario)
                or not member.isfile()
                or member.size > 8 * 1024 * 1024
                or (
                    name in evidence_paths
                    and _archive_parts(member.name) not in evidence_paths[name]
                )
            ):
                continue
            source = archive.extractfile(member)
            if source is None:
                continue
            try:
                value = json.loads(source.read().decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if is_scenario and isinstance(value, dict):
                value = dict(value)
                value.setdefault("scenario_key", path.parts[-2])
                scenario_documents.append(value)
            else:
                documents[name] = value
    scenarios = documents.get("scenarios.json")
    if isinstance(scenarios, list) and scenario_documents:
        from simulate.services.harness_releases import _merge_scenario_media_metadata

        per_scenario_by_key = {
            str(item.get("scenario_key") or item.get("key") or "").strip(): item
            for item in scenario_documents
            if isinstance(item, Mapping)
        }
        enriched_stage_scenarios: list[Any] = []
        for entry in scenarios:
            if isinstance(entry, Mapping):
                entry_key = str(
                    entry.get("scenario_key") or entry.get("key") or ""
                ).strip()
                per_doc = per_scenario_by_key.get(entry_key)
                if per_doc is not None:
                    enriched_stage_scenarios.append(
                        _merge_scenario_media_metadata(entry, per_doc)
                    )
                    continue
            enriched_stage_scenarios.append(entry)
        scenarios = enriched_stage_scenarios
    elif not isinstance(scenarios, list) and scenario_documents:
        scenarios = sorted(
            scenario_documents,
            key=lambda scenario: str(scenario.get("scenario_key") or ""),
        )
    if isinstance(scenarios, list) and scenario_limit is not None:
        scenarios = scenarios[: max(0, scenario_limit)]
    return authoring_stage_outputs(
        documents.get("contract.json"),
        documents.get("environment.json"),
        scenarios,
        sub_goals=documents.get("sub_goals.json"),
        certification=documents.get("certification.json"),
        repair_history=documents.get("repair-history.json"),
        action_certification=documents.get("action-certification.json"),
        coverage=documents.get("coverage.json"),
        call_actors=all_actors(documents.get("actors.json")),
        build_yield=documents.get("yield.json"),
        source_model=documents.get("source-model.json"),
        tool_certification=documents.get("tool-certification.json"),
        build_output=documents.get("build.json"),
        cua_certification=documents.get("cua-certification.json"),
        procedural_coverage=documents.get("procedural-coverage.json"),
        url_gym_provenance=url_gym.build_stage_output_from_archive(
            job, documents.get(URL_GYM_PROVENANCE_FILENAME)
        ),
    )


def authoring_content_digest(body: bytes) -> str:
    """Stable revision of files a Run can consume, ignoring chat-only state."""
    entries: list[tuple[str, bytes]] = []
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive.getmembers():
            parts = _archive_parts(member.name)
            if (
                not member.isfile()
                or not parts
                or parts[0].startswith(".")
                or parts == ("cost.json",)
                or "__pycache__" in parts
            ):
                continue
            source = archive.extractfile(member)
            if source is not None:
                entries.append(("/".join(parts), source.read()))
    digest = hashlib.sha256()
    for path, data in sorted(entries):
        encoded = path.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return f"sha256:{digest.hexdigest()}"


AUTHORING_BASIS_FILE = ".futureagi-authoring-basis.json"
# Which unsaved changes a chat workspace was composed from: a random token only.
DRAFT_BASIS_FILE = ".futureagi-draft-basis.json"
# Root files the platform writes into a chat workspace; never carried from a checkpoint.
_STAMPED_FILES = (AUTHORING_BASIS_FILE, ".futureagi-published.json", DRAFT_BASIS_FILE)


def _with_root_json(body: bytes, name: str, value: dict[str, str]) -> bytes:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    out = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as source,
        gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as target,
    ):
        for member in source.getmembers():
            if _archive_parts(member.name) == (name,):
                continue
            target.addfile(
                member, source.extractfile(member) if member.isfile() else None
            )
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o600
        target.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _root_json_value(body: bytes, name: str, key: str) -> str:
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
        for member in archive.getmembers():
            if _archive_parts(member.name) != (name,):
                continue
            source = archive.extractfile(member) if member.isfile() else None
            if source is None:
                return ""
            try:
                value = json.loads(source.read().decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return ""
            return str((value or {}).get(key) or "")
    return ""


def with_authoring_basis(body: bytes, revision: str) -> bytes:
    """Stamp the environment revision a chat workspace was built from."""
    return _with_root_json(body, AUTHORING_BASIS_FILE, {"authoring_revision": revision})


def authoring_basis(body: bytes) -> str:
    """The environment revision a chat workspace declares it was built from."""
    return _root_json_value(body, AUTHORING_BASIS_FILE, "authoring_revision")


def with_draft_basis(body: bytes, token: str) -> bytes:
    """Stamp the composition of unsaved changes a chat workspace was built from."""
    return _with_root_json(body, DRAFT_BASIS_FILE, {"token": token})


def draft_basis_token(body: bytes) -> str:
    """The composition of unsaved changes a chat workspace declares it was built from."""
    return _root_json_value(body, DRAFT_BASIS_FILE, "token")


# A run replays these byte for byte against their sealed manifests, so an edit never touches them.
_SEALED_ARCHIVE_ROOTS = frozenset({"environment-bundle", "generic-harness"})


def _scenario_token(value: object) -> str:
    """One spelling for a scenario's folder, name and key: the one ``harness_starting_records.scenario_token``."""
    from simulate.services.harness_starting_records import scenario_token

    return scenario_token(str(value or ""))


def _suite_tokens(suite: list[dict]) -> set[str]:
    return {
        token
        for one in suite
        for field in ("name", "scenario_key", "folder")
        if (token := _scenario_token(one.get(field)))
    }


def _document_tokens(folder: str, document: object) -> set[str]:
    tokens = {_scenario_token(folder)}
    if isinstance(document, dict):
        tokens |= {
            _scenario_token(document.get(field)) for field in ("name", "scenario_key")
        }
    return tokens - {""}


def _scenario_folder_kept(folder: str, document: object, tokens: set[str]) -> bool:
    """A folder goes only when its own scenario.json names a scenario the suite no longer has."""
    if not isinstance(document, dict):
        return True
    return bool(_document_tokens(folder, document) & tokens)


def _edit_for(folder: str, document: object, suite: list[dict]) -> dict | None:
    own = _document_tokens(folder, document)
    return next(
        (
            one
            for one in suite
            if {_scenario_token(one.get(field)) for field in ("name", "scenario_key")}
            & own
        ),
        None,
    )


def _provider_profile_bytes(agent_version: Any) -> bytes | None:
    if agent_version is None:
        return None
    from simulate.services.provider_profile import profile_bytes_for_version

    return profile_bytes_for_version(agent_version)


def _read_connected_profile(job: HostedHarnessJob) -> None:
    from simulate.services.hosted_harness import frozen_build_pin
    from simulate.services.provider_profile import profile_for_version

    if ((job.payload or {}).get("source") or {}).get("kind") != "provider":
        return
    version = frozen_build_pin(job) or job.agent_version
    if version is not None:
        profile_for_version(version, at_build=True)


def _seed_profile_for(job: HostedHarnessJob) -> bytes | None:
    from simulate.services.hosted_harness import frozen_build_pin

    if ((job.payload or {}).get("source") or {}).get("kind") != "provider":
        return None
    pinned = frozen_build_pin(job)
    return _provider_profile_bytes(pinned if pinned is not None else job.agent_version)


def _live_sandbox_refs(job: HostedHarnessJob) -> set[str]:
    """Every live authoring or chat sandbox of the job's environment."""
    environment = job.environment or job
    job_ids = [
        environment.id,
        *environment.simulation_runs.values_list("id", flat=True),
    ]
    refs = set(
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation__job_id__in=job_ids,
            state__in=(
                HostedHarnessConversationLease.State.STARTING,
                HostedHarnessConversationLease.State.ACTIVE,
            ),
        ).values_list("provider_ref", flat=True)
    )
    attempt = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            job=job, attempt_number=job.current_attempt_number
        )
        .exclude(provider_ref__isnull=True)
        .exclude(
            state__in=(
                HostedHarnessAttempt.State.FAILED,
                HostedHarnessAttempt.State.SUPERSEDED,
                HostedHarnessAttempt.State.CLEANING_UP,
            )
        )
        .first()
    )
    if attempt is not None and attempt.provider_ref:
        refs.add(attempt.provider_ref)
    return {str(ref) for ref in refs if ref}


def push_provider_profile_into_live_sandbox(
    job: HostedHarnessJob, agent_version: Any
) -> bool:
    """Put a version's provider definition into every live workspace of the
    environment, so a rebuild onto it reads the agent as that version holds it."""
    profile = _provider_profile_bytes(agent_version)
    if profile is None:
        return False
    refs = _live_sandbox_refs(job)
    if not refs:
        return False
    client = HostedHarnessGateway().client
    delivered = False
    for ref in refs:
        try:
            sandbox = client.get(ref, request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS)
            sandbox.fs.upload_file(profile, _PROVIDER_PROFILE_PATH)
            delivered = True
        except Exception:  # noqa: BLE001 - a stopped guest is the ordinary case
            logger.warning(
                "provider_profile_not_delivered job=%s provider_ref=%s",
                job.id,
                ref,
                exc_info=True,
            )
    logger.info(
        "provider_profile_pushed job=%s agent_version=%s sandboxes=%d delivered=%s",
        job.id,
        getattr(agent_version, "id", None),
        len(refs),
        delivered,
    )
    return delivered


def push_scenarios_into_live_sandbox(job: HostedHarnessJob, suite: list[dict]) -> bool:
    """Land an edited suite in every live authoring or chat workspace."""
    environment = job.environment or job
    job_ids = [
        environment.id,
        *environment.simulation_runs.filter(
            evidence_drafting__isnull=True, evidence_reproducing__isnull=True
        ).values_list("id", flat=True),
    ]
    refs = set(
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation__job_id__in=job_ids,
            state__in=(
                HostedHarnessConversationLease.State.STARTING,
                HostedHarnessConversationLease.State.ACTIVE,
            ),
        ).values_list("provider_ref", flat=True)
    )
    attempt = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            job=job, attempt_number=job.current_attempt_number
        )
        .exclude(provider_ref__isnull=True)
        .exclude(
            state__in=(
                HostedHarnessAttempt.State.FAILED,
                HostedHarnessAttempt.State.SUPERSEDED,
                HostedHarnessAttempt.State.CLEANING_UP,
            )
        )
        .first()
    )
    if attempt is not None and attempt.provider_ref:
        refs.add(attempt.provider_ref)
    if not refs:
        return False

    client = HostedHarnessGateway().client
    delivered = False
    for ref in refs:
        try:
            sandbox = client.get(
                str(ref), request_timeout=_PROVIDER_POLL_TIMEOUT_SECONDS
            )
            _push_scenarios_to_sandbox(sandbox, suite)
            delivered = True
        except Exception:  # noqa: BLE001 - a stopped guest is the ordinary case
            logger.warning(
                "could not deliver edited suite to live workspace job=%s provider_ref=%s",
                job.id,
                ref,
                exc_info=True,
            )
    return delivered


def _push_scenarios_to_sandbox(sandbox: Any, suite: list[dict]) -> None:
    tokens = _suite_tokens(suite)
    listed = sandbox.process.exec(
        "ls -1 /work/authoring/scenarios 2>/dev/null", timeout=60
    )
    present = sorted(name for name in (listed.result or "").split() if name)
    for folder in present:
        try:
            body = read_file_head(
                sandbox,
                f"/work/authoring/scenarios/{folder}/scenario.json",
                _AUTHORING_DOCUMENT_MAX_BYTES,
                timeout=60,
            )
            document = json.loads(body)
        except SandboxNotFoundError:
            raise
        except (SandboxProviderError, ValueError):
            # Absent, too large or unreadable: the folder is kept and the push goes on.
            document = None
        if not _scenario_folder_kept(folder, document, tokens):
            sandbox.process.exec(
                f"rm -rf /work/authoring/scenarios/{shlex.quote(folder)}",
                timeout=60,
            )
            continue
        edit = _edit_for(folder, document, suite)
        if edit is None or not isinstance(document, dict):
            continue
        document.update(
            {
                key: value
                for key, value in edit.items()
                if key not in {"scenario_key", "scenario_id"}
            }
        )
        sandbox.fs.upload_file(
            json.dumps(document, indent=2).encode("utf-8"),
            f"/work/authoring/scenarios/{folder}/scenario.json",
        )
    sandbox.fs.upload_file(
        json.dumps(suite, indent=2).encode("utf-8"),
        "/work/authoring/scenarios.json",
    )


class AuthoringArchiveKept(Exception):
    """The edited suite could not be written into the archive without breaking a run."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "authoring_archive_kept",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


SCENARIO_EDIT_ON_RUN = "scenario_edit_on_run"


def rewrite_authoring_scenarios(
    job: HostedHarnessJob, suite: list[dict], *, user: Any = None
) -> str | None:
    """Write an edited suite back into the environment's authoring archive."""
    from simulate.services.harness_versioning.versions import (
        is_versioned,
        record_authoring,
    )

    if job.environment_id is not None:
        # A run's suite is a copy taken when it started; saving it would roll back the
        # environment's newer scenarios.
        raise AuthoringArchiveKept(
            "Edit scenarios from the environment",
            code=SCENARIO_EDIT_ON_RUN,
            status_code=409,
        )
    from simulate.services.harness_versioning.archives import own_authoring_key

    versioned = is_versioned(job)
    metadata = (job.payload or {}).get("metadata") or {}
    if not str(metadata.get("authoring_object_key") or "").strip():
        return None
    object_key = own_authoring_key(job)
    if not object_key:
        # Only an archive the platform wrote for this environment takes the edit.
        raise AuthoringArchiveKept("the saved scenarios could not be read")
    client = get_storage_client()
    response = None
    try:
        response = get_private_object(object_key, client=client)
        body = response.read()
    except Exception as exc:  # noqa: BLE001 - an archive we cannot read cannot take the edit
        logger.exception("could not read authoring archive for amend job=%s", job.id)
        raise AuthoringArchiveKept("the saved scenarios could not be read") from exc
    finally:
        if response is not None:
            response.close()
            response.release_conn()

    rewritten = _rewritten_authoring_archive(body, suite)
    if rewritten is None:
        logger.error(
            "harness_amend_archive_kept job=%s: the rewrite would lose files a run needs",
            job.id,
        )
        raise AuthoringArchiveKept("the change would lose files a run needs")
    if versioned:
        # A versioned archive is never overwritten: the edit becomes the next suite version.
        try:
            recorded = record_authoring(
                job,
                rewritten,
                origin="manual",
                user=user,
                expected_pair_key=object_key,
            )
        except HostedHarnessError as exc:
            raise AuthoringArchiveKept(
                exc.message, code=exc.code, status_code=exc.status_code
            ) from exc
        except Exception as exc:  # noqa: BLE001 - an edit that cannot be saved changes nothing
            logger.exception("could not version an amended suite job=%s", job.id)
            raise AuthoringArchiveKept("the change could not be saved") from exc
        if recorded is None:
            raise AuthoringArchiveKept("the change could not be saved")
        return recorded.pair_key
    # A new content-keyed object; an archive a run replayed is never overwritten.
    from simulate.services.harness_versioning import archives

    new_key = archives.pair_key(job.organization_id, job.id, rewritten)
    archives.put_archive(new_key, rewritten)
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            pk=job.pk
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata["authoring_object_key"] = new_key
        metadata["authoring_revision"] = authoring_content_digest(rewritten)
        payload["metadata"] = metadata
        locked.payload = payload
        locked.content_updated_at = timezone.now()
        locked.save(update_fields=["payload", "content_updated_at", "updated_at"])
    job.refresh_from_db()
    return new_key


def rewrite_conversation_scenarios(job: HostedHarnessJob, suite: list[dict]) -> int:
    """Bring saved chat workspaces forward with a UI scenario amendment."""
    environment = job.environment or job
    revision = str(
        ((environment.payload or {}).get("metadata") or {}).get("authoring_revision")
        or ""
    )
    conversations = list(
        HostedHarnessConversation.no_workspace_objects.filter(
            job_id__in=[
                environment.id,
                *environment.simulation_runs.filter(
                    evidence_drafting__isnull=True,
                    evidence_reproducing__isnull=True,
                ).values_list("id", flat=True),
            ],
            latest_workspace_object_key__isnull=False,
        )
    )
    client = get_storage_client()
    rewritten_count = 0
    for conversation in conversations:
        object_key = conversation.latest_workspace_object_key
        if not object_key:
            continue
        response = None
        try:
            response = get_private_object(object_key, client=client)
            body = response.read()
            rewritten = _rewritten_authoring_archive(body, suite)
            if rewritten is None:
                logger.warning(
                    "could not reconcile conversation workspace job=%s conversation=%s",
                    job.id,
                    conversation.id,
                )
                continue
            if revision:
                rewritten = with_authoring_basis(rewritten, revision)
            rewritten_count += replace_conversation_workspace(
                conversation,
                rewritten,
                expected_key=conversation.latest_workspace_object_key,
                scenario_count=len(suite),
            )
        except Exception:  # noqa: BLE001 - the revision fence still prevents rollback
            logger.warning(
                "could not refresh conversation workspace job=%s conversation=%s",
                job.id,
                conversation.id,
                exc_info=True,
            )
        finally:
            if response is not None:
                response.close()
                response.release_conn()
    return rewritten_count


def replace_conversation_workspace(
    conversation: HostedHarnessConversation,
    body: bytes,
    *,
    expected_key: str | None,
    scenario_count: int,
) -> int:
    """Store a platform-rebased chat workspace if no newer checkpoint replaced it."""
    digest = hashlib.sha256(body).hexdigest()
    key = (
        f"harness-conversations/{conversation.organization_id}/"
        f"{conversation.id}/{digest}.tar.gz"
    )
    client = get_storage_client()
    put_private_object(
        key,
        io.BytesIO(body),
        len(body),
        content_type="application/gzip",
        client=client,
    )
    return HostedHarnessConversation.no_workspace_objects.filter(
        id=conversation.id,
        latest_workspace_object_key=expected_key,
    ).update(
        latest_workspace_digest=f"sha256:{digest}",
        latest_workspace_object_key=key,
        latest_scenario_count=scenario_count,
        updated_at=timezone.now(),
    )


def _archive_parts(name: str) -> tuple[str, ...]:
    return tuple(part for part in Path(name).parts if part not in {"", "."})


def _keys_sorted(value: Any) -> Any:
    """``value`` with every object's keys in sorted order; lists keep their order."""
    if isinstance(value, dict):
        return {key: _keys_sorted(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_keys_sorted(one) for one in value]
    return value


def _rewritten_authoring_archive(body: bytes, suite: list[dict]) -> bytes | None:
    """The archive with the suite's edits applied, or None when the result would break a run."""
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as source:
        members = [
            (member, source.extractfile(member).read() if member.isfile() else None)
            for member in source.getmembers()
        ]
    documents: dict[str, object] = {}
    folders: set[str] = set()
    for member, data in members:
        parts = _archive_parts(member.name)
        if len(parts) < 2 or parts[0] != "scenarios":
            continue
        folders.add(parts[1])
        if parts[2:] == ("scenario.json",) and data is not None:
            try:
                documents[parts[1]] = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                documents[parts[1]] = None
    tokens = _suite_tokens(suite)
    kept = {
        folder
        for folder in folders
        if _scenario_folder_kept(folder, documents.get(folder), tokens)
    }
    held = set().union(
        *(_document_tokens(folder, documents.get(folder)) for folder in kept)
    )
    if folders and any(
        not {_scenario_token(one.get(field)) for field in ("name", "scenario_key")}
        & held
        for one in suite
    ):
        return None

    out = io.BytesIO()
    written: set[tuple[str, ...]] = set()
    # Fix the gzip time and sort the index keys. Each case file keeps its own key
    # order for the suite hash; fields added by an edit follow in sorted order, and
    # so do the keys inside them.
    with (
        gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as zipped,
        tarfile.open(fileobj=zipped, mode="w") as target,
    ):
        for member, data in members:
            parts = _archive_parts(member.name)
            if len(parts) >= 2 and parts[0] == "scenarios" and parts[1] not in kept:
                continue
            if data is None:
                target.addfile(member)
                written.add(parts)
                continue
            if parts[:1] == ("scenarios",) and parts[2:] == ("scenario.json",):
                document = documents.get(parts[1])
                edit = _edit_for(parts[1], document, suite)
                if isinstance(document, dict) and edit is not None:
                    # The case's own fields only: the edit is its suite index entry, whose bookkeeping stays there.
                    own = {
                        key: value
                        for key, value in edit.items()
                        if key not in {"scenario_key", "scenario_id"}
                    }
                    merged = {
                        **document,
                        **{key: own[key] for key in own if key in document},
                    }
                    added = {key: own[key] for key in own if key not in document}
                    merged.update(_keys_sorted(added))
                    document = {
                        key: value
                        for key, value in merged.items()
                        if key not in INDEX_ONLY_FIELDS
                    }
                    data = json.dumps(document, indent=2).encode("utf-8")
            elif parts == ("scenarios.json",):
                data = json.dumps(suite, indent=2, sort_keys=True).encode("utf-8")
            member.size = len(data)
            target.addfile(member, io.BytesIO(data))
            written.add(parts)

    for member, data in members:
        parts = _archive_parts(member.name)
        if parts[-1:] != ("manifest.json",) or parts[:1] not in {
            (root,) for root in _SEALED_ARCHIVE_ROOTS
        }:
            continue
        try:
            listed = json.loads((data or b"{}").decode("utf-8")).get("files") or []
        except (UnicodeDecodeError, ValueError, AttributeError):
            continue
        if any(
            parts[:-1] + _archive_parts(str(record.get("path") or "")) not in written
            for record in listed
            if isinstance(record, dict) and record.get("path")
        ):
            return None
    return out.getvalue()


def _authored_payload(payload: dict[str, Any], body: bytes) -> dict[str, Any]:
    """The payload changes every freshly stored authoring archive brings."""
    payload = resolve_authored_connector(dict(payload), body)
    metadata = dict(payload.get("metadata") or {})
    metadata["authoring_mode"] = "fresh"
    # A chat "add scenarios" run consumes its one-shot extend marker here, once the
    # extended authoring is durably stored, so a later plain rerun replays this set
    # without re-extending.
    metadata.pop("scenario_extend", None)
    payload["metadata"] = metadata
    return payload


def freeze_authoring_archive(
    job: HostedHarnessJob,
    body: bytes,
    *,
    extending: bool,
    proved_since: datetime | None = None,
) -> None:
    """Store a build's or an extend's authoring archive.

    An environment that already has versions is recorded as its next versions, which
    move the archive pointer in the same save; if recording fails nothing moves and the
    error reaches the caller, so the freeze is tried again. Otherwise the archive is
    stored as one object, and a first build also records versions when versioning is on.
    """
    from simulate.services.harness_versioning.versions import (
        is_versioned,
        record_authoring,
        record_authoring_quietly,
    )

    origin = "extend" if extending else "authoring"
    provided_bundle = bool((job.payload.get("metadata") or {}).get("provided_bundle"))

    def prepared_payload(payload):
        payload = _authored_payload(payload, body)
        if provided_bundle:
            payload["metadata"]["provided_bundle_recorded"] = True
        return payload

    if provided_bundle and not extending and job.environment_id is None:
        # Unlike ordinary first builds, failure must leave the upload eligible for
        # another poll: a pre-existing upload key is not evidence of versioning.
        recorded = record_authoring(
            job,
            body,
            origin=origin,
            proved_since=proved_since,
            prepare_payload=prepared_payload,
        )
        if recorded is not None:
            return
        # Preserve the legacy path when versioning is disabled.
        store_authoring_archive(job, body, advance_lifecycle=False)
        job.payload.setdefault("metadata", {})["provided_bundle_recorded"] = True
        job.save(update_fields=["payload", "updated_at"])
        return
    # Read fresh: a backfill can version the environment while the archive downloads.
    if job.environment_id is None and is_versioned(job):
        record_authoring(
            job,
            body,
            origin=origin,
            proved_since=proved_since,
            prepare_payload=lambda payload: _authored_payload(payload, body),
            consumes_extend_marker=extending,
        )
        if extending:
            from simulate.services.harness_versioning.nudges import schedule_reconcile
            from simulate.services.harness_versioning.rebuild import (
                schedule_deferred_activations,
            )

            schedule_reconcile(job.id)
            schedule_deferred_activations(job.id)
        return
    store_authoring_archive(job, body, advance_lifecycle=False)
    if job.environment_id is None and is_versioned(job):
        # A backfill versioned the environment while the legacy store ran; keep its
        # versions in step with the archive just stored.
        record_authoring(job, body, origin=origin, proved_since=proved_since)
    elif not extending:
        # An extend is versioned only once the first build is.
        record_authoring_quietly(job, body, origin=origin, proved_since=proved_since)


# A versioned freeze that keeps failing for one attempt stops being retried after this.
FREEZE_FAILURE_LIMIT = 5
# The validation evidence the frozen authoring snapshot was taken with.
_FROZEN_EVIDENCE_KEY = "authoring_frozen_evidence"
# Server-only marker set when a parked build archives /work/authoring before runtime
# validation & certification complete; cleared once freeze_authoring_archive stores a
# certified snapshot. Ensures both resume_parked_build AND retry_failed_build (after
# park expiry or user Stop) run hosted_authoring_entrypoint instead of skipping on
# contract.json.
_AUTHORING_UNCERTIFIED_KEY = "authoring_uncertified"


def _late_evidence_digest(
    invariants: Any, certification: Any, rl_serve: Any = None
) -> str:
    """Digest of the evidence validation writes after the scenarios, or ``""`` if none yet."""
    evidence = {
        name: value
        for name, value in (
            ("source-data-invariants.json", invariants),
            ("generic-harness/certification.json", certification),
            ("rl-serve.json", rl_serve),
        )
        if isinstance(value, dict)
    }
    if not evidence:
        return ""
    return hashlib.sha256(
        json.dumps(evidence, sort_keys=True, default=str).encode()
    ).hexdigest()


def _note_frozen_evidence(job: HostedHarnessJob, evidence: str) -> None:
    """Record which validation evidence the snapshot just frozen holds."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata[_FROZEN_EVIDENCE_KEY] = evidence
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])


def _mark_authoring_uncertified(job: HostedHarnessJob) -> None:
    """Mark the stored authoring archive as pre-certification (e.g. exit-76 park)."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata[_AUTHORING_UNCERTIFIED_KEY] = True
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
        job.payload = locked.payload


def _clear_resume_point(job: HostedHarnessJob) -> None:
    """Clear ``metadata.resume_point`` and ``authoring_uncertified`` once a resumed
    or retried build freezes its certified snapshot."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        changed = False
        for key in ("resume_point", _AUTHORING_UNCERTIFIED_KEY):
            if key in metadata:
                metadata.pop(key, None)
                changed = True
        if not changed:
            return
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
        job.payload = locked.payload


def _freeze_failures(metadata: dict[str, Any], attempt_number: int) -> int:
    failures = metadata.get("versioning_freeze_failures") or {}
    try:
        return int(failures.get(str(attempt_number)) or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def _note_freeze_failure(job: HostedHarnessJob, attempt_number: int) -> None:
    """Count a failed freeze of an environment with versions, per attempt."""
    from simulate.services.harness_versioning.versions import is_versioned

    if job.environment_id is not None or not is_versioned(job):
        return
    try:
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            payload = dict(locked.payload or {})
            metadata = dict(payload.get("metadata") or {})
            failures = dict(metadata.get("versioning_freeze_failures") or {})
            count = _freeze_failures(metadata, attempt_number) + 1
            failures[str(attempt_number)] = count
            metadata["versioning_freeze_failures"] = failures
            if count >= FREEZE_FAILURE_LIMIT:
                # The extend marker stays, so the job keeps saying it never finished.
                metadata["versioning_error"] = {
                    "code": "freeze_failed",
                    "attempt": attempt_number,
                }
                logger.error(
                    "harness versioned freeze gave up job=%s attempt=%s failures=%s",
                    job.id,
                    attempt_number,
                    count,
                )
            payload["metadata"] = metadata
            locked.payload = payload
            locked.save(update_fields=["payload", "updated_at"])
    except Exception:  # noqa: BLE001 - counting must never stop a run
        logger.exception("could not count a freeze failure job=%s", job.id)


_SCENARIO_MEDIA_MAX_BYTES = 50 * 1024 * 1024


def _scenario_media_candidate_paths(doc: Mapping[str, Any]) -> list[str]:
    """Canonical scoped archive-relative path for one scenario doc's ``media_path``.

    Enforces strict containment under ``scenarios/<scenario_key>/...`` (no ``private/``,
    no cross-scenario paths, no arbitrary ``folder`` prefixes). Returns ``[]`` when the
    doc declares no ``media_path`` or declares an invalid path (which the shared
    validator rejects fail-closed).
    """
    from simulate.services.harness_releases import (
        _MAX_SCENARIO_MEDIA_PAGES,
        _canonical_scenario_media_path,
        _canonical_scenario_media_path_for,
        _doc_pdf_path,
    )

    paths: list[str] = []
    raw_media_path = doc.get("media_path")
    if isinstance(raw_media_path, str) and raw_media_path.strip():
        try:
            paths.append(_canonical_scenario_media_path(doc))
        except HostedHarnessError:
            pass
    raw_pages = doc.get("media_pages")
    if isinstance(raw_pages, list):
        for page in raw_pages[:_MAX_SCENARIO_MEDIA_PAGES]:
            if not isinstance(page, Mapping):
                continue
            raw_page_path = page.get("media_path")
            if isinstance(raw_page_path, str) and raw_page_path.strip():
                try:
                    canonical_page = _canonical_scenario_media_path_for(
                        doc, raw_page_path, image_only=True
                    )
                    if canonical_page not in paths:
                        paths.append(canonical_page)
                except HostedHarnessError:
                    pass
    raw_pdf_path = _doc_pdf_path(doc)
    if raw_pdf_path:
        try:
            canonical_pdf = _canonical_scenario_media_path_for(
                doc, raw_pdf_path, pdf_only=True
            )
            if canonical_pdf not in paths:
                paths.append(canonical_pdf)
        except HostedHarnessError:
            pass
    return paths


def _extract_archive_files_for_paths(
    body: bytes, needed_paths: set[str]
) -> dict[str, bytes]:
    """Extract only requested regular files via the hardened ``archives.read_archive`` reader."""
    from simulate.services.harness_versioning.archives import read_archive

    if not needed_paths:
        return {}
    return read_archive(
        body,
        needed_paths=needed_paths,
        max_member_bytes=_SCENARIO_MEDIA_MAX_BYTES,
    )


def _read_bundle_media_files(
    bundle_dir: Path, needed_paths: set[str]
) -> dict[str, bytes]:
    """Safely read requested media files from a local bundle directory without following symlinks."""
    if not needed_paths or not bundle_dir.is_dir():
        return {}
    try:
        root = bundle_dir.resolve()
    except OSError:
        return {}
    extracted: dict[str, bytes] = {}
    for rel in sorted(needed_paths):
        cursor = bundle_dir
        has_symlink = False
        for part in PurePosixPath(rel).parts:
            cursor = cursor / part
            if cursor.is_symlink():
                has_symlink = True
                break
        if has_symlink or not cursor.is_file():
            continue
        try:
            resolved = cursor.resolve()
            if not resolved.is_relative_to(root):
                continue
            if resolved.stat().st_size > _SCENARIO_MEDIA_MAX_BYTES:
                continue
            extracted[rel] = resolved.read_bytes()
        except OSError:
            continue
    return extracted


def _download_frozen_authoring_archive(object_key: str) -> bytes | None:
    response = None
    try:
        response = get_private_object(object_key, client=get_storage_client())
        return response.read()
    except Exception:  # noqa: BLE001 - best-effort fallback when reading frozen archive
        logger.warning(
            "could not download frozen authoring archive for scenario media key=%s",
            object_key,
            exc_info=True,
        )
        return None
    finally:
        if response is not None:
            response.close()
            response.release_conn()


def _doc_may_have_scenario_json_media(doc: Any) -> bool:
    if not isinstance(doc, Mapping):
        return False
    return bool(
        str(doc.get("media_path") or "").strip()
        or str(doc.get("media_artifact_id") or "").strip()
        or str(doc.get("media_kind") or "").strip()
        or isinstance(doc.get("media_pages"), list)
        or isinstance(doc.get("materialization_spec"), Mapping)
        or isinstance(doc.get("materialization"), Mapping)
    )


def _index_authoring_scenario_media(
    job: HostedHarnessJob,
    docs: list[dict[str, Any]],
    *,
    archive_body: bytes | None = None,
    sandbox: Any = None,
    bundle_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Index scenario media artifacts for Mode 2/3 authoring docs using the shared
    ``harness_releases._index_scenario_media_artifacts_from_files`` pipeline.

    Uses ``archive_body`` when available (just frozen or stored), ``bundle_dir`` for
    pre-authored local bundles, or falls back to the job's frozen authoring archive /
    live ``sandbox`` only for scenarios whose ``HostedHarnessArtifact`` is not yet stored.
    """
    from simulate.models import HostedHarnessArtifact
    from simulate.services.harness_releases import (
        _MAX_SCENARIO_MEDIA_PAGES,
        _SCENARIO_MEDIA_ARTIFACT_ID_RE,
        _canonical_scenario_media_path,
        _canonical_scenario_media_path_for,
        _doc_declared_pdf_sha256,
        _doc_has_media_paths,
        _doc_needs_scenario_json_media_backfill,
        _doc_pdf_path,
        _index_scenario_media_artifacts_from_files,
        _merge_scenario_json_media_from_files,
        _scenario_json_archive_path,
    )
    from simulate.services.harness_versioning.archives import (
        AUTHORING_KEY_ROOTS,
        own_key,
    )

    if not any(
        _doc_has_media_paths(doc) or _doc_may_have_scenario_json_media(doc)
        for doc in docs
    ):
        return docs

    if archive_body is not None:
        needed_paths: set[str] = set()
        for doc in docs:
            if isinstance(doc, Mapping):
                needed_paths.update(_scenario_media_candidate_paths(doc))
                if _doc_needs_scenario_json_media_backfill(doc):
                    sj_path = _scenario_json_archive_path(doc)
                    if sj_path:
                        needed_paths.add(sj_path)
        media_files = _extract_archive_files_for_paths(archive_body, needed_paths)
        working_docs = _merge_scenario_json_media_from_files(docs, media_files)
        extra_paths: set[str] = set()
        for doc in working_docs:
            if isinstance(doc, Mapping):
                extra_paths.update(_scenario_media_candidate_paths(doc))
        extra_paths -= set(media_files)
        if extra_paths:
            media_files.update(
                _extract_archive_files_for_paths(archive_body, extra_paths)
            )
        return _index_scenario_media_artifacts_from_files(job, working_docs, media_files)

    if bundle_dir is not None:
        needed_paths = set()
        for doc in docs:
            if isinstance(doc, Mapping):
                needed_paths.update(_scenario_media_candidate_paths(doc))
                if _doc_needs_scenario_json_media_backfill(doc):
                    sj_path = _scenario_json_archive_path(doc)
                    if sj_path:
                        needed_paths.add(sj_path)
        media_files = _read_bundle_media_files(bundle_dir, needed_paths)
        working_docs = _merge_scenario_json_media_from_files(docs, media_files)
        extra_paths = set()
        for doc in working_docs:
            if isinstance(doc, Mapping):
                extra_paths.update(_scenario_media_candidate_paths(doc))
        extra_paths -= set(media_files)
        if extra_paths:
            media_files.update(_read_bundle_media_files(bundle_dir, extra_paths))
        return _index_scenario_media_artifacts_from_files(job, working_docs, media_files)

    # Live poll or post-freeze poll without an in-memory archive: only fetch media
    # for scenarios whose HostedHarnessArtifact has not yet been registered on `job`.
    from simulate.models import HostedHarnessScenario
    from simulate.services.harness_scenarios import _sanitize_scenario_media_pages

    existing_rows = list(
        HostedHarnessArtifact.no_workspace_objects.filter(
            job=job,
            kind__in=("scenario_image", "scenario_audio", "scenario_pdf"),
        )
        .order_by("created_at")
        .values("sha256", "scenario_key", "kind", "content_type")
    )
    existing_by_sha = {
        str(row["sha256"]).lower(): row for row in existing_rows if row.get("sha256")
    }
    # P1-1: Never let page rows (`<key>#page:<n>`) or PDF rows (`<key>#pdf`) overwrite the primary cover lookup.
    existing_by_key: dict[str, dict[str, Any]] = {}
    existing_pages_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    existing_pdf_by_key: dict[str, dict[str, Any]] = {}
    for row in existing_rows:
        raw_sk = str(row.get("scenario_key") or "")
        if not raw_sk:
            continue
        if "#page:" in raw_sk:
            base_sk, _, page_str = raw_sk.rpartition("#page:")
            if base_sk and page_str.isdigit():
                existing_pages_by_key[(base_sk, int(page_str))] = row
        elif row.get("kind") == "scenario_pdf":
            base_sk = raw_sk[: -len("#pdf")] if raw_sk.endswith("#pdf") else raw_sk
            if base_sk:
                existing_pdf_by_key[base_sk] = row
        else:
            existing_by_key.setdefault(raw_sk, row)

    # P2-3: Also seed known page/PDF digests from already-indexed scenario rows (covers
    # page 1 when it shares identical bytes with the primary cover artifact).
    for sc_key, mat_spec in HostedHarnessScenario.no_workspace_objects.filter(
        job=job, materialization_spec__isnull=False
    ).values_list("scenario_key", "materialization_spec"):
        if not sc_key or not isinstance(mat_spec, Mapping):
            continue
        for saved_page in _sanitize_scenario_media_pages(mat_spec.get("media_pages")):
            pnum = saved_page["page_number"]
            p_match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(
                saved_page["media_artifact_id"]
            )
            p_hex = p_match.group(1).lower() if p_match else ""
            if p_hex and p_hex in existing_by_sha:
                existing_pages_by_key.setdefault(
                    (sc_key, pnum), existing_by_sha[p_hex]
                )
        saved_pdf_id = str(mat_spec.get("pdf_artifact_id") or "").strip()
        if saved_pdf_id:
            pdf_match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(saved_pdf_id)
            pdf_hex = pdf_match.group(1).lower() if pdf_match else ""
            if pdf_hex and pdf_hex in existing_by_sha:
                existing_pdf_by_key.setdefault(sc_key, existing_by_sha[pdf_hex])

    existing_pages_list_by_key: dict[str, list[dict[str, Any]]] = {}
    for (sc_key, pnum), art in sorted(existing_pages_by_key.items()):
        art_sha = str(art.get("sha256") or "").strip().lower()
        if not art_sha:
            continue
        existing_pages_list_by_key.setdefault(sc_key, []).append(
            {
                "page_number": pnum,
                "media_artifact_id": f"sha256:{art_sha}",
                "media_mime": str(art.get("content_type") or "image/png").strip().lower(),
                "media_kind": "image",
            }
        )

    metadata = (job.payload or {}).get("metadata") or {}
    frozen_key = own_key(job, metadata.get("authoring_object_key"), AUTHORING_KEY_ROOTS)
    frozen_archive: bytes | None = None

    working_docs: list[dict[str, Any]] = []
    if frozen_key and sandbox is None:
        sj_paths = {
            sj_path
            for doc in docs
            if _doc_needs_scenario_json_media_backfill(doc)
            and (
                str(doc.get("scenario_key") or doc.get("key") or "").strip()
                not in existing_pages_list_by_key
                or str(doc.get("scenario_key") or doc.get("key") or "").strip()
                not in existing_pdf_by_key
            )
            and (sj_path := _scenario_json_archive_path(doc)) is not None
        }
        if sj_paths:
            frozen_archive = _download_frozen_authoring_archive(frozen_key)
            if frozen_archive is not None:
                sj_files = _extract_archive_files_for_paths(frozen_archive, sj_paths)
                working_docs = _merge_scenario_json_media_from_files(docs, sj_files)
            else:
                working_docs = list(docs)
        else:
            working_docs = list(docs)
    else:
        working_docs = list(docs)

    if not any(_doc_has_media_paths(doc) for doc in working_docs):
        return working_docs

    docs_with_existing: list[dict[str, Any]] = []
    missing_docs_candidates: list[list[str]] = []
    has_invalid_media_path = False
    for doc in working_docs:
        if not isinstance(doc, Mapping):
            docs_with_existing.append(doc)
            continue
        doc_copy = dict(doc)
        scenario_key = str(doc.get("scenario_key") or doc.get("key") or "").strip()
        raw_media_path = doc.get("media_path")
        canonical_primary_path: str | None = None
        primary_matches_existing = False
        if isinstance(raw_media_path, str) and raw_media_path.strip():
            try:
                canonical_path = _canonical_scenario_media_path(doc)
                canonical_primary_path = canonical_path
            except HostedHarnessError:
                # Let the shared validator enforce invalid-path rejection even in mixed batches.
                has_invalid_media_path = True
                missing_docs_candidates.append([])
            else:
                declared_id = str(doc.get("media_artifact_id") or "").strip()
                match = (
                    _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(declared_id)
                    if declared_id
                    else None
                )
                declared_hex = match.group(1).lower() if match else ""
                if declared_hex and declared_hex in existing_by_sha:
                    primary_matches_existing = True
                elif not declared_id and scenario_key and scenario_key in existing_by_key:
                    art = existing_by_key[scenario_key]
                    doc_copy["media_artifact_id"] = (
                        f"sha256:{str(art['sha256']).lower()}"
                    )
                    if not doc_copy.get("media_kind"):
                        doc_copy["media_kind"] = (
                            "audio" if art.get("kind") == "scenario_audio" else "image"
                        )
                    if not doc_copy.get("media_mime") and art.get("content_type"):
                        doc_copy["media_mime"] = art["content_type"]
                    primary_matches_existing = True
                else:
                    missing_docs_candidates.append([canonical_path])

        raw_pages = doc.get("media_pages")
        if isinstance(raw_pages, list):
            updated_pages: list[Any] = []
            for page_idx, page in enumerate(
                raw_pages[:_MAX_SCENARIO_MEDIA_PAGES], start=1
            ):
                if not isinstance(page, Mapping):
                    updated_pages.append(page)
                    continue
                page_copy = dict(page)
                raw_pnum = page_copy.get("page_number")
                page_number = (
                    raw_pnum
                    if isinstance(raw_pnum, int) and not isinstance(raw_pnum, bool)
                    else page_idx
                )
                raw_page_path = page_copy.get("media_path")
                if not (isinstance(raw_page_path, str) and raw_page_path.strip()):
                    updated_pages.append(page_copy)
                    continue
                try:
                    canonical_page_path = _canonical_scenario_media_path_for(
                        doc, raw_page_path, image_only=True
                    )
                except HostedHarnessError:
                    has_invalid_media_path = True
                    missing_docs_candidates.append([])
                    updated_pages.append(page_copy)
                    continue
                declared_page_id = str(page_copy.get("media_artifact_id") or "").strip()
                page_match = (
                    _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(declared_page_id)
                    if declared_page_id
                    else None
                )
                page_hex = page_match.group(1).lower() if page_match else ""
                if page_hex and page_hex in existing_by_sha:
                    # Already uploaded with matching digest; strip media_path to avoid re-reading.
                    page_copy.pop("media_path", None)
                elif (
                    not declared_page_id
                    and scenario_key
                    and (
                        (scenario_key, page_number) in existing_pages_by_key
                        or (
                            canonical_primary_path is not None
                            and canonical_page_path == canonical_primary_path
                            and scenario_key in existing_by_key
                        )
                    )
                ):
                    art = existing_pages_by_key.get(
                        (scenario_key, page_number)
                    ) or existing_by_key[scenario_key]
                    page_copy["media_artifact_id"] = (
                        f"sha256:{str(art['sha256']).lower()}"
                    )
                    if not page_copy.get("media_mime") and art.get("content_type"):
                        page_copy["media_mime"] = art["content_type"]
                    page_copy["media_kind"] = "image"
                    page_copy.pop("media_path", None)
                else:
                    missing_docs_candidates.append([canonical_page_path])
                updated_pages.append(page_copy)
            doc_copy["media_pages"] = updated_pages
        elif (
            primary_matches_existing
            and scenario_key
            and scenario_key in existing_pages_list_by_key
        ):
            # Re-attach already-indexed media_pages when a subsequent poll reads
            # scenarios.json (which omits media_pages).
            doc_copy["media_pages"] = list(existing_pages_list_by_key[scenario_key])

        raw_pdf_path = _doc_pdf_path(doc)
        if raw_pdf_path:
            try:
                canonical_pdf_path = _canonical_scenario_media_path_for(
                    doc, raw_pdf_path, pdf_only=True
                )
            except HostedHarnessError:
                has_invalid_media_path = True
                missing_docs_candidates.append([])
            else:
                declared_pdf_hex, pdf_declared = _doc_declared_pdf_sha256(doc)
                if declared_pdf_hex and declared_pdf_hex in existing_by_sha:
                    doc_copy["pdf_artifact_id"] = f"sha256:{declared_pdf_hex}"
                elif not pdf_declared and scenario_key and scenario_key in existing_pdf_by_key:
                    pdf_art = existing_pdf_by_key[scenario_key]
                    doc_copy["pdf_artifact_id"] = (
                        f"sha256:{str(pdf_art['sha256']).lower()}"
                    )
                else:
                    missing_docs_candidates.append([canonical_pdf_path])
        elif (
            primary_matches_existing
            and scenario_key
            and scenario_key in existing_pdf_by_key
            and not str(doc_copy.get("pdf_artifact_id") or "").strip()
        ):
            pdf_art = existing_pdf_by_key[scenario_key]
            doc_copy["pdf_artifact_id"] = f"sha256:{str(pdf_art['sha256']).lower()}"

        docs_with_existing.append(doc_copy)

    if not missing_docs_candidates and not has_invalid_media_path:
        return docs_with_existing

    missing_paths = {path for group in missing_docs_candidates for path in group}
    media_files: dict[str, bytes] = {}
    # P2-3: Cap total buffered bytes per live-poll batch (256 MiB) so large multi-page
    # suites cannot exhaust worker memory in a single poll.
    _max_batch_bytes = 256 * 1024 * 1024
    # Read from the live authoring sandbox FIRST so re-materialized files are not shadowed
    # by a stale previous frozen_key archive in object storage (causing sha256 mismatch aborts).
    buffered_bytes = 0
    if sandbox is not None:
        for group in missing_docs_candidates:
            if buffered_bytes >= _max_batch_bytes:
                break
            if any(path in media_files for path in group):
                continue
            for candidate in group:
                remaining = _max_batch_bytes - buffered_bytes
                if remaining < _SCENARIO_MEDIA_MAX_BYTES and buffered_bytes > 0:
                    break
                try:
                    data = read_confined_file_head(
                        sandbox,
                        "/work/authoring",
                        candidate,
                        _SCENARIO_MEDIA_MAX_BYTES,
                        timeout=_PROGRESS_FILE_TIMEOUT_SECONDS,
                    )
                    media_files[candidate] = data
                    buffered_bytes += len(data)
                    break
                except (
                    SandboxNotFoundError,
                    SandboxFileNotFoundError,
                    FileNotFoundError,
                ):
                    continue
                except SandboxUnsafePathError as exc:
                    raise HostedHarnessError(
                        "release_invalid",
                        f"unsafe symlink or non-regular scenario media path: {candidate!r}",
                        status_code=422,
                    ) from exc
                except Exception:  # noqa: BLE001 - retry on next poll or freeze
                    logger.warning(
                        "could not read scenario media from sandbox job=%s path=%s",
                        job.id,
                        candidate,
                        exc_info=True,
                    )
                    continue
    still_missing_paths = missing_paths - set(media_files.keys())
    if frozen_key and still_missing_paths:
        if frozen_archive is None:
            frozen_archive = _download_frozen_authoring_archive(frozen_key)
        if frozen_archive is not None:
            media_files.update(
                _extract_archive_files_for_paths(frozen_archive, still_missing_paths)
            )
    if not media_files and missing_paths and not has_invalid_media_path:
        return docs_with_existing
    return _index_scenario_media_artifacts_from_files(
        job, docs_with_existing, media_files
    )


def _prepare_stage_output_scenario_media(
    job: HostedHarnessJob,
    stage_outputs: list[dict[str, Any]],
    *,
    archive_body: bytes | None = None,
) -> list[dict[str, Any]]:
    """Upload scenario media outside DB row locks, omitting any stage item that fails."""
    prepared: list[dict[str, Any]] = []
    for item in stage_outputs:
        if item.get("kind") != "scenarios":
            prepared.append(item)
            continue
        docs = item.get("data")
        if not isinstance(docs, list) or not docs:
            prepared.append(item)
            continue
        try:
            docs_to_index = _index_authoring_scenario_media(
                job, docs, archive_body=archive_body
            )
        except Exception:  # noqa: BLE001 - media indexing must not block archive storage
            logger.exception("could not index archive scenario media job=%s", job.id)
            continue
        prepared.append({**item, "data": docs_to_index})
    return prepared


def _index_stage_output_scenarios(
    job: HostedHarnessJob,
    stage_outputs: list[dict[str, Any]],
    *,
    archive_body: bytes | None = None,
) -> list[dict[str, Any]]:
    """Register scenario documents before saving stage outputs, omitting on error."""
    from simulate.services.harness_scenarios import index_scenarios

    gated: list[dict[str, Any]] = []
    for item in stage_outputs:
        if item.get("kind") != "scenarios":
            gated.append(item)
            continue
        docs = item.get("data")
        if not isinstance(docs, list) or not docs:
            gated.append(item)
            continue
        try:
            docs_to_index = (
                _index_authoring_scenario_media(job, docs, archive_body=archive_body)
                if archive_body is not None
                else docs
            )
            with transaction.atomic():
                index_scenarios(job, docs_to_index)
        except Exception:  # noqa: BLE001 - indexing must not block archive storage
            logger.exception("could not index archive scenarios job=%s", job.id)
            continue
        gated.append({**item, "data": docs_to_index})
    return gated


def store_authoring_archive(
    job: HostedHarnessJob, body: bytes, *, advance_lifecycle: bool = True
) -> str:
    """Persist fresh authoring output and attach its opaque key to the hosted job."""
    digest = hashlib.sha256(body).hexdigest()
    source_dir = ""
    if reviewed_builds.sourced(job):
        pin = reviewed_builds.check_archive(job, body)
        source_dir = (
            hashlib.sha256(json.dumps(pin, sort_keys=True).encode()).hexdigest() + "/"
        )
    object_key = (
        f"harness-authoring/{job.organization_id}/{job.id}/{source_dir}{digest}.tar.gz"
    )
    client = get_storage_client()
    put_private_object(
        object_key,
        io.BytesIO(body),
        len(body),
        content_type="application/gzip",
        client=client,
    )
    stage_outputs = (
        authoring_stage_outputs_from_archive(
            body, scenario_limit=job.scenario_count, job=job
        )
        if advance_lifecycle
        else None
    )
    if advance_lifecycle and stage_outputs is not None:
        stage_outputs = _prepare_stage_output_scenario_media(
            job, stage_outputs, archive_body=body
        )
    # Re-read under the lock so keys written since the caller read the job are kept.
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = _authored_payload(dict(locked.payload or {}), body)
        metadata = dict(payload.get("metadata") or {})
        metadata["authoring_object_key"] = object_key
        metadata["authoring_revision"] = authoring_content_digest(body)
        payload["metadata"] = metadata
        locked.payload = payload
        locked.content_updated_at = timezone.now()
        update_fields = ["payload", "content_updated_at", "updated_at"]
        if advance_lifecycle and stage_outputs is not None:
            locked.stage_outputs = _index_stage_output_scenarios(locked, stage_outputs)
            locked.current_stage = "validating_scenarios"
            locked.state = HostedHarnessJob.State.ADMITTED
            update_fields.extend(["stage_outputs", "current_stage", "state"])
        locked.save(update_fields=update_fields)
    for name in update_fields:
        setattr(job, name, getattr(locked, name))
    return object_key


# Storage takes 2048 bytes of metadata on an object, names and values together.
_FOLDER_NAME_BYTES = 1900
_FINGERPRINT_METADATA = "source-fingerprint"
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


def validate_source_links(
    files: AbstractSet[str], links: Mapping[str, str], directories: Iterable[str] = ()
) -> None:
    """Check the tree in memory. No file may be unpacked at or through a link."""
    if not links:
        return
    invalid = HostedHarnessError("fix_tree_invalid", "the tree has an unsafe symlink")
    for path, target in links.items():
        if (
            not target
            or target.startswith("/")
            or re.match(r"^[A-Za-z]:", target)
            or re.match(r"^[A-Za-z]:", path)
            or "\\" in target
            or "\0" in target
            or _safe_source_member(path) != path
            or any(part.lower() == ".git" for part in (path + "/" + target).split("/"))
        ):
            raise invalid
    leaf = None
    for path in sorted([*files, *links, *directories], key=path_order):
        if leaf is not None and (path == leaf or path.startswith(leaf + "/")):
            raise HostedHarnessError("fix_tree_invalid", "the tree has colliding paths")
        leaf = path if path in files or path in links else None

    # Resolve components against the link map, not the host. A '..' after a
    # directory link climbs from its target, not from its name in the archive.
    for path, target in links.items():
        parent = posixpath.dirname(path)
        pending = target.split("/")[::-1]
        hops = 1
        while pending:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if not parent:
                    raise invalid
                parent = posixpath.dirname(parent)
                continue
            child = posixpath.join(parent, part)
            if child in links:
                hops += 1
                if hops > 40:
                    raise invalid
                pending.extend(reversed(links[child].split("/")))
            else:
                parent = child


def source_link_member(path: str, target: str) -> tarfile.TarInfo:
    member = tarfile.TarInfo(f"source/{path}")
    member.type = tarfile.SYMTYPE
    member.linkname = target
    member.mode = 0o777
    return member


def store_source_archive(
    organization, files, paths, name: str, *, links: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Pack an uploaded folder into a `source/`-rooted tar.gz in object storage.

    Returns the descriptor the caller echoes to the client, all but its
    `source_fingerprint`, which a new version is given. The resulting
    `source_id` is used later as `source.archive_artifact_id` and resolved by
    `HostedSourceAcquirer` for `source.kind == "archive"`.
    """
    source_id = str(uuid.uuid4())
    archive = io.BytesIO()
    total = 0
    members: dict[str, Any] = {}
    for uploaded, raw_path in zip(files, paths, strict=True):
        relative = _safe_source_member(raw_path)
        if relative in members:
            raise HostedHarnessError(
                "source_path_duplicate",
                f"duplicate source path: {relative}",
                status_code=400,
            )
        members[relative] = uploaded
    links = links or {}
    validate_source_links(members.keys(), links)
    fingerprint = SourceFingerprint()
    max_bytes = getattr(settings, "ALK_HOSTED_SOURCE_MAX_BYTES", 256 * 1024 * 1024)
    bounded_archive = _BoundedWriteStream(archive, max_bytes=max_bytes)
    # Use fast gzip compression (level 1) instead of stdlib's default level 9 so
    # synchronous source folder uploads do not stall on CPU compression.
    try:
        with tarfile.open(
            fileobj=cast(IO[bytes], bounded_archive), mode="w:gz", compresslevel=1
        ) as tar:
            for relative in sorted([*members, *links], key=path_order):
                if relative in links:
                    target = links[relative]
                    fingerprint.add_symlink(relative, target)
                    tar.addfile(source_link_member(relative, target))
                    continue
                data = members[relative].read()
                fingerprint.add(relative, data)
                total += len(data)
                info = tarfile.TarInfo(f"source/{relative}")
                info.size = len(data)
                info.mode = 0o755 if data[:2] == b"#!" else 0o644
                tar.addfile(info, io.BytesIO(data))
    except _ArchiveSizeLimitExceeded as exc:
        raise HostedHarnessError(
            "source_archive_too_large",
            "compressed source exceeds the hosted source limit",
            status_code=413,
        ) from exc
    body = archive.getvalue()
    folder = (name or "uploaded-agent")[:255]
    while len(quote(folder)) > _FOLDER_NAME_BYTES:
        folder = folder[:-1]
    metadata: dict[str, str | list[str] | tuple[str]] = {"folder-name": quote(folder)}
    digest = fingerprint.hexdigest()
    if digest:
        metadata[_FINGERPRINT_METADATA] = digest
    client = get_storage_client()
    put_private_object(
        _source_object_key(organization.id, source_id),
        io.BytesIO(body),
        len(body),
        content_type="application/gzip",
        metadata=metadata,
        client=client,
    )
    return {
        "source_id": source_id,
        "name": (name or "uploaded-agent")[:255],
        "file_count": len(files),
        "total_bytes": total,
        "source_fingerprint": digest,
    }


def _upload_metadata(organization_id: Any, source_id: Any, name: str) -> str | None:
    try:
        stat = stat_private_object(
            _source_object_key(organization_id, str(source_id)),
            client=get_storage_client(),
        )
    except (MinioException, HTTPError, ValueError, ParseError) as exc:
        # minio raises the last two for some answers without a body it can read.
        logger.warning(
            "source_upload_metadata_unread source_id=%s metadata=%s error=%s",
            source_id,
            name,
            type(exc).__name__,
        )
        return None
    for key, value in (getattr(stat, "metadata", None) or {}).items():
        if str(key).lower() in (f"x-amz-meta-{name}", name):
            return str(value) or None
    return None


def stored_upload_name(organization_id: Any, source_id: Any) -> str | None:
    """The folder name an upload was stored with; None for an older upload or one
    that can't be read."""
    name = _upload_metadata(organization_id, source_id, "folder-name")
    return unquote(name) if name else None


def stored_upload_fingerprint(organization_id: Any, source_id: Any) -> str | None:
    """The fingerprint an upload was stored with, the kit's of its unpacked files;
    None for an older upload, one without one or one that can't be read."""
    value = _upload_metadata(organization_id, source_id, _FINGERPRINT_METADATA)
    return value if value and _FINGERPRINT.fullmatch(value) else None


def _load_source_archive(job: HostedHarnessJob) -> bytes:
    return load_source_archive(
        job.organization_id, job.payload["source"].get("archive_artifact_id")
    )


def load_source_archive(organization_id: Any, archive_artifact_id: Any) -> bytes:
    source_id = str(archive_artifact_id or "")
    if not source_id:
        raise HostedHarnessError(
            "archive_artifact_missing",
            "archive source requires archive_artifact_id",
            status_code=422,
        )
    key = _source_object_key(organization_id, source_id)
    response = None
    try:
        response = get_private_object(key, client=get_storage_client())
        return response.read()
    except HostedHarnessError:
        raise
    except Exception as exc:
        raise HostedHarnessError(
            "archive_source_not_found",
            "uploaded source archive was not found",
            status_code=422,
        ) from exc
    finally:
        if response is not None:
            response.close()
            response.release_conn()
