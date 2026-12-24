"""The dataset grid's own filters, row details and counts, through its real reads.

A filter keeps exactly its rows in the table, on every page, in the row view, in
a delete of "all rows shown" and in an experiment on a split. One that can't be
applied is refused; it never answers with every row.
"""

import json
import uuid

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.dataset_collab_assignments import DatasetCollabAssignment
from model_hub.models.dataset_collab_comments import DatasetRowComment
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentsTable
from model_hub.models.row_sources import RowSource
from model_hub.models.run_prompt import RunPrompter
from model_hub.services import dataset_grid_rows
from model_hub.services.bounded_dataset_read import BoundedDatasetReadDeadlineExceeded
from model_hub.services.dataset_row_delete import shown_row_ids
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.dataset_version_save import SaveError, selection_ids
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.dataset_view_state import validate_grid_state
from model_hub.services.experiment_run_scope import (
    fits_native_snapshot,
    prepare_run_scope,
)
from simulate.selectors.dataset_evidence import dataset_row_ids

pytestmark = pytest.mark.django_db

ARCHIVED = 4
# What rows hold: nothing at all (older releases), and every place a tag can be.
STATES = [
    None,
    {},
    [],
    {"status": "needs_review", "metadata": {"tags": ["vip"], "team": "a"}},
    {"status": "archived", "status_reason": "Copy", "metadata": {"tags": ["vip"]}},
    {"tags": ["vip", "eu"], "locale": "de"},
    {"status": "approved", "metadata": {"tags": "vip"}},
]
QUESTIONS = [
    "Where is my order and when will it arrive",
    "What is the refund policy for this order",
    "¿Dónde está mi pedido? Quiero la factura",
    "How do I change the address of my order",
    "Why was my order cancelled",
    "When does the shop open and what are the hours",
    "",
]


def config(kind, op, value):
    return {"filter_type": kind, "filter_op": op, "filter_value": value}


def rule(key, value, op="in", kind="categorical"):
    return {"column_id": key, "filter_config": config(kind, op, value)}


@pytest.fixture
def grid(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Grid rows", organization=organization, workspace=workspace, user=user
    )

    def column(name, data_type, source):
        return Column.objects.create(
            name=name, data_type=data_type, dataset=dataset, source=source
        )

    question = column("question", "text", SourceChoices.OTHERS.value)
    profile = column("profile", DataTypeChoices.JSON.value, SourceChoices.OTHERS.value)
    verdict = column("polite", "boolean", SourceChoices.EVALUATION.value)
    other = column("correct", "boolean", SourceChoices.EVALUATION.value)
    answer = column("answer", "text", SourceChoices.RUN_PROMPT.value)
    dataset.column_config = {str(question.id): {"role": "input"}}
    dataset.save(update_fields=["column_config"])
    rows = Row.objects.bulk_create(
        [
            Row(dataset=dataset, order=index, metadata=state)
            for index, state in enumerate(STATES)
        ]
    )

    def cell(index, target, value, status=CellStatus.PASS.value):
        return Cell(
            dataset=dataset, row=rows[index], column=target, value=value, status=status
        )

    Cell.objects.bulk_create(
        [cell(index, question, text) for index, text in enumerate(QUESTIONS)]
        + [
            cell(0, profile, json.dumps({"plan": {"name": "Pro"}})),
            cell(1, profile, json.dumps({"plan": {"name": "Free"}})),
            cell(0, verdict, "Failed"),
            cell(1, verdict, "Passed"),
            cell(ARCHIVED, verdict, "Failed"),
            cell(1, other, "false"),
            cell(3, verdict, None, CellStatus.ERROR.value),
            cell(5, answer, "timeout", CellStatus.ERROR.value),
        ]
    )
    train = DatasetSplit.objects.create(dataset=dataset, name="train")
    test = DatasetSplit.objects.create(dataset=dataset, name="test")
    DatasetSplitMembership.objects.bulk_create(
        [
            DatasetSplitMembership(row=rows[index], split=split)
            for index, split in (
                (0, train),
                (1, train),
                (ARCHIVED, train),
                (1, test),
                (2, test),
            )
        ]
    )
    return {
        "dataset": dataset,
        "rows": rows,
        "question": question,
        "profile": profile,
        "verdict": verdict,
        "other": other,
        "train": train,
        "test": test,
    }


def table_response(client, grid, filters=(), **params):
    return client.get(
        f"/model-hub/develops/{grid['dataset'].id}/get-dataset-table/",
        {"page_size": 50, **params, "filters": json.dumps(list(filters))},
    )


def table(client, grid, filters=(), **params):
    response = table_response(client, grid, filters, **params)
    assert response.status_code == 200, response.content
    return response.json()["result"]


def orders(result):
    return [row["order"] for row in result["table"]]


def test_the_unfiltered_table_hides_archived_rows_and_counts_each_filter(
    auth_client, grid
):
    result = table(auth_client, grid)

    assert orders(result) == [0, 1, 2, 3, 5, 6]
    assert result["metadata"]["total_rows"] == 6
    counts = result["metadata"]["counts"]
    assert counts["status"] == {
        "approved": 5,
        "needs_review": 1,
        "draft": 0,
        "archived": 1,
    }
    # A tag that is not in a list is no tag: the grid shows none there either.
    assert counts["tags"] == {"vip": 2, "eu": 1}
    assert counts["failed_rows"] == 2
    assert {item["name"]: item["count"] for item in counts["failed_by_eval"]} == {
        "correct": 1,
        "polite": 1,
    }
    for narrowed in (
        table(auth_client, grid, current_page_index=1),
        table(auth_client, grid, [rule("system:status", ["approved"])]),
    ):
        assert "counts" not in narrowed["metadata"]


def test_the_refreshes_of_a_running_column_share_their_counts(auth_client, grid):
    """Each open tab reads the first page every 5 seconds while a column runs."""

    def failed_rows(**params):
        return table(auth_client, grid, **params)["metadata"]["counts"]["failed_rows"]

    def fail(index):
        Cell.objects.create(
            dataset=grid["dataset"],
            row=grid["rows"][index],
            column=grid["verdict"],
            value="Failed",
        )

    verdict = grid["verdict"]
    Column.objects.filter(id=verdict.id).update(status=StatusType.RUNNING.value)
    assert failed_rows() == 2
    fail(2)
    assert failed_rows() == 2
    # The filter bar's own read, after a save, is not part of a refresh.
    assert failed_rows(page_size=1) == 3
    # The next refresh after 30 seconds counts again, for all.
    cache.delete(f"dataset-grid-counts:{grid['dataset'].id}:due")
    assert [failed_rows(), failed_rows()] == [3, 3]
    # And so does the first read after the run.
    fail(5)
    Column.objects.filter(id=verdict.id).update(status=StatusType.COMPLETED.value)
    assert failed_rows() == 4


def test_the_refreshes_of_a_running_prompt_share_their_counts(auth_client, grid):
    """Its column stays Completed: only the prompt itself says that it runs."""
    dataset = grid["dataset"]
    prompt = RunPrompter.objects.create(
        name="answer",
        dataset=dataset,
        organization=dataset.organization,
        workspace=dataset.workspace,
        model="gpt-4",
        messages=[{"role": "user", "content": "hi"}],
        status=StatusType.RUNNING.value,
    )
    Column.objects.filter(
        dataset=dataset, source=SourceChoices.RUN_PROMPT.value
    ).update(source_id=str(prompt.id))
    assert table(auth_client, grid)["metadata"]["counts"]["failed_rows"] == 2
    Cell.objects.create(
        dataset=dataset, row=grid["rows"][2], column=grid["verdict"], value="Failed"
    )
    assert table(auth_client, grid)["metadata"]["counts"]["failed_rows"] == 2
    RunPrompter.objects.filter(id=prompt.id).update(status=StatusType.COMPLETED.value)
    assert table(auth_client, grid)["metadata"]["counts"]["failed_rows"] == 3


def test_the_counts_do_not_need_the_cache(auth_client, grid, monkeypatch):
    Column.objects.filter(id=grid["verdict"].id).update(status=StatusType.RUNNING.value)
    monkeypatch.setattr(dataset_grid_rows, "cache", None)
    assert table(auth_client, grid)["metadata"]["counts"]["failed_rows"] == 2


@pytest.mark.parametrize(
    ("make", "expected"),
    [
        (lambda g: rule("system:status", ["archived"]), [ARCHIVED]),
        (lambda g: rule("system:status", ["approved"]), [0, 1, 2, 5, 6]),
        (lambda g: rule("system:status", ["needs_review", "archived"]), [3, ARCHIVED]),
        (lambda g: rule("system:status", ["approved"], "not_in"), [3]),
        (lambda g: rule("system:tags", ["vip"]), [3, 5]),
        (lambda g: rule("system:tags", ["eu", "none such"]), [5]),
        (lambda g: rule("system:tags", ["vip"], "not_in"), [0, 1, 2, 6]),
        (lambda g: rule("system:splits", [str(g["train"].id)]), [0, 1]),
        (
            lambda g: rule("system:splits", [str(g["train"].id), str(g["test"].id)]),
            [0, 1, 2],
        ),
        (
            lambda g: rule("system:splits", [str(g["test"].id), "__none__"]),
            [1, 2, 3, 5, 6],
        ),
        (
            lambda g: rule(
                "system:row_ids", [str(g["rows"][i].id) for i in (5, 0, ARCHIVED)]
            ),
            [0, ARCHIVED, 5],
        ),
        (lambda g: rule("system:row_failed", True, "equals", "boolean"), [0, 1]),
        (lambda g: rule("system:row_failed_in", [str(g["other"].id)]), [1]),
        (lambda g: rule("system:cell_error", True, "equals", "boolean"), [3, 5]),
        (
            lambda g: rule(
                "system:expression",
                'len(question) > 40 or tags = "eu"',
                "equals",
                "text",
            ),
            None,
        ),
        (
            lambda g: rule(f"{g['profile'].id}::plan.name", "pro", "equals", "text"),
            [0],
        ),
        (lambda g: rule("system:language", ["__other__"]), [2]),
        (lambda g: rule("system:language", ["es"]), [2]),
        (lambda g: rule("system:language", ["es"], "not_in"), [0, 1, 3, 5, 6]),
    ],
)
def test_each_filter_keeps_its_rows_only(auth_client, grid, make, expected):
    result = table(auth_client, grid, [make(grid)])

    if expected is None:
        expected = [i for i in (0, 1, 2, 3, 5) if len(QUESTIONS[i]) > 40 or i == 5]
    assert orders(result) == expected
    assert result["metadata"]["total_rows"] == len(expected)


def test_comments_mentions_and_assignments(auth_client, grid, user):
    dataset, rows = grid["dataset"], grid["rows"]
    open_thread = DatasetRowComment.objects.create(
        row=rows[0], payload={"deleted": False, "resolved": False, "mentions": []}
    )
    DatasetRowComment.objects.create(
        row=rows[2],
        payload={
            "deleted": False,
            "resolved": True,
            "mentions": [{"id": str(user.id), "name": "Me"}],
        },
    )
    DatasetRowComment.objects.create(
        row=rows[0],
        parent=open_thread,
        payload={"deleted": False, "resolved": False, "mentions": []},
    )
    colleague = str(uuid.uuid4())
    for index, person in ((1, str(user.id)), (3, colleague)):
        DatasetCollabAssignment.objects.create(
            dataset=dataset,
            row=rows[index],
            assignee={"id": person, "name": "Someone"},
            assigned_by={"id": str(user.id), "name": "Me"},
            batch_id="batch",
        )

    def shown(key, value, op="in"):
        return orders(table(auth_client, grid, [rule(key, [value], op)]))

    assert shown("system:open_comments", "open") == [0]
    assert shown("system:open_comments", "mentions_me") == [2]
    assert shown("system:open_comments", "open", "not_in") == [1, 2, 3, 5, 6]
    assert shown("system:assigned_to", "me") == [1]
    assert shown("system:assigned_to", colleague) == [3]
    assert shown("system:assigned_to", "anyone") == [1, 3]
    assert shown("system:assigned_to", "nobody") == [0, 2, 5, 6]


def test_filters_combine_with_search_sort_and_pages(auth_client, grid):
    status = rule("system:status", ["approved"])
    first = table(auth_client, grid, [status], page_size=2)
    last = table(auth_client, grid, [status], page_size=2, current_page_index=2)
    assert (orders(first), first["metadata"]["has_more"]) == ([0, 1], True)
    assert (orders(last), last["metadata"]["has_more"]) == ([6], False)
    assert first["metadata"]["total_rows"] == last["metadata"]["total_rows"] == 5
    assert first["metadata"]["total_pages"] == 3

    train = rule("system:splits", [str(grid["train"].id)])
    assert orders(table(auth_client, grid, [status, train])) == [0, 1]
    searched = table(auth_client, grid, [train], search=json.dumps({"key": "refund"}))
    assert orders(searched) == [1]
    sorted_down = table(
        auth_client,
        grid,
        [train],
        sort=json.dumps(
            [{"column_id": str(grid["question"].id), "type": "descending"}]
        ),
    )
    assert orders(sorted_down) == [0, 1]


@pytest.mark.parametrize(
    "make",
    [
        lambda g: rule("system:not_a_filter", ["x"]),
        lambda g: rule("system:invalid", True, "equals", "boolean"),
        lambda g: rule("system:status", ["done"]),
        lambda g: rule("system:splits", [str(uuid.uuid4())]),
        lambda g: rule("system:row_ids", ["not-an-id"]),
        lambda g: rule("system:row_ids", [str(uuid.uuid4()) for _ in range(501)]),
        lambda g: rule("system:row_failed_in", [str(g["question"].id)]),
        lambda g: rule("system:cell_error", False, "equals", "boolean"),
        lambda g: rule("system:cell_error", True, "not_equals", "boolean"),
        lambda g: rule("system:expression", "len(", "equals", "text"),
        lambda g: rule("system:source_kind", "file", "equals"),
        lambda g: rule("system:language", ["tlh"]),
        lambda g: rule(f"{g['question'].id}::plan", "x", "equals", "text"),
        lambda g: rule(str(uuid.uuid4()), "x", "equals", "text"),
        lambda g: rule("question", "x", "equals", "text"),
        lambda g: rule(str(g["question"].id), "ten", "greater_than", "number"),
    ],
)
def test_a_filter_that_cannot_be_applied_is_refused(auth_client, grid, make):
    response = table_response(auth_client, grid, [make(grid)])

    assert response.status_code == 400, response.content
    assert "table" not in json.dumps(response.json().get("result") or "")


def test_a_row_link_names_up_to_500_rows(auth_client, grid):
    ids = [str(row.id) for row in grid["rows"]]
    padding = [str(uuid.uuid4()) for _ in range(500 - len(ids))]
    result = table(auth_client, grid, [rule("system:row_ids", ids + padding)])
    assert result["metadata"]["total_rows"] == len(ids)


def test_rows_carry_their_splits_status_tags_source_and_times(
    auth_client, grid, organization, workspace
):
    rows, project = grid["rows"], uuid.uuid4()
    RowSource.objects.create(
        row=rows[1],
        dataset=grid["dataset"],
        organization=organization,
        workspace=workspace,
        kind="trace",
        project_id=project,
        trace_id="trace-1234567",
        span_id="span-1",
    )
    edited = Cell.objects.get(row=rows[0], column=grid["question"])
    edited.value = "Edited"
    edited.save()

    by_order = {
        row["order"]: row["row_meta"] for row in table(auth_client, grid)["table"]
    }

    assert by_order[0]["split_ids"] == [str(grid["train"].id)]
    assert set(by_order[1]["split_ids"]) == {
        str(grid["train"].id),
        str(grid["test"].id),
    }
    assert by_order[5]["split_ids"] == []
    assert by_order[3]["status"] == "needs_review"
    assert by_order[3]["metadata"] == {"tags": ["vip"], "team": "a"}
    assert by_order[5]["metadata"] == {"tags": ["vip", "eu"], "locale": "de"}
    assert "status" not in by_order[0]
    assert by_order[1]["source"]["project_id"] == str(project)
    assert "source" not in by_order[0]
    # A cell edit does not write its row, yet it is when the row changed.
    assert by_order[0]["updated_at"] == edited.updated_at.isoformat()

    for key, value in (
        ("system:source_kind", "trace"),
        ("system:source_project", str(project)),
    ):
        shown = table(auth_client, grid, [rule(key, value, "equals")])
        assert orders(shown) == [1]


def test_a_read_with_an_api_key_keeps_the_row_shape_of_released_sdks(
    grid, organization, workspace, user
):
    # Their parser makes a cell, whose column id is a UUID, of every key of a row
    # but row_id and order.
    key = OrgApiKey.no_workspace_objects.create(
        name="SDK",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    columns = {
        str(pk)
        for pk in Column.objects.filter(dataset=grid["dataset"]).values_list(
            "id", flat=True
        )
    }

    result = table(client, grid)

    assert orders(result) == [0, 1, 2, 3, 5, 6]
    for row in result["table"]:
        assert set(row) - {"row_id", "order"} <= columns
    assert "counts" not in result["metadata"]
    # The grid's filters answer a key as they answer the grid.
    train = rule("system:splits", [str(grid["train"].id)])
    assert orders(table(client, grid, [train])) == [0, 1]


def test_the_number_of_queries_does_not_grow_with_the_page(auth_client, grid):
    dataset = grid["dataset"]
    extra = Row.objects.bulk_create(
        [
            Row(dataset=dataset, order=100 + i, metadata={"metadata": {"tags": ["x"]}})
            for i in range(60)
        ]
    )
    DatasetSplitMembership.objects.bulk_create(
        [DatasetSplitMembership(row=row, split=grid["train"]) for row in extra]
    )
    split = [rule("system:splits", [str(grid["train"].id)])]

    def queries(size):
        table(auth_client, grid, split, page_size=size)  # warm caches
        with CaptureQueriesContext(connection) as captured:
            result = table(auth_client, grid, split, page_size=size)
        assert len(result["table"]) == size
        return len(captured)

    assert queries(5) == queries(50)


@pytest.mark.parametrize(
    "make",
    [
        lambda g: rule("system:splits", [str(g["train"].id)]),
        lambda g: rule("system:status", ["archived"]),
        lambda g: rule("system:tags", ["vip"], "not_in"),
        lambda g: rule("system:row_failed", True, "equals", "boolean"),
        lambda g: rule(f"{g['profile'].id}::plan.name", "pro", "equals", "text"),
    ],
)
def test_a_saved_delete_of_all_rows_shown_names_the_table_rows(auth_client, grid, make):
    filters = [make(grid)]
    shown = [row["row_id"] for row in table(auth_client, grid, filters)["table"]]

    assert shown
    assert sorted(selection_ids(grid["dataset"], {"filters": filters})) == sorted(shown)
    direct = shown_row_ids(grid["dataset"], {"filters": filters})
    assert sorted(map(str, direct)) == sorted(shown)


@pytest.mark.parametrize(
    "broken",
    [
        {},
        {"filter_config": {"filter_type": "text", "filter_value": "pro"}},
        {"filter_config": config("text", "sounds_like", "pro")},
        {"filter_config": config("number", "contains", 1)},
        # Read as given, these would keep every row that has a value.
        {"filter_config": {"filter_type": "text", "filter_op": "not_contains"}},
        {"filter_config": config("text", "not_contains", None)},
        {"filter_config": config("number", "not_equals", "ten")},
        {"filter_config": config("number", "not_equals", "1_000")},
    ],
)
def test_a_delete_refuses_a_malformed_path_filter(auth_client, grid, broken):
    dataset = grid["dataset"]
    malformed = {"column_id": f"{grid['profile'].id}::plan.name", **broken}
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {
            "base_version_id": None,
            "operations": [
                {"op": "delete_rows", "selection": {"filters": [malformed]}}
            ],
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert response.json()["result"] == "Invalid selection filters."
    direct = auth_client.delete(
        f"/model-hub/develops/{dataset.id}/delete_row/",
        {"selection": {"filters": [malformed]}, "confirmed_count": 0},
        format="json",
    )
    assert direct.status_code == 400, direct.content
    assert Row.objects.filter(dataset=dataset).count() == len(STATES)


def test_a_saved_delete_says_when_its_filter_took_too_long(grid, monkeypatch):
    def too_long(*_args, **_kwargs):
        raise BoundedDatasetReadDeadlineExceeded("Too long.")

    monkeypatch.setattr(
        "model_hub.services.expression_rows.filter_expression_rows", too_long
    )
    slow = rule("system:expression", "len(question) > 1", "equals", "text")
    with pytest.raises(SaveError) as refused:
        selection_ids(grid["dataset"], {"filters": [slow]})
    assert refused.value.status == 400
    assert "Nothing was saved." in refused.value.message


def test_a_saved_view_keeps_the_row_filters(grid):
    dataset = grid["dataset"]
    state = {
        "splits": "train,none",
        "statuses": ["needs_review", "archived"],
        "tags": ["vip"],
        "filters": [
            {
                "columnId": "system:assigned_to",
                "filterConfig": {
                    "filterType": "text",
                    "filterOp": "in",
                    "filterValue": ["me"],
                },
            }
        ],
        "layout": {"columns": {"order": ["system:order", "system:splits"]}},
    }
    assert validate_grid_state(state, dataset) == state
    for wrong in (
        {"statuses": ["gone"]},
        {"statuses": "archived"},
        {"tags": [""]},
        {"filters": [{**state["filters"][0], "columnId": "system:not_a_filter"}]},
    ):
        with pytest.raises(ValidationError):
            validate_grid_state(wrong, dataset)


def test_an_experiment_on_a_split_runs_the_rows_its_preview_shows(
    auth_client, grid, organization, workspace
):
    dataset = grid["dataset"]
    split_ids = [str(grid["train"].id)]
    preview = table(auth_client, grid, [rule("system:splits", split_ids)])
    scope = prepare_run_scope(
        dataset, {"split_ids": split_ids}, organization, workspace
    )
    assert scope["selected_row_ids"] == [row["row_id"] for row in preview["table"]]

    listing = auth_client.get(f"/model-hub/datasets/{dataset.id}/splits/").json()
    counted = {item["name"]: item["row_count"] for item in listing["result"]["splits"]}
    assert counted == {"train": 2, "test": 2}
    assert listing["result"]["no_split_count"] == 3

    # A sample never draws an archived row; one picked by hand runs.
    sampled = prepare_run_scope(
        dataset, {"sample": {"size": 6, "seed": 1}}, organization, workspace
    )
    archived = str(grid["rows"][ARCHIVED].id)
    assert archived not in sampled["selected_row_ids"]
    picked = prepare_run_scope(
        dataset, {"row_ids": [archived]}, organization, workspace
    )
    assert picked["selected_row_ids"] == [archived]
    assert fits_native_snapshot(dataset, {})


def test_a_run_of_the_table_or_a_saved_version_leaves_archived_rows_out(grid, user):
    dataset, rows = grid["dataset"], grid["rows"]
    values = {row.id: {} for row in rows}
    for cell in Cell.objects.filter(dataset=dataset):
        values[cell.row_id][str(cell.column_id)] = cell.value
    # A saved version's items, as save_version (dataset_version_save.py) writes them.
    version = create_dataset_version(
        dataset=dataset,
        created_by=user,
        items=[
            DatasetVersionItemInput(
                input={"values": values[row.id]},
                metadata={
                    "row_id": str(row.id),
                    "order": row.order,
                    "metadata": row.metadata or {},
                    "split_ids": [],
                },
                legacy_row_id=row.id,
            )
            for row in rows
        ],
        metadata={"snapshot_format": "dataset-rows-v1", "columns": [], "splits": []},
    )
    shown = {row.id for index, row in enumerate(rows) if index != ARCHIVED}
    for pinned in ({}, {"rows_from_version": version}):
        experiment = ExperimentsTable.objects.create(
            name=f"Run {len(pinned)}",
            dataset=dataset,
            experiment_type="llm",
            prompt_config=[],
            user=user,
            run_policy={},
        )
        _, _, copied = create_dataset_snapshot(
            dataset, experiment, native_identity=True, **pinned
        )
        assert set(copied) == shown


def test_summaries_and_exports_count_the_shown_rows(auth_client, grid):
    dataset, rows = grid["dataset"], grid["rows"]
    base = f"/model-hub/datasets/{dataset.id}"
    for index in (0, ARCHIVED):
        written = auth_client.post(
            f"{base}/rows/{rows[index].id}/comments/",
            {"body": "Please check"},
            format="json",
        )
        assert written.status_code == 201, written.content

    comments = auth_client.get(f"{base}/comments/", {"status": "open"}).json()["result"]
    assert comments["row_ids"] == [str(rows[0].id)]
    assert comments["open_rows"] == comments["total_open"] == 1
    nobody = auth_client.get(f"{base}/assignments/", {"assignee": "nobody"})
    assert nobody.json()["result"]["counts"]["unassigned"] == 6
    export = auth_client.get(
        f"{base}/splits/export/", {"split_id": str(grid["train"].id)}
    ).json()["result"]
    assert [row["row_id"] for row in export["rows"]] == [
        str(rows[0].id),
        str(rows[1].id),
    ]
    assert len(dataset_row_ids(dataset, exclude=[], cap=100)) == 6


def test_the_row_view_follows_the_grid(auth_client, grid):
    rows, url = (
        grid["rows"],
        f"/model-hub/develops/{grid['dataset'].id}/get-row-data/",
    )

    def read(index, filters=()):
        return auth_client.post(
            url,
            {"row_id": str(rows[index].id), "filters": list(filters)},
            format="json",
        )

    opened = read(3).json()["result"]
    assert opened["current"]["order"] == 3
    assert opened["current"]["row_meta"]["status"] == "needs_review"
    # The next row is the grid's next one, not the archived row between them.
    assert opened["next"]["row_id"] == [str(rows[5].id), str(rows[6].id)]

    archived = read(ARCHIVED).json()["result"]
    assert archived["current"]["row_meta"]["status_reason"] == "Copy"
    assert archived["next"]["row_id"][0] == str(rows[5].id)

    train = rule("system:splits", [str(grid["train"].id)])
    assert read(0, [train]).json()["result"]["next"]["row_id"] == [str(rows[1].id)]
    assert read(3, [train]).status_code == 404
    assert read(0, [rule("system:not_a_filter", ["x"])]).status_code == 400
    # A row link opens its rows whatever number of rows the table takes.
    ids = [str(rows[i].id) for i in (0, 3)] + [str(uuid.uuid4()) for _ in range(498)]
    linked = read(0, [rule("system:row_ids", ids)]).json()["result"]
    assert linked["next"]["row_id"] == [str(rows[3].id)]


def test_all_rows_shown_never_includes_an_archived_row(auth_client, grid):
    dataset, rows = grid["dataset"], grid["rows"]
    delete = f"/model-hub/develops/{dataset.id}/delete_row/"

    def live():
        return list(
            Row.objects.filter(dataset=dataset)
            .order_by("order")
            .values_list("order", flat=True)
        )

    copied = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/duplicate-rows/",
        {"selected_all_rows": True, "row_ids": [], "num_copies": 1},
        format="json",
    )
    assert copied.status_code == 200, copied.content
    assert copied.json()["result"]["source_rows"] == 6
    Row.objects.filter(dataset=dataset, order__gt=6).delete()

    split = auth_client.delete(
        delete,
        {
            "selection": {"filters": [rule("system:splits", [str(grid["train"].id)])]},
            "confirmed_count": 2,
        },
        format="json",
    )
    assert split.status_code == 200, split.content
    assert live() == [2, 3, ARCHIVED, 5, 6]

    everything = auth_client.delete(
        delete,
        {"selected_all_rows": True, "row_ids": [str(rows[6].id)], "confirmed_count": 3},
        format="json",
    )
    assert everything.status_code == 200, everything.content
    assert live() == [ARCHIVED, 6]


def test_no_copy_of_a_dataset_brings_an_archived_row_back(
    auth_client, grid, organization, workspace, user
):
    # A copy keeps no row status, so its archived rows would be live ones.
    source, question = grid["dataset"], str(grid["question"].id)
    develops = "/model-hub/develops"
    other_workspace = Workspace.objects.create(
        name="Archive", organization=organization, created_by=user
    )
    target = Dataset.objects.create(
        name="Target", organization=organization, workspace=workspace, user=user
    )
    target_question = Column.objects.create(
        name="question",
        data_type="text",
        dataset=target,
        source=SourceChoices.OTHERS.value,
    )

    def post(path, body):
        response = auth_client.post(path, body, format="json")
        assert response.status_code == 200, response.content
        return response.json()["result"]

    transfer = {"to_workspace_id": str(other_workspace.id), "mode": "copy"}
    transfer_url = f"/model-hub/datasets/{source.id}/transfer/"
    assert post(transfer_url, {**transfer, "dry_run": True})["plan"]["rows"] == 6
    copies = [
        post(
            f"{develops}/clone-dataset/{source.id}/", {"new_dataset_name": "Duplicate"}
        )["dataset_id"],
        post(
            f"{develops}/add-as-new/",
            {
                "dataset_id": str(source.id),
                "name": "As new",
                "columns": {question: "question"},
            },
        )["dataset_id"],
        post(transfer_url, transfer)["dataset_id"],
        target.id,
    ]
    added = post(
        f"{develops}/{target.id}/add_rows_from_existing_dataset/",
        {
            "source_dataset_id": str(source.id),
            "column_mapping": {question: str(target_question.id)},
        },
    )
    assert added["rows_added"] == 6

    kept = [text for index, text in enumerate(QUESTIONS) if index != ARCHIVED]
    for copy in copies:
        texts = Cell.no_workspace_objects.filter(
            row__in=Row.no_workspace_objects.filter(dataset_id=copy),
            column__name="question",
        ).order_by("row__order")
        assert list(texts.values_list("value", flat=True)) == kept
    assert Row.objects.filter(dataset=source).count() == len(QUESTIONS)


# The exact read opens its own snapshot transaction, as in production.
@pytest.mark.django_db(transaction=True)
def test_an_exact_read_still_covers_every_row(auth_client, grid):
    response = auth_client.get(
        f"/model-hub/develops/{grid['dataset'].id}/get-dataset-table/",
        {"page_size": 50, "exact_snapshot": "true"},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert len(result["table"]) == len(grid["rows"])
    assert "counts" not in result["metadata"]
    assert all("row_meta" not in row for row in result["table"])
