"""Tests for upstream health checks, 10% blast-radius guard, tombstoning, and eviction."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVersion,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinHealth,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub_upstream import pin_for_ref
from simulate.services.env_hub.importers.catalog_sync import (
    promote_sealed_version,
    upsert_pointer_version,
)
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
)
from simulate.services.env_hub.importers.indexer import index_probe
from simulate.services.env_hub.importers.refresh import run_eviction, run_health_checks
from simulate.services.env_hub.publishing import is_version_blocked

SHA_1 = "1" * 40
SHA_2 = "2" * 40
SHA_3 = "3" * 40


@dataclass
class MapHeadSource:
    outcomes: dict[str, HeadResult | Exception] = field(default_factory=dict)

    def discover(self) -> Iterator[UpstreamProbe]:
        return iter(())

    def head(self, ref: UpstreamRef) -> HeadResult:
        outcome = self.outcomes.get(ref.repo)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome
        return HeadResult(status=HeadStatus.HEALTHY, current_revision=ref.revision)


def _create_indexed_pin(
    repo: str,
    *,
    spdx: str = "Apache-2.0",
    featured: bool = False,
    revision: str = SHA_1,
) -> EnvHubUpstreamPin:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo=repo,
        revision=revision,
    )
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=repo,
        revision=revision,
        tier=(
            UpstreamStorageTier.FEATURED
            if featured
            else (
                UpstreamStorageTier.BYO
                if "NC" in spdx
                else UpstreamStorageTier.LONG_TAIL
            )
        ),
        state=UpstreamPinState.DISCOVERED,
        featured=featured,
        upstream_license_spdx=spdx,
    )
    upsert_pointer_version(
        pin,
        UpstreamProbe(ref=ref, card_license=spdx, featured=featured),
    )
    # Mark due for health check
    EnvHubUpstreamPin.objects.filter(pk=pin.pk).update(last_checked_at=None)
    pin.refresh_from_db()
    return pin


@pytest.mark.django_db
def test_health_checks_healthy_moved_and_transient_failsafe() -> None:
    p_healthy = _create_indexed_pin("Org/healthy-env")
    p_moved = _create_indexed_pin("Org/moved-env")
    p_transient = _create_indexed_pin("Org/transient-env")
    p_network_err = _create_indexed_pin("Org/timeout-env")

    source = MapHeadSource(
        outcomes={
            "Org/healthy-env": HeadResult(status=HeadStatus.HEALTHY, current_revision=SHA_1),
            "Org/moved-env": HeadResult(status=HeadStatus.MOVED, current_revision=SHA_2),
            "Org/transient-env": HeadResult(status=HeadStatus.TRANSIENT_ERROR, detail="503"),
            "Org/timeout-env": TimeoutError("connection timed out"),
        }
    )

    summary = run_health_checks(source)

    assert summary.checked == 4
    assert summary.healthy == 1
    assert summary.moved == 1
    assert summary.new_pins_created == 1
    assert summary.transient_errors == 2
    assert summary.tombstoned == 0
    assert summary.guard_tripped is False

    p_healthy.refresh_from_db()
    p_moved.refresh_from_db()
    p_transient.refresh_from_db()
    p_network_err.refresh_from_db()

    assert p_healthy.health == UpstreamPinHealth.HEALTHY
    assert p_healthy.last_checked_at is not None
    assert p_moved.health == UpstreamPinHealth.MOVED

    new_pin = pin_for_ref(Ecosystem.HARBOR, "Org/moved-env", "", SHA_2)
    assert new_pin is not None
    assert new_pin.state == UpstreamPinState.DISCOVERED

    # Transient errors NEVER tombstone pins.
    assert p_transient.tombstoned_at is None
    assert p_network_err.tombstoned_at is None


@pytest.mark.django_db
def test_health_checks_10_percent_blast_radius_guard_aborts_tombstones() -> None:
    pins = [_create_indexed_pin(f"GuardOrg/env-{i}") for i in range(6)]
    source = MapHeadSource(
        outcomes={
            "GuardOrg/env-0": HeadResult(status=HeadStatus.GONE),
            "GuardOrg/env-1": HeadResult(status=HeadStatus.GONE),
        }
    )

    summary = run_health_checks(source, max_tombstone_ratio=0.10)

    assert summary.checked == 6
    assert summary.guard_tripped is True
    assert summary.error_code is UpstreamErrorCode.GUARD_TRIPPED
    assert summary.tombstoned == 0

    for pin in pins:
        pin.refresh_from_db()
        assert pin.tombstoned_at is None
        assert pin.pointer_version is not None
        assert pin.pointer_version.yanked_at is None

    with pytest.raises(UpstreamIndexError) as exc_info:
        run_health_checks(source, max_tombstone_ratio=0.10, raise_on_guard=True)
    assert exc_info.value.code is UpstreamErrorCode.GUARD_TRIPPED


@pytest.mark.django_db
def test_health_checks_tier_specific_tombstones_and_relicense_block() -> None:
    t1 = _create_indexed_pin("TierOrg/tier1-featured", spdx="Apache-2.0", featured=True)
    t2 = _create_indexed_pin("TierOrg/tier2-longtail", spdx="MIT", featured=False)
    t3 = _create_indexed_pin("TierOrg/tier3-byo", spdx="CC-BY-NC-4.0", featured=False)

    source = MapHeadSource(
        outcomes={
            "TierOrg/tier1-featured": HeadResult(status=HeadStatus.GONE),
            "TierOrg/tier2-longtail": HeadResult(
                status=HeadStatus.RELICENSED,
                current_license_spdx="CC-BY-ND-4.0",
            ),
            "TierOrg/tier3-byo": HeadResult(status=HeadStatus.GONE),
        }
    )

    # Fewer than 5 pins: guard does not block small batches.
    summary = run_health_checks(source, max_tombstone_ratio=0.10)

    assert summary.guard_tripped is False
    assert summary.tier1_noticed == 1
    assert summary.tombstoned == 2

    t1.refresh_from_db()
    t2.refresh_from_db()
    t3.refresh_from_db()

    # Tier 1: stays listed & pullable, records health & notice, NEVER yanked!
    assert t1.health == UpstreamPinHealth.GONE
    assert t1.tombstone_reason == "upstream_gone"
    assert t1.tombstoned_at is None
    assert t1.pointer_version is not None
    assert t1.pointer_version.yanked_at is None
    assert t1.pointer_version.entry.status == EnvHubEntryStatus.LISTED

    # Tier 2: yanked and tombstoned_at set.
    assert t2.health == UpstreamPinHealth.RELICENSED
    assert t2.tombstoned_at is not None
    assert t2.pointer_version is not None
    assert t2.pointer_version.yanked_at is not None

    # Tier 3: entry unlisted and tombstoned_at set.
    assert t3.health == UpstreamPinHealth.GONE
    assert t3.tombstoned_at is not None
    assert t3.pointer_version is not None
    t3.pointer_version.entry.refresh_from_db()
    assert t3.pointer_version.entry.status == EnvHubEntryStatus.UNLISTED

    # RELICENSED to REFUSED (CC-BY-ND-4.0) blocks future pins for TierOrg/tier2-longtail.
    future_ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="TierOrg/tier2-longtail",
        revision=SHA_3,
    )
    future_pin = index_probe(UpstreamProbe(ref=future_ref, card_license="Apache-2.0"))
    assert future_pin.state == UpstreamPinState.REFUSED
    assert future_pin.pointer_version is None


@pytest.mark.django_db
def test_run_eviction_cold_tier2_keeps_bytes_and_aged_tombstone_blocks_digests() -> None:
    now = timezone.now()

    # 1. Cold Tier 2 sealed pin (> 14d idle): identified for hot-cache eviction, bytes kept!
    cold_pin = _create_indexed_pin("EvictOrg/cold-t2", spdx="Apache-2.0")
    cold_sealed = EnvHubVersion.objects.create(
        entry=cold_pin.pointer_version.entry,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        package_digest="sha256:" + ("a" * 64),
        object_key="harness-releases/env-hub/cold.tar.gz",
    )
    promote_sealed_version(cold_pin, cold_sealed)
    EnvHubUpstreamPin.objects.filter(pk=cold_pin.pk).update(
        last_used_at=now - timedelta(days=20)
    )

    # 2. Aged tombstoned Tier 2 pin (> 30d tombstoned and unused): hard-deleted + digest blocked!
    aged_pin = _create_indexed_pin("EvictOrg/aged-tombstone-t2", spdx="MIT")
    aged_sealed = EnvHubVersion.objects.create(
        entry=aged_pin.pointer_version.entry,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="MIT",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        package_digest="sha256:" + ("b" * 64),
        environment_digest="sha256:" + ("c" * 64),
        suite_digest="sha256:" + ("d" * 64),
        object_key="harness-releases/env-hub/aged.tar.gz",
    )
    promote_sealed_version(aged_pin, aged_sealed)
    EnvHubUpstreamPin.objects.filter(pk=aged_pin.pk).update(
        health=UpstreamPinHealth.GONE,
        tombstoned_at=now - timedelta(days=35),
        tombstone_reason="upstream_gone",
        last_used_at=now - timedelta(days=35),
    )

    summary = run_eviction(hot_ttl_days=14, tombstone_delete_days=30, now=now)

    assert summary.cold_tier2_identified == 1
    assert summary.cold_tier2_pin_ids == [str(cold_pin.id)]
    assert summary.hard_deleted == 1
    assert "sha256:" + ("b" * 64) in summary.blocked_digests

    # Cold Tier 2 keeps sealed bytes intact.
    cold_pin.refresh_from_db()
    cold_sealed.refresh_from_db()
    assert cold_pin.state == UpstreamPinState.SEALED
    assert cold_sealed.object_key == "harness-releases/env-hub/cold.tar.gz"
    assert is_version_blocked(cold_sealed) is False

    # Aged tombstoned Tier 2 is now TOMBSTONED, object_key cleared, digests blocked (pull -> 410).
    aged_pin.refresh_from_db()
    aged_sealed.refresh_from_db()
    assert aged_pin.state == UpstreamPinState.TOMBSTONED
    assert aged_sealed.object_key == ""
    assert is_version_blocked(aged_sealed) is True
