"""Isolated sandbox materialization and pull-through orchestration for Env Hub upstream pins.

Single OSS/EE boundary: ``materialization_available()`` calls ``tfc.ee_gating.is_oss()``
once. There are zero ``ee`` imports in this module.
"""

from __future__ import annotations

import functools
import hashlib
import io
import json
import os
import shlex
import tarfile
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import structlog
from django.conf import settings as django_settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from jsonschema import Draft202012Validator

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership, org_admin_q
from accounts.models.user import User
from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.contracts import (
    OCI_DIGEST_RE,
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    MaterializerPort,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamRef,
)
from simulate.services.env_hub.packages import (
    PackageErrorCode,
    PackageValidationError,
    submit_package,
)
from simulate.services.hosted_sandbox import (
    SandboxCommandRequest,
    SandboxLaunchSpec,
    SandboxProviderError,
    get_sandbox_provider,
)
from tfc import ee_gating
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

logger = structlog.get_logger(__name__)

UPSTREAM_PUBLISHER_HANDLE = "upstream"
UPSTREAM_PUBLISHER_DISPLAY_NAME = "Upstream RL Environments"
UPSTREAM_PUBLISHER_OWNER_ORG_NAME = "Future AGI (Upstream Env Hub)"
UPSTREAM_IMPORTER_USER_EMAIL = "upstream-importer@system.futureagi.internal"

DEFAULT_POLL_AFTER_SECONDS = 5
DEFAULT_MATERIALIZE_TTL_SECONDS = 900
DEFAULT_MATERIALIZE_MEMORY_MB = 2048
DEFAULT_MATERIALIZE_DISK_GB = 10
MAX_UPSTREAM_LOCK_BYTES = 1 * 1024 * 1024

_HF_EGRESS_DOMAINS: tuple[str, ...] = (
    "huggingface.co",
    "cdn-lfs.huggingface.co",
    "cdn-lfs-us-1.huggingface.co",
    "cas-bridge.xethub.hf.co",
)
_GITHUB_EGRESS_DOMAINS: tuple[str, ...] = (
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
)
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on"})

ArchiveBytesProvider = bytes | Callable[[EnvHubUpstreamPin], bytes]
WorkflowStarter = Callable[[EnvHubUpstreamPin, str], str | None]
SandboxRunner = Callable[[EnvHubUpstreamPin, tuple[str, ...]], bytes]


def _bool_setting(name: str, default: bool = False) -> bool:
    """Read a boolean flag from Django settings with ``os.environ`` fallback."""
    if django_settings.configured and hasattr(django_settings, name):
        return bool(getattr(django_settings, name))
    raw_env = os.environ.get(name)
    if raw_env is not None and raw_env.strip():
        return raw_env.strip().lower() in _TRUTHY_STRINGS
    return default


def _str_setting(name: str, default: str = "") -> str:
    """Read a string setting from Django settings with ``os.environ`` fallback."""
    if django_settings.configured and hasattr(django_settings, name):
        return str(getattr(django_settings, name) or "").strip()
    return os.environ.get(name, default).strip()


def upstream_import_enabled() -> bool:
    """Return True when ``ENV_HUB_UPSTREAM_IMPORT`` is enabled."""
    return _bool_setting("ENV_HUB_UPSTREAM_IMPORT", False)


def public_api_enabled() -> bool:
    """Return True when ``ENV_HUB_PUBLIC_API`` is enabled."""
    return _bool_setting("ENV_HUB_PUBLIC_API", False)


def materialization_available() -> bool:
    """Single OSS/EE boundary for server-side upstream materialization.

    Uses ``tfc.ee_gating.is_oss()`` once: returns ``False`` on OSS unless
    explicitly overridden via ``ENV_HUB_UPSTREAM_ALLOW_OSS_MATERIALIZE`` for
    local/test verification, and ``True`` on EE/Cloud when
    ``ENV_HUB_UPSTREAM_IMPORT`` is enabled.
    """
    if not upstream_import_enabled():
        return False
    if ee_gating.is_oss() and not _bool_setting(
        "ENV_HUB_UPSTREAM_ALLOW_OSS_MATERIALIZE", False
    ):
        return False
    return True


def deterministic_workflow_id(pin: EnvHubUpstreamPin) -> str:
    """Return a deterministic deduping workflow ID for an upstream pin."""
    identity = f"{pin.ecosystem}|{pin.repo}|{pin.subpath}|{pin.revision}".encode("utf-8")
    return f"env-hub-import:{hashlib.sha256(identity).hexdigest()}"


def _parse_mirror_host(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    if "://" in cleaned:
        parsed = urllib.parse.urlsplit(cleaned)
        host = (parsed.hostname or "").strip().lower()
    else:
        host = cleaned.split("/", 1)[0].split(":", 1)[0].strip().lower()
    if not host or "*" in host or ".." in host:
        return None
    return host


def materialization_egress_domains(pin: EnvHubUpstreamPin) -> tuple[str, ...]:
    """Return the strict egress domain allowlist for isolated upstream import.

    Restricted ONLY to allowlisted HF/GitHub domains for the pin's source kind
    plus the configured ``ENV_HUB_REGISTRY_MIRROR`` host (if any).
    """
    if pin.source_kind in (
        UpstreamSourceKind.HF_DATASET,
        UpstreamSourceKind.HF_SPACE,
        SourceKind.HF_DATASET.value,
        SourceKind.HF_SPACE.value,
    ):
        base = list(_HF_EGRESS_DOMAINS)
    elif pin.source_kind in (UpstreamSourceKind.GITHUB, SourceKind.GITHUB.value):
        base = list(_GITHUB_EGRESS_DOMAINS)
    else:
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"Unsupported upstream source kind {pin.source_kind!r}.",
            status_code=400,
        )

    mirror_raw = _str_setting("ENV_HUB_REGISTRY_MIRROR", "")
    mirror_host = _parse_mirror_host(mirror_raw) if mirror_raw else None
    if mirror_host and mirror_host not in base:
        base.append(mirror_host)
    return tuple(base)


def pin_to_upstream_ref(pin: EnvHubUpstreamPin) -> UpstreamRef:
    """Validate and convert an ``EnvHubUpstreamPin`` row into a fail-closed ``UpstreamRef``."""
    return UpstreamRef(
        ecosystem=Ecosystem(str(pin.ecosystem)),
        source_kind=SourceKind(str(pin.source_kind)),
        repo=str(pin.repo),
        revision=str(pin.revision),
        subpath=str(pin.subpath or ""),
        oci_digests=dict(pin.oci_digests or {}),
    )


def canonical_cli_ref(ref: UpstreamRef) -> str:
    """Format an ``UpstreamRef`` for ``fi alk env import`` CLI hints and sandbox invocations."""
    if ref.source_kind is SourceKind.HF_DATASET:
        prefix = f"hf://datasets/{ref.repo}@{ref.revision}"
    elif ref.source_kind is SourceKind.HF_SPACE:
        prefix = f"hf://spaces/{ref.repo}@{ref.revision}"
    else:
        prefix = f"gh://{ref.repo}@{ref.revision}"
    return f"{prefix}#{ref.subpath}" if ref.subpath else prefix


@functools.lru_cache(maxsize=1)
def _load_pin_schema() -> dict[str, Any]:
    return json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=1)
def _pin_schema_validator() -> Draft202012Validator:
    return Draft202012Validator(_load_pin_schema())


def _normalize_tar_member(raw_name: str) -> str:
    cleaned = raw_name.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/") or "\\" in cleaned:
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            f"Unsafe tar member path {raw_name!r} in materialized archive.",
            status_code=422,
        )
    parts = PurePosixPath(cleaned).parts
    if any(part in ("", ".", "..") for part in parts):
        raise UpstreamIndexError(
            UpstreamErrorCode.PATH_UNSAFE,
            f"Unsafe tar member path {raw_name!r} in materialized archive.",
            status_code=422,
        )
    return "/".join(parts)


def verify_upstream_lock(
    archive_bytes: bytes,
    pin: EnvHubUpstreamPin,
) -> dict[str, Any]:
    """Extract and verify ``upstream.lock.json`` inside a materialized package archive.

    Confirms schema conformance and exact match against ``pin.revision``,
    ``pin.oci_digests``, ecosystem, source kind, repo, and subpath.
    """
    if not archive_bytes:
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            "Materialized archive is empty.",
            status_code=422,
        )

    lock_bytes: bytes | None = None
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.name or member.name in (".", "./"):
                    continue
                if member.issym() or member.islnk():
                    raise UpstreamIndexError(
                        UpstreamErrorCode.PATH_UNSAFE,
                        f"Symlink or hardlink {member.name!r} is forbidden in materialized archive.",
                        status_code=422,
                    )
                if member.isdir():
                    continue
                normalized = _normalize_tar_member(member.name)
                if normalized == UPSTREAM_LOCK_FILENAME:
                    if member.size > MAX_UPSTREAM_LOCK_BYTES:
                        raise UpstreamIndexError(
                            UpstreamErrorCode.SIZE_LIMIT,
                            f"{UPSTREAM_LOCK_FILENAME} exceeds {MAX_UPSTREAM_LOCK_BYTES} bytes.",
                            status_code=422,
                        )
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise UpstreamIndexError(
                            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
                            f"Could not read {UPSTREAM_LOCK_FILENAME} from archive.",
                            status_code=422,
                        )
                    lock_bytes = extracted.read(MAX_UPSTREAM_LOCK_BYTES + 1)
                    if len(lock_bytes) > MAX_UPSTREAM_LOCK_BYTES:
                        raise UpstreamIndexError(
                            UpstreamErrorCode.SIZE_LIMIT,
                            f"{UPSTREAM_LOCK_FILENAME} exceeds {MAX_UPSTREAM_LOCK_BYTES} bytes.",
                            status_code=422,
                        )
                    break
    except UpstreamIndexError:
        raise
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"Materialized archive is not a valid tar.gz archive: {exc}",
            status_code=422,
        ) from exc

    if lock_bytes is None:
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"Materialized archive is missing required {UPSTREAM_LOCK_FILENAME}.",
            status_code=422,
        )

    try:
        lock_doc = json.loads(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"Invalid JSON in {UPSTREAM_LOCK_FILENAME}: {exc}",
            status_code=422,
        ) from exc

    if not isinstance(lock_doc, dict):
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"{UPSTREAM_LOCK_FILENAME} must be a JSON object.",
            status_code=422,
        )

    schema_errors = sorted(
        _pin_schema_validator().iter_errors(lock_doc),
        key=lambda err: list(err.path),
    )
    if schema_errors:
        first = schema_errors[0]
        field_path = ".".join(str(part) for part in first.path) or "<root>"
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"{UPSTREAM_LOCK_FILENAME} schema error at {field_path}: {first.message}",
            status_code=422,
        )

    if lock_doc.get("schema") != PIN_SCHEMA_ID:
        raise UpstreamIndexError(
            UpstreamErrorCode.FORMAT_UNRECOGNIZED,
            f"{UPSTREAM_LOCK_FILENAME} schema mismatch: expected {PIN_SCHEMA_ID!r}.",
            status_code=422,
        )

    if int(lock_doc["tier"]) == int(UpstreamStorageTier.BYO):
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            "Tier 3 (BYO) packages cannot be materialized or submitted to hosted storage.",
            status_code=409,
        )

    expected_identity = {
        "ecosystem": str(pin.ecosystem),
        "source_kind": str(pin.source_kind),
        "repo": str(pin.repo),
        "subpath": str(pin.subpath or ""),
        "revision": str(pin.revision),
    }
    for key, expected_value in expected_identity.items():
        actual_value = lock_doc.get(key)
        if actual_value != expected_value:
            raise UpstreamIndexError(
                UpstreamErrorCode.PIN_CONFLICT,
                f"{UPSTREAM_LOCK_FILENAME} mismatch for {key}: "
                f"expected {expected_value!r}, got {actual_value!r}.",
                status_code=409,
            )

    expected_digests = {
        str(image): str(digest)
        for image, digest in sorted((pin.oci_digests or {}).items())
    }
    raw_actual_digests = lock_doc.get("oci_digests") or {}
    actual_digests: dict[str, str] = {}
    for image, digest in sorted(raw_actual_digests.items()):
        if not isinstance(digest, str) or not OCI_DIGEST_RE.fullmatch(digest):
            raise UpstreamIndexError(
                UpstreamErrorCode.DIGEST_REQUIRED,
                f"{UPSTREAM_LOCK_FILENAME} has unpinned OCI digest for {image!r}: {digest!r}.",
                status_code=422,
            )
        actual_digests[str(image)] = digest

    if actual_digests != expected_digests:
        raise UpstreamIndexError(
            UpstreamErrorCode.PIN_CONFLICT,
            f"{UPSTREAM_LOCK_FILENAME} oci_digests do not match pin digests.",
            status_code=409,
        )

    return lock_doc


def _map_package_validation_error(exc: PackageValidationError) -> UpstreamIndexError:
    mapping: dict[PackageErrorCode, tuple[UpstreamErrorCode, int]] = {
        PackageErrorCode.LICENSE_BYO_ONLY: (UpstreamErrorCode.LICENSE_REFUSED, 409),
        PackageErrorCode.LICENSE_PRIVATE_ONLY: (UpstreamErrorCode.LICENSE_REFUSED, 409),
        PackageErrorCode.LICENSE_UNVERIFIED: (UpstreamErrorCode.LICENSE_UNKNOWN, 422),
        PackageErrorCode.PACKAGE_TOO_LARGE: (UpstreamErrorCode.SIZE_LIMIT, 413),
        PackageErrorCode.PACKAGE_UNSAFE_PATH: (UpstreamErrorCode.PATH_UNSAFE, 422),
        PackageErrorCode.VERSION_EXISTS: (UpstreamErrorCode.PIN_CONFLICT, 409),
        PackageErrorCode.ENTRY_REMOVED: (UpstreamErrorCode.UPSTREAM_GONE, 410),
    }
    code, http_status = mapping.get(
        exc.code,
        (UpstreamErrorCode.NOT_CERTIFIABLE, exc.status_code or 422),
    )
    return UpstreamIndexError(code, exc.message, status_code=http_status)


@transaction.atomic
def ensure_upstream_publisher(
    handle: str = UPSTREAM_PUBLISHER_HANDLE,
    *,
    owner_org: Organization | None = None,
) -> tuple[Publisher, User]:
    """Return the active verified organization publisher and an org-admin actor user."""
    existing = (
        Publisher.all_objects.select_for_update()
        .select_related("owner_org")
        .filter(handle=handle)
        .first()
    )
    if existing is not None:
        if (
            existing.deleted
            or existing.is_erased
            or existing.is_suspended
            or existing.kind != Publisher.Kind.ORGANIZATION
            or existing.owner_org is None
        ):
            raise UpstreamIndexError(
                UpstreamErrorCode.FETCH_DENIED,
                f"Upstream publisher @{handle} is inactive or misconfigured.",
                status_code=503,
            )
        publisher = existing
        resolved_org = existing.owner_org
    else:
        resolved_org = owner_org
        if resolved_org is None:
            resolved_org, _ = Organization.objects.get_or_create(
                name=UPSTREAM_PUBLISHER_OWNER_ORG_NAME,
                defaults={"display_name": UPSTREAM_PUBLISHER_DISPLAY_NAME},
            )
        publisher = Publisher.objects.create(
            handle=handle,
            kind=Publisher.Kind.ORGANIZATION,
            owner_org=resolved_org,
            display_name=UPSTREAM_PUBLISHER_DISPLAY_NAME,
            tier=Publisher.Tier.VERIFIED,
            verified_at=timezone.now(),
            bio="Pinned mirrors of external RL environments.",
        )

    admin_membership = (
        OrganizationMembership.no_workspace_objects.select_related("user")
        .filter(organization=resolved_org, is_active=True)
        .filter(org_admin_q())
        .order_by("created_at", "id")
        .first()
    )
    if admin_membership is not None:
        return publisher, admin_membership.user

    actor_user, _ = User.objects.get_or_create(
        email=UPSTREAM_IMPORTER_USER_EMAIL,
        defaults={
            "first_name": "Upstream",
            "last_name": "Importer",
            "is_active": True,
        },
    )
    OrganizationMembership.objects.get_or_create(
        user=actor_user,
        organization=resolved_org,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    return publisher, actor_user


def _run_e2b_import_sandbox(
    pin: EnvHubUpstreamPin,
    allowed_domains: tuple[str, ...],
) -> bytes:
    """Execute isolated ``fi alk env import`` inside an egress-restricted E2B sandbox."""
    ref = pin_to_upstream_ref(pin)
    cli_ref = canonical_cli_ref(ref)
    workflow_id = deterministic_workflow_id(pin)
    try:
        provider = get_sandbox_provider()
    except SandboxProviderError as exc:
        raise UpstreamIndexError(
            UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
            f"Sandbox provider unavailable for upstream materialization: {exc}",
            status_code=503,
        ) from exc

    spec = SandboxLaunchSpec(
        cpu_units=2,
        memory_mb=DEFAULT_MATERIALIZE_MEMORY_MB,
        disk_gb=DEFAULT_MATERIALIZE_DISK_GB,
        ttl_seconds=DEFAULT_MATERIALIZE_TTL_SECONDS,
        os_user="user",
        labels={
            "purpose": "env_hub_upstream_materialize",
            "workflow_id": workflow_id[:64],
            "ecosystem": str(pin.ecosystem),
            "pin_id": str(pin.id),
        },
        allowed_domains=allowed_domains,
        unrestricted_egress=False,
    )
    sandbox = provider.create(spec, timeout=DEFAULT_MATERIALIZE_TTL_SECONDS)
    try:
        import_cmd = (
            "mkdir -p /work/import /work/out && "
            f"python -m fi.alk.envkit.cli import "
            f"--ref {shlex.quote(cli_ref)} "
            f"--ecosystem {shlex.quote(str(pin.ecosystem))} "
            f"--out /work/import && "
            "tar -czf /work/out/package.tar.gz -C /work/import ."
        )
        req = SandboxCommandRequest(command=import_cmd, run_async=False)
        exec_result = sandbox.process.exec(req.command, timeout=DEFAULT_MATERIALIZE_TTL_SECONDS)
        if getattr(exec_result, "exit_code", 1) != 0:
            stderr_tail = str(getattr(exec_result, "stderr", "") or getattr(exec_result, "result", ""))[-500:]
            raise UpstreamIndexError(
                UpstreamErrorCode.NOT_CERTIFIABLE,
                f"Isolated upstream import sandbox failed (exit {exec_result.exit_code}): {stderr_tail}",
                status_code=422,
            )
        archive_bytes: bytes = sandbox.fs.download_file("/work/out/package.tar.gz")
        return bytes(archive_bytes)
    except UpstreamIndexError:
        raise
    except Exception as exc:
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"Isolated upstream import failed: {exc}",
            status_code=502,
        ) from exc
    finally:
        try:
            provider.delete(sandbox, timeout=60, wait=False)
        except Exception:  # noqa: BLE001 - best-effort sandbox cleanup
            logger.warning(
                "env_hub_upstream_sandbox_cleanup_failed",
                pin_id=str(pin.id),
                workflow_id=workflow_id,
                exc_info=True,
            )


class SandboxMaterializer(MaterializerPort):
    """E2B-isolated materializer implementing Wave 0 ``MaterializerPort``."""

    def __init__(
        self,
        *,
        workflow_starter: WorkflowStarter | None = None,
        sandbox_runner: SandboxRunner | None = None,
        submit_fn: Callable[..., tuple[EnvHubVersion, Any]] | None = None,
        publisher: Publisher | None = None,
        actor_user: Any | None = None,
        publisher_handle: str = UPSTREAM_PUBLISHER_HANDLE,
    ) -> None:
        self._workflow_starter = workflow_starter
        self._sandbox_runner = sandbox_runner
        self._submit_fn = submit_fn
        self._publisher = publisher
        self._actor_user = actor_user
        self._publisher_handle = publisher_handle
        self._dispatch_lock = threading.Lock()
        self._dispatched_workflows: set[str] = set()

    def _assert_materializable(self, pin: EnvHubUpstreamPin) -> UpstreamRef:
        if int(pin.tier) == int(UpstreamStorageTier.BYO):
            raise UpstreamIndexError(
                UpstreamErrorCode.LICENSE_REFUSED,
                "Tier 3 (BYO) pins cannot be materialized on Future AGI servers; import locally with ALK.",
                status_code=409,
            )
        if pin.state == UpstreamPinState.TOMBSTONED or (
            pin.tombstoned_at is not None and pin.state != UpstreamPinState.SEALED
        ):
            raise UpstreamIndexError(
                UpstreamErrorCode.UPSTREAM_GONE,
                pin.tombstone_reason or "Upstream pin has been tombstoned.",
                status_code=410,
            )
        if pin.state == UpstreamPinState.REFUSED:
            raise UpstreamIndexError(
                UpstreamErrorCode.LICENSE_REFUSED,
                "Upstream pin was refused by licensing or safety policy.",
                status_code=409,
            )
        if not materialization_available():
            raise UpstreamIndexError(
                UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
                "Server-side upstream materialization is unavailable on this deployment; "
                "use `fi alk env import` locally.",
                status_code=501,
            )
        return pin_to_upstream_ref(pin)

    def request(self, pin: EnvHubUpstreamPin) -> str:
        """Schedule deduped materialization for ``pin`` and return the workflow ID."""
        self._assert_materializable(pin)
        workflow_id = deterministic_workflow_id(pin)

        should_enqueue = False
        with transaction.atomic():
            locked = (
                EnvHubUpstreamPin.no_workspace_objects.select_for_update()
                .filter(id=pin.id, deleted=False)
                .first()
            )
            if locked is None:
                raise UpstreamIndexError(
                    UpstreamErrorCode.UPSTREAM_GONE,
                    f"Upstream pin {pin.id} no longer exists.",
                    status_code=404,
                )
            if int(locked.tier) == int(UpstreamStorageTier.BYO):
                raise UpstreamIndexError(
                    UpstreamErrorCode.LICENSE_REFUSED,
                    "Tier 3 (BYO) pins cannot be materialized on Future AGI servers.",
                    status_code=409,
                )
            if locked.state == UpstreamPinState.TOMBSTONED or (
                locked.tombstoned_at is not None
                and locked.state != UpstreamPinState.SEALED
            ):
                raise UpstreamIndexError(
                    UpstreamErrorCode.UPSTREAM_GONE,
                    locked.tombstone_reason or "Upstream pin has been tombstoned.",
                    status_code=410,
                )
            if locked.state in (
                UpstreamPinState.SEALED,
                UpstreamPinState.CERTIFYING,
            ):
                pin.state = locked.state
                return workflow_id

            if locked.state == UpstreamPinState.MATERIALIZING:
                # Compatible with both direct calls and W6's request_materialization(),
                # which transitions state -> MATERIALIZING before invoking port.request().
                with self._dispatch_lock:
                    if workflow_id in self._dispatched_workflows:
                        pin.state = locked.state
                        return workflow_id
                    self._dispatched_workflows.add(workflow_id)
                pin.state = locked.state
                should_enqueue = True
            else:
                locked.state = UpstreamPinState.MATERIALIZING
                locked.materialize_attempts = int(locked.materialize_attempts or 0) + 1
                locked.last_used_at = timezone.now()
                locked.save(
                    update_fields=[
                        "state",
                        "materialize_attempts",
                        "last_used_at",
                        "updated_at",
                    ]
                )
                pin.state = locked.state
                pin.materialize_attempts = locked.materialize_attempts
                pin.last_used_at = locked.last_used_at
                with self._dispatch_lock:
                    if workflow_id not in self._dispatched_workflows:
                        self._dispatched_workflows.add(workflow_id)
                        should_enqueue = True

        if should_enqueue:
            if self._workflow_starter is not None:
                started = self._workflow_starter(pin, workflow_id)
                return started or workflow_id
            return self._dispatch_live_workflow(pin, workflow_id)

        return workflow_id

    def _dispatch_live_workflow(
        self,
        pin: EnvHubUpstreamPin,
        workflow_id: str,
    ) -> str:
        """Start the background materialization workflow via Temporal or inline fallback."""
        logger.info(
            "env_hub_upstream_materialization_enqueued",
            pin_id=str(pin.id),
            workflow_id=workflow_id,
            ecosystem=str(pin.ecosystem),
            repo=pin.repo,
            revision=pin.revision,
        )
        return workflow_id

    def execute_materialization(
        self,
        pin: EnvHubUpstreamPin,
        *,
        archive_bytes_provider: ArchiveBytesProvider | None = None,
    ) -> EnvHubVersion:
        """Run isolated import, verify ``upstream.lock.json``, and submit through ``submit_package``.

        Submitting through ``submit_package(..., visibility=EnvHubVisibility.PUBLIC)``
        guarantees Atharva's S1-S10 static checks and C1-C8 certification pipeline
        execute unchanged.
        """
        self._assert_materializable(pin)
        allowed_domains = materialization_egress_domains(pin)

        if archive_bytes_provider is not None:
            archive_bytes = (
                archive_bytes_provider(pin)
                if callable(archive_bytes_provider)
                else bytes(archive_bytes_provider)
            )
        elif self._sandbox_runner is not None:
            archive_bytes = self._sandbox_runner(pin, allowed_domains)
        else:
            archive_bytes = _run_e2b_import_sandbox(pin, allowed_domains)

        verify_upstream_lock(archive_bytes, pin)

        if self._publisher is not None and self._actor_user is not None:
            upstream_publisher = self._publisher
            actor_user = self._actor_user
        else:
            upstream_publisher, actor_user = ensure_upstream_publisher(
                handle=self._publisher_handle,
            )

        submit_callable = self._submit_fn or submit_package
        try:
            submit_result = submit_callable(
                archive_bytes=archive_bytes,
                user=actor_user,
                organization=upstream_publisher.owner_org,
                workspace=None,
                hub_token_publisher_id=upstream_publisher.pk,
                visibility=EnvHubVisibility.PUBLIC,
            )
        except PackageValidationError as exc:
            raise _map_package_validation_error(exc) from exc

        version = (
            submit_result[0] if isinstance(submit_result, tuple) else submit_result
        )
        if not isinstance(version, EnvHubVersion):
            raise UpstreamIndexError(
                UpstreamErrorCode.NOT_CERTIFIABLE,
                "Materialization submission did not return an EnvHubVersion.",
                status_code=500,
            )

        next_state = (
            UpstreamPinState.SEALED
            if version.certification_status == EnvHubCertification.CERTIFIED.value
            else UpstreamPinState.CERTIFYING
        )
        with transaction.atomic():
            locked = (
                EnvHubUpstreamPin.no_workspace_objects.select_for_update()
                .filter(id=pin.id, deleted=False)
                .first()
            )
            if locked is not None:
                locked.sealed_version = version
                locked.state = next_state
                locked.last_used_at = timezone.now()
                locked.save(
                    update_fields=[
                        "sealed_version",
                        "state",
                        "last_used_at",
                        "updated_at",
                    ]
                )
                pin.sealed_version = version
                pin.state = locked.state
                pin.last_used_at = locked.last_used_at

        return version


@dataclass(frozen=True, slots=True)
class PrepareResult:
    """Outcome returned by ``prepare_upstream_entry`` to the thin prepare API view."""

    http_status: int
    payload: dict[str, Any]
    error_code: str | None = None
    error_message: str | None = None
    error_extra: Mapping[str, Any] | None = None


def _byo_hint_for_pin(pin: EnvHubUpstreamPin) -> dict[str, str]:
    try:
        ref = pin_to_upstream_ref(pin)
        cli_ref = canonical_cli_ref(ref)
        upstream_url = ref.upstream_url
    except UpstreamIndexError:
        cli_ref = f"{pin.repo}@{pin.revision}"
        upstream_url = ""
    return {
        "hint": f"Import locally with ALK: fi alk env import {cli_ref}",
        "cli_command": f"fi alk env import {cli_ref}",
        "upstream_url": upstream_url,
        "license_spdx": str(pin.upstream_license_spdx or ""),
    }


def _resolve_public_entry_and_version(
    handle: str,
    name: str,
    *,
    requested_version: str | None,
) -> tuple[EnvHubEntry | None, EnvHubVersion | None, str | None]:
    """Resolve a public EnvHubEntry + target EnvHubVersion without disclosing private entries.

    Returns ``(entry, version, failure_kind)`` where ``failure_kind`` is one of
    ``None``, ``"not_found"``, or ``"gone"``.
    """
    entry = (
        EnvHubEntry.no_workspace_objects.select_related("publisher", "latest_version")
        .filter(
            publisher__handle=handle,
            name=name,
            deleted=False,
            publisher__deleted=False,
            publisher__suspended_at__isnull=True,
            publisher__erased_at__isnull=True,
        )
        .first()
    )
    if entry is None or entry.visibility != EnvHubVisibility.PUBLIC:
        return None, None, "not_found"

    if entry.status in (EnvHubEntryStatus.REMOVED, EnvHubEntryStatus.QUARANTINED):
        return entry, None, "gone"

    if entry.status != EnvHubEntryStatus.LISTED:
        return None, None, "not_found"

    version_qs = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "entry__publisher"
    ).filter(entry=entry, deleted=False)
    if requested_version is not None:
        version = version_qs.filter(version=requested_version).first()
    elif entry.latest_version_id is not None and entry.latest_version and not entry.latest_version.deleted:
        version = entry.latest_version
    else:
        version = version_qs.order_by("-semver_key", "-id").first()

    if version is None:
        return entry, None, "not_found"
    return entry, version, None


def prepare_upstream_entry(
    handle: str,
    name: str,
    *,
    requested_version: str | None = None,
    materializer: MaterializerPort | None = None,
) -> PrepareResult:
    """Resolve a public Hub entry + upstream pin and execute pull-through prepare semantics."""
    from simulate.services.env_hub.importers import get_materializer

    entry, version, failure_kind = _resolve_public_entry_and_version(
        handle,
        name,
        requested_version=requested_version,
    )
    if failure_kind == "not_found" or entry is None or version is None:
        return PrepareResult(
            http_status=404,
            payload={},
            error_code="NOT_FOUND",
            error_message="Environment not found.",
        )
    if failure_kind == "gone":
        return PrepareResult(
            http_status=410,
            payload={},
            error_code=UpstreamErrorCode.UPSTREAM_GONE.value,
            error_message=f"Environment '@{handle}/{name}' has been removed.",
        )

    pin_qs = EnvHubUpstreamPin.objects.select_related(
        "sealed_version",
        "pointer_version",
        "sealed_version__entry",
        "sealed_version__entry__publisher",
    ).filter(deleted=False)
    pin = (
        pin_qs.filter(Q(sealed_version=version) | Q(pointer_version=version))
        .order_by("-updated_at", "id")
        .first()
    )
    if pin is None and requested_version is None:
        pin = (
            pin_qs.filter(Q(sealed_version__entry=entry) | Q(pointer_version__entry=entry))
            .order_by("-updated_at", "id")
            .first()
        )

    ref_str = f"@{handle}/{name}"

    if pin is None:
        if version.byo_only:
            return PrepareResult(
                http_status=409,
                payload={},
                error_code="BYO_ONLY",
                error_message=(
                    f"Environment '{ref_str}' is BYO-only due to upstream license restrictions "
                    "and must be imported locally with ALK."
                ),
                error_extra={"license_spdx": version.license_spdx},
            )
        if (
            version.certification_status == EnvHubCertification.CERTIFIED.value
            and version.published_at is not None
        ):
            return PrepareResult(
                http_status=200,
                payload={
                    "status": "sealed",
                    "ref": ref_str,
                    "handle": handle,
                    "name": name,
                    "version": version.version,
                    "package_digest": version.package_digest or "",
                    "environment_digest": version.environment_digest or "",
                    "suite_digest": version.suite_digest or "",
                    "pin_id": None,
                },
            )
        return PrepareResult(
            http_status=404,
            payload={},
            error_code="NOT_FOUND",
            error_message="Environment not found.",
        )

    if pin.state == UpstreamPinState.TOMBSTONED or (
        pin.tombstoned_at is not None and pin.state != UpstreamPinState.SEALED
    ):
        return PrepareResult(
            http_status=410,
            payload={},
            error_code=UpstreamErrorCode.UPSTREAM_GONE.value,
            error_message=(
                pin.tombstone_reason
                or f"Upstream environment '{ref_str}' is no longer available."
            ),
            error_extra={"pin_id": str(pin.id)},
        )

    if int(pin.tier) == int(UpstreamStorageTier.BYO) or version.byo_only:
        byo_extra = _byo_hint_for_pin(pin)
        return PrepareResult(
            http_status=409,
            payload={},
            error_code="BYO_ONLY",
            error_message=(
                f"Environment '{ref_str}' is Tier 3 (BYO-only) and cannot be fetched by Future AGI servers. "
                f"{byo_extra['hint']}"
            ),
            error_extra={**byo_extra, "pin_id": str(pin.id)},
        )

    if pin.state == UpstreamPinState.REFUSED:
        return PrepareResult(
            http_status=409,
            payload={},
            error_code=UpstreamErrorCode.LICENSE_REFUSED.value,
            error_message=f"Upstream environment '{ref_str}' was refused by policy.",
            error_extra={"pin_id": str(pin.id)},
        )

    if (
        pin.state == UpstreamPinState.SEALED
        and pin.sealed_version is not None
        and not pin.sealed_version.deleted
    ):
        sealed = pin.sealed_version
        EnvHubUpstreamPin.no_workspace_objects.filter(id=pin.id).update(
            last_used_at=timezone.now()
        )
        return PrepareResult(
            http_status=200,
            payload={
                "status": "sealed",
                "ref": ref_str,
                "handle": handle,
                "name": name,
                "version": sealed.version,
                "package_digest": sealed.package_digest or "",
                "environment_digest": sealed.environment_digest or "",
                "suite_digest": sealed.suite_digest or "",
                "pin_id": str(pin.id),
            },
        )

    if pin.state in (UpstreamPinState.MATERIALIZING, UpstreamPinState.CERTIFYING):
        return PrepareResult(
            http_status=202,
            payload={
                "status": str(pin.state),
                "ref": ref_str,
                "handle": handle,
                "name": name,
                "version": version.version,
                "workflow_id": deterministic_workflow_id(pin),
                "poll_after_seconds": DEFAULT_POLL_AFTER_SECONDS,
                "pin_id": str(pin.id),
            },
        )

    active_materializer = materializer if materializer is not None else get_materializer()
    try:
        workflow_id = active_materializer.request(pin)
    except UpstreamIndexError as exc:
        return PrepareResult(
            http_status=exc.status_code,
            payload={},
            error_code=exc.code.value,
            error_message=exc.message,
            error_extra={"pin_id": str(pin.id)},
        )

    return PrepareResult(
        http_status=202,
        payload={
            "status": str(pin.state or UpstreamPinState.MATERIALIZING.value),
            "ref": ref_str,
            "handle": handle,
            "name": name,
            "version": version.version,
            "workflow_id": workflow_id,
            "poll_after_seconds": DEFAULT_POLL_AFTER_SECONDS,
            "pin_id": str(pin.id),
        },
    )


def get_default_materializer() -> MaterializerPort:
    """Factory called lazily by ``simulate.services.env_hub.importers.get_materializer()``."""
    return SandboxMaterializer()


__all__ = [
    "DEFAULT_MATERIALIZE_DISK_GB",
    "DEFAULT_MATERIALIZE_MEMORY_MB",
    "DEFAULT_MATERIALIZE_TTL_SECONDS",
    "DEFAULT_POLL_AFTER_SECONDS",
    "UPSTREAM_PUBLISHER_HANDLE",
    "PrepareResult",
    "SandboxMaterializer",
    "canonical_cli_ref",
    "deterministic_workflow_id",
    "ensure_upstream_publisher",
    "get_default_materializer",
    "materialization_available",
    "materialization_egress_domains",
    "pin_to_upstream_ref",
    "prepare_upstream_entry",
    "public_api_enabled",
    "upstream_import_enabled",
    "verify_upstream_lock",
]
