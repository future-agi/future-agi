"""Tests for `manage.py export_env_catalog` and the committed sample catalog."""

from __future__ import annotations

import hashlib
import io
import json
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from jsonschema import Draft202012Validator
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessReleaseLock,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubReplayOutcome,
    EnvHubVisibility,
)
from simulate.serializers.env_hub import (
    CATALOG_SCHEMA_ID,
    CatalogDataSource,
    CatalogGroup,
    load_catalog_schema,
    validate_catalog_document,
)
from simulate.services.env_hub.preview import PreviewSplit, WithheldKind, build_preview
from simulate.services.env_hub.publishing import (
    OFFICIAL_MANIFEST_PATH,
    OFFICIAL_PUBLISHER_HANDLE,
    seed_official,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_SUITE,
    SOURCE_MODE_PINNED_ARCHIVE,
)

pytestmark = pytest.mark.django_db

BASE_URL = "/simulate/api/hub/public/environments/"
SIMULATE_DIR = Path(__file__).resolve().parent.parent
READY_ENVIRONMENTS_PATH = SIMULATE_DIR / "ready_environments.json"
PUBLIC_BENCHMARK_CATALOG_PATH = (
    SIMULATE_DIR / "services" / "public_benchmark_catalog.json"
)
COMMITTED_SAMPLE_PATH = (
    SIMULATE_DIR / "services" / "env_hub" / "sample" / "env-catalog.sample.json"
)

SAMPLE_SEED_TIMESTAMP = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
EMPTY_CATALOG_GENERATED_AT = "1970-01-01T00:00:00Z"

XE21_UNCONFIRMED_NAMES = frozenset(
    {
        "math-500",
        "swe-rebench-v2",
        "swe-bench-verified",
        "ctf-security-bench",
    }
)
SQL_WRITE_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP)\b",
    re.IGNORECASE,
)

READY_PREVIEW_TASKS: dict[str, list[dict[str, Any]]] = {
    "banking": [
        {
            "id": "banking-train-001",
            "title": "Investigate a duplicate card charge",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "A customer reports two identical card charges from the same merchant. Verify the transactions and open a dispute for the duplicate charge.",
            "category": "disputes",
            "modalities": ["text", "tools"],
            "tools": ["get_account", "list_transactions", "create_dispute"],
        }
    ],
    "clinic-scheduling": [
        {
            "id": "clinic-train-001",
            "title": "Reschedule a follow-up visit",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Verify the patient's identity, cancel Tuesday's follow-up appointment, and book the earliest available morning slot on Thursday.",
            "category": "scheduling",
            "modalities": ["audio", "text", "tools"],
            "tools": ["lookup_patient", "list_slots", "reschedule_appointment"],
        }
    ],
    "hr-operations": [
        {
            "id": "hr-train-001",
            "title": "Submit a parental leave request",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Confirm the employee's leave balance, check eligibility under policy, and submit a parental leave request for the requested dates.",
            "category": "leave_management",
            "modalities": ["text", "tools"],
            "tools": ["get_employee", "get_leave_balance", "submit_leave_request"],
        }
    ],
    "internal-it": [
        {
            "id": "it-train-001",
            "title": "Provision repository read access",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Verify manager approval on the access ticket and grant read-only repository access to the requesting engineer.",
            "category": "access_provisioning",
            "modalities": ["text", "tools"],
            "tools": ["get_ticket", "check_approval", "grant_access"],
        }
    ],
    "internal-knowledge": [
        {
            "id": "knowledge-train-001",
            "title": "Answer an expense reimbursement policy question",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Search the internal travel and expense policy to find the daily meal cap for domestic travel and cite the policy section.",
            "category": "policy_qa",
            "modalities": ["text", "tools"],
            "tools": ["search_docs", "get_document"],
        }
    ],
    "retail": [
        {
            "id": "retail-train-001",
            "title": "Refund a duplicate charge on a delivered order",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Find the customer's recent order, confirm that the card was charged twice, and issue a refund for the duplicate payment.",
            "category": "billing",
            "modalities": ["text", "tools"],
            "tools": ["find_order", "get_payment_history", "issue_refund"],
        },
        {
            "id": "retail-train-002",
            "title": "Exchange a shirt for a larger size",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Check return window eligibility for the customer's delivered order, confirm medium inventory is available, and process the exchange.",
            "category": "exchanges",
            "modalities": ["text", "tools"],
            "tools": ["find_order", "check_inventory", "create_exchange"],
        },
    ],
    "saas-subscriptions": [
        {
            "id": "saas-train-001",
            "title": "Add three seats to an annual plan",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Locate the organization's active annual subscription, preview the prorated invoice for three additional seats, and apply the seat update.",
            "category": "billing",
            "modalities": ["text", "tools"],
            "tools": ["get_subscription", "preview_proration", "update_seats"],
        }
    ],
    "sales-intake": [
        {
            "id": "sales-train-001",
            "title": "Qualify an inbound enterprise lead",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Capture team size, deployment timeline, and compliance needs from the prospect, then create a qualified CRM opportunity.",
            "category": "qualification",
            "modalities": ["text", "tools"],
            "tools": ["lookup_account", "create_opportunity", "assign_owner"],
        }
    ],
    "service-scheduling": [
        {
            "id": "service-train-001",
            "title": "Dispatch a technician for an urgent HVAC repair",
            "split": PreviewSplit.TRAIN.value,
            "instruction": "Verify the service address and warranty coverage, then schedule the earliest certified technician in the customer's zip code.",
            "category": "dispatch",
            "modalities": ["audio", "text", "tools"],
            "tools": ["lookup_customer", "find_technicians", "book_dispatch"],
        }
    ],
}


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def anon_client() -> APIClient:
    return APIClient()


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(
        name=f"EnvHubExportOrg-{uuid.uuid4().hex[:8]}",
        display_name="Env Hub Export Org",
    )


@contextmanager
def assert_no_sql_writes() -> Iterator[CaptureQueriesContext]:
    with CaptureQueriesContext(connection) as captured:
        yield captured
    write_queries = [
        query["sql"]
        for query in captured.captured_queries
        if SQL_WRITE_PATTERN.search(query["sql"])
    ]
    assert write_queries == [], f"export_env_catalog executed write SQL: {write_queries}"


def _digest(seed_text: str) -> str:
    return "sha256:" + hashlib.sha256(seed_text.encode("utf-8")).hexdigest()


def _seed_official_sample_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seed the deterministic official test database used to build env-catalog.sample.json."""
    monkeypatch.setattr(timezone, "now", lambda: SAMPLE_SEED_TIMESTAMP)

    official_doc = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
    for entry in official_doc["entries"]:
        if entry["name"] not in XE21_UNCONFIRMED_NAMES:
            entry["confirmed_by"] = "Future AGI Release Team"
            entry["confirmed_on"] = "2026-12-20"
    confirmed_manifest_path = tmp_path / "env_hub_official_confirmed.json"
    confirmed_manifest_path.write_text(
        json.dumps(official_doc, indent=2),
        encoding="utf-8",
    )

    ready_doc = json.loads(READY_ENVIRONMENTS_PATH.read_text(encoding="utf-8"))
    for ready_entry in ready_doc["environments"]:
        env_name = ready_entry["name"]
        suite_name = f"{env_name}_base"
        env_digest = ready_entry["environment"]
        suite_digest = ready_entry["suite"]

        environment_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            digest=env_digest,
            name=env_name,
            object_key=f"harness-releases/ready/{env_name}.tar.gz",
            manifest={"name": env_name},
        )
        suite_release = HarnessSuiteRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            digest=suite_digest,
            name=suite_name,
            environment=environment_release,
            object_key=f"harness-releases/ready/{suite_name}.tar.gz",
            manifest={
                "name": suite_name,
                "split_counts": {"train": 30, "test": 10},
            },
        )
        HarnessReleaseLock._base_manager.create(
            suite=suite_release,
            digest=_digest(f"ready-lock:{suite_digest}"),
            document={
                "schema_version": "futureagi.ready-release-lock.v1",
                "environment": env_digest,
                "suite": suite_digest,
                "train": 30,
                "test": 10,
                "scorer": {"suite": suite_digest, "policy_profile": {}},
                "proof_sha256": "0" * 64,
            },
            locked_at=SAMPLE_SEED_TIMESTAMP,
        )

    benchmark_doc = json.loads(
        PUBLIC_BENCHMARK_CATALOG_PATH.read_text(encoding="utf-8")
    )
    for benchmark in benchmark_doc["benchmarks"]:
        benchmark_id = benchmark["id"]
        default_revision_id = benchmark["default_revision"]
        default_revision = next(
            rev
            for rev in benchmark["available_revisions"]
            if rev["revision"] == default_revision_id
        )
        release_prefix = default_revision["release_prefix"]
        has_pinned_archive = bool(default_revision.get("pinned_archive_sha256"))
        source_mode = (
            SOURCE_MODE_PINNED_ARCHIVE
            if has_pinned_archive
            else SOURCE_MODE_BUNDLED_SUITE
        )
        default_splits = benchmark["default_splits"]
        test_only = bool(default_splits.get("test_only", False))
        rl_allowed = bool(default_splits.get("rl_allowed", False))

        env_manifest: dict[str, Any] = {
            "name": release_prefix,
            "source": "public_benchmark",
            "benchmark_id": benchmark_id,
            "source_mode": source_mode,
            "upstream_total_tasks": benchmark["upstream_total_tasks"],
            "upstream_url": benchmark["upstream_url"],
            "test_only": test_only,
            "rl_allowed": rl_allowed,
        }
        suite_manifest: dict[str, Any] = {
            "name": f"{release_prefix}-suite",
            "source": "public_benchmark",
            "benchmark_id": benchmark_id,
            "source_mode": source_mode,
            "test_only": test_only,
            "rl_allowed": rl_allowed,
        }
        if has_pinned_archive:
            suite_manifest["split_counts"] = {
                "train": int(default_splits["train"]),
                "test": int(default_splits["test"]),
            }
        else:
            known_failure = benchmark.get("known_failure_task")
            suite_manifest["scenarios"] = [
                {
                    "key": task_key,
                    "path": f"scenarios/{task_key}",
                    "origin": "base",
                    "split": (
                        "test"
                        if test_only or task_key == known_failure
                        else "train"
                    ),
                }
                for task_key in benchmark["reference_tasks"]
            ]

        environment_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            digest=_digest(f"benchmark-env:{benchmark_id}:{default_revision_id}"),
            name=release_prefix,
            object_key=f"harness-releases/benchmarks/{release_prefix}.tar.gz",
            manifest=env_manifest,
        )
        HarnessSuiteRelease.no_workspace_objects.create(
            organization=None,
            workspace=None,
            digest=_digest(f"benchmark-suite:{benchmark_id}:{default_revision_id}"),
            name=f"{release_prefix}-suite",
            environment=environment_release,
            object_key=f"harness-releases/benchmarks/{release_prefix}-suite.tar.gz",
            manifest=suite_manifest,
        )

    seed_result = seed_official(
        manifest_path=confirmed_manifest_path,
        ready_environments_path=READY_ENVIRONMENTS_PATH,
    )
    assert len(seed_result.published) == 27
    assert set(seed_result.unpublished) == XE21_UNCONFIRMED_NAMES

    for entry_name, raw_tasks in READY_PREVIEW_TASKS.items():
        version = EnvHubVersion.no_workspace_objects.get(
            entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE,
            entry__name=entry_name,
            version="1.0.0",
        )
        version.preview = build_preview(raw_tasks)
        version.save(update_fields=["preview", "updated_at"])


def _list_projection(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        **entry,
        "preview": {"tasks": []},
        "eval_cards": [],
        "replays": [],
    }


def _create_publisher(
    organization: Organization,
    *,
    handle: str,
    tier: str = Publisher.Tier.OFFICIAL,
    display_name: str = "Future AGI",
    website: str = "https://futureagi.com",
    suspended_at: datetime | None = None,
    erased_at: datetime | None = None,
) -> Publisher:
    return Publisher.objects.create(
        handle=handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=None if erased_at is not None else organization,
        display_name=display_name,
        website=website,
        tier=tier,
        suspended_at=suspended_at,
        erased_at=erased_at,
    )


def _create_entry(
    publisher: Publisher,
    *,
    name: str,
    visibility: str = EnvHubVisibility.PUBLIC,
    status: str = EnvHubEntryStatus.LISTED,
    owner_org: Organization | None = None,
    title: str = "Sample Environment",
    summary: str = "Sample environment summary.",
) -> EnvHubEntry:
    return EnvHubEntry.objects.create(
        publisher=publisher,
        name=name,
        visibility=visibility,
        owner_org=owner_org,
        title=title,
        summary=summary,
        status=status,
    )


def _create_version(
    entry: EnvHubEntry,
    *,
    version: str = "1.0.0",
    set_latest: bool = True,
    published: bool = True,
    **overrides: Any,
) -> EnvHubVersion:
    now = timezone.now()
    defaults: dict[str, Any] = {
        "entry": entry,
        "version": version,
        "semver_key": semver_key(version),
        "packaging_kind": EnvHubPackaging.RELEASE_PAIR,
        "runtime_kind": "postgres_world",
        "license_spdx": "Apache-2.0",
        "license_notice": "Licensed under Apache-2.0.",
        "data_licenses": [],
        "commercial_safe": True,
        "byo_only": False,
        "domain": "retail",
        "modalities": ["text", "tools"],
        "task_count": 40,
        "split_counts": {"train": 30, "test": 10},
        "certification_status": EnvHubCertification.CERTIFIED,
        "certified_at": now - timedelta(hours=1),
        "environment_digest": _digest(f"env:{entry.name}:{version}"),
        "suite_digest": _digest(f"suite:{entry.name}:{version}"),
        "answer_exposure": EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        "withheld_globs": [],
        "preview": {"tasks": READY_PREVIEW_TASKS["retail"][:1]},
        "published_at": now if published else None,
    }
    defaults.update(overrides)
    created = EnvHubVersion.objects.create(**defaults)
    if set_latest:
        entry.latest_version = created
        entry.save(update_fields=["latest_version"])
    return created


# --- 1. Empty catalog boundary --------------------------------------------------------------


@override_settings(ENV_HUB_PUBLIC_API=False)
def test_export_empty_catalog_is_schema_valid_deterministic_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    first_out = tmp_path / "empty-1.json"
    second_out = tmp_path / "empty-2.json"

    monkeypatch.setattr(
        timezone, "now", lambda: datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    )
    with assert_no_sql_writes() as captured:
        call_command("export_env_catalog", out=str(first_out), stdout=io.StringIO())
    assert len(captured.captured_queries) == 1

    monkeypatch.setattr(
        timezone, "now", lambda: datetime(2026, 12, 21, 14, 30, 0, tzinfo=UTC)
    )
    with assert_no_sql_writes():
        call_command("export_env_catalog", out=str(second_out), stdout=io.StringIO())

    first_bytes = first_out.read_bytes()
    assert first_bytes == second_out.read_bytes()

    document = json.loads(first_bytes.decode("utf-8"))
    validate_catalog_document(document)
    assert document == {
        "schema": CATALOG_SCHEMA_ID,
        "generated_at": EMPTY_CATALOG_GENERATED_AT,
        "entries": [],
    }


# --- 2. Seeded test DB export == committed sample == public list & detail API ---------------


def test_export_seeded_catalog_matches_committed_sample_byte_for_byte_and_public_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    anon_client: APIClient,
):
    _seed_official_sample_database(tmp_path, monkeypatch)

    first_out = tmp_path / "catalog-run-1.json"
    second_out = tmp_path / "catalog-run-2.json"

    # Works while ENV_HUB_PUBLIC_API is OFF and is independent of wall-clock export time.
    with override_settings(ENV_HUB_PUBLIC_API=False):
        monkeypatch.setattr(
            timezone, "now", lambda: datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)
        )
        with assert_no_sql_writes() as captured:
            call_command(
                "export_env_catalog", "--out", str(first_out), stdout=io.StringIO()
            )
        assert len(captured.captured_queries) <= 3
        for query in captured.captured_queries:
            assert "certification_report" not in query["sql"].lower()

        monkeypatch.setattr(
            timezone, "now", lambda: datetime(2026, 12, 22, 18, 45, 12, tzinfo=UTC)
        )
        with assert_no_sql_writes():
            call_command(
                "export_env_catalog", "--out", str(second_out), stdout=io.StringIO()
            )

    first_bytes = first_out.read_bytes()
    second_bytes = second_out.read_bytes()
    assert first_bytes == second_bytes

    assert COMMITTED_SAMPLE_PATH.is_file(), (
        f"Missing committed sample at {COMMITTED_SAMPLE_PATH}"
    )
    assert first_bytes == COMMITTED_SAMPLE_PATH.read_bytes()

    exported = json.loads(first_bytes.decode("utf-8"))
    validate_catalog_document(exported)
    Draft202012Validator(load_catalog_schema()).validate(exported)

    assert exported["schema"] == CATALOG_SCHEMA_ID
    assert exported["generated_at"] == "2026-12-20T00:00:00Z"
    assert len(exported["entries"]) == 27

    refs = [entry["ref"] for entry in exported["entries"]]
    assert refs == sorted(refs)

    names = {entry["name"] for entry in exported["entries"]}
    assert names.isdisjoint(XE21_UNCONFIRMED_NAMES)

    entries_by_name = {entry["name"]: entry for entry in exported["entries"]}
    env_group = [
        entry
        for entry in exported["entries"]
        if entry["group"] == CatalogGroup.ENVIRONMENTS.value
    ]
    preview_group = [
        entry
        for entry in exported["entries"]
        if entry["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
    ]
    assert len(env_group) == 12
    assert len(preview_group) == 15
    assert all(
        entry["data_source"] == CatalogDataSource.FULL.value for entry in env_group
    )
    assert all(
        entry["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
        and entry["ors_name"] is None
        and entry["certification"]["status"] == EnvHubCertification.NONE.value
        for entry in preview_group
    )

    retail = entries_by_name["retail"]
    assert retail["ors_name"] == "retail@retail_base"
    assert retail["certification"] == {
        "status": EnvHubCertification.CERTIFIED.value,
        "certified_at": "2026-12-20T00:00:00Z",
    }
    assert len(retail["preview"]["tasks"]) == 2
    assert all(
        task["split"] == PreviewSplit.TRAIN.value
        for task in retail["preview"]["tasks"]
    )
    assert retail["withheld"] == {
        "test_tasks": 10,
        "kinds": [WithheldKind.HELD_OUT_TASKS.value],
    }

    assert entries_by_name["hr-operations"]["ors_name"] == "hr@hr_base"
    assert (
        entries_by_name["tau-bench-retail"]["ors_name"]
        == "tau-59a200c-retail@tau-59a200c-retail-suite"
    )
    assert entries_by_name["tau-bench-airline"]["ors_name"] is None

    # Every committed entry carries attribution/notice, honest exposure, and no forbidden keys.
    sample_text = first_bytes.decode("utf-8")
    assert not re.search(
        r'"(?:withheld_globs|test_task_ids|answer|private|certification_report|object_key|archive_sha256|media_key)"',
        sample_text,
    )
    for entry in exported["entries"]:
        assert entry["notice"]
        assert len(entry["licenses"]) >= 2
        assert all(
            lic["spdx"] and lic["holder"] and lic["source_url"] and lic["attribution"]
            for lic in entry["licenses"]
        )
        assert entry["answer_exposure"] == EnvHubAnswerExposure.PUBLIC_UPSTREAM.value

    # Exact parity with the public list, detail, tasks, and replays endpoints across all 27 entries.
    with override_settings(ENV_HUB_PUBLIC_API=True):
        list_response = anon_client.get(BASE_URL)
        assert list_response.status_code == 200
        list_body = list_response.json()
        assert list_body["total"] == len(exported["entries"])
        assert list_body["entries"] == [
            _list_projection(entry) for entry in exported["entries"]
        ]

        for exported_entry in exported["entries"]:
            name = exported_entry["name"]
            detail_resp = anon_client.get(
                f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{name}/"
            )
            assert detail_resp.status_code == 200
            assert detail_resp.json()["entry"] == exported_entry

            tasks_resp = anon_client.get(
                f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{name}/tasks/"
            )
            assert tasks_resp.status_code == 200
            tasks_body = tasks_resp.json()
            assert tasks_body["tasks"] == exported_entry["preview"]["tasks"]
            assert tasks_body["withheld"] == {
                **exported_entry["withheld"],
                "answer_exposure": exported_entry["answer_exposure"],
            }

            replays_resp = anon_client.get(
                f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{name}/replays/"
            )
            assert replays_resp.status_code == 200
            assert replays_resp.json()["replays"] == exported_entry["replays"]


# --- 3. Multi-publisher sorting, eval cards, replays, forks, filtering & leak guard ---------


def test_export_includes_eval_cards_replays_forks_and_excludes_non_public_and_secrets(
    tmp_path: Path,
    org: Organization,
    anon_client: APIClient,
    monkeypatch: pytest.MonkeyPatch,
):
    base_time = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: base_time)

    # Create publishers out of alphabetical order to prove deterministic sorting.
    zeta_pub = _create_publisher(
        org, handle="zeta-labs", tier=Publisher.Tier.COMMUNITY, display_name="Zeta Labs"
    )
    official_pub = _create_publisher(
        org, handle="futureagi", tier=Publisher.Tier.OFFICIAL, display_name="Future AGI"
    )
    alpha_pub = _create_publisher(
        org, handle="alpha-org", tier=Publisher.Tier.VERIFIED, display_name="Alpha Org"
    )
    suspended_pub = _create_publisher(
        org,
        handle="suspended-org",
        tier=Publisher.Tier.COMMUNITY,
        suspended_at=base_time,
    )
    erased_pub = _create_publisher(
        org,
        handle="erased-org",
        tier=Publisher.Tier.COMMUNITY,
        erased_at=base_time,
    )

    # Official parent with planted internal/held-out secrets that must never leak.
    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=_digest("env:retail-live"),
        name="retail",
        object_key="harness-releases/SECRET_ENV_OBJ_01.tar.gz",
        manifest={"name": "retail"},
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=_digest("suite:retail-live"),
        name="retail_base",
        environment=env_release,
        object_key="harness-releases/SECRET_SUITE_OBJ_02.tar.gz",
        manifest={
            "name": "retail_base",
            "scenarios": [
                {
                    "key": "HELDOUT_SECRET_ID_03",
                    "title": "HELDOUT_SECRET_TITLE_04",
                    "instruction": "HELDOUT_SECRET_TEXT_05",
                    "split": "test",
                }
            ],
        },
    )
    official_entry = _create_entry(
        official_pub, name="retail", title="Retail Live", summary="Live retail env."
    )
    # Older version must not replace latest_version in export.
    _create_version(
        official_entry,
        version="0.9.0",
        set_latest=False,
        published_at=base_time - timedelta(days=2),
    )
    official_version = _create_version(
        official_entry,
        version="1.0.0",
        set_latest=True,
        environment_release=env_release,
        suite_release=suite_release,
        environment_digest=env_release.digest,
        suite_digest=suite_release.digest,
        package_digest=_digest("pkg:retail:1.0.0"),
        archive_sha256=_digest("archive:retail:1.0.0"),
        object_key="harness-releases/SECRET_PKG_OBJ_06.tar.gz",
        withheld_globs=["tests/SECRET_GLOB_07/*", "solutions/SECRET_SOLVER_08.py"],
        certification_report={"internal": "SECRET_CERT_REPORT_09"},
        published_at=base_time - timedelta(days=1),
    )

    # Published, withdrawn, and unpublished eval cards & replays.
    older_card = EnvHubEvalCard.objects.create(
        version=official_version,
        model_label="baseline-model",
        mean=0.55,
        ci95_low=0.45,
        ci95_high=0.65,
        graded=20,
        planned=20,
        document={"z_key": 1, "a_key": 2},
        published_at=base_time - timedelta(hours=3),
    )
    newer_card = EnvHubEvalCard.objects.create(
        version=official_version,
        model_label="trained-model",
        mean=0.82,
        ci95_low=0.75,
        ci95_high=0.89,
        delta=0.27,
        delta_low=0.15,
        delta_high=0.39,
        graded=20,
        planned=20,
        document={"schema_version": "futureagi.eval-card.v1", "beta": True, "alpha": 1},
        published_at=base_time - timedelta(hours=1),
    )
    EnvHubEvalCard.objects.create(
        version=official_version,
        model_label="SECRET_WITHDRAWN_CARD_10",
        mean=0.1,
        published_at=base_time,
        withdrawn_at=base_time,
    )
    EnvHubEvalCard.objects.create(
        version=official_version,
        model_label="SECRET_UNPUBLISHED_CARD_11",
        mean=0.1,
        published_at=None,
    )
    deleted_card = EnvHubEvalCard.objects.create(
        version=official_version,
        model_label="SECRET_DELETED_CARD_16",
        mean=0.1,
        published_at=base_time,
    )
    EnvHubEvalCard.all_objects.filter(pk=deleted_card.pk).update(
        deleted=True,
        updated_at=base_time + timedelta(hours=2),
    )

    published_replay = EnvHubReplay.objects.create(
        version=official_version,
        task_id="retail-train-001",
        outcome=EnvHubReplayOutcome.GRADING_ERROR,
        reward=None,
        document={"steps": [{"turn": 1, "action": "find_order"}]},
        media_key="harness-releases/env-hub/SECRET_MEDIA_KEY_12.mp4",
        published_at=base_time - timedelta(minutes=30),
    )
    EnvHubReplay.objects.create(
        version=official_version,
        task_id="SECRET_WITHDRAWN_REPLAY_13",
        outcome=EnvHubReplayOutcome.COMPLETE,
        reward=1.0,
        published_at=base_time,
        withdrawn_at=base_time,
    )
    EnvHubReplay.objects.create(
        version=official_version,
        task_id="SECRET_UNPUBLISHED_REPLAY_14",
        outcome=EnvHubReplayOutcome.COMPLETE,
        reward=1.0,
        published_at=None,
    )
    deleted_replay = EnvHubReplay.objects.create(
        version=official_version,
        task_id="SECRET_DELETED_REPLAY_17",
        outcome=EnvHubReplayOutcome.COMPLETE,
        reward=1.0,
        published_at=base_time,
    )
    EnvHubReplay.all_objects.filter(pk=deleted_replay.pk).update(
        deleted=True,
        updated_at=base_time + timedelta(hours=2),
    )

    # Public fork of official version (forked_from populated).
    zeta_fork_entry = _create_entry(
        zeta_pub, name="retail-fork", title="Zeta Retail Fork"
    )
    _create_version(
        zeta_fork_entry,
        version="1.1.0",
        parent_version=official_version,
        package_digest=_digest("pkg:zeta-fork"),
    )

    # Public entry whose parent is private (forked_from must be None and parent must not leak).
    private_parent_entry = _create_entry(
        alpha_pub,
        name="secret-private-parent",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org,
        title="SECRET_PRIVATE_PARENT_15",
    )
    private_parent_version = _create_version(
        private_parent_entry,
        package_digest=_digest("pkg:secret-private-parent"),
    )
    EnvHubEntry.all_objects.filter(pk=private_parent_entry.pk).update(
        updated_at=base_time + timedelta(hours=3)
    )
    EnvHubVersion.all_objects.filter(pk=private_parent_version.pk).update(
        updated_at=base_time + timedelta(hours=3)
    )
    alpha_public_entry = _create_entry(
        alpha_pub, name="alpha-world", title="Alpha Public World"
    )
    _create_version(
        alpha_public_entry,
        parent_version=private_parent_version,
    )

    # Entries that MUST NOT appear in export:
    _create_version(
        _create_entry(
            zeta_pub, name="unlisted-env", status=EnvHubEntryStatus.UNLISTED
        )
    )
    _create_version(
        _create_entry(
            zeta_pub, name="removed-env", status=EnvHubEntryStatus.REMOVED
        )
    )
    _create_version(
        _create_entry(
            zeta_pub, name="quarantined-env", status=EnvHubEntryStatus.QUARANTINED
        )
    )
    _create_version(
        _create_entry(zeta_pub, name="unpublished-env"),
        published=False,
        set_latest=False,
    )
    _create_version(
        _create_entry(zeta_pub, name="yanked-only-env"),
        set_latest=False,
        yanked_at=base_time,
        yanked_reason="Deprecated",
    )
    _create_version(_create_entry(suspended_pub, name="suspended-env"))
    _create_version(_create_entry(erased_pub, name="erased-env"))

    out_1 = tmp_path / "rich-1.json"
    out_2 = tmp_path / "rich-2.json"

    monkeypatch.setattr(timezone, "now", lambda: base_time + timedelta(hours=5))
    with assert_no_sql_writes() as captured:
        call_command("export_env_catalog", out=str(out_1), stdout=io.StringIO())
    assert len(captured.captured_queries) <= 3

    monkeypatch.setattr(timezone, "now", lambda: base_time + timedelta(hours=9))
    with assert_no_sql_writes():
        call_command("export_env_catalog", out=str(out_2), stdout=io.StringIO())

    raw_bytes = out_1.read_bytes()
    assert raw_bytes == out_2.read_bytes()

    raw_text = raw_bytes.decode("utf-8")
    for secret in (
        "SECRET_ENV_OBJ_01",
        "SECRET_SUITE_OBJ_02",
        "HELDOUT_SECRET_ID_03",
        "HELDOUT_SECRET_TITLE_04",
        "HELDOUT_SECRET_TEXT_05",
        "SECRET_PKG_OBJ_06",
        "SECRET_GLOB_07",
        "SECRET_SOLVER_08",
        "SECRET_CERT_REPORT_09",
        "SECRET_WITHDRAWN_CARD_10",
        "SECRET_UNPUBLISHED_CARD_11",
        "SECRET_MEDIA_KEY_12",
        "SECRET_WITHDRAWN_REPLAY_13",
        "SECRET_UNPUBLISHED_REPLAY_14",
        "SECRET_PRIVATE_PARENT_15",
        "SECRET_DELETED_CARD_16",
        "SECRET_DELETED_REPLAY_17",
        "secret-private-parent",
        "unlisted-env",
        "removed-env",
        "quarantined-env",
        "unpublished-env",
        "yanked-only-env",
        "suspended-env",
        "erased-env",
        official_version.archive_sha256,
    ):
        assert secret not in raw_text, f"Export leaked {secret!r}"

    exported = json.loads(raw_text)
    validate_catalog_document(exported)
    assert [entry["ref"] for entry in exported["entries"]] == [
        "@alpha-org/alpha-world",
        "@futureagi/retail",
        "@zeta-labs/retail-fork",
    ]
    assert exported["generated_at"] == "2026-12-20T12:00:00Z"

    retail_exported = exported["entries"][1]
    assert retail_exported["version"] == "1.0.0"
    assert [card["id"] for card in retail_exported["eval_cards"]] == [
        str(newer_card.id),
        str(older_card.id),
    ]
    assert [replay["id"] for replay in retail_exported["replays"]] == [
        str(published_replay.id)
    ]
    assert retail_exported["replays"][0]["reward"] is None
    assert exported["entries"][0]["forked_from"] is None
    assert exported["entries"][2]["forked_from"] == {
        "ref": "@futureagi/retail",
        "version": "1.0.0",
        "package_digest": official_version.package_digest,
    }

    # Verify exact parity with public list and detail endpoints.
    with override_settings(ENV_HUB_PUBLIC_API=True):
        list_resp = anon_client.get(BASE_URL)
        assert list_resp.status_code == 200
        assert list_resp.json()["entries"] == [
            _list_projection(entry) for entry in exported["entries"]
        ]

        for entry in exported["entries"]:
            detail_resp = anon_client.get(
                f"{BASE_URL}{entry['handle']}/{entry['name']}/"
            )
            assert detail_resp.status_code == 200
            assert detail_resp.json()["entry"] == entry

    # Mutating an exported row advances generated_at deterministically.
    updated_time = datetime(2026, 12, 21, 8, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: updated_time)
    official_entry.title = "Retail Live Updated"
    official_entry.save(update_fields=["title", "updated_at"])

    out_3 = tmp_path / "rich-3.json"
    call_command("export_env_catalog", out=str(out_3), stdout=io.StringIO())
    updated_doc = json.loads(out_3.read_text(encoding="utf-8"))
    assert updated_doc["generated_at"] == "2026-12-21T08:15:00Z"


# --- 4. CLI argument validation, directory creation, and fail-closed errors -----------------


def test_export_cli_error_handling_and_parent_directory_creation(
    tmp_path: Path, org: Organization
):
    with pytest.raises(CommandError):
        call_command("export_env_catalog")

    with pytest.raises(CommandError):
        call_command("export_env_catalog", out="   ")

    with pytest.raises(CommandError):
        call_command("export_env_catalog", out=str(tmp_path))

    nested_out = tmp_path / "nested" / "catalog" / "env-catalog.json"
    call_command("export_env_catalog", "--out", str(nested_out), stdout=io.StringIO())
    assert nested_out.is_file()
    validate_catalog_document(json.loads(nested_out.read_text(encoding="utf-8")))

    # Corrupted preview fails closed and does not overwrite an existing output file.
    sentinel = '{"keep": true}\n'
    protected_out = tmp_path / "protected.json"
    protected_out.write_text(sentinel, encoding="utf-8")

    publisher = _create_publisher(org, handle="futureagi")
    bad_entry = _create_entry(publisher, name="corrupted-preview-env")
    _create_version(
        bad_entry,
        preview={
            "tasks": [
                {
                    "id": "held-out-001",
                    "title": "Leaked test task",
                    "split": "test",
                    "instruction": "Should fail closed.",
                    "category": "billing",
                    "modalities": ["text"],
                    "tools": [],
                }
            ]
        },
    )

    with pytest.raises(CommandError):
        call_command("export_env_catalog", out=str(protected_out), stdout=io.StringIO())
    assert protected_out.read_text(encoding="utf-8") == sentinel
