"""CustomPromptEvaluator binds spaced field names as values in every prompt part.

A ``{{Field Name}}`` placeholder in the rule prompt, the custom system prompt
or a message turn receives the mapped value as text: template syntax inside
the value is passed to the judge verbatim instead of being evaluated.

Lives under ``agentic_eval/core/utils/tests/`` because CPE's own tests dir
does not collect under the project pytest config (see test_cpe_clamp.py).
"""

from unittest.mock import Mock

import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import (
    evaluator as evaluator_module,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)

TEMPLATE_TEXT_VALUE = "{{ 7*7 }} {% if true %}Y{% endif %}"


@pytest.fixture
def make_judge(monkeypatch):
    """Build an evaluator whose provider call is replaced by a local reply."""
    monkeypatch.setattr(LLM, "__init__", lambda self, **kwargs: None)
    # Inputs here are plain text; skip media sniffing entirely.
    monkeypatch.setattr(
        evaluator_module,
        "detect_and_build_media_blocks",
        lambda **kwargs: ([], {}),
    )

    def build(**config):
        evaluator = CustomPromptEvaluator(
            model="test-model", provider="openai", **config
        )
        evaluator.token_usage = {
            "completion_tokens": 0,
            "prompt_tokens": 0,
            "total_tokens": 0,
        }
        evaluator.cost = {"total_cost": 0, "prompt_cost": 0, "completion_cost": 0}
        provider_call = Mock(return_value='{"result": "Pass", "explanation": "ok"}')
        monkeypatch.setattr(evaluator, "call_llm", provider_call)
        return evaluator, provider_call

    return build


def _sent_messages(provider_call):
    provider_call.assert_called_once()
    return provider_call.call_args.kwargs["prompt"]


@pytest.mark.unit
def test_spaced_field_is_literal_in_rule_system_and_turns(make_judge):
    evaluator, provider_call = make_judge(
        rule_prompt="Rule [{{Field Name}}]",
        system_prompt="System [{{Field Name}}]",
        messages=[
            {"role": "user", "content": "Turn [{{ Field Name }}]"},
            {"role": "assistant", "content": "Reply [{{Field Name}}]"},
        ],
    )

    result = evaluator._evaluate(
        required_keys=["Field Name"], **{"Field Name": TEMPLATE_TEXT_VALUE}
    )

    assert result["data"]["result"] == "Pass"
    messages = _sent_messages(provider_call)
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[0]["content"] == f"System [{TEMPLATE_TEXT_VALUE}]"
    assert messages[1]["content"] == f"Turn [{TEMPLATE_TEXT_VALUE}]"
    assert messages[2]["content"] == f"Reply [{TEMPLATE_TEXT_VALUE}]"
    final = messages[3]["content"]
    assert final.startswith(f"Rule [{TEMPLATE_TEXT_VALUE}]")
    assert "Rule [49" not in final


@pytest.mark.unit
def test_spaced_field_value_does_not_expand_other_fields(make_judge):
    evaluator, provider_call = make_judge(
        rule_prompt="Rule [{{Field Name}}] [{{output}}]",
    )

    evaluator._evaluate(
        required_keys=["Field Name", "output"],
        output="real-output",
        **{"Field Name": "{{output}}"},
    )

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith("Rule [{{output}}] [real-output]")


@pytest.mark.unit
def test_plain_and_dotted_fields_still_render(make_judge):
    evaluator, provider_call = make_judge(
        rule_prompt="Out {{output}} Dot {{obj.field}} Up {{ output | upper }}",
        system_prompt="System {{output}}",
    )

    evaluator._evaluate(
        required_keys=["output", "obj.field"],
        output="hello",
        **{"obj.field": "world"},
    )

    messages = _sent_messages(provider_call)
    assert messages[0]["content"] == "System hello"
    assert messages[-1]["content"].startswith("Out hello Dot world Up HELLO")


@pytest.mark.unit
def test_jinja_mode_loop_and_spaced_field(make_judge):
    evaluator, provider_call = make_judge(
        rule_prompt="{% for x in items %}[{{x}}]{% endfor %} {{Field Name}}",
        template_format="jinja",
    )

    evaluator._evaluate(
        required_keys=["items", "Field Name"],
        items='["a", "b"]',
        **{"Field Name": '["kept", "{{ 7*7 }}"]'},
    )

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith('[a][b] ["kept", "{{ 7*7 }}"]')


@pytest.mark.unit
def test_rule_prompt_syntax_error_fallback_keeps_spaced_value_literal(make_judge):
    evaluator, provider_call = make_judge(
        rule_prompt='{% if {{output}} == "yes" %}Y{% endif %} [{{Field Name}}]',
    )

    evaluator._evaluate(
        required_keys=["output", "Field Name"],
        output="yes",
        **{"Field Name": "{{output}}"},
    )

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith('{% if yes == "yes" %}Y{% endif %} [{{output}}]')


@pytest.mark.unit
def test_unmapped_spaced_placeholder_stays_literal(make_judge):
    evaluator, provider_call = make_judge(rule_prompt="Rule {{Not Mapped}}")

    evaluator._evaluate(required_keys=[])

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith("Rule {{Not Mapped}}")
