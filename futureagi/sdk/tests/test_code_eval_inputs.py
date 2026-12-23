"""Unit tests for code eval entry-function input extraction and SDK validation."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.utils import code_eval_inputs
from model_hub.utils.code_eval_inputs import CodeEvalEntry, code_eval_entry
from sdk.serializers.evaluations import (
    ConfigureEvaluationsSerializer,
    unexpected_input_keys_message,
)


def _template(
    *,
    name="my_code_eval",
    owner=OwnerChoices.USER.value,
    eval_type_id="CustomCodeEval",
    code=None,
    required_keys=None,
    custom_eval=True,
):
    config = {
        "eval_type_id": eval_type_id,
        "required_keys": [] if required_keys is None else list(required_keys),
        "custom_eval": custom_eval,
    }
    if code is not None:
        config["code"] = code
    return SimpleNamespace(
        id=1,
        name=name,
        owner=owner,
        config=config,
        template_type=None,
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (
            "def evaluate(output, expected):\n    return 1.0\n",
            CodeEvalEntry("evaluate", ("output", "expected")),
        ),
        (
            "def main(text, *, threshold=0.5):\n    return 1.0\n",
            CodeEvalEntry("main", ("text", "threshold")),
        ),
        (
            "def main(a):\n    return 1\n\ndef evaluate(b):\n    return 1\n",
            CodeEvalEntry("evaluate", ("b",)),
        ),
        (
            "def evaluate(self, cls, context, output):\n    return 1.0\n",
            CodeEvalEntry("evaluate", ("output",)),
        ),
        (
            "def evaluate(code, language):\n    return 1.0\n",
            CodeEvalEntry("evaluate", ("code", "language")),
        ),
        (
            "def evaluate():\n    return 1.0\n",
            CodeEvalEntry("evaluate", ()),
        ),
    ],
)
def test_code_eval_entry_reads_plain_python_entry_parameters(code, expected):
    assert code_eval_entry(code) == expected


@pytest.mark.parametrize(
    "code",
    [
        None,
        "",
        "   ",
        "def evaluate(output, **kwargs):\n    return 1.0\n",
        "function evaluate(input) { return 1; }",
        "@decorator\ndef evaluate(output):\n    return 1.0\n",
        "def evaluate(output, /):\n    return 1.0\n",
        "def evaluate(a):\n    return 1\nevaluate = other\n",
        "def helper(output):\n    return 1.0\n",
        "def evaluate(:\n",
    ],
)
def test_code_eval_entry_returns_none_for_open_or_unreadable_code(code):
    assert code_eval_entry(code) is None


def test_code_eval_entry_returns_none_on_parser_exception(monkeypatch):
    def _boom(_code):
        raise RecursionError("too deep")

    monkeypatch.setattr(code_eval_inputs.ast, "parse", _boom)
    assert code_eval_entry("def evaluate(output):\n    return 1.0\n") is None


def test_user_code_eval_accepts_entry_parameters_and_declared_keys():
    template = _template(
        code="def evaluate(output, expected):\n    return 1.0\n",
        required_keys=["reference"],
    )
    assert (
        unexpected_input_keys_message(
            template, {"output": "a", "expected": "b", "reference": "c"}
        )
        is None
    )
    msg = unexpected_input_keys_message(template, {"bogus": "x"})
    assert msg is not None
    assert "Unexpected keys provided: bogus." in msg
    assert "evaluate()" in msg
    assert "output, expected, reference" in msg


def test_user_code_eval_refuses_context_self_cls_and_names_only_inputs():
    template = _template(
        code="def evaluate(context, output):\n    return 1.0\n",
        required_keys=[],
    )
    assert unexpected_input_keys_message(template, {"output": "hi"}) is None
    msg = unexpected_input_keys_message(template, {"context": "x"})
    assert msg is not None
    assert "Unexpected keys provided: context." in msg
    assert "reads only the parameters of its evaluate() function: output." in msg


def test_user_code_eval_with_no_params_explains_how_to_accept_keys():
    template = _template(code="def evaluate():\n    return 1.0\n", required_keys=[])
    msg = unexpected_input_keys_message(template, {"output": "hi"})
    assert msg is not None
    assert "takes no parameters" in msg


def test_user_code_eval_with_kwargs_or_javascript_accepts_any_key():
    kwargs_template = _template(
        code="def evaluate(**kwargs):\n    return 1.0\n",
        required_keys=[],
    )
    js_template = _template(
        code="function evaluate(inputs) { return 1; }",
        required_keys=[],
    )
    assert unexpected_input_keys_message(kwargs_template, {"anything": "1"}) is None
    assert unexpected_input_keys_message(js_template, {"anything": "1"}) is None


def test_system_code_eval_takes_only_declared_keys():
    template = _template(
        owner=OwnerChoices.SYSTEM.value,
        code="def evaluate(extra_param):\n    return 1.0\n",
        required_keys=["output"],
        custom_eval=False,
    )
    assert unexpected_input_keys_message(template, {"output": "ok"}) is None
    msg = unexpected_input_keys_message(template, {"extra_param": "nope"})
    assert msg is not None
    assert "Accepted keys are: output" in msg


def test_template_with_no_keys_gives_actionable_advice():
    code_no_body = _template(code="", required_keys=[])
    msg = unexpected_input_keys_message(code_no_body, {"output": "x"})
    assert msg is not None
    assert "add code with an evaluate() function that takes these keys" in msg

    prompt_no_keys = _template(
        eval_type_id="CustomPromptEvaluator",
        required_keys=["   "],
    )
    msg_prompt = unexpected_input_keys_message(prompt_no_keys, {"output": "x"})
    assert msg_prompt is not None
    assert "{{output}}" in msg_prompt

    sys_no_keys = _template(
        owner=OwnerChoices.SYSTEM.value,
        eval_type_id="DeterministicEvaluator",
        required_keys=[],
        custom_eval=False,
    )
    msg_sys = unexpected_input_keys_message(
        sys_no_keys, {"output": "x"}, empty_inputs_allowed=False
    )
    assert msg_sys is not None
    assert "cannot run here." in msg_sys


def test_configure_evaluations_serializer_accepts_code_eval_params():
    template = _template(
        name="custom_len_check",
        code="def evaluate(output, expected):\n    return 1.0\n",
        required_keys=[],
    )
    request = SimpleNamespace(organization=SimpleNamespace(id=1), workspace=None)
    with patch(
        "model_hub.services.knowledge_base_scope.validate_scoped_knowledge_bases"
    ):
        ok = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": "custom_len_check",
                "inputs": {"output": "hello", "expected": "hello"},
            },
            context={"request": request, "eval_template": template},
        )
        assert ok.is_valid(), ok.errors

        bad = ConfigureEvaluationsSerializer(
            data={
                "eval_templates": "custom_len_check",
                "inputs": {"unknown": "hello"},
            },
            context={"request": request, "eval_template": template},
        )
        assert not bad.is_valid()
        assert "evaluate()" in str(bad.errors["inputs"])
