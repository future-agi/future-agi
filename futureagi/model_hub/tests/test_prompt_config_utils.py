"""Unit tests for model_hub.utils.prompt_config helpers.

These pin the template-format contract shared by every prompt runner:
- the current ``run_prompt_config.template_format`` key wins over the legacy
  ``configuration.template_format`` (issue #5948);
- the ``"jinja"`` spelling renders exactly like ``"jinja2"`` while stored
  configs keep their spelling;
- partial ``run_prompt_config`` edits stand alone (the form removes keys by
  leaving them out, so a full merge would resurrect the previous model's
  settings after a model switch) and only a saved template_format carries
  over when the patch leaves it out; an empty patch is an explicit clear.
"""

import pytest

from model_hub.utils.prompt_config import (
    TEMPLATE_FORMAT_JINJA2,
    canonical_template_format,
    edit_run_prompt_config,
    resolve_prompt_template_format,
    resolve_template_format,
)


class TestResolveTemplateFormat:
    def test_sources_are_checked_in_precedence_order(self):
        first = {"template_format": "f-string"}
        second = {"template_format": "mustache"}
        assert resolve_template_format(first, second) == "f-string"
        assert resolve_template_format(None, second) == "mustache"
        assert resolve_template_format({}, second) == "mustache"

    def test_skips_empty_values(self):
        assert resolve_template_format({"template_format": ""}, {}) is None

    def test_current_key_wins_over_legacy(self):
        config = {
            "run_prompt_config": {"template_format": "f-string"},
            "configuration": {"template_format": "mustache"},
        }
        assert resolve_prompt_template_format(config) == "f-string"

    def test_legacy_configuration_fallback(self):
        config = {"configuration": {"template_format": "mustache"}}
        assert resolve_prompt_template_format(config) == "mustache"

    def test_top_level_key_for_run_prompter_rows(self):
        config = {"template_format": "mustache", "temperature": 0.7}
        assert resolve_prompt_template_format(config) == "mustache"

    def test_top_level_key_wins_over_nested_legacy_wrapper(self):
        config = {
            "template_format": "mustache",
            "configuration": {"template_format": "f-string"},
        }
        assert resolve_prompt_template_format(config) == "mustache"

    def test_entry_shape_used_by_extract_variables(self):
        entry = {
            "messages": [{"role": "user", "content": "hi"}],
            "run_prompt_config": {"template_format": "jinja"},
        }
        assert resolve_prompt_template_format(entry) == "jinja"

    def test_returns_none_when_unset(self):
        assert resolve_prompt_template_format({}) is None
        assert resolve_prompt_template_format(None) is None
        assert resolve_prompt_template_format("not-a-dict") is None


class TestCanonicalTemplateFormat:
    def test_jinja_alias_maps_to_jinja2(self):
        assert canonical_template_format("jinja") == TEMPLATE_FORMAT_JINJA2

    def test_known_formats_pass_through(self):
        assert canonical_template_format("jinja2") == "jinja2"
        assert canonical_template_format("mustache") == "mustache"
        assert canonical_template_format("f-string") == "f-string"

    def test_none_and_unknown_pass_through(self):
        assert canonical_template_format(None) is None
        assert canonical_template_format("handlebars") == "handlebars"


class TestRenderTemplateAcceptsJinjaAlias:
    """render_template raised ValueError for the "jinja" spelling before #5948."""

    @pytest.fixture
    def render_template(self):
        from model_hub.views.run_prompt import render_template

        return render_template

    def test_jinja_renders_like_jinja2(self, render_template):
        assert render_template("Hi {{ name }}", {"name": "Ada"}, "jinja") == "Hi Ada"

    def test_jinja2_still_renders(self, render_template):
        assert render_template("Hi {{ name }}", {"name": "Ada"}, "jinja2") == "Hi Ada"

    def test_unknown_format_still_raises(self, render_template):
        with pytest.raises(ValueError, match="Unknown template_format"):
            render_template("Hi {{ name }}", {"name": "Ada"}, "handlebars")


class TestEditRunPromptConfig:
    def test_none_patch_keeps_stored_config(self):
        stored = {"template_format": "mustache", "modelType": "llm"}
        assert edit_run_prompt_config(stored, None) is stored

    def test_patch_stands_alone_and_carries_only_the_saved_format(self):
        # The form removes keys by leaving them out: after a model switch the
        # old model's settings must not survive the edit.
        stored = {"template_format": "f-string", "modelType": "llm", "voice": "alloy"}
        merged = edit_run_prompt_config(stored, {"modelType": "tts"})
        assert merged == {"modelType": "tts", "template_format": "f-string"}
        # the stored dict is not mutated
        assert stored["modelType"] == "llm"

    def test_patch_format_wins_over_saved_format(self):
        stored = {"template_format": "f-string", "modelType": "llm"}
        merged = edit_run_prompt_config(stored, {"template_format": "mustache"})
        assert merged == {"template_format": "mustache"}

    def test_explicit_null_format_is_a_clear_not_a_carry(self):
        stored = {"template_format": "mustache"}
        merged = edit_run_prompt_config(
            stored, {"modelType": "llm", "template_format": None}
        )
        assert merged == {"modelType": "llm", "template_format": None}

    def test_empty_patch_is_an_explicit_clear(self):
        stored = {"template_format": "mustache"}
        assert edit_run_prompt_config(stored, {}) == {}

    def test_saved_format_read_from_the_legacy_wrapper(self):
        stored = {"configuration": {"template_format": "mustache"}}
        merged = edit_run_prompt_config(stored, {"modelType": "llm"})
        assert merged == {"modelType": "llm", "template_format": "mustache"}

    def test_saved_format_read_from_the_current_nested_key(self):
        stored = {
            "run_prompt_config": {"template_format": "mustache", "voice": "alloy"}
        }
        merged = edit_run_prompt_config(stored, {"modelType": "llm"})
        assert merged == {"modelType": "llm", "template_format": "mustache"}

    def test_stored_none_returns_patch(self):
        assert edit_run_prompt_config(None, {"template_format": "jinja"}) == {
            "template_format": "jinja"
        }

    def test_stored_non_dict_returns_patch(self):
        assert edit_run_prompt_config("legacy", {"modelType": "llm"}) == {
            "modelType": "llm"
        }
