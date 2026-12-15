"""render_template places context values as text in every template format."""

import pytest

from model_hub.views.run_prompt import JsonStr, render_template


def json_cell(data, raw):
    return JsonStr(data, raw)


class TestFStringTemplates:
    def test_plain_names_are_replaced(self):
        context = {"name": "Ana", "Field Name": "x"}
        out = render_template("Hi {name}, {Field Name}", context, "f-string")
        assert out == "Hi Ana, x"

    def test_json_cell_renders_as_its_json_text(self):
        context = {"row": json_cell({"a": 1}, '{"a": 1}')}
        out = render_template("Row: {row}", context, "f-string")
        assert out == 'Row: {"a": 1}'

    def test_doubled_braces_stay_literal(self):
        out = render_template("{{name}} {name}", {"name": "Ana"}, "f-string")
        assert out == "{name} Ana"

    def test_a_key_containing_a_dot_is_read_as_one_name(self):
        assert render_template("{a.b}", {"a.b": "v"}, "f-string") == "v"

    @pytest.mark.parametrize(
        "template", ["{row.keys}", "{row[a]}", "{name.upper}", "{}", "{0}"]
    )
    def test_fields_other_than_context_names_are_missing_names(self, template):
        context = {"row": json_cell({"a": 1}, '{"a": 1}'), "name": "Ana"}
        with pytest.raises(KeyError):
            render_template(template, context, "f-string")

    def test_fields_inside_a_format_spec_follow_the_same_rule(self):
        context = {"name": "Ana", "row": json_cell({}, "{}")}
        with pytest.raises(KeyError):
            render_template("{name:{row.keys}}", context, "f-string")

    def test_unknown_name_is_a_missing_key(self):
        with pytest.raises(KeyError):
            render_template("{missing}", {}, "f-string")

    def test_small_format_spec_still_works(self):
        out = render_template("[{name:>5}]", {"name": "Ana"}, "f-string")
        assert out == "[  Ana]"

    def test_large_format_spec_is_refused(self):
        with pytest.raises(ValueError, match="too large"):
            render_template("{name:>100000}", {"name": "Ana"}, "f-string")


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
