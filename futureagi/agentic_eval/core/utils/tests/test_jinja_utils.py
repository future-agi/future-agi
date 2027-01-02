"""Tests for ``nest_dotted_value`` (TH-5443 regression coverage).

The bug: ``required_keys`` like ``spans.0.gen_ai.span.kind`` were nested into
a dict with the string key ``"0"``, but Jinja parses ``.0`` as list index 0
and raised ``UndefinedError: dict object has no element 0``. The fix builds
a list at the parent level whenever the next path component is numeric.

These tests are pure (no Django, no IO) so they run fast and don't break
when the surrounding eval pipeline changes.
"""

import pytest
from jinja2 import Environment
from jinja2.sandbox import SandboxedEnvironment

from agentic_eval.core.utils.jinja_utils import (
    SpacedPlaceholderPositionError,
    SpacedPlaceholderUnclassifiableError,
    bind_spaced_placeholders,
    bind_spaced_placeholders_as_text,
    handled_when_missing,
    nest_dotted_value,
    render_variables,
    replace_placeholders_literally,
)

# ── Backward compatibility (the TH-4715 word-only path) ─────────────────


def test_pure_dict_path_two_levels():
    out = {}
    nest_dotted_value(out, ["json_col", "field"], "X")
    assert out == {"json_col": {"field": "X"}}


def test_pure_dict_path_deep():
    out = {}
    nest_dotted_value(out, ["a", "b", "c", "d"], 42)
    assert out == {"a": {"b": {"c": {"d": 42}}}}


def test_pure_dict_preserves_existing_siblings():
    out = {"json_col": {"existing": 1}}
    nest_dotted_value(out, ["json_col", "field"], "X")
    assert out == {"json_col": {"existing": 1, "field": "X"}}


# ── The bug — numeric components become list indices ────────────────────


def test_single_numeric_creates_list():
    """The exact failure case from the bug report."""
    out = {}
    nest_dotted_value(out, ["spans", "0", "gen_ai", "span", "kind"], "AGENT")
    assert out == {"spans": [{"gen_ai": {"span": {"kind": "AGENT"}}}]}


def test_numeric_at_leaf_creates_list():
    out = {}
    nest_dotted_value(out, ["items", "0"], "first")
    nest_dotted_value(out, ["items", "1"], "second")
    assert out == {"items": ["first", "second"]}


def test_out_of_order_indices_auto_grow():
    out = {}
    nest_dotted_value(out, ["spans", "2", "k"], "C")
    nest_dotted_value(out, ["spans", "0", "k"], "A")
    nest_dotted_value(out, ["spans", "1", "k"], "B")
    assert out == {"spans": [{"k": "A"}, {"k": "B"}, {"k": "C"}]}


def test_sparse_index_pads_with_none():
    out = {}
    nest_dotted_value(out, ["items", "3"], "fourth")
    assert out == {"items": [None, None, None, "fourth"]}


# ── Mixed dict + list nesting ───────────────────────────────────────────


def test_dict_containing_list():
    out = {}
    nest_dotted_value(out, ["a", "b", "0", "c"], "X")
    assert out == {"a": {"b": [{"c": "X"}]}}


def test_list_containing_list():
    out = {}
    nest_dotted_value(out, ["matrix", "0", "1"], "X")
    assert out == {"matrix": [[None, "X"]]}


def test_multiple_keys_populate_same_list():
    """Two required_keys with shared parent paths share the same list."""
    out = {}
    nest_dotted_value(out, ["spans", "0", "name"], "first_span")
    nest_dotted_value(out, ["spans", "0", "kind"], "AGENT")
    nest_dotted_value(out, ["spans", "1", "name"], "second_span")
    assert out == {
        "spans": [
            {"name": "first_span", "kind": "AGENT"},
            {"name": "second_span"},
        ]
    }


# ── Wrong-typed existing children get replaced ──────────────────────────


def test_wrong_typed_child_dict_replaced_with_list():
    """Defensive: if an earlier call left a dict where a list now belongs, we replace it."""
    out = {"spans": {}}
    nest_dotted_value(out, ["spans", "0", "k"], "X")
    assert out == {"spans": [{"k": "X"}]}


def test_wrong_typed_child_list_replaced_with_dict():
    out = {"obj": []}
    nest_dotted_value(out, ["obj", "field"], "X")
    assert out == {"obj": {"field": "X"}}


# ── End-to-end: the renderer no longer raises ───────────────────────────


def _render(template_str: str, **context) -> str:
    """Render with Jinja the same way CustomPromptEvaluator/AgentEvaluator do."""
    return Environment().from_string(template_str).render(**context)


def test_jinja_renders_numeric_indexed_path():
    """The actual user-visible bug fix: this used to raise UndefinedError."""
    out = {}
    nest_dotted_value(out, ["spans", "0", "gen_ai", "span", "kind"], "AGENT")
    rendered = _render("kind: {{ spans.0.gen_ai.span.kind }}", **out)
    assert rendered == "kind: AGENT"


def test_jinja_renders_word_only_path():
    """Regression: TH-4715's original use case still works."""
    out = {}
    nest_dotted_value(out, ["json_col", "field"], "value")
    rendered = _render("{{ json_col.field }}", **out)
    assert rendered == "value"


def test_jinja_for_loop_over_populated_list():
    """Multi-element list populated via the helper is iterable in Jinja."""
    out = {}
    nest_dotted_value(out, ["spans", "0", "kind"], "A")
    nest_dotted_value(out, ["spans", "1", "kind"], "B")
    nest_dotted_value(out, ["spans", "2", "kind"], "C")
    rendered = _render("{% for s in spans %}[{{ s.kind }}]{% endfor %}", **out)
    assert rendered == "[A][B][C]"


def test_jinja_bracket_access_also_works():
    """spans[0] syntax (in addition to spans.0) resolves correctly."""
    out = {}
    nest_dotted_value(out, ["spans", "0", "kind"], "X")
    rendered = _render("{{ spans[0].kind }}", **out)
    assert rendered == "X"


# ── Spaced field names are bound as render values ───────────────────────


def test_bind_spaced_rewrites_mapped_placeholder_and_pops_key():
    ctx = {"Field Name": "v", "other": "o"}
    out, bindings = bind_spaced_placeholders("A {{Field Name}} {{other}}", ctx)
    assert out == "A {{ fi_spaced_field_0 }} {{other}}"
    assert bindings == {"fi_spaced_field_0": "v"}
    assert ctx == {"other": "o"}


@pytest.mark.parametrize(
    "template",
    [
        "{{Field Name}}",
        "{{ Field Name }}",
        "{{  Field Name  }}",
        "{{Field Name }}",
        "{{\tField Name\n}}",
    ],
)
def test_bind_spaced_accepts_any_inner_whitespace(template):
    out, bindings = bind_spaced_placeholders(template, {"Field Name": "v"})
    assert out == "{{ fi_spaced_field_0 }}"
    assert bindings == {"fi_spaced_field_0": "v"}


def test_bind_spaced_repeated_field_shares_one_binding():
    out, bindings = bind_spaced_placeholders(
        "{{Field Name}} and {{ Field Name }}", {"Field Name": "v"}
    )
    assert out == "{{ fi_spaced_field_0 }} and {{ fi_spaced_field_0 }}"
    assert bindings == {"fi_spaced_field_0": "v"}


def test_bind_spaced_uses_fallback_when_context_lacks_key():
    ctx = {}
    out, bindings = bind_spaced_placeholders(
        "{{Field Name}}", ctx, {"Field Name": "from-fallback"}
    )
    assert out == "{{ fi_spaced_field_0 }}"
    assert bindings == {"fi_spaced_field_0": "from-fallback"}
    assert ctx == {}


def test_bind_spaced_internal_name_avoids_context_key():
    ctx = {"fi_spaced_field_0": "existing", "Field Name": "v"}
    out, bindings = bind_spaced_placeholders("{{Field Name}}", ctx)
    assert out == "{{ fi_spaced_field_1 }}"
    assert bindings == {"fi_spaced_field_1": "v"}
    assert ctx == {"fi_spaced_field_0": "existing"}


def test_bind_spaced_internal_name_avoids_name_in_template():
    out, bindings = bind_spaced_placeholders(
        "{{fi_spaced_field_0}} {{Field Name}}", {"Field Name": "v"}
    )
    assert out == "{{fi_spaced_field_0}} {{ fi_spaced_field_1 }}"
    assert bindings == {"fi_spaced_field_1": "v"}


@pytest.mark.parametrize(
    "template",
    [
        "{{TTS Testing}}",
        "{{  TTS Testing }}",
        "{{name | upper}}",
        "{{  a if b else c  }}",
        "{% if x %}{{ y }}{% endif %}",
        "{{obj.field}}",
    ],
)
def test_bind_spaced_leaves_other_placeholders_unchanged(template):
    ctx = {"name": "n", "a": 1, "b": True, "c": 2, "x": 1, "y": 2}
    out, bindings = bind_spaced_placeholders(template, ctx, {})
    assert out == template
    assert bindings == {}


@pytest.mark.parametrize(
    "template,expected",
    [
        ("{{ name | upper }}", "{{name | upper}}"),
        ("{{ a if b else c }}", "{{a if b else c}}"),
    ],
)
def test_bind_spaced_single_spaced_expression_is_written_as_before(template, expected):
    # Any unmapped spaced inner text was written back without the spaces;
    # Jinja renders both spellings the same.
    ctx = {"name": "n", "a": 1, "b": True, "c": 2}
    out, bindings = bind_spaced_placeholders(template, ctx, {})
    assert out == expected
    assert bindings == {}
    env = SandboxedEnvironment()
    assert env.from_string(out).render(**ctx) == env.from_string(template).render(**ctx)


def test_bind_spaced_unmapped_single_spaced_form_is_written_as_before():
    out, bindings = bind_spaced_placeholders(
        "{{ Not Mapped }} {% raw %}{{ Not Mapped }}{% endraw %} {{Field Name}}",
        {"Field Name": "v"},
    )
    assert out == (
        "{{Not Mapped}} {% raw %}{{Not Mapped}}{% endraw %} {{ fi_spaced_field_0 }}"
    )
    assert bindings == {"fi_spaced_field_0": "v"}


def test_bind_spaced_stringifies_values():
    _, bindings = bind_spaced_placeholders("{{Field Name}}", {"Field Name": 7})
    assert bindings == {"fi_spaced_field_0": "7"}


def test_bind_spaced_keeps_value_whitespace_as_template_text():
    out, bindings = bind_spaced_placeholders(
        "[{{Field Name}}]", {"Field Name": " \n a b \r\n"}
    )
    assert out == "[ \n {{ fi_spaced_field_0 }} \r\n]"
    assert bindings == {"fi_spaced_field_0": "a b"}


def test_bind_spaced_whitespace_only_value_is_template_text():
    out, bindings = bind_spaced_placeholders("[{{Field Name}}]", {"Field Name": " \n"})
    assert out == "[ \n]"
    assert bindings == {}


def test_render_variables_writes_line_breaks_as_template_text():
    env = SandboxedEnvironment(newline_sequence="\r\n")
    context = render_variables({"x": "a\nb"}, {"fi_spaced_field_0": "1\r2\n3"}, env)
    assert context == {"x": "a\nb", "fi_spaced_field_0": "1\r\n2\r\n3"}


def test_render_variables_output_is_not_autoescaped():
    env = SandboxedEnvironment(autoescape=True)
    template, bindings = bind_spaced_placeholders(
        "{{Field Name}} {{ other }}", {"Field Name": "a < b", "other": "<"}
    )
    context = render_variables({"other": "<"}, bindings, env)
    assert env.from_string(template).render(**context) == "a < b &lt;"


def test_bound_value_renders_as_text():
    value = "{{ 7*7 }} {% if true %}X{% endif %} {{ ''.__class__ }}"
    template, bindings = bind_spaced_placeholders(
        "[{{Field Name}}]", {"Field Name": value}
    )
    rendered = SandboxedEnvironment().from_string(template).render(**bindings)
    assert rendered == f"[{value}]"


def test_replace_literally_fills_bound_values_last():
    out = replace_placeholders_literally(
        "{{input}} | {{ fi_spaced_field_0 }}",
        {"input": "yes"},
        {"fi_spaced_field_0": "{{input}}"},
    )
    assert out == "yes | {{input}}"


def test_replace_literally_without_bindings_matches_plain_replace():
    out = replace_placeholders_literally(
        "{% if {{input}} %}{{ input }}{% endif %} {{missing}}", {"input": "yes"}
    )
    assert out == "{% if yes %}yes{% endif %} {{missing}}"


# ── Only the plain form is bound ────────────────────────────────────────


@pytest.mark.parametrize(
    "template",
    [
        "{% if {{Field Name}} > 3 %}high{% endif %}",
        "{{ {{Field Name}} | int + 1 }}",
        "{% for m in {{Field Name}} %}{{ m }}{% endfor %}",
        "{% raw %}{{Field Name}}{% endraw %} {{output}}",
        "{% if output == '{{Field Name}}' %}Y{% else %}N{% endif %}",
        "{{ '{{Field Name}}' }} {{output}}",
        '{{ "{{ Field Name }}" }} {{output}}',
        "{% set label = '{{Field Name}}' %}{{ label }}",
        "{{ output.{{Field Name}} }}",
        "{{ row[{{Field Name}}] }}",
        "{{{Field Name}}} {{ output }}",
        "{{{Field Name}} {{ output }}",
        "{{Field Name}} {% raw %}{{ Field Name }}{% endraw %}",
    ],
)
def test_bind_spaced_other_positions_raise_and_keep_context(template):
    ctx = {"Field Name": "v", "output": "o"}
    with pytest.raises(SpacedPlaceholderPositionError):
        bind_spaced_placeholders(template, ctx)
    assert ctx == {"Field Name": "v", "output": "o"}


def test_bind_spaced_other_position_with_fallback_value_raises():
    with pytest.raises(SpacedPlaceholderPositionError):
        bind_spaced_placeholders(
            "{% if {{Field Name}} %}y{% endif %}", {}, {"Field Name": "v"}
        )


def test_bind_spaced_unmapped_placeholder_in_tag_is_left_alone():
    template = "{% if {{Not Mapped}} %}y{% endif %}"
    assert bind_spaced_placeholders(template, {"output": "o"}) == (template, {})


def test_bind_spaced_comment_placeholder_becomes_fixed_filler():
    ctx = {"Field Name": "v"}
    out, bindings = bind_spaced_placeholders("{# {{Field Name}} #}{{Field Name}}", ctx)
    assert out == "{# _ #}{{ fi_spaced_field_0 }}"
    assert bindings == {"fi_spaced_field_0": "v"}
    assert ctx == {}


def test_bind_spaced_comment_only_placeholder_binds_nothing():
    ctx = {"Field Name": "v"}
    out, bindings = bind_spaced_placeholders("A{# {{Field Name}} #}B", ctx)
    assert out == "A{# _ #}B"
    assert bindings == {}
    assert SandboxedEnvironment().from_string(out).render() == "AB"


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # ``Order #`` written back would end the comment at its ``#}``.
        ("{# compare with {{Order #}} #}Rate {{output}}", "Rate OUT"),
        ("{# old: {{Order #}} then {{ output }} #}Rate it", "Rate it"),
        # The filler must not join a ``#`` and a ``}`` either.
        ("{# a #{{Order #}}} b #}Rate {{output}}", "Rate OUT"),
        ("{# a #{{Order #}}{{ Order # }}} b #}Rate {{output}}", "Rate OUT"),
        ("{#{{Order #}}#}Rate {{output}}", "Rate OUT"),
    ],
)
def test_bind_spaced_comment_placeholder_never_closes_the_comment(template, expected):
    env = SandboxedEnvironment()
    ctx = {"Order #": "123", "output": "OUT"}
    out, bindings = bind_spaced_placeholders(template, ctx, env=env)
    assert "Order" not in out
    assert bindings == {}
    assert env.from_string(out).render(**render_variables(ctx, bindings, env)) == (
        expected
    )


def test_bind_spaced_comment_placeholder_stays_out_of_literal_fallback():
    # The unmapped ``{{ Not Mapped }}`` makes Jinja reject the template, so it
    # goes out as literal text; the comment's placeholder must not be in it.
    ctx = {"Field Name": "v", "output": "OUT"}
    template = "{# note: {{Field Name}} #}Judge {{output}} vs {{ Not Mapped }}"
    out, bindings = bind_spaced_placeholders(template, ctx)
    literal = replace_placeholders_literally(out, ctx, bindings)
    assert literal == "{# note: _ #}Judge OUT vs {{Not Mapped}}"
    assert "{{Field Name}}" not in literal


def test_bind_spaced_name_with_hash_in_comment_stays_out_of_literal_fallback():
    ctx = {"Order #": "123", "output": "OUT"}
    template = "{# was {{Order #}} #}Judge {{output}} vs {{ Not Mapped }}"
    out, bindings = bind_spaced_placeholders(template, ctx)
    literal = replace_placeholders_literally(out, ctx, bindings)
    assert literal == "{# was _ #}Judge OUT vs {{Not Mapped}}"
    assert "Order" not in literal
    assert "123" not in literal


@pytest.mark.parametrize(
    ("template", "ctx"),
    [
        # Unclosed raw block: Jinja rejects it with or without the value pasted.
        ("{% raw %}{{Field Name}}", {"Field Name": "v"}),
        (
            '{{ "{{Field Name}}" }{{Empty Field}}} {{output}}',
            {"Field Name": "v", "Empty Field": "", "output": "o"},
        ),
        (
            "{{ output }{{Blank Field}}} {% raw %}{{Field Name}}{% endraw %}",
            {"Field Name": "v", "Blank Field": "", "output": "o"},
        ),
        (
            '{{ output }{{Blank Field}}} {% if "{{Field Name}}" == "hello" %}'
            "MATCH{% else %}NOMATCH{% endif %}",
            {"Field Name": "hello", "Blank Field": "", "output": "o"},
        ),
        # Lexed, but not parseable with the field pasted: not read as a whole.
        ("{{ output and {{Field Name}} is it", {"Field Name": "v", "output": "o"}),
        ("{{ {{Field Name}}", {"Field Name": "v"}),
        ("{% if {{Field Name}} %}yes", {"Field Name": "v"}),
    ],
)
def test_bind_spaced_template_the_lexer_rejects_either_way_raises(template, ctx):
    before = dict(ctx)
    with pytest.raises(SpacedPlaceholderUnclassifiableError) as raised:
        bind_spaced_placeholders(template, ctx, env=SandboxedEnvironment())
    assert not isinstance(raised.value, SpacedPlaceholderPositionError)
    assert raised.value.reason == "unreadable"
    assert ctx == before


@pytest.mark.parametrize(
    ("template", "ctx", "expected"),
    [
        ("{% raw %}{{Field Name}}", {"Field Name": "v"}, "{% raw %}v"),
        (
            '{{ "{{Field Name}}" }{{Empty Field}}} {{output}}',
            {"Field Name": "v", "Empty Field": "", "output": "o"},
            '{{ "v" }} o',
        ),
        (
            "Rate {{Field Name}} then {{ output",
            {"Field Name": "{{output}} {% if %}", "output": "o"},
            "Rate {{output}} {% if %} then {{ output",
        ),
        (
            "{# {{Field Name}} {{ Not Mapped }} {{output}}",
            {"Field Name": "  pad\n", "output": "o"},
            "{#   pad\n {{Not Mapped}} o",
        ),
    ],
)
def test_bind_spaced_as_text_fills_whole_value_as_data(template, ctx, expected):
    out, bindings = bind_spaced_placeholders_as_text(template, ctx)
    assert replace_placeholders_literally(out, ctx, bindings) == expected
    assert "Field Name" not in ctx
    assert "Empty Field" not in ctx


def test_bind_spaced_as_text_uses_fallback_and_avoids_names():
    ctx = {"fi_spaced_field_0": "x"}
    out, bindings = bind_spaced_placeholders_as_text(
        "{% raw %}{{Field Name}} {{fi_spaced_field_1}}", ctx, {"Field Name": "v"}
    )
    assert out == "{% raw %}{{ fi_spaced_field_2 }} {{fi_spaced_field_1}}"
    assert bindings == {"fi_spaced_field_2": "v"}


def test_bind_spaced_lexer_rejected_template_without_mapped_field_is_unchanged():
    template = "{% raw %}{{Not Mapped}} {{output}}"
    ctx = {"output": "o"}
    assert bind_spaced_placeholders(template, ctx) == (template, {})
    assert ctx == {"output": "o"}


def test_bind_spaced_probe_name_avoids_name_in_template():
    template = "{{fi_spaced_probe_0x}} {{Field Name}}"
    out, bindings = bind_spaced_placeholders(template, {"Field Name": "v"})
    assert out == "{{fi_spaced_probe_0x}} {{ fi_spaced_field_0 }}"
    assert bindings == {"fi_spaced_field_0": "v"}


SENT = {"output": "Gladly!", "mode": "easy", "Agent Reply": "Hi", "turns": '[{"a": 1}]'}


def handled(template, missing=("context",), **sent):
    return handled_when_missing(
        missing, ["Judge it.", None, template], {**SENT, **sent}, parse_json=True
    )


@pytest.mark.parametrize(
    "template",
    [
        "{% if context %}Context: {{ context }}{% endif %} {{ output }}",
        "{% if output and not context %}None.{% else %}{{ context }}{% endif %}",
        "{% if lang %}{% elif context is defined %}{{ context }}{% endif %}",
        "{% if context|length > 0 %}{{ context }}{% endif %} {{ output }}",
        "{% if context|trim %}{{ context }}{% endif %}",
        "{% if context != '' %}{{ context }}{% endif %}",
        "{% if context is not none %}{{ context }}{% endif %}",
        "{{ context | default('none', true) }} {{ output }}",
        "{{ context|d('none') }}",
        "{{ context if context else 'none' }}",
        "{{ context or 'none' }}",
        "{{ output or context }}",
        "{{ output | default(context) }}",
        "{% set shown = context or 'none' %}{{ shown }}",
        "{% set has = context is defined and context|length > 0 %}"
        "{% if has %}{{ context }}{% endif %}",
        "{% macro show(body) %}{% if body %}{{ body }}{% endif %}{% endmacro %}"
        "{{ show(context) }}",
        "{% if mode == 'strict' %}Policy: {{ context }}{% endif %} {{ output }}",
        "{% for one in context %}{{ one }}{% else %}none{% endfor %}",
        "{% if context %}{% for one in context %}{{ one }}{% endfor %}{% endif %}",
        "{% if context.text %}{{ context.text }}{% endif %}",
        "{% if context > 5 %}{{ context }}{% endif %}",
        "{% if not context %}The agent said nothing: fail.{% endif %} {{ context }}",
        # A name of ours in the same template, which Jinja cannot read.
        "{{Agent Reply}} {{ context | default('none', true) }}",
        # What only a text or a number can do.
        "{% if context.strip() %}{{ context }}{% endif %}",
        "{% if context.lower() == 'de' %}{{ context }}{% endif %}{{ output }}",
        "{% if context.split(',')|length > 2 %}{{ context }}{% endif %}",
        "{% if context|int >= 3 %}{{ context }}{% endif %}",
        "{% if context|float|round > 0.5 %}{{ context }}{% endif %}",
        "{% if context * 2 %}{{ context }}{% endif %}",
        "{% if context|tojson == '1' %}{{ context }}{% endif %}",
        # Printed, and the author says what it means when it is not there.
        "{% if context %}Use it.{% else %}There is none.{% endif %} {{ context }}",
        "{% if context == '' %}There is none.{% endif %} {{ context }}",
        "{% if context|length == 0 %}There is none.{% endif %} {{ context }}",
        "{% if not context|trim %}There is none.{% endif %} {{ context }}",
        "{% if not context.strip() %}There is none.{% endif %} {{ context }}",
        "{% if output and not context %}There is none.{% endif %} {{ context }}",
        "{% set has = context|length > 0 %}{% if has %}Use it.{% else %}There is none."
        "{% endif %} {{ context }}",
        "{{ 'Use it.' if context else 'There is none.' }} {{ context }}",
        "{% if context is undefined %}There is none.{% endif %} {{ context }}",
    ],
)
def test_a_template_can_say_what_happens_without_an_input(template):
    assert handled(template) == {"context"}


@pytest.mark.parametrize(
    "template",
    [
        "Context: {{ context }}",
        "{{ context | upper }} {% if output %}{{ output }}{% endif %}",
        "{{ 'Context: ' ~ context }}",
        "{{ context.text }}",
        # Asked for, and printed all the same.
        "{% if context|length > 500 %}Be strict. {% endif %}Answer: {{ context }}",
        "{% if context and output %}Both. {% endif %}{{ context }}",
        "{% if output == context %}Same. {% endif %}{{ context }}",
        "{% for context in turns %}{% if context %}x{% endif %}{% endfor %}{{ context }}",
        "{% set shown = context %}{{ shown }}",
        "{% macro show(body) %}{{ body }}{% endmacro %}{{ show(context) }}",
        "{% for one in context %}{{ one }}{% endfor %}",
        "{{ context.strip() }}",
        "{{ context.upper()|trim }}",
        "{{ context[:100] }}",
        "{{ context|int }}",
        "{{ context|tojson }}",
        # The author says the same of an input that is there.
        "{% if context|length > 500 %}Strict.{% else %}Mild.{% endif %} {{ context }}",
        "{% if context|length < 500 %}It is short.{% endif %} {{ context }}",
        "{% if context == 'de' %}German.{% else %}Another one.{% endif %} {{ context }}",
        "{% if context|int >= 3 %}High.{% else %}Low.{% endif %} {{ context }}",
        "{% if context > 5 %}High.{% else %}Low.{% endif %} {{ context }}",
        "{% if output == context %}Same.{% else %}Not.{% endif %} {{ context }}",
        "{% if context %}, and {% else %}. {% endif %}{{ context }}",
        "{# {% if context %} #}{{ context }}",
        "{% raw %}{% if context %}{% endraw %}{{ context }}",
        "{% if context %}{{ context }}",  # Jinja cannot read it
        "Is the answer polite?",  # nobody would learn that it is missing
        "",
    ],
)
def test_an_input_that_is_only_printed_is_needed(template):
    assert handled(template) == set()


def test_one_input_with_a_method_does_not_hide_what_is_said_of_another():
    """One call that the trial could not make refused every missing input."""
    template = (
        "{% if lang.lower() == 'de' %}German.{% endif %}"
        "{% if context %}{{ context }}{% endif %}{{ page }}"
    )

    assert handled(template, ["lang", "context", "page"]) == {"lang", "context"}


def test_the_values_that_were_sent_are_not_changed():
    user = {"name": "Ann"}
    sent = {"user": user, "user.age": 4}

    handled_when_missing(["user.mail"], ["{% if user.mail %}x{% endif %}"], sent)

    assert user == {"name": "Ann"}


def test_an_input_that_one_of_the_texts_prints_is_needed():
    texts = ["{% if context %}{{ context }}{% endif %}", "Context: {{ context }}"]

    assert handled_when_missing(["context"], texts, SENT) == set()


@pytest.mark.parametrize(
    ("template", "missing", "left"),
    [
        (
            "{% if user.name %}{{ user.name }}{% endif %}{{ user.age }}",
            ["user.name", "user.age"],
            {"user.name"},
        ),
        ("{% if spans.0.kind %}x{% endif %}", ["spans.0.kind", "y"], {"spans.0.kind"}),
        ("{% if a %}{{ a }} ({{ b }}){% endif %}", ["a", "b"], {"a", "b"}),
        ("{% if a %}{{Source Name}}: {{ a }}{% endif %}", ["a", "Source Name"], None),
        ("{{Source Name}} {% if a %}{{ a }}{% endif %}", ["a", "Source Name"], {"a"}),
    ],
)
def test_each_missing_input_is_decided_by_itself(template, missing, left):
    assert handled(template, missing) == (set(missing) if left is None else left)


@pytest.mark.parametrize(
    "criteria",
    [
        "{{ 'Context: ' + docs }}",
        "{{ {'context': docs}|tojson }}",
        "{{ [output, docs]|join(' / ') }}",
        "{{ 'Context: %s'|format(docs) }}",
        "{{ 'Context: {}'.format(docs) }}",
        "{{ 'Context: %s' % docs }}",
        "{% for k, v in docs|dictsort %}{{ k }}: {{ v }}{% endfor %}",
        "{% for d in docs|sort(attribute='rank') %}Doc: {{ d.text }}{% endfor %}",
        "{% for d in docs|list %}Doc: {{ d }}{% endfor %}",
        "{% set c = docs|trim %}Context: {{ c }}",
        "{% set c = 'Context: ' + docs %}{{ c }}",
        "{% set all = docs|list %}{% for d in all %}{{ d }}{% endfor %}",
    ],
)
def test_an_input_is_needed_in_whatever_form_it_is_shown(criteria):
    """The judge read "Context: " and nothing behind it, and gave its verdict."""
    template = f"Is {{{{ output }}}} right? {criteria}"

    assert handled_when_missing(["docs"], [template], {"output": "4"}) == set()


@pytest.mark.parametrize(
    "criteria",
    [
        "{% if docs %}{{ 'Context: ' + docs }}{% endif %}",
        "{% if docs %}{% for d in docs|sort %}{{ d }}{% endfor %}{% endif %}",
        "{% set c = docs|trim %}{% if c %}Context: {{ c }}{% else %}No context.{% endif %}",
        "{% set n = docs|length %}{% if n == 0 %}There is no context.{% endif %}",
        "{% set has = docs is defined and docs|length > 0 %}{% if has %}{{ docs }}{% endif %}",
        "{{ docs|default('No context.') }}",
        "{% for d in docs|sort %}{{ d }}{% else %}No documents.{% endfor %}",
    ],
)
def test_criteria_that_say_what_happens_without_an_input_still_handle_it(criteria):
    template = f"Is {{{{ output }}}} right? {criteria}"

    assert handled_when_missing(["docs"], [template], {"output": "4"}) == {"docs"}
