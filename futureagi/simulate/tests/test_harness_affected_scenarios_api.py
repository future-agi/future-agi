import pytest

from accounts.models import Organization
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.serializers.harness_environment import (
    HarnessCapabilityCasePageSerializer,
    HarnessCapabilitySelectionReportSerializer,
)
from simulate.services import harness_readiness
from simulate.services.harness_readiness import selection
from simulate.services.harness_tool_reach import blocked_tools
from simulate.tests.test_harness_affected_scenarios import (
    LOOKUP_KEYS,
    REFUND_KEYS,
    _proved_on,
    _suite,
    _ten,
    _ten_certified,
)
from simulate.tests.test_harness_readiness import (
    BASE,
    PRODUCTION_ONLY,
    _built,
    _certify,
    _environment,
    _rows,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    scheduled as scheduled,
)
from simulate.tests.test_harness_readiness import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]


def _get(auth_client, environment_id, path="capabilities", **params):
    return auth_client.get(f"{BASE}/{environment_id}/{path}/", params)


def _post(auth_client, environment_id, **body):
    return auth_client.post(
        f"{BASE}/{environment_id}/capabilities/", body, format="json"
    )


class TestApi:
    def test_viewer_can_read_selected_readiness_but_cannot_run(
        self, user, organization, workspace, storage
    ):
        environment = _ten_certified(user, workspace, storage, "viewer-selection")
        viewer = _viewer_client(organization, workspace)
        selection = {"scenario_ids": [LOOKUP_KEYS[0]], "trials": 1}

        report = _post(viewer, environment.id, **selection)
        assert report.status_code == 200, report.content
        assert report.json()["selection"]["excluded"]["count"] == 9

        run = viewer.post(f"{BASE}/{environment.id}/run/", selection, format="json")
        assert run.status_code == 403, run.content
        assert run.json()["code"] == "viewer_read_only"

    def test_post_selection_matches_get(self, user, workspace, storage, auth_client):
        environment = _ten_certified(user, workspace, storage, "as-api-post")
        _built(environment, contract=PRODUCTION_ONLY)
        keys = [REFUND_KEYS[0], LOOKUP_KEYS[0], LOOKUP_KEYS[1]]

        got = _get(auth_client, environment.id, keys=keys, trials=2)
        posted = _post(auth_client, environment.id, scenario_ids=keys, trials=2)

        assert got.status_code == posted.status_code == 200, posted.content
        assert got.json()["selection"] == posted.json()["selection"]
        assert got.json()["selection"]["blocked"] == 1
        assert got.json()["selection"]["suite_total"] == 10
        assert got.json()["selection"]["excluded"]["count"] == 7
        assert [row["affected"] for row in got.json()["rows"]] == [
            row["affected"] for row in posted.json()["rows"]
        ]
        contract = HarnessCapabilitySelectionReportSerializer(data=posted.json())
        assert contract.is_valid(), contract.errors

    def test_cases_page_by_number(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        environment = _environment(user, workspace, storage, "as-api-cases")
        _suite(environment, _ten(), numbers=[10, 3, 7, 1, 2, 4, 5, 6, 8, 9])
        _certify(environment, storage)
        _built(environment, contract=PRODUCTION_ONLY)
        monkeypatch.setattr(selection, "PAGE_SIZE", 3)

        first = _get(
            auth_client, environment.id, "capabilities/cases", bucket="blocked"
        )
        second = _get(
            auth_client,
            environment.id,
            "capabilities/cases",
            bucket="blocked",
            cursor=first.json()["next"],
        )

        assert first.status_code == 200, first.content
        assert [one["number"] for one in first.json()["items"]] == [1, 3, 7]
        assert first.json()["next"] == "7"
        assert [one["key"] for one in second.json()["items"]] == [REFUND_KEYS[0]]
        assert second.json()["next"] is None
        item = first.json()["items"][0]
        assert item == {
            "key": REFUND_KEYS[3],
            "number": 1,
            "name": REFUND_KEYS[3],
            "persona": f"caller of {REFUND_KEYS[3]}",
            "by": ["tool_routing"],
        }
        by_row = _get(
            auth_client, environment.id, "capabilities/cases", row="tool_routing"
        )
        assert len(by_row.json()["items"]) == 3
        contract = HarnessCapabilityCasePageSerializer(data=first.json())
        assert contract.is_valid(), contract.errors

    def test_memberless_suite_pages_in_document_order(
        self, user, workspace, storage, auth_client
    ):
        environment = _environment(user, workspace, storage, "as-api-memberless")
        _suite(environment, _ten(), members=False)
        _certify(environment, storage)

        page = _get(auth_client, environment.id, "capabilities/cases").json()

        assert [(one["number"], one["key"]) for one in page["items"]] == list(
            enumerate(REFUND_KEYS + LOOKUP_KEYS, start=1)
        )

    @pytest.mark.parametrize(
        ("scenario_ids", "code"),
        [
            ([], "scenario_selection_empty"),
            ([LOOKUP_KEYS[0], LOOKUP_KEYS[0]], "scenario_selection_duplicate"),
            ([LOOKUP_KEYS[0], "never-written"], "scenario_selection_unknown"),
        ],
    )
    def test_selection_refused_with_the_run_routes_codes(
        self, user, workspace, storage, auth_client, scenario_ids, code
    ):
        environment = _ten_certified(user, workspace, storage, f"as-api-{code}")

        posted = _post(auth_client, environment.id, scenario_ids=scenario_ids)

        assert posted.status_code == 400, posted.content
        assert posted.json()["error"] == code
        if scenario_ids:
            got = _get(auth_client, environment.id, keys=scenario_ids)
            assert got.json()["error"] == code

    def test_foreign_suite_version_is_not_pickable(
        self, user, workspace, storage, auth_client
    ):
        environment = _ten_certified(user, workspace, storage, "as-api-foreign")
        other = _environment(user, workspace, storage, "as-api-foreign-other")

        for response in (
            _post(
                auth_client,
                environment.id,
                scenario_ids=[LOOKUP_KEYS[0]],
                suite_version_id=str(other.suite_version_id),
            ),
            _get(
                auth_client,
                environment.id,
                "capabilities/cases",
                suite_version_id=other.suite_version_id,
            ),
        ):
            assert response.status_code == 422, response.content
            assert response.json()["error"] == "version_not_pickable"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("get", "capabilities"),
            ("post", "capabilities"),
            ("get", "capabilities/cases"),
        ],
    )
    def test_another_organizations_environment_is_not_found(
        self, user, workspace, storage, auth_client, method, path
    ):
        environment = _ten_certified(
            user, workspace, storage, f"as-api-org-{method}-{path.replace('/', '-')}"
        )
        other = Organization.objects.create(name="Other org for capabilities")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            organization=other
        )

        response = (
            _post(auth_client, environment.id, scenario_ids=[LOOKUP_KEYS[0]])
            if method == "post"
            else _get(auth_client, environment.id, path)
        )

        assert response.status_code == 404, response.content


def _redirected(environment):
    """E2: the environment version after the refund tool is pointed at the test world."""
    version = environment.environment_version
    documents = dict(version.documents)
    documents["contract"] = {
        "tools": [{"name": "issue_refund"}],
        "tool_entrypoints": [
            {"tool": "issue_refund", "mode": "service", "service": "tools-api"}
        ],
    }
    return HarnessEnvironmentVersion.no_workspace_objects.create(
        job=environment,
        organization_id=version.organization_id,
        workspace_id=version.workspace_id,
        version_number=2,
        status="active",
        origin=version.origin,
        hash="sha256:" + "e" * 64,
        hash_kind=version.hash_kind,
        archive_object_key=version.archive_object_key,
        archive_layout=version.archive_layout,
        archive_sha256=version.archive_sha256,
        archive_size=version.archive_size,
        parent=version,
        documents=documents,
        agent_version_id=version.agent_version_id,
    )


class TestDoneWhen:
    def test_refund_tool_to_production_blocks_four_then_none_after_redirect(
        self, user, workspace, storage, auth_client
    ):
        """An agent whose refund tool reaches production: tool routing is Blocked with
        4 of 10 cases affected, the 4 named with the fix; after the tool is redirected
        and the pair certified, none are, and no run starts."""
        environment = _ten_certified(user, workspace, storage, "as-done-when")
        _built(environment, contract=PRODUCTION_ONLY)
        jobs = HostedHarnessJob.no_workspace_objects.count()

        before = _get(auth_client, environment.id).json()

        routing = _rows(before)["tool_routing"]
        assert routing["status"] == "blocked"
        assert routing["affected"] == {
            "count": 4,
            "of": 10,
            "keys": REFUND_KEYS,
            "truncated": False,
        }
        assert routing["fix"]["action"] == (
            "Upload a new agent version that serves issue_refund from its tools service, or remove it"
        )
        assert before["selection"]["blocked"] == 4

        e2 = _redirected(environment)
        e2_pairing = harness_readiness.resolve_pairing(
            environment, environment_version_id=e2.id
        )
        _certify(
            environment,
            storage,
            pairing=e2_pairing,
        )
        # A validation of the new pairing certifies it and proves its cases.
        _proved_on(environment, e2)
        assert blocked_tools(environment, e2_pairing) == []
        after = _get(auth_client, environment.id, environment_version_id=e2.id).json()

        routing = _rows(after)["tool_routing"]
        assert routing["status"] == "supported"
        assert routing["affected"] == {
            "count": 0,
            "of": 10,
            "keys": [],
            "truncated": False,
        }
        assert (after["selection"]["blocked"], after["selection"]["eligible"]) == (
            0,
            10,
        )
        assert HostedHarnessJob.no_workspace_objects.count() == jobs


class TestRunHoldBackApi:
    def test_the_run_answer_and_the_run_read_name_the_held_back_cases(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        from simulate.serializers.harness_job import HarnessRunCreateResponseSerializer

        monkeypatch.setattr(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        environment = _ten_certified(user, workspace, storage, "hb-api")
        _built(environment, contract=PRODUCTION_ONLY)

        response = auth_client.post(
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": REFUND_KEYS + LOOKUP_KEYS, "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hb-api-run",
        )

        assert response.status_code == 202, response.content
        body = response.json()
        HarnessRunCreateResponseSerializer(data=body).is_valid(raise_exception=True)
        assert body["selection"]["held_back"]["keys"] == REFUND_KEYS
        assert (body["selection"]["running"], body["total_calls"]) == (6, 6)
        assert (
            body["selection"]["suite_total"],
            body["selection"]["excluded"]["count"],
        ) == (10, 0)
        header = auth_client.get(
            f"/simulate/v3/test-executions/{body['test_execution_id']}/calls/"
        ).json()["execution"]
        assert header["readiness_selection"] == body["selection"]

    def _run_all(self, auth_client, environment, key, **body):
        return auth_client.post(
            f"{BASE}/{environment.id}/run/",
            {"trials": 1, **body},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_a_run_without_scenario_ids_runs_the_whole_suite_as_a_listed_run_would(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        """Run all: no keys from the client, so no cap on how many it can list.

        The server resolves the suite and plans, holds back and creates the run
        exactly as for the same keys sent by name.
        """
        monkeypatch.setattr(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        listed_env = _ten_certified(user, workspace, storage, "all-listed")
        _built(listed_env, contract=PRODUCTION_ONLY)
        all_env = _ten_certified(user, workspace, storage, "all-resolved")
        _built(all_env, contract=PRODUCTION_ONLY)

        everything = REFUND_KEYS + LOOKUP_KEYS
        listed = self._run_all(
            auth_client, listed_env, "all-listed", scenario_ids=everything
        )
        resolved = self._run_all(auth_client, all_env, "all-resolved")

        assert listed.status_code == 202, listed.content
        assert resolved.status_code == 202, resolved.content
        for body in (listed.json(), resolved.json()):
            assert body["selection"]["held_back"]["keys"] == REFUND_KEYS
            assert (body["selection"]["running"], body["total_calls"]) == (6, 6)
            assert body["selection"]["suite_total"] == 10

    def test_an_empty_list_is_still_refused_and_the_resolved_suite_keeps_the_run_budget(
        self, user, workspace, storage, auth_client, monkeypatch, settings
    ):
        """An empty list stays a mistake, never "everything".

        The per-run budget (scenarios x trials) applies to the suite the server
        resolves as it does to a list.
        """
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        environment = _ten_certified(user, workspace, storage, "all-budget")

        empty = self._run_all(auth_client, environment, "all-empty", scenario_ids=[])
        settings.HARNESS_MAX_EXECUTIONS_PER_RUN = 5
        too_large = self._run_all(auth_client, environment, "all-budget")

        assert empty.status_code == 400, empty.content
        assert too_large.status_code == 400, too_large.content
        assert too_large.json()["error"] == "run_too_large"

    def test_all_run_keys_is_the_suite_in_order_without_the_hidden_cases(
        self, user, workspace, storage
    ):
        from simulate.services.hosted_harness import all_run_keys

        environment = _ten_certified(user, workspace, storage, "all-keys")

        assert all_run_keys(environment) == REFUND_KEYS + LOOKUP_KEYS
        hidden = REFUND_KEYS[:2]
        assert all_run_keys(environment, hidden=hidden) == REFUND_KEYS[2:] + LOOKUP_KEYS

    def test_every_case_blocked_answers_409_with_the_reasons(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        environment = _ten_certified(user, workspace, storage, "hb-api-all")
        _built(environment, contract=PRODUCTION_ONLY)

        response = auth_client.post(
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": REFUND_KEYS, "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hb-api-all",
        )

        assert response.status_code == 409, response.content
        body = response.json()
        assert body["error"] == "all_cases_blocked"
        assert body["selection"]["held_back"]["by"] == {"tool_routing": 4}

    def test_a_case_certifying_dropped_is_held_back_and_the_rest_run(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        """Run all names every key of the suite, so one dropped case must not refuse
        the whole run."""
        monkeypatch.setattr(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        environment = _ten_certified(
            user,
            workspace,
            storage,
            "hb-api-dropped",
            warnings=[{"code": "scenario_dropped", "keys": [LOOKUP_KEYS[0]]}],
        )
        _built(environment)

        response = auth_client.post(
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": REFUND_KEYS + LOOKUP_KEYS, "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hb-api-dropped",
        )

        assert response.status_code == 202, response.content
        body = response.json()
        assert body["selection"]["held_back"]["keys"] == [LOOKUP_KEYS[0]]
        assert body["selection"]["held_back"]["by"] == {"scenario_dropped": 1}
        assert (body["selection"]["running"], body["total_calls"]) == (9, 9)

    def test_a_case_dropped_because_it_grades_nothing_is_held_back_not_refused(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        """Certification drops a case exactly when none of its sub-goals is in the
        catalogue, so a real drop also grades nothing: Run all still sends the rest."""
        monkeypatch.setattr(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        environment = _ten_certified(
            user,
            workspace,
            storage,
            "hb-api-real-drop",
            warnings=[{"code": "scenario_dropped", "keys": [LOOKUP_KEYS[0]]}],
        )
        member = HarnessSuiteMember.no_workspace_objects.get(
            suite_version=environment.suite_version, scenario_key=LOOKUP_KEYS[0]
        )
        member.content = {**member.content, "sub_goals": ["no_longer_in_catalogue"]}
        member.save(update_fields=["content"])
        _built(environment)

        response = auth_client.post(
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": REFUND_KEYS + LOOKUP_KEYS, "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hb-api-real-drop",
        )

        assert response.status_code == 202, response.content
        body = response.json()
        assert body["selection"]["held_back"]["keys"] == [LOOKUP_KEYS[0]]
        assert (body["selection"]["running"], body["total_calls"]) == (9, 9)

    def test_only_dropped_cases_answer_409_naming_certification(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        monkeypatch.setattr(
            "simulate.services.harness_usage.require_harness_call_usage",
            lambda *args, **kwargs: None,
        )
        environment = _ten_certified(
            user,
            workspace,
            storage,
            "hb-api-dropped-all",
            warnings=[{"code": "scenario_dropped", "keys": [LOOKUP_KEYS[0]]}],
        )
        _built(environment)

        response = auth_client.post(
            f"{BASE}/{environment.id}/run/",
            {"scenario_ids": [LOOKUP_KEYS[0]], "trials": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY="hb-api-dropped-all",
        )

        assert response.status_code == 409, response.content
        body = response.json()
        assert body["error"] == "all_cases_blocked"
        assert (
            "Certification: dropped when these versions were checked" in body["message"]
        )
