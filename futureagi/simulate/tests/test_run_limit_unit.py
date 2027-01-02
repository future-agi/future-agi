"""Simulation credits count in the unit an API caller names: $0.01 credits for a request
that names none, $1.00 credits with the header X-FI-Credit-Unit: usd_1, both for the
amounts it sends and for the amounts of its answer."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentFixRun,
    HostedHarnessJob,
    RunTest,
    SimulateEvalConfig,
    SimulationRunPolicy,
)
from simulate.services.agent_epoch_constraints import stored_epoch_constraints
from simulate.services.harness_evals import EVAL_RUN_CREDITS, JUDGED_EVAL_RUN_CREDITS
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.services.run_limit_unit import (
    CREDIT_UNIT_HEADER,
    in_cent_credits,
    shown_credit_places,
)
from simulate.tests import test_run_budgets
from simulate.tests.test_agent_fix_api import _launch_body
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - pytest fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import environment as environment
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_run_budgets import (  # noqa: F401 - pytest fixtures
    _env_with_scenarios,
)
from simulate.tests.test_run_budgets import cloud_billing as cloud_billing
from simulate.tests.test_run_budgets import finished_run as finished_run
from simulate.tests.test_run_budgets import workflow as workflow

pytestmark = pytest.mark.django_db

EPOCHS = "/simulate/api/agent-fix-runs"
POLICY = "/simulate/api/run-policy/"
DOLLAR_UNIT = {"HTTP_X_FI_CREDIT_UNIT": "usd_1"}
# What a caller sends, and how many of its credits are one US dollar.
UNITS = pytest.mark.parametrize(
    ("unit", "per_usd"),
    [({}, 100), (DOLLAR_UNIT, 1)],
    ids=["no-unit", "dollar-unit"],
)


class TestAnswer:
    def test_a_run_cost_and_its_breakdown(self):
        cost = {
            "credits": 1.4,
            "basis": "list_rate",
            "max_credits": Decimal("5.00"),
            "final_credits": None,
            "not_started": 3,
            "by_action": [
                {
                    "quantity": 24.0,
                    "rate_credits": 0.0014,
                    "memory_gib_hours": 48.0,
                    "memory_rate_credits": 0.0011,
                    "credits": 0.0864,
                }
            ],
        }
        assert in_cent_credits({"execution": {"cost": cost}, "total": 5}) == {
            "execution": {
                "cost": {
                    "credits": 140,
                    "basis": "list_rate",
                    "max_credits": 500,
                    "final_credits": None,
                    "not_started": 3,
                    "by_action": [
                        {
                            "quantity": 24.0,
                            "rate_credits": 0.14,
                            "memory_gib_hours": 48.0,
                            "memory_rate_credits": 0.11,
                            "credits": 8.64,
                        }
                    ],
                }
            },
            "total": 5,
        }

    def test_an_unlimited_plan_stays_unlimited(self):
        quotas = {"monthly_spend_limit_credits": -1, "monthly_spend_credits": 2.5}
        assert in_cent_credits({"quotas": quotas})["quotas"] == {
            "monthly_spend_limit_credits": -1,
            "monthly_spend_credits": 250,
        }

    def test_a_refusal_names_the_amount_in_its_text_too(self):
        refused = HostedHarnessError(
            "run_limit_over_policy",
            "Run limit cannot exceed the workspace maximum of 12.50 credits.",
            status_code=422,
            details={"max_allowed": Decimal("12.50")},
        )
        shown = in_cent_credits(refused.as_dict())
        assert shown["max_allowed"] == 1250
        assert shown["message"] == (
            "Run limit cannot exceed the workspace maximum of 1,250 credits."
        )

    def test_other_values_are_left_alone(self):
        answer = {
            # Billed AI credits were $0.01 before and still are.
            "consumption": {"ai_credits": 12.0},
            # A customer's own values, whatever their names.
            "variables": {"max_credits": 7},
            "error": "usage_paused",
            "message": "You used 10 credits.",
            "limit": 10,
        }
        assert in_cent_credits(answer) == answer

    @pytest.mark.parametrize("error", ["A valid integer is required.", ["Too low."]])
    def test_the_error_of_a_refused_field_is_left_alone(self, error):
        assert in_cent_credits({"budget_credits": error}) == {"budget_credits": error}

    def test_regrade_available_and_evaluations_convert_estimates(self):
        payload = {
            "execution": {
                "regrade_available": {
                    "changed_evals": [{"id": "e-1", "name": "Policy"}],
                    "tool_evaluation_added": False,
                    "regrade_call_count": 50,
                    "scenario_count": 50,
                    "estimated_credits": 1.0,
                }
            },
            "evaluations": [
                {"name": "code_eval", "credits_per_run": EVAL_RUN_CREDITS},
                {"name": "llm_eval", "credits_per_run": JUDGED_EVAL_RUN_CREDITS},
            ],
        }
        converted = in_cent_credits(payload)
        assert converted["execution"]["regrade_available"] == {
            "changed_evals": [{"id": "e-1", "name": "Policy"}],
            "tool_evaluation_added": False,
            "regrade_call_count": 50,
            "scenario_count": 50,
            "estimated_credits": 100,
        }
        assert converted["evaluations"] == [
            {"name": "code_eval", "credits_per_run": 0.05},
            {"name": "llm_eval", "credits_per_run": 0.1},
        ]

        detail_evals = {
            "evaluations": {
                "selected": [
                    {"name": "llm_eval", "credits_per_run": JUDGED_EVAL_RUN_CREDITS}
                ],
                "suggested": [
                    {"name": "code_eval", "credits_per_run": EVAL_RUN_CREDITS}
                ],
                "results": [],
            }
        }
        assert in_cent_credits(detail_evals) == {
            "evaluations": {
                "selected": [{"name": "llm_eval", "credits_per_run": 0.1}],
                "suggested": [{"name": "code_eval", "credits_per_run": 0.05}],
                "results": [],
            }
        }


class TestRunLimit:
    @pytest.mark.parametrize("sent", [0, -5, "abc"])
    def test_a_maximum_that_is_no_amount_is_refused(
        self, auth_client, workspace, cloud_billing, sent
    ):
        refused = auth_client.put(POLICY, {"max_run_credits": sent}, format="json")

        assert refused.status_code == 400, refused.content
        assert not SimulationRunPolicy.no_workspace_objects.filter(
            workspace=workspace
        ).exists()

    @UNITS
    def test_the_workspace_maximum_is_saved_and_read_in_the_callers_unit(
        self, auth_client, workspace, cloud_billing, unit, per_usd
    ):
        saved = auth_client.put(
            POLICY, {"max_run_credits": 5 * per_usd}, format="json", **unit
        )

        assert saved.status_code == 200, saved.content
        assert saved.json()["max_run_credits"] == 5 * per_usd
        row = SimulationRunPolicy.no_workspace_objects.get(workspace=workspace)
        assert row.max_run_credits == Decimal("5.00")
        shown = auth_client.get(POLICY, **unit).json()
        assert shown["max_run_credits"] == 5 * per_usd

    @UNITS
    def test_the_build_estimate_follows_the_callers_unit_on_get_and_put(
        self, auth_client, user, workspace, cloud_billing, unit, per_usd
    ):
        from simulate.tests.test_build_cost import (
            _add_attempt,
            _add_key_and_request,
            _make_build_job,
        )

        for credits in (40, 77.54):
            job = _make_build_job(user.organization, workspace)
            _add_key_and_request(
                job, _add_attempt(job), report={"records": [{"credits": credits}]}
            )

        expected = {
            "available": True,
            "reason": None,
            "low": 0.4 * per_usd,
            "high": 77.54 if per_usd == 100 else 0.78,
            "basis_builds": 2,
        }
        got = auth_client.get(POLICY, **unit)
        assert got.status_code == 200, got.content
        assert got.json()["build_estimate"] == expected

        saved = auth_client.put(
            POLICY, {"max_run_credits": 5 * per_usd}, format="json", **unit
        )
        assert saved.status_code == 200, saved.content
        assert saved.json()["build_estimate"] == expected

    def test_a_part_of_a_cent_credit_never_lowers_the_maximum(
        self, auth_client, workspace, cloud_billing
    ):
        saved = auth_client.put(POLICY, {"max_run_credits": 50}, format="json")

        assert saved.json()["max_run_credits"] == 50
        row = SimulationRunPolicy.no_workspace_objects.get(workspace=workspace)
        assert row.max_run_credits == Decimal("0.50")

    @UNITS
    def test_an_environment_run_stops_at_the_dollars_the_caller_named(
        self,
        auth_client,
        user,
        workspace,
        settings,
        cloud_billing,
        workflow,
        unit,
        per_usd,
    ):
        environment = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization, workspace=workspace, max_run_credits=10
        )
        run = f"/simulate/api/harness-environments/{environment.id}/run/"

        started = auth_client.post(
            run,
            {"scenario_ids": ["scenario-a"], "max_credits": 5 * per_usd},
            format="json",
            HTTP_IDEMPOTENCY_KEY="unit-within",
            **unit,
        )

        assert started.status_code == 202, started.content
        assert started.json()["max_credits"] == 5 * per_usd
        job = HostedHarnessJob.no_workspace_objects.get(id=started.json()["job_id"])
        assert job.max_credits == Decimal("5.00")

        over = auth_client.post(
            run,
            {"scenario_ids": ["scenario-a"], "max_credits": 11 * per_usd},
            format="json",
            HTTP_IDEMPOTENCY_KEY="unit-over",
            **unit,
        )
        assert over.status_code == 422, over.content
        assert over.json()["error"] == "run_limit_over_policy"
        assert over.json()["max_allowed"] == 10 * per_usd

        read = auth_client.get(f"/simulate/api/harness-jobs/{job.id}/", **unit)
        assert read.status_code == 200, read.content
        assert read.json()["cost"]["max_credits"] == 5 * per_usd

    @UNITS
    def test_the_preview_and_the_run_page_count_in_the_callers_unit(
        self,
        auth_client,
        user,
        workspace,
        settings,
        cloud_billing,
        workflow,
        unit,
        per_usd,
    ):
        environment = _env_with_scenarios(user, workspace, settings)
        SimulationRunPolicy.no_workspace_objects.create(
            organization=user.organization, workspace=workspace, max_run_credits=10
        )
        base = f"/simulate/api/harness-environments/{environment.id}"

        plan = auth_client.get(f"{base}/run-plan/", **unit)
        assert plan.status_code == 200, plan.content
        assert plan.json()["cost"]["max_allowed"] == 10 * per_usd

        started = auth_client.post(
            f"{base}/run/",
            {"scenario_ids": ["scenario-a"]},
            format="json",
            HTTP_IDEMPOTENCY_KEY="unit-default",
            **unit,
        ).json()
        page = auth_client.get(
            f"/simulate/v3/test-executions/{started['test_execution_id']}/calls/",
            **unit,
        )
        assert page.status_code == 200, page.content
        assert page.json()["execution"]["cost"]["max_credits"] == 10 * per_usd

    @UNITS
    def test_regrade_available_estimate_counts_in_the_callers_unit(
        self, auth_client, user, finished_run, cloud_billing, unit, per_usd
    ):
        template = EvalTemplate.objects.create(
            name="regrade_unit_check",
            eval_type="llm",
            config={"required_keys": ["output"], "output": "Pass/Fail"},
            criteria="Agent is polite.",
            organization=user.organization,
        )
        cfg = SimulateEvalConfig.objects.create(
            name="Policy Check",
            eval_template=template,
            run_test=finished_run.run_test,
            config={"criteria": "Initial rubric"},
            mapping={"output": "transcript"},
        )
        execution = finished_run.test_execution
        execution.execution_metadata = {
            **(execution.execution_metadata or {}),
            GRADING_SNAPSHOT_KEY: build_grading_snapshot(finished_run.run_test),
        }
        execution.save(update_fields=["execution_metadata"])

        cfg.config = {"criteria": "Stricter rubric"}
        cfg.save(update_fields=["config", "updated_at"])

        page = auth_client.get(
            f"/simulate/v3/test-executions/{execution.id}/calls/", **unit
        )
        assert page.status_code == 200, page.content
        regrade = page.json()["execution"]["regrade_available"]
        assert regrade is not None
        # finished_run has 2 completed calls at 0.02 $1-credits each = 0.04 ($1) / 4 ($0.01).
        assert Decimal(str(regrade["estimated_credits"])) == Decimal("0.04") * per_usd

    @UNITS
    def test_available_evaluations_credits_per_run_counts_in_the_callers_unit(
        self, auth_client, user, workspace, settings, unit, per_usd
    ):
        env = _env_with_scenarios(user, workspace, settings, modality="text")
        EvalTemplate.objects.create(
            name="unit_code_eval",
            description="Code check",
            config={"required_keys": ["conversation"]},
            eval_tags=["Agents"],
            owner="user",
            eval_id=0,
            eval_type="code",
            organization=user.organization,
            workspace=workspace,
        )
        EvalTemplate.objects.create(
            name="unit_llm_eval",
            description="Judge check",
            config={"required_keys": ["conversation"]},
            eval_tags=["Agents"],
            owner="user",
            eval_id=0,
            eval_type="llm",
            organization=user.organization,
            workspace=workspace,
        )

        resp = auth_client.get(
            f"/simulate/api/harness-environments/{env.id}/evaluations/available/",
            **unit,
        )
        assert resp.status_code == 200, resp.content
        by_name = {
            entry["name"]: Decimal(str(entry["credits_per_run"]))
            for entry in resp.json()["evaluations"]
        }
        assert by_name["unit_code_eval"] == Decimal(str(EVAL_RUN_CREDITS)) * per_usd
        assert (
            by_name["unit_llm_eval"] == Decimal(str(JUDGED_EVAL_RUN_CREDITS)) * per_usd
        )


class TestSmallAmount:
    """An amount is rounded to a hundredth of the credit the caller counts in."""

    @pytest.mark.parametrize(
        ("unit", "simulation", "evaluations", "total"),
        [({}, 0.34, 1.12, 1.46), (DOLLAR_UNIT, 0, 0.01, 0.01)],
        ids=["no-unit", "dollar-unit"],
    )
    def test_in_a_run_cost(
        self,
        auth_client,
        finished_run,
        cloud_billing,
        unit,
        simulation,
        evaluations,
        total,
    ):
        HostedHarnessJob.no_workspace_objects.filter(id=finished_run.id).update(
            fix_cost_usd=Decimal("0.0034"),
            fix_eval_cost_usd=Decimal("0.0112"),
            final_usd=Decimal("0.0146"),
            cost_final_at=timezone.now(),
        )

        read = auth_client.get(f"/simulate/api/harness-jobs/{finished_run.id}/", **unit)
        page = auth_client.get(
            f"/simulate/v3/test-executions/{finished_run.test_execution_id}/calls/",
            **unit,
        )

        assert read.status_code == 200, read.content
        cost = read.json()["cost"]
        assert (cost["credits"], cost["final_credits"]) == (total, total)
        lines = {line["action"]: line["credits"] for line in cost["by_action"]}
        assert (lines["simulation"], lines["evaluations"]) == (simulation, evaluations)
        assert page.status_code == 200, page.content
        assert page.json()["execution"]["cost"]["credits"] == total

    @pytest.mark.parametrize(
        ("unit", "per_call", "six_calls"),
        [({}, 0.068, 0.41), (DOLLAR_UNIT, 0, 0)],
        ids=["no-unit", "dollar-unit"],
    )
    def test_in_an_estimate(
        self,
        auth_client,
        user,
        workspace,
        settings,
        cloud_billing,
        unit,
        per_call,
        six_calls,
    ):
        environment = _env_with_scenarios(
            user, workspace, settings, keys=[f"s-{i}" for i in range(6)]
        )
        test_run_budgets.TestRunCostEstimator()._add_finalized_run(
            environment, billable_calls=5, sim_usd=Decimal("0.0034")
        )

        plan = auth_client.get(
            f"/simulate/api/harness-environments/{environment.id}/run-plan/", **unit
        )

        assert plan.status_code == 200, plan.content
        cost = plan.json()["cost"]
        assert cost["available"] is True
        assert (cost["per_call_low"], cost["per_call_high"]) == (per_call, per_call)
        assert (cost["low"], cost["high"]) == (six_calls, six_calls)

    def test_the_rounding_ends_with_the_answer(self, auth_client, workspace):
        assert auth_client.get(POLICY).status_code == 200
        assert shown_credit_places() == 2


@pytest.fixture
def epochs_on(any_suite_may_launch, temporal, versioning_on):  # noqa: F811
    with (
        patch("simulate.views.agent_fix.check_ee_feature"),
        patch("simulate.services.agent_fix_runs.require_agent_fix_usage"),
    ):
        yield


@pytest.mark.usefixtures("epochs_on")
class TestEpochBudget:
    @UNITS
    def test_launch_options_sent_back_start_the_default_budget(
        self, auth_client, source_run, unit, per_usd
    ):
        options = auth_client.get(
            f"{EPOCHS}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
            **unit,
        ).json()
        assert options["defaults"]["budget_credits"] == 15 * per_usd
        assert options["limits"]["budget_credits_max"] == 500 * per_usd

        started = auth_client.post(
            f"{EPOCHS}/",
            _launch_body(
                source_run, budget_credits=options["defaults"]["budget_credits"]
            ),
            format="json",
            **unit,
        )

        assert started.status_code == 201, started.content
        assert started.json()["request"]["budget_credits"] == 15 * per_usd
        fix_run = AgentFixRun.no_workspace_objects.get(id=started.json()["id"])
        assert fix_run.request["budget_usd"] == 15.0

    @pytest.mark.parametrize(("sent", "usd"), [(300, 3.0), (50, 0.5), (1500, 15.0)])
    def test_a_budget_without_a_unit_keeps_its_dollars(
        self, auth_client, source_run, sent, usd
    ):
        started = auth_client.post(
            f"{EPOCHS}/", _launch_body(source_run, budget_credits=sent), format="json"
        )

        assert started.status_code == 201, started.content
        assert started.json()["request"]["budget_credits"] == sent
        fix_run = AgentFixRun.no_workspace_objects.get(id=started.json()["id"])
        assert fix_run.request["budget_usd"] == usd

    @pytest.mark.parametrize(
        ("unit", "spent"),
        [({}, 0.34), (DOLLAR_UNIT, 0)],
        ids=["no-unit", "dollar-unit"],
    )
    def test_a_small_amount_spent_is_shown_in_the_callers_unit(
        self, auth_client, source_run, unit, spent
    ):
        started = auth_client.post(
            f"{EPOCHS}/", _launch_body(source_run, budget_credits=300), format="json"
        ).json()
        AgentFixRun.no_workspace_objects.filter(id=started["id"]).update(
            spent_usd=Decimal("0.0034")
        )

        shown = auth_client.get(f"{EPOCHS}/{started['id']}/", **unit)

        assert shown.status_code == 200, shown.content
        assert shown.json()["spent_credits"] == spent
        assert shown.json()["lineage_spent_credits"] == spent

    @pytest.mark.parametrize("sent", [0, 50001, "abc"])
    def test_a_budget_that_is_no_amount_starts_nothing(
        self, auth_client, source_run, sent
    ):
        refused = auth_client.post(
            f"{EPOCHS}/", _launch_body(source_run, budget_credits=sent), format="json"
        )

        assert refused.status_code == 400, refused.content
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_dollar_budget_past_the_maximum_is_refused(self, auth_client, source_run):
        refused = auth_client.post(
            f"{EPOCHS}/",
            _launch_body(source_run, budget_credits=1500),
            format="json",
            HTTP_X_FI_CREDIT_UNIT="usd_1",
        )

        assert refused.status_code == 400, refused.content
        assert not AgentFixRun.no_workspace_objects.exists()

    @UNITS
    def test_an_agents_default_budget_is_saved_in_the_callers_unit(
        self, auth_client, environment, unit, per_usd
    ):
        agent = environment.agent_version.agent_definition

        saved = auth_client.put(
            f"/simulate/agent-definitions/{agent.id}/edit/",
            {"epoch_constraints": {"budget_credits": 25 * per_usd}},
            format="json",
            **unit,
        )

        assert saved.status_code == 200, saved.content
        shown = saved.json()["agent"]["epoch_constraints"]
        assert shown["budget_credits"] == 25 * per_usd
        agent.refresh_from_db()
        agent._state.fields_cache.pop("epoch_constraints_record", None)
        assert stored_epoch_constraints(agent)["budget_credits"] == 25

    @UNITS
    def test_a_run_test_shows_its_agents_default_budget_as_the_agent_does(
        self, auth_client, environment, user, workspace, unit, per_usd
    ):
        agent = environment.agent_version.agent_definition
        run_test = RunTest.objects.create(
            name="Shows its agent",
            organization=user.organization,
            workspace=workspace,
            agent_definition=agent,
            source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        )
        one = f"/simulate/run-tests/{run_test.id}/"

        def budget(card):
            constraints = card["agent_definition_detail"]["epoch_constraints"]
            return constraints["budget_credits"]

        shown = auth_client.get(f"/simulate/agent-definitions/{agent.id}/", **unit)
        assert shown.json()["epoch_constraints"]["budget_credits"] == 15 * per_usd
        read = auth_client.get(one, **unit)
        assert read.status_code == 200, read.content
        assert budget(read.json()) == 15 * per_usd
        for route in ("/simulate/run-tests/", "/simulate/api/run-tests/"):
            listed = auth_client.get(route, **unit)
            assert listed.status_code == 200, listed.content
            [card] = [
                card
                for card in listed.json()["results"]
                if card["id"] == str(run_test.id)
            ]
            assert budget(card) == 15 * per_usd
        for route in (one, f"{one}components/"):
            saved = auth_client.patch(
                route, {"agent_definition_id": str(agent.id)}, format="json", **unit
            )
            assert saved.status_code == 200, saved.content
            assert budget(saved.json()) == 15 * per_usd


def test_a_browser_may_name_its_unit():
    assert CREDIT_UNIT_HEADER.lower() in django_settings.CORS_ALLOW_HEADERS
