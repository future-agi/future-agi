"""The dataset tools as an agent calls them: through the MCP tool route."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
from mcp_server.generated_registry import registry
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.openai_tools import Tools
from model_hub.models.run_prompt import RunPrompter
from model_hub.utils.agent_dataset_cells import agent_cell

pytestmark = pytest.mark.django_db

SECRET = "sk-live-plain-text-secret"
NO_COLUMN = "7c0e4f0a-3f0e-4d55-9b1e-5a3f6f1b2c3d"
START_PROMPT = "model_hub.tasks.run_prompt.process_prompts_single.apply_async"
MESSAGES = [{"role": "user", "content": "Answer: {{question}}"}]


@pytest.fixture(autouse=True)
def _no_plan_limits():
    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    ):
        yield


@pytest.fixture
def call(auth_client):
    def _call(tool, **params):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": tool, "params": params},
            format="json",
        )
        data = response.data
        if response.status_code == 200:
            assert data["result"]["is_error"] is False
            return SimpleNamespace(status=200, data=data["result"]["data"], error="")
        return SimpleNamespace(
            status=response.status_code, data=None, error=str(data["message"])
        )

    return _call


def _column(dataset, name, data_type=DataTypeChoices.TEXT, **fields):
    return Column.objects.create(
        dataset=dataset,
        name=name,
        data_type=data_type.value,
        **{"source": SourceChoices.OTHERS.value, **fields},
    )


@pytest.fixture
def world(user, workspace):
    """Three rows with a question, a score and a pass/fail verdict."""
    dataset = Dataset.objects.create(
        name="Refunds",
        user=user,
        organization=workspace.organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    question = _column(dataset, "question")
    score = _column(dataset, "score", DataTypeChoices.FLOAT)
    verdict = _column(
        dataset,
        "correct",
        DataTypeChoices.BOOLEAN,
        source=SourceChoices.EVALUATION.value,
        source_id=str(uuid.uuid4()),
    )
    rows = []
    for order, values in enumerate(
        [
            ("Where is my refund?", "2", "Passed"),
            ("Cancel my order", "10", "Failed"),
            ("Refund to a new card", "7", "Failed"),
        ]
    ):
        row = Row.objects.create(dataset=dataset, order=order)
        rows.append(str(row.id))
        for column, value in zip((question, score, verdict), values, strict=True):
            Cell.objects.create(
                dataset=dataset,
                column=column,
                row=row,
                value=value,
                status=CellStatus.PASS.value,
            )
    return SimpleNamespace(
        dataset=dataset,
        id=str(dataset.id),
        question=question,
        score=score,
        verdict=verdict,
        rows=rows,
    )


# --- get_dataset: saved requests -------------------------------------------------


@pytest.mark.parametrize(
    ("source", "metadata", "shown"),
    [
        (
            SourceChoices.API_CALL,
            {
                "url": f"https://api.example.com/v1/{SECRET}?key={SECRET}",
                "method": "POST",
                "output_type": "string",
                "headers": {
                    "Authorization": {"type": "PlainText", "value": f"Bearer {SECRET}"}
                },
                "params": {"key": {"type": "PlainText", "value": SECRET}},
                "body": {"token": SECRET},
                "concurrency": 5,
            },
            {"method": "POST", "host": "api.example.com"},
        ),
        # The same request as an older version of the view saved it.
        (
            SourceChoices.API_CALL,
            {"api_config": {"headers": {"X-Key": SECRET}}, "concurrency": 5},
            {"concurrency": 5},
        ),
        (
            SourceChoices.CONDITIONAL,
            {"config": [{"branch_node_config": {"headers": {"X-Key": SECRET}}}]},
            {},
        ),
        (
            SourceChoices.VECTOR_DB,
            {
                "sub_type": "pinecone",
                "index_name": "docs",
                "embedding_config": {"api_key": SECRET},
                "url": f"https://user:{SECRET}@db.example.com",
            },
            {"index_name": "docs", "host": "db.example.com"},
        ),
        (SourceChoices.PYTHON_CODE, {"code": f"key = '{SECRET}'"}, {}),
    ],
)
@pytest.mark.parametrize("columns_only", [True, False])
def test_an_agent_never_reads_what_a_column_sends(
    call, auth_client, world, source, metadata, shown, columns_only
):
    column = _column(world.dataset, "lookup", source=source.value, metadata=metadata)

    answer = call("get_dataset", dataset_id=world.id, column_config_only=columns_only)

    assert SECRET not in json.dumps(answer.data, default=str)
    [read] = [c for c in answer.data["column_config"] if c["id"] == str(column.id)]
    assert read["metadata"].items() >= shown.items()
    # The web app still fills its edit form from the saved request.
    if source == SourceChoices.API_CALL:
        page = auth_client.get(f"/model-hub/develops/{world.id}/get-dataset-table/")
        assert SECRET in json.dumps(page.json())


# --- get_dataset: filters, sort, search -----------------------------------------


def _rows(answer):
    assert answer.status == 200, answer.error
    return [row["row_id"] for row in answer.data["table"]]


def _filter(column, filter_type, operator, *value):
    config = {"filter_type": filter_type, "filter_op": operator}
    if value:
        config["filter_value"] = value[0]
    return json.dumps([{"column_id": str(column), "filter_config": config}])


@pytest.mark.parametrize("by", ["id", "name"])
def test_filters_and_sort_take_a_column_id_or_its_name(call, world, by):
    question, score = getattr(world.question, by), getattr(world.score, by)
    first, second, third = world.rows

    def read(**query):
        return _rows(call("get_dataset", dataset_id=world.id, **query))

    assert read(filters=_filter(question, "text", "contains", "refund")) == [
        first,
        third,
    ]
    assert read(filters=_filter(score, "number", "between", [5, 8])) == [third]
    assert read(sort=json.dumps([{"column_id": str(score), "type": "descending"}])) == [
        second,
        third,
        first,
    ]


def test_the_failed_rows_filter_and_the_search(call, world):
    failed = _filter("system:row_failed", "boolean", "equals", True)

    assert (
        _rows(call("get_dataset", dataset_id=world.id, filters=failed))
        == (world.rows[1:])
    )
    found = call("get_dataset", dataset_id=world.id, search='{"key":"CANCEL"}')
    assert _rows(found) == [world.rows[1]]


@pytest.mark.parametrize(
    "query",
    [
        {"filters": _filter("qestion", "text", "contains", "refund")},
        {"sort": '[{"column_id":"qestion","type":"descending"}]'},
        {"sort": json.dumps([{"column_id": NO_COLUMN, "type": "ascending"}])},
        {"sort": '[{"column_id":"system:order2","type":"descending"}]'},
    ],
)
def test_an_unknown_column_is_refused_with_the_columns(call, world, query):
    answer = call("get_dataset", dataset_id=world.id, **query)

    assert answer.status == 400
    assert f"question ({world.question.id})" in answer.error


def test_a_sort_by_two_columns_is_refused(call, world):
    """Only the last one would count."""
    both = json.dumps([{"column_id": "question"}, {"column_id": "score"}])

    answer = call("get_dataset", dataset_id=world.id, sort=both)

    assert answer.status == 400
    assert "one column" in answer.error


def test_a_prompt_that_cost_nothing_says_so(call, world):
    prompt = RunPrompter.objects.create(
        name="answer",
        model="gpt-4o-mini",
        dataset=world.dataset,
        organization=world.dataset.organization,
        workspace=world.dataset.workspace,
        status=StatusType.COMPLETED.value,
    )
    column = _column(
        world.dataset,
        "answer",
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompt.id),
    )
    Cell.objects.create(
        dataset=world.dataset,
        column=column,
        row_id=world.rows[0],
        value="Yes",
        status=CellStatus.PASS.value,
    )

    answer = call("get_dataset", dataset_id=world.id, column_config_only=True)

    columns = {c["name"]: c["metadata"] for c in answer.data["column_config"]}
    assert columns["answer"] == {"average_cost": 0, "average_tokens": 0}
    assert columns["question"] == {}


def test_a_search_without_text_is_refused(call, world):
    answer = call("get_dataset", dataset_id=world.id, search='{"query":"refund"}')

    assert answer.status == 400
    assert '{"key":"refund"}' in answer.error


def test_the_web_app_keeps_its_sort_and_cells(auth_client, world):
    page = auth_client.get(
        f"/model-hub/develops/{world.id}/get-dataset-table/",
        {"sort": '[{"column_id":"gone","type":"descending"}]'},
    )

    assert page.status_code == 200
    [first, *_] = page.json()["result"]["table"]
    assert set(first[str(world.question.id)]) == {
        "cell_id",
        "cell_value",
        "metadata",
        "status",
        "value_infos",
        "feedback_info",
    }


def test_an_agent_reads_a_cell_without_empty_fields_or_copies(call, world):
    Cell.objects.filter(column=world.verdict, row_id=world.rows[1]).update(
        value_infos=json.dumps(
            {
                "data": {"output": "the whole input again"},
                "reason": "It names no refund.",
                "runtime": 12,
                "metadata": {"usage": {"total_tokens": 9}},
            }
        )
    )

    answer = call("get_dataset", dataset_id=world.id)

    [_, row, _] = answer.data["table"]
    assert row[str(world.question.id)] == {
        "cell_value": "Cancel my order",
        "status": "pass",
    }
    assert row[str(world.verdict.id)] == {
        "cell_value": "Failed",
        "status": "pass",
        "metadata": {"token_count": 9},
        "value_infos": {
            "reason": "It names no refund.",
            "metadata": {"usage": {"total_tokens": 9}},
        },
    }


def test_an_agent_with_an_api_key_also_gets_the_failed_counts(world, user, workspace):
    """Released SDKs read the table with a key too, and break on added fields."""
    key = OrgApiKey.objects.create(
        organization=workspace.organization, workspace=workspace, user=user, name="k"
    )
    tool = registry.get("get_dataset")

    answer = DjangoAPIExecutor().execute_sync(
        tool,
        {"dataset_id": world.id},
        MCPRequestContext(
            user=user,
            organization=workspace.organization,
            workspace=workspace,
            api_key=key,
        ),
    )

    assert answer["metadata"]["counts"]["failed_rows"] == 2


def test_an_errored_empty_cell_keeps_its_status_and_reason():
    cell = {
        "cell_id": "1",
        "cell_value": None,
        "metadata": {"response_time_ms": None},
        "status": "error",
        "value_infos": {"reason": "Rate limit", "data": None},
        "feedback_info": {},
    }

    assert agent_cell(cell) == {
        "cell_value": None,
        "status": "error",
        "value_infos": {"reason": "Rate limit"},
    }


# --- list_datasets ----------------------------------------------------------------


@pytest.fixture
def three_datasets(user, workspace):
    for name in ("beta", "alpha", "gamma"):
        Dataset.objects.create(
            name=name,
            user=user,
            organization=workspace.organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )


def test_the_dataset_list_sorts_as_asked(call, three_datasets):
    def names(sort):
        answer = call("list_datasets", sort=sort)
        assert answer.status == 200, answer.error
        return [item["name"] for item in answer.data["datasets"]]

    ascending = '[{"column_id":"name","type":"ascending"}]'
    assert names(ascending) == ["alpha", "beta", "gamma"]
    assert names('[{"column_id":"name","type":"descending"}]') == [
        "gamma",
        "beta",
        "alpha",
    ]
    # Every item counts, not only the last: all three have no rows.
    assert names('[{"column_id":"number_of_datapoints"},{"column_id":"name"}]') == [
        "alpha",
        "beta",
        "gamma",
    ]


@pytest.mark.parametrize(
    "sort",
    [
        "-created_at",
        '[{"column_id":"rows","type":"descending"}]',
        '[{"column_id":"name","type":"desc"}]',
        '["name"]',
        '{"column_id":"name"}',
        "7",
    ],
)
def test_a_wrong_dataset_sort_is_refused_with_the_right_form(
    call, three_datasets, sort
):
    answer = call("list_datasets", sort=sort)

    assert answer.status == 400
    assert '[{"column_id":"updated_at","type":"descending"}]' in answer.error


def test_the_web_app_keeps_its_order_for_an_unknown_sort_column(
    auth_client, three_datasets
):
    sort = '[{"column_id":"rows","type":"descending"}]'
    page = auth_client.get("/model-hub/develops/get-datasets/", {"sort": sort})
    assert page.status_code == 200
    assert len(page.json()["result"]["datasets"]) == 3


# --- create_dataset_column, add_dataset_rows -------------------------------------


def test_a_new_column_answers_with_its_id(call, world):
    answer = call(
        "create_dataset_column",
        dataset_id=world.id,
        new_column_name="expected",
        column_type="text",
        role="expected",
    )

    column = Column.objects.get(dataset=world.dataset, name="expected")
    assert str(column.id) in answer.data


def test_an_agent_cannot_add_a_column_that_nothing_fills(call, world):
    """Its cells could not be edited, and no prompt or evaluation is behind it."""
    answer = call(
        "create_dataset_column",
        dataset_id=world.id,
        new_column_name="answer",
        column_type="text",
        source="run_prompt",
    )

    assert answer.status == 400
    assert "source" in answer.error
    assert not Column.objects.filter(dataset=world.dataset, name="answer").exists()


def test_an_object_in_a_text_column_is_stored_as_json(call, world):
    answer = call(
        "add_dataset_rows",
        dataset_id=world.id,
        rows=[
            {"cells": [{"column_name": "question", "value": {"text": "é", "ok": None}}]}
        ],
    )

    assert answer.data == "Successfully added 1 row(s)"
    cell = Cell.objects.get(column=world.question, row__order=3)
    assert json.loads(cell.value) == {"text": "é", "ok": None}


def test_a_repeated_call_says_that_nothing_was_added(call, world):
    row = {
        "id": str(uuid.uuid4()),
        "cells": [{"column_name": "question", "value": "Hi"}],
    }
    new = {"cells": [{"column_name": "question", "value": "Hello"}]}

    call("add_dataset_rows", dataset_id=world.id, rows=[row])
    again = call("add_dataset_rows", dataset_id=world.id, rows=[row])
    mixed = call("add_dataset_rows", dataset_id=world.id, rows=[row, new])

    assert again.data["message"].startswith("No row was added")
    assert mixed.data == "Successfully added 1 row(s)"
    assert Row.objects.filter(dataset=world.dataset).count() == 5


def test_a_file_that_was_not_stored_is_reported(call, world):
    _column(world.dataset, "photo", DataTypeChoices.IMAGE)
    row = {
        "cells": [
            {"column_name": "question", "value": "What is this?"},
            {"column_name": "photo", "value": "https://example.com/missing.png"},
        ]
    }

    with patch(
        "model_hub.views.develop_dataset.upload_image_to_s3",
        side_effect=ValueError("404"),
    ):
        answer = call("add_dataset_rows", dataset_id=world.id, rows=[row, row])

    assert answer.data.startswith("Successfully added 2 row(s)")
    assert "photo (2)" in answer.data


# --- configure_dataset_evaluation ------------------------------------------------


@pytest.fixture
def template(workspace):
    return EvalTemplate.objects.create(
        name=f"judge-{uuid.uuid4().hex[:8]}",
        organization=workspace.organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        visible_ui=True,
        config={"required_keys": ["text"], "output": "Pass/Fail", "config": {}},
    )


def _attach(call, world, template, mapping, **extra):
    return call(
        "configure_dataset_evaluation",
        dataset_id=world.id,
        name="judge",
        template_id=str(template.id),
        config={"mapping": mapping},
        **extra,
    )


def _saved_mapping():
    return UserEvalMetric.objects.get(name="judge").config["mapping"]


@pytest.mark.parametrize("path", ["", ".customer.name", "[0]"])
@pytest.mark.parametrize("by", ["id", "name"])
def test_a_mapping_is_saved_by_column_id(call, world, template, by, path):
    written = f"{getattr(world.question, by)}{path}"

    answer = _attach(call, world, template, {"text": written})

    assert answer.status == 200, answer.error
    assert _saved_mapping() == {"text": f"{world.question.id}{path}"}
    metric = UserEvalMetric.objects.get(name="judge")
    assert str(metric.id) in answer.data


def test_a_column_called_output_is_a_column(call, world, template):
    output = _column(world.dataset, "output")

    assert _attach(call, world, template, {"text": "output"}).status == 200
    assert _saved_mapping() == {"text": str(output.id)}


def test_an_id_in_capitals_is_saved_as_the_runner_reads_it(call, world, template):
    """The runner looks the ID up as text: in capitals it found no value."""
    written = f"{str(world.question.id).upper()}.a.B"

    assert _attach(call, world, template, {"text": written}).status == 200
    assert _saved_mapping() == {"text": f"{world.question.id}.a.B"}


@pytest.mark.parametrize("value", [5, True, {"column": "question"}, ["question", 5]])
def test_a_mapping_to_something_else_than_text_is_refused(call, world, template, value):
    answer = _attach(call, world, template, {"text": value})

    assert answer.status == 400
    assert f"question ({world.question.id})" in answer.error


@pytest.mark.parametrize("path", ["::name", "[0].name", "x"])
def test_an_id_with_a_path_that_the_runner_cannot_read_is_refused(
    call, world, template, path
):
    answer = _attach(call, world, template, {"text": f"{world.question.id}{path}"})

    assert answer.status == 400
    assert not UserEvalMetric.objects.filter(name="judge").exists()


@pytest.mark.parametrize("value", ["qestion", "Question", "output", NO_COLUMN])
def test_a_mapping_to_no_column_is_refused_with_the_columns(
    call, world, template, value
):
    answer = _attach(call, world, template, {"text": value})

    assert answer.status == 400
    assert f"question ({world.question.id})" in answer.error
    assert not UserEvalMetric.objects.filter(name="judge").exists()


@pytest.mark.parametrize("config", [{"text": "question"}, {"mapping": None}])
def test_a_custom_evaluation_without_a_mapping_is_refused(
    call, world, template, config
):
    template.config = {**template.config, "custom_eval": True}
    template.save()

    answer = call(
        "configure_dataset_evaluation",
        dataset_id=world.id,
        name="judge",
        template_id=str(template.id),
        config=config,
    )

    assert answer.status == 400
    assert "mapping keys: text" in answer.error
    assert not UserEvalMetric.objects.filter(name="judge").exists()


def test_a_mapping_takes_a_knowledge_base_of_the_workspace_only(
    call, world, template, workspace, user
):
    own = KnowledgeBaseFile.objects.create(
        name="Docs", organization=workspace.organization, workspace=workspace
    )
    elsewhere = Workspace.no_workspace_objects.create(
        name="Other client",
        organization=workspace.organization,
        is_active=True,
        created_by=user,
    )
    foreign = KnowledgeBaseFile.no_workspace_objects.create(
        name="Secret docs", organization=workspace.organization, workspace=elsewhere
    )

    assert _attach(call, world, template, {"text": str(foreign.id)}).status == 400
    assert _attach(call, world, template, {"text": str(own.id)}).status == 200
    assert _saved_mapping() == {"text": str(own.id)}


def test_a_column_of_an_experiment_is_no_column_of_the_dataset(call, world, template):
    """get_dataset does not show it, and its answers are not the dataset's."""
    hidden = _column(world.dataset, "variant", source=SourceChoices.EXPERIMENT.value)

    for written in ("variant", str(hidden.id)):
        answer = _attach(call, world, template, {"text": written})
        assert answer.status == 400
        assert "variant (" not in answer.error


@pytest.mark.parametrize(
    ("output", "values", "average"),
    [
        ("Pass/Fail", ["Passed", "Failed", "Failed"], 33.33),
        ("score", ["0.5", "1", "0"], 50.0),
        ("choices", ["bad", "bad", "bad"], 100.0),
    ],
)
def test_average_score_means_what_the_guide_says(
    call, world, template, output, values, average
):
    template.config = {**template.config, "output": output}
    template.save()
    assert _attach(call, world, template, {"text": "question"}).status == 200
    metric = UserEvalMetric.objects.get(name="judge")
    Column.objects.filter(id=world.verdict.id).update(source_id=str(metric.id))
    for row, value in zip(world.rows, values, strict=True):
        Cell.objects.filter(row_id=row, column=world.verdict).update(value=value)

    answer = call("get_dataset", dataset_id=world.id, column_config_only=True)

    [read] = [c for c in answer.data["column_config"] if c["name"] == "correct"]
    assert read["average_score"] == average


def test_a_name_that_two_columns_have_is_refused(call, world, template):
    twin = _column(world.dataset, "question")

    answer = _attach(call, world, template, {"text": "question"})

    assert answer.status == 400
    assert str(twin.id) in answer.error
    assert str(world.question.id) in answer.error


def test_other_callers_get_the_id_too_and_no_new_refusal(auth_client, world, template):
    template.config = {**template.config, "required_keys": ["text", "extra"]}
    template.save()

    response = auth_client.post(
        f"/model-hub/develops/{world.id}/add_user_eval/",
        {
            "name": "judge",
            "template_id": str(template.id),
            "config": {"mapping": {"text": "question", "extra": "gone"}},
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    assert response.data["result"] == "success"
    assert _saved_mapping() == {"text": str(world.question.id), "extra": "gone"}


def test_an_experiment_gets_the_ids_of_its_own_copy(call, world, template, user):
    snapshot = Dataset.objects.create(
        name="Refunds copy",
        user=user,
        organization=world.dataset.organization,
        workspace=world.dataset.workspace,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    copied = _column(snapshot, "question", source_id=str(world.question.id))
    template.config = {**template.config, "required_keys": ["a", "b", "c"]}
    template.save()
    experiment = ExperimentsTable.objects.create(
        name="exp",
        dataset=world.dataset,
        snapshot_dataset=snapshot,
        user=user,
        status=StatusType.COMPLETED.value,
    )

    answer = _attach(
        call,
        world,
        template,
        {"a": str(world.question.id), "b": "question", "c": "output"},
        experiment_id=str(experiment.id),
    )

    assert answer.status == 200, answer.error
    assert _saved_mapping() == {
        "a": str(copied.id),
        "b": str(copied.id),
        "c": "output",
    }


def test_a_jury_can_still_be_added_to_an_experiment(auth_client, world, template):
    """Its mapping is checked on the experiment's copy, where it is saved."""
    snapshot = Dataset.objects.create(
        name="Refunds copy",
        organization=world.dataset.organization,
        workspace=world.dataset.workspace,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    steps = _column(world.dataset, "steps")
    copied = _column(snapshot, "steps", source_id=str(steps.id))
    experiment = ExperimentsTable.objects.create(
        name="exp",
        dataset=world.dataset,
        snapshot_dataset=snapshot,
        status=StatusType.COMPLETED.value,
    )
    template.template_type = "composite"
    template.config = {"jury": {"seats": [{"id": "a", "level": "step"}]}}
    template.save()

    response = auth_client.post(
        f"/model-hub/develops/{world.id}/add_user_eval/",
        {
            "name": "judge",
            "template_id": str(template.id),
            "config": {"mapping": {"steps": str(steps.id)}},
            "experiment_id": str(experiment.id),
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    assert _saved_mapping() == {"steps": str(copied.id)}


# --- add_dataset_prompt, update_dataset_prompt -----------------------------------


@pytest.fixture(autouse=True)
def start():
    with patch(START_PROMPT) as started:
        yield started


def _add_prompt(call, world, **config):
    return call("add_dataset_prompt", dataset_id=world.id, name="answer", config=config)


def test_settings_beside_the_model_are_used(call, world):
    answer = _add_prompt(
        call,
        world,
        model="gpt-4o-mini",
        messages=MESSAGES,
        temperature=0,
        max_tokens=200,
        top_p=0.5,
        run_prompt_config={"top_p": 0.9, "max_tokens": None},
        output_format=None,
    )

    assert answer.status == 200, answer.error
    prompt = RunPrompter.objects.get(id=answer.data["run_prompt_id"])
    assert (prompt.temperature, prompt.max_tokens, prompt.top_p) == (0, 200, 0.9)
    # The run reads max_tokens from here.
    assert prompt.run_prompt_config == {
        "temperature": 0,
        "max_tokens": 200,
        "top_p": 0.9,
    }
    assert prompt.output_format == "string"


def test_a_released_sdk_keeps_the_model_defaults(auth_client, world):
    """It sends max_tokens=500 and penalties of 1 for every prompt."""
    response = auth_client.post(
        "/model-hub/develops/add_run_prompt_column/",
        {
            "dataset_id": world.id,
            "name": "answer",
            "config": {
                "model": "gpt-4o-mini",
                "messages": MESSAGES,
                "max_tokens": 500,
                "presence_penalty": 1,
            },
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    prompt = RunPrompter.objects.get(name="answer")
    assert (prompt.max_tokens, prompt.presence_penalty) == (None, None)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"messages": MESSAGES},
        {"model": " ", "messages": MESSAGES},
        {"model": "gpt-4o-mini"},
    ],
)
def test_an_agent_cannot_add_a_prompt_that_cannot_run(
    call, auth_client, world, start, config
):
    assert _add_prompt(call, world, **config).status == 400
    assert not RunPrompter.objects.exists()
    start.assert_not_called()

    # Other callers may add the column first and fill it in with an edit.
    response = auth_client.post(
        "/model-hub/develops/add_run_prompt_column/",
        {"dataset_id": world.id, "name": "answer", "config": config},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert RunPrompter.objects.filter(name="answer").exists()


@pytest.fixture
def prompt(call, world):
    answer = _add_prompt(
        call,
        world,
        model="gpt-4o-mini",
        messages=MESSAGES,
        run_prompt_config={"temperature": 0.7, "seed": 5},
    )
    prompt = RunPrompter.objects.get(id=answer.data["run_prompt_id"])
    prompt.tools.add(
        Tools.objects.create(
            name="lookup",
            description="Look an order up",
            config={},
            organization=world.dataset.organization,
            workspace=world.dataset.workspace,
        )
    )
    return SimpleNamespace(saved=prompt, column_id=answer.data["column_id"])


@pytest.mark.parametrize(
    ("sent", "kept"), [({}, 1), ({"tools": None}, 1), ({"tools": []}, 0)]
)
def test_only_an_empty_list_removes_the_tools(call, world, prompt, sent, kept):
    answer = call(
        "update_dataset_prompt",
        dataset_id=world.id,
        column_id=prompt.column_id,
        config={"temperature": 0, **sent},
        scope="all",
    )

    assert answer.status == 200, answer.error
    assert RunPrompter.objects.get(id=prompt.saved.id).tools.count() == kept


def test_an_update_keeps_what_it_leaves_out(call, world, prompt):
    answer = call(
        "update_dataset_prompt",
        dataset_id=world.id,
        column_id=prompt.column_id,
        config={"temperature": 0},
        scope="all",
    )

    assert answer.status == 200, answer.error
    saved = RunPrompter.objects.get(id=prompt.saved.id)
    assert (saved.name, saved.model, saved.messages) == (
        "answer",
        "gpt-4o-mini",
        MESSAGES,
    )
    assert saved.temperature == 0
    assert saved.run_prompt_config == {"temperature": 0, "seed": 5}
    assert saved.tools.count() == 1


def test_a_new_model_keeps_the_other_settings(call, world, prompt):
    answer = call(
        "update_dataset_prompt",
        dataset_id=world.id,
        column_id=prompt.column_id,
        config={"model": "gpt-4o", "max_tokens": 300},
        scope="all",
    )

    assert answer.status == 200, answer.error
    saved = RunPrompter.objects.get(id=prompt.saved.id)
    assert saved.model == "gpt-4o"
    assert saved.run_prompt_config == {
        "temperature": 0.7,
        "seed": 5,
        "max_tokens": 300,
    }


@pytest.mark.parametrize(
    ("name", "status"), [("question", 400), ("answer", 200), ("reply", 200)]
)
def test_an_update_takes_no_name_of_another_column(call, world, prompt, name, status):
    answer = call(
        "update_dataset_prompt",
        dataset_id=world.id,
        column_id=prompt.column_id,
        name=name,
        config={"temperature": 0},
        scope="all",
    )

    assert answer.status == status
    names = Column.objects.filter(dataset=world.dataset, deleted=False)
    assert names.filter(name=name).count() == 1


def test_the_edit_form_still_removes_tools_it_leaves_out(auth_client, world, prompt):
    response = auth_client.post(
        "/model-hub/develops/edit_run_prompt_column/",
        {
            "dataset_id": world.id,
            "column_id": prompt.column_id,
            "name": "answer",
            "config": {"model": "gpt-4o-mini", "messages": MESSAGES},
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    assert RunPrompter.objects.get(id=prompt.saved.id).tools.count() == 0


def test_a_page_that_was_cut_points_to_a_smaller_page(call, world):
    """Following the next page would skip the rows that did not fit."""
    columns = [_column(world.dataset, f"answer {index}") for index in range(12)]
    rows = Row.objects.bulk_create(
        [Row(dataset=world.dataset, order=order) for order in range(3, 103)]
    )
    Cell.objects.bulk_create(
        [
            Cell(
                dataset=world.dataset,
                column=column,
                row=row,
                value="refund " * 12,
                status=CellStatus.PASS.value,
            )
            for row in rows
            for column in columns
        ]
    )

    answer = call("get_dataset", dataset_id=world.id, page_size=100).data

    kept = len(answer["table"])
    assert kept < 100
    assert answer["_mcp"]["retry_arguments"]["page_size"] == kept
    assert "next_page_index" not in answer["metadata"]
    assert answer["metadata"]["has_more"] is True
