"""A dataset set to reject rows that don't match its schema refuses them on
every write by a person, a file or the API, and says row, column and reason."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from model_hub.models.choices import SourceChoices
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_schema import added_row_mismatches

pytestmark = pytest.mark.django_db

SCHEMA = {
    "type": "object",
    "required": ["question", "answer"],
    "properties": {
        "question": {"type": "string"},
        "score": {"type": ["number", "null"]},
        "turns": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "required": ["role"],
                "properties": {"role": {"type": "string", "enum": ["user", "bot"]}},
            },
        },
        "answer": {"type": "string"},
    },
}


@pytest.fixture
def usage(monkeypatch):
    """Counts what is billed: a refused request must bill nothing."""
    calls = []

    class Entry:
        status = "created"

        def save(self):
            return None

    def record(*args, **kwargs):
        calls.append(kwargs.get("api_call_type"))
        return Entry()

    for module in ("develop_dataset", "datasets.add_rows.existing_dataset"):
        monkeypatch.setattr(
            f"model_hub.views.{module}.log_and_deduct_cost_for_resource_request",
            record,
        )
    return calls


def _dataset(workspace, user, name, enforce="reject", schema=SCHEMA):
    dataset = Dataset.no_workspace_objects.create(
        name=name,
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        dataset_config={"schema": {"declared": schema, "enforce": enforce}}
        if schema
        else {},
    )
    for column, kind, source in (
        ("question", "text", SourceChoices.OTHERS.value),
        ("score", "float", SourceChoices.OTHERS.value),
        ("turns", "json", SourceChoices.OTHERS.value),
        # A prompt run fills this one: a new row cannot have it yet.
        ("answer", "text", SourceChoices.RUN_PROMPT.value),
    ):
        Column.no_workspace_objects.create(
            dataset=dataset, name=column, data_type=kind, source=source
        )
    return dataset


@pytest.fixture
def dataset(workspace, user):
    return _dataset(workspace, user, "Golden")


def _row(dataset, **values):
    order = Row.no_workspace_objects.filter(dataset=dataset).count()
    row = Row.no_workspace_objects.create(dataset=dataset, order=order)
    for column in dataset.column_set.all():
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=column, value=values.get(column.name)
        )
    return row


def _count(dataset):
    return Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count()


def _refused(response, sentence):
    assert response.status_code == 400, response.data
    assert response.data["result"] == sentence
    assert response.data["code"] == "schema_mismatch"


def _add(client, dataset, *rows):
    return client.post(
        f"/model-hub/develops/{dataset.id}/add_rows/",
        {
            "rows": [
                {"cells": [{"column_name": k, "value": v} for k, v in row.items()]}
                for row in rows
            ]
        },
        format="json",
    )


def _edit(client, dataset, row, column, value):
    return client.post(
        f"/model-hub/develops/{dataset.id}/update_cell_value/",
        {
            "row_id": str(row.id),
            "column_id": str(dataset.column_set.get(name=column).id),
            "new_value": value,
        },
        format="json",
    )


GOOD = {"question": "Where is my order?", "score": 0.5, "turns": [{"role": "user"}]}
NO_SCHEMA = {"declared": {}, "enforce": "off", "preset": ""}


@pytest.mark.parametrize("extra", [{}, {"preset": "chat"}])
def test_a_removed_schema_is_as_if_never_declared(auth_client, dataset, usage, extra):
    url = f"/model-hub/datasets/{dataset.id}/schema/"
    stored = {
        "declared": SCHEMA,
        "enforce": "reject",
        "transforms": [{"column": "question", "kind": "trim_whitespace"}],
        **extra,
    }
    dataset.dataset_config = {"dismiss_banner": True, "schema": stored}
    dataset.save()
    _refused(_add(auth_client, dataset, {"score": 1}), "Row 1: question is required.")

    removed = auth_client.put(url, {"declared": {}, "enforce": "off"}, format="json")

    assert removed.status_code == 200, removed.data
    assert removed.data["result"] == NO_SCHEMA
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"dismiss_banner": True}
    assert auth_client.get(url).data["result"] == NO_SCHEMA
    # What the page reads the schema from.
    table = auth_client.get(f"/model-hub/develops/{dataset.id}/get-dataset-table/")
    assert "schema" not in table.json()["result"]["dataset_config"]
    assert _add(auth_client, dataset, {"score": 1}).status_code == 200


@pytest.mark.parametrize("config", [None, {}])
def test_removing_a_schema_never_declared_changes_nothing(auth_client, dataset, config):
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(dataset_config=config)
    url = f"/model-hub/datasets/{dataset.id}/schema/"

    removed = auth_client.put(url, {"declared": {}, "enforce": "off"}, format="json")

    assert removed.status_code == 200, removed.data
    dataset.refresh_from_db()
    assert not dataset.dataset_config


@pytest.mark.parametrize(
    "body",
    [
        {"declared": {}, "enforce": "reject"},
        {"declared": {}, "enforce": "check"},
        {
            "declared": {},
            "enforce": "off",
            "transforms": [{"column": "question", "kind": "trim_whitespace"}],
        },
        {"declared": None, "enforce": "off"},
        {"declared": [], "enforce": "off"},
        {"declared": {"type": "string"}, "enforce": "off"},
        {"enforce": "off"},
    ],
)
def test_only_an_empty_schema_that_is_off_removes_it(auth_client, dataset, body):
    before = dataset.dataset_config
    refused = auth_client.put(
        f"/model-hub/datasets/{dataset.id}/schema/", body, format="json"
    )

    assert refused.status_code == 400, refused.data
    dataset.refresh_from_db()
    assert dataset.dataset_config == before


@pytest.mark.parametrize(
    ("bad", "sentence"),
    [
        ({"score": 1}, "Row 2: question is required."),
        ({"question": "  Hi", "score": "high"}, None),
        (
            {"question": "Hi", "turns": [{"role": "user"}, {"role": "system"}]},
            "Row 2: turns[1].role must be one of user, bot.",
        ),
        (
            {"question": "Hi", "turns": [{"text": "x"}]},
            "Row 2: turns[0].role is required.",
        ),
        ({"question": "Hi", "turns": {"role": "user"}}, None),
    ],
)
def test_added_rows_that_do_not_match_are_refused_as_a_whole(
    auth_client, dataset, usage, bad, sentence
):
    response = _add(auth_client, dataset, GOOD, bad)

    assert response.status_code == 400, response.data
    if sentence:
        _refused(response, sentence)
    else:
        assert response.data["result"].startswith("Row 2")
    assert _count(dataset) == 0
    assert usage == []


def test_rows_that_match_are_added_without_the_model_output(
    auth_client, dataset, usage
):
    response = _add(auth_client, dataset, GOOD, {"question": "Second"})

    assert response.status_code == 200, response.data
    assert _count(dataset) == 2


@pytest.mark.parametrize("enforce", ["off", "check"])
def test_other_modes_accept_every_row(auth_client, workspace, user, usage, enforce):
    dataset = _dataset(workspace, user, "Preview only", enforce)

    assert _add(auth_client, dataset, {"score": 1}).status_code == 200
    row = Row.no_workspace_objects.get(dataset=dataset)
    assert _edit(auth_client, dataset, row, "question", "").status_code == 200
    assert _count(dataset) == 1


def test_a_dataset_without_a_schema_is_untouched(auth_client, workspace, user, usage):
    dataset = _dataset(workspace, user, "No schema", schema=None)

    assert _add(auth_client, dataset, {"score": 1}).status_code == 200


def test_a_retry_of_added_rows_names_the_new_row_by_its_place(
    auth_client, dataset, usage
):
    first = "11111111-1111-4111-8111-111111111111"
    row = {"id": first, "cells": [{"column_name": "question", "value": "Hi"}]}
    url = f"/model-hub/develops/{dataset.id}/add_rows/"
    assert auth_client.post(url, {"rows": [row]}, format="json").status_code == 200

    response = auth_client.post(url, {"rows": [row, {"cells": []}]}, format="json")

    _refused(response, "Row 2: question is required.")
    assert auth_client.post(url, {"rows": [row]}, format="json").status_code == 200
    assert _count(dataset) == 1


def test_an_edit_that_does_not_match_is_refused_and_keeps_the_cell(
    auth_client, dataset
):
    _row(dataset, question="First")
    row = _row(dataset, question="Second", score="0.5")
    turns = json.dumps([{"role": "agent"}])

    _refused(
        _edit(auth_client, dataset, row, "question", " "),
        "Row 2: question is required.",
    )
    _refused(
        _edit(auth_client, dataset, row, "turns", turns),
        "Row 2: turns[0].role must be one of user, bot.",
    )

    assert row.cell_set.get(column__name="question").value == "Second"
    assert row.cell_set.get(column__name="turns").value is None
    assert _edit(auth_client, dataset, row, "score", "0.75").status_code == 200
    assert _edit(auth_client, dataset, row, "score", "").status_code == 200


def test_a_row_with_older_mismatches_can_be_corrected_cell_by_cell(
    auth_client, workspace, user
):
    strict = {
        **SCHEMA,
        "required": ["question", "score"],
        "properties": {**SCHEMA["properties"], "score": {"type": "number"}},
    }
    dataset = _dataset(workspace, user, "Older rows", schema=strict)
    row = _row(dataset)

    assert _edit(auth_client, dataset, row, "question", "Now set").status_code == 200
    assert _edit(auth_client, dataset, row, "score", "1").status_code == 200


def test_a_column_the_schema_forbids_is_refused(auth_client, workspace, user, usage):
    closed = {
        "type": "object",
        "properties": {"question": {"type": "string"}},
        "additionalProperties": False,
    }
    dataset = _dataset(workspace, user, "Closed", schema=closed)
    dataset.column_set.filter(name="turns").delete()

    _refused(
        _add(auth_client, dataset, {"question": "Hi"}), "Row 1: score is not allowed."
    )


def _use_api_key(client, workspace, user):
    from accounts.models.user import OrgApiKey

    key = OrgApiKey.no_workspace_objects.create(
        name="Loader",
        organization=workspace.organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)


def test_an_api_key_is_held_to_the_schema(api_client, dataset, user, workspace, usage):
    _use_api_key(api_client, workspace, user)

    _refused(_add(api_client, dataset, {"score": 1}), "Row 1: question is required.")
    assert _count(dataset) == 0


def _upload(client, dataset, text, name="rows.csv"):
    return client.post(
        "/model-hub/develops/add_rows_from_file/",
        {
            "dataset_id": str(dataset.id),
            "file": SimpleUploadedFile(name, text.encode()),
        },
        format="multipart",
    )


@pytest.mark.parametrize(
    ("text", "sentence"),
    [
        ("question,score\nHi,1\n,2\n", "Row 2: question is required."),
        # A file without the required column fills it nowhere.
        ("score,note\n1,a\n", "Row 1: question is required."),
    ],
)
def test_a_file_that_does_not_match_adds_nothing(
    auth_client, dataset, usage, text, sentence
):
    columns = set(dataset.column_set.values_list("name", flat=True))

    _refused(_upload(auth_client, dataset, text), sentence)

    assert _count(dataset) == 0
    assert set(dataset.column_set.values_list("name", flat=True)) == columns
    assert usage == []


def test_a_file_that_matches_is_imported(auth_client, workspace, user, usage):
    dataset = _dataset(
        workspace,
        user,
        "File target",
        schema={"type": "object", "required": ["question"]},
    )
    response = _upload(auth_client, dataset, "question,score,turns\nHi,1,[]\n")

    assert response.status_code == 200, response.data
    assert _count(dataset) == 1


@pytest.mark.parametrize("name", ["rows.jsonl", "rows.json"])
def test_a_json_file_with_nested_values_is_judged_and_stored_as_json(
    auth_client, dataset, usage, name
):
    Column.no_workspace_objects.create(
        dataset=dataset, name="photos", data_type="images", source="OTHERS"
    )

    def send(role):
        record = {
            "question": "Hi",
            "turns": [{"role": role}],
            "photos": ["https://example.test/a.png"],
            # Not in the schema, and in no column yet.
            "context": {"city": "Köln"},
        }
        text = json.dumps(record if name.endswith("l") else [record])
        return _upload(auth_client, dataset, text, name)

    _refused(send("agent"), "Row 1: turns[0].role must be one of user, bot.")
    assert (_count(dataset), usage) == (0, [])

    response = send("user")
    assert response.status_code == 200, response.data
    stored = dict(
        Cell.no_workspace_objects.filter(dataset=dataset).values_list(
            "column__name", "value"
        )
    )
    assert json.loads(stored["turns"]) == [{"role": "user"}]
    assert json.loads(stored["photos"]) == ["https://example.test/a.png"]
    # Readable, so that a search of the table finds the word.
    assert stored["context"] == '{"city": "Köln"}'


@pytest.mark.parametrize(
    ("cell", "stored"),
    [
        (
            '"https://example.test/a.png, https://example.test/b.png"',
            ["https://example.test/a.png", "https://example.test/b.png"],
        ),
        ("https://example.test/a.png", ["https://example.test/a.png"]),
        (
            '"https://example.test/w_200,h_100/a.png"',
            ["https://example.test/w_200,h_100/a.png"],
        ),
        (
            '"data:image/png;base64,iVBORw0KGgo="',
            ["data:image/png;base64,iVBORw0KGgo="],
        ),
        ('"[""https://example.test/a.png""]"', ["https://example.test/a.png"]),
    ],
)
def test_images_named_in_a_sheet_are_imported_as_a_list(
    auth_client, dataset, usage, cell, stored
):
    Column.no_workspace_objects.create(
        dataset=dataset, name="photos", data_type="images", source="OTHERS"
    )
    response = _upload(auth_client, dataset, f"question,photos\nHi,{cell}\nNo photo,\n")

    assert response.status_code == 200, response.data
    values = Cell.no_workspace_objects.filter(
        dataset=dataset, column__name="photos"
    ).order_by("row__order")
    assert json.loads(values[0].value) == stored
    assert values[1].value == ""


def test_half_an_emoji_in_a_nested_value_is_stored_escaped(auth_client, dataset, usage):
    line = '{"question": "Hi", "context": {"cut": "\\ud83d"}}'
    response = _upload(auth_client, dataset, line, "rows.jsonl")

    assert response.status_code == 200, response.data
    cell = Cell.no_workspace_objects.get(dataset=dataset, column__name="context")
    assert cell.value == '{"cut": "\\ud83d"}'


def test_a_list_of_images_sent_as_json_is_stored_as_json(auth_client, dataset, usage):
    Column.no_workspace_objects.create(
        dataset=dataset, name="photos", data_type="images", source="OTHERS"
    )
    photos = ["https://example.test/a.png", "https://example.test/b.png"]
    response = _add(auth_client, dataset, {"question": "Hi", "photos": photos})

    assert response.status_code == 200, response.data
    cell = Cell.no_workspace_objects.get(dataset=dataset, column__name="photos")
    assert json.loads(cell.value) == photos


def test_rows_from_another_dataset_are_checked(
    auth_client, dataset, workspace, user, usage
):
    source = _dataset(workspace, user, "Source", schema=None)
    _row(source, question="Good")
    _row(source, score="2")
    names = {c.name: str(c.id) for c in source.column_set.all()}
    target = {c.name: str(c.id) for c in dataset.column_set.all()}
    body = {
        "source_dataset_id": str(source.id),
        "column_mapping": {names[name]: target[name] for name in ("question", "score")},
    }
    url = f"/model-hub/develops/{dataset.id}/add_rows_from_existing_dataset/"

    _refused(auth_client.post(url, body, format="json"), "Row 2: question is required.")
    assert (_count(dataset), usage) == (0, [])

    # Only the rows that are imported are judged.
    response = auth_client.post(url, {**body, "num_rows": 1}, format="json")
    assert response.status_code == 200, response.data
    assert _count(dataset) == 1


def test_duplicated_rows_are_checked(auth_client, dataset, usage):
    good, bad = _row(dataset, question="Good"), _row(dataset, score="1")
    url = f"/model-hub/datasets/{dataset.id}/duplicate-rows/"

    _refused(
        auth_client.post(url, {"row_ids": [str(bad.id)]}, format="json"),
        "Row 2: question is required.",
    )
    response = auth_client.post(url, {"row_ids": [str(good.id)]}, format="json")
    assert response.status_code == 200, response.data
    assert _count(dataset) == 3


def test_merged_rows_are_checked_before_columns_are_created(
    auth_client, dataset, workspace, user, usage
):
    source = _dataset(workspace, user, "Merge source", schema=None)
    Column.no_workspace_objects.create(
        dataset=source, name="note", data_type="text", source="OTHERS"
    )
    row = _row(source, score="1", note="n")
    url = f"/model-hub/datasets/{source.id}/merge/"
    body = {"target_dataset_id": str(dataset.id), "row_ids": [str(row.id)]}

    _refused(auth_client.post(url, body, format="json"), "Row 1: question is required.")
    assert not dataset.column_set.filter(name="note").exists()
    assert (_count(dataset), usage) == (0, [])

    Cell.no_workspace_objects.filter(row=row, column__name="question").update(
        value="Now set"
    )
    response = auth_client.post(url, body, format="json")
    assert response.status_code == 200, response.data
    assert _count(dataset) == 1


def test_a_hugging_face_import_is_refused_before_anything_is_read(
    auth_client, dataset, monkeypatch
):
    monkeypatch.setattr(
        "model_hub.views.datasets.add_rows.huggingface.load_hf_dataset_with_retries",
        lambda *args, **kwargs: pytest.fail("read before the refusal"),
    )
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_rows_from_huggingface/",
        {
            "huggingface_dataset_name": "org/data",
            "huggingface_dataset_config": "default",
            "huggingface_dataset_split": "train",
            "num_rows": 1,
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert "Put them in a new dataset" in response.data["result"]
    assert _count(dataset) == 0


def test_a_blank_row_is_still_added_for_typing_by_hand(auth_client, dataset, usage):
    response = auth_client.post(
        f"/model-hub/develops/{dataset.id}/add_empty_rows/",
        {"num_rows": 1},
        format="json",
    )

    assert response.status_code == 200, response.data
    row = Row.no_workspace_objects.get(dataset=dataset)
    assert _edit(auth_client, dataset, row, "question", "Typed").status_code == 200


def test_a_background_import_learns_which_rows_to_leave_out(dataset):
    found = added_row_mismatches(
        dataset, [{"question": "Hi"}, {"score": "1"}, {"question": "x", "score": "?"}]
    )

    assert set(found) == {1, 2}
    assert found[1] == "Row 2: question is required."
    assert found[2].startswith("Row 3, score: ")


def test_a_trace_import_leaves_out_what_does_not_match(dataset, monkeypatch):
    from contextlib import nullcontext

    from tracer.tasks import dataset as tasks

    spans = {
        "s1": {"id": "s1", "trace_id": "t1", "input": "Hi"},
        "s2": {"id": "s2", "trace_id": "t2", "input": ""},
        "s3": {"id": "s3", "trace_id": "t3", "input": "Bye"},
    }
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(object())
    )
    monkeypatch.setattr(tasks, "_export_span_rows", lambda *args, **kwargs: spans)
    question = dataset.column_set.get(name="question")
    mapping = [{"column_id": str(question.id), "span_field": "input"}]

    # A caller that pairs every span with a row gets the reason, and no row.
    with pytest.raises(tasks.RowsRefusedBySchema) as refused:
        tasks.write_spans_to_dataset(list(spans), str(dataset.id), mapping)
    assert str(refused.value) == "Row 2: question is required. (trace t2, span s2)"
    assert _count(dataset) == 0

    rejected = set()
    tasks._write_span_rows_and_cells(
        list(spans), str(dataset.id), mapping, rejected=rejected
    )
    assert rejected == {"s2"}
    assert sorted(question.cell_set.values_list("value", flat=True)) == ["Bye", "Hi"]


@pytest.mark.parametrize(
    ("enforce", "stored"),
    [
        ("off", "Hello\nWorld é"),
        ("check", "Hello\nWorld é"),
        # Only here must a json cell parse, or the row would be refused.
        ("reject", '"Hello\\nWorld é"'),
    ],
)
def test_trace_text_in_a_json_column_is_quoted_only_where_it_must_parse(
    workspace, user, monkeypatch, enforce, stored
):
    from contextlib import nullcontext

    from tracer.tasks import dataset as tasks

    dataset = _dataset(workspace, user, "Traces", enforce, {"type": "object"})
    turns = dataset.column_set.get(name="turns")
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(object())
    )
    monkeypatch.setattr(
        tasks,
        "_export_span_rows",
        lambda *args, **kwargs: {
            "s1": {"id": "s1", "trace_id": "t1", "input": "Hello\nWorld é"}
        },
    )

    tasks.write_spans_to_dataset(
        ["s1"], str(dataset.id), [{"column_id": str(turns.id), "span_field": "input"}]
    )

    assert turns.cell_set.get().value == stored


GOOD_TRACE = "11111111-1111-4111-8111-111111111111"
BAD_TRACE = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def add_traces(api_client, dataset, workspace, user, monkeypatch):
    """The public route that adds traces, over two traces of a project."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project
    from tracer.tasks import dataset as tasks

    project = Project.no_workspace_objects.create(
        name="Observed",
        organization=workspace.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    spans = [
        SimpleNamespace(id="good", trace_id=GOOD_TRACE, project_id=project.id),
        SimpleNamespace(id="bad", trace_id=BAD_TRACE, project_id=project.id),
    ]
    values = {"good": "Hi", "bad": ""}

    class Reader:
        def roots_by_trace_ids(self, ids, **scope):
            return [span for span in spans if span.trace_id in ids]

        def list_by_ids(self, ids, **kwargs):
            return [span for span in spans if span.id in ids]

    for module in ("clickhouse.v2", "dataset_bulk"):
        monkeypatch.setattr(
            f"tracer.services.{module}.get_reader", lambda: nullcontext(Reader())
        )
    monkeypatch.setattr(
        tasks,
        "_export_span_rows",
        lambda reader, ids, *args, **kwargs: {
            span.id: {
                "id": span.id,
                "trace_id": span.trace_id,
                "input": values[span.id],
            }
            for span in reader.list_by_ids(ids)
        },
    )
    _use_api_key(api_client, workspace, user)

    def add(*trace_ids):
        return api_client.post(
            f"/tracer/public/v1/projects/{project.id}/datasets/{dataset.id}/items/",
            {
                "trace_ids": list(trace_ids),
                "mapping": [{"col_name": "question", "span_field": "input"}],
            },
            format="json",
        )

    return add


def test_the_public_api_names_the_trace_that_does_not_match(add_traces, dataset):
    reason = f"question is required. (trace {BAD_TRACE}, span bad)"
    _refused(add_traces(GOOD_TRACE, BAD_TRACE), f"Row 2: {reason}")
    assert _count(dataset) == 0

    added = add_traces(GOOD_TRACE)
    assert (added.status_code, added.data["added"]) == (200, [GOOD_TRACE])
    # A retry counts only what is left, so the ids are what the caller reads.
    _refused(add_traces(GOOD_TRACE, BAD_TRACE), f"Row 1: {reason}")
    assert _count(dataset) == 1


def test_the_public_api_says_why_a_later_part_failed_when_it_is_sent_again(
    add_traces, dataset, monkeypatch
):
    monkeypatch.setattr("tracer.services.public_dataset_items.BULK_IMPORT_MAX_ITEMS", 1)

    partly = add_traces(GOOD_TRACE, BAD_TRACE)

    assert partly.status_code == 207, partly.data
    assert (partly.data["added"], partly.data["failed"]) == ([GOOD_TRACE], [BAD_TRACE])
    _refused(
        add_traces(*partly.data["failed"]),
        f"Row 1: question is required. (trace {BAD_TRACE}, span bad)",
    )
    assert _count(dataset) == 1


def test_the_public_api_explains_a_dataset_that_can_take_no_row(add_traces, dataset):
    Column.no_workspace_objects.create(
        dataset=dataset, name="question", data_type="text", source="OTHERS"
    )

    _refused(add_traces(GOOD_TRACE), "Schema enforcement requires unique column names.")


def test_an_import_job_is_refused_when_committed_and_again_when_it_runs(
    auth_client, dataset, workspace, user, monkeypatch
):
    from unittest.mock import Mock

    from model_hub.models.dataset_imports import DatasetImportJob
    from model_hub.services import dataset_imports

    monkeypatch.setattr(dataset_imports.run_import_job, "delay", Mock())
    source = _dataset(workspace, user, "Import source", schema=None)
    _row(source, question="Good")
    _row(source, score="2")
    body = {
        "source": {"kind": "dataset", "dataset_id": str(source.id)},
        "target": {"dataset_id": str(dataset.id)},
    }
    url = "/model-hub/datasets/imports/"
    preview = auth_client.post(url, {**body, "op": "preview"}, format="json")
    assert preview.status_code == 200, preview.data
    commit = {
        **body,
        "op": "commit",
        "preview_id": preview.data["result"]["preview_id"],
        "idempotency_key": "11111111-1111-4111-8111-111111111111",
    }

    refused = auth_client.post(url, commit, format="json")
    assert refused.status_code == 400, refused.data
    assert "Row 2: question is required." in json.dumps(refused.data)

    # Committed while the dataset still took everything, run after it rejects.
    config = dataset.dataset_config
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(dataset_config={})
    accepted = auth_client.post(url, commit, format="json")
    assert accepted.status_code == 202, accepted.data
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(dataset_config=config)
    job_id = accepted.data["result"]["job_id"]
    with pytest.raises(dataset_imports.SchemaMismatch):
        dataset_imports.execute_import_job(job_id)
    job = DatasetImportJob.objects.get(pk=job_id)
    assert (job.state, job.error) == ("failed", "Row 2: question is required.")
    assert _count(dataset) == 0


def test_a_long_value_is_never_repeated_in_the_refusal(auth_client, dataset, usage):
    secret = "s3cret-" * 500
    response = _add(
        auth_client, dataset, {"question": "Hi", "turns": [{"role": secret}]}
    )

    assert response.status_code == 400
    assert "s3cret" not in json.dumps(response.data)
