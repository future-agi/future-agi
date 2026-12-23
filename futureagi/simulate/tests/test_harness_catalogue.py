"""Tests for the T29 unified Environment Catalogue API and service."""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentBinding,
    HarnessCatalogueExternalEntry,
    HarnessCatalogueInterest,
    HarnessCorpusSource,
    HarnessEnvironmentRelease,
    HarnessReleaseLock,
    HarnessSuiteRelease,
    RlCatalogEntry,
    RlSession,
)
from simulate.serializers.harness_release import (
    HarnessCatalogueAddLinkResponseSerializer,
    HarnessCatalogueInterestResponseSerializer,
    HarnessCatalogueListResponseSerializer,
)
from simulate.services import harness_catalogue, rl_sessions
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)

CATALOGUE_URL = "/simulate/api/harness-releases/catalogue/"
RELEASES_URL = "/simulate/api/harness-releases/"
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
    parent: HarnessEnvironmentRelease | None = None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease | None]:
    env_digest = _digest(
        f"env:{getattr(organization, 'id', 'system')}:{name}:{uuid.uuid4()}"
    )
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

    metadata: dict = {"catalogue": catalogue_meta}
    if version is not None:
        metadata["version"] = version

    with _system_release_context(organization):
        environment = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            parent=parent,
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


def _create_release_lock(
    suite: HarnessSuiteRelease,
    *,
    train: int,
    test: int,
) -> HarnessReleaseLock:
    lock_digest = _digest(f"lock:{suite.digest}:{train}:{test}:{uuid.uuid4()}")
    with _system_release_context(None):
        return HarnessReleaseLock.no_workspace_objects.create(
            suite=suite,
            digest=lock_digest,
            locked_at=timezone.now(),
            document={
                "schema_version": "futureagi.ready-release-lock.v1",
                "environment": suite.environment.digest,
                "suite": suite.digest,
                "train": train,
                "test": test,
                "scorer": {
                    "suite": suite.digest,
                    "policy_profile": {},
                },
            },
        )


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


def _seed_catalogue_releases():
    """Register real releases spanning all three sources, support states, and split metadata."""
    banking, _ = _create_release(
        "banking",
        title="Retail Banking",
        summary="Verify account ownership and process card disputes",
        channel="chat",
        scenario_count=10,
        version="2026.10.2",
    )
    # Extra custom suite must NOT be added into tasks_count (base suite is authoritative).
    _create_suite(banking, name="banking_custom", scenario_count=4, origin="custom")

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

        # Both entries show up in GET catalogue
        listing = client.get(CATALOGUE_URL, {"source": "open_environments"})
        assert listing.status_code == status.HTTP_200_OK
        keys = {item["entry_key"] for item in listing.data["results"]}
        assert keys == {
            "ext:github/example-org/sample-env",
            "ext:openreward/environments/billing-desk",
        }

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


@pytest.mark.django_db
class TestCatalogueReleaseLockSplits:
    """Verify catalogue split counts and RL access fall back to HarnessReleaseLock."""

    def test_locked_ready_release_reads_splits_from_release_lock_and_matches_releases_api(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)
        banking, suite = _create_release(
            "banking",
            title="Retail Banking",
            summary="Verify account ownership and process card disputes",
            channel="chat",
            scenario_count=100,
            version="2026.10.2",
        )
        assert suite is not None
        _create_release_lock(suite, train=70, test=30)

        catalogue_resp = client.get(CATALOGUE_URL)
        assert catalogue_resp.status_code == status.HTTP_200_OK, catalogue_resp.data
        serializer = HarnessCatalogueListResponseSerializer(data=catalogue_resp.data)
        assert serializer.is_valid(), serializer.errors

        entry = next(
            item
            for item in catalogue_resp.data["results"]
            if item["entry_key"] == "futureagi:banking"
        )
        assert entry["id"] == str(banking.id)
        assert entry["tasks_count"] == 100
        assert entry["splits"] == ["train", "test"]
        assert entry["split_counts"] == {"train": 70, "test": 30}
        assert entry["rl_access"] == "rl_ready"
        assert entry["rl_access_label"] == "RL ready"

        # Build drawer releases API and catalogue report the exact same lock split counts.
        releases_resp = client.get(RELEASES_URL)
        assert releases_resp.status_code == status.HTTP_200_OK, releases_resp.data
        drawer_release = next(
            item
            for item in releases_resp.data["results"]
            if item["id"] == str(banking.id)
        )
        drawer_lock = drawer_release["suites"][0]["lock"]
        assert entry["split_counts"] == {
            "train": drawer_lock["train"],
            "test": drawer_lock["test"],
        }

        # Split facet and split filter include locked ready environments.
        split_facet = {
            opt["value"]: opt["count"] for opt in catalogue_resp.data["facets"]["split"]
        }
        assert split_facet == {"train": 1, "test": 1}

        for split_value in ("train", "test"):
            filtered = client.get(CATALOGUE_URL, {"split": split_value})
            assert filtered.status_code == status.HTTP_200_OK
            keys = [item["entry_key"] for item in filtered.data["results"]]
            assert keys == ["futureagi:banking"]

    def test_unlocked_zero_train_and_non_runnable_preserve_existing_access(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)
        # Unlocked release below MIN_TEST_TASKS has no lock and is not trainer-ready.
        _create_release("retail", title="Retail", scenario_count=8)

        # Test-only lock (train=0) on a non-trainable suite keeps test split and stays eval_only.
        _, hr_suite = _create_release("hr", title="HR", scenario_count=8)
        assert hr_suite is not None
        _create_release_lock(hr_suite, train=0, test=30)

        _, pending_suite = _create_release(
            "pending_bench",
            title="Pending Bench",
            support_status="checks_pending",
            scenario_count=100,
        )
        assert pending_suite is not None
        _create_release_lock(pending_suite, train=70, test=30)

        response = client.get(CATALOGUE_URL)
        assert response.status_code == status.HTTP_200_OK, response.data
        by_key = {item["entry_key"]: item for item in response.data["results"]}

        # Non-trainable unlocked release stays eval_only with no fabricated splits.
        retail = by_key["futureagi:retail"]
        assert retail["splits"] == []
        assert retail["split_counts"] == {}
        assert retail["rl_access"] == "eval_only"
        assert retail["rl_access_label"] == "Eval only"

        # Lock with 0 train tasks reports test split only and stays eval_only.
        hr = by_key["futureagi:hr"]
        assert hr["splits"] == ["test"]
        assert hr["split_counts"] == {"test": 30}
        assert hr["rl_access"] == "eval_only"
        assert hr["rl_access_label"] == "Eval only"

        # Non-runnable release never becomes rl_ready even when locked.
        pending = by_key["futureagi:pending_bench"]
        assert pending["can_run"] is False
        assert pending["splits"] == ["train", "test"]
        assert pending["split_counts"] == {"train": 70, "test": 30}
        assert pending["rl_access"] == "not_runnable"
        assert pending["rl_access_label"] == "Not runnable"

    def test_explicit_manifest_splits_take_precedence_over_release_lock(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)
        _, suite = _create_release(
            "flight_change_desk",
            title="Flight Change Desk",
            source_kind="open_environments",
            source_host="OpenReward",
            support_status="ready_to_run",
            split_counts={"train": 160, "validation": 20, "test": 40},
            scenario_count=220,
        )
        assert suite is not None
        _create_release_lock(suite, train=70, test=30)

        response = client.get(CATALOGUE_URL)
        assert response.status_code == status.HTTP_200_OK, response.data
        entry = next(
            item
            for item in response.data["results"]
            if item["entry_key"] == "open_environments:flight_change_desk"
        )
        assert entry["splits"] == ["train", "validation", "test"]
        assert entry["split_counts"] == {"train": 160, "validation": 20, "test": 40}
        assert entry["rl_access"] == "rl_ready"

    def test_evaluation_only_corpus_never_reports_rl_ready(
        self, organization, workspace
    ):
        # End-to-end check across both /catalogue/ and /rl-access/ready/<id>/ for a corpus
        # with corpus metadata evaluation_only=True (refused by rl_sessions.open_session_for).
        client = _member_client(organization, workspace)
        env, _ = _create_release(
            "eval_only_corpus",
            title="Eval Only Corpus",
            scenario_count=None,
        )
        suite_digest = _digest(f"eval-only-corpus:{env.digest}")
        with _system_release_context(None):
            suite = HarnessSuiteRelease.no_workspace_objects.create(
                organization=None,
                environment=env,
                name="eval_only_corpus_base",
                digest=suite_digest,
                object_key="harness-releases/test/eval_only_corpus.tar.gz",
                manifest={
                    "schema_version": "futureagi.suite-release.v1",
                    "name": "eval_only_corpus_base",
                    "source": "corpus",
                    "corpus": {
                        "snapshot": "sha256:" + "b" * 64,
                        "evaluation_only": True,
                        "groups": [{"key": "g0", "split": "test", "count": 30}],
                        "blind": [f"{'b' * 12}.test.g0.{i}" for i in range(6)],
                        "license": {"spdx": "Apache-2.0", "commercial_use": True},
                    },
                },
                personas=[],
            )
        _create_release_lock(suite, train=0, test=30)
        RlCatalogEntry.objects.create(
            name="eval_only_corpus",
            spdx="Apache-2.0",
            commercial_use=True,
            evaluation_only=True,
            backed_task_count=30,
            upstream_total_tasks=30,
            suite_digest=suite.digest,
            suite=suite,
        )

        response = client.get(CATALOGUE_URL)
        assert response.status_code == status.HTTP_200_OK, response.data
        entry = next(
            item
            for item in response.data["results"]
            if item["entry_key"] == "futureagi:eval_only_corpus"
        )
        assert entry["evaluation_only"] is True
        assert entry["splits"] == ["test"]
        assert entry["split_counts"] == {"test": 30}
        assert entry["rl_access"] == "eval_only"
        assert entry["rl_access_label"] == "Eval only"

        access = client.get(f"/simulate/api/rl-access/ready/{suite.id}/")
        assert access.status_code == status.HTTP_200_OK, access.data
        assert access.data["train_tasks"] == 0

    def test_latest_base_suite_revision_determines_lock_splits_matching_build_drawer(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)
        older_ts = timezone.now() - timedelta(minutes=5)
        newer_ts = timezone.now()

        # Case A: older locked trainable revision followed by newer small unlocked revision (< MIN_TEST_TASKS).
        banking, old_banking_suite = _create_release(
            "banking", title="Retail Banking", scenario_count=100
        )
        assert old_banking_suite is not None
        _create_release_lock(old_banking_suite, train=70, test=30)
        new_banking_suite = _create_suite(
            banking, name="banking_base", scenario_count=8, origin="base"
        )
        HarnessSuiteRelease.no_workspace_objects.filter(id=old_banking_suite.id).update(
            created_at=older_ts
        )
        HarnessSuiteRelease.no_workspace_objects.filter(id=new_banking_suite.id).update(
            created_at=newer_ts
        )

        # Case B: older small unlocked revision followed by newer locked trainable revision.
        retail, old_retail_suite = _create_release(
            "retail", title="Retail", scenario_count=8
        )
        assert old_retail_suite is not None
        new_retail_suite = _create_suite(
            retail, name="retail_base", scenario_count=100, origin="base"
        )
        _create_release_lock(new_retail_suite, train=70, test=30)
        HarnessSuiteRelease.no_workspace_objects.filter(id=old_retail_suite.id).update(
            created_at=older_ts
        )
        HarnessSuiteRelease.no_workspace_objects.filter(id=new_retail_suite.id).update(
            created_at=newer_ts
        )

        response = client.get(CATALOGUE_URL)
        assert response.status_code == status.HTTP_200_OK, response.data
        by_key = {item["entry_key"]: item for item in response.data["results"]}

        banking_entry = by_key["futureagi:banking"]
        assert banking_entry["tasks_count"] == 8
        assert banking_entry["splits"] == []
        assert banking_entry["split_counts"] == {}
        assert banking_entry["rl_access"] == "eval_only"

        retail_entry = by_key["futureagi:retail"]
        assert retail_entry["tasks_count"] == 100
        assert retail_entry["splits"] == ["train", "test"]
        assert retail_entry["split_counts"] == {"train": 70, "test": 30}
        assert retail_entry["rl_access"] == "rl_ready"

    def test_catalogue_queries_release_locks_in_a_single_batch_without_n_plus_1(
        self, organization, workspace
    ):
        user = workspace.created_by
        _, first_suite = _create_release(
            "locked_env_0", title="Locked Env 0", scenario_count=100
        )
        assert first_suite is not None
        _create_release_lock(first_suite, train=70, test=30)

        with CaptureQueriesContext(connection) as queries_one:
            result_one = harness_catalogue.list_catalogue(organization, workspace, user)
        assert len(result_one["results"]) == 1
        assert result_one["results"][0]["split_counts"] == {"train": 70, "test": 30}
        assert result_one["results"][0]["rl_access"] == "rl_ready"

        for idx in range(1, 5):
            _, suite = _create_release(
                f"locked_env_{idx}",
                title=f"Locked Env {idx}",
                scenario_count=100,
            )
            assert suite is not None
            _create_release_lock(suite, train=70, test=30)

        with CaptureQueriesContext(connection) as queries_five:
            result_five = harness_catalogue.list_catalogue(
                organization, workspace, user
            )
        assert len(result_five["results"]) == 5
        assert all(
            item["split_counts"] == {"train": 70, "test": 30}
            and item["rl_access"] == "rl_ready"
            for item in result_five["results"]
        )
        assert len(queries_five) == len(queries_one)
        lock_queries = [
            q["sql"]
            for q in queries_five
            if "simulate_harness_release_lock" in q["sql"]
        ]
        assert len(lock_queries) == 1

    def test_catalogue_rl_access_agrees_with_ready_rl_access_endpoint(
        self, organization, workspace, settings
    ):
        client = _member_client(organization, workspace)
        settings.RL_READY_WITHHELD = ("withheld_idle", "withheld_live")

        normal_env, normal_suite = _create_release(
            "normal_ready", title="Normal Ready", scenario_count=100
        )
        assert normal_suite is not None
        _create_release_lock(normal_suite, train=70, test=30)

        # Unlocked system release with 20 scenarios (roster 14/6, served by trainer).
        _, unlocked_trainable_suite = _create_release(
            "unlocked_trainable", title="Unlocked Trainable", scenario_count=20
        )
        assert unlocked_trainable_suite is not None

        # Unlocked system release below MIN_TEST_TASKS (8 scenarios, refused by trainer).
        _, unlocked_small_suite = _create_release(
            "unlocked_small", title="Unlocked Small", scenario_count=8
        )
        assert unlocked_small_suite is not None

        _, withheld_idle_suite = _create_release(
            "withheld_idle", title="Withheld Idle", scenario_count=100
        )
        assert withheld_idle_suite is not None
        _create_release_lock(withheld_idle_suite, train=70, test=30)

        withheld_live_env, withheld_live_suite = _create_release(
            "withheld_live", title="Withheld Live", scenario_count=100
        )
        assert withheld_live_suite is not None
        _create_release_lock(withheld_live_suite, train=70, test=30)
        api_key = OrgApiKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=None,
            minted_by=workspace.created_by,
            name="withheld-live-key",
            type="rl_trainer",
        )
        now = timezone.now()
        RlSession.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment_release=withheld_live_env,
            suite_release=withheld_live_suite,
            api_key=api_key,
            sandbox_token=f"tok-{uuid.uuid4().hex[:8]}",
            last_seen_at=now,
            expires_at=now + timedelta(hours=1),
            task="case_0",
            split="train",
            state=RlSession.State.READY,
        )

        _, child_suite = _create_release(
            "child_ready", title="Child Ready", scenario_count=100, parent=normal_env
        )
        assert child_suite is not None
        _create_release_lock(child_suite, train=70, test=30)

        _, tiny_suite = _create_release(
            "tiny_ready", title="Tiny Ready", scenario_count=8
        )
        assert tiny_suite is not None
        _create_release_lock(tiny_suite, train=5, test=3)

        # Corpus with corpus metadata evaluation_only=True (refused by trainer door).
        eval_only_env, _ = _create_release(
            "eval_only_corpus_ready",
            title="Eval Only Corpus Ready",
            scenario_count=None,
        )
        with _system_release_context(None):
            eval_only_suite = HarnessSuiteRelease.no_workspace_objects.create(
                organization=None,
                environment=eval_only_env,
                name="eval_only_corpus_ready_base",
                digest=_digest(f"eval-only-corpus-ready:{eval_only_env.digest}"),
                object_key="harness-releases/test/eval_only_corpus_ready.tar.gz",
                manifest={
                    "schema_version": "futureagi.suite-release.v1",
                    "name": "eval_only_corpus_ready_base",
                    "source": "corpus",
                    "corpus": {
                        "snapshot": "sha256:" + "c" * 64,
                        "evaluation_only": True,
                        "groups": [{"key": "g0", "split": "test", "count": 30}],
                        "blind": [f"{'c' * 12}.test.g0.{i}" for i in range(6)],
                        "license": {"spdx": "Apache-2.0", "commercial_use": True},
                    },
                },
                personas=[],
            )
        _create_release_lock(eval_only_suite, train=0, test=30)

        # Corpus with evaluation_only=True AND a train group: ReadyRlAccessView zeroes train_tasks
        # and catalogue reports eval_only, matching rl_sessions.open_session_for's refusal.
        eval_only_train_env, _ = _create_release(
            "eval_only_corpus_with_train",
            title="Eval Only Corpus With Train",
            scenario_count=None,
        )
        with _system_release_context(None):
            eval_only_train_suite = HarnessSuiteRelease.no_workspace_objects.create(
                organization=None,
                environment=eval_only_train_env,
                name="eval_only_corpus_with_train_base",
                digest=_digest(
                    f"eval-only-corpus-with-train:{eval_only_train_env.digest}"
                ),
                object_key="harness-releases/test/eval_only_corpus_with_train.tar.gz",
                manifest={
                    "schema_version": "futureagi.suite-release.v1",
                    "name": "eval_only_corpus_with_train_base",
                    "source": "corpus",
                    "corpus": {
                        "snapshot": "sha256:" + "e" * 64,
                        "evaluation_only": True,
                        "groups": [
                            {"key": "g0", "split": "train", "count": 12},
                            {"key": "g1", "split": "test", "count": 6},
                        ],
                        "blind": [f"{'e' * 12}.test.g1.{i}" for i in range(6)],
                        "license": {"spdx": "Apache-2.0", "commercial_use": True},
                    },
                },
                personas=[],
            )

        # Non-corpus ready release with catalog-only RlCatalogEntry(evaluation_only=True):
        # base ReadyRlAccessView and open_session_for still serve it, so catalogue agrees.
        _, catalog_flag_non_corpus_suite = _create_release(
            "catalog_flag_non_corpus",
            title="Catalog Flag Non Corpus",
            scenario_count=30,
        )
        assert catalog_flag_non_corpus_suite is not None
        RlCatalogEntry.objects.create(
            name="catalog_flag_non_corpus",
            spdx="Apache-2.0",
            commercial_use=True,
            evaluation_only=True,
            backed_task_count=30,
            upstream_total_tasks=30,
            suite_digest=catalog_flag_non_corpus_suite.digest,
            suite=catalog_flag_non_corpus_suite,
        )

        # Corpus with corpus metadata evaluation_only=False but RlCatalogEntry(evaluation_only=True):
        # selector has one branch regardless of caller, so catalogue and ReadyRlAccessView agree.
        catalog_flag_corpus_env, _ = _create_release(
            "catalog_flag_corpus",
            title="Catalog Flag Corpus",
            scenario_count=None,
        )
        with _system_release_context(None):
            catalog_flag_corpus_suite = HarnessSuiteRelease.no_workspace_objects.create(
                organization=None,
                environment=catalog_flag_corpus_env,
                name="catalog_flag_corpus_base",
                digest=_digest(f"catalog-flag-corpus:{catalog_flag_corpus_env.digest}"),
                object_key="harness-releases/test/catalog_flag_corpus.tar.gz",
                manifest={
                    "schema_version": "futureagi.suite-release.v1",
                    "name": "catalog_flag_corpus_base",
                    "source": "corpus",
                    "corpus": {
                        "snapshot": "sha256:" + "d" * 64,
                        "evaluation_only": False,
                        "groups": [
                            {"key": "g0", "split": "train", "count": 12},
                            {"key": "g1", "split": "test", "count": 6},
                        ],
                        "blind": [f"{'d' * 12}.test.g1.{i}" for i in range(6)],
                        "license": {"spdx": "Apache-2.0", "commercial_use": True},
                    },
                },
                personas=[],
            )
        RlCatalogEntry.objects.create(
            name="catalog_flag_corpus",
            spdx="Apache-2.0",
            commercial_use=True,
            evaluation_only=True,
            backed_task_count=18,
            upstream_total_tasks=18,
            suite_digest=catalog_flag_corpus_suite.digest,
            suite=catalog_flag_corpus_suite,
        )

        org_env, org_suite = _create_release(
            "org_locked",
            organization=organization,
            title="Org Locked",
            scenario_count=100,
        )
        assert org_suite is not None
        _create_release_lock(org_suite, train=70, test=30)

        # Org-owned BYO corpus release (no lock possible on org suites).
        byo_env, _ = _create_release(
            "byo_corpus",
            organization=organization,
            title="BYO Corpus",
            scenario_count=None,
        )
        byo_digest = _digest(f"byo-suite:{byo_env.digest}")
        byo_suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            environment=byo_env,
            name="byo_corpus_base",
            digest=byo_digest,
            object_key="harness-releases/test/byo_corpus.tar.gz",
            manifest={
                "schema_version": "futureagi.suite-release.v1",
                "name": "byo_corpus_base",
                "source": "corpus",
                "corpus": {
                    "snapshot": "sha256:" + "a" * 64,
                    "groups": [
                        {"key": "g0", "split": "train", "count": 12},
                        {"key": "g1", "split": "test", "count": 6},
                    ],
                    "blind": [f"{'a' * 12}.test.g1.{i}" for i in range(6)],
                    "license": {"spdx": "CC-BY-NC-4.0", "commercial_use": False},
                },
            },
            personas=[],
        )
        HarnessCorpusSource.no_workspace_objects.create(
            organization=organization,
            suite=byo_suite,
            provider=HarnessCorpusSource.Provider.S3,
            bucket="b-byo-corpus",
            license_spdx="CC-BY-NC-4.0",
            commercial_use=False,
            license_sha256="a" * 64,
            acknowledged_by=workspace.created_by,
            acknowledged_at=now,
        )

        cases = [
            ("futureagi:normal_ready", normal_suite, True),
            ("futureagi:unlocked_trainable", unlocked_trainable_suite, True),
            ("futureagi:unlocked_small", unlocked_small_suite, False),
            ("futureagi:withheld_idle", withheld_idle_suite, False),
            ("futureagi:withheld_live", withheld_live_suite, True),
            ("futureagi:child_ready", child_suite, False),
            ("futureagi:tiny_ready", tiny_suite, False),
            ("futureagi:eval_only_corpus_ready", eval_only_suite, False),
            ("futureagi:eval_only_corpus_with_train", eval_only_train_suite, False),
            ("futureagi:catalog_flag_non_corpus", catalog_flag_non_corpus_suite, True),
            ("futureagi:catalog_flag_corpus", catalog_flag_corpus_suite, True),
            (f"release:{org_env.digest}", org_suite, False),
        ]

        for byo_enabled in (False, True):
            settings.RL_BYO_CORPORA = byo_enabled
            cat_resp = client.get(CATALOGUE_URL)
            assert cat_resp.status_code == status.HTTP_200_OK, cat_resp.data
            by_key = {item["entry_key"]: item for item in cat_resp.data["results"]}

            all_cases = cases + [(f"release:{byo_env.digest}", byo_suite, byo_enabled)]
            for entry_key, suite, expected_trainable in all_cases:
                entry = by_key[entry_key]
                access_resp = client.get(f"/simulate/api/rl-access/ready/{suite.id}/")
                tab_shows_rl = bool(
                    access_resp.status_code == status.HTTP_200_OK
                    and access_resp.data.get("ready")
                    and access_resp.data.get("train_tasks", 0) > 0
                )
                assert tab_shows_rl is expected_trainable, (
                    byo_enabled,
                    entry_key,
                    access_resp.status_code,
                    access_resp.data,
                )
                assert (entry["rl_access"] == "rl_ready") == tab_shows_rl, (
                    byo_enabled,
                    entry_key,
                    entry["rl_access"],
                    access_resp.status_code,
                    access_resp.data,
                )
                if tab_shows_rl:
                    assert entry["split_counts"] == {
                        "train": access_resp.data["train_tasks"],
                        "test": access_resp.data["test_tasks"],
                    }, (byo_enabled, entry_key, entry["split_counts"], access_resp.data)

        eval_train_access = client.get(
            f"/simulate/api/rl-access/ready/{eval_only_train_suite.id}/"
        )
        assert eval_train_access.status_code == status.HTTP_200_OK
        assert eval_train_access.data["train_tasks"] == 0
        assert eval_train_access.data["test_tasks"] == 6

    def test_catalogue_fails_soft_when_rl_ready_lookup_raises(
        self, organization, workspace, monkeypatch
    ):
        client = _member_client(organization, workspace)
        _, suite = _create_release(
            "banking", title="Retail Banking", scenario_count=100
        )
        assert suite is not None
        _create_release_lock(suite, train=70, test=30)

        def _boom(**kwargs):
            raise RuntimeError("rl eligibility unavailable")

        monkeypatch.setattr(rl_sessions, "ready_suites", _boom)

        response = client.get(CATALOGUE_URL)
        assert response.status_code == status.HTTP_200_OK, response.data
        entry = next(
            item
            for item in response.data["results"]
            if item["entry_key"] == "futureagi:banking"
        )
        # Fails closed to eval_only while preserving lock splits and never 500ing.
        assert entry["split_counts"] == {"train": 70, "test": 30}
        assert entry["rl_access"] == "eval_only"

    def test_catalogue_bounds_ready_suites_scan_to_shown_base_suites(
        self, organization, workspace
    ):
        user = workspace.created_by
        older_ts = timezone.now() - timedelta(minutes=10)
        newer_ts = timezone.now()

        banking, old_base = _create_release(
            "banking", title="Retail Banking", scenario_count=100
        )
        assert old_base is not None
        latest_base = _create_suite(
            banking, name="banking_base", scenario_count=100, origin="base"
        )
        custom_suite = _create_suite(
            banking, name="banking_custom", scenario_count=100, origin="custom"
        )
        HarnessSuiteRelease.no_workspace_objects.filter(id=old_base.id).update(
            created_at=older_ts
        )
        HarnessSuiteRelease.no_workspace_objects.filter(id=latest_base.id).update(
            created_at=newer_ts
        )

        with CaptureQueriesContext(connection) as captured:
            result = harness_catalogue.list_catalogue(organization, workspace, user)

        assert len(result["results"]) == 1
        assert result["results"][0]["rl_access"] == "rl_ready"
        ready_queries = [
            q["sql"]
            for q in captured
            if "simulate_harness_suite_release" in q["sql"] and "jsonb_agg" in q["sql"]
        ]
        assert len(ready_queries) == 1
        sql = ready_queries[0]
        assert latest_base.id.hex in sql.replace("-", "")
        assert old_base.id.hex not in sql.replace("-", "")
        assert custom_suite.id.hex not in sql.replace("-", "")
