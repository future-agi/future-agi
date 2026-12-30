"""Read-time secret scrubber for stored hosted-harness job data.

Every reader of stored hosted-harness artifacts, diagnostics, logs, events,
stage outputs, receipts, and builder conversations routes its output through
this module without mutating stored database or object-storage records.

When a historical job declared held secrets whose values are no longer
available at read time (for example, after a staged secret or credential row
was removed), free-form payload fields are withheld with a documented marker
while safe structured metadata fields remain readable.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from simulate.services.hosted_harness_diagnostics import (
    _AWS_ACCESS_KEY,
    _BASIC_AUTH,
    _BEARER_TOKEN,
    _ENV_SECRET_ASSIGNMENT,
    _GENERIC_PK_KEY,
    _HELD_VALUE_TOTAL_LIMIT,
    _JWT_TOKEN,
    _PROVIDER_API_KEY,
    _QUERY_TOKEN,
    _SCRUB_FAILED,
    _URL_CREDENTIALS,
    _mask_held_values,
    _normalize_log_text,
    _secret_fragments,
    cached_attempt_redaction_values,
    redact_log_text,
    redaction_values,
)
from simulate.services.private_key_redaction import redact_private_keys

HELD_SECRETS_WITHHELD_MARKER = (
    "[WITHHELD: stored payload unavailable for read-time scrub]"
)

_MAX_SCRUB_DEPTH = 32

# Keys whose string values carry structured metadata / identifiers rather than
# free-form sandbox or agent output. Even when historical held secrets are
# unavailable, these keys remain readable (still scrubbed for secret patterns).
SAFE_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "acked_through",
        "attempt",
        "attempt_id",
        "attempt_number",
        "at",
        "call_execution_id",
        "captured_at",
        "cleaned_at",
        "code",
        "conversation_id",
        "count",
        "created_at",
        "cursor",
        "digest",
        "emitted_at",
        "event_id",
        "event_type",
        "execution_key",
        "exit_code",
        "expires_at",
        "final",
        "finished_at",
        "function_call_id",
        "has_more",
        "has_newer",
        "has_older",
        "id",
        "invocation_id",
        "job_id",
        "kind",
        "level",
        "message_id",
        "outcome",
        "provider",
        "redacted",
        "reply_to",
        "resource_id",
        "retryable",
        "role",
        "run_id",
        "run_test_id",
        "sandbox_id",
        "scenario_id",
        "scenario_key",
        "schema_version",
        "scope",
        "scrub_withheld",
        "seq",
        "sequence",
        "sha256",
        "size",
        "source",
        "stage",
        "started_at",
        "state",
        "status",
        "test_execution_id",
        "total",
        "trial_key",
        "ts",
        "ts_ms",
        "turn",
        "turn_index",
        "type",
        "updated_at",
        "world",
    }
)

# A result's own labels: which check it was and what it decided. Its reason is free text.
RESULT_SAFE_KEYS: frozenset[str] = SAFE_METADATA_KEYS | frozenset(
    {"domain", "name", "output_type", "result", "subject"}
)

# Additional structural keys inside serialized job.metadata (such as draft basis
# digests and saved piece labels) that are non-free-form identifiers and stay
# readable even when historical held secrets are unavailable.
JOB_METADATA_SAFE_KEYS: frozenset[str] = SAFE_METADATA_KEYS | frozenset(
    {
        "draft_basis",
        "draft_saves",
        "pieces",
        "revision",
        "token",
    }
)

_DIAGNOSTICS_SAFE_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "scope",
        "resource_id",
        "job_id",
        "attempt_id",
        "attempt_number",
        "sandbox_id",
        "captured_at",
        "final",
        "command_status",
        "exit_code",
        "started_at",
        "finished_at",
        "cleaned_at",
        "scrub_withheld",
    }
)

_STATIC_STEP_NAMES: frozenset[str] = frozenset(
    {
        "Raw sandbox log",
        "Process logs",
        "Call logs",
        "Receive job",
        "Wait for the agent version's check",
        "Queue job",
        "Admit job",
        "Start sandbox",
        "Fetch source",
        "Read the agent",
        "Build environment",
        "Validate environment",
        "Run simulation",
        "Finalize results",
        "Clean up",
        "Complete",
        "Failure",
        "Stop",
    }
)

_SENSITIVE_FIELD_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?key|secret(?:[_-]?key)?|"
    r"private[_-]?key|password|passwd|passphrase|token|authorization|"
    r"cookie|credential|signing[_-]?secret|webhook[_-]?secret|client[_-]?secret)$"
)


@dataclass(frozen=True)
class ReadScrubContext:
    """Resolved read-time redaction inputs for one hosted-harness job read."""

    secret_values: tuple[str, ...] = ()
    held_values_unavailable: bool = False

    def __repr__(self) -> str:
        return (
            f"ReadScrubContext(secret_count={len(self.secret_values)}, "
            f"held_values_unavailable={self.held_values_unavailable})"
        )


def _declared_secret_refs(job: Any) -> dict[str, Any]:
    """Extract all declared secret references from a job's stored payload."""
    payload = getattr(job, "payload", None)
    if not isinstance(payload, Mapping):
        return {}
    declared: dict[str, Any] = {}
    for section_key in ("agent", "environment"):
        section = payload.get(section_key)
        if isinstance(section, Mapping):
            refs = section.get("secret_refs")
            if isinstance(refs, Mapping):
                for alias, ref in refs.items():
                    if isinstance(alias, str) and alias.strip():
                        declared[alias] = ref
    top_refs = payload.get("secret_refs")
    if isinstance(top_refs, Mapping):
        for alias, ref in top_refs.items():
            if isinstance(alias, str) and alias.strip():
                declared[alias] = ref
    return declared


def _resolve_platform_file_secret(
    reference: Mapping[str, Any],
    *,
    organization_id: Any,
    workspace_id: Any,
) -> str | None:
    from simulate.models import HarnessCredentialFile

    file_id = reference.get("key")
    if not file_id or organization_id is None:
        return None
    record = (
        HarnessCredentialFile.no_workspace_objects.filter(
            id=file_id,
            organization_id=organization_id,
            deleted=False,
        )
        .only("id", "workspace_id", "encrypted_content")
        .first()
    )
    if record is None:
        return None
    if (
        workspace_id is not None
        and record.workspace_id is not None
        and record.workspace_id != workspace_id
    ):
        return None
    raw = record.get_content()
    return raw.decode("utf-8", errors="replace")


def _collect_environment_credential_profile(
    job: Any,
    *,
    organization_id: Any,
) -> tuple[list[str], bool]:
    """Resolve legacy ``HarnessEnvironmentCredentials`` values if present for a job."""
    from simulate.models import HarnessCredentialFile, HarnessEnvironmentCredentials

    candidate_ids = [
        str(val)
        for val in (getattr(job, "id", None), getattr(job, "environment_id", None))
        if val is not None
    ]
    if not candidate_ids or organization_id is None:
        return [], False

    secrets: list[str] = []
    unavailable = False
    try:
        profiles = list(
            HarnessEnvironmentCredentials.no_workspace_objects.filter(
                harness_job_id__in=candidate_ids,
                organization_id=organization_id,
                deleted=False,
            )
        )
    except Exception:  # noqa: BLE001 - fail closed if credential store cannot be queried
        return [], True

    for profile in profiles:
        try:
            env_map = profile.get_environment()
            if env_map:
                secrets.extend(redaction_values(env_map))
            file_ids = list(profile.credential_file_ids or [])
            if file_ids:
                records = {
                    str(rec.id): rec
                    for rec in HarnessCredentialFile.no_workspace_objects.filter(
                        id__in=file_ids,
                        organization_id=organization_id,
                        deleted=False,
                    )
                }
                for file_id in file_ids:
                    rec = records.get(str(file_id))
                    if rec is None:
                        unavailable = True
                    else:
                        content = rec.get_content().decode("utf-8", errors="replace")
                        if content:
                            secrets.extend(redaction_values({str(file_id): content}))
        except Exception:  # noqa: BLE001 - fail closed when decryption fails
            unavailable = True
    return secrets, unavailable


def resolve_job_read_scrub_context(
    job: Any | None,
    *,
    attempt_id: Any = None,
    has_attempt: bool | None = None,
) -> ReadScrubContext:
    """Resolve held secret values for read-time scrubbing of a hosted-harness job.

    Never relies on the in-process attempt cache alone: durable credential
    references declared on the job are resolved directly from storage. If any
    declared held secret cannot be resolved for a job that has run an attempt,
    ``held_values_unavailable`` is set to ``True`` so callers withhold
    unverified free-form payload text instead of returning raw stored strings.
    """
    collected_secrets: list[str] = []
    if attempt_id is not None:
        cached_secrets = cached_attempt_redaction_values(attempt_id)
        if cached_secrets:
            collected_secrets.extend(cached_secrets)

    if job is None:
        return ReadScrubContext(
            secret_values=tuple(dict.fromkeys(v for v in collected_secrets if v)),
            held_values_unavailable=False,
        )

    declared_refs = _declared_secret_refs(job)
    version_id = getattr(job, "agent_version_id", None)
    environment_id = getattr(job, "environment_id", None)
    if version_id is None and environment_id is None and not declared_refs:
        return ReadScrubContext(
            secret_values=tuple(dict.fromkeys(v for v in collected_secrets if v)),
            held_values_unavailable=False,
        )

    held_values_unavailable = False
    pinned_secrets: dict[str, str] | None = None
    organization_id = getattr(job, "organization_id", None)
    workspace = getattr(job, "workspace", None)
    workspace_id = getattr(job, "workspace_id", None) or getattr(workspace, "id", None)

    env_job = job
    if (
        version_id is None
        and environment_id is not None
        and organization_id is not None
    ):
        try:
            from simulate.models import HostedHarnessJob

            parent_env = HostedHarnessJob.no_workspace_objects.filter(
                id=environment_id,
                organization_id=organization_id,
            ).first()
            if parent_env is not None and parent_env.agent_version_id is not None:
                version_id = parent_env.agent_version_id
                env_job = parent_env
        except Exception:  # noqa: BLE001 - fail closed when parent environment lookup fails
            held_values_unavailable = True

    if version_id is not None and organization_id is not None:
        try:
            from simulate.services.harness_agent_versions import (
                recorded_values_withheld,
                redaction_values_for,
                values_row,
            )

            pinned_secrets = redaction_values_for(
                organization_id, version_id, environment=env_job
            )
            if pinned_secrets:
                collected_secrets.extend(redaction_values(pinned_secrets))
            else:
                runtime = values_row(organization_id, version_id)
                if recorded_values_withheld(env_job, version_id) or (
                    runtime is not None
                    and not runtime.credential_blob
                    and bool(runtime.credential_set_hash)
                ):
                    held_values_unavailable = True
        except Exception:  # noqa: BLE001 - fail closed when credentials cannot be read
            held_values_unavailable = True

    profile_secrets, profile_unavailable = _collect_environment_credential_profile(
        job, organization_id=organization_id
    )
    if profile_secrets:
        collected_secrets.extend(profile_secrets)
    if profile_unavailable:
        held_values_unavailable = True

    if declared_refs:
        from simulate.services.harness_credentials import (
            PLATFORM_FILE_MANAGER,
            is_names_only_ref,
        )
        from simulate.services.hosted_harness_gateway import resolve_secret_reference

        resolved_map: dict[str, str] = {}
        organization = getattr(job, "organization", None)
        for alias, reference in declared_refs.items():
            if not isinstance(reference, Mapping):
                held_values_unavailable = True
                continue
            if pinned_secrets is not None and alias in pinned_secrets:
                resolved_map[alias] = pinned_secrets[alias]
                continue
            if is_names_only_ref(reference):
                held_values_unavailable = True
                continue
            if reference.get("manager") == PLATFORM_FILE_MANAGER:
                try:
                    file_secret = _resolve_platform_file_secret(
                        reference,
                        organization_id=organization_id,
                        workspace_id=workspace_id,
                    )
                    if not file_secret:
                        held_values_unavailable = True
                    else:
                        resolved_map[alias] = file_secret
                except Exception:  # noqa: BLE001 - fail closed on missing/corrupt file
                    held_values_unavailable = True
                continue
            try:
                if organization is None:
                    held_values_unavailable = True
                    continue
                secret_value = resolve_secret_reference(
                    organization,
                    alias,
                    reference,
                    workspace=workspace,
                )
                if not secret_value:
                    held_values_unavailable = True
                else:
                    resolved_map[alias] = str(secret_value)
            except Exception:  # noqa: BLE001 - fail closed when a declared secret is missing
                held_values_unavailable = True

        if resolved_map:
            collected_secrets.extend(redaction_values(resolved_map))

    if has_attempt is False:
        held_values_unavailable = False

    deduped = tuple(dict.fromkeys(str(v) for v in collected_secrets if v))
    return ReadScrubContext(
        secret_values=deduped,
        held_values_unavailable=held_values_unavailable,
    )


def resolve_latest_attempt_read_scrub_context(job: Any) -> ReadScrubContext:
    """The context the job read (``serialize_job``) uses: a job that never ran an
    attempt held no values, so its own text (why it could not start) stays readable."""
    from simulate.models import HostedHarnessAttempt

    attempt_id = (
        HostedHarnessAttempt.no_workspace_objects.filter(job_id=job.id)
        .order_by("-attempt_number")
        .values_list("id", flat=True)
        .first()
    )
    return resolve_job_read_scrub_context(
        job, attempt_id=attempt_id, has_attempt=attempt_id is not None
    )


def resolve_version_runtime_read_scrub_context(
    version: Any | None,
    runtime: Any | None,
) -> ReadScrubContext:
    """Resolve held secret values for an agent-version preflight diagnostics read."""
    if runtime is None:
        return ReadScrubContext()
    try:
        from simulate.services.harness_agent_versions import redaction_values_for

        if not getattr(runtime, "credential_blob", None):
            has_declared_blob = bool(getattr(runtime, "credential_set_hash", None))
            return ReadScrubContext(held_values_unavailable=has_declared_blob)

        version_id = getattr(version, "id", None) or getattr(
            runtime, "agent_version_id", None
        )
        if version_id is None:
            return ReadScrubContext(held_values_unavailable=True)
        flat = redaction_values_for(
            runtime.organization_id, version_id, environment=None
        )
        return ReadScrubContext(
            secret_values=redaction_values(flat) if flat else (),
            held_values_unavailable=False,
        )
    except Exception:  # noqa: BLE001 - fail closed when credentials cannot be decrypted
        return ReadScrubContext(held_values_unavailable=True)


def redact_structured_text(text: str, secret_values: Iterable[str] = ()) -> str:
    """Scrub known held secrets and unambiguous secret patterns from structured text.

    Avoids false-positive corruption of ordinary English prose while masking
    every exact held secret value, private key block, URL credential, HTTP auth
    header, query token, JWT, AWS key, provider API key, and uppercase env
    assignment.
    """
    redacted = _normalize_log_text(text)
    fragments = _secret_fragments(secret_values) if secret_values else []
    if fragments:
        if len(fragments) > _HELD_VALUE_TOTAL_LIMIT:
            return _SCRUB_FAILED
        try:
            redacted = _mask_held_values(redacted, tuple(fragments))
        except Exception:  # noqa: BLE001 - unsafe output must never escape
            return _SCRUB_FAILED
        for secret in fragments:
            redacted = redacted.replace(secret, "[REDACTED]")
    redacted = redact_private_keys(redacted)
    redacted = _URL_CREDENTIALS.sub(r"\1[REDACTED]\2", redacted)
    redacted = _BASIC_AUTH.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_TOKEN.sub(r"\1[REDACTED]", redacted)
    redacted = _QUERY_TOKEN.sub(r"\1[REDACTED]", redacted)
    redacted = _JWT_TOKEN.sub("[REDACTED]", redacted)
    redacted = _AWS_ACCESS_KEY.sub("[REDACTED]", redacted)
    redacted = _PROVIDER_API_KEY.sub("[REDACTED]", redacted)
    redacted = _GENERIC_PK_KEY.sub("[REDACTED]", redacted)
    return _ENV_SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", redacted)


def scrub_log_text_for_read(
    text: str,
    ctx: ReadScrubContext | None = None,
) -> str:
    """Scrub raw log text at read time, withholding it if held secrets are unavailable."""
    raw = str(text or "")
    if not raw:
        return ""
    if ctx is not None and ctx.held_values_unavailable:
        return HELD_SECRETS_WITHHELD_MARKER
    return redact_log_text(raw, ctx.secret_values if ctx is not None else ())


def scrub_text_for_read(
    text: str,
    ctx: ReadScrubContext | None = None,
    *,
    safe_when_unavailable: bool = False,
) -> str:
    """Scrub structured text at read time, withholding free-form text when unavailable."""
    raw = str(text or "")
    if not raw:
        return ""
    if ctx is not None and ctx.held_values_unavailable and not safe_when_unavailable:
        return HELD_SECRETS_WITHHELD_MARKER
    return redact_structured_text(raw, ctx.secret_values if ctx is not None else ())


def _is_sensitive_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_SENSITIVE_FIELD_KEY_RE.search(key.strip()))


def scrub_value_for_read(
    value: Any,
    ctx: ReadScrubContext | None = None,
    *,
    safe_keys: frozenset[str] = SAFE_METADATA_KEYS,
    redact_sensitive_keys: bool = True,
    _depth: int = 0,
    _inside_safe_key: bool = False,
) -> Any:
    """Recursively scrub a JSON-like stored payload at read time."""
    if _depth >= _MAX_SCRUB_DEPTH:
        return (
            HELD_SECRETS_WITHHELD_MARKER
            if (ctx and ctx.held_values_unavailable)
            else "[TRUNCATED]"
        )
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return scrub_text_for_read(value, ctx, safe_when_unavailable=_inside_safe_key)
    if isinstance(value, Mapping):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            if redact_sensitive_keys and _is_sensitive_key(key):
                if isinstance(item, str) and item:
                    cleaned[key] = "[REDACTED]"
                elif isinstance(item, (Mapping, list, tuple)):
                    cleaned[key] = scrub_value_for_read(
                        item,
                        ctx,
                        safe_keys=safe_keys,
                        redact_sensitive_keys=redact_sensitive_keys,
                        _depth=_depth + 1,
                        _inside_safe_key=False,
                    )
                else:
                    cleaned[key] = item
                continue
            key_is_safe = isinstance(key, str) and key in safe_keys
            cleaned[key] = scrub_value_for_read(
                item,
                ctx,
                safe_keys=safe_keys,
                redact_sensitive_keys=redact_sensitive_keys,
                _depth=_depth + 1,
                _inside_safe_key=key_is_safe,
            )
        return cleaned
    if isinstance(value, list):
        return [
            scrub_value_for_read(
                item,
                ctx,
                safe_keys=safe_keys,
                redact_sensitive_keys=redact_sensitive_keys,
                _depth=_depth + 1,
                _inside_safe_key=_inside_safe_key,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            scrub_value_for_read(
                item,
                ctx,
                safe_keys=safe_keys,
                redact_sensitive_keys=redact_sensitive_keys,
                _depth=_depth + 1,
                _inside_safe_key=_inside_safe_key,
            )
            for item in value
        ]
    return value


def scrub_diagnostics_document(
    document: Mapping[str, Any],
    ctx: ReadScrubContext | None = None,
) -> dict[str, Any]:
    """Scrub a loaded diagnostics JSON document at read time.

    Preserves safe diagnostics metadata (ids, exit code, timestamps, status)
    and scrubs log/file payloads through ``redact_log_text`` with any resolved
    held secret values. When ``ctx.held_values_unavailable`` is True, log and
    file payloads are replaced with ``HELD_SECRETS_WITHHELD_MARKER``.
    """
    unavailable = bool(ctx and ctx.held_values_unavailable)
    cleaned: dict[str, Any] = {}
    for key, value in document.items():
        if key in _DIAGNOSTICS_SAFE_KEYS:
            if isinstance(value, str):
                cleaned[key] = redact_structured_text(
                    value, ctx.secret_values if ctx is not None else ()
                )
            else:
                cleaned[key] = value
            continue
        if key in {"entrypoint_log", "process_logs", "authored_files"}:
            if isinstance(value, str):
                cleaned[key] = scrub_log_text_for_read(value, ctx)
            elif value is None:
                cleaned[key] = ""
            else:
                cleaned[key] = scrub_log_text_for_read(str(value), ctx)
            continue
        if key == "collection_errors" and isinstance(value, list):
            if unavailable:
                cleaned[key] = [HELD_SECRETS_WITHHELD_MARKER] if value else []
            else:
                cleaned[key] = [
                    redact_log_text(
                        str(item), ctx.secret_values if ctx is not None else ()
                    )
                    for item in value
                ]
            continue
        cleaned[key] = scrub_value_for_read(
            value, ctx, safe_keys=_DIAGNOSTICS_SAFE_KEYS
        )

    if unavailable:
        cleaned["scrub_withheld"] = True
    return cleaned


def scrub_sandbox_log_steps(
    steps: list[dict[str, Any]],
    ctx: ReadScrubContext | None = None,
) -> list[dict[str, Any]]:
    """Apply read-time scrubbing to normalized sandbox log steps and entries."""
    if not steps:
        return steps
    unavailable = bool(ctx and ctx.held_values_unavailable)
    scrubbed_steps: list[dict[str, Any]] = []
    for step in steps:
        entries = []
        for entry in step.get("entries") or []:
            next_entry = dict(entry)
            if isinstance(next_entry.get("message"), str) and next_entry["message"]:
                next_entry["message"] = scrub_log_text_for_read(
                    next_entry["message"], ctx
                )
            if isinstance(next_entry.get("detail"), str) and next_entry["detail"]:
                next_entry["detail"] = scrub_log_text_for_read(
                    next_entry["detail"], ctx
                )
            entries.append(next_entry)
        next_step = dict(step)
        step_name = next_step.get("name")
        if isinstance(step_name, str) and step_name:
            if unavailable and step_name not in _STATIC_STEP_NAMES:
                next_step["name"] = HELD_SECRETS_WITHHELD_MARKER
            else:
                next_step["name"] = redact_structured_text(
                    step_name, ctx.secret_values if ctx is not None else ()
                )
        next_step["entries"] = entries
        scrubbed_steps.append(next_step)
    return scrubbed_steps
