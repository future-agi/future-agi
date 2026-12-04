"""Service layer for "World from your image" (container-image world inspections).

Inspects a pinned container image (`@sha256:...`), records human review across the four
sections (Tables, Tools, Personal data, Relationships) including PII column actions, proves
the world via ALK's four determinism/verification checks, and publishes an org-private
`HarnessEnvironmentRelease` (and, when a real PostgreSQL proof DSN is configured, an
ALK-proved companion starter `HarnessSuiteRelease`).
"""

from __future__ import annotations

import ipaddress
import json
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from simulate.models import HarnessImageWorldInspection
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

SUPPORTED_RUNTIMES: tuple[str, ...] = (
    HarnessImageWorldInspection.Runtime.POSTGRES_REST,
    HarnessImageWorldInspection.Runtime.MYSQL_REST,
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
            "Live external services are not queried or modeled; only schemas "
            "declared inside the inspected image are captured."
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
    "image_schema_invalid": "inspect_schema",
    "container_world_empty": "inspect_schema",
    "container_world_unmaterializable": "inspect_schema",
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


def _snapshot_of(inspection: HarnessImageWorldInspection) -> _InspectionSnapshot:
    inspected_at = inspection.inspected_at or inspection.created_at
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


def validate_pinned_image_ref(image_ref: str) -> str:
    """Require a shell-safe OCI image reference pinned by lowercase `@sha256:<64-hex>`."""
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


def validate_runtime(runtime: str) -> str:
    """Validate that runtime is one of the supported container-image world runtimes."""
    if not isinstance(runtime, str) or runtime not in SUPPORTED_RUNTIMES:
        raise _stage_refusal(
            "runtime_unsupported",
            f"Unsupported runtime {runtime!r}. Supported runtimes: {', '.join(SUPPORTED_RUNTIMES)}.",
            status_code=400,
            failed_stage="detect_runtime",
            extra_details={"supported_runtimes": list(SUPPORTED_RUNTIMES)},
        )
    return runtime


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


def _extract_tables(raw_tables: Any) -> list[dict[str, Any]]:
    """Strict allowlist extraction matching ALK's `TableInfo` and `ColumnInfo` models."""
    tables: list[dict[str, Any]] = []
    for table in raw_tables or []:
        columns: list[dict[str, Any]] = []
        for col in _get(table, "columns") or []:
            col_default = _get(col, "default", None)
            columns.append(
                {
                    "name": str(_get(col, "name", "")),
                    "type": str(_get(col, "type", "TEXT")),
                    "nullable": bool(_get(col, "nullable", True)),
                    "primary_key": bool(_get(col, "primary_key", False)),
                    "default": None if col_default is None else str(col_default),
                }
            )
        tables.append(
            {
                "name": str(_get(table, "name", "")),
                "columns": columns,
                "row_count": int(_get(table, "row_count", 0) or 0),
            }
        )
    return tables


def _extract_tools(raw_tools: Any) -> list[dict[str, Any]]:
    """Strict allowlist extraction matching ALK's `DiscoveredTool` model."""
    tools: list[dict[str, Any]] = []
    for tool in raw_tools or []:
        tool_name = str(_get(tool, "name", ""))
        raw_params = _get(tool, "parameters")
        params = (
            _strip_examples(raw_params)
            if isinstance(raw_params, Mapping)
            else {"type": "object", "properties": {}}
        )
        tools.append(
            {
                "name": tool_name,
                "label": str(_get(tool, "label") or tool_name),
                "description": str(_get(tool, "description") or ""),
                "parameters": params,
                "mutates_state": bool(_get(tool, "mutates_state", False)),
                "source": str(_get(tool, "source") or "mcp"),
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


def _extract_relationships(raw_items: Any) -> list[dict[str, Any]]:
    """Strict allowlist extraction matching ALK's `RelationshipInfo` model."""
    items: list[dict[str, Any]] = []
    for rel in raw_items or []:
        items.append(
            {
                "from_table": str(_get(rel, "from_table", "")),
                "from_column": str(_get(rel, "from_column", "")),
                "to_table": str(_get(rel, "to_table", "")),
                "to_column": str(_get(rel, "to_column", "")),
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

    if code in _CLIENT_VISIBLE_ALK_CODES:
        message = scrubbed_detail or _DEFAULT_SAFE_ALK_MESSAGE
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


def _build_alk_inspection(
    alk_inspection_cls: Any, snapshot: _InspectionSnapshot
) -> Any:
    payload: dict[str, Any] = {
        "image_ref": snapshot.image_ref,
        "runtime": snapshot.runtime,
        "probe_source": snapshot.probe_source or "docker",
        "resolved_image_digest": snapshot.resolved_image_digest or None,
        "tables": snapshot.tables,
        "tools": snapshot.tools,
        "personal_data": snapshot.personal_data,
        "relationships": snapshot.relationships,
        "schema_sql": snapshot.schema_sql,
    }
    if snapshot.inspected_at:
        payload["inspected_at"] = snapshot.inspected_at
    if snapshot.not_read:
        payload["not_read"] = snapshot.not_read
    return alk_inspection_cls.model_validate(payload)


def _alk_inspect(
    image_ref: str,
    runtime: str,
    *,
    registry_auth: Mapping[str, str] | None = None,
) -> Any:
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


def _alk_prove(snapshot: _InspectionSnapshot) -> Any:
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

    try:
        alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
        return prove_container_world(alk_inspection)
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
    snapshot: _InspectionSnapshot, destination: Path, *, name: str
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

    try:
        alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
        return cast(
            dict[str, Any], seal_container_world(alk_inspection, destination, name=name)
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
    suite_dest: Path,
    *,
    name: str,
    postgres_dsn: str,
) -> dict[str, Any]:
    """Seal and PostgreSQL-prove a companion starter suite strictly via ALK."""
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
        HarnessImageWorldInspection.no_workspace_objects.select_related("release")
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
        HarnessImageWorldInspection.no_workspace_objects.select_related("release")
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
    runtime: str,
    name: str | None = None,
    registry_auth: Mapping[str, str] | None = None,
) -> HarnessImageWorldInspection:
    """Validate and inspect a pinned container image, persisting its reviewable world state.

    Ephemeral `registry_auth` credentials are forwarded only to the inspector runtime and
    are never persisted in the database, logged, or echoed in any response or error.
    """
    validated_ref = validate_pinned_image_ref(image_ref)
    validated_runtime = validate_runtime(runtime)
    resolved_name = validate_release_name(
        name if name is not None else _default_name_for_image(validated_ref)
    )

    secret_values = _registry_secret_values(registry_auth)

    try:
        if registry_auth is not None:
            result = _alk_inspect(
                validated_ref, validated_runtime, registry_auth=registry_auth
            )
        else:
            result = _alk_inspect(validated_ref, validated_runtime)
    except HostedHarnessError as exc:
        if secret_values:
            raise _scrub_error(exc, secret_values) from exc
        raise

    probe_source = str(_get(result, "probe_source") or "")
    resolved_image_digest = str(_get(result, "resolved_image_digest") or "")

    return HarnessImageWorldInspection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user if getattr(user, "is_authenticated", False) else None,
        name=resolved_name,
        image_ref=validated_ref,
        runtime=validated_runtime,
        probe_source=probe_source,
        resolved_image_digest=resolved_image_digest,
        status=HarnessImageWorldInspection.Status.INSPECTED,
        tables=_extract_tables(_get(result, "tables")),
        tools=_extract_tools(_get(result, "tools")),
        personal_data=_extract_personal_data(_get(result, "personal_data")),
        relationships=_extract_relationships(_get(result, "relationships")),
        stages=_extract_stages(_get(result, "stages")),
        not_read=_extract_not_read(_get(result, "not_read")),
        reviews=dict(DEFAULT_REVIEWS),
        checks=dict(DEFAULT_CHECKS),
        check_details={},
        inspected_at=timezone.now(),
        schema_sql=str(_get(result, "schema_sql") or ""),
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
            HarnessImageWorldInspection.no_workspace_objects.select_for_update().get(
                pk=inspection.pk
            )
        )
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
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
) -> HarnessImageWorldInspection:
    """Run the four container-world proof checks after all four review sections are ticked."""
    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update().get(
                pk=inspection.pk
            )
        )
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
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

    report = _alk_prove(snapshot)
    normalized_checks, check_details = _extract_proof_verdicts(report)

    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update().get(
                pk=inspection.pk
            )
        )
        if locked.status == HarnessImageWorldInspection.Status.PUBLISHED:
            raise HostedHarnessError(
                "already_published",
                "This container image world has already been published as an immutable release.",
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
) -> HarnessImageWorldInspection:
    """Seal and publish a proved container-image world as an org-private release.

    When `settings.HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN` is configured, also seals
    and PostgreSQL-proves a companion starter suite via ALK's `seal_container_suite` and
    registers both atomically via `register_release`. Otherwise registers the sealed
    environment release honestly via `register_environment_release` without fabricating
    PostgreSQL suite proofs.

    Idempotent when already published, and concurrency-safe via `select_for_update()`.
    """
    with transaction.atomic():
        locked = (
            HarnessImageWorldInspection.no_workspace_objects.select_for_update().get(
                pk=inspection.pk
            )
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
        release_name = validate_release_name(name if name is not None else locked.name)
        snapshot = _snapshot_of(locked)
        fingerprint = _inspection_fingerprint(locked)

    postgres_dsn = (
        getattr(settings, "HARNESS_CONTAINER_IMAGE_PROOF_POSTGRES_DSN", None) or None
    )

    with tempfile.TemporaryDirectory(prefix="platform-image-world-seal-") as tmp:
        env_dest = Path(tmp) / "environment"
        suite_dest = Path(tmp) / "suite"
        _alk_seal(snapshot, env_dest, name=release_name)
        if postgres_dsn:
            _alk_seal_suite(
                snapshot,
                env_dest,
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
