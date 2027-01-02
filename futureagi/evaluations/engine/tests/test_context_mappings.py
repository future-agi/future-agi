"""Context placeholders must never go to a judge as literal text."""

import pytest

from evaluations.engine import EvalRequest, run_eval
from evaluations.engine.registry import get_eval_class
from model_hub.models.evals_metric import EvalTemplate


def template(kind, name):
    return EvalTemplate(
        name="Check context",
        config={
            "eval_type_id": kind,
            "model": "gpt-4o-mini",
            "output": "Pass/Fail",
            "rule_prompt": "Judge {{" + name + "}}",
            "required_keys": [],
        },
    )


def test_existing_llm_template_cannot_judge_a_literal(mocker):
    cls = get_eval_class("CustomPromptEvaluator")
    mocker.patch(
        "evaluations.engine.instance._get_credentials", return_value=(None, "openai")
    )
    mocker.patch.object(cls, "_init_client")
    call = mocker.patch.object(
        cls, "call_llm", return_value='{"result":"Pass","explanation":"ok"}'
    )
    with pytest.raises(ValueError, match="trace") as error:
        run_eval(
            EvalRequest(
                template("CustomPromptEvaluator", "trace"),
                {"trace": "real data"},
                use_working_copy=True,
            )
        )
    call.assert_not_called()
    from model_hub.views.utils.evals import failed_evaluation_reason

    assert "agent evaluation" in failed_evaluation_reason(error.value)


@pytest.mark.requires_ee
@pytest.mark.parametrize("name", ["session", "span", "row"])
def test_explicit_agent_mapping_wins_over_automatic_context(name, mocker):
    cls = get_eval_class("AgentEvaluator")
    call = mocker.patch.object(
        cls,
        "_run_agent",
        return_value={"content": '{"result":"Pass","explanation":"ok"}'},
    )
    run_eval(
        EvalRequest(
            template("AgentEvaluator", name),
            {name: "mapped evidence", name + "_context": {"note": "automatic"}},
            use_working_copy=True,
        )
    )
    assert "mapped evidence" in str(call.call_args)


@pytest.mark.parametrize(
    "name", ["call", "trace", "row", "span", "session", "span.output"]
)
@pytest.mark.parametrize("declaration", ["required_keys", "optional_keys"])
def test_declared_context_name_is_an_llm_input(mocker, name, declaration):
    cls = get_eval_class("CustomPromptEvaluator")
    mocker.patch(
        "evaluations.engine.instance._get_credentials", return_value=(None, "openai")
    )
    mocker.patch.object(cls, "_init_client")
    call = mocker.patch.object(
        cls, "call_llm", return_value='{"result":"Pass","explanation":"ok"}'
    )
    saved = template("CustomPromptEvaluator", name)
    saved.config[declaration] = [name]
    saved.config["system_prompt"] = "unused {{row}}"
    saved.config["messages"] = [
        {"role": "system", "content": "You are the judge."},
        {"role": "user", "content": saved.config["rule_prompt"]},
    ]
    run_eval(EvalRequest(saved, {name: "mapped evidence"}, use_working_copy=True))
    assert "mapped evidence" in str(call.call_args)
