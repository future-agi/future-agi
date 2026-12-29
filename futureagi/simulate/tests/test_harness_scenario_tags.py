"""Free-text tags on an environment's scenarios: kept apart from the versioned suite."""

import uuid

import pytest
from django.db import connection
from django.http import QueryDict
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.models.evidence_import import HarnessScenarioLabel
from simulate.models.harness_scenario_tags import HarnessScenarioTags
from simulate.services import harness_scenario_tags as tags_service
from simulate.services.harness_scenarios import index_scenarios
from simulate.services.hosted_harness import HostedHarnessError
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
    return f"/simulate/api/harness-environments/{environment.id}/scenario-tags/"


def _imported(environment, key, tags, suite="Imported calls"):
    return HarnessScenarioLabel.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        scenario_key=key,
        suite=suite,
        tags=tags,
    )


class TestCleaning:
    def test_tags_are_trimmed_and_kept_once_in_the_order_given(self):
        assert tags_service.clean_tags([" billing ", "", "regression", "billing"]) == [
            "billing",
            "regression",
        ]

    def test_a_too_long_tag_or_too_many_tags_are_refused(self):
        with pytest.raises(HostedHarnessError):
            tags_service.clean_tags(["x" * (tags_service.MAX_TAG_LENGTH + 1)])
        with pytest.raises(HostedHarnessError):
            tags_service.clean_tags(
                [f"t{n}" for n in range(tags_service.MAX_TAGS_PER_SCENARIO + 1)]
            )


class TestService:
    def test_setting_tags_replaces_them_and_an_empty_list_clears_the_row(
        self, environment
    ):
        key = _keys(environment)[0]

        assert tags_service.set_tags(environment, key, ["billing"]) == ["billing"]
        assert tags_service.set_tags(environment, key, ["refunds"]) == ["refunds"]
        assert tags_service.tags_by_key(environment, [key]) == {key: ["refunds"]}

        tags_service.set_tags(environment, key, [])
        assert not HarnessScenarioTags.all_objects.filter(
            environment=environment, scenario_key=key
        ).exists()

    def test_a_scenario_the_environment_does_not_have_is_refused(self, environment):
        with pytest.raises(HostedHarnessError) as refused:
            tags_service.set_tags(environment, "no-such-scenario", ["billing"])

        assert refused.value.code == "scenario_not_found"

    def test_a_bulk_change_adds_and_removes_without_touching_other_tags(
        self, environment
    ):
        first, second = _keys(environment)
        tags_service.set_tags(environment, first, ["billing", "old"])

        changed = tags_service.change_tags(
            environment, [first, second], add=["regression"], remove=["old"]
        )

        assert changed == {first: ["billing", "regression"], second: ["regression"]}
        assert tags_service.environment_tags(environment) == ["billing", "regression"]

    @pytest.mark.parametrize("change", ["set", "change"])
    def test_a_tag_change_holds_the_environment_before_it_reads_the_tags(
        self, environment, change
    ):
        key = _keys(environment)[0]
        job_table = HostedHarnessJob._meta.db_table
        tags_table = HarnessScenarioTags._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            if change == "set":
                tags_service.set_tags(environment, key, ["billing"])
            else:
                tags_service.change_tags(environment, [key], add=["billing"])

        statements = [query["sql"] for query in queries.captured_queries]
        held = next(
            index
            for index, sql in enumerate(statements)
            if f'FROM "{job_table}"' in sql and "FOR UPDATE" in sql
        )
        first_tags_read = next(
            index
            for index, sql in enumerate(statements)
            if f'FROM "{tags_table}"' in sql
        )
        assert held < first_tags_read
        assert tags_service.tags_by_key(environment, [key]) == {key: ["billing"]}

    def test_tagging_never_changes_the_versioned_suite(self, environment):
        before = list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment
            ).values_list("id", "scenario_key", "number")
        )

        tags_service.change_tags(environment, _keys(environment), add=["billing"])

        after = list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment
            ).values_list("id", "scenario_key", "number")
        )
        assert after == before


class TestImportTags:
    def test_an_import_tag_is_removed_by_setting_the_rest(self, environment):
        key = _keys(environment)[0]
        label = _imported(environment, key, ["imported", "vip"])

        assert tags_service.set_tags(environment, key, ["vip"]) == ["vip"]

        assert tags_service.tags_by_key(environment, [key]) == {key: ["vip"]}
        label.refresh_from_db()
        assert label.suite == "Imported calls"

    def test_an_import_tag_is_removed_in_bulk(self, environment):
        first, second = _keys(environment)
        _imported(environment, first, ["imported", "vip"])
        tags_service.set_tags(environment, second, ["imported"])

        changed = tags_service.change_tags(
            environment, [first, second], remove=["imported"]
        )

        assert changed == {first: ["vip"], second: []}
        assert tags_service.tags_by_key(environment, [first, second]) == {
            first: ["vip"]
        }
        assert tags_service.environment_tags(environment) == ["vip"]

    def test_a_bulk_add_keeps_the_import_tags(self, environment):
        key = _keys(environment)[0]
        _imported(environment, key, ["imported"])

        changed = tags_service.change_tags(environment, [key], add=["billing"])

        assert changed == {key: ["imported", "billing"]}
        assert tags_service.tags_by_key(environment, [key]) == {
            key: ["imported", "billing"]
        }

    def test_import_tags_are_offered_to_pick_and_remove(self, environment):
        _imported(environment, _keys(environment)[0], ["imported"])

        assert tags_service.environment_tags(environment) == ["imported"]

    def test_the_scenario_list_drops_an_import_tag_once_removed(
        self, user, environment
    ):
        client = _client(user, environment)
        key = _keys(environment)[0]
        _imported(environment, key, ["imported", "vip"])
        scenarios = f"/simulate/api/harness-jobs/{environment.id}/scenarios/"

        saved = client.put(
            f"{_base(environment)}scenarios/{key}/", {"tags": ["vip"]}, format="json"
        )

        assert saved.status_code == 200, saved.content
        page = client.get(scenarios, {"group_by": ""}).json()
        rows = {row["scenario_key"]: row["tags"] for row in page["results"]}
        assert rows[key] == ["vip"]


class TestApi:
    def test_tags_are_listed_set_and_changed_in_bulk(self, user, environment):
        client = _client(user, environment)
        first, second = _keys(environment)

        set_one = client.put(
            f"{_base(environment)}scenarios/{first}/",
            {"tags": ["billing"]},
            format="json",
        )
        assert set_one.status_code == 200, set_one.content
        assert set_one.json() == {"scenario_key": first, "tags": ["billing"]}

        changed = client.post(
            f"{_base(environment)}change/",
            {"scenario_keys": [first, second], "add": ["regression"]},
            format="json",
        )
        assert changed.status_code == 200, changed.content
        assert changed.json()["tags"] == ["billing", "regression"]

        listed = client.get(_base(environment))
        assert listed.json() == {"tags": ["billing", "regression"]}

    def test_the_scenario_list_shows_each_rows_tags_and_filters_by_them(
        self, user, environment
    ):
        client = _client(user, environment)
        first, second = _keys(environment)
        tags_service.set_tags(environment, first, ["billing"])
        tags_service.set_tags(environment, second, ["refunds"])
        scenarios = f"/simulate/api/harness-jobs/{environment.id}/scenarios/"

        page = client.get(scenarios, {"group_by": ""}).json()
        rows = {row["scenario_key"]: row["tags"] for row in page["results"]}
        assert rows == {first: ["billing"], second: ["refunds"]}
        field = next(one for one in page["fields"] if one["value"] == "tags")
        assert field["counts"] == {"billing": 1, "refunds": 1}

        only = client.get(scenarios, {"group_by": "", "tags": "billing"}).json()
        assert [row["scenario_key"] for row in only["results"]] == [first]

        without = client.get(scenarios, {"group_by": "", "tags_not": "billing"}).json()
        assert [row["scenario_key"] for row in without["results"]] == [second]

    def test_the_coverage_grid_counts_only_the_scenarios_with_the_picked_tags(
        self, user, environment
    ):
        client = _client(user, environment)
        first, second = _keys(environment)
        for key, task in ((first, "refund"), (second, "booking")):
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment, scenario_key=key
            ).update(coverage={"task": task, "overlay": "none"})
        tags_service.set_tags(environment, first, ["billing"])
        coverage = f"/simulate/api/harness-jobs/{environment.id}/scenarios/coverage/"
        axes = {"row_axis": "task", "col_axis": "overlay"}

        everything = client.get(coverage, axes)
        only = client.get(coverage, {**axes, "tags": "billing"})
        without = client.get(coverage, {**axes, "tags_not": "billing"})

        assert everything.status_code == 200, everything.content
        assert everything.json()["rows"] == ["booking", "refund"]
        assert only.json()["rows"] == ["refund"]
        assert only.json()["cells"] == [{"row": "refund", "column": "none", "count": 1}]
        assert without.json()["rows"] == ["booking"]

    @pytest.mark.parametrize(
        ("tags", "message"),
        [
            (["x" * 65], "A tag can be at most 64 characters"),
            ([f"tag-{n}" for n in range(21)], "A scenario can have at most 20 tags"),
        ],
    )
    def test_a_refused_tag_says_why_in_words(self, user, environment, tags, message):
        client = _client(user, environment)
        first, _ = _keys(environment)

        put = client.put(
            f"{_base(environment)}scenarios/{first}/", {"tags": tags}, format="json"
        )
        post = client.post(
            f"{_base(environment)}change/",
            {"scenario_keys": [first], "add": tags},
            format="json",
        )

        for response in (put, post):
            assert response.status_code == 400, response.content
            assert response.json()["error"] == "scenario_tags_invalid"
            assert response.json()["message"] == message

    @pytest.mark.parametrize(
        ("body", "message"),
        [
            ({"scenario_keys": []}, "Pick at least one scenario"),
            (
                {"scenario_keys": ["k"] * 1001, "add": ["a"]},
                "Tag at most 1000 scenarios in one change",
            ),
            (
                {"scenario_keys": ["k" * 256], "add": ["a"]},
                "A scenario key can be at most 255 characters",
            ),
            (
                {"scenario_keys": "k", "add": ["a"]},
                "Send the scenarios as a list of scenario keys",
            ),
            ({"scenario_keys": ["k"], "add": "a"}, "Send add as a list of tags"),
        ],
    )
    def test_each_refusal_names_its_real_cause(self, user, environment, body, message):
        response = _client(user, environment).post(
            f"{_base(environment)}change/", body, format="json"
        )

        assert response.status_code == 400, response.content
        assert response.json()["message"] == message

    def test_an_empty_change_is_refused(self, user, environment):
        response = _client(user, environment).post(
            f"{_base(environment)}change/",
            {"scenario_keys": _keys(environment)},
            format="json",
        )

        assert response.status_code == 400
        assert response.json()["error"] == "scenario_tags_invalid"

    def test_an_unknown_environment_is_not_found(self, user, environment):
        response = _client(user, environment).get(
            "/simulate/api/harness-environments/"
            "00000000-0000-0000-0000-000000000000/scenario-tags/"
        )

        assert response.status_code == 404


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


class TestIsolation:
    @pytest.mark.parametrize("outside", ["organization", "workspace"])
    def test_an_environment_outside_the_callers_scope_is_not_found(
        self, user, environment, outside
    ):
        client = (
            _outsider()
            if outside == "organization"
            else _other_workspace(user, environment)
        )
        first, second = _keys(environment)
        tags_service.set_tags(environment, first, ["billing"])

        listed = client.get(_base(environment))
        changed = client.post(
            f"{_base(environment)}change/",
            {"scenario_keys": [first, second], "add": ["stolen"]},
            format="json",
        )
        set_one = client.put(
            f"{_base(environment)}scenarios/{second}/",
            {"tags": ["stolen"]},
            format="json",
        )

        assert [listed.status_code, changed.status_code, set_one.status_code] == [
            404,
            404,
            404,
        ]
        assert b"billing" not in listed.content
        assert tags_service.environment_tags(environment) == ["billing"]


class TestScale:
    def test_filtering_by_many_tags_reads_the_tags_once(self, environment):
        params = QueryDict(mutable=True)
        params.setlist("tags", [f"tag{n}" for n in range(15)])
        rows = HostedHarnessScenario.no_workspace_objects.filter(job=environment)
        table = HarnessScenarioTags._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            list(tags_service.filter_by_tags(environment, rows, params))

        reads = [q for q in queries.captured_queries if f'FROM "{table}"' in q["sql"]]
        assert len(reads) == 1

    def test_tagging_one_scenario_checks_only_that_key(self, environment):
        key = _keys(environment)[0]
        table = HostedHarnessScenario._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            tags_service.set_tags(environment, key, ["billing"])

        reads = [
            q["sql"] for q in queries.captured_queries if f'FROM "{table}"' in q["sql"]
        ]
        assert reads
        assert all("scenario_key" in sql.split("WHERE")[-1] for sql in reads)


class TestLabelTagParity:
    def _label(self, environment, key, *, suite="", tags=()):
        return HarnessScenarioLabel.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            scenario_key=key,
            suite=suite,
            tags=list(tags),
        )

    def test_environment_tags_unions_label_and_user_tags(self, user, environment):
        first, second = _keys(environment)
        self._label(environment, first, suite="Refunds", tags=["imported", "billing"])
        tags_service.set_tags(environment, second, ["custom", "billing"])

        assert tags_service.environment_tags(environment) == [
            "billing",
            "custom",
            "imported",
        ]
        listed = _client(user, environment).get(_base(environment))
        assert listed.status_code == 200, listed.content
        assert listed.json() == {"tags": ["billing", "custom", "imported"]}

    def test_environment_tags_handles_empty_label_tags(self, environment):
        first = _keys(environment)[0]
        self._label(environment, first, suite="Refunds", tags=[])

        assert tags_service.environment_tags(environment) == []

    def test_set_tags_replaces_and_clears_label_tags_while_preserving_suite(
        self, environment
    ):
        first = _keys(environment)[0]
        label = self._label(
            environment, first, suite="Refunds", tags=["imported", "billing"]
        )

        replaced = tags_service.set_tags(environment, first, ["alpha", "billing"])
        assert replaced == ["alpha", "billing"]
        assert tags_service.tags_by_key(environment, [first]) == {
            first: ["alpha", "billing"]
        }
        assert tags_service.environment_tags(environment) == ["alpha", "billing"]

        cleared = tags_service.set_tags(environment, first, [])
        assert cleared == []
        assert tags_service.tags_by_key(environment, [first]) == {}
        assert tags_service.environment_tags(environment) == []

        label.refresh_from_db()
        assert label.suite == "Refunds"
        assert label.tags == []

    def test_change_tags_prunes_label_tags_and_returns_merged_tags(
        self, user, environment
    ):
        first = _keys(environment)[0]
        label = self._label(
            environment, first, suite="Refunds", tags=["imported", "old"]
        )
        tags_service.set_tags(environment, first, ["custom"])
        # Restore label tags to simulate an import label alongside a user tag row.
        HarnessScenarioLabel.no_workspace_objects.filter(id=label.id).update(
            tags=["imported", "old"]
        )

        response = _client(user, environment).post(
            f"{_base(environment)}change/",
            {
                "scenario_keys": [first],
                "add": ["regression"],
                "remove": ["old"],
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["scenarios"] == [
            {"scenario_key": first, "tags": ["imported", "custom", "regression"]}
        ]
        assert body["tags"] == ["custom", "imported", "regression"]
        assert tags_service.tags_by_key(environment, [first]) == {
            first: ["imported", "custom", "regression"]
        }
        label.refresh_from_db()
        assert label.suite == "Refunds"
        assert label.tags == []

    def test_change_tags_enforces_max_tags_across_label_and_user_tags(
        self, environment
    ):
        first = _keys(environment)[0]
        self._label(
            environment,
            first,
            tags=[
                f"imp-{index}" for index in range(tags_service.MAX_TAGS_PER_SCENARIO)
            ],
        )

        with pytest.raises(HostedHarnessError) as refused:
            tags_service.change_tags(environment, [first], add=["overflow"])

        assert refused.value.code == "scenario_tags_invalid"

    def test_change_tags_allows_removing_when_legacy_merged_tags_exceed_cap(
        self, environment
    ):
        first = _keys(environment)[0]
        self._label(
            environment,
            first,
            tags=[f" imp-{index} " for index in range(15)],
        )
        tags_service.set_tags(
            environment, first, [f"usr-{index}" for index in range(10)]
        )
        HarnessScenarioLabel.no_workspace_objects.filter(
            environment=environment, scenario_key=first
        ).update(tags=[f" imp-{index} " for index in range(15)])

        assert "imp-0" in tags_service.environment_tags(environment)
        updated = tags_service.change_tags(
            environment, [first], remove=["imp-0", "usr-0"]
        )
        assert "imp-0" not in updated[first]
        assert "usr-0" not in updated[first]
        assert len(updated[first]) == 23

    def test_a_scenario_over_the_limit_can_lose_a_tag_but_not_gain_one(
        self, user, environment
    ):
        first = _keys(environment)[0]
        tags_service.set_tags(environment, first, [f"usr-{n}" for n in range(15)])
        self._label(environment, first, tags=[f"imp-{n}" for n in range(10)])
        shown = tags_service.tags_by_key(environment, [first])[first]
        assert len(shown) == 25
        client = _client(user, environment)
        url = f"{_base(environment)}scenarios/{first}/"

        for refused_tags in ([*shown, "extra"], [*shown[1:], "extra"]):
            refused = client.put(url, {"tags": refused_tags}, format="json")
            assert refused.status_code == 400, refused.content
            assert refused.json()["message"] == "A scenario can have at most 20 tags"
        assert tags_service.tags_by_key(environment, [first]) == {first: shown}

        removed = client.put(url, {"tags": shown[1:]}, format="json")

        assert removed.status_code == 200, removed.content
        assert tags_service.tags_by_key(environment, [first]) == {first: shown[1:]}
        with pytest.raises(HostedHarnessError):
            tags_service.change_tags(environment, [first], add=["extra"])

    def test_tags_by_key_normalizes_stored_label_tags_to_match_environment_tags(
        self, environment
    ):
        first = _keys(environment)[0]
        self._label(
            environment,
            first,
            tags=[" billing ", "", "   ", 42, "billing", "priority"],
        )

        assert tags_service.tags_by_key(environment, [first]) == {
            first: ["billing", "priority"]
        }
        assert tags_service.environment_tags(environment) == ["billing", "priority"]
