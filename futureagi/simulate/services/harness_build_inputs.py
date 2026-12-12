"""Validate and apply user-supplied inputs to resume a parked environment build.

Every supplied input is validated structurally (required fields, env var syntax,
reserved prefixes, credential file ownership & JSON shape, connector configuration)
and live-probed against third-party providers via ``harness_provider`` before
any database state is mutated or a new sandbox is launched.

When agent-level credentials, env vars, credential files, or connection config are
supplied on a versioned agent, this module creates a **new** ``AgentVersion`` (never
mutating an existing version in place) and re-pins the build job to it so future runs
and environments inherit the validated configuration.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from django.db import DatabaseError, transaction
from django.utils import timezone

from simulate.credential_validation import check_credential_values
from simulate.models import HarnessCredentialFile, HostedHarnessJob
from simulate.services.connected_agent_config import (
    CONFIGURED_CONNECTORS,
    ConnectionFieldError,
    validate_connection,
)
from simulate.services.harness_build_checkpoint import (
    BUILD_USER_INPUTS_KEY,
    build_input_request_of,
)
from simulate.services.harness_credentials import (
    agent_version_secret_ref,
    mint_secret_refs,
)
from simulate.services.hosted_harness import HostedHarnessError

if TYPE_CHECKING:
    from accounts.models.user import User

logger = structlog.get_logger(__name__)

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_RESERVED_PREFIXES = ("SIMULATOR_", "ALK_", "FI_", "FUTUREAGI_", "DAYTONA_", "E2B_")
_RESERVED_EXACT = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "PWD",
        "SHELL",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "NODE_OPTIONS",
    }
)
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_PHONE_FIXED_NATIONAL_DIGITS = (("91", 10), ("1", 10))
_MAX_CHAT_CALL_TIMEOUT_SECONDS = 3300

_SENSITIVE_EXACT = frozenset(
    {
        "secret",
        "secrets",
        "secretkey",
        "token",
        "password",
        "passwords",
        "pass",
        "passwd",
        "passphrase",
        "pwd",
        "apikey",
        "api_key",
        "private_key",
        "authorization",
        "auth_header",
        "bearer",
        "dsn",
        "cookie",
        "cookies",
        "credential",
        "credentials",
        "connection_string",
        "conn_str",
        "connstr",
    }
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:"
    r"secrets?|secretkey"
    r"|passwords?|passwd|passphrases?"
    r"|credentials?"
    r"|cookies?"
    r"|authorization|auth_header|bearer"
    r"|connection_?string|conn_?str"
    r"|service_role"
    r"|apikey"
    r"|(?:api|access|secret|private|priv|auth|signing|encryption|master|client|session|webhook|hmac|ssh|tls|ssl|pem)_?keys?"
    r"|(?:api|auth|access|bearer|refresh|bot|session|oauth|signing|webhook|csrf|xsrf|id|client|app|user|service)_tokens?"
    r"|token_(?:secret|value|key)"
    r")(?:$|_)"
    r"|(?:^|_)(?:pass|pwd|dsn|sk)$",
    re.IGNORECASE,
)
_TOKEN_SUFFIX_RE = re.compile(r"_token$", re.IGNORECASE)
_NON_SECRET_TOKEN_PREFIXES = frozenset(
    {
        "max",
        "min",
        "num",
        "total",
        "prompt",
        "input",
        "output",
        "completion",
        "context",
        "avg",
        "mean",
        "target",
        "budget",
        "limit",
        "count",
    }
)
_SENSITIVE_FIELD_ERROR = "This value is sensitive; submit it as a secret value."
_AGENT_VERIFICATION_FIELD_ERROR = (
    "Update and verify this field on the Agents page before rebuilding."
)
_AGENT_CONFIG_VALUE_TYPES = (str, int, float, bool)
_UNSET: Any = object()


@dataclass(frozen=True)
class ValidatedBuildInputs:
    """Structurally validated resume inputs ready for live probing and persistence."""

    secret_values: dict[str, str] = field(repr=False)
    env_values: dict[str, str] = field(repr=False)
    resolved_files: tuple[tuple[str, bytes, dict[str, Any] | None], ...] = field(
        repr=False
    )
    decoded_file_values: dict[str, str] = field(repr=False)
    agent_config: dict[str, Any]
    merged_config: dict[str, Any]
    agent_block: dict[str, Any]
    connector: str
    existing_secrets: dict[str, str] = field(repr=False)
    answers: dict[str, str]


@dataclass(frozen=True)
class ProbedBuildInputs:
    """Validated inputs together with live probe results."""

    validated: ValidatedBuildInputs
    probes: list[dict[str, Any]]
    fully_probed: bool
    unprobed_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppliedBuildInputs:
    """Secret-free summary of validated & persisted inputs."""

    new_agent_version_id: str | None = None
    new_agent_version_number: int | None = None
    configured_env_names: tuple[str, ...] = ()
    configured_file_names: tuple[str, ...] = ()
    updated_config_keys: tuple[str, ...] = ()
    answers: dict[str, str] = field(default_factory=dict)
    probes: list[dict[str, Any]] = field(default_factory=list)


def _validate_env_name(name: str) -> str | None:
    cleaned = str(name or "").strip()
    if not cleaned or not _ENV_NAME_RE.match(cleaned):
        return (
            "Must be a valid environment variable name (letters, digits, underscores)."
        )
    upper = cleaned.upper()
    if upper in _RESERVED_EXACT or any(upper.startswith(p) for p in _RESERVED_PREFIXES):
        return f"{cleaned} is reserved for platform-managed runtime settings."
    return None


def _is_sensitive_key(name: str) -> bool:
    """Whether a field/config name denotes secret material that must never enter plaintext."""
    cleaned = re.sub(r"[-\s]+", "_", str(name or "").strip()).lower()
    if not cleaned:
        return False
    if cleaned in _SENSITIVE_EXACT or _SENSITIVE_KEY_RE.search(cleaned):
        return True
    if _TOKEN_SUFFIX_RE.search(cleaned):
        prefix = cleaned[: -len("_token")].rsplit("_", 1)[-1]
        return prefix not in _NON_SECRET_TOKEN_PREFIXES
    return False


def _requested_fields(job: HostedHarnessJob) -> dict[str, Mapping[str, Any]]:
    fields = (build_input_request_of(job) or {}).get("fields")
    if not isinstance(fields, list):
        return {}
    return {
        str(spec.get("key") or "").strip(): spec
        for spec in fields
        if isinstance(spec, Mapping) and str(spec.get("key") or "").strip()
    }


def _phone_number_error(value: Any) -> str | None:
    number = str(value or "").strip()
    if not _E164_RE.fullmatch(number):
        return "phone_number must be in E.164 format, e.g. +14155551234"
    digits = number[1:]
    for country, length in _PHONE_FIXED_NATIONAL_DIGITS:
        if digits.startswith(country):
            if len(digits) - len(country) != length:
                return (
                    f"phone_number must have exactly {length} digits after the "
                    f"+{country} country code"
                )
            break
    return None


def _valid_chat_call_timeout(raw: Any) -> bool:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return False
    try:
        seconds = float(raw)
    except ValueError:
        return False
    return 0 < seconds <= _MAX_CHAT_CALL_TIMEOUT_SECONDS


def _validate_agent_config_admission(
    agent_block: Mapping[str, Any],
    merged_config: Mapping[str, Any],
    updated_keys: set[str],
) -> dict[str, str]:
    """Service-layer admission checks for updated ``agent.config`` fields."""
    errors: dict[str, str] = {}
    connector = str(agent_block.get("connector") or "").strip().lower()
    mode = str(agent_block.get("mode") or "").strip().lower()

    for bool_key in ("inbound", "target_speaks_first"):
        if bool_key in updated_keys and not isinstance(
            merged_config.get(bool_key), bool
        ):
            errors[bool_key] = f"{bool_key} must be a boolean."
    if "chat_call_timeout_seconds" in updated_keys and not _valid_chat_call_timeout(
        merged_config.get("chat_call_timeout_seconds")
    ):
        errors["chat_call_timeout_seconds"] = (
            "chat_call_timeout_seconds must be a number of seconds above 0 and at most "
            f"{_MAX_CHAT_CALL_TIMEOUT_SECONDS}."
        )
    if merged_config.get("surface_access") in {"raw_cdp", "raw_vnc"}:
        errors["surface_access"] = (
            "remote_raw_surface_unsupported: use the alk.cua-turn.v1 protocol "
            "or run the agent in the sandbox."
        )

    if connector in CONFIGURED_CONNECTORS:
        try:
            validate_connection(connector, merged_config)
        except ConnectionFieldError as exc:
            errors.setdefault(exc.field, str(exc))
        if connector == "phone" and "phone_number" in merged_config:
            phone_err = _phone_number_error(merged_config.get("phone_number"))
            if phone_err:
                errors.setdefault("phone_number", phone_err)
        return errors

    if "phone_number" in updated_keys:
        if connector not in {"vapi", "retell"} or mode != "connect_only":
            errors["phone_number"] = (
                "phone_number is supported only for connect-only Vapi, Retell, or phone agents."
            )
        else:
            phone_err = _phone_number_error(merged_config.get("phone_number"))
            if phone_err:
                errors["phone_number"] = phone_err

    provider_connector = "retell" if connector == "retell_chat" else connector
    if provider_connector in {"vapi", "retell"}:
        target_key = "assistant_id" if provider_connector == "vapi" else "agent_id"
        if mode in {"connect_only", "provider_import"}:
            if (
                target_key in updated_keys
                and not str(merged_config.get(target_key) or "").strip()
            ):
                errors[target_key] = f"{target_key} is required for {mode}."
        elif mode == "environment_backed":
            if target_key in updated_keys:
                errors[target_key] = (
                    "the provider target ID is produced by repository code."
                )
            if "lifecycle_manifest" in updated_keys:
                manifest = str(merged_config.get("lifecycle_manifest") or "alk.yaml")
                if manifest.startswith("/") or ".." in manifest.split("/"):
                    errors["lifecycle_manifest"] = (
                        "lifecycle_manifest must be repository-relative."
                    )
        if mode == "provider_import":
            for path_key in ("event_path", "tool_path"):
                if path_key in updated_keys:
                    path = str(merged_config.get(path_key) or "")
                    if path and (
                        not path.startswith("/")
                        or path.startswith("//")
                        or ".." in path.split("/")
                    ):
                        errors[path_key] = (
                            f"{path_key} must be an absolute safe URL path."
                        )
            if "public_capability" in updated_keys:
                capability = str(merged_config.get("public_capability") or "").strip()
                if capability and not re.fullmatch(r"^[a-z][a-z0-9_]*$", capability):
                    errors["public_capability"] = (
                        "public_capability must be a lowercase identifier."
                    )

    return errors


def _resolve_credential_file(
    job: HostedHarnessJob,
    env_name: str,
    raw_value: Any,
) -> tuple[str, bytes, dict[str, Any] | None]:
    """Validate and load an uploaded credential file owned by ``job``'s org/workspace.

    Accepts either:
    - a staged secret-file ref dict ``{"manager": ..., "key": "harness-google-adc-..."}``
    - a ``HarnessCredentialFile`` UUID string (or ``{"credential_file_id": "..."}``)

    Returns ``(alias, raw_bytes, legacy_secret_ref_or_none)``.
    """
    from simulate.services.harness_agent_versions import (
        MAX_CREDENTIAL_FILE_BYTES,
        staged_credential_files,
    )

    if isinstance(raw_value, Mapping) and raw_value.get("key"):
        staged = staged_credential_files(
            job.organization, [raw_value], workspace=job.workspace
        )
        if not staged:
            raise ValueError("Uploaded credential file could not be loaded.")
        item = staged[0]
        content = item.content
        if len(content) > MAX_CREDENTIAL_FILE_BYTES:
            raise ValueError("Credential file exceeds the 8 MiB limit.")
        return env_name or item.alias, content, dict(raw_value)

    file_id = (
        str(raw_value.get("credential_file_id") or raw_value.get("id") or "").strip()
        if isinstance(raw_value, Mapping)
        else str(raw_value or "").strip()
    )
    if not file_id:
        raise ValueError("Provide an uploaded credential file reference.")
    query = HarnessCredentialFile.objects.filter(
        id=file_id, organization=job.organization
    )
    if job.workspace_id:
        query = query.filter(workspace_id=job.workspace_id)
    record = query.first()
    if record is None:
        raise ValueError("Credential file not found in this workspace.")
    content = record.get_content()
    if not content:
        raise ValueError("Credential file is empty.")
    if len(content) > MAX_CREDENTIAL_FILE_BYTES:
        raise ValueError("Credential file exceeds the 8 MiB limit.")
    return env_name or record.environment_name, content, None


def _validate_credential_file_content(env_name: str, content: bytes) -> str | None:
    upper = env_name.upper()
    if upper == "GOOGLE_APPLICATION_CREDENTIALS_JSON" or upper.endswith(
        ("_CREDENTIALS_JSON", "_SERVICE_ACCOUNT_JSON")
    ):
        try:
            parsed = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "File must be valid UTF-8 JSON."
        if not isinstance(parsed, dict) or not parsed:
            return "Credential JSON file must contain a non-empty JSON object."
        if upper == "GOOGLE_APPLICATION_CREDENTIALS_JSON":
            missing = [
                k for k in ("type", "client_email", "private_key") if not parsed.get(k)
            ]
            if missing:
                return (
                    "Google service account JSON is missing required fields: "
                    + ", ".join(missing)
                    + "."
                )
    return None


def _existing_credential_values(job: HostedHarnessJob) -> dict[str, str]:
    """Read existing credential values for live probe context without ever logging them."""
    from simulate.services.harness_agent_versions import pinned_credential_values

    pinned_secrets = pinned_credential_values(job)
    if pinned_secrets is not None:
        return dict(pinned_secrets)
    try:
        from simulate.services.hosted_harness_gateway import PlatformSecretResolver

        resolved: dict[str, str] = dict(PlatformSecretResolver().resolve(job))
        return resolved
    except (HostedHarnessError, DatabaseError, KeyError, TypeError, ValueError) as exc:
        logger.warning(
            "build_inputs_existing_credentials_unavailable",
            job_id=str(job.id),
            error_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
        )
        return {}


def _run_live_probes(
    *,
    agent_block: Mapping[str, Any],
    merged_config: Mapping[str, Any],
    secret_values: Mapping[str, str],
    touched_aliases: set[str],
    touched_config_keys: set[str],
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Execute read-only provider/target probes via ``harness_provider``'s canonical helper.

    Returns ``(field_errors, serialized_probe_results)``. Hard rejections (401/403, bad
    URL, missing assistant/agent ID, routing mismatch) populate ``field_errors``;
    transient network errors are preserved in ``probes`` without falsely blaming valid
    keys.
    """
    from simulate.services.harness_provider import (
        credential_probe_results,
        probe_result_config_field,
    )

    agent = {**agent_block, "config": dict(merged_config)}
    results = credential_probe_results(
        agent,
        secret_values,
        require_mode=False,
        touched_aliases=touched_aliases,
        touched_config_keys=touched_config_keys,
    )

    upper_touched = {alias.upper() for alias in touched_aliases}
    field_errors: dict[str, str] = {}
    for res in results:
        if res.ok:
            continue
        if res.retryable and not res.rejected:
            continue
        cfg_field = probe_result_config_field(res.provider)
        matched_aliases = [
            alias for alias in res.aliases if alias.upper() in upper_touched
        ]
        if (
            cfg_field is not None
            and not res.rejected
            and cfg_field in touched_config_keys
            and not matched_aliases
        ):
            field_errors.setdefault(cfg_field, res.message)
        elif matched_aliases:
            for alias in matched_aliases:
                field_errors.setdefault(alias, res.message)
        elif res.aliases:
            field_errors.setdefault(res.aliases[0], res.message)
        elif cfg_field:
            field_errors.setdefault(cfg_field, res.message)
        else:
            field_errors.setdefault(res.provider, res.message)

    return field_errors, [res.as_dict() for res in results]


def _probe_verified(probe: Mapping[str, Any]) -> bool:
    """Whether a single probe result conclusively passed live verification."""
    return bool(
        probe.get("ok") and not probe.get("retryable") and not probe.get("unverified")
    )


def _has_agent_changes(validated: ValidatedBuildInputs) -> bool:
    return bool(
        validated.secret_values
        or validated.env_values
        or validated.resolved_files
        or validated.agent_config
    )


def _requires_live_preflight(
    job: HostedHarnessJob,
    *,
    parent_runtime: Any = _UNSET,
) -> bool:
    """Whether a new ``AgentVersion`` created for ``job`` would be a LiveKit/phone
    configured runtime that ``refuse_unready_pin`` blocks while ``PENDING``."""
    if getattr(job, "agent_version_id", None) is None:
        return False
    from simulate.services.connected_agent_config import (
        CONFIGURED_CONNECTORS,
        configured_runtime,
    )
    from simulate.services.harness_agent_versions import version_runtime
    from simulate.services.harness_versioning.backfill import (
        effective_runtime,
        legacy_source,
    )

    runtime = (
        version_runtime(job.agent_version_id)
        if parent_runtime is _UNSET
        else parent_runtime
    )
    if runtime is not None and getattr(runtime, "source_kind", None) is not None:
        facts = (
            effective_runtime(job, runtime)
            if hasattr(runtime, "preflight_status")
            else runtime
        )
        return bool(facts is not None and configured_runtime(facts))
    source_kind, source_facts = legacy_source(job.payload or {})
    if source_kind == "provider":
        return str(source_facts.get("provider") or "") in CONFIGURED_CONNECTORS
    return source_kind in CONFIGURED_CONNECTORS


def _unverified_probe_message(
    key: str,
    probes: list[dict[str, Any]],
) -> str | None:
    from simulate.services.harness_provider import probe_result_config_field

    upper_key = key.upper()
    for probe in probes:
        if _probe_verified(probe):
            continue
        aliases = {str(alias).upper() for alias in probe.get("aliases") or []}
        cfg_field = probe_result_config_field(str(probe.get("provider") or ""))
        matched = (
            upper_key in aliases
            or key == cfg_field
            or (key in {"livekit_url", "LIVEKIT_URL"} and "LIVEKIT_URL" in aliases)
        )
        if matched:
            msg = str(probe.get("message") or "").strip()
            return msg or (
                "Could not verify this field right now; retry in a moment or "
                "verify this agent on the Agents page."
            )
    return None


def require_live_preflight_coverage(
    job: HostedHarnessJob,
    probed: ProbedBuildInputs,
    *,
    parent_runtime: Any = _UNSET,
) -> None:
    """Refuse unprobed agent changes on LiveKit/phone builds before mutating DB state.

    LiveKit and phone versions cannot resume a build while their preflight status is
    ``PENDING`` (``refuse_unready_pin`` rejects them with 409). When live probes did
    not verify every changed secret, env var, file, or ``agent_config`` key, refuse up
    front with HTTP 422 directing the user to the Agents page rather than creating and
    rolling back a deadlocked ``PENDING`` version.
    """
    validated = probed.validated
    if probed.fully_probed or not _has_agent_changes(validated):
        return
    if not _requires_live_preflight(job, parent_runtime=parent_runtime):
        return

    keys = probed.unprobed_keys or tuple(
        sorted(
            {
                *validated.secret_values,
                *validated.env_values,
                *(alias for alias, _, _ in validated.resolved_files),
                *validated.agent_config,
            }
        )
    )
    field_errors: dict[str, str] = {}
    truly_unprobed: list[str] = []
    for key in keys:
        probe_msg = _unverified_probe_message(key, probed.probes)
        if probe_msg is not None:
            field_errors[key] = probe_msg
        else:
            field_errors[key] = _AGENT_VERIFICATION_FIELD_ERROR
            truly_unprobed.append(key)

    if not truly_unprobed:
        message = (
            "Could not verify these LiveKit or phone agent changes right now. "
            "Try again in a moment, or update and check the agent on the Agents "
            "page before rebuilding."
        )
    elif len(truly_unprobed) == 1:
        message = (
            f"Updating {truly_unprobed[0]} on a LiveKit or phone agent requires "
            "running a live agent check on the Agents page before rebuilding."
        )
    else:
        message = (
            "Updating these fields on a LiveKit or phone agent requires running "
            "a live agent check on the Agents page before rebuilding."
        )

    raise HostedHarnessError(
        "build_resume_requires_agent_verification",
        message,
        status_code=422,
        details={
            "field_errors": field_errors,
            "probes": probed.probes,
            "unprobed_fields": list(keys),
        },
    )


def validate_build_inputs(
    job: HostedHarnessJob,
    *,
    inputs: Mapping[str, Any],
) -> ValidatedBuildInputs:
    """Phase 1: structurally validate all user-supplied build inputs before probing or DB writes."""
    raw_secrets = inputs.get("secret_values") or {}
    raw_envs = inputs.get("env_values") or {}
    raw_files = inputs.get("secret_files") or {}
    raw_config = inputs.get("agent_config") or {}
    raw_answers = inputs.get("answers") or {}

    secret_values: dict[str, str] = {}
    env_values: dict[str, str] = {}
    agent_config: dict[str, Any] = {}
    answers: dict[str, str] = {}
    field_errors: dict[str, str] = {}

    # 1. Validate env & secret entries.
    for bucket_name, raw_bucket, target_bucket in (
        ("secret_values", raw_secrets, secret_values),
        ("env_values", raw_envs, env_values),
    ):
        if not isinstance(raw_bucket, Mapping):
            field_errors[bucket_name] = (
                "Must be an object mapping variable names to strings."
            )
            continue
        for raw_key, raw_val in raw_bucket.items():
            key = str(raw_key or "").strip()
            name_err = _validate_env_name(key)
            if name_err:
                field_errors[key or bucket_name] = name_err
                continue
            val = str(raw_val if raw_val is not None else "").strip()
            if not val:
                field_errors[key] = f"Enter a non-empty value for {key}."
                continue
            problems = check_credential_values({key: val})
            if problems:
                field_errors[key] = "; ".join(problems)
                continue
            target_bucket[key] = val
    problems = check_credential_values({**secret_values, **env_values})
    if problems:
        field_errors.setdefault("secret_values", "; ".join(problems))

    # 2. Validate credential files.
    resolved_files: list[tuple[str, bytes, dict[str, Any] | None]] = []
    decoded_file_values: dict[str, str] = {}
    if isinstance(raw_files, Mapping):
        for raw_key, raw_ref in raw_files.items():
            key = str(raw_key or "").strip()
            name_err = _validate_env_name(key)
            if name_err:
                field_errors[key or "secret_files"] = name_err
                continue
            try:
                alias, content, legacy_ref = _resolve_credential_file(job, key, raw_ref)
            except (HostedHarnessError, ValueError) as exc:
                field_errors[key] = str(exc)
                continue
            content_err = _validate_credential_file_content(alias, content)
            if content_err:
                field_errors[key] = content_err
                continue
            resolved_files.append((alias, content, legacy_ref))
            try:
                decoded_file_values[alias] = content.decode("utf-8")
            except UnicodeDecodeError:
                pass
    elif raw_files:
        field_errors["secret_files"] = (
            "Must be an object mapping file field keys to file references."
        )

    # 3. Validate agent_config updates against connector rules and secret guards.
    requested_fields = _requested_fields(job)
    agent_block = dict((job.payload or {}).get("agent") or {})
    connector = str(agent_block.get("connector") or "").strip().lower()
    merged_config = dict(agent_block.get("config") or {})
    if isinstance(raw_config, Mapping):
        for raw_key, raw_val in raw_config.items():
            key = str(raw_key or "").strip()
            if not key:
                continue
            if _is_sensitive_key(key):
                field_errors[key] = _SENSITIVE_FIELD_ERROR
                continue
            spec = requested_fields.get(key)
            if spec is None or spec.get("kind") != "agent_config":
                field_errors[key] = f"{key} was not requested for this build."
                continue
            if spec.get("sensitive"):
                field_errors[key] = _SENSITIVE_FIELD_ERROR
                continue
            if not isinstance(raw_val, _AGENT_CONFIG_VALUE_TYPES):
                field_errors[key] = (
                    f"{spec.get('label') or key} must be a text, number or true/false value."
                )
                continue
            agent_config[key] = raw_val
            merged_config[key] = raw_val
    elif raw_config:
        field_errors["agent_config"] = "Must be a JSON object."

    if agent_config:
        admission_errors = _validate_agent_config_admission(
            agent_block, merged_config, set(agent_config)
        )
        for err_key, err_msg in admission_errors.items():
            field_errors.setdefault(err_key, err_msg)

    # 4. Validate non-secret answers & required fields from active input_request.
    if isinstance(raw_answers, Mapping):
        for raw_key, raw_val in raw_answers.items():
            key = str(raw_key or "").strip()
            val = str(raw_val if raw_val is not None else "").strip()
            if not key or not val:
                continue
            spec = requested_fields.get(key)
            if spec is not None:
                if spec.get("sensitive") or spec.get("kind") in ("secret", "file"):
                    field_errors[key] = _SENSITIVE_FIELD_ERROR
                    continue
                if spec.get("kind") == "agent_config":
                    field_errors[key] = f"Submit {key} in agent_config."
                    continue
                if spec.get("kind") == "env_var" and _is_sensitive_key(key):
                    field_errors[key] = _SENSITIVE_FIELD_ERROR
                    continue
                answers[key] = val[:2000]
            else:
                if _is_sensitive_key(key):
                    field_errors[key] = _SENSITIVE_FIELD_ERROR
                    continue
                answers[key] = val[:2000]
    elif raw_answers:
        field_errors["answers"] = "Must be an object mapping field keys to answers."

    existing_secrets = _existing_credential_values(job)
    if requested_fields:
        file_keys = {alias for alias, _, _ in resolved_files}
        for key, spec in requested_fields.items():
            kind = str(spec.get("kind") or "text")
            required = bool(spec.get("required", True))
            if key in field_errors:
                continue
            supplied_value: Any = None
            if kind == "secret" or (
                spec.get("sensitive") and kind not in ("env_var", "file")
            ):
                supplied_value = (
                    secret_values.get(key)
                    or env_values.get(key)
                    or existing_secrets.get(key)
                )
            elif kind == "env_var":
                supplied_value = (
                    env_values.get(key)
                    or secret_values.get(key)
                    or existing_secrets.get(key)
                )
            elif kind == "file":
                supplied_value = key if key in file_keys else existing_secrets.get(key)
            elif kind == "agent_config":
                supplied_value = merged_config.get(key)
            else:
                supplied_value = answers.get(key)

            if required and not str(supplied_value or "").strip():
                field_errors[key] = f"{spec.get('label') or key} is required."
                continue

            if supplied_value is not None and kind == "choice":
                val_str = str(supplied_value).strip()
                options = spec.get("options") or []
                if options and val_str:
                    allowed_values = {
                        str(opt.get("value") or opt.get("label") or "").strip()
                        for opt in options
                        if isinstance(opt, Mapping)
                    }
                    allowed_labels = {
                        str(opt.get("label") or "").strip()
                        for opt in options
                        if isinstance(opt, Mapping)
                    }
                    if allowed_values and val_str not in (
                        allowed_values | allowed_labels
                    ):
                        field_errors[key] = "Select one of the available options."

    if field_errors:
        raise HostedHarnessError(
            "build_input_validation_failed",
            "Please fix the highlighted fields before resuming the build.",
            status_code=422,
            details={"field_errors": field_errors, "probes": []},
        )

    return ValidatedBuildInputs(
        secret_values=secret_values,
        env_values=env_values,
        resolved_files=tuple(resolved_files),
        decoded_file_values=decoded_file_values,
        agent_config=agent_config,
        merged_config=merged_config,
        agent_block=agent_block,
        connector=connector,
        existing_secrets=existing_secrets,
        answers=answers,
    )


def probe_build_inputs(
    validated: ValidatedBuildInputs,
    *,
    validate_live: bool = True,
) -> ProbedBuildInputs:
    """Phase 2: run live read-only credential/target probes outside any DB transaction."""
    from simulate.services.harness_provider import probe_result_config_field

    merged_secrets = {
        **validated.existing_secrets,
        **validated.env_values,
        **validated.secret_values,
        **validated.decoded_file_values,
    }
    touched_file_aliases = {alias for alias, _, _ in validated.resolved_files}
    touched_aliases = (
        set(validated.secret_values)
        | set(validated.env_values)
        | set(validated.decoded_file_values)
        | touched_file_aliases
    )
    touched_config_keys = set(validated.agent_config)
    probes: list[dict[str, Any]] = []
    if validate_live and (touched_aliases or touched_config_keys):
        probe_errors, probes = _run_live_probes(
            agent_block=validated.agent_block,
            merged_config=validated.merged_config,
            secret_values=merged_secrets,
            touched_aliases=touched_aliases,
            touched_config_keys=touched_config_keys,
        )
        if probe_errors:
            raise HostedHarnessError(
                "build_input_validation_failed",
                "One or more credentials or connection settings failed validation.",
                status_code=422,
                details={"field_errors": probe_errors, "probes": probes},
            )

    failed_probe_aliases = {
        str(alias).upper()
        for probe in probes
        if not _probe_verified(probe)
        for alias in probe.get("aliases") or []
    }
    failed_probe_config = {
        cfg
        for probe in probes
        if not _probe_verified(probe)
        for cfg in (probe_result_config_field(str(probe.get("provider") or "")),)
        if cfg is not None
    }
    if "LIVEKIT_URL" in failed_probe_aliases:
        failed_probe_config |= {"livekit_url", "LIVEKIT_URL"}

    verified_aliases = {
        str(alias).upper()
        for probe in probes
        if _probe_verified(probe)
        for alias in probe.get("aliases") or []
    } - failed_probe_aliases
    verified_config_keys = {
        cfg
        for probe in probes
        if _probe_verified(probe)
        for cfg in (probe_result_config_field(str(probe.get("provider") or "")),)
        if cfg is not None
    }
    if "LIVEKIT_URL" in verified_aliases:
        verified_config_keys |= {"livekit_url", "LIVEKIT_URL"}
    verified_config_keys -= failed_probe_config

    unprobed_alias_keys = [
        key for key in sorted(touched_aliases) if key.upper() not in verified_aliases
    ]
    unprobed_config_keys = [
        key for key in sorted(touched_config_keys) if key not in verified_config_keys
    ]
    unprobed_keys = tuple(dict.fromkeys([*unprobed_alias_keys, *unprobed_config_keys]))
    fully_probed = (
        bool(probes)
        and all(_probe_verified(probe) for probe in probes)
        and not unprobed_keys
    )
    return ProbedBuildInputs(
        validated=validated,
        probes=probes,
        fully_probed=fully_probed,
        unprobed_keys=unprobed_keys,
    )


def persist_build_inputs(
    locked: HostedHarnessJob,
    probed: ProbedBuildInputs,
    *,
    user: User | None = None,
) -> AppliedBuildInputs:
    """Phase 3: persist validated inputs on an already-locked job inside an active tx."""
    from simulate.services.harness_agent_versions import (
        CredentialFile,
        Status,
        Trigger,
        create_agent_version,
        pass_from_probes,
        queue_check,
        version_runtime,
    )
    from simulate.services.harness_design_review import move_build_to

    validated = probed.validated
    secret_kv = {**validated.env_values, **validated.secret_values}
    resolved_files = validated.resolved_files
    agent_config = validated.agent_config
    answers = validated.answers
    probes = probed.probes

    has_agent_changes = bool(secret_kv or resolved_files or agent_config)
    new_version_id: str | None = None
    new_version_number: int | None = None

    payload = dict(locked.payload or {})
    agent = dict(payload.get("agent") or {})
    secret_refs = dict(agent.get("secret_refs") or {})
    updated_config = dict(agent.get("config") or {})
    if agent_config:
        updated_config.update(agent_config)
        agent["config"] = updated_config

    if has_agent_changes and locked.agent_version_id is not None:
        parent_version = locked.agent_version
        if parent_version is None:
            raise HostedHarnessError(
                "agent_version_not_found",
                "The pinned agent version could not be loaded.",
                status_code=409,
            )
        definition = parent_version.agent_definition
        parent_runtime = version_runtime(parent_version.id)
        require_live_preflight_coverage(locked, probed, parent_runtime=parent_runtime)
        next_agent_payload = (
            dict(parent_runtime.agent_payload or {})
            if parent_runtime is not None
            else {}
        )
        if agent_config:
            existing_cfg = dict(next_agent_payload.get("config") or {})
            existing_cfg.update(agent_config)
            next_agent_payload["config"] = existing_cfg

        new_prompt = (
            str(agent_config["target_system_prompt"])
            if "target_system_prompt" in agent_config
            else None
        )
        if (
            agent_config
            and set(agent_config) == {"target_system_prompt"}
            and not secret_kv
            and not resolved_files
        ):
            trigger = Trigger.PROMPT
        elif agent_config and not secret_kv and not resolved_files:
            trigger = Trigger.AGENT_PAYLOAD
        else:
            trigger = Trigger.CREDENTIALS

        cred_files = [
            CredentialFile(alias=alias, content=content)
            for alias, content, _ in resolved_files
        ]
        new_version = create_agent_version(
            definition,
            parent=parent_version,
            env=locked,
            prompt=new_prompt,
            agent_payload=next_agent_payload if agent_config else None,
            secret_values=secret_kv or None,
            secret_files=cred_files or None,
            trigger=trigger,
            user=user,
            activate=False,
            copy_parent_preflight=False,
            commit_message_override=(
                "Build resume: updated "
                + ", ".join(
                    sorted(
                        [
                            *secret_kv.keys(),
                            *(a for a, _, _ in resolved_files),
                            *agent_config.keys(),
                        ]
                    )[:8]
                )
            )[:1024],
        )
        new_runtime = version_runtime(new_version.id)
        if new_runtime is not None:
            if probed.fully_probed and new_runtime.preflight_status == Status.PENDING:
                new_runtime = pass_from_probes(new_version, probes) or new_runtime
            elif new_runtime.preflight_status == Status.PENDING:
                queue_check(new_version)
            move_build_to(locked, new_runtime)
            # Refresh payload after move_build_to updated metadata pins.
            payload = dict(locked.payload or {})
            agent = dict(payload.get("agent") or {})
            if agent_config:
                agent["config"] = updated_config
            secret_refs = dict(agent.get("secret_refs") or {})

        for name in secret_kv:
            secret_refs[name] = agent_version_secret_ref(name)
        for alias, _, _ in resolved_files:
            secret_refs[alias] = agent_version_secret_ref(alias)
        agent["secret_refs"] = secret_refs
        new_version_id = str(new_version.id)
        new_version_number = int(new_version.version_number)
    elif has_agent_changes:
        # Legacy unversioned build fallback: store in HostedHarnessSecret + opaque refs.
        if secret_kv:
            minted = mint_secret_refs(locked.organization, secret_kv)
            secret_refs.update(minted)
        for alias, content, legacy_ref in resolved_files:
            if legacy_ref is not None:
                secret_refs[alias] = legacy_ref
            else:
                minted = mint_secret_refs(
                    locked.organization,
                    {alias: content.decode("utf-8", errors="replace")},
                )
                secret_refs.update(minted)
        agent["secret_refs"] = secret_refs

    payload["agent"] = agent
    metadata = dict(payload.get("metadata") or {})
    existing_user_inputs = (
        dict(metadata.get(BUILD_USER_INPUTS_KEY) or {})
        if isinstance(metadata.get(BUILD_USER_INPUTS_KEY), dict)
        else {}
    )
    existing_answers = existing_user_inputs.get("answers")
    merged_answers: dict[str, str] = {
        **(existing_answers if isinstance(existing_answers, dict) else {}),
        **answers,
    }
    merged_env_names = sorted(
        {
            *(existing_user_inputs.get("configured_env_names") or []),
            *secret_kv.keys(),
        }
    )
    merged_file_names = sorted(
        {
            *(existing_user_inputs.get("configured_file_names") or []),
            *(alias for alias, _, _ in resolved_files),
        }
    )
    metadata[BUILD_USER_INPUTS_KEY] = {
        "answers": merged_answers,
        "configured_env_names": merged_env_names,
        "configured_file_names": merged_file_names,
        "updated_at": timezone.now().isoformat(),
        **({"new_agent_version_id": new_version_id} if new_version_id else {}),
    }
    payload["metadata"] = metadata
    locked.payload = payload
    locked.save(update_fields=["payload", "updated_at"])

    logger.info(
        "build_inputs_applied",
        job_id=str(locked.id),
        new_agent_version_id=new_version_id,
        env_names=sorted(secret_kv.keys()),
        file_names=sorted(alias for alias, _, _ in resolved_files),
        config_keys=sorted(agent_config.keys()),
        answer_keys=sorted(answers.keys()),
        probe_count=len(probes),
    )
    return AppliedBuildInputs(
        new_agent_version_id=new_version_id,
        new_agent_version_number=new_version_number,
        configured_env_names=tuple(sorted(secret_kv.keys())),
        configured_file_names=tuple(sorted(alias for alias, _, _ in resolved_files)),
        updated_config_keys=tuple(sorted(agent_config.keys())),
        answers=answers,
        probes=probes,
    )


def validate_and_apply_build_inputs(
    job: HostedHarnessJob,
    *,
    inputs: Mapping[str, Any],
    user: User | None = None,
    validate_live: bool = True,
    guard: Callable[[HostedHarnessJob], None] | None = None,
) -> AppliedBuildInputs:
    """Validate user inputs, run live credential probes outside any DB tx, then
    persist (creating a new ``AgentVersion`` when versioned) and re-pin ``job``."""
    validated = validate_build_inputs(job, inputs=inputs)
    probed = probe_build_inputs(validated, validate_live=validate_live)
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("agent_version__agent_definition")
            .get(id=job.id)
        )
        if guard is not None:
            guard(locked)
        return persist_build_inputs(locked, probed, user=user)
