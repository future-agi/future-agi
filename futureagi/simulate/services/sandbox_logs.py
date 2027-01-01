"""Unified normalized sandbox log builder and plain-text/JSON download renderers.

Single source of truth for reading sandbox diagnostics across all six scopes:
``run``, ``trial``, ``build``, ``connect``, ``scan``, and ``epoch``.

Design invariants:
- Never fabricate step boundaries or durations when structured markers or phase
  records are absent; emit one honest ``Raw sandbox log`` step with real or
  ``None`` duration.
- Only attach ``turn_error_markers`` when an error entry has an explicit
  ``turn_index`` or an unambiguous timestamp strictly inside one agent turn's
  ``[start_time_ms, end_time_ms]`` window.
- Defense-in-depth secret redaction runs on every log entry before returning
  JSON or download streams.
- Full downloads are bounded to 4 MiB / 50,000 lines with an explicit truncation
  footer so large S3 blobs can never exhaust worker memory.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import OrderedDict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, Generic, TypeVar
from urllib.parse import urlparse

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixRun,
    AgentScan,
    AgentVersion,
    CallExecution,
    CallLogEntry,
    CallTranscript,
    HarnessAgentVersionRuntime,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.selectors.agent_fix import candidate_display_numbers
from simulate.services.hosted_harness_diagnostics import (
    load_sandbox_diagnostics,
    redact_log_text,
)
from simulate.services.hosted_harness_read_scrub import (
    HELD_SECRETS_WITHHELD_MARKER,
    ReadScrubContext,
    resolve_job_read_scrub_context,
    resolve_version_runtime_read_scrub_context,
    scrub_diagnostics_document,
    scrub_sandbox_log_steps,
)

DEFAULT_LOG_LIMIT = 2000
MAX_LOG_LIMIT = 5000
MAX_HOSTED_EVENTS = 5000
MAX_DOWNLOAD_LINES = 50_000
MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024
DEFAULT_KEPT_DAYS = 30
_MAX_STEP_NAME_LENGTH = 160

VALID_LEVELS = frozenset({"debug", "info", "warn", "error"})
VALID_SOURCES = frozenset({"agent", "system", "world"})
VALID_HOST_KINDS = frozenset({"sandbox", "platform", "endpoint", "builtin"})

_DIAGNOSTICS_CACHE_MAX_ENTRIES = 64
_DIAGNOSTICS_CACHE_MAX_BYTES = 32 * 1024 * 1024

_K = TypeVar("_K")
_V = TypeVar("_V")


class _BoundedLRUCache(Generic[_K, _V]):
    """Thread-safe entry- and byte-bounded LRU cache."""

    def __init__(self, *, max_entries: int, max_bytes: int) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._items: OrderedDict[_K, tuple[_V, int]] = OrderedDict()
        self._bytes = 0
        self._lock = Lock()

    def get(self, key: _K) -> _V | None:
        with self._lock:
            cached = self._items.get(key)
            if cached is None:
                return None
            self._items.move_to_end(key)
            return cached[0]

    def put(self, key: _K, value: _V, item_bytes: int) -> None:
        if item_bytes > self._max_bytes:
            return
        with self._lock:
            existing = self._items.pop(key, None)
            if existing is not None:
                self._bytes = max(0, self._bytes - existing[1])
            self._items[key] = (value, item_bytes)
            self._bytes += item_bytes
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries or self._bytes > self._max_bytes:
                _, (_, evicted_bytes) = self._items.popitem(last=False)
                self._bytes = max(0, self._bytes - evicted_bytes)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0


_diagnostics_doc_cache: _BoundedLRUCache[tuple[str, str], dict[str, Any]] = (
    _BoundedLRUCache(
        max_entries=_DIAGNOSTICS_CACHE_MAX_ENTRIES,
        max_bytes=_DIAGNOSTICS_CACHE_MAX_BYTES,
    )
)
_parsed_steps_cache: _BoundedLRUCache[
    tuple[str, str, str, str],
    tuple[list[dict[str, Any]], bool, list[dict[str, Any]]],
] = _BoundedLRUCache(
    max_entries=_DIAGNOSTICS_CACHE_MAX_ENTRIES,
    max_bytes=_DIAGNOSTICS_CACHE_MAX_BYTES,
)

_PLATFORM_LABELS: dict[str, str] = {
    "vapi": "Vapi",
    "retell": "Retell",
    "retell_chat": "Retell",
    "livekit": "LiveKit",
    "livekit_bridge": "LiveKit",
    "bland": "Bland",
    "elevenlabs": "ElevenLabs",
    "openai": "OpenAI",
    "deepgram": "Deepgram",
}

_DOWNLOAD_TRUNCATION_FOOTER = (
    "\n... [truncated: exceeded download limit of 4 MiB / 50,000 lines]\n"
)

_SECTION_HEADER_RE = re.compile(r"^=====\s*(build|run):\s*(.+?)\s*=====$")
_STEP_HEADING_RE = re.compile(r"^(?:##\s+(.+?)|===\s*(.+?)\s*===|\[stage:([^\]]+)\])$")
_ISO_TS_PREFIX_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s+(?P<rest>.*)$"
)
_TIME_ONLY_PREFIX_RE = re.compile(
    r"^(?P<ts>\d{2}:\d{2}:\d{2}(?:[.,]\d{1,3})?)\s+(?P<rest>.*)$"
)
_LEVEL_PREFIX_RE = re.compile(
    r"^\[?(?P<level>DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL|FATAL)\]?[:\s]+(?P<rest>.*)$",
    re.IGNORECASE,
)
# PostgreSQL log lines (after optional timestamp stripping) use optional
# ``[TZ] [pid] [user@db]`` followed by an uppercase colon-terminated severity
# token (e.g. ``UTC [16155] LOG:  background worker ...``). Keeping this
# case-sensitive and colon-terminated prevents ordinary sentences starting with
# ``Log ...`` or ``BUILD LOG: ...`` from being misclassified as info.
_PG_LEVEL_PREFIX_RE = re.compile(
    r"^(?:(?:(?:[A-Z]{2,5}|[+-]\d{2}:?\d{2})\s+)?\[\d+\]\s+(?:[^\s:]+\s+)?)?"
    r"(?P<level>DEBUG[1-5]?|INFO|LOG|NOTICE|DETAIL|HINT|WARNING|ERROR|FATAL|PANIC):\s+(?P<rest>.*)$"
)
# These tokens say nothing about how serious the line is: PostgreSQL reports a
# crashed server process under ``LOG:``, so the message text decides the level.
_PG_NEUTRAL_LEVELS = frozenset({"log", "notice", "detail", "hint"})
_PG_LAUNCHER_SHUTDOWN_RE = re.compile(
    r'background worker "logical replication launcher" \(PID \d+\)'
    r" exited with exit code 1"
)
_SOURCE_PREFIX_RE = re.compile(
    r"^\[(?P<source>agent|system|world)\]\s+(?P<rest>.*)$", re.IGNORECASE
)
_WORLD_TOKEN_RE = re.compile(r"(?:\bworlds?[/=:]|\[\s*)(w\d+)(?:\s*\]|\b)")
_TRIAL_TOKEN_RE = re.compile(
    r"\b(?:execution_key|trial_key|scenario_key|trial|scenario)=([A-Za-z0-9._:/-]+)"
)
_ERROR_LINE_RE = re.compile(
    r"(?i)(?:\b(?:traceback|exception|fatal|unhandled|panic|segmentation fault)\b"
    r"|\berror:\s|\bexit(?:ed)?(?:\s+with)?\s+code\s+[1-9]\d*\b"
    r"|\b(?:402 Payment Required|500 Internal Server Error|502 Bad Gateway|503 Service Unavailable)\b)"
)
_WARN_LINE_RE = re.compile(
    r"(?i)(?:\bwarn(?:ing)?:\s|^not kept:|\bdeprecated\b|\bretry(?:ing)?\b)"
)

_STAGE_TITLES: dict[str, str] = {
    "received": "Receive job",
    "waiting_for_agent_check": "Wait for the agent version's check",
    "queued": "Queue job",
    "admitted": "Admit job",
    "provisioning": "Start sandbox",
    "acquiring_source": "Fetch source",
    "understanding_agent": "Read the agent",
    "authoring": "Build environment",
    "building": "Build environment",
    "building_environment": "Build environment",
    "validating": "Validate environment",
    "running": "Run simulation",
    "executing": "Run simulation",
    "finalizing": "Finalize results",
    "cleaning_up": "Clean up",
    "completed": "Complete",
    "failed": "Failure",
    "canceled": "Stop",
}

_ACTIVE_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.RECEIVED,
        HostedHarnessJob.State.QUEUED,
        HostedHarnessJob.State.WAITING_FOR_CAPACITY,
        HostedHarnessJob.State.ADMITTED,
        HostedHarnessJob.State.PROVISIONING,
        HostedHarnessJob.State.RUNNING,
        HostedHarnessJob.State.FINALIZING,
        HostedHarnessJob.State.CLEANING_UP,
        HostedHarnessJob.State.RETRY_WAIT,
    }
)


@dataclass(frozen=True)
class SandboxLogFilters:
    attempt: int | None = None
    levels: frozenset[str] = frozenset()
    sources: frozenset[str] = frozenset()
    q: str = ""
    world: str = ""
    trial_key: str = ""
    limit: int = DEFAULT_LOG_LIMIT
    cursor: int = 0
    after_sequence: int | None = None
    before_sequence: int | None = None
    tail: bool | None = None


def _has_content_filters(filters: SandboxLogFilters) -> bool:
    return bool(
        filters.levels
        or filters.sources
        or filters.q
        or filters.world
        or filters.trial_key
    )


def _use_tail_window(filters: SandboxLogFilters) -> bool:
    """Tail mode is opt-in (``tail=1``): the default stays the forward window so
    ``truncated``, ``total_entries``, error counts and Download keep covering the
    whole run for clients that only send ``cursor``."""
    if filters.after_sequence is not None or filters.before_sequence is not None:
        return False
    if int(filters.cursor or 0) > 0:
        return False
    return filters.tail is True


def _load_attempt_events(
    attempt: HostedHarnessAttempt | None,
    *,
    filters: SandboxLogFilters,
    trial_scoped: bool = False,
) -> tuple[list[HostedHarnessEvent], bool]:
    """Load accepted attempt events with SQL sequence cursor or tail pushdown.

    Returns ``(events, clipped)``; ``clipped`` is True when more matching rows
    exist beyond the loaded window, so callers report ``truncated``.

    ``trial_scoped`` callers filter the rows to one trial in Python afterwards, so
    they must not clip to the page ``limit`` first (sibling trials would crowd the
    target trial out); they load up to ``MAX_HOSTED_EVENTS`` rows instead.
    """
    if attempt is None:
        return [], False
    qs = HostedHarnessEvent.no_workspace_objects.filter(attempt=attempt, accepted=True)
    requested_limit = max(
        1, min(int(filters.limit or DEFAULT_LOG_LIMIT), MAX_HOSTED_EVENTS)
    )
    fetch_limit = (
        MAX_HOSTED_EVENTS
        if trial_scoped or _has_content_filters(filters)
        else requested_limit
    )

    def _clip(
        rows: list[HostedHarnessEvent],
    ) -> tuple[list[HostedHarnessEvent], bool]:
        if len(rows) > fetch_limit:
            return rows[:fetch_limit], True
        return rows, False

    if filters.after_sequence is not None:
        return _clip(
            list(
                qs.filter(sequence__gt=filters.after_sequence).order_by("sequence")[
                    : fetch_limit + 1
                ]
            )
        )

    if filters.before_sequence is not None:
        older, clipped = _clip(
            list(
                qs.filter(sequence__lt=filters.before_sequence).order_by("-sequence")[
                    : fetch_limit + 1
                ]
            )
        )
        older.reverse()
        return older, clipped

    if _use_tail_window(filters):
        newest, clipped = _clip(list(qs.order_by("-sequence")[: fetch_limit + 1]))
        newest.reverse()
        return newest, clipped

    return list(qs.order_by("sequence")[:MAX_HOSTED_EVENTS]), False


def clear_diagnostics_cache() -> None:
    """Clear the bounded in-process diagnostics document and parsed-step caches."""
    _diagnostics_doc_cache.clear()
    _parsed_steps_cache.clear()


def _estimate_doc_bytes(doc: Mapping[str, Any]) -> int:
    total = 256
    for field in ("entrypoint_log", "process_logs", "authored_files"):
        val = doc.get(field)
        if isinstance(val, str):
            total += len(val.encode("utf-8", errors="ignore"))
    return total


def _estimate_steps_bytes(
    entry_steps: Sequence[Mapping[str, Any]],
    proc_steps: Sequence[Mapping[str, Any]],
) -> int:
    total = 256
    for group in (entry_steps, proc_steps):
        for step in group:
            total += 128
            for entry in step.get("entries") or []:
                msg = entry.get("message")
                total += 160 + (len(msg) if isinstance(msg, str) else 0)
    return total


def _clone_steps(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            **step,
            "entries": [dict(entry) for entry in (step.get("entries") or [])],
        }
        for step in steps
    ]


def _load_cached_diagnostics(
    object_key: str,
    sha256: str | None = None,
    *,
    scrub_ctx: ReadScrubContext | None = None,
) -> dict[str, Any] | None:
    """Load a diagnostics snapshot from S3 with a thread-safe entry- and byte-bounded
    LRU cache keyed by ``(object_key, sha256)`` so repeated polling avoids re-downloading.

    When ``scrub_ctx`` carries held secret values or marks them unavailable,
    returns a freshly scrubbed copy without polluting the shared cache."""
    key = str(object_key or "").strip()
    if not key:
        return None
    digest = str(sha256 or "").strip()
    cache_key = (key, digest) if digest else None
    loaded: dict[str, Any] | None = None
    if cache_key is not None:
        loaded = _diagnostics_doc_cache.get(cache_key)
    if loaded is None:
        loaded = load_sandbox_diagnostics(key)
        if loaded is not None and cache_key is not None:
            _diagnostics_doc_cache.put(cache_key, loaded, _estimate_doc_bytes(loaded))
    if (
        loaded is not None
        and scrub_ctx is not None
        and (scrub_ctx.secret_values or scrub_ctx.held_values_unavailable)
    ):
        return scrub_diagnostics_document(loaded, scrub_ctx)
    return loaded


def _parsed_diagnostics_steps(
    diagnostics: Mapping[str, Any] | None,
    *,
    object_key: str | None = None,
    sha256: str | None = None,
    origin: datetime | None,
    default_status: str,
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """Parse entrypoint + process logs with entry- and byte-bounded LRU caching when
    ``(object_key, sha256)`` identifies an immutable snapshot."""
    if not diagnostics:
        return [], False, []
    key = str(object_key or "").strip()
    digest = str(sha256 or "").strip()
    cache_key = (
        (key, digest, _iso(origin) or "", default_status) if key and digest else None
    )
    if cache_key is not None:
        cached = _parsed_steps_cache.get(cache_key)
        if cached is not None:
            entry_steps, has_markers, proc_steps = cached
            return _clone_steps(entry_steps), has_markers, _clone_steps(proc_steps)

    entrypoint_log = str(diagnostics.get("entrypoint_log") or "")
    process_logs = str(diagnostics.get("process_logs") or "")
    entry_steps, has_markers = _parse_entrypoint_steps(
        entrypoint_log, origin=origin, default_status=default_status
    )
    proc_steps = _parse_process_log_sections(process_logs, origin=origin)
    if cache_key is not None:
        cloned = (_clone_steps(entry_steps), has_markers, _clone_steps(proc_steps))
        _parsed_steps_cache.put(
            cache_key, cloned, _estimate_steps_bytes(cloned[0], cloned[2])
        )
    return entry_steps, has_markers, proc_steps


def _url_hostname(raw_url: Any) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        return str(parsed.hostname or "").strip()
    except ValueError:
        return ""


def _url_origin(raw_url: Any) -> str:
    """Return only the URL origin (scheme://host[:port]) with no userinfo,
    path, query, or fragment; return an empty string when no valid host exists."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        hostname = str(parsed.hostname or "").strip()
        port = parsed.port
    except ValueError:
        return ""
    if not hostname:
        return ""
    scheme = (parsed.scheme or "https").lower()
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        return f"{scheme}://{host_part}:{port}"
    return f"{scheme}://{host_part}"


def _resolve_host_from_parts(
    *,
    connector: str = "",
    mode: str = "",
    source_kind: str = "",
    source: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    definition: AgentDefinition | None = None,
) -> dict[str, str] | None:
    """Resolve the agent's real host (``sandbox | platform | endpoint | builtin``).

    Returns ``None`` when the agent host cannot be honestly determined from real
    agent/version/job metadata.
    """
    conn = str(connector or "").strip().lower()
    mode_norm = str(mode or "").strip().lower()
    src_kind = str(source_kind or "").strip().lower()
    src = source if isinstance(source, Mapping) else {}
    cfg = config if isinstance(config, Mapping) else {}

    if conn in {"hosted_agent", "builtin", "prompt"}:
        return {
            "kind": "builtin",
            "label": "Future AGI",
            "where": str(cfg.get("model") or ""),
        }

    if conn in _PLATFORM_LABELS:
        if src_kind in {"github", "archive"} and mode_norm == "environment_backed":
            return {
                "kind": "sandbox",
                "label": "Sandbox",
                "where": str(
                    src.get("repository") or src.get("archive_artifact_id") or src_kind
                ),
            }
        label = _PLATFORM_LABELS[conn]
        if conn in {"livekit", "livekit_bridge"}:
            raw_lk_url = cfg.get("livekit_url") or src.get("livekit_url")
            where = (
                _url_origin(raw_lk_url)
                if raw_lk_url
                else str(cfg.get("agent_name") or "")
            )
        else:
            where = str(
                cfg.get("assistant_id")
                or cfg.get("agent_id")
                or src.get("assistant_id")
                or (getattr(definition, "assistant_id", None) or "")
            )
        return {"kind": "platform", "label": label, "where": where}

    if src_kind == "provider":
        provider = (
            str(src.get("provider") or (getattr(definition, "provider", None) or ""))
            .strip()
            .lower()
        )
        if provider:
            label = _PLATFORM_LABELS.get(provider, provider.replace("_", " ").title())
            where = str(
                src.get("assistant_id")
                or cfg.get("assistant_id")
                or cfg.get("agent_id")
                or (getattr(definition, "assistant_id", None) or "")
            )
            return {"kind": "platform", "label": label, "where": where}

    if src_kind == "livekit":
        raw_lk_url = cfg.get("livekit_url") or src.get("livekit_url")
        where = (
            _url_origin(raw_lk_url) if raw_lk_url else str(cfg.get("agent_name") or "")
        )
        return {"kind": "platform", "label": "LiveKit", "where": where}

    if conn == "phone" or src_kind == "phone":
        phone = str(
            cfg.get("phone_number")
            or src.get("phone_number")
            or (getattr(definition, "contact_number", None) or "")
        ).strip()
        return {
            "kind": "endpoint",
            "label": phone or "your phone endpoint",
            "where": phone,
        }

    if (
        conn in {"mcp_client", "mcp", "http", "webhook", "websocket", "sdk", "remote"}
        or src_kind == "remote"
    ):
        url = str(
            cfg.get("url")
            or cfg.get("endpoint")
            or cfg.get("server_url")
            or cfg.get("webhook_url")
            or src.get("url")
            or (getattr(definition, "websocket_url", None) or "")
        ).strip()
        hostname = _url_hostname(url)
        fallback = (
            "your MCP endpoint" if conn in {"mcp_client", "mcp"} else "your endpoint"
        )
        return {
            "kind": "endpoint",
            "label": hostname or fallback,
            "where": _url_origin(url),
        }

    if src_kind in {"github", "archive"} or conn in {
        "auto",
        "code",
        "framework",
        "upload",
        "repo",
    }:
        where = str(
            src.get("repository") or src.get("archive_artifact_id") or src_kind or ""
        )
        return {"kind": "sandbox", "label": "Sandbox", "where": where}

    if definition is not None:
        provider = str(getattr(definition, "provider", None) or "").strip().lower()
        if provider:
            if provider in _PLATFORM_LABELS:
                return {
                    "kind": "platform",
                    "label": _PLATFORM_LABELS[provider],
                    "where": str(getattr(definition, "assistant_id", None) or ""),
                }
            if provider in {"futureagi", "builtin", "hosted_agent", "prompt"}:
                return {"kind": "builtin", "label": "Future AGI", "where": ""}
            if provider in {"phone", "twilio", "sip"}:
                phone = str(getattr(definition, "contact_number", None) or "").strip()
                return {
                    "kind": "endpoint",
                    "label": phone or "your phone endpoint",
                    "where": phone,
                }
            if provider in {"webhook", "http", "websocket", "mcp", "sdk", "custom"}:
                url = str(getattr(definition, "websocket_url", None) or "").strip()
                return {
                    "kind": "endpoint",
                    "label": _url_hostname(url) or "your endpoint",
                    "where": _url_origin(url),
                }
        ws_url = str(getattr(definition, "websocket_url", None) or "").strip()
        if ws_url:
            return {
                "kind": "endpoint",
                "label": _url_hostname(ws_url) or "your endpoint",
                "where": _url_origin(ws_url),
            }
        contact = str(getattr(definition, "contact_number", None) or "").strip()
        if contact:
            return {"kind": "endpoint", "label": contact, "where": contact}

    return None


def _host_from_runtime(
    runtime: HarnessAgentVersionRuntime | None,
    definition: AgentDefinition | None = None,
) -> dict[str, str] | None:
    if runtime is None:
        return _resolve_host_from_parts(definition=definition)
    payload = (
        runtime.agent_payload if isinstance(runtime.agent_payload, Mapping) else {}
    )
    config = payload.get("config") if isinstance(payload.get("config"), Mapping) else {}
    source = runtime.source if isinstance(runtime.source, Mapping) else {}
    resolved_def = definition or getattr(runtime, "agent_definition", None)
    return _resolve_host_from_parts(
        connector=str(payload.get("connector") or ""),
        mode=str(payload.get("mode") or ""),
        source_kind=str(runtime.source_kind or ""),
        source=source,
        config=config,
        definition=resolved_def,
    )


def _host_from_job(job: HostedHarnessJob | None) -> dict[str, str] | None:
    if job is None:
        return None
    payload: Mapping[str, Any] = job.payload if isinstance(job.payload, Mapping) else {}
    raw_agent = payload.get("agent")
    agent: Mapping[str, Any] = raw_agent if isinstance(raw_agent, Mapping) else {}
    raw_source = payload.get("source")
    source: Mapping[str, Any] = raw_source if isinstance(raw_source, Mapping) else {}
    raw_config = agent.get("config")
    config: Mapping[str, Any] = raw_config if isinstance(raw_config, Mapping) else {}
    definition: AgentDefinition | None = None
    runtime: HarnessAgentVersionRuntime | None = None
    if job.agent_version_id:
        runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=job.agent_version_id
            )
            .select_related("agent_definition")
            .defer("credential_blob")
            .first()
        )
        if runtime is not None:
            definition = runtime.agent_definition
        else:
            try:
                if job.agent_version is not None:
                    definition = job.agent_version.agent_definition
            except ObjectDoesNotExist:
                definition = None
    host = _resolve_host_from_parts(
        connector=str(agent.get("connector") or ""),
        mode=str(agent.get("mode") or ""),
        source_kind=str(source.get("kind") or ""),
        source=source,
        config=config,
        definition=definition,
    )
    if host is not None:
        return host
    return _host_from_runtime(runtime, definition)


def resolve_execution_host(execution: Any) -> dict[str, str] | None:
    """Resolve agent host for a ``TestExecution`` when no ``HostedHarnessJob`` exists."""
    run_test = getattr(execution, "run_test", None)
    if run_test is None:
        return None
    definition = getattr(run_test, "agent_definition", None)
    if definition is None:
        agent_version = getattr(run_test, "agent_version", None)
        definition = getattr(agent_version, "agent_definition", None)
    return _resolve_host_from_parts(definition=definition)


def _host_from_scan(scan: AgentScan) -> dict[str, str] | None:
    source = scan.source if isinstance(scan.source, Mapping) else {}
    src_kind = str(source.get("kind") or "").strip().lower()
    if not src_kind:
        return None
    return _resolve_host_from_parts(source_kind=src_kind, source=source)


def _host_from_epoch(fix_run: AgentFixRun) -> dict[str, str] | None:
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=fix_run.base_agent_version_id
        )
        .select_related("agent_definition")
        .defer("credential_blob")
        .first()
        if fix_run.base_agent_version_id
        else None
    )
    definition = runtime.agent_definition if runtime is not None else None
    if definition is None and fix_run.base_agent_version_id:
        try:
            definition = fix_run.base_agent_version.agent_definition
        except ObjectDoesNotExist:
            definition = None
    host = _host_from_runtime(runtime, definition)
    if host is not None:
        return host
    try:
        env_job = fix_run.environment
    except ObjectDoesNotExist:
        env_job = None
    return _host_from_job(env_job)


def _phase_step(
    *,
    step_id: str,
    name: str,
    status: str,
    entries: list[dict[str, Any]],
    start_ms: int | None = None,
    duration_ms: int | None = None,
) -> dict[str, Any]:
    resolved_start = start_ms
    if resolved_start is None and entries:
        resolved_start = entries[0].get("ts_ms")
    return {
        "id": step_id,
        "name": name,
        "status": status,
        "start_ms": resolved_start,
        "duration_ms": duration_ms,
        "entries": entries,
    }


def _envelope(
    *,
    scope: str,
    title: str,
    available: bool,
    unavailable_reason: str | None = None,
    sandbox_id: str = "",
    live: bool = False,
    outcome: str = "passed",
    status_line: str = "Ended",
    exit_code: int | None = None,
    cpu: int | None = None,
    memory_gb: int | None = None,
    disk_gb: int | None = None,
    kept_days: int = DEFAULT_KEPT_DAYS,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    cleaned_at: datetime | None = None,
    host: dict[str, str] | None = None,
    span: dict[str, Any] | None = None,
    trial_spans: dict[str, dict[str, Any]] | None = None,
    turn_error_markers: dict[str, str] | None = None,
    finalized: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    fin = finalized or {}
    return {
        "sandbox_id": sandbox_id,
        "scope": scope,
        "title": title,
        "available": available,
        "unavailable_reason": unavailable_reason,
        "live": live,
        "outcome": outcome,
        "status_line": status_line,
        "exit_code": exit_code,
        "cpu": cpu,
        "memory_gb": memory_gb,
        "disk_gb": disk_gb,
        "kept_days": kept_days,
        "total_duration_ms": fin.get("total_duration_ms"),
        "slowest_step_id": fin.get("slowest_step_id"),
        "error_count": int(fin.get("error_count") or 0),
        "warning_count": int(fin.get("warning_count") or 0),
        "started_at": _iso(started_at),
        "finished_at": _iso(finished_at),
        "cleaned_at": _iso(cleaned_at),
        "host": host,
        "span": span,
        "trial_spans": trial_spans if trial_spans is not None else {},
        "turn_error_markers": (
            turn_error_markers if turn_error_markers is not None else {}
        ),
        "truncated": bool(fin.get("truncated", False)),
        "total_entries": int(fin.get("total_entries") or 0),
        "returned_entries": int(fin.get("returned_entries") or 0),
        "next_cursor": fin.get("next_cursor"),
        "steps": list(fin.get("steps") or []),
    }


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return timezone.make_aware(value, UTC) if timezone.is_naive(value) else value
    if isinstance(value, str):
        text = value.strip().replace(",", ".")
        if not text:
            return None
        try:
            parsed = parse_datetime(text)
        except (ValueError, TypeError):
            parsed = None
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(text)
            except (ValueError, TypeError):
                return None
        return timezone.make_aware(parsed, UTC) if timezone.is_naive(parsed) else parsed
    return None


def _is_expired(
    ref_dt: datetime | None,
    *,
    kept_days: int = DEFAULT_KEPT_DAYS,
    now: datetime | None = None,
) -> bool:
    """Return True when ``ref_dt`` is older than the ``kept_days`` retention window."""
    if ref_dt is None:
        return False
    parsed_ref = _parse_dt(ref_dt)
    if parsed_ref is None:
        return False
    current = _parse_dt(now) if now is not None else timezone.now()
    if current is None:
        current = timezone.now()
    return (current - parsed_ref) > timedelta(days=kept_days)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _from_an_earlier_attempt(meta: Mapping[str, Any], last_ended: Any) -> bool:
    stamp = _parse_dt(
        meta.get("started_at") or meta.get("captured_at") or meta.get("finished_at")
    )
    ended = _parse_dt(last_ended)
    return stamp is not None and ended is not None and stamp <= ended


def _duration_ms_between(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    delta_ms = int(round((end - start).total_seconds() * 1000))
    return max(0, delta_ms)


def _format_ts(
    dt: datetime | None, origin: datetime | None, raw_ts: str = ""
) -> tuple[str, int | None]:
    if dt is not None:
        offset_ms = (
            max(0, int(round((dt - origin).total_seconds() * 1000)))
            if origin is not None
            else None
        )
        return dt.strftime("%H:%M:%S.%f")[:-3], offset_ms
    if raw_ts:
        return raw_ts, None
    return "", None


def _split_pg_level(line: str) -> tuple[str | None, str]:
    """The severity a PostgreSQL line states, if it states one, and its message."""
    match = _PG_LEVEL_PREFIX_RE.match(line)
    if match is None:
        return None, line
    level = match.group("level").lower()
    return None if level in _PG_NEUTRAL_LEVELS else level, match.group("rest")


def _normalize_level(raw: str | None, message: str = "") -> str:
    token = str(raw or "").strip().lower()
    if not token and message:
        text = message.strip()
        iso_match = _ISO_TS_PREFIX_RE.match(text)
        if iso_match:
            text = iso_match.group("rest")
        pg_level, text = _split_pg_level(text)
        if _PG_LAUNCHER_SHUTDOWN_RE.fullmatch(text.strip()):
            return "info"
        token = pg_level or ""
    if token in {"debug", "debug1", "debug2", "debug3", "debug4", "debug5", "trace"}:
        return "debug"
    if token in {"info", "notice"}:
        return "info"
    if token in {"warn", "warning"}:
        return "warn"
    if token in {"error", "err", "critical", "fatal", "panic"}:
        return "error"
    if _ERROR_LINE_RE.search(message):
        return "error"
    if _WARN_LINE_RE.search(message):
        return "warn"
    return "info"


def _normalize_source(raw: str | None, default: str = "system") -> str:
    token = str(raw or "").strip().lower()
    if token in VALID_SOURCES:
        return token
    return default if default in VALID_SOURCES else "system"


def _slug_id(name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return slug[:48] or fallback


def _clean_step_name(raw: str, fallback: str = "Step") -> str:
    """Redact secret patterns and cap parsed step headings to 160 characters."""
    cleaned = " ".join(redact_log_text(str(raw or "")).split()).strip()
    if not cleaned:
        return fallback
    if len(cleaned) > _MAX_STEP_NAME_LENGTH:
        return cleaned[: _MAX_STEP_NAME_LENGTH - 1].rstrip() + "…"
    return cleaned


def _make_entry(
    *,
    entry_id: str,
    message: str,
    level: str = "info",
    source: str = "system",
    ts: str = "",
    ts_ms: int | None = None,
    world: str | None = None,
    trial_key: str | None = None,
    turn_index: int | None = None,
    detail: str | None = None,
    abs_dt: datetime | None = None,
) -> dict[str, Any]:
    clean_message = redact_log_text(message).strip()
    clean_detail = redact_log_text(detail).strip() if detail else None
    entry: dict[str, Any] = {
        "id": entry_id,
        "ts": ts,
        "ts_ms": max(0, int(ts_ms)) if ts_ms is not None else None,
        "level": level if level in VALID_LEVELS else "info",
        "source": source if source in VALID_SOURCES else "system",
        "message": clean_message,
        "world": world or None,
        "trial_key": trial_key or None,
        "turn_index": turn_index,
        "detail": clean_detail,
        "_redacted": True,
    }
    if abs_dt is not None:
        entry["_abs_dt"] = abs_dt
    return entry


def _parse_log_line(
    line: str,
    *,
    index: int,
    origin: datetime | None,
    default_source: str = "system",
    default_world: str | None = None,
    prefix: str = "e",
) -> dict[str, Any]:
    raw = str(line).rstrip("\r\n")
    abs_dt: datetime | None = None
    raw_ts = ""
    rest = raw

    iso_match = _ISO_TS_PREFIX_RE.match(rest)
    if iso_match:
        candidate_ts = iso_match.group("ts")
        parsed_dt = _parse_dt(candidate_ts)
        if parsed_dt is not None:
            raw_ts = candidate_ts
            abs_dt = parsed_dt
            rest = iso_match.group("rest")
    else:
        time_match = _TIME_ONLY_PREFIX_RE.match(rest)
        if time_match:
            raw_ts = time_match.group("ts").replace(",", ".")
            rest = time_match.group("rest")

    explicit_level: str | None = None
    level_match = _LEVEL_PREFIX_RE.match(rest)
    if level_match:
        explicit_level = level_match.group("level")
        rest = level_match.group("rest")
    else:
        explicit_level, rest = _split_pg_level(rest)

    source = default_source
    source_match = _SOURCE_PREFIX_RE.match(rest)
    if source_match:
        source = _normalize_source(source_match.group("source"), default_source)
        rest = source_match.group("rest")

    world = default_world
    world_match = _WORLD_TOKEN_RE.search(rest)
    if world_match:
        world = world_match.group(1)

    trial_key: str | None = None
    trial_match = _TRIAL_TOKEN_RE.search(rest)
    if trial_match:
        trial_key = trial_match.group(1)

    level = _normalize_level(explicit_level, rest)
    ts, ts_ms = _format_ts(abs_dt, origin, raw_ts)
    return _make_entry(
        entry_id=f"{prefix}-{index}",
        message=rest or raw,
        level=level,
        source=source,
        ts=ts,
        ts_ms=ts_ms,
        world=world,
        trial_key=trial_key,
        turn_index=None,
        abs_dt=abs_dt,
    )


def _infer_process_source(path: str) -> str:
    lowered = path.lower()
    if "agent" in lowered:
        return "agent"
    if any(
        token in lowered for token in ("world", "mock", "seed", "postgres", "redis")
    ):
        return "world"
    return "system"


def _parse_process_log_sections(
    process_logs: str,
    *,
    origin: datetime | None,
) -> list[dict[str, Any]]:
    """Parse ``===== build|run: <path> =====`` sections from process_logs."""
    if not process_logs or not process_logs.strip():
        return []
    sections: list[tuple[str, str, list[str]]] = []
    current_kind: str | None = None
    current_path: str | None = None
    current_lines: list[str] = []

    for line in process_logs.splitlines():
        header = _SECTION_HEADER_RE.match(line.strip())
        if header:
            if current_kind is not None:
                sections.append((current_kind, current_path or "", current_lines))
            current_kind = header.group(1).lower()
            current_path = header.group(2).strip()
            current_lines = []
        else:
            if current_kind is None:
                current_kind = "raw"
                current_path = "process"
            if line.strip():
                current_lines.append(line)

    if current_kind is not None and current_lines:
        sections.append((current_kind, current_path or "", current_lines))

    # Group by (kind, label) while keeping real section boundaries.
    steps: list[dict[str, Any]] = []
    entry_counter = 0
    for idx, (kind, path, lines) in enumerate(sections):
        if not lines:
            continue
        source = _infer_process_source(path)
        world_match = _WORLD_TOKEN_RE.search(path)
        world = world_match.group(1) if world_match else None
        entries: list[dict[str, Any]] = []
        for raw_line in lines:
            entry_counter += 1
            entries.append(
                _parse_log_line(
                    raw_line,
                    index=entry_counter,
                    origin=origin,
                    default_source=source,
                    default_world=world,
                    prefix="p",
                )
            )
        if kind == "raw":
            step_id = "raw-process"
            step_name = "Process logs"
        else:
            basename = path.rsplit("/", 1)[-1] or path
            step_name = _clean_step_name(
                f"{'Build' if kind == 'build' else 'Run'}: {basename}",
                fallback="Process logs",
            )
            step_id = _slug_id(step_name, f"proc-{idx}")
        steps.append(
            {
                "id": step_id,
                "name": step_name,
                "status": "done",
                "start_ms": entries[0]["ts_ms"] if entries else None,
                "duration_ms": _entries_duration_ms(entries),
                "entries": entries,
                "_source_path": path,
            }
        )
    return steps


def _parse_entrypoint_steps(
    entrypoint_log: str,
    *,
    origin: datetime | None,
    default_status: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse entrypoint_log into steps ONLY if real step/stage headers exist.

    Returns ``(steps, has_explicit_markers)``. When no explicit step markers exist,
    returns a single ``Raw sandbox log`` step and ``False``.
    """
    lines = [line for line in (entrypoint_log or "").splitlines() if line.strip()]
    if not lines:
        return [], False

    groups: list[tuple[str, list[str]]] = []
    has_markers = False
    current_name: str | None = None
    current_lines: list[str] = []

    for raw_line in lines:
        stripped = raw_line.strip()
        heading = _STEP_HEADING_RE.match(stripped)
        if heading:
            has_markers = True
            if current_name is not None or current_lines:
                groups.append((current_name or "Raw sandbox log", current_lines))
            raw_title = (
                heading.group(1) or heading.group(2) or heading.group(3) or ""
            ).strip()
            mapped_title = _STAGE_TITLES.get(raw_title.lower(), raw_title)
            current_name = _clean_step_name(mapped_title, fallback="Raw sandbox log")
            current_lines = []
        else:
            current_lines.append(raw_line)

    if current_name is not None or current_lines:
        groups.append((current_name or "Raw sandbox log", current_lines))

    if not has_markers:
        entries = [
            _parse_log_line(line, index=i + 1, origin=origin, prefix="e")
            for i, line in enumerate(lines)
        ]
        return (
            [
                _phase_step(
                    step_id="raw",
                    name="Raw sandbox log",
                    status=default_status,
                    start_ms=entries[0]["ts_ms"] if entries else None,
                    duration_ms=_entries_duration_ms(entries),
                    entries=entries,
                )
            ],
            False,
        )

    steps: list[dict[str, Any]] = []
    entry_counter = 0
    for idx, (name, group_lines) in enumerate(groups):
        entries = []
        for raw_line in group_lines:
            entry_counter += 1
            entries.append(
                _parse_log_line(
                    raw_line, index=entry_counter, origin=origin, prefix="e"
                )
            )
        is_last = idx == len(groups) - 1
        step_status = default_status if is_last else "done"
        steps.append(
            {
                "id": _slug_id(name, f"step-{idx + 1}"),
                "name": name,
                "status": step_status,
                "start_ms": entries[0]["ts_ms"] if entries else None,
                "duration_ms": _entries_duration_ms(entries),
                "entries": entries,
            }
        )
    return steps, True


def _entries_duration_ms(entries: Sequence[Mapping[str, Any]]) -> int | None:
    dts = [e["_abs_dt"] for e in entries if isinstance(e.get("_abs_dt"), datetime)]
    if len(dts) >= 2:
        return _duration_ms_between(dts[0], dts[-1])
    return None


def _count_contiguous_error_runs(entries: Sequence[Mapping[str, Any]]) -> int:
    runs = 0
    in_error = False
    for entry in entries:
        if entry.get("level") == "error":
            if not in_error:
                runs += 1
                in_error = True
        else:
            in_error = False
    return runs


def _compute_step_summary_and_status(
    entries: Sequence[Mapping[str, Any]],
    base_status: str,
) -> tuple[str, str]:
    """Compute the one-line step summary and promote closing warnings to ``warning``.

    1. If any ``error`` entry exists: summary is the last entry of the FIRST
       contiguous error block.
    2. Else find the last non-``debug`` entry (``closing``):
       - If ``closing`` has ``level == "warn"``: summary is ``closing.message``,
         and if ``base_status`` is not ``failed``/``running``/``pending``,
         promote status to ``"warning"``.
       - Else: summary is the last ``info`` entry (fallback ``closing``),
         stripping a leading ``"$ "``.
    """
    status = base_status
    first_err_idx = next(
        (idx for idx, entry in enumerate(entries) if entry.get("level") == "error"),
        None,
    )
    if first_err_idx is not None:
        end_err_idx = first_err_idx
        while (
            end_err_idx + 1 < len(entries)
            and entries[end_err_idx + 1].get("level") == "error"
        ):
            end_err_idx += 1
        return str(entries[end_err_idx].get("message") or ""), status

    non_debug = [entry for entry in entries if entry.get("level") != "debug"]
    closing = non_debug[-1] if non_debug else (entries[-1] if entries else None)
    if closing is not None and closing.get("level") == "warn":
        if status not in ("failed", "running", "pending"):
            status = "warning"
        return str(closing.get("message") or ""), status

    last_info = next(
        (entry for entry in reversed(entries) if entry.get("level") == "info"),
        None,
    )
    chosen = last_info or closing
    raw_summary = str(chosen.get("message") or "") if chosen is not None else ""
    if raw_summary.startswith("$ "):
        raw_summary = raw_summary[2:]
    return raw_summary, status


def format_rounded_duration(duration_ms: int) -> str:
    """Format rounded duration: ``<60s`` -> ``Xs``, else ``Xm YYs``."""
    seconds = round(max(0, duration_ms) / 1000)
    if seconds < 60:
        return f"{seconds}s"
    minutes, rem = divmod(seconds, 60)
    return f"{minutes}m {rem:02d}s"


def _compute_slowest_step_id(steps: Sequence[Mapping[str, Any]]) -> str | None:
    """Unique winner with max rounded formatted duration among completed/failed/warning steps.

    Ties return ``None``.
    """
    eligible: list[tuple[int, str]] = []
    for step in steps:
        duration_ms = step.get("duration_ms")
        if (
            step.get("status") in ("done", "failed", "warning")
            and isinstance(duration_ms, int)
            and duration_ms > 0
        ):
            eligible.append((round(duration_ms / 1000), str(step["id"])))
    if not eligible:
        return None
    max_rounded = max(sec for sec, _ in eligible)
    winners = [step_id for sec, step_id in eligible if sec == max_rounded]
    return winners[0] if len(winners) == 1 else None


def _entry_matches_filters(
    entry: Mapping[str, Any], filters: SandboxLogFilters
) -> bool:
    if filters.levels and entry.get("level") not in filters.levels:
        return False
    if filters.sources and entry.get("source") not in filters.sources:
        return False
    if filters.world and entry.get("world") != filters.world:
        return False
    if filters.trial_key and entry.get("trial_key") != filters.trial_key:
        return False
    if filters.q:
        needle = filters.q.lower()
        haystack = f"{entry.get('message') or ''}\n{entry.get('detail') or ''}".lower()
        if needle not in haystack:
            return False
    return True


def finalize_steps(
    raw_steps: list[dict[str, Any]],
    *,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    filters: SandboxLogFilters | None = None,
    window_clipped: bool = False,
) -> dict[str, Any]:
    """Normalize steps: defense-in-depth redaction, summaries, warning promotion,
    error/warning counts, duration shares, slowest-step winner, filtering & pagination."""
    active_filters = filters or SandboxLogFilters()
    normalized_steps: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, step in enumerate(raw_steps):
        base_id = str(step.get("id") or f"step-{idx + 1}")
        step_id = base_id
        suffix = 2
        while step_id in seen_ids:
            step_id = f"{base_id}-{suffix}"
            suffix += 1
        seen_ids.add(step_id)

        raw_entries = list(step.get("entries") or [])
        redacted_entries: list[dict[str, Any]] = []
        for e_idx, entry in enumerate(raw_entries):
            raw_ts_ms = entry.get("ts_ms")
            already_redacted = bool(entry.get("_redacted"))
            raw_msg = str(entry.get("message") or "")
            clean_msg = (
                raw_msg.strip()
                if already_redacted
                else redact_log_text(raw_msg).strip()
            )
            raw_detail = entry.get("detail")
            clean_detail = (
                (
                    str(raw_detail).strip()
                    if already_redacted
                    else redact_log_text(str(raw_detail)).strip()
                )
                if raw_detail
                else None
            )
            redacted_entries.append(
                {
                    "id": str(entry.get("id") or f"{step_id}-{e_idx + 1}"),
                    "ts": str(entry.get("ts") or ""),
                    "ts_ms": (
                        max(0, int(raw_ts_ms)) if raw_ts_ms is not None else None
                    ),
                    "level": (
                        entry.get("level")
                        if entry.get("level") in VALID_LEVELS
                        else "info"
                    ),
                    "source": (
                        entry.get("source")
                        if entry.get("source") in VALID_SOURCES
                        else "system"
                    ),
                    "message": clean_msg,
                    "world": entry.get("world") or None,
                    "trial_key": entry.get("trial_key") or None,
                    "turn_index": entry.get("turn_index"),
                    "detail": clean_detail,
                }
            )

        base_status = str(step.get("status") or "done")
        if base_status not in ("done", "failed", "warning", "running", "pending"):
            base_status = "done"

        summary, computed_status = _compute_step_summary_and_status(
            redacted_entries, base_status
        )
        error_count = _count_contiguous_error_runs(redacted_entries)
        warning_count = sum(1 for e in redacted_entries if e["level"] == "warn")
        duration_ms = step.get("duration_ms")
        if duration_ms is not None:
            duration_ms = max(0, int(duration_ms))
        start_ms = step.get("start_ms")
        if start_ms is not None:
            start_ms = max(0, int(start_ms))

        normalized_steps.append(
            {
                "id": step_id,
                "name": _clean_step_name(
                    str(step.get("name") or step_id), fallback=step_id
                ),
                "summary": summary,
                "status": computed_status,
                "start_ms": start_ms,
                "duration_ms": duration_ms,
                "duration_share_pct": 0.0,
                "error_count": error_count,
                "warning_count": warning_count,
                "entries": redacted_entries,
            }
        )

    step_duration_sum = sum(
        s["duration_ms"]
        for s in normalized_steps
        if isinstance(s["duration_ms"], int) and s["duration_ms"] > 0
    )
    span_duration_ms = _duration_ms_between(started_at, finished_at)
    if span_duration_ms is not None:
        total_duration_ms: int | None = max(span_duration_ms, step_duration_sum)
    elif step_duration_sum > 0:
        total_duration_ms = step_duration_sum
    else:
        total_duration_ms = None

    share_denom = step_duration_sum or (total_duration_ms or 0)
    for step in normalized_steps:
        dur = step["duration_ms"]
        if share_denom > 0 and isinstance(dur, int) and dur > 0:
            step["duration_share_pct"] = round((dur / share_denom) * 100.0, 1)
        else:
            step["duration_share_pct"] = 0.0

    slowest_step_id = _compute_slowest_step_id(normalized_steps)
    total_error_count = sum(s["error_count"] for s in normalized_steps)
    total_warning_count = sum(s["warning_count"] for s in normalized_steps)

    # Apply query filters & cursor/limit pagination across flattened entry positions.
    cursor = max(0, int(active_filters.cursor or 0))
    limit = max(1, int(active_filters.limit or DEFAULT_LOG_LIMIT))
    use_tail = _use_tail_window(active_filters)

    matching_per_step: list[list[dict[str, Any]]] = []
    total_matching = 0
    for step in normalized_steps:
        matched = [
            entry
            for entry in step["entries"]
            if _entry_matches_filters(entry, active_filters)
        ]
        matching_per_step.append(matched)
        total_matching += len(matched)

    if use_tail and total_matching > limit:
        window_start = total_matching - limit
        window_end = total_matching
    else:
        window_start = cursor
        window_end = cursor + limit

    returned_entries = 0
    seen_matching = 0
    paged_steps: list[dict[str, Any]] = []
    for step, matched in zip(normalized_steps, matching_per_step, strict=True):
        kept_entries: list[dict[str, Any]] = []
        for entry in matched:
            if window_start <= seen_matching < window_end:
                kept_entries.append(entry)
                returned_entries += 1
            seen_matching += 1
        paged_steps.append({**step, "entries": kept_entries})

    if use_tail:
        truncated = window_clipped or total_matching > returned_entries
        next_cursor = None
    else:
        more_in_window = (cursor + returned_entries) < total_matching
        truncated = window_clipped or more_in_window
        next_cursor = (cursor + returned_entries) if more_in_window else None

    return {
        "steps": paged_steps,
        "total_duration_ms": total_duration_ms,
        "slowest_step_id": slowest_step_id,
        "error_count": total_error_count,
        "warning_count": total_warning_count,
        "total_entries": total_matching,
        "returned_entries": returned_entries,
        "truncated": truncated,
        "next_cursor": next_cursor,
    }


def _outcome_and_status_line(
    *,
    live: bool,
    stopped: bool,
    failed: bool,
    has_warning: bool,
    exit_code: int | None,
) -> tuple[str, str]:
    if live:
        return "running", "Running"
    if stopped:
        return "stopped", "Stopped"
    if failed:
        if exit_code is not None and exit_code != 0:
            return "failed", f"Exit {exit_code}"
        return "failed", "Failed"
    if has_warning:
        status_line = f"Exited {exit_code}" if exit_code is not None else "Ended"
        return "warning", status_line
    status_line = f"Exited {exit_code}" if exit_code is not None else "Ended"
    return "passed", status_line


def build_unavailable_sandbox_logs(
    *,
    scope: str,
    title: str,
    reason: str,
    sandbox_id: str = "",
    live: bool = False,
    host: dict[str, str] | None = None,
    kept_days: int = DEFAULT_KEPT_DAYS,
) -> dict[str, Any]:
    is_live = bool(live)
    outcome = "running" if is_live else "stopped"
    status_line = "Running" if is_live else "Unavailable"
    return _envelope(
        scope=scope,
        title=title,
        available=False,
        unavailable_reason=reason,
        sandbox_id=sandbox_id,
        live=is_live,
        outcome=outcome,
        status_line=status_line,
        kept_days=kept_days,
        host=host,
    )


def _runtime_resources(
    job: HostedHarnessJob | None,
) -> tuple[int | None, int | None, int | None]:
    if job is None:
        return None, None, None
    runtime = (job.payload or {}).get("runtime")
    if not isinstance(runtime, Mapping):
        return None, None, None
    cpu = runtime.get("cpu") or runtime.get("cpu_units")
    mem_gb = runtime.get("memory_gb")
    if mem_gb is None and runtime.get("memory_mb"):
        try:
            mem_gb = max(1, round(float(runtime["memory_mb"]) / 1024.0))
        except (TypeError, ValueError):
            mem_gb = None
    disk_gb = runtime.get("disk_gb")
    return (
        int(cpu)
        if isinstance(cpu, (int, float)) and not isinstance(cpu, bool)
        else None,
        int(mem_gb)
        if isinstance(mem_gb, (int, float)) and not isinstance(mem_gb, bool)
        else None,
        int(disk_gb)
        if isinstance(disk_gb, (int, float)) and not isinstance(disk_gb, bool)
        else None,
    )


def _job_title(job: HostedHarnessJob, scope: str) -> str:
    metadata = (job.payload or {}).get("metadata") or {}
    name = str(
        job.name or metadata.get("name") or metadata.get("agent_name") or ""
    ).strip()
    if name:
        return name
    return f"{scope.title()} {str(job.id)[:8]}"


@dataclass(frozen=True)
class _EventLine:
    """One hosted harness event as the log reader shows it."""

    message: str
    level: str
    source: str
    detail: str | None
    world: str | None
    trial_key: str | None
    turn_index: int | None


def _event_line(
    event: HostedHarnessEvent, *, stage_key: str, job_failed: bool
) -> _EventLine | None:
    """The log line one event becomes, or None for a ``log`` event with no text (the reader skips it)."""
    payload = event.payload if isinstance(event.payload, Mapping) else {}
    ev_type = str(event.event_type or "log")
    world = payload.get("world") or payload.get("world_id")
    trial_key = (
        payload.get("execution_key")
        or payload.get("trial_key")
        or payload.get("scenario_key")
    )
    raw_turn = payload.get("turn_index")
    turn_index = (
        int(raw_turn)
        if isinstance(raw_turn, int)
        and not isinstance(raw_turn, bool)
        and raw_turn >= 0
        else None
    )
    detail: str | None = None
    if ev_type == "log":
        msg = str(payload.get("message") or payload.get("text") or "").strip()
        if not msg:
            return None
        level = _normalize_level(payload.get("level"), msg)
        source = _normalize_source(payload.get("source"), "system")
        detail = str(payload.get("detail") or "") or None
    elif ev_type == "stage_changed":
        msg = str(
            payload.get("message")
            or f"Entered stage {_STAGE_TITLES.get(stage_key, stage_key)}"
        )
        level, source = "info", "system"
    elif ev_type == "world_unhealthy":
        msg = str(
            payload.get("message")
            or payload.get("reason")
            or f"World {world or ''} became unhealthy".strip()
        )
        level, source = "error", "world"
    elif ev_type == "parallelism_degraded":
        reason = payload.get("reason") or "resource_limited"
        eff = payload.get("effective_parallelism")
        msg = f"Parallelism degraded ({reason})" + (
            f" -> {eff}" if eff is not None else ""
        )
        level, source = "warn", "system"
    elif ev_type == "scenario_started":
        msg = f"Started trial {trial_key or ''}".strip()
        level, source = "info", "world"
    elif ev_type == "scenario_retried":
        msg = f"Retried trial {trial_key or ''}".strip()
        level, source = "warn", "world"
    elif ev_type == "terminal":
        reason = str(payload.get("reason") or payload.get("status") or stage_key)
        msg = str(payload.get("message") or f"Terminal: {reason}")
        level = "error" if stage_key == "failed" or job_failed else "info"
        source = "system"
    else:
        msg = str(payload.get("message") or f"{ev_type}")
        level = _normalize_level(payload.get("level"), msg)
        source = _normalize_source(payload.get("source"), "system")
    return _EventLine(
        message=msg,
        level=level,
        source=source,
        detail=detail,
        world=str(world) if world else None,
        trial_key=str(trial_key) if trial_key else None,
        turn_index=turn_index,
    )


def _event_stage_key(event: HostedHarnessEvent) -> str:
    return str(event.stage or "running").strip().lower() or "running"


def _events_to_steps(
    events: Sequence[HostedHarnessEvent],
    *,
    origin: datetime | None,
    job_live: bool,
    job_failed: bool,
) -> list[dict[str, Any]]:
    """Build real stage-backed steps from persisted ``HostedHarnessEvent`` rows."""
    if not events:
        return []
    stage_order: list[str] = []
    stage_buckets: dict[str, dict[str, Any]] = {}

    for idx, event in enumerate(events):
        stage_key = _event_stage_key(event)
        if stage_key not in stage_buckets:
            stage_order.append(stage_key)
            stage_buckets[stage_key] = {
                "stage": stage_key,
                "first_dt": event.emitted_at,
                "last_dt": event.emitted_at,
                "entries": [],
            }
        bucket = stage_buckets[stage_key]
        if event.emitted_at is not None:
            if bucket["first_dt"] is None or event.emitted_at < bucket["first_dt"]:
                bucket["first_dt"] = event.emitted_at
            if bucket["last_dt"] is None or event.emitted_at > bucket["last_dt"]:
                bucket["last_dt"] = event.emitted_at

        line = _event_line(event, stage_key=stage_key, job_failed=job_failed)
        if line is None:
            continue
        ts, ts_ms = _format_ts(event.emitted_at, origin)
        bucket["entries"].append(
            _make_entry(
                entry_id=f"ev-{event.sequence or idx + 1}",
                message=line.message,
                level=line.level,
                source=line.source,
                ts=ts,
                ts_ms=ts_ms,
                world=line.world,
                trial_key=line.trial_key,
                turn_index=line.turn_index,
                detail=line.detail,
                abs_dt=event.emitted_at,
            )
        )

    steps: list[dict[str, Any]] = []
    for idx, stage_key in enumerate(stage_order):
        bucket = stage_buckets[stage_key]
        first_dt = bucket["first_dt"]
        next_first_dt = (
            stage_buckets[stage_order[idx + 1]]["first_dt"]
            if idx + 1 < len(stage_order)
            else bucket["last_dt"]
        )
        duration_ms = _duration_ms_between(first_dt, next_first_dt)
        start_ms = (
            _duration_ms_between(origin, first_dt) if origin and first_dt else None
        )
        is_last = idx == len(stage_order) - 1
        if is_last and job_live:
            step_status = "running"
        elif is_last and job_failed:
            step_status = "failed"
        elif (
            any(e["level"] == "error" for e in bucket["entries"])
            and stage_key == "failed"
        ):
            step_status = "failed"
        else:
            step_status = "done"
        steps.append(
            {
                "id": _slug_id(stage_key, f"stage-{idx + 1}"),
                "name": _STAGE_TITLES.get(
                    stage_key, stage_key.replace("_", " ").title()
                ),
                "status": step_status,
                "start_ms": start_ms,
                "duration_ms": duration_ms,
                "entries": bucket["entries"],
            }
        )
    return steps


def _referenced_trial_keys(steps: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return the distinct non-empty ``trial_key`` values present in *steps*."""
    return {
        str(entry["trial_key"])
        for step in steps
        for entry in (step.get("entries") or ())
        if entry.get("trial_key")
    }


def _parse_uuid_keys(keys: Iterable[str]) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    for raw in keys:
        try:
            parsed.append(uuid.UUID(str(raw)))
        except (ValueError, TypeError, AttributeError):
            continue
    return parsed


def _job_trial_metadata(
    job: HostedHarnessJob,
    *,
    trial_keys: Collection[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map unambiguous trial keys (execution_key, call_execution_id, and single-trial
    scenario_key) to ``{call_execution_id, title}`` using narrow ``.values(...)``
    projections scoped strictly to *trial_keys* when supplied."""
    if trial_keys is not None and not trial_keys:
        return {}

    key_list = (
        sorted({str(k) for k in trial_keys if k}) if trial_keys is not None else None
    )
    uuid_keys = _parse_uuid_keys(key_list) if key_list is not None else []

    lookup: dict[str, dict[str, str]] = {}
    scenario_infos: dict[str, list[dict[str, str]]] = {}

    exec_qs = HostedHarnessExecution.no_workspace_objects.filter(job=job)
    if key_list is not None:
        exec_filter = Q(execution_key__in=key_list) | Q(
            source_scenario__scenario_key__in=key_list
        )
        if uuid_keys:
            exec_filter |= Q(call_execution_id__in=uuid_keys)
        exec_qs = exec_qs.filter(exec_filter)

    executions = exec_qs.values(
        "execution_key",
        "call_execution_id",
        "source_scenario__name",
        "source_scenario__scenario_key",
        "call_execution__scenario__name",
    )
    for exec_row in executions:
        call_id_raw: object = exec_row.get("call_execution_id")
        if call_id_raw is None:
            continue
        call_id = str(call_id_raw)
        execution_key = str(exec_row.get("execution_key") or "")
        source_scen_name = str(exec_row.get("source_scenario__name") or "")
        source_scen_key = str(exec_row.get("source_scenario__scenario_key") or "")
        call_scen_name = str(exec_row.get("call_execution__scenario__name") or "")
        title = str(
            source_scen_name
            or call_scen_name
            or source_scen_key
            or execution_key
            or f"Trial {call_id[:8]}"
        )
        info = {"call_execution_id": call_id, "title": title}
        if execution_key:
            lookup[execution_key] = info
        lookup[call_id] = info
        if source_scen_key:
            scenario_infos.setdefault(source_scen_key, []).append(info)

    # Only map bare scenario_key when the job has a single trial for that scenario;
    # otherwise sibling trials share the same scenario_key and must resolve by execution_key.
    for scen_key, infos in scenario_infos.items():
        if len(infos) == 1:
            lookup.setdefault(scen_key, infos[0])

    reg_qs = HostedHarnessScenario.no_workspace_objects.filter(
        job=job, call_execution__isnull=False
    )
    if key_list is not None:
        reg_filter = Q(scenario_key__in=key_list)
        if uuid_keys:
            reg_filter |= Q(call_execution_id__in=uuid_keys)
        reg_qs = reg_qs.filter(reg_filter)

    registrations = reg_qs.values(
        "call_execution_id",
        "name",
        "scenario_key",
        "scenario__name",
    )
    for reg_row in registrations:
        reg_call_id_raw: object = reg_row.get("call_execution_id")
        if reg_call_id_raw is None:
            continue
        reg_call_id = str(reg_call_id_raw)
        reg_name = str(reg_row.get("name") or "")
        scen_name = str(reg_row.get("scenario__name") or "")
        scen_key = str(reg_row.get("scenario_key") or "")
        title = str(reg_name or scen_name or scen_key or f"Trial {reg_call_id[:8]}")
        info = {"call_execution_id": reg_call_id, "title": title}
        if scen_key and len(scenario_infos.get(scen_key, ())) <= 1:
            lookup.setdefault(scen_key, info)
        lookup.setdefault(reg_call_id, info)

    return lookup


def _collect_trial_spans(
    steps: Sequence[Mapping[str, Any]],
    *,
    trial_metadata: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    meta_map = trial_metadata or {}
    spans: dict[str, dict[str, Any]] = {}
    for step in steps:
        for entry in step.get("entries") or []:
            key = entry.get("trial_key")
            if not key:
                continue
            raw_ts_ms = entry.get("ts_ms")
            ts_ms = int(raw_ts_ms) if raw_ts_ms is not None else None
            current = spans.get(key)
            if current is None:
                info = meta_map.get(key) or {}
                spans[key] = {
                    "start_ms": ts_ms,
                    "end_ms": ts_ms,
                    "world": entry.get("world"),
                    "err_turn": (
                        entry.get("turn_index")
                        if entry.get("level") == "error"
                        else None
                    ),
                    "call_execution_id": info.get("call_execution_id"),
                    "title": info.get("title"),
                }
            else:
                if ts_ms is not None:
                    current["start_ms"] = (
                        ts_ms
                        if current["start_ms"] is None
                        else min(current["start_ms"], ts_ms)
                    )
                    current["end_ms"] = (
                        ts_ms
                        if current["end_ms"] is None
                        else max(current["end_ms"], ts_ms)
                    )
                if not current.get("world") and entry.get("world"):
                    current["world"] = entry["world"]
                if (
                    current.get("err_turn") is None
                    and entry.get("level") == "error"
                    and entry.get("turn_index") is not None
                ):
                    current["err_turn"] = entry["turn_index"]
    return spans


_CUSTOMER_USER_PROCESS_BASENAME_RE = re.compile(
    r"^(?:agent(?:[-_](?:server|worker|app|stdout|stderr|main|runtime))?|"
    r"user[-_]?agent|app|server)\.log(?:\.\d+)?$",
    re.IGNORECASE,
)
_PLATFORM_PROCESS_BASENAME_PREFIXES = (
    "world-db",
    "tool-proxy",
    "mcp-toolbox",
    "agent-learning",
    "agent-report",
    "alk",
    "harness",
    "authoring",
    "entrypoint",
    "postgres",
    "redis",
    "mock",
    "seed",
    "sidecar",
)


def _is_customer_user_process_step(step: Mapping[str, Any]) -> bool:
    """D2 strict allowlist: keep only known user-agent process streams for non-staff viewers.

    Harness authoring paths, ALK logs (``agent-learning-*``, ``agent-report-*``),
    unknown world logs (e.g. ``/work/worlds/w1/logs/runner.log``), and platform-owned
    processes (``world-db``, ``tool-proxy``, ``mcp-toolbox``, etc.) are all dropped.
    """
    source_path = str(step.get("_source_path") or "").strip()
    if not source_path:
        return False
    if source_path.startswith("/work/authoring/"):
        return False
    basename = source_path.rsplit("/", 1)[-1].lower()
    if any(
        basename.startswith(prefix) for prefix in _PLATFORM_PROCESS_BASENAME_PREFIXES
    ):
        return False
    return bool(_CUSTOMER_USER_PROCESS_BASENAME_RE.match(basename))


def _strip_internal_step_fields(step: Mapping[str, Any]) -> dict[str, Any]:
    if "_source_path" not in step:
        return dict(step)
    return {k: v for k, v in step.items() if k != "_source_path"}


def _sanitize_customer_log_step(
    step: Mapping[str, Any], *, attempt_id: Any = None
) -> dict[str, Any]:
    from simulate.services.harness_failure_attribution import sanitize_public_text

    cleaned_entries = []
    for entry in step.get("entries") or []:
        if not isinstance(entry, Mapping):
            continue
        item = dict(entry)
        if isinstance(item.get("message"), str):
            item["message"] = sanitize_public_text(
                item["message"], attempt_id=attempt_id
            )
        if isinstance(item.get("detail"), str):
            item["detail"] = sanitize_public_text(item["detail"], attempt_id=attempt_id)
        cleaned_entries.append(item)
    return {**_strip_internal_step_fields(step), "entries": cleaned_entries}


def _build_raw_job_steps(
    job: HostedHarnessJob,
    diagnostics: Mapping[str, Any] | None,
    events: Sequence[HostedHarnessEvent],
    *,
    origin: datetime | None,
    finished_at: datetime | None,
    diagnostics_object_key: str | None = None,
    diagnostics_sha256: str | None = None,
    audience: str = "customer",
    attempt: HostedHarnessAttempt | None = None,
) -> list[dict[str, Any]]:
    """Build honest steps for a ``HostedHarnessJob`` without fabricating boundaries."""
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_failure,
    )

    customer_view = attribution_enabled() and audience != "staff"
    attempt_id = attempt.id if attempt is not None else None
    job_live = job.state in _ACTIVE_JOB_STATES
    job_failed = job.state == HostedHarnessJob.State.FAILED
    default_step_status = (
        "running" if job_live else ("failed" if job_failed else "done")
    )

    steps = _events_to_steps(
        events, origin=origin, job_live=job_live, job_failed=job_failed
    )
    if customer_view:
        steps = [
            _sanitize_customer_log_step(step, attempt_id=attempt_id) for step in steps
        ]

    entry_steps, has_explicit_markers, proc_steps = _parsed_diagnostics_steps(
        diagnostics,
        object_key=diagnostics_object_key,
        sha256=diagnostics_sha256,
        origin=origin,
        default_status=default_step_status,
    )
    if customer_view:
        # D2: customers see only allowlisted user-agent process streams; harness
        # entrypoint logs, ALK logs, and platform-owned process logs are dropped.
        entry_steps = []
        has_explicit_markers = False
        proc_steps = [
            _sanitize_customer_log_step(step, attempt_id=attempt_id)
            for step in proc_steps
            if _is_customer_user_process_step(step)
        ]
    else:
        proc_steps = [_strip_internal_step_fields(step) for step in proc_steps]

    if steps:
        # Merge S3 log steps onto real event-backed stage steps.
        if has_explicit_markers:
            steps.extend(entry_steps)
        elif entry_steps:
            # Attach unstructured entrypoint lines as one honest raw step.
            raw_step = entry_steps[0]
            if raw_step["duration_ms"] is None:
                raw_step["duration_ms"] = _duration_ms_between(origin, finished_at)
            steps.append(raw_step)
        steps.extend(proc_steps)
    elif has_explicit_markers or proc_steps:
        steps.extend(entry_steps)
        steps.extend(proc_steps)
    elif entry_steps:
        # Unstructured raw log only: keep single honest "Raw sandbox log" step.
        raw_step = entry_steps[0]
        if raw_step["duration_ms"] is None:
            raw_step["duration_ms"] = _duration_ms_between(origin, finished_at)
        steps.append(raw_step)
    elif job.stage_outputs:
        # Synthesize honest steps ONLY from real recorded stage_outputs rows.
        for idx, item in enumerate(job.stage_outputs or []):
            if not isinstance(item, Mapping):
                continue
            stage_key = str(item.get("stage") or f"stage_{idx + 1}").strip().lower()
            summary_text = str(
                item.get("summary")
                or item.get("message")
                or f"Completed {_STAGE_TITLES.get(stage_key, stage_key)}"
            )
            at_dt = _parse_dt(item.get("updated_at") or item.get("completed_at"))
            ts, ts_ms = _format_ts(at_dt, origin)
            steps.append(
                _phase_step(
                    step_id=_slug_id(stage_key, f"stage-{idx + 1}"),
                    name=_STAGE_TITLES.get(
                        stage_key, stage_key.replace("_", " ").title()
                    ),
                    status="done",
                    start_ms=ts_ms if at_dt else None,
                    duration_ms=None,
                    entries=[
                        _make_entry(
                            entry_id=f"so-{idx + 1}",
                            message=summary_text,
                            level="info",
                            source="system",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=at_dt,
                        )
                    ],
                )
            )

    if isinstance(job.failure, Mapping) and job.failure.get("message"):
        if customer_view:
            pub = public_failure(job, attempt=attempt)
            fail_msg = str((pub or {}).get("message") or "")
            fail_detail = str((pub or {}).get("code") or "") or None
        else:
            fail_msg = str(job.failure.get("message"))
            fail_detail = str(job.failure.get("code") or "") or None
        already_present = bool(fail_msg) and any(
            fail_msg in e.get("message", "")
            for s in steps
            for e in s.get("entries") or []
        )
        if fail_msg and not already_present:
            fail_stage = str(job.failure.get("stage") or "failed").strip().lower()
            ts, ts_ms = _format_ts(finished_at, origin)
            fail_entry = _make_entry(
                entry_id="job-failure",
                message=fail_msg,
                level="error",
                source="system",
                ts=ts,
                ts_ms=ts_ms,
                detail=fail_detail,
                abs_dt=finished_at,
            )
            if steps and steps[-1]["id"] == "raw":
                steps[-1]["entries"].append(fail_entry)
                steps[-1]["status"] = "failed"
            else:
                steps.append(
                    _phase_step(
                        step_id=_slug_id(fail_stage, "failure"),
                        name=_STAGE_TITLES.get(
                            fail_stage, fail_stage.replace("_", " ").title()
                        ),
                        status="failed",
                        start_ms=ts_ms if finished_at else None,
                        duration_ms=None,
                        entries=[fail_entry],
                    )
                )

    return steps


def build_job_sandbox_logs(
    job: HostedHarnessJob,
    *,
    scope: str | None = None,
    filters: SandboxLogFilters | None = None,
    audience: str = "customer",
) -> dict[str, Any]:
    """Build normalized sandbox logs for a ``HostedHarnessJob`` (build or run)."""
    from simulate.services.harness_failure_attribution import attribution_enabled

    customer_view = attribution_enabled() and audience != "staff"
    resolved_scope = scope or ("run" if job.environment_id is not None else "build")
    active_filters = filters or SandboxLogFilters()
    title = _job_title(job, resolved_scope)
    host = _host_from_job(job)

    attempts_qs = HostedHarnessAttempt.no_workspace_objects.filter(job=job)
    if active_filters.attempt is not None:
        attempt = attempts_qs.filter(attempt_number=active_filters.attempt).first()
    else:
        attempt = attempts_qs.order_by("-attempt_number").first()

    live = job.state in _ACTIVE_JOB_STATES
    if (
        attempt is None
        and not job.stage_outputs
        and not job.failure
        and job.state
        in {
            HostedHarnessJob.State.RECEIVED,
            HostedHarnessJob.State.QUEUED,
            HostedHarnessJob.State.WAITING_FOR_CAPACITY,
            HostedHarnessJob.State.ADMITTED,
        }
    ):
        return build_unavailable_sandbox_logs(
            scope=resolved_scope,
            title=title,
            reason="not_started",
            live=live,
            host=host,
        )

    sandbox_runtime = (
        attempt.sandbox_runtime
        if attempt is not None and isinstance(attempt.sandbox_runtime, Mapping)
        else {}
    )
    retention_ref = (
        (attempt.diagnostics_captured_at if attempt is not None else None)
        or _parse_dt(sandbox_runtime.get("ended_at"))
        or job.terminal_at
        or (attempt.created_at if attempt is not None else None)
        or job.created_at
    )
    if not live and _is_expired(retention_ref):
        return build_unavailable_sandbox_logs(
            scope=resolved_scope,
            title=title,
            reason="expired",
            sandbox_id=(
                "" if customer_view else str(getattr(attempt, "provider_ref", "") or "")
            ),
            live=False,
            host=host,
            kept_days=DEFAULT_KEPT_DAYS,
        )

    events, events_clipped = _load_attempt_events(attempt, filters=active_filters)
    scrub_ctx = resolve_job_read_scrub_context(
        job,
        attempt_id=attempt.id if attempt is not None else None,
        has_attempt=attempt is not None,
    )
    diag_key = attempt.diagnostics_object_key if attempt is not None else None
    diag_sha = attempt.diagnostics_sha256 if attempt is not None else None
    diagnostics = (
        _load_cached_diagnostics(diag_key, diag_sha, scrub_ctx=scrub_ctx)
        if diag_key
        else None
    )
    cache_diag_key = (
        None
        if (scrub_ctx.secret_values or scrub_ctx.held_values_unavailable)
        else diag_key
    )

    started_at = (
        _parse_dt(sandbox_runtime.get("started_at"))
        or (attempt.created_at if attempt is not None else None)
        or job.created_at
    )
    finished_at = (
        _parse_dt(sandbox_runtime.get("ended_at"))
        or job.terminal_at
        or (
            attempt.diagnostics_captured_at
            if attempt is not None and attempt.diagnostics_final
            else None
        )
    )
    cleaned_at = attempt.cleanup_verified_at if attempt is not None else None

    raw_steps = _build_raw_job_steps(
        job,
        diagnostics,
        events,
        origin=started_at,
        finished_at=finished_at,
        diagnostics_object_key=cache_diag_key,
        diagnostics_sha256=diag_sha,
        audience=audience,
        attempt=attempt,
    )

    if not raw_steps and scrub_ctx.held_values_unavailable and diagnostics is not None:
        raw_steps = [
            _phase_step(
                step_id="raw",
                name="Raw sandbox log",
                status="done",
                start_ms=None,
                duration_ms=_duration_ms_between(started_at, finished_at),
                entries=[
                    _make_entry(
                        entry_id="withheld-1",
                        message=HELD_SECRETS_WITHHELD_MARKER,
                        level="info",
                        source="system",
                    )
                ],
            )
        ]

    if not raw_steps:
        reason = "not_started" if attempt is None else "diagnostics_unavailable"
        return build_unavailable_sandbox_logs(
            scope=resolved_scope,
            title=title,
            reason=reason,
            sandbox_id=(
                "" if customer_view else str(getattr(attempt, "provider_ref", "") or "")
            ),
            live=live,
            host=host,
        )

    raw_steps = scrub_sandbox_log_steps(raw_steps, scrub_ctx)
    trial_metadata = _job_trial_metadata(
        job, trial_keys=_referenced_trial_keys(raw_steps)
    )
    trial_spans = _collect_trial_spans(raw_steps, trial_metadata=trial_metadata)
    finalized = finalize_steps(
        raw_steps,
        started_at=started_at,
        finished_at=finished_at,
        filters=active_filters,
        window_clipped=events_clipped,
    )

    exit_code = (diagnostics or {}).get("exit_code")
    if exit_code is not None:
        try:
            exit_code = int(exit_code)
        except (TypeError, ValueError):
            exit_code = None

    stopped = job.state == HostedHarnessJob.State.CANCELED
    failed = job.state == HostedHarnessJob.State.FAILED or (
        exit_code is not None and exit_code != 0
    )
    has_warning = any(s["status"] == "warning" for s in finalized["steps"])
    outcome, status_line = _outcome_and_status_line(
        live=live,
        stopped=stopped,
        failed=failed,
        has_warning=has_warning,
        exit_code=exit_code,
    )
    cpu, memory_gb, disk_gb = _runtime_resources(job)
    sandbox_id = (
        ""
        if customer_view
        else str(
            (diagnostics or {}).get("sandbox_id")
            or (attempt.provider_ref if attempt is not None else "")
            or ""
        )
    )

    return _envelope(
        scope=resolved_scope,
        title=title,
        available=True,
        sandbox_id=sandbox_id,
        live=live,
        outcome=outcome,
        status_line=status_line,
        exit_code=exit_code,
        cpu=cpu,
        memory_gb=memory_gb,
        disk_gb=disk_gb,
        started_at=started_at,
        finished_at=finished_at,
        cleaned_at=cleaned_at,
        host=host,
        trial_spans=trial_spans,
        finalized=finalized,
    )


def resolve_call_job(call: CallExecution) -> HostedHarnessJob | None:
    """Resolve the ``HostedHarnessJob`` backing a ``CallExecution``, if any."""
    try:
        job = call.test_execution.hosted_harness_job
        if job is not None:
            return job
    except ObjectDoesNotExist:
        pass
    try:
        execution = call.hosted_harness_execution
        if execution is not None and execution.job is not None:
            return execution.job
    except ObjectDoesNotExist:
        pass
    try:
        registration = call.hosted_registration
        if registration is not None and registration.job is not None:
            return registration.job
    except ObjectDoesNotExist:
        pass
    return None


def _trial_identity(
    call: CallExecution, hh_exec: HostedHarnessExecution | None = None
) -> tuple[str | None, str | None, str]:
    """``(execution_key, scenario_key, title)`` for a trial; pass ``hh_exec`` when it is already loaded."""
    execution_key: str | None = None
    scenario_key: str | None = None
    try:
        if hh_exec is None:
            hh_exec = call.hosted_harness_execution
        if hh_exec is not None:
            execution_key = hh_exec.execution_key
            if hh_exec.source_scenario is not None:
                scenario_key = hh_exec.source_scenario.scenario_key
    except ObjectDoesNotExist:
        pass
    if scenario_key is None:
        try:
            reg = call.hosted_registration
            if reg is not None:
                scenario_key = reg.scenario_key
        except ObjectDoesNotExist:
            pass
    if scenario_key is None and isinstance(call.call_metadata, Mapping):
        raw_key = call.call_metadata.get("scenario_key") or (
            (call.call_metadata.get("hosted_harness_receipt") or {}).get("scenario_key")
            if isinstance(call.call_metadata.get("hosted_harness_receipt"), Mapping)
            else None
        )
        if raw_key:
            scenario_key = str(raw_key)
    title = str(
        execution_key
        or scenario_key
        or getattr(call.scenario, "name", "")
        or f"Trial {str(call.id)[:8]}"
    )
    return execution_key, scenario_key, title


def _agent_turn_windows(
    call: CallExecution,
) -> list[tuple[int, int | None, int | None, datetime | None, datetime | None]]:
    """Return 0-based agent turn windows ``(turn_idx, start_ms, end_ms, abs_start, abs_end)``.

    Only returns windows with unambiguous boundaries so timestamp correlation never
    guesses or attaches an error to the wrong turn.
    """
    call_start = _parse_dt(call.started_at)
    transcripts = list(
        CallTranscript.no_workspace_objects.filter(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
        ).order_by("start_time_ms", "created_at")
    )
    if transcripts:
        windows: list[
            tuple[int, int | None, int | None, datetime | None, datetime | None]
        ] = []
        for idx, row in enumerate(transcripts):
            start_ms = int(row.start_time_ms or 0)
            end_ms = int(row.end_time_ms or 0)
            if end_ms > start_ms or (end_ms == start_ms and start_ms > 0):
                abs_start = (
                    call_start + timedelta(milliseconds=start_ms)
                    if call_start is not None
                    else None
                )
                abs_end = (
                    call_start + timedelta(milliseconds=end_ms)
                    if call_start is not None
                    else None
                )
                windows.append((idx, start_ms, end_ms, abs_start, abs_end))
        return windows

    chat_messages = list(
        ChatMessageModel.no_workspace_objects.filter(
            call_execution=call,
            role=ChatMessageModel.RoleChoices.ASSISTANT,
        ).order_by(*ChatMessageModel.TRANSCRIPT_ORDER)
    )
    windows = []
    for idx, msg in enumerate(chat_messages):
        if msg.latency_ms is not None and msg.latency_ms > 0 and msg.created_at:
            abs_end = _parse_dt(msg.created_at)
            if abs_end is not None:
                abs_start = abs_end - timedelta(milliseconds=int(msg.latency_ms))
                msg_start_ms: int | None = _duration_ms_between(call_start, abs_start)
                msg_end_ms: int | None = _duration_ms_between(call_start, abs_end)
                windows.append((idx, msg_start_ms, msg_end_ms, abs_start, abs_end))
    return windows


def _correlate_turn_error_markers(
    raw_steps: Sequence[Mapping[str, Any]],
    call: CallExecution,
) -> dict[str, str]:
    """Map 0-based agent turn index -> first error entry id using strict matching only.

    Matches ONLY when an error entry carries an explicit ``turn_index`` OR an
    unambiguous timestamp falling strictly inside one unique agent turn's window.
    """
    windows = _agent_turn_windows(call)
    call_start = _parse_dt(call.started_at)
    markers: dict[str, str] = {}

    for step in raw_steps:
        for entry in step.get("entries") or []:
            if entry.get("level") != "error":
                continue
            explicit_turn = entry.get("turn_index")
            if (
                isinstance(explicit_turn, int)
                and not isinstance(explicit_turn, bool)
                and explicit_turn >= 0
            ):
                markers.setdefault(str(explicit_turn), str(entry["id"]))
                continue

            abs_dt = entry.get("_abs_dt")
            if not isinstance(abs_dt, datetime) or not windows:
                continue

            rel_ms = (
                int(round((abs_dt - call_start).total_seconds() * 1000))
                if call_start is not None
                else None
            )
            matched_turns: list[int] = []
            for turn_idx, start_ms, end_ms, abs_start, abs_end in windows:
                if abs_start is not None and abs_end is not None:
                    if abs_start <= abs_dt <= abs_end:
                        matched_turns.append(turn_idx)
                elif (
                    rel_ms is not None
                    and start_ms is not None
                    and end_ms is not None
                    and start_ms <= rel_ms <= end_ms
                ):
                    matched_turns.append(turn_idx)

            if len(matched_turns) == 1:
                turn_idx = matched_turns[0]
                entry["turn_index"] = turn_idx
                markers.setdefault(str(turn_idx), str(entry["id"]))

    return markers


def _call_log_level(entry: CallLogEntry) -> str:
    if entry.severity_text:
        return _normalize_level(entry.severity_text, entry.body)
    if entry.level >= 50:
        return "error"
    if entry.level >= 40:
        return "warn"
    if entry.level <= 20:
        return "debug"
    return "info"


_LIVE_CALL_STATUSES = frozenset(
    {
        CallExecution.CallStatus.PENDING,
        CallExecution.CallStatus.REGISTERED,
        CallExecution.CallStatus.ONGOING,
        CallExecution.CallStatus.ANALYZING,
    }
)


def _trial_match_keys(
    execution_key: str | None,
    scenario_key: str | None,
    call_id: Any,
    *,
    scenario_is_unique: bool,
) -> set[str]:
    """Keys that tie a log line to one trial.

    A bare ``scenario_key`` counts only when the job has one trial of that scenario, so sibling
    trials never take each other's lines.
    """
    return {
        k
        for k in (
            execution_key,
            scenario_key if scenario_is_unique else None,
            str(call_id),
        )
        if k
    }


def _trial_retention_ref(
    call: CallExecution,
    attempt: HostedHarnessAttempt | None,
    job: HostedHarnessJob | None,
) -> datetime | None:
    """The time a trial's logs age from: the diagnostics capture, else the call's end, else earlier marks."""
    sandbox_runtime = (
        attempt.sandbox_runtime
        if attempt is not None and isinstance(attempt.sandbox_runtime, Mapping)
        else {}
    )
    return (
        (attempt.diagnostics_captured_at if attempt is not None else None)
        or _parse_dt(call.ended_at)
        or _parse_dt(call.completed_at)
        or _parse_dt(sandbox_runtime.get("ended_at"))
        or (job.terminal_at if job is not None else None)
        or _parse_dt(call.started_at)
        or _parse_dt(getattr(call, "created_at", None))
        or (job.created_at if job is not None else None)
    )


def _trial_logs_expired(
    call: CallExecution,
    attempt: HostedHarnessAttempt | None,
    job: HostedHarnessJob | None,
) -> bool:
    """Whether the reader would answer ``expired`` for this trial; a live trial never expires."""
    if call.status in _LIVE_CALL_STATUSES:
        return False
    return _is_expired(_trial_retention_ref(call, attempt, job))


def _trial_key_regex(match_keys: Iterable[str]) -> re.Pattern[str] | None:
    escaped = sorted((re.escape(k) for k in match_keys if k), key=len, reverse=True)
    if not escaped:
        return None
    return re.compile(
        r"(?<![A-Za-z0-9_-])(?:" + "|".join(escaped) + r")(?![A-Za-z0-9_-])"
    )


def build_trial_sandbox_logs(
    call: CallExecution,
    *,
    filters: SandboxLogFilters | None = None,
) -> dict[str, Any]:
    """Build trial-scoped sandbox logs and ``turn_error_markers`` for a ``CallExecution``."""
    active_filters = filters or SandboxLogFilters()
    job = resolve_call_job(call)
    execution_key, scenario_key, title = _trial_identity(call)
    host = _host_from_job(job) if job is not None else None
    if host is None:
        host = resolve_execution_host(getattr(call, "test_execution", None))

    call_start = _parse_dt(call.started_at)
    call_end = _parse_dt(call.ended_at) or _parse_dt(call.completed_at)
    live = call.status in _LIVE_CALL_STATUSES
    attempt: HostedHarnessAttempt | None = None
    sandbox_runtime: Mapping[str, Any] = {}
    if job is not None:
        attempts_qs = HostedHarnessAttempt.no_workspace_objects.filter(job=job)
        attempt = (
            attempts_qs.filter(attempt_number=active_filters.attempt).first()
            if active_filters.attempt is not None
            else attempts_qs.order_by("-attempt_number").first()
        )
        if attempt is not None and isinstance(attempt.sandbox_runtime, Mapping):
            sandbox_runtime = attempt.sandbox_runtime

    if _trial_logs_expired(call, attempt, job):
        return build_unavailable_sandbox_logs(
            scope="trial",
            title=title,
            reason="expired",
            sandbox_id=str(getattr(attempt, "provider_ref", "") or ""),
            live=False,
            host=host,
            kept_days=DEFAULT_KEPT_DAYS,
        )

    # Match bare scenario_key ONLY when this job has at most one trial for that scenario;
    # with multiple trials of the same scenario, require execution_key or call.id so
    # sibling trials never cross-contaminate each other's log lines or turn markers.
    scenario_is_unique = True
    if job is not None and scenario_key:
        sibling_count = HostedHarnessExecution.no_workspace_objects.filter(
            job=job, source_scenario__scenario_key=scenario_key
        ).count()
        scenario_is_unique = sibling_count <= 1
    match_keys = _trial_match_keys(
        execution_key, scenario_key, call.id, scenario_is_unique=scenario_is_unique
    )
    key_pattern = _trial_key_regex(match_keys)

    raw_steps: list[dict[str, Any]] = []
    sandbox_id = ""
    cleaned_at: datetime | None = None
    exit_code: int | None = None
    job_origin: datetime | None = call_start
    events_clipped = False

    scrub_ctx = resolve_job_read_scrub_context(
        job,
        attempt_id=attempt.id if attempt is not None else None,
        has_attempt=attempt is not None,
    )

    if job is not None:
        events, events_clipped = _load_attempt_events(
            attempt, filters=active_filters, trial_scoped=True
        )
        diag_key = attempt.diagnostics_object_key if attempt is not None else None
        diag_sha = attempt.diagnostics_sha256 if attempt is not None else None
        diagnostics = (
            _load_cached_diagnostics(diag_key, diag_sha, scrub_ctx=scrub_ctx)
            if diag_key
            else None
        )
        cache_diag_key = (
            None
            if (scrub_ctx.secret_values or scrub_ctx.held_values_unavailable)
            else diag_key
        )
        job_origin = (
            _parse_dt(sandbox_runtime.get("started_at"))
            or (attempt.created_at if attempt is not None else None)
            or call_start
            or job.created_at
        )
        cleaned_at = attempt.cleanup_verified_at if attempt is not None else None
        sandbox_id = str(
            (diagnostics or {}).get("sandbox_id")
            or (attempt.provider_ref if attempt is not None else "")
            or ""
        )
        raw_exit = (diagnostics or {}).get("exit_code")
        if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
            exit_code = raw_exit

        job_steps = _build_raw_job_steps(
            job,
            diagnostics,
            events,
            origin=job_origin,
            finished_at=_parse_dt(sandbox_runtime.get("ended_at")) or job.terminal_at,
            diagnostics_object_key=cache_diag_key,
            diagnostics_sha256=diag_sha,
        )
        for step in job_steps:
            matched: list[dict[str, Any]] = []
            for entry in step.get("entries") or []:
                entry_trial = entry.get("trial_key")
                if entry_trial:
                    if entry_trial in match_keys:
                        matched.append(entry)
                    continue
                msg = str(entry.get("message") or "")
                if key_pattern is not None and key_pattern.search(msg):
                    matched.append(
                        {
                            **entry,
                            "trial_key": execution_key or scenario_key or str(call.id),
                        }
                    )
            if matched:
                raw_steps.append(
                    {
                        **step,
                        "entries": matched,
                        "start_ms": matched[0].get("ts_ms"),
                        "duration_ms": _entries_duration_ms(matched),
                    }
                )

    # Fold persisted CallLogEntry rows (e.g. Vapi/Retell structured call logs).
    call_logs = list(
        CallLogEntry.no_workspace_objects.filter(call_execution=call).order_by(
            "logged_at"
        )[:MAX_HOSTED_EVENTS]
    )
    if call_logs:
        if host is None and call_logs[0].provider:
            host = _resolve_host_from_parts(connector=str(call_logs[0].provider))
        origin = call_start or job_origin
        log_entries: list[dict[str, Any]] = []
        for idx, row in enumerate(call_logs):
            row_dt = _parse_dt(row.logged_at)
            ts, ts_ms = _format_ts(row_dt, origin)
            msg = row.body or row.category or f"{row.provider} log"
            source = "agent" if row.source == CallLogEntry.LogSource.AGENT else "system"
            turn_index = None
            if isinstance(row.attributes, Mapping):
                raw_turn = row.attributes.get("turn_index")
                if (
                    isinstance(raw_turn, int)
                    and not isinstance(raw_turn, bool)
                    and raw_turn >= 0
                ):
                    turn_index = raw_turn
            log_entries.append(
                _make_entry(
                    entry_id=f"cl-{idx + 1}",
                    message=msg,
                    level=_call_log_level(row),
                    source=source,
                    ts=ts,
                    ts_ms=ts_ms,
                    trial_key=execution_key or scenario_key,
                    turn_index=turn_index,
                    detail=row.category or None,
                    abs_dt=row_dt,
                )
            )
        raw_steps.append(
            _phase_step(
                step_id="call-logs",
                name="Call logs",
                status=(
                    "failed"
                    if call.status == CallExecution.CallStatus.FAILED
                    else "done"
                ),
                start_ms=log_entries[0].get("ts_ms"),
                duration_ms=_entries_duration_ms(log_entries)
                or _duration_ms_between(call_start, call_end),
                entries=log_entries,
            )
        )

    if call.error_message:
        err_text = str(call.error_message).strip()
        already = any(
            err_text in e.get("message", "")
            for s in raw_steps
            for e in s.get("entries") or []
        )
        if err_text and not already:
            ts, ts_ms = _format_ts(call_end, call_start or job_origin)
            err_entry = _make_entry(
                entry_id="call-error",
                message=err_text,
                level="error",
                source="agent",
                ts=ts,
                ts_ms=ts_ms,
                trial_key=execution_key or scenario_key,
                abs_dt=call_end,
            )
            if raw_steps:
                raw_steps[-1]["entries"].append(err_entry)
                raw_steps[-1]["status"] = "failed"
            else:
                raw_steps.append(
                    _phase_step(
                        step_id="raw",
                        name="Raw sandbox log",
                        status="failed",
                        start_ms=ts_ms if call_end else None,
                        duration_ms=_duration_ms_between(call_start, call_end),
                        entries=[err_entry],
                    )
                )

    if not raw_steps:
        return build_unavailable_sandbox_logs(
            scope="trial",
            title=title,
            reason="no_sandbox_logs" if job is None else "no_trial_logs",
            sandbox_id=sandbox_id,
            live=live,
            host=host,
        )

    raw_steps = scrub_sandbox_log_steps(raw_steps, scrub_ctx)
    turn_error_markers = _correlate_turn_error_markers(raw_steps, call)
    finalized = finalize_steps(
        raw_steps,
        started_at=call_start,
        finished_at=call_end,
        filters=active_filters,
        window_clipped=events_clipped,
    )

    all_entries = [e for s in raw_steps for e in s.get("entries") or []]
    trial_world = next((e["world"] for e in all_entries if e.get("world")), None)
    err_turn = min(int(k) for k in turn_error_markers) if turn_error_markers else None
    ts_values = [int(e["ts_ms"]) for e in all_entries if e.get("ts_ms") is not None]
    span_start_ms = min(ts_values) if ts_values else None
    span_end_ms = max(ts_values) if ts_values else None
    span = {
        "start_ms": span_start_ms,
        "end_ms": span_end_ms,
        "world": trial_world,
        "err_turn": err_turn,
        "call_execution_id": str(call.id),
        "title": title,
    }

    stopped = call.status == CallExecution.CallStatus.CANCELLED
    failed = call.status == CallExecution.CallStatus.FAILED
    has_warning = any(s["status"] == "warning" for s in finalized["steps"])
    outcome, status_line = _outcome_and_status_line(
        live=live,
        stopped=stopped,
        failed=failed,
        has_warning=has_warning,
        exit_code=exit_code,
    )
    cpu, memory_gb, disk_gb = _runtime_resources(job)

    return _envelope(
        scope="trial",
        title=title,
        available=True,
        sandbox_id=sandbox_id,
        live=live,
        outcome=outcome,
        status_line=status_line,
        exit_code=exit_code,
        cpu=cpu,
        memory_gb=memory_gb,
        disk_gb=disk_gb,
        started_at=call_start,
        finished_at=call_end,
        cleaned_at=cleaned_at,
        host=host,
        span=span,
        trial_spans={(execution_key or scenario_key or str(call.id)): span},
        turn_error_markers=turn_error_markers,
        finalized=finalized,
    )


@dataclass(frozen=True)
class TrialEventCounts:
    """How many harness-event lines ``build_trial_sandbox_logs`` shows for a trial, and how many are errors."""

    lines: int
    errors: int


def count_trial_event_lines(
    executions: Sequence[HostedHarnessExecution],
) -> dict[Any, TrialEventCounts]:
    """Count each trial's harness-event log lines the way ``build_trial_sandbox_logs`` builds them.

    For list pages: a fixed number of queries for any number of trials, and no diagnostics read. It uses
    the reader's own rules (latest attempt, ``_event_line``, ``_trial_match_keys``, the key regex for lines
    without a trial key, ``_trial_logs_expired``, and the call's error line), so the counts agree with the
    reader for event-backed lines. Lines that come only from the diagnostics bundle, ``job.failure`` or
    ``stage_outputs`` are not counted, so a count can only be lower than the reader's, never higher.
    Keyed by ``call_execution_id``; a trial with no lines, or with expired logs, is left out.
    """
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        sanitize_public_text,
    )

    if not executions:
        return {}
    job_ids = {ex.job_id for ex in executions}
    jobs = {
        job.id: job
        for job in HostedHarnessJob.no_workspace_objects.filter(id__in=job_ids)
    }
    latest: dict[Any, HostedHarnessAttempt] = {}
    for attempt in HostedHarnessAttempt.no_workspace_objects.filter(
        job_id__in=job_ids
    ).order_by("job_id", "-attempt_number"):
        latest.setdefault(attempt.job_id, attempt)
    scenario_counts: dict[tuple[Any, str], int] = {}
    for row in HostedHarnessExecution.no_workspace_objects.filter(
        job_id__in=job_ids, source_scenario__isnull=False
    ).values("job_id", "source_scenario__scenario_key"):
        key = (row["job_id"], row["source_scenario__scenario_key"])
        scenario_counts[key] = scenario_counts.get(key, 0) + 1

    customer_view = attribution_enabled()
    attempt_job = {attempt.id: attempt.job_id for attempt in latest.values()}
    lines_by_job: dict[Any, list[_EventLine]] = {}
    seen_per_attempt: dict[Any, int] = {}
    for event in HostedHarnessEvent.no_workspace_objects.filter(
        attempt_id__in=list(attempt_job), accepted=True
    ).order_by("attempt_id", "sequence"):
        seen = seen_per_attempt.get(event.attempt_id, 0)
        if seen >= MAX_HOSTED_EVENTS:
            continue
        seen_per_attempt[event.attempt_id] = seen + 1
        job_id = attempt_job[event.attempt_id]
        job = jobs.get(job_id)
        line = _event_line(
            event,
            stage_key=_event_stage_key(event),
            job_failed=job is not None and job.state == HostedHarnessJob.State.FAILED,
        )
        if line is None:
            continue
        message = redact_log_text(line.message).strip()
        if customer_view:
            message = sanitize_public_text(message, attempt_id=None)
        lines_by_job.setdefault(job_id, []).append(
            _EventLine(
                message=message,
                level=line.level,
                source=line.source,
                detail=None,
                world=line.world,
                trial_key=line.trial_key,
                turn_index=line.turn_index,
            )
        )

    counts: dict[Any, TrialEventCounts] = {}
    for ex in executions:
        call = ex.call_execution
        job = jobs.get(ex.job_id)
        latest_attempt = latest.get(ex.job_id)
        if _trial_logs_expired(call, latest_attempt, job):
            continue
        execution_key, scenario_key, _title = _trial_identity(call, ex)
        match_keys = _trial_match_keys(
            execution_key,
            scenario_key,
            call.id,
            scenario_is_unique=scenario_counts.get((ex.job_id, scenario_key or ""), 0)
            <= 1,
        )
        key_pattern = _trial_key_regex(match_keys)
        matched = [
            line
            for line in lines_by_job.get(ex.job_id, [])
            if (
                line.trial_key in match_keys
                if line.trial_key
                else (
                    key_pattern is not None
                    and key_pattern.search(line.message) is not None
                )
            )
        ]
        total = len(matched)
        errors = sum(1 for line in matched if line.level == "error")
        err_text = str(call.error_message or "").strip()
        if err_text and not any(err_text in line.message for line in matched):
            total += 1
            errors += 1
        if total:
            counts[ex.call_execution_id] = TrialEventCounts(lines=total, errors=errors)
    return counts


def _ephemeral_meta(container: Any) -> dict[str, Any]:
    if isinstance(container, Mapping):
        meta = container.get("_diagnostics")
        if isinstance(meta, Mapping):
            return dict(meta)
    return {}


def _strip_reading_sdk_noise(
    entries: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop internal Claude Agent SDK warning chatter that leaks into raw reading logs."""
    cleaned: list[dict[str, Any]] = []
    skip_warning_source = False
    for entry in entries:
        msg = str(entry.get("message") or "")
        stripped = msg.strip()
        if "CanUseToolShadowedWarning" in msg:
            skip_warning_source = True
            continue
        if skip_warning_source:
            skip_warning_source = False
            if stripped.startswith(("warnings.warn(", "warn(")):
                continue
        if stripped.startswith("[claude-code:unrecognized_model]"):
            continue
        cleaned.append(entry)
    return cleaned


def _display_reading_tool_name(raw_name: str) -> str:
    name = str(raw_name or "").strip()
    if name.startswith("loop:"):
        name = name[len("loop:") :]
    if ":mcp__" in name:
        prefix, _, rest = name.partition(":mcp__")
        rest = rest.rsplit("__", 1)[-1]
        return f"{prefix}:{rest}"
    if name.startswith("mcp__"):
        return name.rsplit("__", 1)[-1]
    return name


def _format_tool_counts(counts: Mapping[str, Any], *, max_items: int = 10) -> str:
    aggregated: dict[str, int] = {}
    for raw_name, raw_count in counts.items():
        if (
            isinstance(raw_count, bool)
            or not isinstance(raw_count, int)
            or raw_count <= 0
        ):
            continue
        label = _display_reading_tool_name(str(raw_name))
        if label:
            aggregated[label] = aggregated.get(label, 0) + raw_count
    if not aggregated:
        return ""
    ordered = sorted(aggregated.items(), key=lambda item: (-item[1], item[0]))
    shown = [f"{name} ×{count}" for name, count in ordered[:max_items]]
    if len(ordered) > max_items:
        shown.append(f"+{len(ordered) - max_items} more")
    return ", ".join(shown)


def _readiness_check_line(
    check: Mapping[str, Any], report: Mapping[str, Any]
) -> tuple[str, str]:
    """One log line (message, level) for a stored readiness check.

    Stored checks carry ``id``/``label``/``status`` (``passed``/``pass``,
    ``warn``/``warning``, ``failed``/``block``, or ``skipped``) and closed-set
    reason codes. A warning may also carry a ``detail`` sentence, which is
    printed. A failed check gets the same secret-safe reason the version check
    shows, so the row says what failed and what to do; passed, skipped, and
    warning checks are not errors.
    """
    from simulate.services.agent_version_steps import preflight_failure_message

    legacy_message = str(check.get("message") or "").strip()
    status = str(check.get("status") or "").strip().lower()
    passed = check.get("ok") is True or status in {"passed", "pass"}
    warned = not passed and status in {"warn", "warning"}
    if legacy_message:
        if passed or status == "skipped":
            return legacy_message, "info"
        if warned:
            return legacy_message, "warn"
        return legacy_message, "error"
    label = (
        str(check.get("label") or check.get("name") or "").strip()
        or str(check.get("id") or "").replace("_", " ").strip().capitalize()
        or "Readiness check"
    )
    if passed:
        return f"Check passed: {label}", "info"
    if status == "skipped":
        return f"Check skipped: {label}", "info"
    if warned:
        detail = str(check.get("detail") or "").strip()
        reason_code = str(check.get("reason_code") or "").strip()
        if detail:
            return f"Check warning: {label}. {detail}", "warn"
        if reason_code:
            readable = reason_code.replace("_", " ").strip()
            return f"Check warning: {label} ({readable})", "warn"
        return f"Check warning: {label}", "warn"
    # Report-wide ``error``/``missing`` describe the whole run, not this check:
    # drop them so the reason names this check's own problem.
    scoped = {k: v for k, v in report.items() if k not in ("error", "missing")}
    reason = preflight_failure_message(scoped, failed_check=check)
    return f"Check failed: {label}. {reason}", "error"


def _reading_diagnostic_entries(
    reading: Mapping[str, Any],
    *,
    ts: str,
    ts_ms: int | None,
    abs_dt: datetime | None,
) -> list[dict[str, Any]]:
    """Concise, secret-free call budget, token/spend, and tool summaries for reading logs."""
    from simulate.services.agent_version_steps import reading_call_counts

    counts = reading_call_counts(reading)
    calls = counts.get("calls")
    limit = counts.get("limit")

    raw_spend = reading.get("spend")
    spend: Mapping[str, Any] = raw_spend if isinstance(raw_spend, Mapping) else {}
    raw_stages = spend.get("stages")
    stages: list[Any] = raw_stages if isinstance(raw_stages, list) else []
    turns = 0
    tokens_in = 0
    tokens_cached = 0
    tokens_out = 0
    tools: dict[str, int] = {}
    refusals: dict[str, int] = {}
    for stage in stages:
        if not isinstance(stage, Mapping):
            continue
        for key, target in (
            ("turns", "turns"),
            ("tokens_in", "tokens_in"),
            ("tokens_cached", "tokens_cached"),
            ("tokens_out", "tokens_out"),
        ):
            val = stage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                if target == "turns":
                    turns += val
                elif target == "tokens_in":
                    tokens_in += val
                elif target == "tokens_cached":
                    tokens_cached += val
                elif target == "tokens_out":
                    tokens_out += val
        for src_key, bucket in (("tools", tools), ("refusals", refusals)):
            raw_map = stage.get(src_key)
            if isinstance(raw_map, Mapping):
                for t_name, t_count in raw_map.items():
                    if (
                        isinstance(t_count, int)
                        and not isinstance(t_count, bool)
                        and t_count > 0
                    ):
                        k = str(t_name)
                        bucket[k] = bucket.get(k, 0) + t_count

    metric_parts: list[str] = []
    if calls is not None and limit is not None:
        metric_parts.append(f"Model calls: {calls} / {limit}")
    elif calls is not None:
        metric_parts.append(f"Model calls: {calls}")
    if turns > 0:
        metric_parts.append(f"{turns} turn{'s' if turns != 1 else ''}")
    if tokens_in > 0 or tokens_out > 0:
        metric_parts.append(
            f"{tokens_in:,} in ({tokens_cached:,} cached) / {tokens_out:,} out tokens"
        )
    raw_usd = spend.get("total_usd")
    if (
        isinstance(raw_usd, (int, float))
        and not isinstance(raw_usd, bool)
        and raw_usd > 0
    ):
        metric_parts.append(f"${float(raw_usd):.2f}")

    entries: list[dict[str, Any]] = []
    if metric_parts:
        entries.append(
            _make_entry(
                entry_id="pf-reading-metrics",
                message=" · ".join(metric_parts),
                level="info",
                source="system",
                ts=ts,
                ts_ms=ts_ms,
                abs_dt=abs_dt,
            )
        )

    tools_summary = _format_tool_counts(tools)
    refusals_summary = _format_tool_counts(refusals)
    if tools_summary or refusals_summary:
        parts = []
        if tools_summary:
            parts.append(f"Tools: {tools_summary}")
        if refusals_summary:
            parts.append(f"Refusals: {refusals_summary}")
        entries.append(
            _make_entry(
                entry_id="pf-reading-tools",
                message=" · ".join(parts),
                level="warn" if refusals_summary else "info",
                source="system",
                ts=ts,
                ts_ms=ts_ms,
                abs_dt=abs_dt,
            )
        )
    return entries


def build_scan_sandbox_logs(
    scan: AgentScan,
    *,
    filters: SandboxLogFilters | None = None,
) -> dict[str, Any]:
    """Build normalized sandbox logs for an ``AgentScan``."""
    active_filters = filters or SandboxLogFilters()
    source = scan.source if isinstance(scan.source, Mapping) else {}
    title = str(
        source.get("repository") or source.get("kind") or f"Scan {str(scan.id)[:8]}"
    )
    host = _host_from_scan(scan)

    live = scan.status in {AgentScan.Status.PENDING, AgentScan.Status.RUNNING}
    meta = _ephemeral_meta(scan.report) or _ephemeral_meta(scan.failure)

    if scan.status == AgentScan.Status.PENDING and not meta and scan.started_at is None:
        return build_unavailable_sandbox_logs(
            scope="scan",
            title=title,
            reason="not_started",
            live=live,
            host=host,
        )

    retention_ref = (
        _parse_dt(meta.get("captured_at"))
        or _parse_dt(meta.get("finished_at"))
        or _parse_dt(scan.finished_at)
        or _parse_dt(scan.started_at)
        or _parse_dt(scan.created_at)
    )
    if not live and _is_expired(retention_ref):
        return build_unavailable_sandbox_logs(
            scope="scan",
            title=title,
            reason="expired",
            sandbox_id=str(meta.get("sandbox_id") or ""),
            live=False,
            host=host,
            kept_days=DEFAULT_KEPT_DAYS,
        )

    diag_key = str(meta.get("object_key") or "")
    diag_sha = str(meta.get("sha256") or "") or None
    diagnostics = _load_cached_diagnostics(diag_key, diag_sha) if diag_key else None

    scan_started_at = _parse_dt(scan.started_at) or _parse_dt(scan.created_at)
    sandbox_started_at = _parse_dt((diagnostics or {}).get("started_at")) or _parse_dt(
        meta.get("started_at")
    )
    started_at = min(
        (dt for dt in (scan_started_at, sandbox_started_at) if dt is not None),
        default=None,
    )
    finished_at = (
        _parse_dt((diagnostics or {}).get("finished_at"))
        or _parse_dt(meta.get("finished_at"))
        or _parse_dt(scan.finished_at)
    )
    cleaned_at = _parse_dt((diagnostics or {}).get("cleaned_at")) or _parse_dt(
        meta.get("cleaned_at")
    )
    sandbox_id = str(
        (diagnostics or {}).get("sandbox_id") or meta.get("sandbox_id") or ""
    )
    exit_code = (diagnostics or {}).get("exit_code")
    if exit_code is None:
        exit_code = meta.get("exit_code")

    failed = scan.status in {AgentScan.Status.FAILED, AgentScan.Status.ERROR}
    default_status = "running" if live else ("failed" if failed else "done")

    entry_steps, has_markers, _ = _parsed_diagnostics_steps(
        diagnostics,
        object_key=diag_key,
        sha256=diag_sha,
        origin=started_at,
        default_status=default_status,
    )

    raw_steps: list[dict[str, Any]] = []
    if has_markers:
        raw_steps.extend(entry_steps)
    else:
        # Honest phase records backed by real AgentScan columns + S3 log.
        if source:
            kind = str(source.get("kind") or "").strip()
            upload_id = str(source.get("archive_artifact_id") or "").strip()
            if upload_id or kind.lower() == "archive":
                # An upload has no commit, and its id means nothing to the reader.
                repo_desc, commit = "your upload", ""
            else:
                repository = str(source.get("repository") or "").strip()
                repo_desc = repository or kind or "source"
                commit = str(source.get("commit_sha") or "").strip()[:12]
            fetching_now = live and sandbox_started_at is None and not sandbox_id
            src_msg = (
                f"Fetching {repo_desc}"
                if fetching_now
                else f"Fetched {repo_desc}" + (f" ({commit})" if commit else "")
            )
            fetch_ts, fetch_ts_ms = _format_ts(started_at, started_at)
            raw_steps.append(
                _phase_step(
                    step_id="fetch-source",
                    name="Fetch source",
                    status="running" if fetching_now else "done",
                    start_ms=fetch_ts_ms,
                    duration_ms=_duration_ms_between(started_at, sandbox_started_at),
                    entries=[
                        _make_entry(
                            entry_id="scan-source",
                            message=src_msg,
                            level="info",
                            source="system",
                            ts=fetch_ts,
                            ts_ms=fetch_ts_ms,
                            abs_dt=started_at,
                        )
                    ],
                )
            )
        if (
            sandbox_started_at is not None
            or sandbox_id
            or (not source and started_at is not None)
        ):
            sandbox_dt = sandbox_started_at or started_at
            ts, ts_ms = _format_ts(sandbox_dt, started_at)
            raw_steps.append(
                _phase_step(
                    step_id="start-sandbox",
                    name="Start sandbox",
                    status="done" if not live or sandbox_id else "running",
                    start_ms=ts_ms,
                    entries=[
                        _make_entry(
                            entry_id="scan-start",
                            message=(
                                "Sandbox started"
                                if sandbox_id
                                else "Scan sandbox started"
                            ),
                            level="info",
                            source="system",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=sandbox_dt,
                        )
                    ],
                )
            )

        read_entries = (
            _strip_reading_sdk_noise(entry_steps[0]["entries"]) if entry_steps else []
        )
        report = scan.report if isinstance(scan.report, Mapping) else {}
        failure = scan.failure if isinstance(scan.failure, Mapping) else {}
        if failure.get("message"):
            ts, ts_ms = _format_ts(finished_at, started_at)
            read_entries.append(
                _make_entry(
                    entry_id="scan-failure",
                    message=str(failure["message"]),
                    level="error",
                    source="system",
                    ts=ts,
                    ts_ms=ts_ms,
                    detail=str(failure.get("code") or "") or None,
                    abs_dt=finished_at,
                )
            )
        elif scan.status == AgentScan.Status.FOUND:
            count = len(report.get("agents") or [])
            ts, ts_ms = _format_ts(finished_at, started_at)
            read_entries.append(
                _make_entry(
                    entry_id="scan-found",
                    message=f"Found {count} agent{'s' if count != 1 else ''}",
                    level="info",
                    source="system",
                    ts=ts,
                    ts_ms=ts_ms,
                    abs_dt=finished_at,
                )
            )
        elif scan.status == AgentScan.Status.NONE:
            ts, ts_ms = _format_ts(finished_at, started_at)
            read_entries.append(
                _make_entry(
                    entry_id="scan-none",
                    message="No agents detected in source",
                    level="warn",
                    source="system",
                    ts=ts,
                    ts_ms=ts_ms,
                    abs_dt=finished_at,
                )
            )
        elif scan.status == AgentScan.Status.ERROR:
            raw_err = report.get("error")
            err_obj: Mapping[str, Any] = raw_err if isinstance(raw_err, Mapping) else {}
            ts, ts_ms = _format_ts(finished_at, started_at)
            read_entries.append(
                _make_entry(
                    entry_id="scan-error",
                    message=str(err_obj.get("message") or "Scan reported an error"),
                    level="error",
                    source="system",
                    ts=ts,
                    ts_ms=ts_ms,
                    detail=str(err_obj.get("code") or "") or None,
                    abs_dt=finished_at,
                )
            )

        if read_entries or live:
            raw_steps.append(
                _phase_step(
                    step_id="read-code",
                    name="Read the code",
                    status=default_status,
                    start_ms=read_entries[0].get("ts_ms") if read_entries else None,
                    duration_ms=_duration_ms_between(
                        sandbox_started_at or started_at, finished_at
                    ),
                    entries=read_entries,
                )
            )

        if cleaned_at is not None and not live:
            ts, ts_ms = _format_ts(cleaned_at, started_at)
            raw_steps.append(
                _phase_step(
                    step_id="clean-up",
                    name="Clean up",
                    status="done",
                    start_ms=ts_ms,
                    entries=[
                        _make_entry(
                            entry_id="scan-cleanup",
                            message="Sandbox deleted",
                            level="info",
                            source="system",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=cleaned_at,
                        )
                    ],
                )
            )

    finalized = finalize_steps(
        raw_steps,
        started_at=started_at,
        finished_at=finished_at,
        filters=active_filters,
    )
    has_warning = any(s["status"] == "warning" for s in finalized["steps"])
    outcome, status_line = _outcome_and_status_line(
        live=live,
        stopped=False,
        failed=failed,
        has_warning=has_warning,
        exit_code=exit_code,
    )

    return _envelope(
        scope="scan",
        title=title,
        available=True,
        sandbox_id=sandbox_id,
        live=live,
        outcome=outcome,
        status_line=status_line,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        cleaned_at=cleaned_at,
        host=host,
        finalized=finalized,
    )


def build_version_preflight_sandbox_logs(
    version: AgentVersion,
    *,
    filters: SandboxLogFilters | None = None,
) -> dict[str, Any]:
    """Build normalized sandbox logs for an ``AgentVersion`` preflight/reading."""
    active_filters = filters or SandboxLogFilters()
    title = str(
        getattr(version, "version_name", "") or f"Version {str(version.id)[:8]}"
    )

    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=version)
        .select_related("agent_definition")
        .defer("credential_blob")
        .first()
    )
    definition = (
        runtime.agent_definition
        if runtime is not None
        else getattr(version, "agent_definition", None)
    )
    host = _host_from_runtime(runtime, definition)

    if runtime is None:
        return build_unavailable_sandbox_logs(
            scope="connect",
            title=title,
            reason="not_started",
            host=host,
        )

    report = (
        runtime.preflight_report
        if isinstance(runtime.preflight_report, Mapping)
        else {}
    )
    meta = _ephemeral_meta(report)
    Status = HarnessAgentVersionRuntime.PreflightStatus
    live = runtime.preflight_status == Status.PENDING
    stale_attempt = live and _from_an_earlier_attempt(meta, runtime.preflighted_at)
    if stale_attempt:
        meta = {}
    from simulate.services.harness_agent_versions import (
        SIMULATION_RUNNER_UNAVAILABLE_CODE,
        SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
        simulation_runner_queue_excluded,
    )

    if (
        runtime.preflight_status == Status.PENDING
        and not meta
        and runtime.check_started_at is None
        and not report
    ):
        if simulation_runner_queue_excluded():
            return build_unavailable_sandbox_logs(
                scope="connect",
                title=title,
                reason=SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
                live=False,
                host=host,
            )
        return build_unavailable_sandbox_logs(
            scope="connect",
            title=title,
            reason="not_started",
            live=live,
            host=host,
        )

    retention_ref = (
        _parse_dt(meta.get("captured_at"))
        or _parse_dt(meta.get("finished_at"))
        or _parse_dt(runtime.preflighted_at)
        or _parse_dt(runtime.check_started_at)
        or _parse_dt(runtime.created_at)
    )
    if not live and _is_expired(retention_ref):
        return build_unavailable_sandbox_logs(
            scope="connect",
            title=title,
            reason="expired",
            sandbox_id=str(meta.get("sandbox_id") or ""),
            live=False,
            host=host,
            kept_days=DEFAULT_KEPT_DAYS,
        )

    scrub_ctx = resolve_version_runtime_read_scrub_context(version, runtime)
    diag_key = str(meta.get("object_key") or "")
    diag_sha = str(meta.get("sha256") or "") or None
    diagnostics = (
        _load_cached_diagnostics(diag_key, diag_sha, scrub_ctx=scrub_ctx)
        if diag_key
        else None
    )
    cache_diag_key = (
        None
        if (scrub_ctx.secret_values or scrub_ctx.held_values_unavailable)
        else diag_key
    )

    started_at = (
        _parse_dt((diagnostics or {}).get("started_at"))
        or _parse_dt(meta.get("started_at"))
        or _parse_dt(runtime.check_started_at)
        or _parse_dt(runtime.created_at)
    )
    finished_at = (
        _parse_dt((diagnostics or {}).get("finished_at"))
        or _parse_dt(meta.get("finished_at"))
        or (None if live else _parse_dt(runtime.preflighted_at))
    )
    cleaned_at = _parse_dt((diagnostics or {}).get("cleaned_at")) or _parse_dt(
        meta.get("cleaned_at")
    )
    sandbox_id = str(
        (diagnostics or {}).get("sandbox_id") or meta.get("sandbox_id") or ""
    )
    if (
        live
        and not sandbox_id
        and diagnostics is None
        and simulation_runner_queue_excluded()
    ):
        return build_unavailable_sandbox_logs(
            scope="connect",
            title=title,
            reason=SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
            live=False,
            host=host,
        )
    exit_code = (diagnostics or {}).get("exit_code")
    if exit_code is None:
        exit_code = meta.get("exit_code")

    stopped = runtime.preflight_status == Status.DISCARDED
    failed = runtime.preflight_status == Status.FAILED
    default_status = "running" if live else ("failed" if failed else "done")

    entry_steps, has_markers, _ = _parsed_diagnostics_steps(
        diagnostics,
        object_key=cache_diag_key,
        sha256=diag_sha,
        origin=started_at,
        default_status=default_status,
    )

    raw_steps: list[dict[str, Any]] = []
    if has_markers:
        raw_steps.extend(entry_steps)
    else:
        # Check if preflight_report records real structured phases; otherwise keep
        # honest raw log or minimal real-record steps (never fabricate fake steps).
        reading = (
            report.get("reading")
            if isinstance(report.get("reading"), Mapping)
            else None
        )
        if (
            live
            and reading is not None
            and (stale_attempt or reading.get("status") == "failed")
        ):
            reading = None
        checks = (
            report.get("checks")
            if not live and isinstance(report.get("checks"), list)
            else None
        )
        source_scan = (
            report.get("source_scan")
            if isinstance(report.get("source_scan"), Mapping)
            else None
        )
        has_phase_records = bool(reading or checks or source_scan or report.get("step"))
        not_started_errors = (SIMULATION_RUNNER_UNAVAILABLE_CODE, "check_not_started")
        preflight_not_started = (
            not sandbox_id
            and diagnostics is None
            and (
                bool(report.get("skipped"))
                or report.get("reason") == SIMULATION_RUNNER_UNAVAILABLE_CODE
                or report.get("error") in not_started_errors
            )
        )

        if not has_phase_records and entry_steps:
            raw_step = entry_steps[0]
            if raw_step["duration_ms"] is None:
                raw_step["duration_ms"] = _duration_ms_between(started_at, finished_at)
            raw_steps.append(raw_step)
        else:
            if sandbox_id:
                ts, ts_ms = _format_ts(started_at, started_at)
                raw_steps.append(
                    _phase_step(
                        step_id="start-sandbox",
                        name="Start sandbox",
                        status="done",
                        start_ms=ts_ms,
                        entries=[
                            _make_entry(
                                entry_id="pf-start",
                                message="Sandbox started",
                                level="info",
                                source="system",
                                ts=ts,
                                ts_ms=ts_ms,
                                abs_dt=started_at,
                            )
                        ],
                    )
                )
            if runtime.source and not preflight_not_started:
                src_label = str(
                    (runtime.source or {}).get("repository")
                    or runtime.source_kind
                    or "source"
                )
                subfolder = str((runtime.source or {}).get("subfolder") or "").strip()
                src_desc = f"{src_label} ({subfolder})" if subfolder else src_label
                ts, ts_ms = _format_ts(started_at, started_at)
                raw_steps.append(
                    _phase_step(
                        step_id="fetch-source",
                        name="Fetch source",
                        status="done",
                        start_ms=ts_ms,
                        entries=[
                            _make_entry(
                                entry_id="pf-source",
                                message=f"Prepared {src_desc}",
                                level="info",
                                source="system",
                                ts=ts,
                                ts_ms=ts_ms,
                                abs_dt=started_at,
                            )
                        ],
                    )
                )
            read_entries = (
                _strip_reading_sdk_noise(entry_steps[0]["entries"])
                if entry_steps
                else []
            )
            if reading:
                from simulate.services.agent_version_steps import reading_call_counts

                r_status = str(reading.get("status") or "")
                r_msg = str(reading.get("message") or f"Reading {r_status}".strip())
                r_level = (
                    "error"
                    if r_status == "failed"
                    else ("warn" if r_status == "superseded" else "info")
                )
                ts, ts_ms = _format_ts(finished_at, started_at)
                read_entries.extend(
                    _reading_diagnostic_entries(
                        reading, ts=ts, ts_ms=ts_ms, abs_dt=finished_at
                    )
                )
                code_str = str(reading.get("code") or "")
                counts = reading_call_counts(reading)
                if (
                    code_str == "agent_reading_call_limit"
                    and "calls" in counts
                    and "limit" in counts
                ):
                    r_detail: str | None = (
                        f"{code_str} ({counts['calls']}/{counts['limit']} calls)"
                    )
                else:
                    r_detail = code_str or None
                read_entries.append(
                    _make_entry(
                        entry_id="pf-reading",
                        message=r_msg,
                        level=r_level,
                        source="system",
                        ts=ts,
                        ts_ms=ts_ms,
                        detail=r_detail,
                        abs_dt=finished_at,
                    )
                )
            if checks:
                ts, ts_ms = _format_ts(finished_at, started_at)
                for c_idx, chk in enumerate(checks):
                    if not isinstance(chk, Mapping):
                        continue
                    c_msg, c_level = _readiness_check_line(chk, report)
                    read_entries.append(
                        _make_entry(
                            entry_id=f"pf-check-{c_idx + 1}",
                            message=c_msg,
                            level=c_level,
                            source="system",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=finished_at,
                        )
                    )
            if report.get("message") and not reading and not live:
                ts, ts_ms = _format_ts(finished_at, started_at)
                read_entries.append(
                    _make_entry(
                        entry_id="pf-summary",
                        message=str(report["message"]),
                        level="error" if failed else "info",
                        source="system",
                        ts=ts,
                        ts_ms=ts_ms,
                        abs_dt=finished_at,
                    )
                )
            if live and not sandbox_id and not read_entries and started_at is not None:
                ts, ts_ms = _format_ts(started_at, started_at)
                read_entries.append(
                    _make_entry(
                        entry_id="pf-queued",
                        message="Preflight check queued",
                        level="info",
                        source="system",
                        ts=ts,
                        ts_ms=ts_ms,
                        abs_dt=started_at,
                    )
                )
            if read_entries or live:
                raw_steps.append(
                    _phase_step(
                        step_id="readiness-check",
                        name="Readiness check",
                        status=default_status,
                        start_ms=read_entries[0].get("ts_ms") if read_entries else None,
                        duration_ms=_duration_ms_between(started_at, finished_at),
                        entries=read_entries,
                    )
                )
            if cleaned_at is not None and not live:
                ts, ts_ms = _format_ts(cleaned_at, started_at)
                raw_steps.append(
                    _phase_step(
                        step_id="clean-up",
                        name="Clean up",
                        status="done",
                        start_ms=ts_ms,
                        entries=[
                            _make_entry(
                                entry_id="pf-cleanup",
                                message="Sandbox deleted",
                                level="info",
                                source="system",
                                ts=ts,
                                ts_ms=ts_ms,
                                abs_dt=cleaned_at,
                            )
                        ],
                    )
                )

    if not raw_steps:
        return build_unavailable_sandbox_logs(
            scope="connect",
            title=title,
            reason="diagnostics_unavailable",
            sandbox_id=sandbox_id,
            live=live,
            host=host,
        )

    raw_steps = scrub_sandbox_log_steps(raw_steps, scrub_ctx)
    finalized = finalize_steps(
        raw_steps,
        started_at=started_at,
        finished_at=finished_at,
        filters=active_filters,
    )
    has_warning = any(s["status"] == "warning" for s in finalized["steps"])
    outcome, status_line = _outcome_and_status_line(
        live=live,
        stopped=stopped,
        failed=failed,
        has_warning=has_warning,
        exit_code=exit_code,
    )

    return _envelope(
        scope="connect",
        title=title,
        available=True,
        sandbox_id=sandbox_id,
        live=live,
        outcome=outcome,
        status_line=status_line,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        cleaned_at=cleaned_at,
        host=host,
        finalized=finalized,
    )


def _candidate_rejection_reason(candidate: AgentFixCandidate) -> str:
    verdict = candidate.verdict if isinstance(candidate.verdict, Mapping) else {}
    for key in ("reason", "rejection_reason", "summary", "message"):
        val = verdict.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "Did not improve target cases"


def _epoch_attempt_meta(
    notes: Mapping[str, Any],
    *,
    requested_attempt: int | None,
    current_attempt: int | None,
) -> dict[str, Any]:
    if requested_attempt is not None:
        attempts_map = notes.get("_diagnostics_attempts")
        if isinstance(attempts_map, Mapping):
            raw = attempts_map.get(str(requested_attempt))
            if isinstance(raw, Mapping):
                return dict(raw)
        top_meta = _ephemeral_meta(notes)
        if top_meta:
            top_attempt = top_meta.get("attempt") or current_attempt or 1
            if int(top_attempt) == requested_attempt:
                return top_meta
        return {}
    return _ephemeral_meta(notes)


_EPOCH_ENGINE_NOISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*record:\s+/"),
    re.compile(r"^\s*Reported the ending:\s*", re.IGNORECASE),
    re.compile(r"^\s*spend\s+\$[0-9.]+\s+of\s+\$[0-9.]+", re.IGNORECASE),
    re.compile(r"^\s*receipts:\s+\d+\s+sealed\b", re.IGNORECASE),
    re.compile(r"^\s*improve\.mjs\s+exited\b", re.IGNORECASE),
    re.compile(
        r"^\s*A platform call failed; trying again on the next turn:",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*The final report did not reach the platform;",
        re.IGNORECASE,
    ),
)
_EPOCH_SANDBOX_PATH_RE = re.compile(r"/home/svc-control/[^\s\"'<>]+")


def _strip_epoch_engine_noise(
    entries: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop internal Epoch engine/sandbox plumbing lines and scrub container home paths."""
    cleaned: list[dict[str, Any]] = []
    for entry in entries:
        msg = str(entry.get("message") or "")
        if any(pattern.search(msg) for pattern in _EPOCH_ENGINE_NOISE_PATTERNS):
            continue
        if _EPOCH_SANDBOX_PATH_RE.search(msg):
            entry = {**entry, "message": _EPOCH_SANDBOX_PATH_RE.sub("[sandbox]", msg)}
        detail = entry.get("detail")
        if isinstance(detail, str) and _EPOCH_SANDBOX_PATH_RE.search(detail):
            entry = {
                **entry,
                "detail": _EPOCH_SANDBOX_PATH_RE.sub("[sandbox]", detail),
            }
        cleaned.append(entry)
    return cleaned


def build_epoch_sandbox_logs(
    fix_run: AgentFixRun,
    *,
    filters: SandboxLogFilters | None = None,
) -> dict[str, Any]:
    """Build normalized sandbox logs for an Epoch (``AgentFixRun``)."""
    active_filters = filters or SandboxLogFilters()
    title = f"Epoch {str(fix_run.id)[:8]}"
    host = _host_from_epoch(fix_run)

    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    meta = _epoch_attempt_meta(
        notes,
        requested_attempt=active_filters.attempt,
        current_attempt=fix_run.sandbox_attempt,
    )
    cleaned_at_meta = _parse_dt(meta.get("cleaned_at"))
    # Bound the post-finish release grace window so an orphaned sandbox_ref (e.g.
    # crashed workflow before release()) cannot keep a terminal Epoch live forever.
    fix_finished_at = _parse_dt(fix_run.finished_at)
    awaiting_release = (
        bool(fix_run.sandbox_ref)
        and cleaned_at_meta is None
        and (
            fix_finished_at is None
            or (timezone.now() - fix_finished_at) <= timedelta(seconds=600)
        )
    )
    live = fix_run.state in AgentFixRun.ACTIVE_STATES or awaiting_release

    if (
        fix_run.state == AgentFixRun.State.QUEUED
        and not meta
        and fix_run.started_at is None
    ):
        return build_unavailable_sandbox_logs(
            scope="epoch",
            title=title,
            reason="not_started",
            live=fix_run.state in AgentFixRun.ACTIVE_STATES,
            host=host,
        )

    retention_ref = (
        _parse_dt(meta.get("captured_at"))
        or _parse_dt(meta.get("finished_at"))
        or _parse_dt(fix_run.finished_at)
        or _parse_dt(fix_run.started_at)
        or _parse_dt(fix_run.created_at)
    )
    if not live and _is_expired(retention_ref):
        return build_unavailable_sandbox_logs(
            scope="epoch",
            title=title,
            reason="expired",
            sandbox_id=str(
                meta.get("sandbox_id")
                or (fix_run.sandbox_ref if active_filters.attempt is None else "")
                or ""
            ),
            live=False,
            host=host,
            kept_days=DEFAULT_KEPT_DAYS,
        )

    scrub_ctx = resolve_job_read_scrub_context(getattr(fix_run, "environment", None))
    diag_key = str(meta.get("object_key") or "")
    diag_sha = str(meta.get("sha256") or "") or None
    diagnostics = (
        _load_cached_diagnostics(diag_key, diag_sha, scrub_ctx=scrub_ctx)
        if diag_key
        else None
    )
    cache_diag_key = (
        None
        if (scrub_ctx.secret_values or scrub_ctx.held_values_unavailable)
        else diag_key
    )

    started_at = (
        _parse_dt((diagnostics or {}).get("started_at"))
        or _parse_dt(meta.get("started_at"))
        or _parse_dt(fix_run.started_at)
        or _parse_dt(fix_run.created_at)
    )
    finished_at = (
        _parse_dt((diagnostics or {}).get("finished_at"))
        or _parse_dt(meta.get("finished_at"))
        or _parse_dt(fix_run.finished_at)
    )
    cleaned_at = _parse_dt((diagnostics or {}).get("cleaned_at")) or cleaned_at_meta
    sandbox_id = str(
        (diagnostics or {}).get("sandbox_id")
        or meta.get("sandbox_id")
        or (fix_run.sandbox_ref if active_filters.attempt is None else "")
        or ""
    )
    exit_code = (diagnostics or {}).get("exit_code")
    if exit_code is None:
        exit_code = meta.get("exit_code")

    live = fix_run.state in AgentFixRun.ACTIVE_STATES or (
        awaiting_release and cleaned_at is None
    )
    stopped = fix_run.state == AgentFixRun.State.STOPPED
    failed = fix_run.state == AgentFixRun.State.FAILED
    default_status = "running" if live else ("failed" if failed else "done")

    entry_steps, has_markers, _ = _parsed_diagnostics_steps(
        diagnostics,
        object_key=cache_diag_key,
        sha256=diag_sha,
        origin=started_at,
        default_status=default_status,
    )
    sanitized_entry_steps: list[dict[str, Any]] = []
    for step in entry_steps:
        kept = _strip_epoch_engine_noise(step.get("entries") or ())
        if kept:
            sanitized_entry_steps.append(
                {
                    **step,
                    "entries": kept,
                    "start_ms": kept[0].get("ts_ms"),
                    "duration_ms": _entries_duration_ms(kept),
                }
            )
    entry_steps = sanitized_entry_steps
    candidates = list(
        AgentFixCandidate.no_workspace_objects.filter(fix_run=fix_run).order_by(
            "attempt"
        )
    )
    display_numbers = candidate_display_numbers(candidates)

    raw_steps: list[dict[str, Any]] = []
    has_structured_epoch_data = bool(
        candidates or fix_run.diagnosis or fix_run.plan or has_markers
    )

    if not has_structured_epoch_data and entry_steps:
        raw_step = entry_steps[0]
        if raw_step["duration_ms"] is None:
            raw_step["duration_ms"] = _duration_ms_between(started_at, finished_at)
        raw_steps.append(raw_step)
    else:
        if started_at is not None or sandbox_id:
            ts, ts_ms = _format_ts(started_at, started_at)
            shown_attempt = (
                active_filters.attempt
                or meta.get("attempt")
                or fix_run.sandbox_attempt
                or 1
            )
            raw_steps.append(
                _phase_step(
                    step_id="start-sandbox",
                    name="Start sandbox",
                    status="done" if not live or sandbox_id else "running",
                    start_ms=ts_ms,
                    entries=[
                        _make_entry(
                            entry_id="ep-start",
                            message=(
                                f"Sandbox started (attempt {shown_attempt})"
                                if sandbox_id
                                else "Epoch sandbox started"
                            ),
                            level="info",
                            source="system",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=started_at,
                        )
                    ],
                )
            )

        if has_markers:
            raw_steps.extend(entry_steps)
        else:
            read_entries = list(entry_steps[0]["entries"]) if entry_steps else []
            if isinstance(fix_run.diagnosis, Mapping):
                diag_summary = str(
                    fix_run.diagnosis.get("summary")
                    or fix_run.diagnosis.get("root_cause")
                    or ""
                ).strip()
                if diag_summary:
                    ts, ts_ms = _format_ts(started_at, started_at)
                    read_entries.append(
                        _make_entry(
                            entry_id="ep-diagnosis",
                            message=diag_summary,
                            level="info",
                            source="agent",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=started_at,
                        )
                    )
            if read_entries:
                raw_steps.append(
                    _phase_step(
                        step_id="read-agent",
                        name="Read the agent",
                        status="done" if candidates or not live else "running",
                        start_ms=read_entries[0].get("ts_ms"),
                        duration_ms=_entries_duration_ms(read_entries),
                        entries=read_entries,
                    )
                )

        for cand in candidates:
            cand_start = _parse_dt(cand.created_at)
            ts_start, start_ms = _format_ts(cand_start, started_at)
            cand_entries: list[dict[str, Any]] = []
            if cand.summary:
                cand_entries.append(
                    _make_entry(
                        entry_id=f"cand-{cand.attempt}-summary",
                        message=cand.summary,
                        level="info",
                        source="agent",
                        ts=ts_start,
                        ts_ms=start_ms,
                        abs_dt=cand_start,
                    )
                )
            if cand.outcome == AgentFixCandidate.Outcome.REJECTED:
                reason = _candidate_rejection_reason(cand)
                cand_entries.append(
                    _make_entry(
                        entry_id=f"cand-{cand.attempt}-outcome",
                        message=f"Not kept: {reason}",
                        level="warn",
                        source="system",
                    )
                )
                # A step whose closing non-debug entry is a warning is promoted
                # to status="warning" by _summarize_step.
                base_status = "done"
            elif cand.outcome == AgentFixCandidate.Outcome.WINNER:
                cand_entries.append(
                    _make_entry(
                        entry_id=f"cand-{cand.attempt}-outcome",
                        message="Kept as winner",
                        level="info",
                        source="system",
                    )
                )
                base_status = "done"
            elif cand.outcome == AgentFixCandidate.Outcome.FINALIST:
                cand_entries.append(
                    _make_entry(
                        entry_id=f"cand-{cand.attempt}-outcome",
                        message="Kept as finalist",
                        level="info",
                        source="system",
                    )
                )
                base_status = "done"
            else:
                base_status = "running" if live else "done"

            display_num = display_numbers.get(cand.id, cand.attempt)
            raw_steps.append(
                _phase_step(
                    step_id=f"try-candidate-{cand.attempt}",
                    name=f"Try candidate {display_num}",
                    status=base_status,
                    start_ms=start_ms if cand_start else None,
                    duration_ms=None,
                    entries=cand_entries,
                )
            )

        if cleaned_at is not None and not live:
            ts, ts_ms = _format_ts(cleaned_at, started_at)
            raw_steps.append(
                _phase_step(
                    step_id="clean-up",
                    name="Clean up",
                    status="done",
                    start_ms=ts_ms,
                    entries=[
                        _make_entry(
                            entry_id="ep-cleanup",
                            message="Sandbox released",
                            level="info",
                            source="system",
                            ts=ts,
                            ts_ms=ts_ms,
                            abs_dt=cleaned_at,
                        )
                    ],
                )
            )

    if isinstance(fix_run.failure, Mapping) and fix_run.failure.get("message"):
        fail_msg = str(fix_run.failure["message"])
        ts, ts_ms = _format_ts(finished_at, started_at)
        fail_entry = _make_entry(
            entry_id="ep-failure",
            message=fail_msg,
            level="error",
            source="system",
            ts=ts,
            ts_ms=ts_ms,
            detail=str(fix_run.failure.get("code") or "") or None,
            abs_dt=finished_at,
        )
        if raw_steps and raw_steps[-1]["id"] == "raw":
            raw_steps[-1]["entries"].append(fail_entry)
            raw_steps[-1]["status"] = "failed"
        else:
            raw_steps.append(
                _phase_step(
                    step_id="failure",
                    name="Failure",
                    status="failed",
                    start_ms=ts_ms if finished_at else None,
                    entries=[fail_entry],
                )
            )

    if not raw_steps:
        return build_unavailable_sandbox_logs(
            scope="epoch",
            title=title,
            reason="diagnostics_unavailable",
            sandbox_id=sandbox_id,
            live=live,
            host=host,
        )

    raw_steps = scrub_sandbox_log_steps(raw_steps, scrub_ctx)
    finalized = finalize_steps(
        raw_steps,
        started_at=started_at,
        finished_at=finished_at,
        filters=active_filters,
    )
    has_warning = any(
        s["status"] == "warning" for s in finalized["steps"]
    ) or fix_run.state in {
        AgentFixRun.State.NO_IMPROVEMENT,
        AgentFixRun.State.NOT_REPRODUCED,
        AgentFixRun.State.OUT_OF_BUDGET,
        AgentFixRun.State.OUT_OF_TIME,
        AgentFixRun.State.TOO_FEW_CASES,
    }
    outcome, status_line = _outcome_and_status_line(
        live=live,
        stopped=stopped,
        failed=failed,
        has_warning=has_warning,
        exit_code=exit_code,
    )

    return _envelope(
        scope="epoch",
        title=title,
        available=True,
        sandbox_id=sandbox_id,
        live=live,
        outcome=outcome,
        status_line=status_line,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        cleaned_at=cleaned_at,
        host=host,
        finalized=finalized,
    )


def render_sandbox_log_text(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    max_lines: int = MAX_DOWNLOAD_LINES,
) -> str:
    """Render normalized sandbox logs to plain text, bounded to ``max_bytes`` / ``max_lines``.

    Format:
        ## <step.name> (<step.status>)
        <ts> <LEVEL padded 5> [<source>] <message>
    """
    footer_bytes = len(_DOWNLOAD_TRUNCATION_FOOTER.encode("utf-8"))
    byte_budget = max(0, max_bytes - footer_bytes)
    parts: list[str] = []
    used_bytes = 0
    used_lines = 0
    truncated = False

    def _append_line(line: str) -> bool:
        nonlocal used_bytes, used_lines, truncated
        if used_lines >= max_lines:
            truncated = True
            return False
        text = line + "\n"
        encoded_len = len(text.encode("utf-8"))
        if used_bytes + encoded_len > byte_budget:
            truncated = True
            return False
        parts.append(text)
        used_bytes += encoded_len
        used_lines += 1
        return True

    steps = payload.get("steps") or []
    for s_idx, step in enumerate(steps):
        if s_idx > 0 and not _append_line(""):
            break
        header = f"## {step.get('name', '')} ({step.get('status', '')})"
        if not _append_line(header):
            break
        for entry in step.get("entries") or []:
            ts = str(entry.get("ts") or "")
            level = str(entry.get("level") or "info").upper()
            source = str(entry.get("source") or "system")
            message = str(entry.get("message") or "")
            line = (
                f"{ts} {level:<5} [{source}] {message}"
                if ts
                else f"{level:<5} [{source}] {message}"
            )
            if not _append_line(line):
                break
        if truncated:
            break

    if truncated:
        parts.append(_DOWNLOAD_TRUNCATION_FOOTER.lstrip("\n"))
    return "".join(parts)


def render_sandbox_log_json(
    data: Mapping[str, Any],
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    cursor: int = 0,
) -> str:
    """Serialize sandbox log response to JSON, strictly bounded to ``max_bytes``."""
    rendered = json.dumps(data, indent=2, sort_keys=True)
    if len(rendered.encode("utf-8")) <= max_bytes:
        return rendered

    # Shrink steps' entries deterministically until the payload fits max_bytes.
    bounded = dict(data)
    raw_steps = [dict(s) for s in (data.get("steps") or [])]
    kept_steps: list[dict[str, Any]] = []
    # Reserve overhead for top-level envelope & step headers.
    entry_budget = max(1024, max_bytes - 16 * 1024)
    used = 0
    returned = 0
    budget_exhausted = False

    for step in raw_steps:
        kept_entries: list[dict[str, Any]] = []
        if not budget_exhausted:
            for entry in step.get("entries") or []:
                chunk = len(json.dumps(entry, sort_keys=True).encode("utf-8")) + 4
                if used + chunk > entry_budget:
                    budget_exhausted = True
                    break
                kept_entries.append(entry)
                used += chunk
                returned += 1
        step["entries"] = kept_entries
        kept_steps.append(step)

    bounded["steps"] = kept_steps
    bounded["returned_entries"] = returned
    bounded["truncated"] = True
    next_pos = max(0, int(cursor or 0)) + returned
    bounded["next_cursor"] = (
        next_pos if next_pos < int(bounded.get("total_entries") or 0) else None
    )
    return json.dumps(bounded, indent=2, sort_keys=True)
