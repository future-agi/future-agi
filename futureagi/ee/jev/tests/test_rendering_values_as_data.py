"""Tests that shared custom-prompt rendering binds mapped values as data."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from ee.evals.llm.custom_prompt_evaluator.rendering import render_prompt
from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator
from simulate import ee_boundary

pytestmark = pytest.mark.requires_ee

_INJECTION_PAYLOAD = (
    "{{ other }} {% for i in range(4) %}LOOP{% endfor %} "
    "{% if true %}{{ 'BR' ~ 'ANCH' }}{% endif %}"
)


def _sandbox_env() -> SandboxedEnvironment:
    return SandboxedEnvironment(undefined=StrictUndefined)


@pytest.mark.parametrize("template_format", ["mustache", "jinja"])
def test_render_prompt_keeps_spaced_value_template_syntax_verbatim(template_format):
    prompt = "Evaluate {{User Input}} against {{other}}"
    context = {"User Input": _INJECTION_PAYLOAD, "other": "CANARY"}

    rendered, safe_context = render_prompt(
        prompt, context, template_format, _sandbox_env()
    )

    assert rendered == f"Evaluate {_INJECTION_PAYLOAD} against CANARY"
    assert "LOOPLOOPLOOPLOOP" not in rendered
    assert "BRANCH" not in rendered
    assert "User Input" not in safe_context
    assert all(not k.startswith("fi_spaced_field_") for k in safe_context)


def test_render_prompt_handles_repeated_spaced_placeholder_and_whitespace():
    prompt = "First={{User Input}}|Second={{ User Input }}|Other={{other}}"
    value = "  {{other}} {% if true %}YES{% endif %}  "
    context = {"User Input": value, "other": "CANARY"}

    rendered, _ = render_prompt(prompt, context, "mustache", _sandbox_env())

    assert rendered == f"First={value}|Second={value}|Other=CANARY"


def test_render_prompt_drops_spaced_placeholder_inside_comment():
    prompt = "{# {{User Input}} #}Keep={{other}}"
    context = {
        "User Input": "#} {{other}} {% if true %}LEAK{% endif %}",
        "other": "CANARY",
    }

    rendered, _ = render_prompt(prompt, context, "mustache", _sandbox_env())

    assert rendered == "Keep=CANARY"


def test_render_prompt_keeps_dotted_and_numeric_values_verbatim():
    prompt = "Dotted={{json_col.field}}|Indexed={{spans.0.text}}|Other={{other}}"
    context = {
        "json_col.field": _INJECTION_PAYLOAD,
        "spans.0.text": "{{other}} {% if true %}X{% endif %}",
        "other": "CANARY",
    }

    rendered, _ = render_prompt(prompt, context, "mustache", _sandbox_env())

    assert rendered == (
        f"Dotted={_INJECTION_PAYLOAD}"
        "|Indexed={{other}} {% if true %}X{% endif %}"
        "|Other=CANARY"
    )


def _jev_evaluator(**config):
    client = Mock()
    client.evaluate.return_value = {
        "model": "jev-1.13.0",
        "answers": {"q1": {"type": "noul", "noul": 0.8}},
        "usage": {"input_tokens": 10, "output_tokens": 1},
    }
    client.gateway_request_id = None
    config.setdefault("model", "jev-latest")
    config.setdefault("rule_prompt", "Judge {{User Input}} vs {{other}}")
    config.setdefault("required_keys", ["User Input", "other"])
    return JevEvaluator(client=client, **config), client


def test_jev_evaluator_passes_spaced_value_template_syntax_verbatim():
    instance, client = _jev_evaluator(template_format="jinja")

    instance._evaluate(**{"User Input": _INJECTION_PAYLOAD, "other": "CANARY"})

    sent = client.evaluate.call_args.args[2]["q1"]["instructions"]
    rendered = sent if isinstance(sent, str) else sent[0]
    assert rendered == f"Judge {_INJECTION_PAYLOAD} vs CANARY"
    assert "LOOPLOOPLOOPLOOP" not in rendered
    assert "BRANCH" not in rendered


def test_decision_input_too_large_does_not_evaluate_loop_in_spaced_value():
    template = SimpleNamespace(
        config={
            "rule_prompt": "Judge {{User Input}}",
            "template_format": "jinja",
            "output": "Pass/Fail",
        },
        choice_scores=None,
    )
    loop_value = "{% for i in range(30000) %}AAAAAAAAAA{% endfor %}"

    assert (
        ee_boundary.decision_input_too_large(
            "jev-latest", template, {"User Input": loop_value}
        )
        is False
    )


def test_render_prompt_rejects_spaced_placeholder_inside_tag():
    with pytest.raises(
        ValueError,
        match=r"A variable whose name contains spaces can only be used on its own",
    ):
        render_prompt(
            "{% if {{User Input}} %}yes{% endif %}",
            {"User Input": "true"},
            "jinja",
            _sandbox_env(),
        )


def test_render_prompt_rejects_spaced_placeholder_inside_expression():
    with pytest.raises(
        ValueError,
        match=r"A variable whose name contains spaces can only be used on its own",
    ):
        render_prompt(
            "{{ {{User Input}} | upper }}",
            {"User Input": "hello"},
            "jinja",
            _sandbox_env(),
        )


def test_render_prompt_rejects_spaced_placeholder_inside_quoted_tag_string():
    with pytest.raises(
        ValueError,
        match=r"A variable whose name contains spaces can only be used on its own",
    ):
        render_prompt(
            "{% set copied = '{{User Input}}' %}{{ copied }}",
            {"User Input": "hello"},
            "jinja",
            _sandbox_env(),
        )
