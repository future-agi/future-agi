"""Versioned, pinned-revision named suites on an environment's scenarios."""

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
    HarnessNamedSuite,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import VersionOrigin, VersionStatus
from simulate.selectors import harness_named_suites as suite_selectors
from simulate.services import harness_named_suites as suite_services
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


def _base(environment):
    return f"/simulate/api/harness-environments/{environment.id}/named-suites/"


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


class TestNamedSuiteCrudAndPinning:
    def test_create_list_retrieve_update_and_delete_lifecycle(self, user, environment):
        first, second = _keys(environment)
        v1 = _add_active_suite_version(
            environment,
            1,
            {
                first: {"name": "one", "tests": "v1 check"},
                second: {"name": "two", "tests": "v1 check"},
            },
            user=user,
        )
        client = _client(user, environment)

        created = client.post(
            _base(environment),
            {
                "name": "Refund release gate",
                "description": "Must never regress on refund flows",
                "scenario_keys": [first],
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        body = created.json()
        suite_id = body["id"]
        assert body["name"] == "Refund release gate"
        assert body["description"] == "Must never regress on refund flows"
        assert body["version"] == 1
        assert body["scenario_keys"] == [first]
        assert body["revs"][first]["revision"] == 1
        assert body["revs"][first]["suite_version_id"] == str(v1.id)
        assert body["revs"][first]["digest"].startswith("sha256:")
        assert body["revs"][first]["behind_latest"] is False
        assert body["updated_at"]

        listed = client.get(_base(environment))
        assert listed.status_code == 200, listed.content
        assert [item["id"] for item in listed.json()["suites"]] == [suite_id]

        retrieved = client.get(f"{_base(environment)}{suite_id}/")
        assert retrieved.status_code == 200, retrieved.content
        assert retrieved.json()["id"] == suite_id

        patched = client.patch(
            f"{_base(environment)}{suite_id}/",
            {
                "name": "Refund gate v2",
                "add_keys": [second],
            },
            format="json",
        )
        assert patched.status_code == 200, patched.content
        updated = patched.json()
        assert updated["name"] == "Refund gate v2"
        assert updated["version"] == 2
        assert updated["scenario_keys"] == sorted([first, second])

        removed = client.patch(
            f"{_base(environment)}{suite_id}/",
            {"remove_keys": [first]},
            format="json",
        )
        assert removed.status_code == 200, removed.content
        assert removed.json()["version"] == 3
        assert removed.json()["scenario_keys"] == [second]
        assert first not in removed.json()["revs"]

        deleted = client.delete(f"{_base(environment)}{suite_id}/")
        assert deleted.status_code == 204
        assert client.get(_base(environment)).json() == {"suites": []}

        # Soft-deleting frees the name for a new suite.
        recreated = client.post(
            _base(environment),
            {"name": "Refund gate v2"},
            format="json",
        )
        assert recreated.status_code == 201, recreated.content
        assert recreated.json()["version"] == 1
        assert recreated.json()["scenario_keys"] == []

    def test_behind_latest_and_pin_latest_keys(self, user, environment):
        first, second = _keys(environment)
        v1 = _add_active_suite_version(
            environment,
            1,
            {
                first: {"name": "one", "tests": "original"},
                second: {"name": "two", "tests": "unchanged"},
            },
            user=user,
        )
        client = _client(user, environment)
        created = client.post(
            _base(environment),
            {"name": "Regression", "scenario_keys": [first, second]},
            format="json",
        )
        suite_id = created.json()["id"]
        v1_digest = created.json()["revs"][first]["digest"]

        v2 = _add_active_suite_version(
            environment,
            2,
            {
                first: {"name": "one", "tests": "updated check"},
                second: {"name": "two", "tests": "unchanged"},
            },
            user=user,
        )

        fetched = client.get(f"{_base(environment)}{suite_id}/").json()
        assert fetched["revs"][first]["behind_latest"] is True
        assert fetched["revs"][first]["revision"] == 1
        assert fetched["revs"][first]["suite_version_id"] == str(v1.id)
        assert fetched["revs"][second]["behind_latest"] is False

        repinned = client.patch(
            f"{_base(environment)}{suite_id}/",
            {"pin_latest_keys": [first]},
            format="json",
        )
        assert repinned.status_code == 200, repinned.content
        body = repinned.json()
        assert body["version"] == 2
        assert body["revs"][first]["behind_latest"] is False
        assert body["revs"][first]["revision"] == 2
        assert body["revs"][first]["suite_version_id"] == str(v2.id)
        assert body["revs"][first]["digest"] != v1_digest

        # Re-pinning an already-latest key is an idempotent no-op.
        noop = client.patch(
            f"{_base(environment)}{suite_id}/",
            {"pin_latest_keys": [first]},
            format="json",
        )
        assert noop.status_code == 200
        assert noop.json()["version"] == 2

    def test_one_scenario_can_belong_to_multiple_suites(self, user, environment):
        first = _keys(environment)[0]
        suite_a = suite_services.create_named_suite(
            environment=environment,
            name="Suite A",
            scenario_keys=[first],
            user=user,
        )
        suite_b = suite_services.create_named_suite(
            environment=environment,
            name="Suite B",
            scenario_keys=[first],
            user=user,
        )

        refs = suite_selectors.named_suites_by_scenario(
            environment=environment,
            scenario_keys=[first],
        )
        assert [ref["id"] for ref in refs[first]] == [suite_a["id"], suite_b["id"]]
        assert all(ref["behind_latest"] is False for ref in refs[first])

    def test_draft_only_pin_flips_behind_latest_once_first_version_publishes(
        self, user, environment
    ):
        first = _keys(environment)[0]
        created = suite_services.create_named_suite(
            environment=environment,
            name="Draft pin",
            scenario_keys=[first],
            user=user,
        )
        assert created["revs"][first]["revision"] is None
        assert created["revs"][first]["suite_version_id"] is None
        assert created["revs"][first]["digest"] == ""
        assert created["revs"][first]["behind_latest"] is False

        v1 = _add_active_suite_version(
            environment,
            1,
            {first: {"name": "one", "tests": "published v1"}},
            user=user,
        )
        fetched = suite_selectors.get_named_suite(
            environment=environment,
            suite_id=uuid.UUID(created["id"]),
        )
        assert fetched is not None
        assert fetched["revs"][first]["behind_latest"] is True

        repinned = suite_services.update_named_suite(
            environment=environment,
            suite_id=uuid.UUID(created["id"]),
            pin_latest_keys=[first],
        )
        assert repinned["version"] == 2
        assert repinned["revs"][first]["behind_latest"] is False
        assert repinned["revs"][first]["revision"] == 1
        assert repinned["revs"][first]["suite_version_id"] == str(v1.id)
        assert repinned["revs"][first]["digest"].startswith("sha256:")


class TestNamedSuiteValidationAndErrors:
    def test_duplicate_name_and_invalid_inputs_are_refused(self, user, environment):
        first, second = _keys(environment)
        client = _client(user, environment)
        created = client.post(
            _base(environment),
            {"name": "Gate", "scenario_keys": [first]},
            format="json",
        )
        assert created.status_code == 201
        suite_id = created.json()["id"]

        duplicate = client.post(
            _base(environment),
            {"name": "Gate"},
            format="json",
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"] == "named_suite_already_exists"

        blank_name = client.post(
            _base(environment),
            {"name": "   "},
            format="json",
        )
        assert blank_name.status_code == 400

        unknown_field = client.post(
            _base(environment),
            {"name": "Other", "unexpected": True},
            format="json",
        )
        assert unknown_field.status_code == 400

        unknown_scenario = client.post(
            _base(environment),
            {"name": "Unknown scenario", "scenario_keys": ["does-not-exist"]},
            format="json",
        )
        assert unknown_scenario.status_code == 404
        assert unknown_scenario.json()["error"] == "scenario_not_found"

        pin_non_member = client.patch(
            f"{_base(environment)}{suite_id}/",
            {"pin_latest_keys": [second]},
            format="json",
        )
        assert pin_non_member.status_code == 404
        assert pin_non_member.json()["error"] == "named_suite_member_not_found"

        overlapping_keys = client.patch(
            f"{_base(environment)}{suite_id}/",
            {"add_keys": [second], "remove_keys": [second]},
            format="json",
        )
        assert overlapping_keys.status_code == 400
        assert overlapping_keys.json()["error"] == "named_suite_invalid"

        overlapping_pin = client.patch(
            f"{_base(environment)}{suite_id}/",
            {"remove_keys": [first], "pin_latest_keys": [first]},
            format="json",
        )
        assert overlapping_pin.status_code == 400
        assert overlapping_pin.json()["error"] == "named_suite_invalid"

        bad_uuid = client.get(f"{_base(environment)}not-a-uuid/")
        assert bad_uuid.status_code == 404


class TestNamedSuiteAuthzIsolationAndQueries:
    def test_viewer_can_read_but_cannot_mutate_named_suites(
        self, organization, user, workspace, environment
    ):
        first = _keys(environment)[0]
        suite = suite_services.create_named_suite(
            environment=environment,
            name="Gate",
            scenario_keys=[first],
            user=user,
        )
        viewer = _viewer_client(organization, workspace)

        assert viewer.get(_base(environment)).status_code == 200
        assert viewer.get(f"{_base(environment)}{suite['id']}/").status_code == 200
        assert (
            viewer.post(
                _base(environment),
                {"name": "Forbidden"},
                format="json",
            ).status_code
            == 403
        )
        assert (
            viewer.patch(
                f"{_base(environment)}{suite['id']}/",
                {"name": "Forbidden rename"},
                format="json",
            ).status_code
            == 403
        )
        assert viewer.delete(f"{_base(environment)}{suite['id']}/").status_code == 403

    @pytest.mark.parametrize("outside", ["organization", "workspace"])
    def test_environment_outside_scope_returns_not_found(
        self, user, environment, outside
    ):
        client = (
            _outsider()
            if outside == "organization"
            else _other_workspace(user, environment)
        )
        assert client.get(_base(environment)).status_code == 404
        assert (
            client.post(
                _base(environment), {"name": "Blocked"}, format="json"
            ).status_code
            == 404
        )

    def test_create_and_update_lock_environment_before_writing(self, user, environment):
        first = _keys(environment)[0]
        job_table = HostedHarnessJob._meta.db_table
        suite_table = HarnessNamedSuite._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            suite = suite_services.create_named_suite(
                environment=environment,
                name="Locked suite",
                scenario_keys=[first],
                user=user,
            )

        statements = [query["sql"] for query in queries.captured_queries]
        lock_index = next(
            index
            for index, sql in enumerate(statements)
            if f'FROM "{job_table}"' in sql and "FOR UPDATE" in sql
        )
        first_write_index = next(
            index
            for index, sql in enumerate(statements)
            if f'INSERT INTO "{suite_table}"' in sql
        )
        assert lock_index < first_write_index

        with CaptureQueriesContext(connection) as update_queries:
            suite_services.update_named_suite(
                environment=environment,
                suite_id=uuid.UUID(suite["id"]),
                name="Renamed locked suite",
            )
        update_statements = [query["sql"] for query in update_queries.captured_queries]
        assert any(
            f'FROM "{job_table}"' in sql and "FOR UPDATE" in sql
            for sql in update_statements
        )

    def test_list_named_suites_uses_bounded_constant_queries(self, user, workspace):
        many_scenarios = [
            {"name": f"case-{index}", "tests": f"check {index}"} for index in range(15)
        ]
        environment = _job(user, workspace, many_scenarios)
        index_scenarios(environment, many_scenarios)
        keys = _keys(environment)
        _add_active_suite_version(
            environment,
            1,
            {key: {"name": key, "tests": "ok"} for key in keys},
            user=user,
        )
        for idx in range(5):
            suite_services.create_named_suite(
                environment=environment,
                name=f"Suite {idx}",
                scenario_keys=keys,
                user=user,
            )

        with CaptureQueriesContext(connection) as list_queries:
            listed = suite_selectors.list_named_suites(environment=environment)
        assert len(listed) == 5
        assert len(list_queries.captured_queries) <= 4

        with CaptureQueriesContext(connection) as row_queries:
            by_scenario = suite_selectors.named_suites_by_scenario(
                environment=environment,
                scenario_keys=keys,
            )
        assert len(by_scenario) == len(keys)
        assert len(row_queries.captured_queries) <= 3


class TestScenarioListNamedSuiteIntegration:
    def test_scenario_list_exposes_named_suites_and_filters_by_named_suite_id(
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
        suite = suite_services.create_named_suite(
            environment=environment,
            name="Core gate",
            scenario_keys=[first],
            user=user,
        )
        _add_active_suite_version(
            environment,
            2,
            {
                first: {"name": "one", "tests": "v2 changed"},
                second: {"name": "two", "tests": "v1"},
            },
            user=user,
        )

        client = _client(user, environment)
        unfiltered = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/"
        )
        assert unfiltered.status_code == 200, unfiltered.content
        rows_by_key = {row["scenario_key"]: row for row in unfiltered.json()["results"]}
        assert rows_by_key[first]["named_suites"] == [
            {
                "id": suite["id"],
                "name": "Core gate",
                "version": 1,
                "behind_latest": True,
            }
        ]
        assert rows_by_key[second]["named_suites"] == []

        filtered = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"named_suite_id": suite["id"]},
        )
        assert filtered.status_code == 200, filtered.content
        assert [row["scenario_key"] for row in filtered.json()["results"]] == [first]

        unknown_filter = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"named_suite_id": str(uuid.uuid4())},
        )
        assert unknown_filter.status_code == 200, unknown_filter.content
        assert unknown_filter.json()["results"] == []


def test_archiving_or_dropping_scenario_removes_stale_named_suite_members(
    user, workspace, storage, settings
):
    settings.HARNESS_VERSIONING_ENABLED = True
    from simulate.services.harness_scenario_actions import (
        archive_scenario,
        archive_scenarios,
        restore_scenario,
    )
    from simulate.services.harness_scenarios import pair_scenarios
    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests import test_harness_versioning_record as record_tests
    from simulate.tests.test_harness_amend_archive import NAMES, _key
    from simulate.tests.test_harness_versioning_rollback import _rows

    environment = record_tests._environment(user, workspace, "ns-archive-drop")
    record_authoring(environment, record_tests._authoring(NAMES), origin="authoring")
    environment.refresh_from_db()
    _rows(environment)
    first, second, third = [_key(name) for name in NAMES]

    suite = suite_services.create_named_suite(
        environment=environment,
        name="Release gate",
        scenario_keys=[first, second, third],
        user=user,
    )
    suite_id = uuid.UUID(suite["id"])

    # Single archive removes `second` from the named suite cleanly.
    archive_scenario(environment, second, reason="obsolete", user=user)
    after_single = suite_selectors.get_named_suite(
        environment=environment, suite_id=suite_id
    )
    assert after_single is not None
    assert after_single["scenario_keys"] == sorted([first, third])
    assert second not in after_single["revs"]

    # Bulk archive removes `third` from the named suite cleanly.
    archive_scenarios(environment, [third], reason="bulk obsolete", user=user)
    after_bulk = suite_selectors.get_named_suite(
        environment=environment, suite_id=suite_id
    )
    assert after_bulk is not None
    assert after_bulk["scenario_keys"] == [first]

    # Restore `second`, re-add it to the suite, then prune/drop it on Save -> removed cleanly.
    restore_scenario(environment, second, user=user)
    suite_services.update_named_suite(
        environment=environment,
        suite_id=suite_id,
        add_keys=[second],
    )
    assert suite_selectors.get_named_suite(environment=environment, suite_id=suite_id)[
        "scenario_keys"
    ] == sorted([first, second])

    pair_scenarios(
        environment,
        [{"name": NAMES[0], "tests": "keep only first"}],
        prune=True,
        exact=True,
    )
    after_drop = suite_selectors.get_named_suite(
        environment=environment, suite_id=suite_id
    )
    assert after_drop is not None
    assert after_drop["scenario_keys"] == [first]
    assert second not in after_drop["revs"]


def test_scenario_list_skips_member_digest_queries_without_suites_or_reviews_and_uses_distinct_on(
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
    v2 = _add_active_suite_version(
        environment,
        2,
        {
            first: {"name": "alpha", "tests": "v2"},
            second: {"name": "beta", "tests": "v1"},
        },
        user=user,
    )
    from simulate.models.harness_scenario_batches import ScenarioSource
    from simulate.services.harness_scenario_batches import create_scenario_batch

    create_scenario_batch(
        environment=environment,
        source=ScenarioSource.DERIVED,
        label="Initial batch",
        suite_version=v2,
        created_by=user,
        scenario_keys=[first, second],
    )
    client = _client(user, environment)

    # With no named suites and no quality reviews, list_scenarios executes 0 member digest queries.
    with CaptureQueriesContext(connection) as empty_queries:
        response = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"group_by": ""},
        )
    assert response.status_code == 200, response.content
    empty_member_queries = [
        q["sql"]
        for q in empty_queries.captured_queries
        if "simulate_harness_suite_member" in q["sql"]
    ]
    assert empty_member_queries == []

    # With a named suite, list_scenarios uses 1 DISTINCT ON digest query (not full history scan).
    suite_services.create_named_suite(
        environment=environment,
        name="Smoke",
        scenario_keys=[first],
        user=user,
    )
    with CaptureQueriesContext(connection) as suite_queries:
        response = client.get(
            f"/simulate/api/harness-jobs/{environment.id}/scenarios/",
            {"group_by": ""},
        )
    assert response.status_code == 200, response.content
    suite_member_queries = [
        q["sql"]
        for q in suite_queries.captured_queries
        if "simulate_harness_suite_member" in q["sql"]
    ]
    assert len(suite_member_queries) == 1
    assert "DISTINCT ON" in suite_member_queries[0]


def test_create_and_update_named_suite_refuse_archived_scenarios(user, environment):
    from django.utils import timezone

    first, second = _keys(environment)[:2]
    HostedHarnessScenario.no_workspace_objects.filter(
        job=environment,
        scenario_key=second,
    ).update(archived_at=timezone.now())

    client = _client(user, environment)
    create_resp = client.post(
        _base(environment),
        {"name": "Has archived", "scenario_keys": [first, second]},
        format="json",
    )
    assert create_resp.status_code == 400
    assert create_resp.json()["error"] == "named_suite_invalid"

    created = suite_services.create_named_suite(
        environment=environment,
        name="Live suite",
        scenario_keys=[first],
        user=user,
    )
    update_resp = client.patch(
        f"{_base(environment)}{created['id']}/",
        {"add_keys": [second]},
        format="json",
    )
    assert update_resp.status_code == 400
    assert update_resp.json()["error"] == "named_suite_invalid"
