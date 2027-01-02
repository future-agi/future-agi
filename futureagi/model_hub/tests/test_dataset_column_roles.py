"""A data column's role is stored, returned by the table read and cleared."""

import pytest

from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Column, Dataset

pytestmark = pytest.mark.django_db


@pytest.fixture
def dataset(workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Support tickets",
        organization=workspace.organization,
        workspace=workspace,
        user=user,
    )
    question = _column(dataset, "question")
    generated = _column(dataset, "answer", SourceChoices.RUN_PROMPT.value)
    dataset.column_order = [str(question.id), str(generated.id)]
    # As v1.68.0 stored a column: no role key.
    dataset.column_config = {
        str(question.id): {"is_visible": False, "is_frozen": "left"},
        str(generated.id): {"is_visible": True, "is_frozen": None},
    }
    dataset.save()
    return dataset


def _column(dataset, name, source=SourceChoices.OTHERS.value):
    return Column.no_workspace_objects.create(
        dataset=dataset, name=name, data_type="text", source=source
    )


def _behavior(client, dataset, column_config):
    return client.put(
        f"/model-hub/develops/{dataset.id}/edit_dataset_behavior/",
        {"column_config": column_config},
        format="json",
    )


def _columns(client, dataset, **params):
    response = client.get(
        f"/model-hub/develops/{dataset.id}/get-dataset-table/", params
    )
    assert response.status_code == 200, response.data
    return {c["name"]: c for c in response.data["result"]["column_config"]}


def _stored(dataset, column):
    dataset.refresh_from_db()
    return dataset.column_config[str(column.id)]


def test_a_role_is_stored_and_returned_and_keeps_the_other_settings(
    auth_client, dataset
):
    question = dataset.column_set.get(name="question")
    assert _columns(auth_client, dataset)["question"]["role"] is None

    response = _behavior(auth_client, dataset, {str(question.id): {"role": "expected"}})

    assert response.status_code == 200, response.data
    assert _stored(dataset, question) == {
        "is_visible": False,
        "is_frozen": "left",
        "role": "expected",
    }
    for params in ({}, {"column_config_only": "true"}):
        column = _columns(auth_client, dataset, **params)["question"]
        assert (column["role"], column["is_visible"], column["is_frozen"]) == (
            "expected",
            False,
            "left",
        )


# The exact read opens its own snapshot transaction, as in production.
@pytest.mark.django_db(transaction=True)
def test_an_exact_read_returns_the_role(auth_client, dataset):
    question = dataset.column_set.get(name="question")
    _behavior(auth_client, dataset, {str(question.id): {"role": "input"}})

    columns = _columns(auth_client, dataset, exact_snapshot="true")

    assert columns["question"]["role"] == "input"


def test_a_visibility_change_keeps_the_role(auth_client, dataset):
    question = dataset.column_set.get(name="question")
    _behavior(auth_client, dataset, {str(question.id): {"role": "input"}})

    # What the grid's column picker sends: every column, never a role.
    response = _behavior(
        auth_client,
        dataset,
        {str(question.id): {"is_visible": True, "is_frozen": None}},
    )

    assert response.status_code == 200, response.data
    assert _stored(dataset, question)["role"] == "input"


@pytest.mark.parametrize("cleared", ["none", None])
def test_a_role_is_cleared(auth_client, dataset, cleared):
    question = dataset.column_set.get(name="question")
    _behavior(auth_client, dataset, {str(question.id): {"role": "metadata"}})

    response = _behavior(auth_client, dataset, {str(question.id): {"role": cleared}})

    assert response.status_code == 200, response.data
    assert "role" not in _stored(dataset, question)
    assert _columns(auth_client, dataset)["question"]["role"] is None


@pytest.mark.parametrize(
    ("name", "config", "message"),
    [
        ("question", {"role": "owner"}, "A column role is one of"),
        ("question", {"role": ["input"]}, "A column role is one of"),
        ("question", "input", "must be an object"),
        ("answer", {"role": "input"}, "Only data columns have a role"),
    ],
)
def test_a_role_that_cannot_be_stored_is_refused(
    auth_client, dataset, name, config, message
):
    before = dataset.column_config
    column = dataset.column_set.get(name=name)

    response = _behavior(auth_client, dataset, {str(column.id): config})

    assert response.status_code == 400
    assert message in response.data["result"]
    dataset.refresh_from_db()
    assert dataset.column_config == before


@pytest.mark.parametrize(
    ("body", "role"),
    [
        ({"role": "expected"}, "expected"),
        ({"role": "none"}, None),
        ({"role": None}, None),
        ({}, None),
        # A generated column keeps no role.
        ({"role": "input", "source": "run_prompt"}, None),
    ],
)
def test_a_new_static_column_keeps_its_role(auth_client, dataset, body, role):
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_static_column/",
        {"new_column_name": "expected_reply", "column_type": "text", **body},
        format="json",
    )

    assert response.status_code == 200, response.data
    column = dataset.column_set.get(name="expected_reply")
    assert _stored(dataset, column).get("role") == role
    assert _columns(auth_client, dataset)["expected_reply"]["role"] == role


def test_an_unknown_column_type_is_answered_with_the_known_ones(auth_client, dataset):
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_static_column/",
        {"new_column_name": "reply", "column_type": "string"},
        format="json",
    )
    assert response.status_code == 400
    assert "Use one of: text, boolean, integer, float" in str(response.data)


def test_the_column_tool_names_every_type():
    from ai_tools.generated import register_generated_tools
    from ai_tools.registry import registry
    from model_hub.models.choices import DataTypeChoices

    register_generated_tools()
    column_type = registry.get("create_dataset_column").input_schema["properties"][
        "column_type"
    ]
    # The app fills columns of the other two kinds itself.
    assert set(column_type["enum"]) == {kind.value for kind in DataTypeChoices} - {
        "persona",
        "others",
    }


def test_a_new_static_column_refuses_an_unknown_role(auth_client, dataset):
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_static_column/",
        {"new_column_name": "reply", "column_type": "text", "role": "owner"},
        format="json",
    )

    assert response.status_code == 400
    assert not dataset.column_set.filter(name="reply").exists()


def test_a_copy_keeps_the_roles(auth_client, dataset):
    question = dataset.column_set.get(name="question")
    _behavior(auth_client, dataset, {str(question.id): {"role": "input"}})

    response = auth_client.post(
        f"/model-hub/develops/clone-dataset/{dataset.id}/",
        {"new_dataset_name": "Support tickets copy"},
        format="json",
    )

    assert response.status_code == 200, response.data
    copy = Dataset.no_workspace_objects.get(name="Support tickets copy")
    assert _columns(auth_client, copy)["question"]["role"] == "input"


def test_adding_a_column_goes_through_the_row_history():
    """Its decorator had slipped onto a helper, and the history could say "System"."""
    from model_hub.views.develop_dataset import AddStaticColumnView

    layers, view = [], AddStaticColumnView.post
    while view is not None:
        layers.append(view.__code__.co_filename)
        view = getattr(view, "__wrapped__", None)
    assert any(layer.endswith("row_activity_writes.py") for layer in layers)
