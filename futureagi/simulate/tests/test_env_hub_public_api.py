"""Tests for the public Environment Hub read API behind `ENV_HUB_PUBLIC_API`."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from omega_hub.throttles import HubAnonReadThrottle
from simulate.models import (
    EnvHubEntry,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubVersion,
    HarnessEnvironmentRelease,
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
    validate_catalog_document,
    validate_catalog_entry,
)
from simulate.services.env_hub.preview import PreviewSplit, WithheldKind
from simulate.services.env_hub.publishing import (
    OFFICIAL_MANIFEST_PATH,
    OFFICIAL_PUBLISHER_HANDLE,
    UnpublishedReason,
    seed_official,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_SUITE,
    SOURCE_MODE_PINNED_ARCHIVE,
)
from simulate.views.env_hub import (
    PUBLIC_CACHE_CONTROL,
    EnvHubPublicEnvironmentDetailView,
    EnvHubPublicEnvironmentListView,
    EnvHubPublicEnvironmentReplaysView,
    EnvHubPublicEnvironmentTasksView,
)

pytestmark = pytest.mark.django_db

BASE_URL = "/simulate/api/hub/public/environments/"
EXPECTED_CACHE_CONTROL = "public, max-age=60, s-maxage=300"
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

ENVIRONMENT_DIGEST = "sha256:" + ("1" * 64)
SUITE_DIGEST = "sha256:" + ("2" * 64)
PACKAGE_DIGEST = "sha256:" + ("a" * 64)
PARENT_PACKAGE_DIGEST = "sha256:" + ("b" * 64)


@pytest.fixture(autouse=True)
def _clear_throttle_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def anon_client() -> APIClient:
    return APIClient()


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(
        name=f"EnvHubTestOrg-{uuid.uuid4().hex[:8]}",
        display_name="Env Hub Test Org",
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
    assert write_queries == [], f"Public GET executed write SQL: {write_queries}"


def _task_card(**overrides: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "id": "train-001",
        "title": "Refund a duplicate charge",
        "split": PreviewSplit.TRAIN.value,
        "instruction": "Find the duplicate charge and issue a refund.",
        "category": "billing",
        "modalities": ["text"],
        "tools": ["find_order", "refund"],
    }
    card.update(overrides)
    return card


def _create_publisher(
    organization: Organization,
    *,
    handle: str,
    tier: str = Publisher.Tier.OFFICIAL,
    display_name: str = "Future AGI",
    website: str = "https://futureagi.com",
    suspended_at=None,
    erased_at=None,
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
    title: str = "Retail Support",
    summary: str = "Customer support over a live database.",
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
        "environment_digest": ENVIRONMENT_DIGEST,
        "suite_digest": SUITE_DIGEST,
        "answer_exposure": EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        "withheld_globs": ["tests/heldout/*"],
        "preview": {"tasks": [_task_card()]},
        "published_at": now if published else None,
    }
    defaults.update(overrides)
    created = EnvHubVersion.objects.create(**defaults)
    if set_latest:
        entry.latest_version = created
        entry.save(update_fields=["latest_version"])
    return created


def _create_eval_card(
    version: EnvHubVersion,
    *,
    model_label: str = "gpt-5-mini",
    published: bool = True,
    withdrawn: bool = False,
    **overrides: Any,
) -> EnvHubEvalCard:
    now = timezone.now()
    defaults: dict[str, Any] = {
        "version": version,
        "model_label": model_label,
        "mean": 0.72,
        "ci95_low": 0.65,
        "ci95_high": 0.79,
        "delta": 0.14,
        "delta_low": 0.06,
        "delta_high": 0.22,
        "graded": 50,
        "planned": 50,
        "document": {"schema_version": "futureagi.eval-card.v1", "model": model_label},
        "published_at": now if published else None,
        "withdrawn_at": now if withdrawn else None,
    }
    defaults.update(overrides)
    return EnvHubEvalCard.objects.create(**defaults)


def _create_replay(
    version: EnvHubVersion,
    *,
    task_id: str = "train-001",
    outcome: str = EnvHubReplayOutcome.COMPLETE,
    reward: float | None = 1.0,
    published: bool = True,
    withdrawn: bool = False,
    document: dict[str, Any] | None = None,
    media_key: str = "harness-releases/env-hub/replay.mp4",
) -> EnvHubReplay:
    now = timezone.now()
    return EnvHubReplay.objects.create(
        version=version,
        task_id=task_id,
        outcome=outcome,
        reward=reward,
        document=(
            document
            if document is not None
            else {"steps": [{"turn": 1, "action": "find_order"}]}
        ),
        media_key=media_key,
        published_at=now if published else None,
        withdrawn_at=now if withdrawn else None,
    )


def _digest(seed_text: str) -> str:
    return "sha256:" + hashlib.sha256(seed_text.encode("utf-8")).hexdigest()


def _write_confirmed_official_manifest(tmp_path: Path) -> Path:
    document = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
    for entry in document["entries"]:
        if entry["name"] not in XE21_UNCONFIRMED_NAMES:
            entry["confirmed_by"] = "Jane Doe"
            entry["confirmed_on"] = "2026-12-20"
    manifest_path = tmp_path / "env_hub_official_confirmed.json"
    manifest_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return manifest_path


def _create_system_release_pair(
    *,
    env_name: str,
    suite_name: str,
    env_manifest: dict[str, Any] | None = None,
    suite_manifest: dict[str, Any] | None = None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    environment_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=_digest(f"env:{env_name}"),
        name=env_name,
        object_key=f"harness-releases/test/env/{env_name}.tar.gz",
        manifest=env_manifest if env_manifest is not None else {"name": env_name},
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=_digest(f"suite:{suite_name}"),
        name=suite_name,
        environment=environment_release,
        object_key=f"harness-releases/test/suite/{suite_name}.tar.gz",
        manifest=(
            suite_manifest
            if suite_manifest is not None
            else {
                "name": suite_name,
                "scenarios": [
                    {
                        "key": "task-1",
                        "path": "scenarios/task-1",
                        "origin": "base",
                        "split": "train",
                    },
                    {
                        "key": "task-2",
                        "path": "scenarios/task-2",
                        "origin": "base",
                        "split": "test",
                    },
                ],
            }
        ),
    )
    return environment_release, suite_release


# --- 1. Feature flag ENV_HUB_PUBLIC_API (default OFF -> 404 everywhere) ---------------------


def test_public_api_flag_defaults_to_off():
    assert settings.ENV_HUB_PUBLIC_API is False


@override_settings(ENV_HUB_PUBLIC_API=False)
def test_flag_off_returns_404_on_all_routes_methods_and_statuses_with_zero_queries(
    anon_client: APIClient, org: Organization
):
    publisher = _create_publisher(org, handle="futureagi")
    listed_entry = _create_entry(publisher, name="retail")
    listed_version = _create_version(listed_entry)
    replay = _create_replay(listed_version)

    removed_entry = _create_entry(
        publisher, name="old-removed", status=EnvHubEntryStatus.REMOVED
    )
    _create_version(removed_entry)
    quarantined_entry = _create_entry(
        publisher, name="old-quarantined", status=EnvHubEntryStatus.QUARANTINED
    )
    _create_version(quarantined_entry)

    paths = [
        BASE_URL,
        f"{BASE_URL}futureagi/retail/",
        f"{BASE_URL}@futureagi/retail/",
        f"{BASE_URL}futureagi/retail/tasks/",
        f"{BASE_URL}futureagi/retail/replays/",
        f"{BASE_URL}futureagi/retail/replays/?id={replay.id}",
        f"{BASE_URL}futureagi/old-removed/",
        f"{BASE_URL}futureagi/old-removed/tasks/",
        f"{BASE_URL}futureagi/old-quarantined/",
        f"{BASE_URL}unknown-org/missing-env/",
    ]

    with CaptureQueriesContext(connection) as captured:
        for path in paths:
            response = anon_client.get(path)
            assert response.status_code == 404, f"Expected 404 on GET {path}"
        for method_name in ("post", "put", "patch", "delete"):
            method = getattr(anon_client, method_name)
            response = method(BASE_URL, {}, format="json")
            assert response.status_code == 404, (
                f"Expected 404 on {method_name.upper()} when flag OFF"
            )
            detail_response = method(f"{BASE_URL}futureagi/retail/", {}, format="json")
            assert detail_response.status_code == 404

    assert len(captured.captured_queries) == 0


# --- 2. View configuration, auth ignoring, methods, renderer, throttling --------------------


def test_public_views_pin_auth_permissions_methods_renderer_and_throttle():
    for view_cls in (
        EnvHubPublicEnvironmentListView,
        EnvHubPublicEnvironmentDetailView,
        EnvHubPublicEnvironmentTasksView,
        EnvHubPublicEnvironmentReplaysView,
    ):
        assert view_cls.authentication_classes == []
        assert view_cls.renderer_classes == [JSONRenderer]
        assert view_cls.throttle_classes == [HubAnonReadThrottle]
        assert view_cls.http_method_names == ["get", "head", "options"]
        assert view_cls.versioning_class is None


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_authorization_headers_and_org_api_keys_are_ignored(
    anon_client: APIClient, org: Organization
):
    public_publisher = _create_publisher(org, handle="futureagi")
    public_entry = _create_entry(public_publisher, name="retail")
    public_version = _create_version(public_entry)
    replay = _create_replay(public_version)

    private_publisher = _create_publisher(
        org, handle="acme-private", tier=Publisher.Tier.COMMUNITY
    )
    private_entry = _create_entry(
        private_publisher,
        name="secret-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org,
    )
    _create_version(private_entry)

    api_key = OrgApiKey.no_workspace_objects.create(
        organization=org,
        name="Env Hub Test Key",
        type="system",
    )

    bogus_headers = {
        "HTTP_AUTHORIZATION": "Bearer totally-invalid-jwt-token",
        "HTTP_X_API_KEY": "bogus-key",
        "HTTP_X_SECRET_KEY": "bogus-secret",
    }
    for url in (
        BASE_URL,
        f"{BASE_URL}futureagi/retail/",
        f"{BASE_URL}futureagi/retail/tasks/",
        f"{BASE_URL}futureagi/retail/replays/",
        f"{BASE_URL}futureagi/retail/replays/?id={replay.id}",
    ):
        with assert_no_sql_writes():
            response = anon_client.get(url, **bogus_headers)
        assert response.status_code == 200

    # Even valid credentials for the owning org cannot read a private entry via public routes.
    org_headers = {
        "HTTP_X_API_KEY": api_key.api_key,
        "HTTP_X_SECRET_KEY": api_key.secret_key,
    }
    private_resp = anon_client.get(
        f"{BASE_URL}acme-private/secret-env/", **org_headers
    )
    unknown_resp = anon_client.get(f"{BASE_URL}nonexistent/missing-env/")
    assert private_resp.status_code == 404
    assert private_resp.content == unknown_resp.content


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_write_methods_return_405_and_head_options_succeed(
    anon_client: APIClient, org: Organization
):
    publisher = _create_publisher(org, handle="futureagi")
    entry = _create_entry(publisher, name="retail")
    _create_version(entry)

    endpoints = [
        BASE_URL,
        f"{BASE_URL}futureagi/retail/",
        f"{BASE_URL}futureagi/retail/tasks/",
        f"{BASE_URL}futureagi/retail/replays/",
    ]
    for endpoint in endpoints:
        assert anon_client.head(endpoint).status_code == 200
        assert anon_client.options(endpoint).status_code == 200
        for method_name in ("post", "put", "patch", "delete"):
            response = getattr(anon_client, method_name)(endpoint, {}, format="json")
            assert response.status_code == 405


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_hub_anon_read_throttle_enforces_rate_limit(
    anon_client: APIClient, org: Organization, monkeypatch
):
    publisher = _create_publisher(org, handle="futureagi")
    entry = _create_entry(publisher, name="retail")
    _create_version(entry)

    monkeypatch.setattr(HubAnonReadThrottle, "rate", "2/min")
    assert anon_client.get(BASE_URL).status_code == 200
    assert anon_client.get(BASE_URL).status_code == 200
    throttled = anon_client.get(BASE_URL)
    assert throttled.status_code == 429


# --- 3. List endpoint: filters, sorting, pagination, facets, SQL defer ----------------------


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_list_filters_sorts_pagination_facets_and_defers_preview_and_cert_report(
    anon_client: APIClient, org: Organization
):
    now = timezone.now()
    official_pub = _create_publisher(
        org, handle="futureagi", tier=Publisher.Tier.OFFICIAL
    )
    verified_pub = _create_publisher(
        org, handle="partner-lab", tier=Publisher.Tier.VERIFIED, display_name="Partner"
    )
    community_pub = _create_publisher(
        org, handle="alice-dev", tier=Publisher.Tier.COMMUNITY, display_name="Alice"
    )

    retail_entry = _create_entry(
        official_pub,
        name="retail",
        title="Retail Customer Support",
        summary="Multi-turn order and refund handling.",
    )
    _create_version(
        retail_entry,
        domain="retail",
        modalities=["text", "tools"],
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        task_count=40,
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now - timedelta(days=2),
        published_at=now - timedelta(days=3),
        certification_report={"checks": {"c1": "pass"}, "secret_report": "DO_NOT_SELECT"},
    )

    audio_entry = _create_entry(
        verified_pub,
        name="clinic-voice",
        title="Clinic Voice Intake",
        summary="Audio appointment scheduling over CC-BY-SA dataset.",
    )
    _create_version(
        audio_entry,
        domain="healthcare",
        modalities=["audio", "text", "tools"],
        license_spdx="MIT",
        data_licenses=[
            {
                "scope": "data",
                "spdx": "CC-BY-SA-4.0",
                "holder": "Open Clinic",
                "source_url": "https://example.org/clinic",
                "attribution": "CC-BY-SA-4.0",
            }
        ],
        commercial_safe=True,
        byo_only=False,
        task_count=120,
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now - timedelta(hours=2),
        published_at=now - timedelta(days=1),
        certification_report={"checks": {"c1": "pass"}},
    )

    byo_entry = _create_entry(
        community_pub,
        name="nc-ocr-bench",
        title="Academic OCR Benchmark",
        summary="Bring-your-own non-commercial OCR dataset.",
    )
    _create_version(
        byo_entry,
        domain="coding",
        modalities=["image", "text"],
        license_spdx="CC-BY-NC-4.0",
        commercial_safe=False,
        byo_only=True,
        task_count=15,
        certification_status=EnvHubCertification.NONE,
        certified_at=None,
        published_at=now - timedelta(hours=1),
        certification_report={"checks": {}},
    )

    # Entries that MUST NEVER appear in the public list:
    _create_version(
        _create_entry(
            community_pub,
            name="private-only",
            visibility=EnvHubVisibility.PRIVATE,
            owner_org=org,
        )
    )
    _create_version(
        _create_entry(
            community_pub,
            name="unlisted-env",
            status=EnvHubEntryStatus.UNLISTED,
        )
    )
    _create_version(
        _create_entry(
            community_pub,
            name="removed-env",
            status=EnvHubEntryStatus.REMOVED,
        )
    )
    _create_version(
        _create_entry(
            community_pub,
            name="quarantined-env",
            status=EnvHubEntryStatus.QUARANTINED,
        )
    )
    _create_version(
        _create_entry(community_pub, name="unpublished-env"),
        published=False,
        set_latest=False,
    )
    suspended_pub = _create_publisher(
        org,
        handle="bad-actor",
        tier=Publisher.Tier.COMMUNITY,
        suspended_at=now,
    )
    _create_version(_create_entry(suspended_pub, name="suspended-env"))
    erased_pub = _create_publisher(
        org,
        handle="erased-actor",
        tier=Publisher.Tier.COMMUNITY,
        erased_at=now,
    )
    _create_version(_create_entry(erased_pub, name="erased-env"))

    # Default list: SQL defer check + zero writes + snake_case schema validation.
    with assert_no_sql_writes() as captured:
        response = anon_client.get(BASE_URL)

    assert response.status_code == 200
    assert response["Cache-Control"] == EXPECTED_CACHE_CONTROL
    assert response["ETag"].startswith('"') and response["ETag"].endswith('"')

    for query in captured.captured_queries:
        sql = query["sql"].lower()
        assert "preview" not in sql, f"List query selected preview: {query['sql']}"
        assert "certification_report" not in sql, (
            f"List query selected certification_report: {query['sql']}"
        )

    data = response.json()
    assert data["schema"] == CATALOG_SCHEMA_ID
    assert data["total"] == 3
    assert data["page"] == 1
    assert data["page_size"] == 60
    assert [entry["ref"] for entry in data["entries"]] == [
        "@alice-dev/nc-ocr-bench",
        "@futureagi/retail",
        "@partner-lab/clinic-voice",
    ]
    for entry_doc in data["entries"]:
        assert entry_doc["preview"] == {"tasks": []}
        validate_catalog_entry(entry_doc)
    validate_catalog_document(
        {
            "schema": data["schema"],
            "generated_at": data["generated_at"],
            "entries": data["entries"],
        }
    )

    assert data["facets"]["domain"] == {"coding": 1, "healthcare": 1, "retail": 1}
    assert data["facets"]["modality"] == {"audio": 1, "image": 1, "text": 3, "tools": 2}
    assert data["facets"]["source"] == {"community": 1, "official": 1, "verified": 1}
    assert data["facets"]["license"] == {
        "byo_only": 1,
        "commercial_safe": 2,
        "share_alike": 1,
    }
    assert data["facets"]["certified"] == {"false": 1, "true": 2}

    # Filter: q (text, multi-word, and @handle/name)
    with assert_no_sql_writes() as filtered_sql:
        q_resp = anon_client.get(f"{BASE_URL}?q=refund+handling")
    assert q_resp.status_code == 200
    assert [e["name"] for e in q_resp.json()["entries"]] == ["retail"]
    for query in filtered_sql.captured_queries:
        assert "preview" not in query["sql"].lower()
        assert "certification_report" not in query["sql"].lower()

    ref_q_resp = anon_client.get(f"{BASE_URL}?q=@partner-lab/clinic-voice")
    assert [e["name"] for e in ref_q_resp.json()["entries"]] == ["clinic-voice"]

    # Filter: domain
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?domain=healthcare").json()["entries"]
    ] == ["clinic-voice"]
    assert anon_client.get(f"{BASE_URL}?domain=nonexistent").json()["total"] == 0

    # Filter: modality
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?modality=audio").json()["entries"]
    ] == ["clinic-voice"]
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?modality=tools").json()["entries"]
    ] == ["retail", "clinic-voice"]

    # Filter: source
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?source=official").json()["entries"]
    ] == ["retail"]
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?source=verified").json()["entries"]
    ] == ["clinic-voice"]
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?source=community").json()["entries"]
    ] == ["nc-ocr-bench"]
    assert anon_client.get(f"{BASE_URL}?source=bogus").status_code == 400

    # Filter: license (buckets and exact SPDX)
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?license=commercial_safe").json()["entries"]
    ] == ["retail", "clinic-voice"]
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?license=share_alike").json()["entries"]
    ] == ["clinic-voice"]
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?license=byo_only").json()["entries"]
    ] == ["nc-ocr-bench"]
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?license=Apache-2.0").json()["entries"]
    ] == ["retail"]
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?license=CC-BY-SA-4.0").json()["entries"]
    ] == ["clinic-voice"]

    # Filter: certified
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?certified=true").json()["entries"]
    ] == ["retail", "clinic-voice"]
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?certified=false").json()["entries"]
    ] == ["nc-ocr-bench"]
    assert anon_client.get(f"{BASE_URL}?certified=maybe").status_code == 400

    # Sorts
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?sort=newest").json()["entries"]
    ] == ["nc-ocr-bench", "clinic-voice", "retail"]
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?sort=tasks").json()["entries"]
    ] == ["clinic-voice", "retail", "nc-ocr-bench"]
    assert [
        e["name"] for e in anon_client.get(f"{BASE_URL}?sort=title").json()["entries"]
    ] == ["nc-ocr-bench", "clinic-voice", "retail"]
    assert [
        e["name"]
        for e in anon_client.get(f"{BASE_URL}?sort=certified").json()["entries"]
    ] == ["clinic-voice", "retail", "nc-ocr-bench"]
    assert anon_client.get(f"{BASE_URL}?sort=unknown").status_code == 400

    # Pagination and page_size cap at 60
    page_1 = anon_client.get(f"{BASE_URL}?page=1&page_size=2").json()
    assert page_1["total"] == 3
    assert page_1["page"] == 1
    assert page_1["page_size"] == 2
    assert len(page_1["entries"]) == 2

    page_2 = anon_client.get(f"{BASE_URL}?page=2&page_size=2").json()
    assert page_2["total"] == 3
    assert page_2["page"] == 2
    assert len(page_2["entries"]) == 1

    page_empty = anon_client.get(f"{BASE_URL}?page=9&page_size=2").json()
    assert page_empty["total"] == 3
    assert page_empty["entries"] == []

    capped = anon_client.get(f"{BASE_URL}?page_size=500").json()
    assert capped["page_size"] == 60

    for bad_query in (
        "page=0",
        "page=-1",
        "page=abc",
        "page_size=0",
        "page_size=xyz",
        f"q={'a' * 201}",
    ):
        assert anon_client.get(f"{BASE_URL}?{bad_query}").status_code == 400


# --- 4. Detail, tasks, and replays endpoints ------------------------------------------------


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_detail_versions_fork_graph_and_eval_cards(
    anon_client: APIClient, org: Organization
):
    now = timezone.now()
    official_pub = _create_publisher(org, handle="futureagi")
    community_pub = _create_publisher(
        org, handle="acme-labs", tier=Publisher.Tier.COMMUNITY, display_name="Acme"
    )

    parent_entry = _create_entry(official_pub, name="retail", title="Retail Base")
    parent_v1 = _create_version(
        parent_entry,
        version="1.0.0",
        package_digest=PARENT_PACKAGE_DIGEST,
        set_latest=False,
        published_at=now - timedelta(days=2),
        yanked_at=now - timedelta(days=1),
        yanked_reason="Superseded by 1.1.0",
        preview={"tasks": [_task_card(id="train-v1", title="V1 task")]},
    )
    parent_v2 = _create_version(
        parent_entry,
        version="1.1.0",
        package_digest=PACKAGE_DIGEST,
        set_latest=True,
        published_at=now - timedelta(hours=1),
        preview={"tasks": [_task_card(id="train-v2", title="V2 task")]},
    )

    # Published, unpublished, and withdrawn eval cards on v2
    published_card = _create_eval_card(parent_v2, model_label="model-a")
    _create_eval_card(parent_v2, model_label="draft-model", published=False)
    _create_eval_card(parent_v2, model_label="withdrawn-model", withdrawn=True)

    # Public fork, private fork, unlisted fork, and unpublished fork of v2
    public_fork_entry = _create_entry(
        community_pub, name="retail-plus", title="Retail Plus Fork"
    )
    _create_version(
        public_fork_entry,
        version="1.0.0",
        parent_version=parent_v2,
    )
    private_fork_entry = _create_entry(
        community_pub,
        name="retail-secret-fork",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org,
        title="Secret Org Fork",
    )
    _create_version(private_fork_entry, parent_version=parent_v2)
    unlisted_fork_entry = _create_entry(
        community_pub,
        name="retail-unlisted-fork",
        status=EnvHubEntryStatus.UNLISTED,
    )
    _create_version(unlisted_fork_entry, parent_version=parent_v2)
    unpublished_fork_entry = _create_entry(
        community_pub, name="retail-draft-fork"
    )
    _create_version(
        unpublished_fork_entry,
        parent_version=parent_v2,
        published=False,
        set_latest=False,
    )

    # Latest version without @ and with @
    with assert_no_sql_writes():
        response = anon_client.get(f"{BASE_URL}futureagi/retail/")
    assert response.status_code == 200
    assert response["Cache-Control"] == EXPECTED_CACHE_CONTROL
    assert response["ETag"]

    with assert_no_sql_writes():
        at_response = anon_client.get(f"{BASE_URL}@futureagi/retail/")
    assert at_response.status_code == 200
    assert at_response.json() == response.json()

    body = response.json()
    assert body["schema"] == CATALOG_SCHEMA_ID
    validate_catalog_entry(body["entry"])
    assert body["entry"]["version"] == "1.1.0"
    assert [task["id"] for task in body["entry"]["preview"]["tasks"]] == ["train-v2"]
    assert [version_row["version"] for version_row in body["versions"]] == [
        "1.1.0",
        "1.0.0",
    ]
    assert body["versions"][0]["is_latest"] is True
    assert body["versions"][1]["is_latest"] is False
    assert body["versions"][1]["yanked_at"] is not None
    assert body["versions"][1]["yanked_reason"] == "Superseded by 1.1.0"

    # Only the public listed published fork appears in fork_graph.forks
    assert body["fork_graph"]["parent"] is None
    assert [fork["ref"] for fork in body["fork_graph"]["forks"]] == [
        "@acme-labs/retail-plus"
    ]

    # Only published non-withdrawn eval card appears
    assert [card["id"] for card in body["eval_cards"]] == [str(published_card.id)]
    assert [card["id"] for card in body["entry"]["eval_cards"]] == [
        str(published_card.id)
    ]

    # Fork detail shows its public parent in fork_graph.parent
    with assert_no_sql_writes():
        fork_resp = anon_client.get(f"{BASE_URL}acme-labs/retail-plus/")
    assert fork_resp.status_code == 200
    assert fork_resp.json()["fork_graph"]["parent"] == {
        "ref": "@futureagi/retail",
        "version": "1.1.0",
        "package_digest": PACKAGE_DIGEST,
    }

    # Explicit ?version=1.0.0 resolves the older/yanked published version
    with assert_no_sql_writes():
        v1_resp = anon_client.get(f"{BASE_URL}futureagi/retail/?version=1.0.0")
    assert v1_resp.status_code == 200
    assert v1_resp.json()["entry"]["version"] == "1.0.0"
    assert [task["id"] for task in v1_resp.json()["entry"]["preview"]["tasks"]] == [
        "train-v1"
    ]
    assert parent_v1.version == "1.0.0"

    # Unknown version returns 404
    assert anon_client.get(f"{BASE_URL}futureagi/retail/?version=9.9.9").status_code == 404


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_public_forks_hide_non_public_parents_in_list_and_detail_without_extra_queries(
    anon_client: APIClient, org: Organization
):
    now = timezone.now()
    fork_publisher = _create_publisher(
        org,
        handle="fork-author",
        tier=Publisher.Tier.COMMUNITY,
        display_name="Fork Author",
    )
    visible_parent_publisher = _create_publisher(
        org,
        handle="visible-parent-pub",
        tier=Publisher.Tier.OFFICIAL,
        display_name="Visible Parent Publisher",
    )
    visible_parent = _create_version(
        _create_entry(
            visible_parent_publisher,
            name="visible-parent",
            title="Visible Parent",
        ),
        version="1.2.0",
        package_digest=PARENT_PACKAGE_DIGEST,
    )
    _create_version(
        _create_entry(
            fork_publisher,
            name="fork-of-visible",
            title="Fork Of Visible",
        ),
        parent_version=visible_parent,
    )

    hidden_parent_specs = [
        (
            "unlisted",
            "hidden-unlisted-pub",
            "hidden-unlisted-parent",
            {},
            {"status": EnvHubEntryStatus.UNLISTED},
            {},
        ),
        (
            "unpublished",
            "hidden-unpublished-pub",
            "hidden-unpublished-parent",
            {},
            {},
            {"published": False, "set_latest": False},
        ),
        (
            "quarantined",
            "hidden-quarantined-pub",
            "hidden-quarantined-parent",
            {},
            {"status": EnvHubEntryStatus.QUARANTINED},
            {},
        ),
        (
            "removed",
            "hidden-removed-pub",
            "hidden-removed-parent",
            {},
            {"status": EnvHubEntryStatus.REMOVED},
            {},
        ),
        (
            "suspended-publisher",
            "hidden-suspended-pub",
            "hidden-suspended-parent",
            {"suspended_at": now},
            {},
            {},
        ),
        (
            "erased-publisher",
            "hidden-erased-pub",
            "hidden-erased-parent",
            {"erased_at": now},
            {},
            {},
        ),
        (
            "private",
            "hidden-private-pub",
            "hidden-private-parent",
            {},
            {"visibility": EnvHubVisibility.PRIVATE, "owner_org": org},
            {},
        ),
    ]

    hidden_cases: list[tuple[str, str, str, str]] = []
    for (
        label,
        secret_handle,
        secret_name,
        publisher_kwargs,
        entry_kwargs,
        version_kwargs,
    ) in hidden_parent_specs:
        secret_digest = _digest(f"hidden-parent:{label}")
        parent_publisher = _create_publisher(
            org,
            handle=secret_handle,
            tier=Publisher.Tier.COMMUNITY,
            display_name=f"Hidden {label}",
            **publisher_kwargs,
        )
        parent_entry = _create_entry(
            parent_publisher,
            name=secret_name,
            title=f"Hidden Parent {label}",
            **entry_kwargs,
        )
        parent_version = _create_version(
            parent_entry,
            package_digest=secret_digest,
            **version_kwargs,
        )
        fork_entry = _create_entry(
            fork_publisher,
            name=f"fork-of-{label}",
            title=f"Public Fork {label}",
        )
        _create_version(fork_entry, parent_version=parent_version)
        hidden_cases.append((label, secret_handle, secret_name, secret_digest))

    expected_visible_parent = {
        "ref": "@visible-parent-pub/visible-parent",
        "version": "1.2.0",
        "package_digest": PARENT_PACKAGE_DIGEST,
    }

    with assert_no_sql_writes() as captured:
        list_resp = anon_client.get(BASE_URL)

    assert list_resp.status_code == 200
    assert len(captured.captured_queries) == 2
    for query in captured.captured_queries:
        sql = query["sql"].lower()
        assert "preview" not in sql
        assert "certification_report" not in sql

    list_body = list_resp.json()
    assert list_body["total"] == len(hidden_cases) + 2
    validate_catalog_document(
        {
            "schema": list_body["schema"],
            "generated_at": list_body["generated_at"],
            "entries": list_body["entries"],
        }
    )

    raw_list = list_resp.content.decode("utf-8")
    entries_by_name = {entry["name"]: entry for entry in list_body["entries"]}
    assert entries_by_name["fork-of-visible"]["forked_from"] == expected_visible_parent

    for label, secret_handle, secret_name, secret_digest in hidden_cases:
        assert entries_by_name[f"fork-of-{label}"]["forked_from"] is None, label
        assert secret_handle not in raw_list, label
        assert secret_name not in raw_list, label
        assert secret_digest not in raw_list, label

    with assert_no_sql_writes():
        visible_detail_resp = anon_client.get(
            f"{BASE_URL}fork-author/fork-of-visible/"
        )
    assert visible_detail_resp.status_code == 200
    visible_detail = visible_detail_resp.json()
    assert visible_detail["entry"]["forked_from"] == expected_visible_parent
    assert visible_detail["fork_graph"]["parent"] == expected_visible_parent

    for label, secret_handle, secret_name, secret_digest in hidden_cases:
        with assert_no_sql_writes():
            detail_resp = anon_client.get(
                f"{BASE_URL}fork-author/fork-of-{label}/"
            )
        assert detail_resp.status_code == 200, label
        detail_body = detail_resp.json()
        validate_catalog_entry(detail_body["entry"])
        assert detail_body["entry"]["forked_from"] is None, label
        assert detail_body["fork_graph"]["parent"] is None, label
        raw_detail = detail_resp.content.decode("utf-8")
        assert secret_handle not in raw_detail, label
        assert secret_name not in raw_detail, label
        assert secret_digest not in raw_detail, label


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_tasks_endpoint_returns_train_cards_and_withheld_summary_only(
    anon_client: APIClient, org: Organization
):
    publisher = _create_publisher(org, handle="futureagi")
    entry = _create_entry(publisher, name="retail")
    _create_version(
        entry,
        version="1.0.0",
        set_latest=False,
        split_counts={"train": 5, "test": 12},
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        withheld_globs=["tests/secret_eval_glob/*", "solutions/secret_ref.py"],
        preview={"tasks": [_task_card(id="train-v1")]},
    )
    _create_version(
        entry,
        version="2.0.0",
        set_latest=True,
        split_counts={"train": 30, "test": 10},
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        withheld_globs=["verifier/secret_grader.py"],
        preview={
            "tasks": [
                _task_card(id="train-a", title="Task A"),
                _task_card(id="train-b", title="Task B"),
            ]
        },
    )

    with assert_no_sql_writes():
        response = anon_client.get(f"{BASE_URL}@futureagi/retail/tasks/")
    assert response.status_code == 200
    assert response["Cache-Control"] == EXPECTED_CACHE_CONTROL
    assert response["ETag"]

    body = response.json()
    assert body["schema"] == CATALOG_SCHEMA_ID
    assert body["ref"] == "@futureagi/retail"
    assert body["version"] == "2.0.0"
    assert [task["id"] for task in body["tasks"]] == ["train-a", "train-b"]
    assert all(task["split"] == PreviewSplit.TRAIN.value for task in body["tasks"])
    assert body["withheld"] == {
        "test_tasks": 10,
        "kinds": [WithheldKind.HELD_OUT_TASKS.value, WithheldKind.VERIFIER_CODE.value],
        "answer_exposure": EnvHubAnswerExposure.PUBLIC_UPSTREAM.value,
    }
    assert "secret_grader.py" not in response.content.decode("utf-8")

    # Specific ?version=1.0.0
    with assert_no_sql_writes():
        v1_resp = anon_client.get(f"{BASE_URL}futureagi/retail/tasks/?version=1.0.0")
    assert v1_resp.status_code == 200
    v1_body = v1_resp.json()
    assert v1_body["version"] == "1.0.0"
    assert [task["id"] for task in v1_body["tasks"]] == ["train-v1"]
    assert v1_body["withheld"] == {
        "test_tasks": 12,
        "kinds": [
            WithheldKind.HELD_OUT_TASKS.value,
            WithheldKind.REFERENCE_SOLUTIONS.value,
        ],
        "answer_exposure": EnvHubAnswerExposure.WITHHELD.value,
    }
    assert "secret_eval_glob" not in v1_resp.content.decode("utf-8")
    assert "secret_ref.py" not in v1_resp.content.decode("utf-8")


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_replays_endpoint_lists_and_fetches_single_replay_excluding_withdrawn_and_unknown(
    anon_client: APIClient, org: Organization, monkeypatch
):
    presigned_calls: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_presign(bucket_name: str, object_key: str, **kwargs: Any) -> str:
        presigned_calls.append((bucket_name, object_key, dict(kwargs)))
        expires_sec = int(kwargs["expires"].total_seconds())
        return (
            f"https://signed.example/{bucket_name}/{object_key}"
            f"?X-Amz-Expires={expires_sec}&X-Amz-Signature=testsignature"
        )

    monkeypatch.setattr(
        "simulate.services.env_hub.evidence.get_presigned_object_url",
        _fake_presign,
    )

    publisher = _create_publisher(org, handle="futureagi")
    entry = _create_entry(publisher, name="retail")
    version_1 = _create_version(entry, version="1.0.0", set_latest=False)
    version_2 = _create_version(entry, version="2.0.0", set_latest=True)

    v1_replay = _create_replay(version_1, task_id="train-v1", reward=0.5)
    v2_replay = _create_replay(
        version_2,
        task_id="train-v2-graded",
        reward=1.0,
        document={"steps": [{"turn": 1, "tool": "refund", "ok": True}]},
        media_key="harness-releases/env-hub/replays/copied-video.mp4",
    )
    v2_ungraded = _create_replay(
        version_2,
        task_id="train-v2-ungraded",
        outcome=EnvHubReplayOutcome.GRADING_ERROR,
        reward=None,
        document={"steps": [{"turn": 1, "tool": "lookup"}]},
        media_key="harness-trial-media/org/job/internal-video-secret.mp4",
    )
    withdrawn_replay = _create_replay(version_2, task_id="withdrawn", withdrawn=True)
    draft_replay = _create_replay(version_2, task_id="draft", published=False)

    # List replays on latest version (defers preview and certification_report)
    with assert_no_sql_writes() as replay_sql:
        list_resp = anon_client.get(f"{BASE_URL}futureagi/retail/replays/")
    assert list_resp.status_code == 200
    for query in replay_sql.captured_queries:
        assert "preview" not in query["sql"].lower()
        assert "certification_report" not in query["sql"].lower()
    assert list_resp["Cache-Control"] == EXPECTED_CACHE_CONTROL
    assert list_resp["ETag"]
    list_body = list_resp.json()
    assert list_body["schema"] == CATALOG_SCHEMA_ID
    assert list_body["ref"] == "@futureagi/retail"
    assert list_body["version"] == "2.0.0"
    returned_ids = {item["id"] for item in list_body["replays"]}
    assert returned_ids == {str(v2_replay.id), str(v2_ungraded.id)}
    # Uncopied trial media keys and raw media_key fields must never appear; copied hub media gets a signed URL.
    assert "internal-video-secret.mp4" not in list_resp.content.decode("utf-8")
    assert "harness-trial-media/" not in list_resp.content.decode("utf-8")
    replays_by_id = {item["id"]: item for item in list_body["replays"]}
    assert "media_key" not in replays_by_id[str(v2_replay.id)]
    assert "X-Amz-Signature=" in replays_by_id[str(v2_replay.id)]["media_url"]
    assert "X-Amz-Expires=900" in replays_by_id[str(v2_replay.id)]["media_url"]
    assert "media_key" not in replays_by_id[str(v2_ungraded.id)]
    assert "media_url" not in replays_by_id[str(v2_ungraded.id)]
    assert [key for _, key, _ in presigned_calls] == [
        "harness-releases/env-hub/replays/copied-video.mp4"
    ]
    assert presigned_calls[0][2]["expires"] == timedelta(minutes=15)
    assert presigned_calls[0][2]["request_date"] is not None

    # Fetch single graded replay by ?id=
    with assert_no_sql_writes():
        single_resp = anon_client.get(
            f"{BASE_URL}futureagi/retail/replays/?id={v2_replay.id}"
        )
    assert single_resp.status_code == 200
    assert single_resp["Cache-Control"] == EXPECTED_CACHE_CONTROL
    assert single_resp["ETag"]
    single_body = single_resp.json()
    assert single_body["replay"]["id"] == str(v2_replay.id)
    assert single_body["replay"]["task_id"] == "train-v2-graded"
    assert single_body["replay"]["reward"] == 1.0
    assert single_body["replay"]["document"] == {
        "steps": [{"turn": 1, "tool": "refund", "ok": True}]
    }
    assert "media_key" not in single_body["replay"]
    assert "X-Amz-Signature=" in single_body["replay"]["media_url"]

    # Fetch single ungraded replay: reward stays None, never 0.0
    with assert_no_sql_writes():
        ungraded_resp = anon_client.get(
            f"{BASE_URL}futureagi/retail/replays/?id={v2_ungraded.id}"
        )
    assert ungraded_resp.status_code == 200
    assert ungraded_resp.json()["replay"]["reward"] is None

    # Version-scoped replays
    with assert_no_sql_writes():
        v1_resp = anon_client.get(f"{BASE_URL}futureagi/retail/replays/?version=1.0.0")
    assert v1_resp.status_code == 200
    assert [r["id"] for r in v1_resp.json()["replays"]] == [str(v1_replay.id)]

    # Unknown, malformed, withdrawn, draft, and cross-version replay IDs all return exact same 404
    unknown_404 = anon_client.get(
        f"{BASE_URL}futureagi/retail/replays/?id={uuid.uuid4()}"
    )
    assert unknown_404.status_code == 404
    for bad_id in (
        "not-a-uuid",
        str(withdrawn_replay.id),
        str(draft_replay.id),
        str(v1_replay.id),
    ):
        with assert_no_sql_writes():
            resp = anon_client.get(f"{BASE_URL}futureagi/retail/replays/?id={bad_id}")
        assert resp.status_code == 404
        assert resp.content == unknown_404.content


# --- 5. 410 Gone (removed / quarantined) and exact 404 parity -------------------------------


@override_settings(ENV_HUB_PUBLIC_API=True)
@pytest.mark.parametrize(
    "entry_status",
    [EnvHubEntryStatus.REMOVED, EnvHubEntryStatus.QUARANTINED],
)
def test_removed_and_quarantined_public_entries_return_410_with_category_and_no_leak(
    anon_client: APIClient, org: Organization, entry_status: EnvHubEntryStatus
):
    publisher = _create_publisher(org, handle="acme-pub", tier=Publisher.Tier.COMMUNITY)
    entry = _create_entry(
        publisher,
        name="takedown-env",
        status=entry_status,
        title="LEAKED_TAKEDOWN_TITLE",
        summary="LEAKED_TAKEDOWN_SUMMARY",
    )
    version = _create_version(
        entry,
        preview={"tasks": [_task_card(id="LEAKED_TASK_ID", title="LEAKED_TASK_TITLE")]},
        withheld_globs=["tests/LEAKED_GLOB/*"],
        license_notice="LEAKED_NOTICE",
    )
    replay = _create_replay(version, task_id="LEAKED_REPLAY_TASK")

    for url in (
        f"{BASE_URL}acme-pub/takedown-env/",
        f"{BASE_URL}@acme-pub/takedown-env/",
        f"{BASE_URL}acme-pub/takedown-env/?version=1.0.0",
        f"{BASE_URL}acme-pub/takedown-env/tasks/",
        f"{BASE_URL}acme-pub/takedown-env/replays/",
        f"{BASE_URL}acme-pub/takedown-env/replays/?id={replay.id}",
    ):
        with assert_no_sql_writes():
            response = anon_client.get(url)
        assert response.status_code == 410, f"Expected 410 for {url}"
        assert response["Cache-Control"] == EXPECTED_CACHE_CONTROL
        assert response["ETag"]
        payload = response.json()
        assert payload["status"] == entry_status.value
        assert payload["category"] == entry_status.value
        assert payload["ref"] == "@acme-pub/takedown-env"
        assert payload["notice"]["status"] == entry_status.value
        validate_catalog_entry(payload["notice"])

        # 410 must never downgrade to 304 on If-None-Match
        conditional_410 = anon_client.get(url, HTTP_IF_NONE_MATCH=response["ETag"])
        assert conditional_410.status_code == 410

        raw_text = response.content.decode("utf-8")
        for forbidden in (
            "LEAKED_TAKEDOWN_TITLE",
            "LEAKED_TAKEDOWN_SUMMARY",
            "LEAKED_TASK_ID",
            "LEAKED_TASK_TITLE",
            "LEAKED_GLOB",
            "LEAKED_NOTICE",
            "LEAKED_REPLAY_TASK",
        ):
            assert forbidden not in raw_text


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_unknown_private_unlisted_inactive_and_unpublished_share_exact_404_body(
    anon_client: APIClient, org: Organization
):
    now = timezone.now()
    active_pub = _create_publisher(org, handle="active-pub", tier=Publisher.Tier.COMMUNITY)
    suspended_pub = _create_publisher(
        org, handle="suspended-pub", tier=Publisher.Tier.COMMUNITY, suspended_at=now
    )
    erased_pub = _create_publisher(
        org, handle="erased-pub", tier=Publisher.Tier.COMMUNITY, erased_at=now
    )

    _create_version(
        _create_entry(
            active_pub,
            name="private-listed",
            visibility=EnvHubVisibility.PRIVATE,
            owner_org=org,
        )
    )
    _create_version(
        _create_entry(
            active_pub,
            name="private-removed",
            visibility=EnvHubVisibility.PRIVATE,
            status=EnvHubEntryStatus.REMOVED,
            owner_org=org,
        )
    )
    _create_version(
        _create_entry(
            active_pub,
            name="private-quarantined",
            visibility=EnvHubVisibility.PRIVATE,
            status=EnvHubEntryStatus.QUARANTINED,
            owner_org=org,
        )
    )
    _create_version(
        _create_entry(
            active_pub,
            name="public-unlisted",
            status=EnvHubEntryStatus.UNLISTED,
        )
    )
    _create_version(
        _create_entry(active_pub, name="unpublished-only"),
        published=False,
        set_latest=False,
    )
    _create_version(_create_entry(suspended_pub, name="suspended-listed"))
    _create_version(
        _create_entry(
            suspended_pub,
            name="suspended-removed",
            status=EnvHubEntryStatus.REMOVED,
        )
    )
    _create_version(_create_entry(erased_pub, name="erased-listed"))

    with assert_no_sql_writes():
        baseline = anon_client.get(f"{BASE_URL}no-such-pub/no-such-env/")
    assert baseline.status_code == 404

    hidden_refs = [
        ("active-pub", "no-such-env"),
        ("@@active-pub", "no-such-env"),
        ("active-pub", "private-listed"),
        ("active-pub", "private-removed"),
        ("active-pub", "private-quarantined"),
        ("active-pub", "public-unlisted"),
        ("active-pub", "unpublished-only"),
        ("suspended-pub", "suspended-listed"),
        ("suspended-pub", "suspended-removed"),
        ("erased-pub", "erased-listed"),
    ]
    for handle, name in hidden_refs:
        for suffix in ("", "tasks/", "replays/"):
            with assert_no_sql_writes():
                response = anon_client.get(f"{BASE_URL}{handle}/{name}/{suffix}")
            assert response.status_code == 404
            assert response.content == baseline.content


# --- 6. Cache-Control, ETag, and conditional If-None-Match (304) ----------------------------


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_cache_control_etag_and_if_none_match_304_across_all_endpoints(
    anon_client: APIClient, org: Organization, monkeypatch
):
    now = timezone.now()
    base_time = now.replace(minute=(now.minute // 5) * 5, second=10, microsecond=0)
    publisher = _create_publisher(org, handle="futureagi")
    entry = _create_entry(publisher, name="retail", title="Initial Title")
    version = _create_version(entry)
    replay = _create_replay(version)

    urls = [
        BASE_URL,
        f"{BASE_URL}futureagi/retail/",
        f"{BASE_URL}futureagi/retail/tasks/",
        f"{BASE_URL}futureagi/retail/replays/",
        f"{BASE_URL}futureagi/retail/replays/?id={replay.id}",
    ]

    for url in urls:
        monkeypatch.setattr(timezone, "now", lambda: base_time)
        first = anon_client.get(url)
        assert first.status_code == 200
        assert first["Cache-Control"] == PUBLIC_CACHE_CONTROL == EXPECTED_CACHE_CONTROL
        etag = first["ETag"]
        assert etag.startswith('"') and etag.endswith('"')

        # Exact ETag -> 304 Not Modified even after clock advances (generated_at excluded from ETag)
        monkeypatch.setattr(
            timezone, "now", lambda: base_time + timedelta(seconds=45)
        )
        with assert_no_sql_writes():
            not_modified = anon_client.get(url, HTTP_IF_NONE_MATCH=etag)
        assert not_modified.status_code == 304
        assert not_modified.content == b""
        assert not_modified["Cache-Control"] == EXPECTED_CACHE_CONTROL
        assert not_modified["ETag"] == etag

        # Weak ETag and multi-tag header -> 304
        weak_resp = anon_client.get(url, HTTP_IF_NONE_MATCH=f"W/{etag}")
        assert weak_resp.status_code == 304
        multi_resp = anon_client.get(url, HTTP_IF_NONE_MATCH=f'"other", {etag}')
        assert multi_resp.status_code == 304

        # Non-matching ETag -> 200
        mismatch = anon_client.get(url, HTTP_IF_NONE_MATCH='"stale-etag"')
        assert mismatch.status_code == 200
        assert mismatch["ETag"] == etag

    # Mutating entry title invalidates ETag on list and detail
    old_detail_etag = anon_client.get(f"{BASE_URL}futureagi/retail/")["ETag"]
    entry.title = "Updated Title"
    entry.save(update_fields=["title"])
    refreshed = anon_client.get(
        f"{BASE_URL}futureagi/retail/", HTTP_IF_NONE_MATCH=old_detail_etag
    )
    assert refreshed.status_code == 200
    assert refreshed["ETag"] != old_detail_etag


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_yanked_only_entry_hidden_from_list_and_latest_but_resolvable_by_explicit_version(
    anon_client: APIClient, org: Organization
):
    publisher = _create_publisher(org, handle="acme-yank", tier=Publisher.Tier.COMMUNITY)
    entry = _create_entry(publisher, name="legacy-env", title="Legacy Env")
    _create_version(
        entry,
        version="1.0.0",
        set_latest=False,
        yanked_at=timezone.now(),
        yanked_reason="Deprecated release",
    )

    assert anon_client.get(BASE_URL).json()["total"] == 0
    assert anon_client.get(f"{BASE_URL}acme-yank/legacy-env/").status_code == 404

    with assert_no_sql_writes():
        pinned = anon_client.get(f"{BASE_URL}acme-yank/legacy-env/?version=1.0.0")
    assert pinned.status_code == 200
    assert pinned.json()["entry"]["version"] == "1.0.0"
    assert pinned.json()["versions"][0]["yanked_reason"] == "Deprecated release"


# --- 7. Adversarial leak test across all 4 public endpoints ---------------------------------


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_adversarial_no_held_out_or_internal_secret_leaks_across_all_endpoints(
    anon_client: APIClient, org: Organization
):
    publisher = _create_publisher(org, handle="futureagi")
    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=ENVIRONMENT_DIGEST,
        name="retail",
        object_key="harness-releases/SECRET_ENV_KEY_001.tar.gz",
        manifest={"name": "retail"},
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=SUITE_DIGEST,
        name="retail_base",
        environment=env_release,
        object_key="harness-releases/SECRET_SUITE_KEY_002.tar.gz",
        manifest={
            "name": "retail_base",
            "scenarios": [
                {
                    "key": "HELDOUT_ID_SECRET_003",
                    "title": "HELDOUT_TITLE_SECRET_004",
                    "instruction": "HELDOUT_TEXT_SECRET_005",
                    "split": "test",
                }
            ],
        },
    )
    entry = _create_entry(publisher, name="retail")
    version = _create_version(
        entry,
        environment_release=env_release,
        suite_release=suite_release,
        object_key="harness-releases/SECRET_PKG_KEY_006.tar.gz",
        package_digest=PACKAGE_DIGEST,
        withheld_globs=["tests/SECRET_GLOB_007/*", "solutions/SECRET_SOLVER_008.py"],
        certification_report={"internal": "SECRET_CERT_REPORT_009"},
    )
    replay = _create_replay(
        version,
        media_key="harness-trial-media/org/job/SECRET_MEDIA_KEY_010.mp4",
    )
    copied_replay = _create_replay(
        version,
        task_id="train-002",
        media_key="harness-releases/env-hub/replays/COPIED_HUB_MEDIA_014.mp4",
    )
    _create_replay(
        version,
        task_id="SECRET_WITHDRAWN_REPLAY_011",
        withdrawn=True,
    )
    _create_eval_card(
        version,
        model_label="SECRET_WITHDRAWN_EVAL_012",
        withdrawn=True,
    )
    private_pub = _create_publisher(
        org, handle="secret-org", tier=Publisher.Tier.COMMUNITY
    )
    _create_version(
        _create_entry(
            private_pub,
            name="secret-fork",
            visibility=EnvHubVisibility.PRIVATE,
            owner_org=org,
            title="SECRET_PRIVATE_FORK_013",
        ),
        parent_version=version,
    )

    secrets = [
        "SECRET_ENV_KEY_001",
        "SECRET_SUITE_KEY_002",
        "HELDOUT_ID_SECRET_003",
        "HELDOUT_TITLE_SECRET_004",
        "HELDOUT_TEXT_SECRET_005",
        "SECRET_PKG_KEY_006",
        "SECRET_GLOB_007",
        "SECRET_SOLVER_008",
        "SECRET_CERT_REPORT_009",
        "SECRET_MEDIA_KEY_010",
        "harness-trial-media/",
        "SECRET_WITHDRAWN_REPLAY_011",
        "SECRET_WITHDRAWN_EVAL_012",
        "SECRET_PRIVATE_FORK_013",
    ]
    non_replay_urls = (
        BASE_URL,
        f"{BASE_URL}futureagi/retail/",
        f"{BASE_URL}futureagi/retail/tasks/",
    )
    replay_urls = (
        f"{BASE_URL}futureagi/retail/replays/",
        f"{BASE_URL}futureagi/retail/replays/?id={replay.id}",
        f"{BASE_URL}futureagi/retail/replays/?id={copied_replay.id}",
    )
    for url in (*non_replay_urls, *replay_urls):
        response = anon_client.get(url)
        assert response.status_code == 200
        raw_text = response.content.decode("utf-8")
        assert '"media_key"' not in raw_text, f"Leaked raw media_key on {url}"
        for secret in secrets:
            assert secret not in raw_text, f"Leaked {secret} on {url}"
        if url in non_replay_urls:
            assert "COPIED_HUB_MEDIA_014" not in raw_text, (
                f"Leaked copied replay media on non-replay endpoint {url}"
            )


# --- 8. Flow B6 (API lane): seeded official catalog behind ENV_HUB_PUBLIC_API ---------------


def test_flow_b6_flag_off_404_and_flag_on_lists_confirmed_sealed_entries(
    anon_client: APIClient, tmp_path: Path
):
    fixture_manifest = _write_confirmed_official_manifest(tmp_path)

    for ready_env_name in ("retail", "hr", "clinic_scheduling"):
        _create_system_release_pair(
            env_name=ready_env_name,
            suite_name=f"{ready_env_name}_base",
        )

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
                {
                    "key": "tau-1",
                    "path": "scenarios/tau-1",
                    "origin": "base",
                    "split": "train",
                },
                {
                    "key": "tau-2",
                    "path": "scenarios/tau-2",
                    "origin": "base",
                    "split": "test",
                },
            ],
        },
    )

    _create_system_release_pair(
        env_name="bfcl-v3-simple",
        suite_name="bfcl-v3-simple-suite",
        env_manifest={
            "source": "public_benchmark",
            "benchmark_id": "bfcl-v3-simple",
            "source_mode": SOURCE_MODE_BUNDLED_SUITE,
        },
        suite_manifest={
            "name": "bfcl-v3-simple-suite",
            "source": "public_benchmark",
            "benchmark_id": "bfcl-v3-simple",
            "source_mode": SOURCE_MODE_BUNDLED_SUITE,
            "scenarios": [
                {
                    "key": "bfcl-1",
                    "path": "scenarios/bfcl-1",
                    "origin": "base",
                    "split": "test",
                },
            ],
        },
    )

    expected_published = {
        "retail",
        "hr-operations",
        "clinic-scheduling",
        "tau-bench-retail",
        "bfcl-v3-simple",
    }
    seed_result = seed_official(manifest_path=fixture_manifest)
    assert set(seed_result.published) == expected_published
    assert len(seed_result.published) == 5
    assert (
        seed_result.unpublished["gsm8k"]
        == UnpublishedReason.MISSING_SEALED_SUITE.value
    )
    for unconfirmed_name in XE21_UNCONFIRMED_NAMES:
        assert (
            seed_result.unpublished[unconfirmed_name]
            == UnpublishedReason.MISSING_DATA_LICENSES.value
        )
    remaining_unpublished = {
        name: reason
        for name, reason in seed_result.unpublished.items()
        if name not in XE21_UNCONFIRMED_NAMES
    }
    assert remaining_unpublished
    assert all(
        reason == UnpublishedReason.MISSING_SEALED_SUITE.value
        for reason in remaining_unpublished.values()
    )

    # Flag OFF -> 404 everywhere
    with override_settings(ENV_HUB_PUBLIC_API=False):
        for url in (
            BASE_URL,
            f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/retail/",
            f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/hr-operations/tasks/",
            f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/retail/replays/",
            f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/tau-bench-retail/",
            f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/bfcl-v3-simple/",
        ):
            assert anon_client.get(url).status_code == 404
        assert anon_client.post(BASE_URL, {}, format="json").status_code == 404

    # Flag ON -> lists ONLY the 5 confirmed sealed entries in 2 SQL queries
    with override_settings(ENV_HUB_PUBLIC_API=True):
        with assert_no_sql_writes() as captured:
            list_resp = anon_client.get(BASE_URL)
        assert list_resp.status_code == 200
        assert list_resp["Cache-Control"] == EXPECTED_CACHE_CONTROL
        assert list_resp["ETag"]
        assert len(captured.captured_queries) == 2
        for query in captured.captured_queries:
            assert "preview" not in query["sql"].lower()
            assert "certification_report" not in query["sql"].lower()

        body = list_resp.json()
        assert body["schema"] == CATALOG_SCHEMA_ID
        assert body["total"] == 5
        assert len(body["entries"]) == 5
        first_entry = body["entries"][0]
        assert {
            "ors_name",
            "data_source",
            "task_count",
            "upstream_task_count",
            "split_counts",
            "answer_exposure",
            "forked_from",
            "eval_cards",
        }.issubset(first_entry.keys())
        assert "orsName" not in first_entry
        assert "dataSource" not in first_entry
        assert "pageSize" not in body
        assert "generatedAt" not in body
        validate_catalog_document(
            {
                "schema": body["schema"],
                "generated_at": body["generated_at"],
                "entries": body["entries"],
            }
        )

        entries_by_name = {entry["name"]: entry for entry in body["entries"]}
        assert set(entries_by_name) == expected_published

        for full_name in (
            "retail",
            "hr-operations",
            "clinic-scheduling",
            "tau-bench-retail",
        ):
            assert (
                entries_by_name[full_name]["data_source"]
                == CatalogDataSource.FULL.value
            )
            assert (
                entries_by_name[full_name]["group"]
                == CatalogGroup.ENVIRONMENTS.value
            )

        bfcl_entry = entries_by_name["bfcl-v3-simple"]
        assert bfcl_entry["data_source"] == CatalogDataSource.REFERENCE_TASKS.value
        assert bfcl_entry["group"] == CatalogGroup.BENCHMARK_PREVIEW.value
        assert bfcl_entry["ors_name"] is None

        # Unsealed gsm8k is absent from list and returns 404 on every public endpoint
        assert "gsm8k" not in entries_by_name
        for suffix in ("", "tasks/", "replays/"):
            with assert_no_sql_writes():
                unsealed_resp = anon_client.get(
                    f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/gsm8k/{suffix}"
                )
            assert unsealed_resp.status_code == 404

        # Spot-check detail, tasks, and replays on published entries with zero SQL writes
        for name in ("retail", "hr-operations", "tau-bench-retail", "bfcl-v3-simple"):
            with assert_no_sql_writes():
                detail_resp = anon_client.get(
                    f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{name}/"
                )
            assert detail_resp.status_code == 200
            validate_catalog_entry(detail_resp.json()["entry"])

            with assert_no_sql_writes():
                tasks_resp = anon_client.get(
                    f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{name}/tasks/"
                )
            assert tasks_resp.status_code == 200
            assert "withheld" in tasks_resp.json()

            with assert_no_sql_writes():
                replays_resp = anon_client.get(
                    f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{name}/replays/"
                )
            assert replays_resp.status_code == 200
            assert replays_resp.json()["replays"] == []

        # Unconfirmed XE-21 entries return 404 on every public endpoint
        assert set(entries_by_name).isdisjoint(XE21_UNCONFIRMED_NAMES)
        for unconfirmed_name in XE21_UNCONFIRMED_NAMES:
            for suffix in ("", "tasks/", "replays/"):
                with assert_no_sql_writes():
                    resp = anon_client.get(
                        f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/{unconfirmed_name}/{suffix}"
                    )
                assert resp.status_code == 404


def test_flow_b6_shipped_manifest_publishes_zero_rows_and_public_list_returns_zero(
    anon_client: APIClient,
):
    seed_result = seed_official()
    assert seed_result.published == []
    assert len(seed_result.unpublished) == 31

    with override_settings(ENV_HUB_PUBLIC_API=True):
        with assert_no_sql_writes():
            list_resp = anon_client.get(BASE_URL)
        assert list_resp.status_code == 200
        body = list_resp.json()
        assert body["total"] == 0
        assert body["entries"] == []
        validate_catalog_document(
            {
                "schema": body["schema"],
                "generated_at": body["generated_at"],
                "entries": body["entries"],
            }
        )
        assert (
            anon_client.get(
                f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/retail/"
            ).status_code
            == 404
        )
        assert (
            anon_client.get(
                f"{BASE_URL}{OFFICIAL_PUBLISHER_HANDLE}/gsm8k/"
            ).status_code
            == 404
        )
