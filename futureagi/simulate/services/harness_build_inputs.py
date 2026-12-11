"""Validate and apply user-supplied inputs to resume a parked environment build.

Every supplied input is validated structurally (required fields, env var syntax,
reserved prefixes, credential file ownership & JSON shape, connector configuration)
and live-probed against third-party providers via ``harness_credential_probes`` before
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
from django.db import transaction
from django.utils import timezone

from simulate.credential_validation import check_credential_values
from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessCredentialFile,
    HostedHarnessJob,
)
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
from tfc.utils.api_errors import error_message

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
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:(?:API|ACCESS|SECRET|PRIVATE|AUTH|SIGNING|ENCRYPTION|MASTER)?KEYS?"
    r"|SECRETS?|TOKENS?|PASSWORDS?|PASS|PASSWD|PASSPHRASE|CREDENTIALS?|AUTH|PRIVATE"
    r"|CERT|DSN|COOKIES?|CONNECTION_?STRING|CONN_?STR)(?:$|_)",
    re.IGNORECASE,
)
_SENSITIVE_FIELD_ERROR = "This value is sensitive; submit it as a secret value."
_AGENT_CONFIG_VALUE_TYPES = (str, int, float, bool)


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
        return "Must be a valid environment variable name (letters, digits, underscores)."
    upper = cleaned.upper()
    if upper in _RESERVED_EXACT or any(upper.startswith(p) for p in _RESERVED_PREFIXES):
        return f"{cleaned} is reserved for platform-managed runtime settings."
    return None


def _is_sensitive_key(name: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(str(name or "")))


def _requested_fields(job: HostedHarnessJob) -> dict[str, Mapping[str, Any]]:
    fields = (build_input_request_of(job) or {}).get("fields")
    if not isinstance(fields, list):
        return {}
    return {
        str(spec.get("key") or "").strip(): spec
        for spec in fields
        if isinstance(spec, Mapping) and str(spec.get("key") or "").strip()
    }


def _agent_admission_error(agent: Mapping[str, Any]) -> str | None:
    from simulate.serializers.harness_job import HarnessAgentSerializer

    serializer = HarnessAgentSerializer(data=dict(agent))
    if agent.get("connector") not in serializer.fields["connector"].choices:
        return None
    if serializer.is_valid():
        return None
    return error_message(serializer.errors)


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

    pinned = pinned_credential_values(job)
    if pinned is not None:
        return dict(pinned)
    try:
        from simulate.services.hosted_harness_gateway import PlatformSecretResolver

        return PlatformSecretResolver().resolve(job)
    except Exception:
        return {}


def _run_live_probes(
    *,
    connector: str,
    merged_config: Mapping[str, Any],
    merged_values: Mapping[str, str],
    touched_aliases: set[str],
    touched_config_keys: set[str],
) -> tuple[dict[str, str], list[dict[str, Any]], set[str]]:
    """Execute read-only provider/target probes for any supplied credentials or target IDs.

    Returns ``(field_errors, serialized_probe_results, probed_config_keys)``. Hard rejections (401/403, bad
    URL, missing assistant/agent ID, routing mismatch) populate ``field_errors``; transient
    network errors are preserved in ``probes`` without falsely blaming valid keys.
    """
    from simulate.services.harness_credential_probes import (
        ProbeResult,
        probe_all,
        probe_livekit_phone_routing,
        probe_provider_target,
    )

    results: list[ProbeResult] = []
    probed_config_keys: set[str] = set()
    if touched_aliases:
        all_results = probe_all(merged_values)
        for res in all_results:
            if set(res.aliases) & touched_aliases:
                results.append(res)

    norm_connector = str(connector or "").strip().lower()
    target_id = ""
    target_field = ""
    if norm_connector == "vapi":
        target_id = str(merged_config.get("assistant_id") or "").strip()
        target_field = "assistant_id"
    elif norm_connector in ("retell", "retell_chat"):
        target_id = str(merged_config.get("agent_id") or "").strip()
        target_field = "agent_id"
    elif norm_connector == "livekit":
        target_id = str(merged_config.get("agent_name") or "").strip()
        target_field = "agent_name"

    provider_key_alias = (
        "VAPI_API_KEY"
        if norm_connector == "vapi"
        else ("RETELL_API_KEY" if norm_connector in ("retell", "retell_chat") else "")
    )
    should_probe_target = bool(target_id) and (
        target_field in touched_config_keys
        or (provider_key_alias and provider_key_alias in touched_aliases)
        or (
            norm_connector == "livekit"
            and bool(
                touched_aliases
                & {"LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"}
            )
        )
    )
    if should_probe_target:
        target_res = probe_provider_target(norm_connector, target_id, merged_values)
        if target_res is not None:
            results.append(target_res)
            probed_config_keys.add(target_field)

    if norm_connector == "phone" and (
        "phone_number" in touched_config_keys
        or bool(
            touched_aliases
            & {
                "LIVEKIT_URL",
                "LIVEKIT_API_KEY",
                "LIVEKIT_API_SECRET",
                "LIVEKIT_AGENT_NAME",
            }
        )
    ):
        routing_res = probe_livekit_phone_routing(
            str(merged_config.get("phone_number") or ""), merged_values
        )
        if routing_res is not None:
            results.append(routing_res)
            probed_config_keys.add("phone_number")

    field_errors: dict[str, str] = {}
    for res in results:
        if res.ok:
            continue
        if res.retryable and not res.rejected:
            continue
        if res.aliases:
            for alias in res.aliases:
                if alias in touched_aliases or len(res.aliases) == 1:
                    field_errors.setdefault(alias, res.message)
            if not any(alias in field_errors for alias in res.aliases):
                field_errors.setdefault(res.aliases[0], res.message)
        elif target_field:
            field_errors.setdefault(target_field, res.message)
        else:
            field_errors.setdefault(res.provider, res.message)

    return field_errors, [res.as_dict() for res in results], probed_config_keys


def validate_and_apply_build_inputs(
    job: HostedHarnessJob,
    *,
    inputs: Mapping[str, Any],
    user: User | None = None,
    validate_live: bool = True,
    guard: Callable[[HostedHarnessJob], None] | None = None,
) -> AppliedBuildInputs:
    """Validate user inputs, run live credential probes, persist (creating a new
    ``AgentVersion`` when agent config/credentials change), and re-pin ``job``."""
    from simulate.services.harness_agent_versions import (
        CredentialFile,
        Status,
        Trigger,
        _side_row,
        create_agent_version,
        queue_check,
    )
    from simulate.services.harness_design_review import move_build_to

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
            field_errors[bucket_name] = "Must be an object mapping variable names to strings."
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
        field_errors["secret_files"] = "Must be an object mapping file field keys to file references."

    # 3. Validate agent_config updates against connector rules.
    requested_fields = _requested_fields(job)
    agent_block = dict((job.payload or {}).get("agent") or {})
    connector = str(agent_block.get("connector") or "").strip().lower()
    merged_config = dict(agent_block.get("config") or {})
    if isinstance(raw_config, Mapping):
        for raw_key, raw_val in raw_config.items():
            key = str(raw_key or "").strip()
            if not key:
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

    if agent_config and connector in CONFIGURED_CONNECTORS:
        try:
            validate_connection(connector, merged_config)
        except ConnectionFieldError as exc:
            field_errors[exc.field] = str(exc)
    if agent_config:
        admission_error = _agent_admission_error(
            {**agent_block, "config": merged_config}
        )
        if admission_error:
            for key in agent_config:
                field_errors.setdefault(key, admission_error)

    # 4. Validate non-secret answers & required fields from active input_request.
    if isinstance(raw_answers, Mapping):
        for raw_key, raw_val in raw_answers.items():
            key = str(raw_key or "").strip()
            val = str(raw_val if raw_val is not None else "").strip()
            if key and val and (requested_fields.get(key) or {}).get("sensitive"):
                field_errors[key] = _SENSITIVE_FIELD_ERROR
                continue
            if key and val and not _is_sensitive_key(key):
                answers[key] = val[:2000]
    elif raw_answers:
        field_errors["answers"] = "Must be an object mapping field keys to answers."

    existing_values = _existing_credential_values(job)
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
                supplied_value = secret_values.get(key) or env_values.get(key) or existing_values.get(key)
            elif kind == "env_var":
                supplied_value = env_values.get(key) or secret_values.get(key) or existing_values.get(key)
            elif kind == "file":
                supplied_value = key if key in file_keys else existing_values.get(key)
            elif kind == "agent_config":
                supplied_value = merged_config.get(key)
            else:
                supplied_value = answers.get(key)

            if required and not str(supplied_value or "").strip():
                field_errors[key] = f"{spec.get('label') or key} is required."
                continue

            if supplied_value is not None and kind in ("env_var", "text", "choice", "agent_config"):
                val_str = str(supplied_value).strip()
                options = spec.get("options") or []
                if kind == "choice" and options and val_str:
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
                    if allowed_values and val_str not in (allowed_values | allowed_labels):
                        field_errors[key] = "Select one of the available options."

    if field_errors:
        raise HostedHarnessError(
            "build_input_validation_failed",
            "Please fix the highlighted fields before resuming the build.",
            status_code=422,
            details={"field_errors": field_errors, "probes": []},
        )

    # 5. Live read-only probes before mutating DB or creating a new AgentVersion.
    merged_values = {
        **existing_values,
        **env_values,
        **secret_values,
        **decoded_file_values,
    }
    touched_aliases = set(secret_values) | set(env_values) | set(decoded_file_values)
    touched_config_keys = set(agent_config)
    probes: list[dict[str, Any]] = []
    probed_config_keys: set[str] = set()
    if validate_live and (touched_aliases or touched_config_keys):
        probe_errors, probes, probed_config_keys = _run_live_probes(
            connector=connector,
            merged_config=merged_config,
            merged_values=merged_values,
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

    # 6. Persist validated inputs: create a new AgentVersion when versioned, else fallback.
    combined_kv = {**env_values, **secret_values}
    has_agent_changes = bool(combined_kv or resolved_files or agent_config)
    new_version_id: str | None = None
    new_version_number: int | None = None
    probed_aliases = {alias for probe in probes for alias in probe.get("aliases") or []}
    fully_probed = (
        bool(probes)
        and all(
            probe.get("ok")
            and not probe.get("retryable")
            and not probe.get("unverified")
            for probe in probes
        )
        and touched_aliases <= probed_aliases
        and touched_config_keys <= probed_config_keys
    )

    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("agent_version__agent_definition")
            .get(id=job.id)
        )
        if guard is not None:
            guard(locked)
        payload = dict(locked.payload or {})
        agent = dict(payload.get("agent") or {})
        secret_refs = dict(agent.get("secret_refs") or {})
        updated_config = dict(agent.get("config") or {})
        if agent_config:
            updated_config.update(agent_config)
            agent["config"] = updated_config

        if has_agent_changes and locked.agent_version_id is not None:
            parent_version = locked.agent_version
            definition = parent_version.agent_definition
            parent_runtime = _side_row(parent_version.id)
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
            if agent_config and set(agent_config) == {"target_system_prompt"} and not combined_kv and not resolved_files:
                trigger = Trigger.PROMPT
            elif agent_config and not combined_kv and not resolved_files:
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
                secret_values=combined_kv or None,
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
                                *combined_kv.keys(),
                                *(a for a, _, _ in resolved_files),
                                *agent_config.keys(),
                            ]
                        )[:8]
                    )
                )[:1024],
            )
            new_runtime = _side_row(new_version.id)
            if new_runtime is not None:
                if fully_probed and new_runtime.preflight_status == Status.PENDING:
                    report = dict(new_runtime.preflight_report or {})
                    report["probes"] = probes
                    HarnessAgentVersionRuntime.no_workspace_objects.filter(
                        id=new_runtime.id
                    ).update(
                        preflight_status=Status.PASSED,
                        preflight_report=report,
                        updated_at=timezone.now(),
                    )
                    new_runtime.preflight_status = Status.PASSED
                elif new_runtime.preflight_status == Status.PENDING:
                    queue_check(new_version)
                move_build_to(locked, new_runtime)
                # Refresh payload after move_build_to updated metadata pins.
                payload = dict(locked.payload or {})
                agent = dict(payload.get("agent") or {})
                if agent_config:
                    agent["config"] = updated_config
                secret_refs = dict(agent.get("secret_refs") or {})

            for name in combined_kv:
                secret_refs[name] = agent_version_secret_ref(name)
            for alias, _, _ in resolved_files:
                secret_refs[alias] = agent_version_secret_ref(alias)
            agent["secret_refs"] = secret_refs
            new_version_id = str(new_version.id)
            new_version_number = int(new_version.version_number)
        elif has_agent_changes:
            # Legacy unversioned build fallback: store in HostedHarnessSecret + opaque refs.
            if combined_kv:
                minted = mint_secret_refs(locked.organization, combined_kv)
                secret_refs.update(minted)
            for alias, content, legacy_ref in resolved_files:
                if legacy_ref is not None:
                    secret_refs[alias] = legacy_ref
                else:
                    minted = mint_secret_refs(
                        locked.organization, {alias: content.decode("utf-8", errors="replace")}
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
        merged_answers = {
            **(
                existing_user_inputs.get("answers")
                if isinstance(existing_user_inputs.get("answers"), dict)
                else {}
            ),
            **answers,
        }
        merged_env_names = sorted(
            {
                *(existing_user_inputs.get("configured_env_names") or []),
                *combined_kv.keys(),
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
            **(
                {"new_agent_version_id": new_version_id}
                if new_version_id
                else {}
            ),
        }
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])

    logger.info(
        "build_inputs_applied",
        job_id=str(job.id),
        new_agent_version_id=new_version_id,
        env_names=sorted(combined_kv.keys()),
        file_names=sorted(alias for alias, _, _ in resolved_files),
        config_keys=sorted(agent_config.keys()),
        answer_keys=sorted(answers.keys()),
        probe_count=len(probes),
    )
    return AppliedBuildInputs(
        new_agent_version_id=new_version_id,
        new_agent_version_number=new_version_number,
        configured_env_names=tuple(sorted(combined_kv.keys())),
        configured_file_names=tuple(sorted(alias for alias, _, _ in resolved_files)),
        updated_config_keys=tuple(sorted(agent_config.keys())),
        answers=answers,
        probes=probes,
    )
