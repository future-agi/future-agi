"""Tests for the T29 unified Environment Catalogue API and service."""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _member_client
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentBinding,
    HarnessCatalogueExternalEntry,
    HarnessCatalogueInterest,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.serializers.harness_release import (
    HarnessCatalogueAddLinkResponseSerializer,
    HarnessCatalogueInterestResponseSerializer,
    HarnessCatalogueListResponseSerializer,
)
from simulate.services import harness_catalogue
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
