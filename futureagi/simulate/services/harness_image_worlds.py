"""Service layer for "World from your image" (container-image world inspections).

Inspects a pinned container image (`@sha256:...`), records human review across the four
sections (Tables, Tools, Personal data, Relationships), proves the world via ALK's four
determinism/verification checks, and publishes an org-private `HarnessEnvironmentRelease`.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from django.db import transaction

from simulate.models import HarnessImageWorldInspection
from simulate.selectors.agent_environments import in_scope
from simulate.services.harness_releases import register_environment_release
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

SUPPORTED_RUNTIMES: tuple[str, ...] = (HarnessImageWorldInspection.Runtime.SQLITE_MCP,)

REVIEW_SECTIONS: tuple[str, ...] = (
    "tables",
    "tools",
    "personal_data",
    "relationships",
)

CHECK_NAMES: tuple[str, ...] = (
    "starts_from_pinned_image",
    "resets_to_same_state_twice",
    "reference_solution_passes",
    "wrong_answer_fails",
)

DEFAULT_REVIEWS: dict[str, bool] = dict.fromkeys(REVIEW_SECTIONS, False)
DEFAULT_CHECKS: dict[str, str] = dict.fromkeys(CHECK_NAMES, "not_run")

RELEASE_NAME_REGEX = r"^[a-z][a-z0-9_]*$"
RELEASE_NAME_MAX_LENGTH = 128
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
_SAFE_PROBE_FAILURE_MESSAGE = (
    "Container image inspection failed. Check that the image digest is accessible "
    "and contains a valid SQLite schema and tool specification."
)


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
    schema_sql: str


def _snapshot_of(inspection: HarnessImageWorldInspection) -> _InspectionSnapshot:
    return _InspectionSnapshot(
        image_ref=inspection.image_ref,
        runtime=inspection.runtime,
        probe_source=inspection.probe_source,
        resolved_image_digest=inspection.resolved_image_digest,
        tables=list(inspection.tables or []),
        tools=list(inspection.tools or []),
        personal_data=list(inspection.personal_data or []),
        relationships=list(inspection.relationships or []),
        schema_sql=inspection.schema_sql or "",
    )


def _uuid_or_none(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def validate_pinned_image_ref(image_ref: str) -> str:
    """Require a shell-safe OCI image reference pinned by lowercase `@sha256:<64-hex>`."""
    if not isinstance(image_ref, str) or not image_ref or len(image_ref) > 1024:
        raise HostedHarnessError(
            "image_ref_invalid",
            "Provide a valid container image reference pinned with @sha256:<64-hex>.",
            status_code=400,
        )
    if (
        image_ref.startswith("-")
        or _SHELL_META_RE.search(image_ref)
        or ".." in image_ref
        or "//" in image_ref
    ):
        raise HostedHarnessError(
            "image_ref_invalid",
            "Container image reference contains invalid characters, leading flag, or whitespace.",
            status_code=400,
        )
    if "@" not in image_ref:
        if _REPO_TAG_RE.fullmatch(image_ref):
            raise HostedHarnessError(
                "image_ref_unpinned",
                "Container image must be pinned with an immutable @sha256:<64-hex> digest (tags like :latest are not allowed).",
                status_code=400,
            )
        raise HostedHarnessError(
            "image_ref_invalid",
            "Container image reference is not a valid image name.",
            status_code=400,
        )
    if image_ref.count("@") != 1:
        raise HostedHarnessError(
            "image_ref_invalid",
            "Container image reference is invalid.",
            status_code=400,
        )
    name_part, digest_part = image_ref.split("@", 1)
    if not name_part or not _REPO_TAG_RE.fullmatch(name_part):
        raise HostedHarnessError(
            "image_ref_invalid",
            "Container image repository name is invalid.",
            status_code=400,
        )
    if not _SHA256_DIGEST_RE.fullmatch(digest_part):
        raise HostedHarnessError(
            "image_ref_invalid",
            "Container image digest must be a lowercase sha256:<64-hex> digest.",
            status_code=400,
        )
    return image_ref


def validate_runtime(runtime: str) -> str:
    """Validate that runtime is one of the supported container-image world runtimes."""
    if not isinstance(runtime, str) or runtime not in SUPPORTED_RUNTIMES:
        raise HostedHarnessError(
            "runtime_unsupported",
            f"Unsupported runtime {runtime!r}. Supported runtimes: {', '.join(SUPPORTED_RUNTIMES)}.",
            status_code=400,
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
        items.append(
            {
                "table": str(_get(entry, "table", "")),
                "column": str(_get(entry, "column", "")),
                "kind": str(_get(entry, "kind", "")),
                "action": str(_get(entry, "action") or "replace_with_generated_data"),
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
    "image_probe_failed": _SAFE_PROBE_FAILURE_MESSAGE,
    "image_schema_invalid": (
        "Container image schema is invalid or contains unsupported SQLite objects."
    ),
    "container_world_unmaterializable": (
        "Container image schema could not be materialized into an isolated world."
    ),
}
_DEFAULT_SAFE_ALK_MESSAGE = "Container image operation failed."


def _map_container_image_error(
    exc: Any, *, image_ref: str, runtime: str
) -> HostedHarnessError:
    """Translate ALK `ContainerImageError` to a structured `HostedHarnessError`."""
    code = str(exc.code)
    retryable = bool(getattr(exc, "retryable", False))
    if code in _BAD_REQUEST_ALK_CODES:
        status_code = 400
    elif code in _CONFLICT_ALK_CODES:
        status_code = 409
    else:
        status_code = 422
    if code in _CLIENT_VISIBLE_ALK_CODES:
        return HostedHarnessError(
            code,
            str(exc.detail),
            status_code=status_code,
            retryable=retryable,
        )
    logger.warning(
        "container_image_alk_error",
        code=code,
        image_ref=image_ref,
        runtime=runtime,
        detail=exc.detail,
    )
    return HostedHarnessError(
        code,
        _SAFE_ALK_FAILURE_MESSAGES.get(code, _DEFAULT_SAFE_ALK_MESSAGE),
        status_code=status_code,
        retryable=retryable,
    )


def _build_alk_inspection(
    alk_inspection_cls: Any, snapshot: _InspectionSnapshot
) -> Any:
    return alk_inspection_cls.model_validate(
        {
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
    )


def _alk_inspect(image_ref: str, runtime: str) -> Any:
    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            inspect_container_image,
        )
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_inspector_unavailable",
            "Container image inspection runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    try:
        return inspect_container_image(image_ref=image_ref, runtime=runtime)
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc, image_ref=image_ref, runtime=runtime
        ) from exc


def _alk_prove(snapshot: _InspectionSnapshot) -> Any:
    try:
        from fi.alk.harness.container_image import (
            ContainerImageError,
            ContainerImageInspection,
            prove_container_world,
        )
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_prover_unavailable",
            "Container image proof runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
    try:
        return prove_container_world(alk_inspection)
    except ContainerImageError as exc:
        raise _map_container_image_error(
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
    except ImportError as exc:
        raise HostedHarnessError(
            "container_image_sealer_unavailable",
            "Container image sealing runtime (fi.alk.harness.container_image) is not available.",
            status_code=503,
        ) from exc

    alk_inspection = _build_alk_inspection(ContainerImageInspection, snapshot)
    try:
        return seal_container_world(alk_inspection, destination, name=name)
    except ContainerImageError as exc:
        raise _map_container_image_error(
            exc, image_ref=snapshot.image_ref, runtime=snapshot.runtime
        ) from exc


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
) -> HarnessImageWorldInspection:
    """Validate and inspect a pinned container image, persisting its reviewable world state."""
    validated_ref = validate_pinned_image_ref(image_ref)
    validated_runtime = validate_runtime(runtime)
    resolved_name = validate_release_name(
        name if name is not None else _default_name_for_image(validated_ref)
    )

    result = _alk_inspect(validated_ref, validated_runtime)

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
        reviews=dict(DEFAULT_REVIEWS),
        checks=dict(DEFAULT_CHECKS),
        check_details={},
        error=None,
        schema_sql=str(_get(result, "schema_sql") or ""),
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
) -> HarnessImageWorldInspection:
    """Record a human approval toggle for one review section under a row lock.

    Un-checking any review after proof checks have run resets checks and returns status to
    `inspected` so stale proofs cannot be published.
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

        reviews = {
            sec: bool((locked.reviews or {}).get(sec, False)) for sec in REVIEW_SECTIONS
        }
        reviews[section] = bool(approved)
        locked.reviews = reviews

        update_fields = ["reviews", "updated_at"]
        checks_were_run = any(
            (locked.checks or {}).get(name, "not_run") != "not_run"
            for name in CHECK_NAMES
        )
        if not bool(approved) and (
            checks_were_run
            or locked.status == HarnessImageWorldInspection.Status.PROVED
        ):
            locked.checks = dict(DEFAULT_CHECKS)
            locked.check_details = {}
            locked.status = HarnessImageWorldInspection.Status.INSPECTED
            locked.error = None
            update_fields.extend(["checks", "check_details", "status", "error"])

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

        locked.checks = normalized_checks
        locked.check_details = check_details
        if all(status == "passed" for status in normalized_checks.values()):
            locked.status = HarnessImageWorldInspection.Status.PROVED
            locked.error = None
        else:
            locked.status = HarnessImageWorldInspection.Status.INSPECTED
            locked.error = None

        locked.save(
            update_fields=["checks", "check_details", "status", "error", "updated_at"]
        )
        return locked


def publish_image_world(
    inspection: HarnessImageWorldInspection,
    *,
    name: str | None = None,
) -> HarnessImageWorldInspection:
    """Seal and publish a proved container-image world as an org-private release.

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

    with tempfile.TemporaryDirectory(prefix="platform-image-world-seal-") as tmp:
        dest = Path(tmp) / "release"
        _alk_seal(snapshot, dest, name=release_name)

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

            environment = register_environment_release(
                dest, organization=locked.organization
            )
            locked.name = release_name
            locked.release = environment
            locked.release_digest = environment.digest
            locked.suite_digest = None
            locked.status = HarnessImageWorldInspection.Status.PUBLISHED
            locked.error = None
            locked.save(
                update_fields=[
                    "name",
                    "release",
                    "release_digest",
                    "suite_digest",
                    "status",
                    "error",
                    "updated_at",
                ]
            )
            return locked
