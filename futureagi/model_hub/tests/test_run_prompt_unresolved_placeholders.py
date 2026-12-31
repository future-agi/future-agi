"""What Run Prompt does with placeholders that have no value in a row.

In Mustache, a row is sent with empty text for a placeholder it cannot fill: a
missing or deleted column, a missing key, an index past the end of a list. Jinja
refuses such a row and names the placeholder. A prompt that could not be prepared
at all, or whose values could not be read, is not sent.

``render_template(strict=True)`` raises ``UnresolvedPromptPlaceholdersError``
naming the missing placeholders. Only the template is checked:
placeholder-looking text inside a value stays literal.
"""

import json
import uuid
from unittest import mock

import pytest
from django.db import OperationalError

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.utils.prompt_sandbox import (
    PromptRenderLimitError,
    UnresolvedTemplateNamesError,
    render_in_sandbox,
)
from model_hub.views import run_prompt as run_prompt_module
from model_hub.views.run_prompt import (
    TEMPLATE_FORMAT_FSTRING,
    TEMPLATE_FORMAT_JINJA2,
    TEMPLATE_FORMAT_MUSTACHE,
    PromptPreparationError,
    TemplateRenderError,
    UnresolvedPromptPlaceholdersError,
    populate_placeholders,
    render_template,
)

BRACES_IN_VALUE = "Reply using {{ customer_name }} as the greeting."


class TestUnresolvedPromptPlaceholdersError:
    def test_message_names_the_placeholders(self):
        error = UnresolvedPromptPlaceholdersError(["beta", "alpha"])

        assert error.placeholders == ["beta", "alpha"]
        assert "alpha" in str(error)
        assert "beta" in str(error)

    def test_duplicates_are_collapsed(self):
        assert UnresolvedPromptPlaceholdersError(["a", "a", "b"]).placeholders == [
            "a",
            "b",
        ]

    def test_without_names_the_message_is_generic(self):
        error = UnresolvedPromptPlaceholdersError(["", None])

        assert error.placeholders == []
        assert "not sent" in str(error)

    def test_is_a_template_render_error_so_row_handlers_record_it(self):
        error = UnresolvedPromptPlaceholdersError(["a"])

        assert isinstance(error, TemplateRenderError)
        assert isinstance(error, ValueError)


class TestStrictRenderRefusesMissingNames:
    def test_jinja_raises_on_a_missing_variable(self):
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "Summarize {{ input_column }}",
                {},
                template_format=TEMPLATE_FORMAT_JINJA2,
                strict=True,
            )

        assert exc.value.placeholders == ["input_column"]

    def test_jinja_names_every_missing_variable_not_just_the_first(self):
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "{{ alpha }} then {{ beta }}",
                {},
                template_format=TEMPLATE_FORMAT_JINJA2,
                strict=True,
            )

        assert exc.value.placeholders == ["alpha", "beta"]

    def test_jinja_missing_key_of_a_json_value_raises(self):
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "{{ account.plan }}",
                {"account": {"name": "Acme"}},
                template_format=TEMPLATE_FORMAT_JINJA2,
                strict=True,
            )

        assert exc.value.placeholders == ["plan"]

    def test_jinja_attribute_of_a_missing_variable_raises(self):
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "{{ account.name }}",
                {},
                template_format=TEMPLATE_FORMAT_JINJA2,
                strict=True,
            )

        assert exc.value.placeholders == ["account"]

    def test_jinja_in_process_fallback_is_strict_too(self):
        with pytest.raises(UnresolvedTemplateNamesError) as exc:
            render_in_sandbox("Hi {{ who }}", {}, strict=True)

        assert exc.value.names == ["who"]

    def test_mustache_raises_instead_of_rendering_an_empty_string(self):
        # chevron renders an unknown key as "", which is how a wrong prompt
        # reached the provider without anything looking broken.
        assert (
            render_template(
                "Summarize {{missing}}", {}, template_format=TEMPLATE_FORMAT_MUSTACHE
            )
            == "Summarize "
        )

        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "Summarize {{missing}} and {{{raw}}} and {{&amp}}",
                {},
                template_format=TEMPLATE_FORMAT_MUSTACHE,
                strict=True,
            )

        assert exc.value.placeholders == ["missing", "raw", "amp"]

    def test_mustache_missing_dotted_key_raises(self):
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "{{account.plan}}",
                {"account": {"name": "Acme"}},
                template_format=TEMPLATE_FORMAT_MUSTACHE,
                strict=True,
            )

        assert exc.value.placeholders == ["account.plan"]

    def test_fstring_still_refuses_a_missing_key(self):
        with pytest.raises((KeyError, ValueError)):
            render_template(
                "Summarize {input_column}",
                {},
                template_format=TEMPLATE_FORMAT_FSTRING,
                strict=True,
            )


class TestStrictRenderKeepsValidPrompts:
    @pytest.mark.parametrize(
        "template_format,template",
        [
            (TEMPLATE_FORMAT_JINJA2, "Summarize {{ input_column }}"),
            (TEMPLATE_FORMAT_MUSTACHE, "Summarize {{input_column}}"),
            (TEMPLATE_FORMAT_FSTRING, "Summarize {input_column}"),
        ],
    )
    def test_resolved_placeholders_render_unchanged(self, template_format, template):
        rendered = render_template(
            template,
            {"input_column": "the transcript"},
            template_format=template_format,
            strict=True,
        )

        assert rendered == "Summarize the transcript"

    @pytest.mark.parametrize(
        "template_format,template",
        [
            (TEMPLATE_FORMAT_JINJA2, "Summarise: {{ notes }}"),
            (TEMPLATE_FORMAT_MUSTACHE, "Summarise: {{{notes}}}"),
        ],
    )
    def test_braces_inside_a_value_stay_literal(self, template_format, template):
        rendered = render_template(
            template,
            {"notes": BRACES_IN_VALUE},
            template_format=template_format,
            strict=True,
        )

        assert rendered == "Summarise: " + BRACES_IN_VALUE

    def test_jinja_raw_block_stays_literal(self):
        rendered = render_template(
            "{% raw %}{{ literal }}{% endraw %} ok",
            {},
            template_format=TEMPLATE_FORMAT_JINJA2,
            strict=True,
        )

        assert rendered == "{{ literal }} ok"

    @pytest.mark.parametrize(
        "template,expected",
        [
            ("{% if notes is defined %}{{ notes }}{% else %}none{% endif %}", "none"),
            ("{{ notes | default('none') }}", "none"),
            ("{% if notes %}{{ notes }}{% else %}none{% endif %}", "none"),
            ("{{ notes or 'none' }}", "none"),
        ],
    )
    def test_jinja_optional_values_stay_optional(self, template, expected):
        rendered = render_template(
            template, {}, template_format=TEMPLATE_FORMAT_JINJA2, strict=True
        )

        assert rendered == expected

    def test_jinja_loop_and_set_variables_are_not_missing(self):
        rendered = render_template(
            "{% set sep = ', ' %}{% for x in items %}{{ x }}{{ sep }}{% endfor %}",
            {"items": ["a", "b"]},
            template_format=TEMPLATE_FORMAT_JINJA2,
            strict=True,
        )

        assert rendered == "a, b, "

    def test_mustache_section_bodies_are_not_checked(self):
        # Inside a section, names are looked up in each item first, which is
        # not known before rendering; a missing section renders nothing.
        rendered = render_template(
            "{{#items}}{{name}}{{nickname}} {{/items}}{{#extra}}{{gone}}{{/extra}}",
            {"items": [{"name": "one"}, {"name": "two"}]},
            template_format=TEMPLATE_FORMAT_MUSTACHE,
            strict=True,
        )

        assert rendered.strip() == "one two"

    def test_mustache_comments_and_delimiters_are_not_placeholders(self):
        rendered = render_template(
            "{{! a note }}{{=<% %>=}}<% name %> {{ literal }}",
            {"name": "Ada"},
            template_format=TEMPLATE_FORMAT_MUSTACHE,
            strict=True,
        )

        assert rendered == "Ada {{ literal }}"

    def test_jinja_dotted_access_resolves(self):
        rendered = render_template(
            "{{ account.name }}",
            {"account": {"name": "Acme"}},
            template_format=TEMPLATE_FORMAT_JINJA2,
            strict=True,
        )

        assert rendered == "Acme"

    def test_empty_template_is_returned_as_is(self):
        assert render_template("", {}, TEMPLATE_FORMAT_JINJA2, strict=True) == ""

    def test_non_strict_mustache_render_is_unchanged(self):
        assert (
            render_template("a{{ x }}b", {}, template_format=TEMPLATE_FORMAT_MUSTACHE)
            == "ab"
        )

    def test_strict_jinja_error_is_not_reported_as_a_size_limit(self):
        # The bounded worker used to report a missing name as "Prompt exceeds
        # N characters"; strict mode names the placeholder instead.
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "a{{ x }}b", {}, template_format=TEMPLATE_FORMAT_JINJA2, strict=True
            )

        assert not isinstance(exc.value, PromptRenderLimitError)
        assert "characters" not in str(exc.value)


def _dataset_with_row(organization, workspace, user, values):
    dataset = Dataset.objects.create(
        name=f"unresolved {uuid.uuid4().hex[:8]}",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
        user=user,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    column_ids = []
    for name, value in values.items():
        column = Column.objects.create(
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
            status=StatusType.COMPLETED.value,
        )
        if value is not None:
            Cell.objects.create(dataset=dataset, row=row, column=column, value=value)
        column_ids.append(str(column.id))
    dataset.column_order = column_ids
    dataset.save()
    output = Column.objects.create(
        name="output",
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )
    return dataset, row, output


def _populate(dataset, row, output, content, template_format, **kwargs):
    return populate_placeholders(
        [{"role": "user", "content": content}],
        dataset_id=dataset.id,
        row_id=row.id,
        col_id=output.id,
        model_name="gpt-4o-mini",
        template_format=template_format,
        **kwargs,
    )


def _text(messages):
    return "".join(part.get("text", "") for part in messages[0]["content"])


@pytest.mark.django_db
class TestPopulatePlaceholders:
    @pytest.mark.parametrize(
        "template_format,template",
        [
            ("jinja", "Summarise: {{ notes }}"),
            (None, "Summarise: {{notes}}"),
            ("mustache", "Summarise: {{{notes}}}"),
        ],
    )
    def test_braces_inside_a_cell_value_do_not_block_the_row(
        self, organization, workspace, user, template_format, template
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": BRACES_IN_VALUE}
        )

        rendered = _populate(dataset, row, output, template, template_format)

        assert _text(rendered) == "Summarise: " + BRACES_IN_VALUE

    @pytest.mark.parametrize("template_format", ["jinja", None])
    def test_column_id_text_inside_a_value_is_kept_as_written(
        self, organization, workspace, user, template_format
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "placeholder"}
        )
        value = "see {{" + str(uuid.uuid4()) + "}}"
        Cell.objects.filter(dataset=dataset, row=row).update(value=value)

        rendered = _populate(dataset, row, output, "{{notes}}", template_format)

        assert _text(rendered) == value

    def _outcome(self, dataset, row, output, content, template_format):
        """The text that is sent, or the names in the row's error.

        Mustache sends empty text for a missing value. Jinja has always refused
        such a row; its error names the value and not a size limit.
        """
        if template_format == "mustache":
            return _text(_populate(dataset, row, output, content, template_format))
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            _populate(dataset, row, output, content, template_format)
        return exc.value.placeholders

    @pytest.mark.parametrize(
        "template_format,outcome",
        [("mustache", "hello []"), ("jinja", ["gone"]), (None, ["gone"])],
    )
    def test_a_missing_column_name(
        self, organization, workspace, user, template_format, outcome
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello"}
        )

        assert (
            self._outcome(dataset, row, output, "{{notes}} [{{gone}}]", template_format)
            == outcome
        )

    @pytest.mark.parametrize(
        "template_format,outcome",
        [
            ("mustache", "hello []"),
            ("jinja", ["old column"]),
            (None, ["old column"]),
        ],
    )
    def test_a_deleted_column_referenced_by_id(
        self, organization, workspace, user, template_format, outcome
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello", "old column": "bye"}
        )
        old_id = dataset.column_order[1]
        dataset.column_order = dataset.column_order[:1]
        dataset.save()

        content = "{{notes}} [{{" + old_id + "}}]"
        assert self._outcome(dataset, row, output, content, template_format) == outcome

    @pytest.mark.parametrize(
        "template_format,outcome",
        [("mustache", "hello []"), ("jinja", ["extra"]), (None, ["extra"])],
    )
    def test_a_row_without_a_cell_for_a_used_column(
        self, organization, workspace, user, template_format, outcome
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello", "extra": None}
        )

        content = "{{notes}} [{{extra}}]"
        assert self._outcome(dataset, row, output, content, template_format) == outcome

    def test_an_empty_value_is_a_value(self, organization, workspace, user):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": ""}
        )

        rendered = _populate(dataset, row, output, "a{{notes}}b", "jinja")

        assert _text(rendered) == "ab"

    @pytest.mark.parametrize(
        "template_format,outcome",
        [("mustache", "Plan []"), ("jinja", ["plan"]), (None, ["plan"])],
    )
    @pytest.mark.parametrize("cell", ['{"name": "Acme"}', ""])
    def test_a_json_cell_missing_a_used_key(
        self, organization, workspace, user, template_format, outcome, cell
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"account": cell}
        )

        content = "Plan [{{account.plan}}]"
        assert self._outcome(dataset, row, output, content, template_format) == outcome

    @pytest.mark.parametrize("template_format", ["jinja", None])
    def test_a_key_of_a_missing_column_is_refused_by_name(
        self, organization, workspace, user, template_format
    ):
        # Jinja cannot read a key of a missing column. The row's error names the
        # column, not a size limit.
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello"}
        )

        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            _populate(dataset, row, output, "{{notes}} {{gone.plan}}", template_format)

        assert exc.value.placeholders == ["gone"]

    @pytest.mark.parametrize(
        "content", ["[{{tags[1]}}]", "[{{by_id[1]}}]", "[{{account.items[3].name}}]"]
    )
    def test_an_index_mustache_cannot_find_is_sent_as_empty_text(
        self, organization, workspace, user, content
    ):
        dataset, row, output = _dataset_with_row(
            organization,
            workspace,
            user,
            {"tags": '["a"]', "account": '{"items": [{"name": "x"}]}'},
        )
        content = content.replace("by_id", dataset.column_order[0])

        rendered = _populate(dataset, row, output, content, "mustache")

        assert _text(rendered) == "[]"

    def _images_row(self, organization, workspace, user, value):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"shots": value}
        )
        Column.objects.filter(id=dataset.column_order[0]).update(
            data_type=DataTypeChoices.IMAGES.value
        )
        return dataset, row, output

    def test_a_row_with_fewer_images_than_a_mustache_prompt_names_is_sent(
        self, organization, workspace, user
    ):
        urls = ["https://example.com/a.png", "https://example.com/b.png"]
        dataset, row, output = self._images_row(
            organization, workspace, user, json.dumps(urls)
        )
        name = dataset.column_order[0]
        content = " ".join("{{" + f"{name}[{index}]" + "}}" for index in range(3))

        with mock.patch.object(
            run_prompt_module,
            "convert_image_from_url_to_base64",
            side_effect=lambda url: f"data:{url}",
        ):
            rendered = _populate(dataset, row, output, content, "mustache")

        parts = rendered[0]["content"]
        assert [
            part["image_url"]["url"] for part in parts if part["type"] == "image_url"
        ] == [f"data:{url}" for url in urls]
        assert "[2]" not in _text(rendered)

    @pytest.mark.parametrize(
        "template_format,outcome", [("mustache", "Look []"), ("jinja", [])]
    )
    def test_a_row_without_images(
        self, organization, workspace, user, template_format, outcome
    ):
        dataset, row, output = self._images_row(organization, workspace, user, "")
        name = dataset.column_order[0] if template_format == "mustache" else "shots"

        content = "Look [{{" + name + "[0]}}]"
        assert self._outcome(dataset, row, output, content, template_format) == outcome

    def _failing_column(self, dataset, failing_name, error=None):
        real_get = Column.objects.get

        def get(*args, **kwargs):
            column = real_get(*args, **kwargs)
            if column.name == failing_name:
                raise error or RuntimeError("could not load column")
            return column

        return mock.patch.object(Column.objects, "get", side_effect=get)

    def test_a_failing_column_the_prompt_does_not_use_does_not_block_it(
        self, organization, workspace, user
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello", "broken": "x"}
        )

        with self._failing_column(dataset, "broken"):
            rendered = _populate(dataset, row, output, "{{notes}}", "jinja")

        assert _text(rendered) == "hello"

    def test_a_value_the_database_could_not_return_is_not_sent_as_empty_text(
        self, organization, workspace, user
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello", "broken": "x"}
        )

        with self._failing_column(
            dataset, "broken", OperationalError("connection details")
        ):
            with pytest.raises(PromptPreparationError) as exc:
                _populate(dataset, row, output, "{{notes}} {{broken}}", "jinja")

        assert "connection details" not in str(exc.value)

    def test_unexpected_failure_is_refused_with_a_generic_message(
        self, organization, workspace, user
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello"}
        )

        with mock.patch.object(
            run_prompt_module,
            "process_string_content",
            side_effect=RuntimeError("internal detail"),
        ):
            with pytest.raises(PromptPreparationError) as exc:
                _populate(dataset, row, output, "{{notes}}", "jinja")

        assert "internal detail" not in str(exc.value)

    def test_non_strict_keeps_best_effort_rendering(
        self, organization, workspace, user
    ):
        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": "hello"}
        )

        rendered = _populate(
            dataset, row, output, "{{notes}}{{gone}}", "mustache", strict=False
        )

        assert _text(rendered) == "hello"

    def test_strict_with_escape_mustache_false_refuses_missing_and_keeps_present_unescaped(
        self, organization, workspace, user
    ):
        raw_value = '{"a": "1 < 2 & 3"}'
        with pytest.raises(UnresolvedPromptPlaceholdersError) as exc:
            render_template(
                "Value: {{notes}} {{missing}}",
                {"notes": raw_value},
                template_format=TEMPLATE_FORMAT_MUSTACHE,
                strict=True,
                escape_mustache=False,
            )
        assert exc.value.placeholders == ["missing"]

        assert (
            render_template(
                "Value: {{notes}}",
                {"notes": raw_value},
                template_format=TEMPLATE_FORMAT_MUSTACHE,
                strict=True,
                escape_mustache=False,
            )
            == f"Value: {raw_value}"
        )

        dataset, row, output = _dataset_with_row(
            organization, workspace, user, {"notes": raw_value}
        )
        rendered = populate_placeholders(
            [{"role": "user", "content": "{{notes}}{{missing}}"}],
            dataset.id,
            row.id,
            output.id,
            "gpt-4o",
            template_format=TEMPLATE_FORMAT_MUSTACHE,
            strict=True,
            escape_mustache=False,
        )
        assert _text(rendered) == raw_value
