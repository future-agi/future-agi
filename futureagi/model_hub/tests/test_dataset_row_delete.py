"""A delete of dataset rows removes the rows the person saw and confirmed."""

import json
import uuid

import pytest

from model_hub.models.choices import CellStatus, DataTypeChoices, SourceChoices
from model_hub.models.dataset_collab_assignments import DatasetCollabAssignment
from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.contracts import (
    DatasetRowSelectionRequestSerializer,
    RunPromptForRowsRequestSerializer,
    SingleRowEvaluationRequestSerializer,
)
from model_hub.services import dataset_row_delete

pytestmark = pytest.mark.django_db


def _filter(column, kind, op, value=None):
    config = {"filter_type": kind, "filter_op": op}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": str(getattr(column, "id", column)), "filter_config": config}


class Table:
    """Six rows: `name` alpha x3, beta x2 and one empty; `score` 0..5."""

    def __init__(self, organization, workspace, user, name="Row delete"):
        self.user = user
        self.dataset = Dataset.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            user=user,
            column_order=[],
            column_config={},
        )
        self.name = self._column("name", DataTypeChoices.TEXT)
        self.score = self._column("score", DataTypeChoices.INTEGER)
        self.passed = self._column("passed", DataTypeChoices.BOOLEAN)
        self.verdict = self._column(
            "verdict", DataTypeChoices.BOOLEAN, SourceChoices.EVALUATION
        )
        self.rows = []
        for order, text in enumerate(["alpha", "alpha", "alpha", "beta", "beta", ""]):
            row = Row.objects.create(dataset=self.dataset, order=order)
            self._cell(row, self.name, text)
            self._cell(row, self.score, str(order))
            self._cell(row, self.passed, "true" if order % 2 else "false")
            self._cell(row, self.verdict, "Failed" if order == 4 else "Passed")
            self.rows.append(row)
        self.url = f"/model-hub/develops/{self.dataset.id}"

    def _column(self, name, data_type, source=SourceChoices.OTHERS):
        return Column.objects.create(
            dataset=self.dataset,
            name=name,
            data_type=data_type.value,
            source=source.value,
        )

    def _cell(self, row, column, value):
        Cell.objects.create(dataset=self.dataset, row=row, column=column, value=value)

    def split(self, *orders):
        split = DatasetSplit.objects.create(dataset=self.dataset, name="hard")
        for order in orders:
            DatasetSplitMembership.objects.create(split=split, row=self.rows[order])
        return str(split.id)

    def archive(self, *orders):
        Row.objects.filter(id__in=self.ids(*orders)).update(
            metadata={"status": "archived"}
        )
        return "archived"

    def tag(self, *orders):
        Row.objects.filter(id__in=self.ids(*orders)).update(metadata={"tags": ["eu"]})
        return "eu"

    def break_cell(self, order):
        Cell.objects.filter(row=self.rows[order], column=self.verdict).update(
            status=CellStatus.ERROR.value
        )
        return True

    def assign(self, order):
        person = {"id": str(self.user.id), "name": "Me"}
        DatasetCollabAssignment.objects.create(
            dataset=self.dataset,
            row=self.rows[order],
            assignee=person,
            assigned_by=person,
            batch_id="batch",
        )
        return "me"

    def add_rows(self, count):
        return Row.objects.bulk_create(
            Row(dataset=self.dataset, order=100 + n) for n in range(count)
        )

    def ids(self, *orders):
        return {str(self.rows[order].id) for order in orders}

    def live(self):
        return {
            str(pk)
            for pk in Row.objects.filter(dataset=self.dataset).values_list(
                "id", flat=True
            )
        }

    def live_cell_rows(self):
        return {
            str(pk)
            for pk in Cell.objects.filter(dataset=self.dataset).values_list(
                "row_id", flat=True
            )
        }

    def shown(self, client, filters=(), search=None, sort=()):
        response = client.get(
            f"{self.url}/get-dataset-table/",
            {
                "filters": json.dumps(list(filters)),
                "sort": json.dumps(list(sort)),
                "page_size": 500,
                **({"search": json.dumps(search)} if search else {}),
            },
        )
        assert response.status_code == 200, response.content
        result = response.json()["result"]
        ids = {row["row_id"] for row in result["table"]}
        assert result["metadata"]["total_rows"] == len(ids)
        return ids

    def delete(self, client, **body):
        return client.delete(f"{self.url}/delete_row/", body, format="json")


@pytest.fixture
def table(organization, workspace, user):
    return Table(organization, workspace, user)


ALL = (0, 1, 2, 3, 4, 5)


def _refused(table, response, status):
    """The refusal carries a sentence, and no row or cell is gone."""
    assert response.status_code == status, response.content
    assert response.json()["status"] is False
    assert table.live() == table.ids(*ALL)
    assert table.live_cell_rows() == table.ids(*ALL)
    return response.json()


# ---------------------------------------------------------------- every row


def test_every_row_deletes_when_the_confirmed_number_matches(auth_client, table):
    response = table.delete(
        auth_client, row_ids=[], selected_all_rows=True, confirmed_count=6
    )
    assert response.status_code == 200, response.content
    assert response.json() == {
        "status": True,
        "result": "Row deleted successfully",
        "deleted_rows": 6,
    }
    assert table.live() == set()
    assert table.live_cell_rows() == set()


def test_every_row_without_a_confirmed_number_is_refused(auth_client, table):
    for row_ids in ([], sorted(table.ids(0))):
        response = table.delete(auth_client, row_ids=row_ids, selected_all_rows=True)
        body = _refused(table, response, 400)
        assert "confirmed_count" in body["details"]


@pytest.mark.parametrize("confirmed", [None, "6", "abc", "", True, False, -1, 6.0, 1.5])
def test_every_row_requires_a_non_negative_integer_confirmed_count(
    auth_client, table, confirmed
):
    response = table.delete(
        auth_client, row_ids=[], selected_all_rows=True, confirmed_count=confirmed
    )
    body = _refused(table, response, 400)
    assert "confirmed_count" in body["details"]


@pytest.mark.parametrize("confirmed", [None, True, False, "6", 6.0, -1])
def test_service_refuses_all_rows_delete_without_valid_confirmed_count(
    table, confirmed
):
    with pytest.raises(dataset_row_delete.RowDeleteRefused) as exc:
        dataset_row_delete.delete_dataset_rows(
            table.dataset, all_rows=True, confirmed_count=confirmed
        )
    assert exc.value.status == 400
    assert exc.value.code == "confirmed_count_required"
    assert table.live() == table.ids(*ALL)
    assert table.live_cell_rows() == table.ids(*ALL)


def test_every_row_but_the_named_ones(auth_client, table):
    kept = table.ids(1, 4)
    response = table.delete(
        auth_client, row_ids=sorted(kept), selected_all_rows=True, confirmed_count=4
    )
    assert response.status_code == 200, response.content
    assert response.json()["deleted_rows"] == 4
    assert table.live() == kept
    assert table.live_cell_rows() == kept


def test_every_row_leaves_an_archived_row_that_the_table_hides(auth_client, table):
    table.archive(2)
    shown = table.shown(auth_client)
    assert shown == table.ids(0, 1, 3, 4, 5)
    response = table.delete(
        auth_client, row_ids=[], selected_all_rows=True, confirmed_count=len(shown)
    )
    assert response.status_code == 200, response.content
    assert table.live() == table.ids(2)
    assert table.live_cell_rows() == table.ids(2)


@pytest.mark.parametrize("confirmed", [0, 2, 5, 7, 5000])
def test_every_row_is_refused_when_another_number_was_confirmed(
    auth_client, table, confirmed
):
    # The page showed 2 rows of a view the server does not know.
    response = table.delete(
        auth_client, row_ids=[], selected_all_rows=True, confirmed_count=confirmed
    )
    body = _refused(table, response, 409)
    assert body["code"] == "row_count_changed"
    assert "this would delete 6 rows. Nothing was deleted." in body["result"]


@pytest.mark.parametrize(
    ("confirmed", "actual", "refused"),
    [
        (99, 99, False),
        (99, 100, True),
        (99, 98, True),
        (200, 202, False),
        (200, 198, False),
        (200, 203, True),
        (1_000_000, 1_000_100, False),
        (1_000_000, 1_000_101, True),
        (None, 5, False),
    ],
)
def test_a_large_table_may_drift_a_little(confirmed, actual, refused):
    if refused:
        with pytest.raises(dataset_row_delete.RowDeleteRefused):
            dataset_row_delete.check_confirmed_count(confirmed, actual)
    else:
        dataset_row_delete.check_confirmed_count(confirmed, actual)


def test_rows_that_arrive_during_the_delete_undo_it(auth_client, table, monkeypatch):
    check = dataset_row_delete.check_confirmed_count
    calls = []

    def arrive_after_the_count(confirmed, actual):
        check(confirmed, actual)
        if not calls:
            table.add_rows(3)
        calls.append(actual)

    monkeypatch.setattr(
        dataset_row_delete, "check_confirmed_count", arrive_after_the_count
    )
    response = table.delete(
        auth_client, row_ids=[], selected_all_rows=True, confirmed_count=6
    )
    assert response.status_code == 409, response.content
    assert calls == [6]
    assert table.live() >= table.ids(*ALL)
    assert table.live_cell_rows() == table.ids(*ALL)


@pytest.mark.parametrize("flag", ["false", False, None])
def test_a_false_flag_never_means_every_row(auth_client, table, flag):
    response = table.delete(auth_client, row_ids=[], selected_all_rows=flag)
    _refused(table, response, 400)


# ------------------------------------------------------- rows a filter shows


def _narrowings():
    return {
        "text": lambda t: ([_filter(t.name, "text", "equals", "alpha")], None),
        "text list": lambda t: ([_filter(t.name, "text", "in", ["beta"])], None),
        "contains": lambda t: ([_filter(t.name, "text", "contains", "et")], None),
        "empty": lambda t: ([_filter(t.name, "text", "is_null")], None),
        "number": lambda t: ([_filter(t.score, "number", "greater_than", 3)], None),
        "range": lambda t: ([_filter(t.score, "number", "between", [1, 3])], None),
        "boolean": lambda t: ([_filter(t.passed, "boolean", "equals", "true")], None),
        "two filters": lambda t: (
            [
                _filter(t.name, "text", "equals", "alpha"),
                _filter(t.passed, "boolean", "equals", "true"),
            ],
            None,
        ),
        "search": lambda t: ([], {"key": "ALPH", "type": ["text", "image", "audio"]}),
        "search and filter": lambda t: (
            [_filter(t.score, "number", "less_than", 2)],
            {"key": "alpha", "type": ["text"]},
        ),
        "split": lambda t: (
            [_filter("system:splits", "categorical", "in", [t.split(1, 4)])],
            None,
        ),
        "failed only": lambda t: (
            [_filter("system:row_failed", "boolean", "equals", True)],
            None,
        ),
        "linked rows": lambda t: (
            [_filter("system:row_ids", "categorical", "in", sorted(t.ids(0, 3, 5)))],
            None,
        ),
        "archived": lambda t: (
            [_filter("system:status", "categorical", "in", [t.archive(2)])],
            None,
        ),
        "split and search": lambda t: (
            [_filter("system:splits", "categorical", "in", [t.split(1, 4)])],
            {"key": "beta", "type": ["text"]},
        ),
        "tags": lambda t: (
            [_filter("system:tags", "categorical", "in", [t.tag(0, 5)])],
            None,
        ),
        "errored cells": lambda t: (
            [_filter("system:cell_error", "boolean", "equals", t.break_cell(3))],
            None,
        ),
        "expression": lambda t: (
            [_filter("system:expression", "text", "equals", 'name = "beta"')],
            None,
        ),
        "assigned to me": lambda t: (
            [_filter("system:assigned_to", "categorical", "in", [t.assign(2)])],
            None,
        ),
    }


@pytest.mark.parametrize("name", list(_narrowings()))
def test_deletes_exactly_the_rows_the_table_shows(auth_client, table, name):
    filters, search = _narrowings()[name](table)
    shown = table.shown(auth_client, filters, search)
    assert 0 < len(shown) < 6

    selection = {"filters": filters, **({"search": search} if search else {})}
    response = table.delete(
        auth_client, selection=selection, confirmed_count=len(shown)
    )
    assert response.status_code == 200, response.content
    assert response.json()["deleted_rows"] == len(shown)
    left = table.ids(*ALL) - shown
    assert table.live() == left
    assert table.live_cell_rows() == left
    assert table.shown(auth_client, filters, search) == set()


def _sort(column, kind="descending"):
    return {"column_id": str(column.id), "type": kind}


@pytest.mark.parametrize("filtered", [False, True])
def test_a_sorted_table_shows_and_deletes_rows_without_a_number(
    auth_client, table, filtered
):
    # Sorting by a number only orders: rows whose cell holds none come last, and
    # the delete covers every row the table shows.
    Cell.objects.filter(row=table.rows[1], column=table.score).update(value="")
    Cell.objects.filter(row=table.rows[4], column=table.score).delete()
    filters = [_filter(table.name, "text", "equals", "alpha")] if filtered else []
    sort = [_sort(table.score)]
    shown = table.shown(auth_client, filters, sort=sort)
    assert shown == (table.ids(0, 1, 2) if filtered else table.ids(*ALL))

    response = table.delete(
        auth_client,
        selection={"filters": filters, "sort": sort},
        confirmed_count=len(shown),
    )
    assert response.status_code == 200, response.content
    assert table.live() == table.ids(*ALL) - shown


def test_a_sorted_table_without_gaps_deletes_every_row_it_shows(auth_client, table):
    sort = [_sort(table.name, "ascending")]
    assert table.shown(auth_client, sort=sort) == table.ids(*ALL)
    response = table.delete(
        auth_client,
        selection={"sort": sort, "exclude_row_ids": sorted(table.ids(3))},
        confirmed_count=5,
    )
    assert response.status_code == 200, response.content
    assert table.live() == table.ids(3)


def test_keeps_the_unticked_rows_of_a_filtered_table(auth_client, table):
    unticked = table.ids(1)
    response = table.delete(
        auth_client,
        selection={
            "filters": [_filter(table.name, "text", "equals", "alpha")],
            "exclude_row_ids": sorted(unticked),
        },
        confirmed_count=2,
    )
    assert response.status_code == 200, response.content
    assert table.live() == table.ids(1, 3, 4, 5)


@pytest.mark.parametrize("confirmed", [2, 4, 6])
def test_a_filtered_delete_of_another_number_is_refused(auth_client, table, confirmed):
    response = table.delete(
        auth_client,
        selection={"filters": [_filter(table.name, "text", "equals", "alpha")]},
        confirmed_count=confirmed,
    )
    assert _refused(table, response, 409)["code"] == "row_count_changed"


def _unreadable():
    column = str(uuid.uuid4())
    return {
        "a split of no dataset": lambda t: [
            _filter("system:splits", "categorical", "in", [column])
        ],
        "not failed": lambda t: [
            _filter("system:row_failed", "boolean", "equals", False)
        ],
        "expression": lambda t: [
            _filter("system:expression", "text", "equals", "input.name ==")
        ],
        "unknown row filter": lambda t: [
            _filter("system:mood", "categorical", "in", ["good"])
        ],
        "unknown column": lambda t: [_filter(column, "text", "equals", "alpha")],
        "nested path": lambda t: [
            _filter(f"{t.name.id}::a.b", "text", "equals", "alpha")
        ],
        "not a number": lambda t: [_filter(t.score, "number", "equals", "many")],
        "not a date": lambda t: [_filter(t.name, "datetime", "equals", "yesterday")],
        "one good, one unknown": lambda t: [
            _filter(t.name, "text", "equals", "alpha"),
            _filter(column, "text", "equals", "alpha"),
        ],
    }


@pytest.mark.parametrize("name", list(_unreadable()))
@pytest.mark.parametrize("confirmed", [0, 3, 6])
def test_a_filter_the_server_cannot_apply_deletes_nothing(
    auth_client, table, name, confirmed
):
    # A reader that skips such a filter shows, and counts, all 6 rows.
    response = table.delete(
        auth_client,
        selection={"filters": _unreadable()[name](table)},
        confirmed_count=confirmed,
    )
    _refused(table, response, 400)


@pytest.mark.parametrize(
    "selection",
    [
        {},
        {"filters": []},
        {"filters": [], "search": {}, "sort": []},
        {"search": {"key": ""}},
        {"search": {"key": 5}},
        {"exclude_row_ids": []},
        {"filters": [], "added_since": 5},
    ],
)
def test_a_selection_that_narrows_nothing_deletes_nothing(
    auth_client, table, selection
):
    response = table.delete(auth_client, selection=selection, confirmed_count=6)
    _refused(table, response, 400)


def test_a_filtered_delete_needs_the_number_and_stands_alone(auth_client, table):
    selection = {"filters": [_filter(table.name, "text", "equals", "alpha")]}
    _refused(table, table.delete(auth_client, selection=selection), 400)
    for bad_count in (None, "3", 3.0, True, -1):
        response = table.delete(
            auth_client, selection=selection, confirmed_count=bad_count
        )
        _refused(table, response, 400)
    for extra in ({"selected_all_rows": True}, {"row_ids": sorted(table.ids(0))}):
        response = table.delete(
            auth_client, selection=selection, confirmed_count=3, **extra
        )
        _refused(table, response, 400)


# --------------------------------------------------------------- named rows


def test_named_rows(auth_client, table):
    response = table.delete(
        auth_client,
        row_ids=sorted(table.ids(0, 5)),
        selected_all_rows=False,
        confirmed_count=2,
    )
    assert response.status_code == 200, response.content
    assert response.json()["deleted_rows"] == 2
    assert table.live() == table.ids(1, 2, 3, 4)
    assert table.live_cell_rows() == table.ids(1, 2, 3, 4)


def test_named_rows_without_confirmed_count_still_delete(auth_client, table):
    response = table.delete(
        auth_client,
        row_ids=sorted(table.ids(0, 5)),
        selected_all_rows=False,
    )
    assert response.status_code == 200, response.content
    assert response.json()["deleted_rows"] == 2
    assert table.live() == table.ids(1, 2, 3, 4)
    assert table.live_cell_rows() == table.ids(1, 2, 3, 4)


def test_other_select_all_serializers_do_not_require_confirmed_count():
    serializers = [
        DatasetRowSelectionRequestSerializer(data={"selected_all_rows": True}),
        RunPromptForRowsRequestSerializer(
            data={"run_prompt_ids": [str(uuid.uuid4())], "selected_all_rows": True}
        ),
        SingleRowEvaluationRequestSerializer(data={"selected_all_rows": True}),
    ]
    for serializer in serializers:
        assert serializer.is_valid(), serializer.errors


def test_named_rows_of_another_number_are_refused(auth_client, table):
    response = table.delete(
        auth_client, row_ids=sorted(table.ids(*ALL)), confirmed_count=1
    )
    assert _refused(table, response, 409)["code"] == "row_count_changed"


def test_rows_of_another_dataset_are_refused(
    auth_client, table, organization, workspace, user
):
    other = Table(organization, workspace, user, name="Other")
    ids = sorted(table.ids(0) | other.ids(0))
    for number in ({}, {"confirmed_count": 2}):
        _refused(table, table.delete(auth_client, row_ids=ids, **number), 400)
    assert other.live() == other.ids(*ALL)


def test_named_rows_that_went_meanwhile(auth_client, table):
    # The rows of a saved version can name some that were deleted since.
    assert table.delete(auth_client, row_ids=sorted(table.ids(0))).status_code == 200
    named = sorted(table.ids(0, 1))
    before = table.delete(auth_client, row_ids=named)
    assert before.status_code == 400
    assert table.live() == table.ids(1, 2, 3, 4, 5)

    response = table.delete(auth_client, row_ids=named, confirmed_count=2)
    assert response.status_code == 200, response.content
    assert response.json()["deleted_rows"] == 1
    assert table.live() == table.ids(2, 3, 4, 5)

    again = table.delete(auth_client, row_ids=named, confirmed_count=2)
    assert again.status_code == 409
    assert again.json()["code"] == "rows_already_deleted"
    assert table.live() == table.ids(2, 3, 4, 5)


def test_rows_added_after_a_version(auth_client, table):
    """The table of rows added since a version names only those rows."""
    versions = f"/model-hub/datasets/{table.dataset.id}/versions/"

    def save(base, operations):
        response = auth_client.post(
            versions,
            {"base_version_id": base, "operations": operations},
            format="json",
        )
        assert response.status_code == 201, response.content
        return response.json()["result"]["version"]["id"]

    first = save(
        None,
        [
            {
                "op": "update_cell",
                "row_id": str(table.rows[0].id),
                "column_id": str(table.name.id),
                "value": "alpha one",
            }
        ],
    )
    save(
        first,
        [
            {
                "op": "add_row",
                "temp_id": f"new-{n}",
                "cells": {str(table.name.id): f"added {n}"},
            }
            for n in (1, 2)
        ],
    )
    response = auth_client.get(
        f"{versions}{first}/table/",
        {"compare": "since", "change": "added", "page_size": 500},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    added = {row["row_id"] for row in result["table"]}
    assert result["metadata"]["total_rows"] == len(added) == 2
    assert table.live() == table.ids(*ALL) | added

    # What an unaware page sent: every row, with the two it showed confirmed.
    wrong = table.delete(
        auth_client, row_ids=[], selected_all_rows=True, confirmed_count=2
    )
    assert wrong.status_code == 409, wrong.content
    assert table.live() == table.ids(*ALL) | added

    right = table.delete(auth_client, row_ids=sorted(added), confirmed_count=2)
    assert right.status_code == 200, right.content
    assert table.live() == table.ids(*ALL)
