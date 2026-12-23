"""Service layer for "World from your image" (container-image world inspections).

Inspects a pinned container image (`@sha256:...`), records human review across the four
sections (Tables, Tools, Personal data, Relationships) including PII column actions, proves
the world via ALK's four determinism/verification checks, and publishes an org-private
`HarnessEnvironmentRelease` (and, when a real PostgreSQL proof DSN is configured, an
ALK-proved companion starter `HarnessSuiteRelease`).
"""

from __future__ import annotations

import hashlib
import inspect
import ipaddress
import json
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict, cast
from uuid import UUID

import structlog
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessImageWorldInspection,
    HostedHarnessJob,
)
from simulate.models.harness_image_world import (
    PERSONAL_DATA_ACTIONS,
    RELEASE_NAME_MAX_LENGTH,
    RELEASE_NAME_REGEX,
    REVIEW_SECTIONS,
)
from simulate.selectors.agent_environments import in_scope
from simulate.services.harness_releases import (
    register_environment_release,
    register_release,
)
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    IPClass,
    SsrfBlocked,
    assert_url_host_public,
    classify_ip,
)

logger = structlog.get_logger(__name__)

AUTO_RUNTIME = "auto"

CONTAINER_IMAGE_PURPOSES: tuple[str, ...] = ("world", "agent")
DEFAULT_PURPOSE = "world"

CONTAINER_IMAGE_INPUT_MODALITIES: tuple[str, ...] = (
    "auto",
    "text",
    "ocr_document",
    "speech_asr",
    "multimodal_vqa",
    "procedural_sim",
)

SUPPORTED_AGENT_CONTRACT_PROTOCOLS: tuple[str, ...] = (
    "http_alk_invoke",
    "http_multipart",
    "http_json",
)

AGENT_CONTRACT_PROTOCOLS: tuple[str, ...] = (
    *SUPPORTED_AGENT_CONTRACT_PROTOCOLS,
    "cli_subprocess",
    "subprocess",
)

_PLATFORM_AGENT_MODE_KEY = "_platform_agent_mode"


@dataclass(frozen=True)
class _BuildOptions:
    purpose: str | None = None
    agent_contract: Mapping[str, Any] | None = None
    input_modality: str | None = None


_BUILD_OPTIONS_VAR: ContextVar[_BuildOptions | None] = ContextVar(
    "harness_image_world_build_options", default=None
)


@contextmanager
def build_options_scope(
    *,
    purpose: str | None = None,
    agent_contract: Mapping[str, Any] | None = None,
    input_modality: str | None = None,
):
    """Carry request-scoped agent-mode build options into `claim_image_world_build`."""
    token = _BUILD_OPTIONS_VAR.set(
        _BuildOptions(
            purpose=purpose,
            agent_contract=agent_contract,
            input_modality=input_modality,
        )
    )
    try:
        yield
    finally:
        _BUILD_OPTIONS_VAR.reset(token)

TRUSTED_PROBE_SOURCES: frozenset[str] = frozenset({"docker", "oci_registry"})
_VALID_CONTAINER_IMAGE_EXECUTORS: frozenset[str] = frozenset({"sandbox", "in_process"})

SUPPORTED_RUNTIMES: tuple[str, ...] = (
    HarnessImageWorldInspection.Runtime.POSTGRES_REST,
    HarnessImageWorldInspection.Runtime.POSTGRES_MCP,
    HarnessImageWorldInspection.Runtime.MYSQL_REST,
    HarnessImageWorldInspection.Runtime.MYSQL_MCP,
    HarnessImageWorldInspection.Runtime.SQLITE_REST,
    HarnessImageWorldInspection.Runtime.SQLITE_MCP,
)

CHECK_NAMES: tuple[str, ...] = (
    "starts_from_pinned_image",
    "resets_to_same_state_twice",
    "reference_solution_passes",
    "wrong_answer_fails",
)

INSPECTION_STAGES: tuple[tuple[str, str], ...] = (
    ("resolve_digest", "Resolve pinned digest"),
    ("verify_access", "Verify registry access"),
    ("detect_runtime", "Detect supported runtime"),
    ("inspect_schema", "Read schema, tools & personal data"),
)
INSPECTION_STAGE_IDS: frozenset[str] = frozenset(
    stage_id for stage_id, _ in INSPECTION_STAGES
)

DEFAULT_NOT_READ: tuple[dict[str, str], ...] = (
    {
        "id": "raw_rows",
        "label": "Table row values",
        "detail": "Rows are counted for scale, never read, sampled, or stored.",
    },
    {
        "id": "secrets",
        "label": "Runtime secrets & environment variables",
        "detail": (
            "Workspace secrets and host environment variables are never stored; "
            "optional registry credentials are used once during inspection and discarded."
        ),
    },
    {
        "id": "network",
        "label": "Live external services & network traffic",
        "detail": (
            "The image is never started; its files are copied out and read "
            "in a sealed sandbox."
        ),
    },
    {
        "id": "db_internals",
        "label": "Database triggers, stored procedures & unindexed constraints",
        "detail": (
            "Only declared tables, columns, primary/foreign keys, and basic CHECK/ENUM "
            "constraints are inspected; triggers, stored procedures, and implicit constraints "
            "are not covered."
        ),
    },
    {
        "id": "runtime_routes",
        "label": "Dynamic runtime routes, auth middleware & hidden business logic",
        "detail": (
            "Only declared OpenAPI/MCP tool schemas are read; dynamic routes, auth middleware "
            "outside the spec, and unexposed application side effects are not covered by this review."
        ),
    },
)

LIST_INSPECTIONS_LIMIT = 50

DEFAULT_REVIEWS: dict[str, bool] = dict.fromkeys(REVIEW_SECTIONS, False)
DEFAULT_CHECKS: dict[str, str] = dict.fromkeys(CHECK_NAMES, "not_run")

_RELEASE_NAME_RE = re.compile(RELEASE_NAME_REGEX)

# Strict OCI image repository (+ optional registry[:port] and optional :tag) before @sha256:...
_REPO_TAG_RE = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$"
)
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Matches ALK's shell-metacharacter validator including ~, !, whitespace, and control chars.
_SHELL_META_RE = re.compile(r"[;&|`$()<>\"'\\!*?\[\]{}~#\s\x00-\x1f\x7f]")

_EXAMPLE_SCHEMA_KEYS = frozenset({"example", "examples"})

_BAD_REQUEST_ALK_CODES = frozenset(
    {
        "image_ref_invalid",
        "image_ref_unpinned",
        "runtime_unsupported",
        "container_name_invalid",
    }
)
_CONFLICT_ALK_CODES = frozenset(
    {
        "container_world_unproved",
        "container_world_empty",
        "destination_not_empty",
    }
)
_FAILED_STAGE_BY_CODE: dict[str, str] = {
    "image_ref_invalid": "resolve_digest",
    "image_ref_unpinned": "resolve_digest",
    "image_not_found": "resolve_digest",
    "image_digest_mismatch": "resolve_digest",
    "private_registry_auth_required": "verify_access",
    "runtime_unsupported": "detect_runtime",
    "network_refused": "inspect_schema",
    "inspection_timeout": "inspect_schema",
    "image_probe_failed": "inspect_schema",
    "image_export_failed": "inspect_schema",
    "image_export_too_large": "inspect_schema",
    "image_schema_invalid": "inspect_schema",
    "container_world_empty": "inspect_schema",
    "container_world_unmaterializable": "inspect_schema",
    "db_path_not_found": "inspect_schema",
    "ddl_path_not_found": "inspect_schema",
    "openapi_path_not_found": "inspect_schema",
    "mcp_tools_path_not_found": "inspect_schema",
    "sqlite_introspect_failed": "inspect_schema",
    "ddl_introspect_failed": "inspect_schema",
    "openapi_parse_failed": "inspect_schema",
    "mcp_tools_parse_failed": "inspect_schema",
    "runtime_marker_invalid": "inspect_schema",
    "probe_config_invalid": "inspect_schema",
    "container_image_invalid": "inspect_schema",
    "unsupported_layer_compression": "inspect_schema",
}

_SAFE_PROBE_FAILURE_MESSAGE = (
    "Container image inspection failed. Check that the image digest is accessible "
    "and contains a valid database schema and tool specification."
)

_CLIENT_VISIBLE_ALK_CODES = frozenset(
    {
        "image_ref_invalid",
        "image_ref_unpinned",
        "image_digest_mismatch",
        "runtime_unsupported",
        "container_world_empty",
        "container_world_unproved",
        "container_name_invalid",
        "container_name_required",
        "fixture_seal_refused",
    }
)
_SAFE_ALK_FAILURE_MESSAGES: dict[str, str] = {
    "image_not_found": (
        "Container image could not be found in the registry. Verify the repository name "
        "and pinned @sha256 digest."
    ),
    "private_registry_auth_required": (
        "This container image is in a private registry and requires read-only credentials "
        "to inspect."
    ),
    "image_export_failed": (
        "Failed to read schema and specification files from the container image."
    ),
    "image_export_too_large": (
        "Container image schema or specification files exceed the maximum allowed inspection size."
    ),
    "network_refused": (
        "Container image attempted outbound network access during isolated inspection "
        "and was refused."
    ),
    "inspection_timeout": (
        "Container image inspection timed out. You can retry the inspection."
    ),
    "image_probe_failed": _SAFE_PROBE_FAILURE_MESSAGE,
    "image_schema_invalid": (
        "Container image schema is invalid or contains unsupported database objects."
    ),
    "container_world_unmaterializable": (
        "Container image schema could not be materialized into an isolated world."
    ),
    "db_path_not_found": (
        "Could not locate the SQLite database file declared by the container image."
    ),
    "ddl_path_not_found": (
        "Could not locate the SQL schema/DDL path declared by the container image."
    ),
    "openapi_path_not_found": (
        "Could not locate the OpenAPI specification file declared by the container image."
    ),
    "mcp_tools_path_not_found": (
        "Could not locate the MCP tools specification file declared by the container image."
    ),
    "sqlite_introspect_failed": (
        "Failed to inspect the SQLite database schema inside the container image."
    ),
    "ddl_introspect_failed": (
        "Failed to parse the SQL schema/DDL definitions inside the container image."
    ),
    "openapi_parse_failed": (
        "Failed to parse the OpenAPI specification inside the container image."
    ),
    "mcp_tools_parse_failed": (
        "Failed to parse the MCP tools specification inside the container image."
    ),
    "runtime_marker_invalid": (
        "The container image runtime metadata marker does not match the selected runtime."
    ),
    "probe_config_invalid": (
        "The container image probe configuration is invalid or unsupported."
    ),
    "authored_world_missing": (
        "Container image world has not been authored yet. Run hosted workspace authoring before proving or sealing."
    ),
    "authored_world_invalid": (
        "The authored container image world failed validation and cannot be proved or sealed."
    ),
    "authored_suite_missing": (
        "Container image starter suite has not been authored yet. Run hosted workspace authoring before sealing a suite."
    ),
    "authored_suite_empty": (
        "The authored starter suite contains no scenarios and cannot be sealed."
    ),
    "authored_suite_invalid": (
        "The authored starter suite failed validation and cannot be sealed."
    ),
    "container_authoring_incomplete": (
        "Container image world authoring did not finish cleanly before sealing."
    ),
    "fixture_seal_refused": (
        "Fixture inspections cannot be sealed as releases; inspect the pinned image via Docker."
    ),
    "container_image_inspection_invalid": (
        "Container image inspection payload is invalid for the selected runtime."
    ),
    "container_image_invalid": (
        "Container image inspection payload is invalid for the selected runtime."
    ),
    "unsupported_layer_compression": (
        "This container image uses zstd layer compression, which is not yet supported. "
        "Rebuild with gzip layers."
    ),
}
_DEFAULT_SAFE_ALK_MESSAGE = "Container image operation failed."

_SAFE_RELEASE_ERROR_MESSAGES: dict[str, str] = {
    "suite_scenario_unproved": (
        "Starter suite scenarios could not be proved against the container world."
    ),
    "suite_runtime_unproved": (
        "Starter suite requires a passing PostgreSQL runtime proof before registration."
    ),
}


@dataclass(frozen=True)
class _InspectionSnapshot:
    """Immutable snapshot of an inspection passed to ALK outside DB row locks."""

    image_ref: str
    runtime: str
    probe_source: str
    resolved_image_digest: str
    tables: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    personal_data: list[dict[str, Any]]
    relationships: list[dict[str, Any]]
    not_read: list[dict[str, str]]
    schema_sql: str
    inspected_at: str | None = None
    alk_inspection: dict[str, Any] | None = None
    artifact_sources: dict[str, str] | None = None


def normalize_artifact_sources(raw: Any) -> dict[str, str]:
    """Normalize ``artifact_sources`` to explicit ``{'tables': 'image'|'supplied', 'tools': ...}``."""
    result = {"tables": "image", "tools": "image"}
    if isinstance(raw, Mapping):
        for key in ("tables", "tools"):
            val = raw.get(key)
            if val in ("image", "supplied"):
                result[key] = str(val)
    return result


def _snapshot_of(inspection: HarnessImageWorldInspection) -> _InspectionSnapshot:
    inspected_at = inspection.inspected_at or inspection.created_at
    raw_alk = inspection.alk_inspection
    return _InspectionSnapshot(
        image_ref=inspection.image_ref,
        runtime=inspection.runtime,
        probe_source=inspection.probe_source,
        resolved_image_digest=inspection.resolved_image_digest,
        tables=[dict(item) for item in (inspection.tables or [])],
        tools=[dict(item) for item in (inspection.tools or [])],
        personal_data=[dict(item) for item in (inspection.personal_data or [])],
        relationships=[dict(item) for item in (inspection.relationships or [])],
        not_read=_extract_not_read(inspection.not_read),
        schema_sql=inspection.schema_sql or "",
        inspected_at=inspected_at.isoformat() if inspected_at else None,
        alk_inspection=dict(raw_alk) if isinstance(raw_alk, Mapping) else None,
        artifact_sources=normalize_artifact_sources(
            getattr(inspection, "artifact_sources", None)
        ),
    )


def _inspection_fingerprint(
    inspection: HarnessImageWorldInspection,
) -> tuple[str, str]:
    """Canonical version token detecting concurrent review or PII edits across lock gaps."""
    personal_data_json = json.dumps(
        inspection.personal_data or [], sort_keys=True, separators=(",", ":")
    )
    updated = inspection.updated_at.isoformat() if inspection.updated_at else ""
    return (personal_data_json, updated)


def _uuid_or_none(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _build_stages(
    *, failed_stage: str | None = None, detail: str = ""
) -> list[dict[str, str]]:
    """Build deterministic ordered inspection stage entries."""
    if failed_stage is None:
        return [
            {"id": stage_id, "label": label, "status": "done", "detail": ""}
            for stage_id, label in INSPECTION_STAGES
        ]
    target = failed_stage if failed_stage in INSPECTION_STAGE_IDS else "inspect_schema"
    stages: list[dict[str, str]] = []
    seen_failure = False
    for stage_id, label in INSPECTION_STAGES:
        if stage_id == target:
            stages.append(
                {
                    "id": stage_id,
                    "label": label,
                    "status": "failed",
                    "detail": detail,
                }
            )
            seen_failure = True
        elif not seen_failure:
            stages.append(
                {"id": stage_id, "label": label, "status": "done", "detail": ""}
            )
        else:
            stages.append(
                {"id": stage_id, "label": label, "status": "pending", "detail": ""}
            )
    return stages


def _normalize_stage_status(raw_status: Any) -> str:
    value = str(raw_status or "done").strip().lower()
    if value in {"done", "completed", "passed"}:
        return "done"
    if value == "failed":
        return "failed"
    if value == "running":
        return "running"
    if value in {"pending", "skipped"}:
        return "pending"
    return "done"


def _extract_stages(
    raw_stages: Any, *, failed_stage: str | None = None, detail: str = ""
) -> list[dict[str, str]]:
    """Allowlist stage entries from ALK or synthesize the canonical staged sequence."""
    if isinstance(raw_stages, list) and raw_stages:
        label_by_id = dict(INSPECTION_STAGES)
        extracted: list[dict[str, str]] = []
        for entry in raw_stages:
            stage_id = str(_get(entry, "id", "") or "").strip()
            if not stage_id:
                continue
            extracted.append(
                {
                    "id": stage_id,
                    "label": str(
                        _get(entry, "label") or label_by_id.get(stage_id) or stage_id
                    ),
                    "status": _normalize_stage_status(_get(entry, "status", "done")),
                    "detail": str(_get(entry, "detail") or ""),
                }
            )
        if extracted:
            return extracted
    return _build_stages(failed_stage=failed_stage, detail=detail)


def _extract_not_read(raw_items: Any) -> list[dict[str, str]]:
    """Allowlist privacy/scope guarantees while NEVER dropping any of the 5 default items.

    Merges/overrides defaults by `id` when ALK supplies matching items, and appends any
    additional ALK items after the defaults.
    """
    merged: dict[str, dict[str, str]] = {
        item["id"]: dict(item) for item in DEFAULT_NOT_READ
    }
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, str):
                text = entry.strip()
                if not text:
                    continue
                slug = re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_") or "item"
                if slug not in merged:
                    merged[slug] = {"id": slug, "label": text, "detail": text}
                continue
            item_id = str(_get(entry, "id", "") or "").strip()
            if not item_id:
                continue
            existing = merged.get(item_id)
            label = str(
                _get(entry, "label")
                or _get(entry, "title")
                or (existing["label"] if existing else "")
            ).strip()
            detail = str(
                _get(entry, "detail")
                or _get(entry, "description")
                or (existing["detail"] if existing else "")
            ).strip()
            if not label or not detail:
                continue
            merged[item_id] = {"id": item_id, "label": label, "detail": detail}
    return list(merged.values())


def _registry_secret_values(
    registry_auth: Mapping[str, str] | None,
) -> tuple[str, ...]:
    if registry_auth is None:
        return ()
    token = str(registry_auth.get("token", "") or "")
    username = str(registry_auth.get("username", "") or "")
    return tuple(v for v in (token, username) if v)


def _scrub_secrets(text: str, secret_values: Sequence[str] = ()) -> str:
    """Remove ephemeral credential values from any text before logging or returning."""
    scrubbed = str(text or "")
    for secret in secret_values:
        if secret and len(secret) >= 3:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed


def _scrub_structure(value: Any, secret_values: Sequence[str]) -> Any:
    if not secret_values:
        return value
    if isinstance(value, str):
        return _scrub_secrets(value, secret_values)
    if isinstance(value, Mapping):
        return {
            key: _scrub_structure(item, secret_values) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_scrub_structure(item, secret_values) for item in value]
    return value


def _scrub_error(
    exc: HostedHarnessError, secret_values: Sequence[str]
) -> HostedHarnessError:
    if not secret_values:
        return exc
    return HostedHarnessError(
        exc.code,
        _scrub_secrets(exc.message, secret_values),
        status_code=exc.status_code,
        retryable=exc.retryable,
        details=(_scrub_structure(exc.details, secret_values) if exc.details else None),
    )


def _stage_refusal(
    code: str,
    message: str,
    *,
    status_code: int,
    failed_stage: str,
    retryable: bool = False,
    extra_details: dict[str, Any] | None = None,
    raw_stages: Any = None,
) -> HostedHarnessError:
    details: dict[str, Any] = {
        "failed_stage": failed_stage,
        "stages": _extract_stages(
            raw_stages, failed_stage=failed_stage, detail=message
        ),
    }
    if extra_details:
        details.update(extra_details)
    return HostedHarnessError(
        code,
        message,
        status_code=status_code,
        retryable=retryable,
        details=details,
    )


_FORBIDDEN_REGISTRY_HOSTS = (
    frozenset(
        {
            "localhost",
            "host.docker.internal",
            "gateway.docker.internal",
        }
    )
    | METADATA_HOSTNAMES
)
_FORBIDDEN_REGISTRY_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".arpa",
)
_ALPHA_TLD_RE = re.compile(r"^[a-z]{2,63}$")
_REGISTRY_DNS_TIMEOUT_SECONDS = 5.0


def _extract_registry_host(name_part: str) -> str | None:
    """Return the normalized registry hostname from an OCI repository string, or None for implicit Docker Hub."""
    first, sep, _rest = name_part.partition("/")
    if not sep:
        return None
    if "." not in first and ":" not in first and first.lower() != "localhost":
        return None
    host = first.rsplit(":", 1)[0] if ":" in first else first
    return host.strip().lower().rstrip(".")


def _validate_registry_host(name_part: str) -> None:
    """Reject loopback, link-local, metadata, and private/internal registry hosts."""
    host = _extract_registry_host(name_part)
    if host is None:
        return
    if (
        not host
        or host in _FORBIDDEN_REGISTRY_HOSTS
        or host.endswith(_FORBIDDEN_REGISTRY_SUFFIXES)
    ):
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image registry host must be a public registry hostname.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if classify_ip(ip) is not IPClass.PUBLIC:
            raise _stage_refusal(
                "image_ref_invalid",
                "Container image registry host cannot target loopback, link-local, or private network addresses.",
                status_code=400,
                failed_stage="resolve_digest",
            )
        return
    if "." not in host:
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image registry host must be a public registry hostname.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    tld = host.rsplit(".", 1)[-1]
    if not _ALPHA_TLD_RE.fullmatch(tld):
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image registry host must be a public registry hostname.",
            status_code=400,
            failed_stage="resolve_digest",
        )


def _assert_registry_host_public(image_ref: str) -> None:
    """Resolve the image's registry host at pull time and reject private/loopback/metadata IPs."""
    name_part = image_ref.split("@", 1)[0]
    host = _extract_registry_host(name_part) or "registry-1.docker.io"
    try:
        assert_url_host_public(
            f"https://{host}",
            deadline=time.monotonic() + _REGISTRY_DNS_TIMEOUT_SECONDS,
        )
    except SsrfBlocked as exc:
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image registry host resolves to a private, loopback, or disallowed address.",
            status_code=400,
            failed_stage="verify_access",
        ) from exc
    except TimeoutError as exc:
        raise _stage_refusal(
            "inspection_timeout",
            "Timed out resolving the container image registry host.",
            status_code=504,
            retryable=True,
            failed_stage="verify_access",
        ) from exc


def validate_pinned_image_ref(image_ref: str, *, allow_tag: bool = False) -> str:
    """Validate a shell-safe OCI image reference.

    Requires an immutable lowercase ``@sha256:<64-hex>`` digest unless ``allow_tag=True``
    (used solely by ``inspect_image_world``, which resolves and pins tags before saving).
    """
    if not isinstance(image_ref, str) or not image_ref or len(image_ref) > 1024:
        raise _stage_refusal(
            "image_ref_invalid",
            "Provide a valid container image reference pinned with @sha256:<64-hex>.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    if (
        image_ref.startswith("-")
        or _SHELL_META_RE.search(image_ref)
        or ".." in image_ref
        or "//" in image_ref
    ):
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image reference contains invalid characters, leading flag, or whitespace.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    if "@" not in image_ref:
        if _REPO_TAG_RE.fullmatch(image_ref):
            if allow_tag:
                _validate_registry_host(image_ref)
                return image_ref
            raise _stage_refusal(
                "image_ref_unpinned",
                "Container image must be pinned with an immutable @sha256:<64-hex> digest (tags like :latest are not allowed).",
                status_code=400,
                failed_stage="resolve_digest",
            )
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image reference is not a valid image name.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    if image_ref.count("@") != 1:
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image reference is invalid.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    name_part, digest_part = image_ref.split("@", 1)
    if not name_part or not _REPO_TAG_RE.fullmatch(name_part):
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image repository name is invalid.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    if not _SHA256_DIGEST_RE.fullmatch(digest_part):
        raise _stage_refusal(
            "image_ref_invalid",
            "Container image digest must be a lowercase sha256:<64-hex> digest.",
            status_code=400,
            failed_stage="resolve_digest",
        )
    _validate_registry_host(name_part)
    return image_ref


def validate_runtime(runtime: str, *, allow_auto: bool = False) -> str:
    """Validate that runtime is one of the supported container-image world runtimes."""
    if isinstance(runtime, str):
        if allow_auto and runtime == AUTO_RUNTIME:
            return AUTO_RUNTIME
        if runtime in SUPPORTED_RUNTIMES:
            return runtime
    supported = (
        f"{AUTO_RUNTIME}, {', '.join(SUPPORTED_RUNTIMES)}"
        if allow_auto
        else ", ".join(SUPPORTED_RUNTIMES)
    )
    raise _stage_refusal(
        "runtime_unsupported",
        f"Unsupported runtime {runtime!r}. Supported runtimes: {supported}.",
        status_code=400,
        failed_stage="detect_runtime",
        extra_details={"supported_runtimes": list(SUPPORTED_RUNTIMES)},
    )


def validate_release_name(name: str) -> str:
    """Validate that a world release name matches ALK's slug pattern `^[a-z][a-z0-9_]*$`."""
    if (
        not isinstance(name, str)
        or len(name) > RELEASE_NAME_MAX_LENGTH
        or not _RELEASE_NAME_RE.fullmatch(name)
    ):
        raise HostedHarnessError(
            "container_name_invalid",
            "Release name must start with a lowercase letter and contain only lowercase letters, digits, and underscores.",
            status_code=400,
        )
    return name


def validate_purpose(purpose: str | None) -> str:
    """Validate container image inspection/build purpose ('world' or 'agent')."""
    if purpose is None:
        return DEFAULT_PURPOSE
    if isinstance(purpose, str) and purpose in CONTAINER_IMAGE_PURPOSES:
        return purpose
    raise _stage_refusal(
        "purpose_invalid",
        f"Unsupported container image purpose {purpose!r}. Expected one of: {', '.join(CONTAINER_IMAGE_PURPOSES)}.",
        status_code=400,
        failed_stage="resolve_digest",
    )


def validate_input_modality(input_modality: str | None) -> str | None:
    """Validate optional agent input modality override."""
    if input_modality is None:
        return None
    if (
        isinstance(input_modality, str)
        and input_modality in CONTAINER_IMAGE_INPUT_MODALITIES
    ):
        return input_modality
    raise HostedHarnessError(
        "input_modality_invalid",
        f"Unsupported input_modality {input_modality!r}. Expected one of: {', '.join(CONTAINER_IMAGE_INPUT_MODALITIES)}.",
        status_code=400,
    )


def _strip_platform_alk_keys(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Strip platform-only metadata keys before passing alk_inspection to strict ALK models."""
    return {k: v for k, v in raw.items() if k != _PLATFORM_AGENT_MODE_KEY}


def _extract_agent_contract_candidate(raw: Any) -> dict[str, Any] | None:
    """Strict allowlist extraction for a single agent contract candidate."""
    if raw is None:
        return None
    protocol = str(_get(raw, "protocol", "") or "").strip()
    if not protocol or protocol not in AGENT_CONTRACT_PROTOCOLS:
        return None

    raw_method = _get(raw, "method", "POST")
    method = str(raw_method).strip().upper() if raw_method else "POST"

    raw_path = _get(raw, "path", None)
    path = (
        str(raw_path).strip()
        if isinstance(raw_path, str) and raw_path.strip()
        else None
    )

    raw_port = _get(raw, "port", None)
    port: int | None = None
    if (
        isinstance(raw_port, int)
        and not isinstance(raw_port, bool)
        and 1 <= raw_port <= 65535
    ):
        port = raw_port

    raw_field = _get(raw, "field_name", None)
    field_name = (
        str(raw_field).strip()
        if isinstance(raw_field, str) and raw_field.strip()
        else None
    )

    raw_ct = _get(raw, "content_type", None)
    content_type = (
        str(raw_ct).strip() if isinstance(raw_ct, str) and raw_ct.strip() else None
    )

    raw_mod = _get(raw, "detected_input_modality", None)
    detected_input_modality = (
        str(raw_mod).strip() if isinstance(raw_mod, str) and raw_mod.strip() else None
    )

    raw_cmd = _get(raw, "command", None)
    command = (
        [str(item) for item in raw_cmd if item is not None]
        if isinstance(raw_cmd, (list, tuple))
        else []
    )

    raw_conf = _get(raw, "confidence", 0.0)
    try:
        confidence = float(raw_conf)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    raw_evidence = _get(raw, "evidence", None)
    evidence = (
        [str(item) for item in raw_evidence if item is not None]
        if isinstance(raw_evidence, (list, tuple))
        else []
    )

    return {
        "protocol": protocol,
        "method": method,
        "path": path,
        "port": port,
        "field_name": field_name,
        "content_type": content_type,
        "detected_input_modality": detected_input_modality,
        "command": command,
        "confidence": confidence,
        "evidence": evidence,
    }


def _extract_agent_contract_candidates(raw_items: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_items, (list, tuple)):
        return []
    extracted: list[dict[str, Any]] = []
    for item in raw_items:
        candidate = _extract_agent_contract_candidate(item)
        if candidate is not None:
            extracted.append(candidate)
    return extracted


def extract_inspection_purpose(inspection: HarnessImageWorldInspection) -> str:
    """Return the persisted purpose ('world' or 'agent') for an inspection row."""
    raw_alk = getattr(inspection, "alk_inspection", None)
    if isinstance(raw_alk, Mapping):
        platform_meta = raw_alk.get(_PLATFORM_AGENT_MODE_KEY)
        if isinstance(platform_meta, Mapping):
            meta_purpose = platform_meta.get("purpose")
            if (
                isinstance(meta_purpose, str)
                and meta_purpose in CONTAINER_IMAGE_PURPOSES
            ):
                return meta_purpose
        alk_purpose = raw_alk.get("purpose")
        if isinstance(alk_purpose, str) and alk_purpose in CONTAINER_IMAGE_PURPOSES:
            return alk_purpose
    return DEFAULT_PURPOSE


def extract_agent_contract_candidates(
    inspection: HarnessImageWorldInspection,
) -> list[dict[str, Any]]:
    """Return allowlisted `agent_contract_candidates` persisted on an inspection row."""
    raw_alk = getattr(inspection, "alk_inspection", None)
    if isinstance(raw_alk, Mapping):
        return _extract_agent_contract_candidates(
            raw_alk.get("agent_contract_candidates")
        )
    return []


def extract_selected_agent_contract(
    inspection: HarnessImageWorldInspection,
) -> dict[str, Any] | None:
    """Return the user-selected agent contract persisted on an inspection row, if any."""
    raw_alk = getattr(inspection, "alk_inspection", None)
    if isinstance(raw_alk, Mapping):
        platform_meta = raw_alk.get(_PLATFORM_AGENT_MODE_KEY)
        if isinstance(platform_meta, Mapping):
            return _extract_agent_contract_candidate(
                platform_meta.get("agent_contract")
            )
    return None


def extract_input_modality(inspection: HarnessImageWorldInspection) -> str | None:
    """Return the persisted agent input modality on an inspection row, if any."""
    raw_alk = getattr(inspection, "alk_inspection", None)
    if isinstance(raw_alk, Mapping):
        platform_meta = raw_alk.get(_PLATFORM_AGENT_MODE_KEY)
        if isinstance(platform_meta, Mapping):
            raw_mod = platform_meta.get("input_modality")
            if (
                isinstance(raw_mod, str)
                and raw_mod in CONTAINER_IMAGE_INPUT_MODALITIES
            ):
                return raw_mod
    return None


def _select_top_contract_candidate(
    candidates: Sequence[Mapping[str, Any]],
    *,
    supported_only: bool = False,
) -> dict[str, Any] | None:
    pool = (
        [
            item
            for item in candidates
            if str(item.get("protocol") or "").strip()
            in SUPPORTED_AGENT_CONTRACT_PROTOCOLS
        ]
        if supported_only
        else list(candidates)
    )
    if not pool:
        return None
    best = max(pool, key=lambda item: float(item.get("confidence", 0.0) or 0.0))
    return dict(best)


def _inspection_used_registry_auth(inspection: HarnessImageWorldInspection) -> bool:
    raw_alk = getattr(inspection, "alk_inspection", None)
    if isinstance(raw_alk, Mapping):
        platform_meta = raw_alk.get(_PLATFORM_AGENT_MODE_KEY)
        if isinstance(platform_meta, Mapping):
            return bool(platform_meta.get("used_registry_auth"))
    return False


def _default_name_for_image(image_ref: str) -> str:
    repo = image_ref.split("@", 1)[0]
    last_segment = repo.rsplit("/", 1)[-1]
    base = last_segment.split(":", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9_]+", "_", base).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"w_{slug}" if slug else "w_image_world"
    return slug[:RELEASE_NAME_MAX_LENGTH]


def _get(obj: Any, field: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(field, default)
    return getattr(obj, field, default)


def _strip_examples(value: Any) -> Any:
    """Recursively strip `example` / `examples` keys from JSON schema objects."""
    if isinstance(value, Mapping):
        return {
            str(key): _strip_examples(item)
            for key, item in value.items()
            if str(key).lower() not in _EXAMPLE_SCHEMA_KEYS
        }
    if isinstance(value, list):
        return [_strip_examples(item) for item in value]
    return value


_RUNTIME_TO_SOURCE_ENGINE: dict[str, str] = {
    HarnessImageWorldInspection.Runtime.POSTGRES_REST: "postgres",
    HarnessImageWorldInspection.Runtime.POSTGRES_MCP: "postgres",
    HarnessImageWorldInspection.Runtime.MYSQL_REST: "mysql",
    HarnessImageWorldInspection.Runtime.MYSQL_MCP: "mysql",
    HarnessImageWorldInspection.Runtime.SQLITE_REST: "sqlite",
    HarnessImageWorldInspection.Runtime.SQLITE_MCP: "sqlite",
}


def _infer_logical_type(native_type: str, logical_type_cls: Any) -> Any:
    """Map a SQL native type string to ALK's canonical ``LogicalType`` enum."""
    base = native_type.strip().upper().split("(", 1)[0].strip()
    if base in {"BOOL", "BOOLEAN"}:
        return logical_type_cls.BOOLEAN
    if base in {
        "INT",
        "INTEGER",
        "BIGINT",
        "SMALLINT",
        "TINYINT",
        "MEDIUMINT",
        "SERIAL",
        "BIGSERIAL",
        "SMALLSERIAL",
        "INT2",
        "INT4",
        "INT8",
    }:
        return logical_type_cls.INTEGER
    if base in {
        "FLOAT",
        "DOUBLE",
        "DOUBLE PRECISION",
        "REAL",
        "NUMERIC",
        "DECIMAL",
        "MONEY",
    }:
        return logical_type_cls.NUMBER
    if base == "UUID":
        return logical_type_cls.UUID
    if base.startswith("TIMESTAMP") or base == "DATETIME":
        return logical_type_cls.TIMESTAMP
    if base == "DATE":
        return logical_type_cls.DATE
    if base in {"JSON", "JSONB"}:
        return logical_type_cls.JSON
    if base in {"BYTEA", "BLOB", "BINARY", "VARBINARY"}:
        return logical_type_cls.BINARY
    return logical_type_cls.STRING


def _normalize_tool_source(raw_kind: Any, *, runtime: str) -> str:
    kind = str(raw_kind or "").strip().lower()
    if "openapi" in kind or kind in {"rest", "http"}:
        return "openapi"
    if "mcp" in kind:
        return "mcp"
    return "openapi" if runtime.endswith("_rest") else "mcp"


def _extract_tables(
    source_model: Any, table_row_counts: Any = None
) -> list[dict[str, Any]]:
    """Strict allowlist extraction from ALK's canonical ``SourceModel.tables`` + ``table_row_counts``."""
    raw_tables = _get(source_model, "tables") or []
    counts = table_row_counts if isinstance(table_row_counts, Mapping) else {}
    tables: list[dict[str, Any]] = []
    for table in raw_tables:
        table_name = str(_get(table, "name", ""))
        pk_cols = {str(col) for col in (_get(table, "primary_key") or ())}
        columns: list[dict[str, Any]] = []
        for col in _get(table, "columns") or ():
            col_name = str(_get(col, "name", ""))
            native_type = str(_get(col, "native_type") or "")
            logical_type = _get(col, "logical_type")
            logical_str = (
                str(logical_type.value)
                if hasattr(logical_type, "value")
                else str(logical_type or "")
            )
            col_type = native_type or logical_str or "TEXT"
            default_expr = _get(col, "default_expression", None)
            col_entry: dict[str, Any] = {
                "name": col_name,
                "type": col_type,
                "nullable": bool(_get(col, "nullable", True)),
                "primary_key": col_name in pk_cols,
                "default": None if default_expr is None else str(default_expr),
            }
            raw_enums = _get(col, "enum_values") or ()
            enum_values = [str(v) for v in raw_enums if v is not None]
            if enum_values:
                col_entry["enum_values"] = enum_values
            columns.append(col_entry)
        tables.append(
            {
                "name": table_name,
                "columns": columns,
                "row_count": int(counts.get(table_name, 0) or 0),
            }
        )
    return tables


def _extract_tools(
    tool_definitions: Any,
    source_model: Any = None,
    *,
    runtime: str = "",
) -> list[dict[str, Any]]:
    """Strict allowlist extraction from ALK's ``tool_definitions`` (``ToolDefinition``) + ``SourceModel.actions``."""
    action_sources: dict[str, str] = {}
    for action in _get(source_model, "actions") or ():
        action_name = str(_get(action, "name", ""))
        if action_name:
            action_sources[action_name] = _normalize_tool_source(
                _get(action, "implementation_kind"), runtime=runtime
            )

    tools: list[dict[str, Any]] = []
    for tool in tool_definitions or ():
        tool_name = str(_get(tool, "name", ""))
        raw_params = _get(tool, "parameters")
        params = (
            _strip_examples(raw_params)
            if isinstance(raw_params, Mapping)
            else {"type": "object", "properties": {}}
        )
        label = tool_name.replace("_", " ").strip().title() or tool_name
        tools.append(
            {
                "name": tool_name,
                "label": label,
                "description": str(_get(tool, "description") or ""),
                "parameters": params,
                "mutates_state": bool(_get(tool, "mutates_state", False)),
                "source": action_sources.get(
                    tool_name, _normalize_tool_source("", runtime=runtime)
                ),
            }
        )
    return tools


def _extract_personal_data(raw_items: Any) -> list[dict[str, Any]]:
    """Strict allowlist extraction matching ALK's `PersonalDataColumn` model (never raw values)."""
    items: list[dict[str, Any]] = []
    for entry in raw_items or []:
        action = str(_get(entry, "action") or "replace_with_generated_data")
        if action not in PERSONAL_DATA_ACTIONS:
            action = "replace_with_generated_data"
        items.append(
            {
                "table": str(_get(entry, "table", "")),
                "column": str(_get(entry, "column", "")),
                "kind": str(_get(entry, "kind", "")),
                "action": action,
            }
        )
    return items


def _extract_relationships(source_model: Any) -> list[dict[str, Any]]:
    """Strict allowlist extraction from ALK's canonical ``SourceModel.tables[*].foreign_keys``."""
    items: list[dict[str, Any]] = []
    for table in _get(source_model, "tables") or ():
        from_table = str(_get(table, "name", ""))
        for fk in _get(table, "foreign_keys") or ():
            from_cols = _get(fk, "columns") or ()
            to_table = str(_get(fk, "referenced_table", ""))
            to_cols = _get(fk, "referenced_columns") or ()
            for from_col, to_col in zip(from_cols, to_cols, strict=False):
                items.append(
                    {
                        "from_table": from_table,
                        "from_column": str(from_col),
                        "to_table": to_table,
                        "to_column": str(to_col),
                    }
                )
    return items


def _map_container_image_error(
    exc: Any,
    *,
    image_ref: str,
    runtime: str,
    secret_values: Sequence[str] = (),
) -> HostedHarnessError:
    """Translate ALK `ContainerImageError` to a structured `HostedHarnessError`."""
    code = str(exc.code)
    retryable = bool(getattr(exc, "retryable", False)) or code == "inspection_timeout"
    if code in _BAD_REQUEST_ALK_CODES:
        status_code = 400
    elif code in _CONFLICT_ALK_CODES:
        status_code = 409
    else:
        # IMPORTANT: private_registry_auth_required intentionally uses 422 (NOT 401)
        # so frontend global axios 401 logout interceptors are never triggered.
        status_code = 422

    raw_stage = getattr(exc, "failed_stage", None)
    failed_stage = (
        str(raw_stage)
        if isinstance(raw_stage, str) and raw_stage in INSPECTION_STAGE_IDS
        else _FAILED_STAGE_BY_CODE.get(code, "inspect_schema")
    )
    raw_stages = getattr(exc, "stages", None)
    scrubbed_detail = _scrub_secrets(
        str(getattr(exc, "detail", "") or ""), secret_values
    )

    extra_details: dict[str, Any] = {}
    if code == "private_registry_auth_required":
        extra_details["needs_registry_auth"] = True
    elif code == "runtime_unsupported":
        extra_details["supported_runtimes"] = list(SUPPORTED_RUNTIMES)

    logger.info(
        "container_image_inspection_failed",
        code=code,
        failed_stage=failed_stage,
        runtime=runtime,
    )

    if code in _CLIENT_VISIBLE_ALK_CODES:
        message = scrubbed_detail or _SAFE_ALK_FAILURE_MESSAGES.get(
            code, _DEFAULT_SAFE_ALK_MESSAGE
        )
    else:
        logger.warning(
            "container_image_alk_error",
            code=code,
            image_ref=image_ref,
            runtime=runtime,
            failed_stage=failed_stage,
            detail=scrubbed_detail,
        )
        message = _SAFE_ALK_FAILURE_MESSAGES.get(code, _DEFAULT_SAFE_ALK_MESSAGE)

    scrubbed_stages = (
        _scrub_structure(raw_stages, secret_values) if raw_stages else None
    )
    return _stage_refusal(
        code,
        message,
        status_code=status_code,
        failed_stage=failed_stage,
        retryable=retryable,
        extra_details=extra_details,
        raw_stages=scrubbed_stages,
    )


def _map_release_error(
    exc: Any,
    *,
    image_ref: str,
    runtime: str,
    secret_values: Sequence[str] = (),
) -> HostedHarnessError:
    """Translate ALK `ReleaseError` into a sanitized `HostedHarnessError`."""
    code = str(getattr(exc, "code", "") or "release_invalid")
    detail = _scrub_secrets(
        str(getattr(exc, "detail", None) or str(exc) or ""), secret_values
    )
    logger.warning(
        "container_image_release_error",
        code=code,
        image_ref=image_ref,
        runtime=runtime,
        detail=detail,
    )
    return HostedHarnessError(
        code,
        _SAFE_RELEASE_ERROR_MESSAGES.get(
            code, "Container image release sealing failed."
        ),
        status_code=422,
    )


def _map_validation_error(
    exc: Any, *, image_ref: str, runtime: str
) -> HostedHarnessError:
    """Translate Pydantic `ValidationError` on inspection payloads into a 422 error."""
    error_count = exc.error_count() if hasattr(exc, "error_count") else 1
    logger.warning(
        "container_image_validation_error",
        image_ref=image_ref,
        runtime=runtime,
        error_count=error_count,
    )
    return HostedHarnessError(
        "container_image_inspection_invalid",
        "Container image inspection payload is invalid for the selected runtime.",
        status_code=422,
    )


def _personal_data_overlay(
    personal_data: Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    return [
        {
            "table": str(item.get("table", "")),
            "column": str(item.get("column", "")),
            "kind": str(item.get("kind", "")),
            "action": str(item.get("action", "replace_with_generated_data")),
        }
        for item in (personal_data or [])
        if isinstance(item, Mapping)
    ]


def _serialize_alk_inspection(result: Any) -> dict[str, Any]:
    if hasattr(result, "model_dump") and callable(result.model_dump):
        dumped = result.model_dump(mode="json")
        if not isinstance(dumped, dict):
            raise HostedHarnessError(
                "image_inspect_failed",
                "Container image inspector returned an unserializable inspection payload.",
                status_code=502,
            )
        return dumped
    if isinstance(result, Mapping):
        try:
            dumped = json.loads(json.dumps(dict(result)))
        except (TypeError, ValueError) as exc:
            raise HostedHarnessError(
                "image_inspect_failed",
                "Container image inspector returned an unserializable inspection payload.",
                status_code=502,
            ) from exc
        if not isinstance(dumped, dict):
            raise HostedHarnessError(
                "image_inspect_failed",
                "Container image inspector returned an unserializable inspection payload.",
                status_code=502,
            )
        return dumped
    raise HostedHarnessError(
        "image_inspect_failed",
        "Container image inspector returned an unsupported inspection payload.",
        status_code=502,
    )


def _build_alk_inspection(
    alk_inspection_cls: Any, snapshot: _InspectionSnapshot
) -> Any:
    """Build ALK's canonical ``ContainerImageInspection`` from a DB snapshot.

    Uses the persisted canonical ``alk_inspection`` JSON (with reviewed ``personal_data``
    overlaid) when available, preserving CHECKs, UNIQUE keys, ENUMs, and evidence verbatim.
    Falls back to legacy reconstruction for rows inspected before migration 0162.
    Preserves the exact stored ``probe_source`` without defaulting to ``"docker"`` so
    ALK's deserialized trust boundary (live digest re-verification and fixture seal refusal)
    cannot be bypassed.
    """
    if isinstance(snapshot.alk_inspection, Mapping):
        doc = {
            **_strip_platform_alk_keys(snapshot.alk_inspection),
            "personal_data": _personal_data_overlay(snapshot.personal_data),
        }
        return alk_inspection_cls.model_validate(doc)

    from fi.alk.harness.source_model import (
        ForeignKey,
        LogicalType,
        SourceAction,
        SourceColumn,
        SourceModel,
        SourceTable,
    )

    fks_by_table: dict[str, list[dict[str, str]]] = {}
    for rel in snapshot.relationships or []:
        from_table = str(rel.get("from_table") or "")
        from_col = str(rel.get("from_column") or "")
        to_table = str(rel.get("to_table") or "")
        to_col = str(rel.get("to_column") or "")
        if from_table and from_col and to_table and to_col:
            fks_by_table.setdefault(from_table, []).append(
                {
                    "from_column": from_col,
                    "to_table": to_table,
                    "to_column": to_col,
                }
            )

    source_tables: list[Any] = []
    table_row_counts: dict[str, int] = {}
    for table in snapshot.tables or []:
        table_name = str(table.get("name") or "")
        if not table_name:
            continue
        raw_cols = table.get("columns") or []
        col_names: set[str] = set()
        source_cols: list[Any] = []
        pk_cols: list[str] = []
        for col in raw_cols:
            col_name = str(col.get("name") or "")
            if not col_name:
                continue
            col_names.add(col_name)
            native_type = str(col.get("type") or "")
            default_val = col.get("default", None)
            has_default = default_val is not None
            raw_enums = col.get("enum_values") or ()
            enum_values = tuple(str(v) for v in raw_enums if v is not None)
            logical_type = (
                LogicalType.ENUM
                if enum_values
                else _infer_logical_type(native_type, LogicalType)
            )
            source_cols.append(
                SourceColumn(
                    name=col_name,
                    logical_type=logical_type,
                    native_type=native_type,
                    nullable=bool(col.get("nullable", True)),
                    has_default=has_default,
                    default_expression=str(default_val) if has_default else None,
                    enum_values=enum_values,
                )
            )
            if col.get("primary_key"):
                pk_cols.append(col_name)

        table_fks = [
            ForeignKey(
                columns=(fk["from_column"],),
                referenced_table=fk["to_table"],
                referenced_columns=(fk["to_column"],),
            )
            for fk in fks_by_table.get(table_name, [])
            if fk["from_column"] in col_names
        ]
        source_tables.append(
            SourceTable(
                name=table_name,
                columns=tuple(source_cols),
                primary_key=tuple(pk_cols),
                foreign_keys=tuple(table_fks),
            )
        )
        table_row_counts[table_name] = int(table.get("row_count", 0) or 0)

    source_actions: list[Any] = []
    tool_definitions: list[dict[str, Any]] = []
    for tool in snapshot.tools or []:
        tool_name = str(tool.get("name") or "")
        if not tool_name:
            continue
        raw_params = tool.get("parameters")
        params = (
            dict(raw_params)
            if isinstance(raw_params, Mapping)
            else {"type": "object", "properties": {}}
        )
        mutates_state = bool(tool.get("mutates_state", False))
        description = str(tool.get("description") or "").strip() or tool_name
        tool_definitions.append(
            {
                "name": tool_name,
                "description": description,
                "parameters": params,
                "mutates_state": mutates_state,
            }
        )
        source_actions.append(
            SourceAction(
                name=tool_name,
                input_schema=params,
                implementation_kind=_normalize_tool_source(
                    tool.get("source"), runtime=snapshot.runtime
                ),
                implementation_ref=tool_name,
                effect="mutating" if mutates_state else "read_only",
            )
        )

    pinned_digest = (
        snapshot.image_ref.split("@", 1)[1] if "@" in snapshot.image_ref else ""
    )
    engine = _RUNTIME_TO_SOURCE_ENGINE.get(snapshot.runtime, "sqlite")
    source_model = SourceModel.create(
        source_digest=pinned_digest,
        engine=engine,
        tables=tuple(source_tables),
        actions=tuple(source_actions),
    )

    payload: dict[str, Any] = {
        "image_ref": snapshot.image_ref,
        "runtime": snapshot.runtime,
        "probe_source": snapshot.probe_source,
        "resolved_image_digest": snapshot.resolved_image_digest or None,
        "source_model": source_model,
        "table_row_counts": table_row_counts,
        "tool_definitions": tool_definitions,
        "personal_data": snapshot.personal_data,
        "schema_sql": snapshot.schema_sql,
    }
    if snapshot.inspected_at:
        payload["inspected_at"] = snapshot.inspected_at
    if snapshot.not_read:
        payload["not_read"] = snapshot.not_read
    if snapshot.artifact_sources is not None:
        payload["artifact_sources"] = normalize_artifact_sources(
            snapshot.artifact_sources
        )
    return alk_inspection_cls.model_validate(payload)


def _container_image_executor(*, unavailable_code: str) -> str:
    raw = getattr(settings, "HARNESS_CONTAINER_IMAGE_EXECUTOR", "sandbox")
    executor = raw.strip().lower() if isinstance(raw, str) else ""
    if executor not in _VALID_CONTAINER_IMAGE_EXECUTORS:
        logger.warning(
            "container_image_executor_invalid",
            executor=executor,
        )
        raise HostedHarnessError(
            unavailable_code,
            "Container image execution mode is misconfigured.",
            status_code=503,
        )
    return executor


def _alk_inspect(
    image_ref: str,
    runtime: str,
    *,
    purpose: str = DEFAULT_PURPOSE,
    registry_auth: Mapping[str, str] | None = None,
    openapi_spec: Any = None,
    mcp_tools: Any = None,
    schema_sql: str | None = None,
) -> Any:
    executor = _container_image_executor(
        unavailable_code="container_image_inspector_unavailable"
    )
    if executor == "sandbox":
        from simulate.services.harness_image_world_sandbox import inspect_in_sandbox

        _assert_registry_host_public(image_ref)
        sandbox_kwargs: dict[str, Any] = {
            "registry_auth": registry_auth,
            "openapi_spec": openapi_spec,
            "mcp_tools": mcp_tools,
            "schema_sql": schema_sql,
        }
        if purpose != DEFAULT_PURPOSE:
            sig = inspect.signature(inspect_in_sandbox)
            if "purpose" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
                sandbox_kwargs["purpose"] = purpose
        return inspect_in_sandbox(
            image_ref,
            runtime,
            **sandbox_kwargs,
        )

    secret_values = _registry_secret_values(registry_auth)

    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            RegistryAuth,
            inspect_container_image,
        )
        from pydantic import ValidationError
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_inspector_unavailable",
            "Container image inspection runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    _assert_registry_host_public(image_ref)

    kwargs: dict[str, Any] = {"image_ref": image_ref, "runtime": runtime}
    if purpose != DEFAULT_PURPOSE:
        kwargs["purpose"] = purpose
    if registry_auth is not None:
        try:
            kwargs["registry_auth"] = RegistryAuth(
                username=str(registry_auth.get("username", "")),
                token=str(registry_auth.get("token", "")),
            )
        except (ValidationError, ValueError) as exc:
            raise HostedHarnessError(
                "registry_auth_invalid",
                "Registry credentials contain invalid or disallowed characters.",
                status_code=400,
            ) from exc
    if openapi_spec is not None:
        kwargs["supplied_openapi_spec"] = openapi_spec
    if mcp_tools is not None:
        kwargs["supplied_mcp_tools"] = mcp_tools
    if schema_sql is not None:
        kwargs["supplied_schema_sql"] = schema_sql

    try:
        return inspect_container_image(**kwargs)
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc,
            image_ref=image_ref,
            runtime=runtime,
            secret_values=secret_values,
        ) from exc
    except ValidationError as exc:
        raise _map_validation_error(exc, image_ref=image_ref, runtime=runtime) from exc


def _alk_prove(
    snapshot: _InspectionSnapshot,
    world_dir: Path | None = None,
    *,
    suite_dir: Path | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> Any:
    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            ContainerImageInspection,
            prove_container_world,
        )
        from fi.alk.harness.releases import ReleaseError
        from pydantic import ValidationError
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_prover_unavailable",
            "Container image proof runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    if world_dir is None:
        raise HostedHarnessError(
            "authored_world_missing",
            _SAFE_ALK_FAILURE_MESSAGES["authored_world_missing"],
            status_code=422,
        )

    try:
        alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
        return prove_container_world(
            alk_inspection,
            Path(world_dir),
            suite_dir=Path(suite_dir) if suite_dir is not None else None,
            verify_digest=verify_digest,
        )
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc
    except ReleaseError as exc:
        raise _map_release_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc
    except ValidationError as exc:
        raise _map_validation_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc


def _alk_seal(
    snapshot: _InspectionSnapshot,
    world_dir: Path | None,
    destination: Path,
    *,
    name: str,
    suite_dir: Path | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            ContainerImageInspection,
            seal_container_world,
        )
        from fi.alk.harness.releases import ReleaseError
        from pydantic import ValidationError
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_sealer_unavailable",
            "Container image sealing runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    if world_dir is None:
        raise HostedHarnessError(
            "authored_world_missing",
            _SAFE_ALK_FAILURE_MESSAGES["authored_world_missing"],
            status_code=422,
        )

    try:
        alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
        return cast(
            dict[str, Any],
            seal_container_world(
                alk_inspection,
                Path(world_dir),
                destination,
                name=name,
                suite_dir=Path(suite_dir) if suite_dir is not None else None,
                verify_digest=verify_digest,
            ),
        )
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc
    except ReleaseError as exc:
        raise _map_release_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc
    except ValidationError as exc:
        raise _map_validation_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc


def _alk_seal_suite(
    snapshot: _InspectionSnapshot,
    env_dest: Path,
    suite_source_dir: Path | None,
    suite_dest: Path,
    *,
    name: str,
    postgres_dsn: str,
) -> dict[str, Any]:
    """Seal and PostgreSQL-prove a harness-authored companion starter suite strictly via ALK."""
    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            ContainerImageInspection,
            seal_container_suite,
        )
        from fi.alk.harness.releases import ReleaseError
        from pydantic import ValidationError
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_sealer_unavailable",
            "Container image suite sealing runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    if suite_source_dir is None:
        raise HostedHarnessError(
            "authored_suite_missing",
            _SAFE_ALK_FAILURE_MESSAGES["authored_suite_missing"],
            status_code=422,
        )

    dsn_secrets: list[str] = []
    if postgres_dsn:
        dsn_secrets.append(postgres_dsn)
        # Also scrub embedded password portion if the DSN has user:password@host form.
        if "://" in postgres_dsn and "@" in postgres_dsn:
            authority = postgres_dsn.split("://", 1)[1].split("@", 1)[0]
            if ":" in authority:
                dsn_password = authority.split(":", 1)[1]
                if dsn_password:
                    dsn_secrets.append(dsn_password)

    pg_errors: list[type[BaseException]] = [OSError]
    try:
        import psycopg

        pg_errors.append(psycopg.Error)
    except ImportError:
        pass
    try:
        import psycopg2

        pg_errors.append(psycopg2.Error)
    except ImportError:
        pass

    try:
        alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
        return cast(
            dict[str, Any],
            seal_container_suite(
                alk_inspection,
                env_dest,
                Path(suite_source_dir),
                suite_dest,
                name=name,
                postgres_dsn=postgres_dsn,
            ),
        )
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc,
            image_ref=snapshot.image_ref,
            runtime=snapshot.runtime,
            secret_values=dsn_secrets,
        ) from exc
    except ReleaseError as exc:
        raise _map_release_error(
            exc,
            image_ref=snapshot.image_ref,
            runtime=snapshot.runtime,
            secret_values=dsn_secrets,
        ) from exc
    except ValidationError as exc:
        raise _map_validation_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc
    except tuple(pg_errors) as exc:
        logger.warning(
            "container_image_suite_proof_unavailable",
            image_ref=snapshot.image_ref,
            runtime=snapshot.runtime,
            error_type=type(exc).__name__,
            detail=_scrub_secrets(str(exc), dsn_secrets),
        )
        raise HostedHarnessError(
            "suite_proof_unavailable",
            "Unable to verify starter scenarios against the proof database. Please try again.",
            status_code=503,
            retryable=True,
        ) from None


def list_inspections_for_scope(
    organization,
    workspace,
    *,
    limit: int = LIST_INSPECTIONS_LIMIT,
) -> list[HarnessImageWorldInspection]:
    """List recent container-image world inspections scoped strictly to org and workspace."""
    if organization is None:
        return []
    return list(
        HarnessImageWorldInspection.no_workspace_objects.select_related(
            "release", "design_job"
        )
        .filter(organization=organization, deleted=False)
        .filter(in_scope(workspace))
        .order_by("-created_at")[:limit]
    )


def get_inspection_for_scope(
    organization,
    workspace,
    inspection_id: Any,
) -> HarnessImageWorldInspection:
    """Load an inspection strictly within the caller's organization and workspace."""
    identifier = _uuid_or_none(inspection_id)
    if identifier is None or organization is None:
        raise HostedHarnessError(
            "image_world_not_found",
            "Container image world inspection not found.",
            status_code=404,
        )
    inspection = (
        HarnessImageWorldInspection.no_workspace_objects.select_related(
            "release", "design_job"
        )
        .filter(
            id=identifier,
            organization=organization,
            deleted=False,
        )
        .filter(in_scope(workspace))
        .first()
    )
    if inspection is None:
        raise HostedHarnessError(
            "image_world_not_found",
            "Container image world inspection not found.",
            status_code=404,
        )
    return inspection


def inspect_image_world(
    organization,
    workspace,
    user,
    *,
    image_ref: str,
    runtime: str = AUTO_RUNTIME,
    name: str | None = None,
    purpose: str = DEFAULT_PURPOSE,
    input_modality: str | None = None,
    registry_auth: Mapping[str, str] | None = None,
    openapi_spec: Any = None,
    mcp_tools: Any = None,
    schema_sql: str | None = None,
) -> HarnessImageWorldInspection:
    """Validate and inspect a container image, persisting its reviewable world or agent state.

    Ephemeral `registry_auth` credentials are forwarded only to the inspector runtime and
    are never persisted in the database, logged, or echoed in any response or error.
    """
    validated_purpose = validate_purpose(purpose)
    validated_input_modality = validate_input_modality(input_modality)
    if validated_purpose == "agent" and registry_auth is not None:
        raise HostedHarnessError(
            "private_registry_agent_unsupported",
            "Private-registry container images requiring registry authentication are not supported in agent mode. Publish the image to a public registry or use world mode.",
            status_code=422,
        )
    validated_ref = validate_pinned_image_ref(image_ref, allow_tag=True)
    validated_runtime = validate_runtime(runtime, allow_auto=True)
    resolved_name = validate_release_name(
        name if name is not None else _default_name_for_image(validated_ref)
    )

    secret_values = _registry_secret_values(registry_auth)

    inspect_kwargs: dict[str, Any] = {}
    if validated_purpose != DEFAULT_PURPOSE:
        inspect_kwargs["purpose"] = validated_purpose
    if registry_auth is not None:
        inspect_kwargs["registry_auth"] = registry_auth
    if openapi_spec is not None:
        inspect_kwargs["openapi_spec"] = openapi_spec
    if mcp_tools is not None:
        inspect_kwargs["mcp_tools"] = mcp_tools
    if schema_sql is not None:
        inspect_kwargs["schema_sql"] = schema_sql

    try:
        result = _alk_inspect(validated_ref, validated_runtime, **inspect_kwargs)
    except HostedHarnessError as exc:
        if secret_values:
            exc = _scrub_error(exc, secret_values)
        if (
            validated_purpose == "agent"
            and exc.code == "private_registry_auth_required"
        ):
            raise HostedHarnessError(
                "private_registry_agent_unsupported",
                "Private-registry container images requiring registry authentication are not supported in agent mode. Publish the image to a public registry or use world mode.",
                status_code=422,
            ) from exc
        raise exc from exc

    raw_resolved_ref = str(_get(result, "image_ref") or validated_ref)
    persisted_ref = validate_pinned_image_ref(raw_resolved_ref, allow_tag=False)

    raw_resolved_runtime = _get(result, "runtime")
    resolved_runtime_str = (
        str(raw_resolved_runtime.value)
        if hasattr(raw_resolved_runtime, "value")
        else str(raw_resolved_runtime or "")
    )
    runtime_candidate = resolved_runtime_str or validated_runtime
    if validated_purpose == "agent" and runtime_candidate == AUTO_RUNTIME:
        persisted_runtime = HarnessImageWorldInspection.Runtime.SQLITE_REST
    else:
        persisted_runtime = validate_runtime(runtime_candidate, allow_auto=False)

    probe_source = str(_get(result, "probe_source") or "")
    resolved_image_digest = str(_get(result, "resolved_image_digest") or "")
    source_model = _get(result, "source_model")
    table_row_counts = _get(result, "table_row_counts")
    tool_definitions = _get(result, "tool_definitions")
    artifact_sources = normalize_artifact_sources(_get(result, "artifact_sources"))

    alk_payload = _serialize_alk_inspection(result)
    candidates = _extract_agent_contract_candidates(
        _get(result, "agent_contract_candidates")
    )
    if validated_purpose != DEFAULT_PURPOSE or "purpose" in alk_payload:
        alk_payload["purpose"] = validated_purpose
    if candidates or validated_purpose == "agent":
        alk_payload["agent_contract_candidates"] = candidates
    platform_agent_meta: dict[str, Any] = {}
    if validated_purpose == "agent" and validated_input_modality is not None:
        platform_agent_meta["purpose"] = validated_purpose
        platform_agent_meta["input_modality"] = validated_input_modality
    if registry_auth is not None:
        platform_agent_meta["used_registry_auth"] = True
    if platform_agent_meta:
        alk_payload[_PLATFORM_AGENT_MODE_KEY] = platform_agent_meta

    return HarnessImageWorldInspection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user if getattr(user, "is_authenticated", False) else None,
        name=resolved_name,
        image_ref=persisted_ref,
        runtime=persisted_runtime,
        probe_source=probe_source,
        resolved_image_digest=resolved_image_digest,
        status=HarnessImageWorldInspection.Status.INSPECTED,
        tables=_extract_tables(source_model, table_row_counts),
        tools=_extract_tools(tool_definitions, source_model, runtime=persisted_runtime),
        personal_data=_extract_personal_data(_get(result, "personal_data")),
        relationships=_extract_relationships(source_model),
        stages=_extract_stages(_get(result, "stages")),
        not_read=_extract_not_read(_get(result, "not_read")),
        artifact_sources=artifact_sources,
        reviews=dict(DEFAULT_REVIEWS),
        checks=dict(DEFAULT_CHECKS),
        check_details={},
        inspected_at=timezone.now(),
        schema_sql=str(_get(result, "schema_sql") or ""),
        alk_inspection=alk_payload,
        scenario_count=0,
    )


def _all_reviews_approved(inspection: HarnessImageWorldInspection) -> bool:
    reviews = inspection.reviews or {}
    return all(bool(reviews.get(section)) for section in REVIEW_SECTIONS)


def _all_checks_passed(inspection: HarnessImageWorldInspection) -> bool:
    checks = inspection.checks or {}
    return all(checks.get(check) == "passed" for check in CHECK_NAMES)


def review_image_world(
    inspection: HarnessImageWorldInspection,
    *,
    section: str,
    approved: bool,
    personal_data_actions: Mapping[str, str] | None = None,
) -> HarnessImageWorldInspection:
    """Record a human approval toggle (and optional PII column action choices) under a row lock.

    Un-checking any review or changing any personal-data column action after proof checks have
    run resets checks and returns status to `inspected` so stale proofs cannot be published.
    """
    if section not in REVIEW_SECTIONS:
        raise HostedHarnessError(
            "review_section_invalid",
            f"Unsupported review section {section!r}. Expected one of: {', '.join(REVIEW_SECTIONS)}.",
            status_code=400,
        )

    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("design_job")
            .get(pk=inspection.pk)
        )
        _heal_stale_build(locked)
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
                status_code=409,
            )
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            raise HostedHarnessError(
                "build_in_progress",
                "This container image world is currently building and cannot be modified.",
                status_code=409,
            )

        update_fields = ["reviews", "updated_at"]
        action_changed = False
        if personal_data_actions:
            known_columns = {
                f"{item.get('table', '')}.{item.get('column', '')}"
                for item in (locked.personal_data or [])
            }
            for col_key, chosen_action in personal_data_actions.items():
                if col_key not in known_columns:
                    raise HostedHarnessError(
                        "personal_data_column_invalid",
                        f"Unknown personal data column {col_key!r}.",
                        status_code=400,
                    )
                if chosen_action not in PERSONAL_DATA_ACTIONS:
                    raise HostedHarnessError(
                        "personal_data_action_invalid",
                        f"Unsupported personal data action {chosen_action!r}.",
                        status_code=400,
                    )

            updated_personal_data: list[dict[str, Any]] = []
            for item in locked.personal_data or []:
                entry = dict(item)
                col_key = f"{entry.get('table', '')}.{entry.get('column', '')}"
                if col_key in personal_data_actions:
                    new_action = str(personal_data_actions[col_key])
                    if entry.get("action") != new_action:
                        entry["action"] = new_action
                        action_changed = True
                updated_personal_data.append(entry)

            if action_changed:
                locked.personal_data = updated_personal_data
                update_fields.append("personal_data")

        reviews = {
            sec: bool((locked.reviews or {}).get(sec, False)) for sec in REVIEW_SECTIONS
        }
        reviews[section] = bool(approved)
        locked.reviews = reviews

        checks_were_run = any(
            (locked.checks or {}).get(name, "not_run") != "not_run"
            for name in CHECK_NAMES
        )
        if (not bool(approved) or action_changed) and (
            checks_were_run
            or locked.status == HarnessImageWorldInspection.Status.PROVED
        ):
            locked.checks = dict(DEFAULT_CHECKS)
            locked.check_details = {}
            locked.status = HarnessImageWorldInspection.Status.INSPECTED
            update_fields.extend(["checks", "check_details", "status"])

        locked.save(update_fields=update_fields)
        return locked


def _extract_proof_verdicts(report: Any) -> tuple[dict[str, str], dict[str, str]]:
    """Extract the 4 check statuses and detail strings from ALK's `ContainerProofReport`."""
    raw_checks = _get(report, "checks")
    by_name: dict[str, tuple[bool, str]] = {}
    for check in raw_checks or []:
        check_name = str(_get(check, "name", ""))
        if check_name in CHECK_NAMES:
            by_name[check_name] = (
                bool(_get(check, "passed", False)),
                str(_get(check, "detail", "") or ""),
            )

    checks: dict[str, str] = {}
    details: dict[str, str] = {}
    for check_name in CHECK_NAMES:
        passed, detail = by_name.get(check_name, (False, "Check did not run."))
        checks[check_name] = "passed" if passed else "failed"
        if detail:
            details[check_name] = detail
    return checks, details


def prove_image_world(
    inspection: HarnessImageWorldInspection,
    *,
    world_dir: Path | None = None,
    suite_dir: Path | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> HarnessImageWorldInspection:
    """Run the four container-world proof checks after all four review sections are ticked."""
    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("design_job")
            .get(pk=inspection.pk)
        )
        _heal_stale_build(locked)
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
                status_code=409,
            )
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            raise HostedHarnessError(
                "build_in_progress",
                "This container image world is currently building and cannot be modified.",
                status_code=409,
            )
        if not _all_reviews_approved(locked):
            raise HostedHarnessError(
                "review_incomplete",
                "Tick Looks right on Tables, Tools, Personal data and Relationships first.",
                status_code=409,
            )
        snapshot = _snapshot_of(locked)
        fingerprint = _inspection_fingerprint(locked)

    report = _alk_prove(
        snapshot,
        world_dir=world_dir,
        suite_dir=suite_dir,
        verify_digest=verify_digest,
    )
    normalized_checks, check_details = _extract_proof_verdicts(report)

    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("design_job")
            .get(pk=inspection.pk)
        )
        _heal_stale_build(locked)
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
                status_code=409,
            )
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            raise HostedHarnessError(
                "build_in_progress",
                "This container image world is currently building and cannot be modified.",
                status_code=409,
            )
        if not _all_reviews_approved(locked):
            raise HostedHarnessError(
                "review_incomplete",
                "Tick Looks right on Tables, Tools, Personal data and Relationships first.",
                status_code=409,
            )
        if _inspection_fingerprint(locked) != fingerprint:
            raise HostedHarnessError(
                "inspection_changed",
                "The inspection changed while this operation was running. Please retry.",
                status_code=409,
            )

        locked.checks = normalized_checks
        locked.check_details = check_details
        if all(status == "passed" for status in normalized_checks.values()):
            locked.status = HarnessImageWorldInspection.Status.PROVED
        else:
            locked.status = HarnessImageWorldInspection.Status.INSPECTED

        locked.save(update_fields=["checks", "check_details", "status", "updated_at"])
        return locked


def publish_image_world(
    inspection: HarnessImageWorldInspection,
    *,
    name: str | None = None,
    world_dir: Path | None = None,
    suite_source_dir: Path | None = None,
    verify_digest: Callable[[str], str] | None = None,
) -> HarnessImageWorldInspection:
    """Seal and publish a proved container-image world as an org-private release.

    When `settings.HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN` is configured, also seals
    and PostgreSQL-proves a harness-authored companion starter suite via ALK's
    `seal_container_suite` and registers both atomically via `register_release`. Otherwise
    registers the sealed environment release honestly via `register_environment_release`
    without fabricating PostgreSQL suite proofs.

    Idempotent when already published, and concurrency-safe via `select_for_update()`.
    """
    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("design_job")
            .get(pk=inspection.pk)
        )
        _heal_stale_build(locked)
        if (
            locked.status == HarnessImageWorldInspection.Status.PUBLISHED
            and locked.release_digest
        ):
            return locked
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            raise HostedHarnessError(
                "build_in_progress",
                "This container image world is currently building.",
                status_code=409,
            )
        if not (_all_reviews_approved(locked) and _all_checks_passed(locked)):
            raise HostedHarnessError(
                "proof_required",
                "All four checks must pass before publishing a private release.",
                status_code=409,
            )
        release_name = validate_release_name(name if name is not None else locked.name)
        snapshot = _snapshot_of(locked)
        fingerprint = _inspection_fingerprint(locked)

    postgres_dsn = (
        getattr(settings, "HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN", None) or None
    )

    effective_suite_source_dir = suite_source_dir
    if (
        effective_suite_source_dir is None
        and world_dir is not None
        and (Path(world_dir) / "sub_goals.json").is_file()
    ):
        effective_suite_source_dir = Path(world_dir)

    with tempfile.TemporaryDirectory(prefix="platform-image-world-seal-") as tmp:
        env_dest = Path(tmp) / "environment"
        suite_dest = Path(tmp) / "suite"
        _alk_seal(
            snapshot,
            world_dir,
            env_dest,
            name=release_name,
            suite_dir=effective_suite_source_dir,
            verify_digest=verify_digest,
        )
        if postgres_dsn:
            _alk_seal_suite(
                snapshot,
                env_dest,
                effective_suite_source_dir,
                suite_dest,
                name=release_name,
                postgres_dsn=postgres_dsn,
            )

        with transaction.atomic():
            locked = (
                HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                    of=("self",)
                )
                .select_related("organization")
                .get(pk=inspection.pk)
            )
            if (
                locked.status == HarnessImageWorldInspection.Status.PUBLISHED
                and locked.release_digest
            ):
                return locked
            if not (_all_reviews_approved(locked) and _all_checks_passed(locked)):
                raise HostedHarnessError(
                    "proof_required",
                    "All four checks must pass before publishing a private release.",
                    status_code=409,
                )
            if _inspection_fingerprint(locked) != fingerprint:
                raise HostedHarnessError(
                    "inspection_changed",
                    "The inspection changed while this operation was running. Please retry.",
                    status_code=409,
                )

            if postgres_dsn:
                environment, suite = register_release(
                    env_dest, suite_dest, organization=locked.organization
                )
                suite_digest = suite.digest
                scenario_count = len((suite.manifest or {}).get("scenarios") or [])
            else:
                environment = register_environment_release(
                    env_dest, organization=locked.organization
                )
                suite_digest = None
                scenario_count = 0

            locked.name = release_name
            locked.release = environment
            locked.release_digest = environment.digest
            locked.suite_digest = suite_digest
            locked.scenario_count = scenario_count
            locked.status = HarnessImageWorldInspection.Status.PUBLISHED
            locked.save(
                update_fields=[
                    "name",
                    "release",
                    "release_digest",
                    "suite_digest",
                    "scenario_count",
                    "status",
                    "updated_at",
                ]
            )
            return locked


def _ended_job_states() -> frozenset[str]:
    from simulate.services.harness_designs import _ENDED

    return _ENDED


def _is_stale_build(row: HarnessImageWorldInspection) -> bool:
    """True when a BUILDING row still points at an ended non-completed design job."""
    if (
        row.status != HarnessImageWorldInspection.Status.BUILDING
        or row.design_job_id is None
    ):
        return False
    job = row.design_job
    if (
        job is None
        or job.state not in _ended_job_states()
        or job.state == HostedHarnessJob.State.COMPLETED
    ):
        return False
    # During the brief claim->bind window of a rebuild, row.updated_at is newer than the old job's terminal_at.
    if job.terminal_at is not None and row.updated_at > job.terminal_at:
        return False
    return True


def effective_inspection_status(row: HarnessImageWorldInspection) -> str:
    """Read-only status accounting for a bound design job that ended without `complete_design`."""
    if _is_stale_build(row):
        return HarnessImageWorldInspection.Status.INSPECTED
    return str(row.status)


def _heal_stale_build(locked: HarnessImageWorldInspection) -> None:
    """Lazy-heal a BUILDING inspection whose linked design job ended as failed or canceled."""
    if _is_stale_build(locked):
        locked.status = HarnessImageWorldInspection.Status.INSPECTED
        locked.save(update_fields=["status", "updated_at"])


class ContainerImageDesignRef(TypedDict):
    """Canonical shape stored at `job.payload["metadata"]["design"]["container_image"]`."""

    inspection_id: str
    sha256: str
    image_ref: str
    resolved_image_digest: str
    runtime: str
    inspected_at: str | None
    source_model_fingerprint: str


@dataclass(frozen=True)
class ImageWorldBuild:
    """Result of claiming a container-image inspection for hosted design build."""

    existing_job: HostedHarnessJob | None = None
    payload: dict[str, Any] | None = None
    idempotency_key: str = ""


def staged_inspection_bytes(row: HarnessImageWorldInspection) -> bytes:
    """Canonical byte-deterministic inspection payload staged into the sandbox.

    Performs a dict-level overlay of the reviewed `personal_data` actions onto
    `row.alk_inspection` so infra retries produce identical bytes regardless of ALK version.
    """
    if not isinstance(row.alk_inspection, Mapping):
        raise HostedHarnessError(
            "reinspect_required",
            "Re-inspect this container image before building.",
            status_code=409,
        )
    doc = {
        **_strip_platform_alk_keys(row.alk_inspection),
        "personal_data": _personal_data_overlay(row.personal_data),
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _validate_staged_inspection_schema(
    staged_bytes: bytes, *, image_ref: str, runtime: str
) -> str:
    """Validate staged inspection bytes and effective schema via ALK, returning effective fingerprint."""
    executor = _container_image_executor(
        unavailable_code="container_image_builder_unavailable"
    )
    if executor == "sandbox":
        from simulate.services.harness_image_world_sandbox import (
            validate_staged_in_sandbox,
        )

        return validate_staged_in_sandbox(
            staged_bytes, image_ref=image_ref, runtime=runtime
        )

    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            ContainerImageInspection,
        )
        from fi.alk.harness.container_image.world_builder import (
            validate_inspection_schema,
        )
        from pydantic import ValidationError
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_builder_unavailable",
            "Container image build runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    try:
        inspection = ContainerImageInspection.model_validate_json(staged_bytes)
        effective_model, _ = validate_inspection_schema(inspection)
        return str(effective_model.fingerprint)
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc, image_ref=image_ref, runtime=runtime
        ) from exc
    except ValidationError as exc:
        raise _map_validation_error(exc, image_ref=image_ref, runtime=runtime) from exc


def claim_image_world_build(
    inspection: HarnessImageWorldInspection,
    *,
    name: str | None = None,
    purpose: str | None = None,
    agent_contract: Mapping[str, Any] | None = None,
    input_modality: str | None = None,
) -> ImageWorldBuild:
    """Atomically claim a reviewed inspection for a hosted design job.

    Returns an existing active `HostedHarnessJob` when already building, or claims the row
    (`status=BUILDING`) and returns a ready `design_payload` + server-derived idempotency key.
    Runs schema validation outside the database row lock and verifies the row did not change
    before committing the `BUILDING` transition.
    """
    from simulate.services.harness_designs import design_payload

    scoped = _BUILD_OPTIONS_VAR.get()
    raw_purpose = (
        purpose if purpose is not None else (scoped.purpose if scoped else None)
    )
    raw_contract = (
        agent_contract
        if agent_contract is not None
        else (scoped.agent_contract if scoped else None)
    )
    raw_modality = (
        input_modality
        if input_modality is not None
        else (scoped.input_modality if scoped else None)
    )
    validated_override_purpose = (
        validate_purpose(raw_purpose) if raw_purpose is not None else None
    )
    validated_override_modality = validate_input_modality(raw_modality)
    normalized_override_contract = (
        _extract_agent_contract_candidate(raw_contract)
        if raw_contract is not None
        else None
    )
    if raw_contract is not None and normalized_override_contract is None:
        raise HostedHarnessError(
            "agent_contract_invalid",
            "Selected agent contract is invalid or specifies an unsupported protocol.",
            status_code=400,
        )

    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("organization", "design_job")
            .get(pk=inspection.pk)
        )
        _heal_stale_build(locked)
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
                status_code=409,
            )
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            existing = locked.design_job
            if existing is not None:
                if existing.state not in _ended_job_states():
                    return ImageWorldBuild(existing_job=existing)
                if existing.state == HostedHarnessJob.State.COMPLETED:
                    raise HostedHarnessError(
                        "already_published",
                        "This container image world build has already completed.",
                        status_code=409,
                    )
        effective_purpose = (
            validated_override_purpose or extract_inspection_purpose(locked)
        )
        if effective_purpose == "agent" and _inspection_used_registry_auth(locked):
            raise HostedHarnessError(
                "private_registry_agent_unsupported",
                "Private-registry container images requiring registry authentication are not supported in agent mode.",
                status_code=422,
            )
        if not _all_reviews_approved(locked):
            raise HostedHarnessError(
                "review_incomplete",
                "Tick Looks right on Tables, Tools, Personal data and Relationships first.",
                status_code=409,
            )
        if not isinstance(locked.alk_inspection, Mapping):
            raise HostedHarnessError(
                "reinspect_required",
                "Re-inspect this container image before building.",
                status_code=409,
            )
        if locked.probe_source not in TRUSTED_PROBE_SOURCES:
            raise HostedHarnessError(
                "fixture_build_refused",
                "Fixture inspections cannot be built as releases; inspect the pinned image from a container registry or Docker.",
                status_code=409,
            )

        release_name = validate_release_name(name if name is not None else locked.name)
        staged = staged_inspection_bytes(locked)
        sha = hashlib.sha256(staged).hexdigest()
        snapshot_image_ref = locked.image_ref
        snapshot_runtime = locked.runtime
        snapshot_fingerprint = _inspection_fingerprint(locked)
        snapshot_status = locked.status
        snapshot_design_job_id = locked.design_job_id
        snapshot_probe_source = locked.probe_source

    effective_fingerprint = _validate_staged_inspection_schema(
        staged, image_ref=snapshot_image_ref, runtime=snapshot_runtime
    )

    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("organization", "design_job")
            .get(pk=inspection.pk)
        )
        _heal_stale_build(locked)
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
                status_code=409,
            )
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            existing = locked.design_job
            if existing is not None:
                if existing.state not in _ended_job_states():
                    return ImageWorldBuild(existing_job=existing)
                if existing.state == HostedHarnessJob.State.COMPLETED:
                    raise HostedHarnessError(
                        "already_published",
                        "This container image world build has already completed.",
                        status_code=409,
                    )
        effective_purpose = (
            validated_override_purpose or extract_inspection_purpose(locked)
        )
        if effective_purpose == "agent" and _inspection_used_registry_auth(locked):
            raise HostedHarnessError(
                "private_registry_agent_unsupported",
                "Private-registry container images requiring registry authentication are not supported in agent mode.",
                status_code=422,
            )
        if not _all_reviews_approved(locked):
            raise HostedHarnessError(
                "review_incomplete",
                "Tick Looks right on Tables, Tools, Personal data and Relationships first.",
                status_code=409,
            )
        if not isinstance(locked.alk_inspection, Mapping):
            raise HostedHarnessError(
                "reinspect_required",
                "Re-inspect this container image before building.",
                status_code=409,
            )
        if locked.probe_source not in TRUSTED_PROBE_SOURCES:
            raise HostedHarnessError(
                "fixture_build_refused",
                "Fixture inspections cannot be built as releases; inspect the pinned image from a container registry or Docker.",
                status_code=409,
            )
        rechecked_staged = staged_inspection_bytes(locked)
        rechecked_sha = hashlib.sha256(rechecked_staged).hexdigest()
        concurrent_unbound_claim = (
            locked.status == HarnessImageWorldInspection.Status.BUILDING
            and locked.design_job_id == snapshot_design_job_id
            and rechecked_staged == staged
            and _inspection_fingerprint(locked)[0] == snapshot_fingerprint[0]
            and locked.probe_source == snapshot_probe_source
            and locked.image_ref == snapshot_image_ref
            and locked.runtime == snapshot_runtime
        )
        if not concurrent_unbound_claim and (
            _inspection_fingerprint(locked) != snapshot_fingerprint
            or rechecked_sha != sha
            or locked.status != snapshot_status
            or locked.design_job_id != snapshot_design_job_id
            or locked.probe_source != snapshot_probe_source
            or locked.image_ref != snapshot_image_ref
            or locked.runtime != snapshot_runtime
        ):
            raise HostedHarnessError(
                "inspection_changed",
                "The inspection changed while this operation was running. Please retry.",
                status_code=409,
            )

        selected_contract: dict[str, Any] | None = None
        effective_input_modality: str | None = None
        if effective_purpose == "agent":
            if (
                normalized_override_contract is not None
                and normalized_override_contract.get("protocol")
                not in SUPPORTED_AGENT_CONTRACT_PROTOCOLS
            ):
                raise HostedHarnessError(
                    "agent_contract_unsupported",
                    (
                        f"Agent contract protocol {normalized_override_contract.get('protocol')!r} "
                        "is not supported for isolated container-agent execution; expected one of: "
                        f"{', '.join(SUPPORTED_AGENT_CONTRACT_PROTOCOLS)}."
                    ),
                    status_code=422,
                )
            persisted_selected = extract_selected_agent_contract(locked)
            if (
                persisted_selected is not None
                and persisted_selected.get("protocol")
                not in SUPPORTED_AGENT_CONTRACT_PROTOCOLS
            ):
                persisted_selected = None
            selected_contract = (
                normalized_override_contract
                or persisted_selected
                or _select_top_contract_candidate(
                    extract_agent_contract_candidates(locked),
                    supported_only=True,
                )
            )
            if selected_contract is None:
                raise HostedHarnessError(
                    "agent_contract_unsupported",
                    (
                        "No supported HTTP agent contract was detected for this container image; "
                        f"expected one of: {', '.join(SUPPORTED_AGENT_CONTRACT_PROTOCOLS)}."
                    ),
                    status_code=422,
                )
            effective_input_modality = (
                validated_override_modality
                or extract_input_modality(locked)
                or "auto"
            )

        # Include prior design_job_id before writing status so rebuilding after a failed/canceled
        # job creates a fresh job while concurrent double-clicks before bind share one key.
        if effective_purpose == "agent":
            agent_sig = hashlib.sha256(
                json.dumps(
                    {
                        "purpose": effective_purpose,
                        "agent_contract": selected_contract,
                        "input_modality": effective_input_modality,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:12]
            idempotency_key = (
                f"image-world-build:{locked.id}:{sha[:32]}:"
                f"{locked.design_job_id or 'first'}:agent:{agent_sig}"
            )
        else:
            idempotency_key = (
                f"image-world-build:{locked.id}:{sha[:32]}:"
                f"{locked.design_job_id or 'first'}"
            )

        update_fields: list[str] = []
        if not (concurrent_unbound_claim and locked.name == release_name):
            locked.status = HarnessImageWorldInspection.Status.BUILDING
            update_fields.extend(["status", "updated_at"])
            if locked.name != release_name:
                locked.name = release_name
                update_fields.append("name")

        if effective_purpose == "agent":
            updated_alk = dict(locked.alk_inspection)
            existing_platform_meta = updated_alk.get(_PLATFORM_AGENT_MODE_KEY)
            next_platform_meta: dict[str, Any] = (
                dict(existing_platform_meta)
                if isinstance(existing_platform_meta, Mapping)
                else {}
            )
            next_platform_meta["purpose"] = "agent"
            if selected_contract is not None:
                next_platform_meta["agent_contract"] = selected_contract
            next_platform_meta["input_modality"] = effective_input_modality
            if existing_platform_meta != next_platform_meta:
                updated_alk[_PLATFORM_AGENT_MODE_KEY] = next_platform_meta
                locked.alk_inspection = updated_alk
                if "alk_inspection" not in update_fields:
                    update_fields.append("alk_inspection")
                if "updated_at" not in update_fields:
                    update_fields.append("updated_at")

        if update_fields:
            locked.save(update_fields=update_fields)

        inspected_at = locked.inspected_at or locked.created_at
        canonical_image_ref = str(
            locked.alk_inspection.get("image_ref") or locked.image_ref
        )
        canonical_digest = str(
            locked.alk_inspection.get("resolved_image_digest")
            or locked.resolved_image_digest
        )
        design_modality = (
            effective_input_modality
            if effective_purpose == "agent"
            and effective_input_modality
            in ("ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim")
            else "chat"
        )
        payload = design_payload(
            locked.organization,
            name=release_name,
            requirements="",
            modality=design_modality,
            workspace_id=locked.workspace_id,
        )
        container_ref: ContainerImageDesignRef = {
            "inspection_id": str(locked.id),
            "sha256": sha,
            "image_ref": canonical_image_ref,
            "resolved_image_digest": canonical_digest,
            "runtime": locked.runtime,
            "inspected_at": inspected_at.isoformat() if inspected_at else None,
            "source_model_fingerprint": effective_fingerprint,
        }
        payload["metadata"]["design"]["container_image"] = container_ref
        if effective_purpose == "agent":
            payload["metadata"]["container_image_purpose"] = "agent"
            payload["metadata"]["agent_contract"] = selected_contract
            payload["metadata"]["input_modality"] = effective_input_modality
        return ImageWorldBuild(
            existing_job=None,
            payload=payload,
            idempotency_key=idempotency_key,
        )


def reclaim_image_world_build(
    job: HostedHarnessJob,
) -> HarnessImageWorldInspection | None:
    """Atomically reclaim an inspection row before submitting a continued container-image design.

    Verifies that `job` is still the inspection's bound build (not superseded by a newer build)
    and that the reviewed inspection bytes still match the checkpoint's sha256, then transitions
    the row to BUILDING before workflow submission so launch cannot race binding.
    """
    ref = (
        ((job.payload or {}).get("metadata") or {})
        .get("design", {})
        .get("container_image")
    )
    if not isinstance(ref, Mapping):
        return None
    inspection_id = _uuid_or_none(ref.get("inspection_id"))
    expected_sha = str(ref.get("sha256") or "")
    if inspection_id is None or not expected_sha:
        raise HostedHarnessError(
            "image_world_changed",
            "Container image build reference is incomplete.",
            status_code=409,
        )

    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("design_job")
            .filter(
                id=inspection_id,
                organization_id=job.organization_id,
                deleted=False,
            )
            .first()
        )
        if locked is None:
            raise HostedHarnessError(
                "image_world_changed",
                "The container image inspection no longer exists.",
                status_code=409,
            )
        _heal_stale_build(locked)
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
                status_code=409,
            )
        if locked.design_job_id != job.id:
            raise HostedHarnessError(
                "build_in_progress",
                "A newer build already owns this container image inspection.",
                status_code=409,
            )
        if locked.status == HarnessImageWorldInspection.Status.BUILDING:
            raise HostedHarnessError(
                "build_in_progress",
                "This container image world is currently building.",
                status_code=409,
            )
        if locked.status not in (
            HarnessImageWorldInspection.Status.INSPECTED,
            HarnessImageWorldInspection.Status.PROVED,
        ):
            raise HostedHarnessError(
                "image_world_changed",
                "The container image inspection is no longer in a buildable state.",
                status_code=409,
            )
        if hashlib.sha256(staged_inspection_bytes(locked)).hexdigest() != expected_sha:
            raise HostedHarnessError(
                "image_world_changed",
                "The container image inspection changed after the build started.",
                status_code=409,
            )
        locked.status = HarnessImageWorldInspection.Status.BUILDING
        locked.save(update_fields=["status", "updated_at"])
        return locked


def bind_image_world_build(
    inspection: HarnessImageWorldInspection,
    job: HostedHarnessJob,
) -> HarnessImageWorldInspection:
    """Bind the submitted hosted design job onto the claimed inspection row."""
    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update().get(
                pk=inspection.pk
            )
        )
        locked.design_job = job
        locked.save(update_fields=["design_job", "updated_at"])
    if job.state in _ended_job_states():
        settle_image_world_build(job)
        locked.refresh_from_db()
    return locked


def release_image_world_claim(inspection: HarnessImageWorldInspection) -> None:
    """Release a BUILDING claim if job submission failed before returning 202."""
    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update(
                of=("self",)
            )
            .select_related("design_job")
            .get(pk=inspection.pk)
        )
        if locked.status != HarnessImageWorldInspection.Status.BUILDING:
            return
        if (
            locked.design_job is not None
            and locked.design_job.state not in _ended_job_states()
        ):
            return
        locked.status = HarnessImageWorldInspection.Status.INSPECTED
        locked.save(update_fields=["status", "updated_at"])


def image_world_launch_bytes(organization, ref: Mapping[str, Any]) -> bytes:
    """Re-render and verify staged container-image inspection bytes at sandbox launch time."""
    inspection_id = _uuid_or_none(ref.get("inspection_id"))
    expected_sha = str(ref.get("sha256") or "")
    if inspection_id is None or not expected_sha:
        raise HostedHarnessError(
            "image_world_changed",
            "Container image build reference is incomplete.",
            status_code=409,
        )
    row = HarnessImageWorldInspection.no_workspace_objects.filter(
        id=inspection_id,
        organization=organization,
        status=HarnessImageWorldInspection.Status.BUILDING,
        deleted=False,
    ).first()
    if row is None or not isinstance(row.alk_inspection, Mapping):
        raise HostedHarnessError(
            "image_world_changed",
            "The container image inspection is no longer in a buildable state.",
            status_code=409,
        )
    body = staged_inspection_bytes(row)
    if hashlib.sha256(body).hexdigest() != expected_sha:
        raise HostedHarnessError(
            "image_world_changed",
            "The container image inspection changed after the build started.",
            status_code=409,
        )
    return body


def settle_image_world_build(job: HostedHarnessJob) -> None:
    """Synchronize any `HarnessImageWorldInspection` linked to `job` after design completion.

    Runs inside a nested savepoint so DB errors on the inspection row never roll back
    a completed design job (the job is the source of truth).
    """
    try:
        with transaction.atomic():
            rows = list(
                HarnessImageWorldInspection.no_workspace_objects.select_for_update().filter(
                    design_job=job,
                    deleted=False,
                )
            )
            if not rows:
                return
            if job.state == HostedHarnessJob.State.COMPLETED:
                design_result = ((job.payload or {}).get("metadata") or {}).get(
                    "design_result"
                ) or {}
                env_info = design_result.get("environment") or {}
                suite_info = design_result.get("suite") or {}
                env_id = env_info.get("id")
                env_release = (
                    HarnessEnvironmentRelease.no_workspace_objects.filter(
                        id=env_id
                    ).first()
                    if env_id
                    else None
                )
                manifest_meta = (
                    (env_release.manifest or {}).get("metadata") or {}
                    if env_release is not None
                    else {}
                )
                proof_meta = manifest_meta.get("proof") or {}
                checks, check_details = _extract_proof_verdicts(proof_meta)
                for row in rows:
                    row.status = HarnessImageWorldInspection.Status.PUBLISHED
                    row.release = env_release
                    row.release_digest = env_info.get("digest") or (
                        env_release.digest if env_release is not None else None
                    )
                    row.suite_digest = suite_info.get("digest")
                    row.scenario_count = int(suite_info.get("scenarios") or 0)
                    row.checks = checks
                    row.check_details = check_details
                    row.save(
                        update_fields=[
                            "status",
                            "release",
                            "release_digest",
                            "suite_digest",
                            "scenario_count",
                            "checks",
                            "check_details",
                            "updated_at",
                        ]
                    )
            else:
                for row in rows:
                    if row.status == HarnessImageWorldInspection.Status.BUILDING:
                        row.status = HarnessImageWorldInspection.Status.INSPECTED
                        row.save(update_fields=["status", "updated_at"])
    except DatabaseError:
        logger.warning(
            "settle_image_world_build_failed",
            job_id=str(job.id),
            exc_info=True,
        )
