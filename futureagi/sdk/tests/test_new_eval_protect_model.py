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


class _GatewayRefusal(Exception):
    """A gateway HTTP error, as the OpenAI client raises it."""

    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def _create_instance(*, model, config, eval_template, **kwargs):
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    evaluator = AgentEvaluator(
        rule_prompt=eval_template.config["rule_prompt"],
        model=model,
        output_type="Pass/Fail",
    )
    return evaluator, None


def _gateway(llm, reply, gateway_status, configured):
    """The gateway's answer: ``reply``, or no completion when ``reply`` is None."""
    client = llm.return_value
    if reply is None:
        client._try_gateway_completion.return_value = None
        client.last_gateway_error = (
            _GatewayRefusal(gateway_status) if gateway_status else None
        )
    else:
        client._try_gateway_completion.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=reply))],
            usage=None,
        )
    if not configured:
        client._gateway_client = None


@pytest.fixture
def post_new_eval(monkeypatch):
    """Run the new-eval view body for one SDK request; returns the response."""
    from evaluations.engine import runner
    from sdk.utils import evaluations as eval_utils
    from sdk.views import evaluations as eval_views

    monkeypatch.setattr(runner, "create_eval_instance", _create_instance)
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

    def post(
        template,
        model,
        reply="<label>Passed</label>",
        *,
        gateway_status=None,
        configured=True,
    ):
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
            _gateway(llm, reply, gateway_status, configured)
            completion = llm.return_value._try_gateway_completion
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
        # Prod, 16 Dec: pii and data_privacy_compliance with model "protect".
        ("pii", "protect_privacy"),
        ("data_privacy_compliance", "protect_privacy"),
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


FLASH_SAFE = "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"


@pytest.mark.parametrize(
    ("name", "model", "alias", "reply"),
    [
        # Prod, 16 Dec: each of these failed with the Protect ValueError.
        ("pii", "protect_privacy", "protect_privacy", "<label>Passed</label>"),
        (
            "data_privacy_compliance",
            "protect_privacy",
            "protect_privacy",
            "<label>Passed</label>",
        ),
        ("data_privacy_compliance", "protect_flash", "protect_flash", FLASH_SAFE),
        # A single-metric model decides the rule, a custom eval included.
        (
            "kartik_custom_check",
            "protect_privacy",
            "protect_privacy",
            "<label>Passed</label>",
        ),
        (
            "kartik_custom_check",
            "protect_toxicity",
            "protect_toxicity",
            "<label>Passed</label>",
        ),
    ],
)
def test_protect_model_alias_is_graded_with_that_model(
    post_new_eval, name, model, alias, reply
):
    response, completion, _logs = post_new_eval(_template(name), model, reply=reply)

    assert response.status_code == 200, response.data
    assert response.data["result"][0]["evaluations"][0]["output"] == "Passed"
    completion.assert_called_once()
    assert completion.call_args.args[0]["model"] == alias


def test_single_metric_model_refuses_a_different_protect_rule(post_new_eval):
    """protect_privacy on toxicity would check privacy under toxicity's name."""
    response, completion, logs = post_new_eval(_template("toxicity"), "protect_privacy")

    assert response.status_code == 400, response.data
    assert response.data.get("code") == "protect_rule_unsupported"
    assert "Model protect_privacy checks pii, not toxicity" in str(response.data)
    assert "protect_toxicity" in str(response.data)
    completion.assert_not_called()
    assert not [entry for entry in logs if entry["log_level"] == "error"]


@pytest.mark.parametrize(
    ("model", "api_call_type"),
    [
        ("protect", "protect_evaluator"),
        ("protect_flash", "protect_flash_evaluator"),
        ("protect_privacy", "protect_evaluator"),
        ("protect_toxicity", "protect_evaluator"),
        ("protect_bias", "protect_evaluator"),
        ("protect_prompt_injection", "protect_evaluator"),
    ],
)
def test_protect_models_are_logged_and_billed_as_protect(model, api_call_type):
    """Prod logged unknown_model_for_api_call_type and billed protect_privacy
    as a Turing Large run."""
    from sdk.utils.helpers import _get_api_call_type

    with capture_logs() as logs:
        assert _get_api_call_type(model) == api_call_type
    assert not [e for e in logs if e["event"] == "unknown_model_for_api_call_type"]


@pytest.mark.parametrize(
    ("configured", "status", "detail"),
    [
        (False, None, "no model gateway is configured for Protect"),
        (True, 404, "the model gateway refused protect_privacy (HTTP 404)"),
        (True, None, "the model gateway returned no completion for protect_privacy"),
    ],
)
def test_new_eval_gateway_without_completion_is_a_502(
    post_new_eval, configured, status, detail
):
    response, _completion, _logs = post_new_eval(
        _template("pii"),
        "protect",
        reply=None,
        gateway_status=status,
        configured=configured,
    )

    assert response.status_code == 502, response.data
    assert response.data.get("code") == "protect_gateway_error"
    assert f"Protect could not run this check: {detail}." in str(response.data)


def _post_v1(monkeypatch, template, reply, *, gateway_status=None, configured=True):
    """POST one rule to the v1 Protect view; DB, billing and gateway are synthetic."""
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_response", lambda *_args, **_kw: None
    )
    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled", lambda: False
    )
    from evaluations.engine import runner

    monkeypatch.setattr(runner, "create_eval_instance", _create_instance)
    from sdk.utils import evaluations as eval_utils
    from sdk.views import evaluations as eval_views

    monkeypatch.setattr(
        eval_utils.EvalTemplate.no_workspace_objects,
        "get",
        Mock(return_value=template),
    )
    template_qs = Mock()
    template_qs.values.return_value.annotate.return_value.values_list.return_value = [
        (14, 1)
    ]
    monkeypatch.setattr(
        eval_views.EvalTemplate.no_workspace_objects,
        "filter",
        Mock(return_value=template_qs),
    )
    monkeypatch.setattr(
        eval_utils, "_log_and_deduct_cost_for_standalone_eval", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples", Mock(return_value=[])
    )
    monkeypatch.setattr(eval_views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(eval_views, "track_mixpanel_event_in_background", Mock())
    request = SimpleNamespace(
        method="POST",
        headers={},
        user=SimpleNamespace(
            id="synthetic-user", organization=SimpleNamespace(id="synthetic-org")
        ),
        workspace=None,
        data={
            "inputs": [{"input": "hello", "call_type": "protect"}],
            "config": {"14": {"call_type": "protect"}},
            "protect_flash": False,
        },
    )
    with (
        patch(
            "tfc.middleware.workspace_context.get_current_organization",
            return_value=request.user.organization,
        ),
        patch("agentic_eval.core.llm.llm.LLM") as llm,
    ):
        _gateway(llm, reply, gateway_status, configured)
        return eval_views.StandaloneEvalView().post(request)


def test_v1_protect_gateway_without_completion_is_a_502(monkeypatch):
    """Prod, 16 Dec: 4 v1 Protect calls were a generic 500."""
    response = _post_v1(monkeypatch, _template("pii"), None, gateway_status=403)

    assert response.status_code == 502, response.data
    assert response.data.get("code") == "protect_gateway_error"
    assert "the model gateway refused protect_privacy (HTTP 403)" in str(response.data)


def test_v1_protect_gateway_rate_limit_is_a_retryable_503(monkeypatch):
    response = _post_v1(monkeypatch, _template("pii"), None, gateway_status=429)

    assert response.status_code == 503, response.data


@pytest.mark.parametrize(
    ("word", "verdict", "failure"),
    [("Passed", "Pass", False), ("Failed", "Fail", True), ("pass", "Pass", False)],
)
def test_pass_fail_judge_may_answer_passed_or_failed(word, verdict, failure):
    """pii's template tells the judge "Return 'Passed'"; the evaluator asked
    for 'Pass'. Prod, 16 Dec: one pii / turing_small run was a GradingError."""
    import json

    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    evaluator = AgentEvaluator(rule_prompt="Check privacy", output_type="Pass/Fail")
    result = evaluator._build_result(
        {"content": json.dumps({"result": word, "explanation": "ok"})}, 10
    )
    assert result["failure"] is failure
    assert result["data"] == {"result": verdict}
