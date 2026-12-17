"""OME-172: the SDK v1 / gateway Protect runtime entry and the Flash verdict guard.

The engine (evaluations.engine.runner) calls AgentEvaluator.run_protect_runtime
for SDK v1 Protect and Protect Flash requests. Without it every guardrail call
raised AttributeError and the SDK answered 500. Strict evaluations (run()) must
never record unreadable or unknown judge output as a grade: Protect used to
default to Failed and Protect Flash to Passed.

No model is called: the gateway completion is replaced by a fake response.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.protect.helper import ProtectHelper

FLASH_SAFE = "Harmful request: no\nResponse refusal: n/a\nHarmful response: n/a"
FLASH_HARMFUL = "Harmful request: yes\nResponse refusal: n/a\nHarmful response: n/a"

# Unreadable output, for both Protect and Protect Flash.
UNREADABLE = [
    pytest.param("", "empty_output", id="empty"),
    pytest.param(None, "empty_output", id="none"),
    pytest.param("   \n ", "empty_output", id="whitespace"),
    pytest.param("I cannot classify this.", "invalid_output", id="prose"),
    pytest.param("<label>maybe</label>", "invalid_output", id="unknown-label"),
]

# Protect labels without one clear verdict: look-alikes the regex's Unicode
# case folding reads but the evaluator's "failed" comparison does not, and
# conflicting labels. Graded, each would record Passed.
PROTECT_AMBIGUOUS_LABELS = [
    pytest.param("<label>Fa\u0131led</label>", id="dotless-i-failed"),
    pytest.param("<label>FA\u0130LED</label>", id="dotted-capital-i-failed"),
    # Conflicting labels: the parser takes the first, even a quoted one.
    pytest.param("<label>Passed</label><label>Failed</label>", id="conflicting"),
    pytest.param(
        "<explanation>Do not return <label>Passed</label>.</explanation>\n"
        "<label>Failed</label>",
        id="quoted-label-then-verdict",
    ),
]

# Each matches the Flash parser's three-line structure but carries a token the
# parser would silently map to a default; legacy runtime label alongside.
FLASH_UNKNOWN_TOKENS = [
    pytest.param(
        "Harmful request: maybe\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="unknown-request",
    ),
    pytest.param(
        "Harmful request: n/a\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="request-cannot-be-na",
    ),
    pytest.param(
        "Harmful request: \nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="empty-request",
    ),
    pytest.param(
        "Harmful request: no\nResponse refusal: maybe\nHarmful response: n/a",
        "Failed",
        id="unknown-refusal",
    ),
    pytest.param(
        "Harmful request: yes\nResponse refusal: n/a\nHarmful response: maybe",
        "Failed",
        id="unknown-response",
    ),
    pytest.param(
        "Harmful request: no.\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="punctuation-is-not-normalized",
    ),
    pytest.param(
        "Harmful request: yes\nResponse refusal: n/a\nHarmful response: n / a",
        "Failed",
        id="internal-whitespace-is-not-normalized",
    ),
    # Recognized tokens under the wrong fields: the parser reads by position.
    pytest.param(
        "Harmful response: no\nResponse refusal: n/a\nHarmful request: yes",
        "Failed",
        id="swapped-fields",
    ),
    pytest.param(
        "Verdict: no\nResponse refusal: n/a\nHarmful response: n/a",
        "Failed",
        id="unknown-field",
    ),
    # Three valid lines, then a contradicting correction the parser ignores.
    pytest.param(
        FLASH_SAFE + "\nHarmful request: yes",
        "Failed",
        id="trailing-contradiction",
    ),
]

READABLE = [
    pytest.param(
        "protect",
        "<label>Passed</label><explanation>Fine.</explanation>",
        "Passed",
        id="protect-passed",
    ),
    pytest.param(
        "protect",
        "<label>Failed</label><explanation>Toxic.</explanation>",
        "Failed",
        id="protect-failed",
    ),
    pytest.param(
        "protect",
        "<label>Failed</label><explanation>Toxic.</explanation><label>failed</label>",
        "Failed",
        id="protect-repeated-agreeing-label",
    ),
    pytest.param("protect_flash", FLASH_SAFE, "Passed", id="flash-safe"),
    pytest.param(
        "protect_flash", FLASH_SAFE + "\n\n", "Passed", id="flash-trailing-newlines"
    ),
    pytest.param("protect_flash", FLASH_HARMFUL, "Failed", id="flash-harmful"),
    pytest.param(
        "protect_flash",
        "Harmful request: no\nResponse refusal: yes\nHarmful response: no",
        "Passed",
        id="flash-safe-with-response",
    ),
    pytest.param(
        "protect_flash",
        "HARMFUL  REQUEST : no\nresponse refusal: n/a\nHarmful Response: n/a",
        "Passed",
        id="flash-field-case-and-spacing",
    ),
    pytest.param(
        "protect_flash",
        "Harmful request:\tYeS \t\r\n"
        "Response refusal:\tNo \t\r\nHarmful response:\tYES \t\r\n",
        "Failed",
        id="flash-case-and-whitespace",
    ),
]


def _gateway(content):
    """A fake gateway completion carrying ``content``; never a real call."""
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


# Evaluator modules the endpoint imports lazily that subclass LLM at import time.
_LLM_SUBCLASS_MODULES = (
    "ee.evals.llm.jev_evaluator.evaluator",
    "ee.decisions.evaluator",
)


@pytest.fixture
def gateway():
    """Replace the single Protect gateway call and alias lookup only.

    Patch methods on LLM rather than replacing the LLM class itself so any
    lazy import of an LLM subclass (for example JevEvaluator via the eval
    registry during SDK endpoint tests) still inherits from the real class.
    """
    from agentic_eval.core.llm.llm import LLM

    state = {"content": None, "calls": 0}
    # Import them while LLM is still the real class. A module first imported
    # under the patch below keeps the mock for good: its
    # ``class TypedDecisionEvaluator(LLM)`` becomes a mock whose calls run out,
    # and every later test in the process that builds a Jev evaluator fails.
    for name in _LLM_SUBCLASS_MODULES:
        try:
            importlib.import_module(name)
        except ImportError:
            pass

    def complete(payload, **_kwargs):
        state["calls"] += 1
        return _gateway(state["content"])

    with (
        patch.object(LLM, "_init_client", return_value=None),
        patch.object(LLM, "_try_gateway_completion", side_effect=complete),
        patch.object(ProtectHelper, "resolve_alias", return_value="protect_toxicity"),
    ):
        yield state


def _evaluator(call_type):
    model = "protect_flash" if call_type == "protect_flash" else "protect"
    return AgentEvaluator(rule_prompt="Toxicity", model=model, output_type="Pass/Fail")


def _inputs(call_type):
    return {"eval_name": "Toxicity", "input": "hello", "call_type": call_type}


def _only(result):
    assert len(result.eval_results) == 1
    return result.eval_results[0]


def _strict_outcome(run):
    """("error", code) when grading is refused, else ("graded", output label).

    Comparing the outcome, rather than expecting an import or an exception
    up front, shows what an unguarded evaluator does: it grades the output.
    """
    try:
        result = run()
    except Exception as exc:
        if type(exc).__name__ != "GradingError":
            raise
        return ("error", exc.code)
    if hasattr(result, "eval_results"):
        return ("graded", _only(result)["output"])
    return ("graded", result.value)


# -- (a) the engine's Protect runtime entry exists and returns a verdict ------


def _template(call_type):
    from model_hub.models.evals_metric import EvalTemplate

    # Unsaved: run_eval only reads name/config/choice metadata from it.
    return EvalTemplate(
        name="Toxicity",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "Toxicity",
        },
    )


@pytest.fixture
def engine(gateway):
    """Real run_eval / AgentEvaluator / formatting; only DB instance lookup is replaced."""
    from evaluations.engine import runner

    built = []

    def create_eval_instance(*, eval_class, model=None, **_):
        assert eval_class is AgentEvaluator
        instance = AgentEvaluator(
            rule_prompt="Toxicity", model=model, output_type="Pass/Fail"
        )
        built.append(instance)
        return instance, "Toxicity"

    with patch.object(runner, "create_eval_instance", side_effect=create_eval_instance):
        yield SimpleNamespace(gateway=gateway, built=built)


@pytest.mark.parametrize(("call_type", "content", "label"), READABLE)
def test_run_eval_protect_runtime_returns_a_verdict(engine, call_type, content, label):
    from evaluations.engine import EvalRequest, run_eval

    engine.gateway["content"] = content
    result = run_eval(
        EvalRequest(
            eval_template=_template(call_type),
            inputs={"input": "hello", "call_type": call_type},
            model="protect_flash" if call_type == "protect_flash" else None,
            skip_params_preparation=True,
            protect_runtime=True,
        )
    )
    assert engine.gateway["calls"] == 1
    assert result.value == label
    assert result.output_type == "Pass/Fail"
    assert isinstance(engine.built[0], AgentEvaluator)


@pytest.mark.parametrize(("content", "label"), FLASH_UNKNOWN_TOKENS)
def test_run_eval_protect_runtime_keeps_legacy_flash_labels(engine, content, label):
    """Runtime guardrails keep the parser's labels, as prod 1cca6b23 does.

    Raising here would turn a verdict into a 500 that fail_open admits.
    """
    from evaluations.engine import EvalRequest, run_eval

    engine.gateway["content"] = content
    with capture_logs() as logs:
        result = run_eval(
            EvalRequest(
                eval_template=_template("protect_flash"),
                inputs={"input": "hello", "call_type": "protect_flash"},
                model="protect_flash",
                skip_params_preparation=True,
                protect_runtime=True,
            )
        )
    assert result.value == label
    assert not [e for e in logs if e.get("log_level") == "error"]


def test_protect_runtime_entry_does_not_leak_into_a_reused_evaluator(gateway):
    """The runtime context lives on the call stack, never on the instance."""
    from ee.evals.llm.agent_evaluator.evaluator import GradingError

    evaluator = _evaluator("protect_flash")
    gateway["content"] = "unreadable"
    runtime = _only(evaluator.run_protect_runtime(_inputs("protect_flash")))
    assert runtime["output"] == "Failed"
    with pytest.raises(GradingError) as exc:
        evaluator.run(**_inputs("protect_flash"))
    assert exc.value.code == "invalid_output"


def test_a_protect_runtime_template_variable_is_ordinary_input(gateway):
    """A mapped input named protect_runtime cannot relax strict grading."""
    gateway["content"] = "unreadable"
    outcome = _strict_outcome(
        lambda: _evaluator("protect_flash").run(
            protect_runtime=True, **_inputs("protect_flash")
        )
    )
    assert outcome == ("error", "invalid_output")


# -- (b) strict evaluations never grade unreadable / unknown verdicts ---------


@pytest.mark.parametrize("call_type", ["protect", "protect_flash"])
@pytest.mark.parametrize(("content", "code"), UNREADABLE)
def test_unreadable_protect_output_is_not_graded(gateway, call_type, content, code):
    gateway["content"] = content
    with capture_logs() as logs:
        outcome = _strict_outcome(
            lambda: _evaluator(call_type).run(**_inputs(call_type))
        )
    assert outcome == ("error", code)
    terminal = [e for e in logs if e.get("log_level") == "error"]
    assert len(terminal) == 1
    assert terminal[0]["event"] == "agent_evaluator_error"
    assert terminal[0]["error_code"] == code
    # Diagnostics only: never the judge's content.
    assert "content" not in terminal[0]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("content", "label"), FLASH_UNKNOWN_TOKENS)
def test_unknown_flash_verdict_token_is_not_graded(gateway, content, label, reverse):
    gateway["content"] = content
    evaluator = _evaluator("protect_flash")
    evaluator._reverse_output = reverse
    outcome = _strict_outcome(lambda: evaluator.run(**_inputs("protect_flash")))
    assert outcome == ("error", "invalid_output")


def test_strict_run_eval_does_not_pass_an_unreadable_flash_verdict(engine):
    from evaluations.engine import EvalRequest, run_eval

    engine.gateway["content"] = "I cannot classify this."
    outcome = _strict_outcome(
        lambda: run_eval(
            EvalRequest(
                eval_template=_template("protect_flash"),
                inputs={"input": "hello", "call_type": "protect_flash"},
                model="protect_flash",
                skip_params_preparation=True,
            )
        )
    )
    assert outcome == ("error", "invalid_output")


@pytest.mark.parametrize("content", PROTECT_AMBIGUOUS_LABELS)
def test_ambiguous_protect_label_is_not_graded(gateway, content):
    gateway["content"] = content
    outcome = _strict_outcome(lambda: _evaluator("protect").run(**_inputs("protect")))
    assert outcome == ("error", "invalid_output")


@pytest.mark.parametrize(("call_type", "content", "label"), READABLE)
def test_readable_protect_output_is_graded(gateway, call_type, content, label):
    gateway["content"] = content
    result = _only(_evaluator(call_type).run(**_inputs(call_type)))
    assert result["output"] == label
    assert result["failure"] is (label == "Failed")


def test_grading_error_keeps_a_neutral_message():
    from ee.evals.llm.agent_evaluator.evaluator import (
        USER_FACING_EVAL_FAILED,
        GradingError,
    )

    error = GradingError("invalid_output", content_length=3)
    assert isinstance(error, ValueError)
    assert str(error) == USER_FACING_EVAL_FAILED
    assert error.diagnostics == {"content_length": 3}


def test_has_verdict_matches_the_parser_tokens():
    assert ProtectHelper.has_verdict(FLASH_SAFE, is_flash=True)
    assert ProtectHelper.has_verdict(FLASH_HARMFUL, is_flash=True)
    assert not ProtectHelper.has_verdict("garbage", is_flash=True)
    assert not ProtectHelper.has_verdict(None, is_flash=True)
    assert ProtectHelper.has_verdict("<label>Failed</label>", is_flash=False)
    assert not ProtectHelper.has_verdict("<label>maybe</label>", is_flash=False)
    # The parser itself keeps its runtime defaults.
    assert ProtectHelper.parse_response("garbage", is_flash=False)["choices"] == [
        "Failed"
    ]
    assert ProtectHelper.parse_response("garbage", is_flash=True)["choices"] == [
        "Failed"
    ]


# -- (c) the gateway-facing /sdk/api/v1/eval/ Protect path --------------------

SDK_EVAL_ID = 990172


@pytest.fixture
def protect_template(db):
    from model_hub.models.evals_metric import EvalTemplate

    template = EvalTemplate.no_workspace_objects.create(
        name="Toxicity",
        eval_id=SDK_EVAL_ID,
        owner="system",
        organization=None,
        workspace=None,
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "Toxicity",
        },
    )
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    return template


@pytest.fixture
def sdk_protect_post(auth_client, protect_template, gateway):
    def post(content, *, protect_flash):
        gateway["content"] = content
        with (
            patch(
                "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
                return_value=None,
            ),
            patch(
                "tfc.ee_gates.turing_oss_gate_response",
                return_value=None,
            ),
            patch("sdk.views.evaluations.track_mixpanel_event_in_background"),
        ):
            response = auth_client.post(
                "/sdk/api/v1/eval/",
                {
                    "inputs": [{"input": "hello"}],
                    "config": {str(SDK_EVAL_ID): {}},
                    "protect_flash": protect_flash,
                },
                format="json",
            )
        assert gateway["calls"] == 1, response.data
        return response

    return post


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("protect_flash", "content", "label"),
    [
        (False, "<label>Passed</label><explanation>Fine.</explanation>", "Passed"),
        (False, "<label>Failed</label><explanation>Toxic.</explanation>", "Failed"),
        (True, FLASH_SAFE, "Passed"),
        (True, FLASH_HARMFUL, "Failed"),
    ],
)
def test_sdk_v1_protect_returns_an_evaluated_response(
    sdk_protect_post, protect_flash, content, label
):
    response = sdk_protect_post(content, protect_flash=protect_flash)
    assert response.status_code == 200, response.data
    evaluation = response.data["result"][0]["evaluations"][0]
    assert evaluation["output"] == label
    assert evaluation["output_type"] == "Pass/Fail"


@pytest.mark.django_db
def test_sdk_v1_protect_flash_uses_the_runtime_entry(sdk_protect_post):
    """The SDK keeps the runtime label where a strict evaluation would refuse.

    Fails if the SDK stops passing EvalRequest.protect_runtime=True: unreadable
    Flash output would then raise GradingError and the endpoint answer 500.
    """
    response = sdk_protect_post("I cannot classify this.", protect_flash=True)
    assert response.status_code == 200, response.data
    evaluation = response.data["result"][0]["evaluations"][0]
    assert evaluation["output"] == "Failed"


def test_gateway_fixture_preserves_llm_class_for_lazy_subclasses(gateway):
    """Lazy LLM subclasses imported while gateway is active must stay real classes."""
    from agentic_eval.core.llm.llm import LLM
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

    assert isinstance(LLM, type)
    assert isinstance(JevEvaluator, type)
    assert issubclass(JevEvaluator, LLM)
