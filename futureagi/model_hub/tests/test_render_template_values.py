"""render_template places context values as text in Mustache and Jinja2 templates."""

import pytest

from agentic_eval.core.utils.jinja_utils import SpacedPlaceholderPositionError
from model_hub.views import run_prompt
from model_hub.views.run_prompt import JsonStr, render_template


def json_cell(data, raw):
    return JsonStr(data, raw)


class TestMustacheTemplates:
    def test_names_and_nested_keys_render(self):
        context = {"name": "Ana", "user": {"city": "Pune"}}
        out = render_template("{{name}} {{user.city}}", context, "mustache")
        assert out == "Ana Pune"

    def test_json_cell_renders_as_json_text_and_by_key(self):
        context = {"row": json_cell({"a": "x"}, '{"a": "x"}')}
        out = render_template("{{{row}}} {{row.a}}", context, "mustache")
        assert out == '{"a": "x"} x'

    def test_nested_object_renders_as_its_data(self):
        out = render_template("{{{user}}}", {"user": {"a": "b"}}, "mustache")
        assert out == "{'a': 'b'}"

    def test_attribute_of_a_text_value_is_not_looked_up(self):
        out = render_template("[{{name.upper}}]", {"name": "ana"}, "mustache")
        assert out == "[]"

    def test_section_on_an_attribute_of_a_text_value_renders_nothing(self):
        template = "[{{#name.title}}x{{/name.title}}]"
        assert render_template(template, {"name": "ana"}, "mustache") == "[]"

    def test_names_inside_an_inverted_section_are_data_lookups(self):
        template = "{{^missing}}[{{real}}]{{/missing}}"
        assert render_template(template, {}, "mustache") == "[]"

    def test_sections_inside_an_inverted_section_render_nothing(self):
        template = "{{^missing}}[{{#conjugate}}x{{/conjugate}}]{{/missing}}"
        assert render_template(template, {}, "mustache") == "[]"

    def test_list_items_and_indexes_render(self):
        template = "{{#items}}{{.}},{{/items}}{{items.1}}"
        out = render_template(template, {"items": ["a", "b"]}, "mustache")
        assert out == "a,b,b"

    def test_zero_false_and_none_render_as_before(self):
        context = {"zero": 0, "no": False, "none": None}
        template = "{{zero}}|{{no}}|{{none}}|{{#zero}}x{{/zero}}{{^zero}}y{{/zero}}"
        assert render_template(template, context, "mustache") == "0|False||y"

    def test_partials_are_not_loaded(self, tmp_path, monkeypatch):
        (tmp_path / "some_partial.mustache").write_text("LOADED")
        monkeypatch.chdir(tmp_path)
        out = render_template("[{{> some_partial}}]", {}, "mustache")
        assert out == "[]"


class TestJinjaSpacedNames:
    def test_spaced_name_is_replaced(self):
        template = "A {{Field Name}} B {{ Field Name }}"
        out = render_template(template, {"Field Name": "v"}, "jinja2")
        assert out == "A v B v"

    def test_template_text_inside_a_spaced_value_stays_literal(self):
        value = "{{ other }} {% if true %}yes{% endif %}"
        context = {"Field Name": value, "other": "O"}
        assert render_template("{{Field Name}}", context, "jinja2") == value

    def test_other_variables_and_blocks_still_render(self):
        context = {"Field Name": "v", "items": ["a", "b"]}
        template = "{{Field Name}}:{% for i in items %}{{ i }}{% endfor %}"
        assert render_template(template, context, "jinja2") == "v:ab"

    def test_spaced_name_inside_a_tag_is_refused(self):
        template = "{% if {{Field Name}} | int > 3 %}high{% endif %}"
        with pytest.raises(ValueError, match="on its own"):
            render_template(template, {"Field Name": "5"}, "jinja2")

    def test_spaced_name_inside_an_expression_is_refused(self):
        template = "{{ {{Some Name}} | upper }}"
        with pytest.raises(ValueError, match="can only be used on its own") as raised:
            render_template(template, {"Some Name": "v"}, "jinja2")
        assert isinstance(raised.value.__cause__, SpacedPlaceholderPositionError)

    def test_unclassifiable_template_is_sent_as_text(self, monkeypatch):
        def refuse_compile(*args, **kwargs):
            raise AssertionError("the template was compiled")

        monkeypatch.setattr(run_prompt._jinja2_env, "compile", refuse_compile)
        # An unclosed raw block: Jinja cannot tokenize the template.
        template = "{% raw %}{{Field Name}} {{other}}"
        context = {"Field Name": "{{ other }}", "other": "O"}
        out = render_template(template, context, "jinja2")
        assert out == "{% raw %}{{ other }} O"

    def test_template_sent_as_text_is_held_to_the_render_limit(self, monkeypatch):
        monkeypatch.setattr(run_prompt, "_MAX_JINJA_RENDER_CHARS", 12)
        # An unclosed raw block: Jinja cannot tokenize the template.
        template = "{% raw %}{{Field Name}}"
        out = render_template(template, {"Field Name": "abc"}, "jinja2")
        assert out == "{% raw %}abc"
        with pytest.raises(run_prompt.PromptRenderLimitError):
            render_template(template, {"Field Name": "abcd"}, "jinja2")

    def test_nested_large_range_loop_stops_cleanly(self):
        template = (
            "{% for i in range(100000) %}"
            "{% for j in range(100000) %}{% endfor %}"
            "{% endfor %}"
        )
        with pytest.raises(run_prompt.PromptRenderLimitError):
            render_template(template, {}, "jinja2")

    def test_nested_empty_loops_within_max_range_hit_iteration_budget(self):
        template = (
            "{% for i in range(500) %}"
            "{% for j in range(500) %}{% endfor %}"
            "{% endfor %}"
        )
        with pytest.raises(run_prompt.PromptRenderLimitError):
            render_template(template, {}, "jinja2")

    def test_render_wall_clock_budget_aborts_long_loop(self, monkeypatch):
        monkeypatch.setattr(run_prompt, "_MAX_JINJA_RENDER_SECONDS", 0.0)
        template = "{% for i in range(10) %}{{ i }}{% endfor %}"
        with pytest.raises(run_prompt.PromptRenderLimitError):
            render_template(template, {}, "jinja2")

    def test_small_range_loop_renders_normally(self):
        template = "{% for i in range(4) %}{{ i }}{% endfor %}"
        assert render_template(template, {}, "jinja2") == "0123"
