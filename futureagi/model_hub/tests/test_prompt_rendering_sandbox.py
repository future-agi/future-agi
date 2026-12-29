"""Tests for sandboxed prompt rendering and SSTI refusal in prompt_rendering.py."""

from __future__ import annotations

import datetime
import decimal
import uuid

import pytest

from model_hub.utils.prompt_rendering import (
    TEMPLATE_FORMAT_FSTRING,
    TEMPLATE_FORMAT_JINJA2,
    TEMPLATE_FORMAT_MUSTACHE,
    JsonStr,
    TemplateExpressionRefused,
    add_template_context_value,
    render_fstring_template,
    render_mustache_template,
    render_template,
)


class _DummyObject:
    _private = "top-secret"
    secret = "should-not-leak"


class TestJinja2SandboxedRendering:
    @pytest.mark.parametrize(
        "payload",
        [
            "{{ x.__class__.__mro__ }}",
            '{{ "".__class__.__base__.__subclasses__() }}',
            "{{ cycler.__init__.__globals__ }}",
            "{{ namespace.__init__.__globals__ }}",
            "{{ obj._private }}",
        ],
    )
    def test_refuses_ssti_attribute_traversal_when_refuse_unsafe(self, payload):
        with pytest.raises(TemplateExpressionRefused) as exc_info:
            render_template(
                payload,
                {"x": "hello", "obj": _DummyObject()},
                TEMPLATE_FORMAT_JINJA2,
                refuse_unsafe=True,
            )
        assert "not allowed" in str(exc_info.value).lower()

    def test_default_sandbox_never_leaks_dunder_attributes(self):
        rendered = render_template(
            "prefix:{{ x.__class__ }}:suffix",
            {"x": "hello"},
            TEMPLATE_FORMAT_JINJA2,
            refuse_unsafe=False,
        )
        assert "<class" not in rendered
        assert rendered == "prefix::suffix"

    def test_renders_valid_jinja_and_spaced_column_names(self):
        rendered = render_template(
            "Hello {{ user name }}! {% for item in items %}[{{ item }}]{% endfor %}",
            {"user name": "Ada", "items": ["a", "b"]},
            TEMPLATE_FORMAT_JINJA2,
            refuse_unsafe=True,
        )
        assert rendered == "Hello Ada! [a][b]"


class TestFstringSandboxedRendering:
    def test_renders_keys_nested_dicts_list_indices_and_safe_formats(self):
        uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
        ctx = {
            "user name": "Grace",
            "profile": {"role": "engineer", "scores": [10, 20]},
            "ratio": decimal.Decimal("0.75"),
            "day": datetime.date(2026, 12, 18),
            "id": uid,
            "val": 3.14159,
        }
        out = render_fstring_template(
            "{user name} | {profile.role} | {profile[scores][1]} | {val:.2f} | {day:%Y-%m-%d} | {id}",
            ctx,
        )
        assert out == (
            "Grace | engineer | 20 | 3.14 | 2026-12-18 | "
            "12345678-1234-5678-1234-567812345678"
        )

    @pytest.mark.parametrize(
        "template",
        [
            "{x.__class__}",
            "{x.__class__.__init__.__globals__}",
            "{obj._private}",
            "{obj.secret}",
            "{}",
            "{0}",
            "{x:5000}",
            "{x:{width}}",
            "{unmatched",
            "dangling}",
        ],
    )
    def test_refuses_ssti_attribute_access_wide_specs_and_malformed_braces(
        self, template
    ):
        with pytest.raises(ValueError):
            render_template(
                template,
                {"x": "hi", "obj": _DummyObject(), "width": 10},
                TEMPLATE_FORMAT_FSTRING,
            )

    def test_missing_key_raises_key_error(self):
        with pytest.raises(KeyError):
            render_fstring_template("Hello {missing}", {"present": "ok"})


class TestMustacheSandboxedRendering:
    def test_renders_variables_escaping_sections_and_list_indices(self):
        out = render_mustache_template(
            "Esc={{html}} Raw={{{html}}} List={{#items}}({{.}}){{/items}} Inv={{^empty}}none{{/empty}} First={{items.0}}",
            {"html": "<b>hi</b>", "items": ["x", "y"], "empty": []},
        )
        assert (
            out
            == "Esc=&lt;b&gt;hi&lt;/b&gt; Raw=<b>hi</b> List=(x)(y) Inv=none First=x"
        )

    def test_never_invokes_callables_and_ignores_partials(self):
        called = []

        def dangerous_lambda(*args, **kwargs):
            called.append(True)
            return "EXECUTED"

        out = render_template(
            "Start {{> /etc/passwd}} {{#fn}}inner{{/fn}} {{obj.__class__}} End",
            {"fn": dangerous_lambda, "obj": _DummyObject()},
            TEMPLATE_FORMAT_MUSTACHE,
        )
        assert called == []
        assert "EXECUTED" not in out
        assert "root:" not in out
        assert "inner" in out


class TestContextPreparationAndErrors:
    def test_add_template_context_value_json_str_lists_and_dotted_names(self):
        ctx: dict = {}
        obj_val = add_template_context_value(
            ctx, "meta.payload", '{"city": "Tokyo", "pop": 14}', TEMPLATE_FORMAT_JINJA2
        )
        list_val = add_template_context_value(
            ctx, "tags", '["sec", "guard"]', TEMPLATE_FORMAT_JINJA2
        )
        assert isinstance(obj_val, JsonStr)
        assert str(obj_val) == '{"city": "Tokyo", "pop": 14}'
        assert obj_val["city"] == "Tokyo"
        assert ctx["meta"]["payload"] is obj_val
        assert list_val == ["sec", "guard"]
        assert ctx["tags"] == ["sec", "guard"]

        rendered = render_template(
            "{{ meta.payload.city }} / {{ meta.payload }} / {{ tags|join(',') }}",
            ctx,
            TEMPLATE_FORMAT_JINJA2,
            refuse_unsafe=True,
        )
        assert rendered == 'Tokyo / {"city": "Tokyo", "pop": 14} / sec,guard'

    def test_unknown_template_format_raises_value_error(self):
        with pytest.raises(ValueError, match="Unknown template_format"):
            render_template("hello", {}, "unknown-format")
