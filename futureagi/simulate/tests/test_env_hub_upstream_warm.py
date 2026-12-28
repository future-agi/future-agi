"""Tests for Decision 5 eager E2B warm cache, top-N reconciliation, and cold Tier 2 eviction."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models.organization import Organization
from omega_hub.models import AuditEvent, Publisher
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntry,
    EnvHubPackaging,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub import EnvHubAuditAction, EnvHubAuditTarget
from simulate.services.env_hub.importers.contracts import (
    UpstreamErrorCode,
    UpstreamIndexError,
)
from simulate.services.env_hub.importers.warm import (
    DEFAULT_WARM_TOP_N,
    WarmStatus,
    evict_hot_cache_entry,
    reconcile_tier1_warm_cache,
    warm_cache_key,
    warm_on_certification_success,
    warm_pin,
    warm_top_n_limit,
)

pytestmark = pytest.mark.django_db


class _InMemoryWarmBackend:
    """Deterministic in-memory E2B warm cache backend with zero network calls."""

    def __init__(self) -> None:
        self.snapshots: dict[str, str] = {}
        self.warm_calls: list[tuple[str, tuple[str, ...]]] = []
        self.evict_calls: list[str] = []

    def has_entry(self, cache_key: str) -> bool:
        return cache_key in self.snapshots

    def warm(
        self,
        pin: EnvHubUpstreamPin,
        cache_key: str,
        object_keys: tuple[str, ...],
        *,
        bytes_loader: Any,
    ) -> tuple[WarmStatus, str | None]:
        if cache_key in self.snapshots:
            return WarmStatus.ALREADY_WARM, self.snapshots[cache_key]
        for key in object_keys:
            data = bytes_loader(key)
            assert isinstance(data, bytes) and len(data) > 0
        snap_id = f"snap-{len(self.snapshots) + 1}"
        self.snapshots[cache_key] = snap_id
        self.warm_calls.append((cache_key, object_keys))
        return WarmStatus.WARMED, snap_id

    def evict(self, cache_key: str) -> bool:
        self.evict_calls.append(cache_key)
        return self.snapshots.pop(cache_key, None) is not None


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_publisher() -> Publisher:
    org, _ = Organization.objects.get_or_create(name="Warm Test Org")
    pub, _ = Publisher.objects.get_or_create(
        handle="upstream",
        defaults={
            "kind": Publisher.Kind.ORGANIZATION,
            "owner_org": org,
            "display_name": "Upstream Mirrors",
            "tier": Publisher.Tier.VERIFIED,
        },
    )
    return pub


def _make_sealed_pin(
    idx: int,
    *,
    tier: UpstreamStorageTier = UpstreamStorageTier.FEATURED,
    state: UpstreamPinState = UpstreamPinState.SEALED,
    featured: bool = False,
    certified: bool = True,
    object_key: str | None = None,
    last_used_at: Any = None,
) -> EnvHubUpstreamPin:
    pub = _make_publisher()
    now = timezone.now()
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name=f"warm-env-{idx:03d}",
        visibility=EnvHubVisibility.PUBLIC,
        title=f"Warm Env {idx}",
        summary="Test environment",
    )
    resolved_key = (
        object_key
        if object_key is not None
        else f"harness-releases/env-hub/warm-{idx:03d}.tar.gz"
    )
    version = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key="000001.000000.000000",
        package_digest=_digest(f"pkg-{idx}") if resolved_key else "",
        environment_digest=_digest(f"env-{idx}") if certified else "",
        suite_digest=_digest(f"suite-{idx}") if certified else "",
        object_key=resolved_key,
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=(
            EnvHubCertification.CERTIFIED
            if certified
            else EnvHubCertification.PENDING
        ),
        certified_at=now if certified else None,
        published_at=now if certified else None,
    )
    sha = f"{idx:040x}"
    return EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=f"FineEnvs/warm-{idx:03d}",
        revision=sha,
        tier=tier,
        state=state,
        featured=featured,
        sealed_version=version if tier != UpstreamStorageTier.BYO else None,
        last_used_at=last_used_at,
        upstream_license_spdx="Apache-2.0",
    )


def test_warm_top_n_limit_defaults_and_override() -> None:
    assert DEFAULT_WARM_TOP_N == 0
    assert warm_top_n_limit() == 0
    with override_settings(ENV_HUB_UPSTREAM_WARM_TOP_N=0):
        assert warm_top_n_limit() == 0
    with override_settings(ENV_HUB_UPSTREAM_WARM_TOP_N=-5):
        assert warm_top_n_limit() == 0
    with override_settings(ENV_HUB_UPSTREAM_WARM_TOP_N=10):
        assert warm_top_n_limit() == 10
    with override_settings(ENV_HUB_UPSTREAM_WARM_TOP_N="invalid"):
        assert warm_top_n_limit() == DEFAULT_WARM_TOP_N


def test_warm_disabled_by_default_zero_e2b_calls() -> None:
    featured_pin = _make_sealed_pin(40, tier=UpstreamStorageTier.FEATURED, featured=True)
    tier2_pin = _make_sealed_pin(41, tier=UpstreamStorageTier.LONG_TAIL, featured=False)
    assert featured_pin.sealed_version is not None
    assert tier2_pin.sealed_version is not None
    storage = {
        featured_pin.sealed_version.object_key: b"sealed-featured",
        tier2_pin.sealed_version.object_key: b"sealed-tier2",
    }
    backend = _InMemoryWarmBackend()

    # Default ENV_HUB_UPSTREAM_WARM_TOP_N == 0 -> pure S3 storage, zero E2B warming.
    default_summary = reconcile_tier1_warm_cache(
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert default_summary.top_n == 0
    assert default_summary.warmed == ()
    assert default_summary.skipped == ()
    assert default_summary.evicted == ()
    assert default_summary.failed == ()
    assert backend.warm_calls == []
    assert backend.evict_calls == []

    cert_result = warm_on_certification_success(
        featured_pin.sealed_version,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert cert_result is None
    assert backend.warm_calls == []

    # Opting in via ENV_HUB_UPSTREAM_WARM_TOP_N=2 enables warming cleanly.
    with override_settings(ENV_HUB_UPSTREAM_WARM_TOP_N=2):
        opt_in_summary = reconcile_tier1_warm_cache(
            storage_checker=lambda k: k in storage,
            bytes_loader=lambda k: storage[k],
            cache_backend=backend,
        )
        assert opt_in_summary.top_n == 2
        assert {r.pin_id for r in opt_in_summary.warmed} == {
            str(featured_pin.id),
            str(tier2_pin.id),
        }
        assert len(backend.warm_calls) == 2


def test_warm_pin_refuses_tier3_and_unsealed_and_missing_storage() -> None:
    backend = _InMemoryWarmBackend()

    byo_pin = _make_sealed_pin(1, tier=UpstreamStorageTier.BYO, state=UpstreamPinState.POINTER)
    with pytest.raises(UpstreamIndexError) as byo_exc:
        warm_pin(byo_pin, cache_backend=backend)
    assert byo_exc.value.code is UpstreamErrorCode.LICENSE_REFUSED
    assert byo_exc.value.status_code == 409

    unsealed_pin = _make_sealed_pin(2, state=UpstreamPinState.CERTIFYING, certified=False)
    with pytest.raises(UpstreamIndexError) as unsealed_exc:
        warm_pin(unsealed_pin, cache_backend=backend)
    assert unsealed_exc.value.code is UpstreamErrorCode.NOT_CERTIFIABLE

    missing_storage_pin = _make_sealed_pin(3, state=UpstreamPinState.SEALED, certified=True)
    with pytest.raises(UpstreamIndexError) as missing_exc:
        warm_pin(
            missing_storage_pin,
            storage_checker=lambda _k: False,
            cache_backend=backend,
        )
    assert missing_exc.value.code is UpstreamErrorCode.FETCH_DENIED
    assert len(backend.warm_calls) == 0


def test_warm_pin_uses_sealed_bytes_and_is_idempotent() -> None:
    pin = _make_sealed_pin(10)
    assert pin.sealed_version is not None
    storage: dict[str, bytes] = {pin.sealed_version.object_key: b"sealed-archive-bytes"}
    backend = _InMemoryWarmBackend()

    first = warm_pin(
        pin,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert first.status is WarmStatus.WARMED
    assert first.snapshot_id == "snap-1"
    assert len(backend.warm_calls) == 1

    second = warm_pin(
        pin,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert second.status is WarmStatus.ALREADY_WARM
    assert second.snapshot_id == "snap-1"
    assert len(backend.warm_calls) == 1


def test_evict_hot_cache_entry_preserves_sealed_object_storage() -> None:
    pin = _make_sealed_pin(11, tier=UpstreamStorageTier.LONG_TAIL)
    assert pin.sealed_version is not None
    object_key = pin.sealed_version.object_key
    storage: dict[str, bytes] = {object_key: b"immutable-sealed-bytes"}
    backend = _InMemoryWarmBackend()

    warm_pin(
        pin,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert backend.has_entry(warm_cache_key(pin)) is True

    evicted = evict_hot_cache_entry(pin, cache_backend=backend)
    assert evicted is True
    assert backend.has_entry(warm_cache_key(pin)) is False
    # Sealed bytes in object storage remain completely untouched!
    assert storage[object_key] == b"immutable-sealed-bytes"
    assert evict_hot_cache_entry(pin, cache_backend=backend) is False


def test_reconcile_tier1_warm_cache_ranks_top_n_and_evicts_cold_tier2() -> None:
    now = timezone.now()
    featured_pin = _make_sealed_pin(
        20,
        tier=UpstreamStorageTier.FEATURED,
        featured=True,
        last_used_at=now - timedelta(days=5),
    )
    popular_t2 = _make_sealed_pin(
        21,
        tier=UpstreamStorageTier.LONG_TAIL,
        featured=False,
        last_used_at=now - timedelta(hours=2),
    )
    cold_t2 = _make_sealed_pin(
        22,
        tier=UpstreamStorageTier.LONG_TAIL,
        featured=False,
        last_used_at=now - timedelta(days=30),
    )
    # Give popular_t2 pull events so it beats cold_t2.
    assert popular_t2.sealed_version_id is not None
    for _ in range(3):
        AuditEvent.objects.create(
            actor_kind=AuditEvent.ActorKind.SYSTEM,
            action=EnvHubAuditAction.VERSION_PULLED.value,
            target_type=EnvHubAuditTarget.VERSION.value,
            target_id=str(popular_t2.sealed_version_id),
        )

    storage: dict[str, bytes] = {}
    for p in (featured_pin, popular_t2, cold_t2):
        assert p.sealed_version is not None
        storage[p.sealed_version.object_key] = f"bytes-{p.id}".encode("utf-8")

    backend = _InMemoryWarmBackend()
    # Pre-warm cold_t2 so nightly reconciliation should evict its hot cache entry.
    warm_pin(
        cold_t2,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )

    dry_summary = reconcile_tier1_warm_cache(
        top_n=2,
        dry_run=True,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert dry_summary.dry_run is True
    assert {r.pin_id for r in dry_summary.warmed} == {
        str(featured_pin.id),
        str(popular_t2.id),
    }
    assert dry_summary.evicted == (str(cold_t2.id),)
    # Dry run did NOT evict cold_t2 yet.
    assert backend.has_entry(warm_cache_key(cold_t2)) is True

    live_summary = reconcile_tier1_warm_cache(
        top_n=2,
        dry_run=False,
        storage_checker=lambda k: k in storage,
        bytes_loader=lambda k: storage[k],
        cache_backend=backend,
    )
    assert live_summary.dry_run is False
    assert {r.pin_id for r in live_summary.warmed} == {
        str(featured_pin.id),
        str(popular_t2.id),
    }
    assert live_summary.evicted == (str(cold_t2.id),)
    assert backend.has_entry(warm_cache_key(cold_t2)) is False
    # Sealed storage for cold_t2 is still intact.
    assert cold_t2.sealed_version is not None
    assert cold_t2.sealed_version.object_key in storage


def test_warm_on_certification_success_warms_featured_pin() -> None:
    pin = _make_sealed_pin(30, tier=UpstreamStorageTier.FEATURED, featured=True)
    assert pin.sealed_version is not None
    storage = {pin.sealed_version.object_key: b"sealed-featured"}
    backend = _InMemoryWarmBackend()

    # Disabled by default (top_n == 0)
    assert (
        warm_on_certification_success(
            pin.sealed_version,
            storage_checker=lambda k: k in storage,
            bytes_loader=lambda k: storage[k],
            cache_backend=backend,
        )
        is None
    )
    assert backend.has_entry(warm_cache_key(pin)) is False

    # Enabled when explicitly opted in via ENV_HUB_UPSTREAM_WARM_TOP_N > 0
    with override_settings(ENV_HUB_UPSTREAM_WARM_TOP_N=2):
        result = warm_on_certification_success(
            pin.sealed_version,
            storage_checker=lambda k: k in storage,
            bytes_loader=lambda k: storage[k],
            cache_backend=backend,
        )
    assert result is not None
    assert result.status is WarmStatus.WARMED
    assert backend.has_entry(warm_cache_key(pin)) is True
