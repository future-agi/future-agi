"""
API tests for GET /simulate/run-tests/ (RunTestListView).
"""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import (
    AgentDefinition,
    CallExecution,
    ChatMessageModel,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.models.agent_version import AgentVersion


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def prompt_template(db, organization, workspace):
    return PromptTemplate.objects.create(
        name="Test prompt template",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def prompt_version_v10(db, prompt_template):
    # template_version is a CharField on the model — the response serializer
    # must accept any string, not just numeric values.
    return PromptVersion.objects.create(
        original_template=prompt_template,
        template_version="v10",
    )


@pytest.fixture
def scenario_with_prompt_version(
    db,
    organization,
    workspace,
    agent_definition,
    prompt_template,
    prompt_version_v10,
):
    return Scenarios.objects.create(
        name="Scenario linked to v10 prompt version",
        source="seed",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        source_type=Scenarios.SourceTypes.AGENT_DEFINITION,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        prompt_template=prompt_template,
        prompt_version=prompt_version_v10,
    )


@pytest.fixture
def run_test_with_v10_scenario(
    db,
    organization,
    workspace,
    agent_definition,
    scenario_with_prompt_version,
):
    run_test = RunTest.objects.create(
        name="Run test referencing v10-prompt scenario",
        organization=organization,
        workspace=workspace,
        agent_definition=agent_definition,
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
    )
    run_test.scenarios.set([scenario_with_prompt_version])
    return run_test


@pytest.fixture
def word_count_eval_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="word_count_contract",
        description="Word count contract template",
        organization=organization,
        workspace=workspace,
        config={
            "required_keys": ["text"],
            "optional_keys": [],
            "output": "Pass/Fail",
            "eval_type_id": "word_count_in_range",
            "function_params_schema": {
                "min_words": {
                    "type": "integer",
                    "required": True,
                    "default": 1,
                    "minimum": 0,
                },
                "max_words": {
                    "type": "integer",
                    "required": True,
                    "default": 20,
                    "minimum": 1,
                },
            },
            "config": {},
        },
        eval_tags=["api-contract"],
    )


@pytest.fixture
def char_count_eval_template(db, organization, workspace):
    """Second template for testing template switches."""
    return EvalTemplate.objects.create(
        name="char_count_contract",
        description="Character count contract template",
        organization=organization,
        workspace=workspace,
        config={
            "required_keys": ["content"],
            "optional_keys": [],
            "output": "Pass/Fail",
            "eval_type_id": "char_count_in_range",
            "function_params_schema": {
                "min_chars": {
                    "type": "integer",
                    "required": True,
                    "default": 10,
                    "minimum": 0,
                },
                "max_chars": {
                    "type": "integer",
                    "required": True,
                    "default": 100,
                    "minimum": 1,
                },
            },
            "config": {},
        },
        eval_tags=["api-contract"],
    )


@pytest.mark.integration
@pytest.mark.api
class TestRunTestListPromptVersionRegression:
    def test_list_succeeds_when_scenario_prompt_version_is_non_numeric(
        self, auth_client, run_test_with_v10_scenario
    ):
        response = auth_client.get("/simulate/run-tests/?page=1&limit=25&search=")

        assert response.status_code == status.HTTP_200_OK, response.content

        body = response.json()
        run_test = next(
            r for r in body["results"] if r["id"] == str(run_test_with_v10_scenario.id)
        )
        scenario = run_test["scenarios_detail"][0]
        assert scenario["prompt_version_detail"]["template_version"] == "v10"


def _link_harness_job(run_test):
    """Link the run test to a harness job, as registering an environment's
    scenarios does; only then is it a harness run."""
    HostedHarnessJob.no_workspace_objects.create(
        organization=run_test.organization,
        workspace=run_test.workspace,
        run_id=uuid4(),
        idempotency_key=f"list-regradable-{uuid4()}",
        request_digest=f"sha256:{'0' * 64}",
        schema_version="1.4",
        payload={},
        state=HostedHarnessJob.State.COMPLETED,
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
    )


@pytest.mark.integration
@pytest.mark.api
class TestRunTestListRegradableLookup:
    """A full run-test list page asks whether its run tests are harness runs
    once for the whole page, not once per run test."""

    @staticmethod
    def _three_run_tests(organization, workspace, agent_definition, **fields):
        """Three run tests, each with one per-scenario claim; only the first
        is a harness run, so only its claim can't be graded again."""
        claim_template = EvalTemplate.objects.create(
            name=f"claim_list_{uuid4().hex[:8]}",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="user",
            organization=organization,
        )
        expected = {}
        for index in range(3):
            run_test = RunTest.objects.create(
                name=f"List regradable {index}",
                organization=organization,
                workspace=workspace,
                agent_definition=agent_definition,
                **fields,
            )
            claim = SimulateEvalConfig.objects.create(
                name=f"claim {index}",
                eval_template=claim_template,
                run_test=run_test,
                mapping={},
            )
            if index == 0:
                _link_harness_job(run_test)
            expected[str(claim.id)] = index != 0
        return expected

    @staticmethod
    def _harness_job_queries(queries):
        return [
            q["sql"]
            for q in queries.captured_queries
            if '"simulate_hosted_harness_job"' in q["sql"]
        ]

    @staticmethod
    def _regradable_by_config(run_tests):
        return {
            item["id"]: item["regradable"]
            for run_test in run_tests
            for item in run_test["simulate_eval_configs_detail"]
        }

    @pytest.mark.parametrize(
        "url",
        ["/simulate/run-tests/?page=1&limit=25", "/simulate/api/run-tests/?page=1"],
        ids=["run-tests", "api-run-tests"],
    )
    def test_a_full_list_page_looks_up_harness_runs_once(
        self, url, auth_client, organization, workspace, agent_definition
    ):
        expected = self._three_run_tests(
            organization,
            workspace,
            agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        with CaptureQueriesContext(connection) as queries:
            response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.content
        job_queries = self._harness_job_queries(queries)
        assert len(job_queries) == 1, job_queries
        assert self._regradable_by_config(response.json()["results"]) == expected

    def test_the_prompt_simulation_list_looks_up_harness_runs_once(
        self, auth_client, organization, workspace, agent_definition, prompt_template
    ):
        expected = self._three_run_tests(
            organization,
            workspace,
            agent_definition,
            source_type=RunTest.SourceTypes.PROMPT,
            prompt_template=prompt_template,
        )

        with CaptureQueriesContext(connection) as queries:
            response = auth_client.get(
                f"/simulate/prompt-templates/{prompt_template.id}/simulations/"
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        job_queries = self._harness_job_queries(queries)
        assert len(job_queries) == 1, job_queries
        results = response.json()["result"]["results"]
        assert self._regradable_by_config(results) == expected


@pytest.mark.integration
@pytest.mark.api
class TestRunTestRuntimeContracts:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "url",
        ["/simulate/run-tests/", "/simulate/api/run-tests/"],
    )
    @pytest.mark.parametrize("summary", ["true", "false"])
    def test_list_filters_agent_types_before_pagination(
        self,
        auth_client,
        organization,
        workspace,
        run_test_with_v10_scenario,
        prompt_template,
        url,
        summary,
    ):
        text = run_test_with_v10_scenario
        voice_agent = AgentDefinition.objects.create(
            agent_name="Voice agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        prompt = RunTest.objects.create(
            name="Prompt simulation",
            source_type=RunTest.SourceTypes.PROMPT,
            prompt_template=prompt_template,
            organization=organization,
            workspace=workspace,
        )
        voice = RunTest.objects.create(
            name="Voice simulation",
            agent_definition=voice_agent,
            organization=organization,
            workspace=workspace,
        )
        RunTest.objects.create(
            name="Archived prompt simulation",
            source_type=RunTest.SourceTypes.PROMPT,
            prompt_template=prompt_template,
            organization=organization,
            workspace=workspace,
            deleted=True,
        )
        agent_only = {"agent_type": "text", "simulation_type": "agent_definition"}
        prompt_only = {"agent_type": "text", "simulation_type": "prompt"}
        cases = [
            ({}, [text, prompt, voice], 3),
            ({"agent_type": "voice"}, [voice], 1),
            ({"agent_type": "text"}, [text, prompt], 2),
            ({"agent_type": "text", "page": 2, "limit": 1}, [text], 2),
            ({"agent_type": "text", "search": "simulation"}, [prompt], 1),
            (agent_only, [text], 1),
            ({**prompt_only, "prompt_template_id": prompt_template.id}, [prompt], 1),
            ({**prompt_only, "prompt_template_id": uuid4()}, [], 0),
        ]
        for params, expected, count in cases:
            response = auth_client.get(url, {"summary": summary, **params})
            assert response.status_code == status.HTTP_200_OK, response.content
            body = response.json()
            assert body["count"] == count
            assert {row["id"] for row in body["results"]} == {
                str(run.id) for run in expected
            }

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "url",
        ["/simulate/run-tests/", "/simulate/api/run-tests/"],
    )
    @pytest.mark.parametrize(
        ("definition_type", "voice_status", "unpinned_type"),
        [("text", "active", "voice"), ("voice", "draft", "text")],
    )
    def test_list_filters_by_the_resolved_agent_version(
        self,
        auth_client,
        organization,
        workspace,
        url,
        definition_type,
        voice_status,
        unpinned_type,
    ):
        agent = AgentDefinition.objects.create(
            agent_name="Versioned agent",
            agent_type=definition_type,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        target = {
            "agent_definition": agent,
            "organization": organization,
            "workspace": workspace,
        }
        expected_ids: dict[str, set[str]] = {"voice": set(), "text": set()}
        versions = [
            ("draft", {"description": "Initial version"}, definition_type),
            (voice_status, {"agent_type": "voice"}, "voice"),
            ("draft", {"agent_type": "text"}, "text"),
        ]
        for number, (version_status, snapshot, expected) in enumerate(versions, 1):
            version = AgentVersion.objects.create(
                **target,
                version_number=number,
                status=version_status,
                configuration_snapshot=snapshot,
            )
            pinned = RunTest.objects.create(
                **target,
                name=f"Pinned version {number}",
                agent_version=version,
            )
            expected_ids[expected].add(str(pinned.id))
        unpinned = RunTest.objects.create(**target, name="Current version")
        expected_ids[unpinned_type].add(str(unpinned.id))

        for agent_type, ids in expected_ids.items():
            params = {"agent_type": agent_type, "summary": "true"}
            response = auth_client.get(url, params)
            assert response.status_code == status.HTTP_200_OK, response.content
            body = response.json()
            assert body["count"] == len(ids)
            assert {row["id"] for row in body["results"]} == ids

    @pytest.mark.parametrize("value", ["chat", ""])
    def test_list_rejects_unsupported_agent_type(self, auth_client, value):
        response = auth_client.get("/simulate/run-tests/", {"agent_type": value})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "agent_type" in response.json()["details"]

    def test_list_rejects_unknown_query_param(self, auth_client):
        response = auth_client.get("/simulate/run-tests/?page=1&legacyPageSize=25")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacyPageSize"] == ["Unknown field."]

    def test_legacy_run_test_list_rejects_unknown_query_param(self, auth_client):
        response = auth_client.get("/simulate/api/run-tests/?page=1&legacyPageSize=25")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacyPageSize"] == ["Unknown field."]

    def test_summary_list_returns_only_bounded_list_card_fields(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        SimulateEvalConfig.objects.create(
            name="Summary eval",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            model="turing_small",
            status="completed",
        )

        response = auth_client.get("/simulate/run-tests/?page=1&limit=50&summary=true")

        assert response.status_code == status.HTTP_200_OK, response.content
        item = next(
            result
            for result in response.json()["results"]
            if result["id"] == str(run_test_with_v10_scenario.id)
        )
        assert set(item) == {
            "id",
            "name",
            "source_type",
            "source_type_display",
            "agent_definition_detail",
            "scenarios_detail",
            "evals_detail",
            "last_run_at",
        }
        assert set(item["agent_definition_detail"]) == {
            "id",
            "agent_name",
            "agent_type",
            "provider",
            "contact_number",
        }
        assert item["scenarios_detail"][0]["dataset_rows"] == 0
        assert item["evals_detail"][0]["model_type"] == "turing_small"
        assert "agent_version" not in item
        assert "simulate_eval_configs_detail" not in item

    def test_summary_list_stays_within_guard_when_full_nested_fields_do_not(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
        agent_definition,
        monkeypatch,
    ):
        from simulate.views import run_test as run_test_view

        agent_definition.description = "a" * 10_000
        agent_definition.save(update_fields=["description"])
        scenario_with_prompt_version.source = "s" * 10_000
        scenario_with_prompt_version.save(update_fields=["source"])
        monkeypatch.setattr(
            run_test_view,
            "_RUN_TEST_READ_MAX_RESPONSE_UNITS",
            20_000,
        )

        summary_response = auth_client.get(
            "/simulate/run-tests/?page=1&limit=50&summary=true"
        )
        full_response = auth_client.get("/simulate/run-tests/?page=1&limit=50")

        assert summary_response.status_code == status.HTTP_200_OK, (
            summary_response.content
        )
        assert full_response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_create_accepts_declared_agent_version_field(
        self, auth_client, agent_definition, scenario_with_prompt_version
    ):
        agent_version = agent_definition.create_version(
            description="Runtime contract version",
            commit_message="Test version",
            status=AgentVersion.StatusChoices.ACTIVE,
        )

        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Runtime Contract Run",
                "agent_definition_id": str(agent_definition.id),
                "agent_version": str(agent_version.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        run_test = RunTest.objects.get(id=response.json()["id"])
        assert run_test.agent_version_id == agent_version.id

    def _create_latency_eval_template(self, eval_id: int) -> EvalTemplate:
        return EvalTemplate.objects.create(
            name=f"latency-check-{eval_id}",
            eval_id=eval_id,
            config={
                "required_keys": ["text"],
                "function_params_schema": {
                    "max_latency_ms": {
                        "type": "number",
                        "required": True,
                        "default": None,
                        "minimum": 0,
                    }
                },
            },
        )

    def test_create_rejects_missing_required_function_param(
        self, auth_client, agent_definition, scenario_with_prompt_version
    ):
        template = self._create_latency_eval_template(99011)
        run_count_before = RunTest.objects.count()
        eval_count_before = SimulateEvalConfig.objects.count()

        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Missing Function Param Run",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
                "evaluations_config": [
                    {
                        "name": "Latency Check",
                        "template_id": str(template.id),
                        "mapping": {"text": "col"},
                        "config": {
                            "mapping": {"text": "col"},
                            "config": {},
                            "reasonColumn": True,
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "max_latency_ms is required" in response.content.decode()
        assert RunTest.objects.count() == run_count_before
        assert SimulateEvalConfig.objects.count() == eval_count_before

    def test_create_stores_function_params_from_config(
        self, auth_client, agent_definition, scenario_with_prompt_version
    ):
        template = self._create_latency_eval_template(99012)

        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Valid Function Param Run",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
                "evaluations_config": [
                    {
                        "name": "Latency Check",
                        "template_id": str(template.id),
                        "mapping": {"text": "col"},
                        "config": {
                            "mapping": {"text": "col"},
                            "config": {},
                            "params": {"max_latency_ms": 2000},
                            "reasonColumn": True,
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        eval_cfg = SimulateEvalConfig.objects.get(
            run_test_id=response.json()["id"],
            eval_template=template,
        )
        assert eval_cfg.config["params"] == {"max_latency_ms": 2000.0}

    def test_create_rejects_unknown_function_param(
        self, auth_client, agent_definition, scenario_with_prompt_version
    ):
        template = self._create_latency_eval_template(99013)
        run_count_before = RunTest.objects.count()
        eval_count_before = SimulateEvalConfig.objects.count()

        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Unknown Function Param Run",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
                "evaluations_config": [
                    {
                        "name": "Latency Check",
                        "template_id": str(template.id),
                        "mapping": {"text": "col"},
                        "config": {
                            "mapping": {"text": "col"},
                            "config": {},
                            "params": {"bogus": 1},
                            "reasonColumn": True,
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert RunTest.objects.count() == run_count_before
        assert SimulateEvalConfig.objects.count() == eval_count_before

    def test_create_persists_request_workspace(
        self, auth_client, agent_definition, scenario_with_prompt_version, workspace
    ):
        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Runtime Contract Workspace Run",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        run_test = RunTest.objects.get(id=response.json()["id"])
        assert run_test.workspace_id == workspace.id

    def test_create_uses_active_org_not_legacy_user_fk(
        self, auth_client, user, agent_definition, scenario_with_prompt_version
    ):
        from accounts.models import Organization

        # agent_definition + scenario live in the active org (auth_client's
        # org). Point the user's legacy FK at a *different* org to mimic a
        # multi-org user operating outside their primary/legacy organization.
        legacy_primary_org = Organization.objects.create(name="Legacy Primary Org")
        user.organization = legacy_primary_org
        user.save(update_fields=["organization"])

        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Multi-org Active Org Run",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        run_test = RunTest.objects.get(id=response.json()["id"])
        assert run_test.organization_id == agent_definition.organization_id

    def test_create_uses_active_org_for_eval_config_ids(
        self,
        auth_client,
        user,
        organization,
        workspace,
        agent_definition,
        scenario_with_prompt_version,
    ):
        from accounts.models import Organization

        seed_run_test = RunTest.objects.create(
            name="Seed run test for eval config",
            organization=organization,
            workspace=workspace,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
            agent_definition=agent_definition,
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="Active-org eval config",
            eval_template=EvalTemplate.objects.create(
                name="Reusable template",
                eval_id=99001,
                config={},
            ),
            run_test=seed_run_test,
            model="turing_small",
            error_localizer=False,
        )

        legacy_primary_org = Organization.objects.create(name="Legacy Primary Org")
        user.organization = legacy_primary_org
        user.save(update_fields=["organization"])

        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Multi-org run using eval_config from active org",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
                "eval_config_ids": [str(eval_config.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        run_test = RunTest.objects.get(id=response.json()["id"])
        assert run_test.organization_id == agent_definition.organization_id

    def test_prompt_simulation_create_uses_active_org_not_legacy_user_fk(
        self,
        auth_client,
        user,
        prompt_template,
        prompt_version_v10,
        scenario_with_prompt_version,
    ):
        from accounts.models import Organization

        legacy_primary_org = Organization.objects.create(name="Legacy Primary Org")
        user.organization = legacy_primary_org
        user.save(update_fields=["organization"])

        response = auth_client.post(
            f"/simulate/prompt-templates/{prompt_template.id}/simulations/",
            {
                "name": "Multi-org Prompt Simulation",
                "prompt_version_id": str(prompt_version_v10.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        run_test = RunTest.objects.get(id=response.json()["result"]["id"])
        assert run_test.organization_id == prompt_template.organization_id

    def test_create_rejects_unknown_body_field(
        self, auth_client, agent_definition, scenario_with_prompt_version
    ):
        response = auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": "Unknown Field Run",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario_with_prompt_version.id)],
                "legacy_extra": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_update_rejects_unknown_body_field(
        self, auth_client, run_test_with_v10_scenario
    ):
        response = auth_client.patch(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/",
            {"name": "Updated", "legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_execute_rejects_unknown_body_field(
        self, auth_client, run_test_with_v10_scenario
    ):
        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/execute/",
            {"legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_call_execution_list_rejects_unknown_query_param(self, auth_client):
        response = auth_client.get("/simulate/api/call-executions/?legacyPageSize=25")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacyPageSize"] == ["Unknown field."]

    def test_test_execution_detail_rejects_unknown_query_param(self, auth_client):
        response = auth_client.get(f"/simulate/test-executions/{uuid4()}/?legacy=1")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy"] == ["Unknown field."]

    def test_call_execution_status_update_rejects_unknown_body_field(self, auth_client):
        response = auth_client.patch(
            f"/simulate/call-executions/{uuid4()}/",
            {"status": "failed", "legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_call_execution_status_update_sanitizes_failed_ended_reason(
        self, auth_client, run_test_with_v10_scenario, scenario_with_prompt_version
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.PENDING,
            total_scenarios=1,
        )
        call_execution = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.PENDING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        raw_reason = "raw stack trace with implementation details"

        response = auth_client.patch(
            f"/simulate/call-executions/{call_execution.id}/",
            {"status": "failed", "ended_reason": raw_reason},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["status"] == CallExecution.CallStatus.FAILED
        assert response.json()["ended_reason"] == "Error processing simulation"
        assert raw_reason not in str(response.content)
        call_execution.refresh_from_db()
        assert call_execution.ended_reason == "Error processing simulation"

    def test_components_update_rejects_unknown_body_field(self, auth_client):
        response = auth_client.patch(
            f"/simulate/run-tests/{uuid4()}/components/",
            {"legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_add_eval_configs_rejects_unknown_body_field(self, auth_client):
        response = auth_client.post(
            f"/simulate/run-tests/{uuid4()}/eval-configs/",
            {"evaluations_config": [], "legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_update_eval_config_rejects_unknown_body_field(self, auth_client):
        response = auth_client.post(
            f"/simulate/run-tests/{uuid4()}/eval-configs/{uuid4()}/update/",
            {"legacy_extra": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy_extra"] == ["Unknown field."]

    def test_eval_config_create_structure_and_update_roundtrip(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        create_response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/",
            {
                "evaluations_config": [
                    {
                        "template_id": str(word_count_eval_template.id),
                        "name": "word_count_initial",
                        "mapping": {"text": "transcript"},
                        "config": {
                            "params": {"min_words": "2", "max_words": "8"},
                            "run_config": {"pass_threshold": 0.7},
                        },
                        "filters": [
                            {
                                "column_id": "status",
                                "filter_config": {
                                    "filter_type": "text",
                                    "filter_op": "equals",
                                    "filter_value": "completed",
                                },
                            }
                        ],
                        "error_localizer": False,
                        "model": "turing_small",
                    }
                ]
            },
            format="json",
        )

        assert create_response.status_code == status.HTTP_201_CREATED, (
            create_response.content
        )
        eval_config_id = create_response.json()["created_eval_configs"][0]["id"]
        eval_config = SimulateEvalConfig.objects.get(id=eval_config_id)
        assert eval_config.run_test_id == run_test_with_v10_scenario.id
        assert eval_config.config["params"] == {"min_words": 2, "max_words": 8}
        assert eval_config.mapping == {"text": "transcript"}
        assert eval_config.filters[0]["filter_config"]["filter_op"] == "equals"

        structure_response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config_id}/get-structure/"
        )

        assert structure_response.status_code == status.HTTP_200_OK, (
            structure_response.content
        )
        structure = structure_response.json()["result"]["eval"]
        assert structure["id"] == eval_config_id
        assert structure["template_id"] == str(word_count_eval_template.id)
        assert structure["mapping"] == {"text": "transcript"}
        assert structure["params"] == {"min_words": 2, "max_words": 8}

        update_response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config_id}/update/",
            {
                "template_id": str(word_count_eval_template.id),
                "name": "word_count_updated",
                "mapping": {"text": "agent_output"},
                "config": {
                    "params": {"min_words": "3", "max_words": "12"},
                    "run_config": {"pass_threshold": 0.9},
                },
                "filters": [
                    {
                        "column_id": "status",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "not_equals",
                            "filter_value": "failed",
                        },
                    }
                ],
                "error_localizer": True,
                "model": "turing_large",
                "run": False,
            },
            format="json",
        )

        assert update_response.status_code == status.HTTP_200_OK, (
            update_response.content
        )
        eval_config.refresh_from_db()
        assert eval_config.name == "word_count_updated"
        assert eval_config.mapping == {"text": "agent_output"}
        assert eval_config.config["params"] == {"min_words": 3, "max_words": 12}
        assert eval_config.error_localizer is True
        assert eval_config.model == "turing_large"
        assert eval_config.eval_template_id == word_count_eval_template.id
        assert eval_config.filters[0]["filter_config"]["filter_op"] == "not_equals"

    def test_eval_config_create_rejects_other_workspace_template(
        self,
        auth_client,
        organization,
        user,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        other_workspace = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_template = EvalTemplate.objects.create(
            name="other_workspace_eval",
            description="Not visible from selected workspace",
            organization=organization,
            workspace=other_workspace,
            config=word_count_eval_template.config,
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/",
            {
                "evaluations_config": [
                    {
                        "template_id": str(other_template.id),
                        "name": "other_workspace_config",
                        "mapping": {"text": "transcript"},
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not SimulateEvalConfig.objects.filter(
            run_test=run_test_with_v10_scenario,
            name="other_workspace_config",
        ).exists()

    def test_eval_config_update_rejects_duplicate_active_name(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        first = SimulateEvalConfig.objects.create(
            name="duplicate_name",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )
        second = SimulateEvalConfig.objects.create(
            name="second_name",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{second.id}/update/",
            {"name": first.name},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in str(response.content)
        second.refresh_from_db()
        assert second.name == "second_name"

    def test_update_switches_eval_template_to_different_template(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
        char_count_eval_template,
    ):
        """Send {template_id: <second_template>, config, mapping}. Assert template switched."""
        eval_config = SimulateEvalConfig.objects.create(
            name="template_switch_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
            mapping={"text": "transcript"},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {
                "template_id": str(char_count_eval_template.id),
                "config": {
                    "params": {"min_chars": "10", "max_chars": "100"},
                    "run_config": {"pass_threshold": 0.8},
                },
                "mapping": {"content": "agent_output"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.eval_template_id == char_count_eval_template.id
        assert eval_config.config["params"] == {"min_chars": 10, "max_chars": 100}
        assert eval_config.mapping == {"content": "agent_output"}

    def test_update_rejects_template_from_other_workspace(
        self,
        auth_client,
        organization,
        user,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        other_workspace = Workspace.objects.create(
            name="Other workspace for update",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_template = EvalTemplate.objects.create(
            name="other_workspace_eval_update",
            description="Not visible from default workspace",
            organization=organization,
            workspace=other_workspace,
            config=word_count_eval_template.config,
        )

        eval_config = SimulateEvalConfig.objects.create(
            name="workspace_scope_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(other_template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        eval_config.refresh_from_db()
        assert eval_config.eval_template_id == word_count_eval_template.id

    def test_update_accepts_global_system_template(
        self,
        auth_client,
        organization,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        """Create a template with organization=None. Assert 200 and template switch persisted."""
        global_template = EvalTemplate.objects.create(
            name="global_system_eval",
            description="Global system template",
            organization=None,
            workspace=None,
            config=word_count_eval_template.config,
        )

        eval_config = SimulateEvalConfig.objects.create(
            name="global_template_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(global_template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.eval_template_id == global_template.id

    def test_update_returns_400_for_nonexistent_template(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        """Send {template_id: <random uuid4>}. Assert 400 with 'Evaluation template not found'."""
        eval_config = SimulateEvalConfig.objects.create(
            name="nonexistent_template_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(uuid4())},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Evaluation template not found" in str(response.content)

    def test_update_renormalizes_config_when_only_template_id_sent(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
        char_count_eval_template,
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="renormalize_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(char_count_eval_template.id)},
            format="json",
        )

        # When switching templates without providing new config, the old config
        # params (min_words, max_words) don't match the new template's schema
        # (min_chars, max_chars), so the endpoint returns 400.
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        eval_config.refresh_from_db()
        # Template should NOT have switched since config validation failed
        assert eval_config.eval_template_id == word_count_eval_template.id

    def test_update_renormalizes_config_with_compatible_mapping_when_template_changes(
        self,
        auth_client,
        run_test_with_v10_scenario,
        organization,
        workspace,
    ):
        template_a = EvalTemplate.objects.create(
            name="template_a",
            description="Template A",
            organization=organization,
            workspace=workspace,
            config={
                "required_keys": ["text", "context"],
                "optional_keys": [],
                "output": "Pass/Fail",
                "eval_type_id": "eval_a",
                "function_params_schema": {
                    "min_words": {
                        "type": "integer",
                        "required": True,
                        "default": 1,
                        "minimum": 0,
                    },
                    "max_words": {
                        "type": "integer",
                        "required": True,
                        "default": 20,
                        "minimum": 1,
                    },
                },
                "config": {},
            },
            eval_tags=["api-contract"],
        )

        template_b = EvalTemplate.objects.create(
            name="template_b",
            description="Template B",
            organization=organization,
            workspace=workspace,
            config={
                "required_keys": ["text", "summary"],
                "optional_keys": [],
                "output": "Pass/Fail",
                "eval_type_id": "eval_b",
                "function_params_schema": {
                    "min_words": {
                        "type": "integer",
                        "required": True,
                        "default": 1,
                        "minimum": 0,
                    },
                    "max_words": {
                        "type": "integer",
                        "required": True,
                        "default": 20,
                        "minimum": 1,
                    },
                },
                "config": {},
            },
            eval_tags=["api-contract"],
        )

        eval_config = SimulateEvalConfig.objects.create(
            name="compatible_mapping_test",
            eval_template=template_a,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
            mapping={"text": "transcript", "context": "background"},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(template_b.id), "mapping": {"text": "transcript"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.eval_template_id == template_b.id
        # Config should be re-normalized against the new template's schema
        assert eval_config.config == {"params": {"min_words": 2, "max_words": 8}}
        # Mapping should be updated to the explicitly provided shared key
        assert eval_config.mapping == {"text": "transcript"}

    def test_update_rejects_stale_mapping_when_template_changes(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
        char_count_eval_template,
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="stale_mapping_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            mapping={
                "text": "transcript"
            },  # "text" is valid for word_count but not char_count
        )
        updated_before = eval_config.updated_at

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(char_count_eval_template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        eval_config.refresh_from_db()
        # The whole row must be as it was: this route has no transaction, so
        # a save made before the mapping check would stay in the database.
        assert eval_config.mapping == {"text": "transcript"}
        assert eval_config.eval_template_id == word_count_eval_template.id
        assert eval_config.config == {}
        assert eval_config.updated_at == updated_before

    def test_update_preserves_valid_mapping_keys_when_template_changes(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
        organization,
        workspace,
    ):
        """Switching to a template sharing a required key preserves the shared mapping key."""
        second_template = EvalTemplate.objects.create(
            name="word_count_v2",
            description="Another word count template",
            organization=organization,
            workspace=workspace,
            config={
                "required_keys": ["text"],
                "optional_keys": [],
                "output": "Pass/Fail",
                "eval_type_id": "word_count_in_range_v2",
                "function_params_schema": {
                    "min_words": {
                        "type": "integer",
                        "required": True,
                        "default": 5,
                        "minimum": 1,
                    },
                    "max_words": {
                        "type": "integer",
                        "required": True,
                        "default": 50,
                        "minimum": 1,
                    },
                },
                "config": {},
            },
            eval_tags=["api-contract"],
        )

        eval_config = SimulateEvalConfig.objects.create(
            name="preserve_mapping_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            mapping={"text": "transcript"},
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"template_id": str(second_template.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.eval_template_id == second_template.id
        # "text" is valid for both templates - mapping must be preserved
        assert eval_config.mapping == {"text": "transcript"}

    def test_update_persists_empty_filters_list(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        """Send {filters: []}. Assert eval_config.filters == [] in database."""
        eval_config = SimulateEvalConfig.objects.create(
            name="empty_filters_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            filters=[{"column_id": "status", "filter_config": {"filter_op": "equals"}}],
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {"filters": []},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.filters == []

    def test_update_preserves_existing_fields_when_only_filters_sent(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        """Send {filters: [...]} alone. Assert mapping, config, name, model unchanged."""
        eval_config = SimulateEvalConfig.objects.create(
            name="preserve_fields_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 5, "max_words": 15}},
            mapping={"text": "transcript"},
            model="turing_small",
        )

        original_config = eval_config.config.copy()
        original_mapping = eval_config.mapping.copy()
        original_name = eval_config.name
        original_model = eval_config.model

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {
                "filters": [
                    {
                        "column_id": "status",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": "completed",
                        },
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.config == original_config
        assert eval_config.mapping == original_mapping
        assert eval_config.name == original_name
        assert eval_config.model == original_model
        assert len(eval_config.filters) == 1
        assert eval_config.filters[0]["filter_config"]["filter_op"] == "equals"

    def test_run_test_delete_soft_deletes_eval_configs(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="delete_with_run_test",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.delete(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/delete/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_config.refresh_from_db()
        assert eval_config.deleted is True
        assert eval_config.deleted_at is not None

    def test_eval_summary_rejects_unknown_query_param(self, auth_client):
        response = auth_client.get(
            f"/simulate/run-tests/{uuid4()}/eval-summary/?legacy=1"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy"] == ["Unknown field."]

    def test_eval_summary_comparison_rejects_unknown_query_param(self, auth_client):
        response = auth_client.get(
            f"/simulate/run-tests/{uuid4()}/eval-summary-comparison/"
            "?execution_ids=[]&legacy=1"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["details"]["legacy"] == ["Unknown field."]

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_update_with_run_true_dispatches_rerun_task(
        self,
        mock_apply_async,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        """Verify run=True in update endpoint dispatches the eval rerun task."""
        # Create eval config
        eval_config = SimulateEvalConfig.objects.create(
            name="rerun_on_update",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
            mapping={"text": "transcript"},
        )

        # Create a COMPLETED TestExecution with call executions
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        scenario = run_test_with_v10_scenario.scenarios.first()
        call_execution = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        call_execution_ids = [str(call_execution.id)]
        eval_config_ids_str = [str(eval_config.id)]

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {
                "run": True,
                "test_execution_id": str(test_execution.id),
                "template_id": str(word_count_eval_template.id),
                "mapping": {"text": "transcript"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        mock_apply_async.assert_called_once_with(
            args=(call_execution_ids, eval_config_ids_str)
        )
        test_execution.refresh_from_db()
        assert test_execution.status == TestExecution.ExecutionStatus.EVALUATING

    @patch("simulate.views.run_test.run_new_evals_on_call_executions_task.apply_async")
    def test_update_with_run_true_skips_calls_that_did_not_complete(
        self,
        mock_apply_async,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="rerun_skips_failed",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
            mapping={"text": "transcript"},
        )
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        scenario = run_test_with_v10_scenario.scenarios.first()
        completed = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        failed = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status=CallExecution.CallStatus.FAILED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        response = auth_client.post(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/eval-configs/"
            f"{eval_config.id}/update/",
            {
                "run": True,
                "test_execution_id": str(test_execution.id),
                "template_id": str(word_count_eval_template.id),
                "mapping": {"text": "transcript"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        mock_apply_async.assert_called_once_with(
            args=([str(completed.id)], [str(eval_config.id)])
        )
        failed.refresh_from_db()
        assert str(eval_config.id) not in (failed.eval_outputs or {})
        completed.refresh_from_db()
        assert str(eval_config.id) in completed.eval_outputs


@pytest.mark.integration
@pytest.mark.api
class TestRunTestUpdateResponseQueries:
    """PATCH /simulate/run-tests/<run_test_id>/ answers with the full run test."""

    @staticmethod
    def _bind_evals(run_test, template, count):
        for _ in range(count):
            SimulateEvalConfig.objects.create(
                name=f"Word count {uuid4().hex[:6]}",
                eval_template=template,
                run_test=run_test,
                config={},
                mapping={"text": "transcript"},
            )

    def test_the_update_response_costs_the_same_however_many_evals_it_lists(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        run_test = run_test_with_v10_scenario

        def update_and_count(name):
            with CaptureQueriesContext(connection) as queries:
                response = auth_client.patch(
                    f"/simulate/run-tests/{run_test.id}/",
                    {"name": name},
                    format="json",
                )
            assert response.status_code == status.HTTP_200_OK, response.content
            return len(queries), response.json()

        # The first request of a process also records deployment telemetry.
        update_and_count("Warm")

        self._bind_evals(run_test, word_count_eval_template, 1)
        with_one, body = update_and_count("With one eval")
        assert body["name"] == "With one eval"
        assert len(body["simulate_eval_configs_detail"]) == 1

        self._bind_evals(run_test, word_count_eval_template, 4)
        with_five, body = update_and_count("With five evals")
        assert body["name"] == "With five evals"
        assert len(body["simulate_eval_configs_detail"]) == 5
        assert {item["eval_type"] for item in body["evals_detail"]} == {
            word_count_eval_template.eval_type
        }

        assert with_five == with_one


@pytest.mark.integration
@pytest.mark.api
class TestRunTestDetailView:
    """Functional tests for GET /simulate/run-tests/<run_test_id>/."""

    def test_get_run_test_detail_returns_run_test_fields(
        self, auth_client, run_test_with_v10_scenario
    ):
        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["id"] == str(run_test_with_v10_scenario.id)
        assert body["name"] == run_test_with_v10_scenario.name
        assert body["source_type"] == RunTest.SourceTypes.AGENT_DEFINITION
        assert body["organization"] == str(run_test_with_v10_scenario.organization_id)
        assert len(body["scenarios_detail"]) == 1
        assert body["scenarios_detail"][0]["id"] == str(
            run_test_with_v10_scenario.scenarios.first().id
        )

    def test_get_run_test_detail_says_which_evals_a_finished_run_can_regrade(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
        organization,
    ):
        from datetime import timedelta

        from django.utils import timezone

        from simulate.models import HostedHarnessJob

        suite_template = EvalTemplate.objects.create(
            name="suite_regrade_contract",
            config={
                "required_keys": ["conversation", "agent_prompt"],
                "output": "Pass/Fail",
            },
            owner="system",
            eval_type="agent",
        )
        claim_template = EvalTemplate.objects.create(
            name="claim_regrade_contract",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="user",
            organization=organization,
        )

        mapped = SimulateEvalConfig.objects.create(
            name="mapped",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            mapping={"text": "transcript"},
        )
        suite = SimulateEvalConfig.objects.create(
            name="suite",
            eval_template=suite_template,
            run_test=run_test_with_v10_scenario,
            mapping={},
        )
        claim = SimulateEvalConfig.objects.create(
            name="claim",
            eval_template=claim_template,
            run_test=run_test_with_v10_scenario,
            mapping={},
        )

        url = f"/simulate/run-tests/{run_test_with_v10_scenario.id}/"

        # No harness job yet: every eval is re-gradable, exactly as before.
        native = auth_client.get(url)
        assert native.status_code == status.HTTP_200_OK, native.content
        assert {
            i["id"]: i["regradable"]
            for i in native.json()["simulate_eval_configs_detail"]
        } == {str(mapped.id): True, str(suite.id): True, str(claim.id): True}

        # Link a harness job, as registering an environment's scenarios does.
        HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=run_test_with_v10_scenario.workspace,
            run_id=uuid4(),
            idempotency_key=f"regradable-{uuid4()}",
            request_digest=f"sha256:{'0' * 64}",
            schema_version="1.4",
            payload={},
            state=HostedHarnessJob.State.COMPLETED,
            seed=1,
            scenario_count=1,
            artifact_level="standard",
            max_artifact_bytes=1,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()

        items = {i["id"]: i for i in body["simulate_eval_configs_detail"]}
        assert items[str(mapped.id)]["regradable"] is True
        assert items[str(suite.id)]["regradable"] is True
        assert items[str(claim.id)]["regradable"] is False
        assert items[str(suite.id)]["eval_type"] == "agent"
        assert items[str(mapped.id)]["eval_type"] == word_count_eval_template.eval_type

        # Same fields on the compatibility list.
        assert {i["id"]: i["regradable"] for i in body["evals_detail"]} == {
            k: v["regradable"] for k, v in items.items()
        }

    def test_get_run_test_detail_says_which_evals_can_be_edited(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        suite_template = EvalTemplate.objects.create(
            name="suite_editable_contract",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        mapped = SimulateEvalConfig.objects.create(
            name="mapped",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            mapping={"text": "transcript"},
        )
        harness_filled = SimulateEvalConfig.objects.create(
            name="harness_filled",
            eval_template=suite_template,
            run_test=run_test_with_v10_scenario,
            mapping={},
            harness_managed=True,
        )
        unmapped_user = SimulateEvalConfig.objects.create(
            name="unmapped_user",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            mapping={},
            harness_managed=False,
        )
        not_a_dict = SimulateEvalConfig.objects.create(
            name="not_a_dict",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            mapping=["text"],
            harness_managed=False,
        )

        url = f"/simulate/run-tests/{run_test_with_v10_scenario.id}/"

        # Harness-managed columns are locked even before a hosted job is linked;
        # user-owned evals (mapped, unmapped, or non-dict mapping) stay editable.
        native = auth_client.get(url)
        assert native.status_code == status.HTTP_200_OK, native.content
        assert {
            i["id"]: i["editable"]
            for i in native.json()["simulate_eval_configs_detail"]
        } == {
            str(mapped.id): True,
            str(harness_filled.id): False,
            str(unmapped_user.id): True,
            str(not_a_dict.id): True,
        }

        _link_harness_job(run_test_with_v10_scenario)

        response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()

        items = {i["id"]: i for i in body["simulate_eval_configs_detail"]}
        assert items[str(mapped.id)]["editable"] is True
        # Re-grading a harness-managed suite column is allowed; editing it is not.
        assert items[str(harness_filled.id)]["editable"] is False
        assert items[str(harness_filled.id)]["regradable"] is True
        assert items[str(unmapped_user.id)]["editable"] is True
        assert items[str(not_a_dict.id)]["editable"] is True
        assert items[str(not_a_dict.id)]["mapping"] == ["text"]

        # Same field on the compatibility list.
        assert {i["id"]: i["editable"] for i in body["evals_detail"]} == {
            k: v["editable"] for k, v in items.items()
        }

    def test_get_run_test_detail_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario
    ):
        response = api_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_run_test_detail_not_found_returns_404(self, auth_client):
        response = auth_client.get(f"/simulate/run-tests/{uuid4()}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_get_run_test_detail_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other run-test workspace detail",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test Detail",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        response = auth_client.get(f"/simulate/run-tests/{hidden_run_test.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        hidden_run_test.refresh_from_db()
        assert hidden_run_test.name == "Hidden Run Test Detail"
        assert hidden_run_test.deleted is False


@pytest.mark.integration
@pytest.mark.api
class TestRunTestExecutionsView:
    """Functional tests for GET /simulate/run-tests/<run_test_id>/executions/."""

    def test_get_run_test_executions_returns_paginated_envelope(
        self, auth_client, run_test_with_v10_scenario
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=2,
            completed_calls=2,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert "count" in body
        assert "results" in body
        assert body["count"] >= 1
        listed_ids = {row["id"] for row in body["results"]}
        assert str(test_execution.id) in listed_ids
        matched = next(
            row for row in body["results"] if row["id"] == str(test_execution.id)
        )
        # The executions view surfaces status via get_status_display which
        # returns the human label ("Completed"), not the raw enum value.
        assert matched["status"].lower() == (
            TestExecution.ExecutionStatus.COMPLETED.lower()
        )

    def test_search_by_scenario_name_returns_only_matching_executions(
        self, auth_client, run_test_with_v10_scenario, scenario_with_prompt_version
    ):
        matching = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            scenario_ids=[str(scenario_with_prompt_version.id)],
        )
        TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            scenario_ids=[],
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/",
            {"search": scenario_with_prompt_version.name.upper(), "summary": "false"},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["count"] == 1
        assert [row["id"] for row in body["results"]] == [str(matching.id)]

    def test_get_run_test_executions_counts_covered_scenarios_over_every_page(
        self, auth_client, run_test_with_v10_scenario
    ):
        # 12 harness runs over 7 distinct scenario keys; the default page holds
        # 10. Every harness run of an environment shares the one dataset row in
        # scenario_ids, so the count has to come from the keys.
        shared_row = str(uuid4())
        key_sets = [
            ["k1", "k2"],
            ["k2", "k3"],
            ["k3"],
            ["k1"],
            ["k4", "k5"],
            ["k5"],
            ["k1", "k2", "k3"],
            ["k6"],
            ["k2"],
            ["k4"],
            ["k7"],
            ["k1", "k7"],
        ]
        for keys in key_sets:
            TestExecution.objects.create(
                run_test=run_test_with_v10_scenario,
                status=TestExecution.ExecutionStatus.COMPLETED,
                scenario_ids=[shared_row],
                total_scenarios=len(keys),
                execution_metadata={"selected_scenario_keys": keys},
            )
        TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            scenario_ids=[shared_row],
            total_scenarios=1,
            execution_metadata={"selected_scenario_keys": ["k99"]},
            deleted=True,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["count"] == 12
        assert len(body["results"]) == 10
        assert body["covered_scenario_count"] == 7

    def test_get_run_test_executions_leaves_deleted_calls_out_of_every_count(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
        organization,
        workspace,
    ):
        # A call deleted from a run is a soft delete. The run page stops
        # showing it, so the list must stop counting it. One deleted call of
        # each kind sits next to the visible ones so that every count is wrong
        # on its own if it still includes deleted rows.
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=11,
            completed_calls=2,
        )

        def call(call_status, *, duration=None, response_ms=None, deleted=False):
            return CallExecution.all_objects.create(
                test_execution=test_execution,
                scenario=scenario_with_prompt_version,
                status=call_status,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                duration_seconds=duration,
                response_time_ms=response_ms,
                deleted=deleted,
            )

        statuses = CallExecution.CallStatus
        answered = call(statuses.COMPLETED, duration=10, response_ms=100)
        call(statuses.COMPLETED, duration=20, response_ms=300)
        call(statuses.FAILED, duration=0)
        call(statuses.CANCELLED, duration=0)
        call(statuses.PENDING)
        call(statuses.REGISTERED)
        deleted_answered = call(
            statuses.COMPLETED, duration=30, response_ms=2000, deleted=True
        )
        call(statuses.FAILED, duration=0, deleted=True)
        call(statuses.CANCELLED, duration=0, deleted=True)
        call(statuses.PENDING, deleted=True)
        call(statuses.REGISTERED, deleted=True)
        for call_execution, turns in ((answered, 1), (deleted_answered, 2)):
            for _ in range(turns):
                ChatMessageModel.objects.create(
                    call_execution=call_execution,
                    role=ChatMessageModel.RoleChoices.USER,
                    messages=["Hello"],
                    organization=organization,
                    workspace=workspace,
                    session_id="deleted-calls",
                )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        row = next(
            item
            for item in response.json()["results"]
            if item["id"] == str(test_execution.id)
        )
        # The stored counter still says 11; the response reports the visible calls.
        assert row["calls"] == 6
        assert row["total_calls"] == 6
        assert row["completed_calls"] == 2
        # Failed and cancelled both count as failed.
        assert row["failed_calls"] == 2
        assert row["pending_calls"] == 2
        assert row["connected_calls"] == 2
        # Attempted leaves out the one pending and the one queued call.
        assert row["calls_attempted"] == 4
        assert row["calls_connected_percentage"] == 50.0
        assert row["success_rate"] == 33.3
        assert row["avg_response_time"] == 0.2
        # Already held before: the duration is summed over the prefetched
        # calls, which come through the manager.
        assert row["duration"] == 30
        assert row["total_number_of_fagi_agent_turns"] == 1

    def test_get_run_test_executions_leaves_deleted_calls_out_of_harness_outcomes(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
        organization,
        workspace,
    ):
        # A harness run's passed/failed/skipped come from the harness
        # receipts, which stay in the table after a call is soft deleted. A
        # receipt reaches its call through the execution, or, for a receipt
        # without one, through the scenario registration. Both kinds of
        # deleted call sit next to the visible ones.
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=6,
            total_calls=6,
            completed_calls=6,
        )
        job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_test=run_test_with_v10_scenario,
            test_execution=test_execution,
            run_id=uuid4(),
            idempotency_key=uuid4().hex,
            request_digest=uuid4().hex,
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=6,
            current_attempt_number=1,
            payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
        )
        attempt = HostedHarnessAttempt.objects.create(
            job=job,
            attempt_number=1,
            token_hash="t" * 64,
            fence_hash="f" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )

        def receipt(
            key, receipt_status, *, deleted, through_execution, outcome=None, body=None
        ):
            call_execution = CallExecution.all_objects.create(
                test_execution=test_execution,
                scenario=scenario_with_prompt_version,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                deleted=deleted,
                call_metadata=({"harness_outcome_status": outcome} if outcome else {}),
            )
            registration = HostedHarnessScenario.objects.create(
                job=job,
                scenario_key=key,
                call_execution=None if through_execution else call_execution,
            )
            execution = (
                HostedHarnessExecution.objects.create(
                    job=job,
                    source_scenario=registration,
                    execution_key=key,
                    trial_index=0,
                    call_execution=call_execution,
                )
                if through_execution
                else None
            )
            HostedHarnessReceipt.objects.create(
                job=job,
                attempt=attempt,
                scenario=registration,
                execution=execution,
                attempt_number=1,
                digest="sha256:" + "0" * 64,
                status=receipt_status,
                body=body or {},
            )

        receipt("kept-passed", "passed", deleted=False, through_execution=True)
        receipt("kept-failed", "failed", deleted=False, through_execution=True)
        # An explicit agent-domain error is a failed verdict, unlike the unclassified error below.
        receipt(
            "kept-agent-error",
            "errored",
            deleted=False,
            through_execution=False,
            body={"failure": {"domain": "agent"}},
        )
        receipt("kept-skipped", "skipped", deleted=False, through_execution=True)
        receipt("kept-errored", "errored", deleted=False, through_execution=True)
        receipt("gone-passed", "passed", deleted=True, through_execution=True)
        receipt("gone-errored", "errored", deleted=True, through_execution=False)
        receipt("gone-skipped", "skipped", deleted=True, through_execution=True)
        # Every sub-goal not applicable: the receipt says passed, the call has no score.
        receipt(
            "kept-no-score",
            "passed",
            deleted=False,
            through_execution=True,
            outcome="no_score",
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        row = next(
            item
            for item in response.json()["results"]
            if item["id"] == str(test_execution.id)
        )
        assert row["calls"] == 6
        assert row["total_calls"] == 6
        # The no-score call's passed receipt is counted as no score, never a pass. Infrastructure errors are
        # reported separately from genuine failures and excluded from the pass-rate base.
        assert row["outcome_passed"] == 1
        assert row["outcome_failed"] == 2
        assert row["outcome_errored"] == 1
        assert row["outcome_skipped"] == 1
        assert row["outcome_no_score"] == 1
        # The rate scores the one real pass over the passed, failed, and skipped calls.
        assert (row["outcome_status"], row["pass_rate"], row["scored"]) == (
            "failed",
            25,
            4,
        )

    def test_get_run_test_executions_judges_a_run_without_receipts_by_its_calls(
        self, auth_client, run_test_with_v10_scenario, scenario_with_prompt_version
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=4,
        )
        for call_status in (
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
        ):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario_with_prompt_version,
                status=call_status,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
            )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        row = next(
            item
            for item in response.json()["results"]
            if item["id"] == str(test_execution.id)
        )
        assert row["outcome_passed"] is None
        assert (row["outcome_status"], row["pass_rate"], row["scored"]) == (
            "failed",
            75,
            4,
        )

    def test_get_run_test_executions_never_counts_another_organisations_receipts(
        self, auth_client, run_test_with_v10_scenario, scenario_with_prompt_version
    ):
        # A hosted job of another organisation that names this run must neither make it a hosted run nor count.
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        from accounts.models import Organization

        stranger = Organization.objects.create(name="Stranger receipts org")
        job = HostedHarnessJob.no_workspace_objects.create(
            organization=stranger,
            test_execution=test_execution,
            run_id=uuid4(),
            idempotency_key=uuid4().hex,
            request_digest=uuid4().hex,
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=1,
            payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
        )
        attempt = HostedHarnessAttempt.objects.create(
            job=job,
            attempt_number=1,
            token_hash="t" * 64,
            fence_hash="f" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        HostedHarnessReceipt.objects.create(
            job=job,
            attempt=attempt,
            scenario=HostedHarnessScenario.objects.create(job=job, scenario_key="x"),
            attempt_number=1,
            digest="sha256:" + "0" * 64,
            status="failed",
            body={},
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        row = next(
            item
            for item in response.json()["results"]
            if item["id"] == str(test_execution.id)
        )
        assert (row["outcome_failed"], row["outcome_status"], row["pass_rate"]) == (
            None,
            "passed",
            100,
        )

    def test_get_run_test_executions_a_running_run_is_running(
        self, auth_client, run_test_with_v10_scenario
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.RUNNING,
            total_scenarios=1,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        row = next(
            item
            for item in response.json()["results"]
            if item["id"] == str(test_execution.id)
        )
        assert (row["outcome_status"], row["pass_rate"], row["scored"]) == (
            "running",
            None,
            0,
        )

    def test_get_run_test_executions_times_a_prompt_run_without_deleted_calls(
        self, auth_client, organization, workspace, scenario_with_prompt_version
    ):
        # A prompt simulation's duration is the span from its first chat
        # message to its last. Messages of a deleted call must not stretch it.
        run_test = RunTest.objects.create(
            name="Prompt run with a deleted call",
            organization=organization,
            workspace=workspace,
            source_type=RunTest.SourceTypes.PROMPT,
        )
        test_execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
            completed_calls=1,
        )
        started = timezone.now() - timedelta(hours=1)
        for deleted, offsets in ((False, (0, 10)), (True, (500, 1000))):
            call_execution = CallExecution.all_objects.create(
                test_execution=test_execution,
                scenario=scenario_with_prompt_version,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                deleted=deleted,
            )
            for offset in offsets:
                message = ChatMessageModel.objects.create(
                    call_execution=call_execution,
                    role=ChatMessageModel.RoleChoices.USER,
                    messages=["Hello"],
                    organization=organization,
                    workspace=workspace,
                    session_id="prompt-run",
                )
                ChatMessageModel.objects.filter(id=message.id).update(
                    created_at=started + timedelta(seconds=offset)
                )

        response = auth_client.get(f"/simulate/run-tests/{run_test.id}/executions/")

        assert response.status_code == status.HTTP_200_OK, response.content
        row = next(
            item
            for item in response.json()["results"]
            if item["id"] == str(test_execution.id)
        )
        assert row["duration"] == 10
        assert row["total_calls"] == 1
        assert row["total_chats"] == 1
        assert row["total_number_of_fagi_agent_turns"] == 2

    def test_get_run_test_executions_counts_native_runs_by_scenario_ids(
        self, auth_client, run_test_with_v10_scenario
    ):
        # A native run carries no scenario keys; each scenario_ids entry is a
        # scenario of its own.
        a, b, c = (str(uuid4()) for _ in range(3))
        for scenario_ids in ([a, b], [b, c], [c]):
            TestExecution.objects.create(
                run_test=run_test_with_v10_scenario,
                status=TestExecution.ExecutionStatus.COMPLETED,
                scenario_ids=scenario_ids,
                total_scenarios=len(scenario_ids),
            )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["covered_scenario_count"] == 3

    def test_get_run_test_executions_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario
    ):
        response = api_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/executions/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_run_test_executions_not_found_returns_404(self, auth_client):
        response = auth_client.get(f"/simulate/run-tests/{uuid4()}/executions/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_get_run_test_executions_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other run-test workspace executions",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test Executions",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}/executions/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestRunTestScenariosView:
    """Functional tests for GET /simulate/run-tests/<run_test_id>/scenarios/."""

    def test_get_run_test_scenarios_returns_linked_scenarios(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
    ):
        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/scenarios/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert "results" in body
        assert body["count"] >= 1
        listed_ids = {row["id"] for row in body["results"]}
        assert str(scenario_with_prompt_version.id) in listed_ids
        matched = next(
            row
            for row in body["results"]
            if row["id"] == str(scenario_with_prompt_version.id)
        )
        assert matched["name"] == scenario_with_prompt_version.name
        assert "row_count" in matched

    def test_get_run_test_scenarios_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario
    ):
        response = api_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/scenarios/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_run_test_scenarios_not_found_returns_404(self, auth_client):
        response = auth_client.get(f"/simulate/run-tests/{uuid4()}/scenarios/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_get_run_test_scenarios_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other run-test workspace scenarios",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test Scenarios",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}/scenarios/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestDeleteEvalConfigView:
    """Functional tests for DELETE
    /simulate/run-tests/<run_test_id>/eval-configs/<eval_config_id>/.

    The view refuses to delete when fewer than two active configs remain, so
    happy-path and not-found cases need at least two seeded configs.
    """

    def test_delete_eval_config_soft_deletes_and_returns_message(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        keep_config = SimulateEvalConfig.objects.create(
            name="keep_active_config",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )
        target_config = SimulateEvalConfig.objects.create(
            name="delete_me",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.delete(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{target_config.id}/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert "deleted successfully" in response.json()["message"]
        target_config.refresh_from_db()
        keep_config.refresh_from_db()
        assert target_config.deleted is True
        assert target_config.deleted_at is not None
        assert keep_config.deleted is False

    def test_delete_eval_config_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        target_config = SimulateEvalConfig.objects.create(
            name="unauth_target",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = api_client.delete(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{target_config.id}/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        target_config.refresh_from_db()
        assert target_config.deleted is False

    def test_delete_eval_config_not_found_returns_404(
        self, auth_client, run_test_with_v10_scenario, word_count_eval_template
    ):
        # Seed two configs so the "last remaining" 400 branch isn't hit; the
        # nonexistent id must actually reach the 404 branch.
        SimulateEvalConfig.objects.create(
            name="seed_one",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )
        SimulateEvalConfig.objects.create(
            name="seed_two",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = auth_client.delete(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{uuid4()}/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_delete_eval_config_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
        word_count_eval_template,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other run-test workspace delete-eval",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test For Delete",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        hidden_config = SimulateEvalConfig.no_workspace_objects.create(
            name="hidden_eval_config",
            eval_template=word_count_eval_template,
            run_test=hidden_run_test,
        )

        response = auth_client.delete(
            f"/simulate/run-tests/{hidden_run_test.id}/eval-configs/{hidden_config.id}/"
        )

        hidden_config.refresh_from_db()
        assert hidden_config.deleted is False
        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestTestExecutionAPIView:
    """Functional tests for GET /simulate/api/test-executions/."""

    def test_list_test_executions_returns_paginated_envelope(
        self, auth_client, run_test_with_v10_scenario
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
            completed_calls=1,
        )

        response = auth_client.get("/simulate/api/test-executions/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert "count" in body
        assert "results" in body
        listed_ids = {row["id"] for row in body["results"]}
        assert str(test_execution.id) in listed_ids
        matched = next(
            row for row in body["results"] if row["id"] == str(test_execution.id)
        )
        assert matched["status"] == TestExecution.ExecutionStatus.COMPLETED
        assert matched["run_test_name"] == run_test_with_v10_scenario.name

    def test_list_test_executions_unauthenticated_returns_401(self, api_client):
        response = api_client.get("/simulate/api/test-executions/")

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_list_test_executions_search_no_match_returns_empty_results(
        self, auth_client, run_test_with_v10_scenario
    ):
        TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )

        # Search-not-found is the closest analogue to "not found" for a list
        # endpoint; a missing id doesn't apply since there is no id in the URL.
        response = auth_client.get(
            "/simulate/api/test-executions/?search=definitely-not-a-real-name-xyz"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["count"] == 0
        assert body["results"] == []

    def test_list_test_executions_other_workspace_excluded(
        self,
        auth_client,
        run_test_with_v10_scenario,
        organization,
        user,
        agent_definition,
    ):
        # Visible execution in the auth_client's workspace.
        own_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        # Execution attached to a run test in another workspace of the same
        # organization. The list endpoint filters by organization so the row
        # currently leaks across workspaces; this test locks in the org-level
        # scope and captures the workspace-scope gap when it lands.
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other workspace for test-executions list",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test For List",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        hidden_execution = TestExecution.no_workspace_objects.create(
            run_test=hidden_run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )

        response = auth_client.get("/simulate/api/test-executions/?limit=100")

        assert response.status_code == status.HTTP_200_OK, response.content
        listed_ids = {row["id"] for row in response.json()["results"]}
        assert str(own_execution.id) in listed_ids
        assert str(hidden_execution.id) not in listed_ids

    def test_list_test_executions_keeps_accepting_large_limits(
        self, auth_client, run_test_with_v10_scenario
    ):
        """Documenting the list query must not cap `limit`; limit=200 worked
        before the query serializer existed."""
        TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )

        response = auth_client.get("/simulate/api/test-executions/?limit=200")

        assert response.status_code == status.HTTP_200_OK, response.content

    def test_list_test_executions_still_rejects_non_positive_limit(self, auth_client):
        response = auth_client.get("/simulate/api/test-executions/?limit=0")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.integration
@pytest.mark.api
class TestRunTestCallExecutionsView:
    """Functional tests for GET /simulate/run-tests/<run_test_id>/call-executions/."""

    def test_get_run_test_call_executions_returns_paginated_envelope(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
            total_calls=1,
        )
        call_execution = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/call-executions/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert "count" in body
        assert "results" in body
        assert "total_pages" in body
        assert "current_page" in body
        assert body["count"] >= 1
        listed_ids = {str(row.get("id")) for row in body["results"]}
        assert str(call_execution.id) in listed_ids

    def test_get_run_test_call_executions_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario
    ):
        response = api_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/call-executions/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_run_test_call_executions_not_found_returns_404(self, auth_client):
        response = auth_client.get(f"/simulate/run-tests/{uuid4()}/call-executions/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_get_run_test_call_executions_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other run-test workspace call-executions",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test Call Executions",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}/call-executions/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestRunTestDeleteView:
    """Functional tests for DELETE /simulate/run-tests/<run_test_id>/delete/.

    Cross-tenant coverage lives in ``TestRunTestDetailWorkspaceScope`` so we do
    not duplicate it here.
    """

    def test_run_test_delete_soft_deletes_and_stamps_deleted_at(
        self, auth_client, run_test_with_v10_scenario
    ):
        response = auth_client.delete(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/delete/"
        )

        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_204_NO_CONTENT,
        ), response.content
        run_test_with_v10_scenario.refresh_from_db()
        assert run_test_with_v10_scenario.deleted is True
        assert run_test_with_v10_scenario.deleted_at is not None

    def test_run_test_delete_not_found_returns_404(self, auth_client):
        response = auth_client.delete(f"/simulate/run-tests/{uuid4()}/delete/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in str(response.content).lower()

    def test_run_test_delete_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario
    ):
        response = api_client.delete(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/delete/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        run_test_with_v10_scenario.refresh_from_db()
        assert run_test_with_v10_scenario.deleted is False


@pytest.mark.integration
@pytest.mark.api
class TestRunTestDetailWorkspaceScope:
    """Phase 2 cross-tenant hardening for run-tests. Mirrors the shape of
    ``TestSimulatorAgentWorkspaceScope::test_read_update_delete_scope_to_request_workspace``.

    A run test in a sibling workspace of the same organization must be
    invisible to every read, write, and delete surface on the run-test detail
    view family. The default ``auth_client`` sits in the org's default
    workspace; the hidden run test lives in ``other_workspace``.
    """

    def test_run_test_read_update_delete_scope_to_request_workspace(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Run Test Workspace Scope",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test Scope",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        detail_response = auth_client.get(f"/simulate/run-tests/{hidden_run_test.id}/")
        patch_response = auth_client.patch(
            f"/simulate/run-tests/{hidden_run_test.id}/",
            {"name": "Leaked Hidden Run Test"},
            format="json",
        )
        delete_response = auth_client.delete(
            f"/simulate/run-tests/{hidden_run_test.id}/delete/"
        )
        executions_response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}/executions/"
        )
        scenarios_response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}/scenarios/"
        )
        call_executions_response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}/call-executions/"
        )

        assert detail_response.status_code == status.HTTP_404_NOT_FOUND
        assert patch_response.status_code == status.HTTP_404_NOT_FOUND
        assert delete_response.status_code == status.HTTP_404_NOT_FOUND
        assert scenarios_response.status_code == status.HTTP_404_NOT_FOUND
        assert call_executions_response.status_code == status.HTTP_404_NOT_FOUND

        hidden_run_test.refresh_from_db()
        assert hidden_run_test.name == "Hidden Run Test Scope"
        assert hidden_run_test.deleted is False
        assert hidden_run_test.deleted_at is None

        assert executions_response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestGetEvalConfigStructureView:
    """Functional tests for
    GET /simulate/run-tests/<uuid>/eval-configs/<uuid>/get-structure/.
    """

    def test_get_structure_returns_eval_and_template_fields(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="structure_happy_path",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
            mapping={"text": "transcript"},
            model="turing_small",
            error_localizer=False,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{eval_config.id}/get-structure/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        eval_data = response.json()["result"]["eval"]
        assert eval_data["id"] == str(eval_config.id)
        assert eval_data["template_id"] == str(word_count_eval_template.id)
        assert eval_data["name"] == "structure_happy_path"
        assert eval_data["template_name"] == word_count_eval_template.name
        assert eval_data["description"] == word_count_eval_template.description
        assert eval_data["required_keys"] == ["text"]
        assert eval_data["mapping"] == {"text": "transcript"}
        assert eval_data["params"] == {"min_words": 2, "max_words": 8}
        assert eval_data["selected_model"] == "turing_small"
        assert eval_data["error_localizer"] is False
        assert eval_data["kb_id"] is None
        assert eval_data["api_key_available"] is False
        assert "function_params_schema" in eval_data
        assert "config" in eval_data

    def test_get_structure_bad_eval_config_id_returns_404(
        self, auth_client, run_test_with_v10_scenario
    ):
        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{uuid4()}/get-structure/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_structure_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
        word_count_eval_template,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other workspace get-structure",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test For Structure",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        hidden_config = SimulateEvalConfig.objects.create(
            name="hidden_structure_config",
            eval_template=word_count_eval_template,
            run_test=hidden_run_test,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{hidden_run_test.id}"
            f"/eval-configs/{hidden_config.id}/get-structure/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_structure_unauthenticated_returns_401(
        self,
        api_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="unauth_structure",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
        )

        response = api_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{eval_config.id}/get-structure/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_get_structure_populated_body_key_equivalence(
        self,
        auth_client,
        run_test_with_v10_scenario,
        word_count_eval_template,
    ):
        eval_config = SimulateEvalConfig.objects.create(
            name="structure_body_key_equivalence",
            eval_template=word_count_eval_template,
            run_test=run_test_with_v10_scenario,
            config={"params": {"min_words": 2, "max_words": 8}},
            mapping={"text": "transcript"},
            model="turing_small",
            error_localizer=False,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}"
            f"/eval-configs/{eval_config.id}/get-structure/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["status"] is True
        assert set(body["result"].keys()) == {"eval"}

        # The documented contract lives in EvalConfigStructureSerializer.
        expected_keys = {
            "id",
            "template_id",
            "name",
            "reason_column",
            "eval_tags",
            "description",
            "required_keys",
            "optional_keys",
            "variable_keys",
            "run_prompt_column",
            "template_name",
            "mapping",
            "config",
            "params",
            "function_params_schema",
            "models",
            "selected_model",
            "error_localizer",
            "kb_id",
            "output",
            "config_params_desc",
            "config_params_option",
            "api_key_available",
        }
        assert expected_keys <= set(body["result"]["eval"].keys()), (
            "get-structure response missing contract keys: "
            f"{expected_keys - set(body['result']['eval'].keys())}"
        )


@pytest.mark.integration
@pytest.mark.api
class TestRunTestStatusView:
    """Functional tests for GET /simulate/run-tests/<run_test_id>/status/."""

    def test_get_status_returns_execution_progress_shape(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=2,
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.PENDING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )

        response = auth_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/status/"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["run_test_id"] == str(run_test_with_v10_scenario.id)
        assert body["execution_id"] == str(test_execution.id)
        assert body["status"] == TestExecution.ExecutionStatus.COMPLETED
        assert body["total_scenarios"] == 2
        assert body["total_calls"] == 2
        assert body["completed_calls"] == 1
        assert body["failed_calls"] == 0
        assert body["success_rate"] == 50.0
        assert "message" in body

    def test_get_status_not_found_returns_404(self, auth_client):
        response = auth_client.get(f"/simulate/run-tests/{uuid4()}/status/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_status_other_workspace_returns_404(
        self,
        auth_client,
        organization,
        user,
        agent_definition,
    ):
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other workspace status",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test For Status",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )

        response = auth_client.get(f"/simulate/run-tests/{hidden_run_test.id}/status/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_status_unauthenticated_returns_401(
        self, api_client, run_test_with_v10_scenario
    ):
        response = api_client.get(
            f"/simulate/run-tests/{run_test_with_v10_scenario.id}/status/"
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


@pytest.mark.integration
@pytest.mark.api
class TestActiveRunTestsView:
    """Functional tests for GET /simulate/run-tests/active/.

    The view sources its data from an in-memory dict on the executor rather
    than the database, so it neither enumerates seeded RunTests nor scopes by
    workspace. These tests lock in the response envelope (``active_tests``,
    ``total_active``), assert the executor dict is what the view surfaces, and
    xfail the workspace-scope gap for follow-up.
    """

    def test_active_tests_returns_envelope_from_executor(self, auth_client):
        run_test_id_a = str(uuid4())
        run_test_id_b = str(uuid4())
        fake_active = {
            run_test_id_a: {"status": "running", "run_test_id": run_test_id_a},
            run_test_id_b: {"status": "running", "run_test_id": run_test_id_b},
        }

        with patch(
            "simulate.views.run_test.TestExecutor.get_all_active_tests",
            return_value=fake_active,
        ):
            response = auth_client.get("/simulate/run-tests/active/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["total_active"] == 2
        assert set(body["active_tests"].keys()) == {run_test_id_a, run_test_id_b}

    def test_active_tests_completed_run_test_absent(
        self, auth_client, run_test_with_v10_scenario
    ):
        TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )

        response = auth_client.get("/simulate/run-tests/active/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        # Fresh executor instance has an empty in-memory active_tests dict.
        assert body["total_active"] == 0
        assert body["active_tests"] == {}
        assert str(run_test_with_v10_scenario.id) not in body["active_tests"]

    def test_active_tests_unauthenticated_returns_401(self, api_client):
        response = api_client.get("/simulate/run-tests/active/")

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


@pytest.mark.integration
@pytest.mark.api
class TestCallExecutionAPIView:
    """Functional tests for GET /simulate/api/call-executions/.

    The view filters to ``simulation_call_type=VOICE`` so seeded fixtures must
    use the VOICE type for the endpoint to return them.
    """

    def test_list_call_executions_returns_seeded_voice_calls(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        seeded = [
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario_with_prompt_version,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.VOICE,
            )
            for _ in range(3)
        ]

        response = auth_client.get("/simulate/api/call-executions/?limit=100")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert "count" in body
        assert "results" in body
        assert "total_pages" in body
        assert "current_page" in body
        assert body["count"] >= 3
        listed_ids = {str(row["id"]) for row in body["results"]}
        for call_execution in seeded:
            assert str(call_execution.id) in listed_ids

    def test_list_call_executions_other_workspace_excluded(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
        organization,
        user,
        agent_definition,
    ):
        own_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        own_call = CallExecution.objects.create(
            test_execution=own_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
        )

        other_workspace = Workspace.no_workspace_objects.create(
            name="Other workspace call executions",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden_run_test = RunTest.no_workspace_objects.create(
            name="Hidden Run Test Call Executions List",
            organization=organization,
            workspace=other_workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        hidden_execution = TestExecution.no_workspace_objects.create(
            run_test=hidden_run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        hidden_call = CallExecution.no_workspace_objects.create(
            test_execution=hidden_execution,
            scenario=scenario_with_prompt_version,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
        )

        response = auth_client.get("/simulate/api/call-executions/?limit=100")

        assert response.status_code == status.HTTP_200_OK, response.content
        listed_ids = {str(row["id"]) for row in response.json()["results"]}
        assert str(own_call.id) in listed_ids
        assert str(hidden_call.id) not in listed_ids

    def test_list_call_executions_pagination_limits_and_reports_total_pages(
        self,
        auth_client,
        run_test_with_v10_scenario,
        scenario_with_prompt_version,
    ):
        test_execution = TestExecution.objects.create(
            run_test=run_test_with_v10_scenario,
            status=TestExecution.ExecutionStatus.COMPLETED,
            total_scenarios=1,
        )
        for _ in range(15):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario_with_prompt_version,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.VOICE,
            )

        response = auth_client.get("/simulate/api/call-executions/?limit=5&page=1")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert len(body["results"]) == 5
        assert body["count"] >= 15
        assert body["current_page"] == 1
        # 15 rows at 5/page = at least 3 pages; additional pre-existing rows
        # only grow the page count.
        assert body["total_pages"] >= 3

    def test_list_call_executions_unauthenticated_returns_401(self, api_client):
        response = api_client.get("/simulate/api/call-executions/")

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )


@pytest.mark.integration
@pytest.mark.api
class TestRunTestListEnvironmentRunsFilter:
    """environment_runs=true keeps only run tests owned by a hosted harness job."""

    def test_environment_runs_filters_results_and_count_in_mixed_org(
        self, auth_client, organization, workspace, agent_definition
    ):
        env_alpha = RunTest.objects.create(
            name="Env run alpha",
            organization=organization,
            workspace=workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        env_beta = RunTest.objects.create(
            name="Env run beta",
            organization=organization,
            workspace=workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        plain_one = RunTest.objects.create(
            name="Plain run alpha",
            organization=organization,
            workspace=workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        plain_two = RunTest.objects.create(
            name="Plain run beta",
            organization=organization,
            workspace=workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        _link_harness_job(env_alpha)
        _link_harness_job(env_beta)

        # Without the flag, all four run tests appear.
        unfiltered = auth_client.get("/simulate/run-tests/")
        assert unfiltered.status_code == status.HTTP_200_OK, unfiltered.content
        unfiltered_body = unfiltered.json()
        unfiltered_ids = {row["id"] for row in unfiltered_body["results"]}
        assert unfiltered_body["count"] == 4
        assert unfiltered_ids == {
            str(env_alpha.id),
            str(env_beta.id),
            str(plain_one.id),
            str(plain_two.id),
        }

        # With environment_runs=false, behavior is unchanged.
        false_resp = auth_client.get("/simulate/run-tests/?environment_runs=false")
        assert false_resp.status_code == status.HTTP_200_OK, false_resp.content
        assert false_resp.json()["count"] == 4

        # With environment_runs=true, only hosted-harness runs appear with exact count.
        filtered = auth_client.get("/simulate/run-tests/?environment_runs=true")
        assert filtered.status_code == status.HTTP_200_OK, filtered.content
        filtered_body = filtered.json()
        assert filtered_body["count"] == 2
        assert {row["id"] for row in filtered_body["results"]} == {
            str(env_alpha.id),
            str(env_beta.id),
        }

        # Combines cleanly with search and summary=true.
        combined = auth_client.get(
            "/simulate/run-tests/?environment_runs=true&search=alpha&summary=true"
        )
        assert combined.status_code == status.HTTP_200_OK, combined.content
        combined_body = combined.json()
        assert combined_body["count"] == 1
        assert [row["id"] for row in combined_body["results"]] == [str(env_alpha.id)]

    def test_environment_runs_never_returns_other_organization_runs(
        self, auth_client, organization, workspace, agent_definition
    ):
        from accounts.models.organization import Organization

        own_env = RunTest.objects.create(
            name="Own org environment run",
            organization=organization,
            workspace=workspace,
            agent_definition=agent_definition,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        _link_harness_job(own_env)

        other_org = Organization.objects.create(name="Other env runs org")
        other_workspace = Workspace.objects.create(
            name="Other env workspace", organization=other_org
        )
        other_agent = AgentDefinition.objects.create(
            agent_name="Other org agent",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=other_org,
            workspace=other_workspace,
            languages=["en"],
        )
        other_env = RunTest.objects.create(
            name="Other org environment run",
            organization=other_org,
            workspace=other_workspace,
            agent_definition=other_agent,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        _link_harness_job(other_env)

        response = auth_client.get("/simulate/run-tests/?environment_runs=true")
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["count"] == 1
        assert [row["id"] for row in body["results"]] == [str(own_env.id)]
