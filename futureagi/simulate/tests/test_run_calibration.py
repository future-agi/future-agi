"""Human calibration of a finished run's graders: overrides, agreement and re-grade."""

from __future__ import annotations

import uuid
from collections import namedtuple
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils import agreement
from simulate.models import (
    AgentDefinition,
    CallExecution,
    RunTest,
    RunVerdictOverride,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services import run_calibration
from tfc.constants.roles import OrganizationRoles

ENTITLEMENT_TARGET = "ee.usage.services.entitlements.Entitlements.check_feature"
FeatCheck = namedtuple("FeatCheck", ["allowed", "reason"])


@pytest.fixture(autouse=True)
def allow_agreement():
    """Allow has_agreement_metrics so the tests reach the calibration code."""
    try:
        import ee.usage.services.entitlements  # noqa: F401
    except ImportError:
        yield
        return
    with patch(ENTITLEMENT_TARGET, return_value=FeatCheck(True, "test-allowed")):
        yield


def _verdict(passed: bool) -> dict:
    return {
        "name": "Politeness",
        "output": "Passed" if passed else "Failed",
        "output_type": "Pass/Fail",
        "status": "Completed",
    }


def _make_run(organization, workspace, *, run_status="completed", calls=0):
    agent = AgentDefinition.objects.create(
        agent_name=f"Calibration Agent {uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for calibration tests",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name="Calibration Scenario",
        description="Scenario for calibration tests",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Calibration Run",
        description="Run for calibration tests",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    template = EvalTemplate.objects.create(
        name=f"Politeness {uuid.uuid4().hex[:6]}",
        config={"required_keys": ["conversation"]},
        organization=organization,
    )
    config = SimulateEvalConfig.objects.create(
        name="Politeness",
        eval_template=template,
        run_test=run_test,
        mapping={"conversation": "transcript"},
        config={},
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=run_status,
        total_scenarios=1,
        total_calls=calls,
        agent_definition=agent,
    )
    # Kept on the run, so a call can be added outside the bound workspace.
    execution.calibration_scenario = scenario
    return execution, config


def _add_call(execution, config, passed: bool | None):
    outputs = {} if passed is None else {str(config.id): _verdict(passed)}
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=execution.calibration_scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={"eval_started": True, "eval_completed": True},
        eval_outputs=outputs,
    )


def _overrides_url(execution):
    return f"/simulate/test-executions/{execution.id}/verdict-overrides/"


def _agreement_url(execution):
    return f"/simulate/test-executions/{execution.id}/grader-agreement/"


def _regrade_url(execution):
    return f"/simulate/test-executions/{execution.id}/grader-agreement/regrade/"


def _set(client, execution, call, config, verdict, note=""):
    return client.put(
        _overrides_url(execution),
        {
            "call_execution_id": str(call.id),
            "grader_key": str(config.id),
            "verdict": verdict,
            "note": note,
        },
        format="json",
    )


@pytest.fixture
def finished_run(db, organization, workspace):
    return _make_run(organization, workspace)


# --- the shared agreement maths ---------------------------------------------


class TestAgreementMaths:
    # Hand computation for the fixture below (judge, human):
    #   pass/pass x4, pass/fail x1, fail/pass x2, fail/fail x3  -> n = 10
    #   observed p_o = (4 + 3) / 10 = 0.7
    #   judge marginals: pass 5, fail 5; human marginals: pass 6, fail 4
    #   expected p_e = (5*6 + 5*4) / 10^2 = 50 / 100 = 0.5
    #   kappa = (p_o - p_e) / (1 - p_e) = (0.7 - 0.5) / 0.5 = 0.4
    #   constant-answer baseline: always "pass" (6 of 10 humans) -> 0.6
    PAIRS = (
        [("pass", "pass")] * 4
        + [("pass", "fail")] * 1
        + [("fail", "pass")] * 2
        + [("fail", "fail")] * 3
    )

    def test_hand_computed_fixture(self):
        summary = agreement.agreement_summary(self.PAIRS, ("pass", "fail"))
        assert summary == {
            "labelled": 10,
            "agreement_rate": 0.7,
            "cohens_kappa": 0.4,
            "baseline_label": "pass",
            "baseline_rate": 0.6,
        }

    def test_kappa_undefined_when_everyone_answers_the_same(self):
        assert agreement.cohens_kappa([("pass", "pass")] * 3) is None

    def test_empty(self):
        summary = agreement.agreement_summary([])
        assert summary["labelled"] == 0
        assert summary["agreement_rate"] is None
        assert summary["cohens_kappa"] is None
        assert summary["baseline_rate"] is None

    def test_baseline_tie_is_stable(self):
        label, rate = agreement.majority_baseline([("x", "fail"), ("x", "pass")])
        assert (label, rate) == ("fail", 0.5)


# --- overrides ----------------------------------------------------------------


@pytest.mark.django_db
class TestOverrides:
    def test_set_update_and_clear(self, auth_client, user, finished_run):
        execution, config = finished_run
        call = _add_call(execution, config, passed=True)

        response = _set(auth_client, execution, call, config, "fail", "rude closing")
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["verdict"] == "fail"
        assert body["note"] == "rude closing"
        assert body["is_mine"] is True

        response = _set(auth_client, execution, call, config, "pass")
        assert response.status_code == status.HTTP_200_OK
        overrides = RunVerdictOverride.objects.filter(call_execution=call)
        assert overrides.count() == 1
        assert overrides.get().verdict == "pass"
        assert overrides.get().reviewer_id == user.id
        assert overrides.get().eval_config_id == config.id

        listed = auth_client.get(_overrides_url(execution)).json()["overrides"]
        assert [row["verdict"] for row in listed] == ["pass"]

        response = auth_client.delete(
            _overrides_url(execution),
            {"call_execution_id": str(call.id), "grader_key": str(config.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"cleared": True}
        assert not RunVerdictOverride.objects.filter(call_execution=call).exists()

    def test_another_reviewer_keeps_their_own_verdict(self, user, finished_run):
        execution, config = finished_run
        call = _add_call(execution, config, passed=True)
        other = User.objects.create_user(
            email=f"reviewer-{uuid.uuid4().hex[:6]}@futureagi.com",
            password="pw-123456",
            name="Second Reviewer",
            organization=user.organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        for reviewer, verdict in ((user, "pass"), (other, "fail")):
            run_calibration.set_override(
                test_execution=execution,
                call_execution_id=call.id,
                grader_key=str(config.id),
                verdict=verdict,
                reviewer=reviewer,
            )
        assert RunVerdictOverride.objects.filter(call_execution=call).count() == 2

    @pytest.mark.parametrize("run_status", ["running", "evaluating", "pending"])
    def test_unfinished_run_is_refused(
        self, auth_client, organization, workspace, run_status
    ):
        execution, config = _make_run(organization, workspace, run_status=run_status)
        call = _add_call(execution, config, passed=True)
        response = _set(auth_client, execution, call, config, "pass")
        assert response.status_code == status.HTTP_409_CONFLICT
        assert not RunVerdictOverride.objects.exists()

    def test_call_of_another_run_is_refused(
        self, auth_client, organization, workspace, finished_run
    ):
        execution, config = finished_run
        other_run, other_config = _make_run(organization, workspace)
        stranger = _add_call(other_run, other_config, passed=True)
        response = _set(auth_client, execution, stranger, config, "pass")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unknown_verdict_is_refused(self, auth_client, finished_run):
        execution, config = finished_run
        call = _add_call(execution, config, passed=True)
        response = _set(auth_client, execution, call, config, "maybe")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


# --- organization and workspace scope ------------------------------------------


@pytest.fixture
def other_org_run(db):
    organization = Organization.objects.create(name="Other Organization")
    owner = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:6]}@futureagi.com",
        password="pw-123456",
        name="Other Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    execution, config = _make_run(organization, workspace)
    call = _add_call(execution, config, passed=True)
    return execution, config, call


@pytest.mark.django_db
class TestCrossOrganization:
    def test_every_endpoint_refuses_another_organizations_run(
        self, auth_client, other_org_run
    ):
        execution, config, call = other_org_run
        payload = {"call_execution_id": str(call.id), "grader_key": str(config.id)}
        responses = [
            auth_client.get(_overrides_url(execution)),
            _set(auth_client, execution, call, config, "pass"),
            auth_client.delete(_overrides_url(execution), payload, format="json"),
            auth_client.get(_agreement_url(execution)),
            auth_client.post(
                _regrade_url(execution), {"grader_key": str(config.id)}, format="json"
            ),
        ]
        assert [r.status_code for r in responses] == [status.HTTP_404_NOT_FOUND] * 5
        assert not RunVerdictOverride.objects.exists()

    def test_another_workspace_run_is_refused(self, auth_client, organization, user):
        other_workspace = Workspace.objects.create(
            name="Elsewhere",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        execution, config = _make_run(organization, other_workspace)
        call = _add_call(execution, config, passed=True)
        response = _set(auth_client, execution, call, config, "pass")
        assert response.status_code == status.HTTP_404_NOT_FOUND


# --- agreement ------------------------------------------------------------------


@pytest.mark.django_db
class TestAgreement:
    def test_agreement_matches_the_hand_computed_fixture(
        self, auth_client, finished_run
    ):
        execution, config = finished_run
        # Same (judge, human) pairs as TestAgreementMaths: kappa 0.4, rate 0.7,
        # baseline 0.6. Plus one n/a verdict and one unlabelled call, both left out.
        for judge, human in TestAgreementMaths.PAIRS:
            call = _add_call(execution, config, passed=judge == "pass")
            assert _set(auth_client, execution, call, config, human).status_code == 200
        na_call = _add_call(execution, config, passed=True)
        _set(auth_client, execution, na_call, config, "na")
        _add_call(execution, config, passed=False)

        response = auth_client.get(_agreement_url(execution))
        assert response.status_code == status.HTTP_200_OK
        (grader,) = response.json()["graders"]
        assert grader["grader_key"] == str(config.id)
        assert grader["name"] == "Politeness"
        assert grader["labelled"] == 10
        assert grader["labelled_calls"] == 10
        assert grader["not_applicable"] == 1
        assert grader["unscored"] == 0
        assert grader["agreement_rate"] == pytest.approx(0.7)
        assert grader["cohens_kappa"] == pytest.approx(0.4)
        assert grader["baseline_label"] == "pass"
        assert grader["baseline_rate"] == pytest.approx(0.6)

    def test_label_without_a_grader_verdict_is_unscored(
        self, auth_client, finished_run
    ):
        execution, config = finished_run
        call = _add_call(execution, config, passed=None)
        _set(auth_client, execution, call, config, "pass")
        (grader,) = auth_client.get(_agreement_url(execution)).json()["graders"]
        assert grader["labelled"] == 0
        assert grader["unscored"] == 1
        assert grader["cohens_kappa"] is None


# --- re-grade -------------------------------------------------------------------


def _fake_grade(verdicts):
    """Stand-in for one grading: write the revised grader's verdict on the call."""

    def grade(call_execution_id, eval_config_id):
        call = CallExecution.objects.get(id=call_execution_id)
        outputs = dict(call.eval_outputs or {})
        outputs[str(eval_config_id)] = _verdict(verdicts[call.id])
        call.eval_outputs = outputs
        call.save(update_fields=["eval_outputs"])

    return grade


@pytest.mark.django_db
class TestRegrade:
    def test_only_labelled_calls_are_graded_again(self, auth_client, finished_run):
        execution, config = finished_run
        agree = _add_call(execution, config, passed=True)
        disagree = _add_call(execution, config, passed=True)
        not_applicable = _add_call(execution, config, passed=True)
        unlabelled = _add_call(execution, config, passed=True)
        _set(auth_client, execution, agree, config, "pass")
        _set(auth_client, execution, disagree, config, "fail")
        _set(auth_client, execution, not_applicable, config, "na")

        # The revised grader now fails the call the reviewer failed.
        verdicts = {agree.id: True, disagree.id: False}
        with patch.object(
            run_calibration, "_grade_call", side_effect=_fake_grade(verdicts)
        ) as grade:
            response = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id)},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        graded = {call_id for call_id, _ in (c.args for c in grade.call_args_list)}
        assert graded == {agree.id, disagree.id}

        body = response.json()
        assert sorted(body["regraded_calls"]) == sorted(
            [str(agree.id), str(disagree.id)]
        )
        assert body["failed_calls"] == []
        assert body["before"]["agreement_rate"] == pytest.approx(0.5)
        assert body["after"]["agreement_rate"] == pytest.approx(1.0)
        assert body["after"]["labelled"] == 2

        for untouched in (unlabelled, not_applicable):
            untouched.refresh_from_db()
            assert untouched.eval_outputs[str(config.id)] == _verdict(True)

    def test_regrade_applies_a_revision_first(self, auth_client, finished_run):
        execution, config = finished_run
        call = _add_call(execution, config, passed=True)
        _set(auth_client, execution, call, config, "pass")
        with patch.object(
            run_calibration, "_grade_call", side_effect=_fake_grade({call.id: True})
        ):
            response = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id), "model": "turing_large"},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        config.refresh_from_db()
        assert config.model == "turing_large"

    @pytest.mark.parametrize(
        ("harness_managed", "use_harness_uuid5"),
        [
            pytest.param(True, False, id="stored-flag"),
            pytest.param(False, True, id="uuid5-belt"),
        ],
    )
    def test_regrade_refuses_editing_a_harness_managed_column(
        self, auth_client, finished_run, harness_managed, use_harness_uuid5
    ):
        from simulate.services.eval_config_edit import _HARNESS_EVAL_NAMESPACE

        execution, config = finished_run
        if use_harness_uuid5:
            harness_id = uuid.uuid5(
                _HARNESS_EVAL_NAMESPACE,
                f"{execution.run_test_id}:{config.eval_template_id}:Harness Judge",
            )
            config = SimulateEvalConfig.objects.create(
                id=harness_id,
                name="Harness Judge",
                eval_template=config.eval_template,
                run_test=execution.run_test,
                mapping={"conversation": "transcript"},
                config={},
                harness_managed=False,
            )
        else:
            config.harness_managed = harness_managed
            config.save(update_fields=["harness_managed"])
        original_model = config.model
        call = _add_call(execution, config, passed=True)
        _set(auth_client, execution, call, config, "pass")
        with patch.object(run_calibration, "_grade_call") as grade:
            response = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id), "model": "turing_large"},
                format="json",
            )
        assert response.status_code == status.HTTP_409_CONFLICT, response.content
        assert response.json()["code"] == "harness_result_column"
        grade.assert_not_called()
        config.refresh_from_db()
        assert config.model == original_model

    @pytest.mark.parametrize(
        "harness_run",
        [
            pytest.param(False, id="sdk-harness"),
            pytest.param(True, id="hosted-non-suite"),
        ],
    )
    def test_bare_regrade_refuses_sdk_and_non_suite_hosted_harness_columns(
        self, auth_client, finished_run, harness_run
    ):
        from simulate.models import SimulateEvalResult

        execution, config = finished_run
        user_template = EvalTemplate.objects.create(
            name=f"user_calibration_{uuid.uuid4().hex[:6]}",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            organization=execution.run_test.organization,
            workspace=execution.run_test.workspace,
            owner="user",
        )
        config.eval_template = user_template
        config.harness_managed = True
        config.mapping = {}
        config.save(update_fields=["eval_template", "harness_managed", "mapping"])
        call = _add_call(execution, config, passed=True)
        _set(auth_client, execution, call, config, "pass")

        with (
            patch(
                "simulate.services.harness_evals.is_harness_run_test",
                return_value=harness_run,
            ),
            patch.object(run_calibration, "_grade_call") as grade,
        ):
            agreement_resp = auth_client.get(_agreement_url(execution))
            regrade_resp = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id)},
                format="json",
            )

        assert agreement_resp.status_code == status.HTTP_200_OK
        assert agreement_resp.json()["graders"][0]["regradable"] is False
        assert regrade_resp.status_code == status.HTTP_409_CONFLICT, (
            regrade_resp.content
        )
        assert regrade_resp.json()["code"] == "harness_result_column"
        grade.assert_not_called()
        assert (
            SimulateEvalResult.objects.filter(
                call_execution=call, question_key=str(config.id)
            ).count()
            == 0
        )

    def test_bare_regrade_allows_hosted_builtin_suite_harness_column(
        self, auth_client, finished_run
    ):
        execution, config = finished_run
        suite_template = EvalTemplate.objects.create(
            name=f"suite_calibration_{uuid.uuid4().hex[:6]}",
            config={"required_keys": ["conversation"], "output": "Pass/Fail"},
            owner="system",
        )
        suite_config = SimulateEvalConfig.objects.create(
            name="Built-in Suite",
            eval_template=suite_template,
            run_test=execution.run_test,
            mapping={},
            config={},
            harness_managed=True,
        )
        call = _add_call(execution, suite_config, passed=True)
        _set(auth_client, execution, call, suite_config, "pass")

        with (
            patch(
                "simulate.services.harness_evals.is_harness_run_test",
                return_value=True,
            ),
            patch.object(
                run_calibration,
                "_grade_call",
                side_effect=_fake_grade({call.id: True}),
            ),
        ):
            agreement_resp = auth_client.get(_agreement_url(execution))
            regrade_resp = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(suite_config.id)},
                format="json",
            )

        assert agreement_resp.status_code == status.HTTP_200_OK
        suite_entry = next(
            row
            for row in agreement_resp.json()["graders"]
            if row["grader_key"] == str(suite_config.id)
        )
        assert suite_entry["regradable"] is True
        assert regrade_resp.status_code == status.HTTP_200_OK, regrade_resp.content

    def test_regrade_without_labels_is_refused(self, auth_client, finished_run):
        execution, config = finished_run
        _add_call(execution, config, passed=True)
        with patch.object(run_calibration, "_grade_call") as grade:
            response = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id)},
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        grade.assert_not_called()

    def test_regrade_of_an_unfinished_run_is_refused(
        self, auth_client, organization, workspace
    ):
        execution, config = _make_run(organization, workspace, run_status="running")
        with patch.object(run_calibration, "_grade_call") as grade:
            response = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id)},
                format="json",
            )
        assert response.status_code == status.HTTP_409_CONFLICT
        grade.assert_not_called()

    def test_grading_goes_through_the_runs_own_evaluation_path(self, finished_run):
        """The re-grade reuses the run's evaluation path, which bills each evaluation."""
        execution, config = finished_run
        call = _add_call(execution, config, passed=True)
        with patch(
            "simulate.services.test_executor.TestExecutor._run_simulate_evaluations"
        ) as evaluate:
            run_calibration._grade_call(call.id, config.id)
        evaluate.assert_called_once()
        kwargs = evaluate.call_args.kwargs
        assert kwargs["eval_config_ids"] == [str(config.id)]
        assert kwargs["skip_existing"] is False
        assert kwargs["skip_status_update"] is True
        assert evaluate.call_args.args[0].id == call.id

    def test_a_call_whose_regrade_raises_gets_its_verdict_back(
        self, auth_client, finished_run
    ):
        execution, config = finished_run
        good = _add_call(execution, config, passed=True)
        broken = _add_call(execution, config, passed=True)
        _set(auth_client, execution, good, config, "pass")
        _set(auth_client, execution, broken, config, "fail")
        grade_good = _fake_grade({good.id: False})

        def grade(call_id, eval_config_id):
            if call_id == broken.id:
                raise RuntimeError("grader crashed")
            grade_good(call_id, eval_config_id)

        with patch.object(run_calibration, "_grade_call", side_effect=grade):
            response = auth_client.post(
                _regrade_url(execution),
                {"grader_key": str(config.id)},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["failed_calls"] == [str(broken.id)]
        broken.refresh_from_db()
        # Not left pending: the verdict it held before the re-grade is back.
        assert broken.eval_outputs[str(config.id)] == _verdict(True)
        assert broken.call_metadata["eval_completed"] is True
        assert broken.call_metadata["eval_started"] is False


@pytest.mark.django_db
class TestAgreementEntitlement:
    def test_agreement_and_regrade_need_the_plan_feature(
        self, auth_client, finished_run
    ):
        pytest.importorskip("ee.usage.services.entitlements")
        execution, config = finished_run
        call = _add_call(execution, config, passed=True)
        assert _set(auth_client, execution, call, config, "pass").status_code == 200
        with (
            patch(ENTITLEMENT_TARGET, return_value=FeatCheck(False, "Upgrade")),
            patch.object(run_calibration, "_grade_call") as grade,
        ):
            responses = [
                auth_client.get(_agreement_url(execution)),
                auth_client.post(
                    _regrade_url(execution),
                    {"grader_key": str(config.id)},
                    format="json",
                ),
            ]
        assert [r.status_code for r in responses] == [status.HTTP_403_FORBIDDEN] * 2
        grade.assert_not_called()
