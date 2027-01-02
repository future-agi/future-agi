"""Licence policy table, shared contract vectors, and DB constraint tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from django.db import IntegrityError, transaction

from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubEntry,
    EnvHubVersion,
    EnvHubVisibility,
    UnknownLicenseSpdx,
)
from simulate.services.env_hub import licenses
from simulate.services.env_hub.licenses import (
    LICENSE_TABLE,
    KnownLicenseSpdx,
    LicenseClass,
    LicenseDecision,
    LicenseErrorCode,
    LicenseHosting,
    classify_license,
    evaluate_licenses,
    extract_data_license_spdx,
)

VECTORS_PATH = Path(licenses.__file__).with_name("env_license_vectors.json")
PACKAGE_DIGEST = "sha256:" + ("d" * 64)
ARCHIVE_SHA256 = "sha256:" + ("e" * 64)
OBJECT_KEY = "harness-releases/env-hub/pkg.tar.gz"


def _load_vectors_document() -> dict:
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


VECTORS_DOCUMENT = _load_vectors_document()
VECTORS = VECTORS_DOCUMENT["vectors"]


def _vector_id(vector: dict) -> str:
    data_label = ",".join(vector["data"]) if vector["data"] else "none"
    return f"{vector['package'] or '<empty>'}+[{data_label}]->{vector['hosting']}"


@pytest.fixture
def publisher(organization) -> Publisher:
    return Publisher.objects.create(
        handle="futureagi-license-test",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name="Future AGI License Test",
        tier=Publisher.Tier.OFFICIAL,
    )


@pytest.fixture
def public_entry(publisher) -> EnvHubEntry:
    return EnvHubEntry.objects.create(
        publisher=publisher,
        name="license-public-env",
        visibility=EnvHubVisibility.PUBLIC,
        title="License Public Env",
    )


@pytest.fixture
def private_entry(publisher, organization) -> EnvHubEntry:
    return EnvHubEntry.objects.create(
        publisher=publisher,
        name="license-private-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=organization,
        title="License Private Env",
    )


def _version_kwargs(entry: EnvHubEntry, **overrides) -> dict:
    defaults = {
        "entry": entry,
        "version": "1.0.0",
        "semver_key": "000001.000000.000000",
        "packaging_kind": EnvHubVersion.Packaging.RELEASE_PAIR,
        "runtime_kind": "release_pair_world",
        "license_spdx": KnownLicenseSpdx.APACHE_2_0.value,
        "commercial_safe": True,
        "byo_only": False,
        "domain": "enterprise",
        "answer_exposure": EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM,
    }
    defaults.update(overrides)
    return defaults


def test_vectors_contract_metadata_and_table_coverage():
    assert VECTORS_DOCUMENT["schema"] == "futureagi.env-license-vectors.v1"
    assert len(VECTORS) == 25
    assert set(VECTORS_DOCUMENT["hosting_values"].keys()) == {
        hosting.value for hosting in LicenseHosting
    }

    referenced_spdx = set()
    for vector in VECTORS:
        referenced_spdx.add(vector["package"])
        referenced_spdx.update(vector["data"])

    for known_spdx in KnownLicenseSpdx:
        assert known_spdx.value in LICENSE_TABLE
        assert known_spdx.value in referenced_spdx


@pytest.mark.parametrize("vector", VECTORS, ids=_vector_id)
def test_evaluate_licenses_matches_every_contract_vector(vector: dict):
    expected_hosting = LicenseHosting(vector["hosting"])
    decision = evaluate_licenses(vector["package"], vector["data"])

    assert isinstance(decision, LicenseDecision)
    assert decision.hosting is expected_hosting
    assert decision.notice_required is vector["notice_required"]
    assert decision.forks_keep_licence is vector["forks_keep_licence"]
    assert decision.commercial_safe is (expected_hosting is LicenseHosting.HOSTED)
    assert decision.byo_only is (expected_hosting is LicenseHosting.BYO_ONLY)
    assert decision.allowed_public is (expected_hosting is LicenseHosting.HOSTED)
    assert decision.allowed_private is (
        expected_hosting in (LicenseHosting.HOSTED, LicenseHosting.PRIVATE)
    )

    if expected_hosting is LicenseHosting.BYO_ONLY:
        assert decision.error_code is LicenseErrorCode.LICENSE_BYO_ONLY
    elif expected_hosting is LicenseHosting.REFUSED:
        assert decision.error_code is LicenseErrorCode.LICENSE_UNVERIFIED
    else:
        assert decision.error_code is None


@pytest.mark.parametrize(
    ("spdx", "expected_class", "expected_hosting", "notice", "forks"),
    [
        (
            KnownLicenseSpdx.APACHE_2_0,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (KnownLicenseSpdx.MIT, LicenseClass.OPEN, LicenseHosting.HOSTED, True, False),
        (
            KnownLicenseSpdx.BSD_2_CLAUSE,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.BSD_3_CLAUSE,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (KnownLicenseSpdx.ISC, LicenseClass.OPEN, LicenseHosting.HOSTED, True, False),
        (
            KnownLicenseSpdx.CC0_1_0,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.CC_BY_4_0,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.CDLA_PERMISSIVE_2_0,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.ODC_BY_1_0,
            LicenseClass.OPEN,
            LicenseHosting.HOSTED,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.CC_BY_SA_4_0,
            LicenseClass.SHARE_ALIKE,
            LicenseHosting.HOSTED,
            True,
            True,
        ),
        (
            KnownLicenseSpdx.ODBL_1_0,
            LicenseClass.SHARE_ALIKE,
            LicenseHosting.HOSTED,
            True,
            True,
        ),
        (
            KnownLicenseSpdx.PROPRIETARY,
            LicenseClass.PROPRIETARY,
            LicenseHosting.PRIVATE,
            False,
            False,
        ),
        (
            KnownLicenseSpdx.CC_BY_NC_4_0,
            LicenseClass.NON_COMMERCIAL,
            LicenseHosting.BYO_ONLY,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.CC_BY_NC_SA_4_0,
            LicenseClass.NON_COMMERCIAL,
            LicenseHosting.BYO_ONLY,
            True,
            False,
        ),
        (
            KnownLicenseSpdx.CC_BY_ND_4_0,
            LicenseClass.NO_DERIVATIVES,
            LicenseHosting.REFUSED,
            False,
            False,
        ),
    ],
)
def test_classify_license_covers_every_closed_table_entry(
    spdx: KnownLicenseSpdx,
    expected_class: LicenseClass,
    expected_hosting: LicenseHosting,
    notice: bool,
    forks: bool,
):
    rule = classify_license(spdx.value)
    assert rule.license_class is expected_class
    assert rule.hosting is expected_hosting
    assert rule.notice_required is notice
    assert rule.forks_keep_licence is forks


@pytest.mark.parametrize(
    "unknown_spdx",
    [
        UnknownLicenseSpdx.EMPTY.value,
        UnknownLicenseSpdx.UNVERIFIED.value,
        UnknownLicenseSpdx.NOASSERTION.value,
        "GPL-3.0-only",
        "AGPL-3.0-only",
        "mit",
        " MIT ",
        "Apache-2.0 OR MIT",
        None,
        123,
    ],
)
def test_classify_license_fails_closed_for_unlisted_and_invalid_values(unknown_spdx):
    rule = classify_license(unknown_spdx)
    assert rule.license_class is LicenseClass.UNKNOWN
    assert rule.hosting is LicenseHosting.REFUSED
    assert rule.notice_required is False
    assert rule.forks_keep_licence is False

    decision = evaluate_licenses(unknown_spdx)
    assert decision.hosting is LicenseHosting.REFUSED
    assert decision.commercial_safe is False
    assert decision.byo_only is False
    assert decision.allowed_public is False
    assert decision.allowed_private is False
    assert decision.error_code is LicenseErrorCode.LICENSE_UNVERIFIED


def test_license_table_is_immutable():
    with pytest.raises(TypeError):
        LICENSE_TABLE["GPL-3.0-only"] = classify_license(KnownLicenseSpdx.MIT.value)  # type: ignore[index]


def test_visibility_checks_and_error_codes():
    hosted = evaluate_licenses(KnownLicenseSpdx.MIT.value)
    assert hosted.allows_visibility(EnvHubVisibility.PUBLIC) is True
    assert hosted.allows_visibility(EnvHubVisibility.PRIVATE) is True
    assert hosted.error_for_visibility(EnvHubVisibility.PUBLIC) is None
    assert hosted.error_for_visibility(EnvHubVisibility.PRIVATE) is None
    assert hosted.allows_visibility("unknown") is False  # type: ignore[arg-type]
    assert (
        hosted.error_for_visibility("unknown")  # type: ignore[arg-type]
        is LicenseErrorCode.LICENSE_UNVERIFIED
    )

    proprietary = evaluate_licenses(KnownLicenseSpdx.PROPRIETARY.value)
    assert proprietary.allows_visibility(EnvHubVisibility.PUBLIC) is False
    assert proprietary.allows_visibility(EnvHubVisibility.PRIVATE) is True
    assert (
        proprietary.error_for_visibility(EnvHubVisibility.PUBLIC)
        is LicenseErrorCode.LICENSE_PRIVATE_ONLY
    )
    assert proprietary.error_for_visibility(EnvHubVisibility.PRIVATE) is None

    byo_only = evaluate_licenses(
        KnownLicenseSpdx.MIT.value, [KnownLicenseSpdx.CC_BY_NC_4_0.value]
    )
    assert byo_only.allows_visibility(EnvHubVisibility.PUBLIC) is False
    assert byo_only.allows_visibility(EnvHubVisibility.PRIVATE) is False
    assert (
        byo_only.error_for_visibility(EnvHubVisibility.PUBLIC)
        is LicenseErrorCode.LICENSE_BYO_ONLY
    )
    assert (
        byo_only.error_for_visibility(EnvHubVisibility.PRIVATE)
        is LicenseErrorCode.LICENSE_BYO_ONLY
    )

    no_derivatives = evaluate_licenses(KnownLicenseSpdx.CC_BY_ND_4_0.value)
    assert no_derivatives.allows_visibility(EnvHubVisibility.PUBLIC) is False
    assert no_derivatives.allows_visibility(EnvHubVisibility.PRIVATE) is False
    assert (
        no_derivatives.error_for_visibility(EnvHubVisibility.PUBLIC)
        is LicenseErrorCode.LICENSE_UNVERIFIED
    )
    assert (
        no_derivatives.error_for_visibility(EnvHubVisibility.PRIVATE)
        is LicenseErrorCode.LICENSE_UNVERIFIED
    )


def test_extract_and_evaluate_dict_data_licenses():
    data_entries = [
        {
            "spdx": KnownLicenseSpdx.CC_BY_4_0.value,
            "holder": "Upstream Authors",
            "source_url": "https://example.org/dataset",
            "attribution": "Dataset by Upstream Authors, CC BY 4.0.",
        },
        {
            "spdx": KnownLicenseSpdx.CC_BY_SA_4_0.value,
            "holder": "Community Contributors",
            "source_url": "https://example.org/sa",
            "attribution": "CC BY-SA 4.0.",
        },
    ]
    assert extract_data_license_spdx(data_entries) == (
        KnownLicenseSpdx.CC_BY_4_0.value,
        KnownLicenseSpdx.CC_BY_SA_4_0.value,
    )

    decision = evaluate_licenses(KnownLicenseSpdx.APACHE_2_0.value, data_entries)
    assert decision.hosting is LicenseHosting.HOSTED
    assert decision.notice_required is True
    assert decision.forks_keep_licence is True
    assert decision.commercial_safe is True
    assert decision.byo_only is False
    assert decision.error_code is None


@pytest.mark.parametrize(
    "bad_entry",
    [
        {"holder": "Missing SPDX"},
        {"spdx": ""},
        {"spdx": None},
        {"spdx": 42},
        123,
        None,
    ],
)
def test_malformed_data_license_entry_fails_closed(bad_entry):
    decision = evaluate_licenses(KnownLicenseSpdx.MIT.value, [bad_entry])
    assert decision.hosting is LicenseHosting.REFUSED
    assert decision.notice_required is False
    assert decision.forks_keep_licence is False
    assert decision.error_code is LicenseErrorCode.LICENSE_UNVERIFIED


def test_bare_string_data_licenses_raises_type_error():
    with pytest.raises(TypeError):
        evaluate_licenses(KnownLicenseSpdx.MIT.value, KnownLicenseSpdx.CC_BY_4_0.value)


def test_share_alike_combined_with_proprietary_and_refused():
    private_share_alike = evaluate_licenses(
        KnownLicenseSpdx.CC_BY_SA_4_0.value,
        [KnownLicenseSpdx.PROPRIETARY.value],
    )
    assert private_share_alike.hosting is LicenseHosting.PRIVATE
    assert private_share_alike.notice_required is True
    assert private_share_alike.forks_keep_licence is True
    assert private_share_alike.commercial_safe is False
    assert private_share_alike.allowed_public is False
    assert private_share_alike.allowed_private is True
    assert private_share_alike.error_code is None

    refused_share_alike = evaluate_licenses(
        KnownLicenseSpdx.CC_BY_SA_4_0.value,
        [UnknownLicenseSpdx.UNVERIFIED.value],
    )
    assert refused_share_alike.hosting is LicenseHosting.REFUSED
    assert refused_share_alike.notice_required is False
    assert refused_share_alike.forks_keep_licence is False
    assert refused_share_alike.error_code is LicenseErrorCode.LICENSE_UNVERIFIED


@pytest.mark.django_db
@pytest.mark.parametrize("spdx", list(KnownLicenseSpdx), ids=lambda item: item.value)
def test_every_known_license_row_against_db_constraints(
    public_entry: EnvHubEntry,
    private_entry: EnvHubEntry,
    spdx: KnownLicenseSpdx,
):
    decision = evaluate_licenses(spdx.value)

    if decision.hosting is LicenseHosting.REFUSED:
        assert decision.allowed_public is False
        assert decision.allowed_private is False
        assert decision.error_code is LicenseErrorCode.LICENSE_UNVERIFIED
        return

    entry = (
        private_entry if decision.hosting is LicenseHosting.PRIVATE else public_entry
    )

    if decision.byo_only:
        created = EnvHubVersion.objects.create(
            **_version_kwargs(
                entry,
                version="1.0.0",
                semver_key="000001.000000.000000",
                license_spdx=spdx.value,
                commercial_safe=decision.commercial_safe,
                byo_only=decision.byo_only,
                object_key="",
            )
        )
        assert created.byo_only is True
        assert created.commercial_safe is False
        assert created.object_key == ""

        with pytest.raises(IntegrityError, match="envhub_version_byo_has_no_bytes"):
            with transaction.atomic():
                EnvHubVersion.objects.create(
                    **_version_kwargs(
                        entry,
                        version="1.0.1",
                        semver_key="000001.000000.000001",
                        license_spdx=spdx.value,
                        commercial_safe=False,
                        byo_only=True,
                        object_key=OBJECT_KEY,
                        package_digest=PACKAGE_DIGEST,
                        archive_sha256=ARCHIVE_SHA256,
                    )
                )

        with pytest.raises(IntegrityError, match="envhub_version_byo_has_no_bytes"):
            with transaction.atomic():
                EnvHubVersion.objects.create(
                    **_version_kwargs(
                        entry,
                        version="1.0.2",
                        semver_key="000001.000000.000002",
                        license_spdx=spdx.value,
                        commercial_safe=True,
                        byo_only=True,
                        object_key="",
                    )
                )
        return

    without_bytes = EnvHubVersion.objects.create(
        **_version_kwargs(
            entry,
            version="1.0.0",
            semver_key="000001.000000.000000",
            license_spdx=spdx.value,
            commercial_safe=decision.commercial_safe,
            byo_only=decision.byo_only,
            object_key="",
        )
    )
    assert without_bytes.license_spdx == spdx.value
    assert without_bytes.commercial_safe is decision.commercial_safe
    assert without_bytes.byo_only is False

    with_bytes = EnvHubVersion.objects.create(
        **_version_kwargs(
            entry,
            version="1.0.1",
            semver_key="000001.000000.000001",
            license_spdx=spdx.value,
            commercial_safe=decision.commercial_safe,
            byo_only=decision.byo_only,
            object_key=OBJECT_KEY,
            package_digest=PACKAGE_DIGEST,
            archive_sha256=ARCHIVE_SHA256,
        )
    )
    assert with_bytes.object_key == OBJECT_KEY


@pytest.mark.django_db
@pytest.mark.parametrize(
    "unknown_spdx",
    list(UnknownLicenseSpdx),
    ids=lambda item: item.value or "<empty>",
)
def test_unknown_license_rows_rejected_by_service_and_db_constraint(
    public_entry: EnvHubEntry,
    unknown_spdx: UnknownLicenseSpdx,
):
    decision = evaluate_licenses(unknown_spdx.value)
    assert decision.hosting is LicenseHosting.REFUSED
    assert decision.error_code is LicenseErrorCode.LICENSE_UNVERIFIED

    with pytest.raises(IntegrityError, match="envhub_version_license_known"):
        with transaction.atomic():
            EnvHubVersion.objects.create(
                **_version_kwargs(
                    public_entry,
                    license_spdx=unknown_spdx.value,
                    commercial_safe=decision.commercial_safe,
                    byo_only=decision.byo_only,
                )
            )


@pytest.mark.django_db
@pytest.mark.parametrize("vector", VECTORS, ids=_vector_id)
def test_every_contract_vector_against_db_constraints(
    public_entry: EnvHubEntry,
    private_entry: EnvHubEntry,
    vector: dict,
):
    package_spdx = vector["package"]
    data_spdx = vector["data"]
    decision = evaluate_licenses(package_spdx, data_spdx)
    data_payload = [{"spdx": spdx} for spdx in data_spdx]

    if package_spdx in UnknownLicenseSpdx.values:
        assert decision.hosting is LicenseHosting.REFUSED
        with pytest.raises(IntegrityError, match="envhub_version_license_known"):
            with transaction.atomic():
                EnvHubVersion.objects.create(
                    **_version_kwargs(
                        public_entry,
                        license_spdx=package_spdx,
                        data_licenses=data_payload,
                        commercial_safe=decision.commercial_safe,
                        byo_only=decision.byo_only,
                    )
                )
        return

    if decision.hosting is LicenseHosting.REFUSED:
        assert decision.allowed_public is False
        assert decision.allowed_private is False
        assert decision.error_code is LicenseErrorCode.LICENSE_UNVERIFIED
        return

    entry = (
        private_entry if decision.hosting is LicenseHosting.PRIVATE else public_entry
    )

    if decision.byo_only:
        created = EnvHubVersion.objects.create(
            **_version_kwargs(
                entry,
                version="1.0.0",
                semver_key="000001.000000.000000",
                license_spdx=package_spdx,
                data_licenses=data_payload,
                commercial_safe=decision.commercial_safe,
                byo_only=decision.byo_only,
                object_key="",
            )
        )
        assert created.byo_only is True
        assert created.commercial_safe is False

        with pytest.raises(IntegrityError, match="envhub_version_byo_has_no_bytes"):
            with transaction.atomic():
                EnvHubVersion.objects.create(
                    **_version_kwargs(
                        entry,
                        version="1.0.1",
                        semver_key="000001.000000.000001",
                        license_spdx=package_spdx,
                        data_licenses=data_payload,
                        commercial_safe=False,
                        byo_only=True,
                        object_key=OBJECT_KEY,
                        package_digest=PACKAGE_DIGEST,
                        archive_sha256=ARCHIVE_SHA256,
                    )
                )

        with pytest.raises(IntegrityError, match="envhub_version_byo_has_no_bytes"):
            with transaction.atomic():
                EnvHubVersion.objects.create(
                    **_version_kwargs(
                        entry,
                        version="1.0.2",
                        semver_key="000001.000000.000002",
                        license_spdx=package_spdx,
                        data_licenses=data_payload,
                        commercial_safe=True,
                        byo_only=True,
                        object_key="",
                    )
                )
        return

    created = EnvHubVersion.objects.create(
        **_version_kwargs(
            entry,
            version="1.0.0",
            semver_key="000001.000000.000000",
            license_spdx=package_spdx,
            data_licenses=data_payload,
            commercial_safe=decision.commercial_safe,
            byo_only=decision.byo_only,
            object_key=OBJECT_KEY,
            package_digest=PACKAGE_DIGEST,
            archive_sha256=ARCHIVE_SHA256,
        )
    )
    assert created.license_spdx == package_spdx
    assert created.data_licenses == data_payload
    assert created.commercial_safe is decision.commercial_safe
    assert created.byo_only is False
