"""Dataset Run Prompt keeps template syntax inside row values as literal text.

A cell value is data. Whatever it holds ({{ 7*7 }}, a reference to another
column, a loop) must reach the model exactly as written, whether the column
name has a space or not, in the default format and in Jinja.
"""

import uuid

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.run_prompt import populate_placeholders

pytestmark = pytest.mark.django_db

EXPRESSION = "{{ 7*7 }}"
COLUMN_REFERENCE = "{{ other_col }}"
NESTED_LOOP = (
    "{% for i in range(100000) %}{% for j in range(100000) %}{% endfor %}{% endfor %}"
)
JSON_OBJECT_WITH_TEMPLATE = '{"a": "{{ other_col }}", "b": "{{ 7*7 }}"}'


def _dataset_with_row(organization, workspace, user, values):
    dataset = Dataset.objects.create(
        name=f"literal rows {uuid.uuid4().hex[:8]}",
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


def _rendered_text(messages):
    content = messages[0]["content"]
    return "".join(part.get("text", "") for part in content)


@pytest.mark.parametrize("template_format", [None, "jinja"])
@pytest.mark.parametrize("column_name", ["User Input", "user_input"])
@pytest.mark.parametrize(
    "cell_value",
    [EXPRESSION, COLUMN_REFERENCE, NESTED_LOOP, JSON_OBJECT_WITH_TEMPLATE],
)
def test_row_value_with_template_syntax_renders_literally(
    organization, workspace, user, template_format, column_name, cell_value
):
    dataset, row, output = _dataset_with_row(
        organization,
        workspace,
        user,
        {column_name: cell_value, "other_col": "SECRET-OTHER-COLUMN"},
    )
    messages = [{"role": "user", "content": f"Q: {{{{{column_name}}}}} :end"}]

    rendered = populate_placeholders(
        messages,
        dataset_id=dataset.id,
        row_id=row.id,
        col_id=output.id,
        model_name="gpt-4o-mini",
        template_format=template_format,
    )

    assert _rendered_text(rendered) == f"Q: {cell_value} :end"


@pytest.mark.parametrize("template_format", [None, "jinja"])
def test_row_value_referencing_column_by_id_does_not_pull_that_column(
    organization, workspace, user, template_format
):
    dataset, row, output = _dataset_with_row(
        organization,
        workspace,
        user,
        {"other_col": "SECRET-OTHER-COLUMN", "User Input": "placeholder"},
    )
    other_id = dataset.column_order[0]
    payload = "{{" + other_id + "}} " + EXPRESSION
    Cell.objects.filter(dataset=dataset, row=row, column__name="User Input").update(
        value=payload
    )
    messages = [{"role": "user", "content": "{{User Input}}"}]

    rendered = populate_placeholders(
        messages,
        dataset_id=dataset.id,
        row_id=row.id,
        col_id=output.id,
        model_name="gpt-4o-mini",
        template_format=template_format,
    )

    # The {{<uuid>}} text itself is removed by the post-render UUID cleanup;
    # what matters here is that the other column's value is never pulled in.
    text = _rendered_text(rendered)
    assert "SECRET-OTHER-COLUMN" not in text
    assert EXPRESSION in text


@pytest.mark.parametrize("items", ['["a", "b"]', "['a', 'b']", '["a", "b",]'])
def test_list_cell_still_iterates_in_jinja(organization, workspace, user, items):
    dataset, row, output = _dataset_with_row(
        organization, workspace, user, {"items": items}
    )
    messages = [
        {"role": "user", "content": "{% for x in items %}<{{ x }}>{% endfor %}"}
    ]

    rendered = populate_placeholders(
        messages,
        dataset_id=dataset.id,
        row_id=row.id,
        col_id=output.id,
        model_name="gpt-4o-mini",
        template_format="jinja",
    )

    assert _rendered_text(rendered) == "<a><b>"
