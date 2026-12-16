"""POST /sdk/api/v1/new-eval/ with a Protect model (``model: "protect"``).

The SDK sends ``{"eval_name": ..., "inputs": {...}, "model": model_name}``
with no ``call_type``. The engine still runs such a request on the Protect
path, so:

- an eval Protect has a model for (toxicity, ...) must be graded under its
  own name, not under its rule prompt;
- an eval Protect has no model for (a user's custom eval) is the caller's
  error: a 400 that says so, not an error-level failure with the generic
  "evaluation failed" reason.

Only the database lookups, billing and the gateway reply are synthetic.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from structlog.testing import capture_logs

pytestmark = [pytest.mark.requires_ee]

RULE_PROMPT = "Check whether {{output}} is rude or offensive to {{input}}."


def _template(name):
    return SimpleNamespace(
        id=f"synthetic-{name}",
        name=name,
        eval_type="llm",
        template_type="single",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input", "output"],
            "rule_prompt": RULE_PROMPT,
        },
        choice_scores={},
        choices=[],
        pass_threshold=0.5,
        organization=None,
        workspace=None,
    )


@pytest.fixture
def post_new_eval(monkeypatch):
    """Run the new-eval view body for one SDK request; returns the response."""
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from evaluations.engine import runner
    from sdk.utils import evaluations as eval_utils
    from sdk.views import evaluations as eval_views

    def create_instance(*, model, config, eval_template, **kwargs):
        evaluator = AgentEvaluator(
            rule_prompt=eval_template.config["rule_prompt"],
            model=model,
            output_type="Pass/Fail",
        )
        return evaluator, None

    monkeypatch.setattr(runner, "create_eval_instance", create_instance)
    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled", lambda: False
    )
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples", Mock(return_value=[])
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        Mock(),
    )
    monkeypatch.setattr(
        eval_utils, "_log_and_deduct_cost_for_standalone_eval", Mock(return_value=None)
    )
    monkeypatch.setattr(
        eval_utils, "_create_evaluation", Mock(return_value=SimpleNamespace(id=7))
    )
    monkeypatch.setattr(eval_utils, "trigger_inline_eval", Mock())
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template", lambda *_a, **_kw: None
    )
    serializer = Mock()
    serializer.return_value.is_valid.return_value = True
    serializer.return_value.validated_data = {"config": {}}
    monkeypatch.setattr(eval_views, "ConfigureEvaluationsSerializer", serializer)
    monkeypatch.setattr(eval_views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(eval_views, "track_mixpanel_event_in_background", Mock())

    organization = SimpleNamespace(id="synthetic-org")

    def post(template, model, reply="<label>Passed</label>"):
        monkeypatch.setattr(
            eval_views.EvalTemplate.no_workspace_objects,
            "get",
            Mock(return_value=template),
        )
        request = SimpleNamespace(
            user=SimpleNamespace(id="synthetic-user", organization=organization),
            workspace=None,
            validated_data={
                # The body Evaluator.evaluate(..., model_name=model) sends.
                "eval_name": template.name,
                "inputs": {"input": "hello", "output": "you are wonderful"},
                "model": model,
                "span_id": None,
                "custom_eval_name": None,
                "trace_eval": False,
                "is_async": False,
                "error_localizer": False,
            },
        )
        with (
            patch("agentic_eval.core.llm.llm.LLM") as llm,
            capture_logs() as logs,
        ):
            completion = llm.return_value._try_gateway_completion
            completion.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=reply))],
                usage=None,
            )
            response = eval_views.StandaloneEvalView_v2()._run_new_eval(
                request, organization
            )
        return response, completion, logs

    return post


@pytest.mark.parametrize(
    ("name", "alias"),
    [
        ("toxicity", "protect_toxicity"),
        ("prompt_injection", "protect_prompt_injection"),
        ("bias_detection", "protect_bias"),
    ],
)
def test_protect_model_grades_a_supported_eval_under_its_name(
    post_new_eval, name, alias
):
    response, completion, _logs = post_new_eval(_template(name), "protect")

    assert response.status_code == 200, response.data
    result = response.data["result"][0]["evaluations"][0]
    assert result["name"] == name
    assert result["output"] == "Passed"
    completion.assert_called_once()
    assert completion.call_args.args[0]["model"] == alias


def test_protect_model_on_a_custom_eval_is_a_clear_client_error(post_new_eval):
    response, completion, logs = post_new_eval(
        _template("kartik_custom_check"), "protect"
    )

    assert response.status_code == 400, response.data
    message = str(response.data)
    assert "Unsupported Protect rule: kartik_custom_check" in message
    assert "toxicity, bias_detection, pii, and prompt_injection" in message
    assert response.data.get("code") == "protect_rule_unsupported"
    completion.assert_not_called()
    # The caller's error, not a server failure: nothing at error level.
    assert not [entry for entry in logs if entry["log_level"] == "error"]


def test_protect_flash_model_runs_as_flash(post_new_eval):
    """Without call_type, model protect_flash must still call Protect Flash."""
    response, completion, _logs = post_new_eval(
        _template("kartik_custom_check"),
        "protect_flash",
        reply="Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a",
    )

    assert response.status_code == 200, response.data
    assert response.data["result"][0]["evaluations"][0]["output"] == "Passed"
    completion.assert_called_once()
    assert completion.call_args.args[0]["model"] == "protect_flash"


def test_unsupported_protect_rule_is_the_recorded_failure_reason():
    """Async runs and polls record the same actionable text."""
    from ee.protect.helper import ProtectHelper, UnsupportedProtectRule
    from model_hub.views.utils.evals import failed_evaluation_reason

    with pytest.raises(UnsupportedProtectRule) as exc:
        ProtectHelper.resolve_metric("kartik_custom_check")
    assert failed_evaluation_reason(exc.value) == str(exc.value)
