"""Isolated sandbox materialization and pull-through orchestration for Env Hub upstream pins.

Single OSS/EE boundary: ``materialization_available()`` calls ``tfc.ee_gating.is_oss()``
once. There are zero ``ee`` imports in this module.
"""

from __future__ import annotations

import functools
import io
import json
import os
import shlex
import tarfile
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import structlog
from django.conf import settings as django_settings
from django.db import transaction
from django.utils import timezone
from jsonschema import Draft202012Validator

from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubCertification,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub_upstream import (
    pin_for_prepare,
    resolve_public_prepare_target,
)
from simulate.services.env_hub.importers.catalog_sync import (
    UPSTREAM_PUBLISHER_HANDLE,
    ensure_upstream_publisher,
    ensure_upstream_service_actor,
    promote_sealed_version,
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
from simulate.services.env_hub.importers.state import (
    deterministic_workflow_id,
    is_prepare_stale,
    request_materialization,
    sanitize_prepare_error,
    upstream_prepare_stale_seconds,
)
from simulate.services.env_hub.importers.tiers import upstream_import_enabled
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

logger = structlog.get_logger(__name__)

DEFAULT_POLL_AFTER_SECONDS = 5
DEFAULT_MATERIALIZE_TTL_SECONDS = 900
DEFAULT_MATERIALIZE_MEMORY_MB = 2048
DEFAULT_MATERIALIZE_DISK_GB = 10
MAX_UPSTREAM_LOCK_BYTES = 1 * 1024 * 1024

_HF_EGRESS_DOMAINS: tuple[str, ...] = (
    "huggingface.co",
    "cdn-lfs.huggingface.co",
    "cdn-lfs-us-1.huggingface.co",
    "cdn-lfs-eu-1.huggingface.co",
    "datasets-server.huggingface.co",
    "cas-bridge.xethub.hf.co",
    "cas-server.xethub.hf.co",
    "transfer.xethub.hf.co",
    "us.gcp.cdn.hf.co",
    "eu.gcp.cdn.hf.co",
)
_GITHUB_EGRESS_DOMAINS: tuple[str, ...] = (
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "raw.githubusercontent.com",
    "objects.githubusercontent.com",
)
_OCI_REGISTRY_EGRESS_DOMAINS: tuple[str, ...] = (
    "registry-1.docker.io",
    "auth.docker.io",
    "ghcr.io",
    "gcr.io",
    "quay.io",
    "public.ecr.aws",
    "mcr.microsoft.com",
    "nvcr.io",
)
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "on"})
_PREPARE_ACTIVE_STATUSES = frozenset(
    {
        UpstreamPinState.MATERIALIZING.value,
        UpstreamPinState.CERTIFYING.value,
    }
)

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


def _normalize_oci_repo_key(image: str, mirror_prefix: str = "") -> str:
    """Strip an optional ``ENV_HUB_REGISTRY_MIRROR`` prefix from an OCI repository key."""
    cleaned = image.strip()
    if mirror_prefix:
        prefix = mirror_prefix.strip()
        if "://" in prefix:
            parsed = urllib.parse.urlsplit(prefix)
            prefix = f"{parsed.netloc}{parsed.path}".strip("/")
        else:
            prefix = prefix.strip("/")
        if prefix and cleaned.startswith(f"{prefix}/"):
            cleaned = cleaned[len(prefix) + 1 :]
    return cleaned


def materialization_egress_domains(pin: EnvHubUpstreamPin) -> tuple[str, ...]:
    """Return the strict egress domain allowlist for isolated upstream import.

    Restricted ONLY to allowlisted HF/GitHub domains for the pin's source kind,
    plus HF dataset domains for GitHub Verifiers/NeMo Gym recipes, OCI registry
    domains for Harbor/Verifiers digest resolution, and the configured
    ``ENV_HUB_REGISTRY_MIRROR`` host (if any).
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

    def _extend_unique(domains: tuple[str, ...]) -> None:
        for domain in domains:
            if domain not in base:
                base.append(domain)

    ecosystem = str(pin.ecosystem)
    if pin.source_kind in (
        UpstreamSourceKind.GITHUB,
        SourceKind.GITHUB.value,
    ) and ecosystem in (
        Ecosystem.VERIFIERS.value,
        Ecosystem.NEMO_GYM.value,
    ):
        _extend_unique(_HF_EGRESS_DOMAINS)

    if ecosystem in (Ecosystem.HARBOR.value, Ecosystem.VERIFIERS.value):
        _extend_unique(_OCI_REGISTRY_EGRESS_DOMAINS)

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


_SANDBOX_STAGE_AND_PACK_PY = (
    "from pathlib import Path; "
    "from fi.alk.envkit.hub import PushVisibility, _build_wheel_directly, _stage_package_for_push; "
    "from fi.alk.envkit.manifest import load_manifest; "
    "from fi.alk.envkit.package import pack; "
    "from fi.alk.envkit.files import select; "
    "src = Path('/tmp/alk-import'); "
    "staged = Path('/tmp/alk-staged'); "
    "out = Path('/tmp/alk-out'); "
    "manifest = load_manifest(src); "
    "_stage_package_for_push("
    "src, manifest, staged, "
    "wheelhouse=None, "
    "wheel_builder=lambda s, o: _build_wheel_directly(s, manifest, select(s, manifest), o), "
    "wheel_downloader=None, "
    "max_unpacked_bytes=None, "
    "visibility=PushVisibility.PUBLIC, "
    "allow_network=False"
    "); "
    "pack(staged, out, manifest=manifest, include_environment_archive=False)"
)


def build_sandbox_import_command(pin: EnvHubUpstreamPin) -> str:
    """Return the exact isolated sandbox command invoking ``alk env import``."""
    ref = pin_to_upstream_ref(pin)
    cli_ref = canonical_cli_ref(ref)
    return (
        "rm -rf /tmp/alk-import /tmp/alk-staged /tmp/alk-out && "
        "mkdir -p /tmp/alk-import /tmp/alk-staged /tmp/alk-out && "
        'PATH="/opt/alk-venv/bin:$PATH" '
        f"alk env import {shlex.quote(cli_ref)} "
        f"--ecosystem {shlex.quote(str(pin.ecosystem))} "
        "--dest /tmp/alk-import --json && "
        f"/opt/alk-venv/bin/python -c {shlex.quote(_SANDBOX_STAGE_AND_PACK_PY)}"
    )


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

    Confirms schema conformance, rejects Tier 3 (BYO), matches ``pin.revision``,
    ecosystem, source kind, repo, and subpath, and verifies that every digest in
    ``pin.oci_digests`` is present and equal in ``lock["oci_digests"]`` (normalizing
    mirrored repo keys when ``ENV_HUB_REGISTRY_MIRROR`` is set).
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

    if lock_doc.get("tier") == 3 or int(lock_doc["tier"]) == int(UpstreamStorageTier.BYO):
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

    mirror_prefix = _str_setting("ENV_HUB_REGISTRY_MIRROR", "")
    raw_actual_digests = lock_doc.get("oci_digests") or {}
    actual_by_normalized: dict[str, str] = {}
    for image, digest in sorted(raw_actual_digests.items()):
        if not isinstance(digest, str) or not OCI_DIGEST_RE.fullmatch(digest):
            raise UpstreamIndexError(
                UpstreamErrorCode.DIGEST_REQUIRED,
                f"{UPSTREAM_LOCK_FILENAME} has unpinned OCI digest for {image!r}: {digest!r}.",
                status_code=422,
            )
        norm_key = _normalize_oci_repo_key(str(image), mirror_prefix)
        existing = actual_by_normalized.get(norm_key)
        if existing is not None and existing != digest:
            raise UpstreamIndexError(
                UpstreamErrorCode.PIN_CONFLICT,
                f"{UPSTREAM_LOCK_FILENAME} has conflicting digests for OCI repo {norm_key!r}.",
                status_code=409,
            )
        actual_by_normalized[norm_key] = digest

    for expected_image, expected_digest in sorted((pin.oci_digests or {}).items()):
        norm_expected = _normalize_oci_repo_key(str(expected_image), mirror_prefix)
        actual_digest = actual_by_normalized.get(norm_expected)
        if actual_digest != str(expected_digest):
            raise UpstreamIndexError(
                UpstreamErrorCode.PIN_CONFLICT,
                f"{UPSTREAM_LOCK_FILENAME} oci_digests missing or mismatched digest for {expected_image!r}.",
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


def _run_e2b_import_sandbox(
    pin: EnvHubUpstreamPin,
    allowed_domains: tuple[str, ...],
) -> bytes:
    """Execute isolated ``alk env import`` inside an egress-restricted E2B sandbox."""
    import_cmd = build_sandbox_import_command(pin)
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
        req = SandboxCommandRequest(command=import_cmd, run_async=False)
        exec_result = sandbox.process.exec(
            req.command, timeout=DEFAULT_MATERIALIZE_TTL_SECONDS
        )
        if getattr(exec_result, "exit_code", 1) != 0:
            stderr_tail = str(
                getattr(exec_result, "stderr", "")
                or getattr(exec_result, "result", "")
            )[-500:]
            raise UpstreamIndexError(
                UpstreamErrorCode.NOT_CERTIFIABLE,
                f"Isolated upstream import sandbox failed (exit {exec_result.exit_code}): {stderr_tail}",
                status_code=422,
            )
        archive_bytes: bytes = sandbox.fs.download_file("/tmp/alk-out/package.tar.gz")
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

    def _assert_materializable(self, pin: EnvHubUpstreamPin) -> UpstreamRef:
        if int(pin.tier) == int(UpstreamStorageTier.BYO):
            raise UpstreamIndexError(
                UpstreamErrorCode.LICENSE_REFUSED,
                "Tier 3 (BYO) pins cannot be materialized on Future AGI servers; import locally with ALK.",
                status_code=409,
            )
        if pin.state == UpstreamPinState.TOMBSTONED or pin.tombstoned_at is not None:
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
                "use `alk env import` locally.",
                status_code=501,
            )
        return pin_to_upstream_ref(pin)

    def request(self, pin: EnvHubUpstreamPin) -> str:
        """Schedule deduped materialization for ``pin`` and return the workflow ID."""
        self._assert_materializable(pin)
        workflow_id = deterministic_workflow_id(pin)
        just_started = bool(getattr(pin, "_materialization_just_started", False))

        should_enqueue = False
        with transaction.atomic():
            locked = (
                EnvHubUpstreamPin.no_workspace_objects.select_for_update(of=("self",))
                .select_related("certifying_version")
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
            if (
                locked.state == UpstreamPinState.TOMBSTONED
                or locked.tombstoned_at is not None
            ):
                raise UpstreamIndexError(
                    UpstreamErrorCode.UPSTREAM_GONE,
                    locked.tombstone_reason or "Upstream pin has been tombstoned.",
                    status_code=410,
                )
            if locked.state == UpstreamPinState.SEALED:
                pin.state = locked.state
                return workflow_id

            if (
                locked.state == UpstreamPinState.CERTIFYING
                and not is_prepare_stale(locked)
            ):
                pin.state = locked.state
                return workflow_id

            if (
                locked.state == UpstreamPinState.MATERIALIZING
                and not is_prepare_stale(locked)
            ):
                # Only enqueue if state.request_materialization() just transitioned
                # this pin into MATERIALIZING on this invocation; concurrent callers
                # return the deterministic workflow ID without re-dispatching.
                pin.state = locked.state
                should_enqueue = just_started
            else:
                now = timezone.now()
                locked.state = UpstreamPinState.MATERIALIZING
                locked.materialize_attempts = int(locked.materialize_attempts or 0) + 1
                locked.last_used_at = now
                locked.prepare_started_at = now
                locked.last_error_code = ""
                locked.last_error_message = ""
                update_fields = [
                    "state",
                    "materialize_attempts",
                    "last_used_at",
                    "prepare_started_at",
                    "last_error_code",
                    "last_error_message",
                    "updated_at",
                ]
                if locked.certifying_version_id is not None:
                    locked.certifying_version = None
                    update_fields.append("certifying_version")
                locked.save(update_fields=update_fields)
                pin.state = locked.state
                pin.materialize_attempts = locked.materialize_attempts
                pin.last_used_at = locked.last_used_at
                pin.prepare_started_at = locked.prepare_started_at
                pin.last_error_code = ""
                pin.last_error_message = ""
                should_enqueue = True

        if should_enqueue:
            try:
                if self._workflow_starter is not None:
                    started = self._workflow_starter(pin, workflow_id)
                    return started or workflow_id
                return self._dispatch_live_workflow(pin, workflow_id)
            except Exception as exc:
                err_code, err_msg = sanitize_prepare_error(
                    exc,
                    default_code="DISPATCH_FAILED",
                    force_code="DISPATCH_FAILED",
                )
                EnvHubUpstreamPin.no_workspace_objects.filter(
                    id=pin.id,
                    state=UpstreamPinState.MATERIALIZING,
                ).update(
                    state=UpstreamPinState.FAILED,
                    last_error_code=err_code,
                    last_error_message=err_msg,
                    updated_at=timezone.now(),
                )
                pin.state = UpstreamPinState.FAILED
                pin.last_error_code = err_code
                pin.last_error_message = err_msg
                raise

        return workflow_id

    def _dispatch_live_workflow(
        self,
        pin: EnvHubUpstreamPin,
        workflow_id: str,
    ) -> str:
        """Dispatch the ``env_hub.upstream.materialize`` Temporal activity with dedupe policy."""
        from temporalio.common import WorkflowIDConflictPolicy

        from simulate.tasks.env_hub_upstream import materialize_upstream_pin
        from tfc.temporal.drop_in.runner import is_workflow_already_started

        try:
            materialize_upstream_pin.apply_async(
                args=(str(pin.id),),
                queue="tasks_s",
                task_id=workflow_id,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
        except Exception as exc:
            if not is_workflow_already_started(exc):
                raise UpstreamIndexError(
                    UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
                    f"Failed to dispatch materialization workflow {workflow_id}: {exc}",
                    status_code=503,
                ) from exc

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
        execute unchanged. On unhandled error, resets ``MATERIALIZING`` back to
        ``POINTER`` so the pin can be retried cleanly.
        """
        self._assert_materializable(pin)
        allowed_domains = materialization_egress_domains(pin)

        try:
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

            lock_doc = verify_upstream_lock(archive_bytes, pin)
            resolved_oci_digests = (
                dict(lock_doc["oci_digests"])
                if lock_doc.get("oci_digests") and not pin.oci_digests
                else None
            )

            if self._publisher is not None and self._actor_user is not None:
                upstream_publisher = self._publisher
                actor_user = self._actor_user
            else:
                upstream_publisher = ensure_upstream_publisher()
                actor_user = ensure_upstream_service_actor(upstream_publisher)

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

            if version.certification_status == EnvHubCertification.CERTIFIED.value:
                with transaction.atomic():
                    if resolved_oci_digests:
                        locked = (
                            EnvHubUpstreamPin.no_workspace_objects.select_for_update()
                            .filter(id=pin.id, deleted=False)
                            .first()
                        )
                        if locked is not None and not locked.oci_digests:
                            locked.oci_digests = resolved_oci_digests
                            locked.save(update_fields=["oci_digests", "updated_at"])
                            pin.oci_digests = dict(locked.oci_digests)
                    promote_sealed_version(pin, version)
                try:
                    from simulate.services.env_hub.importers.warm import (
                        warm_on_certification_success,
                    )

                    warm_on_certification_success(version)
                except Exception:
                    logger.warning(
                        "env_hub_upstream_sync_cert_warm_failed",
                        version_id=str(version.pk),
                        exc_info=True,
                    )
            else:
                with transaction.atomic():
                    locked = (
                        EnvHubUpstreamPin.no_workspace_objects.select_for_update()
                        .filter(id=pin.id, deleted=False)
                        .first()
                    )
                    if locked is not None:
                        locked.state = UpstreamPinState.CERTIFYING
                        locked.certifying_version = version
                        locked.last_used_at = timezone.now()
                        update_fields = [
                            "state",
                            "certifying_version",
                            "last_used_at",
                            "updated_at",
                        ]
                        if resolved_oci_digests and not locked.oci_digests:
                            locked.oci_digests = resolved_oci_digests
                            update_fields.append("oci_digests")
                        locked.save(update_fields=update_fields)
                        pin.state = locked.state
                        pin.certifying_version = locked.certifying_version
                        pin.last_used_at = locked.last_used_at
                        if "oci_digests" in update_fields:
                            pin.oci_digests = dict(locked.oci_digests)

            return version
        except Exception as exc:
            err_code, err_msg = sanitize_prepare_error(
                exc,
                default_code="MATERIALIZATION_FAILED",
            )
            EnvHubUpstreamPin.no_workspace_objects.filter(
                id=pin.id,
                state=UpstreamPinState.MATERIALIZING,
            ).update(
                state=UpstreamPinState.FAILED,
                last_error_code=err_code,
                last_error_message=err_msg,
                updated_at=timezone.now(),
            )
            if pin.state == UpstreamPinState.MATERIALIZING:
                pin.state = UpstreamPinState.FAILED
                pin.last_error_code = err_code
                pin.last_error_message = err_msg
            raise


@dataclass(frozen=True, slots=True)
class PrepareResult:
    """Outcome returned by ``prepare_upstream_entry`` to the thin prepare API view."""

    http_status: int
    payload: dict[str, Any]
    error_code: str | None = None
    error_message: str | None = None
    error_extra: Mapping[str, Any] | None = None


def reconcile_certified_version(
    version: EnvHubVersion,
) -> EnvHubUpstreamPin | None:
    """Advance any CERTIFYING upstream pin linked to ``version`` on certification completion.

    - ``CERTIFIED`` -> ``promote_sealed_version`` (clears ``certifying_version``, yanks
      superseded pointer, sets ``SEALED``) followed by ``warm_on_certification_success``.
    - ``REJECTED`` -> clears ``certifying_version`` and marks ``state = REFUSED``
      (``tombstone_reason = "certification_rejected"``) so subsequent prepares fail fast
      instead of re-running an E2B sandbox import into ``VERSION_EXISTS`` on every call.
    """
    status = version.certification_status
    if status not in (
        EnvHubCertification.CERTIFIED.value,
        EnvHubCertification.REJECTED.value,
    ):
        return None

    with transaction.atomic():
        pin = (
            EnvHubUpstreamPin.no_workspace_objects.select_for_update(of=("self",))
            .select_related("pointer_version", "pointer_version__entry", "sealed_version")
            .filter(
                certifying_version_id=version.pk,
                state=UpstreamPinState.CERTIFYING,
                deleted=False,
            )
            .first()
        )
        if pin is None:
            return None

        if status == EnvHubCertification.CERTIFIED.value:
            promoted = promote_sealed_version(pin, version)
        else:
            pin.certifying_version = None
            pin.state = UpstreamPinState.REFUSED
            if not pin.tombstone_reason:
                pin.tombstone_reason = "certification_rejected"
            pin.save(
                update_fields=[
                    "certifying_version",
                    "state",
                    "tombstone_reason",
                    "updated_at",
                ]
            )
            return pin

    try:
        from simulate.services.env_hub.importers.warm import (
            warm_on_certification_success,
        )

        warm_on_certification_success(version)
    except Exception:
        logger.warning(
            "env_hub_upstream_post_cert_warm_failed",
            version_id=str(version.pk),
            exc_info=True,
        )
    return promoted


def reconcile_certified_version_by_id(version_id: Any) -> EnvHubUpstreamPin | None:
    """Load ``EnvHubVersion`` by PK and run ``reconcile_certified_version`` safely."""
    version = (
        EnvHubVersion.no_workspace_objects.select_related("entry", "entry__publisher")
        .filter(pk=version_id, deleted=False)
        .first()
    )
    if version is None:
        return None
    return reconcile_certified_version(version)


def _byo_hint_for_pin(pin: EnvHubUpstreamPin) -> dict[str, str]:
    try:
        ref = pin_to_upstream_ref(pin)
        cli_ref = canonical_cli_ref(ref)
        upstream_url = ref.upstream_url
    except UpstreamIndexError:
        cli_ref = f"{pin.repo}@{pin.revision}"
        upstream_url = ""
    return {
        "hint": f"Import locally with ALK: alk env import {cli_ref}",
        "cli_command": f"alk env import {cli_ref}",
        "upstream_url": upstream_url,
        "license_spdx": str(pin.upstream_license_spdx or ""),
    }


def prepare_upstream_entry(
    handle: str,
    name: str,
    *,
    requested_version: str | None = None,
    materializer: MaterializerPort | None = None,
) -> PrepareResult:
    """Resolve a public Hub entry + upstream pin and execute pull-through prepare semantics."""
    entry, version, failure_kind = resolve_public_prepare_target(
        handle,
        name,
        requested_version=requested_version,
    )
    if failure_kind == "gone":
        return PrepareResult(
            http_status=410,
            payload={},
            error_code=UpstreamErrorCode.UPSTREAM_GONE.value,
            error_message=f"Environment '@{handle}/{name}' has been removed.",
        )
    if failure_kind == "not_found" or entry is None or version is None:
        return PrepareResult(
            http_status=404,
            payload={},
            error_code="NOT_FOUND",
            error_message="Environment not found.",
        )

    pin = pin_for_prepare(entry, version, requested_version=requested_version)
    ref_str = f"@{handle}/{name}"

    if pin is None:
        if version.yanked_at is not None:
            return PrepareResult(
                http_status=410,
                payload={},
                error_code=UpstreamErrorCode.UPSTREAM_GONE.value,
                error_message=f"Environment '{ref_str}' version {version.version} has been yanked.",
            )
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
                    "started_at": None,
                    "error_code": "",
                    "error_message": "",
                    "stale": False,
                },
            )
        return PrepareResult(
            http_status=404,
            payload={},
            error_code="NOT_FOUND",
            error_message="Environment not found.",
        )

    # Reconcile CERTIFYING pin inline if its certifying_version already reached terminal state.
    if (
        pin.state == UpstreamPinState.CERTIFYING
        and pin.certifying_version_id is not None
    ):
        try:
            reconciled = reconcile_certified_version_by_id(pin.certifying_version_id)
            if reconciled is not None:
                pin.refresh_from_db()
        except Exception:
            logger.warning(
                "env_hub_upstream_prepare_reconcile_failed",
                pin_id=str(pin.id),
                version_id=str(pin.certifying_version_id),
                exc_info=True,
            )

    # Tombstoned pins or yanked/deleted sealed versions ALWAYS return 410 WITHOUT bumping last_used_at.
    if (
        pin.state == UpstreamPinState.TOMBSTONED
        or pin.tombstoned_at is not None
        or (
            pin.sealed_version is not None
            and (pin.sealed_version.yanked_at is not None or pin.sealed_version.deleted)
        )
        or (
            version.yanked_at is not None
            and (pin.sealed_version_id is None or pin.sealed_version_id == version.pk)
        )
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
        if pin.tombstone_reason == "certification_rejected":
            return PrepareResult(
                http_status=422,
                payload={},
                error_code=UpstreamErrorCode.NOT_CERTIFIABLE.value,
                error_message=(
                    f"Upstream environment '{ref_str}' failed certification and cannot be sealed."
                ),
                error_extra={"pin_id": str(pin.id)},
            )
        return PrepareResult(
            http_status=409,
            payload={},
            error_code=UpstreamErrorCode.LICENSE_REFUSED.value,
            error_message=f"Upstream environment '{ref_str}' was refused by policy.",
            error_extra={"pin_id": str(pin.id)},
        )

    try:
        updated_pin, workflow_id = request_materialization(
            pin, materializer=materializer
        )
    except UpstreamIndexError as exc:
        return PrepareResult(
            http_status=exc.status_code,
            payload={},
            error_code=exc.code.value,
            error_message=exc.message,
            error_extra={"pin_id": str(pin.id)},
        )

    if (
        updated_pin.state == UpstreamPinState.SEALED
        and updated_pin.sealed_version is not None
        and not updated_pin.sealed_version.deleted
        and updated_pin.sealed_version.yanked_at is None
    ):
        sealed = updated_pin.sealed_version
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
                "pin_id": str(updated_pin.id),
                "started_at": (
                    updated_pin.prepare_started_at.isoformat()
                    if updated_pin.prepare_started_at is not None
                    else None
                ),
                "error_code": "",
                "error_message": "",
                "stale": False,
            },
        )

    active_status = (
        str(updated_pin.state)
        if str(updated_pin.state) in _PREPARE_ACTIVE_STATUSES
        else UpstreamPinState.MATERIALIZING.value
    )
    started_dt = updated_pin.prepare_started_at or updated_pin.updated_at
    return PrepareResult(
        http_status=202,
        payload={
            "status": active_status,
            "ref": ref_str,
            "handle": handle,
            "name": name,
            "version": version.version,
            "workflow_id": workflow_id or deterministic_workflow_id(updated_pin),
            "poll_after_seconds": DEFAULT_POLL_AFTER_SECONDS,
            "pin_id": str(updated_pin.id),
            "started_at": started_dt.isoformat() if started_dt is not None else None,
            "error_code": str(updated_pin.last_error_code or ""),
            "error_message": str(updated_pin.last_error_message or ""),
            "stale": is_prepare_stale(updated_pin),
        },
    )


def get_upstream_prepare_status(
    handle: str,
    name: str,
    *,
    requested_version: str | None = None,
) -> PrepareResult:
    """Read-only prepare status lookup for an upstream Hub entry.

    NEVER mutates DB rows (`last_used_at`, `materialize_attempts`, etc.) and NEVER
    dispatches a materialization workflow.
    """
    entry, version, failure_kind = resolve_public_prepare_target(
        handle,
        name,
        requested_version=requested_version,
    )
    if failure_kind == "gone":
        return PrepareResult(
            http_status=410,
            payload={},
            error_code=UpstreamErrorCode.UPSTREAM_GONE.value,
            error_message=f"Environment '@{handle}/{name}' has been removed.",
        )
    if failure_kind == "not_found" or entry is None or version is None:
        return PrepareResult(
            http_status=404,
            payload={},
            error_code="NOT_FOUND",
            error_message="Environment not found.",
        )

    pin = pin_for_prepare(entry, version, requested_version=requested_version)
    ref_str = f"@{handle}/{name}"

    if pin is None:
        if version.yanked_at is not None:
            return PrepareResult(
                http_status=410,
                payload={},
                error_code=UpstreamErrorCode.UPSTREAM_GONE.value,
                error_message=f"Environment '{ref_str}' version {version.version} has been yanked.",
            )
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
                    "workflow_id": None,
                    "poll_after_seconds": None,
                    "started_at": None,
                    "error_code": "",
                    "error_message": "",
                    "stale": False,
                },
            )
        return PrepareResult(
            http_status=404,
            payload={},
            error_code="NOT_FOUND",
            error_message="Environment not found.",
        )

    stale = is_prepare_stale(pin)
    is_tombstoned = bool(
        pin.state == UpstreamPinState.TOMBSTONED
        or pin.tombstoned_at is not None
        or (
            pin.sealed_version is not None
            and (pin.sealed_version.yanked_at is not None or pin.sealed_version.deleted)
        )
        or (
            version.yanked_at is not None
            and (pin.sealed_version_id is None or pin.sealed_version_id == version.pk)
        )
    )
    resolved_status = (
        UpstreamPinState.TOMBSTONED.value if is_tombstoned else str(pin.state)
    )
    started_dt = (
        pin.prepare_started_at
        if pin.prepare_started_at is not None
        else (
            pin.updated_at
            if resolved_status in _PREPARE_ACTIVE_STATUSES
            else None
        )
    )
    error_code = str(pin.last_error_code or "")
    error_message = str(pin.last_error_message or "")
    if is_tombstoned and not error_code:
        error_code = UpstreamErrorCode.UPSTREAM_GONE.value
    if is_tombstoned and not error_message:
        error_message = pin.tombstone_reason or ""

    payload: dict[str, Any] = {
        "status": resolved_status,
        "ref": ref_str,
        "handle": handle,
        "name": name,
        "version": version.version,
        "workflow_id": deterministic_workflow_id(pin),
        "poll_after_seconds": (
            DEFAULT_POLL_AFTER_SECONDS
            if resolved_status in _PREPARE_ACTIVE_STATUSES and not stale
            else None
        ),
        "pin_id": str(pin.id),
        "started_at": started_dt.isoformat() if started_dt is not None else None,
        "error_code": error_code,
        "error_message": error_message,
        "stale": stale if resolved_status in _PREPARE_ACTIVE_STATUSES else False,
    }

    if (
        resolved_status == UpstreamPinState.SEALED.value
        and pin.sealed_version is not None
        and not pin.sealed_version.deleted
        and pin.sealed_version.yanked_at is None
    ):
        sealed = pin.sealed_version
        payload.update(
            {
                "version": sealed.version,
                "package_digest": sealed.package_digest or "",
                "environment_digest": sealed.environment_digest or "",
                "suite_digest": sealed.suite_digest or "",
            }
        )

    return PrepareResult(http_status=200, payload=payload)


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
    "build_sandbox_import_command",
    "canonical_cli_ref",
    "deterministic_workflow_id",
    "ensure_upstream_publisher",
    "ensure_upstream_service_actor",
    "get_default_materializer",
    "get_upstream_prepare_status",
    "is_prepare_stale",
    "materialization_available",
    "materialization_egress_domains",
    "pin_to_upstream_ref",
    "prepare_upstream_entry",
    "public_api_enabled",
    "upstream_import_enabled",
    "upstream_prepare_stale_seconds",
    "verify_upstream_lock",
]
