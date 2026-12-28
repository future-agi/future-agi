"""Tests for upstream indexer (`index_probe`, `run_discovery`) and read selectors."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest
from django.test import override_settings

from simulate.models.env_hub import EnvHubEntry
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinHealth,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.selectors.env_hub_upstream import (
    RELICENSE_REFUSED_REASON_PREFIX,
    latest_pin_for_repo,
    pin_for_entry,
    pin_for_ref,
    tier1_unsealed_pins,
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
from simulate.services.env_hub.importers.indexer import index_probe, run_discovery

SHA_1 = "1" * 40
SHA_2 = "2" * 40


@dataclass
class FakeMaterializer:
    requested_pin_ids: list[str] = field(default_factory=list)

    def request(self, pin: EnvHubUpstreamPin) -> str:
        self.requested_pin_ids.append(str(pin.id))
        return f"wf-{pin.id}"


@dataclass
class FakeSource:
    probes: list[object]

    def discover(self) -> Iterator[UpstreamProbe]:
        for item in self.probes:
            yield item  # type: ignore[misc]

    def head(self, ref: UpstreamRef) -> HeadResult:
        return HeadResult(status=HeadStatus.HEALTHY, current_revision=ref.revision)


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_index_probe_tier1_eagerly_requests_materialization() -> None:
    mat = FakeMaterializer()
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/featured-bench",
        revision=SHA_1,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        featured=True,
        title="Featured Bench",
    )

    pin = index_probe(probe, materializer=mat)
    assert pin.tier == UpstreamStorageTier.FEATURED
    assert pin.state == UpstreamPinState.MATERIALIZING
    assert pin.pointer_version is not None
    assert pin.materialize_attempts == 1
    assert mat.requested_pin_ids == [str(pin.id)]

    # Re-indexing same probe is idempotent and does not re-dispatch materialization.
    pin_again = index_probe(probe, materializer=mat)
    assert pin_again.id == pin.id
    assert mat.requested_pin_ids == [str(pin.id)]

    # Selectors locate the pin cleanly.
    assert pin_for_ref(Ecosystem.HARBOR, ref.repo, "", ref.revision).id == pin.id
    assert latest_pin_for_repo(Ecosystem.HARBOR, ref.repo).id == pin.id
    assert pin_for_entry(pin.pointer_version.entry).id == pin.id


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_index_probe_tier2_leaves_pointer_without_materializing() -> None:
    mat = FakeMaterializer()
    ref = UpstreamRef(
        ecosystem=Ecosystem.MIMO,
        source_kind=SourceKind.GITHUB,
        repo="ExampleOrg/longtail-env",
        revision=SHA_1,
    )
    probe = UpstreamProbe(ref=ref, card_license="MIT", featured=False)

    pin = index_probe(probe, materializer=mat)
    assert pin.tier == UpstreamStorageTier.LONG_TAIL
    assert pin.state == UpstreamPinState.POINTER
    assert pin.pointer_version is not None
    assert pin.sealed_version is None
    assert mat.requested_pin_ids == []


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_index_probe_tier3_byo_never_materializes_and_stores_zero_bytes() -> None:
    mat = FakeMaterializer()
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="ResearchLab/nc-only-env",
        revision=SHA_1,
    )
    probe = UpstreamProbe(ref=ref, card_license="CC-BY-NC-4.0", featured=True)

    pin = index_probe(probe, materializer=mat)
    assert pin.tier == UpstreamStorageTier.BYO
    assert pin.state == UpstreamPinState.POINTER
    assert pin.sealed_version is None
    assert pin.pointer_version is not None
    assert pin.pointer_version.byo_only is True
    assert pin.pointer_version.object_key == ""
    assert pin.pointer_version.preview == {}
    assert mat.requested_pin_ids == []


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
@pytest.mark.parametrize(
    "card_license,gated,private",
    [
        ("CC-BY-ND-4.0", False, False),
        ("GPL-3.0", False, False),
        ("LicenseRef-Proprietary", False, False),
        (None, False, False),
        ("Apache-2.0", True, False),
        ("MIT", False, True),
    ],
)
def test_index_probe_refused_or_gated_never_lists_or_materializes(
    card_license: str | None,
    gated: bool,
    private: bool,
) -> None:
    mat = FakeMaterializer()
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo=f"RefusedOrg/repo-{gated}-{private}-{(card_license or 'none').lower()}",
        revision=SHA_1,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license=card_license,
        gated=gated,
        private=private,
        featured=True,
    )

    pin = index_probe(probe, materializer=mat)
    assert pin.state == UpstreamPinState.REFUSED
    assert pin.pointer_version is None
    assert pin.sealed_version is None
    assert mat.requested_pin_ids == []
    assert EnvHubEntry.no_workspace_objects.filter(name__contains="refusedorg").count() == 0


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_index_probe_blocks_future_pins_after_relicense_to_refused() -> None:
    mat = FakeMaterializer()
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="BlockedOrg/relicensed-env",
        revision=SHA_1,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
        health=UpstreamPinHealth.RELICENSED,
        tombstone_reason=f"{RELICENSE_REFUSED_REASON_PREFIX}:CC-BY-ND-4.0",
    )

    new_ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="BlockedOrg/relicensed-env",
        revision=SHA_2,
    )
    pin = index_probe(
        UpstreamProbe(ref=new_ref, card_license="Apache-2.0", featured=True),
        materializer=mat,
    )
    assert pin.state == UpstreamPinState.REFUSED
    assert pin.pointer_version is None
    assert mat.requested_pin_ids == []


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_run_discovery_collects_counts_and_isolates_bad_probe() -> None:
    mat = FakeMaterializer()
    probes: list[object] = [
        UpstreamProbe(
            ref=UpstreamRef(
                ecosystem=Ecosystem.HARBOR,
                source_kind=SourceKind.HF_DATASET,
                repo="FineEnvs/t1-env",
                revision=SHA_1,
            ),
            card_license="Apache-2.0",
            featured=True,
        ),
        # Malformed non-UpstreamProbe item triggers per-probe error without aborting loop.
        object(),
        UpstreamProbe(
            ref=UpstreamRef(
                ecosystem=Ecosystem.NEMO_GYM,
                source_kind=SourceKind.GITHUB,
                repo="NVIDIA/t2-env",
                revision=SHA_1,
            ),
            card_license="MIT",
        ),
        UpstreamProbe(
            ref=UpstreamRef(
                ecosystem=Ecosystem.SKYRL_VERL,
                source_kind=SourceKind.HF_DATASET,
                repo="Lab/t3-byo",
                revision=SHA_1,
            ),
            card_license="CC-BY-NC-4.0",
        ),
        UpstreamProbe(
            ref=UpstreamRef(
                ecosystem=Ecosystem.HARBOR,
                source_kind=SourceKind.HF_DATASET,
                repo="BadOrg/nd-env",
                revision=SHA_1,
            ),
            card_license="CC-BY-ND-4.0",
        ),
    ]

    summary = run_discovery(FakeSource(probes=probes), materializer=mat)

    assert summary.discovered == 5
    assert summary.indexed == 3
    assert summary.refused == 1
    assert summary.tier1_requested == 1
    assert summary.tier2_pointers == 1
    assert summary.tier3_pointers == 1
    assert len(summary.errors) == 1
    assert len(mat.requested_pin_ids) == 1


@pytest.mark.django_db
def test_tier1_unsealed_pins_selector() -> None:
    unsealed = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/unsealed-t1",
        revision=SHA_1,
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.POINTER,
        featured=True,
    )
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/longtail-t2",
        revision=SHA_2,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.POINTER,
    )

    pins = list(tier1_unsealed_pins(limit=10))
    assert [p.id for p in pins] == [unsealed.id]


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=False)
def test_index_probe_raises_503_when_flag_disabled() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FlagOff/sample",
        revision=SHA_1,
    )
    with pytest.raises(UpstreamIndexError) as exc_info:
        index_probe(UpstreamProbe(ref=ref, card_license="Apache-2.0"))
    assert exc_info.value.code is UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE
    assert exc_info.value.status_code == 503
