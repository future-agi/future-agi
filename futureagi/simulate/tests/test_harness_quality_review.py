"""Human spot-check quality review endpoints, staleness tracking, and list filtering."""

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    HarnessScenarioQualityReview,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
    QualityReviewStatus,
)
from simulate.models.harness_versioning import VersionOrigin, VersionStatus
from simulate.selectors import harness_quality_review as quality_selectors
from simulate.services import harness_quality_review as quality_services
from simulate.services.harness_scenarios import index_scenarios
from simulate.tests.test_harness_scenario_amend import SUITE, _job
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


@pytest.fixture
def environment(user, workspace):
    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)
    return job


def _keys(environment):
    return list(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment)
        .order_by("number")
        .values_list("scenario_key", flat=True)
    )


def _client(user, environment):
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(environment.workspace_id))
    return client


def _single_url(environment, scenario_key):
    return (
        f"/simulate/api/harness-environments/{environment.id}"
        f"/scenarios/{scenario_key}/quality-review/"
    )


def _bulk_url(environment):
    return (
        f"/simulate/api/harness-environments/{environment.id}"
        "/scenarios/quality-review/bulk/"
    )


def _add_active_suite_version(environment, version_number, contents_by_key, user=None):
    version = HarnessSuiteVersion.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        version_number=version_number,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.MANUAL,
        hash=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        archive_object_key=f"suites/{version_number}.tar.gz",
        archive_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
        archive_size=128,
        scenario_count=len(contents_by_key),
        created_by=user,
    )
    rows = {
        row.scenario_key: row
        for row in HostedHarnessScenario.no_workspace_objects.filter(
            job=environment,
            scenario_key__in=list(contents_by_key),
        )
    }
    for index, (scenario_key, content) in enumerate(contents_by_key.items(), start=1):
        HarnessSuiteMember.no_workspace_objects.create(
            suite_version=version,
            scenario=rows[scenario_key],
            scenario_key=scenario_key,
            number=index,
            content=content,
        )
    environment.suite_version = version
    environment.save(update_fields=["suite_version", "updated_at"])
    return version


def _outsider():
    organization = Organization.objects.create(name="Other Organization")
    outsider = User.objects.create_user(
        email=f"outsider-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Outsider",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=outsider,
        organization=organization,
        role=OrganizationRoles.OWNER,
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=outsider,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=outsider,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        organization_membership=membership,
        is_active=True,
    )
    client = APIClient()
    client.force_authenticate(user=outsider)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    return client


def _other_workspace(user, environment):
    workspace = Workspace.objects.create(
        name="Second Workspace",
        organization=environment.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=user, organization=environment.organization
        ),
        is_active=True,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    return client


class TestQualityReviewEndpointsAndStaleness:
    def test_put_single_review_staleness_and_reset_to_unreviewed(
        self, user, environment
    ):
        first, second = _keys(environment)
        _add_active_suite_version(
            environment,
            1,
            {
                first: {"name": "one", "tests": "v1"},
                second: {"name": "two", "tests": "v1"},
            },
            user=user,
        )
        client = _client(user, environment)

        saved = client.put(
            _single_url(environment, first),
            {
                "status": QualityReviewStatus.LOOKS_GOOD,
                "note": "Checked caller prompt and sub-goals",
            },
            format="json",
        )
        assert saved.status_code == 200, saved.content
        body = saved.json()
        assert body["scenario_key"] == first
        assert body["quality_review"]["status"] == QualityReviewStatus.LOOKS_GOOD
        assert body["quality_review"]["note"] == "Checked caller prompt and sub-goals"
        assert body["quality_review"]["reviewed_by"] == {
            "id": str(user.id),
            "name": user.name,
        }
        assert body["quality_review"]["reviewed_at"] is not None
        assert body["quality_review"]["stale"] is False

        # Modifying the scenario content makes the prior review stale.
        _add_active_suite_version(
            environment,
            2,
            {
                first: {"name": "one", "tests": "v2 rewritten"},
                second: {"name": "two", "tests": "v1"},
            },
            user=user,
        )
        reviews = quality_selectors.quality_reviews_by_scenario(
            environment=environment,
            scenario_keys=[first, second],
        )
        assert reviews[first]["stale"] is True
        assert second not in reviews

        # Resetting to unreviewed clears reviewer metadata and staleness.
        reset = client.put(
            _single_url(environment, first),
            {"status": QualityReviewStatus.UNREVIEWED},
            format="json",
        )
        assert reset.status_code == 200, reset.content
        reset_review = reset.json()["quality_review"]
        assert reset_review["status"] == QualityReviewStatus.UNREVIEWED
        assert reset_review["reviewed_by"] is None
        assert reset_review["reviewed_at"] is None
        assert reset_review["stale"] is False

    def test_bulk_review_upserts_and_preserves_order(self, user, environment):
        first, second = _keys(environment)
        client = _client(user, environment)

        # Pre-seed one review so bulk exercises both update and create paths.
        quality_services.set_quality_review(
            environment=environment,
            scenario_key=first,
            status=QualityReviewStatus.FLAGGED,
            note="Initial flag",
            user=user,
        )

        bulk = client.post(
            _bulk_url(environment),
            {
                "scenario_keys": [second, first, second],
                "status": QualityReviewStatus.SET_ASIDE,
                "note": "Needs rewrite after policy change",
            },
            format="json",
        )
        assert bulk.status_code == 200, bulk.content
        items = bulk.json()["reviews"]
        assert [item["scenario_key"] for item in items] == [second, first]
        assert all(
            item["quality_review"]["status"] == QualityReviewStatus.SET_ASIDE
            and item["quality_review"]["note"] == "Needs rewrite after policy change"
            and item["quality_review"]["stale"] is False
            for item in items
        )

        # Omitting note preserves existing stored notes; explicit empty string clears them.
        preserved_single = client.put(
            _single_url(environment, first),
            {"status": QualityReviewStatus.LOOKS_GOOD},
            format="json",
        )
        assert preserved_single.status_code == 200, preserved_single.content
        assert (
            preserved_single.json()["quality_review"]["note"]
            == "Needs rewrite after policy change"
        )

        preserved_bulk = client.post(
            _bulk_url(environment),
            {
                "scenario_keys": [first, second],
                "status": QualityReviewStatus.LOOKS_GOOD,
            },
            format="json",
        )
        assert preserved_bulk.status_code == 200, preserved_bulk.content
        assert all(
            item["quality_review"]["note"] == "Needs rewrite after policy change"
            for item in preserved_bulk.json()["reviews"]
        )

        cleared = client.put(
            _single_url(environment, first),
            {"status": QualityReviewStatus.LOOKS_GOOD, "note": ""},
            format="json",
        )
        assert cleared.status_code == 200, cleared.content
        assert cleared.json()["quality_review"]["note"] == ""

    def test_draft_only_review_flips_stale_once_first_version_publishes(
        self, user, environment
    ):
        first = _keys(environment)[0]
        saved = quality_services.set_quality_review(
            environment=environment,
            scenario_key=first,
            status=QualityReviewStatus.LOOKS_GOOD,
            note="Reviewed pre-save",
            user=user,
        )
        assert saved["quality_review"]["stale"] is False

        _add_active_suite_version(
            environment,
            1,
            {first: {"name": "one", "tests": "v1 published"}},
            user=user,
        )
        reviews = quality_selectors.quality_reviews_by_scenario(
            environment=environment,
            scenario_keys=[first],
        )
        assert reviews[first]["stale"] is True


class TestQualityReviewValidationAndLimits:
    def test_invalid_inputs_and_bulk_limit_are_refused(self, user, environment):
        first = _keys(environment)[0]
        client = _client(user, environment)

        assert (
            client.put(
                _single_url(environment, first),
                {"status": "not_a_valid_status"},
                format="json",
            ).status_code
            == 400
        )
        assert (
            client.put(
                _single_url(environment, first),
                {
                    "status": QualityReviewStatus.LOOKS_GOOD,
                    "unexpected": "nope",
                },
                format="json",
            ).status_code
            == 400
        )
        assert (
            client.put(
                _single_url(environment, "missing-scenario"),
                {"status": QualityReviewStatus.FLAGGED},
                format="json",
            ).status_code
            == 404
        )
        assert (
            client.post(
                _bulk_url(environment),
                {"scenario_keys": [], "status": QualityReviewStatus.LOOKS_GOOD},
                format="json",
            ).status_code
            == 400
        )
        too_many_keys = [
            f"k-{index}"
            for index in range(quality_services.MAX_BULK_QUALITY_REVIEW_KEYS + 1)
        ]
        assert (
            client.post(
                _bulk_url(environment),
                {
                    "scenario_keys": too_many_keys,
                    "status": QualityReviewStatus.LOOKS_GOOD,
                },
                format="json",
            ).status_code
            == 400
        )


class TestQualityReviewAuthzIsolationAndQueries:
    def test_viewer_is_denied_on_single_and_bulk_writes(
        self, organization, user, workspace, environment
    ):
        first = _keys(environment)[0]
        viewer = _viewer_client(organization, workspace)

        assert (
            viewer.put(
                _single_url(environment, first),
                {"status": QualityReviewStatus.LOOKS_GOOD},
                format="json",
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                _bulk_url(environment),
                {
                    "scenario_keys": [first],
                    "status": QualityReviewStatus.LOOKS_GOOD,
                },
                format="json",
            ).status_code
            == 403
        )

    @pytest.mark.parametrize("outside", ["organization", "workspace"])
    def test_environment_outside_scope_returns_not_found(
        self, user, environment, outside
    ):
        first = _keys(environment)[0]
        client = (
            _outsider()
            if outside == "organization"
            else _other_workspace(user, environment)
        )
        assert (
            client.put(
                _single_url(environment, first),
                {"status": QualityReviewStatus.LOOKS_GOOD},
                format="json",
            ).status_code
            == 404
        )
        assert (
            client.post(
                _bulk_url(environment),
                {
                    "scenario_keys": [first],
                    "status": QualityReviewStatus.LOOKS_GOOD,
                },
                format="json",
            ).status_code
            == 404
        )

    def test_writes_lock_environment_and_bulk_uses_constant_queries(
        self, user, workspace
    ):
        many = [
            {"name": f"case-{index}", "tests": f"check {index}"} for index in range(20)
        ]
        environment = _job(user, workspace, many)
        index_scenarios(environment, many)
        keys = _keys(environment)
        job_table = HostedHarnessJob._meta.db_table
        review_table = HarnessScenarioQualityReview._meta.db_table

        with CaptureQueriesContext(connection) as bulk_queries:
            quality_services.bulk_set_quality_review(
                environment=environment,
                scenario_keys=keys,
                status=QualityReviewStatus.LOOKS_GOOD,
                note="Spot checked",
                user=user,
            )

        statements = [query["sql"] for query in bulk_queries.captured_queries]
        lock_index = next(
            index
            for index, sql in enumerate(statements)
            if f'FROM "{job_table}"' in sql and "FOR UPDATE" in sql
        )
        insert_index = next(
            index
            for index, sql in enumerate(statements)
            if f'INSERT INTO "{review_table}"' in sql
        )
        assert lock_index < insert_index
        assert len(statements) <= 10

        with CaptureQueriesContext(connection) as read_queries:
            by_key = quality_selectors.quality_reviews_by_scenario(
                environment=environment,
                scenario_keys=keys,
            )
        assert len(by_key) == len(keys)
        assert len(read_queries.captured_queries) <= 3


class TestScenarioListQualityReviewIntegration:
    def test_scenario_list_exposes_quality_review_and_filters_including_unreviewed(
        self, user, workspace
    ):
        three = [
            {"name": "alpha", "tests": "first"},
            {"name": "beta", "tests": "second"},
            {"name": "gamma", "tests": "third"},
        ]
        environment = _job(user, workspace, three)
        index_scenarios(environment, three)
        first, second, third = _keys(environment)

        quality_services.set_quality_review(
            environment=environment,
            scenario_key=first,
            status=QualityReviewStatus.FLAGGED,
            note="Needs check",
            user=user,
        )
        quality_services.set_quality_review(
            environment=environment,
            scenario_key=second,
            status=QualityReviewStatus.UNREVIEWED,
            note="",
            user=user,
        )
        # third has no review row at all.

        client = _client(user, environment)
        unfiltered = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/"
        )
        assert unfiltered.status_code == 200, unfiltered.content
        rows_by_key = {row["scenario_key"]: row for row in unfiltered.json()["results"]}
        assert (
            rows_by_key[first]["quality_review"]["status"]
            == QualityReviewStatus.FLAGGED
        )
        assert rows_by_key[first]["quality_review"]["note"] == "Needs check"
        assert rows_by_key[first]["quality_review"]["stale"] is False
        assert (
            rows_by_key[second]["quality_review"]["status"]
            == QualityReviewStatus.UNREVIEWED
        )
        assert rows_by_key[third]["quality_review"] is None

        flagged_only = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"quality_review": QualityReviewStatus.FLAGGED},
        )
        assert flagged_only.status_code == 200, flagged_only.content
        assert [row["scenario_key"] for row in flagged_only.json()["results"]] == [
            first
        ]
        assert flagged_only.json()["quality_review_counts"] == {
            "total": 3,
            "unreviewed": 2,
            "looks_good": 0,
            "flagged": 1,
            "set_aside": 0,
            "stale": 0,
        }

        unreviewed_only = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"quality_review": QualityReviewStatus.UNREVIEWED},
        )
        assert unreviewed_only.status_code == 200, unreviewed_only.content
        assert sorted(
            row["scenario_key"] for row in unreviewed_only.json()["results"]
        ) == sorted([second, third])

        # Environment-wide quality_review_counts spans all pages, not just limit=1.
        paged = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"limit": 1, "page": 1},
        )
        assert paged.status_code == 200, paged.content
        assert len(paged.json()["results"]) == 1
        assert paged.json()["quality_review_counts"] == {
            "total": 3,
            "unreviewed": 2,
            "looks_good": 0,
            "flagged": 1,
            "set_aside": 0,
            "stale": 0,
        }


def test_quality_review_counts_uses_latest_distinct_on_digest_across_versions(
    user, workspace
):
    scenarios = [
        {"name": "alpha", "tests": "v1"},
        {"name": "beta", "tests": "v1"},
    ]
    environment = _job(user, workspace, scenarios)
    index_scenarios(environment, scenarios)
    first, second = _keys(environment)

    _add_active_suite_version(
        environment,
        1,
        {
            first: {"name": "alpha", "tests": "v1"},
            second: {"name": "beta", "tests": "v1"},
        },
        user=user,
    )
    quality_services.set_quality_review(
        environment=environment,
        scenario_key=first,
        status=QualityReviewStatus.LOOKS_GOOD,
        note="Checked v1",
        user=user,
    )
    quality_services.set_quality_review(
        environment=environment,
        scenario_key=second,
        status=QualityReviewStatus.FLAGGED,
        note="Flagged v1",
        user=user,
    )
    _add_active_suite_version(
        environment,
        2,
        {
            first: {"name": "alpha", "tests": "v2"},
            second: {"name": "beta", "tests": "v1"},
        },
        user=user,
    )
    _add_active_suite_version(
        environment,
        3,
        {
            first: {"name": "alpha", "tests": "v3"},
            second: {"name": "beta", "tests": "v1"},
        },
        user=user,
    )

    with CaptureQueriesContext(connection) as queries:
        counts = quality_selectors.quality_review_counts(
            environment=environment,
            scenario_keys=[first, second],
        )

    assert counts == {
        "total": 2,
        "unreviewed": 0,
        "looks_good": 1,
        "flagged": 1,
        "set_aside": 0,
        "stale": 1,
    }
    member_queries = [
        query["sql"]
        for query in queries.captured_queries
        if "simulate_harness_suite_member" in query["sql"]
    ]
    assert len(member_queries) == 1
    assert "DISTINCT ON" in member_queries[0]
