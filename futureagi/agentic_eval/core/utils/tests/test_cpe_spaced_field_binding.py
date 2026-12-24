"""CustomPromptEvaluator binds spaced field names as values in every prompt part.

A ``{{Field Name}}`` placeholder on its own in the rule prompt, the custom
system prompt or a message turn renders exactly as on ``dev`` for ordinary
values, while template syntax inside the value is passed to the judge
verbatim instead of being evaluated. Anywhere else the placeholder is an
explicit error.

Lives under ``agentic_eval/core/utils/tests/`` because CPE's own tests dir
does not collect under the project pytest config (see test_cpe_clamp.py).
"""

import re
from unittest.mock import Mock

import jinja2
import pytest

from agentic_eval.core.llm.llm import LLM
from agentic_eval.core.utils.jinja_utils import nest_dotted_value
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator import (
    evaluator as evaluator_module,
)
from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)

TEMPLATE_TEXT_VALUE = "{{ 7*7 }} {% if true %}Y{% endif %}"
POSITION_ERROR_PREFIX = (
    "Field placeholders like {{Field Name}} can only be used on their own. "
    "To use a field's value in a condition or expression, "
)
DATA_SECTION = "\n\n--- Input Data ---\n"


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


@pytest.fixture
def judge_logger(monkeypatch):
    from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
        _reset_template_fallback_log_state,
    )

    _reset_template_fallback_log_state()
    logger = Mock()
    monkeypatch.setattr(evaluator_module, "logger", logger)
    return logger


def _sent_messages(provider_call):
    provider_call.assert_called_once()
    return provider_call.call_args.kwargs["prompt"]


def _fallback_warnings(logger):
    return [
        c.kwargs
        for c in logger.warning.call_args_list
        if c.args and c.args[0] == "judge_template_fallback"
    ]


def _dev_render(env, template_str, safe_context, fallback_kwargs=None):
    """``dev``'s spaced-name handling, kept verbatim as the parity oracle.

    Copied from ``CustomPromptEvaluator._render_template`` on ``dev``; the
    rule prompt used the same steps inline, with ``kwargs`` as the fallback.
    """
    if not template_str:
        return template_str
    fallback_kwargs = fallback_kwargs or {}
    to_render = template_str

    raw_vars = re.findall(r"\{\{\s*([^{}]+?)\s*\}\}", to_render)
    for var_name in raw_vars:
        stripped = var_name.strip()
        if " " in stripped:
            if stripped in safe_context:
                replacement = str(safe_context.pop(stripped))
            else:
                replacement = str(fallback_kwargs.get(stripped, "{{" + stripped + "}}"))
            to_render = to_render.replace("{{" + var_name + "}}", replacement)
            to_render = to_render.replace("{{ " + stripped + " }}", replacement)
        elif "." in stripped and stripped in safe_context:
            parts = stripped.split(".")
            value = safe_context.pop(stripped)
            nest_dotted_value(safe_context, parts, value)

    try:
        return env.from_string(to_render).render(**safe_context)
    except (jinja2.TemplateSyntaxError, jinja2.exceptions.SecurityError):
        rendered = to_render
        for key, value in safe_context.items():
            rendered = rendered.replace("{{" + key + "}}", str(value))
            rendered = rendered.replace("{{ " + key + " }}", str(value))
        return rendered


# ── The plain form renders exactly as on dev ────────────────────────────

PARITY_VALUES = [
    pytest.param("plain text", id="text"),
    pytest.param(42, id="int"),
    pytest.param(3.25, id="float"),
    pytest.param("line one\nline two", id="multiline"),
    pytest.param("line one\r\nline two\r\n", id="crlf-multiline"),
    pytest.param("ends with a newline\n", id="trailing-newline"),
    pytest.param("  padded  ", id="padded"),
    pytest.param("مرحبا بالعالم", id="rtl"),
    pytest.param("emoji 👋🏽 ok", id="emoji"),
    pytest.param("50% {a} } { done", id="brace-percent"),
    pytest.param("a < b & \"c\" 'd'", id="markup-characters"),
    pytest.param("", id="empty"),
]

PARITY_TEMPLATES = [
    pytest.param("{{Field Name}}", id="whole-template"),
    pytest.param("{{Field Name}} at the start", id="start"),
    pytest.param("at the end {{Field Name}}", id="end"),
    pytest.param("before a newline {{Field Name}}\n", id="end-newline"),
    pytest.param("[{{ Field Name }}]", id="single-spaces"),
    pytest.param(
        "A {{Field Name}} B {{ Field Name }} C {{Other Field}} D {{Field Name}}",
        id="several-and-repeats",
    ),
    pytest.param(
        "Out {{output}} Up {{ output | upper }} Row {{row.name}} [{{Field Name}}]",
        id="mixed-plain-names",
    ),
    pytest.param(
        "{{ output -}} {{Field Name}} {%- if output %}!{% endif %}",
        id="whitespace-control",
    ),
    pytest.param("{% filter upper %}{{Field Name}}{% endfilter %}", id="filter-block"),
    pytest.param(
        "{% set x %}{{Field Name}}{% endset %}{{ x | length }}", id="set-block"
    ),
    pytest.param("{% for i in [1, 2] %}{{ i }}={{Field Name}};{% endfor %}", id="loop"),
    pytest.param("output.{{Field Name}} row[{{Field Name}}]", id="dotted-text"),
    pytest.param("x\r\n{{Field Name}}\r\n", id="crlf-template"),
    pytest.param(
        "{% autoescape true %}{{Field Name}} {{output}}{% endautoescape %}",
        id="autoescape-block",
    ),
    pytest.param("{{Field Name}} {{ Not Mapped }} {{output}}", id="unmapped-neighbour"),
]


def _parity_inputs(value):
    return {"Field Name": value, "Other Field": "w", "output": "o", "row.name": "n"}


@pytest.mark.unit
@pytest.mark.parametrize("template", PARITY_TEMPLATES)
@pytest.mark.parametrize("value", PARITY_VALUES)
def test_rule_prompt_plain_form_renders_as_on_dev(make_judge, template, value):
    evaluator, provider_call = make_judge(rule_prompt=template)
    inputs = _parity_inputs(value)
    expected = _dev_render(evaluator.env, template, dict(inputs), inputs)

    evaluator._evaluate(required_keys=list(inputs), **inputs)

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith(expected + DATA_SECTION)


@pytest.mark.unit
@pytest.mark.parametrize("template", PARITY_TEMPLATES)
@pytest.mark.parametrize("value", PARITY_VALUES)
def test_system_prompt_and_turn_plain_form_render_as_on_dev(
    make_judge, template, value
):
    evaluator, provider_call = make_judge(
        rule_prompt="Rule",
        system_prompt=template,
        messages=[{"role": "user", "content": template}],
    )
    inputs = _parity_inputs(value)
    # On dev the system prompt pops the spaced key; the turn uses kwargs.
    shared = dict(inputs)
    expected_system = _dev_render(evaluator.env, template, shared, inputs)
    expected_turn = _dev_render(evaluator.env, template, shared, inputs)

    evaluator._evaluate(required_keys=list(inputs), **inputs)

    messages = _sent_messages(provider_call)
    assert messages[0]["content"] == expected_system
    assert messages[1]["content"] == expected_turn


@pytest.mark.unit
@pytest.mark.parametrize(
    "placeholder", ["{{Field Name  }}", "{{  Field Name}}", "{{\tField Name\n}}"]
)
def test_other_inner_whitespace_binds_the_value(make_judge, placeholder):
    """Any whitespace Jinja accepts inside the braces binds the value.

    ``dev`` only substituted ``{{Field Name}}`` and ``{{ Field Name }}``; for
    these spellings it sent the placeholder unrendered and dropped the whole
    template to the plain-text fallback (``{{ output | upper }}`` unrendered).
    """
    evaluator, provider_call = make_judge(
        rule_prompt=f"[{placeholder}] {{{{ output | upper }}}}"
    )

    evaluator._evaluate(
        required_keys=["Field Name", "output"], output="o", **{"Field Name": "v"}
    )

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith("[v] O" + DATA_SECTION)


# ── Template syntax inside a value stays literal ────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "{{ 7*7 }}",
        "{% raw %}",
        "{% if true %}Y{% endif %}",
        "{# hidden #} {{ output }}",
        TEMPLATE_TEXT_VALUE,
    ],
)
def test_template_syntax_in_value_stays_literal(make_judge, monkeypatch, value):
    evaluator, provider_call = make_judge(
        rule_prompt="Rule [{{Field Name}}] {{output}}",
        system_prompt="System [{{Field Name}}]",
        messages=[
            {"role": "user", "content": "Turn [{{ Field Name }}]"},
            {"role": "assistant", "content": "Reply [{{Field Name}}]"},
        ],
    )
    sources = []
    compile_template = evaluator.env.from_string

    def recording_from_string(source, *args, **kwargs):
        sources.append(source)
        return compile_template(source, *args, **kwargs)

    monkeypatch.setattr(evaluator.env, "from_string", recording_from_string)

    result = evaluator._evaluate(
        required_keys=["Field Name", "output"], output="o", **{"Field Name": value}
    )

    assert result["data"]["result"] == "Pass"
    assert len(sources) == 4
    assert all(value not in source for source in sources)
    messages = _sent_messages(provider_call)
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[0]["content"] == f"System [{value}]"
    assert messages[1]["content"] == f"Turn [{value}]"
    assert messages[2]["content"] == f"Reply [{value}]"
    assert messages[3]["content"].startswith(f"Rule [{value}] o" + DATA_SECTION)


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


# ── Any other position is an explicit error ─────────────────────────────

ERROR_POSITIONS = [
    pytest.param("{% if {{Field Name}} %}yes{% endif %}", id="in-tag"),
    pytest.param("{% if {{Field Name}} > 3 %}high{% endif %}", id="in-tag-compare"),
    pytest.param("{{ {{Field Name}} | upper }}", id="in-filter"),
    pytest.param("{{ {{Field Name}} ~ output }}", id="in-expression"),
    pytest.param("{% if output == '{{Field Name}}' %}Y{% endif %}", id="quoted-in-tag"),
    pytest.param('{{ "{{ Field Name }}" }}', id="quoted-in-expression"),
    pytest.param("{% raw %}{{Field Name}}{% endraw %}", id="raw-block"),
    pytest.param("{{ output.{{Field Name}} }}", id="attribute"),
    pytest.param(
        "{% for x in loop.{{Field Name}} %}{{ x }}{% endfor %}", id="loop-attribute"
    ),
    pytest.param("{{ row[{{Field Name}}] }}", id="index"),
    pytest.param("{{{Field Name}}}", id="extra-braces"),
    pytest.param("{{{Field Name}}", id="extra-leading-brace"),
]


def _assert_one_position_warning(judge_logger, part):
    [warning] = _fallback_warnings(judge_logger)
    assert set(warning) == {"template_digest", "template_part", "reason"}
    assert warning["template_part"] == part
    assert warning["reason"] == "spaced_field_not_standalone"
    assert re.fullmatch(r"[0-9a-f]{16}", warning["template_digest"])


@pytest.mark.unit
@pytest.mark.parametrize("template", ERROR_POSITIONS)
def test_spaced_field_outside_plain_form_raises_in_rule_prompt(
    make_judge, judge_logger, template
):
    evaluator, provider_call = make_judge(rule_prompt=f"Rule {template} {{{{output}}}}")

    with pytest.raises(evaluator_module.JudgeTemplateRenderError) as raised:
        evaluator._evaluate(
            required_keys=["Field Name", "output"], output="o", **{"Field Name": "v"}
        )

    assert str(raised.value).startswith(POSITION_ERROR_PREFIX)
    assert str(raised.value).endswith("Check the rule prompt.")
    assert "fi_spaced_field_" not in str(raised.value)
    provider_call.assert_not_called()
    _assert_one_position_warning(judge_logger, "rule prompt")


@pytest.mark.unit
@pytest.mark.parametrize("template", ERROR_POSITIONS)
def test_spaced_field_outside_plain_form_raises_in_system_prompt(
    make_judge, judge_logger, template
):
    evaluator, provider_call = make_judge(
        rule_prompt="Rule {{Field Name}}", system_prompt=template
    )

    with pytest.raises(evaluator_module.JudgeTemplateRenderError) as raised:
        evaluator._evaluate(
            required_keys=["Field Name", "output"], output="o", **{"Field Name": "v"}
        )

    assert str(raised.value).startswith(POSITION_ERROR_PREFIX)
    assert str(raised.value).endswith("Check the system prompt.")
    provider_call.assert_not_called()
    _assert_one_position_warning(judge_logger, "system prompt")


@pytest.mark.unit
@pytest.mark.parametrize("template", ERROR_POSITIONS)
def test_spaced_field_outside_plain_form_raises_in_message_turn(
    make_judge, judge_logger, template
):
    evaluator, provider_call = make_judge(
        rule_prompt="Rule {{output}}",
        messages=[{"role": "user", "content": template}],
    )

    with pytest.raises(evaluator_module.JudgeTemplateRenderError) as raised:
        evaluator._evaluate(
            required_keys=["Field Name", "output"], output="o", **{"Field Name": "v"}
        )

    assert str(raised.value).startswith(POSITION_ERROR_PREFIX)
    assert str(raised.value).endswith("Check the message.")
    provider_call.assert_not_called()
    _assert_one_position_warning(judge_logger, "message")


# ── Comments are dropped, as Jinja does ─────────────────────────────────


@pytest.mark.unit
def test_spaced_field_in_comment_is_dropped(make_judge, judge_logger):
    template = "A{# uses {{Field Name}} #}B {{Field Name}} {#- {{ Field Name }} -#} C"
    evaluator, provider_call = make_judge(
        rule_prompt=template,
        system_prompt=template,
        messages=[{"role": "user", "content": "{# {{Field Name}} #}T"}],
    )

    evaluator._evaluate(
        required_keys=["Field Name", "output"], output="o", **{"Field Name": "v"}
    )

    messages = _sent_messages(provider_call)
    assert messages[0]["content"] == "AB vC"
    assert messages[1]["content"] == "T"
    assert messages[2]["content"].startswith("AB vC" + DATA_SECTION)
    assert _fallback_warnings(judge_logger) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "template",
    [
        "{# compare with {{Order #}} #}Rate {{output}}",
        "{# old: {{Order #}} then {{ output }} #}Rate it",
    ],
)
def test_spaced_field_with_hash_in_comment_renders_as_on_dev(make_judge, template):
    """``Order #`` written back would close the comment at its own ``#}``."""
    evaluator, provider_call = make_judge(
        rule_prompt=template,
        system_prompt=template,
        messages=[{"role": "user", "content": template}],
    )
    inputs = {"Order #": "123", "output": "OUT"}
    shared = dict(inputs)
    expected = _dev_render(evaluator.env, template, shared, inputs)
    assert expected in ("Rate OUT", "Rate it")

    evaluator._evaluate(required_keys=list(inputs), **inputs)

    messages = _sent_messages(provider_call)
    assert messages[0]["content"] == expected
    assert messages[1]["content"] == expected
    assert messages[2]["content"].startswith(expected + DATA_SECTION)


@pytest.mark.unit
def test_spaced_field_in_comment_stays_out_of_literal_fallback(
    make_judge, judge_logger
):
    template = "{# note: {{Field Name}} #}Judge {{output}} vs {{ Not Mapped }}"
    evaluator, provider_call = make_judge(
        rule_prompt=template,
        system_prompt=template,
        messages=[{"role": "user", "content": template}],
    )

    evaluator._evaluate(
        required_keys=["Field Name", "output"],
        output="OUT",
        **{"Field Name": "FIELD-SENTINEL"},
    )

    messages = _sent_messages(provider_call)
    for message in messages[:2]:
        assert "{{Field Name}}" not in message["content"]
        assert "FIELD-SENTINEL" not in message["content"]
        assert "fi_spaced_field_" not in message["content"]
    assert messages[0]["content"] == "{# note: _ #}Judge OUT vs {{Not Mapped}}"
    assert messages[1]["content"] == "{# note: _ #}Judge OUT vs {{Not Mapped}}"
    assert messages[2]["content"].startswith(
        "{# note: _ #}Judge OUT vs {{Not Mapped}}" + DATA_SECTION
    )
    assert {w["reason"] for w in _fallback_warnings(judge_logger)} == {
        "sent_as_literal_text"
    }


# ── A comment placeholder becomes ``_`` next to ``-#}`` and ``#`` ───────

COMMENT_ADJACENCY_TEMPLATES = [
    pytest.param("Rate {{output}}{# n -{{Field Name}}#}\n\n  Done", id="dash-end"),
    pytest.param("A \n  {# x -{{Field Name}}#}\n  B", id="dash-end-lines"),
    pytest.param("{# ref -{{Order #}}#} {{Field Name}}", id="hash-name-dash-end"),
    pytest.param("{# a #{{Field Name}}} b #}X {{output}}", id="hash-before"),
    pytest.param("{# compare with {{Order #}} #}Rate {{output}}", id="hash-name"),
    pytest.param("{#{{Field Name}}#}", id="whole-comment"),
    pytest.param("{#- {{Field Name}} -#}", id="whitespace-control"),
    pytest.param("{# ref -{{Field Name}}#}", id="dash-end-alone"),
]

# On dev an empty value right after ``-`` or ``#`` changed the comment end:
# ``-#}`` trimmed the text after it, or ``#}`` closed the comment early. The
# fixed filler keeps the comment as written; see the divergence test below.
EMPTY_VALUE_DIVERGES = {
    "dash-end",
    "dash-end-lines",
    "hash-name-dash-end",
    "hash-before",
}


def _render_all_parts(make_judge, template, inputs):
    evaluator, provider_call = make_judge(
        rule_prompt=template,
        system_prompt=template,
        messages=[{"role": "user", "content": template}],
    )
    evaluator._evaluate(required_keys=list(inputs), **inputs)
    return evaluator, _sent_messages(provider_call)


def _assert_all_parts(messages, expected):
    assert messages[0]["content"] == expected
    assert messages[1]["content"] == expected
    assert messages[2]["content"].startswith(expected + DATA_SECTION)


COMMENT_ADJACENCY_CASES = [
    pytest.param(template.values[0], value.values[0], id=f"{value.id}-{template.id}")
    for template in COMMENT_ADJACENCY_TEMPLATES
    for value in PARITY_VALUES
    if not (value.values[0] == "" and template.id in EMPTY_VALUE_DIVERGES)
]


@pytest.mark.unit
@pytest.mark.parametrize(("template", "value"), COMMENT_ADJACENCY_CASES)
def test_comment_placeholder_next_to_comment_syntax_renders_as_on_dev(
    make_judge, judge_logger, template, value
):
    inputs = {"Field Name": value, "Order #": value, "output": "OUT"}
    evaluator, messages = _render_all_parts(make_judge, template, inputs)

    _assert_all_parts(
        messages, _dev_render(evaluator.env, template, dict(inputs), inputs)
    )
    assert _fallback_warnings(judge_logger) == []


@pytest.mark.unit
@pytest.mark.parametrize("value", PARITY_VALUES)
@pytest.mark.parametrize("order_value", ["123", "  #7  ", "a\nb"])
def test_comment_field_and_standalone_field_vary_independently(
    make_judge, value, order_value
):
    template = "{# ref -{{Order #}}#} {{Field Name}}"
    inputs = {"Field Name": value, "Order #": order_value, "output": "OUT"}
    evaluator, messages = _render_all_parts(make_judge, template, inputs)

    _assert_all_parts(
        messages, _dev_render(evaluator.env, template, dict(inputs), inputs)
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("template", "inputs", "expected"),
    [
        pytest.param(
            "Rate {{output}}{# n -{{Field Name}}#}\n\n  Done",
            {"Field Name": "", "output": "OUT"},
            "Rate OUT\n\n  Done",
            id="dash-end",
        ),
        pytest.param(
            "A \n  {# x -{{Field Name}}#}\n  B",
            {"Field Name": ""},
            "A \n  \n  B",
            id="dash-end-lines",
        ),
        pytest.param(
            "{# ref -{{Order #}}#} {{Field Name}}",
            {"Field Name": "FV", "Order #": ""},
            " FV",
            id="hash-name-dash-end",
        ),
        pytest.param(
            "{# a #{{Field Name}}} b #}X {{output}}",
            {"Field Name": "", "output": "OUT"},
            "X OUT",
            id="hash-before",
        ),
    ],
)
def test_empty_value_right_after_dash_or_hash_in_comment_differs_from_dev(
    make_judge, template, inputs, expected
):
    """dev pasted the empty value, so ``-#}`` trimmed or ``#}`` closed early."""
    evaluator, messages = _render_all_parts(make_judge, template, inputs)

    _assert_all_parts(messages, expected)
    assert _dev_render(evaluator.env, template, dict(inputs), inputs) != expected


@pytest.mark.unit
@pytest.mark.parametrize("template", COMMENT_ADJACENCY_TEMPLATES)
def test_comment_placeholder_next_to_comment_syntax_stays_out_of_literal_fallback(
    make_judge, judge_logger, template
):
    # The unmapped ``{{ Not Mapped }}`` sends the template out as literal text.
    template = template + " {{ Not Mapped }}"
    inputs = {"Field Name": "FV", "Order #": "ORDER-SENTINEL", "output": "OUT"}
    if "{{Order #}}" not in template:
        inputs["Field Name"] = "FIELD-SENTINEL"
    evaluator, messages = _render_all_parts(make_judge, template, inputs)

    for message in messages[:2]:
        content = message["content"]
        assert "{{Field Name}}" not in content
        assert "{{Order #}}" not in content
        assert "SENTINEL" not in content
        assert "fi_spaced_field_" not in content
        assert "_" in content
    assert messages[2]["content"].split(DATA_SECTION)[0] == messages[0]["content"]
    assert {w["reason"] for w in _fallback_warnings(judge_logger)} == {
        "sent_as_literal_text"
    }


# ── A template the lexer cannot read goes out as plain text ─────────────

PARTS = [
    pytest.param("rule prompt", lambda t: {"rule_prompt": t}, id="rule-prompt"),
    pytest.param(
        "system prompt",
        lambda t: {"rule_prompt": "Rule {{output}}", "system_prompt": t},
        id="system-prompt",
    ),
    pytest.param(
        "message",
        lambda t: {
            "rule_prompt": "Rule {{output}}",
            "messages": [{"role": "user", "content": t}],
        },
        id="message-turn",
    ),
]


def _part_content(messages, part):
    """The text sent for ``part`` when only that part holds the template."""
    if part == "rule prompt":
        final = messages[-1]["content"]
        assert DATA_SECTION in final
        return final.split(DATA_SECTION)[0]
    if part == "system prompt":
        assert messages[0]["role"] == "system"
        return messages[0]["content"]
    [turn] = [m for m in messages[:-1] if m["role"] == "user"]
    return turn["content"]


def _assert_one_unreadable_warning(judge_logger, part):
    [warning] = _fallback_warnings(judge_logger)
    assert set(warning) == {"template_digest", "template_part", "reason"}
    assert warning["template_part"] == part
    assert warning["reason"] == "unreadable"
    assert re.fullmatch(r"[0-9a-f]{16}", warning["template_digest"])


# An unmatched ``{{`` or ``{%`` that leaves the template unreadable as a whole.
UNMATCHED_OPEN_TEMPLATES = [
    pytest.param("Rate {{Field Name}} then {{ output }", id="single-close"),
    pytest.param("Rate {{Field Name}} then {{ 'output", id="open-quote"),
    pytest.param("{{Field Name}} {{ ( output }}", id="open-paren"),
    pytest.param("{{ output and {{Field Name}} is it", id="field-in-open-variable"),
    pytest.param("{{ output {{Field Name}}", id="field-closes-open-variable"),
    pytest.param("{{ {{Field Name}}", id="field-after-open-variable"),
    pytest.param("{% if {{Field Name}} %}yes", id="field-in-unclosed-if"),
]


@pytest.mark.unit
@pytest.mark.parametrize("template", UNMATCHED_OPEN_TEMPLATES)
@pytest.mark.parametrize(("part", "config"), PARTS)
@pytest.mark.parametrize("value", ["hello world", "  padded\n", ""])
def test_unmatched_open_delimiter_sends_value_as_plain_text_as_on_dev(
    make_judge, judge_logger, template, part, config, value
):
    evaluator, provider_call = make_judge(**config(template))
    inputs = {"Field Name": value, "output": "o"}
    expected = _dev_render(evaluator.env, template, dict(inputs), inputs)
    with pytest.raises(jinja2.TemplateSyntaxError):  # dev's own render failed
        evaluator.env.parse(template.replace("{{Field Name}}", value))

    evaluator._evaluate(required_keys=list(inputs), **inputs)

    messages = _sent_messages(provider_call)
    assert _part_content(messages, part) == expected
    for message in messages:
        assert "fi_spaced_field_" not in message["content"]
    _assert_one_unreadable_warning(judge_logger, part)


@pytest.mark.unit
@pytest.mark.parametrize(("part", "config"), PARTS)
def test_unreadable_template_keeps_template_syntax_in_value_as_data(
    make_judge, judge_logger, part, config
):
    template = "Rate {{Field Name}} then {{ output }"
    evaluator, provider_call = make_judge(**config(template))

    evaluator._evaluate(
        required_keys=["Field Name", "output"],
        output="o",
        **{"Field Name": "{{output}} {{ 7*7 }}"},
    )

    content = _part_content(_sent_messages(provider_call), part)
    assert content == "Rate {{output}} {{ 7*7 }} then {{ output }"
    _assert_one_unreadable_warning(judge_logger, part)


@pytest.mark.unit
@pytest.mark.parametrize(("part", "config"), PARTS)
def test_unclosed_variable_the_lexer_accepts_binds_then_falls_back(
    make_judge, judge_logger, part, config
):
    """The lexer reads ``{{ output`` to the end, so the field is bound first."""
    template = "Rate {{Field Name}} then {{ output"
    evaluator, provider_call = make_judge(**config(template))
    inputs = {"Field Name": "hello world", "output": "o"}
    expected = _dev_render(evaluator.env, template, dict(inputs), inputs)

    evaluator._evaluate(required_keys=list(inputs), **inputs)

    assert _part_content(_sent_messages(provider_call), part) == expected
    assert [w["reason"] for w in _fallback_warnings(judge_logger)] == [
        "sent_as_literal_text"
    ]


@pytest.mark.unit
@pytest.mark.parametrize("value", PARITY_VALUES)
def test_stray_closing_braces_in_text_bind_as_on_dev(make_judge, judge_logger, value):
    template = 'Return {"a": {"b": 1}} for {{Field Name}}'
    evaluator, provider_call = make_judge(
        rule_prompt=template,
        system_prompt=template,
        messages=[{"role": "user", "content": template}],
    )
    inputs = {"Field Name": value}
    expected = _dev_render(evaluator.env, template, dict(inputs), inputs)

    evaluator._evaluate(required_keys=list(inputs), **inputs)

    messages = _sent_messages(provider_call)
    assert messages[0]["content"] == expected
    assert messages[1]["content"] == expected
    assert messages[2]["content"].startswith(expected + DATA_SECTION)
    assert _fallback_warnings(judge_logger) == []


UNCLASSIFIABLE_CASES = [
    pytest.param(
        '{{ "{{Field Name}}" }{{Empty Field}}} {{output}}',
        '{{ "hello" }} o',
        id="quoted-then-brace",
    ),
    pytest.param(
        "{{ output }{{Blank Field}}} {% raw %}{{Field Name}}{% endraw %}",
        "{{ output }} {% raw %}hello{% endraw %}",
        id="brace-then-raw",
    ),
    pytest.param(
        '{{ output }{{Blank Field}}} {% if "{{Field Name}}" == "hello" %}'
        "MATCH{% else %}NOMATCH{% endif %}",
        '{{ output }} {% if "hello" == "hello" %}MATCH{% else %}NOMATCH{% endif %}',
        id="brace-then-quoted-in-tag",
    ),
    pytest.param("{% raw %}{{Field Name}}", "{% raw %}hello", id="unclosed-raw"),
]

UNCLASSIFIABLE_INPUTS = {
    "Field Name": "hello",
    "Empty Field": "",
    "Blank Field": "",
    "output": "o",
}


@pytest.mark.unit
@pytest.mark.parametrize(("template", "expected"), UNCLASSIFIABLE_CASES)
@pytest.mark.parametrize(("part", "config"), PARTS)
def test_spaced_field_in_unreadable_template_goes_out_as_plain_text(
    make_judge, judge_logger, template, expected, part, config
):
    """An empty value no longer closes the syntax and gets the rest evaluated."""
    evaluator, provider_call = make_judge(**config(template))

    evaluator._evaluate(
        required_keys=list(UNCLASSIFIABLE_INPUTS), **UNCLASSIFIABLE_INPUTS
    )

    messages = _sent_messages(provider_call)
    assert _part_content(messages, part) == expected
    for message in messages:
        assert "fi_spaced_field_" not in message["content"]
    _assert_one_unreadable_warning(judge_logger, part)


@pytest.mark.unit
def test_unreadable_template_without_mapped_spaced_field_still_falls_back(
    make_judge, judge_logger
):
    evaluator, provider_call = make_judge(rule_prompt="{% raw %}{{output}} [{{ x }}")

    evaluator._evaluate(required_keys=["output"], output="o")

    final = _sent_messages(provider_call)[-1]["content"]
    assert final.startswith("{% raw %}o [{{ x }}" + DATA_SECTION)
    assert [w["reason"] for w in _fallback_warnings(judge_logger)] == [
        "sent_as_literal_text"
    ]
