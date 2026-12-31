"""Harness failure attribution, customer-safe projection, and text sanitization.

Implements the PLAT-1 contract (C1–C4, D1–D4, D7):
- C1: ``/run/futureagi/failure-cause.json`` v1/v2 parsing (8 KiB cap).
- C2: ``REASON_ATTRIBUTION`` pinned byte-for-byte to ALK's ``alk_failure_buckets.v1.json``.
- C3: ``public_failure`` closed projection with strict ``fields`` validation.
- C4: Platform-owned customer copy tables (guest/ALK text is never shown to customers).
- D7: Secret-pattern redaction byte-equal to ALK ``public_material.py:23-31``.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Literal

from django.conf import settings
from django.db import models

from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    blocked_hosts_from,
    egress_blocked_message,
)
from simulate.services.harness_source_inspection import (
    SECRET_CONTENT_PATTERNS as SECRET_CONTENT_PATTERNS,
)
from simulate.services.harness_source_inspection import (
    SECRET_CONTENT_STR_PATTERNS,
)
from simulate.services.hosted_harness_diagnostics import (
    _secret_fragments,
    cached_attempt_redaction_values,
)

Audience = Literal["customer", "staff"]

MAX_FAILURE_CAUSE_BYTES = 8192
MAX_CANDIDATES = 12
MAX_EVIDENCE = 8
MAX_TOOLS = 12
MAX_PATH_LENGTH = 128
MAX_LINE_NUMBER = 1_000_000

_CROCKFORD_BASE32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

# D7: Single source of truth imported from harness_source_inspection (pinned byte-for-byte
# to ALK src/fi/alk/harness/public_material.py:23-31 by PLAT-2's contract test).
_PEM_HEADER_RE = SECRET_CONTENT_STR_PATTERNS[0]
_PEM_FULL_BLOCK_RE = re.compile(
    SECRET_CONTENT_STR_PATTERNS[0].pattern + r"[\s\S]*?(?:-----END (?P=kind)-----|$)"
)
_TEXT_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = SECRET_CONTENT_STR_PATTERNS[1:]

# Strict safe character class for interpolated paths/candidates (no whitespace, newlines,
# URL schemes, or prose injection into platform copy).
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,128}$")
_UNTRUSTED_PUBLIC_KEYS = frozenset(
    {"public_code", "public_fields", "public_language", "evidence_source"}
)

_INTERNAL_PATH_RE = re.compile(
    r"(?<![\w/])(?:/work|/run/futureagi)(?:/[^\s'\",;:\)\]\}]*|(?=$|[\s'\",;:\)\]]))"
)
_ALK_MODULE_RE = re.compile(r"\bfi\.alk(?:\.[A-Za-z0-9_]+)*\b")
_ALK_FILE_PATH_RE = re.compile(
    r"(?:[^\s'\",;:\)\]\}]*/|(?<![A-Za-z0-9_]))fi/alk(?:/[^\s'\",;:\)\]\}]*|(?=$|[\s'\",;:\)\]]))"
)
_TRACEBACK_BLOCK_RE = re.compile(
    r"Traceback \(most recent call last\):(?:\r?\n(?:[ \t]+.*|\s*))*",
    re.IGNORECASE,
)
_TRACEBACK_WORD_RE = re.compile(r"\bTraceback\b", re.IGNORECASE)

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_CLOSED_FIELD_KEYS = frozenset({"name", "path", "line", "options", "tools"})

# Closed vocabulary for static/runtime tool binding verdicts (shared across ALK, Platform, Docs).
TOOL_BINDING_CODES: frozenset[str] = frozenset(
    {
        "bound",
        "factory_created",
        "not_module_level",
        "no_entrypoint",
        "started_as_script",
        "import_failed",
        "call_failed",
    }
)

BINDING_WORDS: Mapping[str, str] = {
    "bound": "bindable",
    "factory_created": "built inside a function per conversation, not at module level",
    "not_module_level": "not defined at module level in its module",
    "no_entrypoint": "no implementation was found",
    "started_as_script": (
        "agent started as a script, so the test world can't intercept its tools"
    ),
    "import_failed": "its module failed to import in the test world",
    "call_failed": "every call failed before reaching the test world",
}

EXPECTED_SHAPE: Mapping[str, str] = {
    "python": (
        "Define each Python tool as a module-level function, class method, "
        "or serve it over HTTP."
    ),
    "node": "Export each Node/TypeScript tool at module level or serve it over HTTP.",
    "default": "Define each tool at module level or serve it over HTTP.",
}

# ALK diagnostics.RepairOwner values (src/fi/alk/harness/diagnostics.py:36-44).
VALID_REPAIR_OWNERS: frozenset[str] = frozenset(
    {
        "compiler",
        "authoring",
        "infrastructure",
        "source",
        "agent",
        "unsupported",
    }
)

_SAFE_LANGUAGE_NAMES: frozenset[str] = frozenset(
    {
        "Go",
        "Rust",
        "Java",
        "Ruby",
        "PHP",
        "C#",
        "C++",
        "C",
        "Swift",
        "Kotlin",
        "Elixir",
        "Scala",
        "Dart",
        "Zig",
    }
)
_SAFE_LANGUAGE_CANONICAL: Mapping[str, str] = {
    **{lang.lower(): lang for lang in _SAFE_LANGUAGE_NAMES},
    "golang": "Go",
    "csharp": "C#",
    "cpp": "C++",
}


class Attribution(models.TextChoices):
    OUTSIDE_SCOPE = "outside_scope", "Outside scope"
    USER_ACTIONABLE = "user_actionable", "User actionable"
    PLATFORM_INTERNAL = "platform_internal", "Platform internal"


# C2: Must stay identical to tests/fixtures/alk_failure_buckets.v1.json (D8).
REASON_ATTRIBUTION: Mapping[str, Attribution] = {
    "agent_crashed_on_start": Attribution.USER_ACTIONABLE,
    "agent_postgres_role_missing": Attribution.USER_ACTIONABLE,
    "build_cache_unavailable": Attribution.PLATFORM_INTERNAL,
    "callback_entrypoint_ambiguous": Attribution.USER_ACTIONABLE,
    "compose_dependency_exited": Attribution.USER_ACTIONABLE,
    "depends_on_timeout": Attribution.PLATFORM_INTERNAL,
    "generated_runtime_entrypoint_ambiguous": Attribution.USER_ACTIONABLE,
    "generated_runtime_extra_omitted": Attribution.USER_ACTIONABLE,
    "npm_lockfile_out_of_sync": Attribution.USER_ACTIONABLE,
    "python_version_unsupported": Attribution.USER_ACTIONABLE,
    "repair_exhausted": Attribution.PLATFORM_INTERNAL,
    "runtime_env_var_missing": Attribution.USER_ACTIONABLE,
    "runtime_language_unsupported": Attribution.OUTSIDE_SCOPE,
    "source_schema_unsupported": Attribution.OUTSIDE_SCOPE,
    "tool_not_bound": Attribution.USER_ACTIONABLE,
    "unsupported_chat_ingress": Attribution.OUTSIDE_SCOPE,
    "voice_transport_unsupported": Attribution.OUTSIDE_SCOPE,
}

# C2 reason code -> C4 PublicFailureCode.
PUBLIC_CODE_FOR_REASON: Mapping[str, str] = {
    "agent_crashed_on_start": "agent_crashed_on_start",
    "agent_postgres_role_missing": "agent_postgres_role_missing",
    "build_cache_unavailable": "internal_error",
    "callback_entrypoint_ambiguous": "entrypoint_ambiguous",
    "compose_dependency_exited": "dependency_exited",
    "depends_on_timeout": "internal_error",
    "generated_runtime_entrypoint_ambiguous": "entrypoint_ambiguous",
    "generated_runtime_extra_omitted": "python_extra_missing",
    "npm_lockfile_out_of_sync": "lockfile_out_of_sync",
    "python_version_unsupported": "python_version_unsupported",
    "repair_exhausted": "internal_error",
    "runtime_env_var_missing": "env_var_missing",
    "runtime_language_unsupported": "language_unsupported",
    "source_schema_unsupported": "source_schema_unsupported",
    "tool_not_bound": "tool_not_bound",
    "unsupported_chat_ingress": "chat_ingress_unsupported",
    "voice_transport_unsupported": "voice_transport_unsupported",
}

# C4: Platform-owned copy templates per PublicFailureCode.
COPY: Mapping[str, str] = {
    "language_unsupported": "We can build Python and Node.js agents; this repo is {language}.",
    "voice_transport_unsupported": "This agent's voice transport isn't one we can connect to yet.",
    "chat_ingress_unsupported": "We couldn't find a chat endpoint we know how to call.",
    "source_schema_unsupported": "We couldn't extract this agent's database schema statically yet.",
    "compose_unsupported": "This agent doesn't call any environment tools we can simulate yet.",
    "entrypoint_ambiguous": "We found more than one way to start your agent: {options}.",
    "env_var_missing": "Your code reads {name} at {path}:{line}, but it isn't set.",
    "lockfile_out_of_sync": "package-lock.json doesn't match package.json.",
    "python_version_unsupported": "Your project doesn't build on the Python versions we support (3.11–3.14).",
    "python_extra_missing": "Your agent needs optional dependencies that weren't installed.",
    "dependency_exited": "A service in your docker-compose file stopped while starting.",
    "agent_crashed_on_start": "Your agent stopped while starting up.",
    "agent_postgres_role_missing": (
        "Your agent switches to a Postgres role your project never creates. "
        "Add a roles file that creates it, then rebuild."
    ),
    "credentials_missing": "{name} is required and wasn't provided.",
    "credentials_rejected": "{name} was rejected by the provider.",
    "secret_in_repo": "A secret-looking value is committed at {path}:{line}. Remove it and rotate the key.",
    "source_unreachable": "We couldn't read the repository. Check the URL and access.",
    "source_folder_unusable": "The folder you picked doesn't contain an agent we can build.",
    "question_unanswered": "The build waited 7 days for your answer and stopped. Start it again any time.",
    "tool_not_bound": "The test world couldn't bind {count} of your agent's tools: {items}.",
    "dependency_install_failed": (
        "Installing your agent's dependencies failed. Check the package versions "
        "your project pins, then try again."
    ),
    "provider_endpoint_invalid": (
        "Your agent's LLM base URL or model returned 404 (not found). "
        "Check your *_BASE_URL (for OpenAI-compatible gateways, include /v1) "
        "and model name, then try again."
    ),
    "design_waiting": (
        "Nobody answered the design's question in time, so it paused. "
        "Continue it to answer and carry on."
    ),
    "design_unfinished": (
        "The design ran out of time. Continue it from where it stopped."
    ),
    "service_schema_change_refused": (
        "This environment's service tried to change the database schema, "
        "which isn't allowed while it runs. Move the schema change into "
        "the environment's setup."
    ),
    EGRESS_BLOCKED: egress_blocked_message(),
    "cua_endpoint_unreachable": (
        "We couldn't get a reply from your CUA endpoint. Check that it's "
        "running and reachable over public HTTPS, then try again."
    ),
    "cua_endpoint_auth_failed": (
        "Your CUA endpoint rejected the request (HTTP 401/403). Check the "
        "CUA_ENDPOINT_TOKEN you provided, then try again."
    ),
    "cua_endpoint_timeout": "Your CUA endpoint didn't reply within 60 seconds.",
    "cua_endpoint_protocol_error": (
        "Your CUA endpoint's reply didn't follow the alk.cua-turn.v1 protocol."
    ),
    "endpoint_key_refused": (
        "Your chat endpoint's saved key is sent only over https:// or wss://, and "
        "only to the endpoint it was saved for. Check the endpoint URL and enter "
        "the key again on the agent's page, then try again."
    ),
    "surface_mismatch": (
        "Your agent needs a different surface than this build provides. "
        "Rebuild it with the Browser or Desktop surface that matches how your "
        "agent works."
    ),
    "world_seed_failed": (
        "The world's starting data couldn't be loaded. "
        "Fix the starting data and rebuild."
    ),
    "internal_error": "",
}

# Customer-safe copy for per-trial receipt / grading failure codes (L4, L7) so
# grading and scenario issues are never misrendered as platform build failures.
_RECEIPT_FAILURE_COPY: Mapping[str, str] = {
    "check_broken": "This scenario can't be graded. Fix the scenario's sub-goals.",
    "actor_missing": "Inconclusive: an actor required by this scenario couldn't participate.",
    "worker_limits_not_enforced": "Inconclusive: this scenario's worker limits couldn't be enforced.",
    "target_agent_stalled": "The agent stopped responding during the trial.",
    "target_agent_failed": (
        "The agent returned an error or couldn't be reached during the trial."
    ),
    "agent_stalled": "The agent stopped responding during the trial.",
    "evidence_missing": "This trial couldn't be scored because required tool evidence wasn't captured.",
    "evidence_unmeasured": "This trial couldn't be scored because required evidence wasn't recorded.",
    "vapi_target_id_unavailable": (
        "This voice environment has no Vapi assistant to call. Build a new environment"
        " from this agent to fix it."
    ),
}


def receipt_failure_copy(code: Any) -> str | None:
    """The customer copy for a per-trial receipt failure code, when there is one."""
    return _RECEIPT_FAILURE_COPY.get(code) if isinstance(code, str) else None


ATTRIBUTION_TITLES: Mapping[Attribution, str] = {
    Attribution.OUTSIDE_SCOPE: "This agent isn't supported yet",
    Attribution.USER_ACTIONABLE: "Your repo needs a change",
    Attribution.PLATFORM_INTERNAL: "Something went wrong on our side",
}

# Per-code title overrides applied in the USER_ACTIONABLE branch only so remote
# endpoints and surface mismatches never render "Your repo needs a change".
_CODE_TITLES: Mapping[str, str] = {
    "cua_endpoint_unreachable": "Your CUA endpoint needs a change",
    "cua_endpoint_auth_failed": "Your CUA endpoint needs a change",
    "cua_endpoint_timeout": "Your CUA endpoint needs a change",
    "cua_endpoint_protocol_error": "Your CUA endpoint needs a change",
    "endpoint_key_refused": "Your chat endpoint needs a change",
    "surface_mismatch": "Choose a different surface",
    "world_seed_failed": "The world's starting data couldn't be loaded",
}

# Truly platform-observed infrastructure failure codes / causes (Precedence 1 -> PI, platform).
# Guest-controlled exit/delivery failures (guest_crashed, authoring_failed,
# evidence_undeliverable [exit 4], terminal_delivery_incomplete [exit 0],
# certify_incomplete [exit 0], attempt_expired [guest hang]) are intentionally excluded
# so a guest process running as the same OS user cannot self-waive its build charge (D3);
# they still attribute to PLATFORM_INTERNAL (D1) with evidence_source="guest".
_PLATFORM_INFRA_CAUSES: frozenset[str] = frozenset(
    {
        "build_cache_unavailable",
        "depends_on_timeout",
        "github_clone_timed_out",
        "hosted_launch_failed",
        "isolation_unavailable",
        "platform_reconcile_error",
        "sandbox_create_failed",
        "sandbox_disappeared",
        "sandbox_isolation_unavailable",
        "sandbox_launch_failed",
        "sandbox_lost",
        "sandbox_sdk_missing",
        "sandbox_unreachable",
        "scheduler_unavailable",
        "storage_error",
        "ttl_exceeded",
    }
)

# Platform preflight reason -> (Attribution, PublicFailureCode) (Precedence 2).
_PREFLIGHT_REASON_MAP: Mapping[str, tuple[Attribution, str]] = {
    "language_unsupported": (Attribution.OUTSIDE_SCOPE, "language_unsupported"),
    "runtime_language_unsupported": (Attribution.OUTSIDE_SCOPE, "language_unsupported"),
    "source_schema_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "source_schema_unsupported",
    ),
    "voice_transport_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "voice_transport_unsupported",
    ),
    "chat_ingress_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "chat_ingress_unsupported",
    ),
    "unsupported_chat_ingress": (
        Attribution.OUTSIDE_SCOPE,
        "chat_ingress_unsupported",
    ),
    "secret_in_repo": (Attribution.USER_ACTIONABLE, "secret_in_repo"),
    "source_folder_unusable": (Attribution.USER_ACTIONABLE, "source_folder_unusable"),
    "source_unreachable": (Attribution.USER_ACTIONABLE, "source_unreachable"),
    "credentials_missing": (Attribution.USER_ACTIONABLE, "credentials_missing"),
    "credentials_rejected": (Attribution.USER_ACTIONABLE, "credentials_rejected"),
    "entrypoint_ambiguous": (Attribution.USER_ACTIONABLE, "entrypoint_ambiguous"),
    "env_var_missing": (Attribution.USER_ACTIONABLE, "env_var_missing"),
    "lockfile_out_of_sync": (Attribution.USER_ACTIONABLE, "lockfile_out_of_sync"),
    "python_version_unsupported": (
        Attribution.USER_ACTIONABLE,
        "python_version_unsupported",
    ),
    "python_extra_missing": (Attribution.USER_ACTIONABLE, "python_extra_missing"),
    "question_unanswered": (Attribution.USER_ACTIONABLE, "question_unanswered"),
    "tool_not_bound": (Attribution.USER_ACTIONABLE, "tool_not_bound"),
    "dependency_install_failed": (
        Attribution.USER_ACTIONABLE,
        "dependency_install_failed",
    ),
    "provider_endpoint_invalid": (
        Attribution.USER_ACTIONABLE,
        "provider_endpoint_invalid",
    ),
}

# Platform FailureCause / platform-set code with a fixed mapping (Precedence 3).
_PLATFORM_CAUSE_MAP: Mapping[str, tuple[Attribution, str]] = {
    "voice_transport_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "voice_transport_unsupported",
    ),
    "chat_ingress_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "chat_ingress_unsupported",
    ),
    "unsupported_chat_ingress": (
        Attribution.OUTSIDE_SCOPE,
        "chat_ingress_unsupported",
    ),
    "source_schema_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "source_schema_unsupported",
    ),
    "compose_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "compose_unsupported",
    ),
    "language_unsupported": (Attribution.OUTSIDE_SCOPE, "language_unsupported"),
    "runtime_language_unsupported": (Attribution.OUTSIDE_SCOPE, "language_unsupported"),
    "credentials_missing": (Attribution.USER_ACTIONABLE, "credentials_missing"),
    "credentials_rejected": (Attribution.USER_ACTIONABLE, "credentials_rejected"),
    "secret_in_repo": (Attribution.USER_ACTIONABLE, "secret_in_repo"),
    "source_unreachable": (Attribution.USER_ACTIONABLE, "source_unreachable"),
    "github_ref_not_found": (Attribution.USER_ACTIONABLE, "source_unreachable"),
    "github_repo_not_found": (Attribution.USER_ACTIONABLE, "source_unreachable"),
    "source_fetch_failed": (Attribution.USER_ACTIONABLE, "source_unreachable"),
    "source_folder_unusable": (Attribution.USER_ACTIONABLE, "source_folder_unusable"),
    "question_unanswered": (Attribution.USER_ACTIONABLE, "question_unanswered"),
    "agent_exited_before_ready": (
        Attribution.USER_ACTIONABLE,
        "agent_crashed_on_start",
    ),
    "agent_not_ready_in_time": (
        Attribution.USER_ACTIONABLE,
        "agent_crashed_on_start",
    ),
    "chat_target_refused": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_target_failed": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_target_timeout": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_ingress_failed": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_ingress_configuration_invalid": (
        Attribution.USER_ACTIONABLE,
        "agent_crashed_on_start",
    ),
    "egress_blocked": (Attribution.USER_ACTIONABLE, "egress_blocked"),
    "endpoint_key_refused": (Attribution.USER_ACTIONABLE, "endpoint_key_refused"),
    "tool_not_bound": (Attribution.USER_ACTIONABLE, "tool_not_bound"),
    "design_waiting": (Attribution.USER_ACTIONABLE, "design_waiting"),
    "design_unfinished": (Attribution.USER_ACTIONABLE, "design_unfinished"),
    "service_schema_change_refused": (
        Attribution.USER_ACTIONABLE,
        "service_schema_change_refused",
    ),
    "dependency_not_ready_in_time": (Attribution.PLATFORM_INTERNAL, "internal_error"),
    "capability_lost": (Attribution.PLATFORM_INTERNAL, "internal_error"),
}

# Guest v1 cause fallback when no v2 reason.code is present (Precedence 4).
_GUEST_V1_CAUSE_MAP: Mapping[str, tuple[Attribution, str]] = {
    "voice_transport_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "voice_transport_unsupported",
    ),
    "chat_ingress_unsupported": (
        Attribution.OUTSIDE_SCOPE,
        "chat_ingress_unsupported",
    ),
    "agent_exited_before_ready": (
        Attribution.USER_ACTIONABLE,
        "agent_crashed_on_start",
    ),
    "agent_not_ready_in_time": (
        Attribution.USER_ACTIONABLE,
        "agent_crashed_on_start",
    ),
    "chat_target_refused": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_target_failed": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_target_timeout": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_ingress_failed": (Attribution.USER_ACTIONABLE, "agent_crashed_on_start"),
    "chat_ingress_configuration_invalid": (
        Attribution.USER_ACTIONABLE,
        "agent_crashed_on_start",
    ),
    "egress_blocked": (Attribution.USER_ACTIONABLE, "egress_blocked"),
    "tool_not_bound": (Attribution.USER_ACTIONABLE, "tool_not_bound"),
    "design_waiting": (Attribution.USER_ACTIONABLE, "design_waiting"),
    "design_unfinished": (Attribution.USER_ACTIONABLE, "design_unfinished"),
    "service_schema_change_refused": (
        Attribution.USER_ACTIONABLE,
        "service_schema_change_refused",
    ),
    "cua_endpoint_unreachable": (
        Attribution.USER_ACTIONABLE,
        "cua_endpoint_unreachable",
    ),
    "cua_endpoint_auth_failed": (
        Attribution.USER_ACTIONABLE,
        "cua_endpoint_auth_failed",
    ),
    "cua_endpoint_timeout": (
        Attribution.USER_ACTIONABLE,
        "cua_endpoint_timeout",
    ),
    "cua_endpoint_protocol_error": (
        Attribution.USER_ACTIONABLE,
        "cua_endpoint_protocol_error",
    ),
    "desktop_environment_required": (
        Attribution.USER_ACTIONABLE,
        "surface_mismatch",
    ),
    "browser_environment_required": (
        Attribution.USER_ACTIONABLE,
        "surface_mismatch",
    ),
    "dependency_not_ready_in_time": (Attribution.PLATFORM_INTERNAL, "internal_error"),
    "capability_lost": (Attribution.PLATFORM_INTERNAL, "internal_error"),
}


# ALK provider configuration errors that reach Django only as the text of an
# ``authoring_runtime_validation_failed`` failure -> PublicFailureCode.
AUTHORING_VALIDATION_FAILED = "authoring_runtime_validation_failed"
_PROVIDER_CONFIG_CODES: Mapping[str, str] = {
    "provider_import_public_capability_ambiguous": "entrypoint_ambiguous",
    "provider_import_public_capability_invalid": "entrypoint_ambiguous",
    "provider_tool_implementation_missing": "tool_not_bound",
}
_CAPABILITY_CANDIDATES_RE = re.compile(r"found \[([^\]]*)\]")
# A provider request ALK reports as rejected (ALK provider_import.PROVIDER_HTTP_STATUS,
# lifecycle "http error N", or its external_service_request_rejected diagnostic).
_PROVIDER_REQUEST_RE = re.compile(
    r"provider_import/|provider_lifecycle/|external_service_request_rejected"
)
_REJECTED_STATUS_RE = re.compile(
    r"\b(?:returned HTTP|http error|HTTP) (401|403)\b", re.IGNORECASE
)
# Provider API-key rejection wording in LLM SDK errors (matched on text, not "401",
# because short-value redaction can turn "401" into "40<redacted>").
_LLM_KEY_REJECTED_RE = re.compile(
    r"Incorrect API key provided|\binvalid_api_key\b|invalid x-api-key", re.IGNORECASE
)
_LLM_MODEL_REFUSED_RE = re.compile(
    r"model [\"']?[^\s\"']+[\"']? is not available for this API key|"
    r"does not have access to model",
    re.IGNORECASE,
)
_LLM_ENDPOINT_NOT_FOUND_RE = re.compile(
    r"Unknown endpoint:[ \t]*/(?:chat/completions|completions|responses|messages)\b|"
    r"OpenAIModelNotFoundError:[ \t]*Error code:[ \t]*404\b",
    re.IGNORECASE,
)
_RUNTIME_MISSING_ENV_RE = re.compile(
    r"(?:also set[ \t]+|missing required environment variable[: \t]+|"
    r"environment variable not set[: \t]+)"
    r"[\"']?([A-Z][A-Z0-9_]{2,})[\"']?\b"
)
_AGENT_IMPORT_ERROR_RE = re.compile(r"\b(?:ImportError|ModuleNotFoundError):[ \t]")
_SUBMITTED_COMMAND_EXITED_RE = re.compile(r"\bsubmitted command exited \d+: ")
_GUEST_CAUSE_AGENT_SUFFIX = "; agent: "
_ESCAPED_OR_REAL_NEWLINE_RE = re.compile(r"\n|\\n")
_STREAM_BUDGET = 2000
_STDOUT_PREFIX = "stdout: "
_STDERR_PREFIX = "stderr: "
_NO_OUTPUT = "no stdout or stderr"
_UNTRUSTED_RESPONSE = "<untrusted_response>"
_BLOCK_END_RE = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ (?:job|voice_run)=|"
    r"(?:ProcessRuntimeError|RuntimeValidationError): |"
    r"<untrusted_response>|"
    r".*/opt/alk-venv/"
)
_CHAINED_TRACEBACK_RE = re.compile(
    r"(?:During handling of the above exception, another exception occurred|"
    r"The above exception was the direct cause of the following exception):$"
)
_JSON_STRING_END_RE = re.compile(r'(?<!\\)(?:\\\\)*"(?=\s*(?:,\s*"|\}))')
_JSON_ESCAPE_RE = re.compile(r'\\(["\\n])')
_JSON_STRING_OPEN_RE = re.compile(r'"(?:[A-Za-z]+: )?$')

# Processes added and owned by ALK itself (from ALK bundle_v2.DOOR_PROCESSES).
_HARNESS_OWNED_PROCESSES: frozenset[str] = frozenset(
    {"tool-proxy", "world-door", "mcp-toolbox"}
)
_SPAWN_FAILED_PROCESS_RE = re.compile(r"\bspawn_failed \(([^)]+)\)")
_PERMISSION_DENIED_RE = re.compile(
    r"\[Errno 13\] Permission denied|Permission denied \(os error 13\)|\bEACCES\b"
)
_HARNESS_MANAGED_PATH_RE = re.compile(
    r"(?:(?<![\w/])(?:/work/runtime-validation-[^/\s'\"`)\]]+/|/work/authoring/|/opt/alk-venv/)|(?<![A-Za-z0-9_])\.alk-runtime/)"
)
_BUILD_FAILED_PROCESS_RE = re.compile(r"\bbuild/build_failed \(([^)]+)\): ")
_SANDBOX_NETWORK_ERROR_RE = re.compile(
    r"NewConnectionError|Max retries exceeded|Temporary failure in name resolution|"
    r"ConnectTimeout|ProxyError|\bEAI_AGAIN\b|\bETIMEDOUT\b|\bECONNREFUSED\b|\bENOTFOUND\b",
    re.IGNORECASE,
)


def _has_harness_permission_denied(text: str) -> bool:
    for line in text.splitlines():
        if _PERMISSION_DENIED_RE.search(line) and _HARNESS_MANAGED_PATH_RE.search(line):
            return True
    return False


def harness_owned_failure(failure: Mapping[str, Any] | None) -> bool:
    """Return True when ``failure`` shows a harness-owned process failure or a
    permission error on a harness-managed sandbox path."""
    if not isinstance(failure, Mapping) or not failure:
        return False
    from simulate.services.harness_versioning.validation import _OWNED_PROCESSES

    owned_processes = _HARNESS_OWNED_PROCESSES | _OWNED_PROCESSES
    details_raw = failure.get("details")
    details: Mapping[str, Any] = details_raw if isinstance(details_raw, Mapping) else {}
    harness_failure_raw = details.get("harness_failure")
    harness_failure: Mapping[str, Any] = (
        harness_failure_raw if isinstance(harness_failure_raw, Mapping) else {}
    )
    process = str(harness_failure.get("process") or "").strip()
    if process in _HARNESS_OWNED_PROCESSES:
        return True
    if (
        process in _OWNED_PROCESSES
        and str(harness_failure.get("code") or "").strip() != "seed_failed"
    ):
        return True

    message = str(failure.get("message") or "")
    if message:
        for match in _SPAWN_FAILED_PROCESS_RE.finditer(message):
            if match.group(1).strip() in owned_processes:
                return True

    texts: list[str] = [message]
    for key in ("guest_log_tail", "process_logs"):
        val = details.get(key)
        if isinstance(val, str) and val:
            texts.append(val)
        elif isinstance(val, Mapping):
            texts.extend(str(item) for item in val.values() if isinstance(item, str))
    return any(_has_harness_permission_denied(text) for text in texts if text)


def agent_build_failure(message: str, log_tail: str | None = None) -> bool:
    """Return True when ``message`` reports a customer-process dependency install failure
    without sandbox network/DNS errors in ``message`` or ``log_tail``."""
    if not message:
        return False
    match = _BUILD_FAILED_PROCESS_RE.search(message)
    if match is None:
        return False
    process = match.group(1).strip()
    if not process or _harness_process(process):
        return False
    combined = f"{message}\n{log_tail}" if log_tail else message
    return _SANDBOX_NETWORK_ERROR_RE.search(combined) is None


def _harness_process(name: str) -> bool:
    from simulate.services.harness_versioning.validation import _OWNED_PROCESSES

    return name in _OWNED_PROCESSES or name in _HARNESS_OWNED_PROCESSES


_WORLD_SEED_FAILURE_CODES: frozenset[str] = frozenset(
    {"seed_failed", "generic_world_import_failed"}
)
_GENERIC_WORLD_IMPORT_LINE_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*Error:\s*)?generic_world_import_failed:\s*(.*)$"
)
_PSQL_ERROR_RE = re.compile(r"psql:.*ERROR:\s+.*")
_SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SEED_TARGET_AT_RE = re.compile(
    r"\bat\s+(?:[A-Za-z_][A-Za-z0-9_]*\.)?"
    r"([A-Za-z_][A-Za-z0-9_]{0,63})\.([A-Za-z_][A-Za-z0-9_]{0,63})\b"
)
_SEED_TABLE_KV_RE = re.compile(r"\btable[=:]\s*([A-Za-z_][A-Za-z0-9_]{0,63})\b")
_SEED_COLUMN_KV_RE = re.compile(r"\bcolumn[=:]\s*([A-Za-z_][A-Za-z0-9_]{0,63})\b")
_SEED_REASON_RE = re.compile(r"\breason=([a-z][a-z0-9_]{0,63})\b")
_SEED_REASON_PHRASES: Mapping[str, str] = {
    "timestamp_value_invalid": "has a value that isn't a timestamp",
    "date_value_invalid": "has a value that isn't a valid date",
    "integer_value_invalid": "has a value that isn't an integer",
    "number_value_invalid": "has a value that isn't a number",
    "boolean_value_invalid": "has a value that isn't a boolean",
    "json_value_invalid": "has a value that isn't valid JSON",
    "uuid_value_invalid": "has a value that isn't a valid UUID",
    "null_not_allowed": "is missing a required value",
    "foreign_key_missing": "references a row that doesn't exist",
    "duplicate_key": "has a duplicate value",
    "value_shape_mismatch": "has a value that doesn't match the expected column type",
}


def _is_valid_sql_identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(_SQL_IDENTIFIER_RE.match(value))


def _flatten_log_value(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, Mapping):
        return "\n".join(str(v) for v in val.values() if isinstance(v, str) and v)
    return ""


def is_authoring_validation_code(code: str | None) -> bool:
    return (
        code == AUTHORING_VALIDATION_FAILED or (code or "") in _WORLD_SEED_FAILURE_CODES
    )


def authoring_validation_log_tail(failure: Mapping[str, Any]) -> str:
    raw_details = failure.get("details")
    details: Mapping[str, Any] = raw_details if isinstance(raw_details, Mapping) else {}
    return "\n".join(
        part
        for part in (
            _flatten_log_value(details.get("process_logs")),
            _flatten_log_value(details.get("guest_log_tail")),
        )
        if part
    )


def failure_seed_texts(failure: Mapping[str, Any]) -> list[str]:
    """Return the canonical ordered text sources scanned for world seed failures."""
    raw_details = failure.get("details")
    details: Mapping[str, Any] = raw_details if isinstance(raw_details, Mapping) else {}
    raw_hf = details.get("harness_failure")
    harness_failure: Mapping[str, Any] = raw_hf if isinstance(raw_hf, Mapping) else {}
    return [
        text
        for text in (
            _flatten_log_value(details.get("process_logs")),
            str(harness_failure.get("message") or ""),
            str(harness_failure.get("detail") or ""),
            str(failure.get("message") or ""),
            _flatten_log_value(details.get("guest_log_tail")),
        )
        if text
    ]


def seed_known_causes() -> frozenset[str]:
    """Return the closed union of causes that preempt world seed classification."""
    from simulate.services.harness_build_diagnosis import _CAUSE_DIAGNOSES

    return frozenset(
        set(_CAUSE_DIAGNOSES) | set(_PLATFORM_CAUSE_MAP) | set(_GUEST_V1_CAUSE_MAP)
    )


def seed_preempted_by_cause(
    cause: str | None = None,
    guest: GuestFailureRecord | None = None,
) -> bool:
    """Return True when a known failure cause or guest reason takes precedence
    over world seed classification."""
    known_causes = seed_known_causes()
    if (cause or "").strip() in known_causes:
        return True
    if guest is not None:
        if guest.reason_code not in (None, "repair_exhausted"):
            return True
        if (guest.cause or "").strip() in known_causes:
            return True
    return False


def _strip_agent_suffixes(line: str) -> tuple[str, bool]:
    from simulate.services.harness_versioning.validation import _AGENT_OUTPUT

    saw_agent_output = _AGENT_OUTPUT in line
    cleaned = line.split(_AGENT_OUTPUT, 1)[0]
    cleaned = cleaned.split(_GUEST_CAUSE_AGENT_SUFFIX, 1)[0]
    return cleaned.strip(), saw_agent_output


def _is_owned_canonical_seed_detail(detail: str) -> bool:
    from simulate.services.harness_versioning.validation import (
        _CANONICAL_SEED,
        _OWNED_SEED_DIAGNOSTICS,
    )

    cleaned, _ = _strip_agent_suffixes(detail)
    if not cleaned.startswith(_CANONICAL_SEED):
        return False
    diagnostics = set(cleaned.removeprefix(_CANONICAL_SEED).split(", "))
    return diagnostics <= _OWNED_SEED_DIAGNOSTICS


def _match_seed_candidate(candidate: str) -> tuple[str, str | None, bool]:
    from simulate.services.harness_versioning.validation import (
        _ENDING_PHASE,
        _PHASE_LINE,
        _TYPED,
    )

    if not candidate:
        return "none", None, False

    candidates = [candidate]
    if ": " in candidate:
        prefix, rest = candidate.split(": ", 1)
        if "/" not in prefix and not prefix.endswith("Error") and not prefix.isupper():
            candidates.append(rest.strip())

    for item in candidates:
        phase = _PHASE_LINE.fullmatch(item)
        if phase is not None:
            if phase.group(1) != _ENDING_PHASE:
                return "non_ending_phase", None, False
            rest_item = phase.group(2).strip()
            typed = _TYPED.fullmatch(rest_item)
            if typed is not None:
                line_code, _process, detail = typed.groups()
                if line_code in _WORLD_SEED_FAILURE_CODES:
                    return "seed", detail.strip(), True
                return "other_terminal", None, True
            generic = _GENERIC_WORLD_IMPORT_LINE_RE.fullmatch(rest_item)
            if generic is not None:
                return "seed", generic.group(1).strip(), True
            return "other_terminal", None, True

        typed = _TYPED.fullmatch(item)
        if typed is not None:
            line_code, process, detail = typed.groups()
            if line_code in _WORLD_SEED_FAILURE_CODES:
                return "seed", detail.strip(), False
            if item.startswith("ProcessRuntimeError: ") or process is not None:
                return "other_terminal", None, False

        generic = _GENERIC_WORLD_IMPORT_LINE_RE.fullmatch(item)
        if generic is not None:
            return "seed", generic.group(1).strip(), False

    return "none", None, False


def _scan_text_for_terminal_seed(text: str) -> tuple[str, str | None]:
    if not text:
        return "none", None

    last_status = "none"
    last_detail: str | None = None
    for raw_line in text.splitlines():
        cleaned, saw_agent_output = _strip_agent_suffixes(raw_line)
        kind, detail, is_ending_phase = _match_seed_candidate(cleaned)
        if kind == "seed":
            last_status = "seed"
            last_detail = detail
        elif kind == "other_terminal":
            last_status = "other_terminal"
            last_detail = None
        if is_ending_phase or saw_agent_output:
            break
    return last_status, last_detail


def _pre_agent_output_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned, saw_agent_output = _strip_agent_suffixes(raw_line)
        if cleaned:
            lines.append(cleaned)
        if saw_agent_output:
            break
    return lines


def parse_world_seed_failure(
    *texts: str,
    harness_failure: Mapping[str, Any] | None = None,
    code: str | None = None,
) -> dict[str, str] | None:
    """Detect terminal world seed/import failures and extract closed fields."""
    hf_code = (
        str(harness_failure.get("code") or "").strip()
        if isinstance(harness_failure, Mapping)
        else ""
    )
    hf_detail = (
        str(
            harness_failure.get("detail") or harness_failure.get("message") or ""
        ).strip()
        if isinstance(harness_failure, Mapping)
        else ""
    )

    seed_detail: str | None = None
    saw_other_terminal = False
    for text in texts:
        if not text:
            continue
        status, detail = _scan_text_for_terminal_seed(text)
        if status == "other_terminal":
            saw_other_terminal = True
        elif status == "seed" and seed_detail is None:
            seed_detail = detail

    structured_seed = (
        code or ""
    ) in _WORLD_SEED_FAILURE_CODES or hf_code in _WORLD_SEED_FAILURE_CODES
    if saw_other_terminal and not structured_seed:
        return None

    if seed_detail is None:
        if not structured_seed:
            return None
        if hf_code in _WORLD_SEED_FAILURE_CODES and hf_detail:
            seed_detail, _ = _strip_agent_suffixes(hf_detail)
        else:
            seed_detail = ""

    pre_agent_lines: list[str] = []
    for text in texts:
        if text:
            pre_agent_lines.extend(_pre_agent_output_lines(text))
    if hf_detail:
        hf_cleaned, _ = _strip_agent_suffixes(hf_detail)
        if hf_cleaned:
            pre_agent_lines.append(hf_cleaned)

    if seed_detail and (
        _is_owned_canonical_seed_detail(seed_detail)
        or _PSQL_ERROR_RE.search(seed_detail) is not None
    ):
        return None
    if any(
        _is_owned_canonical_seed_detail(line) or _PSQL_ERROR_RE.search(line) is not None
        for line in pre_agent_lines
    ):
        return None

    fields: dict[str, str] = {}
    if seed_detail:
        target_match = _SEED_TARGET_AT_RE.search(seed_detail)
        if target_match is not None:
            table, column = target_match.group(1), target_match.group(2)
            if _is_valid_sql_identifier(table) and _is_valid_sql_identifier(column):
                fields["table"] = table
                fields["column"] = column
        else:
            table_match = _SEED_TABLE_KV_RE.search(seed_detail)
            col_match = _SEED_COLUMN_KV_RE.search(seed_detail)
            if table_match is not None and col_match is not None:
                table, column = table_match.group(1), col_match.group(1)
                if _is_valid_sql_identifier(table) and _is_valid_sql_identifier(column):
                    fields["table"] = table
                    fields["column"] = column

        reason_match = _SEED_REASON_RE.search(seed_detail)
        if reason_match is not None:
            reason_token = reason_match.group(1)
            if reason_token in _SEED_REASON_PHRASES:
                fields["seed_reason"] = reason_token
        elif "value_shape_mismatch" in seed_detail:
            fields["seed_reason"] = "value_shape_mismatch"
    return fields


def _escaped_block(rest: str) -> str:
    closing = _JSON_STRING_END_RE.search(rest)
    if closing is not None:
        rest = rest[: closing.end() - 1]
    return _JSON_ESCAPE_RE.sub(
        lambda found: "\n" if found.group(1) == "n" else found.group(1), rest
    )


def _ends_block(line: str) -> bool:
    return bool(
        _BLOCK_END_RE.match(line)
        or _BUILD_FAILED_PROCESS_RE.search(line)
        or _SUBMITTED_COMMAND_EXITED_RE.search(line)
    )


def _stream_continues(
    lines: list[str], index: int, stream: str, used: int, previous: str
) -> bool:
    following = next((line for line in lines[index:] if line.strip()), "")
    if _CHAINED_TRACEBACK_RE.match(following) or _CHAINED_TRACEBACK_RE.match(previous):
        return True
    if stream != "stdout":
        return False
    for line in lines[index:]:
        if line.startswith(_STDERR_PREFIX):
            return True
        used += len(line) + 1
        if _ends_block(line) or used > _STREAM_BUDGET // 2:
            return False
    return False


def _raw_block(first: str, lines: list[str], index: int) -> tuple[str, int]:
    if first == _NO_OUTPUT:
        return first, index
    start = index
    block = [first]
    last_stream = 0
    stream = "stderr" if first.startswith(_STDERR_PREFIX) else "stdout"
    with_stdout = stream == "stdout"
    used = len(first) - len(_STDOUT_PREFIX) + 1
    ended = False
    while index < len(lines):
        line, suffix, _ = lines[index].partition(_GUEST_CAUSE_AGENT_SUFFIX)
        if line.startswith(_UNTRUSTED_RESPONSE):
            ended = True
            break
        if _ends_block(line):
            break
        if (
            stream == "stdout"
            and line.startswith(_STDERR_PREFIX)
            and used <= _STREAM_BUDGET // 2 + 1
        ):
            stream, used = "stderr", len(line) - len(_STDERR_PREFIX) + 1
            last_stream = len(block)
        else:
            previous = next((kept for kept in reversed(block) if kept.strip()), "")
            if not line.strip() and not _stream_continues(
                lines, index + 1, stream, used, previous
            ):
                ended = True
                break
            budget = (
                _STREAM_BUDGET // 2
                if stream == "stderr" and with_stdout
                else _STREAM_BUDGET
            )
            if used + len(line) + 1 > budget + 1:
                break
            used += len(line) + 1
        block.append(line)
        index += 1
        if suffix:
            ended = True
            break
    if not ended:
        block = block[: last_stream + 1]
        index = start + last_stream
    return "\n".join(block), index


def _customer_output(*texts: str) -> tuple[list[str], list[str]]:
    blocks: list[str] = []
    builds: list[str] = []
    for text in texts:
        lines = text.splitlines()
        index = 0
        while index < len(lines):
            line, suffix, _ = lines[index].partition(_GUEST_CAUSE_AGENT_SUFFIX)
            index += 1
            command = _SUBMITTED_COMMAND_EXITED_RE.search(line)
            if command is not None:
                rest = line[command.end() :]
                if "\\n" in rest or _JSON_STRING_OPEN_RE.search(
                    line[: command.start()]
                ):
                    blocks.append(_escaped_block(rest))
                elif suffix:
                    blocks.append(rest)
                else:
                    block, index = _raw_block(rest, lines, index)
                    blocks.append(block)
                continue
            build = _BUILD_FAILED_PROCESS_RE.search(line)
            process = build.group(1).strip() if build is not None else ""
            if build is not None and process and not _harness_process(process):
                builds.append(line[build.end() :])
    return blocks, builds


def provider_config_failure(
    message: str, log_tail: str | None = None
) -> tuple[str, dict[str, Any]] | None:
    """The public code and fields of an ALK provider configuration error in
    ``message``, or of an LLM, configuration or import error the customer's own
    process printed in ``message`` or ``log_tail``, or None."""
    if not message and not log_tail:
        return None
    for alk_code, public_code in _PROVIDER_CONFIG_CODES.items():
        if f"{alk_code}:" not in message:
            continue
        fields: dict[str, Any] = {}
        found = _CAPABILITY_CANDIDATES_RE.search(message)
        if public_code == "entrypoint_ambiguous" and found:
            names = (name.strip().strip("'\"") for name in found.group(1).split(","))
            fields["options"] = [name for name in names if name]
            # No HTTP capability at all: no public code fits, so it stays internal.
            if not fields["options"]:
                return None
        return public_code, validate_public_fields(fields)
    if any(
        _PROVIDER_REQUEST_RE.search(line) and _REJECTED_STATUS_RE.search(line)
        for line in _ESCAPED_OR_REAL_NEWLINE_RE.split(message)
    ):
        return "credentials_rejected", {}
    if _LLM_KEY_REJECTED_RE.search(message):
        return "credentials_rejected", {}
    commands, builds = _customer_output(message, log_tail or "")
    customer = [*commands, *builds]
    if any(
        _LLM_KEY_REJECTED_RE.search(part) or _LLM_MODEL_REFUSED_RE.search(part)
        for part in customer
    ):
        return "credentials_rejected", {}
    if any(_LLM_ENDPOINT_NOT_FOUND_RE.search(part) for part in customer):
        return "provider_endpoint_invalid", {}
    for part in customer:
        env_match = _RUNTIME_MISSING_ENV_RE.search(part)
        if env_match and _is_valid_env_name(env_match.group(1)):
            return "env_var_missing", validate_public_fields(
                {"name": env_match.group(1)}
            )
    if any(_AGENT_IMPORT_ERROR_RE.search(part) for part in commands):
        return "agent_crashed_on_start", {}
    return None


@dataclass(frozen=True)
class GuestToolBinding:
    name: str
    binding: str
    path: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class GuestFailureRecord:
    cause: str
    reason_code: str | None = None
    candidates: tuple[str, ...] = ()
    evidence: tuple[tuple[str, int], ...] = ()
    kit_version: str | None = None
    kit_sha: str | None = None
    name: str | None = None
    language: str | None = None
    tools: tuple[GuestToolBinding, ...] = ()


@dataclass(frozen=True)
class FailureVerdict:
    attribution: Attribution
    code: str
    fields: dict[str, Any]
    evidence_source: Literal["platform", "guest"]
    signature: str
    language: str | None = None


def attribution_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_FAILURE_ATTRIBUTION_ENABLED", False))


def viewer_audience(request_or_user: Any) -> Audience:
    user = getattr(request_or_user, "user", request_or_user)
    if getattr(user, "is_staff", False):
        return "staff"
    return "customer"


def new_incident_ref() -> str:
    """Return a customer-safe incident reference ``HX-`` + 8 Crockford base32 chars."""
    return "HX-" + "".join(secrets.choice(_CROCKFORD_BASE32) for _ in range(8))


def _is_valid_relative_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_LENGTH:
        return False
    if "\\" in value or "://" in value or not _SAFE_PATH_RE.fullmatch(value):
        return False
    if value.startswith("/") or value.startswith(("/work/", "/run/")):
        return False
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or not parsed.parts or ".." in parsed.parts:
        return False
    return True


def _is_valid_line(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= MAX_LINE_NUMBER
    )


def _is_valid_env_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_ENV_NAME_RE.fullmatch(value))


def _contains_secret_pattern(value: str) -> bool:
    return any(pat.search(value) for pat in _TEXT_SECRET_PATTERNS) or bool(
        _PEM_HEADER_RE.search(value)
    )


def _is_valid_tool_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(_TOOL_NAME_RE.fullmatch(value))
        and not _contains_secret_pattern(value)
    )


def _validate_tool_entry(item: Any) -> GuestToolBinding | None:
    if not isinstance(item, Mapping):
        return None
    name = item.get("name")
    binding = item.get("binding")
    if not isinstance(name, str) or not _is_valid_tool_name(name):
        return None
    if not isinstance(binding, str) or binding not in TOOL_BINDING_CODES:
        return None
    raw_line = item.get("line")
    line: int | None = None
    if raw_line is not None:
        if not isinstance(raw_line, int) or not _is_valid_line(raw_line):
            return None
        line = raw_line
    raw_path = item.get("path")
    path: str | None = None
    if raw_path is not None:
        if not isinstance(raw_path, str):
            return None
        if _is_valid_relative_path(raw_path) and not _contains_secret_pattern(raw_path):
            path = raw_path
        else:
            # Strip paths that fail _SAFE_PATH_RE (e.g. scoped npm packages, route
            # groups, or >128-char paths) without dropping the tool name or binding.
            line = None
    return GuestToolBinding(
        name=name,
        binding=binding,
        path=path,
        line=line,
    )


def _tool_entry_to_dict(entry: GuestToolBinding) -> dict[str, Any]:
    out: dict[str, Any] = {"name": entry.name, "binding": entry.binding}
    if entry.path is not None:
        out["path"] = entry.path
    if entry.line is not None:
        out["line"] = entry.line
    return out


def _parse_v2_tools(data: Mapping[str, Any]) -> tuple[GuestToolBinding, ...]:
    """Validate optional C1 v2 ``tools`` list; drop the whole list on any bad element."""
    raw_tools = data.get("tools")
    if raw_tools is None:
        return ()
    if not isinstance(raw_tools, list) or len(raw_tools) > MAX_TOOLS:
        return ()
    parsed: list[GuestToolBinding] = []
    for item in raw_tools:
        entry = _validate_tool_entry(item)
        if entry is None:
            return ()
        parsed.append(entry)
    return tuple(parsed)


def _canonical_safe_language(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return _SAFE_LANGUAGE_CANONICAL.get(value.strip().lower())


def strip_untrusted_public_keys(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Drop platform-reserved ``public_*`` and ``evidence_source`` keys from untrusted payloads."""
    if not isinstance(payload, Mapping):
        return {}
    return {k: v for k, v in payload.items() if k not in _UNTRUSTED_PUBLIC_KEYS}


def validate_public_fields(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and filter C3 ``public_failure.fields`` to closed keys and safe shapes."""
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, Any] = {}
    name = raw.get("name")
    if _is_valid_env_name(name):
        cleaned["name"] = name
    path = raw.get("path")
    if _is_valid_relative_path(path):
        cleaned["path"] = path
    line = raw.get("line")
    if _is_valid_line(line):
        cleaned["line"] = line
    options = raw.get("options")
    if isinstance(options, (list, tuple)):
        valid_options: list[str] = []
        for item in options:
            if len(valid_options) >= MAX_CANDIDATES:
                break
            if (
                _is_valid_relative_path(item)
                and not any(pat.search(item) for pat in _TEXT_SECRET_PATTERNS)
                and not _PEM_HEADER_RE.search(item)
            ):
                valid_options.append(item)
        if valid_options:
            cleaned["options"] = valid_options
    tools = raw.get("tools")
    if isinstance(tools, (list, tuple)):
        valid_tools: list[dict[str, Any]] = []
        for item in tools:
            if len(valid_tools) >= MAX_TOOLS:
                break
            entry = _validate_tool_entry(item)
            if entry is not None:
                valid_tools.append(_tool_entry_to_dict(entry))
        if valid_tools:
            cleaned["tools"] = valid_tools
    table = raw.get("table")
    column = raw.get("column")
    if _is_valid_sql_identifier(table) and _is_valid_sql_identifier(column):
        cleaned["table"] = table
        cleaned["column"] = column
    seed_reason = raw.get("seed_reason")
    if isinstance(seed_reason, str) and seed_reason in _SEED_REASON_PHRASES:
        cleaned["seed_reason"] = seed_reason
    return cleaned


def _parse_v2_reason(
    data: Mapping[str, Any],
) -> tuple[
    str | None,
    tuple[str, ...],
    tuple[tuple[str, int], ...],
    str | None,
    str | None,
]:
    """Validate C1 v2 ``reason`` and ``evidence``; drop the whole reason if any check fails."""
    reason = data.get("reason")
    if not isinstance(reason, Mapping):
        return None, (), (), None, None

    code = reason.get("code")
    owner = reason.get("owner")
    if not isinstance(code, str) or code not in REASON_ATTRIBUTION:
        return None, (), (), None, None
    if not isinstance(owner, str) or owner not in VALID_REPAIR_OWNERS:
        return None, (), (), None, None

    raw_candidates = reason.get("candidates")
    candidates: list[str] = []
    if raw_candidates is not None:
        if not isinstance(raw_candidates, list) or len(raw_candidates) > MAX_CANDIDATES:
            return None, (), (), None, None
        for item in raw_candidates:
            if code == "runtime_language_unsupported":
                canonical_lang = _canonical_safe_language(item)
                if canonical_lang is not None:
                    candidates.append(canonical_lang)
            elif code == "runtime_env_var_missing":
                if _is_valid_env_name(item):
                    candidates.append(item)
            elif code == "tool_not_bound":
                if _is_valid_relative_path(item):
                    candidates.append(item)
            else:
                if not _is_valid_relative_path(item):
                    return None, (), (), None, None
                candidates.append(item)

    raw_evidence = data.get("evidence")
    if raw_evidence is None:
        raw_evidence = reason.get("evidence")
    evidence: list[tuple[str, int]] = []
    if raw_evidence is not None:
        if not isinstance(raw_evidence, list) or len(raw_evidence) > MAX_EVIDENCE:
            return None, (), (), None, None
        for item in raw_evidence:
            if not isinstance(item, Mapping):
                return None, (), (), None, None
            epath = item.get("path")
            eline = item.get("line")
            if not _is_valid_line(eline):
                return None, (), (), None, None
            if not _is_valid_relative_path(epath):
                # Drop invalid evidence path (e.g. path containing spaces) without
                # discarding the entire FailureReason so customer copy still renders.
                continue
            if isinstance(epath, str) and isinstance(eline, int):
                evidence.append((epath, eline))

    # P1-5: ALK C1 encodes missing env var name in candidates[0] for runtime_env_var_missing
    # and safe display language in candidates[0] for runtime_language_unsupported.
    env_name = reason.get("name")
    validated_name = env_name if _is_valid_env_name(env_name) else None
    if validated_name is None and code == "runtime_env_var_missing" and candidates:
        if _is_valid_env_name(candidates[0]):
            validated_name = candidates[0]

    validated_language = _canonical_safe_language(reason.get("language"))
    if (
        validated_language is None
        and code == "runtime_language_unsupported"
        and candidates
    ):
        validated_language = _canonical_safe_language(candidates[0])

    return (
        code,
        tuple(candidates),
        tuple(evidence),
        validated_name,
        validated_language,
    )


def parse_guest_failure_record(raw: bytes) -> GuestFailureRecord | None:
    """Parse ``/run/futureagi/failure-cause.json`` (C1, v1 and v2, 8 KiB cap)."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None
    if len(raw) > MAX_FAILURE_CAUSE_BYTES:
        return None
    try:
        data = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    if "cause" not in data:
        return None
    raw_cause = data.get("cause")
    if raw_cause is not None and not isinstance(raw_cause, str):
        return None
    cause = raw_cause.strip() if isinstance(raw_cause, str) else ""

    kit_version_raw = data.get("kit_version")
    kit_version = (
        kit_version_raw.strip()
        if isinstance(kit_version_raw, str) and 0 < len(kit_version_raw.strip()) <= 64
        else None
    )
    kit_sha_raw = data.get("kit_sha")
    kit_sha = (
        kit_sha_raw.strip()
        if isinstance(kit_sha_raw, str) and 0 < len(kit_sha_raw.strip()) <= 64
        else None
    )

    schema_version = data.get("schema_version")
    if schema_version == 2:
        reason_code, candidates, evidence, name, language = _parse_v2_reason(data)
        tools = _parse_v2_tools(data)
        if not cause and reason_code is None:
            return None
        return GuestFailureRecord(
            cause=cause or "unknown",
            reason_code=reason_code,
            candidates=candidates,
            evidence=evidence,
            kit_version=kit_version,
            kit_sha=kit_sha,
            name=name,
            language=language,
            tools=tools,
        )

    # v1 (or future unknown schema_version): ignore extra keys; cause alone counts.
    if not cause:
        return None
    return GuestFailureRecord(
        cause=cause,
        reason_code=None,
        candidates=(),
        evidence=(),
        kit_version=kit_version,
        kit_sha=kit_sha,
    )


def _compute_signature(
    *,
    exit_code: int | None,
    platform_cause: str | None,
    reason_code: str | None,
    kit_version: str | None,
) -> str:
    payload = "|".join(
        [
            str(exit_code),
            platform_cause or "",
            reason_code or "",
            kit_version or "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _fields_from_guest(
    guest: GuestFailureRecord, extra_fields: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    raw: dict[str, Any] = dict(extra_fields or {})
    if guest.name and "name" not in raw:
        raw["name"] = guest.name
    elif (
        guest.reason_code == "runtime_env_var_missing"
        and guest.candidates
        and "name" not in raw
        and _is_valid_env_name(guest.candidates[0])
    ):
        raw["name"] = guest.candidates[0]
    if (
        guest.candidates
        and "options" not in raw
        and guest.reason_code
        not in ("runtime_env_var_missing", "runtime_language_unsupported")
    ):
        raw["options"] = list(guest.candidates)
    if guest.evidence:
        first_path, first_line = guest.evidence[0]
        raw.setdefault("path", first_path)
        raw.setdefault("line", first_line)
    if guest.tools and "tools" not in raw:
        raw["tools"] = [_tool_entry_to_dict(entry) for entry in guest.tools]
    return validate_public_fields(raw)


def _language_from_guest(guest: GuestFailureRecord) -> str | None:
    if guest.language:
        return _canonical_safe_language(guest.language)
    if guest.reason_code == "runtime_language_unsupported" and guest.candidates:
        return _canonical_safe_language(guest.candidates[0])
    return None


def _harness_failure_dict(failure: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(failure, Mapping):
        return {}
    raw_details = failure.get("details")
    details: Mapping[str, Any] = raw_details if isinstance(raw_details, Mapping) else {}
    raw_hf = details.get("harness_failure")
    return raw_hf if isinstance(raw_hf, Mapping) else {}


_BUNDLE_AUTHOR_ERROR_RE = re.compile(r"^BundleAuthorError:")


def _is_bundle_author_error(harness_failure: Mapping[str, Any]) -> bool:
    """Return True when ``harness_failure`` reports an ALK ``BundleAuthorError``
    as its own exception prefix with no running process recorded (never matching
    customer stdout/suffixes; billing remains D3-safe because ``evidence_source``
    stays ``guest`` and ``charge_waived`` stays ``False``)."""
    if harness_failure.get("process") is not None:
        return False
    for field in ("message", "detail"):
        raw = str(harness_failure.get(field) or "")
        if not raw:
            continue
        cleaned, _ = _strip_agent_suffixes(raw)
        cleaned = cleaned.split(_UNTRUSTED_RESPONSE, 1)[0].lstrip()
        if _BUNDLE_AUTHOR_ERROR_RE.match(cleaned):
            return True
    return False


def agent_domain_failure(failure: Mapping[str, Any] | None) -> bool:
    """Return True when ``details.harness_failure`` explicitly reports
    ``domain == "agent"`` for an agent-runtime failure (excluding ALK's own
    ``BundleAuthorError`` authoring errors). Never reads top-level
    ``failure.domain`` (which platform steps use for e.g.
    ``agent_reading_crashed``) and never trusts ``domain == "harness"``."""
    harness_failure = _harness_failure_dict(failure)
    if str(harness_failure.get("domain") or "").strip() != "agent":
        return False
    if _is_bundle_author_error(harness_failure):
        return False
    return True


# Environment-domain codes that only ever attribute to USER_ACTIONABLE (always
# charged), so trusting them from details.harness_failure is D3-safe.
_SURFACE_MISMATCH_ENV_CODES: frozenset[str] = frozenset(
    {
        "desktop_environment_required",
        "browser_environment_required",
    }
)


def enrich_guest_from_failure_dict(
    guest: GuestFailureRecord | None,
    failure: Mapping[str, Any] | None = None,
) -> GuestFailureRecord | None:
    """Fill in a mapped guest cause/reason from ``details.harness_failure.code``
    when ``guest`` has no already-mapped reason or v1 cause. Trusts
    ``domain == "agent"`` and, for surface-mismatch codes only,
    ``domain == "environment"`` (never ``domain == "harness"``)."""
    harness_failure = _harness_failure_dict(failure)
    hf_domain = str(harness_failure.get("domain") or "").strip()
    hf_code = str(harness_failure.get("code") or "").strip() or None
    if not hf_code:
        return guest
    if hf_domain != "agent" and not (
        hf_domain == "environment" and hf_code in _SURFACE_MISMATCH_ENV_CODES
    ):
        return guest
    if guest is not None and (
        (
            guest.reason_code
            and guest.reason_code != "repair_exhausted"
            and guest.reason_code in REASON_ATTRIBUTION
        )
        or (guest.reason_code is None and guest.cause in _GUEST_V1_CAUSE_MAP)
    ):
        return guest
    if hf_code in REASON_ATTRIBUTION:
        if guest is None:
            return GuestFailureRecord(cause="unknown", reason_code=hf_code)
        return GuestFailureRecord(
            cause=guest.cause,
            reason_code=hf_code,
            candidates=guest.candidates,
            evidence=guest.evidence,
            kit_version=guest.kit_version,
            kit_sha=guest.kit_sha,
            name=guest.name,
            language=guest.language,
            tools=guest.tools,
        )
    if hf_code in _GUEST_V1_CAUSE_MAP:
        if guest is None:
            return GuestFailureRecord(cause=hf_code)
        return GuestFailureRecord(
            cause=hf_code,
            reason_code=None,
            candidates=guest.candidates,
            evidence=guest.evidence,
            kit_version=guest.kit_version,
            kit_sha=guest.kit_sha,
            name=guest.name,
            language=guest.language,
            tools=guest.tools,
        )
    return guest


class _Unset:
    pass


_UNSET = _Unset()


def _guest_from_failure_dict(
    failure: Mapping[str, Any],
    guest: GuestFailureRecord | None = None,
) -> GuestFailureRecord | None:
    """Resolve the effective guest record for ``failure``, honoring persisted
    ``reason_code``, ``guest_cause``, ``cause``, and ``details.harness_failure``."""
    raw_cause = str(failure.get("cause") or "").strip() or None
    raw_guest_cause = str(failure.get("guest_cause") or "").strip() or None
    effective_cause = (
        raw_cause if raw_cause and raw_cause != "unknown" else raw_guest_cause
    )
    reason_code = str(failure.get("reason_code") or "").strip() or None

    resolved = guest
    if resolved is None:
        if reason_code:
            resolved = GuestFailureRecord(
                cause=effective_cause or "unknown",
                reason_code=reason_code,
            )
        elif effective_cause:
            resolved = GuestFailureRecord(cause=effective_cause)
    else:
        resolved_cause = (
            resolved.cause
            if resolved.cause and resolved.cause != "unknown"
            else (effective_cause or resolved.cause)
        )
        resolved_reason = resolved.reason_code or reason_code
        if resolved_cause != resolved.cause or resolved_reason != resolved.reason_code:
            resolved = GuestFailureRecord(
                cause=resolved_cause,
                reason_code=resolved_reason,
                candidates=resolved.candidates,
                evidence=resolved.evidence,
                kit_version=resolved.kit_version,
                kit_sha=resolved.kit_sha,
                name=resolved.name,
                language=resolved.language,
                tools=resolved.tools,
            )
    return enrich_guest_from_failure_dict(resolved, failure)


def seed_decision(
    failure: Mapping[str, Any] | None,
    guest: GuestFailureRecord | None = None,
    *,
    platform_cause: str | None = None,
    preflight_reason: str | None = None,
    exit_code: int | None = None,
    harness_owned: bool = False,
) -> dict[str, str] | None:
    """Single decision point for world starting-data seed/import classification.

    Applies all gates in one place so attribution, build diagnosis, and the hosted
    harness gateway always agree: code gate, exit/preflight/platform-infra/harness
    ownership guards, cause/guest preemption, provider-config precedence, and
    ordered ``failure_seed_texts`` parsing.
    """
    if not isinstance(failure, Mapping) or not failure:
        return None
    raw_exit_code = failure.get("exit_code")
    effective_exit_code = (
        exit_code
        if exit_code is not None
        else (
            raw_exit_code
            if isinstance(raw_exit_code, int) and not isinstance(raw_exit_code, bool)
            else None
        )
    )
    if effective_exit_code == 2:
        return None

    raw_code = str(failure.get("code") or "").strip() or None
    if not is_authoring_validation_code(raw_code):
        return None

    raw_preflight = (
        preflight_reason
        if preflight_reason is not None
        else (str(failure.get("preflight_reason") or "").strip() or None)
    )
    if raw_preflight:
        return None
    if platform_cause in _PLATFORM_INFRA_CAUSES:
        return None
    if harness_owned or harness_owned_failure(failure):
        return None

    raw_cause = str(failure.get("cause") or "").strip() or None
    effective_guest = _guest_from_failure_dict(failure, guest)
    if seed_preempted_by_cause(platform_cause, effective_guest):
        return None
    if seed_preempted_by_cause(raw_cause, None):
        return None

    raw_message = str(failure.get("message") or "")
    log_tail = authoring_validation_log_tail(failure)
    if provider_config_failure(raw_message, log_tail) is not None:
        return None

    return parse_world_seed_failure(
        *failure_seed_texts(failure),
        harness_failure=_harness_failure_dict(failure) or None,
        code=raw_code,
    )


def attribute(
    *,
    exit_code: int | None,
    platform_cause: str | None,
    guest: GuestFailureRecord | None,
    preflight_reason: str | None,
    fields: Mapping[str, Any] | None = None,
    message: str | None = None,
    log_tail: str | None = None,
    harness_owned: bool = False,
    agent_domain: bool = False,
    code: str | None = None,
    failure: Mapping[str, Any] | None = None,
    seed_fields: Mapping[str, Any] | None | _Unset = _UNSET,
) -> FailureVerdict:
    """Compute a deterministic FailureVerdict following D1/D3 precedence.
    ``message`` (and optional ``log_tail``) is an authoring validation failure's
    text, read for provider configuration and dependency install errors ALK only
    reports there."""
    reason_code = guest.reason_code if guest is not None else None
    kit_version = guest.kit_version if guest is not None else None
    signature = _compute_signature(
        exit_code=exit_code,
        platform_cause=platform_cause,
        reason_code=reason_code,
        kit_version=kit_version,
    )
    clean_fields = validate_public_fields(fields)

    # 1a. Truly platform-observed infrastructure (sandbox lost/disappeared, provider API
    # error, storage/archive error, TTL/timeout, isolation unavailable) -> PI + platform evidence.
    if platform_cause in _PLATFORM_INFRA_CAUSES:
        return FailureVerdict(
            attribution=Attribution.PLATFORM_INTERNAL,
            code="internal_error",
            fields={},
            evidence_source="platform",
            signature=signature,
        )

    # Pre-check customer-fixable authoring validation errors (provider config,
    # world seed failures, or customer dependency install failures) so Step 1b's
    # bare nonzero-exit guard does not swallow them when ALK exits 78 without a
    # structured guest record.
    decided: Mapping[str, Any] | None
    if isinstance(seed_fields, _Unset):
        seed_failure: Mapping[str, Any] | None = (
            failure
            if failure is not None
            else (
                {"code": code, **({"message": message} if message else {})}
                if code
                else None
            )
        )
        decided = seed_decision(
            seed_failure,
            guest,
            platform_cause=platform_cause,
            preflight_reason=preflight_reason,
            exit_code=exit_code,
            harness_owned=harness_owned,
        )
    else:
        decided = seed_fields
    seed_config: tuple[str, dict[str, Any]] | None = (
        ("world_seed_failed", validate_public_fields(decided))
        if decided is not None
        else None
    )
    can_check_authoring_text = (
        exit_code != 2
        and not harness_owned
        and bool(message or log_tail)
        and (guest is None or guest.reason_code in (None, "repair_exhausted"))
    )
    authoring_config = (
        (
            provider_config_failure(message or "", log_tail)
            if can_check_authoring_text
            else None
        )
        or seed_config
        or (
            ("dependency_install_failed", {})
            if can_check_authoring_text and agent_build_failure(message or "", log_tail)
            else None
        )
    )

    # 1b. Bare guest nonzero exit (including exit 2 or crash with no failure record and
    # no platform-observed infra cause): still PI (D1: never misblame user, log incident
    # + Sentry), but evidence_source="guest" so a user process cannot kill the harness
    # for a free waived build (D3).
    if exit_code == 2 or (
        exit_code is not None
        and exit_code != 0
        and guest is None
        and platform_cause is None
        and preflight_reason is None
        and not agent_domain
        and authoring_config is None
    ):
        return FailureVerdict(
            attribution=Attribution.PLATFORM_INTERNAL,
            code="internal_error",
            fields={},
            evidence_source="guest",
            signature=signature,
        )

    # 2. Platform preflight reason (PLAT-2).
    if preflight_reason:
        mapped = _PREFLIGHT_REASON_MAP.get(preflight_reason)
        if mapped is not None:
            attr, pub_code = mapped
            return FailureVerdict(
                attribution=attr,
                code=pub_code,
                fields=clean_fields,
                evidence_source="platform",
                signature=signature,
            )
        return FailureVerdict(
            attribution=Attribution.PLATFORM_INTERNAL,
            code="internal_error",
            fields={},
            evidence_source="platform",
            signature=signature,
        )

    # 3. Platform FailureCause with a fixed mapping.
    if platform_cause and platform_cause in _PLATFORM_CAUSE_MAP:
        attr, pub_code = _PLATFORM_CAUSE_MAP[platform_cause]
        return FailureVerdict(
            attribution=attr,
            code=pub_code,
            fields=clean_fields,
            evidence_source="platform",
            signature=signature,
        )

    # 3a. Harness-owned process or sandbox-path permission failure -> PI with guest
    # evidence (D1: never misblame user; D3: still not auto-waived since evidence is guest).
    if harness_owned:
        return FailureVerdict(
            attribution=Attribution.PLATFORM_INTERNAL,
            code="internal_error",
            fields={},
            evidence_source="guest",
            signature=signature,
        )

    # 3b. A provider configuration error or customer dependency install failure is
    # the user's to fix. Never waived, so a guest-written message cannot earn a
    # free build (D3).
    if authoring_config is not None:
        return FailureVerdict(
            attribution=Attribution.USER_ACTIONABLE,
            code=authoring_config[0],
            fields=authoring_config[1],
            evidence_source="guest",
            signature=signature,
        )

    # 4. Guest reason code in the C2 registry (or v1 guest cause fallback).
    if guest is not None:
        if (
            guest.reason_code
            and guest.reason_code in REASON_ATTRIBUTION
            and not (
                guest.reason_code == "repair_exhausted"
                and agent_domain
                and not harness_owned
            )
        ):
            return FailureVerdict(
                attribution=REASON_ATTRIBUTION[guest.reason_code],
                code=PUBLIC_CODE_FOR_REASON[guest.reason_code],
                fields=_fields_from_guest(guest, fields),
                evidence_source="guest",
                signature=signature,
                language=_language_from_guest(guest),
            )
        if guest.reason_code is None and guest.cause in _GUEST_V1_CAUSE_MAP:
            attr, pub_code = _GUEST_V1_CAUSE_MAP[guest.cause]
            return FailureVerdict(
                attribution=attr,
                code=pub_code,
                fields=_fields_from_guest(guest, fields),
                evidence_source="guest",
                signature=signature,
                language=_language_from_guest(guest),
            )

    # 4b. Guest failure record explicitly reporting domain="agent" (never trusts
    # domain="harness", and never overrides harness_owned from step 3a).
    if agent_domain and not harness_owned:
        return FailureVerdict(
            attribution=Attribution.USER_ACTIONABLE,
            code="agent_crashed_on_start",
            fields={},
            evidence_source="guest",
            signature=signature,
        )

    # 5. Anything else -> platform_internal (D1).
    # Never waive charges on an unclassified fallback (D3).
    return FailureVerdict(
        attribution=Attribution.PLATFORM_INTERNAL,
        code="internal_error",
        fields={},
        evidence_source="guest",
        signature=signature,
    )


def _expected_shape_for(
    tools: Sequence[Mapping[str, Any]],
    *,
    path: str | None = None,
) -> str:
    paths = [
        item["path"]
        for item in tools
        if isinstance(item.get("path"), str) and item["path"]
    ]
    if path:
        paths.append(path)
    for item_path in paths:
        lower = item_path.lower()
        if lower.endswith(
            (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
        ):
            return EXPECTED_SHAPE["node"]
        if lower.endswith(".py"):
            return EXPECTED_SHAPE["python"]
    for item in tools:
        if item.get("binding") in ("started_as_script", "import_failed"):
            return EXPECTED_SHAPE["python"]
    return EXPECTED_SHAPE["default"]


def render_code_sentence(
    code: str,
    fields: Mapping[str, Any] | None = None,
    *,
    language: str | None = None,
) -> str:
    """Render the platform-owned C4 sentence for ``code`` using validated closed fields only."""
    safe_fields = validate_public_fields(fields)
    if code == "language_unsupported":
        if language and language in _SAFE_LANGUAGE_NAMES:
            return COPY[code].format(language=language)
        return "We can build Python and Node.js agents; this repo uses an unsupported language."
    if code == "entrypoint_ambiguous":
        options = safe_fields.get("options")
        if options:
            return COPY[code].format(options=", ".join(options))
        return "We couldn't tell which way to start your agent."
    if code == "tool_not_bound":
        tools = safe_fields.get("tools")
        shape = _expected_shape_for(
            tools if isinstance(tools, list) else (),
            path=safe_fields.get("path"),
        )
        if isinstance(tools, list) and tools:
            rendered_items: list[str] = []
            for entry in tools:
                words = BINDING_WORDS[entry["binding"]]
                tpath = entry.get("path")
                tline = entry.get("line")
                if tpath and tline is not None:
                    detail = f"{words}; {tpath}:{tline}"
                elif tpath:
                    detail = f"{words}; {tpath}"
                else:
                    detail = words
                rendered_items.append(f"{entry['name']} ({detail})")
            return (
                f"{COPY[code].format(count=len(rendered_items), items='; '.join(rendered_items))} "
                f"{shape}"
            )
        return f"The test world couldn't bind your agent's tools. {shape}"
    if code == "env_var_missing":
        name = safe_fields.get("name")
        path = safe_fields.get("path")
        line = safe_fields.get("line")
        if name and path and line is not None:
            return COPY[code].format(name=name, path=path, line=line)
        if name:
            return f"Your code reads {name}, but it isn't set."
        return "Your code needs an environment variable that isn't set."
    if code == "credentials_missing":
        name = safe_fields.get("name")
        if name:
            return COPY[code].format(name=name)
        return "A required credential wasn't provided."
    if code == "credentials_rejected":
        name = safe_fields.get("name")
        if name:
            return COPY[code].format(name=name)
        return "A credential was rejected by the provider."
    if code == "secret_in_repo":
        path = safe_fields.get("path")
        line = safe_fields.get("line")
        if path and line is not None:
            return COPY[code].format(path=path, line=line)
        return "A secret-looking value is committed in the repository. Remove it and rotate the key."
    if code == "world_seed_failed":
        table = safe_fields.get("table")
        column = safe_fields.get("column")
        reason_key = safe_fields.get("seed_reason")
        reason_phrase = (
            _SEED_REASON_PHRASES.get(reason_key)
            if isinstance(reason_key, str)
            else None
        )
        if table and column and reason_phrase:
            return (
                f"The world's starting data couldn't be loaded: "
                f"{table}.{column} {reason_phrase}. "
                f"Fix the starting data and rebuild."
            )
        if table and column:
            return (
                f"The world's starting data couldn't be loaded: "
                f"{table}.{column} has an invalid value. "
                f"Fix the starting data and rebuild."
            )
        return COPY[code]
    return COPY.get(code, "")


def _format_public_failure(
    *,
    failure: Mapping[str, Any] | None = None,
    attribution: Attribution,
    code: str,
    fields: Mapping[str, Any] | None,
    incident_ref: str | None,
    charge_waived: bool,
    has_open_question: bool = False,
    language: str | None = None,
    can_retry: bool = True,
) -> dict[str, Any]:
    clean_fields = validate_public_fields(fields)
    if code not in COPY:
        code = "internal_error"
    title = ATTRIBUTION_TITLES[attribution]

    if attribution == Attribution.OUTSIDE_SCOPE:
        sentence = render_code_sentence(code, clean_fields, language=language)
        message = (
            f"{sentence} Changing the repo won't fix this today."
            if sentence
            else "Changing the repo won't fix this today."
        )
        return {
            "attribution": str(attribution),
            "code": code,
            "title": title,
            "message": message,
            "fields": clean_fields,
            "actions": ["contact_support"],
            "incident_ref": None,
            "charge_waived": False,
            "retryable": False,
        }

    if attribution == Attribution.USER_ACTIONABLE:
        from simulate.services.harness_designs import CONTINUABLE

        sentence = (
            egress_blocked_message(blocked_hosts_from(failure))
            if code == EGRESS_BLOCKED
            else render_code_sentence(code, clean_fields, language=language)
        )
        message = sentence or "Check your agent repository and try again."
        if code in CONTINUABLE:
            title = (
                "Waiting for your answer"
                if code == "design_waiting"
                else "Paused before it finished"
            )
            actions = ["continue"]
            retryable_flag = False
        else:
            title = _CODE_TITLES.get(code, title)
            if has_open_question:
                actions = ["answer"]
            elif can_retry:
                actions = ["edit_source", "retry"]
            else:
                actions = ["edit_source"]
            retryable_flag = bool(can_retry)
        return {
            "attribution": str(attribution),
            "code": code,
            "title": title,
            "message": message,
            "fields": clean_fields,
            "actions": actions,
            "incident_ref": None,
            "charge_waived": False,
            "retryable": retryable_flag,
        }

    # PLATFORM_INTERNAL
    parts = [
        f"We've logged it as {incident_ref}."
        if incident_ref
        else "We've logged this issue."
    ]
    if charge_waived:
        parts.append("This won't count toward your usage.")
    if can_retry:
        parts.append("Retrying usually works.")
    actions = ["retry", "contact_support"] if can_retry else ["contact_support"]
    return {
        "attribution": str(Attribution.PLATFORM_INTERNAL),
        "code": code if code in COPY else "internal_error",
        "title": title,
        "message": " ".join(parts),
        "fields": clean_fields,
        "actions": actions,
        "incident_ref": incident_ref,
        "charge_waived": bool(charge_waived),
        "retryable": bool(can_retry),
    }


def _verdict_from_failure_dict(
    failure: Mapping[str, Any],
    *,
    exit_code: int | None = None,
) -> FailureVerdict:
    # Strip any untrusted platform-reserved keys before deriving a verdict.
    safe_failure = strip_untrusted_public_keys(failure)
    raw_exit_code = safe_failure.get("exit_code")
    effective_exit_code = (
        exit_code
        if exit_code is not None
        else (
            raw_exit_code
            if isinstance(raw_exit_code, int) and not isinstance(raw_exit_code, bool)
            else None
        )
    )
    raw_code = str(safe_failure.get("code") or "").strip() or None
    raw_cause = str(safe_failure.get("cause") or "").strip() or None
    raw_guest_cause = str(safe_failure.get("guest_cause") or "").strip() or None
    raw_preflight = str(safe_failure.get("preflight_reason") or "").strip() or None
    raw_fields = safe_failure.get("fields")
    fields = raw_fields if isinstance(raw_fields, Mapping) else None
    is_harness_owned = harness_owned_failure(safe_failure)
    is_agent_domain = agent_domain_failure(safe_failure)
    is_authoring_validation = is_authoring_validation_code(raw_code)

    guest: GuestFailureRecord | None = None
    reason_code = str(safe_failure.get("reason_code") or "").strip() or None
    if reason_code:
        effective_cause = (
            raw_cause
            if raw_cause and raw_cause != "unknown"
            else (raw_guest_cause or "unknown")
        )
        guest = GuestFailureRecord(
            cause=effective_cause,
            reason_code=reason_code,
        )
    elif raw_cause and raw_cause != "unknown":
        # Treat cause on a failure dict as a platform cause when it matches a fixed mapping,
        # unless it is a guest-reported cause overridden by a harness-owned failure.
        if raw_cause in _PLATFORM_CAUSE_MAP and not (
            is_harness_owned and raw_cause in _GUEST_V1_CAUSE_MAP
        ):
            return attribute(
                exit_code=effective_exit_code,
                platform_cause=raw_cause,
                guest=None,
                preflight_reason=raw_preflight,
                fields=fields,
            )
        guest = GuestFailureRecord(cause=raw_cause)
    elif raw_guest_cause and raw_guest_cause != "unknown":
        guest = GuestFailureRecord(cause=raw_guest_cause)

    platform_cause: str | None = None
    if raw_code in _PLATFORM_INFRA_CAUSES or (
        raw_code in _PLATFORM_CAUSE_MAP
        and not (is_harness_owned and raw_code in _GUEST_V1_CAUSE_MAP)
    ):
        platform_cause = raw_code
    elif raw_code in REASON_ATTRIBUTION and guest is None:
        guest = GuestFailureRecord(cause=raw_cause or "unknown", reason_code=raw_code)
    elif (
        raw_code in COPY
        and raw_code in _PREFLIGHT_REASON_MAP
        and raw_code != "internal_error"
        and not (is_harness_owned and raw_code in _GUEST_V1_CAUSE_MAP)
    ):
        # Direct PublicFailureCode stored on failure dict (e.g. from preflight or adaptation).
        return attribute(
            exit_code=effective_exit_code,
            platform_cause=None,
            guest=None,
            preflight_reason=raw_code,
            fields=fields,
        )
    elif safe_failure.get("domain") == "infrastructure":
        platform_cause = raw_code if raw_code in _PLATFORM_INFRA_CAUSES else None

    guest = enrich_guest_from_failure_dict(guest, safe_failure)

    return attribute(
        exit_code=effective_exit_code,
        platform_cause=platform_cause,
        guest=guest,
        preflight_reason=raw_preflight,
        fields=fields,
        message=(
            str(safe_failure.get("message") or "") if is_authoring_validation else None
        ),
        log_tail=(
            authoring_validation_log_tail(safe_failure)
            if is_authoring_validation
            else None
        ),
        harness_owned=is_harness_owned,
        agent_domain=is_agent_domain,
        failure=safe_failure,
    )


def _attempt_matches_failure(attempt: Any, failure: Mapping[str, Any]) -> bool:
    """Return True only when ``attempt`` actually produced ``failure``.

    Prevents a stale attempt from a prior retry cycle (e.g. attempt 1 failed with a
    platform fault and incident HX-A) from overriding a newer job-level launch or
    preflight failure set before a new attempt existed.
    """
    if attempt is None:
        return False
    attempt_state = getattr(attempt, "state", None)
    if attempt_state is not None and attempt_state != "failed":
        return False
    attempt_terminal = getattr(attempt, "terminal_failure", None)
    if not isinstance(attempt_terminal, Mapping) or not attempt_terminal:
        return False
    if not failure:
        return True
    if failure.get("code") is None and attempt_terminal.get("code"):
        return False
    for key in ("code", "domain", "stage", "message", "preflight_reason"):
        val = failure.get(key)
        if val and attempt_terminal.get(key) != val:
            return False
    return True


def _current_cycle_attempt(job: Any, attempt: Any) -> Any:
    """Return ``attempt`` only if it belongs to ``job``'s active attempt cycle."""
    if attempt is None:
        return None
    payload = getattr(job, "payload", None)
    metadata = payload.get("metadata") if isinstance(payload, Mapping) else None
    cycle_start = (
        metadata.get("attempt_cycle_start") if isinstance(metadata, Mapping) else None
    )
    if type(cycle_start) is int and cycle_start > 1:
        attempt_num = getattr(attempt, "attempt_number", None)
        if type(attempt_num) is int and attempt_num < cycle_start:
            return None
    return attempt


def public_failure_for_dict(
    failure: Mapping[str, Any] | None,
    *,
    attempt: Any = None,
    has_open_question: bool = False,
    can_retry: bool = True,
) -> dict[str, Any] | None:
    """Build C3 ``public_failure`` from a failure dictionary (and optional attempt)."""
    if not isinstance(failure, Mapping) or not failure:
        if attempt is None or not getattr(attempt, "failure_attribution", None):
            return None
        failure_dict: Mapping[str, Any] = (
            getattr(attempt, "terminal_failure", None) or {}
        )
        effective_attempt = attempt
    else:
        failure_dict = failure
        effective_attempt = (
            attempt if _attempt_matches_failure(attempt, failure_dict) else None
        )

    stored_attr = (
        getattr(effective_attempt, "failure_attribution", None)
        if effective_attempt is not None
        else None
    )
    stored_ref = (
        getattr(effective_attempt, "incident_ref", None)
        if effective_attempt is not None
        else None
    )
    attempt_terminal = (
        getattr(effective_attempt, "terminal_failure", None)
        if effective_attempt is not None
        else None
    )
    trusted_terminal = attempt_terminal if isinstance(attempt_terminal, Mapping) else {}

    if stored_attr in Attribution.values:
        attr = Attribution(stored_attr)
        # Only trust platform-written public_* / evidence_source metadata from the
        # attributed attempt's stored terminal_failure, never from an untrusted dict.
        evidence_source = trusted_terminal.get("evidence_source")
        pub_code = trusted_terminal.get("public_code")
        if not isinstance(pub_code, str) or pub_code not in COPY:
            derived = _verdict_from_failure_dict(failure_dict)
            pub_code = (
                derived.code
                if derived.attribution == attr
                else (
                    "internal_error"
                    if attr == Attribution.PLATFORM_INTERNAL
                    else derived.code
                )
            )
        raw_fields = trusted_terminal.get("public_fields")
        pub_language = _canonical_safe_language(trusted_terminal.get("public_language"))
        charge_waived = (
            attr == Attribution.PLATFORM_INTERNAL and evidence_source == "platform"
        )
        return _format_public_failure(
            failure=trusted_terminal,
            attribution=attr,
            code=pub_code,
            fields=raw_fields if isinstance(raw_fields, Mapping) else {},
            incident_ref=stored_ref if attr == Attribution.PLATFORM_INTERNAL else None,
            charge_waived=charge_waived,
            has_open_question=has_open_question,
            language=pub_language,
            can_retry=can_retry,
        )

    verdict = _verdict_from_failure_dict(failure_dict)
    # D3: Never claim charge_waived=True unless an attributed attempt explicitly
    # recorded PLATFORM_INTERNAL with platform evidence.
    return _format_public_failure(
        failure=failure_dict,
        attribution=verdict.attribution,
        code=verdict.code,
        fields=verdict.fields,
        incident_ref=(
            stored_ref if verdict.attribution == Attribution.PLATFORM_INTERNAL else None
        ),
        charge_waived=False,
        has_open_question=has_open_question,
        language=verdict.language,
        can_retry=can_retry,
    )


def _job_can_retry(job: Any) -> bool:
    """Whether the server would accept a build retry for ``job`` (mirrors ``retry_from``)."""
    from simulate.models import HostedHarnessJob

    if not isinstance(job, HostedHarnessJob):
        return True
    from simulate.services.harness_build_retry import retryable

    return bool(retryable(job))


def public_failure(
    job: Any, attempt: Any = None, *, can_retry: bool | None = None
) -> dict[str, Any] | None:
    """Build C3 ``status.public_failure`` for a harness job. Returns ``None`` when not failed."""
    if job is None:
        return None
    if attempt is None and getattr(job, "pk", None) is not None:
        attempts_mgr = getattr(job, "attempts", None)
        if attempts_mgr is not None:
            attempt = attempts_mgr.order_by("-attempt_number").first()
    attempt = _current_cycle_attempt(job, attempt)

    job_state = getattr(job, "state", None)
    job_failure = getattr(job, "failure", None)
    attempt_failure = (
        getattr(attempt, "terminal_failure", None) if attempt is not None else None
    )
    attempt_state = getattr(attempt, "state", None) if attempt is not None else None

    is_failed = (
        job_state == "failed"
        or bool(job_failure)
        or (attempt_state == "failed" and bool(attempt_failure))
    )
    if not is_failed:
        return None

    failure_dict: Mapping[str, Any] = (
        job_failure
        if isinstance(job_failure, Mapping) and job_failure
        else (attempt_failure if isinstance(attempt_failure, Mapping) else {})
    )
    resolved_can_retry = _job_can_retry(job) if can_retry is None else bool(can_retry)
    return public_failure_for_dict(
        failure_dict, attempt=attempt, can_retry=resolved_can_retry
    )


def public_sentence_for_code(
    code: str | None,
    fields: Mapping[str, Any] | None = None,
) -> str:
    """Return the C4 customer sentence for a receipt/failure code, falling back to internal_error."""
    if isinstance(code, str) and code:
        if code in _RECEIPT_FAILURE_COPY:
            return _RECEIPT_FAILURE_COPY[code]
        if code in COPY and code != "internal_error":
            return render_code_sentence(code, fields)
        if code in PUBLIC_CODE_FOR_REASON:
            mapped = PUBLIC_CODE_FOR_REASON[code]
            if mapped != "internal_error":
                return render_code_sentence(mapped, fields)
        if code in _PLATFORM_CAUSE_MAP:
            attr, mapped = _PLATFORM_CAUSE_MAP[code]
            if attr != Attribution.PLATFORM_INTERNAL and mapped != "internal_error":
                return render_code_sentence(mapped, fields)
    return ATTRIBUTION_TITLES[Attribution.PLATFORM_INTERNAL] + "."


def public_sentence_for_receipt_failure(
    failure: Mapping[str, Any] | None,
) -> str:
    """Return customer-safe copy for a per-trial receipt or grading failure (L4, L7)."""
    if not isinstance(failure, Mapping) or not failure:
        return ATTRIBUTION_TITLES[Attribution.PLATFORM_INTERNAL] + "."
    code = str(failure.get("code") or "").strip() or None
    if code == EGRESS_BLOCKED:
        return egress_blocked_message(blocked_hosts_from(failure))
    if code is not None and code in _RECEIPT_FAILURE_COPY:
        return _RECEIPT_FAILURE_COPY[code]
    return public_sentence_for_code(code)


def public_sentence_for_failure(
    failure: Mapping[str, Any] | None,
    *,
    attempt: Any = None,
) -> str:
    """Return the platform-owned customer message for a failure dict."""
    pub = public_failure_for_dict(failure, attempt=attempt)
    if pub and pub.get("message"):
        return str(pub["message"])
    return ATTRIBUTION_TITLES[Attribution.PLATFORM_INTERNAL] + "."


def sanitize_public_text(
    text: str,
    *,
    attempt_id: Any = None,
    limit: int = 2000,
) -> str:
    """Scrub secrets, internal paths, ALK module paths, and tracebacks from customer-visible text."""
    result = str(text or "")
    if not result:
        return ""

    # 1. Mask cached per-attempt redaction values from hosted_harness_diagnostics.
    if attempt_id is not None:
        cached = cached_attempt_redaction_values(attempt_id)
        if cached:
            for secret in _secret_fragments(cached):
                result = result.replace(secret, "[REDACTED]")

    # 2. Mask D7 secret patterns (copied from ALK public_material.py:23-31).
    result = _PEM_FULL_BLOCK_RE.sub("[REDACTED]", result)
    for pattern in _TEXT_SECRET_PATTERNS:
        result = pattern.sub("[REDACTED]", result)

    # 3. Strip internal sandbox paths, fi.alk.* module/file paths, and tracebacks.
    result = _TRACEBACK_BLOCK_RE.sub("[internal error omitted]\n", result)
    result = _TRACEBACK_WORD_RE.sub("[internal]", result)
    result = _INTERNAL_PATH_RE.sub("[path]", result)
    result = _ALK_MODULE_RE.sub("[internal]", result)
    result = _ALK_FILE_PATH_RE.sub("[internal]", result)

    # 4. Cap length.
    if limit > 0 and len(result) > limit:
        result = result[:limit]
    return result


def sanitize_payload_strings(
    value: Any,
    *,
    attempt_id: Any = None,
    limit: int = 2000,
) -> Any:
    """Recursively apply ``sanitize_public_text`` to all string values in a JSON-like structure."""
    if isinstance(value, str):
        return sanitize_public_text(value, attempt_id=attempt_id, limit=limit)
    if isinstance(value, dict):
        return {
            key: sanitize_payload_strings(val, attempt_id=attempt_id, limit=limit)
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [
            sanitize_payload_strings(item, attempt_id=attempt_id, limit=limit)
            for item in value
        ]
    return value
