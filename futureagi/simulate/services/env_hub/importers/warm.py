"""Optional E2B template/cache warming and cold hot-cache eviction for Env Hub upstream pins.

Defaults to pure Platform private S3 storage + fetch on demand into E2B:
- ``ENV_HUB_UPSTREAM_WARM_TOP_N`` defaults to ``0`` (ZERO E2B template bloat and
  ZERO eager E2B cache warming unless explicitly opted in with a positive limit).
- When opted in (``ENV_HUB_UPSTREAM_WARM_TOP_N > 0``), warms the top-N sealed
  upstream pins strictly from OUR sealed bytes in private object storage with
  ZERO upstream network egress (``allowed_domains=()``, ``unrestricted_egress=False``).
- Evicts cold Tier 2 hot cache entries without ever modifying or deleting sealed
  bytes in object storage.
"""

from __future__ import annotations

import hashlib
import os
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

import structlog
from django.conf import settings as django_settings
from django.db.models import Count

from omega_hub.models import AuditEvent
from simulate.models.env_hub import EnvHubCertification, EnvHubVersion
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub import EnvHubAuditAction, EnvHubAuditTarget
from simulate.services.env_hub.importers.contracts import (
    UpstreamErrorCode,
    UpstreamIndexError,
)
from simulate.services.harness_storage import read_private
from simulate.services.hosted_sandbox import (
    SandboxLaunchSpec,
    SandboxProviderError,
    get_sandbox_provider,
)
from tfc.utils.private_storage import stat_private_object

logger = structlog.get_logger(__name__)

DEFAULT_WARM_TOP_N = 0
DEFAULT_WARM_SANDBOX_TTL_SECONDS = 300
DEFAULT_WARM_MEMORY_MB = 1024
DEFAULT_WARM_DISK_GB = 5
WARM_CACHE_PREFIX = "env-hub-warm:"

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)

StorageChecker = Callable[[str], bool]
BytesLoader = Callable[[str], bytes]


class WarmStatus(StrEnum):
    WARMED = "warmed"
    ALREADY_WARM = "already_warm"
    PLANNED = "planned"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class WarmResult:
    """Result of warming (or planning to warm) one sealed upstream pin."""

    pin_id: str
    cache_key: str
    status: WarmStatus
    object_keys: tuple[str, ...]
    snapshot_id: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pin_id": self.pin_id,
            "cache_key": self.cache_key,
            "status": self.status.value,
            "object_keys": list(self.object_keys),
            "snapshot_id": self.snapshot_id,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class WarmFailure:
    """Structured failure recorded during batch warm reconciliation."""

    pin_id: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "pin_id": self.pin_id,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class WarmSummary:
    """Outcome summary of ``reconcile_tier1_warm_cache()``."""

    top_n: int
    dry_run: bool
    warmed: tuple[WarmResult, ...] = field(default_factory=tuple)
    skipped: tuple[WarmResult, ...] = field(default_factory=tuple)
    evicted: tuple[str, ...] = field(default_factory=tuple)
    failed: tuple[WarmFailure, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "top_n": self.top_n,
            "dry_run": self.dry_run,
            "warmed": [item.to_dict() for item in self.warmed],
            "skipped": [item.to_dict() for item in self.skipped],
            "evicted": list(self.evicted),
            "failed": [item.to_dict() for item in self.failed],
        }


class WarmCacheBackend(Protocol):
    """Abstraction over E2B template/snapshot hot cache (faked cleanly in unit tests)."""

    def has_entry(self, cache_key: str) -> bool: ...

    def warm(
        self,
        pin: EnvHubUpstreamPin,
        cache_key: str,
        object_keys: tuple[str, ...],
        *,
        bytes_loader: BytesLoader,
    ) -> tuple[WarmStatus, str | None]: ...

    def evict(self, cache_key: str) -> bool: ...


def warm_top_n_limit() -> int:
    """Read ``ENV_HUB_UPSTREAM_WARM_TOP_N`` from Django settings or env (default 0).

    ``0`` disables eager E2B warming (pure Platform S3 storage + fetch on demand).
    """
    raw: Any = None
    if django_settings.configured and hasattr(
        django_settings, "ENV_HUB_UPSTREAM_WARM_TOP_N"
    ):
        raw = getattr(django_settings, "ENV_HUB_UPSTREAM_WARM_TOP_N")
    else:
        raw = os.environ.get("ENV_HUB_UPSTREAM_WARM_TOP_N")

    if raw is None or isinstance(raw, bool) or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_WARM_TOP_N
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_WARM_TOP_N
    return parsed if parsed >= 0 else DEFAULT_WARM_TOP_N


def warm_cache_key(pin: EnvHubUpstreamPin) -> str:
    """Compute the deterministic hot-cache/snapshot key for a sealed upstream pin."""
    sealed = pin.sealed_version if pin.sealed_version_id is not None else None
    content_id = (
        (sealed.package_digest if sealed is not None else "")
        or (sealed.environment_digest if sealed is not None else "")
        or str(pin.revision)
    )
    digest = hashlib.sha256(
        f"{pin.ecosystem}|{pin.repo}|{pin.subpath}|{pin.revision}|{content_id}".encode(
            "utf-8"
        )
    ).hexdigest()[:32]
    return f"{WARM_CACHE_PREFIX}{digest}"


def _default_storage_exists(object_key: str) -> bool:
    try:
        stat_private_object(object_key)
        return True
    except Exception:  # noqa: BLE001 - S3Error / missing key translates to False
        return False


def _sealed_object_keys(version: EnvHubVersion) -> tuple[str, ...]:
    keys: list[str] = []
    if version.object_key:
        keys.append(version.object_key)
    env_rel = (
        version.environment_release
        if version.environment_release_id is not None
        else None
    )
    if env_rel is not None and not env_rel.deleted and env_rel.object_key:
        if env_rel.object_key not in keys:
            keys.append(env_rel.object_key)
    suite_rel = (
        version.suite_release if version.suite_release_id is not None else None
    )
    if suite_rel is not None and not suite_rel.deleted and suite_rel.object_key:
        if suite_rel.object_key not in keys:
            keys.append(suite_rel.object_key)
    return tuple(keys)


class _E2BWarmCacheBackend:
    """Live E2B snapshot warm cache backed strictly by our sealed private-storage bytes."""

    def has_entry(self, cache_key: str) -> bool:
        try:
            provider = get_sandbox_provider()
            snapshots = provider.list_snapshots(name=cache_key, limit=1)
        except SandboxProviderError:
            return False
        return bool(snapshots)

    def warm(
        self,
        pin: EnvHubUpstreamPin,
        cache_key: str,
        object_keys: tuple[str, ...],
        *,
        bytes_loader: BytesLoader,
    ) -> tuple[WarmStatus, str | None]:
        try:
            provider = get_sandbox_provider()
        except SandboxProviderError as exc:
            raise UpstreamIndexError(
                UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
                f"Sandbox provider unavailable for warming: {exc}",
                status_code=503,
            ) from exc

        try:
            existing = provider.list_snapshots(name=cache_key, limit=1)
        except SandboxProviderError:
            existing = []
        if existing:
            return WarmStatus.ALREADY_WARM, existing[0].id

        # Zero upstream network access: sealed bytes come exclusively from our object storage.
        spec = SandboxLaunchSpec(
            cpu_units=1,
            memory_mb=DEFAULT_WARM_MEMORY_MB,
            disk_gb=DEFAULT_WARM_DISK_GB,
            ttl_seconds=DEFAULT_WARM_SANDBOX_TTL_SECONDS,
            os_user="user",
            labels={
                "purpose": "env_hub_upstream_warm",
                "cache_key": cache_key,
                "pin_id": str(pin.id),
            },
            allowed_domains=(),
            allowed_cidrs=(),
            unrestricted_egress=False,
        )
        sandbox = provider.create(spec, timeout=DEFAULT_WARM_SANDBOX_TTL_SECONDS)
        try:
            for index, key in enumerate(object_keys):
                archive_bytes = bytes_loader(key)
                remote_archive = f"/work/warm-{index}.tar.gz"
                remote_dir = f"/work/warm/{index}"
                sandbox.fs.upload_file(archive_bytes, remote_archive)
                exec_res = sandbox.process.exec(
                    f"mkdir -p {shlex.quote(remote_dir)} && "
                    f"tar -xzf {shlex.quote(remote_archive)} -C {shlex.quote(remote_dir)} && "
                    f"rm -f {shlex.quote(remote_archive)}",
                    timeout=120,
                )
                if getattr(exec_res, "exit_code", 1) != 0:
                    raise UpstreamIndexError(
                        UpstreamErrorCode.FETCH_DENIED,
                        f"Failed to stage sealed archive {key!r} inside warm sandbox.",
                        status_code=500,
                    )
            snapshot = provider.create_snapshot(
                sandbox,
                name=cache_key,
                mode="filesystem",
            )
            return WarmStatus.WARMED, snapshot.id
        except UpstreamIndexError:
            raise
        except SandboxProviderError as exc:
            raise UpstreamIndexError(
                UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
                f"Failed to warm E2B snapshot for {cache_key}: {exc}",
                status_code=502,
            ) from exc
        finally:
            try:
                provider.delete(sandbox, timeout=60, wait=False)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.warning(
                    "env_hub_warm_sandbox_cleanup_failed",
                    pin_id=str(pin.id),
                    cache_key=cache_key,
                    exc_info=True,
                )

    def evict(self, cache_key: str) -> bool:
        try:
            provider = get_sandbox_provider()
            snapshots = provider.list_snapshots(name=cache_key)
        except SandboxProviderError:
            return False
        evicted_any = False
        for snapshot in snapshots:
            if provider.delete_snapshot(snapshot.id):
                evicted_any = True
        return evicted_any


def _default_cache_backend() -> WarmCacheBackend:
    return _E2BWarmCacheBackend()


def warm_pin(
    pin: EnvHubUpstreamPin,
    *,
    dry_run: bool = False,
    storage_checker: StorageChecker | None = None,
    bytes_loader: BytesLoader | None = None,
    cache_backend: WarmCacheBackend | None = None,
) -> WarmResult:
    """Warm E2B template/runner cache for one sealed upstream pin from OUR sealed bytes.

    Refuses Tier 3 (BYO) pins and unsealed/uncertified pins. Never makes
    upstream network calls.
    """
    if int(pin.tier) == int(UpstreamStorageTier.BYO):
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            "Tier 3 (BYO) pins cannot be warmed on Future AGI servers.",
            status_code=409,
        )

    if pin.state != UpstreamPinState.SEALED:
        raise UpstreamIndexError(
            UpstreamErrorCode.NOT_CERTIFIABLE,
            f"Cannot warm upstream pin {pin.id} in state {pin.state!r}; pin must be sealed.",
            status_code=409,
        )

    sealed = pin.sealed_version if pin.sealed_version_id is not None else None
    if sealed is None or sealed.deleted:
        raise UpstreamIndexError(
            UpstreamErrorCode.NOT_CERTIFIABLE,
            f"Upstream pin {pin.id} has no active sealed version.",
            status_code=409,
        )

    if sealed.certification_status != EnvHubCertification.CERTIFIED.value:
        raise UpstreamIndexError(
            UpstreamErrorCode.NOT_CERTIFIABLE,
            f"Sealed version {sealed.id} is not certified ({sealed.certification_status!r}).",
            status_code=409,
        )

    object_keys = _sealed_object_keys(sealed)
    if not object_keys:
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"Sealed version {sealed.id} has no object storage key to warm from.",
            status_code=422,
        )

    checker = storage_checker if storage_checker is not None else _default_storage_exists
    for key in object_keys:
        if not checker(key):
            raise UpstreamIndexError(
                UpstreamErrorCode.FETCH_DENIED,
                f"Sealed release object {key!r} is missing from private object storage.",
                status_code=422,
            )

    cache_key = warm_cache_key(pin)
    if dry_run:
        return WarmResult(
            pin_id=str(pin.id),
            cache_key=cache_key,
            status=WarmStatus.PLANNED,
            object_keys=object_keys,
            detail="Dry run: verified sealed storage bytes; warming skipped.",
        )

    backend = cache_backend if cache_backend is not None else _default_cache_backend()
    loader = bytes_loader if bytes_loader is not None else read_private
    warm_status, snapshot_id = backend.warm(
        pin,
        cache_key,
        object_keys,
        bytes_loader=loader,
    )
    return WarmResult(
        pin_id=str(pin.id),
        cache_key=cache_key,
        status=warm_status,
        object_keys=object_keys,
        snapshot_id=snapshot_id,
    )


def evict_hot_cache_entry(
    pin: EnvHubUpstreamPin,
    *,
    cache_backend: WarmCacheBackend | None = None,
) -> bool:
    """Evict a cold Tier 2 hot cache entry WITHOUT touching sealed bytes in object storage."""
    cache_key = warm_cache_key(pin)
    backend = cache_backend if cache_backend is not None else _default_cache_backend()
    evicted = bool(backend.evict(cache_key))
    if evicted:
        logger.info(
            "env_hub_upstream_hot_cache_evicted",
            pin_id=str(pin.id),
            cache_key=cache_key,
        )
    return evicted


def _pull_counts_by_version_id(
    pins: Sequence[EnvHubUpstreamPin],
) -> dict[str, int]:
    version_ids = [
        str(pin.sealed_version_id)
        for pin in pins
        if pin.sealed_version_id is not None
    ]
    if not version_ids:
        return {}
    rows = (
        AuditEvent.objects.filter(
            action=EnvHubAuditAction.VERSION_PULLED.value,
            target_type=EnvHubAuditTarget.VERSION.value,
            target_id__in=version_ids,
        )
        .values("target_id")
        .annotate(pull_count=Count("id"))
    )
    return {str(row["target_id"]): int(row["pull_count"]) for row in rows}


def _normalize_dt(value: datetime | None) -> datetime:
    if value is None:
        return _EPOCH_UTC
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _rank_sealed_pins(
    pins: Sequence[EnvHubUpstreamPin],
    pull_counts: dict[str, int],
) -> list[EnvHubUpstreamPin]:
    """Order sealed pins deterministically: featured/Tier 1, pull count, recent use."""
    return sorted(
        pins,
        key=lambda pin: (
            0 if pin.featured else 1,
            0 if int(pin.tier) == int(UpstreamStorageTier.FEATURED) else 1,
            -pull_counts.get(str(pin.sealed_version_id), 0),
            -_normalize_dt(pin.last_used_at).timestamp(),
            -_normalize_dt(pin.created_at).timestamp(),
            str(pin.id),
        ),
    )


def _eligible_sealed_pins() -> list[EnvHubUpstreamPin]:
    return list(
        EnvHubUpstreamPin.no_workspace_objects.select_related(
            "sealed_version",
            "sealed_version__environment_release",
            "sealed_version__suite_release",
        ).filter(
            deleted=False,
            tier__in=(
                UpstreamStorageTier.FEATURED.value,
                UpstreamStorageTier.LONG_TAIL.value,
            ),
            state=UpstreamPinState.SEALED.value,
            sealed_version__isnull=False,
            sealed_version__deleted=False,
            sealed_version__certification_status=EnvHubCertification.CERTIFIED.value,
        )
    )


def reconcile_tier1_warm_cache(
    top_n: int | None = None,
    dry_run: bool = False,
    *,
    storage_checker: StorageChecker | None = None,
    bytes_loader: BytesLoader | None = None,
    cache_backend: WarmCacheBackend | None = None,
) -> WarmSummary:
    """Reconcile the E2B warm cache: warm top-N sealed pins and evict cold Tier 2 cache entries.

    When effective ``top_n == 0`` (the default), returns an empty ``WarmSummary(top_n=0, ...)``
    immediately without touching E2B (pure Platform S3 storage + fetch on demand).
    """
    effective_top_n = warm_top_n_limit() if top_n is None else top_n
    if effective_top_n < 0:
        raise UpstreamIndexError(
            UpstreamErrorCode.GUARD_TRIPPED,
            f"top_n must be >= 0, got {effective_top_n!r}.",
            status_code=400,
        )
    if effective_top_n == 0:
        return WarmSummary(top_n=0, dry_run=dry_run)

    backend = cache_backend if cache_backend is not None else _default_cache_backend()
    candidates = _eligible_sealed_pins()
    pull_counts = _pull_counts_by_version_id(candidates)
    ranked = _rank_sealed_pins(candidates, pull_counts)

    to_warm = ranked[:effective_top_n]
    cold_tail = ranked[effective_top_n:]

    warmed: list[WarmResult] = []
    skipped: list[WarmResult] = []
    evicted: list[str] = []
    failed: list[WarmFailure] = []

    for pin in to_warm:
        try:
            result = warm_pin(
                pin,
                dry_run=dry_run,
                storage_checker=storage_checker,
                bytes_loader=bytes_loader,
                cache_backend=backend,
            )
            if result.status in (WarmStatus.ALREADY_WARM, WarmStatus.SKIPPED):
                skipped.append(result)
            else:
                warmed.append(result)
        except UpstreamIndexError as exc:
            failed.append(
                WarmFailure(
                    pin_id=str(pin.id),
                    code=exc.code.value,
                    message=exc.message,
                )
            )

    for pin in cold_tail:
        if int(pin.tier) != int(UpstreamStorageTier.LONG_TAIL):
            continue
        cache_key = warm_cache_key(pin)
        if dry_run:
            if backend.has_entry(cache_key):
                evicted.append(str(pin.id))
        else:
            if evict_hot_cache_entry(pin, cache_backend=backend):
                evicted.append(str(pin.id))

    return WarmSummary(
        top_n=effective_top_n,
        dry_run=dry_run,
        warmed=tuple(warmed),
        skipped=tuple(skipped),
        evicted=tuple(evicted),
        failed=tuple(failed),
    )


def warm_on_certification_success(
    version: EnvHubVersion,
    *,
    top_n: int | None = None,
    storage_checker: StorageChecker | None = None,
    bytes_loader: BytesLoader | None = None,
    cache_backend: WarmCacheBackend | None = None,
) -> WarmResult | None:
    """Eagerly warm a newly certified upstream pin when warming is enabled (``top_n > 0``).

    When effective ``top_n <= 0`` (the default ``ENV_HUB_UPSTREAM_WARM_TOP_N = 0``),
    returns ``None`` immediately with zero E2B warming.
    """
    effective_top_n = warm_top_n_limit() if top_n is None else top_n
    if effective_top_n <= 0:
        return None

    if version.certification_status != EnvHubCertification.CERTIFIED.value:
        return None

    pin = (
        EnvHubUpstreamPin.no_workspace_objects.select_related(
            "sealed_version",
            "sealed_version__environment_release",
            "sealed_version__suite_release",
        )
        .filter(sealed_version=version, deleted=False)
        .first()
    )
    if pin is None or int(pin.tier) == int(UpstreamStorageTier.BYO):
        return None

    if pin.state != UpstreamPinState.SEALED:
        pin.state = UpstreamPinState.SEALED
        pin.save(update_fields=["state", "updated_at"])

    if not (pin.featured or int(pin.tier) == int(UpstreamStorageTier.FEATURED)):
        candidates = _eligible_sealed_pins()
        pull_counts = _pull_counts_by_version_id(candidates)
        ranked_ids = [
            item.id for item in _rank_sealed_pins(candidates, pull_counts)[:effective_top_n]
        ]
        if pin.id not in ranked_ids:
            return None

    return warm_pin(
        pin,
        storage_checker=storage_checker,
        bytes_loader=bytes_loader,
        cache_backend=cache_backend,
    )


__all__ = [
    "DEFAULT_WARM_TOP_N",
    "WARM_CACHE_PREFIX",
    "WarmCacheBackend",
    "WarmFailure",
    "WarmResult",
    "WarmStatus",
    "WarmSummary",
    "evict_hot_cache_entry",
    "reconcile_tier1_warm_cache",
    "warm_cache_key",
    "warm_on_certification_success",
    "warm_pin",
    "warm_top_n_limit",
]
