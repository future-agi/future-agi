"""Tests for upstream publisher, slugging, pointer sync, tier classification, and promotion."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubEntry,
    EnvHubEntryStatus,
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
from simulate.serializers.env_hub import _derive_licenses, _derive_upstream_link
from simulate.services.env_hub.importers.catalog_sync import (
    UPSTREAM_IMPORTER_USER_EMAIL,
    UPSTREAM_PUBLISHER_HANDLE,
    ensure_upstream_publisher,
    ensure_upstream_service_actor,
    make_upstream_slug,
    promote_sealed_version,
    upsert_pointer_version,
)
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    SourceKind,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
)
from simulate.services.env_hub.importers.tiers import classify_tier, normalize_spdx
from simulate.services.env_hub.licenses import LicenseHosting
from simulate.services.env_hub.publishing import EnvHubPublishError, publish_version
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

SHA_A = "a" * 40
SHA_B = "b" * 40


def test_normalize_spdx_aliases_and_fail_closed() -> None:
    assert normalize_spdx("apache-2.0") == "Apache-2.0"
    assert normalize_spdx("license:apache-2.0") == "Apache-2.0"
    assert normalize_spdx("MIT License") == "MIT"
    assert normalize_spdx("cc-by-nc-4.0") == "CC-BY-NC-4.0"
    assert normalize_spdx("CC BY-SA 4.0") == "CC-BY-SA-4.0"
    assert normalize_spdx("proprietary") == "LicenseRef-Proprietary"
    assert normalize_spdx(None) == ""
    assert normalize_spdx("") == ""
    assert normalize_spdx("NOASSERTION") == ""
    assert normalize_spdx("UNVERIFIED") == ""
    assert normalize_spdx("GPL-3.0") == "GPL-3.0"


def test_classify_tier_rules() -> None:
    tier, decision = classify_tier("apache-2.0", featured=True)
    assert tier is StorageTier.FEATURED
    assert decision.hosting is LicenseHosting.HOSTED

    tier, decision = classify_tier("MIT", featured=False)
    assert tier is StorageTier.LONG_TAIL
    assert decision.hosting is LicenseHosting.HOSTED

    tier, decision = classify_tier("cc-by-nc-4.0", featured=True)
    assert tier is StorageTier.BYO
    assert decision.hosting is LicenseHosting.BYO_ONLY

    tier, decision = classify_tier("LicenseRef-Proprietary", featured=True)
    assert tier is StorageTier.BYO
    assert decision.hosting is LicenseHosting.PRIVATE

    # Gated or private repos always classify as Tier 3 (BYO), even if open + featured.
    tier, _ = classify_tier("Apache-2.0", featured=True, gated=True)
    assert tier is StorageTier.BYO

    tier, _ = classify_tier("MIT", featured=True, private=True)
    assert tier is StorageTier.BYO

    # Strictest of package and data licenses wins.
    tier, decision = classify_tier("Apache-2.0", data_spdx=("CC-BY-NC-4.0",), featured=True)
    assert tier is StorageTier.BYO
    assert decision.byo_only is True

    for refused in ("", None, "UNVERIFIED", "CC-BY-ND-4.0", "GPL-3.0", "other"):
        with pytest.raises(UpstreamIndexError) as exc_info:
            classify_tier(refused)
        assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED


def test_make_upstream_slug_length_truncation_and_collision() -> None:
    short = make_upstream_slug(Ecosystem.HARBOR, "FineEnvs/sample")
    assert short == "harbor-fineenvs-sample"
    assert len(short) <= 40

    underscore_eco = make_upstream_slug(Ecosystem.NEMO_GYM, "NVIDIA/Gym_Env")
    assert underscore_eco == "nemo-gym-nvidia-gym-env"
    assert len(underscore_eco) <= 40

    very_long = make_upstream_slug(
        Ecosystem.SKYRL_VERL,
        "VeryLongOrganizationNameHere/extremely-long-upstream-environment-repository-name",
    )
    assert len(very_long) <= 40
    assert very_long.startswith("skyrl-verl-")
    # Ends with 6-hex hash suffix
    suffix = very_long.rsplit("-", 1)[-1]
    assert len(suffix) == 6
    assert all(ch in "0123456789abcdef" for ch in suffix)

    # Collision yields deterministic 6-hex suffix
    collided = make_upstream_slug(
        Ecosystem.HARBOR,
        "org/foo_bar",
        existing_slugs={"harbor-org-foo-bar"},
    )
    assert collided != "harbor-org-foo-bar"
    assert len(collided) <= 40
    assert len(collided.rsplit("-", 1)[-1]) == 6


@pytest.mark.django_db
def test_ensure_upstream_publisher_idempotent_and_verified() -> None:
    pub1 = ensure_upstream_publisher()
    pub2 = ensure_upstream_publisher()

    assert pub1.pk == pub2.pk
    assert pub1.handle == UPSTREAM_PUBLISHER_HANDLE
    assert pub1.tier == Publisher.Tier.VERIFIED
    assert pub1.owner_org is not None


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_upsert_pointer_version_open_and_upstream_link() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/sample-open",
        revision=SHA_A,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="apache-2.0",
        title="Sample Open Env",
        summary="Open Apache-2.0 Harbor mirror.",
        domain="coding",
        modalities=("text",),
        split_counts={"train": 10, "test": 2},
    )
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=ref.repo,
        revision=ref.revision,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.DISCOVERED,
        upstream_license_spdx="Apache-2.0",
    )

    version = upsert_pointer_version(pin, probe)
    pin.refresh_from_db()

    assert version.version == "0.1.0"
    assert version.published_at is not None
    assert version.object_key == ""
    assert version.preview == {}
    assert version.package_digest == ""
    assert version.byo_only is False
    assert version.commercial_safe is True
    assert version.entry.publisher.handle == UPSTREAM_PUBLISHER_HANDLE
    assert version.entry.visibility == EnvHubVisibility.PUBLIC
    version.entry.refresh_from_db()
    assert version.entry.latest_version_id == version.id
    assert pin.pointer_version_id == version.id
    assert pin.state == UpstreamPinState.POINTER

    # Verify links.upstream resolves directly from data_licenses to pinned /tree/<sha> URL.
    licenses = _derive_licenses(version, version.entry.publisher, ())
    assert _derive_upstream_link((), licenses) == ref.upstream_url

    # Idempotent re-call returns the same pointer version without creating 0.2.0.
    version_again = upsert_pointer_version(pin, probe)
    assert version_again.pk == version.pk

    # A second revision on the same repo allocates 0.2.0 under the same entry.
    ref_b = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo=ref.repo,
        revision=SHA_B,
    )
    probe_b = UpstreamProbe(ref=ref_b, card_license="Apache-2.0")
    pin_b = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=ref_b.repo,
        revision=ref_b.revision,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.DISCOVERED,
    )
    version_b = upsert_pointer_version(pin_b, probe_b)
    assert version_b.entry_id == version.entry_id
    assert version_b.version == "0.2.0"


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_upsert_pointer_version_tier3_byo_zero_bytes_guaranteed() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.VERIFIERS,
        source_kind=SourceKind.GITHUB,
        repo="ExampleOrg/nc-env",
        revision=SHA_A,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="CC-BY-NC-4.0",
        title="NC BYO Env",
        summary="Non-commercial BYO pointer only.",
    )
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.VERIFIERS,
        source_kind=UpstreamSourceKind.GITHUB,
        repo=ref.repo,
        revision=ref.revision,
        tier=UpstreamStorageTier.BYO,
        state=UpstreamPinState.DISCOVERED,
    )

    from simulate.services.env_hub import publishing as env_hub_publishing

    with patch(
        "simulate.services.env_hub.importers.catalog_sync.publish_version",
        wraps=env_hub_publishing.publish_version,
    ) as spy_publish:
        version = upsert_pointer_version(pin, probe)

    assert spy_publish.called
    assert version.byo_only is True
    assert version.commercial_safe is False
    assert version.object_key == ""
    assert version.preview == {}
    assert version.package_digest == ""
    assert version.published_at is not None
    assert version.data_licenses[0]["source_url"] == ref.upstream_url


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
@pytest.mark.parametrize("gated,private", [(True, False), (False, True)])
def test_upsert_pointer_version_refuses_gated_or_private(
    gated: bool, private: bool
) -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="PrivateOrg/secret-env",
        revision=SHA_A,
    )
    probe = UpstreamProbe(
        ref=ref,
        card_license="Apache-2.0",
        gated=gated,
        private=private,
    )
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=ref.repo,
        revision=ref.revision,
        tier=UpstreamStorageTier.BYO,
        state=UpstreamPinState.DISCOVERED,
    )

    with pytest.raises(UpstreamIndexError) as exc_info:
        upsert_pointer_version(pin, probe)
    assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED
    assert EnvHubEntry.no_workspace_objects.filter(name__contains="secret-env").count() == 0


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_promote_sealed_version_yanks_pointer_and_updates_pin() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FineEnvs/promote-me",
        revision=SHA_A,
    )
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0", featured=True)
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=ref.repo,
        revision=ref.revision,
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.DISCOVERED,
        featured=True,
    )
    pointer = upsert_pointer_version(pin, probe)

    sealed = EnvHubVersion.objects.create(
        entry=pointer.entry,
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
        package_digest="sha256:" + ("1" * 64),
        object_key="harness-releases/env-hub/sealed.tar.gz",
    )

    promoted = promote_sealed_version(pin, sealed)
    pointer.refresh_from_db()

    assert promoted.state == UpstreamPinState.SEALED
    assert promoted.sealed_version_id == sealed.id
    assert promoted.last_used_at is not None
    assert pointer.yanked_at is not None
    assert pointer.yanked_reason == "superseded_by_sealed"


@pytest.mark.django_db
def test_promote_sealed_version_forbids_tier3() -> None:
    pub = ensure_upstream_publisher()
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-tier3-promote-guard",
        visibility=EnvHubVisibility.PUBLIC,
        title="Guard",
        status=EnvHubEntryStatus.LISTED,
    )
    sealed = EnvHubVersion.objects.create(
        entry=entry,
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
    )
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/tier3-guard",
        revision=SHA_A,
        tier=UpstreamStorageTier.BYO,
        state=UpstreamPinState.POINTER,
    )

    with pytest.raises(UpstreamIndexError) as exc_info:
        promote_sealed_version(pin, sealed)
    assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED
    assert exc_info.value.status_code == 409


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_proprietary_license_never_published_publicly() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="PropOrg/proprietary-env",
        revision=SHA_A,
    )
    probe = UpstreamProbe(ref=ref, card_license="LicenseRef-Proprietary")
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=ref.repo,
        revision=ref.revision,
        tier=UpstreamStorageTier.BYO,
        state=UpstreamPinState.DISCOVERED,
        upstream_license_spdx="LicenseRef-Proprietary",
    )

    with pytest.raises(UpstreamIndexError) as exc_info:
        upsert_pointer_version(pin, probe)
    assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED
    assert (
        EnvHubEntry.no_workspace_objects.filter(name__contains="proprietary-env").count()
        == 0
    )

    # Also verify publish_version() directly blocks proprietary and non-@upstream BYO pointers.
    pub = ensure_upstream_publisher()
    prop_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-prop-direct-guard",
        visibility=EnvHubVisibility.PUBLIC,
        title="Prop Guard",
        status=EnvHubEntryStatus.LISTED,
    )
    prop_ver = EnvHubVersion.objects.create(
        entry=prop_entry,
        version="0.1.0",
        semver_key="000000.000001.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="LicenseRef-Proprietary",
        commercial_safe=False,
        byo_only=True,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        object_key="",
        package_digest="",
    )
    with pytest.raises(EnvHubPublishError):
        publish_version(prop_ver)

    other_org = Organization.objects.create(name="Random Community Org")
    other_pub = Publisher.objects.create(
        handle="notupstream",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=other_org,
        display_name="Other Pub",
        tier=Publisher.Tier.VERIFIED,
    )
    other_entry = EnvHubEntry.objects.create(
        publisher=other_pub,
        name="harbor-other-byo-guard",
        visibility=EnvHubVisibility.PUBLIC,
        title="Other BYO Guard",
        status=EnvHubEntryStatus.LISTED,
    )
    other_ver = EnvHubVersion.objects.create(
        entry=other_entry,
        version="0.1.0",
        semver_key="000000.000001.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="CC-BY-NC-4.0",
        commercial_safe=False,
        byo_only=True,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        object_key="",
        package_digest="",
    )
    with pytest.raises(EnvHubPublishError):
        publish_version(other_ver)


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=False)
def test_upsert_pointer_version_raises_503_when_flag_off() -> None:
    ref = UpstreamRef(
        ecosystem=Ecosystem.HARBOR,
        source_kind=SourceKind.HF_DATASET,
        repo="FlagOffOrg/sample",
        revision=SHA_A,
    )
    probe = UpstreamProbe(ref=ref, card_license="Apache-2.0")
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo=ref.repo,
        revision=ref.revision,
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.DISCOVERED,
    )
    with pytest.raises(UpstreamIndexError) as exc_info:
        upsert_pointer_version(pin, probe)
    assert exc_info.value.code is UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE
    assert exc_info.value.status_code == 503


@pytest.mark.django_db
def test_ensure_upstream_service_actor_with_org_having_zero_admins() -> None:
    zero_admin_org = Organization.objects.create(name="Zero Admin Upstream Org")
    pub = ensure_upstream_publisher(owner_org=zero_admin_org)
    assert (
        OrganizationMembership.no_workspace_objects.filter(
            organization=zero_admin_org
        ).count()
        == 0
    )

    actor = ensure_upstream_service_actor(pub)
    assert actor.email == UPSTREAM_IMPORTER_USER_EMAIL
    assert actor.name == "Upstream Importer"
    assert actor.is_active is True
    assert OrganizationMembership.no_workspace_objects.filter(
        user=actor,
        organization=zero_admin_org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    ).exists()

    # Even if a human org admin exists, service actor never returns the human user.
    human = User.objects.create(
        email="human-admin@example.com", name="Human Admin", is_active=True
    )
    OrganizationMembership.objects.create(
        user=human,
        organization=zero_admin_org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    actor_again = ensure_upstream_service_actor(pub)
    assert actor_again.pk == actor.pk
    assert actor_again.pk != human.pk
