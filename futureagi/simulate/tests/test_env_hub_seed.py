"""Tests for the official Environment Hub manifest, publish_version(), and official seed."""

from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from omega_hub.models import Publisher
from omega_hub.services.refs import REF as OMEGA_HUB_REF_RE
from omega_hub.services.refs import semver_key
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessReleaseLock,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import (
    public_latest_versions,
    public_notice_entry,
    public_versions,
)
from simulate.serializers.env_hub import (
    CatalogDataSource,
    CatalogGroup,
    serialize_catalog,
    serialize_catalog_entry,
    validate_catalog_document,
)
from simulate.services import harness_releases as releases
from simulate.services import ready_environments as ready
from simulate.services.env_hub import publishing
from simulate.services.env_hub.licenses import KnownLicenseSpdx, LicenseErrorCode
from simulate.services.env_hub.publishing import (
    OFFICIAL_MANIFEST_PATH,
    OFFICIAL_MANIFEST_SCHEMA,
    OFFICIAL_NAME_OVERRIDES,
    OFFICIAL_PUBLISHER_HANDLE,
    EnvHubPublishError,
    ImmutableVersionReason,
    OfficialSourceKind,
    PublishErrorCode,
    SeedOfficialResult,
    SuiteDataSource,
    UnpublishedReason,
    ensure_official_publisher,
    load_official_manifest,
    official_hub_name,
    publish_version,
    read_suite_facts,
    register_hub_release,
    require_non_system_organization,
    seed_official,
    unpublish_version,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_SUITE,
    SOURCE_MODE_PINNED_ARCHIVE,
    VERIFICATION_MODE_BUNDLED_SUITE,
)
from simulate.tests.test_ready_environments import URL as READY_URL
from simulate.tests.test_ready_environments import _pack, _sealed

pytestmark = pytest.mark.django_db

READY_ENVIRONMENTS_PATH = (
    Path(__file__).resolve().parent.parent / "ready_environments.json"
)
PUBLIC_BENCHMARK_CATALOG_PATH = (
    Path(__file__).resolve().parent.parent
    / "services"
    / "public_benchmark_catalog.json"
)

XE21_UNCONFIRMED_NAMES = frozenset(
    {
        "math-500",
        "swe-rebench-v2",
        "swe-bench-verified",
        "ctf-security-bench",
    }
)
ALK_REPO_URL = "https://github.com/future-agi/agent-learning-kit"
MIT_DATA_BENCHMARK_NAMES = frozenset(
    {
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench",
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
        "reasoning-core-symbolic",
        "gsm8k",
    }
)


def _digest(seed_text: str) -> str:
    return "sha256:" + hashlib.sha256(seed_text.encode("utf-8")).hexdigest()


def _create_system_release_pair(
    *,
    env_name: str,
    suite_name: str,
    env_manifest: dict[str, Any] | None = None,
    suite_manifest: dict[str, Any] | None = None,
    splits: dict[str, str] | None = None,
    locked: bool = False,
    organization: Organization | None = None,
    digest_suffix: str = "",
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    env_digest = _digest(f"env:{env_name}:{organization}:{digest_suffix}")
    suite_digest = _digest(f"suite:{suite_name}:{organization}:{digest_suffix}")
    environment_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        digest=env_digest,
        name=env_name,
        object_key=f"harness-releases/test/env/{env_name}.tar.gz",
        manifest=env_manifest if env_manifest is not None else {"name": env_name},
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        digest=suite_digest,
        name=suite_name,
        environment=environment_release,
        object_key=f"harness-releases/test/suite/{suite_name}.tar.gz",
        manifest=(
            suite_manifest
            if suite_manifest is not None
            else {
                "name": suite_name,
                "scenarios": [
                    {"key": "task-1", "path": "scenarios/task-1", "origin": "base"},
                    {"key": "task-2", "path": "scenarios/task-2", "origin": "base"},
                ],
            }
        ),
        splits=splits,
    )
    if locked:
        lock_splits = splits or {"task-1": "train", "task-2": "test"}
        train_count = sum(1 for value in lock_splits.values() if value == "train")
        test_count = sum(1 for value in lock_splits.values() if value == "test")
        HarnessReleaseLock._base_manager.create(
            suite=suite_release,
            digest=_digest(f"lock:{suite_digest}"),
            document={
                "schema_version": "futureagi.ready-release-lock.v1",
                "environment": env_digest,
                "suite": suite_digest,
                "splits": lock_splits,
                "train": train_count,
                "test": test_count,
                "scorer": {"suite": suite_digest, "policy_profile": {}},
                "proof_sha256": "0" * 64,
            },
            locked_at=datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC),
        )
    return environment_release, suite_release


def _sample_official_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "source_kind": OfficialSourceKind.READY_ENVIRONMENT.value,
        "source_name": "retail",
        "name": "retail",
        "version": "1.0.0",
        "title": "Retail Customer Support",
        "summary": "Multi-turn retail support environment.",
        "packaging_kind": EnvHubVersion.Packaging.RELEASE_PAIR.value,
        "runtime_kind": "postgres_world",
        "domain": "retail",
        "modalities": ["text", "tools"],
        "package_license": {
            "spdx": "Apache-2.0",
            "holder": "Future AGI",
            "source_url": "https://github.com/future-agi/agent-learning-kit",
            "attribution": "Copyright Future AGI. Licensed under Apache-2.0.",
        },
        "data_licenses": [
            {
                "spdx": "Apache-2.0",
                "holder": "Future AGI",
                "source_url": "https://github.com/future-agi/agent-learning-kit",
                "attribution": "Retail scenarios by Future AGI, Apache-2.0.",
            }
        ],
        "license_notice": "Copyright Future AGI. Licensed under the Apache License, Version 2.0.",
        "answer_exposure": EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM.value,
        "confirmed_by": "Jane Doe",
        "confirmed_on": "2026-12-20",
    }
    row.update(overrides)
    return row


def _write_confirmed_official_manifest(tmp_path: Path) -> Path:
    document = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
    for entry in document["entries"]:
        if entry["name"] not in XE21_UNCONFIRMED_NAMES:
            entry["confirmed_by"] = "Jane Doe"
            entry["confirmed_on"] = "2026-12-20"
    manifest_path = tmp_path / "env_hub_official_confirmed.json"
    manifest_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return manifest_path


def _create_sealed_releases_for_manifest(manifest_path: Path) -> None:
    for row in load_official_manifest(manifest_path):
        if row.source_kind == OfficialSourceKind.READY_ENVIRONMENT:
            _create_system_release_pair(
                env_name=row.source_name,
                suite_name=f"{row.source_name}_base",
            )
        else:
            _create_system_release_pair(
                env_name=row.source_name,
                suite_name=f"{row.source_name}-suite",
                env_manifest={
                    "source": "public_benchmark",
                    "benchmark_id": row.source_name,
                    "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
                },
                suite_manifest={
                    "name": f"{row.source_name}-suite",
                    "source": "public_benchmark",
                    "benchmark_id": row.source_name,
                    "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
                    "scenarios": [
                        {
                            "key": "task-1",
                            "path": "scenarios/task-1",
                            "origin": "base",
                        },
                        {
                            "key": "task-2",
                            "path": "scenarios/task-2",
                            "origin": "base",
                        },
                    ],
                },
            )


def _write_manifest(
    tmp_path: Path,
    entries: list[dict[str, Any]],
    *,
    filename: str = "env_hub_official.json",
) -> Path:
    manifest_path = tmp_path / filename
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": OFFICIAL_MANIFEST_SCHEMA,
                "entries": entries,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return manifest_path


def _create_publisher(
    organization: Organization,
    *,
    handle: str = "acme-org",
    tier: str = Publisher.Tier.COMMUNITY,
    suspended_at: datetime | None = None,
    erased_at: datetime | None = None,
) -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=None if erased_at is not None else organization,
        display_name=handle.replace("-", " ").title(),
        website="https://example.com",
        tier=tier,
        suspended_at=suspended_at,
        erased_at=erased_at,
    )


def _create_version(
    entry: EnvHubEntry,
    *,
    version: str = "1.0.0",
    license_spdx: str = "Apache-2.0",
    data_licenses: list[dict[str, Any]] | None = None,
    commercial_safe: bool = True,
    byo_only: bool = False,
    environment_release: HarnessEnvironmentRelease | None = None,
    suite_release: HarnessSuiteRelease | None = None,
    public_suite_release: HarnessSuiteRelease | None = None,
    yanked_at: datetime | None = None,
) -> EnvHubVersion:
    return EnvHubVersion.objects.create(
        entry=entry,
        version=version,
        semver_key=semver_key(version),
        packaging_kind=EnvHubVersion.Packaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx=license_spdx,
        license_notice="Copyright Example. Licensed under Apache-2.0.",
        data_licenses=data_licenses if data_licenses is not None else [],
        commercial_safe=commercial_safe,
        byo_only=byo_only,
        domain="retail",
        modalities=["text", "tools"],
        answer_exposure=EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM,
        environment_release=environment_release,
        suite_release=suite_release,
        public_suite_release=public_suite_release,
        environment_digest=environment_release.digest if environment_release else "",
        suite_digest=suite_release.digest if suite_release else "",
        yanked_at=yanked_at,
    )


# --- 1. Official manifest structure, inventory, and name mapping ----------------------------


def test_committed_official_manifest_has_exact_31_rows_matching_sources_and_name_map():
    assert OFFICIAL_MANIFEST_PATH.is_file()
    raw = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert raw["schema_version"] == OFFICIAL_MANIFEST_SCHEMA

    rows = load_official_manifest(OFFICIAL_MANIFEST_PATH)
    assert len(rows) == 31

    ready_doc = json.loads(READY_ENVIRONMENTS_PATH.read_text(encoding="utf-8"))
    expected_ready_names = {entry["name"] for entry in ready_doc["environments"]}
    assert len(expected_ready_names) == 9

    benchmark_doc = json.loads(
        PUBLIC_BENCHMARK_CATALOG_PATH.read_text(encoding="utf-8")
    )
    expected_benchmark_ids = {entry["id"] for entry in benchmark_doc["benchmarks"]}
    assert len(expected_benchmark_ids) == 22

    ready_rows = [
        row for row in rows if row.source_kind == OfficialSourceKind.READY_ENVIRONMENT
    ]
    benchmark_rows = [
        row for row in rows if row.source_kind == OfficialSourceKind.PUBLIC_BENCHMARK
    ]
    assert len(ready_rows) == 9
    assert len(benchmark_rows) == 22
    assert {row.source_name for row in ready_rows} == expected_ready_names
    assert {row.source_name for row in benchmark_rows} == expected_benchmark_ids

    # Explicit name map: hr -> hr-operations, underscores -> hyphens; valid omega_hub refs.
    by_source = {row.source_name: row for row in ready_rows}
    assert by_source["hr"].name == "hr-operations"
    assert by_source["clinic_scheduling"].name == "clinic-scheduling"
    assert by_source["internal_it"].name == "internal-it"
    assert by_source["internal_knowledge"].name == "internal-knowledge"
    assert by_source["saas_subscriptions"].name == "saas-subscriptions"
    assert by_source["sales_intake"].name == "sales-intake"
    assert by_source["service_scheduling"].name == "service-scheduling"
    assert by_source["banking"].name == "banking"
    assert by_source["retail"].name == "retail"
    assert OFFICIAL_NAME_OVERRIDES["hr"] == "hr-operations"
    assert official_hub_name("hr") == "hr-operations"
    assert official_hub_name("clinic_scheduling") == "clinic-scheduling"

    for row in rows:
        assert "_" not in row.name
        assert OMEGA_HUB_REF_RE.fullmatch(f"{OFFICIAL_PUBLISHER_HANDLE}/{row.name}")

    # data_source, task_count, and split_counts are NEVER typed by hand in env_hub_official.json.
    for raw_entry in raw["entries"]:
        assert "data_source" not in raw_entry
        assert "task_count" not in raw_entry
        assert "split_counts" not in raw_entry

    # All 31 shipped rows stay unconfirmed until Legal signoff.
    for row in rows:
        assert row.confirmed_by is None
        assert row.confirmed_on is None

    # Every row whose adapter lives in agent-learning-kit declares Apache-2.0.
    alk_rows = [
        row
        for row in rows
        if row.package_license is not None
        and row.package_license.source_url == ALK_REPO_URL
    ]
    assert len(alk_rows) == 31
    for row in alk_rows:
        assert row.package_license is not None
        assert row.package_license.spdx == "Apache-2.0"
        assert "MIT" not in row.package_license.attribution
        assert (
            "Apache-2.0" in row.package_license.attribution
            or "Apache License, Version 2.0" in row.package_license.attribution
        )
    for row in benchmark_rows:
        assert row.package_license is not None
        assert "Apache-2.0" in row.package_license.attribution

    # Upstream MIT licence stays in data_licenses while notice covers both Apache-2.0 and MIT.
    by_name = {row.name: row for row in rows}
    for name in MIT_DATA_BENCHMARK_NAMES:
        row = by_name[name]
        assert [item.spdx for item in row.data_licenses] == ["MIT"]
        assert "Apache License, Version 2.0" in row.license_notice
        assert "MIT" in row.license_notice

    # Exactly the 4 XE-21 rows have empty data_licenses; the other 27 include Apache 2.0 notice.
    missing_data_licenses = {row.name for row in rows if not row.data_licenses}
    assert missing_data_licenses == XE21_UNCONFIRMED_NAMES
    raw_by_name = {entry["name"]: entry for entry in raw["entries"]}
    for row in rows:
        if row.name in XE21_UNCONFIRMED_NAMES:
            assert row.license_notice == ""
            assert raw_by_name[row.name].get("unconfirmed_reason")
        else:
            assert "Apache License, Version 2.0" in row.license_notice


@pytest.mark.parametrize(
    "forbidden_field",
    [
        {"data_source": "upstream_pinned"},
        {"task_count": 40},
        {"split_counts": {"train": 30, "test": 10}},
    ],
)
def test_load_official_manifest_refuses_hand_typed_suite_facts(
    tmp_path, forbidden_field
):
    manifest_path = _write_manifest(tmp_path, [_sample_official_row(**forbidden_field)])
    with pytest.raises(EnvHubPublishError) as exc_info:
        load_official_manifest(manifest_path)
    assert exc_info.value.code == PublishErrorCode.INVALID_MANIFEST


# --- 2. Official seed: XE-21 unconfirmed rows and confirmation/licence gates ----------------


def test_seed_official_with_shipped_manifest_publishes_zero_rows():
    result = seed_official()

    assert result.published == []
    assert len(result.unpublished) == 31
    assert result.skipped_removed == []
    assert result.skipped_quarantined == []

    missing_data = {
        name
        for name, reason in result.unpublished.items()
        if reason == UnpublishedReason.MISSING_DATA_LICENSES.value
    }
    missing_confirmation = {
        name
        for name, reason in result.unpublished.items()
        if reason == UnpublishedReason.MISSING_CONFIRMATION.value
    }
    assert missing_data == XE21_UNCONFIRMED_NAMES
    assert len(missing_confirmation) == 27
    assert missing_data.isdisjoint(missing_confirmation)

    publisher = Publisher.objects.get(handle=OFFICIAL_PUBLISHER_HANDLE)
    assert publisher.tier == Publisher.Tier.OFFICIAL
    assert publisher.kind == Publisher.Kind.ORGANIZATION
    assert EnvHubEntry.no_workspace_objects.filter(publisher=publisher).count() == 31
    assert (
        EnvHubVersion.no_workspace_objects.filter(entry__publisher=publisher).count()
        == 31
    )
    assert public_versions().count() == 0
    assert public_latest_versions().count() == 0


def test_seed_official_with_confirmed_fixture_publishes_27_sealed_and_leaves_4_xe21_unpublished(
    tmp_path,
):
    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    _create_sealed_releases_for_manifest(confirmed_manifest)

    result = seed_official(manifest_path=confirmed_manifest)

    assert len(result.published) == 27
    assert set(result.unpublished) == XE21_UNCONFIRMED_NAMES
    assert all(
        reason == UnpublishedReason.MISSING_DATA_LICENSES.value
        for reason in result.unpublished.values()
    )
    assert result.skipped_removed == []
    assert result.skipped_quarantined == []

    publisher = Publisher.objects.get(handle=OFFICIAL_PUBLISHER_HANDLE)
    assert EnvHubEntry.no_workspace_objects.filter(publisher=publisher).count() == 31
    assert (
        EnvHubVersion.no_workspace_objects.filter(entry__publisher=publisher).count()
        == 31
    )
    assert public_versions().count() == 27
    assert public_latest_versions().count() == 27

    for name in XE21_UNCONFIRMED_NAMES:
        entry = EnvHubEntry.no_workspace_objects.get(publisher=publisher, name=name)
        version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
        assert entry.latest_version_id is None
        assert version.published_at is None
        assert not public_versions().filter(entry=entry).exists()

    catalog = serialize_catalog(
        public_latest_versions(include_preview=True),
        include_preview=True,
    )
    validate_catalog_document(catalog)
    assert len(catalog["entries"]) == 27
    published_names = {entry["name"] for entry in catalog["entries"]}
    assert published_names.isdisjoint(XE21_UNCONFIRMED_NAMES)
    assert "hr-operations" in published_names
    assert "clinic-scheduling" in published_names


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"package_license": None}, UnpublishedReason.MISSING_PACKAGE_LICENSE.value),
        (
            {
                "package_license": {
                    "spdx": "",
                    "holder": "Future AGI",
                    "source_url": "https://github.com/future-agi",
                    "attribution": "Attribution",
                }
            },
            UnpublishedReason.MISSING_PACKAGE_LICENSE.value,
        ),
        (
            {
                "package_license": {
                    "spdx": "UNVERIFIED",
                    "holder": "Future AGI",
                    "source_url": "https://github.com/future-agi",
                    "attribution": "Attribution",
                }
            },
            UnpublishedReason.MISSING_PACKAGE_LICENSE.value,
        ),
        ({"data_licenses": []}, UnpublishedReason.MISSING_DATA_LICENSES.value),
        ({"data_licenses": None}, UnpublishedReason.MISSING_DATA_LICENSES.value),
        ({"answer_exposure": None}, UnpublishedReason.MISSING_ANSWER_EXPOSURE.value),
        ({"answer_exposure": ""}, UnpublishedReason.MISSING_ANSWER_EXPOSURE.value),
        ({"confirmed_by": None}, UnpublishedReason.MISSING_CONFIRMATION.value),
        ({"confirmed_by": "   "}, UnpublishedReason.MISSING_CONFIRMATION.value),
        ({"confirmed_on": None}, UnpublishedReason.MISSING_CONFIRMATION.value),
        (
            {"confirmed_on": "not-a-date"},
            UnpublishedReason.INVALID_CONFIRMATION_DATE.value,
        ),
        (
            {
                "data_licenses": [
                    {
                        "spdx": "CC-BY-NC-4.0",
                        "holder": "Upstream",
                        "source_url": "https://example.org/nc",
                        "attribution": "Non-commercial data",
                    }
                ]
            },
            UnpublishedReason.LICENSE_NOT_ALLOWED.value,
        ),
        (
            {
                "data_licenses": [
                    {
                        "spdx": "CC-BY-ND-4.0",
                        "holder": "Upstream",
                        "source_url": "https://example.org/nd",
                        "attribution": "No derivatives data",
                    }
                ]
            },
            UnpublishedReason.LICENSE_NOT_ALLOWED.value,
        ),
        (
            {
                "package_license": {
                    "spdx": "LicenseRef-Proprietary",
                    "holder": "Future AGI",
                    "source_url": "https://example.org/prop",
                    "attribution": "Proprietary",
                }
            },
            UnpublishedReason.LICENSE_NOT_ALLOWED.value,
        ),
        (
            {"license_notice": ""},
            UnpublishedReason.MISSING_LICENSE_NOTICE.value,
        ),
    ],
)
def test_seed_official_refuses_to_publish_incomplete_or_disallowed_rows(
    tmp_path, overrides, expected_reason
):
    _create_system_release_pair(env_name="retail", suite_name="retail_base")
    manifest_path = _write_manifest(tmp_path, [_sample_official_row(**overrides)])

    result = seed_official(manifest_path=manifest_path)

    assert result.published == []
    assert result.unpublished == {"retail": expected_reason}
    assert public_versions().count() == 0

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    assert entry.latest_version_id is None
    for version in EnvHubVersion.no_workspace_objects.filter(entry=entry):
        assert version.published_at is None


def test_seed_official_refuses_to_publish_confirmed_row_without_sealed_suite(tmp_path):
    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    _create_system_release_pair(env_name="hr", suite_name="hr_base")
    _, deleted_suite = _create_system_release_pair(
        env_name="banking", suite_name="banking_base"
    )
    deleted_suite.deleted = True
    deleted_suite.save(update_fields=["deleted"])
    _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        suite_manifest={
            "name": "retail_base",
            "source_mode": "unrecognized_mode",
            "scenarios": [
                {"key": "task-1", "path": "scenarios/task-1", "origin": "base"}
            ],
        },
    )

    result = seed_official(manifest_path=confirmed_manifest)

    assert result.published == ["hr-operations"]
    assert result.unpublished["gsm8k"] == UnpublishedReason.MISSING_SEALED_SUITE.value
    assert result.unpublished["banking"] == UnpublishedReason.MISSING_SEALED_SUITE.value
    assert result.unpublished["retail"] == UnpublishedReason.MISSING_SEALED_SUITE.value
    assert result.data_sources["gsm8k"] is None
    assert result.data_sources["retail"] is None

    for unsealed_name in ("gsm8k", "banking", "retail"):
        entry = EnvHubEntry.no_workspace_objects.get(
            publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name=unsealed_name
        )
        version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
        assert entry.latest_version_id is None
        assert version.published_at is None
        assert not public_versions().filter(entry=entry).exists()

    catalog = serialize_catalog(public_latest_versions())
    assert [entry["name"] for entry in catalog["entries"]] == ["hr-operations"]
    assert all(
        entry["name"] != "gsm8k"
        and not (
            entry["name"] in {"gsm8k", "banking", "retail"}
            and (
                entry["data_source"] == CatalogDataSource.FULL.value
                or entry["group"] == CatalogGroup.ENVIRONMENTS.value
            )
        )
        for entry in catalog["entries"]
    )


# --- 3. Sealed suite facts: data_source, task_count, and immutable release names -----------


def test_seed_official_reads_data_source_and_task_count_from_sealed_suites_without_renaming_releases(
    tmp_path,
):
    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    hr_env, hr_suite = _create_system_release_pair(
        env_name="hr",
        suite_name="hr_base",
        suite_manifest={
            "name": "hr_base",
            "scenarios": [
                {
                    "key": f"hr-{index}",
                    "path": f"scenarios/hr-{index}",
                    "origin": "base",
                }
                for index in range(1, 13)
            ],
        },
        splits={
            **{f"hr-{index}": "train" for index in range(1, 9)},
            **{f"hr-{index}": "test" for index in range(9, 13)},
        },
        locked=True,
    )
    tau_env, tau_suite = _create_system_release_pair(
        env_name="tau-59a200c-retail",
        suite_name="tau-59a200c-retail-suite",
        env_manifest={
            "source": "public_benchmark",
            "benchmark_id": "tau-bench-retail",
            "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
            "upstream_total_tasks": 115,
            "upstream_url": "https://github.com/sierra-research/tau-bench",
        },
        suite_manifest={
            "name": "tau-59a200c-retail-suite",
            "source": "public_benchmark",
            "benchmark_id": "tau-bench-retail",
            "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
            "scenarios": [
                {
                    "key": f"tau-train-{index}",
                    "path": f"scenarios/t{index}",
                    "origin": "base",
                    "split": "train",
                }
                for index in range(1, 11)
            ]
            + [
                {
                    "key": f"tau-test-{index}",
                    "path": f"scenarios/e{index}",
                    "origin": "base",
                    "split": "test",
                }
                for index in range(1, 6)
            ],
        },
    )
    bfcl_env, bfcl_suite = _create_system_release_pair(
        env_name="bfcl-v3-simple",
        suite_name="bfcl-v3-simple-suite",
        env_manifest={
            "source": "public_benchmark",
            "benchmark_id": "bfcl-v3-simple",
            "source_mode": SOURCE_MODE_BUNDLED_SUITE,
            "upstream_total_tasks": 400,
            "upstream_url": "https://github.com/ShishirPatil/gorilla",
            "test_only": True,
        },
        suite_manifest={
            "name": "bfcl-v3-simple-suite",
            "source": "public_benchmark",
            "benchmark_id": "bfcl-v3-simple",
            "source_mode": SOURCE_MODE_BUNDLED_SUITE,
            "scenarios": [
                {
                    "key": f"bfcl-{index}",
                    "path": f"scenarios/b{index}",
                    "origin": "base",
                    "split": "test",
                }
                for index in range(1, 6)
            ],
        },
    )

    result = seed_official(manifest_path=confirmed_manifest)

    assert set(result.published) == {
        "hr-operations",
        "tau-bench-retail",
        "bfcl-v3-simple",
    }

    # Sealed release names are never changed.
    hr_env.refresh_from_db()
    hr_suite.refresh_from_db()
    assert hr_env.name == "hr"
    assert hr_suite.name == "hr_base"

    # Ready environment: hr -> hr-operations, upstream_pinned, 12 tasks (8 train / 4 test), locked -> certified.
    assert result.data_sources["hr-operations"] == SuiteDataSource.UPSTREAM_PINNED
    assert result.task_counts["hr-operations"] == 12
    hr_version = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "entry__publisher", "environment_release", "suite_release"
    ).get(entry__name="hr-operations")
    assert hr_version.environment_release_id == hr_env.id
    assert hr_version.suite_release_id == hr_suite.id
    assert hr_version.task_count == 12
    assert hr_version.split_counts == {"train": 8, "test": 4}
    assert hr_version.certification_status == EnvHubVersion.Certification.CERTIFIED
    assert hr_version.certified_at is not None

    hr_serialized = serialize_catalog_entry(hr_version, include_preview=False)
    assert hr_serialized["ref"] == "@futureagi/hr-operations"
    assert hr_serialized["ors_name"] == "hr@hr_base"
    assert hr_serialized["data_source"] == CatalogDataSource.FULL.value
    assert hr_serialized["group"] == CatalogGroup.ENVIRONMENTS.value
    assert hr_serialized["task_count"] == 12

    # Upstream-pinned public benchmark: data_source=upstream_pinned -> catalog "full" / "environments".
    assert result.data_sources["tau-bench-retail"] == SuiteDataSource.UPSTREAM_PINNED
    assert result.task_counts["tau-bench-retail"] == 15
    tau_version = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "entry__publisher", "environment_release", "suite_release"
    ).get(entry__name="tau-bench-retail")
    assert tau_version.environment_release_id == tau_env.id
    assert tau_version.suite_release_id == tau_suite.id
    assert tau_version.task_count == 15
    assert tau_version.split_counts == {"train": 10, "test": 5}
    tau_serialized = serialize_catalog_entry(tau_version, include_preview=False)
    assert tau_serialized["data_source"] == CatalogDataSource.FULL.value
    assert tau_serialized["group"] == CatalogGroup.ENVIRONMENTS.value
    assert tau_serialized["task_count"] == 15

    # Bundled reference-tasks benchmark: data_source=reference_tasks -> catalog "reference_tasks" / "benchmark_preview".
    assert result.data_sources["bfcl-v3-simple"] == SuiteDataSource.REFERENCE_TASKS
    assert result.task_counts["bfcl-v3-simple"] == 5
    bfcl_version = EnvHubVersion.no_workspace_objects.select_related(
        "entry", "entry__publisher", "environment_release", "suite_release"
    ).get(entry__name="bfcl-v3-simple")
    assert bfcl_version.environment_release_id == bfcl_env.id
    assert bfcl_version.suite_release_id == bfcl_suite.id
    assert bfcl_version.task_count == 5
    assert bfcl_version.split_counts == {"train": 0, "test": 5}
    bfcl_serialized = serialize_catalog_entry(bfcl_version, include_preview=False)
    assert bfcl_serialized["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
    assert bfcl_serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    assert bfcl_serialized["ors_name"] is None
    assert bfcl_serialized["task_count"] == 5
    assert bfcl_serialized["upstream_task_count"] == 400

    # Unsealed benchmark stays unpublished with None task_count and None data_source.
    assert result.unpublished["gsm8k"] == UnpublishedReason.MISSING_SEALED_SUITE.value
    assert result.data_sources["gsm8k"] is None
    assert result.task_counts["gsm8k"] is None
    gsm8k_version = EnvHubVersion.no_workspace_objects.get(entry__name="gsm8k")
    assert gsm8k_version.published_at is None
    assert gsm8k_version.task_count is None
    assert gsm8k_version.split_counts == {}


def test_read_suite_facts_and_serialize_catalog_entry_agree_on_bundled_and_public_benchmark_suites(
    tmp_path,
):
    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    bundled_env, bundled_suite = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        env_manifest={"name": "retail"},
        suite_manifest={
            "name": "retail_base",
            "verification_mode": VERIFICATION_MODE_BUNDLED_SUITE,
            "scenarios": [
                {"key": "ref-1", "path": "scenarios/ref-1", "origin": "base"}
            ],
        },
    )
    benchmark_env, benchmark_suite = _create_system_release_pair(
        env_name="gsm8k-env",
        suite_name="gsm8k-suite",
        env_manifest={
            "source": "public_benchmark",
            "benchmark_id": "gsm8k",
        },
        suite_manifest={
            "name": "gsm8k-suite",
            "source": "public_benchmark",
            "benchmark_id": "gsm8k",
            "scenarios": [
                {"key": "gsm-1", "path": "scenarios/gsm-1", "origin": "base"}
            ],
        },
    )

    assert (
        read_suite_facts(bundled_suite, bundled_env).data_source
        == SuiteDataSource.REFERENCE_TASKS
    )
    assert (
        read_suite_facts(benchmark_suite, benchmark_env).data_source
        == SuiteDataSource.REFERENCE_TASKS
    )

    result = seed_official(manifest_path=confirmed_manifest)

    assert set(result.published) == {"retail", "gsm8k"}
    for name in ("retail", "gsm8k"):
        assert result.data_sources[name] == SuiteDataSource.REFERENCE_TASKS
        version = EnvHubVersion.no_workspace_objects.select_related(
            "entry", "entry__publisher", "environment_release", "suite_release"
        ).get(entry__name=name)
        serialized = serialize_catalog_entry(version, include_preview=False)
        assert serialized["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
        assert serialized["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
        assert serialized["ors_name"] is None


def test_read_suite_facts_handles_none_suite():
    facts = read_suite_facts(None, None)
    assert facts.data_source is None
    assert facts.task_count is None
    assert dict(facts.split_counts) == {}
    assert facts.certification_status == EnvHubVersion.Certification.NONE
    assert facts.certified_at is None


# --- 4. Idempotency & removed entry preservation --------------------------------------------


def test_seed_official_is_idempotent_on_repeat_runs(tmp_path):
    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    _create_system_release_pair(env_name="hr", suite_name="hr_base")
    _create_system_release_pair(env_name="retail", suite_name="retail_base")
    _create_system_release_pair(
        env_name="tau-bench-retail",
        suite_name="tau-bench-retail-suite",
        env_manifest={
            "source": "public_benchmark",
            "benchmark_id": "tau-bench-retail",
            "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
        },
        suite_manifest={
            "name": "tau-bench-retail-suite",
            "source": "public_benchmark",
            "benchmark_id": "tau-bench-retail",
            "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
            "scenarios": [
                {"key": "task-1", "path": "scenarios/task-1", "origin": "base"}
            ],
        },
    )

    first = seed_official(manifest_path=confirmed_manifest)
    assert set(first.published) == {"hr-operations", "retail", "tau-bench-retail"}

    snapshot_entries = list(
        EnvHubEntry.no_workspace_objects.order_by("name").values(
            "id", "name", "status", "title", "summary", "latest_version_id"
        )
    )
    snapshot_versions = list(
        EnvHubVersion.no_workspace_objects.order_by("entry__name", "version").values(
            "id",
            "entry_id",
            "version",
            "license_spdx",
            "data_licenses",
            "task_count",
            "split_counts",
            "published_at",
        )
    )

    second = seed_official(manifest_path=confirmed_manifest)

    assert first.published == second.published
    assert first.unpublished == second.unpublished
    assert (
        list(
            EnvHubEntry.no_workspace_objects.order_by("name").values(
                "id", "name", "status", "title", "summary", "latest_version_id"
            )
        )
        == snapshot_entries
    )
    assert (
        list(
            EnvHubVersion.no_workspace_objects.order_by(
                "entry__name", "version"
            ).values(
                "id",
                "entry_id",
                "version",
                "license_spdx",
                "data_licenses",
                "task_count",
                "split_counts",
                "published_at",
            )
        )
        == snapshot_versions
    )
    assert Publisher.objects.filter(handle=OFFICIAL_PUBLISHER_HANDLE).count() == 1


def test_seed_official_preserves_removed_and_quarantined_entries(tmp_path):
    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    _create_system_release_pair(env_name="retail", suite_name="retail_base")
    _create_system_release_pair(env_name="banking", suite_name="banking_base")
    _create_system_release_pair(env_name="hr", suite_name="hr_base")

    first = seed_official(manifest_path=confirmed_manifest)
    assert set(first.published) == {"retail", "banking", "hr-operations"}
    assert public_latest_versions().count() == 3

    removed_entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    removed_entry.status = EnvHubEntryStatus.REMOVED
    removed_entry.save(update_fields=["status"])

    quarantined_entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="banking"
    )
    quarantined_entry.status = EnvHubEntryStatus.QUARANTINED
    quarantined_entry.save(update_fields=["status"])

    second = seed_official(manifest_path=confirmed_manifest)

    assert "retail" in second.skipped_removed
    assert "retail" not in second.published
    assert "banking" in second.skipped_quarantined
    assert "banking" not in second.published

    removed_entry.refresh_from_db()
    quarantined_entry.refresh_from_db()
    assert removed_entry.status == EnvHubEntryStatus.REMOVED
    assert quarantined_entry.status == EnvHubEntryStatus.QUARANTINED
    assert not public_versions().filter(entry=removed_entry).exists()
    assert not public_versions().filter(entry=quarantined_entry).exists()
    assert public_notice_entry(OFFICIAL_PUBLISHER_HANDLE, "retail") == removed_entry
    assert (
        public_notice_entry(OFFICIAL_PUBLISHER_HANDLE, "banking") == quarantined_entry
    )
    assert public_latest_versions().count() == 1


# --- 5. publish_version() atomicity, semver ordering, and guards ----------------------------


def test_publish_version_sets_published_at_and_latest_version_atomically(
    organization, monkeypatch
):
    publisher = _create_publisher(organization, handle="atomic-org")
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="atomic-world",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=organization,
        title="Atomic World",
    )
    env_rel, suite_rel = _create_system_release_pair(
        env_name="atomic-world",
        suite_name="atomic-world_base",
        organization=organization,
    )
    v1 = _create_version(
        entry,
        version="1.0.0",
        environment_release=env_rel,
        suite_release=suite_rel,
    )

    # Simulate a failure while saving entry.latest_version: published_at must roll back too.
    original_save = EnvHubEntry.save

    def failing_entry_save(self, *args, **kwargs):
        if "latest_version" in (kwargs.get("update_fields") or ()):
            raise RuntimeError("simulated entry write failure")
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(EnvHubEntry, "save", failing_entry_save)
    with pytest.raises(RuntimeError, match="simulated entry write failure"):
        publish_version(v1)
    monkeypatch.setattr(EnvHubEntry, "save", original_save)

    v1.refresh_from_db()
    entry.refresh_from_db()
    assert v1.published_at is None
    assert entry.latest_version_id is None

    # Normal publish succeeds and is idempotent on repeat calls.
    first_ts = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    published = publish_version(v1, published_at=first_ts)
    entry.refresh_from_db()
    assert published.published_at == first_ts
    assert entry.latest_version_id == v1.id

    published_again = publish_version(
        v1, published_at=datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
    )
    assert published_again.published_at == first_ts

    # Higher semver advances latest_version; older semver does not downgrade latest_version.
    v2 = _create_version(
        entry,
        version="2.0.0",
        environment_release=env_rel,
        suite_release=suite_rel,
    )
    publish_version(v2)
    entry.refresh_from_db()
    assert entry.latest_version_id == v2.id

    v1_patch = _create_version(
        entry,
        version="1.1.0",
        environment_release=env_rel,
        suite_release=suite_rel,
    )
    publish_version(v1_patch)
    entry.refresh_from_db()
    assert v1_patch.published_at is not None
    assert entry.latest_version_id == v2.id


def test_publish_version_refuses_removed_quarantined_yanked_inactive_and_disallowed_license(
    organization,
):
    publisher = _create_publisher(organization, handle="guards-org")
    env_rel, suite_rel = _create_system_release_pair(
        env_name="guards-world",
        suite_name="guards-world_base",
        organization=organization,
    )

    # Removed entry
    removed_entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="removed-world",
        visibility=EnvHubVisibility.PUBLIC,
        status=EnvHubEntryStatus.REMOVED,
        title="Removed",
    )
    removed_version = _create_version(
        removed_entry, environment_release=env_rel, suite_release=suite_rel
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(removed_version)
    assert exc_info.value.code == PublishErrorCode.ENTRY_REMOVED

    # Quarantined entry
    quarantined_entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="quarantined-world",
        visibility=EnvHubVisibility.PUBLIC,
        status=EnvHubEntryStatus.QUARANTINED,
        title="Quarantined",
    )
    quarantined_version = _create_version(
        quarantined_entry, environment_release=env_rel, suite_release=suite_rel
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(quarantined_version)
    assert exc_info.value.code == PublishErrorCode.ENTRY_QUARANTINED

    # Yanked version
    live_entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="yanked-world",
        visibility=EnvHubVisibility.PUBLIC,
        title="Live",
    )
    yanked_version = _create_version(
        live_entry,
        environment_release=env_rel,
        suite_release=suite_rel,
        yanked_at=timezone.now(),
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(yanked_version)
    assert exc_info.value.code == PublishErrorCode.VERSION_YANKED

    # Disallowed license on public entry (LicenseRef-Proprietary)
    proprietary_version = _create_version(
        live_entry,
        version="1.0.1",
        license_spdx="LicenseRef-Proprietary",
        commercial_safe=False,
        environment_release=env_rel,
        suite_release=suite_rel,
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(proprietary_version)
    assert exc_info.value.code == PublishErrorCode.LICENSE_NOT_ALLOWED
    assert exc_info.value.license_error == LicenseErrorCode.LICENSE_PRIVATE_ONLY

    # Suspended publisher
    suspended_publisher = _create_publisher(
        organization, handle="suspended-org", suspended_at=timezone.now()
    )
    suspended_entry = EnvHubEntry.objects.create(
        publisher=suspended_publisher,
        name="suspended-world",
        visibility=EnvHubVisibility.PUBLIC,
        title="Suspended",
    )
    suspended_version = _create_version(
        suspended_entry, environment_release=env_rel, suite_release=suite_rel
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(suspended_version)
    assert exc_info.value.code == PublishErrorCode.PUBLISHER_INACTIVE


# --- 6. Only the seed may use organization=None ---------------------------------------------


def test_non_seed_publish_paths_refuse_organization_none(organization, tmp_path):
    # Direct helper checks refuse organization=None.
    with pytest.raises(EnvHubPublishError) as exc_info:
        require_non_system_organization(None)
    assert exc_info.value.code == PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN
    assert require_non_system_organization(organization) == organization

    with pytest.raises(EnvHubPublishError) as exc_info:
        register_hub_release(tmp_path / "env", tmp_path / "suite", organization=None)
    assert exc_info.value.code == PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN

    # Non-seed publish_version refuses system releases (organization=None) for community,
    # private, AND even direct calls on official entries.
    system_env, system_suite = _create_system_release_pair(
        env_name="system-world",
        suite_name="system-world_base",
        organization=None,
    )
    org_env, org_suite = _create_system_release_pair(
        env_name="org-world",
        suite_name="org-world_base",
        organization=organization,
    )
    other_org = Organization.objects.create(name="Other Org For Env Hub Test")
    other_env, other_suite = _create_system_release_pair(
        env_name="other-org-world",
        suite_name="other-org-world_base",
        organization=other_org,
    )

    community_publisher = _create_publisher(organization, handle="community-pub")
    community_entry = EnvHubEntry.objects.create(
        publisher=community_publisher,
        name="community-env",
        visibility=EnvHubVisibility.PUBLIC,
        title="Community Env",
    )
    community_system_version = _create_version(
        community_entry,
        version="1.0.0",
        environment_release=system_env,
        suite_release=system_suite,
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(community_system_version)
    assert exc_info.value.code == PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN
    community_system_version.refresh_from_db()
    assert community_system_version.published_at is None

    # Public suite release with organization=None is also refused.
    community_public_suite_version = _create_version(
        community_entry,
        version="1.0.1",
        environment_release=org_env,
        suite_release=org_suite,
        public_suite_release=system_suite,
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(community_public_suite_version)
    assert exc_info.value.code == PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN

    # Direct non-seed publish_version even on @futureagi official entry refuses organization=None.
    official_publisher = ensure_official_publisher(owner_org=organization)
    official_entry = EnvHubEntry.objects.create(
        publisher=official_publisher,
        name="direct-official-test",
        visibility=EnvHubVisibility.PUBLIC,
        title="Direct Official Test",
    )
    official_system_version = _create_version(
        official_entry,
        environment_release=system_env,
        suite_release=system_suite,
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(official_system_version)
    assert exc_info.value.code == PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN

    # Private entry linked to another organization's release is refused.
    private_entry = EnvHubEntry.objects.create(
        publisher=community_publisher,
        name="private-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=organization,
        title="Private Env",
    )
    wrong_org_version = _create_version(
        private_entry,
        environment_release=other_env,
        suite_release=other_suite,
    )
    with pytest.raises(EnvHubPublishError) as exc_info:
        publish_version(wrong_org_version)
    assert exc_info.value.code == PublishErrorCode.RELEASE_ORG_MISMATCH

    # Org-owned releases publish cleanly for both private and community public entries.
    valid_community_version = _create_version(
        community_entry,
        version="1.1.0",
        environment_release=org_env,
        suite_release=org_suite,
    )
    publish_version(valid_community_version)
    assert valid_community_version.published_at is not None


# --- 7. Integration with ready_environments.seed() and seed_ready_environments command ------


def test_seed_ready_environments_wires_official_hub_seed(tmp_path, monkeypatch):
    objects: dict[str, bytes] = {}
    monkeypatch.setattr(releases, "_upload", objects.__setitem__)

    archives: dict[str, bytes] = {}
    entries: list[dict[str, Any]] = []
    for name in ("banking", "hr"):
        env_digest, suite_digest = _sealed(tmp_path / "sealed" / name, name)
        body = _pack(tmp_path / "sealed" / name)
        archive = f"ready-environment-{name}.tar.gz"
        archives[READY_URL + archive] = body
        entries.append(
            {
                "name": name,
                "archive": archive,
                "sha256": hashlib.sha256(body).hexdigest(),
                "size": len(body),
                "environment": env_digest,
                "suite": suite_digest,
            }
        )
    pinned = tmp_path / "ready_environments.json"
    pinned.write_text(
        json.dumps(
            {
                "schema_version": ready.SCHEMA,
                "alk_version": "1.2.3",
                "alk_source_revision": "abc123",
                "download_url": READY_URL,
                "environments": entries,
            }
        ),
        encoding="utf-8",
    )

    def fake_download(url: str, *, sha256: str, size: int) -> bytes:
        body = archives[url]
        assert len(body) == size and hashlib.sha256(body).hexdigest() == sha256
        return body

    monkeypatch.setattr(ready, "download", fake_download)
    stdout_shipped = io.StringIO()
    call_command(
        "seed_ready_environments",
        "--register-only",
        "--list",
        str(pinned),
        stdout=stdout_shipped,
    )

    shipped_output = stdout_shipped.getvalue()
    assert "2 registered, 0 already present, 0 locked, 0 failed" in shipped_output
    assert "0 published, 31 unpublished, 0 removed" in shipped_output
    assert public_versions().count() == 0

    confirmed_manifest = _write_confirmed_official_manifest(tmp_path)
    monkeypatch.setattr(publishing, "OFFICIAL_MANIFEST_PATH", confirmed_manifest)
    stdout_confirmed = io.StringIO()
    call_command(
        "seed_ready_environments",
        "--register-only",
        "--list",
        str(pinned),
        stdout=stdout_confirmed,
    )

    confirmed_output = stdout_confirmed.getvalue()
    assert "0 registered, 2 already present, 0 locked, 0 failed" in confirmed_output
    assert "2 published, 29 unpublished, 0 removed" in confirmed_output
    assert set(public_latest_versions().values_list("entry__name", flat=True)) == {
        "banking",
        "hr-operations",
    }

    seeded = ready.seed(pinned, fetch=fake_download)
    assert seeded.hub is not None
    assert set(seeded.hub.published) == {"banking", "hr-operations"}
    assert len(seeded.hub.unpublished) == 29
    for name, reason in seeded.hub.unpublished.items():
        expected_reason = (
            UnpublishedReason.MISSING_DATA_LICENSES.value
            if name in XE21_UNCONFIRMED_NAMES
            else UnpublishedReason.MISSING_SEALED_SUITE.value
        )
        assert reason == expected_reason

    # hr was mapped to hr-operations in the Hub while keeping hr / hr_base on sealed releases.
    hr_version = EnvHubVersion.no_workspace_objects.select_related(
        "environment_release", "suite_release"
    ).get(
        entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE, entry__name="hr-operations"
    )
    assert hr_version.published_at is not None
    assert hr_version.environment_release is not None
    assert hr_version.environment_release.name == "hr"
    assert hr_version.suite_release is not None
    assert hr_version.suite_release.name == "hr_base"
    assert hr_version.task_count == 1


# --- 8. Withdrawing published rows on gate failure & unpublish_version() --------------------


def test_unpublish_version_clears_published_at_and_recomputes_latest_version_atomically(
    organization, monkeypatch
):
    publisher = _create_publisher(organization, handle="unpublish-org")
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="unpublish-world",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=organization,
        title="Unpublish World",
    )
    environment_release, suite_release = _create_system_release_pair(
        env_name="unpublish-world",
        suite_name="unpublish-world_base",
        organization=organization,
    )
    version_one = _create_version(
        entry,
        version="1.0.0",
        environment_release=environment_release,
        suite_release=suite_release,
    )
    version_two = _create_version(
        entry,
        version="2.0.0",
        environment_release=environment_release,
        suite_release=suite_release,
    )
    publish_version(version_one)
    publish_version(version_two)
    entry.refresh_from_db()
    assert entry.latest_version_id == version_two.id

    original_save = EnvHubEntry.save

    def failing_entry_save(self, *args, **kwargs):
        if "latest_version" in (kwargs.get("update_fields") or ()):
            raise RuntimeError("simulated unpublish entry write failure")
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(EnvHubEntry, "save", failing_entry_save)
    with pytest.raises(RuntimeError, match="simulated unpublish entry write failure"):
        unpublish_version(version_two)
    monkeypatch.setattr(EnvHubEntry, "save", original_save)

    version_two.refresh_from_db()
    entry.refresh_from_db()
    assert version_two.published_at is not None
    assert entry.latest_version_id == version_two.id

    unpublished_two = unpublish_version(version_two)
    version_two.refresh_from_db()
    entry.refresh_from_db()
    assert unpublished_two.published_at is None
    assert version_two.published_at is None
    assert entry.latest_version_id == version_one.id

    unpublished_one = unpublish_version(version_one)
    version_one.refresh_from_db()
    entry.refresh_from_db()
    assert unpublished_one.published_at is None
    assert version_one.published_at is None
    assert entry.latest_version_id is None

    # Idempotent when already unpublished.
    unpublish_version(version_one)
    entry.refresh_from_db()
    assert entry.latest_version_id is None


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_seed_official_withdraws_previously_published_row_when_gate_fails_and_republishes(
    tmp_path, monkeypatch
):
    cache.clear()
    environment_release, suite_release = _create_system_release_pair(
        env_name="retail", suite_name="retail_base"
    )
    client = APIClient()
    detail_url = (
        f"/simulate/api/hub/public/environments/{OFFICIAL_PUBLISHER_HANDLE}/retail/"
    )

    confirmed_manifest = _write_manifest(
        tmp_path, [_sample_official_row()], filename="confirmed.json"
    )
    initial = seed_official(manifest_path=confirmed_manifest)
    assert initial.published == ["retail"]
    assert public_versions().count() == 1
    assert client.get(detail_url).status_code == 200

    # Withdraw confirmation -> unpublished, public_versions() empty, detail endpoint 404.
    unconfirmed_manifest = _write_manifest(
        tmp_path,
        [_sample_official_row(confirmed_by=None)],
        filename="unconfirmed.json",
    )
    after_unconfirm = seed_official(manifest_path=unconfirmed_manifest)
    assert after_unconfirm.published == []
    assert after_unconfirm.unpublished == {
        "retail": UnpublishedReason.MISSING_CONFIRMATION.value
    }
    assert public_versions().count() == 0
    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    assert entry.latest_version_id is None
    assert version.published_at is None
    assert client.get(detail_url).status_code == 404

    # Re-confirm -> published again through publish_version().
    republished = seed_official(manifest_path=confirmed_manifest)
    assert republished.published == ["retail"]
    assert public_versions().count() == 1
    assert client.get(detail_url).status_code == 200

    # Correct data licence to CC-BY-NC-4.0 -> withdrawn without overwriting published version.
    live_byo_writes: list[bool] = []
    original_version_save = EnvHubVersion.save

    def tracking_version_save(self, *args, **kwargs):
        if self.byo_only:
            db_published_at = (
                EnvHubVersion.all_objects.filter(pk=self.pk)
                .values_list("published_at", flat=True)
                .first()
            )
            live_byo_writes.append(db_published_at is not None)
        return original_version_save(self, *args, **kwargs)

    monkeypatch.setattr(EnvHubVersion, "save", tracking_version_save)
    nc_manifest = _write_manifest(
        tmp_path,
        [
            _sample_official_row(
                data_licenses=[
                    {
                        "spdx": "CC-BY-NC-4.0",
                        "holder": "Upstream",
                        "source_url": "https://example.org/nc",
                        "attribution": "Non-commercial data",
                    }
                ]
            )
        ],
        filename="cc_by_nc.json",
    )
    after_nc = seed_official(manifest_path=nc_manifest)
    monkeypatch.setattr(EnvHubVersion, "save", original_version_save)

    assert after_nc.published == []
    assert after_nc.unpublished == {
        "retail": UnpublishedReason.LICENSE_NOT_ALLOWED.value
    }
    assert live_byo_writes == []
    assert public_versions().count() == 0
    entry.refresh_from_db()
    version.refresh_from_db()
    assert entry.latest_version_id is None
    assert version.published_at is None
    assert version.byo_only is False
    assert version.environment_digest == environment_release.digest
    assert version.suite_digest == suite_release.digest
    assert client.get(detail_url).status_code == 404

    # Withdrawing still succeeds when package_license or answer_exposure becomes null.
    for missing_overrides, expected_reason in (
        ({"package_license": None}, UnpublishedReason.MISSING_PACKAGE_LICENSE.value),
        ({"answer_exposure": None}, UnpublishedReason.MISSING_ANSWER_EXPOSURE.value),
    ):
        assert seed_official(manifest_path=confirmed_manifest).published == ["retail"]
        assert client.get(detail_url).status_code == 200

        missing_manifest = _write_manifest(
            tmp_path,
            [_sample_official_row(**missing_overrides)],
            filename=f"missing_{expected_reason}.json",
        )
        after_missing = seed_official(manifest_path=missing_manifest)
        assert after_missing.published == []
        assert after_missing.unpublished == {"retail": expected_reason}
        assert public_versions().count() == 0
        entry.refresh_from_db()
        version.refresh_from_db()
        assert entry.latest_version_id is None
        assert version.published_at is None
        assert client.get(detail_url).status_code == 404


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_seed_official_withdraws_all_versions_on_legal_refusal_and_target_only_on_missing_suite(
    tmp_path,
):
    cache.clear()
    client = APIClient()
    env_v1, suite_v1 = _create_system_release_pair(
        env_name="retail", suite_name="retail_base", digest_suffix="v1"
    )
    env_v2, suite_v2 = _create_system_release_pair(
        env_name="retail", suite_name="retail_base", digest_suffix="v2"
    )
    ready_v1 = tmp_path / "ready_v1.json"
    ready_v1.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": env_v1.digest,
                        "suite": suite_v1.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ready_v2 = tmp_path / "ready_v2.json"
    ready_v2.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": env_v2.digest,
                        "suite": suite_v2.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    assert seed_official(
        manifest_path=_write_manifest(
            tmp_path, [_sample_official_row(version="1.0.0")]
        ),
        ready_environments_path=ready_v1,
    ).published == ["retail"]
    assert seed_official(
        manifest_path=_write_manifest(
            tmp_path, [_sample_official_row(version="1.0.1")]
        ),
        ready_environments_path=ready_v2,
    ).published == ["retail"]
    assert public_versions().filter(entry__name="retail").count() == 2

    # Confirmation withdrawn at 1.0.1 -> BOTH 1.0.0 and 1.0.1 are withdrawn.
    after_unconfirm = seed_official(
        manifest_path=_write_manifest(
            tmp_path, [_sample_official_row(version="1.0.1", confirmed_by=None)]
        ),
        ready_environments_path=ready_v2,
    )
    assert after_unconfirm.unpublished == {
        "retail": UnpublishedReason.MISSING_CONFIRMATION.value
    }
    assert public_versions().filter(entry__name="retail").count() == 0
    retail_entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    assert retail_entry.latest_version_id is None
    assert (
        client.get(
            f"/simulate/api/hub/public/environments/{OFFICIAL_PUBLISHER_HANDLE}/retail/?version=1.0.0"
        ).status_code
        == 404
    )

    # MISSING_SEALED_SUITE withdraws only the matching (entry, row.version).
    _, banking_suite = _create_system_release_pair(
        env_name="banking", suite_name="banking_base"
    )
    banking_row = _sample_official_row(
        source_name="banking", name="banking", domain="banking", title="Banking"
    )
    assert seed_official(
        manifest_path=_write_manifest(tmp_path, [banking_row])
    ).published == ["banking"]
    banking_suite.deleted = True
    banking_suite.save(update_fields=["deleted"])

    # Bumping to 1.0.1 with missing suite leaves published 1.0.0 intact.
    banking_v2 = _sample_official_row(
        source_name="banking",
        name="banking",
        domain="banking",
        title="Banking",
        version="1.0.1",
    )
    missing_v2 = seed_official(manifest_path=_write_manifest(tmp_path, [banking_v2]))
    assert missing_v2.unpublished == {
        "banking": UnpublishedReason.MISSING_SEALED_SUITE.value
    }
    assert public_versions().filter(entry__name="banking", version="1.0.0").exists()

    # Re-seeding 1.0.0 itself when its sealed suite is gone withdraws 1.0.0.
    missing_v1 = seed_official(manifest_path=_write_manifest(tmp_path, [banking_row]))
    assert missing_v1.unpublished == {
        "banking": UnpublishedReason.MISSING_SEALED_SUITE.value
    }
    assert not public_versions().filter(entry__name="banking").exists()
    banking_entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="banking"
    )
    assert banking_entry.latest_version_id is None


# --- 9. Published version immutability on digest drift & late certification -----------------


def test_seed_official_preserves_published_version_on_digest_change_and_publishes_bumped_version(
    tmp_path,
):
    env_a, suite_a = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        suite_manifest={
            "name": "retail_base",
            "scenarios": [
                {"key": "task-1", "path": "scenarios/task-1", "origin": "base"},
                {"key": "task-2", "path": "scenarios/task-2", "origin": "base"},
            ],
        },
        splits={"task-1": "train", "task-2": "test"},
        digest_suffix="pin-a",
    )
    env_b, suite_b = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        suite_manifest={
            "name": "retail_base",
            "scenarios": [
                {"key": "task-1", "path": "scenarios/task-1", "origin": "base"},
                {"key": "task-2", "path": "scenarios/task-2", "origin": "base"},
                {"key": "task-3", "path": "scenarios/task-3", "origin": "base"},
            ],
        },
        splits={"task-1": "train", "task-2": "train", "task-3": "test"},
        digest_suffix="pin-b",
    )
    # Also create a release pair that changes only suite_digest while keeping env_a.
    suite_only_changed = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=_digest("suite:retail_base:suite-only-changed"),
        name="retail_base",
        environment=env_a,
        object_key="harness-releases/test/suite/retail_base_changed.tar.gz",
        manifest={
            "name": "retail_base",
            "scenarios": [
                {"key": "task-1", "path": "scenarios/task-1", "origin": "base"},
            ],
        },
        splits={"task-1": "test"},
    )

    def write_ready_pins(filename: str, env_digest: str, suite_digest: str) -> Path:
        path = tmp_path / filename
        path.write_text(
            json.dumps(
                {
                    "environments": [
                        {
                            "name": "retail",
                            "environment": env_digest,
                            "suite": suite_digest,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return path

    ready_a = write_ready_pins("ready_a.json", env_a.digest, suite_a.digest)
    ready_suite_only = write_ready_pins(
        "ready_suite_only.json", env_a.digest, suite_only_changed.digest
    )
    ready_b = write_ready_pins("ready_b.json", env_b.digest, suite_b.digest)
    manifest_v1 = _write_manifest(tmp_path, [_sample_official_row(version="1.0.0")])

    first = seed_official(
        manifest_path=manifest_v1,
        ready_environments_path=ready_a,
    )
    assert first.published == ["retail"]
    assert first.skipped_immutable == {}

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version_1_0_0 = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    original_published_at = version_1_0_0.published_at
    assert original_published_at is not None
    assert version_1_0_0.environment_digest == env_a.digest
    assert version_1_0_0.suite_digest == suite_a.digest
    assert version_1_0_0.environment_release_id == env_a.id
    assert version_1_0_0.suite_release_id == suite_a.id
    assert version_1_0_0.task_count == 2
    assert version_1_0_0.split_counts == {"train": 1, "test": 1}

    # Re-seeding at 1.0.0 with new pinned digests (both changed, and suite-only changed)
    # leaves 1.0.0 completely untouched and reports version_content_changed.
    for drifted_ready_path in (ready_b, ready_suite_only):
        drifted = seed_official(
            manifest_path=manifest_v1,
            ready_environments_path=drifted_ready_path,
        )
        assert drifted.published == []
        assert drifted.unpublished == {}
        assert drifted.skipped_immutable == {
            "retail": ImmutableVersionReason.VERSION_CONTENT_CHANGED.value
        }

        version_1_0_0.refresh_from_db()
        entry.refresh_from_db()
        assert version_1_0_0.environment_digest == env_a.digest
        assert version_1_0_0.suite_digest == suite_a.digest
        assert version_1_0_0.environment_release_id == env_a.id
        assert version_1_0_0.suite_release_id == suite_a.id
        assert version_1_0_0.task_count == 2
        assert version_1_0_0.split_counts == {"train": 1, "test": 1}
        assert version_1_0_0.published_at == original_published_at
        assert entry.latest_version_id == version_1_0_0.id

    # Bumping manifest version to 1.0.1 publishes the new digests and advances latest_version.
    manifest_v1_0_1 = _write_manifest(tmp_path, [_sample_official_row(version="1.0.1")])
    bumped = seed_official(
        manifest_path=manifest_v1_0_1,
        ready_environments_path=ready_b,
    )
    assert bumped.published == ["retail"]
    assert bumped.unpublished == {}
    assert bumped.skipped_immutable == {}

    entry.refresh_from_db()
    version_1_0_0.refresh_from_db()
    version_1_0_1 = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.1")
    assert entry.latest_version_id == version_1_0_1.id
    assert version_1_0_1.published_at is not None
    assert version_1_0_1.environment_digest == env_b.digest
    assert version_1_0_1.suite_digest == suite_b.digest
    assert version_1_0_1.environment_release_id == env_b.id
    assert version_1_0_1.suite_release_id == suite_b.id
    assert version_1_0_1.task_count == 3
    assert version_1_0_1.split_counts == {"train": 2, "test": 1}
    assert version_1_0_0.environment_digest == env_a.digest
    assert version_1_0_0.suite_digest == suite_a.digest
    assert version_1_0_0.task_count == 2


def test_seed_official_allows_late_certification_for_published_version_with_same_digests(
    tmp_path,
):
    environment_release, suite_release = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        splits=None,
        locked=False,
        digest_suffix="late-cert",
    )
    manifest_path = _write_manifest(tmp_path, [_sample_official_row(version="1.0.0")])

    first = seed_official(manifest_path=manifest_path)
    assert first.published == ["retail"]
    assert first.skipped_immutable == {}

    version = EnvHubVersion.no_workspace_objects.get(
        entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE,
        entry__name="retail",
        version="1.0.0",
    )
    original_published_at = version.published_at
    assert version.certification_status == EnvHubVersion.Certification.NONE
    assert version.certified_at is None
    assert version.split_counts == {}

    lock_timestamp = datetime(2026, 12, 21, 9, 30, 0, tzinfo=UTC)
    HarnessReleaseLock._base_manager.create(
        suite=suite_release,
        digest=_digest(f"lock:{suite_release.digest}"),
        document={
            "schema_version": "futureagi.ready-release-lock.v1",
            "environment": environment_release.digest,
            "suite": suite_release.digest,
            "splits": {"task-1": "train", "task-2": "test"},
            "train": 1,
            "test": 1,
            "scorer": {"suite": suite_release.digest, "policy_profile": {}},
            "proof_sha256": "0" * 64,
        },
        locked_at=lock_timestamp,
    )

    second = seed_official(manifest_path=manifest_path)
    assert second.published == ["retail"]
    assert second.skipped_immutable == {}

    version.refresh_from_db()
    assert version.certification_status == EnvHubVersion.Certification.CERTIFIED
    assert version.certified_at == lock_timestamp
    assert version.split_counts == {"train": 1, "test": 1}
    assert version.environment_digest == environment_release.digest
    assert version.suite_digest == suite_release.digest
    assert version.published_at == original_published_at


def test_seed_ready_environments_command_reports_skipped_immutable_versions(
    monkeypatch,
):
    def fake_seed(path, **kwargs):
        return ready.Seeded(
            present=["retail"],
            hub=SeedOfficialResult(
                published=[],
                unpublished={},
                skipped_removed=[],
                skipped_immutable={
                    "retail": ImmutableVersionReason.VERSION_CONTENT_CHANGED.value
                },
            ),
        )

    monkeypatch.setattr(ready, "seed", fake_seed)
    stdout = io.StringIO()
    stderr = io.StringIO()
    call_command(
        "seed_ready_environments",
        "--register-only",
        stdout=stdout,
        stderr=stderr,
    )

    assert (
        "env hub official: 0 published, 0 unpublished, 0 removed" in stdout.getvalue()
    )
    assert "retail" in stderr.getvalue()
    assert ImmutableVersionReason.VERSION_CONTENT_CHANGED.value in stderr.getvalue()


@pytest.mark.parametrize(
    "field_overrides",
    [
        pytest.param(
            {
                "package_license": {
                    "spdx": KnownLicenseSpdx.MIT.value,
                    "holder": "Future AGI",
                    "source_url": "https://github.com/future-agi/agent-learning-kit",
                    "attribution": "Copyright Future AGI. Licensed under MIT.",
                }
            },
            id="license_spdx",
        ),
        pytest.param(
            {
                "data_licenses": [
                    {
                        "spdx": KnownLicenseSpdx.CC_BY_SA_4_0.value,
                        "holder": "Future AGI",
                        "source_url": "https://github.com/future-agi/agent-learning-kit",
                        "attribution": "Retail scenarios under CC-BY-SA-4.0.",
                    }
                ]
            },
            id="data_licenses",
        ),
        pytest.param(
            {"license_notice": "Updated attribution notice text."},
            id="license_notice",
        ),
        pytest.param(
            {"answer_exposure": EnvHubVersion.AnswerExposure.WITHHELD.value},
            id="answer_exposure",
        ),
        pytest.param(
            {"packaging_kind": EnvHubVersion.Packaging.BUNDLE_V2.value},
            id="packaging_kind",
        ),
        pytest.param({"runtime_kind": "docker_world"}, id="runtime_kind"),
        pytest.param({"domain": "commerce"}, id="domain"),
        pytest.param({"modalities": ["text", "tools", "vision"]}, id="modalities"),
    ],
)
def test_seed_official_preserves_published_version_and_entry_on_non_digest_field_changes(
    tmp_path, field_overrides
):
    environment_release, suite_release = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        splits={"task-1": "train", "task-2": "test"},
        digest_suffix="non-digest-immutability",
    )
    initial_manifest = _write_manifest(
        tmp_path, [_sample_official_row(version="1.0.0")], filename="initial.json"
    )
    assert seed_official(manifest_path=initial_manifest).published == ["retail"]

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    original_title = entry.title
    original_summary = entry.summary
    original_snapshot = {
        "license_spdx": version.license_spdx,
        "data_licenses": list(version.data_licenses),
        "license_notice": version.license_notice,
        "answer_exposure": version.answer_exposure,
        "packaging_kind": version.packaging_kind,
        "runtime_kind": version.runtime_kind,
        "domain": version.domain,
        "modalities": list(version.modalities),
        "environment_digest": version.environment_digest,
        "suite_digest": version.suite_digest,
        "published_at": version.published_at,
    }
    assert version.environment_digest == environment_release.digest
    assert version.suite_digest == suite_release.digest

    mutated_manifest = _write_manifest(
        tmp_path,
        [
            _sample_official_row(
                version="1.0.0",
                title="Mutated Retail Title",
                summary="Mutated retail summary.",
                **field_overrides,
            )
        ],
        filename="mutated.json",
    )
    drifted = seed_official(manifest_path=mutated_manifest)

    assert drifted.published == []
    assert drifted.unpublished == {}
    assert drifted.skipped_immutable == {
        "retail": ImmutableVersionReason.VERSION_CONTENT_CHANGED.value
    }

    entry.refresh_from_db()
    version.refresh_from_db()
    assert entry.title == original_title
    assert entry.summary == original_summary
    assert entry.latest_version_id == version.id
    for field_name, expected_value in original_snapshot.items():
        assert getattr(version, field_name) == expected_value


def test_seed_official_preserves_published_version_on_lock_removal_and_split_counts_change(
    tmp_path,
):
    environment_release, suite_release = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        splits={"task-1": "train", "task-2": "test"},
        locked=False,
        digest_suffix="lock-and-splits",
    )
    initial_manifest = _write_manifest(
        tmp_path, [_sample_official_row(version="1.0.0")], filename="initial.json"
    )
    assert seed_official(manifest_path=initial_manifest).published == ["retail"]

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    original_title = entry.title
    original_summary = entry.summary
    assert version.certification_status == EnvHubVersion.Certification.NONE
    assert version.split_counts == {"train": 1, "test": 1}

    # Changing non-empty split_counts during late certification is refused.
    lock_timestamp = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    lock = HarnessReleaseLock._base_manager.create(
        suite=suite_release,
        digest=_digest(f"lock:{suite_release.digest}:changed-splits"),
        document={
            "schema_version": "futureagi.ready-release-lock.v1",
            "environment": environment_release.digest,
            "suite": suite_release.digest,
            "splits": {"task-1": "train", "task-2": "train"},
            "train": 2,
            "test": 0,
            "scorer": {"suite": suite_release.digest, "policy_profile": {}},
            "proof_sha256": "0" * 64,
        },
        locked_at=lock_timestamp,
    )
    mutated_manifest = _write_manifest(
        tmp_path,
        [
            _sample_official_row(
                version="1.0.0",
                title="Mutated Title",
                summary="Mutated summary.",
            )
        ],
        filename="mutated_title.json",
    )
    split_drift = seed_official(manifest_path=mutated_manifest)
    assert split_drift.published == []
    assert split_drift.skipped_immutable == {
        "retail": ImmutableVersionReason.VERSION_CONTENT_CHANGED.value
    }
    entry.refresh_from_db()
    version.refresh_from_db()
    assert entry.title == original_title
    assert entry.summary == original_summary
    assert version.certification_status == EnvHubVersion.Certification.NONE
    assert version.certified_at is None
    assert version.split_counts == {"train": 1, "test": 1}

    # Late certification with matching non-empty split_counts succeeds.
    lock.document["splits"] = {"task-1": "train", "task-2": "test"}
    lock.document["train"] = 1
    lock.document["test"] = 1
    lock.save(update_fields=["document"])
    certified = seed_official(manifest_path=initial_manifest)
    assert certified.published == ["retail"]
    assert certified.skipped_immutable == {}
    version.refresh_from_db()
    assert version.certification_status == EnvHubVersion.Certification.CERTIFIED
    assert version.certified_at == lock_timestamp
    assert version.split_counts == {"train": 1, "test": 1}

    # Removing the lock (soft-deleted or absent: CERTIFIED -> NONE) is refused and leaves version & entry untouched.
    lock.delete()
    for _ in range(2):
        lock_removed = seed_official(manifest_path=mutated_manifest)
        assert lock_removed.published == []
        assert lock_removed.skipped_immutable == {
            "retail": ImmutableVersionReason.VERSION_CONTENT_CHANGED.value
        }
        entry.refresh_from_db()
        version.refresh_from_db()
        assert entry.title == original_title
        assert entry.summary == original_summary
        assert version.certification_status == EnvHubVersion.Certification.CERTIFIED
        assert version.certified_at == lock_timestamp
        assert version.split_counts == {"train": 1, "test": 1}
        HarnessReleaseLock._base_manager.filter(pk=lock.pk).delete()


@pytest.mark.parametrize(
    ("clear_environment_digest", "clear_suite_digest"),
    [
        pytest.param(True, True, id="both_empty"),
        pytest.param(True, False, id="env_empty"),
        pytest.param(False, True, id="suite_empty"),
    ],
)
def test_seed_official_preserves_empty_digest_published_version(
    tmp_path, clear_environment_digest, clear_suite_digest
):
    environment_release, suite_release = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        digest_suffix="empty-digest-guard",
    )
    publisher = ensure_official_publisher()
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="retail",
        visibility=EnvHubVisibility.PUBLIC,
        title="Original Retail Title",
        summary="Original retail summary.",
        status=EnvHubEntryStatus.LISTED,
    )
    original_published_at = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    version = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubVersion.Packaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx=KnownLicenseSpdx.APACHE_2_0.value,
        license_notice="Copyright Future AGI. Licensed under the Apache License, Version 2.0.",
        data_licenses=[],
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text", "tools"],
        answer_exposure=EnvHubVersion.AnswerExposure.PUBLIC_UPSTREAM,
        environment_release=None if clear_environment_digest else environment_release,
        suite_release=None if clear_suite_digest else suite_release,
        environment_digest=""
        if clear_environment_digest
        else environment_release.digest,
        suite_digest="" if clear_suite_digest else suite_release.digest,
        published_at=original_published_at,
    )
    entry.latest_version = version
    entry.save(update_fields=["latest_version"])

    manifest_path = _write_manifest(
        tmp_path,
        [
            _sample_official_row(
                version="1.0.0",
                title="Mutated Retail Title",
                summary="Mutated retail summary.",
            )
        ],
    )
    result = seed_official(manifest_path=manifest_path)

    assert result.published == []
    assert result.unpublished == {}
    assert result.skipped_immutable == {
        "retail": ImmutableVersionReason.VERSION_CONTENT_CHANGED.value
    }

    entry.refresh_from_db()
    version.refresh_from_db()
    assert entry.title == "Original Retail Title"
    assert entry.summary == "Original retail summary."
    assert version.published_at == original_published_at
    assert version.environment_digest == (
        "" if clear_environment_digest else environment_release.digest
    )
    assert version.suite_digest == ("" if clear_suite_digest else suite_release.digest)
    assert version.environment_release_id == (
        None if clear_environment_digest else environment_release.id
    )
    assert version.suite_release_id == (
        None if clear_suite_digest else suite_release.id
    )


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_seed_official_missing_sealed_suite_withdrawal_preserves_version_snapshot_across_repeat_runs(
    tmp_path,
):
    cache.clear()
    client = APIClient()
    detail_url = (
        f"/simulate/api/hub/public/environments/{OFFICIAL_PUBLISHER_HANDLE}/retail/"
    )
    environment_release, suite_release = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        splits={"task-1": "train", "task-2": "test"},
        locked=True,
        digest_suffix="withdraw-missing-suite",
    )
    manifest_path = _write_manifest(tmp_path, [_sample_official_row(version="1.0.0")])
    assert seed_official(manifest_path=manifest_path).published == ["retail"]
    assert client.get(detail_url).status_code == 200

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    original_certified_at = version.certified_at
    original_data_licenses = list(version.data_licenses)
    assert original_certified_at is not None

    suite_release.deleted = True
    suite_release.save(update_fields=["deleted"])

    for _ in range(2):
        refused = seed_official(manifest_path=manifest_path)
        assert refused.published == []
        assert refused.unpublished == {
            "retail": UnpublishedReason.MISSING_SEALED_SUITE.value
        }

        entry.refresh_from_db()
        version.refresh_from_db()
        assert entry.latest_version_id is None
        assert version.published_at is None
        assert public_versions().filter(entry=entry).count() == 0
        assert client.get(detail_url).status_code == 404
        assert version.environment_digest == environment_release.digest
        assert version.suite_digest == suite_release.digest
        assert version.environment_release_id == environment_release.id
        assert version.suite_release_id == suite_release.id
        assert version.task_count == 2
        assert version.split_counts == {"train": 1, "test": 1}
        assert version.certification_status == EnvHubVersion.Certification.CERTIFIED
        assert version.certified_at == original_certified_at
        assert version.license_spdx == KnownLicenseSpdx.APACHE_2_0.value
        assert version.data_licenses == original_data_licenses
        assert version.byo_only is False


@pytest.mark.parametrize(
    ("refusal_overrides", "expected_reason"),
    [
        pytest.param(
            {"confirmed_by": None},
            UnpublishedReason.MISSING_CONFIRMATION.value,
            id="missing_confirmation",
        ),
        pytest.param(
            {
                "data_licenses": [
                    {
                        "spdx": KnownLicenseSpdx.CC_BY_NC_4_0.value,
                        "holder": "Upstream",
                        "source_url": "https://example.org/nc",
                        "attribution": "Non-commercial data",
                    }
                ]
            },
            UnpublishedReason.LICENSE_NOT_ALLOWED.value,
            id="license_not_allowed",
        ),
    ],
)
def test_seed_official_refusal_with_drifted_digests_withdraws_and_preserves_original_metadata(
    tmp_path, refusal_overrides, expected_reason
):
    env_a, suite_a = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        splits={"task-1": "train", "task-2": "test"},
        locked=True,
        digest_suffix="refusal-drift-a",
    )
    env_b, suite_b = _create_system_release_pair(
        env_name="retail",
        suite_name="retail_base",
        suite_manifest={
            "name": "retail_base",
            "scenarios": [
                {"key": "task-1", "path": "scenarios/task-1", "origin": "base"},
                {"key": "task-2", "path": "scenarios/task-2", "origin": "base"},
                {"key": "task-3", "path": "scenarios/task-3", "origin": "base"},
            ],
        },
        splits={"task-1": "train", "task-2": "train", "task-3": "test"},
        locked=False,
        digest_suffix="refusal-drift-b",
    )
    ready_a = tmp_path / "ready_a.json"
    ready_a.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": env_a.digest,
                        "suite": suite_a.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ready_b = tmp_path / "ready_b.json"
    ready_b.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": env_b.digest,
                        "suite": suite_b.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    confirmed_manifest = _write_manifest(
        tmp_path, [_sample_official_row(version="1.0.0")], filename="confirmed.json"
    )
    assert seed_official(
        manifest_path=confirmed_manifest, ready_environments_path=ready_a
    ).published == ["retail"]

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    original_certified_at = version.certified_at
    original_data_licenses = list(version.data_licenses)
    original_notice = version.license_notice

    refusing_manifest = _write_manifest(
        tmp_path,
        [_sample_official_row(version="1.0.0", **refusal_overrides)],
        filename="refusing.json",
    )
    for _ in range(2):
        refused = seed_official(
            manifest_path=refusing_manifest, ready_environments_path=ready_b
        )
        assert refused.published == []
        assert refused.unpublished == {"retail": expected_reason}

        entry.refresh_from_db()
        version.refresh_from_db()
        assert entry.latest_version_id is None
        assert version.published_at is None
        assert public_versions().filter(entry=entry).count() == 0
        assert version.environment_digest == env_a.digest
        assert version.suite_digest == suite_a.digest
        assert version.environment_release_id == env_a.id
        assert version.suite_release_id == suite_a.id
        assert version.task_count == 2
        assert version.split_counts == {"train": 1, "test": 1}
        assert version.certification_status == EnvHubVersion.Certification.CERTIFIED
        assert version.certified_at == original_certified_at
        assert version.license_spdx == KnownLicenseSpdx.APACHE_2_0.value
        assert version.data_licenses == original_data_licenses
        assert version.license_notice == original_notice
        assert version.byo_only is False
        assert version.commercial_safe is True


@override_settings(ENV_HUB_PUBLIC_API=True)
@pytest.mark.parametrize("delete_target", ["environment", "suite"])
def test_seed_official_strict_ready_pins_withdraws_when_newer_pinned_release_soft_deleted(
    tmp_path, delete_target
):
    cache.clear()
    client = APIClient()
    detail_url = (
        f"/simulate/api/hub/public/environments/{OFFICIAL_PUBLISHER_HANDLE}/retail/"
    )
    _create_system_release_pair(
        env_name="retail", suite_name="retail_base", digest_suffix="strict-v1"
    )
    env_v2, suite_v2 = _create_system_release_pair(
        env_name="retail", suite_name="retail_base", digest_suffix="strict-v2"
    )
    ready_v2 = tmp_path / "ready_v2.json"
    ready_v2.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": env_v2.digest,
                        "suite": suite_v2.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manifest_path = _write_manifest(tmp_path, [_sample_official_row(version="1.0.0")])

    assert seed_official(
        manifest_path=manifest_path, ready_environments_path=ready_v2
    ).published == ["retail"]
    assert client.get(detail_url).status_code == 200

    if delete_target == "environment":
        env_v2.deleted = True
        env_v2.save(update_fields=["deleted"])
    else:
        suite_v2.deleted = True
        suite_v2.save(update_fields=["deleted"])

    after_delete = seed_official(
        manifest_path=manifest_path, ready_environments_path=ready_v2
    )
    assert after_delete.published == []
    assert after_delete.skipped_immutable == {}
    assert after_delete.unpublished == {
        "retail": UnpublishedReason.MISSING_SEALED_SUITE.value
    }

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    assert entry.latest_version_id is None
    assert version.published_at is None
    assert version.environment_digest == env_v2.digest
    assert version.suite_digest == suite_v2.digest
    assert public_versions().filter(entry=entry).count() == 0
    assert client.get(detail_url).status_code == 404


def test_seed_official_strict_ready_pins_refuses_bumped_version_with_undownloaded_pin(
    tmp_path,
):
    env_v1, suite_v1 = _create_system_release_pair(
        env_name="retail", suite_name="retail_base", digest_suffix="bump-v1"
    )
    ready_v1 = tmp_path / "ready_v1.json"
    ready_v1.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": env_v1.digest,
                        "suite": suite_v1.digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert seed_official(
        manifest_path=_write_manifest(
            tmp_path, [_sample_official_row(version="1.0.0")], filename="v1_0_0.json"
        ),
        ready_environments_path=ready_v1,
    ).published == ["retail"]

    missing_env_digest = _digest("env:retail:None:bump-v2")
    missing_suite_digest = _digest("suite:retail_base:None:bump-v2")
    ready_v2 = tmp_path / "ready_v2.json"
    ready_v2.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "retail",
                        "environment": missing_env_digest,
                        "suite": missing_suite_digest,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manifest_v1_0_1 = _write_manifest(
        tmp_path, [_sample_official_row(version="1.0.1")], filename="v1_0_1.json"
    )

    refused = seed_official(
        manifest_path=manifest_v1_0_1, ready_environments_path=ready_v2
    )
    assert refused.published == []
    assert refused.skipped_immutable == {}
    assert refused.unpublished == {
        "retail": UnpublishedReason.MISSING_SEALED_SUITE.value
    }

    entry = EnvHubEntry.no_workspace_objects.get(
        publisher__handle=OFFICIAL_PUBLISHER_HANDLE, name="retail"
    )
    version_1_0_0 = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.0")
    version_1_0_1 = EnvHubVersion.no_workspace_objects.get(entry=entry, version="1.0.1")
    assert entry.latest_version_id == version_1_0_0.id
    assert version_1_0_0.published_at is not None
    assert version_1_0_0.environment_digest == env_v1.digest
    assert version_1_0_1.published_at is None
    assert version_1_0_1.environment_digest == ""
    assert version_1_0_1.suite_digest == ""
    assert version_1_0_1.environment_release_id is None
    assert version_1_0_1.suite_release_id is None

    # Once the pinned v2 releases arrive, 1.0.1 publishes cleanly with v2 digests.
    env_v2, suite_v2 = _create_system_release_pair(
        env_name="retail", suite_name="retail_base", digest_suffix="bump-v2"
    )
    assert env_v2.digest == missing_env_digest
    assert suite_v2.digest == missing_suite_digest

    published = seed_official(
        manifest_path=manifest_v1_0_1, ready_environments_path=ready_v2
    )
    assert published.published == ["retail"]
    assert published.unpublished == {}
    entry.refresh_from_db()
    version_1_0_1.refresh_from_db()
    assert entry.latest_version_id == version_1_0_1.id
    assert version_1_0_1.published_at is not None
    assert version_1_0_1.environment_digest == env_v2.digest
    assert version_1_0_1.suite_digest == suite_v2.digest
