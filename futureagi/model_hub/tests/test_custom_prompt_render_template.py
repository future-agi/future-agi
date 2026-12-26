"""Unit tests for CustomPromptEvaluator._render_template.

The helper is called at three sites (System via self.system_prompt, every
User / Assistant turn from the multi-message editor, and it mirrors the
edge-case handling rule_prompt already has inline). These tests pin the
edge cases so a future change to the helper can't silently regress the
multi-turn variable-substitution feature.
"""

import pytest
from jinja2.sandbox import SandboxedEnvironment

from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    SPACED_FIELD_POSITION_MESSAGE,
    CustomPromptEvaluator,
    JudgeTemplateRenderError,
)
from agentic_eval.core_evals.fi_utils.utils import PreserveUndefined
from model_hub.views import run_prompt
from model_hub.views.run_prompt import (
    DEFAULT_TEMPLATE_FORMAT,
    TEMPLATE_FORMAT_JINJA2,
    TEMPLATE_FORMAT_MUSTACHE,
    PromptRenderLimitError,
    render_template,
)


@pytest.fixture
def stub_evaluator():
    """Mirrors production env exactly so SSTI tests exercise the same sandbox."""
    inst = CustomPromptEvaluator.__new__(CustomPromptEvaluator)
    inst.env = SandboxedEnvironment(
        variable_start_string="{{",
        variable_end_string="}}",
        undefined=PreserveUndefined,
    )
    return inst


class TestRenderTemplatePlainSubstitution:
    def test_single_variable(self, stub_evaluator):
        out = stub_evaluator._render_template("Hello {{name}}", {"name": "Karthik"})
        assert out == "Hello Karthik"

    def test_multiple_variables(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "Input: {{input}}, Expected: {{expected}}",
            {"input": "yes", "expected": "no"},
        )
        assert out == "Input: yes, Expected: no"

    def test_whitespace_inside_braces(self, stub_evaluator):
        out = stub_evaluator._render_template("Hi {{ name }}", {"name": "Karthik"})
        assert out == "Hi Karthik"

    def test_empty_template_returns_empty(self, stub_evaluator):
        assert stub_evaluator._render_template("", {"x": 1}) == ""

    def test_none_template_returns_none(self, stub_evaluator):
        assert stub_evaluator._render_template(None, {"x": 1}) is None


class TestRenderTemplateJinjaBlockConstructs:
    """Same Environment as rule_prompt so {% if %} / {% for %} / filters
    all work at the helper sites too."""

    def test_if_then_branch(self, stub_evaluator):
        out = stub_evaluator._render_template(
            '{% if x == "yes" %}Y{% else %}N{% endif %}',
            {"x": "yes"},
        )
        assert out == "Y"

    def test_if_else_branch(self, stub_evaluator):
        out = stub_evaluator._render_template(
            '{% if x == "yes" %}Y{% else %}N{% endif %}',
            {"x": "no"},
        )
        assert out == "N"

    def test_for_loop_over_list(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "{% for item in items %}{{item}},{% endfor %}",
            {"items": ["a", "b", "c"]},
        )
        assert out == "a,b,c,"

    def test_filter_pipe(self, stub_evaluator):
        out = stub_evaluator._render_template("{{ name | upper }}", {"name": "karthik"})
        assert out == "KARTHIK"


class TestRenderTemplateEdgeCases:
    def test_variable_name_with_spaces_substitutes_from_context(self, stub_evaluator):
        """{{TTS Testing}} would raise TemplateSyntaxError in Jinja
        (spaces not allowed in variable names). The helper preprocesses
        it into a string replacement from safe_context."""
        out = stub_evaluator._render_template(
            "Result: {{TTS Testing}}", {"TTS Testing": "ok"}
        )
        assert out == "Result: ok"

    def test_variable_name_with_spaces_missing_from_context_stays_literal(
        self, stub_evaluator
    ):
        """When the spaced-name key is missing from context AND from the
        fallback_kwargs, the raw {{name}} form is preserved."""
        out = stub_evaluator._render_template("Result: {{TTS Testing}}", {}, {})
        assert out == "Result: {{TTS Testing}}"

    def test_variable_name_with_spaces_fallback_kwargs(self, stub_evaluator):
        """The fallback_kwargs is consulted for spaced-name keys the
        safe_context lost during path 1's preprocessing."""
        out = stub_evaluator._render_template(
            "Result: {{TTS Testing}}", {}, {"TTS Testing": "from-kwargs"}
        )
        assert out == "Result: from-kwargs"

    def test_dotted_flat_key_is_flattened(self, stub_evaluator):
        """A top-level flat key with a dot ('obj.field') gets flattened
        into nested access so Jinja resolves {{obj.field}} via attribute
        lookup rather than emitting a PreserveUndefined literal."""
        out = stub_evaluator._render_template(
            "Hello {{obj.field}}", {"obj.field": "world"}
        )
        assert out == "Hello world"

    def test_dotted_real_dict_works_natively(self, stub_evaluator):
        """When context holds a real dict, Jinja's normal attribute
        access resolves it - the helper's flattening path is a no-op."""
        out = stub_evaluator._render_template(
            "Hello {{obj.field}}", {"obj": {"field": "world"}}
        )
        assert out == "Hello world"

    def test_unmapped_variable_preserved_literally(self, stub_evaluator):
        """PreserveUndefined keeps unmapped {{name}} tokens as literal
        text so the LLM can still see them, matching rule_prompt."""
        out = stub_evaluator._render_template("Hi {{missing}}", {})
        assert "{{ missing }}" in out or "{{missing}}" in out

    def test_syntax_error_falls_back_to_str_replace(self, stub_evaluator):
        """{{var}} inside {% %} is invalid Jinja. The helper catches the
        TemplateSyntaxError and falls back to plain str.replace so the
        variables still get substituted (only the {% %} tags remain
        literal), matching rule_prompt's fallback."""
        out = stub_evaluator._render_template(
            '{% if {{input}} == "yes" %}Y{% endif %}', {"input": "yes"}
        )
        assert "yes" in out  # {{input}} got replaced
        assert "{% if" in out  # tag structure preserved (fallback path)

    def test_syntax_error_fallback_leaves_unknown_vars_alone(self, stub_evaluator):
        """The str.replace fallback only replaces known safe_context keys.
        A totally unknown reference stays literal."""
        out = stub_evaluator._render_template(
            '{% if {{missing}} == "yes" %}Y{% endif %}', {}
        )
        assert "{{missing}}" in out
        assert "{% if" in out

    @pytest.mark.parametrize(
        "value",
        [
            "{{ 7*7 }}",
            "{% if true %}X{% endif %}",
            "{{ ''.__class__ }}",
            "{{ 7*7 }} {% if true %}X{% endif %} {{ ''.__class__ }}",
        ],
    )
    def test_spaced_field_value_renders_literally(self, stub_evaluator, value):
        """A mapped spaced-name value is output as data; template syntax
        inside it is not evaluated."""
        out = stub_evaluator._render_template(
            "Result: [{{Field Name}}]", {"Field Name": value}
        )
        assert out == f"Result: [{value}]"

    def test_spaced_field_value_with_other_placeholder_stays_literal(
        self, stub_evaluator
    ):
        out = stub_evaluator._render_template(
            "[{{Field Name}}] [{{input}}]",
            {"Field Name": "{{input}}", "input": "real-input"},
        )
        assert out == "[{{input}}] [real-input]"

    @pytest.mark.parametrize(
        "placeholder", ["{{Field Name}}", "{{ Field Name }}", "{{  Field Name  }}"]
    )
    def test_spaced_field_inner_whitespace_variants(self, stub_evaluator, placeholder):
        out = stub_evaluator._render_template(
            f"Result: {placeholder}", {"Field Name": "ok"}
        )
        assert out == "Result: ok"

    def test_spaced_field_repeated_substitutes_everywhere(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "{{Field Name}} / {{ Field Name }}", {"Field Name": "{{ 7*7 }}"}
        )
        assert out == "{{ 7*7 }} / {{ 7*7 }}"

    def test_spaced_field_fallback_value_renders_literally(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "Result: {{Field Name}}", {}, {"Field Name": "{{ 7*7 }}"}
        )
        assert out == "Result: {{ 7*7 }}"

    def test_spaced_field_in_syntax_error_fallback_stays_literal(self, stub_evaluator):
        """In the str.replace fallback the spaced value is filled last, so
        placeholders inside it are not substituted again."""
        out = stub_evaluator._render_template(
            '{% if {{input}} == "yes" %}Y{% endif %} [{{Field Name}}]',
            {"input": "yes", "Field Name": "{{input}}"},
        )
        assert out == '{% if yes == "yes" %}Y{% endif %} [{{input}}]'

    def test_spaced_field_alongside_jinja_expressions(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "{{ name | upper }} {{Field Name}} {% if flag %}on{% endif %}",
            {"name": "karthik", "Field Name": "{{ name }}", "flag": True},
        )
        assert out == "KARTHIK {{ name }} on"

    @pytest.mark.parametrize(
        "template",
        [
            "{% raw %}{{Field Name}}{% endraw %} {{output}}",
            "{% if output == '{{Field Name}}' %}Y{% else %}N{% endif %}",
            "{{ '{{Field Name}}' }} {{output}}",
            "{% raw %}{{Field Name}}{% endraw %} {{Field Name}}",
            "{% if {{Field Name}} | int > 3 %}high{% endif %}",
            "{{{Field Name}}} {{ output }}",
        ],
    )
    def test_spaced_placeholder_outside_plain_form_raises(
        self, stub_evaluator, template
    ):
        ctx = {"Field Name": "v", "output": "o"}
        with pytest.raises(JudgeTemplateRenderError) as raised:
            stub_evaluator._render_template(template, ctx, part="system prompt")
        assert str(raised.value) == (
            f"{SPACED_FIELD_POSITION_MESSAGE} Check the system prompt."
        )

    def test_spaced_placeholder_in_comment_is_dropped(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "{# {{Field Name}} #}{{Field Name}} {{output}}",
            {"Field Name": "v", "output": "o"},
        )
        assert out == "v o"

    @pytest.mark.parametrize(
        "template,expected",
        [
            ("{% raw %}{{Field Name}}", "{% raw %}v"),
            ('{{ "{{Field Name}}" }{{Empty Field}}} {{output}}', '{{ "v" }} o'),
            ("Rate {{Field Name}} then {{ output }", "Rate v then {{ output }"),
        ],
    )
    def test_spaced_placeholder_in_unreadable_template_goes_out_as_text(
        self, stub_evaluator, template, expected
    ):
        ctx = {"Field Name": "v", "Empty Field": "", "output": "o"}
        out = stub_evaluator._render_template(template, ctx, part="message")
        assert out == expected
        assert "Field Name" not in ctx

    def test_stray_closing_braces_in_text_still_bind(self, stub_evaluator):
        out = stub_evaluator._render_template(
            'Return {"a": {"b": 1}} for {{Field Name}}', {"Field Name": "{{ 7*7 }}"}
        )
        assert out == 'Return {"a": {"b": 1}} for {{ 7*7 }}'

    @pytest.mark.parametrize(
        "template,expected",
        [
            ("Rate {{output}}{# n -{{Field Name}}#}\n\n  Done", "Rate o\n\n  Done"),
            ("A \n  {# x -{{Field Name}}#}\n  B", "A \n  \n  B"),
            ("{# ref -{{Order #}}#} {{Field Name}}", " v"),
            ("{# a #{{Field Name}}} b #}X {{output}}", "X o"),
            ("{# compare with {{Order #}} #}Rate {{output}}", "Rate o"),
            ("{#{{Field Name}}#}", ""),
            ("{#- {{Field Name}} -#}", ""),
            ("{# ref -{{Field Name}}#}", ""),
        ],
    )
    @pytest.mark.parametrize("value", ["v", ""])
    def test_comment_placeholder_next_to_comment_syntax(
        self, stub_evaluator, template, expected, value
    ):
        """The fixed ``_`` filler keeps the comment as written for any value."""
        ctx = {"Field Name": value, "Order #": value, "output": "o"}
        if "{{Order #}}" in template:
            ctx["Field Name"] = "v"  # used on its own; only ``Order #`` varies
        assert stub_evaluator._render_template(template, ctx) == expected

    def test_comment_placeholder_in_literal_fallback_is_filler(self, stub_evaluator):
        out = stub_evaluator._render_template(
            "{# a #{{Field Name}}} b #}X {{output}} {{ Not Mapped }}",
            {"Field Name": "FIELD-SENTINEL", "output": "o"},
        )
        assert out == "{# a #_} b #}X o {{Not Mapped}}"

    def test_spaced_name_with_hash_in_comment_keeps_comment_closed(
        self, stub_evaluator
    ):
        out = stub_evaluator._render_template(
            "{# compare with {{Order #}} #}Rate {{output}}",
            {"Order #": "123", "output": "OUT"},
        )
        assert out == "Rate OUT"

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("a\r\nb\n", "[a\nb\n]"),
            ("  pad  ", "[  pad  ]"),
            ("", "[]"),
        ],
    )
    def test_spaced_field_whitespace_renders_as_pasted_text(
        self, stub_evaluator, value, expected
    ):
        out = stub_evaluator._render_template("[{{Field Name}}]", {"Field Name": value})
        assert out == expected

    def test_spaced_field_trailing_newline_at_end_is_dropped_as_before(
        self, stub_evaluator
    ):
        out = stub_evaluator._render_template(
            "Result: {{Field Name}}", {"Field Name": "ok\n"}
        )
        assert out == "Result: ok"


class TestRenderTemplateContextMutation:
    """Path 1 (rule_prompt) mutates safe_context before paths 2/3 run.
    Verify the helper's mutation behaviour is consistent with that."""

    def test_spaced_name_key_popped_from_context(self, stub_evaluator):
        """When a spaced-name variable is substituted, its key is popped
        from safe_context. A second call with the same context won't
        find it - which is the whole reason the helper accepts a
        fallback_kwargs argument."""
        ctx = {"TTS Testing": "ok"}
        stub_evaluator._render_template("Result: {{TTS Testing}}", ctx)
        assert "TTS Testing" not in ctx

    def test_spaced_name_binding_does_not_enter_context(self, stub_evaluator):
        """Generated render names stay local to one render call."""
        ctx = {"TTS Testing": "ok", "other": "x"}
        stub_evaluator._render_template("{{TTS Testing}} {{other}}", ctx)
        assert ctx == {"other": "x"}
        assert not any(key.startswith("fi_spaced_field_") for key in ctx)

    def test_dotted_flat_key_replaced_by_nested_form(self, stub_evaluator):
        """After flattening, the flat 'obj.field' key is removed from
        safe_context and 'obj' now holds a nested dict."""
        ctx = {"obj.field": "world"}
        stub_evaluator._render_template("Hello {{obj.field}}", ctx)
        assert "obj.field" not in ctx
        assert isinstance(ctx.get("obj"), dict)
        assert ctx["obj"].get("field") == "world"


class TestRenderTemplateDefaultBehavior:
    def test_default_template_format_remains_jinja2(self):
        assert DEFAULT_TEMPLATE_FORMAT == "jinja2"

    def test_missing_template_format_preserves_run_prompt_rendering(self):
        out = render_template(
            "{% for item in items %}<{{item}}>{% endfor %}", {"items": ["a", "b"]}
        )
        assert out == "<a><b>"

    def test_explicit_jinja2_still_renders_jinja(self):
        out = render_template(
            "Hello {% if name == 'Karthik' %}{{name}}{% endif %}",
            {"name": "Karthik"},
            TEMPLATE_FORMAT_JINJA2,
        )
        assert out == "Hello Karthik"


class TestRenderTemplateMustacheEscaping:
    """Experiments opt out of escaping without changing Run Prompt columns."""

    VALUE = 'He said "x < y & z"'

    def test_explicit_mustache_preserves_run_prompt_escaping(self):
        out = render_template(
            "In: {{ ctx }}", {"ctx": self.VALUE}, TEMPLATE_FORMAT_MUSTACHE
        )
        assert out == "In: He said &quot;x &lt; y &amp; z&quot;"

    def test_experiment_variable_is_not_html_escaped(self):
        out = render_template(
            "In: {{ ctx }}",
            {"ctx": self.VALUE},
            TEMPLATE_FORMAT_MUSTACHE,
            escape_mustache=False,
        )
        assert out == f"In: {self.VALUE}"

    def test_sections_and_unescaped_tags_still_render(self):
        out = render_template(
            "{{#items}}[{{.}}]{{/items}}{{^none}} {{{ctx}}} {{&ctx}}{{/none}}",
            {"items": ["<a>", "b&c"], "none": [], "ctx": self.VALUE},
            TEMPLATE_FORMAT_MUSTACHE,
            escape_mustache=False,
        )
        assert out == f"[<a>][b&c] {self.VALUE} {self.VALUE}"

    def test_raw_mode_keeps_data_only_lookup(self):
        # Attributes of a value are never read, escaped or not.
        out = render_template(
            "[{{ctx.upper}}][{{ctx.__class__}}]",
            {"ctx": "abc"},
            TEMPLATE_FORMAT_MUSTACHE,
            escape_mustache=False,
        )
        assert out == "[][]"

    def test_raw_mode_reads_no_partials(self):
        out = render_template(
            "a{{> /etc/hostname}}b",
            {},
            TEMPLATE_FORMAT_MUSTACHE,
            escape_mustache=False,
        )
        assert out == "ab"

    def test_raw_mode_keeps_render_size_limit(self, monkeypatch):
        monkeypatch.setattr(run_prompt, "_MAX_JINJA_RENDER_CHARS", 10)
        with pytest.raises(PromptRenderLimitError):
            render_template(
                "{{ctx}}",
                {"ctx": "x" * 11},
                TEMPLATE_FORMAT_MUSTACHE,
                escape_mustache=False,
            )


class TestRenderTemplateSSTIProtection:
    """SSTI regression: pin every escape route so a switch back to plain
    Environment turns these red."""

    def test_class_mro_subclasses_walk_is_blocked(self, stub_evaluator):
        payload = "{{ ''.__class__.__mro__[1].__subclasses__() }}"
        out = stub_evaluator._render_template(payload, {})
        assert "subprocess" not in out.lower()
        assert "popen" not in out.lower()
        assert "<class " not in out

    def test_globals_walk_is_blocked(self, stub_evaluator):
        payload = "{{ ''.__class__.__init__.__globals__ }}"
        out = stub_evaluator._render_template(payload, {})
        assert "__builtins__" not in out
        assert "'os'" not in out
        assert "posix" not in out.lower()

    def test_getattr_via_pipe_is_blocked(self, stub_evaluator):
        payload = "{{ '' | attr('__class__') | attr('__mro__') }}"
        out = stub_evaluator._render_template(payload, {})
        assert "<class " not in out
        assert "type '" not in out

    def test_dict_class_walk_is_blocked(self, stub_evaluator):
        payload = "{{ {}.__class__.__base__.__subclasses__() }}"
        out = stub_evaluator._render_template(payload, {})
        assert "subprocess" not in out.lower()
        assert "popen" not in out.lower()

    def test_user_object_class_access_is_blocked(self, stub_evaluator):
        class Marker:
            secret = "should-not-leak"

        payload = "{{ obj.__class__.__name__ }}"
        out = stub_evaluator._render_template(payload, {"obj": Marker()})
        assert "Marker" not in out

    def test_plain_variable_still_works_under_sandbox(self, stub_evaluator):
        out = stub_evaluator._render_template("Hello {{ name }}", {"name": "Karthik"})
        assert out == "Hello Karthik"
