"""Contract tests for the Environment Hub pull response schema and sample."""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from django.test import override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.serializers.env_hub import (
    EnvHubPullResponseSerializer,
    serialize_pull_result,
)
from simulate.services import env_hub, harness_releases, harness_storage
from simulate.services.env_hub.publishing import (
    OFFICIAL_PUBLISHER_HANDLE,
    PULL_URL_TTL_SECONDS,
    PullResult,
    ensure_official_publisher,
    publish_version,
    yank_hub_version,
)

SCHEMA_PATH = Path(env_hub.__file__).with_name("env-hub-pull.v1.schema.json")
SAMPLE_PATH = Path(env_hub.__file__).parent / "sample" / "env-hub-pull.sample.json"
DRAFT_2020_12_URI = "https://json-schema.org/draft/2020-12/schema"
PULL_SCHEMA_ID = "futureagi.env-hub-pull.v1"


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _load_sample() -> dict[str, Any]:
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


def _pull_validator() -> Draft202012Validator:
    return Draft202012Validator(_load_schema(), format_checker=FormatChecker())


def _pull_url(handle: str, name: str) -> str:
    return f"/simulate/api/hub/environments/{handle}/{name}/pull/"


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _assert_all_objects_closed(node: Any, path: str = "$") -> None:
    if isinstance(node, dict):
        node_type = node.get("type")
        is_object = node_type == "object" or (
            isinstance(node_type, list) and "object" in node_type
        )
        if is_object:
            assert node.get("additionalProperties") is False, (
                f"Schema object at {path} must set additionalProperties to false"
            )
        for key, value in node.items():
            _assert_all_objects_closed(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _assert_all_objects_closed(item, f"{path}[{index}]")


def _assert_matches_pull_contract(
    payload: dict[str, Any],
    sample: dict[str, Any],
) -> None:
    _pull_validator().validate(payload)
    assert EnvHubPullResponseSerializer(data=payload).is_valid()
    assert set(payload.keys()) == set(sample.keys())
    assert set(payload["urls"].keys()) == set(sample["urls"].keys())
    assert set(payload["digests"].keys()) == set(sample["digests"].keys())
    assert "downloads" not in payload
    assert "package" not in payload["urls"]


def _create_organization_and_workspace(prefix: str) -> tuple[Organization, Workspace]:
    organization = Organization.objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:6]}",
        display_name=f"{prefix} Org",
    )
    workspace = Workspace.objects.create(
        organization=organization,
        name="Default",
        is_default=True,
    )
    return organization, workspace


def _create_publisher(organization: Organization, *, handle: str) -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name=f"{handle.title()} Labs",
        tier=Publisher.Tier.COMMUNITY,
        website=f"https://{handle}.example.com",
    )


def _create_release_set(
    *,
    organization: Organization | None,
    workspace: Workspace | None,
    name: str,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease, HarnessSuiteRelease]:
    environment_digest = _digest(f"environment:{name}")
    full_suite_digest = _digest(f"full-suite:{name}")
    public_suite_digest = _digest(f"public-suite:{name}")
    owner_segment = str(organization.id) if organization is not None else "system"

    with harness_releases.owned_by_organization(organization):
        environment_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            digest=environment_digest,
            name=name,
            object_key=(
                f"harness-releases/{owner_segment}/environment/"
                f"{environment_digest.removeprefix('sha256:')}.tar.gz"
            ),
            manifest={"name": name},
            tools=[],
            policy={},
        )
        full_suite_release = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            digest=full_suite_digest,
            name=f"{name}_base",
            environment=environment_release,
            object_key=(
                f"harness-releases/{owner_segment}/suite/"
                f"{full_suite_digest.removeprefix('sha256:')}.tar.gz"
            ),
            manifest={"name": f"{name}_base"},
            personas=[],
            splits={"train-001": "train", "train-002": "train", "test-001": "test"},
        )
        public_suite_release = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            digest=public_suite_digest,
            name=f"{name}_public",
            environment=environment_release,
            object_key=(
                f"harness-releases/{owner_segment}/suite/"
                f"{public_suite_digest.removeprefix('sha256:')}.tar.gz"
            ),
            manifest={"name": f"{name}_public"},
            personas=[],
            splits={"train-001": "train", "train-002": "train"},
        )
    return environment_release, full_suite_release, public_suite_release


def _create_pullable_version(
    *,
    publisher: Publisher,
    name: str,
    visibility: EnvHubVisibility,
    owner_org: Organization | None,
    owner_workspace: Workspace | None,
    environment_release: HarnessEnvironmentRelease,
    full_suite_release: HarnessSuiteRelease,
    public_suite_release: HarnessSuiteRelease,
    packaging_kind: EnvHubPackaging,
    runtime_kind: str,
    answer_exposure: EnvHubAnswerExposure,
    package_digest: str,
    archive_sha256: str,
    object_key: str,
    version_number: str = "1.0.0",
    publish_via_service: bool = True,
) -> tuple[EnvHubEntry, EnvHubVersion]:
    now = timezone.now()
    with harness_releases.owned_by_organization(owner_org):
        entry = EnvHubEntry.no_workspace_objects.create(
            publisher=publisher,
            name=name,
            visibility=visibility,
            owner_org=owner_org if visibility is EnvHubVisibility.PRIVATE else None,
            owner_workspace=(
                owner_workspace if visibility is EnvHubVisibility.PRIVATE else None
            ),
            title=name.replace("-", " ").title(),
            summary="Environment Hub pull contract test entry.",
            status=EnvHubEntryStatus.LISTED,
        )
        hub_version = EnvHubVersion.no_workspace_objects.create(
            entry=entry,
            version=version_number,
            semver_key=semver_key(version_number),
            package_digest=package_digest,
            archive_sha256=archive_sha256,
            packaging_kind=packaging_kind,
            runtime_kind=runtime_kind,
            license_spdx="Apache-2.0",
            license_notice="Licensed under Apache-2.0.",
            data_licenses=[],
            commercial_safe=True,
            byo_only=False,
            domain="operations_simulation",
            modalities=["text", "tools"],
            task_count=3,
            split_counts={"train": 2, "test": 1},
            certification_status=EnvHubCertification.CERTIFIED,
            answer_exposure=answer_exposure,
            withheld_globs=(
                ["src/parcel_desk/held/**"]
                if answer_exposure is EnvHubAnswerExposure.WITHHELD
                else []
            ),
            preview={"tasks": []},
            environment_release=environment_release,
            suite_release=full_suite_release,
            public_suite_release=public_suite_release,
            environment_digest=environment_release.digest,
            suite_digest=full_suite_release.digest,
            object_key=object_key,
            certified_at=now,
            published_at=None if publish_via_service else now,
        )

    if publish_via_service:
        publish_version(hub_version)
        entry.refresh_from_db()
        hub_version.refresh_from_db()
    else:
        entry.latest_version = hub_version
        entry.save(update_fields=["latest_version", "updated_at"])
    return entry, hub_version


@pytest.fixture
def signed_pull_urls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, timedelta]]:
    calls: list[tuple[str, timedelta]] = []

    def _fake_presign(
        key: str, *, expires: timedelta = timedelta(seconds=PULL_URL_TTL_SECONDS)
    ) -> str:
        calls.append((key, expires))
        return (
            f"https://storage.futureagi.example/{key}"
            f"?X-Amz-Expires={int(expires.total_seconds())}"
        )

    monkeypatch.setattr(harness_storage, "presigned_private_url", _fake_presign)
    return calls


def test_pull_schema_is_valid_draft_2020_12_and_closed() -> None:
    assert SCHEMA_PATH.is_file(), f"Missing schema file at {SCHEMA_PATH}"
    schema = _load_schema()
    Draft202012Validator.check_schema(schema)

    assert schema["$schema"] == DRAFT_2020_12_URI
    assert schema["$id"] == PULL_SCHEMA_ID
    assert schema["type"] == "object"
    _assert_all_objects_closed(schema)


def test_pull_sample_validates_against_schema_with_format_checker() -> None:
    assert SAMPLE_PATH.is_file(), f"Missing sample file at {SAMPLE_PATH}"
    sample = _load_sample()
    _pull_validator().validate(sample)


def test_serialize_pull_result_matches_committed_sample() -> None:
    sample = _load_sample()
    publisher = Publisher(handle=sample["handle"])
    entry = EnvHubEntry(publisher=publisher, name=sample["name"])
    version = EnvHubVersion(entry=entry, version=sample["version"])
    pull_result = PullResult(
        version=version,
        environment_url=sample["urls"]["environment"],
        suite_url=sample["urls"]["suite"],
        expires_in=sample["expires_in"],
        expires_at=datetime.fromisoformat(sample["expires_at"].replace("Z", "+00:00")),
        environment_digest=sample["digests"]["environment_digest"],
        suite_digest=sample["digests"]["suite_digest"],
        package_digest=sample["digests"]["package_digest"],
        archive_sha256=sample["digests"]["archive_sha256"],
        yanked=sample["yanked"],
        yanked_reason=sample["yanked_reason"],
        warning=sample["warning"],
    )

    serialized = serialize_pull_result(pull_result)
    assert serialized == sample
    _assert_matches_pull_contract(serialized, sample)


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_pull_endpoint_standard_packaged_version_matches_contract(
    signed_pull_urls: list[tuple[str, timedelta]],
) -> None:
    sample = _load_sample()
    organization, workspace = _create_organization_and_workspace("PullContractStd")
    publisher = _create_publisher(organization, handle="pullstd")
    environment_release, full_suite_release, public_suite_release = _create_release_set(
        organization=organization,
        workspace=workspace,
        name="pull_contract_std",
    )
    raw_package_key = f"harness-releases/{organization.id}/env-hub-packages/raw.tar.gz"
    _, hub_version = _create_pullable_version(
        publisher=publisher,
        name="parcel-desk",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=organization,
        owner_workspace=workspace,
        environment_release=environment_release,
        full_suite_release=full_suite_release,
        public_suite_release=public_suite_release,
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL,
        runtime_kind="env_package_world",
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        package_digest=_digest("pkg:pullstd:parcel-desk:1.0.0"),
        archive_sha256=_digest("archive:pullstd:parcel-desk:1.0.0"),
        object_key=raw_package_key,
    )

    client = _member_client(organization, workspace)
    response = client.post(_pull_url("pullstd", "parcel-desk"), {}, format="json")
    assert response.status_code == status.HTTP_200_OK, response.json()

    payload = response.json()
    _assert_matches_pull_contract(payload, sample)
    assert payload["ref"] == "@pullstd/parcel-desk"
    assert payload["yanked"] is False
    assert payload["yanked_reason"] == ""
    assert payload["warning"] is None
    assert payload["digests"]["environment_digest"] == environment_release.digest
    assert payload["digests"]["suite_digest"] == public_suite_release.digest
    assert payload["digests"]["suite_digest"] != full_suite_release.digest
    assert payload["digests"]["package_digest"] == hub_version.package_digest
    assert payload["digests"]["archive_sha256"] == hub_version.archive_sha256
    assert signed_pull_urls == [
        (environment_release.object_key, timedelta(seconds=PULL_URL_TTL_SECONDS)),
        (public_suite_release.object_key, timedelta(seconds=PULL_URL_TTL_SECONDS)),
    ]


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_pull_endpoint_yanked_pinned_version_matches_contract(
    signed_pull_urls: list[tuple[str, timedelta]],
) -> None:
    sample = _load_sample()
    organization, workspace = _create_organization_and_workspace("PullContractYank")
    publisher = _create_publisher(organization, handle="pullyank")
    environment_release, full_suite_release, public_suite_release = _create_release_set(
        organization=organization,
        workspace=workspace,
        name="pull_contract_yank",
    )
    entry, _ = _create_pullable_version(
        publisher=publisher,
        name="yanked-desk",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=organization,
        owner_workspace=workspace,
        environment_release=environment_release,
        full_suite_release=full_suite_release,
        public_suite_release=public_suite_release,
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL,
        runtime_kind="env_package_world",
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        package_digest=_digest("pkg:pullyank:yanked-desk:1.0.0"),
        archive_sha256=_digest("archive:pullyank:yanked-desk:1.0.0"),
        object_key=f"harness-releases/{organization.id}/env-hub-packages/yank.tar.gz",
    )
    yank_hub_version(entry, version_str="1.0.0", reason="Use 1.1.0 instead")

    client = _member_client(organization, workspace)
    response = client.post(
        _pull_url("pullyank", "yanked-desk"),
        {"version": "1.0.0"},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()

    payload = response.json()
    _assert_matches_pull_contract(payload, sample)
    assert payload["yanked"] is True
    assert payload["yanked_reason"] == "Use 1.1.0 instead"
    assert payload["warning"] == "Version 1.0.0 was yanked: Use 1.1.0 instead"
    assert signed_pull_urls == [
        (environment_release.object_key, timedelta(seconds=PULL_URL_TTL_SECONDS)),
        (public_suite_release.object_key, timedelta(seconds=PULL_URL_TTL_SECONDS)),
    ]


@pytest.mark.django_db
@override_settings(ENV_HUB_PRIVATE_PUBLISH=True, ENV_HUB_PUBLIC_PUBLISH=False)
def test_pull_endpoint_official_release_pair_matches_contract(
    signed_pull_urls: list[tuple[str, timedelta]],
) -> None:
    sample = _load_sample()
    organization, workspace = _create_organization_and_workspace("PullContractOff")
    official_publisher = ensure_official_publisher()
    environment_release, full_suite_release, public_suite_release = _create_release_set(
        organization=None,
        workspace=None,
        name="pull_contract_official",
    )
    _create_pullable_version(
        publisher=official_publisher,
        name="official-desk",
        visibility=EnvHubVisibility.PUBLIC,
        owner_org=None,
        owner_workspace=None,
        environment_release=environment_release,
        full_suite_release=full_suite_release,
        public_suite_release=public_suite_release,
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        package_digest="",
        archive_sha256="",
        object_key="",
        publish_via_service=False,
    )

    client = _member_client(organization, workspace)
    response = client.post(
        _pull_url(OFFICIAL_PUBLISHER_HANDLE, "official-desk"),
        {},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()

    payload = response.json()
    _assert_matches_pull_contract(payload, sample)
    assert payload["ref"] == f"@{OFFICIAL_PUBLISHER_HANDLE}/official-desk"
    assert payload["digests"]["environment_digest"] == environment_release.digest
    assert payload["digests"]["suite_digest"] == public_suite_release.digest
    assert payload["digests"]["package_digest"] == ""
    assert payload["digests"]["archive_sha256"] == ""
    assert signed_pull_urls == [
        (environment_release.object_key, timedelta(seconds=PULL_URL_TTL_SECONDS)),
        (public_suite_release.object_key, timedelta(seconds=PULL_URL_TTL_SECONDS)),
    ]


def _with_extra_downloads_key(payload: dict[str, Any]) -> dict[str, Any]:
    payload["downloads"] = {
        "environment": {"url": payload["urls"]["environment"]},
        "public_suite": {"url": payload["urls"]["suite"]},
    }
    return payload


def _with_extra_urls_package_key(payload: dict[str, Any]) -> dict[str, Any]:
    payload["urls"]["package"] = "https://storage.futureagi.example/package.tar.gz"
    return payload


def _with_missing_urls_suite(payload: dict[str, Any]) -> dict[str, Any]:
    del payload["urls"]["suite"]
    return payload


def _with_missing_digests_suite_digest(payload: dict[str, Any]) -> dict[str, Any]:
    del payload["digests"]["suite_digest"]
    return payload


def _with_malformed_environment_digest(payload: dict[str, Any]) -> dict[str, Any]:
    payload["digests"]["environment_digest"] = "md5:1234"
    return payload


def _with_empty_environment_digest(payload: dict[str, Any]) -> dict[str, Any]:
    payload["digests"]["environment_digest"] = ""
    return payload


def _with_malformed_package_digest(payload: dict[str, Any]) -> dict[str, Any]:
    payload["digests"]["package_digest"] = "sha256:not-a-valid-digest"
    return payload


def _with_malformed_archive_sha256(payload: dict[str, Any]) -> dict[str, Any]:
    payload["digests"]["archive_sha256"] = "not-a-digest"
    return payload


def _with_string_expires_in(payload: dict[str, Any]) -> dict[str, Any]:
    payload["expires_in"] = "600"
    return payload


def _with_float_expires_in(payload: dict[str, Any]) -> dict[str, Any]:
    payload["expires_in"] = 600.5
    return payload


def _with_bool_expires_in(payload: dict[str, Any]) -> dict[str, Any]:
    payload["expires_in"] = True
    return payload


def _with_zero_expires_in(payload: dict[str, Any]) -> dict[str, Any]:
    payload["expires_in"] = 0
    return payload


def _with_extra_withheld_globs(payload: dict[str, Any]) -> dict[str, Any]:
    payload["withheld_globs"] = ["src/parcel_desk/held/**"]
    return payload


def _with_extra_private_key(payload: dict[str, Any]) -> dict[str, Any]:
    payload["private"] = True
    return payload


def _with_extra_test_task_ids(payload: dict[str, Any]) -> dict[str, Any]:
    payload["test_task_ids"] = ["test-001"]
    return payload


def _with_extra_digests_key(payload: dict[str, Any]) -> dict[str, Any]:
    payload["digests"]["full_suite_digest"] = payload["digests"]["suite_digest"]
    return payload


@pytest.mark.parametrize(
    "mutator",
    [
        _with_extra_downloads_key,
        _with_extra_urls_package_key,
        _with_missing_urls_suite,
        _with_missing_digests_suite_digest,
        _with_malformed_environment_digest,
        _with_empty_environment_digest,
        _with_malformed_package_digest,
        _with_malformed_archive_sha256,
        _with_string_expires_in,
        _with_float_expires_in,
        _with_bool_expires_in,
        _with_zero_expires_in,
        _with_extra_withheld_globs,
        _with_extra_private_key,
        _with_extra_test_task_ids,
        _with_extra_digests_key,
    ],
    ids=lambda mutator: mutator.__name__.removeprefix("_with_"),
)
def test_pull_schema_rejects_invalid_payloads(
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    validator = _pull_validator()
    invalid_payload = mutator(copy.deepcopy(_load_sample()))
    with pytest.raises(ValidationError):
        validator.validate(invalid_payload)
