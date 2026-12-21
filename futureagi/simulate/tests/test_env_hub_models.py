"""Model and database constraint tests for EnvHubEntry and EnvHubVersion."""

from __future__ import annotations

import pytest
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from omega_hub.models import Publisher
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)

pytestmark = pytest.mark.django_db

ENVIRONMENT_DIGEST = "sha256:" + ("a" * 64)
SUITE_DIGEST = "sha256:" + ("b" * 64)
PUBLIC_SUITE_DIGEST = "sha256:" + ("c" * 64)
PACKAGE_DIGEST = "sha256:" + ("d" * 64)
ARCHIVE_SHA256 = "sha256:" + ("e" * 64)


@pytest.fixture
def publisher(organization) -> Publisher:
    return Publisher.objects.create(
        handle="futureagi-test",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name="Future AGI Test",
        tier=Publisher.Tier.OFFICIAL,
    )


@pytest.fixture
def public_entry(publisher) -> EnvHubEntry:
    return EnvHubEntry.objects.create(
        publisher=publisher,
        name="retail-env",
        visibility=EnvHubEntry.Visibility.PUBLIC,
        title="Retail support environment",
    )


def _version_kwargs(entry: EnvHubEntry, **overrides) -> dict:
    defaults = {
        "entry": entry,
        "version": "1.0.0",
        "semver_key": "000001.000000.000000",
        "packaging_kind": EnvHubVersion.Packaging.RELEASE_PAIR,
        "runtime_kind": "release_pair_world",
        "license_spdx": "Apache-2.0",
        "commercial_safe": True,
        "domain": "enterprise",
        "answer_exposure": EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM,
    }
    defaults.update(overrides)
    return defaults


def test_table_names_fields_and_choices():
    assert EnvHubEntry._meta.db_table == "simulate_env_hub_entry"
    assert EnvHubVersion._meta.db_table == "simulate_env_hub_version"

    version_field_names = {field.name for field in EnvHubVersion._meta.get_fields()}
    assert "package_digest" in version_field_names
    assert "archive_sha256" in version_field_names
    assert "license_notice" in version_field_names
    assert "sha256_digest" not in version_field_names

    assert EnvHubVersion.Packaging.values == [
        "python_wheel",
        "bundle_v2",
        "harbor",
        "corpus",
        "release_pair",
    ]
    assert "cua_replica" not in EnvHubVersion.Packaging.values
    assert EnvHubVersion.Certification.values == [
        "none",
        "pending",
        "certifying",
        "certified",
        "rejected",
    ]
    assert EnvHubVersion.AnswerExposure.values == ["withheld", "public_upstream"]
    assert EnvHubEntry.Visibility.values == ["public", "private"]
    assert EnvHubEntry.Status.values == [
        "listed",
        "unlisted",
        "quarantined",
        "removed",
    ]


def test_public_entry_ignores_bound_workspace_context_and_sets_defaults(
    publisher, organization, workspace
):
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="public-world",
        visibility=EnvHubEntry.Visibility.PUBLIC,
        title="Public World",
    )
    entry.refresh_from_db()

    assert entry.owner_org is None
    assert entry.owner_workspace is None
    assert entry.status == EnvHubEntry.Status.LISTED
    assert entry.summary == ""
    assert entry.latest_version is None


def test_private_entry_allows_org_wide_and_workspace_scoped(
    publisher, organization, workspace
):
    org_wide = EnvHubEntry.objects.create(
        publisher=publisher,
        name="private-org-wide",
        visibility=EnvHubEntry.Visibility.PRIVATE,
        owner_org=organization,
        title="Org Wide Private",
    )
    workspace_scoped = EnvHubEntry.objects.create(
        publisher=publisher,
        name="private-ws-scoped",
        visibility=EnvHubEntry.Visibility.PRIVATE,
        owner_org=organization,
        owner_workspace=workspace,
        title="Workspace Scoped Private",
    )

    assert org_wide.owner_org == organization
    assert org_wide.owner_workspace is None
    assert workspace_scoped.owner_org == organization
    assert workspace_scoped.owner_workspace == workspace


def test_entry_unique_ref_per_publisher(publisher, organization):
    EnvHubEntry.objects.create(
        publisher=publisher,
        name="shared-name",
        visibility=EnvHubEntry.Visibility.PUBLIC,
        title="First",
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubEntry.objects.create(
                publisher=publisher,
                name="shared-name",
                visibility=EnvHubEntry.Visibility.PUBLIC,
                title="Duplicate",
            )

    other_publisher = Publisher.objects.create(
        handle="other-publisher",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name="Other Publisher",
    )
    other_entry = EnvHubEntry.objects.create(
        publisher=other_publisher,
        name="shared-name",
        visibility=EnvHubEntry.Visibility.PUBLIC,
        title="Different Publisher",
    )
    assert other_entry.name == "shared-name"


@pytest.mark.parametrize(
    ("visibility", "with_org", "with_workspace"),
    [
        (EnvHubEntry.Visibility.PUBLIC, True, False),
        (EnvHubEntry.Visibility.PUBLIC, False, True),
        (EnvHubEntry.Visibility.PUBLIC, True, True),
        (EnvHubEntry.Visibility.PRIVATE, False, False),
        (EnvHubEntry.Visibility.PRIVATE, False, True),
    ],
)
def test_entry_owner_iff_private_constraint(
    publisher, organization, workspace, visibility, with_org, with_workspace
):
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubEntry.objects.create(
                publisher=publisher,
                name="bad-owner-shape",
                visibility=visibility,
                owner_org=organization if with_org else None,
                owner_workspace=workspace if with_workspace else None,
                title="Invalid Ownership",
            )


def test_version_defaults_license_notice_and_all_five_packaging_kinds(
    public_entry, user
):
    notice = "Copyright 2026 Future AGI. Licensed under Apache-2.0."
    version = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            license_notice=notice,
            submitted_by=user,
        )
    )
    version.refresh_from_db()

    assert version.certification_status == EnvHubVersion.Certification.NONE
    assert version.package_digest == ""
    assert version.archive_sha256 == ""
    assert version.object_key == ""
    assert version.license_notice == notice
    assert version.data_licenses == []
    assert version.byo_only is False
    assert version.modalities == []
    assert version.task_count is None
    assert version.split_counts == {}
    assert version.certification_report is None
    assert version.withheld_globs == []
    assert version.preview == {}
    assert version.environment_digest == ""
    assert version.suite_digest == ""
    assert version.yanked_reason == ""

    for index, packaging_kind in enumerate(EnvHubVersion.Packaging, start=1):
        created = EnvHubVersion.objects.create(
            **_version_kwargs(
                public_entry,
                version=f"2.0.{index}",
                semver_key=f"000002.000000.{index:06d}",
                packaging_kind=packaging_kind,
            )
        )
        assert created.packaging_kind == packaging_kind


def test_version_unique_per_entry(public_entry):
    EnvHubVersion.objects.create(**_version_kwargs(public_entry, version="1.2.3"))
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(public_entry, version="1.2.3")
            )


@pytest.mark.parametrize("valid_version", ["0.0.0", "1.0.0", "1.10.2", "999999.0.1"])
def test_version_strict_semver_accepts_valid(public_entry, valid_version):
    created = EnvHubVersion.objects.create(
        **_version_kwargs(public_entry, version=valid_version)
    )
    assert created.version == valid_version


@pytest.mark.parametrize(
    "invalid_version",
    ["1.0.03", "01.0.0", "1.0", "v1.0.0", "1.0.0-rc.1", "1000000.0.0", ""],
)
def test_version_strict_semver_rejects_invalid(public_entry, invalid_version):
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(public_entry, version=invalid_version)
            )


@pytest.mark.parametrize("bad_license", ["", "UNVERIFIED", "NOASSERTION"])
def test_version_license_known_constraint(public_entry, bad_license):
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(public_entry, license_spdx=bad_license)
            )


def test_version_byo_has_no_bytes_constraint(public_entry):
    byo_only_version = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.0",
            byo_only=True,
            commercial_safe=False,
            object_key="",
        )
    )
    assert byo_only_version.byo_only is True

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(
                    public_entry,
                    version="1.0.1",
                    byo_only=True,
                    commercial_safe=True,
                    object_key="",
                )
            )

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(
                    public_entry,
                    version="1.0.2",
                    byo_only=True,
                    commercial_safe=False,
                    object_key="harness-releases/env-hub/pkg.tar.gz",
                    package_digest=PACKAGE_DIGEST,
                    archive_sha256=ARCHIVE_SHA256,
                )
            )


def test_version_certified_digests_constraint(public_entry):
    now = timezone.now()
    certified = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.0",
            certification_status=EnvHubVersion.Certification.CERTIFIED,
            certified_at=now,
            environment_digest=ENVIRONMENT_DIGEST,
            suite_digest=SUITE_DIGEST,
        )
    )
    assert certified.certification_status == EnvHubVersion.Certification.CERTIFIED

    invalid_cases = [
        {
            "certified_at": None,
            "environment_digest": ENVIRONMENT_DIGEST,
            "suite_digest": SUITE_DIGEST,
        },
        {
            "certified_at": now,
            "environment_digest": "",
            "suite_digest": SUITE_DIGEST,
        },
        {
            "certified_at": now,
            "environment_digest": ENVIRONMENT_DIGEST,
            "suite_digest": "",
        },
    ]
    for index, overrides in enumerate(invalid_cases, start=1):
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                EnvHubVersion.objects.create(
                    **_version_kwargs(
                        public_entry,
                        version=f"1.0.{index}",
                        certification_status=EnvHubVersion.Certification.CERTIFIED,
                        **overrides,
                    )
                )


def test_version_object_key_requires_package_digest_constraint(public_entry):
    with_bytes = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            version="1.0.0",
            object_key="harness-releases/env-hub/pkg.tar.gz",
            package_digest=PACKAGE_DIGEST,
            archive_sha256=ARCHIVE_SHA256,
        )
    )
    assert with_bytes.package_digest == PACKAGE_DIGEST
    assert with_bytes.archive_sha256 == ARCHIVE_SHA256

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(
                    public_entry,
                    version="1.0.1",
                    object_key="harness-releases/env-hub/pkg.tar.gz",
                    package_digest="",
                    archive_sha256=ARCHIVE_SHA256,
                )
            )


def test_release_fks_set_null_while_keeping_digests(
    public_entry, organization, workspace
):
    environment_release = HarnessEnvironmentRelease.objects.create(
        organization=organization,
        workspace=workspace,
        digest=ENVIRONMENT_DIGEST,
        name="retail-env",
        object_key="harness-releases/env/retail.tar.gz",
        manifest={"name": "retail-env"},
    )
    suite_release = HarnessSuiteRelease.objects.create(
        organization=organization,
        workspace=workspace,
        digest=SUITE_DIGEST,
        name="retail-suite",
        environment=environment_release,
        object_key="harness-releases/suite/retail.tar.gz",
        manifest={"name": "retail-suite"},
    )
    public_suite_release = HarnessSuiteRelease.objects.create(
        organization=organization,
        workspace=workspace,
        digest=PUBLIC_SUITE_DIGEST,
        name="retail-suite-public",
        environment=environment_release,
        object_key="harness-releases/suite/retail-public.tar.gz",
        manifest={"name": "retail-suite-public"},
    )

    version = EnvHubVersion.objects.create(
        **_version_kwargs(
            public_entry,
            certification_status=EnvHubVersion.Certification.CERTIFIED,
            certified_at=timezone.now(),
            environment_release=environment_release,
            suite_release=suite_release,
            public_suite_release=public_suite_release,
            environment_digest=ENVIRONMENT_DIGEST,
            suite_digest=SUITE_DIGEST,
        )
    )

    HarnessSuiteRelease.all_objects.filter(
        pk__in=[suite_release.pk, public_suite_release.pk]
    ).delete()
    HarnessEnvironmentRelease.all_objects.filter(pk=environment_release.pk).delete()

    version.refresh_from_db()
    assert version.environment_release is None
    assert version.suite_release is None
    assert version.public_suite_release is None
    assert version.environment_digest == ENVIRONMENT_DIGEST
    assert version.suite_digest == SUITE_DIGEST
    assert version.certification_status == EnvHubVersion.Certification.CERTIFIED


def test_publisher_protect_and_version_set_null_relations(public_entry, publisher):
    parent = EnvHubVersion.objects.create(**_version_kwargs(public_entry, version="1.0.0"))
    fork = EnvHubVersion.objects.create(
        **_version_kwargs(public_entry, version="1.1.0", parent_version=parent)
    )
    public_entry.latest_version = parent
    public_entry.save(update_fields=["latest_version"])

    with pytest.raises(ProtectedError):
        Publisher.all_objects.filter(pk=publisher.pk).delete()

    EnvHubVersion.all_objects.filter(pk=parent.pk).delete()
    public_entry.refresh_from_db()
    fork.refresh_from_db()
    assert public_entry.latest_version is None
    assert fork.parent_version is None
