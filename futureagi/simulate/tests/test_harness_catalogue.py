"""Tests for the T29 unified Environment Catalogue API and service."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    EnvHubEntry,
    EnvHubVersion,
    HarnessAgentBinding,
    HarnessCatalogueExternalEntry,
    HarnessCatalogueInterest,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import public_versions
from simulate.serializers.harness_release import (
    HarnessCatalogueAddLinkResponseSerializer,
    HarnessCatalogueInterestResponseSerializer,
    HarnessCatalogueListResponseSerializer,
)
from simulate.services import harness_catalogue
from simulate.services.env_hub import publishing as env_hub_publishing
from simulate.services.env_hub.publishing import (
    OFFICIAL_MANIFEST_PATH,
    OFFICIAL_PUBLISHER_HANDLE,
    ensure_official_publisher,
    official_hub_name,
    seed_official,
)
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)

CATALOGUE_URL = "/simulate/api/harness-releases/catalogue/"
OPEN_ENVS_URL = "/simulate/api/harness-releases/catalogue/open-environments/"
INTEREST_URL = "/simulate/api/harness-releases/catalogue/interest/"


@contextmanager
def _system_release_context(organization):
    """Clear ambient thread-local org/workspace context when creating system releases
    so `tfc.utils.signals` does not overwrite `organization=None`."""
    if organization is not None:
        yield
        return
    prev_ws = get_current_workspace()
    prev_org = get_current_organization()
    prev_user = get_current_user()
    clear_workspace_context()
    try:
        yield
    finally:
        set_workspace_context(workspace=prev_ws, organization=prev_org, user=prev_user)


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def _create_suite(
    environment: HarnessEnvironmentRelease,
    *,
    name: str,
    scenario_count: int,
    origin: str = "base",
    organization=None,
) -> HarnessSuiteRelease:
    suite_digest = _digest(f"suite:{environment.digest}:{name}:{uuid.uuid4()}")
    scenarios = [
        {"key": f"case_{idx}", "path": f"scenarios/case_{idx}", "origin": origin}
        for idx in range(scenario_count)
    ]
    with _system_release_context(organization):
        return HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            digest=suite_digest,
            name=name,
            environment=environment,
            object_key=f"harness-releases/test/{suite_digest.removeprefix('sha256:')}.tar.gz",
            manifest={
                "schema_version": "futureagi.suite-release.v1",
                "name": name,
                "digest": suite_digest,
                "environment": {"digest": environment.digest},
                "scenarios": scenarios,
            },
            personas=[],
        )


def _create_release(
    name: str,
    *,
    organization=None,
    title: str | None = None,
    summary: str = "",
    channel: str = "chat",
    agent_type: str | None = None,
    task_type: str | None = None,
    category: str | None = None,
    source_kind: str | None = None,
    source_host: str | None = None,
    source_url: str | None = None,
    support_status: str | None = None,
    support_note: str | None = None,
    release_status: str | None = None,
    split_counts: dict | None = None,
    scenario_count: int | None = 8,
    version: str | None = None,
    include_catalogue: bool = True,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease | None]:
    env_digest = _digest(
        f"env:{getattr(organization, 'id', 'system')}:{name}:{uuid.uuid4()}"
    )
    metadata: dict = {}
    if include_catalogue:
        catalogue_meta: dict = {
            "title": title or name.replace("_", " ").title(),
            "summary": summary,
            "channel": channel,
            "records": {"customers": 10},
            "apps": [],
            "example_requests": ["Help me with my account"],
        }
        if agent_type is not None:
            catalogue_meta["agent_type"] = agent_type
        if task_type is not None:
            catalogue_meta["task_type"] = task_type
        if category is not None:
            catalogue_meta["category"] = category
        if source_kind is not None:
            catalogue_meta["source_kind"] = source_kind
        if source_host is not None:
            catalogue_meta["source_host"] = source_host
        if source_url is not None:
            catalogue_meta["source_url"] = source_url
        if support_status is not None:
            catalogue_meta["support_status"] = support_status
        if support_note is not None:
            catalogue_meta["support_note"] = support_note
        if release_status is not None:
            catalogue_meta["release_status"] = release_status
        if split_counts is not None:
            catalogue_meta["split_counts"] = split_counts
        metadata["catalogue"] = catalogue_meta
    if version is not None:
        metadata["version"] = version

    with _system_release_context(organization):
        environment = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            digest=env_digest,
            name=name,
            object_key=f"harness-releases/test/{env_digest.removeprefix('sha256:')}.tar.gz",
            manifest={
                "schema_version": "futureagi.environment-release.v1",
                "name": name,
                "digest": env_digest,
                "metadata": metadata,
            },
            tools=[
                {
                    "name": "lookup",
                    "description": "Look up record",
                    "mutates_state": False,
                }
            ],
            policy={"rules": []},
        )
    suite = None
    if scenario_count is not None:
        suite = _create_suite(
            environment,
            name=f"{name}_base",
            scenario_count=scenario_count,
            origin="base",
            organization=organization,
        )
    return environment, suite


def _create_binding(
    organization, workspace, environment: HarnessEnvironmentRelease, label: str
) -> HarnessAgentBinding:
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=f"Agent {label}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        contact_number="",
        inbound=False,
        provider="retell_chat",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    return HarnessAgentBinding.no_workspace_objects.create(
        organization=organization,
        digest=_digest(f"binding:{organization.id}:{environment.digest}:{label}"),
        agent_version=version,
        environment=environment,
        mode="canonical",
        document={"mode": "canonical"},
    )


def _create_hub_version(
    *,
    publisher: Publisher,
    entry_name: str,
    domain: str,
    modalities: list[str],
    title: str | None = None,
    summary: str = "",
    environment_release: HarnessEnvironmentRelease | None = None,
    suite_release: HarnessSuiteRelease | None = None,
    environment_digest: str | None = None,
    version: str = "1.0.0",
    visibility: str = EnvHubVisibility.PUBLIC,
    entry_status: str = EnvHubEntryStatus.LISTED,
    owner_org: Organization | None = None,
    published: bool = True,
    yanked: bool = False,
    license_spdx: str = "Apache-2.0",
    license_notice: str = "Copyright Future AGI. Licensed under Apache-2.0.",
) -> EnvHubVersion:
    now = timezone.now()
    resolved_title = (
        title if title is not None else entry_name.replace("-", " ").title()
    )
    entry, _ = EnvHubEntry.no_workspace_objects.get_or_create(
        publisher=publisher,
        name=entry_name,
        defaults={
            "visibility": visibility,
            "owner_org": owner_org,
            "title": resolved_title,
            "summary": summary,
            "status": entry_status,
        },
    )
    if entry.status != entry_status:
        entry.status = entry_status
        entry.save(update_fields=["status", "updated_at"])

    resolved_digest = (
        environment_digest
        if environment_digest is not None
        else (environment_release.digest if environment_release is not None else "")
    )
    hub_version = EnvHubVersion.no_workspace_objects.create(
        entry=entry,
        version=version,
        semver_key=semver_key(version),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx=license_spdx,
        license_notice=license_notice,
        data_licenses=[],
        commercial_safe=True,
        byo_only=False,
        domain=domain,
        modalities=modalities,
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        environment_release=environment_release,
        suite_release=suite_release,
        environment_digest=resolved_digest,
        suite_digest=suite_release.digest if suite_release is not None else "",
        published_at=now if published else None,
        yanked_at=now if yanked else None,
    )
    if published and not yanked:
        entry.latest_version = hub_version
        entry.save(update_fields=["latest_version", "updated_at"])
    return hub_version


def _write_confirmed_ready_manifest(tmp_path: Path) -> Path:
    document = json.loads(OFFICIAL_MANIFEST_PATH.read_text(encoding="utf-8"))
    for entry in document["entries"]:
        if entry["source_kind"] == "ready_environment":
            entry["confirmed_by"] = "Jane Doe"
            entry["confirmed_on"] = "2026-12-20"
    manifest_path = tmp_path / "env_hub_official_ready_confirmed.json"
    manifest_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return manifest_path


def _seed_catalogue_releases():
    """Register real releases spanning all three sources, support states, and split metadata."""
    banking, banking_base = _create_release(
        "banking",
        title="Retail Banking",
        summary="Verify account ownership and process card disputes",
        channel="chat",
        scenario_count=10,
        version="2026.10.2",
    )
    # Extra custom suite must NOT be added into tasks_count (base suite is authoritative).
    _create_suite(banking, name="banking_custom", scenario_count=4, origin="custom")
    _create_hub_version(
        publisher=ensure_official_publisher(),
        entry_name="banking",
        domain="banking",
        modalities=["text", "tools"],
        environment_release=banking,
        suite_release=banking_base,
    )

    flight_desk, _ = _create_release(
        "flight_change_desk",
        title="Flight Change Desk",
        summary="Change or cancel a booked flight under fare rules",
        channel="chat",
        task_type="customer_support",
        category="travel",
        source_kind="open_environments",
        source_host="OpenReward",
        source_url="https://openreward.ai/environments/flight-change-desk",
        support_status="ready_to_run",
        support_note="Tested OpenReward adapter ready to run here.",
        split_counts={"train": 160, "validation": 20, "test": 40},
        scenario_count=220,
        version="1.4.0",
    )
    tau_retail, _ = _create_release(
        "tau_bench_retail",
        title="τ-bench · Retail",
        summary="Help a retail customer change, return or cancel orders under store policy",
        channel="chat",
        task_type="transactions_billing",
        category="retail",
        source_kind="public_benchmark",
        source_host="τ-bench",
        source_url="https://github.com/sierra-research/tau-bench",
        support_status="ready_to_run",
        split_counts={"train": 30, "test": 10},
        scenario_count=40,
        version="tau-1.0-retail-40",
    )
    terminal_bench, _ = _create_release(
        "terminal_bench",
        title="Terminal-Bench",
        summary="Finish a task in a Linux terminal, checked by the task's own tests",
        channel="chat",
        agent_type="coding",
        task_type="coding_terminal",
        category="software",
        source_kind="public_benchmark",
        source_host="Terminal-Bench",
        source_url="https://github.com/laude-institute/terminal-bench",
        support_status="checks_pending",
        support_note="Scores don't match Terminal-Bench's own grader yet.",
        release_status="preview",
        split_counts={"test": 20},
        scenario_count=20,
        version="tb-0.2.1-20",
    )
    return {
        "banking": banking,
        "flight_change_desk": flight_desk,
        "tau_bench_retail": tau_retail,
        "terminal_bench": terminal_bench,
    }


@pytest.mark.django_db
class TestCatalogueListingAndFilters:
    def test_empty_db_returns_empty_catalogue_with_no_hardcoded_entries(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)

        response = client.get(CATALOGUE_URL)

        assert response.status_code == status.HTTP_200_OK, response.data
        serializer = HarnessCatalogueListResponseSerializer(data=response.data)
        assert serializer.is_valid(), serializer.errors
        assert response.data["results"] == []
        assert response.data["total"] == 0
        assert response.data["filtered_total"] == 0
        # Zero-count facet options are omitted
        assert all(options == [] for options in response.data["facets"].values())

    def test_lists_real_releases_across_sources_without_fabricating_splits(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)
        other_org = Organization.objects.create(name="Other Org")
        seeded = _seed_catalogue_releases()

        _create_release(
            "private_org_env",
            organization=organization,
            title="Org Private World",
            summary="Private org environment",
            scenario_count=6,
        )
        _create_release(
            "other_org_secret_env",
            organization=other_org,
            title="Other Org Secret",
            summary="Must never leak across orgs",
            scenario_count=6,
        )
        # Malformed split_counts in manifest must never 500
        _create_release(
            "malformed_splits_env",
            organization=organization,
            title="Malformed Splits",
            split_counts={"train": "not-an-int", "validation": True, "test": 0},
            scenario_count=5,
        )

        response = client.get(CATALOGUE_URL)

        assert response.status_code == status.HTTP_200_OK, response.data
        serializer = HarnessCatalogueListResponseSerializer(data=response.data)
        assert serializer.is_valid(), serializer.errors

        by_key = {item["entry_key"]: item for item in response.data["results"]}
        assert response.data["total"] == len(response.data["results"])
        assert response.data["filtered_total"] == response.data["total"]

        # Future AGI ready release: base suite count (10, NOT 10+4), NO fabricated splits
        banking = by_key["futureagi:banking"]
        assert banking["id"] == str(seeded["banking"].id)
        assert banking["source_kind"] == "futureagi"
        assert banking["support_status"] == "ready_to_run"
        assert banking["can_run"] is True
        assert banking["task_type"] == "transactions_billing"
        assert banking["category"] == "banking"
        assert banking["agent_type"] == "chat"
        assert banking["license_spdx"] == "Apache-2.0"
        assert (
            banking["license_notice"]
            == "Copyright Future AGI. Licensed under Apache-2.0."
        )
        assert banking["tasks_count"] == 10
        assert banking["splits"] == []
        assert banking["split_counts"] == {}
        assert banking["rl_access"] == "eval_only"
        assert banking["release_version"] == "2026.10.2"
        assert banking["release_status"] == "locked"
        assert banking["release"]["digest"] == seeded["banking"].digest

        # Open environments runnable release carries explicit splits & rl_ready
        flight = by_key["open_environments:flight_change_desk"]
        assert flight["source_kind"] == "open_environments"
        assert flight["source_host"] == "OpenReward"
        assert flight["can_run"] is True
        assert flight["support_status"] == "ready_to_run"
        assert flight["splits"] == ["train", "validation", "test"]
        assert flight["split_counts"] == {"train": 160, "validation": 20, "test": 40}
        assert flight["rl_access"] == "rl_ready"
        assert flight["tasks_count"] == 220
        assert flight["license_spdx"] is None
        assert flight["license_notice"] == ""

        # Public benchmark ready vs checks_pending
        tau = by_key["public_benchmark:tau_bench_retail"]
        assert tau["can_run"] is True
        assert tau["rl_access"] == "rl_ready"
        assert tau["splits"] == ["train", "test"]

        tb = by_key["public_benchmark:terminal_bench"]
        assert tb["can_run"] is False
        assert tb["support_status"] == "checks_pending"
        assert tb["agent_type"] == "coding"
        assert tb["rl_access"] == "not_runnable"
        assert tb["release_status"] == "preview"

        # Org's own releases are visible; another org's release is strictly excluded
        names = {item["name"] for item in response.data["results"]}
        assert "Org Private World" in names
        assert "Malformed Splits" in names
        assert "Other Org Secret" not in names

        # Malformed splits degrade safely to empty splits + eval_only
        malformed = next(
            item
            for item in response.data["results"]
            if item["name"] == "Malformed Splits"
        )
        assert malformed["splits"] == []
        assert malformed["split_counts"] == {}
        assert malformed["rl_access"] == "eval_only"

        # Facets omit zero-count options
        for facet_options in response.data["facets"].values():
            assert all(option["count"] > 0 for option in facet_options)

    @pytest.mark.parametrize(
        ("params", "expected_keys", "excluded_keys"),
        [
            (
                {"agent_type": "coding"},
                {"public_benchmark:terminal_bench"},
                {"open_environments:flight_change_desk", "futureagi:banking"},
            ),
            (
                {"task_type": "customer_support"},
                {"open_environments:flight_change_desk"},
                {"futureagi:banking"},
            ),
            (
                {"category": "travel"},
                {"open_environments:flight_change_desk"},
                {"public_benchmark:tau_bench_retail"},
            ),
            (
                {"support": "checks_pending"},
                {"public_benchmark:terminal_bench"},
                {"open_environments:flight_change_desk", "futureagi:banking"},
            ),
            (
                {"split": "validation"},
                {"open_environments:flight_change_desk"},
                {"public_benchmark:tau_bench_retail", "futureagi:banking"},
            ),
            (
                {"source": "public_benchmark"},
                {
                    "public_benchmark:tau_bench_retail",
                    "public_benchmark:terminal_bench",
                },
                {"open_environments:flight_change_desk", "futureagi:banking"},
            ),
            (
                {"release": "preview"},
                {"public_benchmark:terminal_bench"},
                {"public_benchmark:tau_bench_retail", "futureagi:banking"},
            ),
            (
                {"q": "flight"},
                {"open_environments:flight_change_desk"},
                {"public_benchmark:terminal_bench"},
            ),
        ],
    )
    def test_filters_and_search_keep_unfiltered_non_zero_facets(
        self, organization, workspace, params, expected_keys, excluded_keys
    ):
        client = _member_client(organization, workspace)
        _seed_catalogue_releases()

        response = client.get(CATALOGUE_URL, params)

        assert response.status_code == status.HTTP_200_OK, response.data
        returned_keys = {item["entry_key"] for item in response.data["results"]}
        assert expected_keys <= returned_keys
        assert returned_keys.isdisjoint(excluded_keys)
        assert response.data["filtered_total"] == len(response.data["results"])
        assert response.data["total"] >= response.data["filtered_total"]
        # Facets reflect the unfiltered visible catalogue and omit count-0 entries
        source_total = sum(opt["count"] for opt in response.data["facets"]["source"])
        assert source_total == response.data["total"]
        for facet_options in response.data["facets"].values():
            assert all(option["count"] > 0 for option in facet_options)

    def test_sort_options_name_tasks_and_recent(self, organization, workspace):
        client = _member_client(organization, workspace)
        _seed_catalogue_releases()
        add_resp = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/newest-env"},
            format="json",
        )
        assert add_resp.status_code == status.HTTP_201_CREATED

        by_name = client.get(CATALOGUE_URL, {"sort": "name"})
        assert by_name.status_code == status.HTTP_200_OK
        names = [item["name"].lower() for item in by_name.data["results"]]
        assert names == sorted(names)

        by_tasks = client.get(CATALOGUE_URL, {"sort": "tasks"})
        assert by_tasks.status_code == status.HTTP_200_OK
        task_counts = [item["tasks_count"] for item in by_tasks.data["results"]]
        non_null = [count for count in task_counts if count is not None]
        assert non_null == sorted(non_null, reverse=True)
        first_none = task_counts.index(None)
        assert all(value is None for value in task_counts[first_none:])

        by_recent = client.get(CATALOGUE_URL, {"sort": "recent"})
        assert by_recent.status_code == status.HTTP_200_OK
        assert (
            by_recent.data["results"][0]["entry_key"]
            == "ext:github/example-org/newest-env"
        )

    @pytest.mark.parametrize(
        "params",
        [
            {"agent_type": "invalid"},
            {"task_type": "not_a_task"},
            {"category": "unknown_category"},
            {"support": "unsupported_state"},
            {"split": "holdout"},
            {"source": "external"},
            {"release": "beta"},
            {"sort": "popularity"},
        ],
    )
    def test_invalid_query_params_return_400(self, organization, workspace, params):
        client = _member_client(organization, workspace)

        response = client.get(CATALOGUE_URL, params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_most_used_sort_is_strictly_org_scoped(self, organization, workspace):
        client = _member_client(organization, workspace)
        other_org = Organization.objects.create(name="Peer Org")
        other_ws = Workspace.objects.create(
            organization=other_org,
            name="Default",
            is_default=True,
            created_by=workspace.created_by,
        )

        banking_env, _ = _create_release("banking", title="Banking", scenario_count=6)
        retail_env, _ = _create_release("retail", title="Retail", scenario_count=6)
        org_private_env, _ = _create_release(
            "custom_org",
            organization=organization,
            title="Custom Org",
            scenario_count=6,
        )

        # Other org has 5 bindings on banking — must NEVER leak into this org's count
        for idx in range(5):
            _create_binding(other_org, other_ws, banking_env, f"other-{idx}")

        # This org: 2 live bindings on retail, 1 live + 1 soft-deleted on banking, 3 on custom_org
        _create_binding(organization, workspace, retail_env, "r1")
        _create_binding(organization, workspace, retail_env, "r2")
        deleted_binding = _create_binding(organization, workspace, banking_env, "b-del")
        deleted_binding.delete()
        _create_binding(organization, workspace, banking_env, "b1")
        _create_binding(organization, workspace, org_private_env, "o1")
        _create_binding(organization, workspace, org_private_env, "o2")
        _create_binding(organization, workspace, org_private_env, "o3")

        response = client.get(CATALOGUE_URL, {"sort": "most_used"})

        assert response.status_code == status.HTTP_200_OK, response.data
        assert [item["name"] for item in response.data["results"]] == [
            "Custom Org",
            "Retail",
            "Banking",
        ]
        assert [item["usage_count"] for item in response.data["results"]] == [3, 2, 1]


@pytest.mark.django_db
class TestAddOpenEnvironmentLink:
    def test_adds_links_with_unread_defaults_and_case_insensitive_dedup(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)

        gh_first = client.post(
            OPEN_ENVS_URL,
            {"url": "https://www.github.com/Example-Org/Sample-Env.git/"},
            format="json",
        )
        assert gh_first.status_code == status.HTTP_201_CREATED, gh_first.data
        assert HarnessCatalogueAddLinkResponseSerializer(data=gh_first.data).is_valid()
        assert gh_first.data["created"] is True
        entry = gh_first.data["entry"]
        assert entry["entry_key"] == "ext:github/example-org/sample-env"
        assert entry["name"] == "Example-Org/Sample-Env"
        assert entry["source_kind"] == "open_environments"
        assert entry["source_host"] == "GitHub"
        assert entry["source_url"] == "https://github.com/example-org/sample-env"
        assert entry["support_status"] == "discovered_unsupported"
        assert entry["can_run"] is False
        assert entry["tasks_count"] is None
        assert entry["splits"] == []
        assert entry["split_counts"] == {}
        assert entry["tagline"] == ""
        assert entry["description"] == ""
        assert entry["agent_type"] is None
        assert entry["task_type"] is None
        assert entry["category"] is None
        assert entry["license_spdx"] is None
        assert entry["license_notice"] == ""
        assert entry["rl_access"] == "not_runnable"
        assert entry["release_version"] is None
        assert entry["release_status"] == "unreleased"
        assert entry["is_user_added"] is True

        # Case-insensitive duplicate returns 200 with created=False and same row id
        gh_dup = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/sample-env"},
            format="json",
        )
        assert gh_dup.status_code == status.HTTP_200_OK, gh_dup.data
        assert gh_dup.data["created"] is False
        assert gh_dup.data["entry"]["id"] == entry["id"]
        assert (
            HarnessCatalogueExternalEntry.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )

        # OpenReward URL works and canonicalizes cleanly
        or_resp = client.post(
            OPEN_ENVS_URL,
            {"url": "https://openreward.ai/environments/Billing-Desk/"},
            format="json",
        )
        assert or_resp.status_code == status.HTTP_201_CREATED, or_resp.data
        assert or_resp.data["created"] is True
        or_entry = or_resp.data["entry"]
        assert or_entry["entry_key"] == "ext:openreward/environments/billing-desk"
        assert or_entry["name"] == "Billing-Desk"
        assert or_entry["source_host"] == "OpenReward"
        assert (
            or_entry["source_url"] == "https://openreward.ai/environments/billing-desk"
        )
        assert or_entry["can_run"] is False
        assert or_entry["tasks_count"] is None
        assert or_entry["splits"] == []
        assert or_entry["license_spdx"] is None
        assert or_entry["license_notice"] == ""

        # Both entries show up in GET catalogue
        listing = client.get(CATALOGUE_URL, {"source": "open_environments"})
        assert listing.status_code == status.HTTP_200_OK
        assert HarnessCatalogueListResponseSerializer(data=listing.data).is_valid()
        keys = {item["entry_key"] for item in listing.data["results"]}
        assert keys == {
            "ext:github/example-org/sample-env",
            "ext:openreward/environments/billing-desk",
        }
        for listed_external in listing.data["results"]:
            assert listed_external["license_spdx"] is None
            assert listed_external["license_notice"] == ""

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "https://example.com/environments/foo",
            "http://github.com/org/repo",
            "http://openreward.ai/environments/foo",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://openreward.ai.evil.com/environments/foo",
            "https://github.com.evil.com/org/repo",
            "https://127.0.0.1/org/repo",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/org/repo",
            "https://user:pass@github.com/org/repo",
            "https://github.com@evil.com/org/repo",
            "https://github.com:8443/org/repo",
            "https://github.com/",
            "https://github.com/only-owner",
            "https://openreward.ai/",
            "https://github.com/org/repo/../../etc/passwd",
            "https://github.com/org/repo with spaces",
            "https://github.com/org\\repo/foo",
            # Reserved GitHub owners and OpenReward non-environment site pages
            "https://github.com/login/oauth",
            "https://github.com/settings/tokens",
            "https://github.com/orgs/example-org",
            "https://openreward.ai/login",
            "https://openreward.ai/pricing",
            "https://openreward.ai/docs/getting-started",
        ],
    )
    def test_rejects_unsafe_reserved_and_unsupported_urls(
        self, organization, workspace, bad_url
    ):
        client = _member_client(organization, workspace)

        response = client.post(OPEN_ENVS_URL, {"url": bad_url}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, (
            bad_url,
            response.data,
        )
        assert response.data.get("message")
        assert "\n" not in response.data["message"]
        assert HarnessCatalogueExternalEntry.no_workspace_objects.count() == 0

    def test_enforces_per_workspace_external_link_cap(
        self, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(harness_catalogue, "MAX_EXTERNAL_ENTRIES_PER_WORKSPACE", 2)
        client = _member_client(organization, workspace)

        r1 = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/env-1"},
            format="json",
        )
        r2 = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/env-2"},
            format="json",
        )
        assert r1.status_code == status.HTTP_201_CREATED
        assert r2.status_code == status.HTTP_201_CREATED

        # Re-submitting an existing link still deduplicates cleanly at the cap
        dup = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/env-1"},
            format="json",
        )
        assert dup.status_code == status.HTTP_200_OK
        assert dup.data["created"] is False

        # A third distinct link is refused with 400
        r3 = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/env-3"},
            format="json",
        )
        assert r3.status_code == status.HTTP_400_BAD_REQUEST
        assert r3.data["error"] == "external_entry_limit_reached"

    def test_rejects_unknown_fields(self, organization, workspace):
        client = _member_client(organization, workspace)

        response = client.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/env", "extra": "nope"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_external_entries_are_isolated_by_org_and_workspace(
        self, organization, workspace
    ):
        other_ws = Workspace.objects.create(
            organization=organization,
            name="Secondary Workspace",
            is_default=False,
            created_by=workspace.created_by,
        )
        other_org = Organization.objects.create(name="Other Organization")
        other_org_ws = Workspace.objects.create(
            organization=other_org,
            name="Other Default",
            is_default=True,
            created_by=workspace.created_by,
        )

        client_ws1 = _member_client(organization, workspace)
        client_ws2 = _member_client(organization, other_ws)
        client_org2 = _member_client(other_org, other_org_ws)

        created = client_ws1.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/private-link"},
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED

        ws1_keys = {
            item["entry_key"] for item in client_ws1.get(CATALOGUE_URL).data["results"]
        }
        ws2_keys = {
            item["entry_key"] for item in client_ws2.get(CATALOGUE_URL).data["results"]
        }
        org2_keys = {
            item["entry_key"] for item in client_org2.get(CATALOGUE_URL).data["results"]
        }

        assert "ext:github/example-org/private-link" in ws1_keys
        assert "ext:github/example-org/private-link" not in ws2_keys
        assert "ext:github/example-org/private-link" not in org2_keys


@pytest.mark.django_db
class TestCatalogueInterest:
    def test_interest_is_idempotent_per_user_and_scoped_by_org_for_releases_and_links(
        self, organization, workspace
    ):
        other_org = Organization.objects.create(name="Second Org")
        other_ws = Workspace.objects.create(
            organization=other_org,
            name="Default",
            is_default=True,
            created_by=workspace.created_by,
        )
        _seed_catalogue_releases()

        user1 = _member_client(organization, workspace)
        user2 = _member_client(organization, workspace)
        user3 = _member_client(organization, workspace)
        other_org_user = _member_client(other_org, other_ws)

        release_key = "public_benchmark:terminal_bench"

        first = user1.post(INTEREST_URL, {"entry_key": release_key}, format="json")
        assert first.status_code == status.HTTP_200_OK, first.data
        assert HarnessCatalogueInterestResponseSerializer(data=first.data).is_valid()
        assert first.data == {
            "entry_key": release_key,
            "requested": True,
            "interest_count": 1,
        }

        # Second call by same user is idempotent
        repeat = user1.post(INTEREST_URL, {"entry_key": release_key}, format="json")
        assert repeat.status_code == status.HTTP_200_OK
        assert repeat.data["interest_count"] == 1
        assert (
            HarnessCatalogueInterest.no_workspace_objects.filter(
                organization=organization, entry_key=release_key
            ).count()
            == 1
        )

        # Second user in same org increments count to 2
        second = user2.post(INTEREST_URL, {"entry_key": release_key}, format="json")
        assert second.status_code == status.HTTP_200_OK
        assert second.data["interest_count"] == 2

        # Another org has its own isolated count
        other = other_org_user.post(
            INTEREST_URL, {"entry_key": release_key}, format="json"
        )
        assert other.status_code == status.HTTP_200_OK
        assert other.data["interest_count"] == 1

        # External link interest works cleanly too
        added = user1.post(
            OPEN_ENVS_URL,
            {"url": "https://openreward.ai/environments/claims-intake"},
            format="json",
        )
        assert added.status_code == status.HTTP_201_CREATED
        ext_key = added.data["entry"]["entry_key"]
        ext_interest = user1.post(INTEREST_URL, {"entry_key": ext_key}, format="json")
        assert ext_interest.status_code == status.HTTP_200_OK
        assert ext_interest.data == {
            "entry_key": ext_key,
            "requested": True,
            "interest_count": 1,
        }

        # GET catalogue reflects user_requested per caller and org-scoped counts
        u1_list = {
            item["entry_key"]: item for item in user1.get(CATALOGUE_URL).data["results"]
        }
        u3_list = {
            item["entry_key"]: item for item in user3.get(CATALOGUE_URL).data["results"]
        }
        assert u1_list[release_key]["interest_count"] == 2
        assert u1_list[release_key]["user_requested"] is True
        assert u3_list[release_key]["interest_count"] == 2
        assert u3_list[release_key]["user_requested"] is False
        assert u1_list[ext_key]["interest_count"] == 1
        assert u1_list[ext_key]["user_requested"] is True

    def test_unknown_and_cross_org_entry_keys_return_404(self, organization, workspace):
        other_org = Organization.objects.create(name="Org B")
        other_ws = Workspace.objects.create(
            organization=other_org,
            name="Default",
            is_default=True,
            created_by=workspace.created_by,
        )
        org_a = _member_client(organization, workspace)
        org_b = _member_client(other_org, other_ws)

        missing = org_a.post(
            INTEREST_URL, {"entry_key": "open:does-not-exist"}, format="json"
        )
        assert missing.status_code == status.HTTP_404_NOT_FOUND

        # Org A adds an external link; Org B cannot register interest on it
        added = org_a.post(
            OPEN_ENVS_URL,
            {"url": "https://github.com/example-org/org-a-only"},
            format="json",
        )
        assert added.status_code == status.HTTP_201_CREATED
        cross_org = org_b.post(
            INTEREST_URL,
            {"entry_key": added.data["entry"]["entry_key"]},
            format="json",
        )
        assert cross_org.status_code == status.HTTP_404_NOT_FOUND


class TestCatalogueQueryMatching:
    """Verify `_matches_query` searches user-visible fields without matching internal keys."""

    def test_ignores_internal_entry_key_and_digest_release_version(self):
        private_release = {
            "entry_key": "release:sha256:deadbeefcafebabe0123456789abcdef",
            "name": "Clinic Front Desk",
            "tagline": "Appointment scheduling",
            "description": "Books visits and checks insurance.",
            "source_host": "Future AGI",
            "source_label": "Future AGI",
            "category_label": "Healthcare",
            "task_type_label": "Scheduling",
            "agent_type_label": "Voice",
            "release_version": "deadbeefcafe",
        }
        external_entry = {
            "entry_key": "ext:github/acme/my-sim",
            "name": "My Sim",
            "tagline": "",
            "description": "",
            "source_host": "GitHub",
            "source_label": "Open environments",
            "category_label": None,
            "task_type_label": None,
            "agent_type_label": None,
            "release_version": None,
        }

        assert harness_catalogue._matches_query(private_release, "clinic") is True
        assert harness_catalogue._matches_query(private_release, "healthcare") is True
        assert harness_catalogue._matches_query(private_release, "release") is False
        assert harness_catalogue._matches_query(private_release, "sha256") is False
        assert harness_catalogue._matches_query(private_release, "deadbeef") is False

        assert harness_catalogue._matches_query(external_entry, "my sim") is True
        assert harness_catalogue._matches_query(external_entry, "github") is True
        assert harness_catalogue._matches_query(external_entry, "ext") is False


SQL_WRITE_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP)\b",
    re.IGNORECASE,
)

# Pinned pre-deletion parity table for the nine Future AGI ready environments.
EXPECTED_READY_PARITY: dict[str, dict[str, str]] = {
    "banking": {
        "hub_name": "banking",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "transactions_billing",
        "task_type_label": "Transactions & billing",
        "category": "banking",
        "category_label": "Banking",
    },
    "clinic_scheduling": {
        "hub_name": "clinic-scheduling",
        "agent_type": "voice",
        "agent_type_label": "Voice",
        "task_type": "scheduling",
        "task_type_label": "Scheduling",
        "category": "healthcare",
        "category_label": "Healthcare",
    },
    "hr": {
        "hub_name": "hr-operations",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "hr_it_ops",
        "task_type_label": "HR & IT operations",
        "category": "hr",
        "category_label": "HR",
    },
    "internal_it": {
        "hub_name": "internal-it",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "hr_it_ops",
        "task_type_label": "HR & IT operations",
        "category": "it_ops",
        "category_label": "IT operations",
    },
    "internal_knowledge": {
        "hub_name": "internal-knowledge",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "knowledge_search",
        "task_type_label": "Knowledge search",
        "category": "knowledge",
        "category_label": "Knowledge",
    },
    "retail": {
        "hub_name": "retail",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "customer_support",
        "task_type_label": "Customer support",
        "category": "retail",
        "category_label": "Retail",
    },
    "saas_subscriptions": {
        "hub_name": "saas-subscriptions",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "transactions_billing",
        "task_type_label": "Transactions & billing",
        "category": "saas",
        "category_label": "SaaS",
    },
    "sales_intake": {
        "hub_name": "sales-intake",
        "agent_type": "chat",
        "agent_type_label": "Chat",
        "task_type": "sales_crm",
        "task_type_label": "Sales & CRM",
        "category": "sales",
        "category_label": "Sales",
    },
    "service_scheduling": {
        "hub_name": "service-scheduling",
        "agent_type": "voice",
        "agent_type_label": "Voice",
        "task_type": "scheduling",
        "task_type_label": "Scheduling",
        "category": "general",
        "category_label": "General",
    },
}


def _forbid_official_manifest_read(*_args, **_kwargs):
    raise AssertionError("harness_catalogue must not read env_hub_official.json")


def _assert_hub_queries_only_read_published_public_versions(
    captured_queries: list[dict[str, str]],
    *,
    expected_hub_query_count: int = 1,
) -> None:
    hub_queries: list[str] = []
    for query in captured_queries:
        sql = query["sql"]
        sql_lower = sql.lower()
        assert not SQL_WRITE_PATTERN.search(sql), (
            f"list_catalogue executed write SQL: {sql}"
        )
        if "simulate_env_hub_version" in sql_lower:
            hub_queries.append(sql)
            assert "preview" not in sql_lower, (
                f"Hub query selected deferred preview column: {sql}"
            )
            assert "certification_report" not in sql_lower, (
                f"Hub query selected deferred certification_report column: {sql}"
            )
            assert '"published_at" is not null' in sql_lower, (
                f"Hub query did not require published_at IS NOT NULL: {sql}"
            )
            assert '"published_at" is null' not in sql_lower, (
                f"Hub query unexpectedly read unpublished rows: {sql}"
            )
            assert "'public'" in sql_lower, (
                f"Hub query did not filter PUBLIC visibility: {sql}"
            )
            assert "'listed'" in sql_lower, (
                f"Hub query did not filter LISTED status: {sql}"
            )
    assert len(hub_queries) == expected_hub_query_count


@pytest.mark.django_db
class TestCatalogueHubMetadataAndParity:
    def test_known_ready_metadata_constant_is_deleted(self):
        assert not hasattr(harness_catalogue, "KNOWN_READY_METADATA")
        assert not hasattr(harness_catalogue, "load_official_manifest")
        assert not hasattr(harness_catalogue, "_official_catalogue_by_hub_name")

    def test_harness_catalogue_reads_hub_strictly_through_public_versions(self):
        source = Path(harness_catalogue.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)

        direct_hub_model_attrs = [
            f"{node.value.id}.{node.attr}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in {"EnvHubVersion", "EnvHubEntry"}
        ]
        assert direct_hub_model_attrs == []

        calls_public_versions = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "public_versions"
            for node in ast.walk(tree)
        )
        assert calls_public_versions is True
        assert not hasattr(harness_catalogue, "Publisher")
        assert not hasattr(harness_catalogue, "EnvHubEntryStatus")
        assert not hasattr(harness_catalogue, "EnvHubVisibility")

    def test_nine_ready_entries_parity_matches_pre_deletion_contract(
        self, organization, workspace, tmp_path, monkeypatch
    ):
        client = _member_client(organization, workspace)
        confirmed_manifest = _write_confirmed_ready_manifest(tmp_path)

        created_releases: dict[str, HarnessEnvironmentRelease] = {}
        for index, release_name in enumerate(EXPECTED_READY_PARITY, start=1):
            environment, _ = _create_release(
                release_name,
                scenario_count=10 + index,
                version="1.0.0",
                include_catalogue=False,
            )
            created_releases[release_name] = environment

        seed_result = seed_official(manifest_path=confirmed_manifest)
        assert len(seed_result.published) == 9
        assert set(seed_result.published) == {
            expected["hub_name"] for expected in EXPECTED_READY_PARITY.values()
        }

        monkeypatch.setattr(
            env_hub_publishing,
            "load_official_manifest",
            _forbid_official_manifest_read,
        )

        published_by_name = {
            version.entry.name: version
            for version in public_versions().filter(
                entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE
            )
        }
        assert len(published_by_name) == 9
        for release_name, expected in EXPECTED_READY_PARITY.items():
            hub_row = published_by_name[expected["hub_name"]]
            assert official_hub_name(release_name) == expected["hub_name"]
            assert hub_row.license_spdx == "Apache-2.0"
            assert hub_row.environment_release_id == created_releases[release_name].id

        with CaptureQueriesContext(connection) as service_capture:
            service_payload = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )
        _assert_hub_queries_only_read_published_public_versions(
            service_capture.captured_queries, expected_hub_query_count=1
        )
        api_response = client.get(CATALOGUE_URL)
        assert api_response.status_code == status.HTTP_200_OK, api_response.data
        serializer = HarnessCatalogueListResponseSerializer(data=api_response.data)
        assert serializer.is_valid(), serializer.errors

        assert service_payload["total"] == 9
        assert api_response.data["total"] == 9
        assert api_response.data["filtered_total"] == 9

        for payload in (service_payload, api_response.data):
            by_key = {item["entry_key"]: item for item in payload["results"]}
            assert set(by_key) == {
                f"futureagi:{release_name}" for release_name in EXPECTED_READY_PARITY
            }
            for release_name, expected in EXPECTED_READY_PARITY.items():
                entry = by_key[f"futureagi:{release_name}"]
                hub_row = published_by_name[expected["hub_name"]]
                assert entry["id"] == str(created_releases[release_name].id)
                assert entry["source_kind"] == "futureagi"
                assert entry["source_label"] == "Future AGI"
                assert entry["source_host"] == "Future AGI"
                assert entry["agent_type"] == expected["agent_type"]
                assert entry["agent_type_label"] == expected["agent_type_label"]
                assert entry["task_type"] == expected["task_type"]
                assert entry["task_type_label"] == expected["task_type_label"]
                assert entry["category"] == expected["category"]
                assert entry["category_label"] == expected["category_label"]
                assert entry["license_spdx"] == "Apache-2.0"
                assert entry["license_notice"] == hub_row.license_notice
                assert entry["license_notice"] != ""
                assert entry["support_status"] == "ready_to_run"
                assert entry["can_run"] is True
                assert entry["release_status"] == "locked"
                assert entry["system"] is True

        facets = {
            facet_key: {opt["value"]: opt["count"] for opt in options}
            for facet_key, options in api_response.data["facets"].items()
        }
        assert facets["agent_type"] == {"voice": 2, "chat": 7}
        assert facets["task_type"] == {
            "customer_support": 1,
            "scheduling": 2,
            "transactions_billing": 2,
            "knowledge_search": 1,
            "hr_it_ops": 2,
            "sales_crm": 1,
        }
        assert facets["category"] == {
            "banking": 1,
            "healthcare": 1,
            "retail": 1,
            "hr": 1,
            "it_ops": 1,
            "sales": 1,
            "saas": 1,
            "knowledge": 1,
            "general": 1,
        }

        voice_resp = client.get(CATALOGUE_URL, {"agent_type": "voice"})
        assert {item["entry_key"] for item in voice_resp.data["results"]} == {
            "futureagi:clinic_scheduling",
            "futureagi:service_scheduling",
        }
        hr_it_resp = client.get(CATALOGUE_URL, {"task_type": "hr_it_ops"})
        assert {item["entry_key"] for item in hr_it_resp.data["results"]} == {
            "futureagi:hr",
            "futureagi:internal_it",
        }
        retail_resp = client.get(CATALOGUE_URL, {"category": "retail"})
        assert [item["entry_key"] for item in retail_resp.data["results"]] == [
            "futureagi:retail"
        ]

    def test_unpublished_official_seeded_rows_are_strictly_excluded_from_catalogue(
        self, organization, workspace, monkeypatch
    ):
        client = _member_client(organization, workspace)
        created_releases: dict[str, HarnessEnvironmentRelease] = {}

        for index, release_name in enumerate(EXPECTED_READY_PARITY, start=1):
            environment, _ = _create_release(
                release_name,
                scenario_count=10 + index,
                version="1.0.0",
                include_catalogue=False,
            )
            created_releases[release_name] = environment

        seed_result = seed_official()
        assert seed_result.published == []
        assert public_versions().count() == 0
        assert (
            EnvHubVersion.no_workspace_objects.filter(
                published_at__isnull=True,
                entry__publisher__handle=OFFICIAL_PUBLISHER_HANDLE,
                entry__name__in=[
                    expected["hub_name"]
                    for expected in EXPECTED_READY_PARITY.values()
                ],
            ).count()
            == 9
        )

        monkeypatch.setattr(
            env_hub_publishing,
            "load_official_manifest",
            _forbid_official_manifest_read,
        )

        with CaptureQueriesContext(connection) as nine_capture:
            service_payload = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )

        _assert_hub_queries_only_read_published_public_versions(
            nine_capture.captured_queries, expected_hub_query_count=1
        )

        api_response = client.get(CATALOGUE_URL)
        assert api_response.status_code == status.HTTP_200_OK, api_response.data
        serializer = HarnessCatalogueListResponseSerializer(data=api_response.data)
        assert serializer.is_valid(), serializer.errors

        assert service_payload["total"] == 9
        assert api_response.data["total"] == 9
        assert api_response.data["filtered_total"] == 9

        for payload in (service_payload, api_response.data):
            by_key = {item["entry_key"]: item for item in payload["results"]}
            assert set(by_key) == {
                f"futureagi:{release_name}" for release_name in EXPECTED_READY_PARITY
            }
            for release_name in EXPECTED_READY_PARITY:
                entry = by_key[f"futureagi:{release_name}"]
                assert entry["id"] == str(created_releases[release_name].id)
                assert entry["agent_type"] == "chat"
                assert entry["task_type"] is None
                assert entry["category"] == "general"
                assert entry["license_spdx"] is None
                assert entry["license_notice"] == ""
                assert entry["support_status"] == "ready_to_run"
                assert entry["can_run"] is True
                assert entry["system"] is True

    def test_published_official_version_strictly_wins_over_higher_semver_unpublished_official(
        self, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(
            env_hub_publishing,
            "load_official_manifest",
            _forbid_official_manifest_read,
        )
        official_pub = ensure_official_publisher()

        banking_env, banking_suite = _create_release(
            "banking", scenario_count=6, include_catalogue=False
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="banking",
            domain="banking",
            modalities=["text", "tools"],
            environment_release=banking_env,
            suite_release=banking_suite,
            version="1.0.0",
            published=True,
            license_spdx="Apache-2.0",
            license_notice="Published banking Apache-2.0 notice.",
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="banking",
            domain="healthcare",
            modalities=["audio", "text"],
            environment_release=banking_env,
            suite_release=banking_suite,
            version="2.0.0",
            published=False,
            license_spdx="MIT",
            license_notice="UNPUBLISHED_BANKING_NOTICE",
        )

        harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )
        with CaptureQueriesContext(connection) as published_only_capture:
            published_only = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )
        _assert_hub_queries_only_read_published_public_versions(
            published_only_capture.captured_queries, expected_hub_query_count=1
        )
        banking_item = published_only["results"][0]
        assert banking_item["agent_type"] == "chat"
        assert banking_item["task_type"] == "transactions_billing"
        assert banking_item["category"] == "banking"
        assert banking_item["license_spdx"] == "Apache-2.0"
        assert banking_item["license_notice"] == "Published banking Apache-2.0 notice."

        retail_env, retail_suite = _create_release(
            "retail", scenario_count=6, include_catalogue=False
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="retail",
            domain="retail",
            modalities=["text", "tools"],
            environment_release=None,
            suite_release=None,
            environment_digest="",
            version="1.0.0",
            published=True,
            license_spdx="Apache-2.0",
            license_notice="Published retail Apache-2.0 notice.",
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="retail",
            domain="healthcare",
            modalities=["audio", "text"],
            environment_release=retail_env,
            suite_release=retail_suite,
            version="2.0.0",
            published=False,
            license_spdx="MIT",
            license_notice="UNPUBLISHED_RETAIL_NOTICE",
        )

        clinic_env, clinic_suite = _create_release(
            "clinic_scheduling", scenario_count=6, include_catalogue=False
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="clinic-scheduling",
            domain="healthcare",
            modalities=["audio", "text", "tools"],
            environment_release=clinic_env,
            suite_release=clinic_suite,
            version="1.0.0",
            published=False,
            license_spdx="Apache-2.0",
            license_notice="UNPUBLISHED_CLINIC_NOTICE",
        )

        with CaptureQueriesContext(connection) as mixed_capture:
            mixed_payload = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )
        _assert_hub_queries_only_read_published_public_versions(
            mixed_capture.captured_queries, expected_hub_query_count=1
        )
        by_key = {item["entry_key"]: item for item in mixed_payload["results"]}

        assert by_key["futureagi:banking"]["agent_type"] == "chat"
        assert by_key["futureagi:banking"]["task_type"] == "transactions_billing"
        assert by_key["futureagi:banking"]["category"] == "banking"
        assert by_key["futureagi:banking"]["license_spdx"] == "Apache-2.0"
        assert (
            by_key["futureagi:banking"]["license_notice"]
            == "Published banking Apache-2.0 notice."
        )

        assert by_key["futureagi:retail"]["agent_type"] == "chat"
        assert by_key["futureagi:retail"]["task_type"] == "customer_support"
        assert by_key["futureagi:retail"]["category"] == "retail"
        assert by_key["futureagi:retail"]["license_spdx"] == "Apache-2.0"
        assert (
            by_key["futureagi:retail"]["license_notice"]
            == "Published retail Apache-2.0 notice."
        )

        assert by_key["futureagi:clinic_scheduling"]["agent_type"] == "chat"
        assert by_key["futureagi:clinic_scheduling"]["task_type"] is None
        assert by_key["futureagi:clinic_scheduling"]["category"] == "general"
        assert by_key["futureagi:clinic_scheduling"]["license_spdx"] is None
        assert by_key["futureagi:clinic_scheduling"]["license_notice"] == ""

    def test_serialize_release_entry_reads_live_hub_row_and_has_no_static_fallback(
        self, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(
            env_hub_publishing,
            "load_official_manifest",
            _forbid_official_manifest_read,
        )
        retail_env, retail_suite = _create_release(
            "retail", scenario_count=6, include_catalogue=False
        )

        without_hub = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )
        entry_without_hub = without_hub["results"][0]
        assert entry_without_hub["entry_key"] == "futureagi:retail"
        assert entry_without_hub["agent_type"] == "chat"
        assert entry_without_hub["task_type"] is None
        assert entry_without_hub["category"] == "general"
        assert entry_without_hub["license_spdx"] is None
        assert entry_without_hub["license_notice"] == ""

        hub_version = _create_hub_version(
            publisher=ensure_official_publisher(),
            entry_name="retail",
            domain="healthcare",
            modalities=["audio", "text", "tools"],
            environment_release=retail_env,
            suite_release=retail_suite,
        )
        with_hub = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )
        entry_with_hub = with_hub["results"][0]
        assert entry_with_hub["agent_type"] == "voice"
        assert entry_with_hub["task_type"] == "scheduling"
        assert entry_with_hub["category"] == "healthcare"
        assert entry_with_hub["license_spdx"] == "Apache-2.0"
        assert (
            entry_with_hub["license_notice"]
            == "Copyright Future AGI. Licensed under Apache-2.0."
        )

        hub_version.domain = "sales"
        hub_version.modalities = ["text", "coding"]
        hub_version.license_spdx = "MIT"
        hub_version.license_notice = "Copyright Retail Example. Licensed under MIT."
        hub_version.save(
            update_fields=[
                "domain",
                "modalities",
                "license_spdx",
                "license_notice",
                "updated_at",
            ]
        )

        sales_coding = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )["results"][0]
        assert sales_coding["agent_type"] == "coding"
        assert sales_coding["task_type"] == "sales_crm"
        assert sales_coding["category"] == "sales"
        assert sales_coding["license_spdx"] == "MIT"
        assert (
            sales_coding["license_notice"]
            == "Copyright Retail Example. Licensed under MIT."
        )

        hub_version.license_notice = ""
        hub_version.save(update_fields=["license_notice", "updated_at"])
        empty_notice = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )["results"][0]
        assert empty_notice["license_spdx"] == "MIT"
        assert empty_notice["license_notice"] == ""

        hub_version.domain = "travel"
        hub_version.save(update_fields=["domain", "updated_at"])

        travel_coding = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )["results"][0]
        assert travel_coding["agent_type"] == "coding"
        assert travel_coding["task_type"] == "coding_terminal"
        assert travel_coding["category"] == "travel"

        hub_version.modalities = ["text", "tools"]
        hub_version.save(update_fields=["modalities", "updated_at"])
        hub_version.entry.title = "Travel Appointment Desk"
        hub_version.entry.save(update_fields=["title", "updated_at"])

        travel_scheduling = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )["results"][0]
        assert travel_scheduling["agent_type"] == "chat"
        assert travel_scheduling["task_type"] == "scheduling"
        assert travel_scheduling["category"] == "travel"

        hub_version.entry.title = "Travel Desk"
        hub_version.entry.save(update_fields=["title", "updated_at"])

        travel_plain = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )["results"][0]
        assert travel_plain["agent_type"] == "chat"
        assert travel_plain["task_type"] is None
        assert travel_plain["category"] == "travel"

    def test_community_published_hub_version_drives_catalogue_metadata(
        self, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(
            env_hub_publishing,
            "load_official_manifest",
            _forbid_official_manifest_read,
        )
        community_publisher = Publisher.objects.create(
            handle="acme-labs",
            kind=Publisher.Kind.ORGANIZATION,
            owner_org=organization,
            display_name="Acme Labs",
            tier=Publisher.Tier.COMMUNITY,
        )

        claims_env, claims_suite = _create_release(
            "acme_claims",
            organization=organization,
            scenario_count=5,
            include_catalogue=False,
        )
        _create_hub_version(
            publisher=community_publisher,
            entry_name="acme-claims",
            domain="insurance",
            modalities=["audio", "text"],
            title="Claims Triage",
            summary="Auto policy claims intake",
            environment_release=claims_env,
            suite_release=claims_suite,
            license_spdx="MIT",
            license_notice="Copyright Acme Labs. Licensed under MIT.",
        )

        freight_env, freight_suite = _create_release(
            "acme_freight",
            organization=organization,
            scenario_count=5,
            include_catalogue=False,
        )
        _create_hub_version(
            publisher=community_publisher,
            entry_name="acme-freight",
            domain="logistics",
            modalities=["text", "tools"],
            title="Freight Desk",
            summary="Warehouse shipment dispatch",
            environment_release=freight_env,
            suite_release=freight_suite,
            license_spdx="BSD-3-Clause",
            license_notice="",
        )

        legal_env, legal_suite = _create_release(
            "acme_legal_consult",
            organization=organization,
            scenario_count=5,
            include_catalogue=False,
        )
        _create_hub_version(
            publisher=community_publisher,
            entry_name="acme-legal-consult",
            domain="legal",
            modalities=["text", "tools"],
            title="Client Desk",
            summary="Manage consultation scheduling requests",
            environment_release=legal_env,
            suite_release=legal_suite,
        )

        software_env, software_suite = _create_release(
            "acme_repo_helper",
            organization=organization,
            scenario_count=5,
            include_catalogue=False,
        )
        _create_hub_version(
            publisher=community_publisher,
            entry_name="acme-repo-helper",
            domain="software",
            modalities=["text", "tools"],
            title="Repo Helper",
            summary="Triage issues",
            environment_release=software_env,
            suite_release=software_suite,
        )

        edu_env, edu_suite = _create_release(
            "acme_study_guide",
            organization=organization,
            scenario_count=5,
            task_type="knowledge_search",
            include_catalogue=True,
        )
        _create_hub_version(
            publisher=community_publisher,
            entry_name="acme-study-guide",
            domain="education",
            modalities=["text", "tools"],
            title="Study Guide",
            summary="Review course material",
            environment_release=edu_env,
            suite_release=edu_suite,
        )

        payload = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )
        by_id = {item["id"]: item for item in payload["results"]}

        claims_item = by_id[str(claims_env.id)]
        assert claims_item["agent_type"] == "voice"
        assert claims_item["task_type"] == "claims_intake"
        assert claims_item["category"] == "insurance"
        assert claims_item["license_spdx"] == "MIT"
        assert claims_item["license_notice"] == "Copyright Acme Labs. Licensed under MIT."

        freight_item = by_id[str(freight_env.id)]
        assert freight_item["agent_type"] == "chat"
        assert freight_item["task_type"] == "operations_logistics"
        assert freight_item["category"] == "logistics"
        assert freight_item["license_spdx"] == "BSD-3-Clause"
        assert freight_item["license_notice"] == ""

        legal_item = by_id[str(legal_env.id)]
        assert legal_item["agent_type"] == "chat"
        assert legal_item["task_type"] == "scheduling"
        assert legal_item["category"] == "legal"

        software_item = by_id[str(software_env.id)]
        assert software_item["agent_type"] == "chat"
        assert software_item["task_type"] == "coding_terminal"
        assert software_item["category"] == "software"

        edu_item = by_id[str(edu_env.id)]
        assert edu_item["agent_type"] == "chat"
        assert edu_item["task_type"] == "knowledge_search"
        assert edu_item["category"] == "education"

    def test_hub_lookup_respects_public_versions_and_blocks_community_hijack(
        self, organization, workspace
    ):
        official_pub = ensure_official_publisher()
        other_org = Organization.objects.create(name="Private Hub Org")
        suspended_pub = Publisher.objects.create(
            handle="suspended-pub",
            kind=Publisher.Kind.ORGANIZATION,
            owner_org=other_org,
            display_name="Suspended",
            tier=Publisher.Tier.COMMUNITY,
            suspended_at=timezone.now(),
        )
        erased_pub = Publisher.objects.create(
            handle="erased-pub",
            kind=Publisher.Kind.ORGANIZATION,
            owner_org=None,
            owner_user=None,
            display_name="Erased",
            tier=Publisher.Tier.COMMUNITY,
            erased_at=timezone.now(),
        )
        community_pub = Publisher.objects.create(
            handle="community-forker",
            kind=Publisher.Kind.ORGANIZATION,
            owner_org=other_org,
            display_name="Community Forker",
            tier=Publisher.Tier.COMMUNITY,
        )

        # Unpublished community rows must stay strictly excluded for both system and org releases.
        unpublished_community_sys_env, unpublished_community_sys_suite = _create_release(
            "banking", scenario_count=5, include_catalogue=False
        )
        _create_hub_version(
            publisher=community_pub,
            entry_name="community-banking",
            domain="healthcare",
            modalities=["audio"],
            environment_release=unpublished_community_sys_env,
            suite_release=unpublished_community_sys_suite,
            published=False,
        )
        unpublished_community_org_env, unpublished_community_org_suite = _create_release(
            "org_unpublished_community",
            organization=organization,
            scenario_count=5,
            include_catalogue=False,
        )
        _create_hub_version(
            publisher=community_pub,
            entry_name="org-unpublished-community",
            domain="healthcare",
            modalities=["audio"],
            environment_release=unpublished_community_org_env,
            suite_release=unpublished_community_org_suite,
            published=False,
        )

        # Yanked, removed, quarantined, unlisted, suspended, erased, and private
        # official/community rows must all be excluded.
        yanked_env, yanked_suite = _create_release(
            "clinic_scheduling", scenario_count=5, include_catalogue=False
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="clinic-scheduling",
            domain="healthcare",
            modalities=["audio"],
            environment_release=yanked_env,
            suite_release=yanked_suite,
            version="1.0.0",
            published=True,
            yanked=True,
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="clinic-scheduling",
            domain="healthcare",
            modalities=["audio"],
            environment_release=yanked_env,
            suite_release=yanked_suite,
            version="2.0.0",
            published=False,
            yanked=True,
        )

        official_excluded_cases = [
            (
                "hr",
                "hr-operations",
                {"entry_status": EnvHubEntryStatus.REMOVED, "published": True},
            ),
            (
                "internal_it",
                "internal-it",
                {"entry_status": EnvHubEntryStatus.QUARANTINED, "published": True},
            ),
            (
                "internal_knowledge",
                "internal-knowledge",
                {"entry_status": EnvHubEntryStatus.UNLISTED, "published": True},
            ),
            (
                "private_official_env",
                "private-official-env",
                {
                    "visibility": EnvHubVisibility.PRIVATE,
                    "owner_org": other_org,
                    "published": True,
                },
            ),
        ]
        for release_name, hub_name, flags in official_excluded_cases:
            env, suite = _create_release(
                release_name, scenario_count=5, include_catalogue=False
            )
            _create_hub_version(
                publisher=official_pub,
                entry_name=hub_name,
                domain="healthcare",
                modalities=["audio"],
                environment_release=env,
                suite_release=suite,
                **flags,
            )

        suspended_env, suspended_suite = _create_release(
            "sales_intake", scenario_count=5, include_catalogue=False
        )
        _create_hub_version(
            publisher=suspended_pub,
            entry_name="sales-intake",
            domain="sales",
            modalities=["audio"],
            environment_release=suspended_env,
            suite_release=suspended_suite,
        )

        erased_env, erased_suite = _create_release(
            "erased_publisher_env", scenario_count=5, include_catalogue=False
        )
        _create_hub_version(
            publisher=erased_pub,
            entry_name="erased-publisher-env",
            domain="sales",
            modalities=["audio"],
            environment_release=erased_env,
            suite_release=erased_suite,
        )

        private_env, private_suite = _create_release(
            "saas_subscriptions", scenario_count=5, include_catalogue=False
        )
        _create_hub_version(
            publisher=community_pub,
            entry_name="private-saas",
            domain="saas",
            modalities=["audio"],
            environment_release=private_env,
            suite_release=private_suite,
            visibility=EnvHubVisibility.PRIVATE,
            owner_org=other_org,
        )

        # Official retail release + higher-semver community fork sharing the same digest:
        # official metadata must win for the system release.
        retail_env, _ = _create_release(
            "retail", scenario_count=6, include_catalogue=False
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="retail",
            domain="retail",
            modalities=["text", "tools"],
            environment_release=None,
            suite_release=None,
            environment_digest=retail_env.digest,
            version="1.0.0",
        )
        _create_hub_version(
            publisher=community_pub,
            entry_name="retail-fork",
            domain="travel",
            modalities=["audio"],
            environment_release=None,
            suite_release=None,
            environment_digest=retail_env.digest,
            version="2.0.0",
        )

        # Unpublished official row must also be strictly excluded from catalogue reads.
        service_sys_env, service_sys_suite = _create_release(
            "service_scheduling", scenario_count=6, include_catalogue=False
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="service-scheduling",
            domain="general",
            modalities=["audio", "text", "tools"],
            environment_release=service_sys_env,
            suite_release=service_sys_suite,
            published=False,
        )

        # Org-owned releases must never inherit published or unpublished official metadata
        # by name or by digest.
        org_retail_env, _ = _create_release(
            "retail",
            organization=organization,
            scenario_count=4,
            include_catalogue=False,
        )
        org_service_env, _ = _create_release(
            "service_scheduling",
            organization=organization,
            scenario_count=4,
            include_catalogue=False,
        )
        org_digest_env, _ = _create_release(
            "org_digest_clone",
            organization=organization,
            scenario_count=4,
            include_catalogue=False,
        )
        _create_hub_version(
            publisher=official_pub,
            entry_name="org-digest-clone",
            domain="healthcare",
            modalities=["audio", "text"],
            environment_release=None,
            suite_release=None,
            environment_digest=org_digest_env.digest,
            published=False,
        )

        payload = harness_catalogue.list_catalogue(
            organization, workspace, workspace.created_by
        )
        by_key = {item["entry_key"]: item for item in payload["results"]}
        by_id = {item["id"]: item for item in payload["results"]}

        for non_public_name in (
            "banking",
            "clinic_scheduling",
            "hr",
            "internal_it",
            "internal_knowledge",
            "private_official_env",
            "sales_intake",
            "erased_publisher_env",
            "saas_subscriptions",
            "service_scheduling",
        ):
            item = by_key[f"futureagi:{non_public_name}"]
            assert item["agent_type"] == "chat"
            assert item["task_type"] is None
            assert item["category"] == "general"
            assert item["license_spdx"] is None
            assert item["license_notice"] == ""

        retail_item = by_key["futureagi:retail"]
        assert retail_item["agent_type"] == "chat"
        assert retail_item["task_type"] == "customer_support"
        assert retail_item["category"] == "retail"
        assert retail_item["license_spdx"] == "Apache-2.0"
        assert (
            retail_item["license_notice"]
            == "Copyright Future AGI. Licensed under Apache-2.0."
        )

        for org_env in (
            unpublished_community_org_env,
            org_retail_env,
            org_service_env,
            org_digest_env,
        ):
            org_item = by_id[str(org_env.id)]
            assert org_item["system"] is False
            assert org_item["agent_type"] == "chat"
            assert org_item["task_type"] is None
            assert org_item["category"] == "general"
            assert org_item["license_spdx"] is None
            assert org_item["license_notice"] == ""

    def test_official_hub_visibility_requires_published_active_publisher_and_live_rows(
        self, organization, workspace
    ):
        official_pub = ensure_official_publisher()
        clinic_env, clinic_suite = _create_release(
            "clinic_scheduling", scenario_count=6, include_catalogue=False
        )
        hub_version = _create_hub_version(
            publisher=official_pub,
            entry_name="clinic-scheduling",
            domain="healthcare",
            modalities=["audio", "text", "tools"],
            environment_release=clinic_env,
            suite_release=clinic_suite,
            published=False,
        )

        def _clinic_entry():
            payload = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )
            return payload["results"][0]

        unpublished = _clinic_entry()
        assert unpublished["agent_type"] == "chat"
        assert unpublished["task_type"] is None
        assert unpublished["category"] == "general"
        assert unpublished["license_spdx"] is None
        assert unpublished["license_notice"] == ""

        hub_version.published_at = timezone.now()
        hub_version.save(update_fields=["published_at", "updated_at"])
        hub_version.entry.latest_version = hub_version
        hub_version.entry.save(update_fields=["latest_version", "updated_at"])

        published = _clinic_entry()
        assert published["agent_type"] == "voice"
        assert published["task_type"] == "scheduling"
        assert published["category"] == "healthcare"
        assert published["license_spdx"] == "Apache-2.0"
        assert (
            published["license_notice"]
            == "Copyright Future AGI. Licensed under Apache-2.0."
        )

        official_pub.suspended_at = timezone.now()
        official_pub.save(update_fields=["suspended_at", "updated_at"])
        suspended = _clinic_entry()
        assert suspended["agent_type"] == "chat"
        assert suspended["task_type"] is None
        assert suspended["category"] == "general"
        assert suspended["license_spdx"] is None
        assert suspended["license_notice"] == ""

        official_pub.suspended_at = None
        official_pub.owner_org = None
        official_pub.erased_at = timezone.now()
        official_pub.save(
            update_fields=["suspended_at", "owner_org", "erased_at", "updated_at"]
        )
        erased = _clinic_entry()
        assert erased["agent_type"] == "chat"
        assert erased["task_type"] is None
        assert erased["category"] == "general"
        assert erased["license_spdx"] is None
        assert erased["license_notice"] == ""

        official_pub.owner_org = organization
        official_pub.erased_at = None
        official_pub.save(update_fields=["owner_org", "erased_at", "updated_at"])

        hub_version.deleted = True
        hub_version.save(update_fields=["deleted", "updated_at"])
        deleted_version = _clinic_entry()
        assert deleted_version["agent_type"] == "chat"
        assert deleted_version["task_type"] is None
        assert deleted_version["category"] == "general"
        assert deleted_version["license_spdx"] is None
        assert deleted_version["license_notice"] == ""

        hub_version.deleted = False
        hub_version.save(update_fields=["deleted", "updated_at"])
        hub_version.entry.deleted = True
        hub_version.entry.save(update_fields=["deleted", "updated_at"])
        deleted_entry = _clinic_entry()
        assert deleted_entry["agent_type"] == "chat"
        assert deleted_entry["task_type"] is None
        assert deleted_entry["category"] == "general"
        assert deleted_entry["license_spdx"] is None
        assert deleted_entry["license_notice"] == ""

    def test_list_catalogue_hub_reads_avoid_n_plus_one_defer_heavy_fields_and_never_write(
        self, organization, workspace, tmp_path
    ):
        confirmed_manifest = _write_confirmed_ready_manifest(tmp_path)
        ready_names = list(EXPECTED_READY_PARITY)

        _create_release(ready_names[0], scenario_count=8, include_catalogue=False)
        seed_official(manifest_path=confirmed_manifest)

        harness_catalogue.list_catalogue(organization, workspace, workspace.created_by)

        with CaptureQueriesContext(connection) as single_capture:
            single_result = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )
        assert single_result["total"] == 1

        for release_name in ready_names[1:]:
            _create_release(release_name, scenario_count=8, include_catalogue=False)
        seed_official(manifest_path=confirmed_manifest)

        with CaptureQueriesContext(connection) as nine_capture:
            nine_result = harness_catalogue.list_catalogue(
                organization, workspace, workspace.created_by
            )
        assert nine_result["total"] == 9

        # Constant query count regardless of number of releases (zero N+1) and no fallback query.
        assert len(nine_capture.captured_queries) == len(single_capture.captured_queries)
        _assert_hub_queries_only_read_published_public_versions(
            nine_capture.captured_queries, expected_hub_query_count=1
        )
