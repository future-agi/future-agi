"""Tests for EvalRunner execution, gating, billing and error handling."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest

from agent_playground.services.engine.runners.eval_node import EvalRunner
from agent_playground.tests.conftest import _spec
from evaluations.engine.runner import EvalResult
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.utils.eval_input_validation import MissingEvalInputError
from sdk.utils.evaluations import StandaloneEvaluationError
from tfc.ee_gating import EEFeature, FeatureUnavailable


@pytest.fixture(autouse=True)
def _no_usage_events(monkeypatch):
    try:
        import ee.usage.services.config  # noqa: F401
    except ImportError:
        return
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )


def _eval_result(value: Any, reason: Any = "ok") -> EvalResult:
    return EvalResult(
        value=value,
        data=None,
        reason=reason,
        failure=None,
        runtime=0.0,
        model_used=None,
        metrics=None,
        metadata=None,
        output_type="",
        cost={},
        token_usage={},
    )


def _ctx(organization: Any, workspace: Any) -> dict[str, Any]:
    return {
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
        "node_id": "node-1",
    }


@pytest.mark.django_db
class TestEvalRunner:
    def test_runs_each_evaluator_and_passes_through(
        self,
        monkeypatch,
        organization,
        workspace,
        user_eval_template,
        system_eval_template,
    ):
        requests = []
        results = iter([_eval_result("Passed"), _eval_result(0.6)])

        def fake_run_eval(request):
            requests.append(request)
            return next(results)

        billing = Mock(return_value=None)
        monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {
            "evaluators": [
                _spec(
                    user_eval_template,
                    version_number=2,
                    mapping={"input": "question", "output": "LLM.response.text"},
                ),
                _spec(
                    system_eval_template,
                    key="relevance",
                    mapping={"output": "LLM.response.text"},
                    pass_threshold=0.5,
                ),
            ]
        }
        inputs = {"question": "q", "LLM.response.text": {"text": "hello"}}

        outputs = EvalRunner().run(config, inputs, _ctx(organization, workspace))

        assert outputs["quality"] == {"output": True, "reason": "ok", "passed": True}
        assert outputs["relevance"]["output"] == 0.6
        assert outputs["relevance"]["passed"] is True
        assert outputs["passthrough"] == {
            "question": "q",
            "LLM": {"response": {"text": "hello"}},
        }
        assert requests[0].version_number == 2
        assert requests[0].organization_id == str(organization.id)
        assert requests[0].inputs == {"input": "q", "output": "hello"}
        assert requests[1].version_number is None
        assert billing.call_count == 2
        for call in billing.call_args_list:
            assert call.kwargs["organization"] == organization
            assert call.kwargs["source"] == "agent_playground"
            assert call.kwargs["reference_id"] == "node-1"

    def test_system_threshold_applies_without_override(
        self, monkeypatch, organization, workspace, system_eval_template
    ):
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result(0.6))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )
        config = {
            "evaluators": [
                _spec(
                    system_eval_template,
                    key="relevance",
                    mapping={"output": "answer"},
                )
            ]
        }
        outputs = EvalRunner().run(
            config, {"answer": "a"}, _ctx(organization, workspace)
        )
        assert outputs["relevance"]["passed"] is False

    def test_agent_template_checks_capability_before_billing(
        self, monkeypatch, organization, workspace
    ):
        agent_template = EvalTemplate.no_workspace_objects.create(
            name="ap-node-agent-check",
            owner=OwnerChoices.USER.value,
            organization=organization,
            eval_type="agent",
            config={
                "eval_type_id": "AgentEvaluator",
                "required_keys": ["output"],
                "output": "Pass/Fail",
            },
        )
        check_gate = Mock()
        monkeypatch.setattr("tfc.ee_gating.check_ee_feature", check_gate)
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result("Passed"))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )

        config = {"evaluators": [_spec(agent_template, mapping={"output": "answer"})]}
        EvalRunner().run(config, {"answer": "a"}, _ctx(organization, workspace))
        check_gate.assert_called_once_with(
            EEFeature.AGENTIC_EVAL, org_id=str(organization.id)
        )

    def test_agent_capability_denied_bills_nothing(
        self, monkeypatch, organization, workspace
    ):
        agent_template = EvalTemplate.no_workspace_objects.create(
            name="ap-node-agent-check-denied",
            owner=OwnerChoices.USER.value,
            organization=organization,
            eval_type="agent",
            config={
                "eval_type_id": "AgentEvaluator",
                "required_keys": ["output"],
                "output": "Pass/Fail",
            },
        )
        monkeypatch.setattr(
            "tfc.ee_gating.check_ee_feature",
            Mock(side_effect=FeatureUnavailable(EEFeature.AGENTIC_EVAL)),
        )
        run_eval_mock = Mock()
        billing = Mock()
        monkeypatch.setattr("evaluations.engine.run_eval", run_eval_mock)
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {"evaluators": [_spec(agent_template, mapping={"output": "answer"})]}
        with pytest.raises(FeatureUnavailable):
            EvalRunner().run(config, {"answer": "a"}, _ctx(organization, workspace))
        billing.assert_not_called()
        run_eval_mock.assert_not_called()

    def test_non_agent_template_skips_capability_check(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        check_gate = Mock()
        monkeypatch.setattr("tfc.ee_gating.check_ee_feature", check_gate)
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result("Passed"))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )

        config = {"evaluators": [_spec(user_eval_template)]}
        EvalRunner().run(
            config,
            {"question": "q", "LLM.response": "a"},
            _ctx(organization, workspace),
        )
        check_gate.assert_not_called()

    def test_choices_output_is_json(self, monkeypatch, organization, workspace):
        choices_template = EvalTemplate.no_workspace_objects.create(
            name="ap-node-choices-check",
            owner=OwnerChoices.USER.value,
            organization=organization,
            config={
                "eval_type_id": "DeterministicEvaluator",
                "required_keys": ["output"],
                "output": "choices",
            },
            choice_scores={"Good": 1.0, "Bad": 0.0},
            output_type_normalized="deterministic",
        )
        payload = {"score": 1.0, "choice": "Good"}
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result(payload))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )

        config = {"evaluators": [_spec(choices_template, mapping={"output": "answer"})]}
        outputs = EvalRunner().run(
            config, {"answer": "a"}, _ctx(organization, workspace)
        )
        assert outputs["quality"]["output"] == payload
        assert outputs["quality"]["passed"] is True

    def test_foreign_template_fails_before_billing(
        self, monkeypatch, organization, workspace, foreign_eval_template
    ):
        run_eval_mock = Mock()
        billing = Mock()
        monkeypatch.setattr("evaluations.engine.run_eval", run_eval_mock)
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {"evaluators": [_spec(foreign_eval_template)]}
        with pytest.raises(ValueError, match="eval template not found"):
            EvalRunner().run(
                config,
                {"question": "q", "LLM.response": "a"},
                _ctx(organization, workspace),
            )
        billing.assert_not_called()
        run_eval_mock.assert_not_called()

    def test_deleted_pin_fails_before_billing(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        EvalTemplateVersion.objects.filter(
            eval_template=user_eval_template, version_number=1
        ).update(deleted=True)
        run_eval_mock = Mock()
        billing = Mock()
        monkeypatch.setattr("evaluations.engine.run_eval", run_eval_mock)
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {"evaluators": [_spec(user_eval_template, version_number=1)]}
        with pytest.raises(ValueError, match="version 1 not found"):
            EvalRunner().run(
                config,
                {"question": "q", "LLM.response": "a"},
                _ctx(organization, workspace),
            )
        billing.assert_not_called()
        run_eval_mock.assert_not_called()

    def test_missing_input_on_second_evaluator_bills_nothing(
        self,
        monkeypatch,
        organization,
        workspace,
        user_eval_template,
        system_eval_template,
    ):
        billing = Mock()
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result("Passed"))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {
            "evaluators": [
                _spec(user_eval_template, key="first"),
                _spec(
                    system_eval_template,
                    key="second",
                    mapping={"output": "Missing.port"},
                ),
            ]
        }
        with pytest.raises(ValueError, match="not found"):
            EvalRunner().run(
                config,
                {"question": "q", "LLM.response": "a"},
                _ctx(organization, workspace),
            )
        billing.assert_not_called()

    def test_empty_required_input_bills_nothing(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        billing = Mock()
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result("Passed"))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {"evaluators": [_spec(user_eval_template)]}
        with pytest.raises(MissingEvalInputError):
            EvalRunner().run(
                config,
                {"question": "", "LLM.response": "a"},
                _ctx(organization, workspace),
            )
        billing.assert_not_called()

    def test_unmapped_required_input_fails(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )
        config = {
            "evaluators": [_spec(user_eval_template, mapping={"input": "question"})]
        }
        with pytest.raises(ValueError, match="required input 'output' is not mapped"):
            EvalRunner().run(config, {"question": "q"}, _ctx(organization, workspace))

    def test_engine_error_fails_node(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(side_effect=RuntimeError("boom"))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )
        config = {"evaluators": [_spec(user_eval_template)]}
        with pytest.raises(StandaloneEvaluationError):
            EvalRunner().run(
                config,
                {"question": "q", "LLM.response": "a"},
                _ctx(organization, workspace),
            )

    def test_no_value_fails_node(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        monkeypatch.setattr(
            "evaluations.engine.run_eval", Mock(return_value=_eval_result(None))
        )
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )
        config = {"evaluators": [_spec(user_eval_template)]}
        with pytest.raises(ValueError, match="returned no result"):
            EvalRunner().run(
                config,
                {"question": "q", "LLM.response": "a"},
                _ctx(organization, workspace),
            )

    def test_template_graph_organization_fails(self, system_eval_template):
        config = {
            "evaluators": [_spec(system_eval_template, mapping={"output": "answer"})]
        }
        with pytest.raises(ValueError, match="need an organization"):
            EvalRunner().run(
                config,
                {"answer": "a"},
                {"organization_id": "None", "workspace_id": None, "node_id": "node-1"},
            )

    def test_params_and_model_reach_engine(
        self, monkeypatch, organization, workspace, params_eval_template
    ):
        template = params_eval_template
        requests = []

        def fake_run_eval(request):
            requests.append(request)
            return _eval_result(0.6)

        monkeypatch.setattr("evaluations.engine.run_eval", fake_run_eval)
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
            Mock(return_value=None),
        )

        config = {
            "evaluators": [
                _spec(
                    template,
                    key="ranked",
                    mapping={"output": "answer"},
                    model="turing_flash",
                    params={"k": 3},
                    pass_threshold=0.5,
                    name="Free text",
                    eval_group="g",
                )
            ]
        }
        EvalRunner().run(config, {"answer": "a"}, _ctx(organization, workspace))

        assert requests[0].model == "turing_flash"
        assert requests[0].runtime_config == {
            "params": {"k": 3},
            "pass_threshold": 0.5,
            "k": 3,
        }
        assert "name" not in requests[0].runtime_config
        assert "eval_group" not in requests[0].runtime_config

    def test_missing_node_id_fails_before_billing(
        self, monkeypatch, organization, workspace, user_eval_template
    ):
        run_eval_mock = Mock()
        billing = Mock()
        monkeypatch.setattr("evaluations.engine.run_eval", run_eval_mock)
        monkeypatch.setattr(
            "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
        )

        config = {"evaluators": [_spec(user_eval_template)]}
        with pytest.raises(ValueError, match="need a node id"):
            EvalRunner().run(
                config,
                {"question": "q", "LLM.response": "a"},
                {
                    "organization_id": str(organization.id),
                    "workspace_id": str(workspace.id),
                },
            )
        billing.assert_not_called()
        run_eval_mock.assert_not_called()
